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
from .model import Entity, TypedDoc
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
