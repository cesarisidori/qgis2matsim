"""Lógica pura del registro de ediciones de red (F5.2), sin QGIS ni Qt.

Cubren `edit_logic`: la conversión del buffer de QGIS a entradas del journal
(solo capacity/freespeed/length/permlanes/modes), el rechazo accionable de
topología e id, la normalización de valores (doubles enteros de QGIS → texto
XML sin decimales falsos), el resumen de undo/redo y la extracción de la
ruta del GPKG desde la URI de capa.
"""

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_edit_logic", PLUGIN_DIR / "edit_logic.py")
edit_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(edit_logic)


# ------------------------------------------------------------ attr_text


def test_attr_text_normaliza_doubles_enteros():
    # QGIS guarda la columna como double: 3000.0 debe reaparecer como "3000"
    assert edit_logic.attr_text(3000.0) == "3000"
    assert edit_logic.attr_text(12.5) == "12.5"
    assert edit_logic.attr_text(3000) == "3000"
    assert edit_logic.attr_text("car,pt") == "car,pt"
    assert edit_logic.attr_text(None) == ""
    assert edit_logic.attr_text("  con espacios  ") == "con espacios"
    assert edit_logic.attr_text(True) == "true"


# -------------------------------------------------------- link_edit_rows


def test_link_edit_rows_acepta_los_cinco_atributos():
    entries, rejected = edit_logic.link_edit_rows(
        {1: {"capacity": 3000.0, "freespeed": 10.5,
             "length": 250, "permlanes": 2, "modes": "car,bike"}},
        {1: "l1"})
    assert rejected == []
    assert [(e["link_id"], e["attr"], e["value"]) for e in entries] == [
        ("l1", "capacity", "3000"),
        ("l1", "freespeed", "10.5"),
        ("l1", "length", "250"),
        ("l1", "permlanes", "2"),
        ("l1", "modes", "car,bike"),
    ]


def test_link_edit_rows_rechaza_topologia_e_id_con_motivo():
    entries, rejected = edit_logic.link_edit_rows(
        {7: {"id": "otro", "from_id": "n9", "to_id": "n8",
             "capacity": 100.0}},
        {7: "l1"})
    assert [(e["attr"], e["value"]) for e in entries] == [("capacity", "100")]
    fields = {r["field"]: r["reason"] for r in rejected}
    assert set(fields) == {"id", "from_id", "to_id"}
    assert "no está soportado" in fields["id"]
    assert "topología" in fields["from_id"]


def test_link_edit_rows_ignora_proyeccion_y_avisa_de_desconocidos():
    entries, rejected = edit_logic.link_edit_rows(
        {2: {"geom": None, "attrs_json": "{}", "nuevo_campo": 3}},
        {2: "l2"})
    assert entries == []
    fields = {r["field"] for r in rejected}
    assert fields == {"geom", "attrs_json", "nuevo_campo"}


def test_link_edit_rows_sin_id_de_link_rechaza_todo():
    entries, rejected = edit_logic.link_edit_rows({9: {"capacity": 1.0}}, {})
    assert entries == []
    assert rejected[0]["reason"] == "no se pudo leer el id del link"


def test_link_edit_rows_no_descarta_nada_en_silencio():
    entries, rejected = edit_logic.link_edit_rows(
        {1: {"capacity": 1.0, "id": "x"}, 2: {"geom": None}}, {1: "l1"})
    assert len(entries) + len(rejected) == 3


# -------------------------------------------------------- format_rejections


def test_format_rejections_deduplica_y_es_vacio_sin_rechazos():
    assert edit_logic.format_rejections([]) == ""
    text = edit_logic.format_rejections([
        {"field": "id", "reason": "motivo"},
        {"field": "id", "reason": "motivo"},
        {"field": "from_id", "reason": "otro"},
    ])
    assert text == "id: motivo; from_id: otro"


# ------------------------------------------------------ format_undo_result


def test_format_undo_result_cuenta_revertidos_y_reaplicados():
    assert edit_logic.format_undo_result({"reverted": 3, "skipped": []}) \
        == "3 cambio(s)"
    assert edit_logic.format_undo_result({"reapplied": 2, "skipped": []}) \
        == "2 cambio(s)"
    # sin claves conocidas cuenta 0, sin salto
    assert edit_logic.format_undo_result({}) == "0 cambio(s)"


def test_format_undo_result_lista_los_saltos_con_motivo():
    text = edit_logic.format_undo_result({
        "reverted": 1,
        "skipped": [
            {"gid": 7, "entity_id": "l-x", "reason": "entidad inexistente"},
            {"gid": 9, "entity_id": "l-y", "reason": "entidad inexistente"},
            {"gid": 8, "entity_id": "l-z", "reason": "sin estado previo registrable"},
        ],
    })
    assert text == ("1 cambio(s); 3 salto(s): entidad inexistente; "
                    "sin estado previo registrable")


