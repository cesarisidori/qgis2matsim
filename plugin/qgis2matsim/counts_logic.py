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
import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # solo para anotaciones; matsimkit se importa en cada función
    from matsimkit.counts import CountsData

#: Claves de `QgsSettings` (prefijo del plugin). La salida de la corrida y el
#: config se leen de `run_logic` (F3.1); aquí solo se guarda la última entrada.
KEY_COUNTS = "QGIS2MATSim/calibration/counts"
KEY_COUNTS_DIR = "QGIS2MATSim/calibration/counts_dir"

#: Sufijos de compresión que `compress` sabe abrir; el ``.lz4`` de MATSim NO
#: está soportado (no hay backend en las dependencias del plugin).
COMPRESSION_SUFFIXES = ("", ".gz", ".bz2", ".zst", ".zstd")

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
    """Primer ``basename`` + sufijo de compresión que exista en ``directory``."""
    for suffix in COMPRESSION_SUFFIXES:
        candidate = os.path.join(directory, basename + suffix)
        if os.path.isfile(candidate):
            return candidate
    return None


def find_volume_source(output_dir: str) -> str | None:
    """Archivo de volúmenes simulados de una carpeta de salida, o ``None``.

    Orden (verificado en docs/notas-f4.md):

    1. ``output_links.csv`` (``DefaultFiles.linkscsv`` con prefijo ``output_``)
       — volumen DIARIO por modo, el archivo estándar del Controler.
    2. ``ITERS/it.<n>/<n>.linkstats.txt`` de la iteración más alta — volumen
       horario medio (fallback horario).
    3. ``output_events.xml`` — se agrega contando eventos (último recurso).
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
    """``linkstats.txt`` de la iteración más alta (glob sobre ITERS)."""
    candidates = glob.glob(os.path.join(output_dir, LINKSTATS_PATTERN))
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
    """Id de link canónico: sin espacios y sin decimales falsos.

    QGIS guarda ids enteros en campos double (1.0) y los CSV pueden traer
    1.0: ambos deben casear con "1". Un número no entero se reescribe igual
    a ambos lados (1.10 → 1.1); no-string no numérico → str strippeado.
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        number = float(text)
    except (TypeError, ValueError):
        return text
    if not number.is_integer():
        return str(number)
    try:  # enteros largos: int(text) no pierde dígitos como el float
        return str(int(text))
    except ValueError:
        return str(int(number))


def counts_rows(counts: "CountsData", midpoints: dict[str, tuple[float, float]]):
    """Filas de la capa «Conteos» y links del conteo ausentes de la red.

    Una fila por estación: ``link_id``, ``volumen_observado`` (total de la
    estación) y ``hora`` (0 si el conteo no trae desglose horario). El punto es
    el punto medio del link; las coordenadas ``x``/``y`` de counts_v2 no se
    usan porque toda la capa se cruza luego por ``link_id``.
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
        rows.append({
            "link_id": link_id,
            "volumen_observado": float(station.total),
            "hora": int(station.hour) if station.hour is not None else 0,
            "x": point[0],
            "y": point[1],
        })
    return rows, missing


def geh_rows(results) -> list[dict]:
    """Filas de la capa de calibración: link, volúmenes, GEH y peor hora."""
    rows = []
    for result in results:
        rows.append({
            "link_id": result.link_id,
            "observado": float(result.observed),
            "modelado": None if result.modelled is None else float(result.modelled),
            "geh": None if result.geh is None else float(result.geh),
            "geh_max_hora": (None if result.max_hourly_geh is None
                             else float(result.max_hourly_geh)),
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


# --------------------------------------------------------------- mensajes


def format_counts_message(counts: "CountsData", placed: int, missing: list[str],
                          network_source: str = "") -> str:
    """Mensaje de «Cargar Conteos» (nunca omite los conteos sin link)."""
    text = (f"Conteos cargados: {len(counts)} estación(es) "
            f"(formato {counts.fmt or '?'}). Capa «Conteos» con {placed} punto(s)")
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


def format_calibration_message(summary: dict, volume_source: str,
                               mode: str = "", hourly_source: bool = False) -> str:
    """Mensaje de «Ver Calibración» etiquetando ESCALA y cobertura.

    `summary["scale"]` distingue GEH diario de GEH máximo horario; la fuente
    se nombra aparte para no confundir «fuente horaria» con «GEH horario».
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
    text = (f"Calibración ({etiqueta}, {origen}{modal}, cobertura "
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
    return text


def load_volumes(path: str, mode: str | None = None):
    """Volúmenes simulados con el lector de matsimkit (eventos incluidos)."""
    from matsimkit.calibration import read_link_volumes

    return read_link_volumes(path, mode=mode)
