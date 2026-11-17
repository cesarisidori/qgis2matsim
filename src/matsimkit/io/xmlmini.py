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
        return _schema_version(self.doctype_sysid)


def _schema_version(url: str | None) -> str | None:
    """'.../population_v6.dtd' -> 'population_v6' (None sin DOCTYPE)."""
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


# ---------------------------------------------------------------- cabecera / streaming


class StreamHeader:
    """Cabecera de un XML (xml-decl + DOCTYPE + raíz) leída sin construir el árbol.

    La rellenan `parse_header` e `iter_subtrees`: declaración, DOCTYPE y
    atributos de la raíz están disponibles en cuanto el parser alcanza el
    elemento raíz. ``eol`` y ``trailing`` solo quedan COMPLETOS cuando
    `iter_subtrees` recorre el archivo entero (en `parse_header` se quedan en
    sus defaults, porque la lectura se corta en la raíz).
    """

    __slots__ = ("xml_version", "encoding", "doctype_name", "doctype_sysid",
                 "doctype_pubid", "root_tag", "root_attrs", "eol", "trailing")

    def __init__(self) -> None:
        self.xml_version = "1.0"
        self.encoding = "UTF-8"
        self.doctype_name: str | None = None
        self.doctype_sysid: str | None = None
        self.doctype_pubid: str | None = None
        self.root_tag: str | None = None
        self.root_attrs: dict[str, str] = {}
        self.eol = "lf"
        self.trailing = ""

    def schema_version(self) -> str | None:
        """Versión de esquema del DOCTYPE ('population_v6'), igual que MiniTree."""
        return _schema_version(self.doctype_sysid)

    def to_tree(self) -> MiniTree:
        """MiniTree reducido a cabecera + raíz SIN hijos.

        Es el envoltorio de metadatos de una población cargada en streaming
        (`PopulationDoc(..., streamed=True)`): conserva xml-decl, DOCTYPE,
        atributos de la raíz y EOL, pero no materializa ningún hijo. NO
        serializarlo como documento completo: el export R0 de population copia
        el archivo original y nunca usa este árbol.
        """
        tree = MiniTree()
        tree.xml_version = self.xml_version
        tree.encoding = self.encoding
        tree.doctype_name = self.doctype_name
        tree.doctype_sysid = self.doctype_sysid
        tree.doctype_pubid = self.doctype_pubid
        tree.eol = self.eol
        tree.trailing = self.trailing
        if self.root_tag:
            tree.root.children.append(MNode(self.root_tag, self.root_attrs))
        return tree


class _StopHeader(Exception):
    """Corta el parseo al alcanzar la raíz (solo `parse_header`)."""


def _make_doctype(target: "MiniTree | StreamHeader"):
    def handler(name: str, sysid: str | None, pubid: str | None,
                has_internal: bool) -> None:
        target.doctype_name = name
        target.doctype_sysid = sysid
        target.doctype_pubid = pubid
        if has_internal:
            # MATSim no usa internal subsets; se avisa pero se parsea
            raise ParseError(
                f"DOCTYPE con internal subset no soportado en F1: {name}")
    return handler


def parse_header(path: str) -> StreamHeader:
    """Lee SOLO la cabecera de un XML: xml-decl, DOCTYPE y atributos de la raíz.

    Para en cuanto empieza el elemento raíz (no construye árbol, no valida el
    resto del documento): es la sonda con la que `Scenario.load` clasifica un
    archivo antes de decidir si lo materializa entero o en streaming. Admite
    `.gz/.bz2/.zst` como el resto del módulo y lanza `ParseError` si la
    cabecera ya es XML malformado (el caller decide si cae al parseo completo
    para reportar el error por la vía normal).
    """
    from ..compress import open_binary

    header = StreamHeader()
    depth = 0

    def start(name: str, attrs: dict) -> None:
        nonlocal depth
        depth += 1
        if depth == 1:
            header.root_tag = name
            header.root_attrs = dict(attrs)
            raise _StopHeader

    p = expat.ParserCreate()
    p.buffer_text = False
    p.StartElementHandler = start
    p.StartDoctypeDeclHandler = _make_doctype(header)
    p.XmlDeclHandler = _make_xmldecl(header)
    try:
        with open_binary(path) as fh:
            while True:
                block = fh.read(1 << 16)
                if not block:
                    p.Parse(b"", True)
                    break
                try:
                    p.Parse(block, False)
                except _StopHeader:
                    break
    except expat.ExpatError as exc:
        raise ParseError(f"XML malformado: {exc}") from exc
    return header


