"""Variantes (changesets) del journal de sesión, sobre el GPKG existente.

El journal (`mk_journal`) es la fuente de verdad de las ediciones: el
export y `Scenario.edit_session` lo reaplican en orden de ``gid`` y
undo/redo trabajan por ``group_id``. Un changeset es una VARIANTE con
nombre de ese journal, guardada para poder volver a ella o compararla.

Semántica elegida — SNAPSHOT COMPLETO DEL JOURNAL (la más simple que
permite guardar/activar/comparar sin duplicar entradas en el journal
activo):

- `save_changeset` copia TODAS las entradas actuales de ``mk_journal`` (en
  orden de ``gid``, con ``group_id``/``entity_type``/``entity_id``/
  ``before``/``after``/``ts``) a ``mk_changesets`` y
  ``mk_changeset_entries``. NO toca el journal activo: guardar es barato y
  no cambia el estado del escenario.
- `activate_changeset` REEMPLAZA el contenido de ``mk_journal`` por el
  snapshot de la variante, conservando el ORDEN y los ``group_id``
  originales; solo se regeneran los ``gid`` (AUTOINCREMENT). El journal
  queda exactamente como si solo se hubieran hecho las ediciones de esa
  variante, así que el replay de carga/export y `undo_group`/`redo_group`
  (que localizan sus entradas por ``group_id``) siguen funcionando igual.
  No se duplican entradas: el journal activo contiene el snapshot una vez.
- `mk_scenario_meta['changeset:active']` recuerda la última variante
  activada; es informativo para la UI (`list_changesets` lo marca) y no se
  invalida al editar, aunque el journal deje de ser idéntico al snapshot.
- `diff_changesets` compara el EFECTO NETO de dos variantes (último
  ``after`` por entidad, y por ``param`` en los módulos de config), no las
  filas del journal: los ``gid``/``ts`` cambian entre activaciones y no son
  una diferencia significativa.

CONTRATO para la UI (oleadas 2-3): estas funciones operan sobre el GPKG,
no sobre el árbol en memoria de un `Scenario.edit_session` ya abierto.
Tras `activate_changeset` hay que recargar (`Scenario.edit_session(gpkg)`
o `Scenario.load(..., journal=gpkg)`) antes de editar/exportar; el árbol
vivo y su caché de bajas no se tocan aquí. Las operaciones que escriben
confirman su transacción (commit), igual que `sync_links_table` + commit
en el flujo de edición: el llamante no debe tener ediciones sin confirmar
en la MISMA conexión.

Sin Qt ni QGIS: solo ``sqlite3`` y el contrato del GPKG de matsimkit.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import sqlite3
from collections.abc import Iterator
from typing import Any

#: Clave de ``mk_scenario_meta`` con la última variante activada.
ACTIVE_META_KEY = "changeset:active"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS mk_changesets ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,"
    " created_at TEXT, updated_at TEXT, entry_count INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS mk_changeset_entries ("
    "changeset_id INTEGER NOT NULL, seq INTEGER NOT NULL,"
    " group_id TEXT, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,"
    " before_json TEXT, after_json TEXT, ts TEXT,"
    " PRIMARY KEY (changeset_id, seq))",
)


class ChangesetError(ValueError):
    """Changeset inexistente, nombre inválido o GPKG sin journal."""


# ------------------------------------------------------------- conexión

@contextlib.contextmanager
def _connection(target: Any) -> Iterator[sqlite3.Connection]:
    """Conexión al GPKG: acepta una ruta (se abre y cierra) o una conexión.

    Con una ruta se exige que el archivo exista (no se crea un GPKG vacío
    por error). Con una conexión del llamante se usa tal cual y NO se
    cierra.
    """
    if isinstance(target, (str, os.PathLike)):
        path = os.fspath(target)
        if not os.path.exists(path):
            raise FileNotFoundError(f"no existe el GPKG: {path}")
        conn = sqlite3.connect(path)
        try:
            yield conn
        finally:
            conn.close()
    elif isinstance(target, sqlite3.Connection):
        yield target
    else:
        raise TypeError(
            "se esperaba una ruta de GPKG o una sqlite3.Connection, no "
            f"{type(target).__name__}.")


@contextlib.contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """SAVEPOINT por operación lógica (mismo patrón que `storage.transactional`)."""
    conn.execute("SAVEPOINT mk_changeset")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO mk_changeset")
        conn.execute("RELEASE mk_changeset")
        raise
    else:
        conn.execute("RELEASE mk_changeset")


# ------------------------------------------------------------- esquema

def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _require_journal(conn: sqlite3.Connection) -> None:
    if not _has_table(conn, "mk_journal"):
        raise ChangesetError(
            "el GPKG no es una sesión de matsimkit: falta la tabla mk_journal.")


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        conn.execute(statement)


def _norm_name(name: Any) -> str:
    text = "" if name is None else str(name).strip()
    if not text:
        raise ChangesetError("el nombre del changeset no puede estar vacío.")
    return text


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _active_name(conn: sqlite3.Connection) -> str | None:
    if not _has_table(conn, "mk_scenario_meta"):
        return None
    row = conn.execute(
        "SELECT value FROM mk_scenario_meta WHERE key=?", (ACTIVE_META_KEY,)
    ).fetchone()
    return row[0] if row and row[0] else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mk_scenario_meta ("
        "key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO mk_scenario_meta(key, value) VALUES (?, ?)",
                 (key, value))


def _load_json(raw: str | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _journal_rows(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT group_id, entity_type, entity_id, before_json, after_json, ts"
        " FROM mk_journal ORDER BY gid").fetchall()


# ------------------------------------------------------------- guardar/listar

def save_changeset(target: Any, name: str, *, overwrite: bool = False) -> dict:
    """Guarda el journal ACTUAL como variante ``name``.

    Devuelve ``{"name", "entries", "replaced", "active"}``. Si el nombre ya
    existe y ``overwrite`` es False lanza `ChangesetError` (no se pisa una
    variante por accidente); con ``overwrite=True`` la reemplaza. Guardar un
    journal vacío es válido (variante base sin ediciones).
    """
    name = _norm_name(name)
    with _connection(target) as conn:
        _require_journal(conn)
        _ensure_schema(conn)
        with _atomic(conn):
            row = conn.execute(
                "SELECT id FROM mk_changesets WHERE name=?", (name,)).fetchone()
            if row is not None and not overwrite:
                raise ChangesetError(
                    f"ya existe un changeset '{name}'; usa overwrite=True "
                    "para reemplazarlo.")
            entries = _journal_rows(conn)
            now = _now()
            replaced = row is not None
            if replaced:
                changeset_id = int(row[0])
                conn.execute(
                    "DELETE FROM mk_changeset_entries WHERE changeset_id=?",
                    (changeset_id,))
                conn.execute(
                    "UPDATE mk_changesets SET updated_at=?, entry_count=?"
                    " WHERE id=?", (now, len(entries), changeset_id))
            else:
                cursor = conn.execute(
                    "INSERT INTO mk_changesets(name, created_at, updated_at,"
                    " entry_count) VALUES (?, ?, ?, ?)",
                    (name, now, now, len(entries)))
                changeset_id = int(cursor.lastrowid or 0)
            if entries:
                conn.executemany(
                    "INSERT INTO mk_changeset_entries(changeset_id, seq,"
                    " group_id, entity_type, entity_id, before_json,"
                    " after_json, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(changeset_id, seq, *entry)
                     for seq, entry in enumerate(entries)])
        conn.commit()
        return {"name": name, "entries": len(entries), "replaced": replaced,
                "active": _active_name(conn) == name}


def list_changesets(target: Any) -> list[dict]:
    """Variantes guardadas, ordenadas por nombre.

    Cada fila: ``{"name", "entries", "created_at", "updated_at", "active"}``
    (``active`` marca la última variante activada, no que el journal sea
    idéntico a ella).
    """
    with _connection(target) as conn:
        _require_journal(conn)
        if not _has_table(conn, "mk_changesets"):
            return []
        active = _active_name(conn)
        rows = conn.execute(
            "SELECT name, entry_count, created_at, updated_at"
            " FROM mk_changesets ORDER BY name").fetchall()
        return [{"name": name, "entries": int(count or 0),
                 "created_at": created_at, "updated_at": updated_at,
                 "active": name == active}
                for name, count, created_at, updated_at in rows]


# ------------------------------------------------------------- activar

def activate_changeset(target: Any, name: str) -> dict:
    """Reemplaza ``mk_journal`` por el snapshot de la variante ``name``.

    Conserva orden y ``group_id``; solo cambian los ``gid``. Devuelve
    ``{"name", "entries", "previous"}`` (``previous`` = variante que estaba
    activa o ``None``). Tras activar, recarga el escenario antes de editar
    o exportar (ver el docstring del módulo).
    """
    name = _norm_name(name)
    with _connection(target) as conn:
        _require_journal(conn)
        _ensure_schema(conn)
        with _atomic(conn):
            row = conn.execute(
                "SELECT id FROM mk_changesets WHERE name=?", (name,)).fetchone()
            if row is None:
                raise ChangesetError(f"no existe el changeset '{name}'.")
            changeset_id = int(row[0])
            entries = conn.execute(
                "SELECT group_id, entity_type, entity_id, before_json,"
                " after_json, ts FROM mk_changeset_entries"
                " WHERE changeset_id=? ORDER BY seq", (changeset_id,)).fetchall()
            previous = _active_name(conn)
            conn.execute("DELETE FROM mk_journal")
            if entries:
                conn.executemany(
                    "INSERT INTO mk_journal(group_id, entity_type, entity_id,"
                    " before_json, after_json, ts) VALUES (?, ?, ?, ?, ?, ?)",
                    entries)
            _set_meta(conn, ACTIVE_META_KEY, name)
        conn.commit()
        return {"name": name, "entries": len(entries), "previous": previous}


# ------------------------------------------------------------- comparar

def _snapshot(conn: sqlite3.Connection, name: str) -> list[dict]:
    if not _has_table(conn, "mk_changesets"):
        raise ChangesetError(f"no existe el changeset '{name}'.")
    row = conn.execute(
        "SELECT id FROM mk_changesets WHERE name=?", (name,)).fetchone()
    if row is None:
        raise ChangesetError(f"no existe el changeset '{name}'.")
    rows = conn.execute(
        "SELECT entity_type, entity_id, before_json, after_json"
        " FROM mk_changeset_entries WHERE changeset_id=? ORDER BY seq",
        (int(row[0]),)).fetchall()
    return [{"entity_type": etype, "entity_id": eid,
             "before": _load_json(before), "after": _load_json(after)}
            for etype, eid, before, after in rows]


def _state_key(entry: dict) -> tuple[str, str, str]:
    """Clave del efecto neto: ``(entity_type, entity_id, param)``.

    En ``module`` cada entrada journaliza un ``<param>`` (``after`` con
    ``name`` y ``value``); sin el nombre del param, dos params del mismo
    módulo colapsarían en una sola clave y el diff perdería uno.
    """
    entity_type = entry["entity_type"]
    param = ""
    after = entry["after"]
    if (entity_type == "module" and isinstance(after, dict)
            and "value" in after and after.get("name")):
        param = str(after["name"])
    return entity_type, entry["entity_id"], param


def _final_states(entries: list[dict]) -> dict[tuple[str, str, str], Any]:
    """Último ``after`` por clave (``None`` = entidad borrada al final)."""
    states: dict[tuple[str, str, str], Any] = {}
    for entry in entries:
        states[_state_key(entry)] = entry["after"]
    return states


def _entry_diff(key: tuple[str, str, str], in_a: bool, in_b: bool,
                value_a: Any, value_b: Any) -> dict | None:
    entity_type, entity_id, param = key
    base = {"entity_type": entity_type, "entity_id": entity_id,
            "param": param or None}
    if in_a and in_b:
        if value_a == value_b:
            return None
        attrs_a = value_a if isinstance(value_a, dict) else {}
        attrs_b = value_b if isinstance(value_b, dict) else {}
        changes = {}
        for attr in sorted(set(attrs_a) | set(attrs_b)):
            if attrs_a.get(attr) != attrs_b.get(attr):
                changes[attr] = {"a": attrs_a.get(attr), "b": attrs_b.get(attr)}
        return {**base, "kind": "modified", "a": value_a, "b": value_b,
                "changes": changes}
    if in_a:
        return {**base, "kind": "only_in_a", "a": value_a, "b": None,
                "changes": {}}
    return {**base, "kind": "only_in_b", "a": None, "b": value_b,
            "changes": {}}


def diff_changesets(target: Any, name_a: str, name_b: str) -> list[dict]:
    """Diferencias de EFECTO NETO entre las variantes ``name_a`` y ``name_b``.

    Devuelve una lista ordenada por ``(entity_type, entity_id, param)``;
    cada fila lleva ``kind``:

    - ``"only_in_a"``/``"only_in_b"``: la entidad (o el param del módulo)
      aparece solo en esa variante;
    - ``"modified"``: aparece en ambas con distinto estado final, con
      ``a``/``b`` completos y ``changes`` por atributo.

    ``param`` es el nombre del ``<param>`` en entradas de ``module`` y
    ``None`` en el resto. Un estado final ``None`` significa "borrada al
    final de esa variante".
    """
    name_a = _norm_name(name_a)
    name_b = _norm_name(name_b)
    with _connection(target) as conn:
        _require_journal(conn)
        states_a = _final_states(_snapshot(conn, name_a))
        states_b = _final_states(_snapshot(conn, name_b))
    out: list[dict] = []
    for key in sorted(set(states_a) | set(states_b)):
        row = _entry_diff(key, key in states_a, key in states_b,
                          states_a.get(key), states_b.get(key))
        if row is not None:
            out.append(row)
    return out
