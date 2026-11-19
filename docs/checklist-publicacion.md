# Checklist de publicación — QGIS2MATSim 0.9.3

Checklist operativo para subir el plugin al repositorio oficial
([plugins.qgis.org](https://plugins.qgis.org/)). El formato de subida es un ZIP
con la carpeta del plugin en la raíz; no se sube el repositorio ni archivos
sueltos.

## 1. Precondiciones (cuenta y repositorio)

- [ ] Cuenta **OSGeo ID** creada/iniciada en <https://id.osgeo.org/>. Es el
      requisito de autenticación de plugins.qgis.org y **solo puede hacerlo el
      autor**: no se automatiza desde el repo.
- [ ] `repository` de `metadata.txt` apunta a un repositorio público accesible
      (`https://github.com/cesarisidori/qgis2matsim`).
- [ ] El `LICENSE` del plugin viaja dentro del ZIP y el texto MIT de matsimkit
      viaja como `LICENSE-MIT-matsimkit.txt` (misma carpeta).
- [ ] Nombre de carpeta válido para el repositorio: `qgis2matsim` (ASCII,
      minúsculas, sin empezar por dígito). No renombrar la carpeta entre
      versiones.

## 2. `metadata.txt` (plugin/qgis2matsim/metadata.txt)

Campos obligatorios para plugins.qgis.org (todos presentes y no vacíos):

| Campo | Valor actual |
|---|---|
| `name` | `QGIS2MATSim` |
| `qgisMinimumVersion` | `3.28` |
| `description` | descripción de una línea (importar/validar/exportar MATSim) |
| `about` | descripción larga con el motor matsimkit |
| `version` | `0.9.3` |
| `author` | `Cesar Sidori` |
| `email` | `cesarisidori@gmail.com` |
| `repository` | `https://github.com/cesarisidori/qgis2matsim` |

Campos recomendados/ya presentes:

- `icon=icon.png` (el archivo viaja en el ZIP).
- `qgisMaximumVersion=3.99` (si se omite, QGIS asume `3.99`).
- `changelog` con la entrada de la versión que se sube.
- `homepage`, `tracker`.
- `license=GPL-2.0-or-later`.
- `tags=transport,planning,matsim,traffic`, `category=Vector`,
  `hasProcessingProvider=no`.
- `experimental=True` para la 0.9.1 (ver §7).

Comprobación automática: `scripts/package_plugin.py --check` exige los ocho
campos obligatorios y que la versión de dentro del ZIP coincida con el nombre
del archivo y con `metadata.txt` del árbol.

## 3. Versión

- [ ] La versión es **única por submission**: plugins.qgis.org rechaza reutilizar
      una versión ya publicada.
- [ ] **Bump en cada subida** (`0.6.0` → `0.6.1`) editando solo
      `metadata.txt` y el `changelog`; el empaquetado lee la versión de ahí.
- [ ] No se sube la misma versión con contenido distinto: el empaquetado escribe
      `dist/qgis2matsim-<version>.zip.sha256` (sha256 del ZIP) y `--check` lo
      valida si existe; ese sidecar es la referencia de trazabilidad.

## 4. ZIP de distribución

Generar y validar (stdlib, sin dependencias):

```bash
python scripts/package_plugin.py          # dist/qgis2matsim-0.9.3.zip
```

- [ ] Estructura: `qgis2matsim/` en la **raíz** del ZIP (requisito del
      repositorio), no archivos sueltos ni una carpeta envolvente extra.
- [ ] Manifiesto presente: `__init__.py`, `metadata.txt`, `mainPlugin.py`,
      `dialogs.py`, `import_logic.py`, `export_logic.py`, `validate_logic.py`,
      `run_logic.py`, `tasks.py`, `layers.py`, `counts_logic.py`,
      `counts_layers.py`, `report_logic.py`, `panel.py`, `run_panel.py`,
      `dialog_import.ui`, `dialog_export.ui`, `dialog_config.ui`,
      `panel_validation.ui`, `run_dock.ui`, `icon.png`, `LICENSE` y
      `LICENSE-MIT-matsimkit.txt`.
- [ ] Excluidos: `__pycache__/`, `*.pyc`/`*.pyo`, tests (`test_*.py`,
      `plugin_tests/`), notas/docs (`*.md`, `*.jsonl`), archivos ocultos y
      `*.tmp`.
- [ ] Sin binarios compilados: **no existe `resources.py` ni `resources.qrc`**;
      los tres `.ui` se cargan en runtime con `uic.loadUiType` y se aplican en
      código (incluido el stretch de la última columna). **No se usa `pyrcc5`
      ni `pyuic5`**: no hay paso de compilación de recursos.
- [ ] Determinista: entradas ordenadas, `date_time=1980-01-01`, permisos
      fijos y `ZIP_DEFLATED` nivel 9 real; dos ejecuciones dan el mismo
      `sha256` (el test `plugin_tests/test_packaging.py` lo verifica byte a
      byte). `.gitattributes` fija `text eol=lf` en `plugin/**` para que
      `core.autocrlf` no cambie el hash entre checkouts.
- [ ] Contenido sincronizado: `--check` compara **byte a byte** cada miembro
      con su archivo del árbol (incluido `metadata.txt` completo), no solo los
      nombres; un ZIP con código viejo bajo el mismo nombre falla.
- [ ] Sidecar: el build escribe `dist/qgis2matsim-<version>.zip.sha256` y
      `--check` lo compara con el hash real del ZIP cuando existe.
- [ ] El ZIP **sí** incluye el núcleo `src/matsimkit/**` bajo
      `qgis2matsim/src/matsimkit/` (con `config_enrich.py`, el post-proceso del
      config del export). El plugin sigue importando `matsimkit` desde el Python
      de QGIS (ver §5).
- [ ] `--check` termina con `OK ... (42 archivos, versión 0.9.3)`, un único
      `sha256:` y, si existe el sidecar, una línea `sidecar: ... (verificado)`.

## 5. Requisito externo: matsimkit

El plugin invoca matsimkit de forma perezosa dentro de las tareas. El ZIP
**sí** transporta el código fuente del núcleo bajo `qgis2matsim/src/matsimkit/`
(para que una release sea autocontenida y auditable), pero QGIS sigue
importándolo como paquete instalado: la copia del ZIP no se añade a `sys.path`
automáticamente. En el Python de QGIS hay que instalarlo desde el repo o desde
un wheel:

```bash
pip install -e <ruta-al-repo>       # desarrollo
pip install matsimkit-<version>.whl # distribución
```

- [ ] Documentado en el README/checklist y en el mensaje de error del plugin
      (`MISSING_DEPENDENCY_MSG`).
- [ ] La copia de `src/matsimkit/**` viaja bajo `qgis2matsim/src/matsimkit/`
      y `--check` la compara byte a byte igual que el resto del árbol; cada
      release debe regenerar el ZIP para que no quede desactualizada.

## 6. Licencias y atribución

- [ ] Plugin: **GPL-2.0-or-later** (`LICENSE` en el ZIP con el aviso **y el
      texto completo de la GPL-2.0**, `license=GPL-2.0-or-later` en
      `metadata.txt`; el script falla si falta el texto).
- [ ] Núcleo matsimkit: **MIT**, con el texto completo empaquetado como
      `LICENSE-MIT-matsimkit.txt` (copia exacta del `LICENSE` de la raíz; el
      script falla si divergen). El `LICENSE` del plugin apunta a ese archivo,
      no a un `LICENSE` de la raíz que no viaja.
- [ ] matsimkit/eqasim se invocan por subproceso en F3/F4: **no** se
      distribuyen sus binarios ni sus datos en el ZIP.
- [ ] `about`/`changelog` mantienen la atribución «plugin GPL-2.0-or-later;
      núcleo matsimkit MIT».

## 7. Experimental

- [ ] `experimental=True` para la **0.9.1**: aparece marcado como experimental
      en el gestor de complementos mientras F3 no esté validado en campo.
- [ ] Al pasar a `1.0`: quitar `experimental=True` (o poner `False`) y revisar
      el `changelog`; un valor ausente equivale a no experimental.

## 8. Seguridad: sin secretos ni credenciales

El plugin no contiene credenciales. Verificación rápida (debe salir vacía):

```bash
grep -rniE "password|passwd|token|secret|api[_-]?key|BEGIN (RSA|OPENSSH)" \
  plugin/qgis2matsim
```

- [ ] Sin claves, tokens, contraseñas, rutas personales ni correos de terceros
      más allá del `email` de autor de `metadata.txt`.
- [ ] Sin archivos de entorno (`.env`), logs ni GPKG de prueba en el ZIP.

## 9. Verificación de carga antes de subir

1. `python scripts/package_plugin.py` y `--check` (ver §4).
2. Carga headless desde el ZIP extraído, con el Python de QGIS (PowerShell):

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONPATH = "C:\Program Files\QGIS 3.40.10\apps\qgis-ltr\python"
& "C:\Program Files\QGIS 3.40.10\apps\Python312\python.exe" scripts\verify_plugin_zip.py
```

El script descomprime en un temporal, apunta `QGIS_PLUGINPATH` al directorio
padre, importa `qgis2matsim`, comprueba `classFactory`, parsea `metadata.txt`,
verifica las 12 acciones, los 4 submenús, el icono único de toolbar y el proveedor de Processing/menú `&MATSim`/toolbar, dispara las acciones de dock
(crean exactamente 2 docks: `qgis2matsimValidationDock` y
`qgis2matsimRunDock`) y ejercita `unload()` con un
`iface` stub (sin acciones, menú, iconos ni docks colgados; `unload()`
idempotente). Debe imprimir siete líneas `OK` y salir con código 0
(`OK metadata`, `OK import`, `OK classFactory`, `OK initGui`, `OK docks`,
`OK unload`, `OK unload idempotente`).

- [ ] `--check` OK.
- [ ] `verify_plugin_zip.py` OK.
- [ ] Suite sin QGIS: `python -m pytest -q` y
      `python -m pytest -q plugin_tests` verdes.
- [ ] `python -m compileall -q plugin scripts` OK.

## 10. Proceso de subida a plugins.qgis.org

1. **Crear/iniciar sesión** con OSGeo ID en <https://plugins.qgis.org/> (acción
   del usuario).
2. Ir a **Plugins → Add plugin** y subir el ZIP
   `dist/qgis2matsim-0.6.2.zip` (el repositorio exige el ZIP, no un `.tar.gz`).
3. Completar los campos de la ficha si la web los pide (nombre, descripción,
   versión); deben coincidir con `metadata.txt`.
4. Enviar. El plugin queda **pendiente de aprobación del staff**; no aparece
   publicado hasta que lo revisen.
5. Si el staff pide cambios: corregir, **subir la versión** (`metadata.txt` +
   `changelog`) y volver a empaquetar; no reutilizar la versión ya publicada.
6. Tras la aprobación, comprobar que aparece en el gestor de complementos de
   QGIS y que instala/activa/desactiva sin dejar UI colgada.

## 11. Checklist final (antes de pulsar «subir»)

- [ ] `version` única y `changelog` de esa versión.
- [ ] `metadata.txt` con los 8 campos obligatorios no vacíos.
- [ ] ZIP con `qgis2matsim/` en la raíz, 42 archivos, sin `__pycache__`/pyc.
- [ ] `LICENSE` (aviso + texto completo GPL-2.0) +
      `LICENSE-MIT-matsimkit.txt` dentro del ZIP.
- [ ] `--check` (contenido + sidecar) y `verify_plugin_zip.py` (docks incluidos)
      en verde.
- [ ] `experimental=True` (0.9.1).
- [ ] Sin secretos (grep vacío).
- [ ] Repo público y URL de `repository`/`tracker` correctas.
- [ ] Requisito externo matsimkit documentado.
- [ ] `dist/qgis2matsim-0.9.3.zip.sha256` generado y verificado; su sha256
      anotado para la submission.
