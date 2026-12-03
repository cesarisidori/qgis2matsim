"""Errores de las acciones del plugin, con mensaje accionable en la barra.

Un único traductor de excepciones a mensajes de usuario para los dominios de
conteos/calibración, edición de red y resultados. Las excepciones conocidas de
`matsimkit` se muestran tal cual (ya están redactadas para el usuario); el
resto se registra con su tipo en el log y se resume en la barra.
"""

from qgis.core import Qgis, QgsMessageLog

from .counts_logic import CalibrationWorkError
from .import_logic import MISSING_DEPENDENCY_MSG


def report_action_error(iface, exc, action: str):
    """Mensaje accionable de un fallo de una acción (nunca se traga el detalle)."""
    try:
        from matsimkit.calibration import CalibrationError
        from matsimkit.compress import CompressUnavailable
        from matsimkit.counts import CountsError
    except ImportError:
        text = f"{MISSING_DEPENDENCY_MSG} ({exc})"
    else:
        known = (CompressUnavailable, CountsError, CalibrationError,
                 CalibrationWorkError)
        if isinstance(exc, known):
            text = str(exc)
        else:
            QgsMessageLog.logMessage(
                f"{type(exc).__name__}: {exc}", "QGIS2MATSim", Qgis.Critical)
            text = f"Error inesperado al {action}: {exc}"
    iface.messageBar().pushCritical("QGIS2MATSim", text)
