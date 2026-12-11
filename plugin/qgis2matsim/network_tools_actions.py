"""Herramientas de edición avanzada de red (Hito 3.2, Oleada 3).

Los handlers journalizados («mover nodo», «crear vía bidireccional»,
«invertir sentido», «recablear link» y la recarga de capas) viven en
`NetworkEditsTools`
(network_edits_tools.py). Este módulo SOLO cablea la UI que faltaba:

- «Mover nodo»: `MoveNodeTool` captura un clic, lo reproyecta a la capa
  «MATSim nodes», busca el nodo más cercano dentro de la tolerancia en píxeles
  del canvas y delega en `NetworkEditsTools._move_network_node(node_id, x, y)`.
  Esc restaura el map tool anterior; el tool queda activo para mover varios
  nodos seguidos.
- «Crear vía bidireccional» e «Invertir sentido del link» se conectan
  directamente a los handlers existentes: aquí no se duplica lógica.

No hay lógica de red nueva: el journal, el recálculo de longitudes y el undo
R0 viven en `network_edits`/`matsimkit`.
"""

from qgis.core import Qgis, QgsMessageLog
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt

from .action_errors import report_action_error
from .session_layers import _layer_table, _nearest_node_id, _sibling_session_layer
from .split_tool import map_point_to_layer, pixel_tolerance


class MoveNodeTool(QgsMapTool):
    """Un clic = mover el nodo más cercano; Esc cancela y restaura el tool."""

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


class NetworkToolsActions:
    """Acciones de UI para mover nodos y lanzar las vías/sentidos (mixin)."""

    def _network_tool_layers(self):
        """``(gpkg, nodes, links)`` de la sesión activa, o ``(None, None, None)``."""
        from .edit_logic import layer_gpkg_path

        layer = self.iface.activeLayer()
        gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
        if layer is None or gpkg is None or _layer_table(layer) is None:
            return None, None, None
        table = _layer_table(layer)
        nodes = layer if table == "mk_nodes" \
            else _sibling_session_layer(layer, "mk_nodes")
        links = layer if table == "mk_links" \
            else _sibling_session_layer(layer, "mk_links")
        return gpkg, nodes, links

    # ------------------------------------------------------------ mover nodo

    def _toggle_move_node_tool(self, _checked=False):
        """Activa/desactiva el map tool «Mover nodo» (clic sobre un nodo)."""
        if getattr(self, "move_node_tool", None) is not None:
            self._finish_move_node_tool()
            return
        try:
            _gpkg, nodes, _links = self._network_tool_layers()
            if nodes is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim nodes» o «MATSim links» del "
                    "GeoPackage de sesión (necesita su capa hermana de nodos).")
                return
            if nodes.isEditable():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{nodes.name()}» está en edición: confirma o descarta "
                    "sus cambios antes de mover un nodo.")
                return
            canvas = self.iface.mapCanvas()
            self.move_node_nodes_layer = nodes
            self.move_node_previous_tool = canvas.mapTool()
            self.move_node_tool = MoveNodeTool(
                canvas, self._on_move_node_click, self._finish_move_node_tool)
            canvas.setMapTool(self.move_node_tool)
            self.iface.messageBar().pushInfo(
                "QGIS2MATSim",
                "Haz clic junto a un nodo para moverlo a esa posición "
                "(Esc para terminar).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "activar «Mover nodo»")

    def _on_move_node_click(self, point):
        """Snap al nodo más cercano y delega en el handler journalizado."""
        try:
            nodes = getattr(self, "move_node_nodes_layer", None)
            if nodes is None:
                self._finish_move_node_tool()
                return
            canvas = self.iface.mapCanvas()
            tolerance = pixel_tolerance(canvas, nodes)
            target = map_point_to_layer(canvas, nodes, point)
            node_id = _nearest_node_id(nodes, target, tolerance)
            if node_id is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "El clic no cae sobre ningún nodo «MATSim nodes»: acerca "
                    "el mapa o pulsa Esc y vuelve a intentarlo.")
                return
            self._move_network_node(node_id, target.x(), target.y())
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo mover el nodo: {exc}")

    def _finish_move_node_tool(self):
        """Desactiva el tool de mover nodo y restaura el map tool anterior."""
        if getattr(self, "move_node_tool", None) is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.move_node_tool
            previous = getattr(self, "move_node_previous_tool", None)
            self.move_node_tool = None
            self.move_node_previous_tool = None
            self.move_node_nodes_layer = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.move_node_tool = None
            self.move_node_previous_tool = None
            self.move_node_nodes_layer = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)
