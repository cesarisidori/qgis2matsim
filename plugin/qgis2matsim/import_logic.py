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
import traceback
from pathlib import Path

# Intérprete del mensaje de ayuda: en Windows QGIS instala un lanzador propio
# (`python-qgis.bat`); en Linux y macOS el Python de QGIS es uno más del
# sistema, así que se usa `python3`.
_QGIS_PYTHON = "python-qgis.bat" if sys.platform == "win32" else "python3"

# Mensaje de dependencia ausente: accionable, con el intérprete correcto.
MISSING_DEPENDENCY_MSG = (
    "No se pudo importar matsimkit en el Python de QGIS. "
    f"Instálalo con: {_QGIS_PYTHON} -m pip install matsimkit lxml zstandard "
    "(sin pyproj: QGIS ya trae PROJ y un segundo PROJ provoca access "
    "violation); o, si el plugin cargó en modo reducido, con el botón "
    "«Instalar matsimkit…». Después reinicia QGIS."
)

#: CRS de la llamada trivial del warm-up (Lambert-93, el de los escenarios FR).
WARMUP_CRS = "EPSG:2154"

_SPATIAL_TABLES = ("mk_facilities", "mk_links", "mk_nodes", "mk_stops")

#: Umbral de confirmación: a partir de aquí el XML (ya descomprimido/estimado)
#: puede agotar la RAM de QGIS. Es el MISMO umbral con el que
#: `matsimkit.session.STREAM_POPULATION_MB` activa el streaming de población,
#: así que lo que este aviso anticipa es lo que la importación hará.
LARGE_IMPORT_MB = 50.0

#: Relación medida pico-asignaciones-Python / tamaño-XML con tracemalloc (×9-13
#: según el tamaño; el repro de 39.5 MB daba ≈527 MB, ×13). El pico real de una
#: importación lo domina `parse_file`; esto solo estima el aviso, no promete
#: nada. No se usa `ru_maxrss`: incluye el baseline del proceso y no es fiable.
MEMORY_FACTOR = 13.0

#: Factor para estimar el tamaño DESCOMPRIMIDO de un XML solo a partir del
#: tamaño comprimido (`st_size`). Descomprimir de verdad para saberlo es justo
#: lo que el aviso intenta evitar. El population XML de MATSim comprime ~8×
#: (medido), así que ×3 SUBESTIMABA el descomprimido y colaba escenarios
#: grandes por debajo del umbral. ×10 sobreestima ligeramente (~25%): es el
#: lado conservador, igual que `session.XML_EXPANSION_FACTOR`.
COMPRESSED_EXPANSION_FACTOR = 10.0

#: Tablas cuyo recuento se registra al terminar la importación.
_COUNTED_TABLES = ("mk_persons", "mk_plans", "mk_activities", "mk_legs",
                   "mk_nodes", "mk_links", "mk_facilities", "mk_stops")


def gpkg_ro_uri(gpkg_path) -> str:
    """URI sqlite de solo lectura con la ruta escapada (`?`/`#` incluidos).

    `file:{ruta}?mode=ro` se rompe con `?` o `#` en el nombre: sqlite corta la
    ruta y acaba abriendo otra base (o ninguna) devolviendo vacío en silencio.
    """
    return Path(os.path.abspath(gpkg_path)).as_uri() + "?mode=ro"


def _scenario_xml_suffixes() -> tuple[str, ...]:
    """Sufijos canónicos de `matsimkit.io` (única fuente), sin duplicarlos.

    Import perezoso: el plugin debe cargar aunque matsimkit no esté instalado.
    Sin matsimkit no hay escenario que medir (la importación fallará con el
    mensaje de dependencia), así que la tupla vacía es correcta.
    """
    try:
        from matsimkit.io import XML_SUFFIXES
    except ImportError:
        return ()
    return XML_SUFFIXES


def compression_kind(name) -> str | None:
    """'gz' | 'bz2' | 'zst' según el sufijo del archivo, o ``None``."""
    low = (name or "").lower()
    if low.endswith(".gz"):
        return "gz"
    if low.endswith(".bz2"):
        return "bz2"
    if low.endswith(".zst") or low.endswith(".zstd"):
        return "zst"
    return None


