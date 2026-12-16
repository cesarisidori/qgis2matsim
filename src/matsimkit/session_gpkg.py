"""Materialización del GPKG de sesión y streaming de población.

Mixin parcial de `Scenario` (la fachada pública sigue en `matsimkit.session`,
que lo compone como `Scenario(_ScenarioGpkgMixin, JournalMixin)`):

- decisión y arranque del streaming de población (`should_stream_population`,
  `estimated_uncompressed_bytes` y las constantes, re-exportados por la
  fachada para conservar la API de `matsimkit.session`);
- escritura de red/facilities/transit/config/población en las tablas ``mk_*``
  (`_fill_gpkg` y auxiliares), con árbol completo o en streaming persona a
  persona (buffers por lote + `executemany`, commit acotado).

Contrato del mixin: el huésped (`Scenario`) aporta ``docs``, ``conn``,
``meta``, ``streamed_population``, ``parse_errors``, ``src`` y ``gpkg_path``.
Ningún módulo del split importa `matsimkit.session` (evita ciclos) ni depende
de QGIS/PyQt: solo de los tipos compartidos de `io`/`model` y de `storage`.
"""
from __future__ import annotations

import os

from . import storage
from .compress import detect_kind
from .io import classify_root, file_base_name
from .io.readers import (config_rows, facilities_rows, network_rows,
                         population_rows, population_rows_stream, transit_rows)
from .io.xmlmini import ParseError, parse_header
from .model import FileInfo, PopulationDoc, TypedDoc, parse_epsg, sha256_file

__all__ = [
    "_POPULATION_TABLES",
    "_ScenarioGpkgMixin",
    "STREAM_BATCH_ROWS",
    "STREAM_POPULATION_MB",
    "XML_EXPANSION_FACTOR",
    "estimated_uncompressed_bytes",
    "should_stream_population",
]

#: Umbral (MB descomprimidos ESTIMADOS) del modo automático de streaming de
#: población: por encima, el árbol completo (~×13 el XML) no cabe con holgura y
#: se materializa persona a persona.
STREAM_POPULATION_MB = 50.0

#: Factor de expansión para estimar el descomprimido de un XML comprimido a
#: partir de `st_size`. El population de MATSim comprime ~8× (medido), así que
#: ×3 SUBESTIMABA el tamaño real y activaba el streaming tarde; ×10 sobreestima
#: ligeramente (~25%) y es el lado conservador del error: preferimos activar el
#: streaming antes que descubrir el OOM durante el parseo.
XML_EXPANSION_FACTOR = 10.0

#: Filas por lote al materializar una población en streaming. El cap es por
#: FILAS, no por personas: un plan denso (muchos planes/actividades/legs por
#: persona) multiplica las filas de un lote de personas y dispararía el pico de
#: los buffers. Cada lote se escribe con `executemany` y se hace commit, de modo
#: que la transacción pendiente (y el rollback journal de sqlite) queda acotada.
STREAM_BATCH_ROWS = 10000

#: Tablas que escribe la población (para descartar filas si el XML falla a
#: mitad de stream).
_POPULATION_TABLES = ("mk_persons", "mk_plans", "mk_activities", "mk_legs")


def estimated_uncompressed_bytes(path: str) -> int:
    """Tamaño DESCOMPRIMIDO estimado del XML (sin abrirlo para descomprimir).

    Para ``.xml`` es el tamaño exacto; para ``.gz/.bz2/.zst`` el tamaño
    comprimido por `XML_EXPANSION_FACTOR` (conservador).
    """
    size = max(0, int(os.path.getsize(path)))
    if detect_kind(path) is None:
        return size
    return int(size * XML_EXPANSION_FACTOR)


