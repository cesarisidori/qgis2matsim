"""Operaciones journalizadas del journal de matsimkit.

Altas y bajas de link/node, cortes, movimiento de nodos, vía bidireccional,
inversión de sentido y recableo de un extremo a otro nodo: cada operación valida, muta el árbol en vivo y
journaliza en la MISMA transacción. `JournalOpsMixin` se compone en
`JournalMixin` (matsimkit.journal) con los mixins de replay/tablas; el
contrato del huésped (`docs`, `conn`, `meta`, `_removed_entities`,
`journal_report`) está documentado en `matsimkit.journal`. Sin qgis/PyQt.
"""

from __future__ import annotations

import math

from . import storage
from .io.xmlmini import MNode
from .model import Entity, TypedDoc, parse_epsg
from .journal_base import (
    _CREATE_ATTR_MAP,
    _append_entity,
    _find_param,
    _finite_number,
    _float_ok,
    _length_text,
    _next_numeric_id,
    _null_ctx,
    _numeric_text,
    _restore_entity,
)

#: Hito de progreso/cancelación del registro en lote: consultar al
#: llamante cada 512 ítems evita un callback por fila en un registro
#: de decenas de miles de features.
_BULK_STEP = 512


class JournalOpsMixin:
    """Operaciones journalizadas sobre el árbol en vivo (altas, bajas, cortes,
    movimientos, sentido y recableo de extremos)."""

    def _locate(self, fmt: str, entity_id: str):
        """(doc, entidad) por formato/id; (None, None) si no existe."""
        doc = self.docs.get(fmt)
        if doc is None:
            return None, None
        if fmt == "network":
            entity = doc.links.get(entity_id) or doc.nodes.get(entity_id)
        elif fmt == "facilities":
            entity = next((e for e in doc.facilities if e.id == entity_id), None)
        elif fmt == "population":
            # En streaming no hay nodos de persona que editar (población read-only).
            entity = None if getattr(doc, "streamed", False) else next(
                (e for e in doc.persons if e.id == entity_id), None)
        elif fmt == "transitSchedule":
            entity = doc.stops.get(entity_id) or next(
                (l for l in doc.lines if l.id == entity_id), None)
        else:
            entity = None
        return doc, entity

    def edit_attr(self, fmt: str, entity_id: str, attr: str, value: str,
                  group_id: str = "edit") -> bool:
        """Edita un atributo de entidad vía journal (C9): before/after + SAVEPOINT."""
        doc = self.docs.get(fmt)
        if doc is None:
            return False
        if fmt == "config":
            return self._edit_config(doc, entity_id, attr, value, group_id)
        doc, entity = self._locate(fmt, entity_id)
        if entity is None:
            return False
        before = dict(entity.node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            entity.set(attr, value)
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, doc.entity_type,
                                       entity_id, before, dict(entity.node.attrs))
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    def edit_attrs_bulk(self, fmt: str, edits, group_id: str = "edit",
                        progress=None, is_cancelled=None) -> list:
        """edita MUCHOS atributos con la MISMA semántica que `edit_attr` en lote.

        ``edits`` es una secuencia de tuplas ``(entity_id, attr, value)``.
        Cada entrada journaliza before/after EXACTAMENTE como el bucle de
        `edit_attr` (snapshot completo por entrada, en orden), pero las
        filas se escriben con UN `storage.journal_append_many` y el
        ``set_meta file:...:edited`` se escribe UNA sola vez, fuera del
        bucle — nada de CREATE TABLE/savepoint/commit por fila.

        Devuelve los ``entity_id`` que no existen en la red (los que
        `edit_attr` rechazaría con ``False``), en el orden de ``edits``.
        ``progress(processed)`` se llama en hitos (cada 512 ítems y al
        final) y ``is_cancelled()`` se consulta en los mismos hitos: si
        cancela, lanza `storage.OperationCancelled` SIN journalizar nada
        de este lote en disco (el llamante revierte su transacción; si
        este método abrió la suya, ya la revirtió antes de propagar).
        No hace commit si ya hay una transacción abierta: el dueño es
        el llamante (así el registro completo es un solo commit).
        """
        if fmt == "config":
            raise ValueError(
                "edit_attrs_bulk no cubre config (usa edit_attr: el journal "
                "de módulos journaliza <param>, no attrs de entidad).")
        edits = list(edits)
        doc = self.docs.get(fmt)
        if doc is None:
            return [entity_id for entity_id, _attr, _value in edits]
        failed: list = []
        applied = 0
        pending: list[tuple[str, str, str, dict, dict]] = []
        owns_tx = self.conn is not None and not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN")
        try:
            for index, (entity_id, attr, value) in enumerate(edits, 1):
                if is_cancelled is not None and (index - 1) % _BULK_STEP == 0 \
                        and is_cancelled():
                    raise storage.OperationCancelled(index - 1)
                _doc, entity = self._locate(fmt, entity_id)
                if entity is None:
                    failed.append(entity_id)
                else:
                    before = dict(entity.node.attrs)
                    entity.set(attr, value)
                    pending.append((group_id, doc.entity_type, entity_id,
                                    before, dict(entity.node.attrs)))
                    applied += 1
                if progress is not None and (
                        index % _BULK_STEP == 0 or index == len(edits)):
                    progress(index)
            if self.conn is not None and pending:
                storage.journal_append_many(self.conn, pending)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
                doc.info.edited = True
            elif applied:
                doc.info.edited = True
        except BaseException:
            if owns_tx and self.conn is not None:
                self.conn.rollback()
            raise
        if owns_tx and self.conn is not None:
            self.conn.commit()
        return failed

    def register_network_edits(self, plan: dict, progress=None,
                               is_cancelled=None) -> dict:
        """Registra en el journal un plan de edición de red (datos planos).

        Es el trabajo pesado de «Registrar ediciones de red» SIN QGIS:
        altas de nodos dibujados en la capa hermana (antes que los links,
        si un link nuevo los necesita), altas, ediciones de atributo en
        lote (`edit_attrs_bulk`), movimientos de nodo y bajas — en ese
        orden, con validación por fila y los MISMOS mensajes de rechazo
        que el bucle histórico. Todo corre en UNA transacción del GPKG:
        un solo commit si no hay fallos; rollback completo (transacción +
        `rollback_journal_since`) si hay fallos o si `is_cancelled()`
        pide parar (`storage.OperationCancelled`, sin journal a medias).
        La transacción es PROPIA solo si no había una abierta (`owns_tx`);
        con una transacción del llamante, el éxito NO commitea y el fallo
        sube como `RuntimeError` sin tocar su transacción. El rollback de
        la base NO restaura el árbol en memoria (`self.docs`): quien
        conserve la sesión tras un fallo/cancelación debe cerrarla y
        reabrirla (el plugin lo hace: `work` cierra la sesión en
        `finally`).

        ``plan`` (todo plain data, sin tocar capas): ``table``
        (``mk_links``/``mk_nodes``), ``creates`` (entradas
        ``{"link_id"|"node_id", "attrs"}``), ``edits``
        (``{"link_id", "attr", "value"}``), ``node_moves``
        (``{"fid", "node_id", "x", "y"}``), ``deletes``
        (``{"link_id"|"node_id"}``) y, para la hermana de nodos,
        ``sibling`` (bool), ``sibling_creates``, ``sibling_failed``
        (mensajes ya formateados) y ``sibling_drawn`` (ids dibujados).
        Requiere sesión con GPKG vivo (`Scenario.edit_session`).

        Devuelve ``{"failed": [...], "node_altas": [...],
        "processed": n}``: con fallos, ``failed`` trae los motivos y
        nada quedó registrado (``node_altas`` vacío).
        """
        if self.conn is None:
            raise ValueError(
                "register_network_edits requiere una sesión con GPKG "
                "(Scenario.edit_session).")
        table = plan.get("table") or "mk_links"
        if table == "mk_facilities":
            return self._register_facility_edits(plan, progress=progress,
                                                 is_cancelled=is_cancelled)
        creates = list(plan.get("creates") or [])
        edits = list(plan.get("edits") or [])
        node_moves = list(plan.get("node_moves") or [])
        deletes = list(plan.get("deletes") or [])
        processed = 0

        def _check_cancelled():
            if is_cancelled is not None and is_cancelled():
                raise storage.OperationCancelled(processed)

        def _advance():
            nonlocal processed
            processed += 1
            if progress is not None:
                progress(processed)

        # Cada add_*/edit/delete commitea SU savepoint en el camino
        # histórico; aquí un BEGIN exterior los anida y el commit es uno.
        # Igual que edit_attrs_bulk: la transacción es nuestra SOLO si no
        # había ninguna abierta; si el llamante tiene la suya, él la
        # revierte/commitea (hallazgo del Revisor: el rollback/commit
        # incondicional tiraba trabajo ajeno).
        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN")
        pre_max = self.conn.execute(
            "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
        node_altas: list[dict] = []
        failed: list[str] = []
        edits_base = 0
        try:
            doc = self.docs["network"]
            _check_cancelled()
            if table == "mk_links" and plan.get("sibling"):
                # extremos de los links nuevos que aún no existen en la
                # red; si están dibujados en la hermana se registran aquí
                # (0.9.6): add_link los exige.
                needed = set()
                for entry in creates:
                    for node_id in (entry["attrs"].get("from_id"),
                                    entry["attrs"].get("to_id")):
                        if node_id and node_id not in doc.nodes:
                            needed.add(node_id)
                drawn = set(plan.get("sibling_drawn") or ())
                if needed & drawn:
                    # confirmar la hermana compromete TODO su buffer:
                    # cualquier alta dibujada que no pueda journalizarse
                    # aborta el registro completo (nada a medias).
                    node_altas = list(plan.get("sibling_creates") or [])
                    failed.extend(plan.get("sibling_failed") or ())
                    for entry in node_altas:
                        _check_cancelled()
                        if entry["node_id"] in doc.nodes:
                            failed.append(f"{entry['node_id']}: id de "
                                          "nodo duplicado en la red")
                        elif not self.add_node(entry["node_id"],
                                               entry["attrs"]):
                            failed.append(f"{entry['node_id']}: la red "
                                          "no aceptó el alta de nodo")
                        _advance()
            for entry in creates:
                _check_cancelled()
                eid = (entry["link_id"] if table == "mk_links"
                       else entry["node_id"])
                attrs = entry["attrs"]
                if eid in (doc.links if table == "mk_links"
                           else doc.nodes):
                    failed.append(f"{eid}: id duplicado en la red")
                elif table == "mk_links":
                    faltan = [n for n in (attrs.get("from_id"),
                                          attrs.get("to_id"))
                              if n not in doc.nodes]
                    if faltan:
                        failed.append(
                            f"{eid}: nodo(s) extremo(s) inexistente(s): "
                            + ", ".join(faltan)
                            + " — dibuja el nodo en «MATSim nodes» y "
                            "vuelve a ejecutar esta acción")
                    elif not self.add_link(eid, attrs):
                        failed.append(f"{eid}: la red no aceptó el alta")
                elif not self.add_node(eid, attrs):
                    failed.append(f"{eid}: la red no aceptó el alta")
                _advance()
            edits_base = processed

            def _edits_progress(within):
                if progress is not None:
                    progress(edits_base + within)

            try:
                missing = self.edit_attrs_bulk(
                    "network",
                    [(e["link_id"], e["attr"], e["value"]) for e in edits],
                    progress=_edits_progress, is_cancelled=is_cancelled)
            except storage.OperationCancelled as exc:
                # el bulk cuenta dentro de su fase; aquí va global.
                raise storage.OperationCancelled(
                    edits_base + exc.processed) from exc
            processed = edits_base + len(edits)
            for link_id in missing:
                failed.append(f"{link_id}: el link no existe en la red")
            # Movimientos de nodo (3.2): x/y + length de sus links.
            move_srs = None
            if node_moves:
                move_srs = (parse_epsg(self.meta.crs)
                            if self.meta.crs_confirmed else None)
            for move in node_moves:
                _check_cancelled()
                if not move["node_id"]:
                    failed.append(
                        f"fid {move['fid']}: el nodo movido no tiene id "
                        "confirmado en la tabla")
                    _advance()
                    continue
                try:
                    applied_move = self.move_node(
                        move["node_id"], move["x"], move["y"])
                except ValueError as exc:
                    failed.append(f"{move['node_id']}: {exc}")
                    _advance()
                    continue
                if not applied_move:
                    failed.append(f"{move['node_id']}: el nodo no existe "
                                  "en la red para mover")
                    _advance()
                    continue
                # UPDATE dirigido (NO sync_nodes_table: reescribir la
                # tabla completa chocaría con las ALTAS aún en el buffer
                # de la capa, que se insertan al confirmar).
                if move_srs:
                    self.conn.execute(
                        "UPDATE mk_nodes SET x=?, y=?, geom=? WHERE id=?",
                        (float(move["x"]), float(move["y"]),
                         storage.point_blob(
                             float(move["x"]), float(move["y"]), move_srs),
                         move["node_id"]))
                else:
                    self.conn.execute(
                        "UPDATE mk_nodes SET x=?, y=? WHERE id=?",
                        (float(move["x"]), float(move["y"]),
                         move["node_id"]))
                _advance()
            # Bajas: procesar deletes
            for entry in deletes:
                _check_cancelled()
                if table == "mk_links":
                    if not self.delete_link(entry["link_id"]):
                        failed.append(f"{entry['link_id']}: el link no existe "
                                      "en la red para borrar")
                else:
                    try:
                        deleted = self.delete_node(entry["node_id"])
                    except ValueError as exc:
                        # nodo con links incidentes: rechazo accionable,
                        # se acumula y el journal se revierte abajo.
                        failed.append(f"{entry['node_id']}: {exc}")
                        _advance()
                        continue
                    if not deleted:
                        failed.append(f"{entry['node_id']}: el nodo no existe "
                                      "en la red para borrar")
                _advance()
            if failed:
                if owns_tx:
                    # B1: revertir de verdad lo journalizado a medias (el
                    # reintento no debe chocar con ids duplicados).
                    self.conn.rollback()
                    self.rollback_journal_since(pre_max)
                    return {"failed": failed, "node_altas": [],
                            "processed": processed}
                raise RuntimeError(
                    "el registro falló con la transacción del llamante "
                    "abierta (reviértela vos): " + "; ".join(failed[:5]))
            if node_moves:
                # La longitud/geometría de los links solo llega a la
                # tabla reescribiéndola: el buffer de la capa de NODOS
                # no toca mk_links. mk_nodes se actualiza por id (arriba)
                # para no chocar con las altas del buffer.
                self.sync_links_table()
            if owns_tx:
                self.conn.commit()
            return {"failed": [], "node_altas": node_altas,
                    "processed": processed}
        except storage.OperationCancelled as exc:
            # Nada a medias: fuera la transacción entera y, por si alguna
            # operación hubiera commiteado su savepoint, el journal
            # posterior a pre_max (mismo contrato que el fallo parcial).
            if owns_tx:
                self.conn.rollback()
                self.rollback_journal_since(pre_max)
                raise storage.OperationCancelled(exc.processed) from exc
            raise
        except BaseException:
            if owns_tx:
                self.conn.rollback()
                self.rollback_journal_since(pre_max)
            raise

    def _register_facility_edits(self, plan: dict, progress=None,
                                 is_cancelled=None) -> dict:
        """Rama facilities de `register_network_edits` (F5.2, Camino 2).

        MISMO contrato que la rama de red: transacción propia si no había una
        abierta, un solo commit, ``rollback_journal_since`` ante fallo o
        cancelación. Orden: altas (``add_facility``), ediciones de atributo
        (`edit_attrs_bulk` sobre ``facilities``), movimientos de punto
        (`move_facility` + UPDATE de la tabla) y bajas (`delete_facility`).

        ``plan``: ``table='mk_facilities'``, ``creates`` (``{"facility_id",
        "attrs"}`` con ``attrs`` de columnas mk_facilities), ``edits``
        (``{"facility_id", "attr", "value"}``), ``facility_moves``
        (``{"fid", "facility_id", "x", "y"}``) y ``deletes``
        (``{"facility_id"}``). Devuelve ``{"failed": [...], "node_altas": [],
        "processed": n}`` (``node_altas`` vacío: las facilities no tienen
        hermana dibujada).
        """
        creates = list(plan.get("creates") or [])
        edits = list(plan.get("edits") or [])
        moves = list(plan.get("facility_moves") or [])
        deletes = list(plan.get("deletes") or [])
        processed = 0

        def _check_cancelled():
            if is_cancelled is not None and is_cancelled():
                raise storage.OperationCancelled(processed)

        def _advance():
            nonlocal processed
            processed += 1
            if progress is not None:
                progress(processed)

        owns_tx = not self.conn.in_transaction
        if owns_tx:
            self.conn.execute("BEGIN")
        pre_max = self.conn.execute(
            "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
        fac_doc = self.docs.get("facilities")
        # El replay del journal de facilities está DIFERIDO al export
        # (session.edit_session); esta ronda resuelve `known` y las
        # coords/base contra el doc fresco. Reaplicar acá las entradas de
        # facilities en orden gid deja el doc en el MISMO estado que el
        # export aplicará: una segunda ronda sobre una facility que solo
        # existe en el journal (alta de una ronda previa) deja de fallar
        # con «no existe en el escenario». Las entradas que no aplican se
        # ignoran con su motivo, igual que `replay_journal`.
        if isinstance(fac_doc, TypedDoc) and fac_doc.format == "facilities":
            for entry in storage.journal_read(self.conn):
                if entry["entity_type"] != "facility":
                    continue
                try:
                    self._replay_entry(entry)
                except Exception:  # noqa: BLE001 - tolerante como replay_journal
                    pass
        known: set[str] = ({entity.id for entity in fac_doc.facilities}
                           if isinstance(fac_doc, TypedDoc)
                           and fac_doc.format == "facilities" else set())
        failed: list[str] = []
        try:
            for entry in creates:
                _check_cancelled()
                eid = entry["facility_id"]
                attrs = entry["attrs"]
                if eid in known:
                    failed.append(f"{eid}: id de facility duplicado")
                elif not self.add_facility(eid, attrs):
                    failed.append(
                        f"{eid}: las facilities no aceptaron el alta "
                        "(faltan coordenadas x/y válidas o el id está "
                        "duplicado)")
                    known.add(eid)  # evita duplicar el motivo de otra fila
                else:
                    known.add(eid)
                _advance()
            edits_base = processed

            def _edits_progress(within):
                if progress is not None:
                    progress(edits_base + within)

            try:
                missing = self.edit_attrs_bulk(
                    "facilities",
                    [(e["facility_id"], e["attr"], e["value"]) for e in edits],
                    progress=_edits_progress, is_cancelled=is_cancelled)
            except storage.OperationCancelled as exc:
                raise storage.OperationCancelled(
                    edits_base + exc.processed) from exc
            processed = edits_base + len(edits)
            for facility_id in missing:
                failed.append(
                    f"{facility_id}: la facility no existe en el escenario")
            move_srs = (parse_epsg(self.meta.crs)
                        if self.meta.crs_confirmed else None)
            for move in moves:
                _check_cancelled()
                if not move["facility_id"]:
                    failed.append(
                        f"fid {move['fid']}: la facility movida no tiene id "
                        "confirmado en la tabla")
                    _advance()
                    continue
                try:
                    applied_move = self.move_facility(
                        move["facility_id"], move["x"], move["y"])
                except ValueError as exc:
                    failed.append(f"{move['facility_id']}: {exc}")
                    _advance()
                    continue
                if not applied_move:
                    failed.append(f"{move['facility_id']}: la facility no "
                                  "existe en el escenario para mover")
                    _advance()
                    continue
                # UPDATE dirigido (NO sync_facilities_table: reescribiría la
                # tabla completa chocando con las altas aún en el buffer).
                if move_srs:
                    self.conn.execute(
                        "UPDATE mk_facilities SET x=?, y=?, geom=? WHERE id=?",
                        (float(move["x"]), float(move["y"]),
                         storage.point_blob(
                             float(move["x"]), float(move["y"]), move_srs),
                         move["facility_id"]))
                else:
                    self.conn.execute(
                        "UPDATE mk_facilities SET x=?, y=? WHERE id=?",
                        (float(move["x"]), float(move["y"]),
                         move["facility_id"]))
                _advance()
            for entry in deletes:
                _check_cancelled()
                if not self.delete_facility(entry["facility_id"]):
                    failed.append(f"{entry['facility_id']}: la facility no "
                                  "existe en el escenario para borrar")
                _advance()
            if failed:
                if owns_tx:
                    self.conn.rollback()
                    self.rollback_journal_since(pre_max)
                    return {"failed": failed, "node_altas": [],
                            "processed": processed}
                raise RuntimeError(
                    "el registro falló con la transacción del llamante "
                    "abierta (reviértela vos): " + "; ".join(failed[:5]))
            if owns_tx:
                self.conn.commit()
            return {"failed": [], "node_altas": [], "processed": processed}
        except storage.OperationCancelled as exc:
            if owns_tx:
                self.conn.rollback()
                self.rollback_journal_since(pre_max)
                raise storage.OperationCancelled(exc.processed) from exc
            raise
        except BaseException:
            if owns_tx:
                self.conn.rollback()
                self.rollback_journal_since(pre_max)
            raise

    def _edit_config(self, doc, module_id: str, attr: str, value: str,
                     group_id: str) -> bool:
        """config: `param:<name>` journaliza el <param> afectado (no el <module>)."""
        module = doc.modules.get(module_id)
        if module is None:
            return False
        if attr.startswith("param:"):
            name = attr[len("param:"):]
            param = _find_param(module, name)
            before = dict(param.attrs) if param is not None else None
            with storage.transactional(self.conn) if self.conn else _null_ctx():
                if param is None:
                    param = MNode("param", {"name": name, "value": value})
                    module.children.append(param)
                else:
                    param.attrs["value"] = value
                if self.conn is not None:
                    storage.journal_append(self.conn, group_id, "module", module_id,
                                           before, dict(param.attrs))
                    storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        else:
            before = dict(module.attrs)
            with storage.transactional(self.conn) if self.conn else _null_ctx():
                module.attrs[attr] = value
                if self.conn is not None:
                    storage.journal_append(self.conn, group_id, "module", module_id,
                                           before, dict(module.attrs))
                    storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    # ------------------------------------------------------------- altas (F5.3)

    def add_node(self, entity_id: str, attrs: dict, group_id: str = "edit") -> bool:
        """Alta de un ``<node>`` vía journal (F5.3).

        ``attrs`` usa los NOMBRES DE COLUMNA de ``mk_nodes``: ``x``/``y``
        obligatorios y parseables (``id`` va en ``entity_id`` y se ignora si
        viene; el resto de columnas pasan tal cual). Rechaza (``False``, sin
        escribir nada) un id duplicado o coordenadas ausentes/inválidas. Al
        crear journaliza la CREACIÓN con ``before=None`` dentro de
        ``transactional`` (el undo del grupo la elimina) y muta el árbol
        vivo, así el export incluye el ``<node>`` solo.
        """
        return self._add_entity("node", entity_id, attrs, group_id)

    def add_link(self, entity_id: str, attrs: dict, group_id: str = "edit") -> bool:
        """Alta de un ``<link>`` vía journal (F5.3).

        ``attrs`` usa los NOMBRES DE COLUMNA de ``mk_links``: ``from_id``/
        ``to_id`` obligatorios y existentes en la red, length/freespeed/
        capacity/permlanes (si vienen) parseables a float, ``modes``
        opcional (``id`` va en ``entity_id``). Rechaza (``False``, sin
        escribir nada) un id duplicado, un extremo inexistente o un número
        inválido; journaliza con ``before=None`` igual que `add_node`.
        """
        return self._add_entity("link", entity_id, attrs, group_id)

    def _add_entity(self, etype: str, entity_id: str, attrs: dict,
                    group_id: str) -> bool:
        """Alta común de nodo/link: valida, muta el árbol y journaliza.

        Si el id lo dejó libre un borrado de ESTA sesión, consume el stash y
        reinserta en su posición/orden originales (mismo camino que el replay):
        delete+add del mismo id deja el árbol vivo idéntico al replay desde
        cero, requisito para que el export directo y el del CLI coincidan.
        """
        doc = self.docs.get("network")
        if doc is None:
            return False
        container = doc.root.find("links" if etype == "link" else "nodes")
        if container is None:
            return False
        registry = doc.links if etype == "link" else doc.nodes
        if entity_id in registry:
            return False
        if etype == "link":
            from_id, to_id = attrs.get("from_id"), attrs.get("to_id")
            if from_id not in doc.nodes or to_id not in doc.nodes:
                return False
            for column in ("length", "freespeed", "capacity", "permlanes"):
                if column in attrs and not _float_ok(attrs[column]):
                    return False
        else:
            x, y = attrs.get("x"), attrs.get("y")
            if x is None or y is None or not (_float_ok(x) and _float_ok(y)):
                return False
        xml_attrs: dict[str, str] = {"id": str(entity_id)}
        for column, value in attrs.items():
            if column == "id" or value is None:
                continue
            xml_attrs[_CREATE_ATTR_MAP.get(column, column)] = str(value)
        # Un delete_link + add_link del MISMO id en la misma sesión debe dejar
        # el árbol vivo igual que el replay desde cero: ambas vías consumen el
        # stash y reinsertan en la posición/orden originales (no al final).
        stash = self._removed_entities.pop((etype, entity_id), None)
        node = (_restore_entity(stash, etype, xml_attrs) if stash is not None
                else _append_entity(container, etype, xml_attrs))
        registry[entity_id] = Entity(node, entity_id)
        doc.info.edited = True
        if self.conn is not None:
            with storage.transactional(self.conn):
                storage.journal_append(self.conn, group_id, etype, entity_id,
                                       None, dict(xml_attrs))
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        return True

    # ------------------------------------------------ facilities (F5.2)

    def _facilities_doc(self):
        """FacilitiesDoc cargado, o ``None`` (el formato no está en la sesión)."""
        doc = self.docs.get("facilities")
        return doc if (isinstance(doc, TypedDoc)
                       and doc.format == "facilities") else None

    def _facility_container(self, doc):
        """Contenedor de los ``<facility>`` (la raíz ``<facilities>``)."""
        return doc.root if doc.root.tag == "facilities" \
            else doc.root.find("facilities")

    def _facility_by_id(self, doc, entity_id: str):
        for entity in doc.facilities:
            if entity.id == entity_id:
                return entity
        return None

    def add_facility(self, entity_id: str, attrs: dict,
                     group_id: str = "edit") -> bool:
        """Alta de una ``<facility>`` vía journal (F5.2, Camino 2).

        ``attrs`` usa los NOMBRES de columna de ``mk_facilities``: ``x``/``y``
        obligatorios y parseables (``id`` va en ``entity_id``); cualquier otra
        clave pasa como atributo XML tal cual (``linkId``, ``desc``…), sin la
        columna de proyección ``attrs_json``. Rechaza (``False``, sin escribir
        nada) un id duplicado o coordenadas ausentes/inválidas. La facility
        nueva va al FINAL del contenedor sin ``<activity>`` hijos: el export
        incluye el ``<facility>`` solo.

        Nota de alcance: una facility sin ``<activity>`` es válida como
        ubicación de referencia, pero MATSim la usa para la demanda solo con
        actividades; las actividades viven en la población, no acá.
        """
        doc = self._facilities_doc()
        if doc is None:
            return False
        container = self._facility_container(doc)
        if container is None:
            return False
        if entity_id in {entity.id for entity in doc.facilities}:
            return False
        x, y = attrs.get("x"), attrs.get("y")
        if x is None or y is None or not (_float_ok(x) and _float_ok(y)):
            return False
        xml_attrs: dict[str, str] = {"id": str(entity_id)}
        for column, value in attrs.items():
            if column == "id" or column == "attrs_json" or value is None:
                continue
            xml_attrs[_CREATE_ATTR_MAP.get(column, column)] = str(value)
        node = _append_entity(container, "facility", xml_attrs)
        doc.facilities.append(Entity(node, str(entity_id)))
        doc.info.edited = True
        if self.conn is not None:
            with storage.transactional(self.conn):
                storage.journal_append(self.conn, group_id, "facility",
                                       str(entity_id), None, dict(xml_attrs))
                storage.set_meta(self.conn,
                                 f"file:{doc.info.name}:edited", "1")
        return True

    def delete_facility(self, entity_id: str, group_id: str = "edit") -> bool:
        """Baja de una ``<facility>`` PREEXISTENTE vía journal (F5.2).

        Journaliza el borrado (``before=attrs actuales``, ``after=None``) y
        quita la entidad del árbol vivo en la MISMA transacción; conserva
        POSICIÓN y orden de atributos vía ``_removed_entities`` (incluidos los
        hijos ``<activity>``, que el undo restaura byte-idénticos). Devuelve
        ``False`` si la facilities no está cargada o el id no existe.

        El CORE no chequea referencias (actividades de la población,
        ``mk_facility_links``): el replay del export las tolera (una actividad
        con ``facility_id`` huérfano sigue llevando su link/x/y); el PLUGIN
        avisa el conteo de referencias antes de confirmar la baja.
        """
        doc = self._facilities_doc()
        if doc is None:
            return False
        entity = self._facility_by_id(doc, entity_id)
        if entity is None:
            return False
        before = dict(entity.node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "facility",
                                       entity.id, before, None)
                storage.set_meta(self.conn,
                                 f"file:{doc.info.name}:edited", "1")
            reason = self._replay_delete("facility", entity.id)
        if reason is not None:  # imposible tras comprobar que existe
            raise RuntimeError(
                f"no se pudo borrar la facility '{entity_id}': {reason}")
        return True

    def move_facility(self, entity_id: str, new_x, new_y,
                      group_id: str = "edit") -> bool:
        """Mueve una ``<facility>``: solo cambia ``x``/``y`` (F5.2).

        El ``linkId`` referenciado se CONSERVA (decisión 2026-12-11 del
        BACKLOG): mover el punto no reasocia la facility a otro link. Journaliza
        UNA entrada ``facility`` con before/after exactos (undo byte-idéntico,
        R0). Devuelve ``False`` si no existe; ``ValueError`` (sin escribir nada)
        si las coordenadas no son finitas o la facility no declara ``x``/``y``.
        """
        doc = self._facilities_doc()
        if doc is None:
            return False
        entity = self._facility_by_id(doc, entity_id)
        if entity is None:
            return False
        x_value = self._split_number(new_x, "la coordenada x")
        y_value = self._split_number(new_y, "la coordenada y")
        x_text = _numeric_text(new_x, x_value)
        y_text = _numeric_text(new_y, y_value)
        before = dict(entity.node.attrs)
        if "x" not in before or "y" not in before:
            raise ValueError(
                f"la facility '{entity_id}' no declara x/y: moverla añadiría "
                "atributos que el undo no podría retirar (R0).")
        after = dict(before)
        after["x"] = x_text
        after["y"] = y_text
        if after == before:
            return True  # no-op: sin diff ni entrada
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            reason = self._replay_entry(
                {"entity_type": "facility", "entity_id": entity.id,
                 "before": before, "after": after})
            if reason is not None:
                raise RuntimeError(
                    f"no se pudo mover la facility '{entity_id}': {reason}")
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "facility",
                                       entity.id, before, after)
                storage.set_meta(self.conn,
                                 f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    # ------------------------------------------------- bajas y cortes (F5.4)

    def delete_link(self, entity_id: str, group_id: str = "edit") -> bool:
        """Baja de un ``<link>`` PREEXISTENTE vía journal (F5.4).

        Devuelve ``False`` (sin escribir nada) si el link no existe. Si existe,
        journaliza el BORRADO (``before=attrs actuales``, ``after=None``) y
        quita la entidad del árbol vivo en la MISMA transacción, así que el
        undo del grupo la recrea con sus attrs y el replay del export la
        aplica igual. Es la pieza que faltaba para editar topología: hasta
        0.9.3 solo se journalizaban altas.

        La baja conserva la POSICIÓN del nodo en el contenedor (ver
        `_replay_delete`): recrear el link al final cambiaría el orden del XML
        y el undo dejaría de ser byte-idéntico.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        entity = doc.links.get(entity_id)
        if entity is None:
            return False
        before = dict(entity.node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "link", entity_id,
                                       before, None)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
            reason = self._replay_delete("link", entity_id)
        if reason is not None:  # imposible tras comprobar que existe
            raise RuntimeError(f"no se pudo borrar '{entity_id}': {reason}")
        return True

    def delete_node(self, entity_id: str, group_id: str = "edit",
                    cascade_links: bool = False) -> bool:
        """Baja de un ``<node>`` PREEXISTENTE vía journal (F5.4).

        Devuelve ``False`` (sin escribir nada) si el nodo no existe. Un nodo
        con links incidentes NO se puede borrar por defecto: dejaría links
        huérfanos, el mismo estado que invalida NET-001. En ese caso lanza
        ``ValueError`` con los primeros ids incidentes (el journal y el árbol
        quedan intactos) para que el caller decida. Con ``cascade_links=True``
        borra primero esos links —journalizando cada baja en el MISMO
        ``group_id``, en orden de documento— y luego el nodo.

        La baja conserva POSICIÓN y orden de atributos vía
        `_removed_entities` (igual que `delete_link`): el undo del grupo
        reinserta el nodo y después los links (el replay inverso los
        re-crea en el orden correcto, con sus extremos ya existentes) y el
        XML vuelve a ser byte-idéntico. `redo_group` reaplica las bajas.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        if entity_id not in doc.nodes:
            return False
        incident = [link_id for link_id, link in doc.links.items()
                    if link.get("from") == entity_id or link.get("to") == entity_id]
        if incident and not cascade_links:
            listed = ", ".join(incident[:5])
            if len(incident) > 5:
                listed += f" …y {len(incident) - 5} más"
            raise ValueError(
                f"el nodo '{entity_id}' tiene {len(incident)} link(s) "
                f"incidente(s) ({listed}); bórralos antes o usa "
                "cascade_links=True para borrarlos junto con el nodo.")
        before_node = dict(doc.nodes[entity_id].node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            for link_id in incident:
                before_link = dict(doc.links[link_id].node.attrs)
                if self.conn is not None:
                    storage.journal_append(self.conn, group_id, "link", link_id,
                                           before_link, None)
                reason = self._replay_delete("link", link_id)
                if reason is not None:  # imposible: existía al validar
                    raise RuntimeError(
                        f"no se pudo borrar el link '{link_id}': {reason}")
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "node", entity_id,
                                       before_node, None)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
            reason = self._replay_delete("node", entity_id)
            if reason is not None:  # imposible: existía al validar
                raise RuntimeError(f"no se pudo borrar '{entity_id}': {reason}")
        return True

    def split_link(self, link_id: str, node_id: str, x, y, second_id: str,
                   length_first, length_second, group_id: str = "edit",
                   create_node: bool = True) -> dict:
        """Divide un link en dos mitades alrededor de un nodo (F5.4).

        El link original se BORRA y se recrean dos mitades: la mitad-1
        conserva el id y el extremo ``from`` originales; la mitad-2 toma
        ``second_id`` y el extremo ``to`` original; ambas heredan el resto de
        attrs (freespeed/capacity/modes/permlanes). Las longitudes se reparten
        sobre el punto de corte que calcula el plugin (proporción sobre la
        longitud DECLARADA, no la geométrica).

        ``create_node=True`` da de alta ``<node id=node_id x=... y=...>``;
        ``create_node=False`` REUSA un nodo existente (corte pegado a un
        extremo o a una intersección ya modelada).

        Valida todo ANTES de escribir: link inexistente, ids de nodo/mitad
        ocupados, coordenadas o longitudes no numéricas/≤ 0 lanzan
        ``ValueError`` con el motivo, y el journal/árbol quedan intactos. La
        ejecución journaliza (en una sola transacción, en este orden) el
        borrado, el alta del nodo y las altas de ambas mitades, y muta el
        árbol vivo en el MISMO orden. Devuelve ``{"node_id", "first_id",
        "second_id"}``.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            raise ValueError(
                "la sesión no tiene la red cargada: el corte requiere "
                "Scenario.edit_session sobre un GPKG de sesión.")
        if link_id not in doc.links:
            raise ValueError(
                f"el link '{link_id}' no existe en la red; no hay nada que dividir.")

        self._split_number(x, "la coordenada x")
        self._split_number(y, "la coordenada y")
        first = self._split_number(length_first, "la longitud de la mitad 1")
        second = self._split_number(length_second, "la longitud de la mitad 2")
        if first <= 0 or second <= 0:
            raise ValueError(
                "las longitudes de ambas mitades deben ser > 0: el punto de "
                "corte cayó sobre un extremo del link; elige un punto interno.")
        if create_node:
            if node_id in doc.nodes:
                raise ValueError(
                    f"el nodo '{node_id}' ya existe en la red; elige otro id o "
                    "reutiliza ese nodo (create_node=False).")
        elif node_id not in doc.nodes:
            raise ValueError(
                f"create_node=False exige que el nodo '{node_id}' exista en la red.")
        if second_id in doc.links:
            raise ValueError(
                f"el id '{second_id}' de la segunda mitad ya existe en la red.")

        entity = doc.links[link_id]
        attrs = dict(entity.node.attrs)
        if not attrs.get("from") or not attrs.get("to"):
            raise ValueError(
                f"el link '{link_id}' no declara from/to; no se puede dividir.")
        if not create_node and node_id in (attrs.get("from"), attrs.get("to")):
            raise ValueError(
                f"el nodo de corte '{node_id}' es un extremo del link "
                f"'{link_id}': produciría un self-loop (from==to) o una mitad "
                "de longitud 0. Elige un punto INTERIOR del trazado.")
        first_attrs = dict(attrs)
        first_attrs["id"] = str(link_id)
        first_attrs["to"] = str(node_id)
        first_attrs["length"] = str(length_first)
        second_attrs = dict(attrs)
        second_attrs["id"] = str(second_id)
        second_attrs["from"] = str(node_id)
        second_attrs["length"] = str(length_second)
        node_attrs = {"id": str(node_id), "x": str(x), "y": str(y)}

        entries: list[tuple[str, str, dict | None, dict | None]] = [
            ("link", link_id, attrs, None),
        ]
        if create_node:
            entries.append(("node", node_id, None, node_attrs))
        entries.append(("link", link_id, None, first_attrs))
        entries.append(("link", str(second_id), None, second_attrs))

        with storage.transactional(self.conn) if self.conn else _null_ctx():
            # árbol primero (mismo orden que el journal); la validación previa
            # garantiza que ninguna reaplicación rebote.
            for etype, eid, before, after in entries:
                reason = (self._replay_delete(etype, eid) if after is None
                          else self._replay_entry(
                              {"entity_type": etype, "entity_id": eid,
                               "before": before, "after": after}))
                if reason is not None:
                    raise RuntimeError(
                        f"no se pudo aplicar el corte en el árbol ({eid}): {reason}")
            if self.conn is not None:
                for etype, eid, before, after in entries:
                    storage.journal_append(self.conn, group_id, etype, eid,
                                           before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        return {"node_id": str(node_id), "first_id": str(link_id),
                "second_id": str(second_id)}

    @staticmethod
    def _split_number(value, label: str) -> float:
        """Coordenada/longitud del corte como float finito, o ValueError."""
        try:
            number = float(str(value))
        except (TypeError, ValueError):
            raise ValueError(f"{label} '{value}' no es un número.") from None
        if not math.isfinite(number):
            raise ValueError(f"{label} '{value}' no es un número finito.")
        return number

    # --------------------------------------------- movimiento de nodos (3.2)

    def move_node(self, entity_id: str, new_x, new_y,
                  group_id: str = "edit") -> bool:
        """Mueve un ``<node>`` y recalcula la longitud de sus links (3.2).

        Journaliza (en una sola transacción) la edición de ``x``/``y`` del
        nodo y, por cada link incidente, la nueva ``length``. La longitud se
        recalcula como distancia euclídea entre las coordenadas de sus dos
        nodos (criterio acordado: MATSim simula sobre la longitud declarada,
        así que tras mover un extremo el link debe medir la geometría nueva).

        La composición usa SOLO las entradas ``node``/``link`` que ya entiende
        el replay — no hace falta un ``entity_type`` nuevo: ``undo_group``
        revierte primero las longitudes (before/after exactos del journal) y
        después el nodo, de modo que el XML vuelve byte-idéntico (R0) aunque la
        longitud original no coincidiera con la geométrica. El ``after`` de
        cada link solo se journaliza cuando la longitud CAMBIA
        numéricamente: un movimiento que no altera la distancia no ensucia el
        diff.

        Devuelve ``False`` si la red no está cargada o el nodo no existe.
        Lanza ``ValueError`` (sin escribir nada) si las coordenadas no son
        finitas o si un link incidente no declara ``length`` o tiene un extremo
        con ``x``/``y`` inválidos (en ese caso la invariante no se puede
        garantizar).
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        node = doc.nodes.get(entity_id)
        if node is None:
            return False
        x_value = self._split_number(new_x, "la coordenada x")
        y_value = self._split_number(new_y, "la coordenada y")
        x_text = _numeric_text(new_x, x_value)
        y_text = _numeric_text(new_y, y_value)

        before_node = dict(node.node.attrs)
        if "x" not in before_node or "y" not in before_node:
            raise ValueError(
                f"el nodo '{entity_id}' no declara x/y: moverlo añadiría "
                "atributos que el undo no podría retirar (R0).")
        after_node = dict(before_node)
        after_node["x"] = x_text
        after_node["y"] = y_text
        entries: list[tuple[str, str, dict | None, dict | None]] = []
        if after_node != before_node:
            entries.append(("node", entity_id, before_node, after_node))

        for link_id, link in doc.links.items():
            end_from, end_to = link.get("from"), link.get("to")
            if entity_id not in (end_from, end_to):
                continue
            if "length" not in link.node.attrs:
                raise ValueError(
                    f"el link '{link_id}' no declara length: no se puede "
                    "recalcular al mover un extremo (el XML quedaría "
                    "inconsistente).")
            if end_from == entity_id and end_to == entity_id:
                length = 0.0  # self-loop: ambos extremos son el nodo movido
            else:
                other_id = end_to if end_from == entity_id else end_from
                other = doc.nodes.get(other_id)
                if other is None:
                    raise ValueError(
                        f"el link '{link_id}' apunta al nodo '{other_id}', que no "
                        "existe en la red: no se puede recalcular su longitud.")
                other_x = _finite_number(other.get("x"))
                other_y = _finite_number(other.get("y"))
                if other_x is None or other_y is None:
                    raise ValueError(
                        f"el nodo '{other_id}' (extremo del link '{link_id}') no "
                        "tiene x/y numéricos: no se puede recalcular la longitud.")
                length = math.hypot(x_value - other_x, y_value - other_y)
            current = _finite_number(link.get("length"))
            if current is not None and math.isclose(
                    current, length, rel_tol=1e-12, abs_tol=1e-12):
                continue  # la distancia no cambió: sin diff ni entrada
            before_link = dict(link.node.attrs)
            after_link = dict(before_link)
            after_link["length"] = _length_text(length)
            entries.append(("link", link_id, before_link, after_link))

        if not entries:
            return True  # no-op: ni journal ni árbol que tocar
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            # árbol primero (mismo orden que el journal); la validación previa
            # garantiza que ninguna reaplicación rebote.
            for etype, eid, before, after in entries:
                reason = self._replay_entry(
                    {"entity_type": etype, "entity_id": eid,
                     "before": before, "after": after})
                if reason is not None:
                    raise RuntimeError(
                        f"no se pudo mover el nodo '{entity_id}' "
                        f"({eid}): {reason}")
            if self.conn is not None:
                for etype, eid, before, after in entries:
                    storage.journal_append(self.conn, group_id, etype, eid,
                                           before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    # ------------------------------------------- vía bidireccional / sentido

    def add_bidirectional_link(self, from_node_id: str, to_node_id: str,
                               attrs: dict | None = None,
                               ids: tuple[str, str] | None = None,
                               group_id: str = "edit") -> dict | None:
        """Crea los links A→B y B→A entre dos nodos existentes (3.2).

        ``attrs`` usa los NOMBRES DE COLUMNA de ``mk_links`` (``length``,
        ``freespeed``, ``capacity``, ``permlanes``, ``modes``); ``from_id``/
        ``to_id`` se ignoran porque los fija la dirección de cada link. Si no
        se pasa ``length`` se usa la distancia euclídea entre los nodos (la
        misma invariante que `move_node`). ``ids`` permite fijar
        ``(ida, idvuelta)``; sin él se generan los dos siguientes ids
        numéricos libres (patrón de `next_numeric_id`: ``1``, ``2``…).

        Ambas altas se journalizan en UNA transacción (before=None), así el
        undo del grupo las elimina y el XML vuelve byte-idéntico. Devuelve
        ``{"forward_id", "reverse_id"}`` o ``None`` si la red no está cargada.
        Un id ocupado, un nodo inexistente, ``from == to`` o una longitud
        no numérica lanzan ``ValueError`` sin escribir nada.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return None
        from_id, to_id = str(from_node_id), str(to_node_id)
        if from_id not in doc.nodes or to_id not in doc.nodes:
            raise ValueError(
                "la vía bidireccional exige dos nodos EXISTENTES: "
                f"'{from_id}'→'{to_id}' no están ambos en la red.")
        if from_id == to_id:
            raise ValueError(
                f"el nodo de origen y destino es el mismo ('{from_id}'): dos "
                "links A→B y B→A serían self-loops.")

        values = dict(attrs or {})
        for column in ("length", "freespeed", "capacity", "permlanes"):
            if column in values and values[column] not in (None, "") \
                    and not _float_ok(values[column]):
                raise ValueError(
                    f"el atributo {column} '{values[column]}' no es un "
                    "número válido para los links nuevos.")
        columns: dict[str, str] = {}
        for column in ("length", "freespeed", "capacity", "permlanes", "modes"):
            if column in values and values[column] not in (None, ""):
                columns[column] = str(values[column])
        if "length" not in columns:
            start = doc.nodes[from_id]
            end = doc.nodes[to_id]
            start_x, start_y = _finite_number(start.get("x")), _finite_number(start.get("y"))
            end_x, end_y = _finite_number(end.get("x")), _finite_number(end.get("y"))
            if None in (start_x, start_y, end_x, end_y):
                raise ValueError(
                    "sin length explícita, ambos nodos deben tener x/y "
                    "numéricos para calcular la longitud de la vía.")
            columns = {"length": _length_text(
                math.hypot(end_x - start_x, end_y - start_y)), **columns}

        if ids is None:
            forward_id = _next_numeric_id(doc.links)
            reverse_id = _next_numeric_id([*doc.links, forward_id])
        else:
            if isinstance(ids, (str, bytes)):
                raise ValueError(
                    "ids debe ser un par (ida, idvuelta), no una cadena.")
            try:
                forward_id, reverse_id = (str(value) for value in ids)
            except (TypeError, ValueError):
                raise ValueError(
                    "ids debe ser un par (ida, idvuelta) de dos ids.") from None
            if not forward_id or not reverse_id or forward_id == reverse_id:
                raise ValueError(
                    "los ids de la vía bidireccional deben ser dos valores "
                    "distintos y no vacíos.")
        for link_id in (forward_id, reverse_id):
            if link_id in doc.links:
                raise ValueError(
                    f"el id '{link_id}' ya existe en la red: elige otro para "
                    "la vía bidireccional.")

        forward_attrs = {"id": forward_id, "from": from_id, "to": to_id,
                         **columns}
        reverse_attrs = {"id": reverse_id, "from": to_id, "to": from_id,
                         **columns}
        entries = [("link", forward_id, None, forward_attrs),
                   ("link", reverse_id, None, reverse_attrs)]
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            for etype, eid, before, after in entries:
                reason = self._replay_entry(
                    {"entity_type": etype, "entity_id": eid,
                     "before": before, "after": after})
                if reason is not None:
                    raise RuntimeError(
                        f"no se pudo crear la vía bidireccional ({eid}): "
                        f"{reason}")
            if self.conn is not None:
                for etype, eid, before, after in entries:
                    storage.journal_append(self.conn, group_id, etype, eid,
                                           before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return {"forward_id": forward_id, "reverse_id": reverse_id}

    def reconnect_link(self, link_id: str, *,
                       from_node: str | None = None,
                       to_node: str | None = None,
                       group_id: str = "edit") -> bool | dict:
        """Reconecta un extremo de un link a otro nodo EXISTENTE (3.2).

        Recableo manual: cambia ``from`` y/o ``to`` de un link vivo sin
        borrarlo ni crear uno nuevo (los facilities e id se conservan).
        Recalcula la ``length`` como distancia euclídea entre los extremos
        nuevos (misma invariante que `move_node`: MATSim simula sobre la
        longitud declarada). Journaliza UNA entrada ``link`` con before/after
        exactos, así `undo_group` restaura el XML byte-idéntico (R0) y
        `sync_links_table` reconstruye la geometría desde los nodos nuevos.

        Parámetros:
        - ``from_node``/``to_node``: id del nodo destino para ese extremo;
        ``None`` deja el extremo como está (al menos uno debe venir).

        Devuelve ``False`` si la red no está cargada o el link no existe;
        ``True`` sin escribir nada si ninguno de los extremos cambia; en caso
        de éxito ``{"from": nuevo_from, "to": nuevo_to, "length": texto}``.

        Lanza ``ValueError`` (sin escribir nada) si: el link no declara
        ``from``/``to``; un nodo pedido no existe en la red; el resultado es
        un self-loop; el link no declara ``length``; o un nodo implicado no
        tiene ``x``/``y`` numéricos.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        link = doc.links.get(link_id)
        if link is None:
            return False
        before = dict(link.node.attrs)
        cur_from, cur_to = before.get("from"), before.get("to")
        if not cur_from or not cur_to:
            raise ValueError(
                f"el link '{link_id}' no declara from/to: no se puede "
                "recablear.")
        if from_node is None and to_node is None:
            raise ValueError(
                f"recablear el link '{link_id}' exige from_node o to_node: "
                "no se pasó ningún extremo nuevo.")
        new_from = str(from_node) if from_node else cur_from
        new_to = str(to_node) if to_node else cur_to
        if new_from == cur_from and new_to == cur_to:
            return True  # sin cambios reales: no-op sin journal ni diff
        for node_id in (new_from, new_to):
            if node_id not in doc.nodes:
                raise ValueError(
                    f"el nodo '{node_id}' no existe en la red: no se puede "
                    f"recablear el link '{link_id}' hacia él.")
        if new_from == new_to:
            raise ValueError(
                f"recablear el link '{link_id}' a '{new_from}' en ambos "
                "extremos sería un self-loop: elige un nodo distinto.")

        current = _finite_number(link.get("length"))
        if current is None:
            raise ValueError(
                f"el link '{link_id}' no declara una length numérica: no se "
                "puede recalcular al recablear (el XML quedaría "
                "inconsistente).")
        start = doc.nodes[new_from]
        end = doc.nodes[new_to]
        start_x, start_y = (_finite_number(start.get("x")),
                            _finite_number(start.get("y")))
        end_x, end_y = (_finite_number(end.get("x")),
                        _finite_number(end.get("y")))
        if None in (start_x, start_y, end_x, end_y):
            raise ValueError(
                "los nodos implicados deben tener x/y numéricos para "
                "recalcular la longitud del link recableado.")
        length = math.hypot(end_x - start_x, end_y - start_y)

        after = dict(before)
        after["from"] = new_from
        after["to"] = new_to
        length_changed = not math.isclose(current, length,
                                          rel_tol=1e-12, abs_tol=1e-12)
        if length_changed:
            after["length"] = _length_text(length)
        # si la length no cambió, ``after`` conserva la de ``before``: el
        # DIFF efectivo de la entrada es solo from/to (el journal guarda los
        # atributos completos).
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            reason = self._replay_entry(
                {"entity_type": "link", "entity_id": link_id,
                 "before": before, "after": after})
            if reason is not None:
                raise RuntimeError(
                    f"no se pudo recablear el link '{link_id}': {reason}")
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "link", link_id,
                                       before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return {"from": new_from, "to": new_to,
                "length": str(after.get("length", link.get("length")))}

    def reverse_link(self, link_id: str, group_id: str = "edit") -> bool:
        """Invierte el sentido de un link intercambiando ``from``/``to`` (3.2).

        Journaliza la edición con before/after exactos, así el undo restaura
        el sentido original byte a byte. La geometría del link no vive en el
        XML: `sync_links_table` la reconstruye desde los nodos de la nueva
        dirección. Devuelve ``False`` si el link no existe; un link sin
        ``from``/``to`` lanza ``ValueError``; un self-loop (from == to) es un
        no-op (``True``, sin entrada).
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        link = doc.links.get(link_id)
        if link is None:
            return False
        before = dict(link.node.attrs)
        end_from, end_to = before.get("from"), before.get("to")
        if not end_from or not end_to:
            raise ValueError(
                f"el link '{link_id}' no declara from/to: no se puede "
                "invertir su sentido.")
        if end_from == end_to:
            return True  # self-loop: invertirlo no cambia nada
        after = dict(before)
        after["from"] = end_to
        after["to"] = end_from
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            reason = self._replay_entry(
                {"entity_type": "link", "entity_id": link_id,
                 "before": before, "after": after})
            if reason is not None:
                raise RuntimeError(
                    f"no se pudo invertir el link '{link_id}': {reason}")
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "link", link_id,
                                       before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True
