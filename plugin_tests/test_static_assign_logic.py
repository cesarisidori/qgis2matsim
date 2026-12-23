"""Lógica pura de la acción «Asignación estática…» (F4.4) — sin QGIS/Qt.

La lógica vive en `plugin/qgis2matsim/static_assign_logic.py`; los tests de
UI van aparte con PyQGIS. Contracto del subproceso: exit 0 ok / 2 validación
(entrada o «aequilibrae no instalado») / 3 I/O, como imprime la CLI.
"""

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO / "plugin" / "qgis2matsim"

_SPEC = importlib.util.spec_from_file_location(
    "static_assign_logic", PLUGIN_DIR / "static_assign_logic.py")
slog = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("static_assign_logic", slog)
_SPEC.loader.exec_module(slog)


# ------------------------------------------------------------ build_assign_command


def test_build_assign_command_gpkg_completo():
    argv = slog.build_assign_command(
        "/opt/py311/bin/python", "/tmp/sesion.gpkg", is_gpkg=True,
        od_csv="/tmp/od.csv", out_csv="/tmp/cargas.csv", purpose="work",
        algorithm="msa", iterations=40, cores=4)
    assert argv == ["/opt/py311/bin/python", "-m", "matsimkit.cli", "assign",
                    "--gpkg", "/tmp/sesion.gpkg",
                    "--od", "/tmp/od.csv", "--out", "/tmp/cargas.csv",
                    "--purpose", "work", "--algorithm", "msa",
                    "--iterations", "40", "--cores", "4"]


def test_build_assign_command_escenario_xml():
    argv = slog.build_assign_command(
        "python", "/tmp/berlin", is_gpkg=False,
        od_csv="/tmp/od.csv", out_csv="/tmp/out.csv")
    assert argv[4] == "--file"
    assert argv[5] == "/tmp/berlin"
    # defaults: propósito work, AoN, 20 iteraciones, 1 core
    assert argv[argv.index("--algorithm") + 1] == "all-or-nothing"
    assert argv[argv.index("--iterations") + 1] == "20"
    assert argv[argv.index("--cores") + 1] == "1"
    assert argv[argv.index("--purpose") + 1] == "work"


def test_build_assign_command_rechaza_vacios():
    try:
        slog.build_assign_command("", "/tmp/x.gpkg", is_gpkg=True,
                                  od_csv="o", out_csv="t")
    except ValueError as exc:
        assert "intérprete" in str(exc)
    else:
        raise AssertionError("aceptó python_exe vacío")
    try:
        slog.build_assign_command("python", "", is_gpkg=True,
                                  od_csv="o", out_csv="t")
    except ValueError:
        pass
    else:
        raise AssertionError("aceptó fuente vacía")
    try:
        slog.build_assign_command("python", "/x.gpkg", is_gpkg=True,
                                  od_csv="", out_csv="t")
    except ValueError:
        pass
    else:
        raise AssertionError("aceptó OD vacío")
    try:
        slog.build_assign_command("python", "/x.gpkg", is_gpkg=True,
                                  od_csv="o", out_csv="t", algorithm="bogus")
    except ValueError as exc:
        assert "algoritmo" in str(exc)
    else:
        raise AssertionError("aceptó algoritmo inexistente")


# -------------------------------------------------- gpkg_path_from_layer_source


def test_gpkg_path_from_layer_source():
    src = "/tmp/escenario.gpkg|layername=mk_links"
    assert slog.gpkg_path_from_layer_source(src) == "/tmp/escenario.gpkg"


def test_gpkg_path_sin_sufijo_devuelve_la_fuente():
    assert slog.gpkg_path_from_layer_source("/tmp/escenario.gpkg") \
        == "/tmp/escenario.gpkg"
    assert slog.gpkg_path_from_layer_source("") == ""
    assert slog.gpkg_path_from_layer_source(None) == ""


# ------------------------------------------------------------------ classify_exit


def test_classify_exit_ok():
    assert slog.classify_exit(0, "") == ("ok", "")


def test_classify_exit_validacion_con_detalle_stderr():
    stderr = ("ASIGNACIÓN RECHAZADA: aequilibrae no está instalado en este "
              'intérprete; … pip install "matsimkit[assign]"')
    state, message = slog.classify_exit(2, stderr)
    assert state == "validation"
    assert "matsimkit[assign]" in message


def test_classify_exit_validacion_sin_detalle_tiene_mensaje_accionable():
    state, message = slog.classify_exit(2, "")
    assert state == "validation"
    assert "exit 2" in message


def test_classify_exit_io():
    state, message = slog.classify_exit(3, "ERROR I/O: disco lleno")
    assert state == "io"
    assert "disco lleno" in message


