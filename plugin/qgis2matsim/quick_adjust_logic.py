"""Lógica pura del Ajuste Rápido v2 (sin Qt ni QGIS).

El dock ``panel_quick_adjust`` aporta la interacción; aquí vive lo que se
puede probar sin PyQGIS:

- el escape de literales QGIS (``_quoted``), compartido por todos los filtros
  del panel;
- las conversiones km/h ↔ m/s y la detección de campos de volumen horario;
- la normalización/validación de ``capacity``, ``permlanes`` y ``modes`` como
  AVISOS (nunca candados: el usuario decide);
- el registro de una edición de link en el journal del GPKG de sesión usando
  la API pura ``Scenario.edit_session`` + ``edit_attr`` de matsimkit. NO pasa
  por ``network_edits.py`` (ese módulo es del flujo «Registrar ediciones de
  red» completo; el dock solo journaliza el link que está ajustando).

El registro es atómico respecto al journal: si un atributo no se puede
journalizar, se revierte el grupo con ``rollback_journal_since`` y no queda
ninguna entrada a medias.
"""

from __future__ import annotations

import math
import re

try:  # dentro del paquete del plugin
    from .edit_logic import (EDITABLE_LINK_ATTRS, attr_text,
                         format_rejections, link_edit_rows)
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from edit_logic import (EDITABLE_LINK_ATTRS, attr_text,
                            format_rejections, link_edit_rows)

try:  # dentro del paquete del plugin
    from .vc_logic import (DEFAULT_SAMPLE_PERCENTAGE, SAMPLE_PERCENTAGES,
                           nearest_sample_percentage, sample_factor,
                           scaled_volume)
except ImportError:  # pruebas: módulo suelto con el directorio del plugin en sys.path
    from vc_logic import (DEFAULT_SAMPLE_PERCENTAGE, SAMPLE_PERCENTAGES,
                          nearest_sample_percentage, sample_factor,
                          scaled_volume)

#: Factor de conversión entre km/h (UI) y m/s (freespeed de MATSim).
KMH_PER_MS = 3.6

#: Unidades del control de velocidad; la capa SIEMPRE guarda m/s.
SPEED_UNIT_KMH = "km/h"
SPEED_UNIT_MS = "m/s"

#: Rango de edición de la velocidad en km/h (la unidad por defecto).
MAX_SPEED_KMH = 200.0

#: Rango de edición de la capacidad.
MAX_CAPACITY = 100000.0

#: Rango de edición de permlanes (carriles por sentido).
MAX_PERMLANES = 20.0

#: Unidades de los volúmenes: ambos totales son diarios en el modo diario;
#: una hora de la capa «Conteos» es un volumen por hora.
VOLUME_UNIT_DAILY = "veh/día"
VOLUME_UNIT_HOURLY = "veh/h"

#: Aviso del modo horario cuando el simulado disponible es diario.
HOURLY_GEH_HINT = (
    "comparación hora-vs-día no válida; usa «Ver Calibración» con "
    "linkstats.txt para GEH por hora")

#: Campos de volumen simulado POR HORA (p. ej. ``vol_12``, ``volumen_12``).
_HOURLY_VOLUME_FIELD = re.compile(
    r"^(?:vol|volumen|vol_car|volume)[_ ]?(\d{1,2})$", re.IGNORECASE)


def _quoted(value) -> str:
    """Literal de cadena para una expresión QGIS, con comillas simples.

    Mismo escapado que ``QgsExpression.quotedValue`` (barra invertida y
    comilla simple duplicadas, controles como ``\\n``): un link_id como
    ``BW-0'1`` produce ``'BW-0''1'`` y el filtro no se rompe ni se inyecta.
    Se mantiene puro para poder probarlo sin ``qgis.core``.
    """
    text = str(value)
    text = text.replace("\\", "\\\\")
    text = text.replace("'", "''")
    text = text.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return "'" + text + "'"


