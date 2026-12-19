"""Lógica PURA del flujo híbrido de generación de población (Hito H5).

Patrón `toolchain_logic.py`: sin Qt ni PyQGIS (comprobado con
``rg "^(from|import) (qgis|PyQt|PySide)" population_logic.py``, que debe
devolver vacío). Toda la entrada llega como datos planos (dicts con WKT,
rutas de CSV, strings de CRS): la extracción de capas QGIS ocurre en el hilo
GUI (`population_actions.py`) ANTES de llamar aquí; este módulo nunca toca un
``QgsVectorLayer``.

Pipeline (`run_pipeline`), decisiones del diseño §1/§2.6:

1. Radios/buildings/POIs dicts → `Radio`/`Building`/`Poi` (H2, matsimkit).
2. Alturas (H2b: con tile 3D-GloBFP, `apply_heights` sobre TODOS los
   edificios) → `classify_buildings` (aptitud + exclusiones POI con los
   pisos ya reales) → `allocate_population` → placements.
3. Composición (H4, camino B): `build_dims_from_variables` → `ControlZone`s
   → `degenerate_seed` (sin microdatos, D-4) → `synthesize_population` →
   `write_canonical_csvs` en una carpeta temporal.
4. Puente: `load_households_csv` → normalización de borradores →
   `allocate_households` (ubicación hogar→edificio) → `assign_destinations`
   (Hito H3: OD o fallback gravitario; no Uber H3) → `PersonPlan`.
5. Escritura (H1): `write_population` con `crs` proyectado y compresión `gz`.

Devuelve la ruta del `population.xml.gz` y un reporte (contadores, avisos,
diagnósticos del IPU). Cualquier problema levanta `ValueError`/`OSError`
accionable; el worker de `TaskHost` lo muestra en el hilo GUI.

3D-GloBFP (D-2): el tile correspondiente a un bbox NO se deduce con una
fórmula: el índice de tiles es una grilla IRREGULAR (celdas de 1.25°
combinadas: hay tiles de 10°, 2.5° y 1.25°; `world_grid.shp` es la grilla de
indexado, no el tile). El `grid_id` de cada tile viaja en su nombre
(`373_-61.25_-33.75_-60.0_-32.5_AR.zip`, verificado contra la API de
figshare y `world_grid.shp`: el ID 373 de la grilla de indexado cubre
(-62.5,-33.75)-(-61.25,-32.5) y el tile «373» el rectángulo siguiente, de
modo que el nombre es la única fuente confiable). Aquí vive la parte pura:
descargar el índice (GUI/worker con `urllib`, 10 artículos de figshare),
parsearlo y elegir por intersección; la descarga del ZIP vive en
`population_actions.py`. El cable H2b está implementado: `run_pipeline`
ejecuta `prepare_globfp_records` (lectura SHP/DBF + reproyección al CRS del
escenario, con bbox de radios ∪ edificios para descartar polígonos fuera del
escenario)
y `apply_heights` ANTES de `classify_buildings`, de modo que las alturas
reales del tile entran a la aptitud y a la exclusión por POIs.

Variables INDEC del radio (documentación de `build_dims_from_variables`):
- Mapeo declarativo (`INDEC_DIMS_SPEC`): los campos de la capa de zonas cuyo
  nombre empieza con `INDEC_VARIABLE_PREFIXES` (`PERSONA_`/`HOGAR_`) se
  resuelven con `resolve_indec_dims` en las dimensiones `hh_size` (tamaño de
  hogar: HOGAR_TOTPOBH_1..5 y HOGAR_TOTPOBH_6mas; el nombre contiene "size"
  para que `degenerate_seed` derive el nº de miembros), `employed`
  (PERSONA_CONDACT_Ocupado/NO) y `is_student` (PERSONA_ESTUDIA/NO). Cada
  dimensión entra SOLO si TODAS sus variables están presentes en alguna zona;
  si falta una se omite con note. Sin ninguna variable INDEC el comportamiento
  es el histórico (`DIMS_DEFAULT`, planes home únicos).
  IMPORTANTE: las variables `PERSONA_*` de las dimensiones de personas deben
  expresar HOGARES CON PRESENCIA (hogares con ≥1 miembro de la categoría), NO
  conteos de personas (contrato de `population_synth._validate_zone`). El dato
  de Rosario se prepara así; un conteo de personas es entrada inválida y
  `build_control_zones` acota/warning los marginales que excedan el total.
- Tamaño del hogar: marginales de hogares por tamaño (RAD_2022: hogares de
  1..4 y más personas; cada categoría es UNA variable numérica del radio).
- Sexo: marginales de personas (o hogares con presencia) por sexo
  (varón/mujer); la etiqueta viaja al `population.xml` como atributo `sex`.
- Edad quinquenales: si el usuario las mapea a categorías numéricas
  ("0", "5", "10", ...), la columna `age` del CSV canónico se parsea como
  entero; si los categorías son rangos ("0-4"), `age` queda ``None`` y el
  rango viaja como atributo de texto.
- Ocupación: categoría "ocupado" → `PersonDraft.employed` (puente del
  pipeline); "desocupado" y estudiantes menores de `SCHOOL_AGE_MIN`
  reciben un plan de actividad única `home`.
Sin mapeo de variables: semilla degenerada uniforme de tamaño 1-4
(`DIMS_DEFAULT`), sin sexo/ocupación: todas las personas quedan con plan
`home` (válido; decláralo en el reporte, no lo esconda).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, fields as dc_fields

from matsimkit.crs import (
    CrsError,
    NoCrsBackendError,
    plausible_wgs84,
    require_backend,
)
from matsimkit.building_heights import (
    GlobfpRecord,
    apply_heights,
    read_globfp_shapefile,
)
from matsimkit.building_localization import (
    AllocationResult,
    Building,
    Poi,
    Radio,
    allocate_households,
    allocate_population,
    classify_buildings,
)
from matsimkit.activity_assignment import (
    ActivityAssignmentCancelled,
    PersonDraft,
    aggregate_attractor_weights_with_report,
    iter_assign_destinations,
    load_households_csv,
    load_od_matrix,
)
from matsimkit.crs import is_geographic_crs
from matsimkit.textnorm import normalize_key
from matsimkit.population_synth import (
    ControlZone,
    DimensionSpec,
    SyntheticHousehold,
    SyntheticPerson,
    degenerate_seed,
    synthesize_population,
    write_canonical_csvs,
)
from matsimkit.population_writer import (
    PopulationWriteCancelled,
    write_population,
)

__all__ = [
    "GLOBFP_ARTICLE_IDS",
    "GLOBFP_ALLOWED_HOSTS",
    "GLOBFP_README_URL",
    "GLOBFP_REDIRECT_HOST_SUFFIXES",
    "validate_globfp_redirect_url",
    "PopulationError",
    "KEY_GLOBFP_SHP",
    "KEY_GLOBFP_LAST_DIR",
    "KEY_GLOBFP_LAST_SHP",
    "KEY_USE_GLOBFP",
    "resolve_globfp_shp",
    "reproject_globfp_records",
    "prepare_globfp_records",
    "parse_setting_bool",
    "suggest_zone_fields",
    "PopulationInputs",
    "DIMS_DEFAULT",
    "KEY_OD_CSV",
    "KEY_SEED",
    "KEY_MODE",
    "KEY_RADIOS_LAYER",
    "KEY_BUILDINGS_SOURCE",
    "KEY_POIS_LAYER",
    "KEY_ATTRACTOR_FIELD",
    "KEY_OUTPUT_DIR",
    "KEY_ATTRACTORS_LAYER",
    "KEY_ATTRACTOR_CATEGORY_FIELD",
    "KEY_ATTRACTOR_CAPACITY_FIELD",
    "KEY_POPULATION_MODE",
    "POPULATION_MODE_POPULATION",
    "POPULATION_MODE_DENSITY_HA",
    "POPULATION_MODE_DENSITY_KM2",
    "POPULATION_MODES",
    "POPULATION_SETTINGS_KEYS",
    "INDEC_VARIABLE_PREFIXES",
    "INDEC_DIMS_SPEC",
    "resolve_indec_dims",
    "build_dims_from_variables",
    "build_control_zones",
    "cached_globfp_index",
    "globfp_cache_path",
    "globfp_tile_for_bbox",
    "globfp_tiles_for_bbox",
    "fetch_globfp_index",
    "parse_globfp_index",
    "validate_globfp_download_url",
    "validate_bbox",
    "save_population_settings",
    "stored_population_settings",
    "validate_population_inputs",
    "run_pipeline",
    "drafts_from_households",
    "representative_points",
]

# --------------------------------------------------------------------------- #
# Errores y ajustes persistidos (patrón toolchain_logic)
# --------------------------------------------------------------------------- #


class PopulationError(ValueError):
    """Insumo inválido del flujo de población: mensaje accionable."""


_KEY_BASE = "QGIS2MATSim/population/"

#: Capa de radios censales (nombre o id de capa en el proyecto).
KEY_RADIOS_LAYER = _KEY_BASE + "radios_layer"
#: Fuente de edificios (capa del proyecto o ruta GeoJSON/SHP).
KEY_BUILDINGS_SOURCE = _KEY_BASE + "buildings_source"
#: Capa opcional de POIs (exclusión de edificios no aptos).
KEY_POIS_LAYER = _KEY_BASE + "pois_layer"
#: CSV de matriz OD (largo: zona_origen;zona_destino;proposito;viajes).
KEY_OD_CSV = _KEY_BASE + "od_csv"
#: Campo opcional de los radios con el atractor por zona (empleo).
KEY_ATTRACTOR_FIELD = _KEY_BASE + "attractor_field"
#: Capa opcional de atractores (features puntuales/poligonales con
#: categoría/capacidad) que pondera destinos del Hito H3 por zona.
KEY_ATTRACTORS_LAYER = _KEY_BASE + "attractors_layer"
#: Campo de categoría de la capa de atractores (vacío → ``"other"``).
KEY_ATTRACTOR_CATEGORY_FIELD = _KEY_BASE + "attractor_category_field"
#: Campo opcional de capacidad de la capa de atractores.
KEY_ATTRACTOR_CAPACITY_FIELD = _KEY_BASE + "attractor_capacity_field"
#: Interpretación del campo de población de zonas: conteo ("population") o
#: densidad en hab/ha ("density_ha") / hab/km² ("density_km2").
KEY_POPULATION_MODE = _KEY_BASE + "population_mode"
#: Semilla del generador aleatorio ("" = determinista sin azar).
KEY_SEED = _KEY_BASE + "seed"
#: Modo de asignación de destinos: "od" | "auto" (gravitatorio).
KEY_MODE = _KEY_BASE + "mode"
#: Carpeta de salida del population.xml.gz.
KEY_OUTPUT_DIR = _KEY_BASE + "output_dir"

#: Campos de cada capa que el diálogo restaura/persiste (resto del dominio).
KEY_ZONE_FIELD = _KEY_BASE + "zone_field"
KEY_POPULATION_FIELD = _KEY_BASE + "population_field"
KEY_HOUSEHOLDS_FIELD = _KEY_BASE + "households_field"
KEY_HEIGHT_FIELD = _KEY_BASE + "height_field"
KEY_FLOORS_FIELD = _KEY_BASE + "floors_field"
KEY_POI_CATEGORY_FIELD = _KEY_BASE + "poi_category_field"
KEY_GLOBFP_SHP = _KEY_BASE + "globfp_shp"
KEY_USE_GLOBFP = _KEY_BASE + "use_globfp"
#: Ajustes de la descarga 3D-GloBFP (fuera del dominio `population/`):
#: carpeta destino de la última descarga y .shp concreto del último tile.
KEY_GLOBFP_LAST_DIR = "QGIS2MATSim/globfp/last_dir"
KEY_GLOBFP_LAST_SHP = "QGIS2MATSim/globfp/last_shp"

#: Todas las claves del dominio, en orden de diálogo.
POPULATION_SETTINGS_KEYS = (
    KEY_RADIOS_LAYER,
    KEY_BUILDINGS_SOURCE,
    KEY_POIS_LAYER,
    KEY_OD_CSV,
    KEY_ATTRACTOR_FIELD,
    KEY_SEED,
    KEY_MODE,
    KEY_OUTPUT_DIR,
    KEY_ZONE_FIELD,
    KEY_POPULATION_FIELD,
    KEY_HOUSEHOLDS_FIELD,
    KEY_HEIGHT_FIELD,
    KEY_FLOORS_FIELD,
    KEY_POI_CATEGORY_FIELD,
    KEY_GLOBFP_SHP,
    KEY_USE_GLOBFP,
    KEY_ATTRACTORS_LAYER,
    KEY_ATTRACTOR_CATEGORY_FIELD,
    KEY_ATTRACTOR_CAPACITY_FIELD,
    KEY_POPULATION_MODE,
)

_MODES = ("auto", "od")

#: Interpretación del campo de población de zonas (fuente única con el
#: diálogo y `extract_radios`).
POPULATION_MODE_POPULATION = "population"
POPULATION_MODE_DENSITY_HA = "density_ha"
POPULATION_MODE_DENSITY_KM2 = "density_km2"
POPULATION_MODES = (
    POPULATION_MODE_POPULATION,
    POPULATION_MODE_DENSITY_HA,
    POPULATION_MODE_DENSITY_KM2,
)

#: Alias por rol (ES+EN), en orden de prioridad dentro de cada rol. El orden
#: exacto está documentado en `suggest_zone_fields`.
_ZONE_FIELD_ALIASES = {
    "zone": (
        "zona", "id_zona", "radio", "radio_id", "radiocensal",
        "cod_indec", "codindec", "link", "id", "gid", "cod", "codgeo",
        "zone",
    ),
    "population": (
        "population", "poblacion", "pob", "pob_total", "pobtot",
        "total_pob", "pob_tot", "personas", "habitantes", "hab", "pop",
        "pop_total", "total_pop", "tot_pob", "total",
    ),
    "households": (
        "households", "hogares", "hog", "total_hog", "hog_tot", "tot_hog",
        "hh",
    ),
    "density": (
        "density", "densidad", "dens", "dens_pob", "densidad_pob",
        "pob_density",
    ),
    "attractor": (
        "attractor", "atractor", "empleo", "employment", "jobs", "empleos",
        "atr",
    ),
}

#: Orden de evaluación de roles en `suggest_zone_fields` (para que un mismo
#: campo no se asigne dos veces).
_ZONE_FIELD_ROLE_ORDER = (
    "zone", "population", "households", "density", "attractor",
)

#: Radicales distintivos del tier 2 de `suggest_zone_fields` (subcadena en el
#: nombre normalizado). Tokens cortos/ambiguos ("id", "cod", "hh", "atr",
#: "hab") quedan fuera a propósito.
_ZONE_FIELD_TIER2_STEMS = {
    "zone": ("zon",),
    "population": ("persona", "pob"),
    "households": ("hog",),
    "density": ("dens",),
    "attractor": (
        "emple", "job", "univers", "hosp", "comerc", "indust", "oficin",
        "deport", "recrea", "salu",
    ),
}


def parse_setting_bool(value) -> bool:
    """Parser EXPLÍCITO de casillas persistidas: ``"1"/"true"/"yes"/"on"``
    → True; ``"0"/"false"/"no"/""/None`` → False. Nunca truthiness (un
    ``"0"`` de QString es truthy)."""
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def stored_population_settings(settings) -> dict:
    """Lee las claves del dominio población de un ``QgsSettings``-like.

    Devuelve {clave_corta: valor}: ``radios_layer``, ``buildings_source``,
    ``pois_layer``, ``od_csv``, ``attractor_field``, ``attractors_layer``,
    ``attractor_category_field``, ``attractor_capacity_field``,
    ``population_mode`` (default ``"population"``), ``seed`` (int o None),
    ``mode`` (``"auto"`` si falta), ``output_dir`` y los campos por capa.
    """
    seed_raw = settings.value(KEY_SEED, "", type=str)
    try:
        seed = int(seed_raw) if str(seed_raw).strip() != "" else None
    except (TypeError, ValueError):
        seed = None
    mode = str(settings.value(KEY_MODE, "auto") or "auto")
    if mode not in _MODES:
        mode = "auto"
    population_mode = str(
        settings.value(KEY_POPULATION_MODE,
                       POPULATION_MODE_POPULATION)
        or POPULATION_MODE_POPULATION)
    if population_mode not in POPULATION_MODES:
        population_mode = POPULATION_MODE_POPULATION
    return {
        "radios_layer": str(settings.value(KEY_RADIOS_LAYER, "") or ""),
        "buildings_source": str(settings.value(KEY_BUILDINGS_SOURCE, "") or ""),
        "pois_layer": str(settings.value(KEY_POIS_LAYER, "") or ""),
        "od_csv": str(settings.value(KEY_OD_CSV, "") or ""),
        "attractor_field": str(settings.value(KEY_ATTRACTOR_FIELD, "") or ""),
        "attractors_layer": str(
            settings.value(KEY_ATTRACTORS_LAYER, "") or ""),
        "attractor_category_field": str(
            settings.value(KEY_ATTRACTOR_CATEGORY_FIELD, "") or ""),
        "attractor_capacity_field": str(
            settings.value(KEY_ATTRACTOR_CAPACITY_FIELD, "") or ""),
        "population_mode": population_mode,
        "seed": seed,
        "mode": mode,
        "output_dir": str(settings.value(KEY_OUTPUT_DIR, "") or ""),
        "zone_field": str(settings.value(KEY_ZONE_FIELD, "") or ""),
        "population_field": str(
            settings.value(KEY_POPULATION_FIELD, "") or ""),
        "households_field": str(
            settings.value(KEY_HOUSEHOLDS_FIELD, "") or ""),
        "height_field": str(settings.value(KEY_HEIGHT_FIELD, "") or ""),
        "floors_field": str(settings.value(KEY_FLOORS_FIELD, "") or ""),
        "poi_category_field": str(
            settings.value(KEY_POI_CATEGORY_FIELD, "") or ""),
        "globfp_shp": str(settings.value(KEY_GLOBFP_SHP, "") or ""),
        "use_globfp": parse_setting_bool(
            settings.value(KEY_USE_GLOBFP, "")),
    }


def save_population_settings(settings, values) -> dict:
    """Guarda las claves del dominio; devuelve los valores normalizados."""
    normalized = stored_population_settings(settings)
    short_to_key = {
        "radios_layer": KEY_RADIOS_LAYER,
        "buildings_source": KEY_BUILDINGS_SOURCE,
        "pois_layer": KEY_POIS_LAYER,
        "od_csv": KEY_OD_CSV,
        "attractor_field": KEY_ATTRACTOR_FIELD,
        "attractors_layer": KEY_ATTRACTORS_LAYER,
        "attractor_category_field": KEY_ATTRACTOR_CATEGORY_FIELD,
        "attractor_capacity_field": KEY_ATTRACTOR_CAPACITY_FIELD,
        "population_mode": KEY_POPULATION_MODE,
        "seed": KEY_SEED,
        "mode": KEY_MODE,
        "output_dir": KEY_OUTPUT_DIR,
        "zone_field": KEY_ZONE_FIELD,
        "population_field": KEY_POPULATION_FIELD,
        "households_field": KEY_HOUSEHOLDS_FIELD,
        "height_field": KEY_HEIGHT_FIELD,
        "floors_field": KEY_FLOORS_FIELD,
        "poi_category_field": KEY_POI_CATEGORY_FIELD,
        "globfp_shp": KEY_GLOBFP_SHP,
        "use_globfp": KEY_USE_GLOBFP,
    }
    for name, key in short_to_key.items():
        value = values.get(name, normalized.get(name))
        if name == "seed":
            # seed 0 es una semilla VÁLIDA: nunca truthiness; -1/vacío/None
            # significan "determinista" (None).
            seed = None
            if value is not None:
                try:
                    iv = int(value)
                except (TypeError, ValueError):
                    iv = -1
                seed = iv if iv >= 0 else None
            normalized["seed"] = seed
            settings.setValue(key, "" if seed is None else str(seed))
        elif name == "mode":
            mode = str(value or "auto")
            if mode not in _MODES:
                mode = "auto"
            normalized["mode"] = mode
            settings.setValue(key, mode)
        elif name == "population_mode":
            population_mode = str(
                value or POPULATION_MODE_POPULATION)
            if population_mode not in POPULATION_MODES:
                population_mode = POPULATION_MODE_POPULATION
            normalized["population_mode"] = population_mode
            settings.setValue(key, population_mode)
        elif name == "use_globfp":
            normalized[name] = parse_setting_bool(value)
            settings.setValue(key, "1" if normalized[name] else "0")
        else:
            normalized[name] = str(value or "")
            settings.setValue(key, normalized[name])
    return normalized


def _fold_field_alias(value) -> str:
    """Nombre de campo comparable: minúsculas y sin acentos."""
    return normalize_key(value)


def suggest_zone_fields(field_names):
    """Sugiere campos de la capa de zonas a partir de alias ES+EN.

    Resolución case/acentos-insensitive (NFKD sin marcas combinantes,
    minúsculas, sin espacios extremos) en DOS tiers, evaluados por rol en
    este orden: ``zone`` → ``population`` → ``households`` → ``density`` →
    ``attractor``:

    1. **Tier 1 — alias exacto.** Dentro de cada rol, aliases en este orden:
       * zone: zona, id_zona, radio, radio_id, radiocensal, cod_indec,
         codindec, link, id, gid, cod, codgeo, zone.
       * population: population, poblacion, pob, pob_total, pobtot,
         total_pob, pob_tot, personas, habitantes, hab, pop, pop_total,
         total_pop, tot_pob, total.
       * households: households, hogares, hog, total_hog, hog_tot, tot_hog,
         hh.
       * density: density, densidad, dens, dens_pob, densidad_pob,
         pob_density.
       * attractor: attractor, atractor, empleo, employment, jobs, empleos,
         atr.
       Para cada alias gana el primer campo de ``field_names`` que lo case
       (determinista ante duplicados) y que no haya sido elegido para otro
       rol. Un campo usado en tier 1 queda fuera del tier 2.

    2. **Tier 2 — subcadena de radicales distintivos**, SOLO para los roles
       que quedaron ``None`` en tier 1 y sobre campos no usados en tier 1.
       Radicales por rol:
       * zone: ``zon``.
       * population: ``persona``, ``pob``.
       * households: ``hog``.
       * density: ``dens``.
       * attractor: ``emple``, ``job``, ``univers``, ``hosp``, ``comerc``,
         ``indust``, ``oficin``, ``deport``, ``recrea``, ``salu``.
       Tokens cortos/ambiguos (``id``, ``cod``, ``hh``, ``atr``, ``hab``) NO
       participan en tier 2. Un campo que contiene ``dens`` se considera de
       densidad (no se cuenta ``pob`` como population en ``dens_pob_km2``).
       Un campo que califica para DOS roles distintos se descarta para ambos
       en tier 2 (queda ``None``); si un rol tiene más de un candidato en
       tier 2, también queda ``None``.

    Devuelve ``{"zone", "population", "households", "attractor", "density"}``
    con el nombre ORIGINAL del campo o ``None`` si no hubo match.
    """
    folded = [
        (_fold_field_alias(name), str(name))
        for name in field_names or ()
        if name is not None and str(name) != ""
    ]
    chosen: dict[str, str | None] = {}
    used: set[str] = set()
    for role in _ZONE_FIELD_ROLE_ORDER:
        picked = None
        for alias in _ZONE_FIELD_ALIASES[role]:
            for normalized, original in folded:
                if original in used:
                    continue
                if normalized == alias:
                    picked = original
                    break
            if picked is not None:
                break
        chosen[role] = picked
        if picked is not None:
            used.add(picked)

    # Tier 2: solo roles sin match exacto y campos no usados en tier 1.
    tier2_roles = [role for role in _ZONE_FIELD_ROLE_ORDER
                   if chosen[role] is None]
    if tier2_roles:
        candidates: dict[str, list[str]] = {
            role: [] for role in tier2_roles}
        for normalized, original in folded:
            if original in used:
                continue
            matching = set()
            for role in _ZONE_FIELD_ROLE_ORDER:
                if any(stem in normalized
                       for stem in _ZONE_FIELD_TIER2_STEMS[role]):
                    matching.add(role)
            # "dens_pob_km2" es densidad, no population: el radical dens
            # absorbe el token pob del nombre compuesto de densidad.
            if "dens" in normalized and "density" in matching:
                matching.discard("population")
            if len(matching) != 1:
                continue  # ambiguo (≥2 roles) o sin radical
            only_role = next(iter(matching))
            if only_role in candidates:
                candidates[only_role].append(original)
        for role in tier2_roles:
            if len(candidates[role]) == 1:
                chosen[role] = candidates[role][0]
                used.add(chosen[role])

    return {
        "zone": chosen["zone"],
        "population": chosen["population"],
        "households": chosen["households"],
        "attractor": chosen["attractor"],
        "density": chosen["density"],
    }


# --------------------------------------------------------------------------- #
# Entradas y validación
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PopulationInputs:
    """Insumos planos del pipeline (todo materializado en el hilo GUI).

    - ``radios``: dicts ``{"zone_id", "population", "households"?,
      "variables"?, "wkt"}`` con geometría en CRS proyectado (metros).
    - ``buildings``: dicts ``{"bid", "wkt", "height_m"?, "floors"?,
      "source"?}``.
    - ``pois``: dicts ``{"category", "wkt"}`` (opcional).
    - ``crs``: string del CRS proyectado declarado (emite
      ``coordinateReferenceSystem``; CRS-001: el diálogo lo confirma).
    - ``out_dir``: carpeta de salida del ``population.xml.gz``.
    - ``od_csv``: ruta del CSV OD (opcional; ``""`` = fallback gravitario).
    - ``attractors``: {zone_id: atractor} desde ``attractor_field``
      (opcional; las zonas sin valor usan la población del radio como
      fallback).
    - ``attractor_features``: dicts ``{"category", "capacity"?,
      "area_m2"?, "wkt"}`` de la capa de atractores (reproyectados al CRS
      del proyecto, como ``pois``). Si viene, `run_pipeline` agrega los
      pesos por zona con `aggregate_attractor_weights` y la capa PISA al
      atractor por zona (``attractor_field``) donde ambos existan; el campo
      por zona (o la población si falta) queda como FALLBACK para las zonas
      sin features de atractores.
    - ``seed``: semilla (``None`` = determinista).
    - ``mode``: ``"auto"`` (usa OD si existe, sino gravitario) o ``"od"``
      (exige OD).
    - ``crs_confirmed``: CRS-001 — el usuario confirmó el CRS proyectado en
      el diálogo; ``run_pipeline`` lo EXIGE (la confirmación no vive solo en
      la UI) y además rechaza CRS geográfico y coordenadas en grados
      (CRS-002) con errores accionables.
    - ``extraction_warnings``: avisos de la extracción GUI (features sin
      geometría/zone_id); van al reporte, nunca se descartan en silencio.
    - ``globfp_shp``: ruta del .shp del tile 3D-GloBFP (o de la carpeta
      donde se descargó; acepta carpeta, ver `resolve_globfp_shp`). Si
      viene, `run_pipeline` aplica `apply_heights` (H2b) ANTES de la
      aptitud: la cadena de alturas corre en el worker (leer + reproyectar
      el tile es puro).
    """

    radios: tuple = ()
    buildings: tuple = ()
    pois: tuple = ()
    attractor_features: tuple = ()
    crs: str = ""
    out_dir: str = ""
    od_csv: str = ""
    attractors: dict | None = None
    seed: int | None = None
    mode: str = "auto"
    crs_confirmed: bool = False
    extraction_warnings: tuple = ()
    globfp_shp: str | None = None


def validate_population_inputs(inputs) -> list[str]:
    """Errores ACCIONABLES de los insumos; vacío = todo listo.

    Verifica: radios presentes y válidos, ≥1 edificio, CRS proyectado
    (CRS-001: aviso si es geográfico), carpeta de salida, archivo OD
    existente y coherencia de `mode`.
    """
    errors: list[str] = []
    if not inputs.radios:
        errors.append(
            "No hay radios censales: elegí la capa de radios y mapeá los "
            "campos zone id y population (el censo es obligatorio para "
            "conservar el total exacto).")
    if not inputs.buildings:
        errors.append(
            "No hay edificios: elegí la capa de edificios (Overture/GBA "
            "exportados a GeoJSON o SHP cargado en el proyecto); sin "
            "edificios aptos la población no se puede ubicar.")
    if not inputs.crs_confirmed:
        errors.append(
            "CRS-001: falta la confirmación del CRS proyectado (casilla del "
            "diálogo). El flujo no arranca sin ella: una capa sin confirmar "
            "puede declarar un CRS equivocado y la población quedaría "
            "desplazada.")
    if not errors:
        if not str(inputs.crs or "").strip():
            errors.append(
                "Falta el CRS proyectado del escenario (CRS-001): confirmá "
                "el CRS en el diálogo (por ejemplo EPSG:9377 o un UTM "
                "EPSG:327xx para Argentina).")
        else:
            geo = is_geographic_crs(str(inputs.crs))
            if geo:
                errors.append(
                    f"El CRS '{inputs.crs}' es geográfico (lat/lon); "
                    "MATSim necesita coordenadas proyectadas en metros "
                    "(CRS-001). Reproyectá las capas o elegí el CRS del "
                    "escenario en el diálogo (p. ej. un UTM EPSG:327xx).")
            elif geo is None:
                errors.append(
                    f"No se pudo determinar si el CRS '{inputs.crs}' es "
                    "proyectado: revisalo en el diálogo antes de generar.")
    if not str(inputs.out_dir or "").strip():
        errors.append("Falta la carpeta de salida del population.xml.gz.")
    mode = str(inputs.mode or "auto")
    if mode not in _MODES:
        errors.append(
            f"Modo '{mode}' desconocido: usá 'auto' (OD si hay, sino "
            "gravitario) u 'od' (exige matriz).")
    od = str(inputs.od_csv or "").strip()
    if mode == "od" and not od:
        errors.append(
            "Modo 'od': falta el CSV de matriz OD "
            "(zona_origen;zona_destino;proposito;viajes).")
    if od and not os.path.isfile(od):
        errors.append(f"El CSV de matriz OD no existe: '{od}'.")
    return errors


# --------------------------------------------------------------------------- #
# Dimensiones y zonas de control (H4)
# --------------------------------------------------------------------------- #

#: Spec por defecto (pragmático): tamaño de hogar 1-4 con marginales
#: repartidos de forma (cuasi) uniforme cuando el usuario no mapea variables
#: del censo. Sin sexo/ocupación: todas las personas quedan con plan `home`
#: (POP-006 no aplica porque el plan no continúa).
DIMS_DEFAULT = (
    {
        "name": "hh_size",
        "table": "households",
        "categories": ("1", "2", "3", "4"),
        "variables": None,          # {categoria: variable_censo} si hay mapeo
    },
)

#: Spread del reparto (cuasi) uniforme de hogares sin variables: la primera
#: categoría concentra los restos, el resto queda plano.
DEFAULT_HH_SIZE_MEAN = 2.5  # media del spec default (1..4 uniforme); doc

#: Prefijos de los campos de la capa de zonas que se toman como marginales
#: del censo INDEC (allowlist EXPLÍCITA: nada de passthrough silencioso de
#: cualquier columna de la capa).
INDEC_VARIABLE_PREFIXES = ("PERSONA_", "HOGAR_")

#: Spec declarativo de las dimensiones del IPU que salen de variables INDEC.
#: Las categorías SON las etiquetas que escribe `degenerate_seed` y que el
#: puente CSV (`load_households_csv`) parsea: `employed`/`is_student` con
#: {"yes","true","1"} → `PersonDraft.employed`/`is_student`; la dimensión de
#: hogar se llama `hh_size` (contiene "size" → define el nº de miembros) y no
#: `size` porque `size` es columna fija del CSV canónico
#: (`write_canonical_csvs` rechaza atributos en colisión).
#:
#: El bucket INDEC de 6+ personas usa la etiqueta `"6"` (mapeada a la variable
#: `HOGAR_TOTPOBH_6mas`): `degenerate_seed.size_of` hace `int(categoría)`, así
#: los hogares de 6+ se sintetizan con 6 miembros (subcuenta leve y documentada
#: del bucket 6+; el marginal de `"6"` excede los hogares de exactamente 6 y
#: es el mejor esfuerzo sin tocar `population_synth`).
#:
#: Las variables `PERSONA_*` de las dimensiones de personas expresan HOGARES
#: CON PRESENCIA (hogares con ≥1 miembro de la categoría), NO conteos de
#: personas: contrato de `population_synth` (`_validate_zone`). El dato de
#: Rosario se prepara así; pasar conteos de personas es entrada inválida.
INDEC_DIMS_SPEC = (
    {
        "name": "hh_size",
        "table": "households",
        "categories": ("1", "2", "3", "4", "5", "6"),
        "variables": {
            "1": "HOGAR_TOTPOBH_1",
            "2": "HOGAR_TOTPOBH_2",
            "3": "HOGAR_TOTPOBH_3",
            "4": "HOGAR_TOTPOBH_4",
            "5": "HOGAR_TOTPOBH_5",
            "6": "HOGAR_TOTPOBH_6mas",
        },
    },
    {
        "name": "employed",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {
            "yes": "PERSONA_CONDACT_Ocupado",
            "no": "PERSONA_CONDACT_NO",
        },
    },
    {
        "name": "is_student",
        "table": "persons",
        "categories": ("yes", "no"),
        "variables": {
            "yes": "PERSONA_ESTUDIA",
            "no": "PERSONA_NO_ESTUDIA",
        },
    },
)


def resolve_indec_dims(variables_by_zone):
    """Resuelve `INDEC_DIMS_SPEC` contra las variables vistas en las zonas.

    Mira la UNIÓN de nombres de variable de todas las zonas
    (``{zone_id: {variable: valor}}``). Incluye cada dimensión SOLO si TODAS
    sus variables existen en esa unión; si falta alguna, la dimensión completa
    queda fuera y se agrega una note accionable:

    - dimensión de hogares que `DIMS_DEFAULT` cubre: ``"dim 'hh_size' omitida
      por falta de variables: se usa el default uniforme (1-4)"``;
    - dimensión de personas: ``"dim '<name>' omitida: falta variable '<var>'
      (los hogares se sintetizan sin esa característica)"``.

    Las variables `PERSONA_*` de las dimensiones de personas expresan HOGARES
    CON PRESENCIA (no conteos de personas; contrato de `population_synth`).

    Sin ninguna variable con prefijo `INDEC_VARIABLE_PREFIXES` devuelve
    ``(None, [])``: el pipeline conserva el comportamiento histórico
    (`DIMS_DEFAULT`, planes home únicos). Si hay variables INDEC pero ninguna
    dimensión queda completa, devuelve ``(None, notes)`` (también cae a
    `DIMS_DEFAULT`). Si solo sobreviven dimensiones de personas (p. ej. falta
    una variable de `hh_size`), devuelve esas dimensiones; `run_pipeline` agrega
    la dimensión de hogar por defecto para que la semilla sea sintetizable.
    """
    seen: set[str] = set()
    for zone_vars in (variables_by_zone or {}).values():
        for name in (zone_vars or {}):
            seen.add(str(name))
    if not any(name.startswith(INDEC_VARIABLE_PREFIXES) for name in seen):
        return None, []
    spec = []
    notes: list[str] = []
    for item in INDEC_DIMS_SPEC:
        missing = [
            variable for variable in item["variables"].values()
            if variable not in seen
        ]
        if missing:
            if str(item.get("table") or "households") == "households":
                notes.append(
                    f"dim '{item['name']}' omitida por falta de variables: "
                    "se usa el default uniforme (1-4)")
            else:
                for variable in missing:
                    notes.append(
                        f"dim '{item['name']}' omitida: falta variable "
                        f"'{variable}' (los hogares se sintetizan sin esa "
                        "característica)")
            continue
        spec.append(item)
    return (tuple(spec) if spec else None), notes


def _label_matches(categories):
    """`matches` de identidad sobre etiquetas (contrato de `degenerate_seed`)."""

    def matches(value):
        label = str(value) if value is not None else None
        return label if label in categories else None

    return matches


def build_dims_from_variables(variables_by_zone, spec=None):
    """Dimensiones de control para el IPU a partir de variables del censo.

    - ``spec`` (opcional): tupla/dict de ``{"name", "table", "categories",
      "variables"}`` donde ``variables`` mapea cada categoría al nombre de la
      variable INDEC del radio (marginales en hogares para
      ``table="households"``; en hogares con presencia para ``"persons"``).
      Sin ``variables`` la dimensión usa reparto uniforme.
    - Sin ``spec``: `DIMS_DEFAULT` (tamaño de hogar 1-4).
    - ``variables_by_zone``: {zone_id: {variable: valor}}; puede faltar
      (``None``) — entonces todo es uniforme.

    Devuelve ``(dims: list[DimensionSpec], spec_resolved: dict)``. Los
    `matches` son de identidad sobre etiquetas (contrato de
    `degenerate_seed`).
    """
    if spec is None:
        spec = DIMS_DEFAULT
    dims: list[DimensionSpec] = []
    resolved: dict[str, dict] = {}
    for item in spec:
        name = str(item["name"])
        table = str(item.get("table") or "households")
        categories = tuple(str(c) for c in item["categories"])
        if not categories:
            continue
        var_map = item.get("variables") or None
        if var_map is not None:
            var_map = {str(c): str(v) for c, v in var_map.items()}
        resolved[name] = {
            "name": name,
            "table": table,
            "categories": categories,
            "variables": var_map,
        }
        dims.append(DimensionSpec(
            name=name, table=table, categories=categories,
            matches=_label_matches(set(categories))))
    return dims, resolved


def _largest_remainder_ints(total: int, weights):
    """Reparte `total` en partes enteras proporcionales a `weights`."""
    weights = [max(0.0, float(w)) for w in weights]
    wsum = sum(weights)
    if total <= 0:
        return [0] * len(weights)
    if wsum <= 0:
        # uniforme: los restos van a las primeras categorías
        base = total // len(weights)
        out = [base] * len(weights)
        for i in range(total - base * len(weights)):
            out[i] += 1
        return out
    raw = [total * w / wsum for w in weights]
    out = [int(math.floor(v)) for v in raw]
    rest = total - sum(out)
    order = sorted(range(len(out)), key=lambda i: (-(raw[i] - out[i]), i))
    for i in order[:rest]:
        out[i] += 1
    return out


def _complete_marginals(spec, variables):
    """Valores de TODAS las categorías de `spec` o ``None`` si falta alguna.

    All-or-nothing por zona y dimensión: un mapeo parcial NO se usa como
    marginal (se reemplaza por reparto uniforme en `build_control_zones`).
    """
    var_map = spec["variables"]
    if var_map is None:
        return None
    vals = [variables.get(var_map[cat]) for cat in spec["categories"]]
    if any(v is None for v in vals):
        return None
    return vals


def build_control_zones(radios, spec_resolved, *, notes=None):
    """`Radio`s de H2 → `ControlZone`s para H4.

    - total_households: ``radio.households`` si el radio lo trae; si no, la
      suma de los marginales COMPLETOS de la primera dimensión de hogar; si
      tampoco, ``max(1, round(population / 2.5))`` (promedio documentado en
      `DEFAULT_HH_SIZE_MEAN`).
    - Marginales de hogares: si el radio trae TODAS las variables mapeadas de
      la dimensión, se usan (valores enteros ≥ 0); si falta aunque sea una, la
      dimensión se reparte (cuasi) uniforme para esa zona (all-or-nothing: no
      se usa un marginal parcial).
    - Marginales de personas (HOGARES CON PRESENCIA, no personas): igual
      all-or-nothing; además si un marginal excede `total_households` se acota
      al total y se agrega un warning a ``notes`` (si se pasó una lista). Un
      marginal NEGATIVO se acota a 0 y también se avisa en ``notes``. La
      lista opcional ``notes`` no cambia la firma de retorno (los callers que
      esperan la lista de zonas siguen igual); `run_pipeline` la pasa para
      volcar los avisos al reporte.
    """
    hh_names = [n for n, s in spec_resolved.items()
                if s["table"] == "households"]
    zones: list[ControlZone] = []
    for r in radios:
        variables = r.variables or {}
        total = r.households
        if total is None:
            for hh_name in hh_names:
                vals = _complete_marginals(
                    spec_resolved[hh_name], variables)
                if vals is not None:
                    total = sum(max(0, round(float(v))) for v in vals)
                    break
        if total is None:
            total = max(1, round(float(r.population) / DEFAULT_HH_SIZE_MEAN)) \
                if r.population > 0 else 0
        total = max(0, int(total))
        marginals: dict[str, dict[str, int]] = {}
        for name, spec in spec_resolved.items():
            cats = list(spec["categories"])
            vals = _complete_marginals(spec, variables)
            if vals is not None:
                counts = {}
                for cat, v in zip(cats, vals):
                    raw = float(v)
                    if raw < 0:
                        if notes is not None:
                            notes.append(
                                f"marginal '{name}/{cat}' ({raw:g}) es "
                                "negativo: se acota a 0")
                        count = 0
                    else:
                        count = round(raw)
                    if spec["table"] != "households" \
                            and count > total:
                        if notes is not None:
                            notes.append(
                                f"marginal '{name}/{cat}' ({count}) excede "
                                f"el total de hogares ({total}): se "
                                "interpreta como hogares con presencia y se "
                                "acota")
                        count = total
                    counts[cat] = count
                marginals[name] = counts
                continue
            counts_list = _largest_remainder_ints(total, [1.0] * len(cats))
            marginals[name] = {
                cat: n for cat, n in zip(cats, counts_list) if n > 0}
        zones.append(ControlZone(
            zone_id=r.zone_id, total_households=total, marginals=marginals))
    return zones


# --------------------------------------------------------------------------- #
# 3D-GloBFP: índice de tiles (D-2)
# --------------------------------------------------------------------------- #

#: Artículos de figshare que contienen todos los tiles (data_links.txt del
#: Zenodo 15487037). Cada artículo expone ``files`` con nombre
#: ``<gridID>_<xmin>_<ymin>_<xmax>_<ymax>[_PAIS...].zip`` y URL de descarga.
GLOBFP_ARTICLE_IDS = (
    "28879733",  # PART I,   grid ID 0-400
    "28881749",  # PART II,  401-699
    "28882700",  # PART III, 700-899
    "28889813",  # PART IV,  900-1299
    "28890593",  # PART V,   1300-1699
    "28891631",  # PART VI,  1700-1799
    "28903454",  # PART VII, 1800-1899
    "28903853",  # PART VIII
    "28904453",  # PART IX
    "28906499",  # PART X
)
#: readme del dataset (Metadatos y licencia CC BY 4.0).
GLOBFP_README_URL = "https://zenodo.org/records/15487037"
#: Hosts permitidos para `download_url` del índice 3D-GloBFP (esquema
#: https obligatorio). Los `download_url` que devuelve la API v2 de figshare
#: son de ``ndownloader.figshare.com``; se admite además el dominio
#: ``figshare.com`` (y su alias www) pero ningún otro host.
GLOBFP_ALLOWED_HOSTS = ("figshare.com", "www.figshare.com",
                        "ndownloader.figshare.com")
#: Sufijos de host a los que la descarga puede ser redirigida. Verificado
#: en vivo (2026-12-19): ``ndownloader.figshare.com`` responde 302 a un S3
#: de figshare, ``s3-eu-west-1.amazonaws.com`` (el subdominio exacto varía
#: por bucket/región; el dominio ``amazonaws.com`` no). Cualquier otro
#: destino se rechaza (también ``http://`` y hosts loopback/privados: no
#: están en la allowlist).
GLOBFP_REDIRECT_HOST_SUFFIXES = (".amazonaws.com",)
FIGSHARE_API = "https://api.figshare.com/v2/articles/{aid}/files?limit=1000"
GLOBFP_USER_AGENT = "qgis2matsim-plugin/1.0"


def validate_globfp_redirect_url(new_url) -> str:
    """Valida el destino de UN salto de redirección de la descarga GloBFP.

    ``ndownloader.figshare.com`` responde 302 hacia su S3
    (``*.amazonaws.com``): se exige ``https://`` en cada salto (sin
    degradar a ``http://``) y un host de la allowlist (figshare o su S3);
    loopback/privados u otro host ⇒ `PopulationError` accionable, nunca se
    sigue el salto. Devuelve la URL original si es válida.
    """
    raw = str(new_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP inválida ({raw!r}): "
            f"{exc}.") from exc
    if parsed.scheme.lower() != "https":
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP no segura ({raw!r}): se "
            "exige https:// en cada salto.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise PopulationError(
            f"Redirección de descarga 3D-GloBFP sin host ({raw!r}).")
    if host in GLOBFP_ALLOWED_HOSTS or \
            host.endswith(GLOBFP_REDIRECT_HOST_SUFFIXES):
        return raw
    raise PopulationError(
        f"Redirección de descarga 3D-GloBFP a host no permitido ({host}): "
        f"solo se admite {', '.join(GLOBFP_ALLOWED_HOSTS)} y el S3 de "
        "figshare (*amazonaws.com), siempre por https://.")


class _GlobfpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """`HTTPRedirectHandler` que valida CADA salto antes de seguirlo.

    Sin esto, `urllib` seguiría sin examen una cadena que degrade a
    ``http://`` o salte a un host arbitrario: la URL inicial se valida
    (`validate_globfp_download_url`) pero los saltos intermedios no.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_globfp_redirect_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request, timeout):
    """Abre una descarga GloBFP con redirecciones endurecidas.

    `build_opener` reemplaza el `HTTPRedirectHandler` default por el
    nuestro (es su subclase); el resto de handlers default queda intacto.
    La usan `fetch_globfp_index` (índice) y `_download` del ZIP
    (`population_actions` importa este opener: única fuente de la política
    de redirecciones).
    """
    opener = urllib.request.build_opener(_GlobfpRedirectHandler())
    return opener.open(request, timeout=timeout)


