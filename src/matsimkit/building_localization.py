"""Localización radio censal → edificio (H2, diseño §5): 100 % puro, sin QGIS.

Reimplementa el prototipo «del radio censal al edificio» sin Postgres/Docker:

- cada edificio apto toma el radio que contiene su **punto representativo**
  (`point_on_surface`, siempre interior); fuera de todo radio ⇒ descartado;
- peso del edificio apto: ``w = área_m2 × pisos``;
- la población del radio se reparte por **restos mayores** sobre los edificios
  ordenados por ``bid``: Σ población_edificio == población_radio EXACTO por
  radio y en total (determinista con ``rng=None``; con ``rng``, los empates de
  resto se resuelven al azar de forma reproducible);
- los hogares sintéticos caen en los edificios por **muestreo sistemático
  proporcional al peso** (§5.3 paso 4, orden estable, arranque del ``rng``);
  el jitter sub-métrico (default 0,5 m) evita apilar hogares en el mismo x,y
  (con rng=None no hay jitter; pasá un rng para separar hogares del mismo
  edificio);
- radios sin edificios aptos → fallbacks §5.4 (préstamo del vecino más
  cercano dentro de 500 m, nota LO-W001; pseudo-edificio en el punto
  representativo del radio, nota LO-W002); población 0 ⇒ sin asignación;
- variables del censo opcionales: segunda pasada con el MISMO peso
  (`distribute_variables`), supuesto declarado de composición uniforme dentro
  del radio (§5.5).

Dependencia: `shapely` (extra ``geo``) con import PEREZOSO (patrón
`plugin/qgis2matsim/osm_download.py` y `compress.py`): el módulo se importa
sin shapely y solo lo exige al llamar sus funciones, con mensaje accionable.
No se usan geopandas ni h3 (diseño §2.1).

CRS: las geometrías de entrada deben venir en un **CRS proyectado en metros**;
este módulo NO transforma ni comprueba magnitudes (el gate CRS-001/CRS-002
corre en `population_pipeline.py` (fachada `population_logic.py`) antes de
llamarlo; la reproyección del tile corre en el worker
(`reproject_globfp_records`, bulk via `crs.py`).

Pendiente documentado:
- `load_radios_gpkg` / `load_buildings_gpkg` se difieren (diseño §5.1): los
  insumos GPKG se materializan a estas estructuras en el plugin.

H4 (`population_synth.py`, IPU + CSV canónico) ya está implementado: la
relación hogar→personas vive en ``households`` de `assign_destinations`
(cargada con `load_households_csv`); `HouseholdPlace` no carga `person_ids`
porque cada hogar se ubica una sola vez y sus personas se expanden en H3.
"""
from __future__ import annotations

import bisect
import json
import math
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

if TYPE_CHECKING:  # solo anotación: el import real es perezoso (ver _shapely)
    from shapely.geometry.base import BaseGeometry
    from .building_heights import HeightsReport   # solo para anotar

__all__ = [
    "Radio", "Building", "Poi",
    "GeoUnavailable",
    "BuildingPlacement", "HouseholdPlace", "AllocationReport", "AllocationResult",
    "floors_of", "classify_buildings", "allocate_population",
    "allocate_households", "distribute_variables",
    "load_radios_geojson", "load_buildings_geojson",
    "INSTITUTIONAL_POI_CATEGORIES", "GROUND_FLOOR_POI_CATEGORIES",
    "NEVER_EXCLUDE_POI_CATEGORIES", "DEFAULT_POI_RULES",
    "MIN_APT_AREA_M2", "MAX_APT_AREA_M2", "DEFAULT_POI_RADIUS_M",
    "DEFAULT_FALLBACK_RADIUS_M", "DEFAULT_JITTER_M",
]

#: Reglas «apto» (diseño §5.2, parametrizables vía `poi_rules`).
MIN_APT_AREA_M2 = 12.0
MAX_APT_AREA_M2 = 500.0
DEFAULT_POI_RADIUS_M = 8.0
DEFAULT_FALLBACK_RADIUS_M = 500.0
DEFAULT_JITTER_M = 0.5

#: POIs institucionales: a ≤ poi_radius excluyen el edificio (siempre).
INSTITUTIONAL_POI_CATEGORIES = (
    "health", "education", "government", "religion", "industry",
    "transport", "camping",
)

