"""Lógica pura del registro de ediciones de red (F5.2), sin Qt ni QGIS.

El flujo de «Registrar ediciones de red»: el usuario edita la capa «MATSim
links» (`mk_links` del GPKG de sesión), el plugin lee los cambios SIN
CONFIRMAR del buffer de edición de QGIS y los convierte en entradas del
journal de matsimkit (`Scenario.edit_session` + `edit_attr`). El XML de
export aplica el journal; la tabla `mk_links` se sincroniza al confirmar la
capa.

Solo se registran los atributos de escenario que existen como columna
(`capacity`, `freespeed`, `length`, `permlanes`, `modes`): la topología
(`id`, `from_id`, `to_id`) y la proyección (`geom`, `attrs_json`) se
rechazan con motivo accionable.
"""

from __future__ import annotations

#: Atributos del <link> que la tabla mk_links expone y el journal acepta.
EDITABLE_LINK_ATTRS = ("capacity", "freespeed", "length", "permlanes", "modes")

#: Valores por defecto de los campos de «MATSim links» al crear un link
#: dibujándolo (0.9.1): el usuario dibuja, el formulario trae lo demás.
#: El texto es la EXPRESIÓN QGIS del default: los literales van entre
#: comillas (``'car'``); sin comillas se interpretaría como campo.
LINK_DEFAULTS: dict[str, str] = {
    "modes": "'car'",
    "capacity": "3600",
    "freespeed": "13.89",
    "permlanes": "1",
}

#: Valores por defecto de los campos de «MATSim nodes» al dibujar (0.9.4):
#: x/y salen de la GEOMETRÍA del punto dibujado — sin esto el alta del nodo
#: rechazaba «x='NULL' no es un número». Expresiones QGIS `$x`/`$y`.
NODE_DEFAULTS: dict[str, str] = {"x": "$x", "y": "$y"}
#: Campos obligatorios por tabla del GPKG de sesión (0.9.1): un feature con
#: alguno de estos en NULL no es un nodo/link MATSim válido.
MANDATORY_FIELDS: dict[str, tuple[str, ...]] = {
    "mk_nodes": ("id",),
    "mk_links": ("id", "from_id", "to_id"),
    "mk_facilities": ("id",),
}

def parse_numeric_id(value) -> int | None:
    """Id tipo string numérico de MATSim → entero, o ``None``."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def next_numeric_id(values) -> str:
    """Siguiente id consecutivo libre a partir de los ids existentes.

    Solo cuentan los ids puramente numéricos (``"12"``); los ids con texto
    (``"l1"``) se ignoran. Sin ids numéricos devuelve ``"1"``.
    """
    numbers = [n for n in (parse_numeric_id(v) for v in values)
               if n is not None]
    return str(max(numbers) + 1 if numbers else 1)


def table_of(values: dict) -> str:
    """Tabla asociada a un dict de campos (para `mandatory_nulls`).

    Las tablas comparten el campo ``id``; ``from_id``/``to_id`` delatan
    ``mk_links``; el resto se asume ``mk_nodes``.
    """
    if "from_id" in values or "to_id" in values:
        return "mk_links"
    # mk_nodes/mk_facilities/mk_stops comparten los mismos obligatorios ("id"):
    # el default alcanza.
    return "mk_nodes"


def mandatory_nulls(values: dict) -> list[str]:
    """Campos obligatorios con valor NULL/vacío en un dict ``{campo: valor}``."""
    return [field for field in MANDATORY_FIELDS.get(table_of(values), ())
            if values.get(field) is None or str(values.get(field)).strip() == ""]


def format_commit_blockers(blockers: list[dict]) -> str:
    """Resumen legible de filas con obligatorios NULL para la barra de avisos."""
    if not blockers:
        return ""
    parts = []
    for item in blockers[:5]:
        parts.append(f"fid {item['fid']}: {', '.join(item['fields'])}")
    if len(blockers) > 5:
        parts.append(f"…y {len(blockers) - 5} más")
    return "; ".join(parts)

#: Campos de la tabla que jamás se registran, con el motivo que ve el usuario.
_REJECT_REASONS = {
    "id": "el id del link es la identidad del journal: renombrar en sitio no "
          "está soportado",
    "from_id": "la topología (from/to) no es editable desde la tabla",
    "to_id": "la topología (from/to) no es editable desde la tabla",
}

#: Campos de proyección de la capa: ni escenario ni journal.
_PROJECTION_FIELDS = ("attrs_json", "geom", "fid")


def attr_text(value) -> str:
    """Valor QGIS → texto de atributo XML.

    Los dobles enteros (``3000.0``) se escriben ``"3000"``: QGIS guarda la
    columna como double y el XML original de MATSim usa enteros; sin esta
    normalización un ``capacity="3600"`` editado reaparecería como
    ``"3000.0"`` y ensuciaría el diff R2. Un double con decimales conserva
    su texto (``str(12.5)`` → ``"12.5"``). ``None`` (campo vaciado) pasa a
    cadena vacía y las reglas NET lo reportarán si no es válido.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return str(value).strip()


