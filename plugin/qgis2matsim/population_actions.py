"""Acciones GUI del flujo de población (Hito H5) y de alturas 3D-GloBFP (D-2).

Dos acciones en el submenú «Datos» (patrón `eqasim_actions.py`):

1. «Generar población (flujo propio)…»: diálogo de insumos (radios, edificios,
   POIs, OD, CRS-001, salida). La EXTRACCIÓN de capas QGIS ocurre AQUÍ, en el
   hilo GUI, ANTES del worker: geometrías a WKT ya reproyectadas al CRS del
   proyecto, campos a valores planos. El worker
   (`population_logic.run_pipeline`, datos puros) corre vía
   `TaskHost._submit_task` (retiene la tarea en `_ACTIVE_TASKS` hasta
   terminarla); `done()`/`fail()` tocan Qt en el hilo GUI y TOLERAN que el
   diálogo ya se haya cerrado (nunca un `QMessageBox` sobre C++ borrado).
   NUNCA se pasa un `QgsVectorLayer` al worker (no es thread-safe).
2. «Descargar alturas 3D-GloBFP…»: dado un bbox (validado ANTES de tocar la
   red), baja el índice de figshare con caché en disco (TTL 24 h), elige el
   tile con mayor solapamiento (`globfp_tile_for_bbox`, puro), baja el ZIP
   con `urllib` en el worker y lo descomprime con `zipfile` en una carpeta
   TEMPORAL hermana que luego intercambia (swap con backup) por la definitiva
   (el ZIP se elimina tras extraer; `ZipFile.extract` de la stdlib neutraliza
   miembros con `../` y una cancelación descarta el temporal sin tocar el
   tile previo). La cancelación del worker termina en `_cancelled()` (nunca
   en un error crítico del log) y borra el ZIP parcial. Devuelve la ruta del
   SHP para usarlo como fuente de alturas.
   H2b está cableado en `population_logic.run_pipeline`: el tile descargado
   se lee con `read_globfp_shapefile`, se reproyecta al CRS del escenario y
   `apply_heights` se aplica ANTES de la aptitud (la acción de descarga solo
   obtiene y resuelve el .shp del tile).

Los dos diálogos exponen `shutdown()`: cancela la tarea en vuelo, DETACHA
sus callbacks y libera la referencia, de modo que `unload()` pueda
`deleteLater` sin tocar una tarea viva ni un C++ borrado.
"""

from __future__ import annotations

import gzip
import math
import os
import shutil
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from qgis.core import (Qgis, QgsCoordinateReferenceSystem,
                       QgsCoordinateTransform, QgsMapLayerProxyModel,
                       QgsMessageLog, QgsProject, QgsSettings, QgsTask)
from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog,
                                 QDialogButtonBox, QFormLayout, QGroupBox,
                                 QLabel, QLineEdit, QMessageBox,
                                 QPlainTextEdit, QPushButton, QSpinBox,
                                 QVBoxLayout)
from qgis.gui import (QgsFieldComboBox, QgsFileWidget, QgsMapLayerComboBox)

from .plugin_tasks import _CallbackTask
from .qt_compat import GEOMETRY_POLYGON, standard_button, standard_icon
from .population_logic import (
    INDEC_VARIABLE_PREFIXES,
    PopulationError,
    PopulationInputs,
    cached_globfp_index,
    globfp_tile_for_bbox,
    KEY_GLOBFP_LAST_DIR,
    KEY_GLOBFP_LAST_SHP,
    KEY_GLOBFP_SHP,
    KEY_USE_GLOBFP,
    POPULATION_MODE_DENSITY_HA,
    POPULATION_MODE_DENSITY_KM2,
    POPULATION_MODE_POPULATION,
    POPULATION_MODES,
    GLOBFP_ALLOWED_HOSTS,
    _open_url,
    parse_setting_bool,
    resolve_globfp_shp,
    save_population_settings,
    stored_population_settings,
    suggest_zone_fields,
    validate_bbox,
    validate_globfp_download_url,
    validate_population_inputs,
)

#: ObjectName de la acción (contrato de integración con `mainPlugin.py`).
POPULATION_ACTION = "qgis2matsimPopulationGenerate"
GLOBFP_ACTION = "qgis2matsimGlobfpDownload"

#: Título exacto de las acciones y submenú donde se registran («Datos»).
ACTION_TITLE = "Generar población (flujo propio)…"
GLOBFP_TITLE = "Descargar alturas 3D-GloBFP…"
ACTION_GROUP = "Datos"

#: Atributos de diálogo que `unload()` debe liberar.
DIALOG_ATTRS = ("population_dialog", "globfp_dialog")

LOG_TAG = "QGIS2MATSim/población"

#: Ajuste propio de caché de la descarga GloBFP (las rutas `last_dir`/
#: `last_shp` viven en `population_logic`, fuente única).
KEY_GLOBFP_CACHE_DIR = "QGIS2MATSim/globfp/cache_dir"

#: Filtro del selector de CSV OD.
OD_FILTER = "CSV (*.csv);;Todos los archivos (*)"

#: Filtro del selector del tile 3D-GloBFP.
GLOBFP_SHP_FILTER = "Shapefile (*.shp);;Todos los archivos (*)"

#: Límites de seguridad para descomprimir el ZIP de un tile 3D-GloBFP
#: (protección contra zip bombs). Un tile real ronda los ~100 MB comprimidos
#: y sus 5 miembros de shapefile descomprimidos quedan muy por debajo de
#: estos topes; 2 GiB y 500 archivos son holgados para el formato legítimo.
GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
GLOBFP_ZIP_MAX_FILES = 500

#: Extensiones de shapefile que se extraen del ZIP; el resto de miembros se
#: ignora (nunca se escriben a disco).
GLOBFP_ZIP_SHAPEFILE_EXTENSIONS = (".shp", ".dbf", ".shx", ".prj", ".cpg")

#: Tamaño de lectura del stream de cada miembro en `_unzip` (1 MiB).
#: Constante de módulo para poder achicarla en tests del tope streaming.
GLOBFP_UNZIP_CHUNK_BYTES = 1024 * 1024

#: Tolerancia al comparar el tamaño descargado con ``info["size"]`` del
#: índice 3D-GloBFP: 1 % del tamaño esperado con un mínimo de 1 KiB (margen
#: razonable por diferencias de metadatos/red en tiles chicos; un desvío
#: mayor indica descarga truncada o URL equivocada).
GLOBFP_SIZE_TOLERANCE_RATIO = 0.01
GLOBFP_SIZE_TOLERANCE_MIN_BYTES = 1024


def default_globfp_shp(settings) -> str:
    """Ruta default del tile 3D-GloBFP para el diálogo de población.

    Fuente: ``QGIS2MATSim/globfp/last_dir`` (la carpeta destino de la
    última descarga). Si hay una subcarpeta ``tile_<grid_id>`` con su
    .shp (o un único .shp en la carpeta), se devuelve esa ruta; cualquier
    carpeta ambigua o vacía ⇒ ``""`` (el usuario elige a mano).
    """
    last = str(settings.value(KEY_GLOBFP_LAST_DIR, "") or "")
    if not last or not os.path.isdir(last):
        return ""
    try:
        return resolve_globfp_shp(last)
    except PopulationError:
        return ""


def resolve_default_globfp_shp(saved_shp, last_shp, settings) -> str:
    """Default del tile 3D-GloBFP para el diálogo: prioridad

    ``globfp_shp`` guardada (SOLO si existe en disco: .shp o carpeta, el
    contrato acepta ambas) → ``last_shp`` (.shp concreto del último tile
    descargado, si existe) → default resuelto desde ``globfp/last_dir``.
    Una ruta guardada que ya no existe no pisa el tile nuevo de la
    última descarga.
    """
    saved = str(saved_shp or "")
    if saved and (os.path.isfile(saved) or os.path.isdir(saved)):
        return saved
    last = str(last_shp or "")
    if last and os.path.isfile(last):
        return last
    return default_globfp_shp(settings)


def _plan_mode_counts(population_path):
    """Cuenta planes, actividades y modos leyendo el XML (fallback GUI).

    Usado por `_show_done` cuando el reporte de `run_pipeline` no trae
    `plan_summary` (p. ej. un resultado mínimo en tests). Devuelve
    ``{"plans", "activities", "modes"}`` o ``None`` si no se pudo leer.
    """
    path = str(population_path or "")
    if not path or not os.path.isfile(path):
        return None
    activities: dict[str, int] = {}
    modes: dict[str, int] = {}
    plans = 0
    try:
        opener = gzip.open if path.lower().endswith(".gz") else open
        with opener(path, "rb") as fh:
            for _event, elem in ET.iterparse(fh, events=("end",)):
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "plan":
                    plans += 1
                elif tag == "activity":
                    kind = elem.get("type") or ""
                    activities[kind] = activities.get(kind, 0) + 1
                elif tag == "leg":
                    mode = elem.get("mode") or ""
                    modes[mode] = modes.get(mode, 0) + 1
                elem.clear()
    except (OSError, EOFError, ET.ParseError):
        return None
    return {"plans": plans, "activities": activities, "modes": modes}


def _file_widget(directory=False, filter_text=""):
    widget = QgsFileWidget()
    widget.setStorageMode(
        QgsFileWidget.StorageMode.GetDirectory if directory
        else QgsFileWidget.StorageMode.GetFile)
    if filter_text:
        widget.setFilter(filter_text)
    return widget


def _layer_combo(geom_filter=None):
    combo = QgsMapLayerComboBox()
    combo.setAllowEmptyLayer(True)
    filters = geom_filter or getattr(
        QgsMapLayerProxyModel, "Filter", QgsMapLayerProxyModel).VectorLayer
    combo.setFilters(filters)
    return combo


def _field_combo(optional=False):
    combo = QgsFieldComboBox()
    if optional:
        combo.setAllowEmptyFieldName(True)
    return combo