#: Comercio de planta baja: excluye solo edificios de ≤ 2 pisos.
GROUND_FLOOR_POI_CATEGORIES = (
    "supermarket", "shopping", "concesionaria", "alquiler temporario",
)

#: Hoteles/hostels nunca excluyen (§5.2, parametrizable).
NEVER_EXCLUDE_POI_CATEGORIES = ("hotel", "hostel", "hostal")

_POI_INSTITUTIONAL = "institutional"
_POI_GROUND_FLOOR = "ground_floor"
_POI_OTHER = "other"          # resto de POIs: excluyen solo edificios de 1 piso
_POI_NEVER = "never"
_POI_RULES = (_POI_INSTITUTIONAL, _POI_GROUND_FLOOR, _POI_OTHER, _POI_NEVER)

#: Regla por categoría para todo POI no listado explícitamente.
_DEFAULT_UNKNOWN_RULE = _POI_OTHER

#: Categoría → regla; `poi_rules` sobreescribe, categorías no listadas caen en
#: `_DEFAULT_UNKNOWN_RULE` ("other").
DEFAULT_POI_RULES: dict[str, str] = {
    "hotel": _POI_NEVER,
    "hostel": _POI_NEVER,
    "hostal": _POI_NEVER,
    **{c: _POI_INSTITUTIONAL for c in INSTITUTIONAL_POI_CATEGORIES},
    **{c: _POI_GROUND_FLOOR for c in GROUND_FLOOR_POI_CATEGORIES},
}


class GeoUnavailable(RuntimeError):
    """La función necesita `shapely` y no está instalada (extra `geo`)."""


# --------------------------------------------------------------------------- #
# Estructuras de entrada (diseño §5.1)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Radio:
    """Radio censal. `polygon` en CRS proyectado en metros (no se transforma)."""
    zone_id: str
    polygon: "BaseGeometry"
    population: int
    households: int | None = None
    variables: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Building:
    """Edificio. `floors` manda sobre `height_m` si viene (diseño §5.2);
    `num_floors` (Overture) manda sobre `height_m` cuando `floors` no viene
    (cadena de prioridad H2b, `building_heights.apply_heights`)."""
    bid: str
    polygon: "BaseGeometry"
    height_m: float | None = None
    floors: int | None = None
    source: str = "user"            # "overture" | "gba" | "user" | ...
    num_floors: int | None = None   # Overture: pisos explícitos de la fuente


@dataclass(frozen=True)
class Poi:
    """Punto de interés. `category` se resuelve con `DEFAULT_POI_RULES`."""
    category: str
    point: "BaseGeometry"


# --------------------------------------------------------------------------- #
# Salida (§5.3)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class BuildingPlacement:
    """Edificio con población asignada. x,y = punto representativo SIN jitter
    (el jitter por hogar se aplica en `allocate_households`)."""
    building_id: str
    zone_id: str
    persons: int
    x: float
    y: float
    weight: float


@dataclass(frozen=True)
class HouseholdPlace:
    """Hogar sintético ubicado (§5.3 paso 4). `person_ids` llega con H4."""
    household_id: str
    building_id: str
    zone_id: str
    x: float
    y: float


@dataclass(frozen=True)
class AllocationReport:
    """Contadores y notas del reparto (§5.3 paso 5 / §5.4)."""
    persons_assigned: int
    buildings_with_population: int
    radios_without_aptos: tuple[str, ...] = ()
    buildings_discarded: int = 0            # aptos fuera de todo radio
    buildings_not_apt: int = 0              # descartados por área/pisos (§5.2)
    height_sources: dict[str, int] = field(default_factory=dict)
    notes: tuple[str, ...] = ()             # LO-W001 / LO-W002 por radio


@dataclass(frozen=True)
class AllocationResult:
    placements: tuple[BuildingPlacement, ...]
    report: AllocationReport
    heights_report: "HeightsReport | None" = None   # H2b: apply_heights


# --------------------------------------------------------------------------- #
# Import perezoso de shapely
# --------------------------------------------------------------------------- #

def _shapely():
    """Import perezoso: mensaje accionable si falta el extra `geo`."""
    try:
        import shapely
        from shapely import geometry, strtree  # noqa: F401  (adjunta submódulos)
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise GeoUnavailable(
            "matsimkit.building_localization requiere 'shapely' (extra 'geo'): "
            "instalá con `pip install matsimkit[geo]`.") from exc
    return shapely


