"""Pruebas de `run_logic` (F3.0/F3.1), sin QGIS ni Qt.

Cubren la construcción/validación de la línea de comandos del Controler (config
como argumento POSICIONAL, salida ABSOLUTA obligatoria e inyectada en el
config, formato de `-Xmx`, orden de argv y quoting de rutas con espacios), la
inyección de `outputDirectory` en una copia temporal (param existente, param
añadido, módulo creado con el nombre moderno `controller`, original intacto,
verificación con `ConfigDoc`, config corrupto y limpieza de temporales,
`<parameterset>` intacto, comentario de cabecera, Latin-1/CRLF y duplicados de
`controler`), los fixes de compatibilidad de MATSim ≥2025 (renombrado/fusión
`controler`→`controller` y deduplicación de modos teleportados frente a
`networkModes`), la persistencia de settings
con un doble de `QgsSettings`, la lectura de `java -version`, la clasificación
del final de la ejecución (`classify_run_end`) y la estrategia real de kill:
árbol en Windows (padre + nieto `python -c "time.sleep"`) y SIGKILL del proceso
directo en POSIX.
"""

import gzip
import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

# `run_logic` importa el mensaje de dependencia de `import_logic` y, en
# `inject_output_dir`, la API de matsimkit (`src/`): ambos directorios tienen
# que estar en `sys.path` antes de cargarlo como módulo suelto.
for _path in (REPO / "src", PLUGIN_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_run_logic", PLUGIN_DIR / "run_logic.py")
run_logic = importlib.util.module_from_spec(_SPEC)
# `@dataclass` resuelve el módulo en `sys.modules`: hay que registrarlo antes
# de ejecutarlo cuando se carga con importlib (patrón ya usado en otros tests).
sys.modules[_SPEC.name] = run_logic
_SPEC.loader.exec_module(run_logic)

RunConfig = run_logic.RunConfig
RunConfigError = run_logic.RunConfigError
build_command = run_logic.build_command
validate_run_inputs = run_logic.validate_run_inputs
validate_toolchain = run_logic.validate_toolchain


def _fake_java(path):
    """`java.exe` falso que también es ejecutable en POSIX.

    En Windows cualquier archivo vale como ejecutable; en Linux el
    `validate_toolchain` real exige el bit +x, así que el fixture lo pone.
    """
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o755)
    return path


class FakeSettings:
    """Doble mínimo de `QgsSettings` para probar la persistencia sin QGIS."""

    def __init__(self, values=None):
        self.values = dict(values or {})

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        if value is None or type is None:
            return value
        return type(value)

    def setValue(self, key, value):
        self.values[key] = value


@pytest.fixture
def paths(tmp_path):
    """Java/JAR/config.xml reales en rutas temporales."""
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    config = tmp_path / "config.xml"
    config.write_text("<config/>", encoding="utf-8")
    return {
        "java": str(java),
        "jar": str(jar),
        "config": str(config),
        "output": str(tmp_path / "out"),
        "root": tmp_path,
    }


# ----------------------------------------------------------- build_command


def test_build_command_orden_args_y_xmx(paths):
    command = build_command(paths["java"], paths["jar"],
                            "org.matsim.core.controler.Controler", 12,
                            paths["config"], paths["output"])

    expected = [
        os.path.abspath(paths["java"]),
        "-Xmx12g",
        "-cp",
        os.path.abspath(paths["jar"]),
        "org.matsim.core.controler.Controler",
        os.path.abspath(paths["config"]),
    ]
    assert command == expected
    # El Controler toma el config posicional: ni --config ni --output.
    assert "--config" not in command
    assert "--output" not in command
    assert command[-1] == os.path.abspath(paths["config"])


def test_build_command_rechaza_salida_relativa(paths):
    with pytest.raises(RunConfigError, match="ABSOLUTA"):
        build_command(paths["java"], paths["jar"], "Main", 8,
                      paths["config"], "salida_relativa")

    with pytest.raises(RunConfigError, match="directorio de salida"):
        build_command(paths["java"], paths["jar"], "Main", 8,
                      paths["config"], "")


def test_build_command_rechaza_no_existentes(paths):
    missing = str(Path(paths["root"]) / "no-existe.jar")
    with pytest.raises(RunConfigError, match="JAR del motor no existe"):
        build_command(paths["java"], missing, "Main", 8,
                      paths["config"], paths["output"])

    with pytest.raises(RunConfigError, match="ejecutable de Java no existe"):
        build_command(str(Path(paths["root"]) / "no-java.exe"), paths["jar"],
                      "Main", 8, paths["config"], paths["output"])

    with pytest.raises(RunConfigError, match="config.xml no existe"):
        build_command(paths["java"], paths["jar"], "Main", 8,
                      str(Path(paths["root"]) / "no-config.xml"),
                      paths["output"])


def test_build_command_valida_memoria(paths):
    for bad in (0, -2, "ocho", 2.5):
        with pytest.raises(RunConfigError, match="memoria"):
            build_command(paths["java"], paths["jar"], "Main", bad,
                          paths["config"], paths["output"])

    command = build_command(paths["java"], paths["jar"], "Main", 1,
                            paths["config"], paths["output"])
    assert command[1] == "-Xmx1g"


def test_build_command_rechaza_mainclass_vacia(paths):
    with pytest.raises(RunConfigError, match="clase runner"):
        build_command(paths["java"], paths["jar"], "   ", 8,
                      paths["config"], paths["output"])


def test_build_command_normaliza_entradas_relativas(paths, monkeypatch):
    monkeypatch.chdir(paths["root"])
    command = build_command("java.exe", "matsim.jar", "Main", 8,
                            "config.xml", paths["output"])
    for index in (0, 3, 5):
        assert os.path.isabs(command[index])
    assert command[5] == os.path.abspath("config.xml")


def test_build_command_rutas_con_espacios(tmp_path):
    """Rutas con espacios: el argv se pasa como lista (sin shell) y el config
    va como último argumento posicional; solo el TEXTO del log lleva comillas."""
    root = tmp_path / "qgis2matsim run logic"
    root.mkdir()
    java = _fake_java(root / "mi java.exe")
    jar = root / "mi matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    config = root / "mi config.xml"
    config.write_text("<config/>", encoding="utf-8")
    output = root / "mi salida"

    command = build_command(str(java), str(jar), "mi.Runner", 8,
                            str(config), str(output))
    assert command[0].endswith("mi java.exe")
    assert command[3].endswith("mi matsim.jar")
    assert command[-1].endswith("mi config.xml")
    assert "--config" not in command and "--output" not in command

    text = run_logic.format_command(command)
    assert "mi config.xml" in text
    assert ('"' in text) if os.name == "nt" else ("'" in text)


def test_run_config_valida_y_construye(paths):
    config = RunConfig(java=paths["java"], jar=paths["jar"], mainclass="Main",
                       memory_gb=4, config=paths["config"],
                       output=paths["output"])
    assert config.validate() == ""
    assert config.build_command()[1] == "-Xmx4g"
    assert config.toolchain_error() == ""

    broken = RunConfig(java=paths["java"], jar=paths["jar"], mainclass="Main",
                       memory_gb=4, config=paths["config"],
                       output="relativa")
    assert "ABSOLUTA" in broken.validate()


def test_validate_run_inputs_mensajes(paths):
    assert validate_run_inputs(paths["java"], paths["jar"], "Main", 8,
                               paths["config"], paths["output"]) == ""
    assert "config.xml" in validate_run_inputs(
        paths["java"], paths["jar"], "Main", 8, "", paths["output"])
    assert "ABSOLUTA" in validate_run_inputs(
        paths["java"], paths["jar"], "Main", 8, paths["config"], ".")


def test_validate_run_inputs_rechaza_config_no_xml(paths, tmp_path):
    """Apuntar el campo del dock a export.json (error real de la prueba
    manual) se rechaza ANTES de lanzar, no con un traceback de MATSim."""
    no_xml = tmp_path / "export.json"
    no_xml.write_text('{"crs": 32720}', encoding="utf-8")
    error = validate_run_inputs(paths["java"], paths["jar"], "Main", 8,
                                str(no_xml), paths["output"])
    assert "no parece XML" in error and str(no_xml) in error
    # El sniff mira el CONTENIDO: un .xml que empieza por '<' pasa aunque
    # la extensión no sea .xml; un .json renombrado a .xml no engaña.
    renombrado = tmp_path / "config.xml"
    renombrado.write_text('{"no": "xml"}', encoding="utf-8")
    assert "no parece XML" in validate_run_inputs(
        paths["java"], paths["jar"], "Main", 8, str(renombrado),
        paths["output"])


