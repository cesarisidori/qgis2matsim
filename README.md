# matsimkit — núcleo F1

Núcleo Python (MIT) para editar y validar escenarios MATSim sobre base GIS.
**F1**: I/O con round-trip, modelo, grafo, validación (SARIF), storage GeoPackage,
sesión y CLI. Sin QGIS (F2) y sin ejecución de MATSim en el núcleo: la
simulación la lanza el plugin por subproceso (F3).

## Instalar

```bash
uv venv && uv pip install -e ".[dev]"     # núcleo stdlib
uv pip install -e ".[dev,fast,accel]"     # con lxml/zstandard/pyproj/scipy/networkx
```

Python ≥ 3.10. Hard deps: solo stdlib (+ pyproj opcional para transformaciones CRS).

## CLI

```bash
matsimkit load    --dir escenario/ --out escenario.gpkg --crs EPSG:2154 [--overwrite]
matsimkit validate --dir escenario/ --crs EPSG:2154 --format sarif
matsimkit validate --gpkg escenario.gpkg
matsimkit export  --gpkg escenario.gpkg --out-dir export/ [--formats network,config] [--overwrite]
matsimkit doctor  [--matsim-jar x.jar] [--eqasim-dir dir]
```

Exit codes de `validate`: `0` sin findings ≥ warn (waived no cuentan) · `1` error ·
`2` solo warn · `3` error interno/I/O.

## Alcance F1 y estado por formato

| Formato | Lectura | Edición (F1) | Escritura | Round-trip |
|---|---|---|---|---|
| network (v1/v2 DTD) | ✔ | ✔ (vía journal) | ✔ (misma versión declarada, K1) | R0 verbatim / R1 / R2 |
| population (v5/v6) | ✔ | ✘ (solo lectura+validación) | passthrough | R0 verbatim |
| facilities (v1/v2) | ✔ | ✔ | ✔ | R0/R1/R2 |
| transitSchedule (v1/v2) | ✔ | ✔ (stops/líneas) | ✔ | R0/R1/R2 |
| config (v1/v2) | ✔ | ✔ (params) | ✔ | R0/R1/R2 |
| households/vehicles/transit_vehicles/counts (XSD) | retención fiel | ✘ | passthrough verbatim | R0 |

- **R0**: export sin edición ⇒ bytes idénticos (incl. `.gz`/`.zst`).
- **R1**: con edición, releer = mismo modelo + cambios; MATSim parsea sin warnings nuevos.
- **R2**: diff canónico (elemento a elemento, atributos ordenados) = solo cambios.
- CRS sin confirmar → sin capas espaciales en el GPKG y export bloqueado (CRS-001).
- Reglas F1: NET-001..008, FAC-001..005, CFG-001..005, GEN-001..002, CRS-001..002,
  POP-001..007, PT-001..006. Overrides: `matsimkit.rules.json` (JSON, no YAML).

## Licencias

Core MIT. Plugin QGIS (F2–F3): GPL-2.0-or-later. MATSim/eqasim se invocan por subproceso,
no se enlazan ni se distribuyen. Clean-room respecto de MobilityStudio.
