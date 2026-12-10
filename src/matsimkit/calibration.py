"""Calibración: GEH, volúmenes simulados y comparación con los conteos.

Fórmula del GEH (estándar UK, Royal 1978; idéntica a
``org/matsim/counts/CountSimComparisonImpl.calculateGEHValue``)::

    GEH = sqrt( 2 * (M - C)^2 / (M + C) )

con ``M`` el volumen modelado (simulado) y ``C`` el observado (conteo).

Escalas y cobertura (regla dura): MATSim nunca compara un día parcial contra un
total diario. ``CountsComparisonAlgorithm.compare`` recorre ``hour = 1..24`` y
solo compara las horas presentes en el conteo (``if volume != null``) contra el
``VolumesAnalyzer`` de ESA hora. Por eso:

- con fuente de volumen DIARIA (``output_links.csv``, suma de 25 bins):
  - conteo de 24 h ⇒ GEH diario;
  - conteo parcial ⇒ **no** hay GEH diario. Si hay fuente horaria disponible
    (``linkstats.txt``/eventos) se calcula el GEH de las horas presentes; si no,
    `calibrate` lanza `CalibrationError` con la cobertura y la alternativa.
- con fuente horaria también se guarda el GEH por hora; el diario solo existe
  si el conteo cubre las 24 h.

Volúmenes simulados (verificado en matsim-libs master):

- ``output_links.csv`` (``Controler.DefaultFiles.linkscsv="links.csv"`` +
  ``OUTPUT_PREFIX``; ``LinkStatsControlerListener.notifyShutdown``) con
  ``link,…,modes,vol_<modo>…``; ``vol_<modo>`` es la suma de los bins del
  ``VolumesAnalyzer`` ⇒ **diario**.
- ``ITERS/it.<n>/<n>.linkstats.txt`` (``CalcLinkStats.writeFile``): TSV con
  ``HRS<h>-<h+1>avg`` (media sobre iteraciones, todos los modos). Solo 24 h:
  el bin de overflow (>24 h) NO entra en su columna diaria.
- ``output_events.xml``: se cuentan EVENTOS ``left link`` (un incremento por
  evento, sin deduplicar), que es lo único que incrementa volumen en
  ``VolumesAnalyzer.handleEvent(LinkLeaveEvent)``;
  ``VehicleEntersTrafficEvent`` solo registra el modo. El bin de overflow
  (``time > 24*3600-1``) se expone como hora 25, igual que el índice 24 del
  array de 25 bins del analizador.

Lectura: una descompresión COMPLETA por CSV/TSV (se lee una vez a ``str`` y se
reutiliza cabecera, delimitador y filas; el archivo entero permanece en
memoria) más un *peek* acotado de la primera línea para detectar el formato.
Los eventos se leen en streaming con `io.TextIOWrapper` sobre
`compress.open_binary` (también para ``.zst``).
"""

from __future__ import annotations

import csv
import io
import math
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from . import compress
from .counts import (
    CAR_MODES,
    CountsData,
    CountsError,
    SECONDS_PER_HOUR,
    _float,
    _normalize_header,
    decode_text,
    detect_delimiter,
    normalize_hour_labels,
    reject_thousands,
)

__all__ = [
    "CalibrationError",
    "CalibrationResult",
    "LinkVolumes",
    "GEH_GOOD",
    "GEH_ACCEPTABLE",
    "FULL_DAY_HOURS",
    "geh",
    "geh_class",
    "canonical_link_id",
    "calibrate",
    "summary",
    "read_link_volumes",
    "volumes_from_events",
    "find_mode_columns",
]

#: Umbrales estándar del GEH: < 5 bueno, 5..10 revisar, >= 10 malo.
GEH_GOOD = 5.0
GEH_ACCEPTABLE = 10.0

#: Horas de un día completo (1..24). Un conteo debe cubrirlas todas para
#: admitir comparación diaria contra un volumen diario.
FULL_DAY_HOURS = frozenset(range(1, 25))

#: Modo por defecto de ``output_links.csv`` si existe ``vol_car``.
DEFAULT_MODE = "car"

#: Único tipo de evento que suma volumen en `VolumesAnalyzer`.
VOLUME_EVENT_TYPES = ("left link",)

#: Fin del día simulado para el bin de overflow (`VolumesAnalyzer` usa 25 bins).
LAST_DAY_SECOND = 24 * SECONDS_PER_HOUR - 1
#: Hora sintética del bin de overflow (> 86399 s), igual que el índice 24.
OVERFLOW_HOUR = 25

