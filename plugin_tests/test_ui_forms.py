"""Carga de los formularios Qt Designer del plugin con `uic.loadUiType`.

Aquí se reproduce el fallo real de F2.2: `dialog_export.ui` declaraba la
propiedad `horizontalHeaderStretchLastSection` en un `QTableWidget`; Designer la
guarda como propiedad y `uic` la traduce a
`setHorizontalHeaderStretchLastSection()`, que no existe en `QTableWidget`, de
modo que `setupUi` lanzaba `AttributeError` al abrir el diálogo.

Los tests de Qt requieren QGIS/PyQGIS: sin él se saltan (`importorskip`) para
que `python -m pytest -q plugin_tests` siga verde en CI. La `QgsApplication`
headless es la fixture `qgis_app` de `conftest.py` (una por sesión). Con QGIS (headless,
`QT_QPA_PLATFORM=offscreen`) instancian los diálogos y el dock reales,
comprueban que `setupUi` no falla y que el estiramiento de la última columna se
aplica desde Python con `horizontalHeader().setStretchLastSection(True)`.
"""

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"
PLUGIN_DIR = PLUGIN_ROOT / "qgis2matsim"
FORMS = ("dialog_import.ui", "dialog_export.ui", "dialog_config.ui",
         "panel_validation.ui", "run_dock.ui")

for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _fake_java(path):
    """`java.exe` falso que también es ejecutable en POSIX.

    `validate_toolchain` real exige el bit +x en Linux/macOS; en Windows
    cualquier archivo vale. Sin el chmod, los flujos del dock y del task
    abortaban antes de llegar a lo que prueba cada test.
    """
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o755)
    return path


def test_forms_do_not_declare_table_stretch_property():
    """La propiedad de Designer no debe volver a los .ui (uic no la resuelve)."""
    for form in FORMS:
        tree = ET.parse(PLUGIN_DIR / form)
        names = [node.get("name") for node in tree.iter("property")]
        assert "horizontalHeaderStretchLastSection" not in names, form


@pytest.mark.parametrize("form", FORMS)
def test_ui_form_loads_with_uic(qgis_app, form):
    """Los tres .ui se dejan cargar por `uic.loadUiType` sin tocar `setupUi`."""
    from qgis.PyQt import uic

    form_class, base_class = uic.loadUiType(str(PLUGIN_DIR / form))
    assert form_class is not None
    assert base_class is not None


def test_import_dialog_setup_ui(qgis_app):
    """`ImportDialog.setupUi` se ejecuta sin `AttributeError`."""
    from qgis2matsim.dialogs import ImportDialog

    dialog = ImportDialog(None)
    try:
        assert dialog.scenarioDirWidget is not None
        assert dialog.buttonBox is not None
    finally:
        dialog.close()


def test_export_dialog_setup_ui_and_stretch_last_section(qgis_app):
    """`ExportDialog.setupUi` carga y la última columna absorbe el ancho."""
    from qgis2matsim.dialogs import ExportDialog

    dialog = ExportDialog(None)
    try:
        header = dialog.filesTable.horizontalHeader()
        assert header.stretchLastSection() is True
    finally:
        dialog.close()


def test_validation_panel_setup_ui_and_stretch_last_section(qgis_app, monkeypatch):
    """El dock F2.3 carga y aplica el stretch de la última columna en código."""
    from qgis2matsim import panel as panel_module

    # Sin `_restore_settings` no se precarga el GPKG del perfil real (ni se
    # lanza un auto-revalidado desde el test): el test solo valida el setupUi.
    monkeypatch.setattr(
        panel_module.ValidationPanel, "_restore_settings", lambda self: None)
    dock = panel_module.ValidationPanel(None)
    try:
        header = dock.findingsTable.horizontalHeader()
        assert header.stretchLastSection() is True
        assert dock.findingsTable.columnCount() == 4
        assert dock.severityCombo.count() == 4
        assert dock.autoRevalidateCheck is not None
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_config_dialog_setup_ui(qgis_app, monkeypatch):
    """F3.0: el formulario del motor carga sin tocar settings reales."""
    from qgis2matsim import dialogs as dialogs_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(dialogs_module, "load_toolchain",
                        lambda _settings: RunConfig())
    dialog = dialogs_module.ConfigDialog(None)
    try:
        assert dialog.javaWidget is not None
        assert dialog.jarWidget is not None
        assert dialog.mainClassEdit.text() == "org.matsim.core.controler.Controler"
        assert dialog.memorySpin.minimum() == 1
        assert dialog.memorySpin.maximum() == 64
        assert dialog.memorySpin.value() == 8
        assert dialog.checkButton.isEnabled() is False  # sin java no se comprueba
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_config_dialog_accept_invalido_no_cierra(qgis_app, monkeypatch):
    """Aceptar sin Java deja un error inline y no escribe settings."""
    from qgis2matsim import dialogs as dialogs_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(dialogs_module, "load_toolchain",
                        lambda _settings: RunConfig())
    written = {}
    monkeypatch.setattr(dialogs_module, "save_toolchain",
                        lambda settings, config: written.update(config=config))
    dialog = dialogs_module.ConfigDialog(None)
    try:
        dialog.javaWidget.setFilePath("")
        dialog.jarWidget.setFilePath("")
        dialog.accept()
        assert "Java" in dialog.errorLabel.text()
        assert not dialog.errorLabel.isHidden()
        assert "config" not in written
        assert dialog.result() == 0  # no se cerró con Accepted
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_run_panel_setup_ui(qgis_app, monkeypatch):
    """F3.1: el dock de ejecución carga, log read-only y cola acotada."""
    from qgis2matsim import run_panel as run_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(run_module.RunPanel, "_restore_settings",
                        lambda self: None)
    monkeypatch.setattr(run_module, "load_toolchain",
                        lambda _settings: RunConfig())
    dock = run_module.RunPanel(None)
    try:
        assert dock.runConfigWidget is not None
        assert dock.outputWidget is not None
        assert dock.cleanOutputCheck.isChecked() is True
        assert dock.cleanOutputCheck.text() == "Limpiar carpeta de salida"
        assert dock.logView.isReadOnly() is True
        assert dock.logView.maximumBlockCount() == 5000
        assert dock.cancelButton.isEnabled() is False
        assert dock.openOutputButton.isEnabled() is False
    finally:
        dock.shutdown()
        dock.deleteLater()


