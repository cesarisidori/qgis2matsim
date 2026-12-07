"""Tests de `qgis2matsim/osm_actions.py` y `osm_dialog.py` (requieren PyQGIS).

La conversión se simula con un comando Python real de juguete: escribe
`network.xml` en la carpeta de salida tras un instante y emite líneas por
stdout. No se necesita Java, pt2matsim ni SUMO.
"""

import os
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")
pytest.importorskip("qgis.PyQt.QtCore", reason="requiere PyQGIS instalado")

from qgis2matsim import qt_compat  # noqa: E402

def _options(out_dir):
    from matsimkit.osm_import import OsmConversionOptions

    return OsmConversionOptions(
        tool="pt2matsim", osm_path=str(Path(out_dir) / "map.osm"),
        out_dir=str(out_dir))


def _toy_command(out_dir, *, write_network=True, exit_code=0, sleep_s=0.05):
    """argv de un proceso Python que escribe la salida y termina."""
    lines = [
        "import pathlib, sys, time",
        "out = pathlib.Path(sys.argv[1])",
        "out.mkdir(parents=True, exist_ok=True)",
        "print('iniciando', flush=True)",
        f"time.sleep({sleep_s})",
    ]
    if write_network:
        lines.append(
            "(out / 'network.xml').write_text('<network/>', encoding='utf-8')")
        lines.append("print('red-lista', flush=True)")
    lines.append(f"sys.exit({exit_code})")
    code = "\n".join(lines)
    return [sys.executable, "-u", "-c", code, str(out_dir)]


def _sleep_command(out_dir, seconds=30):
    code = ("import sys, time\n"
            "print('iniciando', flush=True)\n"
            f"time.sleep({seconds})\n"
            "sys.exit(0)\n")
    return [sys.executable, "-u", "-c", code, str(out_dir)]


def _task(out_dir, command, feedback=None):
    from qgis2matsim.osm_actions import OsmConvertTask

    return OsmConvertTask(_options(out_dir),
                          plan_builder=lambda _options: [command],
                          feedback=feedback)


# ------------------------------------------------------------ ejecución


