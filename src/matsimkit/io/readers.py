"""Extracción tipada de filas para storage, sin copiar el árbol (read-only).

Los readers de XML viven en io/__init__.load_file (parseo fiel expat); este
módulo traduce entidades tipadas a filas para GeoPackage. La población se
extrae por persona (streaming-friendly): `population_rows` acepta ROI y límite
para no materializar poblaciones grandes en mk_plans/mk_activities/mk_legs.
"""
from __future__ import annotations

import json
import math
from typing import Iterator

from ..model import (ACT_TAGS, ConfigDoc, FacilitiesDoc, NetworkDoc, PopulationDoc,
                     TransitScheduleDoc)
from .xmlmini import iter_subtrees


def _attrs_json(extra: dict[str, str]) -> str:
    return json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else "{}"


def _holder_attrs(holder) -> dict[str, str]:
    """``{name: valor}`` de un elemento ``<attributes>`` ya localizado.

    MATSim escribe el valor como TEXTO del ``<attribute>``; algunos writers
    usan ``value``. Un valor ausente queda como cadena vacía para que el JSON
    conserve la clave. ``_attrs_json`` ordena las claves: el resultado es
    determinista.
    """
    if holder is None:
        return {}
    values: dict[str, str] = {}
    for attribute in holder.find_all("attribute"):
        name = attribute.get("name")
        if not name:
            continue
        text = attribute.text
        values[name] = text if text is not None else (attribute.get("value") or "")
    return values


def _element_attrs(node) -> dict[str, str]:
    """Atributos propios de una entidad: su hijo ``<attributes>`` (o ``{}``)."""
    if node is None:
        return {}
    return _holder_attrs(node.find("attributes"))


