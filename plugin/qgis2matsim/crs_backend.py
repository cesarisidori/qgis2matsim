"""Backend de CRS para el plugin: ``osgeo.osr`` con el PROJ de QGIS.

QGIS ya carga un runtime PROJ (el de GDAL/osgeo) en el proceso. Importar
pyproj dentro de QGIS añade un SEGUNDO PROJ (ruedas que arrastran su propio
``proj_*.dll``/``proj.db``) y el primer uso de CRS desde un hilo termina en
``Windows fatal exception: access violation``. Por eso el plugin NO usa el
backend pyproj de matsimkit: registra este backend con
``matsimkit.crs.set_backend`` y todas las transformaciones pasan por el PROJ
que QGIS ya tiene cargado.

Semántica congelada (idéntica a ``PyprojBackend``, que usa
``always_xy=True``): las coordenadas son SIEMPRE ``(x, y)`` = ``(lon/easting,
lat/northing)``, aunque el CRS declare orden de ejes ``lat, lon`` como
EPSG:4326. Para conseguirlo ambas referencias se configuran con
``OAMS_TRADITIONAL_GIS_ORDER`` antes de construir la transformación.

``osr`` no es thread-safe (comparte el contexto PROJ del proceso): todas las
llamadas van bajo ``_OSR_LOCK``, con el mismo patrón que
``matsimkit.crs._PYPROJ_LOCK``. Los ``CoordinateTransformation`` se cachean
por hilo, porque sus objetos nativos no se comparten entre hilos.
"""

from __future__ import annotations

import threading

#: Serializa osr/GDAL: PROJ no es thread-safe en QGIS (ver docstring del
#: módulo de matsimkit). Es un lock PROPIO, no el de pyproj.
_OSR_LOCK = threading.Lock()

#: Caché de transformaciones por hilo (``threading.local``), clave (src, dst).
_CT_LOCAL = threading.local()

#: ``OGRERR_NONE`` vale 0 y osr no lo expone como constante en el binding.
_OGRERR_NONE = 0


def _thread_transformations() -> dict:
    """Dict del hilo actual: ``(src, dst) -> (ct, srs_src, srs_dst)``."""
    cache = getattr(_CT_LOCAL, "cache", None)
    if cache is None:
        cache = {}
        _CT_LOCAL.cache = cache
    return cache


