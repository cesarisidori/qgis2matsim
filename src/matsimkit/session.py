"""Sesión de escenario: load → (edición vía journal) → export.

- load: parsea todos los XML del dir (fidelidad expat), crea GPKG con esquema C3,
  registra SRS solo con CRS confirmado (K2), guarda sha256/tamaño de cada input.
  Si se pasa `journal` (GPKG), reaplica sus ediciones sobre el árbol recién cargado.
- export: passthrough verbatim (shutil.copyfile) de archivos no editados + reserialize
  de editados + export.json {verbatim, reserialized, orphans, journal}. Dir nuevo por
  defecto.
- CRS: de config:global.coordinateSystem; confirmación humana = --crs. Sin confirmar,
  sin capas espaciales y export bloqueado (CRS-001 / K2).
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
from typing import Any, Iterable

from . import config_enrich, storage
from .io import classify_root, discover_scenario, file_base_name, load_file
from .io.readers import (_coord, config_rows, facilities_rows, network_rows,
                         population_rows, population_rows_stream, transit_rows)
from .io.writers import write_doc
from .compress import CompressUnavailable, detect_kind
from .io.xmlmini import MNode, ParseError, parse_header, serialize_doc
from .model import (Entity, FileInfo, PopulationDoc, ScenarioMeta, TypedDoc,
                    parse_epsg, sha256_file)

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


class Scenario:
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
        # (person/facility/transitLine/module) queda para el export.
        applied = 0
        deferred = 0
        ignored: list[dict] = []
        for entry in storage.journal_read(conn):
            if _JOURNAL_FORMATS.get(entry["entity_type"]) != "network":
                deferred += 1
                continue
            try:
                reason = sc._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una entrada corrupta no aborta
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                applied += 1
            else:
                ignored.append({"gid": entry["gid"],
                                "entity_type": entry["entity_type"],
                                "entity_id": entry["entity_id"],
                                "reason": reason})
        # `ignored` viaja al handler: una entrada descartada deja el GPKG
        # desincronizado del journal y el usuario debe saberlo, no reportarlo
        # como un split «a medias» sin motivo.
        sc.journal_report = {"applied": applied, "deferred": deferred,
                             "ignored": ignored}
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
                                           {k: row[k] for k in ("id", "x", "y")}, geom)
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
                                           {k: row[k] for k in ("id", "x", "y")}, geom)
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
                                           {k: row[k] for k in ("id", "x", "y", "name")}, geom)
                elif kind == "transit_line":
                    storage.insert_feature(conn, "mk_transit_lines", row["id"],
                                           {"id": row["id"], "name": row["name"]})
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

    # ---------------------------------------------------------------- edición

    def _locate(self, fmt: str, entity_id: str):
        """(doc, entidad) por formato/id; (None, None) si no existe."""
        doc = self.docs.get(fmt)
        if doc is None:
            return None, None
        if fmt == "network":
            entity = doc.links.get(entity_id) or doc.nodes.get(entity_id)
        elif fmt == "facilities":
            entity = next((e for e in doc.facilities if e.id == entity_id), None)
        elif fmt == "population":
            # En streaming no hay nodos de persona que editar (población read-only).
            entity = None if getattr(doc, "streamed", False) else next(
                (e for e in doc.persons if e.id == entity_id), None)
        elif fmt == "transitSchedule":
            entity = doc.stops.get(entity_id) or next(
                (l for l in doc.lines if l.id == entity_id), None)
        else:
            entity = None
        return doc, entity

    def edit_attr(self, fmt: str, entity_id: str, attr: str, value: str,
                  group_id: str = "edit") -> bool:
        """Edita un atributo de entidad vía journal (C9): before/after + SAVEPOINT."""
        doc = self.docs.get(fmt)
        if doc is None:
            return False
        if fmt == "config":
            return self._edit_config(doc, entity_id, attr, value, group_id)
        doc, entity = self._locate(fmt, entity_id)
        if entity is None:
            return False
        before = dict(entity.node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            entity.set(attr, value)
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, doc.entity_type,
                                       entity_id, before, dict(entity.node.attrs))
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    def _edit_config(self, doc, module_id: str, attr: str, value: str,
                     group_id: str) -> bool:
        """config: `param:<name>` journaliza el <param> afectado (no el <module>)."""
        module = doc.modules.get(module_id)
        if module is None:
            return False
        if attr.startswith("param:"):
            name = attr[len("param:"):]
            param = _find_param(module, name)
            before = dict(param.attrs) if param is not None else None
            with storage.transactional(self.conn) if self.conn else _null_ctx():
                if param is None:
                    param = MNode("param", {"name": name, "value": value})
                    module.children.append(param)
                else:
                    param.attrs["value"] = value
                if self.conn is not None:
                    storage.journal_append(self.conn, group_id, "module", module_id,
                                           before, dict(param.attrs))
                    storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        else:
            before = dict(module.attrs)
            with storage.transactional(self.conn) if self.conn else _null_ctx():
                module.attrs[attr] = value
                if self.conn is not None:
                    storage.journal_append(self.conn, group_id, "module", module_id,
                                           before, dict(module.attrs))
                    storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        doc.info.edited = True
        return True

    # ------------------------------------------------------------- altas (F5.3)

    def add_node(self, entity_id: str, attrs: dict, group_id: str = "edit") -> bool:
        """Alta de un ``<node>`` vía journal (F5.3).

        ``attrs`` usa los NOMBRES DE COLUMNA de ``mk_nodes``: ``x``/``y``
        obligatorios y parseables (``id`` va en ``entity_id`` y se ignora si
        viene; el resto de columnas pasan tal cual). Rechaza (``False``, sin
        escribir nada) un id duplicado o coordenadas ausentes/inválidas. Al
        crear journaliza la CREACIÓN con ``before=None`` dentro de
        ``transactional`` (el undo del grupo la elimina) y muta el árbol
        vivo, así el export incluye el ``<node>`` solo.
        """
        return self._add_entity("node", entity_id, attrs, group_id)

    def add_link(self, entity_id: str, attrs: dict, group_id: str = "edit") -> bool:
        """Alta de un ``<link>`` vía journal (F5.3).

        ``attrs`` usa los NOMBRES DE COLUMNA de ``mk_links``: ``from_id``/
        ``to_id`` obligatorios y existentes en la red, length/freespeed/
        capacity/permlanes (si vienen) parseables a float, ``modes``
        opcional (``id`` va en ``entity_id``). Rechaza (``False``, sin
        escribir nada) un id duplicado, un extremo inexistente o un número
        inválido; journaliza con ``before=None`` igual que `add_node`.
        """
        return self._add_entity("link", entity_id, attrs, group_id)

    def _add_entity(self, etype: str, entity_id: str, attrs: dict,
                    group_id: str) -> bool:
        """Alta común de nodo/link: valida, muta el árbol y journaliza.

        Si el id lo dejó libre un borrado de ESTA sesión, consume el stash y
        reinserta en su posición/orden originales (mismo camino que el replay):
        delete+add del mismo id deja el árbol vivo idéntico al replay desde
        cero, requisito para que el export directo y el del CLI coincidan.
        """
        doc = self.docs.get("network")
        if doc is None:
            return False
        container = doc.root.find("links" if etype == "link" else "nodes")
        if container is None:
            return False
        registry = doc.links if etype == "link" else doc.nodes
        if entity_id in registry:
            return False
        if etype == "link":
            from_id, to_id = attrs.get("from_id"), attrs.get("to_id")
            if from_id not in doc.nodes or to_id not in doc.nodes:
                return False
            for column in ("length", "freespeed", "capacity", "permlanes"):
                if column in attrs and not _float_ok(attrs[column]):
                    return False
        else:
            x, y = attrs.get("x"), attrs.get("y")
            if x is None or y is None or not (_float_ok(x) and _float_ok(y)):
                return False
        xml_attrs: dict[str, str] = {"id": str(entity_id)}
        for column, value in attrs.items():
            if column == "id" or value is None:
                continue
            xml_attrs[_CREATE_ATTR_MAP.get(column, column)] = str(value)
        # Un delete_link + add_link del MISMO id en la misma sesión debe dejar
        # el árbol vivo igual que el replay desde cero: ambas vías consumen el
        # stash y reinsertan en la posición/orden originales (no al final).
        stash = self._removed_entities.pop((etype, entity_id), None)
        node = (_restore_entity(stash, etype, xml_attrs) if stash is not None
                else _append_entity(container, etype, xml_attrs))
        registry[entity_id] = Entity(node, entity_id)
        doc.info.edited = True
        if self.conn is not None:
            with storage.transactional(self.conn):
                storage.journal_append(self.conn, group_id, etype, entity_id,
                                       None, dict(xml_attrs))
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        return True

    # ------------------------------------------------- bajas y cortes (F5.4)

    def delete_link(self, entity_id: str, group_id: str = "edit") -> bool:
        """Baja de un ``<link>`` PREEXISTENTE vía journal (F5.4).

        Devuelve ``False`` (sin escribir nada) si el link no existe. Si existe,
        journaliza el BORRADO (``before=attrs actuales``, ``after=None``) y
        quita la entidad del árbol vivo en la MISMA transacción, así que el
        undo del grupo la recrea con sus attrs y el replay del export la
        aplica igual. Es la pieza que faltaba para editar topología: hasta
        0.9.3 solo se journalizaban altas.

        La baja conserva la POSICIÓN del nodo en el contenedor (ver
        `_replay_delete`): recrear el link al final cambiaría el orden del XML
        y el undo dejaría de ser byte-idéntico.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            return False
        entity = doc.links.get(entity_id)
        if entity is None:
            return False
        before = dict(entity.node.attrs)
        with storage.transactional(self.conn) if self.conn else _null_ctx():
            if self.conn is not None:
                storage.journal_append(self.conn, group_id, "link", entity_id,
                                       before, None)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
            reason = self._replay_delete("link", entity_id)
        if reason is not None:  # imposible tras comprobar que existe
            raise RuntimeError(f"no se pudo borrar '{entity_id}': {reason}")
        return True

    def split_link(self, link_id: str, node_id: str, x, y, second_id: str,
                   length_first, length_second, group_id: str = "edit",
                   create_node: bool = True) -> dict:
        """Divide un link en dos mitades alrededor de un nodo (F5.4).

        El link original se BORRA y se recrean dos mitades: la mitad-1
        conserva el id y el extremo ``from`` originales; la mitad-2 toma
        ``second_id`` y el extremo ``to`` original; ambas heredan el resto de
        attrs (freespeed/capacity/modes/permlanes). Las longitudes se reparten
        sobre el punto de corte que calcula el plugin (proporción sobre la
        longitud DECLARADA, no la geométrica).

        ``create_node=True`` da de alta ``<node id=node_id x=... y=...>``;
        ``create_node=False`` REUSA un nodo existente (corte pegado a un
        extremo o a una intersección ya modelada).

        Valida todo ANTES de escribir: link inexistente, ids de nodo/mitad
        ocupados, coordenadas o longitudes no numéricas/≤ 0 lanzan
        ``ValueError`` con el motivo, y el journal/árbol quedan intactos. La
        ejecución journaliza (en una sola transacción, en este orden) el
        borrado, el alta del nodo y las altas de ambas mitades, y muta el
        árbol vivo en el MISMO orden. Devuelve ``{"node_id", "first_id",
        "second_id"}``.
        """
        doc = self.docs.get("network")
        if not (isinstance(doc, TypedDoc) and doc.format == "network"):
            raise ValueError(
                "la sesión no tiene la red cargada: el corte requiere "
                "Scenario.edit_session sobre un GPKG de sesión.")
        if link_id not in doc.links:
            raise ValueError(
                f"el link '{link_id}' no existe en la red; no hay nada que dividir.")

        self._split_number(x, "la coordenada x")
        self._split_number(y, "la coordenada y")
        first = self._split_number(length_first, "la longitud de la mitad 1")
        second = self._split_number(length_second, "la longitud de la mitad 2")
        if first <= 0 or second <= 0:
            raise ValueError(
                "las longitudes de ambas mitades deben ser > 0: el punto de "
                "corte cayó sobre un extremo del link; elige un punto interno.")
        if create_node:
            if node_id in doc.nodes:
                raise ValueError(
                    f"el nodo '{node_id}' ya existe en la red; elige otro id o "
                    "reutiliza ese nodo (create_node=False).")
        elif node_id not in doc.nodes:
            raise ValueError(
                f"create_node=False exige que el nodo '{node_id}' exista en la red.")
        if second_id in doc.links:
            raise ValueError(
                f"el id '{second_id}' de la segunda mitad ya existe en la red.")

        entity = doc.links[link_id]
        attrs = dict(entity.node.attrs)
        if not attrs.get("from") or not attrs.get("to"):
            raise ValueError(
                f"el link '{link_id}' no declara from/to; no se puede dividir.")
        if not create_node and node_id in (attrs.get("from"), attrs.get("to")):
            raise ValueError(
                f"el nodo de corte '{node_id}' es un extremo del link "
                f"'{link_id}': produciría un self-loop (from==to) o una mitad "
                "de longitud 0. Elige un punto INTERIOR del trazado.")
        first_attrs = dict(attrs)
        first_attrs["id"] = str(link_id)
        first_attrs["to"] = str(node_id)
        first_attrs["length"] = str(length_first)
        second_attrs = dict(attrs)
        second_attrs["id"] = str(second_id)
        second_attrs["from"] = str(node_id)
        second_attrs["length"] = str(length_second)
        node_attrs = {"id": str(node_id), "x": str(x), "y": str(y)}

        entries: list[tuple[str, str, dict | None, dict | None]] = [
            ("link", link_id, attrs, None),
        ]
        if create_node:
            entries.append(("node", node_id, None, node_attrs))
        entries.append(("link", link_id, None, first_attrs))
        entries.append(("link", str(second_id), None, second_attrs))

        with storage.transactional(self.conn) if self.conn else _null_ctx():
            # árbol primero (mismo orden que el journal); la validación previa
            # garantiza que ninguna reaplicación rebote.
            for etype, eid, before, after in entries:
                reason = (self._replay_delete(etype, eid) if after is None
                          else self._replay_entry(
                              {"entity_type": etype, "entity_id": eid,
                               "before": before, "after": after}))
                if reason is not None:
                    raise RuntimeError(
                        f"no se pudo aplicar el corte en el árbol ({eid}): {reason}")
            if self.conn is not None:
                for etype, eid, before, after in entries:
                    storage.journal_append(self.conn, group_id, etype, eid,
                                           before, after)
                storage.set_meta(self.conn, f"file:{doc.info.name}:edited", "1")
        return {"node_id": str(node_id), "first_id": str(link_id),
                "second_id": str(second_id)}

    @staticmethod
    def _split_number(value, label: str) -> float:
        """Coordenada/longitud del corte como float finito, o ValueError."""
        try:
            number = float(str(value))
        except (TypeError, ValueError):
            raise ValueError(f"{label} '{value}' no es un número.") from None
        if not math.isfinite(number):
            raise ValueError(f"{label} '{value}' no es un número finito.")
        return number

    # ------------------------------------------------------- undo / redo

    def undo_group(self, group_id: str) -> dict:
        """Revierte las entradas del journal con ese ``group_id`` (F5.2).

        Recorre las entradas del grupo de la última a la primera y, por cada
        una, journaliza una REVERSIÓN (before/after intercambiados) y la aplica
        sobre el árbol en vivo: el replay del export conserva el estado
        deshecho (R2) porque la reversión es una entrada más del journal.
        Eliminar un ``<param>`` creado por la edición se journaliza con
        ``value=None`` y la replay lo interpreta como borrado.

        Requiere sesión con GPKG (`edit_session`); sobre escenario sin conexión
        lanza ValueError. Devuelve ``{"reverted": n, "skipped": [...]}``; los
        skips (entidad inexistente, JSON roto) NUNCA abortan el lote.
        """
        if self.conn is None:
            raise ValueError(
                "undo_group requiere una sesión de edición con GPKG "
                "(Scenario.edit_session); un escenario sin conexión no tiene "
                "journal que deshacer.")
        entries = [e for e in storage.journal_read(self.conn)
                   if e["group_id"] == group_id]
        reverted = 0
        skipped: list[dict] = []
        for entry in reversed(entries):
            reversal = self._reversal_entry(entry)
            if reversal is None:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": "sin estado previo registrable"})
                continue
            try:
                reason = self._replay_entry(reversal)
            except Exception as exc:  # noqa: BLE001 - una reversión rota no aborta el lote
                reason = f"error al revertir: {exc}"
            if reason is None:
                with storage.transactional(self.conn):
                    storage.journal_append(self.conn, f"undo:{group_id}",
                                           entry["entity_type"], entry["entity_id"],
                                           reversal["before"], reversal["after"])
                reverted += 1
            else:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": reason})
        return {"reverted": reverted, "skipped": skipped}

    def redo_group(self, group_id: str) -> dict:
        """Reaplica en orden original las entradas de ese ``group_id``.

        Complemento de `undo_group`: tras deshacer, vuelve a aplicar las
        entradas ORIGINALES del grupo (primera→última) y journaliza cada
        reaplicación, así el replay del export también reproduce el rehacer.
        Reaplicar un grupo que nunca se deshizo es un no-op en los datos
        (reescribe los mismos valores) pero añade entradas al journal.
        """
        if self.conn is None:
            raise ValueError(
                "redo_group requiere una sesión de edición con GPKG "
                "(Scenario.edit_session).")
        entries = [e for e in storage.journal_read(self.conn)
                   if e["group_id"] == group_id]
        reapplied = 0
        skipped: list[dict] = []
        for entry in entries:
            if entry["after"] is None:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": "after ausente o inválido"})
                continue
            try:
                reason = self._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una reaplicación rota no aborta el lote
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                with storage.transactional(self.conn):
                    storage.journal_append(self.conn, f"redo:{group_id}",
                                           entry["entity_type"], entry["entity_id"],
                                           entry["before"], entry["after"])
                reapplied += 1
            else:
                skipped.append({"gid": entry["gid"], "entity_id": entry["entity_id"],
                                "reason": reason})
        return {"reapplied": reapplied, "skipped": skipped}

    @staticmethod
    def _reversal_entry(entry: dict) -> dict | None:
        """Entrada de journal que revierte una operación, o ``None`` si no hay
        estado previo registrable (before sin dict y sin param que borrar)."""
        before, after = entry["before"], entry["after"]
        if entry["entity_type"] == "module":
            name = (after or {}).get("name") or (before or {}).get("name")
            if not name:
                return None
            if before is None:
                # el <param> no existía: la reversión lo elimina (value=None)
                return {"entity_type": "module", "entity_id": entry["entity_id"],
                        "before": after, "after": {"name": name, "value": None}}
            return {"entity_type": "module", "entity_id": entry["entity_id"],
                    "before": after, "after": dict(before)}
        if entry["entity_type"] in ("link", "node") and before is None \
                and isinstance(after, dict):
            # alta: la reversión es el BORRADO de la entidad (after=None);
            # `_replay_entry` lo interpreta como tal.
            return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                    "before": after, "after": None}
        if not isinstance(before, dict):
            return None
        return {"entity_type": entry["entity_type"], "entity_id": entry["entity_id"],
                "before": after, "after": dict(before)}

    def sync_links_table(self) -> int:
        """Reescribe ``mk_links`` del GPKG de sesión desde la red cargada.

        El registro de ediciones sincroniza vía `commitChanges` de QGIS; undo/
        redo no pasan por el buffer, así que la tabla se reescribe aquí (mismo
        camino que `_fill_gpkg`: filas de `network_rows` + geometría de
        nodos). Devuelve el número de links reescritos.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_links")
        count = 0
        for kind, row in network_rows(net):
            if kind != "link":
                continue
            coords = None
            if srs_id:
                a = net.nodes.get(row["from_id"])
                b = net.nodes.get(row["to_id"])
                if a and b:
                    # Misma convención que el import (`readers._coord`): una
                    # coordenada basura da NaN y la fila se escribe igual, en
                    # vez de reventar el sync y dejar el journal a medias.
                    coords = [(_coord(a.node.get("x")), _coord(a.node.get("y"))),
                              (_coord(b.node.get("x")), _coord(b.node.get("y")))]
            geom = storage.line_blob(coords, srs_id) if coords else None
            storage.insert_feature(self.conn, "mk_links", row["id"], row, geom)
            count += 1
        return count

    def sync_nodes_table(self) -> int:
        """Reescribe ``mk_nodes`` del GPKG de sesión desde la red cargada.

        Espejo de `sync_links_table` para el otro lado del corte: undo/redo y
        `split_link` mutan el árbol sin pasar por el buffer de QGIS, así que la
        fila del nodo nuevo (o la que desaparece al deshacer) solo llega al
        GPKG reescribiendo la tabla. La geometría es el point del nodo, con el
        MISMO srs_id que usan los links (`meta.crs` confirmado; sin CRS no hay
        capa espacial). No hace commit: el caller decide, igual que en
        `sync_links_table`. Devuelve el número de nodos reescritos.
        """
        net = self.docs.get("network")
        if self.conn is None or not (isinstance(net, TypedDoc)
                                     and net.format == "network"):
            return 0
        srs_id = parse_epsg(self.meta.crs) if self.meta.crs_confirmed else None
        self.conn.execute("DELETE FROM mk_nodes")
        count = 0
        for kind, row in network_rows(net):
            if kind != "node":
                continue
            geom = (storage.point_blob(row["x"], row["y"], srs_id)
                    if srs_id else None)
            storage.insert_feature(
                self.conn, "mk_nodes", row["id"],
                {key: row[key] for key in ("id", "x", "y")}, geom)
            count += 1
        return count

    def rollback_journal_since(self, gid: int) -> None:
        """Descarta y revierte las entradas del journal posteriores a ``gid``.

        Semántica LIFO: las revierte de la ÚLTIMA a la PRIMERA con
        `_reversal_entry` + `_replay_entry`, **sin journalizar** las
        reversiones (no deben quedar en el journal: el objetivo es que el
        estado quede EXACTAMENTE como antes del intento fallido), y luego
        borra las filas ``gid > gid`` en bloque + commit. Uso exclusivo del
        corte fallido (`split_logic.apply_split`): si el sync de tablas revienta
        tras journalizar el split, sin esto un reintento encontraría el link
        ya borrado y destruiría una mitad.

        Una reversión que no se pueda aplicar no aborta la limpieza: se salta
        para que el DELETE siempre corra (dejar las filas en el journal sería
        peor: el próximo replay las aplicaría sobre un árbol ya revertido).
        """
        if self.conn is None:
            raise ValueError(
                "rollback_journal_since requiere una sesión de edición con "
                "GPKG (Scenario.edit_session).")
        entries = [e for e in storage.journal_read(self.conn) if e["gid"] > gid]
        for entry in reversed(entries):
            reversal = self._reversal_entry(entry)
            if reversal is None:
                continue
            try:
                self._replay_entry(reversal)
            except Exception:  # noqa: BLE001 - la limpieza del journal manda
                continue
        self.conn.execute("DELETE FROM mk_journal WHERE gid > ?", (gid,))
        self.conn.commit()

    # ---------------------------------------------------------------- replay

    def replay_journal(self, conn: sqlite3.Connection) -> dict:
        """Reaplica el journal sobre el escenario recién cargado (export CLI).

        Las entradas obsoletas (entidad/attr inexistente, JSON roto) se ignoran y
        quedan registradas en `journal_report`; nunca abortan el replay.
        """
        applied = 0
        ignored: list[dict] = []
        for entry in storage.journal_read(conn):
            try:
                reason = self._replay_entry(entry)
            except Exception as exc:  # noqa: BLE001 - una entrada corrupta no aborta el replay
                reason = f"error al reaplicar: {exc}"
            if reason is None:
                applied += 1
            else:
                ignored.append({"gid": entry["gid"], "entity_type": entry["entity_type"],
                                "entity_id": entry["entity_id"], "reason": reason})
        self.journal_report = {"applied": applied, "ignored": ignored}
        return self.journal_report

    def _replay_entry(self, entry: dict) -> str | None:
        """Aplica una entrada; devuelve None si aplicó o el motivo del descarte."""
        etype = entry["entity_type"]
        eid = entry["entity_id"]
        before = entry["before"] or {}
        after = entry["after"]
        if etype in ("link", "node"):
            if after is None:
                # BORRADO (reversión de una alta): quitar la entidad.
                if not isinstance(before, dict):
                    return "after ausente o inválido"
                return self._replay_delete(etype, eid)
            if not before and isinstance(after, dict):
                # CREACIÓN (alta del journal): crear si aún no existe; si ya
                # existe cae al camino normal de edición (reescritura de attrs).
                # `not before` cubre before=None y before={} (sin estado previo).
                doc = self.docs.get("network")
                if doc is None:
                    return "red no cargada"
                registry = doc.links if etype == "link" else doc.nodes
                if eid not in registry:
                    container = doc.root.find("links" if etype == "link" else "nodes")
                    if container is None:
                        return "contenedor inexistente"
                    if etype == "link" and (after.get("from") not in doc.nodes
                                            or after.get("to") not in doc.nodes):
                        return "nodo from/to inexistente"
                    stash = self._removed_entities.pop((etype, eid), None)
                    if stash is not None:
                        # Recreación de algo que se borró antes en este mismo
                        # replay (undo del delete de un split): reinsertar en su
                        # posición y orden de attrs conserva el XML original.
                        node = _restore_entity(stash, etype, dict(after))
                    else:
                        node = _append_entity(container, etype, dict(after))
                    registry[eid] = Entity(node, eid)
                    doc.info.edited = True
                    return None
        if not isinstance(after, dict):
            return "after ausente o inválido"
        if etype == "module":
            doc = self.docs.get("config")
            module = doc.modules.get(eid) if getattr(doc, "format", None) == "config" else None
            if module is None:
                return "módulo inexistente"
            name = after.get("name") or before.get("name")
            if name and "value" in after:
                param = _find_param(module, name)
                if param is not None and after["value"] is None:
                    # reversión de un <param> creado por la edición: borrarlo
                    module.children.remove(param)
                    doc.info.edited = True
                    return None
                if param is None:
                    param = MNode("param", {"name": name})
                    module.children.append(param)
                param.attrs["value"] = after["value"]
            elif name:
                for key, val in after.items():
                    if before.get(key) != val:
                        module.attrs[key] = val
            else:
                return "param sin nombre"
            doc.info.edited = True
            return None
        fmt = _JOURNAL_FORMATS.get(etype)
        if fmt is None:
            return f"entity_type desconocido '{etype}'"
        doc, entity = self._locate(fmt, eid)
        if entity is None:
            return "entidad inexistente"
        for key, val in after.items():
            if before.get(key) != val:
                entity.set(key, val)
        doc.info.edited = True
        return None

    def _replay_delete(self, etype: str, eid: str) -> str | None:
        """Replay de un BORRADO (reversión de una alta): idempotente.

        Quitar una entidad que ya no existe no es error (devuelve None): la
        entrada del journal puede reaplicarse tras un replay parcial.
        """
        doc = self.docs.get("network")
        if doc is None:
            return "red no cargada"
        entity = (doc.links if etype == "link" else doc.nodes).pop(eid, None)
        if entity is None:
            return None
        container = doc.root.find("links" if etype == "link" else "nodes")
        if container is not None:
            try:
                index = container.children.index(entity.node)
            except ValueError:
                index = len(container.children)
            container.children.remove(entity.node)
            # guarda posición/attrs: una creación posterior con el mismo id
            # (mitad-1 del split o undo de un delete) restaura el XML exacto.
            self._removed_entities[(etype, eid)] = (container, index, entity.node)
        doc.info.edited = True
        return None

    # ---------------------------------------------------------------- export

    def export(self, out_dir: str, formats: Iterable[str] | None = None,
               overwrite: bool = False, conn: sqlite3.Connection | None = None,
               enrich: bool = True) -> dict:
        """Export con passthrough R0 + reserialize de editados + export.json.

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
        # Normalize population times after export to fix PlanRouter "Undefined time"
        # Only when enrich=True (R0 fidelity requires byte-identical when enrich=False)
        if enrich:
            pop_entry = next((e for e in entries if e.get("format") == "population"), None)
            if pop_entry:
                pop_path = os.path.join(out_dir, pop_entry["file"])
                if os.path.exists(pop_path) and not pop_path.endswith((".gz", ".zst", ".bz2")):
                    changed, norm_notes = _normalize_population_times(pop_path)
                    if changed:
                        # Update entry status if it was verbatim
                        if pop_entry.get("status") == "verbatim":
                            pop_entry["status"] = "reserialized"
                            pop_entry.pop("sha256", None)
                            pop_entry.pop("size", None)
                            pop_entry["schema_version"] = pop_entry.get("schema_version")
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


