"""Acciones de edición del dock de Ajuste Rápido (mixin del panel).

Partición del Hito 3.2: el dock pinta y orquesta; este módulo concentra el
flujo de escritura y registro, que es la parte más delicada:

- «Aplicar» escribe en el buffer de edición de QGIS SOLO los campos que
  cambiaron (dos pasos, igual que antes);
- «Aplicar y Registrar» journaliza el link con la API pura
  ``Scenario.edit_session``/``edit_attr`` (``quick_adjust_logic``) y confirma
  la capa, pero solo cuando no hay otros cambios pendientes que se sacarían
  del buffer sin pasar por el journal.

Los métodos operan sobre los atributos del panel (``self._network_layer``,
``self._stored_values``, widgets…); es el mismo patrón de mixin que usa
``mainPlugin`` para sus dominios.
"""

from qgis.core import Qgis, QgsMessageLog, QgsProject

from . import quick_adjust_data as layer_data
from . import quick_adjust_logic as logic
from .edit_logic import layer_gpkg_path
from .session_layers import set_journal_commit

LOG_TAG = "QGIS2MATSim"


class QuickAdjustEdits:
    """Mixin con los slots de aplicación/registro del panel."""

    def _target_values(self) -> dict:
        """Valores de los controles para los campos que existen en la red."""
        fields = self._network_layer.fields() if self._network_layer else None
        if fields is None:
            return {}
        values = {}
        if fields.indexFromName('capacity') >= 0:
            values['capacity'] = float(self.spinCapacity.value())
        if fields.indexFromName('freespeed') >= 0:
            speed = self._current_speed_ms()
            if speed is not None:
                values['freespeed'] = speed
        if self._has_permlanes:
            values['permlanes'] = float(self.spinPermLanes.value())
        if self._has_modes:
            values['modes'] = logic.normalize_modes(self.editModes.text())
        return values

    @staticmethod
    def _differs(name: str, value, stored) -> bool:
        """¿El valor editado difiere del último leído de la capa?"""
        if name == 'modes':
            return logic.normalize_modes(value) != logic.normalize_modes(
                stored or "")
        if stored is None:
            return True
        try:
            return abs(float(value) - float(stored)) > 1e-9
        except (TypeError, ValueError):
            return str(value) != str(stored)

    def _apply_changes(self) -> list[str]:
        """Escribe en el buffer SOLO los campos que cambiaron; devuelve resumen."""
        if not self._network_layer or not self._current_link_id:
            return []
        changes = {name: value
                   for name, value in self._target_values().items()
                   if self._differs(name, value,
                                    self._stored_values.get(name))}
        applied = []
        for name, value in changes.items():
            if not self._apply_attribute_change(name, value):
                continue
            applied.append(self._describe_change(name, value))
            self._stored_values[name] = value
            if name == 'freespeed':
                self._freespeed_ms = value
        self._refresh_geh()
        self._refresh_validation()
        return applied

    @staticmethod
    def _describe_change(name: str, value) -> str:
        """Texto del cambio aplicado para el status/log."""
        if name == 'modes':
            return f"modos {value or '(vacío)'}"
        if name == 'capacity':
            return f"capacidad {float(value):.0f} veh/h"
        if name == 'freespeed':
            return f"velocidad {float(value):.2f} m/s"
        if name == 'permlanes':
            return f"carriles {float(value):g}"
        return f"{name} {value}"

    def _on_apply(self):
        """Aplica capacidad/permlanes/modos/velocidad al buffer de edición."""
        if not self._network_layer or not self._current_link_id:
            return

        applied = self._apply_changes()
        if not applied:
            self._show_status(
                "Sin cambios que aplicar: ajusta capacidad, permlanes, modos "
                "o velocidad (o la capa de red no tiene esos campos)")
            return
        self._show_status("Aplicado: " + ", ".join(applied))
        QgsMessageLog.logMessage(
            f"QuickAdjust: link {self._current_link_id} → "
            + ", ".join(applied), LOG_TAG, Qgis.Info)

    def _on_apply_and_register(self):
        """«Aplicar y Registrar»: buffer + journal del GPKG en un solo paso."""
        if not self._network_layer or not self._current_link_id:
            return

        applied = self._apply_changes()

        gpkg = layer_gpkg_path(self._network_layer.source())
        if gpkg is None:
            self._show_status(
                "Aplicado en el buffer, sin registrar: la capa de red no es "
                "del GeoPackage de sesión. Usa «Registrar ediciones de red».")
            return

        buffer = self._network_layer.editBuffer()
        changed = buffer.changedAttributeValues() if buffer is not None else {}
        blocker = logic.buffer_edits_blocker(changed, self._network_fid)
        if not blocker and buffer is not None:
            if buffer.addedFeatures():
                blocker = "hay altas pendientes en la capa"
            elif buffer.deletedFeatureIds():
                blocker = "hay bajas pendientes en la capa"
            elif buffer.changedGeometries():
                blocker = "hay geometrías movidas en la capa"
        if blocker:
            self._show_status(
                f"Aplicado en el buffer, sin registrar: {blocker}. Usa "
                "«Registrar ediciones de red» para confirmar la capa entera.")
            return

        changes, rejected = logic.pending_link_edits(
            changed, self._network_layer.fields(), self._network_fid,
            self._current_link_id)
        if rejected:
            self._show_status(
                f"Aplicado en el buffer, sin registrar: {rejected}. Corrige "
                "esos campos y usa «Registrar ediciones de red».")
            return
        if not changes:
            self._show_status(
                "Sin cambios que aplicar y registrar" if not applied else
                "Aplicado, pero no hay cambios del link en el buffer que "
                "registrar.")
            return

        ok, error = logic.register_link_edits(
            gpkg, self._current_link_id, changes)
        if not ok:
            self._show_status(f"No se pudo registrar en el journal: {error}")
            QgsMessageLog.logMessage(
                f"QuickAdjust: registro fallido del link "
                f"{self._current_link_id}: {error}", LOG_TAG, Qgis.Warning)
            return

        set_journal_commit(True)
        try:
            committed = self._network_layer.commitChanges()
        finally:
            set_journal_commit(False)
        if not committed:
            self._show_status(
                "Journal actualizado, pero la capa no se pudo confirmar: "
                "corrige el error y usa «Registrar ediciones de red».")
            return

        link_id = self._current_link_id
        self._load_and_display_data(link_id)
        prefix = "Aplicado y registrado" if applied else "Registrado"
        detail = ", ".join(applied) if applied else ", ".join(changes)
        self._show_status(f"{self._status_base} · {prefix}: {detail}")
        QgsMessageLog.logMessage(
            f"QuickAdjust: link {link_id} {prefix.lower()} → {detail}",
            LOG_TAG, Qgis.Info)

    def _apply_attribute_change(self, attr_name: str, value) -> bool:
        """Aplica un cambio de atributo en la capa de red (buffer de edición)."""
        if not self._network_layer or not self._network_id_field \
                or not self._current_link_id:
            return False
        if self._network_fid is None:
            feature = layer_data.feature_for_link(
                self._network_layer, self._network_id_field,
                self._current_link_id)
            if feature is None:
                return False
            self._network_fid = feature.id()
        if not self._network_layer.isEditable():
            if not self._network_layer.startEditing():
                QgsMessageLog.logMessage(
                    f"No se pudo poner en edición la capa "
                    f"{self._network_layer.name()}", LOG_TAG, Qgis.Warning)
                return False
        index = self._network_layer.fields().indexFromName(attr_name)
        if index < 0:
            return False
        return bool(self._network_layer.changeAttributeValue(
            self._network_fid, index, value))

    def _refresh_geh(self):
        """Recalcula volúmenes y GEH tras aplicar, conservando el modo."""
        link_id = self._current_link_id
        current = layer_data.values_from_feature(
            self._current_layer, self._current_feature)
        network = layer_data.network_data(
            self._network_layer, self._network_id_field, link_id)
        self._simulated_daily = self._first_value(current, network, 'vol_car')
        calibration = layer_data.calibration_data(
            QgsProject.instance(), self._current_layer, link_id)
        self._observed_daily = calibration.get('observado')
        self._geh_max_hora = calibration.get('geh_max_hora')
        self._simulated_hourly = layer_data.simulated_hourly(
            self._current_layer, self._current_feature, self._network_layer,
            self._network_id_field, link_id)
        self._counts_hourly, self._counts_daily = layer_data.counts_hours(
            QgsProject.instance(), self._current_layer, link_id)
        self._set_hourly_controls(bool(self._counts_hourly))
        self._status_base = (self._counts_status(link_id)
                             or f"Link {link_id} cargado")
        self._render_volumes()
