"""Replay del journal de matsimkit: undo/redo, rollback y reconstrucción.

Invariantes (los tests de undo byte-idéntico dependen de ellas):

- el stash de bajas (`_removed_entities`) es LIFO por entidad: una creación
  posterior con el mismo id reinserta el nodo en su posición y orden de attrs
  originales (`_restore_entity`), no al final;
- el replay aplica las entradas en el ORDEN del journal y las reversiones de
  un grupo en orden inverso, de modo que el XML vuelve byte a byte;
- una entrada corrupta se ignora con su motivo y nunca aborta el lote.

`JournalReplayMixin` se compone en `JournalMixin` (matsimkit.journal). Sin
qgis/PyQt y sin importar `matsimkit.session` (evita ciclos).
"""

from __future__ import annotations

import sqlite3

from . import storage
from .io.xmlmini import MNode
from .model import Entity, TypedDoc
from .journal_base import (
    _JOURNAL_FORMATS,
    _append_entity,
    _find_param,
    _restore_entity,
)


class JournalReplayMixin:
    """Replay del journal, undo/redo y rollback de un intento fallido."""

    def undo_group(self, group_id: str) -> dict:
        """Revierte las entradas del journal con ese ``group_id`` (F5.2).

        Recorre las entradas del grupo de la última a la primera y, por cada
        una, journaliza una REVERSIÓN (before/after intercambiados) y la aplica
        sobre el árbol en vivo: el replay del export conserva el estado
        deshecho (R2) porque la reversión es una entrada más del journal.
        Eliminar un ``<param>`` creado por la edición se journaliza con
        ``value=None`` y la replay lo interpreta como borrado.

        Requiere sesión con GPKG (`edit_session`); sobre escenario sin conexión
        lanza ValueError. Devuelve ``{"reverted": n, "skipped": [...]}``; los
        skips (entidad inexistente, JSON roto) NUNCA abortan el lote.
        """
        if self.conn is None:
            raise ValueError(
                "undo_group requiere una sesión de edición con GPKG "
                "(Scenario.edit_session); un escenario sin conexión no tiene "
                "journal que deshacer.")
        entries = [e for e in storage.journal_read(self.conn)
                   if e["group_id"] == group_id]
        reverted = 0
        skipped: list[dict] = []
        for entry in reversed(entries):
            reversal = self._reversal_entry(entry)
            if reversal is None:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": "sin estado previo registrable"})
                continue
            try:
                reason = self._replay_entry(reversal)
            except Exception as exc:  # noqa: BLE001 - una reversión rota no aborta el lote
                reason = f"error al revertir: {exc}"
            if reason is None:
                with storage.transactional(self.conn):
                    storage.journal_append(self.conn, f"undo:{group_id}",
                                           entry["entity_type"], entry["entity_id"],
                                           reversal["before"], reversal["after"])
                reverted += 1
            else:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": reason})
        return {"reverted": reverted, "skipped": skipped}

    def redo_group(self, group_id: str) -> dict:
        """Reaplica en orden original las entradas de ese ``group_id``.

        Complemento de `undo_group`: tras deshacer, vuelve a aplicar las
        entradas ORIGINALES del grupo (primera→última) y journaliza cada
        reaplicación, así el replay del export también reproduce el rehacer.
        Reaplicar un grupo que nunca se deshizo es un no-op en los datos
        (reescribe los mismos valores) pero añade entradas al journal.

        Las BAJAS (``after=None`` con ``before`` de attrs) se reaplican como
        borrados; la excepción es una baja que el propio grupo deshace con un
        alta POSTERIOR del mismo id (las dos mitades de `split_link`): el alta
        ya deja el estado final, así que la baja se salta con su motivo.
        """
        if self.conn is None:
            raise ValueError(
                "redo_group requiere una sesión de edición con GPKG "
                "(Scenario.edit_session).")
        entries = [e for e in storage.journal_read(self.conn)
                   if e["group_id"] == group_id]
        # gids de bajas "superadas": un alta posterior en el mismo grupo
        # recrea el mismo id, así que reaplicar el borrado previo sobraría
        # (y con el árbol ya restaurado por el undo, el alta deja el estado).
        superseded: set[int] = set()
        recreated: set[tuple[str, str]] = set()
        for entry in reversed(entries):
            key = (entry["entity_type"], entry["entity_id"])
            if entry["after"] is None and isinstance(entry["before"], dict):
                if key in recreated:
                    superseded.add(entry["gid"])
            elif entry["after"] is not None and not entry["before"]:
                recreated.add(key)
        reapplied = 0
        skipped: list[dict] = []
        for entry in entries:
            deletion = (entry["after"] is None
                        and entry["entity_type"] in ("link", "node", "facility")
                        and isinstance(entry["before"], dict))
            if entry["after"] is None and (not deletion
                                           or entry["gid"] in superseded):
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": "after ausente o inválido"})
                continue
            try:
                reason = self._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una reaplicación rota no aborta el lote
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                with storage.transactional(self.conn):
                    storage.journal_append(self.conn, f"redo:{group_id}",
                                           entry["entity_type"], entry["entity_id"],
                                           entry["before"], entry["after"])
                reapplied += 1
            else:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": reason})
        return {"reapplied": reapplied, "skipped": skipped}

    @staticmethod
    def _reversal_entry(entry: dict) -> dict | None:
        """Entrada de journal que revierte una operación, o ``None`` si no hay
        estado previo registrable (before sin dict y sin param que borrar)."""
        before, after = entry["before"], entry["after"]
        if entry["entity_type"] == "module":
            name = (after or {}).get("name") or (before or {}).get("name")
            if not name:
                return None
            if before is None:
                # el <param> no existía: la reversión lo elimina (value=None)
                return {"entity_type": "module", "entity_id": entry["entity_id"],
                        "before": after, "after": {"name": name, "value": None}}
            return {"entity_type": "module", "entity_id": entry["entity_id"],
                    "before": after, "after": dict(before)}
        if entry["entity_type"] in ("link", "node", "facility") \
                and before is None and isinstance(after, dict):
            # alta: la reversión es el BORRADO de la entidad (after=None);
            # `_replay_entry` lo interpreta como tal.
            return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                    "before": after, "after": None}
        if not isinstance(before, dict):
            return None
        return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                "before": after, "after": dict(before)}

    # ---------------------------------------------------------------- replay

    def rollback_journal_since(self, gid: int) -> None:
        """Descarta y revierte las entradas del journal posteriores a ``gid``.

        Semántica LIFO: las revierte de la ÚLTIMA a la PRIMERA con
        `_reversal_entry` + `_replay_entry`, **sin journalizar** las
        reversiones (no deben quedar en el journal: el objetivo es que el
        estado quede EXACTAMENTE como antes del intento fallido), y luego
        borra las filas ``gid > gid`` en bloque + commit. Uso exclusivo del
        corte fallido (`split_logic.apply_split`): si el sync de tablas revienta
        tras journalizar el split, sin esto un reintento encontraría el link
        ya borrado y destruiría una mitad.

        Una reversión que no se pueda aplicar no aborta la limpieza: se salta
        para que el DELETE siempre corra (dejar las filas en el journal sería
        peor: el próximo replay las aplicaría sobre un árbol ya revertido).
        """
        if self.conn is None:
            raise ValueError(
                "rollback_journal_since requiere una sesión de edición con "
                "GPKG (Scenario.edit_session).")
        entries = [e for e in storage.journal_read(self.conn) if e["gid"] > gid]
        for entry in reversed(entries):
            reversal = self._reversal_entry(entry)
            if reversal is None:
                continue
            try:
                self._replay_entry(reversal)
            except Exception:  # noqa: BLE001 - la limpieza del journal manda
                continue
        self.conn.execute("DELETE FROM mk_journal WHERE gid > ?", (gid,))
        self.conn.commit()

    def replay_journal(self, conn: sqlite3.Connection) -> dict:
        """Reaplica el journal sobre el escenario recién cargado (export CLI).

        Las entradas obsoletas (entidad/attr inexistente, JSON roto) se ignoran y
        quedan registradas en `journal_report`; nunca abortan el replay.
        """
        applied = 0
        ignored: list[dict] = []
        for entry in storage.journal_read(conn):
            try:
                reason = self._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una entrada corrupta no aborta el replay
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                applied += 1
            else:
                ignored.append({"gid": entry["gid"], "entity_type": entry["entity_type"],
                                "entity_id": entry["entity_id"], "reason": reason})
        self.journal_report = {"applied": applied, "ignored": ignored}
        return self.journal_report

    def _replay_entry(self, entry: dict) -> str | None:
        """Aplica una entrada; devuelve None si aplicó o el motivo del descarte."""
        etype = entry["entity_type"]
        eid = entry["entity_id"]
        before = entry["before"] or {}
        after = entry["after"]
        if etype in ("link", "node"):
            if after is None:
                # BORRADO (reversión de una alta): quitar la entidad.
                if not isinstance(before, dict):
                    return "after ausente o inválido"
                return self._replay_delete(etype, eid)
            if not before and isinstance(after, dict):
                # CREACIÓN (alta del journal): crear si aún no existe; si ya
                # existe cae al camino normal de edición (reescritura de attrs).
                # `not before` cubre before=None y before={} (sin estado previo).
                doc = self.docs.get("network")
                if doc is None:
                    return "red no cargada"
                registry = doc.links if etype == "link" else doc.nodes
                if eid not in registry:
                    container = doc.root.find("links" if etype == "link" else "nodes")
                    if container is None:
                        return "contenedor inexistente"
                    if etype == "link" and (after.get("from") not in doc.nodes
                                            or after.get("to") not in doc.nodes):
                        return "nodo from/to inexistente"
                    stash = self._removed_entities.pop((etype, eid), None)
                    if stash is not None:
                        # Recreación de algo que se borró antes en este mismo
                        # replay (undo del delete de un split): reinsertar en su
                        # posición y orden de attrs conserva el XML original.
                        node = _restore_entity(stash, etype, dict(after))
                    else:
                        node = _append_entity(container, etype, dict(after))
                    registry[eid] = Entity(node, eid)
                    doc.info.edited = True
                    return None
        elif etype == "facility":
            if after is None:
                # BORRADO (reversión de una alta): quitar la facility.
                if not isinstance(before, dict):
                    return "after ausente o inválido"
                return self._replay_delete(etype, eid)
            if not before and isinstance(after, dict):
                # CREACIÓN (alta del journal): crear si aún no existe; si ya
                # existe cae al camino normal de edición (reescritura de attrs).
                container, fac_doc = self._facility_doc_and_container()
                if container is None:
                    return "facilities no cargadas o contenedor inexistente"
                if eid not in {entity.id for entity in fac_doc.facilities}:
                    stash = self._removed_entities.pop((etype, eid), None)
                    if stash is not None:
                        node = _restore_entity(stash, etype, dict(after))
                    else:
                        node = _append_entity(container, etype, dict(after))
                    fac_doc.facilities.append(Entity(node, eid))
                    fac_doc.info.edited = True
                    return None
        if not isinstance(after, dict):
            return "after ausente o inválido"
        if etype == "module":
            doc = self.docs.get("config")
            module = doc.modules.get(eid) if getattr(doc, "format", None) == "config" else None
            if module is None:
                return "módulo inexistente"
            name = after.get("name") or before.get("name")
            if name and "value" in after:
                param = _find_param(module, name)
                if param is not None and after["value"] is None:
                    # reversión de un <param> creado por la edición: borrarlo
                    module.children.remove(param)
                    doc.info.edited = True
                    return None
                if param is None:
                    param = MNode("param", {"name": name})
                    module.children.append(param)
                param.attrs["value"] = after["value"]
            elif name:
                for key, val in after.items():
                    if before.get(key) != val:
                        module.attrs[key] = val
            else:
                return "param sin nombre"
            doc.info.edited = True
            return None
        fmt = _JOURNAL_FORMATS.get(etype)
        if fmt is None:
            return f"entity_type desconocido '{etype}'"
        if etype in ("link", "node"):
            # Resolver por el REGISTRO del entity_type: `_locate` busca primero
            # en links y después en nodos, y un id puede coincidir en ambos
            # espacios de nombres (un movimiento de nodo debe tocar el nodo).
            doc = self.docs.get("network")
            if doc is None:
                return "red no cargada"
            entity = (doc.links if etype == "link" else doc.nodes).get(eid)
        else:
            doc, entity = self._locate(fmt, eid)
        if entity is None:
            return "entidad inexistente"
        for key, val in after.items():
            if before.get(key) != val:
                entity.set(key, val)
        doc.info.edited = True
        return None

    def _facility_doc_and_container(self):
        """(contenedor ``<facilities>``, FacilitiesDoc) o ``(None, None)``.

        El contenedor es la raíz del doc cargado; ``None`` si el formato no
        está en la sesión (el replay se descarta con motivo, nunca aborta).
        """
        doc = self.docs.get("facilities")
        if not (isinstance(doc, TypedDoc) and doc.format == "facilities"):
            return None, None
        container = doc.root if doc.root.tag == "facilities" \
            else doc.root.find("facilities")
        if container is None:
            return None, None
        return container, doc

    def _replay_delete_facility(self, eid: str) -> str | None:
        """Baja de una facility en el replay: idempotente (como red).

        Quita la Entity de ``doc.facilities`` y su ``<facility>`` del
        contenedor; guarda posición/attrs/hijos en el stash para que una
        recreación con el mismo id restaure el XML original byte-idéntico.
        """
        _container, doc = self._facility_doc_and_container()
        if doc is None:
            return "facilities no cargadas"
        entity = next((e for e in doc.facilities if e.id == eid), None)
        if entity is None:
            return None  # idempotente: ya no existe
        container = doc.root if doc.root.tag == "facilities" \
            else doc.root.find("facilities")
        doc.facilities.remove(entity)
        if container is not None:
            try:
                index = container.children.index(entity.node)
            except ValueError:
                doc.info.edited = True
                return None
            container.children.remove(entity.node)
            self._removed_entities[("facility", eid)] = (
                container, index, entity.node)
        doc.info.edited = True
        return None

    def _replay_delete(self, etype: str, eid: str) -> str | None:
        """Replay de un BORRADO (reversión de una alta): idempotente.

        Quitar una entidad que ya no existe no es error (devuelve None): la
        entrada del journal puede reaplicarse tras un replay parcial.
        """
        if etype == "facility":
            return self._replay_delete_facility(eid)
        doc = self.docs.get("network")
        if doc is None:
            return "red no cargada"
        entity = (doc.links if etype == "link" else doc.nodes).pop(eid, None)
        if entity is None:
            return None
        container = doc.root.find("links" if etype == "link" else "nodes")
        if container is not None:
            try:
                index = container.children.index(entity.node)
            except ValueError:
                # El nodo XML ya no cuelga del contenedor (replay parcial
                # previo): el pop del dict ya eliminó la entidad; no hay nada
                # que borrar ni que guardar para restaurarlo.
                doc.info.edited = True
                return None
            container.children.remove(entity.node)
            # guarda posición/attrs: una creación posterior con el mismo id
            # (mitad-1 del split o undo de un delete) restaura el XML exacto.
            self._removed_entities[(etype, eid)] = (container, index, entity.node)
        doc.info.edited = True
        return None

    def _replay_network_journal(self, conn: sqlite3.Connection) -> dict:
        """Reaplica en `conn` las entradas de RED del journal (`edit_session`).

        Solo link/node se aplican sobre el árbol ya cargado; el resto de
        formatos (person/facility/transitLine/module) queda DIFERIDO al export,
        que recarga el escenario completo. Una entrada corrupta se ignora con
        su motivo y nunca aborta el lote. Deja y devuelve el informe en
        ``journal_report``: ``{"applied": n, "deferred": m, "ignored": [...]}``.
        """
        applied = 0
        deferred = 0
        ignored: list[dict] = []
        for entry in storage.journal_read(conn):
            if _JOURNAL_FORMATS.get(entry["entity_type"]) != "network":
                deferred += 1
                continue
            try:
                reason = self._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una entrada corrupta no aborta
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                applied += 1
            else:
                ignored.append({"gid": entry["gid"],
                                "entity_type": entry["entity_type"],
                                "entity_id": entry["entity_id"],
                                "reason": reason})
        self.journal_report = {"applied": applied, "deferred": deferred,
                               "ignored": ignored}
        return self.journal_report