#: Columnas de altas de «MATSim links» que viajan al journal (sin ``id``, que
#: va en ``link_id``; el orden fija el orden de los atributos XML del <link>).
LINK_CREATE_COLUMNS = ("from_id", "to_id", "length", "freespeed",
                       "capacity", "permlanes", "modes")

#: Columnas de altas de «MATSim nodes» (el orden fija el orden del <node>).
NODE_CREATE_COLUMNS = ("x", "y")

#: Columnas de altas que DEBEN parsear a número cuando vienen (vacío = ausente
#: en el link, obligatorio en el nodo/facility).
_LINK_CREATE_NUMERIC = ("length", "freespeed", "capacity", "permlanes")
_NODE_CREATE_NUMERIC = ("x", "y")
_FACILITY_CREATE_COLUMNS = ("x", "y", "link_id")
_FACILITY_CREATE_NUMERIC = ("x", "y")

#: Único campo EDITABLE de una facility existente por ahora: el link
#: referenciado (la columna ``link_id`` viaja al XML como ``linkId``).
EDITABLE_FACILITY_ATTRS = ("link_id",)


def session_table(source: str) -> str | None:
    """Tabla de sesión de una capa OGR desde su URI, o ``None``."""
    for table in ("mk_links", "mk_nodes", "mk_facilities"):
        if f"layername={table}" in (source or ""):
            return table
    return None


