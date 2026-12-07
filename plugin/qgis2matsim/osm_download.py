"""Descarga directa de OpenStreetMap con OSMnx en un hilo de QGIS (Hito 15).

`OsmDownloadTask` descarga el grafo vial con OSMnx y lo guarda como
``.osm.xml``. Después, el diálogo lo entrega al flujo de conversión EXISTENTE
(`OsmConvertTask`): esta tarea no convierte nada ni duplica el pipeline.

Reglas del hito:

- **Sin ``import osmnx`` a nivel de módulo**: OSMnx arrastra geopandas,
  shapely y networkx; el plugin debe cargar (y arrancar) sin él. El import
  vive dentro de ``run()`` y su fallo se traduce a un mensaje que remite al
  botón «Instalar OSMnx» del asistente.
- ``run()`` corre en el hilo de trabajo: solo E/S y cálculo, nunca toca
  ``iface``/``QgsProject`` y jamás propaga excepciones.
- El XML se guarda con ``ox.save_graph_xml`` (o ``ox.io.save_graph_xml`` en
  versiones que lo exponen ahí) y se verifica que exista y no esté vacío.

El orden del bbox es el de OSMnx 2.x: ``(west, south, east, north)`` =
``(left, bottom, right, top)`` en EPSG:4326.
"""

from __future__ import annotations

import collections
import os
import threading
import time
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from .osm_download_logic import classify_download_error

LOG_TAG = "QGIS2MATSim"

#: Título de la tarea (visible en el gestor de tareas de QGIS).
TASK_TITLE = "Descargar red de OSM"

#: Líneas que conserva el worker (espejo de `osm_actions.LOG_MAX_LINES`).
LOG_MAX_LINES = 5000

SOURCE_PLACE = "place"
SOURCE_BBOX = "bbox"
SOURCE_POLYGON = "polygon"

#: Tipo de red de OSMnx: red vial para vehículos (la que espera MATSim).
NETWORK_TYPE = "drive"

_SOURCES = (SOURCE_PLACE, SOURCE_BBOX, SOURCE_POLYGON)


def polygon_from_wkt(wkt):
    """Geometría de Shapely para ``graph_from_polygon``.

    Shapely 2 expone ``from_wkt``; en 1.8 la vía equivalente es
    ``shapely.wkt.loads``. Se importa aquí (perezoso) porque shapely llega con
    OSMnx y no debe cargarse al abrir el plugin.
    """
    import shapely

    from_wkt = getattr(shapely, "from_wkt", None)
    if from_wkt is not None:
        return from_wkt(wkt)
    from shapely import wkt as shapely_wkt  # Shapely 1.8

    return shapely_wkt.loads(wkt)


