"""Empaquetado de distribución del plugin (F2.4), sin QGIS.

Carga `scripts/package_plugin.py` con `importlib` (el repo no importa `scripts`
como paquete), construye el ZIP en `tmp_path` y verifica el contrato de
plugins.qgis.org: carpeta `qgis2matsim/` en la raíz, manifiesto obligatorio,
exclusiones (`__pycache__`, `*.pyc`, tests, `.tmp`), byte a byte determinista,
nivel de compresión real, `--check` limpio y detección de contenido obsoleto,
ZIP truncado, metadata incompleta, MIT divergente, versión desincronizada y
sidecar `.sha256` manipulado. También comprueba que la licencia MIT de
matsimkit viaja en el paquete, que el LICENSE del plugin ya no remite a un
archivo fuera del ZIP y que incluye el texto completo de la GPL-2.0.
"""

import hashlib
import importlib.util
import shutil
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGER_PATH = REPO / "scripts" / "package_plugin.py"
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
REPO_LICENSE = REPO / "LICENSE"

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_packager", PACKAGER_PATH)
packager = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(packager)

VERSION = packager.read_plugin_version(PLUGIN_DIR)
ZIP_NAME = f"qgis2matsim-{VERSION}.zip"


def _build(tmp_path, name=ZIP_NAME):
    output = tmp_path / "dist" / name
    digest = packager.build_zip(output)
    return output, digest


def _member_names(zip_path):
    with zipfile.ZipFile(zip_path) as archive:
        return archive.namelist()


