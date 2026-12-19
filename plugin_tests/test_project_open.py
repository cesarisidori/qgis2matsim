"""Acción «Abrir proyecto…» (modo proyecto persistente).

La parte pura (constantes, `action_specs`, el project.json que deja una
importación y el export tras mover la carpeta) corre sin QGIS. El slot
contra QgsProject real se salta con `importorskip` sin QGIS: selecciona
la carpeta (sustituido), restaura el CRS, carga las capas de sesión y
deja el proyecto editable/exportable como siempre.
"""

import shutil
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from matsimkit.project_session import PROJECT_FILENAME, read_project_meta  # noqa: E402
from qgis2matsim import import_logic, project_actions  # noqa: E402
FIXTURES = REPO / "tests" / "fixtures"


def _build_project(tmp_path):
    """Escenario copiado + importación con project.json junto al GPKG."""
    proj = tmp_path / "proj"
    scenario = proj / "scenario"
    shutil.copytree(FIXTURES / "scenario_min", scenario)
    gpkg = proj / "esc.gpkg"
    ok, msg, layers = import_logic._do_import(
        str(scenario), "EPSG:2154", str(gpkg))
    assert ok, msg
    assert layers
    return proj, scenario, gpkg


# ------------------------------------------------------------------- parte pura

def test_constantes_y_spec_de_abrir():
    assert project_actions.OPEN_PROJECT_ACTION == "qgis2matsimOpenProject"
    assert project_actions.OPEN_PROJECT_TITLE == "Abrir proyecto…"

    class _Plugin(project_actions.ProjectSetupActions):
        pass

    plugin = _Plugin()
    by_name = {s["object_name"]: s for s in project_actions.action_specs(plugin)}
    spec = by_name[project_actions.OPEN_PROJECT_ACTION]
    assert spec["title"] == "Abrir proyecto…"
    assert spec["slot"] == plugin._open_project
    assert spec["checkable"] is False


def test_import_escribe_project_json_junto_al_gpkg(tmp_path):
    _proj, scenario, gpkg = _build_project(tmp_path)
    session = read_project_meta(str(gpkg))
    assert session.crs == "EPSG:2154" and session.crs_confirmed is True
    assert session.sources["network"] == str(scenario / "network.xml")
    assert session.journal_only is False


def test_export_tras_mover_la_carpeta_del_proyecto(tmp_path):
    """Sin reimportar: el scenario:src absoluto del GPKG queda viejo,
    pero el project.json (relativo) resuelve el escenario movido."""
    proj, _scenario, gpkg = _build_project(tmp_path)
    moved = tmp_path / "movido"
    shutil.move(str(proj), str(moved))

    from qgis2matsim.export_logic import do_export

    ok, msg, summary = do_export(str(moved / "esc.gpkg"), str(tmp_path / "out"))
    assert ok, msg
    assert summary["counts"]["verbatim"] >= 1
    assert (tmp_path / "out" / "network.xml").is_file()
    assert (moved / PROJECT_FILENAME).is_file()


def test_la_accion_abrir_pertenece_al_menu_datos():
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")
    from qgis2matsim import mainPlugin

    datos = dict(mainPlugin.MENU_GROUPS)["Datos"]
    assert project_actions.OPEN_PROJECT_ACTION in datos
    assert datos.index(project_actions.OPEN_PROJECT_ACTION) == datos.index(
        mainPlugin.NEW_PROJECT_ACTION) + 1


# ------------------------------------------------------------- con PyQGIS

def _qgis():
    pytest.importorskip("qgis", reason="requiere QGIS/PyQGIS instalado")
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")


class _Bar:
    def __init__(self):
        self.success, self.warning, self.critical, self.info = [], [], [], []

    def pushSuccess(self, _tag, message):
        self.success.append(message)

    def pushWarning(self, _tag, message):
        self.warning.append(message)

    def pushCritical(self, _tag, message):
        self.critical.append(message)

    def pushInfo(self, _tag, message):
        self.info.append(message)


class _FakePlugin(project_actions.ProjectSetupActions):
    def __init__(self, selection, migrate=True):

        class _Iface:
            def __init__(self):
                self.bar = _Bar()

            def mainWindow(self):
                return None

            def messageBar(self):
                return self.bar

            def mapCanvas(self):
                return None

            def activeLayer(self):
                return None

        self.iface = _Iface()
        self.selection = selection
        self.migrate = migrate
        self.migration_prompts = []

    def _confirm_project_migration(self, parent, gpkg_path):
        self.migration_prompts.append(gpkg_path)
        return self.migrate