# ------------------------------------------- F3 cierre (audit): ejecución


class _FakeMessageBar:
    """Registra los avisos que el dock manda a la barra de mensajes."""

    def __init__(self):
        self.calls = []

    def pushCritical(self, tag, message):
        self.calls.append(("critical", message))

    def pushWarning(self, tag, message):
        self.calls.append(("warning", message))

    def pushSuccess(self, tag, message):
        self.calls.append(("success", message))


class _FakeIface:
    """`iface` mínimo: acciones, docks y barra de mensajes registradas."""

    def __init__(self):
        self.bar = _FakeMessageBar()
        self.menu_actions = []
        self.toolbar_actions = []
        self.docks = []

    def mainWindow(self):
        return None

    def addPluginToMenu(self, menu, action):
        self.menu_actions.append(action)

    def removePluginMenu(self, menu, action):
        pass

    def addToolBarIcon(self, action):
        self.toolbar_actions.append(action)

    def removeToolBarIcon(self, action):
        pass

    def addDockWidget(self, area, dock):
        self.docks.append(dock)

    def removeDockWidget(self, dock):
        pass

    def messageBar(self):
        return self.bar


class _FinishedTask:
    """Tarea ya terminada con la misma interfaz de reporte que la real."""

    def __init__(self, *, killed=False, finished_ok=False, exit_code=None,
                 error_msg="", orphan_pid=0, kill_failed=False,
                 duration_s=1.5, output_dir="", exit_status=""):
        self.killed = killed
        self.finished_ok = finished_ok
        self.exit_code = exit_code
        self.exit_status = exit_status
        self.error_msg = error_msg
        self.orphan_pid = orphan_pid
        self.kill_failed = kill_failed
        self.duration_s = duration_s
        self.output_dir = output_dir

    def log_since(self, index):
        return [], 0, 0


def _panel_with_fake_iface(monkeypatch):
    from qgis2matsim import run_panel as run_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(run_module.RunPanel, "_restore_settings",
                        lambda self: None)
    monkeypatch.setattr(run_module, "load_toolchain",
                        lambda _settings: RunConfig())
    iface = _FakeIface()
    return run_module, run_module.RunPanel(iface), iface


