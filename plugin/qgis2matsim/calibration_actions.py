"""Acciones de conteos y calibración (F4) del plugin.

`CalibrationActions` reúne los slots «Cargar Conteos», «Ver Calibración» y
«Reporte de Calibración», más la simbología GEH y sus auxiliares. Los slots
corren en el hilo GUI; solo la lectura/parseo de archivos y la calibración
viajan a un `QgsTask`. En particular, el punto medio de cada link se calcula
en el hilo GUI (`layer_midpoints` lee la `QgsVectorLayer`): el worker recibe
coordenadas planas.

`export_counts` queda como función de módulo con fábrica de ajustes y diálogo
inyectables: `mainPlugin` los pasa desde sus propios globals para conservar
los puntos de monkeypatch históricos de los tests (`QgsSettings`,
`QFileDialog`).
"""

import os

from qgis.core import (Qgis, QgsCoordinateTransform, QgsMessageLog,
                       QgsProject, QgsSettings)
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from .action_errors import report_action_error
from .counts_layers import (SNAP_TOLERANCE_M, apply_geh_style,
                            build_geh_table, counts_export_rows,
                            create_counts_layer, find_network_layer,
                            join_geh_layer, layer_midpoints,
                            persist_layer, restore_previous_style,
                            snap_counts_to_network)
from .counts_logic import (CALIBRATION_GPKG, COUNTS_GPKG, KEY_COUNTS,
                           KEY_COUNTS_DIR, counts_export_from_rows,
                           counts_export_summary, counts_link_field,
                           counts_rows, existing_dir, find_network_source,
                           find_volume_source, format_calibration_message,
                           format_counts_export_message,
                           format_counts_message,
                           format_no_volumes_message, geh_rows,
                           load_sample_factor, load_volumes, network_midpoints,
                           volumes_are_hourly)
from .report_logic import (REPORT_FILENAME, REPORT_PDF_FILENAME,
                           build_calibration_report, build_pdf_report_model)
from .report_pdf_actions import export_report_pdf
from .run_logic import KEY_EXPORT_OUT_DIR, KEY_RUN_CONFIG, KEY_RUN_OUTPUT

#: Filtro del diálogo de conteos (todo lo que `compress` + `read_counts`
#: aceptan: XML/CSV/TXT/TSV y .gz/.bz2/.zst/.zstd).
COUNTS_FILTER = (
    "Conteos (*.xml *.csv *.txt *.tsv "
    "*.xml.gz *.xml.bz2 *.xml.zst *.xml.zstd "
    "*.csv.gz *.csv.bz2 *.csv.zst *.csv.zstd "
    "*.txt.gz *.txt.bz2 *.txt.zst *.txt.zstd "
    "*.tsv.gz *.tsv.bz2 *.tsv.zst *.tsv.zstd);;"
    "Todos los archivos (*)")


