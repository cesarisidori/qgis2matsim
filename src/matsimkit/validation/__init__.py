"""Validación F1: reglas como datos, severidades, SARIF 2.1.0 y exit codes.

- Rules en validation/rules.py; registry con id/severity/doc/params/run.
- Overrides por JSON (matsimkit.rules.json): {"RULE-ID": {"severity": "warn",
  "params": {...}, "waived": true, "justification": "..."}}.
  Desvío documentado: YAML requiere pyyaml (no stdlib, no está en extras) → JSON.
- Exit codes: 0 sin findings ≥ warn (o solo waived) · 1 con error · 2 solo warn
  · 3 error interno/I/O (gestionado por CLI).
- SARIF 2.1.0 con fingerprints + properties.matsimkit {entity_type, entity_id,
  geometry_hint}. No duplica RunScenarioValidator de eqasim-java: complementaria.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import matsimkit

SEV_ORDER = {"info": 0, "warn": 1, "error": 2}


@dataclass
class Finding:
    rule_id: str
    severity: str
    message: str
    entity_type: str | None = None
    entity_id: str | None = None
    geometry_hint: str | None = None
    waived: bool = False
    justification: str | None = None
    fingerprint: str = field(default="")

    def __post_init__(self) -> None:
        if not self.fingerprint:
            self.fingerprint = f"{self.rule_id}:{self.entity_type}:{self.entity_id}:{self.message}"


@dataclass
class Rule:
    id: str
    severity: str
    doc: str
    run: Callable[["ValidationCtx", dict], Iterable[Finding]]
    params: dict = field(default_factory=dict)


class ValidationCtx:
    """Contexto de una corrida: scenario cargado + overrides + cache PT-002."""

    def __init__(self, scenario, overrides: dict | None = None) -> None:
        self.scenario = scenario
        self.overrides: dict[str, dict] = overrides or {}
        self.cache: dict[str, Any] = {}
        self.extra_errors: list[tuple[str, str]] = list(scenario.parse_errors) if scenario else []

    def doc(self, fmt: str):
        return self.scenario.docs.get(fmt) if self.scenario else None

    def param(self, rule: Rule, name: str, default: Any) -> Any:
        ov = self.overrides.get(rule.id, {})
        params = ov.get("params") or rule.params
        return params.get(name, default)

    def severity_of(self, rule: Rule) -> str:
        ov = self.overrides.get(rule.id, {})
        return ov.get("severity", rule.severity)

    def waived_of(self, rule: Rule) -> bool:
        return bool(self.overrides.get(rule.id, {}).get("waived", False))

    def justification_of(self, rule: Rule) -> str | None:
        return self.overrides.get(rule.id, {}).get("justification")


def _emit(ctx: ValidationCtx, rule: Rule, message: str, entity_type=None,
          entity_id=None, geometry_hint=None) -> Finding:
    return Finding(
        rule_id=rule.id, severity=ctx.severity_of(rule), message=message,
        entity_type=entity_type, entity_id=entity_id, geometry_hint=geometry_hint,
        waived=ctx.waived_of(rule), justification=ctx.justification_of(rule))


def run_rules(ctx: ValidationCtx, rule_ids: list[str] | None = None,
              min_severity: str = "info") -> list[Finding]:
    from .rules import REGISTRY

    findings: list[Finding] = []
    for rule in REGISTRY:
        if rule_ids and rule.id not in rule_ids:
            continue
        if SEV_ORDER.get(ctx.severity_of(rule), 1) < SEV_ORDER.get(min_severity, 0):
            continue
        try:
            rule_findings = list(rule.run(ctx, rule.params))
        except Exception as exc:  # noqa: BLE001 - regla aislada nunca tumba la corrida
            rule_findings = [Finding(rule_id=rule.id, severity="warn",
                                     message=f"regla no pudo ejecutarse: {exc}",
                                     entity_type="rule", entity_id=rule.id)]
        ov = ctx.overrides.get(rule.id)
        if ov:
            for f in rule_findings:
                if ov.get("severity"):
                    f.severity = ov["severity"]
                if "waived" in ov:
                    f.waived = bool(ov["waived"])
                if ov.get("justification"):
                    f.justification = ov["justification"]
        findings.extend(rule_findings)
    findings.sort(key=lambda f: (-SEV_ORDER.get(f.severity, 1), f.rule_id,
                                 f.entity_type or "", f.entity_id or ""))
    return findings


# ---------------------------------------------------------------- salidas

def findings_to_sarif(findings: list[Finding]) -> dict:
    by_rule = sorted({f.rule_id for f in findings})
    rules = [{"id": rid} for rid in by_rule]
    level = {"error": "error", "warn": "warning", "info": "note"}
    results = []
    for f in findings:
        results.append({
            "ruleId": f.rule_id,
            "level": level.get(f.severity, "note"),
            "message": {"text": f.message},
            "fingerprints": {"matsimkit/v1": f.fingerprint},
            "properties": {"matsimkit": {
                "severity": f.severity,
                "waived": f.waived,
                "entity_type": f.entity_type,
                "entity_id": f.entity_id,
                "geometry_hint": f.geometry_hint,
            }},
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "matsimkit", "version": matsimkit.__version__,
                                "informationUri": "https://github.com/matsimkit/matsimkit",
                                "rules": rules}},
            "results": results,
        }],
    }


def findings_to_json(findings: list[Finding]) -> list[dict]:
    return [{
        "rule_id": f.rule_id, "severity": f.severity, "message": f.message,
        "entity_type": f.entity_type, "entity_id": f.entity_id,
        "geometry_hint": f.geometry_hint, "waived": f.waived,
        "justification": f.justification,
    } for f in findings]


def findings_to_text(findings: list[Finding]) -> str:
    if not findings:
        return "sin findings"
    out = []
    for f in findings:
        flag = " [WAIVED]" if f.waived else ""
        loc = f"{f.entity_type}:{f.entity_id}" if f.entity_id else (f.entity_type or "")
        out.append(f"[{f.severity.upper()}]{flag} {f.rule_id} {loc} — {f.message}")
    return "\n".join(out)


def exit_code(findings: list[Finding]) -> int:
    """0 sin findings ≥ warn (waived no cuentan) · 1 con error · 2 solo warn."""
    live = [f for f in findings if not f.waived]
    if any(f.severity == "error" for f in live):
        return 1
    if any(f.severity == "warn" for f in live):
        return 2
    return 0


def load_overrides(path: str) -> dict:
    import json

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("rules file debe ser un objeto {RULE-ID: {severity, params, waived}}")
    return data
