"""Conteos de tráfico observados: ``counts.xml`` de MATSim (v1/v2) y CSV.

Formatos verificados contra matsim-libs master (2026.0):

- **counts_v1** (``matsim/src/main/resources/dtd/counts_v1.xsd`` +
  ``org/matsim/counts/CountsReaderMatsimV1.java``)::

      <counts name=".." desc=".." year="2026">
        <count loc_id="l1" cs_id="c1" x=".." y="..">
          <volume h="1" val="100"/>
        </count>
      </counts>

  ``h`` es la hora del día (estándar de MATSim 1..24; también se aceptan
  etiquetas 0..23 de inicio de hora, ver `normalize_hour_labels`) y
  ``x``/``y`` son opcionales.

- **counts_v2** (``counts_v2.xsd`` + ``CountsReaderMatsimV2.java``)::

      <counts name=".." description=".." year="2026">
        <location refId="l1" id="c1" name=".." x=".." y="..">
          <measurements type="volumes" networkMode="car" interval="3600">
            <value t="0" val="100"/>
          </measurements>
        </location>
      </counts>

  ``refId`` es el id del link (``Id`` del objeto medido), ``type`` vale
  ``volumes`` (``Measurable.VOLUMES``) o ``velocities``/``passengers``,
  ``interval`` está en SEGUNDOS (3600 horario, 86400 diario; ``Measurable``) y
  ``t`` es el segundo del bin: se detectan dos convenciones por archivo. Con
  algún ``t=0`` el dialecto es de INICIO (``t=0`` abre la hora 1 y
  ``t=82800`` la 24; ``Measurable.setAtHour(hour)`` multiplica la hora
  0-based por 3600 — igual que la lectura de MATSim). Si ningún bin abre en
  ``t=0``, las etiquetas son de FIN de intervalo (pipelines tipo BASt:
  ``t=3600`` es la hora 1, 00:00–01:00, y ``t=86400`` la 24); se retrocede un
  intervalo antes de agrupar, lo que da el perfil horario completo y sin
  desplazar. ``x``/``y`` son opcionales.

- **CSV del plugin**: encabezado con ``link_id`` y ``volumen_observado``
  (variantes razonables, delimitador coma/punto y coma/tab detectado). Una
  columna opcional ``hora`` permite filas horarias: el estándar de MATSim es
  1..24 y también se aceptan etiquetas 0..23 de inicio de hora (ver
  `normalize_hour_labels`).

Los conteos se indexan por ``(link, modo)`` igual que las estaciones de
counts_v2 (cada ``networkMode`` es una estación propia): un par
link/modo repetido es un error accionable, nunca se suma en silencio;
varios modos del mismo link son legales.

Compresión: ``compress.open_binary`` (.gz/.bz2 y .zst con ``zstandard``).
"""

from __future__ import annotations

import codecs
import csv
import io
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date

from . import compress
from .io import xmlmini

__all__ = [
    "CountsError",
    "CountStation",
    "CountsData",
    "read_counts",
    "read_counts_xml",
    "read_counts_csv",
    "write_counts_xml",
    "normalize_hour_labels",
    "detect_delimiter",
    "decode_text",
    "reject_thousands",
]

#: Segundos por hora; ``interval`` de un conteo horario en counts_v2.
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400

#: Tipos de ``<measurements>`` que representan volumen (``Measurable.VOLUMES``).
VOLUME_TYPES = ("volumes", "volume")

#: Modos que cuentan como coche al casar estación contra volúmenes simulados.
CAR_MODES = frozenset(("car", "any_vehicle"))

#: Prioridad de encabezados CSV para el id del link. El orden importa: "id"
#: solo se usa si no hay un nombre más específico.
LINK_ALIASES = ("linkid", "link", "idlink", "edgeid", "edge", "arco", "tramo", "id")

#: Prioridad de encabezados CSV para el volumen observado.
VOLUME_ALIASES = (
    "volumenobservado", "volumen", "volume", "vol", "observado", "observed",
    "conteo", "count", "valor", "val", "aadt", "imd",
)

#: Prioridad de encabezados CSV para la hora del día (1..24 o 0..23 de inicio
#: de hora; ver `normalize_hour_labels`).
HOUR_ALIASES = ("hora", "hour")

#: Delimitadores candidatos, en orden de desempate (la coma gana empates).
DELIMITERS = (",", ";", "\t", "|")

#: Patrones de separador de miles. Se RECHAZAN (no se convierten): un
#: `1.234` con delimitador `;` es 1234 en formato europeo o 1,234 en inglés, y
#: adivinar produce errores de 1000x silenciosos.
THOUSANDS_DOT = re.compile(r"^\d{1,3}(?:\.\d{3})+$")
THOUSANDS_COMMA = re.compile(r"^\d{1,3}(?:,\d{3})+$")