def test_task_convierte_y_detecta_salida(qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    received = []
    task = _task(out_dir, _toy_command(out_dir))
    task.log_line.connect(received.append)
    try:
        assert task.run() is True, task.error_msg
        assert task.finished_ok is True
        assert task.outputs is not None
        assert task.outputs.network == str(out_dir / "network.xml")
        assert task.outputs.transit_schedule is None
        log = "\n".join(task.log_lines)
        assert "iniciando" in log
        assert "red-lista" in log
        assert sys.executable in log
        assert "[fin] red en" in log
        # La señal de log llega al receptor (en el test, mismo hilo).
        assert "iniciando" in received and "red-lista" in received
        assert task.kill_failed is False
    finally:
        task.deleteLater()


def test_task_fallida_reporta_exit_code(qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    command = [sys.executable, "-u", "-c",
               "print('boom', flush=True); raise SystemExit(3)"]
    task = _task(out_dir, command)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "exit code 3" in task.error_msg
        assert "boom" in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def _capture_message_log(monkeypatch):
    from qgis2matsim import osm_actions

    logged = []

    class _Log:
        @staticmethod
        def logMessage(message, *args, **kwargs):
            logged.append(str(message))

    monkeypatch.setattr(osm_actions, "QgsMessageLog", _Log)
    return logged


def test_task_error_de_validacion_no_loguea_traceback(qgis_app, tmp_path,
                                                      monkeypatch):
    from matsimkit.osm_import import OsmImportError
    from qgis2matsim import osm_actions

    logged = _capture_message_log(monkeypatch)

    def builder(_options):
        raise OsmImportError("El .zip GTFS no contiene trips.txt.")

    task = osm_actions.OsmConvertTask(_options(tmp_path / "salida"),
                                      plan_builder=builder)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert task.error_msg == "El .zip GTFS no contiene trips.txt."
        assert logged == [task.error_msg]
        assert "Traceback" not in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_task_salida_bloqueada_no_loguea_traceback(qgis_app, tmp_path,
                                                   monkeypatch):
    from qgis2matsim import osm_actions

    logged = _capture_message_log(monkeypatch)
    out_dir = tmp_path / "salida"
    task = osm_actions.OsmConvertTask(
        _options(out_dir), plan_builder=lambda _options: [
            _toy_command(out_dir)])

    def fail_clear():
        raise RuntimeError("No se pudo reemplazar la salida anterior.")

    task._clear_outputs = fail_clear
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert task.error_msg == "No se pudo reemplazar la salida anterior."
        assert logged == [task.error_msg]
        assert "Traceback" not in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_task_sin_network_es_error_accionable(qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    task = _task(out_dir, _toy_command(out_dir, write_network=False))
    try:
        assert task.run() is False
        assert "sin producir 'network.xml'" in task.error_msg
        assert task.outputs is not None
        assert not task.outputs.has_network
    finally:
        task.deleteLater()


def test_task_cancelada_antes_de_arrancar(qgis_app, tmp_path):
    from qgis.core import QgsFeedback

    out_dir = tmp_path / "salida"
    feedback = QgsFeedback()
    feedback.cancel()
    task = _task(out_dir, _sleep_command(out_dir), feedback=feedback)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "cancelada antes" in task.error_msg
        assert not out_dir.exists() or not any(out_dir.iterdir())
    finally:
        task.deleteLater()


def test_task_cancelacion_en_vuelo_mata_el_proceso(qgis_app, tmp_path):
    from qgis.core import QgsFeedback

    out_dir = tmp_path / "salida"
    feedback = QgsFeedback()
    task = _task(out_dir, _sleep_command(out_dir), feedback=feedback)
    result = {}

    def worker():
        result["ok"] = task.run()

    thread = threading.Thread(target=worker, name="osm-test-task", daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if any("iniciando" in line for line in list(task.log_lines)):
                break
            time.sleep(0.05)
        assert any("iniciando" in line for line in list(task.log_lines))
        feedback.cancel()
        thread.join(20)
        assert not thread.is_alive()
        assert result.get("ok") is False
        assert task.killed is True
        assert task.finished_ok is False
        log = "\n".join(task.log_lines)
        assert "[cancelación]" in log
        # El kill se confirmó (taskkill /T en Windows, SIGKILL en POSIX).
        assert task.kill_failed is False
    finally:
        if thread.is_alive():
            task.cancel()
            thread.join(10)
        task.deleteLater()


# ------------------------------------------------------------- contrato


def test_action_specs_expone_accion_datos():
    from qgis2matsim.osm_actions import (ACTION_TITLE, IMPORT_OSM_ACTION,
                                         action_specs)

    class Plugin:
        def _open_osm_import(self, _checked=False):
            pass

    plugin = Plugin()
    specs = action_specs(plugin)
    assert len(specs) == 1
    spec = specs[0]
    assert spec["title"] == "Importar red desde OSM…"
    assert spec["object_name"] == "qgis2matsimImportOsm"
    assert spec["checkable"] is False
    assert spec["slot"].__self__ is plugin
    assert spec["slot"].__func__.__name__ == "_open_osm_import"
    assert ACTION_TITLE == "Importar red desde OSM…"
    assert IMPORT_OSM_ACTION == "qgis2matsimImportOsm"


def test_dialog_attrs_declara_dialogo():
    from qgis2matsim.osm_actions import DIALOG_ATTRS

    assert "osm_import_dialog" in DIALOG_ATTRS


def test_preload_import_settings_reutiliza_el_pipeline(qgis_app, tmp_path,
                                                       monkeypatch):
    from qgis2matsim import osm_actions

    written = {}

    class _Settings:
        def setValue(self, key, value):
            written[key] = value

    class _Host(osm_actions.OsmImportActions):
        def __init__(self):
            self.iface = None
            self.import_dialog = None
            self.opened = 0

        def _open_import_dialog(self):
            self.opened += 1

    monkeypatch.setattr(osm_actions, "QgsSettings", _Settings)
    host = _Host()
    out_dir = tmp_path / "convertida"
    out_dir.mkdir()

    host._open_import_prefilled(str(out_dir), "EPSG:2154")

    assert host.opened == 1
    assert written["QGIS2MATSim/import/scenario_dir"] == str(out_dir)
    assert written["QGIS2MATSim/import/crs"] == "EPSG:2154"
    assert written["QGIS2MATSim/import/gpkg_path"] == str(out_dir) + ".gpkg"


def test_preload_no_pisa_un_gpkg_existente(qgis_app, tmp_path):
    from qgis2matsim.osm_actions import preload_import_settings

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    (tmp_path / "convertida.gpkg").write_bytes(b"")

    class _Settings:
        def __init__(self):
            self.values = {}

        def setValue(self, key, value):
            self.values[key] = value

    settings = _Settings()
    assert preload_import_settings(settings, str(out_dir), None) == ""
    assert settings.values["QGIS2MATSim/import/gpkg_path"] == ""


# ------------------------------------------------- auto-importación


def _fake_osm_dialog(target, auto):
    """Diálogo mínimo: `exec()` no bloquea y expone target/auto_import."""

    class _Dialog:
        import_target = target

        def __init__(self, iface, parent=None):
            pass

        def exec(self):
            return 0

        def deleteLater(self):
            pass

    if auto is not None:
        _Dialog.auto_import = auto
    return _Dialog


def _auto_import_host():
    from qgis2matsim import osm_actions

    class _Bar:
        def __init__(self):
            self.calls = []

        def pushInfo(self, tag, message):
            self.calls.append(("info", message))

        def pushWarning(self, tag, message):
            self.calls.append(("warning", message))

        def pushCritical(self, tag, message):
            self.calls.append(("critical", message))

        def pushSuccess(self, tag, message):
            self.calls.append(("success", message))

    class _Iface:
        def __init__(self):
            self.bar = _Bar()

        def messageBar(self):
            return self.bar

    class _Host(osm_actions.OsmImportActions):
        def __init__(self):
            self.iface = _Iface()
            self.opened = 0

        def _open_import_dialog(self):
            self.opened += 1

    return _Host()


@pytest.mark.parametrize("auto,expect_auto", [
    (True, True),
    (False, False),
    (None, False),  # fake antiguo sin el atributo
])
def test_open_osm_import_respeta_auto_import(qgis_app, monkeypatch, tmp_path,
                                             auto, expect_auto):
    from qgis2matsim import osm_actions, osm_dialog

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    target = (str(out_dir), "EPSG:2154")
    monkeypatch.setattr(osm_dialog, "OsmImportDialog",
                        _fake_osm_dialog(target, auto))

    class _Host(osm_actions.OsmImportActions):
        def __init__(self):
            self.iface = None
            self.auto_calls = []
            self.prefilled = []
            self.osm_import_dialog = None

        def _auto_import_converted(self, scenario_dir, crs=None):
            self.auto_calls.append((scenario_dir, crs))

        def _open_import_prefilled(self, scenario_dir, crs=None):
            self.prefilled.append((scenario_dir, crs))

    host = _Host()
    host._open_osm_import()
    if expect_auto:
        assert host.auto_calls == [target]
        assert host.prefilled == []
    else:
        assert host.prefilled == [target]
        assert host.auto_calls == []


def test_auto_import_fallback_con_gpkg_existente(qgis_app, tmp_path,
                                                 monkeypatch):
    from qgis2matsim import osm_actions

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    (tmp_path / "convertida.gpkg").write_bytes(b"")
    monkeypatch.setattr(osm_actions, "preload_import_settings",
                        lambda *args, **kwargs: "")

    host = _auto_import_host()
    host._auto_import_converted(str(out_dir), "EPSG:2154")

    assert host.opened == 1
    assert host.osm_auto_import_task is None
    assert any(kind == "info" and "ya existe" in message
               for kind, message in host.iface.bar.calls)


def test_auto_import_fallback_con_escenario_grande(qgis_app, tmp_path,
                                                   monkeypatch):
    from qgis2matsim import import_logic, osm_actions

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    monkeypatch.setattr(osm_actions, "preload_import_settings",
                        lambda *args, **kwargs: "")
    monkeypatch.setattr(import_logic, "large_import_warning",
                        lambda *args, **kwargs: "escenario grande")

    host = _auto_import_host()
    host._auto_import_converted(str(out_dir), "EPSG:2154")

    assert host.opened == 1
    assert host.osm_auto_import_task is None
    assert any(kind == "info" and "confirmación" in message
               for kind, message in host.iface.bar.calls)


def test_auto_import_normal_carga_capas(qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import dialogs, osm_actions

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    monkeypatch.setattr(osm_actions, "preload_import_settings",
                        lambda *args, **kwargs: "")
    added = []

    def _add_gpkg_layers(gpkg_path, layers):
        added.append((gpkg_path, layers))
        return ["mk_nodes"], []

    monkeypatch.setattr(dialogs, "add_gpkg_layers", _add_gpkg_layers)
    tasks = []

    class _TaskManager:
        def addTask(self, task):
            tasks.append(task)

    class _App:
        @staticmethod
        def taskManager():
            return _TaskManager()

    monkeypatch.setattr(osm_actions, "QgsApplication", _App)

    host = _auto_import_host()
    host._auto_import_converted(str(out_dir), "EPSG:2154")

    assert host.opened == 0
    assert len(tasks) == 1
    task = tasks[0]
    expected_gpkg = os.path.normpath(os.path.abspath(str(out_dir))) + ".gpkg"
    assert task.gpkg_path == expected_gpkg
    assert task.crs == "EPSG:2154"
    assert task.overwrite is False
    assert host.osm_auto_import_task is task

    task.layers = ("mk_nodes",)
    task.result_msg = "Red importada."
    task.finished_ok = True
    task.taskCompleted.emit()

    assert added == [(expected_gpkg, ("mk_nodes",))]
    assert host.osm_auto_import_task is None
    assert ("success", "Red importada. Capas cargadas: mk_nodes.") \
        in host.iface.bar.calls


def test_auto_import_no_pisa_una_tarea_en_vuelo(qgis_app, tmp_path,
                                                monkeypatch):
    from qgis2matsim import osm_actions

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    monkeypatch.setattr(osm_actions, "preload_import_settings",
                        lambda *args, **kwargs: "")

    host = _auto_import_host()
    sentinel = object()
    host.osm_auto_import_task = sentinel
    host._auto_import_converted(str(out_dir), "EPSG:2154")

    assert host.osm_auto_import_task is sentinel
    assert host.opened == 1
    assert any(kind == "info" and "en curso" in message
               for kind, message in host.iface.bar.calls)


def test_auto_import_fallida_reporta_critico(qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import osm_actions

    out_dir = tmp_path / "convertida"
    out_dir.mkdir()
    monkeypatch.setattr(osm_actions, "preload_import_settings",
                        lambda *args, **kwargs: "")
    tasks = []

    class _TaskManager:
        def addTask(self, task):
            tasks.append(task)

    class _App:
        @staticmethod
        def taskManager():
            return _TaskManager()

    monkeypatch.setattr(osm_actions, "QgsApplication", _App)

    host = _auto_import_host()
    host._auto_import_converted(str(out_dir), "EPSG:2154")
    task = tasks[0]
    task.finished_ok = False
    task.error_msg = "La red no se pudo materializar."
    task.taskTerminated.emit()

    assert host.osm_auto_import_task is None
    assert ("critical", "La red no se pudo materializar.") \
        in host.iface.bar.calls


# --------------------------------------------------------------- diálogo


def _reset_osm_settings():
    from qgis.core import QgsSettings
    from qgis2matsim.osm_dialog import (KEY_OSM_AUTO_IMPORT, KEY_OSM_FILE,
                                       KEY_OSM_GTFS, KEY_OSM_NETCONVERT,
                                       KEY_OSM_OUT_DIR, KEY_OSM_TOOL)

    settings = QgsSettings()
    settings.setValue(KEY_OSM_TOOL, "pt2matsim")
    for key in (KEY_OSM_FILE, KEY_OSM_OUT_DIR, KEY_OSM_GTFS,
                KEY_OSM_NETCONVERT):
        settings.setValue(key, "")
    settings.remove(KEY_OSM_AUTO_IMPORT)


def test_dialogo_habilita_gtfs_solo_con_pt2matsim(qgis_app, tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    try:
        assert dialog.toolCombo.currentData() == "pt2matsim"
        assert dialog.gtfsWidget.isEnabled()
        assert dialog.jarWidget.isEnabled()
        assert not dialog.netconvertWidget.isEnabled()

        dialog.toolCombo.setCurrentIndex(
            dialog.toolCombo.findData("netconvert"))
        assert not dialog.gtfsWidget.isEnabled()
        assert not dialog.jarWidget.isEnabled()
        assert dialog.netconvertWidget.isEnabled()
    finally:
        dialog.deleteLater()


def test_dialogo_primera_vez_propone_netconvert(qgis_app):
    from qgis.core import QgsSettings
    from qgis2matsim.osm_dialog import KEY_OSM_TOOL, OsmImportDialog

    settings = QgsSettings()
    previous = settings.value(KEY_OSM_TOOL, None, type=str)
    settings.setValue(KEY_OSM_TOOL, "")
    dialog = OsmImportDialog(None)
    try:
        assert dialog.toolCombo.currentData() == "netconvert"
        assert dialog.gtfsWidget.isEnabled() is False
        assert dialog.netconvertWidget.isEnabled() is True
    finally:
        dialog.deleteLater()
        # No recrear la clave si no existía: sería contaminación del perfil.
        if previous is None:
            settings.remove(KEY_OSM_TOOL)
        else:
            settings.setValue(KEY_OSM_TOOL, previous)


def test_dialogo_respeta_la_preferencia_guardada(qgis_app):
    from qgis.core import QgsSettings
    from qgis2matsim.osm_dialog import KEY_OSM_TOOL, OsmImportDialog

    settings = QgsSettings()
    previous = settings.value(KEY_OSM_TOOL, None, type=str)
    settings.setValue(KEY_OSM_TOOL, "pt2matsim")
    dialog = OsmImportDialog(None)
    try:
        assert dialog.toolCombo.currentData() == "pt2matsim"
    finally:
        dialog.deleteLater()
        if previous is None:
            settings.remove(KEY_OSM_TOOL)
        else:
            settings.setValue(KEY_OSM_TOOL, previous)


def test_dialogo_auto_import_marcado_por_defecto(qgis_app):
    from qgis.core import QgsSettings
    from qgis2matsim.osm_dialog import KEY_OSM_AUTO_IMPORT, OsmImportDialog

    settings = QgsSettings()
    previous = settings.value(KEY_OSM_AUTO_IMPORT, None)
    settings.remove(KEY_OSM_AUTO_IMPORT)
    dialog = OsmImportDialog(None)
    try:
        assert dialog.autoImportCheck.isChecked() is True
        assert "Importar la red convertida al terminar" == \
            dialog.autoImportCheck.text()
        assert "diálogo de importación" in dialog.autoImportCheck.toolTip()
    finally:
        dialog.deleteLater()
        if previous is None:
            settings.remove(KEY_OSM_AUTO_IMPORT)
        else:
            settings.setValue(KEY_OSM_AUTO_IMPORT, previous)


def test_dialogo_persiste_auto_import(qgis_app):
    from qgis.core import QgsSettings
    from qgis2matsim.osm_dialog import (KEY_OSM_AUTO_IMPORT, KEY_OSM_CRS,
                                       KEY_OSM_FILE, KEY_OSM_GTFS,
                                       KEY_OSM_JAR, KEY_OSM_JAVA,
                                       KEY_OSM_NETCONVERT, KEY_OSM_OUT_DIR,
                                       KEY_OSM_TOOL, OsmImportDialog)

    # `_save_settings` escribe TODAS las claves OSM: se restauran todas para
    # no contaminar el perfil real del usuario.
    keys = (KEY_OSM_TOOL, KEY_OSM_FILE, KEY_OSM_OUT_DIR, KEY_OSM_GTFS,
            KEY_OSM_CRS, KEY_OSM_JAR, KEY_OSM_JAVA, KEY_OSM_NETCONVERT,
            KEY_OSM_AUTO_IMPORT)
    settings = QgsSettings()
    previous = {key: settings.value(key, None) for key in keys}
    for key in keys:
        settings.remove(key)
    settings.setValue(KEY_OSM_AUTO_IMPORT, False)
    first = OsmImportDialog(None)
    try:
        assert first.autoImportCheck.isChecked() is False
        first.autoImportCheck.setChecked(True)
        first._save_settings()
    finally:
        first.deleteLater()
    second = OsmImportDialog(None)
    try:
        assert second.autoImportCheck.isChecked() is True
        assert settings.value(KEY_OSM_AUTO_IMPORT, None, type=bool) is True
    finally:
        second.deleteLater()
        for key, value in previous.items():
            if value is None:
                settings.remove(key)
            else:
                settings.setValue(key, value)


def test_dialogo_avisa_pbf_y_bloquea_convertir(qgis_app, tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog
    from qgis.PyQt.QtWidgets import QDialogButtonBox

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    try:
        pbf = tmp_path / "map.pbf"
        pbf.write_text("no es osm xml", encoding="utf-8")
        dialog.osmWidget.setFilePath(str(pbf))
        dialog.outWidget.setFilePath(str(tmp_path / "salida"))
        dialog._refresh()
        assert "osmium" in dialog.statusLabel.text()
        ok = dialog.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled()
    finally:
        dialog.deleteLater()


def test_dialogo_entrega_carpeta_al_pipeline_de_importacion(qgis_app,
                                                            tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog
    from matsimkit.osm_import import OsmOutputs

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    out_dir = tmp_path / "convertida"
    out_dir.mkdir()

    class _Task:
        finished_ok = True
        error_msg = ""
        outputs = OsmOutputs(str(out_dir),
                             str(out_dir / "network.xml"), None)

    try:
        dialog._task = _Task()
        dialog._last_crs = "EPSG:2154"
        dialog._handle_finished()
        assert dialog.import_target == (str(out_dir), "EPSG:2154")
        assert dialog.auto_import is True
        assert dialog.result() == qt_compat.ACCEPTED
    finally:
        dialog.deleteLater()


def test_dialogo_entrega_auto_import_desmarcado(qgis_app, tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog
    from matsimkit.osm_import import OsmOutputs

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    out_dir = tmp_path / "convertida"
    out_dir.mkdir()

    class _Task:
        finished_ok = True
        error_msg = ""
        outputs = OsmOutputs(str(out_dir),
                             str(out_dir / "network.xml"), None)

    try:
        dialog.autoImportCheck.setChecked(False)
        dialog._task = _Task()
        dialog._last_crs = "EPSG:2154"
        dialog._handle_finished()
        assert dialog.import_target == (str(out_dir), "EPSG:2154")
        assert dialog.auto_import is False
    finally:
        dialog.deleteLater()


def test_dialogo_shutdown_suelta_la_tarea(qgis_app, tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    task = _task(tmp_path / "salida", _sleep_command(tmp_path / "salida"))
    try:
        dialog._task = task
        dialog.shutdown()
        assert dialog._task is None
    finally:
        dialog.deleteLater()


def test_dialogo_muestra_log_en_vivo(qgis_app):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    try:
        dialog._append_log("primera línea")
        dialog._append_log("red lista")
        text = dialog.logEdit.toPlainText()
        assert "primera línea" in text
        assert "red lista" in text
    finally:
        dialog.deleteLater()


def test_dialogo_cancelacion_reporta_aviso_no_critico(qgis_app, tmp_path):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)

    class _Task:
        finished_ok = False
        killed = True
        error_msg = "Conversión cancelada por el usuario."

    reported = []
    dialog._report = lambda kind, message: reported.append((kind, message))
    try:
        # Si `_handle_finished` no cierra, el resultado sigue siendo Accepted
        # (el default de QDialog es Rejected y no probaría nada).
        dialog.setResult(qt_compat.ACCEPTED)
        dialog._task = _Task()
        dialog._handle_finished()
        assert reported == [("warning", _Task.error_msg)]
        assert dialog._task is None
        assert dialog.result() == qt_compat.REJECTED
    finally:
        dialog.deleteLater()


def test_dialogo_cancelacion_antes_de_arrancar_cierra(qgis_app):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)

    class _Task:
        finished_ok = None
        killed = False
        error_msg = "Conversión cancelada antes de arrancar."

    try:
        dialog.setResult(qt_compat.ACCEPTED)
        dialog._task = _Task()
        dialog._handle_finished()
        assert dialog._task is None
        assert dialog.result() == qt_compat.REJECTED
    finally:
        dialog.deleteLater()


def test_task_reemplaza_salidas_anteriores(qgis_app, tmp_path):
    """Un network.xml viejo no puede dar por buena una conversión fallida."""
    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    stale = out_dir / "network.xml"
    stale.write_text("<network/>", encoding="utf-8")
    schedule = out_dir / "transitSchedule.xml"
    schedule.write_text("<transitSchedule/>", encoding="utf-8")

    task = _task(out_dir, _toy_command(out_dir, write_network=False))
    try:
        assert task.run() is False
        assert not stale.exists()
        assert not schedule.exists()
        assert "sin producir 'network.xml'" in task.error_msg
        assert "se reemplaza" in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_dialogo_bloquea_crs_geografico(qgis_app, tmp_path):
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    try:
        osm = tmp_path / "map.osm"
        osm.write_text("<osm/>", encoding="utf-8")
        dialog.osmWidget.setFilePath(str(osm))
        dialog.outWidget.setFilePath(str(tmp_path / "salida"))
        dialog.crsWidget.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        dialog._refresh()
        assert "geográfico" in dialog.statusLabel.text()
        from qgis.PyQt.QtWidgets import QDialogButtonBox

        ok = dialog.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled()
    finally:
        dialog.deleteLater()


def test_dialogo_netconvert_valida_proj4_antes_de_convertir(qgis_app, tmp_path,
                                                            monkeypatch):
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis.PyQt.QtWidgets import QDialogButtonBox
    from qgis2matsim.osm_dialog import OsmImportDialog
    from matsimkit import osm_import as oi

    _reset_osm_settings()
    monkeypatch.setattr(oi, "check_netconvert", lambda *args, **kwargs: None)

    def no_proj4(crs):
        raise oi.OsmImportError(f"Sin proj4 para '{crs}'.")

    monkeypatch.setattr(oi, "proj4_for_crs", no_proj4)
    dialog = OsmImportDialog(None)
    try:
        dialog.toolCombo.setCurrentIndex(
            dialog.toolCombo.findData("netconvert"))
        osm = tmp_path / "map.osm"
        osm.write_text("<osm/>", encoding="utf-8")
        dialog.osmWidget.setFilePath(str(osm))
        dialog.outWidget.setFilePath(str(tmp_path / "salida"))
        dialog.crsWidget.setCrs(QgsCoordinateReferenceSystem("EPSG:2154"))
        dialog._refresh()
        assert "Sin proj4" in dialog.statusLabel.text()
        ok = dialog.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled()
    finally:
        dialog.deleteLater()


def test_dialogo_gtfs_texto_y_filtro_cuentan_zip_y_carpeta(qgis_app):
    from qgis2matsim.osm_dialog import OsmImportDialog

    _reset_osm_settings()
    dialog = OsmImportDialog(None)
    try:
        label = dialog.gtfsLabel.text()
        tooltip = dialog.gtfsWidget.toolTip()
        for text in (label, tooltip):
            assert ".zip" in text and "carpeta" in text
        filter_text = dialog.gtfsWidget.filter()
        assert "*.zip" in filter_text and "Carpeta GTFS" in filter_text
    finally:
        dialog.deleteLater()


def test_dialogo_sincroniza_netconvert_al_volver_del_asistente(
        qgis_app, monkeypatch):
    """La ruta que el asistente guardó no se pierde: se refleja en el campo.

    Sin esto, «Convertir» escribiría en `KEY_OSM_NETCONVERT` el campo aún
    vacío y borraría la ruta que el asistente acaba de guardar (Hito 13).
    """
    from qgis.core import QgsSettings
    from qgis2matsim import toolchain_assistant
    from qgis2matsim.osm_dialog import KEY_OSM_NETCONVERT, OsmImportDialog

    _reset_osm_settings()
    saved = ["C:/pip/sumo/bin/netconvert.exe"]

    class _FakeAssistant:
        saved_jar = None

        def __init__(self, iface, parent=None, jar="", java="",
                     settings=None):
            self._settings = settings

        def exec(self):
            self._settings.setValue(KEY_OSM_NETCONVERT, saved[0])

        def deleteLater(self):
            pass

    monkeypatch.setattr(toolchain_assistant, "ToolchainAssistantDialog",
                        _FakeAssistant)
    settings = QgsSettings()
    previous = settings.value(KEY_OSM_NETCONVERT, None, type=str)
    dialog = OsmImportDialog(None)
    try:
        dialog.toolCombo.setCurrentIndex(
            dialog.toolCombo.findData("netconvert"))
        dialog._open_toolchain_assistant()
        assert os.path.normcase(dialog.netconvertWidget.filePath()) \
            == os.path.normcase(saved[0])
        assert os.path.normcase(str(settings.value(
            KEY_OSM_NETCONVERT, "", type=str))) == os.path.normcase(saved[0])
    finally:
        dialog.deleteLater()
        if previous is None:
            settings.remove(KEY_OSM_NETCONVERT)
        else:
            settings.setValue(KEY_OSM_NETCONVERT, previous)
