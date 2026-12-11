"""Cálculo V/C y LOS (HCM) con la escala real de MATSim.

Módulo puro (sin Qt/PyQGIS) para que las dos rutas que muestran V/C usen la
MISMA fórmula y los MISMOS umbrales:

- los campos virtuales de la tabla ``output_links``
  (`layers._add_vc_ratio_and_los_fields`);
- los campos materializados de la capa de red
  (`layers._transfer_volumes_to_network`).

Escala MATSim (por qué no se puede dividir ``vol_car`` entre ``capacity``):

- ``output_links.csv`` trae ``vol_car`` **diario** (24 h);
- ``network.xml`` declara ``capacity`` por **periodo de capacidad**
  (``<links capperiod="01:00:00">``, 1 h por defecto);
- ``qsim`` aplica ``flowCapacityFactor`` (y, si la corrida es una muestra,
  la escala de la muestra) al periodo.

Por eso:

- fuente horaria (``linkstats`` de una hora concreta): V/C directo con la
  capacidad normalizada a una hora;
- fuente diaria (``output_links.csv``): volumen de hora pico estimado
  ``vol_car * k_factor`` frente a la capacidad efectiva
  ``capacity * (3600 / capperiod_s) * flowCapacityFactor * sample_scale``.

``k_factor`` es configurable (default 0.10: 10 % del volumen diario en la
hora pico). El campo lleva alias/comentario indicando si el V/C es de **hora
simulada** o de **hora pico estimada**.
"""

from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET

#: Fracción del volumen diario que se asume en la hora pico (10 %).
DEFAULT_K_FACTOR = 0.10
#: ``qsim.flowCapacityFactor`` por defecto de MATSim.
DEFAULT_FLOW_CAPACITY_FACTOR = 1.0
#: Escala de la muestra por defecto (1.0 = corrida completa).
DEFAULT_SAMPLE_SCALE = 1.0
#: Porcentajes de muestra ofrecidos en la UI («muestra» de la corrida).
SAMPLE_PERCENTAGES = (1.0, 5.0, 10.0, 25.0, 50.0, 100.0)
#: Porcentaje de muestra por defecto (corrida completa, factor 1.0).
DEFAULT_SAMPLE_PERCENTAGE = 100.0
#: ``capperiod`` por defecto de ``network.xml`` (``01:00:00``).
DEFAULT_CAPACITY_PERIOD_S = 3600.0

#: Fuente horaria: el volumen YA es de una hora simulada.
BASIS_HOURLY = "hourly"
#: Fuente diaria: se estima la hora pico con ``k_factor``.
BASIS_DAILY = "daily"
BASIS_LABELS = {
    BASIS_HOURLY: "hora simulada",
    BASIS_DAILY: "hora pico estimada",
}

#: Umbral superior (exclusivo) de cada clase HCM; por encima del último, F.
#: ÚNICA fuente de verdad: la usan `los_class`, la expresión QGIS y el
#: renderer (`layers._apply_vc_ratio_symbology`).
LOS_THRESHOLDS = (
    (0.4, "A"),
    (0.6, "B"),
    (0.7, "C"),
    (0.9, "D"),
    (1.0, "E"),
)
LOS_OVERFLOW = "F"
#: LOS vacío = sin dato (volumen/capacidad nulos o capacidad <= 0).
LOS_NONE = ""

#: Descripción y estilo de cada clase HCM (color/anchura del renderer).
LOS_STYLES = {
    "A": ("Flujo libre", "#1b5e20", "0.5"),
    "B": ("Flujo razonable", "#4caf50", "0.55"),
    "C": ("Flujo estable", "#ffeb3b", "0.6"),
    "D": ("Aproximación a capacidad", "#ff9800", "0.65"),
    "E": ("Capacidad", "#e53935", "0.7"),
    "F": ("Congestión severa", "#b71c1c", "0.75"),
}
#: Estilo de la regla ELSE del renderer (sin dato).
LOS_STYLE_NONE = ("#a0a0a0", "0.5", "dash")

