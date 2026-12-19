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

Partición en módulos temáticos: este archivo es la FACHADA y solo
re-exporta; la implementación vive en los módulos hermanos del paquete:

- `population_settings.py`: `PopulationError`, claves/ajustes
  persistidos del dominio ``population/`` (y ``globfp/``) y
  `suggest_zone_fields` (auto-detección de campos de zonas).
- `population_inputs.py`: `PopulationInputs`, `_MODES` y
  `validate_population_inputs` (CRS-001).
- `population_ipu.py`: variables INDEC → dimensiones del IPU y zonas de
  control (H4).
- `population_globfp_source.py`: índice de tiles 3D-GloBFP (figshare),
  red endurecida (`_open_url`), caché, `validate_bbox` y
  `resolve_globfp_shp`.
- `population_globfp_reproject.py`: reproyección del tile por chunks,
  `prepare_globfp_records`, `_scenario_bbox_wgs84`,
  `_shapely_or_raise`/`_from_wkt` y `POPULATION_CANCELLED_MSG`.
- `population_entities.py`: dicts planos → `Radio`/`Building`/`Poi`,
  `representative_points` y `drafts_from_households`.
- `population_pipeline.py`: `run_pipeline` + `_crs_gate` + cancelación.

Los tests parchean el MÓDULO DUEÑO del call-site (p. ej.
``population_globfp_source.fetch_globfp_index``),
``population_pipeline.iter_assign_destinations``, no esta fachada.
"""

from __future__ import annotations

import json
import os

from .population_entities import (
    _TRUTHY,
    _buildings_from_dicts,
    _pois_from_dicts,
    _radios_from_dicts,
    drafts_from_households,
    representative_points,
)
from .population_globfp_reproject import (
    POPULATION_CANCELLED_MSG,
    _REPROJECT_CHUNK_VERTICES,
    _assemble_reprojected_record,
    _emit_progress,
    _from_wkt,
    _scenario_bbox_wgs84,
    _shapely_or_raise,
    _xform_flat_chunks,
    _xform_ring,
    _xform_rings,
    GlobfpRecord,
    prepare_globfp_records,
    read_globfp_shapefile,
    require_backend,
    reproject_globfp_records,
)
from .population_globfp_source import (
    FIGSHARE_API,
    GLOBFP_ALLOWED_HOSTS,
    GLOBFP_ARTICLE_IDS,
    GLOBFP_CACHE_TTL_S,
    GLOBFP_MAX_SCAN_DIRS,
    GLOBFP_README_URL,
    GLOBFP_REDIRECT_HOST_SUFFIXES,
    GLOBFP_USER_AGENT,
    _GlobfpRedirectHandler,
    _globfp_shp_candidates,
    _open_url,
    _overlap,
    cached_globfp_index,
    fetch_globfp_index,
    globfp_cache_path,
    globfp_tile_for_bbox,
    globfp_tiles_for_bbox,
    parse_globfp_index,
    resolve_globfp_shp,
    validate_bbox,
    validate_globfp_download_url,
    validate_globfp_redirect_url,
)
from .population_inputs import (
    _MODES,
    PopulationInputs,
    validate_population_inputs,
)
from .population_ipu import (
    DEFAULT_HH_SIZE_MEAN,
    DIMS_DEFAULT,
    INDEC_DIMS_SPEC,
    INDEC_VARIABLE_PREFIXES,
    _complete_marginals,
    _label_matches,
    _largest_remainder_ints,
    build_control_zones,
    build_dims_from_variables,
    resolve_indec_dims,
)
from .population_pipeline import (
    _cancel_checker,
    _check_cancelled,
    _crs_gate,
    aggregate_attractor_weights_with_report,
    is_geographic_crs,
    iter_assign_destinations,
    run_pipeline,
)
from .population_settings import (
    _KEY_BASE,
    _fold_field_alias,
    KEY_ATTRACTOR_CAPACITY_FIELD,
    KEY_ATTRACTOR_CATEGORY_FIELD,
    KEY_ATTRACTORS_LAYER,
    KEY_BUILDINGS_SOURCE,
    KEY_GLOBFP_LAST_DIR,
    KEY_GLOBFP_LAST_SHP,
    KEY_GLOBFP_SHP,
    KEY_HEIGHT_FIELD,
    KEY_HOUSEHOLDS_FIELD,
    KEY_MODE,
    KEY_OD_CSV,
    KEY_OUTPUT_DIR,
    KEY_POIS_LAYER,
    KEY_POI_CATEGORY_FIELD,
    KEY_POPULATION_FIELD,
    KEY_POPULATION_MODE,
    KEY_RADIOS_LAYER,
    KEY_SEED,
    KEY_USE_GLOBFP,
    KEY_ZONE_FIELD,
    POPULATION_MODES,
    POPULATION_MODE_DENSITY_HA,
    POPULATION_MODE_DENSITY_KM2,
    POPULATION_MODE_POPULATION,
    POPULATION_SETTINGS_KEYS,
    PopulationError,
    parse_setting_bool,
    save_population_settings,
    stored_population_settings,
    suggest_zone_fields,
)

__all__ = [
    "FIGSHARE_API",
    "GLOBFP_ALLOWED_HOSTS",
    "GLOBFP_ARTICLE_IDS",
    "GLOBFP_CACHE_TTL_S",
    "GLOBFP_MAX_SCAN_DIRS",
    "GLOBFP_README_URL",
    "GLOBFP_REDIRECT_HOST_SUFFIXES",
    "GLOBFP_USER_AGENT",
    "GlobfpRecord",
    "INDEC_DIMS_SPEC",
    "INDEC_VARIABLE_PREFIXES",
    "KEY_ATTRACTOR_CAPACITY_FIELD",
    "KEY_ATTRACTOR_CATEGORY_FIELD",
    "KEY_ATTRACTORS_LAYER",
    "KEY_BUILDINGS_SOURCE",
    "KEY_GLOBFP_LAST_DIR",
    "KEY_GLOBFP_LAST_SHP",
    "KEY_GLOBFP_SHP",
    "KEY_HEIGHT_FIELD",
    "KEY_HOUSEHOLDS_FIELD",
    "KEY_MODE",
    "KEY_OD_CSV",
    "KEY_OUTPUT_DIR",
    "KEY_POIS_LAYER",
    "KEY_POI_CATEGORY_FIELD",
    "KEY_POPULATION_FIELD",
    "KEY_POPULATION_MODE",
    "KEY_RADIOS_LAYER",
    "KEY_SEED",
    "KEY_USE_GLOBFP",
    "KEY_ZONE_FIELD",
    "DEFAULT_HH_SIZE_MEAN",
    "DIMS_DEFAULT",
    "POPULATION_CANCELLED_MSG",
    "POPULATION_MODES",
    "POPULATION_MODE_DENSITY_HA",
    "POPULATION_MODE_DENSITY_KM2",
    "POPULATION_MODE_POPULATION",
    "POPULATION_SETTINGS_KEYS",
    "PopulationError",
    "PopulationInputs",
    "_GlobfpRedirectHandler",
    "_KEY_BASE",
    "_MODES",
    "_REPROJECT_CHUNK_VERTICES",
    "_TRUTHY",
    "_assemble_reprojected_record",
    "_buildings_from_dicts",
    "_cancel_checker",
    "_check_cancelled",
    "_complete_marginals",
    "_crs_gate",
    "_emit_progress",
    "_fold_field_alias",
    "_from_wkt",
    "_globfp_shp_candidates",
    "_label_matches",
    "_largest_remainder_ints",
    "_open_url",
    "_overlap",
    "_pois_from_dicts",
    "_radios_from_dicts",
    "_scenario_bbox_wgs84",
    "_shapely_or_raise",
    "_xform_flat_chunks",
    "_xform_ring",
    "_xform_rings",
    "aggregate_attractor_weights_with_report",
    "build_control_zones",
    "build_dims_from_variables",
    "cached_globfp_index",
    "drafts_from_households",
    "fetch_globfp_index",
    "globfp_cache_path",
    "globfp_tile_for_bbox",
    "globfp_tiles_for_bbox",
    "is_geographic_crs",
    "iter_assign_destinations",
    "json",
    "os",
    "parse_globfp_index",
    "parse_setting_bool",
    "prepare_globfp_records",
    "read_globfp_shapefile",
    "representative_points",
    "require_backend",
    "resolve_globfp_shp",
    "resolve_indec_dims",
    "reproject_globfp_records",
    "run_pipeline",
    "save_population_settings",
    "stored_population_settings",
    "suggest_zone_fields",
    "validate_bbox",
    "validate_globfp_download_url",
    "validate_globfp_redirect_url",
    "validate_population_inputs",
]
