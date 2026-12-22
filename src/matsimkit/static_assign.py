"""Asignación estática de flujos (F4.4) con aequilibrae — motor externo opcional.

Objetivo: cargas de red rápidas SIN lanzar la simulación MATSim completa.
Corre por SUBPROCESO desde el plugin (ver F4.4): este módulo NUNCA se importa
dentro del proceso de QGIS — aequilibrae exige Python ≥ 3.11 y pandas ≥ 3.0,
incompatibles con varios Python de QGIS (matsimkit mantiene base 3.10).

Contrato:
- Red: GPKG de sesión (tabla `mk_links`) o escenario XML (`Scenario.load`).
  Cada link MATSim es dirigido → UNA fila por link con `direction=1`
  (verificado contra aequilibrae 2.0 en el demo Berlín, notas-f4 §9).
  El id MATSim del link puede no ser numérico (aequilibrae exige enteros):
  se mapea a un id interno secuencial y el CSV de salida conserva el MATSim.
- Demanda: CSV largo del plugin (`zona_origen;zona_destino;proposito;viajes`)
  leído con `activity_assignment.load_od_matrix` (misma validación que H3).
  v1: zonas = ids NUMÉRICOS de NODO de la red (los ids no numéricos de zona o
  nodo son entrada inválida con error accionable).
- Salida: CSV `link,vol_car` con la MISMA forma que `output_links.csv`, así
  que la pipeline de calibración del plugin (V/C, GEH) se reutiliza sin
  cambios. Semántica: asignación macroscópica estática (AoN o BPR con
  MSA/FW/BFW), NO el equilibrio dinámico de MATSim.

La dependencia es `matsimkit[assign]` (`aequilibrae>=2.0`); el import es
perezoso y el error indica cómo instalarla. Licencia del motor: MIT con
cláusula de atribución — aequilibrae se cita en la documentación del trabajo
desarrollado con él (docs/notas-f4.md §9).
"""
from __future__ import annotations

import csv
import math
import os

from .activity_assignment import load_od_matrix

__all__ = ["StaticAssignError", "links_rows_from_gpkg", "links_rows_from_scenario",
           "run_static_assign", "run_from_source"]


class StaticAssignError(ValueError):
    """Error accionable de la asignación estática (entrada o motor)."""


_ALGORITHMS = ("all-or-nothing", "msa", "fw", "bfw")

_WORK_SYNONYMS = ("work", "trabajo", "empleo")


