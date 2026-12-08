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


def test_mensaje_pt2matsim_incluye_mvn_y_repositorio_oficial():
    text = oi.tool_missing_message("pt2matsim")
    assert "Clona https://github.com/matsim-org/pt2matsim.git" in text
    assert "`mvn clean package`" in text
    assert "El .jar está en target/" in text
    assert "shaded.jar" in text
    assert ("https://repo.matsim.org/repository/matsim/org/matsim/"
            "pt2matsim/") in text
    assert "releases" not in text.lower()


def test_mensaje_pt2matsim_alias_jar_es_el_mismo():
    assert oi.tool_missing_message("jar") == oi.tool_missing_message("pt2matsim")


# ------------------------------------------------- SimWrapper (Hito 8)


def test_pip_install_command_usa_un_interprete_python_real():
    command = tl.pip_install_command()
    assert len(command) == 5
    assert os.path.basename(command[0]).lower().startswith("python")
    assert command[0] == tl.qgis_python_interpreter()
    assert command[1:] == ["-m", "pip", "install", "simwrapper"]


def test_qgis_python_interpreter_windows_resuelve_el_python_de_prefix(
        monkeypatch, tmp_path):
    prefix = tmp_path / "apps" / "Python312"
    prefix.mkdir(parents=True)
    python = prefix / "python.exe"
    python.write_text("", encoding="utf-8")
    launcher = tmp_path / "bin" / "qgis-ltr-bin.exe"

    monkeypatch.setattr(tl.os, "name", "nt")
    monkeypatch.setattr(tl.sys, "prefix", str(prefix))
    monkeypatch.setattr(tl.sys, "executable", str(launcher))

    assert tl.qgis_python_interpreter() == str(python)


def test_qgis_python_interpreter_windows_sin_python_cae_al_ejecutable(
        monkeypatch, tmp_path):
    launcher = tmp_path / "bin" / "qgis-ltr-bin.exe"

    monkeypatch.setattr(tl.os, "name", "nt")
    monkeypatch.setattr(tl.sys, "prefix", str(tmp_path / "vacio"))
    monkeypatch.setattr(tl.sys, "executable", str(launcher))

    assert tl.qgis_python_interpreter() == str(launcher)


def test_qgis_python_interpreter_posix_usa_el_ejecutable(monkeypatch):
    monkeypatch.setattr(tl.os, "name", "posix")
    monkeypatch.setattr(tl.sys, "executable", "/usr/bin/python3")
    assert tl.qgis_python_interpreter() == "/usr/bin/python3"


def test_simwrapper_available_invalida_caches_antes_de_find_spec(monkeypatch):
    calls = []
    monkeypatch.setattr(tl.importlib, "invalidate_caches",
                        lambda: calls.append("invalidate_caches"))
    monkeypatch.setattr(tl.importlib.util, "find_spec",
                        lambda name: calls.append(name) or object())

    assert tl.simwrapper_available() is True
    assert calls == ["invalidate_caches", "simwrapper"]


def test_simwrapper_available_falso_sin_modulo(monkeypatch):
    monkeypatch.setattr(tl.importlib.util, "find_spec", lambda name: None)
    assert tl.simwrapper_available() is False


def test_simwrapper_available_tolera_find_spec_que_falla(monkeypatch):
    def _boom(name):
        raise ImportError("padre roto")

    monkeypatch.setattr(tl.importlib.util, "find_spec", _boom)
    assert tl.simwrapper_available() is False


def test_simwrapper_version_lee_los_metadatos(monkeypatch):
    seen = []
    monkeypatch.setattr(tl.importlib.metadata, "version",
                        lambda name: seen.append(name) or "0.7.2")

    assert tl.simwrapper_version() == "0.7.2"
    assert seen == ["simwrapper"]


def test_simwrapper_version_vacia_sin_metadatos(monkeypatch):
    def _missing(name):
        raise tl.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(tl.importlib.metadata, "version", _missing)
    assert tl.simwrapper_version() == ""


