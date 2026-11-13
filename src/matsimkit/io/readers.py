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


def _attrs_json(extra: dict[str, str]) -> str:
    return json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else "{}"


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
    """yield ("node", row) y ("link", row)."""
    for eid, ent in doc.nodes.items():
        n = ent.node
        x, y = _coord(n.get("x")), _coord(n.get("y"))
        yield "node", {"id": eid, "x": x, "y": y, "attrs_json": _attrs_json({})}
    for eid, ent in doc.links.items():
        l = ent.node
        length = _coord(l.get("length"))
        freespeed = _coord(l.get("freespeed"))
        capacity = _coord(l.get("capacity"))
        yield "link", {
            "id": eid,
            "from_id": l.get("from"),
            "to_id": l.get("to"),
            "length": length,
            "freespeed": freespeed,
            "capacity": capacity,
            "modes": l.get("modes") or "",
            "attrs_json": _attrs_json({}),
        }


def facilities_rows(doc: FacilitiesDoc) -> Iterator[tuple[str, dict]]:
    for ent in doc.facilities:
        f = ent.node
        x, y = _coord(f.get("x")), _coord(f.get("y"))
        yield "facility", {"id": ent.id, "x": x, "y": y, "attrs_json": _attrs_json({})}
        link_id = f.get("linkId")
        if link_id:
            yield "facility_link", {"facility_id": ent.id, "link_id": link_id}


def transit_rows(doc: TransitScheduleDoc) -> Iterator[tuple[str, dict]]:
    for eid, ent in doc.stops.items():
        s = ent.node
        x, y = _coord(s.get("x")), _coord(s.get("y"))
        yield "stop", {"id": eid, "x": x, "y": y, "name": s.get("name") or "",
                       "attrs_json": _attrs_json({})}
    for line in doc.lines:
        yield "transit_line", {"id": line.id, "name": line.node.get("name") or "",
                               "attrs_json": _attrs_json({})}
        for rnode in line.node.find_all("transitRoute"):
            rid = rnode.get("id", "")
            yield "transit_route", {
                "id": rid, "line_id": line.id,
                "mode": _route_mode(rnode) or "",
                "attrs_json": _attrs_json({}),
            }
            dep = rnode.find("departures")
            if dep is not None:
                for d in dep.find_all("departure"):
                    yield "departure", {
                        "id": d.get("id", ""), "route_id": rid, "line_id": line.id,
                        "departure_time": d.get("departureTime") or "",
                        "attrs_json": _attrs_json({}),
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


def population_rows(doc: PopulationDoc, roi: tuple[float, float, float, float] | None = None,
                    limit: int | None = None) -> Iterator[tuple[str, dict]]:
    """Filas de person/plan/activity/leg.

    Coordenadas ausentes o no numéricas quedan como NaN (nunca abortan la
    carga); el ROI solo emite personas con alguna actividad cuyas x e y sean
    finitas y caigan ambas dentro del bbox.
    """
    count = 0
    for person in doc.persons:
        pid = person.id
        if limit is not None and count >= limit:
            return
        plans = [p for p in person.node.find_all("plan")]
        selected_any = any(p.get("selected") == "yes" for p in plans)
        emit_person = roi is None
        if roi is not None:
            emit_person = False
        rows: list[tuple[str, dict]] = []
        for plan in plans:
            plan_id = f"{pid}#p{plans.index(plan) + 1}"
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
        if emit_person:
            count += 1
            yield "person", {"id": pid, "attrs_json": _attrs_json({})}
            yield from rows
