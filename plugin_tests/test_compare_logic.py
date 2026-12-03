"""Comparador A vs B (Hito 3.3), sin QGIS ni Qt.

Cubren `compare_logic.compare_outputs` con fixtures de dos carpetas:
``output_links.xml`` (contrato ligero), ``network.xml`` con capacidades,
``modestats.txt`` y ``scorestats.txt``. El link se compara por id CANÓNICO
(``"1"`` y ``"1.0"`` son el mismo) y el LOS sale de `vc_logic`.
"""

import pathlib

import pytest

from qgis2matsim import compare_logic


def _write(directory: pathlib.Path, name: str, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text, encoding="utf-8")


def _output(directory, volumes, capacities, modestats=None, scorestats=None,
            capperiod="01:00:00"):
    """Carpeta de salida mínima: volúmenes XML + red + stats opcionales."""
    lines = [f'<links capperiod="{capperiod}">']
    for link_id, volume in volumes.items():
        lines.append(f'  <link id="{link_id}" vol_car="{volume}"/>')
    lines.append("</links>")
    _write(directory, "output_links.xml", "\n".join(lines))
    net = [f'<network><nodes/><links capperiod="{capperiod}">']
    for link_id, capacity in capacities.items():
        net.append(f'  <link id="{link_id}" from="a" to="b" '
                   f'capacity="{capacity}"/>')
    net.append("</links></network>")
    _write(directory, "network.xml", "\n".join(net))
    if modestats is not None:
        _write(directory, "modestats.txt", modestats)
    if scorestats is not None:
        _write(directory, "scorestats.txt", scorestats)


MODESTATS_A = "TYPE\tcar\tpt\ndistance\t100\t50\ntravTime\t200\t80\n"
MODESTATS_B = "TYPE\tcar\tpt\ndistance\t150\t40\ntravTime\t180\t100\n"
SCORESTATS_A = "ITERATION\tavg_executed\tavg_worst\n0\t-1.5\t-2.0\n1\t-1.0\t-1.5\n"
SCORESTATS_B = "ITERATION\tavg_executed\tavg_worst\n0\t-1.2\t-1.8\n1\t-0.5\t-1.0\n"


@pytest.fixture()
def outputs(tmp_path):
    a = tmp_path / "A"
    b = tmp_path / "B"
    _output(a, {"1": 1000, "2": 500}, {"1": 3600, "2": 1800},
            MODESTATS_A, SCORESTATS_A)
    # B usa "1.0" a propósito: el id canónico debe emparejarlo con "1".
    _output(b, {"1.0": 30000, "2": 500, "3": 900},
            {"1.0": 3600, "2": 1800, "3": 900},
            MODESTATS_B, SCORESTATS_B)
    return a, b


def test_compare_links_por_id_canonico_y_delta_los(outputs):
    a, b = outputs
    result = compare_logic.compare_outputs(str(a), str(b))

    rows = {row["link_id"]: row for row in result["links"]}
    assert set(rows) == {"1", "2", "3"}
    one = rows["1"]
    assert one["vol_car_a"] == 1000.0
    assert one["vol_car_b"] == 30000.0
    assert one["delta_vol_car"] == 29000.0
    assert one["vc_a"] == pytest.approx(1000 * 0.10 / 3600)
    assert one["vc_b"] == pytest.approx(30000 * 0.10 / 3600)
    assert (one["los_a"], one["los_b"]) == ("A", "D")
    assert one["delta_los"] == 3
    assert one["los_change"] == "A\u2192D"
    assert one["los_trend"] == "worse"

    two = rows["2"]
    assert two["delta_vol_car"] == 0.0
    assert two["los_change"] == "A\u2192A"
    assert two["los_trend"] == "same"

    # link solo en B: sin volumen en A, delta y LOS comparado no se inventan
    three = rows["3"]
    assert three["vol_car_a"] is None
    assert three["delta_vol_car"] is None
    assert three["los_a"] == ""
    assert three["delta_los"] is None

    assert result["volumes"]["a"]["format"] == "output_links_xml"
    assert result["network"]["a"]["capperiod_s"] == 3600.0
    assert result["warnings"] == []


