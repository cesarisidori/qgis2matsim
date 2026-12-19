# Auditoría del paquete qgis2matsim — Remediación post-auditoría (0.11.7)

**Fecha:** 2026-12-19 · **Versión:** 0.11.7 · **Commits de la remediación:** `7d660db` (Ola 1), `333d712` (Ola 2), `301002a` (Ola 3), `22a1bad` (release), `0ee1221` (fix de CI)
**Base auditada:** `c738fa9` (0.11.6). **Alcance:** las 3 olas del plan de remediación post-auditoría, con sus hallazgos corregidos tras cada revisión.
**Estado del árbol:** limpio; CI GitHub Actions en verde.

---

## 1. Resumen del trabajo

| Ola | Commit | Contenido | Hallazgos de la revisión interna → corregidos |
|---|---|---|---|
| 1 — Bloqueantes | `7d660db` | Lock OSR unificado; semilla degenerada factible (perfiles tipológicos); cancelación real en todas las etapas + staging/swap/rollback del tile; saneo SQL del script de datos; `os.umask(0)` eliminado | 2 bugs reales en `_unzip` (borrado de destino preexistente, backup perdido si la restauración falla) + ventana de cancelación del swap + test de producción (30/1e-4) para la zona 820843322 + bit ejecutable del script |
| 2 — Robustez | `333d712` | Validaciones defensivas (reproyección, radios, gravedad, CSV, clock, allocate); hardening de descarga/extracción GloBFP; persistencia/UI/atribución CC BY 4.0 + ODbL; qt_compat único; detach() público | Atribución Overture nunca se disparaba en GUI (`source="user"` siempre) y fallback atribuía de más; `urlsplit` ValueError crudo; índice inválido cacheado; `_standard_button` duplicado en eqasim_actions |
| 3 — Rendimiento/deuda | `301002a` | STRtree en atractores; lectura selectiva + bbox; lotes de anillos; áreas perezosas; chunks de 50k vértices; streaming de escritura; métricas cacheadas; `_rake` precalculado; progreso incremental; textnorm/crs consolidation; docs | bbox del escenario calculado solo de radios (edificios fuera del bbox perdían altura → cambiaba planes; corregido a radios ∪ edificios con tests de borde); cancelación durante el streaming dejaba el archivo escrito (corregido con `should_cancel` antes del `os.replace`); progreso incompleto en early-returns |
| Release | `22a1bad` | Bump 0.11.7 + changelog | — |

### Resultado clave del fix 1.2 (verificado con la corrida completa de Rosario, 1.970 radios)

| Métrica | Antes (0.11.6) | Después (0.11.7) |
|---|---|---|
| Zonas con PS-W012 (mejor esfuerzo) | muchas | **0 de 1.970** |
| Hogares | 503.575 (exactos) | 503.575 (exactos) |
| Personas | 1.450.231 | 1.322.792 |
| Persona-media | 2.88 | **2.63** (censo depto ≈ 2.65) |
| Actividades work / education | 844.803 / 207.110 | 635.290 / 432.550 |
| Tiempo del run | 9 min | **4 min** |
| Planes completos | 1.051.913 | 1.067.840 |

La infactibilidad matemática del IPU (todo hogar ≥2 miembros aportaba (1,1,1,1) en incidencia binaria) obligaba al mejor esfuerzo: ahora los perfiles homogéneos hacen alcanzables los marginales y el residual desaparece en TODAS las zonas.

## 2. Salida de los tests (corrida hoy, sobre 0.11.7)

```
$ python -m pytest -q tests plugin_tests
1630 passed, 175 skipped in 61.63s (0:01:01)
```
- Los 175 skipped exigen QGIS (`importorskip`).
- QGIS real (tema población/CRS/UI): **103 passed con QGIS 3.40.10 (PyQt5)** y **103 passed con QGIS 4.0.0 (PyQt6)**; corrida completa de plugin_tests: 1091 passed (3.40) / 1089 passed (4.0).
- **Fallo preexistente documentado, fuera de alcance del ciclo** (reproducido en HEAD limpio): `test_project_open.py` ×2 bajo QGIS 4.0 (`TypeError: int(Option)`, PyQt6) y `test_project_actions` bajo QGIS 3.40 en corrida completa (lock de GPKG en Windows; aislado pasa).
- CI GitHub Actions: `success`.

## 3. Decisiones de diseño (y su justificación)

1. **Lock único y no reentrante**: `OsrCrsBackend.lock = _OSR_LOCK` (objeto compartido, no copia). Se auditaron todos los caminos bajo el lock: ninguno re-adquiere (threading.Lock no es reentrante → deadlock potencial); `_ct_for`/`_srs` no toman el lock.
2. **Perfiles tipológicos en la semilla**: homogéneos (todo-yes/todo-no) + un mixto por dimensión de personas y tamaño, producto cartesiano bajo `MAX_SEED_COMBOS` (techo sobre el total real; o cabe completo o ValueError — sin poda que elimine perfiles). Determinismo `rng=None` con desfasaje por (dim, hogar); idempotencia de `matches` intacta; `integerize`/`_fit_zone`/`_rake` NO tocados → conservación exacta de hogares.
3. **Cancelación con garantía "cancelación ⇒ sin salida"**: `_check_cancelled` entre todas las etapas; `should_cancel` opcional (None = bit a bit el histórico, sin tocar la secuencia RNG) en reproyección (cada 1000 registros), lectura GloBFP (antes de leer el SHP; la lectura es monolítica, documentado), asignación de destinos (por hogar) y `write_population` (inmediatamente antes del `os.replace`). El chequeo post-escritura se ELIMINÓ: lanzar cancelación con el archivo ya escrito rompería la garantía.
4. **Staging/swap/rollback del tile**: extracción a staging temporal con límites zip-bomb validados por METADATOS (2 GiB / 500 archivos, sin descomprimir), solo extensiones shapefile, swap con backup; el backup se conserva si la restauración falla; `run()` no borra un destino preexistente. Ventana residual documentada: cancelación tras el swap/replace completado = éxito.
5. **Atribución de licencias**: CC BY 4.0 (3D-GloBFP) con alturas del tile; Overture ODbL SOLO con `source="overture"` (campo de la capa con allowlist; default "user"). Sin fuente conocida NO se atribuye (el fallback anterior atribuía de más).
6. **bbox de GloBFP = radios ∪ edificios**: con bbox solo de radios, un edificio fuera del bbox (o que cruza el borde) perdía altura del tile → cambiaba aptitud/planes. Equivalencia bit a bit contra `bbox=None` testeada en el borde.
7. **Streaming con equivalencia exacta**: `iter_assign_destinations` → `write_population(iterable)`: orden `sorted(places)` y secuencia RNG exactas; el test compara el XML gzip **byte a byte** y el reporte contra el camino de lista. R0/R1/R2 intactos.
8. **STRtree determinista**: el query del árbol devuelve en orden de índice interno → los candidatos se ordenan por `zone_id` antes de evaluar (desempate igual al escaneo lineal); verificación exacta posterior; fallback lineal silencioso. Salida idéntica (weights/notes/stats).
9. **Caché de métricas por edificio** (`WeakKeyDictionary`): cachea SOLO (área, apto) de la regla base; las exclusiones POI se aplican después y NUNCA se cachean (aptitud stale si cambian los POIs). Un solo worker hoy; pipelines concurrentes exigirían lock o caché por llamada (documentado).
10. **Chunks de 50k vértices** en la reproyección: mismos valores (WKB bit a bit), `ring_spans` para reensamblar; 45 llamadas C++ → 2 en el test de 54.045 vértices.
11. **Consolidación de helpers**: `matsimkit.textnorm` (fuente única NFKD), `is_geographic_crs`/`_host_osr` en `matsimkit.crs` con re-export, `plausible_wgs84` (bordes inclusivos, NaN⇒False) en lugar de `_coords_look_geographic`; `allocate_with_heights` deprecada en docstring (salta `classify_buildings`), sin cambio de comportamiento.
12. **Hallazgos diferidos** (baja prioridad, decisión del propietario): 1.8, 2.5, 3.4–3.6, 4.1–4.3, 5.2, 6.1–6.2 → `BACKLOG.md`.

### Limitaciones conocidas (documentadas)
- En zonas con muy pocos hogares reales, `integerize` global cuantiza y puede ocultar perfiles (por eso los fixtures escalan ×10 las variables INDEC; documentado).
- `allocate_with_heights` sigue existiendo pero está deprecada (no la usa el flujo).
- Ventana residual de cancelación tras swap/replace completado = éxito (no eliminable sin transacción real).
- Fallos preexistentes fuera de alcance (ver §2).

## 4. Diff completo de cada ola

### 4.1 Ola 1 — `7d660db`

```diff
commit 7d660db7bbc00f42fd7fd6eabf8bc8be31e63754
Author: cesarisidori <cesarisidori@gmail.com>
Date:   Sat Dec 19 02:05:13 2026 -0300

    Ola 1 remediación: lock OSR unificado, semilla factible, cancelación real y saneo SQL
    
    1.1 [crítico]: OsrCrsBackend.lock = _OSR_LOCK (un solo lock para transform/
      transform_points/epsg_of/to_wkt y _host_osr de osm_import; sin deadlock:
      ningún camino re-adquiere el lock dentro del lock).
    1.2 [alto]: degenerate_seed con perfiles tipológicos (homogéneos + mixtos
      por dim de personas y tamaño): la incidencia binaria deja de forzar
      residual mínimo = count(hh_size >= 2); zona real 820843322 converge con
      los defaults de producción (residual ~0.009, sin PS-W012). Corrida
      Rosario tras el fix: PS-W012 = 0 en 1.970 zonas, hogares 503.575
      exactos, personas 1.322.792 (media 2.63 vs censo ~2.65), run 38 min →
      4 min. Techo MAX_SEED_COMBOS sobre el total real (o cabe o ValueError).
    1.3 [alto]: _check_cancelled entre TODAS las etapas de run_pipeline (incl.
      entre seed y síntesis y justo antes de write_population); should_cancel
      opcional en reproject_globfp_records (cada 1000 registros), en
      prepare_globfp_records (antes de leer el SHP; lectura monolítica
      documentada) y en assign_destinations (por hogar; secuencia de RNG
      intacta con None). GlobfpDownloadTask._unzip: extracción a staging con
      chequeo por miembro, cancelación antes del swap no lo comitea, rollback
      con backup conservado si la restauración falla, y run() ya no borra un
      tile preexistente ante fallos (3 bugs de la auditoría corregidos).
    1.4 [alto]: validate_dept (^[0-9]*$), validate/parse_bbox (4 floats finitos
      WGS84 con orden), sql_literal ('' escape) en TODAS las interpolaciones
      SQL de ogr2ogr/duckdb, --overture-release configurable, textos corregidos.
    1.5 [medio]: os.umask(0)/os.chmod eliminados de write_population (sin tocar
      la máscara global del proceso; mkstemp+os.replace intactos).
    
    Tests: +39 (lock e identidad, concurrencia, convergencia 820843322 en
    producción, determinismo/cap de la semilla, cancelación end-to-end y _unzip
    rollback, validaciones CLI y escape SQL, gz sin umask). Ajuste justificado:
    2 tests de pipeline escalan ×10 las variables INDEC (cuantización del
    integerize global con 6 hogares/zona ocultaba work/education).
    Suite: 1585 passed, 175 skipped, 0 failed (+50 GUI del tema en QGIS
    3.40.10/4.0.0).

diff --git a/plugin/qgis2matsim/crs_backend.py b/plugin/qgis2matsim/crs_backend.py
index 62fe9b2..bfb62ce 100644
--- a/plugin/qgis2matsim/crs_backend.py
+++ b/plugin/qgis2matsim/crs_backend.py
@@ -52,8 +52,10 @@ class OsrCrsBackend:
     #: Lock que serializa TODAS las llamadas osr del proceso: el backend
     #: (transform/to_wkt/epsg_of) y las ayudas osr del núcleo
     #: (``osm_import._host_osr``) comparten ESTE lock — osr no es thread-safe
-    #: y las llamadas cruzan hilos (GUI ↔ QgsTask).
-    lock = threading.Lock()
+    #: y las llamadas cruzan hilos (GUI ↔ QgsTask). Es EXACTAMENTE el mismo
+    #: objeto que ``_OSR_LOCK`` (no una copia): así las transformaciones del
+    #: backend y las consultas osr del núcleo se excluyen mutuamente.
+    lock = _OSR_LOCK
 
     def __init__(self) -> None:
         # Import perezoso: sin osgeo (CLI, tests puros) la clase no debe
diff --git a/plugin/qgis2matsim/population_actions.py b/plugin/qgis2matsim/population_actions.py
index 34441e7..666738f 100644
--- a/plugin/qgis2matsim/population_actions.py
+++ b/plugin/qgis2matsim/population_actions.py
@@ -14,11 +14,13 @@ Dos acciones en el submenú «Datos» (patrón `eqasim_actions.py`):
 2. «Descargar alturas 3D-GloBFP…»: dado un bbox (validado ANTES de tocar la
    red), baja el índice de figshare con caché en disco (TTL 24 h), elige el
    tile con mayor solapamiento (`globfp_tile_for_bbox`, puro), baja el ZIP
-   con `urllib` en el worker y lo descomprime con `zipfile` en una
-   SUBCARPETA nueva (el ZIP se elimina tras extraer; `extractall` de la
-   stdlib neutraliza miembros con `../`). La cancelación del worker termina
-   en `_cancelled()` (nunca en un error crítico del log) y borra el ZIP
-   parcial. Devuelve la ruta del SHP para usarlo como fuente de alturas.
+   con `urllib` en el worker y lo descomprime con `zipfile` en una carpeta
+   TEMPORAL hermana que luego intercambia (swap con backup) por la definitiva
+   (el ZIP se elimina tras extraer; `ZipFile.extract` de la stdlib neutraliza
+   miembros con `../` y una cancelación descarta el temporal sin tocar el
+   tile previo). La cancelación del worker termina en `_cancelled()` (nunca
+   en un error crítico del log) y borra el ZIP parcial. Devuelve la ruta del
+   SHP para usarlo como fuente de alturas.
    El JOIN de alturas queda diferido (H2b, decisión D-2): la selección del
    campo de altura del tile ya funciona hoy vía height/floors field.
 
@@ -32,6 +34,7 @@ from __future__ import annotations
 import math
 import os
 import shutil
+import tempfile
 import zipfile
 
 from qgis.core import (Qgis, QgsCoordinateReferenceSystem,
@@ -1255,6 +1258,8 @@ class GlobfpDownloadTask(QgsTask):
                 return self._cancelled(zip_path)
             self.setProgress(92)
             self.shp_paths = self._unzip(zip_path, extract_dir)
+            if not self.shp_paths:
+                return self._cancelled(zip_path)
             # el ZIP se elimina tras extraer: solo queda el SHP/DBF/SHX
             try:
                 os.remove(zip_path)
@@ -1267,14 +1272,14 @@ class GlobfpDownloadTask(QgsTask):
             self.error_msg = f"{type(exc).__name__}: {exc}"
             QgsMessageLog.logMessage(
                 f"Descarga 3D-GloBFP falló: {exc}", LOG_TAG, Qgis.Critical)
-            # limpieza de restos parciales del fallo
+            # limpieza de restos parciales del fallo: solo artefactos
+            # propios (ZIP); el staging y el rollback de extract_dir los
+            # gestiona `_unzip` sin destruir un tile preexistente.
             if zip_path and os.path.exists(zip_path):
                 try:
                     os.remove(zip_path)
                 except OSError:
                     pass
-            if extract_dir and os.path.isdir(extract_dir):
-                shutil.rmtree(extract_dir, ignore_errors=True)
             return False
 
     def _last_shp_path(self) -> str:
@@ -1325,25 +1330,95 @@ class GlobfpDownloadTask(QgsTask):
         return True
 
     def _unzip(self, zip_path, extract_dir):
-        """Extrae a SUBCARPETA nueva y devuelve los .shp de ELLA.
-
-        `ZipFile.extractall` (stdlib) neutraliza rutas absolutas y
-        componentes ``..`` de los miembros; el glob se acota al directorio
-        de extracción, nunca al target.
+        """Extrae a carpeta TEMPORAL y hace swap con backup a `extract_dir`.
+
+        Consulta `isCanceled()` por miembro, una vez terminada la extracción
+        y UNA vez más inmediatamente antes de iniciar el swap: una
+        cancelación hasta ese punto limpia el temporal (patrón
+        `_cancelled(extract_dir=...)`) y deja `extract_dir` intacto (devuelve
+        ``[]``; `run` lo traduce a `_cancelled()`). Los miembros se extraen
+        con `ZipFile.extract` (stdlib), que neutraliza rutas absolutas y
+        componentes ``..``; el temporal vive en el mismo directorio padre
+        para que el swap final sea un rename.
+
+        Rollback: si el destino existía se mueve a un backup; si el swap
+        falla se intenta restaurar el backup y, si el rename de restauración
+        falla, se copia el backup de vuelta y se CONSERVA el backup (nunca se
+        borra el único respaldo del tile anterior). El backup se elimina solo
+        si el swap se completó o la restauración fue exitosa.
+
+        Ventana residual: una cancelación posterior a que el swap se haya
+        completado se considera éxito (no hay transacción atómica de dos
+        renombres en el sistema de archivos); el tile nuevo queda en su
+        lugar.
         """
-        os.makedirs(extract_dir, exist_ok=True)
-        with zipfile.ZipFile(zip_path) as archive:
-            archive.extractall(extract_dir)
-        out = [
-            os.path.join(extract_dir, name)
-            for name in sorted(os.listdir(extract_dir))
-            if name.lower().endswith(".shp")
-        ]
-        if not out:
-            raise PopulationError(
-                "El ZIP del tile no contiene un .shp: revisá el contenido "
-                f"en '{extract_dir}'.")
-        return out
+        parent = os.path.dirname(os.path.abspath(extract_dir)) or "."
+        os.makedirs(parent, exist_ok=True)
+        staging = tempfile.mkdtemp(
+            prefix="." + os.path.basename(os.path.normpath(extract_dir)) + ".",
+            dir=parent)
+        try:
+            with zipfile.ZipFile(zip_path) as archive:
+                for member in archive.infolist():
+                    if self.isCanceled():
+                        self._cancelled(extract_dir=staging)
+                        return []
+                    archive.extract(member, staging)
+            if self.isCanceled():
+                self._cancelled(extract_dir=staging)
+                return []
+            out = [
+                os.path.join(staging, name)
+                for name in sorted(os.listdir(staging))
+                if name.lower().endswith(".shp")
+            ]
+            if not out:
+                raise PopulationError(
+                    "El ZIP del tile no contiene un .shp: revisá el contenido "
+                    f"en '{extract_dir}'.")
+            if self.isCanceled():  # ventana entre validación y swap
+                self._cancelled(extract_dir=staging)
+                return []
+            backup = None
+            swapped = False
+            try:
+                if os.path.exists(extract_dir):
+                    backup = staging + ".old"
+                    os.replace(extract_dir, backup)
+                try:
+                    os.replace(staging, extract_dir)
+                    swapped = True
+                except OSError:
+                    if backup is not None and os.path.exists(backup):
+                        try:
+                            os.replace(backup, extract_dir)
+                        except OSError:
+                            # Restauración por rename falló: copiar el tile
+                            # anterior de vuelta y conservar el backup.
+                            try:
+                                shutil.copytree(
+                                    backup, extract_dir, dirs_exist_ok=True)
+                            except OSError:
+                                pass
+                    raise
+            finally:
+                if swapped and backup is not None \
+                        and os.path.exists(backup):
+                    if os.path.isdir(backup):
+                        shutil.rmtree(backup, ignore_errors=True)
+                    else:
+                        try:
+                            os.remove(backup)
+                        except OSError:
+                            pass
+            return [
+                os.path.join(extract_dir, os.path.basename(path))
+                for path in out
+            ]
+        except Exception:
+            if os.path.isdir(staging):
+                shutil.rmtree(staging, ignore_errors=True)
+            raise
 
 
 class GlobfpDialog(QDialog):
diff --git a/plugin/qgis2matsim/population_logic.py b/plugin/qgis2matsim/population_logic.py
index 21df704..80a32f1 100644
--- a/plugin/qgis2matsim/population_logic.py
+++ b/plugin/qgis2matsim/population_logic.py
@@ -99,6 +99,7 @@ from matsimkit.building_localization import (
     classify_buildings,
 )
 from matsimkit.activity_assignment import (
+    ActivityAssignmentCancelled,
     PersonDraft,
     aggregate_attractor_weights_with_report,
     assign_destinations,
@@ -1413,7 +1414,8 @@ def _xform_rings_bulk(rings, backend, src, dst, bulk):
     return out
 
 
-def reproject_globfp_records(records, src_crs, dst_crs) -> list[GlobfpRecord]:
+def reproject_globfp_records(records, src_crs, dst_crs,
+                             should_cancel=None) -> list[GlobfpRecord]:
     """`GlobfpRecord`s NUEVOS con `polygon` llevada de src_crs a dst_crs.
 
     Puro (worker): cada vértice pasa por el backend de `matsimkit.crs`
@@ -1432,9 +1434,17 @@ def reproject_globfp_records(records, src_crs, dst_crs) -> list[GlobfpRecord]:
     se transforman en UN lote; si no lo expone se cae al camino por vértice
     de `_xform_ring`. En ambos casos las geometrías de salida tienen el mismo
     orden y los mismos valores float.
+
+    ``should_cancel``: callable opcional (``() -> bool``) consultado al
+    inicio y cada 1000 registros; si devuelve True se levanta
+    `PopulationError(POPULATION_CANCELLED_MSG)` sin devolver resultados
+    parciales. Con ``None`` el comportamiento es idéntico al histórico y no
+    se consulta nada.
     """
     src = str(src_crs or "").strip()
     dst = str(dst_crs or "").strip()
+    if should_cancel is not None and should_cancel():
+        raise PopulationError(POPULATION_CANCELLED_MSG)
     if not records or src == dst:
         return list(records)
     sp = _shapely_or_raise()
@@ -1444,7 +1454,10 @@ def reproject_globfp_records(records, src_crs, dst_crs) -> list[GlobfpRecord]:
         bulk = getattr(backend, "transform_points", None)
         if not callable(bulk):
             bulk = None
-        for rec in records:
+        for index, rec in enumerate(records):
+            if (index and index % 1000 == 0 and should_cancel is not None
+                    and should_cancel()):
+                raise PopulationError(POPULATION_CANCELLED_MSG)
             poly = rec.polygon
             if poly is None or poly.is_empty:
                 out.append(rec)
@@ -1504,7 +1517,7 @@ def reproject_globfp_records(records, src_crs, dst_crs) -> list[GlobfpRecord]:
     return out
 
 
-def prepare_globfp_records(inputs, notes):
+def prepare_globfp_records(inputs, notes, should_cancel=None):
     """Lee + reproyecta el tile de `inputs.globfp_shp` al CRS de los
     edificios. Devuelve los `GlobfpRecord` listos para `apply_heights`
     o ``None`` si no aplica.
@@ -1513,6 +1526,12 @@ def prepare_globfp_records(inputs, notes):
     omite en lugar de forzar joins en un CRS equivocado. (En la práctica el
     gate CRS-001 de `run_pipeline` ya rechaza el CRS geográfico; el chequeo
     queda para el helper puro y para `validate_population_inputs`.)
+
+    ``should_cancel`` se consulta antes de leer el shapefile y se pasa a
+    `reproject_globfp_records` (chequeo periódico durante la reproyección);
+    con ``None`` no cambia nada. La lectura del shapefile en sí
+    (`read_globfp_shapefile`) es monolítica y no interrumpible: no hay
+    chequeos dentro de ella.
     """
     notes = notes if notes is not None else []
     if not str(inputs.globfp_shp or "").strip():
@@ -1525,12 +1544,17 @@ def prepare_globfp_records(inputs, notes):
             "metros. Reprojectá el escenario a un CRS proyectado y "
             "regenerá los insumos con el tile.")
         return None
+    if should_cancel is not None and should_cancel():
+        raise PopulationError(POPULATION_CANCELLED_MSG)
     shp_path = resolve_globfp_shp(inputs.globfp_shp)
     read_notes: list[str] = []
+    # lectura monolítica (no interrumpible); el chequeo previo evita
+    # empezar la lectura si la tarea ya fue cancelada.
     records = read_globfp_shapefile(shp_path, height_field="height",
                                     notes=read_notes)
     notes.extend(read_notes)
-    return reproject_globfp_records(records, "EPSG:4326", crs)
+    return reproject_globfp_records(
+        records, "EPSG:4326", crs, should_cancel=should_cancel)
 
 
 def _coords_look_geographic(coords) -> bool:
@@ -1578,6 +1602,16 @@ def _crs_gate(inputs, radios, buildings):
 POPULATION_CANCELLED_MSG = "Generación de población cancelada."
 
 
+def _cancel_checker(task):
+    """Callable ``() -> bool`` para `should_cancel`, o ``None`` sin task."""
+    if task is None:
+        return None
+    is_cancelled = getattr(task, "isCanceled", None)
+    if not callable(is_cancelled):
+        return None
+    return lambda: bool(is_cancelled())
+
+
 def _check_cancelled(task) -> None:
     """Aborta el pipeline si el `QgsTask` fue cancelado (hito de etapa).
 
@@ -1585,10 +1619,8 @@ def _check_cancelled(task) -> None:
     (`write_population` es la última etapa). Headless (``task=None``) es
     no-op.
     """
-    if task is None:
-        return
-    is_cancelled = getattr(task, "isCanceled", None)
-    if callable(is_cancelled) and is_cancelled():
+    checker = _cancel_checker(task)
+    if checker is not None and checker():
         raise PopulationError(POPULATION_CANCELLED_MSG)
 
 
@@ -1616,6 +1648,7 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     if rng_seed is None:
         rng_seed = inputs.seed
     rng = random.Random(rng_seed) if rng_seed is not None else None
+    should_cancel = _cancel_checker(task)
 
     def progress(pct, text=""):
         if task is not None:
@@ -1628,6 +1661,7 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     buildings = _buildings_from_dicts(inputs.buildings)
     pois = _pois_from_dicts(inputs.pois) if inputs.pois else None
     _crs_gate(inputs, radios, buildings)
+    _check_cancelled(task)
 
     # H2b: alturas 3D-GloBFP ANTES de la aptitud (leer el tile +
     # reproyectarlo es puro: worker). Un footprint >500 m² cuya ÚNICA altura
@@ -1635,13 +1669,16 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     # solo si floors >= 3) y las reglas POI ven los pisos correctos:
     # apply_heights sobre TODOS los edificios, luego classify.
     globfp_notes: list[str] = []
-    records = prepare_globfp_records(inputs, globfp_notes)
+    _check_cancelled(task)
+    records = prepare_globfp_records(
+        inputs, globfp_notes, should_cancel=should_cancel)
     _check_cancelled(task)
     if records is not None:
         enriched, heights_report = apply_heights(
             buildings, records=records)
     else:
         enriched, heights_report = buildings, None
+    _check_cancelled(task)
 
     progress(5, "clasificando edificios")
     apt = classify_buildings(enriched, pois)
@@ -1654,6 +1691,7 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         f.name: getattr(result.report, f.name)
         for f in dc_fields(result.report)
     }
+    _check_cancelled(task)
 
     # ---- H4: composición -------------------------------------------------
     progress(25, "sintetizando hogares (IPU)")
@@ -1670,29 +1708,37 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     control_notes: list[str] = []
     zones = build_control_zones(radios, spec_resolved, notes=control_notes)
     ipu_report: list[str] = []
+    _check_cancelled(task)
     seed = degenerate_seed(zones, dims, rng=rng)
+    _check_cancelled(task)
     synthetic = synthesize_population(
         zones, seed, dims, rng=rng, report=ipu_report)
+    _check_cancelled(task)
     tmp_dir = tempfile.mkdtemp(prefix="qgis2matsim_pop_")
     try:
         hh_csv, p_csv = write_canonical_csvs(
             synthetic, [m for sh in synthetic for m in sh.members], tmp_dir)
         # ---- puente + ubicación de hogares --------------------------------
+        _check_cancelled(task)
         progress(40, "ubicando hogares en edificios")
         households: dict[str, list[PersonDraft]] = drafts_from_households(
             load_households_csv(hh_csv, p_csv))
     finally:
         # el CSV canónico es transitorio: leído (o fallido), se borra
         shutil.rmtree(tmp_dir, ignore_errors=True)
+    _check_cancelled(task)
     hh_by_zone: dict[str, list[str]] = {}
     persons_total = 0
     for sh in synthetic:
         hh_by_zone.setdefault(sh.zone_id, []).append(sh.hh_id)
         persons_total += len(sh.members)
+    _check_cancelled(task)
     places = allocate_households(result, hh_by_zone, rng=rng)
+    _check_cancelled(task)
 
     # ---- H3: actividades ---------------------------------------------------
     progress(60, "asignando destinos")
+    _check_cancelled(task)
     od = None
     warnings: list[str] = list(indec_notes) + list(control_notes)
     if str(inputs.od_csv or "").strip():
@@ -1706,9 +1752,11 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     attractor_report = None
     if inputs.attractor_features:
         zones_polygons = {r.zone_id: r.polygon for r in radios}
+        _check_cancelled(task)
         weights, attractor_notes, attractor_stats = (
             aggregate_attractor_weights_with_report(
                 inputs.attractor_features, zones_polygons))
+        _check_cancelled(task)
         # La capa de atractores PISA al campo por zona `attractor_field`
         # donde ambos existen; las zonas sin features conservan el fallback
         # (campo por zona o población del radio).
@@ -1718,16 +1766,24 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     else:
         attractors = base_attractors
     zone_points = representative_points(radios)
-    plans: list[PersonPlan] = assign_destinations(
-        places, households, od=od, attractors=attractors,
-        zone_points=zone_points, rng=rng, typicals=None)
+    _check_cancelled(task)
+    try:
+        plans: list[PersonPlan] = assign_destinations(
+            places, households, od=od, attractors=attractors,
+            zone_points=zone_points, rng=rng, typicals=None,
+            should_cancel=should_cancel)
+    except ActivityAssignmentCancelled as exc:
+        raise PopulationError(POPULATION_CANCELLED_MSG) from exc
+    _check_cancelled(task)
 
     # ---- H1: escritura -----------------------------------------------------
     progress(85, "escribiendo population.xml.gz")
+    _check_cancelled(task)
     out_dir = str(inputs.out_dir or "").strip()
     if not out_dir:
         raise PopulationError(
             "Falta la carpeta de salida del population.xml.gz.")
+    _check_cancelled(task)
     path = write_population(
         os.path.join(out_dir, "population.xml"), plans,
         crs=str(inputs.crs), compression="gz")
diff --git a/plugin_tests/test_crs_backend.py b/plugin_tests/test_crs_backend.py
index 1ca0dce..3d8cbec 100644
--- a/plugin_tests/test_crs_backend.py
+++ b/plugin_tests/test_crs_backend.py
@@ -8,6 +8,7 @@ del backend en ``matsimkit.crs`` (el warm-up deja de importar pyproj).
 """
 
 import sys
+import threading
 from pathlib import Path
 
 import pytest
@@ -15,6 +16,7 @@ import pytest
 pytest.importorskip("osgeo.osr", reason="requiere osgeo/osr (QGIS)")
 
 from matsimkit import crs as crs_mod  # noqa: E402
+from qgis2matsim import crs_backend  # noqa: E402
 from qgis2matsim.crs_backend import (  # noqa: E402
     OsrCrsBackend,
     register_qgis_crs_backend,
@@ -145,6 +147,64 @@ def test_crs_invalido_es_un_error_claro(backend):
         backend.transform(0.0, 0.0, "ESPG:32720", "EPSG:4326")
 
 
+def test_lock_de_osr_backend_es_el_mismo_objeto_que_osr_lock():
+    """OsrCrsBackend.lock y transform* comparten el MISMO lock del proceso."""
+    assert OsrCrsBackend.lock is crs_backend._OSR_LOCK
+    assert OsrCrsBackend().lock is crs_backend._OSR_LOCK
+
+
+def test_concurrencia_transform_points_y_is_geographic_crs(backend):
+    """Dos hilos (transform_points + is_geographic_crs) usan un único lock.
+
+    `is_geographic_crs` con un WKT (no atajo por EPSG) consulta osr a través
+    de `_host_osr()`; el backend registrado debe exponer el mismo lock que
+    serializa las transformaciones, sin errores bajo concurrencia.
+    """
+    from matsimkit import osm_import
+
+    crs_mod.set_backend(backend)
+    osr, lock = osm_import._host_osr()
+    assert osr is not None
+    assert lock is crs_backend._OSR_LOCK
+    wkt = backend.to_wkt("EPSG:32720")
+    errors = []
+    barrier = threading.Barrier(2)
+
+    def worker_transform():
+        try:
+            barrier.wait(timeout=5)
+            for _ in range(30):
+                out = backend.transform_points(
+                    "EPSG:32720", "EPSG:4326", [ROSARIO_UTM] * 4)
+                assert len(out) == 4
+                lon, lat = out[0]
+                assert lon == pytest.approx(
+                    ROSARIO_WGS84[0], abs=TOLERANCE)
+                assert lat == pytest.approx(
+                    ROSARIO_WGS84[1], abs=TOLERANCE)
+        except Exception as exc:  # noqa: BLE001
+            errors.append(exc)
+
+    def worker_geo():
+        try:
+            barrier.wait(timeout=5)
+            for _ in range(30):
+                assert osm_import.is_geographic_crs(wkt) is False
+        except Exception as exc:  # noqa: BLE001
+            errors.append(exc)
+
+    threads = [
+        threading.Thread(target=worker_transform),
+        threading.Thread(target=worker_geo),
+    ]
+    for thread in threads:
+        thread.start()
+    for thread in threads:
+        thread.join(timeout=30)
+    assert not any(thread.is_alive() for thread in threads)
+    assert errors == []
+
+
 def test_register_instala_osr_en_matsimkit():
     assert register_qgis_crs_backend() == ""
     assert crs_mod.get_backend().name == "osr"
diff --git a/plugin_tests/test_population_actions.py b/plugin_tests/test_population_actions.py
index d7ab7fb..de72ccb 100644
--- a/plugin_tests/test_population_actions.py
+++ b/plugin_tests/test_population_actions.py
@@ -1015,6 +1015,147 @@ def test_globfp_download_task_cancellation(qgis_app, tmp_path, monkeypatch):
     assert task.error_msg == "Descarga cancelada."
     assert not os.path.exists(os.path.join(str(tmp_path), "globfp_373.zip"))
 
+def _small_zip(path, names=("a.shp", "b.shp", "c.shp")):
+    import zipfile as zf
+
+    with zf.ZipFile(path, "w") as archive:
+        for name in names:
+            archive.writestr(name, name.encode("utf-8"))
+    return str(path)
+
+
+def test_globfp_unzip_cancelado_a_mitad_limpia_temporal_y_conserva_destino(
+        qgis_app, tmp_path):
+    zip_path = _small_zip(tmp_path / "tile.zip")
+    target = tmp_path / "tile_373"
+    target.mkdir()
+    (target / "previo.shp").write_bytes(b"previo")
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    calls = {"n": 0}
+
+    def is_canceled():
+        calls["n"] += 1
+        return calls["n"] >= 2  # cancela en el segundo miembro
+
+    task.isCanceled = is_canceled
+    assert task._unzip(zip_path, str(target)) == []
+    assert task.error_msg == "Descarga cancelada."
+    assert (target / "previo.shp").read_bytes() == b"previo"
+    assert not any(p.name.startswith(".tile_373.")
+                   for p in tmp_path.iterdir())
+
+
+def test_globfp_unzip_swap_reemplaza_carpeta_destino(qgis_app, tmp_path):
+    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp", "nuevo.dbf"))
+    target = tmp_path / "tile_373"
+    target.mkdir()
+    (target / "viejo.shp").write_bytes(b"viejo")
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    result = task._unzip(zip_path, str(target))
+    assert [os.path.basename(p) for p in result] == ["nuevo.shp"]
+    assert all(os.path.dirname(p) == str(target) for p in result)
+    assert (target / "nuevo.shp").read_bytes() == b"nuevo.shp"
+    assert (target / "nuevo.dbf").read_bytes() == b"nuevo.dbf"
+    assert not (target / "viejo.shp").exists()
+    assert not any(p.name.startswith(".tile_373.")
+                   for p in tmp_path.iterdir())
+
+
+def test_globfp_run_fallo_unzip_conserva_tile_preexistente(
+        qgis_app, tmp_path, monkeypatch):
+    """Un fallo de `_unzip` no borra el `tile_<id>` que ya existía."""
+    import io
+    import urllib.request
+    import zipfile as zf
+
+    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+                "download_url": "https://ndownloader.figshare.com/files/59226989",
+                "size": 1}]
+    monkeypatch.setattr(pl, "fetch_globfp_index",
+                        lambda ids=None, timeout=60.0: listing)
+    buffer = io.BytesIO()
+    with zf.ZipFile(buffer, "w") as archive:
+        archive.writestr("solo.dbf", b"dbf")  # sin .shp ⇒ _unzip falla
+    monkeypatch.setattr(
+        urllib.request, "urlopen",
+        lambda request, timeout=60: _FakeResponse(buffer.getvalue(), []))
+
+    target = tmp_path / "tile_373"
+    target.mkdir()
+    (target / "viejo.shp").write_bytes(b"viejo")
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path),
+        cache_dir=str(tmp_path / "cache"))
+    ok = task.run()
+    assert not ok
+    assert "no contiene un .shp" in task.error_msg
+    assert (target / "viejo.shp").read_bytes() == b"viejo"
+    assert not (tmp_path / "globfp_373.zip").exists()
+    assert not any(p.name.startswith(".tile_373.")
+                   for p in tmp_path.iterdir())
+
+
+def test_globfp_unzip_fallo_restauracion_conserva_backup(
+        qgis_app, tmp_path, monkeypatch):
+    """Si el rename de restauración falla, el backup del tile sobrevive."""
+    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp",))
+    target = tmp_path / "tile_373"
+    target.mkdir()
+    (target / "viejo.shp").write_bytes(b"viejo")
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    real_replace = os.replace
+    target_abs = os.path.abspath(str(target))
+
+    def flaky_replace(src, dst):
+        if os.path.abspath(str(dst)) == target_abs:
+            raise OSError("replace simulado (swap/restauración)")
+        return real_replace(src, dst)
+
+    monkeypatch.setattr(pa.os, "replace", flaky_replace)
+    with pytest.raises(OSError, match="replace simulado"):
+        task._unzip(zip_path, str(target))
+    # restauración por copia: destino con el tile anterior y backup intacto
+    assert (target / "viejo.shp").read_bytes() == b"viejo"
+    backups = [
+        p for p in tmp_path.iterdir()
+        if p.name.startswith(".tile_373.") and p.name.endswith(".old")
+    ]
+    assert len(backups) == 1
+    assert (backups[0] / "viejo.shp").read_bytes() == b"viejo"
+    # staging temporal eliminado
+    assert not any(
+        p.name.startswith(".tile_373.") and not p.name.endswith(".old")
+        for p in tmp_path.iterdir())
+
+
+def test_globfp_unzip_cancelado_antes_del_swap_no_lo_comitea(
+        qgis_app, tmp_path):
+    """Cancelación en la ventana post-extracción/pre-swap: sin swap."""
+    zip_path = _small_zip(tmp_path / "tile.zip", ("nuevo.shp",))
+    target = tmp_path / "tile_373"
+    target.mkdir()
+    (target / "viejo.shp").write_bytes(b"viejo")
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    calls = {"n": 0}
+
+    def is_canceled():
+        calls["n"] += 1
+        # 1) miembro, 2) post-extracción, 3) pre-swap
+        return calls["n"] >= 3
+
+    task.isCanceled = is_canceled
+    assert task._unzip(zip_path, str(target)) == []
+    assert task.error_msg == "Descarga cancelada."
+    assert (target / "viejo.shp").read_bytes() == b"viejo"
+    assert not (target / "nuevo.shp").exists()
+    assert not any(p.name.startswith(".tile_373.")
+                   for p in tmp_path.iterdir())
+
+
 def test_globfp_download_persists_last_shp_as_dialog_default(
         qgis_app, tmp_path, monkeypatch):
     """El .shp concreto descargado (`last_shp`) es el default del diálogo.
diff --git a/scripts/prepare_rosario_data.py b/scripts/prepare_rosario_data.py
index 1c627cf..d3c086e 100755
--- a/scripts/prepare_rosario_data.py
+++ b/scripts/prepare_rosario_data.py
@@ -30,9 +30,9 @@ overturemaps) para atractores y UNO de los siguientes para edificios:
   - `duckdb` 0.10+ con `httpfs`/`spatial` (se instalan con INSTALL/LOAD en la
     primera corrida) — la vía del prototipo.
 CRS: las salidas van en EPSG:4326; el plugin las reproyecta al CRS del
-proyecto (para Rosario: EPSG:22194 / CGCS?? no — usar UTM 20S EPSG:32720) al
-extraer. El campo de población se toma de la tabla del censo 2022 por radio;
-si el shapefile trae múltiples tablas de variables, se cruza por LINK.
+proyecto (para Rosario: UTM 20S EPSG:32720) al extraer. El campo de población
+se toma de la tabla del censo 2022 por radio; si el shapefile trae múltiples
+tablas de variables, se cruza por LINK.
 """
 from __future__ import annotations
 
@@ -40,6 +40,7 @@ import argparse
 import json
 import math
 import pathlib
+import re
 import shutil
 import subprocess
 import sys
@@ -55,10 +56,77 @@ DEPARTAMENTO_DEFAULT = "082054"
 BBOX_DEFAULT = (-60.88, -33.14, -60.60, -32.85)
 
 OVERTURE_RELEASE = "2026-12-16.0"
-OVERTURE_S3 = (
-    f"s3://overturemaps-us-west-2/release/{OVERTURE_RELEASE}"
-    "/theme=buildings/type=building/*.parquet"
-)
+
+
+def overture_s3(release: str | None = None) -> str:
+    """URI S3 de edificios para un release de Overture (default: actual)."""
+    text = str(OVERTURE_RELEASE if release is None else release).strip()
+    if not text:
+        raise ValueError("release de Overture vacío")
+    return (
+        f"s3://overturemaps-us-west-2/release/{text}"
+        "/theme=buildings/type=building/*.parquet"
+    )
+
+
+OVERTURE_S3 = overture_s3()
+
+
+def sql_literal(value: object) -> str:
+    """Literal SQL entre comillas simples, con ``'`` duplicada (escape)."""
+    text = "" if value is None else str(value)
+    return "'" + text.replace("'", "''") + "'"
+
+
+def validate_dept(dept: str) -> str:
+    """Código INDEC de departamento: solo dígitos (vacío permitido)."""
+    text = "" if dept is None else str(dept)
+    if not re.fullmatch(r"[0-9]*", text):
+        raise ValueError(
+            f"--dept inválido ({dept!r}): debe contener solo dígitos "
+            "(código INDEC del departamento)."
+        )
+    return text
+
+
+def validate_bbox(bbox) -> tuple[float, float, float, float]:
+    """BBox WGS 84: 4 floats finitos, rangos geográficos y min < max."""
+    try:
+        values = tuple(float(v) for v in bbox)
+    except (TypeError, ValueError) as exc:
+        raise ValueError(
+            f"bbox inválido ({bbox!r}): se esperaban 4 números "
+            "(xmin, ymin, xmax, ymax)."
+        ) from exc
+    if len(values) != 4:
+        raise ValueError(
+            f"bbox inválido ({bbox!r}): se esperaban 4 números "
+            "(xmin, ymin, xmax, ymax)."
+        )
+    xmin, ymin, xmax, ymax = values
+    if not all(math.isfinite(v) for v in values):
+        raise ValueError("bbox inválido: todos los valores deben ser finitos.")
+    if not (-180.0 <= xmin <= 180.0 and -180.0 <= xmax <= 180.0
+            and -90.0 <= ymin <= 90.0 and -90.0 <= ymax <= 90.0):
+        raise ValueError(
+            "bbox inválido: fuera de rango WGS 84 "
+            "(x en [-180, 180], y en [-90, 90])."
+        )
+    if not (xmin < xmax and ymin < ymax):
+        raise ValueError(
+            "bbox inválido: se requiere xmin < xmax e ymin < ymax.")
+    return xmin, ymin, xmax, ymax
+
+
+def parse_bbox(text: str) -> tuple[float, float, float, float]:
+    """Parsea ``--bbox`` («xmin,ymin,xmax,ymax») y lo valida."""
+    parts = str(text).split(",")
+    if len(parts) != 4:
+        raise ValueError(
+            f"bbox inválido ({text!r}): se esperaban 4 números separados "
+            "por comas (xmin,ymin,xmax,ymax)."
+        )
+    return validate_bbox(parts)
 
 #: URLs de INDEC (bypersonal): shapefiles Censo 2022, radios por provincia.
 #: El zip provincial trae la capa de radios (ej. pxprovincias/radios…).
@@ -172,17 +240,19 @@ def clip_departamento(shp: pathlib.Path, out: pathlib.Path, dept: str) -> pathli
     en QGIS a mano (se avisa).
     """
     dest = out / "radios_rosario.geojson"
+    dept_like = sql_literal(f"{dept}%")
+    where = f"LINK LIKE {dept_like}" if dept else ""
     if shutil.which("ogr2ogr"):
         run([
             "ogr2ogr", "-f", "GeoJSON", str(dest), str(shp),
-            "-where", f"LINK LIKE '{dept}%'" if dept else "",
+            "-where", where,
         ])
     elif shutil.which("duckdb"):
         run([
             "duckdb", "-c",
             (f"INSTALL spatial; LOAD spatial;"
-             f"COPY (SELECT * FROM ST_Read('{shp}') "
-             f"WHERE LINK LIKE '{dept}%') TO '{dest}' "
+             f"COPY (SELECT * FROM ST_Read({sql_literal(str(shp))}) "
+             f"WHERE LINK LIKE {dept_like}) TO {sql_literal(str(dest))} "
              "(FORMAT GDAL, DRIVER 'GeoJSON');"),
         ])
     else:
@@ -193,8 +263,11 @@ def clip_departamento(shp: pathlib.Path, out: pathlib.Path, dept: str) -> pathli
     return dest
 
 
-def download_overture(out: pathlib.Path, bbox: tuple[float, float, float, float]) -> pathlib.Path:
+def download_overture(out: pathlib.Path,
+                      bbox: tuple[float, float, float, float],
+                      release: str | None = None) -> pathlib.Path:
     """Edificios Overture por bbox → GeoJSON (o parquet que luego se exporta)."""
+    bbox = validate_bbox(bbox)
     dest = out / "edificios_rosario.geojson"
     bb = ",".join(f"{v}" for v in bbox)
     if shutil.which("overturemaps"):
@@ -202,14 +275,15 @@ def download_overture(out: pathlib.Path, bbox: tuple[float, float, float, float]
              "-t", "building", "-o", str(dest)])
         return dest
     if shutil.which("duckdb"):
+        s3 = sql_literal(overture_s3(release))
         sql = (
             "INSTALL httpfs; INSTALL spatial; LOAD httpfs; LOAD spatial; "
-            f"COPY (SELECT id, height, num_floors, geometry FROM read_parquet('{OVERTURE_S3}', "
+            f"COPY (SELECT id, height, num_floors, geometry FROM read_parquet({s3}, "
             "filename=true, hive_partitioning=true) "
-            f"WHERE bbox.xmin >= {bbox[0]} AND bbox.ymin >= {bbox[1]} "
-            f"AND bbox.xmax <= {bbox[2]} AND bbox.ymax <= {bbox[3]} "
+            f"WHERE bbox.xmin >= {bbox[0]!r} AND bbox.ymin >= {bbox[1]!r} "
+            f"AND bbox.xmax <= {bbox[2]!r} AND bbox.ymax <= {bbox[3]!r} "
             "AND geometry IS NOT NULL) "
-            f"TO '{dest}' (FORMAT GDAL, DRIVER 'GeoJSON');"
+            f"TO {sql_literal(str(dest))} (FORMAT GDAL, DRIVER 'GeoJSON');"
         )
         run(["duckdb", "-c", sql])
         return dest
@@ -315,6 +389,7 @@ def download_attractors(out: pathlib.Path,
     taxonomy.hierarchy / basic_category) y deja por Feature solo `category`
     y, si la fuente la trae válida, `capacity`. Cuenta e imprime descartados.
     """
+    bbox = validate_bbox(bbox)
     if not shutil.which("overturemaps"):
         sys.exit("Instalá el CLI: pip install overturemaps (o duckdb con httpfs).")
     dest = out / "atractores_rosario.geojson"
@@ -369,38 +444,44 @@ def download_attractors(out: pathlib.Path,
     return dest
 
 
-def main() -> None:
+def build_parser() -> argparse.ArgumentParser:
     ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
     ap.add_argument("--out", required=True, help="carpeta de salida")
-    ap.add_argument("--bbox", default=None,
-                    help="xmin,ymin,xmax,ymax (default: Rosario)")
+    ap.add_argument("--bbox", default=None, type=parse_bbox,
+                    help="xmin,ymin,xmax,ymax en WGS 84 (default: Rosario)")
     ap.add_argument("--prov", default=PROVINCIA_DEFAULT)
     ap.add_argument("--dept", default=DEPARTAMENTO_DEFAULT,
+                    type=validate_dept,
                     help="código INDEC del departamento (LINK prefix)")
+    ap.add_argument("--overture-release", default=OVERTURE_RELEASE,
+                    help="release de Overture Maps (default: %(default)s)")
     ap.add_argument("--skip-indec", action="store_true")
     ap.add_argument("--skip-overture", action="store_true")
     ap.add_argument("--skip-attractors", action="store_true")
-    args = ap.parse_args()
+    return ap
+
+
+def main() -> None:
+    args = build_parser().parse_args()
 
     out = pathlib.Path(args.out)
     out.mkdir(parents=True, exist_ok=True)
-    bbox = BBOX_DEFAULT
-    if args.bbox:
-        bbox = tuple(float(v) for v in args.bbox.split(","))  # type: ignore
+    bbox = args.bbox if args.bbox is not None else BBOX_DEFAULT
 
     if not args.skip_indec:
         shp = download_radios(out, args.prov, args.dept)
         dest = clip_departamento(shp, out, args.dept)
         print("✓ radios:", dest)
     if not args.skip_overture:
-        dest = download_overture(out, bbox)  # type: ignore
+        dest = download_overture(
+            out, bbox, release=args.overture_release)
         print("✓ edificios:", dest)
     if not args.skip_attractors:
-        dest = download_attractors(out, bbox)  # type: ignore
+        dest = download_attractors(out, bbox)
         print("✓ atractores:", dest)
 
     print("\nPasos siguientes en QGIS:")
-    print("  1. Cargar los dos GeoJSON; fijar el CRS del proyecto a EPSG:32720.")
+    print("  1. Cargar los tres GeoJSON; fijar el CRS del proyecto a EPSG:32720.")
     print("  2. «Generar población…»: radios + edificios + CRS confirmado.")
     print("  3. Opcional: «Descargar alturas 3D-GloBFP» y apuntar el campo")
     print("     de alturas al .shp del tile (join por solape, CC BY 4.0).")
diff --git a/src/matsimkit/activity_assignment.py b/src/matsimkit/activity_assignment.py
index 02c4de2..3736ef9 100644
--- a/src/matsimkit/activity_assignment.py
+++ b/src/matsimkit/activity_assignment.py
@@ -70,6 +70,7 @@ from .population_writer import Act, Leg, PersonPlan
 
 __all__ = [
     "ActivityAssignmentError",
+    "ActivityAssignmentCancelled",
     "PersonDraft",
     "load_od_matrix",
     "load_households_csv",
@@ -144,6 +145,10 @@ class ActivityAssignmentError(ValueError):
     """Error accionable de carga OD, CSV canónico o asignación."""
 
 
+class ActivityAssignmentCancelled(ActivityAssignmentError):
+    """`should_cancel` devolvió True durante `assign_destinations`."""
+
+
 # --------------------------------------------------------------------------- #
 # Contrato persona (el puente con H4 es el CSV canónico, no un import)
 
@@ -728,6 +733,7 @@ def assign_destinations(
     mode: str = "car",
     typicals: Mapping[str, str] | None = None,
     walk_threshold_m: float | None = None,
+    should_cancel=None,
 ) -> list[PersonPlan]:
     """Hogares ubicados + borradores de personas → `PersonPlan` listos para H1.
 
@@ -779,6 +785,13 @@ def assign_destinations(
       unidades del CRS proyectado de `zone_points`/placements: CRS-001 exige
       metros; un CRS proyectado no métrico (p. ej. pies) distorsiona la regla
       walk.
+    - ``should_cancel``: callable opcional (``() -> bool``) consultado por
+      hogar antes de procesarlo; si devuelve True se levanta
+      `ActivityAssignmentCancelled` sin emitir planes parciales. Con
+      ``None`` (default) el comportamiento es idéntico al histórico. El
+      chequeo no consume RNG ni cambia el orden de cómputo: con un callable
+      que siempre devuelve False, planes y estado del RNG son idénticos a
+      pasar ``None``.
     """
     if zone_points is None:
         raise ActivityAssignmentError(
@@ -822,6 +835,9 @@ def assign_destinations(
         attractors=attractors, zone_points=zone_points, zone_list=zone_list)
     out: list[PersonPlan] = []
     for hid in sorted(places):
+        if should_cancel is not None and should_cancel():
+            raise ActivityAssignmentCancelled(
+                "asignación de destinos cancelada")
         px, py, origin = places[hid]
         for person in households[hid]:
             if person.age is not None and person.age < 0:
diff --git a/src/matsimkit/osm_import.py b/src/matsimkit/osm_import.py
index 120c4d7..4891146 100644
--- a/src/matsimkit/osm_import.py
+++ b/src/matsimkit/osm_import.py
@@ -454,8 +454,9 @@ def _host_osr():
     El import de osgeo es perezoso y tolerante: matsimkit no depende de GDAL
     (igual que ``lxml`` en :mod:`matsimkit.compress`). Solo se usa si está.
     Devuelve además el lock del backend (``OsrCrsBackend.lock``) para
-    serializar TODAS las llamadas osr del proceso con un único lock; sin
-    backend osr, ``(None, None)``.
+    serializar TODAS las llamadas osr del proceso con un único lock; el
+    backend comparte ese objeto con el lock de sus propias transformaciones.
+    Sin backend osr, ``(None, None)``.
     """
     try:
         from .crs import get_backend
diff --git a/src/matsimkit/population_synth.py b/src/matsimkit/population_synth.py
index 70fc42e..f6eba6c 100644
--- a/src/matsimkit/population_synth.py
+++ b/src/matsimkit/population_synth.py
@@ -658,19 +658,26 @@ def degenerate_seed(
 
     Para cada combinación de categorías de las dimensiones de hogar (producto
     cartesiano, solo categorías con marginal > 0 en alguna zona; si ninguna
-    zona declara la categoría, se usa el spec completo) se crea UN hogar con:
+    zona declara la categoría, se usa el spec completo), y para cada
+    combinación de PERFILES de las dimensiones de personas, se crea UN hogar
+    con:
 
     - atributos de hogar = la categoría de cada dimensión de hogar (guardada
       como string, de modo que un `matches` de identidad la re-detecta);
     - `size` miembros, tomado de la primera dimensión de hogar con categoría
       numérica cuyo nombre menciona tamaño ("size"/"tam"), si existe; si no, 1;
-    - un miembro por dimensión de personas: el miembro `j` de la dimensión `di`
-      toma la categoría `(j + di + desfase) % n` (reparto uniforme con
-      desfasaje por dimensión para evitar correlación perfecta entre dims de
-      personas del mismo tamaño de categorías; el desfasaje de `di` es
-      determinista y por índice de hogar cuando `rng=None` —`hh_index*(di+1)`—
-      y con `rng` cada dimensión recibe además un desfase aleatorio por hogar
-      `rng.randrange(n)`).
+    - perfiles de personas: para `size == 1` cada dimensión aporta un perfil
+      por categoría (el miembro solo); para `size >= 2` cada dimensión aporta
+      un perfil homogéneo por categoría (todos los miembros en la misma
+      categoría, p. ej. todo "yes" o todo "no") y un perfil mixto que cicla
+      las categorías con desfasaje. El producto cartesiano de perfiles entre
+      dimensiones cubre las combinatorias de incidencia (incluidas las 4
+      combinaciones `employed`×`is_student`), evitando el residual forzado
+      cuando `marginal < count(hogares con size >= 2)`. El desfasaje del
+      perfil mixto de la dimensión `di` es determinista y por índice de hogar
+      cuando `rng=None` (`hh_index*(di+1)`), y con `rng` cada dimensión recibe
+      además un desfase aleatorio por hogar (`rng.randrange(n)`), de modo que
+      dos dims de personas no quedan perfectamente correlacionadas.
 
     Todos los pesos valen 1.0; el IPU los ajusta por zona.
 
@@ -679,11 +686,9 @@ def degenerate_seed(
     (`matches(categoria) == categoria`); se valida antes de usar y un
     incumplimiento es un `ValueError` accionable.
 
-    Limitación documentada: aunque el desfasaje por dimensión evita la
-    correlación perfecta entre dims de personas del mismo tamaño de categorías
-    (p. ej. `employed`/`is_student`), la semilla degenerada puede seguir
-    generando celdas de rango deficiente y los marginales de dims de personas
-    pueden no alcanzarse: el IPU hace mejor esfuerzo con PS-W012.
+    Límite: el total de hogares semilla (categorías de hogar × perfiles de
+    personas) no puede superar `MAX_SEED_COMBOS`; si lo excede se levanta un
+    `ValueError` accionable antes de construir la semilla.
     """
     hh_dims: list[DimensionSpec] = []
     person_dims: list[DimensionSpec] = []
@@ -758,15 +763,51 @@ def degenerate_seed(
                 pass
         return 1
 
+    def profile_count(dim: DimensionSpec, size: int) -> int:
+        """Cantidad de perfiles de una dim de personas para un tamaño."""
+        n = len(dim.categories)
+        if n <= 1:
+            return 1
+        if size <= 1:
+            return n
+        return n + 1  # homogéneo por categoría + un mixto cíclico
+
+    def profiles_for(dim: DimensionSpec, size: int, offset: int):
+        """Perfiles (tupla de `size` etiquetas) de una dim de personas."""
+        cats = dim.categories
+        n = len(cats)
+        if n == 0:
+            return [()]
+        if n == 1:
+            return [(cats[0],) * size]
+        if size <= 1:
+            return [(c,) for c in cats]
+        profiles = [(c,) * size for c in cats]
+        profiles.append(tuple(cats[(j + offset) % n] for j in range(size)))
+        return profiles
+
+    hh_combos = list(itertools.product(*cat_lists))
+    total_seed = 0
+    for combo in hh_combos:
+        size = size_of(combo)
+        per_hh = 1
+        for d in person_dims:
+            per_hh *= profile_count(d, size)
+        total_seed += per_hh
+    if total_seed > MAX_SEED_COMBOS:
+        raise ValueError(
+            f"degenerate_seed: el producto cartesiano tipológico ({total_seed} "
+            f"combinaciones) excede el techo MAX_SEED_COMBOS={MAX_SEED_COMBOS}; "
+            "reduzca categorías por dimensión o provea microdatos reales."
+        )
+
     seed: list[SeedHousehold] = []
-    for hh_index, combo in enumerate(itertools.product(*cat_lists)):
+    for hh_index, combo in enumerate(hh_combos):
         attributes = {d.name: c for d, c in zip(hh_dims, combo)}
         size = size_of(combo)
-        members = []
         # Desfase por dimensión (además de j) para que dos dims de personas
         # con igual nº de categorías no queden perfectamente correlacionadas.
-        # rng=None: desfase determinista por índice de hogar, con el primer
-        # hogar igual al contrato base (j + di) % n; con rng: desfase
+        # rng=None: desfase determinista por índice de hogar; con rng: desfase
         # aleatorio por hogar y dimensión.
         offsets = []
         for di, d in enumerate(person_dims):
@@ -777,20 +818,27 @@ def degenerate_seed(
             else:
                 offset = (di + hh_index * (di + 1)) % n
             offsets.append(offset)
-        for j in range(size):
-            attrs: dict[str, str] = {}
-            for di, d in enumerate(person_dims):
-                n = len(d.categories)
-                attrs[d.name] = d.categories[(j + offsets[di]) % n]
-            members.append(SeedPerson(attributes=attrs))
-        seed.append(
-            SeedHousehold(
-                hh_id=f"seed_tip_{len(seed)}",
-                weight=1.0,
-                members=tuple(members),
-                attributes=attributes,
+        per_dim_profiles = [
+            profiles_for(d, size, offsets[di])
+            for di, d in enumerate(person_dims)
+        ]
+        profile_combos = (
+            itertools.product(*per_dim_profiles) if per_dim_profiles else [()])
+        for profile_combo in profile_combos:
+            members = []
+            for j in range(size):
+                attrs: dict[str, str] = {}
+                for di, d in enumerate(person_dims):
+                    attrs[d.name] = profile_combo[di][j]
+                members.append(SeedPerson(attributes=attrs))
+            seed.append(
+                SeedHousehold(
+                    hh_id=f"seed_tip_{len(seed)}",
+                    weight=1.0,
+                    members=tuple(members),
+                    attributes=attributes,
+                )
             )
-        )
     return seed
 
 
diff --git a/src/matsimkit/population_writer.py b/src/matsimkit/population_writer.py
index 9fd7f40..e1d61b8 100644
--- a/src/matsimkit/population_writer.py
+++ b/src/matsimkit/population_writer.py
@@ -330,6 +330,11 @@ def write_population(path: str, persons: Iterable[PersonPlan], *,
     MATSim); `version` solo acepta esquemas de población; `compression`
     ('gz'/'bz2'/'zst') agrega el sufijo si falta. Devuelve la ruta escrita
     (crea el directorio padre si no existe).
+
+    Permisos: no se altera la máscara de permisos global del proceso (estado
+    compartido no seguro con hilos). El temporal de `tempfile.mkstemp`
+    conserva su modo restrictivo (0600 en POSIX) y `os.replace` lo mantiene
+    en el destino.
     """
     _validate_version(version)
     out_path = _resolve_path(path, compression)
@@ -340,11 +345,6 @@ def write_population(path: str, persons: Iterable[PersonPlan], *,
     final_suffix = f".{suffix}" if suffix else ".xml"
     fd, tmp_path = tempfile.mkstemp(prefix=".mk_popw_", suffix=final_suffix,
                                     dir=out_dir)
-    # Umask del proceso: mkstemp crea 0600 y os.replace lo conserva; el
-    # resultado debe respetar el umask como cualquier escritura normal.
-    umask = os.umask(0)
-    os.umask(umask)
-    os.chmod(tmp_path, 0o666 & ~umask)
     try:
         os.close(fd)
         with _writer_context(tmp_path) as fh:
diff --git a/tests/test_activity_assignment.py b/tests/test_activity_assignment.py
index a1c0417..8e13183 100644
--- a/tests/test_activity_assignment.py
+++ b/tests/test_activity_assignment.py
@@ -16,6 +16,7 @@ from matsimkit import Scenario
 from matsimkit.activity_assignment import (SCHOOL_AGE_MIN, DEFAULT_D0,
                                            DEFAULT_TYPICALS,
                                            ActivityAssignmentError,
+                                           ActivityAssignmentCancelled,
                                            DEFAULT_CATEGORY_WEIGHTS,
                                            PersonDraft,
                                            aggregate_attractor_weights,
@@ -536,6 +537,45 @@ def test_rng_seeded_reproducible_end_to_end():
     assert [(p.pid, p.plan) for p in a] == [(p.pid, p.plan) for p in b]
 
 
+def test_should_cancel_false_es_identico_a_none_y_no_consume_rng():
+    places = [_place(f"h{i}", zone=["R01", "R02", "R03"][i % 3])
+              for i in range(6)]
+    households = {
+        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40,
+                              employed=(i % 2 == 0)),
+                  PersonDraft(pid=f"h{i}-b", age=12, is_student=True)]
+        for i in range(6)}
+    kw = dict(zone_points=ZONES, attractors=None)
+    rng_none = random.Random(17)
+    rng_false = random.Random(17)
+    a = assign_destinations(places, households, rng=rng_none, **kw)
+    b = assign_destinations(
+        places, households, rng=rng_false,
+        should_cancel=lambda: False, **kw)
+    assert [(p.pid, p.attributes, p.plan) for p in a] == [
+        (p.pid, p.attributes, p.plan) for p in b]
+    assert rng_none.getstate() == rng_false.getstate()
+
+
+def test_should_cancel_true_a_mitad_aborta_sin_planes_parciales():
+    places = [_place(f"h{i}", zone=["R01", "R02", "R03"][i % 3])
+              for i in range(6)]
+    households = {
+        f"h{i}": [PersonDraft(pid=f"h{i}-a", age=40, employed=True)]
+        for i in range(6)}
+    calls = {"n": 0}
+
+    def should_cancel():
+        calls["n"] += 1
+        return calls["n"] > 2
+
+    with pytest.raises(ActivityAssignmentCancelled, match="cancelada"):
+        assign_destinations(
+            places, households, zone_points=ZONES, attractors=None,
+            rng=random.Random(5), should_cancel=should_cancel)
+    assert calls["n"] == 3
+
+
 def test_houshold_and_placement_mismatch_errors():
     with pytest.raises(ActivityAssignmentError, match="sin ubicación"):
         assign_destinations([_place("h2")], _households("h1"),
diff --git a/tests/test_population_logic.py b/tests/test_population_logic.py
index 7cae649..857c46c 100644
--- a/tests/test_population_logic.py
+++ b/tests/test_population_logic.py
@@ -444,10 +444,22 @@ def test_build_control_zones_partial_zone_dim_uses_uniform():
     assert sorted(marg.values()) == [6, 6, 7, 7, 7, 7]
 
 
+def _scaled_indec_radio_vars(scale=10):
+    """Variables INDEC con hogares suficientes para redondeo no trivial.
+
+    Con 1 hogar por categoría de tamaño, `integerize` reparte 6 hogares por
+    restos mayores y puede concentrar las réplicas en las primeras categorías;
+    la semilla tipológica (4 combinaciones binarias por tamaño) necesita una
+    zona con varios hogares por tamaño para verificar el contrato de planes.
+    """
+    return {key: value * scale
+            for key, value in _indec_radio_vars().items()}
+
+
 def test_run_pipeline_indec_variables_produce_work_education_plans(tmp_path):
     radios = [
-        _radio("R1", 0.0, 0.0, 40, variables=_indec_radio_vars()),
-        _radio("R2", 10_000.0, 0.0, 20, variables=_indec_radio_vars()),
+        _radio("R1", 0.0, 0.0, 400, variables=_scaled_indec_radio_vars()),
+        _radio("R2", 10_000.0, 0.0, 200, variables=_scaled_indec_radio_vars()),
     ]
     result = pl.run_pipeline(_inputs(tmp_path, radios=radios), rng_seed=7)
     report = result["report"]
@@ -569,8 +581,8 @@ def test_run_pipeline_respects_person_presence_proportion(tmp_path):
 def test_run_pipeline_indec_seed_none_reaches_education(tmp_path):
     """rng=None (diálogo determinista): education debe ser alcanzable."""
     radios = [
-        _radio("R1", 0.0, 0.0, 40, variables=_indec_radio_vars()),
-        _radio("R2", 10_000.0, 0.0, 20, variables=_indec_radio_vars()),
+        _radio("R1", 0.0, 0.0, 400, variables=_scaled_indec_radio_vars()),
+        _radio("R2", 10_000.0, 0.0, 200, variables=_scaled_indec_radio_vars()),
     ]
     result = pl.run_pipeline(_inputs(tmp_path, radios=radios))
     act_types: list[str] = []
@@ -933,6 +945,113 @@ def test_run_pipeline_aborts_when_task_cancelled(tmp_path):
     assert not (tmp_path / "population.xml.gz").exists()
 
 
+def _fake_cancel_task():
+    class _Task:
+        def __init__(self):
+            self.cancelled = False
+            self.progress = []
+
+        def setProgress(self, value):
+            self.progress.append(value)
+
+        def isCanceled(self):
+            return self.cancelled
+
+    return _Task()
+
+
+def test_run_pipeline_cancela_durante_assign_destinations_sin_escritura(
+        tmp_path, monkeypatch):
+    task = _fake_cancel_task()
+    original = pl.assign_destinations
+    seen = {"returned": False}
+
+    def wrapped(*args, **kwargs):
+        assert kwargs.get("should_cancel") is not None
+        task.cancelled = True
+        result = original(*args, **kwargs)
+        seen["returned"] = True
+        return result
+
+    monkeypatch.setattr(pl, "assign_destinations", wrapped)
+    with pytest.raises(pl.PopulationError,
+                       match=pl.POPULATION_CANCELLED_MSG):
+        pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
+    assert seen["returned"] is False
+    assert not (tmp_path / "population.xml.gz").exists()
+
+
+def test_run_pipeline_cancela_justo_antes_de_write_population(
+        tmp_path, monkeypatch):
+    task = _fake_cancel_task()
+    base = _inputs(tmp_path)
+
+    class _InputsProxy:
+        def __init__(self, wrapped, the_task):
+            self._wrapped = wrapped
+            self._task = the_task
+
+        @property
+        def out_dir(self):
+            self._task.cancelled = True
+            return self._wrapped.out_dir
+
+        def __getattr__(self, name):
+            return getattr(self._wrapped, name)
+
+    called = {"write": False}
+
+    def fake_write(*args, **kwargs):
+        called["write"] = True
+        raise AssertionError("write_population no debe llamarse si se cancela")
+
+    monkeypatch.setattr(pl, "write_population", fake_write)
+    with pytest.raises(pl.PopulationError,
+                       match=pl.POPULATION_CANCELLED_MSG):
+        pl.run_pipeline(_InputsProxy(base, task), rng_seed=7, task=task)
+    assert called["write"] is False
+    assert not (tmp_path / "population.xml.gz").exists()
+
+
+def test_reproject_globfp_records_should_cancel_periodico(monkeypatch):
+    pytest.importorskip("shapely")
+    records = [pl.GlobfpRecord("r", None, 9.0)] * 1001
+    calls = {"n": 0}
+
+    def should_cancel():
+        calls["n"] += 1
+        return calls["n"] >= 2
+
+    monkeypatch.setattr(pl, "require_backend", lambda: object())
+    with pytest.raises(pl.PopulationError,
+                       match=pl.POPULATION_CANCELLED_MSG):
+        pl.reproject_globfp_records(
+            records, "EPSG:4326", CRS, should_cancel=should_cancel)
+    assert calls["n"] == 2  # inicio (False) y registro 1000 (True)
+
+
+def test_prepare_globfp_records_propaga_should_cancel(monkeypatch):
+    monkeypatch.setattr(pl, "is_geographic_crs", lambda crs: False)
+    monkeypatch.setattr(pl, "resolve_globfp_shp", lambda value: value)
+    monkeypatch.setattr(
+        pl, "read_globfp_shapefile",
+        lambda path, height_field="height", notes=None: [
+            pl.GlobfpRecord("r", None, 9.0)])
+    seen = {}
+
+    def fake_reproject(records, src, dst, *, should_cancel=None):
+        seen["should_cancel"] = should_cancel
+        return list(records)
+
+    monkeypatch.setattr(pl, "reproject_globfp_records", fake_reproject)
+    marker = lambda: False  # noqa: E731
+    out = pl.prepare_globfp_records(
+        pl.PopulationInputs(crs=CRS, globfp_shp="tile.shp"),
+        [], should_cancel=marker)
+    assert seen["should_cancel"] is marker
+    assert len(out) == 1
+
+
 def test_run_pipeline_globfp_all_invalid_heights_falls_back(tmp_path):
     """Tile con TODAS las alturas inválidas: notas GH-W001 y default."""
     lon0, lat0, lon1, lat1 = _lonlat_of_utm(
diff --git a/tests/test_population_synth.py b/tests/test_population_synth.py
index 67fa689..99ab141 100644
--- a/tests/test_population_synth.py
+++ b/tests/test_population_synth.py
@@ -219,15 +219,23 @@ def test_degenerate_seed_without_microdata():
     dims = _tip_dims()
     seed = degenerate_seed([_tip_zone()], dims)
     # solo combinaciones con marginal > 0 (hh_size 3 no tiene datos en la zona)
-    assert len(seed) == 2
+    assert all(s.attributes["hh_size"] in {"1", "2"} for s in seed)
     assert all(s.weight == 1.0 for s in seed)
     sizes = {s.attributes["hh_size"]: len(s.members) for s in seed}
     assert sizes == {"1": 1, "2": 2}
-    # categorías de personas repartidas miembro a miembro (con desfase de
-    # dimensión/hogar: no se pinea el orden exacto)
-    hh2 = next(s for s in seed if s.attributes["hh_size"] == "2")
-    assert sorted(m.attributes["age"] for m in hh2.members) == [
-        "adult", "young"]
+    # hogar de 1 miembro: un hogar por cada categoría de la dimensión persona
+    size1_ages = {s.members[0].attributes["age"] for s in seed
+                  if s.attributes["hh_size"] == "1"}
+    assert size1_ages == {"young", "adult"}
+    # hogares >= 2: perfiles homogéneos (todo young / todo adult) y mixto
+    size2_profiles = {
+        tuple(m.attributes["age"] for m in s.members)
+        for s in seed if s.attributes["hh_size"] == "2"
+    }
+    assert ("young", "young") in size2_profiles
+    assert ("adult", "adult") in size2_profiles
+    assert any(set(profile) == {"young", "adult"}
+               for profile in size2_profiles)
     # la semilla re-clasifica con los mismos matches (roundtrip del spec)
     inc = [
         any(d.matches(m.attributes.get(d.name)) for m in s.members)
@@ -271,25 +279,27 @@ def _binary_person_zone():
 
 
 def test_degenerate_seed_breaks_person_dim_correlation_rng_none():
-    """Dos dims binarias: rng=None NO debe espejarlas (j%n en ambas)."""
+    """Dos dims binarias: perfiles + desfase evitan correlación perfecta."""
     dims = _binary_person_dims()
     zone = _binary_person_zone()
     seed = degenerate_seed([zone], dims)
-    combos = {
+    pairs = [
         (m.attributes["employed"], m.attributes["is_student"])
         for hh in seed for m in hh.members
-    }
+    ]
+    combos = set(pairs)
     assert combos == {
         ("yes", "yes"), ("yes", "no"),
         ("no", "yes"), ("no", "no"),
     }
-    employed_counts = Counter(
-        m.attributes["employed"] for hh in seed for m in hh.members)
-    student_counts = Counter(
-        m.attributes["is_student"] for hh in seed for m in hh.members)
+    # para cada valor de employed aparecen ambos valores de is_student:
+    # las dimensiones no están perfectamente correlacionadas
+    for employed in ("yes", "no"):
+        assert {student for emp, student in pairs if emp == employed} == {
+            "yes", "no"}
+    employed_counts = Counter(emp for emp, _ in pairs)
+    student_counts = Counter(student for _, student in pairs)
     assert employed_counts != student_counts
-    assert employed_counts == {"yes": 4, "no": 2}
-    assert student_counts == {"yes": 2, "no": 4}
     # determinista con rng=None
     seed2 = degenerate_seed([zone], dims)
     assert [
@@ -341,7 +351,9 @@ def test_degenerate_seed_filters_categories_without_data():
     seed = degenerate_seed([zone], dims)
     # hh_size 3 sin datos en ninguna zona → no genera hogar tipológico
     assert all(s.attributes["hh_size"] != "3" for s in seed)
-    assert len(seed) == 2
+    assert {s.attributes["hh_size"] for s in seed} == {"1", "2"}
+    # perfiles: size 1 (2 categorías) + size 2 (2 homogéneos + 1 mixto)
+    assert len(seed) == 2 + 3
 
 
 # --------------------------------------------------------------------------- validación
@@ -529,12 +541,7 @@ def test_nonconvergence_reported_as_ps_w012():
     assert len(weights["hard"]) == 5  # best effort igual devuelve pesos
 
 
-def test_rake_stationary_rank_deficient_best_effort_no_nan():
-    """Zona real 820843322: sistema de rango deficiente (seed alternada).
-
-    Antes: la búsqueda lineal aceptaba pasos con igualdad (`f_new <= base`)
-    y λ divergía; el fallback IPF producía inf*0=nan y `integerize` reventaba.
-    """
+def _real_zone_820843322():
     def ident(categories):
         allowed = set(categories)
 
@@ -562,19 +569,151 @@ def test_rake_stationary_rank_deficient_best_effort_no_nan():
             "is_student": {"yes": 133, "no": 69},
         },
     )
+    return dims, zone
+
+
+def _incidence_residual_abs(seed, weights, zone, dims):
+    """Residual absoluto máximo (en hogares) de los marginales del IPU."""
+    def in_category(hh, dim, cat):
+        if dim.table == "households":
+            return dim.matches(hh.attributes.get(dim.name)) == cat
+        return any(dim.matches(m.attributes.get(dim.name)) == cat
+                   for m in hh.members)
+
+    worst = 0.0
+    for dim in dims:
+        for cat in dim.categories:
+            target = zone.marginals.get(dim.name, {}).get(cat, 0)
+            achieved = sum(
+                weight for hh, weight in zip(seed, weights)
+                if in_category(hh, dim, cat)
+            )
+            worst = max(worst, abs(achieved - target))
+    return worst
+
+
+def test_zona_real_820843322_converge_sin_residual_forzado():
+    """Zona real: perfiles homogéneos/mixtos hacen alcanzables los marginales.
+
+    Antes cada hogar size >= 2 aportaba a las 4 celdas binarias (mínimo
+    forzado ≈ count(size >= 2) - marginal). Ahora el IPU converge de verdad.
+    """
+    dims, zone = _real_zone_820843322()
     seed = degenerate_seed([zone], dims)
-    assert len(seed) == 6
-    weights, report = fit_ipu_report(seed, [zone], dims)
+    # hay perfiles por tamaño (49 hogares tipológicos: 1×4 + 5×9)
+    assert len(seed) == 4 + 5 * 9 == 49
+    weights, report = fit_ipu_report(
+        seed, [zone], dims, max_iter=200, tol=1e-6)
     zone_weights = weights["820843322"]
-    assert len(zone_weights) == 6
+    assert len(zone_weights) == len(seed)
     assert all(math.isfinite(w) and w >= 0.0 for w in zone_weights)
-    assert any("PS-W012" in r and "no convergió" in r and "residual" in r
-               for r in report)
+    assert not any("PS-W012" in r for r in report)
+    # residual numérico real: umbral holgado pero muy lejos del mínimo forzado
+    residual = _incidence_residual_abs(seed, zone_weights, zone, dims)
+    assert residual < 0.5, f"residual de incidencia demasiado alto: {residual}"
     # integerize/synthesize_zone no revienta (sin nan hacia integerize)
     out = synthesize_zone(zone, seed, dims)
     assert len(out) == 202
 
 
+def test_zona_real_820843322_produccion_sin_ps_w012():
+    """Camino de producción: `synthesize_zone` (30, 1e-4) sin PS-W012.
+
+    Mismos defaults que `synthesize_zone`; el residual absoluto medido en
+    este fixture ronda 0.009 hogares, así que el umbral 0.05 es realista y
+    deja margen sin aceptar el mínimo forzado anterior.
+    """
+    dims, zone = _real_zone_820843322()
+    seed = degenerate_seed([zone], dims)
+    weights, report = fit_ipu_report(seed, [zone], dims)
+    assert not any("PS-W012" in r for r in report)
+    residual = _incidence_residual_abs(
+        seed, weights["820843322"], zone, dims)
+    assert residual < 0.05, f"residual de producción alto: {residual}"
+    synth_report: list[str] = []
+    out = synthesize_zone(zone, seed, dims, report=synth_report)
+    assert not any("PS-W012" in r for r in synth_report)
+    assert len(out) == 202
+
+
+def test_zona_real_820843322_integerize_conserva_total():
+    dims, zone = _real_zone_820843322()
+    seed = degenerate_seed([zone], dims)
+    weights = fit_ipu(seed, [zone], dims, max_iter=200, tol=1e-6)
+    counts = integerize(weights["820843322"], zone.total_households)
+    assert len(counts) == len(seed)
+    assert sum(counts) == zone.total_households == 202
+    out = synthesize_zone(zone, seed, dims)
+    assert len(out) == zone.total_households
+    assert len({h.hh_id for h in out}) == zone.total_households
+
+
+def test_degenerate_seed_zona_real_determinista():
+    dims, zone = _real_zone_820843322()
+
+    def dump(seed):
+        return [
+            (hh.hh_id, hh.attributes,
+             [m.attributes for m in hh.members])
+            for hh in seed
+        ]
+
+    assert dump(degenerate_seed([zone], dims)) == dump(
+        degenerate_seed([zone], dims))
+    assert dump(degenerate_seed([zone], dims, rng=random.Random(5))) == dump(
+        degenerate_seed([zone], dims, rng=random.Random(5)))
+
+
+def test_degenerate_seed_cap_incluye_perfiles_de_personas():
+    def ident(value):
+        return value
+
+    dims = [
+        DimensionSpec(
+            "hh_size", "households",
+            ("1", "2", "3", "4", "5", "6"),
+            lambda v: v if v in {"1", "2", "3", "4", "5", "6"} else None),
+        *[
+            DimensionSpec(f"p{i}", "persons",
+                          ("a", "b", "c", "d", "e"), ident)
+            for i in range(5)
+        ],
+    ]
+    zone = ControlZone(
+        zone_id="T",
+        total_households=6,
+        marginals={"hh_size": {str(s): 1 for s in range(1, 7)}},
+    )
+    with pytest.raises(ValueError, match="MAX_SEED_COMBOS"):
+        degenerate_seed([zone], dims)
+
+
+def test_degenerate_seed_muchas_dims_bajo_cap_no_explota():
+    def ident(value):
+        return value
+
+    dims = [
+        DimensionSpec(
+            "hh_size", "households",
+            ("1", "2", "3", "4", "5", "6"),
+            lambda v: v if v in {"1", "2", "3", "4", "5", "6"} else None),
+        *[
+            DimensionSpec(f"p{i}", "persons",
+                          ("a", "b", "c", "d", "e"), ident)
+            for i in range(3)
+        ],
+    ]
+    zone = ControlZone(
+        zone_id="T",
+        total_households=6,
+        marginals={"hh_size": {str(s): 1 for s in range(1, 7)}},
+    )
+    seed = degenerate_seed([zone], dims)
+    # 1 cat de hogar size 1: 5³; 5 tamaños >=2: 6³ cada uno
+    assert len(seed) == 5 ** 3 + 5 * 6 ** 3
+    assert len(seed) <= MAX_SEED_COMBOS
+
+
 def test_negative_seed_weight_rejected_by_synthesize():
     seed = _seed()
     seed[2].weight = -0.5
diff --git a/tests/test_population_writer.py b/tests/test_population_writer.py
index d6db67a..fdb46f4 100644
--- a/tests/test_population_writer.py
+++ b/tests/test_population_writer.py
@@ -94,6 +94,21 @@ def test_gz_explicit_suffix_not_duplicated(tmp_path):
     assert path == out
 
 
+def test_gz_legible_sin_tocar_os_umask(tmp_path, monkeypatch):
+    """write_population no altera el umask global (multi-hilo) y el .gz lee."""
+    def prohibido(*args, **kwargs):
+        raise AssertionError("write_population no debe llamar os.umask")
+
+    monkeypatch.setattr(os, "umask", prohibido)
+    path = _write(tmp_path, name="population.xml", persons=[_person()],
+                  compression="gz")
+    assert os.path.isfile(path)
+    with gzip.open(path, "rt", encoding="utf-8") as fh:
+        data = fh.read()
+    assert "<population>" in data and "</population>" in data
+    assert "id=\"p1\"" in data
+
+
 # ---------------------------------------------------------------- determinismo
 
 def test_deterministic_bytes(tmp_path):
diff --git a/tests/test_prepare_rosario_data.py b/tests/test_prepare_rosario_data.py
new file mode 100644
index 0000000..d79f514
--- /dev/null
+++ b/tests/test_prepare_rosario_data.py
@@ -0,0 +1,142 @@
+"""Validación/escape de argumentos SQL en `scripts/prepare_rosario_data.py`."""
+from __future__ import annotations
+
+import importlib.util
+from pathlib import Path
+
+import pytest
+
+REPO = Path(__file__).resolve().parents[1]
+_SPEC = importlib.util.spec_from_file_location(
+    "prepare_rosario_data", REPO / "scripts" / "prepare_rosario_data.py")
+prepare = importlib.util.module_from_spec(_SPEC)
+_SPEC.loader.exec_module(prepare)
+
+
+# --------------------------------------------------------------- --dept
+
+@pytest.mark.parametrize("dept", ["", "082054", "82", "0"])
+def test_validate_dept_acepta_digitos_y_vacio(dept):
+    assert prepare.validate_dept(dept) == dept
+
+
+@pytest.mark.parametrize("dept", ["08a", "082054'", " 82", "82\n", "82;DROP"])
+def test_validate_dept_rechaza_no_digitos(dept):
+    with pytest.raises(ValueError, match="dept"):
+        prepare.validate_dept(dept)
+
+
+# --------------------------------------------------------------- --bbox
+
+def test_parse_bbox_valido():
+    assert prepare.parse_bbox("-60.88,-33.14,-60.60,-32.85") == (
+        -60.88, -33.14, -60.60, -32.85)
+    assert prepare.parse_bbox(" -180,-90,180,90 ") == (-180.0, -90.0,
+                                                       180.0, 90.0)
+
+
+@pytest.mark.parametrize("text", [
+    "1,2,3",                    # 3 floats
+    "1,2,3,4,5",                # 5 floats
+    "a,0,1,2",                  # no numérico
+    "nan,0,1,2",                # no finito
+    "0,0,inf,2",                # no finito
+    "-181,0,1,2",               # xmin fuera de rango
+    "0,0,181,2",                # xmax fuera de rango
+    "0,-91,1,2",                # ymin fuera de rango
+    "0,0,1,91",                 # ymax fuera de rango
+    "2,0,1,2",                  # xmin >= xmax
+    "0,2,1,2",                  # ymin >= ymax
+    "0,0,0,1",                  # xmin == xmax
+])
+def test_parse_bbox_rechaza_invalidos(text):
+    with pytest.raises(ValueError, match="bbox"):
+        prepare.parse_bbox(text)
+
+
+def test_validate_bbox_directo_rechaza_tupla_invalida():
+    with pytest.raises(ValueError, match="bbox"):
+        prepare.validate_bbox((-60.0, -33.0, -61.0, -32.0))
+    with pytest.raises(ValueError, match="bbox"):
+        prepare.validate_bbox((float("nan"), 0.0, 1.0, 1.0))
+
+
+# --------------------------------------------------------------- SQL
+
+def test_sql_literal_escapa_comilla_simple():
+    assert prepare.sql_literal("O'Hara") == "'O''Hara'"
+    assert prepare.sql_literal("a'b'c") == "'a''b''c'"
+    assert prepare.sql_literal("sin comillas") == "'sin comillas'"
+    assert prepare.sql_literal(None) == "''"
+
+
+def test_clip_departamento_escapa_sql_en_ogr2ogr_y_duckdb(
+        tmp_path, monkeypatch):
+    calls = []
+    monkeypatch.setattr(prepare, "run", lambda cmd: calls.append(cmd))
+    out = tmp_path / "o'brien"
+    out.mkdir()
+    shp = tmp_path / "sh'p.shp"
+    shp.write_bytes(b"x")
+
+    monkeypatch.setattr(
+        prepare.shutil, "which",
+        lambda name: "/usr/bin/ogr2ogr" if name == "ogr2ogr" else None)
+    prepare.clip_departamento(shp, out, "08'2054")
+    where = calls[-1][calls[-1].index("-where") + 1]
+    assert where == "LINK LIKE '08''2054%'"
+
+    calls.clear()
+    monkeypatch.setattr(
+        prepare.shutil, "which",
+        lambda name: "/usr/bin/duckdb" if name == "duckdb" else None)
+    prepare.clip_departamento(shp, out, "082054")
+    sql = calls[-1][-1]
+    assert "ST_Read('" + str(shp).replace("'", "''") + "')" in sql
+    assert "LINK LIKE '082054%'" in sql
+    dest_lit = "'" + str(out / "radios_rosario.geojson").replace(
+        "'", "''") + "'"
+    assert f"TO {dest_lit}" in sql
+
+
+def test_download_overture_release_configurable_y_sql_escapado(
+        tmp_path, monkeypatch):
+    calls = []
+    monkeypatch.setattr(prepare, "run", lambda cmd: calls.append(cmd))
+    monkeypatch.setattr(
+        prepare.shutil, "which",
+        lambda name: "/usr/bin/duckdb" if name == "duckdb" else None)
+    out = tmp_path / "a'b"
+    dest = prepare.download_overture(
+        out, (-60.88, -33.14, -60.60, -32.85), release="2030-01-01.0")
+    sql = calls[-1][-1]
+    assert "release/2030-01-01.0/theme=buildings" in sql
+    lit = "'" + str(dest).replace("'", "''") + "'"
+    assert f"TO {lit}" in sql
+    assert "bbox.xmin >= -60.88" in sql
+
+
+def test_overture_release_por_cli_default_y_override():
+    parser = prepare.build_parser()
+    args = parser.parse_args(["--out", "salida"])
+    assert args.dept == prepare.DEPARTAMENTO_DEFAULT == "082054"
+    assert args.overture_release == prepare.OVERTURE_RELEASE == "2026-12-16.0"
+    assert args.bbox is None
+    custom = parser.parse_args([
+        "--out", "salida",
+        "--bbox=-60.88,-33.14,-60.60,-32.85",
+        "--dept", "082054",
+        "--overture-release", "2030-01-01.0",
+    ])
+    assert custom.bbox == (-60.88, -33.14, -60.60, -32.85)
+    assert custom.overture_release == "2030-01-01.0"
+    assert "release/2030-01-01.0" in prepare.overture_s3(
+        custom.overture_release)
+
+
+def test_cli_rechaza_dept_y_bbox_invalidos():
+    parser = prepare.build_parser()
+    with pytest.raises(SystemExit):
+        parser.parse_args(["--out", "salida", "--dept", "08a"])
+    with pytest.raises(SystemExit):
+        parser.parse_args(["--out", "salida", "--bbox", "0,0,1"])
```

### 4.2 Ola 2 — `333d712`

```diff
commit 333d7127267c1d97a47386c340f04b719722f46e
Author: cesarisidori <cesarisidori@gmail.com>
Date:   Sat Dec 19 02:41:40 2026 -0300

    Ola 2 remediación: validaciones defensivas, hardening GloBFP y atribución de licencias
    
    2.1: _xform_rings_bulk valida lote corto; GeometryCollection sin polígonos
      → error accionable (no MultiPolygon vacío con altura); _radios_from_dicts
      rechaza variables no finitas (con zone_id/variable); marginales negativos
      → note; docstring DEFAULT_HH_SIZE_MEAN 2.8 → 2.5; mensaje exacto de modo
      od sin CSV; cached_globfp_index limpia tmp en except; _gravity_zones
      rechaza atractores NaN/Inf SIN consumir rng (cierra la divergencia
      documentada del cache); load_households_csv case-insensitive en
      employed/is_student (etiquetas intactas); _fmt_clock permite >=24:00:00
      (documentado, MATSim lo admite); allocate_households reparte uniforme
      cuando wsum<=0 (no sesgo al último edificio).
    2.2: URLs GloBFP con https+host exacto (GLOBFP_ALLOWED_HOSTS) validadas en
      índice remoto, caché local y antes de urlopen; tamaño vs info[size] con
      tolerancia (1%/1 KiB); índice inválido NO se cachea; urlsplit ValueError
      → PopulationError; _unzip con límites zip-bomb (2 GiB/500 archivos,
      validados por metadatos sin descomprimir) y filtro de extensiones
      shapefile; staging+swap+rollback de la Ola 1 intactos.
    2.3: precedencia de settings globfp (manual > last_shp > default); guarda
      _last_attractors_layer; callbacks headless de GlobfpDialog; reporte con
      secciones heights/attractors/descartes/od_rows/plan_summary, atribución
      CC BY 4.0 (3D-GloBFP) y Overture ODbL (solo con fuente overture real:
      extract_buildings copia el campo source con allowlist — el flujo GUI
      antes nunca mostraba la atribución y el fallback atribuía de más),
      "Avisos: N" y referencia al reporte solo si la escritura tuvo éxito;
      botón "Generar población" y validación temprana de campos antes de
      extraer capas grandes; _standard_icon/_standard_button a qt_compat
      (fuente única, eqasim_actions deja de duplicar); QgsMessageLog fuera del
      worker; detach() público e idempotente en _CallbackTask.
    
    BACKLOG.md: sección del ciclo con los 11 hallazgos de baja prioridad
    diferidos (1.8, 2.5, 3.4-3.6, 4.1-4.3, 5.2, 6.1-6.2) y tickets conocidos.
    Tests: +15 (validaciones, hardening, atribución, qt_compat). Suite: 1602
    passed, 175 skipped, 0 failed (+104 GUI del tema en QGIS 3.40.10/4.0.0).

diff --git a/BACKLOG.md b/BACKLOG.md
index e49fbe9..ec896ec 100644
--- a/BACKLOG.md
+++ b/BACKLOG.md
@@ -130,3 +130,36 @@ del roadmap. Lo que aquí no está y es funcionalidad deseada, está en
   el de OSGeo4W.
 - **DTD antiguos**: population v4/v5 (elemento `<act>`) sin soporte declarado
   en lectura.
+
+## Ciclo 0.11.6 → 0.11.7 (remediación post-auditoría)
+
+Hallazgos de prioridad **baja** del informe de auditoría externa, diferidos al
+siguiente ciclo (decisión del propietario, 2026-12-19; la numeración es la del
+informe completo — el plan de remediación incluyó solo los de prioridad
+alta/media):
+
+| ID | Prioridad | Estado |
+|---|---|---|
+| 1.8 | baja | diferido |
+| 2.5 | baja | diferido |
+| 3.4 | baja | diferido |
+| 3.5 | baja | diferido |
+| 3.6 | baja | diferido |
+| 4.1 | baja | diferido |
+| 4.2 | baja | diferido |
+| 4.3 | baja | diferido |
+| 5.2 | baja | diferido |
+| 6.1 | baja | diferido |
+| 6.2 | baja | diferido |
+
+Otros tickets conocidos fuera del ciclo:
+- Partir `plugin/qgis2matsim/population_logic.py` en módulos temáticos (el plan
+  de remediación lo dejó como ticket separado para mantener el diff revisable).
+- 2 tests preexistentes de `plugin_tests/test_project_open.py` fallan bajo
+  QGIS 4.0 (`TypeError: int(Option)` de PyQt6, reproducidos en HEAD limpio);
+  documentados, fuera de alcance del ciclo.
+- 1 test preexistente de `plugin_tests/test_project_actions.py` falla bajo
+  QGIS 3.40 (bloqueo de GPKG en Windows; reproducido en HEAD limpio).
+- Import de `population.xml` con atributo `coordinateReferenceSystem` requiere
+  un jar de MATSim con la base EPSG de geotools (caveat del jar shaded del
+  ejemplo; documentado en la skill).
diff --git a/plugin/qgis2matsim/eqasim_actions.py b/plugin/qgis2matsim/eqasim_actions.py
index 7ede7f1..bb4f7bf 100644
--- a/plugin/qgis2matsim/eqasim_actions.py
+++ b/plugin/qgis2matsim/eqasim_actions.py
@@ -39,7 +39,8 @@ from qgis.gui import QgsFileWidget
 
 from .osm_actions import (LOG_MAX_LINES, LOG_TAG, POSIX_KILL_NOTE,
                           preload_import_settings)
-from .qt_compat import MERGED_CHANNELS, NORMAL_EXIT, NOT_RUNNING
+from .qt_compat import (MERGED_CHANNELS, NORMAL_EXIT, NOT_RUNNING,
+                        standard_button)
 from .run_logic import format_command, kill_process_tree
 from .runner import KEY_JAR, KEY_MAIN_CLASS
 from .toolchain_logic import (DEFAULT_EQASIM_COMMAND,
@@ -65,12 +66,9 @@ DIALOG_ATTRS = ("eqasim_dialog",)
 ERROR_COLOR = "#8a4b00"
 OK_COLOR = "#1b5e20"
 
-
-def _standard_button(name):
-    """Botón de `QMessageBox` como enum plano (PyQt5) o scoped (PyQt6)."""
-    holder = getattr(QMessageBox, "StandardButton", None)
-    return getattr(holder, name) if holder is not None else getattr(QMessageBox,
-                                                                   name)
+#: Re-export histórico: callers/tests externos importaban `_standard_button`
+#: de este módulo; la fuente única es `qt_compat.standard_button`.
+_standard_button = standard_button
 
 
 class EqasimRunTask(QgsTask):
@@ -745,7 +743,7 @@ class EqasimDialog(QDialog):
             self, "Cancelar la ejecución de Eqasim",
             "La ejecución de Eqasim está en curso y puede tardar horas.\n\n"
             "¿Cancelar la ejecución y cerrar el diálogo?")
-        return answer == _standard_button("Yes")
+        return answer == standard_button("Yes")
 
     def reject(self):
         """Cancelar/cerrar durante la ejecución confirma y pide el kill."""
diff --git a/plugin/qgis2matsim/plugin_tasks.py b/plugin/qgis2matsim/plugin_tasks.py
index 9b3548a..1b8df78 100644
--- a/plugin/qgis2matsim/plugin_tasks.py
+++ b/plugin/qgis2matsim/plugin_tasks.py
@@ -51,11 +51,25 @@ class _CallbackTask(QgsTask):
             self.error = exc
             return False
 
+    def detach(self):
+        """Desengancha los callbacks ``done``/``fail`` de una tarea en vuelo.
+
+        La tarea sigue corriendo en el worker (no se mata el hilo) pero al
+        terminar `finished()` no invoca ningún callback: así un diálogo puede
+        cerrarse/liberarse con `deleteLater()` sin que su C++ ya borrado sea
+        tocado. Idempotente y pensada para llamarse solo desde el hilo GUI.
+        """
+        self._done = None
+        self._fail = None
+
     def finished(self, result):
         try:
+            if self._done is None and self._fail is None:
+                return  # detached: la tarea termina en silencio
             if result and self.error is None:
-                self._done(self.result)
-            else:
+                if self._done is not None:
+                    self._done(self.result)
+            elif self._fail is not None:
                 self._fail(self.error)
         except Exception as exc:  # noqa: BLE001 - un callback roto no tumba QGIS
             QgsMessageLog.logMessage(
diff --git a/plugin/qgis2matsim/population_actions.py b/plugin/qgis2matsim/population_actions.py
index 666738f..23d1864 100644
--- a/plugin/qgis2matsim/population_actions.py
+++ b/plugin/qgis2matsim/population_actions.py
@@ -31,10 +31,12 @@ sus callbacks y libera la referencia, de modo que `unload()` pueda
 
 from __future__ import annotations
 
+import gzip
 import math
 import os
 import shutil
 import tempfile
+import xml.etree.ElementTree as ET
 import zipfile
 
 from qgis.core import (Qgis, QgsCoordinateReferenceSystem,
@@ -48,7 +50,7 @@ from qgis.PyQt.QtWidgets import (QCheckBox, QComboBox, QDialog,
 from qgis.gui import (QgsFieldComboBox, QgsFileWidget, QgsMapLayerComboBox)
 
 from .plugin_tasks import _CallbackTask
-from .qt_compat import GEOMETRY_POLYGON
+from .qt_compat import GEOMETRY_POLYGON, standard_button, standard_icon
 from .population_logic import (
     INDEC_VARIABLE_PREFIXES,
     PopulationError,
@@ -68,6 +70,7 @@ from .population_logic import (
     stored_population_settings,
     suggest_zone_fields,
     validate_bbox,
+    validate_globfp_download_url,
     validate_population_inputs,
 )
 
@@ -95,6 +98,24 @@ OD_FILTER = "CSV (*.csv);;Todos los archivos (*)"
 #: Filtro del selector del tile 3D-GloBFP.
 GLOBFP_SHP_FILTER = "Shapefile (*.shp);;Todos los archivos (*)"
 
+#: Límites de seguridad para descomprimir el ZIP de un tile 3D-GloBFP
+#: (protección contra zip bombs). Un tile real ronda los ~100 MB comprimidos
+#: y sus 5 miembros de shapefile descomprimidos quedan muy por debajo de
+#: estos topes; 2 GiB y 500 archivos son holgados para el formato legítimo.
+GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
+GLOBFP_ZIP_MAX_FILES = 500
+
+#: Extensiones de shapefile que se extraen del ZIP; el resto de miembros se
+#: ignora (nunca se escriben a disco).
+GLOBFP_ZIP_SHAPEFILE_EXTENSIONS = (".shp", ".dbf", ".shx", ".prj", ".cpg")
+
+#: Tolerancia al comparar el tamaño descargado con ``info["size"]`` del
+#: índice 3D-GloBFP: 1 % del tamaño esperado con un mínimo de 1 KiB (margen
+#: razonable por diferencias de metadatos/red en tiles chicos; un desvío
+#: mayor indica descarga truncada o URL equivocada).
+GLOBFP_SIZE_TOLERANCE_RATIO = 0.01
+GLOBFP_SIZE_TOLERANCE_MIN_BYTES = 1024
+
 
 def default_globfp_shp(settings) -> str:
     """Ruta default del tile 3D-GloBFP para el diálogo de población.
@@ -113,18 +134,36 @@ def default_globfp_shp(settings) -> str:
         return ""
 
 
-def _standard_icon(kind):
-    """Enum de `QMessageBox.Icon` como plano (PyQt5) o scoped (PyQt6)."""
-    holder = getattr(QMessageBox, "Icon", None)
-    return getattr(holder, kind) if holder is not None else getattr(
-        QMessageBox, kind)
+def _plan_mode_counts(population_path):
+    """Cuenta planes, actividades y modos leyendo el XML (fallback GUI).
 
-
-def _standard_button(name):
-    """Botón de `QMessageBox` como enum plano (PyQt5) o scoped (PyQt6)."""
-    holder = getattr(QMessageBox, "StandardButton", None)
-    return getattr(holder, name) if holder is not None else getattr(
-        QMessageBox, name)
+    Usado por `_show_done` cuando el reporte de `run_pipeline` no trae
+    `plan_summary` (p. ej. un resultado mínimo en tests). Devuelve
+    ``{"plans", "activities", "modes"}`` o ``None`` si no se pudo leer.
+    """
+    path = str(population_path or "")
+    if not path or not os.path.isfile(path):
+        return None
+    activities: dict[str, int] = {}
+    modes: dict[str, int] = {}
+    plans = 0
+    try:
+        opener = gzip.open if path.lower().endswith(".gz") else open
+        with opener(path, "rb") as fh:
+            for _event, elem in ET.iterparse(fh, events=("end",)):
+                tag = elem.tag.rsplit("}", 1)[-1]
+                if tag == "plan":
+                    plans += 1
+                elif tag == "activity":
+                    kind = elem.get("type") or ""
+                    activities[kind] = activities.get(kind, 0) + 1
+                elif tag == "leg":
+                    mode = elem.get("mode") or ""
+                    modes[mode] = modes.get(mode, 0) + 1
+                elem.clear()
+    except (OSError, EOFError, ET.ParseError):
+        return None
+    return {"plans": plans, "activities": activities, "modes": modes}
 
 
 def _file_widget(directory=False, filter_text=""):
@@ -398,21 +437,33 @@ def extract_radios(layer, *, zone_field, population_field,
 
 def extract_buildings(layer, *, height_field="", floors_field=""):
     """Edificios → dicts planos (GUI): bid (feature id), height_m, floors y
-    WKT. Un feature sin geometría queda contado en ``warnings``."""
+    WKT. Un feature sin geometría queda contado en ``warnings``.
+
+    ``source``: si la capa trae un campo ``source`` se copia limitado a
+    valores conocidos (``overture`` → ``"overture"``; cualquier otro valor
+    o vacío → ``"user"``); sin campo ``source`` → ``"user"``. Así el reporte
+    de atribución ODbL refleja la fuente real de los edificios.
+    """
     rows, warnings = [], []
     transform = _transform_for(layer)
+    has_source = "source" in set(layer.fields().names())
     dropped = 0
     for feature in layer.getFeatures():
         wkt = _wkt_of_geometry(feature, transform)
         if wkt is None:
             dropped += 1
             continue
+        source = "user"
+        if has_source:
+            raw_source = _field_value(feature, "source", str)
+            if str(raw_source or "").strip().lower() == "overture":
+                source = "overture"
         rows.append({
             "bid": f"F{feature.id()}",
             "wkt": wkt,
             "height_m": _field_value(feature, height_field, float),
             "floors": _field_value(feature, floors_field, int),
-            "source": "user",
+            "source": source,
         })
     if dropped:
         warnings.append(
@@ -549,6 +600,7 @@ class PopulationDialog(QDialog):
         self._updating_fields = False
         self._manual_fields = set()
         self._last_radios_layer = None
+        self._last_attractors_layer = None
         self.setWindowTitle(ACTION_TITLE)
         self.setMinimumWidth(560)
         layout = QVBoxLayout(self)
@@ -681,6 +733,7 @@ class PopulationDialog(QDialog):
             | QDialogButtonBox.StandardButton.Cancel)
         self.okButton = buttons.button(
             QDialogButtonBox.StandardButton.Ok)
+        self.okButton.setText("Generar población")
         buttons.accepted.connect(self._start)
         buttons.rejected.connect(self.reject)
         self._buttons = buttons
@@ -738,10 +791,19 @@ class PopulationDialog(QDialog):
         self._apply_zone_field_suggestions()
 
     def _on_attractors_layer_changed(self, layer=None):
-        """Re-ancla los combos de campos de atractores a la capa actual."""
-        current = self.attractorsCombo.currentLayer()
-        self.attractorCategoryField.setLayer(current)
-        self.attractorCapacityField.setLayer(current)
+        """Re-ancla los combos de campos de atractores a la capa actual.
+
+        Guarda ``_last_attractors_layer`` para ignorar el doble disparo
+        ``layerChanged + currentIndexChanged`` (espejo de radios): re-anclar
+        la misma capa resetea el campo elegido por el usuario.
+        """
+        if layer is None:
+            layer = self.attractorsCombo.currentLayer()
+        if layer is self._last_attractors_layer:
+            return
+        self._last_attractors_layer = layer
+        self.attractorCategoryField.setLayer(layer)
+        self.attractorCapacityField.setLayer(layer)
 
     def _on_radios_layer_changed(self, layer=None):
         """Re-ancla los combos de campos y autocompleta sugerencias."""
@@ -849,13 +911,13 @@ class PopulationDialog(QDialog):
             values.get("population_mode") or POPULATION_MODE_POPULATION)
         self.outWidget.setFilePath(values.get("output_dir") or "")
         self.odWidget.setFilePath(values.get("od_csv") or "")
-        # alturas 3D-GloBFP: default = .shp concreto del último tile
-        # descargado (`last_shp`); si falta o no existe, el comportamiento
-        # previo (ruta guardada → carpeta `last_dir`).
+        # alturas 3D-GloBFP: prioridad = selección MANUAL guardada
+        # (`globfp_shp`) → .shp concreto del último tile descargado
+        # (`last_shp`) → default resuelto desde la carpeta `last_dir`.
         last_shp = str(self._settings.value(KEY_GLOBFP_LAST_SHP, "") or "")
         if not (last_shp and os.path.isfile(last_shp)):
             last_shp = ""
-        default_shp = (last_shp or values.get("globfp_shp")
+        default_shp = (values.get("globfp_shp") or last_shp
                        or default_globfp_shp(self._settings))
         self.globfpWidget.setFilePath(default_shp)
         stored_use = self._settings.value(KEY_USE_GLOBFP, None, type=str)
@@ -969,6 +1031,27 @@ class PopulationDialog(QDialog):
 
     def _build_inputs(self):
         radios_layer = self._selected_layer(self.radiosCombo, "radios")
+        # Fail fast ANTES de tocar/extraer las capas grandes: campos
+        # obligatorios de la capa de radios presentes y elegidos.
+        zone_field = self.zoneField.currentField()
+        population_field = self.populationField.currentField()
+        radio_fields = set(radios_layer.fields().names())
+        if not zone_field:
+            raise PopulationError(
+                "Elegí el campo zone id de la capa de radios antes de "
+                "generar (el censo es obligatorio).")
+        if zone_field not in radio_fields:
+            raise PopulationError(
+                f"El campo zone id '{zone_field}' no existe en la capa de "
+                f"radios '{radios_layer.name()}': elegí otro campo.")
+        if not population_field:
+            raise PopulationError(
+                "Elegí el campo de población/densidad de la capa de radios "
+                "antes de generar (el censo es obligatorio).")
+        if population_field not in radio_fields:
+            raise PopulationError(
+                f"El campo de población '{population_field}' no existe en la "
+                f"capa de radios '{radios_layer.name()}': elegí otro campo.")
         buildings_layer = self._selected_layer(self.buildingsCombo,
                                                "edificios")
         if not self.crsConfirm.isChecked():
@@ -1005,8 +1088,8 @@ class PopulationDialog(QDialog):
         }
         radios_rows, attractors, warn = extract_radios(
             radios_layer,
-            zone_field=self.zoneField.currentField(),
-            population_field=self.populationField.currentField(),
+            zone_field=zone_field,
+            population_field=population_field,
             households_field=self.householdsField.currentField() or "",
             attractor_field=self.attractorField.currentField() or "",
             variables_fields=_default_variable_fields(radios_layer),
@@ -1099,35 +1182,95 @@ class PopulationDialog(QDialog):
 
     def _show_done(self, result):
         report = result.get("report", {}) if isinstance(result, dict) else {}
-        counts = report.get("counts", {})
+        counts = report.get("counts", {}) or {}
+        allocation = report.get("allocation", {}) or {}
+        heights = report.get("heights", {}) or {}
+        attractors = report.get("attractors")
         warnings = list(report.get("warnings") or [])
+        population_path = str(result.get("population_path", ""))
+        plan_summary = report.get("plan_summary")
+        if not isinstance(plan_summary, dict) \
+                or "activities" not in plan_summary:
+            plan_summary = _plan_mode_counts(population_path)
+        plan_summary = plan_summary or {}
+        activities = plan_summary.get("activities", {}) or {}
+        modes = plan_summary.get("modes", {}) or {}
+        plans_count = plan_summary.get("plans", counts.get("plans", 0))
         lines = [
             "population.xml.gz generado:",
-            str(result.get("population_path", "")),
+            population_path,
             "",
             f"Radios: {counts.get('radios', 0)} — edificios aptos: "
             f"{counts.get('buildings_apt', 0)}",
             f"Hogares: {counts.get('households', 0)} — personas: "
             f"{counts.get('persons', 0)}",
+            "",
+            "Edificios:",
+            f"- no aptos: {allocation.get('buildings_not_apt', 0)}",
+            "- descartados fuera de radios: "
+            f"{allocation.get('buildings_discarded', 0)}",
+            "",
+            "Alturas:",
         ]
+        if heights:
+            lines.extend(f"- {key}: {value}"
+                         for key, value in sorted(heights.items()))
+        else:
+            lines.append("- ninguna")
+        lines.extend(["", "Atractores:"])
+        if isinstance(attractors, dict):
+            lines.extend(f"- {key}: {value}"
+                         for key, value in sorted(attractors.items()))
+        else:
+            lines.append("- (sin capa de atractores)")
+        lines.extend([
+            "",
+            "Planes y modos:",
+            f"- planes: {plans_count}",
+            "- actividades: "
+            f"home={activities.get('home', 0)}, "
+            f"work={activities.get('work', 0)}, "
+            f"education={activities.get('education', 0)}",
+            "- modos de legs: "
+            f"walk={modes.get('walk', 0)}, car={modes.get('car', 0)}",
+            "",
+            f"Filas OD: {counts.get('od_rows', 0)}",
+            "",
+            "Atribución:",
+        ])
+        if int(heights.get("globfp", 0) or 0) > 0:
+            lines.append(
+                "- Alturas 3D-GloBFP — CC BY 4.0 (3D-GloBFP): Global 3D "
+                "Building Footprints, https://zenodo.org/records/15487037")
+        building_sources = report.get("building_sources") or {}
+        has_overture = int(building_sources.get("overture", 0) or 0) > 0
+        if has_overture:
+            lines.append(
+                "- Edificios Overture — Overture (ODbL): datos de huellas de "
+                "edificios de Overture Maps, https://overturemaps.org")
+        if not int(heights.get("globfp", 0) or 0) > 0 and not has_overture:
+            lines.append("- sin atribuciones adicionales")
+        lines.extend(["", f"Avisos: {len(warnings)}"])
         if warnings:
-            lines.append("")
-            lines.append("Avisos:")
             lines.extend(f"- {w}" for w in warnings)
         self.result_summary = result
-        out_dir = os.path.dirname(str(result.get("population_path") or ""))
+        report_written = False
+        out_dir = os.path.dirname(population_path)
         if out_dir:
             try:
                 with open(os.path.join(out_dir, "population_report.txt"),
                           "w", encoding="utf-8") as fh:
                     fh.write("\n".join(lines) + "\n")
+                report_written = True
             except OSError:
                 pass
         box = QMessageBox(self)
-        box.setIcon(_standard_icon("Information"))
+        box.setIcon(standard_icon("Information"))
         box.setWindowTitle(ACTION_TITLE)
-        box.setText("\n".join(lines[:3] + (["… (ver population_report.txt)"]
-                                           if len(lines) > 3 else [])))
+        main_lines = [lines[0], lines[1], "", f"Avisos: {len(warnings)}"]
+        if report_written:
+            main_lines.append("… (ver population_report.txt)")
+        box.setText("\n".join(main_lines))
         box.setDetailedText("\n".join(lines))
         box.exec()
 
@@ -1165,11 +1308,12 @@ class PopulationDialog(QDialog):
         task = self.task
         self.task = None
         if task is not None:
-            try:
-                task._done = None  # noqa: SLF001 - detach deliberado
-                task._fail = None  # noqa: SLF001
-            except Exception:  # noqa: BLE001 - tarea ya terminada
-                pass
+            detach = getattr(task, "detach", None)
+            if callable(detach):
+                try:
+                    detach()  # API pública de `_CallbackTask`
+                except Exception:  # noqa: BLE001 - tarea ya terminada
+                    pass
             try:
                 task.cancel()
             except RuntimeError:
@@ -1181,7 +1325,7 @@ class PopulationDialog(QDialog):
                 self, ACTION_TITLE,
                 "¿Cerrar mientras se genera la población? La tarea se "
                 "cancela; si ya terminó, su resultado queda en el log.")
-            if answer != _standard_button("Yes"):
+            if answer != standard_button("Yes"):
                 return
             self.shutdown()
         self._closed = True
@@ -1250,11 +1394,16 @@ class GlobfpDownloadTask(QgsTask):
             grid_id, url = globfp_tile_for_bbox(bbox, index)
             self.grid_id = grid_id
             self.tile_name = f"tile {grid_id}"
+            expected_size = int(next(
+                (info.get("size") or 0 for info in index.values()
+                 if info.get("url") == url), 0) or 0)
             self.setProgress(15)
             zip_path = os.path.join(self.target_dir, f"globfp_{grid_id}.zip")
             extract_dir = os.path.join(self.target_dir, f"tile_{grid_id}")
             self._extract_dir = extract_dir
-            if not self._download(url, zip_path) or self.isCanceled():
+            if not self._download(
+                    url, zip_path, expected_size=expected_size) \
+                    or self.isCanceled():
                 return self._cancelled(zip_path)
             self.setProgress(92)
             self.shp_paths = self._unzip(zip_path, extract_dir)
@@ -1270,11 +1419,10 @@ class GlobfpDownloadTask(QgsTask):
             return True
         except Exception as exc:  # noqa: BLE001 - QgsTask.run nunca propaga
             self.error_msg = f"{type(exc).__name__}: {exc}"
-            QgsMessageLog.logMessage(
-                f"Descarga 3D-GloBFP falló: {exc}", LOG_TAG, Qgis.Critical)
-            # limpieza de restos parciales del fallo: solo artefactos
-            # propios (ZIP); el staging y el rollback de extract_dir los
-            # gestiona `_unzip` sin destruir un tile preexistente.
+            # Sin QgsMessageLog en el worker: el log se emite en `finished()`
+            # (hilo GUI). Limpieza de restos parciales del fallo: solo
+            # artefactos propios (ZIP); el staging y el rollback de
+            # extract_dir los gestiona `_unzip` sin destruir un tile previo.
             if zip_path and os.path.exists(zip_path):
                 try:
                     os.remove(zip_path)
@@ -1300,21 +1448,40 @@ class GlobfpDownloadTask(QgsTask):
         return shps[0] if len(shps) == 1 else ""
 
     def finished(self, result):
-        """Hilo GUI: si la descarga terminó OK, persiste el `.shp` concreto.
+        """Hilo GUI: persiste el `.shp` concreto y registra el fallo.
 
         `last_dir` guarda la carpeta y es ambiguo si hay >1 tile; `last_shp`
-        fija el último tile descargado para el default del diálogo.
+        fija el último tile descargado para el default del diálogo. El log
+        (`QgsMessageLog`) vive aquí, en el hilo GUI, nunca en `run()`.
+        """
+        if result:
+            if self._settings is not None:
+                shp = self._last_shp_path()
+                if shp:
+                    self._settings.setValue(KEY_GLOBFP_LAST_SHP, shp)
+            return
+        cancelled = self.error_msg == "Descarga cancelada."
+        QgsMessageLog.logMessage(
+            "Descarga 3D-GloBFP cancelada."
+            if cancelled else
+            f"Descarga 3D-GloBFP falló: {self.error_msg or 'error desconocido'}",
+            LOG_TAG, Qgis.Warning if cancelled else Qgis.Critical)
+
+    def _download(self, url, zip_path, expected_size=0):
+        """Baja el ZIP; ``False`` si se canceló (el parcial se borra arriba).
+
+        La URL se valida ANTES de abrir la conexión (https + host permitido;
+        defensa en profundidad aunque `parse_globfp_index` ya la validó). Si
+        ``expected_size > 0`` (``info["size"]`` del índice), el tamaño
+        descargado debe coincidir dentro de la tolerancia documentada
+        (`GLOBFP_SIZE_TOLERANCE_RATIO` / `GLOBFP_SIZE_TOLERANCE_MIN_BYTES`):
+        un desvío mayor es error accionable (descarga truncada o URL errónea).
         """
-        if result and self._settings is not None:
-            shp = self._last_shp_path()
-            if shp:
-                self._settings.setValue(KEY_GLOBFP_LAST_SHP, shp)
-
-    def _download(self, url, zip_path):
-        """Baja el ZIP; ``False`` si se canceló (el parcial se borra arriba)."""
         import urllib.request
 
+        validate_globfp_download_url(url)
         chunk = 1024 * 256
+        downloaded = 0
         request = urllib.request.Request(
             url, headers={"User-Agent": "qgis2matsim-plugin/1.0"})
         with urllib.request.urlopen(request, timeout=60) as response, \
@@ -1326,7 +1493,19 @@ class GlobfpDownloadTask(QgsTask):
                 if not data:
                     break
                 handle.write(data)
+                downloaded += len(data)
                 self.setProgress(min(90, self.progress() + 2))
+        if expected_size > 0:
+            tolerance = max(
+                GLOBFP_SIZE_TOLERANCE_MIN_BYTES,
+                expected_size * GLOBFP_SIZE_TOLERANCE_RATIO)
+            if abs(downloaded - expected_size) > tolerance:
+                raise PopulationError(
+                    "El ZIP del tile 3D-GloBFP descargado no coincide con el "
+                    f"tamaño del índice: se esperaban {expected_size} bytes y "
+                    f"llegaron {downloaded} (tolerancia ±{int(tolerance)} "
+                    "bytes). La descarga quedó truncada o la URL del índice "
+                    "cambió; reintentá o actualizá el índice.")
         return True
 
     def _unzip(self, zip_path, extract_dir):
@@ -1359,7 +1538,29 @@ class GlobfpDownloadTask(QgsTask):
             dir=parent)
         try:
             with zipfile.ZipFile(zip_path) as archive:
-                for member in archive.infolist():
+                members = archive.infolist()
+                if len(members) > GLOBFP_ZIP_MAX_FILES:
+                    raise PopulationError(
+                        "El ZIP del tile 3D-GloBFP tiene "
+                        f"{len(members)} miembros (máximo "
+                        f"{GLOBFP_ZIP_MAX_FILES}): se rechaza por protección "
+                        "contra zip bomb.")
+                total_uncompressed = sum(
+                    max(0, int(member.file_size or 0))
+                    for member in members)
+                if total_uncompressed > \
+                        GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES:
+                    raise PopulationError(
+                        "El ZIP del tile 3D-GloBFP descomprimido ocupa "
+                        f"{total_uncompressed} bytes (máximo "
+                        f"{GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES}): se "
+                        "rechaza por protección contra zip bomb.")
+                selected = [
+                    member for member in members
+                    if not member.is_dir()
+                    and os.path.splitext(member.filename)[1].lower()
+                    in GLOBFP_ZIP_SHAPEFILE_EXTENSIONS]
+                for member in selected:
                     if self.isCanceled():
                         self._cancelled(extract_dir=staging)
                         return []
@@ -1534,6 +1735,10 @@ class GlobfpDialog(QDialog):
             return
         ok = task.run()
         task.finished(bool(ok))
+        if ok:
+            self._on_done()
+        else:
+            self._on_fail()
 
     def _on_done(self):
         task = self.task
@@ -1547,8 +1752,9 @@ class GlobfpDialog(QDialog):
             QMessageBox.information(
                 self, GLOBFP_TITLE,
                 "Tile 3D-GloBFP descargado:\n" + "\n".join(task.shp_paths)
-                + "\n\nUsá el SHP del tile como fuente de alturas de "
-                "edificios (join por campo height: H2b, decisión D-2).")
+                + "\n\nEl tile queda disponible en «Alturas 3D-GloBFP "
+                "(.shp, opcional)» del diálogo «Generar población "
+                "MATSim…».")
         except RuntimeError:
             pass
 
@@ -1676,6 +1882,11 @@ __all__ = [
     "ACTION_TITLE",
     "GLOBFP_ACTION",
     "GLOBFP_TITLE",
+    "GLOBFP_SIZE_TOLERANCE_MIN_BYTES",
+    "GLOBFP_SIZE_TOLERANCE_RATIO",
+    "GLOBFP_ZIP_MAX_FILES",
+    "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES",
+    "GLOBFP_ZIP_SHAPEFILE_EXTENSIONS",
     "POPULATION_ACTION",
     "DIALOG_ATTRS",
     "GlobfpDialog",
diff --git a/plugin/qgis2matsim/population_logic.py b/plugin/qgis2matsim/population_logic.py
index 80a32f1..ae5d0bd 100644
--- a/plugin/qgis2matsim/population_logic.py
+++ b/plugin/qgis2matsim/population_logic.py
@@ -80,6 +80,7 @@ import shutil
 import tempfile
 import time
 import unicodedata
+import urllib.parse
 import urllib.request
 from dataclasses import dataclass, fields as dc_fields
 
@@ -120,6 +121,7 @@ from matsimkit.population_writer import PersonPlan, write_population
 
 __all__ = [
     "GLOBFP_ARTICLE_IDS",
+    "GLOBFP_ALLOWED_HOSTS",
     "GLOBFP_README_URL",
     "PopulationError",
     "KEY_GLOBFP_SHP",
@@ -161,6 +163,7 @@ __all__ = [
     "globfp_tiles_for_bbox",
     "fetch_globfp_index",
     "parse_globfp_index",
+    "validate_globfp_download_url",
     "validate_bbox",
     "save_population_settings",
     "stored_population_settings",
@@ -881,14 +884,16 @@ def build_control_zones(radios, spec_resolved, *, notes=None):
 
     - total_households: ``radio.households`` si el radio lo trae; si no, la
       suma de los marginales COMPLETOS de la primera dimensión de hogar; si
-      tampoco, ``max(1, round(population / 2.8))`` (promedio documentado).
+      tampoco, ``max(1, round(population / 2.5))`` (promedio documentado en
+      `DEFAULT_HH_SIZE_MEAN`).
     - Marginales de hogares: si el radio trae TODAS las variables mapeadas de
       la dimensión, se usan (valores enteros ≥ 0); si falta aunque sea una, la
       dimensión se reparte (cuasi) uniforme para esa zona (all-or-nothing: no
       se usa un marginal parcial).
     - Marginales de personas (HOGARES CON PRESENCIA, no personas): igual
       all-or-nothing; además si un marginal excede `total_households` se acota
-      al total y se agrega un warning a ``notes`` (si se pasó una lista). La
+      al total y se agrega un warning a ``notes`` (si se pasó una lista). Un
+      marginal NEGATIVO se acota a 0 y también se avisa en ``notes``. La
       lista opcional ``notes`` no cambia la firma de retorno (los callers que
       esperan la lista de zonas siguen igual); `run_pipeline` la pasa para
       volcar los avisos al reporte.
@@ -917,7 +922,15 @@ def build_control_zones(radios, spec_resolved, *, notes=None):
             if vals is not None:
                 counts = {}
                 for cat, v in zip(cats, vals):
-                    count = max(0, round(float(v)))
+                    raw = float(v)
+                    if raw < 0:
+                        if notes is not None:
+                            notes.append(
+                                f"marginal '{name}/{cat}' ({raw:g}) es "
+                                "negativo: se acota a 0")
+                        count = 0
+                    else:
+                        count = round(raw)
                     if spec["table"] != "households" \
                             and count > total:
                         if notes is not None:
@@ -959,6 +972,12 @@ GLOBFP_ARTICLE_IDS = (
 )
 #: readme del dataset (Metadatos y licencia CC BY 4.0).
 GLOBFP_README_URL = "https://zenodo.org/records/15487037"
+#: Hosts permitidos para `download_url` del índice 3D-GloBFP (esquema
+#: https obligatorio). Los `download_url` que devuelve la API v2 de figshare
+#: son de ``ndownloader.figshare.com``; se admite además el dominio
+#: ``figshare.com`` (y su alias www) pero ningún otro host.
+GLOBFP_ALLOWED_HOSTS = ("figshare.com", "www.figshare.com",
+                        "ndownloader.figshare.com")
 FIGSHARE_API = "https://api.figshare.com/v2/articles/{aid}/files?limit=1000"
 GLOBFP_USER_AGENT = "qgis2matsim-plugin/1.0"
 
@@ -994,9 +1013,13 @@ def cached_globfp_index(cache_dir=None, *, max_age_s=GLOBFP_CACHE_TTL_S,
     if fresh:
         try:
             with open(cache_path, encoding="utf-8") as fh:
-                return parse_globfp_index(json.load(fh))
+                cached_raw = json.load(fh)
         except (OSError, ValueError):
-            pass  # caché corrupto: se re-descarga
+            cached_raw = None  # caché corrupto: se re-descarga
+        if cached_raw is not None:
+            # Una URL inválida en la caché local también se valida (no se
+            # traga como "caché corrupto"): PopulationError sale accionable.
+            return parse_globfp_index(cached_raw)
     raw = []
     for aid in GLOBFP_ARTICLE_IDS:
         if should_cancel is not None and should_cancel():
@@ -1004,6 +1027,11 @@ def cached_globfp_index(cache_dir=None, *, max_age_s=GLOBFP_CACHE_TTL_S,
         raw.extend(fetch_globfp_index((aid,), timeout=timeout))
     if should_cancel is not None and should_cancel():
         return None
+    # Validar/parsear ANTES de escribir la caché: un índice remoto con una
+    # URL inválida falla accionable y no queda cacheado (los reintentos no
+    # quedan atrapados en la caché inválida hasta que expire el TTL).
+    index = parse_globfp_index(raw)
+    tmp = ""
     try:
         os.makedirs(os.path.dirname(cache_path), exist_ok=True)
         fd, tmp = tempfile.mkstemp(suffix=".json",
@@ -1011,9 +1039,16 @@ def cached_globfp_index(cache_dir=None, *, max_age_s=GLOBFP_CACHE_TTL_S,
         with os.fdopen(fd, "w", encoding="utf-8") as fh:
             json.dump(raw, fh)
         os.replace(tmp, cache_path)
+        tmp = ""
     except OSError:
         pass  # sin caché: la descarga funciona igual
-    return parse_globfp_index(raw)
+    finally:
+        if tmp and os.path.exists(tmp):
+            try:
+                os.remove(tmp)
+            except OSError:
+                pass
+    return index
 
 
 def validate_bbox(bbox) -> tuple[float, float, float, float]:
@@ -1054,11 +1089,41 @@ def fetch_globfp_index(article_ids=GLOBFP_ARTICLE_IDS, *, timeout=60.0):
     return index
 
 
+def validate_globfp_download_url(url) -> str:
+    """Valida la URL de descarga de un tile 3D-GloBFP antes de tocar la red.
+
+    Exige esquema ``https://`` y un host de `GLOBFP_ALLOWED_HOSTS` (figshare /
+    ndownloader.figshare.com). Se aplica al parsear el índice (remoto o caché
+    local) y otra vez en `GlobfpDownloadTask._download` (defensa en
+    profundidad). Devuelve la URL original (sin recortes) si es válida.
+    """
+    raw = str(url or "").strip()
+    try:
+        parsed = urllib.parse.urlsplit(raw)
+    except ValueError as exc:
+        raise PopulationError(
+            f"URL de descarga 3D-GloBFP inválida ({raw!r}): {exc}.") from exc
+    if parsed.scheme.lower() != "https":
+        raise PopulationError(
+            f"URL de descarga 3D-GloBFP inválida ({raw!r}): se exige "
+            "esquema https://.")
+    host = (parsed.hostname or "").lower()
+    if host not in GLOBFP_ALLOWED_HOSTS:
+        raise PopulationError(
+            f"URL de descarga 3D-GloBFP con host no permitido ({host or raw!r}): "
+            f"solo se admite {', '.join(GLOBFP_ALLOWED_HOSTS)} por https://.")
+    return raw
+
+
 def parse_globfp_index(raw_files):
     """Lista cruda de figshare → {nombre_zip: {"bbox", "url", "size"}}.
 
     Los nombres válidos son ``<gridID>_<xmin>_<ymin>_<xmax>_<ymax>...zip``;
     las entradas que no matchean (world_grid.zip, readme.txt) se descartan.
+    La ``download_url`` de cada tile se valida con
+    `validate_globfp_download_url` (https + host permitido): una URL
+    inválida en el índice remoto o en el caché local corta con
+    `PopulationError` accionable, nunca se descarga.
     """
     out = {}
     for entry in raw_files or ():
@@ -1075,10 +1140,12 @@ def parse_globfp_index(raw_files):
             xmin, ymin, xmax, ymax = (float(p) for p in parts[1:5])
         except ValueError:
             continue  # world_grid, readme, etc.
+        url = validate_globfp_download_url(
+            str(entry.get("download_url") or ""))
         out[name] = {
             "grid_id": grid_id,
             "bbox": (xmin, ymin, xmax, ymax),
-            "url": str(entry.get("download_url") or ""),
+            "url": url,
             "size": int(entry.get("size") or 0),
         }
     return out
@@ -1168,9 +1235,19 @@ def _radios_from_dicts(rows):
             raise PopulationError(
                 f"El radio {zone_id!r} no tiene geometría materializada.")
         polygon = _from_wkt(sp, wkt, f"El radio {zone_id!r}")
-        variables = {str(k): float(v) for k, v in
-                     (row.get("variables") or {}).items()
-                     if isinstance(v, (int, float)) and not isinstance(v, bool)}
+        variables = {}
+        for key, value in (row.get("variables") or {}).items():
+            if not isinstance(value, (int, float)) \
+                    or isinstance(value, bool):
+                continue
+            number = float(value)
+            if not math.isfinite(number):
+                raise PopulationError(
+                    f"El radio {zone_id!r} tiene un valor no finito "
+                    f"({value!r}) en la variable '{key}': revisá el campo "
+                    "mapeado en la capa de radios (debe ser numérico y "
+                    "finito).")
+            variables[str(key)] = number
         hh = row.get("households")
         radios.append(Radio(
             zone_id, polygon, int(row["population"]),
@@ -1395,6 +1472,12 @@ def _xform_rings_bulk(rings, backend, src, dst, bulk):
     if transformed is None:          # backend que muta ``flat`` in-place
         transformed = flat
     transformed = list(transformed)
+    if len(transformed) != len(flat):
+        raise PopulationError(
+            f"3D-GloBFP: el backend de CRS devolvió {len(transformed)} "
+            f"coordenadas transformadas para {len(flat)} vértices "
+            f"(de {src} a {dst}): se esperaban {len(flat)}; revisá la "
+            "transformación.")
     out = []
     for start, end in spans:
         coords = []
@@ -1475,6 +1558,10 @@ def reproject_globfp_records(records, src_crs, dst_crs,
                     f"3D-GloBFP: registro {rec.bid!r} con geometría "
                     f"'{gt}' no reproyectable: el lector solo produce "
                     "polígonos de tile.")
+            if gt == "GeometryCollection" and not subs:
+                raise PopulationError(
+                    f"3D-GloBFP: registro {rec.bid!r} con GeometryCollection "
+                    "sin polígonos: no se puede reproyectar.")
             rings = []
             for sub in subs:
                 rings.append(sub.exterior)
@@ -1488,6 +1575,10 @@ def reproject_globfp_records(records, src_crs, dst_crs,
                 interiors = xformed[pos:pos + len(sub.interiors)]
                 pos += len(sub.interiors)
                 parts.append(sp.Polygon(exterior, interiors))
+            if not parts:
+                raise PopulationError(
+                    f"3D-GloBFP: registro {rec.bid!r} sin polígonos tras la "
+                    "reproyección: no se puede construir la geometría.")
             if single:
                 new = parts[0]
             else:
@@ -1745,7 +1836,7 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         od = load_od_matrix(inputs.od_csv)
     elif str(inputs.mode or "auto") == "od":
         raise PopulationError(
-            "Modo 'od': el CSV de matriz OD no se pudo leer.")
+            "Modo 'od': falta la ruta del CSV de matriz OD.")
     base_attractors = {
         r.zone_id: float(r.population) for r in radios}
     base_attractors.update(inputs.attractors or {})
@@ -1798,6 +1889,22 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         "households_ubicados": len(places),
         "od_rows": sum(len(m) for m in (od or {}).values()),
     }
+    plan_activities: dict[str, int] = {}
+    plan_modes: dict[str, int] = {}
+    for plan in plans:
+        for element in plan.plan:
+            activity_type = getattr(element, "type", None)
+            if activity_type is not None:
+                plan_activities[activity_type] = \
+                    plan_activities.get(activity_type, 0) + 1
+                continue
+            mode = getattr(element, "mode", None)
+            if mode is not None:
+                plan_modes[mode] = plan_modes.get(mode, 0) + 1
+    building_sources: dict[str, int] = {}
+    for building in buildings:
+        building_sources[building.source] = \
+            building_sources.get(building.source, 0) + 1
     if not od:
         warnings.append(
             "Sin matriz OD: destinos por modelo gravitario "
@@ -1831,6 +1938,12 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
                       in spec_resolved.items()},
         "heights": dict(heights_report.height_sources)
         if heights_report is not None else {},
+        "plan_summary": {
+            "plans": len(plans),
+            "activities": plan_activities,
+            "modes": plan_modes,
+        },
+        "building_sources": building_sources,
     }
     if attractor_report is not None:
         report["attractors"] = attractor_report
diff --git a/plugin/qgis2matsim/qt_compat.py b/plugin/qgis2matsim/qt_compat.py
index f8649ca..752755e 100644
--- a/plugin/qgis2matsim/qt_compat.py
+++ b/plugin/qgis2matsim/qt_compat.py
@@ -22,7 +22,7 @@ trabaja con ``int``.
 
 from qgis.core import Qgis
 from qgis.PyQt.QtCore import QProcess, Qt
-from qgis.PyQt.QtWidgets import QDialog, QFrame
+from qgis.PyQt.QtWidgets import QDialog, QFrame, QMessageBox
 
 
 def _enum(owner, group, name):
@@ -62,6 +62,26 @@ ALIGN_VCENTER = _enum(Qt, "AlignmentFlag", "AlignVCenter")
 #: `QFrame.Shape.NoFrame` (PyQt6 exige la forma scoped).
 FRAME_NOFRAME = _enum(QFrame, "Shape", "NoFrame")
 
+# -- QMessageBox -------------------------------------------------------------
+def _standard_icon(kind):
+    """Enum/valor de `QMessageBox.Icon` como plano (PyQt5) o scoped (PyQt6)."""
+    holder = getattr(QMessageBox, "Icon", None)
+    return getattr(holder, kind) if holder is not None else getattr(
+        QMessageBox, kind)
+
+
+def _standard_button(name):
+    """Botón de `QMessageBox` como enum plano (PyQt5) o scoped (PyQt6)."""
+    holder = getattr(QMessageBox, "StandardButton", None)
+    return getattr(holder, name) if holder is not None else getattr(
+        QMessageBox, name)
+
+
+#: Alias públicos de los helpers (misma fuente única Qt5/Qt6).
+standard_icon = _standard_icon
+standard_button = _standard_button
+
+
 # -- Tamaño de diálogos ------------------------------------------------------
 #: Altura máxima común de los diálogos con contenido desplazable (OSM y
 #: asistente de herramientas). En laptops de 768–800 px el formulario completo
diff --git a/plugin_tests/test_population_actions.py b/plugin_tests/test_population_actions.py
index de72ccb..3e1a799 100644
--- a/plugin_tests/test_population_actions.py
+++ b/plugin_tests/test_population_actions.py
@@ -1158,11 +1158,12 @@ def test_globfp_unzip_cancelado_antes_del_swap_no_lo_comitea(
 
 def test_globfp_download_persists_last_shp_as_dialog_default(
         qgis_app, tmp_path, monkeypatch):
-    """El .shp concreto descargado (`last_shp`) es el default del diálogo.
+    """Prioridad del default GloBFP: manual guardado > `last_shp` > `last_dir`.
 
-    Aunque `last_dir` tenga 2 tiles (su resolución es ambigua ⇒ default "")
-    y haya un `globfp_shp` viejo guardado, `_restore_settings` usa
-    `last_shp`, lo pre-marca y la casilla queda habilitada.
+    `_restore_settings` respeta la selección manual persistida
+    (`globfp_shp`); sin ella usa el `.shp` concreto del último tile
+    descargado (`last_shp`), aunque `last_dir` tenga 2 tiles (ambiguo ⇒
+    default "").
     """
     import io
     import urllib.request
@@ -1201,8 +1202,504 @@ def test_globfp_download_persists_last_shp_as_dialog_default(
     (target / "tile_999" / "otro.shp").touch()
     assert pa.default_globfp_shp(settings) == ""
 
+    # selección manual guardada: pisa al last_shp del último tile
     dialog = pa.PopulationDialog(None, None, settings=settings)
-    assert dialog.globfpWidget.filePath() == last_shp
+    assert dialog.globfpWidget.filePath() == str(tmp_path / "viejo.shp")
     assert dialog.useGlobfp.isChecked()
-    assert dialog.useGlobfp.isEnabled()
     dialog.hide()
+    # sin selección manual guardada, el default es el .shp concreto del tile
+    del settings.values[pl.KEY_GLOBFP_SHP]
+    dialog2 = pa.PopulationDialog(None, None, settings=settings)
+    assert dialog2.globfpWidget.filePath() == last_shp
+    assert dialog2.useGlobfp.isChecked()
+    assert dialog2.useGlobfp.isEnabled()
+    dialog2.hide()
+
+
+# --------------------------------------------------------------------------- #
+# Ola 2: persistencia, UI, atribución y hardening de tareas
+# --------------------------------------------------------------------------- #
+
+class _FakeMessageBox:
+    """Captura texto/detalle del QMessageBox de `_show_done`."""
+
+    last = None
+
+    def __init__(self, parent=None):
+        self.icon = None
+        self.title = ""
+        self.text = ""
+        self.detailed = ""
+        self.executed = False
+        type(self).last = self
+
+    def setIcon(self, icon):
+        self.icon = icon
+
+    def setWindowTitle(self, title):
+        self.title = title
+
+    def setText(self, text):
+        self.text = text
+
+    def setDetailedText(self, detailed):
+        self.detailed = detailed
+
+    def exec(self):
+        self.executed = True
+        return 0
+
+
+def _pipeline_result(tmp_path, **overrides):
+    """Resultado real de `run_pipeline` con una radio y un edificio."""
+    inputs = pl.PopulationInputs(
+        radios=({"zone_id": "R1", "population": 10,
+                 "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))"},),
+        buildings=({"bid": "b1",
+                    "wkt": "POLYGON((10 10, 22 10, 22 22, 10 22, 10 10))",
+                    "height_m": 9.0, "source": "overture"},),
+        crs="EPSG:32719", out_dir=str(tmp_path), crs_confirmed=True)
+    result = pl.run_pipeline(inputs, rng_seed=None)
+    report = result["report"]
+    for key, value in overrides.items():
+        if key == "heights":
+            report["heights"] = dict(value)
+        elif key == "warnings":
+            report["warnings"] = list(value)
+        else:
+            report[key] = value
+    return result
+
+
+def test_show_done_report_sections_attribution_and_message(
+        qgis_app, tmp_path, monkeypatch):
+    out = tmp_path / "out"
+    out.mkdir()
+    result = _pipeline_result(
+        out, heights={"globfp": 2, "overture": 1},
+        warnings=["aviso uno", "aviso dos"])
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
+    dialog._show_done(result)
+    box = _FakeMessageBox.last
+    assert box is not None and box.executed
+    report_text = (out / "population_report.txt").read_text(
+        encoding="utf-8")
+    for expected in (
+            "Alturas:", "globfp: 2", "Atractores:",
+            "no aptos:", "descartados fuera de radios:",
+            "Filas OD:", "Planes y modos:", "home=", "work=",
+            "education=", "walk=", "car=",
+            "CC BY 4.0 (3D-GloBFP)", "Overture (ODbL)",
+            "Avisos: 2", "- aviso uno", "- aviso dos"):
+        assert expected in report_text, expected
+    assert "Avisos: 2" in box.text
+    assert "ver population_report.txt" in box.text
+    assert "CC BY 4.0 (3D-GloBFP)" in box.detailed
+    dialog.hide()
+
+
+def test_show_done_falls_back_to_xml_for_plan_and_mode_counts(
+        qgis_app, tmp_path, monkeypatch):
+    import gzip
+
+    out = tmp_path / "out_xml"
+    out.mkdir()
+    pop = out / "population.xml.gz"
+    xml = (
+        '<?xml version="1.0" encoding="UTF-8"?>\n'
+        '<population>\n'
+        '  <person id="p1"><plan selected="yes">'
+        '<activity type="home" x="0" y="0" end_time="08:00:00"/>'
+        '<leg mode="walk"/>'
+        '<activity type="work" x="1" y="1" end_time="16:00:00"/>'
+        '<leg mode="walk"/>'
+        '<activity type="home" x="0" y="0"/>'
+        '</plan></person>\n'
+        '</population>\n')
+    with gzip.open(pop, "wt", encoding="utf-8") as fh:
+        fh.write(xml)
+    result = {
+        "population_path": str(pop),
+        "report": {
+            "counts": {"radios": 1, "buildings_apt": 1, "households": 1,
+                       "persons": 1, "plans": 1, "od_rows": 0},
+            "allocation": {"buildings_not_apt": 0,
+                           "buildings_discarded": 0},
+            "heights": {},
+            "warnings": [],
+        },
+    }
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
+    dialog._show_done(result)
+    report_text = (out / "population_report.txt").read_text(
+        encoding="utf-8")
+    assert "- planes: 1" in report_text
+    assert "home=2, work=1, education=0" in report_text
+    assert "walk=2, car=0" in report_text
+    assert "CC BY 4.0 (3D-GloBFP)" not in report_text
+    assert "Overture (ODbL)" not in report_text
+    assert "Avisos: 0" in _FakeMessageBox.last.text
+    dialog.hide()
+
+
+def test_show_done_omits_report_reference_when_write_fails(
+        qgis_app, tmp_path, monkeypatch):
+    missing_dir = tmp_path / "no_existe"
+    result = {
+        "population_path": str(missing_dir / "population.xml.gz"),
+        "report": {
+            "counts": {"radios": 1, "buildings_apt": 1, "households": 1,
+                       "persons": 1, "plans": 1, "od_rows": 0},
+            "allocation": {"buildings_not_apt": 0,
+                           "buildings_discarded": 0},
+            "warnings": ["un aviso"],
+        },
+    }
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
+    dialog._show_done(result)
+    box = _FakeMessageBox.last
+    assert "Avisos: 1" in box.text
+    assert "ver population_report.txt" not in box.text
+    assert not (missing_dir / "population_report.txt").exists()
+    dialog.hide()
+
+
+def test_extract_buildings_source_field_controls_overture_attribution(
+        qgis_app, tmp_path, monkeypatch):
+    """Sólo `source="overture"` en la capa habilita la atribución ODbL."""
+    QgsProject.instance().setCrs(
+        QgsCoordinateReferenceSystem("EPSG:32719"))
+    bld_overture = _layer_with_fields("bld_overture", [
+        ("source", QVariant.String)])
+    _add_poly(bld_overture, 10.0, 10.0, ["overture"], width=12, height=12)
+    bld_other = _layer_with_fields("bld_other", [
+        ("source", QVariant.String)])
+    _add_poly(bld_other, 10.0, 10.0, ["osm"], width=12, height=12)
+    bld_none = _layer_with_fields("bld_none", [
+        ("altura", QVariant.Double)])
+    _add_poly(bld_none, 10.0, 10.0, [9.0], width=12, height=12)
+
+    rows_over, _ = pa.extract_buildings(
+        bld_overture, height_field="", floors_field="")
+    rows_other, _ = pa.extract_buildings(
+        bld_other, height_field="", floors_field="")
+    rows_none, _ = pa.extract_buildings(
+        bld_none, height_field="", floors_field="")
+    assert rows_over[0]["source"] == "overture"
+    assert rows_other[0]["source"] == "user"
+    assert rows_none[0]["source"] == "user"
+
+    radio = {
+        "zone_id": "R1", "population": 10,
+        "wkt": "POLYGON((0 0, 500 0, 500 500, 0 500, 0 0))",
+    }
+
+    def run_with(rows, out):
+        inputs = pl.PopulationInputs(
+            radios=(radio,), buildings=tuple(rows), crs="EPSG:32719",
+            out_dir=str(out), crs_confirmed=True)
+        return pl.run_pipeline(inputs, rng_seed=None)
+
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    monkeypatch.setattr(pa, "QMessageBox", _FakeMessageBox)
+    out_over = tmp_path / "out_over"
+    out_over.mkdir()
+    dialog._show_done(run_with(rows_over, out_over))
+    text_over = (out_over / "population_report.txt").read_text(
+        encoding="utf-8")
+    assert "Overture (ODbL)" in text_over
+
+    out_none = tmp_path / "out_none"
+    out_none.mkdir()
+    result_none = run_with(rows_none, out_none)
+    result_none["report"]["heights"] = {"globfp": 1}
+    dialog._show_done(result_none)
+    text_none = (out_none / "population_report.txt").read_text(
+        encoding="utf-8")
+    assert "Overture (ODbL)" not in text_none
+    assert "CC BY 4.0 (3D-GloBFP)" in text_none
+    dialog.hide()
+
+
+def test_qt_compat_standard_helpers_are_public_single_source(qgis_app):
+    from qgis2matsim import eqasim_actions as ea
+    from qgis2matsim import qt_compat
+
+    assert qt_compat._standard_icon is qt_compat.standard_icon
+    assert qt_compat._standard_button is qt_compat.standard_button
+    assert pa.standard_icon is qt_compat.standard_icon
+    assert pa.standard_button is qt_compat.standard_button
+    assert ea.standard_button is qt_compat.standard_button
+    assert ea._standard_button is qt_compat.standard_button
+    assert qt_compat.standard_icon("Information")
+    assert qt_compat.standard_button("Yes") != qt_compat.standard_button("No")
+
+
+def test_attractors_layer_change_guard_ignores_duplicate_signal(qgis_app):
+    layer = _layer_with_fields("atr_guard", [
+        ("cat", QVariant.String), ("cap", QVariant.Double)])
+    QgsProject.instance().addMapLayer(layer)
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    try:
+        idx = dialog.attractorsCombo.findText(layer.name())
+        assert idx >= 0
+        dialog.attractorsCombo.setCurrentIndex(idx)
+        assert dialog._last_attractors_layer is layer
+        dialog.attractorCategoryField.setField("cap")
+        # segundo disparo para la MISMA capa: no re-ancla ni pisa el campo
+        dialog._on_attractors_layer_changed(layer)
+        assert dialog.attractorCategoryField.currentField() == "cap"
+    finally:
+        dialog.hide()
+        QgsProject.instance().removeMapLayer(layer.id())
+
+
+def test_globfp_dialog_headless_submit_runs_callbacks(
+        qgis_app, tmp_path, monkeypatch):
+    class _FakeTask:
+        fallo = False
+
+        def __init__(self, *args, **kwargs):
+            self.shp_paths = [str(tmp_path / "tile.shp")]
+            self.finished_with = None
+
+        def run(self):
+            return not type(self).fallo
+
+        def finished(self, result):
+            self.finished_with = result
+
+    monkeypatch.setattr(pa, "GlobfpDownloadTask", _FakeTask)
+    dialog = pa.GlobfpDialog(None, None, settings=_FakeSettings())
+    calls = []
+    dialog._on_done = lambda: calls.append("done")
+    dialog._on_fail = lambda: calls.append("fail")
+    dialog.dirWidget.setFilePath(str(tmp_path))
+    dialog._submit((-60.5, -33.7, -60.1, -33.0))
+    assert calls == ["done"]
+    dialog.task = None
+    _FakeTask.fallo = True
+    dialog._submit((-60.5, -33.7, -60.1, -33.0))
+    assert calls == ["done", "fail"]
+    dialog.hide()
+
+
+def test_globfp_dialog_done_message_points_to_dialog_field(
+        qgis_app, tmp_path, monkeypatch):
+    dialog = pa.GlobfpDialog(None, None, settings=_FakeSettings())
+
+    class _FakeTask:
+        shp_paths = [str(tmp_path / "tile.shp")]
+
+    dialog.task = _FakeTask()
+    shown = []
+    monkeypatch.setattr(
+        pa.QMessageBox, "information",
+        staticmethod(lambda parent, title, text: shown.append(text)))
+    dialog._on_done()
+    assert shown
+    assert "Alturas 3D-GloBFP (.shp, opcional)" in shown[0]
+    dialog.hide()
+
+
+def test_population_dialog_button_text_and_fast_field_validation(
+        qgis_app, tmp_path, monkeypatch):
+    QgsProject.instance().setCrs(QgsCoordinateReferenceSystem("EPSG:32719"))
+    radios = _layer_with_fields("radios_fast", [
+        ("id", QVariant.String), ("pob", QVariant.Int)])
+    _add_poly(radios, 0.0, 0.0, ["R1", 10])
+    buildings = _layer_with_fields("buildings_fast", [
+        ("bid", QVariant.String)])
+    _add_poly(buildings, 10.0, 10.0, ["B1"])
+    QgsProject.instance().addMapLayer(radios)
+    QgsProject.instance().addMapLayer(buildings)
+    called = []
+
+    def fake_extract_radios(*args, **kwargs):
+        called.append(True)
+        return [], {}, []
+
+    monkeypatch.setattr(pa, "extract_radios", fake_extract_radios)
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    try:
+        assert dialog.okButton.text() == "Generar población"
+        dialog.radiosCombo.setLayer(radios)
+        dialog.buildingsCombo.setLayer(buildings)
+        dialog.crsConfirm.setChecked(True)
+        dialog.outWidget.setFilePath(str(tmp_path))
+        dialog.zoneField.setField("")
+        dialog.populationField.setField("pob")
+        with pytest.raises(pl.PopulationError, match="zone id"):
+            dialog._build_inputs()
+        assert called == []
+        dialog.zoneField.setField("id")
+        dialog.populationField.setField("")
+        with pytest.raises(pl.PopulationError, match="población"):
+            dialog._build_inputs()
+        assert called == []
+        dialog.hide()
+    finally:
+        QgsProject.instance().removeMapLayer(radios.id())
+        QgsProject.instance().removeMapLayer(buildings.id())
+
+
+def test_callback_task_detach_skips_callbacks(qgis_app):
+    from qgis2matsim.plugin_tasks import _CallbackTask
+
+    done, failed = [], []
+    task = _CallbackTask("prueba", lambda: 42,
+                         done.append, failed.append)
+    task.detach()
+    assert task.run() is True
+    task.finished(True)
+    assert done == [] and failed == []
+
+
+def test_population_dialog_shutdown_uses_public_detach_and_cancel(qgis_app):
+    class _FakeTask:
+        detach_called = False
+        cancel_called = False
+
+        def detach(self):
+            self.detach_called = True
+
+        def cancel(self):
+            self.cancel_called = True
+
+    dialog = pa.PopulationDialog(None, None, settings=_FakeSettings())
+    fake = _FakeTask()
+    dialog.task = fake
+    dialog.shutdown()
+    assert fake.detach_called and fake.cancel_called
+    assert dialog.task is None
+    dialog.hide()
+
+
+def test_globfp_run_logs_outside_worker(qgis_app, tmp_path, monkeypatch):
+    logs = []
+    monkeypatch.setattr(
+        pa.QgsMessageLog, "logMessage",
+        staticmethod(lambda *args, **kwargs: logs.append(args)))
+
+    def boom(*_args, **_kwargs):
+        raise RuntimeError("red caída")
+
+    monkeypatch.setattr(pa, "cached_globfp_index", boom)
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    assert task.run() is False
+    assert logs == []  # worker sin QgsMessageLog
+    assert "red caída" in task.error_msg
+    task.finished(False)
+    assert logs and "falló" in logs[0][0]
+
+
+def test_globfp_rejects_bad_url_before_network_and_cached_local(
+        qgis_app, tmp_path, monkeypatch):
+    import json
+    import urllib.request
+
+    opened = []
+    monkeypatch.setattr(
+        urllib.request, "urlopen",
+        lambda *args, **kwargs: opened.append(args) or (_ for _ in ()).throw(
+            AssertionError("no debió abrir la URL")))
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    with pytest.raises(pl.PopulationError, match="URL de descarga"):
+        task._download(
+            "http://ndownloader.figshare.com/files/1",
+            str(tmp_path / "tile.zip"))
+    assert opened == []
+    # caché local manipulada: se valida antes de consultar la red
+    cache_dir = tmp_path / "cache"
+    cache_dir.mkdir()
+    (cache_dir / "globfp_index.json").write_text(json.dumps([{
+        "name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+        "download_url": "https://evil.example/files/1", "size": 1,
+    }]), encoding="utf-8")
+
+    def must_not_fetch(*_args, **_kwargs):
+        raise AssertionError("no debió consultar la red")
+
+    monkeypatch.setattr(pl, "fetch_globfp_index", must_not_fetch)
+    task2 = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path / "out"),
+        cache_dir=str(cache_dir))
+    assert task2.run() is False
+    assert "host no permitido" in task2.error_msg or \
+        "URL de descarga" in task2.error_msg
+    assert opened == []
+
+
+def test_globfp_download_validates_size_with_tolerance(
+        qgis_app, tmp_path, monkeypatch):
+    import io
+    import urllib.request
+    import zipfile as zf
+
+    buffer = io.BytesIO()
+    with zf.ZipFile(buffer, "w") as archive:
+        archive.writestr("tile_373.shp", b"shp")
+    payload = buffer.getvalue()
+    listing = [{"name": "373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+                "download_url": "https://ndownloader.figshare.com/files/1",
+                "size": len(payload) + 50_000}]
+    monkeypatch.setattr(pl, "fetch_globfp_index",
+                        lambda ids=None, timeout=60.0: listing)
+    monkeypatch.setattr(
+        urllib.request, "urlopen",
+        lambda request, timeout=60: _FakeResponse(payload, []))
+    target = tmp_path / "download"
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(target),
+        cache_dir=str(tmp_path / "cache1"))
+    assert task.run() is False
+    assert "tamaño" in task.error_msg and "bytes" in task.error_msg
+    assert not (target / "globfp_373.zip").exists()
+
+    listing[0]["size"] = len(payload) + 500  # dentro de la tolerancia (1 KiB)
+    target2 = tmp_path / "download2"
+    task2 = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(target2),
+        cache_dir=str(tmp_path / "cache2"))
+    ok = task2.run()
+    assert ok, task2.error_msg
+    assert task2.shp_paths
+
+
+def test_globfp_unzip_limits_and_extension_filter(
+        qgis_app, tmp_path, monkeypatch):
+    zip_path = _small_zip(tmp_path / "tile.zip",
+                          ("a.shp", "a.dbf", "a.shx", "a.prj", "a.cpg",
+                           "README.txt", "payload.exe"))
+    task = pa.GlobfpDownloadTask(
+        (-60.5, -33.7, -60.1, -33.0), str(tmp_path))
+    target = tmp_path / "tile_373"
+    result = task._unzip(zip_path, str(target))
+    assert [os.path.basename(p) for p in result] == ["a.shp"]
+    assert sorted(p.name for p in target.iterdir()) == [
+        "a.cpg", "a.dbf", "a.prj", "a.shp", "a.shx"]
+    assert not (target / "README.txt").exists()
+    assert not (target / "payload.exe").exists()
+
+    # demasiados miembros → error de zip bomb
+    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_FILES", 2)
+    with pytest.raises(pl.PopulationError, match="miembros"):
+        task._unzip(zip_path, str(tmp_path / "tile_otro"))
+    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_FILES", 500)
+    # tamaño descomprimido excesivo → error de zip bomb
+    monkeypatch.setattr(pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES", 3)
+    with pytest.raises(pl.PopulationError, match="descomprimido"):
+        task._unzip(zip_path, str(tmp_path / "tile_otro2"))
+    monkeypatch.setattr(
+        pa, "GLOBFP_ZIP_MAX_TOTAL_UNCOMPRESSED_BYTES",
+        2 * 1024 * 1024 * 1024)
+    # sin .shp (solo extensiones ignoradas) → error accionable existente
+    no_shp = _small_zip(tmp_path / "nosshp.zip",
+                        ("README.txt", "payload.exe"))
+    with pytest.raises(pl.PopulationError, match="no contiene un .shp"):
+        task._unzip(no_shp, str(tmp_path / "tile_sin_shp"))
diff --git a/src/matsimkit/activity_assignment.py b/src/matsimkit/activity_assignment.py
index 3736ef9..6a64eb8 100644
--- a/src/matsimkit/activity_assignment.py
+++ b/src/matsimkit/activity_assignment.py
@@ -404,6 +404,13 @@ def load_households_csv(hh_csv: str, persons_csv: str, *,
     norm_header = [_normalize_header(c) for c in header]
     age_idx = norm_header.index("age") if "age" in norm_header else None
     sex_idx = norm_header.index("sex") if "sex" in norm_header else None
+    # Columnas canónicas booleanas: búsqueda case-insensitive (misma
+    # normalización que age/sex), conservando en `draft_attributes` los
+    # nombres crudos del encabezado.
+    employed_idx = (
+        norm_header.index("employed") if "employed" in norm_header else None)
+    student_idx = (
+        norm_header.index("isstudent") if "isstudent" in norm_header else None)
     fixed = {p_id, p_hh}
     if age_idx is not None:
         fixed.add(age_idx)
@@ -436,10 +443,16 @@ def load_households_csv(hh_csv: str, persons_csv: str, *,
         sex = row[sex_idx].strip() or None if sex_idx is not None else None
         draft_attributes = {
             header[i]: row[i].strip() if i < len(row) else "" for i, _ in extra}
+        employed_raw = (
+            row[employed_idx]
+            if employed_idx is not None and employed_idx < len(row) else "")
+        student_raw = (
+            row[student_idx]
+            if student_idx is not None and student_idx < len(row) else "")
         households[hh_ref].append(PersonDraft(
             pid=pid, age=age, sex=sex,
-            employed=_parse_flag(draft_attributes.get("employed", "")),
-            is_student=_parse_flag(draft_attributes.get("is_student", "")),
+            employed=_parse_flag(employed_raw),
+            is_student=_parse_flag(student_raw),
             draft_attributes=draft_attributes))
     return households
 
@@ -468,7 +481,10 @@ def _gravity_zones(origin: str, purpose: str, *,
 
     `attractors` es `{zona: atractor}` (población por defecto): una zona sin
     entrada pesa 0. Si TODOS los atractores son ≤ 0 → pesos uniformes. Zonas
-    sin punto en `zone_points` se excluyen (no hay distancia).
+    sin punto en `zone_points` se excluyen (no hay distancia). Un atractor
+    no finito (NaN/Inf) es error accionable: se valida aquí, ANTES de
+    consumir RNG, para que el camino cacheado y el de referencia fallen
+    igual con pesos inválidos.
     """
     candidates = [z for z in zones if z != origin and z in zone_points]
     if not candidates:
@@ -476,7 +492,14 @@ def _gravity_zones(origin: str, purpose: str, *,
     if attractors is None:
         weights = [1.0] * len(candidates)
         return list(zip(candidates, weights))
-    attractions = [float(attractors.get(z, 0.0) or 0.0) for z in candidates]
+    attractions = []
+    for z in candidates:
+        a = float(attractors.get(z, 0.0) or 0.0)
+        if not math.isfinite(a):
+            raise ActivityAssignmentError(
+                f"atractor no finito ({a!r}) para la zona '{z}': revisá los "
+                "pesos de atractores (deben ser números finitos).")
+        attractions.append(a)
     if all(a <= 0.0 for a in attractions):
         weights = [1.0] * len(candidates)
     else:
@@ -665,7 +688,16 @@ def _parse_clock(text: str) -> int:
 
 
 def _fmt_clock(seconds: int) -> str:
-    seconds %= 24 * 3600
+    """Segundos desde medianoche → ``HH:MM:SS`` SIN envolver módulo 24.
+
+    Decisión documentada: un fin de actividad que cruza medianoche
+    (``departure + duration >= 24:00:00``) se emite tal cual (p. ej.
+    ``24:00:00`` o ``27:30:00``) porque MATSim admite horas ≥ 24 en los
+    ``end_time``; envolverlo a ``00:00:00``/``03:30:00`` haría que el plan
+    pareciera terminar antes de salir del hogar. La salida del hogar sigue
+    acotada a la mañana (<= 11:00), así que el orden temporal se conserva.
+    """
+    seconds = int(seconds)
     return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"
 
 
@@ -693,6 +725,10 @@ def draw_end_times(purpose: str, typicals: Mapping[str, str] | None = None,
     (NO valores derivados del config.xml); pasar los `typicalDuration`
     reales del config (misma lectura que `population_times._typical_durations`)
     es responsabilidad del caller.
+
+    Horas: el ``end_time`` de la actividad puede llegar a ``24:00:00`` o más
+    si salida + duración cruza medianoche; se emite sin envolver (MATSim lo
+    admite; ver `_fmt_clock`).
     """
     duration = _parse_clock((typicals or DEFAULT_TYPICALS).get(
         purpose, DEFAULT_TYPICALS.get(purpose, "08:00:00")))
diff --git a/src/matsimkit/building_localization.py b/src/matsimkit/building_localization.py
index c1cc3a7..f235c0b 100644
--- a/src/matsimkit/building_localization.py
+++ b/src/matsimkit/building_localization.py
@@ -599,8 +599,10 @@ def allocate_households(
     proporcional al peso** (conserva el total de la zona EXACTO; los conteos
     por edificio quedan a ±1 del ideal). Con `rng`, el arranque u del muestreo
     y la dirección del jitter salen del rng (reproducibles); con rng=None todo
-    es determinista y sin jitter. Los ids de zona sin placements en `alloc`
-    levantan ValueError accionable.
+    es determinista y sin jitter. Si la suma de pesos de la zona es ≤ 0, los
+    hogares se reparten UNIFORMEMENTE entre sus edificios (nunca todos al
+    último). Los ids de zona sin placements en `alloc` levantan ValueError
+    accionable.
     """
     by_zone: dict[str, list[BuildingPlacement]] = {}
     for p in alloc.placements:
@@ -621,6 +623,12 @@ def allocate_households(
             acc += p.weight
             cum.append(acc)
         wsum = acc
+        if wsum <= 0.0:
+            # Sin pesos positivos (p. ej. placements de peso 0): reparto
+            # UNIFORME entre los edificios de la zona; con cum=[0,...] el
+            # muestreo sistemático caía siempre en el último edificio.
+            cum = [float(i) for i in range(1, len(bps) + 1)]
+            wsum = float(len(bps))
         u = rng.random() if rng is not None else 0.0
         n = len(hh_ids)
         for j, hh in enumerate(hh_ids):
diff --git a/tests/test_activity_assignment.py b/tests/test_activity_assignment.py
index 8e13183..2c7b6f4 100644
--- a/tests/test_activity_assignment.py
+++ b/tests/test_activity_assignment.py
@@ -992,3 +992,58 @@ def test_scale_10k_households_x2_under_5s():
     elapsed = time.perf_counter() - t0
     assert len(plans) == 20_000
     assert elapsed < 5.0, elapsed
+
+
+# --------------------------------------------------------------------------- #
+# Ola 2: validaciones defensivas y compatibilidad CSV/horarios
+# --------------------------------------------------------------------------- #
+
+@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
+def test_gravity_non_finite_attractor_rejected_without_rng_consumption(bad):
+    from matsimkit import activity_assignment as aa
+
+    with pytest.raises(ActivityAssignmentError, match="R02"):
+        aa._gravity_zones(
+            "R01", "work", zones=["R01", "R02"],
+            attractors={"R01": 1.0, "R02": bad}, zone_points=ZONES,
+            d0_m=5_000.0)
+    rng = random.Random(17)
+    before = rng.getstate()
+    with pytest.raises(ActivityAssignmentError, match="R02"):
+        assign_destinations(
+            [_place()], _households(), zone_points=ZONES,
+            attractors={"R01": 1.0, "R02": bad, "R03": 1.0}, rng=rng)
+    assert rng.getstate() == before
+
+
+def test_load_households_csv_case_insensitive_boolean_columns(tmp_path):
+    hh = tmp_path / "hh.csv"
+    hh.write_text(
+        "Household_ID;Zone_ID;Size\nhh1;R01;2\n", encoding="utf-8")
+    pp = tmp_path / "persons.csv"
+    pp.write_text(
+        "Person_ID;Household_ID;Age;Sex;Employed;IS_STUDENT\n"
+        "p1;hh1;40;f;YES;no\n"
+        "p2;hh1;12;m;0;TRUE\n", encoding="utf-8")
+    households = load_households_csv(str(hh), str(pp))
+    p1, p2 = households["hh1"]
+    assert p1.employed and not p1.is_student
+    assert not p2.employed and p2.is_student
+    assert p1.draft_attributes["Employed"] == "YES"
+    assert p2.draft_attributes["IS_STUDENT"] == "TRUE"
+
+
+def test_fmt_clock_keeps_hours_ge_24_when_activity_crosses_midnight():
+    from matsimkit.activity_assignment import _fmt_clock
+
+    assert _fmt_clock(24 * 3600) == "24:00:00"
+    assert _fmt_clock(25 * 3600 + 30 * 60) == "25:30:00"
+    end, dep = draw_end_times(
+        "work", {"work": "20:00:00", "education": "06:00:00"},
+        dep_time="07:30:00")
+    assert (end, dep) == ("27:30:00", "07:30:00")
+    end_rng, dep_rng = draw_end_times(
+        "work", {"work": "20:00:00", "education": "06:00:00"},
+        random.Random(2))
+    assert int(end_rng.split(":")[0]) >= 24
+    assert dep_rng < end_rng
diff --git a/tests/test_building_localization.py b/tests/test_building_localization.py
index 96b1aba..03c3dc7 100644
--- a/tests/test_building_localization.py
+++ b/tests/test_building_localization.py
@@ -480,3 +480,21 @@ def test_load_buildings_height_null_fallback(tmp_path):
     (bs,) = load_buildings_geojson(str(path))
     assert bs.bid == "b1" and bs.height_m == 9.0
     assert floors_of(bs) == 3
+
+
+def test_allocate_households_zero_weights_are_uniform_not_last():
+    from collections import Counter
+
+    from matsimkit.building_localization import (
+        AllocationReport, AllocationResult, BuildingPlacement)
+
+    placements = (
+        BuildingPlacement("b1", "R1", 1, 0.0, 0.0, 0.0),
+        BuildingPlacement("b2", "R1", 1, 10.0, 0.0, 0.0),
+    )
+    alloc = AllocationResult(
+        placements,
+        AllocationReport(persons_assigned=2, buildings_with_population=2))
+    hh = {"R1": [f"h{i}" for i in range(4)]}
+    places = allocate_households(alloc, hh)
+    assert Counter(p.building_id for p in places) == {"b1": 2, "b2": 2}
diff --git a/tests/test_population_logic.py b/tests/test_population_logic.py
index 857c46c..001e1b3 100644
--- a/tests/test_population_logic.py
+++ b/tests/test_population_logic.py
@@ -437,7 +437,7 @@ def test_build_control_zones_partial_zone_dim_uses_uniform():
         "variables": partial})()
     zones = pl.build_control_zones([radio], resolved)
     zone = zones[0]
-    assert zone.total_households == 40  # fallback población/2.8, no suma 5
+    assert zone.total_households == 40  # fallback población/2.5, no suma 5
     marg = zone.marginals["hh_size"]
     assert set(marg) == set(hh_spec["categories"])
     assert sum(marg.values()) == 40
@@ -675,8 +675,10 @@ def test_globfp_known_tile_373():
 
 def test_globfp_prefers_largest_overlap_and_rejects_disjoint():
     index = pl.parse_globfp_index([
-        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip", "u373"),
-        _tile("372_-65.0_-35.0_-62.5_-32.5_AR.zip", "u372"),
+        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+              "https://ndownloader.figshare.com/files/373"),
+        _tile("372_-65.0_-35.0_-62.5_-32.5_AR.zip",
+              "https://ndownloader.figshare.com/files/372"),
     ])
     # el bbox cae íntegro en 373: ese gana aunque 372 sea de id menor
     assert pl.globfp_tile_for_bbox((-61.0, -33.7, -60.5, -33.0), index)[0] \
@@ -691,7 +693,8 @@ def test_parse_globfp_index_skips_non_tiles():
     index = pl.parse_globfp_index([
         {"name": "readme.txt", "download_url": "x", "size": 1},
         {"name": "malo.zip", "download_url": "x", "size": 1},
-        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip", "u"),
+        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+              "https://ndownloader.figshare.com/files/373"),
     ])
     assert list(index) == ["373_-61.25_-33.75_-60.0_-32.5_AR.zip"]
 
@@ -781,8 +784,10 @@ def test_validate_bbox_rules():
 
 def test_globfp_parse_skips_malformed_and_tie_breaks_by_grid_id():
     index = pl.parse_globfp_index([
-        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip", "u373"),
-        _tile("99_-61.25_-33.75_-60.0_-32.5_AR.zip", "u99"),
+        _tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+              "https://ndownloader.figshare.com/files/373"),
+        _tile("99_-61.25_-33.75_-60.0_-32.5_AR.zip",
+              "https://ndownloader.figshare.com/files/99"),
         {"name": "world_grid.zip", "download_url": "x", "size": 1},
         {"name": "readme.txt", "download_url": "x", "size": 1},
         {"name": "malo_de_verdad.zip", "download_url": "x", "size": 1},
@@ -796,7 +801,7 @@ def test_globfp_parse_skips_malformed_and_tie_breaks_by_grid_id():
     # solapamiento idéntico (bbox idéntico): gana el grid_id numérico MENOR
     gid, url = pl.globfp_tile_for_bbox((-61.0, -33.5, -60.5, -33.0), index)
     assert gid == 99
-    assert url == "u99"
+    assert url == "https://ndownloader.figshare.com/files/99"
 
 
 def test_cached_globfp_index_roundtrip(tmp_path, monkeypatch):
@@ -805,7 +810,8 @@ def test_cached_globfp_index_roundtrip(tmp_path, monkeypatch):
 
     def fake_fetch(article_ids, timeout=60.0):
         calls.append(list(article_ids))
-        return [_tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip", "u373")]
+        return [_tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+                      "https://ndownloader.figshare.com/files/373")]
 
     monkeypatch.setattr(pl, "fetch_globfp_index", fake_fetch)
     cache_dir = str(tmp_path / "cache")
@@ -1383,3 +1389,188 @@ def test_reproject_globfp_records_nan_coordinates_raise():
             pl.reproject_globfp_records([record], "EPSG:4326", CRS)
     finally:
         mk_crs.set_backend(None)   # restaura el default (pyproj) del suite
+
+
+# --------------------------------------------------------------------------- #
+# Ola 2: validaciones defensivas y hardening GloBFP
+# --------------------------------------------------------------------------- #
+
+@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
+def test_radios_from_dicts_rejects_non_finite_variables(bad):
+    rows = [_radio("R1", 0.0, 0.0, 10, variables={"PERSONA_X": bad})]
+    with pytest.raises(pl.PopulationError) as exc:
+        pl._radios_from_dicts(rows)
+    msg = str(exc.value)
+    assert "R1" in msg and "PERSONA_X" in msg and "finito" in msg
+
+
+def test_build_control_zones_negative_marginals_warn():
+    spec = [{
+        "name": "employed",
+        "table": "persons",
+        "categories": ("yes", "no"),
+        "variables": {"yes": "OCUP", "no": "NO_OCUP"},
+    }]
+    _, resolved = pl.build_dims_from_variables({}, spec)
+
+    def radio(variables):
+        return type("R", (), {
+            "zone_id": "R1", "population": 100, "households": 10,
+            "variables": variables})()
+
+    notes = []
+    zones = pl.build_control_zones(
+        [radio({"OCUP": -3, "NO_OCUP": 4})], resolved, notes=notes)
+    assert zones[0].marginals["employed"] == {"yes": 0, "no": 4}
+    assert notes == [
+        "marginal 'employed/yes' (-3) es negativo: se acota a 0"]
+
+
+def test_run_pipeline_od_mode_without_csv_message(tmp_path):
+    inputs = _inputs(tmp_path, mode="od", od_csv="")
+    with pytest.raises(pl.PopulationError) as exc:
+        pl.run_pipeline(inputs)
+    assert str(exc.value) == (
+        "Modo 'od': falta la ruta del CSV de matriz OD.")
+
+
+@pytest.mark.parametrize("failure", ["dump", "replace"])
+def test_cached_globfp_index_cleans_tmp_on_write_failure(
+        tmp_path, monkeypatch, failure):
+    def fake_fetch(article_ids, timeout=60.0):
+        return [_tile("373_-61.25_-33.75_-60.0_-32.5_AR.zip",
+                      "https://ndownloader.figshare.com/files/373")]
+
+    monkeypatch.setattr(pl, "fetch_globfp_index", fake_fetch)
+    if failure == "dump":
+        def boom(*_args, **_kwargs):
+            raise OSError("disco lleno")
+        monkeypatch.setattr(pl.json, "dump", boom)
+    else:
+        def boom(*_args, **_kwargs):
+            raise OSError("replace falló")
+        monkeypatch.setattr(pl.os, "replace", boom)
+    cache_dir = tmp_path / "cache"
+    index = pl.cached_globfp_index(str(cache_dir))
+    assert "373_-61.25_-33.75_-60.0_-32.5_AR.zip" in index
+    assert not os.path.exists(pl.globfp_cache_path(str(cache_dir)))
+    leftovers = [p.name for p in cache_dir.iterdir()] \
+        if cache_dir.is_dir() else []
+    assert leftovers == []
+
+
+def test_reproject_rejects_short_bulk_result():
+    import shapely
+    from matsimkit import crs as mk_crs
+
+    class _ShortBulkBackend:
+        name = "short-bulk-stub"
+
+        def transform(self, x, y, src, dst):
+            return (x, y)
+
+        def transform_points(self, src, dst, points):
+            return list(points)[:-1]
+
+        def epsg_of(self, crs):
+            return None
+
+        def to_wkt(self, crs):
+            return ""
+
+    poly = shapely.Polygon(
+        [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)])
+    record = pl.GlobfpRecord("short", poly, 9.0)
+    mk_crs.set_backend(_ShortBulkBackend())
+    try:
+        with pytest.raises(pl.PopulationError) as exc:
+            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
+    finally:
+        mk_crs.set_backend(None)
+    msg = str(exc.value)
+    assert "4 coordenadas" in msg and "5 vértices" in msg
+
+
+def test_reproject_rejects_geometry_collection_without_polygons():
+    import shapely
+    from matsimkit import crs as mk_crs
+
+    class _IdentityBackend:
+        name = "identity-stub"
+
+        def transform(self, x, y, src, dst):
+            return (x, y)
+
+        def epsg_of(self, crs):
+            return None
+
+        def to_wkt(self, crs):
+            return ""
+
+    collection = shapely.GeometryCollection([
+        shapely.LineString([(0.0, 0.0), (1.0, 1.0)])])
+    record = pl.GlobfpRecord("solo-lineas", collection, 5.0)
+    mk_crs.set_backend(_IdentityBackend())
+    try:
+        with pytest.raises(pl.PopulationError) as exc:
+            pl.reproject_globfp_records([record], "EPSG:4326", CRS)
+    finally:
+        mk_crs.set_backend(None)
+    msg = str(exc.value)
+    assert "solo-lineas" in msg and "GeometryCollection" in msg
+
+
+def test_parse_globfp_index_validates_download_url():
+    assert "ndownloader.figshare.com" in pl.GLOBFP_ALLOWED_HOSTS
+    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"
+    for bad_url in (
+            "http://ndownloader.figshare.com/files/1",
+            "https://evil.example/files/1",
+            "ftp://figshare.com/files/1"):
+        with pytest.raises(pl.PopulationError, match="URL de descarga"):
+            pl.parse_globfp_index([_tile(tile, bad_url)])
+    good = pl.parse_globfp_index([
+        _tile(tile, "https://figshare.com/ndownloader/files/1")])
+    assert good[tile]["url"] == "https://figshare.com/ndownloader/files/1"
+
+
+def test_validate_globfp_download_url_malformed_raises_population_error():
+    with pytest.raises(pl.PopulationError) as exc:
+        pl.validate_globfp_download_url("https://[::1")
+    assert "https://[::1" in str(exc.value)
+    assert type(exc.value) is pl.PopulationError
+
+
+def test_cached_globfp_index_does_not_cache_invalid_remote_index(
+        tmp_path, monkeypatch):
+    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"
+
+    def fake_fetch(article_ids, timeout=60.0):
+        return [_tile(tile, "https://evil.example/files/1")]
+
+    monkeypatch.setattr(pl, "fetch_globfp_index", fake_fetch)
+    cache_dir = tmp_path / "cache"
+    with pytest.raises(pl.PopulationError, match="URL de descarga"):
+        pl.cached_globfp_index(str(cache_dir))
+    assert not os.path.exists(pl.globfp_cache_path(str(cache_dir)))
+    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []
+
+
+def test_cached_globfp_index_rejects_invalid_cached_url(
+        tmp_path, monkeypatch):
+    import json
+
+    cache_dir = tmp_path / "cache"
+    cache_dir.mkdir()
+    tile = "373_-61.25_-33.75_-60.0_-32.5_AR.zip"
+    pl.globfp_cache_path(str(cache_dir))
+    (cache_dir / "globfp_index.json").write_text(
+        json.dumps([_tile(tile, "http://evil.example/files/1")]),
+        encoding="utf-8")
+
+    def must_not_fetch(*_args, **_kwargs):
+        raise AssertionError("no debió consultar la red con caché inválida")
+
+    monkeypatch.setattr(pl, "fetch_globfp_index", must_not_fetch)
+    with pytest.raises(pl.PopulationError, match="URL de descarga"):
+        pl.cached_globfp_index(str(cache_dir))
```

### 4.3 Ola 3 — `301002a`

```diff
commit 301002a9a37277d99a773c6751f8f092adfbb1b1
Author: cesarisidori <cesarisidori@gmail.com>
Date:   Sat Dec 19 03:22:50 2026 -0300

    Ola 3 remediación: STRtree en atractores, GloBFP optimizado, streaming y limpieza
    
    3.1: aggregate_attractor_weights con STRtree (índice único, import perezoso
      con fallback lineal silencioso; matching idéntico y desempate zone_id
      preservado ordenando los candidatos del query por id). Benchmark: 600
      zonas × 2000 atractores → 46.4× (2.786 s → 0.060 s), salida idéntica.
    3.2: lectura selectiva del DBF (solo height/bid) + filtro bbox del ESCENARIO
      COMPLETO (radios ∪ edificios — la auditoría detectó que con bbox solo de
      radios un edificio fuera del bbox perdía altura y cambiaba los planes;
      corregido con test de borde y equivalencia bit a bit contra bbox=None);
      anillos corruptos aislados → nota GH-W002 por lotes de 2048 (no degradan
      el tile); áreas de registros GloBFP perezosas solo para hits; reproyección
      por chunks de 50k vértices (WKB bit a bit); GravityPlan sin atributo
      muerto; métricas (área, apto) cacheadas por edificio (5 vs 15 llamadas a
      sp.area; la aptitud cacheada es solo la regla base, POIs se aplican
      después: sin stale); streaming iter_assign_destinations → write_population
      con XML byte a byte idéntico y secuencia RNG exacta; _rake con
      affected_by_cell precalculado; progreso incremental en GloBFP (0-5) y
      destinos (60-85), ints y monotónico, incl. early-returns; cancelación
      verificada justo antes del os.replace (PopulationWriteCancelled: una
      cancelación durante el streaming ya no deja el archivo escrito); libera
      referencias muertas tras allocate/síntesis.
    3.3: docs/hybrid-population-design.md al estado implementado y H3
      desambiguado (Uber H3 vs Hito 3) en docs/UI/changelog; docstrings
      obsoletos actualizados; matsimkit.textnorm nuevo (strip_accents/
      normalize_key/normalize_header) reutilizado en counts/activity/plugin;
      is_geographic_crs + _host_osr a matsimkit.crs con re-export;
      _coords_look_geographic → plausible_wgs84 (bordes inclusivos y NaN);
      allocate_with_heights deprecada en docstring (salta classify_buildings),
      sin cambio de comportamiento.
    
    Tests: +28 en la ola. Suite: 1630 passed, 175 skipped, 0 failed (+103 GUI
    del tema en QGIS 3.40.10/4.0.0).

diff --git a/docs/hybrid-population-design.md b/docs/hybrid-population-design.md
index baaab28..7cc4976 100644
--- a/docs/hybrid-population-design.md
+++ b/docs/hybrid-population-design.md
@@ -1,6 +1,11 @@
 # Diseño: flujo híbrido de generación de población MATSim (sin Eqasim)
 
-Estado: **diseño, sin implementación** (2026-12-18). Consolida:
+Estado: **implementado y optimizado** (diseño original 2026-12-18; implementación
+0.11.x, optimizaciones de rendimiento 0.11.6 y Ola 3). Los módulos H1–H5
+(`population_writer.py`, `building_localization.py`, `activity_assignment.py`,
+`population_synth.py`, `population_logic.py`/`population_actions.py`) existen y
+están cableados; ver §9 para el estado real (H2b, atractores en el Hito H3, IPU de H4,
+streaming y optimizaciones). Consolida:
 
 - el patrón de lógica pura + acciones del repo (`osm_import.py` + `osm_actions.py`,
   `toolchain_logic.py` + `eqasim_actions.py`, `processing_provider.py`,
@@ -109,7 +114,7 @@ shapely no está en matsimkit, pero el plugin ya la consume de facto
 | Dep | Dónde | Decisión |
 |---|---|---|
 | `shapely>=2.1` | nuevo extra `geo` | **Sí, única dependencia nueva**. La localización necesita área real, `point_on_surface`, buffer de 8 m para POIs: no hay fallback stdlib razonable. Import perezoso con mensaje accionable (patrón `osm_download.py:57-67` / `graph.py` con scipy). El plugin instala `matsimkit[geo]` en su bootstrap (`toolchain_logic` ya gestiona paquetes pip). |
-| `h3` | descartable | El prototipo usa H3 **solo para agregar/visualizar** por celda; la asignación edificio-decide-todo (D10) no lo necesita. Si algún día se quiere una grilla de diagnóstico, extra `geo` opt-in (`geo = ["shapely>=2.1", "h3>=4.1"]`). No entra en este hito. |
+| `h3` (Uber H3) | descartable | El prototipo usa Uber H3 **solo para agregar/visualizar** por celda; la asignación edificio-decide-todo (D10) no lo necesita. Si algún día se quiere una grilla de diagnóstico, extra `geo` opt-in (`geo = ["shapely>=2.1", "h3>=4.1"]`). No entra en este hito. No confundir con el Hito H3 de actividades (`activity_assignment.py`). |
 | `geopandas` | descartable | Trazaría pandas+fiona/pyogrio. Los insumos entran como GeoJSON (stdlib `json` + shapely) o estructuras en memoria; GPKG se lee con `sqlite3` + decodificador GPB propio (§5) o columnas WKT (la sesión del repo ya guarda WKT en el staging). |
 | numpy/scipy | ya presentes vía `accel` | El IPU corre en Python puro con listas/`dict` (controles por radio son pequeños); si `accel` está instalado, camino opcional con `scipy.optimize` para el balancing. Igual que `graph.py`: stdlib default, accel como aceleración. |
 
@@ -453,11 +458,13 @@ fatal si hay población):
    radio (toda la población en un punto) con nota `LO-W002`.
 3. Radio con población 0: sin asignación, sin nota.
 
-### 5.5 H3 y variables
+### 5.5 Uber H3 y variables
 
-- **H3: descartable en este paso.** Solo era agregación/visualización en el
-  prototipo; la localización MATSim trabaja edificio↔radio directamente. Queda
-  como extra futuro para diagnósticos por celda.
+- **Uber H3 (no confundir con el Hito H3 de actividades): descartable en
+  este paso.** Solo era agregación/visualización en el prototipo; la
+  localización MATSim trabaja edificio↔radio directamente. Queda como extra
+  futuro para diagnósticos por celda. La agregación de atractores del Hito H3
+  usa `shapely.strtree.STRtree`, no Uber H3.
 - **Variables del censo** (opcional, segunda pasada): se reparten con el
   mismo peso que la población (`distribute_variables`), igual que el §6 del
   prototipo: sirve para llenar `age`/`sex`/`income` por edificio cuando el
@@ -507,6 +514,16 @@ corridas reproducibles. Si una persona no debe viajar (desocupado, <edad
 escolar): plan de actividad única `home` (válido: POP-006 no aplica porque
 el plan no continúa).
 
+**Atractores implementados (Hito H3):** `aggregate_attractor_weights` /
+`aggregate_attractor_weights_with_report` (`activity_assignment.py`) agregan
+features puntuales o poligonales por zona con `shapely` (STRtree + verificación
+exacta, desempate por `zone_id` ascendente) y pesos `capacity → área × factor
+de categoría → factor de categoría` (`DEFAULT_CATEGORY_WEIGHTS`). En el
+pipeline, la capa de atractores pisa al campo `attractor_field` solo en las
+zonas con features; las demás conservan población/campo por zona. La elección
+gravitatoria se cachea por `(origen, propósito, d0)` (`GravityCache`, misma
+aritmética y secuencia RNG que el cálculo por persona).
+
 ### 6.3 endTimes
 
 - Salida del hogar: distribución paramétrica sembrada (picos 07:30/08:15);
@@ -525,7 +542,7 @@ el plan no continúa).
 |---|---|---|---|
 | H1 | **Escritor population_v6** (desbloquea ambos caminos, incl. conversor PS del doc previo) | `src/matsimkit/population_writer.py` | `tests/test_population_writer.py`: roundtrip con `population_rows_stream`; POP-001..006 en verde vía `validation.rules` sobre el archivo emitido; CRS declarado; compresión `.gz`; rechazo de plan inválido; determinismo byte a byte |
 | H2 | **Localización radio→edificio** | `src/matsimkit/building_localization.py` (+ fixtures GeoJSON en `tests/fixtures/`) | `tests/test_building_localization.py`: conservación exacta por radio y total; `floors_of` (clamp 2,5, default 1, ≥3 pisos para >500 m²); reglas apto con/sin POIs; radio sin aptos → fallbacks 1/2 con notas; reproducibilidad `rng=None` |
-| H3 | **Actividades** | `src/matsimkit/activity_assignment.py` | `tests/test_activity_assignment.py`: loader dialecto/esquema/ids faltantes; gravedad determinista; endTimes dentro de typicals del config; plan de actividad única para no-trabajadores |
+| H3 | **Actividades (Hito H3; no Uber H3)** | `src/matsimkit/activity_assignment.py` | `tests/test_activity_assignment.py`: loader dialecto/esquema/ids faltantes; gravedad determinista; atractores por STRtree; `GravityCache` y streaming `iter_assign_destinations`; endTimes dentro de typicals del config; plan de actividad única para no-trabajadores |
 | H4 | **IPU (camino B)** | `src/matsimkit/population_synth.py` | `tests/test_population_synth.py`: marginales dentro de tolerancia en fixture chico; conservación de `total_households` tras integerize; PS-E001/PS-W011; determinismo |
 | H5 | **Pipeline + plugin** | `population_logic.py`, `population_actions.py`, `plugin_tasks.py` (worker puro), `mainPlugin.py` (registro) | `tests/test_population_logic.py` (validadores, settings); test del worker puro con estructuras en memoria (patrón de `test_toolchain_logic.py`) |
 | H6 | **Processing** (opcional) | `processing_provider.py` | el algoritmo reusa H5; solo smoke si se hace |
@@ -551,3 +568,50 @@ independiente y verde por separado.
 | R7 | **Planes de una sola cadena** (home→work→home): sin cadenas complejas ni modos de tránsito. | ¿Es suficiente para la primera versión, o se pide desde ya educación→otro eslabón intermedio? |
 | R8 | **Escala**: partido grande (~660 k hab en el prototipo) → writer streaming obligatorio; IPU por radio escala bien, pero la localización con 400 k edificios necesita índice bbox, no R-tree de shapely `STRtree` está bien (shapely 2 lo trae). | Confirmar RAM objetivo (el worker corre dentro de QGIS). |
 | R9 | **Licencia del resultado**: población generada hereda atribución Overture (ODbL) si se usan sus footprints. | ¿Se documenta la atribución en el reporte/export del plugin? |
+
+---
+
+## 9. Estado implementado y optimizaciones (0.11.x)
+
+Los hitos H1–H5 están implementados en `src/matsimkit/` y el plugin. Decisiones
+y cambios de rendimiento vigentes:
+
+- **H2 (localización)**: `building_localization.py` con conservación exacta
+  por radio, fallbacks LO-W001/LO-W002, aptitud `12–500 m²` (o `floors >= 3`),
+  reglas POI y `allocate_households` por muestreo sistemático. Las métricas
+  por edificio (`área`, `apto`) se cachean por edificio (clave débil) y se
+  reutilizan entre `classify_buildings`, `_zone_split` y los pesos del reparto.
+- **H2b (alturas 3D-GloBFP) CABLEADO**: `run_pipeline` llama
+  `prepare_globfp_records` (lectura `read_globfp_shapefile` + reproyección
+  `reproject_globfp_records`) y `apply_heights` **antes** de
+  `classify_buildings`. El lector .dbf decodifica solo `height_field` y
+  `bid_field`; `bbox_wgs84` descarta polígonos fuera del escenario antes de
+  construir geometrías shapely; la construcción vectorizada de anillos se
+  hace por lotes (un anillo corrupto aislado va a nota GH-W002, no invalida el
+  tile); la reproyección bulk acumula vértices en chunks de ~50 000 por
+  llamada a `transform_points` con salida idéntica; `apply_heights` calcula
+  áreas de registros GloBFP solo para los candidatos de `hits`.
+  `allocate_with_heights` queda **deprecada** (salta `classify_buildings` y
+  la exclusión POI) sin cambios de comportamiento; el plugin no la usa.
+- **H3 (actividades) con atractores**: `assign_destinations` y
+  `iter_assign_destinations` (misma secuencia de hogares/personas, mismo
+  consumo de RNG); `run_pipeline` escribe el population.xml en **streaming**
+  desde `iter_assign_destinations` hacia `write_population` y acumula
+  estadísticas al vuelo (misma salida y RNG que materializar la lista).
+  `aggregate_attractor_weights` usa `STRtree` de shapely con verificación
+  exacta y fallback lineal si no está disponible. `GravityCache` guarda solo
+  `zones/cumsum/total/argmax/all_zero` (sin el atributo muerto `weights`).
+- **H4 (IPU) implementado**: `population_synth.py` con semilla degenerada,
+  raking dual de Newton, fallback IPF (incidencia hogar→celda precalculada
+  fuera del bucle), integerización exacta y CSV canónico.
+- **Pipeline y memoria**: bbox del escenario en WGS84 calculado desde los
+  radios (`_scenario_bbox_wgs84`) y pasado a la lectura GloBFP; callbacks de
+  progreso opcionales en `prepare_globfp_records` / `reproject_globfp_records`
+  / `assign_destinations` (compatibles con `setProgress`, sin consumir RNG);
+  liberación de referencias muertas (`buildings`, `enriched`, `records`,
+  `synthetic`) tras cada etapa.
+- **Consolidaciones**: normalización NFKD única en `matsimkit.textnorm`
+  (`normalize_header`/`normalize_key`); `is_geographic_crs` y los EPSG
+  conocidos viven en `matsimkit.crs` (re-export en `osm_import.py`);
+  `plausible_wgs84` reemplaza `_coords_look_geographic` (equivalencia exacta
+  en bordes inclusivos y NaN).
diff --git a/plugin/qgis2matsim/crs_backend.py b/plugin/qgis2matsim/crs_backend.py
index bfb62ce..64081fd 100644
--- a/plugin/qgis2matsim/crs_backend.py
+++ b/plugin/qgis2matsim/crs_backend.py
@@ -51,7 +51,7 @@ class OsrCrsBackend:
 
     #: Lock que serializa TODAS las llamadas osr del proceso: el backend
     #: (transform/to_wkt/epsg_of) y las ayudas osr del núcleo
-    #: (``osm_import._host_osr``) comparten ESTE lock — osr no es thread-safe
+    #: (``matsimkit.crs._host_osr``) comparten ESTE lock — osr no es thread-safe
     #: y las llamadas cruzan hilos (GUI ↔ QgsTask). Es EXACTAMENTE el mismo
     #: objeto que ``_OSR_LOCK`` (no una copia): así las transformaciones del
     #: backend y las consultas osr del núcleo se excluyen mutuamente.
diff --git a/plugin/qgis2matsim/population_actions.py b/plugin/qgis2matsim/population_actions.py
index 23d1864..69b7771 100644
--- a/plugin/qgis2matsim/population_actions.py
+++ b/plugin/qgis2matsim/population_actions.py
@@ -21,8 +21,10 @@ Dos acciones en el submenú «Datos» (patrón `eqasim_actions.py`):
    tile previo). La cancelación del worker termina en `_cancelled()` (nunca
    en un error crítico del log) y borra el ZIP parcial. Devuelve la ruta del
    SHP para usarlo como fuente de alturas.
-   El JOIN de alturas queda diferido (H2b, decisión D-2): la selección del
-   campo de altura del tile ya funciona hoy vía height/floors field.
+   H2b está cableado en `population_logic.run_pipeline`: el tile descargado
+   se lee con `read_globfp_shapefile`, se reproyecta al CRS del escenario y
+   `apply_heights` se aplica ANTES de la aptitud (la acción de descarga solo
+   obtiene y resuelve el .shp del tile).
 
 Los dos diálogos exponen `shutdown()`: cancela la tarea en vuelo, DETACHA
 sus callbacks y libera la referencia, de modo que `unload()` pueda
@@ -678,9 +680,10 @@ class PopulationDialog(QDialog):
         self.attractorsCombo = _layer_combo()
         self.attractorsCombo.setToolTip(
             "Capa opcional de atractores (puntos o polígonos con categoría "
-            "y/o capacidad) que pondera los destinos H3 por zona. NO "
-            "reemplaza a la capa de POIs: los POIs excluyen edificios no "
-            "aptos en la aptitud; los atractores ponderan destinos.")
+            "y/o capacidad) que pondera los destinos por actividades "
+            "(Hito H3; no confundir con Uber H3) por zona. NO reemplaza a "
+            "la capa de POIs: los POIs excluyen edificios no aptos en la "
+            "aptitud; los atractores ponderan destinos.")
         form.addRow("Capa de atractores (opcional)", self.attractorsCombo)
         self.attractorCategoryField = _field_combo(optional=True)
         self.attractorCategoryField.setToolTip(
diff --git a/plugin/qgis2matsim/population_logic.py b/plugin/qgis2matsim/population_logic.py
index ae5d0bd..5bb4d7f 100644
--- a/plugin/qgis2matsim/population_logic.py
+++ b/plugin/qgis2matsim/population_logic.py
@@ -18,7 +18,7 @@ Pipeline (`run_pipeline`), decisiones del diseño §1/§2.6:
    `write_canonical_csvs` en una carpeta temporal.
 4. Puente: `load_households_csv` → normalización de borradores →
    `allocate_households` (ubicación hogar→edificio) → `assign_destinations`
-   (H3: OD o fallback gravitario) → `PersonPlan`.
+   (Hito H3: OD o fallback gravitario; no Uber H3) → `PersonPlan`.
 5. Escritura (H1): `write_population` con `crs` proyectado y compresión `gz`.
 
 Devuelve la ruta del `population.xml.gz` y un reporte (contadores, avisos,
@@ -35,8 +35,11 @@ figshare y `world_grid.shp`: el ID 373 de la grilla de indexado cubre
 modo que el nombre es la única fuente confiable). Aquí vive la parte pura:
 descargar el índice (GUI/worker con `urllib`, 10 artículos de figshare),
 parsearlo y elegir por intersección; la descarga del ZIP vive en
-`population_actions.py`. El JOIN de alturas queda diferido (H2b): tras la
-descarga el usuario usa el SHP del tile como fuente de alturas de edificios.
+`population_actions.py`. El cable H2b está implementado: `run_pipeline`
+ejecuta `prepare_globfp_records` (lectura SHP/DBF + reproyección al CRS del
+escenario, con bbox de radios para descartar polígonos fuera del escenario)
+y `apply_heights` ANTES de `classify_buildings`, de modo que las alturas
+reales del tile entran a la aptitud y a la exclusión por POIs.
 
 Variables INDEC del radio (documentación de `build_dims_from_variables`):
 - Mapeo declarativo (`INDEC_DIMS_SPEC`): los campos de la capa de zonas cuyo
@@ -79,12 +82,16 @@ import random
 import shutil
 import tempfile
 import time
-import unicodedata
 import urllib.parse
 import urllib.request
 from dataclasses import dataclass, fields as dc_fields
 
-from matsimkit.crs import CrsError, NoCrsBackendError, require_backend
+from matsimkit.crs import (
+    CrsError,
+    NoCrsBackendError,
+    plausible_wgs84,
+    require_backend,
+)
 from matsimkit.building_heights import (
     GlobfpRecord,
     apply_heights,
@@ -103,11 +110,12 @@ from matsimkit.activity_assignment import (
     ActivityAssignmentCancelled,
     PersonDraft,
     aggregate_attractor_weights_with_report,
-    assign_destinations,
+    iter_assign_destinations,
     load_households_csv,
     load_od_matrix,
 )
 from matsimkit.osm_import import is_geographic_crs
+from matsimkit.textnorm import normalize_key
 from matsimkit.population_synth import (
     ControlZone,
     DimensionSpec,
@@ -117,7 +125,10 @@ from matsimkit.population_synth import (
     synthesize_population,
     write_canonical_csvs,
 )
-from matsimkit.population_writer import PersonPlan, write_population
+from matsimkit.population_writer import (
+    PopulationWriteCancelled,
+    write_population,
+)
 
 __all__ = [
     "GLOBFP_ARTICLE_IDS",
@@ -195,7 +206,7 @@ KEY_OD_CSV = _KEY_BASE + "od_csv"
 #: Campo opcional de los radios con el atractor por zona (empleo).
 KEY_ATTRACTOR_FIELD = _KEY_BASE + "attractor_field"
 #: Capa opcional de atractores (features puntuales/poligonales con
-#: categoría/capacidad) que pondera destinos H3 por zona.
+#: categoría/capacidad) que pondera destinos del Hito H3 por zona.
 KEY_ATTRACTORS_LAYER = _KEY_BASE + "attractors_layer"
 #: Campo de categoría de la capa de atractores (vacío → ``"other"``).
 KEY_ATTRACTOR_CATEGORY_FIELD = _KEY_BASE + "attractor_category_field"
@@ -434,9 +445,7 @@ def save_population_settings(settings, values) -> dict:
 
 def _fold_field_alias(value) -> str:
     """Nombre de campo comparable: minúsculas y sin acentos."""
-    text = unicodedata.normalize("NFKD", str(value or ""))
-    text = "".join(ch for ch in text if not unicodedata.combining(ch))
-    return text.strip().lower()
+    return normalize_key(value)
 
 
 def suggest_zone_fields(field_names):
@@ -1497,8 +1506,67 @@ def _xform_rings_bulk(rings, backend, src, dst, bulk):
     return out
 
 
+#: Vértices por llamada `backend.transform_points` (reproyección en chunks).
+_REPROJECT_CHUNK_VERTICES = 50_000
+
+
+def _xform_flat_chunks(flat, backend, src, dst, bulk):
+    """Reproyecta `flat` en chunks de ~50k vértices con `bulk`.
+
+    Preserva el orden y los valores float exactos del camino bulk por
+    registro; valida la longitud devuelta y coordenadas finitas con los
+    mismos mensajes accionables.
+    """
+    out: list[tuple[float, float]] = []
+    for start in range(0, len(flat), _REPROJECT_CHUNK_VERTICES):
+        chunk = flat[start:start + _REPROJECT_CHUNK_VERTICES]
+        transformed = bulk(src, dst, chunk)
+        if transformed is None:          # backend que muta ``chunk`` in-place
+            transformed = chunk
+        transformed = list(transformed)
+        if len(transformed) != len(chunk):
+            raise PopulationError(
+                f"3D-GloBFP: el backend de CRS devolvió "
+                f"{len(transformed)} coordenadas transformadas para "
+                f"{len(chunk)} vértices (de {src} a {dst}): se esperaban "
+                f"{len(chunk)}; revisá la transformación.")
+        for (x, y), point in zip(chunk, transformed):
+            tx, ty = float(point[0]), float(point[1])
+            if not (math.isfinite(tx) and math.isfinite(ty)):
+                raise PopulationError(
+                    f"3D-GloBFP: la reproyección de {src} a {dst} produjo una "
+                    f"coordenada no finita en ({x!r}, {y!r}): el vértice "
+                    "queda fuera del área válida del CRS destino. Revisá el "
+                    "CRS del escenario o la extensión del tile.")
+            out.append((tx, ty))
+    return out
+
+
+def _assemble_reprojected_record(bid, height_m, single, sub_interior_counts,
+                                 xformed, sp) -> GlobfpRecord:
+    """Arma un `GlobfpRecord` desde anillos ya reproyectados (en orden)."""
+    parts = []
+    pos = 0
+    for n_interiors in sub_interior_counts:
+        exterior = xformed[pos]
+        pos += 1
+        interiors = xformed[pos:pos + n_interiors]
+        pos += n_interiors
+        parts.append(sp.Polygon(exterior, interiors))
+    if not parts:
+        raise PopulationError(
+            f"3D-GloBFP: registro {bid!r} sin polígonos tras la "
+            "reproyección: no se puede construir la geometría.")
+    if single:
+        new = parts[0]
+    else:
+        new = parts[0] if len(parts) == 1 else sp.MultiPolygon(parts)
+    return GlobfpRecord(bid, new, height_m)
+
+
 def reproject_globfp_records(records, src_crs, dst_crs,
-                             should_cancel=None) -> list[GlobfpRecord]:
+                             should_cancel=None, progress=None
+                             ) -> list[GlobfpRecord]:
     """`GlobfpRecord`s NUEVOS con `polygon` llevada de src_crs a dst_crs.
 
     Puro (worker): cada vértice pasa por el backend de `matsimkit.crs`
@@ -1513,36 +1581,74 @@ def reproject_globfp_records(records, src_crs, dst_crs,
 
     Bulk: si el backend activo expone ``transform_points(src, dst, points)``
     (``OsrCrsBackend`` lo hace con ``CoordinateTransformation.TransformPoints``),
-    TODOS los vértices del registro —anillos de todas sus partes, en orden—
-    se transforman en UN lote; si no lo expone se cae al camino por vértice
-    de `_xform_ring`. En ambos casos las geometrías de salida tienen el mismo
-    orden y los mismos valores float.
+    los vértices de varios registros se acumulan y transforman en CHUNKS de
+    hasta ~50 000 vértices (`_REPROJECT_CHUNK_VERTICES`) por llamada, en el
+    mismo orden (registros y anillos); si el backend no lo expone se cae al
+    camino por vértice de `_xform_ring`. En ambos casos las geometrías de
+    salida tienen el mismo orden y los mismos valores float.
 
     ``should_cancel``: callable opcional (``() -> bool``) consultado al
     inicio y cada 1000 registros; si devuelve True se levanta
     `PopulationError(POPULATION_CANCELLED_MSG)` sin devolver resultados
     parciales. Con ``None`` el comportamiento es idéntico al histórico y no
     se consulta nada.
+
+    ``progress``: callable opcional ``(pct: int) -> None`` (0..100,
+    compatible con ``QgsTask.setProgress``); no consume RNG ni altera la
+    salida.
     """
     src = str(src_crs or "").strip()
     dst = str(dst_crs or "").strip()
     if should_cancel is not None and should_cancel():
         raise PopulationError(POPULATION_CANCELLED_MSG)
     if not records or src == dst:
-        return list(records)
+        _emit_progress(progress, 0)
+        same = list(records)
+        _emit_progress(progress, 100)
+        return same
     sp = _shapely_or_raise()
     out: list[GlobfpRecord] = []
+    total_records = len(records) if hasattr(records, "__len__") else None
     try:
         backend = require_backend()
         bulk = getattr(backend, "transform_points", None)
         if not callable(bulk):
             bulk = None
+        pending_frames = []
+        pending_flat: list[tuple[float, float]] = []
+
+        def _flush_pending():
+            if not pending_frames:
+                return
+            transformed = _xform_flat_chunks(
+                pending_flat, backend, src, dst, bulk)
+            for (bid, height_m, single, ring_spans,
+                 sub_interior_counts) in pending_frames:
+                xformed = []
+                for start, end in ring_spans:
+                    coords = list(transformed[start:end])
+                    if coords and coords[0] != coords[-1]:
+                        coords.append(coords[0])
+                    xformed.append(coords)
+                out.append(_assemble_reprojected_record(
+                    bid, height_m, single, sub_interior_counts,
+                    xformed, sp))
+            pending_frames.clear()
+            pending_flat.clear()
+
+        _emit_progress(progress, 0)
         for index, rec in enumerate(records):
             if (index and index % 1000 == 0 and should_cancel is not None
                     and should_cancel()):
                 raise PopulationError(POPULATION_CANCELLED_MSG)
+            if (progress is not None and total_records
+                    and index and index % 1000 == 0):
+                _emit_progress(
+                    progress, int(index * 100 / total_records))
             poly = rec.polygon
             if poly is None or poly.is_empty:
+                if bulk is not None:
+                    _flush_pending()
                 out.append(rec)
                 continue
             gt = poly.geom_type
@@ -1566,24 +1672,28 @@ def reproject_globfp_records(records, src_crs, dst_crs,
             for sub in subs:
                 rings.append(sub.exterior)
                 rings.extend(sub.interiors)
-            xformed = _xform_rings_bulk(rings, backend, src, dst, bulk)
-            parts = []
-            pos = 0
-            for sub in subs:
-                exterior = xformed[pos]
-                pos += 1
-                interiors = xformed[pos:pos + len(sub.interiors)]
-                pos += len(sub.interiors)
-                parts.append(sp.Polygon(exterior, interiors))
-            if not parts:
-                raise PopulationError(
-                    f"3D-GloBFP: registro {rec.bid!r} sin polígonos tras la "
-                    "reproyección: no se puede construir la geometría.")
-            if single:
-                new = parts[0]
-            else:
-                new = parts[0] if len(parts) == 1 else sp.MultiPolygon(parts)
-            out.append(GlobfpRecord(rec.bid, new, rec.height_m))
+            sub_interior_counts = [len(sub.interiors) for sub in subs]
+            if bulk is None:
+                xformed = _xform_rings_bulk(
+                    rings, backend, src, dst, None)
+                out.append(_assemble_reprojected_record(
+                    rec.bid, rec.height_m, single, sub_interior_counts,
+                    xformed, sp))
+                continue
+            ring_spans = []
+            for ring in rings:
+                start = len(pending_flat)
+                pending_flat.extend(
+                    (float(x), float(y)) for x, y in ring.coords)
+                ring_spans.append((start, len(pending_flat)))
+            pending_frames.append(
+                (rec.bid, rec.height_m, single, ring_spans,
+                 sub_interior_counts))
+            if len(pending_flat) >= _REPROJECT_CHUNK_VERTICES:
+                _flush_pending()
+        if bulk is not None:
+            _flush_pending()
+        _emit_progress(progress, 100)
     except PopulationError:
         raise
     except NoCrsBackendError as exc:   # SUBCLASE de CrsError: primero
@@ -1608,7 +1718,8 @@ def reproject_globfp_records(records, src_crs, dst_crs,
     return out
 
 
-def prepare_globfp_records(inputs, notes, should_cancel=None):
+def prepare_globfp_records(inputs, notes, should_cancel=None,
+                           bbox_wgs84=None, progress=None):
     """Lee + reproyecta el tile de `inputs.globfp_shp` al CRS de los
     edificios. Devuelve los `GlobfpRecord` listos para `apply_heights`
     o ``None`` si no aplica.
@@ -1623,9 +1734,19 @@ def prepare_globfp_records(inputs, notes, should_cancel=None):
     con ``None`` no cambia nada. La lectura del shapefile en sí
     (`read_globfp_shapefile`) es monolítica y no interrumpible: no hay
     chequeos dentro de ella.
+
+    ``bbox_wgs84``: bbox opcional del escenario en WGS84 que se pasa a
+    `read_globfp_shapefile` para descartar polígonos fuera del escenario
+    antes de construir geometrías; ``None`` mantiene la salida histórica.
+    ``progress``: callback opcional ``(pct: int) -> None`` (0..100). En
+    TODOS los caminos que retornan (incluidos ``None`` sin tile, CRS
+    geográfico y tile vacío) se emite 0 y 100; la lectura ocupa 0..10 y la
+    reproyección 10..100 (un early-return la completa a 100).
     """
     notes = notes if notes is not None else []
     if not str(inputs.globfp_shp or "").strip():
+        _emit_progress(progress, 0)
+        _emit_progress(progress, 100)
         return None
     crs = str(inputs.crs or "").strip()
     if is_geographic_crs(crs):
@@ -1634,25 +1755,152 @@ def prepare_globfp_records(inputs, notes, should_cancel=None):
             f"'{crs}' es geográfico (lat/lon) y el join de alturas exige "
             "metros. Reprojectá el escenario a un CRS proyectado y "
             "regenerá los insumos con el tile.")
+        _emit_progress(progress, 0)
+        _emit_progress(progress, 100)
         return None
     if should_cancel is not None and should_cancel():
         raise PopulationError(POPULATION_CANCELLED_MSG)
     shp_path = resolve_globfp_shp(inputs.globfp_shp)
     read_notes: list[str] = []
+    _emit_progress(progress, 0)
     # lectura monolítica (no interrumpible); el chequeo previo evita
     # empezar la lectura si la tarea ya fue cancelada.
-    records = read_globfp_shapefile(shp_path, height_field="height",
-                                    notes=read_notes)
+    records = read_globfp_shapefile(
+        shp_path, height_field="height", notes=read_notes,
+        bbox_wgs84=bbox_wgs84)
     notes.extend(read_notes)
+    _emit_progress(progress, 10)
+
+    def _mapped(pct):
+        if progress is not None:
+            _emit_progress(progress, 10 + int(pct * 0.9))
+
     return reproject_globfp_records(
-        records, "EPSG:4326", crs, should_cancel=should_cancel)
+        records, "EPSG:4326", crs, should_cancel=should_cancel,
+        progress=_mapped if progress is not None else None)
 
 
-def _coords_look_geographic(coords) -> bool:
-    """True si TODAS las coordenadas caen en rangos de grados (CRS-002)."""
-    xs = [abs(float(x)) for x, _ in coords]
-    ys = [abs(float(y)) for _, y in coords]
-    return bool(coords) and max(xs) <= 180.0 and max(ys) <= 90.0
+def _emit_progress(progress, pct: int) -> None:
+    """Emite progreso porcentual si hay callback; un callback roto no frena."""
+    if progress is None:
+        return
+    try:
+        progress(int(pct))
+    except Exception:  # noqa: BLE001 - el progreso nunca frena nada
+        pass
+
+
+def _scenario_bbox_wgs84(radios, crs, buildings=None):
+    """Bbox ``(xmin, ymin, xmax, ymax)`` en WGS84 del escenario completo.
+
+    El escenario es la UNIÓN radios ∪ edificios: se transforman los vértices
+    de los radios y los 4 corners de ``sp.bounds`` de cada edificio (shapely)
+    con el backend de CRS. Los puntos se acumulan y transforman en el MISMO
+    bulk por chunks (`_REPROJECT_CHUNK_VERTICES`) si el backend expone
+    ``transform_points``; si no, por vértice. Devuelve ``None`` si no hay
+    geometrías. Se usa para descartar en `read_globfp_shapefile` los
+    polígonos del tile GloBFP totalmente fuera del escenario ANTES de
+    construir sus geometrías shapely. Mismo manejo de ``PopulationError``
+    que `reproject_globfp_records`.
+    """
+    sp = _shapely_or_raise()
+    source = str(crs or "").strip()
+    backend = require_backend()
+    bulk = getattr(backend, "transform_points", None)
+    if not callable(bulk):
+        bulk = None
+    min_lon = min_lat = math.inf
+    max_lon = max_lat = -math.inf
+    seen = 0
+    pending: list[tuple[float, float]] = []
+
+    def _consume(points, transformed):
+        nonlocal min_lon, max_lon, min_lat, max_lat, seen
+        for point in transformed:
+            lon, lat = float(point[0]), float(point[1])
+            if not (math.isfinite(lon) and math.isfinite(lat)):
+                raise PopulationError(
+                    "3D-GloBFP: el bbox del escenario en WGS84 tiene "
+                    "coordenadas no finitas; revisá el CRS del escenario y "
+                    "la extensión de los radios y edificios.")
+            if lon < min_lon:
+                min_lon = lon
+            if lon > max_lon:
+                max_lon = lon
+            if lat < min_lat:
+                min_lat = lat
+            if lat > max_lat:
+                max_lat = lat
+        seen += len(points)
+
+    def _flush():
+        nonlocal pending
+        if not pending:
+            return
+        points = pending
+        pending = []
+        if bulk is not None:
+            result = bulk(source, "EPSG:4326", points)
+            if result is None:          # backend que muta in-place
+                result = points
+            result = list(result)
+            if len(result) != len(points):
+                raise PopulationError(
+                    "3D-GloBFP: el backend de CRS devolvió "
+                    f"{len(result)} coordenadas transformadas para "
+                    f"{len(points)} vértices al calcular el bbox del "
+                    "escenario; revisá la transformación.")
+            _consume(points, result)
+        else:
+            _consume(points, [
+                backend.transform(x, y, source, "EPSG:4326")
+                for x, y in points])
+
+    def _add(x, y):
+        pending.append((float(x), float(y)))
+        if len(pending) >= _REPROJECT_CHUNK_VERTICES:
+            _flush()
+
+    try:
+        for r in radios or ():
+            for x, y in sp.get_coordinates(r.polygon):
+                _add(x, y)
+        for b in buildings or ():
+            poly = b.polygon
+            if poly is None or poly.is_empty:
+                continue
+            xmin, ymin, xmax, ymax = sp.bounds(poly)
+            for x, y in ((xmin, ymin), (xmax, ymin),
+                         (xmax, ymax), (xmin, ymax)):
+                _add(x, y)
+        _flush()
+    except PopulationError:
+        raise
+    except NoCrsBackendError as exc:
+        raise PopulationError(
+            f"3D-GloBFP: no hay backend de CRS para calcular el bbox del "
+            f"escenario en WGS84 desde {source!r} ({exc}); dentro de QGIS el "
+            "backend se registra solo; en la CLI instala pyproj.") from exc
+    except CrsError as exc:
+        raise PopulationError(
+            f"3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
+            f"desde {source!r} ({exc}); revisá que el CRS sea válido.") \
+            from exc
+    except Exception as exc:  # noqa: BLE001 - backend/CRS roto
+        raise PopulationError(
+            "3D-GloBFP: no se pudo calcular el bbox del escenario en WGS84 "
+            f"desde {source!r} ({type(exc).__name__}: {exc}); revisá que el "
+            "CRS sea válido.") from exc
+    if seen == 0:
+        return None
+    eps = 1e-6
+    return (min_lon - eps, min_lat - eps,
+            max_lon + eps, max_lat + eps)
+
+
+#: `_coords_look_geographic` se consolidó en `matsimkit.crs.plausible_wgs84`:
+#: para coord no vacías, `max(|x|) <= 180 y max(|y|) <= 90` es exactamente
+#: `all(plausible_wgs84(x, y))` (mismos bordes inclusivos y NaN ⇒ False).
 
 
 def _crs_gate(inputs, radios, buildings):
@@ -1681,7 +1929,8 @@ def _crs_gate(inputs, radios, buildings):
         xmin, ymin, xmax, ymax = sp.bounds(geom)
         coords.append((xmin, ymin))
         coords.append((xmax, ymax))
-    if _coords_look_geographic(coords):
+    if coords and all(
+            plausible_wgs84(float(x), float(y)) for x, y in coords):
         raise PopulationError(
             "CRS-002: las coordenadas de los edificios parecen grados "
             "(|x| ≤ 180 y |y| ≤ 90): la capa no está reproyectada al CRS "
@@ -1706,9 +1955,12 @@ def _cancel_checker(task):
 def _check_cancelled(task) -> None:
     """Aborta el pipeline si el `QgsTask` fue cancelado (hito de etapa).
 
-    Nunca escribe salida a medias: la excepción sale ANTES de la escritura
-    (`write_population` es la última etapa). Headless (``task=None``) es
-    no-op.
+    Nunca escribe salida a medias: los chequeos de etapa salen ANTES de la
+    escritura y `write_population` recibe además `should_cancel`, que se
+    consulta INMEDIATAMENTE antes del `os.replace` atómico (si cancela se
+    borra el temporal y no queda salida). Una cancelación después del
+    reemplazo ya no se observa (la escritura es exitosa; ventana residual
+    igual que el swap del tile). Headless (``task=None``) es no-op.
     """
     checker = _cancel_checker(task)
     if checker is not None and checker():
@@ -1729,8 +1981,15 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     omisiones/notes van a ``report["warnings"]``. Sin variables INDEC el
     resultado es el histórico (semilla uniforme 1-4, planes home únicos).
 
-    ``task``: `QgsTask` opcional para reportar progreso (setProgress); nunca
-    se consulta Qt desde aquí salvo ese setter seguro.
+    ``task``: `QgsTask` opcional para reportar progreso (setProgress) y
+    cancelación; nunca se consulta Qt desde aquí salvo esos setters seguros.
+    Cancelar en cualquier punto anterior al reemplazo atómico de
+    `write_population` deja `PopulationError` sin population.xml.gz; una
+    cancelación posterior al replace se considera éxito (ventana residual).
+
+    El bbox GloBFP que se pasa al lector cubre el ESCENARIO COMPLETO
+    (unión radios ∪ edificios): un edificio fuera del bbox de radios conserva
+    su altura del tile.
 
     Devuelve ``{"population_path", "report": {"allocation", "counts",
     "warnings", "ipu"}}``. Levanta `PopulationError`/``ValueError``/
@@ -1761,8 +2020,18 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     # apply_heights sobre TODOS los edificios, luego classify.
     globfp_notes: list[str] = []
     _check_cancelled(task)
+    bbox_wgs84 = None
+    if str(inputs.globfp_shp or "").strip():
+        crs_name = str(inputs.crs or "").strip()
+        if not is_geographic_crs(crs_name):
+            # bbox del escenario completo (radios ∪ edificios): apply_heights
+            # se aplica a TODOS los edificios, no solo a los que caen en radios
+            bbox_wgs84 = _scenario_bbox_wgs84(
+                radios, crs_name, buildings=buildings)
     records = prepare_globfp_records(
-        inputs, globfp_notes, should_cancel=should_cancel)
+        inputs, globfp_notes, should_cancel=should_cancel,
+        bbox_wgs84=bbox_wgs84,
+        progress=lambda pct: progress(int(pct * 0.05)))
     _check_cancelled(task)
     if records is not None:
         enriched, heights_report = apply_heights(
@@ -1782,6 +2051,15 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         f.name: getattr(result.report, f.name)
         for f in dc_fields(result.report)
     }
+    building_sources: dict[str, int] = {}
+    for building in buildings:
+        building_sources[building.source] = \
+            building_sources.get(building.source, 0) + 1
+    n_buildings = len(buildings)
+    buildings_apt = len(apt)
+    # referencias muertas tras la asignación: liberar el pico de RAM antes
+    # de sintetizar hogares y planes
+    del buildings, enriched, records, apt
     _check_cancelled(task)
 
     # ---- H4: composición -------------------------------------------------
@@ -1823,6 +2101,8 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
     for sh in synthetic:
         hh_by_zone.setdefault(sh.zone_id, []).append(sh.hh_id)
         persons_total += len(sh.members)
+    households_total = len(synthetic)
+    del synthetic
     _check_cancelled(task)
     places = allocate_households(result, hh_by_zone, rng=rng)
     _check_cancelled(task)
@@ -1858,58 +2138,72 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         attractors = base_attractors
     zone_points = representative_points(radios)
     _check_cancelled(task)
-    try:
-        plans: list[PersonPlan] = assign_destinations(
-            places, households, od=od, attractors=attractors,
-            zone_points=zone_points, rng=rng, typicals=None,
-            should_cancel=should_cancel)
-    except ActivityAssignmentCancelled as exc:
-        raise PopulationError(POPULATION_CANCELLED_MSG) from exc
-    _check_cancelled(task)
+    # H3 en streaming hacia H1: `iter_assign_destinations` itera exactamente
+    # igual que `assign_destinations` (sorted(places) → personas en orden),
+    # así el XML, la secuencia de rng y los estadísticos son idénticos, pero
+    # no se materializa la lista de planes (1.45M) en RAM. El wrapper acumula
+    # actividades/modos al vuelo para el reporte.
+    plan_activities: dict[str, int] = {}
+    plan_modes: dict[str, int] = {}
+    plan_count = 0
+    all_home_only = True
+
+    def _plan_stream():
+        nonlocal plan_count, all_home_only
+        for plan in iter_assign_destinations(
+                places, households, od=od, attractors=attractors,
+                zone_points=zone_points, rng=rng, typicals=None,
+                should_cancel=should_cancel,
+                progress=lambda pct: progress(60 + int(pct * 0.25))):
+            plan_count += 1
+            if len(plan.plan) != 1:
+                all_home_only = False
+            for element in plan.plan:
+                activity_type = getattr(element, "type", None)
+                if activity_type is not None:
+                    plan_activities[activity_type] = \
+                        plan_activities.get(activity_type, 0) + 1
+                    continue
+                mode = getattr(element, "mode", None)
+                if mode is not None:
+                    plan_modes[mode] = plan_modes.get(mode, 0) + 1
+            yield plan
 
     # ---- H1: escritura -----------------------------------------------------
-    progress(85, "escribiendo population.xml.gz")
+    # El progreso de escritura lo emite el streaming de H3 (60..85 %);
+    # no se emite un 85 fijo antes para no retroceder el porcentaje.
     _check_cancelled(task)
     out_dir = str(inputs.out_dir or "").strip()
     if not out_dir:
         raise PopulationError(
             "Falta la carpeta de salida del population.xml.gz.")
     _check_cancelled(task)
-    path = write_population(
-        os.path.join(out_dir, "population.xml"), plans,
-        crs=str(inputs.crs), compression="gz")
+    try:
+        path = write_population(
+            os.path.join(out_dir, "population.xml"), _plan_stream(),
+            crs=str(inputs.crs), compression="gz",
+            should_cancel=should_cancel)
+    except (ActivityAssignmentCancelled, PopulationWriteCancelled) as exc:
+        raise PopulationError(POPULATION_CANCELLED_MSG) from exc
+    # Sin _check_cancelled posterior: write_population consultó should_cancel
+    # justo antes del os.replace atómico; si canceló, no hay salida.
+    progress(100, "población escrita")
 
     counts = {
         "radios": len(radios),
-        "buildings": len(buildings),
-        "buildings_apt": len(apt),
-        "households": len(synthetic),
+        "buildings": n_buildings,
+        "buildings_apt": buildings_apt,
+        "households": households_total,
         "persons": persons_total,
-        "plans": len(plans),
+        "plans": plan_count,
         "households_ubicados": len(places),
         "od_rows": sum(len(m) for m in (od or {}).values()),
     }
-    plan_activities: dict[str, int] = {}
-    plan_modes: dict[str, int] = {}
-    for plan in plans:
-        for element in plan.plan:
-            activity_type = getattr(element, "type", None)
-            if activity_type is not None:
-                plan_activities[activity_type] = \
-                    plan_activities.get(activity_type, 0) + 1
-                continue
-            mode = getattr(element, "mode", None)
-            if mode is not None:
-                plan_modes[mode] = plan_modes.get(mode, 0) + 1
-    building_sources: dict[str, int] = {}
-    for building in buildings:
-        building_sources[building.source] = \
-            building_sources.get(building.source, 0) + 1
     if not od:
         warnings.append(
             "Sin matriz OD: destinos por modelo gravitario "
             "(d0 = 5 km trabajo / 2 km educación).")
-    if all(len(p.plan) == 1 for p in plans) and plans:
+    if plan_count and all_home_only:
         warnings.append(
             "Todos los planes son de actividad única 'home': no hay "
             "empleados ni estudiantes en la semilla (mapeá variables INDEC "
@@ -1939,7 +2233,7 @@ def run_pipeline(inputs, *, rng_seed=None, task=None):
         "heights": dict(heights_report.height_sources)
         if heights_report is not None else {},
         "plan_summary": {
-            "plans": len(plans),
+            "plans": plan_count,
             "activities": plan_activities,
             "modes": plan_modes,
         },
diff --git a/src/matsimkit/activity_assignment.py b/src/matsimkit/activity_assignment.py
index 6a64eb8..93c5d31 100644
--- a/src/matsimkit/activity_assignment.py
+++ b/src/matsimkit/activity_assignment.py
@@ -49,7 +49,7 @@ OD deben matchear `zone_points` y las desconocidas son error accionable
 `SCHOOL_AGE_MIN`) produce un plan de actividad única `home` (válido: POP-006
 no aplica porque el plan no continúa).
 
-Puro: sin QGIS/PyQt; stdlib (csv + random + unicodedata) y shapely solo
+Puro: sin QGIS/PyQt; stdlib (csv + random + `textnorm`) y shapely solo
 de forma perezosa en `aggregate_attractor_weights`.
 """
 
@@ -60,13 +60,14 @@ import csv
 import io
 import math
 import random
-import unicodedata
 from dataclasses import dataclass, field
-from typing import Iterable, Mapping
+from typing import Iterable, Iterator, Mapping
 
 from . import compress
 from .counts import CountsError, decode_text, detect_delimiter, reject_thousands
 from .population_writer import Act, Leg, PersonPlan
+from .textnorm import normalize_header as _normalize_header
+from .textnorm import normalize_key
 
 __all__ = [
     "ActivityAssignmentError",
@@ -75,6 +76,7 @@ __all__ = [
     "load_od_matrix",
     "load_households_csv",
     "assign_destinations",
+    "iter_assign_destinations",
     "draw_end_times",
     "DEFAULT_CATEGORY_WEIGHTS",
     "aggregate_attractor_weights",
@@ -179,12 +181,6 @@ class PersonDraft:
 # --------------------------------------------------------------------------- #
 # Lectura CSV (política del repo: counts.py)
 
-def _normalize_header(text: str) -> str:
-    """Encabezado comparable: sin acentos, minúsculas y solo alfanumérico."""
-    decomposed = unicodedata.normalize("NFKD", text or "")
-    without = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
-    return "".join(ch for ch in without.lower() if ch.isalnum())
-
 
 def _read_text(path: str) -> str:
     """Texto completo del archivo (UTF-8 con BOM y respaldo Latin-1).
@@ -460,6 +456,16 @@ def load_households_csv(hh_csv: str, persons_csv: str, *,
 # --------------------------------------------------------------------------- #
 # Fallback gravitario
 
+def _emit_progress(progress, pct: int) -> None:
+    """Emite progreso porcentual si hay callback; un callback roto no frena."""
+    if progress is None:
+        return
+    try:
+        progress(int(pct))
+    except Exception:  # noqa: BLE001 - el progreso nunca frena nada
+        pass
+
+
 def _d0_for(purpose: str, d0: float | Mapping[str, float] | None) -> float:
     if d0 is None:
         value = DEFAULT_D0.get(purpose, DEFAULT_D0["work"])
@@ -536,9 +542,9 @@ class GravityPlan:
     """Pesos gravitatorios YA calculados para una clave
     ``(origen, propósito, d0_m)`` (caché local de `assign_destinations`).
 
-    - ``zones``/``weights``: candidatos con peso > 0 (``zone_list`` ordenada,
-      filtro ``w > 0``) o, si no hay ninguno (``all_zero=True``), la lista
-      completa con pesos 0 — el fallback ``positive or weighted`` de
+    - ``zones``: candidatos con peso > 0 (``zone_list`` ordenada, filtro
+      ``w > 0``) o, si no hay ninguno (``all_zero=True``), la lista completa
+      con pesos 0 — el fallback ``positive or weighted`` de
       `_destination`/`_choose`.
     - ``cumsum``: suma acumulada con aritmética float corriente (``acc += w``
       en el orden del bucle de `_choose`; no usa la suma compensada de
@@ -549,13 +555,15 @@ class GravityPlan:
       ``min(weighted, key=lambda zc: (-zc[1], zc[0]))``.
     - ``all_zero``: sin pesos positivos ⇒ lista completa con pesos 0,
       ``total == 0`` y SIN consumo de rng.
+
+    Los pesos individuales NO se guardan: tras construir ``cumsum``/``total``
+    (y decidir ``argmax``) ninguna ruta los vuelve a leer.
     """
 
-    __slots__ = ("zones", "weights", "cumsum", "total", "argmax", "all_zero")
+    __slots__ = ("zones", "cumsum", "total", "argmax", "all_zero")
 
-    def __init__(self, zones, weights, cumsum, total, argmax, all_zero):
+    def __init__(self, zones, cumsum, total, argmax, all_zero):
         self.zones = zones
-        self.weights = weights
         self.cumsum = cumsum
         self.total = total
         self.argmax = argmax
@@ -599,20 +607,19 @@ def _build_gravity_plan(origin: str, purpose: str, d0_m: float, *,
         origin, purpose, zones=zone_list, attractors=attractors,
         zone_points=zone_points, d0_m=d0_m)
     if not weighted:
-        return GravityPlan((), (), (), 0.0, None, True)
+        return GravityPlan((), (), 0.0, None, True)
     positive = [(z, w) for z, w in weighted if w > 0.0]
     all_zero = not positive
     effective = weighted if all_zero else positive
     zones = tuple(z for z, _ in effective)
-    weights = tuple(w for _, w in effective)
     cumsum = []
     acc = 0.0
-    for weight in weights:          # aritmética float corriente, mismo orden
+    for _, weight in effective:     # aritmética float corriente, mismo orden
         acc += weight
         cumsum.append(acc)
     total = sum(w for _, w in effective)
     argmax = min(effective, key=lambda zc: (-zc[1], zc[0]))[0]
-    return GravityPlan(zones, weights, tuple(cumsum), total, argmax, all_zero)
+    return GravityPlan(zones, tuple(cumsum), total, argmax, all_zero)
 
 
 def _pick_gravity(plan: GravityPlan, rng: random.Random | None) -> str | None:
@@ -770,6 +777,7 @@ def assign_destinations(
     typicals: Mapping[str, str] | None = None,
     walk_threshold_m: float | None = None,
     should_cancel=None,
+    progress=None,
 ) -> list[PersonPlan]:
     """Hogares ubicados + borradores de personas → `PersonPlan` listos para H1.
 
@@ -828,6 +836,43 @@ def assign_destinations(
       chequeo no consume RNG ni cambia el orden de cómputo: con un callable
       que siempre devuelve False, planes y estado del RNG son idénticos a
       pasar ``None``.
+
+    - ``progress``: callable opcional ``(pct: int) -> None`` con porcentaje
+      0..100 compatible con ``QgsTask.setProgress``; se invoca por hogar
+      procesado (aprox. cada 1 % de hogares) sin consumir RNG ni cambiar el
+      orden de salida. Cualquier excepción del callback se ignora.
+    """
+    return list(iter_assign_destinations(
+        placements, households, purposes=purposes, od=od,
+        attractors=attractors, zone_points=zone_points, rng=rng, d0=d0,
+        mode=mode, typicals=typicals,
+        walk_threshold_m=walk_threshold_m, should_cancel=should_cancel,
+        progress=progress))
+
+
+def iter_assign_destinations(
+    placements: Iterable,
+    households: Mapping[str, Iterable[PersonDraft]],
+    *,
+    purposes: Iterable[str] = ("work", "education"),
+    od: Mapping[str, Mapping[str, Mapping[str, float]]] | None = None,
+    attractors: Mapping[str, float] | None = None,
+    zone_points: Mapping[str, tuple[float, float]] | None = None,
+    rng: random.Random | None = None,
+    d0: float | Mapping[str, float] | None = None,
+    mode: str = "car",
+    typicals: Mapping[str, str] | None = None,
+    walk_threshold_m: float | None = None,
+    should_cancel=None,
+    progress=None,
+) -> Iterator[PersonPlan]:
+    """Versión generadora de `assign_destinations` (mismo contrato y orden).
+
+    Itera ``sorted(places)`` y, dentro de cada hogar, las personas en el
+    orden de ``households[hid]`` — exactamente la secuencia de
+    `assign_destinations`, por lo que la salida, el consumo de ``rng`` y el
+    orden de los planes son idénticos; permite escribir en streaming con
+    `population_writer.write_population` sin materializar todos los planes.
     """
     if zone_points is None:
         raise ActivityAssignmentError(
@@ -869,7 +914,10 @@ def assign_destinations(
 
     gravity_cache = GravityCache(
         attractors=attractors, zone_points=zone_points, zone_list=zone_list)
-    out: list[PersonPlan] = []
+    total = len(places)
+    step = max(1, total // 100) if total else 1
+    _emit_progress(progress, 0)
+    done = 0
     for hid in sorted(places):
         if should_cancel is not None and should_cancel():
             raise ActivityAssignmentCancelled(
@@ -879,12 +927,15 @@ def assign_destinations(
             if person.age is not None and person.age < 0:
                 raise ActivityAssignmentError(
                     f"persona '{person.pid}': age negativo ({person.age})")
-            out.append(_plan_for(
+            yield _plan_for(
                 person, hid, px, py, origin,
                 purpose_set, od, attractors, zone_points, zone_list,
                 rng, d0, mode, typicals, walk_limit,
-                gravity_cache=gravity_cache))
-    return out
+                gravity_cache=gravity_cache)
+        done += 1
+        if done == total or done % step == 0:
+            _emit_progress(
+                progress, int(done * 100 / total) if total else 100)
 
 
 def _plan_for(person: PersonDraft, hid: str, px: float, py: float,
@@ -993,9 +1044,7 @@ def _shapely_for_attractors():
 
 def _fold_category(value) -> str:
     """Categoría comparable: minúsculas, sin acentos y sin espacios extremos."""
-    text = unicodedata.normalize("NFKD", str(value or ""))
-    text = "".join(ch for ch in text if not unicodedata.combining(ch))
-    return text.strip().lower()
+    return normalize_key(value)
 
 
 def _attractor_zone(geometry, zones, sp) -> str | None:
@@ -1039,6 +1088,89 @@ def _attractor_zone(geometry, zones, sp) -> str | None:
     return None
 
 
+def _build_attractor_zone_index(zones, sp):
+    """``(zone_ids, zone_geoms, STRtree)`` o ``None`` si no hay shapely 2.
+
+    `zone_ids` va en orden ascendente y `zone_geoms[i]` es el polígono de
+    `zone_ids[i]` (se excluyen zonas con geometría None). Import perezoso de
+    `shapely.strtree`; shapely sin STRtree o un fallo al construirlo devuelve
+    ``None`` y el llamador usa `_attractor_zone` (escaneo lineal).
+    """
+    try:
+        from shapely.strtree import STRtree
+    except Exception:  # noqa: BLE001 - shapely < 2 o sin submódulo strtree
+        return None
+    ids = sorted(z for z, geom in zones.items() if geom is not None)
+    if not ids:
+        return None
+    geoms = [zones[z] for z in ids]
+    try:
+        tree = STRtree(geoms)
+    except Exception:  # noqa: BLE001 - se cae al escaneo lineal
+        return None
+    return ids, geoms, tree
+
+
+def _attractor_zone_indexed(geometry, zones, sp, index) -> str | None:
+    """`_attractor_zone` con candidatos del STRtree y verificación EXACTA.
+
+    La regla es idéntica a la lineal: puntos → `covers`/`contains`; polígonos
+    → mayor intersección con área > 0 (tangencia = fuera). Los candidatos del
+    árbol se evalúan en orden de ``zone_id`` ascendente, así los empates
+    siguen resolviéndose por el menor id. Si el árbol falla al consultar, se
+    cae al escaneo lineal completo.
+    """
+    ids, geoms, tree = index
+    if geometry.is_empty:
+        return None
+    geom_type = geometry.geom_type
+    if geom_type in ("Point", "MultiPoint"):
+        point = geometry if geom_type == "Point" \
+            else geometry.representative_point()
+        try:
+            raw = tree.query(point, predicate="intersects")
+        except Exception:  # noqa: BLE001 - consulta fallida: camino lineal
+            return _attractor_zone(geometry, zones, sp)
+        hits = raw.tolist() if hasattr(raw, "tolist") else list(raw)
+        if hits and isinstance(hits[0], (list, tuple)):
+            hits = hits[1] if len(hits) > 1 else []
+        for idx in sorted(int(i) for i in hits):
+            zone_id = ids[idx]
+            zone_geom = geoms[idx]
+            try:
+                if zone_geom.covers(point):
+                    return zone_id
+            except Exception:  # noqa: BLE001 - probar contains
+                try:
+                    if zone_geom.contains(point):
+                        return zone_id
+                except Exception:  # noqa: BLE001
+                    continue
+        return None
+    if geom_type in ("Polygon", "MultiPolygon"):
+        try:
+            raw = tree.query(geometry, predicate="intersects")
+        except Exception:  # noqa: BLE001 - consulta fallida: camino lineal
+            return _attractor_zone(geometry, zones, sp)
+        hits = raw.tolist() if hasattr(raw, "tolist") else list(raw)
+        if hits and isinstance(hits[0], (list, tuple)):
+            hits = hits[1] if len(hits) > 1 else []
+        best_zone = None
+        best_area = 0.0
+        for idx in sorted(int(i) for i in hits):
+            zone_id = ids[idx]
+            zone_geom = geoms[idx]
+            try:
+                overlap = float(sp.area(geometry.intersection(zone_geom)))
+            except Exception:  # noqa: BLE001 - zona inválida: se ignora
+                continue
+            if overlap > best_area:
+                best_area = overlap
+                best_zone = zone_id
+        return best_zone
+    return None
+
+
 def _attractor_weight(feature, geometry, sp):
     """Peso de UNA feature y su fuente, con la cadena de prioridad documentada:
 
@@ -1090,6 +1222,7 @@ def _aggregate_attractor_weights(attractor_features, zones):
     """Implementación común: devuelve ``(weights, notes, stats)``."""
     sp = _shapely_for_attractors()
     zones = dict(zones or {})
+    zone_index = _build_attractor_zone_index(zones, sp)
     stats = {"capacity": 0, "area": 0, "category": 0,
              "fallback_zones": 0, "features_out": 0}
     notes: list[str] = []
@@ -1110,7 +1243,9 @@ def _aggregate_attractor_weights(attractor_features, zones):
         if geometry is None or geometry.is_empty:
             invalid_geometry += 1
             continue
-        zone_id = _attractor_zone(geometry, zones, sp)
+        zone_id = (_attractor_zone_indexed(geometry, zones, sp, zone_index)
+                   if zone_index is not None
+                   else _attractor_zone(geometry, zones, sp))
         if zone_id is None:
             stats["features_out"] += 1
             continue
diff --git a/src/matsimkit/building_heights.py b/src/matsimkit/building_heights.py
index bb540ba..b1393cc 100644
--- a/src/matsimkit/building_heights.py
+++ b/src/matsimkit/building_heights.py
@@ -179,7 +179,8 @@ def _decode(raw: bytes) -> str:
         return raw.decode("latin-1")
 
 
-def _read_dbf(dbf_path: str) -> tuple[list[_DbfField], list[dict[str, str] | None]]:
+def _read_dbf(dbf_path: str, keep_fields=None
+              ) -> tuple[list[_DbfField], list[dict[str, str] | None]]:
     """Lee un .dbf dBase III/IV → (campos, filas como {campo: texto crudo}).
 
     Sin GDAL: cabecera de 32 bytes, descriptores de campo de 32 bytes
@@ -188,6 +189,12 @@ def _read_dbf(dbf_path: str) -> tuple[list[_DbfField], list[dict[str, str] | Non
     nunca colapso silencioso): cabecera incoherente, record_len < 1 + Σ
     anchos, campos memo/binarios ('M'/'B', exigen un .dbt que no se lee) y
     nombres de campo duplicados (case-insensitive).
+
+    `keep_fields`: colección opcional de nombres (case-insensitive) a
+    DECODIFICAR en las filas; el resto de columnas se saltea pero se siguen
+    validando y contabilizando en `record_len`. ``None`` decodifica todas.
+    Los descriptores devueltos son SIEMPRE todos los campos del .dbf (para
+    mensajes de error y búsqueda de nombres).
     """
     who = f"{dbf_path}"
     with open(dbf_path, "rb") as fh:
@@ -248,6 +255,8 @@ def _read_dbf(dbf_path: str) -> tuple[list[_DbfField], list[dict[str, str] | Non
             f"{who}: .dbf truncado: declara {n_records} registros pero el "
             "cuerpo es más corto; volvé a descargar el tile.")
     widths = [f.length for f in fields]
+    wanted = (None if keep_fields is None
+              else {str(name).lower() for name in keep_fields})
     rows: list[dict[str, str] | None] = []
     for r in range(n_records):
         rec = data[header_len + r * record_len:
@@ -258,7 +267,8 @@ def _read_dbf(dbf_path: str) -> tuple[list[_DbfField], list[dict[str, str] | Non
         values: dict[str, str] = {}
         off = 1
         for f, w in zip(fields, widths):
-            values[f.name] = _decode(rec[off:off + w])
+            if wanted is None or f.name.lower() in wanted:
+                values[f.name] = _decode(rec[off:off + w])
             off += w
         rows.append(values)
     return fields, rows
@@ -425,14 +435,25 @@ def _read_shp_records(shp_path: str, notes: list[str] | None
 # Lectura combinada SHP + DBF
 # --------------------------------------------------------------------------- #
 
-def _single_ring_geometries(geometries, n: int, sp):
+#: Tamaño de lote al construir en bloque los Polygon de un anillo.
+_SINGLE_RING_BATCH = 2048
+
+
+def _single_ring_geometries(geometries, n: int, sp, indices=None):
     """shapely 2: construye en BLOQUE los ``Polygon`` de registros de 1 anillo.
 
-    Devuelve una lista de largo ``n`` (``None`` para registros multi-anillo o
-    sin geometría), o ``None`` si shapely < 2 o la construcción en bloque
-    falla — el llamador usa entonces `_rings_to_geom` por registro, con el
+    Devuelve una lista de largo ``n`` (``None`` para registros multi-anillo,
+    sin geometría o con anillo corrupto), o ``None`` si shapely < 2 / falta
+    numpy — el llamador usa entonces `_rings_to_geom` por registro, con el
     MISMO comportamiento y errores que antes.
 
+    La construcción vectorizada se hace en LOTES (`_SINGLE_RING_BATCH`): si
+    un lote se rechaza (p. ej. un anillo corrupto), se reintenta anillo por
+    anillo DENTRO de ese lote; los anillos válidos se construyen y el
+    corrupto queda ``None`` (el error aislado va a notas del lector, no
+    invalida el tile entero). Si `indices` no es None, solo se materializan
+    esos registros (usado por el filtro de bbox).
+
     Solo se vectoriza el caso de UN anillo: `_rings_to_geom` devuelve ahí
     ``Polygon(rings[0])`` sin análisis de paridad, y
     ``shapely.polygons(shapely.linearrings(...))`` con los mismos float64
@@ -444,34 +465,100 @@ def _single_ring_geometries(geometries, n: int, sp):
     polygons = getattr(sp, "polygons", None)
     if linearrings is None or polygons is None:     # shapely < 2
         return None
-    positions: list[int] = []
-    lengths: list[int] = []
-    flat: list[tuple[float, float]] = []
+    selected = None if indices is None else {int(i) for i in indices}
+    entries: list[tuple[int, list]] = []
     for i in range(n):
+        if selected is not None and i not in selected:
+            continue
         rings, _stype = geometries[i]
         if rings is None or len(rings) != 1:
             continue
-        positions.append(i)
-        ring = rings[0]
-        lengths.append(len(ring))
-        flat.extend(ring)
-    if not positions:
+        entries.append((i, rings[0]))
+    if not entries:
         return [None] * n
     try:
         import numpy as np      # import perezoso (shapely 2 ya lo requiere)
-        coords = np.asarray(flat, dtype=float)
-        indices = np.repeat(
-            np.arange(len(positions), dtype=np.int32), lengths)
-        shell_rings = linearrings(coords, indices=indices)
-        polys = polygons(shell_rings)
-    except Exception:  # noqa: BLE001 - shapely 2 ausente o anillo corrupto
+    except Exception:  # noqa: BLE001 - sin numpy, camino por registro
         return None
-    out = [None] * n
-    for i, poly in zip(positions, polys):
-        out[i] = poly
+    out: list = [None] * n
+    for start in range(0, len(entries), _SINGLE_RING_BATCH):
+        batch = entries[start:start + _SINGLE_RING_BATCH]
+        positions = [i for i, _ring in batch]
+        lengths = [len(ring) for _i, ring in batch]
+        flat = [pt for _i, ring in batch for pt in ring]
+        try:
+            coords = np.asarray(flat, dtype=float)
+            idx = np.repeat(
+                np.arange(len(batch), dtype=np.int32), lengths)
+            shell_rings = linearrings(coords, indices=idx)
+            polys = polygons(shell_rings)
+            for i, poly in zip(positions, polys):
+                out[i] = poly
+            continue
+        except Exception:  # noqa: BLE001 - lote con algún anillo corrupto
+            pass
+        # Reintento anillo por anillo dentro del lote: los válidos se
+        # conservan; el corrupto queda None y el lector lo reporta en notes.
+        for i, ring in batch:
+            try:
+                coords = np.asarray(ring, dtype=float)
+                indices = np.zeros(len(ring), dtype=np.int32)
+                shell_rings = linearrings(coords, indices=indices)
+                out[i] = polygons(shell_rings)[0]
+            except Exception:  # noqa: BLE001 - anillo aislado corrupto
+                out[i] = None
     return out
 
 
+def _normalize_bbox_wgs84(bbox):
+    """Valida `bbox_wgs84` (xmin, ymin, xmax, ymax) o devuelve None."""
+    if bbox is None:
+        return None
+    try:
+        xmin, ymin, xmax, ymax = (float(v) for v in bbox)
+    except (TypeError, ValueError) as exc:
+        raise ValueError(
+            "read_globfp_shapefile: bbox_wgs84 debe ser una tupla "
+            f"(xmin, ymin, xmax, ymax) de 4 números; llegó {bbox!r}.") from exc
+    if not all(math.isfinite(v) for v in (xmin, ymin, xmax, ymax)):
+        raise ValueError(
+            f"read_globfp_shapefile: bbox_wgs84 con valores no finitos "
+            f"({bbox!r}).")
+    if xmin > xmax or ymin > ymax:
+        raise ValueError(
+            f"read_globfp_shapefile: bbox_wgs84 invertido ({bbox!r}); se "
+            "esperaba (xmin, ymin, xmax, ymax).")
+    return xmin, ymin, xmax, ymax
+
+
+def _rings_in_bbox(rings, bbox) -> bool:
+    """¿La bbox de los anillos crudos intersecta `bbox` (inclusive)?
+
+    Anillos vacíos o con coordenadas no finitas se conservan (True): el
+    llamador emitirá la nota correspondiente; el filtro solo descarta
+    polígonos claramente fuera del escenario.
+    """
+    bxmin, bymin, bxmax, bymax = bbox
+    rxmin = rymin = math.inf
+    rxmax = rymax = -math.inf
+    for ring in rings:
+        for x, y in ring:
+            if not (math.isfinite(x) and math.isfinite(y)):
+                return True
+            if x < rxmin:
+                rxmin = x
+            if x > rxmax:
+                rxmax = x
+            if y < rymin:
+                rymin = y
+            if y > rymax:
+                rymax = y
+    if rxmin == math.inf:
+        return True
+    return not (rxmax < bxmin or rxmin > bxmax
+                or rymax < bymin or rymin > bymax)
+
+
 def read_globfp_shapefile(
     shp_path: str,
     *,
@@ -479,6 +566,7 @@ def read_globfp_shapefile(
     bid_field: str | None = None,
     crs: str = "EPSG:4326",
     notes: list[str] | None = None,
+    bbox_wgs84: tuple[float, float, float, float] | None = None,
 ) -> list[GlobfpRecord]:
     """Lee un tile 3D-GloBFP (.shp + .dbf, SIN GDAL) → `GlobfpRecord`s.
 
@@ -496,16 +584,27 @@ def read_globfp_shapefile(
     - `notes`: lista opcional donde se acumulan notas (GH-W001 altura
       inválida omitida, GH-W002 geometría no utilizable, GH-W003 .shp/.dbf
       desalineados).
+    - `bbox_wgs84`: bbox opcional ``(xmin, ymin, xmax, ymax)`` en WGS84 del
+      **escenario completo (radios + edificios)**; los registros cuyo
+      polígono (anillos crudos del .shp) cae totalmente fuera se descartan
+      ANTES de construir geometrías shapely. ``None`` mantiene el
+      comportamiento idéntico al histórico; un bbox que contiene todo el
+      escenario da la MISMA salida que ``None``.
+
+    `height_field` y `bid_field` son las ÚNICAS columnas del .dbf que se
+    decodifican (`_read_dbf(keep_fields=...)`); el resto solo se valida.
 
     Registros omitidos (no un error): altura no finita o ≤ 0, geometría
-    nula/tipo no soportado, registro DBF borrado, sin anillos válidos. La
-    correspondencia .shp/.dbf es por posición (hasta el min de ambos).
+    nula/tipo no soportado, registro DBF borrado, sin anillos válidos, o un
+    anillo corrupto aislado (nota GH-W002; ya no invalida el tile entero).
+    La correspondencia .shp/.dbf es por posición (hasta el min de ambos).
 
     Exige `shapely` (extra ``geo``): `GeoUnavailable` si falta.
     """
     if not str(crs or "").strip():
         raise ValueError("read_globfp_shapefile: crs vacío; pasá un CRS "
                          "válido (p. ej. 'EPSG:4326').")
+    bbox = _normalize_bbox_wgs84(bbox_wgs84)
     shp_path = os.fspath(shp_path)
     if not os.path.isfile(shp_path):
         raise ValueError(
@@ -520,7 +619,10 @@ def read_globfp_shapefile(
             f"'{shp_path}'; el tile de 3D-GloBFP trae .shp/.dbf/.shx — si lo "
             "borraste, volvé a descargar el tile.")
 
-    fields, rows = _read_dbf(dbf_path)
+    keep_fields = {height_field}
+    if bid_field:
+        keep_fields.add(bid_field)
+    fields, rows = _read_dbf(dbf_path, keep_fields=keep_fields)
     height_key = next((f.name for f in fields
                        if f.name.lower() == height_field.lower()), None)
     if height_key is None:
@@ -546,10 +648,21 @@ def read_globfp_shapefile(
               f"{len(geometries)} geometrías y el .dbf {len(rows)} "
               "registros: se emparejan por posición hasta el min.")
     n = min(len(geometries), len(rows))
-    single_geoms = _single_ring_geometries(geometries, n, sp)
+    keep_indices = None
+    if bbox is not None:
+        keep: set[int] = set()
+        for i in range(n):
+            rings, _stype = geometries[i]
+            if not rings or _rings_in_bbox(rings, bbox):
+                keep.add(i)
+        keep_indices = keep
+    single_geoms = _single_ring_geometries(
+        geometries, n, sp, indices=keep_indices)
 
     records: list[GlobfpRecord] = []
     for i in range(n):
+        if keep_indices is not None and i not in keep_indices:
+            continue
         row = rows[i]
         if row is None:             # registro DBF borrado: sin nota (habitual)
             continue
@@ -581,10 +694,24 @@ def read_globfp_shapefile(
             try:
                 geom = _rings_to_geom(rings, sp)
             except (ValueError, TypeError) as exc:
+                if len(rings) == 1:
+                    _note(notes, _W002,
+                          f"registro {i + 1} de "
+                          f"'{os.path.basename(shp_path)}': anillo corrupto "
+                          f"({exc}): sin geometría utilizable: se omite.")
+                    continue
                 raise ValueError(
                     f"read_globfp_shapefile: registro {i + 1} de "
                     f"'{os.path.basename(shp_path)}': geometría corrupta "
                     f"({exc}); volvé a descargar el tile.") from exc
+            except Exception as exc:  # noqa: BLE001 - error GEOS del anillo
+                if len(rings) == 1:
+                    _note(notes, _W002,
+                          f"registro {i + 1} de "
+                          f"'{os.path.basename(shp_path)}': anillo corrupto "
+                          f"({exc}): sin geometría utilizable: se omite.")
+                    continue
+                raise
         if geom is None or geom.is_empty:
             _note(notes, _W002,
                   f"registro {i + 1} de '{os.path.basename(shp_path)}': sin "
@@ -603,18 +730,24 @@ def read_globfp_shapefile(
 # --------------------------------------------------------------------------- #
 
 def _best_overlap(bpoly, cands, records: list[GlobfpRecord],
-                  rec_areas, b_area, sp) -> GlobfpRecord | None:
+                  rec_polys, rec_areas: dict[int, float], b_area,
+                  sp) -> GlobfpRecord | None:
     """Mejor registro solapado: intersección de área POSITIVA (review: una
     tangencia — borde compartido, área 0 — NO asigna altura); desempate por
     mayor IoU, luego mayor área de solape, luego menor índice (orden de
-    entrada)."""
+    entrada). `rec_areas` es un dict perezoso: el área de un registro se
+    calcula solo la primera vez que aparece en algún solape."""
     best, best_key = None, None
     for ci in cands:
         rec = records[ci]
         inter = float(sp.area(sp.intersection(bpoly, rec.polygon)))
         if inter <= 0.0:
             continue                    # tangencia (o sin contacto real)
-        denom = b_area + rec_areas[ci] - inter
+        rec_area = rec_areas.get(ci)
+        if rec_area is None:
+            rec_area = float(sp.area(rec_polys[ci]))
+            rec_areas[ci] = rec_area
+        denom = b_area + rec_area - inter
         iou = inter / denom if denom > 0.0 else 0.0
         key = (iou, inter, -ci)
         if best_key is None or key > best_key:
@@ -682,11 +815,10 @@ def apply_heights(
         return [], HeightsReport(notes=tuple(notes))
 
     hits: dict[int, list[int]] = {}
-    rec_areas: list[float] = []
+    rec_polys = [r.polygon for r in valid]
+    rec_areas: dict[int, float] = {}
     if valid:
-        tree = sp.strtree.STRtree([r.polygon for r in valid])
-        rec_areas = [float(a) for a in sp.area(
-            [r.polygon for r in valid])]
+        tree = sp.strtree.STRtree(rec_polys)
         bpolys = [b.polygon for b in buildings]
         # shapely 2: query con array de entrada devuelve (2, N): fila 0 =
         # índice del input (edificio), fila 1 = índice del árbol (registro).
@@ -709,8 +841,8 @@ def apply_heights(
             out.append(replace(b))
         else:
             cands = hits.get(bi)
-            rec = (_best_overlap(b.polygon, cands, valid, rec_areas,
-                                 b_areas[bi], sp)
+            rec = (_best_overlap(b.polygon, cands, valid, rec_polys,
+                                 rec_areas, b_areas[bi], sp)
                    if cands else None)
             if rec is None:                            # regla 5: default
                 counts["default"] += 1
@@ -748,13 +880,16 @@ def allocate_with_heights(
     rng=None,
     fallback_radius_m: float = DEFAULT_FALLBACK_RADIUS_M,
 ) -> AllocationResult:
-    """Conveniencia H2b: `apply_heights` + `allocate_population` en una
-    llamada. NO se usa en el flujo del plugin: `run_pipeline` hace el orden
-    completo `apply_heights` → `classify_buildings` → `allocate_population`.
-
-    OJO: esta conveniencia SALTA `classify_buildings`, así que NO aplica
-    exclusiones por POI ni clasificación de aptitud (esas reglas se perderían
-    en silencio). Para el flujo completo usá el orden inline del pipeline.
+    """Conveniencia H2b OBSOLETA (deprecada): `apply_heights` +
+    `allocate_population` en una llamada. NO usar en código nuevo ni en el
+    plugin: `run_pipeline` hace el orden completo `apply_heights` →
+    `classify_buildings` → `allocate_population`.
+
+    .. deprecated::
+       Salta `classify_buildings`, así que NO aplica exclusiones por POI ni
+       clasificación de aptitud (esas reglas se perderían en silencio). Se
+       conserva por compatibilidad sin cambios de comportamiento; para el
+       flujo completo usá el orden inline del pipeline.
 
     Los edificios con altura de la cadena entran al reparto de H2 con su
     peso área×pisos real (los pisos salen de la altura GloBFP). Devuelve
diff --git a/src/matsimkit/building_localization.py b/src/matsimkit/building_localization.py
index f235c0b..b2e2027 100644
--- a/src/matsimkit/building_localization.py
+++ b/src/matsimkit/building_localization.py
@@ -34,8 +34,11 @@ corre en `population_logic.py` antes de llamarlo; transformaciones reales via
 Pendiente documentado:
 - `load_radios_gpkg` / `load_buildings_gpkg` se difieren (diseño §5.1): los
   insumos GPKG se materializan a estas estructuras en el plugin.
-- `HouseholdPlace.person_ids`: exige el CSV canónico (H4,
-  `population_synth.py`); hoy el hogar se ubica sin miembros.
+
+H4 (`population_synth.py`, IPU + CSV canónico) ya está implementado: la
+relación hogar→personas vive en ``households`` de `assign_destinations`
+(cargada con `load_households_csv`); `HouseholdPlace` no carga `person_ids`
+porque cada hogar se ubica una sola vez y sus personas se expanden en H3.
 """
 from __future__ import annotations
 
@@ -43,6 +46,7 @@ import bisect
 import json
 import math
 import random
+import weakref
 from collections import Counter
 from dataclasses import dataclass, field
 from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence
@@ -276,18 +280,48 @@ def floors_of(b: Building) -> int:
     return max(1, round(h / 3.0))
 
 
+#: Caché por edificio de ``(área, apto)``. Building es frozen y su polígono
+#: shapely inmutable, así que el valor no puede quedar obsoleto; la clave
+#: débil evita retener edificios (se libera con el Building). Si el objeto
+#: no es hashable/weakref-able, se calcula directo sin cachear.
+_BUILDING_METRICS: "weakref.WeakKeyDictionary[Building, tuple[float | None, bool]]" = (
+    weakref.WeakKeyDictionary())
+
+
+def _building_metrics(b: Building, sp) -> tuple[float | None, bool]:
+    """``(área_m2, apto)`` de un edificio, cacheado de forma segura por
+    edificio: compartido por `classify_buildings`, `_zone_split` y los pesos
+    de `_zone_items_with_weights` (una sola llamada a ``sp.area`` por
+    edificio)."""
+    try:
+        cached = _BUILDING_METRICS.get(b)
+    except TypeError:  # objeto no hashable/weakref-able: sin cache
+        cached = None
+    if cached is not None:
+        return cached
+    poly = b.polygon
+    if poly is None or poly.is_empty:
+        result: tuple[float | None, bool] = (None, False)
+    else:
+        area = float(sp.area(poly))
+        if area < MIN_APT_AREA_M2:
+            apt = False
+        elif area <= MAX_APT_AREA_M2:
+            apt = True
+        else:
+            apt = floors_of(b) >= 3
+        result = (area, apt)
+    try:
+        _BUILDING_METRICS[b] = result
+    except TypeError:
+        pass
+    return result
+
+
 def _apt(b: Building, sp) -> bool:
     """Regla de aptitud sin POIs (§5.2): 12 ≤ área ≤ 500 m²; > 500 solo si
     floors >= 3. Geometría nula/vacía ⇒ no apto."""
-    poly = b.polygon
-    if poly is None or poly.is_empty:
-        return False
-    area = float(sp.area(poly))
-    if area < MIN_APT_AREA_M2:
-        return False
-    if area <= MAX_APT_AREA_M2:
-        return True
-    return floors_of(b) >= 3
+    return _building_metrics(b, sp)[1]
 
 
 def _resolve_poi_rules(poi_rules: Mapping[str, str] | None) -> dict[str, str]:
@@ -410,6 +444,7 @@ class _Item:
     y: float
     source: str            # Building.source o "pseudo"
     floors: int            # pisos fijados al crear el item (pseudo ⇒ 1)
+    area: float            # área_m2 cacheada al crear el item
 
 
 @dataclass
@@ -437,7 +472,13 @@ def _zone_split(radios: Sequence[Radio], buildings: Sequence[Building],
     radio_polys = [r.polygon for r in radios]
     tree = sp.strtree.STRtree(radio_polys)
 
-    apt_idx = [i for i, b in enumerate(buildings) if _apt(b, sp)]
+    apt_idx: list[int] = []
+    building_areas: dict[int, float] = {}
+    for i, b in enumerate(buildings):
+        area, is_apt = _building_metrics(b, sp)
+        if is_apt:
+            apt_idx.append(i)
+            building_areas[i] = float(area)
     hit: dict[int, int] = {}
     if apt_idx:
         rep = sp.point_on_surface([buildings[i].polygon for i in apt_idx])
@@ -459,7 +500,7 @@ def _zone_split(radios: Sequence[Radio], buildings: Sequence[Building],
         pt = rep[pos]
         zone_items[radios[t].zone_id].append(
             _Item(b.bid, b.polygon, float(pt.x), float(pt.y), b.source,
-                  floors_of(b)))
+                  floors_of(b), building_areas[bi]))
 
     buildings_discarded = len(apt_idx) - len(hit)
     buildings_not_apt = len(buildings) - len(apt_idx)
@@ -488,7 +529,7 @@ def _zone_split(radios: Sequence[Radio], buildings: Sequence[Building],
                 "el punto representativo (toda la población en un punto).")
             zone_items[r.zone_id].append(
                 _Item(f"{r.zone_id}#pseudo", poly, float(pt.x), float(pt.y),
-                      "pseudo", 1))
+                      "pseudo", 1, float(sp.area(poly))))
 
     height_sources = Counter(it.source
                              for items in zone_items.values() for it in items)
@@ -523,11 +564,12 @@ def _borrow(zone_id: str, poly, radios: Sequence[Radio], radio_polys,
     return None
 
 
-def _zone_items_with_weights(core: _Core, zone_id: str, sp):
-    """Items de la zona ordenados por bid con peso área×pisos (los pisos
-    quedaron fijados al crear cada _Item, desde el Building original)."""
+def _zone_items_with_weights(core: _Core, zone_id: str):
+    """Items de la zona ordenados por bid con peso área×pisos (los pisos y
+    el área quedaron fijados al crear cada _Item, desde el Building original;
+    no se recalcula ``sp.area``)."""
     items = sorted(core.zone_items.get(zone_id, ()), key=lambda it: it.bid)
-    weights = [float(sp.area(it.poly)) * it.floors for it in items]
+    weights = [it.area * it.floors for it in items]
     return items, weights
 
 
@@ -564,7 +606,7 @@ def allocate_population(
     for r in radios:
         if r.population <= 0:
             continue
-        items, weights = _zone_items_with_weights(core, r.zone_id, sp)
+        items, weights = _zone_items_with_weights(core, r.zone_id)
         counts = _largest_remainder(r.population, weights,
                                     [it.bid for it in items], rng)
         for it, count, w in zip(items, counts, weights):
@@ -670,7 +712,7 @@ def distribute_variables(
         wanted = [v for v in names if v in r.variables]
         if not wanted:
             continue
-        items, weights = _zone_items_with_weights(core, r.zone_id, sp)
+        items, weights = _zone_items_with_weights(core, r.zone_id)
         if not items:
             raise ValueError(
                 f"distribute_variables: la zona {r.zone_id!r} tiene variables "
diff --git a/src/matsimkit/counts.py b/src/matsimkit/counts.py
index e5be9e3..35e4346 100644
--- a/src/matsimkit/counts.py
+++ b/src/matsimkit/counts.py
@@ -58,12 +58,12 @@ import csv
 import io
 import os
 import re
-import unicodedata
 from dataclasses import dataclass, field
 from datetime import date
 
 from . import compress
 from .io import xmlmini
+from .textnorm import normalize_header as _normalize_header
 
 __all__ = [
     "CountsError",
@@ -776,12 +776,6 @@ def detect_delimiter(header_line: str) -> str:
     return best if counts[best] > 0 else ","
 
 
-def _normalize_header(text: str) -> str:
-    """Encabezado comparable: sin acentos, minúsculas y solo alfanumérico."""
-    decomposed = unicodedata.normalize("NFKD", text or "")
-    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
-    return "".join(ch for ch in without_accents.lower() if ch.isalnum())
-
 
 def _find_column(headers: list[str], aliases: tuple[str, ...]) -> int | None:
     """Índice de la columna que coincide con la prioridad de alias.
diff --git a/src/matsimkit/crs.py b/src/matsimkit/crs.py
index 565232e..64d0352 100644
--- a/src/matsimkit/crs.py
+++ b/src/matsimkit/crs.py
@@ -28,6 +28,8 @@ from __future__ import annotations
 import threading
 from typing import Protocol
 
+from .model import parse_epsg
+
 #: Serializa pyproj porque PROJ no es thread-safe en QGIS (ver docstring).
 _PYPROJ_LOCK = threading.Lock()
 
@@ -158,3 +160,104 @@ def transform_point(x: float, y: float, src: str, dst: str) -> tuple[float, floa
 def plausible_wgs84(lon: float, lat: float) -> bool:
     """Heurística CRS-002: ¿lon/lat dentro de rangos terrestres plausibles?"""
     return -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0
+
+
+# --------------------------------------------------------------------------- #
+# Detección de CRS geográfico (fuente única; osm_import la re-exporta)
+
+#: Códigos EPSG geográficos habituales (lat/lon). Un CRS geográfico en MATSim
+#: produce longitudes/velocidades sin sentido; se rechaza antes de lanzar.
+_GEOGRAPHIC_EPSG = {4326, 4258, 4269, 4277, 4283, 4171, 4322, 4979}
+
+#: EPSG proyectados conocidos → definición proj4 para ``netconvert --proj``.
+_KNOWN_PROJ4 = {
+    2154: ("+proj=lcc +lat_0=46.5 +lon_0=3 +lat_1=49 +lat_2=44 "
+           "+x_0=700000 +y_0=6600000 +ellps=GRS80 "
+           "+towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
+    3035: ("+proj=laea +lat_0=52 +lon_0=10 +x_0=4321000 +y_0=3210000 "
+           "+ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
+    3857: ("+proj=merc +a=6378137 +b=6378137 +lat_ts=0 +lon_0=0 "
+           "+x_0=0 +y_0=0 +k=1 +units=m +nadgrids=@null +wktext "
+           "+no_defs"),
+}
+
+#: Serializa las llamadas a osr hechas desde el núcleo (osr no es thread-safe;
+#: el diálogo las lanza en la GUI y `build_conversion_plan` en el QgsTask).
+_OSR_LOCK = threading.Lock()
+
+
+def _host_osr():
+    """``(osr, lock)`` del anfitrión (QGIS) si matsimkit recibió ese backend.
+
+    Dentro de QGIS el plugin registra ``OsrCrsBackend`` con
+    ``matsimkit.crs.set_backend``: es el PROJ del propio proceso. Usarlo aquí
+    evita importar pyproj en el diálogo OSM (dos runtimes PROJ en el mismo
+    proceso → ``access violation``). En la CLI el backend es pyproj y este
+    helper devuelve ``None``; sin pyproj ni osr, también.
+
+    El import de osgeo es perezoso y tolerante: matsimkit no depende de GDAL
+    (igual que ``lxml`` en :mod:`matsimkit.compress`). Solo se usa si está.
+    Devuelve además el lock del backend (``OsrCrsBackend.lock``) para
+    serializar TODAS las llamadas osr del proceso con un único lock; el
+    backend comparte ese objeto con el lock de sus propias transformaciones.
+    Sin backend osr, ``(None, None)``.
+    """
+    try:
+        backend = get_backend()
+    except Exception:  # noqa: BLE001 - sin backend se sigue con pyproj
+        return None, None
+    if backend is None or getattr(backend, "name", "") != "osr":
+        return None, None
+    try:
+        from osgeo import osr
+    except Exception:  # noqa: BLE001 - import roto no tumba el slot llamador
+        return None, None
+    return osr, getattr(backend, "lock", None)
+
+
+def _osr_is_geographic(osr, text: str, lock) -> bool | None:
+    """``is_geographic_crs`` con el osr del anfitrión (``None`` si duda)."""
+    if lock is None:
+        lock = _OSR_LOCK
+    try:
+        with lock:
+            srs = osr.SpatialReference()
+            if srs.SetFromUserInput(text) != 0:
+                return None
+            if srs.IsGeographic():
+                return True
+            if srs.IsProjected():
+                return False
+    except Exception:  # noqa: BLE001 - motor del anfitrión o CRS inválido
+        return None
+    return None
+
+
+def is_geographic_crs(crs: str) -> bool | None:
+    """True/False si se puede determinar; ``None`` si el CRS es desconocido."""
+    text = str(crs or "").strip()
+    if not text:
+        return None
+    if text.upper() in ("WGS84", "WGS 84", "EPSG:4326"):
+        return True
+    epsg = parse_epsg(text)
+    if epsg is not None:
+        if epsg in _GEOGRAPHIC_EPSG:
+            return True
+        if epsg in _KNOWN_PROJ4 or 32601 <= epsg <= 32660 \
+                or 32701 <= epsg <= 32760 or 25828 <= epsg <= 25838:
+            return False
+    osr, lock = _host_osr()
+    if osr is not None:
+        return _osr_is_geographic(osr, text, lock)
+    try:  # pyproj es opcional (extra "fast"); backend de la CLI.
+        import pyproj
+
+        obj = pyproj.CRS.from_user_input(text)
+    except Exception:  # noqa: BLE001 - dependencia opcional o CRS inválido
+        return None
+    if obj.is_geographic:
+        return True
+    if obj.is_projected:
+        return False
+    return None
diff --git a/src/matsimkit/osm_import.py b/src/matsimkit/osm_import.py
index 4891146..f897d34 100644
--- a/src/matsimkit/osm_import.py
+++ b/src/matsimkit/osm_import.py
@@ -42,12 +42,18 @@ import os
 import shutil
 import stat
 import sysconfig
-import threading
 import zipfile
 from dataclasses import dataclass
 from typing import Iterable, Mapping
 from xml.sax.saxutils import quoteattr
 
+from .crs import (  # noqa: F401 - re-export histórico de is_geographic_crs
+    _GEOGRAPHIC_EPSG,
+    _KNOWN_PROJ4,
+    _OSR_LOCK,
+    _host_osr,
+    is_geographic_crs,
+)
 from .model import parse_epsg
 
 #: Herramientas soportadas (valores estables para `QgsSettings`).
@@ -93,22 +99,6 @@ PT2MATSIM_JAR_URL = (
     "https://repo.matsim.org/repository/matsim/org/matsim/pt2matsim/"
     f"{PT2MATSIM_RELEASE}/pt2matsim-{PT2MATSIM_RELEASE}-shaded.jar")
 
-#: Códigos EPSG geográficos habituales (lat/lon). Un CRS geográfico en MATSim
-#: produce longitudes/velocidades sin sentido; se rechaza antes de lanzar.
-_GEOGRAPHIC_EPSG = {4326, 4258, 4269, 4277, 4283, 4171, 4322, 4979}
-
-#: EPSG proyectados conocidos → definición proj4 para ``netconvert --proj``.
-_KNOWN_PROJ4 = {
-    2154: ("+proj=lcc +lat_0=46.5 +lon_0=3 +lat_1=49 +lat_2=44 "
-           "+x_0=700000 +y_0=6600000 +ellps=GRS80 "
-           "+towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
-    3035: ("+proj=laea +lat_0=52 +lon_0=10 +x_0=4321000 +y_0=3210000 "
-           "+ellps=GRS80 +towgs84=0,0,0,0,0,0,0 +units=m +no_defs"),
-    3857: ("+proj=merc +a=6378137 +b=6378137 +lat_ts=0 +lon_0=0 "
-           "+x_0=0 +y_0=0 +k=1 +units=m +nadgrids=@null +wktext "
-           "+no_defs"),
-}
-
 
 #: ``wayDefaultParams`` de ``OsmConverterConfigGroup.createDefaultConfig()``
 #: (rama master de matsim-org/pt2matsim). SON OBLIGATORIOS: en
@@ -436,59 +426,8 @@ def check_netconvert(netconvert_exe=None,
 
 
 # -------------------------------------------------------------------- CRS
-
-#: Serializa las llamadas a osr hechas desde el núcleo (osr no es thread-safe;
-#: el diálogo las lanza en la GUI y `build_conversion_plan` en el QgsTask).
-_OSR_LOCK = threading.Lock()
-
-
-def _host_osr():
-    """``(osr, lock)`` del anfitrión (QGIS) si matsimkit recibió ese backend.
-
-    Dentro de QGIS el plugin registra ``OsrCrsBackend`` con
-    ``matsimkit.crs.set_backend``: es el PROJ del propio proceso. Usarlo aquí
-    evita importar pyproj en el diálogo OSM (dos runtimes PROJ en el mismo
-    proceso → ``access violation``). En la CLI el backend es pyproj y este
-    helper devuelve ``None``; sin pyproj ni osr, también.
-
-    El import de osgeo es perezoso y tolerante: matsimkit no depende de GDAL
-    (igual que ``lxml`` en :mod:`matsimkit.compress`). Solo se usa si está.
-    Devuelve además el lock del backend (``OsrCrsBackend.lock``) para
-    serializar TODAS las llamadas osr del proceso con un único lock; el
-    backend comparte ese objeto con el lock de sus propias transformaciones.
-    Sin backend osr, ``(None, None)``.
-    """
-    try:
-        from .crs import get_backend
-
-        backend = get_backend()
-    except Exception:  # noqa: BLE001 - sin backend se sigue con pyproj
-        return None, None
-    if backend is None or getattr(backend, "name", "") != "osr":
-        return None, None
-    try:
-        from osgeo import osr
-    except Exception:  # noqa: BLE001 - import roto no tumba el slot llamador
-        return None, None
-    return osr, getattr(backend, "lock", None)
-
-
-def _osr_is_geographic(osr, text: str, lock) -> bool | None:
-    """``is_geographic_crs`` con el osr del anfitrión (``None`` si duda)."""
-    if lock is None:
-        lock = _OSR_LOCK
-    try:
-        with lock:
-            srs = osr.SpatialReference()
-            if srs.SetFromUserInput(text) != 0:
-                return None
-            if srs.IsGeographic():
-                return True
-            if srs.IsProjected():
-                return False
-    except Exception:  # noqa: BLE001 - motor del anfitrión o CRS inválido
-        return None
-    return None
+# `is_geographic_crs`, `_host_osr` y los EPSG conocidos viven en
+# `matsimkit.crs` (fuente única; aquí se re-exporta `is_geographic_crs`).
 
 
 def _osr_proj4(osr, text: str, lock) -> str:
@@ -512,36 +451,6 @@ def _osr_proj4(osr, text: str, lock) -> str:
     return proj
 
 
-def is_geographic_crs(crs: str) -> bool | None:
-    """True/False si se puede determinar; ``None`` si el CRS es desconocido."""
-    text = str(crs or "").strip()
-    if not text:
-        return None
-    if text.upper() in ("WGS84", "WGS 84", "EPSG:4326"):
-        return True
-    epsg = parse_epsg(text)
-    if epsg is not None:
-        if epsg in _GEOGRAPHIC_EPSG:
-            return True
-        if epsg in _KNOWN_PROJ4 or 32601 <= epsg <= 32660 \
-                or 32701 <= epsg <= 32760 or 25828 <= epsg <= 25838:
-            return False
-    osr, lock = _host_osr()
-    if osr is not None:
-        return _osr_is_geographic(osr, text, lock)
-    try:  # pyproj es opcional (extra "fast"); backend de la CLI.
-        import pyproj
-
-        obj = pyproj.CRS.from_user_input(text)
-    except Exception:  # noqa: BLE001 - dependencia opcional o CRS inválido
-        return None
-    if obj.is_geographic:
-        return True
-    if obj.is_projected:
-        return False
-    return None
-
-
 def _validate_projected(crs: str) -> str:
     text = str(crs or "").strip()
     if not text:
diff --git a/src/matsimkit/population_synth.py b/src/matsimkit/population_synth.py
index f6eba6c..3d3e702 100644
--- a/src/matsimkit/population_synth.py
+++ b/src/matsimkit/population_synth.py
@@ -457,11 +457,15 @@ def _rake(
     # respaldo de mejor esfuerzo: pases secuenciales clásicos de IPF.
     # Cada paso valida denominador/ratio y revierte la celda si alguna
     # multiplicación deja un peso no finito (p. ej. inf * 0 = nan).
+    # La incidencia hogar→celdas no cambia entre pases: se precalcula UNA
+    # vez fuera del bucle (misma lista de afectados, salida idéntica).
+    affected_by_cell = [
+        [i for i, own in enumerate(incidence) if cell in own]
+        for cell, _t in active
+    ]
     for _ in range(max_iter):
         max_rel_err = 0.0
-        for cell, t in active:
-            affected = [
-                i for i, own in enumerate(incidence) if cell in own]
+        for (cell, t), affected in zip(active, affected_by_cell):
             denom = sum(weights[i] for i in affected)
             if not math.isfinite(denom) or denom <= 0.0:
                 max_rel_err = float("inf")
diff --git a/src/matsimkit/population_writer.py b/src/matsimkit/population_writer.py
index e1d61b8..5141f09 100644
--- a/src/matsimkit/population_writer.py
+++ b/src/matsimkit/population_writer.py
@@ -43,7 +43,10 @@ from xml.sax.saxutils import escape, quoteattr
 
 from .io.writers import schema_url_for
 
-__all__ = ["Act", "Leg", "PersonPlan", "InvalidPlanError", "write_population"]
+__all__ = [
+    "Act", "Leg", "PersonPlan", "InvalidPlanError",
+    "PopulationWriteCancelled", "write_population",
+]
 
 #: Únicas versiones de esquema de población aceptadas (population formats).
 _POPULATION_VERSIONS = ("population_v6",)
@@ -65,6 +68,14 @@ class InvalidPlanError(ValueError):
     """Plan o elemento de plan inválido: el mensaje dice persona y regla POP."""
 
 
+class PopulationWriteCancelled(ValueError):
+    """`should_cancel` devolvió True justo antes del reemplazo atómico.
+
+    No se escribió el destino y el temporal se limpió; `run_pipeline` la
+    traduce a `PopulationError(POPULATION_CANCELLED_MSG)`.
+    """
+
+
 @dataclass(frozen=True)
 class Act:
     """Actividad del plan (`<activity>` en population_v6)."""
@@ -316,7 +327,8 @@ def _writer_context(path: str):
 def write_population(path: str, persons: Iterable[PersonPlan], *,
                      crs: str | None = None,
                      version: str = "population_v6",
-                     compression: str | None = None) -> str:
+                     compression: str | None = None,
+                     should_cancel=None) -> str:
     """Escribe `persons` como `population.xml` (population_v6) en streaming.
 
     Cada persona se valida (POP-001/002/003 estricto/004/006: secuencia
@@ -335,6 +347,13 @@ def write_population(path: str, persons: Iterable[PersonPlan], *,
     compartido no seguro con hilos). El temporal de `tempfile.mkstemp`
     conserva su modo restrictivo (0600 en POSIX) y `os.replace` lo mantiene
     en el destino.
+
+    ``should_cancel``: callable opcional ``() -> bool`` consultado
+    INMEDIATAMENTE ANTES de ``os.replace`` del temporal al destino. Si
+    devuelve True se lanza `PopulationWriteCancelled`, se borra el temporal y
+    el destino queda intacto o inexistente (nunca una salida parcial). Una
+    cancelación posterior al ``os.replace`` ya no se observa: la escritura es
+    exitosa (ventana residual igual que el swap del tile).
     """
     _validate_version(version)
     out_path = _resolve_path(path, compression)
@@ -371,6 +390,10 @@ def write_population(path: str, persons: Iterable[PersonPlan], *,
                     "no hay personas que escribir: MATSim rechaza un "
                     "population.xml vacío (POP-002); fallar temprano.")
             fh.write(b"</population>\n")
+        if should_cancel is not None and should_cancel():
+            raise PopulationWriteCancelled(
+                "escritura de population.xml cancelada justo antes de "
+                "reemplazar el destino: no se escribió salida.")
         os.replace(tmp_path, out_path)
         return out_path
     finally:
diff --git a/src/matsimkit/textnorm.py b/src/matsimkit/textnorm.py
new file mode 100644
index 0000000..3c43c0c
--- /dev/null
+++ b/src/matsimkit/textnorm.py
@@ -0,0 +1,30 @@
+"""Normalización Unicode compartida (NFKD) para encabezados y claves.
+
+Única fuente para los helpers que antes estaban duplicados en
+`counts._normalize_header`, `activity_assignment._normalize_header`,
+`activity_assignment._fold_category` y
+`plugin/qgis2matsim/population_logic._fold_field_alias`: puro, stdlib, sin
+QGIS/PyQt.
+"""
+from __future__ import annotations
+
+import unicodedata
+
+__all__ = ["strip_accents", "normalize_key", "normalize_header"]
+
+
+def strip_accents(text: str) -> str:
+    """Quita las marcas combinantes de ``text`` tras descomponer NFKD."""
+    decomposed = unicodedata.normalize("NFKD", text or "")
+    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))
+
+
+def normalize_key(value) -> str:
+    """Clave comparable: str, sin acentos, sin espacios extremos, minúsculas."""
+    return strip_accents(str(value or "")).strip().lower()
+
+
+def normalize_header(text: str) -> str:
+    """Encabezado comparable: sin acentos, minúsculas y solo alfanumérico."""
+    return "".join(
+        ch for ch in strip_accents(text).lower() if ch.isalnum())
diff --git a/tests/test_activity_assignment.py b/tests/test_activity_assignment.py
index 2c7b6f4..6cbb7df 100644
--- a/tests/test_activity_assignment.py
+++ b/tests/test_activity_assignment.py
@@ -22,7 +22,8 @@ from matsimkit.activity_assignment import (SCHOOL_AGE_MIN, DEFAULT_D0,
                                            aggregate_attractor_weights,
                                            aggregate_attractor_weights_with_report,
                                            assign_destinations,
-                                           draw_end_times, load_households_csv,
+                                           draw_end_times, iter_assign_destinations,
+                                           load_households_csv,
                                            load_od_matrix)
 from matsimkit.building_localization import HouseholdPlace
 from matsimkit.io.readers import population_rows_stream
@@ -1033,6 +1034,139 @@ def test_load_households_csv_case_insensitive_boolean_columns(tmp_path):
     assert p2.draft_attributes["IS_STUDENT"] == "TRUE"
 
 
+def _attractor_equivalence_fixture():
+    import shapely
+
+    def sq(x0, y0, x1, y1):
+        return shapely.from_wkt(
+            f"POLYGON(({x0} {y0}, {x1} {y0}, {x1} {y1}, "
+            f"{x0} {y1}, {x0} {y0}))")
+
+    zones = {
+        "Z2": sq(1000, 0, 2000, 1000),
+        "Z1": sq(0, 0, 1000, 1000),
+        "Z3": sq(0, 1000, 1000, 2000),
+        "Z4": sq(2000, 0, 3000, 1000),
+    }
+    features = [
+        # punto en el borde compartido Z1/Z2: empate → zone_id menor (Z1)
+        {"category": "hospital", "capacity": 10.0, "wkt": "POINT (1000 500)"},
+        # punto interior Z2
+        {"category": "empleo", "wkt": "POINT (1500 500)"},
+        # polígono que cruza Z1/Z2 con mayor área en Z2
+        {"category": "comercio", "capacity": 7.0,
+         "wkt": _square_wkt(900, 100, 1500, 300)},
+        # polígono tangente al borde x=3000 de Z4 → fuera (área 0)
+        {"category": "hospital", "capacity": 5.0,
+         "wkt": _square_wkt(3000, 100, 3100, 200)},
+        # polígono con area_m2 y categoría acentuada en Z3
+        {"category": "EDUCACIÓN", "area_m2": 40.0,
+         "wkt": _square_wkt(100, 1100, 200, 1200)},
+        # fuera de todas las zonas
+        {"category": "hospital", "capacity": 99.0,
+         "wkt": "POINT (9000 9000)"},
+        # WKT inválido
+        {"category": "hospital", "capacity": 1.0, "wkt": "NO_ES_WKT"},
+    ]
+    return zones, features
+
+
+def test_attractor_strtree_equals_linear_scan_exact(monkeypatch):
+    from matsimkit import activity_assignment as aa
+
+    zones, features = _attractor_equivalence_fixture()
+    tree_out = aggregate_attractor_weights_with_report(features, zones)
+    # Forzar el camino lineal (escaneo O(N×M) original) y comparar exacto.
+    monkeypatch.setattr(aa, "_build_attractor_zone_index", lambda z, sp: None)
+    linear_out = aggregate_attractor_weights_with_report(features, zones)
+    assert tree_out == linear_out
+    weights, notes, stats = tree_out
+    assert weights == {"Z1": 10.0, "Z2": 8.5, "Z3": 80.0}
+    assert stats["features_out"] == 2
+    assert any("fuera de las zonas" in n for n in notes)
+    assert any("geometría inválida" in n for n in notes)
+
+
+def test_attractor_strtree_scale_benchmark(monkeypatch):
+    import shapely
+
+    from matsimkit import activity_assignment as aa
+
+    # 600 zonas en grilla (20×30 celdas de 10 m) × 2000 atractores repartidos
+    zones = {}
+    for i in range(20):
+        for j in range(30):
+            zid = f"Z{j:02d}_{i:02d}"
+            zones[zid] = shapely.box(j * 10, i * 10, j * 10 + 10,
+                                     i * 10 + 10)
+    features = []
+    for k in range(2000):
+        i, j = k % 20, (k // 20) % 30
+        if k % 3 == 0:
+            features.append({
+                "category": "hospital", "capacity": 2.0,
+                "wkt": f"POLYGON(({j * 10 + 2} {i * 10 + 2}, "
+                       f"{j * 10 + 8} {i * 10 + 2}, {j * 10 + 8} "
+                       f"{i * 10 + 8}, {j * 10 + 2} {i * 10 + 8}, "
+                       f"{j * 10 + 2} {i * 10 + 2}))"})
+        else:
+            features.append({
+                "category": "empleo",
+                "wkt": f"POINT ({j * 10 + 5} {i * 10 + 5})"})
+
+    t0 = time.perf_counter()
+    tree_out = aggregate_attractor_weights_with_report(features, zones)
+    t_tree = time.perf_counter() - t0
+    monkeypatch.setattr(aa, "_build_attractor_zone_index", lambda z, sp: None)
+    t0 = time.perf_counter()
+    linear_out = aggregate_attractor_weights_with_report(features, zones)
+    t_linear = time.perf_counter() - t0
+    print(f"[benchmark 3.1] STRtree={t_tree:.4f}s linear={t_linear:.4f}s "
+          f"speedup={t_linear / t_tree:.1f}x")
+    assert tree_out == linear_out
+    assert len(tree_out[0]) == len(zones)
+    assert t_tree <= t_linear * 1.5 + 0.05, (
+        f"STRtree ({t_tree:.4f}s) más lento que el lineal "
+        f"({t_linear:.4f}s) con datos suficientes")
+
+
+@pytest.mark.parametrize("variant", ["weighted", "zero", "none"])
+def test_iter_assign_destinations_streaming_equivalent_and_progress(
+        variant):
+    zone_points, base_attractors, places, households = \
+        _gravity_reference_fixture()
+    attractors = {
+        "weighted": base_attractors,
+        "zero": {z: 0.0 for z in zone_points},
+        "none": None,
+    }[variant]
+    rng_list = random.Random(7)
+    expected = assign_destinations(
+        places, households, zone_points=zone_points, attractors=attractors,
+        rng=rng_list)
+    seen_progress = []
+    rng_iter = random.Random(7)
+    got = list(iter_assign_destinations(
+        places, households, zone_points=zone_points, attractors=attractors,
+        rng=rng_iter, progress=seen_progress.append))
+    assert got == expected
+    assert rng_iter.getstate() == rng_list.getstate()
+    assert seen_progress[0] == 0 and seen_progress[-1] == 100
+    assert seen_progress == sorted(seen_progress)
+    assert all(0 <= p <= 100 for p in seen_progress)
+    # un callback roto no frena ni consume RNG
+    rng_bad = random.Random(7)
+
+    def boom(_pct):
+        raise RuntimeError("callback roto")
+
+    got_bad = list(iter_assign_destinations(
+        places, households, zone_points=zone_points, attractors=attractors,
+        rng=rng_bad, progress=boom))
+    assert got_bad == expected
+    assert rng_bad.getstate() == rng_list.getstate()
+
+
 def test_fmt_clock_keeps_hours_ge_24_when_activity_crosses_midnight():
     from matsimkit.activity_assignment import _fmt_clock
 
diff --git a/tests/test_building_heights.py b/tests/test_building_heights.py
index bb08969..e30a156 100644
--- a/tests/test_building_heights.py
+++ b/tests/test_building_heights.py
@@ -479,6 +479,88 @@ def test_read_un_anillo_vectorizado_igual_a_polygon(tmp_path):
 # Escala: 20 000 edificios × 5 000 registros < 3 s
 # --------------------------------------------------------------------------- #
 
+def test_read_dbf_decodes_only_requested_fields(tmp_path):
+    from matsimkit.building_heights import _read_dbf
+
+    fields = (("height", "N", 10, 3), ("bid", "C", 12, 0),
+              ("ruido", "C", 20, 0))
+    shp = _tile(tmp_path, [_box_rings(0, 0, 10, 10)],
+                [{"height": "9.5", "bid": "abc", "ruido": "x" * 10}],
+                fields=fields)
+    all_fields, rows = _read_dbf(str(tmp_path / "tile.dbf"),
+                                 keep_fields={"height"})
+    assert [f.name for f in all_fields] == ["height", "bid", "ruido"]
+    assert list(rows[0]) == ["height"]
+    assert rows[0]["height"].strip() == "9.5"
+    recs = read_globfp_shapefile(shp, bid_field="bid")
+    assert len(recs) == 1 and recs[0].bid == "abc"
+    assert recs[0].height_m == 9.5
+
+
+def test_read_bbox_discards_outside_and_matches_full_bbox(tmp_path):
+    shp = _tile(tmp_path,
+                [_box_rings(0, 0, 10, 10),
+                 _box_rings(100, 100, 110, 110)],
+                [{"height": "9.0"}, {"height": "15.0"}])
+    base = read_globfp_shapefile(shp)
+    full = read_globfp_shapefile(
+        shp, bbox_wgs84=(-50.0, -50.0, 200.0, 200.0))
+    assert [r.bid for r in full] == [r.bid for r in base]
+    assert [r.height_m for r in full] == [r.height_m for r in base]
+    assert [r.polygon.wkb for r in full] == [r.polygon.wkb for r in base]
+    clipped = read_globfp_shapefile(
+        shp, bbox_wgs84=(-5.0, -5.0, 20.0, 20.0))
+    assert [r.bid for r in clipped] == ["globfp:1"]
+    assert clipped[0].height_m == 9.0
+    with pytest.raises(ValueError, match="bbox_wgs84"):
+        read_globfp_shapefile(shp, bbox_wgs84=(10.0, 0.0, 0.0, 10.0))
+
+
+def test_read_corrupt_single_ring_isolated_goes_to_notes(tmp_path):
+    nan = float("nan")
+    corrupt = [[(nan, 0.0), (1.0, 0.0), (1.0, 1.0), (nan, 0.0)]]
+    shp = _tile(tmp_path,
+                [_box_rings(0, 0, 10, 10), corrupt,
+                 _box_rings(20, 0, 30, 10)],
+                [{"height": "9.0"}, {"height": "8.0"},
+                 {"height": "7.0"}])
+    notes: list[str] = []
+    recs = read_globfp_shapefile(shp, notes=notes)
+    assert [r.bid for r in recs] == ["globfp:1", "globfp:3"]
+    assert [r.height_m for r in recs] == [9.0, 7.0]
+    assert len(notes) == 1 and "GH-W002" in notes[0]
+    assert "registro 2" in notes[0] and "anillo corrupto" in notes[0]
+
+
+def test_apply_heights_record_areas_lazy_only_for_hits(monkeypatch):
+    import matsimkit.building_heights as bh
+
+    records = [
+        GlobfpRecord(f"g{i}", _box(i * 20.0, 0.0, 5.0, 5.0), 9.0)
+        for i in range(60)
+    ]
+    buildings = [_bld("b1", 30 * 20.0, 0.0, area=16.0)]
+    counted = {"n": 0}
+
+    class _Proxy:
+        def __getattr__(self, name):
+            if name == "strtree":
+                import shapely.strtree as st
+                return st
+            return getattr(shapely, name)
+
+        def area(self, geom):
+            if any(geom is rec.polygon for rec in records):
+                counted["n"] += 1
+            return shapely.area(geom)
+
+    monkeypatch.setattr(bh, "_shapely", lambda: _Proxy())
+    out, rep = apply_heights(buildings, records=records)
+    assert out[0].source == "globfp" and rep.globfp == 1
+    assert counted["n"] == 1, (
+        "solo debe calcularse el área del registro que realmente es candidato")
+
+
 def test_escala_20k_edificios_5k_registros():
     step = 12.0
     buildings = [
diff --git a/tests/test_building_localization.py b/tests/test_building_localization.py
index 03c3dc7..3cb1e51 100644
--- a/tests/test_building_localization.py
+++ b/tests/test_building_localization.py
@@ -482,6 +482,38 @@ def test_load_buildings_height_null_fallback(tmp_path):
     assert floors_of(bs) == 3
 
 
+def test_building_metrics_cached_across_classify_zone_split_and_weights(
+        monkeypatch):
+    import matsimkit.building_localization as bl
+
+    radio = _radio("R1", 0, 0, 100, side=200.0)
+    buildings = [_bld(f"b{i}", i * 7.0, 0.0, area=30.0)
+                 for i in range(5)]
+    for b in buildings:
+        assert b.polygon.is_valid
+    bl._BUILDING_METRICS.clear()
+    counted = {"n": 0}
+
+    class _Proxy:
+        def __getattr__(self, name):
+            if name == "strtree":
+                import shapely.strtree as st
+                return st
+            return getattr(shapely, name)
+
+        def area(self, geom):
+            if any(geom is b.polygon for b in buildings):
+                counted["n"] += 1
+            return shapely.area(geom)
+
+    monkeypatch.setattr(bl, "_shapely", lambda: _Proxy())
+    apt = classify_buildings(buildings)
+    allocate_population([radio], apt)
+    distribute_variables([radio], apt, [])
+    # una sola llamada a shapely.area por edificio para las tres etapas
+    assert counted["n"] == len(buildings)
+
+
 def test_allocate_households_zero_weights_are_uniform_not_last():
     from collections import Counter
 
diff --git a/tests/test_crs.py b/tests/test_crs.py
index c768abe..c57e338 100644
--- a/tests/test_crs.py
+++ b/tests/test_crs.py
@@ -130,6 +130,23 @@ def test_epsg_of_concurrente_bajo_lock():
     assert failures == []
 
 
+def test_is_geographic_crs_vive_en_crs_y_osm_import_reexporta():
+    from matsimkit import osm_import
+
+    assert crs_mod.is_geographic_crs is osm_import.is_geographic_crs
+    assert crs_mod.is_geographic_crs("EPSG:4326") is True
+    assert crs_mod.is_geographic_crs("EPSG:32719") is False
+    assert crs_mod.is_geographic_crs("") is None
+
+
+def test_plausible_wgs84_bordes_inclusivos_y_nan():
+    assert crs_mod.plausible_wgs84(-180.0, -90.0)
+    assert crs_mod.plausible_wgs84(180.0, 90.0)
+    assert not crs_mod.plausible_wgs84(180.001, 0.0)
+    assert not crs_mod.plausible_wgs84(0.0, 90.001)
+    assert not crs_mod.plausible_wgs84(float("nan"), 0.0)
+
+
 def test_warmup_pyproj_inicializa_proj_en_el_hilo_caller():
     """El warm-up no lanza y una segunda llamada sigue funcionando."""
     if importlib.util.find_spec("osgeo") is None:
diff --git a/tests/test_population_logic.py b/tests/test_population_logic.py
index 001e1b3..7d4f0fe 100644
--- a/tests/test_population_logic.py
+++ b/tests/test_population_logic.py
@@ -198,13 +198,13 @@ def test_suggest_zone_fields_generic_layers_and_alias_priority():
 def test_run_pipeline_without_attractor_layer_omits_report_key(
         tmp_path, monkeypatch):
     captured = {}
-    original = pl.assign_destinations
+    original = pl.iter_assign_destinations
 
     def spy(*args, **kwargs):
         captured["attractors"] = dict(kwargs.get("attractors") or {})
         return original(*args, **kwargs)
 
-    monkeypatch.setattr(pl, "assign_destinations", spy)
+    monkeypatch.setattr(pl, "iter_assign_destinations", spy)
     result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7)
     assert "attractors" not in result["report"]
     # fallback de población por radio intacto
@@ -215,13 +215,13 @@ def test_run_pipeline_without_attractor_layer_omits_report_key(
 def test_run_pipeline_partial_attractor_field_uses_population_fallback(
         tmp_path, monkeypatch):
     captured = {}
-    original = pl.assign_destinations
+    original = pl.iter_assign_destinations
 
     def spy(*args, **kwargs):
         captured["attractors"] = dict(kwargs.get("attractors") or {})
         return original(*args, **kwargs)
 
-    monkeypatch.setattr(pl, "assign_destinations", spy)
+    monkeypatch.setattr(pl, "iter_assign_destinations", spy)
     result = pl.run_pipeline(_inputs(
         tmp_path, attractors={"R1": 10.0}), rng_seed=7)
     assert captured["attractors"] == {"R1": 10.0, "R2": 50.0}
@@ -231,13 +231,13 @@ def test_run_pipeline_partial_attractor_field_uses_population_fallback(
 def test_run_pipeline_attractors_override_field_and_report_counts(
         tmp_path, monkeypatch):
     captured = {}
-    original = pl.assign_destinations
+    original = pl.iter_assign_destinations
 
     def spy(*args, **kwargs):
         captured["attractors"] = dict(kwargs.get("attractors") or {})
         return original(*args, **kwargs)
 
-    monkeypatch.setattr(pl, "assign_destinations", spy)
+    monkeypatch.setattr(pl, "iter_assign_destinations", spy)
     radios = [_radio("R1", 0.0, 0.0, 100), _radio("R2", 1000.0, 0.0, 50)]
     features = (
         {"category": "hospital", "capacity": 500.0,
@@ -600,14 +600,14 @@ def test_run_pipeline_indec_seed_none_reaches_education(tmp_path):
 def test_run_pipeline_without_indec_variables_keeps_home_only_plans(
         tmp_path, monkeypatch):
     captured = {}
-    original = pl.assign_destinations
+    original = pl.iter_assign_destinations
 
     def spy(*args, **kwargs):
-        plans = original(*args, **kwargs)
+        plans = list(original(*args, **kwargs))
         captured["plans"] = plans
-        return plans
+        return iter(plans)
 
-    monkeypatch.setattr(pl, "assign_destinations", spy)
+    monkeypatch.setattr(pl, "iter_assign_destinations", spy)
     result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7)
     report = result["report"]
     assert report["spec_dims"] == {"hh_size": "households"}
@@ -969,17 +969,17 @@ def _fake_cancel_task():
 def test_run_pipeline_cancela_durante_assign_destinations_sin_escritura(
         tmp_path, monkeypatch):
     task = _fake_cancel_task()
-    original = pl.assign_destinations
+    original = pl.iter_assign_destinations
     seen = {"returned": False}
 
     def wrapped(*args, **kwargs):
         assert kwargs.get("should_cancel") is not None
         task.cancelled = True
-        result = original(*args, **kwargs)
-        seen["returned"] = True
-        return result
+        for plan in original(*args, **kwargs):
+            seen["returned"] = True
+            yield plan
 
-    monkeypatch.setattr(pl, "assign_destinations", wrapped)
+    monkeypatch.setattr(pl, "iter_assign_destinations", wrapped)
     with pytest.raises(pl.PopulationError,
                        match=pl.POPULATION_CANCELLED_MSG):
         pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
@@ -1041,11 +1041,12 @@ def test_prepare_globfp_records_propaga_should_cancel(monkeypatch):
     monkeypatch.setattr(pl, "resolve_globfp_shp", lambda value: value)
     monkeypatch.setattr(
         pl, "read_globfp_shapefile",
-        lambda path, height_field="height", notes=None: [
+        lambda path, height_field="height", notes=None, bbox_wgs84=None: [
             pl.GlobfpRecord("r", None, 9.0)])
     seen = {}
 
-    def fake_reproject(records, src, dst, *, should_cancel=None):
+    def fake_reproject(records, src, dst, *, should_cancel=None,
+                       progress=None):
         seen["should_cancel"] = should_cancel
         return list(records)
 
@@ -1305,8 +1306,9 @@ def test_reproject_bulk_matches_legacy_wkt_bitwise():
         assert g.polygon.geom_type == e.polygon.geom_type
         assert g.polygon.wkt == e.polygon.wkt
         assert g.polygon.wkb == e.polygon.wkb
-    # un lote por registro con geometría no vacía (poly/hole/multi/coll)
-    assert len(bulk.bulk_calls) == 4
+    # todos los registros (poly/hole/multi/coll) se acumulan en UN chunk
+    # (<50k vértices) en vez de una llamada bulk por registro
+    assert bulk.bulk_calls == [35]
     assert bulk.point_calls == 0
 
 
@@ -1556,6 +1558,312 @@ def test_cached_globfp_index_does_not_cache_invalid_remote_index(
     assert not cache_dir.exists() or list(cache_dir.iterdir()) == []
 
 
+def test_run_pipeline_streaming_matches_list_assign_path(
+        tmp_path, monkeypatch):
+    from matsimkit import activity_assignment as aa
+
+    a = pl.run_pipeline(_inputs(tmp_path / "a"), rng_seed=11)
+
+    def list_path(*args, **kwargs):
+        kwargs.pop("progress", None)
+        return iter(aa.assign_destinations(*args, **kwargs))
+
+    monkeypatch.setattr(pl, "iter_assign_destinations", list_path)
+    b = pl.run_pipeline(_inputs(tmp_path / "b"), rng_seed=11)
+    with gzip.open(a["population_path"], "rb") as fa:
+        ta = fa.read()
+    with gzip.open(b["population_path"], "rb") as fb:
+        tb = fb.read()
+    assert ta == tb
+    assert a["report"] == b["report"]
+
+
+def test_run_pipeline_passes_scenario_bbox_wgs84_to_globfp_reader(
+        tmp_path, monkeypatch):
+    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
+        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
+        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
+    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
+                      [{"height": "9.5"}])
+    seen = {}
+    original_read = pl.read_globfp_shapefile
+
+    def spy_read(*args, **kwargs):
+        seen["bbox"] = kwargs.get("bbox_wgs84")
+        return original_read(*args, **kwargs)
+
+    monkeypatch.setattr(pl, "read_globfp_shapefile", spy_read)
+    result = pl.run_pipeline(
+        _globfp_inputs(tmp_path, shp=shp), rng_seed=7)
+    bbox = seen["bbox"]
+    assert bbox is not None
+    assert bbox[0] <= lon0 <= bbox[2] and bbox[1] <= lat0 <= bbox[3]
+    assert bbox[2] < lon0 + 1.0 and bbox[3] < lat0 + 1.0
+    assert result["report"]["heights"].get("globfp") == 1
+
+
+def test_prepare_read_reproject_apply_with_and_without_bbox_equivalence(
+        tmp_path):
+    pytest.importorskip("pyproj", reason="reproyección GloBFP")
+    import shapely
+
+    from matsimkit.building_heights import apply_heights
+    from matsimkit.building_localization import Building
+
+    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
+        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
+        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
+    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
+                      [{"height": "9.5"}])
+    inputs = pl.PopulationInputs(crs=CRS, globfp_shp=shp)
+    no_bbox = pl.prepare_globfp_records(inputs, [])
+    full_bbox = pl.prepare_globfp_records(
+        inputs, [],
+        bbox_wgs84=(lon0 - 1.0, lat0 - 1.0, lon1 + 1.0, lat1 + 1.0))
+    assert [r.bid for r in no_bbox] == [r.bid for r in full_bbox]
+    assert [r.polygon.wkb for r in no_bbox] == [
+        r.polygon.wkb for r in full_bbox]
+    building = Building(
+        "b", shapely.box(GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
+                         GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0),
+        None, None, "overture")
+    out_a, rep_a = apply_heights([building], records=no_bbox)
+    out_b, rep_b = apply_heights([building], records=full_bbox)
+    assert out_a == out_b and rep_a == rep_b
+    assert rep_a.globfp == 1
+
+
+def test_reproject_chunks_50000_vertices_bitwise():
+    import math
+
+    import shapely
+    from matsimkit import crs as mk_crs
+
+    class _ShiftBackend:
+        name = "shift-stub"
+
+        def __init__(self):
+            self.bulk_calls = []
+
+        def transform(self, x, y, src, dst):
+            return (x + 1.0, y + 2.0)
+
+        def transform_points(self, src, dst, points):
+            self.bulk_calls.append(len(points))
+            return [(x + 1.0, y + 2.0) for x, y in points]
+
+        def epsg_of(self, crs):
+            return None
+
+        def to_wkt(self, crs):
+            return ""
+
+    records = []
+    for r in range(45):
+        cx = -69.0 + r * 0.001
+        cy = -37.6
+        ring = [
+            (cx + 0.0001 * math.cos(2 * math.pi * k / 1200),
+             cy + 0.0001 * math.sin(2 * math.pi * k / 1200))
+            for k in range(1200)]
+        records.append(pl.GlobfpRecord(f"r{r}", shapely.Polygon(ring), 9.0))
+    backend = _ShiftBackend()
+    expected = _reference_reproject_legacy(
+        records, backend, "EPSG:4326", CRS)
+    mk_crs.set_backend(backend)
+    seen_progress = []
+    try:
+        got = pl.reproject_globfp_records(
+            records, "EPSG:4326", CRS,
+            progress=seen_progress.append)
+    finally:
+        mk_crs.set_backend(None)
+    assert [r.bid for r in got] == [r.bid for r in expected]
+    for g, e in zip(got, expected):
+        assert g.polygon is not None
+        assert g.polygon.wkb == e.polygon.wkb
+        assert g.height_m == e.height_m
+    total_vertices = sum(
+        len(r.polygon.exterior.coords)
+        + sum(len(inner.coords) for inner in r.polygon.interiors)
+        for r in records)
+    assert sum(backend.bulk_calls) == total_vertices
+    assert len(backend.bulk_calls) >= 2
+    assert all(n <= pl._REPROJECT_CHUNK_VERTICES
+               for n in backend.bulk_calls)
+    assert seen_progress and seen_progress[0] == 0
+    assert seen_progress[-1] == 100
+    assert seen_progress == sorted(seen_progress)
+
+
+def test_reproject_and_prepare_progress_without_output_change(tmp_path):
+    pytest.importorskip("pyproj", reason="reproyección GloBFP")
+    from matsimkit import crs as mk_crs
+
+    inner = mk_crs.require_backend()
+    records = _reproject_fixture()
+    bulk = _BulkStubBackend(inner)
+    mk_crs.set_backend(bulk)
+    try:
+        base = pl.reproject_globfp_records(records, "EPSG:4326", CRS)
+        seen = []
+
+        def boom(_pct):
+            raise RuntimeError("callback roto")
+
+        got = pl.reproject_globfp_records(
+            records, "EPSG:4326", CRS, progress=seen.append)
+    finally:
+        mk_crs.set_backend(None)
+    assert [r.polygon.wkb if r.polygon is not None else None for r in got] \
+        == [r.polygon.wkb if r.polygon is not None else None for r in base]
+    assert seen and seen[0] == 0 and seen[-1] == 100
+    assert seen == sorted(seen)
+
+    # prepare: progreso 0..100 y misma salida con/sin callback
+    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
+        GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
+        GLOBFP_X0 + 22.0, GLOBFP_Y0 + 22.0)
+    shp = _write_tile(tmp_path, [_box_rings(lon0, lat0, lon1, lat1)],
+                      [{"height": "9.5"}])
+    inputs = pl.PopulationInputs(crs=CRS, globfp_shp=shp)
+    seen_prepare = []
+    out_a = pl.prepare_globfp_records(inputs, [])
+    out_b = pl.prepare_globfp_records(
+        inputs, [], progress=seen_prepare.append)
+    assert [r.polygon.wkb for r in out_a] == [
+        r.polygon.wkb for r in out_b]
+    assert seen_prepare[0] == 0 and seen_prepare[-1] == 100
+    assert seen_prepare == sorted(seen_prepare)
+    # un callback roto no frena prepare
+    out_c = pl.prepare_globfp_records(inputs, [], progress=boom)
+    assert [r.polygon.wkb for r in out_c] == [
+        r.polygon.wkb for r in out_a]
+
+
+def test_run_pipeline_task_receives_streaming_progress(tmp_path):
+    task = _fake_cancel_task()
+    result = pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
+    assert result["report"]["counts"]["plans"] > 0
+    assert task.progress == sorted(task.progress)
+    assert all(0 <= p <= 100 for p in task.progress)
+    assert any(60 < p < 85 for p in task.progress)
+
+
+def test_run_pipeline_bbox_includes_building_outside_radio_bbox(tmp_path):
+    far_x = GLOBFP_X0 + 5000.0
+    far_y = GLOBFP_Y0 + 5000.0
+    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
+        far_x, far_y, far_x + 12.0, far_y + 12.0)
+    shp = _write_tile(tmp_path,
+                      [_box_rings(lon0, lat0, lon1, lat1)],
+                      [{"height": "27.0"}])
+    inputs = pl.PopulationInputs(
+        radios=(_radio("R1", GLOBFP_X0, GLOBFP_Y0, 100),),
+        buildings=(_building("b_far", far_x, far_y),),
+        crs=CRS, out_dir=str(tmp_path / "out"), crs_confirmed=True,
+        globfp_shp=shp)
+    result = pl.run_pipeline(inputs, rng_seed=7)
+    assert result["report"]["heights"].get("globfp") == 1
+
+
+def test_run_pipeline_crossing_border_equivalent_to_bbox_none(
+        tmp_path, monkeypatch):
+    cross_x = GLOBFP_X0 + 494.0
+    cross_y = GLOBFP_Y0 + 10.0
+    lon0, lat0, lon1, lat1 = _lonlat_of_utm(
+        cross_x, cross_y, cross_x + 12.0, cross_y + 12.0)
+    shp = _write_tile(tmp_path,
+                      [_box_rings(lon0, lat0, lon1, lat1)],
+                      [{"height": "27.0"}])
+    radios = (_radio("R1", GLOBFP_X0, GLOBFP_Y0, 100),)
+    buildings = (
+        _building("b_in", GLOBFP_X0 + 10.0, GLOBFP_Y0 + 10.0,
+                  height_m=9.0),
+        _building("b_cross", cross_x, cross_y),
+    )
+
+    def make_inputs(out_dir):
+        return pl.PopulationInputs(
+            radios=radios, buildings=buildings, crs=CRS,
+            out_dir=str(out_dir), crs_confirmed=True, globfp_shp=shp)
+
+    a = pl.run_pipeline(make_inputs(tmp_path / "a"), rng_seed=7)
+    monkeypatch.setattr(pl, "_scenario_bbox_wgs84",
+                        lambda *args, **kwargs: None)
+    b = pl.run_pipeline(make_inputs(tmp_path / "b"), rng_seed=7)
+    with gzip.open(a["population_path"], "rb") as fa:
+        ta = fa.read()
+    with gzip.open(b["population_path"], "rb") as fb:
+        tb = fb.read()
+    assert ta == tb
+    assert a["report"]["heights"] == b["report"]["heights"]
+    assert a["report"]["heights"].get("globfp") == 1
+
+
+def test_run_pipeline_cancela_entre_ultimo_yield_y_replace(
+        tmp_path, monkeypatch):
+    task = _fake_cancel_task()
+    original = pl.iter_assign_destinations
+
+    def wrapped(*args, **kwargs):
+        plans = list(original(*args, **kwargs))
+        for plan in plans:
+            yield plan
+        task.cancelled = True
+
+    monkeypatch.setattr(pl, "iter_assign_destinations", wrapped)
+    with pytest.raises(pl.PopulationError,
+                       match=pl.POPULATION_CANCELLED_MSG):
+        pl.run_pipeline(_inputs(tmp_path), rng_seed=7, task=task)
+    assert not (tmp_path / "population.xml.gz").exists()
+    assert not [f for f in os.listdir(tmp_path)
+                if f.startswith(".mk_popw_")]
+
+
+@pytest.mark.parametrize("case", ["empty", "same_crs"])
+def test_reproject_progress_early_returns_emit_0_and_100(case):
+    seen: list[int] = []
+    if case == "empty":
+        out = pl.reproject_globfp_records(
+            [], "EPSG:4326", CRS, progress=seen.append)
+        assert out == []
+    else:
+        rec = pl.GlobfpRecord("r", None, 9.0)
+        out = pl.reproject_globfp_records(
+            [rec], "EPSG:4326", "EPSG:4326", progress=seen.append)
+        assert out == [rec]
+    assert seen and seen[0] == 0 and seen[-1] == 100
+    assert seen == sorted(seen)
+
+
+def test_prepare_progress_completes_100_on_early_returns_and_empty_tile(
+        tmp_path):
+    seen: list[int] = []
+    assert pl.prepare_globfp_records(
+        pl.PopulationInputs(crs=CRS, globfp_shp=""),
+        [], progress=seen.append) is None
+    assert seen and seen[0] == 0 and seen[-1] == 100
+
+    seen_geo: list[int] = []
+    assert pl.prepare_globfp_records(
+        pl.PopulationInputs(crs="EPSG:4326", globfp_shp="x.shp"),
+        [], progress=seen_geo.append) is None
+    assert seen_geo and seen_geo[0] == 0 and seen_geo[-1] == 100
+
+    empty_dir = tmp_path / "empty"
+    empty_dir.mkdir()
+    shp = _write_tile(empty_dir, [], [])
+    seen_empty: list[int] = []
+    out = pl.prepare_globfp_records(
+        pl.PopulationInputs(crs=CRS, globfp_shp=shp),
+        [], progress=seen_empty.append)
+    assert out == []
+    assert seen_empty and seen_empty[0] == 0 and seen_empty[-1] == 100
+    assert seen_empty == sorted(seen_empty)
+
+
+
 def test_cached_globfp_index_rejects_invalid_cached_url(
         tmp_path, monkeypatch):
     import json
diff --git a/tests/test_population_synth.py b/tests/test_population_synth.py
index 99ab141..17d54c8 100644
--- a/tests/test_population_synth.py
+++ b/tests/test_population_synth.py
@@ -978,3 +978,30 @@ print(open(p_path, encoding="utf-8").read())
         assert res.returncode == 0, res.stderr
         outputs.append(res.stdout)
     assert outputs[0] == outputs[1]
+
+
+def test_rake_fallback_precomputes_affected_incidence_once():
+    """La caída al IPF clásico precalcula la incidencia celda→hogares UNA vez
+    fuera del bucle (misma salida, menos trabajo por pasada)."""
+    from matsimkit.population_synth import _rake
+
+    class _CountingDict(dict):
+        def __init__(self, *args, **kwargs):
+            super().__init__(*args, **kwargs)
+            self.lookups = 0
+
+        def __contains__(self, key):
+            self.lookups += 1
+            return super().__contains__(key)
+
+    # Sistema inconsistente: el dual de Newton no converge y cae al IPF;
+    # con max_iter=2 el IPF hace 2 pasadas sobre las 2 celdas y 2 hogares.
+    incidence = [_CountingDict({0: 1, 1: 1}), _CountingDict({0: 1})]
+    active = [(0, 1), (1, 10)]
+    weights = [1.0, 1.0]
+    ok = _rake(active, incidence, weights, max_iter=2, tol=1e-4)
+    assert ok is False
+    assert all(math.isfinite(w) for w in weights)
+    # Precomputado: 2 celdas × 2 hogares = 4 chequeos (el bucle viejo hacía
+    # el mismo chequeo en cada pasada IPF: 2 pasadas × 2 × 2 = 8).
+    assert sum(d.lookups for d in incidence) == 4
diff --git a/tests/test_population_writer.py b/tests/test_population_writer.py
index fdb46f4..187f2bd 100644
--- a/tests/test_population_writer.py
+++ b/tests/test_population_writer.py
@@ -15,7 +15,8 @@ import pytest
 from matsimkit import Scenario
 from matsimkit.io.readers import population_rows_stream
 from matsimkit.population_writer import (Act, InvalidPlanError, Leg,
-                                         PersonPlan, write_population)
+                                         PersonPlan, PopulationWriteCancelled,
+                                         write_population)
 from matsimkit.validation import ValidationCtx, run_rules
 
 POP_RULES = [f"POP-{i:03d}" for i in range(1, 7)]
@@ -229,6 +230,53 @@ def test_mid_stream_failure_dest_untouched(tmp_path):
     assert all(not f.startswith(".mk_popw_") for f in leftovers)
 
 
+def test_should_cancel_antes_del_replace_no_deja_salida_ni_temporal(
+        tmp_path):
+    dest = tmp_path / "pop.xml"
+    seen = {"calls": 0}
+
+    def should_cancel():
+        seen["calls"] += 1
+        return True
+
+    with pytest.raises(PopulationWriteCancelled, match="cancelada"):
+        write_population(str(dest), [_person()],
+                         should_cancel=should_cancel)
+    assert seen["calls"] == 1
+    assert not dest.exists()
+    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".mk_popw_")]
+    assert leftovers == []
+
+
+def test_cancelacion_a_mitad_del_streaming_no_escribe_salida(tmp_path):
+    dest = tmp_path / "pop.xml"
+    flag = {"cancel": False, "yielded": 0}
+
+    def persons():
+        yield _person("p1")
+        flag["yielded"] += 1
+        flag["cancel"] = True
+        yield _person("p2")
+        flag["yielded"] += 1
+
+    with pytest.raises(PopulationWriteCancelled, match="cancelada"):
+        write_population(str(dest), persons(),
+                         should_cancel=lambda: flag["cancel"])
+    assert flag["yielded"] == 2       # el stream terminó antes del replace
+    assert not dest.exists()
+    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".mk_popw_")]
+    assert leftovers == []
+
+
+def test_should_cancel_false_salida_identica_sin_callback(tmp_path):
+    persons = [_person("a"), _person("b")]
+    a = write_population(str(tmp_path / "a.xml"), persons)
+    b = write_population(str(tmp_path / "b.xml"), persons,
+                         should_cancel=lambda: False)
+    with open(a, "rb") as fa, open(b, "rb") as fb:
+        assert fa.read() == fb.read()
+
+
 def test_existing_dest_untouched_on_failure(tmp_path):
     dest = tmp_path / "pop.xml"
     dest.write_text("previo", encoding="utf-8")
```

### 4.4 Release — `22a1bad`

```diff
commit 22a1bad82bbdce12afe329af81dd4a3130ea8507
Author: cesarisidori <cesarisidori@gmail.com>
Date:   Sat Dec 19 03:24:14 2026 -0300

    Release 0.11.7: bump + changelog de la remediación post-auditoría (3 olas)

diff --git a/plugin/qgis2matsim/metadata.txt b/plugin/qgis2matsim/metadata.txt
index af3d114..3f67326 100644
--- a/plugin/qgis2matsim/metadata.txt
+++ b/plugin/qgis2matsim/metadata.txt
@@ -3,7 +3,7 @@ name=QGIS2MATSim
 qgisMinimumVersion=3.28
 description=Plugin para importar, validar y exportar escenarios MATSim (network, demand, transit) utilizando el motor matsimkit.
 about=Importa escenarios MATSim a GeoPackage vía matsimkit (validación SARIF NET/POP/PT/FAC/CFG/CRS) y exporta con round-trip R0/R1/R2. Este plugin: GPL-2.0-or-later; núcleo matsimkit: MIT.
-version=0.11.6
+version=0.11.7
 author=Cesar Sidori
 email=cesarisidori@gmail.com
 repository=https://github.com/cesarisidori/qgis2matsim
@@ -13,10 +13,11 @@ category=Vector
 icon=icon.png
 qgisMaximumVersion=4.99
 hasProcessingProvider=yes
-changelog=0.11.6 — Optimización del flujo de generación de población: run completo con Rosario (1.970 radios, 1.45M personas) 38 min → 9 min (4.2×). Perfilado con cProfile: el IPU no era el cuello (15 s; multiproceso descartado por evidencia) — los hotspots eran la gravedad H3 y la preparación del tile GloBFP. (1) Gravedad con cache exacto-equivalente (GravityCache local a la llamada, clave origen/propósito/d0): ponderaciones calculadas una vez por (origen, propósito) en vez de por persona; elección con bisect_left sobre la cumsum (misma aritmética y misma secuencia de consumos de rng que el bucle acumulativo; argmax con rng=None). A/B a escala real: 1.450.231 planes idénticos, 1206.5 s → 125.8 s (9.6×). (2) Reproyección del tile en bulk: OsrCrsBackend.transform_points (TransformPoints, un lote C++ por registro) con fallback automático al camino por vértice; lectura del SHP vectorizada para el caso común de un anillo por registro (shapely.linearrings/polygons con numpy perezoso y fallback a _rings_to_geom en casos anómalos). WKB/WKT bit a bit iguales al camino viejo (tests). Suite: 1545 passed, 175 skipped.
+changelog=0.11.7 — Remediación post-auditoría (3 olas). Ola 1 (bloqueantes): un solo lock para todo el backend osr (transform/transform_points/to_wkt/epsg_of y _host_osr del importador OSM; sin deadlock); semilla degenerada con perfiles tipológicos (homogéneos + mixtos) que hace FACTIBLES los marginales binarios de personas — zona 820843322 converge con los defaults de producción y la corrida completa de Rosario cierra con PS-W012 = 0 en 1.970 zonas, hogares exactos y persona-media 2.63 (censo ≈2.65), además de bajar el run a ~4 min; cancelación real en TODAS las etapas del pipeline (incl. streaming de escritura: una cancelación antes del os.replace no deja population.xml.gz) y staging+swap+rollback con backup conservado en la descarga/extracción del tile; saneo SQL del script de datos (validación de --dept/--bbox, escape de literales, --overture-release); os.umask(0) eliminado de write_population. Ola 2 (robustez): validaciones defensivas (lote de reproyección corto, GeometryCollection sin polígonos, variables no finitas con zone_id/variable, marginales negativos, atractores NaN/Inf sin consumir rng, CSV case-insensitive, horas >=24:00:00 permitidas, reparto uniforme sin pesos); hardening GloBFP (https + host exacto, tamaño con tolerancia, límites zip-bomb por metadatos, solo extensiones shapefile; índice inválido no se cachea); UI/reporte con secciones heights/attractors/descartes/od_rows/plan_summary, atribución CC BY 4.0 (3D-GloBFP) y Overture ODbL (solo con fuente overture real), «Avisos: N», validación temprana de campos y botón «Generar población»; helpers estándar a qt_compat (eqasim deja de duplicar), QgsMessageLog fuera del worker y detach() público en _CallbackTask. Ola 3 (rendimiento/deuda): STRtree en atractores (46.4×: 2.786 s → 0.060 s con 600 zonas × 2000 atractores, salida idéntica); lectura selectiva del DBF + bbox del escenario completo (radios ∪ edificios) antes de construir geometrías; anillos corruptos aislados a notas por lotes; áreas GloBFP perezosas solo para hits; reproyección por chunks de 50k vértices (WKB bit a bit); streaming iter_assign_destinations → write_population (XML byte a byte idéntico, secuencia RNG exacta); métricas de edificios cacheadas (5 vs 15 llamadas a area); progreso incremental monotónico; is_geographic_crs/_host_osr a matsimkit.crs, textnorm nuevo y allocate_with_heights deprecada (salta classify_buildings). Suite: 1630 passed, 175 skipped.
+0.11.6 — Optimización del flujo de generación de población: run completo con Rosario (1.970 radios, 1.45M personas) 38 min → 9 min (4.2×). Perfilado con cProfile: el IPU no era el cuello (15 s; multiproceso descartado por evidencia) — los hotspots eran la gravedad del Hito H3 (actividades; no confundir con Uber H3) y la preparación del tile GloBFP. (1) Gravedad con cache exacto-equivalente (GravityCache local a la llamada, clave origen/propósito/d0): ponderaciones calculadas una vez por (origen, propósito) en vez de por persona; elección con bisect_left sobre la cumsum (misma aritmética y misma secuencia de consumos de rng que el bucle acumulativo; argmax con rng=None). A/B a escala real: 1.450.231 planes idénticos, 1206.5 s → 125.8 s (9.6×). (2) Reproyección del tile en bulk: OsrCrsBackend.transform_points (TransformPoints, un lote C++ por registro) con fallback automático al camino por vértice; lectura del SHP vectorizada para el caso común de un anillo por registro (shapely.linearrings/polygons con numpy perezoso y fallback a _rings_to_geom en casos anómalos). WKB/WKT bit a bit iguales al camino viejo (tests). Suite: 1545 passed, 175 skipped.
 0.11.5 — Correcciones de la prueba en vivo con datos reales (QGIS 3.40.10). (1) El autocompletado de campos no se disparaba al cambiar de capa: `QgsMapLayerComboBox.layerChanged` NO se emite cuando la selección cambia por `setCurrentIndex` (verificado también con un combo crudo); el diálogo ahora escucha además `currentIndexChanged` de radiosCombo y attractorsCombo, con early-return si la capa no cambió. (2) La semilla degenerada con rng=None correlacionaba PERFECTAMENTE las dimensiones de personas del mismo tamaño de categorías (empleados y estudiantes alternaban juntos: miembro par = (yes,yes), impar = (no,no)); con la regla empleado-gana, education era inalcanzable en el modo determinista (el population de la corrida en vivo salía con 0 education). Cada dimensión de personas usa ahora un desfasaje propio por índice de dimensión y de hogar: las 4 combinaciones employed×estudiante aparecen en la semilla y education llega a los planes (207.110 actividades education en la corrida en vivo con datos reales de Rosario). (3) scripts/prepare_rosario_data.py: descarga de ATRACTORES de Overture Places (`overturemaps download -t place`), mapeo de taxonomy.primary/hierarchy/basic_category a las categorías del plugin (ATTRACTION_CATEGORY_MAP), GeoJSON final con allowlist (category [+ capacity] + punto), descartes contados, y fix del subcomando de edificios (download, no receive). Suite: 1528 passed, 175 skipped.
 0.11.4 — Generación de viajes: el population.xml.gz de «Generar población…» trae planes completos home→work/education→home con legs y horarios. Las variables del censo INDEC presentes en la capa de zonas (prefijos PERSONA_/HOGAR_, allowlist explícita) alimentan el IPU vía el spec resuelto `resolve_indec_dims`: dims employed (PERSONA_CONDACT_Ocupado/PERSONA_CONDACT_NO) e is_student (PERSONA_ESTUDIA/PERSONA_NO_ESTUDIA) como HOGARES CON PRESENCIA (incidencia binaria del IPU; conteos de personas son entrada inválida y se acotan con aviso), y tamaño de hogar HOGAR_TOTPOBH_1..5 + _6mas (categoría «6»: los hogares de 6+ se sintetizan con 6 miembros). Si a una zona le falta una variable de una dimensión, esa dimensión se reparte uniforme para la zona (all-or-nothing, sin marginales parciales). Elección de modo: dist(hogar→destino) < 2 km (WALK_MAX_M, configurable por parámetro walk_threshold_m) → legs walk; si no → modo paramétrico (car); ambos legs iguales; pt diferido hasta tener transit_schedule en el flujo. Robustez del IPU con sistemas de rango deficiente (semilla degenerada con dims de personas correlacionadas): descenso estricto en la búsqueda lineal del dual de Newton (la aceptación por igualdad dejaba λ derivar sin límite), corte del bucle si el gradiente se estanca, fallback IPF validando denominadores y ratios finitos (inf×0 → nan) y red de seguridad en _fit_zone: jamás pesos no finitos hacia integerize (mejor esfuerzo con PS-W012 documentado). Sin variables INDEC el resultado es idéntico al anterior (planes home únicos). Suite: 1525 passed, 175 skipped.
-0.11.3 — La capa de zonas de «Generar población…» es universal y entra la capa de atractores. Zonas: auto-detección de campos (id de zona, población, hogares, densidad, atractor) con alias ES/EN en dos tiers — exacto normalizado + radicales (codzon/tot_persona/total_pob se detectan solos) — desplegables editables que se autocompletan sin pisar la elección manual (y que se desbloquean al cambiar de capa), y modos de población «Campo de población» / «Densidad (hab/ha)» / «Densidad (hab/km²)» con población = densidad × área del polígono (productos no finitos → warning + zona sin población). Atractores: nueva sección del diálogo (capa + campo categoría + campo capacidad opcional), categoría vacía → other, cadena de pesos por feature capacity → área × factor de categoría → peso por categoría (DEFAULT_CATEGORY_WEIGHTS en matsimkit: hospital/salud 3, universidad 2.5, educacion 2, comercio/empleo/industria/oficina 1.5, gobierno/deporte/recreacion 1, other 1) y fallback de población por zona para las zonas sin features; los pesos alimentan el gravitatorio de H3 (assign_destinations sin cambios), la capa pisa al campo attractor por zona solo donde hay features y el reporte nuevo report["attractors"] ({capacity, area, category, fallback_zones, features_out} + notas) solo aparece con la capa cargada. Robustez: geometrías curvas (CircularString/CurvePolygon) se segmentan antes del WKT (o se salvan con warning contado), campos mapeados inexistentes avisan en vez de degradar en silencio, WKT inválido se cuenta aparte de «fuera de las zonas». Compatibilidad INDEC intacta (sin capa ni densidad, el pipeline produce lo mismo). Suite: 1512 passed, 175 skipped.
+0.11.3 — La capa de zonas de «Generar población…» es universal y entra la capa de atractores. Zonas: auto-detección de campos (id de zona, población, hogares, densidad, atractor) con alias ES/EN en dos tiers — exacto normalizado + radicales (codzon/tot_persona/total_pob se detectan solos) — desplegables editables que se autocompletan sin pisar la elección manual (y que se desbloquean al cambiar de capa), y modos de población «Campo de población» / «Densidad (hab/ha)» / «Densidad (hab/km²)» con población = densidad × área del polígono (productos no finitos → warning + zona sin población). Atractores: nueva sección del diálogo (capa + campo categoría + campo capacidad opcional), categoría vacía → other, cadena de pesos por feature capacity → área × factor de categoría → peso por categoría (DEFAULT_CATEGORY_WEIGHTS en matsimkit: hospital/salud 3, universidad 2.5, educacion 2, comercio/empleo/industria/oficina 1.5, gobierno/deporte/recreacion 1, other 1) y fallback de población por zona para las zonas sin features; los pesos alimentan el gravitatorio del Hito H3 (actividades; no confundir con Uber H3; assign_destinations sin cambios), la capa pisa al campo attractor por zona solo donde hay features y el reporte nuevo report["attractors"] ({capacity, area, category, fallback_zones, features_out} + notas) solo aparece con la capa cargada. Robustez: geometrías curvas (CircularString/CurvePolygon) se segmentan antes del WKT (o se salvan con warning contado), campos mapeados inexistentes avisan en vez de degradar en silencio, WKT inválido se cuenta aparte de «fuera de las zonas». Compatibilidad INDEC intacta (sin capa ni densidad, el pipeline produce lo mismo). Suite: 1512 passed, 175 skipped.
 0.11.2 — Cable 3D-GloBFP pulido tras auditoría y verificación end-to-end con datos reales de Rosario (1970 radios INDEC Censo 2022, 435.423 edificios Overture, tile 373 de 1.35 M registros): el default de «Usar alturas 3D-GloBFP» ahora prioriza el .shp concreto del último tile descargado (nueva clave last_shp; la carpeta con N tiles ya no pierde el default), os.listdir de subcarpetas tile_* protegido ante OSError (un fallo de permisos ya no rompe la apertura del diálogo), globfp_shp de solo espacios tratado como ausente, docstrings alineados (orden H2b del pipeline; allocate_with_heights NO es para el plugin: salta classify y no aplica POIs), test de integración GUI→pipeline que verifica que el flujo del diálogo usa alturas cuando el tile está disponible, y diseño docs/hybrid-population-design.md actualizado (cadena floors→Overture→height→GloBFP→default; reproyección del tile en el worker con OsrCrsBackend). Suite: 1501 passed, 175 skipped.
 0.11.1 — El flujo «Generar población…» usa alturas 3D-GloBFP end-to-end: nuevo campo de diálogo «Alturas 3D-GloBFP (.shp, opcional)» con casilla persistida (default: el .shp extraído por «Descargar alturas 3D-GloBFP», resolución tolerante en la carpeta tile_*), el worker lee el tile con el parser puro de matsimkit y reproyecta los registros al CRS del proyecto por vértice vía el backend inyectado (OSR/pyproj; CRS geográfico → alturas omitidas con nota accionable), y la cadena de prioridad se aplica ANTES de las reglas de aptitud (un torreón >500 m² con altura GloBFP ya no se descarta como galpón de 1 piso; las exclusiones por POI usan el piso real). Chequeo de cancelación en las fronteras del pipeline (no escribe salida al cancelar), backend de CRS resuelto una sola vez por reproyección, walk acotado de la carpeta de tile, errores de CRS envueltos en PopulationError y settings booleanos normalizados ("0"/"false"/"no" ya no se leen como True).
 0.11.0 — Generador de población MATSim sin Eqasim (flujo híbrido, diseño en docs/hybrid-population-design.md): composición de hogares por IPU puro con semilla degenerada del propio censo (reemplazable por EPH/REDATAM), localización de hogares en edificios reales con peso área×pisos y conservación exacta de la población por radio (método del prototipo «Del radio censal al edificio», sin Postgres/Docker), asignación de destinos por matriz OD o fallback gravitatorio con la población del radio como atractor, y escritor streaming de population.xml v6 que emite cada persona sin materializar el documento y garantiza POP-001..006 por construcción. Nueva acción «Generar población…» en Datos (diálogo con radios, edificios, POIs opcionales, OD opcional, semilla y CRS confirmado — CRS-001/002 gatean en el pipeline puro, no solo en la UI) y «Descargar alturas 3D-GloBFP» (tile figshare por bbox, índice cacheado 24 h, extracción segura en subcarpeta). matsimkit: building_localization (STRtree, reglas «apto» parametrizables, fallbacks LO-W001/002), population_synth (Newton de máxima entropía, PS-E001/W011/W012), activity_assignment (determinista con rng=None), building_heights (cadena de prioridad floors→Overture→3D-GloBFP→1 piso, CC BY 4.0), population_writer (atómico, .gz/.bz2/.zst). Extra geo = shapely.
```

### 4.5 Fix de CI — `0ee1221`

```diff
commit 0ee12217ccdec28c0f73dda89439db416169064f
Author: cesarisidori <cesarisidori@gmail.com>
Date:   Sat Dec 19 03:28:48 2026 -0300

    CI: tests de STRtree saltan sin shapely y test de permisos sigue el modo del temporal
    
    - Los 2 tests nuevos de STRtree importaban shapely directamente y el env
      core de CI no lo instala: importorskip (el benchmark corre solo en los
      envs con shapely; el fallback lineal de producción ya se ejercita en
      el resto).
    - test_destination_permissions_follow_umask asertaba el comportamiento
      previo a la Ola 1 (destino con umask aplicada) y fallaba en Linux:
      renombrado a test_destination_permissions_follow_temp_mode — el destino
      hereda el modo del temporal de mkstemp (0600 en POSIX), con la umask del
      proceso intacta; aserción POSIX-only con Windows tolerante.

diff --git a/tests/test_activity_assignment.py b/tests/test_activity_assignment.py
index 6cbb7df..f3836ae 100644
--- a/tests/test_activity_assignment.py
+++ b/tests/test_activity_assignment.py
@@ -1072,6 +1072,7 @@ def _attractor_equivalence_fixture():
 
 
 def test_attractor_strtree_equals_linear_scan_exact(monkeypatch):
+    pytest.importorskip("shapely")
     from matsimkit import activity_assignment as aa
 
     zones, features = _attractor_equivalence_fixture()
@@ -1088,6 +1089,7 @@ def test_attractor_strtree_equals_linear_scan_exact(monkeypatch):
 
 
 def test_attractor_strtree_scale_benchmark(monkeypatch):
+    pytest.importorskip("shapely")
     import shapely
 
     from matsimkit import activity_assignment as aa
diff --git a/tests/test_population_writer.py b/tests/test_population_writer.py
index 187f2bd..8fc955a 100644
--- a/tests/test_population_writer.py
+++ b/tests/test_population_writer.py
@@ -522,9 +522,17 @@ def test_non_str_crs_rejected(tmp_path):
         write_population(str(tmp_path / "p.xml"), [_person()], crs=32721)
 
 
-def test_destination_permissions_follow_umask(tmp_path):
-    """os.replace conserva 0600 de mkstemp: debe quedar umask aplicada."""
-    mask = os.umask(0)
-    os.umask(mask)
+def test_destination_permissions_follow_temp_mode(tmp_path):
+    """write_population no altera la umask del proceso: el destino hereda el
+    modo del temporal de mkstemp (0600 en POSIX; en Windows el modo es
+    0666-estilo y la aserción solo se hace en POSIX)."""
     path = _write(tmp_path)
-    assert (os.stat(path).st_mode & 0o777) == 0o666 & ~mask
+    mode = os.stat(path).st_mode & 0o777
+    if os.name == "posix":
+        assert mode == 0o600
+    else:
+        assert os.access(path, os.R_OK)
+    # la umask del proceso queda intacta (sin estado global mutado)
+    umask = os.umask(0)
+    os.umask(umask)
+    assert umask != 0 or os.name == "nt"
```
