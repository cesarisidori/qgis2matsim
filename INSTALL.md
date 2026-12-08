# 🔧 INSTALL.md — instalación del paquete de prueba QGIS2MATSim 0.9.0

Guía para instalar el plugin y sus dependencias y probar el flujo completo
con los escenarios de `examples/`. Tiempo estimado: 15-20 min.

## 0. Requisitos

| requisito | versión | para qué |
|---|---|---|
| QGIS | 3.28 o mayor (probado con 3.40/3.44) | el anfitrión del plugin |
| Python | el que trae QGIS (3.12) | ejecuta el núcleo `matsimkit` |
| Java | 21 o mayor (probado con 25) | motor de simulación MATSim |
| MATSim | 2026.0 (release ZIP) | jar del motor |
| matsimkit | ≥ 0.2.3 | núcleo Python del plugin (sin él no carga) |
| SUMO (netconvert) | paquete pip `eclipse-sumo` (opcional) | convertir redes viales de OSM a `network.xml`; instalación con un clic desde el asistente |
| OSMnx | paquete pip `osmnx` (opcional) | descargar la red vial directamente de OpenStreetMap por lugar, extensión del mapa o polígono; instalación con un clic desde el asistente |
| pt2matsim | `-shaded.jar` 26.12.1 (opcional) | convertir el `.osm` en red MATSim; descarga con un clic desde el asistente |

Las demás dependencias son opcionales: SUMO/netconvert solo para importar
red desde OSM (la vía pt2matsim no lo necesita), OSMnx solo para la descarga
directa (arrastra geopandas/shapely/networkx: es una descarga grande; el
plugin carga igual sin él) y, recomendado en el Python
de QGIS, `pip install matsimkit lxml zstandard`
(lxml + zstandard, escenarios comprimidos y más rápido).

> **No instales pyproj en el Python de QGIS.** QGIS ya trae su propio PROJ
> (el de GDAL/osr) y el plugin lo usa directamente. Un `pip install pyproj`
> (por ejemplo con `matsimkit[fast]`) añade un segundo runtime PROJ al mismo
> proceso y el primer uso de CRS puede terminar en
> `Windows fatal exception: access violation`.

## 1. Java

Comprueba si ya lo tienes:

```bash
java -version    # Linux/macOS
java -version    # Windows (cmd o PowerShell)
```

Si falta (necesitas 21+): <https://adoptium.net/> (Temurin 21/25 JRE).
Con `java -version` respondiendo, listo.

## 2. MATSim (motor de simulación)

