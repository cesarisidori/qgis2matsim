"""Comparador de dos corridas MATSim (Hito 3.3), lógica PURA sin Qt/QGIS.

`compare_outputs(dir_a, dir_b)` carga los volúmenes y la red de dos carpetas de
salida y devuelve datos PLANOS listos para que la Oleada 3 los convierta en
capa QGIS + algoritmo de Processing:

- por link CANÓNICO (mismo `canonical_link_id` que conteos/VC): ``vol_car`` de
  A/B, su delta, capacidad, V/C y clases LOS HCM de cada lado, con
  ``delta_los`` ordinal y ``los_change`` (``"C→D"``);
- comparativa de ``modestats`` y ``scorestats`` cuando existen, descubriendo
  primero el ``.csv`` real del Controler y luego el ``.txt`` heredado:
  ``modestats.csv`` es ``iteration;modo1;modo2…`` (una fila por iteración, una
  columna por modo) y se compara como SERIE por modo (una fila por modo,
  columnas por iteración); ``modestats.txt`` conserva su forma métrica × modo;
  ``scorestats`` (``iteration;avg_executed;avg_worst;avg_average;avg_best``)
  se compara por iteración.

Formatos de volumen soportados, en este orden:
1. ``output_links.csv`` de MATSim (diario por modo, vía
   `matsimkit.calibration.read_link_volumes`; también ``<runId>.`` y
   compresión), con la columna ``vol_car``;
2. ``output_links.xml`` (contrato de fixtures/exportaciones ligeras): cualquier
   elemento con ``id`` y ``vol_car``/``volume``/``vol`` (o un ``vol_<modo>``),
   y ``capacity`` opcional como respaldo de la red.

La red se localiza con `counts_logic.find_network_source` (``output_network.xml``
antes que ``network.xml``, con compresión) y aporta ``capacity``/``capperiod``.
El V/C usa `vc_logic.vc_ratio`: base diaria (``vol_car * k_factor``) salvo que
la fuente sea horaria (linkstats), y la capacidad se normaliza al periodo
declarado. Los umbrales LOS salen de `vc_logic.los_class` (única fuente de
verdad del plugin).

Sin archivo de volumen/red en una carpeta NO se inventan ceros: el lado queda
vacío, se acumula un aviso en ``warnings`` y los deltas que dependan de él son
``None``.
"""

from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET

from matsimkit.calibration import CalibrationError, read_link_volumes
from matsimkit.compress import open_binary

from . import vc_logic
from .counts_logic import canonical_link_id, find_network_source

#: Archivos de volumen que produce el Controler (con prefijo ``<runId>.`` y
#: compresión estándar). El CSV manda sobre el XML ligero.
_VOLUME_CSV_SUFFIXES = ("output_links.csv", "output_links.csv.gz",
                        "output_links.csv.bz2", "output_links.csv.zst")
_VOLUME_XML_SUFFIXES = ("output_links.xml", "output_links.xml.gz",
                        "output_links.xml.bz2", "output_links.xml.zst")
#: El ``.csv`` real del Controler manda sobre el ``.txt`` heredado (mismo
#: orden que `outputs.MODESTATS_OUTPUT_SUFFIXES`/`SCORESTATS_OUTPUT_SUFFIXES`).
_MODESTATS_SUFFIXES = ("modestats.csv", "modestats.txt")
_SCORESTATS_SUFFIXES = ("scorestats.csv", "scorestats.txt")

#: Rango ordinal de cada clase HCM para ``delta_los`` (A=1 … F=6).
_LOS_RANK = {letter: index for index, (_upper, letter)
             in enumerate(vc_logic.LOS_THRESHOLDS, start=1)}
_LOS_RANK[vc_logic.LOS_OVERFLOW] = len(_LOS_RANK) + 1

_SPACES = re.compile(r"\s{2,}")


class CompareError(ValueError):
    """Insumo ilegible o inconsistente para comparar dos corridas."""


# --------------------------------------------------------------- utilidades