class PopulationPipelineTask(_CallbackTask):
    """`QgsTask` del worker puro: ``work`` = `run_pipeline` (datos planos).

    `done`/`fail` los entrega el llamante (hilo GUI); la clase existe para
    dar nombre a la tarea en el registro de tareas de QGIS.
    """

    def __init__(self, inputs, done, fail):
        super().__init__(
            ACTION_TITLE, lambda task: run_pipeline_with_progress(
                inputs, task), done, fail)


def run_pipeline_with_progress(inputs, task=None):
    """Worker puro con progreso; nunca toca Qt salvo `setProgress`."""
    from .population_logic import run_pipeline

    return run_pipeline(inputs, rng_seed=None, task=task)


# --------------------------------------------------------------------------- #
# Extracción de capas (hilo GUI) → datos planos
# --------------------------------------------------------------------------- #


def _field_value(feature, name, cast):
    """Valor de campo con cast tolerante; ``None`` si falta, es NULL o falla.

    El cast puede fallar por datos sucios del insumo (texto en una columna
    numérica): se acota a ESTE feature, nunca al proceso.
    """
    if not name:
        return None
    try:
        value = feature[name]
    except Exception:  # noqa: BLE001 - campo inexistente o esquema cambiado
        return None
    if value is None:
        return None
    try:
        return cast(value)
    except Exception:  # noqa: BLE001 - dato sucio: feature acotado
        return None


def _transform_for(layer):
    """Transformador capa → CRS del proyecto (o ``None`` si ya coincide).

    Un CRS de capa INVÁLIDO es error (no se adivina): la población quedaría
    desplazada en silencio.
    """
    project_crs = QgsProject.instance().crs()
    layer_crs = layer.crs()
    if not layer_crs.isValid():
        raise PopulationError(
            f"La capa '{layer.name()}' tiene CRS inválido: asignale un CRS "
            "en el proyecto antes de generar población.")
    if not project_crs.isValid() \
            or layer_crs.authid() == project_crs.authid():
        return None
    return QgsCoordinateTransform(layer_crs, project_crs,
                                  QgsProject.instance())


def _straighten_geometry(geometry):
    """Segmenta curvas (CircularString/CurvePolygon) en sitio si hace falta.

    Devuelve ``False`` si la geometría requiere segmentarse y no se pudo
    convertir (fallback: el feature se salta con warning contado).
    """
    requires = getattr(
        geometry, "requiresConversionToStraightSegments", None)
    try:
        curved = bool(requires()) if callable(requires) else False
    except Exception:  # noqa: BLE001
        curved = False
    if not curved:
        return True
    convert = getattr(geometry, "convertToStraightSegment", None)
    if not callable(convert):
        return False
    try:
        convert()
    except Exception:  # noqa: BLE001 - conversión fallida
        return False
    after = getattr(
        geometry, "requiresConversionToStraightSegments", None)
    try:
        return not bool(after()) if callable(after) else True
    except Exception:  # noqa: BLE001
        return True


def _geometry_in_project(feature, transform):
    """Geometría del feature en el CRS del proyecto (o ``None`` si inválida)."""
    geometry = feature.geometry()
    if geometry is None or geometry.isEmpty():
        return None
    if transform is not None:
        try:
            geometry.transform(transform)
        except Exception:  # noqa: BLE001 - geometría fuera del área del CRS
            return None
    if not _straighten_geometry(geometry):
        return None
    return geometry


def _wkt_of_geometry(feature, transform):
    """WKT del punto/polígono del feature, reproyectado al CRS del proyecto."""
    geometry = _geometry_in_project(feature, transform)
    if geometry is None:
        return None
    return geometry.constGet().asWkt()


def _default_variable_fields(layer):
    """Allowlist default de variables censales: campos de la capa cuyo nombre
    empieza con `INDEC_VARIABLE_PREFIXES` (``PERSONA_``/``HOGAR_``)."""
    if layer is None:
        return ()
    return tuple(
        str(name) for name in layer.fields().names()
        if str(name).startswith(INDEC_VARIABLE_PREFIXES))


def extract_radios(layer, *, zone_field, population_field,
                   households_field="", attractor_field="",
                   variables_fields=None,
                   population_mode=POPULATION_MODE_POPULATION):
    """Radios → dicts planos (GUI): zone_id, population, variables y WKT.

    SOLO los campos listados en ``variables_fields`` pasan como variables
    del censo (allowlist explícita: nada de passthrough silencioso). Si
    ``variables_fields`` es ``None`` (default), la allowlist son los campos
    de la capa que empiezan con `INDEC_VARIABLE_PREFIXES` (``PERSONA_`` /
    ``HOGAR_``); el caller puede pasar su propia lista para reemplazarla.
    Los campos mapeados a otros roles (``zone_field``, ``population_field``,
    ``households_field``, ``attractor_field``) nunca pasan como variables.
    `run_pipeline` resuelve esas variables INDEC en dimensiones del IPU con
    `resolve_indec_dims` (sin variables INDEC: semilla degenerada uniforme
    1-4 y planes home únicos).

    ``population_mode``: ``"population"`` (default, el campo se castea a int)
    o ``"density_ha"`` / ``"density_km2"`` (el campo es densidad y
    ``population = densidad × área_m² / 10000`` o ``/ 1e6``, redondeada a
    entero; el área es la del polígono ya en el CRS del proyecto). Densidad
    no numérica/negativa o área ≤ 0 ⇒ warning contado y ``population=None``
    (el pipeline lo reporta como insumo faltante, igual que hoy).

    Devuelve ``(rows, attractors, warnings)``; un feature sin geometría
    válida o sin zone_id NO se descarta en silencio: queda contado en
    ``warnings``.
    """
    if population_mode not in POPULATION_MODES:
        raise PopulationError(
            f"Modo de población desconocido: {population_mode!r}.")
    if variables_fields is None:
        variables_fields = _default_variable_fields(layer)
    rows, attractors, warnings = [], {}, []
    transform = _transform_for(layer)
    dropped_geo = dropped_id = 0
    invalid_density = invalid_area = overflow_density = 0
    mapped = {zone_field, population_field, households_field,
              attractor_field}
    density_mode = population_mode != POPULATION_MODE_POPULATION
    for feature in layer.getFeatures():
        geometry = _geometry_in_project(feature, transform)
        if geometry is None:
            dropped_geo += 1
            continue
        wkt = geometry.constGet().asWkt()
        zone_id = _field_value(feature, zone_field, str)
        if not zone_id:
            dropped_id += 1
            continue
        if not density_mode:
            population = _field_value(feature, population_field, int)
        else:
            density = _field_value(feature, population_field, float)
            if (density is None or not math.isfinite(density)
                    or density < 0):
                invalid_density += 1
                population = None
            else:
                area_m2 = float(geometry.area())
                if not math.isfinite(area_m2) or area_m2 <= 0:
                    invalid_area += 1
                    population = None
                else:
                    divisor = 10000.0 \
                        if population_mode == POPULATION_MODE_DENSITY_HA \
                        else 1_000_000.0
                    product = density * area_m2
                    if not math.isfinite(product):
                        overflow_density += 1
                        population = None
                    else:
                        population = int(round(product / divisor))
        variables = {}
        for name in variables_fields or ():
            if name in mapped or name in variables:
                continue
            value = _field_value(feature, name, float)
            if value is not None:
                variables[name] = value
        row = {
            "zone_id": zone_id,
            "population": population,
            "wkt": wkt,
            "variables": variables,
        }
        hh = _field_value(feature, households_field, int)
        if hh is not None:
            row["households"] = hh
        if attractor_field:
            attractor = _field_value(feature, attractor_field, float)
            if attractor is not None:
                attractors[zone_id] = attractor
        rows.append(row)
    if dropped_geo:
        warnings.append(
            f"{dropped_geo} radio(s) sin geometría válida (fuera del área "
            "del CRS o vacíos): se saltan y quedan en el reporte.")
    if dropped_id:
        warnings.append(
            f"{dropped_id} radio(s) sin {zone_field!r} (valor vacío): se "
            "saltan y quedan en el reporte.")
    if invalid_density:
        warnings.append(
            f"{invalid_density} radio(s) con densidad no numérica o negativa: "
            "population vacía (se reporta y el pipeline la rechaza).")
    if invalid_area:
        warnings.append(
            f"{invalid_area} radio(s) con área ≤ 0 para densidad: population "
            "vacía (se reporta y el pipeline la rechaza).")
    if overflow_density:
        warnings.append(
            f"{overflow_density} radio(s) con densidad×área no finita: "
            "population vacía (se reporta y el pipeline la rechaza).")
    return rows, attractors, warnings


def _counts_summary(counts, *fixed_keys) -> str:
    """Línea ``clave=valor`` de un dict de conteos: primero las claves fijas
    (home/work/education, walk/car) y después CUALQUIER otra clave con
    conteo > 0 (actividades o modos nuevos del writer, sin editar la UI)."""
    parts = [f"{key}={int((counts or {}).get(key, 0) or 0)}"
             for key in fixed_keys]
    extras = sorted(
        (key, value) for key, value in (counts or {}).items()
        if key not in fixed_keys and int(value or 0) > 0)
    parts.extend(f"{key}={int(value or 0)}" for key, value in extras)
    return ", ".join(parts)


def extract_buildings(layer, *, height_field="", floors_field=""):
    """Edificios → dicts planos (GUI): bid (feature id), height_m, floors y
    WKT. Un feature sin geometría queda contado en ``warnings``.

    ``source``: si la capa trae un campo ``source`` (búsqueda
    CASE-INSENSITIVE: ``source``/``SOURCE``/``Source``) se copia limitado a
    valores conocidos (``overture`` → ``"overture"``; cualquier otro valor
    o vacío → ``"user"``); sin campo ``source`` → ``"user"``. Así el reporte
    de atribución ODbL refleja la fuente real de los edificios.
    """
    rows, warnings = [], []
    transform = _transform_for(layer)
    field_names = {name.lower(): name
                   for name in layer.fields().names()}
    source_field = field_names.get("source")
    has_source = source_field is not None
    dropped = 0
    for feature in layer.getFeatures():
        wkt = _wkt_of_geometry(feature, transform)
        if wkt is None:
            dropped += 1
            continue
        source = "user"
        if has_source:
            raw_source = _field_value(feature, source_field, str)
            if str(raw_source or "").strip().lower() == "overture":
                source = "overture"
        rows.append({
            "bid": f"F{feature.id()}",
            "wkt": wkt,
            "height_m": _field_value(feature, height_field, float),
            "floors": _field_value(feature, floors_field, int),
            "source": source,
        })
    if dropped:
        warnings.append(
            f"{dropped} edificio(s) sin geometría válida: se saltan y "
            "quedan en el reporte.")
    return rows, warnings