#: TTL del caché del índice en disco (24 h): evita 10 pedidos a figshare en
#: cada descarga de tile. ``refresh=True`` lo invalida.
GLOBFP_CACHE_TTL_S = 24 * 3600


def globfp_cache_path(cache_dir=None) -> str:
    """Ruta del JSON de caché del índice (junto a los settings del usuario)."""
    directory = cache_dir or os.path.join(
        os.path.expanduser("~"), ".qgis2matsim")
    return os.path.join(directory, "globfp_index.json")


def cached_globfp_index(cache_dir=None, *, max_age_s=GLOBFP_CACHE_TTL_S,
                        refresh=False, should_cancel=None, timeout=60.0):
    """Índice de tiles con caché en disco (TTL 24 h).

    Si el caché existe y está fresco (o ``refresh`` es False y existe) se
    lee del disco; si no, baja de figshare (con `should_cancel` consultado
    ENTRE artículos) y lo escribe atómicamente. ``should_cancel`` → ``None``
    si la tarea fue cancelada (el llamante decide qué hacer).
    """
    cache_path = globfp_cache_path(cache_dir)
    fresh = False
    if not refresh and os.path.isfile(cache_path):
        try:
            fresh = (time.time() - os.path.getmtime(cache_path)) < max_age_s
        except OSError:
            fresh = False
    if fresh:
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached_raw = json.load(fh)
        except (OSError, ValueError):
            cached_raw = None  # caché corrupto: se re-descarga
        if cached_raw is not None:
            # Una URL inválida en la caché local también se valida (no se
            # traga como "caché corrupto"): PopulationError sale accionable.
            return parse_globfp_index(cached_raw)
    raw = []
    for aid in GLOBFP_ARTICLE_IDS:
        if should_cancel is not None and should_cancel():
            return None
        raw.extend(fetch_globfp_index((aid,), timeout=timeout))
    if should_cancel is not None and should_cancel():
        return None
    # Validar/parsear ANTES de escribir la caché: un índice remoto con una
    # URL inválida falla accionable y no queda cacheado (los reintentos no
    # quedan atrapados en la caché inválida hasta que expire el TTL).
    index = parse_globfp_index(raw)
    tmp = ""
    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".json",
                                   dir=os.path.dirname(cache_path))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(raw, fh)
        os.replace(tmp, cache_path)
        tmp = ""
    except OSError:
        pass  # sin caché: la descarga funciona igual
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return index


