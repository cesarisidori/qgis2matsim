"""Changesets (Oleada 3): guardar/listar/activar/comparar y replay de sesión.

La API pura no necesita PyQGIS; el replay usa el `Scenario.edit_session` real
sobre el fixture `scenario_min`.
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
from qgis2matsim import changesets_actions  # noqa: E402

SCENARIO = REPO / "tests" / "fixtures" / "scenario_min"


@pytest.fixture
def journal_gpkg(tmp_path):
    path = tmp_path / "sesion.gpkg"
    conn = storage.init_gpkg(str(path))
    storage.journal_append(conn, "g1", "link", "l1",
                           {"id": "l1", "capacity": "1"},
                           {"id": "l1", "capacity": "2"})
    conn.commit()
    conn.close()
    return str(path)


def test_guardar_listar_y_activar_variantes(journal_gpkg):
    info = changesets_actions.save_variant(journal_gpkg, "base")
    assert info["name"] == "base" and info["entries"] == 1

    conn = sqlite3.connect(journal_gpkg)
    try:
        storage.journal_append(conn, "g2", "link", "l2", None,
                               {"id": "l2", "capacity": "9"})
        conn.commit()
    finally:
        conn.close()
    changesets_actions.save_variant(journal_gpkg, "alt")

    listed = changesets_actions.list_variants(journal_gpkg)
    assert [row["name"] for row in listed] == ["alt", "base"]

    result = changesets_actions.activate_variant(journal_gpkg, "base")
    assert result["name"] == "base" and result["entries"] == 1
    assert changesets_actions.list_variants(journal_gpkg)[0]["active"] is False
    active = [row for row in changesets_actions.list_variants(journal_gpkg)
              if row["active"]]
    assert [row["name"] for row in active] == ["base"]


def test_diff_y_formato_de_tabla(journal_gpkg):
    changesets_actions.save_variant(journal_gpkg, "base")
    conn = sqlite3.connect(journal_gpkg)
    try:
        storage.journal_append(conn, "g1", "link", "l1",
                               {"id": "l1", "capacity": "2"},
                               {"id": "l1", "capacity": "3"})
        storage.journal_append(conn, "g2", "link", "l2", None,
                               {"id": "l2", "capacity": "9"})
        conn.commit()
    finally:
        conn.close()
    changesets_actions.save_variant(journal_gpkg, "alt")

    rows = changesets_actions.diff_variants(journal_gpkg, "base", "alt")
    kinds = {(row["entity_type"], row["entity_id"], row["kind"])
             for row in rows}
    assert ("link", "l1", "modified") in kinds
    assert ("link", "l2", "only_in_b") in kinds

    display = changesets_actions.format_diff_rows(rows)
    l1 = next(row for row in display if row["entity_id"] == "l1")
    assert l1["attr"] == "capacity"
    assert l1["a"] == "2" and l1["b"] == "3"


def test_replay_activated_changeset_reescribe_tablas(tmp_path):
    path = tmp_path / "scenario.gpkg"
    scenario = Scenario.load(str(SCENARIO), out_gpkg=str(path),
                             crs="EPSG:2154")
    scenario.close()

    counts = changesets_actions.replay_activated_changeset(str(path))
    assert counts["links"] > 0
    assert counts["nodes"] > 0
