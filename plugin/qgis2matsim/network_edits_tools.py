"""Herramientas interactivas de edición de red (F5) del plugin.

`NetworkEditsTools` aporta los slots y handlers de mapa del flujo de red:
«Dividir link en un punto» (F5.4), «Mover nodo», «Crear vía bidireccional»,
«Invertir sentido del link» y «Recablear link» (3.2). Capturan clics/Esc con
`QgsMapTool` y delegan la escritura en la API journalizada de
`network_edits.py` (`apply_node_move`, `apply_bidirectional_link`,
`apply_reverse_link`, `apply_reconnect_link`) y en `split_logic.apply_split`.

Todo corre en el hilo GUI: los handlers exigen capas de sesión SIN edición (un
buffer abierto pisaría las tablas que reescriben) y al terminar recargan las
capas de sesión.
"""

import math

from qgis.core import (Qgis, QgsFeatureRequest, QgsMessageLog)
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QMessageBox

from .action_errors import report_action_error
from .edit_logic import (LINK_DEFAULTS, attr_text, layer_gpkg_path,
                         next_numeric_id, session_table)
from .network_edits import (apply_bidirectional_link, apply_node_move,
                            apply_reconnect_link, apply_reverse_link)
from .quick_adjust_logic import _quoted
from .session_layers import _nearest_node_id, _pythonize
from .split_logic import (apply_split, count_referencing_facilities,
                          format_split_summary, nearest_link, split_plan)
from .split_tool import SplitLinkTool, map_point_to_layer, pixel_tolerance


def _default_link_attrs() -> dict[str, str]:
    """Atributos por defecto de un link nuevo, desde `LINK_DEFAULTS`.

    `LINK_DEFAULTS` guarda EXPRESIONES QGIS: los literales van entre comillas
    (``'car'``). Aquí se desnudan para pasarlos como valores al journal, de
    modo que un cambio en los defaults del formulario no obligue a mantener
    una segunda copia en esta acción.
    """
    attrs: dict[str, str] = {}
    for name, expression in LINK_DEFAULTS.items():
        text = str(expression).strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
            text = text[1:-1]
        attrs[name] = text
    return attrs


def _layer_ids(layer) -> list[str]:
    """Ids no vacíos de la capa (para `next_numeric_id`)."""
    request = QgsFeatureRequest()
    request.setFlags(QgsFeatureRequest.NoGeometry)
    request.setSubsetOfAttributes(["id"], layer.fields())
    ids: list[str] = []
    for feature in layer.getFeatures(request):
        text = attr_text(_pythonize(feature["id"]))
        if text:
            ids.append(text)
    return ids


def _node_coordinates(nodes_layer, node_id):
    """``(x, y)`` declarados/geométricos de un nodo, o ``None``.

    Prefiere las columnas ``x``/``y`` (las que materializa el export); si no
    son numéricas cae a la geometría del punto. La expresión usa el campo
    ``id`` (no recorre la capa entera) y el mismo escapado que
    ``quick_adjust_logic._quoted`` (comilla, barra invertida y controles).
    """
    request = QgsFeatureRequest().setFilterExpression(f"\"id\" = {_quoted(node_id)}")
    for feature in nodes_layer.getFeatures(request):
        x, y = _pythonize(feature["x"]), _pythonize(feature["y"])
        try:
            return float(x), float(y)
        except (TypeError, ValueError):
            geometry = feature.geometry()
            if geometry is None or geometry.isEmpty():
                return None
            point = geometry.asPoint()
            return float(point.x()), float(point.y())
    return None


