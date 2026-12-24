"""Mixin de velocidad del Panel de Ajuste Rápido.

Extracto del split de ``panel_quick_adjust.py`` (Hito de deuda de
publicación): todo lo que gira alrededor del control ``spinFreespeed`` y
de la unidad km/h ↔ m/s. La capa guarda SIEMPRE m/s; la vista muestra la
unidad activa y una etiqueta con el equivalente. ``_current_speed_ms``
devuelve el original sin redondear mientras el control no se edite (el
spinbox muestra km/h con 1 decimal: 13.9 m/s → 50.0 km/h → 13.888… m/s
perdería precisión si se convirtiera siempre).
"""

# ``logic`` se importa calificado para el techo del spin
# (``logic.MAX_SPEED_KMH``, ``logic.kmh_to_ms``).
from . import quick_adjust_logic as logic
from .quick_adjust_logic import (
    SPEED_UNIT_KMH,
    SPEED_UNIT_MS,
    ms_to_kmh,
    speed_in_unit,
    speed_to_layer,
)


class QuickAdjustSpeed:
    """Control de freespeed con doble unidad, sin estado propio.

    Estado requerido del panel: ``_speed_unit`` (SPEED_UNIT_*),
    ``_freespeed_ms`` (m/s de la capa o ``None``), ``_freespeed_loaded``
    (si la capa trae freespeed) y ``_speed_display`` (valor mostrado al
    cargar/convertir, detecta edición).
    """

    def _configure_speed_spin(self):
        """Rango, decimales y sufijo del control según la unidad activa."""
        kmh = self._speed_unit == SPEED_UNIT_KMH
        self.spinFreespeed.blockSignals(True)
        self.spinFreespeed.setDecimals(1 if kmh else 2)
        self.spinFreespeed.setMaximum(
            logic.MAX_SPEED_KMH if kmh
            else logic.kmh_to_ms(logic.MAX_SPEED_KMH))
        self.spinFreespeed.setSingleStep(1.0 if kmh else 0.5)
        self.spinFreespeed.setSuffix(" km/h" if kmh else " m/s")
        self.spinFreespeed.blockSignals(False)

    def _render_freespeed(self):
        """Muestra ``_freespeed_ms`` en la unidad activa y el equivalente."""
        self._configure_speed_spin()
        self.spinFreespeed.blockSignals(True)
        if self._freespeed_ms is None:
            self.spinFreespeed.setValue(0.0)
        else:
            self.spinFreespeed.setValue(
                speed_in_unit(self._freespeed_ms, self._speed_unit))
        self.spinFreespeed.blockSignals(False)
        self._speed_display = self.spinFreespeed.value()
        self._update_speed_secondary()

    def _current_speed_ms(self) -> float | None:
        """Velocidad del control en m/s sin redondear si no se editó.

        El spinbox muestra km/h con 1 decimal: convertir siempre esa vista
        alteraría el freespeed original (13.9 m/s → 50.0 km/h → 13.888… m/s).
        """
        if not self._freespeed_loaded:
            return None
        displayed = self.spinFreespeed.value()
        if self._speed_display is not None and displayed == self._speed_display:
            return self._freespeed_ms
        return speed_to_layer(displayed, self._speed_unit)

    def _update_speed_secondary(self, *_args):
        """Etiqueta secundaria con el valor en la unidad NO activa."""
        value_ms = self._current_speed_ms()
        if value_ms is None:
            self.lblFreespeedSecondary.setText("—")
            return
        if self._speed_unit == SPEED_UNIT_KMH:
            self.lblFreespeedSecondary.setText(f"= {value_ms:.2f} m/s")
        else:
            self.lblFreespeedSecondary.setText(
                f"= {ms_to_kmh(value_ms):.1f} km/h")

    def _on_speed_unit_toggled(self, checked: bool):
        """Cambia km/h ↔ m/s conservando la velocidad física."""
        self._freespeed_ms = self._current_speed_ms()
        self._speed_unit = SPEED_UNIT_MS if checked else SPEED_UNIT_KMH
        self._render_freespeed()