# --------------------------------------------------------------------------- #
# Validación de entradas (geometría en metros proyectados; no se transforma)
# --------------------------------------------------------------------------- #

def _validate_polygon(poly, label: str, who: str, sp) -> None:
    """(Multi)Polygon no vacío y válido: error accionable, nunca corrección
    silenciosa (un polígono auto-intersectado rompe el containment)."""
    if poly is None or poly.is_empty:
        raise ValueError(
            f"{who}: {label} sin geometría; materializá el polígono del "
            "insumo (WKT/GeoJSON) antes de localizar.")
    if not isinstance(poly, (sp.geometry.Polygon, sp.geometry.MultiPolygon)):
        raise ValueError(
            f"{who}: {label}: se esperaba un (Multi)Polygon, llegó "
            f"{type(poly).__name__}.")
    if not poly.is_valid:
        raise ValueError(
            f"{who}: {label}: polígono inválido (auto-intersección); "
            "corregí el insumo (p. ej. buffer(0) en QGIS) antes de localizar.")


def _validate_radios(radios: Sequence[Radio], who: str, sp) -> None:
    """Radios: zone_id únicos, population entera >= 0 y polígono válido."""
    seen: set[str] = set()
    for r in radios:
        if (not isinstance(r.population, int) or isinstance(r.population, bool)
                or r.population < 0):
            raise ValueError(
                f"{who}: radio {r.zone_id!r} con population {r.population!r}: "
                "tiene que ser un entero >= 0 (censo; la conservación es "
                "exacta).")
        if r.zone_id in seen:
            raise ValueError(
                f"{who}: zone_id duplicado {r.zone_id!r}: los radios tienen "
                "que ser únicos (el reparto conserva por radio).")
        seen.add(r.zone_id)
        _validate_polygon(r.polygon, f"radio {r.zone_id!r}", who, sp)


# --------------------------------------------------------------------------- #
# Pisos y reglas «apto» (§5.2)
# --------------------------------------------------------------------------- #

def _validate_building_floors(b: Building, who: str) -> None:
    """floors/num_floors: enteros > 0 si vienen (H2b, review). 0 o negativos
    rompen la conservación del reparto (peso = área × pisos ≤ 0): error
    accionable, nunca corrección silenciosa. None = sin dato: válido."""
    for name in ("floors", "num_floors"):
        v = getattr(b, name)
        if v is None:
            continue
        if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
            raise ValueError(
                f"{who}: edificio {b.bid!r} con {name}={v!r}: tiene que ser "
                "un entero > 0 (0/negativos rompen la conservación del "
                "reparto peso = área × pisos).")


def floors_of(b: Building) -> int:
    """Pisos del edificio: `b.floors` manda, si no `num_floors` (Overture,
    H2b); si no, altura clamp 2,5 m / 3 m redondeada (mínimo 1); sin dato ⇒
    1 (default del prototipo)."""
    if b.floors:
        return int(b.floors)
    if b.num_floors:
        return int(b.num_floors)
    if b.height_m is None:
        return 1
    h = max(float(b.height_m), 2.5)          # clamp mínimo 2,5 m
    return max(1, round(h / 3.0))


#: Caché de métricas por edificio: dict simple ``(Building) -> (área, apto)``
#: LOCAL a cada corrida (no hay estado global de módulo: sin carrera entre
#: pipelines concurrentes y sin retener edificios en una tabla global).
#: `run_pipeline` crea UN dict y lo pasa a `classify_buildings` y
#: `allocate_population`; cada función pública sin ``metrics_cache`` usa un
#: dict propio (aislado). Building es frozen y su polígono shapely
#: inmutable, así que el valor no puede quedar obsoleto dentro de la
#: corrida. Si el objeto no es hashable, se calcula directo sin cachear.


def _building_metrics(b: Building, sp, cache) -> tuple[float | None, bool]:
    """``(área_m2, apto)`` de un edificio, cacheado en ``cache`` (dict local
    a la corrida): compartido por `classify_buildings`, `_zone_split` y los
    pesos de `_zone_items_with_weights` (una sola llamada a ``sp.area`` por
    edificio y corrida)."""
    try:
        cached = cache.get(b)
    except TypeError:  # objeto no hashable: sin cache
        cached = None
    if cached is not None:
        return cached
    poly = b.polygon
    if poly is None or poly.is_empty:
        result: tuple[float | None, bool] = (None, False)
    else:
        area = float(sp.area(poly))
        if area < MIN_APT_AREA_M2:
            apt = False
        elif area <= MAX_APT_AREA_M2:
            apt = True
        else:
            apt = floors_of(b) >= 3
        result = (area, apt)
    try:
        cache[b] = result
    except TypeError:
        pass
    return result


