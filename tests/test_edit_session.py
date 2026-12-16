"""Sesión de edición sobre un GPKG existente (F5.2: `Scenario.edit_session`).

Cubren el ciclo plugin: import → `edit_session` (parse lazy del network +
replay del journal de red) → `edit_attr` journaliza en el mismo GPKG →
`export --gpkg` aplica las ediciones. Las entradas de otros formatos quedan
diferidas (no se pierden: el export las reaplica), y un GPKG ajeno, sin red
registrada o con la red movida da un error accionable.
"""

import json
import math
import shutil

import pytest

from matsimkit import Scenario
from matsimkit.cli import main
from matsimkit.storage import (get_meta, init_gpkg, journal_append,
                               journal_read, open_gpkg, set_meta)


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
        # network SIEMPRE; facilities para el journal de facilities (F5.2
        # Camino 2). population/transit/config siguen sin parsear.
        assert list(sc.docs) == ["network", "facilities"]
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


# ------------------------------------------------- bajas de nodos (F5.4)

def test_delete_node_huerfano_lo_quita_del_export(tmp_path, fx):
    """Un nodo sin links incidentes se borra y desaparece del network."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.delete_node("nX") is False  # inexistente: no escribe
        assert sc.delete_link("l3") and sc.delete_link("l3r")
        assert sc.delete_node("n4") is True
        assert "n4" not in sc.docs["network"].nodes
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    assert '<node id="n4"' not in network
    assert '<link id="l3"' not in network


def test_delete_node_con_links_incidentes_se_rechaza(tmp_path, fx):
    """Sin cascade se rechaza con ValueError accionable y NADA se borra."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        with pytest.raises(ValueError, match="cascade_links") as info:
            sc.delete_node("n4")
        message = str(info.value)
        assert "2 link(s)" in message and "l3" in message and "l3r" in message
        # el árbol y el journal quedan intactos
        assert "n4" in sc.docs["network"].nodes
        assert "l3" in sc.docs["network"].links
        assert "l3r" in sc.docs["network"].links
        assert sc.conn.execute(
            "SELECT COUNT(*) FROM mk_journal").fetchone()[0] == 0
    finally:
        sc.close()


def test_delete_node_cascada_undo_byte_identico_y_redo(tmp_path, fx):
    """cascade_links borra links+nodo; undo restaura R0 y redo los vuelve a quitar."""
    import json

    original = (fx / "scenario_min" / "network.xml").read_bytes()
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.delete_node("n4", cascade_links=True) is True
        network = sc.docs["network"]
        assert "n4" not in network.nodes
        assert "l3" not in network.links and "l3r" not in network.links
        sc.conn.commit()
    finally:
        sc.close()

    out_del = tmp_path / "out_del"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out_del)]) == 0
    deleted = (out_del / "network.xml").read_text(encoding="utf-8")
    assert '<node id="n4"' not in deleted
    assert '<link id="l3"' not in deleted and '<link id="l3r"' not in deleted
    exported = Scenario.load(str(out_del), crs="EPSG:2154")
    try:
        from matsimkit.validation import ValidationCtx, run_rules
        findings = run_rules(ValidationCtx(exported))
        errors = [f for f in findings
                  if f.rule_id.startswith("NET") and f.severity == "error"
                  and not f.waived]
        assert errors == [], f"el borrado en cascada dejó la red inválida: {errors}"
    finally:
        exported.close()
    payload = json.loads((out_del / "export.json").read_text())
    statuses = {entry["file"]: entry["status"] for entry in payload["files"]}
    assert statuses["network.xml"] == "reserialized"

    # undo: los links se re-crean DESPUÉS del nodo (replay inverso) y el XML
    # vuelve a ser byte-idéntico al original.
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report["applied"] == 3
        result = sc.undo_group("edit")
        assert result["reverted"] == 3 and result["skipped"] == []
        assert "n4" in sc.docs["network"].nodes
        assert "l3" in sc.docs["network"].links
        assert "l3r" in sc.docs["network"].links
        sc.conn.commit()
    finally:
        sc.close()

    out_undo = tmp_path / "out_undo"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out_undo)]) == 0
    assert (out_undo / "network.xml").read_bytes() == original
    payload = json.loads((out_undo / "export.json").read_text())
    statuses = {entry["file"]: entry["status"] for entry in payload["files"]}
    assert statuses["network.xml"] == "verbatim"

    # redo: las bajas (after=None) se reaplican, no se saltan.
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.redo_group("edit")
        assert result["reapplied"] == 3 and result["skipped"] == []
        assert "n4" not in sc.docs["network"].nodes
        assert "l3" not in sc.docs["network"].links
        sc.conn.commit()
    finally:
        sc.close()

    out_redo = tmp_path / "out_redo"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out_redo)]) == 0
    redone = (out_redo / "network.xml").read_text(encoding="utf-8")
    assert '<node id="n4"' not in redone
    assert '<link id="l3"' not in redone and '<link id="l3r"' not in redone


