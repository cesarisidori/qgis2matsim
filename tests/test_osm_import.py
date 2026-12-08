"""Tests puros de `matsimkit.osm_import` (sin Qt ni binarios externos)."""

import os
import sys
import zipfile
from pathlib import Path

import pytest

from matsimkit import osm_import as oi


def _fake_java(tmp_path):
    name = "java.exe" if os.name == "nt" else "java"
    path = tmp_path / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return str(path)


def _fake_jar(tmp_path, name="pt2matsim-shaded.jar"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
    return str(path)


def _fake_osm(tmp_path, name="map.osm"):
    path = tmp_path / name
    path.write_text('<?xml version="1.0"?><osm version="0.6"></osm>',
                    encoding="utf-8")
    return str(path)


_GTFS_FILES = ("agency.txt", "stops.txt", "routes.txt", "trips.txt",
               "stop_times.txt", "calendar.txt")


def _gtfs_entries(prefix="", names=_GTFS_FILES):
    return {prefix + name: "header\n" for name in names}


def _write_gtfs_zip(path, entries):
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in entries.items():
            archive.writestr(name, text)
    return str(path)


def _gtfs_folder(tmp_path):
    folder = tmp_path / "gtfs"
    folder.mkdir()
    for name, text in _gtfs_entries().items():
        (folder / name).write_text(text, encoding="utf-8")
    return str(folder)


# ------------------------------------------------------------- pt2matsim


def test_build_pt2matsim_command_sin_gtfs(tmp_path):
    java = _fake_java(tmp_path)
    jar = _fake_jar(tmp_path)
    osm = _fake_osm(tmp_path)
    out = tmp_path / "salida"

    command = oi.build_pt2matsim_command(
        osm, str(out), jar, crs="EPSG:2154", java_exe=java)

    assert command[0] == java
    assert command[1] == "-cp"
    assert command[2] == os.path.normpath(jar)
    assert command[3] == oi.PT2MATSIM_NETWORK_MAIN
    config = Path(command[4])
    assert config.is_file()
    assert config.parent.name == oi.WORK_DIR_NAME  # fuera de la raíz
    text = config.read_text(encoding="utf-8")
    assert 'module name="OsmConverter"' in text
    assert 'name="outputNetworkFile"' in text
    assert 'name="outputCoordinateSystem" value="EPSG:2154"' in text
    assert 'keepWaysWithPublicTransit" value="true"' in text
    assert str(Path(out) / oi.NETWORK_FILENAME) in text


def test_config_pt2matsim_incluye_way_default_params(tmp_path):
    """Sin wayDefaultParams el convertidor descarta todas las ways."""
    command = oi.build_pt2matsim_command(
        _fake_osm(tmp_path), str(tmp_path / "salida"), _fake_jar(tmp_path),
        crs="EPSG:2154", java_exe=_fake_java(tmp_path))
    text = Path(command[4]).read_text(encoding="utf-8")

    sets = text.count('<parameterset type="wayDefaultParams">')
    assert sets == len(oi._DEFAULT_WAY_PARAMS) == 16
    assert text.count("</parameterset>") == sets
    # Carretera y ferrocarril, con freespeed en m/s (no km/h).
    assert '<param name="osmKey" value="highway" />' in text
    assert '<param name="osmValue" value="motorway" />' in text
    assert '<param name="osmValue" value="living_street" />' in text
    assert '<param name="osmKey" value="railway" />' in text
    assert '<param name="osmValue" value="light_rail" />' in text
    assert '<param name="freespeed" value="33.333333333333336" />' in text
    assert '<param name="allowedTransportModes" value="car" />' in text
    assert '<param name="allowedTransportModes" value="rail" />' in text
    assert '<param name="oneway" value="true" />' in text


def test_build_pt2matsim_plan_con_gtfs_anade_transit_schedule(tmp_path):
    java = _fake_java(tmp_path)
    jar = _fake_jar(tmp_path)
    osm = _fake_osm(tmp_path)
    gtfs = _gtfs_folder(tmp_path)
    out = tmp_path / "salida"

    plan = oi.build_pt2matsim_plan(
        osm, str(out), jar, gtfs_dir=gtfs, crs="EPSG:32631",
        java_exe=java)

    assert len(plan) == 2
    network, transit = plan
    assert network[3] == oi.PT2MATSIM_NETWORK_MAIN
    assert transit[3] == oi.PT2MATSIM_GTFS_MAIN
    assert transit[4] == os.path.normpath(gtfs)
    assert transit[5] == oi.GTFS_SAMPLE_DAY
    assert transit[6] == "EPSG:32631"
    assert transit[7] == str(Path(out) / oi.TRANSIT_SCHEDULE_FILENAME)
    # Sin GTFS no hay segundo paso.
    assert len(oi.build_pt2matsim_plan(
        osm, str(out), jar, crs="EPSG:32631", java_exe=java)) == 1


def test_pt2matsim_rechaza_crs_geografico(tmp_path):
    with pytest.raises(oi.OsmImportError, match="geográfico"):
        oi.build_pt2matsim_command(
            _fake_osm(tmp_path), str(tmp_path / "out"),
            _fake_jar(tmp_path), crs="EPSG:4326",
            java_exe=_fake_java(tmp_path))


def test_pt2matsim_rechaza_pbf(tmp_path):
    osm = _fake_osm(tmp_path, "map.osm.pbf")
    with pytest.raises(oi.OsmImportError) as error:
        oi.build_pt2matsim_command(
            osm, str(tmp_path / "out"), _fake_jar(tmp_path),
            crs="EPSG:2154", java_exe=_fake_java(tmp_path))
    text = str(error.value)
    assert "PBF" in text
    assert "osmium cat" in text


def test_pt2matsim_sin_jar_da_mensaje_de_instalacion(tmp_path):
    with pytest.raises(oi.OsmImportError, match="shaded.jar"):
        oi.build_pt2matsim_command(
            _fake_osm(tmp_path), str(tmp_path / "out"),
            str(tmp_path / "no-existe.jar"), crs="EPSG:2154",
            java_exe=_fake_java(tmp_path))


def test_pt2matsim_sin_java_da_mensaje_accionable(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "find_java", lambda *args, **kwargs: None)
    with pytest.raises(oi.OsmImportError, match="java -version"):
        oi.build_pt2matsim_command(
            _fake_osm(tmp_path), str(tmp_path / "out"),
            _fake_jar(tmp_path), crs="EPSG:2154", java_exe="java")


# ------------------------------------------------------------ netconvert


def test_build_netconvert_command_exe_explicito(tmp_path):
    osm = _fake_osm(tmp_path)
    exe = tmp_path / ("netconvert.exe" if os.name == "nt" else "netconvert")
    exe.write_bytes(b"")
    out = tmp_path / "salida"

    command = oi.build_netconvert_command(
        osm, str(out), netconvert_exe=str(exe), crs="EPSG:32631")

    assert command[0] == os.path.normpath(str(exe))
    assert command[1] == "--osm-files"
    assert command[2] == os.path.normpath(osm)
    assert command[3] == "--matsim-output"
    assert command[4] == str(Path(out) / oi.NETWORK_FILENAME)
    # Coordenadas proyectadas completas: sin este flag netconvert desplaza al
    # origen y el escritor MATSim de SUMO no escribe el <location netOffset>,
    # así que la importación deja las capas fuera del mapa (bug real).
    assert command[5] == "--offset.disable-normalization"
    assert command[6] == "--proj"
    assert "+proj=utm +zone=31" in command[7]
    assert "--output-file" not in command


def test_build_netconvert_command_desde_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / ("netconvert.exe" if os.name == "nt" else "netconvert")
    exe.write_bytes(b"")
    os.chmod(exe, 0o755)  # POSIX: shutil.which exige permiso de ejecución
    # Aísla el sondeo: solo cuenta el PATH inyectado (nada de SUMO_HOME ni
    # Program Files/Eclipse de la máquina).
    real = oi.find_netconvert
    monkeypatch.setattr(
        oi, "find_netconvert",
        lambda netconvert_exe=None, env=None: real(
            netconvert_exe, {"PATH": str(bin_dir)}))

    command = oi.build_netconvert_command(
        _fake_osm(tmp_path), str(tmp_path / "out"), crs="EPSG:2154")
    assert Path(command[0]).name.lower().startswith("netconvert")
    assert Path(command[0]).parent == bin_dir


def test_netconvert_rechaza_pbf(tmp_path):
    with pytest.raises(oi.OsmImportError) as error:
        oi.build_netconvert_command(
            _fake_osm(tmp_path, "map.pbf"), str(tmp_path / "out"),
            netconvert_exe=sys.executable, crs="EPSG:2154")
    assert "osmium cat" in str(error.value)


def test_netconvert_sin_ejecutable_da_mensaje_de_sumo(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "find_netconvert", lambda *args, **kwargs: None)
    with pytest.raises(oi.OsmImportError, match="SUMO"):
        oi.build_netconvert_command(
            _fake_osm(tmp_path), str(tmp_path / "out"), crs="EPSG:2154")


def test_proj4_para_crs_conocidos(tmp_path):
    assert "+proj=lcc" in oi.proj4_for_crs("EPSG:2154")
    assert oi.proj4_for_crs("EPSG:32631").startswith("+proj=utm +zone=31")
    assert "+south" in oi.proj4_for_crs("32733")
    assert oi.proj4_for_crs("+proj=utm +zone=10 +datum=WGS84") == (
        "+proj=utm +zone=10 +datum=WGS84")
    with pytest.raises(oi.OsmImportError, match="geográfico"):
        oi.proj4_for_crs("EPSG:4326")


def test_crs_exotico_usa_osr_y_no_importa_pyproj(monkeypatch):
    """Con el backend osr registrado (QGIS), pyproj no se importa.

    Regresión del doble PROJ: el diálogo OSM resuelve CRS fuera de las tablas
    rápidas y antes importaba pyproj como último recurso.
    """
    pytest.importorskip("osgeo.osr", reason="requiere el backend osr (QGIS)")
    from matsimkit import crs as crs_mod
    from qgis2matsim.crs_backend import register_qgis_crs_backend

    crs_mod.set_backend(None)
    try:
        assert register_qgis_crs_backend() == ""
        # Si algo intentara `import pyproj`, fallaría (no es el backend).
        monkeypatch.setitem(sys.modules, "pyproj", None)

        # Fuera de _GEOGRAPHIC_EPSG/_KNOWN_PROJ4/UTM: decide osr.
        assert oi.is_geographic_crs("EPSG:4230") is True
        assert oi.is_geographic_crs("EPSG:27700") is False
        assert oi.is_geographic_crs("ESPG:1") is None
        assert oi.proj4_for_crs("EPSG:27700").startswith("+proj=tmerc")
        with pytest.raises(oi.OsmImportError, match="geográfico"):
            oi.proj4_for_crs("EPSG:4230")
    finally:
        crs_mod.set_backend(None)


# ----------------------------------------------------------- detección


def test_detect_outputs_red_y_horario_opcional(tmp_path):
    assert oi.detect_outputs(tmp_path) == oi.OsmOutputs(str(tmp_path))

    network = tmp_path / oi.NETWORK_FILENAME
    network.write_text("<network/>", encoding="utf-8")
    outputs = oi.detect_outputs(tmp_path)
    assert outputs.has_network
    assert outputs.network == str(network)
    assert outputs.transit_schedule is None

    schedule = tmp_path / oi.TRANSIT_SCHEDULE_FILENAME
    schedule.write_text("<transitSchedule/>", encoding="utf-8")
    outputs = oi.detect_outputs(tmp_path)
    assert outputs.transit_schedule == str(schedule)


def test_detect_outputs_carpeta_inexistente(tmp_path):
    outputs = oi.detect_outputs(tmp_path / "no-existe")
    assert outputs.network is None
    assert not outputs.has_network


# ---------------------------------------------------------- dependencias


def test_tool_missing_message_pt2matsim():
    text = oi.tool_missing_message("pt2matsim")
    assert "shaded.jar" in text
    assert "github.com/matsim-org/pt2matsim" in text


def test_tool_missing_message_netconvert():
    text = oi.tool_missing_message("netconvert")
    assert "SUMO" in text
    assert "SUMO_HOME" in text
    assert "netconvert" in text


def test_tool_missing_message_java():
    text = oi.tool_missing_message("java")
    assert "java -version" in text
    assert "PATH" in text


def test_tool_missing_message_desconocida_lista_opciones():
    text = oi.tool_missing_message("otra")
    assert "pt2matsim" in text and "netconvert" in text


def test_check_pt2matsim_valido_y_ausente(tmp_path):
    jar = _fake_jar(tmp_path)
    java = _fake_java(tmp_path)
    assert oi.check_pt2matsim(jar, java) is None

    assert "GitHub" in oi.check_pt2matsim("", java) or \
        "github.com" in oi.check_pt2matsim("", java)
    missing = oi.check_pt2matsim(str(tmp_path / "no.jar"), java)
    assert "no existe" in missing

    bogus = tmp_path / "bogus.jar"
    bogus.write_text("no soy un zip", encoding="utf-8")
    assert "no parece un .jar" in oi.check_pt2matsim(str(bogus), java)


def test_check_pt2matsim_sin_java(tmp_path, monkeypatch):
    monkeypatch.setattr(oi, "find_java", lambda *args, **kwargs: None)
    message = oi.check_pt2matsim(_fake_jar(tmp_path), "")
    assert "Java" in message


def test_check_netconvert_con_env_inyectado(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / ("netconvert.exe" if os.name == "nt" else "netconvert")
    exe.write_bytes(b"")
    os.chmod(exe, 0o755)  # POSIX: shutil.which exige permiso de ejecución
    env = {"PATH": str(bin_dir)}
    # Hermético: si este intérprete tiene `eclipse-sumo` instalado, el
    # fallback pip del núcleo lo encontraría y el test de ausencia fallaría.
    monkeypatch.setattr(oi, "_pip_netconvert", lambda: None)
    assert oi.find_netconvert(None, env) == str(exe)
    assert oi.check_netconvert(None, env) is None
    assert "SUMO" in oi.check_netconvert(None, {"PATH": str(tmp_path / "vacio")})


def test_find_netconvert_usa_el_paquete_pip_como_ultimo_recurso(
        tmp_path, monkeypatch):
    """Sin SUMO instalado, el wheel `eclipse-sumo` aporta el binario."""
    package = tmp_path / "site-packages" / "sumo"
    bin_dir = package / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / ("netconvert.exe" if os.name == "nt" else "netconvert")
    exe.write_bytes(b"")

    class FakeSpec:
        submodule_search_locations = [str(package)]

    calls = []

    def find_spec(name):
        calls.append(name)
        return FakeSpec() if name == "sumo" else None

    monkeypatch.setattr(oi.importlib.util, "find_spec", find_spec)

    assert oi.find_netconvert(None, {"PATH": ""}) == str(exe)
    assert calls == ["sumo"]


def test_find_netconvert_cae_a_purelib_si_find_spec_falla(
        tmp_path, monkeypatch):
    """Sin `sumo` importable, se prueba `<purelib>/sumo/bin` directamente."""
    purelib = tmp_path / "purelib"
    bin_dir = purelib / "sumo" / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / ("netconvert.exe" if os.name == "nt" else "netconvert")
    exe.write_bytes(b"")

    monkeypatch.setattr(oi.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(oi.sysconfig, "get_paths",
                        lambda: {"purelib": str(purelib)})

    assert oi.find_netconvert(None, {"PATH": ""}) == str(exe)


def test_find_netconvert_sumo_home_gana_al_paquete_pip(
        tmp_path, monkeypatch):
    """SUMO instalado en el sistema tiene prioridad sobre el wheel pip."""
    home = tmp_path / "sumo-home"
    bin_dir = home / "bin"
    bin_dir.mkdir(parents=True)
    system_exe = bin_dir / ("netconvert.exe" if os.name == "nt"
                            else "netconvert")
    system_exe.write_bytes(b"")

    wheel = tmp_path / "wheel" / "sumo"
    (wheel / "bin").mkdir(parents=True)
    (wheel / "bin" / ("netconvert.exe" if os.name == "nt"
                      else "netconvert")).write_bytes(b"")

    class FakeSpec:
        submodule_search_locations = [str(wheel)]

    monkeypatch.setattr(oi.importlib.util, "find_spec",
                        lambda name: FakeSpec())
    assert oi.find_netconvert(
        None, {"PATH": "", "SUMO_HOME": str(home)}) == str(system_exe)


def test_find_netconvert_explicito_invalido_no_cae_al_paquete_pip(
        tmp_path, monkeypatch):
    """Una ruta explícita inválida es un error, no un fallback silencioso."""
    package = tmp_path / "site-packages" / "sumo"
    (package / "bin").mkdir(parents=True)
    (package / "bin" / ("netconvert.exe" if os.name == "nt"
                        else "netconvert")).write_bytes(b"")

    class FakeSpec:
        submodule_search_locations = [str(package)]

    monkeypatch.setattr(oi.importlib.util, "find_spec",
                        lambda name: FakeSpec())

    missing = tmp_path / "no" / "netconvert"
    assert oi.find_netconvert(str(missing), {"PATH": ""}) is None


def test_find_java_usa_java_home(tmp_path):
    home = tmp_path / "jdk"
    (home / "bin").mkdir(parents=True)
    exe = home / "bin" / ("java.exe" if os.name == "nt" else "java")
    exe.write_text("", encoding="utf-8")
    assert oi.find_java(None, {"JAVA_HOME": str(home), "PATH": ""}) == str(exe)


def test_find_java_explicito_sin_path_cae_a_java_home(tmp_path):
    """«java» (default del diálogo) no en PATH pero sí en JAVA_HOME."""
    home = tmp_path / "jdk"
    (home / "bin").mkdir(parents=True)
    exe = home / "bin" / ("java.exe" if os.name == "nt" else "java")
    exe.write_text("", encoding="utf-8")
    env = {"JAVA_HOME": str(home), "PATH": str(tmp_path / "vacio")}

    assert oi.find_java("java", env) == str(exe)
    # Una ruta explícita inválida sigue siendo un error, no un fallback.
    assert oi.find_java(str(tmp_path / "no" / "java"), env) is None


# --------------------------------------------------------------- entradas


def test_check_osm_input(tmp_path):
    osm = _fake_osm(tmp_path)
    assert oi.check_osm_input(osm) is None
    assert "no existe" in oi.check_osm_input(str(tmp_path / "no.osm"))
    assert "Selecciona" in oi.check_osm_input("")
    pbf = _fake_osm(tmp_path, "map.pbf")
    assert "osmium" in oi.check_osm_input(pbf)


def test_check_gtfs_input_zip_y_carpeta(tmp_path):
    assert oi.check_gtfs_input("") is None
    folder = _gtfs_folder(tmp_path)
    assert oi.check_gtfs_input(folder) is None

    broken = tmp_path / "sin-stops"
    broken.mkdir()
    (broken / "routes.txt").write_text("route_id\n", encoding="utf-8")
    message = oi.check_gtfs_input(str(broken))
    assert "stops.txt" in message and "trips.txt" in message

    archive = _write_gtfs_zip(tmp_path / "feed.zip", _gtfs_entries())
    assert oi.check_gtfs_input(archive) is None

    incomplete = _write_gtfs_zip(
        tmp_path / "sin-trips.zip",
        _gtfs_entries(names=("agency.txt", "stops.txt", "routes.txt",
                             "stop_times.txt", "calendar.txt")))
    assert "trips.txt" in oi.check_gtfs_input(incomplete)


def test_check_gtfs_input_exige_calendario(tmp_path):
    folder = tmp_path / "sin-calendario"
    folder.mkdir()
    for name in ("agency.txt", "stops.txt", "routes.txt", "trips.txt",
                 "stop_times.txt"):
        (folder / name).write_text("header\n", encoding="utf-8")
    assert "calendar.txt" in oi.check_gtfs_input(str(folder))

    # calendar_dates.txt sola también vale (GtfsFeedImpl acepta una u otra).
    (folder / "calendar_dates.txt").write_text("header\n", encoding="utf-8")
    assert oi.check_gtfs_input(str(folder)) is None


def test_prepare_gtfs_folder_extrae_zip(tmp_path):
    entries = _gtfs_entries()
    entries["data/extra.txt"] = "x\n"
    archive = _write_gtfs_zip(tmp_path / "feed.zip", entries)

    folder = oi.prepare_gtfs_folder(archive, str(tmp_path / "trabajo"))
    assert Path(folder, "stops.txt").is_file()
    assert Path(folder, "data", "extra.txt").is_file()


def test_prepare_gtfs_folder_rechaza_zip_slip(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as feed:
        feed.writestr("../evil.txt", "x")
    with pytest.raises(oi.OsmImportError, match="insegura"):
        oi.prepare_gtfs_folder(str(archive), str(tmp_path / "trabajo"))


# ---------------------------------------------------------------- plan


def test_build_conversion_plan_netconvert_y_pt2matsim(tmp_path):
    java = _fake_java(tmp_path)
    jar = _fake_jar(tmp_path)
    osm = _fake_osm(tmp_path)

    plan = oi.build_conversion_plan(oi.OsmConversionOptions(
        tool=oi.TOOL_NETCONVERT, osm_path=osm,
        out_dir=str(tmp_path / "net"), netconvert_exe=sys.executable,
        crs="EPSG:2154"))
    assert len(plan) == 1
    assert plan[0][1] == "--osm-files"

    plan = oi.build_conversion_plan(oi.OsmConversionOptions(
        tool=oi.TOOL_PT2MATSIM, osm_path=osm,
        out_dir=str(tmp_path / "pt"), jar_path=jar, java_exe=java,
        crs="EPSG:2154"))
    assert len(plan) == 1
    assert plan[0][3] == oi.PT2MATSIM_NETWORK_MAIN

    with pytest.raises(oi.OsmImportError, match="no soportada"):
        oi.build_conversion_plan(oi.OsmConversionOptions(
            tool="otra", osm_path=osm, out_dir=str(tmp_path / "x")))


def test_build_conversion_plan_exige_carpeta_de_salida(tmp_path):
    with pytest.raises(oi.OsmImportError, match="carpeta de salida"):
        oi.build_conversion_plan(oi.OsmConversionOptions(
            tool=oi.TOOL_NETCONVERT, osm_path=_fake_osm(tmp_path),
            out_dir="", netconvert_exe=sys.executable))


def test_build_conversion_plan_valida_out_dir_antes_de_extraer_gtfs(
        tmp_path, monkeypatch):
    """out_dir vacío no debe dejar `_osm2matsim/gtfs` en el CWD."""
    archive = _write_gtfs_zip(tmp_path / "feed.zip", _gtfs_entries())
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    with pytest.raises(oi.OsmImportError, match="carpeta de salida"):
        oi.build_conversion_plan(oi.OsmConversionOptions(
            tool=oi.TOOL_PT2MATSIM, osm_path=_fake_osm(tmp_path),
            out_dir="", gtfs_path=archive, jar_path=_fake_jar(tmp_path),
            java_exe=_fake_java(tmp_path)))
    assert not (cwd / oi.WORK_DIR_NAME).exists()


def test_prepare_gtfs_folder_desciende_a_la_raiz_del_feed(tmp_path):
    archive = _write_gtfs_zip(tmp_path / "feed.zip", _gtfs_entries("feed/"))

    folder = oi.prepare_gtfs_folder(archive, str(tmp_path / "trabajo"))
    assert Path(folder).name == "feed"
    assert Path(folder, "stops.txt").is_file()


def test_prepare_gtfs_folder_rechaza_ruta_con_unidad(tmp_path):
    archive = tmp_path / "drive.zip"
    with zipfile.ZipFile(archive, "w") as feed:
        feed.writestr("C:/evil.txt", "x")
    with pytest.raises(oi.OsmImportError, match="insegura"):
        oi.prepare_gtfs_folder(str(archive), str(tmp_path / "trabajo"))


# ---------------------------------------- JAR oficial (Hito 15.5)


def test_release_y_url_del_jar_oficial_estan_fijadas():
    assert oi.PT2MATSIM_RELEASE == "26.12.1"
    assert oi.PT2MATSIM_JAR_URL == (
        "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/"
        "26.12.1/pt2matsim-26.12.1-shaded.jar")
    assert oi.PT2MATSIM_JAR_URL.startswith("https://repo.matsim.org/")
    assert oi.PT2MATSIM_JAR_URL.endswith("pt2matsim-26.12.1-shaded.jar")


def test_hint_apunta_al_repositorio_maven_y_ya_no_a_releases():
    hint = oi.PT2MATSIM_RELEASE_HINT
    assert "repo.matsim.org/repository/matsim/org/matsim/pt2matsim/" in hint
    assert "asistente" in hint
    assert "releases" not in hint.lower()