def estimated_xml_bytes(name, size) -> int:
    """Tamaño DESCOMPRIMIDO estimado de un XML de escenario.

    Para `.xml` devuelve `size` exacto. Para `.gz/.bz2/.zst` solo se conoce el
    tamaño comprimido y se aplica ``COMPRESSED_EXPANSION_FACTOR`` (×10: el XML
    de MATSim comprime ~8×, así que sobreestima ligeramente en vez de
    subestimar). No abre el archivo.
    """
    size = max(0, int(size))
    if compression_kind(name) is None:
        return size
    return int(size * COMPRESSED_EXPANSION_FACTOR)


def scenario_xml_files(scenario_dir) -> list[tuple[str, int]]:
    """``(nombre, bytes)`` de los XML de primer nivel del escenario.

    ``bytes`` es el tamaño en disco (comprimido si lo está); el aviso de RAM
    usa `estimated_xml_bytes`. Pura (sin Qt ni matsimkit a nivel de módulo): la
    usan el aviso de tamaño y el log de la importación. Una ruta ausente o
    ilegible devuelve ``[]``; un `stat()` fallido (symlink roto, permisos) se
    ignora solo para esa entrada. Nunca lanza.
    """
    suffixes = _scenario_xml_suffixes()
    if not suffixes:
        return []
    try:
        with os.scandir(scenario_dir) as entries:
            candidates = [entry for entry in entries
                          if entry.name.lower().endswith(suffixes)]
    except (OSError, TypeError):
        return []
    files = []
    for entry in candidates:
        try:
            if not entry.is_file():
                continue
            files.append((entry.name, entry.stat().st_size))
        except OSError:
            continue  # esa entrada no es medible; las demás sí
    return sorted(files)


def scenario_xml_bytes(scenario_dir) -> int:
    """Tamaño DESCOMPRIMIDO estimado de los XML (0 si no se puede leer)."""
    return sum(estimated_xml_bytes(name, size)
               for name, size in scenario_xml_files(scenario_dir))


def parse_pop_limit(text) -> int | None:
    """Texto del diálogo → ``pop_limit`` de matsimkit.

    Vacío/``None`` ⇒ ``None`` (sin límite); entero ≥ 1 ⇒ ese entero. Cualquier
    otra cosa lanza `ValueError` con un mensaje para el usuario.
    """
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        raise ValueError(
            "El límite de personas debe ser un número entero ≥ 1 "
            "(vacío = sin límite).") from None
    if value < 1:
        raise ValueError("El límite de personas debe ser ≥ 1 (vacío = sin límite).")
    return value


def suggested_import_gpkg(scenario_dir) -> str:
    """GPKG sugerido junto al escenario convertido (``""`` si ya existe).

    El usuario decide en el ``ImportDialog`` si reemplaza un GPKG existente;
    por eso, si el destino ya está ocupado, no se propone nada y el campo
    queda vacío. Fuente única para el precargado del diálogo y la
    auto-importación.
    """
    scenario = os.path.normpath(os.path.abspath(str(scenario_dir)))
    suggestion = scenario_gpkg_path(scenario)
    return "" if os.path.exists(suggestion) else suggestion


def scenario_gpkg_path(scenario_dir) -> str:
    """GeoPackage por defecto JUNTO al escenario: ``<carpeta>.gpkg``.

    Con `rstrip` se evita el doble separador de ``<carpeta>/.gpkg``; para una
    raíz de unidad (``C:\\``), donde `rstrip` produciría la ruta relativa
    ``C:.gpkg``, se usa la raíz tal cual (``C:\\.gpkg``).
    """
    scenario = os.path.normpath(os.path.abspath(str(scenario_dir)))
    base = scenario.rstrip("\\/")
    if not base or base.endswith(":"):
        base = scenario
    return base + ".gpkg"


