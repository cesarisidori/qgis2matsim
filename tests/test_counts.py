"""Conteos F4: counts.xml v1/v2 y CSV del plugin.

Formatos verificados contra matsim-libs master (counts_v1.xsd,
counts_v2.xsd, CountsReaderMatsimV1/V2.java): horas 1..24 en v1, ``t`` en
segundos y ``interval`` en segundos en v2, ``refId`` como id del link y
coordenadas opcionales. Un link repetido es error (``Counts`` de MATSim
también lo lanza).
"""

import gzip
import sys

import pytest

from matsimkit.compress import CompressUnavailable
from matsimkit.counts import (CountsError, detect_delimiter, read_counts,
                              read_counts_csv, read_counts_xml)

COUNTS_V2 = """<?xml version="1.0" encoding="UTF-8"?>
<counts name="v2" description="prueba" year="2026">
  <location refId="l1" id="s1" name="Calle A" x="10.5" y="20.25">
    <measurements type="volumes" networkMode="truck" interval="3600">
      <value t="0" val="5"/>
    </measurements>
    <measurements type="volumes" networkMode="car" interval="3600">
      <value t="0" val="100"/>
      <value t="3600" val="200"/>
    </measurements>
  </location>
  <location refId="l2" id="s2">
    <measurements type="volumes" networkMode="car" interval="86400">
      <value t="0" val="1234"/>
    </measurements>
  </location>
</counts>
"""


def test_counts_v1_del_fixture(fx):
    data = read_counts(str(fx / "counts_v1.xml"))
    assert data.fmt == "counts_v1"
    assert data.year == 2026
    assert len(data) == 1
    station = data.stations[0]
    assert station.link_id == "l1"
    assert station.station_id == "c1"
    assert station.total == 100.0
    assert station.volumes == {1: 100.0}
    assert station.x is None and station.y is None
    assert data.observed_by_link() == {"l1": 100.0}


def test_counts_v1_suma_horas_y_coordenadas(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<counts name="n" desc="d" year="2025">\n'
        '  <count loc_id="l9" cs_id="9" x="1.5" y="2.5">\n'
        '    <volume h="1" val="10"/>\n'
        '    <volume h="24" val="32.5"/>\n'
        "  </count>\n"
        "</counts>\n", encoding="utf-8")
    data = read_counts_xml(str(path))
    station = data.stations[0]
    assert station.total == 42.5
    assert station.volumes == {1: 10.0, 24: 32.5}
    assert (station.x, station.y) == (1.5, 2.5)
    assert data.name == "n"


def test_counts_v2_emite_una_estacion_por_grupo_de_modo(tmp_path):
    """Cada grupo ``<measurements type="volumes">`` es una estación propia."""
    path = tmp_path / "counts_v2.xml"
    path.write_text(COUNTS_V2, encoding="utf-8")
    data = read_counts(str(path))
    assert data.fmt == "counts_v2"
    assert data.name == "v2"
    truck, car, daily = data.stations
    assert truck.mode == "truck"
    assert truck.volumes == {1: 5.0}
    assert truck.total == 5.0
    assert car.mode == "car"
    assert car.volumes == {1: 100.0, 2: 200.0}
    assert car.total == 300.0
    assert car.station_id == "s1"
    assert (car.x, car.y) == (10.5, 20.25)
    # intervalo diario: un único valor sin desglose horario
    assert daily.mode == "car"
    assert daily.volumes == {}
    assert daily.total == 1234.0
    assert daily.interval_s == 86400


def test_counts_v2_intervalo_de_15_minutos_se_agrega_por_hora(tmp_path):
    path = tmp_path / "quince.xml"
    path.write_text(
        '<counts year="2026">\n'
        '  <location refId="l1">\n'
        '    <measurements type="volumes" networkMode="car" interval="900">\n'
        '      <value t="0" val="25"/>\n'
        '      <value t="900" val="30"/>\n'
        '      <value t="82800" val="7"/>\n'
        "    </measurements>\n"
        "  </location>\n"
        "</counts>\n", encoding="utf-8")
    data = read_counts_xml(str(path))
    assert data.stations[0].volumes == {1: 55.0, 24: 7.0}
    assert data.stations[0].total == 62.0


