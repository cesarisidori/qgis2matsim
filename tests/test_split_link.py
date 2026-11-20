"""Corte (split) de un link con journal (F5.4).

Cubren el núcleo agregado para F5.4: `Scenario.delete_link` (baja explícita de
una entidad PREEXISTENTE, la pieza que faltaba para editar topología),
`Scenario.split_link` (borra el original y journaliza nodo + dos mitades en
UNA transacción) y `Scenario.sync_nodes_table`.

El criterio duro es la identidad byte a byte: tras undo el export debe volver
a ser el XML original (`state verbatim`), lo que exige que la recreación del
link borrado conserve POSICIÓN y ORDEN DE ATRIBUTOS (el journal serializa con
sort_keys y eso, solo, cambiaría el documento).
"""

import xml.etree.ElementTree as ET

import pytest

from matsimkit import Scenario
from matsimkit.cli import main
from matsimkit.io.xmlmini import serialize_doc
from matsimkit.storage import journal_read, open_gpkg


def _gpkg(tmp_path, fx) -> str:
    """GPKG de sesión importado desde el fixture mínimo."""
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fx / "scenario_min"), out_gpkg=str(gpkg),
                  crs="EPSG:2154").close()
    return str(gpkg)


def _split_l1(sc) -> dict:
    """Split canónico del fixture: l1 (n1→n2, 100→300) cortado en x=200."""
    return sc.split_link("l1", "n5", 200.0, 200.5, "l5", 80.0, 120.0)


def _links(sc) -> dict:
    doc = sc.docs["network"]
    return {eid: ent for eid, ent in doc.links.items()}