def test_validate_run_inputs_rechaza_rooted_sin_unidad():
    """Windows: `\\out` es `isabs` pero depende del cwd de QGIS; se rechaza."""
    if os.name != "nt":
        pytest.skip("rutas 'rooted' sin unidad: semántica de Windows")
    for rooted in ("\\out", "/out"):
        error = run_logic.output_error(rooted)
        assert "unidad" in error, (rooted, error)
    # Con unidad (absoluta de verdad) y UNC se aceptan.
    assert run_logic.output_error("C:\\out") == ""
    assert run_logic.output_error("\\\\servidor\\share\\out") == ""


def test_validate_toolchain_defaults_y_errores(paths):
    assert validate_toolchain(paths["java"], paths["jar"], "Main", 8) == ""
    assert "memoria" in validate_toolchain(paths["java"], paths["jar"],
                                           "Main", 0)
    assert "runner" in validate_toolchain(paths["java"], paths["jar"], "", 8)
    assert "Java" in validate_toolchain("", paths["jar"], "Main", 8)


# ------------------------------------------------------- inject_output_dir


CONFIG_HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\n'
)


def _write_config(directory, body):
    """config.xml con DOCTYPE real sobre un cuerpo XML dado."""
    path = Path(directory) / "config.xml"
    path.write_text(CONFIG_HEAD + body, encoding="utf-8")
    return path


def _config_doc(path):
    """Relee el config con la API real de matsimkit (`ConfigDoc.param`)."""
    from matsimkit.io.xmlmini import parse_file
    from matsimkit.model import ConfigDoc, FileInfo, sha256_file

    path = str(path)
    tree = parse_file(path)
    info = FileInfo(
        path=path, name=os.path.basename(path), format="config", kind=None,
        schema_version=tree.schema_version(), sha256=sha256_file(path),
        size=os.path.getsize(path))
    return ConfigDoc(tree, info)


def test_inject_output_dir_sustituye_param_existente(tmp_path):
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="global">\n'
        '    <param name="numberOfThreads" value="2"/>\n'
        '  </module>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "salida")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        assert Path(patched).parent == tmp_path
        assert Path(patched).name.startswith(run_logic.TEMP_CONFIG_PREFIX)
        assert Path(patched).name.endswith(run_logic.TEMP_CONFIG_SUFFIX)
        text = Path(patched).read_text(encoding="utf-8")
        assert "/viejo" not in text
        assert text.count('name="outputDirectory"') == 1
        assert "<!DOCTYPE config" in text  # el round-trip conserva el DTD
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_anade_param_a_modulo_sin_param(tmp_path):
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="firstIteration" value="0"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        doc = _config_doc(patched)
        assert doc.param("controller", "outputDirectory") == output
        # El param previo se conserva y el módulo no se duplica.
        assert doc.param("controller", "firstIteration") == "0"
        text = Path(patched).read_text(encoding="utf-8")
        assert text.count('name="controller"') == 1
        assert 'name="outputDirectory"' in text
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_crea_el_modulo_controller(tmp_path):
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="global">\n'
        '    <param name="numberOfThreads" value="2"/>\n'
        '  </module>\n'
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        assert "creado" in message
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
        from matsimkit.io.xmlmini import parse_file

        tree = parse_file(patched)
        modules = [m.get("name") for m in tree.root_elem.find_all("module")]
        assert modules == ["global", "network", "controller"]
        assert tree.doctype_sysid.endswith("config_v2.dtd")
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_no_toca_el_original(tmp_path):
    """R0 de facto: la copia difiere, el original queda byte-idéntico."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="C:\\viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "nueva salida")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        assert Path(patched).read_bytes() != original
        assert "C:\\viejo" not in Path(patched).read_text(encoding="utf-8")
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_verifica_con_configdoc_y_borra_si_falla(
        tmp_path, monkeypatch):
    """Si `ConfigDoc.param` no devuelve el valor esperado, no hay ruta ni temp."""
    import matsimkit.model as model

    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    monkeypatch.setattr(
        model.ConfigDoc, "param", lambda self, module, name: "/otro")

    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is False
    assert patched is None
    assert "verificación" in message.lower()
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_inject_output_dir_config_corrupto(tmp_path):
    config = tmp_path / "roto.xml"
    config.write_text("<config><module name='controler'>", encoding="utf-8")
    original = config.read_bytes()

    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is False
    assert patched is None
    assert "parseable" in message
    # No queda ningún temporal tras un fallo de parseo.
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_inject_output_dir_usa_work_dir_y_nombres_unicos(tmp_path):
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    work = tmp_path / "trabajo"
    work.mkdir()
    output = str(tmp_path / "out")

    first = run_logic.inject_output_dir(str(config), output, str(work))
    second = run_logic.inject_output_dir(str(config), output, str(work))
    assert first[0] is True, first[1]
    assert second[0] is True, second[1]
    try:
        assert Path(first[2]).parent == work
        assert Path(second[2]).parent == work
        assert first[2] != second[2]
        assert _config_doc(first[2]).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(first[2])
        os.remove(second[2])


def test_inject_output_dir_rechaza_work_dir_inexistente(tmp_path):
    config = _write_config(tmp_path, '<config>\n</config>\n')
    original = config.read_bytes()

    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"), str(tmp_path / "no-existe"))
    assert ok is False
    assert patched is None
    assert "no existe" in message
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_inject_output_dir_rechaza_xml_que_no_es_config(tmp_path):
    """Un network.xml no se parchea: MATSim no podría leerlo como config."""
    config = tmp_path / "network.xml"
    config.write_text('<network name="x">\n</network>\n', encoding="utf-8")
    original = config.read_bytes()

    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is False
    assert patched is None
    assert "no es un config de MATSim" in message and "<network>" in message
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_inject_output_dir_controler_duplicado_error_claro(tmp_path):
    """Dos módulos `controler`: error accionable, sin temporal ni tocar el original."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/uno"/>\n'
        '  </module>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/dos"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()

    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is False
    assert patched is None
    # El mensaje nombra el problema real, no «la verificación falló».
    assert "2 módulos 'controler'" in message
    assert "deja uno solo" in message
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_inject_output_dir_conserva_parameterset_de_los_modulos(tmp_path):
    """Un `<parameterset>` dentro de un módulo sobrevive y el param se añade."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="routing">\n'
        '    <parameterset type="teleportation">\n'
        '      <param name="beelineDistanceFactor" value="1.5"/>\n'
        '    </parameterset>\n'
        '    <parameterset type="speedy">\n'
        '      <param name="mode" value="car"/>\n'
        '    </parameterset>\n'
        '  </module>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        text = Path(patched).read_text(encoding="utf-8")
        assert text.count("<parameterset") == 2
        assert 'type="teleportation"' in text
        assert 'name="beelineDistanceFactor" value="1.5"' in text
        assert 'type="speedy"' in text
        from matsimkit.io.xmlmini import parse_file

        tree = parse_file(patched)
        routing = next(m for m in tree.root_elem.find_all("module")
                       if m.get("name") == "routing")
        sets = list(routing.find_all("parameterset"))
        assert [s.get("type") for s in sets] == ["teleportation", "speedy"]
        assert sets[0].find("param").get("value") == "1.5"
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_conserva_comentario_de_cabecera(tmp_path):
    """El comentario del prólogo llega a la copia (fix de `serialize_doc`)."""
    config = tmp_path / "config.xml"
    config.write_bytes((
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!-- cabecera: no tocar / generado por QGIS2MATSim -->\n'
        '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\n'
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n').encode("utf-8"))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        text = Path(patched).read_text(encoding="utf-8")
        assert "<!-- cabecera: no tocar / generado por QGIS2MATSim -->" in text
        assert text.index("<!-- cabecera") < text.index("<config>")
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_latin1_con_acentos_y_ampersand(tmp_path):
    """Config ISO-8859-1: la copia declara y emite Latin-1, con `&` escapado."""
    config = tmp_path / "config-latin1.xml"
    config.write_bytes((
        '<?xml version="1.0" encoding="ISO-8859-1"?>\n'
        '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\n'
        '<config>\n'
        '  <module name="global">\n'
        '    <param name="descripcion" value="café &amp; té"/>\n'
        '  </module>\n'
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n').encode("iso-8859-1"))
    original = config.read_bytes()
    output = str(tmp_path / "salida café & más")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        data = Path(patched).read_bytes()
        assert b'encoding="ISO-8859-1"' in data
        assert "café".encode("iso-8859-1") in data
        assert b"caf\xc3\xa9" not in data  # no se cuela UTF-8 bajo la declaración
        assert "café &amp; té".encode("iso-8859-1") in data
        assert "salida café &amp; más".encode("iso-8859-1") in data
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_preserva_eol_crlf(tmp_path):
    """Config CRLF: la copia conserva CRLF y no mezcla LF/CR sueltos."""
    config = tmp_path / "config-crlf.xml"
    config.write_bytes((
        '<?xml version="1.0" encoding="UTF-8"?>\r\n'
        '<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">\r\n'
        '<config>\r\n'
        '  <module name="global">\r\n'
        '    <param name="numberOfThreads" value="2"/>\r\n'
        '  </module>\r\n'
        '  <module name="controler">\r\n'
        '    <param name="outputDirectory" value="/viejo"/>\r\n'
        '  </module>\r\n'
        '</config>\r\n').encode("utf-8"))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        data = Path(patched).read_bytes()
        assert b"\r\n" in data
        bare = data.replace(b"\r\n", b"")
        assert b"\n" not in bare and b"\r" not in bare
        from matsimkit.io.xmlmini import parse_file

        assert parse_file(patched).eol == "crlf"
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == output
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_fixture_scenario_min_e2e_sin_java(paths):
    """E2E sin Java: fixture F1 (sin controler) → temp → argv del Controler."""
    fixture_dir = REPO / "tests" / "fixtures" / "scenario_min"
    fixture = fixture_dir / "config.xml"
    fixture_bytes = fixture.read_bytes()
    config = Path(paths["config"])
    config.write_bytes(fixture_bytes)
    # los inputs declarados viajan con el config: validate_run_inputs
    # (check_config_inputs) los exige (F3.1).
    for input_name in ("network.xml", "population.xml"):
        shutil.copy2(fixture_dir / input_name, config.parent / input_name)

    ok, message, patched = run_logic.inject_output_dir(
        str(config), paths["output"])
    assert ok is True, message
    try:
        assert _config_doc(patched).param(
            "controller", "outputDirectory") == paths["output"]
        command = run_logic.build_command(
            paths["java"], paths["jar"], run_logic.DEFAULT_MAIN_CLASS, 8,
            patched, paths["output"])
        assert command == [
            os.path.abspath(paths["java"]),
            "-Xmx8g",
            "-cp",
            os.path.abspath(paths["jar"]),
            run_logic.DEFAULT_MAIN_CLASS,
            patched,
        ]
    finally:
        os.remove(patched)
    assert config.read_bytes() == fixture_bytes
    assert fixture.read_bytes() == fixture_bytes  # tests/ nunca se escribe


# --------------------------- F3.2: limpiar salida y viz de SimWrapper
#
# `overwriteFiles` / `deleteDirectoryIfExists` verificados contra matsim-libs
# master: `ControllerConfigGroup.OVERWRITE_FILE = "overwriteFiles"` y el enum
# `OutputDirectoryHierarchy.OverwriteFileSetting`
# (failIfDirectoryExists, overwriteExistingFiles, deleteDirectoryIfExists).


def test_overwrite_files_constantes_verificadas():
    """Los valores del enum no se inventan: son los de MATSim 2026."""
    assert run_logic.OVERWRITE_PARAM == "overwriteFiles"
    assert run_logic.OVERWRITE_DELETE == "deleteDirectoryIfExists"
    assert run_logic.OVERWRITE_FAIL == "failIfDirectoryExists"
    assert run_logic.OVERWRITE_OVERWRITE == "overwriteExistingFiles"


def test_validate_run_inputs_bloquea_salida_que_contiene_el_config(tmp_path):
    """CRÍTICO: con «Limpiar salida» nunca se borra el escenario."""
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    scenario = tmp_path / "escenario"
    scenario.mkdir()
    config = scenario / "config.xml"
    config.write_text("<config/>", encoding="utf-8")

    # Sin clean_output se deja pasar (MATSim falla solo con su default).
    assert run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(scenario)) == ""
    # Con clean_output, la salida no puede ser el directorio del config…
    error = run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(scenario),
        clean_output=True)
    assert "borraría el escenario" in error
    # …ni un ancestro suyo…
    error = run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(tmp_path),
        clean_output=True)
    assert "borraría el escenario" in error
    # …pero una subcarpeta (lo normal) sí vale.
    assert run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config),
        str(scenario / "output"), clean_output=True) == ""
    # Y `RunConfig.validate()` propaga el flag.
    assert "borraría el escenario" in run_logic.RunConfig(
        java=str(java), jar=str(jar), mainclass="Main", memory_gb=8,
        config=str(config), output=str(scenario), clean_output=True).validate()


def test_validate_run_inputs_bloquea_la_raiz_de_unidad(tmp_path):
    """La raíz de la unidad (`C:\\`, `/`) contiene el config: también se bloquea.

    `_is_within` no puede comparar `parent + os.sep` cuando el padre ya termina
    en separador (`C:\\\\`, `//`): la raíz quedaría fuera de su propio árbol y
    MATSim borraría el escenario entero.
    """
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    config = tmp_path / "config.xml"
    config.write_text("<config/>", encoding="utf-8")
    root = Path(tmp_path.anchor or os.sep)

    assert run_logic._is_within(str(tmp_path), str(root)) is True
    assert run_logic._is_within(str(root), str(root)) is True
    assert run_logic._is_within(str(tmp_path), str(tmp_path / "salida")) is False

    error = run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(root),
        clean_output=True)
    assert "borraría el escenario" in error
    # Desmarcado no se bloquea (comportamiento de MATSim).
    assert run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(root)) == ""


def test_inject_output_dir_rechaza_overwrite_vacio(tmp_path):
    """`overwriteFiles=""` no es «no declarado»: error con los valores válidos."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controller">\n'
        '    <param name="overwriteFiles" value=""/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is False and patched is None
    for value in (run_logic.OVERWRITE_FAIL, run_logic.OVERWRITE_DELETE,
                  run_logic.OVERWRITE_OVERWRITE):
        assert value in message
    assert list(tmp_path.glob("config-*.xml")) == []