def hourly_volume_fields(fields) -> dict[int, str]:
    """``{hora: campo}`` de los campos de volumen simulado horario de la capa.

    Reconoce ``vol_1``..``vol_24`` (también ``volumen_12``/``vol_car_12``).
    No adivina otros nombres: las capas del plugin traen ``vol_car`` DIARIO y
    solo estos campos explícitos cuentan como simulado por hora.
    """
    names = fields.names() if hasattr(fields, "names") else list(fields)
    found: dict[int, str] = {}
    for name in names:
        match = _HOURLY_VOLUME_FIELD.match(name)
        if not match:
            continue
        hour = int(match.group(1))
        if 1 <= hour <= 24:
            found.setdefault(hour, name)
    return found


def kmh_to_ms(value: float) -> float:
    """Velocidad de la UI (km/h) → m/s, la unidad de MATSim."""
    return float(value) / KMH_PER_MS


def ms_to_kmh(value: float) -> float:
    """Velocidad de MATSim (m/s) → km/h, la unidad por defecto de la UI."""
    return float(value) * KMH_PER_MS


def speed_to_layer(value: float, unit: str) -> float:
    """Valor del control en ``unit`` → m/s para la capa de red."""
    return kmh_to_ms(value) if unit == SPEED_UNIT_KMH else float(value)


def speed_in_unit(value_ms: float, unit: str) -> float:
    """Valor de la capa (m/s) → ``unit`` para mostrarlo en el control."""
    return ms_to_kmh(value_ms) if unit == SPEED_UNIT_KMH else float(value_ms)


def scaled_simulated_volume(simulated, percentage):
    """Simulado escalado al 100 % de la demanda (`vc_logic.scaled_volume`)."""
    return scaled_volume(simulated, percentage)


def calculate_geh(simulated: float | None,
                  observed: float | None,
                  sample_percentage: float = DEFAULT_SAMPLE_PERCENTAGE
                  ) -> float | None:
    """GEH entre simulado y observado (fórmula estándar; 0/0 = 0).

    El simulado se escala antes con ``sample_factor(sample_percentage)``
    (una corrida al 10 % va ×10 contra el conteo observado); el 100 % por
    defecto no altera el cálculo histórico. Un volumen nulo sigue siendo
    «sin dato». Un porcentaje inválido lanza `ValueError` vía `vc_logic`.
    """
    if simulated is None or observed is None:
        return None
    simulated = scaled_simulated_volume(simulated, sample_percentage)
    if simulated is None:
        return None
    if simulated <= 0 and observed <= 0:
        return 0.0
    if simulated <= 0 or observed <= 0:
        # (5, -5) daría división por cero: GEH no está definido con un
        # volumen no positivo (ni simulado ni observado puede ser negativo).
        return None
    return math.sqrt(2.0 * (simulated - observed) ** 2 / (simulated + observed))


def format_link_type(value) -> str:
    """Tipo del link como texto; ``—`` si falta el campo."""
    if value is None or str(value).strip() == "":
        return "—"
    return str(value)


# ------------------------------------------------- normalización / avisos


def normalize_modes(text) -> str:
    """``"car, truck"`` → ``"car,truck"`` (separador de MATSim)."""
    if text is None:
        return ""
    parts = [part.strip() for part in str(text).split(",")]
    return ",".join(part for part in parts if part)


def _positive_number_warnings(value, label: str, zero_risk: str) -> list[str]:
    """Avisos de un campo numérico > 0 (None/strings no numéricos incluidos)."""
    if value is None:
        return [f"{label} vacío"]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return [f"{label} no es un número válido: {value!r}"]
    if number <= 0:
        return [zero_risk]
    return []


def validate_capacity(value) -> list[str]:
    """Avisos de capacidad (no bloquea: solo describe el riesgo)."""
    return _positive_number_warnings(
        value, "capacidad", "capacidad ≤ 0: el link no admitirá flujo")


def validate_permlanes(value) -> list[str]:
    """Avisos de permlanes (número de carriles)."""
    return _positive_number_warnings(
        value, "permlanes", "permlanes ≤ 0: sin carriles el link es inutilizable")


def validate_modes(text) -> list[str]:
    """Avisos de ``modes``: lista separada por comas, sin tokens vacíos."""
    normalized = normalize_modes(text)
    if not normalized:
        return ["modes vacío: el link quedará sin modos asignados"]
    parts = normalized.split(",")
    warnings = []
    for part in parts:
        if any(character.isspace() for character in part):
            warnings.append("modes no admite espacios dentro de un modo")
            break
    return warnings