# entity_type del journal → formato del doc (replay)
_JOURNAL_FORMATS = {
    "link": "network", "node": "network", "person": "population",
    "facility": "facilities", "transitLine": "transitSchedule",
}


#: Columnas mk_* de altas cuyo atributo XML cambia de nombre.
_CREATE_ATTR_MAP = {"from_id": "from", "to_id": "to"}
def _normalize_population_times(pop_path: str) -> tuple[bool, list[str]]:
    """Normaliza tiempos 'undefined' en population.xml para que PlanRouter no falle.

    Reemplaza 'undefined' en end_time, start_time, max_dur, dep_time, trav_time
    con valores validos o elimina el atributo. Devuelve (cambio, notas).

    Además, infiere tiempos faltantes para completar la cadena temporal:
    - activity end_time = siguiente leg dep_time (si existe)
    - activity max_dur = typicalDuration del config (si no hay end_time)
    - leg trav_time = siguiente activity start_time - leg dep_time (si existe start_time)
    - leg trav_time = default 00:10:00 (si no hay siguiente activity start_time)
    - activity start_time = anterior leg dep_time + trav_time (si falta)
    """
    import xml.etree.ElementTree as ET
    from datetime import datetime, timedelta
    
    tree = ET.parse(pop_path)
    root = tree.getroot()
    changed = False
    notes = []

    for person in root.findall("person"):
        for plan in person.findall("plan"):
            activities = list(plan.findall("activity"))
            legs = list(plan.findall("leg"))

            # First pass: remove 'undefined' values
            for activity in activities:
                for attr in ("end_time", "start_time", "max_dur"):
                    val = activity.get(attr)
                    if val == "undefined":
                        activity.attrib.pop(attr, None)
                        changed = True
                        notes.append("person {}: activity {} {}='undefined' removido".format(
                            person.get('id'), activity.get('type'), attr))

            for leg in legs:
                for attr in ("dep_time", "trav_time"):
                    val = leg.get(attr)
                    if val == "undefined":
                        leg.attrib.pop(attr, None)
                        changed = True
                        notes.append("person {}: leg {} {}='undefined' removido".format(
                            person.get('id'), leg.get('mode'), attr))

            # Second pass: infer missing times
            for i, activity in enumerate(activities):
                # activity end_time = next leg dep_time
                if i < len(legs):
                    leg = legs[i]
                    dep_time = leg.get("dep_time")
                    if dep_time and not activity.get("end_time") and not activity.get("max_dur"):
                        activity.attrib["end_time"] = dep_time
                        changed = True
                        notes.append("person {}: activity {} end_time inferido='{}' desde siguiente leg dep_time".format(
                            person.get('id'), activity.get('type'), dep_time))
                
                # If still no end_time/max_dur, add typicalDuration from config
                # ONLY if this activity has a next leg (not the last activity)
                # For the last activity, PlanRouter can infer end-of-plan
                if not activity.get("end_time") and not activity.get("max_dur"):
                    # Only add max_dur if this activity has a next leg (i < len(legs))
                    if i < len(legs):
                        act_type = activity.get("type")
                        if act_type == "home":
                            activity.attrib["max_dur"] = "43200"
                            changed = True
                            notes.append("person {}: activity {} max_dur='43200' (typicalDuration home)".format(
                                person.get('id'), act_type))
                        elif act_type == "work":
                            activity.attrib["max_dur"] = "28800"
                            changed = True
                            notes.append("person {}: activity {} max_dur='28800' (typicalDuration work)".format(
                                person.get('id'), act_type))

            # leg trav_time inference
            for i, leg in enumerate(legs):
                dep_time = leg.get("dep_time")
                trav_time_set = False
                
                if i + 1 < len(activities):
                    next_act = activities[i + 1]
                    start_time = next_act.get("start_time")
                    if start_time and dep_time and not leg.get("trav_time"):
                        # Parse times and compute difference
                        try:
                            dep = datetime.strptime(dep_time, "%H:%M:%S")
                            start = datetime.strptime(start_time, "%H:%M:%S")
                            diff = start - dep
                            if diff.total_seconds() > 0:
                                trav = str(diff).split(".")[0]  # HH:MM:SS format
                                leg.attrib["trav_time"] = trav
                                changed = True
                                trav_time_set = True
                                notes.append("person {}: leg {} trav_time inferido='{}' (dep={}, next start={})".format(
                                    person.get('id'), leg.get('mode'), trav, dep_time, start_time))
                        except ValueError:
                            pass
                
                # Default trav_time if still missing and dep_time exists
                if dep_time and not leg.get("trav_time"):
                    leg.attrib["trav_time"] = "00:10:00"
                    changed = True
                    notes.append("person {}: leg {} trav_time default='00:10:00' (no siguiente activity start_time o no se pudo inferir)".format(
                        person.get('id'), leg.get('mode')))

            # activity start_time inference (from previous leg)
            for i, activity in enumerate(activities):
                if i > 0 and i - 1 < len(legs):
                    prev_leg = legs[i - 1]
                    dep_time = prev_leg.get("dep_time")
                    trav_time = prev_leg.get("trav_time")
                    if dep_time and trav_time and not activity.get("start_time"):
                        try:
                            dep = datetime.strptime(dep_time, "%H:%M:%S")
                            trav = datetime.strptime(trav_time, "%H:%M:%S") - datetime(1900, 1, 1)
                            start = dep + trav
                            start_str = start.strftime("%H:%M:%S")
                            activity.attrib["start_time"] = start_str
                            changed = True
                            notes.append("person {}: activity {} start_time inferido='{}' (prev dep={} + trav={})".format(
                                person.get('id'), activity.get('type'), start_str, dep_time, trav_time))
                        except ValueError:
                            pass

    if changed:
        # Preserve original DOCTYPE before rewriting
        import re
        original_doctype = None
        with open(pop_path, 'r', encoding='utf-8') as f:
            first_lines = ''.join([f.readline() for _ in range(3)])
            match = re.search(r'<!DOCTYPE population SYSTEM "([^"]+)"', first_lines)
            if match:
                original_doctype = match.group(1)
        
        tree.write(pop_path, encoding="utf-8", xml_declaration=True)
        
        # Re-add DOCTYPE preserving original version
        with open(pop_path, "r+", encoding="utf-8") as f:
            content = f.read()
            if not content.startswith("<?xml"):
                pass
            if "<!DOCTYPE" not in content:
                lines = content.split("\n")
                if lines[0].startswith("<?xml"):
                    if original_doctype:
                        doctype_line = f'<!DOCTYPE population SYSTEM "{original_doctype}">'
                    else:
                        doctype_line = '<!DOCTYPE population SYSTEM "http://www.matsim.org/files/dtd/population_v6.dtd">'
                    lines.insert(1, doctype_line)
                    f.seek(0)
                    f.write("\n".join(lines))
                    f.truncate()
    return changed, notes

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


class _null_ctx:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False