class NetworkEditsTools:
    """Herramientas interactivas de edición de red (mixin de `MatsimPlugin`)."""

    def _split_network_link(self, _checked=False):
        """«Dividir link en un punto»: corte interactivo de un link (F5.4).

        Exige una capa de sesión activa y su hermana «MATSim links» SIN
        edición (un buffer abierto pisaría las tablas que reescribe el corte).
        Activa un `QgsMapTool` que captura un clic, calcula el link y el plan
        de corte y pide confirmación; la aplicación del plan (journal + tablas
        + recarga de AMBAS capas) la hace `_on_split_click`.
        """
        try:
            # relanzar la acción con el tool ya activo no debe apilar tools
            self._finish_split_tool()
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG importado antes de dividir un link (la capa activa "
                    "no es de un GeoPackage de sesión).")
                return
            from .layers import _sibling_session_layer

            links = (layer if table == "mk_links"
                     else _sibling_session_layer(layer, "mk_links"))
            nodes = (layer if table == "mk_nodes"
                     else _sibling_session_layer(layer, "mk_nodes"))
            if links is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se encontró la capa «MATSim links» del mismo "
                    "GeoPackage: el corte necesita el trazado para proyectar "
                    "el punto.")
                return
            if nodes is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se encontró la capa «MATSim nodes» del mismo "
                    "GeoPackage: el corte crea/reusa un nodo y necesita sus "
                    "ids.")
                return
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» está en edición: confirma o "
                        "descarta sus cambios antes de dividir un link (un "
                        "buffer sin confirmar pisaría las tablas reescritas).")
                    return
            canvas = self.iface.mapCanvas()
            self.split_previous_tool = canvas.mapTool()
            self.split_tool = SplitLinkTool(
                canvas,
                lambda point: self._on_split_click(point, links, nodes, gpkg),
                self._finish_split_tool)
            canvas.setMapTool(self.split_tool)
            self.iface.messageBar().pushInfo(
                "QGIS2MATSim",
                "Haz clic sobre el link que quieres dividir (Esc para "
                "cancelar).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc,
                                "activar «Dividir link en un punto»")

    def _on_split_click(self, point, links, nodes, gpkg):
        """Clic del map tool: busca el link, confirma el plan y lo aplica."""
        try:
            # La capa pudo ENTRAR en edición entre activar el tool y el clic:
            # un buffer sin confirmar pisaría las tablas que reescribe el corte,
            # así que se aborta y se desactiva el tool.
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» entró en edición: confirma o "
                        "descarta sus cambios antes de dividir un link. El "
                        "corte no se aplicó.")
                    self._finish_split_tool()
                    return
            canvas = self.iface.mapCanvas()
            layer_point = map_point_to_layer(canvas, links, point)
            hit = nearest_link(links, layer_point, pixel_tolerance(canvas, links))
            if hit is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No hay ningún link a menos de ~12 px del clic: pulsa "
                    "sobre el trazado o acerca el mapa.")
                return
            _fid, feature = hit
            plan = split_plan(links, nodes, feature, layer_point)
            if plan is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No se pudo calcular el corte: el link no tiene geometría "
                    "usable o no declara una length válida (> 0).")
                return
            if plan.get("reason"):
                self.iface.messageBar().pushWarning("QGIS2MATSim", plan["reason"])
                return
            facilities = count_referencing_facilities(gpkg, plan["link_id"])
            answer = QMessageBox.question(
                self.iface.mainWindow(), "QGIS2MATSim",
                format_split_summary(plan, facilities),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if answer != QMessageBox.StandardButton.Yes:
                self._finish_split_tool()
                return
            try:
                result = apply_split(gpkg, plan)
            except ValueError as exc:
                # DECISIÓN: el tool queda ARMADO tras un ValueError (plan
                # invalidado por un cambio de estado, p. ej. capas recargadas
                # o el link ya no existe). El usuario puede elegir otro link
                # o Esc; desactivarlo obligaría a relanzar la acción desde el
                # menú. Los errores inesperados van al except externo, que
                # tampoco desactiva para no romper un tool sano.
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", f"No se aplicó el corte: {exc}")
                return
            self._warn_ignored_replay(result)
            for target in (links, nodes):
                target.reload()
                target.triggerRepaint()
            self._finish_split_tool()
            message = (
                f"Link '{result['first_id']}' dividido en el nodo "
                f"'{result['node_id']}': mitad-1 '{result['first_id']}' y "
                f"mitad-2 '{result['second_id']}' registradas en el journal.")
            if facilities:
                message += (f" {facilities} facility(ies) siguen enlazadas a "
                            f"'{result['first_id']}' (conserva el id).")
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo dividir el link: {exc}")

    def _finish_split_tool(self):
        """Desactiva el tool del corte y restaura el map tool anterior."""
        if self.split_tool is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.split_tool
            previous = self.split_previous_tool
            self.split_tool = None
            self.split_previous_tool = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.split_tool = None
            self.split_previous_tool = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)

    # -------------------------------- recarga de las capas de sesión

    def _reload_network_layers(self, layer):
        """Recarga la capa dada y sus hermanas de sesión (links/nodes)."""
        from .layers import _sibling_session_layer

        targets = [layer]
        for table in ("mk_links", "mk_nodes", "mk_facilities"):
            sibling = _sibling_session_layer(layer, table)
            if sibling is not None and sibling is not layer:
                targets.append(sibling)
        for target in targets:
            if target.isEditable():
                # recargar un buffer abierto descartaría cambios del usuario
                continue
            target.reload()
            target.triggerRepaint()

    # -------------------------------------- movimiento / vía / sentido (3.2)

    def _move_network_node(self, node_id, x, y, _checked=False):
        """Mueve un nodo vía journal (3.2), sin acción de menú todavía.

        API reutilizable por un futuro tool de arrastre: exige una capa de
        sesión activa SIN edición, aplica `apply_node_move` (x/y del nodo +
        length recalculada de TODOS sus links) y recarga nodos/links.
        """
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            if layer is None or gpkg is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim nodes» o «MATSim links» del "
                    "GPKG de sesión antes de mover un nodo.")
                return
            if layer.isEditable():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» está en edición: confirma o descarta "
                    "sus cambios antes de mover un nodo (el journal y la "
                    "tabla no pueden divergir).")
                return
            result = apply_node_move(gpkg, node_id, x, y)
            self._warn_ignored_replay(result)
            self._reload_network_layers(layer)
            self.iface.messageBar().pushSuccess(
                "QGIS2MATSim",
                f"Nodo '{result['node_id']}' movido a "
                f"({result['x']}, {result['y']}): sus links conectados "
                "recibieron la longitud nueva y el cambio quedó en el "
                "journal (undo byte-idéntico).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "mover el nodo")

    def _reverse_network_link(self, _checked=False):
        """Invierte el sentido del link seleccionado (3.2), sin menú aún.

        Exige la capa «MATSim links» (activa o hermana) SIN edición y
        EXACTAMENTE un link seleccionado. La operación journaliza el
        intercambio from/to; `sync_links_table` reconstruye la geometría del
        sentido nuevo.
        """
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG de sesión antes de invertir un sentido.")
                return
            links = layer
            if table != "mk_links":
                from .layers import _sibling_session_layer

                links = _sibling_session_layer(layer, "mk_links")
            if links is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No se encontró la capa «MATSim links» del mismo "
                    "GeoPackage: no hay link que invertir.")
                return
            if links.isEditable():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{links.name()}» está en edición: confirma o descarta "
                    "sus cambios antes de invertir un sentido.")
                return
            selected = links.selectedFeatures()
            if len(selected) != 1:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "Selecciona EXACTAMENTE un link en «MATSim links» para "
                    f"invertir su sentido (hay {len(selected)} seleccionados).")
                return
            link_id = attr_text(_pythonize(selected[0]["id"]))
            if not link_id:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "El link seleccionado no tiene id: corrige la fila antes "
                    "de invertir su sentido.")
                return
            result = apply_reverse_link(gpkg, link_id)
            self._warn_ignored_replay(result)
            self._reload_network_layers(links)
            self.iface.messageBar().pushSuccess(
                "QGIS2MATSim",
                f"Sentido del link '{result['link_id']}' invertido en el "
                "journal: la geometría se reconstruyó desde los nodos y el "
                "undo restaura el sentido original.")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "invertir el sentido del link")

    def _create_bidirectional_link(self, _checked=False):
        """«Crear vía bidireccional» (3.2): dos clics sobre nodos existentes.

        El tool captura el primer punto (A) y el segundo (B); el handler los
        SNAP-ea al nodo más cercano dentro de la tolerancia en píxeles del
        canvas, calcula la longitud euclídea entre sus coordenadas y crea
        A→B y B→A con los ids consecutivos del patrón del repo
        (`next_numeric_id`) y los defaults de «MATSim links». No se crean
        nodos: si un clic no cae sobre un nodo, se avisa y no se escribe nada.
        """
        try:
            self._finish_bidirectional_tool()
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG de sesión antes de crear una vía bidireccional.")
                return
            from .layers import _sibling_session_layer

            links = (layer if table == "mk_links"
                     else _sibling_session_layer(layer, "mk_links"))
            nodes = (layer if table == "mk_nodes"
                     else _sibling_session_layer(layer, "mk_nodes"))
            if links is None or nodes is None:
                missing = "links" if links is None else "nodes"
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"No se encontró la capa «MATSim {missing}» del mismo "
                    "GeoPackage: la vía bidireccional necesita ambas.")
                return
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» está en edición: confirma o "
                        "descarta sus cambios antes de crear la vía "
                        "bidireccional.")
                    return
            canvas = self.iface.mapCanvas()
            self.bidirectional_previous_tool = canvas.mapTool()
            self.bidirectional_tool = BidirectionalLinkTool(
                canvas,
                lambda first, second: self._on_bidirectional_click(
                    first, second, links, nodes, gpkg),
                self._on_bidirectional_first,
                self._finish_bidirectional_tool)
            canvas.setMapTool(self.bidirectional_tool)
            self.iface.messageBar().pushInfo(
                "QGIS2MATSim",
                "Haz clic en el nodo de ORIGEN (A) del tramo; después en el "
                "de DESTINO (B). Esc para cancelar.")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc,
                                "activar «Crear vía bidireccional»")

    def _on_bidirectional_first(self, _point):
        """Primer clic del tool: pide el segundo extremo."""
        self.iface.messageBar().pushInfo(
            "QGIS2MATSim",
            "Origen fijado. Haz clic en el nodo de DESTINO (B).")

    def _on_bidirectional_click(self, first, second, links, nodes, gpkg):
        """Resuelve el snap, calcula longitud/ids y aplica la vía."""
        try:
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» entró en edición: confirma o "
                        "descarta sus cambios. La vía no se creó.")
                    self._finish_bidirectional_tool()
                    return
            canvas = self.iface.mapCanvas()
            tolerance = pixel_tolerance(canvas, nodes)
            from_id = _nearest_node_id(
                nodes, map_point_to_layer(canvas, nodes, first), tolerance)
            to_id = _nearest_node_id(
                nodes, map_point_to_layer(canvas, nodes, second), tolerance)
            if from_id is None or to_id is None:
                missing = "el origen (A)" if from_id is None else "el destino (B)"
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"El clic de {missing} no cae sobre ningún nodo «MATSim "
                    "nodes»: acerca el mapa o crea/dibuja el nodo antes de "
                    "trazar la vía bidireccional (no se crean nodos aquí).")
                self._finish_bidirectional_tool()
                return
            if from_id == to_id:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "Los dos clics cayeron sobre el MISMO nodo: elige dos "
                    "nodos distintos para la vía bidireccional.")
                self._finish_bidirectional_tool()
                return
            start = _node_coordinates(nodes, from_id)
            end = _node_coordinates(nodes, to_id)
            if start is None or end is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "Alguno de los nodos no tiene x/y usables: la longitud de "
                    "la vía no se puede calcular. Corrige el nodo y reintenta.")
                self._finish_bidirectional_tool()
                return
            length = math.hypot(end[0] - start[0], end[1] - start[1])
            attrs = _default_link_attrs()
            attrs["length"] = attr_text(length)
            existing = _layer_ids(links)
            forward_id = next_numeric_id(existing)
            reverse_id = next_numeric_id([*existing, forward_id])
            result = apply_bidirectional_link(
                gpkg, from_id, to_id, attrs=attrs,
                ids=(forward_id, reverse_id))
            self._warn_ignored_replay(result)
            self._reload_network_layers(links)
            self._finish_bidirectional_tool()
            self.iface.messageBar().pushSuccess(
                "QGIS2MATSim",
                f"Vía bidireccional creada: '{result['forward_id']}' "
                f"({from_id}→{to_id}) y '{result['reverse_id']}' "
                f"({to_id}→{from_id}), length {attrs['length']}. Ambas altas "
                "quedaron en el journal.")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._finish_bidirectional_tool()
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim",
                f"No se pudo crear la vía bidireccional: {exc}")

    def _finish_bidirectional_tool(self):
        """Desactiva el tool de la vía y restaura el map tool anterior."""
        if getattr(self, "bidirectional_tool", None) is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.bidirectional_tool
            previous = getattr(self, "bidirectional_previous_tool", None)
            self.bidirectional_tool = None
            self.bidirectional_previous_tool = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.bidirectional_tool = None
            self.bidirectional_previous_tool = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)

    # ------------------------------------------ recableo manual (3.2)

    def _reconnect_network_link(self, _checked=False):
        """«Recablear link»: reconecta un extremo a otro nodo (3.2).

        Tool de DOS clics: el primero sobre el link CERCA del extremo a
        mover (el snap al trazado elige el extremo cuyo nodo queda más cerca
        del clic); el segundo sobre el nodo destino en «MATSim nodes». La
        escritura es journalizada (`apply_reconnect_link`): la length se
        recalcula y la geometría se reconstruye desde los nodos nuevos.
        """
        try:
            # relanzar la acción con el tool ya activo no debe apilar tools
            self._finish_reconnect_tool()
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG de sesión antes de recablear un link.")
                return
            from .layers import _sibling_session_layer

            links = (layer if table == "mk_links"
                     else _sibling_session_layer(layer, "mk_links"))
            nodes = (layer if table == "mk_nodes"
                     else _sibling_session_layer(layer, "mk_nodes"))
            if links is None or nodes is None:
                missing = "links" if links is None else "nodes"
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"No se encontró la capa «MATSim {missing}» del mismo "
                    "GeoPackage: el recableo necesita ambas.")
                return
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» está en edición: confirma o "
                        "descarta sus cambios antes de recablear un link "
                        "(un buffer sin confirmar pisaría las tablas "
                        "reescritas).")
                    return
            canvas = self.iface.mapCanvas()
            self.reconnect_previous_tool = canvas.mapTool()
            self.reconnect_tool = ReconnectLinkTool(
                canvas,
                lambda first, second: self._on_reconnect_click(
                    first, second, links, nodes, gpkg),
                self._on_reconnect_first,
                self._finish_reconnect_tool)
            canvas.setMapTool(self.reconnect_tool)
            self.iface.messageBar().pushInfo(
                "QGIS2MATSim",
                "Haz clic sobre el link CERCA del extremo que quieres mover; "
                "después sobre el nodo destino en «MATSim nodes». Esc para "
                "cancelar.")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc,
                                "activar «Recablear link»")

    def _on_reconnect_first(self, _point):
        """Primer clic del tool: pide el nodo destino (sin prevalidar aún).

        El link y el extremo se resuelven en el segundo clic: por eso los
        mensajes de error del segundo clic REINICIAN el tool (`reset()`), y
        el siguiente clic vuelve a ser un clic de link (no de nodo).
        """
        self.iface.messageBar().pushInfo(
            "QGIS2MATSim",
            "Link marcado provisionalmente. Haz clic en el nodo DESTINO "
            "del extremo a mover.")

    def _on_reconnect_click(self, first, second, links, nodes, gpkg):
        """Resuelve link/extremo del primer clic y nodo del segundo."""
        try:
            for target in (links, nodes):
                if target.isEditable():
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{target.name()}» entró en edición: confirma o "
                        "descarta sus cambios. El recableo no se aplicó.")
                    self._finish_reconnect_tool()
                    return
            canvas = self.iface.mapCanvas()
            hit = nearest_link(links,
                               map_point_to_layer(canvas, links, first),
                               pixel_tolerance(canvas, links))
            if hit is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "El primer clic no cae sobre ningún link «MATSim links» "
                    "a menos de ~12 px: pulsa sobre el trazado y acerca el "
                    "mapa. Empezá de nuevo: clic en el link, luego en el "
                    "nodo destino.")
                self._reset_reconnect_tool()
                return
            _fid, feature = hit
            link_id = attr_text(_pythonize(feature["id"]))
            if not link_id:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "El link no tiene id: corrige la fila antes de "
                    "recablearlo.")
                self._reset_reconnect_tool()
                return
            from_id = attr_text(_pythonize(feature["from_id"]))
            to_id = attr_text(_pythonize(feature["to_id"]))
            if not from_id or not to_id:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"El link '{link_id}' no declara from_id/to_id: no hay "
                    "extremo que recablear.")
                self._reset_reconnect_tool()
                return
            # extremo cuyo nodo queda más cerca del primer clic
            coords = {"from": _node_coordinates(nodes, from_id),
                      "to": _node_coordinates(nodes, to_id)}
            if coords["from"] is None or coords["to"] is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "Alguno de los nodos del link no tiene x/y usables: no "
                    "se puede decidir el extremo. Corrige el nodo y "
                    "reintenta.")
                self._reset_reconnect_tool()
                return
            click = map_point_to_layer(canvas, links, first)
            distances = {side: math.hypot(click.x() - xy[0],
                                          click.y() - xy[1])
                         for side, xy in coords.items()}
            side = min(distances, key=distances.get)
            target = _nearest_node_id(
                nodes, map_point_to_layer(canvas, nodes, second),
                pixel_tolerance(canvas, nodes))
            if target is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "El segundo clic no cae sobre ningún nodo «MATSim "
                    "nodes»: acerca el mapa y pulsa sobre el nodo destino. "
                    "Empezá de nuevo: clic en el link, luego en el nodo.")
                self._reset_reconnect_tool()
                return
            current = from_id if side == "from" else to_id
            other = to_id if side == "from" else from_id
            if target == current:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"El nodo destino es el MISMO '{target}' que ya "
                    f"conecta el link '{link_id}' por {side}: elige un nodo "
                    "distinto. Empezá de nuevo si querés otro link.")
                self._reset_reconnect_tool()
                return
            if target == other:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"El nodo destino '{target}' es el OTRO extremo del "
                    f"link '{link_id}': recablearlo ahí sería un self-loop. "
                    "Empezá de nuevo si querés otro link.")
                self._reset_reconnect_tool()
                return
            kwargs = {f"{side}_node": target}
            result = apply_reconnect_link(gpkg, link_id, **kwargs)
            self._warn_ignored_replay(result)
            self._reload_network_layers(links)
            self._finish_reconnect_tool()
            self.iface.messageBar().pushSuccess(
                "QGIS2MATSim",
                f"Link '{result['link_id']}' recableado: "
                f"{result['from']}→{result['to']} con length "
                f"{result['length']}. El cambio quedó en el journal.")
        except ValueError as exc:
            # DECISIÓN (patrón del corte): el tool queda ARMADO tras un
            # ValueError (estado cambiado, nodo desaparecido, link borrado);
            # el usuario puede reintentar u Esc.
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se aplicó el recableo: {exc}")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo recablear el link: {exc}")

    def _reset_reconnect_tool(self):
        """Reinicia el tool del recableo a su primer clic (sin desactivarlo)."""
        tool = getattr(self, "reconnect_tool", None)
        if tool is not None:
            tool.reset()

    def _finish_reconnect_tool(self):
        """Desactiva el tool del recableo y restaura el map tool anterior."""
        if getattr(self, "reconnect_tool", None) is None:
            return
        try:
            canvas = self.iface.mapCanvas()
            tool = self.reconnect_tool
            previous = getattr(self, "reconnect_previous_tool", None)
            self.reconnect_tool = None
            self.reconnect_previous_tool = None
            if canvas.mapTool() is tool:
                canvas.unsetMapTool(tool)
                if previous is not None:
                    canvas.setMapTool(previous)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self.reconnect_tool = None
            self.reconnect_previous_tool = None
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Warning)


