"""Hito 2.2: `sync_links_table` reescribe 10k links en un solo lote.

El umbral (< 0.5 s) protege la regresión a INSERT fila a fila: con
`executemany` 10k geometrías se escriben en decenas de milisegundos.
"""
import time

from matsimkit import Scenario

LINK_COUNT = 10_000
BUDGET_S = 0.5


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


def test_sync_links_table_10k_links_en_menos_de_medio_segundo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _write_network(src / "network.xml")
    sc = Scenario.load(str(src), out_gpkg=str(tmp_path / "esc.gpkg"),
                       crs="EPSG:25830")
    try:
        start = time.perf_counter()
        written = sc.sync_links_table()
        elapsed = time.perf_counter() - start

        assert written == LINK_COUNT
        assert elapsed < BUDGET_S, (
            f"sync_links_table tardó {elapsed:.3f}s (> {BUDGET_S}s)")
        count = sc.conn.execute("SELECT COUNT(*) FROM mk_links").fetchone()[0]
        assert count == LINK_COUNT
    finally:
        sc.close()
