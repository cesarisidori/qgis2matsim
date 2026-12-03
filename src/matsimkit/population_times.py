"""Normalización explícita de tiempos de una población MATSim, en streaming.

`normalize_population_times` es la utilidad pública que reescribe los tiempos
``'undefined'`` e infiere la cadena temporal (end_time/max_dur de actividades,
trav_time/start_time) leyendo el XML persona a persona: nunca se construye el
árbol completo. Conserva declaración, DOCTYPE, atributos de la raíz,
comentarios, hijos no ``<person>`` y el estilo de EOL; soporta
``.xml/.gz/.bz2/.zst`` (vía `compress`) y edita in situ con ``os.replace``
atómico.

`Scenario.export` NO llama a esta utilidad (R0: una población no editada sale
verbatim); el botón «Limpiar population» del plugin usa el envoltorio in situ
`_normalize_population_times`, que `matsimkit.session` re-exporta como parte de
su superficie pública.

Sin dependencias de QGIS/PyQt ni del resto de `session.py`.
"""
from __future__ import annotations

import codecs
import math
import os
import re
import shutil
import tempfile
import xml.parsers.expat as expat

from .compress import detect_kind, open_binary, write_bytes
from .io.xmlmini import (MComment, MNode, ParseError, StreamHeader, _ESC_ATTR,
                         _ESC_TEXT, _escape, _serialize_elem, _serialize_tail,
                         parse_file, parse_header, walk)
from .model import ACT_TAGS

def normalize_population_times(src: str, dst: str | None = None,
                               config_path: str | None = None
                               ) -> tuple[bool, list[str]]:
    """Limpia e infiere tiempos de una población EN STREAMING (utilidad explícita).

    Reemplaza ``'undefined'`` en ``end_time``/``start_time``/``max_dur`` de las
    actividades (``<activity>`` v6 y ``<act>`` v5, `ACT_TAGS`) y en
    ``dep_time``/``trav_time`` de los legs, y completa la cadena temporal:

    - activity ``end_time`` = ``dep_time`` del leg siguiente;
    - activity ``max_dur`` = ``typicalDuration`` REAL del ``config.xml`` para
      su ``type`` (leído del scoring; nunca un valor hardcodeado);
    - leg ``trav_time`` = ``start_time`` siguiente - ``dep_time`` (si es
      positivo), o ``00:10:00`` cuando no se puede inferir;
    - activity ``start_time`` = ``dep_time`` + ``trav_time`` del leg previo.

    ``src`` y ``dst`` admiten ``.gz``/``.bz2``/``.zst`` (vía `compress`).
    ``dst=None`` (o ``dst == src``) reescribe el archivo EN SITIO con un
    ``os.replace`` atómico. Se conservan la declaración, el DOCTYPE, los
    atributos de la raíz, el ``root.text`` inicial, los comentarios y TODOS los
    hijos de la raíz que no son ``<person>`` (p. ej. ``<attributes>``): solo se
    normalizan las personas. El recorrido es token a token con expat
    (streaming: nunca se construye el árbol completo, sin OOM en poblaciones
    grandes).

    Si no hay nada que corregir el destino NO se re-serializa: in situ el
    archivo no se toca y con ``dst`` distinto se copia byte a byte.

    ``config_path=None`` usa el ``config.xml`` hermano de ``src`` si existe;
    sin config no se inventan duraciones típicas. Devuelve ``(cambios, notas)``.

    `Scenario.export` NO llama a esta función: una población no editada debe
    seguir siendo verbatim (R0). El botón «Limpiar population» del plugin usa
    el envoltorio in situ `_normalize_population_times(path)`.
    """
    if dst is None:
        dst = src
    typicals = _typical_durations(
        config_path if config_path is not None else _default_config_path(src))
    notes: list[str] = []
    in_place = _same_path(src, dst)
    out_dir = os.path.dirname(os.path.abspath(dst))
    body_fd, body_path = tempfile.mkstemp(prefix=".mk_pop_", suffix=".body",
                                          dir=out_dir)
    os.close(body_fd)
    final_fd, final_path = tempfile.mkstemp(prefix=".mk_pop_", suffix=".xml",
                                            dir=out_dir)
    os.close(final_fd)
    transcode_path = None
    try:
        # expat no soporta UTF-32: se transcodifica a un UTF-8 temporal (la
        # salida sigue siendo UTF-32, con su declaración y un solo BOM).
        work_src, forced_encoding, transcode_path = _transcoded_source(
            src, out_dir)
        with open(body_path, "w", encoding="utf-8", newline="") as body:
            changed, header = _write_normalized_body(
                work_src, typicals, notes, body)
        if forced_encoding is not None:
            header.encoding = forced_encoding
        if not changed:
            # Nada que corregir: el destino queda byte a byte igual al origen.
            # In situ no se escribe; con otro dst se copia verbatim.
            if not in_place:
                shutil.copyfile(src, dst)
            return changed, notes
        eol = "\r\n" if header.eol == "crlf" else (
            "\r" if header.eol == "cr" else "\n")
        trailing = header.trailing or ""
        declared = header.encoding or "UTF-8"
        # Un ÚNICO incrementalencoder por intento: los códecs con BOM
        # (UTF-16/UTF-32) lo emiten una sola vez, al primer fragmento.
        for encoding in (declared, "UTF-8"):
            try:
                _compose_document(final_path, header, body_path, eol, trailing,
                                  encoding)
                break
            except (LookupError, UnicodeEncodeError):
                if encoding == "UTF-8":
                    raise
        if detect_kind(dst) is None:
            os.replace(final_path, dst)
        else:
            with open(final_path, "rb") as fh:
                write_bytes(dst, fh.read())
        return changed, notes
    finally:
        for path in (body_path, final_path, transcode_path):
            if path and os.path.exists(path):
                os.remove(path)


