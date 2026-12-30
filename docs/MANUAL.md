# QGIS2MATSim — Manual breve

**Versión del plugin:** 0.11.20 · **Núcleo:** matsimkit 0.2.3
**Qué es:** plugin de QGIS para importar, validar, editar, exportar y simular escenarios MATSim, y para calibrar y analizar sus resultados sin salir de QGIS.

> El plugin (GPL-2.0-or-later) usa el núcleo Python `matsimkit` (MIT). MATSim, SUMO, pt2matsim y Eqasim son herramientas externas que se invocan por subproceso; no se distribuyen dentro del plugin.

*Capturas de este manual: QGIS 3.44.7 con el escenario de demostración incluido `demo_berlin`.*

---

## 1. Qué necesitás

### Obligatorio

| Componente | Versión | Para qué |
|---|---|---|
| **QGIS** | 3.28 o superior (probado en 3.40/3.44; compatible con QGIS 4) | Anfitrión del plugin |
| **Python de QGIS** | el que trae QGIS (3.10+ para matsimkit) | Ejecuta el plugin y el núcleo |
| **matsimkit** | 0.2.3 | Núcleo Python del plugin; **sin él el plugin no carga completo** |

### Para simular con MATSim

| Componente | Versión | Para qué |
|---|---|---|
| **Java** | 21 o superior (probado con 25) | Motor de simulación |
| **MATSim** | 2026.0 (release ZIP) | `matsim-2026.0.jar`, el motor que lanza el plugin |
| **Python de QGIS + `lxml` y `zstandard`** | opcional, recomendado | Lectura más rápida y escenarios `.gz`/`.bz2`/`.zst` |

### Opcionales (se instalan o configuran desde el asistente)

| Componente | Para qué |
|---|---|
| **pt2matsim** `-shaded.jar` 26.12.1 | Convertir un `.osm` en red MATSim (el asistente lo descarga) |
| **SUMO / netconvert** (`eclipse-sumo`) | Alternativa a pt2matsim para convertir OSM a red MATSim |
| **OSMnx** | Descargar la red directamente de OpenStreetMap por lugar, extensión del mapa o polígono |
| **shapely** | Cobertura de transporte público y generación de población |
| **matsimkit[assign]** (aequilibrae 2.0) | Asignación estática rápida en un entorno Python aparte |
| **SimWrapper** | Opcional para uso externo; el plugin ya abre la salida con su propio servidor local |
| **Eqasim + uv** | Lanzar un pipeline Eqasim externo (el plugin no genera población con Eqasim) |

> **Importante — no instales `pyproj` en el Python de QGIS.** QGIS ya trae su propio PROJ y el plugin lo usa directamente. Un `pyproj` adicional en el mismo proceso puede provocar `Windows fatal exception: access violation` al usar CRS. Si ya lo tenés instalado, desinstalalo del Python de QGIS.

---

## 2. Instalación

### 2.1 Instalar el plugin desde el ZIP

1. Conseguí el paquete `dist/qgis2matsim-0.11.20.zip` (o generalo con `python scripts/package_plugin.py`).
2. En QGIS abrí **Complementos → Administrar e instalar complementos → Instalar desde ZIP**.
3. Elegí el ZIP y confirmá la instalación.
4. Verificá que el plugin esté activado. Deberían aparecer:
   - el menú **&QGIS2MATSim** con los submenús **Datos**, **Análisis**, **Simulación** y **Edición**;
   - un único icono en la barra de herramientas: **Panel de Control MATSim**;
   - el proveedor **MATSim** en la Caja de Herramientas de Procesos, con los algoritmos *Importar escenario MATSim*, *Exportar escenario MATSim*, *Validar escenario MATSim* y *Comparar escenarios MATSim (A vs B)*.

### 2.2 Instalar `matsimkit` en el Python de QGIS

Sin `matsimkit`, QGIS muestra el plugin en **modo reducido**: solo aparece el menú **&QGIS2MATSim → Instalar matsimkit…**.

**Vía asistente (sin consola):**

