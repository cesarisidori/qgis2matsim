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
conserva la fachada pública. La materialización del GPKG (red/facilities/
transit/config/población) y el streaming de población persona a persona viven
en `matsimkit.session_gpkg` (`_ScenarioGpkgMixin`, compuesto en `Scenario`);
la API de streaming (`should_stream_population`, `estimated_uncompressed_bytes`
y las constantes) se re-exporta aquí para conservar los imports históricos.
La limpieza explícita de tiempos de población vive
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
from .io import discover_scenario, file_base_name, load_file
from .io.writers import write_doc
from .io.xmlmini import MNode, serialize_doc
from .journal import (JournalMixin, _existing_gpkg_state,
                      _journal_has_person_edits)
from .model import (FileInfo, ScenarioMeta, TransitScheduleDoc, TypedDoc,
                    parse_epsg, sha256_file)
from .population_times import (_normalize_population_times,
                               normalize_population_times)  # noqa: F401 - API
from .session_gpkg import (_ScenarioGpkgMixin, STREAM_POPULATION_MB,
                           XML_EXPANSION_FACTOR, estimated_uncompressed_bytes,
                           should_stream_population)  # noqa: F401 - API






class ExportBlocked(RuntimeError):
    pass

class Scenario(_ScenarioGpkgMixin, JournalMixin):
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
                # Carpeta del proyecto movida: las rutas absolutas de la
                # meta quedaron viejas, pero el project.json hermano usa
                # rutas relativas y sigue resolviendo (modo proyecto).
                from .project_session import network_path_for_gpkg

                relocated = network_path_for_gpkg(gpkg)
                if relocated:
                    paths.append(relocated)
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
            # Facilities: necesarias para el journal de facilities (F5.2
            # Camino 2). Un parseo que falla NO mata la sesión de red: las
            # operaciones de facilities devolverán "no cargadas" y el export
            # seguirá aplicando su journal con la carga completa.
            fac_paths = []
            for (key,) in conn.execute(
                    "SELECT key FROM mk_scenario_meta"
                    " WHERE key LIKE '%:format' AND value = 'facilities'"
                ).fetchall():
                path = storage.get_meta(conn, f"{key[:-7]}:path")
                if path and os.path.exists(path):
                    fac_paths.append(path)
            for path in fac_paths:
                try:
                    doc = load_file(path, meta)
                except Exception:  # noqa: BLE001 - la red manda; facilities sin doc
                    continue
                sc.docs[doc.format] = doc
            # migración de columnas nuevas (mk_facilities.link_id, F5.2):
            # un GPKG de una versión anterior se actualiza al abrir en modo
            # edición; las lecturas puras no tocan el esquema.
            storage.ensure_columns(conn)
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
                original = (_original_bytes(info.path)
                            if os.path.exists(info.path) else None)
                if original is not None and _same_document(data, original):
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
        """Vuelca al árbol las paradas/líneas/rutas/salidas del GPKG de sesión.

        La fuente es ``conn`` (el GPKG que pasa el CLI/plugin) o, en su defecto,
        ``self.conn`` (``load(..., out_gpkg=...)``). Sin conexión no hay tablas
        que leer. Solo se añade lo que el árbol NO tiene por id: la parada/
        línea/ruta/salida original se conserva intacta y un segundo export no
        duplica nada (idempotente).

        Si el escenario NO trae ``transitSchedule`` (proyecto creado desde
        cero), se construye uno nuevo con ``<transitStops>`` de ``mk_stops`` y
        las líneas/rutas/salidas de ``mk_transit_*``; se registra como archivo
        editado para que ``export`` lo escriba. Si no hay ninguna línea con
        ruta no se inventa el documento (no describiría servicio).
        """
        session = conn if conn is not None else self.conn
        if session is None:
            return False
        doc = self.docs.get("transitSchedule")
        if not isinstance(doc, TransitScheduleDoc):
            doc = build_transit_schedule_doc(session)
            if doc is None:
                return False
            base = (self.src if self.src and os.path.isdir(self.src)
                    else os.path.dirname(self.src or ""))
            if base:
                doc.info.path = os.path.join(base, doc.info.name)
            self.docs["transitSchedule"] = doc
            self.meta.files[doc.info.name] = doc.info
        else:
            lines, routes, departures = _session_transit_rows(session)
            stops = _session_stop_rows(session)
            if not lines and not stops:
                return False
            if not _merge_transit_entities(doc, lines, routes, departures,
                                           stops):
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

# El export de transit (filas mk_transit_* → árbol) vive en transit_merge.py;
# `Scenario._merge_session_transit` lo consume por sus dos funciones públicas.
from .transit_merge import (  # noqa: E402 - tras el código para dejar claro el split
    _merge_transit_entities,
    _session_stop_rows,
    _session_transit_rows,
    build_transit_schedule_doc,
)