#: Bytes por bloque de `iter_subtrees` (64-256 KB). El pico no lo fija el
#: subtree más grande sino los subtrees que cierran dentro de un mismo bloque:
#: `ready` los retiene hasta que el consumidor los drena. 128 KB mantiene el
#: lote en unos cientos de personas en el population de MATSim (~700 B/persona).
DEFAULT_STREAM_BLOCK = 128 * 1024


class SubtreeStream:
    """Itera los hijos ``<child_tag>`` del elemento raíz, uno a uno.

    No construye el árbol completo: el pico real es O(nº de subtrees cerrados
    en un bloque + bloque + subtree pendiente), no O(documento × 9-13) como
    `parse_stream`. El parser entrega un lote por cada bloque de lectura
    (`block_size`, 128 KB por defecto); con ~700 B por persona son unos cientos
    de personas retenidas hasta que el consumidor las drena. Bajar el bloque
    reduce el lote a costa de más lecturas; subirlo lo aumenta. Cada `MNode`
    entregado sale de scope al avanzar el consumidor, que puede procesarlo (o
    no) sin retenerlo.

    Fidelidad: el nodo conserva atributos en orden de documento, comentarios y
    text/tail (mismo criterio que `parse_stream`), de modo que un `<person>` es
    idéntico al que produciría el árbol, **incluido su tail** (el texto entre
    ``</person>`` y el siguiente nodo de la raíz). Por eso el subtree se
    entrega al abrirse el siguiente hijo de la raíz (o al cerrarse la raíz), no
    justo en ``</person>``: sin ver el texto posterior no se puede fijar el
    tail. El whitespace/Misc de la raíz que no es tail de un subtree (antes del
    primer hijo, o tras un comentario) se descarta: el documento reconstruido
    por partes no es serializable, a diferencia de `MiniTree`.
    `header.eol`/`header.trailing` sí se acumulan de los bytes crudos para no
    perder esa información si en el futuro se necesita.

    Errores: `ParseError` (XML malformado, igual que `parse_stream`) y
    `CompressUnavailable` (`.zst` sin backend, vía `compress.open_binary`).

    Uso: es iterable y también contexto (cierra el archivo al salir); un
    `break` no cierra el archivo hasta que el caller llame `close()` o el
    generador se recolecte, así que conviene `with`.
    """

    def __init__(self, path: str, child_tag: str,
                 block_size: int = DEFAULT_STREAM_BLOCK) -> None:
        self.path = path
        self.child_tag = child_tag
        self.block_size = max(1, int(block_size))
        self.header = StreamHeader()
        self._gen: Optional[Iterator[MNode]] = None
        self._closed = False

    def __iter__(self) -> "SubtreeStream":
        return self

    def __next__(self) -> MNode:
        if self._closed:
            raise StopIteration
        if self._gen is None:
            self._gen = self._iter()
        return next(self._gen)

    def close(self) -> None:
        """Cierra el archivo; el iterador queda agotado (no reinicia)."""
        self._closed = True
        gen, self._gen = self._gen, None
        if gen is not None:
            gen.close()

    def __enter__(self) -> "SubtreeStream":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def mini_tree(self) -> MiniTree:
        """MiniTree de metadatos (cabecera + raíz vacía) visto hasta este punto."""
        return self.header.to_tree()

    def _iter(self) -> Iterator[MNode]:
        from ..compress import open_binary

        with open_binary(self.path) as fh:
            yield from self._parse(fh)

    def _parse(self, fh: BinaryIO) -> Iterator[MNode]:
        header = self.header
        depth = 0
        stack: list[MNode] = []
        ready: list[MNode] = []
        pending: list[str] = []       # texto DENTRO del subtree abierto
        tail_pending: list[str] = []  # texto de la raíz tras cerrar un subtree
        awaiting: MNode | None = None  # subtree cerrado esperando su tail
        person_depth = 0  # profundidad del elemento raíz del subtree abierto

        def flush() -> None:
            if not pending:
                return
            s = "".join(pending)
            pending.clear()
            if not stack:  # no debería ocurrir: `chars` filtra por stack
                return
            cur = stack[-1]
            if cur.children:
                last = cur.children[-1]
                last.tail = (last.tail or "") + s
            else:
                cur.text = (cur.text or "") + s

        def finish_awaiting() -> None:
            """Cierra un subtree con el texto que le sigue como tail (como el árbol)."""
            nonlocal awaiting
            if awaiting is None:
                tail_pending.clear()
                return
            if tail_pending:
                awaiting.tail = (awaiting.tail or "") + "".join(tail_pending)
                tail_pending.clear()
            ready.append(awaiting)
            awaiting = None

        def start(name: str, attrs: dict) -> None:
            nonlocal depth, person_depth
            depth += 1
            if not stack:
                if depth == 1:
                    header.root_tag = name
                    header.root_attrs = dict(attrs)
                    return
                # Cualquier hijo de la raíz cierra el tail del subtree anterior
                # (el whitespace intermedio pertenece a ese subtree, no a la raíz).
                finish_awaiting()
                if name == self.child_tag:
                    person_depth = depth
                    stack.append(MNode(name, attrs))
                return
            flush()
            node = MNode(name, attrs)
            stack[-1].children.append(node)
            stack.append(node)

        def end(name: str) -> None:
            nonlocal depth, awaiting, person_depth
            depth -= 1
            if not stack:
                if depth == 0:  # cierra la raíz: aún queda el tail del último
                    finish_awaiting()
                return
            flush()
            node = stack.pop()
            # Poda SOLO al cerrar el elemento raíz del subtree, no al de su
            # último hijo: el texto posterior a ese hijo aún no ha llegado.
            if person_depth and depth == person_depth - 1:
                person_depth = 0
                awaiting = node

        def chars(data: str) -> None:
            if stack:
                pending.append(data)
            elif awaiting is not None:
                tail_pending.append(data)

        def comment(data: str) -> None:
            if not stack:
                # Un comentario de la raíz también delimita el tail del subtree.
                finish_awaiting()
                return
            flush()
            stack[-1].children.append(MComment(data))

        p = expat.ParserCreate()
        p.buffer_text = False
        p.StartElementHandler = start
        p.EndElementHandler = end
        p.CharacterDataHandler = chars
        p.CommentHandler = comment
        p.StartDoctypeDeclHandler = _make_doctype(header)
        p.XmlDeclHandler = _make_xmldecl(header)
        saw_crlf = saw_lone_cr = pending_cr = False
        misc_carry = b""
        try:
            while True:
                block = fh.read(self.block_size)
                if not block:
                    break
                saw_crlf, saw_lone_cr, pending_cr = _scan_eol(
                    block, saw_crlf, saw_lone_cr, pending_cr)
                misc_carry = _scan_trailing(block, misc_carry)
                p.Parse(block, False)
                if ready:
                    produced, ready = ready, []
                    for node in produced:
                        yield node
            p.Parse(b"", True)
            finish_awaiting()
            if ready:
                produced, ready = ready, []
                for node in produced:
                    yield node
        except expat.ExpatError as exc:
            raise ParseError(f"XML malformado: {exc}") from exc
        if pending_cr:
            saw_lone_cr = True
        header.eol = "crlf" if saw_crlf else ("cr" if saw_lone_cr else "lf")
        header.trailing = _decode_trailing(misc_carry, header.encoding)


def iter_subtrees(path: str, child_tag: str,
                  block_size: int = DEFAULT_STREAM_BLOCK) -> SubtreeStream:
    """Iterador incremental de los ``<child_tag>`` hijos de la raíz del archivo.

    Ver `SubtreeStream` (memoria, fidelidad, cierre y errores). Es la vía de
    materialización de poblaciones grandes: cada persona se procesa y se suelta
    sin construir el MiniTree completo. `block_size` (64-256 KB) cambia el lote
    de subtrees que el parser retiene por bloque; no afecta a la fidelidad.
    """
    return SubtreeStream(path, child_tag, block_size)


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

    p = expat.ParserCreate()
    p.buffer_text = False
    p.StartElementHandler = start
    p.EndElementHandler = end
    p.CharacterDataHandler = chars
    p.CommentHandler = comment
    p.StartDoctypeDeclHandler = _make_doctype(tree)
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
