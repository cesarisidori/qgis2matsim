"""Enums Qt compartidos entre PyQt5 (QGIS 3.x) y PyQt6 (QGIS 4.x).

PyQt6 expone los enums de Qt únicamente en su forma *scoped*
(``QProcess.ProcessState.NotRunning``, ``Qt.AlignmentFlag.AlignRight``),
mientras que PyQt5 acepta además la forma corta (``QProcess.NotRunning``,
``Qt.AlignRight``). Este módulo es el ÚNICO punto del plugin que resuelve
ambas formas: el resto del código importa las constantes de aquí, de modo que
no hay ``try``/``except`` de enums repartidos por los módulos.

Los enums propios de QGIS (``QgsTask.CanCancel``, ``QgsWkbTypes.LineString``,
``Qgis.Warning``, ``QgsFileWidget.StorageMode``…) siguen expuestos en su forma
plana también en QGIS 4.0 (verificado empíricamente), así que no pasan por
este módulo.

`as_int()` cubre otra diferencia de PyQt6: sus enums de ``QProcess`` son
``enum.Enum`` estrictos y ``int(QProcess.ExitStatus.NormalExit)`` lanza
``TypeError``, mientras que en PyQt5 ya son enteros. Las señales
``finished(int, QProcess.ExitStatus)`` entregan el enum, así que hay que
normalizarlo antes de pasarlo a la lógica pura (``toolchain_logic``), que
trabaja con ``int``.
"""

from qgis.core import Qgis
from qgis.PyQt.QtCore import QProcess, Qt
from qgis.PyQt.QtWidgets import QDialog, QFrame, QMessageBox


def _enum(owner, group, name):
    """Resuelve ``owner.<group>.<name>`` o, en PyQt5 antiguo, ``owner.<name>``."""
    try:
        return getattr(getattr(owner, group), name)
    except AttributeError:  # PyQt5 sin enums anidados
        return getattr(owner, name)


def as_int(value):
    """Valor entero de un enum Qt (``.value`` en PyQt6, ``int`` en PyQt5)."""
    return int(getattr(value, "value", value))


# -- QProcess ---------------------------------------------------------------
MERGED_CHANNELS = _enum(QProcess, "ProcessChannelMode", "MergedChannels")
NOT_RUNNING = _enum(QProcess, "ProcessState", "NotRunning")
RUNNING = _enum(QProcess, "ProcessState", "Running")
NORMAL_EXIT = _enum(QProcess, "ExitStatus", "NormalExit")
CRASH_EXIT = _enum(QProcess, "ExitStatus", "CrashExit")
FAILED_TO_START = _enum(QProcess, "ProcessError", "FailedToStart")

# -- QDialog ----------------------------------------------------------------
ACCEPTED = _enum(QDialog, "DialogCode", "Accepted")
REJECTED = _enum(QDialog, "DialogCode", "Rejected")

# -- Qgis (enums propios de QGIS; el skill verifica que sigan planos en 4.0,
#    pero la resolución va por _enum para no duplicar la regla) --------------
GEOMETRY_POLYGON = _enum(Qgis, "GeometryType", "Polygon")

# -- Qt ---------------------------------------------------------------------
ALIGN_RIGHT = _enum(Qt, "AlignmentFlag", "AlignRight")
ALIGN_VCENTER = _enum(Qt, "AlignmentFlag", "AlignVCenter")

# -- QFrame -----------------------------------------------------------------
#: `QFrame.Shape.NoFrame` (PyQt6 exige la forma scoped).
FRAME_NOFRAME = _enum(QFrame, "Shape", "NoFrame")

# -- QMessageBox -------------------------------------------------------------
def _standard_icon(kind):
    """Enum/valor de `QMessageBox.Icon` como plano (PyQt5) o scoped (PyQt6)."""
    holder = getattr(QMessageBox, "Icon", None)
    return getattr(holder, kind) if holder is not None else getattr(
        QMessageBox, kind)


def _standard_button(name):
    """Botón de `QMessageBox` como enum plano (PyQt5) o scoped (PyQt6)."""
    holder = getattr(QMessageBox, "StandardButton", None)
    return getattr(holder, name) if holder is not None else getattr(
        QMessageBox, name)


#: Alias públicos de los helpers (misma fuente única Qt5/Qt6).
standard_icon = _standard_icon
standard_button = _standard_button


# -- Tamaño de diálogos ------------------------------------------------------
#: Altura máxima común de los diálogos con contenido desplazable (OSM y
#: asistente de herramientas). En laptops de 768–800 px el formulario completo
#: no cabe: con este tope el contenido se desplaza en un `QScrollArea` y los
#: botones de acción quedan anclados abajo, siempre visibles. No limita el
#: ancho: la ventana sigue redimensionable en ambos ejes hasta este máximo.
MAX_DIALOG_HEIGHT = 600