def export_counts(iface, settings_factory=QgsSettings,
                  file_dialog=QFileDialog):
    """«Exportar Conteos»: capa de puntos de QGIS → counts.xml v1.

    ``settings_factory``/``file_dialog`` son inyectables para que el slot de
    `mainPlugin` pase sus propios globals (los tests los sustituyen ahí).
    """
    try:
        from dataclasses import replace

        from matsimkit.counts import write_counts_xml

        layer = iface.activeLayer()
        rows, _extract_warnings = counts_export_rows(layer)
        project = QgsProject.instance()

        # Sin link_id en la capa: asignar el link más cercano por
        # distancia a la geometría de la red (una red XML no sirve, hace
        # falta la capa con geometrías).
        headers: list[str] = []
        for row in rows:
            for key in row:
                if key not in headers:
                    headers.append(key)
        link_field = counts_link_field(headers)
        needs_snap = bool(rows) and (
            link_field is None
            or any(row.get(link_field) is None
                   or not str(row.get(link_field)).strip()
                   for row in rows))
        network_layer = None
        snap_warnings = ()
        if needs_snap:
            network_layer, _field = find_network_layer(
                iface, project, confirm=lambda layer: _confirm_network_layer(
                    iface, layer))
            if network_layer is None:
                iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "La capa activa no tiene link_id asignado y no hay "
                    "una capa de red para asignarlo: activa la capa de "
                    "links de MATSim (con id y capacity/freespeed) o "
                    "asigna link_id a los puntos antes de exportar.")
                return
            rows, snap_warnings = snap_counts_to_network(
                rows, network_layer, SNAP_TOLERANCE_M,
                source_crs=layer.crs())
        stations, warnings = counts_export_from_rows(rows)

        # x/y: CRS de la red si hay una; si no, el del proyecto. Sin CRS
        # utilizable o si la transformación falla, la estación va sin
        # coordenadas (MATSim las acepta opcionales).
        if network_layer is None:
            network_layer, _field = find_network_layer(iface, project)
        if (network_layer is not None
                and network_layer.crs().isValid()):
            target_crs = network_layer.crs()
        elif project.crs().isValid():
            target_crs = project.crs()
        else:
            target_crs = None
        source_crs = layer.crs() if layer is not None else None
        if (target_crs is None or source_crs is None
                or not source_crs.isValid()):
            stations = [replace(station, x=None, y=None)
                        for station in stations]
        elif source_crs != target_crs:
            transform = QgsCoordinateTransform(
                source_crs, target_crs, project)
            moved = []
            for station in stations:
                if station.x is None or station.y is None:
                    moved.append(station)
                    continue
                try:
                    point = transform.transform(station.x, station.y)
                except Exception:  # noqa: BLE001 - sin x/y es válido
                    moved.append(replace(station, x=None, y=None))
                else:
                    moved.append(replace(station, x=point.x(),
                                         y=point.y()))
            stations = moved

        settings = settings_factory()
        last_dir = settings.value(KEY_COUNTS_DIR, "", type=str)
        suggested = (os.path.join(last_dir, "counts.xml") if last_dir
                     else "counts.xml")
        path, _selected = file_dialog.getSaveFileName(
            iface.mainWindow(),
            "Exportar conteos a counts.xml", suggested,
            "counts.xml (*.xml);;Todos los archivos (*)")
        if not path:
            return
        name = os.path.splitext(os.path.basename(path))[0]
        write_counts_xml(
            path, stations, name=name,
            desc=f"Conteos exportados desde «{layer.name()}»")
        settings.setValue(KEY_COUNTS, path)
        settings.setValue(KEY_COUNTS_DIR, os.path.dirname(path))

        summary = counts_export_summary(rows)
        message = format_counts_export_message(
            path, summary["stations"], summary["skipped_null"],
            summary["without_link"], summary["partial"])
        if snap_warnings:
            message += " " + " ".join(snap_warnings)
        if warnings or snap_warnings:
            iface.messageBar().pushWarning("QGIS2MATSim", message)
        else:
            iface.messageBar().pushSuccess("QGIS2MATSim", message)
    except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
        report_action_error(iface, exc, "exportar los conteos")