def extract_pois(layer, *, category_field=""):
    """POIs → dicts planos (GUI): category y WKT (punto)."""
    rows, warnings = [], []
    transform = _transform_for(layer)
    dropped = 0
    for feature in layer.getFeatures():
        wkt = _wkt_of_geometry(feature, transform)
        if wkt is None:
            dropped += 1
            continue
        rows.append({
            "category": _field_value(feature, category_field, str) or "other",
            "wkt": wkt,
        })
    if dropped:
        warnings.append(f"{dropped} POI(s) sin geometría: se saltan.")
    return rows, warnings


def extract_attractors(layer, *, category_field="", capacity_field=""):
    """Atractores → dicts planos (GUI): category, capacity?, area_m2?, WKT.

    Allowlist explícita: solo ``category_field`` y ``capacity_field`` se
    leen del feature (nada de passthrough silencioso). Categoría vacía ⇒
    ``"other"``. ``capacity_field`` vacío ⇒ no se lee; valor no numérico,
    no finito o ≤ 0 ⇒ se omite ``capacity`` con warning contado (la cadena
    de pesos pura sigue sin capacity). Polígonos incluyen ``area_m2`` en el
    CRS del proyecto; puntos no. Features sin geometría se saltan con
    warning contado.
    """
    rows, warnings = [], []
    transform = _transform_for(layer)
    dropped_geo = nonnumeric_capacity = 0
    layer_fields = set(layer.fields().names())
    if category_field and category_field not in layer_fields:
        warnings.append(
            f"Aviso: el campo '{category_field}' no existe en la capa "
            f"'{layer.name()}': se ignora (categoría 'other').")
        category_field = ""
    if capacity_field and capacity_field not in layer_fields:
        warnings.append(
            f"Aviso: el campo '{capacity_field}' no existe en la capa "
            f"'{layer.name()}': se ignora (se usa la cadena sin capacity).")
        capacity_field = ""
    for feature in layer.getFeatures():
        geometry = _geometry_in_project(feature, transform)
        if geometry is None:
            dropped_geo += 1
            continue
        row = {
            "category": (
                str(_field_value(feature, category_field, str) or "")
                .strip() or "other"),
            "wkt": geometry.constGet().asWkt(),
        }
        is_polygon = geometry.type() == GEOMETRY_POLYGON
        if is_polygon:
            row["area_m2"] = float(geometry.area())
        if capacity_field:
            raw_capacity = None
            try:
                raw_capacity = feature[capacity_field]
            except Exception:  # noqa: BLE001 - campo ausente
                raw_capacity = None
            if raw_capacity is not None and str(raw_capacity).strip() != "":
                try:
                    capacity = float(raw_capacity)
                except (TypeError, ValueError):
                    capacity = None
                if (capacity is not None and math.isfinite(capacity)
                        and capacity > 0):
                    row["capacity"] = capacity
                else:
                    nonnumeric_capacity += 1
        rows.append(row)
    if dropped_geo:
        warnings.append(
            f"{dropped_geo} atractor(es) sin geometría: se saltan.")
    if nonnumeric_capacity:
        warnings.append(
            f"{nonnumeric_capacity} atractor(es) con capacity no numérica o "
            "≤ 0: se ignora capacity y se usa la cadena sin capacity.")
    return rows, warnings


def _crs_is_geographic(crs) -> bool:
    """Aviso GUI de CRS geográfico (pattern `project_actions`)."""
    type_fn = getattr(crs, "type", None)
    if type_fn is None:
        return crs.isGeographic()
    try:
        return type_fn() == Qgis.CrsType.Geographic
    except Exception:  # noqa: BLE001 - deriva de API: aproximación segura
        return crs.isGeographic()


# --------------------------------------------------------------------------- #
# Diálogo principal
# --------------------------------------------------------------------------- #

#: Campos que el diálogo restaura/guarda (todos los combos de campos).
_FIELD_WIDGETS = ("zoneField", "populationField", "householdsField",
                  "attractorField", "heightField", "floorsField",
                  "poiCategoryField", "attractorCategoryField",
                  "attractorCapacityField")
_LAYER_WIDGETS = ("radiosCombo", "buildingsCombo", "poisCombo",
                  "attractorsCombo")

#: Widgets de la capa de zonas que reciben autocompletado de alias.
_ZONE_FIELD_WIDGETS = ("zoneField", "populationField", "householdsField",
                       "attractorField")