def _same_path(first: str, second: str) -> bool:
    """¿Dos rutas apuntan al mismo archivo (para detectar la edición in situ)?"""
    if os.path.normcase(os.path.abspath(first)) \
            == os.path.normcase(os.path.abspath(second)):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _write_normalized_body(src: str, typicals: dict[str, str],
                           notes: list[str], body) -> tuple[bool, StreamHeader]:
    """Escribe el CONTENIDO de la raíz en ``body`` y devuelve ``(changed, header)``.

    Itera token a token los hijos inmediatos de la raíz con expat: el
    ``root.text`` inicial y todos los hijos que no son ``<person>``
    (``<attributes>``, comentarios y sus tails) se emiten verbatim; solo los
    ``<person>`` se normalizan con `_normalize_person`. No construye el árbol
    del documento (memoria acotada por un hijo de la raíz cada vez).
    """
    header = parse_header(src)
    # La declaración puede faltar: el BOM decide el códec (y el encoding de
    # salida) en UTF-16/UTF-32. Sin BOM se respeta la declaración.
    header.encoding = _source_encoding(header, src)
    decoder = codecs.getincrementaldecoder(header.encoding)()
    eol_crlf = eol_lone_cr = eol_pending_cr = False
    trailing_parts = ""
    trailing_dirty = False
    changed = False
    depth = 0
    stack: list[MNode] = []
    pending: list[str] = []
    tail_pending: list[str] = []
    root_text: list[str] = []
    awaiting: MNode | MComment | None = None
    wrote_root_text = False

    def flush() -> None:
        if not pending:
            return
        text = "".join(pending)
        pending.clear()
        if not stack:
            return
        current = stack[-1]
        if current.children:
            last = current.children[-1]
            last.tail = (last.tail or "") + text
        else:
            current.text = (current.text or "") + text

    def emit() -> None:
        nonlocal awaiting, wrote_root_text, changed
        if awaiting is None:
            tail_pending.clear()
            return
        node = awaiting
        if tail_pending:
            node.tail = (node.tail or "") + "".join(tail_pending)
            tail_pending.clear()
        if not wrote_root_text:
            # texto real de la raíz antes del primer hijo (indentación incluida)
            body.write(_escape("".join(root_text), _ESC_TEXT))
            wrote_root_text = True
        if isinstance(node, MNode):
            if node.tag == "person" and _normalize_person(node, typicals, notes):
                changed = True
            body.write(_serialize_elem(node))
        else:
            body.write(f"<!--{node.data}-->")
        body.write(_serialize_tail(node.tail))
        awaiting = None

    def start(name: str, attrs: dict) -> None:
        nonlocal depth
        depth += 1
        if not stack:
            if depth == 1:  # elemento raíz: la cabecera ya la leyó parse_header
                return
            emit()
            stack.append(MNode(name, attrs))
            return
        flush()
        node = MNode(name, attrs)
        stack[-1].children.append(node)
        stack.append(node)

    def end(name: str) -> None:
        nonlocal depth, awaiting
        depth -= 1
        if not stack:
            if depth == 0:  # cierra la raíz: aún queda el tail del último hijo
                emit()
            return
        flush()
        node = stack.pop()
        if not stack:  # era un hijo inmediato de la raíz
            awaiting = node

    def chars(data: str) -> None:
        if stack:
            pending.append(data)
        elif awaiting is not None:
            tail_pending.append(data)
        else:
            root_text.append(data)

    def comment(data: str) -> None:
        nonlocal awaiting
        if not stack:
            emit()
            awaiting = MComment(data)
            return
        flush()
        stack[-1].children.append(MComment(data))

    def scan_text(text: str) -> None:
        """Detecta EOL y el whitespace posterior a la raíz sobre TEXTO (UTF-16/32)."""
        nonlocal eol_crlf, eol_lone_cr, eol_pending_cr
        nonlocal trailing_parts, trailing_dirty
        if not text:
            return
        index = 0
        if eol_pending_cr:
            if text.startswith("\n"):
                eol_crlf = True
                index = 1
            else:
                eol_lone_cr = True
            eol_pending_cr = False
        while True:
            position = text.find("\r", index)
            if position < 0:
                break
            if text.startswith("\n", position + 1):
                eol_crlf = True
                index = position + 2
            elif position + 1 == len(text):
                eol_pending_cr = True
                break
            else:
                eol_lone_cr = True
                index = position + 1
        # trailing = texto tras el ÚLTIMO '>' del documento. Se acota a 1 MiB:
        # si el sufijo deja de ser whitespace, no hay trailing que conservar.
        candidate = text if trailing_dirty else trailing_parts + text
        last = candidate.rfind(">")
        if last >= 0:
            tail = candidate[last + 1:]
            if len(tail) > (1 << 20) and tail.strip():
                trailing_parts, trailing_dirty = "", True
            else:
                trailing_parts, trailing_dirty = tail, False
        elif trailing_dirty:
            trailing_parts = ""
        elif len(candidate) <= (1 << 20) or not candidate.strip():
            trailing_parts = candidate
        else:
            trailing_parts, trailing_dirty = "", True

    parser = expat.ParserCreate()
    parser.buffer_text = False
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.CommentHandler = comment
    saw_crlf = saw_lone_cr = pending_cr = False
    misc_carry = b""
    try:
        with open_binary(src) as fh:
            while True:
                block = fh.read(1 << 17)
                if not block:
                    break
                try:
                    scan_text(decoder.decode(block))
                except UnicodeDecodeError as exc:
                    raise ParseError(f"XML malformado: {exc}") from exc
                parser.Parse(block, False)
            try:
                final_text = decoder.decode(b"", final=True)
            except UnicodeDecodeError as exc:
                raise ParseError(f"XML malformado: {exc}") from exc
            scan_text(final_text)
            parser.Parse(b"", True)
    except expat.ExpatError as exc:
        raise ParseError(f"XML malformado: {exc}") from exc
    if eol_pending_cr:
        eol_lone_cr = True
    header.eol = "crlf" if eol_crlf else ("cr" if eol_lone_cr else "lf")
    header.trailing = (trailing_parts
                       if trailing_parts and not trailing_parts.strip() else "")
    return changed, header


