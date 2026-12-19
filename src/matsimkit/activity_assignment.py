"""Asignación de actividades: matriz OD → destinos, con fallback gravitario.

Hito H3 del diseño (`docs/hybrid-population-design.md` §6, decisión D-5):
toma los hogares ubicados por `building_localization` (H2) y los borradores
de personas, y produce `PersonPlan` (H1) listos para `write_population`.

Contrato de la población sintética (decisión del integrador, válida para H3 y H4):

- `PersonDraft` stays in `activity_assignment.py` (H3). H4 does NOT import it.
  The bridge is the canonical CSV, and H3 gets a NEW loader:
  `load_households_csv(hh_csv, persons_csv) -> dict[str, list[PersonDraft]]`
  reading `synthetic_households.csv`/`synthetic_persons.csv` (H4's output),
  deriving PersonDraft fields with DOCUMENTED conventions: `age` parsed int
  (error if not an int string), `employed` = attr "employed" in
  {"yes","true","1"}, `is_student` = attr "is_student" similarly, `sex`
  passthrough, extra attributes kept in a `draft_attributes` dict on
  PersonDraft (add this field) so H5 can emit them into population.xml.
- H4 must guarantee its CSV supports that bridge: `SyntheticPerson.attributes`
  should carry `employed`/`is_student` when the seed/dims provide them;
  document that degenerate seed writes category LABELS only for dims, and
  that consumers needing ints must map. For the default pipeline H5 will
  wire: degenerate_seed → synthesize → write_canonical_csvs →
  load_households_csv → assign_destinations.

Sin matriz OD, o cuando la zona origen no tiene fila OD para el propósito, el
destino se elige con un **modelo gravitatorio determinista**:

    T_ij ∝ A_j × exp(-d_ij / d0)

con `d0` = 5 km para trabajo y 2 km para educación (constantes del módulo),
`A_j` = atractor por zona (población por defecto: el caller pasa
`attractors`). Si ningún atractor es > 0, se cae a elección uniforme.

Determinismo: con `rng=None` TODO es determinista — el destino elegido es el
de mayor peso (empates: id de zona menor) y los horarios toman los picos de la
distribución paramétrica sin azar. Pasar un `random.Random` sembrado da
corridas reproducibles con azar; esa es la forma documentada de variar.

Coordenada del destino: `zone_points[zona]` (punto representativo del radio).
La mejora con POIs/facilities de empleo (§6.1 última viñeta) queda diferida a
un hito posterior; H3 solo usa `zone_points`. La tabla de equivalencia
ENODAR→radios (`zona_od;zona_censo;factor`) también queda diferida: las zonas
OD deben matchear `zone_points` y las desconocidas son error accionable
(§6.1, hasta 20 ids listados).

`PersonDraft` vive AQUÍ: H4 NO lo importa — el puente es el CSV canónico
(`write_canonical_csvs` de H4) leído con `load_households_csv`. Un
`PersonDraft` sin empleo y sin estudios (o estudiante menor de
`SCHOOL_AGE_MIN`) produce un plan de actividad única `home` (válido: POP-006
no aplica porque el plan no continúa).

Puro: sin QGIS/PyQt; stdlib (csv + random + `textnorm`) y shapely solo
de forma perezosa en `aggregate_attractor_weights`.
"""

from __future__ import annotations

import bisect
import csv
import io
import math
import random
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Mapping

from . import compress
from .counts import CountsError, decode_text, detect_delimiter, reject_thousands
from .population_writer import Act, Leg, PersonPlan
from .textnorm import normalize_header as _normalize_header
from .textnorm import normalize_key

__all__ = [
    "ActivityAssignmentError",
    "ActivityAssignmentCancelled",
    "PersonDraft",
    "load_od_matrix",
    "load_households_csv",
    "assign_destinations",
    "iter_assign_destinations",
    "draw_end_times",
    "DEFAULT_CATEGORY_WEIGHTS",
    "aggregate_attractor_weights",
    "aggregate_attractor_weights_with_report",
    "DEFAULT_D0",
    "DEFAULT_TYPICALS",
    "SCHOOL_AGE_MIN",
    "WALK_MAX_M",
]

#: Distancia de decaimiento gravitatorio (§6.2): 5 km trabajo, 2 km educación.
DEFAULT_D0: dict[str, float] = {"work": 5_000.0, "education": 2_000.0}

#: Duraciones típicas por defecto (el caller pasa las del config.xml si las
#: tiene, misma lectura que `population_times._typical_durations`). Se usan
#: SOLO si el caller pasa ``typicals=None``; en ese caso el plan usa estas
#: constantes del módulo, NO valores derivados del config (docstring de
#: `assign_destinations` y `draw_end_times`).
DEFAULT_TYPICALS: dict[str, str] = {"work": "08:00:00", "education": "06:00:00"}

#: Edad escolar mínima: estudiante con ``age < 6`` no viaja (plan home único).
SCHOOL_AGE_MIN = 6

#: Umbral de caminata: si la distancia hogar→destino es MENOR que este valor
#: (2000 m), ambos legs del plan salen en modo ``"walk"``; si no, en el modo
#: param `mode` (default ``"car"``). Transporte público queda diferido hasta
#: que el flujo tenga un `transit_schedule` (documentado en
#: `assign_destinations`/`_plan_for`).
#:
#: UNIDADES: el umbral se compara en las MISMAS unidades del CRS proyectado
#: de `zone_points`/placements: CRS-001 exige metros, así que 2000 = 2 km. Un
#: CRS proyectado no métrico (p. ej. pies) distorsiona la regla walk.
WALK_MAX_M = 2000.0

#: Pesos por categoría de atractor (H3, cadena de prioridad de
#: `aggregate_attractor_weights`): se resuelven case/acentos-insensitive y las
#: categorías desconocidas caen a ``"other"`` (con nota en el reporte).
DEFAULT_CATEGORY_WEIGHTS: dict[str, float] = {
    "hospital": 3.0,
    "salud": 3.0,
    "universidad": 2.5,
    "educacion": 2.0,
    "comercio": 1.5,
    "empleo": 1.5,
    "industria": 1.5,
    "oficina": 1.5,
    "gobierno": 1.0,
    "deporte": 1.0,
    "recreacion": 1.0,
    "other": 1.0,
}

#: Propósitos ruteables y sus sinónimos en la columna `proposito` del CSV.
_PURPOSE_SYNONYMS = {
    "trabajo": "work",
    "work": "work",
    "empleo": "work",
    "educacion": "education",
    "education": "education",
    "estudio": "education",
    "estudios": "education",
}

_TRUTHY = {"yes", "true", "1"}


class ActivityAssignmentError(ValueError):
    """Error accionable de carga OD, CSV canónico o asignación."""


class ActivityAssignmentCancelled(ActivityAssignmentError):
    """`should_cancel` devolvió True durante `assign_destinations`."""


# --------------------------------------------------------------------------- #
# Contrato persona (el puente con H4 es el CSV canónico, no un import)

