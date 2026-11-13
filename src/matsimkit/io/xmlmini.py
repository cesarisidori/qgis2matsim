"""Mini árbol XML con parseo incremental (pyexpat) y serialización fiel.

Decisiones de fidelidad (R1/R2, K1):
- Preserva orden de elementos y de atributos (expat entrega en orden de documento).
- Preserva comentarios, y el whitespace original vía text/tail (indentación intacta).
- Preserva DOCTYPE (nombre + SYSTEM id) y declaración XML (versión/encoding): K1.
- CDATA se re-serializa escapado (semánticamente idéntico); entidades se expanden
  y re-escapan en UTF-8. R0 nunca re-serializa: passthrough copia bytes verbatim.
- Fallback SAX: pyexpat ES el parser stdlib; lxml queda como acelerador opcional
  (extra `fast`) y no es requisito.
"""
from __future__ import annotations

import xml.parsers.expat as expat
from typing import BinaryIO, Iterable, Iterator, Optional

# el parser no debe importar lxml aquí: se añadirá como ruta opcional en F4


class MNode:
    """Elemento XML genérico. attrs en orden de documento; text/tail con whitespace original."""

    __slots__ = ("tag", "attrs", "children", "text", "tail")

    def __init__(self, tag: str, attrs: dict | None = None, text: str | None = None,
                 tail: str | None = None) -> None:
        self.tag = tag
        self.attrs: dict[str, str] = dict(attrs) if attrs else {}
        self.children: list[MNode | MComment] = []
        self.text = text
        self.tail = tail

    def find(self, tag: str) -> Optional["MNode"]:
        for c in self.children:
            if isinstance(c, MNode) and c.tag == tag:
                return c
        return None

    def find_all(self, tag: str) -> Iterator["MNode"]:
        for c in self.children:
            if isinstance(c, MNode) and c.tag == tag:
                yield c

    def elems(self) -> Iterator["MNode"]:
        for c in self.children:
            if isinstance(c, MNode):
                yield c

    def get(self, name: str, default: str | None = None) -> str | None:
        return self.attrs.get(name, default)

    def set_attr(self, name: str, value: str) -> None:
        self.attrs[name] = value

    def is_root(self) -> bool:
        return self.tag == "#root"


class MComment:
    __slots__ = ("data", "tail")

    def __init__(self, data: str) -> None:
        self.data = data
        self.tail: str | None = None


class ParseError(ValueError):
    pass


class MiniTree:
    """Documento parseado: declaración XML + DOCTYPE + raíz."""

    __slots__ = ("xml_version", "encoding", "doctype_name", "doctype_sysid",
                 "doctype_pubid", "root")

    def __init__(self) -> None:
        self.xml_version = "1.0"
        self.encoding = "UTF-8"
        self.doctype_name: str | None = None
        self.doctype_sysid: str | None = None
        self.doctype_pubid: str | None = None
        self.root = MNode("#root")

    @property
    def root_elem(self) -> MNode:
        for c in self.root.children:
            if isinstance(c, MNode):
                return c
        raise ParseError("documento sin elemento raíz")

    @property
    def schema_url(self) -> str | None:
        """SYSTEM id del DOCTYPE (la 'versión' de esquema en MATSim va en el DTD)."""
        return self.doctype_sysid

    def schema_version(self) -> str | None:
        """Extrae la versión del nombre del DTD: 'network_v2.dtd' -> 'network_v2'."""
        url = self.doctype_sysid
        if not url:
            return None
        base = url.rstrip("/").rsplit("/", 1)[-1]
        if base.endswith(".dtd"):
            return base[:-4]
        return None


def parse_file(path: str) -> MiniTree:
    from ..compress import open_binary

    with open_binary(path) as fh:
        return parse_stream(fh)


