"""Catálogo de reglas F1: NET-001..008, FAC-001..005, CFG-001..003, GEN-001..002,
CRS-001..002, POP-001..007, PT-001..006.

Severidades/thresholds sobrescribibles vía matsimkit.rules.json. Las definiciones
del catálogo sin texto en el diseño v0.2 disponible están marcadas [SUPUESTO]
en el doc del mensaje y en docs/notas-f1.md; fuentes citadas cuando provienen
del código verificado (RoutingConfigGroup.java:51 networkModes; prepare.py de
eqasim-france para layout).
"""
from __future__ import annotations

from . import Finding, Rule, ValidationCtx

REGISTRY: list[Rule] = []


def rule(rid: str, severity: str, doc: str, params: dict | None = None):
    def deco(fn):
        REGISTRY.append(Rule(id=rid, severity=severity, doc=doc, run=fn,
                             params=params or {}))
        return fn
    return deco


def _count_duplicates(nodes) -> list[str]:
    seen: set[str] = set()
    dupes: list[str] = []
    for n in nodes:
        nid = n.get("id", "")
        if nid in seen and nid not in dupes:
            dupes.append(nid)
        seen.add(nid)
    return dupes


def _net_nodes(doc):
    elem = doc.root.find("nodes")
    return elem.find_all("node") if elem else []


def _net_links(doc):
    elem = doc.root.find("links")
    return elem.find_all("link") if elem else []


def _ts_stops(doc):
    elem = doc.root.find("transitStops")
    return elem.find_all("stopFacility") if elem else []


def _route_stops(route_node):
    rp = route_node.find("routeProfile")
    return rp.find_all("stop") if rp else []


# ---------------------------------------------------------------- GEN

@rule("GEN-001", "error", "Archivo de escenario con XML malformado (parseo imposible).")
def gen001(ctx: ValidationCtx, params: dict):
    for name, err in ctx.extra_errors:
        yield Finding("GEN-001", "error", f"{name}: {err}", "file", name)


@rule("GEN-002", "info", "Módulos/raíces XML desconocidos retenidos (RawExtension) — revisar antes de editar.")
def gen002(ctx: ValidationCtx, params: dict):
    sc = ctx.scenario
    if not sc:
        return
    for info in sc.meta.files.values():
        if info.format == "unknown":
            doc = sc.docs.get(info.name)
            tag = getattr(doc, "root_tag", "?") if doc else "?"
            yield Finding("GEN-002", "info",
                          f"{info.name}: formato no interpretado (root '{tag}') — passthrough",
                          "file", info.name)


# ---------------------------------------------------------------- NET