@dataclass(frozen=True)
class PersonDraft:
    """Persona sintética en borrador. H4 NO importa esta dataclass: el puente
    es el CSV canónico de H4 (`write_canonical_csvs`) leído aquí con
    `load_households_csv`, que produce `PersonDraft`.

    - `is_student`/`employed` deciden el propósito (ver `_purpose_of`):
      empleado → trabajo (gana sobre estudiante); si no, estudiante con
      `age` None o ≥ `SCHOOL_AGE_MIN` → educación; si no → plan de actividad
      única `home`.
    - `age` es `None` cuando no se conoce; negativa es error (se valida al
      asignar y en el loader).
    - `draft_attributes` conserva los atributos extra del CSV canónico para
      que H5 los emita tal cual en `population.xml` (§3.2: income, license,
      car_avail…).
    """
    pid: str
    age: int | None = None
    sex: str | None = None
    employed: bool = False
    is_student: bool = False
    draft_attributes: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Lectura CSV (política del repo: counts.py)


def _read_text(path: str) -> str:
    """Texto completo del archivo (UTF-8 con BOM y respaldo Latin-1).

    Envuelve EOFError (compresión truncada) y CountsError (decodificación)
    en `ActivityAssignmentError`, patrón calibration.py.
    """
    try:
        with compress.open_binary(path) as fh:
            data = fh.read()
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise ActivityAssignmentError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise ActivityAssignmentError(f"No se pudo leer {path}: {exc}") from exc
    try:
        return decode_text(data, path)
    except CountsError as exc:
        raise ActivityAssignmentError(f"{path}: {exc}") from exc


def _csv_rows(path: str, dialect: str):
    """(reader, delimiter) con dialecto 'auto' (counts.py) o explícito."""
    if dialect not in ("auto", ";", ",", "\t"):
        raise ActivityAssignmentError(
            f"{path}: dialect {dialect!r} no soportado (auto | ';' | ',' | '\\t')")
    text = _read_text(path)
    first_line = next(
        (line for line in text.splitlines()
         if line.strip() and not line.lstrip().startswith("#")), "")
    if not first_line:
        raise ActivityAssignmentError(f"{path}: el archivo está vacío")
    delimiter = detect_delimiter(first_line) if dialect == "auto" else dialect
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return reader, delimiter


def _csv_header(path: str, reader, expected: tuple[str, ...],
                delimiter: str) -> tuple[list[int], list[str]]:
    """(índices de las columnas esperadas, encabezado crudo) tras normalizar
    acentos; salta comentarios/filas vacías; error accionable si falta alguna."""
    header: list[str] | None = None
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        header = row
        break
    if header is None:
        raise ActivityAssignmentError(f"{path}: el archivo está vacío")
    normalized = [_normalize_header(cell) for cell in header]
    try:
        return [normalized.index(name) for name in expected], header
    except ValueError:
        raise ActivityAssignmentError(
            f"{path}: faltan columnas en el encabezado {header!r}; se esperaban "
            f"{', '.join(e.replace('_', ' ') for e in expected)} "
            f"(delimitador detectado {delimiter!r})") from None


def _parse_trips(raw: str, delimiter: str, where: str) -> float:
    """`viajes` a número: sin separadores de miles; coma decimal si el
    dialecto no usa coma como separador (política CSV del repo); finito y ≥ 0."""
    value = (raw or "").strip()
    if not value:
        raise ActivityAssignmentError(f"{where}: columna 'viajes' vacía")
    try:
        reject_thousands(value, delimiter, where)
    except CountsError as exc:
        raise ActivityAssignmentError(str(exc)) from exc
    if delimiter != "," and "," in value and "." not in value:
        value = value.replace(",", ".")
    try:
        trips = float(value)
    except ValueError as exc:
        raise ActivityAssignmentError(
            f"{where}: 'viajes' no numérico ({raw!r})") from exc
    if not math.isfinite(trips):
        raise ActivityAssignmentError(
            f"{where}: 'viajes' no finito ({raw!r})")
    if trips < 0:
        raise ActivityAssignmentError(f"{where}: 'viajes' negativo ({raw!r})")
    return trips


def _norm_purpose(raw: str, where: str) -> str:
    purpose = _PURPOSE_SYNONYMS.get((raw or "").strip().lower())
    if purpose is None:
        raise ActivityAssignmentError(
            f"{where}: propósito desconocido ({raw!r}); se esperaba "
            "'trabajo' o 'educacion'")
    return purpose


# --------------------------------------------------------------------------- #
# Carga OD

def load_od_matrix(path: str, *, purpose_column: str = "proposito",
                   dialect: str = "auto") -> dict[str, dict[str, dict[str, float]]]:
    """Lee la matriz OD en formato **largo** → `{propósito: {origen: {destino: viajes}}}`.

    Dialecto: ``auto`` detecta ``;``/`,`/``\\t`` como counts.py (BOM→UTF-8
    con respaldo Latin-1, coma decimal donde el separador no es la coma);
    también acepta delimitador explícito ``";"``/``","``/``"\\t"``.

    Encabezado requerido: ``zona_origen``, ``zona_destino``, ``proposito``
    (o el nombre en `purpose_column`) y ``viajes``; se normalizan acentos y
    mayúsculas. Filas malformadas → error accionable con número de línea.
    Las zonas desconocidas NO son error aquí (el loader no conoce los
    radios): `assign_destinations` las valida contra `zone_points` (§6.1,
    hasta 20 ids listados).

    Los sinónimos de propósito se canonicen a ``work``/``education``.
    """
    reader, delimiter = _csv_rows(path, dialect)
    (o_idx, d_idx, p_idx, v_idx), _hdr = _csv_header(
        path, reader, ("zonaorigen", "zonadestino",
                       _normalize_header(purpose_column), "viajes"),
        delimiter)
    matrix: dict[str, dict[str, dict[str, float]]] = {}
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        where = f"{path}: línea {reader.line_num}"
        if len(row) <= max(o_idx, d_idx, p_idx, v_idx):
            raise ActivityAssignmentError(
                f"{where}: fila incompleta ({row!r}); se esperaban "
                f"{max(o_idx, d_idx, p_idx, v_idx) + 1} columnas")
        origin = row[o_idx].strip()
        dest = row[d_idx].strip()
        if not origin or not dest:
            raise ActivityAssignmentError(
                f"{where}: zona_origen o zona_destino vacía en {row!r}")
        purpose = _norm_purpose(row[p_idx], where)
        trips = _parse_trips(row[v_idx], delimiter, where)
        zone_row = matrix.setdefault(purpose, {}).setdefault(origin, {})
        zone_row[dest] = zone_row.get(dest, 0.0) + trips
    return matrix


# --------------------------------------------------------------------------- #
# CSV canónico (puente con H4)

def _parse_age(raw: str, where: str) -> int | None:
    """"age" del CSV canónico: vacío → None; entero estricto; negativo → error."""
    value = (raw or "").strip()
    if not value:
        return None
    try:
        age = int(value)
    except ValueError:
        raise ActivityAssignmentError(
            f"{where}: 'age' no es un entero ({raw!r})") from None
    if age < 0:
        raise ActivityAssignmentError(f"{where}: 'age' negativo ({raw!r})")
    return age


