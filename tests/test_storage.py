"""Storage GeoPackage: esquema C3, SRS (K2), journal, rollback."""
import os
import sqlite3

import pytest

from matsimkit import Scenario, ExportBlocked
from matsimkit import storage


@pytest.fixture
def gpkg_clean(fx, tmp_path):
    path = tmp_path / "escenario.gpkg"
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(path), crs="EPSG:2154")
    yield sc, str(path)
    sc.close()


def test_esquema_c3(gpkg_clean):
    sc, path = gpkg_clean
    conn = sqlite3.connect(path)
    # fid AUTOINCREMENT + id UNIQUE
    pk = conn.execute("PRAGMA table_info(mk_nodes)").fetchall()
    cols = {r[1]: r for r in pk}
    assert cols["fid"][5] == 1  # pk
    assert "AUTOINCREMENT" in conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='mk_nodes'").fetchone()[0]
    idx = conn.execute("PRAGMA index_list(mk_nodes)").fetchall()
    assert any(r[2] == 1 for r in idx)  # índice UNIQUE sobre id
    # counts esperados
    assert conn.execute("SELECT COUNT(*) FROM mk_nodes").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM mk_links").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM mk_facilities").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM mk_stops").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM mk_transit_lines").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM mk_departures").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM mk_persons").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM mk_plans").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM mk_activities").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM mk_legs").fetchone()[0] == 2
    # id duplicado rechazado (después de los counts)
    conn.execute("INSERT INTO mk_nodes(id, x, y) VALUES ('dup', 1.0, 1.0)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO mk_nodes(id, x, y) VALUES ('dup', 2.0, 2.0)")
    conn.close()


def test_srs_k2_registrado(gpkg_clean):
    sc, path = gpkg_clean
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT srs_id, organization, organization_coordsys_id "
                        "FROM gpkg_spatial_ref_sys WHERE srs_id=2154").fetchall()
    assert rows == [(2154, "EPSG", 2154)]
    gc = dict(conn.execute("SELECT table_name, srs_id FROM gpkg_geometry_columns").fetchall())
    assert gc["mk_nodes"] == 2154 and gc["mk_links"] == 2154
    contents = dict(conn.execute("SELECT table_name, srs_id FROM gpkg_contents").fetchall())
    assert contents["mk_nodes"] == 2154
    # blob GPKG header: magic GP, srs_id little-endian en offset 4
    blob = conn.execute("SELECT geom FROM mk_nodes WHERE id='n1'").fetchone()[0]
    assert blob[:2] == b"GP"
    import struct

    assert struct.unpack("<i", blob[4:8])[0] == 2154
    # geometrías sin reproyectar: x del nodo dentro del WKB (orden, tipo, x)
    wkb_x = struct.unpack("<d", blob[8 + 5 : 8 + 5 + 8])[0]
    assert abs(wkb_x - 100.0) < 1e-9
    conn.close()


def test_sin_crs_confirmado_sin_capas_espaciales_y_export_bloqueado(fx, tmp_path):
    path = tmp_path / "sin_crs.gpkg"
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(path))  # sin --crs
    conn = sqlite3.connect(str(path))
    assert conn.execute("SELECT COUNT(*) FROM gpkg_geometry_columns").fetchone()[0] == 0
    conn.close()
    with pytest.raises(ExportBlocked):
        sc.export(str(tmp_path / "out"))


def test_journal_y_rollback(gpkg_clean):
    sc, path = gpkg_clean
    # edición con journal
    assert sc.edit_attr("network", "l1", "length", "999.0")
    sc.conn.commit()
    rows = sc.conn.execute("SELECT entity_type, entity_id, before_json, after_json "
                           "FROM mk_journal").fetchall()
    assert len(rows) == 1
    et, eid, before, after = rows[0]
    assert et == "link" and eid == "l1"
    import json as _j

    assert _j.loads(before)["length"] == "200.0"
    assert _j.loads(after)["length"] == "999.0"
    # rollback de una operación fallida revierte la DB (la memoria mutada se
    # descarta con la sesión; el undo real repite el journal, C9/F2)
    sc.conn.execute("UPDATE mk_links SET length=555.0 WHERE id='l1'")
    sc.conn.commit()
    with pytest.raises(RuntimeError):
        with storage.transactional(sc.conn):
            sc.conn.execute("UPDATE mk_links SET length=0.0 WHERE id='l1'")
            raise RuntimeError("boom")
    assert sc.conn.execute("SELECT length FROM mk_links WHERE id='l1'").fetchone()[0] == 555.0
    sc.conn.commit()
    assert sc.conn.execute("SELECT COUNT(*) FROM mk_journal").fetchone()[0] == 1


def test_findings_persistidos(gpkg_clean):
    sc, path = gpkg_clean
    storage.upsert_finding(sc.conn, "NET-005", "warn", "link", "l1",
                           "length fuera de rango", waived=True,
                           justification="carril corto autorizado")
    sc.conn.commit()
    row = sc.conn.execute("SELECT waived, justification FROM mk_findings "
                          "WHERE rule_id='NET-005'").fetchone()
    assert row == (1, "carril corto autorizado")


def test_meta_sha256(gpkg_clean):
    sc, path = gpkg_clean
    row = sc.conn.execute("SELECT value FROM mk_scenario_meta WHERE "
                          "key='file:network.xml:sha256'").fetchone()
    assert row and len(row[0]) == 64
