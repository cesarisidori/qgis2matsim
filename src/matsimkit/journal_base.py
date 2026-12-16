"""Piezas compartidas del journal de matsimkit: constantes, helpers y stash.

Las usan los tres mixins parciales (`journal_ops`, `journal_replay` y
`journal_tables`); la fachada pública sigue en `matsimkit.journal`. Sin
qgis/PyQt y sin importar `matsimkit.session` (evita ciclos).
"""

from __future__ import annotations

import math
import sqlite3

from . import storage
from .io.xmlmini import MNode


# entity_type del journal → formato del doc (replay)
_JOURNAL_FORMATS = {
    "link": "network", "node": "network", "person": "population",
    "facility": "facilities", "transitLine": "transitSchedule",
}


#: Columnas mk_* de altas cuyo atributo XML cambia de nombre.
_CREATE_ATTR_MAP = {"from_id": "from", "to_id": "to", "link_id": "linkId"}


def _existing_gpkg_state(path: str) -> tuple[int, int]:
    """(filas de mk_journal, filas de mk_findings) de un GPKG existente.

    Devuelve (0, 0) si el archivo no es SQLite o no tiene esas tablas: en ese
    caso la protección sigue aplicando (política conservadora), solo cambia el
    mensaje de error.
    """
    try:
        conn = sqlite3.connect(path)
    except sqlite3.Error:
        return 0, 0
    try:
        counts = []
        for table in ("mk_journal", "mk_findings"):
            try:
                counts.append(int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]))
            except sqlite3.Error:
                counts.append(0)
        return counts[0], counts[1]
    finally:
        conn.close()


def _journal_has_person_edits(journal: str | None) -> bool:
    """¿El journal trae ediciones de persona? (requieren los nodos del árbol).

    Un journal inexistente/ilegible o sin `mk_journal` devuelve False: el error
    real (si lo hay) lo reporta el replay posterior con su mensaje habitual.
    """
    if not journal:
        return False
    conn = storage.open_gpkg(journal)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM mk_journal WHERE entity_type = 'person'").fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# --------------------------------------------------------------- helpers

def _float_ok(value) -> bool:
    """¿El valor de una columna numérica opcional parsea a float?

    ``None`` cuenta como ausente (la columna es opcional); una cadena vacía o
    no numérica NO vale (``float("")``/``float("mucho")`` levantan).
    """
    if value is None:
        return True
    try:
        float(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _finite_number(value) -> float | None:
    """Número finito desde texto/número; ``None`` si ausente o inválido."""
    if value is None or value == "":
        return None
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _numeric_text(value, parsed: float) -> str:
    """Texto de una coordenada nueva conservando el estilo del caller.

    Se prefiere el texto original cuando representa el MISMO número (``300.0``
    sigue siendo ``300.0`` aunque llegue como float de QGIS); así un
    movimiento que no cambia una coordenada no reescribe su formato y el diff
    queda mínimo. Un valor no textual (float puro) cae a ``str(parsed)``.
    """
    text = str(value).strip()
    try:
        if math.isfinite(float(text)) and float(text) == parsed:
            return text
    except (TypeError, ValueError):
        pass
    return str(parsed)


def _length_text(value: float) -> str:
    """Longitud calculada en texto estable (enteros sin ``.0``)."""
    value = float(value)
    if value.is_integer():
        return str(int(value))
    return repr(value)


def _next_numeric_id(values) -> str:
    """Siguiente id numérico libre (mismo patrón que el plugin: ``1``, ``2``…).

    Los ids no numéricos (``l1``) se ignoran; sin ids numéricos devuelve
    ``"1"``. Es la versión de núcleo de `edit_logic.next_numeric_id`, que
    journal.py no puede importar (plugin → núcleo).
    """
    numbers = []
    for value in values:
        try:
            numbers.append(int(str(value)))
        except (TypeError, ValueError):
            continue
    return str(max(numbers) + 1 if numbers else 1)


def _append_entity(container: MNode, tag: str, xml_attrs: dict[str, str]) -> MNode:
    """Agrega un elemento nuevo al contenedor copiando la sangría del último hijo.

    El export re-serializa el árbol: sin tail, la entidad nueva quedaría
    pegada al elemento anterior y ensuciaría el diff del XML.
    """
    node = MNode(tag, xml_attrs)
    for child in reversed(container.children):
        if child.tail:
            node.tail = child.tail
            break
    container.children.append(node)
    return node


def _ordered_attrs(base: dict[str, str], values: dict[str, str]) -> dict[str, str]:
    """Attrs con el ORDEN de ``base`` y los VALORES de ``values``.

    El journal serializa con ``sort_keys``, así que recrear un ``<link>``
    borrado desde el dict del journal emitiría los atributos en orden
    alfabético y el undo dejaría de ser byte-idéntico al XML original. Aquí el
    orden lo aporta el nodo que se guardó al borrarlo y del journal solo se
    toman los valores; las claves que no estaban en ``base`` se añaden al
    final (altas con atributos extra).
    """
    ordered = {key: values[key] for key in base if key in values}
    ordered.update({key: value for key, value in values.items()
                    if key not in ordered})
    return ordered


def _restore_entity(stash, etype: str, xml_attrs: dict[str, str]) -> MNode:
    """Nodo recreado en la posición/attrs guardados por un borrado.

    ``stash`` viene de `Scenario._removed_entities`:
    ``(contenedor, índice, MNode original)``. Se reinserta el mismo ``<link>``/
    ``<node>`` donde estaba (con su ``tail``/``children``) y solo se cambian
    los valores de sus atributos: recrearlo al final con los attrs ordenados
    del journal rompería tanto el orden del XML como la identidad byte a byte
    tras undo. Un ``índice`` fuera de rango (se borraron otros hermanos) cae
    al final del contenedor.
    """
    container, index, old = stash
    node = MNode(etype, _ordered_attrs(dict(old.attrs), xml_attrs),
                 text=old.text, tail=old.tail)
    node.children = list(old.children)
    container.children.insert(min(index, len(container.children)), node)
    return node


def _find_param(module, name: str):
    for p in module.find_all("param"):
        if p.get("name") == name:
            return p
    return None


class _null_ctx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
