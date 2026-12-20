#!/usr/bin/env python3
"""Prepara los datos de prueba del flujo híbrido de población para Rosario.

Descarga/extrae, para un bbox configurable (default: partido de Rosario,
Santa Fe):
  1. Radios censales INDEC (Censo 2022): shapefiles nacionales por provincia
     (base/estructura radial), recortados al departamento elegido y convertidos
     a GeoJSON con los campos que el diálogo espera (zone_id, población,
     hogares y variables numéricas opcionales).
  2. Edificios de Overture Maps (theme=buildings, type=building) por bbox,
     vía DuckDB (+ extensión spatial) o el CLI oficial `overturemaps`.
  3. Atractores (POIs) de Overture Maps (type=place) por bbox vía el CLI
     `overturemaps`, filtrados a las categorías del plugin y exportados como
     puntos con solo `category` (y `capacity` si la fuente la provee).

Uso:
    python3 scripts/prepare_rosario_data.py --out carpeta_salida
    python3 scripts/prepare_rosario_data.py --out carpeta_salida --bbox=-60.78,-33.08,-60.62,-32.85
    python3 scripts/prepare_rosario_data.py --out carpeta_salida --dept=082054 --prov=82
    python3 scripts/prepare_rosario_data.py --out carpeta_salida --skip-attractors

Salida (lista para el diálogo «Generar población…»):
    <out>/radios_rosario.geojson
    <out>/edificios_rosario.geojson
    <out>/atractores_rosario.geojson

Requisitos: `curl`/`unzip` (radios), `overturemaps` CLI (pip install
overturemaps) para atractores y UNO de los siguientes para edificios:
  - `overturemaps` CLI (pip install overturemaps) — la vía simple, o
  - `duckdb` 0.10+ con `httpfs`/`spatial` (se instalan con INSTALL/LOAD en la
    primera corrida) — la vía del prototipo.
CRS: las salidas van en EPSG:4326; el plugin las reproyecta al CRS del
proyecto (para Rosario: UTM 20S EPSG:32720) al extraer. El campo de población
se toma de la tabla del censo 2022 por radio; si el shapefile trae múltiples
tablas de variables, se cruza por LINK.
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.request

#: Departamento Rosario (provincia 82, Santa Fe). Editable por CLI.
PROVINCIA_DEFAULT = "82"
DEPARTAMENTO_DEFAULT = "082054"

#: BBox del departamento de Rosario (EPSG:4326). Generoso: el recorte exacto
#: lo hace el clip contra los radios; para Overture basta acotar la descarga.
BBOX_DEFAULT = (-60.88, -33.14, -60.60, -32.85)

OVERTURE_RELEASE = "2026-12-16.0"


def overture_s3(release: str | None = None) -> str:
    """URI S3 de edificios para un release de Overture (default: actual)."""
    text = str(OVERTURE_RELEASE if release is None else release).strip()
    if not text:
        raise ValueError("release de Overture vacío")
    return (
        f"s3://overturemaps-us-west-2/release/{text}"
        "/theme=buildings/type=building/*.parquet"
    )


OVERTURE_S3 = overture_s3()


def sql_literal(value: object) -> str:
    """Literal SQL entre comillas simples, con ``'`` duplicada (escape)."""
    text = "" if value is None else str(value)
    return "'" + text.replace("'", "''") + "'"


def validate_dept(dept: str) -> str:
    """Código INDEC de departamento: solo dígitos (vacío permitido)."""
    text = "" if dept is None else str(dept)
    if not re.fullmatch(r"[0-9]*", text):
        raise ValueError(
            f"--dept inválido ({dept!r}): debe contener solo dígitos "
            "(código INDEC del departamento)."
        )
    return text