def test_simwrapper_version_vacia_con_metadatos_corruptos(monkeypatch):
    def _corrupt(name):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "METADATA corrupto")

    monkeypatch.setattr(tl.importlib.metadata, "version", _corrupt)
    assert tl.simwrapper_version() == ""

    def _denied(name):
        raise OSError("METADATA ilegible")

    monkeypatch.setattr(tl.importlib.metadata, "version", _denied)
    assert tl.simwrapper_version() == ""


def test_simwrapper_instalado_a_medias_no_reporta_version(monkeypatch):
    """find_spec lo ve, pero los metadatos faltan: «Instalado» y ya está."""
    monkeypatch.setattr(tl.importlib.util, "find_spec", lambda name: object())

    def _missing(name):
        raise tl.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(tl.importlib.metadata, "version", _missing)
    assert tl.simwrapper_available() is True
    assert tl.simwrapper_state(True, tl.simwrapper_version()) == "Instalado"


def test_simwrapper_state_instalado_y_ausente():
    assert tl.simwrapper_state(False) == tl.SIMWRAPPER_NOT_INSTALLED
    assert tl.simwrapper_state(True) == "Instalado"
    assert tl.simwrapper_state(True, "0.7.2") == "Instalado (versión 0.7.2)"


def test_nota_simwrapper_aclara_que_es_para_uso_externo():
    assert "uso externo" in tl.SIMWRAPPER_EXTERNAL_NOTE
    assert "servidor HTTP" in tl.SIMWRAPPER_EXTERNAL_NOTE


def test_interpret_pip_result_exito():
    ok, message = tl.interpret_pip_result(
        0, "Successfully installed simwrapper-0.7.2", 0)
    assert ok is True
    assert "correctamente" in message


def test_interpret_pip_result_exit_no_cero_sin_pista():
    ok, message = tl.interpret_pip_result(1, "ERROR: algo inesperado", 0)
    assert ok is False
    assert "falló" in message.lower()
    assert "--user" not in message


def test_interpret_pip_result_sin_red():
    ok, message = tl.interpret_pip_result(
        1,
        "ERROR: Could not find a version that satisfies the requirement "
        "simwrapper\nERROR: No matching distribution found for simwrapper", 0)
    assert ok is False
    assert "PyPI" in message
    assert "--user" not in message


def test_interpret_pip_result_permisos_sugiere_user():
    ok, message = tl.interpret_pip_result(
        1,
        "ERROR: Could not install packages due to an EnvironmentError: "
        "[Errno 13] Permission denied: 'C:/QGIS/python/site-packages'", 0)
    assert ok is False
    assert "--user" in message


def test_interpret_pip_result_crash_es_invalido():
    ok, message = tl.interpret_pip_result(0, "Traceback…", tl.EXIT_CRASH)
    assert ok is False
    assert "crash" in message


def test_interpret_pip_result_timeout_no_es_un_fallo_real():
    ok, message = tl.interpret_pip_result(
        tl.EXIT_TIMEOUT, "", tl.EXIT_TIMEOUT)
    assert ok is False
    assert "Tiempo de espera agotado" in message
    assert "No es un fallo" in message


def test_interpret_pip_result_exito_pese_a_salida_ruidosa():
    ok, message = tl.interpret_pip_result(
        0, "Collecting simwrapper\nSuccessfully installed simwrapper", 0)
    assert ok is True
    assert "código 0" in message


# --------------------------------------------- matsimkit (arranque Hito 12)


def test_matsimkit_paquete_y_specs_sin_pyproj():
    assert tl.MATSIMKIT_PACKAGE == "matsimkit"
    # `>=0.2.3`: primera versión con `crs.set_backend` y con la URL oficial
# del JAR de pt2matsim en el núcleo (registro osr
    # del plugin); una 0.2.0 instalada dejaría el fix del doble PROJ inerte.
    assert tl.MATSIMKIT_INSTALL_SPECS == ("matsimkit>=0.2.3", "lxml",
                                          "zstandard")
    assert "pyproj" not in tl.MATSIMKIT_INSTALL_SPECS
    assert tl.MATSIMKIT_INSTALL_TEXT == "matsimkit>=0.2.3 lxml zstandard"


