"""Escritor en streaming de `population.xml` (population_v6), puro sin QGIS.

Por qué no reusa `io/writers.write_doc` (diseño §3.1): ese camino serializa el
MiniTree completo de un documento ya cargado; para 100 k–500 k personas lo
construiría entero en RAM. Aquí la cabecera (xml-decl + DOCTYPE + raíz +
`<attributes>` de raíz) se emite una vez y cada `<person>` se serializa y
escribe individualmente, nunca materializando el documento.

Errores y decisiones documentadas (notas de diseño §3):
- Los planes inválidos y las actividades/legs malformados levantan
  `InvalidPlanError` (subclase de `ValueError`, así los llamadores que hoy
  atrapan ValueError siguen funcionando). Se elige RECHAZAR, no corregir en
  silencio: el escritor es el último control antes de que MATSim rechace el
  archivo, y una desviación silenciosa (p. ej. recortar un `end_time` final)
  escondería bugs de lógica aguas arriba.
- La primera actividad de un plan de más de un elemento exige `end_time`
  (POP-006 en modo estricto) y la última NO puede llevar `end_time` (plan
  cerrado): sin ubicación (`link`/`facility`/coordenadas finitas) se rechaza
  (POP-003 en modo estricto) y todo `Leg` exige `mode` (POP-004).
- Los atributos de persona se emiten como `java.lang.String` (class
  `CDATA #REQUIRED` del DTD; las altas del repo son texto, precedencia
  `transit_merge._ATTRIBUTE_CLASS`), ordenados por nombre para que la salida
  sea determinista byte a byte. Los valores no str se rechazan (estricto):
  el llamador decide su representación de texto.
- Coordenadas con formato fijo `.4f` (≈0,1 m en UTM), sin notación científica.
- La escritura es ATÓMICA (patrón `population_times`): primero un tempfile en
  el directorio destino y `os.replace` al final; cualquier fallo (plan
  inválido a mitad del stream, E/S) limpia el temporal y deja el destino
  intacto o inexistente.
"""
from __future__ import annotations

import bz2
import gzip
import math
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterable
from xml.sax.saxutils import escape, quoteattr

from .io.writers import schema_url_for

__all__ = [
    "Act", "Leg", "PersonPlan", "InvalidPlanError",
    "PopulationWriteCancelled", "write_population",
]

#: Únicas versiones de esquema de población aceptadas (population formats).
_POPULATION_VERSIONS = ("population_v6",)

#: ``class`` de ``<attribute>``: el DTD lo exige (``CDATA #REQUIRED``).
_ATTRIBUTE_CLASS = "java.lang.String"

_XML_DECL = '<?xml version="1.0" encoding="UTF-8"?>\n'

#: Nombre de atributo XML razonable: letras/números/_.-, sin empezar con dígito
#: ni carácter reservado (XML 1.0 Name en su subconjunto ASCII).
_XML_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")

#: Caracteres de control prohibidos en un valor XML (se permiten \t \n \r).
_XML_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class InvalidPlanError(ValueError):
    """Plan o elemento de plan inválido: el mensaje dice persona y regla POP."""


class PopulationWriteCancelled(ValueError):
    """`should_cancel` devolvió True justo antes del reemplazo atómico.

    No se escribió el destino y el temporal se limpió; `run_pipeline` la
    traduce a `PopulationError(POPULATION_CANCELLED_MSG)`.
    """


@dataclass(frozen=True)
class Act:
    """Actividad del plan (`<activity>` en population_v6)."""
    type: str
    x: float | None
    y: float | None
    start_time: str | None = None
    end_time: str | None = None
    link: str | None = None
    facility: str | None = None


@dataclass(frozen=True)
class Leg:
    """Tramo del plan (`<leg>`); solo `mode` es obligatorio."""
    mode: str
    dep_time: str | None = None


@dataclass(frozen=True)
class PersonPlan:
    """Persona a emitir: un id, atributos de texto y EXACTAMENTE un plan."""
    pid: str
    attributes: dict[str, str] = field(default_factory=dict)
    plan: list[Act | Leg] = field(default_factory=list)


def _fmt_coord(value: float) -> str:
    """Coordenada a texto: 4 decimales fijos, nunca notación científica."""
    return f"{float(value):.4f}"