def validate_bbox(bbox) -> tuple[float, float, float, float]:
    """BBox WGS 84: 4 floats finitos, rangos geográficos y min < max."""
    try:
        values = tuple(float(v) for v in bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"bbox inválido ({bbox!r}): se esperaban 4 números "
            "(xmin, ymin, xmax, ymax)."
        ) from exc
    if len(values) != 4:
        raise ValueError(
            f"bbox inválido ({bbox!r}): se esperaban 4 números "
            "(xmin, ymin, xmax, ymax)."
        )
    xmin, ymin, xmax, ymax = values
    if not all(math.isfinite(v) for v in values):
        raise ValueError("bbox inválido: todos los valores deben ser finitos.")
    if not (-180.0 <= xmin <= 180.0 and -180.0 <= xmax <= 180.0
            and -90.0 <= ymin <= 90.0 and -90.0 <= ymax <= 90.0):
        raise ValueError(
            "bbox inválido: fuera de rango WGS 84 "
            "(x en [-180, 180], y en [-90, 90])."
        )
    if not (xmin < xmax and ymin < ymax):
        raise ValueError(
            "bbox inválido: se requiere xmin < xmax e ymin < ymax.")
    return xmin, ymin, xmax, ymax


def parse_bbox(text: str) -> tuple[float, float, float, float]:
    """Parsea ``--bbox`` («xmin,ymin,xmax,ymax») y lo valida."""
    parts = str(text).split(",")
    if len(parts) != 4:
        raise ValueError(
            f"bbox inválido ({text!r}): se esperaban 4 números separados "
            "por comas (xmin,ymin,xmax,ymax)."
        )
    return validate_bbox(parts)

#: URLs de INDEC (bypersonal): shapefiles Censo 2022, radios por provincia.
#: El zip provincial trae la capa de radios (ej. pxprovincias/radios…).
INDEC_URLS = {
    "82": (
        "https://www.indec.gob.ar/ftp/cuadros/territorio/"
        "cnphv2022_radios_santa_fe.zip"
    ),
}

#: Mapeo de categorías Overture Places → categorías del plugin.
#: Fuente real del GeoJSON de places (`overturemaps download -t place`):
#: `properties.taxonomy.primary` (p. ej. "college_university"),
#: `properties.taxonomy.hierarchy` (lista de ancestros, p. ej.
#: ["shopping", "specialty_store", "flowers_and_gifts_store"]) y
#: `properties.basic_category` (igual a taxonomy.primary); este esquema no
#: trae `properties.categories`.
#: Claves: prefijos de token normalizados (minúsculas, sin acentos) que se
#: buscan por tokens en taxonomy.primary y taxonomy.hierarchy (en ese orden),
#: con basic_category como respaldo. Valores: categorías consumidas por
#: `matsimkit.activity_assignment.DEFAULT_CATEGORY_WEIGHTS`.
#: Hospital/clínica → "hospital"; salud/health/medical genéricos → "salud".
#: Lo que no case con ninguna clave se descarta.
ATTRACTION_CATEGORY_MAP: dict[str, str] = {
    # Salud: hospital/clínica → "hospital"; genéricos → "salud".
    "hospital": "hospital",
    "clinic": "hospital",
    "clinica": "hospital",
    "salud": "salud",
    "health": "salud",
    "medical": "salud",
    # Educación.
    "universidad": "universidad",
    "university": "universidad",
    "school": "educacion",
    "preschool": "educacion",
    "escuela": "educacion",
    "educacion": "educacion",
    "education": "educacion",
    # Comercio.
    "shopping": "comercio",
    "store": "comercio",
    "restaurant": "comercio",
    "food": "comercio",
    "retail": "comercio",
    "commerce": "comercio",
    "comercio": "comercio",
    # Gobierno (antes que oficina: "government_office" → gobierno).
    "government": "gobierno",
    "civic": "gobierno",
    "gobierno": "gobierno",
    # Oficina.
    "office": "oficina",
    "oficina": "oficina",
    "professional": "oficina",
    "financial": "oficina",
    # Industria.
    "manufacturer": "industria",
    "industry": "industria",
    "industria": "industria",
    "factory": "industria",
    "hardware": "industria",
    # Deporte/recreación.
    "sport": "deporte",
    "gym": "deporte",
    "fitness": "deporte",
    "recreation": "deporte",
    "deporte": "deporte",
}