def parse_stream(fh: BinaryIO) -> MiniTree:
    """Parseo incremental (pyexpat) a MiniTree."""
    tree = MiniTree()
    root = tree.root
    stack: list[MNode] = [root]
    cur = root
    pending: list[str] = []

    def flush_text() -> None:
        if not pending:
            return
        s = "".join(pending)
        pending.clear()
        if cur.children:
            last = cur.children[-1]
            last.tail = (last.tail or "") + s
        else:
            cur.text = (cur.text or "") + s

    def start(name: str, attrs: dict) -> None:
        flush_text()
        nonlocal cur
        node = MNode(name, attrs)
        cur.children.append(node)
        stack.append(node)
        cur = node

    def end(name: str) -> None:
        flush_text()
        nonlocal cur
        stack.pop()
        cur = stack[-1]

    def chars(data: str) -> None:
        pending.append(data)

    def comment(data: str) -> None:
        flush_text()
        cur.children.append(MComment(data))

    def doctype(name: str, sysid: str | None, pubid: str | None,
                has_internal: bool) -> None:
        tree.doctype_name = name
        tree.doctype_sysid = sysid
        tree.doctype_pubid = pubid
        if has_internal:
            # MATSim no usa internal subsets; se avisa pero se parsea
            raise ParseError(
                f"DOCTYPE con internal subset no soportado en F1: {name}")

    p = expat.ParserCreate()
    p.buffer_text = False
    p.StartElementHandler = start
    p.EndElementHandler = end
    p.CharacterDataHandler = chars
    p.CommentHandler = comment
    p.StartDoctypeDeclHandler = doctype
    p.XmlDeclHandler = _make_xmldecl(tree)
    try:
        while True:
            block = fh.read(1 << 20)
            if not block:
                break
            p.Parse(block, False)
        p.Parse(b"", True)
    except expat.ExpatError as exc:
        raise ParseError(f"XML malformado: {exc}") from exc
    return tree


def _make_xmldecl(tree: MiniTree):
    def handler(version: str | None, encoding: str | None, standalone: int | None) -> None:
        if version:
            tree.xml_version = version
        if encoding:
            tree.encoding = encoding.upper()
    return handler


# ---------------------------------------------------------------- serialización

_ESC_ATTR = {"&": "&amp;", "<": "&lt;", '"': "&quot;"}
_ESC_TEXT = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}


def _escape(s: str, table: dict[str, str]) -> str:
    for ch, rep in table.items():
        s = s.replace(ch, rep)
    return s


def serialize_doc(tree: MiniTree) -> bytes:
    """Serializa a bytes UTF-8, preservando versión/DOCTYPE/whitespace (K1)."""
    out = bytearray()
    out += f'<?xml version="{tree.xml_version}" encoding="{tree.encoding}"?>'.encode()
    out += b"\n"
    if tree.doctype_name:
        if tree.doctype_sysid:
            out += f'<!DOCTYPE {tree.doctype_name} SYSTEM "{tree.doctype_sysid}">\n'.encode()
        elif tree.doctype_pubid:
            out += (f'<!DOCTYPE {tree.doctype_name} PUBLIC "{tree.doctype_pubid}"'
                    f' "{tree.doctype_sysid or ""}">\n').encode()
        else:
            out += f"<!DOCTYPE {tree.doctype_name}>\n".encode()
    body = _serialize_elem(tree.root_elem)
    out += body
    out += (tree.root_elem.tail or "").encode()
    return bytes(out)


def _serialize_elem(node: MNode) -> bytes:
    out = bytearray()
    out += b"<"
    out += node.tag.encode()
    for k, v in node.attrs.items():
        out += f' {k}="{_escape(v, _ESC_ATTR)}"'.encode()
    if not node.children and node.text is None:
        out += b"/>"
        return bytes(out)
    out += b">"
    if node.text:
        out += _escape(node.text, _ESC_TEXT).encode()
    for c in node.children:
        if isinstance(c, MComment):
            out += f"<!--{c.data}-->".encode()
            if c.tail:
                out += c.tail.encode()
        else:
            out += _serialize_elem(c)
            if c.tail:
                out += c.tail.encode()
    out += f"</{node.tag}>".encode()
    return bytes(out)


def canonical_attrs(node: MNode) -> list[tuple[str, str]]:
    """Atributos ordenados canónicamente (para diff R2)."""
    return sorted(node.attrs.items())


def walk(node: MNode) -> Iterator[MNode]:
    yield node
    for c in node.children:
        if isinstance(c, MNode):
            yield from walk(c)