class CountsError(ValueError):
    """Archivo de conteos ilegible o inconsistente (mensaje accionable)."""


@dataclass(frozen=True)
class CountStation:
    """Una estación de conteo.

    ``volumes`` guarda los valores por hora del día (1..24) cuando la fuente
    los trae; ``total`` es el volumen observado del registro (suma de las horas
    o el valor diario) y ``hour`` solo se rellena en CSV con columna ``hora``.
    ``x``/``y`` son las coordenadas de la estación si el archivo las declara
    (solo counts_v2); la capa de QGIS usa el punto medio del link.
    """

    link_id: str
    total: float
    volumes: dict[int, float] = field(default_factory=dict)
    hour: int | None = None
    station_id: str = ""
    mode: str = ""
    interval_s: int = SECONDS_PER_HOUR
    x: float | None = None
    y: float | None = None

    @property
    def is_hourly(self) -> bool:
        """True si la fuente declara valores por hora del día."""
        return bool(self.volumes)

    def volume_at(self, hour: int) -> float | None:
        """Volumen de una hora (1..24) o ``None`` si no está declarado."""
        return self.volumes.get(hour)


@dataclass(frozen=True)
class CountsData:
    """Conteos de un archivo, en orden de aparición."""

    stations: tuple[CountStation, ...] = ()
    source: str = ""
    fmt: str = ""  # "counts_v1" | "counts_v2" | "csv"
    name: str = ""
    year: int | None = None
    #: Estaciones omitidas y otros avisos de lectura (la carga no falla por
    #: ellos, pero el plugin los muestra).
    warnings: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.stations)

    def __iter__(self):
        return iter(self.stations)

    def stations_by_link(self) -> dict[str, tuple[CountStation, ...]]:
        """Estaciones agrupadas por link (varias solo en CSV horario)."""
        grouped: dict[str, list[CountStation]] = {}
        for station in self.stations:
            grouped.setdefault(station.link_id, []).append(station)
        return {link: tuple(items) for link, items in grouped.items()}

    def observed_by_link(self) -> dict[str, float]:
        """Volumen observado total por link (suma de sus estaciones)."""
        totals: dict[str, float] = {}
        for station in self.stations:
            totals[station.link_id] = totals.get(station.link_id, 0.0) + station.total
        return totals

    def hourly_by_link(self) -> dict[str, dict[int, float]]:
        """Volúmenes por hora y link; vacío si la fuente no es horaria.

        Suma TODAS las estaciones del link, sea cual sea su modo: es la vista
        heredada de una fuente de un solo modo. Para comparar por modo usa
        `hourly_by_mode`.
        """
        hourly: dict[str, dict[int, float]] = {}
        for station in self.stations:
            if not station.volumes:
                continue
            bucket = hourly.setdefault(station.link_id, {})
            for hour, value in station.volumes.items():
                bucket[hour] = bucket.get(hour, 0.0) + value
        return hourly

    def observed_by_mode(self) -> dict[tuple[str, str], float]:
        """Volumen observado por ``(link_id, modo)`` (suma de sus estaciones).

        El modo vacío (CSV, counts_v1) agrupa igual que antes; una fuente
        counts_v2 multimodo mantiene ``car`` y ``bus`` como entradas separadas
        para que el GEH compare cada una contra su propio volumen simulado.
        """
        totals: dict[tuple[str, str], float] = {}
        for station in self.stations:
            key = (station.link_id, (station.mode or "").strip().lower())
            totals[key] = totals.get(key, 0.0) + station.total
        return totals

    def hourly_by_mode(self) -> dict[tuple[str, str], dict[int, float]]:
        """Volúmenes por hora, link y modo; vacío si la fuente no es horaria."""
        hourly: dict[tuple[str, str], dict[int, float]] = {}
        for station in self.stations:
            if not station.volumes:
                continue
            bucket = hourly.setdefault(
                (station.link_id, (station.mode or "").strip().lower()), {})
            for hour, value in station.volumes.items():
                bucket[hour] = bucket.get(hour, 0.0) + value
        return hourly


# ------------------------------------------------------------------ lectura


def normalize_hour_labels(hours: dict[int, float], what: str = "conteo"
                          ) -> dict[int, float]:
    """Etiquetas de hora 0..23 (inicio de hora) → 1..24; 1..24 pasa igual.

    El estándar de MATSim etiqueta las horas 1..24 (la hora ``h`` cubre
    ``[h-1, h)``: la hora 1 es 00:00–01:00 y la 24, 23:00–24:00). Muchas
    herramientas exportan 0..23, donde la hora ``h`` cubre ``[h, h+1)`` y la
    hora 0 también es 00:00–01:00. La hora 0 delata ese formato: si aparece,
    TODAS las horas del link/estación se desplazan +1 (0→1 … 23→24) para que
    cada volumen quede en su hora MATSim; sin hora 0, las etiquetas son 1..24
    y no cambian. Un día completo son 24 valores únicos en cualquiera de los
    dos formatos.

    ``what`` aporta el contexto al error: mezclar una etiqueta 24 con 0..23
    en el mismo link/estación desborda el día (24+1 = 25).
    """
    if 0 not in hours:
        return hours
    normalized: dict[int, float] = {}
    for hour, value in hours.items():
        if hour + 1 > 24:
            raise CountsError(
                f"{what}: la hora {hour} no cabe en el día con etiquetas "
                "0..23 (la hora 24 ya es el final del día); usa un único "
                "formato de horas por link/estación")
        normalized[hour + 1] = value
    return normalized


