"""Motor de journal de matsimkit: replay, undo/redo y stash de bajas.

Este módulo concentra TODA la lógica que registra y reaplica cambios en
``mk_journal`` (GPKG de sesión): edición de atributos, altas y bajas de
link/node, cortes, movimiento de nodos (con recálculo de longitudes), vías
bidireccionales, inversión de sentido, undo/redo, rollback de un intento
fallido y el replay que reconstruye el estado al cargar/exportar. `Scenario`
lo hereda (`JournalMixin`), así que su API pública no cambia; la fachada sigue
en `matsimkit.session`.

Contrato del mixin: el huésped (`Scenario`) aporta

- ``docs``: ``format → TypedDoc/RawDoc`` ya cargados;
- ``conn``: conexión al GPKG de sesión (``None`` = sesión sin journal);
- ``meta``: `ScenarioMeta` (CRS y confirmación, para las capas espaciales);
- ``_removed_entities``: stash de bajas (``(entity_type, entity_id)`` →
  ``(contenedor, índice, MNode)``) que permite recrear la entidad en su
  posición y orden de atributos originales;
- ``journal_report``: informe del último replay.

No importa `matsimkit.session` (evita ciclos) ni depende de QGIS/PyQt: solo de
los tipos compartidos de `io.xmlmini`/`model` y de `storage`.

Alcance: este journal cubre la RED (link/node: altas, bajas, cortes,
movimientos) y las ediciones de atributo de las demás entidades. Las
líneas/rutas/salidas de transporte NUEVAS no se journalizan (no son
undoables): el editor del plugin las escribe en
``mk_transit_lines``/``mk_transit_routes``/``mk_departures`` y
`matsimkit.session.Scenario.export` las fusiona en el ``transitSchedule`` al
exportar. Los changesets guardan el snapshot de este journal de red; el
transporte sigue su propia tabla.
"""
from __future__ import annotations

import math
import sqlite3

from . import storage
from .io.readers import _coord, network_rows
from .io.xmlmini import MNode
from .model import Entity, TypedDoc, parse_epsg

# entity_type del journal → formato del doc (replay)
_JOURNAL_FORMATS = {
    "link": "network", "node": "network", "person": "population",
    "facility": "facilities", "transitLine": "transitSchedule",
}


#: Columnas mk_* de altas cuyo atributo XML cambia de nombre.
_CREATE_ATTR_MAP = {"from_id": "from", "to_id": "to"}


def _existing_gpkg_state(path: str) -> tuple[int, int]:
    """(filas de mk_journal, filas de mk_findings) de un GPKG existente.

    Devuelve (0, 0) si el archivo no es SQLite o no tiene esas tablas: en ese
    caso la protección sigue aplicando (política conservadora), solo cambia el
    mensaje de error.
    """
    try:
        conn = sqlite3.connect(path)
    except sqlite3.Error:
        return 0, 0
    try:
        counts = []
        for table in ("mk_journal", "mk_findings"):
            try:
                counts.append(int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]))
            except sqlite3.Error:
                counts.append(0)
        return counts[0], counts[1]
    finally:
        conn.close()


def _journal_has_person_edits(journal: str | None) -> bool:
    """¿El journal trae ediciones de persona? (requieren los nodos del árbol).

    Un journal inexistente/ilegible o sin `mk_journal` devuelve False: el error
    real (si lo hay) lo reporta el replay posterior con su mensaje habitual.
    """
    if not journal:
        return False
    conn = storage.open_gpkg(journal)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM mk_journal WHERE entity_type = 'person'").fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False
    finally:
        conn.close()


