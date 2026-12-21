"""Lógica pura de la calibración F4 (sin Qt ni QGIS).

Aquí vive lo que se puede probar con pytest estándar:

- descubrir el archivo de volúmenes de la última corrida
  (``output_links.csv`` → ``ITERS/it.N/N.linkstats.txt`` → ``output_events.xml``);
- descubrir la red de respaldo (``output_network.xml``/``network.xml``) cuando
  no hay capa de red cargada en QGIS;
- resolver el punto medio de cada link de ``network.xml`` (matsimkit);
- convertir ``CountsData`` y ``CalibrationResult`` en filas planas para las
  capas de memoria, informando de los conteos que no encuentran su link;
- redactar los mensajes de la barra de mensajes.

La parte QGIS (``QgsVectorLayer`` de memoria, join y renderer) vive en
`counts_layers.py`, que solo se importa desde el hilo GUI.
"""

from __future__ import annotations

import glob
import math
import os
import re
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # solo para anotaciones; matsimkit se importa en cada función
    from matsimkit.counts import CountsData


try:  # dentro del paquete del plugin
    from .vc_logic import (DEFAULT_SAMPLE_PERCENTAGE, SAMPLE_PERCENTAGES,
                           nearest_sample_percentage,
                           sample_factor, sample_percentage_from_factor)
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from vc_logic import (DEFAULT_SAMPLE_PERCENTAGE, SAMPLE_PERCENTAGES,
                          nearest_sample_percentage,
                          sample_factor, sample_percentage_from_factor)
#: Claves de `QgsSettings` (prefijo del plugin). La salida de la corrida y el
#: config se leen de `run_logic` (F3.1); aquí solo se guarda la última entrada.
KEY_COUNTS = "QGIS2MATSim/calibration/counts"
KEY_COUNTS_DIR = "QGIS2MATSim/calibration/counts_dir"
#: Factor que multiplica el simulado antes del GEH (1.0 = sin escalar).
KEY_COUNTS_SCALE = "QGIS2MATSim/calibration/scale"
DEFAULT_COUNTS_SCALE = 1.0
#: Porcentaje de muestra de la corrida (clave vigente; ver `KEY_COUNTS_SCALE`).
KEY_SAMPLE_PERCENTAGE = "QGIS2MATSim/simulation/sample_percentage"

#: Sufijos de compresión que `compress` sabe abrir; el ``.lz4`` de MATSim NO
#: está soportado (no hay backend en las dependencias del plugin).
COMPRESSION_SUFFIXES = ("", ".gz", ".bz2", ".zst", ".zstd")

#: Aliases (normalizados: minúsculas, sin ``_``) del id de link y de estación
#: para «Exportar Conteos».
EXPORT_LINK_ALIASES = ("linkid", "link", "idlink", "edgeid", "edge")
EXPORT_STATION_ALIASES = ("csid", "ninv", "estacion", "station", "stationid")
#: Columnas del formato LARGO (una fila por hora).
EXPORT_HOUR_ALIASES = ("hora", "hour")
EXPORT_VOLUME_ALIASES = ("volumenobservado", "volumen", "volume", "vol",
                         "observado")
#: Mínimo de columnas ``<prefijo>_<hora>`` para reconocer el formato ANCHO.
EXPORT_MIN_HOURS = 12
#: Horas de un día MATSim (counts.xml v1).
EXPORT_HOURS = 24

#: Columna horaria del formato ANCHO: ``<prefijo>_<0..24>`` tras el último
#: separador. Los 4 dígitos de un año (``medidas_2026``) no son una hora.
_WIDE_COLUMN = re.compile(r"^(.*)[_ ](\d{1,2})$")

#: Archivos de volumen que puede escribir el Controler (ver docs/notas-f4.md).
#: `links.csv` + prefijo `output_` = `output_links.csv`; el `linkstats.txt` por
#: iteración se busca aparte en ITERS (`LINKSTATS_PATTERN`).
VOLUME_BASENAMES = ("output_links.csv",)
#: Eventos como último recurso.
EVENTS_BASENAMES = ("output_events.xml",)
#: Red de respaldo, en orden de preferencia (la del Controler primero).
NETWORK_BASENAMES = ("output_network.xml", "network.xml")

#: ``ITERS/it.<n>/<n>.linkstats.txt`` (CalcLinkStats).
LINKSTATS_PATTERN = os.path.join("ITERS", "it.*", "*.linkstats.txt*")

#: Capas persistidas junto a la salida/proyecto: un GeoPackage sobrevive a
#: reabrir el proyecto (las capas `memory` no) y el join se restaura.
COUNTS_GPKG = "qgis2matsim_conteos.gpkg"
CALIBRATION_GPKG = "qgis2matsim_calibracion.gpkg"

_ITERATION = re.compile(r"it\.(\d+)")


class CalibrationWorkError(RuntimeError):
    """Falta un insumo de la calibración (mensaje accionable y en español)."""