def test_nota_matsimkit_aclara_carga_reinicio_y_sin_pyproj():
    assert "no puede cargarse" in tl.MATSIMKIT_NOTE
    assert "REINICIA QGIS" in tl.MATSIMKIT_NOTE
    assert "pyproj" in tl.MATSIMKIT_NOTE
    assert "PROJ" in tl.MATSIMKIT_NOTE


def test_pip_install_command_matsimkit_usa_el_pip_de_qgis(monkeypatch):
    monkeypatch.setattr(tl, "qgis_python_interpreter",
                        lambda: "C:/QGIS/python.exe")
    assert tl.pip_install_command(tl.MATSIMKIT_INSTALL_SPECS) == [
        "C:/QGIS/python.exe", "-m", "pip", "install",
        "matsimkit>=0.2.3", "lxml", "zstandard"]


def test_pip_install_command_sin_argumento_sigue_siendo_simwrapper():
    assert tl.pip_install_command()[1:] == [
        "-m", "pip", "install", "simwrapper"]


def test_package_state_personaliza_el_texto_ausente():
    assert tl.package_state(False, not_installed_text="falta") == "falta"
    assert tl.package_state(True, "1.2") == "Instalado (versión 1.2)"
    assert tl.package_state(True) == "Instalado"


def test_matsimkit_available_usa_find_spec_del_paquete(monkeypatch):
    calls = []
    monkeypatch.setattr(tl.importlib, "invalidate_caches",
                        lambda: calls.append("invalidate_caches"))
    monkeypatch.setattr(tl.importlib.util, "find_spec",
                        lambda name: calls.append(name) or object())

    assert tl.matsimkit_available() is True
    assert calls == ["invalidate_caches", "matsimkit"]


def test_matsimkit_available_ausente_y_find_spec_roto(monkeypatch):
    monkeypatch.setattr(tl.importlib.util, "find_spec", lambda name: None)
    assert tl.matsimkit_available() is False

    def _boom(name):
        raise ValueError("módulo padre inexistente")

    monkeypatch.setattr(tl.importlib.util, "find_spec", _boom)
    assert tl.matsimkit_available() is False


def test_matsimkit_version_y_estado(monkeypatch):
    seen = []
    monkeypatch.setattr(tl.importlib.metadata, "version",
                        lambda name: seen.append(name) or "0.9.0")

    assert tl.matsimkit_version() == "0.9.0"
    assert seen == ["matsimkit"]
    assert tl.matsimkit_state(True, "0.9.0") == "Instalado (versión 0.9.0)"
    assert tl.matsimkit_state(True) == "Instalado"
    assert tl.matsimkit_state(False) == tl.MATSIMKIT_NOT_INSTALLED


def test_matsimkit_version_vacia_sin_metadatos(monkeypatch):
    def _missing(name):
        raise tl.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(tl.importlib.metadata, "version", _missing)
    assert tl.matsimkit_version() == ""


def test_osmnx_available_usa_find_spec_del_paquete(monkeypatch):
    calls = []
    monkeypatch.setattr(tl.importlib, "invalidate_caches",
                        lambda: calls.append("invalidate_caches"))
    monkeypatch.setattr(tl.importlib.util, "find_spec",
                        lambda name: calls.append(name) or object())

    assert tl.osmnx_available() is True
    assert calls == ["invalidate_caches", "osmnx"]


def test_osmnx_available_ausente_y_find_spec_roto(monkeypatch):
    monkeypatch.setattr(tl.importlib.util, "find_spec", lambda name: None)
    assert tl.osmnx_available() is False

    def _boom(name):
        raise ValueError("módulo padre inexistente")

    monkeypatch.setattr(tl.importlib.util, "find_spec", _boom)
    assert tl.osmnx_available() is False


def test_osmnx_version_y_estado(monkeypatch):
    seen = []
    monkeypatch.setattr(tl.importlib.metadata, "version",
                        lambda name: seen.append(name) or "2.0.0")

    assert tl.osmnx_version() == "2.0.0"
    assert seen == ["osmnx"]
    assert tl.osmnx_state(True, "2.0.0") == "Instalado (versión 2.0.0)"
    assert tl.osmnx_state(True) == "Instalado"
    assert tl.osmnx_state(False) == tl.OSMNX_NOT_INSTALLED


