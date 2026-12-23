"""Lógica pura de la acción «Asignación estática…» (F4.4, cierre punta a punta).

Sin QGIS/Qt: la action (`static_assign_actions.py`) la llama desde la GUI y
los tests (`plugin_tests/test_static_assign_logic.py`) la prueban aislada.
El motor vive en `matsimkit/static_assign.py` y corre por SUBPROCESO (CLI
`matsimkit assign`); este módulo solo arma el comando y clasifica su salida.
"""

from __future__ import annotations

import os
import re

__all__ = ["ALGORITHMS", "ASSIGN_LAYER_NAME", "ALGORITHM_LABELS",
           "build_assign_command", "classify_exit",
           "format_assign_summary", "gpkg_path_from_layer_source",
           "parse_cli_output", "read_loads_csv"]


ASSIGN_LAYER_NAME = "Cargas estáticas"

#: Mismas opciones que la CLI (`matsimkit assign --algorithm`); las etiquetas
#: de UI las mapea el diálogo, aquí van los valores del motor.
ALGORITHMS = ("all-or-nothing", "msa", "fw", "bfw")

ALGORITHM_LABELS = {
    "all-or-nothing": "All-or-Nothing",
    "msa": "BPR + MSA",
    "fw": "BPR + Frank-Wolfe",
    "bfw": "BPR + BFW",
}


def build_assign_command(python_exe: str, source: str, *, is_gpkg: bool,
                         od_csv: str, out_csv: str, purpose: str = "work",
                         algorithm: str = "all-or-nothing",
                         iterations: int = 20, cores: int = 1) -> list[str]:
    """argv del subproceso ``<python> -m matsimkit assign …`` (CLI F4.4).

    `python_exe` es el intérprete con ``matsimkit[assign]`` (el default es el
    de QGIS; puede apuntar a un venv aparte porque aequilibrae exige
    Python ≥ 3.11). La fuente viaja con ``--gpkg`` (GPKG de sesión) o
    ``--file`` (escenario XML); `source` va tal cual, sin reescrituras.
    """
    exe = str(python_exe or "").strip()
    if not exe:
        raise ValueError("sin intérprete de Python no se puede lanzar la "
                         "asignación; elegí el Python con matsimkit[assign].")
    src = str(source or "").strip()
    if not src:
        raise ValueError("sin fuente de red (GPKG de sesión o escenario XML).")
    od = str(od_csv or "").strip()
    if not od:
        raise ValueError("sin CSV de OD.")
    out = str(out_csv or "").strip()
    if not out:
        raise ValueError("sin CSV de salida.")
    if algorithm not in ALGORITHMS:
        raise ValueError(f"algoritmo '{algorithm}' no soportado; use uno de "
                         f"{', '.join(ALGORITHMS)}.")
    return [exe, "-m", "matsimkit.cli", "assign",
            "--gpkg" if is_gpkg else "--file", src,
            "--od", od,
            "--out", out,
            "--purpose", str(purpose or "work"),
            "--algorithm", algorithm,
            "--iterations", str(int(iterations)),
            "--cores", str(int(cores))]


def gpkg_path_from_layer_source(source: str) -> str:
    """Ruta del GPKG detrás de una capa de sesión (``…gpkg|layername=mk_links``).

    Réplica de `session_layers._dataset_path` (mismo contrato) para poder
    testear sin QGIS: la acción usa `layer.source()` del combo. Devuelve
    ``""`` si no hay ruta.
    """
    path = str(source or "").split("|")[0].strip()
    return path


def classify_exit(code: int | None, stderr: str) -> tuple[str, str]:
    """Clasificación accionable del exit code de `matsimkit assign`.

    Devuelve ``(estado, mensaje)`` con estado ``"ok"``/``"validation"``/
    ``"io"``/``"crash"``. Los códigos son el contrato de la CLI (F4.4):
    0 = éxito; 2 = entrada rechazada (validación, incluye «aequilibrae no
    está instalado → pip install "matsimkit[assign]"»); 3 = error de I/O;
    cualquier otro = fallo inesperado del proceso.
    """
    detail = (stderr or "").strip()
    if code == 0:
        return ("ok", "")
    if code == 2:
        return ("validation", detail or (
            "La asignación rechazó la entrada (exit 2) sin detalle en stderr."))
    if code == 3:
        return ("io", detail or (
            "Error de I/O en la asignación (exit 3) sin detalle en stderr."))
    return ("crash", detail or (
        f"matsimkit assign terminó con exit code {code} inesperado."))