def _normalize_population_times(pop_path: str) -> tuple[bool, list[str]]:
    """Compatibilidad in situ (botón «Limpiar population» del plugin).

    Envoltorio de `normalize_population_times`: reescribe ``pop_path`` de forma
    atómica usando el ``config.xml`` hermano (si existe) para los
    ``typicalDuration``.
    """
    return normalize_population_times(
        pop_path, config_path=_default_config_path(pop_path))


#: Nombres lógicos de los atributos de tiempo y sus variantes históricas
#: (population_v6 usa snake_case; algunas fichas usan camelCase).
_TIME_ATTRS = {
    "end_time": ("end_time", "endTime"),
    "start_time": ("start_time", "startTime"),
    "max_dur": ("max_dur", "maxDur"),
    "dep_time": ("dep_time", "depTime"),
    "trav_time": ("trav_time", "travTime"),
}


def _default_config_path(pop_path: str) -> str | None:
    """``config.xml`` hermano de la población, si existe (fuente de duraciones)."""
    candidate = os.path.join(os.path.dirname(os.path.abspath(pop_path)),
                             "config.xml")
    return candidate if os.path.exists(candidate) else None


def _typical_durations(config_path: str | None) -> dict[str, str]:
    """``activityType → typicalDuration`` declarados en el scoring del config.

    Recorre el anidamiento de ``parameterset type="activityParams"`` (el config
    se carga entero: es pequeño). Un config ausente/ilegible no inventa
    duraciones y un valor ``'undefined'`` se ignora.
    """
    if not config_path or not os.path.exists(config_path):
        return {}
    try:
        tree = parse_file(config_path)
    except (OSError, ParseError):
        return {}
    values: dict[str, str] = {}
    for node in walk(tree.root):
        if node.tag != "parameterset" or node.get("type") != "activityParams":
            continue
        act_type = duration = None
        for param in node.find_all("param"):
            if param.get("name") == "activityType":
                act_type = param.get("value")
            elif param.get("name") == "typicalDuration":
                duration = param.get("value")
        if act_type and duration and duration != "undefined":
            values[act_type] = duration
    return values