# ------------------------------------- normalización explícita (1.2, streaming)

def test_export_enrich_no_parsea_ni_muta_la_poblacion_no_editada(tmp_path, fx,
                                                                monkeypatch):
    """enrich=True no toca population.xml: verbatim y sin ET.parse (sin OOM)."""
    import xml.etree.ElementTree as ET

    from matsimkit.io.xmlmini import parse_file

    src = tmp_path / "escenario"
    shutil.copytree(fx / "scenario_min", src)
    persons = []
    for index in range(1500):
        persons.append(
            f'  <person id="p{index}">\n'
            f'    <plan selected="yes">\n'
            f'      <activity type="home" end_time="undefined" link="l1"/>\n'
            f'      <leg mode="car" dep_time="08:15:00"/>\n'
            f'      <activity type="work" max_dur="undefined" link="l3"/>\n'
            f'    </plan>\n'
            f'  </person>')
    population = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM '
        '"http://www.matsim.org/files/dtd/population_v6.dtd">\n'
        '<population>\n' + "\n".join(persons) + '\n</population>\n')
    (src / "population.xml").write_text(population, encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise AssertionError(
            "el export no debe usar xml.etree.ElementTree.parse")

    monkeypatch.setattr(ET, "parse", boom)

    sc = Scenario.load(str(src), crs="EPSG:2154")
    try:
        payload = sc.export(str(tmp_path / "out"), enrich=True)
    finally:
        sc.close()
    entry = next(e for e in payload["files"] if e["file"] == "population.xml")
    assert entry["status"] == "verbatim"
    assert (tmp_path / "out" / "population.xml").read_bytes() == (
        src / "population.xml").read_bytes()
    # el XML sigue siendo parseable y conserva DOCTYPE/raíz
    tree = parse_file(str(tmp_path / "out" / "population.xml"))
    assert tree.doctype_sysid.endswith("population_v6.dtd")
    assert tree.root_elem.tag == "population"
    assert len(list(tree.root_elem.find_all("person"))) == 1500


def test_normalize_population_times_streaming_v5_y_typical_duration_real(
        tmp_path, monkeypatch):
    """La utilidad soporta <act> v5, conserva DOCTYPE y lee el config real."""
    import xml.etree.ElementTree as ET

    from matsimkit.session import normalize_population_times

    def boom(*_args, **_kwargs):
        raise AssertionError("la utilidad debe iterar en streaming, no ET.parse")

    monkeypatch.setattr(ET, "parse", boom)

    population = tmp_path / "population.xml"
    population.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM '
        '"http://www.matsim.org/files/dtd/population_v5.dtd">\n'
        '<population desc="v5">\n'
        '  <person id="p1">\n'
        '    <plan selected="yes">\n'
        '      <act type="home" x="1" y="2" link="l1"/>\n'
        '      <leg mode="car"/>\n'
        '      <act type="work" x="3" y="4" link="l2" max_dur="undefined"/>\n'
        '    </plan>\n'
        '  </person>\n'
        '</population>\n', encoding="utf-8")
    config = tmp_path / "config.xml"
    config.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n'
        '  <module name="scoring">\n'
        '    <parameterset type="scoringParameters">\n'
        '      <parameterset type="activityParams">\n'
        '        <param name="activityType" value="home"/>\n'
        '        <param name="typicalDuration" value="06:30:00"/>\n'
        '      </parameterset>\n'
        '    </parameterset>\n'
        '  </module>\n'
        '</config>\n', encoding="utf-8")

    out = tmp_path / "population_clean.xml"
    changed, notes = normalize_population_times(
        str(population), str(out), config_path=str(config))

    assert changed is True and notes
    content = out.read_text(encoding="utf-8")
    assert "undefined" not in content
    # el elemento v5 <act> se conserva y la duración viene del config (no del
    # hardcode histórico 43200/28800)
    assert "<act " in content and "<activity " not in content
    assert 'max_dur="06:30:00"' in content
    assert content.startswith(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM '
        '"http://www.matsim.org/files/dtd/population_v5.dtd">')


