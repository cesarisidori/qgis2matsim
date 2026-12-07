"""Interfaz de CRS/transformación desacoplada de pyproj (K4).

El core define `CrsBackend`; la CLI usa el backend pyproj (opcional) y el
plugin de QGIS inyecta el suyo con `set_backend` (osr/GDAL, el PROJ que el
proceso ya tiene cargado: importar pyproj dentro de QGIS carga un segundo PROJ
y puede tumbar el proceso). Sin backend disponible,
`get_backend()` devuelve None y las operaciones que requieren CRS fallan con
mensaje claro; `doctor` reporta el estado.

Thread-safety
-------------
`_PYPROJ_LOCK` serializa **todas** las llamadas a pyproj porque PROJ no es
thread-safe en QGIS: el contexto de PROJ y la carga perezosa de ``proj.db``
se inicializan desde el hilo que hace la primera llamada, y dos hilos que
entran a la vez (QgsTask en segundo plano + GUI) pueden provocar un
``Windows fatal exception: access violation`` dentro de pyproj. El lock cubre
solo el bloque pyproj (crear ``CRS``/``Transformer``, ``to_epsg``,
``to_wkt``, ``transform``), nunca I/O ni trabajo largo: el hilo que espera
solo aguanta una llamada corta de CRS. El ``Transformer`` es **por hilo**
(``threading.local``): pyproj no comparte sus objetos nativos entre hilos,
se reutiliza por par (src, dst) para no construirlo en cada punto. Vive aquí,
en el backend, y no en el plugin, porque las reglas de validación (p.ej.
CRS-002) corren en el core y también pueden ejecutarse desde la CLI en otros
procesos/hilos.
"""
from __future__ import annotations

import threading
from typing import Protocol

#: Serializa pyproj porque PROJ no es thread-safe en QGIS (ver docstring).
_PYPROJ_LOCK = threading.Lock()

#: Cache de ``Transformer`` por hilo: los objetos nativos de pyproj no se
#: comparten entre hilos; dentro de uno se reutiliza por par (src, dst).
_TRANSFORMER_LOCAL = threading.local()


def _thread_transformers() -> dict:
    """Dict de ``Transformer`` del hilo actual (clave ``(src, dst)``)."""
    cache = getattr(_TRANSFORMER_LOCAL, "cache", None)
    if cache is None:
        cache = {}
        _TRANSFORMER_LOCAL.cache = cache
    return cache


class CrsError(RuntimeError):
    pass


class NoCrsBackendError(CrsError):
    MSG = (
        "No hay backend de CRS disponible: dentro de QGIS el plugin registra "
        "el backend osr; en la CLI instala pyproj (opcional) — nunca con pip "
        "en el Python de QGIS (doble PROJ)."
    )

    def __init__(self) -> None:
        super().__init__(self.MSG)


class CrsBackend(Protocol):
    name: str

    def transform(self, x: float, y: float, src: str, dst: str) -> tuple[float, float]:
        """Transforma un punto de src a dst (EPSG:XXXX / WKT / PROJ strings)."""
        ...

    def epsg_of(self, crs: str) -> int | None:
        """Devuelve el código EPSG de una definición de CRS, si es determinable."""
        ...

    def to_wkt(self, crs: str) -> str:
        """WKT1_GDAL del CRS (para gpkg_spatial_ref_sys)."""
        ...


class PyprojBackend:
    name = "pyproj"

    def __init__(self) -> None:
        # El import inicializa el data dir de PROJ: también va bajo el lock.
        with _PYPROJ_LOCK:
            import pyproj  # noqa: F401

        self._pyproj = pyproj

    def transform(self, x: float, y: float, src: str, dst: str) -> tuple[float, float]:
        with _PYPROJ_LOCK:
            key = (src, dst)
            tr = _thread_transformers().get(key)
            if tr is None:
                tr = self._pyproj.Transformer.from_crs(src, dst, always_xy=True)
                _thread_transformers()[key] = tr
            tx, ty = tr.transform(x, y)
        return float(tx), float(ty)

    def epsg_of(self, crs: str) -> int | None:
        from .model import parse_epsg

        direct = parse_epsg(crs)
        if direct is not None:
            return direct
        try:
            with _PYPROJ_LOCK:
                info = self._pyproj.CRS(crs).to_epsg()
            return int(info) if info else None
        except Exception:
            return None

    def to_wkt(self, crs: str) -> str:
        with _PYPROJ_LOCK:
            return self._pyproj.CRS(crs).to_wkt(version="WKT1_GDAL")


#: Backend inyectado por el anfitrión (el plugin de QGIS registra ``osr`` y
#: evita importar pyproj: dos runtime PROJ en el proceso → access violation).
_OVERRIDE: CrsBackend | None = None


def set_backend(backend: CrsBackend | None) -> None:
    """Registra el backend que deben usar `get_backend`/`transform_point`.

    Pensado para que un anfitrión con un PROJ ya cargado (el plugin de QGIS
    inyecta ``osr``/GDAL) evite el doble PROJ que provoca el crasheo descrito
    en el docstring del módulo. ``None`` restaura el comportamiento por
    defecto (pyproj si está instalado).
    """
    global _OVERRIDE
    _OVERRIDE = backend


def get_backend() -> CrsBackend | None:
    """Backend del anfitrión si lo inyectó; si no, pyproj. None → sin CRS."""
    if _OVERRIDE is not None:
        return _OVERRIDE
    try:
        return PyprojBackend()
    except ImportError:
        return None


def require_backend() -> CrsBackend:
    backend = get_backend()
    if backend is None:
        raise NoCrsBackendError()
    return backend


def transform_point(x: float, y: float, src: str, dst: str) -> tuple[float, float]:
    backend = get_backend()
    if backend is None:
        raise NoCrsBackendError()
    return backend.transform(x, y, src, dst)


def plausible_wgs84(lon: float, lat: float) -> bool:
    """Heurística CRS-002: ¿lon/lat dentro de rangos terrestres plausibles?"""
    return -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0