def test_split_journaliza_en_orden_y_exporta_las_mitades(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        result = _split_l1(sc)
        assert result == {"node_id": "n5", "first_id": "l1",
                          "second_id": "l5"}

        entries = journal_read(sc.conn)
        assert [(e["group_id"], e["entity_type"], e["entity_id"]) for e in entries] == [
            ("edit", "link", "l1"),    # borrado del original
            ("edit", "node", "n5"),    # alta del nodo del corte
            ("edit", "link", "l1"),    # mitad-1 conserva el id
            ("edit", "link", "l5"),    # mitad-2
        ]
        assert entries[0]["before"]["from"] == "n1" and entries[0]["after"] is None
        # el journal guarda nombres de ATRIBUTO XML, no columnas mk_*
        assert "from_id" not in entries[0]["before"]
        assert entries[1]["before"] is None
        assert entries[1]["after"] == {"id": "n5", "x": "200.0", "y": "200.5"}
        assert entries[2]["after"]["from"] == "n1"
        assert entries[2]["after"]["to"] == "n5"
        assert entries[2]["after"]["length"] == "80.0"
        assert entries[3]["after"]["from"] == "n5"
        assert entries[3]["after"]["to"] == "n2"
        assert entries[3]["after"]["length"] == "120.0"

        links = _links(sc)
        assert links["l1"].get("to") == "n5"
        assert links["l1"].get("length") == "80.0"
        assert links["l5"].get("from") == "n5"
        assert sc.docs["network"].nodes["n5"].get("x") == "200.0"

        assert sc.sync_links_table() == 7
        assert sc.sync_nodes_table() == 5
        row = sc.conn.execute(
            "SELECT x, y, geom FROM mk_nodes WHERE id = 'n5'").fetchone()
        assert (row[0], row[1]) == (200.0, 200.5)
        assert row[2]  # geometría POINT escrita con el srs_id de la sesión
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    tree = ET.parse(out / "network.xml")
    nodes = {n.get("id"): n.attrib for n in tree.findall("./nodes/node")}
    links = {link.get("id"): link.attrib for link in tree.findall("./links/link")}
    assert set(links) == {"l1", "l2", "l3", "l1r", "l2r", "l3r", "l5"}
    assert "n5" in nodes and nodes["n5"]["y"] == "200.5"
    assert links["l1"]["from"] == "n1" and links["l1"]["to"] == "n5"
    assert links["l1"]["length"] == "80.0"
    assert links["l5"]["from"] == "n5" and links["l5"]["to"] == "n2"
    assert links["l5"]["length"] == "120.0"
    # el link original (n1→n2) ya no existe entero
    assert not any(link["from"] == "n1" and link["to"] == "n2"
                   for link in links.values())


def test_undo_del_split_restaura_el_xml_verbatim(tmp_path, fx):
    import json

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        _split_l1(sc)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.journal_report["applied"] == 4
        result = sc.undo_group("edit")
        assert result == {"reverted": 4, "skipped": []}
        assert "l5" not in sc.docs["network"].links
        assert "n5" not in sc.docs["network"].nodes
        assert sc.docs["network"].links["l1"].get("to") == "n2"
        assert sc.sync_links_table() == 6
        assert sc.sync_nodes_table() == 4
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()
    payload = json.loads((out / "export.json").read_text())
    statuses = {e["file"]: e["status"] for e in payload["files"]}
    assert statuses["network.xml"] == "verbatim"
    assert payload["journal"]["applied"] == 8  # split (4) + undo (4)
    assert payload["journal"]["ignored"] == []


def test_redo_del_split_lo_reaplica(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        _split_l1(sc)
        assert sc.undo_group("edit")["reverted"] == 4
        result = sc.redo_group("edit")
        # el redo reaplica 3 altas; la entrada de BORRADO se salta (semántica
        # existente de redo_group), el link ya está editado en sitio.
        assert result["reapplied"] == 3
        assert [s["entity_id"] for s in result["skipped"]] == ["l1"]
        assert sc.docs["network"].links["l1"].get("to") == "n5"
        assert sc.docs["network"].links["l5"].get("from") == "n5"
        assert "n5" in sc.docs["network"].nodes
        assert sc.sync_links_table() == 7
        assert sc.sync_nodes_table() == 5
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    links = {link.get("id"): link.attrib
             for link in ET.parse(out / "network.xml").findall("./links/link")}
    assert links["l1"]["to"] == "n5" and links["l5"]["from"] == "n5"


def test_replay_desde_carga_limpia_reproduce_el_split(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        _split_l1(sc)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154", journal=gpkg)
    try:
        assert sc.journal_report == {"applied": 4, "ignored": []}
        doc = sc.docs["network"]
        assert doc.links["l1"].get("from") == "n1"
        assert doc.links["l1"].get("to") == "n5"
        assert doc.links["l1"].get("length") == "80.0"
        assert doc.links["l5"].get("length") == "120.0"
        assert "n5" in doc.nodes
        # la mitad-1 queda en la POSICIÓN del original (el replay reinserta),
        # así el diff del XML solo toca los atributos del corte
        children = [child.get("id") for child in doc.root.find("links").children]
        assert children[0] == "l1" and children[-1] == "l5"
    finally:
        sc.close()


def test_reglas_net_sin_errores_tras_el_split(tmp_path, fx):
    from matsimkit.validation import ValidationCtx, run_rules

    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        _split_l1(sc)
        sc.conn.commit()
    finally:
        sc.close()

    sc = Scenario.load(str(fx / "scenario_min"), crs="EPSG:2154", journal=gpkg)
    try:
        findings = run_rules(ValidationCtx(sc))
        errors = [f for f in findings
                  if f.rule_id in ("NET-001", "NET-003")
                  and f.severity == "error" and not f.waived]
        assert errors == [], f"el corte no debió dejar NET-001/003: {errors}"
        doc = sc.docs["network"]
        # extremos de las mitades existen y los ids no se repiten
        assert doc.links["l1"].get("to") in doc.nodes
        assert doc.links["l5"].get("from") in doc.nodes
        assert len(doc.links) == len(set(doc.links))
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    payload = (out / "export.json").read_text(encoding="utf-8")
    assert '"orphan"' not in payload


def test_split_rechaza_planes_invalidos_sin_escribir(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        with pytest.raises(ValueError, match="no existe"):
            sc.split_link("lX", "n5", 1.0, 2.0, "l5", 10.0, 10.0)
        with pytest.raises(ValueError, match="ya existe"):
            sc.split_link("l1", "n2", 200.0, 200.5, "l5", 80.0, 120.0)
        with pytest.raises(ValueError, match="ya existe"):
            sc.split_link("l1", "n5", 200.0, 200.5, "l2", 80.0, 120.0)
        with pytest.raises(ValueError, match="no es un número"):
            sc.split_link("l1", "n5", "arriba", 200.5, "l5", 80.0, 120.0)
        with pytest.raises(ValueError, match="no es un número finito"):
            sc.split_link("l1", "n5", 200.0, "nan", "l5", 80.0, 120.0)
        with pytest.raises(ValueError, match="exista"):
            sc.split_link("l1", "nX", 200.0, 200.5, "l5", 80.0, 120.0,
                          create_node=False)
        # reusar un EXTREMO del propio link produciría self-loop/ mitad 0
        with pytest.raises(ValueError, match="self-loop"):
            sc.split_link("l1", "n1", 100.0, 200.5, "l5", 10.0, 190.0,
                          create_node=False)
        with pytest.raises(ValueError, match="self-loop"):
            sc.split_link("l1", "n2", 300.0, 200.5, "l5", 190.0, 10.0,
                          create_node=False)
        with pytest.raises(ValueError, match="> 0"):
            sc.split_link("l1", "n5", 200.0, 200.5, "l5", 0.0, 200.0)
        with pytest.raises(ValueError, match="> 0"):
            sc.split_link("l1", "n5", 200.0, 200.5, "l5", 200.0, -1.0)
        # ninguna validación escribió journal ni mutó el árbol
        assert journal_read(sc.conn) == []
        assert "l5" not in sc.docs["network"].links
        assert "n5" not in sc.docs["network"].nodes
        assert sc.docs["network"].links["l1"].get("to") == "n2"
        sc.conn.rollback()
    finally:
        sc.close()


def test_delete_link_journaliza_y_el_undo_restaura_verbatim(tmp_path, fx):
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert not sc.delete_link("l9")
        assert sc.delete_link("l1")
        entries = journal_read(sc.conn)
        assert [(e["entity_type"], e["entity_id"]) for e in entries] == [
            ("link", "l1")]
        assert entries[0]["before"]["id"] == "l1" and entries[0]["after"] is None
        assert "l1" not in sc.docs["network"].links
        assert sc.sync_links_table() == 5
        sc.conn.commit()

        result = sc.undo_group("edit")
        assert result == {"reverted": 1, "skipped": []}
        assert sc.docs["network"].links["l1"].get("from") == "n1"
        children = [c.get("id") for c in sc.docs["network"].root.find("links").children]
        assert children[0] == "l1"  # vuelve a su posición, no al final
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    assert (out / "network.xml").read_bytes() == (
        fx / "scenario_min" / "network.xml").read_bytes()


def test_split_reusando_un_nodo_existente_no_journaliza_alta(tmp_path, fx):
    """``create_node=False`` reusa el nodo: 3 entradas (borrado + 2 mitades)."""
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        result = sc.split_link("l1", "n3", 500.0, 200.5, "l5", 80.0, 120.0,
                               create_node=False)
        assert result["node_id"] == "n3"
        assert [e["entity_type"] for e in journal_read(sc.conn)] == [
            "link", "link", "link"]
        assert sc.docs["network"].links["l1"].get("to") == "n3"
        assert sc.docs["network"].links["l5"].get("to") == "n2"
        assert sc.sync_nodes_table() == 4  # no se creó nodo
        sc.conn.commit()
    finally:
        sc.close()


def test_delete_y_alta_del_mismo_id_igualan_arbol_vivo_y_replay(tmp_path, fx):
    """B4: delete+add del mismo id debe dejar el árbol VIVO idéntico al replay.

    Sin consumir el stash en `_add_entity`, el alta volvía al final con los
    attrs ordenados del journal y el export directo del árbol difería del
    export CLI (que sí reinserta en la posición guardada).
    """
    gpkg = _gpkg(tmp_path, fx)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.delete_link("l1")
        assert sc.add_link("l1", {"from_id": "n1", "to_id": "n2",
                                  "length": "300.0", "freespeed": "10.0",
                                  "capacity": "1800", "modes": "car,pt",
                                  "permlanes": "2"})
        live = serialize_doc(sc.docs["network"].tree)
        assert b'id="l1" from="n1" to="n2" length="300.0"' in live
        assert sc.sync_links_table() == 6
        sc.conn.commit()
    finally:
        sc.close()

    out = tmp_path / "out"
    assert main(["export", "--gpkg", gpkg, "--out-dir", str(out)]) == 0
    # el journal replay desde cero produce exactamente el mismo XML
    assert (out / "network.xml").read_bytes() == live
