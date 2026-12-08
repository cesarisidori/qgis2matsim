"""Hito 11: lógica pura del lanzador genérico de Eqasim (sin Qt ni QGIS)."""

import os
import types
import zipfile

import pytest

from qgis2matsim import toolchain_logic as tl

EQASIM_MAIN = "org.eqasim.ile_de_france.RunScenario"


class FakeSettings:
    """Doble mínimo de `QgsSettings` (misma firma que en `run_logic`)."""

    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        if value is None or type is None:
            return value
        return type(value)

    def setValue(self, key, value):
        self.values[key] = value


def _jar(path, entries=(), main_class=None, folded=False):
    """Crea un JAR real (ZIP) con manifiesto opcional."""
    with zipfile.ZipFile(path, "w") as archive:
        for entry in entries:
            archive.writestr(entry, b"clase")
        if main_class is not None:
            value = main_class
            if folded:
                value = main_class[:12] + "\n " + main_class[12:]
            manifest = (f"Manifest-Version: 1.0\r\n"
                        f"Main-Class: {value}\r\n\r\n")
            archive.writestr("META-INF/MANIFEST.MF",
                             manifest.encode("utf-8"))
    return path


# ------------------------------------------------------------------ claves


def test_claves_eqasim_de_fuente_unica_sin_colisiones():
    assert tl.KEY_EQASIM_DIR == "QGIS2MATSim/eqasim/dir"
    assert tl.KEY_EQASIM_COMMAND == "QGIS2MATSim/eqasim/command"
    assert tl.KEY_EQASIM_UV == "QGIS2MATSim/eqasim/uv"
    known = {
        tl.KEY_OSM_JAR, tl.KEY_OSM_JAVA,
        "QGIS2MATSim/matsim/java", "QGIS2MATSim/matsim/jar",
        "QGIS2MATSim/matsim/mainclass", "QGIS2MATSim/matsim/memory",
        "QGIS2MATSim/run/config", "QGIS2MATSim/run/output",
        "QGIS2MATSim/export/out_dir", "QGIS2MATSim/import/scenario_dir",
        "QGIS2MATSim/import/gpkg_path", "QGIS2MATSim/import/crs",
    }
    assert tl.KEY_EQASIM_DIR not in known
    assert tl.KEY_EQASIM_COMMAND not in known
    assert tl.KEY_EQASIM_UV not in known
    assert tl.KEY_EQASIM_DIR != tl.KEY_EQASIM_COMMAND
    assert tl.KEY_EQASIM_UV not in (tl.KEY_EQASIM_DIR, tl.KEY_EQASIM_COMMAND)
    assert tl.DEFAULT_EQASIM_COMMAND == "uv run -m synpp config.yml"
    assert "tal cual" in tl.EQASIM_NOTE
    assert "no genera población" in tl.EQASIM_NOTE


# --------------------------------------------------------------- comando


def test_split_command_por_defecto():
    assert tl.split_command(tl.DEFAULT_EQASIM_COMMAND) == [
        "uv", "run", "-m", "synpp", "config.yml"]


def test_split_command_respeta_rutas_windows_y_comillas():
    assert tl.split_command(r'"C:\Program Files\uv\uv.exe" run') == [
        r"C:\Program Files\uv\uv.exe", "run"]
    assert tl.split_command("python -m synpp 'config con espacios.yml'") == [
        "python", "-m", "synpp", "config con espacios.yml"]


def test_split_command_comillas_a_mitad_de_token():
    # `--project="C:\Mi Repo"` es UN argumento, no dos (Windows: `\` literal).
    assert tl.split_command(
        r'uv run --project="C:\Mi Repo" config.yml', posix=False) == [
        "uv", "run", r"--project=C:\Mi Repo", "config.yml"]
    # Caso mixto: prefijo, comillas internas, sufijo y comilla simple.
    assert tl.split_command(
        'python -m synpp --config="a b.yml" -c \'x y\' z', posix=False) == [
        "python", "-m", "synpp", "--config=a b.yml", "-c", "x y", "z"]
    # Comillas vacías no crean un programa.
    assert tl.split_command('""', posix=False) == []


def test_split_command_escapes_posix():
    # En POSIX, comilla y barra escapadas con `\`; rutas con `\` intactas.
    assert tl.split_command(r'echo \"hola\"', posix=True) == [
        "echo", '"hola"']
    assert tl.split_command(r'cmd C:\Users\x\a.txt', posix=True) == [
        "cmd", r"C:\Users\x\a.txt"]
    assert tl.split_command(r'echo a\\b', posix=True) == ["echo", "a\\b"]


