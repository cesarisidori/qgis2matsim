"""Lógica pura del editor de transporte público (Hito 3.3 / F5.3), sin Qt ni QGIS.

Cubre las piezas que el editor necesita para construir una ``<transitRoute>``
de MATSim:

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
- `make_departures_bands`: varias franjas consecutivas con ids secuenciales
  y sin tiempos repetidos (el caso de una sola franja es `make_departures`).
- `total_route_length`: longitud total del ``<route>`` para el feedback del
  editor, con error accionable si un link no aporta ``length``.
- `route_polyline`: vértices de la ruta desde las coordenadas de los nodos
  para el `QgsRubberBand`; sin geometría devuelve ``[]`` (solo texto).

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


def _lengths_by_id(links_data: Any) -> dict[str, Any]:
    """``{link_id: length}`` crudo con las mismas formas que `_index_links`."""
    lengths: dict[str, Any] = {}
    if isinstance(links_data, Mapping):
        for key, record in links_data.items():
            if isinstance(record, Mapping):
                lid = _first(record, _ID_KEYS)
                lengths[str(key if lid is None else lid)] = record.get("length")
            elif isinstance(record, (tuple, list)):
                # (from, to, length, freespeed[, cost]) o (from, to[, cost])
                lengths[str(key)] = record[2] if len(record) >= 4 else None
        return lengths
    for record in links_data:
        if isinstance(record, Mapping):
            lid = _first(record, _ID_KEYS)
            if lid is not None:
                lengths[str(lid)] = record.get("length")
        elif isinstance(record, (tuple, list)) and record:
            # La fila plana lleva el id delante: (id, from, to, length, ...).
            values = list(record)[1:]
            lengths[str(record[0])] = values[2] if len(values) >= 4 else None
    return lengths


def total_route_length(links_data: Any, route_links: Iterable[str], *,
                       index: Mapping | None = None,
                       lengths: Mapping | None = None) -> float:
    """Longitud total (metros) del ``<route>``: suma de ``length`` de sus links.

    ``route_links`` es la secuencia de ids que devuelve `route_between_stops`
    / ``TransitPanel.route_links``. Un id que no está en ``links_data`` o un
    link sin ``length`` finito no negativo es error accionable: devolver 0 o
    ignorar el link daría una longitud que no corresponde con la ruta que se
    va a exportar. ``index``/``lengths`` permiten reusar el índice ya
    construido por la UI (mismo formato que `_index_links`/`_lengths_by_id`).
    """
    links = index if index is not None else _index_links(links_data)
    raw_lengths = lengths if lengths is not None else _lengths_by_id(links_data)
    total = 0.0
    for link_id in route_links:
        lid = str(link_id)
        if lid not in links:
            raise TransitLogicError(
                f"el link '{lid}' de la ruta no existe en la red: no se puede "
                "calcular la longitud total de la línea.")
        length = _finite_number(raw_lengths.get(lid))
        if length is None or length < 0:
            raise TransitLogicError(
                f"el link '{lid}' no declara un length válido (número >= 0): "
                "corrige la red antes de calcular la longitud total.")
        total += length
    return total


def _node_xy(nodes: Any, node_id: str) -> tuple[float, float] | None:
    """Coordenadas de un nodo como ``(x, y)``, o ``None`` si faltan."""
    if not isinstance(nodes, Mapping):
        return None
    entry = nodes.get(str(node_id))
    if entry is None:
        return None
    if isinstance(entry, Mapping):
        x, y = entry.get("x"), entry.get("y")
    elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
        x, y = entry[0], entry[1]
    else:
        return None
    x_value = _finite_number(x)
    y_value = _finite_number(y)
    if x_value is None or y_value is None:
        return None
    return x_value, y_value


def route_polyline(links_data: Any, route_links: Iterable[str],
                   nodes: Any, *,
                   index: Mapping | None = None) -> list[tuple[float, float]]:
    """Vértices ``(x, y)`` de la ruta para pintarla en el mapa.

    ``nodes`` es ``{node_id: (x, y)}`` o ``{node_id: {"x": ..., "y": ...}}``
    (las filas de ``mk_nodes``). Se recorre cada link del perfil en orden y se
    encadenan sus extremos ``from`` → ``to`` sin repetir el vértice de unión.
    Si falta un link o la geometría de algún nodo devuelve ``[]``: el editor
    degrada a feedback de solo texto en vez de dibujar una ruta inventada.
    ``index`` permite reusar el índice de `_index_links` ya construido.
    """
    links = index if index is not None else _index_links(links_data)
    points: list[tuple[float, float]] = []
    for link_id in route_links:
        entry = links.get(str(link_id))
        if entry is None:
            return []
        start = _node_xy(nodes, entry[0])
        end = _node_xy(nodes, entry[1])
        if start is None or end is None:
            return []
        if not points or points[-1] != start:
            points.append(start)
        points.append(end)
    return points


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

    Es un wrapper fino de `make_departures_bands` (una banda). DIVERGENCIA
    intencional documentada en el contrato: una franja vacía aquí devuelve
    ``[]`` mientras que la variante por bandas la rechaza, porque un editor
    que pinta varias franjas no puede fusionar una vacía sin cambiar las
    demás.
    """
    if parse_departure_time(first_departure) >= _until_seconds(until_hour):
        return []
    scheme = None if vehicle_ref is None else str(vehicle_ref)
    return make_departures_bands(
        [(first_departure, until_hour, headway_min)],
        id_prefix=id_prefix, first_id=first_id, vehicle_id_scheme=scheme)