_NUMERIC = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _number(value) -> float | None:
    """Float finito o ``None`` (bool, texto no numérico y NaN no valen)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _positive(value, fallback: float) -> float:
    """Number > 0; un valor inválido cae al ``fallback`` documentado."""
    number = _number(value)
    return fallback if number is None or number <= 0 else number


def num(value: float) -> str:
    """Constante numérica para una expresión QGIS (sin notación rara)."""
    return f"{float(value):.12g}"


def _valid_percentage(value) -> float:
    """Porcentaje válido (> 0, finito, no bool); si no, `ValueError`."""
    number = _number(value)
    if number is None or number <= 0:
        raise ValueError(
            f"el porcentaje de muestra debe ser > 0 (recibido {value!r})")
    return number


def sample_factor(percentage) -> float:
    """Factor que lleva el simulado de una muestra al 100 % de la demanda.

    ``factor = 100 / porcentaje``: una corrida al 10 % necesita ×10 y una
    al 1 %, ×100; al 100 %, ×1 (sin escalar). Acepta cualquier porcentaje
    > 0 (la UI solo ofrece `SAMPLE_PERCENTAGES`); <= 0 o no numérico lanza
    `ValueError`.
    """
    return 100.0 / _valid_percentage(percentage)


def sample_scale_from_percentage(percentage) -> float:
    """Fracción de muestra (`sample_scale` de V/C) desde un porcentaje.

    10 % → 0.1, 100 % → 1.0. Es el recíproco de `sample_factor`: multiplicar
    el volumen por el factor equivale a multiplicar la capacidad por esta
    fracción, así que ambas rutas dan el mismo V/C.
    """
    return _valid_percentage(percentage) / 100.0


def percentage_from_sample_factor(factor) -> float:
    """Porcentaje de muestra desde un factor (p. ej. la escala guardada).

    ``100 / factor``: un factor 10 guardado por la UI antigua («escala del
    simulado») se muestra como 10 %. Factor <= 0/no numérico: `ValueError`.
    """
    return 100.0 / _valid_percentage(factor)


def nearest_sample_percentage(value) -> float:
    """Porcentaje de `SAMPLE_PERCENTAGES` más cercano a `value`.

    Un valor inválido (<= 0, no numérico) cae a `DEFAULT_SAMPLE_PERCENTAGE`:
    es la migración suave de ajustes viejos a las opciones del combo.
    """
    number = _number(value)
    if number is None or number <= 0:
        return DEFAULT_SAMPLE_PERCENTAGE
    return min(SAMPLE_PERCENTAGES, key=lambda option: abs(option - number))


def sample_percentage_from_factor(factor) -> float:
    """Opción del combo equivalente a un factor antiguo, ya ajustada.

    Factor 10 → 10 %; un factor sin opción exacta (×4 = 25 %) cae a la más
    cercana; uno inválido, al 100 %.
    """
    number = _number(factor)
    if number is None or number <= 0:
        return DEFAULT_SAMPLE_PERCENTAGE
    return nearest_sample_percentage(100.0 / number)


def scaled_volume(volume, percentage):
    """Volumen simulado escalado al 100 % de la demanda, o `None` sin dato.

    ``volume × sample_factor(percentage)``; un volumen nulo/no numérico se
    conserva como `None` («sin dato», nunca 0 inventado).
    """
    value = _number(volume)
    if value is None:
        return None
    return value * sample_factor(percentage)


def los_class(ratio) -> str:
    """Letra HCM (A-F) del V/C, o ``""`` sin dato."""
    value = _number(ratio)
    if value is None:
        return LOS_NONE
    for upper, letter in LOS_THRESHOLDS:
        if value < upper:
            return letter
    return LOS_OVERFLOW


def hour_factor(capacity_period_s=DEFAULT_CAPACITY_PERIOD_S) -> float:
    """Factor que lleva una capacidad de ``capperiod`` a una hora."""
    return 3600.0 / _positive(capacity_period_s, DEFAULT_CAPACITY_PERIOD_S)


def _effective_sample_scale(sample_scale, sample_percentage) -> float:
    """Fracción de muestra efectiva: manda el porcentaje si viene dado.

    ``sample_percentage=10`` equivale a ``sample_scale=0.1`` (y a multiplicar
    el volumen diario por `sample_factor(10)` = 10 antes del V/C).
    """
    if sample_percentage is not None:
        return sample_scale_from_percentage(sample_percentage)
    return _positive(sample_scale, DEFAULT_SAMPLE_SCALE)


def vc_ratio(volume, capacity, *, basis=BASIS_DAILY,
             k_factor=DEFAULT_K_FACTOR,
             flow_capacity_factor=DEFAULT_FLOW_CAPACITY_FACTOR,
             sample_scale=DEFAULT_SAMPLE_SCALE,
             sample_percentage=None,
             capacity_period_s=DEFAULT_CAPACITY_PERIOD_S) -> float | None:
    """V/C de un link con la escala de MATSim.

    ``basis=BASIS_HOURLY`` usa el volumen tal cual (ya es de una hora); el
    resto de factores no se aplican ("V/C directo"). ``basis=BASIS_DAILY``
    estima la hora pico (``volume * k_factor``) y escala la capacidad como lo
    hace ``qsim``: periodo de capacidad, ``flowCapacityFactor`` y muestra.
    La muestra puede darse como fracción (``sample_scale``, histórico) o
    como porcentaje (``sample_percentage``, lo que muestra la UI): ambos
    dan el mismo V/C, porque multiplicar el volumen diario por
    ``sample_factor(percentage)`` equivale a multiplicar la capacidad por
    la fracción ``percentage / 100``.

    Devuelve ``None`` si volumen o capacidad son nulos/no numéricos, si la
    capacidad es <= 0 o si la base no es válida (un V/C NULL es "sin dato").
    Un ``sample_percentage`` inválido lanza `ValueError` (vía
    `sample_factor`).
    """
    volume_value = _number(volume)
    capacity_value = _number(capacity)
    if volume_value is None or volume_value < 0:
        return None
    if capacity_value is None or capacity_value <= 0:
        return None
    effective_capacity = capacity_value * hour_factor(capacity_period_s)
    if basis == BASIS_HOURLY:
        return volume_value / effective_capacity
    if basis != BASIS_DAILY:
        return None
    peak_volume = volume_value * _positive(k_factor, DEFAULT_K_FACTOR)
    effective_capacity *= _positive(flow_capacity_factor,
                                    DEFAULT_FLOW_CAPACITY_FACTOR)
    effective_capacity *= _effective_sample_scale(sample_scale,
                                                  sample_percentage)
    return peak_volume / effective_capacity


def basis_label(basis: str) -> str:
    """Etiqueta legible de la base usada en el campo."""
    return BASIS_LABELS.get(basis, BASIS_LABELS[BASIS_DAILY])


def vc_field_alias(basis=BASIS_DAILY, k_factor=DEFAULT_K_FACTOR) -> str:
    """Alias del campo ``v_c_ratio`` que declara de qué hora es el V/C."""
    if basis == BASIS_HOURLY:
        return "V/C (hora simulada)"
    return f"V/C (hora pico estimada, k={float(_positive(k_factor, DEFAULT_K_FACTOR)):.3g})"


def los_field_alias(basis=BASIS_DAILY) -> str:
    """Alias del campo ``LOS`` coherente con el del V/C."""
    return f"LOS HCM ({basis_label(basis)})"


def vc_field_comment(basis=BASIS_DAILY, *, k_factor=DEFAULT_K_FACTOR,
                     flow_capacity_factor=DEFAULT_FLOW_CAPACITY_FACTOR,
                     sample_scale=DEFAULT_SAMPLE_SCALE,
                     sample_percentage=None,
                     capacity_period_s=DEFAULT_CAPACITY_PERIOD_S) -> str:
    """Descripción/tooltip del cálculo, para el alias del campo."""
    if basis == BASIS_HOURLY:
        return ("V/C con volumen de una hora simulada (linkstats) y capacidad "
                f"normalizada a 1 h (capperiod={num(capacity_period_s)} s).")
    fraction = _effective_sample_scale(sample_scale, sample_percentage)
    return (
        "V/C estimado de hora pico: (vol_car diario × "
        f"k={num(_positive(k_factor, DEFAULT_K_FACTOR))}) / (capacity × "
        f"3600/capperiod(={num(_positive(capacity_period_s, DEFAULT_CAPACITY_PERIOD_S))} s)"
        f" × flowCapacityFactor={num(_positive(flow_capacity_factor, DEFAULT_FLOW_CAPACITY_FACTOR))}"
        f" × muestra={num(fraction)}).")


def vc_expression(*, volume_field="vol_car", capacity_field="capacity",
                  basis=BASIS_DAILY, k_factor=DEFAULT_K_FACTOR,
                  flow_capacity_factor=DEFAULT_FLOW_CAPACITY_FACTOR,
                  sample_scale=DEFAULT_SAMPLE_SCALE,
                  sample_percentage=None,
                  capacity_period_s=DEFAULT_CAPACITY_PERIOD_S) -> str:
    """Expresión QGIS del campo virtual ``v_c_ratio``.

    Es la misma fórmula que `vc_ratio`: el volumen SIN coalesce (un volumen
    NULL es "sin dato", igual que `vc_ratio(None, ...)` → ``None``) y
    ``nullif(capacity, 0)`` convierte la capacidad nula/0 en NULL; la
    división propaga el NULL y `los_expression` lo clasifica como vacío,
    NUNCA como LOS A.
    """
    volume = f'"{volume_field}"'
    capacity = f'nullif("{capacity_field}", 0)'
    factor = hour_factor(capacity_period_s)
    if basis == BASIS_HOURLY:
        numerator = volume
    elif basis == BASIS_DAILY:
        numerator = (f'{volume} * '
                     f'{num(_positive(k_factor, DEFAULT_K_FACTOR))}')
        factor *= _positive(flow_capacity_factor,
                            DEFAULT_FLOW_CAPACITY_FACTOR)
        factor *= _effective_sample_scale(sample_scale, sample_percentage)
    else:
        raise ValueError(f"base de V/C desconocida: {basis!r}")
    if abs(factor - 1.0) > 1e-12:
        denominator = f'({capacity} * {num(factor)})'
    else:
        denominator = capacity
    return f'({numerator}) / ({denominator})'


def los_expression(vc_expression_text: str, *,
                   capacity_field="capacity") -> str:
    """Expresión QGIS del campo virtual ``LOS`` a partir del V/C.

    Un V/C NULL (volumen o capacidad sin dato) es ``''`` (LOS_NONE), no "F":
    sin el ``IS NULL`` explícito, todas las comparaciones ``WHEN`` dan NULL
    (no verdaderas) y el CASE caería al ELSE 'F'.
    """
    lines = ["CASE",
             f'    WHEN "{capacity_field}" IS NULL OR '
             f'"{capacity_field}" <= 0 THEN \'\'',
             f'    WHEN ({vc_expression_text}) IS NULL THEN \'\'']
    for upper, letter in LOS_THRESHOLDS:
        lines.append(f'    WHEN ({vc_expression_text}) < {num(upper)} '
                     f"THEN '{letter}'")
    lines.append(f"    ELSE '{LOS_OVERFLOW}'")
    lines.append("END")
    return "\n".join(lines)


def los_rule_label(letter: str) -> str:
    """Etiqueta de la regla del renderer: ``LOS C: 0.6 ≤ V/C < 0.7 (…)``."""
    description = LOS_STYLES.get(letter, ("", "", ""))[0]
    previous = 0.0
    for upper, candidate in LOS_THRESHOLDS:
        if candidate == letter:
            return (f"LOS {letter}: {num(previous)} ≤ V/C < {num(upper)} "
                    f"({description})")
        previous = upper
    return f"LOS {letter}: V/C ≥ {num(previous)} ({description})"


# ------------------------------------------------------------------ config


def find_output_config(output_dir) -> str:
    """``output_config.xml``/``config.xml`` de la corrida (ruta ABSOLUTA), o ``""``.

    MATSim escribe ``output_config.xml`` en la raíz de salida; también se
    acepta ``config.xml`` y el prefijo ``<runId>.``. La búsqueda es recursiva
    (algunas corridas dejan la salida en subcarpetas). Fuente única del
    barrido: `outputs._find_output_name` (la misma que los ``output_*``),
    con la ruta absoluta que piden `read_flow_capacity_factor` y
    `_crs_from_config`.
    """
    if not output_dir or not os.path.isdir(output_dir):
        return ""
    from .outputs import _find_output_name

    rel = _find_output_name(output_dir, ("output_config.xml", "config.xml"))
    if not rel:
        return ""
    return os.path.abspath(os.path.join(output_dir, rel))


def _config_param(config_path: str, names) -> float | None:
    """Último valor válido de ``param name`` en cualquier módulo del config."""
    if not config_path or not os.path.isfile(config_path):
        return None
    try:
        root = ET.parse(config_path).getroot()
    except (OSError, ET.ParseError):
        return None
    wanted = {name.lower() for name in names}
    value = None
    for module in root.iter("module"):
        for param in module.findall("param"):
            if (param.get("name") or "").lower() in wanted:
                number = _number(param.get("value"))
                if number is not None:
                    # ConfigDoc se queda con el último módulo/param repetido.
                    value = number
    return value


def read_flow_capacity_factor(config_path: str,
                              default: float = DEFAULT_FLOW_CAPACITY_FACTOR) -> float:
    """``qsim.flowCapacityFactor`` del config (1.0 si falta/inválido).

    Se busca el módulo ``qsim`` primero; si el config enriquecido no lo trae,
    vale cualquier módulo con ese parámetro (misma semántica de ConfigDoc).
    """
    if not config_path or not os.path.isfile(config_path):
        return default
    try:
        root = ET.parse(config_path).getroot()
    except (OSError, ET.ParseError):
        return default
    value = None
    for module in root.iter("module"):
        for param in module.findall("param"):
            if (param.get("name") or "").lower() != "flowcapacityfactor":
                continue
            number = _number(param.get("value"))
            if number is None or number <= 0:
                continue
            if module.get("name") == "qsim" or value is None:
                value = number
    return default if value is None else value


def read_sample_size(config_path: str) -> float | None:
    """Escala de muestra del config (``sampleSize``), o ``None`` si no existe.

    MATSim no siempre escribe la muestra en el config (se fija en código); por
    eso el default del cálculo es 1.0 y la escala solo se aplica cuando el
    config la declara.
    """
    return _config_param(config_path, ("sampleSize", "sample"))


def capacity_period_seconds(value) -> float:
    """``capperiod`` (``HH:MM:SS`` o segundos) a segundos; 3600 si no vale."""
    if value is None:
        return DEFAULT_CAPACITY_PERIOD_S
    text = str(value).strip()
    if not text:
        return DEFAULT_CAPACITY_PERIOD_S
    if ":" in text:
        parts = text.split(":")
        try:
            numbers = [float(part) for part in parts]
        except ValueError:
            return DEFAULT_CAPACITY_PERIOD_S
        if not numbers or any(number < 0 for number in numbers):
            return DEFAULT_CAPACITY_PERIOD_S
        seconds = 0.0
        for number in numbers:
            seconds = seconds * 60.0 + number
        return _positive(seconds, DEFAULT_CAPACITY_PERIOD_S)
    return _positive(text, DEFAULT_CAPACITY_PERIOD_S)


# ------------------------------------------------------------- volumen hora


def find_linkstats(output_dir) -> str:
    """``ITERS/it.<n>/<n>.linkstats.txt*`` de la iteración más alta, o ``""``.

    Reproduce la búsqueda de ``counts_logic`` sin depender de sus privadas.
    """
    if not output_dir or not os.path.isdir(output_dir):
        return ""
    import glob

    pattern = os.path.join(output_dir, "ITERS", "it.*", "*.linkstats.txt*")
    best: tuple[int, str] | None = None
    for path in sorted(glob.glob(pattern)):
        match = re.search(r"it\.(\d+)", path.replace("\\", "/"))
        if not match:
            continue
        iteration = int(match.group(1))
        if best is None or iteration > best[0]:
            best = (iteration, path)
    return "" if best is None else best[1]


def peak_hour(hourly: dict[str, dict[int, float]],
              hour: int | None = None) -> int | None:
    """Hora seleccionada o, sin selección, la de mayor volumen total."""
    if hour is not None:
        return int(hour)
    totals: dict[int, float] = {}
    for values in hourly.values():
        for key, volume in values.items():
            totals[key] = totals.get(key, 0.0) + float(volume)
    if not totals:
        return None
    return max(totals, key=lambda key: (totals[key], -key))


def volumes_for_hour(hourly: dict[str, dict[int, float]],
                     hour: int | None = None) -> tuple[dict[str, float], int | None]:
    """``({link_id: volumen}, hora)`` de la hora de pico/seleccionada."""
    selected = peak_hour(hourly, hour)
    if selected is None:
        return {}, None
    return ({link_id: values[selected] for link_id, values in hourly.items()
             if selected in values}, selected)