def _coord(value) -> float:
    """Coordenada numérica; ausente, vacía o inválida ⇒ NaN.

    Convención única de todos los readers: NaN en la fila (sqlite lo guarda
    como NULL), nunca una excepción que aborte `Scenario.load`.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _bbox(roi: tuple[float, float, float, float] | None, x: float, y: float) -> bool:
    if roi is None:
        return True
    xmin, ymin, xmax, ymax = roi
    return xmin <= x <= xmax and ymin <= y <= ymax


def network_rows(doc: NetworkDoc) -> Iterator[tuple[str, list[dict]]]:
    """yield ("node", row) y ("link", row).

    El ``<attributes>`` de la raíz ``<network>`` (metadatos de toda la red) no
    tiene fila propia: se adjunta a nodos y links, que lo heredan salvo que la
    entidad traiga su propio ``<attributes>``.
    """
    network_attrs = _holder_attrs(doc.attributes_elem)
    for eid, ent in doc.nodes.items():
        n = ent.node
        x, y = _coord(n.get("x")), _coord(n.get("y"))
        yield "node", {"id": eid, "x": x, "y": y,
                       "attrs_json": _attrs_json(_element_attrs(n) or network_attrs)}
    for eid, ent in doc.links.items():
        l = ent.node
        length = _coord(l.get("length"))
        freespeed = _coord(l.get("freespeed"))
        capacity = _coord(l.get("capacity"))
        permlanes = _coord(l.get("permlanes"))
        yield "link", {
            "id": eid,
            "from_id": l.get("from"),
            "to_id": l.get("to"),
            "length": length,
            "freespeed": freespeed,
            "capacity": capacity,
            "permlanes": permlanes,
            "modes": l.get("modes") or "",
            "attrs_json": _attrs_json(_element_attrs(l) or network_attrs),
        }


def facilities_rows(doc: FacilitiesDoc) -> Iterator[tuple[str, dict]]:
    for ent in doc.facilities:
        f = ent.node
        x, y = _coord(f.get("x")), _coord(f.get("y"))
        yield "facility", {"id": ent.id, "x": x, "y": y,
                           "attrs_json": _attrs_json(_element_attrs(f))}
        link_id = f.get("linkId")
        if link_id:
            yield "facility_link", {"facility_id": ent.id, "link_id": link_id}


def transit_rows(doc: TransitScheduleDoc) -> Iterator[tuple[str, dict]]:
    for eid, ent in doc.stops.items():
        s = ent.node
        x, y = _coord(s.get("x")), _coord(s.get("y"))
        # `linkRefId` es un ATRIBUTO XML (no va en <attributes>) y sin él el
        # editor de transporte del plugin no puede enrutar entre paradas: se
        # materializa junto a los attrs del holder para no perderlo en el GPKG.
        stop_attrs = _element_attrs(s)
        link_ref = s.get("linkRefId")
        if link_ref:
            stop_attrs.setdefault("linkRefId", link_ref)
        yield "stop", {"id": eid, "x": x, "y": y, "name": s.get("name") or "",
                       "attrs_json": _attrs_json(stop_attrs)}
    for line in doc.lines:
        yield "transit_line", {"id": line.id, "name": line.node.get("name") or "",
                               "attrs_json": _attrs_json(_element_attrs(line.node))}
        for rnode in line.node.find_all("transitRoute"):
            rid = rnode.get("id", "")
            yield "transit_route", {
                "id": rid, "line_id": line.id,
                "mode": _route_mode(rnode) or "",
                "attrs_json": _attrs_json(_element_attrs(rnode)),
            }
            dep = rnode.find("departures")
            if dep is not None:
                for d in dep.find_all("departure"):
                    yield "departure", {
                        "id": d.get("id", ""), "route_id": rid, "line_id": line.id,
                        "departure_time": d.get("departureTime") or "",
                        "attrs_json": _attrs_json(_element_attrs(d)),
                    }


def _route_mode(rnode) -> str | None:
    # transitSchedule_v1/v2.dtd: el elemento es <transportMode>, no <mode>
    m = rnode.find("transportMode")
    if m is not None:
        return (m.text or "").strip() or None
    return None


def config_rows(doc: ConfigDoc) -> Iterator[tuple[str, dict]]:
    for name, mod in doc.modules.items():
        yield "config_module", {"id": name, "attrs_json": _attrs_json(
            {p.get("name", ""): p.get("value", "") for p in mod.find_all("param")})}


def _person_attrs(person_node) -> dict[str, str]:
    """Atributos de persona que la sesión materializa en ``mk_persons.attrs_json``.

    Hoy solo ``subpopulation``: es el que necesita el replanning del config y el
    enriquecimiento del export. Los demás atributos del plan no se consultan y
    no se duplican en el GPKG.

    MATSim escribe ``<attribute name="subpopulation">`` dentro de
    ``<attributes>``; algunas poblaciones eqasim usan el atributo del propio
    ``<person>``. Vacío/ausente ⇒ subpoblación implícita (sin entrada).
    """
    value = person_node.get("subpopulation")
    if not (value and value.strip()):
        holder = person_node.find("attributes")
        value = None
        if holder is not None:
            for attribute in holder.find_all("attribute"):
                if attribute.get("name") == "subpopulation":
                    value = attribute.text
                    break
    value = (value or "").strip()
    return {"subpopulation": value} if value else {}


def _person_row_block(person_node, roi: tuple[float, float, float, float] | None
                      ) -> tuple[bool, list[tuple[str, dict]]]:
    """(¿emitir la persona?, filas plan/activity/leg) de un nodo ``<person>``.

    Única implementación del mapeo persona → filas: la comparten la ruta de
    árbol (`population_rows`) y la de streaming (`population_rows_stream`), de
    modo que ambas producen exactamente los mismos dicts e ids.

    Con ``roi`` la persona se emite solo si alguna actividad tiene x e y
    finitas dentro del bbox; sus filas se devuelven igualmente (el filtro
    decide sobre la persona, no sobre las actividades).
    """
    pid = person_node.get("id", "")
    plans = list(person_node.find_all("plan"))
    selected_any = any(p.get("selected") == "yes" for p in plans)
    emit_person = roi is None
    rows: list[tuple[str, dict]] = []
    for index, plan in enumerate(plans):
        plan_id = f"{pid}#p{index + 1}"
        rows.append(("plan", {
            "id": plan_id, "person_id": pid,
            "selected": "yes" if plan.get("selected") == "yes"
            else ("no" if selected_any else "unknown"),
            "attrs_json": _attrs_json({}),
        }))
        for child in plan.elems():
            if child.tag in ACT_TAGS:  # v5 <act>, v6 <activity>
                x = _coord(child.get("x"))
                y = _coord(child.get("y"))
                rows.append(("activity", {
                    "plan_id": plan_id, "type": child.get("type") or "",
                    "link_id": child.get("link"), "facility_id": child.get("facility"),
                    "x": x, "y": y,
                    "start_time": child.get("start_time") or child.get("startTime") or "",
                    "end_time": child.get("end_time") or child.get("endTime") or "",
                    "attrs_json": _attrs_json({}),
                }))
                if (roi is not None and math.isfinite(x) and math.isfinite(y)
                        and _bbox(roi, x, y)):
                    emit_person = True
            elif child.tag == "leg":
                rows.append(("leg", {
                    "plan_id": plan_id,
                    "mode": child.get("mode") or "",
                    "dep_time": child.get("dep_time") or child.get("depTime") or "",
                    "trav_time": child.get("trav_time") or child.get("travTime") or "",
                    "attrs_json": _attrs_json({}),
                }))
    return emit_person, rows


def _rows_from_persons(person_nodes, roi, limit) -> Iterator[tuple[str, dict]]:
    """Filas de una secuencia de ``<person>`` (árbol o stream), con ROI/límite."""
    count = 0
    for person_node in person_nodes:
        if limit is not None and count >= limit:
            return
        emit_person, rows = _person_row_block(person_node, roi)
        if not emit_person:
            continue
        count += 1
        yield "person", {"id": person_node.get("id", ""),
                         "attrs_json": _attrs_json(_person_attrs(person_node))}
        yield from rows


def population_rows(doc: PopulationDoc, roi: tuple[float, float, float, float] | None = None,
                    limit: int | None = None) -> Iterator[tuple[str, dict]]:
    """Filas de person/plan/activity/leg desde el árbol del doc.

    Coordenadas ausentes o no numéricas quedan como NaN (nunca abortan la
    carga); el ROI solo emite personas con alguna actividad cuyas x e y sean
    finitas y caigan ambas dentro del bbox.

    Un doc cargado en streaming (`streamed=True`) NO tiene árbol: devolver 0
    filas en silencio ocultaría una población entera. Se lanza el mismo error
    que `doc.tree`; usa `population_rows_stream`.
    """
    if getattr(doc, "streamed", False):
        raise doc._streamed_error("`population_rows` no puede recorrerla")
    # Se recorre el árbol directamente: `doc.persons` materializaría 66k
    # wrappers que la importación no necesita (y encarecería el pico de RAM).
    # No es un generador: el error de arriba debe lanzarse al llamar, no al
    # consumir el iterador.
    return _rows_from_persons(doc.root.find_all("person"), roi, limit)


def population_rows_stream(path: str, roi: tuple[float, float, float, float] | None = None,
                           limit: int | None = None) -> Iterator[tuple[str, dict]]:
    """Filas de person/plan/activity/leg leyendo el XML en streaming.

    Idénticas a `population_rows(doc, roi, limit)` (misma función de mapeo),
    pero sin construir el árbol: cada ``<person>`` se procesa y se suelta. El
    archivo se cierra también si el consumidor corta por `limit` o abandona el
    iterador (el generador propaga el cierre al `SubtreeStream`).

    `limit` corta ANTES de consumir la persona que excede el límite: la cola
    del documento no se parsea y un XML truncado después del corte no se
    detecta en este recorrido (la ruta de árbol lo habría parseado entero). Para
    validar el documento completo, llama sin `limit`.
    """
    stream = iter_subtrees(path, "person")
    try:
        yield from _rows_from_persons(stream, roi, limit)
    finally:
        stream.close()