def _number(value) -> float | None:
    """Float finito o ``None`` (bool y texto no numérico no valen)."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _tag(element) -> str:
    """Nombre local del tag (sin namespace ``{...}``)."""
    return element.tag.rsplit("}", 1)[-1]


def _walk_files(directory: str):
    for root, _dirs, files in os.walk(directory):
        for name in files:
            yield os.path.join(root, name)


def _find_data_file(directory: str, suffixes) -> str:
    """Primer archivo de ``suffixes`` (recursivo), prefiriendo nombre EXACTO
    y, entre prefijados con ``runId``, el más reciente por ``mtime``."""
    if not directory or not os.path.isdir(directory):
        return ""
    suffixes = tuple(suffixes)
    matches: list[tuple[int, int, float, str]] = []
    for path in _walk_files(directory):
        name = os.path.basename(path)
        for order, suffix in enumerate(suffixes):
            if name == suffix or name.endswith("." + suffix):
                exact = 0 if name == suffix else 1
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    mtime = 0.0
                matches.append((exact, order, -mtime, path))
                break
    if not matches:
        return ""
    matches.sort()
    return matches[0][3]


def _sort_link_id(value: str):
    """Orden estable: ids numéricos primero y por valor, luego texto."""
    number = _number(value)
    if number is not None:
        return (0, number, "")
    return (1, 0.0, value)


# -------------------------------------------------------------- volúmenes

def _canonical_volumes(daily: dict[str, float]) -> dict[str, float]:
    """Reindexa ``{link_id: volumen}`` por id canónico (sin duplicados)."""
    volumes: dict[str, float] = {}
    for raw_id, value in daily.items():
        link_id = canonical_link_id(raw_id)
        if not link_id:
            continue
        if link_id in volumes:
            raise CompareError(
                f"el link '{link_id}' aparece más de una vez tras "
                "canonicalizar los ids: no se puede comparar sin ambigüedad.")
        volumes[link_id] = float(value)
    return volumes


def _volume_from_csv(path: str) -> tuple[dict[str, float], str, str]:
    """``(volúmenes, base, formato)`` de ``output_links.csv``/linkstats."""
    try:
        loaded = read_link_volumes(path, mode="car")
    except CalibrationError as exc:
        raise CompareError(f"{path}: {exc}") from exc
    basis = vc_logic.BASIS_HOURLY if loaded.fmt == "linkstats" \
        else vc_logic.BASIS_DAILY
    return _canonical_volumes(loaded.daily), basis, loaded.fmt or "output_links"


def _volume_from_xml(path: str) -> tuple[dict[str, float], dict[str, float],
                                         float | None, str]:
    """``(volúmenes, capacidades, capperiod_s, base)`` del XML ligero.

    Acepta cualquier elemento con ``id`` y un volumen ``vol_car`` (o
    ``volume``/``vol``/primer ``vol_<modo>``); ``capacity`` en el mismo
    elemento se usa como respaldo si no hay red. ``capperiod`` se toma del
    ``<links>`` (o de la raíz).
    """
    try:
        with open_binary(path) as fh:
            root = ET.parse(fh).getroot()
    except (OSError, ET.ParseError) as exc:
        raise CompareError(f"{path}: XML de volúmenes ilegible ({exc}).") from exc
    volumes: dict[str, float] = {}
    capacities: dict[str, float] = {}
    capperiod_raw = None
    basis = vc_logic.BASIS_DAILY
    for element in root.iter():
        if capperiod_raw is None and _tag(element).endswith("links"):
            capperiod_raw = element.get("capperiod")
        if capperiod_raw is None and element is root:
            capperiod_raw = element.get("capperiod")
        basis_attr = (element.get("basis") or "").strip().lower()
        if basis_attr:
            basis = (vc_logic.BASIS_HOURLY if basis_attr.startswith("hour")
                     else vc_logic.BASIS_DAILY)
        raw_id = element.get("id")
        if raw_id is None:
            continue
        raw_volume = element.get("vol_car")
        if raw_volume is None:
            raw_volume = element.get("volume")
        if raw_volume is None:
            raw_volume = element.get("vol")
        if raw_volume is None:
            for child in element:
                if _tag(child) in ("vol_car", "volume", "vol"):
                    raw_volume = child.text
                    break
        if raw_volume is None:
            for key, value in element.attrib.items():
                if key.lower().startswith("vol_"):
                    raw_volume = value
                    break
        if raw_volume is None:
            continue
        link_id = canonical_link_id(raw_id)
        if not link_id:
            continue
        volume = _number(raw_volume)
        if volume is None:
            raise CompareError(
                f"{path}: el volumen '{raw_volume}' del link '{link_id}' no "
                "es un número válido.")
        if link_id in volumes:
            raise CompareError(
                f"{path}: el link '{link_id}' está repetido en el XML de "
                "volúmenes.")
        volumes[link_id] = volume
        capacity = _number(element.get("capacity"))
        if capacity is not None:
            capacities[link_id] = capacity
    if capperiod_raw is None:
        capperiod_raw = root.get("capperiod")
    capperiod = (vc_logic.capacity_period_seconds(capperiod_raw)
                 if capperiod_raw else None)
    return volumes, capacities, capperiod, basis


def _read_network(path: str) -> tuple[dict[str, float], float | None]:
    """``({link_id canónico: capacity}, capperiod_s)`` de ``network.xml``."""
    try:
        with open_binary(path) as fh:
            root = ET.parse(fh).getroot()
    except (OSError, ET.ParseError) as exc:
        raise CompareError(f"{path}: red ilegible ({exc}).") from exc
    capacities: dict[str, float] = {}
    capperiod_raw = None
    for element in root.iter():
        if capperiod_raw is None and _tag(element).endswith("links"):
            capperiod_raw = element.get("capperiod")
        if _tag(element) != "link":
            continue
        link_id = canonical_link_id(element.get("id"))
        if not link_id:
            continue
        capacity = _number(element.get("capacity"))
        if capacity is not None:
            capacities[link_id] = capacity
    if capperiod_raw is None:
        capperiod_raw = root.get("capperiod")
    capperiod = (vc_logic.capacity_period_seconds(capperiod_raw)
                 if capperiod_raw else None)
    return capacities, capperiod


def _load_side(directory: str, warnings: list[str]) -> dict:
    """Volúmenes + capacidades + base de UNA carpeta de salida."""
    side = {
        "volumes": {},
        "basis": vc_logic.BASIS_DAILY,
        "volume_source": "",
        "volume_format": "",
        "capacities": {},
        "network_source": "",
        "capperiod_s": None,
    }
    csv_path = _find_data_file(directory, _VOLUME_CSV_SUFFIXES)
    xml_path = "" if csv_path else _find_data_file(
        directory, _VOLUME_XML_SUFFIXES)
    if csv_path:
        volumes, basis, fmt = _volume_from_csv(csv_path)
        side.update(volumes=volumes, basis=basis,
                    volume_source=csv_path, volume_format=fmt)
    elif xml_path:
        volumes, capacities, capperiod, basis = _volume_from_xml(xml_path)
        side.update(volumes=volumes, basis=basis,
                    volume_source=xml_path, volume_format="output_links_xml",
                    capacities=capacities, capperiod_s=capperiod)
    else:
        warnings.append(
            f"{directory}: no hay output_links.csv ni output_links.xml; los "
            "volúmenes de esta carpeta quedan vacíos (los Δvol serán NULL).")
    network_path = find_network_source([directory])
    if not network_path:
        network_path = _find_data_file(
            directory,
            ("output_network.xml", "output_network.xml.gz",
             "output_network.xml.bz2", "output_network.xml.zst",
             "network.xml", "network.xml.gz", "network.xml.bz2",
             "network.xml.zst"))
    if network_path:
        capacities, capperiod = _read_network(network_path)
        side["network_source"] = network_path
        side["capacities"].update(capacities)
        if capperiod is not None:
            side["capperiod_s"] = capperiod
    else:
        warnings.append(
            f"{directory}: no hay output_network.xml/network.xml; la "
            "capacidad solo se tomará del XML de volúmenes si la trae (LOS "
            "puede quedar sin dato).")
    return side


# -------------------------------------------------------------- LOS links

def _los(volume, capacity, basis, k_factor, capperiod_s) -> tuple[str, float | None]:
    """``(clase LOS, V/C)`` de un link; ``("", None)`` sin dato."""
    ratio = vc_logic.vc_ratio(
        volume, capacity, basis=basis, k_factor=k_factor,
        capacity_period_s=(capperiod_s or vc_logic.DEFAULT_CAPACITY_PERIOD_S))
    if ratio is None:
        return vc_logic.LOS_NONE, None
    return vc_logic.los_class(ratio), ratio


def _link_comparison(side_a: dict, side_b: dict,
                     k_factor: float) -> list[dict]:
    """Filas por link canónico con Δvol_car, V/C y ΔLOS de A/B."""
    ids = set(side_a["volumes"]) | set(side_b["volumes"])
    ids |= set(side_a["capacities"]) | set(side_b["capacities"])
    rows: list[dict] = []
    for link_id in sorted(ids, key=_sort_link_id):
        volume_a = side_a["volumes"].get(link_id)
        volume_b = side_b["volumes"].get(link_id)
        capacity_a = side_a["capacities"].get(link_id)
        capacity_b = side_b["capacities"].get(link_id)
        los_a, vc_a = _los(volume_a, capacity_a, side_a["basis"], k_factor,
                           side_a["capperiod_s"])
        los_b, vc_b = _los(volume_b, capacity_b, side_b["basis"], k_factor,
                           side_b["capperiod_s"])
        delta_volume = (volume_b - volume_a
                        if volume_a is not None and volume_b is not None
                        else None)
        if los_a and los_b:
            delta_los = _LOS_RANK[los_b] - _LOS_RANK[los_a]
            los_change = f"{los_a}\u2192{los_b}"
            trend = ("worse" if delta_los > 0
                     else ("better" if delta_los < 0 else "same"))
        else:
            delta_los = None
            los_change = ""
            trend = ""
        rows.append({
            "link_id": link_id,
            "vol_car_a": volume_a,
            "vol_car_b": volume_b,
            "delta_vol_car": delta_volume,
            "capacity_a": capacity_a,
            "capacity_b": capacity_b,
            "vc_a": vc_a,
            "vc_b": vc_b,
            "los_a": los_a,
            "los_b": los_b,
            "delta_los": delta_los,
            "los_change": los_change,
            "los_trend": trend,
        })
    return rows


# ------------------------------------------------------------------- stats

def _split_row(line: str) -> list[str]:
    """Celdas de una línea TSV/CSV/espaciada.

    El tab manda; luego ``;`` (``GlobalConfigGroup.defaultDelimiter`` del
    Controler) y ``,`` (CSV genérico). Sin delimitador se separa por 2+
    espacios y, como último recurso, por espacios sueltos.
    """
    if "\t" in line:
        return [cell.strip() for cell in line.split("\t")]
    if ";" in line:
        return [cell.strip() for cell in line.split(";")]
    if "," in line:
        return [cell.strip() for cell in line.split(",")]
    stripped = line.strip()
    if not stripped:
        return []
    cells = _SPACES.split(stripped)
    if len(cells) == 1:
        cells = stripped.split()
    return cells


def _parse_table(path: str) -> tuple[str, list, list[dict]]:
    """``(clave del encabezado, columnas, filas {key, values})``.

    Acepta UTF-8 con BOM (los CSV del Controler lo llevan) y descarta líneas
    vacías y de comentario.
    """
    try:
        with open_binary(path) as fh:
            text = fh.read().decode("utf-8-sig", errors="replace")
    except OSError as exc:
        raise CompareError(f"{path}: no se pudo leer ({exc}).") from exc
    lines = [line for line in text.splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise CompareError(f"{path}: la tabla de estadísticas está vacía.")
    header = _split_row(lines[0])
    header_key = header[0] if header else ""
    columns = [cell or f"col{index}"
               for index, cell in enumerate(header[1:], start=1)]
    rows: list[dict] = []
    seen: set[str] = set()
    for line in lines[1:]:
        cells = _split_row(line)
        if not cells:
            continue
        key = cells[0]
        if key in seen:
            continue  # fila duplicada: la primera manda (determinista)
        seen.add(key)
        values = {}
        for index, column in enumerate(columns, start=1):
            raw = cells[index] if index < len(cells) else None
            values[column] = _number(raw) if raw not in (None, "") else None
        rows.append({"key": key, "values": values})
    return header_key, columns, rows


def _iteration_key(value: str):
    """Clave de scorestats: entero de iteración si parsea, si no el texto."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return value


