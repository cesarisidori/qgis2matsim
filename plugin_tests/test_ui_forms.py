"""Carga de los formularios Qt Designer del plugin con `uic.loadUiType`.

Aquí se reproduce el fallo real de F2.2: `dialog_export.ui` declaraba la
propiedad `horizontalHeaderStretchLastSection` en un `QTableWidget`; Designer la
guarda como propiedad y `uic` la traduce a
`setHorizontalHeaderStretchLastSection()`, que no existe en `QTableWidget`, de
modo que `setupUi` lanzaba `AttributeError` al abrir el diálogo.

Los tests de Qt requieren QGIS/PyQGIS: sin él se saltan (`importorskip`) para
que `python -m pytest -q plugin_tests` siga verde en CI. Con QGIS (headless,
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


def _require_qgis():
    pytest.importorskip("qgis.PyQt", reason="requiere QGIS/PyQGIS instalado")
    pytest.importorskip("qgis.core", reason="requiere QGIS/PyQGIS instalado")


def _qgis_prefix():
    """Prefijo de instalación de QGIS para `QgsApplication.setPrefixPath`."""
    prefix = os.environ.get("QGIS_PREFIX_PATH", "")
    if prefix and os.path.isdir(prefix):
        return prefix
    import qgis

    candidate = Path(qgis.__file__).resolve().parents[2]
    if (candidate / "resources").is_dir():
        return str(candidate)
    return ""


@pytest.fixture(scope="module")
def qgis_app():
    """`QgsApplication` headless compartida por los tests de widgets."""
    _require_qgis()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from qgis.PyQt.QtWidgets import QApplication
    from qgis.core import QgsApplication

    existing = QApplication.instance()
    if existing is not None:
        yield existing
        return
    prefix = _qgis_prefix()
    if prefix:
        QgsApplication.setPrefixPath(prefix, True)
    app = QgsApplication([], True)
    app.initQgis()
    try:
        yield app
    finally:
        app.exitQgis()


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
                 duration_s=1.5, output_dir=""):
        self.killed = killed
        self.finished_ok = finished_ok
        self.exit_code = exit_code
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


def test_run_simulation_task_inyecta_config_y_limpia_temporal(
        qgis_app, tmp_path, monkeypatch):
    """Flujo real del task sin Java: copia temporal → argv → borrado en finally."""
    from qgis2matsim import tasks as tasks_module
    from qgis2matsim.run_logic import DEFAULT_MAIN_CLASS, RunConfig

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

    monkeypatch.setattr(tasks_module, "QProcess", _FakeProcess)

    fixture = REPO / "tests" / "fixtures" / "scenario_min" / "config.xml"
    config = tmp_path / "config.xml"
    config.write_bytes(fixture.read_bytes())
    original = config.read_bytes()
    java = tmp_path / "java.exe"
    java.write_text("", encoding="utf-8")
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
