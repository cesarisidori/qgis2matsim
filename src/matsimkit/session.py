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
import os
import shutil
import sqlite3
from typing import Any, Iterable

from . import storage
from .io import load_file, discover_scenario
from .io.readers import (config_rows, facilities_rows, network_rows, population_rows,
                         transit_rows)
from .io.writers import write_doc
from .compress import CompressUnavailable
from .io.xmlmini import MNode, serialize_doc
from .model import FileInfo, ScenarioMeta, TypedDoc, parse_epsg, sha256_file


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

    # ---------------------------------------------------------------- load

    @classmethod
    def load(cls, src: str, out_gpkg: str | None = None, crs: str | None = None,
             roi: tuple[float, float, float, float] | None = None,
             pop_limit: int | None = None,
             journal: str | None = None,
             overwrite: bool = False) -> "Scenario":
        """Carga el escenario y, opcionalmente, materializa `out_gpkg`.

        Protección del GPKG de sesión: si `out_gpkg` ya existe y `overwrite` es
        False se lanza `FileExistsError` (con el detalle de ediciones/findings
        si el GPKG tiene `mk_journal`/`mk_findings` con datos). La política es
        conservadora a propósito: cualquier destino existente exige
        `overwrite=True` (CLI `--overwrite`), porque incluso sin journal puede
        contener capas de otro origen. Con `overwrite=True` el GPKG se recrea
        desde cero y su journal/findings empiezan vacíos.
        """
        meta = ScenarioMeta()
        sc = cls(src, meta)
        for path in discover_scenario(src):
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
        self._write_meta()
        self.conn.commit()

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
            for kind, row in population_rows(pop, roi=roi, limit=pop_limit):
                if kind == "person":
                    storage.insert_feature(conn, "mk_persons", row["id"],
                                           {"id": row["id"], "attrs_json": "{}"})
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
            entity = next((e for e in doc.persons if e.id == entity_id), None)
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

    # ---------------------------------------------------------------- export

    def export(self, out_dir: str, formats: Iterable[str] | None = None,
               overwrite: bool = False, conn: sqlite3.Connection | None = None) -> dict:
        """Export con passthrough R0 + reserialize de editados + export.json."""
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
        if self.journal_report is not None:
            payload["journal"] = self.journal_report
        with open(os.path.join(out_dir, "export.json"), "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        if conn is not None:
            storage.set_meta(conn, "scenario:last_export", out_dir)
            conn.commit()
        return payload

    # ---------------------------------------------------------------- helpers

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


# entity_type del journal → formato del doc (replay)
_JOURNAL_FORMATS = {
    "link": "network", "node": "network", "person": "population",
    "facility": "facilities", "transitLine": "transitSchedule",
}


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