def should_stream_population(path: str, enabled: bool | None = None,
                             limit_mb: float | None = None) -> bool:
    """Decide si un archivo de población se materializa en streaming.

    ``enabled`` explícito gana (``True``/``False``); ``None`` activa el modo
    automático por tamaño: descomprimido estimado > ``limit_mb`` (por defecto
    `STREAM_POPULATION_MB`, leído en la llamada para que sea configurable).
    Un stat fallido no activa streaming (el parseo posterior reportará el error
    real). Es una función pura salvo el `stat`: la usan `Scenario.load` y los
    tests, sin depender del diálogo del plugin.
    """
    if enabled is not None:
        return bool(enabled)
    if limit_mb is None:
        limit_mb = STREAM_POPULATION_MB
    try:
        return estimated_uncompressed_bytes(path) > limit_mb * 1024 * 1024
    except OSError:
        return False


class _ScenarioGpkgMixin:
    """Escritura del GPKG y streaming de población (ver docstring del módulo)."""

    def _try_stream_population(self, path: str,
                               enabled: bool | None) -> PopulationDoc | None:
        """¿Es `path` una población que debe cargarse en streaming? Si sí, su doc.

        Sondea solo la cabecera (`parse_header`): xml-decl, DOCTYPE y root tag.
        Cualquier fallo del sondeo devuelve ``None`` para que `load_file`
        reporte el error por la vía normal (ParseError/CompressUnavailable),
        sin duplicar aquí el manejo. El `FileInfo` se construye igual que en
        `load_file` para que meta/export no distingan ambas rutas.
        """
        try:
            header = parse_header(path)
        except Exception:  # noqa: BLE001 - el fallo real lo reporta load_file
            return None
        if classify_root(header.root_tag or "") != "population":
            return None
        if not should_stream_population(path, enabled):
            return None
        info = FileInfo(
            path=os.path.abspath(path),
            name=file_base_name(path),
            format="population",
            kind=detect_kind(path),
            schema_version=header.schema_version(),
            sha256=sha256_file(path),
            size=os.path.getsize(path),
        )
        self.meta.files[info.name] = info
        return PopulationDoc(header.to_tree(), info, streamed=True)

    def _drain_population_stream(self, pop_limit: int | None) -> None:
        """Recorre el stream sin escribir filas para validar el XML completo.

        Sin `out_gpkg` nadie consume el stream tras `load`: solo se leyó la
        cabecera. Drenarlo aquí detecta un XML truncado en la carga (mismo
        contrato que la ruta de árbol) y deja el escenario como si el archivo
        no hubiera parseado: entrada en `parse_errors`, sin doc population, sin
        `FileInfo` y `streamed_population=False`.

        Con `pop_limit` el recorrido se corta en ese límite y NO valida la cola
        del documento (la ruta de árbol sí lo parseó entero); es el mismo corte
        que hace `population_rows_stream`.
        """
        doc = self.docs.get("population")
        if not isinstance(doc, PopulationDoc) or not doc.streamed:
            return
        try:
            for _kind, _row in population_rows_stream(doc.info.path, limit=pop_limit):
                pass
        except (ParseError, OSError) as exc:
            self.parse_errors.append((doc.info.name, str(exc)))
            self.meta.files.pop(doc.info.name, None)
            self.docs.pop("population", None)
            self.streamed_population = False

    def _release_unneeded_trees(self) -> None:
        """Suelta los árboles de solo lectura ya materializados en el GPKG.

        `population` (y los formatos no interpretados: households, vehicles,
        counts) no son editables y su export R0 es `shutil.copyfile` del
        original, nunca `serialize_doc(doc.tree)`. Tras `_fill_gpkg` el árbol
        solo ocupa RAM (≈×13 el tamaño del XML; medido por tracemalloc); si el
        mismo Scenario se re-lee, `TypedDoc.tree` lo re-parsea del original y
        la caché se reconstruye. Los docs editables
        (network/facilities/transit/config) se conservan: su export
        re-serializa desde el árbol.

        En modo streaming el árbol de population nunca existió: aquí solo se
        suelta el stub de cabecera y `PopulationDoc.tree` NO lo re-parsea
        (lanzaría el mismo pico OOM que se evitó).

        No reduce el pico del parseo (ya ocurrió en `load`): reduce la memoria
        retenida (medido 444 MB → 46 MB en el caso de ~103 MB de population).
        """
        for doc in self.docs.values():
            if doc.releasable:
                doc.release_tree()

    def _fill_gpkg(self, roi, pop_limit) -> None:
        conn = self.conn
        net = self.docs.get("network")
        if isinstance(net, TypedDoc) and net.format == "network":
            srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
            for kind, row in network_rows(net):
                if kind == "node":
                    geom = storage.point_blob(row["x"], row["y"], srs_id) if srs_id else None
                    storage.insert_feature(conn, "mk_nodes", row["id"],
                                           {k: row[k] for k in
                                            ("id", "x", "y", "attrs_json")}, geom)
                else:
                    coords = None
                    if srs_id:
                        a = net.nodes.get(row["from_id"])
                        b = net.nodes.get(row["to_id"])
                        if a and b:
                            coords = [(float(a.node.get("x", 0)), float(a.node.get("y", 0))),
                                      (float(b.node.get("x", 0)), float(b.node.get("y", 0)))]
                    geom = storage.line_blob(coords, srs_id) if coords else None
                    storage.insert_feature(conn, "mk_links", row["id"], row, geom)
        fac = self.docs.get("facilities")
        if isinstance(fac, TypedDoc) and fac.format == "facilities":
            srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
            # link_id del <facility> va como columna real de mk_facilities:
            # es el campo editable en la capa («linkId» referenciado).
            fac_links: dict[str, str] = {}
            for kind, row in facilities_rows(fac):
                if kind == "facility_link":
                    fac_links[row["facility_id"]] = row["link_id"]
            for kind, row in facilities_rows(fac):
                if kind != "facility":
                    continue
                geom = storage.point_blob(row["x"], row["y"], srs_id) if srs_id else None
                facility_row = {k: row[k] for k in
                                ("id", "x", "y", "attrs_json")}
                facility_row["link_id"] = fac_links.get(row["id"], "")
                storage.insert_feature(conn, "mk_facilities", row["id"],
                                       facility_row, geom)
                link_id = fac_links.get(row["id"])
                if link_id:
                    conn.execute("INSERT OR IGNORE INTO mk_facility_links(facility_id, link_id) VALUES (?,?)",
                                 (row["id"], link_id))
        ts = self.docs.get("transitSchedule")
        if isinstance(ts, TypedDoc) and ts.format == "transitSchedule":
            srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
            for kind, row in transit_rows(ts):
                if kind == "stop":
                    geom = storage.point_blob(row["x"], row["y"], srs_id) if srs_id else None
                    storage.insert_feature(conn, "mk_stops", row["id"],
                                           {k: row[k] for k in
                                            ("id", "x", "y", "name",
                                             "attrs_json")}, geom)
                elif kind == "transit_line":
                    storage.insert_feature(
                        conn, "mk_transit_lines", row["id"],
                        {"id": row["id"], "name": row["name"],
                         "attrs_json": row["attrs_json"]})
                elif kind == "transit_route":
                    storage.insert_feature(conn, "mk_transit_routes", row["id"], row)
                else:
                    storage.insert_feature(conn, "mk_departures", row["id"], row)
        cfg = self.docs.get("config")
        if isinstance(cfg, TypedDoc) and cfg.format == "config":
            for kind, row in config_rows(cfg):
                conn.execute("INSERT OR IGNORE INTO mk_config_modules(id, params_json) VALUES (?,?)",
                             (row["id"], row["attrs_json"]))
        pop = self.docs.get("population")
        if isinstance(pop, TypedDoc) and pop.format == "population":
            if pop.streamed:
                self._fill_population_stream(pop, roi, pop_limit)
            else:
                self._insert_population_rows(pop, roi, pop_limit)

    def _insert_population_rows(self, pop, roi, pop_limit) -> None:
        """Filas de person/plan/activity/leg desde el árbol ya cargado."""
        conn = self.conn
        for kind, row in population_rows(pop, roi=roi, limit=pop_limit):
            if kind == "person":
                storage.insert_feature(conn, "mk_persons", row["id"],
                                       {"id": row["id"],
                                        "attrs_json": row["attrs_json"]})
            elif kind == "plan":
                conn.execute(
                    "INSERT OR IGNORE INTO mk_plans(id, person_id, selected) VALUES (?,?,?)",
                    (row["id"], row["person_id"], row["selected"]))
            elif kind == "activity":
                conn.execute(
                    "INSERT OR IGNORE INTO mk_activities(plan_id, type, link_id, facility_id, x, y,"
                    " start_time, end_time) VALUES (?,?,?,?,?,?,?,?)",
                    (row["plan_id"], row["type"], row["link_id"], row["facility_id"],
                     row["x"], row["y"], row["start_time"], row["end_time"]))
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO mk_legs(plan_id, mode, dep_time, trav_time) VALUES (?,?,?,?)",
                    (row["plan_id"], row["mode"], row["dep_time"], row["trav_time"]))

    #: SQL/columnas de la materialización en streaming (orden = columnas).
    _POP_SQL = {
        "person": ("INSERT OR IGNORE INTO mk_persons(id, attrs_json) VALUES (?,?)",
                   ("id", "attrs_json")),
        "plan": ("INSERT OR IGNORE INTO mk_plans(id, person_id, selected) VALUES (?,?,?)",
                 ("id", "person_id", "selected")),
        "activity": ("INSERT OR IGNORE INTO mk_activities(plan_id, type, link_id,"
                     " facility_id, x, y, start_time, end_time) VALUES (?,?,?,?,?,?,?,?)",
                     ("plan_id", "type", "link_id", "facility_id", "x", "y",
                      "start_time", "end_time")),
        "leg": ("INSERT OR IGNORE INTO mk_legs(plan_id, mode, dep_time, trav_time)"
                " VALUES (?,?,?,?)",
                ("plan_id", "mode", "dep_time", "trav_time")),
    }

    def _fill_population_stream(self, pop, roi, pop_limit) -> None:
        """Materializa una población leyendo el XML persona a persona.

        Pico O(lote de filas + subtrees cerrados en un bloque): nunca se
        construye el árbol. Los buffers se vacían con `executemany` y commit al
        alcanzar `STREAM_BATCH_ROWS` filas (no personas: un plan denso
        multiplica las filas), de modo que la transacción pendiente no crece
        con la población entera. Si el XML falla a mitad de stream, las filas ya
        escritas se descartan (el GPKG queda como si el archivo no hubiera
        parseado, igual que la ruta de árbol) y el error se registra en
        `parse_errors`; el doc stub desaparece para que la validación no intente
        releer un archivo roto.
        """
        conn = self.conn
        buffers: dict[str, list[tuple]] = {kind: [] for kind in self._POP_SQL}
        buffered = 0
        rows = population_rows_stream(pop.info.path, roi=roi, limit=pop_limit)
        try:
            for kind, row in rows:
                _sql, fields = self._POP_SQL[kind]
                buffers[kind].append(tuple(row[f] for f in fields))
                buffered += 1
                if buffered >= STREAM_BATCH_ROWS:
                    self._flush_population_buffers(buffers)
                    conn.commit()
                    buffered = 0
            self._flush_population_buffers(buffers)
        except (ParseError, OSError) as exc:
            for table in _POPULATION_TABLES:
                conn.execute(f"DELETE FROM {table}")
            conn.commit()
            self.parse_errors.append((pop.info.name, str(exc)))
            self.meta.files.pop(pop.info.name, None)
            self.docs.pop("population", None)
            self.streamed_population = False
        finally:
            rows.close()

    def _flush_population_buffers(self, buffers: dict[str, list[tuple]]) -> None:
        for kind, batch in buffers.items():
            if not batch:
                continue
            sql, _fields = self._POP_SQL[kind]
            self.conn.executemany(sql, batch)
            batch.clear()
