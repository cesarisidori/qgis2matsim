"""Sesión de edición sobre un GPKG existente (F5.2: `Scenario.edit_session`).

Cubren el ciclo plugin: import → `edit_session` (parse lazy del network +
replay del journal de red) → `edit_attr` journaliza en el mismo GPKG →
`export --gpkg` aplica las ediciones. Las entradas de otros formatos quedan
diferidas (no se pierden: el export las reaplica), y un GPKG ajeno, sin red
registrada o con la red movida da un error accionable.
"""

import shutil

import pytest

from matsimkit import Scenario
from matsimkit.cli import main
from matsimkit.storage import (get_meta, init_gpkg, journal_append,
                               open_gpkg, set_meta)


def _gpkg(tmp_path, fx) -> str:
    """GPKG de sesión importado desde el fixture mínimo."""
    gpkg = tmp_path / "esc.gpkg"
    sc = Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                       crs="EPSG:2154")
    sc.close()
    return str(gpkg)


def test_edit_session_replay_y_export_aplica(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 0, "deferred": 0, "ignored": []}
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.conn.commit()
    finally:
        sc.close()

    # una segunda sesión ve el replay de la primera y edita ENCIMA
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 1, "deferred": 0, "ignored": []}
        assert sc.docs["network"].links["l1"].get("capacity") == "3000"
        assert sc.edit_attr("network", "l1", "capacity", "3500")
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert 'capacity="3500"' in network
    assert 'capacity="3000"' not in network
    # R2: solo l1 cambió; el resto de links conserva su capacidad
    assert 'id="l2" from="n2" to="n3" length="200.0" freespeed="13.888888888888889" capacity="3600"' in network
    # el resto de atributos del link sobrevive al replay encadenado
    assert 'freespeed="13.888888888888889"' in network


