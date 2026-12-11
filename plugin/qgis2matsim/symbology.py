"""Simbología de los resultados: volúmenes y V/C (clases HCM A-F)."""

from qgis.core import (QgsField, QgsGraduatedSymbolRenderer, QgsLineSymbol,
                       QgsMessageLog, QgsProperty, QgsRendererRange,
                       QgsRuleBasedRenderer, Qgis)
from .field_types import FIELD_DOUBLE, FIELD_STRING
from qgis.PyQt.QtGui import QColor

from . import vc_logic


def _apply_volume_symbology(layer):
    """Aplica simbología de volumen (vol_car) a la capa de links.
    
    - Grosor de línea proporcional al volumen (0.5 para 0, 3.0 para 1000+)
    - Color con rampa: verde (bajo) → amarillo (medio) → rojo (alto)
    """
    # Verificar que existe el campo vol_car
    field_names = [f.name() for f in layer.fields()]
    if 'vol_car' not in field_names:
        return
    
    # Obtener estadísticas del campo vol_car usando aggregate
    from qgis.core import Qgis
    min_val, min_ok = layer.aggregate(Qgis.Aggregate.Min, 'vol_car')
    max_val, max_ok = layer.aggregate(Qgis.Aggregate.Max, 'vol_car')
    if not min_ok or not max_ok or min_val is None or max_val is None:
        return
    
    # Crear rangos para renderer graduado
    # 5 clases usando modo EqualInterval para simplicidad
    ranges = []
    num_classes = 5
    
    # Colores: verde -> amarillo -> rojo
    colors = [
        QColor('#2e7d32'),  # verde oscuro (bajo)
        QColor('#8bc34a'),  # verde claro
        QColor('#ffeb3b'),  # amarillo
        QColor('#ff9800'),  # naranja
        QColor('#c62828'),  # rojo (alto)
    ]
    
    for i in range(num_classes):
        lower = min_val + (max_val - min_val) * i / num_classes
        upper = min_val + (max_val - min_val) * (i + 1) / num_classes
        
        symbol = QgsLineSymbol.createSimple({
            'color': colors[i].name(),
            'width': '0.5',  # ancho base, se sobrescribe con data-defined
            'line_style': 'solid',
        })
        
        # Configurar ancho de línea data-defined basado en vol_car
        # Expresión: escala lineal de 0.5 (vol=0) a 3.0 (vol>=1000)
        width_expr = f'coalesce("vol_car", 0) * 2.5 / 1000 + 0.5'
        symbol_layer = symbol.symbolLayer(0)
        symbol_layer.setDataDefinedProperty(
            symbol_layer.Property.StrokeWidth,
            QgsProperty.fromExpression(width_expr)
        )
        
        ranges.append(QgsRendererRange(lower, upper, symbol, f'{lower:.0f} - {upper:.0f}'))
    
    renderer = QgsGraduatedSymbolRenderer('', ranges)
    renderer.setClassAttribute('vol_car')
    renderer.setMode(QgsGraduatedSymbolRenderer.EqualInterval)
    layer.setRenderer(renderer)
    layer.triggerRepaint()

def _apply_vc_ratio_symbology(layer):
    """Simbología rule-based del V/C con las clases HCM compartidas.

    Etiquetas, colores y umbrales salen de `vc_logic` (`LOS_THRESHOLDS`,
    `LOS_STYLES`): la misma fuente que calcula los campos, sin listas
    duplicadas que se desincronicen.
    """
    field_names = [f.name() for f in layer.fields()]
    use_los_field = "LOS" in field_names
    vc_expr = None
    if not use_los_field:
        vc_expr = vc_logic.vc_expression()

    root_rule = QgsRuleBasedRenderer.Rule(None)
    previous = 0.0
    for upper, letter in vc_logic.LOS_THRESHOLDS:
        _description, color, width = vc_logic.LOS_STYLES[letter]
        if use_los_field:
            filter_expr = f"\"LOS\" = '{letter}'"
        elif previous == 0.0:
            filter_expr = f"({vc_expr}) < {vc_logic.num(upper)}"
        else:
            filter_expr = (f"({vc_expr}) >= {vc_logic.num(previous)} AND "
                           f"({vc_expr}) < {vc_logic.num(upper)}")
        symbol = QgsLineSymbol.createSimple({
            "color": color, "width": width, "line_style": "solid"})
        rule = QgsRuleBasedRenderer.Rule(symbol)
        rule.setFilterExpression(filter_expr)
        rule.setLabel(vc_logic.los_rule_label(letter))
        root_rule.appendChild(rule)
        previous = upper

    _description, color, width = vc_logic.LOS_STYLES[vc_logic.LOS_OVERFLOW]
    if use_los_field:
        filter_expr = f"\"LOS\" = '{vc_logic.LOS_OVERFLOW}'"
    else:
        filter_expr = f"({vc_expr}) >= {vc_logic.num(previous)}"
    symbol = QgsLineSymbol.createSimple({
        "color": color, "width": width, "line_style": "solid"})
    rule = QgsRuleBasedRenderer.Rule(symbol)
    rule.setFilterExpression(filter_expr)
    rule.setLabel(vc_logic.los_rule_label(vc_logic.LOS_OVERFLOW))
    root_rule.appendChild(rule)

    color_none, width_none, style_none = vc_logic.LOS_STYLE_NONE
    symbol_else = QgsLineSymbol.createSimple({
        "color": color_none, "width": width_none, "line_style": style_none})
    rule_else = QgsRuleBasedRenderer.Rule(symbol_else)
    rule_else.setFilterExpression("ELSE")
    rule_else.setLabel("Sin dato (capacidad nula/0)")
    root_rule.appendChild(rule_else)

    renderer = QgsRuleBasedRenderer(root_rule)
    layer.setRenderer(renderer)
    layer.triggerRepaint()