def _apt(b: Building, sp, cache) -> bool:
    """Regla de aptitud sin POIs (§5.2): 12 ≤ área ≤ 500 m²; > 500 solo si
    floors >= 3. Geometría nula/vacía ⇒ no apto."""
    return _building_metrics(b, sp, cache)[1]


def _resolve_poi_rules(poi_rules: Mapping[str, str] | None) -> dict[str, str]:
    rules = dict(DEFAULT_POI_RULES)
    if poi_rules:
        unknown = set(poi_rules.values()) - set(_POI_RULES)
        if unknown:
            raise ValueError(
                f"poi_rules con regla desconocida {sorted(unknown)}: usá una de "
                f"{list(_POI_RULES)}.")
        rules.update(poi_rules)
    return rules


def classify_buildings(
    buildings: Sequence[Building],
    pois: Sequence[Poi] | None = None,
    *,
    poi_radius_m: float = DEFAULT_POI_RADIUS_M,
    poi_rules: Mapping[str, str] | None = None,
    metrics_cache: dict | None = None,
) -> list[Building]:
    """Devuelve los edificios «apto» (§5.2) en el orden de entrada.

    Sin POIs (o lista vacía) no hay exclusiones por POI: solo las reglas de
    área/pisos. Con POIs, un edificio se excluye si ALGÚN POI a ≤ poi_radius
    dispara su regla (institutional: siempre; ground_floor: solo si
    floors <= 2; other: solo si floors == 1; never: jamás). Categorías no
    listadas en `poi_rules`/`DEFAULT_POI_RULES` caen en "other".

    ``metrics_cache``: dict opcional compartido con
    `allocate_population`/`distribute_variables` de la MISMA corrida (una
    sola llamada a ``sp.area`` por edificio); ``None`` ⇒ dict local.
    """
    sp = _shapely()
    cache = {} if metrics_cache is None else metrics_cache
    for b in buildings:
        _validate_polygon(b.polygon, f"edificio {b.bid!r}",
                          "classify_buildings", sp)
    apt = [b for b in buildings if _apt(b, sp, cache)]
    valid_pois = [p for p in (pois or ())
                  if p.point is not None and not p.point.is_empty]
    if not apt or not valid_pois:
        return apt
    rules = _resolve_poi_rules(poi_rules)
    tree = sp.strtree.STRtree([p.point for p in valid_pois])
    pairs = tree.query([b.polygon for b in apt], predicate="dwithin",
                       distance=float(poi_radius_m))
    excluded: set[int] = set()
    for ai, pi in zip(pairs[0].tolist(), pairs[1].tolist()):
        rule = rules.get(valid_pois[pi].category, _DEFAULT_UNKNOWN_RULE)
        if rule == _POI_NEVER:
            continue
        floors = floors_of(apt[ai])
        if rule == _POI_INSTITUTIONAL:
            excluded.add(ai)
        elif rule == _POI_GROUND_FLOOR and floors <= 2:
            excluded.add(ai)
        elif rule == _POI_OTHER and floors == 1:
            excluded.add(ai)
    return [b for i, b in enumerate(apt) if i not in excluded]


# --------------------------------------------------------------------------- #
# Reparto por restos mayores
# --------------------------------------------------------------------------- #

def _largest_remainder(
    total: int, weights: Sequence[float], keys: Sequence[str],
    rng: random.Random | None,
) -> list[int]:
    """Reparte `total` en enteros proporcionales a `weights` (restos mayores);
    Σ == total EXACTO. Empates de resto: orden de `keys` (bid) con rng=None,
    azar reproducible con rng."""
    n = len(weights)
    if n == 0:
        return []
    if total <= 0:
        return [0] * n
    wsum = float(sum(weights))
    if wsum <= 0.0:
        # pesos degenerados (geometrías nulas): reparto igualitario
        base, rem = divmod(total, n)
        counts = [base] * n
        order = (range(n) if rng is None
                 else sorted(range(n), key=lambda _: rng.random()))
        for i in order[:rem]:
            counts[i] += 1
        return counts
    shares = [total * w / wsum for w in weights]
    fracs = []
    counts = []
    for s in shares:
        base = int(math.floor(s))
        counts.append(base)
        fracs.append(s - base)
    rem = total - sum(counts)
    if rng is None:
        order = sorted(range(n), key=lambda i: (-fracs[i], keys[i]))
    else:
        order = sorted(range(n), key=lambda i: (-fracs[i], rng.random()))
    for i in order[:rem]:
        counts[i] += 1
    return counts


