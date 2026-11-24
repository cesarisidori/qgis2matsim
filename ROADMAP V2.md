# 🚀 Roadmap V2 - Mejoras y Funcionalidades Futuras

Este documento registra ideas, mejoras de UX y funcionalidades avanzadas inspiradas en herramientas como MobilityStudio, 02Route 3D y 02TODLab, para ser implementadas una vez que el núcleo (Fases 1-4) esté 100% validado.

## 🏗️ 1. Integración con Eqasim (Generación de Modelos)
- [ ] **Generador de Escenario Base**: Un botón en QGIS que ejecute el pipeline de Eqasim (Python) para generar `network.xml`, `population.xml` y `facilities.xml` a partir de datos de censo, matrices OD y uso de suelo.

## 🎨 2. Mejoras de Interfaz y UX (Inspirado en 02TODLab)
- [ ] **Load Demo District (Cargar Escenario de Prueba)**: Un botón que cargue automáticamente el escenario `equil` de MATSim (o uno propio preempaquetado) para que el usuario pueda probar el flujo completo sin buscar archivos en su disco.
- [ ] **Proveedor de Processing**: Registrar las funciones clave (Importar, Exportar, Calcular GEH) como algoritmos en la Caja de Herramientas de QGIS, para que usuarios avanzados puedan usarlas en scripts o en el Modelador Gráfico.
- [ ] **Generador de Reportes HTML**: Un botón para exportar un informe de calibración autocontenido (HTML) con tablas de GEH, gráficos de barras (observado vs simulado) y capturas del mapa.

## 📊 3. Análisis y Calibración Avanzada
- [ ] **Mapa de Calor de GEH**: Refinar la simbología actual para que muestre el valor exacto del GEH al pasar el ratón por encima del link.
- [ ] **Editor de Atributos en Mapa**: Poder hacer doble clic en un link de la red en QGIS y editar su capacidad o velocidad directamente, reflejando el cambio en el XML al exportar.
- [ ] **Integración con SimWrapper**: Generar automáticamente los archivos `viz-*.yaml` para que SimWrapper muestre los viajes (OD) y no solo la red.

## 🌐 4. Extensiones de Simulación
- [ ] **Soporte para Transporte Público**: Un editor visual para el archivo `transitSchedule.xml` (paradas, líneas y frecuencias).
- [ ] **Changesets (Escenarios What-If)**: Poder guardar "estados" de edición (ej. "Base" vs "Con nueva línea de bus") y comparar resultados.
- [ ] **Generación de Isochronas**: Calcular áreas de accesibilidad a partir de los resultados de MATSim.

## 🎨 6. Simbología y Visualización Avanzada (F5.6)
- [ ] **Clasificación LOS (Levels of Service) para V/C**: Reemplazar la simbología actual de 3 colores (verde/amarillo/rojo) por la clasificación estándar de Niveles de Servicio (LOS) de la Highway Capacity Manual:
  - A: < 0.4 (Verde oscuro)
  - B: 0.4 - 0.6 (Verde claro)
  - C: 0.6 - 0.7 (Amarillo)
  - D: 0.7 - 0.9 (Naranja)
  - E: 0.9 - 1.0 (Rojo)
  - F: > 1.0 (Rojo oscuro)
- [ ] **Campo LOS en tabla de atributos**: Que la tabla de atributos muestre la letra del LOS correspondiente (A-F) junto al valor V/C numérico.

## 🔧 5. Infraestructura y Sostenibilidad
- [ ] **Sincronización Multiplataforma**: Asegurar que los comandos de instalación de `matsimkit` (pip install) funcionen correctamente en Windows, Linux y macOS sin mensajes hardcodeados.
- [ ] **Tests de CI en GitHub Actions**: Corregir los tests que fallan en el entorno headless para que el pipeline de GitHub esté siempre en verde.