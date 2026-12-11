"""Acciones de edición de red (F5): journal y deshacer/rehacer.

`NetworkEdits` reúne «Registrar ediciones de red» (buffer de la capa de red →
journal) y «Deshacer/Rehacer ediciones de red». Las herramientas interactivas
(corte de un link, movimiento de nodo, vía bidireccional, inversión de
sentido y recableo de un extremo) viven en `network_edits_tools.py` (`NetworkEditsTools`), que reutiliza
la API pública de abajo. Todo corre en el hilo GUI: opera sobre el buffer de
edición y las tablas del GPKG de sesión, nunca desde un worker.

La API reutilizable vive en `apply_node_move`, `apply_bidirectional_link`,
`apply_reverse_link` y `apply_reconnect_link`: abren `Scenario.edit_session`, journalizan la operación,
sincronizan ``mk_nodes``/``mk_links`` y confirman de forma ATÓMICA (ante un
fallo de sync se revierte el journal con `rollback_journal_since`).
"""

import math

from qgis.core import (Qgis, QgsFeatureRequest, QgsMessageLog)

from .action_errors import report_action_error
from .edit_logic import (attr_text, format_rejections, format_undo_result,
                         layer_gpkg_path, link_create_rows, link_edit_rows,
                         link_delete_rows, node_create_rows, node_delete_rows,
                         session_table)
from .session_layers import _pythonize


def _committed_id(layer, fid):
    """Id CONFIRMADO (provider) de un feature; ``None`` si ya no existe."""
    request = QgsFeatureRequest(fid)
    request.setFlags(QgsFeatureRequest.NoGeometry)
    feats = list(layer.dataProvider().getFeatures(request))
    feature = feats[0] if feats else None
    value = feature["id"] if feature is not None else None
    return _pythonize(value)


# --------------------------------------------------------- API journalizada

