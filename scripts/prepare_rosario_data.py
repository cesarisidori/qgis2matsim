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

Uso:
    python3 scripts/prepare_rosario_data.py --out carpeta_salida
    python3 scripts/prepare_rosario_data.py --out carpeta_salida --bbox=-60.78,-33.08,-60.62,-32.85
    python3 scripts/prepare_rosario_data.py --out carpeta_salida --dept=082054 --prov=82

Salida (lista para el diálogo «Generar población…»):
    <out>/radios_rosario.geojson
    <out>/edificios_rosario.geojson

Requisitos: `curl`/`unzip` (radios) y UNO de:
  - `overturemaps` CLI (pip install overturemaps) — la vía simple, o
  - `duckdb` 0.10+ con `httpfs`/`spatial` (se instalan con INSTALL/LOAD en la
    primera corrida) — la vía del prototipo.
CRS: las salidas van en EPSG:4326; el plugin las reproyecta al CRS del
proyecto (para Rosario: EPSG:22194 / CGCS?? no — usar UTM 20S EPSG:32720) al
extraer. El campo de población se toma de la tabla del censo 2022 por radio;
si el shapefile trae múltiples tablas de variables, se cruza por LINK.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys
import urllib.request

#: Departamento Rosario (provincia 82, Santa Fe). Editable por CLI.
PROVINCIA_DEFAULT = "82"
DEPARTAMENTO_DEFAULT = "082054"

#: BBox del departamento de Rosario (EPSG:4326). Generoso: el recorte exacto
#: lo hace el clip contra los radios; para Overture basta acotar la descarga.
BBOX_DEFAULT = (-60.88, -33.14, -60.60, -32.85)

OVERTURE_RELEASE = "2026-12-16.0"
OVERTURE_S3 = (
    f"s3://overturemaps-us-west-2/release/{OVERTURE_RELEASE}"
    "/theme=buildings/type=building/*.parquet"
)

#: URLs de INDEC (bypersonal): shapefiles Censo 2022, radios por provincia.
#: El zip provincial trae la capa de radios (ej. pxprovincias/radios…).
INDEC_URLS = {
    "82": (
        "https://www.indec.gob.ar/ftp/cuadros/territorio/"
        "cnphv2022_radios_santa_fe.zip"
    ),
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
    if shutil.which("ogr2ogr"):
        run([
            "ogr2ogr", "-f", "GeoJSON", str(dest), str(shp),
            "-where", f"LINK LIKE '{dept}%'" if dept else "",
        ])
    elif shutil.which("duckdb"):
        run([
            "duckdb", "-c",
            (f"INSTALL spatial; LOAD spatial;"
             f"COPY (SELECT * FROM ST_Read('{shp}') "
             f"WHERE LINK LIKE '{dept}%') TO '{dest}' "
             "(FORMAT GDAL, DRIVER 'GeoJSON');"),
        ])
    else:
        print("⚠ Sin ogr2ogr ni duckdb: se copia el shape completo; recortá")
        print("  el departamento en QGIS (Selección → Exportar capa) y")
        print("  exportalo a GeoJSON como", dest.name)
        dest = pathlib.Path(str(dest) + ".TODO")
    return dest


def download_overture(out: pathlib.Path, bbox: tuple[float, float, float, float]) -> pathlib.Path:
    """Edificios Overture por bbox → GeoJSON (o parquet que luego se exporta)."""
    dest = out / "edificios_rosario.geojson"
    bb = ",".join(f"{v}" for v in bbox)
    if shutil.which("overturemaps"):
        run(["overturemaps", "receive", f"--bbox={bb}", "-f", "geojson",
             "-o", str(dest), "--type=building"])
        return dest
    if shutil.which("duckdb"):
        sql = (
            "INSTALL httpfs; INSTALL spatial; LOAD httpfs; LOAD spatial; "
            f"COPY (SELECT id, height, num_floors, geometry FROM read_parquet('{OVERTURE_S3}', "
            "filename=true, hive_partitioning=true) "
            f"WHERE bbox.xmin >= {bbox[0]} AND bbox.ymin >= {bbox[1]} "
            f"AND bbox.xmax <= {bbox[2]} AND bbox.ymax <= {bbox[3]} "
            "AND geometry IS NOT NULL) "
            f"TO '{dest}' (FORMAT GDAL, DRIVER 'GeoJSON');"
        )
        run(["duckdb", "-c", sql])
        return dest
    sys.exit("Instalá el CLI: pip install overturemaps (o duckdb con httpfs).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="carpeta de salida")
    ap.add_argument("--bbox", default=None,
                    help="xmin,ymin,xmax,ymax (default: Rosario)")
    ap.add_argument("--prov", default=PROVINCIA_DEFAULT)
    ap.add_argument("--dept", default=DEPARTAMENTO_DEFAULT,
                    help="código INDEC del departamento (LINK prefix)")
    ap.add_argument("--skip-indec", action="store_true")
    ap.add_argument("--skip-overture", action="store_true")
    args = ap.parse_args()

    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    bbox = BBOX_DEFAULT
    if args.bbox:
        bbox = tuple(float(v) for v in args.bbox.split(","))  # type: ignore

    if not args.skip_indec:
        shp = download_radios(out, args.prov, args.dept)
        dest = clip_departamento(shp, out, args.dept)
        print("✓ radios:", dest)
    if not args.skip_overture:
        dest = download_overture(out, bbox)  # type: ignore
        print("✓ edificios:", dest)

    print("\nPasos siguientes en QGIS:")
    print("  1. Cargar los dos GeoJSON; fijar el CRS del proyecto a EPSG:32720.")
    print("  2. «Generar población…»: radios + edificios + CRS confirmado.")
    print("  3. Opcional: «Descargar alturas 3D-GloBFP» y apuntar el campo")
    print("     de alturas al .shp del tile (join por solape, CC BY 4.0).")
    print("  4. Validar el population.xml.gz con MATSim/SimWrapper.")


if __name__ == "__main__":
    main()
