"""Hito 7: lógica pura del asistente de herramientas (sin Qt ni QGIS)."""

import os
import zipfile

from matsimkit import osm_import as oi

from qgis2matsim import toolchain_logic as tl
from qgis2matsim.run_logic import (DEFAULT_MAIN_CLASS, RunConfig,
                                   load_toolchain, save_toolchain)

MAIN = "org.matsim.core.controler.Controler"
ENTRY = "org/matsim/core/controler/Controler.class"


class FakeSettings:
    """Doble mínimo de `QgsSettings` (misma firma que el de `run_logic`)."""

    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        if value is None or type is None:
            return value
        return type(value)

    def setValue(self, key, value):
        self.values[key] = value


def _jar_with(tmp_path, entries, name="matsim.jar"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        for entry in entries:
            archive.writestr(entry, b"clase")
    return path


# ------------------------------------------------------- clase del runner


def test_runner_class_entry_traduce_puntos_y_barras():
    assert tl.runner_class_entry(MAIN) == ENTRY
    assert tl.runner_class_entry("org/matsim/core/controler/Controler") == ENTRY
    assert tl.runner_class_entry("a.b.Outer$Inner") == "a/b/Outer$Inner.class"
    assert tl.runner_class_entry("") == ""
    assert tl.runner_class_entry(None) == ""


def test_entries_contain_tolera_punto_barra():
    assert tl.entries_contain(["./" + ENTRY], ENTRY) is True
    assert tl.entries_contain([ENTRY], ENTRY) is True
    assert tl.entries_contain(["otra/Clase.class"], ENTRY) is False


# ------------------------------------------------- verificación estática


def test_check_jar_static_valido(tmp_path):
    jar = _jar_with(tmp_path, [ENTRY, "META-INF/MANIFEST.MF"])
    assert tl.check_jar_static(str(jar), MAIN) == ""


def test_check_jar_static_sin_clase_runner(tmp_path):
    jar = _jar_with(tmp_path, ["otra/Clase.class"])
    error = tl.check_jar_static(str(jar), MAIN)
    assert "no contiene la clase runner" in error
    assert ENTRY in error
    assert "mvn clean package" in error


def test_check_jar_static_no_es_zip(tmp_path):
    bogus = tmp_path / "bogus.jar"
    bogus.write_text("no soy un zip", encoding="utf-8")
    error = tl.check_jar_static(str(bogus), MAIN)
    assert "no es un JAR válido" in error
    assert "ZIP" in error


def test_check_jar_static_ruta_inexistente(tmp_path):
    error = tl.check_jar_static(str(tmp_path / "no-existe.jar"), MAIN)
    assert "no existe" in error
    assert tl.MATSIM_EXAMPLE_REPO in error


def test_check_jar_static_vacio_muestra_instrucciones_exactas():
    error = tl.check_jar_static("", MAIN)
    assert error.startswith("Selecciona el JAR del motor MATSim.")
    assert "Clona el repositorio " + tl.MATSIM_EXAMPLE_REPO in error
    assert "`mvn clean package`" in error
    assert "Usa el .jar generado en la raíz" in error


def test_check_jar_static_clase_runner_vacia(tmp_path):
    jar = _jar_with(tmp_path, [ENTRY])
    assert "clase runner" in tl.check_jar_static(str(jar), "  ").lower()


def test_instrucciones_incluyen_jar_tipico():
    assert tl.MATSIM_EXAMPLE_JAR_NAME == (
        "matsim-example-project-0.0.1-SNAPSHOT.jar")
    assert "matsim-example-project.git" in tl.MATSIM_JAR_INSTRUCTIONS
    assert tl.MATSIM_EXAMPLE_JAR_NAME in tl.MATSIM_JAR_INSTRUCTIONS


# ---------------------------------------------------- verificación en vivo


def test_jar_check_command_usa_cp_y_clase_runner_como_la_ejecucion():
    assert tl.jar_check_command(
        "C:/java.exe", "C:/matsim.jar", MAIN) == [
        "C:/java.exe", "-cp", "C:/matsim.jar", MAIN, "--help"]


def test_interpret_jar_check_exit_0_es_valido():
    ok, message = tl.interpret_jar_check(0, "Unrecognized option: --help")
    assert ok is True
    assert "verificado" in message.lower()
    assert "clase runner" in message


def test_interpret_jar_check_clase_runner_ausente_es_error():
    """Con -cp, el error de clase ausente SÍ es el campo «Clase runner»."""
    ok, message = tl.interpret_jar_check(
        1, "Error: Could not find or load main class org.matsim.Foo")
    assert ok is False
    assert "Clase runner" in message
    assert "matsim.jar" not in message


def test_interpret_jar_check_jar_inaccesible_es_error():
    ok, message = tl.interpret_jar_check(
        1, "Error: Unable to access jarfile C:/no-existe.jar")
    assert ok is False
    assert "pudo abrir" in message


def test_interpret_jar_check_exit_no_cero_sin_fallo_jvm_es_valido():
    """MATSim trata --help como ruta de config: exit 1 no invalida el JAR."""
    ok, message = tl.interpret_jar_check(
        1, "ERROR: config file --help not found")
    assert ok is True
    assert "código 1" in message
    assert "clase runner" in message


def test_interpret_jar_check_crash_es_invalido():
    """`QProcess.CrashExit` (exit status != NormalExit) nunca es válido."""
    ok, message = tl.interpret_jar_check(0, "", exit_status=1)
    assert ok is False
    assert "crash" in message.lower()
    assert "no se verificó" in message.lower()
    assert "verificado" not in message.lower()


def test_interpret_jar_check_linea_error_del_launcher_es_invalida():
    ok, message = tl.interpret_jar_check(
        1, "Error: no puedo arrancar con estas opciones")
    assert ok is False
    assert "launcher" in message.lower()
    assert "no se pudo cargar" in message.lower()


def test_interpret_jar_check_fallo_de_inicializacion_jvm_es_invalido():
    ok, message = tl.interpret_jar_check(
        1, "Error occurred during initialization of VM\n"
           "Could not reserve enough space for object heap")
    assert ok is False
    assert "memoria" in message.lower()


# ------------------------------------------------------------- persistencia


def test_toolchain_matsim_roundtrip_con_settings_falso():
    settings = FakeSettings()
    config = RunConfig(java="C:/java.exe", jar="C:/matsim.jar",
                       mainclass="mi.Runner", memory_gb=16)
    save_toolchain(settings, config)
    assert settings.values["QGIS2MATSim/matsim/java"] == "C:/java.exe"
    assert settings.values["QGIS2MATSim/matsim/jar"] == "C:/matsim.jar"
    assert load_toolchain(settings) == config


def test_toolchain_matsim_defaults():
    loaded = load_toolchain(FakeSettings())
    assert loaded.mainclass == DEFAULT_MAIN_CLASS
    assert loaded.java == "" and loaded.jar == ""


def test_pt2matsim_jar_usa_la_clave_existente(tmp_path):
    assert tl.KEY_OSM_JAR == "QGIS2MATSim/osm/pt2matsim_jar"
    jar = tmp_path / "pt2matsim.jar"
    settings = FakeSettings()
    saved = tl.save_pt2matsim_jar(settings, f"  {jar}  ")
    assert saved == tl.norm_path(str(jar))
    assert settings.values[tl.KEY_OSM_JAR] == tl.norm_path(str(jar))
    assert tl.stored_pt2matsim_jar(settings) == tl.norm_path(str(jar))
    assert tl.stored_pt2matsim_jar(FakeSettings()) == ""


def test_pt2matsim_java_usa_la_clave_existente():
    assert tl.KEY_OSM_JAVA == "QGIS2MATSim/osm/java"
    settings = FakeSettings({tl.KEY_OSM_JAVA: "  C:/java.exe  "})
    assert tl.stored_pt2matsim_java(settings) == "C:/java.exe"
    assert tl.stored_pt2matsim_java(FakeSettings()) == ""


def test_norm_path_expande_tilde(monkeypatch, tmp_path):
    monkeypatch.setattr(
        tl.os.path, "expanduser",
        lambda path: str(tmp_path / "jars") + path[1:]
        if path.startswith("~") else path)
    expected = os.path.normpath(str(tmp_path / "jars" / "x.jar"))
    assert tl.norm_path("~/x.jar") == expected


# ---------------------------------------------------------------- resumen


def test_toolchain_summary_muestra_estado_y_vacios():
    text = tl.toolchain_summary(RunConfig())
    assert "Java: " + tl.UNSET in text
    assert "JAR: " + tl.UNSET in text
    assert DEFAULT_MAIN_CLASS in text

    found = tl.toolchain_summary(RunConfig(
        java="C:/java.exe", jar="C:/matsim.jar", mainclass="mi.Runner",
        memory_gb=16))
    assert "C:/java.exe" in found
    assert "C:/matsim.jar" in found
    assert "mi.Runner" in found
    assert "16 GB" in found


# ------------------------------------------------------- mensajes del repo


def test_mensaje_pt2matsim_incluye_mvn_y_releases():
    text = oi.tool_missing_message("pt2matsim")
    assert "Clona https://github.com/matsim-org/pt2matsim.git" in text
    assert "`mvn clean package`" in text
    assert "El .jar está en target/" in text
    assert "shaded.jar" in text
    assert "https://github.com/matsim-org/pt2matsim/releases" in text


def test_mensaje_pt2matsim_alias_jar_es_el_mismo():
    assert oi.tool_missing_message("jar") == oi.tool_missing_message("pt2matsim")
