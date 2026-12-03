"""Sesión de escenario: load → (edición vía journal) → export.

- load: parsea todos los XML del dir (fidelidad expat), crea GPKG con esquema C3,
  registra SRS solo con CRS confirmado (K2), guarda sha256/tamaño de cada input.
  Si se pasa `journal` (GPKG), reaplica sus ediciones sobre el árbol recién cargado.
- export: passthrough verbatim (shutil.copyfile) de archivos no editados + reserialize
  de editados + export.json {verbatim, reserialized, orphans, journal}. Dir nuevo por
  defecto.
- CRS: de config:global.coordinateSystem; confirmación humana = --crs. Sin confirmar,
  sin capas espaciales y export bloqueado (CRS-001 / K2).

La edición journalizada (altas/bajas, undo/redo y el replay del GPKG) vive en
`matsimkit.journal`: `Scenario` la hereda vía `JournalMixin` y este módulo
conserva la fachada pública. La limpieza explícita de tiempos de población vive
en `matsimkit.population_times` y se re-exporta aquí (`normalize_population_times`
y el envoltorio in situ `_normalize_population_times`).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from typing import Any, Iterable

from . import config_enrich, storage
from .compress import CompressUnavailable, detect_kind
from .io import classify_root, discover_scenario, file_base_name, load_file
from .io.readers import (config_rows, facilities_rows, network_rows,
                         population_rows, population_rows_stream, transit_rows)
from .io.writers import write_doc
from .io.xmlmini import MNode, ParseError, parse_header, serialize_doc
from .journal import (JournalMixin, _existing_gpkg_state,
                      _journal_has_person_edits)
from .model import (Entity, FileInfo, PopulationDoc, ScenarioMeta,
                    TransitScheduleDoc, TypedDoc, parse_epsg, sha256_file)
from .population_times import (_normalize_population_times,
                               normalize_population_times)  # noqa: F401 - API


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


class ExportBlocked(RuntimeError):
    pass

class Scenario(JournalMixin):
    def __init__(self, src: str | None, meta: ScenarioMeta) -> None:
        self.src = src
        self.meta = meta
        self.docs: dict[str, Any] = {}  # format → TypedDoc (known) | name → RawDoc (unknown)
        self.parse_errors: list[tuple[str, str]] = []
        self.skipped: list[tuple[str, str]] = []  # p.ej. .zst sin zstandard (passthrough)
        self.gpkg_path: str | None = None
        self.conn: sqlite3.Connection | None = None
        self.journal_report: dict | None = None  # {"applied": n, "ignored": [...]}
        #: Entidades desregistradas por un borrado del journal, por
        #: ``(entity_type, entity_id)``: ``(contenedor, índice, MNode)``. Una
        #: recreación con el MISMO id la consume y la reinserta en su posición
        #: y con su orden de attrs originales: el journal serializa con
        #: sort_keys y recrear desde ese dict rompería la identidad byte a byte
        #: del XML tras undo. La garantía es LIFO (el undo revierte en orden
        #: inverso); `_add_entity` también la consume, de modo que
        #: delete+add del mismo id deja el árbol vivo idéntico al replay. Las
        #: entradas nunca recreadas quedan en la caché, acotadas por los
        #: borrados de la sesión.
        self._removed_entities: dict[tuple[str, str], tuple[MNode, int, MNode]] = {}
        #: True si la población se materializó en streaming (sin árbol).
        self.streamed_population = False

    # ---------------------------------------------------------------- load

    @classmethod
    def load(cls, src: str, out_gpkg: str | None = None, crs: str | None = None,
             roi: tuple[float, float, float, float] | None = None,
             pop_limit: int | None = None,
             journal: str | None = None,
             overwrite: bool = False,
             stream_population: bool | None = None) -> "Scenario":
        """Carga el escenario y, opcionalmente, materializa `out_gpkg`.

        Protección del GPKG de sesión: si `out_gpkg` ya existe y `overwrite` es
        False se lanza `FileExistsError` (con el detalle de ediciones/findings
        si el GPKG tiene `mk_journal`/`mk_findings` con datos). La política es
        conservadora a propósito: cualquier destino existente exige
        `overwrite=True` (CLI `--overwrite`), porque incluso sin journal puede
        contener capas de otro origen. Con `overwrite=True` el GPKG se recrea
        desde cero y su journal/findings empiezan vacíos.

        Streaming de población (`stream_population`): en vez de construir el
        árbol completo (`parse_stream`, pico ≈×13 el XML) las personas se leen
        una a una (`xmlmini.iter_subtrees`) y sus filas se escriben por lotes de
        `STREAM_BATCH_ROWS` filas (no de personas: un plan denso multiplica las
        filas), con commit por lote para acotar la transacción pendiente (sqlite
        no usa WAL aquí). El modo se decide con `should_stream_population`:
        ``None`` (auto) lo activa si el descomprimido estimado supera
        `STREAM_POPULATION_MB`; ``True``/``False`` lo fuerzan. Sin `out_gpkg`
        no hay filas que escribir, pero el modo sigue aplicando: el stream se
        DRENA al cargar para detectar un XML truncado (iterar y descartar; con
        `pop_limit` se corta en ese límite y la cola no se valida, a diferencia
        de la ruta de árbol). Con `journal` la excepción es population: si
        contiene ediciones de persona el replay necesita los nodos y el modo
        auto se desactiva (el explícito ``True`` lanza `ValueError`); un journal
        que solo edita network/facilities/transit/config NO impide el streaming.
        Tras cargar en streaming, `self.docs["population"]` es un
        `PopulationDoc` stub con solo la cabecera (xml-decl/DOCTYPE/atributos de
        la raíz) y ``streamed=True``: `doc.tree`/`doc.root`/`doc.persons` y
        `population_rows(doc)` lanzan `RuntimeError` (no se re-parsea, sería el
        mismo pico OOM). El export R0 de population copia el original (nunca
        `serialize_doc` del stub) y la validación POP recorre el archivo en
        streaming.

        Tras materializar `out_gpkg`, los docs de solo lectura (`population` y
        los `RawDoc`: households/vehicles/counts) sueltan su árbol: no son
        editables y su export R0 copia el archivo original, así que el árbol
        solo costaba RAM. Se re-parsea si se vuelve a pedir (`doc.tree`).

        Transporte público: las líneas/rutas/salidas NUEVAS creadas por el
        editor del plugin viven en ``mk_transit_lines``/``mk_transit_routes``/
        ``mk_departures`` del GPKG (no en ``mk_journal``: el journal conserva su
        contrato de red y esas altas no son undoables). `export` las fusiona en
        el árbol de ``transitSchedule`` justo antes de escribirlo: se añade solo
        la entidad cuyo id NO existe ya en el documento, así la línea original
        queda intacta y el merge es idempotente entre exports.

        Aviso de alcance: sin streaming, este release NO reduce el pico del
        parseo (el árbol ya se pagó al cargar): reduce la memoria RETENIDA tras
        el GPKG. Con streaming activo el árbol de population nunca se construye
        y el pico baja a O(subtrees cerrados en un bloque de 128 KB + lote de
        `STREAM_BATCH_ROWS` filas), no a O(1): el parser entrega un lote por
        bloque y los buffers agrupan filas antes del `executemany`.
        """
        # El replay de ediciones de población exige los nodos del árbol; el
        # resto de ediciones (network/facilities/transit/config) no toca
        # population. Con entradas de persona el streaming se desactiva (auto)
        # o es un error explícito.
        person_journal = bool(journal) and _journal_has_person_edits(journal)
        if person_journal and stream_population is True:
            raise ValueError(
                "stream_population=True no admite un journal con ediciones de "
                "población: el replay necesita los nodos del árbol. Exporta esas "
                "ediciones antes o usa stream_population=False")
        stream_probe = stream_population is not False and not person_journal

        meta = ScenarioMeta()
        sc = cls(src, meta)
        for path in discover_scenario(src):
            if stream_probe:
                try:
                    pop_doc = sc._try_stream_population(path, stream_population)
                except OSError as exc:
                    # sha256_file/getsize/PopulationDoc viven fuera del try del
                    # stream: un fallo de E/S debe ir a parse_errors, no escapar
                    # de `load`.
                    sc.parse_errors.append((os.path.basename(path), str(exc)))
                    continue
                if pop_doc is not None:
                    sc.docs["population"] = pop_doc
                    if out_gpkg is None:
                        # Sin GPKG nadie recorre el stream: `load` solo leyó la
                        # cabecera y un XML truncado pasaría como válido.
                        # Drenarlo aquí detecta el truncamiento en la carga
                        # (mismo contrato que la ruta de árbol/GPKG). Con
                        # `pop_limit` se corta en el límite y la cola no se
                        # valida (ver docstring de population_rows_stream).
                        sc._drain_population_stream(pop_limit)
                    continue
            try:
                doc = load_file(path, meta)
            except CompressUnavailable as exc:
                # .zst sin backend: el archivo queda como passthrough verbatim (R0),
                # no como error de parseo
                name = os.path.basename(path)
                from .compress import detect_kind
                from .io import file_base_name

                meta.files[file_base_name(path)] = FileInfo(
                    path=os.path.abspath(path), name=file_base_name(path),
                    format="unknown", kind=detect_kind(path), schema_version=None,
                    sha256=sha256_file(path), size=os.path.getsize(path))
                sc.skipped.append((name, str(exc)))
                continue
            except Exception as exc:  # ParseError/IO
                name = os.path.basename(path)
                sc.parse_errors.append((name, str(exc)))
                continue
            if getattr(doc, "format", "?") == "unknown":
                sc.docs[doc.info.name] = doc
            else:
                sc.docs[doc.format] = doc
        # La marca depende del doc que quedó como population (si otro archivo la
        # sobrescribe, la materialización usa el árbol de ese último). Sin
        # `out_gpkg` cada doc streamed ya se drenó al crearse (arriba).
        sc.streamed_population = bool(getattr(sc.docs.get("population"), "streamed", False))
        sc.skipped.sort()
        sc._resolve_crs(crs)
        if journal:
            # replay del journal (ediciones de sesiones previas) antes de materializar
            jconn = storage.open_gpkg(journal)
            try:
                sc.replay_journal(jconn)
            finally:
                jconn.close()
        if out_gpkg:
            sc._build_gpkg(out_gpkg, roi, pop_limit, overwrite=overwrite)
        return sc

    @classmethod
    def edit_session(cls, gpkg: str) -> "Scenario":
        """Sesión de edición sobre un GPKG existente (F5.2), sin recrear nada.

        Parsea SOLO los archivos ``network`` registrados en ``mk_scenario_meta``
        (el resto del escenario no se toca: facilities/población pueden pesar
        cientos de MB y esta sesión no los edita), abre el GPKG en escritura,
        reaplica sobre el árbol las entradas del journal de red (link/node) y
        deja la conexión viva: `edit_attr` journaliza en el MISMO GPKG y el
        export posterior (``load(..., journal=...)``) lo aplica igual que
        siempre. Las entradas de otros formatos no se reaplican aquí (sus docs
        no están cargados): nada se pierde, siguen en el journal y el export
        las reaplica con el escenario completo.

        `journal_report` queda como ``{"applied": n, "deferred": m,
        "ignored": [...]}``: ``deferred`` cuenta las entradas de otros
        formatos que esta sesión no tocó (no son errores) e ``ignored`` las de
        red que no se pudieron reaplicar (entidad/extremos inexistentes, JSON
        roto) con su motivo, para que el handler avise de la desincronización.

        Raises:
            FileNotFoundError: el GPKG no existe.
            ValueError: no es un GPKG de matsimkit, no registra ninguna red
                con ruta existente o la red registrada no parsea.
        """
        conn = storage.open_gpkg(gpkg)
        try:
            src = storage.get_meta(conn, "scenario:src") or ""
            rows = conn.execute(
                "SELECT key FROM mk_scenario_meta"
                " WHERE key LIKE '%:format' AND value = 'network'").fetchall()
            paths = []
            for (key,) in rows:
                path = storage.get_meta(conn, f"{key[:-7]}:path")
                if path and os.path.exists(path):
                    paths.append(path)
            if not paths:
                raise ValueError(
                    f"el GPKG '{gpkg}' no registra ningún archivo network con "
                    "ruta existente (¿se movió el escenario desde "
                    f"'{src or '?'}'?): reimporta el escenario y reintenta.")
            meta = ScenarioMeta(crs=storage.get_meta(conn, "scenario:crs") or None)
            # El CRS confirmado viaja en el GPKG: sin él `sync_links_table` y
            # `sync_nodes_table` escribirían geom NULL y las capas perderían
            # sus trazados tras undo/redo o un corte (F5.4).
            meta.crs_confirmed = bool(
                meta.crs
                and storage.get_meta(conn, "scenario:crs_confirmed") == "True")
            sc = cls(src, meta)
            for path in paths:
                try:
                    doc = load_file(path, meta)
                except Exception as exc:  # ParseError/IO: sin red no hay edición
                    raise ValueError(
                        f"no se pudo parsear la red '{path}': {exc}") from exc
                sc.docs[doc.format] = doc
        except sqlite3.Error as exc:
            conn.close()
            raise ValueError(
                f"'{gpkg}' no es un GeoPackage de matsimkit "
                f"(falta mk_scenario_meta): {exc}") from exc
        except Exception:
            conn.close()
            raise
        sc.gpkg_path = gpkg
        sc.conn = conn
        # Replay de las entradas de red del journal (link/node); el resto
        # (person/facility/transitLine/module) queda diferido al export, que
        # recarga el escenario completo.
        sc._replay_network_journal(conn)
        return sc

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

    def _resolve_crs(self, crs_arg: str | None) -> None:
        cfg = self.docs.get("config")
        if isinstance(cfg, TypedDoc) and cfg.format == "config":
            self.meta.crs = cfg.param("global", "coordinateSystem") or None
            self.meta.crs_source = "config" if self.meta.crs else None
        if crs_arg:
            self.meta.crs = crs_arg
            self.meta.crs_source = "--crs"
            self.meta.crs_confirmed = True

    def _build_gpkg(self, out_gpkg: str, roi, pop_limit, overwrite: bool = False) -> None:
        if os.path.exists(out_gpkg):
            if not overwrite:
                n_journal, n_findings = _existing_gpkg_state(out_gpkg)
                if n_journal or n_findings:
                    raise FileExistsError(
                        f"el GPKG '{out_gpkg}' ya existe con {n_journal} ediciones en "
                        f"mk_journal y {n_findings} findings: recargarlo lo recrearía y "
                        "perdería el journal (fuente de verdad de las ediciones). "
                        "Exporte antes las ediciones o use overwrite=True (CLI --overwrite).")
                raise FileExistsError(
                    f"el GPKG '{out_gpkg}' ya existe: recargarlo lo recrea. "
                    "Use overwrite=True (CLI --overwrite) para recrearlo explícitamente.")
            os.remove(out_gpkg)
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        crs_wkt = crs_name = None
        if srs_id is not None:
            from .crs import get_backend

            backend = get_backend()
            if backend:
                try:
                    crs_wkt = backend.to_wkt(self.meta.crs)
                    crs_name = self.meta.crs
                except Exception:
                    crs_wkt = crs_name = None
        self.gpkg_path = out_gpkg
        self.conn = storage.init_gpkg(out_gpkg, srs_id=srs_id, crs_wkt=crs_wkt,
                                      crs_name=crs_name)
        self._fill_gpkg(roi, pop_limit)
        self._release_unneeded_trees()
        self._write_meta()
        self.conn.commit()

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
            for kind, row in facilities_rows(fac):
                if kind == "facility":
                    geom = storage.point_blob(row["x"], row["y"], srs_id) if srs_id else None
                    storage.insert_feature(conn, "mk_facilities", row["id"],
                                           {k: row[k] for k in
                                            ("id", "x", "y", "attrs_json")}, geom)
                else:
                    conn.execute("INSERT OR IGNORE INTO mk_facility_links(facility_id, link_id) VALUES (?,?)",
                                 (row["facility_id"], row["link_id"]))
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

    def _write_meta(self) -> None:
        conn = self.conn
        storage.set_meta(conn, "scenario:src", self.src or "")
        storage.set_meta(conn, "scenario:crs", self.meta.crs or "")
        storage.set_meta(conn, "scenario:crs_confirmed", str(self.meta.crs_confirmed))
        storage.set_meta(conn, "scenario:name", self.meta.name or "")
        for info in self.meta.files.values():
            base = f"file:{info.name}"
            storage.set_meta(conn, f"{base}:path", info.path)
            storage.set_meta(conn, f"{base}:sha256", info.sha256)
            storage.set_meta(conn, f"{base}:size", str(info.size))
            storage.set_meta(conn, f"{base}:format", info.format)
            storage.set_meta(conn, f"{base}:kind", info.kind or "")
            storage.set_meta(conn, f"{base}:version", info.schema_version or "")
            storage.set_meta(conn, f"{base}:edited", "1" if info.edited else "0")

    # ---------------------------------------------------------------- export

    def export(self, out_dir: str, formats: Iterable[str] | None = None,
               overwrite: bool = False, conn: sqlite3.Connection | None = None,
               enrich: bool = True) -> dict:
        """Export con passthrough R0 + reserialize de editados + export.json.

        Antes de escribir, las líneas/rutas/salidas NUEVAS del GPKG de sesión
        (`mk_transit_*`, ver `_merge_session_transit`) se fusionan en el árbol
        de ``transitSchedule``; solo se agregan ids ausentes, así que la línea
        original sale intacta y el merge es idempotente. Sin esas filas el
        archivo sigue su camino normal (verbatim si no se editó).

        Con ``enrich`` (por defecto) el config YA ESCRITO se post-procesa
        (`config_enrich`): activityParams de los tipos de actividad de los
        planes, estrategias de replanning por subpoblación, countsScaleFactor y
        avisos de modos no ruteados. Solo se tocan los huecos que MATSim exige
        (idempotente); lo aplicado se reporta en ``payload["enriched"]`` y un
        config que deja de ser byte-idéntico al input pasa a ``"reserialized"``.
        """
        if not self.meta.crs_confirmed:
            raise ExportBlocked(
                "CRS-001: CRS no confirmado; export bloqueado. Use --crs EPSG:XXXX en load.")
        if os.path.exists(out_dir) and os.listdir(out_dir) and not overwrite:
            raise ExportBlocked(
                f"el directorio {out_dir} no está vacío; use --overwrite")
        os.makedirs(out_dir, exist_ok=True)
        wanted = set(formats) if formats else None
        # Las líneas/rutas/salidas nuevas viven solo en el GPKG de sesión: se
        # fusionan en el árbol antes de decidir verbatim/reserialized. Si el
        # formato no se exporta, no se toca el árbol (la entrada sería orphan).
        if wanted is None or "transitSchedule" in wanted:
            self._merge_session_transit(conn)
        entries = []
        for info in self.meta.files.values():
            if wanted and info.format not in wanted:
                entries.append({"file": os.path.basename(info.path), "status": "orphan",
                                "format": info.format})
                continue
            out_path = os.path.join(out_dir, os.path.basename(info.path))
            if info.edited:
                doc = self.docs.get(info.format) or self.docs.get(info.name)
                if doc is None:
                    raise ExportBlocked(f"archivo editado sin doc: {info.name}")
                if getattr(doc, "streamed", False):
                    # El stub solo tiene la cabecera: serializarlo emitiría
                    # <population/> como si fuera el documento completo.
                    raise ExportBlocked(
                        f"{info.name}: población cargada en streaming sin árbol; "
                        "no se puede re-serializar un documento editado")
                data = serialize_doc(doc.tree)
                if _same_document(data, _original_bytes(info.path)):
                    # el contenido final coincide con el original: passthrough R0
                    shutil.copyfile(info.path, out_path)
                    entries.append({"file": os.path.basename(info.path),
                                    "status": "verbatim", "format": info.format,
                                    "sha256": info.sha256, "size": info.size})
                else:
                    write_doc(doc, out_dir)
                    entries.append({"file": os.path.basename(info.path),
                                    "status": "reserialized", "format": info.format,
                                    "schema_version": info.schema_version})
            else:
                shutil.copyfile(info.path, out_path)
                entries.append({"file": os.path.basename(info.path), "status": "verbatim",
                                "format": info.format, "sha256": info.sha256,
                                "size": info.size})
        payload = {
            "source": self.src,
            "crs": self.meta.crs,
            "crs_confirmed": self.meta.crs_confirmed,
            "files": entries,
        }
        # La población NO se toca aquí: un archivo no editado sale verbatim
        # (bytes originales, aunque tenga tiempos 'undefined') y uno editado se
        # re-serializa desde su árbol sin post-proceso implícito (R0/R2). La
        # limpieza de tiempos es una utilidad EXPLÍCITA:
        # `normalize_population_times(src, dst, config_path=...)`.
        if self.journal_report is not None:
            payload["journal"] = self.journal_report
        if enrich:
            enriched = self._enrich_config(out_dir, entries, conn)
            if enriched:
                payload["enriched"] = enriched
        with open(os.path.join(out_dir, "export.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        if conn is not None:
            storage.set_meta(conn, "scenario:last_export", out_dir)
            conn.commit()
        return payload

    # ---------------------------------------------------------------- helpers

    def _merge_session_transit(self, conn: sqlite3.Connection | None) -> bool:
        """Vuelca al árbol las líneas/rutas/salidas NUEVAS del GPKG de sesión.

        La fuente es ``conn`` (el GPKG que pasa el CLI/plugin) o, en su defecto,
        ``self.conn`` (``load(..., out_gpkg=...)``). Sin conexión no hay tablas
        que leer. Solo se añade lo que el árbol NO tiene por id: la línea/ruta/
        salida original se conserva intacta y un segundo export no duplica nada
        (idempotente). Si el escenario no trae ``transitSchedule`` no se crea un
        documento nuevo: el editor necesita las paradas del schedule original
        (`mk_stops` sale de él) y un schedule sin ``transitStops`` no describiría
        la red. Devuelve True si insertó alguna entidad.
        """
        session = conn if conn is not None else self.conn
        doc = self.docs.get("transitSchedule")
        if session is None or not isinstance(doc, TransitScheduleDoc):
            return False
        lines, routes, departures = _session_transit_rows(session)
        if not lines or not routes:
            return False
        if not _merge_transit_entities(doc, lines, routes, departures):
            return False
        doc.info.edited = True
        info = self.meta.files.get(doc.info.name)
        if info is not None:
            info.edited = True
        return True

    def _enrich_config(self, out_dir: str, entries: list[dict],
                       conn: sqlite3.Connection | None) -> list[str]:
        """Post-proceso del config ya escrito (`config_enrich`); [] si no hay config.

        El config puede haber salido verbatim (passthrough) o reserializado; en
        ambos casos se reescribe solo si el enriquecido cambió el XML, y entonces
        la entrada de `export.json` pasa a ``"reserialized"`` sin sha256/tamaño
        (ya no describen los bytes escritos).

        La sesión que aporta tipos/subpoblaciones/modos es la que se pasa a
        `export` o, en su defecto, el GPKG de esta sesión (`self.conn`). Si el
        GPKG no cubre las tres categorías, los hechos se completan con el árbol
        de la población ya cargado (sin re-leer el XML) o, si está liberado o en
        streaming, con una pasada acotada sobre el archivo de planes (ver
        `config_enrich.collect_facts`).
        """
        entry = next((e for e in entries if e.get("format") == "config"), None)
        if entry is None or entry.get("status") not in ("verbatim", "reserialized"):
            return []
        path = os.path.join(out_dir, entry["file"])
        if not os.path.exists(path):
            return []
        session = conn if conn is not None else self.conn
        population = self.docs.get("population")
        population_path = getattr(getattr(population, "info", None), "path", None)
        transit_doc = self.docs.get("transitSchedule")
        network_doc = self.docs.get("network")
        facts = config_enrich.collect_facts(
            session, population_path, population, transit_doc, network_doc)
        enriched, changed = config_enrich.enrich_config_file(path, facts, session)
        if changed:
            info = self.meta.files.get(entry["file"])
            entry.update({"status": "reserialized",
                          "schema_version": getattr(info, "schema_version", None)})
            entry.pop("sha256", None)
            entry.pop("size", None)
        return enriched

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def _original_bytes(path: str) -> bytes:
    """Contenido descomprimido del input (para detectar reserializados no-op)."""
    from .compress import open_binary

    with open_binary(path) as fh:
        return fh.read()


def _same_document(data: bytes, original: bytes) -> bool:
    """¿El documento serializado conserva el contenido original?

    Expat no entrega el whitespace Misc posterior a la raíz, así que la única
    diferencia admitida es ese sufijo (insignificante en XML).
    """
    if data == original:
        return True
    return original.startswith(data) and not original[len(data):].strip()


# ------------------------------------------------------- export de transit
#
# Las líneas/rutas/salidas nuevas las escribe el editor del plugin en las
# tablas ``mk_transit_*`` del GPKG de sesión (ver transit_actions). El export
# las fusiona en el árbol del ``transitSchedule`` original justo antes de
# serializarlo: la línea original no se toca y lo nuevo se añade con la
# estructura que exige ``transitSchedule_v1/v2.dtd``
# (transitLine → transitRoute → transportMode/routeProfile/route/departures).
#
# Qué tabla alimenta qué:
#   mk_transit_lines.id/name/attrs_json  → <transitLine id name> (+ <attributes>)
#   mk_transit_routes.line_id/id/mode    → <transitRoute id>, <transportMode>
#   mk_transit_routes.attrs_json         → route_links → <route><link refId>
#                                          route_profile → <routeProfile><stop>
#   mk_departures.route_id/id/...        → <departures><departure>
#
# R0/R1/R2: el journal de red no cambia (las altas de transit NO son
# undoables: su fuente es la tabla, no ``mk_journal``); el undo/redo y el
# replay de link/node siguen intactos. El merge es idempotente: solo agrega
# ids ausentes del árbol, así exportar dos veces no duplica.

def _json_object(raw: Any) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _session_transit_rows(conn: sqlite3.Connection
                          ) -> tuple[list[dict], list[dict], list[dict]]:
    """Filas (lines, routes, departures) del GPKG, en orden de inserción.

    Un GPKG sin tablas de transporte (escenario sin schedule) devuelve tres
    listas vacías; cualquier otra lectura es SQLite puro, sin PyQGIS.
    """
    try:
        lines = [{"id": row[0], "name": row[1], "attrs_json": row[2]}
                 for row in conn.execute(
                     "SELECT id, name, attrs_json FROM mk_transit_lines"
                     " ORDER BY fid")]
    except sqlite3.Error:
        return [], [], []
    try:
        routes = [{"id": row[0], "line_id": row[1], "mode": row[2],
                   "attrs_json": row[3]}
                  for row in conn.execute(
                      "SELECT id, line_id, mode, attrs_json"
                      " FROM mk_transit_routes ORDER BY fid")]
    except sqlite3.Error:
        routes = []
    try:
        departures = [{"id": row[0], "route_id": row[1], "line_id": row[2],
                       "departure_time": row[3], "attrs_json": row[4]}
                      for row in conn.execute(
                          "SELECT id, route_id, line_id, departure_time,"
                          " attrs_json FROM mk_departures ORDER BY fid")]
    except sqlite3.Error:
        departures = []
    return lines, routes, departures


def _dedent(indent: str) -> str:
    """Indentación de cierre de un nivel (``"\\n    "`` → ``"\\n  "``)."""
    if indent.endswith("  ") and "\n" in indent:
        return indent[:-2]
    return "\n"


def _inner_indent(indent: str) -> str:
    """Indentación de los hijos de un elemento con esa indentación de cierre."""
    if not indent.startswith("\n"):
        return "\n  "
    return indent + "  "


def _append_child(parent: MNode, node: MNode, child_indent: str) -> None:
    """Agrega ``node`` conservando la sangría del cierre de ``parent``.

    Reutiliza el tail del último hijo como indentación de cierre y deja al
    nuevo hijo la indentación de sus hermanos: el XML añadido queda alineado
    con el original sin tocar su contenido (solo whitespace del último tail).
    """
    close = _dedent(child_indent)
    if parent.children:
        last = parent.children[-1]
        if last.tail is not None:
            close = last.tail
            last.tail = child_indent
    elif parent.text is None:
        parent.text = child_indent
    node.tail = close
    parent.children.append(node)


def _attributes_node(extra: dict, inner: str, close: str) -> MNode:
    """``<attributes><attribute name="...">valor</attribute>…</attributes>``."""
    holder = MNode("attributes", text=inner)
    items = sorted(extra.items(), key=lambda item: str(item[0]))
    for index, (name, value) in enumerate(items):
        attribute = MNode("attribute", {"name": str(name)},
                          text="" if value is None else str(value))
        attribute.tail = close if index == len(items) - 1 else inner
        holder.children.append(attribute)
    return holder


def _container_node(tag: str, children: list[MNode], inner: str,
                    close: str) -> MNode:
    """Contenedor (route/routeProfile/departures) con hijos ya construidos."""
    node = MNode(tag)
    if not children:
        return node  # self-closing (<route/>): válido para el DTD
    node.text = inner
    for index, child in enumerate(children):
        child.tail = close if index == len(children) - 1 else inner
        node.children.append(child)
    return node


def _new_transit_line_node(row: dict) -> MNode:
    attrs = {"id": str(row.get("id") or "")}
    name = str(row.get("name") or "").strip()
    if name:
        attrs["name"] = name
    # Los hijos se agregan con `_append_child(line, ..., "\n    ")`.
    return MNode("transitLine", attrs, text="\n    ")


def _new_transit_route_node(row: dict, departures: list[dict]) -> MNode:
    node = MNode("transitRoute", {"id": str(row.get("id") or "")},
                 text="\n      ")
    attrs = _json_object(row.get("attrs_json"))
    links = attrs.pop("route_links", None)
    profile = attrs.pop("route_profile", None)
    if attrs:
        _append_child(node, _attributes_node(attrs, "\n        ", "\n      "),
                      "\n      ")
    mode = str(row.get("mode") or "").strip()
    if mode:
        _append_child(node, MNode("transportMode", text=mode), "\n      ")
    stops = []
    if isinstance(profile, list):
        for entry in profile:
            if not isinstance(entry, dict) or entry.get("refId") in (None, ""):
                continue
            stops.append(MNode("stop", {
                "refId": str(entry["refId"]),
                "departureOffset": str(entry.get("departureOffset") or "00:00:00"),
            }))
    if stops:
        _append_child(node, _container_node("routeProfile", stops,
                                            "\n        ", "\n      "),
                      "\n      ")
    link_nodes = []
    if isinstance(links, list):
        for link_id in links:
            if link_id not in (None, ""):
                link_nodes.append(MNode("link", {"refId": str(link_id)}))
    _append_child(node, _container_node("route", link_nodes,
                                        "\n        ", "\n      "),
                  "\n      ")
    departure_nodes = [_new_departure_node(dep) for dep in departures
                       if str(dep.get("id") or "").strip()
                       and str(dep.get("departure_time") or "").strip()]
    if departure_nodes:
        _append_child(node, _container_node("departures", departure_nodes,
                                            "\n        ", "\n      "),
                      "\n      ")
    return node


def _new_departure_node(row: dict) -> MNode:
    attrs = {"id": str(row.get("id") or ""),
             "departureTime": str(row.get("departure_time") or "")}
    for key, value in sorted(_json_object(row.get("attrs_json")).items()):
        if key in ("id", "departureTime") or value is None:
            continue
        attrs[str(key)] = str(value)
    return MNode("departure", attrs)


def _merge_transit_entities(doc: TransitScheduleDoc, lines: list[dict],
                            routes: list[dict], departures: list[dict]) -> bool:
    """Fusiona filas del GPKG en ``doc``; solo agrega ids ausentes."""
    line_entities = {entity.id: entity for entity in doc.lines}
    routes_by_line: dict[str, list[dict]] = {}
    for row in routes:
        line_id = str(row.get("line_id") or "")
        if line_id and str(row.get("id") or ""):
            routes_by_line.setdefault(line_id, []).append(row)
    departures_by_route: dict[str, list[dict]] = {}
    for row in departures:
        route_id = str(row.get("route_id") or "")
        if route_id:
            departures_by_route.setdefault(route_id, []).append(row)

    known_routes: dict[str, MNode] = {}
    for entity in doc.lines:
        for route_node in entity.node.find_all("transitRoute"):
            known_routes[str(route_node.get("id") or "")] = route_node

    changed = False

    def append_route(line_node: MNode, row: dict) -> None:
        nonlocal changed
        route_id = str(row.get("id") or "")
        route_node = _new_transit_route_node(
            row, departures_by_route.get(route_id, []))
        _append_child(line_node, route_node, line_node.text or "\n    ")
        known_routes[route_id] = route_node
        changed = True

    for row in lines:
        line_id = str(row.get("id") or "")
        if not line_id:
            continue
        pending = [route for route in routes_by_line.get(line_id, [])
                   if str(route.get("id") or "") not in known_routes]
        entity = line_entities.get(line_id)
        if entity is not None:
            for route in pending:
                append_route(entity.node, route)
            continue
        if not pending:
            # Una línea sin transitRoute no describe servicio: no se inventa.
            continue
        line_node = _new_transit_line_node(row)
        extra = _json_object(row.get("attrs_json"))
        if extra:
            _append_child(line_node,
                          _attributes_node(extra, "\n      ", "\n    "),
                          "\n    ")
        _append_child(doc.root, line_node, doc.root.text or "\n  ")
        entity = Entity(line_node, line_id)
        doc.lines.append(entity)
        line_entities[line_id] = entity
        for route in pending:
            append_route(line_node, route)

    # Salidas NUEVAS de rutas que ya existían (ruta nueva ya las trae).
    for route_id, route_node in known_routes.items():
        holder = route_node.find("departures")
        existing = ({str(dep.get("id") or "") for dep in holder.find_all("departure")}
                    if holder is not None else set())
        new_rows = [dep for dep in departures_by_route.get(route_id, [])
                    if str(dep.get("id") or "").strip()
                    and str(dep.get("id") or "") not in existing
                    and str(dep.get("departure_time") or "").strip()]
        if not new_rows:
            continue
        if holder is None:
            holder = _container_node("departures", [], "", "")
            _append_child(route_node, holder, route_node.text or "\n      ")
        inner = holder.text or _inner_indent(route_node.text or "\n      ")
        for dep_row in new_rows:
            _append_child(holder, _new_departure_node(dep_row), inner)
        changed = True

    return changed