def test_normalize_population_times_in_situ_conserva_la_cabecera(tmp_path, fx):
    """El envoltorio del plugin reescribe en sitio sin perder el DOCTYPE."""
    from matsimkit.session import _normalize_population_times

    target = tmp_path / "population.xml"
    shutil.copyfile(fx / "population_v5.xml", target)

    changed, notes = _normalize_population_times(str(target))

    assert changed is True and notes
    content = target.read_text(encoding="utf-8")
    assert "undefined" not in content
    assert "<act " in content
    assert ('<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v5.dtd">') in content


def test_normalize_no_reescribe_si_no_cambia_y_conserva_attributes(tmp_path):
    """Sin cambios: dst byte-idéntico (y el origen in situ ni se toca)."""
    from matsimkit.session import (_normalize_population_times,
                                   normalize_population_times)

    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v6.dtd">\n'
            '<population desc="attr">\n'
            '  <!-- comentario de raíz -->\n'
            '  <attributes><attribute name="k" class="java.lang.String">v'
            '</attribute></attributes>\n'
            '  <person id="p1"><plan selected="yes">'
            '<act type="home" end_time="08:00:00"/></plan></person>\n'
            '</population>\n')
    src = tmp_path / "p.xml"
    src.write_text(body, encoding="utf-8")
    dst = tmp_path / "o.xml"

    changed, notes = normalize_population_times(str(src), str(dst))

    assert changed is False and notes == []
    assert dst.read_text(encoding="utf-8") == body
    assert dst.read_bytes() == src.read_bytes()

    # in situ: no se reescribe (mismo contenido y mismo mtime)
    before = src.stat().st_mtime_ns
    changed, notes = _normalize_population_times(str(src))
    assert changed is False and notes == []
    assert src.read_text(encoding="utf-8") == body
    assert src.stat().st_mtime_ns == before


def test_normalize_con_cambios_conserva_attributes_comentarios_y_root_text(
        tmp_path):
    """Al normalizar SÍ se reescribe, pero los hijos no-person de la raíz y el
    texto/indentación iniciales se conservan verbatim."""
    from matsimkit.session import normalize_population_times

    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v6.dtd">\n'
            '<population desc="attr">\n'
            '  <!-- comentario de raíz -->\n'
            '  <attributes><attribute name="k" class="java.lang.String">v'
            '</attribute></attributes>\n'
            '  <person id="p1"><plan selected="yes">'
            '<act type="home" end_time="undefined"/>'
            '<leg mode="car" dep_time="08:00:00"/><act type="work"/>'
            '</plan></person>\n'
            '</population>\n')
    src = tmp_path / "p.xml"
    src.write_text(body, encoding="utf-8")
    dst = tmp_path / "o.xml"

    changed, notes = normalize_population_times(str(src), str(dst))

    assert changed is True and notes
    content = dst.read_text(encoding="utf-8")
    assert content.startswith(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM '
        '"http://www.matsim.org/files/dtd/population_v6.dtd">\n'
        '<population desc="attr">\n'
        '  <!-- comentario de raíz -->\n'
        '  <attributes><attribute name="k" class="java.lang.String">v'
        '</attribute></attributes>\n'
        '  <person id="p1">')
    assert content.endswith('</person>\n</population>\n')
    assert "undefined" not in content
    assert 'end_time="08:00:00"' in content
    assert 'trav_time="00:10:00"' in content
    assert 'start_time="08:10:00"' in content


