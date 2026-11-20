"""Herramienta de mapa «Dividir link en un punto» (F5.4).

`QgsMapTool` mínimo: entrega cada clic en coordenadas del CANVAS (el handler
las lleva a la capa) y sale con Esc. La lógica del corte vive en
`split_logic.py`; aquí solo está el pegamento con el canvas, para que el
handler siga siendo testeable sin un tool activo.
"""
from __future__ import annotations

from qgis.core import QgsCoordinateTransform, QgsPointXY, QgsProject
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt

#: Radio del clic, en píxeles del canvas, para buscar el link y el nodo.
CLICK_TOLERANCE_PIXELS = 12.0


def map_point_to_layer(canvas, layer, point: QgsPointXY) -> QgsPointXY:
    """Punto del canvas (``toMapCoordinates``) → CRS de la capa."""
    transform = QgsCoordinateTransform(
        canvas.mapSettings().destinationCrs(), layer.crs(),
        QgsProject.instance())
    return transform.transform(point)


def pixel_tolerance(canvas, layer,
                    pixels: float = CLICK_TOLERANCE_PIXELS) -> float:
    """``pixels`` del canvas expresados en unidades de la capa.

    `mapUnitsPerPixel` está en unidades del CRS del CANVAS; si la capa usa
    otro CRS hay que reproyectar el vector de 1 px, no reutilizar el número.
    """
    units = float(pixels) * float(canvas.mapSettings().mapUnitsPerPixel())
    origin = map_point_to_layer(canvas, layer, QgsPointXY(0.0, 0.0))
    edge = map_point_to_layer(canvas, layer, QgsPointXY(units, 0.0))
    dx = edge.x() - origin.x()
    dy = edge.y() - origin.y()
    scaled = (dx * dx + dy * dy) ** 0.5
    return scaled if scaled > 0 else units


class SplitLinkTool(QgsMapTool):
    """Captura el clic (y Esc) y delega en callbacks del plugin."""

    def __init__(self, canvas, on_click, on_cancel):
        super().__init__(canvas)
        self._on_click = on_click
        self._on_cancel = on_cancel
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._on_click(self.toMapCoordinates(event.pos()))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)
