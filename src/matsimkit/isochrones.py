"""Isócronas de accesibilidad por modo: tiempos de cruce + Dijkstra con corte.

Construye un NetworkGraph con coste = TIEMPO de cruce del link (segundos) y
devuelve los nodos alcanzables desde un origen dentro de un presupuesto de
tiempo. El núcleo no hace geometría: el plugin toma los tiempos/nodos y dibuja
el convex hull con QgsGeometry.
"""
from __future__ import annotations

import math
from typing import Iterable

from matsimkit.graph import NetworkGraph

# Velocidad fija por modo (m/s); car = None → usa el freespeed del link.
MODE_SPEEDS: dict[str, float | None] = {"car": None, "bike": 4.2, "walk": 1.1}


class IsochroneError(ValueError):
    """Error de entrada del cálculo de isócronas (origen/modo inválidos)."""


def isochrone_costs(link: tuple[str, str, str, float, float], mode: str) -> float:
    """Tiempo de cruce de un link en segundos para `mode`.

    link: (link_id, from_id, to_id, length_m, freespeed_ms). car → length /
    freespeed; bike/walk → length / MODE_SPEEDS[mode]. Invariantes:

    - El resultado es >= 0; finito si el link es viable, ``inf`` si es
      inviable: en car con freespeed <= 0, no finito o NaN, y con length
      NaN o negativo (coste inválido en cualquier modo) — NetworkGraph
      excluye las aristas de coste no finito o negativo sin romper el
      resto del grafo.
    - Modo desconocido → ``IsochroneError`` con los modos válidos.
    """
    _link_id, _from_id, _to_id, length, freespeed = link
    speed = MODE_SPEEDS.get(mode, ...)
    if speed is ...:
        valid = ", ".join(sorted(k for k in MODE_SPEEDS))
        raise IsochroneError(
            f"modo desconocido {mode!r}; modos válidos: {valid}")
    if mode == "car":
        if not (math.isfinite(freespeed) and freespeed > 0.0):
            return math.inf
        speed = freespeed
    return length / speed


def build_isochrone_graph(links: Iterable[tuple[str, str, str, float, float]],
                          mode: str = "car") -> NetworkGraph:
    """NetworkGraph con coste en segundos según `mode` (car → freespeed).

    Los links inviables (coste ``inf``/negativo) se quedan sin arista pero sus
    nodos siguen existiendo en el grafo, como en NetworkGraph. Invariante:
    costs es un float finito o inf (excluido); nunca NaN.
    """
    return NetworkGraph(
        (lid, a, b, isochrone_costs((lid, a, b, length, freespeed), mode))
        for lid, a, b, length, freespeed in links
    )


def isochrone_reachable(links: Iterable[tuple[str, str, str, float, float]],
                        source: str, max_seconds: float,
                        mode: str = "car") -> dict[str, float]:
    """Nodos alcanzables desde `source` con tiempo acumulado <= `max_seconds`.

    Devuelve ``{node_id: tiempo_s}`` (mínimo tiempo por nodo). Invariantes:

    - `source` entra SIEMPRE con 0.0, aunque no tenga aristas salientes.
    - Origen inexistente en la red → ``IsochroneError`` con mensaje accionable.
    - Modo desconocido → ``IsochroneError`` (por `isochrone_costs`).
    - Determinista: mismo input → mismo dict (Dijkstra stdlib con heap que
      desempata por id de nodo).
    """
    graph = build_isochrone_graph(links, mode)
    if source not in graph.nodes:
        known = ", ".join(sorted(graph.nodes)[:10]) or "(red vacía)"
        raise IsochroneError(
            f"origen {source!r} no existe en la red; nodos p.ej.: {known}")
    targets = sorted(graph.nodes)
    result = graph.dijkstra_one_to_many(source, targets, max_seconds)
    result.setdefault(source, 0.0)
    return result
