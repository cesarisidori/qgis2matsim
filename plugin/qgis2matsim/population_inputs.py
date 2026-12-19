"""Insumos planos del pipeline de población y su validación.

Parte de la partición de `population_logic.py` (fachada): `PopulationInputs`
es el contrato entre la extracción GUI (`population_actions.py`) y el worker
puro (`run_pipeline`); `validate_population_inputs` devuelve errores
accionables (CRS-001/002, insumos faltantes, modo/OD coherentes) y nunca
levanta.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from matsimkit.crs import is_geographic_crs

# --------------------------------------------------------------------------- #
# Entradas y validación
# --------------------------------------------------------------------------- #

#: Modos de asignación de destinos (fuente única con el diálogo y
#: `run_pipeline`): ``"auto"`` (usa OD si existe, sino gravitario) u
#: ``"od"`` (exige matriz).
_MODES = ("auto", "od")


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