class JournalMixin:
    """Operaciones journalizadas y su replay sobre el árbol en vivo.

    Ver el docstring del módulo para el contrato que aporta la clase huésped.
    """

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

    # ------------------------------------------------------- undo / redo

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
                        and entry["entity_type"] in ("link", "node")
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
        if entry["entity_type"] in ("link", "node") and before is None \
                and isinstance(after, dict):
            # alta: la reversión es el BORRADO de la entidad (after=None);
            # `_replay_entry` lo interpreta como tal.
            return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                    "before": after, "after": None}
        if not isinstance(before, dict):
            return None
        return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                "before": after, "after": dict(before)}

    def sync_links_table(self) -> int:
        """Reescribe ``mk_links`` del GPKG de sesión desde la red cargada.

        El registro de ediciones sincroniza vía `commitChanges` de QGIS; undo/
        redo no pasan por el buffer, así que la tabla se reescribe aquí (mismo
        camino que `_fill_gpkg`: filas de `network_rows` + geometría de
        nodos). Devuelve el número de links reescritos.

        DECISIÓN (Hito 2.2): reescritura completa con UN `executemany`, no
        actualización incremental por ids. `sync_*_table` es la red de
        seguridad de undo/redo y del corte: ahí no se conoce la lista de
        entidades afectadas y una fila puede cambiar de geometría, aparecer o
        desaparecer. Propagar ids desde cada mutación duplicaría estado y
        abriría la puerta a tablas desincronizadas; el DELETE + `executemany`
        deja la tabla EXACTAMENTE igual al árbol (misma invariante que
        `_fill_gpkg`) y para 10k links queda muy por debajo de 0.5 s.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_links")
        rows: list[dict] = []
        geoms: list[bytes | None] = []
        for kind, row in network_rows(net):
            if kind != "link":
                continue
            coords = None
            if srs_id:
                a = net.nodes.get(row["from_id"])
                b = net.nodes.get(row["to_id"])
                if a and b:
                    # Misma convención que el import (`readers._coord`): una
                    # coordenada basura da NaN y la fila se escribe igual, en
                    # vez de reventar el sync y dejar el journal a medias.
                    coords = [(_coord(a.node.get("x")), _coord(a.node.get("y"))),
                              (_coord(b.node.get("x")), _coord(b.node.get("y")))]
            rows.append(row)
            geoms.append(storage.line_blob(coords, srs_id) if coords else None)
        return storage.insert_features(self.conn, "mk_links", rows, geoms)

    def sync_nodes_table(self) -> int:
        """Reescribe ``mk_nodes`` del GPKG de sesión desde la red cargada.

        Espejo de `sync_links_table` para el otro lado del corte: undo/redo y
        `split_link` mutan el árbol sin pasar por el buffer de QGIS, así que la
        fila del nodo nuevo (o la que desaparece al deshacer) solo llega al
        GPKG reescribiendo la tabla. La geometría es el point del nodo, con el
        MISMO srs_id que usan los links (`meta.crs` confirmado; sin CRS no hay
        capa espacial). No hace commit: el caller decide, igual que en
        `sync_links_table`. Devuelve el número de nodos reescritos.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_nodes")
        rows: list[dict] = []
        geoms: list[bytes | None] = []
        for kind, row in network_rows(net):
            if kind != "node":
                continue
            rows.append({key: row[key] for key in
                         ("id", "x", "y", "attrs_json")})
            geoms.append(storage.point_blob(row["x"], row["y"], srs_id)
                         if srs_id else None)
        return storage.insert_features(self.conn, "mk_nodes", rows, geoms)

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

    # ---------------------------------------------------------------- replay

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

    def _replay_delete(self, etype: str, eid: str) -> str | None:
        """Replay de un BORRADO (reversión de una alta): idempotente.

        Quitar una entidad que ya no existe no es error (devuelve None): la
        entrada del journal puede reaplicarse tras un replay parcial.
        """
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
                index = len(container.children)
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


# --------------------------------------------------------------- helpers

