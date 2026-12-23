"""CLI matsimkit: load, validate, export, doctor, run(stub F4). argparse (stdlib).

Exit codes: 0 ok · 1 findings con error · 2 solo warn · 3 error interno/I/O.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

import matsimkit
from .static_assign import StaticAssignError
from .session import Scenario, ExportBlocked
from .validation import (exit_code, findings_to_json, findings_to_sarif, findings_to_text,
                         load_overrides, run_rules, ValidationCtx)

MIN_SEV_CHOICES = ("info", "warn", "error")


def _add_source_args(p: argparse.ArgumentParser, allow_gpkg: bool) -> None:
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--dir", help="directorio del escenario")
    g.add_argument("--file", help="un archivo XML del escenario")
    if allow_gpkg:
        g.add_argument("--gpkg", help="sesión GPKG matsimkit")
    p.add_argument("--crs", help="confirmación de CRS (headless), ej. EPSG:2154")


def _load_for_cli(args) -> Scenario:
    src = args.dir or args.file
    crs = getattr(args, "crs", None)
    return Scenario.load(src, crs=crs)


def _parse_roi(text: str | None):
    if not text:
        return None
    try:
        vals = [float(v) for v in text.split(",")]
    except ValueError:
        raise SystemExit("--roi espera xmin,ymin,xmax,ymax")
    if len(vals) != 4:
        raise SystemExit("--roi espera xmin,ymin,xmax,ymax")
    return (vals[0], vals[1], vals[2], vals[3])


def cmd_load(args) -> int:
    try:
        sc = Scenario.load(args.dir or args.file, out_gpkg=args.out, crs=args.crs,
                           overwrite=args.overwrite)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR I/O: {exc}", file=sys.stderr)
        return 3
    try:
        print(f"escenario: {args.dir or args.file}")
        for info in sc.meta.files.values():
            edited = " [EDITADO]" if info.edited else ""
            print(f"  {info.name}: {info.format} {info.schema_version or '(sin doctype)'}"
                  f" {info.kind or 'sin comprimir'} sha256={info.sha256[:12]}{edited}")
        crs = sc.meta.crs or "<no declarado>"
        state = "confirmado" if sc.meta.crs_confirmed else "NO confirmado (export bloqueado)"
        print(f"CRS: {crs} — {state}")
        if sc.parse_errors:
            for name, err in sc.parse_errors:
                print(f"  ERROR parseo {name}: {err}")
            return 3
        print(f"gpkg: {args.out}")
        return 0
    finally:
        sc.close()


def cmd_validate(args) -> int:
    try:
        if args.gpkg:
            sc = _validate_from_gpkg(args)
        else:
            sc = _load_for_cli(args)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR I/O: {exc}", file=sys.stderr)
        return 3
    try:
        overrides = load_overrides(args.rules_file) if args.rules_file else {}
        ctx = ValidationCtx(sc, overrides)
        rule_ids = [r.strip() for r in args.rules.split(",")] if args.rules else None
        findings = run_rules(ctx, rule_ids=rule_ids, min_severity=args.min_severity)
        for f in findings:
            if f.fingerprint in getattr(sc, "_waived_fingerprints", set()):
                f.waived = True
        if args.format == "sarif":
            print(json.dumps(findings_to_sarif(findings), ensure_ascii=False, indent=2))
        elif args.format == "json":
            print(json.dumps(findings_to_json(findings), ensure_ascii=False, indent=2))
        else:
            print(findings_to_text(findings))
        return exit_code(findings)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR interno: {exc}", file=sys.stderr)
        return 3
    finally:
        try:
            sc._release_unneeded_trees()
        finally:
            sc.close()


def _validate_from_gpkg(args) -> Scenario:
    from . import storage

    if not os.path.exists(args.gpkg):
        raise FileNotFoundError(f"no existe el GPKG: {args.gpkg}")
    conn = storage.open_gpkg(args.gpkg)
    src = storage.get_meta(conn, "scenario:src")
    crs = storage.get_meta(conn, "scenario:crs") or None
    confirmed = storage.get_meta(conn, "scenario:crs_confirmed") == "True"
    conn.close()
    if not src:
        raise ValueError(f"el GPKG no registra un escenario (mk_scenario_meta vacío): {args.gpkg}")
    sc = Scenario.load(src, crs=(crs if confirmed else None) or None, journal=args.gpkg)
    # aplica waived persistidos por fingerprint
    conn = storage.open_gpkg(args.gpkg)
    try:
        rows = conn.execute("SELECT fingerprint, waived FROM mk_findings").fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    if rows:
        waived_fp = {fp for fp, w in rows if w}
        sc._waived_fingerprints = waived_fp
    else:
        sc._waived_fingerprints = set()
    return sc


def cmd_export(args) -> int:
    try:
        from . import storage

        if not os.path.exists(args.gpkg):
            raise FileNotFoundError(f"no existe el GPKG: {args.gpkg}")
        conn = storage.open_gpkg(args.gpkg)
        src = storage.get_meta(conn, "scenario:src")
        confirmed = storage.get_meta(conn, "scenario:crs_confirmed") == "True"
        crs = storage.get_meta(conn, "scenario:crs") or None
        conn.close()
        if not src:
            raise ValueError("GPKG sin escenario registrado")
        sc = Scenario.load(src, crs=crs if confirmed else None, journal=args.gpkg)
        # marca editados desde meta del gpkg (el replay ya marcó los del journal)
        conn = storage.open_gpkg(args.gpkg)
        for info in sc.meta.files.values():
            edited = storage.get_meta(conn, f"file:{info.name}:edited") == "1"
            info.edited = info.edited or edited
        payload = sc.export(args.out_dir, formats=_formats_or_none(args.formats),
                            overwrite=args.overwrite, conn=conn)
        conn.close()
        print(f"export → {args.out_dir}")
        for e in payload["files"]:
            print(f"  {e['file']}: {e['status']}")
        return 0
    except ExportBlocked as exc:
        print(f"EXPORT BLOQUEADO: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR I/O: {exc}", file=sys.stderr)
        return 3
    finally:
        try:
            sc
        except NameError:
            pass
        else:
            try:
                sc._release_unneeded_trees()
            finally:
                sc.close()


def _formats_or_none(text: str | None):
    return [f.strip() for f in text.split(",")] if text else None


def cmd_doctor(args) -> int:
    rows = []
    ok = True

    def check(name: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        rows.append(f"[{'OK' if good else 'FALTA'}] {name}{(' — ' + detail) if detail else ''}")

    import sqlite3 as _sq

    check("python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0])
    sq_ver = tuple(int(x) for x in _sq.sqlite_version.split("."))
    for mod, extra in (("lxml", "matsimkit[fast]"), ("zstandard", "matsimkit[fast]"),
                       ("pyproj", "matsimkit[fast]"), ("scipy", "matsimkit[accel]"),
                       ("networkx", "matsimkit[accel]")):
        try:
            __import__(mod)
            rows.append(f"[OK] módulo opcional {mod}")
        except ImportError:
            rows.append(f"[OPCIONAL] módulo {mod} no instalado — extra {extra}")
    from .crs import get_backend

    backend = get_backend()
    if backend is not None:
        rows.append(f"[OK] backend de CRS: {backend.name}")
    else:
        rows.append("[OPCIONAL] sin backend de CRS (pyproj) — "
                    "transformaciones no disponibles; CRS-002 informa (K4)")
    check("sqlite3 (GeoPackage)", sq_ver >= (3, 8), ".".join(str(x) for x in sq_ver))
    if args.matsim_jar:
        good = os.path.exists(args.matsim_jar) and args.matsim_jar.endswith(".jar")
        check("jar MATSim (--matsim-jar)", good, args.matsim_jar)
    else:
        rows.append("[--] jar MATSim: sin --matsim-jar; doctor no lo localiza (F4)")
    if args.eqasim_dir:
        writer = os.path.join(args.eqasim_dir, "matsim", "writers.py")
        check("dir eqasim", os.path.exists(writer), args.eqasim_dir)
    # sanity de parseo XML
    from .io.xmlmini import parse_stream
    import io as _io

    sample = b'<?xml version="1.0"?><!DOCTYPE network SYSTEM "http://www.matsim.org/files/dtd/network_v2.dtd">\n<network name="t">\n  <attributes/>\n  <nodes>\n    <node id="1" x="0.0" y="0.0"/>\n  </nodes>\n  <links/>\n</network>\n'
    try:
        tree = parse_stream(_io.BytesIO(sample))
        check("parser XML fiel", tree.schema_version() == "network_v2",
              tree.schema_version() or "?")
    except Exception as exc:  # noqa: BLE001
        check("parser XML fiel", False, str(exc))
    print("\n".join(rows))
    return 0 if ok else 3


def cmd_assign(args) -> int:
    """Asignación estática (F4.4): valida la entrada y corre aequilibrae."""
    try:
        from .static_assign import run_from_source

        summary = run_from_source(
            args.gpkg or args.dir or args.file, gpkg=bool(args.gpkg),
            crs=args.crs, od_csv=args.od, out_csv=args.out,
            purpose=args.purpose, algorithm=args.algorithm,
            iterations=args.iterations, cores=args.cores)
    except StaticAssignError as exc:
        print(f"ASIGNACIÓN RECHAZADA: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        # Demanda inválida (load_od_matrix: dialecto, cabecera, viajes) es
        # VALIDACIÓN de la entrada, no I/O: mismo trato que StaticAssignError.
        print(f"ASIGNACIÓN RECHAZADA: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR I/O: {exc}", file=sys.stderr)
        return 3
    unassigned = summary.get("unassigned") or 0.0
    if unassigned > 0:
        print(f"AVISO: {unassigned:.0f} viajes sin asignar (OD inalcanzable)",
              file=sys.stderr)
    link_count = summary["links"]
    pair_count = summary["pairs"]
    demand = summary["demand"]
    out_path = summary["out_csv"]
    print(f"asignación estática ({args.algorithm}): {link_count} links · "
          f"{pair_count} pares OD · demanda {demand:.0f} → {out_path}")
    return 0

def cmd_run(args) -> int:
    print("matsimkit run: NO implementado en F1 — corresponde a la Fase F4 "
          "(ejecución de MATSim por subproceso).", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="matsimkit",
                                description=f"matsimkit {matsimkit.__version__} — núcleo F1")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("load", help="carga escenario → GPKG")
    _add_source_args(pl, allow_gpkg=False)
    pl.add_argument("--out", help="salida GPKG", default="escenario.gpkg")
    pl.add_argument("--overwrite", action="store_true",
                    help="recrea el GPKG de salida si ya existe (destruye journal/findings)")
    pl.set_defaults(fn=cmd_load)

    pv = sub.add_parser("validate", help="valida escenario (reglas F1)")
    _add_source_args(pv, allow_gpkg=True)
    pv.add_argument("--format", choices=("sarif", "json", "text"), default="text")
    pv.add_argument("--min-severity", choices=MIN_SEV_CHOICES, default="info")
    pv.add_argument("--rules", help="ids separados por coma")
    pv.add_argument("--rules-file", help="overrides JSON (matsimkit.rules.json)")
    pv.add_argument("--roi", help="xmin,ymin,xmax,ymax (filtra población materializada)")
    pv.set_defaults(fn=cmd_validate)

    pe = sub.add_parser("export", help="export escenario desde GPKG (passthrough + edits)")
    pe.add_argument("--gpkg", required=True)
    pe.add_argument("--out-dir", required=True)
    pe.add_argument("--formats", help="network,plans,transitSchedule,facilities,config")
    pe.add_argument("--overwrite", action="store_true")
    pe.set_defaults(fn=cmd_export)

    pd = sub.add_parser("doctor", help="diagnóstico del entorno")
    pd.add_argument("--matsim-jar", help="ruta al jar de MATSim (no lo descarga)")
    pd.add_argument("--eqasim-dir", help="directorio de eqasim-france")
    pd.set_defaults(fn=cmd_doctor)

    pa = sub.add_parser("assign",
                        help="asignación estática de flujos (F4.4, aequilibrae)")
    _add_source_args(pa, allow_gpkg=True)
    pa.add_argument("--od", required=True,
                    help="CSV de OD largo (zona_origen;zona_destino;proposito;viajes)")
    pa.add_argument("--out", required=True, help="CSV de cargas (link,vol_car)")
    pa.add_argument("--purpose", default="work",
                    help="propósito a asignar (v1: work/trabajo/empleo)")
    pa.add_argument("--algorithm", default="all-or-nothing",
                    choices=("all-or-nothing", "msa", "fw", "bfw"))
    pa.add_argument("--iterations", type=int, default=20,
                    help="iteraciones para msa/fw/bfw (default 20)")
    pa.add_argument("--cores", type=int, default=1)
    pa.set_defaults(fn=cmd_assign)
    pr = sub.add_parser("run", help="ejecuta MATSim (stub F4)")
    pr.set_defaults(fn=cmd_run)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:  # pragma: no cover
        return 3


if __name__ == "__main__":
    sys.exit(main())
