#!/usr/bin/env python3
"""Empaqueta el plugin QGIS2MATSim para el repositorio de plugins de QGIS.

El formato de subida de plugins.qgis.org es un ZIP con la carpeta del plugin en
la raíz (``qgis2matsim/``), no los archivos sueltos::

    python scripts/package_plugin.py            # dist/qgis2matsim-<version>.zip
    python scripts/package_plugin.py --check    # valida el ZIP existente

El contenido se deriva de ``plugin/qgis2matsim/`` (todos los archivos de
distribución) menos los patrones excluidos, más el núcleo ``src/matsimkit/**``
que se publica bajo ``qgis2matsim/src/matsimkit/`` (así viaja
``config_enrich.py``, el post-proceso del config que Hannover exigió).
``REQUIRED_FILES`` fija el manifiesto mínimo que el repositorio y la carga del
plugin necesitan. No viajan ``__pycache__``, ``*.pyc``, tests, notas ni
archivos ocultos.

Determinismo: entradas ordenadas, ``date_time`` fijo (1980-01-01), permisos,
sistema de creación y compresor fijos (DEFLATE nivel 9). Dos ejecuciones sobre
el mismo árbol producen el mismo ``sha256``; se escribe además
``dist/<zip>.sha256`` y ``--check`` lo valida si existe.

``--check`` compara cada miembro byte a byte con su archivo del árbol (no solo
los nombres): un ZIP con código viejo bajo el mismo nombre también falla.
"""

from __future__ import annotations

import argparse
import configparser
import fnmatch
import hashlib
import os
import re
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

PLUGIN_FOLDER = "qgis2matsim"
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PLUGIN_DIR = DEFAULT_REPO_ROOT / "plugin" / PLUGIN_FOLDER
DEFAULT_DIST_DIR = DEFAULT_REPO_ROOT / "dist"
DEFAULT_ROOT_LICENSE = DEFAULT_REPO_ROOT / "LICENSE"
#: Núcleo matsimkit que viaja dentro del plugin (config_enrich incluido).
DEFAULT_CORE_DIR = DEFAULT_REPO_ROOT / "src" / "matsimkit"
CORE_ZIP_PREFIX = "src/matsimkit"

METADATA_NAME = "metadata.txt"
LICENSE_NAME = "LICENSE"
MIT_LICENSE_NAME = "LICENSE-MIT-matsimkit.txt"
SHA256_SUFFIX = ".sha256"
ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)
ZIP_FILE_MODE = 0o644
ZIP_DIR_MODE = 0o755
COMPRESS_LEVEL = 9

#: Fragmentos que solo aparecen en el texto completo de la GPL-2.0.
GPL_TEXT_MARKERS = (
    "GNU GENERAL PUBLIC LICENSE",
    "Version 2, June 1991",
    "END OF TERMS AND CONDITIONS",
)

#: Archivos que deben estar sí o sí en el ZIP (rutas relativas al plugin).
REQUIRED_FILES = (
    "__init__.py",
    "metadata.txt",
    "mainPlugin.py",
    "dialogs.py",
    "import_logic.py",
    "export_logic.py",
    "validate_logic.py",
    "run_logic.py",
    "tasks.py",
    "layers.py",
    "counts_logic.py",
    "counts_layers.py",
    "panel.py",
    "report_logic.py",
    "dialog_import.ui",
    "dialog_export.ui",
    "dialog_config.ui",
    "panel_validation.ui",
    "run_dock.ui",
    "icon.png",
    "LICENSE",
    MIT_LICENSE_NAME,
    f"{CORE_ZIP_PREFIX}/config_enrich.py",
)

#: Campos de ``[general]`` que plugins.qgis.org exige en metadata.txt.
REQUIRED_METADATA_KEYS = (
    "name",
    "qgisMinimumVersion",
    "description",
    "about",
    "version",
    "author",
    "email",
    "repository",
)