def _check_act(act: Act, who: str, first: bool, last: bool, continues: bool) -> None:
    """Valida una actividad (POP-003 estricto + end_time de POP-006)."""
    if not isinstance(act.type, str) or not act.type.strip():
        raise InvalidPlanError(f"{who}: actividad sin `type` (el DTD lo exige).")
    _check_text(act.type, "type de actividad", who)
    for label, value in (("link", act.link), ("facility", act.facility),
                         ("start_time", act.start_time),
                         ("end_time", act.end_time)):
        _check_text(value, label, who)
    has_link = bool((act.link or "").strip()) \
        or bool((act.facility or "").strip())
    # Cualquier coordenada PRESENTE debe ser finita, haya link/facility o no:
    # emitir "nan"/"inf" al XML no es una ubicación válida (POP-003).
    for name, value in (("x", act.x), ("y", act.y)):
        if value is None:
            continue
        try:
            finite = math.isfinite(value)
        except (TypeError, OverflowError):
            finite = False
        if not finite:
            raise InvalidPlanError(
                f"{who}: actividad '{act.type}' con {name} no finito "
                f"({value!r}) — POP-003 exige coordenadas finitas.")
    if not has_link:
        if act.x is None or act.y is None:
            raise InvalidPlanError(
                f"{who}: actividad '{act.type}' sin `link`, `facility` ni "
                "coordenadas (x, y) completas — POP-003 exige ubicación.")
    if first and continues and not act.end_time:
        raise InvalidPlanError(
            f"{who}: la primera actividad del plan debe llevar `end_time` "
            "si el plan continúa — POP-006.")
    if last and continues and act.end_time:
        raise InvalidPlanError(
            f"{who}: la última actividad no debe llevar `end_time` "
            "(plan cerrado, POP-006).")


def _check_text(value: object, label: str, who: str) -> None:
    """Texto obligatorio: debe ser str sin caracteres de control XML."""
    if value is None:
        return
    if not isinstance(value, str):
        raise InvalidPlanError(
            f"{who}: {label} no es str ({type(value).__name__}) — "
            "convertir antes de escribir.")
    if _XML_CONTROL_RE.search(value):
        raise InvalidPlanError(
            f"{who}: {label} con carácter de control no representable "
            "en XML 1.0.")


def _check_attrs(person: PersonPlan) -> None:
    """Nombres tipo XML y valores sin caracteres de control (estricto)."""
    for name, value in person.attributes.items():
        if not isinstance(name, str) or not _XML_NAME_RE.fullmatch(name):
            raise InvalidPlanError(
                f"persona '{person.pid}': nombre de atributo inválido "
                f"{name!r} (solo letras/números/_.-, no empieza con dígito).")
        if not isinstance(value, str):
            raise InvalidPlanError(
                f"persona '{person.pid}': valor de '{name}' no es str "
                f"({type(value).__name__}) — convertir antes de escribir.")
        if _XML_CONTROL_RE.search(value):
            raise InvalidPlanError(
                f"persona '{person.pid}': valor de '{name}' con carácter "
                "de control no representable en XML 1.0.")


def _check_plan(person: PersonPlan) -> None:
    """Re-chequea la secuencia del plan (POP-001/002/004/006) antes de emitir."""
    _check_text(person.pid, "`pid`", "persona")
    who = f"persona '{person.pid}'"
    if not isinstance(person.pid, str) or not person.pid:
        raise InvalidPlanError("persona sin `pid`: el DTD exige id único.")
    plan = person.plan
    if not isinstance(plan, (list, tuple)):
        raise InvalidPlanError(f"{who}: `plan` debe ser lista o tupla de "
                               "Act/Leg, no " + type(plan).__name__ + ".")
    if not plan:
        raise InvalidPlanError(f"{who}: plan vacío — POP-001 exige "
                               "actividad → [leg → actividad]*.")
    kinds: list[str] = []
    for index, elem in enumerate(plan):
        if isinstance(elem, Act):
            kinds.append("act")
        elif isinstance(elem, Leg):
            kinds.append("leg")
        else:
            raise InvalidPlanError(
                f"{who}: elemento {index} del plan no es Act ni Leg "
                f"({type(elem).__name__}).")
    if any(kinds[i] == kinds[i + 1] for i in range(len(kinds) - 1)) \
            or kinds[0] != "act" or kinds[-1] != "act":
        raise InvalidPlanError(
            f"{who}: secuencia inválida ({' → '.join(kinds)}) — POP-001 exige "
            "empezar y terminar en actividad, alternando con legs.")
    for index, elem in enumerate(plan):
        if isinstance(elem, Act):
            _check_act(elem, who, first=index == 0, last=index == len(plan) - 1,
                       continues=len(plan) > 1)
        else:
            _check_text(elem.mode, "mode del leg", who)
            _check_text(elem.dep_time, "dep_time del leg", who)
            if not elem.mode or not elem.mode.strip():
                raise InvalidPlanError(f"{who}: leg sin `mode` — POP-004.")
    _check_attrs(person)


