"""Motor de journal de matsimkit: composición de mixins y re-exports.

La lógica está partida en tres mixins parciales que este módulo compone en
`JournalMixin` (`Scenario` lo hereda, así que su API pública no cambia; la
fachada de sesión sigue en `matsimkit.session`):

- `journal_ops`: operaciones de edición (atributos, altas, bajas, cortes,
  movimiento de nodos, vía bidireccional, inversión de sentido y recableo
  de extremos);
- `journal_replay`: replay del journal, undo/redo, reversiones y rollback de
  un intento fallido;
- `journal_tables`: reescritura de ``mk_links``/``mk_nodes`` tras undo/redo.

Las piezas compartidas (constantes, helpers de stash/restauración y las
consultas del GPKG existente) viven en `journal_base` y se re-exportan aquí
para no romper los imports de `matsimkit.session`.

Contrato del mixin: el huésped (`Scenario`) aporta

- ``docs``: ``format → TypedDoc/RawDoc`` ya cargados;
- ``conn``: conexión al GPKG de sesión (``None`` = sesión sin journal);
- ``meta``: `ScenarioMeta` (CRS y confirmación, para las capas espaciales);
- ``_removed_entities``: stash de bajas (``(entity_type, entity_id)`` →
  ``(contenedor, índice, MNode)``) que permite recrear la entidad en su
  posición y orden de atributos originales;
- ``journal_report``: informe del último replay.

Ningún módulo del split importa `matsimkit.session` (evita ciclos) ni depende
de QGIS/PyQt: solo de los tipos compartidos de `io.xmlmini`/`model` y de
`storage`.

Alcance: este journal cubre la RED (link/node: altas, bajas, cortes,
movimientos) y las ediciones de atributo de las demás entidades. Las
líneas/rutas/salidas de transporte NUEVAS no se journalizan (no son
undoables): el editor del plugin las escribe en
``mk_transit_lines``/``mk_transit_routes``/``mk_departures`` y
`matsimkit.session.Scenario.export` las fusiona en el ``transitSchedule`` al
exportar. Los changesets guardan el snapshot de este journal de red; el
transporte sigue su propia tabla.
"""
from __future__ import annotations

from .journal_base import (
    _CREATE_ATTR_MAP,
    _JOURNAL_FORMATS,
    _append_entity,
    _existing_gpkg_state,
    _finite_number,
    _find_param,
    _float_ok,
    _journal_has_person_edits,
    _length_text,
    _next_numeric_id,
    _null_ctx,
    _numeric_text,
    _ordered_attrs,
    _restore_entity,
)
from .journal_ops import JournalOpsMixin
from .journal_replay import JournalReplayMixin
from .journal_tables import JournalTablesMixin

__all__ = [
    "JournalMixin",
    "JournalOpsMixin",
    "JournalReplayMixin",
    "JournalTablesMixin",
    "_CREATE_ATTR_MAP",
    "_JOURNAL_FORMATS",
    "_append_entity",
    "_existing_gpkg_state",
    "_finite_number",
    "_find_param",
    "_float_ok",
    "_journal_has_person_edits",
    "_length_text",
    "_next_numeric_id",
    "_null_ctx",
    "_numeric_text",
    "_ordered_attrs",
    "_restore_entity",
]


class JournalMixin(JournalOpsMixin, JournalReplayMixin, JournalTablesMixin):
    """Operaciones journalizadas y su replay sobre el árbol en vivo.

    Ver el docstring del módulo para el contrato que aporta la clase huésped.
    """
