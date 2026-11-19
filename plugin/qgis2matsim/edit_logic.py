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