def test_run_panel_reporta_huerfano_como_critico(qgis_app, monkeypatch):
    """Un kill no confirmado con pid vivo sale en la barra, no solo en el log."""
    _module, dock, iface = _panel_with_fake_iface(monkeypatch)
    try:
        dock._task = _FinishedTask(killed=True, orphan_pid=4321,
                                   kill_failed=True)
        dock._handle_finished()
        assert [kind for kind, _ in iface.bar.calls] == ["critical"]
        message = iface.bar.calls[0][1]
        assert "4321" in message and "NO se pudo confirmar" in message
        assert "árbol de procesos terminado" not in message
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_run_panel_cancelada_en_cola_no_es_fallo(qgis_app, monkeypatch):
    """`finished_ok is None` (Queued cancelada) se reporta como cancelación."""
    _module, dock, iface = _panel_with_fake_iface(monkeypatch)
    try:
        dock._task = _FinishedTask(killed=False, finished_ok=None,
                                   exit_code=None, duration_s=0.0)
        dock._handle_finished()
        assert [kind for kind, _ in iface.bar.calls] == ["warning"]
        assert "no llegó a arrancar" in iface.bar.calls[0][1]
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_run_panel_rechaza_segunda_ejecucion(qgis_app, monkeypatch):
    """Guard `_ACTIVE_RUN`: no se lanza un segundo JVM mientras muere el primero."""
    run_module, dock, iface = _panel_with_fake_iface(monkeypatch)

    class _DetachedTask:
        pid = 4321

        def isActive(self):
            return True

    monkeypatch.setitem(run_module._ACTIVE_RUN, "task", _DetachedTask())
    monkeypatch.setitem(run_module._ACTIVE_RUN, "pid", 4321)
    try:
        dock._start_run()
        assert dock._task is None
        assert "4321" in dock.statusLabel.text()
        assert "Ya hay una simulación" in dock.statusLabel.text()
        assert [kind for kind, _ in iface.bar.calls] == ["warning"]
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_run_simulation_task_log_acotado(qgis_app):
    """Deque del worker: no crece sin límite y el delta absoluto no se rompe."""
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import RunConfig

    task = tasks_module.RunSimulationTask(RunConfig(
        java="java", jar="matsim.jar", mainclass="Main", memory_gb=8,
        config="config.xml", output="salida"))
    try:
        for index in range(tasks_module.LOG_MAX_LINES + 5):
            task._append_line(f"linea {index}")
        assert len(task.log_lines) == tasks_module.LOG_MAX_LINES
        assert task.log_total == tasks_module.LOG_MAX_LINES + 5
        assert task.log_dropped == 5

        chunk, next_index, skipped = task.log_since(0)
        assert (skipped, next_index) == (5, task.log_total)
        assert len(chunk) == tasks_module.LOG_MAX_LINES
        assert chunk[0] == "linea 5"

        # Sin líneas nuevas no hay delta; con una nueva solo llega esa.
        assert task.log_since(next_index) == ([], next_index, 0)
        task._append_line("extra")
        assert task.log_since(next_index) == (["extra"], next_index + 1, 0)
    finally:
        task.deleteLater()


class _FakeProcess:
    """QProcess que arranca y termina con éxito sin ejecutar nada."""

    MergedChannels = 0
    NotRunning = 0
    NormalExit = 0

    def setProcessChannelMode(self, mode):
        self.mode = mode

    def start(self, program, arguments):
        self.program, self.arguments = program, arguments

    def waitForStarted(self, timeout):
        return True

    def processId(self):
        return 0

    def state(self):
        return self.NotRunning

    def waitForReadyRead(self, timeout):
        return False

    def readAll(self):
        return b""

    def waitForFinished(self, timeout):
        return True

    def exitCode(self):
        return 0

    def exitStatus(self):
        return self.NormalExit

    def errorString(self):
        return ""

    def kill(self):
        pass


def test_run_simulation_task_inyecta_config_y_limpia_temporal(
        qgis_app, tmp_path, monkeypatch):
    """Flujo real del task sin Java: copia temporal → argv → borrado en finally."""
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import DEFAULT_MAIN_CLASS, RunConfig

    monkeypatch.setattr(tasks_module, "QProcess", _FakeProcess)

    fixture = REPO / "tests" / "fixtures" / "scenario_min" / "config.xml"
    config = tmp_path / "config.xml"
    config.write_bytes(fixture.read_bytes())
    original = config.read_bytes()
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    output = tmp_path / "salida"

    task = tasks_module.RunSimulationTask(RunConfig(
        java=str(java), jar=str(jar), mainclass=DEFAULT_MAIN_CLASS,
        memory_gb=8, config=str(config), output=str(output)))
    try:
        assert task.run() is True
        assert task.finished_ok is True
        assert task.command[-1] == task.patched_config_path
        assert task.command[5] == task.patched_config_path
        assert "--config" not in task.command
        assert "--output" not in task.command
        assert os.path.basename(task.patched_config_path).startswith("config-")
        # `finally` borró la copia; el original sigue byte-idéntico.
        assert not os.path.exists(task.patched_config_path)
        assert list(tmp_path.glob("config-*.xml")) == []
        assert config.read_bytes() == original
        log = "\n".join(task.log_lines)
        assert "[config] " in log
        assert "$ " in log
        assert "[temp] copia temporal eliminada" in log
    finally:
        task.deleteLater()


