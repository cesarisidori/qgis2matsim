"""Journal completo de facilities (F5.2, Camino 2).

Altas/bajas/movimiento de ``<facility>`` journalizados (antes: solo edición
de atributos vía ``edit_attr``). Fijan:
- el journal registra las 3 operaciones con before/after exactos;
- `undo_group` restaura el XML byte-idéntico (R0), incluidos los hijos
  ``<activity>`` de una facility borrada;
- `replay_journal` (vía ``export --gpkg`` del CLI) aplica las entradas sobre
  un escenario recién cargado (altas, bajas, movimientos);
- `register_network_edits` con ``table='mk_facilities'`` tiene la misma
  semántica de transacción que la rama de red (un commit, rollback completo
  ante fallo);
- `sync_facilities_table` deja la tabla EXACTAMENTE igual al árbol.
"""
from matsimkit import Scenario
from matsimkit.cli import main
from matsimkit.storage import journal_read, open_gpkg


def _gpkg(tmp_path, fx, name="fac.gpkg") -> str:
    gpkg = tmp_path / name
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                       crs="EPSG:2154")
    sc.close()
    return str(gpkg)


def _facility_entries(sc, group_id="edit"):
    return [r for r in journal_read(sc.conn) if r["group_id"] == group_id
            and r["entity_type"] == "facility"]


def test_add_facility_journaliza_y_export_incluye(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    out0 = tmp_path / "out0"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out0)]) == 0

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_facility("fnew", {"x": "101.5", "y": "202.5",
                                        "linkId": "l1"})
        entries = _facility_entries(sc)
        assert [(e["before"], e["after"]) for e in entries] == \
            [(None, {"id": "fnew", "x": "101.5", "y": "202.5",
                     "linkId": "l1"})]
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    facilities = (out / "facilities.xml").read_text(encoding="utf-8")
    # el journal serializa los attrs con sort_keys: el orden del XML
    # recreado es alfabético (linkId antes que x/y)
    assert ('<facility id="fnew" linkId="l1" x="101.5" y="202.5"/>' in
            facilities)


def test_delete_facility_y_undo_restaura_byte_idéntico(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    out0 = tmp_path / "out0"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out0)]) == 0
    before_bytes = (out0 / "facilities.xml").read_bytes()

    sc = Scenario.edit_session(gpkg)
    try:
        fac_doc = sc.docs.get("facilities")
        # el fixture trae facilities con <activity> hijos: la baja los guarda
        target = next(e for e in fac_doc.facilities
                      if e.node.find("activity") is not None)
        fid = target.id
        assert sc.delete_facility(fid)
        assert sc._facility_by_id(fac_doc, fid) is None
        entries = _facility_entries(sc)
        assert len(entries) == 1 and entries[0]["after"] is None
        result = sc.undo_group("edit")
        assert result["reverted"] == 1 and result["skipped"] == []
        restored = sc._facility_by_id(fac_doc, fid)
        assert restored is not None
        assert restored.node.find("activity") is not None
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "facilities.xml").read_bytes() == before_bytes


def test_move_facility_conserva_linkId_y_undo_byte_idéntico(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    out0 = tmp_path / "out0"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out0)]) == 0
    before_bytes = (out0 / "facilities.xml").read_bytes()

    sc = Scenario.edit_session(gpkg)
    try:
        fac_doc = sc.docs.get("facilities")
        target = fac_doc.facilities[0]
        original_link = target.node.get("linkId")
        assert sc.move_facility(target.id, "111.0", "222.0")
        assert target.node.get("x") == "111.0"
        assert target.node.get("y") == "222.0"
        assert target.node.get("linkId") == original_link
        # no-op: mismos valores → sin entrada
        assert sc.move_facility(target.id, "111.0", "222.0") is True
        assert len(_facility_entries(sc)) == 1
        assert sc.undo_group("edit")["reverted"] == 1
        assert target.node.get("x") != "111.0"
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "facilities.xml").read_bytes() == before_bytes


def test_register_facility_edits_altas_movimientos_y_bajas(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    out0 = tmp_path / "out0"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out0)]) == 0
    before_bytes = (out0 / "facilities.xml").read_bytes()

    sc = Scenario.edit_session(gpkg)
    try:
        fac_doc = sc.docs.get("facilities")
        existing = fac_doc.facilities[0].id
        result = sc.register_network_edits({
            "table": "mk_facilities",
            "creates": [{"facility_id": "fnuevo",
                         "attrs": {"x": "5.0", "y": "6.0", "linkId": "l1"}}],
            "edits": [],
            "facility_moves": [{"fid": 1, "facility_id": existing,
                                "x": "77.0", "y": "88.0"}],
            "deletes": [{"facility_id": existing}],
        })
        assert result == {"failed": [], "node_altas": [], "processed": 3}
        ids = {entity.id for entity in fac_doc.facilities}
        assert "fnuevo" in ids and existing not in ids
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    facilities = (out / "facilities.xml").read_text(encoding="utf-8")
    assert 'id="fnuevo"' in facilities
    assert f'id="{existing}"' not in facilities
    # undo del grupo "edit" vuelve al original byte-idéntico
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.undo_group("edit")
        assert result["reverted"] == 3 and result["skipped"] == []
    finally:
        sc.close()
    out1 = tmp_path / "out1"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out1)]) == 0
    assert (out1 / "facilities.xml").read_bytes() == before_bytes


