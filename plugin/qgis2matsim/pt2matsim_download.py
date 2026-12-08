"""Descarga del -shaded.jar oficial de pt2matsim (Hito 15.5).

GitHub releases de matsim-org/pt2matsim NO publican assets: el JAR se
distribuye en el repositorio maven oficial de MATSim junto a su ``.sha1``
publicado por el publisher. Esta tarea lo descarga en streaming, calcula el
sha1 mientras escribe, lo compara con el publicado y solo entonces mueve el
archivo a su destino definitivo (``os.replace``).

Reglas del hito (mismas que `osm_download.OsmDownloadTask`):

- ``run()`` corre en el hilo de trabajo: solo E/S y cálculo, nunca toca GUI y
  jamás propaga excepciones.
- ``urllib`` en streaming con chunks de 1 MB y progreso por ``Content-Length``
  (si el servidor no lo envía, el progreso queda indeterminado sin romper).
- Un checksum que no coincide borra el temporal y falla con un mensaje
  accionable; nunca se deja un JAR corrupto en el destino.
"""

from __future__ import annotations

import collections
import hashlib
import os
import re
import threading
import time
import traceback
import urllib.request

from qgis.core import Qgis, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from .osm_download_logic import classify_download_error  # noqa: F401
# (reexportado a la docstring; las llamadas usan `_classify_jar_error`)

try:
    from matsimkit.osm_import import PT2MATSIM_JAR_URL
except ImportError:  # núcleo ausente o antiguo: el asistente degrada el botón
    PT2MATSIM_JAR_URL = ""

#: sha1 publicado por el publisher junto al JAR (mismo repositorio maven).
PT2MATSIM_CHECKSUM_URL = PT2MATSIM_JAR_URL + ".sha1" if PT2MATSIM_JAR_URL \
    else ""

LOG_TAG = "QGIS2MATSim"

#: Título de la tarea (visible en el gestor de tareas de QGIS).
TASK_TITLE = "Descargar JAR de pt2matsim"

#: Líneas que conserva el worker (espejo de `osm_actions.LOG_MAX_LINES`).
LOG_MAX_LINES = 5000

#: Chunk de lectura del JAR (1 MB): memoria acotada en una descarga grande.
CHUNK_SIZE = 1024 * 1024

#: UA propio: repo.matsim.org sirve a clientes anónimos, pero un UA vacío
#: (el de urllib) es candidato a bloqueo por proxies.
USER_AGENT = "QGIS2MATSim-pt2matsim-download"

#: Timeout de conexión/lectura de cada petición (el JAR pesa ~50 MB).
NETWORK_TIMEOUT_S = 60

#: Un sha1 hexadecimal completo (el `.sha1` de maven es `<hex>  <archivo>`).
_SHA1_RE = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)


def normalize_sha1(text) -> str:
    """sha1 en minúsculas desde el contenido de un ``.sha1`` (o ``""``).

    Acepta el hex solo (así publica repo.matsim.org: 40 bytes exactos) y el
    formato maven ``<hex40>  pt2matsim-x-shaded.jar``.
    """
    match = _SHA1_RE.search(str(text or ""))
    return match.group(0).lower() if match else ""


_JAR_HTTP_404_MARKERS = ("http error 404", "404 not found",
                         "http status 404")


def _classify_jar_error(message) -> str:
    """Error accionable de la descarga del JAR (no del de OSMnx/Overpass).

    Reutiliza `classify_download_error` (red/timeout/HTTP 502/504 son
    genéricos) pero el fallo genérico ya no dice «descarga de OSM», y un 404
    del servidor maven tiene remedio propio: versión retirada o URL desactual
    → actualizar matsimkit o descargarlo a mano.
    """
    text = str(message or "").lower()
    if any(marker in text for marker in _JAR_HTTP_404_MARKERS):
        return ("El JAR oficial no está disponible en el servidor (HTTP 404): "
                "actualiza matsimkit (el plugin fija una versión del artefacto) "
                "o descárgalo a mano desde el repositorio maven de MATSim "
                f"({PT2MATSIM_CHECKSUM_URL.rsplit('/', 1)[0]}/).")
    return classify_download_error(
        f"{message}", subject="del JAR de pt2matsim")