def test_compare_modestats_modo_a_modo(outputs):
    a, b = outputs
    result = compare_logic.compare_outputs(str(a), str(b))
    modestats = result["modestats"]

    assert modestats["available"] is True
    assert modestats["columns"] == ["car", "pt"]
    rows = {row["metric"]: row["values"] for row in modestats["rows"]}
    assert rows["distance"]["car"] == {
        "a": 100.0, "b": 150.0, "delta": 50.0, "pct_delta": 50.0}
    assert rows["distance"]["pt"]["delta"] == -10.0
    assert rows["distance"]["pt"]["pct_delta"] == pytest.approx(-20.0)
    assert rows["travTime"]["car"]["delta"] == -20.0
    assert rows["travTime"]["pt"]["delta"] == 20.0


def test_compare_scorestats_por_iteracion(outputs):
    a, b = outputs
    result = compare_logic.compare_outputs(str(a), str(b))
    scorestats = result["scorestats"]

    assert scorestats["available"] is True
    assert scorestats["columns"] == ["avg_executed", "avg_worst"]
    rows = {row["iteration"]: row["values"] for row in scorestats["rows"]}
    assert rows[0]["avg_executed"]["delta"] == pytest.approx(0.3)
    assert rows[1]["avg_executed"]["delta"] == pytest.approx(0.5)
    assert rows[1]["avg_worst"]["b"] == -1.0