def _person_bytes(person: PersonPlan) -> bytes:
    """Serializa UNA persona (attrs ordenados, tiempos/coords solo si hay)."""
    _check_plan(person)
    out = [f"  <person id={quoteattr(person.pid)}>"]
    if person.attributes:
        out.append("    <attributes>")
        for name in sorted(person.attributes):
            out.append(
                f'      <attribute name={quoteattr(name)} '
                f'class="{_ATTRIBUTE_CLASS}">{escape(person.attributes[name])}'
                "</attribute>")
        out.append("    </attributes>")
    out.append('    <plan selected="yes">')
    for elem in person.plan:
        if isinstance(elem, Act):
            attrs = [f"type={quoteattr(elem.type)}"]
            if elem.link and elem.link.strip():
                attrs.append(f"link={quoteattr(elem.link)}")
            if elem.facility and elem.facility.strip():
                attrs.append(f"facility={quoteattr(elem.facility)}")
            if elem.x is not None and elem.y is not None:
                attrs.append(f'x="{_fmt_coord(elem.x)}"')
                attrs.append(f'y="{_fmt_coord(elem.y)}"')
            if elem.start_time is not None:
                attrs.append(f"start_time={quoteattr(elem.start_time)}")
            if elem.end_time is not None:
                attrs.append(f"end_time={quoteattr(elem.end_time)}")
            out.append(f"      <activity {' '.join(attrs)}/>")
        else:
            attrs = [f"mode={quoteattr(elem.mode)}"]
            if elem.dep_time is not None:
                attrs.append(f"dep_time={quoteattr(elem.dep_time)}")
            out.append(f"      <leg {' '.join(attrs)}/>")
    out.append("    </plan>")
    out.append("  </person>")
    return "\n".join(out).encode("utf-8")


def _validate_version(version: str) -> None:
    if version not in _POPULATION_VERSIONS:
        raise ValueError(
            f"versión de esquema '{version}' no soportada para population; "
            f"valores válidos: {', '.join(_POPULATION_VERSIONS)}.")


def _validate_compression(compression: str | None) -> None:
    if compression is not None and compression not in ("gz", "bz2", "zst"):
        raise ValueError(
            f"compresión '{compression}' no soportada; "
            "valores válidos: 'gz', 'bz2', 'zst' (o None).")


def _compression_kind(path: str) -> str | None:
    """'gz' | 'bz2' | 'zst' | None según el sufijo (.zstd es alias de .zst)."""
    low = path.lower()
    if low.endswith(".gz"):
        return "gz"
    if low.endswith(".bz2"):
        return "bz2"
    if low.endswith(".zst") or low.endswith(".zstd"):
        return "zst"
    return None


def _resolve_path(path: str, compression: str | None) -> str:
    """Ruta final: agrega el sufijo de compresión si el nombre aún no lo tiene."""
    _validate_compression(compression)
    if compression and _compression_kind(path) != compression:
        path = f"{path}.{compression}"
    return path