def _jitter(rng: random.Random | None, jitter_m: float) -> tuple[float, float]:
    """Offset sub-métrico: dirección del rng, distancia fija = jitter_m.
    rng=None (o jitter 0) ⇒ sin offset (determinista)."""
    if rng is None or jitter_m <= 0.0:
        return 0.0, 0.0
    angle = rng.uniform(0.0, 2.0 * math.pi)
    return jitter_m * math.cos(angle), jitter_m * math.sin(angle)


# --------------------------------------------------------------------------- #
# Núcleo: edificio → radio (containment + fallbacks §5.4)
# --------------------------------------------------------------------------- #

@dataclass
class _Item:
    """Unidad de reparto dentro de un radio (edificio apto o pseudo)."""
    bid: str
    poly: Any              # polígono (del edificio o del radio en pseudos)
    x: float
    y: float
    source: str            # Building.source o "pseudo"
    floors: int            # pisos fijados al crear el item (pseudo ⇒ 1)
    area: float            # área_m2 cacheada al crear el item


@dataclass
class _Core:
    zone_items: dict[str, list[_Item]]
    buildings_discarded: int
    buildings_not_apt: int
    height_sources: dict[str, int]
    radios_without_aptos: list[str]
    notes: list[str]


def _zone_split(radios: Sequence[Radio], buildings: Sequence[Building],
                sp, fallback_radius_m: float, who: str,
                metrics_cache: dict | None = None) -> _Core:
    """Asigna cada edificio apto al radio que contiene su punto representativo
    y resuelve los fallbacks §5.4 para radios con población sin aptos.

    Los radios ya vienen validados (`_validate_radios`): polígono siempre
    (Multi)Polygon no vacío y válido. El fallback 1 es O(k) por radio sin
    aptos (k = items del vecino); el caso de escala del test no lo ejercita
    (todos los radios tienen aptos propios).
    """
    for b in buildings:
        _validate_building_floors(b, who)
    radio_polys = [r.polygon for r in radios]
    tree = sp.strtree.STRtree(radio_polys)

    cache = {} if metrics_cache is None else metrics_cache
    apt_idx: list[int] = []
    building_areas: dict[int, float] = {}
    for i, b in enumerate(buildings):
        area, is_apt = _building_metrics(b, sp, cache)
        if is_apt:
            apt_idx.append(i)
            building_areas[i] = float(area)
    hit: dict[int, int] = {}
    if apt_idx:
        rep = sp.point_on_surface([buildings[i].polygon for i in apt_idx])
        pairs = tree.query(rep, predicate="intersects")

        # containment: empate en frontera ⇒ primer radio del orden de entrada.
        for p, t in zip(pairs[0].tolist(), pairs[1].tolist()):
            cur = hit.get(p)
            if cur is None or t < cur:
                hit[p] = t

    zone_items: dict[str, list[_Item]] = {r.zone_id: [] for r in radios}
    borrowed: set[str] = set()
    for pos, bi in enumerate(apt_idx):
        b = buildings[bi]
        t = hit.get(pos)
        if t is None:
            continue                      # fuera de todo radio: descartado
        pt = rep[pos]
        zone_items[radios[t].zone_id].append(
            _Item(b.bid, b.polygon, float(pt.x), float(pt.y), b.source,
                  floors_of(b), building_areas[bi]))

    buildings_discarded = len(apt_idx) - len(hit)
    buildings_not_apt = len(buildings) - len(apt_idx)
    radios_without_aptos: list[str] = []
    notes: list[str] = []

    # Fallbacks §5.4 para radios con población y sin aptos propios.
    for ri, r in enumerate(radios):
        if r.population <= 0 or zone_items[r.zone_id]:
            continue
        radios_without_aptos.append(r.zone_id)
        poly = radio_polys[ri]
        prestamo = _borrow(r.zone_id, poly, radios, radio_polys, tree,
                           zone_items, borrowed, sp, fallback_radius_m)
        if prestamo is not None:
            nb_zone, items = prestamo
            borrowed.update(it.bid for it in items)
            notes.append(
                f"LO-W001: radio {r.zone_id} sin aptos: {len(items)} "
                f"edificio(s) prestado(s) del vecino {nb_zone}.")
            zone_items[r.zone_id].extend(items)
        else:
            pt = sp.point_on_surface(poly)
            notes.append(
                f"LO-W002: radio {r.zone_id} sin aptos: pseudo-edificio en "
                "el punto representativo (toda la población en un punto).")
            zone_items[r.zone_id].append(
                _Item(f"{r.zone_id}#pseudo", poly, float(pt.x), float(pt.y),
                      "pseudo", 1, float(sp.area(poly))))

    height_sources = Counter(it.source
                             for items in zone_items.values() for it in items)
    return _Core(zone_items, buildings_discarded, buildings_not_apt,
                 dict(height_sources), radios_without_aptos, notes)


