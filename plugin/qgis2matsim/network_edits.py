"""Acciones de edición de red (F5): journal y deshacer/rehacer.

`NetworkEdits` reúne «Registrar ediciones de red» (buffer de la capa de red →
journal) y «Deshacer/Rehacer ediciones de red». Las herramientas interactivas
(corte de un link, movimiento de nodo, vía bidireccional, inversión de
sentido y recableo de un extremo) viven en `network_edits_tools.py` (`NetworkEditsTools`), que reutiliza
la API pública de abajo. Todo corre en el hilo GUI: opera sobre el buffer de
edición y las tablas del GPKG de sesión, nunca desde un worker. La
excepción es «Registrar ediciones de red»: el hilo GUI solo materializa
el buffer en datos planos y el journal pesado corre en un `QgsTask`
(progreso + cancelación), confirmando la capa de vuelta en el hilo GUI.

La API reutilizable vive en `apply_node_move`, `apply_bidirectional_link`,
`apply_reverse_link` y `apply_reconnect_link`: abren `Scenario.edit_session`, journalizan la operación,
sincronizan ``mk_nodes``/``mk_links`` y confirman de forma ATÓMICA (ante un
fallo de sync se revierte el journal con `rollback_journal_since`).
"""

import math

from qgis.core import (Qgis, QgsFeatureRequest, QgsMessageLog)

from .action_errors import report_action_error
from .edit_logic import (attr_text, format_rejections, format_undo_result,
                         facility_create_rows, facility_delete_rows,
                         facility_edit_rows, layer_gpkg_path,
                         link_create_rows, link_edit_rows, link_delete_rows,
                         node_create_rows, node_delete_rows, session_table)
from .session_layers import _pythonize


def _committed_ids(layer, fids):
    """``{fid: id CONFIRMADO}`` de un lote de fids en UNA pasada al provider.

    El id sale del PROVIDER (valor confirmado), no del buffer: si el
    usuario cambió el id en esta edición, el journal debe apuntar a la
    entidad que existe en la red. Un `QgsFeatureRequest` por fid (el
    camino histórico) congelaba la GUI con decenas de miles de cambios.
    Los fids que ya no existen quedan en ``None``.
    """
    result = {fid: None for fid in fids}
    if not result:
        return result
    request = QgsFeatureRequest()
    request.setFlags(QgsFeatureRequest.NoGeometry)
    request.setFilterFids(list(result))
    for feature in layer.dataProvider().getFeatures(request):
        result[feature.id()] = _pythonize(feature["id"])
    return result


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


def _edit_buffer_counts(layer) -> dict:
    """Recuento del buffer de edición de una capa (snapshot de drift).

    Devuelve ``{"added", "deleted", "changed", "geoms"}``: si algún
    recuento cambia entre el lanzamiento del QgsTask y su ``done``, el
    buffer recibió ediciones nuevas que NO están en el plan journalizado
    y el commit automático se cancela (hallazgo del Revisor).
    """
    buffer = layer.editBuffer() if layer is not None else None
    if buffer is None:
        return {"added": 0, "deleted": 0, "changed": 0, "geoms": 0}
    return {
        "added": len(buffer.addedFeatures()),
        "deleted": len(buffer.deletedFeatureIds()),
        "changed": len(buffer.changedAttributeValues()),
        "geoms": len(buffer.changedGeometries()),
    }


