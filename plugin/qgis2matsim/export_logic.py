"""Lógica de exportación de escenarios MATSim, sin dependencias de Qt.

`do_export` replica el flujo de `matsimkit export` de la CLI: lee el escenario
origen registrado en el GPKG de sesión, carga con `journal=gpkg` (reaplica las
ediciones), exporta, y resume el payload devuelto por `Scenario.export` (con
una relectura opcional de `export.json` como verificación). Vive fuera de
`tasks.py` para poder probarlo con pytest estándar, sin QGIS instalado. La
tarea de QGIS solo aporta el hilo, el progreso y las señales.
"""

from __future__ import annotations

import json
import os
import sqlite3

try:  # dentro del paquete del plugin
    from .import_logic import MISSING_DEPENDENCY_MSG, gpkg_ro_uri
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from import_logic import MISSING_DEPENDENCY_MSG, gpkg_ro_uri

# Estados reales de `Scenario.export` (session.py); el diálogo los muestra tal cual.
EXPORT_STATUSES = ("verbatim", "reserialized", "orphan")


class GpkgReadError(Exception):
    """El GPKG existe pero no se puede leer (bloqueado o corrupto)."""


def read_gpkg_source(gpkg_path: str) -> str | None:
    """Escenario origen registrado en el GPKG (`scenario:src`), o ``None``.

    Un GPKG ausente o sin `mk_scenario_meta` ("no such table") se trata como
    "sin escenario registrado"; cualquier otro error de sqlite (archivo
    bloqueado por otro proceso, corrupto) se propaga como `GpkgReadError` para
    no confundirlo con un GPKG sin importar.
    """
    if not gpkg_path or not os.path.isfile(gpkg_path):
        return None
    conn = None
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        row = conn.execute(
            "SELECT value FROM mk_scenario_meta WHERE key = 'scenario:src'").fetchone()
    except sqlite3.Error as exc:
        if "no such table" in str(exc).lower():
            return None
        raise GpkgReadError(str(exc)) from exc
    finally:
        if conn is not None:
            conn.close()
    if not row or not row[0]:
        return None
    return str(row[0])


def read_gpkg_formats(gpkg_path: str) -> tuple[str, ...]:
    """Formatos de escenario registrados en el GPKG, ordenados.

    Se leen de `mk_scenario_meta` (`file:<nombre>:format`), que `Scenario.load`
    escribe por archivo. Los archivos no interpretados (`unknown`) no se
    listan: marcar formatos concretos los deja como `orphan`, y "todos
    marcados" exporta el escenario completo (incluidos ellos).
    """
    if not gpkg_path or not os.path.isfile(gpkg_path):
        return ()
    conn = None
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        rows = conn.execute(
            "SELECT DISTINCT value FROM mk_scenario_meta"
            " WHERE key LIKE 'file:%:format'").fetchall()
    except sqlite3.Error:
        return ()
    finally:
        if conn is not None:
            conn.close()
    return tuple(sorted(value for (value,) in rows if value and value != "unknown"))


def validate_export_paths(gpkg_path, out_dir, overwrite=False):
    """Valida GPKG de sesión y directorio de salida sin escribir en disco.

    Compartida por el diálogo (falla antes de lanzar el `QgsTask`) y por
    `do_export` (defensa en profundidad).

    Returns:
        El mensaje de error para el usuario, o ``None`` si la exportación puede
        intentarse.
    """
    gpkg_path = (gpkg_path or "").strip()
    out_dir = (out_dir or "").strip()
    if not gpkg_path:
        return "Elige el GeoPackage de sesión."
    if not os.path.isfile(gpkg_path):
        return f"El GeoPackage '{gpkg_path}' no existe."
    if not gpkg_path.lower().endswith(".gpkg"):
        return "El GeoPackage de sesión debe tener extensión .gpkg."
    try:
        source = read_gpkg_source(gpkg_path)
    except GpkgReadError as exc:
        return (f"GPKG bloqueado o corrupto: no se pudo leer la tabla de "
                f"metadatos ({exc}). Cierra el programa que lo tenga abierto "
                "o reimporta el escenario.")
    if source is None:
        return ("El GeoPackage no tiene un escenario registrado (mk_scenario_meta): "
                "impórtalo primero con 'Importar MATSim'.")
    if not out_dir:
        return "Elige el directorio de salida."
    if os.path.exists(out_dir):
        if not os.path.isdir(out_dir):
            return f"'{out_dir}' existe y no es un directorio."
        try:
            empty = not os.listdir(out_dir)
        except OSError as exc:
            return (f"No se puede leer el directorio de salida '{out_dir}': {exc}. "
                    "Comprueba permisos y que no esté en uso.")
        if not empty and not overwrite:
            return ("El directorio de salida no está vacío: marca "
                    "'Permitir directorio no vacío (sobrescribe los archivos "
                    "exportados)'.")
    return None