def test_run_config_clean_output_es_conservador():
    """`clean_output` no borra nada salvo que la UI lo pida."""
    assert RunConfig().clean_output is False


def test_inject_output_dir_clean_inyecta_delete_directory(tmp_path):
    """Checkbox marcado: `overwriteFiles=deleteDirectoryIfExists` en el temporal."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controller">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(
        str(config), output, clean_output=True)
    assert ok is True, message
    try:
        assert "limpiar salida" in message
        doc = _config_doc(patched)
        assert doc.param("controller", run_logic.OVERWRITE_PARAM) == (
            run_logic.OVERWRITE_DELETE)
        text = Path(patched).read_text(encoding="utf-8")
        assert text.count('name="overwriteFiles"') == 1
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_sin_clean_no_inyecta_overwrite(tmp_path):
    """Checkbox desmarcado: no se añade el param (default `failIfDirectoryExists`)."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controller">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is True, message
    try:
        assert _config_doc(patched).param(
            "controller", run_logic.OVERWRITE_PARAM) is None
        assert "overwriteFiles" not in Path(patched).read_text(encoding="utf-8")
    finally:
        os.remove(patched)


def test_inject_output_dir_clean_sustituye_overwrite_existente(tmp_path):
    """Con el checkbox marcado, un valor previo se sustituye (no se duplica)."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controller">\n'
        '    <param name="overwriteFiles" value="overwriteExistingFiles"/>\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"), clean_output=True)
    assert ok is True, message
    assert "se sustituye overwriteFiles=overwriteExistingFiles" in message
    try:
        doc = _config_doc(patched)
        assert doc.param("controller", run_logic.OVERWRITE_PARAM) == (
            run_logic.OVERWRITE_DELETE)
        text = Path(patched).read_text(encoding="utf-8")
        assert text.count('name="overwriteFiles"') == 1
    finally:
        os.remove(patched)


def test_inject_output_dir_sin_clean_respeta_overwrite_del_config(tmp_path):
    """Sin checkbox, un `overwriteFiles` del original se conserva y se avisa."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controller">\n'
        '    <param name="overwriteFiles" value="overwriteExistingFiles"/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is True, message
    try:
        assert "se respeta el overwriteFiles=overwriteExistingFiles" in message
        assert _config_doc(patched).param(
            "controller", run_logic.OVERWRITE_PARAM) == "overwriteExistingFiles"
    finally:
        os.remove(patched)


