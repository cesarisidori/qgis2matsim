"""Lógica de importación de escenarios MATSim, sin dependencias de Qt.

`_do_import` es la única frontera con matsimkit: recibe rutas y devuelve un
resultado plano ``(ok, mensaje, capas)``. Vive fuera de `tasks.py` para poder
probarla con pytest estándar, sin QGIS instalado (la suite F1 no debe depender
de Qt). La tarea de QGIS solo aporta el hilo, el progreso y las señales.
"""

from __future__ import annotations

import os
import sqlite3
import sys

# Intérprete del mensaje de ayuda: en Windows QGIS instala un lanzador propio
# (`python-qgis.bat`); en Linux y macOS el Python de QGIS es uno más del
# sistema, así que se usa `python3`.
_QGIS_PYTHON = "python-qgis.bat" if sys.platform == "win32" else "python3"

# Mensaje de dependencia ausente: accionable, con el intérprete correcto.
MISSING_DEPENDENCY_MSG = (
    "No se pudo importar matsimkit en el Python de QGIS. "
    f"Instálalo con: {_QGIS_PYTHON} -m pip install -e <ruta-del-repo>"
)

#: CRS de la llamada trivial del warm-up (Lambert-93, el de los escenarios FR).
WARMUP_CRS = "EPSG:2154"

_SPATIAL_TABLES = ("mk_facilities", "mk_links", "mk_nodes", "mk_stops")


def warmup_pyproj() -> str | None:
    """Inicializa PROJ/pyproj en el hilo que llama (debe ser el hilo GUI).

    PROJ no es thread-safe en QGIS: el contexto y la carga perezosa de
    ``proj.db`` se inicializan en el primer uso, y si ese primer uso ocurre a
    la vez en el hilo de un ``QgsTask`` y en la GUI se produce un
    ``access violation`` dentro de pyproj. Llamar a esta función desde
    ``initGui()`` deja PROJ inicializado en el hilo principal antes de que
    cualquier task (import/export/validación/ejecución) pueda ejecutar la
    regla CRS-002; el lock ``matsimkit.crs._PYPROJ_LOCK`` serializa después
    las llamadas que llegan desde otros hilos.

    ``epsg_of("EPSG:2154")`` no sirve para el warm-up: resuelve los códigos
    EPSG directos con ``parse_epsg`` y nunca toca pyproj. Por eso se fuerza
    una construcción real de ``CRS`` con ``to_wkt``.

    No se toca ``pyproj.datadir.set_data_dir()``: el PROJ de QGIS ya tiene su
    propio data dir y cambiarlo globalmente puede romper las transformaciones
    del resto de QGIS. Si pyproj no encuentra ``proj.db``, el fallo se
    reporta como aviso y el plugin sigue cargando.

    Returns:
        ``None`` si pyproj está inicializado o no está disponible (el plugin
        funciona sin él); un mensaje de aviso si la inicialización falló.
    """
    try:
        from matsimkit.crs import get_backend
    except ImportError:
        return None  # matsimkit sin pyproj: no hay nada que calentar
    try:
        backend = get_backend()
        if backend is None:
            return None
        backend.to_wkt(WARMUP_CRS)
    except Exception as exc:  # noqa: BLE001 - nunca debe impedir cargar el plugin
        return (f"pyproj no se pudo inicializar en el hilo principal "
                f"({type(exc).__name__}: {exc}); las reglas de CRS pueden fallar.")
    return None


def gpkg_spatial_layers(gpkg_path: str) -> tuple[str, ...]:
    """Tablas espaciales registradas en el GPKG, ordenadas por nombre.

    Solo devuelve capas que matsimkit registró en ``gpkg_contents``; sin CRS
    confirmado no hay capas espaciales y la tupla queda vacía. Nunca lanza:
    un GPKG ausente o ilegible se trata como "sin capas".
    """
    if not os.path.exists(gpkg_path):
        return ()
    conn = None
    try:
        conn = sqlite3.connect(f"file:{gpkg_path}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT table_name FROM gpkg_contents WHERE data_type = 'features'"
            " ORDER BY table_name").fetchall()
    except sqlite3.Error:
        return ()
    finally:
        if conn is not None:
            conn.close()
    return tuple(row[0] for row in rows if row[0] in _SPATIAL_TABLES)


