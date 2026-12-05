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

MAIN = "org.matsim.core.controler.Controler"
ENTRY = "org/matsim/core/controler/Controler.class"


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


def _install_fake_qprocess(monkeypatch, module):
    """Sustituye `module.QProcess` por un doble observable."""

    class FakeProcess:
        instances = []
        NotRunning = 0
        Running = 2
        MergedChannels = 0

        class ProcessError:
            FailedToStart = 1

        def __init__(self, parent=None):
            self.parent = parent
            self.readyRead = _Signal()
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

        def state(self):
            return self._state

        def processId(self):
            return 4242

        def kill(self):
            self.killed = True
            self._state = FakeProcess.NotRunning

        def deleteLater(self):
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
        dialog._on_check_finished(0, 0)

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
        dialog._on_check_finished(1, 0)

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
        dialog._on_check_finished(0, 1)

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
        assert dialog.assistantButton.isEnabled() is False
    finally:
        dialog.deleteLater()
