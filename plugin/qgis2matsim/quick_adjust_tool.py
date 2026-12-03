"""Herramienta de mapa «Ajuste Rápido de Link» (F5.x).

`QgsMapTool` mínimo: entrega cada clic en coordenadas del CANVAS y busca
el link más cercano en la capa "Resultados" o de red para abrir el panel
de ajuste rápido. Sale con Esc.
"""

from __future__ import annotations

from qgis.core import (QgsCoordinateTransform, QgsFeatureRequest, QgsGeometry,
                       QgsPointXY, QgsProject)
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt

from .counts_layers import GEH_LAYER_NAME
from .counts_layers import is_network_layer, network_id_field
 #: Radio del clic, en píxeles del canvas, para buscar el link.

CLICK_TOLERANCE_PIXELS = 12.0

#: Nombres de capas que pueden ser objetivo del clic
TARGET_LAYER_NAMES = ("Resultados", GEH_LAYER_NAME)


def map_point_to_layer(canvas, layer, point: QgsPointXY) -> QgsPointXY:
    """Punto del canvas (``toMapCoordinates``) → CRS de la capa."""
    transform = QgsCoordinateTransform(
        canvas.mapSettings().destinationCrs(), layer.crs(),
        QgsProject.instance())
    return transform.transform(point)


def pixel_tolerance(canvas, layer,
                    pixels: float = CLICK_TOLERANCE_PIXELS) -> float:
    """``pixels`` del canvas expresados en unidades de la capa."""
    units = float(pixels) * float(canvas.mapSettings().mapUnitsPerPixel())
    origin = map_point_to_layer(canvas, layer, QgsPointXY(0.0, 0.0))
    edge = map_point_to_layer(canvas, layer, QgsPointXY(units, 0.0))
    dx = edge.x() - origin.x()
    dy = edge.y() - origin.y()
    scaled = (dx * dx + dy * dy) ** 0.5
    return scaled if scaled > 0 else units


def find_target_layer(project):
    """Encuentra la capa objetivo (Resultados o Calibración GEH) en el proyecto."""
    for name in TARGET_LAYER_NAMES:
        layers = project.mapLayersByName(name)
        if layers:
            layer = layers[0]
            if layer.isValid() and layer.geometryType() == 1:  # LineString
                return layer
    return None


def find_nearest_link(layer, point: QgsPointXY, tolerance: float):
    """Busca el link más cercano al punto en la capa dada."""
    if not layer or not layer.isValid():
        return None

    # Usar spatial index si está disponible
    index = getattr(layer, '_quick_adjust_spatial_index', None)
    if index is None:
        from qgis.core import QgsSpatialIndex
        index = QgsSpatialIndex(layer.getFeatures())
        layer._quick_adjust_spatial_index = index

    # Buscar candidatos en el bounding box expandido por tolerancia
    bbox = QgsGeometry.fromPointXY(point).buffer(tolerance, 1).boundingBox()
    candidate_ids = index.intersects(bbox)

    if not candidate_ids:
        return None

    # Encontrar el más cercano. Empate EXACTO (calle partida: el punto cae
    # sobre el trazo común de varios links) → gana el fid MENOR, para que el
    # resultado no dependa del orden arbitrario del set del índice.
    best_feature = None
    best_key = None

    for fid in candidate_ids:
        request = QgsFeatureRequest().setFilterFid(fid).setLimit(1)
        for feat in layer.getFeatures(request):
            geom = feat.geometry()
            if geom and not geom.isNull():
                dist = geom.distance(QgsGeometry.fromPointXY(point))
                key = (dist, fid)
                if best_key is None or key < best_key:
                    best_key = key
                    best_feature = feat

    if best_feature and best_key[0] <= tolerance:
        return best_feature
    return None


class QuickAdjustTool(QgsMapTool):
    """Captura el clic y delega en callback del plugin."""

    def __init__(self, canvas, on_click, on_cancel):
        super().__init__(canvas)
        self._on_click = on_click
        self._on_cancel = on_cancel
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._target_layer = None

    def activate(self):
        """Se llama al activar el tool: busca la capa objetivo."""
        self._target_layer = find_target_layer(QgsProject.instance())
        super().activate()

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if not self._target_layer:
            return

        # Punto del clic en coordenadas del canvas → CRS de la capa
        canvas_point = self.toMapCoordinates(event.pos())
        layer_point = map_point_to_layer(self.canvas(), self._target_layer, canvas_point)

        # Tolerancia en unidades de la capa
        tol = pixel_tolerance(self.canvas(), self._target_layer)

        # Buscar link más cercano
        feature = find_nearest_link(self._target_layer, layer_point, tol)
        if feature is not None:
            self._on_click(self._target_layer, feature)
        else:
            # No hay link cerca: solo avisar, no cancelar el tool
            from qgis.core import QgsMessageLog, Qgis
            QgsMessageLog.logMessage(
                "QuickAdjust: No hay link a ~12 px del clic",
                "QGIS2MATSim", Qgis.Info)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)