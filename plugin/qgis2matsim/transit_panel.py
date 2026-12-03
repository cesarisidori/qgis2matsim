"""Editor de transporte público (Hito 3.3), pieza reutilizable sin Qt/QGIS.

`TransitPanel` es el MODELO del editor de ``transitLine``/``transitRoute``:
la UI (dock, formularios) se cablea en una oleada posterior; aquí vive todo
lo que se puede probar y reutilizar sin QGIS:

- elegir paradas consecutivas y calcular la secuencia MÍNIMA de links con
  `transit_logic.route_between_stops` (mismo grafo y coste ``length/freespeed``
  que el resto del plugin);
- construir el ``routeProfile`` con los offsets acumulados de la ruta (o
  aceptar offsets explícitos del usuario);
- generar ``departures`` por franja/headway con
  `transit_logic.make_departures`, sin re-parsear horas;
- devolver DATOS PLANOS en el formato de `matsimkit.io.readers.transit_rows`
  (``transit_line``/``transit_route``/``departures``) más ``route_links`` y
  ``route_profile``, para que la escritura al GPKG/XML sea un volcado directo
  (``mk_transit_lines``, ``mk_transit_routes``, ``mk_departures``).

Decisiones:
- Sin Qt ni QGIS: el módulo importa solo `matsimkit`/`transit_logic`, así los
  tests corren en la suite sin PyQGIS y la UI puede sustituirse.
- Reusa el índice normalizado de `transit_logic` (``_index_links``): calcular
  costes con otra fórmula que la ruta daría offsets incoherentes con los links
  elegidos.
- Los ``departures`` generados conservan los atributos XML
  (``departureTime``/``vehicleRefId``) y ``plan()`` añade la fila plana con
  ``departure_time`` (formato de `readers.transit_rows`).
- La ESCRITURA no se implementa aquí: el journal de `matsimkit` ya edita
  atributos de un ``transitLine`` existente, pero crear líneas/rutas/salidas
  nuevas exige un volcado a ``mk_transit_lines``/``mk_transit_routes``/
  ``mk_departures`` + nodos XML que corresponde a la Oleada 3. `plan()` deja
  justo esos datos planos, así que no hace falta tocar `session.py`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .transit_logic import (TransitLogicError, _index_links,
                            format_departure_time, make_departures,
                            parse_departure_time, route_between_stops)

#: Claves con las que un stop declara el link donde está (XML y GPKG).
_STOP_LINK_KEYS = ("linkRefId", "linkrefid", "link_ref_id", "link_id", "link")


class TransitPanelError(TransitLogicError):
    """Entrada inválida del panel de transporte público."""


def _stop_values(stop: Any) -> tuple[str, dict]:
    """``(id, attrs)`` de un stop Mapping, Entity o ``{id: attrs}`` value."""
    if isinstance(stop, Mapping):
        attrs = dict(stop)
        stop_id = attrs.get("id")
    else:
        stop_id = getattr(stop, "id", None)
        node = getattr(stop, "node", None)
        attrs = dict(getattr(node, "attrs", {}) or {})
        if stop_id is None:
            stop_id = attrs.get("id")
    if stop_id is None or str(stop_id).strip() == "":
        raise TransitPanelError(
            "cada parada necesita un id para poder referenciarla en la ruta.")
    return str(stop_id).strip(), attrs


def _stop_link(stop_id: str, attrs: Mapping) -> str:
    """Link de una parada (``linkRefId`` en el XML, ``link_id`` en el GPKG)."""
    for key in _STOP_LINK_KEYS:
        value = attrs.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    raise TransitPanelError(
        f"la parada '{stop_id}' no declara linkRefId/link_id: sin link no se "
        "puede calcular la ruta entre paradas.")


def _index_stops(stops) -> dict[str, dict]:
    """``{stop_id: {"link": ..., "attrs": {...}}}`` desde mapping o iterable."""
    indexed: dict[str, dict] = {}
    if isinstance(stops, Mapping):
        items = []
        for key, value in stops.items():
            if isinstance(value, Mapping):
                attrs = dict(value)
                attrs["id"] = key
                items.append(attrs)
            elif isinstance(value, str):
                items.append({"id": key, "linkRefId": value})
            else:
                items.append(value)
    else:
        items = list(stops)
    for stop in items:
        stop_id, attrs = _stop_values(stop)
        if stop_id in indexed:
            raise TransitPanelError(
                f"la parada '{stop_id}' está repetida: los ids deben ser "
                "únicos para construir la ruta.")
        indexed[stop_id] = {"link": _stop_link(stop_id, attrs), "attrs": attrs}
    return indexed


class TransitPanel:
    """Modelo reutilizable del editor de una ``transitRoute`` (3.3).

    ``links_data`` admite el formato plano que ya consume
    `transit_logic.route_between_stops` (filas del GPKG con ``id``/``from_id``/
    ``to_id``, tuplas o un mapping ``{id: (from, to, ...)}``). ``stops`` puede
    ser un mapping ``{stop_id: attrs|link_id}``, un iterable de mappings o las
    `Entity` de un `TransitScheduleDoc` (ver `from_schedule`).
    """

    def __init__(self, links_data: Any, stops=None) -> None:
        self._links = _index_links(links_data)
        self._stops = _index_stops(stops or {})
        self.stop_ids: list[str] = []
        self.route_links: list[str] = []
        self.route_profile: list[dict[str, str]] = []
        self._departures: list[dict[str, str]] = []
        self._departure_counter = 0
        self._id_prefix = "d"

    @classmethod
    def from_schedule(cls, schedule_doc, links_data: Any) -> "TransitPanel":
        """Panel con las paradas de un ``TransitScheduleDoc`` ya cargado."""
        stops = {sid: dict(ent.node.attrs)
                 for sid, ent in getattr(schedule_doc, "stops", {}).items()}
        return cls(links_data, stops)

    # ------------------------------------------------------------- paradas

    @property
    def stops(self) -> dict[str, dict]:
        """Copia de las paradas indexadas (para poblar la UI)."""
        return {stop_id: dict(value) for stop_id, value in self._stops.items()}

    def link_of(self, stop_id: str) -> str:
        """Link de la parada, o error accionable si no existe."""
        try:
            return self._stops[str(stop_id)]["link"]
        except KeyError:
            raise TransitPanelError(
                f"la parada '{stop_id}' no está en el panel (paradas "
                f"disponibles: {', '.join(self._stops) or 'ninguna'}).") from None

    def set_stops(self, stop_ids: Sequence[str],
                  offsets: Sequence[Any] | None = None) -> list[str]:
        """Fija las paradas CONSECUTIVAS y calcula la ruta mínima.

        Devuelve la secuencia de links (``route_links``). ``offsets`` permite
        sobreescribir el ``departureOffset`` de cada parada (``HH:MM[:SS]`` o
        segundos enteros); sin él se acumula el coste ``length/freespeed`` de
        los links recorridos entre paradas. Un tramo inalcanzable propaga
        `TransitLogicError` y NO deja el panel a medias.
        """
        ids = [str(value) for value in stop_ids]
        if not ids:
            raise TransitPanelError(
                "elige al menos una parada para construir la ruta.")
        if len(set(ids)) != len(ids):
            raise TransitPanelError(
                "una parada está repetida en la secuencia: elige paradas "
                "consecutivas distintas.")
        stop_links = [self.link_of(stop_id) for stop_id in ids]
        for stop_id, link_id in zip(ids, stop_links):
            if link_id not in self._links:
                raise TransitPanelError(
                    f"el link '{link_id}' de la parada '{stop_id}' no existe "
                    "en la red: corrige linkRefId o recarga la red.")
        route_links = self._combine(stop_links)
        profile = self._profile(ids, stop_links, route_links, offsets)
        self.stop_ids = ids
        self.route_links = route_links
        self.route_profile = profile
        return list(route_links)

    def _combine(self, stop_links: list[str]) -> list[str]:
        """Une los tramos consecutivos sin duplicar el link de empalme."""
        combined: list[str] = []
        if len(stop_links) == 1:
            return [stop_links[0]]
        for from_link, to_link in zip(stop_links, stop_links[1:]):
            leg = route_between_stops(self._links, from_link, to_link)
            if not combined:
                combined.extend(leg)
            elif leg[0] == combined[-1]:
                combined.extend(leg[1:])
            else:  # tramo no encadenado (datos incoherentes): no ocultar
                combined.extend(leg)
        return combined

    def _profile(self, stop_ids: list[str], stop_links: list[str],
                 route_links: list[str],
                 offsets: Sequence[Any] | None) -> list[dict[str, str]]:
        """``routeProfile``: refId de cada parada + departureOffset."""
        if offsets is not None:
            if len(offsets) != len(stop_ids):
                raise TransitPanelError(
                    f"offsets debe traer {len(stop_ids)} valor(es) (uno por "
                    f"parada), recibidos {len(offsets)}.")
            return [{"refId": stop_id,
                     "departureOffset": format_departure_time(
                         parse_departure_time(value))}
                    for stop_id, value in zip(stop_ids, offsets)]

        positions = {link_id: index
                     for index, link_id in enumerate(route_links)}
        profile: list[dict[str, str]] = []
        elapsed = 0.0
        previous = None
        for index, (stop_id, link_id) in enumerate(zip(stop_ids, stop_links)):
            position = positions.get(link_id)
            if position is None:
                raise TransitPanelError(
                    f"el link '{link_id}' de la parada '{stop_id}' no quedó "
                    "en la ruta calculada (datos de red incoherentes).")
            if index == 0:
                elapsed = 0.0
            else:
                if position < previous:
                    raise TransitPanelError(
                        f"la parada '{stop_id}' retrocede en la ruta: el "
                        "orden de paradas no sigue la secuencia de links.")
                for link_id_step in route_links[previous + 1:position + 1]:
                    elapsed += self._links[link_id_step][2]
            profile.append({"refId": stop_id,
                            "departureOffset": format_departure_time(elapsed)})
            previous = position
        return profile

    # ---------------------------------------------------------- departures

    @property
    def departures(self) -> list[dict[str, str]]:
        """Copias de las salidas acumuladas (atributos XML de ``<departure>``)."""
        return [dict(departure) for departure in self._departures]

    def clear_departures(self) -> None:
        """Vacía las salidas y reinicia los ids automáticos."""
        self._departures.clear()
        self._departure_counter = 0

    def add_departures(self, first_departure: Any, headway_min: Any,
                       until_hour: Any, *, id_prefix: str | None = None,
                       first_id: int | None = None,
                       vehicle_ref: str | None = None) -> list[dict[str, str]]:
        """Añade una franja de salidas a headway fijo (``make_departures``).

        La franja es semiabierta (``[inicio, fin)``) y debe empezar DESPUÉS de
        la última salida ya añadida: mantener el orden cronológico es lo que
        espera el XML y evita ids/tiempos duplicados silenciosos. Devuelve las
        salidas nuevas (atributos XML) o ``[]`` si la franja es vacía.
        """
        if not self.route_links:
            raise TransitPanelError(
                "fija primero las paradas de la ruta antes de generar "
                "salidas: sin recorrido no hay servicio que programar.")
        prefix = self._id_prefix if id_prefix is None else str(id_prefix)
        start_id = (self._departure_counter + 1
                    if first_id is None else first_id)
        departures = make_departures(
            first_departure, headway_min, until_hour, id_prefix=prefix,
            first_id=start_id, vehicle_ref=vehicle_ref)
        if not departures:
            return []
        first_time = parse_departure_time(departures[0]["departureTime"])
        if self._departures:
            last_time = parse_departure_time(
                self._departures[-1]["departureTime"])
            if first_time <= last_time:
                raise TransitPanelError(
                    f"la franja empieza a las {departures[0]['departureTime']}"
                    f", pero la última salida es {self._departures[-1]['departureTime']}: "
                    "añade las franjas en orden cronológico (y sin solapar).")
        used = {departure["id"] for departure in self._departures}
        repeated = [departure["id"] for departure in departures
                    if departure["id"] in used]
        if repeated:
            raise TransitPanelError(
                "los ids de salida se repiten con los ya añadidos: "
                f"{', '.join(repeated[:5])}. Usa otro prefijo/first_id.")
        self._departures.extend(departures)
        self._departure_counter = max(
            self._departure_counter, start_id + len(departures) - 1)
        return [dict(departure) for departure in departures]

    # ---------------------------------------------------------------- plan

    def plan(self, line_id: str, route_id: str, *, line_name: str = "",
             mode: str = "pt", attrs: Mapping | None = None) -> dict:
        """Datos PLANOS de la línea/ruta listos para escribirse al GPKG/XML.

        Devuelve claves alineadas con `matsimkit.io.readers.transit_rows`:

        - ``transit_line``: ``{id, name, attrs_json}`` (tabla
          ``mk_transit_lines``);
        - ``transit_route``: ``{id, line_id, mode, attrs_json}`` (tabla
          ``mk_transit_routes``);
        - ``departures``: filas ``{id, route_id, line_id, departure_time,
          attrs_json}`` (tabla ``mk_departures``); conservan además los
          atributos XML extra (``vehicleRefId``);
        - ``route_links`` y ``route_profile``: el ``<route>`` y el
          ``<routeProfile>`` que la escritura debe volcar como nodos XML
          (``<link refId=.../>`` / ``<stop refId=... departureOffset=.../>``);
        - ``departure_attributes``: las salidas tal cual las emite
          `make_departures` (``id``/``departureTime``/``vehicleRefId``).
        """
        line_id = str(line_id).strip()
        route_id = str(route_id).strip()
        if not line_id or not route_id:
            raise TransitPanelError(
                "la línea y la ruta necesitan id (no vacíos) antes de "
                "exportar el plan.")
        if not self.route_links:
            raise TransitPanelError(
                "la ruta no tiene links: fija las paradas con `set_stops` "
                "antes de exportar el plan.")
        extra = dict(attrs or {})
        line_attrs = json.dumps(extra, ensure_ascii=False, sort_keys=True)
        departure_rows = []
        for departure in self._departures:
            row = {
                "id": departure["id"],
                "route_id": route_id,
                "line_id": line_id,
                "departure_time": departure["departureTime"],
                "attrs_json": "{}",
            }
            for key, value in departure.items():
                if key not in ("id", "departureTime"):
                    row[key] = value
            departure_rows.append(row)
        return {
            "transit_line": {"id": line_id, "name": str(line_name),
                             "attrs_json": line_attrs},
            "transit_route": {"id": route_id, "line_id": line_id,
                              "mode": str(mode), "attrs_json": "{}"},
            "departures": departure_rows,
            "departure_attributes": self.departures,
            "route_links": list(self.route_links),
            "route_profile": [dict(entry) for entry in self.route_profile],
        }
