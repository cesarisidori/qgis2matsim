"""Tipos de campo compatibles con Qt5 (QVariant) y Qt6 (QMetaType).

Qt6 (QGIS 4) elimina ``QVariant.Type``: ``QVariant.String`` y compañía
lanzan ``AttributeError``. El sustituto es ``QMetaType.Type``, cuyos valores
coinciden numéricamente con los de ``QVariant.Type`` y son aceptados por
``QgsField`` desde QGIS 3.28 (PyQt5 ≥ 5.15 ya trae ``QMetaType``). Usar
SIEMPRE estas constantes al construir ``QgsField``; no importes ``QVariant``
directo en módulos nuevos.
"""

from __future__ import annotations

try:  # Qt6 / QGIS 4 (y PyQt5 ≥ 5.15): el enum que seguirá existiendo.
    from qgis.PyQt.QtCore import QMetaType

    FIELD_STRING = QMetaType.Type.QString
    FIELD_INT = QMetaType.Type.Int
    FIELD_DOUBLE = QMetaType.Type.Double
    FIELD_BOOL = QMetaType.Type.Bool
except ImportError:  # pragma: no cover - PyQt5 antiguo sin QMetaType
    from qgis.PyQt.QtCore import QVariant

    FIELD_STRING = QVariant.String
    FIELD_INT = QVariant.Int
    FIELD_DOUBLE = QVariant.Double
    FIELD_BOOL = QVariant.Bool

__all__ = ["FIELD_STRING", "FIELD_INT", "FIELD_DOUBLE", "FIELD_BOOL"]