class OsmDownloadTask(QgsTask):
    """Descarga un grafo de OSMnx y lo escribe como ``.osm.xml``.

    Atributos de resultado (leídos por el diálogo en el hilo GUI):

    - ``osm_path``: ruta del XML escrito (``""`` si falló/canceló).
    - ``error_msg``: mensaje accionable del fallo (``""`` si todo fue bien).
    - ``log_lines``: deque con el progreso (fases y errores).
    """

    #: Señal con cada línea de progreso (worker → GUI).
    log_line = pyqtSignal(str)

    def __init__(self, source, place="", bbox=None, polygon_wkt="",
                 target_path="", feedback=None):
        super().__init__(TASK_TITLE, QgsTask.CanCancel)
        self.source = str(source or "").strip()
        self.place = str(place or "").strip()
        #: (west, south, east, north) = (left, bottom, right, top) en EPSG:4326.
        #: No se acepta otro orden: `_validate` lo comprueba antes de descargar.
        self.bbox = tuple(bbox) if bbox is not None else None
        #: WKT de (Multi)Polygon ya en EPSG:4326 (lo transforma la GUI).
        self.polygon_wkt = str(polygon_wkt or "").strip()
        self.target_path = str(target_path or "").strip()
        self.feedback = feedback  # QgsFeedback opcional del diálogo
        self.osm_path = ""
        self.error_msg = ""
        self.finished_ok = None  # None: no llegó a ejecutarse
        self.duration_s = 0.0
        self.log_lines = collections.deque(maxlen=LOG_MAX_LINES)
        self._log_lock = threading.Lock()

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

    def _cancelled(self):
        self.finished_ok = False
        self.error_msg = "Descarga cancelada por el usuario."
        self._append_line(f"[cancelación] {self.error_msg}")
        return False

    # ---------------------------------------------------------- validar

    def _validate(self):
        """Primer error accionable de los parámetros (``""`` = válido)."""
        if self.source not in _SOURCES:
            return (f"Fuente de descarga desconocida: '{self.source}'. Usa "
                    "lugar, extensión o polígono.")
        if not self.target_path:
            return "No hay ruta destino para el .osm.xml descargado."
        if self.source == SOURCE_PLACE and not self.place:
            return "Escribe un nombre de lugar (p. ej. «Rosario, Santa Fe»)."
        if self.source == SOURCE_BBOX:
            if self.bbox is None or len(self.bbox) != 4:
                return ("Falta la extensión del mapa: captúrala con «Usar "
                        "extensión del mapa».")
            west, south, east, north = (float(value) for value in self.bbox)
            if not (west < east and south < north):
                return ("La extensión capturada no tiene el orden "
                        "(oeste, sur, este, norte).")
        if self.source == SOURCE_POLYGON and not self.polygon_wkt:
            return ("Falta el polígono: elige una capa y usa «Usar polígono "
                    "seleccionado».")
        return ""

    # ---------------------------------------------------------- ejecución

    def run(self):  # noqa: D401 - contrato de QgsTask
        """Descarga y guarda el XML; hilo de trabajo, sin GUI. Nunca lanza."""
        started = time.monotonic()
        try:
            if self._cancel_requested():
                return self._cancelled()
            error = self._validate()
            if error:
                return self._fail(error)

            self._append_line("[osmnx] importando OSMnx")
            try:
                import osmnx as ox
            except Exception as exc:  # noqa: BLE001 - ImportError real o
                # dependencia rota (geopandas/shapely): el texto decide el
                # mensaje («no module named osmnx» → instalar; otro → causa).
                return self._fail(classify_download_error(
                    f"{type(exc).__name__}: {exc}"))
            self.setProgress(10)
            if self._cancel_requested():
                return self._cancelled()

            try:
                os.makedirs(os.path.dirname(os.path.abspath(
                    self.target_path)), exist_ok=True)
            except OSError as exc:
                return self._fail(
                    f"No se pudo crear la carpeta del .osm.xml: {exc}")

            self._append_line(
                "[osmnx] descargando grafo "
                f"(network_type={NETWORK_TYPE})")
            self.setProgress(25)
            graph = self._download_graph(ox, started)
            if graph is None:
                return False  # el error ya está puesto por el worker
            self.setProgress(70)
            if self._cancel_requested():
                return self._cancelled()

            self._append_line(
                f"[osmnx] guardando XML en '{self.target_path}'")
            self._save_xml(ox, graph)
            self.setProgress(95)
            if self._cancel_requested():
                return self._cancelled()

            if (not os.path.isfile(self.target_path)
                    or os.path.getsize(self.target_path) <= 0):
                return self._fail(
                    "OSMnx no escribió el .osm.xml (archivo ausente o vacío): "
                    "revisa la salida del registro y reintenta.")
            self.osm_path = self.target_path
            self.finished_ok = True
            self.duration_s = round(time.monotonic() - started, 1)
            self.setProgress(100)
            self._append_line(
                f"[fin] archivo descargado: '{self.osm_path}' "
                f"({self.duration_s} s).")
            return True
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.finished_ok = False
            self.duration_s = round(time.monotonic() - started, 1)
            self.error_msg = classify_download_error(
                f"{type(exc).__name__}: {exc}")
            self._append_line(f"[error] {self.error_msg}")
            QgsMessageLog.logMessage(
                f"Error al descargar de OSM: {exc}\n{traceback.format_exc()}",
                LOG_TAG, Qgis.Critical)
            return False

    def _download_graph(self, ox, started):
        """Llama a la función de OSMnx de la fuente; ``None`` si falló."""
        try:
            # ``simplify=False`` OBLIGATORIO en las tres fuentes:
            # ``ox.save_graph_xml`` rechaza los grafos simplificados
            # (``GraphSimplificationError: Graph must be unsimplified to
            # save as OSM XML``). Guardar primero y «des-simplificar» después
            # no sirve: la simplificación ya perdió la topología original.
            if self.source == SOURCE_PLACE:
                return ox.graph_from_place(
                    self.place, network_type=NETWORK_TYPE, simplify=False)
            if self.source == SOURCE_POLYGON:
                polygon = polygon_from_wkt(self.polygon_wkt)
                return ox.graph_from_polygon(
                    polygon, network_type=NETWORK_TYPE, simplify=False)
            # OSMnx 2.x: (west, south, east, north) = (left, bottom, right,
            # top). El bbox llega ya normalizado y en EPSG:4326.
            return ox.graph_from_bbox(
                bbox=self.bbox, network_type=NETWORK_TYPE, simplify=False)
        except Exception as exc:  # noqa: BLE001 - mensaje accionable
            self.finished_ok = False
            self.duration_s = round(time.monotonic() - started, 1)
            self.error_msg = classify_download_error(
                f"{type(exc).__name__}: {exc}")
            self._append_line(f"[error] {self.error_msg}")
            return None

    def _save_xml(self, ox, graph):
        """Guarda con la API de OSMnx; error claro si la versión no la expone."""
        save = getattr(ox, "save_graph_xml", None)
        if save is None:
            io_module = getattr(ox, "io", None)
            save = getattr(io_module, "save_graph_xml", None)
        if save is None:
            raise RuntimeError(
                "La versión de OSMnx instalada no expone save_graph_xml: "
                "instala OSMnx 2.x con «Instalar OSMnx» del asistente.")
        save(graph, filepath=self.target_path)

    def _fail(self, message):
        """Fallo previsto ya redactado para el usuario (sin traceback)."""
        self.finished_ok = False
        self.error_msg = str(message)
        self._append_line(f"[error] {self.error_msg}")
        return False


__all__ = ["LOG_TAG", "NETWORK_TYPE", "OsmDownloadTask", "SOURCE_BBOX",
           "SOURCE_PLACE", "SOURCE_POLYGON", "TASK_TITLE",
           "polygon_from_wkt"]
