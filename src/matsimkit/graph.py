"""Grafo de red MATSim: Tarjan SCC + Dijkstra one-to-many con cutoff, en stdlib (K3).

Hard deps = stdlib. scipy/networkx son aceleradores opcionales detectados en
runtime (`use_scipy=True` si el paquete está); nunca requisito.
"""
from __future__ import annotations

import heapq
from typing import Iterable, Sequence


class NetworkGraph:
    """Grafo dirigido de links de red con coste = length / freespeed (tiempo de viaje)."""

    def __init__(self, links: Iterable[tuple[str, str, str, float]]) -> None:
        """links: (link_id, from_id, to_id, cost)."""
        self.nodes: set[str] = set()
        self.adj: dict[str, list[tuple[str, float, str]]] = {}
        for lid, a, b, cost in links:
            self.nodes.add(a)
            self.nodes.add(b)
            self.adj.setdefault(a, []).append((b, cost, lid))
            self.adj.setdefault(b, [])
        self._scipy_cache: dict | None = None
        self._csr_hash: str | None = None

    # ---------------------------------------------------------------- Tarjan SCC (iterativo)

    def sccs(self) -> list[set[str]]:
        """Componentes fuertemente conexos (Tarjan, iterativo)."""
        index_counter = [0]
        stack: list[str] = []
        on_stack: set[str] = set()
        index: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        out: list[set[str]] = []

        for start in self.nodes:
            if start in index:
                continue
            work = [(start, 0)]
            while work:
                v, pi = work[-1]
                if pi == 0:
                    index[v] = index_counter[0]
                    lowlink[v] = index_counter[0]
                    index_counter[0] += 1
                    stack.append(v)
                    on_stack.add(v)
                recurse = False
                neighbors = self.adj.get(v, [])
                for i in range(pi, len(neighbors)):
                    w = neighbors[i][0]
                    if w not in index:
                        work[-1] = (v, i + 1)
                        work.append((w, 0))
                        recurse = True
                        break
                    elif w in on_stack:
                        lowlink[v] = min(lowlink[v], index[w])
                if recurse:
                    continue
                if lowlink[v] == index[v]:
                    comp: set[str] = set()
                    while True:
                        w = stack.pop()
                        on_stack.discard(w)
                        comp.add(w)
                        if w == v:
                            break
                    out.append(comp)
                work.pop()
                if work:
                    parent = work[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
        return out

    def disconnected_nodes(self) -> set[str]:
        """Nodos fuera del SCC mayor (NET-004)."""
        comps = self.sccs()
        if len(comps) <= 1:
            return set()
        biggest = max(comps, key=len)
        return set(self.nodes) - biggest

    # ---------------------------------------------------------------- Dijkstra

    def dijkstra_one_to_many(self, source: str, targets: Sequence[str],
                             cutoff: float) -> dict[str, float]:
        """Distancia mínima source→targets con corte `cutoff`; stdlib (K3).

        Si scipy está disponible y se habilita, usa csr_matrix (acelerador opcional).
        """
        if _scipy_available():
            try:
                return self._dijkstra_scipy(source, targets, cutoff)
            except Exception:
                pass  # fallback stdlib ante cualquier fallo del acelerador
        return self._dijkstra_stdlib(source, targets, cutoff)

    def _dijkstra_stdlib(self, source: str, targets: Sequence[str],
                         cutoff: float) -> dict[str, float]:
        target_set = set(targets)
        dist = {source: 0.0}
        pq: list[tuple[float, str]] = [(0.0, source)]
        result: dict[str, float] = {}
        while pq:
            d, v = heapq.heappop(pq)
            if d > dist.get(v, float("inf")):
                continue
            if v in target_set:
                result[v] = d
                if len(result) == len(target_set):
                    break
            for w, cost, _lid in self.adj.get(v, ()):  # edges ordenadas por orden de carga
                nd = d + cost
                if nd <= cutoff and nd < dist.get(w, float("inf")):
                    dist[w] = nd
                    heapq.heappush(pq, (nd, w))
        return result

    def _dijkstra_scipy(self, source: str, targets: Sequence[str],
                        cutoff: float) -> dict[str, float]:
        import numpy as np  # noqa: F401 - solo con scipy instalado
        from scipy.sparse import csr_matrix
        from scipy.sparse.csgraph import dijkstra as sp_dijkstra

        node_list = sorted(self.nodes)
        idx = {n: i for i, n in enumerate(node_list)}
        rows, cols, data = [], [], []
        for a, edges in self.adj.items():
            for b, cost, _lid in edges:
                rows.append(idx[a])
                cols.append(idx[b])
                data.append(cost)
        graph = csr_matrix((data, (rows, cols)), shape=(len(node_list), len(node_list)))
        dist = sp_dijkstra(csgraph=graph, indices=idx[source], limit=cutoff)
        out = {}
        for t in targets:
            if t in idx:
                d = dist[idx[t]]
                if d < float("inf"):  # finito y ≤ cutoff; inf = inalcanzable
                    out[t] = float(d)
        return out


def _scipy_available() -> bool:
    try:
        import scipy  # type: ignore # noqa: F401
        return True
    except ImportError:
        return False


def graph_from_network_doc(doc) -> NetworkGraph:
    """Construye el grafo desde un NetworkDoc; coste = length/freespeed."""
    edges = []
    for lid, ent in doc.links.items():
        l = ent.node
        try:
            length = float(l.get("length", "1.0") or 1.0)
            freespeed = float(l.get("freespeed", "1.0") or 1.0)
        except ValueError:
            length, freespeed = 1.0, 1.0
        cost = length / freespeed if freespeed > 0 else length
        edges.append((lid, l.get("from", ""), l.get("to", ""), cost))
    return NetworkGraph(edges)