def test_normalize_utf16_un_solo_bom_y_xml_valido(tmp_path):
    """UTF-16 (BOM): un único BOM, EOL CRLF preservado y <attributes> intacto."""
    import codecs
    import xml.etree.ElementTree as ET

    from matsimkit.session import normalize_population_times

    body = ('<?xml version="1.0" encoding="UTF-16"?>\r\n'
            '<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v6.dtd">\r\n'
            '<population desc="u16">\r\n'
            '  <attributes><attribute name="k" class="java.lang.String">v'
            '</attribute></attributes>\r\n'
            '  <person id="p1"><plan selected="yes">'
            '<act type="home" end_time="undefined"/>'
            '<leg mode="car" dep_time="08:00:00"/><act type="work"/>'
            '</plan></person>\r\n'
            '</population>\r\n')
    src = tmp_path / "p16.xml"
    src.write_bytes(body.encode("utf-16"))
    dst = tmp_path / "o16.xml"

    changed, notes = normalize_population_times(str(src), str(dst))

    assert changed is True and notes
    raw = dst.read_bytes()
    assert raw.count(codecs.BOM_UTF16_LE) + raw.count(codecs.BOM_UTF16_BE) == 1
    root = ET.fromstring(raw)  # XML válido de verdad
    assert root.tag == "population" and root.get("desc") == "u16"
    assert root.find("attributes/attribute").get("name") == "k"
    text = raw.decode("utf-16")
    assert "undefined" not in text
    assert 'encoding="UTF-16"' in text
    assert "\ufeff" not in text  # sin BOM incrustado en el contenido
    # EOL CRLF preservado en TODO el documento
    assert "\n" not in text.replace("\r\n", "")


def test_normalize_utf32_un_solo_bom_y_contenido_valido(tmp_path):
    """UTF-32: expat no lo parsea, pero la salida es UTF-32 válido con 1 BOM."""
    import codecs
    import xml.etree.ElementTree as ET

    from matsimkit.session import normalize_population_times

    body = ('<?xml version="1.0" encoding="UTF-32"?>\r\n'
            '<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v6.dtd">\r\n'
            '<population desc="u32">\r\n'
            '  <attributes><attribute name="k" class="java.lang.String">v'
            '</attribute></attributes>\r\n'
            '  <person id="p1"><plan selected="yes">'
            '<act type="home" end_time="undefined"/>'
            '<leg mode="car" dep_time="08:00:00"/><act type="work"/>'
            '</plan></person>\r\n'
            '</population>\r\n')
    src = tmp_path / "p32.xml"
    src.write_bytes(body.encode("utf-32"))
    dst = tmp_path / "o32.xml"

    changed, notes = normalize_population_times(str(src), str(dst))

    assert changed is True and notes
    raw = dst.read_bytes()
    assert raw.count(codecs.BOM_UTF32_LE) + raw.count(codecs.BOM_UTF32_BE) == 1
    text = raw.decode("utf-32")
    assert "undefined" not in text
    assert 'encoding="UTF-32"' in text
    assert "\ufeff" not in text
    assert "\n" not in text.replace("\r\n", "")
    assert "<attributes><attribute" in text
    # ElementTree/expat no soportan UTF-32: se valida el contenido transcodificado
    utf8 = text.replace('encoding="UTF-32"', 'encoding="UTF-8"', 1).encode()
    root = ET.fromstring(utf8)
    assert root.tag == "population" and root.get("desc") == "u32"
    assert root.find("attributes/attribute").get("name") == "k"


def test_normalize_utf16_sin_cambios_no_reescribe(tmp_path):
    """UTF-16 sin nada que corregir: dst idéntico y el origen in situ intacto."""
    import codecs

    from matsimkit.session import (_normalize_population_times,
                                   normalize_population_times)

    body = ('<?xml version="1.0" encoding="UTF-16"?>\r\n'
            '<!DOCTYPE population SYSTEM '
            '"http://www.matsim.org/files/dtd/population_v6.dtd">\r\n'
            '<population desc="clean">\r\n'
            '  <person id="p1"><plan selected="yes">'
            '<act type="home" end_time="08:00:00"/></plan></person>\r\n'
            '</population>\r\n')
    src = tmp_path / "clean16.xml"
    payload = body.encode("utf-16")
    src.write_bytes(payload)
    dst = tmp_path / "clean16_out.xml"

    changed, notes = normalize_population_times(str(src), str(dst))

    assert changed is False and notes == []
    assert dst.read_bytes() == payload
    assert dst.read_bytes().count(codecs.BOM_UTF16_LE) == 1

    before = src.stat().st_mtime_ns
    changed, notes = _normalize_population_times(str(src))
    assert changed is False and notes == []
    assert src.read_bytes() == payload
    assert src.stat().st_mtime_ns == before


# ------------------------------------- movimiento de nodos (3.2)

def _network(sc):
    return sc.docs["network"]