def test_constantes_osmnx_documentan_la_descarga():
    assert tl.OSMNX_PACKAGE == "osmnx"
    assert "lugar" in tl.OSMNX_NOTE
    assert "extensión del mapa" in tl.OSMNX_NOTE
    assert "polígono" in tl.OSMNX_NOTE
    assert "Python de QGIS" in tl.OSMNX_NOTE
    assert "geopandas" in tl.OSMNX_NOTE and "shapely" in tl.OSMNX_NOTE
    assert "descarga grande" in tl.OSMNX_NOTE


def test_interpret_pip_result_matsimkit_timeout():
    ok, message = tl.interpret_pip_result(
        tl.EXIT_TIMEOUT, "", tl.EXIT_TIMEOUT, package_label="matsimkit",
        manual_spec=tl.MATSIMKIT_INSTALL_TEXT)
    assert ok is False
    assert "pip install matsimkit>=0.2.3 lxml zstandard" in message


def test_interpret_pip_result_timeout_sin_manual_spec_usa_el_label():
    ok, message = tl.interpret_pip_result(
        tl.EXIT_TIMEOUT, "", tl.EXIT_TIMEOUT, package_label="SimWrapper")
    assert ok is False
    assert "pip install simwrapper" in message


def test_interpret_pip_result_matsimkit_crash_menciona_el_paquete():
    ok, message = tl.interpret_pip_result(
        0, "", tl.EXIT_CRASH, package_label="matsimkit")
    assert ok is False
    assert "matsimkit quedara instalado" in message


def test_interpret_pip_result_matsimkit_permisos():
    ok, message = tl.interpret_pip_result(
        1, "ERROR: Permission denied", 0, package_label="matsimkit",
        manual_spec=tl.MATSIMKIT_INSTALL_TEXT)
    assert ok is False
    assert "La instalación de matsimkit falló" in message
    assert "--user matsimkit>=0.2.3 lxml zstandard" in message


def test_interpret_pip_result_matsimkit_sin_red():
    ok, message = tl.interpret_pip_result(
        1, "ERROR: No matching distribution found", 0,
        package_label="matsimkit")
    assert ok is False
    assert "La instalación de matsimkit falló" in message
    assert "PyPI" in message


def test_interpret_pip_result_matsimkit_exito():
    ok, message = tl.interpret_pip_result(
        0, "Successfully installed matsimkit", 0, package_label="matsimkit")
    assert ok is True
    assert "correctamente" in message


def test_simwrapper_state_y_comando_no_cambiaron(monkeypatch):
    monkeypatch.setattr(tl, "qgis_python_interpreter", lambda: "python")
    assert tl.simwrapper_state(False) == tl.SIMWRAPPER_NOT_INSTALLED
    assert tl.simwrapper_state(True, "0.7.2") == "Instalado (versión 0.7.2)"
    assert tl.pip_install_command() == [
        "python", "-m", "pip", "install", "simwrapper"]


# ------------------------------------------------ netconvert vía pip (Hito 13)


def test_key_osm_netconvert_es_la_misma_clave_que_el_dialogo():
    assert tl.KEY_OSM_NETCONVERT == "QGIS2MATSim/osm/netconvert"


def test_netconvert_not_found_existe_y_menciona_la_via_pip():
    assert tl.NETCONVERT_NOT_FOUND
    assert "netconvert" in tl.NETCONVERT_NOT_FOUND
    assert "eclipse-sumo" in tl.NETCONVERT_NOT_FOUND


def test_nota_sumo_explica_la_ruta_guardada_y_sin_reinicio():
    assert tl.SUMO_PACKAGE == "eclipse-sumo"
    assert "netconvert" in tl.SUMO_NOTE
    assert "«Importar red desde OSM…»" in tl.SUMO_NOTE
    assert "No hace falta reiniciar QGIS" in tl.SUMO_NOTE


