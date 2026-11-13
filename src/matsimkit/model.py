"""Modelo tipado de escenarios MATSim: vistas sobre el árbol XML fiel.

Cada formato es un TypedDoc que envuelve un MiniTree (xmlmini). Las entidades
tipadas (Node, Link, ...) son *vistas* sobre MNode: editar una entidad muta el
árbol, y la serialización reemite el resto byte-fiel (R1/R2, K1).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Optional

from .io import xmlmini
from .io.xmlmini import MiniTree, MNode

# ---------------------------------------------------------------- metadatos


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@dataclass
class FileInfo:
    """Un archivo de escenario cargado."""

    path: str  # ruta absoluta del input original
    name: str  # nombre base sin sufijo de compresión (network.xml)
    format: str  # network|population|facilities|transitSchedule|config|households|vehicles|counts|unknown
    kind: str | None  # gz|bz2|zst|None
    schema_version: str | None  # network_v2, population_v6... (del DOCTYPE; None para XSD/sin doctype)
    sha256: str
    size: int
    edited: bool = False


@dataclass
class ScenarioMeta:
    name: str | None = None
    crs: str | None = None  # de config:global.coordinateSystem
    crs_source: str | None = None  # 'config' | '--crs'
    crs_confirmed: bool = False
    files: dict[str, FileInfo] = field(default_factory=dict)  # keyed por name


# ---------------------------------------------------------------- entidad / formato

# population_v5.dtd usa <act>; population_v6.dtd usa <activity> (única definición)
ACT_TAGS = ("act", "activity")


@dataclass
class Entity:
    """Vista tipada sobre un MNode."""

    node: MNode
    id: str

    def get(self, name: str, default=None):
        return self.node.attrs.get(name, default)

    def set(self, name: str, value: str) -> None:
        self.node.attrs[name] = value


class TypedDoc:
    """Base: árbol + metadatos de archivo."""

    format = "?"
    entity_type = "file"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        self.tree = tree
        self.info = info

    @property
    def root(self) -> MNode:
        return self.tree.root_elem

    def entities(self) -> list[Entity]:
        return []


class RawDoc(TypedDoc):
    """Formato no interpretado (households, vehicles, counts, desconocidos): solo árbol."""

    format = "unknown"

    def __init__(self, tree: MiniTree, info: FileInfo, root_tag: str) -> None:
        super().__init__(tree, info)
        self.root_tag = root_tag


class NetworkDoc(TypedDoc):
    format = "network"
    entity_type = "link"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        super().__init__(tree, info)
        self.nodes: dict[str, Entity] = {}
        self.links: dict[str, Entity] = {}
        nodes_elem = self.root.find("nodes")
        links_elem = self.root.find("links")
        if nodes_elem is not None:
            for n in nodes_elem.find_all("node"):
                eid = n.get("id", "")
                self.nodes[eid] = Entity(n, eid)
        if links_elem is not None:
            for l in links_elem.find_all("link"):
                eid = l.get("id", "")
                self.links[eid] = Entity(l, eid)

    @property
    def attributes_elem(self) -> MNode | None:
        return self.root.find("attributes")

    def entities(self) -> list[Entity]:
        return list(self.nodes.values()) + list(self.links.values())


class PopulationDoc(TypedDoc):
    format = "population"
    entity_type = "person"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        super().__init__(tree, info)
        self.persons: list[Entity] = [Entity(p, p.get("id", "")) for p in self.root.find_all("person")]
        for e in self.persons:
            if e.node.find("attributes") is None:
                pass  # sin attributes: válido (POP-007 revisa)

    def entities(self) -> list[Entity]:
        return list(self.persons)


class FacilitiesDoc(TypedDoc):
    format = "facilities"
    entity_type = "facility"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        super().__init__(tree, info)
        self.facilities: list[Entity] = [
            Entity(f, f.get("id", "")) for f in self.root.find_all("facility")
        ]

    def entities(self) -> list[Entity]:
        return list(self.facilities)


class TransitScheduleDoc(TypedDoc):
    format = "transitSchedule"
    entity_type = "transitLine"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        super().__init__(tree, info)
        self.stops: dict[str, Entity] = {}
        stops_elem = self.root.find("transitStops")
        if stops_elem is not None:
            for s in stops_elem.find_all("stopFacility"):
                eid = s.get("id", "")
                self.stops[eid] = Entity(s, eid)
        # transitSchedule_v1/v2.dtd: <transitLine>* directamente bajo la raíz
        self.lines: list[Entity] = [Entity(l, l.get("id", ""))
                                    for l in self.root.find_all("transitLine")]

    def routes(self) -> list[tuple[Entity, Entity]]:
        """(line, transitRoute) de todo el schedule."""
        out = []
        for line in self.lines:
            for r in line.node.find_all("transitRoute"):
                out.append((line, Entity(r, r.get("id", ""))))
        return out

    def departures(self, route_node: MNode) -> list[Entity]:
        dep = route_node.find("departures")
        if dep is None:
            return []
        return [Entity(d, d.get("id", "")) for d in dep.find_all("departure")]

    def entities(self) -> list[Entity]:
        return list(self.stops.values()) + list(self.lines)


class ConfigDoc(TypedDoc):
    format = "config"
    entity_type = "module"

    def __init__(self, tree: MiniTree, info: FileInfo) -> None:
        super().__init__(tree, info)
        self.modules: dict[str, MNode] = {}
        for m in self.root.find_all("module"):
            name = m.get("name")
            if name:
                self.modules[name] = m

    def param(self, module: str, name: str) -> str | None:
        m = self.modules.get(module)
        if m is None:
            return None
        for p in m.find_all("param"):
            if p.get("name") == name:
                return p.get("value")
        return None

    def entities(self) -> list[Entity]:
        return [Entity(m, m.get("name", "")) for m in self.modules.values()]


# ---------------------------------------------------------------- fábrica


def typed_doc_for(tree: MiniTree, info: FileInfo) -> TypedDoc:
    root_tag = tree.root_elem.tag
    cls = {
        "network": NetworkDoc,
        "population": PopulationDoc,
        "plans": PopulationDoc,  # plans_v4.dtd (legacy): mismo esqueleto person/plan
        "facilities": FacilitiesDoc,
        "transitSchedule": TransitScheduleDoc,
        "config": ConfigDoc,
    }.get(root_tag)
    if cls is None:
        return RawDoc(tree, info, root_tag)
    return cls(tree, info)


# ---------------------------------------------------------------- versiones de esquema (K1)

DOCTYPE_BASE = "http://www.matsim.org/files/dtd/"
# Última versión soportada por formato (default SOLO para archivos/entidades nuevos)
LAST_VERSIONS = {
    "network": "network_v2",
    "population": "population_v6",
    "facilities": "facilities_v2",
    "transitSchedule": "transitSchedule_v2",
    "config": "config_v2",
}

# ---------------------------------------------------------------- CRS


def parse_epsg(value: str | None) -> int | None:
    """'EPSG:2154' -> 2154. Acepta '2154' y códigos URN mínimos. None si no matchea."""
    if not value:
        return None
    v = value.strip()
    upper = v.upper()
    if upper.startswith("EPSG:"):
        rest = upper[5:].strip()
    elif upper.startswith("URN:OGC:DEF:CRS:EPSG::"):
        rest = upper.rsplit(":", 1)[-1]
    else:
        rest = v
    try:
        return int(rest)
    except ValueError:
        return None
