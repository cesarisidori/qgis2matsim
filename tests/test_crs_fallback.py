"""R3 (0.11.13): el flag de no-fallback de pyproj en ``matsimkit.crs``.

Tras ``unload()`` el proceso QGIS sigue vivo: ``set_backend(None)`` restaura
el default y el próximo ``get_backend()`` (worker detached, recarga parcial)
construiría ``PyprojBackend`` — dos runtimes PROJ en el mismo proceso →
``access violation`` latente. El plugin desactiva el fallback con
``allow_pyproj_fallback(False)``; el core/CLI no toca el flag (default
``True``: comportamiento histórico intacto).
"""
import importlib.util

from matsimkit import crs as crs_mod
from matsimkit.crs import PyprojBackend


class _FakeBackend:
    """Backend anfitrión mínimo (como ``OsrCrsBackend``), sin PROJ."""

    name = "fake-osr"

    def transform(self, x, y, src, dst):
        return x, y

    def epsg_of(self, crs):
        return None

    def to_wkt(self, crs):
        return "GEOGCS[\"fake\"]"


def test_get_backend_sin_fallback_no_construye_pyproj(monkeypatch):
    """R3(a): fallback desactivado → None aunque pyproj esté instalado."""
    sentinel = object()
    constructed: list[int] = []

    def _fake_pyproj_backend():
        constructed.append(1)
        return sentinel

    monkeypatch.setattr(crs_mod, "PyprojBackend", _fake_pyproj_backend)
    crs_mod.set_backend(None)
    crs_mod.allow_pyproj_fallback(False)
    try:
        assert crs_mod.get_backend() is None
        assert constructed == []  # sin import de pyproj ni construcción
        try:
            crs_mod.require_backend()
        except crs_mod.NoCrsBackendError:
            pass
        else:
            raise AssertionError("require_backend debería fallar sin backend")
    finally:
        crs_mod.set_backend(None)
        crs_mod.allow_pyproj_fallback(True)


def test_get_backend_fallback_por_defecto_intacto():
    """R3(b): sin tocar el flag, el comportamiento histórico se conserva."""
    crs_mod.set_backend(None)
    try:
        assert crs_mod._ALLOW_PYPROJ_FALLBACK is True
        backend = crs_mod.get_backend()
        if importlib.util.find_spec("pyproj") is None:
            assert backend is None
        else:
            assert isinstance(backend, PyprojBackend)
    finally:
        crs_mod.set_backend(None)


def test_secuencia_plugin_unload_y_initgui(monkeypatch):
    """R3(c): set_backend(osr) → unload (None + sin fallback) → None;
    initGui (fallback True + osr) → osr; sin override → pyproj otra vez."""
    sentinel = object()
    monkeypatch.setattr(crs_mod, "PyprojBackend", lambda: sentinel)
    fake = _FakeBackend()
    try:
        crs_mod.set_backend(fake)
        assert crs_mod.get_backend() is fake
        # unload(): restaurar default y prohibir el fallback pyproj.
        crs_mod.set_backend(None)
        crs_mod.allow_pyproj_fallback(False)
        assert crs_mod.get_backend() is None
        # initGui() de una recarga: reactivar fallback y registrar osr.
        crs_mod.allow_pyproj_fallback(True)
        crs_mod.set_backend(fake)
        assert crs_mod.get_backend() is fake
        # CLI/core: sin override, el fallback pyproj vuelve a operar.
        crs_mod.set_backend(None)
        assert crs_mod.get_backend() is sentinel
    finally:
        crs_mod.set_backend(None)
        crs_mod.allow_pyproj_fallback(True)
