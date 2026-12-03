"""Lógica pura del editor de transporte público (Hito 3.3), sin Qt ni QGIS.

Cubre las dos piezas que el editor necesita para construir una
``<transitRoute>`` de MATSim:

- `route_between_stops`: secuencia MÍNIMA de links entre dos paradas
  consecutivas. Los datos de red entran planos (filas del GPKG o el modelo
  de red), nunca como ``QgsVectorLayer``; el coste de cada link es
  ``length / freespeed`` (tiempo de viaje) y la búsqueda usa
  `matsimkit.graph.NetworkGraph` con el patrón del editor:
  ``to(link_previo) → from(link_siguiente)``. La ruta devuelta incluye el
  link de la parada de origen y el de la parada de destino, que es lo que
  espera ``<route><link refId=.../></route>``.
- `make_departures`: salidas de una franja horaria a headway fijo, en el
  formato de atributos de ``<departure>`` (``id``, ``departureTime`` y
  ``vehicleRefId`` opcional), listo para que la capa de UI lo convierta en
  nodos XML sin re-parsear nada.

Convenciones de tiempo: MATSim usa ``HH:MM:SS`` y admite horas > 23
(``24:30:00`` = día siguiente); aquí el reloj interno son SEGUNDOS enteros,
así que un headway de 7.5 min genera exactamente 450 s y nunca acumula
error de coma flotante. Las franjas son semiabiertas ``[inicio, fin)``: la
última salida es la mayor ESTRICTAMENTE anterior a ``until_hour``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from datetime import time as _time
from typing import Any

from matsimkit.graph import NetworkGraph

#: Columnas de un link que interesan al cálculo: id, extremos y atributos de
#: coste. Se aceptan tanto los nombres XML (``from``/``to``) como los de
#: columna del GPKG (``from_id``/``to_id``).
_FROM_KEYS = ("from", "from_id")
_TO_KEYS = ("to", "to_id")
_ID_KEYS = ("id", "link_id")


class TransitLogicError(ValueError):
    """Entrada inválida para el editor de transporte público."""


def _first(mapping: Mapping, keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _finite_number(raw: Any) -> float | None:
    """Número finito desde texto/número; ``None`` si ausente o inválido."""
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _record(link_id: str, record: Any) -> tuple[str, str, str, float]:
    """Normaliza un link a ``(id, from, to, coste)`` con las reglas del editor.

    Coste = ``length / freespeed`` cuando ambos son válidos (length >= 0,
    freespeed > 0); si falta o no parsea, el link sigue siendo transitable
    con coste 1.0 (una arista por link, para no romper una ruta por un
    atributo incompleto). Un ``cost`` explícito manda y debe ser finito y
    no negativo. Extremos ausentes o ids vacíos son error: una ruta con
    nodos vacíos conectaría links que en la red no lo están.
    """
    if isinstance(record, (tuple, list)):
        values = list(record)
        if len(values) == 2:          # (from, to)
            a, b = values
            length = freespeed = cost = None
        elif len(values) == 3:        # (from, to, cost)
            a, b, cost = values
            length = freespeed = None
        elif len(values) == 4:        # (from, to, length, freespeed)
            a, b, length, freespeed = values
            cost = None
        elif len(values) >= 5:        # (from, to, length, freespeed, cost)
            a, b, length, freespeed = values[:4]
            cost = values[4]
        else:
            raise TransitLogicError(
                f"el link '{link_id}' no aporta extremos (from/to).")
    elif isinstance(record, Mapping):
        lid = _first(record, _ID_KEYS)
        if lid is not None:
            link_id = str(lid)
        a = _first(record, _FROM_KEYS)
        b = _first(record, _TO_KEYS)
        length = record.get("length")
        freespeed = record.get("freespeed")
        cost = record.get("cost")
    else:
        raise TransitLogicError(
            f"el link '{link_id}' debe ser un mapping o una tupla, no "
            f"{type(record).__name__}.")

    a_text = "" if a is None else str(a).strip()
    b_text = "" if b is None else str(b).strip()
    if not a_text or not b_text:
        raise TransitLogicError(
            f"el link '{link_id}' no declara from/to; sin extremos no se "
            "puede trazar la ruta entre paradas.")

    if cost is not None:
        value = _finite_number(cost)
        if value is None or value < 0:
            raise TransitLogicError(
                f"el coste '{cost}' del link '{link_id}' no es un número "
                "finito no negativo.")
        return link_id, a_text, b_text, value

    travel_time = None
    length_value = _finite_number(length)
    freespeed_value = _finite_number(freespeed)
    if (length_value is not None and length_value >= 0
            and freespeed_value is not None and freespeed_value > 0):
        travel_time = length_value / freespeed_value
    return link_id, a_text, b_text, 1.0 if travel_time is None else travel_time


def _index_links(links_data: Any) -> dict[str, tuple[str, str, float]]:
    """``{link_id: (from, to, coste)}`` desde filas planas o un mapping.

    Acepta un mapping ``{link_id: {"from": ..., "to": ...}}`` o un iterable
    de mappings con ``id`` y de tuplas ``(id, from, to)``,
    ``(id, from, to, cost)``, ``(id, from, to, length, freespeed)`` o
    ``(id, from, to, length, freespeed, cost)``. Los valores de un mapping
    pueden ser tuplas con la misma forma SIN el id (la clave es el id). Un
    id repetido es error (el grafo no puede decidir cuál vale) y se reporta
    con el id en el mensaje.
    """
    if isinstance(links_data, Mapping):
        pairs = links_data.items()
    else:
        pairs = []
        for record in links_data:
            if isinstance(record, Mapping):
                lid = _first(record, _ID_KEYS)
                if lid is None:
                    raise TransitLogicError(
                        "cada link necesita 'id' cuando links_data es un "
                        "iterable.")
                pairs.append((str(lid), record))
            elif isinstance(record, (tuple, list)):
                if not record:
                    raise TransitLogicError("link vacío en links_data.")
                pairs.append((str(record[0]), record[1:]))
            else:
                raise TransitLogicError(
                    "links_data debe contener mappings o tuplas, no "
                    f"{type(record).__name__}.")

    links: dict[str, tuple[str, str, float]] = {}
    for key, record in pairs:
        link_id, a, b, cost = _record(str(key), record)
        if link_id in links:
            raise TransitLogicError(
                f"el id de link '{link_id}' está repetido en links_data.")
        links[link_id] = (a, b, cost)
    return links


def route_between_stops(links_data: Any, from_stop_link: str,
                        to_stop_link: str) -> list[str]:
    """Links mínimos entre la parada de origen y la de destino.

    ``links_data`` son los links de la red en formato plano (`_index_links`).
    ``from_stop_link`` es el link bajo la parada de origen y ``to_stop_link``
    el de la parada siguiente. El trayecto se calcula desde ``to(from)``
    hasta ``from(to)`` (patrón ``to(link_previo) → from(link_siguiente)``) y
    se devuelve ``[from_stop_link, ...intermedios..., to_stop_link]``, que
    es la secuencia que consume ``<transitRoute><route>``.

    Casos borde:
    - misma parada/link ⇒ ``[link]`` (no hay tramo que recorrer);
    - links contiguos (el ``to`` de uno es el ``from`` del otro) ⇒
      ``[from, to]`` sin intermedios;
    - inalcanzable, link desconocido o datos inválidos ⇒
      `TransitLogicError` con el motivo (el editor lo muestra y no escribe
      una ruta a medias).
    """
    links = _index_links(links_data)
    from_id = str(from_stop_link)
    to_id = str(to_stop_link)
    if from_id not in links:
        raise TransitLogicError(
            f"el link '{from_id}' de la parada de origen no existe en la red.")
    if to_id not in links:
        raise TransitLogicError(
            f"el link '{to_id}' de la parada de destino no existe en la red.")
    if from_id == to_id:
        return [from_id]

    from_node = links[from_id][1]
    to_node = links[to_id][0]
    if from_node == to_node:
        return [from_id, to_id]

    graph = NetworkGraph(
        [(lid, a, b, cost) for lid, (a, b, cost) in links.items()])
    path = graph.shortest_path(from_node, to_node)
    if path is None:
        raise TransitLogicError(
            f"no hay ruta por la red entre el link '{from_id}' (sale de "
            f"'{from_node}') y el link '{to_id}' (entra en '{to_node}').")
    _nodes, middle = path
    return [from_id, *middle, to_id]


# ------------------------------------------------------------------ horarios

#: ``HH:MM`` o ``HH:MM:SS``; horas 0-999 (MATSim admite > 24) y minutos/
#: segundos de 1-2 dígitos con valor 0-59 (``6:0`` sí es válido: 06:00). El
#: rango se valida aparte para rechazar ``6:60``/``6:00:60``.
_CLOCK = re.compile(r"^(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?$")


def parse_departure_time(value: Any) -> int:
    """Hora MATSim (``"06:00"``/``"06:00:00"``/``datetime.time``) en segundos.

    También acepta un número (``int``/``float``) como SEGUNDOS enteros: es el
    reloj interno del editor y permite ``set_stops(offsets=[0, 120])`` sin
    obligar a formatear ``HH:MM:SS``. Negativos/no finitos son error.
    """
    if isinstance(value, _time):
        return value.hour * 3600 + value.minute * 60 + value.second
    if isinstance(value, bool):
        raise TransitLogicError(f"hora inválida: {value!r}.")
    if isinstance(value, (int, float)):
        number = _finite_number(value)
        if number is None or number < 0:
            raise TransitLogicError(
                f"hora '{value}' inválida: se esperan segundos no negativos.")
        return int(round(number))
    text = str(value).strip()
    match = _CLOCK.match(text)
    if match is None:
        raise TransitLogicError(
            f"hora '{value}' inválida: usa HH:MM o HH:MM:SS (p. ej. 06:30).")
    hours, minutes = int(match.group(1)), int(match.group(2))
    seconds = int(match.group(3) or 0)
    if minutes > 59 or seconds > 59:
        raise TransitLogicError(
            f"hora '{value}' inválida: minutos y segundos deben ser < 60.")
    return hours * 3600 + minutes * 60 + seconds


def format_departure_time(seconds: Any) -> str:
    """Segundos enteros ⇒ ``HH:MM:SS`` con horas de 2+ dígitos (24:30:00)."""
    number = _finite_number(seconds)
    if number is None or number < 0:
        raise TransitLogicError(
            f"tiempo '{seconds}' inválido: se esperan segundos no negativos.")
    total = int(round(number))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _until_seconds(until_hour: Any) -> int:
    """Fin de franja: ``"HH:MM[:SS]"``/``time``, o número de HORAS (8.5)."""
    if isinstance(until_hour, bool):
        raise TransitLogicError(f"fin de franja inválido: {until_hour!r}.")
    if isinstance(until_hour, (int, float)):
        hours = float(until_hour)
        if not math.isfinite(hours) or hours < 0:
            raise TransitLogicError(
                f"fin de franja '{until_hour}' inválido: horas no negativas.")
        return int(round(hours * 3600))
    return parse_departure_time(until_hour)


def make_departures(first_departure: Any, headway_min: Any, until_hour: Any,
                    *, id_prefix: str = "d", first_id: int = 1,
                    vehicle_ref: str | None = None) -> list[dict[str, str]]:
    """Salidas de una franja a headway fijo, como atributos de ``<departure>``.

    ``first_departure`` es la primera hora (``"06:00"``/``"06:00:00"`` o
    ``datetime.time``); ``headway_min`` el intervalo en MINUTOS (> 0,
    admite decimales: 7.5 ⇒ 450 s) y ``until_hour`` el fin de la franja
    (hora o número de horas, p. ej. 8.5 = 08:30). La franja es
    semiabierta: se generan las salidas ``t`` con ``t < until_hour``, así
    que una franja 06:00→08:00 con headway 60 min da 06:00 y 07:00, nunca
    08:00. Si la franja está vacía devuelve ``[]``.

    Cada salida es un dict con los ATRIBUTOS XML que MATSim espera
    (``id``, ``departureTime`` y, si ``vehicle_ref`` no es None,
    ``vehicleRefId``), listo para que la UI lo vuelque en un ``MNode``.
    ``id_prefix`` + ``first_id`` controlan los ids (``d1``, ``d2``…); la UI
    puede prefijarlos con línea/ruta para que sean únicos en el schedule.
    """
    start = parse_departure_time(first_departure)
    headway = _finite_number(headway_min)
    if headway is None or headway <= 0:
        raise TransitLogicError(
            f"headway_min '{headway_min}' inválido: debe ser un número de "
            "minutos > 0.")
    step = int(round(headway * 60))
    if step <= 0:
        raise TransitLogicError(
            f"headway_min '{headway_min}' es menor que 1 segundo.")
    if not isinstance(first_id, int) or isinstance(first_id, bool) or first_id < 0:
        raise TransitLogicError(
            f"first_id '{first_id}' inválido: entero >= 0.")
    end = _until_seconds(until_hour)
    if start >= end:
        return []

    prefix = str(id_prefix)
    vehicle = None if vehicle_ref is None else str(vehicle_ref)
    count = (end - start + step - 1) // step
    departures: list[dict[str, str]] = []
    for index in range(count):
        departure = {
            "id": f"{prefix}{first_id + index}",
            "departureTime": format_departure_time(start + index * step),
        }
        if vehicle is not None:
            departure["vehicleRefId"] = vehicle
        departures.append(departure)
    return departures