class Pt2matsimDownloadTask(QgsTask):
    """Descarga el -shaded.jar oficial y verifica su sha1 publicado.

    Atributos de resultado (leídos por el asistente en el hilo GUI):

    - ``jar_path``: ruta final del JAR (``""`` si falló/canceló).
    - ``error_msg``: mensaje accionable del fallo (``""`` si todo fue bien).
    - ``log_lines``: deque con el progreso (URL, destino, MB y errores).
    """

    #: Señal con cada línea de progreso (worker → GUI).
    log_line = pyqtSignal(str)

    def __init__(self, target_path, feedback=None):
        super().__init__(TASK_TITLE, QgsTask.CanCancel)
        self.target_path = str(target_path or "").strip()
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        self.jar_path = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse
        self.duration_s = 0.0
        self.log_lines = collections.deque(maxlen=LOG_MAX_LINES)
        self._log_lock = threading.Lock()
        self._expected_sha1 = ""

    # --------------------------------------------------------------- log

    def _append_line(self, text):
        line = str(text)
        with self._log_lock:
            self.log_lines.append(line)
        try:
            self.log_line.emit(line)
        except RuntimeError:  # el receptor C++ ya se destruyó
            pass

    # ----------------------------------------------------- cancelación

    def _cancel_requested(self):
        return self.isCanceled() or (self.feedback is not None
                                     and self.feedback.isCanceled())

    def _cancelled(self, temp_path=""):
        self.finished_ok = False
        self.error_msg = "Descarga del JAR de pt2matsim cancelada por el usuario."
        self._append_line(f"[cancelación] {self.error_msg}")
        self._discard(temp_path)
        return False

    # ---------------------------------------------------------- validar

    def _temp_path(self) -> str:
        return self.target_path + ".part" if self.target_path else ""

    def _validate(self):
        """Primer error accionable de los parámetros (``""`` = válido)."""
        if not self.target_path:
            return "No hay ruta destino para el .jar de pt2matsim."
        if not PT2MATSIM_JAR_URL or not PT2MATSIM_CHECKSUM_URL:
            return ("El núcleo matsimkit no expone la URL oficial del JAR de "
                    "pt2matsim: actualízalo (sección «matsimkit» del "
                    "asistente) y vuelve a abrir este diálogo.")
        if os.path.exists(self.target_path):
            return (f"Ya existe un archivo en '{self.target_path}': no se "
                    "sobrescribe. Borra ese archivo a mano si quieres "
                    "volver a descargar el JAR.")
        return ""

    # ---------------------------------------------------------- ejecución

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Descarga, verifica el sha1 y escribe el JAR. Nunca lanza."""
        started = time.monotonic()
        temp_path = self._temp_path()
        try:
            if self._cancel_requested():
                return self._cancelled(temp_path)
            error = self._validate()
            if error:
                return self._fail(error)
            try:
                os.makedirs(os.path.dirname(os.path.abspath(
                    self.target_path)), exist_ok=True)
            except OSError as exc:
                return self._fail(
                    f"No se pudo crear la carpeta del .jar de pt2matsim: {exc}")

            self._append_line(f"[pt2matsim] descargando {PT2MATSIM_JAR_URL}")
            self._append_line(f"[pt2matsim] destino: {self.target_path}")

            self._expected_sha1 = self._fetch_checksum()
            if not self._expected_sha1:
                return False  # el error ya está redactado por el worker
            self._append_line(
                f"[pt2matsim] sha1 publicado: {self._expected_sha1}")
            if self._cancel_requested():
                return self._cancelled(temp_path)

            try:
                digest = self._download_jar(temp_path)
            except Exception as exc:  # noqa: BLE001 - red/E/S del temporal
                self._discard(temp_path)
                return self._fail(_classify_jar_error(
                    f"{type(exc).__name__}: {exc}"))
            if digest is None:
                return False  # cancelado: `_download_jar` ya lo registró

            if digest != self._expected_sha1:
                self._discard(temp_path)
                return self._fail(
                    "El checksum del .jar descargado no coincide con el "
                    "publicado por MATSim: el archivo puede estar corrupto "
                    "(o un proxy lo altera); reintenta la descarga.")
            if self._cancel_requested():
                return self._cancelled(temp_path)

            try:
                os.replace(temp_path, self.target_path)
            except OSError as exc:
                self._discard(temp_path)
                return self._fail(
                    f"No se pudo mover el .jar descargado a "
                    f"'{self.target_path}': {exc}")

            if (not os.path.isfile(self.target_path)
                    or os.path.getsize(self.target_path) <= 0):
                self._discard(self.target_path)
                return self._fail(
                    "El .jar de pt2matsim quedó vacío tras la descarga: "
                    "revisa el registro y reintenta.")

            self.jar_path = self.target_path
            self.finished_ok = True
            self.duration_s = round(time.monotonic() - started, 1)
            self.setProgress(100)
            size_mb = os.path.getsize(self.target_path) / (1024 * 1024)
            self._append_line(
                f"[fin] JAR de pt2matsim en '{self.jar_path}' "
                f"({size_mb:.1f} MB, {self.duration_s} s).")
            return True
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.duration_s = round(time.monotonic() - started, 1)
            self.error_msg = _classify_jar_error(
                f"{type(exc).__name__}: {exc}")
            self._append_line(f"[error] {self.error_msg}")
            self._discard(temp_path)
            QgsMessageLog.logMessage(
                f"Error al descargar el JAR de pt2matsim: {exc}\n"
                f"{traceback.format_exc()}", LOG_TAG, Qgis.Critical)
            return False

    def _fetch_checksum(self):
        """sha1 publicado junto al JAR; ``""`` si no se pudo leer."""
        try:
            request = urllib.request.Request(
                PT2MATSIM_CHECKSUM_URL, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(
                    request, timeout=NETWORK_TIMEOUT_S) as response:
                # El .sha1 son 40 bytes: tope pequeño, nunca el JAR.
                raw = response.read(4096)
        except Exception as exc:  # noqa: BLE001 - red/HTTP/timeout
            self._fail(
                "No se pudo descargar el checksum oficial del JAR de "
                "pt2matsim: " + _classify_jar_error(
                    f"{type(exc).__name__}: {exc}"))
            return ""
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) \
            else str(raw or "")
        digest = normalize_sha1(text)
        if not digest:
            self._fail(
                f"El checksum publicado en {PT2MATSIM_CHECKSUM_URL} no "
                "contiene un sha1 válido (40 caracteres hexadecimales).")
            return ""
        return digest

    def _download_jar(self, temp_path):
        """Escribe el JAR en ``temp_path``; devuelve su sha1 (``None`` si cancela).

        Los errores de red/E/S se propagan al `run()` para clasificarlos.
        """
        digest = hashlib.sha1()
        downloaded = 0
        last_percent = -1
        cancelled = False
        request = urllib.request.Request(
            PT2MATSIM_JAR_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(
                request, timeout=NETWORK_TIMEOUT_S) as response:
            total = self._content_length(response)
            if total <= 0:
                self._append_line(
                    "[pt2matsim] tamaño desconocido: el progreso será "
                    "aproximado hasta el final.")
            with open(temp_path, "wb") as handle:
                while True:
                    if self._cancel_requested():
                        cancelled = True
                        break
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    handle.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    if total <= 0:
                        continue
                    percent = min(99, int(100 * downloaded / total))
                    self.setProgress(percent)
                    if percent >= last_percent + 10:
                        last_percent = percent
                        self._append_line(
                            f"[pt2matsim] {downloaded / (1024 * 1024):.1f} MB "
                            f"de {total / (1024 * 1024):.1f} MB "
                            f"({percent} %)")
        if cancelled:
            # El temporal se borra con el archivo ya cerrado (Windows no deja
            # eliminar un archivo abierto: quedaría un `.part` huérfano).
            self._cancelled(temp_path)
            return None
        self._append_line(
            f"[pt2matsim] descarga completa: "
            f"{downloaded / (1024 * 1024):.1f} MB")
        return digest.hexdigest()

    @staticmethod
    def _content_length(response):
        """Tamaño declarado por el servidor (``0`` si falta o es inválido)."""
        headers = getattr(response, "headers", None)
        if headers is None:
            return 0
        try:
            value = headers.get("Content-Length")
        except AttributeError:
            return 0
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _discard(self, path):
        """Borra un temporal/ruta sin propagar errores de limpieza."""
        if not path:
            return
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    def _fail(self, message):
        """Fallo previsto ya redactado para el usuario (sin traceback)."""
        self.finished_ok = False
        self.error_msg = str(message)
        self._append_line(f"[error] {self.error_msg}")
        return False


__all__ = ["CHUNK_SIZE", "LOG_TAG", "LOG_MAX_LINES", "NETWORK_TIMEOUT_S",
           "Pt2matsimDownloadTask", "PT2MATSIM_CHECKSUM_URL",
           "PT2MATSIM_JAR_URL", "TASK_TITLE", "USER_AGENT",
           "normalize_sha1"]