def test_run_simulation_task_limpia_salida_y_genera_viz(
        qgis_app, tmp_path, monkeypatch):
    """F3.2: `overwriteFiles` en la copia y `viz-links` mínimo tras exit 0."""
    from qgis2matsim import run_logic, tasks as tasks_module

    monkeypatch.setattr(tasks_module, "QProcess", _FakeProcess)

    fixture = REPO / "tests" / "fixtures" / "scenario_min" / "config.xml"
    config = tmp_path / "config.xml"
    config.write_bytes(fixture.read_bytes())
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    output = tmp_path / "salida"
    output.mkdir()
    (output / "output_network.xml.gz").write_bytes(b"")

    task = tasks_module.RunSimulationTask(run_logic.RunConfig(
        java=str(java), jar=str(jar), mainclass=run_logic.DEFAULT_MAIN_CLASS,
        memory_gb=8, config=str(config), output=str(output),
        clean_output=True))
    try:
        assert task.run() is True
        log = "\n".join(task.log_lines)
        assert f"overwriteFiles={run_logic.OVERWRITE_DELETE}" in log
        viz = output / run_logic.SIMWRAPPER_VIZ_FILENAME
        assert viz.is_file()
        assert "network: 'output_network.xml.gz'" in viz.read_text(
            encoding="utf-8")
        assert "[viz] viz de SimWrapper generado" in log
    finally:
        task.deleteLater()


def test_run_simulation_task_fallida_no_genera_viz(
        qgis_app, tmp_path, monkeypatch):
    """Sin exit code 0 no hay viz: solo se genera para una corrida correcta."""
    from qgis2matsim import run_logic, tasks as tasks_module

    class _FakeFailingProcess(_FakeProcess):
        def exitCode(self):
            return 1

    monkeypatch.setattr(tasks_module, "QProcess", _FakeFailingProcess)
    output = tmp_path / "salida"
    output.mkdir()
    (output / "output_network.xml.gz").write_bytes(b"")
    task = tasks_module.RunSimulationTask(run_logic.RunConfig(
        java=str(tmp_path / "java.exe"), jar=str(tmp_path / "matsim.jar"),
        mainclass=run_logic.DEFAULT_MAIN_CLASS,
        config=str(REPO / "tests" / "fixtures" / "scenario_min" / "config.xml"),
        output=str(output), clean_output=True))
    try:
        assert task.run() is False
        assert not (output / run_logic.SIMWRAPPER_VIZ_FILENAME).exists()
        assert "[viz]" not in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_run_simulation_task_sin_red_no_genera_viz(
        qgis_app, tmp_path, monkeypatch):
    """Exit 0 sin `output_network`: se informa en el log y no hay YAML."""
    from qgis2matsim import run_logic, tasks as tasks_module

    monkeypatch.setattr(tasks_module, "QProcess", _FakeProcess)
    config = tmp_path / "config.xml"
    config.write_bytes(
        (REPO / "tests" / "fixtures" / "scenario_min" / "config.xml").read_bytes())
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    output = tmp_path / "salida"
    task = tasks_module.RunSimulationTask(run_logic.RunConfig(
        java=str(java), jar=str(jar),
        mainclass=run_logic.DEFAULT_MAIN_CLASS,
        config=str(config), output=str(output), clean_output=True))
    try:
        assert task.run() is True
        log = "\n".join(task.log_lines)
        assert "[viz] No se encontró ningún *output_network.xml*" in log
        assert not (output / run_logic.SIMWRAPPER_VIZ_FILENAME).exists()
    finally:
        task.deleteLater()


def test_run_simulation_task_bloquea_salida_que_borraria_el_escenario(
        qgis_app, tmp_path, monkeypatch):
    """Segunda barrera: el task no arranca si limpiar salida borraría el config."""
    from qgis2matsim import run_logic, tasks as tasks_module

    class _NoProcess:
        def __init__(self):
            raise AssertionError("no debe crearse QProcess")

    monkeypatch.setattr(tasks_module, "QProcess", _NoProcess)
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    config = tmp_path / "config.xml"
    config.write_text("<config/>", encoding="utf-8")
    task = tasks_module.RunSimulationTask(run_logic.RunConfig(
        java=str(java), jar=str(jar), mainclass=run_logic.DEFAULT_MAIN_CLASS,
        memory_gb=8, config=str(config), output=str(tmp_path),
        clean_output=True))
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "borraría el escenario" in "\n".join(task.log_lines)
        assert config.is_file()  # el escenario sigue intacto
    finally:
        task.deleteLater()