def _time_key(node: MNode, name: str) -> str:
    """Clave real del atributo (respeta la variante que ya usa el nodo)."""
    for key in _TIME_ATTRS[name]:
        if key in node.attrs:
            return key
    return _TIME_ATTRS[name][0]


def _time_value(node: MNode, name: str) -> str | None:
    for key in _TIME_ATTRS[name]:
        if key in node.attrs:
            return node.attrs[key]
    return None


def _has_time(node: MNode, name: str) -> bool:
    return any(key in node.attrs for key in _TIME_ATTRS[name])


def _set_time(node: MNode, name: str, value: str) -> None:
    node.attrs[_time_key(node, name)] = value


def _clock_seconds(value: str) -> float:
    """``HH:MM:SS`` (horas > 24 permitidas), ``MM:SS`` o segundos → float."""
    parts = value.split(":")
    try:
        numbers = [float(part) for part in parts]
    except (TypeError, ValueError):
        raise ValueError(f"tiempo no numérico: {value!r}") from None
    if not numbers or any(not math.isfinite(number) for number in numbers):
        raise ValueError(f"tiempo no finito: {value!r}")
    if len(numbers) == 1:
        return numbers[0]
    if len(numbers) == 2:
        return numbers[0] * 3600 + numbers[1] * 60
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    raise ValueError(f"tiempo con formato desconocido: {value!r}")


