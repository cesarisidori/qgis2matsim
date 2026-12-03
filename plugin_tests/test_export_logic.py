"""Pruebas de la lógica de exportación del plugin, sin QGIS.

`export_logic.do_export` replica el flujo de `matsimkit export`: lee el
escenario origen del GPKG de sesión, carga con `journal=gpkg`, exporta y resume
`export.json`. Los fixtures son los de la suite F1, así que el resultado
contrastado es el comportamiento real de `session.py`: sin ediciones el
passthrough es verbatim, salvo el config, que el export completa a propósito
(`matsimkit.config_enrich`: activityParams/estrategias/countsScaleFactor); con
journal, reserialized. `test_export_sin_nada_que_enriquecer_es_verbatim` fija
el caso en que el enriquecimiento no tiene nada que añadir.
"""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"
FIXTURES = REPO / "tests" / "fixtures"
SCENARIO = FIXTURES / "scenario_min"

if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

_SPEC = importlib.util.spec_from_file_location(
    "qgis2matsim_export_logic", PLUGIN_DIR / "export_logic.py")
export_logic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(export_logic)

do_export = export_logic.do_export
read_gpkg_formats = export_logic.read_gpkg_formats
read_gpkg_source = export_logic.read_gpkg_source
validate_export_paths = export_logic.validate_export_paths

from matsimkit import Scenario, storage  # noqa: E402 - tras fijar sys.path


def _load_session(tmp_path, crs="EPSG:2154", name="sesion.gpkg", src=SCENARIO):
    """GPKG de sesión real (mismo camino que el diálogo de importación)."""
    gpkg = tmp_path / name
    sc = Scenario.load(str(src), out_gpkg=str(gpkg), crs=crs)
    sc.close()
    return gpkg


#: Escenario mínimo donde el enriquecimiento del export no tiene nada que
#: añadir: los dos acttypes ya tienen activityParams, no hay módulo counts, no
#: hay subpoblaciones y los modos de los legs están en `routing.networkModes`.
_CONFIG_SIN_PENDIENTES = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE config SYSTEM "http://www.matsim.org/files/dtd/config_v2.dtd">
<config>
  <module name="global">
    <param name="coordinateSystem" value="EPSG:2154"/>
  </module>
  <module name="routing">
    <param name="networkModes" value="car"/>
  </module>
  <module name="scoring">
    <parameterset type="scoringParameters">
      <parameterset type="activityParams">
        <param name="activityType" value="home"/>
        <param name="typicalDuration" value="43200"/>
      </parameterset>
      <parameterset type="activityParams">
        <param name="activityType" value="work"/>
        <param name="typicalDuration" value="28800"/>
      </parameterset>
      <parameterset type="modeParams">
        <param name="constant" value="0.0"/>
        <param name="dailyMonetaryConstant" value="0.0"/>
        <param name="dailyUtilityConstant" value="0.0"/>
        <param name="marginalUtilityOfDistance_util_m" value="0.0"/>
        <param name="marginalUtilityOfTraveling_util_hr" value="-6.0"/>
        <param name="mode" value="car"/>
        <param name="monetaryDistanceRate" value="0.0"/>
      </parameterset>
    </parameterset>
  </module>
</config>
"""

_POPULATION_SIN_PENDIENTES = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">
<population>
  <person id="p1">
    <plan selected="yes">
      <activity type="home" x="100.0" y="200.5" end_time="08:15:00" link="l1"/>
      <leg mode="car" dep_time="08:15:00" trav_time="00:10:00"/>
      <activity type="work" x="500.0" y="200.5" start_time="08:25:00" link="l3"/>
    </plan>
  </person>
</population>
"""


def _minimal_scenario(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "config.xml").write_text(_CONFIG_SIN_PENDIENTES, encoding="utf-8")
    (src / "population.xml").write_text(_POPULATION_SIN_PENDIENTES, encoding="utf-8")
    return src


def test_export_sin_ediciones_es_verbatim(tmp_path):
    """Sin journal el passthrough es verbatim, salvo el config (enriquecido).

    El fixture no declara activityParams para sus acttypes (home/work) ni tiene
    nada más que completar, así que el export le añade el bloque scoring
    (`config_enrich`) y `config.xml` queda reserialized SIN ninguna edición. El
    caso sin nada que enriquecer está en
    `test_export_sin_nada_que_enriquecer_es_verbatim`.
    """
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    pasos = []
    ok, msg, summary = do_export(str(gpkg), str(out_dir), progress=pasos.append)

    assert ok is True, msg
    assert pasos == [10, 30, 70, 90]
    assert summary["export_json"] == str(out_dir / "export.json")
    assert summary["crs"] == "EPSG:2154"
    assert (out_dir / "network.xml").read_bytes() == (
        SCENARIO / "network.xml").read_bytes()
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert statuses["network.xml"] == "verbatim"
    assert statuses["config.xml"] == "reserialized"  # enriquecido, no editado
    assert statuses["population.xml"] == "verbatim"  # R0: sin normalización implícita
    assert set(statuses.values()) == {"verbatim", "reserialized"}
    assert summary["counts"]["reserialized"] == 1  # config
    assert summary["counts"]["verbatim"] == len(summary["files"]) - 1
    # el único cambio del config es el que añade el enriquecimiento del export
    config = (out_dir / "config.xml").read_text(encoding="utf-8")
    assert 'name="activityType" value="home"' in config
    assert 'name="activityType" value="work"' in config
    # GPKG sin journal: el replay se ejecuta y no aplica nada.
    assert summary["journal"] == {"applied": 0, "ignored": []}
    assert "verbatim" in msg and "aplicado=0" in msg