#: Columnas horarias de ``linkstats.txt``: ``HRS0-1avg`` es la hora 1.
_LINKSTATS_HOUR = re.compile(r"^HRS(\d+)-(\d+)$", re.IGNORECASE)


class CalibrationError(ValueError):
    """Volumen simulado ilegible, inconsistente o no comparable."""


@dataclass(frozen=True)
class LinkVolumes:
    """Volumen simulado por link.

    ``daily`` es el total diario; ``hourly`` guarda ``hora -> volumen`` cuando
    la fuente lo trae (hora 25 = overflow de >24 h en eventos). ``mode``
    identifica el modo (``car`` en ``output_links.csv``; vacío si la fuente
    mezcla modos, como ``linkstats`` o los eventos).
    """

    daily: dict[str, float] = field(default_factory=dict)
    hourly: dict[str, dict[int, float]] = field(default_factory=dict)
    mode: str = ""
    source: str = ""
    fmt: str = ""  # output_links | csv | csv_hourly | linkstats | events

    def __len__(self) -> int:
        return len(self.daily)

    def volume(self, link_id: str) -> float | None:
        """Volumen diario del link, o ``None`` si no está en el archivo."""
        return self.daily.get(link_id)

    def hourly_for(self, link_id: str) -> dict[int, float]:
        """Volumen por hora del link (vacío si la fuente es diaria)."""
        return self.hourly.get(link_id, {})


# ---------------------------------------------------------------- GEH puro


def _number(value, what: str) -> float:
    """Float finito y no negativo; ``ValueError`` con el nombre del valor."""
    if isinstance(value, bool):
        raise ValueError(f"El {what} debe ser numérico (recibido {value!r})")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"El {what} debe ser numérico (recibido {value!r})") from exc
    if math.isnan(number):
        raise ValueError(f"El {what} no puede ser NaN")
    if math.isinf(number):
        raise ValueError(f"El {what} no puede ser infinito")
    if number < 0:
        raise ValueError(f"El {what} no puede ser negativo (recibido {value!r})")
    return number


def geh(modelled, observed) -> float:
    """GEH entre volumen modelado y observado (Royal 1978).

    ``GEH = sqrt(2 * (M - C)^2 / (M + C))``; con ``M + C == 0`` devuelve 0.0
    como guarda algebraica (``calibrate`` NO usa ese 0: un 0/0 no es una
    calibración válida y se deja como «sin dato»). Lanza ``ValueError`` con
    volúmenes negativos, NaN, infinitos, booleanos o no numéricos.
    """
    model = _number(modelled, "volumen modelado")
    count = _number(observed, "volumen observado")
    total = model + count
    if total == 0:
        return 0.0
    return math.sqrt(2.0 * (model - count) ** 2 / total)


def geh_class(value) -> str:
    """Clasificación del GEH: ``ok`` (<5), ``revisar`` (5..<10), ``malo`` (>=10).

    ``None``, booleanos o no finitos se clasifican como ``sin_dato`` (gris),
    coherente con `_number`: ``True`` no es una medida.
    """
    if value is None or isinstance(value, bool):
        return "sin_dato"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "sin_dato"
    if math.isnan(number) or math.isinf(number):
        return "sin_dato"
    if number < GEH_GOOD:
        return "ok"
    if number < GEH_ACCEPTABLE:
        return "revisar"
    return "malo"


# --------------------------------------------------- volúmenes de la corrida


def _volume_float(value, what: str) -> float:
    """``counts._float`` con el tipo de error de este módulo."""
    try:
        return _float(value, what)
    except ValueError as exc:
        raise CalibrationError(str(exc)) from exc


def _as_calibration_error(exc: Exception) -> CalibrationError:
    return CalibrationError(str(exc))


def _peek_first_line(path: str, limit: int = 1 << 16) -> str:
    """Primera línea del archivo con lectura STREAMING (sirve para .zst)."""
    try:
        with compress.open_binary(path) as fh:
            raw = fh.readline(limit)
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise CalibrationError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise CalibrationError(f"No se pudo leer {path}: {exc}") from exc
    try:
        text = decode_text(raw, path)
    except CountsError as exc:
        raise _as_calibration_error(exc) from exc
    return text.splitlines()[0] if text else ""