def run(cmd: list[str]) -> None:
    print("$", " ".join(cmd))
    subprocess.run(cmd, check=True)


def download(url: str, dest: pathlib.Path) -> None:
    print(f"↓ {url}")
    with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as fh:
        shutil.copyfileobj(resp, fh, length=1 << 20)


def download_radios(out: pathlib.Path, provincia: str, dept: str) -> pathlib.Path:
    """Baja el zip provincial del Censo 2022 y recorta el departamento.

    El recorte se hace en el mismo script con una selección por atributo
    (columna LINK/departamento): simple, sin dependencias de GDAL.
    """
    url = INDEC_URLS.get(provincia)
    if url is None:
        sys.exit(
            f"No hay URL de radios para la provincia {provincia}; "
            f"agregala a INDEC_URLS (Censo 2022, shapefiles por provincia)."
        )
    zip_path = out / f"radios_prov_{provincia}.zip"
    download(url, zip_path)
    run(["unzip", "-o", "-q", str(zip_path), "-d", str(out / "radios_raw")])
    # El shapefile provincial puede pesar cientos de MB; el GeoJSON final
    # solo conserva los radios del departamento.
    shp_candidates = sorted((out / "radios_raw").glob("*.shp"))
    if not shp_candidates:
        sys.exit("No hay .shp en el zip provincial; revisá la URL de INDEC.")
    return shp_candidates[0]


def clip_departamento(shp: pathlib.Path, out: pathlib.Path, dept: str) -> pathlib.Path:
    """Convierte el shape provincial a GeoJSON y filtra por código de dept.

    Sin GDAL: si `ogr2ogr` está en el PATH se usa (vía rápida); si no,
    `duckdb` con spatial. Último recurso: el GeoJSON completo para recortar
    en QGIS a mano (se avisa).
    """
    dest = out / "radios_rosario.geojson"
    dept_like = sql_literal(f"{dept}%")
    where = f"LINK LIKE {dept_like}" if dept else ""
    if shutil.which("ogr2ogr"):
        run([
            "ogr2ogr", "-f", "GeoJSON", str(dest), str(shp),
            "-where", where,
        ])
    elif shutil.which("duckdb"):
        run([
            "duckdb", "-c",
            (f"INSTALL spatial; LOAD spatial;"
             f"COPY (SELECT * FROM ST_Read({sql_literal(str(shp))}) "
             f"WHERE LINK LIKE {dept_like}) TO {sql_literal(str(dest))} "
             "(FORMAT GDAL, DRIVER 'GeoJSON');"),
        ])
    else:
        print("⚠ Sin ogr2ogr ni duckdb: se copia el shape completo; recortá")
        print("  el departamento en QGIS (Selección → Exportar capa) y")
        print("  exportalo a GeoJSON como", dest.name)
        dest = pathlib.Path(str(dest) + ".TODO")
    return dest


def _tag_overture_source(geojson: pathlib.Path) -> None:
    """Etiqueta cada feature del GeoJSON del CLI con ``source='overture'``.

    Igual que la rama DuckDB (``'overture' AS source``): el reporte de
    atribución ODbL del pipeline necesita el campo `source` en la capa.
    """
    if not geojson.is_file():
        return
    data = json.loads(geojson.read_text(encoding="utf-8"))
    changed = False
    for feature in data.get("features", []):
        props = feature.get("properties")
        if not isinstance(props, dict):
            props = {}
            feature["properties"] = props
        if not props.get("source"):
            props["source"] = "overture"
            changed = True
    if changed:
        geojson.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")


