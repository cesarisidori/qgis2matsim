"""Catálogo de reglas F1: NET-001..008, FAC-001..005, CFG-001..005, GEN-001..002,
CRS-001..002, POP-001..007, PT-001..006.

Severidades/thresholds sobrescribibles vía matsimkit.rules.json. Las definiciones
del catálogo sin texto en el diseño v0.2 disponible están marcadas [SUPUESTO]
en el doc del mensaje y en docs/notas-f1.md; fuentes citadas cuando provienen
del código verificado (RoutingConfigGroup.java:51 networkModes; prepare.py de
eqasim-france para layout). CFG-004/CFG-005 vienen de MATSim ≥2025:
ConfigAliases.java:28 (`controler` → `controller`) y
RoutingConfigGroup.checkConsistency (modo teleportado Y networkModes).
"""
from __future__ import annotations

import math

from ..model import ACT_TAGS, Entity
from ..io.xmlmini import ParseError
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


def _plan_acts(plan) -> list:
    return [c for c in plan.elems() if c.tag in ACT_TAGS]


# ---------------------------------------------------------------- GEN

@rule("GEN-001", "error", "Archivo de escenario con XML malformado (parseo imposible).")
def gen001(ctx: ValidationCtx, params: dict):
    for name, err in ctx.extra_errors:
        yield Finding("GEN-001", "error", f"{name}: {err}", "file", name)
    # Una población en streaming no se parseó al cargar (solo su cabecera): el
    # recorrido POP relee el archivo y, si está truncado, guarda el fallo bajo
    # GEN-001 en `_collect_pop_findings`. Sin esto el finding se construía y se
    # descartaba (`_pop_findings` solo publica claves POP), y un XML roto
    # validaba limpio. El diccionario está cacheado: las reglas POP lo reusan.
    if getattr(ctx.doc("population"), "streamed", False):
        yield from _pop_findings(ctx, "GEN-001")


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
        raw = ent.node.get("length")
        if raw is None:
            continue  # ausente: sin finding (length es #REQUIRED en el DTD)
        v = _float_or_none(raw)
        if v is None or v <= 0:  # no numérico/NaN/Inf o no positivo
            yield Finding("NET-005", ctx.severity_of(_find("NET-005")),
                          f"link '{eid}' length={v if v is not None else raw}", "link", eid)