def _read_text(path: str) -> str:
    """Texto completo del archivo: UNA sola descompresión y decodificación."""
    try:
        with compress.open_binary(path) as fh:
            data = fh.read()
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise CalibrationError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise CalibrationError(f"No se pudo leer {path}: {exc}") from exc
    try:
        return decode_text(data, path)
    except CountsError as exc:
        raise _as_calibration_error(exc) from exc


def _iter_rows(text: str, delimiter: str):
    """Genera las filas de un CSV/TSV ya leído, sin volver a tocar el archivo."""
    yield from csv.reader(io.StringIO(text), delimiter=delimiter)


def find_mode_columns(headers: list[str]) -> list[tuple[int, str]]:
    """Columnas ``vol_<modo>`` de ``output_links.csv``: ``(índice, modo)``.

    En el encabezado real (``link,from_node,…,modes,vol_<modo>…,<atributos>``)
    solo se consideran las columnas ``vol_`` CONTIGUAS tras ``modes``: un
    atributo del link llamado ``vol_x`` viaja después y no es un modo.
    """
    normalized = [_normalize_header(header) for header in headers]
    columns: list[tuple[int, str]] = []
    if "modes" in normalized and "fromnode" in normalized:
        for index in range(normalized.index("modes") + 1, len(headers)):
            name = (headers[index] or "").strip()
            if not name.lower().startswith("vol_"):
                break
            mode = name[4:].strip()
            if mode:
                columns.append((index, mode))
        return columns
    for index, header in enumerate(headers):
        name = (header or "").strip()
        if not name.lower().startswith("vol_"):
            continue
        mode = name[4:].strip()
        if mode:
            columns.append((index, mode))
    return columns


def read_link_volumes(path: str, mode: str | None = None) -> LinkVolumes:
    """Lee volúmenes simulados detectando el formato por nombre y contenido.

    Formatos soportados: ``output_links.csv`` (diario por modo),
    ``linkstats.txt`` (horario) y eventos XML (streaming). Para CSV/TSV hay
    UNA descompresión completa (el texto se retiene) más un peek acotado de la
    primera línea; los eventos no se materializan.
    """
    path = str(path)
    if not os.path.isfile(path):
        raise CalibrationError(f"No existe el archivo de volúmenes: {path}")
    base = os.path.basename(compress.strip_ext(path)).lower()
    if base.endswith(".xml") and "events" in base:
        return volumes_from_events(path)

    first = _peek_first_line(path)
    if not first.strip():
        raise CalibrationError(f"{path}: el archivo está vacío")
    if first.lstrip().startswith("<"):
        # Un XML renombrado (p. ej. sim.xml.gz) se trata por contenido: si no
        # es de eventos, `volumes_from_events` da el error concreto.
        return volumes_from_events(path)
    if _looks_like_linkstats(first):
        return _read_linkstats(_read_text(path), path)
    return _read_csv_volumes(_read_text(path), path, mode)


def _looks_like_linkstats(first_line: str) -> bool:
    """``LINK<TAB>ORIG_ID<TAB>…<TAB>HRS0-1avg`` es el TSV de CalcLinkStats."""
    if "\t" not in first_line:
        return False
    cells = [cell.strip().upper() for cell in first_line.split("\t")]
    return cells[0] == "LINK" and any(cell.startswith("HRS0-1") for cell in cells)


