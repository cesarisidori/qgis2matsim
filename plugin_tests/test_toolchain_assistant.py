"""Hito 7: asistente de herramientas, «Verificar JAR» y menú (requiere PyQGIS).

Los procesos de Java se sustituyen por un `QProcess` falso: los tests son
deterministas y no necesitan un JDK. La comprobación estática del JAR usa
archivos ZIP reales creados con `zipfile`.
"""

import os
import sys
import zipfile
from pathlib import Path

import pytest

qgis = pytest.importorskip("qgis")

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO / "src", REPO / "plugin" / "qgis2matsim"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim import qt_compat  # noqa: E402
from qgis.PyQt.QtCore import QObject, QPoint, pyqtSignal  # noqa: E402
from qgis.PyQt.QtWidgets import QApplication, QScrollArea  # noqa: E402

MAIN = "org.matsim.core.controler.Controler"
ENTRY = "org/matsim/core/controler/Controler.class"


@pytest.fixture(autouse=True)
def _osmnx_ausente_por_defecto(monkeypatch):
    """Entorno hermético: sin OSMnx salvo que un test lo instale.

    En máquinas con OSMnx en el Python de QGIS, los tests que construyen el
    asistente directamente (sin el helper `_assistant`) verían la sección
    «Instalado» y el botón deshabilitado según la máquina, no según el test.
    """
    import importlib

    from qgis2matsim import toolchain_logic as tl

    real_find_spec = importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name == tl.OSMNX_PACKAGE:
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(tl.importlib.util, "find_spec", find_spec)

    real_version = importlib.metadata.version

    def meta_version(name):
        if name == tl.OSMNX_PACKAGE:
            raise tl.importlib.metadata.PackageNotFoundError(name)
        return real_version(name)

    monkeypatch.setattr(tl.importlib.metadata, "version", meta_version)


class FakeSettings:
    """Doble de `QgsSettings` con la misma firma `value(key, default, type=…)`."""

    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        if value is None or type is None:
            return value
        return type(value)

    def setValue(self, key, value):
        self.values[key] = value


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


def _install_fake_qprocess(monkeypatch, module):
    """Sustituye `module.QProcess` por un doble observable."""

    class FakeProcess:
        instances = []
        NotRunning = qt_compat.NOT_RUNNING
        Running = qt_compat.RUNNING
        MergedChannels = qt_compat.MERGED_CHANNELS
        NormalExit = qt_compat.NORMAL_EXIT
        CrashExit = qt_compat.CRASH_EXIT

        class ProcessError:
            FailedToStart = qt_compat.FAILED_TO_START

        def __init__(self, parent=None):
            self.parent = parent
            self.readyRead = _Signal()
            self.readyReadStandardOutput = _Signal()
            self.finished = _Signal()
            self.errorOccurred = _Signal()
            self._state = FakeProcess.NotRunning
            self.chunks = b""
            self.program = ""
            self.args = []
            self.killed = False
            self.deleted = False
            FakeProcess.instances.append(self)

        def setProcessChannelMode(self, mode):
            self.mode = mode

        def start(self, program, args):
            self.program = program
            self.args = list(args)
            self._state = FakeProcess.Running

        def readAll(self):
            data, self.chunks = self.chunks, b""
            return data

        def readAllStandardOutput(self):
            data, self.chunks = self.chunks, b""
            return data

        def emit_output(self, text):
            self.chunks += text.encode("utf-8")
            self.readyReadStandardOutput.emit()

        def finish(self, exit_code=0, exit_status=qt_compat.NORMAL_EXIT):
            self._state = FakeProcess.NotRunning
            self.finished.emit(exit_code, exit_status)

        def state(self):
            return self._state

        def processId(self):
            return 4242

        def kill(self):
            self.killed = True
            self._state = FakeProcess.NotRunning

        def deleteLater(self, *args):
            # PyQt descarta los argumentos extra de `finished(int, status)`.
            self.deleted = True

        def errorString(self):
            return "proceso falso"

    monkeypatch.setattr(module, "QProcess", FakeProcess)
    return FakeProcess


