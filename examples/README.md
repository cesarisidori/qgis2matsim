# 📦 examples — escenarios de prueba para QGIS2MATSim

Dos escenarios listos para importar con el plugin y probar **todo el flujo**:
importar → validar → editar → exportar → simular → calibrar. Ambos usan
**EPSG:25832** (el mismo CRS oficial que el resto del proyecto), así que en
QGIS la red cae sobre un mapa real al añadir un basemap (OSM u otro XYZ).

> Nota de CRS: Berlín pertenece a la zona UTM 33N; usamos EPSG:25832
> (zona 32N, como Hannover) tal como pide el proyecto. Las coordenadas son
> métricas y válidas; QGIS reproyecta el basemap on the fly.

## `demo_berlin/` — Demo Visible

El clásico escenario **equil** de MATSim (15 nodos, 23 links, 100 agentes
hogar-trabajo) **trasladado al centro de Berlín**: la traslación es pura
(dx = +806 300 m, dy = +5 828 000 m; ancla en Alexanderplatz ≈ 798 800,
5 828 000). Las distancias y duraciones del modelo son idénticas a equil;
solo cambian las coordenadas (y el `coordinateSystem` del config →
`EPSG:25832`).

Contenido:

| archivo | qué es |
|---|---|
| `config.xml` | config de equil adaptado (EPSG:25832, `population.xml`, `vehicles.xml`, `overwriteFiles=deleteDirectoryIfExists`) |
| `network.xml` | red de 15 nodos / 23 links en coordenadas de Berlín |
| `population.xml` | 100 agentes con actividades casa-trabajo (antes `plans100.xml`) |
| `vehicles.xml` | tipo de vehículo `car` |
| `counts_ejemplo.xml` | conteos **de 24 h** en 5 links (troncales ~113 veh/día, radiales ~9-108), coherentes con la corrida: los 5 links quedan con **GEH < 5** |

## `template_matsim/` — Proyecto Vacío (plantilla)

Un lienzo en blanco para empezar a editar desde cero:

| archivo | qué es |
|---|---|
| `config.xml` | config mínimo **preconfigurado** (EPSG:25832, scoring de `h`/`w`, 0 iteraciones) |
| `network.xml` | 2 nodos y una ida y vuelta en el centro de Berlín (3 km) |
| `population.xml` | 1 agente con casa y trabajo sobre el link `l1` |
| `counts.xml` | conteo de ejemplo del link `l1` (edítalo con tus datos) |
| `vehicles.xml` | tipo de vehículo `car` |

Dos sutilezas de MATSim ya resueltas dentro (con comentarios en los XML):

- cada nodo necesita **entrada y salida** por modo: con un solo link la
  simulación aborta ("unreachable links and nodes"), por eso la red es
  bidireccional;
- MATSim 2026 **no trae `activityParams` por defecto**: todo tipo de
  actividad que uses en la población necesita su parameterset en el config
  (el enriquecimiento del config al exportar con el plugin te avisa de los
  que faltan).

## Cómo importarlas en QGIS

1. Instala el plugin (ver `INSTALL.md` en la raíz del repositorio).
2. Menú **&MATSim → Datos → Importar MATSim**.
3. Directorio del escenario: `examples/demo_berlin` (o `template_matsim`).
4. GeoPackage de sesión: elige una ruta nueva (p. ej. `demo.gpkg`).
5. CRS: `EPSG:25832` se lee del config y se confirma solo.
6. Añade un basemap (OSM: `Browser → XYZ Tiles → OpenStreetMap`) y centrate
   en Berlín: la red queda sobre el mapa.

Flujo completo sugerido:

- **Editar**: capa «MATSim links» (los campos nuevos trae valores por defecto y el id se autocompleta al dibujar) → «Conmutar edición» → cambia
  `capacity`/`freespeed`/`length`/`permlanes`/`modes` → «Registrar
  ediciones de red» → «Deshacer/Rehacer ediciones de red» → «Exportar
  MATSim» (el XML lleva solo esos cambios).
- **Simular**: configura el motor (necesita Java + MATSim, ver
  `INSTALL.md`) → «Ejecutar Simulación» con el config del escenario.
- **Calibrar**: «Cargar Conteos» con `counts_ejemplo.xml` (o
  `template_matsim/counts.xml`) → corre la simulación → «Ver Calibración»
  (GEH contra `output_links.csv` de la corrida) → «Reporte de Calibración».
