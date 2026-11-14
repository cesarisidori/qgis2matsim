"""Mini árbol XML con parseo incremental (pyexpat) y serialización fiel.

Decisiones de fidelidad (R1/R2, K1):
- Preserva orden de elementos y de atributos (expat entrega en orden de documento).
- Preserva comentarios, y el whitespace original vía text/tail (indentación intacta).
- Preserva DOCTYPE (nombre + SYSTEM id) y declaración XML (versión/encoding): K1.
- CDATA se re-serializa escapado (semánticamente idéntico); entidades se expanden
  y re-escapan en la codificación declarada (o UTF-8 si el contenido no cabe).
  R0 nunca re-serializa: passthrough copia bytes verbatim.
- Preserva el estilo EOL del documento (LF/CRLF/CR), detectado en los bytes
  crudos antes de que expat normalice CRLF/CR a LF (R0 byte a byte).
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
    """Documento parseado: declaración XML + DOCTYPE + raíz.

    ``eol`` recuerda el estilo de fin de línea de los bytes originales
    (``"lf"``, ``"crlf"`` o ``"cr"``): expat normaliza CRLF/CR a LF al parsear
    (obligatorio por la spec), así que la serialización lo restituye para que la
    fidelidad byte a byte incluya también el estilo EOL (R0).

    ``trailing`` guarda el whitespace posterior al elemento raíz: expat no lo
    entrega a ningún handler, así que se captura de los bytes crudos para que el
    documento re-serializado termine igual que el original.
    """

    __slots__ = ("xml_version", "encoding", "doctype_name", "doctype_sysid",
                 "doctype_pubid", "root", "eol", "trailing")

    def __init__(self) -> None:
        self.xml_version = "1.0"
        self.encoding = "UTF-8"
        self.doctype_name: str | None = None
        self.doctype_sysid: str | None = None
        self.doctype_pubid: str | None = None
        self.eol = "lf"
        self.trailing = ""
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
    """Parsea un archivo (admite .gz/.bz2/.zst) conservando su estilo EOL."""
    from ..compress import open_binary

    with open_binary(path) as fh:
        return parse_stream(fh)


def _scan_eol(block: bytes, crlf: bool, lone_cr: bool,
              pending_cr: bool) -> tuple[bool, bool, bool]:
    """Acumula el estilo EOL de un bloque crudo.

    Un CR en el último byte del bloque queda pendiente: su LF puede llegar en el
    bloque siguiente (``pending_cr``).
    """
    pos = 0
    if pending_cr:
        if block.startswith(b"\n"):
            crlf = True
            pos = 1
        else:
            lone_cr = True
    while True:
        idx = block.find(b"\r", pos)
        if idx < 0:
            return crlf, lone_cr, False
        if block.startswith(b"\n", idx + 1):
            crlf = True
            pos = idx + 2
        elif idx + 1 == len(block):
            return crlf, lone_cr, True
        else:
            lone_cr = True
            pos = idx + 1


def parse_stream(fh: BinaryIO) -> MiniTree:
    """Parseo incremental (pyexpat) a MiniTree.

    Detecta el estilo EOL y el whitespace posterior a la raíz en los bytes crudos
    (antes de que expat normalice CRLF/CR a LF y descarte el Misc final) y los
    guarda en ``tree.eol`` / ``tree.trailing``.
    """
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
    saw_crlf = saw_lone_cr = pending_cr = False
    misc_carry = b""
    try:
        while True:
            block = fh.read(1 << 20)
            if not block:
                break
            saw_crlf, saw_lone_cr, pending_cr = _scan_eol(
                block, saw_crlf, saw_lone_cr, pending_cr)
            misc_carry = _scan_trailing(block, misc_carry)
            p.Parse(block, False)
        p.Parse(b"", True)
    except expat.ExpatError as exc:
        raise ParseError(f"XML malformado: {exc}") from exc
    if pending_cr:  # CR al final del documento: expat también lo normaliza
        saw_lone_cr = True
    tree.eol = "crlf" if saw_crlf else ("cr" if saw_lone_cr else "lf")
    tree.trailing = _decode_trailing(misc_carry, tree.encoding)
    return tree


def _scan_trailing(block: bytes, carry: bytes) -> bytes:
    """Bytes posteriores al último ``>`` del stream: Misc tras la raíz."""
    idx = block.rfind(b">")
    if idx < 0:
        return carry + block
    return block[idx + 1:]


def _decode_trailing(raw: bytes, encoding: str) -> str:
    """Whitespace tras la raíz, decodificado; cualquier otro contenido se descarta
    (no soportado: solo se preserva el sufijo insignificante del documento)."""
    if not raw:
        return ""
    try:
        text = raw.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return ""
    return text if not text.strip() else ""


def _make_xmldecl(tree: MiniTree):
    def handler(version: str | None, encoding: str | None, standalone: int | None) -> None:
        if version:
            tree.xml_version = version
        if encoding:
            tree.encoding = encoding.upper()
    return handler


# ---------------------------------------------------------------- serialización

# \n, \r y \t se escapan como referencias de carácter: expat normaliza el
# whitespace literal de los atributos al leer, así que emitirlos crudos cambiaría
# el valor leído (R1).
_ESC_ATTR = {"&": "&amp;", "<": "&lt;", '"': "&quot;",
             "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"}
_ESC_TEXT = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\r": "&#13;"}


def _escape(s: str, table: dict[str, str]) -> str:
    for ch, rep in table.items():
        s = s.replace(ch, rep)
    return s


def serialize_doc(tree: MiniTree) -> bytes:
    """Serializa en la codificación declarada (redeclara UTF-8 si no es posible).

    Los bytes se emiten con el codec de la declaración (ISO-8859-1, UTF-16, ...),
    no siempre UTF-8: de lo contrario el documento declara un encoding que sus
    bytes no respetan (K1). Si el codec no existe o no puede representar el
    contenido, la declaración pasa a UTF-8.

    La fidelidad byte a byte incluye el estilo EOL del original (``tree.eol``) y
    el whitespace posterior a la raíz (``tree.trailing``): expat normaliza
    CRLF/CR a LF al leer y descarta el Misc final, así que aquí se restituyen
    sobre la salida ya escapada. Las entidades ``&#10;``/``&#13;`` de los
    atributos no se ven afectadas (son ASCII, no saltos literales).

    El cuerpo recorre todos los hijos del contenedor virtual ``tree.root``: los
    comentarios del prólogo (antes de la raíz) y de la cola (después) que
    `parse_stream` cuelga ahí, además del elemento raíz, cada uno con su tail.
    Así un config con cabecera ``<!-- ... -->`` la conserva (R1).

    Fuera del elemento raíz expat no entrega el whitespace (Misc) a ningún
    handler, así que un comentario de prólogo sin tail se separa con un salto
    de línea restituido: es el formato de los configs de MATSim y produce bytes
    idénticos al original en ese caso.
    """
    if not any(isinstance(c, MNode) for c in tree.root.children):
        raise ParseError("documento sin elemento raíz")
    parts: list[str] = []
    last = len(tree.root.children) - 1
    for index, child in enumerate(tree.root.children):
        if isinstance(child, MComment):
            parts.append(f"<!--{child.data}-->")
            tail = _serialize_tail(child.tail)
            if not tail and index < last:
                tail = "\n"
            parts.append(tail)
        else:
            parts.append(_serialize_elem(child) + _serialize_tail(child.tail))
    body = "".join(parts)
    encoding = tree.encoding or "UTF-8"
    try:
        body.encode(encoding)
    except (LookupError, UnicodeEncodeError):
        encoding = "UTF-8"
    head = f'<?xml version="{tree.xml_version}" encoding="{encoding}"?>\n'
    if tree.doctype_name:
        if tree.doctype_sysid:
            head += f'<!DOCTYPE {tree.doctype_name} SYSTEM "{tree.doctype_sysid}">\n'
        elif tree.doctype_pubid:
            head += (f'<!DOCTYPE {tree.doctype_name} PUBLIC "{tree.doctype_pubid}"'
                     f' "{tree.doctype_sysid or ""}">\n')
        else:
            head += f"<!DOCTYPE {tree.doctype_name}>\n"
    text = head + body
    if tree.eol == "crlf":
        text = text.replace("\n", "\r\n")
    elif tree.eol == "cr":
        text = text.replace("\n", "\r")
    # el Misc final ya viene con sus bytes originales: no se normaliza
    text += tree.trailing
    return text.encode(encoding)


def _serialize_tail(tail: str | None) -> str:
    """Tail escapado como el texto: los tails solo llevan whitespace en documentos
    sin entidades, y el whitespace no se altera (R0/R1)."""
    if not tail:
        return ""
    return _escape(tail, _ESC_TEXT)


def _serialize_elem(node: MNode) -> str:
    parts = ["<", node.tag]
    for k, v in node.attrs.items():
        parts.append(f' {k}="{_escape(v, _ESC_ATTR)}"')
    if not node.children and node.text is None:
        parts.append("/>")
        return "".join(parts)
    parts.append(">")
    if node.text:
        parts.append(_escape(node.text, _ESC_TEXT))
    for c in node.children:
        if isinstance(c, MComment):
            parts.append(f"<!--{c.data}-->")
            parts.append(_serialize_tail(c.tail))
        else:
            parts.append(_serialize_elem(c))
            parts.append(_serialize_tail(c.tail))
    parts.append(f"</{node.tag}>")
    return "".join(parts)


def canonical_attrs(node: MNode) -> list[tuple[str, str]]:
    """Atributos ordenados canónicamente (para diff R2)."""
    return sorted(node.attrs.items())


def walk(node: MNode) -> Iterator[MNode]:
    yield node
    for c in node.children:
        if isinstance(c, MNode):
            yield from walk(c)