def _jar(tmp_path, entries=(ENTRY,), name="matsim.jar"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        for entry in entries:
            archive.writestr(entry, b"clase")
    return path


def _fake_java(tmp_path, name="java.exe"):
    path = tmp_path / name
    path.write_text("", encoding="utf-8")
    # validate_toolchain exige X_OK en POSIX (ver test_run_logic._fake_java).
    os.chmod(path, 0o755)
    return path


def _config_dialog(monkeypatch):
    from qgis2matsim import dialogs as dialogs_module
    from qgis2matsim.run_logic import RunConfig

    monkeypatch.setattr(dialogs_module, "load_toolchain",
                        lambda _settings: RunConfig())
    return dialogs_module, dialogs_module.ConfigDialog(None)


# ------------------------------------------------- «Verificar JAR» (diálogo)


def test_config_dialog_muestra_instrucciones_junto_al_jar(qgis_app, monkeypatch):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    try:
        assert "matsim-example-project.git" in dialog.jarHelpLabel.text()
        assert "mvn clean package" in dialog.jarHelpLabel.text()
        assert "matsim-example-project-0.0.1-SNAPSHOT.jar" in (
            dialog.jarHelpLabel.text())
        assert dialog.jarCheckButton.text() == "Verificar JAR"
        assert dialog.jarCheckButton.isEnabled() is False
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_aceptar_sin_jar_muestra_error_sin_duplicar_instrucciones(
        qgis_app, monkeypatch, tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath("")
        dialog.accept()

        error = dialog.errorLabel.text()
        assert "Selecciona el JAR" in error
        # Las instrucciones viven SOLO en el label, no se repiten en el error.
        assert "matsim-example-project.git" not in error
        assert "matsim-example-project.git" in dialog.jarHelpLabel.text()
        assert dialog.errorLabel.isHidden() is False
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_exit_0_valido(qgis_app, monkeypatch, tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    java, jar = _fake_java(tmp_path), _jar(tmp_path)
    try:
        dialog.javaWidget.setFilePath(str(java))
        dialog.jarWidget.setFilePath(str(jar))
        dialog._start_jar_check()

        assert len(fake.instances) == 1
        process = fake.instances[0]
        assert process.program == dialog.javaWidget.filePath()
        assert process.args == ["-cp", dialog.jarWidget.filePath(), MAIN,
                                "--help"]
        assert "Ejecutando java -cp" in dialog.jarCheckLabel.text()

        process.chunks = b"Unrecognized option: --help"
        dialog._on_check_finished(0, qt_compat.NORMAL_EXIT)

        assert "verificado" in dialog.jarCheckLabel.text().lower()
        assert "#1b5e20" in dialog.jarCheckLabel.styleSheet()
        assert dialog._check_process is None
        assert dialog.jarCheckButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_clase_runner_ausente_es_error(qgis_app, monkeypatch,
                                                     tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(_jar(tmp_path)))
        dialog._start_jar_check()
        fake.instances[0].chunks = (
            b"Error: Could not find or load main class org.matsim.Foo")
        dialog._on_check_finished(1, qt_compat.NORMAL_EXIT)

        assert "Clase runner" in dialog.jarCheckLabel.text()
        assert "#8a4b00" in dialog.jarCheckLabel.styleSheet()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_crash_es_invalido(qgis_app, monkeypatch, tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(_jar(tmp_path)))
        dialog._start_jar_check()
        # `QProcess.CrashExit` == 1 llega como exit_status.
        dialog._on_check_finished(0, qt_compat.CRASH_EXIT)

        text = dialog.jarCheckLabel.text().lower()
        assert "crash" in text
        assert "verificado" not in text
        assert "#8a4b00" in dialog.jarCheckLabel.styleSheet()
        assert dialog._check_process is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_failed_to_start_reporta_el_error(qgis_app, monkeypatch,
                                                        tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(_jar(tmp_path)))
        dialog._start_jar_check()
        dialog._on_check_error(fake.ProcessError.FailedToStart)

        assert "No se pudo arrancar Java" in dialog.jarCheckLabel.text()
        assert "#8a4b00" in dialog.jarCheckLabel.styleSheet()
        assert dialog._check_process is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_cambiar_runner_cancela_el_proceso(qgis_app, monkeypatch,
                                                         tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(_jar(tmp_path)))
        dialog._start_jar_check()
        process = fake.instances[0]

        dialog.mainClassEdit.setText("otra.Clase")

        assert process.killed is True
        assert dialog._check_process is None
        assert "cancelada" in dialog.jarCheckLabel.text().lower()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_timeout_cancela_el_proceso(qgis_app, monkeypatch,
                                                  tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(_jar(tmp_path)))
        dialog._start_jar_check()
        process = fake.instances[0]
        assert dialog._check_timer.interval() == dialog.JAR_CHECK_TIMEOUT_MS
        dialog._on_check_timeout()

        text = dialog.jarCheckLabel.text()
        assert "tardó demasiado" in text
        assert "java -cp <jar>" in text
        assert process.killed is True
        assert dialog._check_process is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_comprobacion_estatica_falla_no_lanza_java(qgis_app, monkeypatch,
                                                   tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    bogus = tmp_path / "bogus.jar"
    bogus.write_text("no soy un zip", encoding="utf-8")
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(str(bogus))
        dialog._start_jar_check()

        assert fake.instances == []
        assert "no es un JAR válido" in dialog.jarCheckLabel.text()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_verificar_jar_sin_la_clase_runner_no_lanza_java(qgis_app, monkeypatch,
                                                         tmp_path):
    dialogs_module, dialog = _config_dialog(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, dialogs_module)
    try:
        dialog.javaWidget.setFilePath(str(_fake_java(tmp_path)))
        dialog.jarWidget.setFilePath(
            str(_jar(tmp_path, entries=("otra/Clase.class",))))
        dialog._start_jar_check()

        assert fake.instances == []
        assert "no contiene la clase runner" in dialog.jarCheckLabel.text()
    finally:
        dialog.done(0)
        dialog.deleteLater()


# -------------------------------------------------------------- asistente


def test_asistente_precarga_y_persiste_en_key_osm(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl

    monkeypatch.setattr(ta, "check_pt2matsim", lambda jar, java: None)
    settings = FakeSettings()
    dialog = ta.ToolchainAssistantDialog(
        None, jar="C:/jars/prefill.jar", settings=settings)
    try:
        assert os.path.normcase(os.path.normpath(
            dialog.jarWidget.filePath())) == os.path.normcase(
                os.path.normpath("C:/jars/prefill.jar"))
        assert "Java: " in dialog.engineLabel.text()

        dialog._verify()
        expected = tl.norm_path("C:/jars/prefill.jar")
        assert settings.values[tl.KEY_OSM_JAR] == expected
        assert dialog.saved_jar == expected
        assert "listo" in dialog.resultLabel.text()
        assert not dialog.resultLabel.isHidden()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_verificar_reporta_error_accionable(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta

    monkeypatch.setattr(ta, "check_pt2matsim",
                        lambda jar, java: "Falta el .jar de pt2matsim.")
    dialog = ta.ToolchainAssistantDialog(
        None, jar="C:/jars/prefill.jar", settings=FakeSettings())
    try:
        dialog._verify()
        assert "Falta el .jar de pt2matsim." in dialog.resultLabel.text()
        assert "#8a4b00" in dialog.resultLabel.styleSheet()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_done_persiste_el_jar(qgis_app, monkeypatch, tmp_path):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl

    settings = FakeSettings()
    dialog = ta.ToolchainAssistantDialog(None, settings=settings)
    jar = tmp_path / "pt2matsim.jar"
    try:
        dialog.jarWidget.setFilePath(str(jar))
        dialog.done(0)

        assert settings.values[tl.KEY_OSM_JAR] == tl.norm_path(str(jar))
        assert dialog.saved_jar == tl.norm_path(str(jar))
    finally:
        dialog.deleteLater()


def test_asistente_usa_el_java_de_pt2matsim(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.run_logic import RunConfig

    seen = []
    monkeypatch.setattr(ta, "check_pt2matsim",
                        lambda jar, java: seen.append(java))
    monkeypatch.setattr(ta, "load_toolchain",
                        lambda _settings: RunConfig(java="C:/motor.exe"))
    settings = FakeSettings({tl.KEY_OSM_JAVA: "C:/osm-java.exe"})
    dialog = ta.ToolchainAssistantDialog(None, settings=settings)
    try:
        dialog._verify()
        assert seen == ["C:/osm-java.exe"]
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_verify_no_propaga_excepciones(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta

    def _boom(jar, java):
        raise RuntimeError("fallo inesperado")

    monkeypatch.setattr(ta, "check_pt2matsim", _boom)
    dialog = ta.ToolchainAssistantDialog(None, settings=FakeSettings())
    try:
        dialog._verify()
        assert "fallo inesperado" in dialog.resultLabel.text()
        assert "#8a4b00" in dialog.resultLabel.styleSheet()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_reutiliza_config_dialog_del_motor(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim.run_logic import RunConfig

    created = []

    class _FakeConfigDialog:
        def __init__(self, iface, parent=None):
            created.append((iface, parent))

        def exec(self):
            pass

        def deleteLater(self):
            pass

    monkeypatch.setattr("qgis2matsim.dialogs.ConfigDialog", _FakeConfigDialog)
    monkeypatch.setattr(
        ta, "load_toolchain",
        lambda _settings: RunConfig(java="C:/java.exe", jar="C:/matsim.jar"))
    dialog = ta.ToolchainAssistantDialog(None, settings=FakeSettings())
    try:
        assert "C:/java.exe" in dialog.engineLabel.text()
        assert "C:/matsim.jar" in dialog.engineLabel.text()
        dialog.engineButton.click()
        assert len(created) == 1
        assert created[0][0] is None
        assert dialog._engine_dialog is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


# ------------------------------------------------------------------ menú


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

    def mainWindow(self):
        return None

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
        pass

    def removeDockWidget(self, dock):
        pass


def test_menu_incluye_configurar_herramientas(qgis_app):
    from qgis2matsim import mainPlugin

    plugin = mainPlugin.MatsimPlugin(_Iface())
    plugin.initGui()
    try:
        texts = {action.objectName(): action.text()
                 for action in plugin.actions}
        assert texts[mainPlugin.TOOLCHAIN_ASSISTANT_ACTION] == (
            "Configurar herramientas…")
        groups = {submenu.title(): [action.objectName()
                                    for action in submenu.actions()]
                  for submenu in plugin.menu_groups}
        assert groups["Simulación"] == [mainPlugin.RUN_ACTION,
                                        mainPlugin.TOOLCHAIN_ASSISTANT_ACTION]
        assert plugin.slots[mainPlugin.TOOLCHAIN_ASSISTANT_ACTION] == (
            plugin._open_toolchain_assistant)
    finally:
        plugin.unload()


def test_menu_abre_y_libera_el_asistente(qgis_app, monkeypatch):
    from qgis2matsim import mainPlugin

    created = []

    class _FakeAssistant:
        def __init__(self, iface, parent=None):
            created.append((iface, parent))

        def exec(self):
            created.append("exec")

        def deleteLater(self):
            created.append("delete")

    monkeypatch.setattr(mainPlugin, "ToolchainAssistantDialog",
                        _FakeAssistant)
    iface = _Iface()
    plugin = mainPlugin.MatsimPlugin(iface)
    plugin._open_toolchain_assistant()

    assert created[0][0] is iface
    assert created[1] == "exec"
    assert created[2] == "delete"
    assert plugin.toolchain_assistant_dialog is None


# ------------------------------------------------- integración con OSM


def test_osm_dialog_abre_asistente_y_sincroniza_el_jar(qgis_app, monkeypatch):
    from qgis2matsim import osm_dialog, toolchain_assistant

    calls = []

    class _FakeAssistant:
        saved_jar = str(Path("C:/jars/nuevo.jar"))

        def __init__(self, iface, parent=None, jar="", java="", settings=None):
            calls.append({"jar": jar, "java": java, "settings": settings})

        def exec(self):
            pass

        def deleteLater(self):
            pass

    monkeypatch.setattr(toolchain_assistant, "ToolchainAssistantDialog",
                        _FakeAssistant)
    dialog = osm_dialog.OsmImportDialog(None)
    try:
        dialog.toolCombo.setCurrentIndex(
            dialog.toolCombo.findData("pt2matsim"))
        old = str(Path("C:/jars/viejo.jar"))
        dialog.jarWidget.setFilePath(old)
        dialog._refresh()
        assert dialog.assistantButton.isEnabled() is True

        dialog._open_toolchain_assistant()
        assert len(calls) == 1
        assert calls[0]["jar"] == old
        assert os.path.normcase(os.path.normpath(dialog.jarWidget.filePath())) \
            == os.path.normcase(os.path.normpath(_FakeAssistant.saved_jar))

        dialog.toolCombo.setCurrentIndex(
            dialog.toolCombo.findData("netconvert"))
        # El asistente ya no depende de la herramienta: con netconvert es la
        # puerta para instalar OSMnx (y el propio netconvert).
        assert dialog.assistantButton.isEnabled() is True
    finally:
        dialog.deleteLater()


# ------------------------------------------------- SimWrapper (Hito 8)


def _fake_simwrapper(monkeypatch, installed=False, version="0.9.9"):
    """Sustituye `find_spec`/`metadata.version` del paquete, sin pip real."""
    from qgis2matsim import toolchain_logic as tl

    state = {"installed": installed}

    def find_spec(name):
        if name != tl.SIMWRAPPER_PACKAGE:
            return None
        return object() if state["installed"] else None

    def meta_version(name):
        if name == tl.SIMWRAPPER_PACKAGE and state["installed"]:
            return version
        raise tl.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(tl.importlib.util, "find_spec", find_spec)
    monkeypatch.setattr(tl.importlib.metadata, "version", meta_version)
    return state


def _fake_matsimkit(monkeypatch, installed=False, version="0.9.0"):
    """Sustituye `find_spec`/`metadata.version` de matsimkit, sin pip real.

    Encadena los dobles ya instalados (p. ej. `_fake_simwrapper`) para que los
    dos paquetes convivan en el mismo diálogo.
    """
    from qgis2matsim import toolchain_logic as tl

    base_find_spec = tl.importlib.util.find_spec
    base_version = tl.importlib.metadata.version
    state = {"installed": installed, "version": version}

    def find_spec(name):
        if name == tl.MATSIMKIT_PACKAGE:
            return object() if state["installed"] else None
        return base_find_spec(name)

    def meta_version(name):
        if name == tl.MATSIMKIT_PACKAGE:
            if not state["installed"]:
                raise tl.importlib.metadata.PackageNotFoundError(name)
            return state["version"]
        return base_version(name)

    monkeypatch.setattr(tl.importlib.util, "find_spec", find_spec)
    monkeypatch.setattr(tl.importlib.metadata, "version", meta_version)
    return state


def _fake_osmnx(monkeypatch, installed=False, version="2.0.0"):
    """Sustituye `find_spec`/`metadata.version` de OSMnx, sin pip real."""
    from qgis2matsim import toolchain_logic as tl

    base_find_spec = tl.importlib.util.find_spec
    base_version = tl.importlib.metadata.version
    state = {"installed": installed, "version": version}

    def find_spec(name):
        if name == tl.OSMNX_PACKAGE:
            return object() if state["installed"] else None
        return base_find_spec(name)

    def meta_version(name):
        if name == tl.OSMNX_PACKAGE:
            if not state["installed"]:
                raise tl.importlib.metadata.PackageNotFoundError(name)
            return state["version"]
        return base_version(name)

    monkeypatch.setattr(tl.importlib.util, "find_spec", find_spec)
    monkeypatch.setattr(tl.importlib.metadata, "version", meta_version)
    return state


def _assistant(monkeypatch, iface=None, installed=False, version="0.9.9",
               matsimkit=False, matsimkit_version="0.9.0", netconvert=None,
               osmnx=False, osmnx_version="2.0.0"):
    """Diálogo con QProcess falso y el estado de los paquetes controlado.

    La detección de netconvert también se sustituye (devuelve ``netconvert``
    o None) y queda en ``fake.netconvert["path"]`` para que los tests puedan
    simular que el binario aparece tras el pip. El estado de OSMnx queda en
    ``fake.osmnx`` para simular que el paquete aparece tras su pip.
    """
    from qgis2matsim import toolchain_assistant as ta

    state = _fake_simwrapper(monkeypatch, installed=installed, version=version)
    _fake_matsimkit(monkeypatch, installed=matsimkit,
                    version=matsimkit_version)
    osmnx_state_ = _fake_osmnx(monkeypatch, installed=osmnx,
                               version=osmnx_version)
    detection = {"path": netconvert}
    monkeypatch.setattr(
        ta, "find_netconvert",
        lambda netconvert_exe=None, env=None: detection.get("path"))
    fake = _install_fake_qprocess(monkeypatch, ta)
    fake.netconvert = detection
    fake.osmnx = osmnx_state_
    dialog = ta.ToolchainAssistantDialog(iface, settings=FakeSettings())
    return ta, dialog, fake, state


def test_asistente_seccion_simwrapper_visible_con_nota(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert dialog.simwrapperNoteLabel.text() == tl.SIMWRAPPER_EXTERNAL_NOTE
        assert "uso externo" in dialog.simwrapperNoteLabel.text()
        assert "servidor HTTP" in dialog.simwrapperNoteLabel.text()
        assert tl.SIMWRAPPER_NOT_INSTALLED in dialog.simwrapperLabel.text()
        assert dialog.simwrapperInstallButton.text() == "Instalar SimWrapper"
        assert dialog.simwrapperInstallButton.isEnabled() is True
        assert dialog.simwrapperLog.isReadOnly() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_simwrapper_instalado_muestra_version(qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(monkeypatch, installed=True)
    try:
        assert dialog.simwrapperLabel.text() == "Instalado (versión 0.9.9)"
        assert dialog.simwrapperInstallButton.isEnabled() is False

        dialog._install_simwrapper()  # no lanza un pip innecesario
        assert fake.instances == []
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instala_simwrapper_con_el_pip_de_qgis(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.simwrapperInstallButton.click()
        assert len(fake.instances) == 1
        process = fake.instances[0]
        assert Path(process.program).name.lower().startswith("python")
        assert process.program == tl.qgis_python_interpreter()
        assert process.args == ["-m", "pip", "install", "simwrapper"]
        assert dialog.simwrapperInstallButton.isEnabled() is False
        assert "Ejecutando: " in dialog.simwrapperLog.toPlainText()

        dialog._install_simwrapper()  # doble disparo: no arranca otro pip
        assert len(fake.instances) == 1
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instalacion_muestra_log_y_actualiza_estado(
        qgis_app, monkeypatch):
    _ta, dialog, fake, state = _assistant(monkeypatch)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Collecting simwrapper\n")
        process.emit_output("Successfully installed simwrapper-0.9.9\n")

        log = dialog.simwrapperLog.toPlainText()
        assert "Collecting simwrapper" in log
        assert "Successfully installed simwrapper-0.9.9" in log

        state["installed"] = True
        process.finish(0, fake.NormalExit)

        assert dialog.simwrapperLabel.text() == "Instalado (versión 0.9.9)"
        assert dialog.simwrapperInstallButton.isEnabled() is False
        assert "pip terminó correctamente" in (
            dialog.simwrapperLog.toPlainText())
        assert dialog._pip_process is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_log_no_trocea_lineas_partidas(qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Collecting sim")

        assert "Collecting sim" not in dialog.simwrapperLog.toPlainText()

        process.emit_output("wrapper\n")
        log = dialog.simwrapperLog.toPlainText()
        assert "Collecting simwrapper" in log
        assert "Collecting sim\n" not in log
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_pip_sin_importacion_avisa(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Successfully installed simwrapper-0.9.9\n")
        # find_spec sigue sin verlo: pip dice 0 pero QGIS no puede importarlo.
        process.finish(0, fake.NormalExit)

        log = dialog.simwrapperLog.toPlainText()
        assert "pip terminó con éxito pero el paquete no se pudo importar" in log
        assert "Salida de pip (cola):" in log
        assert "Successfully installed simwrapper-0.9.9" in log
        kinds = [kind for kind, _message in iface.bar.calls]
        assert "success" not in kinds
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "no se pudo importar" in warnings[-1]
        assert tl.SIMWRAPPER_NOT_INSTALLED in dialog.simwrapperLabel.text()
        assert dialog._pip_process is None
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_pip_no_arranca_avisa(qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        process.errorOccurred.emit(fake.ProcessError.FailedToStart)

        log = dialog.simwrapperLog.toPlainText()
        assert "No se pudo arrancar pip" in log
        assert dialog._pip_process is None
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "No se pudo arrancar pip" in warnings[-1]
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instalacion_fallida_avisa_sin_traceback(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        process.emit_output(
            "ERROR: Could not find a version that satisfies the requirement "
            "simwrapper\nERROR: No matching distribution found for "
            "simwrapper\n")
        process.finish(1, fake.NormalExit)

        log = dialog.simwrapperLog.toPlainText()
        assert "PyPI no es accesible" in log
        assert "Traceback" not in log
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "PyPI" in warnings[-1]
        assert tl.SIMWRAPPER_NOT_INSTALLED in dialog.simwrapperLabel.text()
        assert dialog.simwrapperInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_timeout_cancela_y_avisa(qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.simwrapperInstallButton.click()
        process = fake.instances[0]
        dialog._on_pip_timeout()

        assert process.killed is True
        assert dialog._pip_process is None
        assert dialog._pip_timer.isActive() is False
        log = dialog.simwrapperLog.toPlainText()
        assert "Tiempo de espera agotado" in log
        assert "No es un fallo" in log
        assert any(kind == "warning" for kind, _ in iface.bar.calls)
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_cierre_mata_la_instalacion_en_curso(qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    dialog.simwrapperInstallButton.click()
    process = fake.instances[0]
    try:
        dialog.done(0)

        assert process.killed is True
        assert dialog._pip_process is None
        assert "cancelada al cerrar" in dialog.simwrapperLog.toPlainText()
        assert any(kind == "warning" for kind, _ in iface.bar.calls)

        # `deleteLater` se difiere al `finished` real del proceso.
        assert process.deleted is False
        process.finish(0, fake.NormalExit)
        assert process.deleted is True
    finally:
        dialog.deleteLater()


def test_asistente_instalacion_no_propaga_excepciones(qgis_app, monkeypatch):
    ta, dialog, fake, _state = _assistant(monkeypatch)

    def _boom(spec=None):
        raise RuntimeError("sin pip")

    monkeypatch.setattr(ta, "pip_install_command", _boom)
    try:
        dialog.simwrapperInstallButton.click()

        assert "sin pip" in dialog.simwrapperLog.toPlainText()
        assert dialog._pip_process is None
        assert fake.instances == []
        assert dialog.simwrapperInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


# --------------------------------------- matsimkit, núcleo crítico (Hito 12)


def test_asistente_seccion_matsimkit_visible_con_nota(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert dialog.matsimkitNoteLabel.text() == tl.MATSIMKIT_NOTE
        assert "REINICIA QGIS" in dialog.matsimkitNoteLabel.text()
        assert tl.MATSIMKIT_NOT_INSTALLED in dialog.matsimkitLabel.text()
        assert dialog.matsimkitInstallButton.text() == "Instalar matsimkit"
        assert dialog.matsimkitInstallButton.isEnabled() is True
        assert dialog.matsimkitLog.isReadOnly() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_matsimkit_instalado_deshabilita_el_boton(
        qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(
        monkeypatch, matsimkit=True, matsimkit_version="0.9.0")
    try:
        assert dialog.matsimkitLabel.text() == "Instalado (versión 0.9.0)"
        assert dialog.matsimkitInstallButton.isEnabled() is False

        dialog._install_matsimkit()  # no lanza un pip innecesario
        assert fake.instances == []
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instala_matsimkit_con_su_spec(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.matsimkitInstallButton.click()
        assert len(fake.instances) == 1
        process = fake.instances[0]
        assert process.program == tl.qgis_python_interpreter()
        assert process.args == ["-m", "pip", "install",
                                "matsimkit>=0.2.3", "lxml", "zstandard"]
        assert dialog.matsimkitInstallButton.isEnabled() is False
        assert "Ejecutando: " in dialog.matsimkitLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""

        dialog._install_matsimkit()  # doble disparo: no arranca otro pip
        assert len(fake.instances) == 1
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_log_de_matsimkit_va_a_su_panel(qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Collecting matsimkit\n")

        assert "Collecting matsimkit" in dialog.matsimkitLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_fallo_de_pip_de_matsimkit_rehabilita_el_boton(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        process.emit_output(
            "ERROR: No matching distribution found for matsimkit\n")
        process.finish(1, fake.NormalExit)

        log = dialog.matsimkitLog.toPlainText()
        assert "La instalación de matsimkit falló" in log
        assert "PyPI" in log
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "matsimkit" in warnings[-1]
        assert tl.MATSIMKIT_NOT_INSTALLED in dialog.matsimkitLabel.text()
        assert dialog.matsimkitInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_matsimkit_avisa_reiniciar(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta

    iface = _Iface()
    _fake_simwrapper(monkeypatch)
    mk_state = _fake_matsimkit(monkeypatch)
    fake = _install_fake_qprocess(monkeypatch, ta)
    dialog = ta.ToolchainAssistantDialog(iface, settings=FakeSettings())
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        mk_state["installed"] = True
        process.emit_output("Successfully installed matsimkit-0.9.0\n")
        process.finish(0, fake.NormalExit)

        assert dialog.matsimkitLabel.text() == "Instalado (versión 0.9.0)"
        log = dialog.matsimkitLog.toPlainText()
        assert "matsimkit instalado" in log
        assert "sin pyproj" in log
        assert "Reinicia QGIS" in log
        successes = [message for kind, message in iface.bar.calls
                     if kind == "success"]
        assert successes and "Reinicia QGIS" in successes[-1]
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_matsimkit_sin_importacion_avisa(
        qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Successfully installed matsimkit-0.9.0\n")
        process.finish(0, fake.NormalExit)

        log = dialog.matsimkitLog.toPlainText()
        assert "no se pudo importar" in log
        assert "matsimkit" in log
        assert "Cierra y vuelve a abrir QGIS" in log
        kinds = [kind for kind, _message in iface.bar.calls]
        assert "success" not in kinds
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "matsimkit" in warnings[-1]
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_sin_matsimkit_degrada_pt2matsim(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_assistant as ta

    monkeypatch.setattr(ta, "check_pt2matsim", None)
    monkeypatch.setattr(ta, "PT2MATSIM_BUILD_INSTRUCTIONS", None)
    monkeypatch.setattr(ta, "PT2MATSIM_RELEASE_HINT", None)
    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert "Instalar matsimkit" in dialog.pt2matsimHelpLabel.text()
        assert "arriba" in dialog.pt2matsimHelpLabel.text()

        dialog._verify()
        assert "matsimkit" in dialog.resultLabel.text()
        assert "#8a4b00" in dialog.resultLabel.styleSheet()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_timeout_de_matsimkit_cancela_y_avisa(qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        dialog._on_pip_timeout()

        assert process.killed is True
        assert dialog._pip_process is None
        assert dialog._pip_timer.isActive() is False
        log = dialog.matsimkitLog.toPlainText()
        assert "Tiempo de espera agotado" in log
        assert "pip install matsimkit>=0.2.3 lxml zstandard" in log
        assert any(kind == "warning" for kind, _ in iface.bar.calls)
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_matsimkit_pip_no_arranca_avisa(qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.matsimkitInstallButton.click()
        process = fake.instances[0]
        process.errorOccurred.emit(fake.ProcessError.FailedToStart)

        log = dialog.matsimkitLog.toPlainText()
        assert "No se pudo arrancar pip" in log
        assert dialog._pip_process is None
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "No se pudo arrancar pip" in warnings[-1]
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_cierre_mata_la_instalacion_de_matsimkit(
        qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    dialog.matsimkitInstallButton.click()
    process = fake.instances[0]
    try:
        dialog.done(0)

        assert process.killed is True
        assert dialog._pip_process is None
        log = dialog.matsimkitLog.toPlainText()
        assert "Instalación de matsimkit cancelada al cerrar el asistente." \
            in log
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "matsimkit" in warnings[-1]
    finally:
        dialog.deleteLater()


# --------------------------------- netconvert vía pip (SUMO, Hito 13)


def test_asistente_seccion_netconvert_visible_con_nota(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert dialog.netconvertNoteLabel.text() == tl.SUMO_NOTE
        assert "~100 MB" in dialog.netconvertNoteLabel.text()
        assert tl.NETCONVERT_NOT_FOUND in dialog.netconvertLabel.text()
        assert dialog.netconvertInstallButton.text() == \
            "Instalar SUMO (netconvert)"
        assert dialog.netconvertInstallButton.isEnabled() is True
        assert dialog.netconvertLog.isReadOnly() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_netconvert_detectado_muestra_ruta_y_deshabilita(
        qgis_app, monkeypatch, tmp_path):
    exe = str(tmp_path / "netconvert.exe")
    _ta, dialog, fake, _state = _assistant(monkeypatch, netconvert=exe)
    try:
        assert dialog.netconvertLabel.text() == f"Listo: {exe}"
        assert dialog.netconvertInstallButton.isEnabled() is False

        dialog._install_netconvert()  # no lanza un pip innecesario
        assert fake.instances == []
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instala_netconvert_con_el_paquete_sumo(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.netconvertInstallButton.click()
        assert len(fake.instances) == 1
        process = fake.instances[0]
        assert process.program == tl.qgis_python_interpreter()
        assert process.args == ["-m", "pip", "install", "eclipse-sumo"]
        assert dialog.netconvertInstallButton.isEnabled() is False
        assert "Ejecutando: " in dialog.netconvertLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""
        assert dialog.matsimkitLog.toPlainText() == ""

        dialog._install_netconvert()  # doble disparo: no arranca otro pip
        assert len(fake.instances) == 1
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_log_de_netconvert_va_a_su_panel(qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.netconvertInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Collecting eclipse-sumo\n")

        assert "Collecting eclipse-sumo" in \
            dialog.netconvertLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""
        assert dialog.matsimkitLog.toPlainText() == ""
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_fallo_de_pip_de_netconvert_rehabilita_el_boton(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.netconvertInstallButton.click()
        process = fake.instances[0]
        process.emit_output(
            "ERROR: No matching distribution found for eclipse-sumo\n")
        process.finish(1, fake.NormalExit)

        log = dialog.netconvertLog.toPlainText()
        assert "La instalación de netconvert falló" in log
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "netconvert" in warnings[-1]
        assert tl.NETCONVERT_NOT_FOUND in dialog.netconvertLabel.text()
        assert dialog.netconvertInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_netconvert_guarda_la_ruta(
        qgis_app, monkeypatch, tmp_path):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    exe = str(tmp_path / "sumo" / "bin" / "netconvert.exe")
    try:
        dialog.netconvertInstallButton.click()
        process = fake.instances[0]
        fake.netconvert["path"] = exe
        process.emit_output("Successfully installed eclipse-sumo-1.25.0\n")
        process.finish(0, fake.NormalExit)

        assert dialog._settings.values[tl.KEY_OSM_NETCONVERT] == exe
        assert dialog.netconvertLabel.text() == f"Listo: {exe}"
        log = dialog.netconvertLog.toPlainText()
        assert "netconvert instalado y configurado" in log
        assert exe in log
        successes = [message for kind, message in iface.bar.calls
                     if kind == "success"]
        assert successes and exe in successes[-1]
        assert "Reinicia QGIS" not in successes[-1]
        assert dialog.netconvertInstallButton.isEnabled() is False
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_netconvert_sin_deteccion_avisa(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.netconvertInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Successfully installed eclipse-sumo-1.25.0\n")
        process.finish(0, fake.NormalExit)

        log = dialog.netconvertLog.toPlainText()
        assert "no se detectó el binario netconvert" in log
        assert tl.KEY_OSM_NETCONVERT not in dialog._settings.values
        kinds = [kind for kind, _message in iface.bar.calls]
        assert "success" not in kinds
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "netconvert" in warnings[-1]
        assert dialog.netconvertInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_netconvert_sin_nucleo_avisa_y_deshabilita(
        qgis_app, monkeypatch):
    """Sin matsimkit no hay detector: texto específico y botón fuera.

    El import perezoso se fuerza a fallar poniendo `matsimkit.osm_import` a
    None en sys.modules: es exactamente el arranque reducido (Hito 12), donde
    instalar ~100 MB de wheel antes del núcleo sería inútil. Se monta el
    diálogo a mano porque `_assistant` parchea el detector a su lambda.
    """
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim import toolchain_assistant as ta

    _fake_simwrapper(monkeypatch)
    _fake_matsimkit(monkeypatch, installed=False)
    monkeypatch.setattr(ta, "find_netconvert", None)
    monkeypatch.setitem(sys.modules, "matsimkit.osm_import", None)
    fake = _install_fake_qprocess(monkeypatch, ta)
    dialog = ta.ToolchainAssistantDialog(None, settings=FakeSettings())
    try:
        assert dialog.netconvertLabel.text() == tl.NETCONVERT_CORE_MISSING
        assert dialog.netconvertInstallButton.isEnabled() is False
        assert dialog._netconvert_core_missing is True
        assert fake.instances == []
    finally:
        dialog.done(0)
        dialog.deleteLater()


# ------------------------------------- OSMnx vía pip (descarga OSM, Hito 15)


def test_asistente_seccion_osmnx_visible_con_nota(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert dialog.osmnxNoteLabel.text() == tl.OSMNX_NOTE
        assert "descarga grande" in dialog.osmnxNoteLabel.text()
        assert tl.OSMNX_NOT_INSTALLED in dialog.osmnxLabel.text()
        assert dialog.osmnxInstallButton.text() == "Instalar OSMnx"
        assert dialog.osmnxInstallButton.isEnabled() is True
        assert dialog.osmnxLog.isReadOnly() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_osmnx_instalado_muestra_version_y_deshabilita(
        qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(
        monkeypatch, osmnx=True, osmnx_version="2.1.0")
    try:
        assert dialog.osmnxLabel.text() == "Instalado (versión 2.1.0)"
        assert dialog.osmnxInstallButton.isEnabled() is False

        dialog._install_osmnx()  # no lanza un pip innecesario
        assert fake.instances == []
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_instala_osmnx_con_el_pip_de_qgis(qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.osmnxInstallButton.click()
        assert len(fake.instances) == 1
        process = fake.instances[0]
        assert process.program == tl.qgis_python_interpreter()
        assert process.args == ["-m", "pip", "install", "osmnx"]
        assert dialog.osmnxInstallButton.isEnabled() is False
        assert "Ejecutando: " in dialog.osmnxLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""
        assert dialog.matsimkitLog.toPlainText() == ""
        assert dialog.netconvertLog.toPlainText() == ""

        dialog._install_osmnx()  # doble disparo: no arranca otro pip
        assert len(fake.instances) == 1
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_log_de_osmnx_va_a_su_panel(qgis_app, monkeypatch):
    _ta, dialog, fake, _state = _assistant(monkeypatch)
    try:
        dialog.osmnxInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Collecting osmnx\n")

        assert "Collecting osmnx" in dialog.osmnxLog.toPlainText()
        assert dialog.simwrapperLog.toPlainText() == ""
        assert dialog.matsimkitLog.toPlainText() == ""
        assert dialog.netconvertLog.toPlainText() == ""
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_fallo_de_pip_de_osmnx_rehabilita_el_boton(
        qgis_app, monkeypatch):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.osmnxInstallButton.click()
        process = fake.instances[0]
        process.emit_output(
            "ERROR: No matching distribution found for osmnx\n")
        process.finish(1, fake.NormalExit)

        log = dialog.osmnxLog.toPlainText()
        assert "La instalación de OSMnx falló" in log
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "OSMnx" in warnings[-1]
        assert tl.OSMNX_NOT_INSTALLED in dialog.osmnxLabel.text()
        assert dialog.osmnxInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_osmnx_pide_reiniciar_qgis(qgis_app,
                                                      monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.osmnxInstallButton.click()
        process = fake.instances[0]
        fake.osmnx["installed"] = True
        process.emit_output("Successfully installed osmnx-2.0.0\n")
        process.finish(0, fake.NormalExit)

        assert dialog.osmnxLabel.text() == "Instalado (versión 2.0.0)"
        log = dialog.osmnxLog.toPlainText()
        assert "OSMnx instalado" in log
        assert "Reinicia QGIS" in log
        successes = [message for kind, message in iface.bar.calls
                     if kind == "success"]
        assert successes and "Reinicia QGIS" in successes[-1]
        assert dialog.osmnxInstallButton.isEnabled() is False
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_exito_de_osmnx_sin_ver_el_paquete_avisa(
        qgis_app, monkeypatch):
    iface = _Iface()
    _ta, dialog, fake, _state = _assistant(monkeypatch, iface=iface)
    try:
        dialog.osmnxInstallButton.click()
        process = fake.instances[0]
        process.emit_output("Successfully installed osmnx-2.0.0\n")
        process.finish(0, fake.NormalExit)

        log = dialog.osmnxLog.toPlainText()
        assert "no se pudo importar" in log
        kinds = [kind for kind, _message in iface.bar.calls]
        assert "success" not in kinds
        warnings = [message for kind, message in iface.bar.calls
                    if kind == "warning"]
        assert warnings and "osmnx" in warnings[-1].lower()
        assert dialog.osmnxInstallButton.isEnabled() is True
    finally:
        dialog.done(0)
        dialog.deleteLater()


# ------------------------------------------------------------- layout
# Mismo contrato que `osm_dialog`: contenido en un QScrollArea y el
# buttonBox anclado abajo, fuera del scroll (5 grupos con logs no caben en
# una laptop).

def _content_scroll(dialog):
    return next(widget for widget in dialog.findChildren(QScrollArea)
                if widget.widget() is dialog.content)


def _visible_bottom(widget, dialog):
    return widget.mapTo(dialog, QPoint(0, 0)).y() + widget.height()


def test_asistente_ancla_el_buttonbox_fuera_del_scroll(qgis_app,
                                                      monkeypatch):
    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        assert dialog.buttonBox.parent() is dialog
        scroll = _content_scroll(dialog)
        assert scroll.widgetResizable() is True
        assert scroll.widget() is dialog.content
        assert not scroll.isAncestorOf(dialog.buttonBox)
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_cabe_y_desplaza_el_contenido(qgis_app, monkeypatch):
    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        dialog.show()
        QApplication.instance().processEvents()
        scroll = _content_scroll(dialog)
        bar = scroll.verticalScrollBar()

        assert 0 < dialog.height() <= qt_compat.MAX_DIALOG_HEIGHT
        assert scroll.isVisible()
        assert _visible_bottom(dialog.buttonBox, dialog) <= dialog.height()

        # El contenido es alcanzable desplazando: se fuerza el overflow
        # encogiendo el diálogo, para no depender de las métricas de fuente
        # de la máquina (con contenido que cabe, maximum() sería 0).
        dialog.resize(dialog.width(), 300)
        QApplication.instance().processEvents()
        assert bar.maximum() > 0
        assert scroll.widget().height() > scroll.viewport().height()

        # Redimensionable hasta el máximo de alto, sin tope de ancho.
        assert dialog.maximumHeight() == qt_compat.MAX_DIALOG_HEIGHT
        assert dialog.maximumWidth() == 16777215  # QWIDGETSIZE_MAX
        assert dialog.minimumHeight() < qt_compat.MAX_DIALOG_HEIGHT
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_en_pantalla_baja_mantiene_los_botones(qgis_app,
                                                        monkeypatch):
    _ta, dialog, _fake, _state = _assistant(monkeypatch)
    try:
        dialog.resize(640, 480)
        dialog.show()
        QApplication.instance().processEvents()
        scroll = _content_scroll(dialog)

        assert dialog.height() <= 480
        assert _visible_bottom(dialog.buttonBox, dialog) <= dialog.height()
        # La scrollarea ocupa exactamente el espacio que deja el buttonBox.
        assert scroll.isVisible()
        button_top = dialog.buttonBox.mapTo(dialog, QPoint(0, 0)).y()
        assert _visible_bottom(scroll, dialog) <= button_top
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_persiste_la_ruta_opcional_de_uv(qgis_app, tmp_path):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl

    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    settings = FakeSettings({tl.KEY_EQASIM_UV: str(uv)})
    dialog = ta.ToolchainAssistantDialog(None, settings=settings)
    try:
        assert dialog.eqasimUvWidget.objectName() == "eqasimUvWidget"
        assert os.path.normcase(dialog.eqasimUvWidget.filePath()) == (
            os.path.normcase(str(uv)))
        assert "uv" in dialog.eqasimNoteLabel.text()

        other = tmp_path / "otro_uv.exe"
        dialog.eqasimUvWidget.setFilePath(str(other))
        dialog.done(0)
        assert settings.values[tl.KEY_EQASIM_UV] == tl.norm_path(str(other))
    finally:
        dialog.deleteLater()


# ------------------------------------------- descarga del JAR (Hito 15.5)


class _FakePt2matsimTask(QObject):
    """Doble de `Pt2matsimDownloadTask`: no descarga, emite sus señales."""

    log_line = pyqtSignal(str)
    progressChanged = pyqtSignal(float)
    taskCompleted = pyqtSignal()
    taskTerminated = pyqtSignal()

    instances = []

    def __init__(self, target_path, feedback=None):
        super().__init__()
        self.target_path = str(target_path)
        self.feedback = feedback
        self.jar_path = ""
        self.error_msg = ""
        self.cancelled = False
        _FakePt2matsimTask.instances.append(self)

    def cancel(self):
        self.cancelled = True


class _FakeTaskManager:
    def __init__(self, tasks):
        self.tasks = tasks

    def addTask(self, task):
        self.tasks.append(task)


class _FakeQgsApplication:
    """Sustituto con solo lo que usa la descarga: perfil y task manager."""

    def __init__(self, settings_dir, tasks):
        self._settings_dir = str(settings_dir)
        self._tasks = tasks

    def qgisSettingsDirPath(self):
        return self._settings_dir

    def taskManager(self):
        return _FakeTaskManager(self._tasks)


def _download_assistant(monkeypatch, tmp_path, iface=None):
    """Asistente con la tarea y el task manager falseados (sin red)."""
    from qgis2matsim import toolchain_assistant as ta

    _FakePt2matsimTask.instances = []
    tasks = []
    monkeypatch.setattr(ta, "Pt2matsimDownloadTask", _FakePt2matsimTask)
    monkeypatch.setattr(ta, "QgsApplication",
                        _FakeQgsApplication(tmp_path / "perfil", tasks))
    _ta, dialog, _fake, _state = _assistant(monkeypatch, iface=iface)
    return ta, dialog, tasks


def test_asistente_boton_de_descarga_visible_y_destino_por_defecto(
        qgis_app, monkeypatch, tmp_path):
    _ta, dialog, _tasks = _download_assistant(monkeypatch, tmp_path)
    try:
        button = dialog.pt2matsimDownloadButton
        assert button.objectName() == "pt2matsimDownloadButton"
        assert button.text() == "Descargar JAR oficial (26.12.1)"
        assert button.isHidden() is False
        assert button.isEnabled() is True
        assert "maven" in button.toolTip()
        assert "JDK" in button.toolTip()
        assert dialog.pt2matsimLog.isReadOnly() is True
        assert dialog.pt2matsimLog.objectName() == "pt2matsimLog"

        target = dialog._pt2matsim_target()
        expected = os.path.join(str(tmp_path / "perfil"), "pt2matsim",
                                "pt2matsim-26.12.1-shaded.jar")
        assert os.path.normcase(target) == os.path.normcase(expected)
        assert os.path.isdir(os.path.dirname(target))

        jar = tmp_path / "mis_jars" / "custom.jar"
        dialog.jarWidget.setFilePath(str(jar))
        junto_al_jar = dialog._pt2matsim_target()
        assert os.path.normcase(os.path.dirname(junto_al_jar)) == (
            os.path.normcase(str(tmp_path / "mis_jars")))
        assert os.path.basename(junto_al_jar) == (
            "pt2matsim-26.12.1-shaded.jar")
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_descarga_exitosa_deja_la_ruta_configurada(
        qgis_app, monkeypatch, tmp_path):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, tasks = _download_assistant(monkeypatch, tmp_path,
                                             iface=iface)
    try:
        dialog.pt2matsimDownloadButton.click()
        assert len(tasks) == 1
        task = tasks[0]
        assert task.feedback is not None
        target = Path(task.target_path)
        target.write_bytes(b"PK\x03\x04jar oficial")
        task.jar_path = str(target)
        assert dialog.pt2matsimDownloadButton.isEnabled() is False
        assert dialog.verifyButton.isEnabled() is False

        task.taskCompleted.emit()

        assert dialog._pt2matsim_task is None
        assert os.path.normcase(os.path.normpath(
            dialog.jarWidget.filePath())) == os.path.normcase(
                os.path.normpath(str(target)))
        assert dialog._settings.values[tl.KEY_OSM_JAR] == tl.norm_path(
            str(target))
        assert any(kind == "success"
                   and "Java sigue siendo requisito" in message
                   for kind, message in iface.bar.calls)
        assert "pt2matsim listo" in dialog.pt2matsimLog.toPlainText()
        assert dialog.pt2matsimDownloadButton.isEnabled() is True
        assert dialog.pt2matsimDownloadButton.text() == (
            "Descargar JAR oficial (26.12.1)")
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_fallo_de_descarga_avisa_sin_cambiar_el_jar(
        qgis_app, monkeypatch, tmp_path):
    iface = _Iface()
    _ta, dialog, tasks = _download_assistant(monkeypatch, tmp_path,
                                             iface=iface)
    try:
        dialog.pt2matsimDownloadButton.click()
        task = tasks[0]
        task.error_msg = "El checksum del .jar descargado no coincide."
        task.taskTerminated.emit()

        assert dialog.jarWidget.filePath() == ""
        assert dialog._pt2matsim_task is None
        assert dialog.pt2matsimDownloadButton.isEnabled() is True
        assert any(kind == "warning" and "checksum" in message
                   for kind, message in iface.bar.calls)
        assert "checksum" in dialog.pt2matsimLog.toPlainText()
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_jar_ya_descargado_avisa_y_no_descarga(
        qgis_app, monkeypatch, tmp_path):
    from qgis2matsim import toolchain_logic as tl

    iface = _Iface()
    _ta, dialog, tasks = _download_assistant(monkeypatch, tmp_path,
                                             iface=iface)
    try:
        target = Path(dialog._pt2matsim_target())
        target.write_bytes(b"PK\x03\x04ya descargado")
        dialog._download_pt2matsim()

        assert tasks == []
        assert os.path.normcase(os.path.normpath(
            dialog.jarWidget.filePath())) == os.path.normcase(
                os.path.normpath(str(target)))
        assert dialog._settings.values[tl.KEY_OSM_JAR] == tl.norm_path(
            str(target))
        assert "ya está descargado" in dialog.pt2matsimLog.toPlainText()
        assert any(kind == "warning" and "ya está descargado" in message
                   for kind, message in iface.bar.calls)
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_doble_clic_lanza_una_sola_descarga(
        qgis_app, monkeypatch, tmp_path):
    _ta, dialog, tasks = _download_assistant(monkeypatch, tmp_path)
    try:
        dialog._download_pt2matsim()
        dialog._download_pt2matsim()
        dialog.pt2matsimDownloadButton.click()

        assert len(tasks) == 1
    finally:
        dialog.done(0)
        dialog.deleteLater()


def test_asistente_cierre_suelta_la_descarga_en_vuelo(qgis_app, monkeypatch,
                                                      tmp_path):
    from qgis2matsim import dialogs

    _ta, dialog, tasks = _download_assistant(monkeypatch, tmp_path)
    task = None
    try:
        dialog._download_pt2matsim()
        task = tasks[0]
        feedback = task.feedback

        dialog.done(0)

        assert task.cancelled is True
        assert feedback.isCanceled() is True
        assert task in dialogs._ORPHAN_TASKS
        assert dialog._pt2matsim_task is None
        assert dialog.pt2matsimDownloadButton.isEnabled() is True
    finally:
        if task is not None:
            # Fin real de la tarea huérfana: `_detach_task` la saca del set.
            task.taskCompleted.emit()
            assert task not in dialogs._ORPHAN_TASKS
        dialog.deleteLater()
