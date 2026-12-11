"""Cableado de la Oleada 3 (Hito 3): acciones, menú y tool de mover nodo.

Requiere PyQGIS; no ejecuta MATSim ni abre diálogos modales.
"""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


class _Bar:
    def __init__(self):
        self.calls = []

    def pushInfo(self, title, message):
        self.calls.append(("info", message))

    def pushWarning(self, title, message):
        self.calls.append(("warning", message))

    def pushCritical(self, title, message):
        self.calls.append(("critical", message))

    def pushSuccess(self, title, message):
        self.calls.append(("success", message))


class _Iface:
    def __init__(self):
        self.bar = _Bar()
        self.menu_actions = []
        self.docks = []
        self.active = None

    def mainWindow(self):
        return None

    def activeLayer(self):
        return self.active

    def mapCanvas(self):
        return None

    def messageBar(self):
        return self.bar

    def addPluginToMenu(self, menu, action):
        self.menu_actions.append(action)

    def removePluginMenu(self, menu, action):
        pass

    def addToolBarIcon(self, action):
        pass

    def removeToolBarIcon(self, action):
        pass

    def addDockWidget(self, area, dock):
        self.docks.append(dock)

    def removeDockWidget(self, dock):
        pass


def test_menu_cablea_las_acciones_de_la_oleada(qgis_app):
    from qgis2matsim import mainPlugin

    assert mainPlugin.MENU_NAME == "&QGIS2MATSim"
    plugin = mainPlugin.MatsimPlugin(_Iface())
    plugin.initGui()
    try:
        texts = {action.objectName(): action.text()
                 for action in plugin.actions}
        assert texts[mainPlugin.SIMWRAPPER_ACTION] == (
            "Abrir salida en SimWrapper")
        assert texts[mainPlugin.MOVE_NODE_ACTION] == (
            "Mover nodo (clic en el mapa)")
        assert texts[mainPlugin.BIDIRECTIONAL_ACTION] == (
            "Crear vía bidireccional")
        assert texts[mainPlugin.REVERSE_LINK_ACTION] == (
            "Invertir sentido del link")
        assert texts[mainPlugin.RECONNECT_LINK_ACTION] == (
            "Recablear link (extremo a otro nodo)")
        assert texts[mainPlugin.TRANSIT_ACTION] == (
            "Editor de Transporte Público")
        assert texts[mainPlugin.CHANGESETS_ACTION] == (
            "Changesets (variantes)…")

        # Los handlers de network_edits se reutilizan, no se duplican.
        assert plugin.slots[mainPlugin.BIDIRECTIONAL_ACTION] == \
            plugin._create_bidirectional_link
        assert plugin.slots[mainPlugin.REVERSE_LINK_ACTION] == \
            plugin._reverse_network_link
        assert plugin.slots[mainPlugin.RECONNECT_LINK_ACTION] == \
            plugin._reconnect_network_link
        assert plugin.slots[mainPlugin.MOVE_NODE_ACTION] == \
            plugin._toggle_move_node_tool

        groups = {submenu.title(): [action.text()
                                    for action in submenu.actions()]
                  for submenu in plugin.menu_groups}
        assert "Abrir salida en SimWrapper" in groups["Análisis"]
        for text in ("Mover nodo (clic en el mapa)", "Crear vía bidireccional",
                     "Invertir sentido del link",
                     "Recablear link (extremo a otro nodo)",
                     "Editor de Transporte Público",
                     "Changesets (variantes)…"):
            assert text in groups["Edición"]
    finally:
        plugin.unload()


def test_mover_nodo_sin_sesion_avisa_y_no_activa_tool(qgis_app):
    from qgis2matsim import mainPlugin

    iface = _Iface()
    plugin = mainPlugin.MatsimPlugin(iface)
    plugin._toggle_move_node_tool()
    assert plugin.move_node_tool is None
    assert [kind for kind, _ in iface.bar.calls] == ["critical"]
    assert "MATSim nodes" in iface.bar.calls[0][1]


def test_abrir_editor_transit_y_changesets_cablean_los_docks(qgis_app,
                                                             monkeypatch):
    from qgis2matsim import changesets_actions, mainPlugin, transit_actions

    iface = _Iface()

    class _Dock:
        def __init__(self):
            self.shown = 0

        def show(self):
            self.shown += 1

        def raise_(self):
            pass

        def deleteLater(self):
            pass

        def refresh(self):
            pass

    dock = _Dock()
    monkeypatch.setattr(transit_actions, "create_transit_dock",
                        lambda iface, parent: dock)
    plugin = mainPlugin.MatsimPlugin(iface)
    try:
        plugin._open_transit_editor()
        assert plugin.transit_dock is dock
        assert dock.shown == 1
        assert iface.docks == [dock]
        plugin._close_transit_editor()
        assert plugin.transit_dock is None

        class _Dialog:
            def __init__(self):
                self.executed = 0

            def exec(self):
                self.executed += 1

            def deleteLater(self):
                pass

        dialog = _Dialog()
        monkeypatch.setattr(changesets_actions, "create_changesets_dialog",
                            lambda iface, parent: dialog)
        plugin._open_changesets()
        assert dialog.executed == 1
        assert plugin.changesets_dialog is None
    finally:
        plugin.unload()
