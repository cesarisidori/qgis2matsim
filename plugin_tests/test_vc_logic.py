"""Pruebas puras del cálculo V/C-LOS (sin Qt/QGIS).

Cubren la escala MATSim que motivó el hito 1.3: ``output_links.csv`` es
diario, ``network.xml`` declara capacidad por ``capperiod`` y ``qsim`` la
escala con ``flowCapacityFactor``/muestra. También fijan que los umbrales HCM
y la expresión QGIS salen de una sola fuente (`LOS_THRESHOLDS`).
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPO / "plugin"
for _path in (REPO / "src", PLUGIN_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from qgis2matsim import vc_logic  # noqa: E402


def test_diario_aplica_k_factor_y_flow_capacity_factor():
    """(10000 × 0.1) / (1000 × 0.5) = 2.0, no 10."""
    ratio = vc_logic.vc_ratio(
        10000, 1000, basis=vc_logic.BASIS_DAILY,
        k_factor=0.10, flow_capacity_factor=0.5)
    assert ratio == pytest.approx(2.0)
    assert vc_logic.los_class(ratio) == "F"


def test_diario_k_factor_configurable_y_muestra():
    ratio = vc_logic.vc_ratio(
        20000, 1000, basis=vc_logic.BASIS_DAILY,
        k_factor=0.05, flow_capacity_factor=1.0, sample_scale=0.5)
    # 20000*0.05 = 1000 frente a 1000*1*0.5 = 500 -> 2.0
    assert ratio == pytest.approx(2.0)


def test_capacity_period_normaliza_la_capacidad_a_una_hora():
    """Una capacidad declarada por media hora se duplica al pasar a 1 h."""
    ratio_2h = vc_logic.vc_ratio(
        1000, 500, basis=vc_logic.BASIS_DAILY, k_factor=1.0,
        capacity_period_s=1800)
    assert ratio_2h == pytest.approx(1.0)
    assert vc_logic.capacity_period_seconds("01:00:00") == 3600
    assert vc_logic.capacity_period_seconds("00:30:00") == 1800
    assert vc_logic.capacity_period_seconds("basura") == 3600


def test_horario_es_vc_directo_y_no_aplica_factores():
    """Un volumen de linkstats ya es horario: 900/1000 = 0.9 (LOS E)."""
    ratio = vc_logic.vc_ratio(
        900, 1000, basis=vc_logic.BASIS_HOURLY,
        k_factor=0.01, flow_capacity_factor=0.5, sample_scale=0.1)
    assert ratio == pytest.approx(0.9)
    assert vc_logic.los_class(ratio) == "E"


def test_sin_dato_y_division_por_cero():
    assert vc_logic.vc_ratio(None, 1000) is None
    assert vc_logic.vc_ratio(100, 0) is None
    assert vc_logic.vc_ratio(-1, 1000) is None
    assert vc_logic.los_class(None) == ""


def test_umbrales_hcm_compartidos():
    """La clasificación usa LOS_THRESHOLDS y no una lista paralela."""
    expected = [(0.0, "A"), (0.39, "A"), (0.4, "B"), (0.59, "B"),
                (0.6, "C"), (0.69, "C"), (0.7, "D"), (0.89, "D"),
                (0.9, "E"), (0.99, "E"), (1.0, "F"), (5.0, "F")]
    for ratio, letter in expected:
        assert vc_logic.los_class(ratio) == letter
    assert [upper for upper, _letter in vc_logic.LOS_THRESHOLDS] == [
        0.4, 0.6, 0.7, 0.9, 1.0]


def test_expresion_qgis_usa_la_misma_formula_y_umbrales():
    sql = vc_logic.vc_expression(
        basis=vc_logic.BASIS_DAILY, k_factor=0.1,
        flow_capacity_factor=1.0, capacity_period_s=1800)
    # k en el numerador y 3600/1800 en el denominador.
    assert "0.1" in sql
    assert "* 2" in sql
    los_sql = vc_logic.los_expression(sql)
    for upper, letter in vc_logic.LOS_THRESHOLDS:
        assert f"< {vc_logic.num(upper)}" in los_sql
        assert f"'{letter}'" in los_sql
    assert "'F'" in los_sql


def test_alias_declara_la_base_del_vc():
    daily = vc_logic.vc_field_alias(vc_logic.BASIS_DAILY, 0.1)
    hourly = vc_logic.vc_field_alias(vc_logic.BASIS_HOURLY)
    assert "pico estimada" in daily
    assert "0.1" in daily
    assert "simulada" in hourly


def _write_config(path, flow_capacity_factor, sample_size=None):
    sample = (f'<module name="scenario"><param name="sampleSize" '
              f'value="{sample_size}"/></module>')
    path.write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <module name="qsim">
    <param name="flowCapacityFactor" value="{flow_capacity_factor}"/>
  </module>
  {sample if sample_size is not None else ''}
</config>""", encoding="utf-8")