def test_run_panel_pregunta_por_resultados_solo_al_completar(
        qgis_app, tmp_path, monkeypatch):
    """F3.2: el diálogo de fin sale en el slot y solo con `kind == "ok"`."""
    run_module, dock, _iface = _panel_with_fake_iface(monkeypatch)
    asked = []
    opened = []

    monkeypatch.setattr(
        run_module.RunPanel, "_open_output", lambda self: opened.append(1))
    try:
        monkeypatch.setattr(
            run_module.QMessageBox, "question",
            lambda *args, **kwargs: (asked.append(args),
                                     run_module.QMessageBox.StandardButton.Yes)[1])
        dock._task = _FinishedTask(finished_ok=True, exit_code=0,
                                   output_dir=str(tmp_path))
        dock._handle_finished()
        assert len(asked) == 1
        assert "¿Quieres ver los resultados?" in asked[0][2]
        assert opened == [1]

        # «No» cierra sin abrir nada.
        monkeypatch.setattr(
            run_module.QMessageBox, "question",
            lambda *args, **kwargs: run_module.QMessageBox.StandardButton.No)
        dock._task = _FinishedTask(finished_ok=True, exit_code=0,
                                   output_dir=str(tmp_path))
        dock._handle_finished()
        assert opened == [1]

        # Directorio inexistente: no hay nada que abrir, ni se pregunta.
        asked.clear()
        monkeypatch.setattr(
            run_module.QMessageBox, "question",
            lambda *args, **kwargs: asked.append(args))
        dock._task = _FinishedTask(finished_ok=True, exit_code=0,
                                   output_dir=str(tmp_path / "no-existe"))
        dock._handle_finished()
        assert asked == []
        assert opened == [1]

        # Cancelada o fallida: NO se pregunta (basta el statusLabel).
        dock._task = _FinishedTask(killed=True, finished_ok=False,
                                   output_dir=str(tmp_path))
        dock._handle_finished()
        dock._task = _FinishedTask(finished_ok=False, exit_code=2,
                                   error_msg="falló", output_dir=str(tmp_path))
        dock._handle_finished()
        assert asked == []
        assert opened == [1]
    finally:
        dock.shutdown()
        dock.deleteLater()


def _recorder_panel(monkeypatch, tmp_path):
    """Dock con un `RunSimulationTask` grabador: sin Java ni task manager real.

    Devuelve ``(run_module, dock, recorded, tasks)``. El config, java y jar
    existen (la validación real pasa) y `addTask` solo anota la tarea.
    """
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import RunConfig

    run_module, dock, _iface = _panel_with_fake_iface(monkeypatch)
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    config = tmp_path / "config.xml"
    config.write_text("<config/>", encoding="utf-8")

    class _RecorderTask(tasks_module.QgsTask):
        """QgsTask que solo registra la configuración recibida."""

        def __init__(self, run_config, feedback=None):
            super().__init__("fake")
            self.run_config = run_config

        def run(self):
            return False

    recorded = {}
    tasks = []

    def _make_task(run_config, feedback=None):
        recorded["config"] = run_config
        task = _RecorderTask(run_config, feedback)
        tasks.append(task)
        return task

    class _FakeTaskManager:
        def addTask(self, task):
            self.task = task

    class _FakeApplication:
        @staticmethod
        def taskManager():
            return _FakeTaskManager()

    monkeypatch.setattr(run_module, "RunSimulationTask", _make_task)
    monkeypatch.setattr(run_module, "_register_active_run", lambda task: None)
    monkeypatch.setattr(run_module, "save_run_paths", lambda *a: None)
    monkeypatch.setattr(run_module, "QgsApplication", _FakeApplication)
    # El pre-chequeo de memoria no debe depender de la máquina ni abrir un
    # modal real en offscreen: los tests dedicados lo stubean por su cuenta.
    monkeypatch.setattr(
        run_module, "estimate_scenario_gb",
        lambda path: (4.0, "100 agentes, ~4.0 GB recomendados"))
    monkeypatch.setattr(run_module, "available_ram_mb", lambda: 65536)
    monkeypatch.setattr(
        run_module, "load_toolchain",
        lambda _settings: RunConfig(java=str(java), jar=str(jar),
                                    mainclass="Main", memory_gb=8))
    dock.runConfigWidget.setFilePath(str(config))
    return run_module, dock, recorded, tasks


def test_run_panel_pasa_el_checkbox_al_task(qgis_app, tmp_path, monkeypatch):
    """El estado del checkbox viaja al `RunConfig` del task (sin Java)."""
    run_module, dock, recorded, tasks = _recorder_panel(monkeypatch, tmp_path)
    try:
        dock.outputWidget.setFilePath(str(tmp_path / "salida"))
        dock.cleanOutputCheck.setChecked(False)
        dock._start_run()
        assert recorded["config"].clean_output is False

        dock._task = None  # libera el dock para la segunda pasada
        dock.cleanOutputCheck.setChecked(True)
        dock._start_run()
        assert recorded["config"].clean_output is True
    finally:
        dock._task = None
        dock.shutdown()
        for task in tasks:
            task.deleteLater()
        dock.deleteLater()


