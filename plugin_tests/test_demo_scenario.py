"""Acción «Cargar escenario de demostración…» (menú «Datos»).

La parte pura (resolución de la carpeta demo, contrato de `action_specs` y el
slot con el camino de importación sustituido) se prueba sin QGIS. La
pertenencia al menú «Datos» de `mainPlugin.MENU_GROUPS` solo requiere importar
el módulo, que pide PyQGIS: se salta con `importorskip` si no hay QGIS.

El escenario demo viaja como datos del plugin (`plugin/qgis2matsim/
demo_berlin/`); el empaquetado que lo incluye se prueba en
`test_packaging.py`.
"""

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim import project_actions  # noqa: E402

PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"


class _Bar:
    def __init__(self):
        self.success = []
        self.warning = []
        self.critical = []
        self.info = []

    def pushSuccess(self, _tag, message):
        self.success.append(message)

    def pushWarning(self, _tag, message):
        self.warning.append(message)

    def pushCritical(self, _tag, message):
        self.critical.append(message)

    def pushInfo(self, _tag, message):
        self.info.append(message)


class _Iface:
    def __init__(self):
        self.bar = _Bar()

    def mainWindow(self):
        return None

    def messageBar(self):
        return self.bar


class _FakePlugin(project_actions.ProjectSetupActions):
    """Mixin solo + el punto de entrada de importación sustituido."""

    def __init__(self, plugin_dir=None):
        self.iface = _Iface()
        self.plugin_dir = plugin_dir
        self.import_calls = []

    def _notify_project(self, message, level=None):
        # Versión del mixin sin Qgis: recoge los mensajes por nivel textual.
        from qgis.core import Qgis

        self.last_message = message
        self.last_level = level
        if level == Qgis.Critical:
            self.iface.bar.critical.append(message)
        elif level == Qgis.Warning:
            self.iface.bar.warning.append(message)
        else:
            self.iface.bar.success.append(message)

    def _open_import_dialog(self, _checked=False, scenario_dir=""):
        self.import_calls.append(scenario_dir)


# ---------------------------------------------------------------- parte pura

def test_constantes_de_integracion():
    assert project_actions.DEMO_ACTION == "qgis2matsimLoadDemo"
    assert project_actions.DEMO_TITLE == "Cargar escenario de demostración…"
    assert project_actions.DEMO_DIR_NAME == "demo_berlin"


def test_la_carpeta_demo_viaja_como_datos_del_plugin():
    demo = PLUGIN_DIR / project_actions.DEMO_DIR_NAME
    assert demo.is_dir()
    for name in ("config.xml", "network.xml", "population.xml",
                 "vehicles.xml", "counts_ejemplo.xml"):
        assert (demo / name).is_file(), name


def test_demo_scenario_dir_resuelve_relativo_al_plugin():
    demo_dir = project_actions.demo_scenario_dir(str(PLUGIN_DIR))
    assert os.path.isdir(demo_dir)
    assert Path(demo_dir).name == "demo_berlin"


def test_action_specs_incluye_la_accion_demo():
    plugin = _FakePlugin()
    specs = project_actions.action_specs(plugin)

    by_name = {spec["object_name"]: spec for spec in specs}
    spec = by_name[project_actions.DEMO_ACTION]
    assert spec["title"] == project_actions.DEMO_TITLE
    assert spec["slot"] == plugin._load_demo_scenario
    assert spec["checkable"] is False
    # «Nuevo Proyecto» sigue primera en «Datos».
    assert specs[0]["object_name"] == project_actions.NEW_PROJECT_ACTION


def test_click_lanza_el_flujo_de_importacion_con_la_carpeta_demo():
    plugin = _FakePlugin(plugin_dir=str(PLUGIN_DIR))
    demo_dir = project_actions.demo_scenario_dir(str(PLUGIN_DIR))

    plugin._load_demo_scenario()

    assert plugin.import_calls == [demo_dir]
    # No se avisa: la carpeta existe.
    assert not plugin.iface.bar.warning
    assert not plugin.iface.bar.critical


def test_click_sin_carpeta_demo_avisa_y_no_lanza_importacion(tmp_path):
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    plugin = _FakePlugin(plugin_dir=str(tmp_path))

    plugin._load_demo_scenario()

    assert plugin.import_calls == []
    assert len(plugin.iface.bar.warning) == 1
    assert project_actions.DEMO_DIR_NAME in plugin.iface.bar.warning[0]


# ------------------------------------------------------------- menú Datos

def test_la_accion_demo_pertenece_al_menu_datos():
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import mainPlugin

    datos = dict(mainPlugin.MENU_GROUPS)["Datos"]
    assert project_actions.DEMO_ACTION in datos
    # «Datos»: Nuevo, Abrir proyecto (modo proyecto), Demo, Importar…
    assert datos.index(project_actions.OPEN_PROJECT_ACTION) == datos.index(
        mainPlugin.NEW_PROJECT_ACTION) + 1
    assert datos.index(project_actions.DEMO_ACTION) == datos.index(
        project_actions.OPEN_PROJECT_ACTION) + 1