def _parse_flag(raw: str) -> bool:
    """Atributo booleano del CSV canónico: "yes"/"true"/"1" → True."""
    return (raw or "").strip().lower() in _TRUTHY


def load_households_csv(hh_csv: str, persons_csv: str, *,
                        dialect: str = "auto") -> dict[str, list[PersonDraft]]:
    """Puente H4→H3: lee el CSV canónico de `population_synth.write_canonical_csvs`.

    Formato esperado (H4, §1 del diseño):

    - `synthetic_households.csv`: ``household_id;zone_id;size;<atributos...>``
    - `synthetic_persons.csv`: ``person_id;household_id;age;sex;<atributos...>``

    Convenciones documentadas para derivar `PersonDraft`:

    - ``age``: entero estricto (vacío → ``None``; no entero o negativo → error
      accionable con número de línea).
    - ``employed`` = True si el atributo está en ``{"yes","true","1"}``;
      ``is_student`` igual con su columna.
    - ``sex``: passthrough (vacío → ``None``).
    - TODOS los atributos extra de la fila de personas (age, sex, employed,
      is_student incluidos, tal como venían) se guardan en
      ``PersonDraft.draft_attributes`` para que H5 los emita en
      population.xml. Los atributos del CSV de hogares no se reparten a las
      personas (el canónico de H4 los lleva a nivel persona).

    Devuelve ``{household_id: [PersonDraft, ...]}`` (hogares sin personas
    salen con lista vacía; persona con `household_id` inexistente o
    `person_id` duplicado → error accionable).
    """
    hh_reader, hh_delim = _csv_rows(hh_csv, dialect)
    (hh_id, _hz, _hs), _hh_header = _csv_header(
        hh_csv, hh_reader, ("householdid", "zoneid", "size"), hh_delim)
    households: dict[str, list[PersonDraft]] = {}
    for row in hh_reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        if len(row) <= hh_id:
            raise ActivityAssignmentError(
                f"{hh_csv}: línea {hh_reader.line_num}: fila incompleta "
                f"({row!r})")
        hh_id_value = row[hh_id].strip()
        if not hh_id_value:
            raise ActivityAssignmentError(
                f"{hh_csv}: línea {hh_reader.line_num}: household_id vacío")
        households.setdefault(hh_id_value, [])

    p_reader, p_delim = _csv_rows(persons_csv, dialect)
    (p_id, p_hh), header = _csv_header(persons_csv, p_reader,
                                       ("personid", "householdid"), p_delim)
    norm_header = [_normalize_header(c) for c in header]
    age_idx = norm_header.index("age") if "age" in norm_header else None
    sex_idx = norm_header.index("sex") if "sex" in norm_header else None
    # Columnas canónicas booleanas: búsqueda case-insensitive (misma
    # normalización que age/sex), conservando en `draft_attributes` los
    # nombres crudos del encabezado.
    employed_idx = (
        norm_header.index("employed") if "employed" in norm_header else None)
    student_idx = (
        norm_header.index("isstudent") if "isstudent" in norm_header else None)
    fixed = {p_id, p_hh}
    if age_idx is not None:
        fixed.add(age_idx)
    if sex_idx is not None:
        fixed.add(sex_idx)
    extra = [(i, header[i]) for i in range(len(header)) if i not in fixed]

    seen_pids: set[str] = set()
    for row in p_reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        where = f"{persons_csv}: línea {p_reader.line_num}"
        if len(row) <= max(p_id, p_hh):
            raise ActivityAssignmentError(
                f"{where}: fila incompleta ({row!r})")
        pid = row[p_id].strip()
        hh_ref = row[p_hh].strip()
        if not pid or not hh_ref:
            raise ActivityAssignmentError(f"{where}: person_id/household_id vacío")
        if hh_ref not in households:
            raise ActivityAssignmentError(
                f"{where}: persona '{pid}' refiere al hogar '{hh_ref}' que no "
                f"está en {hh_csv}")
        if pid in seen_pids:
            raise ActivityAssignmentError(f"{where}: person_id duplicado '{pid}'")
        seen_pids.add(pid)
        age = _parse_age(row[age_idx], where) if age_idx is not None else None
        sex = row[sex_idx].strip() or None if sex_idx is not None else None
        draft_attributes = {
            header[i]: row[i].strip() if i < len(row) else "" for i, _ in extra}
        employed_raw = (
            row[employed_idx]
            if employed_idx is not None and employed_idx < len(row) else "")
        student_raw = (
            row[student_idx]
            if student_idx is not None and student_idx < len(row) else "")
        households[hh_ref].append(PersonDraft(
            pid=pid, age=age, sex=sex,
            employed=_parse_flag(employed_raw),
            is_student=_parse_flag(student_raw),
            draft_attributes=draft_attributes))
    return households


# --------------------------------------------------------------------------- #
# Fallback gravitario

def _emit_progress(progress, pct: int) -> None:
    """Emite progreso porcentual si hay callback; un callback roto no frena."""
    if progress is None:
        return
    try:
        progress(int(pct))
    except Exception:  # noqa: BLE001 - el progreso nunca frena nada
        pass


def _d0_for(purpose: str, d0: float | Mapping[str, float] | None) -> float:
    if d0 is None:
        value = DEFAULT_D0.get(purpose, DEFAULT_D0["work"])
    elif isinstance(d0, Mapping):
        value = float(d0.get(purpose, DEFAULT_D0.get(purpose, 5_000.0)))
    else:
        value = float(d0)
    if not math.isfinite(value) or value <= 0:
        raise ActivityAssignmentError(
            f"d0 inválido ({value!r}): debe ser una distancia > 0 en metros")
    return value


def _gravity_zones(origin: str, purpose: str, *,
                   zones: Iterable[str], attractors: Mapping[str, float] | None,
                   zone_points: Mapping[str, tuple[float, float]],
                   d0_m: float) -> list[tuple[str, float]]:
    """Pesos `A_j × exp(-d/d0)` sobre las zonas candidatas (sin la origen).

    `attractors` es `{zona: atractor}` (población por defecto): una zona sin
    entrada pesa 0. Si TODOS los atractores son ≤ 0 → pesos uniformes. Zonas
    sin punto en `zone_points` se excluyen (no hay distancia). Un atractor
    no finito (NaN/Inf) es error accionable: se valida aquí, ANTES de
    consumir RNG, para que el camino cacheado y el de referencia fallen
    igual con pesos inválidos.
    """
    candidates = [z for z in zones if z != origin and z in zone_points]
    if not candidates:
        return []
    if attractors is None:
        weights = [1.0] * len(candidates)
        return list(zip(candidates, weights))
    attractions = []
    for z in candidates:
        a = float(attractors.get(z, 0.0) or 0.0)
        if not math.isfinite(a):
            raise ActivityAssignmentError(
                f"atractor no finito ({a!r}) para la zona '{z}': revisá los "
                "pesos de atractores (deben ser números finitos).")
        attractions.append(a)
    if all(a <= 0.0 for a in attractions):
        weights = [1.0] * len(candidates)
    else:
        ox, oy = zone_points[origin]
        weights = []
        for zone, a in zip(candidates, attractions):
            if a <= 0.0:
                weights.append(0.0)
                continue
            zx, zy = zone_points[zone]
            dist = math.hypot(zx - ox, zy - oy)
            weights.append(a * math.exp(-dist / d0_m))
    return list(zip(candidates, weights))