def validation_warnings(capacity=None, permlanes=None, modes=None) -> list[str]:
    """Avisos de los tres campos; ``None`` significa «campo no editable»."""
    warnings: list[str] = []
    if capacity is not None:
        warnings.extend(validate_capacity(capacity))
    if permlanes is not None:
        warnings.extend(validate_permlanes(permlanes))
    if modes is not None:
        warnings.extend(validate_modes(modes))
    return warnings


# --------------------------------------------------- registro en el journal


def pending_link_edits(changed: dict, fields, fid,
                       link_id) -> tuple[dict[str, str], str]:
    """Cambios del buffer de QGIS de UN feature → ``({attr: texto}, rechazos)``.

    ``changed`` es ``QgsVectorLayerEditBuffer.changedAttributeValues()``
    (``{fid: {índice_campo: valor}}``). Se filtra al ``fid`` del link y se
    reutiliza ``edit_logic.link_edit_rows``: los campos de proyección o
    topología se rechazan con el mismo criterio que el flujo completo y el
    motivo se devuelve para que el dock NO confirme la capa en silencio.
    """
    names = {index: fields.at(index).name()
             for index in range(fields.count())}
    per_field = changed.get(fid, {})
    plain = {fid: {names[index]: value
                   for index, value in per_field.items()
                   if index in names}}
    entries, rejected = link_edit_rows(plain, {fid: link_id})
    if rejected:
        return {}, format_rejections(rejected)
    return {entry["attr"]: entry["value"] for entry in entries}, ""


def buffer_edits_blocker(changed: dict, fid) -> str:
    """Motivo por el que el buffer NO debe confirmarse en un solo paso.

    El botón «Aplicar y Registrar» solo journaliza el link ajustado. Si la
    capa trae cambios de OTROS links, altas, bajas o geometrías movidas,
    confirmar el buffer los sacaría del buffer sin pasar por el journal; se
    avisa y se deja «Registrar ediciones de red» para ese caso.
    """
    others = [other for other in changed if other != fid]
    if others:
        return f"hay cambios pendientes en {len(others)} link(s) más"
    return ""


def register_link_edits(gpkg, link_id, changes: dict[str, str],
                        group_id: str = "edit") -> tuple[bool, str]:
    """Journaliza ``changes`` del link en el GPKG de sesión.

    ``changes`` ya viene con el texto XML de cada atributo (``attr_text``);
    solo se aceptan los atributos de ``EDITABLE_LINK_ATTRS``. Devuelve
    ``(ok, error)``: en error el journal queda como estaba (nada a medias).
    El commit de la CAPA (que sincroniza ``mk_links``) es responsabilidad del
    llamador, igual que en «Registrar ediciones de red».
    """
    entries = {str(attr): attr_text(value)
               for attr, value in (changes or {}).items()
               if attr in EDITABLE_LINK_ATTRS}
    if not entries:
        return True, ""
    try:
        from matsimkit.session import Scenario
        from matsimkit.storage import journal_read
    except ImportError as exc:  # matsimkit ausente: el panel sigue usable
        return False, f"matsimkit no está disponible: {exc}"
    try:
        scenario = Scenario.edit_session(str(gpkg))
    except Exception as exc:  # noqa: BLE001 - GPKG movido/ajeno: mensaje al usuario
        return False, f"no se pudo abrir la sesión de edición: {exc}"

    try:
        existing = journal_read(scenario.conn)
        pre_max = existing[-1]["gid"] if existing else 0
        failed = []
        for attr, value in entries.items():
            if not scenario.edit_attr("network", str(link_id), attr, value,
                                      group_id=group_id):
                failed.append(attr)
        if failed:
            scenario.conn.rollback()
            scenario.rollback_journal_since(pre_max)
            return False, (f"el link {link_id!r} no existe en la red del "
                           f"journal (atributos: {', '.join(failed)})")
        scenario.conn.commit()
        return True, ""
    except Exception as exc:  # noqa: BLE001 - journal a medias: revertir
        try:
            scenario.rollback_journal_since(pre_max)
        except Exception:  # noqa: BLE001 - la limpieza no oculta el error real
            pass
        return False, str(exc)
    finally:
        scenario.close()