class OsrCrsBackend:
    """``CrsBackend`` sobre ``osgeo.osr`` (el PROJ de GDAL/QGIS)."""

    name = "osr"

    #: Lock que serializa TODAS las llamadas osr del proceso: el backend
    #: (transform/to_wkt/epsg_of) y las ayudas osr del núcleo
    #: (``matsimkit.crs._host_osr``) comparten ESTE lock — osr no es thread-safe
    #: y las llamadas cruzan hilos (GUI ↔ QgsTask). Es EXACTAMENTE el mismo
    #: objeto que ``_OSR_LOCK`` (no una copia): así las transformaciones del
    #: backend y las consultas osr del núcleo se excluyen mutuamente.
    lock = _OSR_LOCK

    def __init__(self) -> None:
        # Import perezoso: sin osgeo (CLI, tests puros) la clase no debe
        # romper el import del plugin; `register_qgis_crs_backend` captura el
        # ImportError y deja el backend de matsimkit como estaba.
        from osgeo import osr

        self._osr = osr

    def _srs(self, crs: str, gis_order: bool = False):
        """``SpatialReference`` de ``crs``; ``gis_order`` fija x=lon/easting."""
        osr = self._osr
        srs = osr.SpatialReference()
        try:
            # El binding SWIG expone OSRSetFromUserInput como SetFromUserInput
            # (ImportFromUserInput no existe en osgeo.osr). Acepta "EPSG:x",
            # WKT, proj4 y urn.
            code = srs.SetFromUserInput(str(crs))
        except Exception as exc:  # osr con UseExceptions() activo
            raise ValueError(f"CRS no válido: {crs!r}") from exc
        if code != _OGRERR_NONE:
            raise ValueError(f"CRS no válido: {crs!r}")
        if gis_order:
            # x=lon/easting, y=lat/northing: igual que always_xy=True en pyproj.
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        return srs

    def _ct_for(self, src: str, dst: str):
        """``(ct, srs_src, srs_dst)`` del hilo actual (llamar con ``_OSR_LOCK``)."""
        cache = _thread_transformations()
        key = (src, dst)
        entry = cache.get(key)
        if entry is None:
            srs_src = self._srs(src, gis_order=True)
            srs_dst = self._srs(dst, gis_order=True)
            try:
                ct = self._osr.CoordinateTransformation(srs_src, srs_dst)
            except Exception as exc:
                raise ValueError(
                    f"No se pudo transformar de {src!r} a {dst!r}") from exc
            # Se cachean también las referencias: la transformación nativa
            # no las clona y quedarían sin dueño en Python.
            entry = (ct, srs_src, srs_dst)
            cache[key] = entry
        return entry

    def transform(self, x: float, y: float, src: str, dst: str) -> tuple[float, float]:
        with _OSR_LOCK:
            ct = self._ct_for(src, dst)[0]
            try:
                tx, ty = ct.TransformPoint(float(x), float(y))[:2]
            except Exception as exc:
                raise ValueError(
                    f"No se pudo transformar el punto de {src!r} a {dst!r}") from exc
        return float(tx), float(ty)

    def transform_points(self, src: str, dst: str, points
                         ) -> list[tuple[float, float]]:
        """Transforma un LOTE de puntos con ``TransformPoints`` (una llamada
        C++ por lote), con la MISMA semántica gis_order (x=lon/easting,
        y=lat/northing) que `transform`.

        ``points``: secuencia de ``(x, y)``. Devuelve una lista NUEVA de
        ``(x, y)`` en el mismo orden (no muta la entrada). Error de osr/PROJ
        → ``ValueError`` accionable (mismo contrato que `transform`).
        """
        pts = [(float(x), float(y)) for x, y in points]
        if not pts:
            return []
        with _OSR_LOCK:
            ct = self._ct_for(src, dst)[0]
            try:
                transformed = ct.TransformPoints(pts)
            except Exception as exc:
                raise ValueError(
                    f"No se pudo transformar el lote de puntos de {src!r} a "
                    f"{dst!r}") from exc
        if transformed is None:          # binds que mutan ``pts`` in-place
            transformed = pts
        return [(float(point[0]), float(point[1])) for point in transformed]

    def epsg_of(self, crs: str) -> int | None:
        from matsimkit.model import parse_epsg

        direct = parse_epsg(crs)
        if direct is not None:
            return direct
        try:
            with _OSR_LOCK:
                code = self._srs(crs).GetAuthorityCode(None)
            return int(code) if code else None
        except Exception:
            return None

    def to_wkt(self, crs: str) -> str:
        '''WKT1 (el mismo formato que ``pyproj.to_wkt(version="WKT1_GDAL")``).'''
        with _OSR_LOCK:
            try:
                wkt = self._srs(crs).ExportToWkt()
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(f"CRS no válido: {crs!r}") from exc
        if not isinstance(wkt, str) or not wkt:
            raise ValueError(f"CRS no válido: {crs!r}")
        return wkt


def register_qgis_crs_backend() -> str | None:
    """Registra ``osr`` como backend de CRS de matsimkit.

    Returns:
        ``""`` si quedó registrado; un texto de aviso (nunca una excepción) si
        falta osgeo o matsimkit, para que el llamador pueda caer al warm-up de
        pyproj sin romper el arranque del plugin.
    """
    try:
        from matsimkit.crs import set_backend
    except ImportError:
        return ("No se pudo registrar el backend de CRS de QGIS: falta el "
                "núcleo matsimkit.")
    try:
        backend = OsrCrsBackend()
    except ImportError as exc:
        return ("No se pudo registrar el backend de CRS de QGIS: osgeo/osr no "
                f"está disponible ({exc}).")
    except Exception as exc:  # noqa: BLE001 - nunca debe impedir cargar QGIS
        return (f"No se pudo registrar el backend de CRS de QGIS: "
                f"{type(exc).__name__}: {exc}.")
    try:
        set_backend(backend)
    except Exception as exc:  # noqa: BLE001 - nunca debe impedir cargar QGIS
        return (f"No se pudo registrar el backend de CRS de QGIS: "
                f"{type(exc).__name__}: {exc}.")
    return ""