def auto_import_fallback_reason(scenario_dir, gpkg_path) -> str:
    """Razón para NO auto-importar, o ``""`` si se puede importar directo.

    La auto-importación no puede decidir por el usuario en dos casos que el
    ``ImportDialog`` sí resuelve: reemplazar un GPKG existente (borra capas y
    pide confirmación) y un escenario grande (pregunta de RAM). En ambos se
    devuelve un texto accionable y el llamador abre el diálogo precargado.
    """
    target = str(gpkg_path or "").strip()
    if not target:
        target = scenario_gpkg_path(scenario_dir)
    if os.path.exists(target):
        return (f"El GeoPackage '{target}' ya existe: reemplazarlo requiere "
                "confirmación. Se abre la importación para que decidas "
                "(«Reemplazar GPKG existente»).")
    warning = large_import_warning(scenario_dir)
    if warning:
        return ("La importación necesita tu confirmación antes de empezar "
                "(escenario grande). Se abre el diálogo de importación para "
                "que decidas cómo continuar.")
    return ""


def large_import_warning(scenario_dir, limit_mb: float = LARGE_IMPORT_MB) -> str | None:
    """Aviso de RAM para escenarios grandes, o ``None`` si no supera el umbral.

    El tamaño se decide sobre una estimación del DESCOMPRIMIDO (ver
    `estimated_xml_bytes`): un `.xml.gz` de 10 MB puede ser un XML de ~80 MB y
    no puede colarse por debajo del umbral. La decisión vive aquí (pura,
    testeable); la capa Qt solo pinta el ``QMessageBox`` y, si el usuario
    acepta, lanza la tarea.

    A partir del mismo umbral, `Scenario.load` materializa la población en
    streaming (persona a persona, sin construir su árbol): el aviso lo anticipa
    para que el usuario sepa que la importación será más lenta y con menos RAM,
    y que la validación de población se evalúa al vuelo sobre el stream.
    """
    total = scenario_xml_bytes(scenario_dir)
    if total <= limit_mb * 1024 * 1024:
        return None
    megabytes = total / (1024 * 1024)
    gigas = total * MEMORY_FACTOR / (1024 ** 3)
    return (f"El XML es grande (~{megabytes:.0f} MB descomprimidos); la "
            f"importación puede consumir ~{gigas:.1f} GB de RAM. ¿Continuar?\n\n"
            f"Si el population supera ~{limit_mb:.0f} MB descomprimidos se usará "
            "streaming persona a persona (menos RAM: el árbol completo no se "
            "construye); la validación de población se evalúa al vuelo sobre el "
            "stream.\n\n"
            "Alternativa: limita las personas con «Límite de personas» del "
            "diálogo (o `pop_limit` en la API) antes de materializar el "
            "GeoPackage.")


