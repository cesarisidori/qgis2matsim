"""Edición masiva de atributos de red (0.10.23).

Aplica una expresión QGIS a un campo de ``mk_links``/``mk_nodes`` sobre la
capa entera o la selección, agrupando TODAS las escrituras en UN comando
de edición (`beginEditCommand`/`endEditCommand`). Sin el grupo, cada
`changeAttributeValue` suelto encarece el push del undo conforme crece el
buffer (cuadrático): con 56k links la edición de la capacidad entera
congela QGIS varios minutos; con el grupo tarda menos de un segundo.

La acción NO confirma la capa ni journaliza: deja el buffer listo para
«Registrar ediciones de red», que hace el commit y el journal como con
cualquier otra edición.
"""

from qgis.core import (Qgis, QgsExpression, QgsExpressionContext,
                       QgsFeatureRequest)
from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox,
                                 QFormLayout, QLabel, QLineEdit, QRadioButton,
                                 QVBoxLayout)


BULK_EDIT_ACTION = "qgis2matsimBulkEdit"


class _BulkEditDialog(QDialog):
    """Diálogo mínimo: capa, campo, expresión y alcance."""

    def __init__(self, parent, layers):
        super().__init__(parent)
        self.setWindowTitle("Edición masiva de atributos de red")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.layer_combo = QComboBox(self)
        for layer in layers:
            self.layer_combo.addItem(layer.name(), layer.id())
        form.addRow("Capa", self.layer_combo)
        self.field_combo = QComboBox(self)
        self.field_combo.setEditable(True)
        form.addRow("Campo", self.field_combo)
        self.expression_edit = QLineEdit(self)
        self.expression_edit.setPlaceholderText(
            "expresión QGIS, p. ej. capacity * 1.5")
        form.addRow("Expresión", self.expression_edit)
        scope_row = QVBoxLayout()
        self.scope_all = QRadioButton("Toda la capa", self)
        self.scope_selection = QRadioButton("Solo la selección", self)
        self.scope_all.setChecked(True)
        scope_row.addWidget(self.scope_all)
        scope_row.addWidget(self.scope_selection)
        form.addRow("Alcance", scope_row)
        layout.addLayout(form)
        hint = QLabel(
            "Aplica la expresión a cada feature del alcance agrupando los "
            "cambios en un solo comando de edición. NO confirma: después "
            "usa «Registrar ediciones de red» para journalizar y confirmar.",
            self)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, parent=self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Aplicar")
        layout.addWidget(buttons)
        self.layer_combo.currentIndexChanged.connect(self._fill_fields)
        self._fill_fields()

    def _fill_fields(self, _index=0):
        self.field_combo.clear()
        layer = self._layer()
        if layer is None:
            return
        self.field_combo.addItems(
            [field.name() for field in layer.fields()])

    def _layer(self):
        from qgis.core import QgsProject
        layer_id = self.layer_combo.currentData()
        return QgsProject.instance().mapLayer(layer_id)


class BulkEditActions:
    """Mixin de `MatsimPlugin` con la acción «Edición masiva de atributos…»."""

    def _bulk_edit_candidates(self):
        """Capas de sesión de red ordenadas: mk_links primero, mk_nodes después."""
        from .session_layers import _layer_table

        order = {"mk_links": 0, "mk_nodes": 1}
        layers = []
        for layer in (self.iface.activeLayer(),
                      *_project_layers()):
            if layer is None or layer in layers:
                continue
            if _layer_table(layer) in order:
                layers.append(layer)
        return sorted(layers, key=lambda l: order[_layer_table(l)])

    def _open_bulk_edit(self, _checked=False):
        """«Edición masiva de atributos…»: expresión por feature, en grupo."""
        try:
            layers = self._bulk_edit_candidates()
            if not layers:
                self._notify_project(
                    "No hay capas de red (mk_links/mk_nodes) cargadas: "
                    "importa u abre el proyecto primero.", Qgis.Warning)
                return
            dialog = _BulkEditDialog(
                self.iface.mainWindow(), layers)
            if not dialog.exec():
                return
            layer = dialog._layer()
            field_name = dialog.field_combo.currentText().strip()
            expression_text = dialog.expression_edit.text()
            _apply_bulk_edit(layer, field_name, expression_text,
                             selection_only=dialog.scope_selection.isChecked(),
                             notify=self._notify_project)
        except Exception as exc:  # noqa: BLE001 - nunca propagar desde un slot Qt
            from .action_errors import report_action_error
            report_action_error(self.iface, exc, "editar atributos en masa")


def _project_layers():
    from qgis.core import QgsProject
    return list(QgsProject.instance().mapLayers().values())


def _apply_bulk_edit(layer, field_name, expression_text, selection_only,
                     notify):
    """Aplica `expression_text` a `field_name` de `layer` en UN comando.

    Returns:
        Número de features cambiadas (0 si nada que cambiar).
    """
    index = layer.fields().indexOf(field_name) if field_name else -1
    if index < 0:
        notify(f"Campo '{field_name}' no existe en «{layer.name()}».",
               Qgis.Critical)
        return 0
    expression = QgsExpression(expression_text)
    context = QgsExpressionContext()
    context.setFields(layer.fields())
    if expression.hasParserError():
        notify(f"Expresión inválida: {expression.parserErrorString()}",
               Qgis.Critical)
        return 0
    request = (QgsFeatureRequest(layer.selectedFeatureIds())
               if selection_only and layer.selectedFeatureIds()
               else QgsFeatureRequest())
    count = 0
    errors: list[str] = []
    was_editing = layer.isEditable()
    if not was_editing and not layer.startEditing():
        notify(f"No se pudo entrar en edición en «{layer.name()}».",
               Qgis.Critical)
        return 0
    # Dos pasadas: evaluar TODO el alcance sobre el snapshot pre-edición y
    # recién entonces escribir. Iterar getFeatures() mientras crece el
    # buffer re-explora los cambios pendientes en cada nextFeature (O(n²))
    # y congela la GUI, con o sin comando agrupado.
    expression.prepare(context)
    pending: list[tuple[int, object]] = []
    for feature in layer.getFeatures(request):
        context.setFeature(feature)
        value = expression.evaluate(context)
        if expression.hasEvalError():
            errors.append(f"fid {feature.id()}: {expression.evalErrorString()}")
        elif value is None:
            errors.append(f"fid {feature.id()}: la expresión dio NULL")
        else:
            pending.append((feature.id(), value))
    if errors:
        if not was_editing:
            layer.rollback()
        notify(
            "NADA se aplicó: "
            f"{len(errors)} error(es) de evaluación; primero: "
            + "; ".join(errors[:3]), Qgis.Critical)
        return 0
    layer.beginEditCommand("Edición masiva de red")
    for fid, value in pending:
        layer.changeAttributeValue(fid, index, value)
        count += 1
    layer.endEditCommand()
    scope = "selección" if selection_only else "capa entera"
    notify(
        f"Edición masiva en «{layer.name()}»: campo '{field_name}' = "
        f"{expression_text} aplicado a {count} feature(s) ({scope}) en un "
        "solo comando. Ejecuta «Registrar ediciones de red» para "
        "journalizar y confirmar.", Qgis.Success)
    return count
