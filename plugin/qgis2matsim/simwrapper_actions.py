"""Acciones de SimWrapper (Hito 3.1, Oleada 3): abrir una salida en el visor.

El flujo es el documentado por `simwrapper_server`:

1. `outputs.ensure_simwrapper_outputs` regenera el `viz-links-*.yaml` y el
   `dashboard-*.yaml` de la carpeta de salida (nunca toca los `output_*`);
2. `simwrapper_server.start_server` sirve la carpeta SOLO en loopback y en uno
   de los puertos que el cliente SimWrapper sabe leer (8000 primero, luego
   8001..8048);
3. se abre la URL del cliente con `QDesktopServices.openUrl`:
   ``https://simwrapper.app/local/`` para el 8000 y
   ``https://simwrapper.app/<puerto>/`` para 8001..8048.

Por qué esa URL y no ``?port=`` (`[VERIFICADO]` en ``simwrapper/simwrapper``
master): ``src/fileSystemConfig.ts`` define el filesystem visible ``local``
en ``http://127.0.0.1:8000`` y, en ``for (let port = 8000; port < 8049;
port++)``, un filesystem oculto por puerto con slug = número de puerto y
``baseURL: 'http://localhost:'+port``. El router (``src/router.ts``) manda
todo a ``LayoutManager.vue``, que parte la ruta como ``slug/subcarpeta`` y
busca el slug en ``store.svnProjects`` (incluye los ``hidden``). El cliente
NO interpreta ``?port=``: no hay ``URLSearchParams`` ni lectura de un
parámetro de puerto (el único ``location.search`` es el truco
``redirect404`` de GitHub Pages, ajeno al selector de puerto). Que
``https://simwrapper.app/local/`` responda HTTP 404 con ``curl``
es el truco de GitHub Pages: ``404.html`` guarda la ruta y redirige a
``/?redirect404=N``, y la portada restaura la ruta con
``history.replaceState`` antes de que arranque Vue; en un navegador real la
navegación funciona.

La URL base (sitio SimWrapper, sin slug) es configurable en `QgsSettings`
bajo ``QGIS2MATSim/simwrapperUrl`` (default ``https://simwrapper.app``). Un
valor antiguo que termine en ``/local`` o en un puerto del rango se normaliza
al sitio para no romper configuraciones previas.

El módulo separa la parte pura (`simwrapper_url`, `open_simwrapper`, con
`open_url`/`settings` inyectables) de la acción Qt (`SimWrapperActions`),
mixin de `MatsimPlugin` que guarda el `stop_fn` y lo invoca en `unload()`.
"""

from __future__ import annotations

import os
import urllib.parse

from .outputs import ensure_simwrapper_outputs
from .simwrapper_server import (
    SIMWRAPPER_LOCAL_SLUG,
    SIMWRAPPER_PORT_FIRST,
    SIMWRAPPER_PORTS,
    SimWrapperPortError,
    simwrapper_slug,
    start_server,
)

#: Sitio público del visor SimWrapper (sin slug ni puerto).
DEFAULT_SIMWRAPPER_SITE = "https://simwrapper.app"

#: Clave de `QgsSettings` con el sitio configurable (nunca incluye slug).
SIMWRAPPER_URL_SETTING = "QGIS2MATSim/simwrapperUrl"


def _site_root(value) -> str:
    """Normaliza el valor de `QgsSettings` a la raíz de un sitio http(s).

    Acepta valores antiguos con el slug pegado (``.../local`` o
    ``.../8001``) y los reduce a la raíz; así una configuración guardada por
    la versión con ``?port=`` sigue sirviendo. Un valor no absoluto cae al
    sitio por defecto en lugar de generar una URL inválida.
    """
    text = str(value or "").strip()
    parts = urllib.parse.urlsplit(text) if text else None
    if (parts is None or parts.scheme.lower() not in ("http", "https")
            or not parts.netloc):
        return DEFAULT_SIMWRAPPER_SITE
    path = parts.path.rstrip("/")
    last = path.rsplit("/", 1)[-1]
    if last.casefold() == SIMWRAPPER_LOCAL_SLUG or (
            last.isdigit() and int(last) in SIMWRAPPER_PORTS):
        path = path[: -(len(last) + 1)].rstrip("/")
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc, path, "", ""))


def simwrapper_base_url(settings=None) -> str:
    """Raíz del sitio SimWrapper configurada, o la pública por defecto."""
    if settings is None:
        from qgis.core import QgsSettings

        settings = QgsSettings()
    value = settings.value(SIMWRAPPER_URL_SETTING, DEFAULT_SIMWRAPPER_SITE,
                           type=str)
    return _site_root(value)