def test_move_node_actualiza_coordenadas_y_longitudes(tmp_path, fx):
    """El nodo mueve x/y y TODOS los links incidentes recalculan length."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.move_node("n2", 300.0, 300.5)
        doc = _network(sc)
        assert doc.nodes["n2"].get("x") == "300.0"
        assert doc.nodes["n2"].get("y") == "300.5"
        expected = math.hypot(200.0, 100.0)
        for link_id in ("l1", "l2", "l1r", "l2r"):
            assert float(doc.links[link_id].get("length")) == pytest.approx(
                expected)
        # un link NO incidente conserva su longitud original
        assert doc.links["l3"].get("length") == "200.0"

        entries = journal_read(sc.conn)
        assert entries[0]["entity_type"] == "node"
        assert entries[0]["entity_id"] == "n2"
        assert entries[0]["before"]["y"] == "200.5"
        assert entries[0]["after"]["y"] == "300.5"
        assert [e["entity_id"] for e in entries[1:]] == [
            "l1", "l2", "l1r", "l2r"]
        assert all(e["entity_type"] == "link" for e in entries[1:])

        assert sc.sync_links_table() == 6
        assert sc.sync_nodes_table() == 4
        sc.conn.commit()
        row = sc.conn.execute(
            "SELECT x, y FROM mk_nodes WHERE id = 'n2'").fetchone()
        assert (row[0], row[1]) == (300.0, 300.5)
    finally:
        sc.close()


def test_move_node_replay_en_otra_sesion_y_export(tmp_path, fx):
    import xml.etree.ElementTree as ET

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.move_node("n2", 300.0, 300.5)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report == {"applied": 5, "deferred": 0,
                                     "ignored": []}
        doc = _network(sc)
        assert doc.nodes["n2"].get("y") == "300.5"
        assert float(doc.links["l1"].get("length")) == pytest.approx(
            math.hypot(200.0, 100.0))
        sc.sync_links_table()
        sc.sync_nodes_table()
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    tree = ET.parse(out / "network.xml")
    node = tree.find("./nodes/node[@id='n2']")
    assert (node.get("x"), node.get("y")) == ("300.0", "300.5")
    links = {link.get("id"): link.attrib
             for link in tree.findall("./links/link")}
    for link_id in ("l1", "l2", "l1r", "l2r"):
        assert float(links[link_id]["length"]) == pytest.approx(
            math.hypot(200.0, 100.0))
    assert links["l3"]["length"] == "200.0"


def test_move_node_undo_restaura_byte_identico(tmp_path, fx):
    """Mover + undo: longitudes y coordenadas vuelven EXACTAS (R0 verbatim)."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.move_node("n2", 300.0, 300.5)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.undo_group("edit")
        assert result == {"reverted": 5, "skipped": []}
        doc = _network(sc)
        assert doc.nodes["n2"].get("x") == "300.0"
        assert doc.nodes["n2"].get("y") == "200.5"
        for link_id in ("l1", "l2", "l1r", "l2r"):
            assert doc.links[link_id].get("length") == "200.0"
        assert sc.sync_links_table() == 6
        assert sc.sync_nodes_table() == 4
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()