def _create_rows(added: dict, ids: dict, id_key: str, columns: tuple[str, ...],
                 numeric: tuple[str, ...], kind: str) -> tuple[list[dict], list[dict]]:
    """Altas comunes de link/nodo: filas del buffer → entradas y rechazos.

    La fila se rechaza COMPLETA si trae algún campo inválido (todos sus
    motivos van al rechazo): nada se journaliza a medias ni se descarta en
    silencio.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, attrs in added.items():
        raw_id = ids.get(fid)
        entity_id = attr_text(raw_id) if raw_id is not None else ""
        row_rejects: list[dict] = []
        if not entity_id:
            row_rejects.append({"fid": fid, "field": "id",
                                "reason": f"alta de {kind} sin id: rellena el "
                                          "campo id (o deja que el autollenado "
                                          "complete) y reintenta"})
        values: dict[str, str] = {}
        for field in columns:
            text = attr_text(attrs.get(field))
            if field in ("from_id", "to_id") and not text:
                row_rejects.append({"fid": fid, "field": field,
                                    "reason": f"alta sin {field}: el link debe "
                                              "conectar nodos que existan en "
                                              "la red"})
                continue
            if field in numeric:
                if not text:
                    if kind in ("node", "facility"):
                        row_rejects.append(
                            {"fid": fid, "field": field,
                             "reason": f"alta sin {field}: una {kind} "
                                       "necesita coordenadas"})
                    continue
                try:
                    float(text)
                except ValueError:
                    row_rejects.append({"fid": fid, "field": field,
                                        "reason": f"{field}='{text}' no es un "
                                                  "número"})
                    continue
            elif not text:
                continue  # opcional (modes): el add_* del core lo omite
            values[field] = text
        if row_rejects:
            rejected.extend(row_rejects)
            continue
        entries.append({"fid": fid, id_key: entity_id, "attrs": values})
    return entries, rejected


def link_create_rows(added: dict, link_ids: dict) -> tuple[list[dict], list[dict]]:
    """Features AÑADIDOS a «MATSim links» → altas del journal y rechazos.

    Args:
        added: ``{fid: {campo: valor_qgis}}`` tal cual
            ``QgsVectorLayerEditBuffer.addedFeatures()`` con los índices ya
            resueltos a nombres de campo (los attrs están en el PROPIO
            feature del buffer: los fids negativos no existen en el provider).
        link_ids: ``{fid: id}`` (el campo ``id`` del feature del buffer; el
            autoid ya lo llenó).

    Returns:
        ``(entradas, rechazos)``: las entradas son ``{"fid", "link_id",
        "attrs"}`` (attrs = columnas mk_links excepto id, texto XML) listas
        para `Scenario.add_link`; los rechazos son ``{"fid", "field",
        "reason"}`` y JAMÁS se descartan en silencio.
    """
    return _create_rows(added, link_ids, "link_id", LINK_CREATE_COLUMNS,
                        _LINK_CREATE_NUMERIC, "link")


def node_create_rows(added: dict, node_ids: dict) -> tuple[list[dict], list[dict]]:
    """Features AÑADIDOS a «MATSim nodes» → altas del journal y rechazos.

    Args:
        added: ``{fid: {campo: valor_qgis}}`` tal cual
            ``QgsVectorLayerEditBuffer.addedFeatures()``.
        node_ids: ``{fid: id}`` (el campo ``id`` del feature del buffer).

    Returns:
        ``(entradas, rechazos)``: las entradas son ``{"fid", "node_id",
        "attrs"}`` (attrs = ``x``/``y``, texto XML) listas para
        `Scenario.add_node`; los rechazos son ``{"fid", "field", "reason"}``
        y JAMÁS se descartan en silencio.
    """
    return _create_rows(added, node_ids, "node_id", NODE_CREATE_COLUMNS,
                        _NODE_CREATE_NUMERIC, "node")
def facility_create_rows(added: dict, facility_ids: dict) -> tuple[list[dict], list[dict]]:
    """Features AÑADIDOS a «MATSim facilities» → altas del journal (F5.2).

    Args:
        added: ``{fid: {campo: valor_qgis}}`` del buffer de edición.
        facility_ids: ``{fid: id}`` (campo ``id`` del feature del buffer).

    Returns:
        ``(entradas, rechazos)``: entradas ``{"fid", "facility_id", "attrs"}``
        (attrs = ``x``/``y``, texto XML) listas para `Scenario.add_facility`;
        rechazos ``{"fid", "field", "reason"}``, nunca descartados en silencio.
    """
    return _create_rows(added, facility_ids, "facility_id",
                        _FACILITY_CREATE_COLUMNS, _FACILITY_CREATE_NUMERIC,
                        "facility")


def facility_edit_rows(changed: dict, facility_ids: dict) -> tuple[list[dict], list[dict]]:
    """Cambios del buffer de facilities → entradas del journal (F5.2).

    Por ahora solo el ``link_id`` (el ``linkId`` referenciado del XML) es
    editable en una facility existente; los demás campos se rechazan con
    motivo (los x/y viajan como MOVIMIENTO, no acá).

    Args:
        changed: ``{fid: {campo: valor_qgis}}`` del buffer de edición.
        facility_ids: ``{fid: facility_id}`` confirmado del provider.

    Returns:
        ``(entradas, rechazos)``: entradas ``{"fid", "facility_id", "attr",
        "value"}`` listas para `Scenario.edit_attr("facilities", ...)`.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, attrs in changed.items():
        facility_id = facility_ids.get(fid)
        for field, value in attrs.items():
            if field in ("x", "y"):
                # los movimientos los maneja el caller (no son ediciones)
                continue
            if field == "link_id":
                if facility_id is None:
                    rejected.append({"fid": fid, "field": field,
                                     "reason": "no se pudo leer el id de la "
                                               "facility"})
                    continue
                entries.append({"fid": fid, "facility_id": str(facility_id),
                                "attr": "linkId", "value": attr_text(value)})
                continue
            if field in _PROJECTION_FIELDS:
                reason = "campo de proyección de la capa, no del escenario"
            else:
                reason = ("los x/y de una facility viajan como MOVIMIENTO, "
                          "no como edición"
                          if field in ("x", "y")
                          else f"campo no editable por ahora: {field!r}")
            rejected.append({"fid": fid, "field": field, "reason": reason})
    return entries, rejected