def gpkg_row_counts(gpkg_path) -> dict[str, int]:
    """Filas de las tablas C3 presentes en el GPKG (vacío si no se puede leer)."""
    counts: dict[str, int] = {}
    if not gpkg_path or not os.path.exists(gpkg_path):
        return counts
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
    except sqlite3.Error:
        return counts
    try:
        for table in _COUNTED_TABLES:
            try:
                counts[table] = int(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return counts


def warmup_pyproj() -> str | None:
    """Inicializa el backend de CRS en el hilo que llama (debe ser el GUI).

    Primero registra el backend ``osr`` del PROJ que QGIS YA tiene cargado
    (``register_qgis_crs_backend``): así el warm-up no importa pyproj —dos
    runtimes PROJ en el mismo proceso terminan en ``access violation``— y la
    llamada de calentamiento construye un CRS real con el PROJ de QGIS.
    Solo si el registro falla (osgeo ausente, p. ej. fuera de QGIS) se hace
    el warm-up de pyproj de siempre.

    El warm-up mantiene el motivo original: PROJ no es thread-safe en QGIS y
    el primer uso (contexto PROJ, carga perezosa de ``proj.db``) debe ocurrir
    en el hilo principal antes de que cualquier task (import/export/
    validación/ejecución) ejecute la regla CRS-002. Después, el lock del
    backend serializa las llamadas de otros hilos.

    ``epsg_of("EPSG:2154")`` no sirve para el warm-up: resuelve los códigos
    EPSG directos con ``parse_epsg`` y no toca el motor de CRS. Por eso se
    fuerza una construcción real con ``to_wkt``.

    Returns:
        ``None`` si el backend quedó inicializado sin conflicto, o no hay
        backend disponible (el plugin funciona sin CRS); un mensaje de aviso
        si la inicialización falló. En la caída a pyproj, también avisa si
        pyproj mezcla versiones de PROJ (la causa típica del
        ``access violation``: pip reemplazó el PROJ contra el que pyproj fue
        compilado).
    """
    try:
        from .crs_backend import register_qgis_crs_backend
    except ImportError:
        # Módulo cargado fuera del paquete (p. ej. tests que lo importan por
        # ruta): sin backend osr registrable, se usa el warm-up de pyproj.
        return _warmup_pyproj_fallback()

    notice = register_qgis_crs_backend()
    if notice == "":
        try:
            from matsimkit.crs import require_backend

            require_backend().to_wkt(WARMUP_CRS)
        except Exception as exc:  # noqa: BLE001 - nunca impide cargar el plugin
            return (f"El backend de CRS de QGIS no se pudo inicializar en el "
                    f"hilo principal ({type(exc).__name__}: {exc}); las reglas "
                    "de CRS pueden fallar.")
        return None
    # El registro falló: caer a pyproj PERO sin perder el aviso de por qué
    # (se registra en el log; devolverlo rompería el contrato del warm-up
    # fuera de QGIS, donde no hay osgeo y el fallback pyproj es normal).
    fallback = _warmup_pyproj_fallback()
    if fallback is not None:
        return fallback
    if notice:
        try:
            from qgis.core import Qgis, QgsMessageLog

            QgsMessageLog.logMessage(notice, "QGIS2MATSim", Qgis.Warning)
        except Exception:  # noqa: BLE001 - el aviso nunca rompe el arranque
            pass
    return None


def _warmup_pyproj_fallback() -> str | None:
    """Warm-up de pyproj para cuando osgeo/osr no está disponible."""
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
    # El aviso de mezcla de PROJ solo aplica al backend pyproj: otro backend
    # inyectado (osr) no compara versiones de pip contra GDAL.
    name = getattr(backend, "name", "")
    if name != "pyproj":
        return None
    try:
        return _proj_version_warning()
    except Exception:  # noqa: BLE001 - el aviso no puede tumbar initGui
        return None


def _proj_version_warning() -> str | None:
    """Aviso si pyproj usa un PROJ distinto del que fue compilado.

    ``__proj_version__`` es la versión de PROJ **instalada** (la que el pip
    wheel trae o la que arrastró otra dependencia) y
    ``__proj_compiled_version__`` la contra la que pyproj se compiló. Si
    difieren, pyproj carga ``proj.db``/símbolos de una versión y los usa
    contra otra: en QGIS eso se manifiesta como ``access violation`` en el
    primer uso desde un hilo. El remedio documentado de pyproj es reinstalar
    con ``--only-binary=:all:`` para no degradar su PROJ binario.
    """
    import pyproj

    version = str(getattr(pyproj, "__proj_version__", "") or "")
    compiled = str(getattr(pyproj, "__proj_compiled_version__", "") or "")
    if not version or not compiled or version == compiled:
        return None
    return (
        "pyproj mezcla versiones de PROJ: instalada "
        f"{version} contra compilada {compiled}. Puede provocar access "
        "violation en QGIS: reinstalá pyproj sin arrastrar su PROJ "
        "(pip install --only-binary=:all: pyproj)."
    )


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
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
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


def _ensure_crs_backend() -> None:
    """Registra el backend osr si aún no está (idempotente y barato).

    No se decide consultando ``get_backend()``: sin override esa llamada
    construiría ``PyprojBackend`` e importaría pyproj —justo el doble PROJ que
    este registro evita—. Volver a registrar solo reemplaza el backend por uno
    nuevo; no crea ``SpatialReference`` hasta la primera transformación.
    """
    try:
        from .crs_backend import register_qgis_crs_backend

        notice = register_qgis_crs_backend()
    except Exception as exc:  # noqa: BLE001 - el import sigue funcionando sin CRS
        notice = f"Error al registrar el backend de CRS de QGIS: {exc}"
    if notice:
        try:
            from qgis.core import Qgis, QgsMessageLog

            QgsMessageLog.logMessage(notice, "QGIS2MATSim", Qgis.Warning)
        except Exception:  # noqa: BLE001 - el aviso nunca rompe la importación
            pass


def _notify(progress, value: int) -> None:
    if progress is not None:
        progress(value)


def _do_import(scenario_dir, crs, gpkg_path, overwrite=False, progress=None,
               on_error=None, pop_limit=None):
    """Ejecuta ``Scenario.load`` y resume el resultado.

    Args:
        scenario_dir: directorio con los XML del escenario.
        crs: CRS a confirmar (``"EPSG:2154"``) o ``None``/``""`` para cargar sin
            confirmación (sin capas espaciales y con export bloqueado en F1).
        gpkg_path: ruta del GeoPackage a crear.
        overwrite: recrea el GPKG si ya existe (``--overwrite`` de la CLI).
        progress: callable opcional ``int -> None`` para pasos gruesos.
        on_error: callable opcional ``str -> None`` que recibe el traceback
            completo (``traceback.format_exc()``) de cualquier excepción
            catalogada o no (la tarea lo escribe en su log; la UI solo ve el
            mensaje corto).
        pop_limit: máximo de personas a materializar (``None`` = todas). Es la
            mitigación real del pico de RAM del parseo: se corta ANTES de
            construir las filas del GPKG.

    La población se materializa en streaming (sin árbol completo) de forma
    automática cuando su XML descomprimido estimado supera
    ``matsimkit.session.STREAM_POPULATION_MB`` (50 MB, ×10 en comprimidos): no
    hay UI nueva para eso y `large_import_warning` ya lo anticipa con el mismo
    umbral. `sc.streamed_population` indica si se usó; el mensaje de éxito lo
    refleja.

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

    # Antes de que Scenario.load toque un CRS: el PROJ de QGIS (osr), nunca
    # un pyproj pip instalado (dos PROJ en el proceso → access violation).
    _ensure_crs_backend()

    def _report_error() -> None:
        """Entrega el traceback completo del `except` en curso al log."""
        if on_error is not None:
            on_error(traceback.format_exc())

    _notify(progress, 10)
    try:
        sc = Scenario.load(scenario_dir, out_gpkg=gpkg_path, crs=crs or None,
                           pop_limit=pop_limit, overwrite=bool(overwrite))
    except FileExistsError as exc:
        _report_error()
        return False, (f"El GeoPackage destino ya existe: {exc} "
                       "Marca 'Reemplazar GPKG existente' para recrearlo."), ()
    except ParseError as exc:
        _report_error()
        return False, f"Error de parseo XML: {exc}", ()
    except ExportBlocked as exc:
        _report_error()
        return False, f"matsimkit bloqueó la operación: {exc}", ()
    except OSError as exc:
        _report_error()
        return False, f"Error de E/S: {exc}", ()
    except (ValueError, sqlite3.Error) as exc:
        _report_error()
        return False, f"Error al crear el GeoPackage: {exc}", ()
    except Exception as exc:  # noqa: BLE001 - límite con una dependencia externa
        _report_error()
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
        if sc.streamed_population:
            mensaje += (" Población importada en streaming (sin árbol en memoria; "
                        "menos RAM en poblaciones grandes).")
        if sc.skipped:
            omitidos = ", ".join(name for name, _err in sc.skipped)
            mensaje += f" Archivos no interpretados (passthrough): {omitidos}."
        if not sc.meta.crs_confirmed:
            mensaje += (" CRS no confirmado: no se generaron capas espaciales y el "
                        "export queda bloqueado hasta confirmar el CRS.")
        elif not layers:
            mensaje += (" El GeoPackage no contiene capas espaciales: revisa que el "
                        "escenario tenga network/facilities/paradas.")
        # Modo proyecto persistente: project.json junto al GPKG (rutas
        # relativas) para reabrir sin reimportar; si la carpeta ya tiene
        # el project.json de OTRO proyecto, se escribe el sidecar
        # `<nombre>.project.json` en vez de pisarlo (ver
        # project_session.write_project_meta_from_gpkg). Es un extra del
        # éxito: si no se puede escribir, la importación sigue siendo
        # válida y «Abrir proyecto…» lo regenerará desde la meta.
        try:
            from matsimkit.project_session import (
                write_project_meta_from_gpkg)

            write_project_meta_from_gpkg(gpkg_path, overwrite=True)
        except Exception as exc:  # noqa: BLE001 - aviso, no fracasa el import
            mensaje += (f" Aviso: no se pudo escribir project.json junto "
                        f"al GeoPackage ({exc}); podrás crearlo al abrir "
                        "el proyecto.")
        return True, mensaje, layers
    finally:
        sc.close()
