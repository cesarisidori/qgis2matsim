"""Rama scipy del grafo: misma semántica que stdlib (dedup mínimo, coste 0).

Solo se ejecuta si scipy/numpy están instalados; en la matriz sin aceleradores
se salta (el módulo entero), igual que tests/test_graph_stdlib.py fuerza lo
contrario.
"""
import pytest

pytest.importorskip("scipy")
pytest.importorskip("numpy")

from matsimkit.graph import NetworkGraph  # noqa: E402


def _both(g: NetworkGraph, source: str, targets: list[str], cutoff: float):
    return (g._dijkstra_stdlib(source, targets, cutoff),
            g._dijkstra_scipy(source, targets, cutoff))


def test_mismos_dists_que_stdlib():
    g = NetworkGraph([
        ("a1", "A", "B", 10.0), ("a2", "B", "C", 10.0), ("a3", "A", "C", 30.0),
        ("x1", "X", "Y", 1.0),
    ])
    assert _both(g, "A", ["B", "C"], 100.0) == ({"B": 10.0, "C": 20.0},
                                                {"B": 10.0, "C": 20.0})
    assert _both(g, "A", ["Z"], 100.0) == ({}, {})


def test_cutoff_inclusivo():
    g = NetworkGraph([("e1", "A", "B", 5.0), ("e2", "B", "C", 5.0)])
    assert _both(g, "A", ["C"], 10.0) == ({"C": 10.0}, {"C": 10.0})
    assert _both(g, "A", ["C"], 9.9) == ({}, {})
    assert _both(g, "A", ["B", "C"], 4.9) == ({}, {})


def test_aristas_paralelas_toman_el_minimo():
    """csr_matrix suma duplicados (10+20=30); la rama scipy debe deduplicar a 10."""
    g = NetworkGraph([("e1", "A", "B", 10.0), ("e2", "A", "B", 20.0)])
    assert _both(g, "A", ["B"], 100.0) == ({"B": 10.0}, {"B": 10.0})


def test_arista_coste_cero_es_arista():
    g = NetworkGraph([("e1", "A", "B", 0.0)])
    assert _both(g, "A", ["B"], 100.0) == ({"B": 0.0}, {"B": 0.0})


def test_conectividad_scc_equivalente():
    g = NetworkGraph([
        ("a1", "A", "B", 1.0), ("a2", "B", "C", 1.0), ("a3", "C", "A", 1.0),
        ("b1", "C", "D", 1.0),
    ])
    assert g.disconnected_nodes() == {"D"}
    assert _both(g, "A", ["D"], 10.0) == ({"D": 3.0}, {"D": 3.0})


def test_csr_cacheada_por_grafo():
    g = NetworkGraph([("e1", "A", "B", 1.0)])
    g._dijkstra_scipy("A", ["B"], 10.0)
    cache = g._scipy_cache
    assert cache is not None
    g._dijkstra_scipy("B", ["A"], 10.0)
    assert g._scipy_cache is cache