def test_inject_output_dir_crea_modulo_con_overwrite(tmp_path):
    """Módulo creado de cero: outputDirectory y overwriteFiles en ese orden."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml"/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"), clean_output=True)
    assert ok is True, message
    try:
        assert "creado" in message
        text = Path(patched).read_text(encoding="utf-8")
        assert text.count('name="controller"') == 1
        assert text.index('name="outputDirectory"') < text.index(
            'name="overwriteFiles"')
        doc = _config_doc(patched)
        assert doc.param("controller", run_logic.OVERWRITE_PARAM) == (
            run_logic.OVERWRITE_DELETE)
    finally:
        os.remove(patched)


def test_inject_output_dir_controler_legacy_con_overwrite(tmp_path):
    """`controler` (legacy) con `overwriteFiles`: el valor se ve tras renombrar.

    El `ConfigDoc` del original guarda una foto previa al renombrado; leer el
    `overwriteFiles` declarado de esa foto perdería el valor y la verificación
    del temporal fallaría. Se lee del árbol corregido.
    """
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="controler">\n'
        '    <param name="overwriteFiles" value="overwriteExistingFiles"/>\n'
        '  </module>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"))
    assert ok is True, message
    try:
        assert "se respeta el overwriteFiles=overwriteExistingFiles" in message
        doc = _config_doc(patched)
        assert doc.param("controller", run_logic.OVERWRITE_PARAM) == (
            "overwriteExistingFiles")
    finally:
        os.remove(patched)


def test_find_output_network_prefiere_el_nombre_exacto(tmp_path):
    """Sin runId (`output_network.xml.gz`) gana al `<runId>.output_network.*`."""
    (tmp_path / "base.output_network.xml.gz").write_bytes(b"")
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.gz")


def test_find_output_network_sufijos_soportados(tmp_path):
    """`.xml.gz/.zst/.xml` legibles; el `.lz4` se EXCLUYE (nadie lo
    descomprime) y lo detecta `find_output_lz4_network` para avisar."""
    assert run_logic.find_output_network(str(tmp_path)) == ""
    assert run_logic.find_output_network("") == ""
    (tmp_path / "output_network.xml.zst").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.zst")
    (tmp_path / "otra_cosa.xml").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.zst")
    # Un comprimido gana al `.xml` plano (MATSim escribe una sola variante
    # según `compressionType`).
    (tmp_path / "output_network.xml").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.zst")
    (tmp_path / "output_network.xml.lz4").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.zst")
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.gz")
    for name in ("output_network.xml.gz", "output_network.xml.zst"):
        (tmp_path / name).unlink()
    assert run_logic.find_output_network(str(tmp_path)) == "output_network.xml"
    # Solo lz4: no hay red legible, pero sí hay aviso dedicado.
    (tmp_path / "output_network.xml").unlink()
    assert run_logic.find_output_network(str(tmp_path)) == ""
    assert run_logic.find_output_lz4_network(str(tmp_path)) == (
        "output_network.xml.lz4")
    assert run_logic.find_output_network(str(tmp_path / "no-existe")) == ""


def test_find_output_network_prefiere_la_red_mas_reciente(tmp_path):
    """Con `runId`, varios `<runId>.output_network.*`: gana el más reciente."""
    old = tmp_path / "base.output_network.xml.gz"
    new = tmp_path / "build.output_network.xml.gz"
    old.write_bytes(b"")
    new.write_bytes(b"")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    os.utime(new, (1_700_000_000, 1_700_000_000))
    assert run_logic.find_output_network(str(tmp_path)) == (
        "build.output_network.xml.gz")
    # Y el nombre exacto (sin runId) sigue ganando al prefijado, aunque sea
    # más antiguo: es el archivo de la corrida por defecto.
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    os.utime(tmp_path / "output_network.xml.gz", (1_500_000_000, 1_500_000_000))
    assert run_logic.find_output_network(str(tmp_path)) == (
        "output_network.xml.gz")


def test_simwrapper_viz_yaml_solo_campos_verificados():
    """Campos de `viz-links-*.yaml`: title/description/network, sin inventar."""
    text = run_logic.simwrapper_viz_yaml(
        "output_network.xml.gz", title="Red de o'donnell",
        description="descripción")
    assert "title: 'Red de o''donnell'" in text
    assert "description: 'descripción'" in text
    assert "network: 'output_network.xml.gz'" in text
    for invented in ("projection:", "csvFile:", "zoom:", "center:", "layout:"):
        assert invented not in text
    assert run_logic.simwrapper_viz_yaml("red.xml").splitlines()[-1] == (
        "network: 'red.xml'")


def test_ensure_simwrapper_viz_sin_red_no_escribe(tmp_path):
    """Sin `*output_network.xml*` no se genera nada: se informa, no se avisa."""
    ok, message, path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is None and path == ""
    assert "output_network" in message
    assert list(tmp_path.glob("viz-*.yaml")) == []
    assert run_logic.ensure_simwrapper_viz("")[0] is None
    # Un directorio inexistente sí es un error real (la corrida dijo OK).
    assert run_logic.ensure_simwrapper_viz(str(tmp_path / "no-existe"))[0] is False


def test_ensure_simwrapper_viz_genera_y_es_idempotente(tmp_path):
    """Escribe `viz-links-qgis2matsim.yaml` una vez y no cambia el contenido."""
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    ok, message, path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is True, message
    assert "generado" in message
    assert Path(path).name == run_logic.SIMWRAPPER_VIZ_FILENAME
    assert Path(path).name.startswith("viz-links-")
    assert Path(path).name.endswith(".yaml")
    text = Path(path).read_text(encoding="utf-8")
    assert "network: 'output_network.xml.gz'" in text
    first = Path(path).read_bytes()

    ok, message, path2 = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is True and path2 == path
    assert "ya estaba al día" in message
    assert Path(path).read_bytes() == first

    # Un `viz-links-*.yaml` previo con otro contenido se regenera y se avisa.
    Path(path).write_text("basura", encoding="utf-8")
    ok, message, _path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is True and "regenerado" in message
    assert "network: 'output_network.xml.gz'" in Path(path).read_text(
        encoding="utf-8")


def test_ensure_simwrapper_viz_regenera_un_yaml_ilegible(tmp_path):
    """Un viz con bytes no-UTF8 no tumba la generación: se regenera."""
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    viz = tmp_path / run_logic.SIMWRAPPER_VIZ_FILENAME
    viz.write_bytes(b"\xff\xfe\x00basura")
    ok, message, path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is True, message
    assert "regenerado" in message
    assert "network: 'output_network.xml.gz'" in Path(path).read_text(
        encoding="utf-8")


def test_inject_output_dir_indenta_con_un_solo_modulo(tmp_path):
    """Un único módulo self-closing: los params se anidan, no quedan al nivel
    de `</config>` (la indentación sale de `root.text`, no del módulo)."""
    config = _write_config(tmp_path, (
        '<config>\n'
        '  <module name="global"/>\n'
        '</config>\n'))
    ok, message, patched = run_logic.inject_output_dir(
        str(config), str(tmp_path / "out"), clean_output=True)
    assert ok is True, message
    try:
        text = Path(patched).read_text(encoding="utf-8")
        assert ('  <module name="controller">\n'
                '    <param name="outputDirectory"') in text
        assert ('    <param name="overwriteFiles" '
                'value="deleteDirectoryIfExists"/>') in text
        assert "  </module>\n</config>\n" in text
        assert "\t" not in text
    finally:
        os.remove(patched)


def test_ensure_simwrapper_viz_usa_la_red_con_runid(tmp_path):
    """Red prefijada por `runId` (limpiar salida + runId): el viz la nombra."""
    (tmp_path / "base.output_network.xml.gz").write_bytes(b"")
    (tmp_path / "build.output_network.xml.gz").write_bytes(b"")
    os.utime(tmp_path / "base.output_network.xml.gz", (1_600_000_000,) * 2)
    os.utime(tmp_path / "build.output_network.xml.gz", (1_700_000_000,) * 2)
    ok, message, path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is True, message
    assert "network: 'build.output_network.xml.gz'" in Path(path).read_text(
        encoding="utf-8")


def test_ensure_simwrapper_viz_no_pisa_un_directorio(tmp_path):
    """Un `viz-links-...yaml` que es un directorio se reporta, no propaga."""
    (tmp_path / "output_network.xml.gz").write_bytes(b"")
    (tmp_path / run_logic.SIMWRAPPER_VIZ_FILENAME).mkdir()
    ok, message, path = run_logic.ensure_simwrapper_viz(str(tmp_path))
    assert ok is False and path == ""
    assert "SimWrapper" in message


# ------------------------------------------- compatibilidad del config (F3.1)

COMPAT_CONFIG = (
    '<config>\n'
    '  <module name="global">\n'
    '    <param name="numberOfThreads" value="2"/>\n'
    '  </module>\n'
    '{body}'
    '</config>\n')


def _write_compat_config(directory, body):
    """config.xml con DOCTYPE real y un cuerpo de módulos dado."""
    path = Path(directory) / "config.xml"
    path.write_text(CONFIG_HEAD + COMPAT_CONFIG.format(body=body),
                    encoding="utf-8")
    return path


def test_compat_fix_config_renombra_controler(tmp_path):
    """(a)(f)(g) `controler` → `controller`; cambios reportados; original intacto."""
    config = _write_compat_config(tmp_path, (
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == ["módulo 'controler' renombrado a 'controller'"]
        doc = _config_doc(patched)
        assert doc.param("controller", "outputDirectory") == "/viejo"
        assert doc.param("controler", "outputDirectory") is None
        assert "controler" not in doc.modules
        assert "1 cambio(s) de compatibilidad" in message
        # post-verificación del temp FINAL (compat + outputDirectory inyectado)
        ok, message, final = run_logic.inject_output_dir(
            patched, str(tmp_path / "out"), source_is_temp=True)
        assert ok is True, message
        assert final == patched
        assert _config_doc(final).param(
            "controller", "outputDirectory") == str(tmp_path / "out")
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_fusiona_controler_y_controller(tmp_path):
    """(b) Coexisten: se fusionan params sin pisar los del `controller`."""
    config = _write_compat_config(tmp_path, (
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/legacy"/>\n'
        '    <param name="firstIteration" value="0"/>\n'
        '  </module>\n'
        '  <module name="controller">\n'
        '    <param name="outputDirectory" value="/modern"/>\n'
        '    <param name="lastIteration" value="10"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert len(changes) == 1 and "fusionado en 'controller'" in changes[0]
        doc = _config_doc(patched)
        assert "controler" not in doc.modules
        assert doc.param("controller", "outputDirectory") == "/modern"  # gana el moderno
        assert doc.param("controller", "lastIteration") == "10"
        assert doc.param("controller", "firstIteration") == "0"  # del legacy
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_sin_modulo_crea_controller(tmp_path):
    """(c) Sin módulo del Controler: no hay fixes y la inyección crea `controller`."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car"/>\n'
        '  </module>\n'))
    ok, message, changes, compat_path = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    assert changes == []
    assert "sin cambios de compatibilidad" in message
    try:
        ok, message, patched = run_logic.inject_output_dir(
            compat_path, str(tmp_path / "out"), source_is_temp=True)
        assert ok is True, message
        assert patched == compat_path  # un solo temporal
        doc = _config_doc(patched)
        assert doc.param("controller", "outputDirectory") == str(tmp_path / "out")
        assert list(tmp_path.glob("config-*.xml")) == [Path(patched)]
    finally:
        os.remove(compat_path)


