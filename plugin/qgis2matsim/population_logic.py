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
from dataclasses import fields as dc_fields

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
# Fachada: re-export de los módulos temáticos (partición en curso)
# --------------------------------------------------------------------------- #

from .population_inputs import (
    PopulationInputs,
    validate_population_inputs,
)
from .population_settings import (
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
from .population_ipu import (
    DIMS_DEFAULT,
    INDEC_DIMS_SPEC,
    INDEC_VARIABLE_PREFIXES,
    build_control_zones,
    build_dims_from_variables,
    resolve_indec_dims,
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
    prepare_globfp_records,
    read_globfp_shapefile,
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