def simwrapper_url(port, base=None) -> str:
    """URL del visor que lee el puerto local.

    ``port`` debe ser uno de 8000..8048 (los slugs de `fileSystemConfig.ts`);
    ``base`` es la raíz del sitio (se normaliza). Devuelve una URL con barra
    final, p. ej. ``https://simwrapper.app/local/`` o
    ``https://simwrapper.app/8003/``.
    """
    slug = simwrapper_slug(port)
    return f"{_site_root(base)}/{slug}/"


def open_simwrapper(output_dir, *, settings=None, open_url=None):
    """Genera los YAML, arranca el servidor y abre el visor.

    Devuelve ``(ok, mensaje, puerto, stop)``. ``stop`` es ``None`` cuando no se
    arrancó nada; si el navegador no pudo abrirse, el servidor se apaga y el
    ``stop`` devuelto también es ``None`` (nunca se filtra un socket). El
    llamador es dueño del ``stop`` y debe invocarlo al descargar el plugin.
    Si no hay puerto libre en 8000-8048 devuelve ``False`` con un mensaje
    accionable en vez de abrir una URL que SimWrapper no puede leer.
    """
    output_dir = (output_dir or "").strip()
    if not output_dir:
        return False, "No hay directorio de salida para abrir en SimWrapper.", 0, None
    if not os.path.isdir(output_dir):
        return False, f"El directorio de salida no existe: {output_dir}", 0, None

    ok, message, _paths = ensure_simwrapper_outputs(output_dir)
    if ok is False:
        return False, message, 0, None

    try:
        port, stop = start_server(output_dir)
    except SimWrapperPortError as exc:
        return False, str(exc), 0, None
    except OSError as exc:
        return (False,
                f"No se pudo arrancar el servidor local de SimWrapper: {exc}",
                0, None)

    url = simwrapper_url(port, simwrapper_base_url(settings))
    if open_url is None:
        from qgis.PyQt.QtCore import QUrl
        from qgis.PyQt.QtGui import QDesktopServices

        open_url = lambda target: QDesktopServices.openUrl(QUrl(target))  # noqa: E731
    try:
        opened = open_url(url)
    except Exception:  # noqa: BLE001 - un fallo del navegador no deja sockets
        stop()
        raise
    if opened is False:
        stop()
        return (False,
                f"No se pudo abrir el navegador en {url}; el servidor local "
                "se cerró.", port, None)
    detail = f"SimWrapper: {url}"
    if port != SIMWRAPPER_PORT_FIRST:
        detail += (f" (el puerto {SIMWRAPPER_PORT_FIRST} estaba ocupado; se "
                   f"usa el slug {simwrapper_slug(port)})")
    if message:
        detail += f" ({message})"
    return True, detail, port, stop


class SimWrapperActions:
    """Abre la salida de la última corrida en SimWrapper (mixin del plugin)."""

    def _simwrapper_output_dir(self) -> str:
        """Salida del dock de ejecución o, si no hay dock, la última guardada."""
        dock = getattr(self, "run_dock", None)
        if dock is not None:
            output = getattr(dock, "_last_output", "") or ""
            widget = getattr(dock, "outputWidget", None)
            if not output and widget is not None:
                output = widget.filePath().strip()
            if output:
                return output
        from qgis.core import QgsSettings

        from .run_logic import load_run_paths

        return load_run_paths(QgsSettings())[1]

    def _stop_simwrapper_server(self):
        """Apaga el servidor abierto por la acción (idempotente)."""
        stop = getattr(self, "simwrapper_stop", None)
        self.simwrapper_stop = None
        self.simwrapper_port = 0
        if stop is None:
            return
        try:
            stop()
        except Exception:  # noqa: BLE001 - nunca romper el unload
            pass

    def _open_simwrapper_output(self, _checked=False):
        """«Abrir salida en SimWrapper»: YAML + servidor local + navegador."""
        try:
            output = self._simwrapper_output_dir()
            if not output:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No hay una carpeta de salida de simulación: ejecuta "
                    "MATSim o elige la salida en el panel de ejecución.")
                return
            if not os.path.isdir(output):
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"El directorio de salida no existe: {output}")
                return
            # Re-start seguro: nunca se apilan servidores abiertos.
            self._stop_simwrapper_server()
            ok, message, port, stop = open_simwrapper(output)
            if not ok:
                self.iface.messageBar().pushWarning("QGIS2MATSim", message)
                return
            self.simwrapper_stop = stop
            self.simwrapper_port = int(port)
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            from qgis.core import Qgis, QgsMessageLog

            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim",
                f"No se pudo abrir la salida en SimWrapper: {exc}")