def _choose(weighted: list[tuple[str, float]], rng: random.Random | None) -> str:
    """Elección ponderada: argmax con rng=None (determinista, empate → id
    menor); sorteo ponderado con rng (cumulative, reproducible si está
    sembrado)."""
    if rng is None:
        return min(weighted, key=lambda zc: (-zc[1], zc[0]))[0]
    total = sum(w for _, w in weighted)
    if total <= 0.0:
        return min(z for z, _ in weighted)
    pick = rng.random() * total
    for zone, weight in weighted:
        pick -= weight
        if pick <= 0.0:
            return zone
    return weighted[-1][0]


class GravityPlan:
    """Pesos gravitatorios YA calculados para una clave
    ``(origen, propósito, d0_m)`` (caché local de `assign_destinations`).

    - ``zones``: candidatos con peso > 0 (``zone_list`` ordenada, filtro
      ``w > 0``) o, si no hay ninguno (``all_zero=True``), la lista completa
      con pesos 0 — el fallback ``positive or weighted`` de
      `_destination`/`_choose`.
    - ``cumsum``: suma acumulada con aritmética float corriente (``acc += w``
      en el orden del bucle de `_choose`; no usa la suma compensada de
      ``sum()`` de Python ≥ 3.12).
    - ``total``: ``sum(w for _, w in effective)``, la misma expresión que
      `_choose` (de ahí sale ``rng.random() * total``).
    - ``argmax``: zona para ``rng=None`` con la regla de `_choose`
      ``min(weighted, key=lambda zc: (-zc[1], zc[0]))``.
    - ``all_zero``: sin pesos positivos ⇒ lista completa con pesos 0,
      ``total == 0`` y SIN consumo de rng.

    Los pesos individuales NO se guardan: tras construir ``cumsum``/``total``
    (y decidir ``argmax``) ninguna ruta los vuelve a leer.
    """

    __slots__ = ("zones", "cumsum", "total", "argmax", "all_zero")

    def __init__(self, zones, cumsum, total, argmax, all_zero):
        self.zones = zones
        self.cumsum = cumsum
        self.total = total
        self.argmax = argmax
        self.all_zero = all_zero


class GravityCache:
    """Caché LOCAL de una llamada a `assign_destinations` (no API pública).

    `_destination` la consulta por ``(origen, propósito, d0_m)``: así
    `_gravity_zones` se calcula UNA vez por clave y no una vez por persona
    (el run real tiene miles de personas por radio). Es local a la llamada
    a propósito: `attractors`, `zone_points` y `zone_list` se leen una sola
    vez por clave; mutar esas estructuras a mitad de `assign_destinations`
    no está soportado (el pipeline construye insumos nuevos y no las muta).
    """

    __slots__ = ("_attractors", "_zone_points", "_zone_list", "_plans")

    def __init__(self, *, attractors, zone_points, zone_list):
        self._attractors = attractors
        self._zone_points = zone_points
        self._zone_list = zone_list
        self._plans: dict[tuple[str, str, float], GravityPlan] = {}

    def plan(self, origin: str, purpose: str, d0_m: float) -> GravityPlan:
        key = (origin, purpose, d0_m)
        plan = self._plans.get(key)
        if plan is None:
            plan = _build_gravity_plan(
                origin, purpose, d0_m, attractors=self._attractors,
                zone_points=self._zone_points, zone_list=self._zone_list)
            self._plans[key] = plan
        return plan


def _build_gravity_plan(origin: str, purpose: str, d0_m: float, *,
                        attractors, zone_points, zone_list) -> GravityPlan:
    """`_gravity_zones` + metadatos de selección, una vez por clave."""
    weighted = _gravity_zones(
        origin, purpose, zones=zone_list, attractors=attractors,
        zone_points=zone_points, d0_m=d0_m)
    if not weighted:
        return GravityPlan((), (), 0.0, None, True)
    positive = [(z, w) for z, w in weighted if w > 0.0]
    all_zero = not positive
    effective = weighted if all_zero else positive
    zones = tuple(z for z, _ in effective)
    cumsum = []
    acc = 0.0
    for _, weight in effective:     # aritmética float corriente, mismo orden
        acc += weight
        cumsum.append(acc)
    total = sum(w for _, w in effective)
    argmax = min(effective, key=lambda zc: (-zc[1], zc[0]))[0]
    return GravityPlan(zones, tuple(cumsum), total, argmax, all_zero)


def _pick_gravity(plan: GravityPlan, rng: random.Random | None) -> str | None:
    """Selección desde un `GravityPlan` con la MISMA regla que `_choose`.

    - ``rng is None`` → ``plan.argmax`` (argmax cacheado, empate → id menor).
    - ``rng`` y ``total > 0`` → UNA llamada ``rng.random() * total`` y
      `bisect_left` sobre la ``cumsum`` cacheada: primer índice con
      ``cumsum[i] >= p`` (si ``p`` supera la acumulada, la última zona, igual
      que el fallback del bucle de `_choose`).
    - ``all_zero``/``total <= 0`` → `argmax` SIN consumir rng (hoy `_choose`
      devuelve la zona de id menor antes de sortear).

    Equivalencia: el bucle de `_choose` resta pesos uno a uno
    (``pick -= w; pick <= 0``) mientras que aquí se compara contra la suma
    acumulada; ambos redondean en float, así que solo pueden diferir en un
    ulp cuando ``p`` cae EXACTAMENTE en la frontera de una acumulada.
    Probabilidad despreciable; la distribución y la secuencia de consumos de
    rng (una llamada por persona con destino gravitatorio y total > 0) son
    idénticas.
    """
    if not plan.zones:
        return None
    if rng is None or plan.all_zero or plan.total <= 0.0:
        return plan.argmax
    p = rng.random() * plan.total
    idx = bisect.bisect_left(plan.cumsum, p)
    if idx >= len(plan.zones):      # p > cumsum[-1] (redondeo de la suma)
        return plan.zones[-1]
    return plan.zones[idx]


def _od_destination(od_row: Mapping[str, float], *,
                    zone_points: Mapping[str, tuple[float, float]],
                    rng: random.Random | None) -> str | None:
    """Destino desde la fila OD del propósito; filas con viaje 0 no cuentan
    (las zonas desconocidas ya fueron rechazadas en `assign_destinations`)."""
    weighted = [(z, w) for z, w in od_row.items() if w > 0]
    if not weighted:
        return None
    return _choose(weighted, rng)