def test_compat_fix_config_deduplica_defaults_teleportados(tmp_path):
    """(d)(f) `ride` es teleportado por defecto: sale de networkModes."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == ["eliminado 'ride' de routing.networkModes "
                           "(ya en teleportation)"]
        doc = _config_doc(patched)
        assert doc.param("routing", "networkModes") == "car"
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_ignora_teleportation_teleported_modes(tmp_path):
    """`teleportation.teleportedModes` no lo interpreta MATSim: no deduplica."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,car_passenger"/>\n'
        '    <param name="clearDefaultTeleportedModeParams" value="true"/>\n'
        '  </module>\n'
        '  <module name="teleportation">\n'
        '    <param name="teleportedModes" value="car_passenger"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == []
        doc = _config_doc(patched)
        assert doc.param("routing", "networkModes") == "car,car_passenger"
        # el módulo desconocido se conserva tal cual (MATSim lo ignora)
        assert doc.param("teleportation", "teleportedModes") == "car_passenger"
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_deduplica_params_legacy(tmp_path):
    """`addParam` legacy registra el modo: `teleportedModeSpeed_<modo>` y nombres fijos."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,air"/>\n'
        '    <param name="teleportedModeSpeed_air" value="10"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == ["eliminado 'air' de routing.networkModes "
                           "(ya en teleportation)"]
        doc = _config_doc(patched)
        assert doc.param("routing", "networkModes") == "car"
        # el param legacy se conserva: MATSim lo usa para teleportar `air`
        assert doc.param("routing", "teleportedModeSpeed_air") == "10"
    finally:
        os.remove(patched)
    assert config.read_bytes() == original

    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,walk"/>\n'
        '    <param name="walkSpeed" value="1.2"/>\n'
        '  </module>\n'))
    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == ["eliminado 'walk' de routing.networkModes "
                           "(ya en teleportation)"]
        assert _config_doc(patched).param("routing", "networkModes") == "car"
    finally:
        os.remove(patched)


def test_compat_fix_config_default_car_falla_cerrado(tmp_path):
    """Borrar networkModes no puede reintroducir un `car` teleportado."""
    first = tmp_path / "psets"
    first.mkdir()
    config = _write_compat_config(first, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="ride"/>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="ride"/>\n'
        '      <param name="teleportedModeSpeed" value="5"/>\n'
        '    </parameterset>\n'
        '    <parameterset type="teleportedModeParameters">\n'
        '      <param name="mode" value="car"/>\n'
        '      <param name="teleportedModeSpeed" value="10"/>\n'
        '    </parameterset>\n'
        '  </module>\n'))
    original = config.read_bytes()
    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is False and patched is None and changes == []
    assert "default 'car'" in message and "checkConsistency" in message
    assert list(first.glob("config-*.xml")) == []
    assert config.read_bytes() == original

    second = tmp_path / "sin_param"
    second.mkdir()
    config = _write_compat_config(second, (
        '  <module name="routing">\n'
        '    <param name="teleportedModeSpeed_car" value="10"/>\n'
        '  </module>\n'))
    original = config.read_bytes()
    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is False and patched is None and changes == []
    assert "no declara networkModes" in message and "teleportado" in message
    assert list(second.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_compat_fix_config_controler_param_duplicado(tmp_path):
    """Un param repetido dentro del `controler` legacy es ambiguo: error."""
    config = _write_compat_config(tmp_path, (
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/uno"/>\n'
        '    <param name="outputDirectory" value="/dos"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is False and patched is None and changes == []
    assert "repite el param" in message and "outputDirectory" in message
    assert list(tmp_path.glob("config-*.xml")) == []
    assert config.read_bytes() == original


def test_compat_fix_config_modo_solo_en_network_modes(tmp_path):
    """(e) Un modo que solo está en networkModes no se toca."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,bus"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        assert changes == []
        assert _config_doc(patched).param("routing", "networkModes") == "car,bus"
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_network_modes_vacio_elimina_param(tmp_path):
    """Si todos los modos eran teleportados, el param se elimina (default car)."""
    config = _write_compat_config(tmp_path, (
        '  <module name="routing">\n'
        '    <param name="networkModes" value="ride,pt"/>\n'
        '  </module>\n'))
    original = config.read_bytes()

    ok, message, changes, patched = run_logic.compat_fix_config(str(config))
    assert ok is True, message
    try:
        doc = _config_doc(patched)
        assert doc.param("routing", "networkModes") is None
        assert len(changes) == 3  # ride, pt y el aviso del param eliminado
        assert any("quedó sin modos" in change for change in changes)
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_inject_output_dir_compat_antes_de_inyectar(tmp_path):
    """El temp final no trae `controler` ni modos duplicados, sí outputDirectory."""
    config = _write_compat_config(tmp_path, (
        '  <module name="controler">\n'
        '    <param name="outputDirectory" value="/viejo"/>\n'
        '  </module>\n'
        '  <module name="routing">\n'
        '    <param name="networkModes" value="car,ride"/>\n'
        '  </module>\n'))
    original = config.read_bytes()
    output = str(tmp_path / "out")

    ok, message, patched = run_logic.inject_output_dir(str(config), output)
    assert ok is True, message
    try:
        doc = _config_doc(patched)
        assert "controler" not in doc.modules
        assert doc.param("controller", "outputDirectory") == output
        assert doc.param("routing", "networkModes") == "car"
        assert "+2 fixes de compatibilidad" in message
    finally:
        os.remove(patched)
    assert config.read_bytes() == original


def test_compat_fix_config_politica_no_soportada(tmp_path):
    config = _write_compat_config(tmp_path, '<module name="routing"/>\n')
    ok, message, changes, patched = run_logic.compat_fix_config(
        str(config), winner="network")
    assert ok is False and patched is None and changes == []
    assert "no soportada" in message and "'teleportation'" in message
    assert list(tmp_path.glob("config-*.xml")) == []


# --------------------------------------------------------------- settings


def test_toolchain_settings_roundtrip():
    settings = FakeSettings()
    config = RunConfig(java="C:/java.exe", jar="C:/matsim.jar",
                       mainclass="mi.Runner", memory_gb=16)
    run_logic.save_toolchain(settings, config)

    assert settings.values[run_logic.KEY_JAVA] == "C:/java.exe"
    assert settings.values[run_logic.KEY_JAR] == "C:/matsim.jar"
    assert settings.values[run_logic.KEY_MAIN_CLASS] == "mi.Runner"
    assert settings.values[run_logic.KEY_MEMORY_GB] == 16

    loaded = run_logic.load_toolchain(settings)
    assert loaded == config


def test_toolchain_settings_defaults():
    loaded = run_logic.load_toolchain(FakeSettings())
    assert loaded.mainclass == run_logic.DEFAULT_MAIN_CLASS
    assert loaded.memory_gb == run_logic.DEFAULT_MEMORY_GB
    assert loaded.java == "" and loaded.jar == ""


