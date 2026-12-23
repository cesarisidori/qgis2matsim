# Validación externa del generador de población contra Baviera (MiD / eqasim-Bavaria)

**Estado:** piloto completo con datos reales (2026-12-22). Generador: 0.11.17
(`run_pipeline` sin cambios de código). Datos y scripts fuera del repo en
`C:\Cesar\00_PROYECTOS_GIT\bavaria_validation\` (no viajan con el ZIP).

## 1. Objetivo

Validar que el generador híbrido propio (radios → edificios → IPU → destinos,
`docs/hybrid-population-design.md`) consume datos de **cualquier** país sin
modificaciones, y contrastar su comportamiento de viaje contra referencias
externas: el censo alemán (Zensus 2022), la encuesta MiD 2017/2023 (Bayern) y
el pipeline abierto eqasim-Bavaria (TUM + IRT SystemX).

## 2. Contrato de entrada: universalidad verificada

| Insumo | Contrato del plugin | Bayern | Cambio de código |
|---|---|---|---|
| Zonas | polígonos con `zone_id` + `population` (+ `households`) | VG250 Gemeinden (EPSG:25832) | **ninguno** |
| Marginales | campos con prefijos `HOGAR_`/`PERSONA_` (nombres INDEC como CONTRATO, ver `population_ipu.py`) | campos renombrados del Zensus 2022 | **ninguno** (solo data-prep) |
| Edificios | GeoJSON con `source="overture"` | Overture 2026-12 (826.023, ODbL) | **ninguno** |
| CRS | proyectado en metros (CRS-001/002) | UTM32N (EPSG:25832) | **ninguno** |
| OD | opcional (formato largo `zona_origen/zona_destino/proposito/viajes`) | no usada en v1 (fallback gravitario) | **ninguno** |

Hallazgo de diseño (confirmado, no bug): el mapeo de marginales del IPU es un
spec fijo con nombres INDEC (`HOGAR_TOTPOBH_1..6mas`,
`PERSONA_CONDACT_Ocupado/NO`, `PERSONA_ESTUDIA/NO_ESTUDIA`). Un censo alemán
con sus nombres nativos caería en el default (semilla uniforme 1-4, planes
home-únicos) — el plugin **corre** pero sin dimensiones. La integración correcta
es preparar la capa con los nombres del contrato (lo que este piloto hizo).
Pasar conteos de PERSONAS en `PERSONA_*` es entrada inválida (contrato:
hogares con presencia) — se usó la conversión documentada en la skill
(`hh_con_cat ≈ personas_cat × HH/pob`).

## 3. Datos (todos abiertos)

| Fuente | Uso | Licencia |
|---|---|---|
| BKG VG250-ew (31.12) | geometrías de Gemeinden + población registral | dl-de/by-2-0 |
| Destatis Zensus 2022 *Regionaltabellen* (Haushalte, Bildung/Erwerb, Bevölkerung) | marginales por Gemeinde en CSV embebido (RS 12 dígitos) | amtliche Statistik (libre) |
| Overture Buildings (bbox München) | edificios (826.023) | ODbL (vía Overture) |
| MiD 2017 Kurzreport Bayern / MiD 2023 Kurzbericht Bayern | referencia de comportamiento | publicado por BMVI/BMV |

Receta reproducible: `build_bavaria_zones.py` (join VG250↔Regionaltabellen por
ARS de 12 dígitos, presencia por conversión) → `build/bavaria_zones.geojson`;
`download_buildings.py`/overturemaps CLI → edificios; `run_munich.py`
(PopulationInputs directo, sin QGIS) → `run_pipeline`.

Notas de datos: 2.056 de 2.221 Gemeinden de VG250-2023 matchean el Zensus (el
resto son fusiones posteriores al 15.05.2022). Los escolares del Zensus son
solo de régimen escolar (universitarios no; se documenta). Los marginales de
edad/sexo no entran al IPU (el generador no los modela).

## 4. Corrida piloto (105 Gemeinden del área de München; ~2,47 M hab)

```
zonas 105 · edificios 826.023 (93 % aptos)
tiempo: carga 98 s + pipeline 145 s  (sin QGIS, worker puro)
```

| Magnitud | Generado | Referencia externa | Desvío |
|---|---|---|---|
| Hogares | 1.239.710 | Zensus 1.239.710 | **0 (exacto)** |
| Personas | 2.431.758 | Σ(tamaño×hogares) = 2.431.803 | −45 (0.002 %) |
| Empleados (personas) | 1.244.822 | presencia 611.255 hogares (semilla expandida) | coherente |
| Estudiantes (personas) | 275.603 | escolares 218.250 + universitarios no modelados | coherente |
| IPU no convergido | 7 de 105 zonas (mejor esfuerzo, residual ≤ 0.4 %) | — | — |

La población generada reproduce Σ(tamaño_de_hogar × hogares) del censo, no el
campo `population` (2.472.563): el Zensus cuenta personas en alojamientos
colectivos y arreglos que el modelo hogares-IPU no representa. Comportamiento
esperado y documentado (skill 0.11.6).

## 5. Comportamiento de viaje vs MiD (estructural: solo H→trabajo/educación→H)

| Métrica | Piloto (2.432k personas) | MiD Bayern 2023 | Diagnóstico |
|---|---|---|---|
| Legs/persona | **1,14** (43 % sin legs: menores/jubilados/paro) | 2,9 | estructural: solo trabajo/educación (MiD: 30 % ocio, 14 % compras, 11 % gestión, 7 % formación…) |
| Modal split legs | **car 99,8 % / walk 0,2 %** | MIV 56 %, Fuß 24 %, Rad 11 %, ÖV 10 % (Metropole München: MIV 29 %, ÖV 23 %) | estructural: sin ÖV/bici/pasajero; umbral 2 km |
| Distancia al trabajo (mediana) | **15,4 km** | 7,8 km (2017) | sesgo alto: gravitario d0=5 km sobre 105 zonas GRANDES (Gemeinde) + distancias intra-zona de 5–15 km |
| Distancia a educación (mediana) | **7,4 km** | 2,9 km (2017) | idem |
| Cadenas | H→W/E→H (máx 2 legs) | ~2,9 Wege/persona con cadenas multi-propósito | estructural |

## 6. eqasim-Bavaria: comparación directa pendiente (receta)

eqasim-Bavaria existe (`github.com/eqasim-org/eqasim-bavaria`, GPL, synpp) y
trayectos/actividades provienen de la encuesta FRANCESA ENTD 2008 trasplantada
con marginales bávaros (misma metodología que Île-de-France). **No publica
outputs**: la comparación directa exige correr su pipeline (`config_munich_0.1.yml`:
Munich 10 %) con 8 datasets manuales (GENESIS con sesión, Hausumringe por
Regierungsbezirk, KBA, GTFS) y una corrida de horas — diferido con receta
documentada en su `docs/population.md`. Referencia legítima en este ciclo:
sus distribuciones se validan contra los MISMOs marginales de Zensus (su
`analysis/reference/census`), así que la validación socio-demográfica de
§4 aplica a ambos por igual; en comportamiento de viaje eqasim usa la ENTD
(no alemana), por lo que MiD es el mejor baseline externo disponible.

## 7. Hallazgos y recomendaciones

1. **Universalidad confirmada**: el pipeline completo corrió con datos alemanes
   sin tocar el repo. No hay hardcodeos a Argentina/Rosario más allá de los
   nombres de marginales (que son el contrato declarado).
2. **El mayor sesgo de viaje es el gravitario sin OD**: mediana de viaje al
   trabajo 15,4 km vs 7,8 km observada. El siguiente refinamiento de mayor
   impacto es incorporar la **Pendlerstatistik 2022** (Destatis, Gemeinde↔Gemeinde)
   convertida al formato OD del plugin (`zona_origen/zona_destino/proposito/viajes`,
   propósito work); la educación quedaría gravitaria o con OD escolar si aparece
   una fuente.
3. **El umbral de 2 km para walk es el único mecanismo de modo**; dentro de
   zonas Municipio-level (20 km de lado) casi todo cae en car. Zonas más finas
   (Zensus 100 m-grid agregado a distritos/boroughs) + umbral por zona mejorarían
   el split walk/car.
4. **Pt/bike/pasajero ausentes**: para comparar el Modal Split hace falta el
   modo `pt` (el plugin ya tiene transit_schedule para export) y la bicicleta
   (es la única forma de acercarse al 45 % de Umweltverbund de MiD). Anotado
   como línea de desarrollo, no bug.
5. **Edades/sexo no modeladas** (comparación de edades no aplicable); el IPU
   admite dims nuevas si se amplía `INDEC_DIMS_SPEC` con dim de edad (Zensus
   2022 Regionaltabellen ya trae clases de edad por Gemeinde).

## 9. OD Pendlerstatistik 2022 (destinos de trabajo; integración y estado)

**Fuente**: *Pendlerstatistik 2022*, Bayerisches Landesamt für Statistik,
publicada en la **Regionaldatenbank Deutschland (EVAS 12211)** y en
GENESIS-Online (tabla 12211-0001). Flujos Wohnort→Arbeitsort por Gemeinde.
**Licencia**: amtliche Statistik libre con atribución (misma familia que el
Zensus 2022 ya usado). Descarga CSV con cuenta gratuita en
`regionalstatistik.de` / `genesis.destatis.de`.

**Integración: cero código en el generador.** El insumo OD ya es parte del
contrato del plugin (`PopulationInputs.od_csv` + `mode="auto"/"od"`,
`population_inputs.py`; `population_pipeline.py` la carga con
`load_od_matrix`): la conversión es data-prep externo, igual que lo fue el
Zensus → marginales:

1. CSV del Pendlerstatistik (AGS/Gemeindekennziffer 8 dígitos) → ARS-12
   (mismo mapeo VG250↔ARS-12 de `build_bavaria_zones.py`; las fusiones
   post-15.05.2022 sin match se agregan al municipio vigente o se descartan
   con aviso — 2.056/2.221 matchean).
2. Filas `Wohnort;Arbeitsort;viajes` → formato largo del plugin
   `zona_origen;zona_destino;proposito;viajes` con propósito `work`
   (sinónimos aceptados: `work/trabajo/empleo`). Se excluye el flujo
   intra-Gemeinde (`origen==destino`): el plugin lo trata como distancia
   intra-zona (H3), que es justamente lo que la OD no observa.
3. En `run_munich.py`: `PopulationInputs(od_csv=..., mode="od")` (o
   `mode="auto"` para fallback gravitario si el CSV falta).

**Mecanismo verificado en vivo vía MCP (QGIS 3.44.7, mini-prueba 2026-12-23)**:
misma corrida del `run_pipeline` con y sin `od_csv` sobre 5 zonas lineales a
10 km (EPSG:32720, 2.000 hab/800 hogares por zona, insumos idénticos y misma
semilla):

| Corrida | Personas | Legs trabajo | Mediana dist. trabajo |
|---|---|---|---|
| Sin OD (gravitario d0=5 km) | 10.000 | 6.250 | **10,7 km** (dominado por la zona vecina a 10 km — el mismo sesgo estructural de Baviera) |
| Con OD (todo el trabajo → zona a 40 km) | 10.000 | 6.250 | **20,7 km** (teórico 20 km con orígenes uniformes: 40/30/20/10/0) |

Hogares (4.000) y personas (10.000) INVARIANTES entre corridas; la mediana
obedeció a la OD (10,7 → 20,7 km). Nota del fixture: con marginales
simplificados la dimensión `hh_size` cayó al default uniforme (1-4) — aviso
del pipeline; irrelevante para el mecanismo (mismos insumos en ambas
corridas, totales invariantes).

**Impacto esperado en el contraste (§5)**: la OD fija el destino real
observado, así que la mediana al trabajo debería bajar de 15,4 km hacia el
7,8 km de MiD; el gravitario queda solo para el residuo sin OD. La
asignación de destinos educativos sigue gravitaria (no hay OD escolar).

**Estado (2026-12-23)**: insumo soportado y verificado el mecanismo end to
end en vivo (ver BACKLOG); la **re-corrida del piloto de 105 Gemeinden
está BLOQUEADA por datos**: los assets del piloto (zonas con marginales
Zensus, 826.023 edificios Overture, `run_munich.py`) viven en
`C:\Cesar\00_PROYECTOS_GIT\bavaria_validation\` (máquina Windows) y no en
el entorno donde se hizo esta verificación. Retomar copiando esa carpeta
(o corriendo en la Windows y contrastando con `analyze_output.py`).

## 8. Reproducción

Scripts en `bavaria_validation/` (fuera del repo): `build_bavaria_zones.py`,
`download_buildings.py`, `run_munich.py`, `analyze_output.py`; salidas en
`build/` y `outputs/`. El `population.xml.gz` del piloto queda como artefacto
de la validación (2.432k personas, ~100 MB comprimido).
