"""Perfil horario 24 h observado vs simulado para el dock de Ajuste Rápido.

FRONTERA DE RESPONSABILIDAD (decidida en el Hito 3.2): el parseo de
``linkstats.txt`` y de ``output_events.xml*`` NO se duplica aquí; vive en
``matsimkit.calibration.read_link_volumes`` (la misma lectura que usa «Ver
Calibración»). Este módulo solo aporta lo que aquella capa no resuelve para el
dock:

- encontrar el ``linkstats.txt`` de la iteración más alta de una carpeta de
  salida (con sufijos de compresión) y, como último recurso, los eventos. La
  búsqueda (12 líneas de glob) se repite en vez de importar
  ``vc_logic.find_linkstats`` para que este módulo sea autónomo y se pruebe sin
  el resto del plugin ni QGIS;
- aislar las 24 horas del link seleccionado;
- comparar contra el conteo horario que ya leyó el panel (``Conteos``) y
  devolver filas listas para pintar.

Es lógica PURA (sin Qt ni QGIS): se prueba con archivos temporales. La
presentación elegida es una ``QTableWidget`` de 24 filas en el dock (columnas
Hora / Observado / Simulado / GEH). No se usa Qt Charts: sería una dependencia
nueva y la tabla cubre la comparación. La "barra" textual no se duplica en la
UI porque la columna GEH y el total 24 h ya resumen el perfil.

Los eventos se aceptan solo si el archivo no supera :data:`MAX_EVENTS_BYTES`:
``volumes_from_events`` recorre el XML completo y ejecutarlo en el hilo GUI
sobre un archivo de varios GB congelaría QGIS. Por encima del límite se
devuelve una nota que apunta a «Ver Calibración» (worker).
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass

#: Horas de MATSim: 1 = 00:00-01:00 … 24 = 23:00-24:00.
HOURS = tuple(range(1, 25))

#: Tope para leer eventos en el hilo GUI (32 MiB). Un archivo mayor se evita;
#: el dock lo informa y «Ver Calibración» lo procesa en su worker.
MAX_EVENTS_BYTES = 32 * 1024 * 1024

#: ``ITERS/it.<n>/<n>.linkstats.txt[.gz|.bz2|.zst|.zstd]`` (con el prefijo de
#: ``runId`` que MATSim añade: ``<n>.<runId>.linkstats.txt``).
_LINKSTATS_GLOB = os.path.join("ITERS", "it.*", "*.linkstats.txt*")
_ITERATION = re.compile(r"it\.(\d+)", re.IGNORECASE)

#: ``output_events.xml*`` (también con prefijo de ``runId``).
_EVENTS_GLOB = "*events.xml*"

#: Prefijos de URI de capa que no son una ruta de archivo.
_URI_PREFIXES = (
    "memory:", "memory?", "point?", "linestring?", "polygon?",
    "multipoint?", "multilinestring?", "multipolygon?", "none?",
    "wms:", "wfs:", "wmts:", "http://", "https://",
)


@dataclass(frozen=True)
class HourlyRow:
    """Una hora del perfil: observado y simulado pueden faltar por separado."""

    hour: int
    observed: float | None
    simulated: float | None
    geh: float | None


@dataclass(frozen=True)
class HourlySource:
    """Fuente horaria encontrada (o el motivo de no poder usarla).

    ``path`` vacío significa «no hay fuente». ``note`` no vacío con ``path``
    vacío explica por qué se descartó una fuente (p. ej. eventos demasiado
    grandes); el panel lo muestra como aviso, sin abrir la tabla.
    """

    path: str = ""
    kind: str = ""
    note: str = ""


# --------------------------------------------------------------- búsqueda


def output_dir_for_source(source) -> str | None:
    """Carpeta de salida implícita en la fuente de una capa, o ``None``.

    ``output_links.csv`` y ``output_network.xml`` viven en la carpeta de
    salida de MATSim, junto a ``ITERS/``. Acepta también el GeoPackage de
    sesión (``...gpkg|layername=mk_links``): su carpeta puede ser la de salida
    si el usuario guardó ahí el escenario. Una URI de memoria/WMS o un texto
    sin ruta devuelven ``None`` (no hay archivo que inspeccionar).
    """
    if not source:
        return None
    path = str(source).split("|", 1)[0].strip()
    if not path:
        return None
    lowered = path.lower()
    if lowered.startswith(_URI_PREFIXES):
        return None
    if os.path.isdir(path):
        return path
    if os.path.isfile(path) or os.path.splitext(path)[1]:
        return os.path.dirname(os.path.abspath(path))
    return None


def _highest_iteration(directory: str, pattern: str) -> str | None:
    """Archivo del glob con mayor ``it.<n>``; empate = primero alfabético."""
    if not directory or not os.path.isdir(directory):
        return None
    best: tuple[int, str] | None = None
    for path in sorted(glob.glob(os.path.join(directory, pattern))):
        if not os.path.isfile(path):
            continue
        match = _ITERATION.search(path.replace("\\", "/"))
        if not match:
            continue
        iteration = int(match.group(1))
        if best is None or iteration > best[0]:
            best = (iteration, path)
    return best[1] if best else None


def find_linkstats(output_dir) -> str | None:
    """``ITERS/it.<n>/…linkstats.txt*`` de la iteración más alta, o ``None``."""
    return _highest_iteration(str(output_dir or ""), _LINKSTATS_GLOB)


def find_events(output_dir) -> str | None:
    """``output_events.xml*`` (o prefijado con ``runId``) de la carpeta."""
    directory = str(output_dir or "")
    if not directory or not os.path.isdir(directory):
        return None
    matches = sorted(path for path in
                     glob.glob(os.path.join(directory, _EVENTS_GLOB))
                     if os.path.isfile(path))
    if not matches:
        return None
    exact = [path for path in matches
             if os.path.basename(path).startswith("output_events.xml")]
    return (exact or matches)[0]


def hourly_source(directories, *, allow_events: bool = True,
                  max_events_bytes: int = MAX_EVENTS_BYTES) -> HourlySource:
    """Primera fuente horaria útil entre las carpetas dadas.

    Prioridad: ``linkstats`` de cualquier carpeta antes que eventos, porque es
    el archivo que el ticket pide y no exige recorrer eventos. Un
    ``linkstats`` ausente se sustituye por eventos solo si el archivo no pasa
    de ``max_events_bytes``; si lo pasa se devuelve la nota explicativa.
    """
    seen: set[str] = set()
    unique: list[str] = []
    for directory in directories or ():
        if not directory:
            continue
        key = os.path.normcase(os.path.abspath(str(directory)))
        if key in seen:
            continue
        seen.add(key)
        unique.append(str(directory))

    for directory in unique:
        path = find_linkstats(directory)
        if path:
            return HourlySource(path, "linkstats")

    if not allow_events:
        return HourlySource()
    for directory in unique:
        path = find_events(directory)
        if not path:
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size <= max_events_bytes:
            return HourlySource(path, "events")
        megabytes = size / (1024 * 1024)
        limit = max_events_bytes / (1024 * 1024)
        return HourlySource(
            "", "events",
            note=(f"los eventos ({megabytes:.0f} MB) superan el límite del "
                  f"panel ({limit:.0f} MB): usa «Ver Calibración», que los "
                  "lee en segundo plano"))
    return HourlySource()


# ----------------------------------------------------------------- lectura


def _canonical(value) -> str:
    from matsimkit.calibration import canonical_link_id

    return canonical_link_id(value)


def link_hourly(path, link_id, reader=None) -> dict[int, float]:
    """``{hora: volumen}`` del link en ``path`` (vacío si no aparece).

    ``reader`` permite inyectar ``read_link_volumes`` en pruebas; por defecto
    se usa el de ``matsimkit.calibration``, que detecta linkstats, CSV y
    eventos. Las claves se comparan en forma canónica (``1.0`` == ``1``).
    """
    if reader is None:
        from matsimkit.calibration import read_link_volumes

        reader = read_link_volumes
    volumes = reader(str(path))
    hourly_map = getattr(volumes, "hourly", {})
    wanted = _canonical(link_id)
    bucket = None
    # Camino rápido: la clave tal cual o su forma canónica (``1.0`` -> ``1``).
    for candidate in (str(link_id).strip(), wanted):
        if candidate in hourly_map:
            bucket = hourly_map[candidate]
            break
    else:
        # Fallback solo si ninguna clave coincide literalmente (ids raros):
        # evita canonicalizar todo el archivo en el caso normal.
        for key, values in hourly_map.items():
            if _canonical(key) == wanted:
                bucket = values
                break
    if not bucket:
        return {}
    found: dict[int, float] = {}
    for hour, value in bucket.items():
        try:
            number = int(hour)
        except (TypeError, ValueError):
            continue
        if not 1 <= number <= 24 or value is None:
            continue
        try:
            found[number] = float(value)
        except (TypeError, ValueError):
            continue
    return found


def hourly_geh(observed, simulated) -> float | None:
    """GEH de la hora o ``None`` si falta un dato o el volumen no es válido."""
    if observed is None or simulated is None:
        return None
    from matsimkit.calibration import geh

    try:
        return geh(simulated, observed)
    except ValueError:
        return None


def _clean(values) -> dict[int, float]:
    """Copia ``{hora: float >= 0}`` quedándose solo con horas 1..24."""
    clean: dict[int, float] = {}
    for hour, value in (values or {}).items():
        try:
            number = int(hour)
            volume = float(value)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= 24:
            clean[number] = volume
    return clean


def hourly_rows(observed=None, simulated=None,
                sample_percentage: float = 100.0) -> list[HourlyRow]:
    """24 filas (hora 1..24) con observado, simulado y su GEH.

    El simulado se escala al 100 % de la demanda con
    ``vc_logic.sample_factor(sample_percentage)`` antes del GEH (y así se
    muestra en la tabla, comparable con el observado); el 100 % por defecto
    no altera los valores de la fuente.
    """
    try:
        from .vc_logic import scaled_volume
    except ImportError:  # módulo suelto en pruebas
        from vc_logic import scaled_volume

    observed_hours = _clean(observed)
    simulated_hours = _clean(simulated)
    rows = []
    for hour in HOURS:
        count = observed_hours.get(hour)
        model = scaled_volume(simulated_hours.get(hour), sample_percentage) \
            if hour in simulated_hours else None
        rows.append(HourlyRow(hour, count, model,
                              hourly_geh(count, model)))
    return rows


def totals(rows) -> tuple[float | None, float | None, float | None]:
    """``(observado, simulado, peor_geh)`` de las filas; ``None`` sin datos."""
    observed_values = [row.observed for row in rows
                       if row.observed is not None]
    simulated_values = [row.simulated for row in rows
                        if row.simulated is not None]
    geh_values = [row.geh for row in rows if row.geh is not None]
    observed_total = sum(observed_values) if observed_values else None
    simulated_total = sum(simulated_values) if simulated_values else None
    worst_geh = max(geh_values) if geh_values else None
    return observed_total, simulated_total, worst_geh
