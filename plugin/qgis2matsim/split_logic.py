"""Lógica pura del corte de un link en un punto (F5.4).

Sin widgets Qt: solo `qgis.core` (geometría) y el núcleo `matsimkit`. El
handler de `mainPlugin` se queda con el diálogo y la barra de mensajes; aquí
se decide QUÉ cortar y con qué parámetros, de modo que los tests puedan
ejercitar la proyección, el reparto de longitudes y los ids generados sin
canvas.

Reglas del corte (acordadas en BACKLOG F5.4):
- El punto del clic se PROYECTA sobre la geometría del link; el nodo nuevo
  se crea en el punto proyectado, no en el clic crudo (un clic a 5 m del
  trazado no debe mover la intersección).
- Las longitudes se reparten en proporción a la longitud DECLARADA del link
  (`length` del XML), no a la geométrica: MATSim simula sobre la declarada y
  el atasco/velocidad de las mitades debe sumar la original.
- Si el corte cae a ≤ 1 m de un nodo existente se REUSA ese nodo
  (`create_node=False`): cortar pegado a un extremo o a una intersección ya
  modelada no debe crear un nodo gemelo a centímetros.
"""
from __future__ import annotations

from qgis.core import QgsFeatureRequest, QgsGeometry, QgsPointXY, QgsRectangle

from .edit_logic import next_numeric_id

#: Píxeles de radio con los que el handler busca el link bajo el clic.
CLICK_TOLERANCE_PIXELS = 12.0


def _search_rect(point: QgsPointXY, tolerance: float) -> QgsRectangle:
    """Cuadrado de ``tolerance`` alrededor del punto (unidades de la capa)."""
    return QgsRectangle(point.x() - tolerance, point.y() - tolerance,
                        point.x() + tolerance, point.y() + tolerance)


def nearest_link(links_layer, point: QgsPointXY, tolerance: float):
    """Link más cercano a ``point`` dentro de ``tolerance`` → ``(fid, feature)``.

    ``None`` si ningún trazado cae dentro del radio. El ``setFilterRect``
    delega la preselección en el ÍNDICE ESPACIAL que el proveedor mantiene
    (``QgsSpatialIndex`` en memoria/OGR): un clic toca solo los links cuyo
    bbox cae en el cuadrado, no los N de la capa. La distancia exacta a la
    GEOMETRÍA decide el ganador, así que el resultado es idéntico al barrido
    lineal; los empates se rompen por fid ascendente (el orden del barrido).
    """
    if tolerance < 0:
        return None
    point_geom = QgsGeometry.fromPointXY(point)
    request = QgsFeatureRequest().setFilterRect(_search_rect(point, tolerance))
    best = None
    best_key = None
    for feature in links_layer.getFeatures(request):
        geom = feature.geometry()
        if geom is None or geom.isEmpty():
            continue
        distance = point_geom.distance(geom)
        if distance <= tolerance:
            key = (distance, feature.id())
            if best_key is None or key < best_key:
                best, best_key = feature, key
    return None if best is None else (best.id(), best)


def _declared_length(feature) -> float | None:
    """``length`` declarada del link como float positivo, o ``None``."""
    try:
        value = feature["length"]
    except (KeyError, IndexError):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and number == number else None


def _ids(layer, field: str = "id") -> list[str]:
    """Ids no vacíos de la capa (para `next_numeric_id`)."""
    values: list[str] = []
    for feature in layer.getFeatures():
        value = feature[field]
        if value is None:
            continue
        if hasattr(value, "isNull") and value.isNull():
            continue
        text = str(value).strip()
        if text:
            values.append(text)
    return values