def _edit_session_apply(gpkg, operation, sync_tables, label: str,
                        group_id: str = "edit") -> dict:
    """Aplica ``operation(sc, gid)`` y sincroniza tablas de forma atómica.

    Captura el ``max(gid)`` previo: si el sync/commit falla DESPUÉS de
    journalizar, hace rollback SQLite + `rollback_journal_since` para dejar el
    GPKG y el árbol exactamente como antes del intento (mismo contrato que
    `split_logic.apply_split`).
    """
    from matsimkit import Scenario

    sc = Scenario.edit_session(gpkg)
    try:
        pre_max = sc.conn.execute(
            "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
        result = operation(sc, group_id)
        try:
            for name in sync_tables:
                getattr(sc, f"sync_{name}_table")()
            sc.conn.commit()
        except Exception as exc:
            sc.conn.rollback()
            sc.rollback_journal_since(pre_max)
            raise ValueError(
                f"{label} no se aplicó: falló la sincronización del GPKG "
                f"({exc}). El journal y el árbol quedaron como antes del "
                "intento; corrige la causa y vuelve a intentarlo.") from exc
        result["ignored"] = list((sc.journal_report or {}).get("ignored") or [])
        return result
    finally:
        sc.close()


def apply_node_move(gpkg: str, node_id: str, x, y,
                    group_id: str = "edit") -> dict:
    """Mueve un nodo en el GPKG de sesión y recalcula sus links (3.2).

    API reutilizable por un futuro tool de arrastre: la operación de journal
    (`Scenario.move_node`) actualiza ``<node x/y>`` y la ``length`` de TODOS
    los links incidentes, y aquí se reescriben ``mk_nodes``/``mk_links`` antes
    de confirmar. Devuelve ``{"node_id", "x", "y", "ignored"}``.
    """
    def operation(sc, gid):
        if not sc.move_node(node_id, x, y, group_id=gid):
            raise ValueError(
                f"el nodo '{node_id}' no existe en la red; no hay nada que "
                "mover.")
        return {"node_id": str(node_id), "x": x, "y": y}

    return _edit_session_apply(gpkg, operation, ("links", "nodes"),
                               "el movimiento del nodo", group_id)


def apply_bidirectional_link(gpkg: str, from_node_id: str, to_node_id: str,
                             attrs: dict | None = None,
                             ids: tuple[str, str] | None = None,
                             group_id: str = "edit") -> dict:
    """Crea A→B y B→A en el GPKG de sesión de forma atómica (3.2).

    Devuelve ``{"forward_id", "reverse_id", "ignored"}``. Los ids se generan
    con el patrón del plugin cuando ``ids`` es ``None``.
    """
    def operation(sc, gid):
        result = sc.add_bidirectional_link(
            from_node_id, to_node_id, attrs=attrs, ids=ids, group_id=gid)
        if result is None:
            raise ValueError(
                "la sesión no tiene la red cargada: no se pudo crear la vía "
                "bidireccional.")
        return result

    return _edit_session_apply(gpkg, operation, ("links",),
                               "la vía bidireccional", group_id)


def apply_reconnect_link(gpkg: str, link_id: str,
                         from_node: str | None = None,
                         to_node: str | None = None,
                         group_id: str = "edit") -> dict:
    """Reconecta un extremo de un link a otro nodo en el GPKG (3.2).

    Recableo manual (sin borrar ni recrear el link): journaliza el cambio
    from/to con la length recalculada, sincroniza ``mk_links`` (la geometría
    se reconstruye desde los nodos nuevos) y confirma de forma atómica.
    Devuelve ``{"link_id", "from", "to", "length", "ignored"}``.
    """
    def operation(sc, gid):
        result = sc.reconnect_link(link_id, from_node=from_node,
                                   to_node=to_node, group_id=gid)
        if result is False:
            raise ValueError(
                f"el link '{link_id}' no existe en la red; no hay extremos "
                "que recablear.")
        if result is True:
            raise ValueError(
                f"el link '{link_id}' ya conecta esos nodos: el recableo no "
                "cambiaría nada.")
        return {"link_id": str(link_id), **result}

    return _edit_session_apply(gpkg, operation, ("links",),
                               "el recableo del link", group_id)


def apply_reverse_link(gpkg: str, link_id: str,
                       group_id: str = "edit") -> dict:
    """Invierte el sentido de un link en el GPKG de sesión (3.2).

    Devuelve ``{"link_id", "ignored"}``. `sync_links_table` reconstruye la
    geometría del sentido nuevo desde los nodos.
    """
    def operation(sc, gid):
        if not sc.reverse_link(link_id, group_id=gid):
            raise ValueError(
                f"el link '{link_id}' no existe en la red; no hay sentido que "
                "invertir.")
        return {"link_id": str(link_id)}

    return _edit_session_apply(gpkg, operation, ("links",),
                               "la inversión del sentido", group_id)


class NetworkEdits:
    """Slots de edición de red (mixin de `MatsimPlugin`): journal y undo."""

    # ------------------------------------------------------- edición de red

    def _register_network_edits(self, _checked=False):
        """«Registrar ediciones de red»: buffer de la capa de red → journal.

        El usuario edita capacity/freespeed/length/permlanes/modes en la tabla
        de atributos de «MATSim links» (mk_links del GPKG de sesión) o DIBUJA
        nodos/links en «MATSim nodes»/«MATSim links»; esta acción journaliza
        los cambios SIN CONFIRMAR en el mismo GPKG (`Scenario.edit_session`:
        solo parsea la red, no el escenario entero) y confirma la capa. Las
        EDICIONES viajan como siempre (R2: solo los cambios); las ALTAS viajan
        como creaciones (`Scenario.add_link`/`add_node`), así el export añade
        los <link>/<node> nuevos al XML. Si un link nuevo usa como extremos
        nodos DIBUJADOS sin registrar en la hermana «MATSim nodes», sus
        altas se journalizan en la misma sesión (antes que los links) y la
        capa hermana también se confirma (0.9.6). Topología e id se
        rechazan con motivo; la geometría no existe en el XML de red y
        solo se avisa. Si algo falla, el journal se revierte DE VERDAD
        (`rollback_journal_since`): cada add_*/edit_attr commitea su
        propio savepoint y close() NO deshace nada a medias.
        """
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links» o «MATSim nodes» del "
                    "GPKG importado antes de registrar ediciones (la capa "
                    "activa no es de un GeoPackage de sesión).")
                return
            buffer = layer.editBuffer()
            if buffer is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no está en edición: activa «Conmutar "
                    "edición», cambia capacity/freespeed/length/permlanes/modes "
                    "en la tabla de atributos o dibuja nodos/links y vuelve a "
                    "ejecutar «Registrar ediciones de red».")
                return
            changed = buffer.changedAttributeValues()
            added = buffer.addedFeatures()
            deleted = buffer.deletedFeatureIds()
            changed_geometries = buffer.changedGeometries()
            if not changed and not added and not deleted and not changed_geometries:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no tiene cambios sin guardar que "
                    "registrar.")
                return
            if changed_geometries and table == "mk_links":
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "La capa tiene geometrías de LINKS movidas: el XML de red "
                    "se define por nodos (from/to), no por geometría, y esos "
                    "cambios NO viajan al journal.")

            fields = layer.fields()
            names = {index: fields.at(index).name()
                     for index in range(fields.count())}
            # Altas: los attrs están en el PROPIO feature del buffer (los fids
            # negativos no existen en el provider todavía); el autollenado ya
            # llenó id/length/extremos si el usuario no los escribió.
            created_plain = {fid: {names[index]: feature.attribute(index)
                                   for index in range(fields.count())}
                             for fid, feature in added.items()}
            created_ids = {fid: values.get("id")
                           for fid, values in created_plain.items()}
            # Solo la rama de nodos los llena; se definen aquí para que el
            # mensaje/rechazos finales no dependan de la rama.
            node_moves: list[dict] = []
            move_rejected: list[dict] = []
            if table == "mk_links":
                creates, create_rejected = link_create_rows(created_plain,
                                                            created_ids)
                plain = {fid: {names[index]: value
                               for index, value in per_field.items()}
                         for fid, per_field in changed.items()}
                link_ids = {}
                for fid in plain:
                    # id del PROVIDER (valor confirmado), no del buffer: si el
                    # usuario cambió el id en esta edición, el journal debe
                    # apuntar al link que existe en la red; el cambio de id ya
                    # se rechaza como topología (link_edit_rows).
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None  # QVariant NULL (PyQt no lo convierte)
                    link_ids[fid] = value
                edits, edit_rejected = link_edit_rows(plain, link_ids)
                # Bajas: obtener ids del provider para features borrados
                link_ids_deleted = {}
                for fid in deleted:
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None
                    link_ids_deleted[fid] = value
                deletes, delete_rejected = link_delete_rows(link_ids_deleted)
            else:
                creates, create_rejected = node_create_rows(created_plain,
                                                            created_ids)
                edits, edit_rejected = [], []
                # Movimiento de nodos (3.2): x/y editados en la tabla mandan
                # (el commit de la capa los reescribe); si no, la geometría
                # desplazada. Los nodos NUEVOS (fid negativo) quedan fuera: su
                # alta ya trae x/y.
                plain_changed = {fid: {names[index]: value
                                       for index, value in per_field.items()}
                                 for fid, per_field in changed.items()}
                for fid in sorted(set(changed) | set(changed_geometries)):
                    if fid in added:
                        continue
                    node_id = _committed_id(layer, fid)
                    geometry = changed_geometries.get(fid)
                    values = plain_changed.get(fid, {})
                    explicit = {"x", "y"} <= set(values)
                    if geometry is None and not ({"x", "y"} & set(values)):
                        # otro campo (p.ej. id): no es un movimiento
                        continue
                    geometry_point = None
                    if geometry is not None and not geometry.isEmpty():
                        geometry_point = geometry.asPoint()
                    if explicit:
                        raw_x, raw_y = values["x"], values["y"]
                    elif geometry is not None:
                        if geometry_point is None:
                            move_rejected.append({
                                "fid": fid, "field": "nodo",
                                "reason": "la geometría movida está vacía"})
                            continue
                        raw_x, raw_y = geometry_point.x(), geometry_point.y()
                    else:
                        raw_x, raw_y = values.get("x"), values.get("y")
                        if raw_x is None or raw_y is None:
                            # solo se editó una de las dos: completar con el
                            # valor CONFIRMADO (el otro eje no cambió).
                            request = QgsFeatureRequest(fid)
                            feats = list(layer.dataProvider().getFeatures(request))
                            committed = feats[0] if feats else None
                            if committed is None:
                                move_rejected.append({
                                    "fid": fid, "field": "nodo",
                                    "reason": "el nodo ya no existe en la "
                                              "tabla"})
                                continue
                            if raw_x is None:
                                raw_x = committed["x"]
                            if raw_y is None:
                                raw_y = committed["y"]
                    try:
                        x_value, y_value = float(raw_x), float(raw_y)
                    except (TypeError, ValueError):
                        move_rejected.append({
                            "fid": fid, "field": "x/y",
                            "reason": "coordenadas no numéricas al mover el "
                                      "nodo"})
                        continue
                    if not (math.isfinite(x_value) and math.isfinite(y_value)):
                        move_rejected.append({
                            "fid": fid, "field": "x/y",
                            "reason": "coordenadas no finitas al mover el "
                                      "nodo"})
                        continue
                    if explicit and geometry is not None:
                        # El commit escribiría la geometría del buffer y los
                        # x/y de la tabla: si discrepan, la tabla quedaría
                        # inconsistente. Se rechaza en vez de elegir uno.
                        if geometry_point is None or not (
                                math.isclose(x_value, geometry_point.x(),
                                             rel_tol=1e-9, abs_tol=1e-9)
                                and math.isclose(y_value, geometry_point.y(),
                                                 rel_tol=1e-9, abs_tol=1e-9)):
                            move_rejected.append({
                                "fid": fid, "field": "x/y",
                                "reason": "los x/y editados y la geometría "
                                          "movida del nodo discrepan: corrige "
                                          "uno de los dos"})
                            continue
                    node_moves.append({"fid": fid, "node_id": node_id,
                                       "x": x_value, "y": y_value})
                # Bajas de nodos
                node_ids_deleted = {}
                for fid in deleted:
                    request = QgsFeatureRequest(fid)
                    request.setFlags(QgsFeatureRequest.NoGeometry)
                    feats = list(layer.dataProvider().getFeatures(request))
                    committed = feats[0] if feats else None
                    value = committed["id"] if committed is not None else None
                    if value is not None and hasattr(value, "isNull") \
                            and value.isNull():
                        value = None
                    node_ids_deleted[fid] = value
                deletes, delete_rejected = node_delete_rows(node_ids_deleted)

            from matsimkit import Scenario

            # Nodos dibujados SIN registrar en la capa hermana «MATSim
            # nodes»: si un link nuevo los usa como extremo, sus altas se
            # journalizan AQUÍ (misma sesión, ANTES que los links) en vez
            # de exigir al usuario registrar primero la otra capa. Como la
            # confirmación de la hermana es de TODO su buffer, TODAS sus
            # altas pendientes deben poder journalizarse.
            sibling = None
            sibling_creates: list[dict] = []
            sibling_rejected: list[dict] = []
            sibling_ids: dict = {}
            if table == "mk_links":
                from .session_layers import _pythonize, _sibling_session_layer
                sibling = _sibling_session_layer(layer, "mk_nodes")
                if sibling is not None and sibling.isEditable():
                    sbuffer = sibling.editBuffer()
                    sadded = sbuffer.addedFeatures() if sbuffer else {}
                    if sadded:
                        sfields = sibling.fields()
                        snames = {index: sfields.at(index).name()
                                  for index in range(sfields.count())}
                        splain = {fid: {snames[index]:
                                           feature.attribute(index)
                                       for index in range(sfields.count())}
                                  for fid, feature in sadded.items()}
                        sibling_ids = {fid: _pythonize(values.get("id"))
                                       for fid, values in splain.items()}
                        sibling_creates, sibling_rejected = node_create_rows(
                            splain, sibling_ids)

            sc = Scenario.edit_session(gpkg)
            # marca de atomicidad: cada add_*/edit_attr commitea SU savepoint,
            # así que un fallo a mitad NO lo deshace close() — el journal se
            # revierte explícitamente con rollback_journal_since (B1).
            pre_max = sc.conn.execute(
                "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
            try:
                doc = sc.docs["network"]
                failed: list[str] = []
                node_altas: list[dict] = []
                if table == "mk_links" and sibling is not None:
                    # extremos de los links nuevos que aún no existen en
                    # la red; si están dibujados en la hermana se
                    # registran aquí (0.9.6): add_link los exige.
                    needed = set()
                    for entry in creates:
                        for node_id in (entry["attrs"].get("from_id"),
                                        entry["attrs"].get("to_id")):
                            if node_id and node_id not in doc.nodes:
                                needed.add(node_id)
                    # misma normalización que link_create_rows (attr_text):
                    # str() crudo rompería con QVariant double ("9.0") o
                    # espacios.
                    drawn = {attr_text(value)
                             for value in sibling_ids.values()
                             if value is not None and str(value).strip() != ""}
                    if needed & drawn:
                        # confirmar la hermana compromete TODO su buffer:
                        # cualquier alta dibujada que no pueda journalizarse
                        # aborta el registro completo (nada a medias).
                        node_altas = sibling_creates
                        for rejection in sibling_rejected:
                            pending_id = sibling_ids.get(rejection["fid"])
                            label = (f"nodo '{attr_text(pending_id)}'"
                                     if pending_id not in (None, "")
                                     else "un nodo dibujado")
                            failed.append(f"{label}: {rejection['reason']}")
                        for entry in node_altas:
                            if entry["node_id"] in doc.nodes:
                                failed.append(f"{entry['node_id']}: id de "
                                              "nodo duplicado en la red")
                                continue
                            if not sc.add_node(entry["node_id"],
                                               entry["attrs"]):
                                failed.append(f"{entry['node_id']}: la red "
                                              "no aceptó el alta de nodo")
                for entry in creates:
                    eid = (entry["link_id"] if table == "mk_links"
                           else entry["node_id"])
                    attrs = entry["attrs"]
                    if eid in (doc.links if table == "mk_links"
                               else doc.nodes):
                        failed.append(f"{eid}: id duplicado en la red")
                        continue
                    if table == "mk_links":
                        faltan = [n for n in (attrs.get("from_id"),
                                              attrs.get("to_id"))
                                  if n not in doc.nodes]
                        if faltan:
                            failed.append(
                                f"{eid}: nodo(s) extremo(s) inexistente(s): "
                                + ", ".join(faltan)
                                + " — dibuja el nodo en «MATSim nodes» y "
                                "vuelve a ejecutar esta acción")
                            continue
                        ok = sc.add_link(eid, attrs)
                    else:
                        ok = sc.add_node(eid, attrs)
                    if not ok:
                        failed.append(f"{eid}: la red no aceptó el alta")
                for entry in edits:
                    if not sc.edit_attr("network", entry["link_id"],
                                        entry["attr"], entry["value"]):
                        failed.append(f"{entry['link_id']}: el link no existe "
                                      "en la red")
                # Movimientos de nodo (3.2): x/y + length de sus links.
                move_storage = move_srs = None
                if node_moves:
                    from matsimkit import storage as move_storage
                    from matsimkit.model import parse_epsg as move_parse_epsg

                    move_srs = (move_parse_epsg(sc.meta.crs)
                                if sc.meta.crs_confirmed else None)
                for move in node_moves:
                    if not move["node_id"]:
                        failed.append(
                            f"fid {move['fid']}: el nodo movido no tiene id "
                            "confirmado en la tabla")
                        continue
                    try:
                        applied_move = sc.move_node(
                            move["node_id"], move["x"], move["y"])
                    except ValueError as exc:
                        failed.append(f"{move['node_id']}: {exc}")
                        continue
                    if not applied_move:
                        failed.append(f"{move['node_id']}: el nodo no existe "
                                      "en la red para mover")
                        continue
                    # UPDATE dirigido (NO sync_nodes_table: reescribir la
                    # tabla completa chocaría con las ALTAS aún en el buffer
                    # de la capa, que se insertan al confirmar).
                    if move_srs:
                        sc.conn.execute(
                            "UPDATE mk_nodes SET x=?, y=?, geom=? WHERE id=?",
                            (float(move["x"]), float(move["y"]),
                             move_storage.point_blob(
                                 float(move["x"]), float(move["y"]), move_srs),
                             move["node_id"]))
                    else:
                        sc.conn.execute(
                            "UPDATE mk_nodes SET x=?, y=? WHERE id=?",
                            (float(move["x"]), float(move["y"]),
                             move["node_id"]))
                # Bajas: procesar deletes
                for entry in deletes:
                    if table == "mk_links":
                        if not sc.delete_link(entry["link_id"]):
                            failed.append(f"{entry['link_id']}: el link no existe "
                                          "en la red para borrar")
                    else:
                        try:
                            deleted = sc.delete_node(entry["node_id"])
                        except ValueError as exc:
                            # nodo con links incidentes: rechazo accionable,
                            # se acumula y el journal se revierte abajo.
                            failed.append(f"{entry['node_id']}: {exc}")
                            continue
                        if not deleted:
                            failed.append(f"{entry['node_id']}: el nodo no existe "
                                          "en la red para borrar")
                if not failed:
                    if node_moves:
                        # La longitud/geometría de los links solo llega a la
                        # tabla reescribiéndola: el buffer de la capa de NODOS
                        # no toca mk_links. mk_nodes se actualiza por id (arriba)
                        # para no chocar con las altas del buffer.
                        sc.sync_links_table()
                    sc.conn.commit()
                else:
                    # B1: revertir de verdad lo journalizado a medias (el
                    # reintento no debe chocar con ids duplicados).
                    sc.conn.rollback()
                    sc.rollback_journal_since(pre_max)
            finally:
                sc.close()
            if failed:
                detail = "; ".join(failed[:5])
                if len(failed) > 5:
                    detail += f" …y {len(failed) - 5} más"
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"No se pudo registrar {len(failed)} "
                    "alta(s)/cambio(s)/movimiento(s): "
                    f"{detail}. NADA quedó registrado y la capa sigue sin "
                    "confirmar: corrige y reintenta.")
                return
            from .session_layers import set_journal_commit
            # M2: la marca es global — si un commit lanza, debe quedar
            # SIEMPRE apagada o silenciaría avisos de guardado directo de
            # cualquier capa por el resto de la sesión.
            set_journal_commit(True)
            try:
                committed = layer.commitChanges()
                sibling_committed = True
                if node_altas and sibling is not None:
                    sibling_committed = sibling.commitChanges()
            finally:
                set_journal_commit(False)
            if committed and node_moves:
                # El UPDATE de mk_nodes por id no refresca el cache de la
                # capa (solo la tabla): recargar deja x/y/geometría a la vista.
                # Contrato de composición: `_reload_network_layers` lo aporta
                # NetworkEditsTools (network_edits_tools.py); mainPlugin
                # compone ambos mixins y MatsimPlugin nunca usa NetworkEdits
                # sin NetworkEditsTools.
                try:
                    self._reload_network_layers(layer)
                except Exception as exc:  # noqa: BLE001 - la recarga no es fatal
                    QgsMessageLog.logMessage(
                        f"no se pudieron recargar las capas tras mover nodos: "
                        f"{exc}", "QGIS2MATSim", Qgis.Warning)
            problems = []
            if not committed:
                errors = "; ".join(layer.commitErrors() or ["sin detalle"])
                problems.append(f"«{layer.name()}» ({errors})")
            if node_altas and sibling is not None and not sibling_committed:
                errors = "; ".join(sibling.commitErrors() or ["sin detalle"])
                problems.append(f"«{sibling.name()}» ({errors})")
            if problems:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"Registradas {len(creates) + len(node_altas)} alta(s), "
                    f"{len(edits)} cambio(s) y {len(node_moves)} movimiento(s) "
                    "en el journal del GPKG, pero "
                    "QGIS no pudo confirmar " + " y ".join(problems)
                    + ": las tablas mk_* quedaron desincronizadas. Confirma "
                    "la capa a mano; NO reimportes sin confirmar "
                    "(reimportar recrea el GPKG y perdería el journal).")
            extra = (f" (+{len(node_altas)} alta(s) de nodos dibujados en "
                     f"«{sibling.name()}», capa hermana confirmada)"
                     if node_altas else "")
            message = (f"Registradas {len(creates)} alta(s), {len(edits)} "
                       f"cambio(s), {len(node_moves)} movimiento(s) y "
                       f"{len(deletes)} baja(s){extra} en el "
                       "journal: el export los aplicará y la capa quedó "
                       "confirmada.")
            detail = format_rejections(create_rejected + edit_rejected
                                       + delete_rejected + move_rejected)
            if node_altas and sibling is not None:
                # M1: el commit de la hermana confirma TODO su buffer, pero
                # solo las ALTAS viajan al journal — el resto queda solo en
                # la tabla y hay que decirlo, no callarlo.
                sbuffer = sibling.editBuffer()
                drift = (0 if sbuffer is None else
                         len(sbuffer.deletedFeatureIds())
                         + len(sbuffer.changedAttributeValues())
                         + len(sbuffer.changedGeometries()))
                if drift:
                    detail = "; ".join(filter(None, [
                        detail,
                        f"{drift} cambio(s)/baja(s) de nodos YA "
                        "existentes confirmados en la tabla SIN journal "
                        "(el export mantiene el nodo original)"]))
            if detail:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim", f"{message} Rechazos: {detail}")
            else:
                self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc,
                                "registrar las ediciones de red")

    def _warn_ignored_replay(self, source):
        """Avisa de entradas del journal que el replay de red NO pudo aplicar.

        Acepta un `Scenario` (usa su ``journal_report``) o el dict que devuelve
        `split_logic.apply_split` (con la clave ``ignored``). Una entrada
        descartada deja el GPKG desincronizado del journal: el usuario debe ver
        el motivo, no descubrirlo al exportar.
        """
        report = getattr(source, "journal_report", None)
        if report is None and isinstance(source, dict):
            report = source
        ignored = (report or {}).get("ignored") or []
        if not ignored:
            return
        detail = "; ".join(
            f"{entry.get('entity_type')} '{entry.get('entity_id')}': "
            f"{entry.get('reason')}" for entry in ignored[:5])
        if len(ignored) > 5:
            detail += f" …y {len(ignored) - 5} más"
        self.iface.messageBar().pushWarning(
            "QGIS2MATSim",
            f"{len(ignored)} entrada(s) del journal no se pudieron reaplicar "
            f"({detail}): el GPKG puede quedar desincronizado del journal.")

    def _undo_network_edits(self, _checked=False):
        """«Deshacer ediciones de red»: revierte el grupo «edit» del journal."""
        self._reapply_network_edits("undo")

    def _redo_network_edits(self, _checked=False):
        """«Rehacer ediciones de red»: reaplica el grupo «edit» del journal."""
        self._reapply_network_edits("redo")

    def _reapply_network_edits(self, verb: str):
        """Deshacer/rehacer las ediciones registradas del GPKG de sesión.

        Usa `Scenario.undo_group`/`redo_group` (cada reversión/reaplicación se
        journaliza, así el export la reproduce) y reescribe ``mk_links`` desde
        la red; la capa de QGIS se recarga del GPKG. Exige la capa SIN
        edición: un buffer sin confirmar pisaría la tabla recién reescrita.
        """
        undo = verb == "undo"
        try:
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            if layer is None or gpkg is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"Activa la capa «MATSim links» del GPKG importado antes "
                    f"de {verb} ediciones (la capa activa no es de un "
                    "GeoPackage de sesión).")
                return
            if layer.isEditable():
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» está en edición: confirma o descarta "
                    f"sus cambios antes de {verb} ediciones (un buffer sin "
                    "confirmar pisaría la tabla reescrita).")
                return
            from matsimkit import Scenario

            sc = Scenario.edit_session(gpkg)
            self._warn_ignored_replay(sc)
            try:
                if undo:
                    result = sc.undo_group("edit")
                else:
                    result = sc.redo_group("edit")
                applied = result.get("reverted", result.get("reapplied", 0))
                if not applied and not result.get("skipped"):
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        ("No hay ediciones registradas que deshacer: aún no "
                         "se ejecutó «Registrar ediciones de red» sobre este "
                         "GPKG." if undo else
                         "No hay ediciones que rehacer: no se deshizo nada, "
                         "reaplicar es un no-op."))
                    return
                sc.sync_links_table()
                sc.sync_nodes_table()
                sc.conn.commit()
            finally:
                sc.close()
            layer.reload()
            layer.triggerRepaint()
            from .session_layers import _sibling_session_layer

            nodes = _sibling_session_layer(layer, "mk_nodes")
            if nodes is not None:
                nodes.reload()
                nodes.triggerRepaint()
            message = (f"Deshechas {format_undo_result(result)} del journal: "
                       "el export ya no las aplicará."
                       if undo else
                       f"Reaplicadas {format_undo_result(result)} del journal: "
                       "el export las aplicará de nuevo.")
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, f"{verb} las ediciones de red")
