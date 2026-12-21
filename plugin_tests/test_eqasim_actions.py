"""Hito 11: lanzador genérico de Eqasim (requiere PyQGIS).

El pipeline se simula con un script Python real de juguete: escribe
`config.xml` y un `.jar` (ZIP real con `Main-Class` en el manifiesto) en la
carpeta de salida. No se necesitan uv, conda ni synpp.
"""

import os
import sys
import threading
import time
import zipfile

import pytest

pytest.importorskip("qgis.core", reason="requiere PyQGIS instalado")
pytest.importorskip("qgis.PyQt.QtCore", reason="requiere PyQGIS instalado")

from qgis2matsim import qt_compat  # noqa: E402

EQASIM_MAIN = "org.eqasim.ile_de_france.RunScenario"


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


def _write_toy(repo, *, write_config=True, write_jar=True, exit_code=0,
               sleep_s=0.05):
    """Escribe el falso pipeline y devuelve su ruta."""
    repo.mkdir(parents=True, exist_ok=True)
    script = repo / "eqasim_toy.py"
    lines = [
        "import pathlib, sys, time, zipfile",
        "out = pathlib.Path(sys.argv[1])",
        "out.mkdir(parents=True, exist_ok=True)",
        "pathlib.Path('cwd.txt').write_text(str(pathlib.Path.cwd()),",
        "                                   encoding='utf-8')",
        "print('pipeline-iniciado', flush=True)",
        f"time.sleep({sleep_s})",
    ]
    if write_config:
        lines.append(
            "(out / 'config.xml').write_text('<config/>', encoding='utf-8')")
    if write_jar:
        lines += [
            "with zipfile.ZipFile(out / 'ile_de_france_run.jar', 'w') as jar:",
            "    jar.writestr('META-INF/MANIFEST.MF',",
            f"                 'Manifest-Version: 1.0\\nMain-Class: {EQASIM_MAIN}\\n\\n')",
        ]
    lines += ["print('pipeline-listo', flush=True)",
              f"sys.exit({exit_code})"]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script


def _write_sleeper(repo, seconds=30):
    repo.mkdir(parents=True, exist_ok=True)
    script = repo / "eqasim_sleep.py"
    script.write_text(
        "import sys, time\n"
        "print('pipeline-iniciado', flush=True)\n"
        f"time.sleep({seconds})\n"
        "sys.exit(0)\n",
        encoding="utf-8")
    return script


def _command(script, out_dir):
    return f'"{sys.executable}" "{script}" "{out_dir}"'


def _log_text(task):
    """Log del task leído bajo su lock (el worker lo muta en paralelo)."""
    with task._log_lock:
        return "\n".join(task.log_lines)


def _task(repo, out_dir, script=None, exit_code=0, feedback=None):
    from qgis2matsim.eqasim_actions import EqasimRunTask

    script = script or _write_toy(repo, exit_code=exit_code)
    return EqasimRunTask(_command(script, out_dir), str(repo), str(out_dir),
                         feedback=feedback)


def _capture_log(monkeypatch):
    from qgis2matsim import eqasim_actions

    logged = []

    class _Log:
        @staticmethod
        def logMessage(message, *args, **kwargs):
            logged.append(str(message))

    monkeypatch.setattr(eqasim_actions, "QgsMessageLog", _Log)
    return logged


# ------------------------------------------------------------ ejecución


def test_task_ejecuta_comando_en_la_carpeta_y_loguea(qgis_app, tmp_path):
    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    received = []
    task = _task(repo, out_dir)
    task.log_line.connect(received.append)
    try:
        assert task.run() is True, task.error_msg
        assert task.finished_ok is True
        assert task.exit_code == 0
        assert task.killed is False
        assert task.kill_failed is False
        assert (out_dir / "config.xml").is_file()
        assert (out_dir / "ile_de_france_run.jar").is_file()
        # El pipeline corrió con cwd = carpeta del repositorio.
        assert task.work_dir == str(repo)
        log = "\n".join(task.log_lines)
        assert "pipeline-iniciado" in log
        assert "pipeline-listo" in log
        assert "[cwd] " + str(repo) in log
        assert "[nota] se ejecuta tal cual" in log
        assert "[fin] comando terminado" in log
        assert "pipeline-iniciado" in received
        assert "pipeline-listo" in received
    finally:
        task.deleteLater()


def test_task_exit_no_cero_es_fallo_accionable(qgis_app, tmp_path):
    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    task = _task(repo, out_dir, exit_code=3)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert task.exit_code == 3
        assert "exit code 3" in task.error_msg
        assert "pipeline-iniciado" in "\n".join(task.log_lines)
    finally:
        task.deleteLater()