def _float_ok(value) -> bool:
    """¿El valor de una columna numérica opcional parsea a float?

    ``None`` cuenta como ausente (la columna es opcional); una cadena vacía o
    no numérica NO vale (``float("")``/``float("mucho")`` levantan).
    """
    if value is None:
        return True
    try:
        float(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _finite_number(value) -> float | None:
    """Número finito desde texto/número; ``None`` si ausente o inválido."""
    if value is None or value == "":
        return None
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _numeric_text(value, parsed: float) -> str:
    """Texto de una coordenada nueva conservando el estilo del caller.

    Se prefiere el texto original cuando representa el MISMO número (``300.0``
    sigue siendo ``300.0`` aunque llegue como float de QGIS); así un
    movimiento que no cambia una coordenada no reescribe su formato y el diff
    queda mínimo. Un valor no textual (float puro) cae a ``str(parsed)``.
    """
    text = str(value).strip()
    try:
        if math.isfinite(float(text)) and float(text) == parsed:
            return text
    except (TypeError, ValueError):
        pass
    return str(parsed)


def _length_text(value: float) -> str:
    """Longitud calculada en texto estable (enteros sin ``.0``)."""
    value = float(value)
    if value.is_integer():
        return str(int(value))
    return repr(value)


def _next_numeric_id(values) -> str:
    """Siguiente id numérico libre (mismo patrón que el plugin: ``1``, ``2``…).

    Los ids no numéricos (``l1``) se ignoran; sin ids numéricos devuelve
    ``"1"``. Es la versión de núcleo de `edit_logic.next_numeric_id`, que
    journal.py no puede importar (plugin → núcleo).
    """
    numbers = []
    for value in values:
        try:
            numbers.append(int(str(value)))
        except (TypeError, ValueError):
            continue
    return str(max(numbers) + 1 if numbers else 1)


def _append_entity(container: MNode, tag: str, xml_attrs: dict[str, str]) -> MNode:
    """Agrega un elemento nuevo al contenedor copiando la sangría del último hijo.

    El export re-serializa el árbol: sin tail, la entidad nueva quedaría
    pegada al elemento anterior y ensuciaría el diff del XML.
    """
    node = MNode(tag, xml_attrs)
    for child in reversed(container.children):
        if child.tail:
            node.tail = child.tail
            break
    container.children.append(node)
    return node


def _ordered_attrs(base: dict[str, str], values: dict[str, str]) -> dict[str, str]:
    """Attrs con el ORDEN de ``base`` y los VALORES de ``values``.

    El journal serializa con ``sort_keys``, así que recrear un ``<link>``
    borrado desde el dict del journal emitiría los atributos en orden
    alfabético y el undo dejaría de ser byte-idéntico al XML original. Aquí el
    orden lo aporta el nodo que se guardó al borrarlo y del journal solo se
    toman los valores; las claves que no estaban en ``base`` se añaden al
    final (altas con atributos extra).
    """
    ordered = {key: values[key] for key in base if key in values}
    ordered.update({key: value for key, value in values.items()
                    if key not in ordered})
    return ordered


def _restore_entity(stash, etype: str, xml_attrs: dict[str, str]) -> MNode:
    """Nodo recreado en la posición/attrs guardados por un borrado.

    ``stash`` viene de `Scenario._removed_entities`:
    ``(contenedor, índice, MNode original)``. Se reinserta el mismo ``<link>``/
    ``<node>`` donde estaba (con su ``tail``/``children``) y solo se cambian
    los valores de sus atributos: recrearlo al final con los attrs ordenados
    del journal rompería tanto el orden del XML como la identidad byte a byte
    tras undo. Un ``índice`` fuera de rango (se borraron otros hermanos) cae
    al final del contenedor.
    """
    container, index, old = stash
    node = MNode(etype, _ordered_attrs(dict(old.attrs), xml_attrs),
                 text=old.text, tail=old.tail)
    node.children = list(old.children)
    container.children.insert(min(index, len(container.children)), node)
    return node


def _find_param(module, name: str):
    for p in module.find_all("param"):
        if p.get("name") == name:
            return p
    return None


class _null_ctx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
