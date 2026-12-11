"""Registro masivo de ediciones: inserts en bloque, bulk y cancelación.

El registro histórico de N ediciones corría en el hilo GUI con un
`journal_append` (+ CREATE TABLE + set_meta + commit) por fila: 10.000
ediciones tardaban ~15 s (medido) y congelaban QGIS. Estos tests fijan
que el camino en lote (``journal_append_many`` +
``Scenario.edit_attrs_bulk`` + ``register_network_edits``) produce
EXACTAMENTE el mismo journal que el bucle fila a fila, y que cancelar a
mitad no deja journal a medias (rollback completo).
"""
import pytest

from matsimkit import Scenario
from matsimkit.storage import (OperationCancelled, init_gpkg, journal_append,
                               journal_append_many, journal_read)

ENTRIES = [
    ("edit", "link", "l1", {"id": "l1", "capacity": "3600"},
     {"id": "l1", "capacity": "3000"}),
    ("edit", "link", "l1", {"id": "l1", "capacity": "3000"},
     {"id": "l1", "capacity": "3000", "modes": "car,ñ"}),
    ("edit", "node", "n9", None, {"id": "n9", "x": "1", "y": "2"}),
    ("edit", "link", "l2", {"id": "l2"}, None),
]


def _strip(rows):
    return [{k: v for k, v in row.items() if k != "gid"} for row in rows]


def test_journal_append_many_lee_igual_que_journal_append(tmp_path):
    one = init_gpkg(str(tmp_path / "one.gpkg"))
    many = init_gpkg(str(tmp_path / "many.gpkg"))
    try:
        for entry in ENTRIES:
            journal_append(one, *entry)
        assert journal_append_many(many, ENTRIES) == len(ENTRIES)
        one.commit()
        many.commit()
        assert _strip(journal_read(one)) == _strip(journal_read(many))
        assert journal_append_many(many, []) == 0
    finally:
        one.close()
        many.close()


def _write_network(path, count):
    nodes = "\n    ".join(
        f'<node id="n{i}" x="{i}.0" y="0.0"/>' for i in range(count + 1))
    links = "\n    ".join(
        f'<link id="l{i}" from="n{i}" to="n{i + 1}" length="1.0"'
        ' freespeed="10.0" capacity="1000" permlanes="1" modes="car"/>'
        for i in range(count))
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<network>\n  <nodes>\n    " + nodes +
        "\n  </nodes>\n  <links capperiod=\"01:00:00\">\n    " + links +
        "\n  </links>\n</network>\n", encoding="utf-8")


def _load(tmp_path, name, count=4):
    src = tmp_path / name
    src.mkdir()
    _write_network(src / "network.xml", count)
    return Scenario.load(str(src), out_gpkg=str(tmp_path / f"{name}.gpkg"),
                         crs="EPSG:25830")


def _edit_rows(sc):
    return _strip([r for r in journal_read(sc.conn)
                   if r["group_id"] == "edit"])


def test_edit_attrs_bulk_iguala_al_bucle_edit_attr(tmp_path):
    edits = [("l0", "capacity", "2000"), ("l0", "freespeed", "5.0"),
             ("l1", "capacity", "3000"), ("fantasma", "capacity", "1")]
    loop_sc = _load(tmp_path, "loop")
    bulk_sc = _load(tmp_path, "bulk")
    try:
        for entity_id, attr, value in edits:
            loop_sc.edit_attr("network", entity_id, attr, value)
        loop_sc.conn.commit()

        failed = bulk_sc.edit_attrs_bulk("network", edits)
        assert failed == ["fantasma"]

        assert _edit_rows(loop_sc) == _edit_rows(bulk_sc)
        for link_id in ("l0", "l1"):
            assert (loop_sc.docs["network"].links[link_id].node.attrs
                    == bulk_sc.docs["network"].links[link_id].node.attrs)
    finally:
        loop_sc.close()
        bulk_sc.close()


def test_cancelar_el_registro_no_deja_journal_a_medias(tmp_path):
    sc = _load(tmp_path, "cancel", count=2_000)
    gpkg = str(tmp_path / "cancel.gpkg")
    sc.close()
    sc = Scenario.edit_session(gpkg)
    before = journal_read(sc.conn)
    calls = {"n": 0}

    def is_cancelled():
        # 1ª: arranque del registro; 2ª: primer hito del bulk (ítem 1);
        # 3ª: hito de los 512 → corta con 512 ítems ya procesados.
        calls["n"] += 1
        return calls["n"] >= 3

    plan = {"table": "mk_links",
            "edits": [{"link_id": f"l{i}", "attr": "capacity",
                       "value": "2000"} for i in range(2_000)]}
    try:
        with pytest.raises(OperationCancelled) as excinfo:
            sc.register_network_edits(plan, is_cancelled=is_cancelled)
        assert excinfo.value.processed == 512
        assert journal_read(sc.conn) == before
    finally:
        sc.close()

    # Y en disco: ni una fila nueva, ni el capacity tocado.
    sc = Scenario.edit_session(gpkg)
    try:
        assert _strip(journal_read(sc.conn)) == _strip(before)
        assert sc.docs["network"].links["l0"].get("capacity") == "1000"
    finally:
        sc.close()
