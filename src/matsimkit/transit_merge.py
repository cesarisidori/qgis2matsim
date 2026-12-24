"""Merge de transit del GPKG de sesión en el árbol del transitSchedule.

Las líneas/rutas/salidas nuevas las escribe el editor del plugin en las
tablas ``mk_transit_*`` del GPKG de sesión (ver plugin/qgis2matsim/
transit_actions.py). `Scenario.export` las fusiona en el árbol del
``transitSchedule`` original justo antes de serializarlo: la línea original
no se toca y lo nuevo se añade con la estructura que exige
``transitSchedule_v1/v2.dtd``
(transitLine → transitRoute → transportMode/routeProfile/route/departures).

Qué tabla alimenta qué:
  mk_transit_lines.id/name/attrs_json  → <transitLine id name> (+ <attributes>)
  mk_transit_routes.line_id/id/mode    → <transitRoute id>, <transportMode>
  mk_transit_routes.attrs_json         → route_links → <route><link refId>
                                         route_profile → <routeProfile><stop>
  mk_departures.route_id/id/...        → <departures><departure>
  mk_stops.id/x/y/name/attrs_json      → <transitStops><stopFacility> (solo
                                         ids ausentes; cubre el proyecto sin
                                         transitSchedule original)

R0/R1/R2: el journal de red no cambia (las altas de transit NO son
undoables: su fuente es la tabla, no ``mk_journal``); el undo/redo y el
replay de link/node siguen intactos. El merge es idempotente: solo agrega
ids ausentes del árbol, así exportar dos veces no duplica.

Split del Hito 4: este bloque vivía al final de ``session.py``; es puro
(sqlite + xmlmini) y no toca la fachada `Scenario` más que por sus dos
funciones públicas.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .io.xmlmini import MNode, _serialize_elem
from .model import Entity, TransitScheduleDoc

# ------------------------------------------------------- export de transit
#
# Las líneas/rutas/salidas nuevas las escribe el editor del plugin en las
# tablas ``mk_transit_*`` del GPKG de sesión (ver transit_actions). El export
# las fusiona en el árbol del ``transitSchedule`` original justo antes de
# serializarlo: la línea original no se toca y lo nuevo se añade con la
# estructura que exige ``transitSchedule_v1/v2.dtd``
# (transitLine → transitRoute → transportMode/routeProfile/route/departures).
#
# Qué tabla alimenta qué:
#   mk_transit_lines.id/name/attrs_json  → <transitLine id name> (+ <attributes>)
#   mk_transit_routes.line_id/id/mode    → <transitRoute id>, <transportMode>
#   mk_transit_routes.attrs_json         → route_links → <route><link refId>
#                                          route_profile → <routeProfile><stop>
#   mk_departures.route_id/id/...        → <departures><departure>
#
# R0/R1/R2: el journal de red no cambia (las altas de transit NO son
# undoables: su fuente es la tabla, no ``mk_journal``); el undo/redo y el
# replay de link/node siguen intactos. El merge es idempotente: solo agrega
# ids ausentes del árbol, así exportar dos veces no duplica. Las rutas con
# autoría del editor (``attrs_json`` con ``route_profile``) se ACTUALIZAN
# in-place si su contenido difiere (paradas del profile, horarios y
# salidas, incluidas las bajas de ``mk_departures``); las importadas sin
# ``route_profile`` quedan intactas salvo salidas nuevas.

#: Claves del stop donde el XML/GPKG declaran el link de la parada.
_STOP_LINK_KEYS = ("linkRefId", "linkrefid", "link_ref_id", "link_id", "link")

#: ``class`` de ``<attribute>``: el DTD lo exige (``CDATA #REQUIRED``) y
#: MATSim lo usa para reconstruir el tipo al leer. Las altas del editor son
#: texto, así que el default documentado es ``java.lang.String``.
_ATTRIBUTE_CLASS = "java.lang.String"

#: Atributos XML que el DTD de ``stopFacility`` declara; el resto de
#: ``attrs_json`` va al hijo ``<attributes>`` (el DTD rechaza atributos
#: desconocidos).
_STOP_XML_ATTRS = ("id", "x", "y", "linkRefId", "isBlocking", "name")

#: Claves que ya se resuelven desde atributos dedicados de ``stopFacility``.
_STOP_RESERVED = frozenset(
    (*_STOP_XML_ATTRS, *_STOP_LINK_KEYS))


def _json_object(raw: Any) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _session_transit_rows(conn: sqlite3.Connection
                          ) -> tuple[list[dict], list[dict], list[dict]]:
    """Filas (lines, routes, departures) del GPKG, en orden de inserción.

    Un GPKG sin tablas de transporte (escenario sin schedule) devuelve tres
    listas vacías; cualquier otra lectura es SQLite puro, sin PyQGIS.
    """
    try:
        lines = [{"id": row[0], "name": row[1], "attrs_json": row[2]}
                 for row in conn.execute(
                     "SELECT id, name, attrs_json FROM mk_transit_lines"
                     " ORDER BY fid")]
    except sqlite3.Error:
        return [], [], []
    try:
        routes = [{"id": row[0], "line_id": row[1], "mode": row[2],
                   "attrs_json": row[3]}
                  for row in conn.execute(
                      "SELECT id, line_id, mode, attrs_json"
                      " FROM mk_transit_routes ORDER BY fid")]
    except sqlite3.Error:
        routes = []
    try:
        departures = [{"id": row[0], "route_id": row[1], "line_id": row[2],
                       "departure_time": row[3], "attrs_json": row[4]}
                      for row in conn.execute(
                          "SELECT id, route_id, line_id, departure_time,"
                          " attrs_json FROM mk_departures ORDER BY fid")]
    except sqlite3.Error:
        departures = []
    return lines, routes, departures


def _session_stop_rows(conn: sqlite3.Connection) -> list[dict]:
    """Filas de ``mk_stops`` (id/x/y/name/attrs_json), en orden de inserción.

    Sin la tabla (escenario importado sin paradas) devuelve ``[]``.
    """
    try:
        return [{"id": row[0], "x": row[1], "y": row[2], "name": row[3],
                 "attrs_json": row[4]}
                for row in conn.execute(
                    "SELECT id, x, y, name, attrs_json FROM mk_stops"
                    " ORDER BY fid")]
    except sqlite3.Error:
        return []


def _dedent(indent: str) -> str:
    """Indentación de cierre de un nivel (``"\\n    "`` → ``"\\n  "``)."""
    if indent.endswith("  ") and "\n" in indent:
        return indent[:-2]
    return "\n"


def _inner_indent(indent: str) -> str:
    """Indentación de los hijos de un elemento con esa indentación de cierre."""
    if not indent.startswith("\n"):
        return "\n  "
    return indent + "  "


def _append_child(parent: MNode, node: MNode, child_indent: str) -> None:
    """Agrega ``node`` conservando la sangría del cierre de ``parent``.

    Reutiliza el tail del último hijo como indentación de cierre y deja al
    nuevo hijo la indentación de sus hermanos: el XML añadido queda alineado
    con el original sin tocar su contenido (solo whitespace del último tail).
    """
    close = _dedent(child_indent)
    if parent.children:
        last = parent.children[-1]
        if last.tail is not None:
            close = last.tail
            last.tail = child_indent
    elif parent.text is None:
        parent.text = child_indent
    node.tail = close
    parent.children.append(node)


def _attributes_node(extra: dict, inner: str, close: str) -> MNode:
    """``<attributes><attribute name="..." class="...">valor</attribute>``.

    ``class`` es obligatorio en el DTD (``CDATA #REQUIRED``): sin él MATSim
    rechaza el archivo al leer. Las altas del editor son texto plano.
    """
    holder = MNode("attributes", text=inner)
    items = sorted(extra.items(), key=lambda item: str(item[0]))
    for index, (name, value) in enumerate(items):
        attribute = MNode(
            "attribute",
            {"name": str(name), "class": _ATTRIBUTE_CLASS},
            text="" if value is None else str(value))
        attribute.tail = close if index == len(items) - 1 else inner
        holder.children.append(attribute)
    return holder


def _container_node(tag: str, children: list[MNode], inner: str,
                    close: str) -> MNode:
    """Contenedor (route/routeProfile/departures) con hijos ya construidos."""
    node = MNode(tag)
    if not children:
        return node  # self-closing (<route/>): válido para el DTD
    node.text = inner
    for index, child in enumerate(children):
        child.tail = close if index == len(children) - 1 else inner
        node.children.append(child)
    return node


def _new_transit_line_node(row: dict) -> MNode:
    attrs = {"id": str(row.get("id") or "")}
    name = str(row.get("name") or "").strip()
    if name:
        attrs["name"] = name
    # Los hijos se agregan con `_append_child(line, ..., "\n    ")`.
    return MNode("transitLine", attrs, text="\n    ")


def _new_transit_route_node(row: dict, departures: list[dict]) -> MNode:
    """``<transitRoute>`` con TODOS los hijos que el DTD exige.

    ``transportMode``, ``routeProfile`` y ``departures`` son obligatorios en
    ``transitSchedule_v1/v2.dtd`` (vacíos válidos): una ruta sin salidas debe
    emitir ``<departures/>`` o MATSim (TransitScheduleReaderV2 con DTD_ONLY)
    rechaza el archivo. El modo sin dato cae a ``pt``.
    """
    node = MNode("transitRoute", {"id": str(row.get("id") or "")},
                 text="\n      ")
    attrs = _json_object(row.get("attrs_json"))
    links = attrs.pop("route_links", None)
    profile = attrs.pop("route_profile", None)
    if attrs:
        _append_child(node, _attributes_node(attrs, "\n        ", "\n      "),
                      "\n      ")
    mode = str(row.get("mode") or "").strip() or "pt"
    _append_child(node, MNode("transportMode", text=mode), "\n      ")
    stops = []
    if isinstance(profile, list):
        entries = [entry for entry in profile
                   if isinstance(entry, dict) and entry.get("refId") not in (None, "")]
        for index, entry in enumerate(entries):
            attrs = {
                "refId": str(entry["refId"]),
                "departureOffset": str(entry.get("departureOffset") or "00:00:00"),
            }
            # MATSim exige arrivalOffset en la ÚLTIMA parada (el validador
            # marca "The last stop does not contain any arrival offset" y el
            # DTD lo declara opcional): si el plan no lo trae (plans legacy
            # previos al fix), se escribe igual a su departureOffset — el
            # vehículo llega y termina el servicio ahí.
            if index == len(entries) - 1 and not entry.get("arrivalOffset"):
                attrs["arrivalOffset"] = attrs["departureOffset"]
            elif entry.get("arrivalOffset"):
                attrs["arrivalOffset"] = str(entry["arrivalOffset"])
            stops.append(MNode("stop", attrs))
    _append_child(node, _container_node("routeProfile", stops,
                                        "\n        ", "\n      "),
                  "\n      ")
    link_nodes = []
    if isinstance(links, list):
        for link_id in links:
            if link_id not in (None, ""):
                link_nodes.append(MNode("link", {"refId": str(link_id)}))
    _append_child(node, _container_node("route", link_nodes,
                                        "\n        ", "\n      "),
                  "\n      ")
    departure_nodes = [_new_departure_node(dep) for dep in departures
                       if str(dep.get("id") or "").strip()
                       and str(dep.get("departure_time") or "").strip()]
    _append_child(node, _container_node("departures", departure_nodes,
                                        "\n        ", "\n      "),
                  "\n      ")
    return node


def _new_departure_node(row: dict) -> MNode:
    attrs = {"id": str(row.get("id") or ""),
             "departureTime": str(row.get("departure_time") or "")}
    for key, value in sorted(_json_object(row.get("attrs_json")).items()):
        if key in ("id", "departureTime") or value is None:
            continue
        attrs[str(key)] = str(value)
    return MNode("departure", attrs)


def _stop_attrs(row: dict) -> dict[str, str]:
    """Atributos XML de ``<stopFacility>`` desde una fila de ``mk_stops``.

    El DTD solo admite los atributos de ``_STOP_XML_ATTRS`` y exige ``x``/``y``;
    un stop sin coordenadas es error accionable, no un XML inválido.
    """
    stop_id = str(row.get("id") or "").strip()
    extra = _json_object(row.get("attrs_json"))
    attrs: dict[str, str] = {"id": stop_id}
    for key in ("x", "y"):
        value = row.get(key)
        if value is None or str(value).strip() == "":
            value = extra.get(key)
        if value is None or str(value).strip() == "":
            raise ValueError(
                f"la parada '{stop_id}' no declara '{key}' en mk_stops: "
                "MATSim exige x/y en <stopFacility>. Corrige la parada (o "
                "quítala del GPKG) antes de exportar.")
        attrs[key] = str(value).strip()
    link_ref = None
    for key in _STOP_LINK_KEYS:
        value = extra.get(key)
        if value is not None and str(value).strip():
            link_ref = str(value).strip()
            break
    if link_ref:
        attrs["linkRefId"] = link_ref
    blocking = extra.get("isBlocking")
    if blocking is not None and str(blocking).strip():
        attrs["isBlocking"] = str(blocking).strip()
    name = str(row.get("name") or extra.get("name") or "").strip()
    if name:
        attrs["name"] = name
    return attrs


def _update_stop_node(node: MNode, row: dict) -> bool:
    """Actualiza in-place los atributos que el GPKG conoce; ``True`` si cambió.

    El GPKG manda SOLO para los atributos que declara (id/x/y/name/linkRefId/
    isBlocking): los extras del XML original (hijos ``<attributes>`` u otros
    atributos) no se tocan, y un atributo que el GPKG no declara no se borra.
    """
    changed = False
    for key, value in _stop_attrs(row).items():
        if key == "id":
            continue
        if node.get(key) != value:
            node.set_attr(key, value)
            changed = True
    return changed


def _new_stop_node(row: dict) -> MNode | None:
    """``<stopFacility>`` desde una fila de ``mk_stops`` (id obligatorio).

    Las claves extra de ``attrs_json`` van al hijo ``<attributes>`` (con
    ``class``) y un stop nuevo sin coordenadas es error accionable, no un XML
    inválido.
    """
    stop_id = str(row.get("id") or "").strip()
    if not stop_id:
        return None
    extra = _json_object(row.get("attrs_json"))
    attrs = _stop_attrs(row)
    node = MNode("stopFacility", attrs)
    leftovers = {key: value for key, value in sorted(extra.items())
                 if key not in _STOP_RESERVED and value is not None}
    if leftovers:
        _append_child(node, _attributes_node(leftovers, "\n        ",
                                             "\n      "),
                      "\n      ")
    return node


def _merge_stops(doc: TransitScheduleDoc, rows: list[dict]) -> bool:
    """Agrega a ``<transitStops>`` las paradas del GPKG con id ausente.

    El contenedor se crea si el documento no lo tenía (proyecto desde cero) y
    se inserta respetando el orden del DTD
    ``(attributes?, transitStops?, minimalTransferTimes?, transitLine*)``: tras
    ``<attributes>`` y antes de ``<minimalTransferTimes>``/``<transitLine>``.
    Las paradas originales conservan sus atributos: solo se añade lo que no
    existe por id (comparado sin espacios), y el GPKG actualiza in-place los
    atributos que declara de una parada ya presente.
    """
    changed = False
    existing = {str(stop_id).strip() for stop_id in doc.stops}
    new_nodes: list[MNode] = []
    for row in rows:
        stop_id = str(row.get("id") or "").strip()
        if not stop_id:
            continue
        holder_node = doc.stops.get(stop_id)
        if holder_node is not None:
            # Parada ya presente en el XML: el GPKG actualiza solo los
            # atributos que declara (x/y/name/linkRefId/isBlocking).
            if _update_stop_node(holder_node.node, row):
                changed = True
            continue
        node = _new_stop_node(row)
        if node is None:
            continue
        existing.add(node.attrs["id"])
        new_nodes.append(node)
    holder = doc.root.find("transitStops")
    if holder is None:
        holder = _container_node("transitStops", new_nodes, "\n    ", "\n  ")
        holder.tail = "\n  "
        index = len(doc.root.children)
        for position, child in enumerate(doc.root.children):
            if child.tag in ("minimalTransferTimes", "transitLine"):
                index = position
                break
        doc.root.children.insert(index, holder)
    else:
        inner = holder.text or _inner_indent(doc.root.text or "\n  ")
        for node in new_nodes:
            _append_child(holder, node, inner)
    for node in new_nodes:
        doc.stops[node.attrs["id"]] = Entity(node, node.attrs["id"])
    return changed or bool(new_nodes)


def new_transit_schedule_doc(name: str = "transitSchedule.xml") -> TransitScheduleDoc:
    """Documento ``transitSchedule`` NUEVO (última versión) con `<transitStops/>`."""
    from .io.writers import make_doc

    doc = make_doc("transitSchedule", name)
    _append_child(doc.root, MNode("transitStops"), "\n  ")
    doc.info.edited = True
    return doc


def build_transit_schedule_doc(conn: sqlite3.Connection
                               ) -> TransitScheduleDoc | None:
    """Crea un ``transitSchedule`` desde el GPKG (escenario sin schedule).

    Devuelve ``None`` si no hay servicio real: una línea sin ruta o una ruta
    cuyo ``line_id`` no corresponde a ninguna línea (huérfana) no describe
    nada. Las paradas salen de ``mk_stops`` (las que el editor importó o
    dibujó), con ``linkRefId`` desde ``attrs_json``.
    """
    lines, routes, departures = _session_transit_rows(conn)
    line_ids = {str(row.get("id") or "").strip() for row in lines} - {""}
    served_lines = {
        str(row.get("line_id") or "").strip()
        for row in routes
        if str(row.get("id") or "").strip()
        and str(row.get("line_id") or "").strip() in line_ids
    }
    if not served_lines:
        return None
    doc = new_transit_schedule_doc()
    if not _merge_transit_entities(doc, lines, routes, departures,
                                   _session_stop_rows(conn)):
        return None
    return doc


def _merge_transit_entities(doc: TransitScheduleDoc, lines: list[dict],
                            routes: list[dict], departures: list[dict],
                            stops: list[dict] | None = None) -> bool:
    """Fusiona filas del GPKG en ``doc``; solo agrega ids ausentes.

    El DTD exige unicidad de ``transitRoute.id``/``departure.id`` SOLO dentro
    de su ``transitLine``, así que todas las claves internas son
    ``(line_id, route_id)``: dos líneas con la misma ruta id conviven y las
    salidas nunca se cuelgan de la línea equivocada.
    """
    changed = _merge_stops(doc, stops or [])
    line_entities = {str(entity.id).strip(): entity for entity in doc.lines}
    routes_by_line: dict[str, list[dict]] = {}
    for row in routes:
        line_id = str(row.get("line_id") or "").strip()
        if line_id and str(row.get("id") or "").strip():
            routes_by_line.setdefault(line_id, []).append(row)
    departures_by_route: dict[tuple[str, str], list[dict]] = {}
    for row in departures:
        route_id = str(row.get("route_id") or "").strip()
        line_id = str(row.get("line_id") or "").strip()
        if route_id:
            departures_by_route.setdefault((line_id, route_id), []).append(row)

    known_routes: dict[tuple[str, str], MNode] = {}
    for entity in doc.lines:
        line_id = str(entity.id).strip()
        for route_node in entity.node.find_all("transitRoute"):
            route_id = str(route_node.get("id") or "").strip()
            known_routes[(line_id, route_id)] = route_node

    def append_route(line_id: str, line_node: MNode, row: dict) -> None:
        nonlocal changed
        route_id = str(row.get("id") or "").strip()
        route_node = _new_transit_route_node(
            row, departures_by_route.get((line_id, route_id), []))
        _append_child(line_node, route_node, line_node.text or "\n    ")
        known_routes[(line_id, route_id)] = route_node
        changed = True

    def update_route(line_id: str, route_id: str, row: dict) -> bool:
        """Reconstruye la ruta del editor y la trasplanta in-place.

        ``True`` solo si el contenido canónico difiere (re-export no-op). El
        GPKG manda: refleja paradas/horarios del profile, altas, CAMBIOS y
        BAJAS de ``mk_departures`` (la reconstrucción sale de las filas).
        """
        route_node = known_routes[(line_id, route_id)]
        rebuilt = _new_transit_route_node(
            row, departures_by_route.get((line_id, route_id), []))
        if _serialize_elem(route_node) == _serialize_elem(rebuilt):
            return False
        route_node.attrs = rebuilt.attrs
        route_node.text = rebuilt.text
        route_node.children = rebuilt.children
        return True

    def update_line(line_id: str, entity: Entity, row: dict) -> bool:
        """``name`` y ``<attributes>`` de la línea desde mk_transit_lines.

        Solo se llama cuando la línea trae una ruta con autoría del editor:
        la fila del GPKG manda para lo que declara, y lo que no declara
        (``attrs_json`` vacío) no toca los ``<attributes>`` del XML original.
        """
        changed = False
        name = str(row.get("name") or "").strip()
        if name and entity.node.get("name") != name:
            entity.node.set_attr("name", name)
            changed = True
        extra = _json_object(row.get("attrs_json"))
        if extra:
            rebuilt = _attributes_node(extra, "\n      ", "\n    ")
            existing = entity.node.find("attributes")
            if existing is None:
                _append_child(entity.node, rebuilt, entity.node.text or "\n    ")
                changed = True
            elif _serialize_elem(existing) != _serialize_elem(rebuilt):
                existing.attrs = rebuilt.attrs
                existing.text = rebuilt.text
                existing.children = rebuilt.children
                changed = True
        return changed

    for row in lines:
        line_id = str(row.get("id") or "").strip()
        if not line_id:
            continue
        pending = []
        line_touched = False
        for route in routes_by_line.get(line_id, []):
            route_id = str(route.get("id") or "").strip()
            if (line_id, route_id) not in known_routes:
                pending.append(route)
            elif _json_object(route.get("attrs_json")).get("route_profile"):
                if update_route(line_id, route_id, route):
                    line_touched = True
        entity = line_entities.get(line_id)
        if entity is not None:
            for route in pending:
                append_route(line_id, entity.node, route)
            if line_touched and update_line(line_id, entity, row):
                changed = True
            continue
        if not pending:
            # Una línea sin transitRoute no describe servicio: no se inventa.
            continue
        line_node = _new_transit_line_node(row)
        extra = _json_object(row.get("attrs_json"))
        if extra:
            _append_child(line_node,
                          _attributes_node(extra, "\n      ", "\n    "),
                          "\n    ")
        _append_child(doc.root, line_node, doc.root.text or "\n  ")
        entity = Entity(line_node, line_id)
        doc.lines.append(entity)
        line_entities[line_id] = entity
        for route in pending:
            append_route(line_id, line_node, route)

    # Salidas NUEVAS de rutas que ya existían (ruta nueva ya las trae).
    for (line_id, route_id), route_node in known_routes.items():
        holder = route_node.find("departures")
        existing = ({str(dep.get("id") or "").strip()
                     for dep in holder.find_all("departure")}
                    if holder is not None else set())
        new_rows = [dep for dep in departures_by_route.get((line_id, route_id), [])
                    if str(dep.get("id") or "").strip()
                    and str(dep.get("id") or "").strip() not in existing
                    and str(dep.get("departure_time") or "").strip()]
        if not new_rows:
            continue
        if holder is None:
            holder = _container_node("departures", [], "", "")
            _append_child(route_node, holder, route_node.text or "\n      ")
        inner = holder.text or _inner_indent(route_node.text or "\n      ")
        for dep_row in new_rows:
            _append_child(holder, _new_departure_node(dep_row), inner)
            existing.add(str(dep_row.get("id") or "").strip())
        changed = True

    return changed