def validate_bbox(bbox) -> tuple[float, float, float, float]:
    """Bbox WGS 84 válido: 4 floats, xmin<xmax, ymin<ymax, rangos geográficos.

    Se valida ANTES de cualquier pedido de red (CRS-001 aplicado al bbox).
    """
    try:
        xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    except (TypeError, ValueError) as exc:
        raise PopulationError(
            f"Bbox inválido ({bbox!r}): 4 números en WGS 84 "
            "(xmin, ymin, xmax, ymax).") from exc
    if not (-180.0 <= xmin < xmax <= 180.0 and -90.0 <= ymin < ymax <= 90.0):
        raise PopulationError(
            f"Bbox fuera de rango WGS 84 ({xmin}, {ymin}, {xmax}, {ymax}): "
            "requiere xmin < xmax en [-180, 180] e ymin < ymax en "
            "[-90, 90].")
    return (xmin, ymin, xmax, ymax)


def fetch_globfp_index(article_ids=GLOBFP_ARTICLE_IDS, *, timeout=60.0):
    """Descarga (red) el índice crudo de tiles de los artículos de figshare.

    Devuelve la lista JSON cruda concatenada de ``{name, download_url,
    size}``; la interpretación pura vive en `parse_globfp_index`. Levanta
    ``OSError``/``urllib.error`` con mensaje accionable si la red falla.
    CADA redirección del pedido se valida (`_GlobfpRedirectHandler`: https
    + host permitido; ver `_open_url`).
    """
    index = []
    for aid in article_ids:
        url = FIGSHARE_API.format(aid=aid)
        request = urllib.request.Request(
            url, headers={"User-Agent": GLOBFP_USER_AGENT})
        with _open_url(request, timeout) as response:
            data = json.loads(response.read(64 * 1024 * 1024).decode("utf-8"))
        if isinstance(data, list):
            index.extend(data)
    return index