EXCLUDED_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".git",
        ".github",
        ".pytest_cache",
        ".idea",
        ".vscode",
        ".tmp",
        "tests",
        "plugin_tests",
        "docs",
        "dist",
        "build",
        "output",
    }
)
EXCLUDED_SUFFIXES = frozenset(
    {
        ".pyc",
        ".pyo",
        ".pyd",
        ".tmp",
        ".bak",
        ".orig",
        ".rej",
        ".log",
        ".jsonl",
        ".md",
        ".swp",
        ".swo",
    }
)
EXCLUDED_NAMES = frozenset({".DS_Store", "Thumbs.db", ".gitignore", ".gitattributes"})
EXCLUDED_GLOBS = ("test_*.py", "*_test.py", ".*")


class PackageError(RuntimeError):
    """Error de empaquetado o de verificación con mensaje accionable."""


# --------------------------------------------------------------------------- utils


def _normalize_newlines(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def sha256_file(path: Path) -> str:
    """sha256 hexadecimal del archivo, en bloques (sin cargarlo entero)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sidecar_path(zip_path: Path) -> Path:
    """Ruta del sidecar ``<zip>.sha256`` junto al ZIP."""
    zip_path = Path(zip_path)
    return zip_path.with_name(zip_path.name + SHA256_SUFFIX)


def write_checksum_sidecar(zip_path: Path, digest: str) -> Path:
    """Escribe el sha256 del ZIP (formato ``sha256sum``) de forma atómica."""
    zip_path = Path(zip_path)
    target = sidecar_path(zip_path)
    payload = f"{digest}  {zip_path.name}\n".encode("ascii")
    handle, temp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return target


def read_checksum_sidecar(zip_path: Path) -> str | None:
    """sha256 anotado en ``<zip>.sha256``, o None si el sidecar no existe."""
    path = sidecar_path(zip_path)
    try:
        text = path.read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PackageError(f"no se puede leer {path}: {exc}") from exc
    tokens = text.split()
    digest = tokens[0].lower() if tokens else ""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PackageError(
            f"{path.name} no contiene un sha256 válido; regenerar con "
            "scripts/package_plugin.py"
        )
    return digest


def read_metadata(metadata_text: str) -> dict[str, str]:
    """Parsea metadata.txt ([general]) sin interpolar ni exigir clave única."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(metadata_text)
    except configparser.Error as exc:  # pragma: no cover - metadata corrupta
        raise PackageError(f"metadata.txt no parsea: {exc}") from exc
    if not parser.has_section("general"):
        raise PackageError("metadata.txt no tiene sección [general]")
    return dict(parser.items("general"))


def read_plugin_version(plugin_dir: Path = DEFAULT_PLUGIN_DIR) -> str:
    """Versión declarada en plugin/qgis2matsim/metadata.txt."""
    metadata_path = Path(plugin_dir) / METADATA_NAME
    try:
        text = metadata_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise PackageError(f"no se puede leer {metadata_path}: {exc}") from exc
    version = read_metadata(text).get("version", "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+)+", version):
        raise PackageError(
            f"versión inválida en {metadata_path}: {version!r} (se espera X.Y[.Z])"
        )
    return version


def is_excluded(relative_path: Path) -> bool:
    """True si la ruta relativa al plugin no debe viajar en el ZIP."""
    parts = relative_path.parts
    if not parts:
        return True
    for part in parts[:-1]:
        if part.startswith(".") or part in EXCLUDED_DIR_NAMES:
            return True
    name = parts[-1]
    if not name or name.startswith(".") or name in EXCLUDED_NAMES:
        return True
    if relative_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return any(fnmatch.fnmatch(name, pattern) for pattern in EXCLUDED_GLOBS)


def collect_plugin_files(plugin_dir: Path = DEFAULT_PLUGIN_DIR) -> list[Path]:
    """Rutas relativas (ordenadas) de los archivos de distribución del plugin."""
    plugin_dir = Path(plugin_dir)
    if not plugin_dir.is_dir():
        raise PackageError(f"no existe el directorio del plugin: {plugin_dir}")
    files = [
        path.relative_to(plugin_dir)
        for path in plugin_dir.rglob("*")
        if path.is_file() and not is_excluded(path.relative_to(plugin_dir))
    ]
    return sorted(files, key=lambda item: item.as_posix())


def collect_core_files(core_dir: Path = DEFAULT_CORE_DIR) -> list[Path]:
    """Rutas relativas de ``src/matsimkit`` que viajan bajo ``src/matsimkit/``."""
    core_dir = Path(core_dir)
    if not core_dir.is_dir():
        raise PackageError(f"no existe el núcleo matsimkit: {core_dir}")
    files = [
        path.relative_to(core_dir)
        for path in core_dir.rglob("*")
        if path.is_file() and not is_excluded(path.relative_to(core_dir))
    ]
    return sorted(files, key=lambda item: item.as_posix())


def _expected_members(
    plugin_dir: Path = DEFAULT_PLUGIN_DIR,
    core_dir: Path = DEFAULT_CORE_DIR,
) -> dict[str, Path]:
    """Miembro del ZIP (relativo a ``qgis2matsim/``) -> archivo fuente.

    Incluye el árbol del plugin y el núcleo bajo ``src/matsimkit/``. El orden
    de inserción (plugin y luego núcleo, ambos ordenados) es el del ZIP.
    """
    plugin_dir = Path(plugin_dir)
    members = {
        relative.as_posix(): plugin_dir / relative
        for relative in collect_plugin_files(plugin_dir)
    }
    core_prefix = Path(CORE_ZIP_PREFIX)
    for relative in collect_core_files(core_dir):
        members[(core_prefix / relative).as_posix()] = Path(core_dir) / relative
    return members


def _zip_info(name: str, mode: int, is_dir: bool) -> zipfile.ZipInfo:
    """ZipInfo con metadatos fijos para que el sha256 sea reproducible."""
    info = zipfile.ZipInfo(filename=name, date_time=ZIP_DATE_TIME)
    info.create_system = 3  # Unix: mismo ZIP en Windows, Linux y macOS
    if is_dir:
        info.external_attr = (stat.S_IFDIR | mode) << 16 | 0x10  # 0x10 = DOS dir
        info.compress_type = zipfile.ZIP_STORED
    else:
        info.external_attr = (stat.S_IFREG | mode) << 16
        info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _check_mit_license(plugin_dir: Path, root_license: Path) -> None:
    """La copia MIT del plugin debe ser idéntica al LICENSE de la raíz."""
    copy_path = Path(plugin_dir) / MIT_LICENSE_NAME
    root_path = Path(root_license)
    if not copy_path.is_file():
        raise PackageError(f"falta {copy_path} (copia del LICENSE MIT de la raíz)")
    if not root_path.is_file():
        raise PackageError(f"falta el LICENSE raíz de matsimkit: {root_path}")
    if _normalize_newlines(copy_path.read_bytes()) != _normalize_newlines(
        root_path.read_bytes()
    ):
        raise PackageError(
            f"{copy_path.name} no coincide con {root_path}; "
            "copiar de nuevo el texto MIT (solo cambia el fin de línea)"
        )


def _check_gpl_license(plugin_dir: Path) -> None:
    """El LICENSE del plugin debe llevar el aviso y el texto completo GPL-2.0."""
    license_path = Path(plugin_dir) / LICENSE_NAME
    if not license_path.is_file():
        raise PackageError(
            f"falta {license_path} (aviso + texto completo de la GPL-2.0)"
        )
    try:
        text = license_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PackageError(f"no se puede leer {license_path}: {exc}") from exc
    missing = [marker for marker in GPL_TEXT_MARKERS if marker not in text]
    if missing:
        raise PackageError(
            f"{license_path} no incluye el texto completo de la GPL-2.0 "
            "(faltan: " + ", ".join(missing) + ")"
        )


# ----------------------------------------------------------------------------- build


def build_zip(
    output_path: Path,
    plugin_dir: Path = DEFAULT_PLUGIN_DIR,
    root_license: Path = DEFAULT_ROOT_LICENSE,
    core_dir: Path = DEFAULT_CORE_DIR,
) -> str:
    """Genera el ZIP determinista y devuelve su sha256."""
    output_path = Path(output_path)
    plugin_dir = Path(plugin_dir)
    members = _expected_members(plugin_dir, core_dir)
    missing = [name for name in REQUIRED_FILES if name not in members]
    if missing:
        raise PackageError(
            "faltan archivos obligatorios en el plugin: " + ", ".join(missing)
        )
    _check_mit_license(plugin_dir, root_license)
    _check_gpl_license(plugin_dir)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=output_path.name + ".", suffix=".tmp", dir=str(output_path.parent)
    )
    os.close(handle)
    try:
        with zipfile.ZipFile(
            temp_name, "w", zipfile.ZIP_DEFLATED, compresslevel=COMPRESS_LEVEL
        ) as archive:
            archive.writestr(
                _zip_info(PLUGIN_FOLDER + "/", ZIP_DIR_MODE, True), b""
            )
            for relative_name, source_path in members.items():
                data = source_path.read_bytes()
                archive.writestr(
                    _zip_info(
                        f"{PLUGIN_FOLDER}/{relative_name}",
                        ZIP_FILE_MODE,
                        False,
                    ),
                    data,
                    compresslevel=COMPRESS_LEVEL,
                )
        os.replace(temp_name, output_path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    digest = sha256_file(output_path)
    write_checksum_sidecar(output_path, digest)
    return digest


# ----------------------------------------------------------------------------- check


def _member_relative_name(name: str) -> str | None:
    """Parte relativa al plugin de un miembro del ZIP, o None si es la carpeta."""
    prefix = PLUGIN_FOLDER + "/"
    if name == prefix:
        return None
    if not name.startswith(prefix):
        return None
    return name[len(prefix):]


def check_zip(
    zip_path: Path,
    plugin_dir: Path = DEFAULT_PLUGIN_DIR,
    root_license: Path = DEFAULT_ROOT_LICENSE,
    core_dir: Path = DEFAULT_CORE_DIR,
) -> list[str]:
    """Valida estructura, contenido, licencias, versión y sha256 del ZIP.

    Además de los nombres, compara **byte a byte** cada miembro con su archivo
    del árbol —plugin y núcleo bajo ``src/matsimkit/``— (un ZIP con código
    viejo bajo el mismo nombre falla). Si existe ``<zip>.sha256`` junto al ZIP,
    exige que su hash coincida. Devuelve la lista de errores (vacía = ZIP listo
    para subir). No modifica el archivo.
    """
    zip_path = Path(zip_path)
    plugin_dir = Path(plugin_dir)
    errors: list[str] = []

    if not zip_path.is_file():
        return [f"no existe el ZIP: {zip_path}"]
    if not zipfile.is_zipfile(zip_path):
        return [f"no es un ZIP válido: {zip_path}"]

    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        return [f"no se puede abrir {zip_path} ({type(exc).__name__}): {exc}"]

    with archive:
        try:
            corrupt = archive.testzip()
        except (OSError, RuntimeError, NotImplementedError, ValueError) as exc:
            return [
                f"ZIP corrupto en {zip_path} ({type(exc).__name__}): {exc}"
            ]
        if corrupt is not None:
            errors.append(f"miembro corrupto en el ZIP: {corrupt}")
        try:
            names = archive.namelist()
        except (RuntimeError, NotImplementedError, ValueError) as exc:
            return [f"no se puede leer el índice de {zip_path}: {exc}"]

        metadata_text = None
        mit_bytes = None
        metadata_member = f"{PLUGIN_FOLDER}/{METADATA_NAME}"
        mit_member = f"{PLUGIN_FOLDER}/{MIT_LICENSE_NAME}"
        if metadata_member in names:
            try:
                metadata_text = archive.read(metadata_member).decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                errors.append(
                    f"{METADATA_NAME} del ZIP no es UTF-8 válido: {exc}; "
                    "guardarlo en UTF-8 y regenerar el ZIP"
                )
            except (
                OSError,
                RuntimeError,
                NotImplementedError,
                zipfile.BadZipFile,
            ) as exc:
                errors.append(f"no se puede leer {metadata_member}: {exc}")
        if mit_member in names:
            try:
                mit_bytes = archive.read(mit_member)
            except (
                OSError,
                RuntimeError,
                NotImplementedError,
                zipfile.BadZipFile,
            ) as exc:
                errors.append(f"no se puede leer {mit_member}: {exc}")

        if len(names) != len(set(names)):
            errors.append("el ZIP contiene entradas duplicadas")

        prefix = PLUGIN_FOLDER + "/"
        if prefix not in names:
            errors.append(
                f"falta la entrada de carpeta {prefix!r} en la raíz del ZIP"
            )

        packaged: set[str] = set()
        for name in names:
            if "\\" in name:
                errors.append(f"ruta con separador Windows en el ZIP: {name!r}")
            normalized = Path(name)
            if normalized.is_absolute() or name.startswith("/"):
                errors.append(f"ruta absoluta en el ZIP: {name!r}")
                continue
            parts = [part for part in name.split("/") if part]
            if any(part in (".", "..") for part in parts):
                errors.append(f"ruta con '..' en el ZIP: {name!r}")
                continue
            if not name.startswith(prefix):
                errors.append(
                    f"entrada fuera de {PLUGIN_FOLDER}/ en la raíz del ZIP: "
                    f"{name!r}"
                )
                continue
            relative = _member_relative_name(name)
            if relative is None:
                continue
            relative_path = Path(relative)
            if is_excluded(relative_path):
                errors.append(f"archivo excluido dentro del ZIP: {name!r}")
            packaged.add(relative_path.as_posix())

        missing = [name for name in REQUIRED_FILES if name not in packaged]
        if missing:
            errors.append(
                "faltan archivos obligatorios en el ZIP: " + ", ".join(missing)
            )

        try:
            expected = _expected_members(plugin_dir, core_dir)
        except PackageError as exc:
            errors.append(str(exc))
            expected = None
        if expected is not None:
            expected_names = set(expected)
            stale_missing = sorted(expected_names - packaged)
            stale_extra = sorted(packaged - expected_names)
            if stale_missing:
                errors.append(
                    "ZIP desactualizado, faltan archivos del árbol actual: "
                    + ", ".join(stale_missing)
                )
            if stale_extra:
                errors.append(
                    "ZIP desactualizado, sobran archivos que ya no están en "
                    "el árbol: " + ", ".join(stale_extra)
                )
            for relative in sorted(expected_names & packaged):
                member = f"{PLUGIN_FOLDER}/{relative}"
                try:
                    packaged_bytes = archive.read(member)
                except (
                    OSError,
                    RuntimeError,
                    NotImplementedError,
                    zipfile.BadZipFile,
                ) as exc:
                    errors.append(f"no se puede leer {member}: {exc}")
                    continue
                tree_path = expected[relative]
                try:
                    tree_bytes = tree_path.read_bytes()
                except OSError as exc:
                    errors.append(f"no se puede leer {tree_path}: {exc}")
                    continue
                if packaged_bytes != tree_bytes:
                    errors.append(
                        f"contenido obsoleto en el ZIP: {member!r} no coincide "
                        "con el árbol actual; regenerar el ZIP"
                    )
            try:
                _check_gpl_license(plugin_dir)
            except PackageError as exc:
                errors.append(str(exc))

    source_version = None
    try:
        source_version = read_plugin_version(plugin_dir)
    except PackageError as exc:
        errors.append(str(exc))

    version = None
    if metadata_text is None:
        if metadata_member not in names:
            errors.append(f"falta {metadata_member} en el ZIP")
    else:
        try:
            metadata = read_metadata(metadata_text)
        except PackageError as exc:
            errors.append(str(exc))
        else:
            normalized_metadata = {
                key.lower(): value for key, value in metadata.items()
            }
            missing_keys = [
                key
                for key in REQUIRED_METADATA_KEYS
                if not normalized_metadata.get(key.lower(), "").strip()
            ]
            if missing_keys:
                errors.append(
                    "metadata.txt sin campos obligatorios: "
                    + ", ".join(missing_keys)
                )
            version = metadata.get("version", "").strip()
            if not re.fullmatch(r"\d+(?:\.\d+)+", version):
                errors.append(f"versión inválida en metadata.txt: {version!r}")
                version = None
            if source_version and version and version != source_version:
                errors.append(
                    f"metadata.txt del ZIP declara {version} y el árbol "
                    f"{source_version}; regenerar el ZIP"
                )
    if version:
        expected_name = f"{PLUGIN_FOLDER}-{version}.zip"
        if zip_path.name != expected_name:
            errors.append(
                f"el ZIP se llama {zip_path.name!r}; se espera {expected_name!r}"
            )

    if mit_bytes is None:
        if mit_member not in names:
            errors.append(f"falta {mit_member} en el ZIP")
    else:
        try:
            _check_mit_license(plugin_dir, root_license)
            root_bytes = Path(root_license).read_bytes()
        except (PackageError, OSError) as exc:
            errors.append(str(exc))
        else:
            if _normalize_newlines(mit_bytes) != _normalize_newlines(root_bytes):
                errors.append(
                    f"{MIT_LICENSE_NAME} del ZIP no coincide con el LICENSE MIT "
                    "del repositorio"
                )

    sidecar = sidecar_path(zip_path)
    try:
        recorded = read_checksum_sidecar(zip_path)
    except PackageError as exc:
        errors.append(str(exc))
    else:
        if recorded is not None:
            try:
                actual = sha256_file(zip_path)
            except OSError as exc:
                errors.append(f"no se puede recalcular el sha256: {exc}")
            else:
                if recorded != actual:
                    errors.append(
                        f"{sidecar.name} declara {recorded} y el ZIP tiene "
                        f"{actual}; regenerar el ZIP y el sidecar"
                    )

    return errors


# ------------------------------------------------------------------------------- cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Empaqueta el plugin QGIS2MATSim para plugins.qgis.org"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="valida el ZIP existente sin generarlo",
    )
    args = parser.parse_args(argv)

    try:
        version = read_plugin_version(DEFAULT_PLUGIN_DIR)
    except PackageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    zip_path = DEFAULT_DIST_DIR / f"{PLUGIN_FOLDER}-{version}.zip"

    if args.check:
        errors = check_zip(zip_path)
        if errors:
            for error in errors:
                print(f"ERROR: {error}", file=sys.stderr)
            return 1
        files = _expected_members(DEFAULT_PLUGIN_DIR)
        print(f"OK {zip_path} ({len(files)} archivos, versión {version})")
        print(f"sha256: {sha256_file(zip_path)}")
        sidecar = sidecar_path(zip_path)
        if sidecar.is_file():
            print(f"sidecar: {sidecar} (verificado)")
        return 0

    try:
        digest = build_zip(zip_path)
    except (PackageError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    errors = check_zip(zip_path)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    files = _expected_members(DEFAULT_PLUGIN_DIR)
    print(f"ZIP: {zip_path}")
    print(f"archivos: {len(files)} (+ carpeta {PLUGIN_FOLDER}/ en la raíz)")
    print(f"sha256: {digest}")
    print(f"sidecar: {sidecar_path(zip_path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