def download_overture(out: pathlib.Path,
                      bbox: tuple[float, float, float, float],
                      release: str | None = None) -> pathlib.Path:
    """Edificios Overture por bbox → GeoJSON (o parquet que luego se exporta)."""
    bbox = validate_bbox(bbox)
    dest = out / "edificios_rosario.geojson"
    bb = ",".join(f"{v}" for v in bbox)
    if shutil.which("overturemaps"):
        run(["overturemaps", "download", f"--bbox={bb}", "-f", "geojson",
             "-t", "building", "-o", str(dest)])
        _tag_overture_source(dest)
        return dest
    if shutil.which("duckdb"):
        s3 = sql_literal(overture_s3(release))
        sql = (
            "INSTALL httpfs; INSTALL spatial; LOAD httpfs; LOAD spatial; "
            "COPY (SELECT id, height, num_floors, 'overture' AS source, "
            f"geometry FROM read_parquet({s3}, "
            "filename=true, hive_partitioning=true) "
            f"WHERE bbox.xmin >= {bbox[0]!r} AND bbox.ymin >= {bbox[1]!r} "
            f"AND bbox.xmax <= {bbox[2]!r} AND bbox.ymax <= {bbox[3]!r} "
            "AND geometry IS NOT NULL) "
            f"TO {sql_literal(str(dest))} (FORMAT GDAL, DRIVER 'GeoJSON');"
        )
        run(["duckdb", "-c", sql])
        return dest
    sys.exit("Instalá el CLI: pip install overturemaps (o duckdb con httpfs).")