def validate_globfp_download_url(url) -> str:
    """Valida la URL de descarga de un tile 3D-GloBFP antes de tocar la red.

    Exige esquema ``https://`` y un host de `GLOBFP_ALLOWED_HOSTS` (figshare /
    ndownloader.figshare.com). Se aplica al parsear el índice (remoto o caché
    local) y otra vez en `GlobfpDownloadTask._download` (defensa en
    profundidad). Devuelve la URL original (sin recortes) si es válida.
    """
    raw = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise PopulationError(
            f"URL de descarga 3D-GloBFP inválida ({raw!r}): {exc}.") from exc
    if parsed.scheme.lower() != "https":
        raise PopulationError(
            f"URL de descarga 3D-GloBFP inválida ({raw!r}): se exige "
            "esquema https://.")
    host = (parsed.hostname or "").lower()
    if host not in GLOBFP_ALLOWED_HOSTS:
        raise PopulationError(
            f"URL de descarga 3D-GloBFP con host no permitido ({host or raw!r}): "
            f"solo se admite {', '.join(GLOBFP_ALLOWED_HOSTS)} por https://.")
    return raw


def parse_globfp_index(raw_files):
    """Lista cruda de figshare → {nombre_zip: {"bbox", "url", "size"}}.

    Los nombres válidos son ``<gridID>_<xmin>_<ymin>_<xmax>_<ymax>...zip``;
    las entradas que no matchean (world_grid.zip, readme.txt) se descartan.
    La ``download_url`` de cada tile se valida con
    `validate_globfp_download_url` (https + host permitido): una URL
    inválida en el índice remoto o en el caché local corta con
    `PopulationError` accionable, nunca se descarga.
    """
    out = {}
    for entry in raw_files or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if not name.endswith(".zip"):
            continue
        parts = name[:-4].split("_")
        if len(parts) < 5:
            continue
        try:
            grid_id = int(parts[0])
            xmin, ymin, xmax, ymax = (float(p) for p in parts[1:5])
        except ValueError:
            continue  # world_grid, readme, etc.
        url = validate_globfp_download_url(
            str(entry.get("download_url") or ""))
        out[name] = {
            "grid_id": grid_id,
            "bbox": (xmin, ymin, xmax, ymax),
            "url": url,
            "size": int(entry.get("size") or 0),
        }
    return out


