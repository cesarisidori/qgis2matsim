"""Alturas de edificios desde 3D-GloBFP (H2b): 100 % puro, sin QGIS.

Une las huellas del tile 3D-GloBFP (SHP + DBF descargado por el plugin, sin
convertir) a los `Building` de H2 (`building_localization.py`) por **solape**
de huella, respetando la cadena de prioridad decidida:

1. `floors` explícito → se conserva tal cual (source intacto, p. ej. "user");
2. `num_floors` → se conserva, source "overture";
3. `height_m` presente → se conserva, source intacto (normalmente "overture");
4. registro GloBFP con mejor solape de área POSITIVA (una tangencia — borde
   compartido, área 0 — NO asigna altura; desempate: mayor IoU, luego mayor
   área de solape, luego orden de entrada de los registros)
   → `height_m` del registro, source "globfp";
5. sin dato → el Building queda intacto (height_m None): `floors_of` cae a
   1 piso (comportamiento H2).

`apply_heights` devuelve Building NUEVOS (dataclass congelado): nunca muta
los de entrada. `floors_of`/`allocate_population` de H2 se benefician sin
cambios: los Building que salen ya traen `floors`/`height_m` seteados. Si el
insumo Overture trae `num_floors` pero no `floors`, el llamante puede
precargarlo en `Building.num_floors` (o en `floors`, caso ya cubierto por la
regla 1): la regla 2 prefiere `num_floors` sobre `height_m`.

Parser SHP + DBF puro (stdlib `struct`, sin GDAL/fiona/geopandas):

- `.shp`: cabecera de 100 bytes + registros secuenciales (número, longitud en
  palabras de 16 bits, contenido). Solo se aceptan shapes tipo 5 (Polygon) y
  15 (PolygonZ): en shapefile, Polygon y MultiPolygon comparten el tipo 5
  (MultiPolygon = varios anillos). Los anillos se agrupan por PARIDAD de
  profundidad (review): par ⇒ shell/isla, impar ⇒ hueco; una isla dentro de
  un hueco es un polígono propio (100² − 60² + 20² = 6800). El `.shx` se
  IGNORA (se escanea el .shp).
- `.dbf`: dBase III/IV (descriptores de campo de 32 bytes, registros de
  longitud fija, byte de borrado). Los registros marcados como borrados se
  saltan junto con su geometría.
- Archivo truncado/corrupto o sidecar faltante → ValueError accionable,
  nunca un parseo silencioso. Alturas no finitas o ≤ 0 → registro OMITIDO
  con nota (GH-W001), no un error: un valor inválido no invalida el tile.

CRS: 3D-GloBFP viene en WGS84 (parámetro `crs`, informativo). Este módulo NO
transforma: el llamante debe reproyectar los `GlobfpRecord.polygon` al MISMO
CRS proyectado en metros que los edificios (vía `crs.py` en el hilo GUI)
antes de `apply_heights`; si no, no hay solapes y todos los edificios caen al
default — la nota GH-W004 en `HeightsReport` lo hace visible.

Dependencia: `shapely` (extra ``geo``) con import PEREZOSO (patrón H2
`building_localization`): construir geometría exige shapely; sin él,
`GeoUnavailable` con mensaje accionable.

Licencia del dato 3D-GloBFP: CC BY 4.0 (citar la fuente en los productos).
"""
from __future__ import annotations

import math
import os
import struct
from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Sequence

from .building_localization import (
    AllocationResult,
    Building,
    DEFAULT_FALLBACK_RADIUS_M,
    GeoUnavailable,
    Radio,
    _validate_building_floors,
    allocate_population,
)

if TYPE_CHECKING:  # solo anotación: el import real es perezoso (ver _shapely)
    from shapely.geometry.base import BaseGeometry

__all__ = [
    "GlobfpRecord", "HeightsReport",
    "read_globfp_shapefile", "apply_heights", "allocate_with_heights",
    "GeoUnavailable",
]

#: Alturas inválidas (no finitas o ≤ 0) → registro omitido con esta nota.
_W001 = "GH-W001"
#: Tipo de shape no soportado o geometría vacía → registro omitido.
_W002 = "GH-W002"
#: .shp y .dbf desalineados (cantidad de registros distinta).
_W003 = "GH-W003"
#: Registros cargados pero ninguno solapó (¿CRS sin reproyectar a metros?).
_W004 = "GH-W004"
#: Bytes finales fuera de la longitud declarada del .shp: ignorados.
_W005 = "GH-W005"


# --------------------------------------------------------------------------- #
# Estructuras
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class GlobfpRecord:
    """Huella 3D-GloBFP. `polygon` en el CRS del tile (WGS84, sin transformar)
    y `height_m` en metros (alturas inválidas se omiten al leer)."""
    bid: str
    polygon: "BaseGeometry"
    height_m: float


