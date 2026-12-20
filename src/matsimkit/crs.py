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

from .model import parse_epsg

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

#: Fallback a pyproj permitido. El anfitrión QGIS lo desactiva en ``unload``:
#: tras ``set_backend(None)`` el proceso QGIS sigue vivo y un ``get_backend``
#: tardío (worker detached, recarga parcial de módulos) construiría
#: ``PyprojBackend`` — dos runtimes PROJ en el mismo proceso. El core y la
#: CLI nunca lo tocan: el default ``True`` conserva el comportamiento
#: histórico (ver docstring de :func:`get_backend`).
_ALLOW_PYPROJ_FALLBACK = True


def allow_pyproj_fallback(enabled: bool) -> None:
    """Activa/desactiva el fallback a pyproj sin backend inyectado.

    Con ``False``, ``get_backend()`` devuelve ``None`` cuando no hay override,
    sin intentar construir ``PyprojBackend`` (no importa pyproj aunque esté
    instalado). El plugin de QGIS lo desactiva en ``unload`` y lo reactiva en
    ``initGui``; el core/CLI no lo llama (default ``True``).
    """
    global _ALLOW_PYPROJ_FALLBACK
    _ALLOW_PYPROJ_FALLBACK = bool(enabled)


def set_backend(backend: CrsBackend | None) -> None:
    """Registra el backend que deben usar `get_backend`/`transform_point`.

    Pensado para que un anfitrión con un PROJ ya cargado (el plugin de QGIS
    inyecta ``osr``/GDAL) evite el doble PROJ que provoca el crasheo descrito
    en el docstring del módulo. ``None`` restaura el comportamiento por
    defecto (pyproj si está instalado), salvo que el anfitrión haya
    desactivado antes el fallback con :func:`allow_pyproj_fallback(False)` —
    entonces ``get_backend()`` devuelve ``None`` sin importar pyproj, como
    hace el plugin de QGIS en ``unload``.
    """
    global _OVERRIDE
    _OVERRIDE = backend


def get_backend() -> CrsBackend | None:
    """Backend del anfitrión si lo inyectó; si no, pyproj. None → sin CRS.

    Sin override, el fallback a pyproj solo se intenta si el flag está
    activo (:func:`allow_pyproj_fallback`): desactivado, ``None`` significa
    "sin backend" en vez de "sin pyproj instalado".
    """
    if _OVERRIDE is not None:
        return _OVERRIDE
    if not _ALLOW_PYPROJ_FALLBACK:
        return None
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


# --------------------------------------------------------------------------- #
# Detección de CRS geográfico (fuente única; osm_import la re-exporta)

#: Códigos EPSG geográficos habituales (lat/lon). Un CRS geográfico en MATSim
#: produce longitudes/velocidades sin sentido; se rechaza antes de lanzar.
_GEOGRAPHIC_EPSG = {4326, 4258, 4269, 4277, 4283, 4171, 4322, 4979}

#: EPSG proyectados conocidos → definición proj4 para ``netconvert --proj``.
_KNOWN_PROJ4 = {
    2154: ("+proj=lcc +lat_0=46.5 +lon_0=3 +lat_1=49 +lat_2=44 "
           "+x_0=700000 +y_0=6600000 +ellps=GRS80 "
           "+towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    3035: ("+proj=laea +lat_0=52 +lon_0=10 +x_0=4321000 +y_0=3210000 "
           "+ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
    3857: ("+proj=merc +a=6378137 +b=6378137 +lat_ts=0 +lon_0=0 "
           "+x_0=0 +y_0=0 +k=1 +units=m +nadgrids=@null +wktext "
           "+no_defs"),
}

#: Serializa las llamadas a osr hechas desde el núcleo (osr no es thread-safe;
#: el diálogo las lanza en la GUI y `build_conversion_plan` en el QgsTask).
_OSR_LOCK = threading.Lock()


def _host_osr():
    """``(osr, lock)`` del anfitrión (QGIS) si matsimkit recibió ese backend.

    Dentro de QGIS el plugin registra ``OsrCrsBackend`` con
    ``matsimkit.crs.set_backend``: es el PROJ del propio proceso. Usarlo aquí
    evita importar pyproj en el diálogo OSM (dos runtimes PROJ en el mismo
    proceso → ``access violation``). En la CLI el backend es pyproj y este
    helper devuelve ``None``; sin pyproj ni osr, también.

    El import de osgeo es perezoso y tolerante: matsimkit no depende de GDAL
    (igual que ``lxml`` en :mod:`matsimkit.compress`). Solo se usa si está.
    Devuelve además el lock del backend (``OsrCrsBackend.lock``) para
    serializar TODAS las llamadas osr del proceso con un único lock; el
    backend comparte ese objeto con el lock de sus propias transformaciones.
    Sin backend osr, ``(None, None)``.
    """
    try:
        backend = get_backend()
    except Exception:  # noqa: BLE001 - sin backend se sigue con pyproj
        return None, None
    if backend is None or getattr(backend, "name", "") != "osr":
        return None, None
    try:
        from osgeo import osr
    except Exception:  # noqa: BLE001 - import roto no tumba el slot llamador
        return None, None
    return osr, getattr(backend, "lock", None)


def _osr_is_geographic(osr, text: str, lock) -> bool | None:
    """``is_geographic_crs`` con el osr del anfitrión (``None`` si duda)."""
    if lock is None:
        lock = _OSR_LOCK
    try:
        with lock:
            srs = osr.SpatialReference()
            if srs.SetFromUserInput(text) != 0:
                return None
            if srs.IsGeographic():
                return True
            if srs.IsProjected():
                return False
    except Exception:  # noqa: BLE001 - motor del anfitrión o CRS inválido
        return None
    return None


def is_geographic_crs(crs: str) -> bool | None:
    """True/False si se puede determinar; ``None`` si el CRS es desconocido."""
    text = str(crs or "").strip()
    if not text:
        return None
    if text.upper() in ("WGS84", "WGS 84", "EPSG:4326"):
        return True
    epsg = parse_epsg(text)
    if epsg is not None:
        if epsg in _GEOGRAPHIC_EPSG:
            return True
        if epsg in _KNOWN_PROJ4 or 32601 <= epsg <= 32660 \
                or 32701 <= epsg <= 32760 or 25828 <= epsg <= 25838:
            return False
    osr, lock = _host_osr()
    if osr is not None:
        return _osr_is_geographic(osr, text, lock)
    try:  # pyproj es opcional (extra "fast"); backend de la CLI.
        # PROJ no es thread-safe en QGIS: el import y la construcción del CRS
        # corren bajo _PYPROJ_LOCK, igual que PyprojBackend (R2 de 0.11.13).
        with _PYPROJ_LOCK:
            import pyproj

            obj = pyproj.CRS.from_user_input(text)
            geographic = obj.is_geographic
            projected = obj.is_projected
    except Exception:  # noqa: BLE001 - dependencia opcional o CRS inválido
        return None
    if geographic:
        return True
    if projected:
        return False
    return None