def _validate_od_zones(od, zone_points) -> None:
    """§6.1: zonas OD que no matchean `zone_points` → error accionable que
    lista hasta 20 ids no encontrados (nunca se ignora en silencio)."""
    unknown: set[str] = set()
    for purpose_zones in od.values():
        for origin, dest_row in purpose_zones.items():
            if origin not in zone_points:
                unknown.add(origin)
            unknown.update(z for z in dest_row if z not in zone_points)
    if unknown:
        listed = sorted(unknown)[:20]
        raise ActivityAssignmentError(
            f"zonas OD sin correspondencia en zone_points "
            f"({len(unknown)}): {', '.join(listed)}"
            f"{'…' if len(unknown) > 20 else ''}")


# --------------------------------------------------------------------------- #
# endTimes

def _parse_clock(text: str) -> int:
    """'HH:MM:SS' (o 'HH:MM') a segundos del día."""
    parts = text.strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ActivityAssignmentError(
            f"hora inválida ({text!r}); se esperaba 'HH:MM:SS'")
    h, m = int(parts[0]), int(parts[1])
    s = int(parts[2]) if len(parts) == 3 else 0
    return h * 3600 + m * 60 + s


def _fmt_clock(seconds: int) -> str:
    """Segundos desde medianoche → ``HH:MM:SS`` SIN envolver módulo 24.

    Decisión documentada: un fin de actividad que cruza medianoche
    (``departure + duration >= 24:00:00``) se emite tal cual (p. ej.
    ``24:00:00`` o ``27:30:00``) porque MATSim admite horas ≥ 24 en los
    ``end_time``; envolverlo a ``00:00:00``/``03:30:00`` haría que el plan
    pareciera terminar antes de salir del hogar. La salida del hogar sigue
    acotada a la mañana (<= 11:00), así que el orden temporal se conserva.
    """
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


#: Picos de salida al trabajo (§6.3): mezcla de dos normales 07:30 / 08:15.
_WORK_PEAKS = ((7 * 3600 + 30 * 60, 20 * 60, 0.5),
               (8 * 3600 + 15 * 60, 25 * 60, 0.5))
#: Salida a educación: más temprano (§6.3).
_EDU_PEAKS = ((7 * 3600 + 15 * 60, 15 * 60, 1.0),)
#: Ventanas razonables de salida del hogar.
_DEPARTURE_BOUNDS = {"work": (5 * 3600, 11 * 3600),
                     "education": (5 * 3600, 10 * 3600)}


def draw_end_times(purpose: str, typicals: Mapping[str, str] | None = None,
                   rng: random.Random | None = None,
                   *, dep_time: str | None = None) -> tuple[str, str]:
    """`(end_time de la actividad, end_time del hogar — la hora de salida)`.

    Salida del hogar: distribución paramétrica con picos 07:30/08:15 para
    trabajo (educación antes). Con `rng=None` sale EXACTAMENTE en el primer
    pico (07:30 trabajo / 07:15 educación): determinista, sin azar.

    Duración: `typicals[purpose]`. ATENCIÓN: si el caller pasa
    ``typicals=None`` se usan las constantes ``DEFAULT_TYPICALS`` del módulo
    (NO valores derivados del config.xml); pasar los `typicalDuration`
    reales del config (misma lectura que `population_times._typical_durations`)
    es responsabilidad del caller.

    Horas: el ``end_time`` de la actividad puede llegar a ``24:00:00`` o más
    si salida + duración cruza medianoche; se emite sin envolver (MATSim lo
    admite; ver `_fmt_clock`).
    """
    duration = _parse_clock((typicals or DEFAULT_TYPICALS).get(
        purpose, DEFAULT_TYPICALS.get(purpose, "08:00:00")))
    if dep_time is not None:
        departure = _parse_clock(dep_time)
    elif rng is not None:
        peaks = _EDU_PEAKS if purpose == "education" else _WORK_PEAKS
        r = rng.random()
        acc = 0.0
        peak = peaks[-1]
        for mean, sigma, share in peaks:
            acc += share
            if r <= acc:
                peak = (mean, sigma, share)
                break
        departure = int(round(rng.gauss(peak[0], peak[1])))
        lo, hi = _DEPARTURE_BOUNDS.get(purpose, (5 * 3600, 11 * 3600))
        departure = max(lo, min(hi, departure))
    else:
        peaks = _EDU_PEAKS if purpose == "education" else _WORK_PEAKS
        departure = peaks[0][0]
    return _fmt_clock(departure + duration), _fmt_clock(departure)


# --------------------------------------------------------------------------- #
# Asignación

def assign_destinations(
    placements: Iterable,
    households: Mapping[str, Iterable[PersonDraft]],
    *,
    purposes: Iterable[str] = ("work", "education"),
    od: Mapping[str, Mapping[str, Mapping[str, float]]] | None = None,
    attractors: Mapping[str, float] | None = None,
    zone_points: Mapping[str, tuple[float, float]] | None = None,
    rng: random.Random | None = None,
    d0: float | Mapping[str, float] | None = None,
    mode: str = "car",
    typicals: Mapping[str, str] | None = None,
    walk_threshold_m: float | None = None,
    should_cancel=None,
    progress=None,
) -> list[PersonPlan]:
    """Hogares ubicados + borradores de personas → `PersonPlan` listos para H1.

    - `placements`: `HouseholdPlace` de `building_localization` (H2); cada
      `household_id` debe tener entrada en `households` y viceversa, y su
      `zone_id` debe estar en `zone_points`.
    - `households`: `{household_id: [PersonDraft, ...]}` — producirlos desde
      el CSV canónico de H4 con `load_households_csv`.
    - `purposes`: propósitos ruteables (default trabajo+educación); una
      persona sin ninguno (o estudiante < `SCHOOL_AGE_MIN`) → plan de
      actividad única `home` (POP-006 no aplica: el plan no continúa).
    - `od`: salida de `load_od_matrix`; para un propósito, si la zona origen
      tiene fila OD se elige destino desde ella; si no (o sin OD), **modelo
      gravitatorio** `T_ij ∝ A_j × exp(-d/d0)` con `attractors` (población
      por defecto) y `d0` (default 5 km trabajo / 2 km educación, > 0).
    - `zone_points`: `{zone_id: (x, y)}` punto representativo de cada zona;
      obligatorio (el destino necesita coordenada). Las zonas de placements
      y OD se validan aquí (error accionable con hasta 20 ids, §6.1).
    - `rng`: None → todo determinista (destino argmax, salidas en pico);
      `random.Random(seed)` → reproducible con azar. La secuencia de
      consumos de rng es la de siempre: 1 llamada de `_choose` por persona
      con destino gravitatorio y total > 0, 0 si total <= 0, y después el
      sorteo de `draw_end_times`.
    - El camino gravitatorio cachea sus planes por
      ``(origen, propósito, d0_m)`` DENTRO de esta llamada (`GravityCache`):
      las elecciones y consumos de rng son idénticos a recalcular
      `_gravity_zones` por persona; `attractors`/`zone_points` se leen una
      vez por clave y no se soportan mutaciones a mitad de la llamada.
    - `typicals`: `{"work": "08:00:00", "education": "06:00:00"}` del config.
      Si es ``None`` se usan las constantes ``DEFAULT_TYPICALS`` del módulo
      (no silenciosamente "del config": quien llama sin `typicals` sabe que
      son los defaults del módulo).

    Atributos de la persona (§3.2): ``householdId`` (no ``household_id``),
    ``subpopulation`` = "person" por defecto, ``age``/``sex`` cuando
    existen (``age`` 0 se emite; negativa es error) y los
    ``draft_attributes`` del `PersonDraft` pasan tal cual. El destino se
    ubica en `zone_points[zona]` (punto del radio); la mejora con POIs de
    empleo y la tabla de equivalencia ENODAR quedan diferidas (§6.1,
    documentado en el docstring del módulo). Legs con `dep_time` = end_time
    previo y sin `trav_time`.

    - ``mode``: modo de ambos legs cuando la distancia hogar→destino NO es
      menor que ``walk_threshold_m`` (default ``"car"``). Transporte público
      queda diferido hasta que el flujo tenga un `transit_schedule`.
    - ``walk_threshold_m``: umbral en metros; ``None`` → `WALK_MAX_M`
      (2000 m). Si ``hypot(dx - px, dy - py) < umbral``, ambos legs usan
      ``"walk"`` (mismo modo en ida y vuelta). La distancia se compara en las
      unidades del CRS proyectado de `zone_points`/placements: CRS-001 exige
      metros; un CRS proyectado no métrico (p. ej. pies) distorsiona la regla
      walk.
    - ``should_cancel``: callable opcional (``() -> bool``) consultado por
      hogar antes de procesarlo; si devuelve True se levanta
      `ActivityAssignmentCancelled` sin emitir planes parciales. Con
      ``None`` (default) el comportamiento es idéntico al histórico. El
      chequeo no consume RNG ni cambia el orden de cómputo: con un callable
      que siempre devuelve False, planes y estado del RNG son idénticos a
      pasar ``None``.

    - ``progress``: callable opcional ``(pct: int) -> None`` con porcentaje
      0..100 compatible con ``QgsTask.setProgress``; se invoca por hogar
      procesado (aprox. cada 1 % de hogares) sin consumir RNG ni cambiar el
      orden de salida. Cualquier excepción del callback se ignora.
    """
    return list(iter_assign_destinations(
        placements, households, purposes=purposes, od=od,
        attractors=attractors, zone_points=zone_points, rng=rng, d0=d0,
        mode=mode, typicals=typicals,
        walk_threshold_m=walk_threshold_m, should_cancel=should_cancel,
        progress=progress))


