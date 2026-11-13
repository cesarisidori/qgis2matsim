"""K3: Tarjan SCC y Dijkstra en stdlib, sin scipy/networkx."""
import sys

import pytest

from matsimkit.graph import NetworkGraph, graph_from_network_doc


@pytest.fixture(autouse=True)
def sin_scipy(monkeypatch):
    """Fuerza el backend stdlib: importar scipy/networkx/numpy falla."""
    monkeypatch.setitem(sys.modules, "scipy", None)
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setitem(sys.modules, "networkx", None)


def test_scc_iterativo():
    g = NetworkGraph([
        ("a1", "A", "B", 1.0), ("a2", "B", "C", 1.0), ("a3", "C", "A", 1.0),
        ("b1", "C", "D", 1.0),
        ("c1", "D", "E", 1.0),
    ])
    comps = g.sccs()
    big = max(comps, key=len)
    assert big == {"A", "B", "C"}
    # D y E fuera del SCC mayor
    assert g.disconnected_nodes() == {"D", "E"}


def test_dijkstra_stdlib_cutoff():
    g = NetworkGraph([
        ("a1", "A", "B", 10.0), ("a2", "B", "C", 10.0), ("a3", "A", "C", 30.0),
    ])
    d = g.dijkstra_one_to_many("A", ["B", "C"], cutoff=100.0)
    assert d == {"B": 10.0, "C": 20.0}
    d2 = g.dijkstra_one_to_many("A", ["B", "C"], cutoff=15.0)
    assert "C" not in d2 and d2["B"] == 10.0
    d3 = g.dijkstra_one_to_many("A", ["X"], cutoff=100.0)
    assert d3 == {}


def test_grafo_desde_fixture_network(fx):
    from matsimkit import Scenario

    sc = Scenario.load(str(fx / "network_v2.xml"), crs="EPSG:2154")
    g = graph_from_network_doc(sc.docs["network"])
    d = g.dijkstra_one_to_many("n1", ["n4"], cutoff=100.0)
    assert abs(d["n4"] - (200.0 / 13.888888888888889 * 3)) < 1e-9
    assert g.disconnected_nodes() == set()
    sc.close()


def test_scipy_import_bloqueado_de_verdad():
    with pytest.raises(ImportError):
        import scipy  # noqa: F401