def test_edit_session_defiere_entradas_de_otros_formatos(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    journal_append(conn, "edit", "module", "qsim", None,
                   {"name": "endTime", "value": "31:45:00"})
    conn.commit()
    conn.close()

    sc = Scenario.edit_session(gpkg)
    try:
        # la entrada de config no se toca aquí (su doc no está cargado),
        # pero el export la sigue aplicando
        assert sc.journal_report == {"applied": 0, "deferred": 1, "ignored": []}
        assert "config" not in sc.docs
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert 'value="31:45:00"' in (out / "config.xml").read_text(encoding="utf-8")


def test_edit_session_solo_parsea_el_network(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert list(sc.docs) == ["network"]
        assert sc.gpkg_path == gpkg
        assert sc.conn is not None
    finally:
        sc.close()


def test_edit_session_gpkg_ajeno(tmp_path):
    ajeno = tmp_path / "ajeno.gpkg"
    conn = open_gpkg(str(ajeno)) if ajeno.exists() else None
    if conn is None:  # sqlite crea el archivo al conectar
        import sqlite3

        conn = sqlite3.connect(str(ajeno))
    conn.execute("CREATE TABLE otra (id INTEGER)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="no es un GeoPackage de matsimkit"):
        Scenario.edit_session(str(ajeno))


def test_edit_session_sin_red_registrada(tmp_path):
    gpkg = tmp_path / "vacio.gpkg"
    conn = init_gpkg(str(gpkg))
    set_meta(conn, "scenario:src", "")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="network"):
        Scenario.edit_session(str(gpkg))


def test_edit_session_red_movida_da_error_accionable(tmp_path, fx):
    escenario = tmp_path / "escenario"
    shutil.copytree(fx / "scenario_min", escenario)
    gpkg = tmp_path / "esc.gpkg"
    sc = Scenario.load(str(escenario), out_gpkg=str(gpkg), crs="EPSG:2154")
    sc.close()
    (escenario / "network.xml").unlink()

    with pytest.raises(ValueError, match="reimporta"):
        Scenario.edit_session(str(gpkg))


def test_edit_session_source_y_meta_del_gpkg(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    try:
        assert get_meta(conn, "scenario:src").endswith("scenario_min")
    finally:
        conn.close()
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.src.endswith("scenario_min")
    finally:
        sc.close()


# ------------------------------------------------------------ undo / redo

def test_undo_group_revierte_y_export_vuelve_al_original(tmp_path, fx):
    """edit → undo → export: la reversión es una entrada del journal y el
    network vuelve a byte-idéntico al original (R0 verbatim)."""
    import json

    gpkg = _gpkg(tmp_path, fx)

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 1, "deferred": 0, "ignored": []}
        result = sc.undo_group("edit")
        assert result["reverted"] == 1 and result["skipped"] == []
        # el árbol en vivo quedó revertido
        assert sc.docs["network"].links["l1"].get("capacity") == "3600"
        assert sc.sync_links_table() == 6
        sc.conn.commit()
        row = sc.conn.execute(
            "SELECT capacity FROM mk_links WHERE id='l1'").fetchone()
        assert row[0] == 3600.0
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()
    ej = json.loads((out / "export.json").read_text())
    assert ej["journal"]["applied"] == 2
    assert ej["journal"]["ignored"] == []
    statuses = {e["file"]: e["status"] for e in ej["files"]}
    assert statuses["network.xml"] == "verbatim"


def test_undo_redo_y_export_aplica_de_nuevo(tmp_path, fx):
    import json

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "freespeed", "10.0")
        sc.conn.commit()
        assert sc.undo_group("edit")["reverted"] == 1
        result = sc.redo_group("edit")
        assert result["reapplied"] == 1 and result["skipped"] == []
        assert sc.docs["network"].links["l1"].get("freespeed") == "10.0"
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert 'freespeed="10.0"' in network
    ej = json.loads((out / "export.json").read_text())
    assert ej["journal"]["applied"] == 3  # original + undo + redo


def test_undo_group_revierte_solo_su_grupo(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000", group_id="edit")
        assert sc.edit_attr("network", "l2", "capacity", "3000", group_id="otro")
        sc.conn.commit()
        result = sc.undo_group("edit")
        assert result["reverted"] == 1
        assert sc.docs["network"].links["l1"].get("capacity") == "3600"
        assert sc.docs["network"].links["l2"].get("capacity") == "3000"
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert 'id="l1" from="n1" to="n2"' in network
    assert 'capacity="3000"' in network  # l2 sigue editado


def test_undo_param_creado_lo_elimina(tmp_path, fx):
    """La edición creó un <param>: la reversión lo borra (value=None)."""
    from matsimkit import storage

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(gpkg)
    try:
        assert sc.edit_attr("config", "qsim", "param:mainModeDuration", "00:10:00")
        assert sc.docs["config"].param("qsim", "mainModeDuration") == "00:10:00"
        sc.undo_group("edit")
        assert sc.docs["config"].param("qsim", "mainModeDuration") is None
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    config = (out / "config.xml").read_text(encoding="utf-8")
    assert "mainModeDuration" not in config
    # el resto del config (enriquecido por export) queda intacto
    assert '<param name="endTime" value="30:00:00"/>' in config


def test_undo_redo_recrea_el_param_borrado(tmp_path, fx):
    from matsimkit import storage

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(gpkg)
    try:
        assert sc.edit_attr("config", "qsim", "param:mainModeDuration", "00:10:00")
        sc.undo_group("edit")
        assert sc.docs["config"].param("qsim", "mainModeDuration") is None
        result = sc.redo_group("edit")
        assert result["reapplied"] == 1
        assert sc.docs["config"].param("qsim", "mainModeDuration") == "00:10:00"
        sc.conn.commit()
    finally:
        sc.close()


def test_undo_edit_param_existente(tmp_path, fx):
    """Param YA existente editado: la reversión restaura su valor original."""
    from matsimkit import storage

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(gpkg)
    try:
        assert sc.edit_attr("config", "global", "param:numberOfThreads", "8")
        assert sc.docs["config"].param("global", "numberOfThreads") == "8"
        sc.undo_group("edit")
        assert sc.docs["config"].param("global", "numberOfThreads") == "2"
        sc.conn.commit()
    finally:
        sc.close()


def test_undo_group_sin_conexion_lanza(tmp_path, fx):
    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154")
    try:
        with pytest.raises(ValueError, match="edit_session"):
            sc.undo_group("edit")
        with pytest.raises(ValueError, match="edit_session"):
            sc.redo_group("edit")
    finally:
        sc.close()


def test_undo_con_entrada_obsoleta_la_salta(tmp_path, fx):
    """Una entrada del grupo cuya entidad ya no existe se salta, no aborta."""
    from matsimkit import storage

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        storage.journal_append(sc.conn, "edit", "link", "l-inexistente",
                               {"capacity": "1"}, {"capacity": "2"})
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.conn.commit()
        result = sc.undo_group("edit")
        assert result["reverted"] == 1
        assert [s["entity_id"] for s in result["skipped"]] == ["l-inexistente"]
        sc.conn.commit()
    finally:
        sc.close()


# -------------------------------------------------------------- permlanes

def test_mk_links_expone_permlanes(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(mk_links)")]
        assert "permlanes" in cols
        row = conn.execute(
            "SELECT capacity, permlanes, modes FROM mk_links"
            " WHERE id='l1'").fetchone()
        assert row == (3600.0, 1.0, "car")
    finally:
        conn.close()


def test_edit_session_permlanes_viaja_al_export(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "permlanes", "3")
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert 'permlanes="3"' in network
    assert 'id="l2" from="n2" to="n3" length="200.0" freespeed="13.888888888888889" capacity="3600" modes="car,pt" permlanes="1"' in network


# -------------------------------------------------------------- altas (F5.3)

def test_add_link_exporta_y_conserva_el_resto(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1",
                                  "length": "300.0", "freespeed": "10.0",
                                  "capacity": "1800", "modes": "car,pt"})
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    # el journal guarda el after con sort_keys: los attrs del <link> nuevo
    # salen en orden alfabético
    assert '<link capacity="1800" freespeed="10.0" from="n4" id="l9" ' \
           'length="300.0" modes="car,pt" to="n1"/>' in network
    # R2: los demás links quedan intactos
    assert 'id="l1" from="n1" to="n2" length="200.0" freespeed="13.888888888888889" capacity="3600"' in network


def test_add_node_y_add_link_encadenados_con_replay(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_node("n9", {"x": "900.0", "y": "200.5"})
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n9",
                                  "length": "200.0"})
        sc.conn.commit()
    finally:
        sc.close()

    # una segunda sesión ve el replay de las altas sobre su árbol
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 2, "deferred": 0, "ignored": []}
        assert sc.docs["network"].nodes["n9"].get("x") == "900.0"
        assert sc.docs["network"].links["l9"].get("from") == "n4"
        assert sc.docs["network"].links["l9"].get("to") == "n9"
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert '<node id="n9" x="900.0" y="200.5"/>' in network
    assert '<link from="n4" id="l9" length="200.0" to="n9"/>' in network