def _borrow(zone_id: str, poly, radios: Sequence[Radio], radio_polys,
            tree, zone_items, borrowed: set[str], sp,
            fallback_radius_m: float):
    """Fallback 1 (§5.4): edificios aptos del radio vecino más cercano (por
    distancia entre polígonos) dentro de `fallback_radius_m`. Nunca presta
    pseudo-edificios ni items ya prestados a otra zona. Devuelve
    (zone_id_vecino, items) o None; scan O(k) sobre los items del vecino."""
    cand = tree.query(poly, predicate="dwithin",
                      distance=float(fallback_radius_m)).tolist()
    if not cand:
        return None
    cand.sort(key=lambda t: (float(sp.distance(poly, radio_polys[t])), t))
    for t in cand:
        nb = radios[t]
        if nb.zone_id == zone_id:
            continue
        items = zone_items[nb.zone_id]
        if not items:
            continue
        close = [it for it in items
                 if it.source != "pseudo" and it.bid not in borrowed
                 and float(sp.distance(it.poly, poly)) <= fallback_radius_m]
        if close:
            return nb.zone_id, sorted(close, key=lambda it: it.bid)
    return None


def _zone_items_with_weights(core: _Core, zone_id: str):
    """Items de la zona ordenados por bid con peso área×pisos (los pisos y
    el área quedaron fijados al crear cada _Item, desde el Building original;
    no se recalcula ``sp.area``)."""
    items = sorted(core.zone_items.get(zone_id, ()), key=lambda it: it.bid)
    weights = [it.area * it.floors for it in items]
    return items, weights


# --------------------------------------------------------------------------- #
# Asignación de población (§5.3) y de variables (§5.5)
# --------------------------------------------------------------------------- #

def allocate_population(
    radios: Sequence[Radio],
    buildings: Sequence[Building],
    *,
    rng: random.Random | None = None,
    fallback_radius_m: float = DEFAULT_FALLBACK_RADIUS_M,
    metrics_cache: dict | None = None,
) -> AllocationResult:
    """Reparte la población de cada radio entre sus edificios aptos (§5.3).

    Conservación EXACTA por radio y en total (restos mayores sobre los
    edificios ordenados por `bid`). Determinista con `rng=None`; con rng
    sembrado, reproducible. Devuelve `AllocationResult` con los placements
    (edificios con población > 0, ordenados por zone/bid) y el reporte.

    Con lista de edificios vacía (o sin aptos) cada radio con población cae
    en el pseudo-edificio del fallback 2 (§5.4, LO-W002). Radios: zone_id
    únicos, population entera >= 0 y polígono (Multi)Polygon válido, si no
    ValueError accionable. ``metrics_cache``: dict compartido con
    `classify_buildings` de la misma corrida (ver esa docstring).
    """
    sp = _shapely()
    if not radios:
        raise ValueError("allocate_population: no hay radios censales.")
    _validate_radios(radios, "allocate_population", sp)
    core = _zone_split(radios, buildings, sp, fallback_radius_m,
                       "allocate_population", metrics_cache=metrics_cache)
    placements: list[BuildingPlacement] = []
    for r in radios:
        if r.population <= 0:
            continue
        items, weights = _zone_items_with_weights(core, r.zone_id)
        counts = _largest_remainder(r.population, weights,
                                    [it.bid for it in items], rng)
        for it, count, w in zip(items, counts, weights):
            if count > 0:
                placements.append(BuildingPlacement(
                    it.bid, r.zone_id, count, it.x, it.y, w))
    placements.sort(key=lambda p: (p.zone_id, p.building_id))
    persons_assigned = sum(p.persons for p in placements)
    report = AllocationReport(
        persons_assigned=persons_assigned,
        buildings_with_population=len(placements),
        radios_without_aptos=tuple(core.radios_without_aptos),
        buildings_discarded=core.buildings_discarded,
        buildings_not_apt=core.buildings_not_apt,
        height_sources=core.height_sources,
        notes=tuple(core.notes),
    )
    return AllocationResult(tuple(placements), report)