def _overlap(a, b) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * \
        max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def globfp_tiles_for_bbox(bbox, index):
    """Tiles 3D-GloBFP que intersectan ``bbox`` (xmin, ymin, xmax, ymax).

    ``index`` = salida de `parse_globfp_index`. Devuelve
    ``[(nombre_zip, info)]`` ordenados por solapamiento DESCENDENTE.
    """
    bbox = tuple(float(v) for v in bbox)
    hits = [(name, info) for name, info in (index or {}).items()
            if _overlap(bbox, info["bbox"]) > 0.0]
    hits.sort(key=lambda t: (-_overlap(bbox, t[1]["bbox"]),
                             t[1]["grid_id"], t[0]))
    return hits


def globfp_tile_for_bbox(bbox, index):
    """Mejor tile para ``bbox`` → ``(grid_id, url)``.

    El mejor = mayor solapamiento (empate: grid_id menor). Sin índice o sin
    intersección → `PopulationError` accionable (el índice viene de la red:
    `fetch_globfp_index` + `parse_globfp_index` en el worker).
    """
    hits = globfp_tiles_for_bbox(bbox, index)
    if not hits:
        raise PopulationError(
            "Ningún tile 3D-GloBFP intersecta el bbox indicado; descargá el "
            "índice (acción «Descargar alturas 3D-GloBFP») y revisá las "
            f"coordenadas {tuple(round(v, 3) for v in bbox)}.")
    name, info = hits[0]
    if not info.get("url"):
        raise PopulationError(
            f"El tile '{name}' no tiene URL de descarga en el índice de "
            "figshare: actualizá el índice (GLOBFP_ARTICLE_IDS).")
    return info["grid_id"], info["url"]


# --------------------------------------------------------------------------- #
# Pipeline completo (H2 → H4 → puente → H3 → H1)
# --------------------------------------------------------------------------- #


def _shapely_or_raise():
    try:
        import shapely
    except ImportError as exc:  # pragma: no cover - entorno sin extra geo
        raise PopulationError(
            "El flujo de población necesita 'shapely' (extra 'geo' de "
            "matsimkit): instalá con `pip install matsimkit[geo]`.") from exc
    return shapely


def _from_wkt(sp, wkt, label):
    """WKT → geometría; fallo de parseo = `PopulationError` accionable."""
    try:
        return sp.from_wkt(wkt)
    except Exception as exc:  # noqa: BLE001 - WKT roto es error de insumo
        raise PopulationError(
            f"{label}: geometría WKT inválida ({exc}); revisá la capa o la "
            "reproyección de la extracción (reproyectala en el proyecto y "
            "regenerá los insumos).") from exc


def _radios_from_dicts(rows):
    sp = _shapely_or_raise()
    radios: list[Radio] = []
    for row in rows:
        zone_id = str(row.get("zone_id") or "").strip()
        if not zone_id:
            raise PopulationError(
                "Un radio no tiene zone_id: mapeá el campo de identificación "
                "del radio en el diálogo.")
        if row.get("population") is None:
            raise PopulationError(
                f"El radio {zone_id!r} no tiene population: mapeá el campo "
                "de población (el censo es obligatorio).")
        wkt = row.get("wkt")
        if not wkt:
            raise PopulationError(
                f"El radio {zone_id!r} no tiene geometría materializada.")
        polygon = _from_wkt(sp, wkt, f"El radio {zone_id!r}")
        variables = {}
        for key, value in (row.get("variables") or {}).items():
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool):
                continue
            number = float(value)
            if not math.isfinite(number):
                raise PopulationError(
                    f"El radio {zone_id!r} tiene un valor no finito "
                    f"({value!r}) en la variable '{key}': revisá el campo "
                    "mapeado en la capa de radios (debe ser numérico y "
                    "finito).")
            variables[str(key)] = number
        hh = row.get("households")
        radios.append(Radio(
            zone_id, polygon, int(row["population"]),
            None if hh is None else int(hh), variables))
    return radios


def _buildings_from_dicts(rows):
    sp = _shapely_or_raise()
    buildings: list[Building] = []
    for i, row in enumerate(rows):
        wkt = row.get("wkt")
        if not wkt:
            raise PopulationError(
                f"El edificio {i + 1} no tiene geometría materializada; "
                "revisá la extracción de la capa de edificios.")
        bid = str(row.get("bid") or f"b{i + 1}")
        height = row.get("height_m")
        floors = row.get("floors")
        buildings.append(Building(
            bid, _from_wkt(sp, wkt, f"El edificio {bid!r}"),
            None if height in (None, "") else float(height),
            None if floors in (None, "") else int(floors),
            str(row.get("source") or "overture")))
    return buildings


def _pois_from_dicts(rows):
    sp = _shapely_or_raise()
    pois: list[Poi] = []
    for i, row in enumerate(rows or ()):
        wkt = row.get("wkt")
        if not wkt:
            continue
        pois.append(Poi(str(row.get("category") or "other"),
                        _from_wkt(sp, wkt, f"El POI {i + 1}")))
    return pois


def representative_points(radios):
    """Punto representativo de cada radio: {zone_id: (x, y)} para H3."""
    sp = _shapely_or_raise()
    out = {}
    for r in radios:
        pt = r.polygon.representative_point()
        out[r.zone_id] = (float(pt.x), float(pt.y))
    return out


_TRUTHY = {"yes", "true", "1", "ocupado"}


def drafts_from_households(households):
    """Normaliza los borradores del CSV canónico (puente H4→H3).

    `load_households_csv` deriva ``employed`` de la columna ``employed``;
    el CSV canónico de la semilla degenerada escribe la dimensión
    ``ocupacion`` con etiquetas ("ocupado"/"desocupado"). Aquí se traduce:
    ``employed``/``is_student`` se respetan si vienen, y ``ocupacion`` los
    respalda. Devuelve el mismo dict, mutando los `PersonDraft`.
    """
    for hh_id, drafts in (households or {}).items():
        rebuilt: list[PersonDraft] = []
        for draft in drafts:
            attrs = draft.draft_attributes or {}
            employed = draft.employed or str(
                attrs.get("employed", "")).strip().lower() in _TRUTHY or \
                str(attrs.get("ocupacion", "")).strip().lower() in _TRUTHY
            student = draft.is_student or str(
                attrs.get("is_student", "")).strip().lower() in _TRUTHY
            if employed != draft.employed or student != draft.is_student:
                # PersonDraft es frozen: se reemplaza por una copia ajustada
                draft = PersonDraft(
                    pid=draft.pid, age=draft.age, sex=draft.sex,
                    employed=employed, is_student=student,
                    draft_attributes=dict(draft.draft_attributes or {}))
            rebuilt.append(draft)
        households[hh_id] = rebuilt
    return households


# --------------------------------------------------------------------------- #
# 3D-GloBFP: resolución del tile, reproyección y preparación (puro, worker)
# --------------------------------------------------------------------------- #


#: Cota defensiva del escaneo de carpetas al resolver el tile (protege la
#: apertura del diálogo contra carpetas gigantes; el layout real de la
#: descarga es `<destino>/tile_<grid_id>/*.shp`).
GLOBFP_MAX_SCAN_DIRS = 200


def _globfp_shp_candidates(folder: str) -> list[str]:
    """`.shp` DIRECTOS de `folder` + directos de cada subcarpeta `tile_*`.

    SIN walk recursivo: el layout de la descarga tiene un solo nivel bajo
    `tile_<grid_id>/`; escanear recursivamente carpetas enormes (un `last_dir`
    de usuario puede ser cualquier cosa) frenaría la apertura del diálogo.
    """
    found: list[str] = []
    try:
        entries = sorted(os.listdir(folder))
    except OSError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo leer la carpeta '{folder}' ({exc}).") \
            from exc
    found.extend(os.path.join(folder, name) for name in entries
                 if name.lower().endswith(".shp")
                 and os.path.isfile(os.path.join(folder, name)))
    scanned = 0
    for name in entries:
        sub = os.path.join(folder, name)
        if not name.startswith("tile_") or not os.path.isdir(sub):
            continue
        scanned += 1
        if scanned > GLOBFP_MAX_SCAN_DIRS:
            break
        try:
            inner_entries = sorted(os.listdir(sub))
        except OSError:
            continue
        for inner in inner_entries:
            candidate = os.path.join(sub, inner)
            if inner.lower().endswith(".shp") and os.path.isfile(candidate):
                found.append(candidate)
    return found