def _notify(progress, value: int) -> None:
    if progress is not None:
        progress(value)


def _blocked_message(exc: Exception) -> str:
    """Traduce `ExportBlocked` a una acción concreta del diálogo."""
    text = str(exc)
    if text.startswith("CRS-001"):
        return (f"Export bloqueado: {text} Vuelve a importar el escenario "
                "confirmando su CRS para desbloquear la exportación.")
    if "no está vacío" in text:
        return (f"Export bloqueado: {text} Marca 'Permitir directorio no vacío "
                "(sobrescribe los archivos exportados)' para continuar.")
    return f"Export bloqueado: {text}"


def _summarize(payload: dict, out_dir: str, json_path: str) -> dict:
    """Dict plano y ordenado para la tabla del diálogo."""
    counts = {status: 0 for status in EXPORT_STATUSES}
    for entry in payload.get("files", []):
        status = entry.get("status", "?")
        counts[status] = counts.get(status, 0) + 1
    journal = payload.get("journal") or {"applied": 0, "ignored": []}
    return {
        "out_dir": out_dir,
        "export_json": json_path,
        "source": payload.get("source"),
        "crs": payload.get("crs"),
        "files": list(payload.get("files", [])),
        "counts": counts,
        "journal": {
            "applied": int(journal.get("applied", 0)),
            "ignored": list(journal.get("ignored") or []),
        },
    }


