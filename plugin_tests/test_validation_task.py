"""Timeout y cancelación de la revalidación (`ValidationTask`, 0.9.1).

El panel de validación se quedaba esperando para siempre cuando `revalidate`
no terminaba (GPKG bloqueado, escenario enorme). Ahora la tarea corre el
trabajo en un hilo propio y espera con deadline: pasado el timeout aborta con
mensaje accionable y el panel se libera. Se ejecutan los tasks síncronos
(mismo código que el hilo de trabajo de QGIS). Requiere PyQGIS.
"""

import shutil
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCENARIO = REPO / "tests" / "fixtures" / "scenario_min"


def _session_gpkg(tmp_path) -> str:
    from matsimkit import Scenario

    gpkg = tmp_path / "sesion.gpkg"
    Scenario.load(str(SCENARIO), out_gpkg=str(gpkg), crs="EPSG:2154").close()
    return str(gpkg)


def test_validation_task_completa_normal(qgis_app, tmp_path):
    from qgis2matsim.tasks import ValidationTask

    gpkg = _session_gpkg(tmp_path)
    task = ValidationTask(gpkg)
    try:
        assert task.run() is True, task.error_msg
        assert task.finished_ok is True
        assert task.summary["gpkg"].endswith("sesion.gpkg")
        assert task.result_msg
    finally:
        task.cancel()


def test_validation_task_timeout_aborta(qgis_app, tmp_path, monkeypatch):
    import qgis2matsim.tasks as tasks

    def lento(gpkg_path, overrides=None, progress=None, rules_path=None):
        time.sleep(5)
        return True, "no debió llegar", None

    monkeypatch.setattr(tasks, "revalidate", lento)
    from qgis2matsim.tasks import ValidationTask

    gpkg = _session_gpkg(tmp_path)
    task = ValidationTask(gpkg, timeout_s=1)
    started = time.monotonic()
    try:
        assert task.run() is False
        elapsed = time.monotonic() - started
        assert elapsed < 4  # abortó a ~1 s, no esperó los 5 del hilo
        assert task.finished_ok is False
        assert "no terminó en 1 s" in task.error_msg
        assert "bloqueado" in task.error_msg
    finally:
        task.cancel()


def test_validation_task_cancelado_en_la_espera(qgis_app, tmp_path, monkeypatch):
    import qgis2matsim.tasks as tasks

    def lento(gpkg_path, overrides=None, progress=None, rules_path=None):
        time.sleep(5)
        return True, "no debió llegar", None

    monkeypatch.setattr(tasks, "revalidate", lento)
    from qgis2matsim.tasks import ValidationTask

    gpkg = _session_gpkg(tmp_path)
    task = ValidationTask(gpkg, timeout_s=10)

    def pedir_cancel():
        time.sleep(0.2)
        task.cancel()

    timer = threading.Timer(0.2, pedir_cancel)
    timer.start()
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert task.error_msg == "Revalidación cancelada por el usuario."
    finally:
        timer.join()
        task.cancel()


def test_validation_task_error_del_trabajo_reporta(qgis_app, tmp_path, monkeypatch):
    import qgis2matsim.tasks as tasks

    def rompe(gpkg_path, overrides=None, progress=None, rules_path=None):
        raise RuntimeError("fallo interno de prueba")

    monkeypatch.setattr(tasks, "revalidate", rompe)
    from qgis2matsim.tasks import ValidationTask

    gpkg = _session_gpkg(tmp_path)
    task = ValidationTask(gpkg)
    try:
        assert task.run() is False
        assert task.finished_ok is False
        assert "fallo interno de prueba" in task.error_msg
    finally:
        task.cancel()


def test_session_gpkg_fixture_sano(tmp_path):
    """El GPKG de la sesión es un matsimkit válido (precondición de los tests)."""
    from qgis2matsim.validate_logic import load_findings

    gpkg = _session_gpkg(tmp_path)
    ok, msg, findings = load_findings(gpkg)
    assert ok is True  # GPKG válido sin foto previa: lista vacía accionable
    assert findings == []
    assert "Revalidar" in msg


# ------------------------------------------- panel: restore sin autoarranque

def test_restore_no_lanza_auto_revalidado(qgis_app, tmp_path, monkeypatch):
    """Abrir el panel con un GPKG recordado (Hannover) NO debe auto-validar:
    era el bloqueo que repetía la revalidación del escenario anterior en cada
    apertura del dock."""
    gpkg = _session_gpkg(tmp_path)
    lanzadas = []

    import qgis2matsim.panel as panel_module

    monkeypatch.setattr(
        panel_module.ValidationPanel, "_start_revalidate",
        lambda self, _checked=False: lanzadas.append(
            self.gpkgWidget.filePath().strip()))

    from qgis.PyQt.QtWidgets import QWidget

    from qgis2matsim.panel import (KEY_VALIDATE_AUTO, KEY_VALIDATE_GPKG,
                                   KEY_VALIDATE_FILTER, ValidationPanel)

    iface = type("I", (), {"messageBar": lambda self: None})()
    parent = QWidget()  # mantener vivo: su destrucción borra los widgets internos
    panel = ValidationPanel(iface, parent)
    panel._settings.setValue(KEY_VALIDATE_AUTO, True)
    panel._settings.setValue(KEY_VALIDATE_GPKG, str(gpkg))
    panel._settings.setValue(KEY_VALIDATE_FILTER, "")
    try:
        panel._restore_settings()
        assert panel.gpkgWidget.filePath() == str(gpkg)
        assert lanzadas == []  # restauración sin autoarranque
        # en cambio, un cambio DE USUARIO sí dispara el auto
        panel._on_gpkg_changed()
        assert lanzadas == [str(gpkg)]
    finally:
        try:
            panel.deleteLater()
        except RuntimeError:
            pass  # ya destruido con su parent


def test_gpkg_inexistente_se_limpia(qgis_app, tmp_path, monkeypatch):
    """El GPKG recordado que ya no existe no bloquea: se limpia y pide otro."""
    fantasma = tmp_path / "borrado.gpkg"
    import qgis2matsim.panel as panel_module

    monkeypatch.setattr(
        panel_module.ValidationPanel, "_start_revalidate",
        lambda self, _checked=False: None)

    from qgis.PyQt.QtWidgets import QWidget

    from qgis2matsim.panel import (KEY_VALIDATE_AUTO, KEY_VALIDATE_GPKG,
                                   KEY_VALIDATE_FILTER, ValidationPanel)

    iface = type("I", (), {"messageBar": lambda self: None})()
    parent = QWidget()  # mantener vivo: su destrucción borra los widgets internos
    panel = ValidationPanel(iface, parent)
    panel._settings.setValue(KEY_VALIDATE_AUTO, True)
    panel._settings.setValue(KEY_VALIDATE_GPKG, str(fantasma))
    panel._settings.setValue(KEY_VALIDATE_FILTER, "")
    try:
        panel._restore_settings()
        assert panel.gpkgWidget.filePath() == ""
        assert panel._settings.value(KEY_VALIDATE_GPKG, "", type=str) == ""
        assert "ya no existe" in panel.statusLabel.text()
    finally:
        try:
            panel.deleteLater()
        except RuntimeError:
            pass  # ya destruido con su parent
