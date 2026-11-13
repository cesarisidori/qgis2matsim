"""Extracción tipada de filas para storage, sin copiar el árbol (read-only).

Los readers de XML viven en io/__init__.load_file (parseo fiel expat); este
módulo traduce entidades tipadas a filas para GeoPackage. La población se
extrae por persona (streaming-friendly): `population_rows` acepta ROI y límite
para no materializar poblaciones grandes en mk_plans/mk_activities/mk_legs.
"""
from __future__ import annotations

import json
from typing import Iterator

from ..model import ConfigDoc, FacilitiesDoc, NetworkDoc, PopulationDoc, TransitScheduleDoc


def _attrs_json(extra: dict[str, str]) -> str:
    return json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else "{}"


def _bbox(roi: tuple[float, float, float, float] | None, x: float, y: float) -> bool:
    if roi is None:
        return True
    xmin, ymin, xmax, ymax = roi
    return xmin <= x <= xmax and ymin <= y <= ymax


def network_rows(doc: NetworkDoc) -> Iterator[tuple[str, list[dict]]]:
    """yield ("node", row) y ("link", row)."""
    for eid, ent in doc.nodes.items():
        n = ent.node
        try:
            x, y = float(n.get("x", "nan")), float(n.get("y", "nan"))
        except ValueError:
            x = y = float("nan")
        yield "node", {"id": eid, "x": x, "y": y, "attrs_json": _attrs_json({})}
    for eid, ent in doc.links.items():
        l = ent.node
        try:
            length = float(l.get("length", "nan"))
            freespeed = float(l.get("freespeed", "nan"))
            capacity = float(l.get("capacity", "nan"))
        except ValueError:
            length = freespeed = capacity = float("nan")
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
        try:
            x, y = float(f.get("x", "nan")), float(f.get("y", "nan"))
        except ValueError:
            x = y = float("nan")
        yield "facility", {"id": ent.id, "x": x, "y": y, "attrs_json": _attrs_json({})}
        for linkref in f.find_all("link"):
            yield "facility_link", {
                "facility_id": ent.id,
                "link_id": linkref.get("refId"),
            }


def transit_rows(doc: TransitScheduleDoc) -> Iterator[tuple[str, dict]]:
    for eid, ent in doc.stops.items():
        s = ent.node
        try:
            x, y = float(s.get("x", "nan")), float(s.get("y", "nan"))
        except ValueError:
            x = y = float("nan")
        yield "stop", {"id": eid, "x": x, "y": y, "name": s.get("name") or "",
                       "attrs_json": _attrs_json({})}
    for line in doc.lines:
        yield "transit_line", {"id": line.id, "name": line.node.get("name") or "",
                               "attrs_json": _attrs_json({})}
        for rnode in line.node.find_all("transitRoute"):
            rid = rnode.get("id", "")
            yield "transit_route", {
                "id": rid, "line_id": line.id,
                "mode": rnode.get("mode") or _route_mode(rnode) or "",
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
    m = rnode.find("mode")
    if m is not None:
        return (m.text or "").strip() or None
    return None


def config_rows(doc: ConfigDoc) -> Iterator[tuple[str, dict]]:
    for name, mod in doc.modules.items():
        yield "config_module", {"id": name, "attrs_json": _attrs_json(
            {p.get("name", ""): p.get("value", "") for p in mod.find_all("param")})}


def population_rows(doc: PopulationDoc, roi: tuple[float, float, float, float] | None = None,
                    limit: int | None = None) -> Iterator[tuple[str, dict]]:
    """Filas de person/plan/activity/leg. ROI filtra por actividades con coordenadas."""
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
                if child.tag == "activity":
                    ax = child.get("x")
                    ay = child.get("y")
                    x = float(ax) if ax is not None else None
                    y = float(ay) if ay is not None else None
                    rows.append(("activity", {
                        "plan_id": plan_id, "type": child.get("type") or "",
                        "link_id": child.get("link"), "facility_id": child.get("facility"),
                        "x": x, "y": y,
                        "start_time": child.get("start_time") or child.get("startTime") or "",
                        "end_time": child.get("end_time") or child.get("endTime") or "",
                        "attrs_json": _attrs_json({}),
                    }))
                    if roi is not None and x is not None and _bbox(roi, x, y):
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
