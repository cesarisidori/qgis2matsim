"""Hito 12: arranque reducido cuando falta `matsimkit` (requiere PyQGIS).

Con el paquete presente `classFactory` devuelve `MatsimPlugin`; sin él devuelve
`MatsimkitBootstrap`, que solo muestra «Instalar matsimkit…». El paquete se
simula con `importlib.util.find_spec` para que la prueba no dependa del
entorno.
"""

import importlib
import sys
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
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

    def mainWindow(self):
        return None

    def messageBar(self):
        return self.bar


def _patch_find_spec(monkeypatch, installed):
    """Simula la presencia/ausencia de matsimkit sin tocar el entorno."""
    real = importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name == "matsimkit":
            return object() if installed else None
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)


# ------------------------------------------------------------ classFactory


def test_matsimkit_present_tolera_find_spec_roto(monkeypatch):
    from qgis2matsim import _matsimkit_present

    def _boom(name, *args, **kwargs):
        raise ValueError("módulo padre inexistente")

    monkeypatch.setattr(importlib.util, "find_spec", _boom)
    assert _matsimkit_present() is False

    def _missing(name, *args, **kwargs):
        raise ImportError("sin padre")

    monkeypatch.setattr(importlib.util, "find_spec", _missing)
    assert _matsimkit_present() is False


def test_class_factory_sin_matsimkit_devuelve_el_arranque_reducido(
        qgis_app, monkeypatch):
    from qgis2matsim import classFactory, install_bootstrap

    _patch_find_spec(monkeypatch, installed=False)
    iface = _Iface()
    plugin = classFactory(iface)

    assert isinstance(plugin, install_bootstrap.MatsimkitBootstrap)
    assert plugin.iface is iface


def test_arranque_reducido_crea_menu_y_accion(qgis_app, monkeypatch):
    from qgis2matsim import classFactory, install_bootstrap, mainPlugin

    # El modo reducido no importa mainPlugin: el nombre del menú viaja
    # duplicado y este aserto lo blinda contra la deriva.
    assert install_bootstrap.MENU_NAME == mainPlugin.MENU_NAME

    _patch_find_spec(monkeypatch, installed=False)
    iface = _Iface()
    plugin = classFactory(iface)
    plugin.initGui()
    try:
        assert plugin.menu is not None
        assert plugin.menu.title() == install_bootstrap.MENU_NAME
        actions = plugin.menu.actions()
        assert len(actions) == 1
        assert actions[0].text() == "Instalar matsimkit…"
        assert actions[0].objectName() == install_bootstrap.INSTALL_ACTION_NAME
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "matsimkit" in warnings[0]
        assert "modo reducido" in warnings[0]
    finally:
        plugin.unload()

    assert plugin.menu is None
    assert plugin.action is None


def test_arranque_reducido_accion_abre_el_asistente(qgis_app, monkeypatch):
    from qgis2matsim import classFactory, toolchain_assistant

    _patch_find_spec(monkeypatch, installed=False)
    created = []

    class _FakeDialog:
        def __init__(self, iface, parent=None):
            created.append((iface, parent))

        def exec(self):
            created.append("exec")

        def deleteLater(self):
            created.append("delete")

    monkeypatch.setattr(toolchain_assistant, "ToolchainAssistantDialog",
                        _FakeDialog)
    iface = _Iface()
    plugin = classFactory(iface)
    plugin.initGui()
    try:
        plugin.action.trigger()
        assert created[0][0] is iface
        assert created[1] == "exec"
        assert created[2] == "delete"
        assert plugin._dialog is None
    finally:
        plugin.unload()


def test_class_factory_con_matsimkit_devuelve_matsim_plugin(
        qgis_app, monkeypatch):
    from qgis2matsim import classFactory, mainPlugin

    _patch_find_spec(monkeypatch, installed=True)
    plugin = classFactory(_Iface())

    assert isinstance(plugin, mainPlugin.MatsimPlugin)