def test_tool_missing_message_netconvert_menciona_eclipse_sumo():
    text = oi.tool_missing_message("netconvert")
    assert "eclipse-sumo" in text
    assert "Instalar SUMO" in text


# ------------------------------------- resolución de uv (Hito 15.4)


def _uv_file(directory):
    """Crea un ejecutable `uv` real en `directory` y devuelve su ruta."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("uv.exe" if os.name == "nt" else "uv")
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o755)
    return path


def test_find_uv_explicito_valido_y_ruta_inexistente_sin_fallback(tmp_path):
    exe = _uv_file(tmp_path / "tools")
    assert tl.find_uv(str(exe), {"PATH": ""}) == tl.norm_path(str(exe))

    # Una ruta explícita inválida NO cae al uv del PATH (mismo contrato que
    # find_netconvert): el error debe nombrar la ruta configurada.
    bindir = tmp_path / "bin"
    _uv_file(bindir)
    env = {"PATH": str(bindir)}
    assert tl.find_uv(str(tmp_path / "nope" / "uv.exe"), env) is None


def test_find_uv_desde_el_path(tmp_path):
    exe = _uv_file(tmp_path / "bin")
    found = tl.find_uv(None, {"PATH": str(tmp_path / "bin")})
    assert found is not None
    # `shutil.which` puede devolver la extensión con la caja de PATHEXT.
    assert os.path.normcase(found) == os.path.normcase(str(exe))
    assert os.path.isfile(found)


def test_find_uv_usa_las_rutas_tipicas_y_prefiere_el_instalador(tmp_path):
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    official = _uv_file(home / ".local" / "bin")
    _uv_file(appdata / "uv" / "bin")
    env = {"PATH": "", "USERPROFILE": str(home), "APPDATA": str(appdata)}
    assert tl.find_uv(None, env) == tl.norm_path(str(official))

    official.unlink()
    result = tl.find_uv(None, env)
    if os.name == "nt":
        assert result == tl.norm_path(
            str(appdata / "uv" / "bin" / "uv.exe"))
    else:
        assert result is None


def test_find_uv_ausente_devuelve_none(tmp_path, monkeypatch):
    # Hermetismo: la máquina puede tener uv en el Scripts del intérprete
    # (pip install uv); sin rutas típicas no hay nada que encontrar.
    monkeypatch.setattr(tl, "uv_search_dirs", lambda env=None: [])
    env = {"PATH": "", "USERPROFILE": str(tmp_path / "vacio"),
           "APPDATA": str(tmp_path / "vacio")}
    assert tl.find_uv(None, env) is None
    assert tl.find_uv("", env) is None


def test_uv_search_dirs_ordena_instalador_appdata_cargo(tmp_path):
    env = {"USERPROFILE": str(tmp_path / "home"),
           "APPDATA": str(tmp_path / "appdata")}
    dirs = tl.uv_search_dirs(env)
    assert dirs[0] == os.path.join(str(tmp_path / "home"), ".local", "bin")
    assert dirs[-1] == os.path.join(str(tmp_path / "home"), ".cargo", "bin")
    # Sin duplicados: en POSIX el user-scripts de sysconfig es ~/.local/bin,
    # la MISMA carpeta que la del instalador oficial.
    norms = [os.path.normcase(os.path.normpath(d)) for d in dirs]
    assert len(norms) == len(set(norms))
    if os.name == "nt":
        assert dirs[1] == os.path.join(str(tmp_path / "appdata"), "uv", "bin")


def test_uv_search_dirs_sin_home_no_consulta_el_real():
    """Hermetismo: env inyectado no resuelve rutas de la máquina real.

    Los Scripts de sysconfig solo se consultan con ``env=None`` (producción);
    con env inyectado solo aparecen carpetas derivables del propio env.
    """
    assert tl.uv_search_dirs({}) == []


def test_resolve_eqasim_argv_sustituye_uv_por_su_ruta(tmp_path):
    exe = _uv_file(tmp_path / ".local" / "bin")
    env = {"PATH": "", "USERPROFILE": str(tmp_path), "APPDATA": ""}
    argv, error = tl.resolve_eqasim_argv(
        ["uv", "run", "-m", "synpp"], None, env)
    assert error == ""
    assert argv == [tl.norm_path(str(exe)), "run", "-m", "synpp"]


def test_resolve_eqasim_argv_conserva_una_ruta_absoluta_existente(tmp_path):
    exe = _uv_file(tmp_path / "tools")
    argv = [str(exe), "run"]
    assert tl.resolve_eqasim_argv(argv, None, {"PATH": ""}) == (argv, "")


def test_resolve_eqasim_argv_comando_ajeno_no_se_toca():
    argv = ["python", "-m", "synpp", "config.yml"]
    assert tl.resolve_eqasim_argv(argv, None, {"PATH": ""}) == (argv, "")
    assert tl.resolve_eqasim_argv([], None, {"PATH": ""}) == ([], "")


def test_resolve_eqasim_argv_sin_uv_falla_accionable(tmp_path, monkeypatch):
    # Hermetismo: la máquina puede tener uv en el Scripts del intérprete.
    monkeypatch.setattr(tl, "uv_search_dirs", lambda env=None: [])
    env = {"PATH": "", "USERPROFILE": str(tmp_path), "APPDATA": str(tmp_path)}
    argv, error = tl.resolve_eqasim_argv(["uv", "run"], None, env)
    assert argv == ["uv", "run"]
    assert "uv" in error
    assert "Configurar herramientas" in error
    assert "astral" in error.lower()
    assert "PATH" in error


def test_resolve_eqasim_argv_ruta_configurada_inexistente_la_nombra(tmp_path):
    missing = tmp_path / "tools" / "uv.exe"
    argv, error = tl.resolve_eqasim_argv(
        ["uv", "run"], str(missing), {"PATH": ""})
    assert argv == ["uv", "run"]
    assert "no existe" in error
    assert tl.norm_path(str(missing)) in error
    # Mensaje DEDICADO: pedir reconfigurar a quien ya lo hizo es contradictorio.
    assert "Corrígela o bórrala" in error
    assert "Instálalo" not in error


def test_resolve_eqasim_argv_ruta_absoluta_inexistente_en_el_comando(tmp_path):
    """Una ruta absoluta DENTRO del comando no se sustituye en silencio."""
    missing = str(tmp_path / "tools" / "uv.exe")
    argv, error = tl.resolve_eqasim_argv([missing, "run"], None,
                                         {"PATH": ""})
    assert argv == [missing, "run"]
    assert "no existe" in error
    assert missing in error
    # En Windows una ruta sin .exe pero existente se respeta (QProcess añade
    # la extensión al lanzar).
    if os.name == "nt":
        plain = str(tmp_path / "tools" / "uv")
        os.makedirs(tmp_path / "tools", exist_ok=True)
        (tmp_path / "tools" / "uv").write_bytes(b"")
        argv, error = tl.resolve_eqasim_argv([plain, "run"], None,
                                             {"PATH": ""})
        assert argv == [plain, "run"]
        assert error == ""


def test_stored_y_save_eqasim_uv_roundtrip(tmp_path):
    settings = FakeSettings()
    assert tl.stored_eqasim_uv(settings) == ""
    assert tl.KEY_EQASIM_UV == "QGIS2MATSim/eqasim/uv"

    exe = tmp_path / "tools" / "uv.exe"
    saved = tl.save_eqasim_uv(settings, f"  {exe}  ")
    assert saved == tl.norm_path(str(exe))
    assert settings.values[tl.KEY_EQASIM_UV] == saved
    assert tl.stored_eqasim_uv(settings) == saved

    # Vacío es válido (resolver por PATH/rutas típicas) y solo toca su clave.
    assert tl.save_eqasim_uv(settings, "   ") == ""
    assert tl.stored_eqasim_uv(settings) == ""
    assert tl.KEY_EQASIM_DIR not in settings.values
    assert tl.KEY_EQASIM_COMMAND not in settings.values


def test_keys_to_strip_son_las_del_entorno_heredado():
    assert tl.PYTHON_ENV_KEYS_TO_STRIP == ("PYTHONHOME", "PYTHONPATH")
