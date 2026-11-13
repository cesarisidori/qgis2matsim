"""K3: Tarjan SCC y Dijkstra en stdlib, sin scipy/networkx."""
import json
import os
import subprocess
import sys
from pathlib import Path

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


def test_scc_mayor_empate_usa_nodo_lexicografico_menor():
    """Dos SCC de igual tamaño: gana el que contiene el nodo menor (determinista)."""
    g = NetworkGraph([
        ("e1", "c", "d", 1.0), ("e2", "d", "c", 1.0),
        ("e3", "a", "b", 1.0), ("e4", "b", "a", 1.0),
    ])
    assert g.disconnected_nodes() == {"c", "d"}


def test_net004_findings_estables_entre_hashseeds(tmp_path):
    """NET-004 no depende de PYTHONHASHSEED: mismos fingerprints en otro proceso."""
    src = tmp_path / "empate"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="empate">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="1.0" y="0.0"/>
    <node id="c" x="2.0" y="0.0"/>
    <node id="d" x="3.0" y="0.0"/>
  </nodes>
  <links>
    <link id="ab" from="a" to="b" length="10.0" freespeed="5.0" capacity="100" permlanes="1"/>
    <link id="ba" from="b" to="a" length="10.0" freespeed="5.0" capacity="100" permlanes="1"/>
    <link id="cd" from="c" to="d" length="10.0" freespeed="5.0" capacity="100" permlanes="1"/>
    <link id="dc" from="d" to="c" length="10.0" freespeed="5.0" capacity="100" permlanes="1"/>
  </links>
</network>
''')
    script = (
        "import json\n"
        "from matsimkit import Scenario\n"
        "from matsimkit.validation import ValidationCtx, run_rules\n"
        f"sc = Scenario.load({str(src)!r}, crs='EPSG:2154')\n"
        "fs = run_rules(ValidationCtx(sc), rule_ids=['NET-004'])\n"
        "print(json.dumps([{'fp': f.fingerprint, 'msg': f.message} for f in fs],"
        " sort_keys=True))\n"
    )
    repo = Path(__file__).resolve().parents[1]
    outputs = []
    for seed in ("0", "1", "4242"):
        env = dict(os.environ, PYTHONHASHSEED=seed,
                   PYTHONPATH=os.pathsep.join(filter(None, (str(repo / "src"),
                                                            os.environ.get("PYTHONPATH")))))
        proc = subprocess.run([sys.executable, "-c", script], env=env,
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stderr
        outputs.append(proc.stdout)
    assert len(set(outputs)) == 1, outputs
    findings = json.loads(outputs[0])
    assert len(findings) == 1
    assert "c, d" in findings[0]["msg"]


def test_constructor_descarta_aristas_invalidas_pero_conserva_nodos():
    g = NetworkGraph([("neg", "A", "B", -5.0), ("inf", "C", "D", float("inf"))])
    assert g.nodes == {"A", "B", "C", "D"}
    assert all(not edges for edges in g.adj.values())


def test_link_con_freespeed_cero_queda_fuera_del_grafo(tmp_path):
    """freespeed <= 0 ⇒ sin arista (no coste 0/inf); el nodo sigue existiendo."""
    src = tmp_path / "sin_arista"
    src.mkdir()
    (src / "network.xml").write_text('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">
<network name="sin-arista">
  <nodes>
    <node id="a" x="0.0" y="0.0"/>
    <node id="b" x="100.0" y="0.0"/>
  </nodes>
  <links>
    <link id="l0" from="a" to="b" length="100.0" freespeed="0" capacity="100" permlanes="1"/>
    <link id="lbad" from="b" to="a" length="-100.0" freespeed="10.0" capacity="100" permlanes="1"/>
  </links>
</network>
''')
    from matsimkit import Scenario

    sc = Scenario.load(str(src), crs="EPSG:2154")
    g = graph_from_network_doc(sc.docs["network"])
    assert g.nodes == {"a", "b"}
    assert g.adj["a"] == [] and g.adj["b"] == []
    assert g.dijkstra_one_to_many("a", ["b"], 100.0) == {}