def test_split_command_comilla_sin_cerrar_precisa_la_causa(tmp_path):
    command = 'uv --project="C:\\Mi Repo'
    assert tl.split_command(command) == []
    assert tl.unclosed_quote(command) == '"'
    assert tl.unclosed_quote("uv run config.yml") == ""
    error = tl.validate_eqasim_inputs(
        str(tmp_path), command, str(tmp_path / "salida"))
    assert "comilla sin cerrar" in error
    # Un comando válido con comillas cerradas no dispara el detector.
    assert tl.unclosed_quote('uv --project="C:\\Mi Repo" x') == ""


def test_split_command_vacio_o_invalido():
    assert tl.split_command("") == []
    assert tl.split_command("   ") == []
    assert tl.split_command(None) == []
    assert tl.split_command('"sin cerrar') == []


# ------------------------------------------------------------ validación


def test_validate_eqasim_inputs_dir_vacia(tmp_path):
    error = tl.validate_eqasim_inputs("", "uv run", str(tmp_path))
    assert "carpeta del repositorio de Eqasim" in error


def test_validate_eqasim_inputs_dir_inexistente(tmp_path):
    error = tl.validate_eqasim_inputs(str(tmp_path / "no-existe"), "uv run",
                                      str(tmp_path))
    assert "no existe" in error


def test_validate_eqasim_inputs_dir_es_archivo(tmp_path):
    file_path = tmp_path / "repo.txt"
    file_path.write_text("", encoding="utf-8")
    error = tl.validate_eqasim_inputs(str(file_path), "uv run", str(tmp_path))
    assert "no es una carpeta" in error


def test_validate_eqasim_inputs_comando_vacio(tmp_path):
    assert "Escribe el comando" in tl.validate_eqasim_inputs(
        str(tmp_path), "", str(tmp_path / "salida"))


def test_validate_eqasim_inputs_comando_sin_programa(tmp_path):
    assert "no tiene programa" in tl.validate_eqasim_inputs(
        str(tmp_path), '""', str(tmp_path / "salida"))


def test_validate_eqasim_inputs_salida_vacia(tmp_path):
    assert "carpeta de salida" in tl.validate_eqasim_inputs(
        str(tmp_path), tl.DEFAULT_EQASIM_COMMAND, "")


def test_validate_eqasim_inputs_salida_es_archivo(tmp_path):
    out = tmp_path / "salida.txt"
    out.write_text("", encoding="utf-8")
    assert "no es una carpeta" in tl.validate_eqasim_inputs(
        str(tmp_path), tl.DEFAULT_EQASIM_COMMAND, str(out))


def test_validate_eqasim_inputs_valido_y_salida_inexistente(tmp_path):
    assert tl.validate_eqasim_inputs(
        str(tmp_path), tl.DEFAULT_EQASIM_COMMAND,
        str(tmp_path / "aun-no-existe")) == ""


# ----------------------------------------------------------- persistencia


def test_persistencia_eqasim_roundtrip(tmp_path):
    settings = FakeSettings()
    repo = tmp_path / "eqasim"
    saved_dir, saved_command = tl.save_eqasim_settings(
        settings, f"  {repo}  ", "  conda run -n eq python -m synpp  ")
    assert saved_dir == tl.norm_path(str(repo))
    assert saved_command == "conda run -n eq python -m synpp"
    assert settings.values[tl.KEY_EQASIM_DIR] == saved_dir
    assert settings.values[tl.KEY_EQASIM_COMMAND] == saved_command
    assert tl.stored_eqasim_dir(settings) == saved_dir
    assert tl.stored_eqasim_command(settings) == saved_command


def test_comando_guardado_vacio_relee_el_default():
    settings = FakeSettings({tl.KEY_EQASIM_COMMAND: "   "})
    assert tl.stored_eqasim_command(settings) == tl.DEFAULT_EQASIM_COMMAND
    assert tl.stored_eqasim_command(FakeSettings()) == tl.DEFAULT_EQASIM_COMMAND
    assert tl.stored_eqasim_dir(FakeSettings()) == ""


def test_guardar_sin_datos_limpia_las_claves():
    settings = FakeSettings({tl.KEY_EQASIM_DIR: "C:/viejo",
                             tl.KEY_EQASIM_COMMAND: "viejo"})
    assert tl.save_eqasim_settings(settings, "", "") == ("", "")
    assert settings.values[tl.KEY_EQASIM_DIR] == ""
    assert settings.values[tl.KEY_EQASIM_COMMAND] == ""


# --------------------------------------------------------------- salidas


def test_detect_eqasim_sin_carpeta(tmp_path):
    missing = tmp_path / "no-existe"
    outputs = tl.detect_eqasim_outputs(str(missing))
    assert outputs.out_dir == tl.norm_path(str(missing))
    assert not outputs.has_config and not outputs.has_jar
    assert outputs.jars == ()