def test_register_facility_edits_dos_rondas_sobre_facility_nueva(tmp_path, fx):
    """Regresión del hallazgo en vivo (02588c4): una SEGUNDA ronda que
    toca una facility que SOLO existe en el journal (alta de la ronda 1)
    debe registrar, no fallar con «no existe en el escenario» — el doc de
    facilities en `edit_session` está sin replay (diferido al export), así
    que la rama de registro lo reaplica al empezar."""
    gpkg = _gpkg(tmp_path, fx)
    out0 = tmp_path / "out0"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out0)]) == 0
    original = (out0 / "facilities.xml").read_bytes()

    # ronda 1: alta de f_new
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.register_network_edits({
            "table": "mk_facilities",
            "creates": [{"facility_id": "f_new",
                         "attrs": {"x": "5.0", "y": "6.0", "linkId": "l1"}}],
        })
        assert result == {"failed": [], "node_altas": [], "processed": 1}
    finally:
        sc.close()

    # ronda 2 (sesión REABIERTA): edición y baja de f_new
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.register_network_edits({
            "table": "mk_facilities",
            "edits": [{"facility_id": "f_new", "attr": "capacity",
                       "value": "7"}],
            "deletes": [{"facility_id": "f_new"}],
        })
        assert result == {"failed": [], "node_altas": [], "processed": 2}
        ids = {entity.id for entity in sc.docs["facilities"].facilities}
        assert "f_new" not in ids
    finally:
        sc.close()

    # undo de TODO el journal: vuelve al original byte-idéntico (R0)
    sc = Scenario.edit_session(gpkg)
    try:
        reverted = sc.undo_group("edit")
        assert reverted["reverted"] == 3 and reverted["skipped"] == []
    finally:
        sc.close()
    out1 = tmp_path / "out1"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out1)]) == 0
    assert (out1 / "facilities.xml").read_bytes() == original


def test_register_facility_edits_fallo_revierte_todo(tmp_path, fx):
    """Un alta inválida aborta el lote COMPLETO: nada queda journalizado."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        pre_max = sc.conn.execute(
            "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
        result = sc.register_network_edits({
            "table": "mk_facilities",
            "creates": [{"facility_id": "ok1",
                         "attrs": {"x": "1.0", "y": "2.0"}}],
            "deletes": [{"facility_id": "no-existe"}],
        })
        assert len(result["failed"]) == 1 and result["processed"] == 2
        rows = sc.conn.execute(
            "SELECT COUNT(*) FROM mk_journal WHERE gid > ?",
            (pre_max,)).fetchone()[0]
        assert rows == 0  # nada a medias: ni el alta ni el journal
        # el árbol en MEMORIA conserva la alta (el rollback es del GPKG):
        # el llamante cierra y reabre la sesión (lo hace el plugin).
        assert sc._facility_by_id(sc.docs.get("facilities"), "ok1") \
            is not None
        sc.conn.execute("SELECT 1")  # sesión aún usable para cerrar
    finally:
        sc.close()


def test_replay_journal_aplica_facilities_sobre_carga_fresca(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        existing = sc.docs["facilities"].facilities[0].id
        sc.add_facility("frp", {"x": "10.0", "y": "20.0"})
        sc.delete_facility(existing)
        sc.move_facility("frp", "30.0", "40.0")
    finally:
        sc.close()

    sc = Scenario.load(str(fx / "scenario_min"),
                       out_gpkg=str(tmp_path / "otra.gpkg"), crs="EPSG:2154")
    try:
        # replay manual del MISMO journal sobre una carga fresca
        conn = open_gpkg(gpkg)
        report = sc.replay_journal(conn)
        conn.close()
        ids = {entity.id for entity in sc.docs["facilities"].facilities}
        assert existing not in ids and "frp" in ids
        new = sc._facility_by_id(sc.docs["facilities"], "frp")
        assert new.node.get("x") == "30.0" and new.node.get("y") == "40.0"
        assert report["ignored"] == []
    finally:
        sc.close()


def test_sync_facilities_table_iguala_al_arbol(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        fac_doc = sc.docs.get("facilities")
        target = next(e for e in fac_doc.facilities
                      if e.node.get("linkId"))
        sc.add_facility("fsync", {"x": "1.0", "y": "2.0", "linkId": "l1"})
        sc.delete_facility(target.id)
        assert sc.sync_facilities_table() == len(fac_doc.facilities)
        rows = {row[0]: (row[1], row[2])
                for row in sc.conn.execute(
                    "SELECT id, x, y FROM mk_facilities").fetchall()}
        assert set(rows) == {entity.id for entity in fac_doc.facilities}
        assert rows["fsync"] == (1.0, 2.0)
        assert target.id not in rows
        links = sc.conn.execute(
            "SELECT COUNT(*) FROM mk_facility_links WHERE facility_id=?",
            (target.id,)).fetchone()[0]
        assert links == 0
    finally:
        sc.close()


def test_add_facility_rechaza_duplicado_y_sin_coords(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        existing = sc.docs["facilities"].facilities[0].id
        assert sc.add_facility(existing, {"x": "1.0", "y": "2.0"}) is False
        assert sc.add_facility("fx", {"x": "1.0"}) is False
        assert sc.add_facility("fx", {"x": "x", "y": "2"}) is False
        assert len(_facility_entries(sc)) == 0
    finally:
        sc.close()