def test_counts_xml_comprimido_gz(tmp_path):
    path = tmp_path / "counts.xml.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(COUNTS_V2.encode("utf-8"))
    assert read_counts(str(path)).fmt == "counts_v2"


def test_zst_sin_backend_da_mensaje_claro(tmp_path, monkeypatch):
    """Sin `zstandard`, `.zst` falla con la instrucción de instalación."""
    path = tmp_path / "counts.xml.zst"
    path.write_bytes(b"no importa el contenido")
    monkeypatch.setitem(sys.modules, "zstandard", None)
    with pytest.raises(CompressUnavailable) as info:
        read_counts(str(path))
    assert "zstandard" in str(info.value)


def test_counts_xml_zst(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "counts.xml.zst"
    path.write_bytes(zstandard.ZstdCompressor().compress(COUNTS_V2.encode("utf-8")))
    data = read_counts(str(path))
    assert len(data) == 3


@pytest.mark.parametrize("content, message", [
    ('<counts year="2026"><count loc_id="l1"><volume h="25" val="1"/>'
     "</count></counts>", "entre 0 y 24"),
    ('<counts year="2026"><count loc_id="l1"><volume h="0" val="1"/>'
     '<volume h="24" val="1"/></count></counts>', "no cabe en el día"),
    ('<counts year="2026"><count loc_id="l1"><volume h="1" val="-1"/>'
     "</count></counts>", "negativo"),
    ('<counts year="2026"><count loc_id="l1"><volume h="1" val="x"/>'
     "</count></counts>", "numérico"),
    ('<counts year="2026"><count loc_id="l1"><volume h="1" val="1"/>'
     '<volume h="1" val="2"/></count></counts>', "duplicada"),
    ('<counts year="2026"><count loc_id="l1"><volume h="1" val="1"/>'
     "</count><count loc_id=\"l1\"><volume h=\"2\" val=\"1\"/>"
     "</count></counts>", "más de una estación"),
    ('<counts year="2026"><location refId="l1">'
     '<measurements type="volumes" interval="3600">'
     '<value t="90000" val="1"/></measurements></location></counts>',
     "fuera del día"),
    ("<network/>", "raíz"),
    ('<counts year="2026"><count loc_id="l1"/><location refId="l2"/>'
     "</counts>", "mezcla"),
    ('<counts year="2026"/>', "no contiene"),
])
def test_counts_xml_errores_accionables(tmp_path, content, message):
    path = tmp_path / "counts.xml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert message in str(info.value)


def test_counts_xml_estacion_sin_volumenes_v2(tmp_path):
    path = tmp_path / "sin.xml"
    path.write_text(
        '<counts year="2026"><location refId="l1">'
        '<measurements type="velocities" networkMode="car" interval="3600">'
        '<value t="0" val="50"/></measurements></location></counts>',
        encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert "type=\"volumes\"" in str(info.value)


def test_csv_punto_y_coma_y_encabezado_con_acentos(tmp_path):
    path = tmp_path / "conteos.csv"
    path.write_text(
        "Link;Volumen observado\nl1;1200\nl2;0\n", encoding="utf-8")
    data = read_counts_csv(str(path))
    assert data.fmt == "csv"
    assert data.observed_by_link() == {"l1": 1200.0, "l2": 0.0}
    assert data.stations[0].hour is None
    assert data.stations[0].volumes == {}


def test_csv_tabulador_y_columnas_extra(tmp_path):
    path = tmp_path / "conteos.txt"
    path.write_text(
        "id\tnombre\tvolumen\tcomentario\nl1\tA\t10\t-\n", encoding="utf-8")
    data = read_counts_csv(str(path))
    assert data.stations[0].link_id == "l1"
    assert data.stations[0].total == 10.0


def test_csv_horario_agrega_por_link(tmp_path):
    path = tmp_path / "horario.csv"
    path.write_text(
        "link_id,hora,volumen_observado\nl1,1,100\nl1,2,150\nl2,1,10\n",
        encoding="utf-8")
    data = read_counts_csv(str(path))
    assert len(data) == 3
    assert data.observed_by_link() == {"l1": 250.0, "l2": 10.0}
    assert data.hourly_by_link() == {"l1": {1: 100.0, 2: 150.0},
                                     "l2": {1: 10.0}}
    assert data.stations_by_link()["l1"][1].hour == 2


def test_csv_horario_0_23_se_normaliza_a_dia_completo(tmp_path):
    """Etiquetas 0..23 (inicio de hora): 24 valores únicos = día completo."""
    rows = "\n".join(f"l1,{hour},{100 + hour}" for hour in range(24))
    path = tmp_path / "horas0.csv"
    path.write_text(f"link_id,hora,volumen_observado\n{rows}\n",
                    encoding="utf-8")
    data = read_counts_csv(str(path))
    # hora 0 = 00:00–01:00 = hora 1 de MATSim; 23 = 23:00–24:00 = hora 24.
    assert data.hourly_by_link() == {
        "l1": {hour: 100.0 + hour - 1 for hour in range(1, 25)}}
    assert data.stations[0].hour == 1
    assert data.stations[-1].hour == 24


def test_csv_horario_1_24_es_dia_completo(tmp_path):
    """El estándar de MATSim (1..24) pasa sin cambios."""
    rows = "\n".join(f"l1,{hour},100" for hour in range(1, 25))
    path = tmp_path / "horas1.csv"
    path.write_text(f"link_id,hora,volumen_observado\n{rows}\n",
                    encoding="utf-8")
    data = read_counts_csv(str(path))
    assert data.hourly_by_link() == {
        "l1": {hour: 100.0 for hour in range(1, 25)}}
    assert data.stations[0].hour == 1
    assert data.stations[-1].hour == 24


def test_counts_v1_horas_0_23_se_normalizan(tmp_path):
    """Un counts_v1 con ``h`` 0..23 se lee como día completo 1..24."""
    volumes = "".join(f'<volume h="{hour}" val="10"/>' for hour in range(24))
    path = tmp_path / "counts.xml"
    path.write_text(
        f'<counts year="2026"><count loc_id="l1">{volumes}</count></counts>',
        encoding="utf-8")
    data = read_counts_xml(str(path))
    assert data.stations[0].volumes == {hour: 10.0 for hour in range(1, 25)}


def test_csv_latin1_con_enes(tmp_path):
    path = tmp_path / "latin.csv"
    path.write_bytes("link_id,volumen_observado\nl1,10\nPeñalén,20\n"
                     .encode("latin-1"))
    data = read_counts_csv(str(path))
    assert list(data.observed_by_link()) == ["l1", "Peñalén"]


def test_csv_gz(tmp_path):
    path = tmp_path / "conteos.csv.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(b"link_id,volumen_observado\nl1,5\n")
    assert read_counts(str(path)).stations[0].total == 5.0


def test_csv_zst(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    path = tmp_path / "conteos.csv.zst"
    path.write_bytes(zstandard.ZstdCompressor().compress(
        b"link_id,volumen_observado\nl1,7\n"))
    assert read_counts(str(path)).stations[0].total == 7.0


@pytest.mark.parametrize("content, message", [
    ("link_id\nl1\n", "volumen_observado"),
    ("volumen_observado\n10\n", "link_id"),
    ("link_id,volumen_observado\n,10\n", "sin link_id"),
    ("link_id,volumen_observado\nl1,-2\n", "negativo"),
    ("link_id,volumen_observado\nl1,abc\n", "numérico"),
    ("link_id,volumen_observado\nl1,1\nl1,2\n", "repetido"),
    ("link_id,hora,volumen_observado\nl1,25,4\n", "entre 0 y 24"),
    ("link_id,hora,volumen_observado\nl1,-1,4\n", "entre 0 y 24"),
    ("link_id,hora,volumen_observado\nl1,0,4\nl1,24,5\n", "no cabe en el día"),
    ("link_id,hora,volumen_observado\nl1,1,4\nl1,1,5\n", "repetido"),
])
def test_csv_errores_accionables(tmp_path, content, message):
    path = tmp_path / "malo.csv"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_csv(str(path))
    assert message in str(info.value)


def test_read_counts_archivo_inexistente(tmp_path):
    with pytest.raises(CountsError) as info:
        read_counts(str(tmp_path / "nada.xml"))
    assert "No existe" in str(info.value)


def test_read_counts_detecta_por_contenido(tmp_path):
    sin_extension = tmp_path / "conteos"
    sin_extension.write_text("link_id,volumen_observado\nl1,3\n",
                             encoding="utf-8")
    assert read_counts(str(sin_extension)).fmt == "csv"
    como_xml = tmp_path / "conteos.dat"
    como_xml.write_text('<counts year="2026"><count loc_id="l1">'
                        '<volume h="1" val="3"/></count></counts>',
                        encoding="utf-8")
    assert read_counts(str(como_xml)).fmt == "counts_v1"


def test_detect_delimiter():
    assert detect_delimiter("link_id,volumen") == ","
    assert detect_delimiter("link_id;volumen") == ";"
    assert detect_delimiter("link_id\tvolumen") == "\t"
    assert detect_delimiter("link_id|volumen") == "|"
    assert detect_delimiter("link_id") == ","  # sin delimitador: coma
    # empate coma/punto y coma: gana la coma
    assert detect_delimiter("link_id;x,y") == ","


def test_v2_t_no_multiplo_del_intervalo_falla(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026"><location refId="l1">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="1800" val="10"/></measurements></location></counts>',
        encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert "Time value doesn't match the interval!" in str(info.value)


def test_v2_omite_estaciones_sin_volumenes_con_aviso(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">'
        '<location refId="l1"><measurements type="velocities" '
        'networkMode="car" interval="3600"><value t="0" val="50"/>'
        "</measurements></location>"
        '<location refId="l2"><measurements type="volumes" '
        'networkMode="car" interval="3600"><value t="0" val="10"/>'
        "</measurements></location></counts>", encoding="utf-8")
    data = read_counts_xml(str(path))
    assert [station.link_id for station in data.stations] == ["l2"]
    assert len(data.warnings) == 1 and "l1" in data.warnings[0]


def test_csv_mezcla_diario_y_horario_mismo_link_falla(tmp_path):
    path = tmp_path / "mezcla.csv"
    path.write_text(
        "link_id,hora,volumen_observado\nl1,,100\nl1,1,10\n", encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_csv(str(path))
    assert "mezcla filas con y sin hora" in str(info.value)


def test_csv_utf16_da_error_claro(tmp_path):
    path = tmp_path / "utf16.csv"
    path.write_bytes("link_id,volumen_observado\nl1,1\n".encode("utf-16"))
    with pytest.raises(CountsError) as info:
        read_counts_csv(str(path))
    assert "UTF-16" in str(info.value)


def test_csv_encabezado_con_unidades(tmp_path):
    path = tmp_path / "unidades.csv"
    path.write_text("Link ID,Volumen observado (veh/día)\nl1,1200\n",
                    encoding="utf-8")
    data = read_counts_csv(str(path))
    assert data.stations[0].link_id == "l1"
    assert data.stations[0].total == 1200.0


def test_csv_miles_con_punto_y_coma_falla(tmp_path):
    path = tmp_path / "miles.csv"
    path.write_text("link_id;volumen_observado\nl1;1.234\n", encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_csv(str(path))
    assert "separador de miles" in str(info.value)


def test_v1_omite_estacion_sin_volume_con_aviso(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">'
        '<count loc_id="l1"><volume h="1" val="10"/></count>'
        '<count loc_id="l2"/>'
        "</counts>", encoding="utf-8")
    data = read_counts_xml(str(path))
    assert [station.link_id for station in data.stations] == ["l1"]
    assert len(data.warnings) == 1 and "l2" in data.warnings[0]


def test_v1_sin_volumenes_en_ninguna_estacion_falla(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text('<counts year="2026"><count loc_id="l1"/></counts>',
                    encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert "ninguna estación tiene volúmenes" in str(info.value)


def test_v2_measurements_sin_value_se_omite(tmp_path):
    path = tmp_path / "counts.xml"
    path.write_text(
        '<counts year="2026">'
        '<location refId="l1"><measurements type="volumes" networkMode="car" '
        'interval="3600"/></location>'
        '<location refId="l2"><measurements type="volumes" networkMode="car" '
        'interval="3600"><value t="0" val="10"/></measurements></location>'
        "</counts>", encoding="utf-8")
    data = read_counts_xml(str(path))
    assert [station.link_id for station in data.stations] == ["l2"]
    assert any("l1" in warning and "<value>" in warning
               for warning in data.warnings)


@pytest.mark.parametrize("interval", ["7200", "1000", "43200"])
def test_v2_intervalo_no_agregable_es_error(tmp_path, interval):
    path = tmp_path / "counts.xml"
    path.write_text(
        f'<counts year="2026"><location refId="l1">'
        f'<measurements type="volumes" networkMode="car" interval="{interval}">'
        '<value t="0" val="10"/></measurements></location></counts>',
        encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert "supportsHourlyAggregate" in str(info.value)


def test_counts_gz_truncado_da_error_claro(tmp_path):
    complete = tmp_path / "completo.xml.gz"
    payload = ('<counts year="2026"><count loc_id="l1">'
               '<volume h="1" val="10"/></count></counts>').encode("utf-8")
    with gzip.open(complete, "wb") as fh:
        fh.write(payload)
    truncated = tmp_path / "truncado.xml.gz"
    truncated.write_bytes(complete.read_bytes()[:-8])
    with pytest.raises(CountsError) as info:
        read_counts(str(truncated))
    assert "truncado" in str(info.value)


def test_v2_etiquetas_de_fin_estilo_bast(tmp_path):
    """Archivo con bins etiquetados por fin (BASt): t=3600 es la hora 1.

    Si ningún bin abre en t=0 se interpreta la convención de fin de intervalo:
    el perfil queda completo (24 h) y sin desplazar una hora.
    """
    xml = (
        '<counts year="2019"><location refId="l1" id="s1" name="A">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="3600" val="10"/><value t="7200" val="20"/>'
        '<value t="61200" val="90"/><value t="86400" val="40"/>'
        '</measurements></location>'
        '<location refId="l2"><measurements type="volumes" '
        'networkMode="car" interval="3600">'
        '<value t="3600" val="5"/></measurements></location></counts>')
    path = tmp_path / "bast.xml"
    path.write_text(xml, encoding="utf-8")
    data = read_counts_xml(str(path))
    s1 = data.stations[0]
    assert sorted(s1.volumes) == [1, 2, 17, 24]
    assert s1.volumes[1] == 10 and s1.volumes[2] == 20
    assert s1.volumes[17] == 90 and s1.volumes[24] == 40
    assert s1.total == 160
    # Per-file: la segunda estación también se interpreta con la misma
    # convención aunque solo traiga la primera hora.
    s2 = data.stations[1]
    assert s2.volumes == {1: 5}


def test_v2_dialecto_inicio_rechaza_t_86400(tmp_path):
    """Si algún bin abre en t=0, la convención sigue siendo la de inicio."""
    path = tmp_path / "inicio.xml"
    path.write_text(
        '<counts year="2026"><location refId="l1">'
        '<measurements type="volumes" networkMode="car" interval="3600">'
        '<value t="0" val="10"/><value t="3600" val="20"/>'
        '<value t="86400" val="40"/></measurements></location></counts>',
        encoding="utf-8")
    with pytest.raises(CountsError) as info:
        read_counts_xml(str(path))
    assert "más allá de las 24 h" in str(info.value)