Descarga el release y descomprímelo donde quieras (p. ej. `C:\MATSIM\` en
Windows o `~/MATSIM/` en Linux):

- <https://repo.matsim.org/repository/matsim/org/matsim/matsim/2026.0/matsim-2026.0-release.zip>

El jar que el plugin pide es `matsim-2026.0.jar` (sale dentro del ZIP).
No hace falta instalar nada: el plugin solo necesita la ruta del jar.

## 3. matsimkit (núcleo Python del plugin)

Instálalo **en el Python de QGIS** (no en un venv aparte):

```powershell
# Windows (intérprete que trae QGIS):
cd <carpeta-donde-esta-el-repo-o-el-src>
& "C:\Program Files\QGIS 3.40.10\bin\python-qgis.bat" -m pip install matsimkit --only-binary=:all:
```

```bash
# Linux/macOS (el python3 de la distro suele ser el de QGIS en Linux):
python3 -m pip install matsimkit
```

> Si no hay paquete en PyPI para tu plataforma, pide el sdist/wheel interno
> o instala `pip install -e <ruta-del-src-de-matsimkit>`.

Opcional (recomendado): `pip install matsimkit lxml zstandard` en el mismo
intérprete. Sin pyproj: QGIS ya trae PROJ y un segundo PROJ en el proceso
provoca `access violation`.

**Sin consola:** si el plugin ya está instalado pero falta `matsimkit`, QGIS
lo carga en modo reducido con el menú **&QGIS2MATSim → Instalar matsimkit…**
(la barra de mensajes avisa). También puedes abrir **Simulación → Configurar
herramientas…** y, en la sección «matsimkit (núcleo Python)», pulsar
**Instalar matsimkit**: ejecuta
`python -m pip install matsimkit lxml zstandard` con
el pip del Python de QGIS y muestra la salida en vivo. Al terminar hay que
**reiniciar QGIS** para que el plugin cargue completo.

## 4. El plugin

1. Abre QGIS → **Complementos → Administrar e instalar complementos →
   Instalar desde ZIP**.
2. Elige `qgis2matsim-0.9.3.zip` (viene en este paquete).
3. Activa el plugin si no se activa solo: aparece el menú **&MATSim** con 4 submenús (Datos, Análisis,
   Simulación, Edición), UN icono en la toolbar («Panel de Control
   MATSim», abre el dock de ejecución) y 3 algoritmos en la Caja de
   Herramientas de Procesos (proveedor «MATSim»).

## 5. Primer uso (flujo completo)

Todo con los escenarios de `examples/` (ver `examples/README.md`):

1. **Importar**: `&MATSim → Importar MATSim`, directorio
   `examples/demo_berlin`, GeoPackage de sesión nuevo, CRS `EPSG:25832`
   (se confirma solo desde el config). La red aparece sobre el basemap de
   Berlín al añadir OSM (XYZ Tiles → OpenStreetMap).
2. **Editar**: capa «MATSim links» → «Conmutar edición» → cambia
   `capacity` o `permlanes` en la tabla de atributos → «Registrar
   ediciones de red» (y prueba «Deshacer/Rehacer ediciones de red»).
3. **Exportar**: `&MATSim → Exportar MATSim` — el XML lleva solo los
   cambios registrados.
4. **Simular**: `&MATSim` → dock «Ejecución MATSim»: config `examples/demo_berlin/config.xml`,
   jar de MATSim (paso 2), clase principal `org.matsim.core.controler.Controler`
   (por defecto), salida nueva. Con equil, 10 iteraciones tardan segundos.
5. **Calibrar**: `&MATSim → Cargar Conteos` con
   `examples/demo_berlin/counts_ejemplo.xml` → tras la corrida, «Ver
   Calibración» (GEH contra el `output_links.csv` de la salida) y
   «Reporte de Calibración» (HTML). Los 5 conteos quedan con GEH < 5.
6. **Proyecto vacío**: repite con `examples/template_matsim` para empezar
   a crear tu propio escenario desde el lienzo.

### Importar una red desde OSM

`&MATSim → Importar red desde OSM…` convierte un `.osm`/`.osm.xml` en una red
MATSim con pt2matsim o netconvert. La casilla **«Importar la red convertida al
terminar»** viene **marcada por defecto** (la preferencia se guarda al pulsar
«Convertir»):

- **Marcada**: si la conversión acaba bien, la red se importa directamente al
  escenario (GeoPackage y capas), sin abrir el diálogo de importación. Si el
  GeoPackage destino ya existe o el escenario es grande (aviso de RAM), se
  abre el diálogo de importación precargado para que decidas.
- **Desmarcada**: siempre se abre el diálogo de importación con la carpeta y el
  CRS ya elegidos.

El grupo **«Descargar de OSM»** evita salir de QGIS cuando aún no tienes el
`.osm`: con OSMnx instalado (asistente → «Instalar OSMnx»; es opcional y
arrastra geopandas/shapely/networkx) eliges la fuente —**nombre de lugar**
(p. ej. «Rosario, Santa Fe, Argentina»), **extensión del mapa** (lo visible en
el lienzo, transformado a EPSG:4326) o **capa de polígono** (la unión de los
features seleccionados o, sin selección, la capa completa)— y pulsas
«Descargar y convertir». El `.osm.xml` se guarda en la carpeta de salida como
`osm_descargado_<nombre>.osm.xml` (con sufijo `-2`, `-3`… si ya existe) y, al
terminar, se lanza la misma conversión de «Convertir», incluida la
auto-importación de la casilla. El log muestra las fases (importar OSMnx,
descargar el grafo, guardar el XML) y los errores son accionables (sin
conexión, Overpass sin responder, área demasiado grande, polígono inválido,
OSMnx ausente). La descarga se puede cancelar con «Cancelar».

### pt2matsim: el JAR oficial con un clic

La vía pt2matsim necesita su `-shaded.jar`, pero ya no hace falta Maven ni
buscarlo a mano. En **Simulación → Configurar herramientas…**, sección
«pt2matsim», pulsa **«Descargar JAR oficial (26.12.1)»**: el asistente baja
el JAR de la versión fijada desde el repositorio oficial de MATSim
(<https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/>),
comprueba el sha1 publicado por el publisher y deja la ruta configurada (la
misma que usa «Importar red desde OSM…»). Si el archivo ya existe, avisa y
solo configura la ruta: para reemplazarlo, bórralo a mano. El progreso y los
errores aparecen en el log de la sección, y la descarga se cancela al cerrar
el asistente.

El JDK sigue siendo obligatorio (paso 1): el plugin solo descarga el JAR, no
Java.

## 6. Problemas frecuentes

| síntoma | causa y solución |
|---|---|
| «No se pudo importar matsimkit en el Python de QGIS» | matsimkit no está en el intérprete de QGIS: repite el paso 3 con el intérprete correcto (`python-qgis.bat` en Windows) |
| Import falla con «pyproj» | `pip install --only-binary=:all: pyproj` en el Python de QGIS |
| La corrida aborta: «unreachable links and nodes» | red con nodos sin salida/entrada por modo — la plantilla ya lo evita; no borres `l2` |
| La corrida aborta: «acttype "X" is not known» | añade `<parameterset type="activityParams">` de ese tipo al config (el template tiene el ejemplo de `h`/`w`) |
| Simulación muere de golpe (sin error Java) | probable OOM: sube la memoria JVM en la configuración del motor del dock |
| El conteo no aparece en el mapa | el link del conteo no existe en la red: revisa `loc_id` contra los ids de «MATSim links» |
