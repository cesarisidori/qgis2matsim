"""Ajustes persistidos y errores del flujo de población.

Parte de la partición de `population_logic.py` (fachada): claves
``QGIS2MATSim/population/*`` (+ ``QGIS2MATSim/globfp/*``), `PopulationError`,
parseo/guarda de un ``QgsSettings``-like (`stored_population_settings` /
`save_population_settings`) y `suggest_zone_fields` (auto-detección de
campos de zonas en dos tiers). Sin Qt: la llamante pasa el objeto
``settings`` (mismo patrón que `toolchain_logic`).
"""

from __future__ import annotations

from matsimkit.textnorm import normalize_key

from .population_inputs import _MODES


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