def _facility_reference_notes(gpkg: str, deletes: list) -> list:
    """Avisos de actividades de la población que referencian facilities borradas.

    La baja de una facility NO rompe la export (cada actividad lleva su
    propio link/x/y), pero el ``facility_id`` de esas actividades queda sin
    destinatario: el usuario debe verlo al registrar la baja, no al exportar.
    Lee el GPKG con sqlite3 directo (hilo GUI, una query por baja).
    """
    import sqlite3

    if not deletes or not gpkg:
        return []
    try:
        conn = sqlite3.connect(gpkg)
    except sqlite3.Error:
        return []
    notes: list[str] = []
    try:
        for entry in deletes:
            facility_id = entry["facility_id"]
            row = conn.execute(
                "SELECT COUNT(*) FROM mk_activities WHERE facility_id = ?",
                (facility_id,)).fetchone()
            count = int(row[0]) if row else 0
            if count:
                notes.append(
                    f"la facility '{facility_id}' tiene {count} actividad(es) "
                    "de la población que la referencian (el export las "
                    "mantiene con su link/x/y; su facility_id queda sin "
                    "destinatario)")
        return notes
    except sqlite3.Error:
        return notes
    finally:
        conn.close()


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

        El trabajo pesado corre en un QgsTask (hilo worker); en GUI solo
        se materializa el buffer. Mientras la tarea vive, la acción
        queda en guardia de reentrada y el buffer NO se toca: si el
        usuario edita algo durante el registro, el commit automático se
        cancela y se avisa (esos cambios nuevos no están en el journal).
        """
        try:
            if getattr(self, "_network_edits_running", False):
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "Ya hay un registro de ediciones en curso (QgsTask): "
                    "esperá a que termine antes de lanzar otro.")
                return
            layer = self.iface.activeLayer()
            gpkg = layer_gpkg_path(layer.source()) if layer is not None else None
            table = session_table(layer.source()) if layer is not None else None
            if layer is None or gpkg is None or table is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "Activa una capa «MATSim links», «MATSim nodes» o "
                    "«MATSim facilities» del GPKG importado antes de "
                    "registrar ediciones (la capa activa no es de un "
                    "GeoPackage de sesión).")
                return
            buffer = layer.editBuffer()
            if buffer is None:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no está en edición: activa «Conmutar "
                    "edición», cambia los atributos en la tabla o dibuja y "
                    "vuelve a ejecutar «Registrar ediciones de red».")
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
            facility_moves: list[dict] = []
            move_rejected: list[dict] = []
            edits: list[dict] = []
            edit_rejected: list[dict] = []
            if table == "mk_links":
                creates, create_rejected = link_create_rows(created_plain,
                                                            created_ids)
                plain = {fid: {names[index]: value
                               for index, value in per_field.items()}
                         for fid, per_field in changed.items()}
                # ids del PROVIDER (confirmados) en una sola pasada: ver
                # `_committed_ids` (el cambio de id ya se rechaza como
                # topología en link_edit_rows).
                link_ids = _committed_ids(layer, plain)
                edits, edit_rejected = link_edit_rows(plain, link_ids)
                # Bajas: ids confirmados del provider para borrados
                link_ids_deleted = _committed_ids(layer, deleted)
                deletes, delete_rejected = link_delete_rows(link_ids_deleted)
            elif table == "mk_facilities":
                # F5.2 Camino 2: facilities con journal completo. Los únicos
                # cambios registrables son ALTAS (dibujar un punto), MOVES
                # (x/y editados y/o geometría desplazada) y BAJAS: los demás
                # campos (attrs_json) se rechazan con motivo accionable.
                creates, create_rejected = facility_create_rows(
                    created_plain, created_ids)
                plain_changed = {fid: {names[index]: value
                                       for index, value in per_field.items()}
                                 for fid, per_field in changed.items()}
                changed_fids = sorted(set(changed) | set(changed_geometries))
                committed_facility_ids = _committed_ids(
                    layer, [fid for fid in changed_fids if fid not in added])
                # EDICIONES de link_id (linkId referenciado): el único campo
                # editable de una facility existente por ahora; edit_attr
                # journaliza el before/after del XML.
                facility_edits: list[dict] = []
                link_edits, link_edit_rejected = facility_edit_rows(
                    {fid: plain_changed[fid] for fid in changed_fids
                     if fid not in added and fid in plain_changed},
                    committed_facility_ids)
                facility_edits.extend(link_edits)
                create_rejected.extend(link_edit_rejected)
                facility_moves: list[dict] = []
                for fid in changed_fids:
                    if fid in added:
                        continue
                    values = plain_changed.get(fid, {})
                    geometry = changed_geometries.get(fid)
                    if geometry is None and not ({"x", "y"} & set(values)):
                        # solo link_id cambió (viaja como EDICIÓN) u otro
                        # campo rechazado por facility_edit_rows: no hay
                        # movimiento que registrar.
                        continue
                    geometry_point = None
                    if geometry is not None and not geometry.isEmpty():
                        geometry_point = geometry.asPoint()
                    explicit = {"x", "y"} <= set(values)
                    if explicit:
                        raw_x, raw_y = values["x"], values["y"]
                    elif geometry is not None:
                        if geometry_point is None:
                            move_rejected.append({
                                "fid": fid, "field": "facility",
                                "reason": "la geometría movida está vacía"})
                            continue
                        raw_x, raw_y = geometry_point.x(), geometry_point.y()
                    else:
                        raw_x, raw_y = values.get("x"), values.get("y")
                        if raw_x is None or raw_y is None:
                            request = QgsFeatureRequest(fid)
                            feats = list(
                                layer.dataProvider().getFeatures(request))
                            committed = feats[0] if feats else None
                            if committed is None:
                                move_rejected.append({
                                    "fid": fid, "field": "facility",
                                    "reason": "la facility ya no existe en "
                                              "la tabla"})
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
                            "reason": "coordenadas no numéricas al mover la "
                                      "facility"})
                        continue
                    if not (math.isfinite(x_value) and math.isfinite(y_value)):
                        move_rejected.append({
                            "fid": fid, "field": "x/y",
                            "reason": "coordenadas no finitas al mover la "
                                      "facility"})
                        continue
                    if explicit and geometry is not None:
                        if geometry_point is None or not (
                                math.isclose(x_value, geometry_point.x(),
                                             rel_tol=1e-9, abs_tol=1e-9)
                                and math.isclose(y_value, geometry_point.y(),
                                                 rel_tol=1e-9, abs_tol=1e-9)):
                            move_rejected.append({
                                "fid": fid, "field": "x/y",
                                "reason": "los x/y editados y la geometría "
                                          "movida de la facility discrepan: "
                                          "corrige uno de los dos"})
                            continue
                    facility_moves.append({
                        "fid": fid,
                        "facility_id": committed_facility_ids.get(fid),
                        "x": x_value, "y": y_value})
                facility_ids_deleted = _committed_ids(layer, deleted)
                deletes, delete_rejected = facility_delete_rows(
                    facility_ids_deleted)
                # las EDICIONES de facilities viajan por el mismo cauce que
                # las de red: edit_attrs_bulk sobre el doc "facilities".
                edits = facility_edits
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
                committed_node_ids = _committed_ids(
                    layer, [fid for fid in sorted(set(changed)
                                                  | set(changed_geometries))
                            if fid not in added])
                for fid in sorted(set(changed) | set(changed_geometries)):
                    if fid in added:
                        continue
                    node_id = committed_node_ids.get(fid)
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
                # Bajas de nodos: ids confirmados en una sola pasada
                node_ids_deleted = _committed_ids(layer, deleted)
                deletes, delete_rejected = node_delete_rows(node_ids_deleted)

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
            # Fallos de la hermana ya formateados (el worker no toca capas
            # ni conoce attr_text): misma normalización que
            # link_create_rows, para que un QVariant double no salga "9.0".
            sibling_drawn = {attr_text(value)
                             for value in sibling_ids.values()
                             if value is not None and str(value).strip() != ""}
            sibling_failed: list[str] = []
            for rejection in sibling_rejected:
                pending_id = sibling_ids.get(rejection["fid"])
                label = (f"nodo '{attr_text(pending_id)}'"
                         if pending_id not in (None, "")
                         else "un nodo dibujado")
                sibling_failed.append(f"{label}: {rejection['reason']}")

            # --- Trabajo pesado en un QgsTask (hilo worker) ---
            # Todo lo que sigue hasta `_run_background` corre en el hilo
            # GUI y SOLO materializa datos planos del buffer; el worker
            # abre la sesión, journaliza en UN commit con progreso y
            # cancelación, y `done`/`fail` (hilo GUI) confirman la capa.
            layer_snapshot = _edit_buffer_counts(layer)
            sibling_snapshot = (_edit_buffer_counts(sibling)
                                if sibling is not None else None)
            plan = {
                "table": table,
                "creates": creates,
                "edits": edits,
                "node_moves": node_moves,
                "facility_moves": facility_moves,
                "deletes": deletes,
                "sibling": sibling is not None,
                "sibling_creates": sibling_creates,
                "sibling_failed": sibling_failed,
                "sibling_drawn": sibling_drawn,
            }
            total_items = (len(sibling_creates) + len(creates) + len(edits)
                           + len(node_moves) + len(facility_moves)
                           + len(deletes))

            def work(task=None):
                """Worker: sesión + journal en lote, sin tocar capas QGIS."""
                from matsimkit import Scenario
                from matsimkit.storage import OperationCancelled

                def _progress(done_count):
                    if task is not None and total_items:
                        task.setProgress(
                            min(99, int(done_count * 100 / total_items)))

                def _cancelled():
                    return bool(task is not None and task.isCanceled())

                sc = Scenario.edit_session(gpkg)
                try:
                    if task is not None:
                        task.setProgress(0)
                    result = sc.register_network_edits(
                        plan, progress=_progress, is_cancelled=_cancelled)
                    result["cancelled"] = False
                    if task is not None:
                        task.setProgress(100)
                    return result
                except OperationCancelled as exc:
                    # register_network_edits ya revirtió la transacción:
                    # el journal queda EXACTAMENTE como antes del intento.
                    return {"failed": [], "node_altas": [],
                            "processed": exc.processed, "cancelled": True}
                finally:
                    sc.close()

            def done(result):
                """GUI: confirmar capas y pintar el resultado del registro."""
                self._network_edits_running = False
                if result.get("cancelled"):
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Registro de ediciones cancelado tras procesar "
                        f"{result.get('processed', 0)} ítem(es): NADA quedó "
                        "registrado en el journal y la capa sigue sin "
                        "confirmar; corrige lo que haga falta y reintenta.")
                    return
                failed = result.get("failed") or []
                node_altas = result.get("node_altas") or []
                if not (creates or edits or node_moves or facility_moves
                        or deletes or node_altas):
                    # Todo el buffer fue rechazado: no hay nada que journalizar
                    # NI que confirmar. Confirmar escribiría a ciegas los
                    # cambios rechazados en la tabla SIN journal.
                    self._network_edits_running = False
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"«{layer.name()}» no tenía cambios registrables: "
                        "NADA quedó registrado y la capa sigue sin confirmar. "
                        "Rechazos: " + format_rejections(
                            create_rejected + edit_rejected + delete_rejected
                            + move_rejected))
                    return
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
                # El buffer pudo cambiar mientras la tarea corría (el tool
                # queda editable): confirmarlo journalizaría a ciegas
                # cambios que NO están en el plan (hallazgo del Revisor).
                if _edit_buffer_counts(layer) != layer_snapshot:
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        f"«{layer.name()}» recibió ediciones NUEVAS mientras "
                        "se registraba el lote: esas NO están en el journal. "
                        "NADA se confirmó: volvé a ejecutar «Registrar "
                        "ediciones de red» para journalizarlas y confirmar "
                        "de una sola vez.")
                    return
                # M2: la marca es global — si un commit lanza, debe quedar
                # SIEMPRE apagada o silenciaría avisos de guardado directo de
                # cualquier capa por el resto de la sesión.
                set_journal_commit(True)
                try:
                    committed = layer.commitChanges()
                    sibling_committed = True
                    sibling_skipped = False
                    if node_altas and sibling is not None:
                        if sibling_snapshot is not None and \
                                _edit_buffer_counts(sibling) != sibling_snapshot:
                            # mismo criterio que la capa principal: la
                            # hermana confirma TODO su buffer, así que
                            # cambios nuevos no se confirman a ciegas.
                            self.iface.messageBar().pushCritical(
                                "QGIS2MATSim",
                                f"«{sibling.name()}» recibió altas/bajas "
                                "nuevas mientras se registraba: NO se "
                                "confirmó (sus nodos nuevos del plan ya "
                                "están en el journal; confirma o descarta "
                                "sus cambios a mano).")
                            sibling_committed = False
                            sibling_skipped = True
                        else:
                            sibling_committed = sibling.commitChanges()
                finally:
                    set_journal_commit(False)
                if committed and (node_moves or facility_moves):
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
                    if sibling_skipped:
                        problems.append(
                            f"«{sibling.name()}» (no se confirmó: cambió "
                            "durante el registro)")
                    else:
                        errors = "; ".join(sibling.commitErrors()
                                           or ["sin detalle"])
                        problems.append(f"«{sibling.name()}» ({errors})")
                if problems:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Registradas {len(creates) + len(node_altas)} alta(s), "
                        f"{len(edits)} cambio(s) y "
                        f"{len(node_moves) + len(facility_moves)} movimiento(s) "
                        "en el journal del GPKG, pero "
                        "QGIS no pudo confirmar " + " y ".join(problems)
                        + ": las tablas mk_* quedaron desincronizadas. Confirma "
                        "la capa a mano; NO reimportes sin confirmar "
                        "(reimportar recrea el GPKG y perdería el journal).")
                extra = (f" (+{len(node_altas)} alta(s) de nodos dibujados en "
                         f"«{sibling.name()}», capa hermana confirmada)"
                         if node_altas else "")
                message = (f"Registradas {len(creates)} alta(s), {len(edits)} "
                           f"cambio(s), {len(node_moves) + len(facility_moves)} "
                           f"movimiento(s) y {len(deletes)} baja(s){extra} en "
                           "el journal: el export los aplicará y la capa "
                           "quedó confirmada.")
                detail = format_rejections(create_rejected + edit_rejected
                                           + delete_rejected + move_rejected)
                if table == "mk_facilities" and deletes:
                    detail = "; ".join(filter(None, [
                        detail,
                        *_facility_reference_notes(
                            layer_gpkg_path(layer.source()), deletes)]))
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

            def fail(exc):
                self._network_edits_running = False
                report_action_error(self.iface, exc,
                                    "registrar las ediciones de red")

            self._network_edits_running = True
            self._run_background("Registrando ediciones de red",
                                 work, done, fail)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            self._network_edits_running = False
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
                # las facilities del journal (F5.2 Camino 2) también mutan
                # el árbol con undo/redo: la tabla se reescribe entera.
                sc.sync_facilities_table()
                sc.conn.commit()
            finally:
                sc.close()
            layer.reload()
            layer.triggerRepaint()
            from .session_layers import _sibling_session_layer

            for sibling_table in ("mk_nodes", "mk_facilities"):
                sibling = _sibling_session_layer(layer, sibling_table)
                if sibling is not None:
                    sibling.reload()
                    sibling.triggerRepaint()
            message = (f"Deshechas {format_undo_result(result)} del journal: "
                       "el export ya no las aplicará."
                       if undo else
                       f"Reaplicadas {format_undo_result(result)} del journal: "
                       "el export las aplicará de nuevo.")
            self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, f"{verb} las ediciones de red")
