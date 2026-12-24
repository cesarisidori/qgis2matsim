"""Mixin de volúmenes/GEH y perfil 24 h del Panel de Ajuste Rápido.

Extracto del split de ``panel_quick_adjust.py`` (Hito de deuda de
publicación). Dos secciones que comparten los datos de conteo/simulado:

- **Volúmenes y GEH**: pintado diario/horario de observado, simulado
  (escalado a la muestra) y GEH del modo activo, con el estado del conteo.
- **Perfil 24 h**: tabla del dock con observado vs simulado por hora leído
  de ``linkstats.txt`` (o eventos pequeños) vía ``linkstats_logic``, con
  caché por (ruta, link) y nota accionable cuando no hay tabla.
"""

import os

from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QTableWidgetItem

from . import linkstats_logic
from .counts_layers import GEH_ACCEPTABLE, GEH_GOOD
from .qt_compat import ALIGN_RIGHT, ALIGN_VCENTER
from .quick_adjust_logic import (
    HOURLY_GEH_HINT,
    VOLUME_UNIT_DAILY,
    VOLUME_UNIT_HOURLY,
    scaled_simulated_volume,
)
from .runner import KEY_RUN_OUTPUT

LOG_TAG = "QGIS2MATSim"


class QuickAdjustHourly:
    """Volúmenes/GEH por hora y perfil 24 h, sin estado propio.

    Estado requerido del panel: ``_counts_hourly``/``_counts_daily`` (capa
    «Conteos»), ``_observed_daily``/``_simulated_daily``/``_simulated_hourly``
    (calibración/red), ``_geh_max_hora``, ``_linkstats_hourly``/
    ``_linkstats_path``/``_hourly_kind``/``_hourly_note``/``_hourly_cache``
    (perfil 24 h), ``_status_base``, ``_current_layer``/``_network_layer``,
    ``_settings`` y los widgets del ``.ui``. El método
    ``_calculate_geh(sim, obs)`` (con la muestra aplicada) vive en el panel.
    """

    # ------------------------------------------------------- volúmenes y horas

    def _daily_total(self):
        """Total diario disponible: fila ``hora=0`` de «Conteos» o calibración."""
        if self._counts_daily is not None:
            return self._counts_daily
        return self._observed_daily

    def _counts_status(self, link_id: str) -> str:
        """Resumen del conteo del link para el log y el status del panel."""
        if self._counts_hourly:
            hour_1 = self._counts_hourly.get(1)
            first = "—" if hour_1 is None else f"{hour_1:.0f}"
            text = (f"Conteo de {link_id}: {len(self._counts_hourly)} h; "
                    f"hora 1 = {first}")
            total = self._daily_total()
            if total is None:
                return f"{text}; sin total diario"
            return f"{text}; total diario = {total:.0f}"
        if self._counts_daily is not None:
            return (f"Conteo de {link_id}: total diario = "
                    f"{self._counts_daily:.0f} (sin desglose horario)")
        return ""

    def _render_volumes(self):
        """Pinta observado, simulado y GEH según el modo diario u horario."""
        hourly_mode = (self.chkModoHorario.isChecked()
                       and bool(self._counts_hourly))
        hour = int(self.spinHora.value())

        if hourly_mode:
            observed = self._counts_hourly.get(hour)
            simulated_hour = self._simulated_hourly.get(hour)
            if simulated_hour is None:
                # linkstats es la fuente horaria de la corrida cuando la capa
                # no materializó vol_<h>.
                simulated_hour = self._linkstats_hourly.get(hour)
        else:
            # Diario: si la calibración no trae observado, cae al total de la
            # capa «Conteos» (fila hora=0) antes de mostrar «sin conteo».
            observed = self._daily_total()
            simulated_hour = None

        if observed is None:
            self.lblVolumenObservado.setText(
                "— (sin conteo a esa hora)" if hourly_mode
                else "— (sin conteo)")
        else:
            unit = VOLUME_UNIT_HOURLY if hourly_mode else VOLUME_UNIT_DAILY
            self.lblVolumenObservado.setText(f"{observed:.0f} {unit}")

        # El simulado se muestra ya escalado a la demanda real (×100/%),
        # comparable con el observado y coherente con el GEH de abajo.
        percentage = self._current_sample_percentage()
        if simulated_hour is not None:
            scaled = scaled_simulated_volume(simulated_hour, percentage)
            self.lblVolumenSimulado.setText(
                f"{scaled:.0f} {VOLUME_UNIT_HOURLY}")
        elif self._simulated_daily is not None:
            scaled = scaled_simulated_volume(self._simulated_daily, percentage)
            self.lblVolumenSimulado.setText(
                f"{scaled:.0f} {VOLUME_UNIT_DAILY}")
        else:
            self.lblVolumenSimulado.setText("—")

        if hourly_mode:
            geh = (self._calculate_geh(simulated_hour, observed)
                   if simulated_hour is not None else None)
        else:
            geh = self._calculate_geh(self._simulated_daily, observed)
        self._set_geh_display(geh)

        if hourly_mode and self._geh_max_hora is not None:
            self.lblGehMaxHora.setText(
                f"{self._geh_max_hora:.2f} (peor hora)")
        else:
            self.lblGehMaxHora.setText("—")

        status = self._status_base
        if hourly_mode:
            if simulated_hour is None:
                status = f"{status} · {HOURLY_GEH_HINT}" if status \
                    else HOURLY_GEH_HINT
            elif observed is None:
                status = (f"{status} · sin conteo observado de la hora "
                          f"{hour}") if status else \
                    f"Sin conteo observado de la hora {hour}"
            else:
                status = (f"{status} · GEH de la hora {hour}") if status \
                    else f"GEH de la hora {hour}"
        self._show_status(status)

    def _set_geh_display(self, geh):
        """Pinta el GEH (número coloreado o «—» sin estilo)."""
        if geh is not None:
            self.lblGEH.setText(f"{geh:.2f}")
            self._style_geh_label(geh)
        else:
            self.lblGEH.setText("—")
            self.lblGEH.setStyleSheet(
                "font-family: monospace; font-size: 14px; "
                "font-weight: bold; color: #000000;")

    def _set_hourly_controls(self, available: bool):
        """Habilita el modo horario solo si el link trae horas en «Conteos»."""
        self.chkModoHorario.blockSignals(True)
        if not available:
            self.chkModoHorario.setChecked(False)
        self.chkModoHorario.setEnabled(available)
        self.chkModoHorario.blockSignals(False)
        self.spinHora.setEnabled(available
                                 and self.chkModoHorario.isChecked())

    def _on_hourly_mode_toggled(self, checked: bool):
        """Alterna diario/horario y repinta volúmenes y GEH."""
        if checked and not self._counts_hourly:
            self.chkModoHorario.blockSignals(True)
            self.chkModoHorario.setChecked(False)
            self.chkModoHorario.blockSignals(False)
            checked = False
        self.spinHora.setEnabled(bool(self._counts_hourly) and checked)
        self._render_volumes()

    def _on_hour_changed(self, _value):
        """Al cambiar la hora, recalcula el observado y el GEH mostrados."""
        if self.tblHourly.rowCount() >= int(self.spinHora.value()):
            self.tblHourly.selectRow(int(self.spinHora.value()) - 1)
        if self.chkModoHorario.isChecked():
            self._render_volumes()

    # ------------------------------------------------------- perfil 24 h

    def _output_directories(self) -> list[str]:
        """Carpetas donde buscar el linkstats/eventos de la corrida."""
        directories = []
        for layer in (self._current_layer, self._network_layer):
            if layer is None:
                continue
            directory = linkstats_logic.output_dir_for_source(layer.source())
            if directory:
                directories.append(directory)
        settings_dir = self._settings.value(KEY_RUN_OUTPUT, "", type=str)
        if settings_dir:
            directories.append(settings_dir)
        return directories

    def _load_hourly_profile(self, link_id: str):
        """Carga el perfil horario del link y lo pinta (o lo oculta)."""
        self._linkstats_hourly = {}
        self._linkstats_path = ""
        self._hourly_kind = ""
        self._hourly_note = ""
        source = linkstats_logic.hourly_source(self._output_directories())
        if not source.path:
            self._hourly_note = source.note
            self._render_hourly_table()
            return

        cache_key = (source.path, link_id)
        hourly = self._hourly_cache.get(cache_key)
        if hourly is None:
            try:
                hourly = linkstats_logic.link_hourly(source.path, link_id)
            except Exception as exc:  # noqa: BLE001 - archivo ilegible: aviso
                QgsMessageLog.logMessage(
                    f"No se pudo leer el perfil horario ({source.path}): {exc}",
                    LOG_TAG, Qgis.Warning)
                self._hourly_note = (
                    f"no se pudo leer {os.path.basename(source.path)}: {exc}")
                self._render_hourly_table()
                return
            self._hourly_cache[cache_key] = hourly
        self._linkstats_hourly = hourly
        self._linkstats_path = source.path
        self._hourly_kind = source.kind
        if not hourly:
            self._hourly_note = (
                f"el link {link_id} no aparece en "
                f"{os.path.basename(source.path)}")
        self._render_hourly_table()

    def _render_hourly_table(self):
        """Pinta las 24 filas observado/simulado/GEH o esconde el grupo."""
        rows = linkstats_logic.hourly_rows(
            self._counts_hourly, self._linkstats_hourly,
            sample_percentage=self._current_sample_percentage())
        if not self._linkstats_hourly:
            self.tblHourly.setRowCount(0)
            self.lblHourlySource.setText(self._hourly_note or "—")
            # La nota explica por qué no hay tabla (eventos demasiado grandes,
            # link ausente…); sin nota, el grupo no ocupa espacio.
            self.grpHourly.setVisible(bool(self._hourly_note))
            return

        self.tblHourly.setRowCount(len(rows))
        for index, row in enumerate(rows):
            values = (
                str(row.hour),
                "—" if row.observed is None else f"{row.observed:.0f}",
                "—" if row.simulated is None else f"{row.simulated:.0f}",
                "—" if row.geh is None else f"{row.geh:.2f}",
            )
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column:
                    item.setTextAlignment(ALIGN_RIGHT | ALIGN_VCENTER)
                if column == 3 and row.geh is not None:
                    item.setForeground(QColor(self._geh_color(row.geh)))
                self.tblHourly.setItem(index, column, item)

        observed_total, simulated_total, worst_geh = \
            linkstats_logic.totals(rows)
        kind = "eventos" if self._hourly_kind == "events" else "linkstats"
        parts = [f"{os.path.basename(self._linkstats_path)} ({kind})"]
        if observed_total is not None:
            parts.append(f"observado (conteo) = {observed_total:.0f}")
        if simulated_total is not None:
            parts.append(f"simulado 24 h = {simulated_total:.0f}")
        if worst_geh is not None:
            parts.append(f"peor GEH = {worst_geh:.2f}")
        self.lblHourlySource.setText(" · ".join(parts))
        self.grpHourly.setVisible(True)

    @staticmethod
    def _geh_color(geh: float) -> str:
        """Color del GEH con los mismos umbrales que el label principal."""
        if geh < GEH_GOOD:
            return "#2E7D32"
        if geh < GEH_ACCEPTABLE:
            return "#F57F17"
        return "#C62828"