def test_config_flow_capacity_factor_y_muestra(tmp_path):
    config = tmp_path / "output_config.xml"
    _write_config(config, 0.25, 0.1)
    assert vc_logic.read_flow_capacity_factor(str(config)) == pytest.approx(0.25)
    assert vc_logic.read_sample_size(str(config)) == pytest.approx(0.1)
    assert vc_logic.find_output_config(str(tmp_path)) == str(config)


def test_config_ausente_usa_defaults(tmp_path):
    assert vc_logic.read_flow_capacity_factor("") == 1.0
    assert vc_logic.read_sample_size(str(tmp_path / "nada.xml")) is None
    assert vc_logic.find_output_config(str(tmp_path)) == ""


def test_hora_pico_seleccionada_o_por_mayor_volumen():
    hourly = {"l1": {1: 100, 2: 900}, "l2": {1: 500, 2: 100}}
    # Totales: hora 1 = 600, hora 2 = 1000 -> la hora pico es la 2.
    volumes, hour = vc_logic.volumes_for_hour(hourly)
    assert hour == 2
    assert volumes == {"l1": 900, "l2": 100}
    selected, hour = vc_logic.volumes_for_hour(hourly, hour=1)
    assert hour == 1
    assert selected == {"l1": 100, "l2": 500}


# ------------------------------------------------- escalera V/C → LOS HCM