def _document_vc_fields(layer, *, basis, k_factor, flow_capacity_factor,
                        sample_scale, capacity_period_s,
                        sample_percentage=None):
    """Alias/tooltip y custom properties del V/C y del LOS.

    El alias es lo que ve el usuario en la tabla de atributos: declara si el
    V/C es de hora simulada (linkstats) o de hora pico estimada (k_factor
    sobre el volumen diario).
    """
    alias = vc_logic.vc_field_alias(basis, k_factor)
    los_alias = vc_logic.los_field_alias(basis)
    comment = vc_logic.vc_field_comment(
        basis, k_factor=k_factor,
        flow_capacity_factor=flow_capacity_factor,
        sample_scale=sample_scale, sample_percentage=sample_percentage,
        capacity_period_s=capacity_period_s)
    for name, field_alias in (("v_c_ratio", alias), ("LOS", los_alias)):
        index = layer.fields().indexFromName(name)
        if index >= 0:
            layer.setFieldAlias(index, field_alias)
    layer.setCustomProperty("qgis2matsim/vc_basis", basis)
    layer.setCustomProperty("qgis2matsim/vc_label", alias)
    layer.setCustomProperty("qgis2matsim/vc_description", comment)
    layer.setCustomProperty("qgis2matsim/vc_k_factor", float(k_factor))
    layer.setCustomProperty("qgis2matsim/vc_flow_capacity_factor",
                            float(flow_capacity_factor))
    effective_scale = (vc_logic.sample_scale_from_percentage(sample_percentage)
                       if sample_percentage is not None
                       else float(sample_scale))
    layer.setCustomProperty("qgis2matsim/vc_sample_scale", effective_scale)
    layer.setCustomProperty("qgis2matsim/vc_sample_percentage",
                            effective_scale * 100.0)
    layer.setCustomProperty("qgis2matsim/vc_capacity_period_s",
                            float(capacity_period_s))


def _add_vc_ratio_and_los_fields(
        layer, *, basis=vc_logic.BASIS_DAILY,
        k_factor=vc_logic.DEFAULT_K_FACTOR,
        flow_capacity_factor=vc_logic.DEFAULT_FLOW_CAPACITY_FACTOR,
        sample_scale=vc_logic.DEFAULT_SAMPLE_SCALE,
        sample_percentage=None,
        capacity_period_s=vc_logic.DEFAULT_CAPACITY_PERIOD_S,
        volume_field="vol_car", capacity_field="capacity") -> bool:
    """Añade campos virtuales ``v_c_ratio`` y ``LOS`` a una tabla de links.

    Las expresiones las genera `vc_logic` (la misma fórmula y umbrales que usa
    `_transfer_volumes_to_network`): ``v_c_ratio`` es NULL con capacidad
    nula/0 y el alias declara la base (hora pico estimada o simulada).
    """
    from qgis.core import QgsField
    from .field_types import FIELD_DOUBLE, FIELD_STRING

    field_names = [f.name() for f in layer.fields()]
    if volume_field not in field_names or capacity_field not in field_names:
        QgsMessageLog.logMessage(
            f"V/C: faltan campos '{volume_field}'/'{capacity_field}' en "
            f"«{layer.name()}»", "QGIS2MATSim", Qgis.Warning)
        return False

    vc_sql = vc_logic.vc_expression(
        volume_field=volume_field, capacity_field=capacity_field,
        basis=basis, k_factor=k_factor,
        flow_capacity_factor=flow_capacity_factor,
        sample_scale=sample_scale, sample_percentage=sample_percentage,
        capacity_period_s=capacity_period_s)
    los_sql = vc_logic.los_expression(vc_sql, capacity_field=capacity_field)

    if "v_c_ratio" not in field_names:
        field = QgsField("v_c_ratio", FIELD_DOUBLE, len=10, prec=4)
        field.setAlias(vc_logic.vc_field_alias(basis, k_factor))
        field.setComment(vc_logic.vc_field_comment(
            basis, k_factor=k_factor,
            flow_capacity_factor=flow_capacity_factor,
            sample_scale=sample_scale, sample_percentage=sample_percentage,
            capacity_period_s=capacity_period_s))
        if not layer.addExpressionField(vc_sql, field):
            raise Exception("Error añadiendo campo virtual v_c_ratio")

    if "LOS" not in field_names:
        field = QgsField("LOS", FIELD_STRING, len=1)
        field.setAlias(vc_logic.los_field_alias(basis))
        field.setComment("Nivel de servicio HCM A-F calculado con el V/C.")
        if not layer.addExpressionField(los_sql, field):
            raise Exception("Error añadiendo campo virtual LOS")

    _document_vc_fields(
        layer, basis=basis, k_factor=k_factor,
        flow_capacity_factor=flow_capacity_factor,
        sample_scale=sample_scale, sample_percentage=sample_percentage,
        capacity_period_s=capacity_period_s)
    return True
