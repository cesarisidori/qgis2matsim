"""Herramienta de mapa «Añadir parada» del editor de transporte público (F5.3).

`TransitStopsTool` captura los clics sobre el canvas y los entrega al dock en
el CRS de las paradas (``mk_stops``) cuando se conoce; así la búsqueda de la
parada más cercana se hace en las mismas unidades que sus coordenadas. Esc
cancela y el dock restaura la herramienta previa (no se toca la herramienta
anterior desde aquí: el orden de activación/restauración es del dock).
"""

from __future__ import annotations

from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsMessageLog, QgsPointXY, QgsProject, Qgis)
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt

LOG_TAG = "QGIS2MATSim"


class TransitStopsTool(QgsMapTool):
    """Clic izquierdo ⇒ ``on_click(point)``; Esc ⇒ ``on_cancel()``.

    ``target_crs`` es el CRS de ``mk_stops`` (o ``None`` si no hay capa de
    paradas cargada: entonces se entrega el punto del canvas tal cual).
    """

    def __init__(self, canvas, on_click, on_cancel, target_crs=None):
        super().__init__(canvas)
        self._on_click = on_click
        self._on_cancel = on_cancel
        self._target_crs = (QgsCoordinateReferenceSystem(target_crs)
                            if target_crs is not None else None)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def _point_in_target_crs(self, canvas_point: QgsPointXY):
        canvas = self.canvas()
        if canvas is None or self._target_crs is None:
            return canvas_point
        if not self._target_crs.isValid():
            return canvas_point
        destination = canvas.mapSettings().destinationCrs()
        if not destination.isValid() or destination == self._target_crs:
            return canvas_point
        transform = QgsCoordinateTransform(
            destination, self._target_crs, QgsProject.instance())
        return transform.transform(canvas_point)

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        try:
            point = self.toMapCoordinates(event.pos())
            self._on_click(self._point_in_target_crs(point))
        except Exception as exc:  # noqa: BLE001 - un clic no tumba QGIS
            QgsMessageLog.logMessage(
                f"TransitStopsTool: no se pudo procesar el clic: {exc}",
                LOG_TAG, Qgis.Warning)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)
