"""Lógica del panel de validación (F2.3), sin dependencias de Qt.

- `load_findings`: lee los findings persistidos en `mk_findings` (rápido, sin
  cargar el escenario).
- `revalidate`: replica `matsimkit validate --gpkg`: lee `scenario:src`/CRS de
  `mk_scenario_meta`, `Scenario.load(src, journal=gpkg)`, `run_rules`, exit code
  y guarda la foto resultante en `mk_findings`.
- `write_sarif`: serializa con `matsimkit.validation.findings_to_sarif` (el
  mismo formateador que imprime la CLI) a un archivo JSON.
- Waivers: `matsimkit.rules.json` en el directorio del escenario — el archivo
  que la CLI acepta con `--rules-file` — con espejo en `mk_findings.waived`,
  que es lo que `validate --gpkg` aplica por fingerprint.

`Scenario.load`/`validate` de matsimkit NO escriben findings en el GPKG
(verificado en F1: `upsert_finding` solo se usa en tests y en `init_gpkg` para
una fila temporal que se borra). Por eso la persistencia la hace este módulo con
la API real `storage.upsert_finding`, sustituyendo la foto anterior: sin ella el
camino "leer findings persistidos" siempre estaría vacío.

Vive fuera de `tasks.py` para probarse con pytest estándar, sin QGIS.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone

try:  # dentro del paquete del plugin
    from .export_logic import GpkgReadError, read_gpkg_source
    from .import_logic import MISSING_DEPENDENCY_MSG, gpkg_ro_uri
except ImportError:  # pruebas: directorio del plugin en sys.path
    from export_logic import GpkgReadError, read_gpkg_source
    from import_logic import MISSING_DEPENDENCY_MSG, gpkg_ro_uri

# Mismo orden que `matsimkit.validation.SEV_ORDER` (solo para ordenar la tabla).
SEVERITY_ORDER = {"info": 0, "warn": 1, "error": 2}

# Archivo de overrides que la CLI acepta con `--rules-file`; mismo formato que
# documenta `matsimkit.validation.load_overrides`.
RULES_FILE_NAME = "matsimkit.rules.json"

# Meta del GPKG con el ISO de la última revalidación persistida. Su presencia
# distingue "validado sin hallazgos" de "nunca validado": sin ella, un escenario
# limpio se revalidaría entero en cada apertura del panel.
LAST_RUN_META_KEY = "validate:last_run"


# ---------------------------------------------------------------- utilidades


def _notify(progress, value):
    if progress is not None:
        progress(value)


def _check_gpkg(gpkg_path):
    """Validación barata de la ruta del GPKG. Devuelve ``(ok, mensaje)``."""
    gpkg_path = (gpkg_path or "").strip()
    if not gpkg_path:
        return False, "Elige el GeoPackage de sesión."
    if not gpkg_path.lower().endswith(".gpkg"):
        return False, "El GeoPackage de sesión debe tener extensión .gpkg."
    if not os.path.isfile(gpkg_path):
        return False, f"El GeoPackage '{gpkg_path}' no existe."
    return True, ""


def _sqlite_message(exc):
    """Distingue un GPKG bloqueado, sin permisos o corrupto (mensajes útiles)."""
    text = str(exc)
    low = text.lower()
    if "readonly" in low or "read-only" in low or "permission denied" in low:
        return (f"GPKG sin permisos de escritura: no se pudo escribir ({text}). "
                "Comprueba los permisos del archivo o de su carpeta.")
    if "locked" in low or "unable to open database file" in low:
        return (f"GPKG bloqueado por otro proceso: no se pudo leer ({text}). "
                "Cierra el programa que lo tenga abierto y reintenta.")
    if "not a database" in low or "malformed" in low or "disk image" in low:
        return (f"GPKG corrupto o no es un GeoPackage: no se pudo leer ({text}). "
                "Reimporta el escenario con 'Importar MATSim'.")
    return f"Error del GeoPackage: {text}"


def _not_matsimkit_message(gpkg_path):
    return ("El GeoPackage no tiene un escenario MATSim registrado "
            f"(mk_scenario_meta): '{os.path.basename(gpkg_path)}' es ajeno o "
            "está incompleto; impórtalo primero con 'Importar MATSim'.")


def _scenario_meta(gpkg_path):
    """`scenario:src`, CRS y su confirmación, leídos del GPKG."""
    conn = None
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        rows = conn.execute("SELECT key, value FROM mk_scenario_meta").fetchall()
    except sqlite3.Error as exc:
        if "no such table" in str(exc).lower():
            return {"src": None, "crs": None, "confirmed": False}
        raise GpkgReadError(str(exc)) from exc
    finally:
        if conn is not None:
            conn.close()
    meta = dict(rows)
    return {
        "src": meta.get("scenario:src") or None,
        "crs": meta.get("scenario:crs") or None,
        "confirmed": meta.get("scenario:crs_confirmed") == "True",
    }


def _persisted_waivers(gpkg_path):
    """Fingerprints waived en `mk_findings` (waivers aplicados por la CLI)."""
    conn = None
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        rows = conn.execute(
            "SELECT fingerprint, justification FROM mk_findings WHERE waived = 1"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()
    return {str(fp): just for fp, just in rows if fp}


def _last_run(gpkg_path):
    """ISO de la última revalidación persistida (``None`` si no hay marca)."""
    conn = None
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        row = conn.execute(
            "SELECT value FROM mk_scenario_meta WHERE key = ?",
            (LAST_RUN_META_KEY,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    return row[0] if row and row[0] else None


def _rows_to_findings(rows):
    """Filas de `mk_findings` → dicts ordenados como `run_rules`."""
    findings = [{
        "rule_id": rule_id,
        "severity": severity,
        "message": message or "",
        "entity_type": entity_type,
        "entity_id": entity_id,
        "geometry_hint": None,
        "waived": bool(waived),
        "justification": justification,
        "fingerprint": fingerprint or (
            f"{rule_id}:{entity_type}:{entity_id}:{message}"),
    } for (rule_id, severity, entity_type, entity_id, message, waived,
           justification, fingerprint) in rows]
    findings.sort(key=lambda f: (-SEVERITY_ORDER.get(f["severity"], 1),
                                 f["rule_id"], f["entity_type"] or "",
                                 f["entity_id"] or ""))
    return findings


def _finding_to_dict(finding):
    return {
        "rule_id": finding.rule_id,
        "severity": finding.severity,
        "message": finding.message,
        "entity_type": finding.entity_type,
        "entity_id": finding.entity_id,
        "geometry_hint": finding.geometry_hint,
        "waived": bool(finding.waived),
        "justification": finding.justification,
        "fingerprint": finding.fingerprint,
    }


def _as_finding(data):
    """Dict del panel → ``matsimkit.validation.Finding`` (para SARIF/exit code)."""
    from matsimkit.validation import Finding

    return Finding(
        rule_id=str(data.get("rule_id") or "?"),
        severity=str(data.get("severity") or "warn"),
        message=str(data.get("message") or ""),
        entity_type=data.get("entity_type"),
        entity_id=data.get("entity_id"),
        geometry_hint=data.get("geometry_hint"),
        waived=bool(data.get("waived", False)),
        justification=data.get("justification"),
        fingerprint=str(data.get("fingerprint") or ""),
    )


def summarize(findings):
    """Conteos activos (waived fuera), total y `exit_code` del núcleo."""
    findings = list(findings or [])
    counts = {"error": 0, "warn": 0, "info": 0}
    waived = 0
    for finding in findings:
        if finding.get("waived"):
            waived += 1
            continue
        severity = finding.get("severity") or "warn"
        counts[severity] = counts.get(severity, 0) + 1
    return {
        "total": len(findings),
        "counts": counts,
        "waived": waived,
        "exit_code": _exit_code(findings),
    }


def _exit_code(findings):
    """``exit_code`` del núcleo: ``0`` sin findings; ``None`` sin matsimkit."""
    if not findings:
        return 0
    try:
        from matsimkit.validation import exit_code
    except ImportError:
        return None
    return exit_code([_as_finding(f) for f in findings])


def filter_findings(findings, severity=None):
    """Filtra por severidad; ``None``/desconocida devuelve la lista completa."""
    if severity not in SEVERITY_ORDER:
        return list(findings or [])
    return [f for f in (findings or []) if f.get("severity") == severity]


def should_auto_revalidate(gpkg_path, findings, enabled=True):
    """Decide si el panel debe revalidar al ligar un GPKG sin findings.

    Solo si el auto está activo, no hay findings, el GPKG tiene un escenario
    registrado y ese escenario sigue existiendo (uno ajeno o movido no debe
    lanzar una tarea condenada a fallar). Un escenario ya validado sin
    hallazgos NO se revalida: la foto vacía es un resultado, y lo marca
    `validate:last_run` en `mk_scenario_meta`.
    """
    if not enabled or findings:
        return False
    try:
        src = read_gpkg_source(gpkg_path)
    except GpkgReadError:
        return False
    if not src or not os.path.exists(src):
        return False
    return _last_run(gpkg_path) is None


def rules_path_for_src(src):
    """`matsimkit.rules.json` del escenario (dentro del dir o junto al archivo)."""
    src = os.path.abspath(src)
    base = src if os.path.isdir(src) else os.path.dirname(src)
    return os.path.join(base, RULES_FILE_NAME)


def waiver_rules_path(gpkg_path):
    """Ruta del JSON de waivers del escenario del GPKG (``None`` si no hay).

    Propaga `GpkgReadError` (GPKG bloqueado/corrupto) para que el llamador
    muestre el error real en vez de un "no registra un escenario" engañoso.
    """
    src = read_gpkg_source(gpkg_path)
    return rules_path_for_src(src) if src else None


def _read_overrides(path):
    """Lee overrides con la API real; ``(dict, error)``."""
    if not path or not os.path.exists(path):
        return {}, None
    try:
        from matsimkit.validation import load_overrides
    except ImportError as exc:
        return {}, f"{MISSING_DEPENDENCY_MSG} ({exc})"
    try:
        return load_overrides(path), None
    except (OSError, ValueError) as exc:
        return {}, f"El archivo de overrides '{path}' no es válido: {exc}"


# ---------------------------------------------------------------- lectura


def load_findings(gpkg_path):
    """Lee la foto de `mk_findings` persistida en el GPKG.

    Returns:
        ``(ok, mensaje, findings)``: ``findings`` son dicts serializables
        (``rule_id``, ``severity``, ``message``, ``entity_type``, ``entity_id``,
        ``waived``, ``justification``, ``fingerprint``); ``[]`` si el GPKG no
        tiene findings o no se puede leer.
    """
    gpkg_path = (gpkg_path or "").strip()
    ok, msg = _check_gpkg(gpkg_path)
    if not ok:
        return False, msg, []
    try:
        src = read_gpkg_source(gpkg_path)
    except GpkgReadError as exc:
        return False, _sqlite_message(exc), []
    if src is None:
        return False, _not_matsimkit_message(gpkg_path), []
    try:
        conn = sqlite3.connect(gpkg_ro_uri(gpkg_path), uri=True)
        try:
            try:
                rows = conn.execute(
                    "SELECT rule_id, severity, entity_type, entity_id, message,"
                    " waived, justification, fingerprint FROM mk_findings"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
                rows = []  # GPKG con metadatos pero sin la foto: lista vacía
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, _sqlite_message(exc), []
    findings = _rows_to_findings(rows)
    if not findings:
        return True, ("El GPKG no tiene findings persistidos: pulsa 'Revalidar' "
                      "para ejecutar las reglas del escenario."), []
    return True, (f"{len(findings)} findings persistidos en "
                  f"'{os.path.basename(gpkg_path)}'."), findings


# ---------------------------------------------------------------- revalidación


def _persist_findings(gpkg_path, findings):
    """Sustituye `mk_findings` por la foto de la corrida (API real de storage).

    Asegura la tabla antes del `DELETE` (un GPKG con metadatos pero sin
    `mk_findings` no debe fallar) y marca `validate:last_run` para distinguir
    "validado sin hallazgos" de "nunca validado".

    Returns:
        ``(ok, mensaje)``.
    """
    try:
        from matsimkit import storage
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})"
    conn = None
    try:
        conn = storage.open_gpkg(gpkg_path)
        with storage.transactional(conn):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'mk_findings'").fetchone()
            if exists is None:
                # `upsert_finding` crea el schema real del núcleo; la fila
                # centinela la borra el DELETE inmediato de la foto.
                storage.upsert_finding(conn, "GEN-000", "info", "system",
                                       "init", "mk_findings creada")
            conn.execute("DELETE FROM mk_findings")
            for finding in findings:
                storage.upsert_finding(
                    conn, finding.rule_id, finding.severity, finding.entity_type,
                    finding.entity_id, finding.message, waived=finding.waived,
                    justification=finding.justification)
            storage.set_meta(
                conn, LAST_RUN_META_KEY,
                datetime.now(timezone.utc).replace(
                    microsecond=0).isoformat())
        conn.commit()
        return True, f"{len(findings)} findings persistidos en mk_findings."
    except sqlite3.Error as exc:
        return False, _sqlite_message(exc)
    finally:
        if conn is not None:
            conn.close()


def revalidate(gpkg_path, overrides=None, progress=None, rules_path=None):
    """Revalida el escenario registrado en el GPKG y persiste los findings.

    Args:
        gpkg_path: GeoPackage de sesión creado al importar.
        overrides: dict de overrides por regla (``{RULE-ID: {...}}``) o ``None``
            para leer ``matsimkit.rules.json`` del directorio del escenario.
        progress: callable opcional ``int -> None`` (10/30/70/90/100).
        rules_path: ruta alternativa del JSON de overrides (por defecto la del
            escenario).

    Returns:
        ``(ok, mensaje, summary)``; ``summary`` incluye ``findings`` (dicts),
        ``counts`` (activos), ``waived``, ``total``, ``exit_code``, ``gpkg``,
        ``scenario``, ``rules_file`` y ``persisted``. ``ok`` es ``True``
        aunque falle la persistencia: los findings de la corrida se devuelven
        en memoria y el panel avisa con `persisted=False` en vez de perderlos.
        ``None`` si falló.
    """
    gpkg_path = (gpkg_path or "").strip()
    ok, msg = _check_gpkg(gpkg_path)
    if not ok:
        return False, msg, None
    try:
        meta = _scenario_meta(gpkg_path)
    except GpkgReadError as exc:
        return False, _sqlite_message(exc), None
    src = meta["src"]
    if not src:
        return False, _not_matsimkit_message(gpkg_path), None
    if not os.path.exists(src):
        return False, (f"El escenario origen '{src}' ya no existe: reimporta el "
                       "escenario para poder validarlo."), None

    rules_file = rules_path or rules_path_for_src(src)
    rules_exists = os.path.exists(rules_file)
    if overrides is None:
        overrides, error = _read_overrides(rules_file)
        if error:
            return False, error, None
    # El JSON de overrides manda cuando existe: así "quitar waiver" no resucita
    # el espejo waived de mk_findings. Sin JSON se respetan los waivers que la
    # CLI haya aplicado por fingerprint (mismo criterio que `validate --gpkg`).
    persisted_waivers = {} if rules_exists else _persisted_waivers(gpkg_path)

    try:
        from matsimkit import Scenario
        from matsimkit.validation import ValidationCtx, run_rules
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})", None

    scenario = None
    _notify(progress, 10)
    try:
        scenario = Scenario.load(
            src, crs=meta["crs"] if meta["confirmed"] else None,
            journal=gpkg_path)
        _notify(progress, 30)
        findings = run_rules(ValidationCtx(scenario, overrides))
        _notify(progress, 70)
        for finding in findings:
            if not finding.waived and finding.fingerprint in persisted_waivers:
                finding.waived = True
                if not finding.justification:
                    finding.justification = persisted_waivers[finding.fingerprint]
    except OSError as exc:
        return False, f"Error de E/S al cargar el escenario: {exc}", None
    except sqlite3.Error as exc:
        return False, _sqlite_message(exc), None
    except Exception as exc:  # noqa: BLE001 - límite con una dependencia externa
        return False, f"Error inesperado al validar el escenario: {exc}", None
    finally:
        if scenario is not None:
            # Los findings ya son datos planos: el árbol solo ocuparía RAM
            # mientras el diálogo/panel siga abierto (no reduce el pico previo).
            try:
                scenario._release_unneeded_trees()
            finally:
                scenario.close()

    items = [_finding_to_dict(f) for f in findings]
    summary = summarize(items)
    summary.update({
        "gpkg": gpkg_path,
        "scenario": src,
        "rules_file": rules_file if rules_exists else None,
        "findings": items,
    })
    counts = summary["counts"]
    message = (f"Revalidación: {summary['total']} findings "
               f"({counts['error']} error · {counts['warn']} warn · "
               f"{counts['info']} info; {summary['waived']} waived), "
               f"exit_code={summary['exit_code']}.")

    _notify(progress, 90)
    persisted, persist_msg = _persist_findings(gpkg_path, findings)
    summary["persisted"] = persisted
    if not persisted:
        message = f"{message} Aviso: {persist_msg}"
    _notify(progress, 100)
    return True, message, summary


# ---------------------------------------------------------------- SARIF / waivers


def _atomic_write_json(path, payload):
    """Escribe JSON completo o nada: `mkstemp` en el mismo dir + `os.replace`.

    Nunca deja el archivo a medias (un lector concurrente ve el anterior o el
    nuevo) y limpia el temporal si el `replace` falla.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(
        prefix=".matsimkit-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def known_rule_ids():
    """IDs de `matsimkit.validation.rules.REGISTRY` (``None`` sin matsimkit)."""
    try:
        from matsimkit.validation.rules import REGISTRY
    except ImportError:
        return None
    return {rule.id for rule in REGISTRY}


def write_sarif(findings, path):
    """Escribe SARIF 2.1.0 con el formateador real de matsimkit (el del CLI).

    La escritura es atómica (`.tmp` + `os.replace`): un fallo no deja un SARIF
    truncado en disco.
    """
    path = (path or "").strip()
    if not path:
        return False, "Elige el archivo SARIF de salida."
    findings = list(findings or [])
    if not findings:
        return False, "No hay findings para exportar."
    try:
        from matsimkit.validation import findings_to_sarif
    except ImportError as exc:
        return False, f"{MISSING_DEPENDENCY_MSG} ({exc})"
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        return False, f"El directorio '{directory}' no existe."
    try:
        payload = findings_to_sarif([_as_finding(f) for f in findings])
        _atomic_write_json(path, payload)
    except OSError as exc:
        return False, f"Error de E/S al escribir el SARIF: {exc}"
    except Exception as exc:  # noqa: BLE001 - límite con una dependencia externa
        return False, f"Error inesperado al generar el SARIF: {exc}"
    return True, f"SARIF exportado en '{path}' ({len(findings)} resultado(s))."


def set_waiver(gpkg_path, rule_id, justification=None, waive=True, rules_path=None):
    """Crea o retira un waiver en `matsimkit.rules.json` del escenario.

    ``waive=True`` exige justificación no vacía y un ``rule_id`` del REGISTRY
    del núcleo. El JSON se escribe de forma atómica (`mkstemp` + `os.replace`)
    y conserva el resto de entradas (severity/params de otros overrides).
    ``waive=False`` elimina solo ``waived``/``justification`` de esa regla; sin
    JSON previo (o sin waiver en esa regla) es un no-op con mensaje, nunca crea
    un ``{}``.

    Returns:
        ``(ok, mensaje, ruta_del_json)``.
    """
    gpkg_path = (gpkg_path or "").strip()
    rule_id = (rule_id or "").strip()
    justification = (justification or "").strip()
    if not rule_id:
        return False, "Elige la regla a la que aplicar el waiver.", None
    known = known_rule_ids()
    if known is not None and rule_id not in known:
        return (False,
                f"La regla '{rule_id}' no existe en "
                "matsimkit.validation.rules.", None)
    if waive and not justification:
        return (False,
                "La justificación del waiver es obligatoria y no puede estar "
                "vacía.", None)
    ok, msg = _check_gpkg(gpkg_path)
    if not ok:
        return False, msg, None
    try:
        path = rules_path or waiver_rules_path(gpkg_path)
    except GpkgReadError as exc:
        return False, _sqlite_message(exc), None
    if not path:
        return (False,
                "El GeoPackage no registra un escenario: no hay directorio "
                "donde escribir matsimkit.rules.json.", None)
    if not waive and not os.path.exists(path):
        return (True,
                f"No hay '{os.path.basename(path)}' en el escenario: nada que "
                f"retirar para {rule_id}.", path)
    data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return False, f"El archivo de overrides '{path}' no se puede leer: {exc}", path
        if not isinstance(data, dict):
            return (False,
                    f"'{path}' debe ser un objeto JSON {{RULE-ID: {{...}}}}.",
                    path)
    if waive:
        entry = data.get(rule_id)
        if not isinstance(entry, dict):
            entry = {}
        entry["waived"] = True
        entry["justification"] = justification
        data[rule_id] = entry
    else:
        entry = data.get(rule_id)
        had_waiver = isinstance(entry, dict) and (
            "waived" in entry or "justification" in entry)
        if isinstance(entry, dict):
            entry.pop("waived", None)
            entry.pop("justification", None)
            if entry:
                data[rule_id] = entry
            else:
                data.pop(rule_id, None)
        if not had_waiver:
            return (True,
                    f"La regla {rule_id} no tenía waiver en '{path}': nada que "
                    "retirar.", path)
    try:
        _atomic_write_json(path, data)
    except OSError as exc:
        return False, f"No se pudo escribir '{path}': {exc}", path
    action = "guardado" if waive else "retirado"
    return True, f"Waiver de {rule_id} {action} en '{path}'.", path