def _transpose_iterations(columns: list[str],
                          rows: list[dict]) -> tuple[list, list[dict]]:
    """Reorienta ``iteration;modo…`` a filas por modo y columnas=iteración.

    Es el formato real de ``modestats.csv``
    (``ModeStatsControllerListener``: una fila por iteración y una columna por
    modo). Para A/B la comparación más útil es la SERIE de cada modo, así que
    cada modo pasa a ser una fila y las iteraciones (enteros) sus columnas,
    igual que en ``scorestats``: así se ve la evolución completa y el último
    valor con su delta/pct, sin inventar una métrica que el archivo no trae.
    """
    iterations = [_iteration_key(row["key"]) for row in rows]
    transposed = []
    for mode in columns:
        values = {iteration: row["values"].get(mode)
                  for iteration, row in zip(iterations, rows)}
        transposed.append({"key": mode, "values": values})
    return iterations, transposed


def _compare_table(path_a: str, path_b: str, label: str,
                   key_field: str = "metric",
                   iteration_columns: bool = False) -> dict:
    """Compara dos tablas de estadísticas (modo a modo o por iteración).

    ``iteration_columns=True`` reconoce el ``modestats.csv`` real
    (``iteration;modo…``) y lo transpone a filas por modo con la serie de
    iteraciones en ``values``; el ``.txt`` métrico × modo conserva su forma.
    """
    if not path_a and not path_b:
        return {"available": False, "source_a": "", "source_b": "",
                "columns": [], "rows": []}
    header_a, columns_a, rows_a = (_parse_table(path_a) if path_a
                                   else ("", [], []))
    header_b, columns_b, rows_b = (_parse_table(path_b) if path_b
                                   else ("", [], []))
    if iteration_columns:
        if header_a.strip().lower().startswith("iteration"):
            columns_a, rows_a = _transpose_iterations(columns_a, rows_a)
        if header_b.strip().lower().startswith("iteration"):
            columns_b, rows_b = _transpose_iterations(columns_b, rows_b)
    columns = list(dict.fromkeys([*columns_a, *columns_b]))
    map_a = {row["key"]: row["values"] for row in rows_a}
    map_b = {row["key"]: row["values"] for row in rows_b}
    keys = [*map_a, *(key for key in map_b if key not in map_a)]
    rows = []
    for key in keys:
        values = {}
        for column in columns:
            value_a = map_a.get(key, {}).get(column)
            value_b = map_b.get(key, {}).get(column)
            delta = (value_b - value_a
                     if value_a is not None and value_b is not None else None)
            pct = (delta / abs(value_a) * 100.0
                   if delta is not None and value_a not in (None, 0) else None)
            values[column] = {"a": value_a, "b": value_b, "delta": delta,
                              "pct_delta": pct}
        row = {key_field: _iteration_key(key)
               if key_field == "iteration" else key,
               "values": values}
        rows.append(row)
    return {
        "available": True,
        "source_a": path_a,
        "source_b": path_b,
        "label": label,
        "columns": columns,
        "rows": rows,
    }


