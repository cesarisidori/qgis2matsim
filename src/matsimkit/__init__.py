"""matsimkit — núcleo Python F1: I/O round-trip, validación, GeoPackage.

API pública: load, validate, export, doctor (programática; CLI en matsimkit.cli).
F4 añade conteos y calibración: read_counts, read_link_volumes, geh, calibrate.
MIT. Sin QGIS (F2) ni ejecución de MATSim (F4).
"""
from __future__ import annotations

__version__ = "0.2.3"

from .session import Scenario, ExportBlocked
from .validation import (Finding, ValidationCtx, exit_code, run_rules)
from .counts import (CountStation, CountsData, CountsError, read_counts,
                     read_counts_csv, read_counts_xml)
from .calibration import (CalibrationError, CalibrationResult, LinkVolumes,
                          calibrate, geh, geh_class, read_link_volumes,
                          summary, volumes_from_events)


def load(src: str, out_gpkg: str | None = None, crs: str | None = None,
         roi=None, pop_limit: int | None = None,
         overwrite: bool = False) -> Scenario:
    """Carga un escenario (dir o archivo); opcionalmente materializa un GPKG.

    `overwrite=False` protege un GPKG existente (FileExistsError).
    """
    return Scenario.load(src, out_gpkg=out_gpkg, crs=crs, roi=roi, pop_limit=pop_limit,
                         overwrite=overwrite)


def validate(scenario_or_src, rules: list[str] | None = None,
             min_severity: str = "info", overrides: dict | None = None):
    """Valida un Scenario (o ruta) → lista de findings."""
    from .validation import ValidationCtx

    sc = scenario_or_src if isinstance(scenario_or_src, Scenario) else Scenario.load(
        str(scenario_or_src))
    return run_rules(ValidationCtx(sc, overrides), rule_ids=rules,
                     min_severity=min_severity)


def export(scenario: Scenario, out_dir: str, formats=None, overwrite: bool = False,
           enrich: bool = True):
    """Export del Scenario (passthrough R0 + reserialize editados + config enriquecido)."""
    return scenario.export(out_dir, formats=formats, overwrite=overwrite, enrich=enrich)


def doctor(matsim_jar: str | None = None, eqasim_dir: str | None = None) -> int:
    """Diagnóstico del entorno; delega en la CLI."""
    from .cli import cmd_doctor
    from types import SimpleNamespace

    return cmd_doctor(SimpleNamespace(matsim_jar=matsim_jar, eqasim_dir=eqasim_dir))


__all__ = ["__version__", "Scenario", "ExportBlocked", "Finding", "ValidationCtx",
           "load", "validate", "export", "doctor", "exit_code", "run_rules",
           "CountStation", "CountsData", "CountsError", "read_counts",
           "read_counts_csv", "read_counts_xml", "CalibrationError",
           "CalibrationResult", "LinkVolumes", "calibrate", "geh", "geh_class",
           "read_link_volumes", "summary", "volumes_from_events"]