def test_undo_group_elimina_la_alta_y_export_vuelve_verbatim(tmp_path, fx):
    """alta → undo → export: el <link> desaparece y el network vuelve a
    byte-idéntico al original (R0 verbatim)."""
    import json

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1",
                                  "length": "300.0"})
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report["applied"] == 1
        result = sc.undo_group("edit")
        assert result["reverted"] == 1 and result["skipped"] == []
        # el árbol en vivo quedó sin el link
        assert "l9" not in sc.docs["network"].links
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()
    ej = json.loads((out / "export.json").read_text())
    assert ej["journal"]["applied"] == 2
    assert ej["journal"]["ignored"] == []
    statuses = {e["file"]: e["status"] for e in ej["files"]}
    assert statuses["network.xml"] == "verbatim"


def test_redo_group_recrea_la_alta(tmp_path, fx):
    import json

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1",
                                  "length": "300.0"})
        sc.conn.commit()
        assert sc.undo_group("edit")["reverted"] == 1
        result = sc.redo_group("edit")
        assert result["reapplied"] == 1 and result["skipped"] == []
        assert sc.docs["network"].links["l9"].get("from") == "n4"
        assert sc.sync_links_table() == 7
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert '<link from="n4" id="l9" length="300.0" to="n1"/>' in network
    ej = json.loads((out / "export.json").read_text())
    assert ej["journal"]["applied"] == 3  # alta + undo + redo


