"""Modo proyecto persistente: ``project.json`` junto al GPKG de sesión.

Un proyecto QGIS2MATSim es una carpeta con un GeoPackage de sesión
(``mk_*`` + journal), los XML fuente del escenario y este ``project.json``
que los referencia con rutas RELATIVAS al propio JSON: mover la carpeta
completa conserva el proyecto sin reimportar.

El flujo es «importar → editar → exportar» sin reimportar:

- Al terminar una importación (``import_logic._do_import``) o al crear un
  proyecto nuevo (``project_setup.create_project``) se escribe el JSON
  automáticamente desde la meta del GPKG (``mk_scenario_meta``).
- «Abrir proyecto…» carga el GPKG como capas de sesión, restaura el CRS y
  deja el journal listo (``Scenario.edit_session`` reaplica las entradas
  de red; el resto queda diferido al export, que recarga el escenario
  completo). El export SIGUE siendo manual con la acción «Exportar»:
  nada se regenera automáticamente al abrir.
- Una carpeta con GPKG pero sin JSON se migra al abrirla (con confirmación
  en la UI): el JSON se reconstruye desde ``mk_scenario_meta``. Si ni la
  meta del GPKG ni el JSON permiten localizar la red, el proyecto abre en
  modo solo-journal (capas y journal legibles; editar/exportar exigen
  reimportar o recolocar los XML).

Formato v1::

    {
      "version": 1,
      "gpkg": "escenario.gpkg",
      "name": "…",
      "crs": "EPSG:2154",
      "crs_confirmed": true,
      "scenario_dir": "escenario",
      "sources": {"network": "escenario/network.xml", "config": "…", …}
    }

Las rutas se guardan relativas al directorio del JSON siempre que sea
posible (salvo en otra unidad de Windows, donde quedan absolutas) y se
devuelven absolutas resueltas. Sin dependencias de QGIS/Qt.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

#: Nombre del archivo de proyecto, junto al GPKG.
PROJECT_FILENAME = "project.json"
#: Versión del formato ``project.json`` que este módulo sabe leer/escribir.
PROJECT_FORMAT_VERSION = 1

#: Tablas espaciales de sesión que el plugin carga al abrir un proyecto.
SPATIAL_TABLES: tuple[str, ...] = (
    "mk_nodes", "mk_links", "mk_facilities", "mk_stops")


class ProjectMetaError(ValueError):
    """El ``project.json`` existe pero no es un proyecto válido."""


@dataclass(frozen=True)
class ProjectMeta:
    """Datos a persistir en un ``project.json`` (rutas sin resolver)."""

    gpkg: str
    crs: str | None = None
    crs_confirmed: bool = False
    name: str | None = None
    scenario_dir: str | None = None
    sources: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectSession:
    """Un ``project.json`` leído, con todas las rutas absolutas resueltas."""

    path: str
    directory: str
    gpkg_path: str
    crs: str | None = None
    crs_confirmed: bool = False
    name: str | None = None
    scenario_dir: str | None = None
    sources: dict[str, str] = field(default_factory=dict)
    version: int = PROJECT_FORMAT_VERSION

    @property
    def journal_only(self) -> bool:
        """True si no se localiza ninguna red: solo se puede inspeccionar."""
        return network_path_for_session(self) is None


@dataclass(frozen=True)
class DiscoveredProject:
    """Resultado de mirar una carpeta/archivo sin abrir nada todavía."""

    directory: str
    json_path: str | None = None
    gpkg_path: str | None = None
    session: ProjectSession | None = None
    #: Todos los ``*.gpkg`` de la carpeta (para avisar si hay varios).
    gpkg_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenedProject:
    """Proyecto abierto: capas a cargar, CRS, journal y avisos."""

    gpkg_path: str
    session: ProjectSession | None
    crs: str | None
    crs_confirmed: bool
    journal_report: dict
    warnings: tuple[str, ...] = ()
    migrated: bool = False
    journal_only: bool = False
    spatial_layers: tuple[str, ...] = ()

    @property
    def json_path(self) -> str | None:
        return self.session.path if self.session is not None else None


# ------------------------------------------------------------------- rutas

def _absolute(base: str, value: str) -> str:
    if os.path.isabs(value):
        return os.path.normpath(value)
    return os.path.normpath(os.path.join(base, value))


def _stored(base: str, value: str) -> str:
    """Ruta de ``value`` para guardar: relativa a ``base`` si se puede.

    La propia carpeta del proyecto se guarda como ``"."`` (relativo): al
    mover la carpeta sigue resolviendo a sí misma. Serializada en POSIX
    (`as_posix`) para que el JSON sea portable entre Windows y Linux.
    """
    absolute = _absolute(base, value)
    try:
        rel = os.path.relpath(absolute, base)
    except ValueError:  # otra unidad en Windows
        return Path(absolute).as_posix()
    return Path(rel).as_posix()


def project_json_path_for_gpkg(gpkg_path: str) -> str:
    """``project.json`` hermano del GeoPackage."""
    return os.path.join(os.path.dirname(os.path.abspath(gpkg_path)),
                        PROJECT_FILENAME)


def sidecar_json_path_for_gpkg(gpkg_path: str) -> str:
    """JSON propio de este GPKG cuando el canónico es de otro proyecto.

    Una carpeta puede contener varios proyectos (varios ``.gpkg``): el
    ``project.json`` canónico pertenece a UN solo GPKG. Importar un
    segundo GeoPackage en la misma carpeta escribe aquí
    (``<nombre>.project.json``) en vez de pisar el JSON ajeno.
    """
    stem = Path(gpkg_path).stem
    return os.path.join(os.path.dirname(os.path.abspath(gpkg_path)),
                        f"{stem}.project.json")


def network_path_for_session(session: ProjectSession) -> str | None:
    """Red localizable desde un proyecto leído, o ``None``."""
    candidate = session.sources.get("network")
    if candidate and os.path.isfile(candidate):
        return candidate
    if session.scenario_dir and os.path.isdir(session.scenario_dir):
        for entry in sorted(os.listdir(session.scenario_dir)):
            full = os.path.join(session.scenario_dir, entry)
            low = entry.lower()
            if low.startswith("network.xml") and os.path.isfile(full) \
                    and low.endswith((".xml", ".xml.gz", ".xml.bz2", ".xml.zst")):
                return full
    return None


def session_for_gpkg(gpkg_path: str) -> ProjectSession | None:
    """Sesión del JSON (canónico o sidecar) que apunta a ESTE GPKG.

    Prueba primero el ``project.json`` canónico y luego
    ``<nombre>.project.json``; un JSON que apunta a otro GPKG se ignora
    (cada carpeta puede tener varios proyectos; ver
    :func:`sidecar_json_path_for_gpkg`). Un JSON roto o ajeno no es un
    error aquí: simplemente no hay sesión emparejada.
    """
    target = os.path.normpath(os.path.abspath(gpkg_path))
    for json_path in (project_json_path_for_gpkg(gpkg_path),
                      sidecar_json_path_for_gpkg(gpkg_path)):
        if not os.path.isfile(json_path):
            continue
        try:
            session = read_project_meta(json_path)
        except (ProjectMetaError, FileNotFoundError, OSError):
            continue
        if os.path.normpath(session.gpkg_path) == target:
            return session
    return None


def network_path_for_gpkg(gpkg_path: str) -> str | None:
    """Red que indica el ``project.json`` hermano del GPKG, si existe.

    Es el respaldo de ``Scenario.edit_session`` tras mover la carpeta del
    proyecto: las rutas absolutas de ``mk_scenario_meta`` quedan viejas,
    pero las relativas del JSON siguen resolviendo.
    """
    session = session_for_gpkg(gpkg_path)
    return network_path_for_session(session) if session else None


# ---------------------------------------------------------------- escritura

def _meta_fields(meta) -> dict:
    if isinstance(meta, ProjectMeta):
        data = {"gpkg": meta.gpkg, "crs": meta.crs,
                "crs_confirmed": meta.crs_confirmed, "name": meta.name,
                "scenario_dir": meta.scenario_dir,
                "sources": dict(meta.sources)}
    elif isinstance(meta, dict):
        data = {"gpkg": meta.get("gpkg"), "crs": meta.get("crs"),
                "crs_confirmed": bool(meta.get("crs_confirmed", False)),
                "name": meta.get("name"),
                "scenario_dir": meta.get("scenario_dir"),
                "sources": dict(meta.get("sources") or {})}
    else:
        raise ProjectMetaError(
            f"metadatos de proyecto no soportados: {type(meta).__name__}; "
            "pasa un ProjectMeta o un dict con 'gpkg' y 'sources'.")
    if not isinstance(data["gpkg"], str) or not data["gpkg"].strip():
        raise ProjectMetaError(
            "al proyecto le falta el campo 'gpkg' (ruta del GeoPackage): "
            "escríbelo con write_project_meta(dir, ProjectMeta(gpkg=…)).")
    if data["crs"] is not None and not isinstance(data["crs"], str):
        raise ProjectMetaError("el campo 'crs' debe ser texto (EPSG:xxxx) o null.")
    for key, value in data["sources"].items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ProjectMetaError(
                "el campo 'sources' debe ser un dict formato→ruta de textos "
                f"(clave {key!r} con valor {type(value).__name__}).")
    return data


def write_project_meta(project_dir: str, meta) -> str:
    """Escribe el ``project.json`` (atómico) y devuelve su ruta.

    ``project_dir`` es la carpeta del proyecto —se escribe
    ``<carpeta>/project.json``— o la ruta explícita de un ``.json``
    (p. ej. el sidecar ``<nombre>.project.json`` de un segundo proyecto
    en la misma carpeta). ``meta`` es un :class:`ProjectMeta` o un dict
    con las mismas claves. Las rutas se guardan relativas a la carpeta
    del JSON cuando es posible, para que la carpeta se pueda mover.
    """
    if not isinstance(project_dir, str) or not project_dir.strip():
        raise ProjectMetaError(
            "write_project_meta necesita la carpeta del proyecto o la "
            "ruta del .json (recibido: vacío); sin ruta no se escribe "
            "nada (nunca en la carpeta de trabajo por accidente).")
    lower = project_dir.lower()
    if lower.endswith(".gpkg"):
        raise ProjectMetaError(
            f"'{project_dir}' es un GeoPackage, no una carpeta ni un "
            ".json: pasa la carpeta del proyecto o usa "
            "write_project_meta_from_gpkg(gpkg).")
    if lower.endswith(".json"):
        target = os.path.abspath(project_dir)
        base = os.path.dirname(target)
    elif os.path.exists(project_dir) and not os.path.isdir(project_dir):
        raise ProjectMetaError(
            f"'{project_dir}' no es una carpeta ni un .json: elige la "
            "carpeta del proyecto donde escribir el project.json.")
    else:
        base = os.path.abspath(project_dir)
        target = os.path.join(base, PROJECT_FILENAME)
    os.makedirs(base, exist_ok=True)
    data = _meta_fields(meta)
    payload: dict = {
        "version": PROJECT_FORMAT_VERSION,
        "gpkg": _stored(base, data["gpkg"]),
    }
    if data["name"]:
        payload["name"] = data["name"]
    if data["crs"] is not None:
        payload["crs"] = data["crs"]
    payload["crs_confirmed"] = bool(data["crs_confirmed"])
    if data["scenario_dir"]:
        payload["scenario_dir"] = _stored(base, data["scenario_dir"])
    payload["sources"] = {
        key: _stored(base, value)
        for key, value in sorted(data["sources"].items())}
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=base, suffix=".tmp",
                prefix=".project-", delete=False) as fh:
            tmp_name = fh.name
            json.dump(payload, fh, ensure_ascii=False, indent=2,
                      sort_keys=False)
            fh.write("\n")
        os.replace(tmp_name, target)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return target


# ------------------------------------------------------------------- lectura

def _json_path(path: str) -> str:
    if os.path.isdir(path):
        return os.path.join(os.path.abspath(path), PROJECT_FILENAME)
    if path.lower().endswith(".gpkg"):
        return project_json_path_for_gpkg(path)
    return os.path.abspath(path)


def read_project_meta(path: str) -> ProjectSession:
    """Lee y valida un proyecto (acepta la carpeta o el ``project.json``).

    Raises:
        FileNotFoundError: no existe el JSON o el GPKG que referencia.
        ProjectMetaError: JSON roto, versión no soportada o campos inválidos.
    """
    json_path = _json_path(path)
    if not os.path.exists(json_path):
        raise FileNotFoundError(
            f"No existe '{PROJECT_FILENAME}' en '{os.path.dirname(json_path)}': "
            "si la carpeta trae un .gpkg de QGIS2MATSim, ábrela con "
            "«Abrir proyecto…» y acepta crear el project.json (migración), "
            "o reimporta el escenario.")
    try:
        with open(json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except ValueError as exc:
        raise ProjectMetaError(
            f"'{json_path}' no es un project.json válido ({exc}): "
            "corrige el JSON o bórralo y deja que «Abrir proyecto…» lo "
            "regenere desde el GeoPackage.") from exc
    if not isinstance(payload, dict):
        raise ProjectMetaError(
            f"'{json_path}' debe contener un objeto JSON con 'version' y "
            f"'gpkg' (contiene {type(payload).__name__}).")
    version = payload.get("version")
    if version != PROJECT_FORMAT_VERSION:
        raise ProjectMetaError(
            f"versión de proyecto no soportada en '{json_path}': "
            f"{version!r} (este plugin lee la versión "
            f"{PROJECT_FORMAT_VERSION}); actualiza el plugin o regenera el "
            "proyecto reimportando el escenario.")
    gpkg_raw = payload.get("gpkg")
    if not isinstance(gpkg_raw, str) or not gpkg_raw.strip():
        raise ProjectMetaError(
            f"a '{json_path}' le falta el campo 'gpkg' (ruta del "
            "GeoPackage de sesión): añádelo o bórralo para regenerarlo "
            "desde el .gpkg con «Abrir proyecto…».")
    crs = payload.get("crs")
    if crs is not None and not isinstance(crs, str):
        raise ProjectMetaError("el campo 'crs' debe ser texto (EPSG:xxxx) o null.")
    confirmed = payload.get("crs_confirmed", False)
    if not isinstance(confirmed, bool):
        raise ProjectMetaError("el campo 'crs_confirmed' debe ser true o false.")
    name = payload.get("name")
    if name is not None and not isinstance(name, str):
        raise ProjectMetaError("el campo 'name' debe ser texto o null.")
    scenario_raw = payload.get("scenario_dir")
    if scenario_raw is not None and not isinstance(scenario_raw, str):
        raise ProjectMetaError("el campo 'scenario_dir' debe ser texto o null.")
    sources_raw = payload.get("sources", {})
    if not isinstance(sources_raw, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in sources_raw.items()):
        raise ProjectMetaError(
            "el campo 'sources' debe ser un objeto formato→ruta con "
            "valores de texto.")
    base = os.path.dirname(json_path)
    gpkg_path = _absolute(base, gpkg_raw)
    if not os.path.isfile(gpkg_path):
        raise FileNotFoundError(
            f"El GeoPackage del proyecto '{gpkg_path}' no existe "
            f"(lo referencia '{json_path}'): ¿se movió la carpeta? "
            "Coloca el .gpkg junto al project.json o corrige el campo "
            "'gpkg'; si de verdad se perdió, reimporta el escenario "
            "(el journal vivía dentro del GeoPackage).")
    sources = {key: _absolute(base, value) for key, value in sources_raw.items()}
    return ProjectSession(
        path=json_path, directory=base, gpkg_path=gpkg_path, crs=crs,
        crs_confirmed=confirmed, name=name,
        scenario_dir=_absolute(base, scenario_raw) if scenario_raw else None,
        sources=sources, version=version)


# --------------------------------------------------------- desde el GeoPackage

def _meta_readonly(gpkg_path: str) -> dict[str, str]:
    uri = Path(os.path.abspath(gpkg_path)).as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT key, value FROM mk_scenario_meta").fetchall()
    except sqlite3.Error as exc:
        raise ValueError(
            f"'{gpkg_path}' no es un GeoPackage de matsimkit (falta "
            f"mk_scenario_meta): {exc}. Ábrelo solo si lo creó una "
            "importación o un proyecto nuevo de QGIS2MATSim.") from exc
    finally:
        conn.close()
    return {str(k): ("" if v is None else str(v)) for k, v in rows}


def project_meta_from_gpkg(gpkg_path: str) -> ProjectMeta:
    """Reconstruye los metadatos del proyecto desde ``mk_scenario_meta``.

    Las fuentes salen de las claves ``file:<nombre>:path/format`` que la
    importación y ``create_project`` ya guardan en el GPKG, así que la
    migración de un proyecto antiguo no necesita los XML presentes: si
    alguna ruta ya no existe, quedará registrada y el proyecto abrirá en
    modo solo-journal con el aviso correspondiente.
    """
    if not os.path.isfile(gpkg_path):
        raise FileNotFoundError(
            f"No existe el GeoPackage '{gpkg_path}': importa el escenario "
            "o elige la carpeta donde está el .gpkg de sesión.")
    meta = _meta_readonly(gpkg_path)
    sources: dict[str, str] = {}
    for key in sorted(meta):
        if not (key.startswith("file:") and key.endswith(":format")):
            continue
        name = key[len("file:"):-len(":format")]
        path = meta.get(f"file:{name}:path", "")
        fmt = meta.get(key, "")
        if path:
            sources.setdefault(fmt if fmt and fmt != "unknown" else name, path)
    scenario_dir = meta.get("scenario:src") or None
    if not scenario_dir and "network" in sources:
        scenario_dir = os.path.dirname(sources["network"])
    return ProjectMeta(
        gpkg=os.path.abspath(gpkg_path),
        crs=meta.get("scenario:crs") or None,
        crs_confirmed=meta.get("scenario:crs_confirmed") == "True",
        name=meta.get("scenario:name") or Path(gpkg_path).stem,
        scenario_dir=scenario_dir, sources=sources)


def write_project_meta_from_gpkg(gpkg_path: str,
                                 overwrite: bool = False) -> ProjectSession:
    """Migración: crea el JSON de este GPKG desde la meta del GPKG.

    El ``project.json`` canónico de la carpeta solo se toca si ya apunta
    a ESTE GPKG (o no existe). Si apunta a OTRO proyecto de la misma
    carpeta, se escribe el sidecar ``<nombre>.project.json`` en su lugar:
    importar un segundo GeoPackage nunca pisa el JSON del primero (esa
    es la opción con menos sorpresa; el canónico sigue siendo el del
    primer proyecto y el sidecar se descubre al abrir este ``.gpkg``
    directamente).
    """
    canonical = project_json_path_for_gpkg(gpkg_path)
    target = canonical
    if os.path.isfile(canonical):
        existing = session_for_gpkg(gpkg_path)
        if existing is None or os.path.normpath(existing.path) != os.path.normpath(canonical):
            # El canónico es de otro proyecto (o no sirve para este
            # GPKG): nunca pisarlo; sidecar propio.
            target = sidecar_json_path_for_gpkg(gpkg_path)
    if os.path.isfile(target) and not overwrite:
        raise FileExistsError(
            f"Ya existe '{target}': no se sobrescribe sin confirmación "
            "(usa overwrite=True para regenerarlo desde el GeoPackage).")
    meta = project_meta_from_gpkg(gpkg_path)
    write_project_meta(target, meta)
    return read_project_meta(target)


# ------------------------------------------------------------ descubrimiento

def _gpkg_candidates(directory: str) -> tuple[str, ...]:
    if not os.path.isdir(directory):
        return ()
    return tuple(sorted(
        os.path.join(directory, entry)
        for entry in os.listdir(directory)
        if entry.lower().endswith(".gpkg")
        and os.path.isfile(os.path.join(directory, entry))))


def discover_project(selection: str) -> DiscoveredProject:
    """Localiza proyecto (JSON y/o GPKG) en una carpeta o archivo elegido.

    Acepta la carpeta del proyecto, el propio ``project.json`` o un
    ``.gpkg`` de sesión. No escribe nada: la migración, si procede, la
    pide la UI y la ejecuta :func:`open_project` con ``migrate=True``.
    """
    selection = (selection or "").strip()
    if not selection or not os.path.exists(selection):
        raise FileNotFoundError(
            f"No existe '{selection}': elige la carpeta del proyecto, su "
            "project.json o el GeoPackage de sesión (.gpkg).")
    absolute = os.path.abspath(selection)
    if os.path.isfile(absolute):
        lower = absolute.lower()
        if lower.endswith(".json"):
            session = read_project_meta(absolute)
            return DiscoveredProject(
                directory=os.path.dirname(absolute), json_path=absolute,
                gpkg_path=session.gpkg_path, session=session,
                gpkg_candidates=_gpkg_candidates(os.path.dirname(absolute)))
        if lower.endswith(".gpkg"):
            candidates = _gpkg_candidates(os.path.dirname(absolute))
            # Selección explícita MANDA: solo se adopta un JSON hermano
            # (canónico o sidecar) si apunta a ESTE .gpkg; uno de otro
            # proyecto de la misma carpeta se ignora.
            session = session_for_gpkg(absolute)
            if session is not None:
                return DiscoveredProject(
                    directory=os.path.dirname(absolute), json_path=session.path,
                    gpkg_path=absolute, session=session,
                    gpkg_candidates=candidates)
            return DiscoveredProject(
                directory=os.path.dirname(absolute), gpkg_path=absolute,
                gpkg_candidates=candidates)
        raise ProjectMetaError(
            f"'{absolute}' no es un proyecto: elige una carpeta, un "
            "project.json o un GeoPackage de sesión (.gpkg).")
    # Carpeta
    json_path = os.path.join(absolute, PROJECT_FILENAME)
    candidates = _gpkg_candidates(absolute)
    if os.path.exists(json_path):
        session = read_project_meta(json_path)
        return DiscoveredProject(
            directory=absolute, json_path=json_path,
            gpkg_path=session.gpkg_path, session=session,
            gpkg_candidates=candidates)
    return DiscoveredProject(
        directory=absolute, gpkg_path=candidates[0] if candidates else None,
        gpkg_candidates=candidates)


# ------------------------------------------------------------------- apertura

def spatial_layers_in_gpkg(gpkg_path: str) -> tuple[str, ...]:
    """Tablas espaciales de sesión presentes en el GPKG, ordenadas."""
    uri = Path(os.path.abspath(gpkg_path)).as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except (sqlite3.Error, OSError) as exc:
        raise ValueError(
            f"no se pudo abrir el GeoPackage '{gpkg_path}': {exc}. "
            "¿Está dañado, bloqueado por otro programa o no es un "
            "GeoPackage de QGIS2MATSim? Cierra lo que lo tenga abierto "
            "o reimporta el escenario.") from exc
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    except sqlite3.Error as exc:
        raise ValueError(
            f"no se pudo leer el GeoPackage '{gpkg_path}': {exc}. "
            "Está dañado o no es un GeoPackage de QGIS2MATSim; "
            "reimporta el escenario.") from exc
    finally:
        conn.close()
    present = {str(row[0]) for row in rows}
    return tuple(name for name in SPATIAL_TABLES if name in present)


def journal_status(gpkg_path: str) -> dict:
    """Estado del journal vía ``Scenario.edit_session`` (sin reimportar).

    Devuelve ``{"applied", "deferred", "ignored"}`` tal como los deja el
    replay de la sesión de edición. Solo el modo sin red localizable
    (solo-journal) cae al recuento a pelo de entradas como diferidas —
    nada se pierde, se reaplicarán al export tras reimportar/recolocar
    los XML. Cualquier OTRO fallo (red corrupta, GPKG ajeno…) NO se
    traga: recuenta a pelo pero añade ``"warning"`` con el motivo para
    que la UI lo enseñe, nunca un éxito silencioso.
    """
    from .session import Scenario

    warning: str | None = None
    try:
        sc = Scenario.edit_session(gpkg_path)
    except FileNotFoundError:
        raise  # el GPKG no existe: error accionable tal cual
    except ValueError as exc:
        if "no registra ningún archivo network" not in str(exc):
            warning = f"no se pudo reaplicar el journal: {exc}"
    except Exception as exc:  # noqa: BLE001 - se reporta como warning
        warning = f"no se pudo reaplicar el journal ({type(exc).__name__}): {exc}"
    else:
        try:
            report = dict(sc.journal_report or {})
        finally:
            sc.close()
        return {"applied": int(report.get("applied", 0)),
                "deferred": int(report.get("deferred", 0)),
                "ignored": list(report.get("ignored", []))}
    try:
        from .storage import journal_read

        uri = Path(os.path.abspath(gpkg_path)).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            entries = journal_read(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - se reporta como warning
        detail = f"ni contar las entradas del journal ({exc})"
        warning = f"{warning}; {detail}" if warning else detail
        entries = []
    result: dict = {"applied": 0, "deferred": len(entries), "ignored": []}
    if warning:
        result["warning"] = warning
    return result


def open_project(selection: str, migrate: bool = False) -> OpenedProject:
    """Abre un proyecto persistente SIN reimportar los XML.

    Con ``migrate=True`` y un GPKG sin ``project.json``, el JSON se genera
    desde ``mk_scenario_meta`` (la UI lo confirma antes con Yes/No). El
    journal se reaplica con ``Scenario.edit_session`` y su estado
    (applied/deferred) viaja en el resultado; el export sigue siendo
    manual (acción «Exportar» del plugin), no se regenera nada aquí.

    Raises:
        FileNotFoundError: no hay proyecto/GPKG localizable.
        ProjectMetaError: el ``project.json`` está roto o es de otra versión.
    """
    found = discover_project(selection)
    warnings: list[str] = []
    session = found.session
    migrated = False
    if session is None:
        if not found.gpkg_path:
            raise FileNotFoundError(
                f"En '{found.directory}' no hay project.json ni ningún "
                ".gpkg de sesión: elige la carpeta del proyecto o importa "
                "el escenario primero («Importar MATSim»).")
        if len(found.gpkg_candidates) > 1:
            warnings.append(
                f"La carpeta contiene {len(found.gpkg_candidates)} "
                f"GeoPackages; se abre '{os.path.basename(found.gpkg_path)}'. "
                "Si no es el tuyo, abre directamente su project.json "
                "o el .gpkg.")
        if migrate:
            session = write_project_meta_from_gpkg(found.gpkg_path)
            migrated = True
    gpkg_path = session.gpkg_path if session else found.gpkg_path
    if gpkg_path is None:
        raise ProjectMetaError(
            "no se localizó ningún GeoPackage para abrir (ni el JSON ni "
            "la carpeta lo referencian): importa el escenario primero.")
    if session is not None:
        crs, confirmed = session.crs, session.crs_confirmed
        journal_only = session.journal_only
    else:
        meta = project_meta_from_gpkg(gpkg_path)
        crs, confirmed = meta.crs, meta.crs_confirmed
        journal_only = not (meta.sources.get("network")
                            and os.path.isfile(meta.sources["network"]))
        warnings.append(
            "El proyecto no tiene project.json (aún): ábrelo otra vez y "
            "acepta crearlo para poder mover la carpeta sin perder las "
            "referencias a los XML.")
    if journal_only:
        network = (session.sources.get("network") if session else None)
        warnings.append(
            "Modo solo-journal: no se localiza el network.xml del "
            "escenario"
            + (f" ('{network}')" if network else "")
            + ". Las capas y el journal del GeoPackage quedan disponibles "
            "para inspeccionar, pero editar/exportar exige recolocar los "
            "XML junto al project.json o reimportar el escenario.")
    report = journal_status(gpkg_path)
    if report.get("warning"):
        warnings.append(f"Journal: {report['warning']}")
    return OpenedProject(
        gpkg_path=gpkg_path, session=session, crs=crs,
        crs_confirmed=confirmed, journal_report=report,
        warnings=tuple(warnings), migrated=migrated,
        journal_only=journal_only,
        spatial_layers=spatial_layers_in_gpkg(gpkg_path))