def _read_csv_volumes(text: str, path: str, mode: str | None) -> LinkVolumes:
    """CSV de volúmenes: ``output_links.csv`` o un CSV genérico link+volume."""
    first_line = text.splitlines()[0] if text else ""
    delimiter = detect_delimiter(first_line)
    rows = _iter_rows(text, delimiter)
    try:
        header = next(rows)
    except StopIteration as exc:
        raise CalibrationError(f"{path}: el archivo está vacío") from exc
    normalized = [_normalize_header(cell) for cell in header]
    is_output_links = "fromnode" in normalized and "modes" in normalized
    link_index = next(
        (normalized.index(name) for name in
         ("linkid", "link", "idlink", "edgeid", "id") if name in normalized),
        None,
    )
    if link_index is None:
        raise CalibrationError(
            f"{path}: no encuentro la columna del link en el encabezado "
            f"{header!r} (se espera 'link' o 'link_id'; detección por nombre "
            "y encabezado, no por extensión)")

    mode_columns = find_mode_columns(header)
    if mode_columns:
        volume_index, chosen_mode = _choose_mode_column(mode_columns, mode, path)
        hourly_index = None
        fmt = "output_links"
    elif is_output_links:
        raise CalibrationError(
            f"{path}: el encabezado es de MATSim (from_node/modes) pero no hay "
            "columnas vol_<modo>: MATSim no registró volúmenes por modo; "
            "revisa linkStats.writeLinkStatsInterval y que los modos tengan "
            "tráfico")
    else:
        volume_index = next(
            (normalized.index(name) for name in
             ("volume", "volumen", "vol", "volumeobserved", "volumenobservado",
              "observado", "observed", "count") if name in normalized),
            None,
        )
        if volume_index is None:
            raise CalibrationError(
                f"{path}: no encuentro una columna de volumen en el encabezado "
                f"{header!r} (se espera 'vol_<modo>' o 'volume')")
        hourly_index = next(
            (normalized.index(name) for name in ("hora", "hour")
             if name in normalized), None)
        chosen_mode = (mode or "").strip()
        fmt = "csv_hourly" if hourly_index is not None else "csv"

    daily: dict[str, float] = {}
    hourly: dict[str, dict[int, float]] = {}
    for line, row in enumerate(rows, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        link_id = row[link_index].strip() if link_index < len(row) else ""
        if not link_id:
            raise CalibrationError(f"{path}: línea {line} sin id de link")
        what = f"{path}: línea {line} ({link_id!r})"
        raw_volume = row[volume_index] if volume_index < len(row) else None
        try:
            reject_thousands(raw_volume, delimiter, what)
        except CountsError as exc:
            raise _as_calibration_error(exc) from exc
        value = _volume_float(raw_volume, what)
        if hourly_index is not None:
            raw_hour = (row[hourly_index].strip()
                        if hourly_index < len(row) else "")
            if not raw_hour:
                raise CalibrationError(
                    f"{path}: línea {line}: falta la hora de {link_id!r}")
            try:
                hour = int(raw_hour)
            except ValueError as exc:
                raise CalibrationError(
                    f"{path}: línea {line}: hora inválida {raw_hour!r}") from exc
            if hour < 0 or hour > 24:
                raise CalibrationError(
                    f"{path}: línea {line}: la hora debe estar entre 0 y 24 "
                    f"(recibido {hour}); 1..24 es el estándar de MATSim y "
                    "0..23 son etiquetas de inicio de hora")
            bucket = hourly.setdefault(link_id, {})
            if hour in bucket:
                raise CalibrationError(
                    f"{path}: el link {link_id!r} está repetido en la hora "
                    f"{hour} (línea {line})")
            bucket[hour] = value
            daily[link_id] = daily.get(link_id, 0.0) + value
            continue
        if link_id in daily:
            raise CalibrationError(
                f"{path}: el link {link_id!r} aparece más de una vez "
                f"(línea {line})")
        daily[link_id] = value

    for link_id, hours in hourly.items():
        try:
            hourly[link_id] = normalize_hour_labels(
                hours, f"{path}: link {link_id!r}")
        except CountsError as exc:
            raise _as_calibration_error(exc) from exc

    if not daily:
        raise CalibrationError(f"{path}: no hay filas de volumen")
    return LinkVolumes(daily=daily, hourly=hourly, mode=chosen_mode,
                       source=path, fmt=fmt)


def _choose_mode_column(columns, mode, path: str) -> tuple[int, str]:
    """Elige ``vol_<modo>``: el pedido, ``vol_car`` o el primero ordenado."""
    available = {name: index for index, name in columns}
    wanted = (mode or "").strip().lower()
    if wanted:
        for name, index in available.items():
            if name.lower() == wanted:
                return index, name
        raise CalibrationError(
            f"{path}: no existe la columna vol_{mode}; disponibles: "
            f"{', '.join(sorted(available))}")
    for name in sorted(available):
        if name.lower() == DEFAULT_MODE:
            return available[name], name
    first = sorted(available)[0]
    return available[first], first


def _read_linkstats(text: str, path: str) -> LinkVolumes:
    """TSV de ``CalcLinkStats``: ``HRS<h>-<h+1>avg`` por hora (1..24)."""
    rows = _iter_rows(text, "\t")
    try:
        header = [cell.strip() for cell in next(rows)]
    except StopIteration as exc:
        raise CalibrationError(f"{path}: el archivo está vacío") from exc
    link_index = 0  # CalcLinkStats escribe LINK en la primera columna
    hour_columns: dict[int, int] = {}
    for index, cell in enumerate(header):
        if not cell.lower().endswith("avg"):
            continue
        match = _LINKSTATS_HOUR.match(cell[:-3].strip())
        if not match:
            continue
        start, end = int(match.group(1)), int(match.group(2))
        if end != start + 1:
            continue  # HRS0-24avg es el total diario, no una hora
        hour = start + 1
        if 1 <= hour <= 24:
            hour_columns[hour] = index
    if not hour_columns:
        raise CalibrationError(
            f"{path}: no encuentro columnas HRS<h>-<h+1>avg en el encabezado")

    daily: dict[str, float] = {}
    hourly: dict[str, dict[int, float]] = {}
    for line, row in enumerate(rows, start=2):
        if not row or all(not cell.strip() for cell in row):
            continue
        link_id = row[link_index].strip() if link_index < len(row) else ""
        if not link_id:
            raise CalibrationError(f"{path}: línea {line} sin id de link")
        if link_id in daily:
            raise CalibrationError(
                f"{path}: el link {link_id!r} aparece más de una vez "
                f"(línea {line})")
        bucket: dict[int, float] = {}
        for hour, index in sorted(hour_columns.items()):
            cell = row[index] if index < len(row) else None
            try:
                reject_thousands(cell, "\t",
                                 f"{path}: línea {line} ({link_id!r}, hora {hour})")
            except CountsError as exc:
                raise _as_calibration_error(exc) from exc
            bucket[hour] = _volume_float(
                cell, f"{path}: línea {line} ({link_id!r}, hora {hour})")
        hourly[link_id] = bucket
        daily[link_id] = sum(bucket.values())

    if not daily:
        raise CalibrationError(f"{path}: no hay filas de volumen")
    return LinkVolumes(daily=daily, hourly=hourly, mode="", source=path,
                       fmt="linkstats")


def _local_name(tag: str) -> str:
    """Nombre sin namespace de una etiqueta ElementTree."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def volumes_from_events(path: str) -> LinkVolumes:
    """Cuenta EVENTOS ``left link`` de ``output_events.xml(.gz/.bz2/.zst)``.

    Reproduce ``VolumesAnalyzer.handleEvent(LinkLeaveEvent)``: **un incremento
    por evento**, sin deduplicar por vehículo (dos pasos del mismo vehículo en
    la misma hora son dos). ``vehicle enters traffic`` NO se cuenta: ese
    handler solo guarda el modo del vehículo. No se usa el atributo
    ``vehicle`` (un evento sin él sigue contando).

    El tiempo debe ser no negativo (error). Los tiempos ``> 24*3600-1`` caen
    en la hora 25 (bin de overflow), igual que el índice 24 del array de 25
    bins de `VolumesAnalyzer`; el diario los incluye.

    Streaming real: `io.TextIOWrapper` sobre `compress.open_binary` (también
    ``.zst``), limpiando el árbol evento a evento.
    """
    path = str(path)
    if not os.path.isfile(path):
        raise CalibrationError(f"No existe el archivo de eventos: {path}")

    hourly: dict[str, dict[int, float]] = {}
    try:
        with compress.open_binary(path) as binary:
            with io.TextIOWrapper(binary, encoding="utf-8") as stream:
                context = ET.iterparse(stream, events=("start", "end"))
                try:
                    _, root = next(context)
                except StopIteration as exc:
                    raise CalibrationError(
                        f"{path}: el XML de eventos está vacío") from exc
                for kind, elem in context:
                    if kind != "end":
                        continue
                    if _local_name(elem.tag) != "event":
                        continue
                    attributes = elem.attrib
                    event_type = (attributes.get("type") or "").strip().lower()
                    if event_type in VOLUME_EVENT_TYPES:
                        link_id = (attributes.get("link") or "").strip()
                        if not link_id:
                            raise CalibrationError(
                                f"{path}: evento 'left link' sin atributo link")
                        try:
                            time = float(attributes.get("time", ""))
                        except ValueError as exc:
                            raise CalibrationError(
                                f"{path}: evento sin time válido "
                                f"({attributes!r})") from exc
                        if time < 0:
                            raise CalibrationError(
                                f"{path}: evento con tiempo negativo ({time})")
                        hour = (OVERFLOW_HOUR if time > LAST_DAY_SECOND
                                else int(time // SECONDS_PER_HOUR) + 1)
                        bucket = hourly.setdefault(link_id, {})
                        bucket[hour] = bucket.get(hour, 0.0) + 1.0
                    elem.clear()
                    root.clear()
    except compress.CompressUnavailable:
        raise
    except ET.ParseError as exc:
        raise CalibrationError(f"{path}: XML de eventos inválido: {exc}") from exc
    except EOFError as exc:
        raise CalibrationError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise CalibrationError(f"No se pudo leer {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise CalibrationError(
            f"{path}: no se pudo decodificar como UTF-8: {exc}") from exc

    if not hourly:
        raise CalibrationError(
            f"{path}: no hay eventos 'left link' (ni el archivo es "
            "output_events.xml; la detección es por nombre y contenido)")
    daily = {link_id: sum(bucket.values()) for link_id, bucket in hourly.items()}
    return LinkVolumes(daily=daily, hourly=hourly, mode="", source=path,
                       fmt="events")


# ------------------------------------------------------------- comparación


@dataclass(frozen=True)
class CalibrationResult:
    """Comparación de un link: observado, modelado, GEH y cobertura.

    ``geh`` es el diario y vale ``None`` cuando no se puede comparar (link sin
    volumen simulado, conteo parcial contra fuente diaria o 0/0). ``hourly``
    guarda ``(hora, GEH)`` si ambas fuentes son horarias. ``coverage`` son las
    horas del día que cubre el conteo del link (24 = día completo o valor
    diario explícito).
    """

    link_id: str
    observed: float
    modelled: float | None
    geh: float | None
    hourly: tuple[tuple[int, float], ...] = ()
    coverage: int = 24
    #: Modo de la estación de conteo (``""`` en CSV/counts_v1).
    mode: str = ""
    #: Motivo por el que la estación queda SIN GEH por su modo (vacío si se
    #: comparó o quedó fuera por otra razón conocida, como cobertura parcial).
    mode_note: str = ""

    @property
    def matched(self) -> bool:
        """True si el link tiene GEH diario."""
        return self.geh is not None

    @property
    def is_partial(self) -> bool:
        """True si el conteo del link no cubre las 24 h."""
        return self.coverage < 24

    @property
    def max_hourly_geh(self) -> float | None:
        """Peor GEH horario, o ``None`` si no hay desglose."""
        if not self.hourly:
            return None
        return max(value for _hour, value in self.hourly)

    @property
    def geh_class(self) -> str:
        """``ok`` / ``revisar`` / ``malo`` / ``sin_dato``."""
        return geh_class(self.geh)


def _coverage_error(partial: dict[str, dict[int, float]]) -> CalibrationError:
    """Error accionable de conteo parcial sin fuente horaria."""
    first_key, hours = next(iter(partial.items()))
    first_link = first_key[0] if isinstance(first_key, tuple) else first_key
    extra = len(partial) - 1
    suffix = f" y {extra} link(s) más" if extra else ""
    return CalibrationError(
        f"El conteo cubre {len(hours)} de 24 h (link {first_link!r}{suffix}) y "
        "el volumen simulado es diario: usa linkstats.txt (volumen horario) o "
        "completa el conteo a 24 h.")


def canonical_link_id(value) -> str:
    """Id de link canónico: sin espacios y sin decimales falsos.

    QGIS guarda ids enteros en campos double (``1.0``) y los CSV pueden traer
    ``1.0``: ambos deben casar con ``"1"``. Un número no entero se reescribe
    igual a ambos lados (``1.10`` → ``1.1``); un id no numérico se devuelve
    tal cual, solo sin espacios (``" link-1 "`` → ``"link-1"``). Los enteros
    largos se convierten con ``int(text)`` para no perder dígitos al pasar por
    ``float``.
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


def _scale_factor(value) -> float:
    """Factor de escala del simulado: float finito y > 0, o `CalibrationError`."""
    try:
        factor = _number(value, "factor de escala del simulado")
    except ValueError as exc:
        raise CalibrationError(
            f"{exc}; el volumen simulado se multiplica por este factor antes "
            "del GEH (usa 1.0 para no escalar).") from exc
    if factor <= 0:
        raise CalibrationError(
            f"El factor de escala del simulado debe ser > 0 (recibido "
            f"{value!r}): multiplica el volumen simulado antes del GEH; usa "
            "1.0 para no escalar (p. ej. 100 si la corrida es un 1 % de la "
            "demanda real).")
    return factor


def _mode_compatible(count_mode: str, volume_mode: str) -> bool:
    """True si el volumen simulado es DEL MODO de la estación de conteo.

    - estación sin modo (CSV, counts_v1): comparable con cualquier fuente
      (comportamiento heredado);
    - ``car`` y ``any_vehicle`` cuentan como el mismo modo de red;
    - una fuente que mezcla modos (``linkstats``/eventos, ``volume_mode``
      vacío) no tiene volúmenes DE NINGÚN modo concreto: solo la estación sin
      modo se compara (comportamiento heredado), las demás se excluyen.
    """
    if not count_mode:
        return True
    if not volume_mode:
        return False
    if count_mode in CAR_MODES and volume_mode in CAR_MODES:
        return True
    return count_mode == volume_mode


def _mode_note(count_mode: str, volume_mode: str) -> str:
    """Motivo accionable por el que el modo queda fuera del GEH.

    El nombre del modo se escribe siempre en minúsculas (misma convención que
    ``vol_<modo>``), sea cual sea su caso en la fuente.
    """
    count_mode = (count_mode or "").strip().lower()
    volume_mode = (volume_mode or "").strip().lower()
    if not volume_mode:
        return (f"la fuente de volúmenes mezcla modos (linkstats/eventos) y "
                f"no trae volúmenes del modo {count_mode!r}: el GEH del modo "
                f"{count_mode!r} se omite en vez de comparar contra el total "
                "de todos los modos")
    return (f"la fuente trae vol_{volume_mode} y no vol_{count_mode}: el GEH "
            f"del modo {count_mode!r} se omite en vez de comparar contra "
            f"vol_{volume_mode}")


def calibrate(counts: CountsData, volumes: LinkVolumes,
              scale: float = 1.0) -> list[CalibrationResult]:
    """Compara cada link con conteo contra su volumen simulado.

    Los ids se comparan canónicamente (`canonical_link_id`): un conteo con
    ``"1.0"`` casa con el link ``"1"`` del volumen (y al revés) tanto en el
    total diario como en el desglose horario. El ``link_id`` del resultado
    conserva el valor original del conteo.

    ``scale`` multiplica el volumen simulado (diario y horario) ANTES del GEH:
    una corrida de muestra (p. ej. el 1 % de Hannover) se compara con los
    conteos reales usando ``scale=100``. ``1.0`` (default) no altera nada;
    ``scale <= 0`` o no numérico lanza `CalibrationError`. El ``modelled`` del
    resultado es el volumen YA escalado, que es el que se usa en la tabla.

    La cobertura es POR LINK: el GEH diario se calcula para cada link cuyo
    conteo cubre las 24 h (o es un valor diario explícito), aunque otro link
    sea parcial. Para un link parcial:

    - con fuente horaria se calcula SOLO el GEH por hora de las horas
      presentes (``geh`` queda ``None``, ``hourly``/``coverage`` informan);
    - con fuente diaria no se compara (nunca se suma un día parcial contra un
      total diario). Si NINGÚN link comparable puede evaluarse, se lanza
      `CalibrationError` con la cobertura y la alternativa.

    Los links del conteo ausentes en ``volumes`` se conservan con
    ``modelled=None`` y ``geh=None``: nunca se descartan en silencio.

    La comparación es POR MODO: cada estación de conteo (counts_v2 trae una
    por ``networkMode``) solo se compara contra volúmenes simulados DE SU
    modo (``vol_car`` contra car/any_vehicle, ``vol_bus`` contra bus...). El
    modo vacío (CSV, counts_v1) mantiene el comportamiento heredado. Una
    estación de un modo sin volúmenes propios en la fuente (típico: solo
    ``vol_car``) SE CONSERVA con ``geh=None`` y ``mode_note`` que dice qué
    falta, en vez de comparar en silencio contra el volumen de otro modo
    (``summary`` los cuenta en ``mode_excluded``).
    """
    factor = _scale_factor(scale)
    observed = counts.observed_by_mode()
    observed_hourly = counts.hourly_by_mode()
    hourly_source = bool(volumes.hourly)
    # Un solo índice canónico de los volúmenes: "1.0" (conteo/CSV/QGIS double)
    # casa con "1" (red) y viceversa, también en las claves del desglose
    # horario. El resultado conserva el link_id original del conteo.
    daily_keys = {canonical_link_id(key): key for key in volumes.daily}
    hourly_keys = {canonical_link_id(key): key for key in volumes.hourly}
    volume_mode = (volumes.mode or "").strip().lower()

    results: list[CalibrationResult] = []
    partial_comparable: dict[str, dict[int, float]] = {}
    for (link_id, mode), total in observed.items():
        canonical = canonical_link_id(link_id)
        hours = observed_hourly.get((link_id, mode))
        coverage = len(hours) if hours else 24
        complete = hours is None or coverage == 24
        mode_key = (mode or "").strip().lower()
        note = ("" if _mode_compatible(mode_key, volume_mode)
                else _mode_note(mode_key, volume_mode))
        daily_key = daily_keys.get(canonical)
        modelled = (None if (daily_key is None or note)
                    else volumes.daily[daily_key] * factor)
        daily = None
        if modelled is not None and complete:
            # 0/0 no es una calibración: se deja como «sin dato», no verde.
            if modelled + total > 0:
                daily = geh(modelled, total)
        hourly: list[tuple[int, float]] = []
        hourly_key = hourly_keys.get(canonical)
        simulated_hours = ({} if hourly_key is None or note
                           else volumes.hourly[hourly_key])
        if hours and simulated_hours:
            for hour in sorted(hours):
                if hour not in simulated_hours:
                    continue
                simulated = simulated_hours[hour] * factor
                counted = hours[hour]
                if simulated + counted == 0:
                    continue
                hourly.append((hour, geh(simulated, counted)))
        if modelled is not None and not complete:
            partial_comparable[(link_id, mode)] = hours
        results.append(CalibrationResult(
            link_id=link_id,
            observed=total,
            modelled=modelled,
            geh=daily,
            hourly=tuple(hourly),
            coverage=coverage,
            mode=mode,
            mode_note=note,
        ))

    if partial_comparable and not hourly_source:
        evaluated = [item for item in results if item.geh is not None]
        if not evaluated:
            raise _coverage_error(partial_comparable)
    return results


def summary(results: list[CalibrationResult], scale: float = 1.0) -> dict:
    """Resumen agregado de la calibración (para la barra de mensajes/tests).

    ``scale`` es el factor aplicado al simulado en `calibrate`; se devuelve en
    ``scale_factor`` para que el mensaje lo declare (``scale`` sigue siendo la
    etiqueta diario/horario/sin_dato).

    ``matched`` cuenta links CON volumen simulado (``modelled is not None``);
    ``unmatched`` es lo contrario salvo los excluidos por modo, que ya están
    en ``mode_excluded`` y no se repiten. ``evaluated`` son los que tienen GEH diario
    y es el denominador de ``pct_ok``/media/clases. ``partial`` cuenta links
    comparables con cobertura < 24 h. Así los avisos «sin volumen» solo
    aparecen cuando de verdad falta el modelado (no en el flujo horario).
    """
    factor = _scale_factor(scale)
    with_volume = [item for item in results if item.modelled is not None]
    # Los excluidos por modo (``mode_note``) tienen ``modelled=None`` pero ya
    # se cuentan en ``mode_excluded``: no repetirlos en ``unmatched``.
    unmatched = [item for item in results
                 if item.modelled is None and not item.mode_note]
    evaluated = [item for item in with_volume if item.geh is not None]
    hourly_links = [item for item in results if item.hourly]
    partial = [item for item in with_volume if item.coverage < 24]
    mode_excluded = [item for item in results if item.mode_note]
    classes = {"ok": 0, "revisar": 0, "malo": 0}
    for item in evaluated:
        classes[item.geh_class] += 1
    values = [item.geh for item in evaluated]
    mean = sum(values) / len(values) if values else None
    worst = max(evaluated, key=lambda item: item.geh, default=None)
    maximum_hourly = max(
        (item.max_hourly_geh for item in hourly_links
         if item.max_hourly_geh is not None), default=None)
    if evaluated:
        label = "diario"
    elif hourly_links:
        label = "horario"
    else:
        label = "sin_dato"
    return {
        "links": len(results),
        "matched": len(with_volume),
        "unmatched": len(unmatched),
        "evaluated": len(evaluated),
        "partial": len(partial),
        "mode_excluded": len(mode_excluded),
        "ok": classes["ok"],
        "revisar": classes["revisar"],
        "malo": classes["malo"],
        "pct_ok": (100.0 * classes["ok"] / len(evaluated)) if evaluated else 0.0,
        "mean_geh": mean,
        "max_geh": max(values) if values else None,
        "worst_link": worst.link_id if worst is not None else "",
        "hourly_links": len(hourly_links),
        "max_hourly_geh": maximum_hourly,
        "scale": label,
        "scale_factor": factor,
        "coverage": min(
            (item.coverage for item in with_volume),
            default=min((item.coverage for item in results), default=24),
        ),
    }