class PopulationDialog(QDialog):
    """Insumos del flujo de población; persiste en `QGIS2MATSim/population/*`."""

    def __init__(self, iface, parent=None, settings=None, host=None):
        super().__init__(parent)
        self.iface = iface
        self._settings = settings or QgsSettings()
        self._host = host
        self.result_summary = None
        self.task = None
        self._closed = False
        self._restoring_settings = False
        self._updating_fields = False
        self._manual_fields = set()
        # La ruta del tile 3D-GloBFP solo se persiste si la editó el
        # usuario en esta sesión (el autocompletado del restore no cuenta).
        self._globfp_shp_edited = False
        self._last_radios_layer = None
        self._last_attractors_layer = None
        self.setWindowTitle(ACTION_TITLE)
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Genera population.xml.gz en la carpeta que elijas (flujo propio "
            "del plugin: radios → edificios → IPU → destinos). El escenario "
            "NO se importa solo: al terminar, impórtalo con «Importar "
            "MATSim…».")
        intro.setObjectName("populationIntroLabel")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        # --- radios
        self.radiosCombo = _layer_combo()
        self.radiosCombo.setToolTip(
            "Capa de radios censales (polígonos con id de zona y población). "
            "Las variables censales INDEC de la capa cuyo nombre empiece con "
            "PERSONA_ o HOGAR_ se toman como marginales automáticos de "
            "ocupación, estudio y tamaño de hogar; el resto de campos no "
            "pasa al flujo.")
        form.addRow("Capa de radios censales", self.radiosCombo)
        self.zoneField = _field_combo()
        self.zoneField.setToolTip(
            "Campo identificador de la zona. Se autocompleta con la "
            "sugerencia de alias al elegir la capa de radios; editable a "
            "mano (una elección manual no se pisa al cambiar de capa).")
        form.addRow("Campo zone id", self.zoneField)
        self.populationField = _field_combo()
        self.populationField.setToolTip(
            "Campo de población o de densidad según «Población de zonas». "
            "Se autocompleta con la sugerencia de alias al elegir la capa "
            "de radios; editable a mano.")
        form.addRow("Campo population", self.populationField)
        self.populationModeCombo = QComboBox()
        self.populationModeCombo.addItem(
            "Campo de población", POPULATION_MODE_POPULATION)
        self.populationModeCombo.addItem(
            "Densidad (hab/ha)", POPULATION_MODE_DENSITY_HA)
        self.populationModeCombo.addItem(
            "Densidad (hab/km²)", POPULATION_MODE_DENSITY_KM2)
        self.populationModeCombo.setToolTip(
            "Interpretación del campo de población de zonas: conteo de "
            "personas (default) o densidad (hab/ha o hab/km²); con densidad "
            "population = densidad × área_m² / 10000 (ha) o / 1e6 (km²), "
            "usando el área del polígono en el CRS del proyecto.")
        form.addRow("Población de zonas", self.populationModeCombo)
        self.householdsField = _field_combo(optional=True)
        self.householdsField.setToolTip(
            "Campo opcional de hogares de la zona. Se autocompleta con la "
            "sugerencia de alias al elegir la capa; editable a mano.")
        form.addRow("Campo hogares (opcional)", self.householdsField)
        self.attractorField = _field_combo(optional=True)
        self.attractorField.setToolTip(
            "Campo opcional del radio con el atractor por zona (empleo). "
            "Se autocompleta con la sugerencia de alias al elegir la capa; "
            "editable a mano. Vacío = población del radio como atractor.")
        form.addRow("Campo atractor (opcional)", self.attractorField)
        # --- edificios
        self.buildingsCombo = _layer_combo()
        form.addRow("Capa de edificios", self.buildingsCombo)
        self.heightField = _field_combo(optional=True)
        form.addRow("Campo altura (m, opcional)", self.heightField)
        self.floorsField = _field_combo(optional=True)
        form.addRow("Campo pisos (opcional)", self.floorsField)
        # --- alturas 3D-GloBFP (H2b)
        self.globfpWidget = _file_widget(filter_text=GLOBFP_SHP_FILTER)
        self.globfpWidget.setToolTip(
            "Tile 3D-GloBFP (.shp) descargado con «Descargar alturas "
            "3D-GloBFP»; acepta el .shp o la carpeta de descarga. Los "
            "edificios sin altura toman la del mejor solape.")
        form.addRow("Alturas 3D-GloBFP (.shp, opcional)", self.globfpWidget)
        self.useGlobfp = QCheckBox(
            "Usar alturas 3D-GloBFP del tile")
        form.addRow(self.useGlobfp)
        # --- POIs
        self.poisCombo = _layer_combo()
        form.addRow("Capa de POIs (opcional)", self.poisCombo)
        self.poiCategoryField = _field_combo(optional=True)
        form.addRow("Campo categoría POI", self.poiCategoryField)
        # --- atractores (opcional)
        form.addRow(QLabel("<b>Atractores (opcional)</b>"))
        self.attractorsCombo = _layer_combo()
        self.attractorsCombo.setToolTip(
            "Capa opcional de atractores (puntos o polígonos con categoría "
            "y/o capacidad) que pondera los destinos por actividades "
            "(Hito H3; no confundir con Uber H3) por zona. NO reemplaza a "
            "la capa de POIs: los POIs excluyen edificios no aptos en la "
            "aptitud; los atractores ponderan destinos.")
        form.addRow("Capa de atractores (opcional)", self.attractorsCombo)
        self.attractorCategoryField = _field_combo(optional=True)
        self.attractorCategoryField.setToolTip(
            "Campo de categoría del atractor (hospital, salud, universidad, "
            "educación, comercio, empleo, industria, oficina, gobierno, "
            "deporte, recreación; desconocidas → 'other'). Vacío → 'other'.")
        form.addRow("Campo categoría atractor",
                    self.attractorCategoryField)
        self.attractorCapacityField = _field_combo(optional=True)
        self.attractorCapacityField.setToolTip(
            "Campo opcional de capacidad del atractor (float > 0). Si falta "
            "o no es numérica se usa área×categoría (polígonos) o el peso "
            "por categoría (puntos).")
        form.addRow("Campo capacidad atractor (opcional)",
                    self.attractorCapacityField)
        # --- OD
        self.odWidget = _file_widget(filter_text=OD_FILTER)
        form.addRow("Matriz OD (CSV, opcional)", self.odWidget)
        self.modeCombo = QComboBox()
        self.modeCombo.addItems(["auto", "od"])
        form.addRow("Modo de destinos", self.modeCombo)
        # --- semilla y salida
        self.seedSpin = QSpinBox()
        self.seedSpin.setRange(-1, 2_147_483_647)
        self.seedSpin.setSpecialValueText("determinista")
        self.seedSpin.setValue(-1)
        form.addRow("Semilla", self.seedSpin)
        self.outWidget = _file_widget(directory=True)
        form.addRow("Carpeta de salida", self.outWidget)
        layout.addLayout(form)

        # --- CRS-001
        crs_box = QGroupBox("CRS-001: confirmación del CRS proyectado")
        crs_form = QFormLayout(crs_box)
        self.crsLabel = QLabel()
        crs_form.addRow("CRS del proyecto:", self.crsLabel)
        self.crsConfirm = QCheckBox(
            "Confirmo que el CRS declarado es proyectado (metros) y "
            "corresponde a las capas seleccionadas")
        crs_form.addRow(self.crsConfirm)
        layout.addWidget(crs_box)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(96)
        layout.addWidget(self.log)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.okButton = buttons.button(
            QDialogButtonBox.StandardButton.Ok)
        self.okButton.setText("Generar población")
        buttons.accepted.connect(self._start)
        buttons.rejected.connect(self.reject)
        self._buttons = buttons
        layout.addWidget(buttons)

        self.radiosCombo.layerChanged.connect(
            self._on_radios_layer_changed)
        # QgsMapLayerComboBox no emite layerChanged cuando la selección
        # cambia por setCurrentIndex (verificado en QGIS 3.40): conectar el
        # índice garantiza el re-anclaje/autocompletado en ese camino.
        self.radiosCombo.currentIndexChanged.connect(
            lambda _i: self._on_radios_layer_changed(
                self.radiosCombo.currentLayer()))
        for widget_name in _ZONE_FIELD_WIDGETS:
            combo = getattr(self, widget_name)
            combo.currentTextChanged.connect(
                lambda _text, name=widget_name: self._on_field_edited(name))
        self.populationModeCombo.currentIndexChanged.connect(
            self._on_population_mode_changed)
        self.buildingsCombo.layerChanged.connect(self.heightField.setLayer)
        self.buildingsCombo.layerChanged.connect(self.floorsField.setLayer)
        self.poisCombo.layerChanged.connect(self.poiCategoryField.setLayer)
        self.attractorsCombo.layerChanged.connect(
            self._on_attractors_layer_changed)
        self.attractorsCombo.currentIndexChanged.connect(
            lambda _i: self._on_attractors_layer_changed(
                self.attractorsCombo.currentLayer()))
        self.globfpWidget.fileChanged.connect(
            self._on_globfp_file_changed)
        self._restore_settings()

    # ------------------------------------------------ autocompletado zonas

    def _current_population_mode(self):
        data = self.populationModeCombo.currentData()
        if data in POPULATION_MODES:
            return str(data)
        return POPULATION_MODE_POPULATION

    def _set_population_mode(self, mode):
        if mode not in POPULATION_MODES:
            mode = POPULATION_MODE_POPULATION
        index = self.populationModeCombo.findData(mode)
        if index >= 0:
            self.populationModeCombo.setCurrentIndex(index)

    def _on_field_edited(self, widget_name):
        """Marca elección manual del usuario (no la pisa el autocompletado)."""
        if self._updating_fields or self._restoring_settings:
            return
        self._manual_fields.add(widget_name)

    def _on_population_mode_changed(self, *_args):
        if self._updating_fields or self._restoring_settings:
            return
        self._apply_zone_field_suggestions()

    def _on_attractors_layer_changed(self, layer=None):
        """Re-ancla los combos de campos de atractores a la capa actual.

        Guarda ``_last_attractors_layer`` para ignorar el doble disparo
        ``layerChanged + currentIndexChanged`` (espejo de radios): re-anclar
        la misma capa resetea el campo elegido por el usuario.
        """
        if layer is None:
            layer = self.attractorsCombo.currentLayer()
        if layer is self._last_attractors_layer:
            return
        self._last_attractors_layer = layer
        self.attractorCategoryField.setLayer(layer)
        self.attractorCapacityField.setLayer(layer)

    def _on_radios_layer_changed(self, layer=None):
        """Re-ancla los combos de campos y autocompleta sugerencias."""
        if layer is None:
            layer = self.radiosCombo.currentLayer()
        if layer is self._last_radios_layer:
            return  # doble disparo layerChanged + currentIndexChanged
        self._last_radios_layer = layer
        names = set(layer.fields().names()) if layer is not None else set()
        # Limpiar el flag manual SOLO de combos cuyo campo elegido no existe
        # en la capa nueva (si el campo sí existe, la elección se preserva).
        for widget_name in list(self._manual_fields):
            if widget_name not in _ZONE_FIELD_WIDGETS:
                continue
            combo = getattr(self, widget_name)
            current = combo.currentField()
            if current == "" and combo.allowEmptyFieldName():
                continue  # vaciar un campo opcional es elección manual válida
            if current not in names:
                self._manual_fields.discard(widget_name)
        self._updating_fields = True
        try:
            for widget_name in _ZONE_FIELD_WIDGETS:
                getattr(self, widget_name).setLayer(layer)
        finally:
            self._updating_fields = False
        if self._restoring_settings:
            return
        self._apply_zone_field_suggestions(layer)

    def _set_auto_field(self, widget_name, target):
        combo = getattr(self, widget_name)
        target = target or ""
        current = combo.currentField()
        if target:
            if current == target:
                return
            self._updating_fields = True
            try:
                combo.setField(target)
            finally:
                self._updating_fields = False
            self._manual_fields.discard(widget_name)
        elif current:
            self._updating_fields = True
            try:
                combo.setField("")
            finally:
                self._updating_fields = False
            self._manual_fields.discard(widget_name)

    def _apply_zone_field_suggestions(self, layer=None):
        """Autocompleta alias ES+EN sin pisar elecciones manuales."""
        layer = layer if layer is not None \
            else self.radiosCombo.currentLayer()
        names = list(layer.fields().names()) if layer is not None else []
        names_set = set(names)
        suggestion = suggest_zone_fields(names)
        mode = self._current_population_mode()
        population_key = "density" \
            if mode in (POPULATION_MODE_DENSITY_HA,
                        POPULATION_MODE_DENSITY_KM2) \
            else "population"
        targets = {
            "zoneField": suggestion["zone"],
            "populationField": suggestion[population_key],
            "householdsField": suggestion["households"],
            "attractorField": suggestion["attractor"],
        }
        for widget_name, target in targets.items():
            combo = getattr(self, widget_name)
            current = combo.currentField()
            if widget_name in self._manual_fields:
                # En opcionales, vaciar también es elección manual: respetar.
                if current == "" and combo.allowEmptyFieldName():
                    continue
                if current and current in names_set:
                    continue
                # campo manual ausente en la capa nueva: se descarta el flag
                self._manual_fields.discard(widget_name)
            self._set_auto_field(widget_name, target)

    def _on_globfp_file_changed(self, path=""):
        """Marca edición manual del tile; el autocompletado no cuenta."""
        if self._restoring_settings or self._updating_fields:
            return
        self._globfp_shp_edited = True
        self._sync_globfp_checkbox(path)

    def _sync_globfp_checkbox(self, path=""):
        """Sin tile elegido la casilla GloBFP no aplica; el widget sigue
        editable para poder seleccionar o descartar la ruta."""
        self.useGlobfp.setEnabled(bool(str(path).strip()))

    # ---------------------------------------------------------- settings

    def _restore_settings(self):
        """Restaura capas, TODOS los combos de campos y los archivos."""
        self._restoring_settings = True
        try:
            self._restore_settings_body()
        finally:
            self._restoring_settings = False
        self._apply_zone_field_suggestions()

    def _restore_settings_body(self):
        values = stored_population_settings(self._settings)
        seed = values.get("seed")
        self.seedSpin.setValue(-1 if seed is None else seed)
        self.modeCombo.setCurrentText(values.get("mode") or "auto")
        self._set_population_mode(
            values.get("population_mode") or POPULATION_MODE_POPULATION)
        self.outWidget.setFilePath(values.get("output_dir") or "")
        self.odWidget.setFilePath(values.get("od_csv") or "")
        # alturas 3D-GloBFP: prioridad = selección MANUAL guardada
        # (`globfp_shp`) → .shp concreto del último tile descargado
        # (`last_shp`) → default resuelto desde la carpeta `last_dir`.
        last_shp = str(self._settings.value(KEY_GLOBFP_LAST_SHP, "") or "")
        if not (last_shp and os.path.isfile(last_shp)):
            last_shp = ""
        default_shp = resolve_default_globfp_shp(
            values.get("globfp_shp"), last_shp, self._settings)
        self.globfpWidget.setFilePath(default_shp)
        stored_use = self._settings.value(KEY_USE_GLOBFP, None, type=str)
        if stored_use is None or str(stored_use) == "":
            # sin preferencia guardada: pre-marcada si hay tile default
            self.useGlobfp.setChecked(bool(default_shp))
        else:
            self.useGlobfp.setChecked(parse_setting_bool(stored_use))
        self.useGlobfp.setEnabled(bool(default_shp))
        crs = QgsProject.instance().crs()
        self.crsLabel.setText(crs.authid() if crs.isValid() else "(inválido)")
        self._project_crs_text = crs.authid() if crs.isValid() else ""
        # capas: por nombre (el modelo de QgsMapLayerComboBox guarda el texto)
        for widget_name, key in (("radiosCombo", "radios_layer"),
                                 ("buildingsCombo", "buildings_source"),
                                 ("poisCombo", "pois_layer"),
                                 ("attractorsCombo", "attractors_layer")):
            combo = getattr(self, widget_name)
            name = values.get(key) or ""
            index = combo.findText(name)
            if index >= 0:
                combo.setCurrentIndex(index)
        # campos: re-anclar la capa explícitamente (el layerChanged del
        # setCurrentIndex puede llegar antes de que el modelo de campos
        # esté listo) y fijar el campo persistido
        layer_map = {
            "zoneField": self.radiosCombo.currentLayer(),
            "populationField": self.radiosCombo.currentLayer(),
            "householdsField": self.radiosCombo.currentLayer(),
            "attractorField": self.radiosCombo.currentLayer(),
            "heightField": self.buildingsCombo.currentLayer(),
            "floorsField": self.buildingsCombo.currentLayer(),
            "poiCategoryField": self.poisCombo.currentLayer(),
            "attractorCategoryField": self.attractorsCombo.currentLayer(),
            "attractorCapacityField": self.attractorsCombo.currentLayer(),
        }
        field_keys = (
            ("zoneField", "zone_field"),
            ("populationField", "population_field"),
            ("householdsField", "households_field"),
            ("attractorField", "attractor_field"),
            ("heightField", "height_field"),
            ("floorsField", "floors_field"),
            ("poiCategoryField", "poi_category_field"),
            ("attractorCategoryField", "attractor_category_field"),
            ("attractorCapacityField", "attractor_capacity_field"),
        )
        self._updating_fields = True
        try:
            for widget_name, key in field_keys:
                combo = getattr(self, widget_name)
                name = values.get(key) or ""
                try:
                    layer = layer_map[widget_name]
                    if layer is not None:
                        combo.setLayer(layer)
                    combo.setField(name)
                except Exception:  # noqa: BLE001 - campo ya no existe: se ignora
                    pass
                layer = layer_map[widget_name]
                names = set(layer.fields().names()) \
                    if layer is not None else set()
                if name and name in names and combo.currentField():
                    # valor persistido = elección previa: no la pisa el
                    # autocompletado al cambiar de capa en esta sesión
                    self._manual_fields.add(widget_name)
        finally:
            self._updating_fields = False

    def _collect_settings(self):
        values = {
            "radios_layer": self.radiosCombo.currentText(),
            "buildings_source": self.buildingsCombo.currentText(),
            "pois_layer": self.poisCombo.currentText(),
            "attractors_layer": self.attractorsCombo.currentText(),
            "od_csv": self.odWidget.filePath(),
            "attractor_field": self.attractorField.currentField(),
            "attractor_category_field":
                self.attractorCategoryField.currentField(),
            "attractor_capacity_field":
                self.attractorCapacityField.currentField(),
            "population_mode": self._current_population_mode(),
            "seed": self.seedSpin.value(),
            "mode": self.modeCombo.currentText(),
            "output_dir": self.outWidget.filePath(),
            "use_globfp": self.useGlobfp.isChecked(),
            "zone_field": self.zoneField.currentField(),
            "population_field": self.populationField.currentField(),
            "households_field": self.householdsField.currentField(),
            "height_field": self.heightField.currentField(),
            "floors_field": self.floorsField.currentField(),
            "poi_category_field": self.poiCategoryField.currentField(),
        }
        if self._globfp_shp_edited:
            # Solo la ruta elegida a mano en esta sesión se persiste; el
            # autocompletado del default no pisa `globfp_shp`.
            values["globfp_shp"] = self.globfpWidget.filePath()
        return save_population_settings(self._settings, values)

    def _save_settings(self):
        """Persiste TODO el dominio, incluidos los campos de cada capa."""
        return self._collect_settings()

    # ------------------------------------------------------------ helpers

    def _selected_layer(self, combo, label):
        layer = combo.currentLayer()
        if layer is None:
            raise PopulationError(f"Elegí la capa de {label}.")
        return layer

    def _log(self, text):
        self.log.appendPlainText(str(text))

    def _build_inputs(self):
        radios_layer = self._selected_layer(self.radiosCombo, "radios")
        # Fail fast ANTES de tocar/extraer las capas grandes: campos
        # obligatorios de la capa de radios presentes y elegidos.
        zone_field = self.zoneField.currentField()
        population_field = self.populationField.currentField()
        radio_fields = set(radios_layer.fields().names())
        if not zone_field:
            raise PopulationError(
                "Elegí el campo zone id de la capa de radios antes de "
                "generar (el censo es obligatorio).")
        if zone_field not in radio_fields:
            raise PopulationError(
                f"El campo zone id '{zone_field}' no existe en la capa de "
                f"radios '{radios_layer.name()}': elegí otro campo.")
        if not population_field:
            raise PopulationError(
                "Elegí el campo de población/densidad de la capa de radios "
                "antes de generar (el censo es obligatorio).")
        if population_field not in radio_fields:
            raise PopulationError(
                f"El campo de población '{population_field}' no existe en la "
                f"capa de radios '{radios_layer.name()}': elegí otro campo.")
        buildings_layer = self._selected_layer(self.buildingsCombo,
                                               "edificios")
        if not self.crsConfirm.isChecked():
            raise PopulationError(
                "CRS-001: confirmá el CRS proyectado del escenario antes de "
                "generar (casilla del diálogo).")
        project_crs = QgsProject.instance().crs()
        if not project_crs.isValid():
            raise PopulationError(
                "El proyecto QGIS no tiene CRS válido: fijá el CRS del "
                "escenario (proyectado en metros).")
        if _crs_is_geographic(project_crs):
            raise PopulationError(
                f"El CRS del proyecto ({project_crs.authid()}) es geográfico "
                "(lat/lon): MATSim necesita metros. Reprojectá el proyecto o "
                "las capas antes de generar.")
        globfp_shp = self.globfpWidget.filePath() \
            if self.useGlobfp.isChecked() else ""
        if self.useGlobfp.isChecked() and not globfp_shp:
            raise PopulationError(
                "«Usar alturas 3D-GloBFP» está activado: elegí el .shp del "
                "tile (o desactivá la casilla para repartir sin alturas "
                "reales).")
        pois_layer = self.poisCombo.currentLayer()
        data = {
            "crs": project_crs.authid(),
            "out_dir": self.outWidget.filePath(),
            "od_csv": self.odWidget.filePath(),
            "mode": self.modeCombo.currentText(),
            "seed": None if self.seedSpin.value() < 0
            else self.seedSpin.value(),
            "crs_confirmed": True,
            "globfp_shp": globfp_shp or None,
        }
        radios_rows, attractors, warn = extract_radios(
            radios_layer,
            zone_field=zone_field,
            population_field=population_field,
            households_field=self.householdsField.currentField() or "",
            attractor_field=self.attractorField.currentField() or "",
            variables_fields=_default_variable_fields(radios_layer),
            population_mode=self._current_population_mode())
        buildings_rows, bwarn = extract_buildings(
            buildings_layer,
            height_field=self.heightField.currentField() or "",
            floors_field=self.floorsField.currentField() or "")
        extraction_warnings = list(warn) + list(bwarn)
        pois_rows = ()
        if pois_layer is not None:
            pois_rows, pwarn = extract_pois(
                pois_layer, category_field=self.poiCategoryField.currentField()
                or "")
            extraction_warnings.extend(pwarn)
        attractor_features = ()
        attractors_layer = self.attractorsCombo.currentLayer()
        if attractors_layer is not None:
            attractor_features, awarn = extract_attractors(
                attractors_layer,
                category_field=(
                    self.attractorCategoryField.currentField() or ""),
                capacity_field=(
                    self.attractorCapacityField.currentField() or ""))
            extraction_warnings.extend(awarn)
        return PopulationInputs(
            radios=tuple(radios_rows), buildings=tuple(buildings_rows),
            pois=tuple(pois_rows), attractors=attractors or None,
            attractor_features=tuple(attractor_features),
            extraction_warnings=tuple(extraction_warnings), **data)

    # --------------------------------------------------------------- run

    def _start(self):
        try:
            inputs = self._build_inputs()
        except PopulationError as exc:
            QMessageBox.warning(self, ACTION_TITLE, str(exc))
            return
        errors = validate_population_inputs(inputs)
        if errors:
            QMessageBox.warning(self, ACTION_TITLE, "\n\n".join(errors))
            return
        for warning in inputs.extraction_warnings:
            self._log(f"[aviso] {warning}")
        self._save_settings()
        self.log.appendPlainText("Generando población en segundo plano…")
        self._pending_inputs = inputs
        self.okButton.setEnabled(False)  # una tarea a la vez
        self._submit()

    def _submit(self):
        """Arranca la tarea vía `TaskHost._submit_task` del host.

        La tarea queda RETENIDA en `plugin_tasks._ACTIVE_TASKS` hasta
        terminar (una `QgsTask` destruida en vuelo cae QGIS) y se guarda en
        ``self.task`` para que `reject()` pueda cancelarla. Sin host (tests
        headless) se ejecuta inline: el worker corre en el hilo que llama y
        `done`/`fail` siguen siendo callbacks planos.
        """
        task = PopulationPipelineTask(
            self._pending_inputs, self._guarded_done, self.fail)
        self.task = task
        submit = getattr(self._host, "_submit_task", None)
        if submit is not None:
            submit(task)
            return
        try:
            result = task.run()
            task.finished(bool(result))
        except Exception as exc:  # noqa: BLE001 - mismo contrato que fail
            self.fail(exc)

    # ---------------------------------------------------------- callbacks

    def _guarded_done(self, result):
        """Puente del contrato de `TaskHost._run_background` (GUI thread)."""
        self.done(result)

    def done(self, result):
        """Éxito: reporte .txt SIEMPRE; resumen solo si el diálogo vive."""
        lines, warnings, report_written = self._write_report_txt(result)
        if self._closed:
            return  # el .txt ya está escrito; el resumen exige C++ vivo
        try:
            self._show_done(result, lines, warnings, report_written)
        except RuntimeError:
            pass  # C++ del diálogo ya borrado: el .txt igual se escribió
        finally:
            self._task_done()

    def _write_report_txt(self, result):
        """Arma el reporte y escribe population_report.txt junto a la salida.

        Se llama SIEMPRE que la generación termina bien, incluso si el
        usuario ya cerró el diálogo (carrera de cierre sobre el callback):
        el .txt es la evidencia que sobrevive a la GUI. Un fallo de
        escritura se reporta en el log de QGIS y devuelve written=False sin
        interrumpir el resumen.
        """
        report = result.get("report", {}) if isinstance(result, dict) else {}
        counts = report.get("counts", {}) or {}
        allocation = report.get("allocation", {}) or {}
        heights = report.get("heights", {}) or {}
        attractors = report.get("attractors")
        warnings = list(report.get("warnings") or [])
        population_path = str(result.get("population_path", ""))
        plan_summary = report.get("plan_summary")
        if not isinstance(plan_summary, dict) \
                or "activities" not in plan_summary:
            plan_summary = _plan_mode_counts(population_path)
        plan_summary = plan_summary or {}
        activities = plan_summary.get("activities", {}) or {}
        modes = plan_summary.get("modes", {}) or {}
        plans_count = plan_summary.get("plans", counts.get("plans", 0))
        lines = [
            "population.xml.gz generado:",
            population_path,
            "",
            f"Radios: {counts.get('radios', 0)} — edificios aptos: "
            f"{counts.get('buildings_apt', 0)}",
            f"Hogares: {counts.get('households', 0)} — personas: "
            f"{counts.get('persons', 0)}",
            "",
            "Edificios:",
            f"- no aptos: {allocation.get('buildings_not_apt', 0)}",
            "- descartados fuera de radios: "
            f"{allocation.get('buildings_discarded', 0)}",
            "",
            "Alturas:",
        ]
        if heights:
            lines.extend(f"- {key}: {value}"
                         for key, value in sorted(heights.items()))
        else:
            lines.append("- ninguna")
        lines.extend(["", "Atractores:"])
        if isinstance(attractors, dict):
            lines.extend(f"- {key}: {value}"
                         for key, value in sorted(attractors.items()))
        else:
            lines.append("- (sin capa de atractores)")
        lines.extend([
            "",
            "Planes y modos:",
            f"- planes: {plans_count}",
            f"- actividades: {_counts_summary(activities, 'home', 'work',
                                             'education')}",
            f"- modos de legs: {_counts_summary(modes, 'walk', 'car')}",
            "",
            f"Filas OD: {counts.get('od_rows', 0)}",
            "",
            "Atribución:",
        ])
        if int(heights.get("globfp", 0) or 0) > 0:
            lines.append(
                "- Alturas 3D-GloBFP — CC BY 4.0 (3D-GloBFP): Global 3D "
                "Building Footprints, https://zenodo.org/records/15487037")
        building_sources = report.get("building_sources") or {}
        has_overture = int(building_sources.get("overture", 0) or 0) > 0
        if has_overture:
            lines.append(
                "- Edificios Overture — Overture (ODbL): datos de huellas de "
                "edificios de Overture Maps, https://overturemaps.org")
        if not int(heights.get("globfp", 0) or 0) > 0 and not has_overture:
            lines.append("- sin atribuciones adicionales")
        lines.extend(["", f"Avisos: {len(warnings)}"])
        if warnings:
            lines.extend(f"- {w}" for w in warnings)
        self.result_summary = result
        out_dir = os.path.dirname(population_path)
        report_written = False
        if out_dir:
            try:
                with open(os.path.join(out_dir, "population_report.txt"),
                          "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                report_written = True
            except OSError as exc:
                QgsMessageLog.logMessage(
                    f"No se pudo escribir population_report.txt en "
                    f"{out_dir}: {exc}", LOG_TAG, Qgis.Warning)
        return lines, warnings, report_written

    def _show_done(self, result, lines=None, warnings=None,
                   report_written=None):
        """Resumen COMPLETO en QMessageBox (hilo GUI)."""
        if lines is None:
            lines, warnings, report_written = self._write_report_txt(result)
        box = QMessageBox(self)
        box.setIcon(standard_icon("Information"))
        box.setWindowTitle(ACTION_TITLE)
        main_lines = [lines[0], lines[1], "", f"Avisos: {len(warnings)}"]
        if report_written:
            main_lines.append("… (ver population_report.txt)")
        box.setText("\n".join(main_lines))
        box.setDetailedText("\n".join(lines))
        box.exec()

    def fail(self, error):
        """Fallo del worker: mensaje accionable (hilo GUI)."""
        self._task_done()
        if self._closed:
            return
        if error is None:
            error = PopulationError("La tarea se canceló.")
        try:
            QMessageBox.critical(
                self, ACTION_TITLE, f"{type(error).__name__}: {error}")
        except RuntimeError:
            pass

    def _task_done(self):
        """Libera el estado de tarea (idempotente) y re-habilita el OK."""
        self.task = None
        ok = getattr(self, "okButton", None)
        if ok is not None:
            try:
                ok.setEnabled(True)
            except RuntimeError:
                pass

    # --------------------------------------------------------- lifecycle

    def shutdown(self):
        """Cancela la tarea en vuelo y DETACHA sus callbacks.

        Los callbacks nulos evitan que `finished()` (hilo GUI) llame a
        `done`/`fail` sobre este diálogo tras `deleteLater()`.
        """
        task = self.task
        self.task = None
        if task is not None:
            detach = getattr(task, "detach", None)
            if callable(detach):
                try:
                    detach()  # API pública de `_CallbackTask`
                except Exception:  # noqa: BLE001 - tarea ya terminada
                    pass
            try:
                task.cancel()
            except RuntimeError:
                pass

    def reject(self):  # noqa: D401 - API de QDialog
        if self.task is not None and getattr(self.task, "result", None) is None:
            answer = QMessageBox.question(
                self, ACTION_TITLE,
                "¿Cerrar mientras se genera la población? La tarea se "
                "cancela; si ya terminó, su resultado queda en el log.")
            if answer != standard_button("Yes"):
                return
            self.shutdown()
        self._closed = True
        super().reject()

    def closeEvent(self, event):
        self.reject()
        if not event.spontaneous():
            event.accept()


# --------------------------------------------------------------------------- #
# Descarga 3D-GloBFP (D-2)
# --------------------------------------------------------------------------- #


class GlobfpDownloadTask(QgsTask):
    """Descarga el índice (con caché), elige el tile y baja/descomprime.

    Worker puro (`run`): red + zip, sin Qt salvo `setProgress`. CANCELACIÓN:
    se consulta `isCanceled()` entre artículos del índice y en cada chunk;
    una cancelación termina en ``_cancelled()`` (borra el ZIP parcial) y
    NUNCA en un error crítico del log. Resultados leídos por el diálogo en
    el hilo GUI: ``shp_paths``, ``error_msg``, ``tile_name``, ``grid_id``.
    """

    def __init__(self, bbox, target_dir, *, cache_dir=None, refresh=False,
                 settings=None):
        super().__init__(GLOBFP_TITLE, QgsTask.CanCancel)
        self.bbox = tuple(float(v) for v in bbox)
        self.target_dir = str(target_dir or "")
        self.cache_dir = cache_dir
        self.refresh = bool(refresh)
        self._settings = settings
        self.shp_paths: list[str] = []
        self.error_msg = ""
        self.tile_name = ""
        self.grid_id = None
        self._extract_dir = ""

    def _cancelled(self, temp_path="", extract_dir=""):
        self.error_msg = "Descarga cancelada."
        for path in (temp_path,):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        if extract_dir and os.path.isdir(extract_dir):
            shutil.rmtree(extract_dir, ignore_errors=True)
        return False

    def run(self):  # noqa: D401 - contrato de QgsTask
        zip_path = ""
        extract_dir = ""
        try:
            bbox = validate_bbox(self.bbox)
            os.makedirs(self.target_dir, exist_ok=True)
            self.setProgress(2)
            index = cached_globfp_index(
                self.cache_dir, refresh=self.refresh,
                should_cancel=self.isCanceled)
            if index is None or self.isCanceled():
                return self._cancelled()
            self.setProgress(10)
            grid_id, url = globfp_tile_for_bbox(bbox, index)
            self.grid_id = grid_id
            self.tile_name = f"tile {grid_id}"
            expected_size = int(next(
                (info.get("size") or 0 for info in index.values()
                 if info.get("url") == url), 0) or 0)
            self.setProgress(15)
            zip_path = os.path.join(self.target_dir, f"globfp_{grid_id}.zip")
            extract_dir = os.path.join(self.target_dir, f"tile_{grid_id}")
            self._extract_dir = extract_dir
            if not self._download(
                    url, zip_path, expected_size=expected_size) \
                    or self.isCanceled():
                return self._cancelled(zip_path)
            self.setProgress(92)
            self.shp_paths = self._unzip(zip_path, extract_dir)
            if not self.shp_paths:
                return self._cancelled(zip_path)
            # el ZIP se elimina tras extraer: solo queda el SHP/DBF/SHX
            try:
                os.remove(zip_path)
            except OSError:
                pass
            zip_path = ""
            self.setProgress(100)
            return True
        except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
            self.error_msg = f"{type(exc).__name__}: {exc}"
            # Sin QgsMessageLog en el worker: el log se emite en `finished()`
            # (hilo GUI). Limpieza de restos parciales del fallo: solo
            # artefactos propios (ZIP); el staging y el rollback de
            # extract_dir los gestiona `_unzip` sin destruir un tile previo.
            if zip_path and os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            return False

    def _last_shp_path(self) -> str:
        """`.shp` concreto del tile: `shp_paths[0]` o el único de
        `extract_dir`."""
        if self.shp_paths:
            return self.shp_paths[0]
        extract_dir = self._extract_dir
        if not extract_dir or not os.path.isdir(extract_dir):
            return ""
        try:
            names = sorted(os.listdir(extract_dir))
        except OSError:
            return ""
        shps = [os.path.join(extract_dir, name) for name in names
                if name.lower().endswith(".shp")
                and os.path.isfile(os.path.join(extract_dir, name))]
        return shps[0] if len(shps) == 1 else ""

    def finished(self, result):
        """Hilo GUI: persiste el `.shp` concreto y registra el fallo.

        `last_dir` guarda la carpeta y es ambiguo si hay >1 tile; `last_shp`
        fija el último tile descargado para el default del diálogo. El log
        (`QgsMessageLog`) vive aquí, en el hilo GUI, nunca en `run()`.
        """
        if result:
            if self._settings is not None:
                shp = self._last_shp_path()
                if shp:
                    self._settings.setValue(KEY_GLOBFP_LAST_SHP, shp)
            return
        cancelled = self.error_msg == "Descarga cancelada."
        QgsMessageLog.logMessage(
            "Descarga 3D-GloBFP cancelada."
            if cancelled else
            f"Descarga 3D-GloBFP falló: {self.error_msg or 'error desconocido'}",
            LOG_TAG, Qgis.Warning if cancelled else Qgis.Critical)

    def _download(self, url, zip_path, expected_size=0):
        """Baja el ZIP; ``False`` si se canceló (el parcial se borra arriba).

        La URL se valida ANTES de abrir la conexión (https + host permitido;
        defensa en profundidad aunque `parse_globfp_index` ya la validó) y
        CADA redirección se valida con `_GlobfpRedirectHandler` (https +
        host permitido en cada salto; ver `_open_url`). Si
        ``expected_size > 0`` (``info["size"]`` del índice), el tamaño
        descargado debe coincidir dentro de la tolerancia documentada
        (`GLOBFP_SIZE_TOLERANCE_RATIO` / `GLOBFP_SIZE_TOLERANCE_MIN_BYTES`):
        un desvío mayor es error accionable (descarga truncada o URL errónea).
        """
        validate_globfp_download_url(url)
        chunk = 1024 * 256
        downloaded = 0
        request = urllib.request.Request(
            url, headers={"User-Agent": "qgis2matsim-plugin/1.0"})
        with _open_url(request, 60) as response, \
                open(zip_path, "wb") as handle:
            while True:
                if self.isCanceled():
                    return False
                data = response.read(chunk)
                if not data:
                    break
                handle.write(data)
                downloaded += len(data)
                self.setProgress(min(90, self.progress() + 2))
        if expected_size > 0:
            tolerance = max(
                GLOBFP_SIZE_TOLERANCE_MIN_BYTES,
                expected_size * GLOBFP_SIZE_TOLERANCE_RATIO)
            if abs(downloaded - expected_size) > tolerance:
                raise PopulationError(
                    "El ZIP del tile 3D-GloBFP descargado no coincide con el "
                    f"tamaño del índice: se esperaban {expected_size} bytes y "
                    f"llegaron {downloaded} (tolerancia ±{int(tolerance)} "
                    "bytes). La descarga quedó truncada o la URL del índice "
                    "cambió; reintentá o actualizá el índice.")
        return True

    def _unzip(self, zip_path, extract_dir):
        """Extrae a carpeta TEMPORAL y hace swap con backup a `extract_dir`.

        Consulta `isCanceled()` por miembro, una vez terminada la extracción
        y UNA vez más inmediatamente antes de iniciar el swap: una
        cancelación hasta ese punto limpia el temporal (patrón
        `_cancelled(extract_dir=...)`) y deja `extract_dir` intacto (devuelve
        ``[]``; `run` lo traduce a `_cancelled()`). Los miembros se extraen
        por COPIA EN STREAMING (`archive.open(member)`) aplanado a la raíz
        del staging: el destino es ``staging/<basename>`` (los sidecars
        .dbf/.shx/.prj/.cpg conservan el nombre, tiles empaquetados como
        ``tile_373/*.shp`` aterrizan en la raíz) y se VALIDA con
        `os.path.commonpath` que el destino resuelto quede dentro del
        staging. El tope de bytes descomprimidos se aplica sobre los bytes
        REALES escritos (acumulados del stream), NO sobre el
        ``member.file_size`` del header (que un ZIP malicioso puede
        falsificar); el chequeo por metadatos del header se conserva como
        filtro barato previo. Un miembro duplicado tras aplanar (dos
        carpetas con el mismo basename) se rechaza por ambigüedad. El
        temporal vive en el mismo directorio padre para que el swap final
        sea un rename.

        Rollback: si el destino existía se mueve a un backup; si el swap
        falla se intenta restaurar el backup y, si el rename de restauración
        falla, se copia el backup de vuelta y se CONSERVA el backup (nunca se
        borra el único respaldo del tile anterior). El backup se elimina solo
        si el swap se completó o la restauración fue exitosa.

        Ventana residual: una cancelación posterior a que el swap se haya
        completado se considera éxito (no hay transacción atómica de dos
        renombres en el sistema de archivos); el tile nuevo queda en su
        lugar.
        """
        parent = os.path.dirname(os.path.abspath(extract_dir)) or "."
        os.makedirs(parent, exist_ok=True)
        staging = tempfile.mkdtemp(
            prefix="." + os.path.basename(os.path.normpath(extract_dir)) + ".",
            dir=parent)
        try:
            with zipfile.ZipFile(zip_path) as archive:
                members = archive.infolist()
                if len(members) > GLOBFP_ZIP_MAX_FILES:
                    raise PopulationError(
                        "El ZIP del tile 3D-GloBFP tiene "
                        f"{len(members)} miembros (máximo "
                        f"{GLOBFP_ZIP_MAX_FILES}): se rechaza por protección "
                        "contra zip bomb.")
                total_uncompressed = sum(
                    max(0, int(member.file_size or 0))
                    for member in members)
                if total_uncompressed > \
                        GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise PopulationError(
                        "El ZIP del tile 3D-GloBFP descomprimido ocupa "
                        f"{total_uncompressed} bytes (máximo "
                        f"{GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES}): se "
                        "rechaza por protección contra zip bomb.")
                selected = [
                    member for member in members
                    if not member.is_dir()
                    and os.path.splitext(member.filename)[1].lower()
                    in GLOBFP_ZIP_SHAPEFILE_EXTENSIONS]
                staging_real = os.path.realpath(staging)
                chunk_size = GLOBFP_UNZIP_CHUNK_BYTES
                total_written = 0
                seen_names: set[str] = set()
                for member in selected:
                    if self.isCanceled():
                        self._cancelled(extract_dir=staging)
                        return []
                    name = os.path.basename(
                        member.filename.replace("\\", "/"))
                    if not name or name in (".", ".."):
                        continue
                    if name in seen_names:
                        raise PopulationError(
                            "El ZIP del tile 3D-GloBFP contiene miembros "
                            f"duplicados con el mismo nombre ({name!r}); "
                            "se rechaza por ambigüedad al aplanar.")
                    seen_names.add(name)
                    dest = os.path.join(staging, name)
                    if os.path.commonpath(
                            [staging_real, os.path.realpath(dest)]) \
                            != staging_real:
                        raise PopulationError(
                            f"El miembro {member.filename!r} del ZIP del "
                            "tile 3D-GloBFP resolvería fuera del staging; "
                            "se rechaza.")
                    try:
                        with archive.open(member) as src, \
                                open(dest, "wb") as out:
                            while True:
                                data = src.read(chunk_size)
                                if not data:
                                    break
                                total_written += len(data)
                                if total_written > \
                                        GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES:
                                    raise PopulationError(
                                        "El ZIP del tile 3D-GloBFP "
                                        "descomprimido supera el tope real "
                                        f"({total_written} > "
                                        f"{GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES}"
                                        " bytes): se rechaza por protección "
                                        "contra zip bomb (los bytes REALES "
                                        "escritos superan el límite, más "
                                        "allá del header del ZIP).")
                                out.write(data)
                    except Exception:
                        try:
                            os.remove(dest)
                        except OSError:
                            pass
                        raise
            if self.isCanceled():
                self._cancelled(extract_dir=staging)
                return []
            out = [
                os.path.join(staging, name)
                for name in sorted(os.listdir(staging))
                if name.lower().endswith(".shp")
            ]
            if not out:
                raise PopulationError(
                    "El ZIP del tile no contiene un .shp: revisá el contenido "
                    f"en '{extract_dir}'.")
            if self.isCanceled():  # ventana entre validación y swap
                self._cancelled(extract_dir=staging)
                return []
            backup = None
            swapped = False
            try:
                if os.path.exists(extract_dir):
                    backup = staging + ".old"
                    os.replace(extract_dir, backup)
                try:
                    os.replace(staging, extract_dir)
                    swapped = True
                except OSError:
                    if backup is not None and os.path.exists(backup):
                        try:
                            os.replace(backup, extract_dir)
                        except OSError:
                            # Restauración por rename falló: copiar el tile
                            # anterior de vuelta y conservar el backup.
                            try:
                                shutil.copytree(
                                    backup, extract_dir, dirs_exist_ok=True)
                            except OSError:
                                pass
                    raise
            finally:
                if swapped and backup is not None \
                        and os.path.exists(backup):
                    if os.path.isdir(backup):
                        shutil.rmtree(backup, ignore_errors=True)
                    else:
                        try:
                            os.remove(backup)
                        except OSError:
                            pass
            return [
                os.path.join(extract_dir, os.path.basename(path))
                for path in out
            ]
        except Exception:
            if os.path.isdir(staging):
                shutil.rmtree(staging, ignore_errors=True)
            raise


class GlobfpDialog(QDialog):
    """BBox (default: extensión del canvas) + carpeta destino → tile SHP."""

    def __init__(self, iface, parent=None, settings=None, host=None):
        super().__init__(parent)
        self.iface = iface
        self._settings = settings or QgsSettings()
        self._host = host
        self.task = None
        self._closed = False
        self.setWindowTitle(GLOBFP_TITLE)
        self.setMinimumWidth(480)
        form = QFormLayout()
        self.xmin = QLineEdit()
        self.ymin = QLineEdit()
        self.xmax = QLineEdit()
        self.ymax = QLineEdit()
        form.addRow("xmin (lon)", self.xmin)
        form.addRow("ymin (lat)", self.ymin)
        form.addRow("xmax (lon)", self.xmax)
        form.addRow("ymax (lat)", self.ymax)
        fill = QPushButton("Usar extensión del mapa (WGS 84)")
        fill.clicked.connect(self._fill_from_canvas)
        form.addRow(fill)
        self.refreshIndex = QCheckBox(
            "Actualizar el índice de tiles (ignora el caché de 24 h)")
        form.addRow(self.refreshIndex)
        self.dirWidget = _file_widget(directory=True)
        form.addRow("Carpeta destino", self.dirWidget)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(96)
        outer = QVBoxLayout(self)
        outer.addLayout(form)
        outer.addWidget(self.log)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.okButton = buttons.button(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self._start)
        buttons.rejected.connect(self.reject)
        self._buttons = buttons
        outer.addWidget(buttons)
        self._restore_settings()

    def _restore_settings(self):
        self.dirWidget.setFilePath(
            str(self._settings.value(KEY_GLOBFP_LAST_DIR, "") or ""))

    def _fill_from_canvas(self):
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        if canvas is None:
            self.log.appendPlainText(
                "No hay canvas: escribí el bbox a mano (WGS 84).")
            return
        extent = canvas.mapSettings().destinationCrs()
        bounds = canvas.extent()
        transform = None
        if extent.isValid() and extent.authid() not in ("EPSG:4326",):
            transform = QgsCoordinateTransform(
                extent, QgsCoordinateReferenceSystem("EPSG:4326"),
                QgsProject.instance())
        try:
            if transform is not None:
                bounds = transform.transformBoundingBox(bounds)
        except Exception:  # noqa: BLE001 - fuera del área del CRS
            self.log.appendPlainText(
                "No se pudo transformar la extensión a WGS 84; escribí el "
                "bbox a mano.")
            return
        self.xmin.setText(f"{bounds.xMinimum():.4f}")
        self.ymin.setText(f"{bounds.yMinimum():.4f}")
        self.xmax.setText(f"{bounds.xMaximum():.4f}")
        self.ymax.setText(f"{bounds.yMaximum():.4f}")

    def _start(self):
        try:
            bbox = tuple(float(getattr(self, k).text())
                         for k in ("xmin", "ymin", "xmax", "ymax"))
        except ValueError:
            QMessageBox.warning(self, GLOBFP_TITLE,
                                "Escribí un bbox numérico en WGS 84.")
            return
        try:
            validate_bbox(bbox)
        except PopulationError as exc:
            QMessageBox.warning(self, GLOBFP_TITLE, str(exc))
            return
        if not self.dirWidget.filePath():
            QMessageBox.warning(self, GLOBFP_TITLE,
                                "Elegí la carpeta destino del tile.")
            return
        self._settings.setValue(KEY_GLOBFP_LAST_DIR, self.dirWidget.filePath())
        self.log.appendPlainText("Consultando el índice de figshare…")
        self.okButton.setEnabled(False)
        self._submit(bbox)

    def _submit(self, bbox):
        """Arranca la tarea vía `TaskHost._submit_task` (o inline headless)."""
        task = GlobfpDownloadTask(
            bbox, self.dirWidget.filePath(),
            cache_dir=self._settings.value(KEY_GLOBFP_CACHE_DIR, "") or "",
            refresh=self.refreshIndex.isChecked(),
            settings=self._settings)
        self.task = task
        submit = getattr(self._host, "_submit_task", None)
        if submit is not None:
            task.taskCompleted.connect(self._on_done)
            task.taskTerminated.connect(self._on_fail)
            submit(task)
            return
        ok = task.run()
        task.finished(bool(ok))
        if ok:
            self._on_done()
        else:
            self._on_fail()

    def _on_done(self):
        task = self.task
        self.task = None
        if self._closed or task is None:
            return
        # Detached (diálogo cerrado con la tarea en vuelo): NADA de GUI.
        # El botón vive dentro del try: un C++ borrado no tumba el slot.
        try:
            self.okButton.setEnabled(True)
            QMessageBox.information(
                self, GLOBFP_TITLE,
                "Tile 3D-GloBFP descargado:\n" + "\n".join(task.shp_paths)
                + "\n\nEl tile queda disponible en «Alturas 3D-GloBFP "
                "(.shp, opcional)» del diálogo «Generar población "
                "MATSim…».")
        except RuntimeError:
            pass

    def _on_fail(self):
        task = self.task
        self.task = None
        if self._closed or task is None:
            return
        message = task.error_msg or "La descarga falló."
        try:
            self.okButton.setEnabled(True)
            if message == "Descarga cancelada.":
                QMessageBox.information(self, GLOBFP_TITLE, message)
            else:
                QMessageBox.critical(self, GLOBFP_TITLE, message)
        except RuntimeError:
            pass

    def shutdown(self):
        """Cancela la tarea en vuelo y desata sus señales GUI."""
        task = self.task
        self.task = None
        if task is not None:
            try:
                task.taskCompleted.disconnect(self._on_done)
                task.taskTerminated.disconnect(self._on_fail)
            except (RuntimeError, TypeError):
                pass
            try:
                task.cancel()
            except RuntimeError:
                pass

    def reject(self):  # noqa: D401 - API de QDialog
        if self.task is not None:
            self.shutdown()
        self._closed = True
        super().reject()


# --------------------------------------------------------------------------- #
# Mixin del plugin (patrón EqasimActions)
# --------------------------------------------------------------------------- #


class PopulationActions:
    """Slots de las acciones de población; el host aporta `iface`."""

    population_dialog = None
    globfp_dialog = None

    def _open_population_generate(self, _checked=False):
        dialog = None
        try:
            existing = getattr(self, "population_dialog", None)
            if existing is not None:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
            iface = getattr(self, "iface", None)
            window = iface.mainWindow() if iface is not None else None
            dialog = PopulationDialog(iface, window, host=self)
            self.population_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde slot
            self._report_population_error(exc, "abrir el diálogo de población")
        finally:
            if dialog is not None:
                if getattr(self, "population_dialog", None) is dialog:
                    self.population_dialog = None
                dialog.deleteLater()

    def _open_globfp_download(self, _checked=False):
        dialog = None
        try:
            existing = getattr(self, "globfp_dialog", None)
            if existing is not None:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
            iface = getattr(self, "iface", None)
            window = iface.mainWindow() if iface is not None else None
            dialog = GlobfpDialog(iface, window, host=self)
            self.globfp_dialog = dialog
            dialog.exec()
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde slot
            self._report_population_error(exc, "descargar alturas 3D-GloBFP")
        finally:
            if dialog is not None:
                if getattr(self, "globfp_dialog", None) is dialog:
                    self.globfp_dialog = None
                dialog.deleteLater()

    def _report_population_error(self, exc, action):
        iface = getattr(self, "iface", None)
        if iface is None:
            QgsMessageLog.logMessage(
                f"{type(exc).__name__}: {exc}", LOG_TAG, Qgis.Critical)
            return
        from .action_errors import report_action_error

        report_action_error(iface, exc, action)


def action_specs(plugin):
    """Specs para `mainPlugin.py`: dos acciones en el submenú «Datos»."""
    slot_pop = getattr(plugin, "_open_population_generate", None)
    slot_glo = getattr(plugin, "_open_globfp_download", None)
    if slot_pop is None or slot_glo is None:
        raise AttributeError(
            "El plugin debe componer PopulationActions (slots "
            "_open_population_generate y _open_globfp_download).")
    return [
        {"title": ACTION_TITLE, "object_name": POPULATION_ACTION,
         "slot": slot_pop, "checkable": False},
        {"title": GLOBFP_TITLE, "object_name": GLOBFP_ACTION,
         "slot": slot_glo, "checkable": False},
    ]


__all__ = [
    "ACTION_GROUP",
    "ACTION_TITLE",
    "GLOBFP_ACTION",
    "GLOBFP_TITLE",
    "GLOBFP_SIZE_TOLERANCE_MIN_BYTES",
    "GLOBFP_SIZE_TOLERANCE_RATIO",
    "GLOBFP_ZIP_MAX_FILES",
    "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES",
    "GLOBFP_ZIP_SHAPEFILE_EXTENSIONS",
    "POPULATION_ACTION",
    "DIALOG_ATTRS",
    "GlobfpDialog",
    "GlobfpDownloadTask",
    "PopulationActions",
    "PopulationDialog",
    "PopulationPipelineTask",
    "action_specs",
    "default_globfp_shp",
    "resolve_default_globfp_shp",
    "extract_attractors",
    "extract_buildings",
    "extract_pois",
    "extract_radios",
]
