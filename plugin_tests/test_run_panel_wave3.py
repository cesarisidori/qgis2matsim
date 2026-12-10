"""Panel de ejecución (Oleada 3): carga async de resultados y SimWrapper."""

import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _panel(monkeypatch):
    from qgis2matsim import run_panel as run_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(run_module.RunPanel, "_restore_settings",
                        lambda self: None)
    monkeypatch.setattr(run_module, "load_toolchain",
                        lambda _settings: RunConfig())
    return run_module, run_module.RunPanel(None)


def test_run_panel_tiene_boton_simwrapper(qgis_app, monkeypatch):
    _module, dock = _panel(monkeypatch)
    try:
        assert dock.simwrapperButton.text() == "Abrir en SimWrapper"
        assert dock.simwrapperButton.isEnabled() is False
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_offer_results_delega_la_carga_en_background(qgis_app, tmp_path,
                                                     monkeypatch):
    """N7: `_offer_results` no llama `load_simulation_outputs` en el hilo GUI."""
    run_module, dock = _panel(monkeypatch)
    recorded = []
    opened = []
    dock._load_results_async = lambda output: recorded.append(output)
    monkeypatch.setattr(run_module.RunPanel, "_open_output",
                        lambda self: opened.append(1))
    monkeypatch.setattr(
        run_module.QMessageBox, "question",
        lambda *args, **kwargs: run_module.QMessageBox.StandardButton.Yes)
    try:
        dock._offer_results(str(tmp_path))
        assert recorded == [str(tmp_path)]
        assert opened == [1]
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_open_simwrapper_reemplaza_y_apaga_servidores(qgis_app, tmp_path,
                                                      monkeypatch):
    run_module, dock = _panel(monkeypatch)
    from qgis2matsim import simwrapper_actions

    stopped = []
    stops = [lambda: stopped.append("viejo"),
             lambda: stopped.append("nuevo")]
    monkeypatch.setattr(
        simwrapper_actions, "open_simwrapper",
        lambda output: (True, f"SimWrapper: {output}", 4321,
                        stops.pop(0)))
    try:
        dock._last_output = str(tmp_path)
        dock._open_simwrapper()
        first = dock._simwrapper_stop
        assert first is not None
        dock._open_simwrapper()
        assert stopped == ["viejo"]  # el primer servidor se apagó
        second = dock._simwrapper_stop
        assert second is not first
        dock.shutdown()
        assert stopped == ["viejo", "nuevo"]
        assert dock._simwrapper_stop is None
    finally:
        dock.deleteLater()


def test_open_simwrapper_sin_salida_no_arranca(qgis_app, monkeypatch):
    run_module, dock = _panel(monkeypatch)
    from qgis2matsim import simwrapper_actions

    started = []
    monkeypatch.setattr(simwrapper_actions, "open_simwrapper",
                        lambda output: started.append(output) or
                        (False, "x", 0, None))
    try:
        dock._open_simwrapper()
        assert started == []
        assert "todavía no existe" in dock.statusLabel.text()
    finally:
        dock.shutdown()
        dock.deleteLater()


# ------------------------------------------------ toggle del dock en mainPlugin

class _Bar:
    def __init__(self):
        self.calls = []

    def pushCritical(self, title, message):
        self.calls.append(("critical", title, message))


class _DockIface:
    """Iface mínimo que añade los docks a una ventana real de Qt."""

    def __init__(self, window):
        self._window = window
        self.bar = _Bar()
        self.docks = []

    def mainWindow(self):
        return self._window

    def messageBar(self):
        return self.bar

    def addDockWidget(self, area, dock):
        self._window.addDockWidget(area, dock)
        self.docks.append(dock)

    def removeDockWidget(self, dock):
        pass


def _plugin_with_window(monkeypatch):
    from qgis2matsim import mainPlugin
    from qgis2matsim import run_panel as run_module

    monkeypatch.setattr(run_module.RunPanel, "_restore_settings",
                        lambda self: None)
    from qgis2matsim.run_logic import RunConfig
    monkeypatch.setattr(run_module, "load_toolchain", lambda _s: RunConfig())

    from qgis.PyQt.QtWidgets import QMainWindow
    window = QMainWindow()
    window.show()  # sin padre visible, isVisible() de un hijo es siempre False
    plugin = mainPlugin.MatsimPlugin(_DockIface(window))
    return plugin, window


def test_toggle_run_panel_muestra_y_eleva_el_dock(qgis_app, monkeypatch):
    plugin, window = _plugin_with_window(monkeypatch)
    from qgis.PyQt.QtWidgets import QDockWidget

    raised = []
    monkeypatch.setattr(QDockWidget, "raise_",
                        lambda self: raised.append(self))
    try:
        plugin._toggle_run_panel(True)
        dock = plugin.run_dock
        assert dock is not None
        assert dock.window() is window
        assert dock in window.findChildren(QDockWidget)
        assert dock.isVisible()
        # La pestaña del dock tabificado queda delante.
        assert raised == [dock]

        plugin._toggle_run_panel(False)
        assert dock.isVisible() is False
        assert raised == [dock]  # checked=False no eleva
    finally:
        plugin.unload()
        window.deleteLater()


def test_toggle_run_panel_dos_veces_no_crea_dos_docks(qgis_app, monkeypatch):
    plugin, window = _plugin_with_window(monkeypatch)
    from qgis.PyQt.QtWidgets import QDockWidget
    try:
        plugin._toggle_run_panel(True)
        first = plugin.run_dock
        plugin._toggle_run_panel(False)
        plugin._toggle_run_panel(True)
        assert plugin.run_dock is first
        assert plugin.iface.docks == [first]
        assert len(window.findChildren(QDockWidget)) == 1
    finally:
        plugin.unload()
        window.deleteLater()
