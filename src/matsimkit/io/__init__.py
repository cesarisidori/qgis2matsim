"""I/O por formato: clasificación de archivos, lectores y escritores con fidelidad (K1)."""
from __future__ import annotations

import os

from ..model import FileInfo, ScenarioMeta, typed_doc_for, sha256_file, TypedDoc
from . import xmlmini
from .xmlmini import MiniTree, ParseError

# Nombres canónicos de escenario eqasim (prepare.py de eqasim-france, verificado)
SCENARIO_FILENAMES = (
    "network", "population", "facilities", "households", "vehicles",
    "transit_schedule", "transit_vehicles", "config", "generic_config",
    "counts",
)

from ..model import DOCTYPE_BASE, LAST_VERSIONS as LAST_VERSION  # re-export compat (K1)

_XML_SUFFIXES = (".xml", ".xml.gz", ".xml.bz2", ".xml.zst")


def classify_root(root_tag: str) -> str:
    return {
        "network": "network",
        "population": "population",
        "plans": "population",  # plans_v4.dtd (legacy), no es la raíz de population_v5
        "facilities": "facilities",
        "transitSchedule": "transitSchedule",
        "config": "config",
        "households": "households",
        "vehicleDefinitions": "vehicles",
        "vehicles": "vehicles",
        "counts": "counts",
    }.get(root_tag, "unknown")


def file_base_name(path: str) -> str:
    """Identidad única del archivo: basename COMPLETO (conserva .gz/.zst para no
    colisionar cuando el escenario trae el mismo formato en dos compresiones)."""
    return os.path.basename(path)


def parse_input(path: str) -> tuple[str, MiniTree]:
    """Parsea un archivo de escenario; devuelve (formato, árbol)."""
    tree = xmlmini.parse_file(path)
    return classify_root(tree.root_elem.tag), tree


def load_file(path: str, meta: ScenarioMeta | None = None) -> TypedDoc:
    """Carga un archivo: árbol fiel + vista tipada + FileInfo en meta."""
    fmt, tree = parse_input(path)
    name = file_base_name(path)
    from ..compress import detect_kind

    kind = detect_kind(path)
    info = FileInfo(
        path=os.path.abspath(path),
        name=name,
        format=fmt,
        kind=kind,
        schema_version=tree.schema_version(),
        sha256=sha256_file(path),
        size=os.path.getsize(path),
    )
    if meta is not None:
        meta.files[name] = info
    return typed_doc_for(tree, info)


def discover_scenario(src: str) -> list[str]:
    """Lista archivos XML de un directorio de escenario (incluye .gz/.bz2/.zst)."""
    if os.path.isfile(src):
        return [src]
    out = []
    for entry in sorted(os.listdir(src)):
        low = entry.lower()
        if any(low.endswith(s) for s in _XML_SUFFIXES):
            out.append(os.path.join(src, entry))
    if not out:
        raise FileNotFoundError(f"no hay archivos XML de escenario en {src}")
    return out