def test_task_comando_vacio_o_carpeta_inexistente_sin_traceback(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim.eqasim_actions import EqasimRunTask

    logged = _capture_log(monkeypatch)
    empty = EqasimRunTask("   ", str(tmp_path), str(tmp_path))
    missing = EqasimRunTask(
        f'"{sys.executable}" -c "print(1)"', str(tmp_path / "no-existe"),
        str(tmp_path))
    try:
        assert empty.run() is False
        assert "no tiene programa" in empty.error_msg
        assert missing.run() is False
        assert "no existe" in missing.error_msg
        joined = "\n".join(empty.log_lines) + "\n".join(missing.log_lines)
        assert "Traceback" not in joined
        assert empty.error_msg in logged
        assert missing.error_msg in logged
    finally:
        empty.deleteLater()
        missing.deleteLater()


def test_task_comando_con_comilla_sin_cerrar_precisa_la_causa(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim.eqasim_actions import EqasimRunTask

    logged = _capture_log(monkeypatch)
    task = EqasimRunTask('uv --project="C:\\Mi Repo', str(tmp_path),
                         str(tmp_path))
    try:
        assert task.run() is False
        assert "comilla sin cerrar" in task.error_msg
        assert task.error_msg in logged
    finally:
        task.deleteLater()


def test_task_cancelacion_en_vuelo_mata_el_proceso(qgis_app, tmp_path):
    from qgis.core import QgsFeedback

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    script = _write_sleeper(repo)
    feedback = QgsFeedback()
    task = _task(repo, out_dir, script=script, feedback=feedback)
    result = {}

    def worker():
        result["ok"] = task.run()

    thread = threading.Thread(target=worker, name="eqasim-test-task",
                              daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if "pipeline-iniciado" in _log_text(task):
                break
            time.sleep(0.05)
        assert "pipeline-iniciado" in _log_text(task)
        feedback.cancel()
        thread.join(20)
        assert not thread.is_alive()
        assert result.get("ok") is False
        assert task.killed is True
        assert task.finished_ok is False
        log = _log_text(task)
        assert "[cancelación]" in log
        assert task.kill_failed is False
    finally:
        if thread.is_alive():
            task.cancel()
            thread.join(10)
        task.deleteLater()


def test_task_cancelada_antes_de_arrancar_no_es_fallo(qgis_app, tmp_path):
    """Cancelar entre `addTask` y el arranque ⇒ cancelación, no `critical`."""
    from qgis.core import QgsFeedback

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    feedback = QgsFeedback()
    feedback.cancel()
    task = _task(repo, out_dir, feedback=feedback)
    try:
        assert task.run() is False
        assert task.finished_ok is None  # contrato: no llegó a ejecutarse
        assert task.killed is False
        assert "cancelada antes de arrancar" in task.error_msg.lower()
        assert "[cancelación]" in _log_text(task)
    finally:
        task.deleteLater()


# --------------------------------------------------------------- diálogo


def _settings_with(repo, command):
    from qgis2matsim import toolchain_logic as tl

    return FakeSettings({tl.KEY_EQASIM_DIR: str(repo),
                         tl.KEY_EQASIM_COMMAND: command})


def test_dialogo_precarga_dir_y_comando(qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    repo.mkdir()
    settings = _settings_with(repo, "conda run -n eq python -m synpp")
    dialog = EqasimDialog(None, settings=settings)
    try:
        assert os.path.normcase(os.path.normpath(
            dialog.dirWidget.filePath())) == os.path.normcase(str(repo))
        assert dialog.commandEdit.text() == (
            "conda run -n eq python -m synpp")
        assert "tal cual" in dialog.noteLabel.text()
        assert "no genera población" in dialog.noteLabel.text()
    finally:
        dialog.deleteLater()


def test_dialogo_sin_settings_muestra_el_comando_por_defecto(qgis_app):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    dialog = EqasimDialog(None, settings=FakeSettings())
    try:
        assert dialog.commandEdit.text() == tl.DEFAULT_EQASIM_COMMAND
        assert dialog.dirWidget.filePath() == ""
    finally:
        dialog.deleteLater()


def test_dialogo_done_persiste_dir_y_comando(qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "repo_eqasim"
    repo.mkdir()
    settings = FakeSettings()
    dialog = EqasimDialog(None, settings=settings)
    try:
        dialog.dirWidget.setFilePath(str(repo))
        dialog.commandEdit.setText("  uv run -m synpp config.yml  ")
        dialog.done(0)
        assert settings.values[tl.KEY_EQASIM_DIR] == tl.norm_path(str(repo))
        assert settings.values[tl.KEY_EQASIM_COMMAND] == (
            "uv run -m synpp config.yml")
    finally:
        dialog.deleteLater()


def test_dialogo_bloquea_lanzar_con_comando_vacio(qgis_app, tmp_path):
    from qgis.PyQt.QtWidgets import QDialogButtonBox
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    repo.mkdir()
    dialog = EqasimDialog(None, settings=FakeSettings())
    try:
        dialog.dirWidget.setFilePath(str(repo))
        dialog.outWidget.setFilePath(str(tmp_path / "salida"))
        dialog.commandEdit.setText("")
        dialog._refresh()
        assert "Escribe el comando" in dialog.statusLabel.text()
        ok = dialog.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        assert not ok.isEnabled()
        dialog.commandEdit.setText("uv run -m synpp config.yml")
        dialog._refresh()
        assert ok.isEnabled()
    finally:
        dialog.deleteLater()


# --------------------------------------------------- detección y guardado


class _FinishedTask:
    """Doble mínimo de `EqasimRunTask` ya terminado (`**overrides` ajusta)."""

    def __init__(self, out_dir, **overrides):
        self.finished_ok = True
        self.killed = False
        self.error_msg = ""
        self.out_dir = str(out_dir)
        self.exit_code = 0
        self.exit_status = "normal"
        self.duration_s = 1.0
        self.orphan_pid = 0
        self.kill_failed = False
        for key, value in overrides.items():
            setattr(self, key, value)


def _dialog(settings, out_dir):
    from qgis2matsim.eqasim_actions import EqasimDialog

    dialog = EqasimDialog(None, settings=settings)
    dialog.outWidget.setFilePath(str(out_dir))
    return dialog


def _reports(dialog):
    reported = []
    dialog._report = lambda kind, message: reported.append((kind, message))
    return reported


def _fake_task_manager(monkeypatch):
    """Sustituye `QgsApplication.taskManager()`; devuelve las tareas añadidas."""
    from qgis2matsim import eqasim_actions

    added = []

    class _Manager:
        @staticmethod
        def addTask(task):
            added.append(task)

    class _Application:
        @staticmethod
        def taskManager():
            return _Manager()

    monkeypatch.setattr(eqasim_actions, "QgsApplication", _Application)
    return added


def test_dialogo_guarda_jar_y_mainclass_del_manifiesto(qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.runner import KEY_JAR, KEY_MAIN_CLASS

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    (out_dir / "config.xml").write_text("<config/>", encoding="utf-8")
    jar = out_dir / "ile_de_france_run.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr(
            "META-INF/MANIFEST.MF",
            f"Manifest-Version: 1.0\nMain-Class: {EQASIM_MAIN}\n\n".encode())

    settings = FakeSettings()
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert settings.values[KEY_JAR] == tl.norm_path(str(jar))
        assert settings.values[KEY_MAIN_CLASS] == EQASIM_MAIN
        assert dialog.import_target == (tl.norm_path(str(out_dir)), None)
        assert dialog.result() == qt_compat.ACCEPTED
        assert any(kind == "success" for kind, _ in reported)
    finally:
        dialog.deleteLater()


def test_dialogo_varios_jars_prefiere_run_y_avisa(qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.runner import KEY_JAR

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    (out_dir / "config.xml").write_text("<config/>", encoding="utf-8")
    for name in ("auxiliar.jar", "ile_de_france_run.jar"):
        with zipfile.ZipFile(out_dir / name, "w") as archive:
            archive.writestr("clase.txt", b"x")

    settings = FakeSettings()
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert settings.values[KEY_JAR] == tl.norm_path(
            str(out_dir / "ile_de_france_run.jar"))
        warnings = [message for kind, message in reported
                    if kind == "warning"]
        assert any("varios .jar" in message for message in warnings)
        assert any("auxiliar.jar" in message for message in warnings)
        assert all("Traceback" not in message for _, message in reported)
    finally:
        dialog.deleteLater()


def test_dialogo_sin_jar_carga_escenario_y_avisa(qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.runner import KEY_JAR, KEY_MAIN_CLASS

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    (out_dir / "config.xml").write_text("<config/>", encoding="utf-8")
    settings = FakeSettings()
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert KEY_JAR not in settings.values
        assert KEY_MAIN_CLASS not in settings.values
        assert dialog.import_target == (tl.norm_path(str(out_dir)), None)
        warning = [text for kind, text in reported if kind == "warning"]
        assert warning and "ningún .jar" in warning[0]
    finally:
        dialog.deleteLater()


def test_dialogo_sin_config_xml_es_fallo_accionable_sin_traceback(
        qgis_app, tmp_path):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.runner import KEY_JAR

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    with zipfile.ZipFile(out_dir / "escenario_run.jar", "w") as archive:
        archive.writestr("clase.txt", b"x")
    settings = FakeSettings()
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert dialog.import_target is None
        assert KEY_JAR not in settings.values
        errors = [text for kind, text in reported if kind == "critical"]
        assert errors and "config.xml" in errors[0]
        assert tl.norm_path(str(out_dir)) in errors[0]
        log = dialog.logEdit.toPlainText()
        assert "[error]" in log
        assert "config.xml" in log
        assert "Traceback" not in log
    finally:
        dialog.deleteLater()


def test_dialogo_shutdown_detach_registra_y_cancela_la_tarea(
        qgis_app, tmp_path):
    """`shutdown()` retiene la tarea en `_ORPHAN_TASKS` y pide `cancel()`.

    Cancelar una tarea aún en cola emite `taskTerminated` en el acto; la sonda
    se conecta ANTES del detach, así que comprueba el registro en el momento
    exacto en que ocurre (la tarea sale del set al procesar ese fin).
    """
    from qgis2matsim import dialogs
    from qgis2matsim.eqasim_actions import EqasimDialog

    out_dir = tmp_path / "salida"
    repo = tmp_path / "eqasim"
    dialog = EqasimDialog(None, settings=FakeSettings())
    task = _task(repo, out_dir, script=_write_sleeper(repo))
    observed = []
    task.taskTerminated.connect(
        lambda: observed.append(task in dialogs._ORPHAN_TASKS))
    try:
        dialog._task = task
        dialog.shutdown()
        assert observed == [True]
        assert dialog._task is None
        assert task.isCanceled() is True
        assert task not in dialogs._ORPHAN_TASKS
    finally:
        dialogs._ORPHAN_TASKS.discard(task)
        dialog.deleteLater()
        task.deleteLater()


def test_dialogo_cancelacion_antes_de_arrancar_cierra_con_aviso(
        qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    dialog = _dialog(FakeSettings(), out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir, finished_ok=None)
        dialog._handle_finished()
        assert [kind for kind, _ in reported] == ["warning"]
        assert dialog.result() == qt_compat.REJECTED
        assert dialog._task is None
    finally:
        dialog.deleteLater()


def test_dialogo_cancelacion_con_pid_huerfano_avisa_tras_cerrar(
        qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    dialog = _dialog(FakeSettings(), out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(
            out_dir, finished_ok=False, killed=True, orphan_pid=4321,
            error_msg="Ejecución cancelada tras 3.0 s.")
        dialog._handle_finished()
        assert dialog.result() == qt_compat.REJECTED
        critical = [text for kind, text in reported if kind == "critical"]
        assert any("4321" in text and "mano" in text for text in critical)
    finally:
        dialog.deleteLater()


def test_dialogo_cancelacion_sin_kill_confirmado_avisa(qgis_app, tmp_path):
    out_dir = tmp_path / "salida"
    dialog = _dialog(FakeSettings(), out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(
            out_dir, finished_ok=False, killed=True, kill_failed=True,
            error_msg="Ejecución cancelada tras 3.0 s.")
        dialog._handle_finished()
        assert dialog.result() == qt_compat.REJECTED
        warnings = [text for kind, text in reported if kind == "warning"]
        assert any("no confirmó" in text for text in warnings)
        assert all(kind != "critical" for kind, _ in reported)
    finally:
        dialog.deleteLater()


def test_dialogo_fallo_de_io_al_leer_la_salida_no_propaga(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import eqasim_actions

    out_dir = tmp_path / "salida"
    out_dir.mkdir()

    def boom(_path):
        raise OSError("sin permisos")

    monkeypatch.setattr(eqasim_actions, "detect_eqasim_outputs", boom)
    dialog = _dialog(FakeSettings(), out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert dialog.import_target is None
        assert dialog._task is None
        assert any(kind == "critical" and "sin permisos" in text
                   for kind, text in reported)
        assert "sin permisos" in dialog.statusLabel.text()
    finally:
        dialog.deleteLater()


class _BrokenSettings(FakeSettings):
    """Persistencia que falla: lanzar igualmente es lo deseado."""

    def setValue(self, key, value):
        raise OSError("disco lleno")


def test_dialogo_start_no_propaga_fallo_al_guardar_settings(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    script = _write_toy(repo)
    added = _fake_task_manager(monkeypatch)
    settings = _BrokenSettings(
        {tl.KEY_EQASIM_DIR: str(repo),
         tl.KEY_EQASIM_COMMAND: _command(script, out_dir)})
    dialog = EqasimDialog(None, settings=settings)
    dialog.outWidget.setFilePath(str(out_dir))
    try:
        dialog._start()
        assert len(added) == 1
        assert dialog._task is added[0]
        log = dialog.logEdit.toPlainText()
        assert "[aviso]" in log and "disco lleno" in log
    finally:
        dialog._task = None
        dialog.deleteLater()


def test_dialogo_start_conecta_las_senales_y_guarda_una_sola_tarea(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    script = _write_toy(repo)
    added = _fake_task_manager(monkeypatch)
    dialog = EqasimDialog(
        None, settings=_settings_with(repo, _command(script, out_dir)))
    dialog.outWidget.setFilePath(str(out_dir))
    try:
        dialog._start()
        assert len(added) == 1
        first = added[0]
        assert dialog._task is first
        dialog._start()  # guard: una sola tarea en vuelo
        assert len(added) == 1

        # Las señales llegan a los handlers con nombre del diálogo.
        first.finished_ok = None
        first.taskTerminated.emit()
        assert dialog._task is None
        assert dialog.result() == qt_compat.REJECTED

        dialog._start()
        assert len(added) == 2
        second = added[1]
        second.finished_ok = None
        second.taskCompleted.emit()
        assert dialog._task is None
        assert dialog.result() == qt_compat.REJECTED
    finally:
        dialog._task = None
        dialog.deleteLater()


def test_dialogo_start_normaliza_la_carpeta_de_trabajo(
        qgis_app, tmp_path, monkeypatch):
    """El task recibe la ruta normalizada y el proceso corre EN esa carpeta."""
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    script = _write_toy(repo)
    added = _fake_task_manager(monkeypatch)
    raw = os.path.join(str(tmp_path), "sub", "..", repo.name)
    expected = tl.norm_path(raw)
    assert raw != expected and os.path.isdir(expected)
    dialog = EqasimDialog(
        None, settings=_settings_with(repo, _command(script, out_dir)))
    dialog.dirWidget.setFilePath(raw)
    dialog.outWidget.setFilePath(str(out_dir))
    try:
        dialog._start()
        assert len(added) == 1
        task = added[0]
        assert task.work_dir == expected
        assert task.run() is True, task.error_msg
        marker = os.path.join(expected, "cwd.txt")
        assert os.path.isfile(marker)
        with open(marker, encoding="utf-8") as handle:
            marker_text = handle.read()
        assert os.path.normcase(marker_text) == os.path.normcase(expected)
    finally:
        dialog._task = None
        dialog.deleteLater()


def test_dialogo_sin_jar_conserva_el_motor_previo(qgis_app, tmp_path):
    from qgis2matsim.runner import KEY_JAR, KEY_MAIN_CLASS

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    (out_dir / "config.xml").write_text("<config/>", encoding="utf-8")
    settings = FakeSettings({KEY_JAR: r"C:\motor\viejo.jar",
                             KEY_MAIN_CLASS: "viejo.Runner"})
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert settings.values[KEY_JAR] == r"C:\motor\viejo.jar"
        assert settings.values[KEY_MAIN_CLASS] == "viejo.Runner"
        warnings = [text for kind, text in reported if kind == "warning"]
        assert any("ningún .jar" in text and "viejo.jar" in text
                   for text in warnings)
        success = [text for kind, text in reported if kind == "success"]
        assert "se conserva el motor ya configurado" in success[0]
        assert "viejo.jar" in success[0]
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("previous_class", ["viejo.Runner", ""])
def test_dialogo_jar_sin_mainclass_conserva_la_clase_previa(
        qgis_app, tmp_path, previous_class):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.runner import KEY_JAR, KEY_MAIN_CLASS

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    (out_dir / "config.xml").write_text("<config/>", encoding="utf-8")
    with zipfile.ZipFile(out_dir / "nuevo.jar", "w") as archive:
        archive.writestr("clase.txt", b"x")
    settings = FakeSettings({KEY_JAR: "viejo.jar"})
    if previous_class:
        settings.values[KEY_MAIN_CLASS] = previous_class
    dialog = _dialog(settings, out_dir)
    reported = _reports(dialog)
    try:
        dialog._task = _FinishedTask(out_dir)
        dialog._handle_finished()
        assert settings.values[KEY_JAR] == tl.norm_path(
            str(out_dir / "nuevo.jar"))
        warnings = [text for kind, text in reported if kind == "warning"]
        if previous_class:
            assert settings.values[KEY_MAIN_CLASS] == previous_class
            assert any("no declara Main-Class" in text
                       and previous_class in text for text in warnings)
        else:
            assert KEY_MAIN_CLASS not in settings.values
            assert any("no hay clase runner previa" in text
                       for text in warnings)
    finally:
        dialog.deleteLater()


def test_dialogo_status_label_colorea_por_estado(qgis_app, tmp_path):
    from qgis2matsim import eqasim_actions
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    repo.mkdir()
    out_dir = tmp_path / "salida"
    dialog = EqasimDialog(None, settings=FakeSettings())
    try:
        dialog.dirWidget.setFilePath(str(repo))
        dialog.outWidget.setFilePath(str(out_dir))
        dialog.commandEdit.setText("uv run -m synpp")
        dialog._refresh()
        assert "Listo" in dialog.statusLabel.text()
        assert eqasim_actions.OK_COLOR in dialog.statusLabel.styleSheet()
        assert eqasim_actions.ERROR_COLOR not in dialog.statusLabel.styleSheet()

        dialog.commandEdit.setText("")
        dialog._refresh()
        assert eqasim_actions.ERROR_COLOR in dialog.statusLabel.styleSheet()

        dialog.commandEdit.setText("uv run -m synpp")
        dialog._task = _FinishedTask(out_dir)
        dialog._refresh()
        assert "Ejecutando" in dialog.statusLabel.text()
        assert eqasim_actions.ERROR_COLOR not in dialog.statusLabel.styleSheet()
    finally:
        dialog._task = None
        dialog.deleteLater()


def test_dialogo_pide_confirmacion_al_cancelar_en_curso(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim.eqasim_actions import EqasimDialog

    out_dir = tmp_path / "salida"
    repo = tmp_path / "eqasim"
    dialog = EqasimDialog(None, settings=FakeSettings())
    task = _task(repo, out_dir, script=_write_sleeper(repo))
    try:
        dialog._task = task
        monkeypatch.setattr(dialog, "_confirm_cancel", lambda: False)
        dialog.reject()
        assert dialog._task is task
        assert task.isCanceled() is False

        monkeypatch.setattr(dialog, "_confirm_cancel", lambda: True)
        dialog.reject()
        assert task.isCanceled() is True
        assert dialog._task is task  # sin gestor que emita el fin
        assert "Cancelación solicitada" in dialog.statusLabel.text()
    finally:
        dialog._task = None
        dialog.deleteLater()


def test_dialogo_no_cierra_sin_confirmacion_en_close_event(
        qgis_app, tmp_path, monkeypatch):
    from qgis.PyQt.QtGui import QCloseEvent
    from qgis2matsim.eqasim_actions import EqasimDialog

    out_dir = tmp_path / "salida"
    repo = tmp_path / "eqasim"
    dialog = EqasimDialog(None, settings=FakeSettings())
    task = _task(repo, out_dir, script=_write_sleeper(repo))
    try:
        dialog._task = task
        monkeypatch.setattr(dialog, "_confirm_cancel", lambda: False)
        event = QCloseEvent()
        dialog.closeEvent(event)
        assert event.isAccepted() is False
        assert dialog._task is task
    finally:
        dialog._task = None
        dialog.deleteLater()


# --------------------------------------------------------- mixin y menú


def test_mixin_carga_el_escenario_con_la_carpeta_correcta(qgis_app, tmp_path,
                                                          monkeypatch):
    from qgis2matsim import eqasim_actions

    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    opened_with = []
    written = {}

    class _FakeDialog:
        def __init__(self, iface, parent=None, settings=None):
            self.import_target = (str(out_dir), None)

        def exec(self):
            pass

        def deleteLater(self):
            pass

    class _Settings:
        def setValue(self, key, value):
            written[key] = value

    class _Host(eqasim_actions.EqasimActions):
        def __init__(self):
            self.iface = None

        def _open_import_dialog(self, _checked=False):
            opened_with.append("import")

    monkeypatch.setattr(eqasim_actions, "EqasimDialog", _FakeDialog)
    monkeypatch.setattr(eqasim_actions, "QgsSettings", _Settings)
    host = _Host()
    host._open_eqasim_generate()
    assert opened_with == ["import"]
    assert written["QGIS2MATSim/import/scenario_dir"] == str(out_dir)
    assert host.eqasim_dialog is None


def test_standard_button_resuelve_los_botones(qgis_app):
    from qgis2matsim.eqasim_actions import _standard_button

    assert _standard_button("Yes") != _standard_button("No")


def test_action_specs_y_dialog_attrs(qgis_app):
    from qgis2matsim import eqasim_actions

    class Plugin:
        def _open_eqasim_generate(self, _checked=False):
            pass

    plugin = Plugin()
    specs = eqasim_actions.action_specs(plugin)
    assert len(specs) == 1
    spec = specs[0]
    assert spec["title"] == "Lanzar pipeline Eqasim (externo)…"
    assert spec["object_name"] == "qgis2matsimEqasimGenerate"
    assert spec["checkable"] is False
    assert spec["slot"].__self__ is plugin
    assert spec["slot"].__func__.__name__ == "_open_eqasim_generate"
    assert eqasim_actions.EQASIM_ACTION == "qgis2matsimEqasimGenerate"
    assert eqasim_actions.ACTION_GROUP == "Datos"
    assert "eqasim_dialog" in eqasim_actions.DIALOG_ATTRS


# ------------------------------------------------------------ asistente


def test_asistente_precarga_y_persiste_la_seccion_eqasim(qgis_app, tmp_path):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl

    repo = tmp_path / "repo_eqasim"
    repo.mkdir()
    settings = _settings_with(repo, "uv run -m synpp config.yml")
    dialog = ta.ToolchainAssistantDialog(None, settings=settings)
    try:
        assert os.path.normcase(os.path.normpath(
            dialog.eqasimDirWidget.filePath())) == os.path.normcase(str(repo))
        assert dialog.eqasimCommandEdit.text() == "uv run -m synpp config.yml"
        assert "tal cual" in dialog.eqasimNoteLabel.text()

        new_repo = tmp_path / "otro_repo"
        new_repo.mkdir()
        dialog.eqasimDirWidget.setFilePath(str(new_repo))
        dialog.eqasimCommandEdit.setText(
            "  conda run -n eq python -m synpp  ")
        dialog.done(0)
        assert settings.values[tl.KEY_EQASIM_DIR] == tl.norm_path(
            str(new_repo))
        assert settings.values[tl.KEY_EQASIM_COMMAND] == (
            "conda run -n eq python -m synpp")
    finally:
        dialog.deleteLater()


def test_asistente_muestra_el_comando_por_defecto(qgis_app):
    from qgis2matsim import toolchain_assistant as ta
    from qgis2matsim import toolchain_logic as tl

    dialog = ta.ToolchainAssistantDialog(None, settings=FakeSettings())
    try:
        assert dialog.eqasimCommandEdit.text() == tl.DEFAULT_EQASIM_COMMAND
        assert dialog.eqasimCommandEdit.placeholderText() == (
            tl.DEFAULT_EQASIM_COMMAND)
    finally:
        dialog.done(0)
        dialog.deleteLater()


# --------------------------------------- resolución de uv / entorno (15.4)


class _FakeProcess:
    """QProcess doble: arranca, termina con éxito y registra argv y entorno."""

    instances = []
    NotRunning = qt_compat.NOT_RUNNING
    Running = qt_compat.RUNNING
    MergedChannels = qt_compat.MERGED_CHANNELS
    NormalExit = qt_compat.NORMAL_EXIT
    CrashExit = qt_compat.CRASH_EXIT
    FailedToStart = qt_compat.FAILED_TO_START

    def __init__(self, parent=None):
        self.parent = parent
        self.environment = None
        self.work_dir = ""
        self.program = ""
        self.args = []
        self._state = self.NotRunning
        _FakeProcess.instances.append(self)

    def setProcessChannelMode(self, mode):
        self.mode = mode

    def setWorkingDirectory(self, path):
        self.work_dir = path

    def setProcessEnvironment(self, environment):
        self.environment = environment

    def start(self, program, args):
        self.program = program
        self.args = list(args)
        self._state = self.Running

    def waitForStarted(self, timeout):
        return True

    def processId(self):
        return 0

    def state(self):
        return self._state

    def waitForReadyRead(self, timeout):
        return False

    def readAll(self):
        return b""

    def waitForFinished(self, timeout):
        self._state = self.NotRunning
        return True

    def exitCode(self):
        return 0

    def exitStatus(self):
        return self.NormalExit

    def errorString(self):
        return ""

    def kill(self):
        self._state = self.NotRunning


def test_task_resuelve_uv_y_lo_usa_como_programa(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import eqasim_actions
    from qgis2matsim import toolchain_logic as tl

    repo = tmp_path / "eqasim"
    repo.mkdir()
    resolved = str(tmp_path / "tools" /
                   ("uv.exe" if os.name == "nt" else "uv"))
    monkeypatch.setattr(tl, "find_uv", lambda *args, **kwargs: resolved)
    monkeypatch.setattr(eqasim_actions, "QProcess", _FakeProcess)
    _FakeProcess.instances.clear()
    task = eqasim_actions.EqasimRunTask(
        tl.DEFAULT_EQASIM_COMMAND, str(repo), str(tmp_path / "salida"))
    try:
        assert task.run() is True, task.error_msg
        assert f"[uv] {resolved}" in _log_text(task)
    finally:
        task.deleteLater()
    process = _FakeProcess.instances[0]
    assert process.program == resolved
    assert process.args == ["run", "-m", "synpp", "config.yml"]


def test_task_sin_uv_falla_accionable_sin_lanzar_proceso(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import eqasim_actions
    from qgis2matsim import toolchain_logic as tl

    repo = tmp_path / "eqasim"
    repo.mkdir()
    monkeypatch.setattr(tl, "find_uv", lambda *args, **kwargs: None)
    monkeypatch.setattr(eqasim_actions, "QProcess", _FakeProcess)
    _FakeProcess.instances.clear()
    task = eqasim_actions.EqasimRunTask(
        "uv run -m synpp config.yml", str(repo), str(tmp_path / "salida"))
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "uv" in task.error_msg
        assert "Configurar herramientas" in task.error_msg
    finally:
        task.deleteLater()
    assert _FakeProcess.instances == []


def test_task_comando_ajeno_no_resuelve_uv(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import eqasim_actions
    from qgis2matsim import toolchain_logic as tl

    repo = tmp_path / "eqasim"
    repo.mkdir()
    calls = []
    monkeypatch.setattr(tl, "find_uv",
                        lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(eqasim_actions, "QProcess", _FakeProcess)
    _FakeProcess.instances.clear()
    task = eqasim_actions.EqasimRunTask(
        f'"{sys.executable}" -c "pass"', str(repo), str(tmp_path / "salida"))
    try:
        assert task.run() is True, task.error_msg
    finally:
        task.deleteLater()
    assert calls == []
    assert _FakeProcess.instances[0].program == sys.executable


def test_task_limpia_pythonhome_y_pythonpath_del_entorno(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import eqasim_actions

    repo = tmp_path / "eqasim"
    repo.mkdir()
    monkeypatch.setenv("PYTHONHOME", "C:/falso_home")
    monkeypatch.setenv("PYTHONPATH", "C:/falso_path")
    monkeypatch.setenv("QGIS2MATSIM_KEEP", "1")
    monkeypatch.setattr(eqasim_actions, "QProcess", _FakeProcess)
    _FakeProcess.instances.clear()
    task = eqasim_actions.EqasimRunTask(
        f'"{sys.executable}" -c "pass"', str(repo), str(tmp_path / "salida"))
    try:
        assert task.run() is True, task.error_msg
    finally:
        task.deleteLater()
    environment = _FakeProcess.instances[0].environment
    assert environment is not None
    assert environment.contains("PYTHONHOME") is False
    assert environment.contains("PYTHONPATH") is False
    assert environment.contains("QGIS2MATSIM_KEEP") is True


def test_task_no_hereda_pythonhome_en_el_proceso_hijo(
        qgis_app, tmp_path, monkeypatch):
    """Test real de herencia: el hijo imprime lo que ve en su entorno."""
    from qgis2matsim import eqasim_actions

    repo = tmp_path / "eqasim"
    repo.mkdir()
    out_dir = tmp_path / "salida"
    script = repo / "env_check.py"
    script.write_text(
        "import os, sys\n"
        "print('PYTHONHOME=' + str(os.environ.get('PYTHONHOME')), flush=True)\n"
        "print('PYTHONPATH=' + str(os.environ.get('PYTHONPATH')), flush=True)\n"
        "sys.exit(0)\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONHOME", "C:/falso_home")
    monkeypatch.setenv("PYTHONPATH", "C:/falso_path")
    task = eqasim_actions.EqasimRunTask(
        _command(script, out_dir), str(repo), str(out_dir))
    try:
        assert task.run() is True, task.error_msg
    finally:
        task.deleteLater()
    text = _log_text(task)
    assert "PYTHONHOME=None" in text
    assert "PYTHONPATH=None" in text


def test_dialogo_pasa_la_ruta_de_uv_configurada_al_task(
        qgis_app, tmp_path, monkeypatch):
    from qgis2matsim import toolchain_logic as tl
    from qgis2matsim.eqasim_actions import EqasimDialog

    repo = tmp_path / "eqasim"
    out_dir = tmp_path / "salida"
    script = _write_toy(repo)
    added = _fake_task_manager(monkeypatch)
    uv = tmp_path / "uv.exe"
    settings = FakeSettings({tl.KEY_EQASIM_DIR: str(repo),
                             tl.KEY_EQASIM_COMMAND: _command(script, out_dir),
                             tl.KEY_EQASIM_UV: str(uv)})
    dialog = EqasimDialog(None, settings=settings)
    dialog.outWidget.setFilePath(str(out_dir))
    try:
        dialog._start()
        assert len(added) == 1
        assert added[0].uv_exe == str(uv)
    finally:
        dialog._task = None
        dialog.deleteLater()