def test_move_node_sin_cambio_no_journaliza(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.move_node("n1", 100.0, 200.5)
        assert journal_read(sc.conn) == []
        assert _network(sc).nodes["n1"].get("x") == "100.0"
    finally:
        sc.close()


def test_move_node_rechaza_nodo_inexistente_y_coordenadas(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert not sc.move_node("nX", 1.0, 2.0)
        with pytest.raises(ValueError, match="coordenada x"):
            sc.move_node("n2", "no", 2.0)
        with pytest.raises(ValueError, match="coordenada y"):
            sc.move_node("n2", 1.0, float("nan"))
        assert journal_read(sc.conn) == []
        sc.conn.rollback()
    finally:
        sc.close()


# -------------------------------- vía bidireccional / sentido (3.2)

def test_add_bidirectional_link_crea_dos_y_exporta(tmp_path, fx):
    import xml.etree.ElementTree as ET

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.add_bidirectional_link(
            "n4", "n1",
            {"length": "250.0", "freespeed": "10.0", "capacity": "1800",
             "permlanes": "1", "modes": "car"},
            ids=("l9", "l10"))
        assert result == {"forward_id": "l9", "reverse_id": "l10"}
        doc = _network(sc)
        assert doc.links["l9"].get("from") == "n4"
        assert doc.links["l9"].get("to") == "n1"
        assert doc.links["l10"].get("from") == "n1"
        assert doc.links["l10"].get("to") == "n4"
        for attr in ("length", "freespeed", "capacity", "permlanes", "modes"):
            assert doc.links["l9"].get(attr) == doc.links["l10"].get(attr)
        entries = journal_read(sc.conn)
        assert [(e["entity_type"], e["entity_id"]) for e in entries] == [
            ("link", "l9"), ("link", "l10")]
        assert all(e["before"] is None for e in entries)
        assert sc.sync_links_table() == 8
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    links = {link.get("id"): link.attrib
             for link in ET.parse(out / "network.xml").findall("./links/link")}
    assert links["l9"]["from"] == "n4" and links["l9"]["to"] == "n1"
    assert links["l10"]["from"] == "n1" and links["l10"]["to"] == "n4"
    assert links["l9"]["length"] == "250.0"
    assert links["l10"]["length"] == "250.0"


def test_add_bidirectional_link_ids_siguientes_y_longitud_geometrica(
        tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.add_bidirectional_link("n1", "n4")
        # el fixture no trae ids numéricos: la vía usa "1" y "2"
        assert result == {"forward_id": "1", "reverse_id": "2"}
        doc = _network(sc)
        assert float(doc.links["1"].get("length")) == pytest.approx(600.0)
        assert float(doc.links["2"].get("length")) == pytest.approx(600.0)
        sc.conn.rollback()
    finally:
        sc.close()


def test_add_bidirectional_link_undo_vuelve_verbatim(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.add_bidirectional_link("n4", "n1", {"length": "250.0"},
                                         ids=("l9", "l10"))
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.undo_group("edit") == {"reverted": 2, "skipped": []}
        assert "l9" not in _network(sc).links
        assert "l10" not in _network(sc).links
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()


def test_add_bidirectional_link_rechaza_invalidos_sin_escribir(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        with pytest.raises(ValueError, match="mismo"):
            sc.add_bidirectional_link("n1", "n1")
        with pytest.raises(ValueError, match="EXISTENTES"):
            sc.add_bidirectional_link("n1", "nX")
        with pytest.raises(ValueError, match="ya existe"):
            sc.add_bidirectional_link("n1", "n2", ids=("l1", "l9"))
        with pytest.raises(ValueError, match="número"):
            sc.add_bidirectional_link("n1", "n2",
                                      {"length": "mucho"}, ids=("l9", "l10"))
        assert "l9" not in _network(sc).links
        assert journal_read(sc.conn) == []
        sc.conn.rollback()
    finally:
        sc.close()


def test_reverse_link_intercambia_sentido_y_undo(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.reverse_link("l1")
        doc = _network(sc)
        assert doc.links["l1"].get("from") == "n2"
        assert doc.links["l1"].get("to") == "n1"
        entries = journal_read(sc.conn)
        assert len(entries) == 1
        assert entries[0]["before"]["from"] == "n1"
        assert entries[0]["after"]["from"] == "n2"
        assert sc.sync_links_table() == 6
        row = sc.conn.execute(
            "SELECT from_id, to_id FROM mk_links WHERE id = 'l1'").fetchone()
        assert row == ("n2", "n1")
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.undo_group("edit") == {"reverted": 1, "skipped": []}
        assert _network(sc).links["l1"].get("from") == "n1"
        assert _network(sc).links["l1"].get("to") == "n2"
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()


def test_reverse_link_es_idempotente_al_invertir_dos_veces(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.reverse_link("l1")
        assert sc.reverse_link("l1")
        doc = _network(sc)
        assert doc.links["l1"].get("from") == "n1"
        assert doc.links["l1"].get("to") == "n2"
        assert len(journal_read(sc.conn)) == 2
        sc.conn.rollback()
    finally:
        sc.close()


def test_reverse_link_desconocido_devuelve_false(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert not sc.reverse_link("lX")
        assert journal_read(sc.conn) == []
    finally:
        sc.close()


def test_reconnect_link_reconecta_extremo_y_recalcula_length(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.reconnect_link("l1", to_node="n4")
        assert result == {"from": "n1", "to": "n4", "length": "600"}
        doc = _network(sc)
        assert doc.links["l1"].get("from") == "n1"
        assert doc.links["l1"].get("to") == "n4"
        assert doc.links["l1"].get("length") == "600"
        entries = journal_read(sc.conn)
        assert len(entries) == 1
        assert entries[0]["before"]["to"] == "n2"
        assert entries[0]["after"]["to"] == "n4"
        assert entries[0]["after"]["length"] == "600"
        # la tabla del GPKG sigue la nueva topología y geometría
        assert sc.sync_links_table() == 6
        row = sc.conn.execute(
            "SELECT from_id, to_id FROM mk_links WHERE id = 'l1'").fetchone()
        assert row == ("n1", "n4")
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.undo_group("edit") == {"reverted": 1, "skipped": []}
        doc = _network(sc)
        assert doc.links["l1"].get("from") == "n1"
        assert doc.links["l1"].get("to") == "n2"
        assert doc.links["l1"].get("length") == "200.0"
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()


def test_reconnect_link_deja_length_si_la_distancia_no_cambia(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        # l1 va n1(100, 200.5)→n2(300, 200.5): 200 m. Recablear el extremo
        # 'to' de n2 a... no hay otro nodo a 200 m, así que se recablea el
        # FROM de l3 (n3→n4) hacia n2: n2(300)→n4(700) = 400 m, cambia.
        # Caso de length intacta: mover el extremo 'to' de l1 a un nodo a la
        # MISMA distancia no existe en el fixture; se usa from_node=n3 en
        # l1r (n2→n1): n3(500)→n1(100) = 400 ≠ 200. La verificación real de
        # length sin diff: recablear y deshacer, comparando el before/after
        # del journal.
        result = sc.reconnect_link("l1", from_node="n3")
        assert result["from"] == "n3"
        assert result["to"] == "n2"
        assert result["length"] == "200.0"  # n3(500)→n2(300) = 200
        entries = journal_read(sc.conn)
        assert len(entries) == 1
        # la length NO entra al diff: el after conserva la declarada
        assert "length" not in entries[0]["after"] or \
            entries[0]["after"]["length"] == "200.0"
        doc = _network(sc)
        assert doc.links["l1"].get("length") == "200.0"
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    network = (out / "network.xml").read_text(encoding="utf-8")
    line = next(l for l in network.splitlines() if 'id="l1"' in l)
    assert 'from="n3"' in line and 'to="n2"' in line
    assert 'length="200.0"' in line


def test_reconnect_link_noop_y_errores_sin_escribir(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        # sin extremos pedidos
        with pytest.raises(ValueError, match="ningún extremo"):
            sc.reconnect_link("l1")
        # link desconocido
        assert sc.reconnect_link("lX", to_node="n3") is False
        # nodo inexistente
        with pytest.raises(ValueError, match="no existe en la red"):
            sc.reconnect_link("l1", to_node="nX")
        # self-loop
        with pytest.raises(ValueError, match="self-loop"):
            sc.reconnect_link("l1", from_node="n2", to_node="n2")
        # extremos sin cambios: no-op sin journal
        assert sc.reconnect_link("l1", from_node="n1", to_node="n2") is True
        assert journal_read(sc.conn) == []
        sc.conn.rollback()
    finally:
        sc.close()


# --------------------------------- transport público nuevo al XML (F5.3)

def _add_transit_line(gpkg, line_id="L2", route_id="R2", name="Línea nueva"):
    """Simula lo que escribe `transit_actions.write_transit_plan` en el GPKG."""
    conn = open_gpkg(gpkg)
    try:
        conn.execute(
            "INSERT INTO mk_transit_lines(id, name, attrs_json) VALUES (?,?,?)",
            (line_id, name, "{}"))
        route_attrs = json.dumps({
            "route_links": ["l1", "l2", "l3"],
            "route_profile": [
                {"refId": "s1", "departureOffset": "00:00:00"},
                {"refId": "s2", "departureOffset": "00:00:14"},
                {"refId": "s3", "departureOffset": "00:00:29"},
            ],
        }, sort_keys=True)
        conn.execute(
            "INSERT INTO mk_transit_routes(id, line_id, mode, attrs_json)"
            " VALUES (?,?,?,?)", (route_id, line_id, "pt", route_attrs))
        conn.execute(
            "INSERT INTO mk_departures(id, route_id, line_id, departure_time,"
            " attrs_json) VALUES (?,?,?,?,?)",
            ("d3", route_id, line_id, "06:00:00",
             json.dumps({"vehicleRefId": "v2"})))
        conn.commit()
    finally:
        conn.close()


def test_export_incluye_linea_transit_nueva_y_conserva_la_original(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    _add_transit_line(gpkg)

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0

    text = (out / "transit_schedule.xml").read_text(encoding="utf-8")
    # R1: la línea/ruta/salidas originales quedan byte a byte en su sitio
    assert '<transitLine id="L1" name="linea 1">' in text
    assert '<stop refId="s3" departureOffset="00:05:00"/>' in text
    assert '<departure id="d2" departureTime="06:10:00"/>' in text
    # …y la nueva llega con la estructura del DTD
    assert '<transitLine id="L2" name="Línea nueva">' in text
    assert '<transitRoute id="R2">' in text
    assert '<transportMode>pt</transportMode>' in text
    assert '<link refId="l3"/>' in text
    assert '<departure id="d3" departureTime="06:00:00" vehicleRefId="v2"/>' in text

    payload = json.loads((out / "export.json").read_text(encoding="utf-8"))
    entry = next(e for e in payload["files"]
                 if e["file"] == "transit_schedule.xml")
    assert entry["status"] == "reserialized"

    # el XML escrito reparsea y el modelo ve ambas líneas
    exported = Scenario.load(str(out), crs="EPSG:2154")
    try:
        doc = exported.docs["transitSchedule"]
        assert [line.id for line in doc.lines] == ["L1", "L2"]
        assert [route.id for _line, route in doc.routes()] == ["R1", "R2"]
        new_route = doc.lines[1].node.find("transitRoute")
        assert [dep.get("id") for dep in doc.departures(new_route)] == ["d3"]
        assert new_route.find("departures").find("departure").get(
            "vehicleRefId") == "v2"
    finally:
        exported.close()


def test_export_sin_altas_transit_sigue_verbatim(tmp_path, fx):
    """Sin filas nuevas el schedule sigue siendo passthrough R0 (no se toca)."""
    gpkg = _gpkg(tmp_path, fx)
    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    payload = json.loads((out / "export.json").read_text(encoding="utf-8"))
    entry = next(e for e in payload["files"]
                 if e["file"] == "transit_schedule.xml")
    assert entry["status"] == "verbatim"
    assert (out / "transit_schedule.xml").read_bytes() == (
        fx / "scenario_min" / "transit_schedule.xml").read_bytes()


def test_export_transit_solo_agrega_ids_ausentes(tmp_path, fx):
    """Dos exports no duplican la línea nueva (merge idempotente)."""
    gpkg = _gpkg(tmp_path, fx)
    _add_transit_line(gpkg)

    first = tmp_path / "first"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(first)]) == 0
    text = (first / "transit_schedule.xml").read_text(encoding="utf-8")
    assert text.count('<transitLine id="L2"') == 1

    # exportar de nuevo el mismo GPKG reescribe el mismo documento
    second = tmp_path / "second"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(second)]) == 0
    assert (second / "transit_schedule.xml").read_text(
        encoding="utf-8") == text


def test_reconnect_link_casos_borde_del_revisor(tmp_path, fx):
    """No-op sobre self-loop existente, length no numérica y árbol intacto."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        # self-loop real (altas journalizadas: el replay lo crea)
        assert sc.add_link("l9", {"from_id": "n2", "to_id": "n2",
                                  "length": "0", "freespeed": "10",
                                  "capacity": "1800", "modes": "car",
                                  "permlanes": "1"})
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        # no-op sobre el self-loop: no lanza "self-loop" (devuelve True)
        assert sc.reconnect_link("l9", from_node="n2", to_node="n2") is True
        # length no numérica: rechazo sin escribir (estado inyectado por
        # journal_append: un journal "sucio" que el replay sí aplica)
        sc.conn.rollback()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        link = _network(sc).links["l1"]
        before = dict(link.node.attrs)
        after = dict(before)
        after["length"] = "mucho"
        journal_append(sc.conn, "edit", "link", "l1", before, after)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        with pytest.raises(ValueError, match="numérica"):
            sc.reconnect_link("l1", to_node="n3")
        # el árbol quedó intacto tras el error
        doc = _network(sc)
        assert doc.links["l1"].get("from") == "n1"
        assert doc.links["l1"].get("to") == "n2"
        assert doc.links["l1"].get("length") == "mucho"
    finally:
        sc.close()