def resolve_globfp_shp(path) -> str:
    """Ruta del .shp del tile 3D-GloBFP; acepta el .shp o una CARPETA.

    La descarga (`GlobfpDownloadTask`) extrae a ``<destino>/tile_<grid_id>/``:
    si `path` es carpeta, se miran los ``*.shp`` DIRECTOS y los directos de
    cada subcarpeta ``tile_*`` (ver `_globfp_shp_candidates`), y:

    - exactamente 1 → ese;
    - varios → si solo UNO vive en una subcarpeta ``tile_<grid_id>`` → ese
      (el resto suelen ser .shp sueltos de otras fuentes);
    - 0 o ambiguo → `PopulationError` accionable.

    Un archivo que NO termina en ``.shp`` también es error accionable (el
    lector exige el par .shp/.dbf).
    """
    p = str(path or "").strip()
    if not p:
        return None
    if os.path.isfile(p):
        if not p.lower().endswith(".shp"):
            raise PopulationError(
                f"3D-GloBFP: '{p}' no es un .shp de tile: elegí el .shp "
                "descargado (la descarga lo deja en "
                "tile_<grid_id>/, junto a su .dbf).")
        return p
    if not os.path.isdir(p):
        raise PopulationError(
            f"3D-GloBFP: no existe el .shp o la carpeta '{p}'. Descargá el "
            "tile con el diálogo «Descargar alturas 3D-GloBFP» o elegí el "
            ".shp del tile.")
    found = _globfp_shp_candidates(p)
    if len(found) == 1:
        return found[0]
    if not found:
        raise PopulationError(
            f"3D-GloBFP: la carpeta '{p}' no contiene un .shp de tile. "
            "Descargá el tile con el diálogo «Descargar alturas "
            "3D-GloBFP» o elegí el .shp del tile.")
    named = [
        s for s in found
        if os.path.basename(os.path.dirname(s)).startswith("tile_")]
    if len(named) == 1:
        return named[0]
    raise PopulationError(
        f"3D-GloBFP: la carpeta '{p}' contiene {len(found)} .shp y no se "
        "puede elegir uno solo: pasá el .shp del tile concreto "
        "(la descarga lo deja en tile_<grid_id>/).")


def _xform_ring(ring, backend, src, dst):
    """Anillo reproyectado VÉRTICE a vértice con el backend dado.

    APROXIMACIÓN documentada: la transformación es por vértice (el borde de
    la huella se considera recto en ambos CRS). Para alturas LoD1 el solape
    es robusto a esa distorsión: los edificios y los registros ocupan la
    misma zona a escala de manzana.
    """
    coords = []
    for x, y in ring.coords:
        tx, ty = backend.transform(float(x), float(y), src, dst)
        if not (math.isfinite(tx) and math.isfinite(ty)):
            raise PopulationError(
                f"3D-GloBFP: la reproyección de {src} a {dst} produjo una "
                f"coordenada no finita en ({x!r}, {y!r}): el vértice queda "
                "fuera del área válida del CRS destino. Revisá el CRS del "
                "escenario o la extensión del tile.")
        coords.append((tx, ty))
    # el anillo cerrado se mantiene cerrado
    if coords and coords[0] != coords[-1]:
        coords.append(coords[0])
    return coords


def _xform_rings(rings, backend, src, dst):
    """Anillos reproyectados por vértice con `_xform_ring`.

    `rings` = anillos (``exterior``/``interiors``) en el orden de construcción
    del registro. Solo la usa el camino SIN backend bulk: el reproyección
    masiva va por `_xform_flat_chunks` (chunks de ~50k vértices con
    ``transform_points``); la rama bulk por-registro de esta función quedó
    muerta tras la Ola 3 y se eliminó.
    """
    return [_xform_ring(ring, backend, src, dst) for ring in rings]


#: Vértices por llamada `backend.transform_points` (reproyección en chunks).
_REPROJECT_CHUNK_VERTICES = 50_000


def _xform_flat_chunks(flat, backend, src, dst, bulk):
    """Reproyecta `flat` en chunks de ~50k vértices con `bulk`.

    Preserva el orden y los valores float exactos del camino bulk por
    registro; valida la longitud devuelta y coordenadas finitas con los
    mismos mensajes accionables.
    """
    out: list[tuple[float, float]] = []
    for start in range(0, len(flat), _REPROJECT_CHUNK_VERTICES):
        chunk = flat[start:start + _REPROJECT_CHUNK_VERTICES]
        transformed = bulk(src, dst, chunk)
        if transformed is None:          # backend que muta ``chunk`` in-place
            transformed = chunk
        transformed = list(transformed)
        if len(transformed) != len(chunk):
            raise PopulationError(
                f"3D-GloBFP: el backend de CRS devolvió "
                f"{len(transformed)} coordenadas transformadas para "
                f"{len(chunk)} vértices (de {src} a {dst}): se esperaban "
                f"{len(chunk)}; revisá la transformación.")
        for (x, y), point in zip(chunk, transformed):
            tx, ty = float(point[0]), float(point[1])
            if not (math.isfinite(tx) and math.isfinite(ty)):
                raise PopulationError(
                    f"3D-GloBFP: la reproyección de {src} a {dst} produjo una "
                    f"coordenada no finita en ({x!r}, {y!r}): el vértice "
                    "queda fuera del área válida del CRS destino. Revisá el "
                    "CRS del escenario o la extensión del tile.")
            out.append((tx, ty))
    return out


def _assemble_reprojected_record(bid, height_m, single, sub_interior_counts,
                                 xformed, sp) -> GlobfpRecord:
    """Arma un `GlobfpRecord` desde anillos ya reproyectados (en orden)."""
    parts = []
    pos = 0
    for n_interiors in sub_interior_counts:
        exterior = xformed[pos]
        pos += 1
        interiors = xformed[pos:pos + n_interiors]
        pos += n_interiors
        parts.append(sp.Polygon(exterior, interiors))
    if not parts:
        raise PopulationError(
            f"3D-GloBFP: registro {bid!r} sin polígonos tras la "
            "reproyección: no se puede construir la geometría.")
    if single:
        new = parts[0]
    else:
        new = parts[0] if len(parts) == 1 else sp.MultiPolygon(parts)
    return GlobfpRecord(bid, new, height_m)


def reproject_globfp_records(records, src_crs, dst_crs,
                             should_cancel=None, progress=None
                             ) -> list[GlobfpRecord]:
    """`GlobfpRecord`s NUEVOS con `polygon` llevada de src_crs a dst_crs.

    Puro (worker): cada vértice pasa por el backend de `matsimkit.crs`
    (inyectado por QGIS: osr; CLI/tests: pyproj), resuelto UNA vez antes del
    loop. El tile 3D-GloBFP viene en WGS84 (EPSG:4326) y los edificios están
    en un CRS proyectado en metros: sin esta reproyección el solape no
    encuentra candidatos y TODO cae al default (nota GH-W004 de
    `apply_heights`).

    La transformación de POLÍGONOS es por vértice (los bordes se asumen
    rectos en ambos CRS; ver `_xform_ring`): aceptable para alturas LoD1.

    Bulk: si el backend activo expone ``transform_points(src, dst, points)``
    (``OsrCrsBackend`` lo hace con ``CoordinateTransformation.TransformPoints``),
    los vértices de varios registros se acumulan y transforman en CHUNKS de
    hasta ~50 000 vértices (`_REPROJECT_CHUNK_VERTICES`) por llamada, en el
    mismo orden (registros y anillos); si el backend no lo expone se cae al
    camino por vértice de `_xform_ring`. En ambos casos las geometrías de
    salida tienen el mismo orden y los mismos valores float.

    ``should_cancel``: callable opcional (``() -> bool``) consultado al
    inicio y cada 1000 registros; si devuelve True se levanta
    `PopulationError(POPULATION_CANCELLED_MSG)` sin devolver resultados
    parciales. Con ``None`` el comportamiento es idéntico al histórico y no
    se consulta nada.

    ``progress``: callable opcional ``(pct: int) -> None`` (0..100,
    compatible con ``QgsTask.setProgress``); no consume RNG ni altera la
    salida.
    """
    src = str(src_crs or "").strip()
    dst = str(dst_crs or "").strip()
    if should_cancel is not None and should_cancel():
        raise PopulationError(POPULATION_CANCELLED_MSG)
    if not records or src == dst:
        _emit_progress(progress, 0)
        same = list(records)
        _emit_progress(progress, 100)
        return same
    sp = _shapely_or_raise()
    out: list[GlobfpRecord] = []
    total_records = len(records) if hasattr(records, "__len__") else None
    try:
        backend = require_backend()
        bulk = getattr(backend, "transform_points", None)
        if not callable(bulk):
            bulk = None
        pending_frames = []
        pending_flat: list[tuple[float, float]] = []

        def _flush_pending():
            if not pending_frames:
                return
            transformed = _xform_flat_chunks(
                pending_flat, backend, src, dst, bulk)
            for (bid, height_m, single, ring_spans,
                 sub_interior_counts) in pending_frames:
                xformed = []
                for start, end in ring_spans:
                    coords = list(transformed[start:end])
                    if coords and coords[0] != coords[-1]:
                        coords.append(coords[0])
                    xformed.append(coords)
                out.append(_assemble_reprojected_record(
                    bid, height_m, single, sub_interior_counts,
                    xformed, sp))
            pending_frames.clear()
            pending_flat.clear()

        _emit_progress(progress, 0)
        for index, rec in enumerate(records):
            if (index and index % 1000 == 0 and should_cancel is not None
                    and should_cancel()):
                raise PopulationError(POPULATION_CANCELLED_MSG)
            if (progress is not None and total_records
                    and index and index % 1000 == 0):
                _emit_progress(
                    progress, int(index * 100 / total_records))
            poly = rec.polygon
            if poly is None or poly.is_empty:
                if bulk is not None:
                    _flush_pending()
                out.append(rec)
                continue
            gt = poly.geom_type
            if gt == "Polygon":
                subs = [poly]
                single = True
            elif gt in ("MultiPolygon", "GeometryCollection"):
                subs = [sub for sub in poly.geoms
                        if sub.geom_type == "Polygon"]
                single = False
            else:
                raise PopulationError(
                    f"3D-GloBFP: registro {rec.bid!r} con geometría "
                    f"'{gt}' no reproyectable: el lector solo produce "
                    "polígonos de tile.")
            if gt == "GeometryCollection" and not subs:
                raise PopulationError(
                    f"3D-GloBFP: registro {rec.bid!r} con GeometryCollection "
                    "sin polígonos: no se puede reproyectar.")
            rings = []
            for sub in subs:
                rings.append(sub.exterior)
                rings.extend(sub.interiors)
            sub_interior_counts = [len(sub.interiors) for sub in subs]
            if bulk is None:
                xformed = _xform_rings(rings, backend, src, dst)
                out.append(_assemble_reprojected_record(
                    rec.bid, rec.height_m, single, sub_interior_counts,
                    xformed, sp))
                continue
            ring_spans = []
            for ring in rings:
                start = len(pending_flat)
                pending_flat.extend(
                    (float(x), float(y)) for x, y in ring.coords)
                ring_spans.append((start, len(pending_flat)))
            pending_frames.append(
                (rec.bid, rec.height_m, single, ring_spans,
                 sub_interior_counts))
            if len(pending_flat) >= _REPROJECT_CHUNK_VERTICES:
                _flush_pending()
        if bulk is not None:
            _flush_pending()
        _emit_progress(progress, 100)
    except PopulationError:
        raise
    except NoCrsBackendError as exc:   # SUBCLASE de CrsError: primero
        raise PopulationError(
            f"3D-GloBFP: no hay backend de CRS para reproyectar el tile a "
            f"{dst} ({exc}); dentro de QGIS el backend se registra solo; "
            "en la CLI instala pyproj.") from exc
    except CrsError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo reproyectar el tile de {src} a {dst} "
            f"({exc}); revisá que ambos CRS sean válidos.") from exc
    except Exception as exc:
        # Último recurso: ValueError de osr ("CRS no válido"), ProjError de
        # pyproj y errores de geometría del ensamblado. PopulationError
        # (ValueError) y CrsError ya se relevaron arriba con mensajes
        # específicos; esto evita que un CRS/fuente rota llegue como
        # traceback crudo al usuario.
        raise PopulationError(
            f"3D-GloBFP: no se pudo reproyectar el tile de {src} a {dst} "
            f"({type(exc).__name__}: {exc}); revisá que ambos CRS sean "
            "válidos.") from exc
    return out