def _nearest_node_id(nodes_layer, point: QgsPointXY, tolerance: float) -> str | None:
    """Id del nodo a ≤ ``tolerance`` de ``point``, o ``None``.

    Misma tolerancia de 1 m que usa el autollenado de extremos
    (`layers._meter_tolerance`): si el corte cae sobre un nodo ya modelado se
    reusa en vez de crear un gemelo. El ``setFilterRect`` usa el índice
    espacial del proveedor (no se recorre la capa entera) y la distancia
    exacta + fid ascendente conservan el resultado del barrido lineal.
    """
    if tolerance < 0:
        return None
    point_geom = QgsGeometry.fromPointXY(point)
    request = QgsFeatureRequest().setFilterRect(_search_rect(point, tolerance))
    best = None
    best_key = None
    for feature in nodes_layer.getFeatures(request):
        geom = feature.geometry()
        if geom is None or geom.isEmpty():
            continue
        distance = point_geom.distance(geom)
        if distance <= tolerance:
            key = (distance, feature.id())
            if best_key is None or key < best_key:
                best, best_key = feature, key
    return None if best is None else str(best["id"])


def split_plan(links_layer, nodes_layer, link_feature,
               point: QgsPointXY) -> dict | None:
    """Plan del corte para el link bajo ``point`` (``None`` si no es viable).

    Devuelve un dict con ``link_id``, ``from_id``/``to_id``, ``length``
    declarada, ``t`` (0..1 sobre la geometría), el punto proyectado ``x``/``y``,
    ``length_first``/``length_second`` (redondeadas a 2 decimales), los ids
    ``node_id``/``second_id`` (siguiente consecutivo libre) y ``create_node``.

    Un corte degenerado (``t`` exactamente 0 o 1) NO devuelve ``None``: trae
    ``reason`` para que el handler avise y decida (el plan permite explicar por
    qué no se puede cortar en un extremo). ``None`` queda para geometría
    inválida o link sin ``length`` declarada usable.
    """
    geom = link_feature.geometry()
    if geom is None or geom.isEmpty():
        return None
    geom_length = geom.length()
    if geom_length <= 0:
        return None
    along = geom.lineLocatePoint(QgsGeometry.fromPointXY(point))
    if along < 0:  # lineLocatePoint devuelve -1 en error
        return None
    along = min(max(along, 0.0), geom_length)
    t = along / geom_length
    projected = geom.interpolate(along)
    if projected is None or projected.isEmpty():
        return None
    cut = projected.asPoint()
    declared = _declared_length(link_feature)
    if declared is None:
        return None
    first = round(declared * t, 2)
    second = round(declared - first, 2)

    try:
        link_id = str(link_feature["id"])
        from_id = str(link_feature["from_id"])
        to_id = str(link_feature["to_id"])
    except (KeyError, IndexError):
        return None

    plan = {
        "link_id": link_id,
        "from_id": from_id,
        "to_id": to_id,
        "length": declared,
        "t": t,
        "x": cut.x(),
        "y": cut.y(),
        "length_first": first,
        "length_second": second,
        "node_id": next_numeric_id(_ids(nodes_layer)),
        "second_id": next_numeric_id(_ids(links_layer)),
        "create_node": True,
        "reason": None,
    }
    if t <= 0.0 or t >= 1.0:
        plan["reason"] = (
            "El punto cae en un extremo del link: no hay nada que dividir. "
            "Pulsa sobre un punto INTERIOR del trazado.")
        return plan
    if first <= 0 or second <= 0:
        plan["reason"] = (
            "El corte produce una mitad con longitud 0 (el link declara "
            f"{declared:g}): elige un punto más alejado del extremo.")
        return plan

    from .layers import _meter_tolerance

    reused = _nearest_node_id(nodes_layer, cut, _meter_tolerance(nodes_layer))
    if reused is not None:
        if reused in (from_id, to_id):
            # Reusar un EXTREMO produciría una mitad de longitud 0 o un
            # self-loop (from==to); el corte no tiene sentido ahí. El handler
            # no lo aplica (reason), así que el plan NO reusa el nodo.
            plan["reason"] = (
                f"El punto cae sobre el nodo extremo '{reused}' del link: no "
                "hay nada que dividir (el corte produciría un self-loop). "
                "Pulsa sobre un punto INTERIOR del trazado.")
            return plan
        plan["node_id"] = reused
        plan["create_node"] = False
    return plan