def test_detect_eqasim_carpeta_vacia(tmp_path):
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.out_dir == tl.norm_path(str(tmp_path))
    assert outputs.config_xml == ""
    assert outputs.jar == "" and outputs.mainclass == ""
    assert outputs.jar_ambiguous is False


def test_detect_eqasim_config_y_jar_unico_con_mainclass(tmp_path):
    (tmp_path / "config.xml").write_text("<config/>", encoding="utf-8")
    _jar(tmp_path / "escenario.jar", main_class=EQASIM_MAIN)
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.has_config is True
    assert outputs.config_xml == str(tmp_path / "config.xml")
    assert outputs.jar == str(tmp_path / "escenario.jar")
    assert outputs.mainclass == EQASIM_MAIN
    assert outputs.jar_ambiguous is False
    assert outputs.jars == (str(tmp_path / "escenario.jar"),)


def test_detect_eqasim_ignora_jars_anidados_yml_y_txt(tmp_path):
    (tmp_path / "config.xml").write_text("<config/>", encoding="utf-8")
    nested = tmp_path / "sub"
    nested.mkdir()
    _jar(nested / "otro.jar")
    (tmp_path / "notas.txt").write_text("x", encoding="utf-8")
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.jars == ()
    assert outputs.jar == ""
    assert outputs.has_config is True


def test_detect_eqasim_varios_jars_prefiere_run(tmp_path):
    _jar(tmp_path / "auxiliar.jar")
    _jar(tmp_path / "ile_de_france_run.jar", main_class=EQASIM_MAIN)
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.jar_ambiguous is True
    assert outputs.jar == str(tmp_path / "ile_de_france_run.jar")
    assert outputs.mainclass == EQASIM_MAIN
    assert [os.path.basename(p) for p in outputs.jars] == [
        "auxiliar.jar", "ile_de_france_run.jar"]


def test_detect_eqasim_varios_jars_sin_run_elige_el_primero(tmp_path):
    _jar(tmp_path / "zeta.jar")
    _jar(tmp_path / "alfa.jar")
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.jar_ambiguous is True
    assert outputs.jar == str(tmp_path / "alfa.jar")


def test_detect_eqasim_sin_config_xml_es_fallo_previsto(tmp_path):
    _jar(tmp_path / "escenario_run.jar")
    outputs = tl.detect_eqasim_outputs(str(tmp_path))
    assert outputs.has_config is False
    assert outputs.has_jar is True
    message = tl.missing_eqasim_config_message(outputs)
    assert "config.xml" in message
    assert tl.norm_path(str(tmp_path)) in message


# -------------------------------------------------------------- manifiesto


def test_jar_main_class_une_lineas_de_continuacion(tmp_path):
    long_name = "org.eqasim.ile_de_france.RunScenario"
    jar = _jar(tmp_path / "largo.jar", main_class=long_name, folded=True)
    assert tl.jar_main_class(str(jar)) == long_name


def test_jar_main_class_sin_manifiesto_o_corrupto(tmp_path):
    bare = _jar(tmp_path / "sin-manifiesto.jar")
    assert tl.jar_main_class(str(bare)) == ""
    corrupt = tmp_path / "corrupto.jar"
    corrupt.write_text("no soy zip", encoding="utf-8")
    assert tl.jar_main_class(str(corrupt)) == ""
    assert tl.jar_main_class(str(tmp_path / "no-existe.jar")) == ""
    assert tl.jar_main_class("") == ""


def test_jar_main_class_detecta_ordenador_de_atributos(tmp_path):
    jar = tmp_path / "personalizado.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr(
            "META-INF/MANIFEST.MF",
            b"Manifest-Version: 1.0\nmain-class: mi.Runner\n\n")
    assert tl.jar_main_class(str(jar)) == "mi.Runner"


@pytest.mark.parametrize("error", [
    RuntimeError("file is encrypted, password required"),
    NotImplementedError("compression type 99"),
    zipfile.LargeZipFile("requires ZIP64"),
    EOFError("truncado"),
])
def test_jar_main_class_degrada_errores_de_archivo(monkeypatch, error):
    """ZIP cifrado/compresión rara/ZIP64: sin Main-Class, nunca excepción."""

    class _Archive:
        def __init__(self, *args, **kwargs):
            raise error

    fake = types.SimpleNamespace(
        ZipFile=_Archive, BadZipFile=zipfile.BadZipFile,
        LargeZipFile=zipfile.LargeZipFile)
    monkeypatch.setattr(tl, "zipfile", fake)
    assert tl.jar_main_class("cualquier.jar") == ""
