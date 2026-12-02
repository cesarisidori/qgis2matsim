"""Escritura de ``counts.xml`` v1: validación y round-trip con el lector.

El estándar de MATSim es 1..24 (la hora 0 es una etiqueta de inicio de hora y
llega ya normalizada); un ``loc_id`` repetido y un volumen negativo son
errores accionables.
"""

import xml.etree.ElementTree as ET
from datetime import date

import pytest

from matsimkit.counts import (CountStation, CountsData, CountsError,
                              read_counts_xml, write_counts_xml)


def _full_day(value=10.0):
    return {hour: value for hour in range(1, 25)}


def _station(link_id, volumes, station_id="", x=None, y=None):
    return CountStation(link_id=link_id, total=sum(volumes.values()),
                        volumes=volumes, station_id=station_id, x=x, y=y)


def test_round_trip_horario_intacto(tmp_path):
    path = tmp_path / "counts.xml"
    stations = [
        _station("106083", _full_day(10.0), "1113"),
        _station("s90797", {1: 5.0, 2: 7.5, 3: 0.0}, "1114"),
    ]

    written = write_counts_xml(str(path), stations, name="rosario",
                               desc="conteo de prueba", year=2026)

    assert written.fmt == "counts_v1"
    assert written.year == 2026
    assert written.source == str(path)
    data = read_counts_xml(str(path))
    assert data.name == "rosario"
    assert data.year == 2026
    assert [station.link_id for station in data.stations] == [
        "106083", "s90797"]
    assert data.stations[0].station_id == "1113"
    assert data.stations[0].volumes == _full_day(10.0)
    assert data.stations[0].total == pytest.approx(240.0)
    assert data.stations[1].volumes == {1: 5.0, 2: 7.5, 3: 0.0}


def test_val_integral_sin_decimales_y_horas_ordenadas(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [_station("l1", {2: 10.0, 1: 4.0})])

    text = path.read_text(encoding="utf-8")
    assert 'val="10"' in text
    assert 'val="10.0"' not in text
    assert text.index('h="1"') < text.index('h="2"')
    assert "xsi:noNamespaceSchemaLocation" in text


def test_decimales_solo_los_necesarios(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [_station("l1", {1: 12.5, 2: 0.1 + 0.2})])

    text = path.read_text(encoding="utf-8")
    assert 'val="12.5"' in text
    assert 'val="0.3"' in text
    volumes = read_counts_xml(str(path)).stations[0].volumes
    assert volumes == {1: 12.5, 2: pytest.approx(0.3)}


def test_coordenadas_se_escriben_y_se_leen(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [
        _station("l1", _full_day(), "c1", x=100.5, y=-200.0)])

    station = read_counts_xml(str(path)).stations[0]
    assert station.x == pytest.approx(100.5)
    assert station.y == pytest.approx(-200.0)


def test_year_por_defecto_es_el_actual(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [_station("l1", _full_day())])

    assert read_counts_xml(str(path)).year == date.today().year


def test_acepta_countsdata_y_hereda_name_y_year(tmp_path):
    path = tmp_path / "counts.xml"
    origin = CountsData(stations=(_station("l1", _full_day()),),
                        name="origen", year=2025)

    written = write_counts_xml(str(path), origin)

    assert written.name == "origen"
    assert written.year == 2025
    assert read_counts_xml(str(path)).name == "origen"


def test_loc_id_duplicado_es_error_accionable(tmp_path):
    path = tmp_path / "counts.xml"
    stations = [_station("l1", _full_day(), "a"),
                _station("l1", _full_day(), "b"),
                _station("l2", _full_day())]

    with pytest.raises(CountsError) as error:
        write_counts_xml(str(path), stations)

    message = str(error.value)
    assert "l1" in message
    assert "duplicad" in message


def test_sin_estaciones_es_error(tmp_path):
    with pytest.raises(CountsError, match="al menos una estación"):
        write_counts_xml(str(tmp_path / "counts.xml"), [])


def test_estacion_sin_volumenes_es_error(tmp_path):
    with pytest.raises(CountsError, match="no tiene vol"):
        write_counts_xml(str(tmp_path / "counts.xml"),
                         [_station("l1", {})])


def test_hora_fuera_de_rango_es_error(tmp_path):
    for hour in (0, 25):
        with pytest.raises(CountsError, match="1..24|entre 1 y 24|1\\.\\.24"):
            write_counts_xml(str(tmp_path / "counts.xml"),
                             [_station("l1", {hour: 1.0})])


def test_valor_negativo_es_error(tmp_path):
    with pytest.raises(CountsError, match="negativo"):
        write_counts_xml(str(tmp_path / "counts.xml"),
                         [_station("l1", {1: -1.0})])


def test_conteo_parcial_se_escribe_tal_cual(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [_station("l1", {3: 4.0, 4: 5.0})])

    station = read_counts_xml(str(path)).stations[0]
    assert station.volumes == {3: 4.0, 4: 5.0}
    assert station.total == pytest.approx(9.0)


def test_un_volume_por_hora_con_el_valor_original(tmp_path):
    """24 horas ⇒ 24 ``<volume>`` (h 1..24) con el valor horario, no el total."""
    path = tmp_path / "counts.xml"
    hourly = {hour: float(hour * 10) for hour in range(1, 25)}

    write_counts_xml(str(path), [_station("l1", hourly)])

    count = ET.parse(path).getroot().find("count")
    volumes = count.findall("volume")
    assert len(volumes) == 24
    assert [int(volume.get("h")) for volume in volumes] == list(range(1, 25))
    assert [float(volume.get("val")) for volume in volumes] == [
        hourly[hour] for hour in range(1, 25)]
    # El total es derivado: no aparece como volumen (3000 no está en 10..240).
    assert all(float(volume.get("val")) != 3000.0 for volume in volumes)
    station = read_counts_xml(str(path)).stations[0]
    assert station.volumes == hourly
    assert station.total == pytest.approx(sum(hourly.values()))


def test_total_es_la_suma_y_nunca_un_volume(tmp_path):
    path = tmp_path / "counts.xml"
    write_counts_xml(str(path), [_station("l1", {3: 4.0, 4: 5.0})])

    text = path.read_text(encoding="utf-8")
    assert 'val="9"' not in text
    station = read_counts_xml(str(path)).stations[0]
    assert station.volumes == {3: 4.0, 4: 5.0}
    assert sum(station.volumes.values()) == pytest.approx(station.total)