def test_toolchain_settings_memoria_invalida_cae_al_default():
    settings = FakeSettings({run_logic.KEY_MEMORY_GB: "no-numero"})
    # `value(..., type=int)` del doble lanza ValueError: se usa el default.
    assert run_logic.load_toolchain(settings).memory_gb == run_logic.DEFAULT_MEMORY_GB


def test_toolchain_settings_memoria_se_acota_al_rango():
    """Un valor corrupto del perfil no llega al resumen ni a build_command."""
    low = FakeSettings({run_logic.KEY_MEMORY_GB: 0})
    assert run_logic.load_toolchain(low).memory_gb == run_logic.MEMORY_MIN_GB
    high = FakeSettings({run_logic.KEY_MEMORY_GB: 100})
    assert run_logic.load_toolchain(high).memory_gb == run_logic.MEMORY_MAX_GB
    ok = FakeSettings({run_logic.KEY_MEMORY_GB: 16})
    assert run_logic.load_toolchain(ok).memory_gb == 16


def test_run_paths_priorizan_lo_guardado(tmp_path):
    saved = tmp_path / "otro.xml"
    saved.write_text("<config/>", encoding="utf-8")
    settings = FakeSettings({
        run_logic.KEY_RUN_CONFIG: str(saved),
        run_logic.KEY_RUN_OUTPUT: str(tmp_path / "salida"),
        run_logic.KEY_EXPORT_OUT_DIR: str(tmp_path / "export"),
    })
    assert run_logic.load_run_paths(settings) == (
        str(saved), str(tmp_path / "salida"))


def test_run_paths_sugieren_el_export(tmp_path):
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    config = export_dir / "config.xml"
    config.write_text("<config/>", encoding="utf-8")
    settings = FakeSettings({run_logic.KEY_EXPORT_OUT_DIR: str(export_dir)})

    assert run_logic.load_run_paths(settings) == (
        str(config), str(export_dir / "output"))

    empty = FakeSettings({run_logic.KEY_EXPORT_OUT_DIR: str(tmp_path / "vacio")})
    assert run_logic.load_run_paths(empty) == ("", "")


def test_save_run_paths():
    settings = FakeSettings()
    run_logic.save_run_paths(settings, "C:/config.xml", "C:/out")
    assert settings.values[run_logic.KEY_RUN_CONFIG] == "C:/config.xml"
    assert settings.values[run_logic.KEY_RUN_OUTPUT] == "C:/out"


# ---------------------------------------------------------- java -version


def test_java_version_summary():
    output = ("openjdk version \"17.0.10\" 2024-01-16\n"
              "OpenJDK Runtime Environment (build 17.0.10+7)\n")
    assert run_logic.java_version_summary(output) == (
        'openjdk version "17.0.10" 2024-01-16')
    assert run_logic.java_version_summary("") == run_logic.JAVA_OUTPUT_FALLBACK
    assert run_logic.java_version_summary("texto sin pistas") == (
        "texto sin pistas")


def test_java_version_summary_prioriza_la_linea_de_version():
    """El ruido de JAVA_TOOL_OPTIONS no eclipsa la línea con `version`."""
    output = ("Picked up JAVA_TOOL_OPTIONS: -Dfile.encoding=UTF-8\n"
              "openjdk version \"17.0.10\" 2024-01-16\n")
    assert run_logic.java_version_summary(output) == (
        'openjdk version "17.0.10" 2024-01-16')
    # Sin línea de versión se mantienen las heurísticas antiguas.
    assert run_logic.java_version_summary("OpenJDK Runtime Environment") == (
        "OpenJDK Runtime Environment")


# --------------------------------------------------- clasificación del final


def test_classify_run_end_exito():
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=True, exit_code=0, duration_s=12.34)
    assert (outcome.kind, outcome.level) == ("ok", "success")
    assert "12.3 s" in outcome.message and "exit code 0" in outcome.message


def test_classify_run_end_fallo_usa_el_mensaje_del_task():
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=1,
        error_msg="MATSim terminó con exit code 1 (crash) en 3.0 s.")
    assert (outcome.kind, outcome.level) == ("failed", "critical")
    assert outcome.message == "MATSim terminó con exit code 1 (crash) en 3.0 s."
    vacio = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=1)
    assert vacio.message == "La simulación falló."


def test_classify_run_end_cancelada_en_cola_es_cancelacion():
    """`finished_ok is None` (Queued y cancelada antes de correr) no es fallo."""
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=None, exit_code=None, duration_s=0.0)
    assert outcome.kind == "cancelled"
    assert outcome.level == "warning"
    assert "no llegó a arrancar" in outcome.message


def test_classify_run_end_cancelacion_con_huerfano_es_critica_con_pid():
    outcome = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=None, orphan_pid=4321,
        kill_failed=True, duration_s=2.0)
    assert outcome.kind == "cancelled"
    assert outcome.level == "critical"
    assert "4321" in outcome.message and "NO se pudo confirmar" in outcome.message


def test_classify_run_end_kill_no_confirmado_es_aviso():
    outcome = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=None, orphan_pid=99,
        kill_failed=True, duration_s=1.0)
    assert outcome.level == "critical"  # hay pid: no se puede silenciar

    sin_pid = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=None,
        kill_failed=True, duration_s=1.0)
    assert sin_pid.level == "warning"
    assert "no confirmó" in sin_pid.message


def test_classify_run_end_solo_afirma_arbol_en_windows():
    windows = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=None, duration_s=1.0,
        windows=True)
    posix = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=None, duration_s=1.0,
        windows=False)
    assert "árbol de procesos terminado" in windows.message
    assert "árbol" not in posix.message
    assert "hijos de la JVM" in posix.message


# ------------------------------------------- diagnóstico de OOM probable


def test_classify_run_end_oom_posix_por_sigkill():
    """POSIX, exit 9 (SIGKILL del kernel) y cierre `crash` ⇒ OOM probable."""
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=9, exit_status="crash",
        error_msg="MATSim terminó con exit code 9 (crash) en 210.0 s.",
        duration_s=210.0, windows=False)
    assert (outcome.kind, outcome.level) == ("failed", "critical")
    # El mensaje del task no se pierde: el diagnóstico se añade.
    assert "exit code 9" in outcome.message
    assert "probablemente" in outcome.message
    assert "falta de memoria RAM" in outcome.message
    assert "numberOfThreads" in outcome.message
    assert "dmesg" in outcome.message


def test_classify_run_end_oom_por_exit_code_137():
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=137, exit_status="crash",
        windows=False)
    assert outcome.kind == "failed"
    assert "probablemente" in outcome.message
    assert "falta de memoria RAM" in outcome.message
    assert "dmesg" in outcome.message
    # 137 (128 + 9) se diagnostica en cualquier plataforma.
    windows = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=137, exit_status="crash",
        windows=True)
    assert "falta de memoria RAM" in windows.message
    assert "dmesg" not in windows.message  # en Windows no hay SIGKILL/dmesg


def test_classify_run_end_exit_9_en_windows_no_es_oom():
    """En Windows el SO no mata la JVM con SIGKILL: exit 9 no es un OOM."""
    outcome = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=9, exit_status="crash",
        windows=True)
    assert outcome.kind == "failed"
    assert "memoria RAM" not in outcome.message
    assert "dmesg" not in outcome.message


def test_classify_run_end_otros_fallos_sin_diagnostico_oom():
    crash = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=1, exit_status="crash",
        windows=False)
    assert "memoria RAM" not in crash.message
    # exit 9 con cierre `normal` no es un SIGKILL del kernel.
    normal = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=9, exit_status="normal",
        windows=False)
    assert "memoria RAM" not in normal.message
    # 137 tampoco basta por sí solo: un `exit(137)` normal no es un OOM.
    normal_137 = run_logic.classify_run_end(
        killed=False, finished_ok=False, exit_code=137, exit_status="normal",
        windows=False)
    assert "memoria RAM" not in normal_137.message


def test_classify_run_end_cancelacion_nunca_es_oom():
    """Matar a mano también usa SIGKILL: la rama cancelled no diagnostica OOM."""
    outcome = run_logic.classify_run_end(
        killed=True, finished_ok=False, exit_code=9, exit_status="crash",
        duration_s=5.0, windows=False)
    assert outcome.kind == "cancelled"
    assert "memoria RAM" not in outcome.message
    assert "dmesg" not in outcome.message


# ---------------------------------------- memoria disponible y estimación


def test_available_ram_mb_devuelve_dato_plausible_o_none():
    """Windows/Linux reales devuelven MB > 0; sin fuente, None y sin lanzar."""
    value = run_logic.available_ram_mb()
    if value is not None:
        assert isinstance(value, int)
        assert value > 0