def test_add_rechaza_duplicados_extremos_y_numeros(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert not sc.add_link("l1", {"from_id": "n1", "to_id": "n2"})  # duplicado
        assert not sc.add_link("l9", {"from_id": "nX", "to_id": "n2"})  # from inexistente
        assert not sc.add_link("l9", {"from_id": "n1", "to_id": "nX"})  # to inexistente
        assert not sc.add_link("l9", {"from_id": "n1", "to_id": "n2",
                                      "capacity": "mucho"})  # número inválido
        assert not sc.add_node("n1", {"x": "1", "y": "2"})  # nodo duplicado
        assert not sc.add_node("n9", {"y": "2"})  # x ausente
        assert not sc.add_node("n9", {"x": "a", "y": "2"})  # x no numérica
        # nada viajó al journal ni al árbol
        assert "l9" not in sc.docs["network"].links
        assert "n9" not in sc.docs["network"].nodes
        sc.conn.rollback()
    finally:
        sc.close()


def test_sync_links_table_incluye_la_alta(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1",
                                  "length": "300.0"})
        assert sc.sync_links_table() == 7
        sc.conn.commit()
        row = sc.conn.execute(
            "SELECT from_id, to_id FROM mk_links WHERE id='l9'").fetchone()
        assert row == ("n4", "n1")
    finally:
        sc.close()


def test_replay_ignora_alta_con_extremos_inexistentes(tmp_path, fx):
    """Una alta del journal cuyo from/to ya no está se ignora con motivo,
    nunca aborta el replay."""
    import json

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n1"})
        sc.conn.commit()
    finally:
        sc.close()

    # se apunta manualmente una alta contra un nodo que no existe
    conn = open_gpkg(gpkg)
    from matsimkit.storage import journal_append
    journal_append(conn, "edit", "link", "l8",
                   None, {"id": "l8", "from": "nX", "to": "n1"})
    conn.commit()
    conn.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report["applied"] == 1
        assert "l8" not in sc.docs["network"].links
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    ej = json.loads((out / "export.json").read_text())
    reasons = {i["entity_id"]: i["reason"] for i in ej["journal"]["ignored"]}
    assert reasons["l8"] == "nodo from/to inexistente"


def test_reglas_net_sin_errores_con_la_alta(tmp_path, fx):
    """El escenario con la alta aplicada no agrega errores NET (ids conectados)."""
    from matsimkit.validation import ValidationCtx, run_rules

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_node("n9", {"x": "900.0", "y": "200.5"})
        assert sc.add_link("l9", {"from_id": "n4", "to_id": "n9",
                                  "length": "200.0"})
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154", journal=gpkg)
    try:
        assert "l9" in sc.docs["network"].links
        findings = run_rules(ValidationCtx(sc))
        errs = [f for f in findings
                if f.rule_id.startswith("NET") and f.severity == "error"
                and not f.waived]
        assert errs == [], f"la alta no debió agregar errores NET: {errs}"
    finally:
        sc.close()


def test_edit_session_reporta_entradas_ignoradas(tmp_path, fx):
    """El replay de red ya no descarta entradas en silencio: van a
    ``journal_report['ignored']`` para que el handler avise (F5.4 B3)."""
    gpkg = _gpkg(tmp_path, fx)
    conn = open_gpkg(gpkg)
    journal_append(conn, "edit", "link", "l8", None,
                   {"id": "l8", "from": "nX", "to": "n1"})
    conn.commit()
    conn.close()

    sc = Scenario.edit_session(gpkg)
    try:
        report = sc.journal_report
        assert report["applied"] == 0 and report["deferred"] == 0
        assert [(entry["entity_id"], entry["reason"])
                for entry in report["ignored"]] == [
            ("l8", "nodo from/to inexistente")]
        assert report["ignored"][0]["entity_type"] == "link"
    finally:
        sc.close()