def _confirm_network_layer(iface, layer) -> bool:
    """Pregunta antes de usar como red una capa que solo tiene ``id``."""
    try:
        answer = QMessageBox.question(
            iface.mainWindow(), "QGIS2MATSim",
            f"La capa «{layer.name()}» tiene un campo de id pero no "
            "señales de red MATSim (capacity/freespeed/from_id/to_id). "
            "¿Usarla como red para la calibración?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes
    except Exception:  # noqa: BLE001 - sin diálogo se falla cerrado
        return False


class CalibrationActions:
    """Slots de conteos/calibración (mixin de `MatsimPlugin`)."""

    # ------------------------------------------------------ calibración F4

    def _network_search_dirs(self, settings) -> list[str]:
        """Carpetas donde buscar red/volúmenes si no hay capa de red activa.

        Salida y config de la última corrida (F3) y el directorio del último
        export (F2.2). De cada valor se toma el directorio si es un archivo.
        """
        directories = []
        for key in (KEY_RUN_OUTPUT, KEY_RUN_CONFIG, KEY_EXPORT_OUT_DIR):
            value = settings.value(key, "", type=str)
            if not value:
                continue
            directories.append(value if os.path.isdir(value)
                                else os.path.dirname(value))
        return directories

    def _persistence_base(self, settings) -> str | None:
        """Carpeta donde persistir conteos/calibración como GeoPackage.

        Se prefiere la salida de la última corrida; después la carpeta del
        proyecto, el export y el config. Devuelve ``None`` si ninguna existe
        (se trabajará con capas de memoria y se avisará).
        """
        project = QgsProject.instance()
        home = project.homePath() or ""
        project_file = project.fileName() or ""
        return existing_dir(
            settings.value(KEY_RUN_OUTPUT, "", type=str),
            home or project_file,
            settings.value(KEY_EXPORT_OUT_DIR, "", type=str),
            settings.value(KEY_RUN_CONFIG, "", type=str),
        )

    def _confirm_network_layer(self, layer) -> bool:
        """Pregunta antes de usar como red una capa que solo tiene ``id``."""
        return _confirm_network_layer(self.iface, layer)

    def _load_counts(self, _checked=False):
        """«Cargar Conteos»: counts.xml/CSV → capa de puntos «Conteos».

        Diálogo, elección de red, puntos medios de la red y creación de la
        capa van en el hilo GUI; la lectura del counts y el armado de filas
        (lo pesado en redes grandes) van en un `QgsTask`. Los puntos medios
        NO pueden calcularse en el worker: `layer_midpoints` recorre la
        `QgsVectorLayer` y esa API no es thread-safe.
        """
        try:
            from matsimkit import read_counts

            settings = QgsSettings()
            last_dir = settings.value(KEY_COUNTS_DIR, "", type=str)
            path, _selected = QFileDialog.getOpenFileName(
                self.iface.mainWindow(), "Cargar conteos (counts.xml o CSV)",
                last_dir, COUNTS_FILTER)
            if not path:
                return

            project = QgsProject.instance()
            network_layer, _field = find_network_layer(
                self.iface, project, confirm=self._confirm_network_layer)
            note = ""
            network_source = None
            if network_layer is not None:
                crs = network_layer.crs()
                network_source = network_layer.name()
                if not crs.isValid():
                    note = (" La red no tiene CRS válido: la capa «Conteos» se "
                            "crea sin CRS y los puntos usan sus coordenadas.")
            else:
                source = find_network_source(self._network_search_dirs(settings))
                if source is None:
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "No hay red para situar los conteos: activa la capa de "
                        "links (campo id) o ejecuta/exporta un escenario con "
                        "network.xml u output_network.xml.")
                    return
                network_source = source
                crs = project.crs()
                canvas = self.iface.mapCanvas()
                if (not crs.isValid()) and canvas is not None:
                    crs = canvas.mapSettings().destinationCrs()
                if crs.isValid():
                    note = (f" La red XML no declara CRS: los puntos usan el "
                            f"CRS del proyecto ({crs.authid()}).")
                else:
                    note = (" La red XML no declara CRS y el proyecto no tiene "
                            "CRS: los puntos se dibujan con coordenadas crudas.")

            # Hilo GUI: `layer_midpoints` llama `layer.getFeatures()` sobre una
            # `QgsVectorLayer` (no thread-safe). El worker solo recibe el dict
            # plano `link_id -> (x, y)`.
            midpoints = None
            if network_layer is not None:
                midpoints, _id_field = layer_midpoints(network_layer)

            def work():
                # Lectura/parseo en el worker: counts + filas (I/O y cálculo,
                # sin objetos de capa QGIS).
                counts = read_counts(path)
                if midpoints is not None:
                    points = midpoints
                else:
                    points = network_midpoints(network_source)
                rows, missing = counts_rows(counts, points)
                return counts, rows, missing

            def done(result):
                counts, rows, missing = result
                if not rows:
                    sample = ", ".join(repr(link) for link in missing[:5])
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Ningún link del conteo ({sample}) existe en la red: "
                        "revisa que los loc_id/refId sean ids de link de MATSim.")
                    return

                counts_layer = create_counts_layer(project, rows, crs)
                message_note = note
                base = self._persistence_base(settings)
                if base:
                    persisted = persist_layer(
                        project, counts_layer, os.path.join(base, COUNTS_GPKG),
                        counts_layer.name())
                    if persisted is None:
                        message_note += (" No se pudo persistir «Conteos» como "
                                         "GeoPackage: al reabrir el proyecto la "
                                         "capa no estará.")
                settings.setValue(KEY_COUNTS, path)
                settings.setValue(KEY_COUNTS_DIR, os.path.dirname(path))
                message = format_counts_message(
                    counts, rows, missing, network_source) + message_note
                if missing:
                    self.iface.messageBar().pushWarning("QGIS2MATSim", message)
                else:
                    self.iface.messageBar().pushSuccess("QGIS2MATSim", message)

            def fail(exc):
                report_action_error(self.iface, exc, "cargar los conteos")

            self._run_background("Cargando conteos MATSim", work, done, fail)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "cargar los conteos")

    def _show_calibration(self, _checked=False):
        """«Ver Calibración»: calcula el GEH de la última corrida y lo pinta.

        Lee los conteos de la última acción «Cargar Conteos» y los volúmenes
        simulados de la salida registrada por el dock de ejecución
        (`QGIS2MATSim/run/output`). La lectura/calibración corre en un
        `QgsTask`; la tabla GEH, el join y el renderer se crean al volver al
        hilo GUI (`taskCompleted`). Etiqueta la escala (diario vs máximo
        horario) y la cobertura; sin capa de red, conteos o volúmenes no se
        pinta nada y el mensaje dice exactamente qué falta.
        """
        try:
            from matsimkit import calibrate, read_counts
            from matsimkit.calibration import summary

            settings = QgsSettings()
            project = QgsProject.instance()
            layer, target_field = find_network_layer(
                self.iface, project, confirm=self._confirm_network_layer)
            if layer is None or not target_field:
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim",
                    "No hay capa de red activa con campo de id de link (id/"
                    "link_id): activa la capa «MATSim links» importada o "
                    "exportada antes de ver la calibración.")
                return

            counts_path = self._counts_path_or_none(settings)
            if counts_path is None:
                return
            volume_source = self._find_volume_file(settings)
            if volume_source is None:
                output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", format_no_volumes_message(output_dir))
                return
            scale = load_sample_factor(settings)

            def work():
                counts = read_counts(counts_path)
                volumes = load_volumes(volume_source)
                results = calibrate(counts, volumes, scale=scale)
                report = summary(results, scale=scale)
                return volumes, results, report

            def done(result):
                volumes, results, report = result
                if not results:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim", "Los conteos no tienen links que comparar.")
                    return
                if report["evaluated"] == 0 and report["hourly_links"] == 0:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Ningún link del conteo se puede comparar con "
                        f"{os.path.basename(volume_source)}: o no están en el "
                        "archivo, o el conteo es diario de 0/0 y no hay GEH que "
                        "calcular. Revisa los ids de link y los volúmenes.")
                    return

                table = build_geh_table(project, geh_rows(results), layer,
                                        target_field)
                if table is None:
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        "No se pudo crear la tabla de calibración (GEH).")
                    return
                base = self._persistence_base(settings)
                if base:
                    persisted = persist_layer(
                        project, table, os.path.join(base, CALIBRATION_GPKG),
                        table.name())
                    if persisted is None:
                        self.iface.messageBar().pushWarning(
                            "QGIS2MATSim",
                            "No se pudo persistir la tabla de calibración: al "
                            "reabrir el proyecto el mapa quedará gris. Vuelve a "
                            "ejecutar «Ver Calibración».")
                    else:
                        table = persisted

                if not join_geh_layer(layer, table, target_field):
                    self.iface.messageBar().pushCritical(
                        "QGIS2MATSim",
                        f"No se pudo unir la tabla de GEH a «{layer.name()}»: "
                        f"ningún valor de link_id coincide con el campo "
                        f"«{target_field}». Comprueba que la capa es la red de "
                        "la corrida y que sus ids son los de MATSim.")
                    return
                apply_geh_style(layer)
                message = format_calibration_message(
                    report, volume_source, volumes.mode,
                    volumes_are_hourly(volumes))
                self.iface.messageBar().pushSuccess("QGIS2MATSim", message)
                if report["scale"] == "horario":
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Conteo parcial (cobertura {report['coverage']}/24 h): no "
                        "hay GEH diario; el mapa pinta el máximo horario "
                        "(geh_max_hora) y la tabla conserva el desglose por hora.")
                elif report["partial"] and not volumes_are_hourly(volumes):
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"{report['partial']} link(s) con conteo parcial no se "
                        "comparan contra el volumen diario; usa linkstats.txt o "
                        "completa esas estaciones a 24 h.")
                if report["unmatched"]:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"{report['unmatched']} link(s) del conteo no están en "
                        f"{os.path.basename(volume_source)}: quedan en gris "
                        "(sin GEH).")
                if report.get("mode_excluded"):
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"{report['mode_excluded']} estación(es) de modos sin "
                        "volúmenes simulados de su modo (p. ej. counts_v2 de "
                        "bus contra vol_car): quedan sin GEH en vez de "
                        "compararse contra otro modo.")

            def fail(exc):
                report_action_error(self.iface, exc,
                                    "calcular la calibración")

            self._run_background("Calculando calibración MATSim", work, done,
                                 fail)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "calcular la calibración")

    def _counts_path_or_none(self, settings):
        """Ruta del último counts cargado, o ``None`` con mensaje crítico."""
        path = settings.value(KEY_COUNTS, "", type=str)
        if path and os.path.isfile(path):
            return path
        self.iface.messageBar().pushCritical(
            "QGIS2MATSim",
            "No hay conteos cargados: ejecuta antes «Cargar Conteos».")
        return None

    def _find_volume_file(self, settings):
        """Volúmenes de la salida registrada o de las carpetas de red, o ``None``."""
        output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
        volume_source = find_volume_source(output_dir) if output_dir else None
        if volume_source is None:
            for directory in self._network_search_dirs(settings):
                volume_source = find_volume_source(directory)
                if volume_source is not None:
                    break
        return volume_source

    def _ask_report_format(self):
        """Selector de formato del reporte; ``None`` si se cancela."""
        parent = None
        try:
            parent = self.iface.mainWindow()
        except Exception:  # noqa: BLE001 - sin ventana (tests) basta None
            parent = None
        choice, accepted = QInputDialog.getItem(
            parent, "Reporte de Calibración", "Formato del reporte:",
            ["HTML", "PDF"], 0, False)
        return choice if accepted else None

    def _export_calibration_report(self, _checked=False):
        """«Reporte de Calibración»: informe de conteos vs simulado.

        Mismos insumos que «Ver Calibración» (conteos de la última carga,
        volúmenes de la salida registrada y escala persistida). El usuario
        elige formato: HTML (autocontenido, `REPORT_FILENAME` junto a la
        salida/conteos, se sobrescribe en cada ejecución, como siempre) o
        PDF (ruta elegida con `QFileDialog`, plantilla `QgsPrintLayout` con
        mapa de la red). La lectura y la calibración corren en un `QgsTask`
        y el HTML se escribe en el worker, como hasta ahora; el layout y el
        export a PDF corren en el callback GUI (`done`), nunca en el worker.
        Abrir el archivo y avisar ocurre también en el hilo GUI.
        """
        try:
            from matsimkit import calibrate, read_counts
            from matsimkit.calibration import summary

            settings = QgsSettings()
            counts_path = self._counts_path_or_none(settings)
            if counts_path is None:
                return
            volume_source = self._find_volume_file(settings)
            if volume_source is None:
                output_dir = settings.value(KEY_RUN_OUTPUT, "", type=str)
                self.iface.messageBar().pushCritical(
                    "QGIS2MATSim", format_no_volumes_message(output_dir))
                return
            scale = load_sample_factor(settings)
            base = (self._persistence_base(settings)
                    or os.path.dirname(counts_path))

            report_format = self._ask_report_format()
            if report_format is None:
                return
            is_pdf = report_format == "PDF"
            if is_pdf:
                path, _selected = QFileDialog.getSaveFileName(
                    self.iface.mainWindow(),
                    "Exportar reporte de calibración como PDF",
                    os.path.join(base, REPORT_PDF_FILENAME),
                    "PDF (*.pdf)")
                if not path:
                    return
                if not path.lower().endswith(".pdf"):
                    path += ".pdf"
            else:
                path = os.path.join(base, REPORT_FILENAME)

            def work():
                counts = read_counts(counts_path)
                volumes = load_volumes(volume_source)
                results = calibrate(counts, volumes, scale=scale)
                report = summary(results, scale=scale)
                if not is_pdf and results and not (
                        report["evaluated"] == 0
                        and report["hourly_links"] == 0):
                    document = build_calibration_report(
                        results, report, counts_path=counts_path,
                        volume_path=volume_source, mode=volumes.mode)
                    with open(path, "w", encoding="utf-8",
                              newline="\n") as handle:
                        handle.write(document)
                return results, report, volumes.mode

            def done(result):
                results, report, mode = result
                if not results:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim", "Los conteos no tienen links que comparar.")
                    return
                if report["evaluated"] == 0 and report["hourly_links"] == 0:
                    self.iface.messageBar().pushWarning(
                        "QGIS2MATSim",
                        f"Ningún link del conteo se puede comparar con "
                        f"{os.path.basename(volume_source)}: o no están en el "
                        "archivo, o el conteo es diario de 0/0 y no hay GEH que "
                        "calcular. Revisa los ids de link y los volúmenes.")
                    return
                if report["evaluated"]:
                    detail = (f"{report['evaluated']} link(s) con GEH diario, "
                              f"{report['pct_ok']:.0f} % con GEH < 5.")
                else:
                    detail = (f"{report['hourly_links']} link(s) con GEH horario "
                              "(conteo parcial, sin GEH diario).")
                if is_pdf:
                    try:
                        try:
                            layer, _field = find_network_layer(
                                self.iface, QgsProject.instance(),
                                confirm=self._confirm_network_layer)
                        except Exception:  # noqa: BLE001 - sin mapa, PDF igual
                            layer = None
                        model = build_pdf_report_model(
                            results, report, counts_path=counts_path,
                            volume_path=volume_source, mode=mode)
                        export_report_pdf(model, path, network_layer=layer)
                    except Exception as exc:  # noqa: BLE001 - slot Qt
                        report_action_error(self.iface, exc,
                                            "generar el reporte PDF")
                        return
                self.iface.messageBar().pushSuccess(
                    "QGIS2MATSim",
                    f"Reporte de calibración generado en '{path}' ({detail})")
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))

            def fail(exc):
                report_action_error(self.iface, exc, "generar el reporte")

            self._run_background("Generando reporte de calibración", work,
                                 done, fail)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            report_action_error(self.iface, exc, "generar el reporte")

    def _restore_network_style(self, _checked=False):
        """Devuelve a la capa de red el estilo guardado antes del GEH."""
        try:
            layer, _field = find_network_layer(
                self.iface, QgsProject.instance(),
                confirm=self._confirm_network_layer)
            if layer is None:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    "No hay capa de red activa para restaurar la simbología.")
                return
            if restore_previous_style(layer):
                self.iface.messageBar().pushSuccess(
                    "QGIS2MATSim",
                    f"Simbología previa restaurada en «{layer.name()}».")
            else:
                self.iface.messageBar().pushWarning(
                    "QGIS2MATSim",
                    f"«{layer.name()}» no tiene una simbología guardada por "
                    "QGIS2MATSim (aún no se aplicó la calibración o ya se "
                    "restauró).")
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            QgsMessageLog.logMessage(str(exc), "QGIS2MATSim", Qgis.Critical)
            self.iface.messageBar().pushCritical(
                "QGIS2MATSim", f"No se pudo restaurar la simbología: {exc}")