def test_run_panel_confirma_el_borrado_de_la_salida(qgis_app, tmp_path,
                                                    monkeypatch):
    """CRÍTICO: con «Limpiar salida» y carpeta con contenido se pide confirmar."""
    run_module, dock, recorded, tasks = _recorder_panel(monkeypatch, tmp_path)
    output = tmp_path / "salida"
    output.mkdir()
    (output / "corrida-anterior.txt").write_text("datos", encoding="utf-8")
    asked = []

    def _answer(button):
        def _warning(parent, title, text, *args, **kwargs):
            asked.append(text)
            return button
        return _warning

    try:
        dock.outputWidget.setFilePath(str(output))
        dock.cleanOutputCheck.setChecked(True)

        # «No»: aborta sin crear el task y sin tocar la carpeta.
        monkeypatch.setattr(run_module.QMessageBox, "warning",
                            _answer(run_module.QMessageBox.StandardButton.No))
        dock._start_run()
        assert asked and str(output) in asked[0]
        assert "MATSim borrará TODO el contenido" in asked[0]
        assert "config" not in recorded
        assert dock._task is None
        assert (output / "corrida-anterior.txt").is_file()
        assert "cancelada" in dock.statusLabel.text()

        # «Sí»: arranca (el task grabador) con clean_output=True.
        asked.clear()
        monkeypatch.setattr(run_module.QMessageBox, "warning",
                            _answer(run_module.QMessageBox.StandardButton.Yes))
        dock._start_run()
        assert asked and recorded["config"].clean_output is True
        assert dock._task is not None

        # Directorio vacío: no se pregunta nada.
        dock._task = None
        empty = tmp_path / "vacia"
        empty.mkdir()
        asked.clear()
        monkeypatch.setattr(
            run_module.QMessageBox, "warning",
            lambda *a, **k: asked.append(a) or
            run_module.QMessageBox.StandardButton.No)
        dock.outputWidget.setFilePath(str(empty))
        dock._start_run()
        assert asked == []
        assert dock._task is not None
    finally:
        dock._task = None
        dock.shutdown()
        for task in tasks:
            task.deleteLater()
        dock.deleteLater()


def test_run_panel_bloquea_salida_que_borraria_el_escenario(qgis_app, tmp_path,
                                                           monkeypatch):
    """CRÍTICO: salida == directorio del config + limpiar ⇒ ni confirmación."""
    run_module, dock, recorded, tasks = _recorder_panel(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: asked.append(a) or
        run_module.QMessageBox.StandardButton.Yes)
    try:
        dock.outputWidget.setFilePath(str(tmp_path))  # el config vive aquí
        dock.cleanOutputCheck.setChecked(True)
        dock._start_run()
        assert asked == []
        assert "config" not in recorded
        assert dock._task is None
        assert "borraría el escenario" in dock.statusLabel.text()
    finally:
        dock._task = None
        dock.shutdown()
        for task in tasks:
            task.deleteLater()
        dock.deleteLater()


# ------------------------------------------- pre-chequeo de memoria del dock


def _panel_for_memory(monkeypatch, estimated=(4.0, "100 agentes, ~4.0 GB "
                                             "recomendados"), avail=65536):
    """Dock con estimación y RAM libre controladas (sin depender de la máquina)."""
    run_module, dock, _iface = _panel_with_fake_iface(monkeypatch)
    monkeypatch.setattr(run_module, "estimate_scenario_gb",
                        lambda path: estimated)
    monkeypatch.setattr(run_module, "available_ram_mb", lambda: avail)
    return run_module, dock


def test_confirm_memory_sin_avisos_no_pregunta(qgis_app, monkeypatch):
    run_module, dock = _panel_for_memory(monkeypatch)
    asked = []
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: asked.append(a) or
        run_module.QMessageBox.StandardButton.Yes)
    try:
        assert dock._confirm_memory("config.xml", 8) is True
        assert asked == []
        assert dock._memory_notice == ""
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_confirm_memory_pregunta_y_lanza_con_si(qgis_app, monkeypatch):
    run_module, dock = _panel_for_memory(
        monkeypatch, estimated=(16.0, "1000 agentes, ~16.0 GB recomendados"))
    asked = []
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: asked.append(a) or
        run_module.QMessageBox.StandardButton.Yes)
    try:
        assert dock._confirm_memory("config.xml", 8) is True
        assert asked and "¿Lanzar la simulación igual?" in asked[0][2]
        assert "estimada para el escenario" in asked[0][2]
        assert "estimada para el escenario" in dock._memory_notice
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_confirm_memory_no_aborta_y_recicla_el_aviso(qgis_app, tmp_path,
                                                     monkeypatch):
    """«No» aborta el lanzamiento y el statusLabel repite el aviso real."""
    run_module, dock, recorded, tasks = _recorder_panel(monkeypatch, tmp_path)
    monkeypatch.setattr(
        run_module, "estimate_scenario_gb",
        lambda path: (16.0, "1000 agentes, ~16.0 GB recomendados"))
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: run_module.QMessageBox.StandardButton.No)
    try:
        dock.outputWidget.setFilePath(str(tmp_path / "salida"))
        dock._start_run()
        assert "config" not in recorded
        assert dock._task is None
        status = dock.statusLabel.text()
        assert "Ejecución cancelada" in status
        # Recicla el aviso real (memoria menor que la estimada).
        assert "estimada para el escenario" in status
    finally:
        dock._task = None
        dock.shutdown()
        for task in tasks:
            task.deleteLater()
        dock.deleteLater()


