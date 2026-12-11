"""Registro masivo: journalizar 10k ediciones de red en < BUDGET_S.

El bucle histórico (`edit_attr` por fila, con commit por fila) tardaba
~14,8 s para 10.000 ediciones (medido en la máquina de desarrollo); el
camino en lote (`register_network_edits` con `journal_append_many`
dentro de una sola transacción) tarda ~0,13 s. El presupuesto (1,0 s,
~7× la medida) deja aire a máquinas lentas pero sigue cazando al
instante la regresión a inserción fila a fila.
"""
import time

from matsimkit import Scenario

LINK_COUNT = 10_000
BUDGET_S = 1.0


def _write_network(path):
    nodes = "\n    ".join(
        f'<node id="n{i}" x="{i}.0" y="0.0"/>' for i in range(LINK_COUNT + 1))
    links = "\n    ".join(
        f'<link id="l{i}" from="n{i}" to="n{i + 1}" length="1.0"'
        ' freespeed="10.0" capacity="1000" permlanes="1" modes="car"/>'
        for i in range(LINK_COUNT))
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<network>\n  <nodes>\n    " + nodes +
        "\n  </nodes>\n  <links capperiod=\"01:00:00\">\n    " + links +
        "\n  </links>\n</network>\n", encoding="utf-8")


def test_registrar_10k_ediciones_en_menos_de_un_segundo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _write_network(src / "network.xml")
    gpkg = str(tmp_path / "esc.gpkg")
    Scenario.load(str(src), out_gpkg=gpkg, crs="EPSG:25830").close()

    sc = Scenario.edit_session(gpkg)
    try:
        plan = {"table": "mk_links",
                "edits": [{"link_id": f"l{i}", "attr": "capacity",
                           "value": "2000"} for i in range(LINK_COUNT)]}
        start = time.perf_counter()
        result = sc.register_network_edits(plan)
        elapsed = time.perf_counter() - start

        assert result["failed"] == []
        assert result["processed"] == LINK_COUNT
        assert elapsed < BUDGET_S, (
            f"register_network_edits tardó {elapsed:.3f}s (> {BUDGET_S}s)")
        count = sc.conn.execute(
            "SELECT COUNT(*) FROM mk_journal WHERE group_id = 'edit'"
        ).fetchone()[0]
        assert count == LINK_COUNT
    finally:
        sc.close()
