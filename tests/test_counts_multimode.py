"""counts_v2 multimodo: una estación por modo y GEH contra el modo correcto.

counts_v2 admite varios grupos ``<measurements type="volumes">`` por
``<location>`` (uno por ``networkMode``): cada grupo es una estación propia
y el GEH solo compara cada modo contra volúmenes simulados DE ese modo.
"""

import pytest

from matsimkit.calibration import LinkVolumes, calibrate, geh, summary
from matsimkit.counts import (CountsData, CountsError, CountStation,
                              read_counts, write_counts_xml)

MULTIMODE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<counts name="multi" description="prueba" year="2026">
  <location refId="l1" id="s1" x="1.0" y="2.0">
    <measurements type="volumes" networkMode="car" interval="3600">
      <value t="0" val="100"/>
      <value t="3600" val="200"/>
    </measurements>
    <measurements type="volumes" networkMode="bus" interval="3600">
      <value t="0" val="10"/>
      <value t="3600" val="20"/>
    </measurements>
    <measurements type="volumes" networkMode="any_vehicle" interval="3600">
      <value t="0" val="110"/>
      <value t="3600" val="220"/>
    </measurements>
  </location>
</counts>
"""


# ------------------------------------------------------- una estación/modo


def test_v2_multimodo_una_estacion_por_grupo(tmp_path):
    """car + bus + any_vehicle en la misma location → 3 estaciones."""
    path = tmp_path / "counts.xml"
    path.write_text(MULTIMODE_XML, encoding="utf-8")
    data = read_counts(str(path))
    assert data.fmt == "counts_v2"
    assert len(data) == 3
    car, bus, any_vehicle = data.stations
    assert car.mode == "car" and bus.mode == "bus" \
        and any_vehicle.mode == "any_vehicle"
    assert car.volumes == {1: 100.0, 2: 200.0}
    assert bus.volumes == {1: 10.0, 2: 20.0}
    assert any_vehicle.volumes == {1: 110.0, 2: 220.0}
    assert car.total == 300.0 and bus.total == 30.0 \
        and any_vehicle.total == 330.0
    # Las tres comparten link, estación y coordenadas de la <location>.
    assert all(s.link_id == "l1" and s.station_id == "s1"
               and (s.x, s.y) == (1.0, 2.0) for s in data.stations)


def test_v2_multimodo_agrega_por_modo():
    counts = _read(MULTIMODE_XML)
    assert counts.observed_by_mode() == {
        ("l1", "car"): 300.0,
        ("l1", "bus"): 30.0,
        ("l1", "any_vehicle"): 330.0,
    }
    assert counts.hourly_by_mode()[("l1", "bus")] == {1: 10.0, 2: 20.0}


def _read(xml: str) -> CountsData:
    import tempfile, pathlib  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "counts.xml"
        path.write_text(xml, encoding="utf-8")
        return read_counts(str(path))


# ------------------------------------------------------ duplicados link/modo


def test_duplicado_mismo_link_y_modo_es_error(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">\n'
        '  <location refId="l1">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="0" val="1"/></measurements></location>\n'
        '  <location refId="l1">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="0" val="2"/></measurements></location>\n'
        "</counts>", encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts(str(path))
    assert "más de una estación" in str(info.value)
    assert "'car'" in str(info.value)


def test_car_y_bus_en_el_mismo_link_pasan(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">\n'
        '  <location refId="l1">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="0" val="1"/></measurements></location>\n'
        '  <location refId="l1">'
        '<measurements type="volumes" networkMode="bus" interval="3600">'
        '<value t="0" val="2"/></measurements></location>\n'
        "</counts>", encoding="utf-8")
    data = read_counts(str(path))
    assert [s.mode for s in data.stations] == ["car", "bus"]
    assert data.warnings == ()


def test_v2_avisos_de_omision_se_conservan(tmp_path):
    """Grupo sin <value> avisa; location solo con velocities avisa."""
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">\n'
        '  <location refId="l1">'
        '<measurements type="volumes" networkMode="bus" interval="3600"/>'
        "</location>\n"
        '  <location refId="l2">'
        '<measurements type="velocities" networkMode="car" interval="3600">'
        '<value t="0" val="50"/></measurements></location>\n'
        '  <location refId="l3">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="0" val="7"/></measurements></location>\n'
        "</counts>", encoding="utf-8")
    data = read_counts(str(path))
    assert len(data) == 1 and data.stations[0].link_id == "l3"
    assert any("sin <value>" in w and "bus" in w for w in data.warnings)
    assert any("no tiene" in w and "l2" in w for w in data.warnings)


# ------------------------------------------------------- GEH por modo


def _counts(stations) -> CountsData:
    return CountsData(stations=tuple(stations))


def test_geh_compara_cada_estacion_con_su_modo():
    counts = _counts([
        CountStation(link_id="l1", total=100.0,
                     volumes={hour: 100.0 for hour in range(1, 25)},
                     mode="car"),
        CountStation(link_id="l1", total=30.0,
                     volumes={hour: 30.0 for hour in range(1, 25)},
                     mode="bus"),
    ])
    volumes = LinkVolumes(daily={"l1": 100.0}, mode="car")
    results = calibrate(counts, volumes)
    by_mode = {item.mode: item for item in results}
    assert by_mode["car"].geh == 0.0
    assert by_mode["car"].modelled == 100.0
    # La estación de bus SE CONSERVA pero SIN GEH: no se compara contra car.
    assert by_mode["bus"].geh is None
    assert by_mode["bus"].modelled is None
    assert by_mode["bus"].observed == 30.0
    assert "bus" in by_mode["bus"].mode_note
    report = summary(results)
    assert report["mode_excluded"] == 1
    assert report["evaluated"] == 1


def test_geh_any_vehicle_cuenta_como_car():
    counts = _counts([CountStation(
        link_id="l1", total=110.0,
        volumes={hour: 110.0 for hour in range(1, 25)},
        mode="any_vehicle")])
    result = calibrate(counts, LinkVolumes(daily={"l1": 110.0}, mode="car"))[0]
    assert result.geh == 0.0 and result.mode_note == ""


def test_geh_fuente_que_mezcla_modos_excluye_estaciones_con_modo():
    """linkstats/eventos (modos mezclados): solo la estación sin modo compara."""
    counts = _counts([
        CountStation(link_id="l1", total=100.0,
                     volumes={hour: 100.0 for hour in range(1, 25)}),
        CountStation(link_id="l1", total=30.0,
                     volumes={hour: 30.0 for hour in range(1, 25)},
                     mode="bus"),
    ])
    volumes = LinkVolumes(daily={"l1": 100.0})  # mode="" = mezcla de modos
    results = calibrate(counts, volumes)
    by_mode = {item.mode: item for item in results}
    assert by_mode[""].geh == 0.0  # heredado: sin modo se compara igual
    assert by_mode["bus"].geh is None and by_mode["bus"].mode_note


def test_geh_vol_bus_compara_contra_vol_bus():
    counts = _counts([CountStation(
        link_id="l1", total=30.0,
        volumes={hour: 30.0 for hour in range(1, 25)}, mode="bus")])
    result = calibrate(counts, LinkVolumes(daily={"l1": 40.0}, mode="bus"))[0]
    assert result.geh == pytest.approx(geh(40.0, 30.0))


def test_estacion_modo_sin_geh_no_dispara_el_error_de_cobertura():
    """Una estación excluida por modo no exige fuente horaria ni falla."""
    counts = _counts([CountStation(link_id="l1", total=5.0,
                                   volumes={1: 5.0}, mode="bus")])
    result = calibrate(counts, LinkVolumes(daily={"l1": 100.0}, mode="car"))[0]
    assert result.geh is None and result.mode_note
    report = summary([result])
    assert report["mode_excluded"] == 1 and report["evaluated"] == 0
    # El excluido por modo no se repite en «sin volumen simulado».
    assert report["unmatched"] == 0


# ------------------------------------------------------- escritura counts_v1


def test_write_v1_rechaza_car_y_bus_en_el_mismo_link(tmp_path):
    """counts_v1 solo admite una estación por link: car+bus es error claro."""
    path = tmp_path / "counts.xml"
    with pytest.raises(CountsError) as info:
        write_counts_xml(str(path), [
            CountStation(link_id="l1", total=100.0,
                         volumes={1: 100.0}, mode="car"),
            CountStation(link_id="l1", total=10.0,
                         volumes={1: 10.0}, mode="bus"),
        ])
    message = str(info.value)
    assert "counts_v1" in message and "l1" in message
    assert "car" in message and "bus" in message


def test_write_v1_acepta_un_modo_por_link(tmp_path):
    """Modos distintos en links distintos (o un link con un modo) escribe."""
    path = tmp_path / "counts.xml"
    data = write_counts_xml(str(path), [
        CountStation(link_id="l1", total=100.0, volumes={1: 100.0},
                     mode="car"),
        CountStation(link_id="l2", total=10.0, volumes={1: 10.0}, mode="bus"),
    ])
    assert data.fmt == "counts_v1"
    text = path.read_text(encoding="utf-8")
    assert text.count("<count ") == 2