def _format_clock(seconds: float) -> str:
    """Segundos → ``HH:MM:SS`` (sin envolver a 24 h, como MATSim)."""
    total = int(round(seconds))
    sign = "-" if total < 0 else ""
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _normalize_person(person: MNode, typicals: dict[str, str],
                      notes: list[str]) -> bool:
    """Normaliza un ``<person>`` ya materializado; devuelve si cambió algo."""
    pid = person.get("id", "")
    changed = False
    for plan in person.find_all("plan"):
        children = list(plan.elems())
        activities = [child for child in children if child.tag in ACT_TAGS]
        legs = [child for child in children if child.tag == "leg"]

        for activity in activities:
            for name in ("end_time", "start_time", "max_dur"):
                for key in _TIME_ATTRS[name]:
                    if activity.attrs.get(key) == "undefined":
                        del activity.attrs[key]
                        changed = True
                        notes.append(
                            f"person {pid}: activity {activity.get('type')} "
                            f"{key}='undefined' removido")
        for leg in legs:
            for name in ("dep_time", "trav_time"):
                for key in _TIME_ATTRS[name]:
                    if leg.attrs.get(key) == "undefined":
                        del leg.attrs[key]
                        changed = True
                        notes.append(
                            f"person {pid}: leg {leg.get('mode')} "
                            f"{key}='undefined' removido")

        # end_time desde el leg siguiente; max_dur desde el config si sigue
        # faltando y la actividad tiene continuación (la última no lo necesita).
        for index, activity in enumerate(activities):
            if index >= len(legs):
                break
            dep_time = _time_value(legs[index], "dep_time")
            if dep_time and not _has_time(activity, "end_time") \
                    and not _has_time(activity, "max_dur"):
                _set_time(activity, "end_time", dep_time)
                changed = True
                notes.append(
                    f"person {pid}: activity {activity.get('type')} "
                    f"end_time inferido='{dep_time}' desde siguiente leg dep_time")
            if not _has_time(activity, "end_time") \
                    and not _has_time(activity, "max_dur"):
                duration = typicals.get(activity.get("type") or "")
                if duration:
                    _set_time(activity, "max_dur", duration)
                    changed = True
                    notes.append(
                        f"person {pid}: activity {activity.get('type')} "
                        f"max_dur='{duration}' (typicalDuration del config)")

        # trav_time del leg: start_time siguiente - dep_time, o default.
        for index, leg in enumerate(legs):
            dep_time = _time_value(leg, "dep_time")
            if index + 1 < len(activities):
                start_time = _time_value(activities[index + 1], "start_time")
                if start_time and dep_time and not _has_time(leg, "trav_time"):
                    try:
                        diff = _clock_seconds(start_time) - _clock_seconds(dep_time)
                    except ValueError:
                        diff = None
                    if diff is not None and diff > 0:
                        travel = _format_clock(diff)
                        _set_time(leg, "trav_time", travel)
                        changed = True
                        notes.append(
                            f"person {pid}: leg {leg.get('mode')} "
                            f"trav_time inferido='{travel}' (dep={dep_time}, "
                            f"next start={start_time})")
            if dep_time and not _has_time(leg, "trav_time"):
                _set_time(leg, "trav_time", "00:10:00")
                changed = True
                notes.append(
                    f"person {pid}: leg {leg.get('mode')} "
                    "trav_time default='00:10:00' (no siguiente activity "
                    "start_time o no se pudo inferir)")

        # start_time de la actividad desde el leg previo (dep + trav).
        for index, activity in enumerate(activities):
            if index == 0 or index - 1 >= len(legs):
                continue
            leg = legs[index - 1]
            dep_time = _time_value(leg, "dep_time")
            trav_time = _time_value(leg, "trav_time")
            if not (dep_time and trav_time) or _has_time(activity, "start_time"):
                continue
            try:
                start = _clock_seconds(dep_time) + _clock_seconds(trav_time)
            except ValueError:
                continue
            start_str = _format_clock(start)
            _set_time(activity, "start_time", start_str)
            changed = True
            notes.append(
                f"person {pid}: activity {activity.get('type')} "
                f"start_time inferido='{start_str}' (prev dep={dep_time} + "
                f"trav={trav_time})")
    return changed


def _xml_preamble(header, encoding: str) -> str:
    """Declaración + DOCTYPE + tag de raíz abierto, con los attrs originales."""
    text = (f'<?xml version="{header.xml_version or "1.0"}" '
            f'encoding="{encoding}"?>\n')
    name = header.doctype_name
    if name:
        sysid = header.doctype_sysid
        pubid = header.doctype_pubid
        if pubid:
            text += f'<!DOCTYPE {name} PUBLIC "{pubid}" "{sysid or ""}">\n'
        elif sysid:
            text += f'<!DOCTYPE {name} SYSTEM "{sysid}">\n'
        else:
            text += f"<!DOCTYPE {name}>\n"
    attrs = "".join(f' {key}="{_escape(value, _ESC_ATTR)}"'
                    for key, value in header.root_attrs.items())
    return text + f"<{header.root_tag or 'population'}{attrs}>"


_XML_ENCODING_DECL = re.compile(r'encoding\s*=\s*(["\'])[^"\']*\1')