# -------------------------------------------------------- layer_gpkg_path


def test_layer_gpkg_path_extrae_la_ruta_del_uri():
    assert edit_logic.layer_gpkg_path(
        "C:/dir/x.gpkg|layername=mk_links") == "C:/dir/x.gpkg"
    assert edit_logic.layer_gpkg_path("C:/dir/x.gpkg") == "C:/dir/x.gpkg"


def test_layer_gpkg_path_rechaza_otras_fuentes():
    assert edit_logic.layer_gpkg_path("C:/dir/links.shp") is None
    assert edit_logic.layer_gpkg_path("memory:mk_links") is None
    assert edit_logic.layer_gpkg_path("") is None
    assert edit_logic.layer_gpkg_path(None) is None


# ------------------------------------------------------------- altas (F5.3)


def test_session_table_detecta_las_tablas_de_sesion():
    assert edit_logic.session_table("/dir/e.gpkg|layername=mk_links") == "mk_links"
    assert edit_logic.session_table("/dir/e.gpkg|layername=mk_nodes") == "mk_nodes"
    assert edit_logic.session_table("/dir/links.shp") is None
    assert edit_logic.session_table("") is None


def test_link_create_rows_mapea_columnas_en_orden():
    entries, rejected = edit_logic.link_create_rows(
        {1: {"id": "l9", "from_id": "n1", "to_id": "n2", "length": 300.0,
             "freespeed": 13.9, "capacity": 1800, "permlanes": 1,
             "modes": "car,pt", "attrs_json": "{}"}},
        {1: "l9"})
    assert rejected == []
    # el orden de LINK_CREATE_COLUMNS fija el orden de los atributos XML
    assert entries == [{"fid": 1, "link_id": "l9",
                        "attrs": {"from_id": "n1", "to_id": "n2",
                                  "length": "300", "freespeed": "13.9",
                                  "capacity": "1800", "permlanes": "1",
                                  "modes": "car,pt"}}]


def test_link_create_rows_acepta_columnas_opcionales_vacias():
    entries, rejected = edit_logic.link_create_rows(
        {1: {"id": "l9", "from_id": "n1", "to_id": "n2", "length": None,
             "freespeed": "", "capacity": None, "permlanes": None,
             "modes": None}},
        {1: "l9"})
    assert rejected == []
    assert entries == [{"fid": 1, "link_id": "l9",
                        "attrs": {"from_id": "n1", "to_id": "n2"}}]


def test_link_create_rows_rechaza_vacios_y_numeros_con_motivo():
    entries, rejected = edit_logic.link_create_rows(
        {1: {"id": None, "from_id": "n1", "to_id": "n2"},
         2: {"id": "l9", "from_id": "", "to_id": "n2"},
         3: {"id": "l9", "from_id": "n1", "to_id": "n2",
             "capacity": "mucho"}},
        {1: None, 2: "l9", 3: "l9"})
    assert entries == []
    fields = {(r["fid"], r["field"]) for r in rejected}
    assert (1, "id") in fields and (2, "from_id") in fields \
        and (3, "capacity") in fields
    # nada se descarta en silencio
    assert all(r["reason"] for r in rejected)


def test_node_create_rows_mapea_x_y():
    entries, rejected = edit_logic.node_create_rows(
        {1: {"id": "n9", "x": 900.0, "y": 200.5, "attrs_json": "{}"}},
        {1: "n9"})
    assert rejected == []
    assert entries == [{"fid": 1, "node_id": "n9",
                        "attrs": {"x": "900", "y": "200.5"}}]


def test_node_create_rows_rechaza_x_y_ausentes_o_invalidas():
    entries, rejected = edit_logic.node_create_rows(
        {1: {"id": "n9", "x": None, "y": 2},
         2: {"id": "n9", "x": "a", "y": 2}},
        {1: "n9", 2: "n9"})
    assert entries == []
    fields = {(r["fid"], r["field"]) for r in rejected}
    assert (1, "x") in fields and (2, "x") in fields
    assert all(r["reason"] for r in rejected)


# ------------------------------------------------------- bajas (F5.4)


def test_node_delete_rows_prepara_ids_para_delete_node():
    """Las bajas de nodos viajan como ``str`` (``Scenario.delete_node``)."""
    entries, rejected = edit_logic.node_delete_rows({7: "n4", 8: 42, 9: None})

    assert entries == [{"fid": 7, "node_id": "n4"},
                       {"fid": 8, "node_id": "42"}]
    assert [r["fid"] for r in rejected] == [9]
    assert "id del nodo" in rejected[0]["reason"]