def validate_gpkg_target(gpkg_path, overwrite=False):
    """Valida el GeoPackage de destino sin QGIS ni escribir en disco.

    Compartida por el diálogo (falla antes de lanzar el `QgsTask`) y por
    `_do_import` (defensa en profundidad).

    Returns:
        El mensaje de error para el usuario, o ``None`` si el destino es válido.
    """
    gpkg_path = (gpkg_path or "").strip()
    if not gpkg_path:
        return "Elige el GeoPackage de destino."
    if not gpkg_path.lower().endswith(".gpkg"):
        return "El destino debe ser un archivo con extensión .gpkg."
    if os.path.exists(gpkg_path) and not overwrite:
        return "El GPKG ya existe: marca 'Reemplazar GPKG existente'."
    return None


def _notify(progress, value: int) -> None:
    if progress is not None:
        progress(value)


def _do_import(scenario_dir, crs, gpkg_path, overwrite=False, progress=None):
    """Ejecuta ``Scenario.load`` y resume el resultado.

    Args:
        scenario_dir: directorio con los XML del escenario.
        crs: CRS a confirmar (``"EPSG:2154"``) o ``None``/``""`` para cargar sin
            confirmación (sin capas espaciales y con export bloqueado en F1).
        gpkg_path: ruta del GeoPackage a crear.
        overwrite: recrea el GPKG si ya existe (``--overwrite`` de la CLI).
        progress: callable opcional ``int -> None`` para pasos gruesos.

    Returns:
        ``(ok, mensaje, capas)``: ``ok`` indica éxito completo; ``mensaje`` es
        legible para la barra de mensajes; ``capas`` son las tablas espaciales
        registradas en el GPKG (vacía si falló o si no hay CRS confirmado).
    """
    scenario_dir = (scenario_dir or "").strip()
    gpkg_path = (gpkg_path or "").strip()
    if not scenario_dir:
        return False, "Elige el directorio del escenario MATSim.", ()
    if not os.path.isdir(scenario_dir):
        return False, f"El directorio '{scenario_dir}' no existe.", ()
    error = validate_gpkg_target(gpkg_path, overwrite)
    if error:
        return False, error, ()

    # Import perezoso: el plugin carga aunque matsimkit no esté instalado.
    try:
        from matsimkit import Scenario
        from matsimkit.io.xmlmini import ParseError
        from matsimkit.session import ExportBlocked
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})", ()

    _notify(progress, 10)
    try:
        sc = Scenario.load(scenario_dir, out_gpkg=gpkg_path, crs=crs or None,
                           overwrite=bool(overwrite))
    except FileExistsError as exc:
        return False, (f"El GeoPackage destino ya existe: {exc} "
                       "Marca 'Reemplazar GPKG existente' para recrearlo."), ()
    except ParseError as exc:
        return False, f"Error de parseo XML: {exc}", ()
    except ExportBlocked as exc:
        return False, f"matsimkit bloqueó la operación: {exc}", ()
    except OSError as exc:
        return False, f"Error de E/S: {exc}", ()
    except (ValueError, sqlite3.Error) as exc:
        return False, f"Error al crear el GeoPackage: {exc}", ()
    except Exception as exc:  # noqa: BLE001 - límite con una dependencia externa
        return False, f"Error inesperado de matsimkit: {exc}", ()

    try:
        _notify(progress, 90)
        if sc.parse_errors:
            detalle = "; ".join(f"{name}: {err}" for name, err in sc.parse_errors[:5])
            resto = (len(sc.parse_errors) - 5)
            if resto > 0:
                detalle += f"; y {resto} archivo(s) más"
            return False, (f"El escenario tiene errores de parseo; el GeoPackage "
                           f"'{gpkg_path}' se creó incompleto. Detalle: {detalle}. "
                           "Marca 'Reemplazar GPKG existente' al reintentar."), ()

        layers = gpkg_spatial_layers(gpkg_path)
        mensaje = f"Escenario importado en '{gpkg_path}'."
        if sc.skipped:
            omitidos = ", ".join(name for name, _err in sc.skipped)
            mensaje += f" Archivos no interpretados (passthrough): {omitidos}."
        if not sc.meta.crs_confirmed:
            mensaje += (" CRS no confirmado: no se generaron capas espaciales y el "
                        "export queda bloqueado hasta confirmar el CRS.")
        elif not layers:
            mensaje += (" El GeoPackage no contiene capas espaciales: revisa que el "
                        "escenario tenga network/facilities/paradas.")
        return True, mensaje, layers
    finally:
        sc.close()