def iter_assign_destinations(
    placements: Iterable,
    households: Mapping[str, Iterable[PersonDraft]],
    *,
    purposes: Iterable[str] = ("work", "education"),
    od: Mapping[str, Mapping[str, Mapping[str, float]]] | None = None,
    attractors: Mapping[str, float] | None = None,
    zone_points: Mapping[str, tuple[float, float]] | None = None,
    rng: random.Random | None = None,
    d0: float | Mapping[str, float] | None = None,
    mode: str = "car",
    typicals: Mapping[str, str] | None = None,
    walk_threshold_m: float | None = None,
    should_cancel=None,
    progress=None,
) -> Iterator[PersonPlan]:
    """Versión generadora de `assign_destinations` (mismo contrato y orden).

    Itera ``sorted(places)`` y, dentro de cada hogar, las personas en el
    orden de ``households[hid]`` — exactamente la secuencia de
    `assign_destinations`, por lo que la salida, el consumo de ``rng`` y el
    orden de los planes son idénticos; permite escribir en streaming con
    `population_writer.write_population` sin materializar todos los planes.
    """
    if zone_points is None:
        raise ActivityAssignmentError(
            "assign_destinations requiere zone_points: {zone_id: (x, y)} del "
            "punto representativo de cada radio")
    walk_limit = WALK_MAX_M if walk_threshold_m is None \
        else float(walk_threshold_m)
    od = od or {}
    purpose_set = [p for p in purposes]
    zone_list = sorted(zone_points)
    _validate_od_zones(od, zone_points)

    places: dict[str, tuple[float, float, str]] = {}
    unknown_zones: list[str] = []
    for place in placements:
        hid = place.household_id
        if hid in places:
            raise ActivityAssignmentError(
                f"hogar '{hid}' duplicado en placements")
        if place.zone_id not in zone_points:
            unknown_zones.append(f"{hid}→{place.zone_id}")
        places[hid] = (place.x, place.y, place.zone_id)
    if unknown_zones:
        listed = unknown_zones[:20]
        raise ActivityAssignmentError(
            f"zonas de placements sin correspondencia en zone_points "
            f"({len(unknown_zones)}): {', '.join(listed)}"
            f"{'…' if len(unknown_zones) > 20 else ''}")
    missing_placements = sorted(set(households) - set(places))
    if missing_placements:
        raise ActivityAssignmentError(
            f"hogares sin ubicación (H2): {', '.join(missing_placements[:20])}"
            f"{'…' if len(missing_placements) > 20 else ''}")
    missing_households = sorted(set(places) - set(households))
    if missing_households:
        raise ActivityAssignmentError(
            f"placements sin personas (H4): {', '.join(missing_households[:20])}"
            f"{'…' if len(missing_households) > 20 else ''}")

    gravity_cache = GravityCache(
        attractors=attractors, zone_points=zone_points, zone_list=zone_list)
    total = len(places)
    step = max(1, total // 100) if total else 1
    _emit_progress(progress, 0)
    done = 0
    for hid in sorted(places):
        if should_cancel is not None and should_cancel():
            raise ActivityAssignmentCancelled(
                "asignación de destinos cancelada")
        px, py, origin = places[hid]
        for person in households[hid]:
            if person.age is not None and person.age < 0:
                raise ActivityAssignmentError(
                    f"persona '{person.pid}': age negativo ({person.age})")
            yield _plan_for(
                person, hid, px, py, origin,
                purpose_set, od, attractors, zone_points, zone_list,
                rng, d0, mode, typicals, walk_limit,
                gravity_cache=gravity_cache)
        done += 1
        if done == total or done % step == 0:
            _emit_progress(
                progress, int(done * 100 / total) if total else 100)


def _plan_for(person: PersonDraft, hid: str, px: float, py: float,
              origin: str, purpose_set: list[str],
              od, attractors, zone_points, zone_list,
              rng, d0, mode, typicals,
              walk_threshold_m: float,
              gravity_cache: GravityCache | None = None) -> PersonPlan:
    """Plan de UNA persona. La actividad destino y el modo de los dos legs
    dependen de la distancia hogar→destino (en unidades del CRS proyectado:
    CRS-001 exige metros; un CRS proyectado no métrico como pies distorsiona
    la regla): ``dist < walk_threshold_m`` → ``"walk"``; si no → ``mode``
    (default ``"car"``; pt diferido hasta que el flujo tenga
    `transit_schedule`). Ambos legs usan el mismo modo."""
    attributes = dict(person.draft_attributes)
    attributes["householdId"] = hid
    attributes.setdefault("subpopulation", "person")
    if person.sex:
        attributes["sex"] = person.sex
    if person.age is not None:      # age 0 se emite; negativa se rechaza antes
        attributes["age"] = str(person.age)

    purpose = _purpose_of(person, purpose_set)
    if purpose is None:
        return PersonPlan(pid=person.pid, attributes=attributes, plan=[
            Act(type="home", x=px, y=py)])

    dest = _destination(origin, purpose, od, attractors, zone_points,
                        zone_list, rng, d0, gravity_cache=gravity_cache)
    if dest is None:
        raise ActivityAssignmentError(
            f"persona '{person.pid}' ({purpose}): ninguna zona destino "
            f"disponible desde '{origin}' (¿solo hay una zona en "
            "zone_points?)")
    dx, dy = zone_points[dest]

    leg_mode = (
        "walk"
        if math.hypot(dx - px, dy - py) < walk_threshold_m
        else mode)
    d_work, dep_home = draw_end_times(purpose, typicals, rng)
    return PersonPlan(pid=person.pid, attributes=attributes, plan=[
        Act(type="home", x=px, y=py, end_time=dep_home),
        Leg(mode=leg_mode, dep_time=dep_home),
        Act(type=purpose, x=dx, y=dy, end_time=d_work),
        Leg(mode=leg_mode, dep_time=d_work),
        Act(type="home", x=px, y=py)])


def _purpose_of(person: PersonDraft, purpose_set: list[str]) -> str | None:
    """Propósito de la persona (regla documentada): empleado → ``work``
    (gana sobre estudiante: quien trabaja y estudia viaja a trabajar); si
    no, estudiante con ``age`` None o ≥ ``SCHOOL_AGE_MIN`` → ``education``;
    si no → ``None`` (plan de actividad única home)."""
    if person.employed and "work" in purpose_set:
        return "work"
    if (person.is_student
            and (person.age is None or person.age >= SCHOOL_AGE_MIN)
            and "education" in purpose_set):
        return "education"
    return None


def _destination(origin: str, purpose: str, od, attractors,
                 zone_points, zone_list, rng, d0,
                 gravity_cache: GravityCache | None = None) -> str | None:
    """Destino: fila OD de la zona si existe; si no, gravedad determinista.

    Con `gravity_cache` (lo pasa `assign_destinations`) los pesos
    gravitatorios salen del caché local por ``(origen, propósito, d0_m)``;
    sin él (camino de referencia/tests) se recalcula ``_gravity_zones`` y se
    elige con ``_choose``. Ambos caminos dan el mismo destino y consumen rng
    igual (ver `_pick_gravity`).
    """
    od_row = od.get(purpose, {}).get(origin)
    if od_row:
        dest = _od_destination(od_row, zone_points=zone_points, rng=rng)
        if dest is not None:
            return dest
    d0_m = _d0_for(purpose, d0)
    if gravity_cache is not None:
        return _pick_gravity(
            gravity_cache.plan(origin, purpose, d0_m), rng)
    weighted = _gravity_zones(
        origin, purpose, zones=zone_list, attractors=attractors,
        zone_points=zone_points, d0_m=d0_m)
    if not weighted:
        return None
    positive = [(z, w) for z, w in weighted if w > 0]
    return _choose(positive or weighted, rng)


# --------------------------------------------------------------------------- #
# Capa de atractores (H3): features → pesos agregados por zona

def _shapely_for_attractors():
    """Import perezoso de shapely (patrón H2/H2b)."""
    try:
        import shapely
    except ImportError as exc:  # pragma: no cover - entorno sin extra geo
        raise ActivityAssignmentError(
            "aggregate_attractor_weights requiere 'shapely' (extra 'geo'): "
            "instalá el extra o cargá la capa de atractores desde QGIS.") from exc
    return shapely


def _fold_category(value) -> str:
    """Categoría comparable: minúsculas, sin acentos y sin espacios extremos."""
    return normalize_key(value)


def _attractor_zone(geometry, zones, sp) -> str | None:
    """Zona que contiene al atractor: puntos → `covers`; polígonos → mayor
    intersección positiva. Empates resueltos por zone_id ascendente."""
    if geometry.is_empty:
        return None
    geom_type = geometry.geom_type
    if geom_type in ("Point", "MultiPoint"):
        point = geometry if geom_type == "Point" \
            else geometry.representative_point()
        for zone_id in sorted(zones):
            zone_geom = zones[zone_id]
            if zone_geom is None:
                continue
            try:
                if zone_geom.covers(point):
                    return zone_id
            except Exception:  # noqa: BLE001 - geometría singular: probar contains
                try:
                    if zone_geom.contains(point):
                        return zone_id
                except Exception:  # noqa: BLE001
                    continue
        return None
    if geom_type in ("Polygon", "MultiPolygon"):
        best_zone = None
        best_area = 0.0
        for zone_id in sorted(zones):
            zone_geom = zones[zone_id]
            if zone_geom is None:
                continue
            try:
                overlap = float(sp.area(geometry.intersection(zone_geom)))
            except Exception:  # noqa: BLE001 - zona inválida: se ignora
                continue
            if overlap > best_area:
                best_area = overlap
                best_zone = zone_id
        return best_zone
    return None


def _build_attractor_zone_index(zones, sp):
    """``(zone_ids, zone_geoms, STRtree)`` o ``None`` si no hay shapely 2.

    `zone_ids` va en orden ascendente y `zone_geoms[i]` es el polígono de
    `zone_ids[i]` (se excluyen zonas con geometría None). Import perezoso de
    `shapely.strtree`; shapely sin STRtree o un fallo al construirlo devuelve
    ``None`` y el llamador usa `_attractor_zone` (escaneo lineal).
    """
    try:
        from shapely.strtree import STRtree
    except Exception:  # noqa: BLE001 - shapely < 2 o sin submódulo strtree
        return None
    ids = sorted(z for z, geom in zones.items() if geom is not None)
    if not ids:
        return None
    geoms = [zones[z] for z in ids]
    try:
        tree = STRtree(geoms)
    except Exception:  # noqa: BLE001 - se cae al escaneo lineal
        return None
    return ids, geoms, tree


def _attractor_zone_indexed(geometry, zones, sp, index) -> str | None:
    """`_attractor_zone` con candidatos del STRtree y verificación EXACTA.

    La regla es idéntica a la lineal: puntos → `covers`/`contains`; polígonos
    → mayor intersección con área > 0 (tangencia = fuera). Los candidatos del
    árbol se evalúan en orden de ``zone_id`` ascendente, así los empates
    siguen resolviéndose por el menor id. Si el árbol falla al consultar, se
    cae al escaneo lineal completo.
    """
    ids, geoms, tree = index
    if geometry.is_empty:
        return None
    geom_type = geometry.geom_type
    if geom_type in ("Point", "MultiPoint"):
        point = geometry if geom_type == "Point" \
            else geometry.representative_point()
        try:
            raw = tree.query(point, predicate="intersects")
        except Exception:  # noqa: BLE001 - consulta fallida: camino lineal
            return _attractor_zone(geometry, zones, sp)
        hits = raw.tolist() if hasattr(raw, "tolist") else list(raw)
        if hits and isinstance(hits[0], (list, tuple)):
            hits = hits[1] if len(hits) > 1 else []
        for idx in sorted(int(i) for i in hits):
            zone_id = ids[idx]
            zone_geom = geoms[idx]
            try:
                if zone_geom.covers(point):
                    return zone_id
            except Exception:  # noqa: BLE001 - probar contains
                try:
                    if zone_geom.contains(point):
                        return zone_id
                except Exception:  # noqa: BLE001
                    continue
        return None
    if geom_type in ("Polygon", "MultiPolygon"):
        try:
            raw = tree.query(geometry, predicate="intersects")
        except Exception:  # noqa: BLE001 - consulta fallida: camino lineal
            return _attractor_zone(geometry, zones, sp)
        hits = raw.tolist() if hasattr(raw, "tolist") else list(raw)
        if hits and isinstance(hits[0], (list, tuple)):
            hits = hits[1] if len(hits) > 1 else []
        best_zone = None
        best_area = 0.0
        for idx in sorted(int(i) for i in hits):
            zone_id = ids[idx]
            zone_geom = geoms[idx]
            try:
                overlap = float(sp.area(geometry.intersection(zone_geom)))
            except Exception:  # noqa: BLE001 - zona inválida: se ignora
                continue
            if overlap > best_area:
                best_area = overlap
                best_zone = zone_id
        return best_zone
    return None


def _attractor_weight(feature, geometry, sp):
    """Peso de UNA feature y su fuente, con la cadena de prioridad documentada:

    1. ``capacity`` mapeada y float > 0 → peso = capacity.
    2. polígono sin capacity válida → peso = área × factor de categoría.
    3. resto (puntos sin capacity, polígonos sin área > 0) → peso = factor.
    """
    raw_category = feature.get("category")
    category = _fold_category(raw_category)
    unknown = bool(category) and category not in DEFAULT_CATEGORY_WEIGHTS
    if not category or unknown:
        category = "other"
    factor = DEFAULT_CATEGORY_WEIGHTS[category]

    raw_capacity = feature.get("capacity")
    if raw_capacity is not None and raw_capacity != "":
        try:
            capacity = float(raw_capacity)
        except (TypeError, ValueError):
            capacity = None
        if capacity is not None and math.isfinite(capacity) and capacity > 0:
            return capacity, "capacity", unknown

    if geometry.geom_type in ("Polygon", "MultiPolygon"):
        area = None
        raw_area = feature.get("area_m2")
        if raw_area is not None and raw_area != "":
            try:
                candidate = float(raw_area)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and math.isfinite(candidate) \
                    and candidate > 0:
                area = candidate
        if area is None:
            try:
                candidate = float(sp.area(geometry))
            except Exception:  # noqa: BLE001 - geometría inválida
                candidate = 0.0
            if math.isfinite(candidate) and candidate > 0:
                area = candidate
        if area is not None:
            return area * factor, "area", unknown

    return factor, "category", unknown


def _aggregate_attractor_weights(attractor_features, zones):
    """Implementación común: devuelve ``(weights, notes, stats)``."""
    sp = _shapely_for_attractors()
    zones = dict(zones or {})
    zone_index = _build_attractor_zone_index(zones, sp)
    stats = {"capacity": 0, "area": 0, "category": 0,
             "fallback_zones": 0, "features_out": 0}
    notes: list[str] = []
    weights: dict[str, float] = {}
    unknown_categories = 0
    invalid_geometry = 0
    for feature in attractor_features or ():
        if not isinstance(feature, Mapping):
            invalid_geometry += 1
            continue
        wkt = feature.get("wkt")
        geometry = None
        if wkt:
            try:
                geometry = sp.from_wkt(str(wkt))
            except Exception:  # noqa: BLE001 - WKT roto: geometría inválida
                geometry = None
        if geometry is None or geometry.is_empty:
            invalid_geometry += 1
            continue
        zone_id = (_attractor_zone_indexed(geometry, zones, sp, zone_index)
                   if zone_index is not None
                   else _attractor_zone(geometry, zones, sp))
        if zone_id is None:
            stats["features_out"] += 1
            continue
        weight, source, unknown = _attractor_weight(feature, geometry, sp)
        if unknown:
            unknown_categories += 1
        stats[source] += 1
        weights[zone_id] = weights.get(zone_id, 0.0) + float(weight)
    stats["fallback_zones"] = sum(1 for z in zones if z not in weights)
    if stats["features_out"]:
        notes.append(
            f"{stats['features_out']} atractor(es) fuera de las zonas")
    if invalid_geometry:
        notes.append(
            f"{invalid_geometry} atractor(es) con geometría inválida")
    if unknown_categories:
        notes.append(
            f"{unknown_categories} atractor(es) con categoría desconocida: "
            "se usa 'other'.")
    return weights, notes, stats


def aggregate_attractor_weights(attractor_features, zones):
    """Agrega atractores H3 por zona de radio.

    Insumos:
    - ``attractor_features``: dicts planos ``{"category", "capacity"?,
      "area_m2"?, "wkt"}`` ya reproyectados al CRS del proyecto. ``area_m2``
      es opcional y solo aplica a polígonos; si falta se usa el área del WKT.
    - ``zones``: ``{zone_id: shapely_polygon}`` de los radios (CRS plano).

    Asignación a zona: puntos → la zona que los cubre; polígonos → la zona con
    la mayor intersección positiva. Un feature sin solape (o WKT inválido) se
    descarta y se cuenta con la nota ``"N atractor(es) fuera de las zonas"``.

    Cadena EXACTA de prioridad del peso de CADA feature:
    1. ``capacity`` mapeada y float > 0 → peso = ``capacity``.
    2. polígono sin ``capacity`` válida → peso = ``área_m2`` × factor de
       categoría (``DEFAULT_CATEGORY_WEIGHTS``); si ``area_m2`` no viene o no
       es > 0, se usa el área del polígono WKT.
    3. resto (puntos sin capacity, polígonos sin área > 0) → peso = factor de
       categoría tal cual.

    Categorías: resolución case/acentos-insensitive contra
    ``DEFAULT_CATEGORY_WEIGHTS``; desconocidas → ``"other"`` y nota contada.

    Devuelve ``(weights, notes)``: ``weights`` es ``{zone_id: suma}`` solo
    con las zonas que recibieron ≥1 feature (las demás no aparecen y quedan
    cubiertas por el fallback del caller); ``notes`` son strings para el
    reporte.
    """
    weights, notes, _ = _aggregate_attractor_weights(
        attractor_features, zones)
    return weights, notes


def aggregate_attractor_weights_with_report(attractor_features, zones):
    """Igual que `aggregate_attractor_weights` pero devuelve también el
    desglose para ``report["attractors"]``:

    ``(weights, notes, {"capacity", "area", "category", "fallback_zones",
    "features_out"})``. Los contadores ``capacity``/``area``/``category``
    cuentan features asignados según la rama que fijó su peso;
    ``fallback_zones`` cuenta zonas sin features que caen al atractor por
    zona/población; ``features_out`` cuenta features descartados por no caer
    en ninguna zona (o WKT inválido).
    """
    return _aggregate_attractor_weights(attractor_features, zones)