1. Abrí **&QGIS2MATSim → Simulación → Configurar herramientas…** (o, en modo reducido, **Instalar matsimkit…**).
2. En la sección **matsimkit (núcleo Python)**, pulsá **Instalar matsimkit**. Se ejecuta el `pip` del Python de QGIS e instala `matsimkit lxml zstandard` (sin `pyproj`).
3. Al terminar, **reiniciá QGIS** para que el plugin cargue completo.

**Vía consola** (si el botón falla o no hay acceso a un índice pip con `matsimkit`):

```bash
# Windows (intérprete de QGIS; ajustá la versión de QGIS si hace falta)
& "C:\Program Files\QGIS 3.40.10\bin\python-qgis.bat" -m pip install matsimkit lxml zstandard

# Linux / macOS
python3 -m pip install matsimkit lxml zstandard
```

Si `matsimkit` no está disponible en tu índice pip, instalalo desde el repositorio (desde la raíz del repo, con el Python de QGIS):

```bash
python3 -m pip install .
```

Reiniciá QGIS después de instalar.

### 2.3 Java y MATSim (solo para ejecutar simulaciones)

1. Instalá **Java 21+** (por ejemplo, Temurin de <https://adoptium.net/>) y comprobá que `java -version` funciona.
2. Descargá el release de MATSim 2026.0:
   <https://repo.matsim.org/repository/matsim/org/matsim/matsim/2026.0/matsim-2026.0-release.zip>
3. Descomprimilo donde quieras (por ejemplo `C:\MATSIM\` o `~/MATSIM/`). El plugin solo necesita la ruta al JAR `matsim-2026.0.jar`.
4. En QGIS: **&QGIS2MATSim → Simulación → Configurar herramientas… → Motor MATSim → Abrir configuración del motor…**. Indicá:
   - **Ejecutable Java**: `java` o la ruta a `java.exe`;
   - **JAR del motor**: ruta a `matsim-2026.0.jar`;
   - **Clase runner**: por defecto `org.matsim.core.controler.Controler`;
   - **Memoria de la JVM**: por ejemplo 4–8 GB según el escenario.
   
   Usá **Comprobar** y **Verificar JAR** para validar la configuración.

### 2.4 Herramientas opcionales (asistente)

En **&QGIS2MATSim → Simulación → Configurar herramientas…**:

- **pt2matsim**: **Descargar JAR oficial (26.12.1)** baja el `-shaded.jar`, verifica el SHA-1 publicado y deja la ruta configurada. Java sigue siendo necesario.
- **netconvert (SUMO)**: **Instalar SUMO (netconvert)** instala `eclipse-sumo` con el pip de QGIS y guarda la ruta del binario (no requiere reiniciar).
- **Descarga de OSM (OSMnx)**: **Instalar OSMnx** (descarga grande; arrastra geopandas/shapely/networkx; reiniciar QGIS al terminar).
- **Eqasim**: carpeta del repositorio, comando editable (por defecto `uv run -m synpp config.yml`) y, si hace falta, ruta al ejecutable `uv`.
- **SimWrapper**: instalación opcional solo para uso externo por consola.

<figure>
  <img src="img/manual/07_configurar_herramientas.png" alt="Asistente Configurar herramientas" style="width:58%">
  <figcaption>Figura 1. Asistente «Configurar herramientas…»: estado de matsimkit, motor MATSim (Java, JAR, clase runner) y descarga del JAR de pt2matsim.</figcaption>
</figure>

---

## 3. Uso: flujo completo

El recorrido típico es **importar → validar → editar → exportar → simular → calibrar**. El plugin trabaja con un **GeoPackage de sesión** (`*.gpkg`) que contiene las capas `mk_*` y el *journal* de ediciones; los XML originales no se modifican.

### 3.1 Primeros pasos con el demo incluido

1. **&QGIS2MATSim → Datos → Cargar escenario de demostración…** (usa `demo_berlin`, incluido en el plugin). También podés importar manualmente `examples/demo_berlin` o `examples/template_matsim` del repositorio.
2. En **Importar MATSim** elegí el directorio del escenario, un **GeoPackage de sesión nuevo** y el **CRS** (para los ejemplos: `EPSG:25832`; puede leerse del `config.xml` y se confirma en el diálogo).
3. Pulsá importar. Se crean las capas de sesión:
   - `mk_nodes`, `mk_links`, `mk_facilities`, `mk_stops`, `mk_transit_*`;
   - `mk_persons`, `mk_plans`, `mk_activities`, `mk_legs`;
   - `mk_config_modules`, `mk_findings`, `mk_journal`, `mk_scenario_meta`.
4. Opcional: agregá un mapa base (**Navegador → XYZ Tiles → OpenStreetMap**) para ver la red sobre el mapa.

<figure>
  <img src="img/manual/01_menu_datos.png" alt="QGIS con el escenario demo importado y el menú Datos abierto" style="width:100%">
  <figcaption>Figura 2. Escenario demo importado: capas de sesión y red sobre OpenStreetMap, con el menú &amp;QGIS2MATSim → Datos desplegado.</figcaption>
</figure>

### 3.2 Importar tu propio escenario o empezar de cero

- **Escenario existente:** **Datos → Importar MATSim**. El directorio debe contener los XML de MATSim (`network.xml`, `population.xml`, `config.xml`, etc.). Se leen también `.gz`, `.bz2` y `.zst` (estos últimos requieren `zstandard`). Las poblaciones grandes se procesan en streaming para no agotar la RAM.
- **Proyecto nuevo editable:** **Datos → Nuevo Proyecto QGIS2MATSim…**. Pide nombre, carpeta y CRS; crea el GeoPackage, un `config.xml` base y `network.xml`/`plans.xml` vacíos y válidos, y deja las capas listas para dibujar. Elegí un **CRS proyectado en metros** si vas a dibujar o simular.
- **Reabrir sin reimportar:** al importar o crear un proyecto se guarda un `project.json` junto al GeoPackage. **Datos → Abrir proyecto…** reabre el proyecto con sus capas, CRS y estado del journal.
- **Proyecto persistente:** el export sigue siendo manual; el `project.json` permite reabrir y mover la carpeta del proyecto.

> **CRS:** sin CRS confirmado no se crean capas espaciales y el export queda bloqueado (regla CRS-001). Confirmá el CRS en el diálogo de importación o al crear el proyecto.

<figure>
  <img src="img/manual/02_importar.png" alt="Diálogo Importar MATSim" style="width:76%">
  <figcaption>Figura 3. Diálogo «Importar MATSim»: directorio del escenario, GeoPackage destino, CRS y límite opcional de personas.</figcaption>
</figure>

### 3.3 Importar una red desde OpenStreetMap

**Datos → Importar red desde OSM…**

1. Elegí el método de conversión: **pt2matsim** (necesita el JAR y Java) o **netconvert** de SUMO.
2. Si ya tenés un `.osm`/`.osm.xml`, indicá su ruta y una carpeta de salida. El CRS debe ser proyectado en metros.
3. Si no tenés el archivo, usá el grupo **Descargar de OSM** (requiere OSMnx): elegí la fuente —**nombre de lugar**, **extensión del mapa** o **capa de polígono**— y pulsá **Descargar y convertir**. Se guarda `osm_descargado_<nombre>.osm.xml` y se encadena la conversión.
4. La casilla **«Importar la red convertida al terminar»** viene marcada por defecto: si todo sale bien, la red se importa directamente al escenario (GeoPackage y capas). Si el GeoPackage destino ya existe o el escenario es grande, se abre el diálogo de importación precargado.

### 3.4 Editar la red y el transporte público

Las ediciones se registran en el **journal** del GeoPackage y se aplican al exportar. **No uses el guardado directo de QGIS** sobre las capas de sesión: el plugin avisa, pero esos cambios quedarían fuera del journal y no viajarían al XML.

**Edición de red y facilities** (menú **Edición**):

<figure>
  <img src="img/manual/03_tabla_atributos.png" alt="Tabla de atributos de MATSim links" style="width:100%">
  <figcaption>Figura 4. Tabla de atributos de «MATSim links»: `capacity`, `freespeed`, `length`, `permlanes` y `modes` se editan en la tabla y luego se registran con «Registrar ediciones de red».</figcaption>
</figure>

1. Activá la edición de QGIS en la capa `MATSim links` (o `MATSim nodes`, `MATSim facilities`).
2. Editá atributos en la tabla (por ejemplo `capacity`, `freespeed`, `length`, `permlanes`, `modes` en links; `link_id` en facilities) o dibujá/mové features. Al dibujar un link o nodo, el formulario precarga `id`, `x`/`y`, `length` y los nodos extremos cercanos.
3. Pulsá **Edición → Registrar ediciones de red** para confirmar y journalizar los cambios.
4. Herramientas adicionales:
   - **Dividir link en un punto**: parte un link existente en dos sobre un nodo nuevo (o reutiliza uno interior a ≤1 m).
   - **Mover nodo (clic en el mapa)**, **Crear vía bidireccional**, **Invertir sentido del link**, **Recablear link (extremo a otro nodo)**.
   - **Edición masiva de atributos…**: aplica una expresión QGIS a un campo de `mk_links`/`mk_nodes` en toda la capa o en la selección.
   - **Deshacer / Rehacer ediciones de red**: revierte o reaplica grupos del journal.
   - **Restaurar simbología de la red**: recupera el estilo previo a la calibración.
   - **Ajuste Rápido de Link**: edita capacidad, carriles, modos y velocidad de un link seleccionado, con su volumen observado/simulado y perfil horario; permite **Aplicar y Registrar en el journal (1 paso)**.
   - **Changesets (variantes)…**: guarda variantes de edición y compara escenarios A/B.
5. **Editor de Transporte Público** (**Edición → Editor de Transporte Público**): gestiona paradas (`mk_stops`), líneas, rutas sobre la red, perfiles de parada y bandas de salidas. El export crea `transitSchedule.xml` desde cero si el proyecto no tenía schedule, y actualiza in-place las rutas con autoría del editor (modo, `routeProfile`, paradas y salidas: altas, cambios y bajas). Las rutas importadas sin autoría del editor quedan intactas salvo altas de salidas ausentes.

### 3.5 Validar

**Análisis → Panel de validación MATSim** abre un dock con la tabla de hallazgos (regla, severidad, entidad, mensaje).

<figure>
  <img src="img/manual/04_validacion.png" alt="Panel de validación MATSim" style="width:74%">
  <figcaption>Figura 5. Panel de validación MATSim: resumen por severidad, tabla de findings y acciones «Cargar findings», «Revalidar» y «Exportar SARIF».</figcaption>
</figure>

- **Revalidar** ejecuta todas las reglas en segundo plano; **Cargar findings** relee los ya persistidos en `mk_findings`.
- Reglas incluidas: `NET-001..008`, `FAC-001..005`, `CFG-001..005`, `GEN-001..002`, `CRS-001..002`, `POP-001..007`, `PT-001..006`.
- Permite filtrar por severidad, **Exportar SARIF** 2.1.0 y crear/quitar **waivers** en `matsimkit.rules.json` (con justificación obligatoria).
- La validación es informativa: no bloquea export ni simulación, salvo la regla CRS-001 (CRS sin confirmar).

### 3.6 Exportar

**Datos → Exportar MATSim**:

1. Elegí el **GPKG de sesión**.
2. Elegí el **directorio de salida** (se crea si no existe).
3. Marcá los formatos a exportar (se leen del GPKG) y, si el directorio no está vacío, permití la sobrescritura.
4. Exportá. Se escriben los XML de MATSim y un `export.json` con el estado de cada archivo y del journal.

<figure>
  <img src="img/manual/05_exportar.png" alt="Diálogo Exportar MATSim" style="width:60%">
  <figcaption>Figura 6. Diálogo «Exportar MATSim»: GeoPackage de sesión, directorio de salida y formatos leídos del GPKG.</figcaption>
</figure>

Garantías del round-trip:

- **R0**: sin ediciones, el export reproduce bytes idénticos al original (salvo el enriquecimiento intencional de `config.xml`: agrega `activityParams` para las actividades de los planes y `countsScaleFactor` cuando es derivable).
- **R1**: con ediciones, MATSim parsea el resultado sin advertencias nuevas.
- **R2**: el diff canónico contiene solo los cambios registrados en el journal.

### 3.7 Simular con MATSim

1. Abrí **Panel de Control MATSim** (icono de la barra o **&QGIS2MATSim → Simulación → Ejecutar simulación MATSim**).
2. Indicá el `config.xml` del escenario exportado, un **directorio de salida** absoluto y si querés **Limpiar carpeta de salida** (marcado por defecto).
3. Configurá el **Motor** si aún no lo hiciste (Java, JAR, clase runner, memoria) y pulsá **Ejecutar**.
4. La ejecución corre en segundo plano con log en vivo y botón **Cancelar**. Al terminar se ofrecen los resultados y se cargan automáticamente (si existen) `output_network.xml`, `output_links.csv` y `output_trips.xml` como capas de QGIS.
5. **Abrir en SimWrapper** levanta un servidor HTTP local de solo lectura (puertos 8000–8048) y abre la salida en el navegador.
6. **Análisis → Cargar resultados de simulación…** permite volver a cargar resultados de una corrida anterior.

<figure>
  <img src="img/manual/06_ejecutar.png" alt="Panel de Control MATSim" style="width:56%">
  <figcaption>Figura 7. Panel de Control MATSim: `config.xml`, directorio de salida, limpieza de salida, muestra, motor configurado y log de Java.</figcaption>
</figure>

### 3.8 Conteos y calibración

1. **Análisis → Cargar Conteos**: acepta `counts.xml` v1/v2 de MATSim (horario, 1..24 h o 0..23) o CSV con columnas `link_id` y `volumen_observado` (delimitador coma, punto y coma o tabulador). Sitúa cada estación en el punto medio de su link y crea la capa **Conteos**.
2. Corré la simulación (o cargá sus resultados).
3. **Análisis → Ver Calibración**: calcula el **GEH** contra los volúmenes simulados (`output_links.csv`, `linkstats.txt` o eventos) y pinta los links: verde < 5, amarillo 5–10, rojo ≥ 10, gris sin dato. El campo **Escala del simulado** permite comparar corridas parciales (por ejemplo, 1 % → escala 100).
   - **Cobertura:** el GEH diario exige conteos de 24 h; con conteo parcial se compara hora a hora; un conteo parcial no anula a los completos.
4. **Análisis → Reporte de Calibración** genera un informe con tarjetas resumen, distribución de GEH, peores links, peor hora y tabla completa, en **HTML autocontenido** o **PDF**.
5. **Ajuste Rápido de Link** permite corregir parámetros del link y volver a probar; **Exportar Conteos** exporta la capa de conteos cargada.

### 3.9 Análisis adicional

- **Calcular Isócrona…**: accesibilidad por modo (`car`, `bike`, `walk`) desde un nodo origen y un corte en minutos (5–120); genera capa de puntos alcanzables y polígono convexo en memoria.
- **Cobertura de TP…**: población servida por línea y en agregado, mediante buffers de 400/500 m sobre un CRS proyectado y reparto proporcional por área (requiere `shapely`).
- **Asignación estática…**: asignación AoN / BPR+MSA / Frank-Wolfe / BFW sin correr MATSim, vía `aequilibrae` en un entorno Python con `matsimkit[assign]`. Carga la capa **Cargas estáticas** (`link`, `vol_car`). Limitación v1: las zonas son **ids numéricos de nodo** de la red y el propósito es trabajo.
- **Procesos (Caja de Herramientas)**: *Importar escenario MATSim*, *Exportar escenario MATSim*, *Validar escenario MATSim* y *Comparar escenarios MATSim (A vs B)*, reutilizables en modelos gráficos y ejecución por lotes.

### 3.10 Generar población (flujo propio)

**Datos → Generar población (flujo propio)…** genera un `population.xml.gz` con planes y un `population_report.txt` en la carpeta elegida.

- **Entradas:** capa de zonas (población, hogares, densidad o campo de atractor; campos detectados automáticamente con alias español/inglés), capa de edificios, y opcionalmente POIs/atractores, matriz OD, semilla y altura de edificios 3D-GloBFP (que se puede descargar con **Datos → Descargar alturas 3D-GloBFP…**).
- **Salida:** población ubicada en edificios reales, con viajes `home → work/education → home`; caminata si el destino está a menos de 2 km y modo paramétrico `car` en el resto. Soporta variables censales INDEC (prefijos `PERSONA_`/`HOGAR_`) cuando están presentes en la capa de zonas.
- El escenario **no se importa solo**: después usá **Importar MATSim** con la carpeta de salida.
- **Datos → Lanzar pipeline Eqasim (externo)…** es otra cosa: ejecuta el comando que configures en tu repositorio Eqasim y luego precarga la importación del resultado.

---

## 4. Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| El plugin solo muestra «Instalar matsimkit…» | `matsimkit` no está en el Python de QGIS. Instalalo (asistente o consola) y **reiniciá QGIS**. |
| «No se pudo importar matsimkit…» | Se instaló en otro intérprete. Usá el `python-qgis.bat` de Windows o el `python3` que usa QGIS. |
| `Windows fatal exception: access violation` al usar CRS | `pyproj` instalado en el Python de QGIS. Desinstalalo: QGIS ya aporta PROJ. |
| El export está bloqueado (CRS-001) | Confirmá el CRS del escenario en la importación o al crear el proyecto. |
| «unreachable links and nodes» al simular | Red con nodos sin entrada/salida para un modo. Usá links bidireccionales (la plantilla ya lo hace). |
| «acttype "X" is not known» | El export agrega `activityParams` para tipos de actividad de los planes; si usás un `config.xml` editado a mano, agregá el `<parameterset type="activityParams">` correspondiente. |
| La simulación muere sin error Java | Probable falta de memoria: subí la memoria de la JVM en **Motor → Configurar** o reducí la población/hilos. |
| El conteo no aparece en el mapa | El `link_id` del conteo no coincide con ningún link de la red. Revisá los ids en la capa «MATSim links». |
| Cambios editados no salen en el XML | Se guardó directo con QGIS en vez de **Registrar ediciones de red**, o la capa no estaba en edición. |
| Un cambio de red no se puede registrar | Revisá el mensaje: ids duplicados, extremos inexistentes o nodos dibujados sin registrar (registrá nodos antes que links). |
| `uv` no encontrado al lanzar Eqasim | Instalá `uv` en el PATH o configurá su ejecutable en **Configurar herramientas… → Eqasim**. |
| Falla la descarga del JAR de pt2matsim | Verificá conexión; el SHA-1 se comprueba al bajar. Borrá el archivo si querés reintentar el reemplazo. |

---

## 5. Limitaciones conocidas (resumen)

- **Sin soporte nativo de GTFS**: hay que convertir el feed o editar las paradas/rutas en el panel.
- **Generador de población propio**: cubre patrones básicos (`home → work/education → home`); sin datos finos ni matriz OD el sesgo modal puede ser alto; no reemplaza un modelo completo basado en actividades.
- **Asignación estática v1**: usa ids numéricos de nodo como zonas y propósito trabajo.
- **Rutas de transporte importadas**: si se editan en el panel, los `<attributes>` XML no representados en el GeoPackage se pierden; sin editar quedan intactas.
- **Export manual con `Scenario.export` sin GPKG** (solo CLI/API): no fusiona las tablas de transporte del GeoPackage.
- **Publicación**: el plugin aún no está publicado en `plugins.qgis.org` ni `matsimkit` necesariamente en PyPI; se distribuye como ZIP/source. El modo reducido y el asistente sirven para instalar el núcleo desde un índice accesible.

---

## 6. Referencias útiles

- Estado detallado y capacidades: `docs/ESTADO_PLUGIN.md`
- Instalación extendida y notas: `INSTALL.md`
- Escenarios de prueba: `examples/README.md` (`demo_berlin`, `template_matsim`)
- Código y empaquetado: `plugin/qgis2matsim/`, `src/matsimkit/`, `scripts/package_plugin.py`
- Repositorio: <https://github.com/cesarisidori/qgis2matsim>