def make_departures_bands(
        bands: Any, *, id_prefix: str = "d", first_id: int = 1,
        vehicle_id_scheme: str | None = None) -> list[dict[str, str]]:
    """Salidas de VARIAS franjas, consecutivas y sin huecos artificiales.

    ``bands`` es una secuencia de ``(inicio, hasta, headway_min)`` en orden
    cronológico, p. ej. ``[("06:00", "10:00", 10), ("10:00", "24:00", 15)]``.
    Cada franja es semiabierta ``[inicio, hasta)`` con la misma semántica que
    `make_departures`: la última salida es la mayor ESTRICTAMENTE anterior al
    fin. La primera salida de cada franja es su ``inicio`` (o la primera del
    grid que quede después de la última salida previa, si las franjas son
    contiguas): nunca se repite ni retrocede un tiempo. Los ids son
    secuenciales de ``first_id`` en adelante en TODAS las franjas.

    ``vehicle_id_scheme``:
      - ``None``: no se emite ``vehicleRefId``;
      - un str fijo: se emite ese mismo id en cada salida (compatibilidad con
        `make_departures`/``vehicle_ref``);
      - ``"auto"``: un id por salida ``veh_<id de la salida>``. Como los ids
        de salida usan ``id_prefix``, la UI obtiene ``veh_<linea>_<ruta>_<n>``
        pasando ``id_prefix=f"{linea}_{ruta}_"`` (los ids únicos por salida
        que MATSim espera cuando no se reutiliza un vehículo).

    Validación y decisión de solapes: las franjas deben ir en orden y NO
    pueden solaparse (``inicio`` de una franja debe ser >= ``hasta`` de la
    anterior; tocarse es válido). Un solape/retroceso es error accionable en
    lugar de una fusión silenciosa: fusionar cambiaría el headway efectivo
    que el modelador vio en la tabla. Una franja vacía (``inicio >= hasta``)
    también es error; una lista vacía devuelve ``[]``.
    """
    if isinstance(first_id, bool) or not isinstance(first_id, int) or first_id < 0:
        raise TransitLogicError(f"first_id '{first_id}' inválido: entero >= 0.")
    if bands is None:
        raise TransitLogicError(
            "bands no puede ser None: pasa una lista de (inicio, hasta, "
            "headway_min).")
    try:
        band_list = list(bands)
    except TypeError:
        raise TransitLogicError(
            "bands debe ser una secuencia de (inicio, hasta, headway_min)."
        ) from None
    if not band_list:
        return []

    prefix = str(id_prefix)
    fixed_vehicle = None
    auto_vehicle = False
    if vehicle_id_scheme is not None:
        if not isinstance(vehicle_id_scheme, str):
            raise TransitLogicError(
                f"vehicle_id_scheme '{vehicle_id_scheme!r}' inválido: None, "
                "'auto' o un id fijo de texto.")
        if vehicle_id_scheme == "auto":
            auto_vehicle = True
        elif not vehicle_id_scheme.strip():
            # `""` produciría `vehicleRefId=""`, que MATSim lee como un id
            # inexistente: None es la forma de NO emitir vehicleRefId.
            raise TransitLogicError(
                "vehicle_id_scheme '' inválido: usa None para no emitir "
                "vehicleRefId, 'auto' o un id fijo no vacío.")
        else:
            fixed_vehicle = vehicle_id_scheme.strip()

    departures: list[dict[str, str]] = []
    next_id = first_id
    previous_end: int | None = None
    previous_number = 0
    for number, band in enumerate(band_list, 1):
        if (not isinstance(band, (tuple, list)) or len(band) != 3):
            raise TransitLogicError(
                f"la franja {number} debe ser (inicio, hasta, headway_min); "
                f"recibido {band!r}.")
        start_raw, until_raw, headway_min = band
        start = parse_departure_time(start_raw)
        headway = _finite_number(headway_min)
        if headway is None or headway <= 0:
            raise TransitLogicError(
                f"headway_min '{headway_min}' inválido en la franja {number}: "
                "debe ser un número de minutos > 0.")
        step = int(round(headway * 60))
        if step <= 0:
            raise TransitLogicError(
                f"headway_min '{headway_min}' es menor que 1 segundo "
                f"(franja {number}).")
        end = _until_seconds(until_raw)
        if start >= end:
            raise TransitLogicError(
                f"la franja {number} no tiene duración: 'hasta' "
                f"({format_departure_time(end)}) debe ser posterior a 'inicio' "
                f"({format_departure_time(start)}).")
        if previous_end is not None and start < previous_end:
            raise TransitLogicError(
                f"la franja {number} empieza a las "
                f"{format_departure_time(start)}, antes de que termine la "
                f"franja {previous_number} "
                f"({format_departure_time(previous_end)}): ordena las franjas "
                "y evita solapes.")
        time_seconds = start
        # La franja anterior terminó en `previous_end` y `start >= previous_end`
        # (validado arriba), así que nunca hace falta avanzar por encima de la
        # última salida: la primera de esta franja ya va después.
        while time_seconds < end:
            departure = {
                "id": f"{prefix}{next_id}",
                "departureTime": format_departure_time(time_seconds),
            }
            if auto_vehicle:
                departure["vehicleRefId"] = f"veh_{departure['id']}"
            elif fixed_vehicle is not None:
                departure["vehicleRefId"] = fixed_vehicle
            departures.append(departure)
            next_id += 1
            time_seconds += step
        previous_end = end
        previous_number = number
    return departures