def read_counts(path: str) -> CountsData:
    """Lee un archivo de conteos y decide el formato por extensión/contenido.

    Extensión (sin el sufijo de compresión) ``.xml`` → XML; ``.csv``/``.txt``/
    ``.tsv`` → CSV. Sin extensión reconocible se mira el primer byte: ``<`` es
    XML y cualquier otra cosa CSV. Lanza `CountsError` con el motivo concreto.
    """
    path = str(path)
    if not os.path.isfile(path):
        raise CountsError(f"No existe el archivo de conteos: {path}")
    base = compress.strip_ext(path).lower()
    if base.endswith(".xml"):
        return read_counts_xml(path)
    if base.endswith((".csv", ".txt", ".tsv")):
        return read_counts_csv(path)
    try:
        with compress.open_binary(path) as fh:
            head = fh.read(64)
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise CountsError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise CountsError(f"No se pudo leer el archivo de conteos {path}: {exc}") from exc
    if head.lstrip().startswith(b"<"):
        return read_counts_xml(path)
    return read_counts_csv(path)


def _float(value, what: str) -> float:
    """Convierte a float finito y no negativo; error con contexto."""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CountsError(f"{what}: valor numérico inválido {value!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise CountsError(f"{what}: valor no finito {value!r}")
    if number < 0:
        raise CountsError(f"{what}: el volumen no puede ser negativo ({value!r})")
    return number


def _coord(value, what: str):
    """Coordenada opcional: ``None`` si falta; float finito si está."""
    if value is None or str(value).strip() == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CountsError(f"{what}: coordenada inválida {value!r}") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise CountsError(f"{what}: coordenada no finita {value!r}")
    return number


def read_counts_xml(path: str) -> CountsData:
    """Lee ``counts.xml`` v1 o v2 (admite .gz/.bz2/.zst vía compress)."""
    try:
        tree = xmlmini.parse_file(str(path))
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise CountsError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except (xmlmini.ParseError, OSError) as exc:
        raise CountsError(f"No se pudo parsear {path}: {exc}") from exc
    root = tree.root_elem
    if root.tag != "counts":
        raise CountsError(
            f"{path}: la raíz es <{root.tag}>; se esperaba <counts>")
    counts_el = [c for c in root.find_all("count")]
    locations = [c for c in root.find_all("location")]
    if not counts_el and not locations:
        raise CountsError(
            f"{path}: no contiene <count> (v1) ni <location> (v2)")
    if counts_el and locations:
        raise CountsError(
            f"{path}: mezcla <count> de counts_v1 con <location> de counts_v2")

    name = (root.get("name") or "").strip()
    year = None
    raw_year = (root.get("year") or "").strip()
    if raw_year:
        try:
            year = int(raw_year)
        except ValueError as exc:
            raise CountsError(f"{path}: year inválido {raw_year!r}") from exc

    warnings: list[str] = []
    if counts_el:
        stations, warnings = _stations_v1(counts_el, path)
        fmt = "counts_v1"
    else:
        stations, warnings = _stations_v2(locations, path)
        fmt = "counts_v2"
    if not stations:
        raise CountsError(
            f"{path}: ninguna estación tiene volúmenes observados "
            "(<volume> en v1, <value> en v2)")
    _check_duplicate_links(stations, path)
    return CountsData(stations=tuple(stations), source=str(path), fmt=fmt,
                      name=name, year=year, warnings=tuple(warnings))


def _stations_v1(elements, path: str):
    """Estaciones v1 y avisos de las que se omiten por no tener ``<volume>``.

    Una estación sin volúmenes no tiene observación: compararla contra 0
    fabricaría un dato (MATSim solo compara horas con ``volume != null``).
    """
    stations: list[CountStation] = []
    warnings: list[str] = []
    for count in elements:
        link_id = (count.get("loc_id") or "").strip()
        if not link_id:
            raise CountsError(
                f"{path}: <count> sin loc_id (obligatorio en counts_v1)")
        volumes: dict[int, float] = {}
        for volume in count.find_all("volume"):
            what = f"{path}: volumen de {link_id!r}"
            raw_hour = (volume.get("h") or "").strip()
            try:
                hour = int(raw_hour)
            except ValueError as exc:
                raise CountsError(f"{what}: hora inválida {raw_hour!r}") from exc
            if hour < 0 or hour > 24:
                raise CountsError(
                    f"{what}: la hora debe estar entre 0 y 24 (recibido "
                    f"{hour}); el estándar de MATSim es 1..24 y 0..23 son "
                    "etiquetas de inicio de hora")
            if hour in volumes:
                raise CountsError(f"{what}: hora {hour} duplicada")
            volumes[hour] = _float(volume.get("val"), f"{what}: hora {hour}")
        if not volumes:
            warnings.append(
                f"{path}: estación {link_id!r} omitida: <count> sin <volume>")
            continue
        volumes = normalize_hour_labels(
            volumes, f"{path}: volúmenes de {link_id!r}")
        stations.append(CountStation(
            link_id=link_id,
            total=sum(volumes.values()),
            volumes=volumes,
            station_id=(count.get("cs_id") or "").strip(),
            interval_s=SECONDS_PER_HOUR,
            x=_coord(count.get("x"), f"{path}: x de {link_id!r}"),
            y=_coord(count.get("y"), f"{path}: y de {link_id!r}"),
        ))
    return stations, warnings


def _stations_v2(elements, path: str):
    """Estaciones v2 y avisos de las que se omiten por no tener volúmenes.

    UNA estación POR GRUPO ``<measurements type="volumes">``: cada
    ``networkMode`` (car, bus, bike, ...) produce su propia `CountStation`
    para que el GEH compare cada modo contra su volumen simulado. MATSim
    admite ``counts_v2`` con ``velocities``/``passengers``; una ``<location>``
    sin NINGÚN grupo de volúmenes se OMITE con aviso (antes abortaba el
    archivo entero), y un grupo de volúmenes sin ``<value>`` también se
    omite con aviso. Solo es error que no quede ninguna estación.
    """
    stations: list[CountStation] = []
    warnings: list[str] = []
    pairs: list[tuple] = []
    min_t: int | None = None
    for loc in elements:
        link_id = (loc.get("refId") or "").strip()
        if not link_id:
            raise CountsError(
                f"{path}: <location> sin refId (obligatorio en counts_v2)")
        groups = [
            measurement for measurement in loc.find_all("measurements")
            if ((measurement.get("type") or "").strip().lower()
                in VOLUME_TYPES)
        ]
        if not groups:
            warnings.append(
                f"{path}: estación {link_id!r} omitida: no tiene "
                '<measurements type="volumes">')
            continue
        for measurement in groups:
            pairs.append((measurement, loc, link_id))
            for value in measurement.find_all("value"):
                raw_t = (value.get("t") or "").strip()
                try:
                    t = int(raw_t)
                except ValueError:
                    continue
                min_t = t if min_t is None else min(min_t, t)
    # Convención de etiquetas del archivo: si ningún bin abre en t=0, las
    # etiquetas son de FIN de intervalo (pipelines tipo BASt: t=3600 es la
    # hora 1, 00:00–01:00; t=86400 la 24). Si algún t=0 existe, es el dialecto
    # de inicio (t=0 abre la hora 1; t=3600 la 2), igual que MATSim.
    end_labels = min_t is not None and min_t > 0
    for measurement, loc, link_id in pairs:
        station = _station_from_measurement(measurement, loc, path, link_id,
                                            end_labels=end_labels)
        if station is None:
            mode = (measurement.get("networkMode") or "").strip()
            suffix = f" (modo {mode!r})" if mode else ""
            warnings.append(
                f"{path}: estación {link_id!r}{suffix} omitida: "
                '<measurements type="volumes"> sin <value>')
            continue
        stations.append(station)
    if not stations:
        raise CountsError(
            f"{path}: ninguna estación de counts_v2 tiene "
            '<measurements type="volumes"> con <value>')
    return stations, warnings


def _station_from_measurement(measurement, loc, path: str,
                              link_id: str, end_labels: bool = False
                              ) -> CountStation | None:
    """Convierte ``<measurements>`` + ``<value t val>`` en estación.

    Devuelve ``None`` si el grupo no trae ningún ``<value>`` (no hay
    observación; no se fabrica un 0). El intervalo debe permitir la
    agregación usada: diario (``>= 86400``) o horario
    (``interval <= 3600`` y divisor de 3600, como
    ``Measurable.supportsHourlyAggregate``); otro valor es error.
    """
    mode = (measurement.get("networkMode") or "").strip()
    raw_interval = (measurement.get("interval") or "").strip()
    try:
        interval = int(raw_interval)
    except ValueError as exc:
        raise CountsError(
            f"{path}: intervalo inválido {raw_interval!r} en {link_id!r}") from exc
    if interval <= 0:
        raise CountsError(
            f"{path}: el intervalo debe ser positivo en {link_id!r} "
            f"(recibido {interval})")
    is_daily = interval >= SECONDS_PER_DAY
    if not is_daily and (interval > SECONDS_PER_HOUR
                         or SECONDS_PER_HOUR % interval != 0):
        raise CountsError(
            f"{path}: intervalo {interval} s en {link_id!r} no permite "
            "agregación horaria (MATSim supportsHourlyAggregate exige "
            "interval <= 3600 y divisor de 3600) ni es diario (>= 86400)")

    values = list(measurement.find_all("value"))
    if not values:
        return None
    volumes: dict[int, float] = {}
    daily: float | None = None
    for value in values:
        what = f"{path}: valor de {link_id!r}"
        raw_t = (value.get("t") or "").strip()
        try:
            start = int(raw_t)
        except ValueError as exc:
            raise CountsError(f"{what}: t inválido {raw_t!r}") from exc
        if start < 0:
            raise CountsError(f"{what}: t no puede ser negativo ({start})")
        if start % interval != 0:
            raise CountsError(
                f"{what}: t={start} no es múltiplo del intervalo {interval} s; "
                "MATSim rechaza ese valor con \"Time value doesn't match the "
                "interval!\"")
        number = _float(value.get("val"), f"{what}: t={start}")
        if is_daily:
            # Intervalo diario o mayor: valor sin desglose horario.
            daily = (daily or 0.0) + number
            continue
        if start > SECONDS_PER_DAY:
            raise CountsError(
                f"{what}: t={start} fuera del día (0..86400); counts.xml es "
                "horario y no pasa de 24 h")
        # Hora del día 1..24. Dialecto de inicio: t=0 abre la hora 1
        # (Measurable.setAtHour). Dialecto de fin: la etiqueta cierra el bin,
        # se retrocede un intervalo antes de agrupar (t=3600 → hora 1).
        if end_labels:
            start -= interval
            if start < 0:
                raise CountsError(
                    f"{what}: t={start + interval} precede al primer bin "
                    f"(intervalo {interval} s) con etiquetas de fin")
        hour = start // SECONDS_PER_HOUR + 1
        if hour > 24:
            raise CountsError(
                f"{what}: t={start + interval if end_labels else start} cae "
                "más allá de las 24 h; counts.xml no cubre el día siguiente")
        volumes[hour] = volumes.get(hour, 0.0) + number

    total = sum(volumes.values()) if volumes else (daily or 0.0)
    return CountStation(
        link_id=link_id,
        total=total,
        volumes=volumes,
        station_id=(loc.get("id") or "").strip(),
        mode=mode,
        interval_s=interval,
        x=_coord(loc.get("x"), f"{path}: x de {link_id!r}"),
        y=_coord(loc.get("y"), f"{path}: y de {link_id!r}"),
    )


def _check_duplicate_links(stations: list[CountStation], path: str) -> None:
    """Un par ``(link, modo)`` repetido es error; modos distintos son legales.

    counts_v2 multimodo pone ``car`` y ``bus`` sobre el mismo link como
    estaciones independientes: eso pasa. Dos estaciones del MISMO link y
    MISMO modo (``Counts`` de MATSim indexa por link) siguen siendo error.
    """
    seen: set[tuple[str, str]] = set()
    for station in stations:
        key = (station.link_id, (station.mode or "").strip().lower())
        if key in seen:
            mode = (station.mode or "").strip()
            raise CountsError(
                f"{path}: el par (link, modo) ({station.link_id!r}, "
                f"{mode!r}) aparece en más de una estación; MATSim indexa "
                "las estaciones por link y rechaza duplicados del mismo "
                "link en el mismo modo (varios MODOS del mismo link sí son "
                "legales)")
        seen.add(key)


# ------------------------------------------------------------------ escritura

#: Esquema de counts_v1 que declara la plantilla de MATSim.
COUNTS_V1_SCHEMA = "http://matsim.org/files/dtd/counts_v1.xsd"
COUNTS_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"


def _format_number(value: float) -> str:
    """Número XML: entero sin decimales; si no, el mínimo exacto necesario."""
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return format(number, ".15g")


def _checked_station(station: CountStation) -> CountStation:
    """Estación validada para counts.xml v1 (horas 1..24 y valores >= 0)."""
    link_id = str(station.link_id or "").strip()
    if not link_id:
        raise CountsError(
            "counts.xml necesita un loc_id por estación; hay una estación "
            "sin link_id")
    if not station.volumes:
        raise CountsError(
            f"counts.xml: la estación {link_id!r} no tiene volúmenes por hora")
    volumes: dict[int, float] = {}
    for raw_hour, value in station.volumes.items():
        try:
            number = float(raw_hour)
        except (TypeError, ValueError) as exc:
            raise CountsError(
                f"counts.xml: la estación {link_id!r} tiene una hora inválida "
                f"{raw_hour!r}") from exc
        if not number.is_integer():
            raise CountsError(
                f"counts.xml: la estación {link_id!r} tiene una hora no entera "
                f"{raw_hour!r}")
        hour = int(number)
        if hour < 1 or hour > 24:
            raise CountsError(
                f"counts.xml: la estación {link_id!r} tiene la hora {hour}; "
                "el estándar de MATSim es 1..24 (0..23 es una etiqueta de "
                "inicio de hora y debe normalizarse antes de escribir)")
        if hour in volumes:
            raise CountsError(
                f"counts.xml: la estación {link_id!r} repite la hora {hour}")
        volumes[hour] = _float(value, f"counts.xml: estación {link_id!r}, "
                                      f"hora {hour}")
    x = _coord(station.x, f"counts.xml: x de {link_id!r}")
    y = _coord(station.y, f"counts.xml: y de {link_id!r}")
    return CountStation(
        link_id=link_id,
        total=sum(volumes.values()),
        volumes=volumes,
        hour=station.hour,
        station_id=str(station.station_id or "").strip(),
        mode=station.mode,
        interval_s=station.interval_s,
        x=x,
        y=y,
    )


def _check_v1_multimode_links(stations: list[CountStation]) -> None:
    """counts_v1 no admite varios modos del mismo link (una sola estación).

    Fusionar los volúmenes de ``car`` y ``bus`` en un `<count>` cambiaría el
    dato (el lector no puede separarlos de nuevo), así que se rechaza con un
    mensaje accionable: escribe counts_v2 multimodo o parte los modos en
    archivos distintos.
    """
    modes_by_link: dict[str, set[str]] = {}
    for station in stations:
        modes_by_link.setdefault(station.link_id, set()).add(
            (station.mode or "").strip().lower())
    multimode = {link: modes for link, modes in modes_by_link.items()
                 if len(modes) > 1}
    if multimode:
        detail = ", ".join(
            f"{link!r} (modos {', '.join(sorted(modes))})"
            for link, modes in sorted(multimode.items()))
        raise CountsError(
            "counts_v1 no admite varios modos del mismo link (una sola "
            f"estación por loc_id): {detail}. Escribe counts_v2 multimodo o "
            "separa cada modo en un archivo de conteos distinto")


def _check_duplicate_loc_ids(stations: list[CountStation]) -> None:
    """Un par ``(loc_id, modo)`` repetido es error (MATSim los rechaza).

    Varios modos del mismo link son estaciones distintas y legales; repetir
    el MISMO link y modo (o el mismo link sin modo) no.
    """
    grouped: dict[tuple[str, str], int] = {}
    for station in stations:
        key = (station.link_id, (station.mode or "").strip().lower())
        grouped[key] = grouped.get(key, 0) + 1
    duplicates = [key for key, count in grouped.items() if count > 1]
    if duplicates:
        detail = ", ".join(
            f"{link!r} (modo {mode!r}, {grouped[(link, mode)]})".replace(
                "modo ''", "sin modo")
            for link, mode in duplicates)
        raise CountsError(
            "counts.xml no admite loc_id duplicados: estos pares link/modo "
            f"aparecen en más de una estación: {detail}. Corrige el link_id "
            "o une esas filas en una sola estación")


def _counts_tree(stations, name: str, desc: str, year: int):
    """Árbol XML de counts_v1 con la indentación de la plantilla."""
    root = xmlmini.MNode("counts", {
        "xmlns:xsi": COUNTS_XSI_NS,
        "xsi:noNamespaceSchemaLocation": COUNTS_V1_SCHEMA,
        "name": name,
        "desc": desc,
        "year": str(year),
        "layer": "0",
    })
    root.text = "\n  "
    last_station = len(stations) - 1
    for index, station in enumerate(stations):
        count = xmlmini.MNode("count", {
            "loc_id": station.link_id,
            "cs_id": station.station_id,
        })
        if station.x is not None:
            count.set_attr("x", _format_number(station.x))
        if station.y is not None:
            count.set_attr("y", _format_number(station.y))
        count.text = "\n    "
        count.tail = "\n" if index == last_station else "\n  "
        hours = sorted(station.volumes)
        for hour_index, hour in enumerate(hours):
            volume = xmlmini.MNode("volume", {
                "h": str(hour),
                "val": _format_number(station.volumes[hour]),
            })
            volume.tail = ("\n  " if hour_index == len(hours) - 1
                           else "\n    ")
            count.children.append(volume)
        root.children.append(count)
    tree = xmlmini.MiniTree()
    tree.root.children.append(root)
    return tree


def write_counts_xml(path: str, stations, name: str = "", desc: str = "",
                     year=None) -> CountsData:
    """Escribe ``counts.xml`` v1 (horas 1..24) y devuelve lo escrito.

    ``stations`` es un iterable de `CountStation` o un `CountsData` (de él se
    heredan ``name``/``year`` si no se indican). Cada estación necesita
    ``link_id`` y al menos un volumen; las horas deben ser 1..24 y los valores
    no negativos. Un ``loc_id`` repetido es error (``Counts`` de MATSim indexa
    por link). El esquema v1 solo declara UNA estación por link: varias
    estaciones con modos distintos sobre el mismo link (counts_v2 multimodo)
    se rechazan con error en vez de fusionarse (la fusión cambiaría el dato);
    escribe counts_v2 o separa cada modo en un archivo distinto. ``year`` por
    defecto es el año actual. Escribe UTF-8 con indentación y el
    ``xsi:noNamespaceSchemaLocation`` de la plantilla.
    """
    if isinstance(stations, CountsData):
        data = stations
        name = name or data.name
        year = data.year if year is None else year
        stations = data.stations
    validated = [_checked_station(station) for station in stations]
    if not validated:
        raise CountsError(
            "counts.xml necesita al menos una estación con volúmenes por hora")
    _check_duplicate_loc_ids(validated)
    _check_v1_multimode_links(validated)
    if year is None:
        year = date.today().year
    else:
        try:
            year = int(year)
        except (TypeError, ValueError) as exc:
            raise CountsError(f"counts.xml: year inválido {year!r}") from exc
    tree = _counts_tree(validated, str(name or ""), str(desc or ""), year)
    try:
        compress.write_bytes(str(path), xmlmini.serialize_doc(tree))
    except OSError as exc:
        raise CountsError(f"No se pudo escribir {path}: {exc}") from exc
    return CountsData(stations=tuple(validated), source=str(path),
                      fmt="counts_v1", name=str(name or ""), year=year)


# ---------------------------------------------------------------------- CSV


def detect_delimiter(header_line: str) -> str:
    """Delimitador más probable de un encabezado (coma gana empates)."""
    counts = {delimiter: header_line.count(delimiter) for delimiter in DELIMITERS}
    best = max(DELIMITERS, key=lambda d: (counts[d], d == ","))
    return best if counts[best] > 0 else ","


def _normalize_header(text: str) -> str:
    """Encabezado comparable: sin acentos, minúsculas y solo alfanumérico."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return "".join(ch for ch in without_accents.lower() if ch.isalnum())


def _find_column(headers: list[str], aliases: tuple[str, ...]) -> int | None:
    """Índice de la columna que coincide con la prioridad de alias.

    Primero exige coincidencia exacta (tras normalizar); después acepta
    prefijos para alias de 4+ letras, de modo que ``Volumen observado (veh/día)``
    (→ ``volumenobservadovehdia``) siga casando con ``volumenobservado``.
    """
    for alias in aliases:
        if alias in headers:
            return headers.index(alias)
    for alias in aliases:
        if len(alias) < 4:
            continue
        for index, header in enumerate(headers):
            if header.startswith(alias):
                return index
    return None


def decode_text(data: bytes, path: str = "archivo") -> str:
    """Decodifica un CSV de conteos: UTF-8 con BOM y respaldo Latin-1.

    UTF-16/UTF-32 se rechazan con un mensaje claro en vez de producir una
    cabecera llena de bytes nulos y un error de columnas confuso.
    """
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE,
                        codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise CountsError(
            f"{path}: codificación UTF-16/UTF-32 no soportada; guarda el "
            "archivo en UTF-8")
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CountsError(f"{path}: no se pudo decodificar como UTF-8 ni Latin-1")


def reject_thousands(value, delimiter: str, what: str) -> None:
    """Rechaza separadores de miles ambiguos en una celda numérica.

    Con delimitador ``;`` el patrón peligroso es ``1.234`` (miles con punto) y
    con cualquier otro ``1,234`` (miles con coma). No se convierte nada: el
    error pide el número sin separadores.
    """
    text = str(value).strip()
    if delimiter == ";" and THOUSANDS_DOT.match(text):
        raise CountsError(
            f"{what}: {text!r} usa punto como separador de miles; escribe el "
            "número sin separadores de miles (p. ej. 1234) o con coma decimal")
    if delimiter != ";" and THOUSANDS_COMMA.match(text):
        raise CountsError(
            f"{what}: {text!r} usa coma como separador de miles; escribe el "
            "número sin separadores de miles (p. ej. 1234)")


def _read_text(path: str) -> str:
    """Texto completo del archivo (UTF-8 con BOM y respaldo Latin-1)."""
    with compress.open_binary(path) as fh:
        data = fh.read()
    return decode_text(data, path)


def read_counts_csv(path: str) -> CountsData:
    """Lee un CSV de conteos con ``link_id`` + ``volumen_observado``.

    Acepta encabezados con variantes (``link``, ``vol``, ``observado``…) y una
    columna opcional ``hora`` (1..24, estándar de MATSim, u 0..23 de inicio de
    hora, normalizada por `normalize_hour_labels`). El delimitador se detecta
    entre coma, punto y coma, tabulador y barra vertical.
    """
    try:
        text = _read_text(path)
    except compress.CompressUnavailable:
        raise
    except EOFError as exc:
        raise CountsError(
            f"{path}: archivo truncado o comprimido incompleto ({exc})") from exc
    except OSError as exc:
        raise CountsError(f"No se pudo leer {path}: {exc}") from exc

    first_line = next(
        (line for line in text.splitlines()
         if line.strip() and not line.lstrip().startswith("#")), "")
    if not first_line:
        raise CountsError(f"{path}: el archivo está vacío")
    delimiter = detect_delimiter(first_line)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    header = None
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        header = row
        break
    if header is None:
        raise CountsError(f"{path}: el archivo está vacío")

    normalized = [_normalize_header(cell) for cell in header]
    link_index = _find_column(normalized, LINK_ALIASES)
    volume_index = _find_column(normalized, VOLUME_ALIASES)
    hour_index = _find_column(normalized, HOUR_ALIASES)
    missing = []
    if link_index is None:
        missing.append("link_id")
    if volume_index is None:
        missing.append("volumen_observado")
    if missing:
        raise CountsError(
            f"{path}: faltan las columnas {', '.join(missing)} en el encabezado "
            f"{header!r} (delimitador detectado {delimiter!r})")

    parsed: list[tuple[str, int | None, float, int]] = []
    seen: set[tuple[str, int | None]] = set()
    row_kind: dict[str, str] = {}
    for row in reader:
        if not row or all(not cell.strip() for cell in row):
            continue
        if row[0].lstrip().startswith("#"):
            continue
        line = reader.line_num
        link_id = row[link_index].strip() if link_index < len(row) else ""
        if not link_id:
            raise CountsError(f"{path}: línea {line} sin link_id")
        raw_volume = row[volume_index] if volume_index < len(row) else None
        reject_thousands(raw_volume, delimiter,
                         f"{path}: línea {line} ({link_id!r})")
        volume = _float(raw_volume, f"{path}: línea {line} ({link_id!r})")
        hour = None
        if hour_index is not None:
            raw_hour = row[hour_index].strip() if hour_index < len(row) else ""
            if raw_hour:
                try:
                    hour = int(raw_hour)
                except ValueError as exc:
                    raise CountsError(
                        f"{path}: línea {line}: hora inválida {raw_hour!r}") from exc
                if hour < 0 or hour > 24:
                    raise CountsError(
                        f"{path}: línea {line}: la hora debe estar entre 0 y 24 "
                        f"(recibido {hour}); 1..24 es el estándar de MATSim y "
                        "0..23 son etiquetas de inicio de hora")
        kind = "hourly" if hour is not None else "daily"
        previous = row_kind.get(link_id)
        if previous is not None and previous != kind:
            raise CountsError(
                f"{path}: el link {link_id!r} mezcla filas con y sin hora "
                f"(línea {line}); usa un único formato por link")
        row_kind[link_id] = kind
        key = (link_id, hour)
        if key in seen:
            suffix = f" en la hora {hour}" if hour is not None else ""
            raise CountsError(
                f"{path}: el link {link_id!r} está repetido{suffix} "
                f"(línea {line})")
        seen.add(key)
        parsed.append((link_id, hour, volume, line))

    # Etiquetas de hora por link: la hora 0 delata el formato 0..23 (inicio de
    # hora) y desplaza las horas de ESE link +1; 1..24 pasa sin cambios. La
    # detección es por link para que un archivo con ambos formatos por links
    # distintos siga siendo legible. `normalize_hour_labels` valida la mezcla
    # (una etiqueta 24 junto a 0..23 desborda el día) antes de emitir.
    raw_by_link: dict[str, dict[int, float]] = {}
    for link_id, hour, volume, _line in parsed:
        if hour is not None:
            raw_by_link.setdefault(link_id, {})[hour] = volume
    zero_based = set()
    for link, hours in raw_by_link.items():
        if 0 in hours:
            zero_based.add(link)
            normalize_hour_labels(hours, f"{path}: link {link!r}")
    stations: list[CountStation] = []
    for link_id, hour, volume, _line in parsed:
        if hour is None:
            stations.append(CountStation(
                link_id=link_id, total=volume,
                interval_s=SECONDS_PER_HOUR))
            continue
        hour = hour + 1 if link_id in zero_based else hour
        stations.append(CountStation(
            link_id=link_id,
            total=volume,
            volumes={hour: volume},
            hour=hour,
            interval_s=SECONDS_PER_HOUR,
        ))

    if not stations:
        raise CountsError(f"{path}: no hay filas de conteo")
    return CountsData(stations=tuple(stations), source=str(path), fmt="csv")