@contextmanager
def _writer_context(path: str):
    """Escritor binario streaming según el sufijo (.gz/.bz2/.zst), puro.

    Espeja los backends de `compress.write_bytes` pero en modo streaming: cada
    persona se comprime y escribe al vuelo, sin buffer completo. El archivo
    subyacente SIEMPRE se cierra (también al fallar la creación del compresor
    o la escritura).
    """
    kind = _compression_kind(path)
    if kind == "gz":
        fh = gzip.open(path, "wb", compresslevel=6)
    elif kind == "bz2":
        fh = bz2.open(path, "wb")
    elif kind == "zst":
        with open(path, "wb") as raw:
            try:
                import zstandard  # type: ignore
            except ImportError as exc:
                from .compress import CompressUnavailable
                raise CompressUnavailable(
                    "Escritura .zst requiere el paquete 'zstandard' "
                    "(matsimkit[fast]).") from exc
            with zstandard.ZstdCompressor().stream_writer(raw) as fh:
                yield fh
            return
    else:
        fh = open(path, "wb")
    try:
        yield fh
    finally:
        fh.close()


def write_population(path: str, persons: Iterable[PersonPlan], *,
                     crs: str | None = None,
                     version: str = "population_v6",
                     compression: str | None = None,
                     should_cancel=None) -> str:
    """Escribe `persons` como `population.xml` (population_v6) en streaming.

    Cada persona se valida (POP-001/002/003 estricto/004/006: secuencia
    actividad→[leg→actividad]*, coordenadas finitas o link/facility, `mode`
    del leg, `end_time` en la primera actividad si el plan continúa, plan
    cerrado) y se serializa individualmente: nunca se construye el documento
    entero en RAM. La escritura es atómica: un fallo a mitad del stream deja
    el destino sin tocar (o inexistente) y el temporal borrado.

    `crs` emite el atributo raíz `coordinateReferenceSystem` (convención
    MATSim); `version` solo acepta esquemas de población; `compression`
    ('gz'/'bz2'/'zst') agrega el sufijo si falta. Devuelve la ruta escrita
    (crea el directorio padre si no existe).

    Permisos: no se altera la máscara de permisos global del proceso (estado
    compartido no seguro con hilos). El temporal de `tempfile.mkstemp`
    conserva su modo restrictivo (0600 en POSIX) y `os.replace` lo mantiene
    en el destino.

    ``should_cancel``: callable opcional ``() -> bool`` consultado
    INMEDIATAMENTE ANTES de ``os.replace`` del temporal al destino. Si
    devuelve True se lanza `PopulationWriteCancelled`, se borra el temporal y
    el destino queda intacto o inexistente (nunca una salida parcial). Una
    cancelación posterior al ``os.replace`` ya no se observa: la escritura es
    exitosa (ventana residual igual que el swap del tile).
    """
    _validate_version(version)
    out_path = _resolve_path(path, compression)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)

    suffix = _compression_kind(out_path)
    final_suffix = f".{suffix}" if suffix else ".xml"
    fd, tmp_path = tempfile.mkstemp(prefix=".mk_popw_", suffix=final_suffix,
                                    dir=out_dir)
    try:
        os.close(fd)
        with _writer_context(tmp_path) as fh:
            fh.write(_XML_DECL.encode("utf-8"))
            fh.write(
                f'<!DOCTYPE population SYSTEM "{schema_url_for(version)}">\n'.encode("utf-8"))
            fh.write(b"<population>\n")
            if crs:
                if not isinstance(crs, str) or _XML_CONTROL_RE.search(crs):
                    raise InvalidPlanError(
                        "crs debe ser texto sin caracteres de control.")
                fh.write(
                    "  <attributes>\n"
                    f'    <attribute name="coordinateReferenceSystem" '
                    f'class="{_ATTRIBUTE_CLASS}">{escape(crs)}</attribute>\n'
                    "  </attributes>\n".encode("utf-8"))
            count = 0
            for person in persons:
                fh.write(_person_bytes(person))
                fh.write(b"\n")
                count += 1
            if count == 0:
                raise InvalidPlanError(
                    "no hay personas que escribir: MATSim rechaza un "
                    "population.xml vacío (POP-002); fallar temprano.")
            fh.write(b"</population>\n")
        if should_cancel is not None and should_cancel():
            raise PopulationWriteCancelled(
                "escritura de population.xml cancelada justo antes de "
                "reemplazar el destino: no se escribió salida.")
        os.replace(tmp_path, out_path)
        return out_path
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
