"""Creación de un proyecto QGIS2MATSim nuevo (Hito 6.1).

Un proyecto nuevo es una carpeta autocontenida con cuatro archivos:

    <destino>/<nombre>/
        <nombre>.gpkg   GeoPackage matsimkit vacío (mk_nodes/mk_links y el
                        esquema completo que produce `storage.init_gpkg`)
        config.xml      config MATSim base, con el módulo moderno `controller`
                        (nunca el alias deprecado `controler`)
        network.xml     red vacía pero válida (`<nodes/>` + `<links
                        capperiod="01:00:00"/>`) registrada en el GPKG como
                        fuente de edición: es lo que `Scenario.edit_session`
                        exige para journalizar altas y lo que el export
                        re-serializa con los nodos/links dibujados
        plans.xml       población vacía; el config la declara
                        (`plans.inputPlansFile`) y el export la copia verbatim

El GeoPackage se construye reutilizando `storage.init_gpkg`: no hay una copia
del esquema en este módulo. El CRS confirmado se registra en el GPKG (capas
espaciales activas) y en `config:global.coordinateSystem`.

CRS geográfico
--------------
`create_project` NO bloquea un CRS geográfico (p. ej. EPSG:4326): es una
decisión de diseño, el proyecto se crea y se marca `scenario:crs_confirmed`
aunque las coordenadas estén en grados (las longitudes/áreas se calcularán en
grados). El aviso es responsabilidad de la UI: el diálogo del plugin pide
confirmación explícita (y lo registra en el log/messageBar). `matsimkit.
osm_import._validate_projected` sí RECHAZA un CRS geográfico porque netconvert
necesita una proyección en metros; por eso se recomienda un CRS proyectado.

Reglas de la capa pura
----------------------
- Sin `qgis` ni PyQt: el plugin QGIS llama a esta API desde
  `qgis2matsim.project_actions`.
- `create_project` es la única función que escribe en disco; la validación
  (`validate_project_request`) se puede usar desde la UI antes de crear.
- La escritura es atómica por archivo (temporales + `os.replace`): un fallo
  durante la generación no deja un GeoPackage o un config a medias.
- La creación es I/O local pequeña (esquema SQLite + un XML de pocos cientos
  de bytes), así que el plugin la ejecuta en el hilo GUI; no se usa `QgsTask`.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from xml.sax.saxutils import escape

from . import storage
from .model import DOCTYPE_BASE, LAST_VERSIONS, parse_epsg
from .project_session import ProjectMeta, write_project_meta

#: Tablas espaciales que el proyecto carga al terminar de crearse.
PROJECT_LAYER_TABLES: tuple[str, ...] = ("mk_nodes", "mk_links")

GPKG_SUFFIX = ".gpkg"
CONFIG_FILENAME = "config.xml"
NETWORK_FILENAME = "network.xml"
PLANS_FILENAME = "plans.xml"
CONFIG_DOCTYPE = f"{DOCTYPE_BASE}config_v2.dtd"
NETWORK_DOCTYPE = f"{DOCTYPE_BASE}network_v2.dtd"
PLANS_DOCTYPE = f"{DOCTYPE_BASE}population_v6.dtd"

#: `capperiod` de la red vacía (1 h, el default de MATSim/`vc_logic`).
NETWORK_CAPPERIOD = "01:00:00"

#: Módulos que todo config de proyecto nuevo debe declarar.
CONFIG_MODULES: tuple[str, ...] = (
    "global", "network", "plans", "qsim", "scoring", "controller",
)

#: Nombres reservados por Windows (comparados sin extensión).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
#: Caracteres que no pueden formar parte de un nombre de archivo portable.
_INVALID_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_MAX_NAME_LENGTH = 120

_WKT_ROOTS = (
    "GEOGCS", "PROJCS", "GEOCCS", "COMPD_CS", "VERT_CS", "LOCAL_CS",
    "GEOGCRS", "PROJCRS", "GEODCRS", "COMPOUNDCRS", "BOUNDCRS",
)
_WKT_EPSG_PATTERNS = (
    re.compile(r'AUTHORITY\s*\[\s*"EPSG"\s*,\s*"?(\d+)"?\s*\]'),
    re.compile(r'ID\s*\[\s*"EPSG"\s*,\s*(\d+)\s*\]'),
)


@dataclass(frozen=True)
class ProjectPaths:
    """Rutas y datos de un proyecto QGIS2MATSim recién planificado/creado.

    `project_dir` es absoluta y contiene `gpkg_path`, `config_path` y los XML
    del andamiaje (`network_path`, `plans_path`, propiedades). `crs` está
    normalizado a ``EPSG:<código>``; `crs_wkt` es el WKT guardado en el
    GeoPackage (puede ser ``None`` si no se pudo obtener).
    """

    project_dir: str
    gpkg_path: str
    config_path: str
    name: str
    crs: str
    epsg: int
    crs_wkt: str | None = None
    layers: tuple[str, ...] = PROJECT_LAYER_TABLES

    @property
    def network_path(self) -> str:
        """Red vacía registrada en el GPKG como fuente de edición."""
        return os.path.join(self.project_dir, NETWORK_FILENAME)

    @property
    def plans_path(self) -> str:
        """Población vacía que declara `plans.inputPlansFile`."""
        return os.path.join(self.project_dir, PLANS_FILENAME)


# ----------------------------------------------------------------- validación

def validate_project_name(name: str) -> str:
    """Normaliza y valida el nombre del proyecto como nombre de carpeta.

    Se aceptan letras (incluidas acentuadas), dígitos, espacios, guiones y
    puntos; se rechazan separadores de ruta, caracteres inválidos en Windows,
    nombres reservados y nombres que terminarían en punto.

    Returns:
        El nombre sin espacios exteriores.

    Raises:
        ValueError: si el nombre no es seguro para crear una carpeta.
    """
    if not isinstance(name, str):
        raise ValueError("El nombre del proyecto debe ser texto.")
    clean = name.strip()
    if not clean:
        raise ValueError("El nombre del proyecto no puede estar vacío.")
    if len(clean) > _MAX_NAME_LENGTH:
        raise ValueError(
            f"El nombre del proyecto no puede superar {_MAX_NAME_LENGTH} "
            f"caracteres (tiene {len(clean)}).")
    if clean in {".", ".."} or clean.startswith("."):
        raise ValueError(
            "El nombre del proyecto no puede empezar por punto ni ser '.' o '..'.")
    if _INVALID_NAME_CHARS.search(clean):
        raise ValueError(
            "El nombre del proyecto no puede contener < > : \" / \\ | ? * "
            "ni caracteres de control.")
    if clean.endswith("."):
        raise ValueError("El nombre del proyecto no puede terminar en punto.")
    if clean.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        raise ValueError(
            f"'{clean}' es un nombre reservado del sistema; elige otro.")
    return clean


def _looks_like_wkt(value: str) -> bool:
    text = value.lstrip()
    return text.upper().startswith(_WKT_ROOTS)


def _epsg_from_wkt(value: str) -> int | None:
    """Código EPSG declarado por un WKT1 (`AUTHORITY`) o WKT2 (`ID`)."""
    for pattern in _WKT_EPSG_PATTERNS:
        matches = pattern.findall(value)
        if matches:
            # El último AUTHORITY/ID suele ser el del CRS raíz (los hijos ya
            # declararon datum/unidad); los WKT reales cumplen ese orden.
            try:
                return int(matches[-1])
            except ValueError:
                return None
    return None


def _wkt_from_backend(authid: str) -> str | None:
    """WKT1 del CRS vía el backend configurado (osr en QGIS, pyproj en CLI)."""
    try:
        from .crs import get_backend

        backend = get_backend()
        if backend is None:
            return None
        return backend.to_wkt(authid)
    except Exception:  # noqa: BLE001 - el WKT es opcional, no bloquea crear
        return None


def _resolve_crs(crs: str, crs_wkt: str | None) -> tuple[str, int, str | None]:
    """Normaliza `crs` a ``EPSG:<código>`` y resuelve su WKT.

    Acepta ``EPSG:25832``, ``25832``, URN de EPSG o un WKT con
    ``AUTHORITY["EPSG",...]``/``ID["EPSG",...]``. Un WKT sin código EPSG no se
    puede registrar como capa espacial del GeoPackage y se rechaza con un
    mensaje accionable.
    """
    if not isinstance(crs, str) or not crs.strip():
        raise ValueError(
            "El CRS es obligatorio: indica 'EPSG:<código>' o un WKT con "
            "AUTHORITY EPSG.")
    raw = crs.strip()
    wkt = (crs_wkt.strip() if isinstance(crs_wkt, str) else None) or None

    epsg = parse_epsg(raw)
    if epsg is None and _looks_like_wkt(raw):
        epsg = _epsg_from_wkt(raw)
        if epsg is None:
            raise ValueError(
                "El WKT del CRS no declara un código EPSG (AUTHORITY/ID); "
                "indica 'EPSG:<código>' para registrar la capa espacial.")
        wkt = wkt or raw
    if epsg is None:
        raise ValueError(
            f"CRS no válido: '{crs}'. Usa 'EPSG:<código>' o un WKT con "
            "AUTHORITY EPSG.")
    if not 1 <= epsg <= 999999:
        raise ValueError(f"Código EPSG fuera de rango: {epsg}.")

    authid = f"EPSG:{epsg}"
    if wkt is None:
        wkt = _wkt_from_backend(authid)
    return authid, epsg, wkt


def _validate_dest_dir(dest_dir: str) -> str:
    """Valida la carpeta destino y la devuelve absoluta (puede no existir)."""
    try:
        raw = os.fspath(dest_dir)
    except TypeError:
        raw = ""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Elige la carpeta destino del proyecto.")
    dest = os.path.abspath(os.path.expanduser(raw.strip()))
    if os.path.exists(dest):
        if not os.path.isdir(dest):
            raise ValueError(f"La carpeta destino '{dest}' es un archivo.")
        return dest
    # La carpeta puede crearse, pero su ancestro existente más cercano debe
    # ser un directorio: evita un OSError críptico al hacer os.makedirs.
    ancestor = dest
    while not os.path.exists(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent
    if os.path.exists(ancestor) and not os.path.isdir(ancestor):
        raise ValueError(
            f"No se puede crear la carpeta destino: '{ancestor}' es un archivo.")
    return dest


def validate_project_request(dest_dir: str, name: str, crs: str,
                             crs_wkt: str | None = None) -> ProjectPaths:
    """Valida una solicitud y calcula sus rutas SIN tocar el disco.

    La UI la usa antes de crear para mostrar errores sin abrir transacciones.
    No comprueba conflictos de sobrescritura (`create_project` los resuelve con
    su parámetro `overwrite`); para anticiparlos usa
    `existing_project_entries(paths.project_dir)`.

    Un CRS geográfico es válido aquí (no se bloquea; el diálogo del plugin
    avisa y pide confirmación). La importación OSM sí lo rechaza porque
    netconvert necesita una proyección en metros.
    """
    clean_name = validate_project_name(name)
    dest = _validate_dest_dir(dest_dir)
    project_dir = os.path.join(dest, clean_name)
    if os.path.exists(project_dir) and not os.path.isdir(project_dir):
        raise ValueError(f"La ruta del proyecto '{project_dir}' es un archivo.")
    authid, epsg, wkt = _resolve_crs(crs, crs_wkt)
    return ProjectPaths(
        project_dir=project_dir,
        gpkg_path=os.path.join(project_dir, clean_name + GPKG_SUFFIX),
        config_path=os.path.join(project_dir, CONFIG_FILENAME),
        name=clean_name,
        crs=authid,
        epsg=epsg,
        crs_wkt=wkt,
    )


def existing_project_entries(project_dir: str) -> list[str]:
    """Entradas actuales de la carpeta del proyecto (vacía si no existe)."""
    if not os.path.isdir(project_dir):
        return []
    return sorted(os.listdir(project_dir))


# ----------------------------------------------------------------- config.xml

def _config_xml(crs: str) -> bytes:
    """Config MATSim base (nuevo, sin original: se escribe limpio y válido).

    `controller` es el nombre del módulo en MATSim ≥2025; `controler` es un
    alias deprecado (ConfigAliases.java) que este config no usa.
    """
    safe_crs = escape(crs, {'"': "&quot;", "'": "&apos;"})
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<!DOCTYPE config SYSTEM "{CONFIG_DOCTYPE}">',
        "<config>",
        '  <module name="global">',
        '    <param name="randomSeed" value="4711"/>',
        f'    <param name="coordinateSystem" value="{safe_crs}"/>',
        "  </module>",
        '  <module name="network">',
        f'    <param name="inputNetworkFile" value="{NETWORK_FILENAME}"/>',
        "  </module>",
        '  <module name="plans">',
        f'    <param name="inputPlansFile" value="{PLANS_FILENAME}"/>',
        "  </module>",
        '  <module name="qsim">',
        '    <param name="startTime" value="00:00:00"/>',
        '    <param name="endTime" value="30:00:00"/>',
        "  </module>",
        '  <module name="scoring"/>',
        '  <module name="controller">',
        '    <param name="outputDirectory" value="./output"/>',
        '    <param name="firstIteration" value="0"/>',
        '    <param name="lastIteration" value="0"/>',
        '    <param name="overwriteFiles" value="deleteDirectoryIfExists"/>',
        "  </module>",
        "</config>",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _network_xml(name: str) -> bytes:
    """Red vacía válida y editable.

    `Scenario.edit_session` exige que el GPKG registre un XML de red existente
    y que ese árbol tenga los contenedores `<nodes>`/`<links>` (son el destino
    de las altas del journal). MATSim exige `capperiod` para interpretar
    `capacity`; 1 h es el mismo default que `vc_logic`.
    """
    safe_name = escape(name or "QGIS2MATSim",
                       {'"': "&quot;", "'": "&apos;"})
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<!DOCTYPE network SYSTEM "{NETWORK_DOCTYPE}">',
        f'<network name="{safe_name}">',
        "  <nodes/>",
        f'  <links capperiod="{NETWORK_CAPPERIOD}"/>',
        "</network>",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _plans_xml() -> bytes:
    """Población vacía (el config la declara y el export la copia verbatim).

    Se usa `population_v6` (la forma moderna; `plans` es el alias legacy que
    `classify_root` mapea al mismo formato). Sin personas: el escenario nace
    sin demanda y el usuario la construye/importa después.
    """
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<!DOCTYPE population SYSTEM "{PLANS_DOCTYPE}">',
        "<population>",
        "</population>",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _scaffold_documents(paths: ProjectPaths) -> tuple[tuple[str, str, bytes], ...]:
    """`(ruta final, formato, bytes)` de los XML que crea el proyecto."""
    return (
        (paths.config_path, "config", _config_xml(paths.crs)),
        (paths.network_path, "network", _network_xml(paths.name)),
        (paths.plans_path, "population", _plans_xml()),
    )


# ----------------------------------------------------------------- creación

def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        # Mejor esfuerzo: el error real de la operación principal no se oculta.
        pass


def _write_project_meta(conn: sqlite3.Connection, paths: ProjectPaths,
                        documents: tuple[tuple[str, str, bytes], ...]) -> None:
    """Metadatos que identifican el GPKG como sesión de este proyecto.

    Además de `scenario:*`, registra cada XML del andamiaje con el mismo
    contrato que `Scenario.load` (`file:<nombre>:path/format/...`): de ahí
    salen la red que exige `Scenario.edit_session`, los formatos del diálogo
    de export y los `edited` que lee `do_export`.
    """
    storage.set_meta(conn, "scenario:name", paths.name)
    storage.set_meta(conn, "scenario:src", paths.project_dir)
    storage.set_meta(conn, "scenario:crs", paths.crs)
    storage.set_meta(conn, "scenario:crs_confirmed", "True")
    for target, fmt, data in documents:
        base = f"file:{os.path.basename(target)}"
        storage.set_meta(conn, f"{base}:path", target)
        storage.set_meta(conn, f"{base}:sha256", hashlib.sha256(data).hexdigest())
        storage.set_meta(conn, f"{base}:size", str(len(data)))
        storage.set_meta(conn, f"{base}:format", fmt)
        storage.set_meta(conn, f"{base}:kind", "")
        storage.set_meta(conn, f"{base}:version", LAST_VERSIONS.get(fmt, ""))
        storage.set_meta(conn, f"{base}:edited", "0")


def _staged_temp(target: str) -> str:
    """Temporal de `target` (mismo directorio: `os.replace` es atómico)."""
    return target + ".tmp"


def _replace_project_files(paths: ProjectPaths, documents) -> None:
    """Sustituye el GPKG y los XML con respaldo y rollback.

    Orden: primero el GeoPackage (la fuente de la sesión), después los XML.
    Antes de instalar nada, cada destino existente se aparta a `<archivo>.bak`:
    si un `os.replace` falla a mitad, los nuevos se deshacen y los originales
    vuelven, de modo que nunca queda un config nuevo con un GPKG viejo (o al
    revés). Un fallo al apartar (p. ej. WinError 32 porque QGIS/sqlite tiene el
    GPKG abierto) ocurre antes de tocar nada y se reporta con una acción
    concreta.
    """
    targets = [(paths.gpkg_path, _staged_temp(paths.gpkg_path))]
    targets += [(target, _staged_temp(target)) for target, _fmt, _data in documents]
    moved: list[tuple[str, str]] = []
    installed: list[str] = []
    try:
        for suffix in ("-wal", "-shm", "-journal"):
            _remove_quietly(paths.gpkg_path + suffix)
        for target, _tmp in targets:
            if not os.path.exists(target):
                continue
            backup = target + ".bak"
            _remove_quietly(backup)
            os.replace(target, backup)
            moved.append((target, backup))
        for target, tmp in targets:
            os.replace(tmp, target)
            installed.append(target)
    except Exception as exc:
        # Deshacer lo instalado y devolver cada respaldo a su sitio.
        for target in reversed(installed):
            _remove_quietly(target)
        restore_errors: list[str] = []
        for target, backup in reversed(moved):
            if not os.path.exists(backup):
                continue
            try:
                os.replace(backup, target)
            except OSError as restore_exc:
                restore_errors.append(f"'{backup}' -> '{target}': {restore_exc}")
        if restore_errors:
            raise OSError(
                "No se pudo completar la sobrescritura del proyecto ni "
                "restaurar los archivos anteriores. Conserva las copias de "
                "seguridad: " + "; ".join(restore_errors)) from exc
        raise OSError(
            f"No se pudo finalizar el proyecto en '{paths.project_dir}': {exc}. "
            "Los archivos anteriores se restauraron; si el GeoPackage está "
            "abierto en QGIS u otro programa, ciérralo y vuelve a intentarlo."
        ) from exc
    else:
        for _target, backup in moved:
            _remove_quietly(backup)


def create_project(dest_dir: str, name: str, crs: str,
                   crs_wkt: str | None = None, *, overwrite: bool = False) -> ProjectPaths:
    """Crea la carpeta del proyecto, su GeoPackage vacío y su andamiaje XML.

    El andamiaje (`config.xml`, `network.xml`, `plans.xml`) deja el proyecto
    utilizable de inmediato para el flujo «dibujar red → journal → export»:
    `Scenario.edit_session` encuentra la red registrada y el export produce un
    `network.xml` con los nodos/links creados.

    Un CRS geográfico se acepta (no se bloquea aquí; ver el docstring del
    módulo): el proyecto queda marcado `scenario:crs_confirmed=True` y la UI
    es quien avisa/pide confirmación antes de crear. `matsimkit.osm_import`
    sí rechaza CRS geográficos porque netconvert necesita metros.

    Args:
        dest_dir: carpeta donde se crea `<nombre>/` (se crea si no existe).
        name: nombre del proyecto y de la carpeta; también del `.gpkg`.
        crs: ``EPSG:<código>``, código suelto o WKT con EPSG.
        crs_wkt: WKT a guardar como definición del SRS (el plugin pasa el de
            QGIS). Si falta, se intenta obtener con pyproj; puede quedar
            ``None``.
        overwrite: si es ``False`` (default) y la carpeta ya tiene contenido,
            lanza `FileExistsError` sin tocar nada. Si es ``True``, reemplaza
            `<nombre>.gpkg`, `config.xml`, `network.xml` y `plans.xml`; el
            resto de archivos de la carpeta se conserva.

    Returns:
        Las rutas absolutas y el CRS normalizado del proyecto creado.

    Raises:
        ValueError: nombre/carpeta/CRS inválidos.
        FileExistsError: la carpeta destino ya tiene contenido y no se confirmó
            la sobrescritura.
        OSError: error de E/S al crear la carpeta o reemplazar los archivos.
            Si el reemplazo falla a mitad, los archivos anteriores se
            restauran antes de propagar el error (ver `_replace_project_files`).
    """
    paths = validate_project_request(dest_dir, name, crs, crs_wkt=crs_wkt)

    entries = existing_project_entries(paths.project_dir)
    if entries and not overwrite:
        shown = ", ".join(entries[:5])
        if len(entries) > 5:
            shown += ", …"
        raise FileExistsError(
            f"El proyecto '{paths.name}' ya existe en '{paths.project_dir}' "
            f"({shown}). Confirma la sobrescritura para reemplazar "
            f"'{os.path.basename(paths.gpkg_path)}' y los XML del andamiaje "
            f"({CONFIG_FILENAME}, {NETWORK_FILENAME}, {PLANS_FILENAME}).")

    created_dir = not os.path.isdir(paths.project_dir)
    if created_dir:
        os.makedirs(paths.project_dir, exist_ok=True)

    documents = _scaffold_documents(paths)
    gpkg_tmp = _staged_temp(paths.gpkg_path)
    temps = [gpkg_tmp] + [_staged_temp(target) for target, _fmt, _data in documents]
    try:
        for tmp in temps:
            _remove_quietly(tmp)
        for suffix in ("-wal", "-shm", "-journal"):
            _remove_quietly(gpkg_tmp + suffix)

        conn = storage.init_gpkg(
            gpkg_tmp, srs_id=paths.epsg, crs_wkt=paths.crs_wkt,
            crs_name=paths.crs)
        try:
            _write_project_meta(conn, paths, documents)
            conn.commit()
        finally:
            conn.close()

        for target, _fmt, data in documents:
            with open(_staged_temp(target), "wb") as fh:
                fh.write(data)

        _replace_project_files(paths, documents)
    except Exception:
        for leftover in (*temps, *(tmp + suffix for tmp in temps
                                    for suffix in ("-wal", "-shm", "-journal"))):
            _remove_quietly(leftover)
        if created_dir:
            try:
                if not os.listdir(paths.project_dir):
                    os.rmdir(paths.project_dir)
            except OSError:
                pass
        raise
    # Modo proyecto persistente: el project.json deja la carpeta movible
    # y reabrible sin reimportar (ver project_session). FUERA del try de
    # creación: si esta escritura fallara, el proyecto ya está creado y
    # no debe reportarse como «no se pudo crear»; la migración al abrir
    # regeneraría el JSON desde la meta del GPKG.
    try:
        write_project_meta(paths.project_dir, ProjectMeta(
            gpkg=paths.gpkg_path, crs=paths.crs, crs_confirmed=True,
            name=paths.name, scenario_dir=paths.project_dir,
            sources={"config": paths.config_path,
                     "network": paths.network_path,
                     "population": paths.plans_path}))
    except Exception:  # noqa: BLE001 - el proyecto ya existe; se migra al abrir
        pass
    return paths