def _clear_layers():
    from qgis.core import QgsProject

    QgsProject.instance().removeAllMapLayers()


def test_slot_abre_sin_reimportar_y_deja_editor_exportable(qgis_app, tmp_path, monkeypatch):
    _qgis()
    from qgis.core import QgsProject

    from matsimkit import Scenario
    from qgis2matsim.export_logic import do_export

    proj, _scenario, gpkg = _build_project(tmp_path)
    plugin = _FakePlugin(str(proj))
    monkeypatch.setattr(
        project_actions, "select_project_location",
        lambda parent=None, start_dir="": str(proj))
    _clear_layers()
    try:
        plugin._open_project()

        names = {layer.name() for layer in QgsProject.instance().mapLayers().values()}
        assert {"MATSim nodes", "MATSim links"} <= names
        assert QgsProject.instance().crs().authid() == "EPSG:2154"
        from qgis.core import QgsSettings
        from qgis2matsim.dialogs import KEY_EXPORT_GPKG, KEY_GPKG_PATH
        from qgis2matsim.panel import KEY_VALIDATE_GPKG

        settings = QgsSettings()
        for key in (KEY_GPKG_PATH, KEY_EXPORT_GPKG, KEY_VALIDATE_GPKG):
            assert settings.value(key, "", type=str) == str(gpkg)
        assert plugin.migration_prompts == []  # ya había project.json
        assert any("applied=0" in m for m in plugin.iface.bar.success)

        # Editar+registrar (edit_session journaliza en el mismo GPKG) y
        # exportar a mano, como siempre.
        sc = Scenario.edit_session(str(gpkg))
        try:
            assert sc.edit_attr("network", "l1", "capacity", "3000")
            sc.conn.commit()
        finally:
            sc.close()

        ok, msg, _summary = do_export(str(gpkg), str(tmp_path / "out"))
        assert ok, msg
        assert 'capacity="3000"' in (tmp_path / "out" / "network.xml").read_text(
            encoding="utf-8")
    finally:
        _clear_layers()


def test_slot_migra_gpkg_sin_json_tras_confirmar(qgis_app, tmp_path, monkeypatch):
    _qgis()
    from qgis.core import QgsProject

    proj, _scenario, gpkg = _build_project(tmp_path)
    (proj / PROJECT_FILENAME).unlink()  # proyecto antiguo, solo GPKG
    plugin = _FakePlugin(str(proj), migrate=True)
    monkeypatch.setattr(
        project_actions, "select_project_location",
        lambda parent=None, start_dir="": str(proj))
    _clear_layers()
    try:
        plugin._open_project()

        assert plugin.migration_prompts == [str(gpkg)]
        assert (proj / PROJECT_FILENAME).is_file()
        assert read_project_meta(str(proj)).gpkg_path == str(gpkg)
        names = {layer.name() for layer in QgsProject.instance().mapLayers().values()}
        assert "MATSim links" in names
        assert any("Se creó el project.json" in m
                   for m in plugin.iface.bar.success + plugin.iface.bar.warning)
    finally:
        _clear_layers()


def test_create_project_movido_exporta_sin_reimportar(tmp_path):
    """Bug 1: scenario_dir es la propia carpeta → se guarda "." relativo."""
    import json as _json

    from matsimkit import project_setup
    from qgis2matsim.export_logic import do_export

    paths = project_setup.create_project(str(tmp_path), "p1", "EPSG:2154")
    payload = _json.loads((tmp_path / "p1" / PROJECT_FILENAME).read_text("utf-8"))
    assert payload["scenario_dir"] == "."

    moved = tmp_path / "movido"
    shutil.move(str(tmp_path / "p1"), str(moved))
    gpkg = moved / (Path(paths.gpkg_path).name)
    ok, msg, summary = do_export(str(gpkg), str(tmp_path / "out"))
    assert ok, msg
    assert (tmp_path / "out" / "network.xml").is_file()
    # scenario:src caducado sin existir ya: override sin aviso de obsoleto.
    assert "warnings" not in (summary or {})


