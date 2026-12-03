"""Tipos de campo compatibles con Qt5 (QVariant) y Qt6 (QMetaType).

Qt6 (QGIS 4) elimina ``QVariant.Type``: ``QVariant.String`` y compañía
lanzan ``AttributeError``. El sustituto es ``QMetaType.Type``, cuyos valores
coinciden numéricamente con ``QVariant.Type``.

No basta con que ``QMetaType`` exista (PyQt5 ≥ 5.15 lo trae): sip puede
rechazarlo en el constructor de ``QgsField`` de QGIS 3.x. La sonda construye
un ``QgsField`` REAL con ``QMetaType`` y solo si funciona se usan esas
constantes; en caso contrario se cae a ``QVariant`` (lo correcto en QGIS
3.x). Usar SIEMPRE estas constantes al construir ``QgsField``; no importes
``QVariant`` directo en módulos nuevos.
"""

from __future__ import annotations

_FIELD_TYPES = None

try:  # Qt6 / QGIS 4 (y PyQt5 ≥ 5.15 si QgsField lo acepta)
    from qgis.PyQt.QtCore import QMetaType
    from qgis.core import QgsField

    # Sonda: sip rechaza el enum si esta firma no existe → excepción → QVariant.
    QgsField("probe", QMetaType.Type.QString)
    _FIELD_TYPES = QMetaType.Type
except Exception:  # noqa: BLE001 - PyQt5/sip sin aceptación: caer a QVariant
    from qgis.PyQt.QtCore import QVariant

    _FIELD_TYPES = QVariant

FIELD_STRING = _FIELD_TYPES.QString
FIELD_INT = _FIELD_TYPES.Int
FIELD_DOUBLE = _FIELD_TYPES.Double
FIELD_BOOL = _FIELD_TYPES.Bool

__all__ = ["FIELD_STRING", "FIELD_INT", "FIELD_DOUBLE", "FIELD_BOOL"]