def test_confirm_memory_fallo_de_estimacion_lanza_igual(qgis_app, monkeypatch):
    run_module, dock = _panel_for_memory(monkeypatch)
    asked = []

    def _boom(_path):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_module, "estimate_scenario_gb", _boom)
    monkeypatch.setattr(run_module, "available_ram_mb", lambda: 65536)
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: asked.append(a) or
        run_module.QMessageBox.StandardButton.Yes)
    try:
        assert dock._confirm_memory("config.xml", 8) is True
        assert asked == []  # sin estimación y con RAM de sobra: no hay aviso
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_confirm_memory_sigue_chequeando_la_ram_si_falla_la_estimacion(
        qgis_app, monkeypatch):
    """Chequeos independientes: un fallo de estimación no silencia la RAM."""
    run_module, dock = _panel_for_memory(monkeypatch, avail=2048)

    def _boom(_path):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_module, "estimate_scenario_gb", _boom)
    asked = []
    monkeypatch.setattr(
        run_module.QMessageBox, "warning",
        lambda *a, **k: asked.append(a) or
        run_module.QMessageBox.StandardButton.No)
    try:
        assert dock._confirm_memory("config.xml", 8) is False
        assert asked and "2048 MB" in asked[0][2]
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_run_panel_controles_se_reactivan_en_las_cuatro_salidas(
        qgis_app, tmp_path, monkeypatch):
    """Tras cualquier cierre el dock vuelve a estar listo para otra corrida."""
    run_module, dock, _iface = _panel_with_fake_iface(monkeypatch)
    output = tmp_path / "salida"
    output.mkdir()
    outs = [
        _FinishedTask(finished_ok=True, exit_code=0, output_dir=str(output)),
        _FinishedTask(killed=True, orphan_pid=1234, kill_failed=True,
                      output_dir=str(output)),
        _FinishedTask(finished_ok=False, exit_code=2, error_msg="falló",
                      output_dir=str(output)),
        _FinishedTask(killed=False, finished_ok=None, exit_code=None,
                      duration_s=0.0),
    ]
    monkeypatch.setattr(run_module.RunPanel, "_offer_results",
                        lambda self, path: None)
    try:
        for task in outs:
            dock._task = task
            dock._handle_finished()
            assert dock._task is None
            assert dock.runButton.isEnabled() is True
            assert dock.runConfigWidget.isEnabled() is True
            assert dock.outputWidget.isEnabled() is True
            assert dock.cleanOutputCheck.isEnabled() is True
            assert dock.configButton.isEnabled() is True
            assert dock.cancelButton.isEnabled() is False
            assert dock._timer.isActive() is False
    finally:
        dock.shutdown()
        dock.deleteLater()


def test_run_panel_open_output_ramas(qgis_app, tmp_path, monkeypatch):
    """«Abrir salida»: True no avisa; False deja warning en la barra."""
    run_module, dock, iface = _panel_with_fake_iface(monkeypatch)
    output = tmp_path / "salida"
    output.mkdir()
    opened = []

    class _FakeUrl:
        def __init__(self, path):
            self.path = path

        @staticmethod
        def fromLocalFile(path):
            return _FakeUrl(path)

    class _FakeDesktop:
        answer = True

        @staticmethod
        def openUrl(url):
            opened.append(url.path)
            return _FakeDesktop.answer

    monkeypatch.setattr(run_module, "QUrl", _FakeUrl)
    monkeypatch.setattr(run_module, "QDesktopServices", _FakeDesktop)
    try:
        dock._last_output = str(output)
        _FakeDesktop.answer = True
        dock._open_output()
        assert opened == [str(output)]
        assert iface.bar.calls == []

        _FakeDesktop.answer = False
        dock._open_output()
        assert [kind for kind, _ in iface.bar.calls] == ["warning"]
        assert "No se pudo abrir" in iface.bar.calls[0][1]

        # Directorio inexistente: no se intenta abrir y se explica.
        iface.bar.calls.clear()
        dock._last_output = str(tmp_path / "no-existe")
        dock._open_output()
        assert opened == [str(output), str(output)]
        assert "todavía no existe" in dock.statusLabel.text()
    finally:
        dock.shutdown()
        dock.deleteLater()


# ---------------------------------------------- diagnóstico OOM en el task


