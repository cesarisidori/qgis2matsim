"""Grafo de red MATSim: Tarjan SCC + Dijkstra one-to-many con cutoff, en stdlib (K3).

Hard deps = stdlib. scipy/networkx son aceleradores opcionales detectados en
runtime (`_scipy_available()`); nunca requisito. La rama scipy deduplica aristas
paralelas por (from, to) conservando el mínimo coste y construye la CSR con
costes explícitos (incluido 0.0), para dar exactamente los mismos resultados que
la rama stdlib: `csr_matrix((data, (rows, cols)))` sumaría duplicados.
"""
from __future__ import annotations

import heapq
import math
from typing import Iterable, Sequence


class NetworkGraph:
    """Grafo dirigido de links de red con coste = length / freespeed (tiempo de viaje)."""

    def __init__(self, links: Iterable[tuple[str, str, str, float]],
                 nodes: Iterable[str] | None = None) -> None:
        """links: (link_id, from_id, to_id, cost); nodes: nodos que deben existir.

        Las aristas con coste no finito o negativo se excluyen del grafo (link
        corrupto: no arista con coste inf/negativo, que haría divergir la rama
        scipy y provocaría ciclos negativos en Dijkstra). Los nodos de esas
        aristas siguen existiendo, para que SCC/NET-004 los vea.
        """
        self.nodes: set[str] = set(nodes or ())
        self.adj: dict[str, list[tuple[str, float, str]]] = {n: [] for n in self.nodes}
        for lid, a, b, cost in links:
            self.nodes.add(a)
            self.nodes.add(b)
            self.adj.setdefault(a, [])
            self.adj.setdefault(b, [])
            if not math.isfinite(cost) or cost < 0:
                continue
            self.adj[a].append((b, cost, lid))
        self._scipy_cache: tuple[list[str], dict[str, int], object] | None = None

    # ---------------------------------------------------------------- Tarjan SCC (iterativo)

    def sccs(self) -> list[set[str]]:
        """Componentes fuertemente conexos (Tarjan, iterativo).

        Itera los nodos en orden lexicográfico: la salida no depende del orden
        de `self.nodes` (un set) ni de PYTHONHASHSEED, así que message y
        fingerprint de NET-004 son estables entre ejecuciones.
        """
        index_counter = [0]
        stack: list[str] = []
        on_stack: set[str] = set()
        index: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        out: list[set[str]] = []

        for start in sorted(self.nodes):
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
        """Nodos fuera del SCC mayor (NET-004).

        Empate de tamaño: gana el SCC que contiene el nodo lexicográficamente
        menor (determinista entre ejecuciones).
        """
        comps = self.sccs()
        if len(comps) <= 1:
            return set()
        biggest_len = max(len(c) for c in comps)
        biggest = min((c for c in comps if len(c) == biggest_len), key=min)
        return set(self.nodes) - biggest

    # ---------------------------------------------------------------- Dijkstra

    def dijkstra_one_to_many(self, source: str, targets: Sequence[str],
                             cutoff: float) -> dict[str, float]:
        """Distancia mínima source→targets con corte `cutoff`; stdlib (K3).

        Si scipy está disponible usa la rama acelerada, con la misma semántica
        (mismo coste por arista, paralelas tomando el mínimo).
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

    def shortest_path(self, source: str, target: str,
                      cutoff: float = float("inf")
                      ) -> tuple[list[str], list[str]] | None:
        """Ruta mínima source→target: ``(nodos, link_ids)`` o ``None``.

        Dijkstra con seguimiento de predecesores, solo stdlib (el acelerador
        scipy de `dijkstra_one_to_many` no devuelve la ruta). Devuelve la
        secuencia de NODOS visitados y la de LINKS recorridos en el mismo
        orden; ``source == target`` devuelve ``([source], [])``. Sin ruta
        (inalcanzable o coste > ``cutoff``) devuelve ``None``.

        Determinista para un mismo orden de carga de aristas: ante coste
        empatado se conserva el predecesor relajado primero, y el heap
        desempata por id de nodo.
        """
        if source not in self.nodes or target not in self.nodes:
            return None
        if source == target:
            return [source], []
        dist = {source: 0.0}
        prev_node: dict[str, str] = {}
        prev_link: dict[str, str] = {}
        done: set[str] = set()
        pq: list[tuple[float, str]] = [(0.0, source)]
        while pq:
            d, v = heapq.heappop(pq)
            if v in done or d > dist.get(v, float("inf")):
                continue
            done.add(v)
            if v == target:
                nodes = [v]
                links: list[str] = []
                while nodes[-1] != source:
                    links.append(prev_link[nodes[-1]])
                    nodes.append(prev_node[nodes[-1]])
                nodes.reverse()
                links.reverse()
                return nodes, links
            for w, cost, lid in self.adj.get(v, ()):
                nd = d + cost
                if nd <= cutoff and nd < dist.get(w, float("inf")):
                    dist[w] = nd
                    prev_node[w] = v
                    prev_link[w] = lid
                    heapq.heappush(pq, (nd, w))
        return None

    def _scipy_matrix(self) -> tuple[list[str], dict[str, int], object]:
        """CSR cacheada por grafo (una construcción, muchas rutas en PT-002)."""
        if self._scipy_cache is None:
            import numpy as np
            from scipy.sparse import csr_matrix

            node_list = sorted(self.nodes)
            idx = {n: i for i, n in enumerate(node_list)}
            # dedup por (from, to) con el mínimo coste: stdlib también toma el
            # mínimo y csr_matrix sumaría las paralelas si se le pasaran crudas.
            best: dict[tuple[int, int], float] = {}
            for a, edges in self.adj.items():
                for b, cost, _lid in edges:
                    key = (idx[a], idx[b])
                    prev = best.get(key)
                    if prev is None or cost < prev:
                        best[key] = cost
            rows = [k[0] for k in best]
            cols = [k[1] for k in best]
            data = [best[k] for k in best]
            graph = csr_matrix((data, (rows, cols)),
                               shape=(len(node_list), len(node_list)), dtype=np.float64)
            self._scipy_cache = (node_list, idx, graph)
        return self._scipy_cache

    def _dijkstra_scipy(self, source: str, targets: Sequence[str],
                        cutoff: float) -> dict[str, float]:
        from scipy.sparse.csgraph import dijkstra as sp_dijkstra

        _node_list, idx, graph = self._scipy_matrix()
        if source not in idx:
            return {}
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


def _finite_float(raw, default: float) -> float | None:
    """Atributo numérico finito; ausente/vacío ⇒ default; inválido ⇒ None."""
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def graph_from_network_doc(doc) -> NetworkGraph:
    """Construye el grafo desde un NetworkDoc; coste = length/freespeed.

    Links con length/freespeed no numéricos o no finitos, length < 0 o
    freespeed <= 0 quedan fuera del grafo (arista inválida); sus nodos siguen
    presentes vía `doc.nodes` para SCC/NET-004.
    """
    edges = []
    node_ids = set(doc.nodes)
    for lid, ent in doc.links.items():
        l = ent.node
        a, b = l.get("from", ""), l.get("to", "")
        node_ids.update((a, b))
        length = _finite_float(l.get("length"), 1.0)
        freespeed = _finite_float(l.get("freespeed"), 1.0)
        if length is None or freespeed is None or length < 0 or freespeed <= 0:
            continue
        edges.append((lid, a, b, length / freespeed))
    return NetworkGraph(edges, nodes=node_ids)