@rule("NET-001", "error", "Link referencia nodo inexistente (from/to fuera de <nodes>).")
def net001(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        l = ent.node
        for side in ("from", "to"):
            ref = l.get(side)
            if ref is None or ref not in doc.nodes:
                yield Finding("NET-001", "error",
                              f"link '{eid}' {side}='{ref}' no existe", "link", eid,
                              geometry_hint="mk_links")


@rule("NET-002", "error", "Nodo con id duplicado en <nodes>.")
def net002(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for nid in _count_duplicates(_net_nodes(doc)):
        yield Finding("NET-002", "error", f"nodo duplicado '{nid}'", "node", nid)


@rule("NET-003", "error", "Link con id duplicado en <links>.")
def net003(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for lid in _count_duplicates(_net_links(doc)):
        yield Finding("NET-003", "error", f"link duplicado '{lid}'", "link", lid)


@rule("NET-004", "warn", "Nodos fuera del SCC mayor (grafo desconectado); stdlib K3.",
      params={"max_reported": 10})
def net004(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None or not doc.links:
        return
    from ..graph import graph_from_network_doc

    g = graph_from_network_doc(doc)
    bad = g.disconnected_nodes()
    if not bad:
        return
    limit = int(ctx.param(_find("NET-004"), "max_reported", 10))
    sample = sorted(bad)[:limit]
    yield Finding("NET-004", ctx.severity_of(_find("NET-004")),
                  f"{len(bad)} nodos fuera del SCC mayor (ej: {', '.join(sample)})",
                  "network", None, geometry_hint="mk_nodes")


@rule("NET-005", "warn", "Link con length <= 0 (recta nodo→nodo no declarada).")
def net005(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        v = _float_or_none(ent.node.get("length"))
        if v is not None and v <= 0:
            yield Finding("NET-005", ctx.severity_of(_find("NET-005")),
                          f"link '{eid}' length={v}", "link", eid)


@rule("NET-006", "warn", "Link con freespeed <= 0 o faltante.")
def net006(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        v = _float_or_none(ent.node.get("freespeed"))
        if v is None or v <= 0:
            yield Finding("NET-006", ctx.severity_of(_find("NET-006")),
                          f"link '{eid}' freespeed={v}", "link", eid)


@rule("NET-007", "warn", "Link con capacity <= 0.")
def net007(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        v = _float_or_none(ent.node.get("capacity"))
        if v is not None and v <= 0:
            yield Finding("NET-007", ctx.severity_of(_find("NET-007")),
                          f"link '{eid}' capacity={v}", "link", eid)


@rule("NET-008", "info", "Link sin atributo modes (no enrutable por modo).")
def net008(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        if not ent.node.get("modes"):
            yield Finding("NET-008", ctx.severity_of(_find("NET-008")),
                          f"link '{eid}' sin modes", "link", eid)


# ---------------------------------------------------------------- FAC

@rule("FAC-001", "error", "Facility sin id.")
def fac001(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("facilities")
    if doc is None:
        return
    for f in doc.root.find_all("facility"):
        if not f.get("id"):
            yield Finding("FAC-001", "error", "facility sin id", "facility", None)


@rule("FAC-002", "error", "Facility link (refId) apunta a link inexistente.")
def fac002(ctx: ValidationCtx, params: dict):
    fac = ctx.doc("facilities")
    net = ctx.doc("network")
    if fac is None:
        return
    links = net.links if net else {}
    for ent in fac.facilities:
        ref_attr = ent.node.get("linkId")
        if ref_attr and ref_attr not in links:
            yield Finding("FAC-002", "error",
                          f"facility '{ent.id}' linkId='{ref_attr}' inexistente",
                          "facility", ent.id)
        for linkref in ent.node.find_all("link"):
            ref = linkref.get("refId")
            if ref not in links:
                yield Finding("FAC-002", "error",
                              f"facility '{ent.id}' link refId='{ref}' inexistente",
                              "facility", ent.id)


@rule("FAC-003", "warn", "Facility fuera del bounding box de la red.")
def fac003(ctx: ValidationCtx, params: dict):
    fac = ctx.doc("facilities")
    net = ctx.doc("network")
    if fac is None or net is None or not net.nodes:
        return
    xs = [float(n.get("x", "nan")) for n in (e.node for e in net.nodes.values())
          if _float_or_none(n.get("x")) is not None]
    ys = [float(n.get("y", "nan")) for n in (e.node for e in net.nodes.values())
          if _float_or_none(n.get("y")) is not None]
    if not xs or not ys:
        return
    for ent in fac.facilities:
        f = ent.node
        x, y = _float_or_none(f.get("x")), _float_or_none(f.get("y"))
        if x is None or y is None:
            continue
        if not (min(xs) <= x <= max(xs) and min(ys) <= y <= max(ys)):
            yield Finding("FAC-003", ctx.severity_of(_find("FAC-003")),
                          f"facility '{ent.id}' ({x},{y}) fuera del bbox de red",
                          "facility", ent.id, geometry_hint="mk_facilities")


@rule("FAC-004", "warn", "Facility sin activities.")
def fac004(ctx: ValidationCtx, params: dict):
    fac = ctx.doc("facilities")
    if fac is None:
        return
    for ent in fac.facilities:
        if ent.node.find("activity") is None:
            yield Finding("FAC-004", ctx.severity_of(_find("FAC-004")),
                          f"facility '{ent.id}' sin <activity>", "facility", ent.id)


@rule("FAC-005", "error", "Facility con id duplicado.")
def fac005(ctx: ValidationCtx, params: dict):
    fac = ctx.doc("facilities")
    if fac is None:
        return
    for fid in _count_duplicates(fac.root.find_all("facility")):
        yield Finding("FAC-005", "error", f"facility duplicado '{fid}'", "facility", fid)


# ---------------------------------------------------------------- CFG / CRS

@rule("CFG-001", "error", "config.xml ausente en el escenario (requerido por MATSim).")
def cfg001(ctx: ValidationCtx, params: dict):
    sc = ctx.scenario
    if not sc or not sc.meta.files:
        return
    if not any(i.format == "config" for i in sc.meta.files.values()):
        yield Finding("CFG-001", "error", "config.xml no está en el escenario", "file", "config")


@rule("CFG-002", "warn", "Módulos recomendados ausentes en config (global, network, qsim).")
def cfg002(ctx: ValidationCtx, params: dict):
    cfg = ctx.doc("config")
    if cfg is None:
        return
    for mod in ("global", "network", "qsim"):
        if mod not in cfg.modules:
            yield Finding("CFG-002", ctx.severity_of(_find("CFG-002")),
                          f"config sin módulo '{mod}'", "module", mod)


@rule("CFG-003", "warn", "config:global.coordinateSystem ausente/vacío.")
def cfg003(ctx: ValidationCtx, params: dict):
    cfg = ctx.doc("config")
    if cfg is None:
        return
    v = cfg.param("global", "coordinateSystem")
    if not v:
        yield Finding("CFG-003", ctx.severity_of(_find("CFG-003")),
                      "config global.coordinateSystem no definido", "module", "global")


@rule("CRS-001", "error", "CRS del escenario sin confirmación humana — export bloqueado.")
def crs001(ctx: ValidationCtx, params: dict):
    sc = ctx.scenario
    if not sc:
        return
    if not sc.meta.crs_confirmed:
        crs = sc.meta.crs or "<sin CRS>"
        yield Finding("CRS-001", "error",
                      f"CRS '{crs}' no confirmado: use --crs EPSG:XXXX; export bloqueado",
                      "scenario", None)


@rule("CRS-002", "warn", "Coordenadas implausibles para el CRS declarado (heurística WGS84).",
      params={"sample": 50})
def crs002(ctx: ValidationCtx, params: dict):
    sc = ctx.scenario
    if not sc or not sc.meta.crs:
        return
    from .. import crs as crs_mod

    backend = crs_mod.get_backend()
    if backend is None:
        yield Finding("CRS-002", "info",
                      "CRS declarado no verificable: sin backend pyproj", "scenario", None)
        return
    net = ctx.doc("network")
    if net is None:
        return
    dst = "EPSG:4326"
    n_checked = 0
    for eid, ent in net.nodes.items():
        x, y = _float_or_none(ent.node.get("x")), _float_or_none(ent.node.get("y"))
        if x is None or y is None:
            continue
        try:
            lon, lat = backend.transform(x, y, sc.meta.crs, dst)
        except Exception as exc:
            yield Finding("CRS-002", ctx.severity_of(_find("CRS-002")),
                          f"transformación falló: {exc}", "scenario", None)
            return
        if not crs_mod.plausible_wgs84(lon, lat):
            yield Finding("CRS-002", ctx.severity_of(_find("CRS-002")),
                          f"nodo '{eid}' cae en ({lon:.4f},{lat:.4f}) implausible para {sc.meta.crs}",
                          "node", eid)
            return
        n_checked += 1
        if n_checked >= int(ctx.param(_find("CRS-002"), "sample", 50)):
            break


# ---------------------------------------------------------------- POP

def _valid_modes(ctx: ValidationCtx) -> set[str]:
    """POP-005: unión de modos de la red + modos de config (RoutingConfigGroup.java:51;
    legacy 'planscalcroute' — [SUPUESTO] para 2026.0)."""
    modes: set[str] = set()
    net = ctx.doc("network")
    if net:
        for ent in net.links.values():
            m = ent.node.get("modes")
            if m:
                modes.update(x for x in m.split(",") if x)
    cfg = ctx.doc("config")
    if cfg:
        for module in ("routing", "planscalcroute"):
            m = cfg.param(module, "networkModes")
            if m:
                modes.update(x for x in m.split(",") if x)
    return modes


@rule("POP-001", "error", "Plan con secuencia actividad/leg inválida (alternancia rota o vacío).")
def pop001(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    for person in doc.persons:
        for plan in person.node.find_all("plan"):
            kinds = [c.tag for c in plan.elems() if c.tag in ("activity", "leg")]
            if not kinds:
                yield Finding("POP-001", "error",
                              f"plan vacío de '{person.id}'", "person", person.id)
                continue
            bad = any(kinds[i] == kinds[i + 1] for i in range(len(kinds) - 1))
            if bad or kinds[0] != "activity" or kinds[-1] != "activity":
                yield Finding("POP-001", "error",
                              f"plan de '{person.id}' con secuencia inválida", "person", person.id)


@rule("POP-002", "error", "Persona sin <plan>.")
def pop002(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    for person in doc.persons:
        if person.node.find("plan") is None:
            yield Finding("POP-002", "error", f"persona '{person.id}' sin plan",
                          "person", person.id)


@rule("POP-003", "warn", "Actividad sin link, sin facility y sin coordenadas.")
def pop003(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    for person in doc.persons:
        for plan in person.node.find_all("plan"):
            for act in plan.find_all("activity"):
                if not (act.get("link") or act.get("facility")
                        or (act.get("x") and act.get("y"))):
                    yield Finding("POP-003", ctx.severity_of(_find("POP-003")),
                                  f"actividad '{act.get('type')}' de '{person.id}' sin ubicación",
                                  "person", person.id)


@rule("POP-004", "error", "Leg sin mode.")
def pop004(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    for person in doc.persons:
        for plan in person.node.find_all("plan"):
            for leg in plan.find_all("leg"):
                if not leg.get("mode"):
                    yield Finding("POP-004", "error",
                                  f"leg de '{person.id}' sin mode", "person", person.id)


@rule("POP-005", "warn", "Leg mode fuera de la unión modos red + config.", params={})
def pop005(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    valid = _valid_modes(ctx)
    if not valid:
        return
    for person in doc.persons:
        for plan in person.node.find_all("plan"):
            for leg in plan.find_all("leg"):
                m = leg.get("mode")
                if m and m not in valid:
                    yield Finding("POP-005", ctx.severity_of(_find("POP-005")),
                                  f"leg mode '{m}' no está en red+config", "person", person.id)


@rule("POP-006", "warn", "Primera actividad sin endTime cuando el plan continúa. [SUPUESTO]")
def pop006(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    for person in doc.persons:
        for plan in person.node.find_all("plan"):
            acts = list(plan.find_all("activity"))
            if acts and len([c for c in plan.elems()]) > 1:
                first = acts[0]
                if not first.get("end_time") and not first.get("endTime"):
                    yield Finding("POP-006", ctx.severity_of(_find("POP-006")),
                                  f"'{person.id}' primera actividad sin endTime",
                                  "person", person.id)


@rule("POP-007", "info", "Resumen de población cargada (N personas, planes seleccionados).")
def pop007(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("population")
    if doc is None:
        return
    persons = len(doc.persons)
    selected = sum(1 for p in doc.persons
                   if any(x.get("selected") == "yes" for x in p.node.find_all("plan")))
    yield Finding("POP-007", "info",
                  f"población: {persons} personas, {selected} con plan seleccionado",
                  "population", None)


# ---------------------------------------------------------------- PT

@rule("PT-001", "error", "Ruta de tránsito referencia stopFacility inexistente.")
def pt001(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    for line, route in ts.routes():
        for stop in _route_stops(route.node):
            ref = stop.get("refId")
            if ref not in ts.stops:
                yield Finding("PT-001", "error",
                              f"ruta '{route.id}' de '{line.id}' refId='{ref}' sin stopFacility",
                              "transitRoute", route.id)


@rule("PT-002", "warn", "Par de stops consecutivos sin conectividad de red (one-to-many cutoff).",
      params={"cutoff": 3600.0, "max_reported": 10})
def pt002(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    net = ctx.doc("network")
    if ts is None or net is None or not net.links:
        return
    from ..graph import graph_from_network_doc

    # cache por hash de red (parámetro C10: CSR cacheada)
    key = "pt002_graph"
    g = ctx.cache.get(key)
    if g is None:
        g = graph_from_network_doc(net)
        ctx.cache[key] = g
    cutoff = float(ctx.param(_find("PT-002"), "cutoff", 3600.0))

    def link_node(link_id: str | None, side: str) -> str | None:
        ent = net.links.get(link_id or "")
        if ent is None:
            return None
        return ent.node.get(side)

    reported = 0
    max_reported = int(ctx.param(_find("PT-002"), "max_reported", 10))
    for line, route in ts.routes():
        prev: tuple[str, str] | None = None  # (stop_id, link_ref)
        for stop in _route_stops(route.node):
            ref = stop.get("refId")
            link_id = stop.get("linkRefId") or _stop_link(ts, ref)
            if prev is not None:
                src = link_node(prev[1], "from")
                dst = link_node(link_id, "to")
                if src and dst:
                    dists = g.dijkstra_one_to_many(src, [dst], cutoff)
                    if dst not in dists:
                        if reported < max_reported:
                            yield Finding("PT-002", ctx.severity_of(_find("PT-002")),
                                          f"ruta '{route.id}': {prev[0]} → {ref} sin conectividad "
                                          f"(cutoff {cutoff:.0f}s)", "transitRoute", route.id)
                        reported += 1
            if ref:
                prev = (ref, link_id)
    if reported > max_reported:
        yield Finding("PT-002", ctx.severity_of(_find("PT-002")),
                      f"... {reported - max_reported} pares desconectados más",
                      "transitRoute", None)


def _stop_link(ts, stop_id: str | None) -> str | None:
    if not stop_id:
        return None
    ent = ts.stops.get(stop_id)
    return ent.node.get("linkRefId") if ent else None


@rule("PT-003", "error", "Departure sin departureTime o vehicleRefId.")
def pt003(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    for line, route in ts.routes():
        for dep in ts.departures(route.node):
            if not dep.node.get("departureTime"):
                yield Finding("PT-003", "error",
                              f"departure '{dep.id}' sin departureTime", "departure", dep.id)
            if not dep.node.get("vehicleRefId"):
                yield Finding("PT-003", "error",
                              f"departure '{dep.id}' sin vehicleRefId", "departure", dep.id)


@rule("PT-004", "warn", "transitLine sin routes.")
def pt004(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    for line in ts.lines:
        if line.node.find("transitRoute") is None:
            yield Finding("PT-004", ctx.severity_of(_find("PT-004")),
                          f"línea '{line.id}' sin transitRoute", "transitLine", line.id)


@rule("PT-005", "error", "stopFacility sin id o sin coordenadas.")
def pt005(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    for s in _ts_stops(ts):
        if not s.get("id"):
            yield Finding("PT-005", "error", "stopFacility sin id", "stopFacility", None)
        elif _float_or_none(s.get("x")) is None or _float_or_none(s.get("y")) is None:
            yield Finding("PT-005", "error",
                          f"stopFacility '{s.get('id')}' sin coordenadas",
                          "stopFacility", s.get("id"))


@rule("PT-006", "warn", "Ruta de tránsito sin departures.")
def pt006(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    for line, route in ts.routes():
        if route.node.find("departures") is None:
            yield Finding("PT-006", ctx.severity_of(_find("PT-006")),
                          f"ruta '{route.id}' de '{line.id}' sin departures",
                          "transitRoute", route.id)


# ---------------------------------------------------------------- helpers

def _float_or_none(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _find(rid: str) -> Rule:
    for r in REGISTRY:
        if r.id == rid:
            return r
    raise KeyError(rid)