def test_diario_volumen_alto_capacidad_baja_escalera_los():
    """Escalera de letras HCM con volumen alto y capacidad baja.

    Umbrales (exclusivos por debajo): A < 0.4, B < 0.6, C < 0.7,
    D < 0.9, E < 1.0, y ≥ 1.0 es F. Base diaria, k=0.1, fcf=1.0:
    ratio = (volume × 0.1) / 600.
    """
    # (3000 × 0.1) / 600 = 0.500 → LOS B (≥ 0.4; el caso A con 0.333 es
    # correcto por HCM y lo cubre test_umbrales_hcm_compartidos).
    ratio = vc_logic.vc_ratio(
        3000, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(0.5, abs=1e-3)
    assert vc_logic.los_class(ratio) == "B"

    # (3900 × 0.1) / 600 = 0.650 → LOS C.
    ratio = vc_logic.vc_ratio(
        3900, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(0.65, abs=1e-3)
    assert vc_logic.los_class(ratio) == "C"

    # (4800 × 0.1) / 600 = 0.800 → LOS D.
    ratio = vc_logic.vc_ratio(
        4800, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(0.8, abs=1e-3)
    assert vc_logic.los_class(ratio) == "D"

    # (7000 × 0.1) / 600 = 1.167 ≥ 1.0 → LOS F (por encima del umbral de E).
    ratio = vc_logic.vc_ratio(
        7000, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(1.1667, abs=1e-3)
    assert vc_logic.los_class(ratio) == "F"

    # (8000 × 0.1) / 600 = 1.333 → LOS F.
    ratio = vc_logic.vc_ratio(
        8000, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(1.3333, abs=1e-3)
    assert vc_logic.los_class(ratio) == "F"

    # Volumen ajustado para caer dentro del rango E [0.9, 1.0):
    # (5700 × 0.1) / 600 = 0.95 → LOS E.
    ratio = vc_logic.vc_ratio(
        5700, 600, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert ratio == pytest.approx(0.95)
    assert vc_logic.los_class(ratio) == "E"


def test_diario_flow_capacity_factor_anula_la_muestra_de_demanda():
    """Con flowCapacityFactor=0.1 (muestra del 10 %, como la corrida real)
    qsim escala capacidad Y demanda por igual: el fcf se divide dentro de
    la capacidad y el k_factor ya reduce la demanda, así que el ratio se
    dispara: (2000 × 0.1) / (600 × 0.1) = 200/60 ≈ 3.33 → LOS F.
    (Un V/C > 1 sólo es coherente si la demanda supera la capacidad
    efectiva de la hora; aquí el fcf NO debe anularse con la muestra.)"""
    ratio = vc_logic.vc_ratio(
        2000, 600, basis=vc_logic.BASIS_DAILY,
        k_factor=0.1, flow_capacity_factor=0.1)
    assert ratio == pytest.approx(3.3333, abs=1e-3)
    assert vc_logic.los_class(ratio) == "F"


def test_diario_sample_scale_divide_la_capacidad():
    """`sample_scale` se aplica a la capacidad, no al volumen: la demanda
    de una corrida muestreada YA viene escalada al 100 % en linkstats, así
    que dividir la capacidad por la muestra (× 100) no debe tocarse al
    volumen. (2000 × 0.1) / (600 × 100) = 200/60000 ≈ 0.0033 → LOS A."""
    ratio = vc_logic.vc_ratio(
        2000, 600, basis=vc_logic.BASIS_DAILY,
        k_factor=0.1, sample_scale=100)
    assert ratio == pytest.approx(0.003333, abs=1e-6)
    assert vc_logic.los_class(ratio) == "A"


@pytest.mark.parametrize(
    "percentage,factor",
    [(1, 100.0), (5, 20.0), (10, 10.0), (25, 4.0), (50, 2.0), (100, 1.0)])
def test_sample_factor_desde_porcentaje(percentage, factor):
    """factor = 100/% y su inversa exacta; el volumen se escala igual."""
    assert vc_logic.sample_factor(percentage) == pytest.approx(factor)
    assert vc_logic.percentage_from_sample_factor(factor) == pytest.approx(
        percentage)
    assert vc_logic.sample_percentage_from_factor(factor) == percentage
    assert vc_logic.sample_scale_from_percentage(
        percentage) == pytest.approx(percentage / 100.0)
    assert vc_logic.scaled_volume(80.0, percentage) == pytest.approx(
        80.0 * factor)


@pytest.mark.parametrize("bad", [0, -1, -0.5, "x", None, float("nan"), True])
def test_sample_factor_rechaza_porcentajes_invalidos(bad):
    with pytest.raises(ValueError):
        vc_logic.sample_factor(bad)
    with pytest.raises(ValueError):
        vc_logic.sample_scale_from_percentage(bad)


def test_nearest_sample_percentage_ajusta_y_cae_al_100():
    assert vc_logic.nearest_sample_percentage(33) == 25.0
    assert vc_logic.nearest_sample_percentage(10) == 10.0
    assert vc_logic.nearest_sample_percentage(0) == 100.0
    assert vc_logic.nearest_sample_percentage("basura") == 100.0
    assert vc_logic.sample_percentage_from_factor(0) == 100.0
    assert vc_logic.scaled_volume(None, 10) is None


@pytest.mark.parametrize(
    "percentage,factor",
    [(1, 100.0), (5, 20.0), (10, 10.0), (25, 4.0), (50, 2.0), (100, 1.0)])
def test_diario_sample_percentage_multiplica_el_volumen_diario(
        percentage, factor):
    """El % escala el vol_car diario antes del V/C: mismo resultado que
    multiplicar el volumen por el factor, con la capacidad sin tocar."""
    by_percentage = vc_logic.vc_ratio(
        1000, 1000, basis=vc_logic.BASIS_DAILY, k_factor=0.1,
        sample_percentage=percentage)
    by_volume = vc_logic.vc_ratio(
        1000 * factor, 1000, basis=vc_logic.BASIS_DAILY, k_factor=0.1)
    assert by_percentage == pytest.approx(by_volume)
    assert by_percentage == pytest.approx(10.0 / percentage)
    # Y coincide con la fracción histórica sample_scale = %/100.
    assert by_percentage == pytest.approx(vc_logic.vc_ratio(
        1000, 1000, basis=vc_logic.BASIS_DAILY, k_factor=0.1,
        sample_scale=percentage / 100.0))


def test_vc_expression_y_comentario_con_sample_percentage():
    expr = vc_logic.vc_expression(sample_percentage=10)
    assert 'nullif("capacity", 0) * 0.1' in expr
    comment = vc_logic.vc_field_comment(sample_percentage=10)
    assert "muestra=0.1" in comment
    # La base horaria no aplica la muestra (V/C directo).
    hourly = vc_logic.vc_expression(
        basis=vc_logic.BASIS_HOURLY, sample_percentage=10)
    assert "* 0.1" not in hourly
    with pytest.raises(ValueError):
        vc_logic.vc_ratio(100, 1000, sample_percentage=0)


def test_capacidad_cero_o_negativa_es_sin_dato():
    """capacidad ≤ 0 no puede dar V/C: None y '' (sin dato), nunca crash."""
    assert vc_logic.vc_ratio(2000, 0, basis=vc_logic.BASIS_DAILY) is None
    assert vc_logic.vc_ratio(2000, -600, basis=vc_logic.BASIS_DAILY) is None
    assert vc_logic.los_class(None) == vc_logic.LOS_NONE == ""