def prepare_globfp_records(inputs, notes, should_cancel=None,
                           bbox_wgs84=None, progress=None):
    """Lee + reproyecta el tile de `inputs.globfp_shp` al CRS de los
    edificios. Devuelve los `GlobfpRecord` listos para `apply_heights`
    o ``None`` si no aplica.

    El CRS geográfico NO aplica alturas: se avisa (nota en `notes`) y se
    omite en lugar de forzar joins en un CRS equivocado. (En la práctica el
    gate CRS-001 de `run_pipeline` ya rechaza el CRS geográfico; el chequeo
    queda para el helper puro y para `validate_population_inputs`.)

    ``should_cancel`` se consulta antes de leer el shapefile y se pasa a
    `reproject_globfp_records` (chequeo periódico durante la reproyección);
    con ``None`` no cambia nada. La lectura del shapefile en sí
    (`read_globfp_shapefile`) es monolítica y no interrumpible: no hay
    chequeos dentro de ella.

    ``bbox_wgs84``: bbox opcional del escenario en WGS84 que se pasa a
    `read_globfp_shapefile` para descartar polígonos fuera del escenario
    antes de construir geometrías; ``None`` mantiene la salida histórica.
    ``progress``: callback opcional ``(pct: int) -> None`` (0..100). En
    TODOS los caminos que retornan (incluidos ``None`` sin tile, CRS
    geográfico y tile vacío) se emite 0 y 100; la lectura ocupa 0..10 y la
    reproyección 10..100 (un early-return la completa a 100).
    """
    notes = notes if notes is not None else []
    if not str(inputs.globfp_shp or "").strip():
        _emit_progress(progress, 0)
        _emit_progress(progress, 100)
        return None
    crs = str(inputs.crs or "").strip()
    if is_geographic_crs(crs):
        notes.append(
            "3D-GloBFP: alturas OMITIDAS: el CRS declarado "
            f"'{crs}' es geográfico (lat/lon) y el join de alturas exige "
            "metros. Reprojectá el escenario a un CRS proyectado y "
            "regenerá los insumos con el tile.")
        _emit_progress(progress, 0)
        _emit_progress(progress, 100)
        return None
    if should_cancel is not None and should_cancel():
        raise PopulationError(POPULATION_CANCELLED_MSG)
    shp_path = resolve_globfp_shp(inputs.globfp_shp)
    read_notes: list[str] = []
    _emit_progress(progress, 0)
    # lectura monolítica (no interrumpible); el chequeo previo evita
    # empezar la lectura si la tarea ya fue cancelada.
    records = read_globfp_shapefile(
        shp_path, height_field="height", notes=read_notes,
        bbox_wgs84=bbox_wgs84)
    notes.extend(read_notes)
    _emit_progress(progress, 10)

    def _mapped(pct):
        if progress is not None:
            _emit_progress(progress, 10 + int(pct * 0.9))

    return reproject_globfp_records(
        records, "EPSG:4326", crs, should_cancel=should_cancel,
        progress=_mapped if progress is not None else None)


def _emit_progress(progress, pct: int) -> None:
    """Emite progreso porcentual si hay callback; un callback roto no frena."""
    if progress is None:
        return
    try:
        progress(int(pct))
    except Exception:  # noqa: BLE001 - el progreso nunca frena nada
        pass


def _scenario_bbox_wgs84(radios, crs, buildings=None):
    """Bbox ``(xmin, ymin, xmax, ymax)`` en WGS84 del escenario completo.

    El escenario es la UNIÓN radios ∪ edificios. Coste O(#geometrías): la
    unión de los bbox se calcula en el CRS PROYECTADO (una llamada a
    ``sp.bounds`` por geometría; NUNCA se transforman los ~1.7M vértices de
    un escenario real) y luego se transforman a WGS84 SOLO 20 puntos
    muestreados del perímetro de ese rectángulo (esquinas + puntos a 0/25/
    50/75/100 % de cada lado), con un margen del 1 % del lado mayor
    (mínimo 1 m) para cubrir la curvatura de la proyección dentro del
    rectángulo. Devuelve ``None`` si no hay geometrías. Se usa para
    descartar en `read_globfp_shapefile` los polígonos del tile GloBFP
    totalmente fuera del escenario ANTES de construir sus geometrías
    shapely. Mismo manejo de ``PopulationError`` que
    `reproject_globfp_records`.
    """
    sp = _shapely_or_raise()
    source = str(crs or "").strip()
    backend = require_backend()
    bulk = getattr(backend, "transform_points", None)
    if not callable(bulk):
        bulk = None
    min_lon = min_lat = math.inf
    max_lon = max_lat = -math.inf
    seen = 0
    pending: list[tuple[float, float]] = []

    def _consume(points, transformed):
        nonlocal min_lon, max_lon, min_lat, max_lat, seen
        for point in transformed:
            lon, lat = float(point[0]), float(point[1])
            if not (math.isfinite(lon) and math.isfinite(lat)):
                raise PopulationError(
                    "3D-GloBFP: el bbox del escenario en WGS84 tiene "
                    "coordenadas no finitas; revisá el CRS del escenario y "
                    "la extensión de los radios y edificios.")
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
        seen += len(points)

    def _flush():
        nonlocal pending
        if not pending:
            return
        points = pending
        pending = []
        if bulk is not None:
            result = bulk(source, "EPSG:4326", points)
            if result is None:          # backend que muta in-place
                result = points
            result = list(result)
            if len(result) != len(points):
                raise PopulationError(
                    "3D-GloBFP: el backend de CRS devolvió "
                    f"{len(result)} coordenadas transformadas para "
                    f"{len(points)} vértices al calcular el bbox del "
                    "escenario; revisá la transformación.")
            _consume(points, result)
        else:
            _consume(points, [
                backend.transform(x, y, source, "EPSG:4326")
                for x, y in points])

    def _add(x, y):
        pending.append((float(x), float(y)))
        if len(pending) >= _REPROJECT_CHUNK_VERTICES:
            _flush()

    def _accumulate_bounds(xmin, ymin, xmax, ymax):
        nonlocal min_x, min_y, max_x, max_y, seen
        seen += 1
        if xmin < min_x:
            min_x = xmin
        if ymin < min_y:
            min_y = ymin
        if xmax > max_x:
            max_x = xmax
        if ymax > max_y:
            max_y = ymax

    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    try:
        for r in radios or ():
            poly = r.polygon
            if poly is None or poly.is_empty:
                continue
            _accumulate_bounds(*sp.bounds(poly))
        for b in buildings or ():
            poly = b.polygon
            if poly is None or poly.is_empty:
                continue
            _accumulate_bounds(*sp.bounds(poly))
        if seen == 0:
            return None
        # margen del 1 % del lado mayor (mínimo 1 m): la distorsión de la
        # proyección puede curvar los bordes del rectángulo en WGS84
        margen = max(0.01 * max(max_x - min_x, max_y - min_y), 1.0)
        min_x -= margen
        min_y -= margen
        max_x += margen
        max_y += margen
        ancho = max_x - min_x
        alto = max_y - min_y
        for f in (0.0, 0.25, 0.5, 0.75, 1.0):
            _add(min_x + f * ancho, min_y)
            _add(min_x + f * ancho, max_y)
            _add(min_x, min_y + f * alto)
            _add(max_x, min_y + f * alto)
        _flush()
    except PopulationError:
        raise
    except NoCrsBackendError as exc:
        raise PopulationError(
            f"3D-GloBFP: no hay backend de CRS para calcular el bbox del "
            f"escenario en WGS84 desde {source!r} ({exc}); dentro de QGIS el "
            "backend se registra solo; en la CLI instala pyproj.") from exc
    except CrsError as exc:
        raise PopulationError(
            f"3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
            f"desde {source!r} ({exc}); revisá que el CRS sea válido.") \
            from exc
    except Exception as exc:  # noqa: BLE001 - backend/CRS roto
        raise PopulationError(
            "3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
            f"desde {source!r} ({type(exc).__name__}: {exc}); revisá que el "
            "CRS sea válido.") from exc
    if seen == 0:
        return None
    eps = 1e-6
    return (min_lon - eps, min_lat - eps,
            max_lon + eps, max_lat + eps)


#: `_coords_look_geographic` se consolidó en `matsimkit.crs.plausible_wgs84`:
#: para coord no vacías, `max(|x|) <= 180 y max(|y|) <= 90` es exactamente
#: `all(plausible_wgs84(x, y))` (mismos bordes inclusivos y NaN ⇒ False).


def _crs_gate(inputs, radios, buildings):
    """CRS-001/CRS-002 en el pipeline puro (no solo en la UI)."""
    if not inputs.crs_confirmed:
        raise PopulationError(
            "CRS-001: la generación exige la confirmación explícita del CRS "
            "proyectado (casilla del diálogo).")
    crs = str(inputs.crs or "").strip()
    if not crs:
        raise PopulationError(
            "CRS-001: falta el CRS proyectado del escenario (por ejemplo "
            "EPSG:9377 o un UTM EPSG:327xx para Argentina).")
    geographic = is_geographic_crs(crs)
    if geographic:
        raise PopulationError(
            f"El CRS '{crs}' es geográfico (lat/lon); MATSim necesita "
            "coordenadas proyectadas en metros (CRS-001). Reprojectá el "
            "escenario o elegí el CRS del proyecto en el diálogo.")
    sp = _shapely_or_raise()
    coords = []
    # la magnitud se evalúa sobre TODO el escenario (radios + edificios): un
    # edificio suelto cerca del origen de un CRS local no decide solo.
    for geom in ([r.polygon for r in radios]
                 + [b.polygon for b in buildings]):
        xmin, ymin, xmax, ymax = sp.bounds(geom)
        coords.append((xmin, ymin))
        coords.append((xmax, ymax))
    if coords and all(
            plausible_wgs84(float(x), float(y)) for x, y in coords):
        raise PopulationError(
            "CRS-002: las coordenadas de los edificios parecen grados "
            "(|x| ≤ 180 y |y| ≤ 90): la capa no está reproyectada al CRS "
            f"'{crs}' declarado. Reprojectá la capa (o fijá el CRS correcto "
            "en el proyecto) y regenerá los insumos.")


#: Mensaje del marcador de cancelación (el diálogo lo muestra tal cual).
POPULATION_CANCELLED_MSG = "Generación de población cancelada."


def _cancel_checker(task):
    """Callable ``() -> bool`` para `should_cancel`, o ``None`` sin task."""
    if task is None:
        return None
    is_cancelled = getattr(task, "isCanceled", None)
    if not callable(is_cancelled):
        return None
    return lambda: bool(is_cancelled())


def _check_cancelled(task) -> None:
    """Aborta el pipeline si el `QgsTask` fue cancelado (hito de etapa).

    Nunca escribe salida a medias: los chequeos de etapa salen ANTES de la
    escritura y `write_population` recibe además `should_cancel`, que se
    consulta INMEDIATAMENTE antes del `os.replace` atómico (si cancela se
    borra el temporal y no queda salida). Una cancelación después del
    reemplazo ya no se observa (la escritura es exitosa; ventana residual
    igual que el swap del tile). Headless (``task=None``) es no-op.
    """
    checker = _cancel_checker(task)
    if checker is not None and checker():
        raise PopulationError(POPULATION_CANCELLED_MSG)