def do_export(gpkg_path, out_dir, formats=None, overwrite=False, progress=None):
    """Exporta el escenario del GPKG de sesión y resume el resultado.

    Args:
        gpkg_path: GeoPackage creado por la importación (contiene `scenario:src`
            y el journal de ediciones).
        out_dir: directorio de salida (se crea si no existe).
        formats: lista de formatos a exportar (``network``, ``config``...) o
            ``None``/vacío para exportar todos.
        overwrite: permite exportar a un directorio no vacío (``--overwrite``).
        progress: callable opcional ``int -> None`` para pasos gruesos.

    Returns:
        ``(ok, mensaje, resumen)``: ``resumen`` es un dict con ``files``
        (entradas de `export.json`), ``counts`` por estado, ``journal``
        (``applied``/``ignored``) y ``export_json``; ``None`` si falló.
    """
    gpkg_path = (gpkg_path or "").strip()
    out_dir = (out_dir or "").strip()
    error = validate_export_paths(gpkg_path, out_dir, overwrite)
    if error:
        return False, error, None

    # Import perezoso: el plugin carga aunque matsimkit no esté instalado.
    try:
        from matsimkit import Scenario, storage
        from matsimkit.session import ExportBlocked
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})", None

    selected = [str(fmt) for fmt in formats] if formats else None
    _notify(progress, 10)
    sc = None
    project_warning = ""
    try:
        conn = storage.open_gpkg(gpkg_path)
        try:
            src = storage.get_meta(conn, "scenario:src")
            confirmed = storage.get_meta(conn, "scenario:crs_confirmed") == "True"
            crs = storage.get_meta(conn, "scenario:crs") or None
        finally:
            conn.close()
        # Modo proyecto: si junto al GPKG hay un project.json válido, su
        # `scenario_dir` (ruta relativa al JSON) manda sobre el
        # `scenario:src` absoluto del GPKG — así la carpeta del proyecto
        # se puede mover sin reimportar. Caveat: el export carga el
        # escenario desde UNA carpeta (Scenario.load), así que unas
        # fuentes dispersas sin scenario_dir siguen dependiendo del
        # scenario:src del GPKG; un JSON roto se ignora en silencio y
        # manda la meta del GPKG, como hasta ahora.
        try:
            from matsimkit.project_session import session_for_gpkg

            session = session_for_gpkg(gpkg_path)
        except Exception:  # noqa: BLE001 - sin JSON usable: camino clásico
            session = None
        if session is not None and session.scenario_dir \
                and os.path.isdir(session.scenario_dir):
            # JSON obsoleto (apunta a otra carpeta y AMBAS existen): se
            # aplica el override pero se avisa, nunca en silencio. Si el
            # scenario:src del GPKG ya no existe (carpeta movida), el
            # override es el camino esperado, sin aviso.
            if src and os.path.exists(src) \
                    and os.path.normpath(session.scenario_dir) != os.path.normpath(src):
                project_warning = (
                    f"Aviso: project.json apunta al escenario "
                    f"'{session.scenario_dir}', distinto de scenario:src "
                    f"'{src}' del GeoPackage; se exportó desde el "
                    "project.json.")
            src = session.scenario_dir
            # Par CRS+confirmación en bloque: solo se adopta el del JSON
            # si viene confirmado; si el JSON no declara CRS, manda el
            # par (crs, confirmado) del GPKG tal cual, sin mezclar.
            if session.crs and session.crs_confirmed:
                crs = session.crs
                confirmed = True
        if not src:
            return False, "El GPKG no registra el escenario origen (scenario:src).", None
        if not os.path.exists(src):
            return False, (f"El escenario origen '{src}' ya no existe: el GPKG no "
                           "puede exportarse sin sus XML. Reimporta el escenario."), None

        _notify(progress, 30)
        sc = Scenario.load(src, crs=crs if confirmed else None, journal=gpkg_path)
        _notify(progress, 70)

        # Mismo orden que la CLI: primero replay (load) y después `edited` desde
        # la meta del GPKG; export escribe `scenario:last_export` con este conn.
        conn = storage.open_gpkg(gpkg_path)
        try:
            for info in sc.meta.files.values():
                edited = storage.get_meta(conn, f"file:{info.name}:edited") == "1"
                info.edited = info.edited or edited
            payload = sc.export(out_dir, formats=selected,
                                overwrite=bool(overwrite), conn=conn)
        finally:
            conn.close()
        _notify(progress, 90)

        # El export ya terminó y `scenario:last_export` está escrito: el payload
        # devuelto por `sc.export` es la fuente principal y `export.json` solo
        # se relee como verificación. Si la relectura falla, no se invalida el
        # resultado, solo se añade un aviso.
        json_path = os.path.join(out_dir, "export.json")
        warning = ""
        try:
            with open(json_path, encoding="utf-8") as fh:
                json.load(fh)
        except (OSError, ValueError) as exc:
            warning = (f"Aviso: no se pudo releer '{json_path}' ({exc}); "
                       "se muestra el resultado en memoria.")
    except ExportBlocked as exc:
        return False, _blocked_message(exc), None
    except OSError as exc:
        return False, f"Error de E/S: {exc}", None
    except sqlite3.Error as exc:
        return False, f"Error del GeoPackage: {exc}", None
    except Exception as exc:  # noqa: BLE001 - límite con una dependencia externa
        return False, f"Error inesperado de matsimkit: {exc}", None
    finally:
        if sc is not None:
            # El export ya terminó: soltar los árboles de solo lectura evita
            # retener cientos de MB en sesiones largas de QGIS. No reduce el
            # pico del parseo (ya pagado en `load`).
            try:
                sc._release_unneeded_trees()
            finally:
                sc.close()

    summary = _summarize(payload, out_dir, json_path)
    counts = summary["counts"]
    journal = summary["journal"]
    total = len(summary["files"])
    msg = (f"Escenario exportado en '{out_dir}': {total} archivo(s) "
           f"({counts.get('verbatim', 0)} verbatim, "
           f"{counts.get('reserialized', 0)} reserialized, "
           f"{counts.get('orphan', 0)} orphan); "
           f"journal aplicado={journal['applied']}, "
           f"ignorado={len(journal['ignored'])}.")
    if warning:
        msg = f"{msg} {warning}"
    if project_warning:
        summary["warnings"] = [project_warning]
        msg = f"{msg} {project_warning}"
    return True, msg, summary