class BidirectionalLinkTool(QgsMapTool):
    """Captura DOS clics (A y B) y Esc; delega en callbacks del plugin.

    Mismo pegamento mínimo que `split_tool.SplitLinkTool`: entrega puntos del
    CANVAS (el handler los reproyecta a la capa) y no conoce la lógica de red.
    El primer clic se guarda hasta el segundo; Esc cancela sin escribir.
    """

    def __init__(self, canvas, on_complete, on_first, on_cancel):
        super().__init__(canvas)
        self._on_complete = on_complete
        self._on_first = on_first
        self._on_cancel = on_cancel
        self._first = None
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = self.toMapCoordinates(event.pos())
        if self._first is None:
            self._first = point
            self._on_first(point)
            return
        first, self._first = self._first, None
        self._on_complete(first, point)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._first = None
            self._on_cancel()
            return
        super().keyPressEvent(event)


class ReconnectLinkTool(BidirectionalLinkTool):
    """Captura DOS clics (link+extremo, nodo destino) y Esc; 3.2.

    Reutiliza el pegamento de dos clics de `BidirectionalLinkTool`: entrega
    puntos del CANVAS (el handler los reproyecta a las capas) y no conoce la
    lógica de red. Añade `reset()`: vuelve a pedir el PRIMER clic cuando el
    handler rechaza el segundo, de modo que el usuario no tenga que repetir
    ambos clics (hallazgo del Revisor).
    """

    def reset(self):
        """Vuelve a pedir el PRIMER clic: el link/extremo no quedó fijado."""
        self._first = None