def link_edit_rows(changed: dict, link_ids: dict) -> tuple[list[dict], list[dict]]:
    """Cambios del buffer de QGIS → entradas del journal y rechazos.

    Args:
        changed: ``{fid: {campo: valor_qgis}}`` tal cual
            ``QgsVectorLayerEditBuffer.changedAttributeValues()`` con los
            índices ya resueltos a nombres de campo.
        link_ids: ``{fid: link_id}`` de la capa (campo ``id``).

    Returns:
        ``(entradas, rechazos)``: las entradas son
        ``{"fid", "link_id", "attr", "value"}`` listas para
        `Scenario.edit_attr`; los rechazos son
        ``{"fid", "field", "reason"}`` y JAMÁS se descartan en silencio.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, attrs in changed.items():
        link_id = link_ids.get(fid)
        for field, value in attrs.items():
            reason = _REJECT_REASONS.get(field)
            if reason is None and field not in EDITABLE_LINK_ATTRS:
                reason = ("campo de proyección de la capa, no del escenario"
                          if field in _PROJECTION_FIELDS
                          else f"campo desconocido para el journal: {field!r}")
            if reason is not None:
                rejected.append({"fid": fid, "field": field, "reason": reason})
                continue
            if link_id is None:
                rejected.append({"fid": fid, "field": field,
                                 "reason": "no se pudo leer el id del link"})
                continue
            entries.append({"fid": fid, "link_id": str(link_id),
                            "attr": field, "value": attr_text(value)})

    return entries, rejected

def format_rejections(rejected: list[dict]) -> str:
    """Rechazos en una sola frase legible (vacía si no hay)."""
    if not rejected:
        return ""
    seen = []
    for item in rejected:
        text = f"{item['field']}: {item['reason']}"
        if text not in seen:
            seen.append(text)
    return "; ".join(seen)


def link_delete_rows(deleted_ids: dict) -> tuple[list[dict], list[dict]]:
    """Bajas del buffer de QGIS → entradas del journal y rechazos.

    Args:
        deleted_ids: ``{fid: link_id}`` de features borrados (ids del provider).

    Returns:
        ``(entradas, rechazos)``: las entradas son
        ``{"fid", "link_id"}`` listas para `Scenario.delete_link`;
        los rechazos son ``{"fid", "field", "reason"}``.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, link_id in deleted_ids.items():
        if link_id is None:
            rejected.append({"fid": fid, "field": "id",
                             "reason": "no se pudo leer el id del link borrado"})
            continue
        entries.append({"fid": fid, "link_id": str(link_id)})
    return entries, rejected