def count_referencing_facilities(gpkg: str, link_id: str) -> int:
    """Facilities del GPKG de sesión enlazadas a ``link_id`` (0 si no hay).

    El corte conserva el id en la mitad-1, así que esas facilities siguen
    apuntando a un link VÁLIDO (la mitad que arranca en el extremo original);
    el handler lo informa para que el usuario no crea que el corte las rompe.
    """
    import sqlite3

    try:
        conn = sqlite3.connect(gpkg)
    except sqlite3.Error:
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM mk_facility_links WHERE link_id = ?",
            (str(link_id),)).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def format_split_summary(plan: dict, facility_count: int = 0) -> str:
    """Resumen legible del corte para el `QMessageBox` de confirmación."""
    node = plan["node_id"]
    lines = [
        f"Dividir el link '{plan['link_id']}' "
        f"({plan['from_id']}→{plan['to_id']}, "
        f"length declarada {plan['length']:g}):",
        f"  • mitad 1: '{plan['link_id']}' (conserva el id) "
        f"{plan['from_id']}→{node} — length {plan['length_first']:g}",
        f"  • mitad 2: '{plan['second_id']}' "
        f"{node}→{plan['to_id']} — length {plan['length_second']:g}",
    ]
    if plan.get("create_node", True):
        lines.append(f"  • nodo '{node}' NUEVO en "
                     f"({plan['x']:.2f}, {plan['y']:.2f})")
    else:
        lines.append(f"  • nodo '{node}' EXISTENTE reutilizado "
                     f"(corte en ({plan['x']:.2f}, {plan['y']:.2f}), "
                     "pegado al nodo)")
    if facility_count:
        lines.append(
            f"{facility_count} facility(ies) referencian este link; siguen "
            "apuntando a la mitad que conserva el id.")
    lines.append("¿Aplicar el corte?")
    return "\n".join(lines)


def apply_split(gpkg: str, plan: dict) -> dict:
    """Aplica el plan en el GPKG de sesión de forma ATÓMICA.

    Abre `Scenario.edit_session` (solo parsea la red), ejecuta
    `Scenario.split_link`, reescribe ``mk_links`` y ``mk_nodes`` desde el árbol
    y confirma. El journal y el árbol quedan EXACTAMENTE como antes del intento
    si algo falla después de journalizar: se captura el ``max(gid)`` previo, y
    ante un fallo de sync/commit se hace rollback SQLite (descarta las tablas a
    medias) + `Scenario.rollback_journal_since` (revierte las entradas nuevas y
    las borra). Sin esto un reintento encontraría el link ya borrado y
    destruiría una de las mitades.

    Devuelve el dict de `split_link` más ``ignored`` (entradas del journal que
    el replay de la sesión no pudo reaplicar; el handler avisa con ellas). Un
    plan inválido propaga su ``ValueError`` sin haber escrito nada.
    """
    from matsimkit import Scenario

    sc = Scenario.edit_session(gpkg)
    try:
        pre_max = sc.conn.execute(
            "SELECT COALESCE(MAX(gid), 0) FROM mk_journal").fetchone()[0]
        result = sc.split_link(
            plan["link_id"], plan["node_id"], plan["x"], plan["y"],
            plan["second_id"], plan["length_first"], plan["length_second"],
            create_node=bool(plan.get("create_node", True)))
        try:
            sc.sync_links_table()
            sc.sync_nodes_table()
            sc.conn.commit()
        except Exception as exc:
            # El split YA está journalizado y aplicado al árbol: deshacerlo es
            # obligatorio para que el GPKG no quede en un estado irrecuperable.
            sc.conn.rollback()
            sc.rollback_journal_since(pre_max)
            raise ValueError(
                "el corte no se aplicó: falló la sincronización del GPKG "
                f"({exc}). El journal y el árbol quedaron como antes del "
                "intento; corrige la causa y vuelve a intentarlo.") from exc
        result["ignored"] = list((sc.journal_report or {}).get("ignored") or [])
        return result
    finally:
        sc.close()
