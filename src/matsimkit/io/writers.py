"""Escritores XML: reemisión con la versión declarada por el input (K1).

- `write_doc`: serializa el árbol fiel del doc (DOCTYPE/versión/whitespace
  preservados) y escribe con la misma compresión del input (.gz/.bz2/.zst).
- `make_doc`: crea un documento NUEVO con la última versión soportada (v2 /
  population_v6) — solo para entidades/archivos nuevos.
"""
from __future__ import annotations

import os

from ..compress import write_bytes
from ..io import xmlmini
from ..io.xmlmini import MiniTree, MNode
from ..model import LAST_VERSIONS, DOCTYPE_BASE, TypedDoc


def schema_url_for(version: str) -> str:
    return f"{DOCTYPE_BASE}{version}.dtd"


def write_doc(doc: TypedDoc, out_dir: str) -> str:
    """Serializa y escribe el doc bajo out_dir con el nombre/compresión del input.

    Devuelve la ruta escrita. La versión de esquema emitida es la declarada por
    el input (tree.doctype_sysid); nunca se "actualiza" (K1).
    """
    data = xmlmini.serialize_doc(doc.tree)
    out_path = os.path.join(out_dir, os.path.basename(doc.info.path))
    write_bytes(out_path, data)
    return out_path


def make_doc(fmt: str, name: str, kind: str | None = None, version: str | None = None,
             crs: str | None = None) -> TypedDoc:
    """Crea un doc nuevo (solo para archivos/entidades nuevos).

    version=None usa la última soportada para el formato (K1).
    """
    version = version or LAST_VERSIONS[fmt]
    tree = MiniTree()
    tree.doctype_name = fmt
    tree.doctype_sysid = schema_url_for(version)
    root = MNode(fmt)
    tree.root.children.append(root)
    if fmt == "network":
        net = root
        attrs = MNode("attributes")
        net.children.append(attrs)
        nodes = MNode("nodes")
        links = MNode("links")
        net.children.append(nodes)
        net.children.append(links)
    elif fmt == "config":
        if crs:
            mod = MNode("module", {"name": "global"})
            mod.children.append(MNode("param", {"name": "coordinateSystem", "value": crs}))
            root.children.append(mod)
    from ..model import FileInfo

    info = FileInfo(path=name, name=name, format=fmt, kind=kind,
                    schema_version=version, sha256="", size=0)
    from ..model import typed_doc_for

    return typed_doc_for(tree, info)