def _rewrite_declared_encoding(text: str) -> str:
    """Cambia la declaración XML a UTF-8 SOLO en la copia transcodificada."""
    return _XML_ENCODING_DECL.sub('encoding="UTF-8"', text, count=1)


def _transcoded_source(src: str,
                       out_dir: str) -> tuple[str, str | None, str | None]:
    """Copia UTF-8 temporal para fuentes UTF-32 (expat no soporta UTF-32).

    Devuelve ``(ruta_a_leer, encoding_de_salida_o_None, temporal_o_None)``. La
    detección usa el BOM del stream ya descomprimido. La declaración de la copia
    se reescribe a UTF-8 para que expat la acepte; la salida conserva UTF-32
    (declaración y un único BOM, puesto por `_compose_document`).
    """
    try:
        with open_binary(src) as fh:
            head = fh.read(4)
    except OSError:
        return src, None, None
    if not (head.startswith(codecs.BOM_UTF32_LE)
            or head.startswith(codecs.BOM_UTF32_BE)):
        return src, None, None
    fd, path = tempfile.mkstemp(prefix=".mk_pop_", suffix=".utf8.xml",
                                dir=out_dir)
    os.close(fd)
    decoder = codecs.getincrementaldecoder("utf-32")()
    first = True
    try:
        with open(path, "w", encoding="utf-8", newline="") as out, \
                open_binary(src) as source:
            while True:
                block = source.read(1 << 17)
                if not block:
                    break
                text = decoder.decode(block)
                if first and text:
                    text = _rewrite_declared_encoding(text)
                    first = False
                out.write(text)
            try:
                tail = decoder.decode(b"", final=True)
            except UnicodeDecodeError as exc:
                raise ParseError(f"XML malformado: {exc}") from exc
            if first and tail:
                tail = _rewrite_declared_encoding(tail)
            out.write(tail)
    except Exception:
        os.remove(path)
        raise
    return path, "UTF-32", path


def _source_encoding(header: StreamHeader, src: str) -> str:
    """Códec de ENTRADA/SALIDA: el BOM manda (UTF-16/UTF-32); si no, la declaración."""
    try:
        with open_binary(src) as fh:
            head = fh.read(4)
    except OSError:
        head = b""
    # UTF-32 antes que UTF-16: el BOM LE de 32 bits empieza con el de 16.
    for bom, name in ((codecs.BOM_UTF32_LE, "UTF-32"),
                      (codecs.BOM_UTF32_BE, "UTF-32"),
                      (codecs.BOM_UTF16_LE, "UTF-16"),
                      (codecs.BOM_UTF16_BE, "UTF-16")):
        if head.startswith(bom):
            return name
    return (header.encoding or "UTF-8").strip() or "UTF-8"


def _apply_eol(text: str, eol: str) -> str:
    """Aplica el estilo EOL del original a los ``\\n`` normalizados por expat."""
    if eol != "\n":
        text = text.replace("\n", eol)
    return text


def _compose_document(path: str, header: StreamHeader, body_path: str,
                      eol: str, trailing: str, encoding: str) -> None:
    """Escribe el XML final con UN solo incrementalencoder.

    ``body_path`` guarda el contenido de la raíz ya serializado en UTF-8; aquí
    se antepone la cabecera y se añaden cierre y trailing. Un único encoder por
    intento garantiza que los códecs con BOM (UTF-16/UTF-32) lo emitan una sola
    vez, al primer fragmento. ``trailing`` viene decodificado de los bytes
    originales (ya trae su EOL), así que no se normaliza.
    """
    root_tag = header.root_tag or "population"
    encoder = codecs.getincrementalencoder(encoding)()

    with open(path, "wb") as out:

        def write_text(text: str, *, with_eol: bool = True) -> None:
            if with_eol:
                text = _apply_eol(text, eol)
            data = encoder.encode(text)
            if data:
                out.write(data)

        write_text(_xml_preamble(header, encoding))
        with open(body_path, "r", encoding="utf-8", newline="") as body:
            while True:
                chunk = body.read(1 << 20)
                if not chunk:
                    break
                write_text(chunk)
        write_text(f"</{root_tag}>")
        write_text(trailing, with_eol=False)
        data = encoder.encode("", final=True)
        if data:
            out.write(data)