def allocate_households(
    alloc: AllocationResult,
    households_by_zone: Mapping[str, Sequence[str]],
    *,
    rng: random.Random | None = None,
    jitter_m: float = DEFAULT_JITTER_M,
) -> list[HouseholdPlace]:
    """Ubica hogares sintéticos en los edificios del `alloc` (§5.3 paso 4).

    `households_by_zone` = {zone_id: [household_id, ...]} en el orden canónico
    del CSV (H4). Cada hogar cae en un edificio por **muestreo sistemático
    proporcional al peso** (conserva el total de la zona EXACTO; los conteos
    por edificio quedan a ±1 del ideal). Con `rng`, el arranque u del muestreo
    y la dirección del jitter salen del rng (reproducibles); con rng=None todo
    es determinista y sin jitter. Si la suma de pesos de la zona es ≤ 0, los
    hogares se reparten UNIFORMEMENTE entre sus edificios (nunca todos al
    último). Los ids de zona sin placements en `alloc` levantan ValueError
    accionable.
    """
    by_zone: dict[str, list[BuildingPlacement]] = {}
    for p in alloc.placements:
        by_zone.setdefault(p.zone_id, []).append(p)
    out: list[HouseholdPlace] = []
    for zone in sorted(households_by_zone):
        hh_ids = list(households_by_zone[zone])
        if not hh_ids:
            continue
        bps = sorted(by_zone.get(zone, ()), key=lambda p: p.building_id)
        if not bps:
            raise ValueError(
                f"allocate_households: la zona {zone!r} no tiene edificios con "
                "población en el alloc; revisá la población/hogares del radio.")
        cum: list[float] = []
        acc = 0.0
        for p in bps:
            acc += p.weight
            cum.append(acc)
        wsum = acc
        if wsum <= 0.0:
            # Sin pesos positivos (p. ej. placements de peso 0): reparto
            # UNIFORME entre los edificios de la zona; con cum=[0,...] el
            # muestreo sistemático caía siempre en el último edificio.
            cum = [float(i) for i in range(1, len(bps) + 1)]
            wsum = float(len(bps))
        u = rng.random() if rng is not None else 0.0
        n = len(hh_ids)
        for j, hh in enumerate(hh_ids):
            t = (j + u) / n * wsum
            i = bisect.bisect_right(cum, t)
            i = min(i, len(bps) - 1)
            dx, dy = _jitter(rng, jitter_m)
            p = bps[i]
            out.append(HouseholdPlace(str(hh), p.building_id, zone,
                                      p.x + dx, p.y + dy))
    return out