def test_compare_sin_stats_avisa_pero_compara_links(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _output(a, {"1": 1000}, {"1": 3600})
    _output(b, {"1": 2000}, {"1": 3600})

    result = compare_logic.compare_outputs(str(a), str(b))
    assert result["modestats"]["available"] is False
    assert result["scorestats"]["available"] is False
    assert result["links"][0]["delta_vol_car"] == 1000.0
    assert not any("modestats" in warning for warning in result["warnings"])


def test_compare_un_solo_lado_de_stats_deja_null_y_aviso(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _output(a, {"1": 1000}, {"1": 3600}, MODESTATS_A, SCORESTATS_A)
    _output(b, {"1": 1000}, {"1": 3600})

    result = compare_logic.compare_outputs(str(a), str(b))
    assert result["modestats"]["available"] is True
    value = result["modestats"]["rows"][0]["values"]["car"]
    assert value["a"] == 100.0 and value["b"] is None
    assert value["delta"] is None
    assert any("solo existe en un lado" in warning
               for warning in result["warnings"])


def test_compare_sin_volumenes_ni_red_no_inventa_ceros(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir(), b.mkdir()

    result = compare_logic.compare_outputs(str(a), str(b))
    assert result["links"] == []
    assert any("output_links" in warning for warning in result["warnings"])
    assert any("output_network" in warning for warning in result["warnings"])


def test_compare_carpeta_inexistente_lanza(tmp_path):
    real = tmp_path / "A"
    _output(real, {"1": 1000}, {"1": 3600})
    with pytest.raises(compare_logic.CompareError, match="carpeta B"):
        compare_logic.compare_outputs(str(real), str(tmp_path / "no-existe"))


def test_compare_volumen_duplicado_tras_canonicalizar_lanza(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _output(a, {"1": 1000, "1.0": 2000}, {"1": 3600})
    _output(b, {"1": 1000}, {"1": 3600})

    with pytest.raises(compare_logic.CompareError, match="repetido"):
        compare_logic.compare_outputs(str(a), str(b))


def test_compare_prefiere_output_links_csv_y_canonicaliza(tmp_path):
    a, b = tmp_path / "runA", tmp_path / "runB"
    a.mkdir(), b.mkdir()
    (a / "output_links.csv").write_text(
        "link,vol_car\n1.0,1000\n", encoding="utf-8")
    (b / "output_links.csv").write_text(
        "link,vol_car\n1,2000\n", encoding="utf-8")
    for directory in (a, b):
        (directory / "network.xml").write_text(
            '<network><links capperiod="01:00:00">'
            '<link id="1" from="a" to="b" capacity="3600"/>'
            "</links></network>", encoding="utf-8")

    result = compare_logic.compare_outputs(str(a), str(b))
    assert result["volumes"]["a"]["format"] == "output_links"
    assert result["links"][0]["link_id"] == "1"
    assert result["links"][0]["delta_vol_car"] == 1000.0


# ------------------------------------------------- CSV REAL DEL CONTROLER
#
# `tests/salida_2` es una corrida real: `modestats.csv` =
# ``iteration;car`` (una fila por iteración, una columna por modo) y
# `scorestats.csv` = ``iteration;avg_executed;avg_worst;avg_average;avg_best``.
# El comparador transpone modestats a filas por modo (serie de iteraciones).

SALIDA_2 = pathlib.Path(__file__).resolve().parents[1] / "tests" / "salida_2"

MODESTATS_CSV_A = "iteration;car;walk\n0;100;50\n1;120;80\n"
MODESTATS_CSV_B = "iteration;car;walk\n0;150;40\n1;180;100\n"


def _copy_real_stats(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("modestats.csv", "scorestats.csv"):
        (directory / name).write_bytes((SALIDA_2 / name).read_bytes())


def test_compare_stats_csv_reales_disponibles_y_sin_delta(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _copy_real_stats(a)
    _copy_real_stats(b)

    result = compare_logic.compare_outputs(str(a), str(b))
    modestats = result["modestats"]
    assert modestats["available"] is True
    assert modestats["label"] == "modestats.csv"
    # Una fila por modo; columnas = las 11 iteraciones del archivo real.
    assert modestats["columns"] == list(range(11))
    rows = {row["metric"]: row["values"] for row in modestats["rows"]}
    assert set(rows) == {"car"}
    assert rows["car"][0] == {"a": 1.0, "b": 1.0,
                              "delta": 0.0, "pct_delta": 0.0}
    assert rows["car"][10]["a"] == 1.0

    scorestats = result["scorestats"]
    assert scorestats["available"] is True
    assert scorestats["label"] == "scorestats.csv"
    assert scorestats["columns"] == ["avg_executed", "avg_worst",
                                     "avg_average", "avg_best"]
    scores = {row["iteration"]: row["values"] for row in scorestats["rows"]}
    assert sorted(scores) == list(range(11))
    assert scores[0]["avg_executed"]["a"] == pytest.approx(-15.00177848987331)
    assert scores[0]["avg_executed"]["delta"] == 0.0


def test_compare_modestats_csv_serie_por_modo_con_delta_y_pct(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _write(a, "modestats.csv", MODESTATS_CSV_A)
    _write(b, "modestats.csv", MODESTATS_CSV_B)

    result = compare_logic.compare_outputs(str(a), str(b))
    modestats = result["modestats"]
    assert modestats["available"] is True
    assert modestats["columns"] == [0, 1]
    rows = {row["metric"]: row["values"] for row in modestats["rows"]}

    assert rows["car"][0] == {"a": 100.0, "b": 150.0,
                              "delta": 50.0, "pct_delta": 50.0}
    assert rows["car"][1]["delta"] == 60.0
    assert rows["car"][1]["pct_delta"] == pytest.approx(50.0)
    assert rows["walk"][0]["delta"] == -10.0
    assert rows["walk"][0]["pct_delta"] == pytest.approx(-20.0)
    assert rows["walk"][1]["delta"] == 20.0


def test_compare_scorestats_csv_por_iteracion(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _write(a, "scorestats.csv",
           "iteration;avg_executed;avg_worst\n0;-1.5;-2.0\n1;-1.0;-1.5\n")
    _write(b, "scorestats.csv",
           "iteration;avg_executed;avg_worst\n0;-1.2;-1.8\n1;-0.5;-1.0\n")

    result = compare_logic.compare_outputs(str(a), str(b))
    scorestats = result["scorestats"]
    assert scorestats["available"] is True
    rows = {row["iteration"]: row["values"] for row in scorestats["rows"]}
    assert rows[0]["avg_executed"]["delta"] == pytest.approx(0.3)
    assert rows[1]["avg_worst"]["delta"] == pytest.approx(0.5)


def test_compare_prefiere_stats_csv_sobre_txt(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _write(a, "modestats.csv", "iteration;car\n0;100\n")
    _write(a, "modestats.txt", "TYPE\tcar\ndistance\t999\n")
    _write(b, "modestats.csv", "iteration;car\n0;150\n")
    _write(b, "modestats.txt", "TYPE\tcar\ndistance\t1\n")

    result = compare_logic.compare_outputs(str(a), str(b))
    modestats = result["modestats"]
    assert modestats["label"] == "modestats.csv"
    assert [row["metric"] for row in modestats["rows"]] == ["car"]
    assert modestats["rows"][0]["values"][0]["delta"] == 50.0


def test_compare_ignora_stats_por_segmento_sin_global(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    _write(a, "ph_modestats.csv", "Iteration;car_travel\n0;95\n")
    _write(a, "pkm_modestats.csv", "Iteration;car\n0;9000\n")
    _write(b, "ph_modestats.csv", "Iteration;car_travel\n0;90\n")
    _write(b, "pkm_modestats.csv", "Iteration;car\n0;8000\n")

    result = compare_logic.compare_outputs(str(a), str(b))
    assert result["modestats"]["available"] is False
    assert not any("modestats" in warning for warning in result["warnings"])
