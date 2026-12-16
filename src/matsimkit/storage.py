"""Storage GeoPackage (sqlite3 puro, sin GDAL) — esquema C3 + SRS (K2).

- fid INTEGER PRIMARY KEY AUTOINCREMENT en tablas de features; id TEXT NOT NULL
  UNIQUE + índice; FKs TEXT con índice.
- Geometrías: blob GPKG estándar (header 'GP' + WKB little-endian) en columnas
  `geom`; capas espaciales SOLO con CRS confirmado (K2); sin CRS se crean las
  tablas sin capa espacial y export queda bloqueado (coherente con CRS-001).
- mk_scenario_meta (sha256/size/estado por archivo), mk_findings (reglas +
  waived + justificación), mk_journal (undo/redo vía replay, transacción por
  operación).
- Índice espacial: se omite si no hay GDAL/spatialite (degradación documentada).
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import struct
from typing import Any, Iterable, Sequence

GPKG_APPLICATION_ID = 0x47504B47  # 'GPKG'
GPKG_USER_VERSION = 10400  # 1.4


# ---------------------------------------------------------------- geometrías WKB/GPKG

def wkb_point(x: float, y: float) -> bytes:
    return b"\x01" + struct.pack("<I", 1) + struct.pack("<dd", x, y)


def wkb_linestring(coords: Sequence[tuple[float, float]]) -> bytes:
    out = bytearray(b"\x01" + struct.pack("<I", 2) + struct.pack("<I", len(coords)))
    for x, y in coords:
        out += struct.pack("<dd", x, y)
    return bytes(out)


def gpkg_blob(wkb: bytes, srs_id: int) -> bytes:
    """Header GPKG (magic 'GP', v0, flags little-endian, sin envelope) + WKB."""
    return b"GP" + b"\x00" + bytes([0b00000001]) + struct.pack("<i", srs_id) + wkb


def point_blob(x: float, y: float, srs_id: int) -> bytes:
    return gpkg_blob(wkb_point(x, y), srs_id)


def line_blob(coords: Sequence[tuple[float, float]], srs_id: int) -> bytes:
    return gpkg_blob(wkb_linestring(coords), srs_id)


# ---------------------------------------------------------------- inicialización

_SCHEMA_META = [
    # (statement, args) — gpkg core + extensiones declaradas
    ("CREATE TABLE gpkg_spatial_ref_sys ("
     "srs_name TEXT NOT NULL, srs_id INTEGER NOT NULL PRIMARY KEY,"
     "organization TEXT NOT NULL, organization_coordsys_id INTEGER,"
     "definition TEXT NOT NULL, description TEXT)", ()),
    ("CREATE TABLE gpkg_contents ("
     "table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL,"
     "identifier TEXT UNIQUE, description TEXT DEFAULT '',"
     "last_change DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),"
     "min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER,"
     "CONSTRAINT fk_gc_r_srs_id FOREIGN KEY (srs_id)"
     " REFERENCES gpkg_spatial_ref_sys(srs_id))", ()),
    ("CREATE TABLE gpkg_geometry_columns ("
     "table_name TEXT NOT NULL, column_name TEXT NOT NULL, geometry_type_name TEXT NOT NULL,"
     "srs_id INTEGER NOT NULL, z TINYINT NOT NULL, m TINYINT NOT NULL,"
     "CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name),"
     "CONSTRAINT uk_gc_table_name UNIQUE (table_name),"
     "CONSTRAINT fk_gc_tn FOREIGN KEY (table_name) REFERENCES gpkg_contents(table_name),"
     "CONSTRAINT fk_gc_srs FOREIGN KEY (srs_id) REFERENCES gpkg_spatial_ref_sys(srs_id))", ()),
    ("INSERT INTO gpkg_spatial_ref_sys VALUES"
     " ('Undefined cartesian SRS', -1, 'NONE', -1, 'undefined',"
     "  'undefined cartesian coordinate reference system')", ()),
    ("INSERT INTO gpkg_spatial_ref_sys VALUES"
     " ('Undefined geographic SRS', 0, 'NONE', 0, 'undefined',"
     "  'undefined geographic coordinate reference system')", ()),
    ("INSERT INTO gpkg_spatial_ref_sys VALUES"
     " ('WGS 84 geodetic', 4326, 'EPSG', 4326,"
     "  'GEOGCS[\"WGS 84\",DATUM[\"WGS_1984\",SPHEROID[\"WGS 84\",6378137,298.257223563,AUTHORITY[\"EPSG\",\"7030\"]],AUTHORITY[\"EPSG\",\"6326\"]],PRIMEM[\"Greenwich\",0,AUTHORITY[\"EPSG\",\"8901\"]],UNIT[\"degree\",0.0174532925199433,AUTHORITY[\"EPSG\",\"9122\"]],AUTHORITY[\"EPSG\",\"4326\"]]',"
     "  'longitude/latitude coordinates in decimal degrees on the WGS 84 spheroid')", ()),
    ("PRAGMA application_id", GPKG_APPLICATION_ID),
    ("PRAGMA user_version", GPKG_USER_VERSION),
]

_MK_TABLES: dict[str, str] = {
    # features espaciales (solo si CRS confirmado; geometría en `geom`)
    "mk_nodes": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                " x REAL, y REAL, geom BLOB, attrs_json TEXT DEFAULT '{}')",
    "mk_links": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                " from_id TEXT, to_id TEXT, length REAL, freespeed REAL, capacity REAL,"
                " permlanes REAL, modes TEXT, geom BLOB, attrs_json TEXT DEFAULT '{}')",
    "mk_facilities": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                     " x REAL, y REAL, link_id TEXT DEFAULT '',"
                     " geom BLOB, attrs_json TEXT DEFAULT '{}')",
    "mk_stops": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                " x REAL, y REAL, name TEXT, geom BLOB, attrs_json TEXT DEFAULT '{}')",
    # no espaciales
    "mk_transit_lines": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                        " name TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_transit_routes": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,"
                         " line_id TEXT NOT NULL, mode TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_departures": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,"
                     " route_id TEXT NOT NULL, line_id TEXT NOT NULL,"
                     " departure_time TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_persons": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                  " attrs_json TEXT DEFAULT '{}')",
    "mk_plans": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,"
                " person_id TEXT NOT NULL, selected TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_activities": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,"
                     " type TEXT, link_id TEXT, facility_id TEXT, x REAL, y REAL,"
                     " start_time TEXT, end_time TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_legs": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,"
               " mode TEXT, dep_time TEXT, trav_time TEXT, attrs_json TEXT DEFAULT '{}')",
    "mk_facility_links": "(fid INTEGER PRIMARY KEY AUTOINCREMENT,"
                         " facility_id TEXT NOT NULL, link_id TEXT NOT NULL)",
    "mk_config_modules": "(fid INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,"
                         " params_json TEXT DEFAULT '{}')",
}

_MK_INDEXES = [
    "CREATE INDEX idx_links_from ON mk_links(from_id)",
    "CREATE INDEX idx_links_to ON mk_links(to_id)",
    "CREATE INDEX idx_routes_line ON mk_transit_routes(line_id)",
    "CREATE INDEX idx_deps_route ON mk_departures(route_id)",
    "CREATE INDEX idx_deps_line ON mk_departures(line_id)",
    "CREATE INDEX idx_plans_person ON mk_plans(person_id)",
    "CREATE INDEX idx_act_plan ON mk_activities(plan_id)",
    "CREATE INDEX idx_act_link ON mk_activities(link_id)",
    "CREATE INDEX idx_act_fac ON mk_activities(facility_id)",
    "CREATE INDEX idx_legs_plan ON mk_legs(plan_id)",
    "CREATE INDEX idx_flinks_fac ON mk_facility_links(facility_id)",
    "CREATE INDEX idx_flinks_link ON mk_facility_links(link_id)",
    "CREATE INDEX idx_journal_entity ON mk_journal(entity_type, entity_id)",
    "CREATE INDEX idx_findings_rule ON mk_findings(rule_id)",
]

_SPATIAL_GEOM = {  # tabla → (tipo geométrico)
    "mk_nodes": "POINT", "mk_links": "LINESTRING",
    "mk_facilities": "POINT", "mk_stops": "POINT",
}


def ensure_columns(conn: sqlite3.Connection) -> None:
    """Migración idempotente de columnas nuevas en GPKGs ya creados.

    ``CREATE TABLE IF NOT EXISTS`` no agrega columnas a tablas existentes:
    sin esto, un GPKG de una versión anterior seguiría sin ``link_id`` y el
    editor de facilities no podría journalizar el cambio de link referenciado
    (F5.2). ``ALTER TABLE ADD COLUMN`` es seguro para OGR/GPKG (columna
    nueva, no modifica geometría registrada).
    """
    for table, column, decl in (("mk_facilities", "link_id", "TEXT DEFAULT ''"),):
        try:
            columns = {row[1] for row in conn.execute(
                f"PRAGMA table_info({table})").fetchall()}
        except sqlite3.Error:
            continue
        if columns and column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    conn.commit()


def init_gpkg(path: str, srs_id: int | None = None, crs_wkt: str | None = None,
              crs_name: str | None = None) -> sqlite3.Connection:
    """Crea/abre un GPKG matsimkit. srs_id: EPSG confirmado o None (sin capas espaciales)."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    ensure_columns(conn)
    for stmt, args in _SCHEMA_META:
        if stmt.startswith("PRAGMA"):
            conn.execute(f"{stmt} = {args}")
        else:
            conn.execute(stmt, args)
    if srs_id is not None:
        # registra el SRS confirmado (K2); WKT real si hay pyproj, sino 'undefined'
        conn.execute(
            "INSERT OR REPLACE INTO gpkg_spatial_ref_sys VALUES (?, ?, 'EPSG', ?, ?, ?)",
            (crs_name or f"EPSG:{srs_id}", srs_id, srs_id, crs_wkt or "undefined",
             "CRS confirmado del escenario"))
    for table, ddl in _MK_TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} {ddl}")
    # journal y findings se crean con el GPKG (los índices los referencian)
    journal_append(conn, "init", "system", "init", None, None)
    upsert_finding(conn, "GEN-000", "info", "system", "init", "gpkg creado")
    conn.execute("DELETE FROM mk_journal WHERE group_id='init'")
    conn.execute("DELETE FROM mk_findings WHERE rule_id='GEN-000'")
    for idx in _MK_INDEXES:
        conn.execute(idx)
    if srs_id is not None:
        for table, geom_type in _SPATIAL_GEOM.items():
            conn.execute(
                "INSERT INTO gpkg_contents(table_name, data_type, identifier, srs_id)"
                " VALUES (?, 'features', ?, ?)", (table, table, srs_id))
            conn.execute(
                "INSERT INTO gpkg_geometry_columns VALUES (?, 'geom', ?, ?, 0, 0)",
                (table, geom_type, srs_id))
    conn.commit()
    return conn