def distribute_variables(
    radios: Sequence[Radio],
    buildings: Sequence[Building],
    variables: Iterable[str],
    *,
    fallback_radius_m: float = DEFAULT_FALLBACK_RADIUS_M,
    metrics_cache: dict | None = None,
) -> dict[str, dict[str, float]]:
    """Segunda pasada §5.5: reparte variables aditivas del censo con el MISMO
    peso área×pisos (mismo mapeo edificio→radio y fallbacks que
    `allocate_population`). Devuelve {variable: {building_id: valor}}; la suma
    por radio conserva el valor de la variable. Supuesto declarado:
    composición uniforme dentro del radio.

    Zona con variables pedidas pero sin edificios donde caer (población 0 y
    sin fallback) ⇒ ValueError accionable: las variables del censo no se
    descartan en silencio. Validación idéntica a `allocate_population`.
    ``metrics_cache``: dict compartido con las demás etapas de la corrida."""
    sp = _shapely()
    names = tuple(str(v) for v in variables)
    if not radios:
        raise ValueError("distribute_variables: no hay radios censales.")
    _validate_radios(radios, "distribute_variables", sp)
    core = _zone_split(radios, buildings, sp, fallback_radius_m,
                       "distribute_variables", metrics_cache=metrics_cache)
    out: dict[str, dict[str, float]] = {v: {} for v in names}
    for r in radios:
        wanted = [v for v in names if v in r.variables]
        if not wanted:
            continue
        items, weights = _zone_items_with_weights(core, r.zone_id)
        if not items:
            raise ValueError(
                f"distribute_variables: la zona {r.zone_id!r} tiene variables "
                f"{wanted} pero ningún edificio apto/ubicable (población 0 y "
                "sin fallback); cargá edificios o revisá el insumo.")
        wsum = float(sum(weights))
        if wsum <= 0.0:  # inalcanzable con entradas validadas; defensa barata
            raise ValueError(
                f"distribute_variables: la zona {r.zone_id!r} no tiene pesos "
                "positivos para repartir variables; revisá las geometrías.")
        for v in wanted:
            val = float(r.variables[v])
            for it, w in zip(items, weights):
                out[v][it.bid] = out[v].get(it.bid, 0.0) + val * w / wsum
    return out


# --------------------------------------------------------------------------- #
# Lectores GeoJSON (§5.1); GPKG diferido (ver docstring de módulo)
# --------------------------------------------------------------------------- #

_RADIO_PROPS = ("zone_id", "id", "population", "households")
_BID_FALLBACK = ("bid", "id")


def _read_geojson(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        raise ValueError(
            f"{path}: se esperaba un GeoJSON FeatureCollection con insumos de "
            "población; convertí la capa (p. ej. QGIS: Exportar → GeoJSON).")
    return data


def _feature_id(props: Mapping[str, Any], feat: Mapping[str, Any],
                keys: Sequence[str]) -> str | None:
    for k in keys:
        if props.get(k) not in (None, ""):
            return str(props[k])
    if feat.get("id") not in (None, ""):
        return str(feat["id"])
    return None


def load_radios_geojson(path: str) -> list[Radio]:
    """Lee radios censales desde un GeoJSON (stdlib json + shapely).

    Propiedades: `zone_id` (o `id` / feature id), `population`
    (obligatorias), `households` opcional; cualquier otra propiedad numérica
    pasa a `variables`. CRS proyectado en metros (no se transforma).
    """
    sp = _shapely()
    shape = sp.geometry.shape
    radios: list[Radio] = []
    for feat in _read_geojson(path)["features"]:
        props = feat.get("properties") or {}
        zone_id = _feature_id(props, feat, ("zone_id", "id"))
        if zone_id is None:
            raise ValueError(f"{path}: feature sin zone_id (ni id); agregá la "
                             "columna zone_id al insumo.")
        if props.get("population") is None:
            raise ValueError(
                f"{path}: radio {zone_id!r} sin 'population'; el censo es "
                "obligatorio para conservar el total exacto.")
        variables = {
            str(k): float(v) for k, v in props.items()
            if k not in _RADIO_PROPS and isinstance(v, (int, float))
            and not isinstance(v, bool)
        }
        hh = props.get("households")
        radios.append(Radio(zone_id, shape(feat["geometry"]),
                            int(props["population"]),
                            None if hh is None else int(hh), variables))
    return radios


def load_buildings_geojson(path: str) -> list[Building]:
    """Lee edificios desde un GeoJSON (Overture/GBA exportados).

    Propiedades: `bid` (o `id` / feature id), `height_m` (o `height`),
    `floors`, `source` (default "overture").
    """
    sp = _shapely()
    shape = sp.geometry.shape
    buildings: list[Building] = []
    for feat in _read_geojson(path)["features"]:
        props = feat.get("properties") or {}
        bid = _feature_id(props, feat, _BID_FALLBACK)
        if bid is None:
            raise ValueError(f"{path}: feature sin bid (ni id); agregá la "
                             "columna bid al insumo.")
        height = props.get("height_m")
        if height is None:
            height = props.get("height")
        floors = props.get("floors")
        num_floors = props.get("num_floors") if floors is None else None
        buildings.append(Building(
            bid, shape(feat["geometry"]),
            None if height is None else float(height),
            None if floors is None else int(floors),
            str(props.get("source") or "user"),
            None if num_floors is None else int(num_floors)))
    return buildings