def _write_plans(directory, agents, name="plans.xml.gz"):
    """Plans mínimo comprimido (gz) con `agents` personas."""
    path = Path(directory) / name
    with gzip.open(path, "wb") as handle:
        handle.write(b"<population>\n")
        for index in range(agents):
            handle.write(
                ('<person id="p%d"><plan selected="yes"><act type="home" '
                 'x="0.0" y="0.0" end_time="08:00:00"/></plan></person>\n'
                 % index).encode("utf-8"))
        handle.write(b"</population>\n")
    return path


def _memory_config(directory, plans="plans.xml.gz", network="network.xml.gz"):
    """Config con `plans/inputPlansFile` y `network/inputNetworkFile`."""
    return _write_config(directory, (
        "<config>\n"
        '  <module name="network">\n'
        f'    <param name="inputNetworkFile" value="{network}"/>\n'
        "  </module>\n"
        '  <module name="plans">\n'
        f'    <param name="inputPlansFile" value="{plans}"/>\n'
        "  </module>\n"
        "</config>\n"))


def test_estimate_scenario_gb_cuenta_agentes_del_plans(tmp_path):
    agents = 400
    _write_plans(tmp_path, agents)
    network = tmp_path / "network.xml.gz"
    network.write_bytes(b"<network/>")
    config = _memory_config(tmp_path)
    estimated, description = run_logic.estimate_scenario_gb(config)
    expected = (agents * run_logic.AGENT_MEMORY_KB * 1024
                + run_logic.BASE_MEMORY_MB * run_logic.MEGABYTE_BYTES
                + network.stat().st_size) / run_logic.GIGABYTE_BYTES
    assert estimated == pytest.approx(expected, abs=0.02)
    assert description.startswith(f"{agents} agentes")
    assert "GB recomendados" in description
    assert "cota inferior" in description


def test_estimate_scenario_gb_usa_cache_por_firma(tmp_path, monkeypatch):
    """El mismo config/plans no se recorre dos veces (firma ruta+tamaño+mtime)."""
    _write_plans(tmp_path, 10)
    config = _memory_config(tmp_path)
    calls = []
    real = run_logic._count_plans_agents

    def _counting(path, max_bytes=None):
        calls.append(path)
        return real(path, max_bytes)

    # Tras el Hito 2.1b `run_logic` es una fachada: el parche tiene que ir al
    # módulo temático que define la función.
    memory_module = sys.modules[run_logic._count_plans_agents.__module__]
    monkeypatch.setattr(memory_module, "_count_plans_agents", _counting)
    first = run_logic.estimate_scenario_gb(config)
    second = run_logic.estimate_scenario_gb(config)
    assert first == second
    assert len(calls) == 1


def test_count_plans_agents_no_pierde_ni_duplica_en_los_bordes(tmp_path,
                                                              monkeypatch):
    """Cada `<person` se cuenta una vez con cualquier tamaño de bloque."""
    plans = tmp_path / "plans.xml"
    plans.write_bytes(b"<population>"
                      + b"<person id='a'/>" * 9
                      + b"</population>")
    memory_module = sys.modules[run_logic._count_plans_agents.__module__]
    for chunk in range(5, 14):
        monkeypatch.setattr(memory_module, "COUNT_CHUNK_BYTES", chunk)
        assert run_logic._count_plans_agents(str(plans))[0] == 9, chunk


def test_count_plans_agents_ignora_person_attributes(tmp_path):
    """`<personAttributes>` no es un agente: la frontera del patrón lo evita."""
    plans = tmp_path / "plans.xml"
    plans.write_bytes(b"<population><personAttributes/>"
                      b"<person id='a'/>"
                      b"<personAttributes id='x'/>"
                      b"<person id='b'></person></population>")
    agents, _read, truncated = run_logic._count_plans_agents(str(plans))
    assert agents == 2
    assert truncated is False


def test_count_plans_agents_corta_y_marca_truncado(tmp_path):
    """El tope de bytes descomprimidos se respeta y se señaliza."""
    plans = tmp_path / "plans.xml"
    plans.write_bytes(b"<population>"
                      + b"<person id='a'/>" * 500
                      + b"</population>")
    agents, read_bytes, truncated = run_logic._count_plans_agents(
        str(plans), max_bytes=200)
    assert truncated is True
    assert read_bytes == 200
    assert 0 < agents < 500


def test_estimate_scenario_gb_plans_zst_sin_descompresor(tmp_path, monkeypatch):
    """Sin descompresor no se cuenta basura: se devuelve el motivo."""
    plans = tmp_path / "plans.xml.zst"
    plans.write_bytes(b"\x28\xb5\x2f\xfd" + b"basura" * 50)
    config = _memory_config(tmp_path, plans="plans.xml.zst")
    # `None` en sys.modules fuerza ImportError, como sin zstandard instalado.
    monkeypatch.setitem(sys.modules, "matsimkit.compress", None)
    estimated, motivo = run_logic.estimate_scenario_gb(config)
    assert estimated is None
    assert "requiere el descompresor zstandard" in motivo


def test_estimate_scenario_gb_plans_lz4_no_se_lee_en_crudo(tmp_path):
    """`.lz4` no tiene descompresor: motivo, nunca conteo basura en crudo."""
    plans = tmp_path / "plans.xml.lz4"
    plans.write_bytes(b"\x04\x22\x4d\x18" + b"<person id='a'/>" * 20)
    config = _memory_config(tmp_path, plans="plans.xml.lz4")
    estimated, motivo = run_logic.estimate_scenario_gb(config)
    assert estimated is None
    assert "requiere el descompresor lz4" in motivo


def test_estimate_scenario_gb_sin_plans_devuelve_motivo(tmp_path):
    config = _write_config(tmp_path, (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml.gz"/>\n'
        "  </module>\n"
        "</config>\n"))
    estimated, motivo = run_logic.estimate_scenario_gb(config)
    assert estimated is None
    assert "inputPlansFile" in motivo


def test_estimate_scenario_gb_plans_ausente_devuelve_motivo(tmp_path):
    config = _memory_config(tmp_path, plans="no-existe.xml.gz")
    estimated, motivo = run_logic.estimate_scenario_gb(config)
    assert estimated is None
    assert "no-existe.xml.gz" in motivo


def test_estimate_scenario_gb_config_ilegible_no_lanza(tmp_path):
    estimated, motivo = run_logic.estimate_scenario_gb("")
    assert estimated is None and motivo
    roto = tmp_path / "config.xml"
    roto.write_text("<config><module", encoding="utf-8")
    estimated, motivo = run_logic.estimate_scenario_gb(str(roto))
    assert estimated is None and motivo


def test_memory_warnings_vacia_cuando_todo_encaja():
    assert run_logic.memory_warnings(8, 6.5, 16384) == []
    # Umbrales exactos: igual al sugerido y a la RAM libre no avisan.
    assert run_logic.memory_warnings(6, 6.0, 6144) == []
    # Sin datos no se inventan avisos.
    assert run_logic.memory_warnings(8, None, None) == []


def test_memory_warnings_memoria_menor_que_la_estimada():
    warnings = run_logic.memory_warnings(4, 6.7, 32768)
    assert len(warnings) == 1
    assert "4 GB" in warnings[0]
    assert "6.7 GB" in warnings[0]
    assert "7 GB" in warnings[0]  # ceil(6.7)


def test_memory_warnings_mas_memoria_que_la_ram_libre():
    warnings = run_logic.memory_warnings(6, 5.0, 4096)
    assert len(warnings) == 1
    assert "4096 MB" in warnings[0]
    assert "RAM libre" in warnings[0]


def test_memory_warnings_acumula_los_dos_avisos():
    assert len(run_logic.memory_warnings(6, 8.0, 2048)) == 2


# --------------------------------------------------------------- kill tree


def test_kill_process_tree_pid_invalido():
    assert run_logic.kill_process_tree(0)[0] is False
    assert run_logic.kill_process_tree(-5)[0] is False
    assert run_logic.kill_process_tree("x")[0] is False