@rule("NET-006", "warn", "Link con freespeed <= 0 o faltante.")
def net006(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        raw = ent.node.get("freespeed")
        v = _float_or_none(raw)
        if v is None or v <= 0:  # faltante, no numérico/NaN/Inf o no positivo
            yield Finding("NET-006", ctx.severity_of(_find("NET-006")),
                          f"link '{eid}' freespeed={v if v is not None else raw}", "link", eid)


@rule("NET-007", "warn", "Link con capacity <= 0.")
def net007(ctx: ValidationCtx, params: dict):
    doc = ctx.doc("network")
    if doc is None:
        return
    for eid, ent in doc.links.items():
        raw = ent.node.get("capacity")
        if raw is None:
            continue  # ausente: sin finding (sin default DTD aplicable)
        v = _float_or_none(raw)
        if v is None or v <= 0:  # no numérico/NaN/Inf o no positivo
            yield Finding("NET-007", ctx.severity_of(_find("NET-007")),
                          f"link '{eid}' capacity={v if v is not None else raw}", "link", eid)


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


@rule("FAC-002", "error", "Facility linkId apunta a link inexistente.")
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


@rule("FAC-003", "warn", "Facility fuera del bounding box de la red.")
def fac003(ctx: ValidationCtx, params: dict):
    fac = ctx.doc("facilities")
    net = ctx.doc("network")
    if fac is None or net is None or not net.nodes:
        return
    nodes = [e.node for e in net.nodes.values()]
    # _float_or_none descarta NaN/Inf: un nodo sin coordenada válida no envenena
    # el bbox (con NaN, min/max daban NaN y se reportaban TODAS las facilities).
    xs = [v for n in nodes if (v := _float_or_none(n.get("x"))) is not None]
    ys = [v for n in nodes if (v := _float_or_none(n.get("y"))) is not None]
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

#: Modos teleportados por defecto de `RoutingConfigGroup` (constructor, tag
#: 2026.0): bike, walk, non_network_walk, ride y pt. El primer modo
#: teleportado EXPLÍCITO los SUSTITUYE en bloque; `clearDefaultTeleportedMode
#: Params=true` los borra. Verificado en el código público (la clase no está en
#: este checkout).
DEFAULT_TELEPORTED_MODES = ("bike", "walk", "non_network_walk", "ride", "pt")

#: `networkModes` por defecto del grupo (`Collections.singletonList(
#: TransportMode.car)`): un config SIN el param sigue teniendo `car` en la red,
#: y `checkConsistency` lo compara igualmente.
DEFAULT_NETWORK_MODES = ("car",)

_TELEPORTED_PSET_TYPE = "teleportedModeParameters"
_NETWORK_MODE_MODULES = ("routing", "planscalcroute")

#: Params legacy de `RoutingConfigGroup.addParam` que REGISTRAN un modo
#: teleportado (nombre del param → modo). `beelineDistanceFactor` no está: solo
#: ajusta distancias y no crea modo. Los `<parameterset>` y estos params
#: comparten la misma semántica de limpieza de defaults (`addParameterSet`).
_LEGACY_TELEPORTED_PARAMS = {
    "walkSpeed": "walk",
    "bikeSpeed": "bike",
    "ptSpeed": "pt",
    "ptSpeedFactor": "pt",
    "undefinedModeSpeed": "undefined",
}

#: Prefijos de `addParam` que derivan el modo del sufijo del nombre.
_TELEPORTED_SPEED_PREFIX = "teleportedModeSpeed_"
_TELEPORTED_FREESPEED_FACTOR_PREFIX = "teleportedModeFreespeedFactor_"


def _csv(value) -> list[str]:
    """Tokens de un param lista de MATSim (coma, trim, sin vacíos)."""
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _teleported_modes(cfg) -> set[str]:
    """Claves de `getModeRoutingParams()`: los modos teleportados efectivos.

    `RoutingConfigGroup.checkConsistency` (735-747 en el tag 2026.0) compara
    esas claves contra `networkModes` y lanza «mode ... is defined both as
    teleportation (mode routing param) and for network routing». Las claves
    salen de tres fuentes, todas replicadas aquí:

    - `<parameterset type="teleportedModeParameters">` con su `<param
      name="mode">`;
    - los params legacy de `addParam` que registran un modo
      (`walkSpeed`, `bikeSpeed`, `ptSpeed`, `ptSpeedFactor`,
      `undefinedModeSpeed`, `teleportedModeSpeed_<modo>`,
      `teleportedModeFreespeedFactor_<modo>`);
    - los defaults del constructor (bike/walk/non_network_walk/ride/pt).

    Cualquier modo explícito limpia los defaults (`addParameterSet` con
    `acceptModeParamsWithoutClearing=false`); sin modos explícitos manda
    `clearDefaultTeleportedModeParams=true`, que los borra. MATSim aplica los
    params en orden de documento (un clear POSTERIOR a un pset también borra el
    pset); aquí «explícito gana» para no depender del orden: la regla puede
    sobre-reportar, nunca ocultar la violación.

    `teleportation.teleportedModes` NO se usa: MATSim core 2025/2026 no define
    ese módulo (verificado en el árbol público), lo ignora y no crea modos
    teleportados. Sumarlo produciría falsos positivos sobre configs válidos.
    """
    explicit: list[str] = []
    cleared = False
    for name in _NETWORK_MODE_MODULES:
        module = cfg.modules.get(name)
        if module is None:
            continue
        if (cfg.param(name, "clearDefaultTeleportedModeParams")
                or "").strip().lower() == "true":
            cleared = True
        for pset in module.find_all("parameterset"):
            if pset.get("type") != _TELEPORTED_PSET_TYPE:
                continue
            for param in pset.find_all("param"):
                if param.get("name") == "mode":
                    mode = (param.get("value") or "").strip()
                    if mode:
                        explicit.append(mode)
        for param in module.find_all("param"):
            pname = (param.get("name") or "").strip()
            if (param.get("value") or "").strip().lower() == "null":
                continue  # addParam: value "null" conserva los defaults
            legacy = _LEGACY_TELEPORTED_PARAMS.get(pname)
            if legacy:
                explicit.append(legacy)
            elif pname.startswith(_TELEPORTED_SPEED_PREFIX):
                mode = pname[len(_TELEPORTED_SPEED_PREFIX):].strip()
                if mode:
                    explicit.append(mode)
            elif pname.startswith(_TELEPORTED_FREESPEED_FACTOR_PREFIX):
                mode = pname[len(_TELEPORTED_FREESPEED_FACTOR_PREFIX):].strip()
                if mode:
                    explicit.append(mode)
    if explicit:
        return set(explicit)
    return set() if cleared else set(DEFAULT_TELEPORTED_MODES)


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


@rule("CFG-004", "warn", "Módulo 'controler' deprecado (MATSim ≥2025 usa 'controller').")
def cfg004(ctx: ValidationCtx, params: dict):
    """Alias de configuración deprecado.

    `ConfigAliases.java:28` resuelve `controler` → `controller` (y MATSim emite
    un warning de deprecación); `ControllerConfigGroup.GROUP_NAME` es
    `"controller"` en los tags 2025.0/2026.0. El plugin renombra el módulo en la
    COPIA temporal que ejecuta (`run_logic.compat_fix_config`); la regla avisa
    antes de ejecutar y nunca modifica el config del usuario.
    """
    cfg = ctx.doc("config")
    if cfg is None:
        return
    if "controler" in cfg.modules:
        yield Finding("CFG-004", ctx.severity_of(_find("CFG-004")),
                      "módulo 'controler' deprecado (MATSim ≥2025 usa "
                      "'controller')", "module", "controler")


@rule("CFG-005", "warn",
      "Modo a la vez teleportado y en networkModes (checkConsistency lo rechaza).")
def cfg005(ctx: ValidationCtx, params: dict):
    """Doble definición de modo: teleportation + red.

    `RoutingConfigGroup.checkConsistency` (735-747 en el tag 2026.0) lanza
    «mode "X" is defined both as teleportation (mode routing param) and for
    network routing» para cada modo teleportado que también esté en
    `networkModes`. Fuentes de modos teleportados: defaults del grupo
    (bike/walk/non_network_walk/ride/pt), `<parameterset
    type="teleportedModeParameters">` y los params legacy de `addParam`
    (`walkSpeed`, `bikeSpeed`, `ptSpeed`, `ptSpeedFactor`,
    `undefinedModeSpeed`, `teleportedModeSpeed_<modo>`,
    `teleportedModeFreespeedFactor_<modo>`); `_teleported_modes` las replica.

    `networkModes` ausente NO es conjunto vacío: el grupo arranca con
    `{"car"}` (`Collections.singletonList(TransportMode.car)`), así que un
    `car` teleportado sin param explícito también viola `checkConsistency`.
    `planscalcroute` es alias de `routing` (ConfigAliases.java:30), así que un
    modo duplicado se reporta una sola vez.
    """
    cfg = ctx.doc("config")
    if cfg is None:
        return
    teleported = _teleported_modes(cfg)
    reported: set[str] = set()
    for module_name in _NETWORK_MODE_MODULES:
        if module_name not in cfg.modules:
            continue
        raw = cfg.param(module_name, "networkModes")
        modes = _csv(raw) if raw is not None else list(DEFAULT_NETWORK_MODES)
        for mode in modes:
            if mode in reported or mode not in teleported:
                continue
            reported.add(mode)
            default = "" if raw is not None else " (default de MATSim)"
            yield Finding("CFG-005", ctx.severity_of(_find("CFG-005")),
                          f"modo '{mode}' definido en teleportation (defaults o "
                          f"teleportedModeParameters) y en "
                          f"{module_name}.networkModes{default}",
                          "module", module_name)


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
    yield from _pop_findings(ctx, "POP-001")


@rule("POP-002", "error", "Persona sin <plan>.")
def pop002(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-002")


@rule("POP-003", "warn", "Actividad sin link, sin facility y sin coordenadas.")
def pop003(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-003")


@rule("POP-004", "error", "Leg sin mode.")
def pop004(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-004")


@rule("POP-005", "warn", "Leg mode fuera de la unión modos red + config.", params={})
def pop005(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-005")


@rule("POP-006", "warn", "Primera actividad sin endTime cuando el plan continúa. [SUPUESTO]")
def pop006(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-006")


@rule("POP-007", "info", "Resumen de población cargada (N personas, planes seleccionados).")
def pop007(ctx: ValidationCtx, params: dict):
    yield from _pop_findings(ctx, "POP-007")


def _population_person_nodes(ctx: ValidationCtx):
    """Personas de la población como `Entity`, desde el árbol o desde el stream.

    Todas las reglas POP son por persona, así que una población cargada en
    streaming (`PopulationDoc.streamed`, sin árbol) se recorre igual que una
    materializada: `iter_subtrees` relee el XML persona a persona. Un solo
    recorrido alimenta las 7 reglas (ver `_collect_pop_findings`).
    """
    doc = ctx.doc("population")
    if doc is None:
        return
    if getattr(doc, "streamed", False):
        from ..io.xmlmini import iter_subtrees

        stream = iter_subtrees(doc.info.path, "person")
        try:
            for node in stream:
                yield Entity(node, node.get("id", ""))
        finally:
            stream.close()
        return
    yield from doc.persons


def _collect_pop_findings(ctx: ValidationCtx) -> dict[str, list[Finding]]:
    """Evalúa POP-001..007 en UN recorrido de la población.

    Devuelve ``{rule_id: findings}``; cada regla publica su sublista vía
    `_pop_findings`. No hay comprobaciones que necesiten el documento completo
    (todas son por persona), de modo que el resultado es idéntico con árbol y
    con streaming: ninguna se omite en modo streaming.

    Si el recorrido en streaming falla (XML truncado, E/S), el diccionario se
    reduce a una única clave ``GEN-001``: `gen001` la publica (es el único
    consumidor de esa clave) y el exit code sube a error.
    """
    out: dict[str, list[Finding]] = {}
    doc = ctx.doc("population")
    if doc is None:
        return out

    def add(rid: str, message: str, entity_id, entity_type: str = "person") -> None:
        out.setdefault(rid, []).append(Finding(
            rid, ctx.severity_of(_find(rid)), message, entity_type, entity_id))

    valid = _valid_modes(ctx)
    total = selected_count = 0
    try:
        for person in _population_person_nodes(ctx):
            total += 1
            plans = list(person.node.find_all("plan"))
            if any(p.get("selected") == "yes" for p in plans):
                selected_count += 1
            if not plans:
                add("POP-002", f"persona '{person.id}' sin plan", person.id)
                continue
            for plan in plans:
                kinds: list[str] = []
                for c in plan.elems():
                    if c.tag in ACT_TAGS:
                        kinds.append("activity")
                    elif c.tag == "leg":
                        kinds.append("leg")
                if not kinds:
                    add("POP-001", f"plan vacío de '{person.id}'", person.id)
                else:
                    bad = any(kinds[i] == kinds[i + 1] for i in range(len(kinds) - 1))
                    if bad or kinds[0] != "activity" or kinds[-1] != "activity":
                        add("POP-001", f"plan de '{person.id}' con secuencia inválida",
                            person.id)
                acts = _plan_acts(plan)
                for act in acts:
                    if act.get("link") or act.get("facility"):
                        continue
                    # coordenadas no finitas (NaN/Inf) o no numéricas = sin ubicación
                    if (_float_or_none(act.get("x")) is not None
                            and _float_or_none(act.get("y")) is not None):
                        continue
                    add("POP-003",
                        f"actividad '{act.get('type')}' de '{person.id}' sin ubicación",
                        person.id)
                for leg in plan.find_all("leg"):
                    m = leg.get("mode")
                    if not m:
                        add("POP-004", f"leg de '{person.id}' sin mode", person.id)
                    elif valid and m not in valid:
                        add("POP-005", f"leg mode '{m}' no está en red+config",
                            person.id)
                if acts and len(list(plan.elems())) > 1:
                    first = acts[0]
                    if not first.get("end_time") and not first.get("endTime"):
                        add("POP-006", f"'{person.id}' primera actividad sin endTime",
                            person.id)
    except (ParseError, OSError) as exc:
        # La población ya parseó en `load`: un fallo al releerla en streaming se
        # reporta UNA vez como GEN-001, no como 7 warnings de regla.
        out.clear()
        out.setdefault("GEN-001", []).append(Finding(
            "GEN-001", ctx.severity_of(_find("GEN-001")),
            f"{doc.info.name}: {exc}", "file", doc.info.name))
        return out
    add("POP-007", f"población: {total} personas, {selected_count} con plan seleccionado",
        None, entity_type="population")
    return out


def _pop_findings(ctx: ValidationCtx, rid: str):
    """Findings de una regla POP, calculados por `_collect_pop_findings` (cacheado)."""
    cache = ctx.cache
    key = "pop_findings"
    if key not in cache:
        cache[key] = _collect_pop_findings(ctx)
    return cache[key].get(rid, ())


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
    """Conectividad entre paradas consecutivas.

    Pares sobre el MISMO link no se comprueban: MATSim sirve ambas paradas
    estando el vehículo sobre ese link (`TransitQLink.addTransitToStopQueue`
    consume la cola mientras `stop.getLinkId().equals(linkId)`), así que exigir
    `to(L) → from(L)` daría un falso positivo en links de sentido único.

    Diagnósticos informativos (nunca error, no alteran exit codes):
    - stop sin `linkRefId` resoluble (ni en el stop ni en su `stopFacility`);
    - `linkRefId` que no existe en la red: el par no es verificable y antes se
      omitía en silencio. Se emite uno por ruta + resumen con el resto.
    """
    ts = ctx.doc("transitSchedule")
    net = ctx.doc("network")
    if ts is None or net is None or not net.links:
        return
    from ..graph import graph_from_network_doc

    # grafo cacheado por corrida de validación (C10: una construcción por red)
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
        prev: tuple[str, str | None] | None = None  # (stop_id, link_ref)
        unresolved: list[str] = []
        missing: list[tuple[str, str]] = []  # (stop_ref, link_ref inexistente)
        for stop in _route_stops(route.node):
            ref = stop.get("refId")
            link_id = stop.get("linkRefId") or _stop_link(ts, ref)
            if ref and link_id is None:
                # sin linkRefId resoluble el par no es verificable: se diagnostica
                # (una vez por ruta) en vez de omitirlo en silencio
                unresolved.append(ref)
            elif link_id and link_id not in net.links:
                missing.append((ref or "?", link_id))
            if prev is not None:
                if prev[1] and link_id and prev[1] == link_id:
                    # ambas paradas sobre el mismo link: MATSim las sirve sin
                    # recorrer arista alguna; no hay conectividad que exigir
                    pass
                else:
                    # el vehículo sale del link previo y entra en el actual:
                    # to(prev) → from(actual). from(prev) → to(actual) incluiría
                    # ambos links en el camino y admitiría bypass (falso negativo).
                    src = link_node(prev[1], "to")
                    dst = link_node(link_id, "from")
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
        if unresolved:
            yield Finding("PT-002", "info",
                          f"ruta '{route.id}': stop '{unresolved[0]}' sin linkRefId "
                          f"resoluble (conectividad no verificable)",
                          "transitRoute", route.id)
            if len(unresolved) > 1:
                extra = len(unresolved) - 1
                yield Finding("PT-002", "info",
                              f"ruta '{route.id}': {extra} "
                              f"{'stop' if extra == 1 else 'stops'} más "
                              f"sin linkRefId resoluble", "transitRoute", route.id)
        if missing:
            first_ref, first_link = missing[0]
            yield Finding("PT-002", "info",
                          f"ruta '{route.id}': stop '{first_ref}' linkRefId='{first_link}' "
                          f"no existe en la red (conectividad no verificable)",
                          "transitRoute", route.id)
            if len(missing) > 1:
                extra = len(missing) - 1
                yield Finding("PT-002", "info",
                              f"ruta '{route.id}': {extra} "
                              f"{'stop' if extra == 1 else 'stops'} más "
                              f"con linkRefId inexistente", "transitRoute", route.id)
    if reported > max_reported:
        yield Finding("PT-002", ctx.severity_of(_find("PT-002")),
                      f"... {reported - max_reported} pares desconectados más",
                      "transitRoute", None)


def _stop_link(ts, stop_id: str | None) -> str | None:
    if not stop_id:
        return None
    ent = ts.stops.get(stop_id)
    return ent.node.get("linkRefId") if ent else None


def _vehicle_ids(ctx: ValidationCtx) -> set[str] | None:
    """Ids de <vehicle> de los archivos de vehículos cargados.

    transitSchedule_v2.dtd declara vehicleRefId #IMPLIED y Departure.getVehicleId()
    puede ser null, así que la ausencia del atributo no es un finding. Solo hay
    finding si el id referenciado no existe; sin archivo de vehículos no se puede
    determinar y no se reporta nada (None).
    """
    sc = ctx.scenario
    if not sc:
        return None
    ids: set[str] = set()
    found = False
    for name, info in sc.meta.files.items():
        if info.format != "vehicles":
            continue
        doc = sc.docs.get(name)
        if doc is None:
            continue
        found = True
        for v in doc.root.find_all("vehicle"):
            vid = v.get("id")
            if vid:
                ids.add(vid)
    return ids if found else None


@rule("PT-003", "error", "Departure sin departureTime, o vehicleRefId inexistente.")
def pt003(ctx: ValidationCtx, params: dict):
    ts = ctx.doc("transitSchedule")
    if ts is None:
        return
    vehicles = _vehicle_ids(ctx)
    for line, route in ts.routes():
        for dep in ts.departures(route.node):
            problems: list[str] = []
            if not dep.node.get("departureTime"):
                problems.append("sin departureTime")
            vref = dep.node.get("vehicleRefId")
            if vref and vehicles is not None and vref not in vehicles:
                problems.append(f"vehicleRefId='{vref}' inexistente")
            if problems:  # un solo finding por departure
                yield Finding("PT-003", ctx.severity_of(_find("PT-003")),
                              f"departure '{dep.id}' " + " y ".join(problems),
                              "departure", dep.id)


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
    """float finito o None.

    NaN e Inf quedan fuera de dominio y cuentan como "sin dato": las reglas
    hacen skip en vez de comparar (con NaN toda comparación es False y el
    finding se pierde; en min/max envenena el resultado).
    """
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _find(rid: str) -> Rule:
    for r in REGISTRY:
        if r.id == rid:
            return r
    raise KeyError(rid)
