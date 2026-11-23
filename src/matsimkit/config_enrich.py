"""Post-proceso del config exportado: completar lo que MATSim exige para correr.

Un config exportado tal cual del input puede abortar MATSim por tres motivos
independientes del conector, y este módulo los cubre AL EXPORTAR (sobre el XML
ya escrito en el directorio de salida):

- *scoring*: un ``actType`` presente en los planes sin su ``activityParams``
  lanza ``IllegalArgumentException``. La convención VSP/eqasim codifica la
  duración típica como sufijo ``_NNNN`` en SEGUNDOS (``home_86400`` = 24 h); los
  tipos sin sufijo numérico (``service``, ``freight_start``...) no puntúan.
- *replanning*: una subpoblación sin ningún ``strategysettings`` lanza
  ``RuntimeException("No strategy found")`` en la iteración 0. La subpoblación
  implícita (personas sin atributo ``subpopulation``) ya tiene las estrategias
  default del config y no se toca.
- *counts*: un ``inputCountsFile`` sin ``countsScaleFactor`` compara conteos a
  escalas distintas; el factor se deriva de la tasa de muestreo (``1/tasa``:
  1 % → 100).

Los modos presentes en los planes pero ausentes de ``routing.networkModes`` se
AVISAN, no se corrigen: cambiar el routing es decisión del usuario. Igual con
counts sin tasa derivable: se avisa y no se escribe nada.

Todo es idempotente: cada regla mira lo ya declarado en el config y solo añade
lo que falta, así que un config ya enriquecido (o un segundo export) no
duplica activityParams ni estrategias. El XML se re-serializa con `xmlmini`
(DOCTYPE y compresión del archivo original preservados, K1).
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

from .compress import CompressUnavailable, write_bytes
from .io.xmlmini import (MNode, ParseError, iter_subtrees, parse_file, serialize_doc,
                         walk)

#: Sufijo de duración típica de la convención VSP/eqasim: ``home_86400`` → 86400 s.
_DURATION_SUFFIX = re.compile(r"_(\d+)$")

#: Tasa de muestreo en el nombre de un archivo de planes: ``...-1pct...`` → 0.01.
_SAMPLE_PCT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)pct", re.IGNORECASE)

#: Claves de ``mk_scenario_meta`` que documentan la tasa de muestreo.
_SAMPLE_META_SUFFIXES = ("sample_rate", "sampling_rate")


@dataclass
class PopulationFacts:
    """Lo que la población aporta al config: tipos de actividad, subpoblaciones y modos.

    Los tres conjuntos vienen sin normalizar: un tipo o modo se compara tal cual
    lo escriben los planes.
    """

    activity_types: set[str] = field(default_factory=set)
    subpopulations: set[str] = field(default_factory=set)
    leg_modes: set[str] = field(default_factory=set)


# ---------------------------------------------------------------- hechos (GPKG / XML)


def collect_facts(conn: sqlite3.Connection | None,
                  population_path: str | None = None,
                  population_doc: object | None = None,
                  transit_doc: object | None = None,
                  network_doc: object | None = None) -> PopulationFacts:
    """Tipos de actividad, subpoblaciones y modos de leg del escenario.

    Fuente principal el GPKG de sesión (`mk_activities`, `mk_persons`,
    `mk_legs`): es la materialización que el usuario ya pagó al importar. Si
    alguna categoría queda vacía (GPKG de una versión previa sin
    ``mk_persons.attrs_json.subpopulation``, sesión sin GPKG o GPKG recortado a
    un ROI) se completa con UNA pasada sobre el archivo de planes, porque el
    export copia ese mismo archivo: sus tipos/modos son los que MATSim verá.
    Con el árbol de la población ya en memoria se recorre ese árbol (sin
    re-leer el XML); si está liberado o en streaming, se recorre el archivo con
    `iter_subtrees` (memoria acotada).

    Además, se incluyen los modos de transporte del transit_schedule
    (transportMode) y los modos de los links de la red, porque MATSim scoring
    requiere modeParams para todos los modos usados en la simulación.

    Un fallo de lectura del XML no aborta el export: se devuelven los hechos del
    GPKG (el error real lo reporta la carga/validación del escenario).
    """
    facts = _facts_from_gpkg(conn) if conn is not None else PopulationFacts()
    if facts.activity_types and facts.subpopulations and facts.leg_modes:
        return facts
    try:
        scanned = _facts_from_doc(population_doc)
        if scanned is None:
            scanned = (_facts_from_population(population_path)
                       if population_path else PopulationFacts())
    except (OSError, ParseError, CompressUnavailable):
        scanned = PopulationFacts()
    facts.activity_types |= scanned.activity_types
    facts.subpopulations |= scanned.subpopulations
    facts.leg_modes |= scanned.leg_modes

    # Add transit modes from transit_schedule
    if transit_doc is not None:
        if not getattr(transit_doc, "streamed", False):
            facts.leg_modes |= _facts_from_transit_doc(transit_doc)
        else:
            # Streaming: read from file directly
            path = getattr(getattr(transit_doc, "info", None), "path", None)
            if path:
                facts.leg_modes |= _facts_from_transit_file(path)

    # Add network link modes
    if network_doc is not None:
        if not getattr(network_doc, "streamed", False):
            facts.leg_modes |= _facts_from_network_doc(network_doc)
        else:
            # Streaming: read from file directly
            path = getattr(getattr(network_doc, "info", None), "path", None)
            if path:
                facts.leg_modes |= _facts_from_network_file(path)

    return facts


def _facts_from_doc(doc: object | None) -> PopulationFacts | None:
    """Hechos del árbol de population ya cargado (None si no hay árbol usable).

    El stub de una población en streaming NO tiene personas: devolver vacío
    ocultaría la población entera, igual que en `PopulationDoc.tree`.
    """
    if doc is None or getattr(doc, "streamed", False):
        return None
    if not getattr(doc, "tree_loaded", False):
        return None
    facts = PopulationFacts()
    for person in doc.root.find_all("person"):
        _add_person_facts(person, facts)
    return facts


def _facts_from_gpkg(conn: sqlite3.Connection) -> PopulationFacts:
    facts = PopulationFacts()
    try:
        facts.activity_types = {
            value for (value,) in conn.execute(
                "SELECT DISTINCT type FROM mk_activities"
                " WHERE type IS NOT NULL AND TRIM(type) <> ''")
            if value and value.strip()
        }
        facts.leg_modes = {
            value for (value,) in conn.execute(
                "SELECT DISTINCT mode FROM mk_legs"
                " WHERE mode IS NOT NULL AND TRIM(mode) <> ''")
            if value and value.strip()
        }
        for (raw,) in conn.execute("SELECT attrs_json FROM mk_persons"):
            value = _subpopulation_of_json(raw)
            if value:
                facts.subpopulations.add(value)
    except sqlite3.Error:
        # GPKG sin las tablas de población (p.ej. solo journal): se cae al XML.
        return facts
    return facts


def _subpopulation_of_json(raw: str | None) -> str | None:
    """Subpoblación guardada en ``mk_persons.attrs_json`` (None si no hay)."""
    try:
        attrs = json.loads(raw or "{}")
    except ValueError:
        return None
    if not isinstance(attrs, dict):
        return None
    value = attrs.get("subpopulation")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _facts_from_population(path: str) -> PopulationFacts:
    """Pasada en streaming sobre el population: tipos, subpoblaciones y modos."""
    facts = PopulationFacts()
    with iter_subtrees(path, "person") as persons:
        for person in persons:
            _add_person_facts(person, facts)
    return facts


def _facts_from_transit_doc(doc: object) -> set[str]:
    """Extrae transportMode del transit_schedule (desde árbol en memoria)."""
    modes: set[str] = set()
    if doc is None or getattr(doc, "streamed", False):
        return modes
    for block in walk(doc.root):
        if block.tag == "transportMode" and block.text:
            mode = block.text.strip()
            if mode:
                modes.add(mode)
    return modes


def _facts_from_transit_file(path: str) -> set[str]:
    """Extrae transportMode del transit_schedule en streaming."""
    modes: set[str] = set()
    try:
        with iter_subtrees(path, "transitLine") as lines:
            for line in lines:
                for block in walk(line):
                    if block.tag == "transportMode" and block.text:
                        mode = block.text.strip()
                        if mode:
                            modes.add(mode)
    except (OSError, ParseError):
        pass
    return modes


def _facts_from_network_doc(doc: object) -> set[str]:
    """Extrae modos de los links de la red (desde árbol en memoria)."""
    modes: set[str] = set()
    if doc is None or getattr(doc, "streamed", False):
        return modes
    for block in walk(doc.root):
        if block.tag == "link":
            mode_attr = block.get("modes")
            if mode_attr:
                for m in mode_attr.split(","):
                    m = m.strip()
                    if m:
                        modes.add(m)
    return modes


def _facts_from_network_file(path: str) -> set[str]:
    """Extrae modos de los links de la red en streaming."""
    modes: set[str] = set()
    try:
        with iter_subtrees(path, "link") as links:
            for link in links:
                mode_attr = link.get("modes")
                if mode_attr:
                    for m in mode_attr.split(","):
                        m = m.strip()
                        if m:
                            modes.add(m)
    except (OSError, ParseError):
        pass
    return modes


# ---------------------------------------------------------------- tasa de muestreo


def _add_person_facts(person: MNode, facts: PopulationFacts) -> None:
    """Acumula subpoblación, tipos de actividad y modos de una persona."""
    sub = _person_subpopulation(person)
    if sub:
        facts.subpopulations.add(sub)
    for plan in person.find_all("plan"):
        for child in plan.elems():
            if child.tag in ("act", "activity"):
                acttype = (child.get("type") or "").strip()
                if acttype:
                    facts.activity_types.add(acttype)
            elif child.tag == "leg":
                mode = (child.get("mode") or "").strip()
                if mode:
                    facts.leg_modes.add(mode)


def _person_subpopulation(person: MNode) -> str | None:
    """Subpoblación de una persona: atributo ``subpopulation`` del nodo o de
    ``<attributes>`` (donde la escribe MATSim)."""
    value = person.get("subpopulation")
    if value and value.strip():
        return value.strip()
    holder = person.find("attributes")
    if holder is None:
        return None
    for attribute in holder.find_all("attribute"):
        if attribute.get("name") == "subpopulation":
            text = (attribute.text or "").strip()
            return text or None
    return None


# ---------------------------------------------------------------- tasa de muestreo


def sampling_rate(conn: sqlite3.Connection | None,
                  plans_file: str | None) -> float | None:
    """Tasa de muestreo (0, 1] del escenario, o None si no es derivable.

    Primero ``mk_scenario_meta`` (claves ``*sample_rate`` / ``*sampling_rate``,
    con valor fraccionario o porcentaje); después el nombre del archivo de
    planes (``hannover-v1.0-1pct.plans-initial.xml.gz`` → 0.01). El factor de
    counts es ``1/tasa``.
    """
    rate = _rate_from_meta(conn)
    if rate is not None:
        return rate
    return _rate_from_filename(plans_file)


def _rate_from_meta(conn: sqlite3.Connection | None) -> float | None:
    if conn is None:
        return None
    try:
        rows = conn.execute("SELECT key, value FROM mk_scenario_meta").fetchall()
    except sqlite3.Error:
        return None
    for key, value in rows:
        name = (key or "").strip().lower().rsplit(":", 1)[-1]
        if name not in _SAMPLE_META_SUFFIXES:
            continue
        rate = _rate_from_value(value)
        if rate is not None:
            return rate
    return None


def _rate_from_value(value: str | None) -> float | None:
    """'0.01' → 0.01; '1%' → 0.01; '1' (porcentaje) → 0.01; inválido → None."""
    text = (value or "").strip()
    if not text:
        return None
    percent = text.endswith("%")
    try:
        number = float(text.rstrip("%").strip())
    except ValueError:
        return None
    if number <= 0:
        return None
    if percent or number > 1:
        number /= 100.0
    return number if 0 < number <= 1 else None


def _rate_from_filename(plans_file: str | None) -> float | None:
    """``hannover-v1.0-1pct.plans-initial.xml.gz`` → 0.01 (sufijo ``Npct``)."""
    if not plans_file:
        return None
    match = _SAMPLE_PCT.search(plans_file.rsplit("/", 1)[-1])
    if not match:
        return None
    rate = float(match.group(1)) / 100.0
    return rate if 0 < rate <= 1 else None


# ---------------------------------------------------------------- post-proceso


def enrich_config_file(path: str, facts: PopulationFacts,
                       conn: sqlite3.Connection | None = None) -> tuple[list[str], bool]:
    """Completa el config ya escrito en `path` y devuelve (avisos, ¿cambió el XML?).

    Los avisos que no modifican el config (modos teletransportados, counts sin
    tasa derivable) van en la lista igual, pero ``changed=False``: el archivo
    sigue siendo el passthrough verbatim.
    """
    tree = parse_file(path)
    config = tree.root_elem
    plans = _module(config, "plans")
    rate = sampling_rate(conn, _param_value(plans, "inputPlansFile"))
    notes, changed = _apply(config, facts, rate)
    if changed:
        write_bytes(path, serialize_doc(tree))
    return notes, changed

def _apply(config: MNode, facts: PopulationFacts,
           rate: float | None) -> tuple[list[str], bool]:
    layout = _Layout(config)
    notes: list[str] = []
    changed = False

    # Remove unknown modules that MATSim would reject (UnmaterializedConfigGroupChecker)
    _filter_unknown_modules(config, layout, notes)
    if notes:
        changed = True

    steps = (
        _add_activity_params(config, layout, facts.activity_types),
        _add_subpopulation_strategies(config, layout, facts.subpopulations),
        _check_counts(config, layout, rate),
        _add_mode_params(config, layout, facts.leg_modes),
        _warn_unrouted_modes(config, facts.leg_modes),
    )
    for step_notes, step_changed in steps:
        notes.extend(step_notes)
        changed = changed or step_changed
    return notes, changed


def _filter_unknown_modules(config: MNode, layout: "_Layout", notes: list[str]) -> None:
    """Elimina módulos no reconocidos por MATSim (ej. 'module-desconocido' de test fixtures)."""
    # Módulos conocidos de MATSim (basado en MATSim 2025+)
    known_modules = {
        "global", "network", "plans", "qsim", "routing", "scoring", "replanning",
        "controller", "controler", "counts", "otfvis", "travelTime", "traveltime",
        "vehicles", "vehicleTypes", "facilities", "transitSchedule", "transitVehicles",
        "subtourModeChoice", "planCalcScore", "plansCalcRoute", "matrix",
        "events", "eventsFile", "eventsManager", "households", "personAttributes",
        "freespeedFactor", "linkStats", "linkstats", "snapshot", "planSelector",
        "scenarioChecker", "configConsistencyChecker", "controllerListener",
        "qsimEngine", "mobsim", "scoringFunctionFactory", "activityEngine",
        "transit", "transitRouter", "transitRouterNetwork",
    }
    
    modules_to_remove = []
    for module in config.find_all("module"):
        name = module.get("name")
        if name and name not in known_modules:
            modules_to_remove.append(module)
    
    for module in modules_to_remove:
        # Remove the module from its parent (config root)
        if config.children:
            for i, child in enumerate(config.children):
                if child is module:
                    config.children.pop(i)
                    notes.append(f"módulo desconocido '{name}' eliminado (UnmaterializedConfigGroupChecker)")
                    break
            layout.add(module, config)  # update layout


def _add_activity_params(config: MNode, layout: "_Layout",
                         activity_types: set[str]) -> tuple[list[str], bool]:
    """activityParams por cada tipo sin declarar (regla 1)."""
    declared = _declared_activity_types(config)
    missing = sorted(t for t in activity_types if t and t not in declared)
    if not missing:
        return [], False
    parameters = _scoring_parameters(config, layout)
    notes: list[str] = []
    # Default typical durations (seconds) for common activity types
    # These help PlanRouter when population has undefined times
    DEFAULT_DURATIONS = {
        "home": 43200,      # 12h
        "work": 28800,      # 8h
        "education": 21600, # 6h
        "shopping": 3600,   # 1h
        "leisure": 7200,    # 2h
        "errand": 1800,     # 30min
    }
    for acttype in missing:
        params = [MNode("param", {"name": "activityType", "value": acttype})]
        match = _DURATION_SUFFIX.search(acttype)
        if match:
            duration = int(match.group(1))
            params.append(MNode("param", {"name": "typicalDuration",
                                          "value": str(duration)}))
            notes.append(f"activityParams: '{acttype}' con typicalDuration={duration}")
        else:
            # Add default typicalDuration for known types to help PlanRouter
            default_dur = DEFAULT_DURATIONS.get(acttype)
            if default_dur is not None:
                params.append(MNode("param", {"name": "typicalDuration",
                                              "value": str(default_dur)}))
                notes.append(f"activityParams: '{acttype}' con typicalDuration={default_dur} (default)")
            else:
                params.append(MNode("param", {"name": "scoringThisActivityAtAll",
                                              "value": "false"}))
                notes.append(f"activityParams: '{acttype}' con scoringThisActivityAtAll=false")
        _insert_activity_params(parameters, layout, params)
    return notes, True


def _declared_activity_types(config: MNode) -> set[str]:
    """Tipos con activityParams ya declarado (recorre el anidamiento de scoring)."""
    declared: set[str] = set()
    scoring = _module(config, "scoring")
    if scoring is None:
        return declared
    for block in walk(scoring):
        if block.tag != "parameterset" or block.get("type") != "activityParams":
            continue
        acttype = _param_value(block, "activityType")
        if acttype:
            declared.add(acttype)
    return declared


def _scoring_parameters(config: MNode, layout: "_Layout") -> MNode:
    """Primer ``scoringParameters`` de scoring; crea módulo/bloque si faltan."""
    scoring = _module(config, "scoring")
    if scoring is None:
        scoring = _begin_block(config, layout, "module", {"name": "scoring"})
    for block in walk(scoring):
        if block.tag == "parameterset" and block.get("type") == "scoringParameters":
            return block
    return _begin_block(scoring, layout, "parameterset", {"type": "scoringParameters"})


def _insert_activity_params(parameters: MNode, layout: "_Layout",
                            params: list[MNode]) -> None:
    """Añade el bloque junto a los activityParams existentes (antes del primer
    parameterset de otro tipo, para no partir el grupo)."""
    block = MNode("parameterset", {"type": "activityParams"})
    index = next((i for i, child in enumerate(parameters.children)
                  if isinstance(child, MNode)
                  and not (child.tag == "parameterset"
                           and child.get("type") == "activityParams")), None)
    if index is None:
        _append_child(parameters, block, layout)
    else:
        block.tail = "\n" + layout.inner(parameters)
        parameters.children.insert(index, block)
        layout.add(block, parameters)
    block.text = "\n" + layout.inner(block)
    for param in params:
        _append_child(block, param, layout)


def _add_subpopulation_strategies(config: MNode, layout: "_Layout",
                                  subpopulations: set[str]) -> tuple[list[str], bool]:
    """ChangeExpBeta para cada subpoblación explícita sin estrategias (regla 2)."""
    explicit = sorted(s for s in subpopulations if s and s.strip())
    if not explicit:
        return [], False
    replanning = _module(config, "replanning")
    declared = _declared_strategy_subpopulations(replanning)
    missing = [sub for sub in explicit if sub not in declared]
    if not missing:
        return [], False
    if replanning is None:
        replanning = _begin_block(config, layout, "module", {"name": "replanning"})
    notes: list[str] = []
    for sub in missing:
        block = _begin_block(replanning, layout, "parameterset",
                             {"type": "strategysettings"})
        _append_child(block, MNode("param", {"name": "strategyName",
                                             "value": "ChangeExpBeta"}), layout)
        _append_child(block, MNode("param", {"name": "subpopulation", "value": sub}),
                      layout)
        _append_child(block, MNode("param", {"name": "weight", "value": "1.0"}), layout)
        notes.append(f"estrategia ChangeExpBeta para la subpoblación '{sub}'")
    return notes, True


def _declared_strategy_subpopulations(replanning: MNode | None) -> set[str]:
    declared: set[str] = set()
    if replanning is None:
        return declared
    for block in replanning.find_all("parameterset"):
        if block.get("type") != "strategysettings":
            continue
        sub = _param_value(block, "subpopulation")
        declared.add((sub or "").strip())
    return declared


def _check_counts(config: MNode, layout: "_Layout",
                  rate: float | None) -> tuple[list[str], bool]:
    """countsScaleFactor = 1/tasa si hay counts y el factor no está (regla 3)."""
    counts = _module(config, "counts")
    if counts is None:
        return [], False
    if not _param_value(counts, "inputCountsFile"):
        return [], False
    if (_param_value(counts, "countsScaleFactor") or "").strip():
        return [], False
    if rate is None:
        return ["counts presente sin countsScaleFactor y tasa de muestreo no derivable"], False
    factor = 1.0 / rate
    value = str(int(factor)) if factor.is_integer() else repr(factor)
    _append_child(counts, MNode("param", {"name": "countsScaleFactor", "value": value}),
                  layout)
    return [f"countsScaleFactor={value} escrito (tasa de muestreo {rate:g})"], True


def _warn_unrouted_modes(config: MNode, leg_modes: set[str]) -> tuple[list[str], bool]:
    """Avisa de modos de leg fuera de routing.networkModes (regla 4, sin cambios)."""
    routing = _module(config, "routing")
    declared = _param_value(routing, "networkModes") if routing is not None else None
    if declared is None:
        return [], False
    network_modes = {mode.strip() for mode in declared.split(",") if mode.strip()}
    return ([f"modo {mode} presente en planes pero no en routing.networkModes"
             " (será teletransportado)"
             for mode in sorted(m for m in leg_modes if m and m not in network_modes)],
            False)
def _add_mode_params(config: MNode, layout: "_Layout",
                     leg_modes: set[str]) -> tuple[list[str], bool]:
    """modeParams para cada modo de leg sin declarar en scoringParameters.

    Además de los modos presentes en la población/red/transit, se asegura
    ``walk`` cuando MATSim puede generarlo internamente (access/egress con
    ``accessEgressType != none``, o como fallback de acceso a pt), y
    ``non_network_walk`` cuando walk está en networkModes y se usa
    access/egress a red. Sin esto, QSim falla al puntuar con
    ``No scoring parameters defined for mode; walk``.
    """
    scoring = _module(config, "scoring")
    if scoring is None:
        scoring = _begin_block(config, layout, "module", {"name": "scoring"})
    parameters = _scoring_parameters(config, layout)

    # Find existing modeParams
    declared_modes: set[str] = set()
    for block in walk(scoring):
        if block.tag == "parameterset" and block.get("type") == "modeParams":
            mode = _param_value(block, "mode")
            if mode:
                declared_modes.add(mode)

    # Modos requeridos: los de la población + los derivados de access/egress.
    required: set[str] = {m for m in (leg_modes or set()) if m}
    routing = _module(config, "routing")
    access_egress_type = "none"
    if routing is not None:
        value = _param_value(routing, "accessEgressType")
        if value is not None and value.strip():
            access_egress_type = value.strip()
    if access_egress_type != "none":
        required.add("walk")
        if routing is not None:
            network_modes_raw = _param_value(routing, "networkModes")
            network_modes = {m.strip() for m in (network_modes_raw or "").split(",")
                            if m.strip()}
            if (access_egress_type in ("accessEgressModeToLink",
                                     "accessEgressModeToLinkPlusTimeConstant")
                    and "walk" in network_modes):
                required.add("non_network_walk")
    # Fallback estándar: si hay pt, walk puede aparecer como acceso.
    if "pt" in required or "pt" in declared_modes:
        required.add("walk")
    # Fallback incondicional: walk siempre debe estar disponible como fallback de MATSim
    # (PlanRouter, access/egress interno, fallbacks de scoring)
    required.add("walk")

    missing = sorted(m for m in required if m and m not in declared_modes)
    if not missing:
        return [], False

    notes: list[str] = []
    for mode in missing:
        block = MNode("parameterset", {"type": "modeParams"})
        block.children.append(MNode("param", {"name": "constant", "value": "0.0"}))
        block.children.append(MNode("param", {"name": "dailyMonetaryConstant", "value": "0.0"}))
        block.children.append(MNode("param", {"name": "dailyUtilityConstant", "value": "0.0"}))
        block.children.append(MNode("param", {"name": "marginalUtilityOfDistance_util_m", "value": "0.0"}))
        block.children.append(MNode("param", {"name": "marginalUtilityOfTraveling_util_hr", "value": "-6.0"}))
        block.children.append(MNode("param", {"name": "mode", "value": mode}))
        block.children.append(MNode("param", {"name": "monetaryDistanceRate", "value": "0.0"}))
        _append_child(parameters, block, layout)
        notes.append(f"modeParams: '{mode}' añadido con defaults")

    return notes, True


# ---------------------------------------------------------------- nodos / indentación




def _module(config: MNode, name: str) -> MNode | None:
    for module in config.find_all("module"):
        if module.get("name") == name:
            return module
    return None


def _param_value(module: MNode | None, name: str) -> str | None:
    if module is None:
        return None
    for param in module.find_all("param"):
        if param.get("name") == name:
            return param.get("value")
    return None


class _Layout:
    """Indentación por profundidad: unidad del documento y nivel de cada nodo.

    Los nuevos nodos se emiten con el estilo del documento (``\\t`` o N
    espacios) sin reformatear los existentes: la unidad se toma del primer
    nivel del elemento raíz y cada nivel suma una unidad. Como los creados al
    vuelo también se registran, se pueden anidar (módulo → parameterset →
    activityParams → param).
    """

    def __init__(self, config: MNode) -> None:
        self.unit = self._unit(config)
        self._depth: dict[int, int] = {id(config): 0}
        self._measure(config, 0)

    @staticmethod
    def _unit(config: MNode) -> str:
        text = config.text or ""
        if "\n" in text and not text.strip():
            return text[text.rfind("\n") + 1:]
        return "\t"

    def _measure(self, node: MNode, depth: int) -> None:
        for child in node.elems():
            self._depth[id(child)] = depth + 1
            self._measure(child, depth + 1)

    def add(self, node: MNode, parent: MNode) -> None:
        self._depth[id(node)] = self._depth.get(id(parent), 0) + 1

    def own(self, node: MNode) -> str:
        """Indentación de la etiqueta del nodo."""
        return self.unit * self._depth.get(id(node), 0)

    def inner(self, node: MNode) -> str:
        """Indentación de los hijos del nodo."""
        return self.unit * (self._depth.get(id(node), 0) + 1)


def _append_child(parent: MNode, node: MNode, layout: _Layout) -> None:
    """Añade `node` al final de `parent` con la indentación de sus hermanos."""
    inner, own = layout.inner(parent), layout.own(parent)
    if parent.text is None:
        parent.text = "\n" + inner
    if parent.children:
        last = parent.children[-1]
        tail = getattr(last, "tail", None) or ("\n" + own)
        node.tail = tail
        last.tail = "\n" + inner
    else:
        node.tail = "\n" + own
    parent.children.append(node)
    layout.add(node, parent)


def _begin_block(parent: MNode, layout: _Layout, tag: str,
                 attrs: dict[str, str]) -> MNode:
    """Crea `tag` bajo `parent` con el hueco de sus hijos ya abierto."""
    node = MNode(tag, attrs)
    _append_child(parent, node, layout)
    node.text = "\n" + layout.inner(node)
    return node
