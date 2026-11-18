"""Lógica pura del registro de ediciones de red (F5.2), sin QGIS ni Qt.

Cubren `edit_logic`: la conversión del buffer de QGIS a entradas del journal
(solo capacity/freespeed/length/modes), el rechazo accionable de topología e
id, la normalización de valores (doubles enteros de QGIS → texto XML sin
decimales falsos) y la extracción de la ruta del GPKG desde la URI de capa.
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


def test_link_edit_rows_acepta_los_cuatro_atributos():
    entries, rejected = edit_logic.link_edit_rows(
        {1: {"capacity": 3000.0, "freespeed": 10.5,
             "length": 250, "modes": "car,bike"}},
        {1: "l1"})
    assert rejected == []
    assert [(e["link_id"], e["attr"], e["value"]) for e in entries] == [
        ("l1", "capacity", "3000"),
        ("l1", "freespeed", "10.5"),
        ("l1", "length", "250"),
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
