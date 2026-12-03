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

from .io.xmlmini import MNode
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
# ids ausentes del árbol, así exportar dos veces no duplica.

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
    """``<attributes><attribute name="...">valor</attribute>…</attributes>``."""
    holder = MNode("attributes", text=inner)
    items = sorted(extra.items(), key=lambda item: str(item[0]))
    for index, (name, value) in enumerate(items):
        attribute = MNode("attribute", {"name": str(name)},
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
    node = MNode("transitRoute", {"id": str(row.get("id") or "")},
                 text="\n      ")
    attrs = _json_object(row.get("attrs_json"))
    links = attrs.pop("route_links", None)
    profile = attrs.pop("route_profile", None)
    if attrs:
        _append_child(node, _attributes_node(attrs, "\n        ", "\n      "),
                      "\n      ")
    mode = str(row.get("mode") or "").strip()
    if mode:
        _append_child(node, MNode("transportMode", text=mode), "\n      ")
    stops = []
    if isinstance(profile, list):
        for entry in profile:
            if not isinstance(entry, dict) or entry.get("refId") in (None, ""):
                continue
            stops.append(MNode("stop", {
                "refId": str(entry["refId"]),
                "departureOffset": str(entry.get("departureOffset") or "00:00:00"),
            }))
    if stops:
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
    if departure_nodes:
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


def _merge_transit_entities(doc: TransitScheduleDoc, lines: list[dict],
                            routes: list[dict], departures: list[dict]) -> bool:
    """Fusiona filas del GPKG en ``doc``; solo agrega ids ausentes."""
    line_entities = {entity.id: entity for entity in doc.lines}
    routes_by_line: dict[str, list[dict]] = {}
    for row in routes:
        line_id = str(row.get("line_id") or "")
        if line_id and str(row.get("id") or ""):
            routes_by_line.setdefault(line_id, []).append(row)
    departures_by_route: dict[str, list[dict]] = {}
    for row in departures:
        route_id = str(row.get("route_id") or "")
        if route_id:
            departures_by_route.setdefault(route_id, []).append(row)

    known_routes: dict[str, MNode] = {}
    for entity in doc.lines:
        for route_node in entity.node.find_all("transitRoute"):
            known_routes[str(route_node.get("id") or "")] = route_node

    changed = False

    def append_route(line_node: MNode, row: dict) -> None:
        nonlocal changed
        route_id = str(row.get("id") or "")
        route_node = _new_transit_route_node(
            row, departures_by_route.get(route_id, []))
        _append_child(line_node, route_node, line_node.text or "\n    ")
        known_routes[route_id] = route_node
        changed = True

    for row in lines:
        line_id = str(row.get("id") or "")
        if not line_id:
            continue
        pending = [route for route in routes_by_line.get(line_id, [])
                   if str(route.get("id") or "") not in known_routes]
        entity = line_entities.get(line_id)
        if entity is not None:
            for route in pending:
                append_route(entity.node, route)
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
            append_route(line_node, route)

    # Salidas NUEVAS de rutas que ya existían (ruta nueva ya las trae).
    for route_id, route_node in known_routes.items():
        holder = route_node.find("departures")
        existing = ({str(dep.get("id") or "") for dep in holder.find_all("departure")}
                    if holder is not None else set())
        new_rows = [dep for dep in departures_by_route.get(route_id, [])
                    if str(dep.get("id") or "").strip()
                    and str(dep.get("id") or "") not in existing
                    and str(dep.get("departure_time") or "").strip()]
        if not new_rows:
            continue
        if holder is None:
            holder = _container_node("departures", [], "", "")
            _append_child(route_node, holder, route_node.text or "\n      ")
        inner = holder.text or _inner_indent(route_node.text or "\n      ")
        for dep_row in new_rows:
            _append_child(holder, _new_departure_node(dep_row), inner)
        changed = True

    return changed