def open_gpkg(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        raise FileNotFoundError(f"no existe el GPKG: {path}")
    return sqlite3.connect(path)


# ---------------------------------------------------------------- inserts


def insert_feature(conn: sqlite3.Connection, table: str, entity_id: str,
                   row: dict[str, Any], geom: bytes | None = None) -> None:
    cols = list(row.keys())
    vals = [row[c] for c in cols]
    if table in _SPATIAL_GEOM:
        cols.append("geom")
        vals.append(geom)
    placeholders = ",".join("?" for _ in cols)
    names = ",".join(cols)
    # OR IGNORE: datos corruptos (ids duplicados) se cargan igual; lo flaggean las reglas
    conn.execute(f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({placeholders})", vals)


def insert_features(conn: sqlite3.Connection, table: str,
                    rows: list[dict[str, Any]],
                    geoms: list[bytes | None] | None = None) -> int:
    """Inserta un lote con la misma semántica que `insert_feature` (OR IGNORE).

    Las filas deben compartir columnas (las de la primera). ``geoms`` es la
    secuencia paralela de geometrías cuando la tabla es espacial; un solo
    ``executemany`` sustituye el INSERT por fila (sync de redes grandes).
    Devuelve el número de filas enviadas.
    """
    if not rows:
        return 0
    cols = list(rows[0].keys())
    if table in _SPATIAL_GEOM:
        if geoms is None:
            geoms = [None] * len(rows)
        cols.append("geom")
        payload = [tuple(row[c] for c in cols[:-1]) + (geom,)
                   for row, geom in zip(rows, geoms)]
    else:
        payload = [tuple(row[c] for c in cols) for row in rows]
    placeholders = ",".join("?" for _ in cols)
    names = ",".join(cols)
    conn.executemany(
        f"INSERT OR IGNORE INTO {table} ({names}) VALUES ({placeholders})",
        payload)
    return len(payload)


def register_spatial_layer(conn: sqlite3.Connection, table: str, srs_id: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO gpkg_contents(table_name, data_type, identifier, srs_id)"
        " VALUES (?, 'features', ?, ?)", (table, table, srs_id))
    conn.execute(
        "INSERT OR REPLACE INTO gpkg_geometry_columns VALUES (?, 'geom', ?, ?, 0, 0)",
        (table, _SPATIAL_GEOM.get(table, "POINT"), srs_id))


# ---------------------------------------------------------------- meta / findings / journal


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mk_scenario_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO mk_scenario_meta(key, value) VALUES (?, ?)",
                 (key, value))


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM mk_scenario_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None


def upsert_finding(conn: sqlite3.Connection, rule_id: str, severity: str,
                   entity_type: str | None, entity_id: str | None, message: str,
                   waived: bool = False, justification: str | None = None) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mk_findings (fid INTEGER PRIMARY KEY AUTOINCREMENT,"
        " rule_id TEXT NOT NULL, severity TEXT NOT NULL, entity_type TEXT, entity_id TEXT,"
        " message TEXT, waived INTEGER DEFAULT 0, justification TEXT,"
        " fingerprint TEXT)")
    fp = f"{rule_id}:{entity_type}:{entity_id}:{message}"
    cur = conn.execute(
        "INSERT INTO mk_findings(rule_id, severity, entity_type, entity_id, message,"
        " waived, justification, fingerprint)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (rule_id, severity, entity_type, entity_id, message, int(waived), justification, fp))
    return int(cur.lastrowid or 0)


class OperationCancelled(Exception):
    """El llamante canceló una operación en lote a mitad de camino.

    ``processed`` es el número de ítems ya procesados cuando se pidió la
    cancelación. Quien lanza debe haber revertido su transacción antes de
    propagarla: ningún efecto parcial puede quedar persistido.
    """

    def __init__(self, processed: int = 0):
        super().__init__(
            f"operación cancelada tras procesar {processed} ítem(s)")
        self.processed = processed


def journal_append_many(conn: sqlite3.Connection, entries) -> int:
    """Inserta un lote de entradas del journal con UN `executemany`.

    ``entries`` es un iterable de tuplas
    ``(group_id, entity_type, entity_id, before, after)`` con la misma
    serialización que `journal_append`. Devuelve el número de filas
    insertadas. No hace commit: el llamante decide el commit único del
    lote (una transacción por operación lógica, no por fila).
    """
    payload = []
    for group_id, entity_type, entity_id, before, after in entries:
        payload.append((
            group_id, entity_type, entity_id,
            json.dumps(before, ensure_ascii=False, sort_keys=True)
            if before is not None else None,
            json.dumps(after, ensure_ascii=False, sort_keys=True)
            if after is not None else None,
            datetime.datetime.now().isoformat()))
    if not payload:
        return 0
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mk_journal ("
        "gid INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT, entity_type TEXT,"
        " entity_id TEXT, before_json TEXT, after_json TEXT, ts TEXT DEFAULT"
        " (strftime('%Y-%m-%dT%H:%M:%fZ','now')))")
    conn.executemany(
        "INSERT INTO mk_journal(group_id, entity_type, entity_id, before_json,"
        " after_json, ts) VALUES (?, ?, ?, ?, ?, ?)", payload)
    return len(payload)


def journal_append(conn: sqlite3.Connection, group_id: str, entity_type: str,
                   entity_id: str, before: Any, after: Any) -> None:
    """Undo/redo: before/after JSON; una transacción SQLite por operación lógica."""
    journal_append_many(conn, [(group_id, entity_type, entity_id, before, after)])


def journal_read(conn: sqlite3.Connection) -> list[dict]:
    """Lee el journal en orden de aplicación (replay/undo desde GPKG).

    Devuelve entradas con before/after ya deserializados; JSON corrupto se
    degrada a None (la entrada se ignora en el replay, nunca rompe la carga).
    """
    try:
        rows = conn.execute(
            "SELECT gid, group_id, entity_type, entity_id, before_json, after_json"
            " FROM mk_journal ORDER BY gid").fetchall()
    except sqlite3.OperationalError:
        return []

    def _load(value: str | None):
        if value is None:
            return None
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None

    return [{
        "gid": gid, "group_id": group_id, "entity_type": entity_type,
        "entity_id": entity_id, "before": _load(before_json),
        "after": _load(after_json),
    } for gid, group_id, entity_type, entity_id, before_json, after_json in rows]


def transactional(conn: sqlite3.Connection):
    """Context manager: SAVEPOINT por operación lógica (C9)."""
    import contextlib

    @contextlib.contextmanager
    def _tx():
        conn.execute("SAVEPOINT mk_tx")
        try:
            yield conn
            conn.execute("RELEASE mk_tx")
        except Exception:
            conn.execute("ROLLBACK TO mk_tx")
            conn.execute("RELEASE mk_tx")
            raise

    return _tx()


def export_json_meta(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT key, value FROM mk_scenario_meta").fetchall()
    return {k: v for k, v in rows}