@dataclass(frozen=True)
class HeightsReport:
    """Contadores de la cadena de prioridad y notas: los 4 contadores suman
    exactamente `len(buildings)` de la llamada (los nombres de las CLAVES de
    `height_sources` son los de esta clase, no los source de `Building`)."""
    explicit_floors: int = 0        # regla 1: floors explícito
    overture: int = 0               # reglas 2 y 3: num_floors o height_m
    globfp: int = 0                 # regla 4: altura del mejor solape
    default: int = 0                # regla 5: sin dato (floors_of ⇒ 1)
    notes: tuple[str, ...] = ()     # GH-W001..GH-W005

    @property
    def total(self) -> int:
        """Suma de los cuatro contadores (== edificios procesados)."""
        return (self.explicit_floors + self.overture
                + self.globfp + self.default)

    @property
    def height_sources(self) -> dict[str, int]:
        """Los contadores como dict (solo los no nulos). CLAVES = buckets de
        la cadena (`explicit_floors`/`overture`/`globfp`/`default`), no los
        `source` de `Building` que usa `AllocationReport.height_sources`."""
        sources = {
            "explicit_floors": self.explicit_floors,
            "overture": self.overture,
            "globfp": self.globfp,
            "default": self.default,
        }
        return {k: v for k, v in sources.items() if v}


# --------------------------------------------------------------------------- #
# Import perezoso de shapely (patrón H2)
# --------------------------------------------------------------------------- #

def _shapely():
    """Import perezoso: mensaje accionable si falta el extra `geo`."""
    try:
        import shapely
        from shapely import geometry, strtree  # noqa: F401 (adjunta submódulos)
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise GeoUnavailable(
            "matsimkit.building_heights requiere 'shapely' (extra 'geo'): "
            "instalá con `pip install matsimkit[geo]`.") from exc
    return shapely


def _note(notes: list[str] | None, code: str, text: str) -> None:
    """Acumula una nota legible si `notes` es una lista (out-param opcional)."""
    if notes is not None:
        notes.append(f"{code}: {text}")


# --------------------------------------------------------------------------- #
# Lector .dbf (dBase III/IV, puro)
# --------------------------------------------------------------------------- #

class _DbfField:
    """Descriptor de campo DBF: nombre, tipo ('N'/'F'/'C'/...), ancho."""

    __slots__ = ("name", "type", "length")

    def __init__(self, name: str, ftype: str, length: int) -> None:
        self.name = name
        self.type = ftype
        self.length = length