def facility_delete_rows(deleted_ids: dict) -> tuple[list[dict], list[dict]]:
    """Bajas del buffer de QGIS → entradas del journal (facilities, F5.2).

    Returns:
        ``(entradas, rechazos)``: entradas ``{"fid", "facility_id"}`` listas
        para `Scenario.delete_facility`; rechazos ``{"fid", "field",
        "reason"}``.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, facility_id in deleted_ids.items():
        if facility_id is None:
            rejected.append({"fid": fid, "field": "id",
                             "reason": "no se pudo leer el id de la "
                                       "facility borrada"})
            continue
        entries.append({"fid": fid, "facility_id": str(facility_id)})
    return entries, rejected


def node_delete_rows(deleted_ids: dict) -> tuple[list[dict], list[dict]]:
    """Bajas del buffer de QGIS → entradas del journal y rechazos (nodos).

    Args:
        deleted_ids: ``{fid: node_id}`` de features borrados (ids del provider).

    Returns:
        ``(entradas, rechazos)``: las entradas son
        ``{"fid", "node_id"}`` listas para `Scenario.delete_node`;
        los rechazos son ``{"fid", "field", "reason"}``.
    """
    entries: list[dict] = []
    rejected: list[dict] = []
    for fid, node_id in deleted_ids.items():
        if node_id is None:
            rejected.append({"fid": fid, "field": "id",
                             "reason": "no se pudo leer el id del nodo borrado"})
            continue
        entries.append({"fid": fid, "node_id": str(node_id)})
    return entries, rejected


def format_undo_result(result: dict) -> str:
    """Resumen de `undo_group`/`redo_group` para la barra de mensajes.

    Acepta cualquiera de los dos resultados: usa ``reverted`` si está y si no
    ``reapplied``; los skips se listan con su motivo (nunca en silencio).
    """
    n = result.get("reverted", result.get("reapplied", 0))
    skips = result.get("skipped", [])
    text = f"{n} cambio(s)"
    if skips:
        reasons = "; ".join(sorted({str(s.get("reason", "")) for s in skips}))
        text += f"; {len(skips)} salto(s): {reasons}"
    return text


def next_id_expression(layer_ref: str) -> str:
    """Expresión QGIS del default del campo ``id``: siguiente número libre.

    ``coalesce`` cubre la capa vacía y las capas con solo ids de texto
    (``'l1'``): el máximo numérico no existe y el default es ``'1'``. El
    usuario puede editar el valor que la forma trae precargado; si lo deja,
    gana el consecutivo. Los ids que se van agregando (sin confirmar) ya
    entran al cálculo: ``getFeatures`` del buffer los incluye.

    ``to_string`` es OBLIGATORIO: ``aggregate('max', …)`` devuelve double en
    QGIS (QgsAggregateCalculator trabaja en doubles) y ``24.0 + 1`` caería
    en el campo String como ``'25.0'`` — un id MATSim inválido.
    """
    return ("coalesce(to_string(aggregate("
            f"'{layer_ref}', 'max', to_int(\"id\")) + 1), '1')")


def endpoint_node_expression(node_ref: str, endpoint: str,
                             tolerance: float) -> str:
    """Expresión QGIS del default de ``from_id``/``to_id`` de un link dibujado.

    Id del nodo más cercano al punto inicial (``start_point``) o final
    (``end_point``) de la geometría que se acaba de dibujar, dentro de
    ``tolerance`` (en unidades de la capa, metros por defecto). Sin nodo
    cerca devuelve NULL: el usuario lo escribe a mano (con snapping el
    extremo coincide con el nodo y la detección es exacta).
    """
    if endpoint not in ("start_point", "end_point"):
        raise ValueError(f"endpoint inválido: {endpoint}")
    return (f"aggregate('{node_ref}', 'min', \"id\", "
            f"filter:=distance($geometry, {endpoint}(geometry(@parent))) "
            f"<= {tolerance:.10g})")


def layer_gpkg_path(source: str) -> str | None:
    """Ruta del GeoPackage desde la URI de una capa OGR, o ``None``.

    ``C:/dir/x.gpkg|layername=mk_links`` → ``C:/dir/x.gpkg``. Una fuente sin
    ``.gpkg`` (shapefile, memory, wms) devuelve ``None``: la acción solo
    registra sobre capas del GPKG de sesión.
    """
    if not source:
        return None
    path = source.split("|", 1)[0].strip()
    if not path.lower().endswith(".gpkg"):
        return None
    return path