def _fold_attraction_text(value: object) -> str:
    """Normaliza texto para comparar categorías (sin acentos, minúsculas)."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.strip().lower()


def _overture_category_values(props: dict) -> list[str]:
    """Categorías de un place Overture según el esquema real.

    Orden: `taxonomy.primary`, `taxonomy.hierarchy` (ancestros) y
    `basic_category`. Se conserva un respaldo para `categories.*` de esquemas
    previos.
    """
    values: list = []
    taxonomy = props.get("taxonomy")
    if isinstance(taxonomy, dict):
        values.append(taxonomy.get("primary"))
        hierarchy = taxonomy.get("hierarchy")
        if isinstance(hierarchy, (list, tuple)):
            values.extend(hierarchy)
        elif hierarchy:
            values.append(hierarchy)
    elif isinstance(taxonomy, str):
        values.append(taxonomy)
    values.append(props.get("basic_category"))
    categories = props.get("categories")
    if isinstance(categories, dict):
        values.append(categories.get("primary"))
        alternate = categories.get("alternate")
        if isinstance(alternate, (list, tuple)):
            values.extend(alternate)
        elif alternate:
            values.append(alternate)
    elif isinstance(categories, (list, tuple)):
        values.extend(categories)
    elif categories:
        values.append(categories)
    return [v for v in values if isinstance(v, str) and v.strip()]


def _map_attraction_category(props: dict) -> str | None:
    """Categoría del plugin para un POI Overture, o None si se descarta.

    Matching por tokens (prefijos) sobre taxonomy.primary/hierarchy y
    basic_category, en orden de ATTRACTION_CATEGORY_MAP (las reglas
    específicas como hospital/clinic van antes que health).
    """
    for raw in _overture_category_values(props):
        normalized = _fold_attraction_text(raw)
        tokens = (
            normalized.replace(".", " ").replace("_", " ")
            .replace("-", " ").replace("/", " ").split()
        )
        for key, target in ATTRACTION_CATEGORY_MAP.items():
            if any(token.startswith(key) for token in tokens):
                return target
    return None


def _attraction_capacity(props: dict) -> float | None:
    """`capacity` positiva y finita si la fuente la provee; si no, None."""
    raw = props.get("capacity")
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isfinite(value) and value > 0:
        return value
    return None


def _is_wgs84_point(geometry: object) -> bool:
    """Geometría PUNTO con coordenadas numéricas finitas en rango WGS84."""
    if not isinstance(geometry, dict) or geometry.get("type") != "Point":
        return False
    coords = geometry.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return False
    try:
        lon, lat = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return False
    return (math.isfinite(lon) and math.isfinite(lat)
            and -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0)


def download_attractors(out: pathlib.Path,
                        bbox: tuple[float, float, float, float]) -> pathlib.Path:
    """Atractores (places) de Overture por bbox → GeoJSON filtrado.

    Descarga con el CLI `overturemaps` a `<out>/atractores_rosario.geojson`
    y lo post-procesa con stdlib: conserva puntos WGS84 de categorías
    relevantes (`ATTRACTION_CATEGORY_MAP`, fuente taxonomy.primary /
    taxonomy.hierarchy / basic_category) y deja por Feature solo `category`
    y, si la fuente la trae válida, `capacity`. Cuenta e imprime descartados.
    """
    bbox = validate_bbox(bbox)
    if not shutil.which("overturemaps"):
        sys.exit("Instalá el CLI: pip install overturemaps (o duckdb con httpfs).")
    dest = out / "atractores_rosario.geojson"
    bb = ",".join(f"{v}" for v in bbox)
    run(["overturemaps", "download", f"--bbox={bb}", "-f", "geojson",
         "-t", "place", "-o", str(dest)])

    with dest.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    raw_features = raw.get("features") if isinstance(raw, dict) else None
    if not isinstance(raw_features, list):
        sys.exit(f"GeoJSON de atractores inválido (sin features): {dest}")

    kept: list[dict] = []
    discarded = 0
    for feature in raw_features:
        if not isinstance(feature, dict):
            discarded += 1
            continue
        geometry = feature.get("geometry")
        props = feature.get("properties")
        if not isinstance(props, dict):
            props = {}
        category = _map_attraction_category(props)
        if category is None or not _is_wgs84_point(geometry):
            discarded += 1
            continue
        out_props: dict[str, object] = {"category": category}
        capacity = _attraction_capacity(props)
        if capacity is not None:
            out_props["capacity"] = capacity
        coords = geometry["coordinates"]
        kept.append({
            "type": "Feature",
            "properties": out_props,
            "geometry": {
                "type": "Point",
                "coordinates": [float(coords[0]), float(coords[1])],
            },
        })

    result = {"type": "FeatureCollection", "features": kept}
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False)
        tmp.replace(dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    print(f"✓ atractores: {len(kept)} POIs relevantes, {discarded} descartados")
    return dest


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="carpeta de salida")
    ap.add_argument("--bbox", default=None, type=parse_bbox,
                    help="xmin,ymin,xmax,ymax en WGS 84 (default: Rosario)")
    ap.add_argument("--prov", default=PROVINCIA_DEFAULT)
    ap.add_argument("--dept", default=DEPARTAMENTO_DEFAULT,
                    type=validate_dept,
                    help="código INDEC del departamento (LINK prefix)")
    ap.add_argument("--overture-release", default=OVERTURE_RELEASE,
                    help="release de Overture Maps (default: %(default)s)")
    ap.add_argument("--skip-indec", action="store_true")
    ap.add_argument("--skip-overture", action="store_true")
    ap.add_argument("--skip-attractors", action="store_true")
    return ap


def main() -> None:
    args = build_parser().parse_args()

    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    bbox = args.bbox if args.bbox is not None else BBOX_DEFAULT

    if not args.skip_indec:
        shp = download_radios(out, args.prov, args.dept)
        dest = clip_departamento(shp, out, args.dept)
        print("✓ radios:", dest)
    if not args.skip_overture:
        dest = download_overture(
            out, bbox, release=args.overture_release)
        print("✓ edificios:", dest)
    if not args.skip_attractors:
        dest = download_attractors(out, bbox)
        print("✓ atractores:", dest)

    print("\nPasos siguientes en QGIS:")
    print("  1. Cargar los tres GeoJSON; fijar el CRS del proyecto a EPSG:32720.")
    print("  2. «Generar población…»: radios + edificios + CRS confirmado.")
    print("  3. Opcional: «Descargar alturas 3D-GloBFP» y apuntar el campo")
    print("     de alturas al .shp del tile (join por solape, CC BY 4.0).")
    print("  4. Validar el population.xml.gz con MATSim/SimWrapper.")
    print("  5. Cargar atractores_rosario.geojson… y elegirlo como capa de")
    print("     atractores en «Generar población…» (campo category).")


if __name__ == "__main__":
    main()