def test_export_sin_nada_que_enriquecer_es_verbatim(tmp_path):
    """Sin ediciones NI nada que completar: el config se enriquece solo para añadir walk (fallback MATSim)."""
    src = _minimal_scenario(tmp_path)
    gpkg = _load_session(tmp_path, src=src)

    out_dir = tmp_path / "out"
    ok, msg, summary = do_export(str(gpkg), str(out_dir))

    assert ok is True, msg
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert set(statuses) == {"config.xml", "population.xml"}
    # El config se reserializa para añadir walk modeParams (fallback MATSim)
    assert statuses["config.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"
    assert summary["counts"]["reserialized"] == 1
    assert summary["counts"]["verbatim"] == len(summary["files"]) - 1
    # population.xml es verbatim (byte-identical)
    assert (out_dir / "population.xml").read_bytes() == (src / "population.xml").read_bytes()
    # config.xml se reserializa para añadir walk modeParams
    assert summary["journal"] == {"applied": 0, "ignored": []}
    assert "2 archivo(s) (1 verbatim, 1 reserialized" in msg
def test_export_con_journal_reserializa(tmp_path):
    gpkg = _load_session(tmp_path)
    sc = Scenario.load(str(SCENARIO), crs="EPSG:2154")
    sc.conn = storage.open_gpkg(str(gpkg))
    try:
        assert sc.edit_attr("network", "l1", "length", "321.0")
        assert sc.edit_attr("config", "qsim", "param:endTime", "31:45:00")
        sc.conn.commit()
    finally:
        sc.close()

    out_dir = tmp_path / "out"
    ok, msg, summary = do_export(str(gpkg), str(out_dir))
    assert ok is True, msg
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert statuses["network.xml"] == "reserialized"
    assert statuses["config.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"  # R0: sin normalización implícita
    assert summary["journal"]["applied"] == 2
    assert summary["journal"]["ignored"] == []
    assert "aplicado=2" in msg

    exported = Scenario.load(str(out_dir), crs="EPSG:2154")
    try:
        assert exported.docs["network"].links["l1"].node.attrs["length"] == "321.0"
        assert exported.docs["config"].param("qsim", "endTime") == "31:45:00"
    finally:
        exported.close()


def test_export_dir_no_vacio_exige_overwrite(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "previo.txt").write_text("no tocar", encoding="utf-8")

    ok, msg, summary = do_export(str(gpkg), str(out_dir))
    assert ok is False
    assert summary is None
    assert "no está vacío" in msg and "Permitir" in msg
    assert (out_dir / "previo.txt").exists()

    ok, msg, summary = do_export(str(gpkg), str(out_dir), overwrite=True)
    assert ok is True, msg
    assert summary["counts"]["verbatim"] > 0
    assert (out_dir / "export.json").exists()


def test_export_sin_crs_bloqueado(tmp_path):
    gpkg = _load_session(tmp_path, crs=None, name="sin_crs.gpkg")
    ok, msg, summary = do_export(str(gpkg), str(tmp_path / "out"))

    assert ok is False
    assert summary is None
    assert "CRS-001" in msg and "CRS" in msg
    assert not (tmp_path / "out" / "export.json").exists()


def test_export_formats_filtra_y_marca_orphan(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    ok, msg, summary = do_export(str(gpkg), str(out_dir),
                                 formats=["network", "config"])

    assert ok is True, msg
    assert (out_dir / "network.xml").exists()
    assert not (out_dir / "population.xml").exists()
    orphans = [entry["file"] for entry in summary["files"]
               if entry["status"] == "orphan"]
    assert "population.xml" in orphans
    assert summary["counts"]["orphan"] == len(orphans)
    payload = json.loads((out_dir / "export.json").read_text(encoding="utf-8"))
    assert [entry["file"] for entry in payload["files"]
            if entry["status"] == "orphan"] == orphans


def test_export_ok_aunque_no_se_relea_export_json(tmp_path, monkeypatch):
    """P4: el payload de `sc.export` manda; la relectura es solo verificación."""
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"

    def boom(*_args, **_kwargs):
        raise ValueError("json ilegible")

    monkeypatch.setattr(export_logic.json, "load", boom)

    ok, msg, summary = do_export(str(gpkg), str(out_dir))

    assert ok is True, msg
    assert "Aviso" in msg and "en memoria" in msg
    assert (out_dir / "export.json").exists()
    assert summary["files"]
    # El único desfase es el enriquecimiento del config (activityParams);
    # population.xml sigue verbatim (el export no la normaliza).
    statuses = {entry["file"]: entry["status"] for entry in summary["files"]}
    assert statuses["config.xml"] == "reserialized"
    assert statuses["population.xml"] == "verbatim"
    assert summary["counts"]["reserialized"] == 1  # config
    assert summary["counts"]["verbatim"] == len(summary["files"]) - 1


def test_validaciones_de_entrada(tmp_path):
    out_dir = tmp_path / "out"

    ok, msg, _ = do_export("", str(out_dir))
    assert ok is False and "GeoPackage" in msg

    ok, msg, _ = do_export(str(tmp_path / "no_existe.gpkg"), str(out_dir))
    assert ok is False and "no existe" in msg

    gpkg = _load_session(tmp_path)
    ok, msg, _ = do_export(str(gpkg), "")
    assert ok is False and "directorio de salida" in msg

    archivo = tmp_path / "archivo.txt"
    archivo.write_text("x", encoding="utf-8")
    ok, msg, _ = do_export(str(gpkg), str(archivo))
    assert ok is False and "no es un directorio" in msg

    falso = tmp_path / "falso.gpkg"
    sqlite3.connect(str(falso)).close()
    ok, msg, _ = do_export(str(falso), str(out_dir))
    assert ok is False and "escenario registrado" in msg


def test_read_gpkg_source_y_formatos(tmp_path):
    gpkg = _load_session(tmp_path)
    assert read_gpkg_source(str(gpkg)) == str(SCENARIO)
    formats = read_gpkg_formats(str(gpkg))
    assert "network" in formats and "config" in formats and "population" in formats
    assert formats == tuple(sorted(formats))
    assert "unknown" not in formats
    assert read_gpkg_formats("") == ()
    assert read_gpkg_formats(str(tmp_path / "no_existe.gpkg")) == ()
    assert read_gpkg_source(str(tmp_path / "no_existe.gpkg")) is None


def test_read_gpkg_source_distingue_corrupto(tmp_path):
    """P6: un sqlite corrupto/bloqueado no es un GPKG "sin escenario"."""
    corrupto = tmp_path / "corrupto.gpkg"
    corrupto.write_text("no es un gpkg", encoding="utf-8")

    with pytest.raises(export_logic.GpkgReadError):
        read_gpkg_source(str(corrupto))

    msg = validate_export_paths(str(corrupto), str(tmp_path / "out"))
    assert "bloqueado o corrupto" in msg
    assert "escenario registrado" not in msg


def test_validate_export_paths(tmp_path):
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"

    assert "GeoPackage" in validate_export_paths("", str(out_dir))
    assert "no existe" in validate_export_paths(str(tmp_path / "no.gpkg"), str(out_dir))
    assert "directorio de salida" in validate_export_paths(str(gpkg), "")
    assert validate_export_paths(str(gpkg), str(out_dir)) is None

    out_dir.mkdir()
    (out_dir / "x.txt").write_text("x", encoding="utf-8")
    assert "no está vacío" in validate_export_paths(str(gpkg), str(out_dir))
    assert validate_export_paths(str(gpkg), str(out_dir), overwrite=True) is None


def test_export_no_normaliza_la_poblacion_y_la_utilidad_es_explicita(tmp_path):
    """El export NO muta population.xml (R0); limpiar tiempos es opt-in.

    Antes el export reescribía el archivo (ET.parse → OOM, DOCTYPE perdido y
    R0 roto). Ahora un population no editado sale verbatim byte a byte aunque
    contenga 'undefined'; `normalize_population_times` es la vía explícita.
    """
    gpkg = _load_session(tmp_path)
    out_dir = tmp_path / "out"
    ok, msg, _summary = do_export(str(gpkg), str(out_dir))

    assert ok is True, msg
    pop_path = out_dir / "population.xml"
    assert pop_path.exists(), "population.xml no fue exportado"
    assert pop_path.read_bytes() == (SCENARIO / "population.xml").read_bytes()
    assert "undefined" in pop_path.read_text(encoding="utf-8")

    from matsimkit.session import normalize_population_times

    dst = tmp_path / "population_clean.xml"
    changed, notes = normalize_population_times(str(pop_path), str(dst))
    assert changed is True and notes
    content = dst.read_text(encoding="utf-8")
    assert "undefined" not in content
    assert content.startswith(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE population SYSTEM '
        '"http://www.matsim.org/files/dtd/population_v6.dtd">')