def test_kill_process_tree_pid_muerto_es_exito():
    """Un proceso ya terminado no es un fallo: el objetivo (no vivo) se cumple.

    El hijo NO se reapea (`wait()`) antes del kill: sigue siendo nuestro y sin
    reapear (zombie en POSIX, handle abierto en Windows), así que el pid no
    puede reciclarse y el test no mata un proceso ajeno en una máquina
    ocupada. En Linux cubre además la detección de zombie de `_pid_alive`.
    """
    if os.name != "nt" and not os.path.isdir("/proc"):
        pytest.skip("sin /proc no se distingue un zombie de un proceso vivo")
    child = subprocess.Popen([sys.executable, "-c", "pass"],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        assert _wait_until(lambda: not run_logic._pid_alive(child.pid),
                           timeout=10.0), "el hijo de prueba no terminó"
        ok, detail = run_logic.kill_process_tree(child.pid)
        assert ok is True, detail
    finally:
        child.wait(timeout=10)


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL: solo POSIX")
def test_kill_process_tree_posix_mata_el_proceso_directo():
    """POSIX: SIGKILL al pid y confirmación sin confundir el zombie.

    Contrato F3: fuera de Windows solo muere el proceso directo (no existe
    `taskkill /T`); la confirmación final la da `QProcess.waitForFinished`.
    """
    child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
    try:
        assert _wait_until(lambda: run_logic._pid_alive(child.pid), timeout=5.0)
        ok, detail = run_logic.kill_process_tree(child.pid)
        assert ok is True, detail
        child.wait(timeout=5)
        assert child.returncode is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _can_terminate_process(pid) -> bool:
    """True si este proceso puede abrir ``pid`` con ``PROCESS_TERMINATE``.

    En sesiones no interactivas o con tokens restringidos (p. ej. un sandbox)
    Windows puede negar ``PROCESS_TERMINATE`` incluso sobre procesos del mismo
    usuario; ``taskkill`` devuelve entonces ``ERROR_ACCESS_DENIED`` (5). Ahí el
    contrato de árbol de ``kill_process_tree`` no es verificable, pero tampoco
    es un fallo del código: el test se salta con la razón en vez de fallar.
    """
    import ctypes

    process_terminate = 0x0001
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                     ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(process_terminate, False, int(pid))
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def _taskkill_denied_by_environment(detail, pid) -> bool:
    """True si `taskkill` no pudo matar ``pid`` por falta de permisos del SO.

    ``taskkill`` sale con 128 y un texto localizado (``Acceso denegado`` /
    ``Access is denied``); el caso inequívoco es no poder abrir el propio
    proceso de prueba con ``PROCESS_TERMINATE``. ``WinError 5`` cubre además
    el fallo al lanzar ``taskkill``.
    """
    if not run_logic._pid_alive(pid):
        return False
    text = (detail or "").casefold()
    if ("winerror 5" in text or "access is denied" in text
            or "acceso denegado" in text):
        return True
    return not _can_terminate_process(pid)


@pytest.mark.skipif(os.name != "nt", reason="taskkill /T /F: solo Windows")
def test_kill_process_tree_mata_hijo_y_nieto(tmp_path):
    """Padre → nieto real; `taskkill /T /F` debe terminar a ambos."""
    pid_file = tmp_path / "nieto.pid"
    grandchild = (
        "import os,time;"
        f"open(r'{pid_file}','w').write(str(os.getpid()));"
        "time.sleep(60)")
    parent = (
        "import subprocess,sys,time;"
        f"subprocess.Popen([sys.executable,'-c',{grandchild!r}]);"
        "time.sleep(60)")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [sys.executable, "-c", parent], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=flags)
    grandchild_pid = 0
    try:
        assert _wait_until(pid_file.exists, timeout=10.0), "el nieto no arrancó"
        # El archivo puede existir antes de que el nieto escriba el pid: se
        # reintenta la lectura en vez de hacer `int("")`.
        assert _wait_until(
            lambda: pid_file.read_text(encoding="utf-8").strip().isdigit(),
            timeout=10.0), "el nieto no escribió su pid"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert run_logic._pid_alive(proc.pid)
        assert run_logic._pid_alive(grandchild_pid)

        ok, detail = run_logic.kill_process_tree(proc.pid, timeout=10)
        if not ok and _taskkill_denied_by_environment(detail, proc.pid):
            pytest.skip(
                "taskkill no tiene permiso del SO sobre procesos del propio "
                "usuario en esta sesión (Windows error 5): no se puede "
                f"verificar el contrato del árbol. Detalle: {detail}")
        assert ok is True, detail

        assert _wait_until(lambda: proc.poll() is not None, timeout=5.0), detail
        assert _wait_until(
            lambda: not run_logic._pid_alive(grandchild_pid),
            timeout=5.0), f"el nieto {grandchild_pid} sobrevivió: {detail}"
    finally:
        run_logic.kill_process_tree(proc.pid)
        if grandchild_pid:
            run_logic.kill_process_tree(grandchild_pid)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ------------------------------------------------------- check_config_inputs


def _write_text(directory, name, text):
    path = Path(directory) / name
    path.write_text(text, encoding="utf-8")
    return path


NETWORK_CON_CONTENT = (
    "<network name=\"t\">\n"
    "  <nodes>\n"
    "    <node id=\"n1\" x=\"0.0\" y=\"0.0\"/>\n"
    "  </nodes>\n"
    "  <links capperiod=\"01:00:00\">\n"
    "    <link id=\"l1\" from=\"n1\" to=\"n1\" length=\"10.0\" "
    "freespeed=\"13.888\" capacity=\"600.0\"/>\n"
    "  </links>\n"
    "</network>\n")


def test_check_config_inputs_acepta_escenario_completo(tmp_path):
    _write_text(tmp_path, "network.xml", NETWORK_CON_CONTENT)
    _write_text(tmp_path, "plans.xml",
                '<population><person id="p1"/></population>\n')
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml"/>\n'
        "  </module>\n"
        '  <module name="plans">\n'
        '    <param name="inputPlansFile" value="plans.xml"/>\n'
        "  </module>\n"
        "</config>\n"))
    assert run_logic.check_config_inputs(str(config)) == ""


def test_check_config_inputs_rechaza_andamiaje_vacio(tmp_path):
    """Caso real rosario_test 2026-12-16: proyecto nuevo (config + network/
    plans vacíos) sin exportar; MATSim «corre» sin agentes y el usuario ve
    éxito sin resultados. La corrida se bloquea ANTES con motivo accionable."""
    _write_text(tmp_path, "network.xml",
                '<network name="t">\n  <nodes/>\n  <links/>\n</network>\n')
    _write_text(tmp_path, "plans.xml", "<population>\n</population>\n")
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml"/>\n'
        "  </module>\n"
        "</config>\n"))
    error = run_logic.check_config_inputs(str(config))
    assert "NINGÚN nodo" in error and "network.xml" in error
    assert "Exporta el escenario" in error

    config2 = _write_text(tmp_path, "config2.xml", (
        "<config>\n"
        '  <module name="plans">\n'
        '    <param name="inputPlansFile" value="plans.xml"/>\n'
        "  </module>\n"
        "</config>\n"))
    error = run_logic.check_config_inputs(str(config2))
    assert "NINGÚN agente" in error


def test_check_config_inputs_rechaza_archivo_ausente_y_vacio(tmp_path):
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="no-existe.xml.gz"/>\n'
        "  </module>\n"
        "</config>\n"))
    error = run_logic.check_config_inputs(str(config))
    assert "no existe" in error and "no-existe.xml.gz" in error

    (tmp_path / "vacio.xml").write_text("", encoding="utf-8")
    config = _write_text(tmp_path, "config2.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="vacio.xml"/>\n'
        "  </module>\n"
        "</config>\n"))
    assert "está vacío (0 bytes)" in run_logic.check_config_inputs(str(config))


def test_check_config_inputs_salta_null_y_urls(tmp_path):
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="facilities">\n'
        '    <param name="inputFacilitiesFile" value="null"/>\n'
        "  </module>\n"
        "</config>\n"))
    assert run_logic.check_config_inputs(str(config)) == ""
    url = _write_text(tmp_path, "config2.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" '
        'value="https://example.org/net.xml.gz"/>\n'
        "  </module>\n"
        "</config>\n"))
    assert run_logic.check_config_inputs(str(url)) == ""


def test_check_config_inputs_comprimido_solo_existencia(tmp_path):
    """Un `.gz` no se parsea como XML crudo: solo existencia/tamaño."""
    import gzip
    path = tmp_path / "network.xml.gz"
    with gzip.open(path, "wb") as handle:
        handle.write(b"<network/>")
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml.gz"/>\n'
        "  </module>\n"
        "</config>\n"))
    assert run_logic.check_config_inputs(str(config)) == ""


def test_validate_run_inputs_integra_check_de_inputs(tmp_path):
    java = _fake_java(tmp_path / "java.exe")
    jar = tmp_path / "matsim.jar"
    jar.write_bytes(b"PK\x03\x04fake")
    _write_text(tmp_path, "network.xml", "<network><nodes/></network>")
    config = _write_text(tmp_path, "config.xml", (
        "<config>\n"
        '  <module name="network">\n'
        '    <param name="inputNetworkFile" value="network.xml"/>\n'
        "  </module>\n"
        "</config>\n"))
    error = run_logic.validate_run_inputs(
        str(java), str(jar), "Main", 8, str(config), str(tmp_path / "out"))
    assert "NINGÚN nodo" in error