def _number(value, what: str) -> float:
    """Attr numérico finito o error accionable."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise StaticAssignError(
            f"{what} inválido ({value!r}): se esperaba un número.") from None
    if not math.isfinite(number):
        raise StaticAssignError(f"{what} no es un número finito ({value!r}).")
    return number


def _int_id(value, what: str) -> int:
    """Id de nodo/zona como entero estricto (aequilibrae exige enteros)."""
    try:
        return int(str(value).strip())
    except ValueError:
        raise StaticAssignError(
            f"{what} '{value}' no es un entero: aequilibrae exige ids NUMÉRICOS "
            "(limitación declarada del motor, notas-f4 §9).") from None


# --------------------------------------------------------------------------- #
# Tabla de links (lógica pura, testeable sin aequilibrae)

def _link_row(link_id, a_node, b_node, length, freespeed, capacity,
              seq: int) -> dict:
    """Fila del DataFrame de aequilibrae: id interno secuencial + costo libre.

    El id MATSim del link puede NO ser numérico (aequilibrae exige enteros):
    se mapea a un id interno `seq` y el CSV de salida conserva el MATSim.
    """
    a_int = _int_id(a_node, "el nodo 'from' del link")
    b_int = _int_id(b_node, "el nodo 'to' del link")
    if a_int == b_int:
        raise StaticAssignError(
            f"el link '{link_id}' conecta '{a_node}' consigo mismo (self-loop); "
            "el motor estático no lo soporta.")
    length_num = _number(length, f"la length del link '{link_id}'")
    if length_num <= 0:
        raise StaticAssignError(
            f"la length del link '{link_id}' debe ser > 0 (es {length_num}).")
    speed = _number(freespeed, f"la freespeed del link '{link_id}'")
    if speed <= 0:
        raise StaticAssignError(
            f"la freespeed del link '{link_id}' debe ser > 0 (es {speed}).")
    row = {
        "link_id": seq, "matsim_id": str(link_id).strip(),
        "a_node": a_int, "b_node": b_int, "direction": 1,
        "length": length_num,
        "free_flow_time": length_num / speed,
    }
    if capacity is not None:
        cap = _number(capacity, f"la capacity del link '{link_id}'")
        if cap <= 0:
            raise StaticAssignError(
                f"la capacity del link '{link_id}' debe ser > 0 (es {cap}).")
        row["capacity"] = cap
    return row


def links_rows_from_gpkg(gpkg: str) -> list[dict]:
    """Filas de links desde la tabla `mk_links` del GPKG de sesión (sqlite).

    No requiere QGIS ni aequilibrae. Los links sin `from_id`/`to_id` (fila a
    medio editar) se RECHAZAN con error accionable: una red a medio editar no
    es asignable.
    """
    import sqlite3

    if not os.path.isfile(gpkg):
        raise StaticAssignError(f"no existe el GPKG: {gpkg}")
    conn = sqlite3.connect(gpkg)
    try:
        rows = conn.execute(
            "SELECT id, from_id, to_id, length, freespeed, capacity "
            "FROM mk_links ORDER BY fid").fetchall()
    except sqlite3.OperationalError as exc:
        raise StaticAssignError(
            f"{gpkg} no parece un GPKG de sesión con mk_links: {exc}") from None
    finally:
        conn.close()
    if not rows:
        raise StaticAssignError(f"el GPKG {gpkg} no tiene links en mk_links.")
    parsed = []
    for seq, (lid, a_node, b_node, length, freespeed, capacity) in enumerate(rows, 1):
        if a_node is None or b_node is None:
            raise StaticAssignError(
                f"el link '{lid}' del GPKG no declara from_id/to_id: la red a "
                "medio editar no es asignable; completala o reexportala.")
        parsed.append(_link_row(lid, a_node, b_node, length, freespeed,
                                capacity, seq))
    return parsed


def links_rows_from_scenario(scenario) -> list[dict]:
    """Filas de links desde un `Scenario` ya cargado (docs['network'])."""
    doc = scenario.docs.get("network")
    if doc is None or not getattr(doc, "links", None):
        raise StaticAssignError("el escenario no tiene red cargada.")
    parsed = []
    for seq, (lid, link) in enumerate(doc.links.items(), 1):
        attrs = link.node.attrs
        if not attrs.get("from") or not attrs.get("to"):
            raise StaticAssignError(
                f"el link '{lid}' no declara from/to en el XML: no es asignable.")
        parsed.append(_link_row(lid, attrs["from"], attrs["to"],
                                attrs.get("length"), attrs.get("freespeed"),
                                attrs.get("capacity"), seq))
    return parsed


# --------------------------------------------------------------------------- #
# Demanda

def _od_table(od_csv: str, purpose: str) -> tuple[list[tuple[int, int, float]], float]:
    """(pares OD [origen, destino, viajes], demanda total) del CSV largo.

    Usa `load_od_matrix` (validación idéntica a H3: dialecto auto, acentos,
    errores con número de línea) y filtra el propósito pedido (v1: trabajo;
    la educación/otros quedan para una versión posterior). Los ids de zona se
    convierten a ENTERO estricto aquí (error accionable si no lo son) porque
    aequilibrae exige enteros. Devuelve los pares con viajes > 0.
    """
    matrix = load_od_matrix(od_csv)
    wanted = (purpose or "work").strip().lower()
    if wanted in _WORK_SYNONYMS:
        wanted = "work"
    # load_od_matrix canoniciza sinónimos a work/education
    if wanted not in matrix:
        raise StaticAssignError(
            f"el CSV de OD '{od_csv}' no tiene filas con propósito '{purpose}'; "
            "solo se soporta el propósito de trabajo en v1 "
            "(zonas = nodos, ver notas-f4 §9).")
    table = matrix[wanted]
    pairs: list[tuple[int, int, float]] = []
    total = 0.0
    for origin, dests in table.items():
        origin_int = _int_id(origin, "la zona_origen del CSV de OD")
        for dest, trips in dests.items():
            if trips > 0:
                pairs.append((origin_int, _int_id(dest, "la zona_destino del CSV de OD"),
                              trips))
                total += trips
    if not pairs or not math.isfinite(total):
        raise StaticAssignError(
            f"el CSV de OD '{od_csv}' no tiene pares válidos para el propósito "
            f"'{purpose}' (viajes > 0).")
    return pairs, total


def _validate_zones(pairs, node_ids: set[int]) -> None:
    """Los ids de zona del CSV deben ser nodos de la red (error con muestra)."""
    zones = {o for o, _d, _t in pairs} | {d for _o, d, _t in pairs}
    unknown = sorted(zones - node_ids)
    if unknown:
        listed = ", ".join(str(z) for z in unknown[:20])
        more = f" …y {len(unknown) - 20} más" if len(unknown) > 20 else ""
        raise StaticAssignError(
            f"{len(unknown)} zona(s) del CSV de OD no son nodos de la red "
            f"({listed}{more}); la asignación estática v1 asigna entre nodos. "
            "Agregá los nodos de la red o remapeá las zonas.")


# --------------------------------------------------------------------------- #
# Motor (import perezoso: solo corre en el entorno `matsimkit[assign]`)

def _load_engine():
    try:
        from aequilibrae.matrix import from_df as matrix_from_df
        from aequilibrae.routing import Network
        from aequilibrae.traffic import TrafficAssignment, TrafficClass
    except ImportError as exc:
        raise StaticAssignError(
            "aequilibrae no está instalado en este intérprete; la asignación "
            "estática corre en un entorno aparte: "
            'pip install "matsimkit[assign]" (requiere Python ≥ 3.11). '
            f"Detalle: {exc}") from exc
    import pandas  # aequilibrae la trae; se usa para construir el DF de links

    return Network, matrix_from_df, TrafficAssignment, TrafficClass, pandas


def run_static_assign(rows: list[dict], od_csv: str, out_csv: str,
                      *, purpose: str = "work",
                      algorithm: str = "all-or-nothing",
                      iterations: int = 20, cores: int = 1) -> dict:
    """Asignación estática → CSV `link,vol_car` + resumen (notas-f4 §9).

    `rows` viene de `links_rows_from_gpkg`/`links_rows_from_scenario`. Los
    algoritmos `msa`/`fw`/`bfw` usan BPR (α=0.15, β=4.0) sobre `capacity`;
    con `all-or-nothing` la capacity es irrelevante (si algún link no la
    declara no se exige). Devuelve `{"links", "pairs", "demand",
    "unassigned", "out_csv"}`; el CSV conserva el id MATSim en el ORDEN de la
    red (fuente del mapeo interno), listo para el join de calibración.
    """
    if algorithm not in _ALGORITHMS:
        raise StaticAssignError(
            f"algoritmo '{algorithm}' no soportado; use uno de "
            f"{', '.join(_ALGORITHMS)}.")
    if not out_csv or os.path.realpath(out_csv) == os.path.realpath(od_csv):
        raise StaticAssignError("--out no puede pisar el CSV de OD.")
    if not rows:
        raise StaticAssignError("la tabla de links está vacía.")

    pairs, demand = _od_table(od_csv, purpose)
    node_ids = {row["a_node"] for row in rows} | {row["b_node"] for row in rows}
    _validate_zones(pairs, node_ids)

    Network, matrix_from_df, TrafficAssignment, TrafficClass, pandas = (
        _load_engine())

    links = pandas.DataFrame(rows)
    if algorithm != "all-or-nothing" and "capacity" not in links.columns:
        missing = sorted({r["matsim_id"] for r in rows if "capacity" not in r})
        raise StaticAssignError(
            f"el algoritmo '{algorithm}' necesita capacity y "
            f"{len(missing)} link(s) no la declaran (ej.: {missing[:5]}); "
            "usá all-or-nothing o completá la capacity.")

    matrix = matrix_from_df(
        pandas.DataFrame({"origin": [o for o, _d, _t in pairs],
                          "destination": [d for _o, d, _t in pairs],
                          "car": [t for _o, _d, t in pairs]}),
        row="origin", col="destination",
        index=pandas.array(sorted(node_ids), dtype="int64"))

    network = Network(links, centroids=pandas.array(sorted(node_ids),
                                                    dtype="int64"))
    network.build_graph("c", cost="free_flow_time")
    traffic_class = TrafficClass(mode="c", cost="free_flow_time", demand=matrix,
                                 name="car",
                                 graph_options={"block_centroid_flows": False})
    if algorithm == "all-or-nothing":
        assignment = TrafficAssignment(network=network, classes=[traffic_class])
    else:
        from aequilibrae.traffic.vdf import bpr

        assignment = TrafficAssignment(
            network=network, classes=[traffic_class],
            time_field="free_flow_time", capacity_field="capacity",
            vdf=bpr, algorithm=algorithm,
            name_mapping={"alpha": 0.15, "beta": 4.0})
    loads = assignment.execute(
        max_iterations=(1 if algorithm == "all-or-nothing" else iterations),
        cores=cores)

    unassigned = 0.0
    results = getattr(assignment, "class_results", None)
    if results:
        unassigned = float(getattr(results["car"], "unassigned_demand", 0.0) or 0.0)

    try:
        tot = loads["car_tot"].to_numpy()
    except (KeyError, AttributeError) as exc:
        raise StaticAssignError(
            "la asignación no devolvió la columna 'car_tot' "
            "(cambio inesperado de la API de aequilibrae).") from exc
    matsim_ids = [row["matsim_id"] for row in rows]
    if len(tot) != len(matsim_ids):
        raise StaticAssignError(
            f"el motor devolvió {len(tot)} links para una red de "
            f"{len(matsim_ids)}: el mapeo interno no coincide.")

    try:
        with open(out_csv, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["link", "vol_car"])
            for matsim_id, load in zip(matsim_ids, tot):
                writer.writerow([matsim_id, float(load)])
    except OSError as exc:
        raise StaticAssignError(
            f"No se pudo escribir el CSV de cargas {out_csv}: {exc}") from exc
    return {"links": len(rows), "pairs": len(pairs), "demand": demand,
            "unassigned": unassigned, "out_csv": out_csv}


def run_from_source(source: str, *, gpkg: bool = False, crs: str | None = None,
                    od_csv: str, out_csv: str, purpose: str = "work",
                    algorithm: str = "all-or-nothing", iterations: int = 20,
                    cores: int = 1) -> dict:
    """`run_static_assign` resolviendo la fuente (GPKG o escenario XML).

    Punto de entrada de la CLI/subproceso: mantiene el import perezoso del
    motor — la validación de entrada NO necesita aequilibrae y falla con
    mensaje accionable antes de tocarlo.
    """
    if gpkg:
        rows = links_rows_from_gpkg(source)
    else:
        from .session import Scenario

        scenario = Scenario.load(source, crs=crs)
        try:
            rows = links_rows_from_scenario(scenario)
        finally:
            try:
                scenario._release_unneeded_trees()
            finally:
                scenario.close()
    return run_static_assign(rows, od_csv, out_csv, purpose=purpose,
                             algorithm=algorithm, iterations=iterations,
                             cores=cores)