def parse_cli_output(stdout: str, stderr: str) -> tuple[dict, list[str]]:
    """`(summary, warnings)` de la salida de `matsimkit assign`.

    La CLI imprime una única línea de resumen
    ``asignación estática (<algoritmo>): N links · M pares OD · demanda D →
    <out_csv>`` y sus avisos por stderr (``AVISO: …``). Si no se puede
    parsear el resumen (cambio de la CLI), `summary` queda en `{}`: la
    acción cae a un resumen genérico en vez de fallar la carga del CSV.
    """
    summary: dict = {}
    pattern = re.compile(
        r"asignación estática\s*(?:\((?P<algorithm>[^)]+)\))?:\s*"
        r"(?P<links>\d+) links · (?P<pairs>\d+) pares OD · "
        r"demanda (?P<demand>[0-9.eE+-]+)(?:\s*→\s*(?P<out_csv>\S+))?")
    match = pattern.search(stdout or "")
    if match:
        summary = match.groupdict()
        for key, cast in (("links", int), ("pairs", int), ("demand", float)):
            try:
                summary[key] = cast(summary[key])
            except (TypeError, ValueError):
                summary[key] = 0
        if summary["algorithm"] is None:
            summary["algorithm"] = ""
    warnings = [line.strip()[len("AVISO:"):].strip()
                for line in (stderr or "").splitlines()
                if line.strip().startswith("AVISO:")]
    return summary, warnings


def read_loads_csv(out_csv: str) -> list[tuple[str, float]]:
    """Filas `(link, vol_car)` del CSV de cargas del motor.

    Tolerante al dialecto (`,` o `;`, el que detecte `csv.Sniffer`) porque el
    CSV es la salida del subproceso, no lo que escribe la GUI. Error
    accionable (ValueError) si falta el archivo, la cabecera o algún valor
    numérico; no se tragan filas en silencio.
    """
    import csv

    if not os.path.isfile(out_csv):
        raise ValueError(f"el CSV de cargas no existe: {out_csv}")
    with open(out_csv, encoding="utf-8", newline="") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        if not sample.strip():
            raise ValueError(f"el CSV de cargas está vacío: {out_csv}")
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(fh, dialect=dialect)
        headers = {h.strip().lower() for h in (reader.fieldnames or [])}
        if not {"link", "vol_car"} <= headers:
            raise ValueError(
                f"el CSV de cargas {out_csv} no tiene la forma "
                "«link,vol_car»: no se puede cargar como capa.")
        rows = []
        for number, row in enumerate(reader, 2):
            link = (row.get("link") or "").strip()
            raw = (row.get("vol_car") or "").strip().replace(",", ".")
            try:
                vol = float(raw)
            except (TypeError, ValueError):
                raise ValueError(
                    f"{out_csv} línea {number}: vol_car '{raw}' no es "
                    "numérico.") from None
            rows.append((link, vol))
    if not rows:
        raise ValueError(f"el CSV de cargas no tiene filas: {out_csv}")
    return rows


def format_assign_summary(summary: dict, *, algorithm: str = "",
                          warnings: list[str] | None = None) -> str:
    """Texto del messageBar tras una asignación exitosa.

    `summary` son los campos que imprime la CLI (`links`, `pairs`, `demand`,
    `unassigned`, `out_csv`); los avisos de viajes sin asignar que la CLI
    emite por stderr llegan aparte en `warnings`.
    """
    algo = f" ({algorithm})" if algorithm else ""
    parts = [f"Asignación estática{algo}: "
             f"{summary.get('links', 0)} links · "
             f"{summary.get('pairs', 0)} pares OD · "
             f"demanda {float(summary.get('demand', 0.0)):.0f}"]
    unassigned = float(summary.get("unassigned", 0.0) or 0.0)
    if unassigned > 0:
        parts.append(f"AVISO: {unassigned:.0f} viajes sin asignar "
                     "(OD inalcanzable)")
    for warning in (warnings or [])[:3]:
        parts.append(f"AVISO: {warning}")
    out_csv = str(summary.get("out_csv") or "")
    if out_csv:
        parts.append(f"→ {os.path.basename(out_csv)}")
    return " · ".join(parts)
