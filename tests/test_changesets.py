"""Changesets del journal (Hito 3.3), puros sobre un GPKG de sesión.

Cubren `changeset_logic`: guardar/listar variantes, activar (reemplazo del
journal conservando orden y ``group_id``), diff de efecto neto y la
invariante de undo/redo tras activar. Sin QGIS ni Qt: se usa el GPKG real de
matsimkit (`storage.init_gpkg`) y `Scenario.edit_session` para el replay.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import Scenario, storage  # noqa: E402
from qgis2matsim import changeset_logic  # noqa: E402


def _append(conn, group, etype, eid, before, after):
    storage.journal_append(conn, group, etype, eid, before, after)


@pytest.fixture
def gpkg(tmp_path):
    """GPKG de sesión vacío (mk_journal sin entradas)."""
    path = tmp_path / "sesion.gpkg"
    conn = storage.init_gpkg(str(path))
    yield str(path), conn
    conn.close()


@pytest.fixture
def session(fx, tmp_path):
    """Sesión de edición real sobre scenario_min, ya cargada en el GPKG."""
    path = tmp_path / "edicion.gpkg"
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(path),
                       crs="EPSG:2154")
    sc.close()
    sc = Scenario.edit_session(str(path))
    yield str(path), sc
    sc.close()


# ------------------------------------------------------ guardar / listar

def test_save_copia_el_journal_y_list_lo_muestra(gpkg):
    path, conn = gpkg
    _append(conn, "g1", "link", "l1", {"id": "l1", "capacity": "1"},
            {"id": "l1", "capacity": "2"})
    conn.commit()

    info = changeset_logic.save_changeset(path, "base")
    assert info["name"] == "base"
    assert info["entries"] == 1
    assert info["replaced"] is False
    assert info["active"] is False

    listed = changeset_logic.list_changesets(path)
    assert [(row["name"], row["entries"], row["active"]) for row in listed] == [
        ("base", 1, False)]


def test_save_no_toca_el_journal_activo(gpkg):
    path, conn = gpkg
    _append(conn, "g1", "link", "l1", None, {"id": "l1"})
    conn.commit()
    before = conn.execute(
        "SELECT group_id, entity_type, entity_id, before_json, after_json"
        " FROM mk_journal ORDER BY gid").fetchall()

    changeset_logic.save_changeset(path, "base")

    after = conn.execute(
        "SELECT group_id, entity_type, entity_id, before_json, after_json"
        " FROM mk_journal ORDER BY gid").fetchall()
    assert after == before


def test_save_duplicado_exige_overwrite(gpkg):
    path, conn = gpkg
    _append(conn, "g1", "link", "l1", None, {"id": "l1"})
    conn.commit()
    changeset_logic.save_changeset(path, "base")

    with pytest.raises(changeset_logic.ChangesetError, match="overwrite=True"):
        changeset_logic.save_changeset(path, "base")

    _append(conn, "g2", "link", "l2", None, {"id": "l2"})
    conn.commit()
    info = changeset_logic.save_changeset(path, "base", overwrite=True)
    assert info == {"name": "base", "entries": 2, "replaced": True,
                    "active": False}
    assert conn.execute(
        "SELECT COUNT(*) FROM mk_changeset_entries").fetchone()[0] == 2


def test_nombre_vacio_es_error(gpkg):
    path, _conn = gpkg
    with pytest.raises(changeset_logic.ChangesetError, match="vacío"):
        changeset_logic.save_changeset(path, "   ")


# ------------------------------------------------------------ activar

def test_activate_reemplaza_el_journal_conservando_orden_y_grupos(gpkg):
    path, conn = gpkg
    _append(conn, "gA", "link", "l1", {"id": "l1", "x": "1"},
            {"id": "l1", "x": "2"})
    conn.commit()
    changeset_logic.save_changeset(path, "A")
    _append(conn, "gB", "link", "l2", None, {"id": "l2"})
    conn.commit()
    changeset_logic.save_changeset(path, "B")
    _append(conn, "gC", "node", "n9", None, {"id": "n9", "x": "1", "y": "1"})
    conn.commit()

    result = changeset_logic.activate_changeset(path, "A")
    assert result == {"name": "A", "entries": 1, "previous": None}

    rows = conn.execute(
        "SELECT group_id, entity_type, entity_id, before_json, after_json"
        " FROM mk_journal ORDER BY gid").fetchall()
    assert rows == [("gA", "link", "l1", '{"id": "l1", "x": "1"}',
                     '{"id": "l1", "x": "2"}')]
    assert storage.get_meta(conn, changeset_logic.ACTIVE_META_KEY) == "A"
    assert [row["name"] for row in changeset_logic.list_changesets(path)
            if row["active"]] == ["A"]

    result = changeset_logic.activate_changeset(path, "B")
    assert result["previous"] == "A"
    assert [row[0] for row in conn.execute(
        "SELECT group_id FROM mk_journal ORDER BY gid")] == ["gA", "gB"]


def test_activate_desconocido_no_toca_el_journal(gpkg):
    path, conn = gpkg
    _append(conn, "gA", "link", "l1", None, {"id": "l1"})
    conn.commit()
    changeset_logic.save_changeset(path, "A")

    with pytest.raises(changeset_logic.ChangesetError, match="'nope'"):
        changeset_logic.activate_changeset(path, "nope")
    assert conn.execute("SELECT COUNT(*) FROM mk_journal").fetchone()[0] == 1


# -------------------------------------------------------------- diff

def test_diff_detecta_solo_en_b_y_modificados(gpkg):
    path, conn = gpkg
    _append(conn, "g1", "link", "l1", {"id": "l1", "capacity": "1"},
            {"id": "l1", "capacity": "2"})
    conn.commit()
    changeset_logic.save_changeset(path, "A")
    _append(conn, "g2", "link", "l2", None, {"id": "l2"})
    _append(conn, "g3", "link", "l1", {"id": "l1", "capacity": "2"},
            {"id": "l1", "capacity": "3"})
    conn.commit()
    changeset_logic.save_changeset(path, "B")

    diff = changeset_logic.diff_changesets(path, "A", "B")
    assert [row["kind"] for row in diff] == ["modified", "only_in_b"]
    modified, only_b = diff
    assert (modified["entity_type"], modified["entity_id"],
            modified["param"]) == ("link", "l1", None)
    assert modified["changes"] == {
        "capacity": {"a": "2", "b": "3"}}
    assert modified["a"] == {"id": "l1", "capacity": "2"}
    assert modified["b"] == {"id": "l1", "capacity": "3"}
    assert (only_b["entity_type"], only_b["entity_id"]) == ("link", "l2")
    assert only_b["b"] == {"id": "l2"}

    assert changeset_logic.diff_changesets(path, "A", "A") == []


def test_diff_separa_los_params_de_un_modulo(gpkg):
    path, conn = gpkg
    _append(conn, "g1", "module", "qsim",
            {"name": "endTime", "value": "30:00:00"},
            {"name": "endTime", "value": "25:00:00"})
    conn.commit()
    changeset_logic.save_changeset(path, "A")
    _append(conn, "g2", "module", "qsim", {"name": "endTime", "value": "25:00:00"},
            {"name": "endTime", "value": "20:00:00"})
    conn.commit()
    changeset_logic.save_changeset(path, "B")

    (row,) = changeset_logic.diff_changesets(path, "A", "B")
    assert (row["entity_type"], row["entity_id"], row["param"]) == (
        "module", "qsim", "endTime")
    assert row["kind"] == "modified"
    assert row["changes"] == {
        "value": {"a": "25:00:00", "b": "20:00:00"}}


def test_diff_de_variante_inexistente_lanza(gpkg):
    path, _conn = gpkg
    changeset_logic.save_changeset(path, "A")
    with pytest.raises(changeset_logic.ChangesetError, match="'B'"):
        changeset_logic.diff_changesets(path, "A", "B")


# ------------------------------------- invariantes del journal (undo/redo)

def test_activate_conserva_undo_y_redo_del_journal_activo(session):
    path, sc = session
    assert sc.edit_attr("network", "l1", "capacity", "1000", group_id="gA")
    changeset_logic.save_changeset(sc.conn, "A")
    assert sc.edit_attr("network", "l1", "capacity", "2000", group_id="gB")
    changeset_logic.save_changeset(sc.conn, "B")
    # Edición sin guardar: no debe sobrevivir a la activación.
    assert sc.edit_attr("network", "l1", "capacity", "3000", group_id="gC")

    changeset_logic.activate_changeset(sc.conn, "A")
    sc.close()

    sc = Scenario.edit_session(path)
    try:
        assert sc.docs["network"].links["l1"].get("capacity") == "1000"
        # El group_id del snapshot sigue siendo deshacible y rehacible: el
        # reemplazo no rompe la semántica de undo/redo del journal.
        assert sc.undo_group("gA") == {"reverted": 1, "skipped": []}
        assert sc.docs["network"].links["l1"].get("capacity") == "3600"
        assert sc.redo_group("gA") == {"reapplied": 1, "skipped": []}
        assert sc.docs["network"].links["l1"].get("capacity") == "1000"
    finally:
        sc.close()


# ------------------------------------------------------------ validación

def test_gpkg_inexistente_y_sin_journal(tmp_path):
    with pytest.raises(FileNotFoundError):
        changeset_logic.list_changesets(str(tmp_path / "nope.gpkg"))

    other = tmp_path / "otro.gpkg"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE otra(x)")
    conn.commit()
    conn.close()
    with pytest.raises(changeset_logic.ChangesetError, match="mk_journal"):
        changeset_logic.save_changeset(str(other), "A")