# ------------------------------------------------------------------ público

def compare_outputs(dir_a: str, dir_b: str, *,
                    k_factor: float = vc_logic.DEFAULT_K_FACTOR) -> dict:
    """Compara dos carpetas de salida de MATSim (A vs B).

    Devuelve un dict PLANO:

    - ``links``: una fila por link canónico con ``vol_car_a/b``,
      ``delta_vol_car``, ``capacity_a/b``, ``vc_a/b``, ``los_a/b``,
      ``delta_los`` (ordinal, negativo = mejora), ``los_change`` (``"C→D"``) y
      ``los_trend`` (``worse``/``better``/``same``);
    - ``modestats``: ``modestats.csv`` real (``iteration;modo…``) → una fila
      por modo con ``{"metric": modo, "values": {iteración: {a,b,delta,
      pct_delta}}}`` (la serie completa; el último valor es la última
      iteración); ``modestats.txt`` heredado → una fila por métrica con
      ``values`` por modo;
    - ``scorestats``: filas ``{"iteration", "values": {columna: ...}}``;
    - ``volumes``/``network``: rutas y formato usados por cada lado;
    - ``warnings``: insumos ausentes que dejan campos en NULL (nunca un error
      silencioso ni ceros inventados).

    El ``.csv`` del Controler tiene prioridad sobre el ``.txt`` heredado y el
    archivo se busca recursivamente (``<runId>.modestats.csv`` incluido).
    Lanza `CompareError` si una carpeta no existe o un archivo presente es
    ilegible/inconsistente (el usuario debe verlo, no una tabla vacía).
    """
    for label, directory in (("A", dir_a), ("B", dir_b)):
        if not dir_a or not os.path.isdir(str(directory)):
            raise CompareError(
                f"la carpeta {label} no existe o no es un directorio: "
                f"{directory!r}")
    warnings: list[str] = []
    side_a = _load_side(str(dir_a), warnings)
    side_b = _load_side(str(dir_b), warnings)
    links = _link_comparison(side_a, side_b, k_factor)

    modestats_a = _find_data_file(str(dir_a), _MODESTATS_SUFFIXES)
    modestats_b = _find_data_file(str(dir_b), _MODESTATS_SUFFIXES)
    scorestats_a = _find_data_file(str(dir_a), _SCORESTATS_SUFFIXES)
    scorestats_b = _find_data_file(str(dir_b), _SCORESTATS_SUFFIXES)
    modestats_label = os.path.basename(
        modestats_a or modestats_b) or "modestats"
    scorestats_label = os.path.basename(
        scorestats_a or scorestats_b) or "scorestats"
    if (modestats_a and not modestats_b) or (modestats_b and not modestats_a):
        warnings.append(
            f"{modestats_label} solo existe en un lado: la comparativa tiene "
            "NULL donde falta.")
    if (scorestats_a and not scorestats_b) or (scorestats_b and not scorestats_a):
        warnings.append(
            f"{scorestats_label} solo existe en un lado: la comparativa tiene "
            "NULL donde falta.")

    return {
        "dir_a": str(dir_a),
        "dir_b": str(dir_b),
        "links": links,
        "modestats": _compare_table(modestats_a, modestats_b,
                                    modestats_label, key_field="metric",
                                    iteration_columns=True),
        "scorestats": _compare_table(scorestats_a, scorestats_b,
                                     scorestats_label,
                                     key_field="iteration"),
        "volumes": {
            "a": {"source": side_a["volume_source"],
                  "format": side_a["volume_format"],
                  "basis": side_a["basis"]},
            "b": {"source": side_b["volume_source"],
                  "format": side_b["volume_format"],
                  "basis": side_b["basis"]},
        },
        "network": {
            "a": {"source": side_a["network_source"],
                  "capperiod_s": side_a["capperiod_s"]},
            "b": {"source": side_b["network_source"],
                  "capperiod_s": side_b["capperiod_s"]},
        },
        "k_factor": float(k_factor),
        "warnings": warnings,
    }
