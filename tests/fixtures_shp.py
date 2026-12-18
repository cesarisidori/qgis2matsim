"""Escritores puros de fixtures SHP/DBF (stdlib struct) para los tests H2b.

El lector de `matsimkit.building_heights` ignora el .shx, así que las
fixtures no lo escriben (o escriben uno corrupto para probar el ignore).
Promovidos aquí para reutilizarlos desde `test_population_logic.py` (E2E
con tile real) sin importar desde otro módulo de test.
"""
import struct


def _closed(ring):
    return list(ring) if ring[0] == ring[-1] else list(ring) + [ring[0]]


def _poly_content(rings):
    """Contenido de un registro shape tipo 5 (Polygon/MultiPolygon)."""
    rings = [_closed(r) for r in rings]
    pts = [pt for ring in rings for pt in ring]
    xs = [x for x, _ in pts]
    ys = [y for _, y in pts]
    parts = []
    n = 0
    for ring in rings:
        parts.append(n)
        n += len(ring)
    flat = [c for pt in pts for c in pt]
    return (struct.pack("<i4d2i", 5, min(xs), min(ys), max(xs), max(ys),
                        len(rings), len(pts))
            + struct.pack(f"<{len(parts)}i", *parts)
            + struct.pack(f"<{len(flat)}d", *flat))


def _shp(path, contents):
    """Escribe un .shp mínimo: cabecera de 100 bytes + registros (sin .shx)."""
    body = bytearray()
    for i, content in enumerate(contents, start=1):
        body += struct.pack(">2i", i, len(content) // 2)
        body += content
    head = struct.pack(">i5i", 9994, 0, 0, 0, 0, 0)  # código + 5 sin uso (4-23)
    head += struct.pack(">i", (100 + len(body)) // 2)  # longitud en palabras
    head += struct.pack("<2i", 1000, 5)                # versión + shape type
    head += struct.pack("<4d", 0.0, 0.0, 1e6, 1e6)     # bbox XY (36-67)
    head += struct.pack("<4d", 0.0, 0.0, 0.0, 0.0)     # Z/M (68-99)
    assert len(head) == 100
    path.write_bytes(bytes(head) + bytes(body))


def _dbf(path, rows, fields=(("height", "N", 10, 3),)):
    """Escribe un .dbf dBase III mínimo. `rows`: dict por registro; una fila
    puede ser "*" (borrada) o dict campo → texto crudo."""
    rec_len = 1 + sum(w for _, _, w, _ in fields)
    header_len = 32 + 32 * len(fields) + 1
    out = bytearray(struct.pack("<B3B", 0x03, 26, 12, 18))
    out += struct.pack("<I", len(rows))
    out += struct.pack("<HH", header_len, rec_len)
    out += b"\x00" * 20
    for name, ftype, w, dec in fields:
        out += name.encode().ljust(11, b"\x00")[:11]
        out += ftype.encode()
        out += struct.pack("<IBB", 0, w, dec)
        out += b"\x00" * 14
    out += b"\x0d"
    for row in rows:
        out += b" " if row != "*" else b"*"   # byte de borrado dBase
        for name, _, w, _ in fields:
            raw = "" if row == "*" else str(row.get(name, ""))
            out += raw.encode()[:w].rjust(w)
    path.write_bytes(bytes(out))


def _tile(tmp_path, shapes, rows, *, fields=(("height", "N", 10, 3),),
          corrupt_shx=False):
    """Escribe el par .shp/.dbf (y un .shx corrupto opcional) → ruta .shp.

    `shapes`: anillos (tipo 5), None (shape tipo 1, punto) o bytes crudos
    (contenido del registro, para probar cabeceras cortas/corruptas)."""
    shp = tmp_path / "tile.shp"
    contents = []
    for rings in shapes:
        if rings is None:
            contents.append(struct.pack("<i2d", 1, 0.0, 0.0))  # punto
        elif isinstance(rings, (bytes, bytearray)):
            contents.append(bytes(rings))
        else:
            contents.append(_poly_content(rings))
    _shp(shp, contents)
    _dbf(tmp_path / "tile.dbf", rows, fields)
    if corrupt_shx:
        (tmp_path / "tile.shx").write_bytes(b"\xde\xad\xbe\xef")
    return str(shp)


def _polyz_content(rings):
    """Contenido de un registro tipo 15 (PolygonZ): XY + rango/array Z."""
    base = bytearray(_poly_content(rings))
    base[0:4] = struct.pack("<i", 15)
    npts = sum(len(_closed(r)) for r in rings)
    zmin, zmax = 0.0, 24.0
    return bytes(base) + struct.pack("<2d", zmin, zmax) \
        + struct.pack(f"<{npts}d", *([6.0] * npts))


def _box_rings(x0, y0, x1, y1):
    return [[(x0, y0), (x0, y1), (x1, y1), (x1, y0)]]