# ---------------------------------------------------------------- búsqueda


def _with_suffixes(directory: str, basename: str) -> str | None:
    """Archivo ``basename`` + sufijo de compresión en ``directory``.

    Primero el nombre exacto (compatibilidad con salidas sin ``runId``) y
    después el prefijo de MATSim ``<runId>.<basename>`` (p. ej.
    ``hannover-1pct.output_links.csv.zst``). Del prefijo se devuelve el PRIMER
    match en orden alfabético: la búsqueda es determinista aunque la carpeta
    tenga varias corridas.
    """
    for suffix in COMPRESSION_SUFFIXES:
        candidate = os.path.join(directory, basename + suffix)
        if os.path.isfile(candidate):
            return candidate
    pattern = os.path.join(directory, "*." + glob.escape(basename))
    prefixed: list[str] = []
    for suffix in COMPRESSION_SUFFIXES:
        prefixed.extend(path for path in glob.glob(pattern + suffix)
                        if os.path.isfile(path))
    return sorted(prefixed)[0] if prefixed else None


def find_volume_source(output_dir: str) -> str | None:
    """Archivo de volúmenes simulados de una carpeta de salida, o ``None``.

    Orden (verificado en docs/notas-f4.md):

    1. ``output_links.csv`` (``DefaultFiles.linkscsv`` con prefijo ``output_``)
       — volumen DIARIO por modo, el archivo estándar del Controler.
    2. ``ITERS/it.<n>/<n>.linkstats.txt`` de la iteración más alta — volumen
       horario medio (fallback horario).
    3. ``output_events.xml`` — se agrega contando eventos (último recurso).

    Cada nombre admite el prefijo de MATSim ``<runId>.`` (p. ej.
    ``hannover-1pct.output_links.csv.zst``), que es como salen los archivos
    cuando el config define ``runId``.
    """
    if not output_dir or not os.path.isdir(output_dir):
        return None
    for basename in VOLUME_BASENAMES:
        found = _with_suffixes(output_dir, basename)
        if found:
            return found
    linkstats = _latest_linkstats(output_dir)
    if linkstats:
        return linkstats
    for basename in EVENTS_BASENAMES:
        found = _with_suffixes(output_dir, basename)
        if found:
            return found
    return None


def _latest_linkstats(output_dir: str) -> str | None:
    """``linkstats.txt`` de la iteración más alta (glob sobre ITERS).

    El patrón ``*.linkstats.txt*`` cubre tanto ``10.linkstats.txt`` como el
    nombre con prefijo de MATSim ``10.hannover-1pct.linkstats.txt`` (y sus
    comprimidos). Ante empate de iteración se toma el primero alfabético.
    """
    candidates = sorted(glob.glob(
        os.path.join(output_dir, LINKSTATS_PATTERN)))
    best: tuple[int, str] | None = None
    for path in candidates:
        match = _ITERATION.search(path.replace("\\", "/"))
        if not match:
            continue
        iteration = int(match.group(1))
        if best is None or iteration > best[0]:
            best = (iteration, path)
    return best[1] if best else None


def find_network_source(directories) -> str | None:
    """Primera red ``output_network.xml``/``network.xml`` de las carpetas dadas."""
    seen = set()
    for directory in directories:
        if not directory:
            continue
        key = os.path.normcase(os.path.abspath(str(directory)))
        if key in seen:
            continue
        seen.add(key)
        if not os.path.isdir(directory):
            continue
        for basename in NETWORK_BASENAMES:
            found = _with_suffixes(str(directory), basename)
            if found:
                return found
    return None


# ---------------------------------------------------------------- escala