def run_pipeline(inputs, *, rng_seed=None, task=None):
    """ORQUESTADOR del flujo híbrido (datos planos SOLO; hilo de worker).

    Orden: H2b (alturas 3D-GloBFP: `prepare_globfp_records` →
    `apply_heights`) → H2 (`classify_buildings` → `allocate_population`) →
    H4 (semilla degenerada + IPU + CSV canónico) → puente
    (`load_households_csv`) → ubicación de hogares → H3 (destinos
    OD/gravitatorio) → H1 (`write_population`, ``.gz``).

    Las variables INDEC de los radios (`PERSONA_*`/`HOGAR_*`) se resuelven
    con `resolve_indec_dims` en dimensiones de ocupación/estudio/tamaño; sus
    omisiones/notes van a ``report["warnings"]``. Sin variables INDEC el
    resultado es el histórico (semilla uniforme 1-4, planes home únicos).

    ``task``: `QgsTask` opcional para reportar progreso (setProgress) y
    cancelación; nunca se consulta Qt desde aquí salvo esos setters seguros.
    Cancelar en cualquier punto anterior al reemplazo atómico de
    `write_population` deja `PopulationError` sin population.xml.gz; una
    cancelación posterior al replace se considera éxito (ventana residual).

    El bbox GloBFP que se pasa al lector cubre el ESCENARIO COMPLETO
    (unión radios ∪ edificios): un edificio fuera del bbox de radios conserva
    su altura del tile.

    Devuelve ``{"population_path", "report": {"allocation", "counts",
    "warnings", "ipu"}}``. Levanta `PopulationError`/``ValueError``/
    ``OSError`` accionables.
    """
    if rng_seed is None:
        rng_seed = inputs.seed
    rng = random.Random(rng_seed) if rng_seed is not None else None
    should_cancel = _cancel_checker(task)

    def progress(pct, text=""):
        if task is not None:
            try:
                task.setProgress(int(pct))
            except Exception:  # noqa: BLE001 - el progreso nunca frena nada
                pass

    radios = _radios_from_dicts(inputs.radios)
    buildings = _buildings_from_dicts(inputs.buildings)
    pois = _pois_from_dicts(inputs.pois) if inputs.pois else None
    _crs_gate(inputs, radios, buildings)
    _check_cancelled(task)

    # H2b: alturas 3D-GloBFP ANTES de la aptitud (leer el tile +
    # reproyectarlo es puro: worker). Un footprint >500 m² cuya ÚNICA altura
    # viene del tile ya entra a la aptitud con pisos reales (regla >500 m²
    # solo si floors >= 3) y las reglas POI ven los pisos correctos:
    # apply_heights sobre TODOS los edificios, luego classify.
    globfp_notes: list[str] = []
    _check_cancelled(task)
    bbox_wgs84 = None
    if str(inputs.globfp_shp or "").strip():
        crs_name = str(inputs.crs or "").strip()
        if not is_geographic_crs(crs_name):
            # bbox del escenario completo (radios ∪ edificios): apply_heights
            # se aplica a TODOS los edificios, no solo a los que caen en radios
            bbox_wgs84 = _scenario_bbox_wgs84(
                radios, crs_name, buildings=buildings)
    records = prepare_globfp_records(
        inputs, globfp_notes, should_cancel=should_cancel,
        bbox_wgs84=bbox_wgs84,
        progress=lambda pct: progress(int(pct * 0.05)))
    _check_cancelled(task)
    if records is not None:
        enriched, heights_report = apply_heights(
            buildings, records=records)
    else:
        enriched, heights_report = buildings, None
    _check_cancelled(task)

    progress(5, "clasificando edificios")
    # caché de métricas compartido entre etapas (dict LOCAL a esta corrida:
    # sin estado global de módulo); una sola llamada a sp.area por edificio
    metrics_cache: dict = {}
    apt = classify_buildings(enriched, pois, metrics_cache=metrics_cache)
    _check_cancelled(task)

    progress(15, "repartiendo población por edificio")
    result: AllocationResult = allocate_population(
        radios, apt, rng=rng, metrics_cache=metrics_cache)
    _check_cancelled(task)
    alloc_report = {
        f.name: getattr(result.report, f.name)
        for f in dc_fields(result.report)
    }
    building_sources: dict[str, int] = {}
    for building in buildings:
        building_sources[building.source] = \
            building_sources.get(building.source, 0) + 1
    n_buildings = len(buildings)
    buildings_apt = len(apt)
    # referencias muertas tras la asignación: liberar el pico de RAM antes
    # de sintetizar hogares y planes
    del buildings, enriched, records, apt
    _check_cancelled(task)

    # ---- H4: composición -------------------------------------------------
    progress(25, "sintetizando hogares (IPU)")
    variables_by_zone = {r.zone_id: (r.variables or {}) for r in radios}
    indec_spec, indec_notes = resolve_indec_dims(variables_by_zone)
    if indec_spec is not None and not any(
            str(item.get("table") or "households") == "households"
            for item in indec_spec):
        # sin dimensión de hogar la semilla no se puede construir: se agrega
        # el tamaño uniforme por defecto y se conservan las de personas
        indec_spec = tuple(DIMS_DEFAULT) + tuple(indec_spec)
    dims, spec_resolved = build_dims_from_variables(
        variables_by_zone, indec_spec)
    control_notes: list[str] = []
    zones = build_control_zones(radios, spec_resolved, notes=control_notes)
    ipu_report: list[str] = []
    _check_cancelled(task)
    seed = degenerate_seed(zones, dims, rng=rng)
    _check_cancelled(task)
    synthetic = synthesize_population(
        zones, seed, dims, rng=rng, report=ipu_report)
    _check_cancelled(task)
    tmp_dir = tempfile.mkdtemp(prefix="qgis2matsim_pop_")
    try:
        hh_csv, p_csv = write_canonical_csvs(
            synthetic, [m for sh in synthetic for m in sh.members], tmp_dir)
        # ---- puente + ubicación de hogares --------------------------------
        _check_cancelled(task)
        progress(40, "ubicando hogares en edificios")
        households: dict[str, list[PersonDraft]] = drafts_from_households(
            load_households_csv(hh_csv, p_csv))
    finally:
        # el CSV canónico es transitorio: leído (o fallido), se borra
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _check_cancelled(task)
    hh_by_zone: dict[str, list[str]] = {}
    persons_total = 0
    for sh in synthetic:
        hh_by_zone.setdefault(sh.zone_id, []).append(sh.hh_id)
        persons_total += len(sh.members)
    households_total = len(synthetic)
    del synthetic
    _check_cancelled(task)
    places = allocate_households(result, hh_by_zone, rng=rng)
    _check_cancelled(task)

    # ---- H3: actividades ---------------------------------------------------
    progress(60, "asignando destinos")
    _check_cancelled(task)
    od = None
    warnings: list[str] = list(indec_notes) + list(control_notes)
    if str(inputs.od_csv or "").strip():
        od = load_od_matrix(inputs.od_csv)
    elif str(inputs.mode or "auto") == "od":
        raise PopulationError(
            "Modo 'od': falta la ruta del CSV de matriz OD.")
    base_attractors = {
        r.zone_id: float(r.population) for r in radios}
    base_attractors.update(inputs.attractors or {})
    attractor_report = None
    if inputs.attractor_features:
        zones_polygons = {r.zone_id: r.polygon for r in radios}
        _check_cancelled(task)
        weights, attractor_notes, attractor_stats = (
            aggregate_attractor_weights_with_report(
                inputs.attractor_features, zones_polygons))
        _check_cancelled(task)
        # La capa de atractores PISA al campo por zona `attractor_field`
        # donde ambos existen; las zonas sin features conservan el fallback
        # (campo por zona o población del radio).
        attractors = {**base_attractors, **weights}
        attractor_report = dict(attractor_stats)
        warnings.extend(attractor_notes)
    else:
        attractors = base_attractors
    zone_points = representative_points(radios)
    _check_cancelled(task)
    # H3 en streaming hacia H1: `iter_assign_destinations` itera exactamente
    # igual que `assign_destinations` (sorted(places) → personas en orden),
    # así el XML, la secuencia de rng y los estadísticos son idénticos, pero
    # no se materializa la lista de planes (1.45M) en RAM. El wrapper acumula
    # actividades/modos al vuelo para el reporte.
    plan_activities: dict[str, int] = {}
    plan_modes: dict[str, int] = {}
    plan_count = 0
    all_home_only = True

    def _plan_stream():
        nonlocal plan_count, all_home_only
        for plan in iter_assign_destinations(
                places, households, od=od, attractors=attractors,
                zone_points=zone_points, rng=rng, typicals=None,
                should_cancel=should_cancel,
                progress=lambda pct: progress(60 + int(pct * 0.25))):
            plan_count += 1
            if len(plan.plan) != 1:
                all_home_only = False
            for element in plan.plan:
                activity_type = getattr(element, "type", None)
                if activity_type is not None:
                    plan_activities[activity_type] = \
                        plan_activities.get(activity_type, 0) + 1
                    continue
                mode = getattr(element, "mode", None)
                if mode is not None:
                    plan_modes[mode] = plan_modes.get(mode, 0) + 1
            yield plan

    # ---- H1: escritura -----------------------------------------------------
    # El progreso de escritura lo emite el streaming de H3 (60..85 %);
    # no se emite un 85 fijo antes para no retroceder el porcentaje.
    _check_cancelled(task)
    out_dir = str(inputs.out_dir or "").strip()
    if not out_dir:
        raise PopulationError(
            "Falta la carpeta de salida del population.xml.gz.")
    _check_cancelled(task)
    try:
        path = write_population(
            os.path.join(out_dir, "population.xml"), _plan_stream(),
            crs=str(inputs.crs), compression="gz",
            should_cancel=should_cancel)
    except (ActivityAssignmentCancelled, PopulationWriteCancelled) as exc:
        raise PopulationError(POPULATION_CANCELLED_MSG) from exc
    # Sin _check_cancelled posterior: write_population consultó should_cancel
    # justo antes del os.replace atómico; si canceló, no hay salida.
    progress(100, "población escrita")

    counts = {
        "radios": len(radios),
        "buildings": n_buildings,
        "buildings_apt": buildings_apt,
        "households": households_total,
        "persons": persons_total,
        "plans": plan_count,
        "households_ubicados": len(places),
        "od_rows": sum(len(m) for m in (od or {}).values()),
    }
    if not od:
        warnings.append(
            "Sin matriz OD: destinos por modelo gravitario "
            "(d0 = 5 km trabajo / 2 km educación).")
    if plan_count and all_home_only:
        warnings.append(
            "Todos los planes son de actividad única 'home': no hay "
            "empleados ni estudiantes en la semilla (mapeá variables INDEC "
            "de ocupación/estudio para planes con viajes).")
    if ipu_report:
        warnings.extend(ipu_report)
    # notas del reparto (LO-W001/LO-W002) y diagnósticos del IPU (PS-W011/…)
    warnings.extend(alloc_report.get("notes") or ())
    # alturas 3D-GloBFP: notas de lectura (GH-W001..GH-W003) y de la cadena
    warnings.extend(globfp_notes)
    if heights_report is not None:
        warnings.extend(heights_report.notes)
    if alloc_report.get("radios_without_aptos"):
        warnings.append(
            "Radios sin edificios aptos (fallbacks §5.4): "
            f"{', '.join(alloc_report['radios_without_aptos'][:20])}"
            f"{'…' if len(alloc_report['radios_without_aptos']) > 20 else ''}")
    warnings.extend(getattr(inputs, "extraction_warnings", ()) or ())

    report = {
        "allocation": alloc_report,
        "counts": counts,
        "warnings": warnings,
        "ipu": ipu_report,
        "spec_dims": {name: spec["table"] for name, spec
                      in spec_resolved.items()},
        "heights": dict(heights_report.height_sources)
        if heights_report is not None else {},
        "plan_summary": {
            "plans": plan_count,
            "activities": plan_activities,
            "modes": plan_modes,
        },
        "building_sources": building_sources,
    }
    if attractor_report is not None:
        report["attractors"] = attractor_report
    return {
        "population_path": path,
        "report": report,
    }