def test_classify_exit_crash():
    state, message = slog.classify_exit(7, "")
    assert state == "crash"
    assert "7" in message


# ----------------------------------------------------------- format_assign_summary


def test_format_assign_summary_exitoso():
    text = slog.format_assign_summary(
        {"links": 100, "pairs": 500, "demand": 1000.0, "unassigned": 0.0,
         "out_csv": "/tmp/cargas.csv"}, algorithm="all-or-nothing")
    assert "100 links" in text
    assert "500 pares OD" in text
    assert "demanda 1000" in text
    assert "cargas.csv" in text
    assert "AVISO" not in text


def test_format_assign_summary_avisa_no_asignados():
    text = slog.format_assign_summary(
        {"links": 10, "pairs": 3, "demand": 12.0, "unassigned": 2.5,
         "out_csv": "o.csv"})
    assert "AVISO: 2 viajes sin asignar" in text


def test_format_assign_summary_avisos_de_stderr_capped():
    warnings = [f"aviso {i}" for i in range(10)]
    text = slog.format_assign_summary(
        {"links": 1, "pairs": 1, "demand": 1.0}, warnings=warnings)
    assert text.count("AVISO: aviso") == 3


# ---------------------------------------------------------------- parse_cli_output


def test_parse_cli_output_linea_real_de_la_cli():
    stdout = ("asignación estática (msa): 12 links · 3 pares OD · "
              "demanda 100 → /tmp/cargas.csv")
    stderr = "AVISO: 2 viajes sin asignar (OD inalcanzable)"
    summary, warnings = slog.parse_cli_output(stdout, stderr)
    assert summary["algorithm"] == "msa"
    assert summary["links"] == 12
    assert summary["pairs"] == 3
    assert summary["demand"] == 100.0
    assert summary["out_csv"] == "/tmp/cargas.csv"
    assert warnings == ["2 viajes sin asignar (OD inalcanzable)"]


def test_parse_cli_output_sin_linea_de_resumen_da_dict_vacio():
    summary, warnings = slog.parse_cli_output("otra salida", "")
    assert summary == {}
    assert warnings == []


def test_read_loads_csv_forma_estandar(tmp_path):
    import csv

    out = tmp_path / "cargas.csv"
    with open(out, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(
            [["link", "vol_car"], ["1", "800"], ["2", "0.5"]])
    rows = slog.read_loads_csv(str(out))
    assert rows == [("1", 800.0), ("2", 0.5)]


def test_read_loads_csv_dialecto_punto_y_coma(tmp_path):
    out = tmp_path / "cargas.csv"
    out.write_text("link;vol_car\n1;12,5\n2;0\n", encoding="utf-8")
    assert slog.read_loads_csv(str(out)) == [("1", 12.5), ("2", 0.0)]


def test_read_loads_csv_errores_accionables(tmp_path):
    missing = tmp_path / "no.csv"
    try:
        slog.read_loads_csv(str(missing))
    except ValueError as exc:
        assert "no existe" in str(exc)
    else:
        raise AssertionError("aceptó archivo inexistente")
    vacio = tmp_path / "vacio.csv"
    vacio.write_text("", encoding="utf-8")
    try:
        slog.read_loads_csv(str(vacio))
    except ValueError as exc:
        assert "vacío" in str(exc)
    else:
        raise AssertionError("aceptó CSV vacío")
    mala = tmp_path / "mala.csv"
    mala.write_text("link,vol_car\n1,x\n", encoding="utf-8")
    try:
        slog.read_loads_csv(str(mala))
    except ValueError as exc:
        assert "línea 2" in str(exc) and "numérico" in str(exc)
    else:
        raise AssertionError("aceptó vol_car no numérico")
    otro = tmp_path / "otro.csv"
    otro.write_text("foo,bar\n1,2\n", encoding="utf-8")
    try:
        slog.read_loads_csv(str(otro))
    except ValueError as exc:
        assert "link,vol_car" in str(exc)
    else:
        raise AssertionError("aceptó cabecera ajena")


def test_parse_cli_output_sin_algoritmo():
    stdout = ("asignación estática: 5 links · 1 pares OD · demanda 10 "
              "→ o.csv")
    summary, _ = slog.parse_cli_output(stdout, "")
    assert summary["algorithm"] == ""
    assert summary["links"] == 5


# ---------------------------------------------------------------- format_assign_summary


def test_algoritmos_coinciden_con_la_cli():
    # Fuente única con la CLI: `matsimkit/static_assign.py::_ALGORITHMS`.
    import matsimkit.static_assign as core

    assert slog.ALGORITHMS == core._ALGORITHMS


def test_etiquetas_cubren_todos_los_algoritmos():
    assert set(slog.ALGORITHM_LABELS) == set(slog.ALGORITHMS)