def _positive_float(value) -> float | None:
    """Float finito > 0, o ``None`` (bool, texto y <= 0 no son válidos)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def read_counts_scale_factor(config_path: str) -> float | None:
    """``counts.countsScaleFactor`` del config.xml, o ``None``.

    MATSim guarda el factor en ``<module name="counts"><param
    name="countsScaleFactor" value="..."/></module>``. Un config ausente,
    ilegible o sin el parámetro devuelve ``None``: el dock conserva su valor.
    """
    if not config_path or not os.path.isfile(config_path):
        return None
    try:
        root = ET.parse(config_path).getroot()
    except (OSError, ET.ParseError):
        return None
    factor = None
    for module in root.iter("module"):
        if module.get("name") != "counts":
            continue
        for param in module.findall("param"):
            if param.get("name") == "countsScaleFactor":
                # ConfigDoc se queda con el último módulo/param repetido.
                factor = _positive_float(param.get("value"))
    return factor


def _settings_positive_float(settings, key) -> float | None:
    """Float > 0 guardado en `settings` para `key`, o `None` si no vale."""
    try:
        value = settings.value(key, None, type=float)
    except (AttributeError, TypeError, ValueError):
        return None
    return _positive_float(value)


def load_sample_percentage(settings) -> float:
    """Porcentaje de muestra guardado (100 % si falta o es inválido).

    Manda la clave vigente `KEY_SAMPLE_PERCENTAGE` (ajustada a las opciones
    del combo). Sin ella se migra la escala antigua de «Ver Calibración»
    (`KEY_COUNTS_SCALE`, un factor): un factor 10 guardado se muestra como
    10 % de muestra.
    """
    percentage = _settings_positive_float(settings, KEY_SAMPLE_PERCENTAGE)
    if percentage is not None:
        return nearest_sample_percentage(percentage)
    factor = _settings_positive_float(settings, KEY_COUNTS_SCALE)
    if factor is not None:
        return sample_percentage_from_factor(factor)
    return DEFAULT_SAMPLE_PERCENTAGE


def load_sample_factor(settings) -> float:
    """Factor del simulado (100 / porcentaje) para escalar antes del GEH."""
    return sample_factor(load_sample_percentage(settings))


def save_sample_percentage(settings, percentage) -> None:
    """Persiste el porcentaje de muestra; un valor inválido guarda 100 %.

    Sincroniza también la clave antigua con el factor equivalente, para que
    cualquier lector previo siga viendo la misma muestra.
    """
    value = _positive_float(percentage)
    snapped = (DEFAULT_SAMPLE_PERCENTAGE if value is None
               else nearest_sample_percentage(value))
    settings.setValue(KEY_SAMPLE_PERCENTAGE, snapped)
    settings.setValue(KEY_COUNTS_SCALE, sample_factor(snapped))


def load_counts_scale(settings) -> float:
    """Factor del simulado (compatibilidad con la clave antigua).

    Se deriva del porcentaje vigente (con migración desde la escala vieja):
    leer solo la clave antigua devolvería 1.0 tras guardar un porcentaje.
    """
    return load_sample_factor(settings)


def save_counts_scale(settings, value) -> None:
    """Persiste un factor del simulado como porcentaje equivalente.

    Un valor inválido guarda el 100 % (factor 1.0), como antes.
    """
    factor = _positive_float(value)
    save_sample_percentage(
        settings,
        DEFAULT_SAMPLE_PERCENTAGE if factor is None
        else sample_percentage_from_factor(factor))


# ------------------------------------------------------------------- red


def midpoint(x1, y1, x2, y2) -> tuple[float, float]:
    """Punto medio de un segmento."""
    return ((float(x1) + float(x2)) / 2.0, (float(y1) + float(y2)) / 2.0)


def link_midpoints_from_doc(doc) -> dict[str, tuple[float, float]]:
    """``link_id -> (x, y)`` del punto medio, desde un ``NetworkDoc``.

    Un link cuyos nodos no existen o no tienen coordenadas válidas se omite:
    el conteo que lo use se reporta como «sin link en la red».
    """
    points: dict[str, tuple[float, float]] = {}
    for link_id, link in doc.links.items():
        from_node = doc.nodes.get(link.node.get("from", ""))
        to_node = doc.nodes.get(link.node.get("to", ""))
        if from_node is None or to_node is None:
            continue
        try:
            x1 = float(from_node.node.get("x"))
            y1 = float(from_node.node.get("y"))
            x2 = float(to_node.node.get("x"))
            y2 = float(to_node.node.get("y"))
        except (TypeError, ValueError):
            continue
        points[link_id] = midpoint(x1, y1, x2, y2)
    return points


def network_midpoints(path: str) -> dict[str, tuple[float, float]]:
    """Punto medio de cada link de un ``network.xml`` (admite .gz/.zst)."""
    from matsimkit.compress import CompressUnavailable
    from matsimkit.io import load_file

    try:
        doc = load_file(str(path))
    except CompressUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - límite con matsimkit
        raise CalibrationWorkError(
            f"No se pudo leer la red {path}: {exc}") from exc
    if getattr(doc, "format", "") != "network":
        raise CalibrationWorkError(
            f"{path} no es un network.xml de MATSim (formato "
            f"{getattr(doc, 'format', '?')!r})")
    points = link_midpoints_from_doc(doc)
    if not points:
        raise CalibrationWorkError(
            f"La red {path} no tiene links con nodos y coordenadas válidas")
    return points


# ------------------------------------------------------------------ filas


def canonical_link_id(value) -> str:
    """Id de link canónico (fuente única: `matsimkit.calibration`).

    Se reexporta con import perezoso porque el plugin debe arrancar aunque
    matsimkit no esté instalado; la semántica no se duplica aquí.
    """
    from matsimkit.calibration import canonical_link_id as _canonical

    return _canonical(value)


def counts_rows(counts: "CountsData", midpoints: dict[str, tuple[float, float]]):
    """Filas de la capa «Conteos» y links del conteo ausentes de la red.

    Una estación con volúmenes por hora se EXPANDE a una fila por hora:
    ``hora`` es esa hora (1..24) y ``volumen_observado`` su valor, nunca el
    total (un counts.xml horario recargado no debe aplanarse a una sola fila).
    Una estación sin desglose (diaria) deja una fila con ``hora=0`` y el total.
    El punto es el punto medio del link; las coordenadas ``x``/``y`` de
    counts_v2 no se usan porque toda la capa se cruza luego por ``link_id``.
    """
    rows = []
    missing: list[str] = []
    for station in counts.stations:
        link_id = canonical_link_id(station.link_id)
        point = midpoints.get(link_id)
        if point is None:
            if link_id not in missing:
                missing.append(link_id)
            continue
        if station.volumes:
            for hour in sorted(station.volumes):
                rows.append({
                    "link_id": link_id,
                    "volumen_observado": float(station.volumes[hour]),
                    "hora": int(hour),
                    "modo": str(station.mode or ""),
                    "x": point[0],
                    "y": point[1],
                })
            continue
        rows.append({
            "link_id": link_id,
            "volumen_observado": float(station.total),
            "hora": int(station.hour) if station.hour is not None else 0,
            "modo": str(station.mode or ""),
            "x": point[0],
            "y": point[1],
        })
    return rows, missing


def geh_rows(results) -> list[dict]:
    """Filas de la capa de calibración: link, volúmenes, GEH y peor hora.

    El ``link_id`` sale CANÓNICO (``"1.0"`` → ``"1"``) para que el join de la
    tabla GEH contra la capa de red compare los mismos ids que la capa
    «Conteos» (que también pasa por `canonical_link_id`).

    El campo ``modo`` identifica la estación (counts_v2 multimodo produce una
    fila por modo). Las estaciones excluidas del GEH por su modo (sin
    volúmenes simulados propios, ``mode_note``) van AL FINAL: el join de QGIS
    toma la primera fila que casa, así que una fila sin GEH no tapa a la del
    modo comparable.
    """
    rows = []
    for result in sorted(results, key=lambda item: bool(item.mode_note)):
        rows.append({
            "link_id": canonical_link_id(result.link_id),
            "observado": float(result.observed),
            "modelado": None if result.modelled is None else float(result.modelled),
            "geh": None if result.geh is None else float(result.geh),
            "geh_max_hora": (None if result.max_hourly_geh is None
                             else float(result.max_hourly_geh)),
            "modo": str(result.mode or ""),
        })
    return rows


def volumes_are_hourly(volumes) -> bool:
    """True si la fuente de volúmenes trae desglose horario."""
    return bool(getattr(volumes, "hourly", None))


def existing_dir(*candidates) -> str | None:
    """Primera carpeta existente de las candidatas (para persistir capas)."""
    for candidate in candidates:
        if not candidate:
            continue
        if os.path.isdir(candidate):
            return str(candidate)
        parent = os.path.dirname(str(candidate))
        if parent and os.path.isdir(parent):
            return parent
    return None


# --------------------------------------------------------- exportar conteos


def _is_empty(value) -> bool:
    """True para NULL/None, NaN y texto vacío (un 0 NO está vacío)."""
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return str(value).strip() == ""


def _wide_hour_groups(headers) -> dict[str, dict[int, str]]:
    """``prefijo -> {etiqueta: columna}`` de las columnas ``<prefijo>_<hora>``."""
    groups: dict[str, dict[int, str]] = {}
    for header in headers:
        text = str(header or "").strip()
        match = _WIDE_COLUMN.match(text)
        if match is None:
            continue
        prefix = match.group(1).strip()
        label = int(match.group(2))
        if not prefix or label > EXPORT_HOURS:
            continue
        groups.setdefault(prefix, {})[label] = text
    return groups


def _hour_shift(labels, what: str) -> dict[int, int]:
    """``etiqueta -> hora MATSim``; valida que 24 no se mezcle con 0..23."""
    from matsimkit.counts import normalize_hour_labels

    order = list(labels)
    normalized = normalize_hour_labels({label: 0.0 for label in order}, what)
    return dict(zip(order, normalized))


def detect_counts_schema(headers) -> dict:
    """Esquema de una capa de conteos a partir de sus nombres de campo.

    Devuelve ``{"kind": "wide", "prefix", "hours": {etiqueta: columna}}`` o
    ``{"kind": "long", "hour": columna, "volume": columna}``. El formato ANCHO
    exige un grupo con al menos `EXPORT_MIN_HOURS` columnas; si no, se intenta
    el LARGO (hora + volumen). Lanza `CountsError` con lo que falta.
    """
    from matsimkit.counts import CountsError

    names = [str(header or "") for header in headers]
    best_prefix = None
    best_labels: dict[int, str] = {}
    for prefix, labels in _wide_hour_groups(names).items():
        if len(labels) < EXPORT_MIN_HOURS:
            continue
        if len(labels) > len(best_labels):
            best_prefix, best_labels = prefix, labels
    if best_prefix is not None:
        _hour_shift(best_labels, f"las columnas horarias de «{best_prefix}»")
        return {"kind": "wide", "prefix": best_prefix,
                "hours": dict(best_labels)}

    from matsimkit.counts import _find_column, _normalize_header

    normalized = [_normalize_header(name) for name in names]
    hour_index = _find_column(normalized, EXPORT_HOUR_ALIASES)
    volume_index = _find_column(normalized, EXPORT_VOLUME_ALIASES)
    if (hour_index is not None and volume_index is not None
            and hour_index != volume_index):
        return {"kind": "long", "hour": names[hour_index],
                "volume": names[volume_index]}
    raise CountsError(
        "La capa no tiene conteos horarios reconocibles: se esperaba un grupo "
        f"de al menos {EXPORT_MIN_HOURS} columnas <prefijo>_0.._23 "
        "(o _1.._24), o una columna de hora junto a una de volumen "
        "(volumen_observado).")


def counts_link_field(headers) -> str | None:
    """Nombre del campo de id de link de una capa de conteos, o ``None``."""
    from matsimkit.counts import _find_column, _normalize_header

    names = [str(header or "") for header in headers]
    normalized = [_normalize_header(name) for name in names]
    index = _find_column(normalized, EXPORT_LINK_ALIASES)
    return names[index] if index is not None else None


def _row_number(value, what: str) -> float:
    """Volumen de una celda: float finito y no negativo; error con contexto."""
    from matsimkit.counts import CountsError

    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CountsError(f"{what}: valor no numérico {value!r}") from exc
    if not math.isfinite(number):
        raise CountsError(f"{what}: valor no finito {value!r}")
    if number < 0:
        raise CountsError(f"{what}: el volumen no puede ser negativo "
                          f"({value!r})")
    return number


def _row_hour(value, index: int, link: str) -> int:
    """Hora entera de una celda del formato LARGO."""
    from matsimkit.counts import CountsError

    text = str(value).strip()
    try:
        return int(text)
    except ValueError:
        pass
    try:
        number = float(text)
    except (TypeError, ValueError) as exc:
        raise CountsError(
            f"fila {index} ({link or 'sin link'}): hora inválida "
            f"{value!r}") from exc
    if not number.is_integer():
        raise CountsError(
            f"fila {index} ({link or 'sin link'}): hora inválida {value!r}")
    return int(number)


def _row_coord(value):
    """Coordenada opcional de una fila; ``None`` si falta o no es numérica."""
    if _is_empty(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _row_mode(row) -> str:
    """Modo declarado en la fila (columna ``modo``), normalizado.

    Misma normalización que ``matsimkit.counts._check_duplicate_links``:
    minúsculas y sin espacios; una capa sin columna ``modo`` es el modo
    heredado (""), legal con cualquier fuente.
    """
    mode = row.get("modo")
    if mode is None:
        return ""
    return str(mode).strip().lower()


def _wide_plan(rows, schema, link_field, station_field):
    """Estaciones del formato ANCHO (una fila por estación)."""
    from matsimkit.counts import CountsError, CountStation

    hours = schema["hours"]
    shift = _hour_shift(hours, "las columnas horarias")
    stations: list[CountStation] = []
    origins: list[int] = []
    skipped = without = 0
    examples: list[str] = []
    for index, row in enumerate(rows, 1):
        link_raw = row.get(link_field)
        station_id = row.get(station_field) if station_field else None
        filled = [(label, header, row.get(header))
                  for label, header in hours.items()
                  if not _is_empty(row.get(header))]
        if not filled:
            if _is_empty(link_raw):
                continue  # fila vacía: se omite en silencio
            skipped += 1
            continue
        link = canonical_link_id(link_raw)
        if not link:
            without += 1
            examples.append(str(station_id).strip()
                            if not _is_empty(station_id) else f"fila {index}")
            continue
        volumes: dict[int, float] = {}
        for label, header, value in filled:
            hour = shift[label]
            volumes[hour] = _row_number(
                value, f"fila {index} ({link!r}): «{header}»")
        stations.append(CountStation(
            link_id=link,
            total=sum(volumes.values()),
            volumes=volumes,
            station_id=("" if _is_empty(station_id)
                        else str(station_id).strip()),
            mode=_row_mode(row),
            x=_row_coord(row.get("x")),
            y=_row_coord(row.get("y")),
        ))
        origins.append(index)
    return stations, origins, skipped, without, examples


def _long_plan(rows, schema, link_field, station_field):
    """Estaciones del formato LARGO (varias filas por link, una por hora)."""
    from matsimkit.counts import CountsError, CountStation

    hour_field = schema["hour"]
    volume_field = schema["volume"]
    grouped: dict[tuple[str, str], dict] = {}
    skipped = without = 0
    examples: list[str] = []
    for index, row in enumerate(rows, 1):
        link = canonical_link_id(row.get(link_field))
        station_id = row.get(station_field) if station_field else None
        raw_hour = row.get(hour_field)
        raw_volume = row.get(volume_field)
        if _is_empty(raw_hour):
            raise CountsError(
                "counts.xml necesita el desglose por hora; la columna hora "
                f"está vacía en la fila {index} (una fila sin hora es un "
                "total diario)")
        hour = _row_hour(raw_hour, index, link)
        if hour == 0:
            raise CountsError(
                "counts.xml necesita el desglose por hora; la columna hora 0 "
                "es un total diario. Exporta una fila por hora (1..24) o usa "
                "la capa con 24 columnas horarias")
        if hour < 1 or hour > EXPORT_HOURS:
            raise CountsError(
                f"fila {index} ({link or 'sin link'}): hora {hour} fuera de "
                "1..24; counts.xml cubre un único día")
        if not link:
            if _is_empty(raw_volume):
                continue
            without += 1
            examples.append(str(station_id).strip()
                            if not _is_empty(station_id) else f"fila {index}")
            continue
        if _is_empty(raw_volume):
            skipped += 1
            continue
        mode = _row_mode(row)
        bucket = grouped.setdefault((link, mode), {
            "volumes": {},
            "station_id": "",
            "row": index,
            "x": _row_coord(row.get("x")),
            "y": _row_coord(row.get("y")),
        })
        if hour in bucket["volumes"]:
            detail = f" del modo {mode!r}" if mode else ""
            raise CountsError(
                f"fila {index}: el link {link!r}{detail} repite la hora "
                f"{hour}; counts.xml admite un único volumen por hora, link "
                "y modo (para varios modos del mismo link cada fila debe "
                "declarar su columna «modo»)")
        bucket["volumes"][hour] = _row_number(
            raw_volume, f"fila {index} ({link!r}): «{volume_field}»")
        if not bucket["station_id"] and not _is_empty(station_id):
            bucket["station_id"] = str(station_id).strip()
        if bucket["x"] is None and not _is_empty(row.get("x")):
            bucket["x"] = _row_coord(row.get("x"))
        if bucket["y"] is None and not _is_empty(row.get("y")):
            bucket["y"] = _row_coord(row.get("y"))

    stations = [
        CountStation(
            link_id=link,
            total=sum(bucket["volumes"].values()),
            volumes=bucket["volumes"],
            station_id=bucket["station_id"],
            mode=mode,
            x=bucket["x"],
            y=bucket["y"],
        )
        for (link, mode), bucket in grouped.items()
    ]
    origins = [bucket["row"] for bucket in grouped.values()]
    return stations, origins, skipped, without, examples


def _check_duplicate_stations(stations, origins) -> None:
    """Un par ``(link, modo)`` repetido es error accionable (MATSim lo rechaza).

    Varios modos del mismo link son estaciones distintas y legales; repetir el
    MISMO link y modo no. Lista cada repetido con sus pares ``N_Inv``/fila
    para que el usuario pueda corregir la asignación (típico tras un snapping
    ambiguo).
    """
    from matsimkit.counts import CountsError

    grouped: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for station, origin in zip(stations, origins):
        mode = (station.mode or "").strip().lower()
        grouped.setdefault((station.link_id, mode), []).append(
            (origin, station.station_id))
    duplicates = [key for key, pairs in grouped.items() if len(pairs) > 1]
    if duplicates:
        parts = []
        for link, mode in duplicates:
            label = f" (modo {mode!r})" if mode else ""
            pairs = "; ".join(
                f"{station_id or 'sin N_Inv'} (fila {origin})"
                for origin, station_id in grouped[(link, mode)])
            parts.append(f"{link!r}{label}: {pairs}")
        raise CountsError(
            "counts.xml no admite loc_id duplicados: dos estaciones caen en "
            f"el mismo link y modo: {' | '.join(parts)}. Revisa la asignación "
            "de links (¿el snapping puso dos puntos en el mismo link? o dos "
            "estaciones del mismo modo comparten link)")


def _export_plan(rows):
    """Clasifica las filas de la capa en estaciones, avisos y conteos."""
    from matsimkit.counts import CountsError, _find_column, _normalize_header

    rows = list(rows or [])
    if not rows:
        raise CountsError(
            "La capa de conteos no tiene filas: agrega los puntos de conteo "
            "(con link_id y volúmenes por hora) antes de exportar")
    headers: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                headers.append(key)
    schema = detect_counts_schema(headers)
    link_field = counts_link_field(headers)
    if link_field is None:
        raise CountsError(
            "La capa no tiene un campo de link de MATSim: agrega link_id "
            "(o link/edge_id) con el id de link asignado antes de exportar")
    normalized = [_normalize_header(header) for header in headers]
    station_index = _find_column(normalized, EXPORT_STATION_ALIASES)
    station_field = (headers[station_index]
                     if station_index is not None else None)

    if schema["kind"] == "wide":
        stations, origins, skipped, without, examples = _wide_plan(
            rows, schema, link_field, station_field)
    else:
        stations, origins, skipped, without, examples = _long_plan(
            rows, schema, link_field, station_field)
    _check_duplicate_stations(stations, origins)
    if not stations:
        raise CountsError(
            "La capa no tiene ninguna estación exportable: todas las filas "
            "están sin link_id o sin volúmenes por hora")

    partial = sum(1 for station in stations
                  if len(station.volumes) < EXPORT_HOURS)
    warnings: list[str] = []
    if skipped:
        warnings.append(
            f"{skipped} fila(s) sin ningún volumen horario se omiten del "
            "counts.xml.")
    if without:
        sample = ", ".join(examples[:3])
        rest = f" y {len(examples) - 3} más" if len(examples) > 3 else ""
        warnings.append(
            f"{without} fila(s) con volúmenes pero sin link_id se omiten: "
            f"{sample}{rest}.")
    if partial:
        warnings.append(
            f"{partial} estación(es) con desglose parcial de horas "
            f"(menos de {EXPORT_HOURS}).")
    stats = {
        "stations": len(stations),
        "skipped_null": skipped,
        "without_link": without,
        "partial": partial,
    }
    return stations, stats, tuple(warnings)


def counts_export_from_rows(rows):
    """Estaciones de counts.xml y avisos a partir de filas planas de la capa.

    Detecta el formato por los nombres de columna: ANCHO (un grupo de al menos
    12 columnas ``<prefijo>_<hora>``, con etiquetas 0..23 o 1..24) o LARGO
    (columnas ``hora`` + ``volumen_observado``). Una fila vacía se omite en
    silencio; una con volúmenes pero sin ``link_id`` se omite con aviso. Las
    estaciones parciales se permiten y se informan.
    """
    stations, _stats, warnings = _export_plan(rows)
    return stations, list(warnings)


def counts_export_summary(rows) -> dict:
    """Conteos del mensaje de éxito (la misma clasificación que el export)."""
    _stations, stats, _warnings = _export_plan(rows)
    return stats


# --------------------------------------------------------------- mensajes


def format_counts_message(counts: "CountsData", rows, missing: list[str],
                          network_source: str = "") -> str:
    """Mensaje de «Cargar Conteos» (nunca omite los conteos sin link).

    ``rows`` son las filas creadas en la capa: una fuente horaria produce una
    fila por hora, así que el mensaje informa los LINKS con conteo y las filas
    (contar solo filas haría parecer que hay N links distintos).
    """
    links = len({row.get("link_id") for row in rows})
    text = (f"Conteos cargados: {len(counts)} estación(es) "
            f"(formato {counts.fmt or '?'}). Capa «Conteos» con {links} "
            f"link(s) con conteo ({len(rows)} fila(s))")
    if network_source:
        text += f", red {os.path.basename(network_source)}"
    text += "."
    if missing:
        sample = ", ".join(repr(link) for link in missing[:3])
        rest = len(missing) - 3
        if rest > 0:
            sample += f" y {rest} más"
        text += (f" {len(missing)} link(s) del conteo no están en la red: "
                 f"{sample}.")
    warnings = getattr(counts, "warnings", ())
    if warnings:
        extra = f" y {len(warnings) - 1} aviso(s) más" if len(warnings) > 1 else ""
        text += f" Aviso: {warnings[0]}{extra}."
    return text


def format_counts_export_message(path: str, n_stations: int,
                                 n_skipped_null: int, n_sin_link: int,
                                 partial_count: int) -> str:
    """Mensaje de «Exportar Conteos» (nombra todo lo que quedó fuera)."""
    name = os.path.basename(str(path)) if path else "counts.xml"
    text = (f"counts.xml exportado: {n_stations} estación(es) horaria(s) en "
            f"{name} (horas 1..24).")
    if n_skipped_null:
        text += f" {n_skipped_null} fila(s) sin volúmenes se omitieron."
    if n_sin_link:
        text += (f" {n_sin_link} fila(s) con volúmenes pero sin link_id se "
                 "omitieron.")
    if partial_count:
        text += (f" {partial_count} estación(es) con desglose parcial de "
                 "horas.")
    return text


def format_no_volumes_message(output_dir: str) -> str:
    """Mensaje crítico cuando no aparecen volúmenes simulados en ninguna parte.

    Lo comparten «Ver Calibración» y «Reporte de Calibración»: describe qué
    se busca (los mismos archivos que `find_volume_source`) y dónde se buscó.
    """
    return ("No encuentro volúmenes simulados: se busca output_links.csv "
            "o <runId>.output_links.csv (también .gz/.zst), "
            "ITERS/it.N/N.linkstats.txt o N.<runId>.linkstats.txt y "
            "output_events.xml o <runId>.output_events.xml en la "
            "carpeta de salida de la última corrida "
            f"({output_dir or 'sin registrar'}). Ejecuta la "
            "simulación con el dock «Panel de Control MATSim» o indica su salida.")


def format_calibration_message(summary: dict, volume_source: str,
                               mode: str = "", hourly_source: bool = False) -> str:
    """Mensaje de «Ver Calibración» etiquetando ESCALA y cobertura.

    `summary["scale"]` distingue GEH diario de GEH máximo horario; la fuente
    se nombra aparte para no confundir «fuente horaria» con «GEH horario».
    `summary["scale_factor"]` (el factor aplicado al simulado) solo se muestra
    cuando no es 1.0, para no cambiar el mensaje del flujo por defecto.
    """
    source = os.path.basename(volume_source) if volume_source else "?"
    scale = summary.get("scale", "diario")
    coverage = int(summary.get("coverage", 24))
    if scale == "horario":
        etiqueta = "GEH máximo horario"
    elif scale == "diario":
        etiqueta = "GEH diario"
        if hourly_source and summary.get("hourly_links"):
            etiqueta += " (máximo horario en la tabla)"
    else:
        etiqueta = "sin GEH"
    origen = "fuente horaria" if hourly_source else "fuente diaria"
    modal = f", vol_{mode}" if mode else ""
    factor = summary.get("scale_factor", 1.0)
    try:
        factor = float(factor)
    except (TypeError, ValueError):
        factor = 1.0
    if not math.isfinite(factor) or factor <= 0:
        factor = 1.0
    escalado = (f", muestra del {100.0 / factor:g} % (simulado ×{factor:g})"
                if factor != 1.0 else "")
    text = (f"Calibración ({etiqueta}, {origen}{modal}{escalado}, cobertura "
            f"{coverage}/24 h) sobre {source}: ")
    evaluated = int(summary.get("evaluated", 0))
    text += (f"{summary['links']} link(s) con conteo, {summary['matched']} con "
             f"volumen simulado")
    if summary["unmatched"]:
        text += f" y {summary['unmatched']} sin volumen"
    text += "."
    if evaluated:
        text += (f" GEH diario < 5: {summary['ok']} "
                 f"({summary['pct_ok']:.1f} %); 5-10: {summary['revisar']}; "
                 f"≥ 10: {summary['malo']}")
        if summary["mean_geh"] is not None:
            text += f"; medio {summary['mean_geh']:.2f}"
        if summary["max_geh"] is not None:
            text += f"; peor {summary['max_geh']:.2f}"
            if summary["worst_link"]:
                text += f" ({summary['worst_link']})"
        text += "."
    if summary.get("hourly_links") and summary.get("max_hourly_geh") is not None:
        text += (f" {summary['hourly_links']} link(s) con GEH horario "
                 f"(peor hora {summary['max_hourly_geh']:.2f}).")
    if summary.get("partial"):
        text += (f" {summary['partial']} link(s) con cobertura parcial (sin "
                 "GEH diario).")
    if summary.get("mode_excluded"):
        text += (f" {summary['mode_excluded']} estación(es) de modos sin "
                 "volúmenes simulados de su modo quedan sin GEH.")
    return text


#: Expresión del valor de GEH: diario o, si no hay, el peor horario. Es la
#: misma que usa el renderer del mapa de calor (`counts_layers` la reutiliza).
GEH_VALUE_EXPRESSION = 'coalesce("geh", "geh_max_hora")'

#: Tooltip nativo de QGIS (Map Tips) para un link calibrado: GEH, volumen
#: simulado y observado. `coalesce`/`format_number` garantizan que un link
#: sin GEH (sin join o sin conteo) muestra «—» en vez de romper el tooltip
#: con NULL. Sin QGIS: es solo texto que QGIS evalúa.
GEH_MAP_TIP_SENTINEL = "—"


def geh_map_tip_expression() -> str:
    """Expresión QGIS del Map Tip de calibración.

    Los tres datos salen de los campos que `join_geh_layer` une a la red
    (``geh``/``geh_max_hora``/``modelado``/``observado``); el GEH usa el
    mismo fallback horario que pinta el mapa de calor.
    """
    def _shown(field: str, decimals: int) -> str:
        return (f"coalesce(format_number({field}, {decimals}), "
                f"'{GEH_MAP_TIP_SENTINEL}')")

    geh = _shown(GEH_VALUE_EXPRESSION, 2)
    sim = _shown('"modelado"', 0)
    obs = _shown('"observado"', 0)
    return (f"concat('GEH: ', {geh}, ' · Simulado: ', {sim}, "
            f"' · Observado: ', {obs})")


def load_volumes(path: str, mode: str | None = None):
    """Volúmenes simulados con el lector de matsimkit (eventos incluidos)."""
    from matsimkit.calibration import read_link_volumes

    return read_link_volumes(path, mode=mode)