def _decode(raw: bytes) -> str:
    """Decodifica texto DBF: utf-8 y, si no es utf-8 válido, latin-1 (los
    nombres de campo y alturas de GloBFP son ASCII; ids pueden no serlo)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _read_dbf(dbf_path: str, keep_fields=None
              ) -> tuple[list[_DbfField], list[dict[str, str] | None]]:
    """Lee un .dbf dBase III/IV → (campos, filas como {campo: texto crudo}).

    Sin GDAL: cabecera de 32 bytes, descriptores de campo de 32 bytes
    terminados en 0x0D, registros de longitud fija con byte de borrado
    (registro borrado ⇒ fila None). Validaciones accionables (ValueError,
    nunca colapso silencioso): cabecera incoherente, record_len < 1 + Σ
    anchos, campos memo/binarios ('M'/'B', exigen un .dbt que no se lee) y
    nombres de campo duplicados (case-insensitive).

    `keep_fields`: colección opcional de nombres (case-insensitive) a
    DECODIFICAR en las filas; el resto de columnas se saltea pero se siguen
    validando y contabilizando en `record_len`. ``None`` decodifica todas.
    Los descriptores devueltos son SIEMPRE todos los campos del .dbf (para
    mensajes de error y búsqueda de nombres).
    """
    who = f"{dbf_path}"
    with open(dbf_path, "rb") as fh:
        data = fh.read()
    head = data[:32]
    if len(head) < 32:
        raise ValueError(
            f"{who}: .dbf truncado ({len(head)} bytes, se esperaban 32 de "
            "cabecera); volvé a descargar el tile de 3D-GloBFP.")
    n_records = struct.unpack_from("<I", head, 4)[0]
    header_len = struct.unpack_from("<H", head, 8)[0]
    record_len = struct.unpack_from("<H", head, 10)[0]
    if header_len < 33 or record_len < 2:
        raise ValueError(
            f"{who}: cabecera .dbf incoherente (header_len={header_len}, "
            f"record_len={record_len}); volvé a descargar el tile.")
    header = data[:header_len]
    if len(header) < header_len:
        raise ValueError(
            f"{who}: .dbf truncado en la cabecera "
            f"({len(header)} de {header_len} bytes); volvé a descargar el "
            "tile.")
    fields: list[_DbfField] = []
    pos = 32
    while pos + 32 <= header_len and header[pos] != 0x0D:
        desc = header[pos:pos + 32]
        name = _decode(desc[:11].split(b"\x00", 1)[0])
        fields.append(_DbfField(name, chr(desc[11]), desc[16]))
        pos += 32
    if pos >= header_len or header[pos] != 0x0D:
        raise ValueError(
            f"{who}: descriptores de campo .dbf sin terminador 0x0D; volvé a "
            "descargar el tile de 3D-GloBFP.")
    if record_len < 1 + sum(f.length for f in fields):
        raise ValueError(
            f"{who}: record_len .dbf ({record_len}) menor que 1 + suma de "
            "anchos de campo: el archivo está corrupto; volvé a descargar "
            "el tile.")
    seen: set[str] = set()
    for f in fields:
        key = f.name.lower()
        if key in seen:
            raise ValueError(
                f"{who}: nombre de campo .dbf duplicado {f.name!r} "
                "(case-insensitive); el archivo está corrupto: volvé a "
                "descargar el tile.")
        seen.add(key)
    bad = sorted({f.type for f in fields if f.type in ("M", "B")})
    if bad:
        raise ValueError(
            f"{who}: el .dbf tiene campos memo/binarios {bad} que exigen un "
            ".dbt/.fpt sidecar que este lector no abre; usá otro insumo o "
            "renunciá a esos campos.")
    if n_records == 0:
        return fields, []
    if len(data) < header_len + n_records * record_len:
        raise ValueError(
            f"{who}: .dbf truncado: declara {n_records} registros pero el "
            "cuerpo es más corto; volvé a descargar el tile.")
    widths = [f.length for f in fields]
    wanted = (None if keep_fields is None
              else {str(name).lower() for name in keep_fields})
    rows: list[dict[str, str] | None] = []
    for r in range(n_records):
        rec = data[header_len + r * record_len:
                   header_len + (r + 1) * record_len]
        if rec[0:1] == b"*":        # registro borrado: se omite (con su geometría)
            rows.append(None)
            continue
        values: dict[str, str] = {}
        off = 1
        for f, w in zip(fields, widths):
            if wanted is None or f.name.lower() in wanted:
                values[f.name] = _decode(rec[off:off + w])
            off += w
        rows.append(values)
    return fields, rows


# --------------------------------------------------------------------------- #
# Lector .shp (geometría Polygon/PolygonZ, puro)
# --------------------------------------------------------------------------- #

def _parse_polygon_rings(content: bytes) -> list[list[tuple[float, float]]]:
    """Parsea el contenido de un shape tipo 5/15 → anillos (x, y).

    Ignora los rangos/arrays Z y M del tipo 15 (solo se necesitan XY).
    Longitudes/negativos incoherentes → ValueError accionable.
    """
    if len(content) < 44:
        raise ValueError(
            f"registro .shp tipo Polygon con contenido de {len(content)} "
            "bytes (< 44 de cabecera mínima); el shapefile está corrupto: "
            "volvé a descargar el tile.")
    n_parts, n_points = struct.unpack_from("<2i", content, 36)
    if n_parts < 0 or n_points < 0:
        raise ValueError(
            "registro .shp con numParts/numPoints negativos "
            f"({n_parts}/{n_points}); el shapefile está corrupto.")
    parts_off = 44
    pts_off = parts_off + 4 * n_parts
    need = pts_off + 16 * n_points
    if len(content) < need:
        raise ValueError(
            "registro .shp truncado: declara "
            f"{n_parts} anillos y {n_points} puntos pero el contenido es "
            "más corto; volvé a descargar el tile.")
    parts = struct.unpack_from(f"<{n_parts}i", content, parts_off)
    coords = struct.unpack_from(f"<{2 * n_points}d", content, pts_off)
    rings: list[list[tuple[float, float]]] = []
    for i in range(n_parts):
        start = parts[i]
        end = parts[i + 1] if i + 1 < n_parts else n_points
        if start < 0 or end > n_points or start > end:
            raise ValueError(
                "registro .shp con índices de anillo fuera de rango; el "
                "shapefile está corrupto.")
        ring = [(coords[2 * j], coords[2 * j + 1]) for j in range(start, end)]
        if len(ring) >= 3:
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            rings.append(ring)
    return rings


def _rings_to_geom(rings: list[list[tuple[float, float]]], sp):
    """Anillos → (Multi)Polygon de shapely con semántica de PARIDAD (review).

    La orientación de los anillos NO se asume: la profundidad de un anillo
    (cantidad de anillos que lo contienen estrictamente) define su rol:
    par (0, 2, ...) ⇒ shell/isla (polígono con área); impar ⇒ hueco del
    anillo que lo contiene inmediatamente (depth par). Una isla dentro de un
    hueco (depth 2) es su propio polígono dentro del MultiPolygon (área
    correcta: 100² − 60² + 20² = 6800 para 100/60/20). Estructura ambigua o
    degenerada (dos anillos coincidentes, cada uno «dentro» del otro) →
    ValueError accionable, nunca un área equivocada. Devuelve None si no
    queda ningún anillo utilizable.
    """
    polys = [sp.geometry.Polygon(r) for r in rings]
    areas = [p.area for p in polys]
    contains: list[list[int]] = []      # índices de anillos que contienen a i
    for i, pi in enumerate(polys):
        inside: list[int] = []
        for j, pj in enumerate(polys):
            if i == j:
                continue
            if pj.contains(pi):
                if pi.contains(pj):     # coincidentes: estructura degenerada
                    raise ValueError(
                        "anillos anidados degenerados (dos anillos "
                        "coincidentes); el shapefile está corrupto: volvé a "
                        "descargar el tile.")
                inside.append(j)
        contains.append(inside)
    depth = [len(c) for c in contains]
    # contenedor inmediato: el de MENOR área entre los contenedores
    parent: list[int] = [min(c, key=lambda j: areas[j]) if c else -1
                         for c in contains]
    out = []
    for i, d in enumerate(depth):
        if d % 2 != 0:
            continue                    # hueco: lo agrega su shell par
        holes = [rings[j] for j, pj in enumerate(parent) if pj == i]
        out.append((rings[i], holes))
    if not out:
        return None
    if len(out) == 1:
        return sp.geometry.Polygon(*out[0])
    return sp.geometry.MultiPolygon(out)


def _read_shp_records(shp_path: str, notes: list[str] | None
                      ) -> list[tuple[list[list[tuple[float, float]]] | None, int]]:
    """Lee los registros de un .shp → (anillos, shape type) por registro
    (anillos None = sin geometría utilizable: null shape o tipo no
    soportado; la nota GH-W002 la emite `read_globfp_shapefile`).

    Ignora el `.shx` (escaneo secuencial desde el byte 100). Cabecera no
    shapefile o archivo truncado → ValueError accionable.
    """
    who = f"{shp_path}"
    with open(shp_path, "rb") as fh:
        data = fh.read()
    if len(data) < 100:
        raise ValueError(
            f"{who}: .shp truncado ({len(data)} bytes, se esperaban 100 de "
            "cabecera); volvé a descargar el tile de 3D-GloBFP.")
    if struct.unpack_from(">i", data, 0)[0] != 9994:
        raise ValueError(
            f"{who}: no parece un shapefile (file code != 9994); revisá el "
            "archivo.")
    # cabecera (doc ESRI): 0-3 código BE, 4-23 sin uso (5 ints BE),
    # 24-27 longitud del archivo en palabras de 16 bits (BE), 28-35 versión y
    # shape type (LE), 36-99 bbox XY y rangos Z/M (8 doubles LE).
    file_bytes = struct.unpack_from(">i", data, 24)[0] * 2
    if file_bytes < 100:
        raise ValueError(
            f"{who}: la cabecera .shp declara {file_bytes} bytes (< 100 de "
            "la cabecera); el shapefile está corrupto: volvé a descargar el "
            "tile.")
    if len(data) < file_bytes:
        raise ValueError(
            f"{who}: .shp truncado: la cabecera declara {file_bytes} bytes "
            f"y hay {len(data)}; volvé a descargar el tile.")
    if len(data) - file_bytes > 7:
        raise ValueError(
            f"{who}: el .shp declara {file_bytes} bytes y tiene "
            f"{len(data)} (sobran {len(data) - file_bytes}); el shapefile "
            "está corrupto: volvé a descargar el tile.")
    if len(data) - file_bytes > 0:
        _note(notes, _W005,
              f"{who}: {len(data) - file_bytes} byte(s) final(es) fuera de "
              "la longitud declarada: ignorados (alineación a palabra).")

    out: list[tuple[list[list[tuple[float, float]]]] | None, int] = []
    offset = 100
    rec_no = 0
    while offset + 8 <= file_bytes:
        rec_no += 1
        _num, content_words = struct.unpack_from(">2i", data, offset)
        content_len = content_words * 2
        end = offset + 8 + content_len
        if content_len < 4 or end > file_bytes:
            raise ValueError(
                f"{who}: registro {rec_no} del .shp truncado o con longitud "
                "inválida; volvé a descargar el tile.")
        content = data[offset + 8:end]
        offset = end
        stype = struct.unpack_from("<i", content, 0)[0]
        if stype in (5, 15):            # Polygon / PolygonZ
            out.append((_parse_polygon_rings(content), stype))
        else:
            out.append((None, stype))
    return out


# --------------------------------------------------------------------------- #
# Lectura combinada SHP + DBF
# --------------------------------------------------------------------------- #

#: Tamaño de lote al construir en bloque los Polygon de un anillo.
_SINGLE_RING_BATCH = 2048


def _single_ring_geometries(geometries, n: int, sp, indices=None):
    """shapely 2: construye en BLOQUE los ``Polygon`` de registros de 1 anillo.

    Devuelve una lista de largo ``n`` (``None`` para registros multi-anillo,
    sin geometría o con anillo corrupto), o ``None`` si shapely < 2 / falta
    numpy — el llamador usa entonces `_rings_to_geom` por registro, con el
    MISMO comportamiento y errores que antes.

    La construcción vectorizada se hace en LOTES (`_SINGLE_RING_BATCH`): si
    un lote se rechaza (p. ej. un anillo corrupto), se reintenta anillo por
    anillo DENTRO de ese lote; los anillos válidos se construyen y el
    corrupto queda ``None`` (el error aislado va a notas del lector, no
    invalida el tile entero). Si `indices` no es None, solo se materializan
    esos registros (usado por el filtro de bbox).

    Solo se vectoriza el caso de UN anillo: `_rings_to_geom` devuelve ahí
    ``Polygon(rings[0])`` sin análisis de paridad, y
    ``shapely.polygons(shapely.linearrings(...))`` con los mismos float64
    produce el MISMO Polygon (WKB idéntico), incluidos anillos degenerados o
    de 3 puntos; los anillos múltiples (huecos/paridad) y GeometryCollection
    siguen por `_rings_to_geom`.
    """
    linearrings = getattr(sp, "linearrings", None)
    polygons = getattr(sp, "polygons", None)
    if linearrings is None or polygons is None:     # shapely < 2
        return None
    selected = None if indices is None else {int(i) for i in indices}
    entries: list[tuple[int, list]] = []
    for i in range(n):
        if selected is not None and i not in selected:
            continue
        rings, _stype = geometries[i]
        if rings is None or len(rings) != 1:
            continue
        entries.append((i, rings[0]))
    if not entries:
        return [None] * n
    try:
        import numpy as np      # import perezoso (shapely 2 ya lo requiere)
    except Exception:  # noqa: BLE001 - sin numpy, camino por registro
        return None
    out: list = [None] * n
    for start in range(0, len(entries), _SINGLE_RING_BATCH):
        batch = entries[start:start + _SINGLE_RING_BATCH]
        positions = [i for i, _ring in batch]
        lengths = [len(ring) for _i, ring in batch]
        flat = [pt for _i, ring in batch for pt in ring]
        try:
            coords = np.asarray(flat, dtype=float)
            idx = np.repeat(
                np.arange(len(batch), dtype=np.int32), lengths)
            shell_rings = linearrings(coords, indices=idx)
            polys = polygons(shell_rings)
            for i, poly in zip(positions, polys):
                out[i] = poly
            continue
        except Exception:  # noqa: BLE001 - lote con algún anillo corrupto
            pass
        # Reintento anillo por anillo dentro del lote: los válidos se
        # conservan; el corrupto queda None y el lector lo reporta en notes.
        for i, ring in batch:
            try:
                coords = np.asarray(ring, dtype=float)
                indices = np.zeros(len(ring), dtype=np.int32)
                shell_rings = linearrings(coords, indices=indices)
                out[i] = polygons(shell_rings)[0]
            except Exception:  # noqa: BLE001 - anillo aislado corrupto
                out[i] = None
    return out


def _normalize_bbox_wgs84(bbox):
    """Valida `bbox_wgs84` (xmin, ymin, xmax, ymax) o devuelve None."""
    if bbox is None:
        return None
    try:
        xmin, ymin, xmax, ymax = (float(v) for v in bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "read_globfp_shapefile: bbox_wgs84 debe ser una tupla "
            f"(xmin, ymin, xmax, ymax) de 4 números; llegó {bbox!r}.") from exc
    if not all(math.isfinite(v) for v in (xmin, ymin, xmax, ymax)):
        raise ValueError(
            f"read_globfp_shapefile: bbox_wgs84 con valores no finitos "
            f"({bbox!r}).")
    if xmin > xmax or ymin > ymax:
        raise ValueError(
            f"read_globfp_shapefile: bbox_wgs84 invertido ({bbox!r}); se "
            "esperaba (xmin, ymin, xmax, ymax).")
    return xmin, ymin, xmax, ymax


def _rings_in_bbox(rings, bbox) -> bool:
    """¿La bbox de los anillos crudos intersecta `bbox` (inclusive)?

    Anillos vacíos o con coordenadas no finitas se conservan (True): el
    llamador emitirá la nota correspondiente; el filtro solo descarta
    polígonos claramente fuera del escenario.
    """
    bxmin, bymin, bxmax, bymax = bbox
    rxmin = rymin = math.inf
    rxmax = rymax = -math.inf
    for ring in rings:
        for x, y in ring:
            if not (math.isfinite(x) and math.isfinite(y)):
                return True
            if x < rxmin:
                rxmin = x
            if x > rxmax:
                rxmax = x
            if y < rymin:
                rymin = y
            if y > rymax:
                rymax = y
    if rxmin == math.inf:
        return True
    return not (rxmax < bxmin or rxmin > bxmax
                or rymax < bymin or rymin > bymax)


def read_globfp_shapefile(
    shp_path: str,
    *,
    height_field: str = "height",
    bid_field: str | None = None,
    crs: str = "EPSG:4326",
    notes: list[str] | None = None,
    bbox_wgs84: tuple[float, float, float, float] | None = None,
) -> list[GlobfpRecord]:
    """Lee un tile 3D-GloBFP (.shp + .dbf, SIN GDAL) → `GlobfpRecord`s.

    - `shp_path`: ruta del `.shp`; el `.dbf` sidecar se busca junto a él
      (missing → ValueError accionable). El `.shx` se ignora.
    - `height_field`: campo de altura en metros del .dbf (default "height";
      la coincidencia de nombre es case-insensitive). Si falta → ValueError
      accionable con la lista de campos disponibles.
    - `bid_field`: campo para el `bid` del registro; None ⇒ `globfp:<N>`
      con N = posición del registro (estable por archivo). Valor vacío ⇒
      también cae al sintético.
    - `crs`: CRS del tile, INFORMATIVO (3D-GloBFP: WGS84). Este módulo NO
      transforma: reproyectá los `GlobfpRecord.polygon` al CRS proyectado en
      metros de los edificios antes de `apply_heights`.
    - `notes`: lista opcional donde se acumulan notas (GH-W001 altura
      inválida omitida, GH-W002 geometría no utilizable, GH-W003 .shp/.dbf
      desalineados).
    - `bbox_wgs84`: bbox opcional ``(xmin, ymin, xmax, ymax)`` en WGS84 del
      **escenario completo (radios + edificios)**; los registros cuyo
      polígono (anillos crudos del .shp) cae totalmente fuera se descartan
      ANTES de construir geometrías shapely. ``None`` mantiene el
      comportamiento idéntico al histórico; un bbox que contiene todo el
      escenario da la MISMA salida que ``None``.

    `height_field` y `bid_field` son las ÚNICAS columnas del .dbf que se
    decodifican (`_read_dbf(keep_fields=...)`); el resto solo se valida.

    Registros omitidos (no un error): altura no finita o ≤ 0, geometría
    nula/tipo no soportado, registro DBF borrado, sin anillos válidos, o un
    anillo corrupto aislado (nota GH-W002; ya no invalida el tile entero).
    La correspondencia .shp/.dbf es por posición (hasta el min de ambos).

    Exige `shapely` (extra ``geo``): `GeoUnavailable` si falta.
    """
    if not str(crs or "").strip():
        raise ValueError("read_globfp_shapefile: crs vacío; pasá un CRS "
                         "válido (p. ej. 'EPSG:4326').")
    bbox = _normalize_bbox_wgs84(bbox_wgs84)
    shp_path = os.fspath(shp_path)
    if not os.path.isfile(shp_path):
        raise ValueError(
            f"read_globfp_shapefile: no existe el .shp '{shp_path}'; "
            "descargá el tile con el diálogo 3D-GloBFP del plugin.")
    stem = os.path.splitext(shp_path)[0]
    dbf_path = next((stem + ext for ext in (".dbf", ".DBF")
                     if os.path.isfile(stem + ext)), None)
    if dbf_path is None:
        raise ValueError(
            f"read_globfp_shapefile: falta el sidecar .dbf junto a "
            f"'{shp_path}'; el tile de 3D-GloBFP trae .shp/.dbf/.shx — si lo "
            "borraste, volvé a descargar el tile.")

    keep_fields = {height_field}
    if bid_field:
        keep_fields.add(bid_field)
    fields, rows = _read_dbf(dbf_path, keep_fields=keep_fields)
    height_key = next((f.name for f in fields
                       if f.name.lower() == height_field.lower()), None)
    if height_key is None:
        raise ValueError(
            f"read_globfp_shapefile: el .dbf de '{shp_path}' no tiene el "
            f"campo {height_field!r} (campos: "
            f"{[f.name for f in fields]}); pasá el nombre correcto en "
            "height_field.")
    bid_key = None
    if bid_field:
        bid_key = next((f.name for f in fields
                        if f.name.lower() == bid_field.lower()), None)
        if bid_key is None:
            raise ValueError(
                f"read_globfp_shapefile: el .dbf de '{shp_path}' no tiene el "
                f"campo {bid_field!r} (campos: {[f.name for f in fields]}).")

    sp = _shapely()
    geometries = _read_shp_records(shp_path, notes)
    if len(geometries) != len(rows):
        _note(notes, _W003,
              f"read_globfp_shapefile: '{os.path.basename(shp_path)}' tiene "
              f"{len(geometries)} geometrías y el .dbf {len(rows)} "
              "registros: se emparejan por posición hasta el min.")
    n = min(len(geometries), len(rows))
    keep_indices = None
    if bbox is not None:
        keep: set[int] = set()
        for i in range(n):
            rings, _stype = geometries[i]
            if not rings or _rings_in_bbox(rings, bbox):
                keep.add(i)
        keep_indices = keep
    single_geoms = _single_ring_geometries(
        geometries, n, sp, indices=keep_indices)

    records: list[GlobfpRecord] = []
    for i in range(n):
        if keep_indices is not None and i not in keep_indices:
            continue
        row = rows[i]
        if row is None:             # registro DBF borrado: sin nota (habitual)
            continue
        rings, stype = geometries[i]
        if rings is None or not rings:
            detail = ("null shape" if stype == 0
                      else f"shape type {stype} no soportado (solo "
                           "Polygon/PolygonZ)")
            _note(notes, _W002,
                  f"registro {i + 1} de '{os.path.basename(shp_path)}' "
                  f"({detail}): sin geometría utilizable: se omite.")
            continue
        raw_h = row.get(height_key)
        txt = raw_h.strip() if raw_h else ""
        height: float | None = None
        if txt:
            try:
                height = float(txt)
            except ValueError:
                height = None
        if height is None or not math.isfinite(height) or height <= 0.0:
            _note(notes, _W001,
                  f"registro {i + 1} de '{os.path.basename(shp_path)}': "
                  f"altura {raw_h!r} inválida (vacía, no finita o <= 0): "
                  "se omite.")
            continue
        geom = single_geoms[i] if single_geoms is not None else None
        if geom is None:
            try:
                geom = _rings_to_geom(rings, sp)
            except (ValueError, TypeError) as exc:
                if len(rings) == 1:
                    _note(notes, _W002,
                          f"registro {i + 1} de "
                          f"'{os.path.basename(shp_path)}': anillo corrupto "
                          f"({exc}): sin geometría utilizable: se omite.")
                    continue
                raise ValueError(
                    f"read_globfp_shapefile: registro {i + 1} de "
                    f"'{os.path.basename(shp_path)}': geometría corrupta "
                    f"({exc}); volvé a descargar el tile.") from exc
            except Exception as exc:  # noqa: BLE001 - error GEOS del anillo
                if len(rings) == 1:
                    _note(notes, _W002,
                          f"registro {i + 1} de "
                          f"'{os.path.basename(shp_path)}': anillo corrupto "
                          f"({exc}): sin geometría utilizable: se omite.")
                    continue
                raise
        if geom is None or geom.is_empty:
            _note(notes, _W002,
                  f"registro {i + 1} de '{os.path.basename(shp_path)}': sin "
                  "geometría utilizable: se omite.")
            continue
        bid_raw = row.get(bid_key, "") if bid_key else ""
        bid = bid_raw.strip() if bid_raw else ""
        if not bid:
            bid = f"globfp:{i + 1}"
        records.append(GlobfpRecord(bid, geom, height))
    return records


# --------------------------------------------------------------------------- #
# Cadena de prioridad
# --------------------------------------------------------------------------- #

def _best_overlap(bpoly, cands, records: list[GlobfpRecord],
                  rec_polys, rec_areas: dict[int, float], b_area,
                  sp) -> GlobfpRecord | None:
    """Mejor registro solapado: intersección de área POSITIVA (review: una
    tangencia — borde compartido, área 0 — NO asigna altura); desempate por
    mayor IoU, luego mayor área de solape, luego menor índice (orden de
    entrada). `rec_areas` es un dict perezoso: el área de un registro se
    calcula solo la primera vez que aparece en algún solape."""
    best, best_key = None, None
    for ci in cands:
        rec = records[ci]
        inter = float(sp.area(sp.intersection(bpoly, rec.polygon)))
        if inter <= 0.0:
            continue                    # tangencia (o sin contacto real)
        rec_area = rec_areas.get(ci)
        if rec_area is None:
            rec_area = float(sp.area(rec_polys[ci]))
            rec_areas[ci] = rec_area
        denom = b_area + rec_area - inter
        iou = inter / denom if denom > 0.0 else 0.0
        key = (iou, inter, -ci)
        if best_key is None or key > best_key:
            best, best_key = rec, key
    return best


def apply_heights(
    buildings: Sequence[Building],
    *,
    records: "Sequence[GlobfpRecord] | str | os.PathLike[str] | None" = None,
    height_field: str = "height",
) -> tuple[list[Building], HeightsReport]:
    """Cadena de prioridad de alturas/floors (docstring del módulo) → Building
    NUEVOS (nunca muta los de entrada; siempre instancias nuevas) +
    `HeightsReport`.

    - `records`: `GlobfpRecord`s ya leídos o la ruta de un `.shp` (se lee con
      `read_globfp_shapefile`). None ⇒ solo reglas 1-3/5.
    - `height_field`: campo de altura si `records` es una ruta.

    **CRS (leer antes de usar el atajo de ruta):** este módulo NUNCA
    transforma. Las geometrías de `records` tienen que llegar YA en el MISMO
    CRS proyectado en metros que los edificios (`GlobfpRecord.polygon`
    reproyectado por el llamante, p. ej. con `crs.py` en el hilo GUI; el tile
    3D-GloBFP viene en WGS84). Si se pasa la ruta del .shp sin reproyectar,
    el solape no encuentra candidatos y todos los edificios sin altura caen
    al default: la nota GH-W004 lo hace visible en el reporte (el módulo
    queda transform-free; el plugin proyecta antes de llamar).

    Reglas por edificio, en orden: `floors` explícito (source intacto) →
    `num_floors` (source intacto; se conserva el original, el bucket
    "overture" del reporte marca la rama, no el `source`) → `height_m`
    presente (source intacto) → mejor solape GloBFP de área POSITIVA
    (height_m del registro, floors None, source "globfp"; una tangencia —
    borde compartido, área 0 — no cuenta) → copia intacta (default). Los 4
    contadores del reporte suman `len(buildings)`.
    """
    sp = _shapely()
    notes: list[str] = []
    if isinstance(records, (str, os.PathLike)):
        records = read_globfp_shapefile(os.fspath(records),
                                        height_field=height_field,
                                        notes=notes)
    valid: list[GlobfpRecord] = []
    for rec in records or ():
        h = float(rec.height_m)
        if not math.isfinite(h) or h <= 0.0:
            notes.append(
                f"{_W001}: registro {rec.bid!r} con altura {rec.height_m!r} "
                "no finita o <= 0: se omite.")
            continue
        if rec.polygon is None or rec.polygon.is_empty:
            notes.append(
                f"{_W002}: registro {rec.bid!r} sin geometría: se omite.")
            continue
        valid.append(rec)

    counts: Counter[str] = Counter()
    if not buildings:
        if valid:
            notes.append(
                f"{_W004}: {len(valid)} registros sin edificios a los que "
                "aplicar.")
        return [], HeightsReport(notes=tuple(notes))

    hits: dict[int, list[int]] = {}
    rec_polys = [r.polygon for r in valid]
    rec_areas: dict[int, float] = {}
    if valid:
        tree = sp.strtree.STRtree(rec_polys)
        bpolys = [b.polygon for b in buildings]
        # shapely 2: query con array de entrada devuelve (2, N): fila 0 =
        # índice del input (edificio), fila 1 = índice del árbol (registro).
        pairs = tree.query(bpolys, predicate="intersects")
        for bi, ci in zip(pairs[0].tolist(), pairs[1].tolist()):
            hits.setdefault(bi, []).append(ci)

    out: list[Building] = []
    b_areas = [float(a) for a in sp.area([b.polygon for b in buildings])]
    for bi, b in enumerate(buildings):
        _validate_building_floors(b, "apply_heights")
        if b.floors is not None:                       # regla 1: explícito
            counts["explicit_floors"] += 1
            out.append(replace(b))                     # copia: nueva instancia
        elif b.num_floors is not None:                 # regla 2: Overture
            counts["overture"] += 1
            out.append(replace(b))                     # source se conserva
        elif b.height_m is not None:                   # regla 3: Overture
            counts["overture"] += 1
            out.append(replace(b))
        else:
            cands = hits.get(bi)
            rec = (_best_overlap(b.polygon, cands, valid, rec_polys,
                                 rec_areas, b_areas[bi], sp)
                   if cands else None)
            if rec is None:                            # regla 5: default
                counts["default"] += 1
                out.append(replace(b))
            else:                                      # regla 4: GloBFP
                counts["globfp"] += 1
                out.append(replace(b, height_m=rec.height_m, floors=None,
                                   num_floors=None, source="globfp"))

    if valid and counts["globfp"] == 0 and counts["default"] > 0:
        notes.append(
            f"{_W004}: {len(valid)} registros GloBFP y ningún solape con "
            "edificios sin altura: ¿las geometrías de los registros están "
            "en otro CRS (WGS84 sin reproyectar a metros)?")
    report = HeightsReport(
        explicit_floors=counts["explicit_floors"],
        overture=counts["overture"],
        globfp=counts["globfp"],
        default=counts["default"],
        notes=tuple(notes),
    )
    return out, report


# --------------------------------------------------------------------------- #
# Conveniencia: alturas + reparto de población en una llamada
# --------------------------------------------------------------------------- #

def allocate_with_heights(
    radios: Sequence[Radio],
    buildings: Sequence[Building],
    *,
    records: Sequence[GlobfpRecord] | str | None = None,
    height_field: str = "height",
    rng=None,
    fallback_radius_m: float = DEFAULT_FALLBACK_RADIUS_M,
) -> AllocationResult:
    """Conveniencia H2b OBSOLETA (deprecada): `apply_heights` +
    `allocate_population` en una llamada. NO usar en código nuevo ni en el
    plugin: `run_pipeline` hace el orden completo `apply_heights` →
    `classify_buildings` → `allocate_population`.

    .. deprecated::
       Salta `classify_buildings`, así que NO aplica exclusiones por POI ni
       clasificación de aptitud (esas reglas se perderían en silencio). Se
       conserva por compatibilidad sin cambios de comportamiento; para el
       flujo completo usá el orden inline del pipeline.

    Los edificios con altura de la cadena entran al reparto de H2 con su
    peso área×pisos real (los pisos salen de la altura GloBFP). Devuelve
    `AllocationResult` con `heights_report` (campo opcional de
    `AllocationResult`) para reportar los contadores de la cadena. Parámetros
    de reparto idénticos a `allocate_population`; parámetros de lectura
    idénticos a `apply_heights` cuando `records` es una ruta.
    """
    with_heights, heights_report = apply_heights(
        buildings, records=records, height_field=height_field)
    result = allocate_population(
        radios, with_heights, rng=rng,
        fallback_radius_m=fallback_radius_m)
    return replace(result, heights_report=heights_report)