def _report_task(tmp_path):
    """`RunSimulationTask` sin arrancar Java: solo se prueba `_report_end`."""
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import DEFAULT_MAIN_CLASS, RunConfig

    return tasks_module.RunSimulationTask(RunConfig(
        java="java", jar="matsim.jar", mainclass=DEFAULT_MAIN_CLASS,
        config=str(tmp_path / "config.xml"),
        output=str(tmp_path / "salida")))


def test_report_end_fallo_oom_deja_la_linea_en_el_log(qgis_app, tmp_path):
    """Exit 137 + crash es OOM-probable en cualquier plataforma."""
    task = _report_task(tmp_path)
    try:
        task.exit_code, task.exit_status, task.duration_s = 137, "crash", 3.0
        assert task._report_end() is False
        log = "\n".join(task.log_lines)
        assert "[OOM]" in log
        assert "probablemente" in log
    finally:
        task.deleteLater()


def test_report_end_sigkill_9_deja_la_linea_oom(qgis_app, tmp_path,
                                                monkeypatch):
    """Exit 9 + crash (SIGKILL del kernel) ⇒ línea [OOM] en el log del dock."""
    from qgis2matsim import tasks as tasks_module

    task = _report_task(tmp_path)
    try:
        # `_report_end` decide la plataforma con `os.name`: se simula POSIX
        # para probar la rama SIGKILL también en Windows.
        monkeypatch.setattr(tasks_module.os, "name", "posix")
        task.exit_code, task.exit_status, task.duration_s = 9, "crash", 3.0
        assert task._report_end() is False
        log = "\n".join(task.log_lines)
        assert "[OOM]" in log
        assert "dmesg" in log  # la confirmación POSIX viaja en el diagnóstico
    finally:
        task.deleteLater()


def test_report_end_cancelado_o_exitoso_sin_linea_oom(qgis_app, tmp_path):
    task = _report_task(tmp_path)
    try:
        task.killed = True
        task.exit_code, task.exit_status = 137, "crash"
        assert task._report_end() is False
        assert "[OOM]" not in "\n".join(task.log_lines)

        task.killed = False
        task.exit_code, task.exit_status = 0, "normal"
        assert task._report_end() is True
        assert "[OOM]" not in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_finalize_blindado_limpia_el_temporal_sin_propagar(
        qgis_app, tmp_path, monkeypatch):
    """Un fallo del `finally` no propaga y el temporal se borra igual."""
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import DEFAULT_MAIN_CLASS, RunConfig

    task = tasks_module.RunSimulationTask(RunConfig(
        java=str(tmp_path / "java.exe"), jar=str(tmp_path / "matsim.jar"),
        mainclass=DEFAULT_MAIN_CLASS,
        config=str(tmp_path / "config.xml"),
        output=str(tmp_path / "salida")))
    patched = tmp_path / "config-deadbeef.xml"
    patched.write_text("<config/>", encoding="utf-8")
    task.patched_config_path = str(patched)
    try:
        def _boom(self, process):
            raise RuntimeError("objeto C++ ya destruido")

        monkeypatch.setattr(
            tasks_module.RunSimulationTask, "_cleanup_process", _boom)
        task._finalize(object())  # no propaga aunque la limpieza reviente
        assert not patched.exists()  # el borrado va en el finally interno
        log = "\n".join(task.log_lines)
        assert "No se pudo terminar el proceso MATSim" in log
        assert "[temp] copia temporal eliminada" in log

        # `os.remove` imposible (un directorio): se registra en el log y no
        # se propaga (PermissionError en Windows, IsADirectoryError en POSIX).
        blocked = tmp_path / "no-borrable"
        blocked.mkdir()
        task.patched_config_path = str(blocked)
        task._finalize(None)
        assert blocked.is_dir()
        log = "\n".join(task.log_lines)
        assert "temporal no eliminado" in log
    finally:
        task.deleteLater()


def test_about_to_quit_cancela_y_se_desconecta(qgis_app):
    """`aboutToQuit` llama al dock y se desconecta en `unload`."""
    from qgis.core import QgsApplication
    from qgis2matsim.mainPlugin import MatsimPlugin

    class _FakeSignal:
        def disconnect(self, slot):
            pass

    class _FakeDock:
        visibilityChanged = _FakeSignal()

        def __init__(self):
            self.shutdowns = 0

        def shutdown(self):
            self.shutdowns += 1

        def deleteLater(self):
            pass

    plugin = MatsimPlugin(_FakeIface())
    plugin.initGui()
    assert plugin.about_to_quit_connected is True
    dock = _FakeDock()
    plugin.run_dock = dock
    try:
        QgsApplication.instance().aboutToQuit.emit()
        assert dock.shutdowns == 1
    finally:
        plugin.unload()
    assert plugin.about_to_quit_connected is False
    assert dock.shutdowns == 2  # unload descarga el dock
    QgsApplication.instance().aboutToQuit.emit()
    assert dock.shutdowns == 2  # el hook quedó desconectado