def test_export_json_obsoleto_avisa_pero_exports(tmp_path):
    """Bug 7: JSON y GPKG apuntan a carpetas distintas y ambas existen."""
    import json as _json

    from qgis2matsim.export_logic import do_export

    proj, _scenario, gpkg = _build_project(tmp_path)
    copia = proj / "copia"
    shutil.copytree(FIXTURES / "scenario_min", copia)
    payload = _json.loads((proj / PROJECT_FILENAME).read_text(encoding="utf-8"))
    payload["scenario_dir"] = "copia"
    (proj / PROJECT_FILENAME).write_text(_json.dumps(payload), encoding="utf-8")

    ok, msg, summary = do_export(str(gpkg), str(tmp_path / "out"))
    assert ok, msg
    assert "project.json apunta" in msg
    assert summary["warnings"] and "project.json apunta" in summary["warnings"][0]


def test_slot_usa_run_background_cuando_existe(qgis_app, tmp_path, monkeypatch):
    """Bug GUI 10: con TaskHost, el parseo va a work() y las capas a done()."""
    _qgis()
    from qgis.core import QgsProject

    proj, _scenario, _gpkg = _build_project(tmp_path)
    plugin = _FakePlugin(str(proj))
    monkeypatch.setattr(
        project_actions, "select_project_location",
        lambda parent=None, start_dir="": str(proj))
    calls = []

    class _Task:
        def __init__(self):
            self.progress = []

        def setProgress(self, value):
            self.progress.append(value)

    def fake_runner(description, work, done, fail):
        calls.append(description)
        task = _Task()
        try:
            result = work(task)
        except Exception as exc:  # noqa: BLE001 - mismo contrato que QgsTask
            fail(exc)
            return
        assert task.progress == [10, 90]
        done(result)

    plugin._run_background = fake_runner
    _clear_layers()
    try:
        plugin._open_project()
        assert calls == ["Abrir proyecto QGIS2MATSim"]
        names = {layer.name() for layer in QgsProject.instance().mapLayers().values()}
        assert "MATSim links" in names
        assert any("applied=0" in m for m in plugin.iface.bar.success)
    finally:
        _clear_layers()


def _dialog_options(call):
    """Valor de `options` de una llamada a `getExistingDirectory` (mock)."""
    args, kwargs = call
    if len(args) > 3:
        return args[3]
    return kwargs.get("options")


def test_select_project_location_pasa_options_validas(qgis_app, tmp_path):
    """Regresión 0.10.21: el 4º argumento no puede ser None.

    `getExistingDirectory(parent, caption, dir, options)`: pasar None como
    options lanzaba «argument 4 has unexpected type 'NoneType'» en vivo.
    """
    _qgis()
    from qgis.PyQt.QtWidgets import QFileDialog

    from qgis2matsim.qt_compat import as_int

    chosen = str(tmp_path / "proj")
    with mock.patch.object(
            QFileDialog, "getExistingDirectory",
            return_value=chosen) as mocked:
        result = project_actions.select_project_location(
            None, str(tmp_path))
    assert result == chosen
    mocked.assert_called_once()
    args, _kwargs = mocked.call_args
    assert args[2] == str(tmp_path)
    options = _dialog_options(mocked.call_args)
    assert options is not None
    assert as_int(options) & as_int(QFileDialog.Option.ShowDirsOnly)

    with mock.patch.object(
            QFileDialog, "getExistingDirectory", return_value=""):
        assert project_actions.select_project_location(None, "") == ""


def test_slot_abre_con_la_carpeta_elegida_en_el_dialogo(qgis_app, tmp_path):
    """El mock del diálogo devuelve la carpeta y el slot la abre sin
    reimportar, con options válidas (sin el None de 0.10.21)."""
    _qgis()
    from qgis.PyQt.QtWidgets import QFileDialog
    from qgis.core import QgsProject

    from qgis2matsim.qt_compat import as_int

    proj, _scenario, _gpkg = _build_project(tmp_path)
    plugin = _FakePlugin(str(proj))
    _clear_layers()
    try:
        with mock.patch.object(
                QFileDialog, "getExistingDirectory",
                return_value=str(proj)) as mocked:
            plugin._open_project()
        mocked.assert_called_once()
        options = _dialog_options(mocked.call_args)
        assert options is not None
        assert as_int(options) & as_int(QFileDialog.Option.ShowDirsOnly)
        assert plugin.iface.bar.critical == []
        assert plugin.migration_prompts == []
        names = {layer.name()
                 for layer in QgsProject.instance().mapLayers().values()}
        assert {"MATSim nodes", "MATSim links"} <= names
        assert QgsProject.instance().crs().authid() == "EPSG:2154"
        assert any("applied=0" in m for m in plugin.iface.bar.success)
    finally:
        _clear_layers()
