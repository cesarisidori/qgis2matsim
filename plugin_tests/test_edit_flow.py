"""Flujo de deshacer/rehacer ediciones de red (F5.2) con PyQGIS real.

Sin QGIS los tests se saltan, igual que `test_counts_layers.py`. Cubren el
camino exacto del handler `_reapply_network_edits`: una edición registrada
en el journal del GPKG de sesión, la acción «Deshacer ediciones de red» que
revierte el grupo «edit» (`Scenario.undo_group` + `sync_links_table`) y
recarga la capa, y «Rehacer» que reaplica; con la capa en edición se exige
confirmar antes.
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit import Scenario  # noqa: E402


class _Bar:
    def __init__(self):
        self.success = []
        self.warning = []
        self.critical = []

    def pushSuccess(self, _title, text):
        self.success.append(text)

    def pushWarning(self, _title, text):
        self.warning.append(text)

    def pushCritical(self, _title, text):
        self.critical.append(text)


class _Iface:
    """`iface` mínimo: capa activa y barra de mensajes."""

    def __init__(self, layer):
        self.layer = layer
        self.bar = _Bar()

    def messageBar(self):
        return self.bar

    def activeLayer(self):
        return self.layer


def _session_gpkg(tmp_path) -> str:
    fixtures = REPO / "tests" / "fixtures" / "scenario_min"
    gpkg = tmp_path / "esc.gpkg"
    Scenario.load(str(fixtures), out_gpkg=str(gpkg), crs="EPSG:2154").close()
    return str(gpkg)


def _capacity(layer, link_id: str):
    for feature in layer.getFeatures():
        if feature["id"] == link_id:
            return feature["capacity"]
    return None


def test_undo_redo_revierte_y_reaplica_el_journal(tmp_path):
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    assert layer.isValid()
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)

    # una edición registrada (lo que deja «Registrar ediciones de red»)
    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.sync_links_table()
        sc.conn.commit()
    finally:
        sc.close()
    layer.reload()
    assert _capacity(layer, "l1") == 3000.0

    # undo: la tabla vuelve al valor original y el journal queda revertido
    plugin._undo_network_edits()
    assert iface.bar.critical == []
    assert iface.bar.success and "Deshechas" in iface.bar.success[0]
    layer.reload()
    assert _capacity(layer, "l1") == 3600.0
    conn_sc = Scenario.edit_session(gpkg)
    try:
        assert conn_sc.docs["network"].links["l1"].get("capacity") == "3600"
        assert conn_sc.journal_report["applied"] == 2  # edición + reversión
    finally:
        conn_sc.close()

    # redo: reaplica la edición original
    plugin._redo_network_edits()
    assert iface.bar.critical == []
    assert iface.bar.success and "Reaplicadas" in iface.bar.success[-1]
    layer.reload()
    assert _capacity(layer, "l1") == 3000.0


def test_undo_exige_capa_fuera_de_edicion(tmp_path):
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    gpkg = _session_gpkg(tmp_path)
    layer = QgsVectorLayer(f"{gpkg}|layername=mk_links",
                           "MATSim links", "ogr")
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)

    sc = Scenario.edit_session(gpkg)
    try:
        assert sc.edit_attr("network", "l1", "capacity", "3000")
        sc.sync_links_table()
        sc.conn.commit()
    finally:
        sc.close()
    layer.reload()

    assert layer.startEditing()
    plugin._undo_network_edits()
    assert iface.bar.success == []
    assert iface.bar.warning and "está en edición" in iface.bar.warning[0]
    layer.rollBack()


def test_undo_sin_gpkg_de_sesion_da_mensaje_critico():
    from qgis.core import QgsVectorLayer

    from qgis2matsim.mainPlugin import MatsimPlugin

    layer = QgsVectorLayer("LineString?field=id:string", "otra", "memory")
    iface = _Iface(layer)
    plugin = MatsimPlugin(iface)
    plugin._undo_network_edits()
    assert iface.bar.success == []
    assert iface.bar.critical and "GeoPackage" in iface.bar.critical[0]