def _replace_member(source_zip, target_zip, member, data):
    """Copia el ZIP reemplazando los bytes de un miembro (mismo nombre)."""
    with zipfile.ZipFile(source_zip) as source, zipfile.ZipFile(
            target_zip, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            payload = data if item.filename == member else source.read(
                item.filename)
            target.writestr(item, payload)
    return Path(target_zip)


def test_zip_con_carpeta_en_la_raiz_y_manifiesto_completo(tmp_path):
    """El ZIP lleva `qgis2matsim/` en la raíz, el manifiesto y el núcleo."""
    output, _ = _build(tmp_path)
    names = _member_names(output)

    assert names[0] == "qgis2matsim/"
    assert all(name.startswith("qgis2matsim/") for name in names)
    packaged = {name[len("qgis2matsim/"):] for name in names[1:]}
    expected = {item.as_posix() for item in packager.collect_plugin_files(PLUGIN_DIR)}
    expected |= {
        f"src/matsimkit/{item.as_posix()}"
        for item in packager.collect_core_files()
    }
    assert packaged == expected
    assert set(packager.REQUIRED_FILES) <= packaged
    assert "qgis2matsim/src/matsimkit/config_enrich.py" in names
    # El escenario demo viaja como datos del plugin (acción «Cargar escenario
    # de demostración…»).
    demo_members = [
        f"qgis2matsim/{packager.DEMO_DIR_NAME}/{name}"
        for name in packager.DEMO_FILES
    ]
    assert all(member in names for member in demo_members)
    assert output.name == ZIP_NAME


def test_zip_es_determinista(tmp_path):
    """Dos empaquetados del mismo árbol producen idéntico sha256 y bytes."""
    first, first_digest = _build(tmp_path / "uno")
    second, second_digest = _build(tmp_path / "dos")

    assert first_digest == second_digest
    assert hashlib.sha256(first.read_bytes()).hexdigest() == first_digest
    assert first.read_bytes() == second.read_bytes()


def test_zip_no_incluye_binarios_ni_archivos_de_trabajo(tmp_path):
    """Nada de `__pycache__`, `*.pyc`, tests, temporales ni archivos ocultos."""
    output, _ = _build(tmp_path)
    names = _member_names(output)

    assert not [name for name in names if "__pycache__" in name]
    assert not [name for name in names if name.endswith((".pyc", ".pyo", ".tmp"))]
    assert not [name for name in names if "/test_" in name]
    assert not [name for name in names if Path(name).name.startswith(".")]


@pytest.mark.parametrize(
    "relative",
    [
        "__pycache__/dialogs.cpython-312.pyc",
        "plugin_tests/test_import_logic.py",
        "test_mainPlugin.py",
        "docs/notas-f2.md",
        "matsimkit.jsonl",
        ".oculto",
        "borrador.tmp",
        "mainPlugin.py.bak",
    ],
)
def test_patrones_excluidos(relative):
    assert packager.is_excluded(Path(relative))


@pytest.mark.parametrize("relative", sorted(packager.REQUIRED_FILES))
def test_manifiesto_no_se_excluye(relative):
    assert not packager.is_excluded(Path(relative))


def test_check_limpio(tmp_path):
    """`--check` no reporta errores sobre un ZIP recién empaquetado."""
    output, _ = _build(tmp_path)

    assert packager.check_zip(output, PLUGIN_DIR, REPO_LICENSE) == []


def test_check_detecta_pycache_y_archivos_fuera_de_la_carpeta(tmp_path):
    """Un ZIP manipulado se rechaza: exclusión y estructura en la raíz."""
    output, _ = _build(tmp_path)
    tampered = tmp_path / ZIP_NAME
    shutil.copyfile(output, tampered)
    with zipfile.ZipFile(tampered, "a") as archive:
        archive.writestr("qgis2matsim/__pycache__/dialogs.cpython-312.pyc", b"")
        archive.writestr("notas.txt", b"fuera del plugin")

    errors = packager.check_zip(tampered, PLUGIN_DIR, REPO_LICENSE)

    assert any("__pycache__" in error for error in errors)
    assert any("fuera de qgis2matsim/" in error for error in errors)


def test_check_detecta_zip_desactualizado(tmp_path):
    """Un ZIP sin uno de los archivos actuales del árbol no pasa el check."""
    output, _ = _build(tmp_path)
    stale = tmp_path / ZIP_NAME
    with zipfile.ZipFile(output) as source, zipfile.ZipFile(
            stale, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            if item.filename == "qgis2matsim/layers.py":
                continue
            target.writestr(item, source.read(item.filename))

    errors = packager.check_zip(stale, PLUGIN_DIR, REPO_LICENSE)

    assert any("layers.py" in error for error in errors)


def test_licencia_mit_viaja_en_el_zip(tmp_path):
    """La copia MIT del plugin es idéntica al LICENSE raíz y se empaqueta."""
    output, _ = _build(tmp_path)
    with zipfile.ZipFile(output) as archive:
        packaged = archive.read("qgis2matsim/LICENSE-MIT-matsimkit.txt")

    assert packaged.replace(b"\r\n", b"\n") == REPO_LICENSE.read_bytes().replace(
        b"\r\n", b"\n")


def test_license_del_plugin_apunta_al_archivo_empaquetado():
    """El LICENSE del plugin no remite a un archivo que no viaja en el ZIP."""
    text = (PLUGIN_DIR / "LICENSE").read_text(encoding="utf-8")

    assert "LICENSE-MIT-matsimkit.txt" in text
    assert "repository root LICENSE" not in text
    assert "bundled" not in text


def test_license_incluye_texto_completo_gpl():
    """El ZIP lleva la GPL-2.0 completa, no solo el aviso de copyright."""
    text = (PLUGIN_DIR / "LICENSE").read_text(encoding="utf-8")

    assert "GNU GENERAL PUBLIC LICENSE" in text
    assert "Version 2, June 1991" in text
    assert "END OF TERMS AND CONDITIONS" in text


@pytest.mark.parametrize("member", ["panel.py", "metadata.txt"])
def test_check_detecta_contenido_obsoleto(tmp_path, member):
    """Mismo nombre con bytes viejos: el check falla (compara contenido)."""
    output, _ = _build(tmp_path)
    stale = tmp_path / ZIP_NAME
    with zipfile.ZipFile(output) as source:
        old_bytes = source.read(f"qgis2matsim/{member}")
    _replace_member(output, stale, f"qgis2matsim/{member}",
                    old_bytes + b"\n# contenido obsoleto\n")

    errors = packager.check_zip(stale, PLUGIN_DIR, REPO_LICENSE)

    assert any("contenido obsoleto" in error and member in error
               for error in errors), errors


def test_check_rechaza_zip_truncado(tmp_path):
    """Un ZIP cortado no lanza: devuelve un error accionable."""
    output, _ = _build(tmp_path)
    truncated = tmp_path / ZIP_NAME
    raw = output.read_bytes()
    truncated.write_bytes(raw[: len(raw) // 2])

    errors = packager.check_zip(truncated, PLUGIN_DIR, REPO_LICENSE)

    assert errors
    assert any("ZIP" in error for error in errors), errors


def test_check_detecta_metadata_sin_campos_obligatorios(tmp_path):
    """metadata.txt incompleta dentro del ZIP se reporta campo a campo."""
    output, _ = _build(tmp_path)
    tampered = tmp_path / ZIP_NAME
    _replace_member(
        output,
        tampered,
        "qgis2matsim/metadata.txt",
        b"[general]\nname=QGIS2MATSim\nversion=0.4.0\n",
    )

    errors = packager.check_zip(tampered, PLUGIN_DIR, REPO_LICENSE)

    assert any("campos obligatorios" in error for error in errors), errors


def test_check_detecta_mit_divergente(tmp_path):
    """La copia MIT del ZIP debe coincidir con el LICENSE MIT del repo."""
    output, _ = _build(tmp_path)
    tampered = tmp_path / ZIP_NAME
    _replace_member(
        output,
        tampered,
        "qgis2matsim/LICENSE-MIT-matsimkit.txt",
        b"MIT License\n\nCopyright (c) otro proyecto\n",
    )

    errors = packager.check_zip(tampered, PLUGIN_DIR, REPO_LICENSE)

    assert any("no coincide con el LICENSE MIT" in error for error in errors), errors


def test_check_detecta_version_desincronizada(tmp_path):
    """La versión de metadata.txt dentro del ZIP debe ser la del árbol."""
    output, _ = _build(tmp_path)
    metadata = (PLUGIN_DIR / "metadata.txt").read_text(encoding="utf-8")
    tampered = tmp_path / ZIP_NAME
    _replace_member(
        output,
        tampered,
        "qgis2matsim/metadata.txt",
        metadata.replace(f"version={VERSION}", "version=9.9.9").encode("utf-8"),
    )

    errors = packager.check_zip(tampered, PLUGIN_DIR, REPO_LICENSE)

    assert any("declara 9.9.9" in error for error in errors), errors


def test_sidecar_sha256_se_escribe_y_valida(tmp_path):
    """El build anota el sha256 y `--check` falla si el sidecar no cuadra."""
    output, digest = _build(tmp_path)
    sidecar = packager.sidecar_path(output)

    assert sidecar.is_file()
    assert sidecar.read_text(encoding="ascii").split()[0] == digest
    assert packager.check_zip(output, PLUGIN_DIR, REPO_LICENSE) == []

    sidecar.write_text(f"{'0' * 64}  {output.name}\n", encoding="ascii")
    errors = packager.check_zip(output, PLUGIN_DIR, REPO_LICENSE)

    assert any(sidecar.name in error for error in errors), errors
    assert any("declara" in error for error in errors), errors


def test_sidecar_ausente_no_bloquea_el_check(tmp_path):
    """El sidecar es opcional: sin él, el ZIP recién construido sigue válido."""
    output, _ = _build(tmp_path)
    packager.sidecar_path(output).unlink()

    assert packager.check_zip(output, PLUGIN_DIR, REPO_LICENSE) == []


def test_nivel_de_compresion_aplicado(tmp_path, monkeypatch):
    """`writestr` recibe DEFLATE nivel 9 para cada archivo del ZIP."""
    levels = {}
    original = zipfile.ZipFile.writestr

    def spy(self, zinfo_or_arcname, data, compress_type=None,
            compresslevel=None):
        name = getattr(zinfo_or_arcname, "filename", zinfo_or_arcname)
        levels[name] = compresslevel
        return original(self, zinfo_or_arcname, data, compress_type,
                        compresslevel)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", spy)
    _build(tmp_path)

    file_levels = [level for name, level in levels.items()
                   if not name.endswith("/")]
    assert file_levels
    assert set(file_levels) == {packager.COMPRESS_LEVEL}
