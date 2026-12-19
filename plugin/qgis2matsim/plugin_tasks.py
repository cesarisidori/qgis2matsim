"""Infraestructura de tareas en segundo plano del plugin.

`_CallbackTask` ejecuta una función pura en un worker y sus callbacks
(`done`/`fail`) en el hilo GUI. `TaskHost` la expone como `_submit_task` y
`_run_background` a las clases de acción; `MatsimPlugin` hereda de `TaskHost`,
así que los slots conservan los mismos métodos que antes. Los callbacks pueden
tocar Qt y registrar capas; el worker SOLO hace I/O y cálculo con datos planos
(nunca capas `QgsVectorLayer`: no son thread-safe).
"""

import inspect
from qgis.core import (Qgis, QgsApplication, QgsMessageLog, QgsTask)

#: Tareas vivas de calibración/resultados. Un `QgsTask` destruido en vuelo cae
#: QGIS: se retiene hasta `taskCompleted`/`taskTerminated` y luego se borra.
_ACTIVE_TASKS: set = set()


class _CallbackTask(QgsTask):
    """`QgsTask` de una función pura con callbacks en el hilo GUI.

    ``work()`` corre en el worker: solo I/O y cálculo, sin ``iface``,
    ``QgsProject`` ni creación de capas. ``done(result)`` y ``fail(error)``
    corren en ``finished()`` (hilo GUI) y son los únicos que pueden tocar Qt o
    registrar capas en el proyecto.

    Si ``work`` acepta un argumento (``work(task)``), recibe ESTA tarea
    para poder reportar progreso (``task.setProgress``) y consultar la
    cancelación (``task.isCanceled()``) desde el worker; un ``work()``
    sin argumentos sigue siendo válido (compatibilidad con los llamantes
    históricos).
    """

    def __init__(self, description, work, done, fail):
        super().__init__(description, QgsTask.CanCancel)
        self._work = work
        self._done = done
        self._fail = fail
        self.result = None
        self.error = None

    def run(self):  # contrato `QgsTask`: nunca propagar excepciones
        try:
            try:
                arity = len(inspect.signature(self._work).parameters)
            except (TypeError, ValueError):
                arity = 0
            self.result = self._work(self) if arity else self._work()
            return True
        except Exception as exc:  # noqa: BLE001 - se reporta en finished()
            self.error = exc
            return False

    def detach(self):
        """Desengancha los callbacks ``done``/``fail`` de una tarea en vuelo.

        La tarea sigue corriendo en el worker (no se mata el hilo) pero al
        terminar `finished()` no invoca ningún callback: así un diálogo puede
        cerrarse/liberarse con `deleteLater()` sin que su C++ ya borrado sea
        tocado. Idempotente y pensada para llamarse solo desde el hilo GUI.
        """
        self._done = None
        self._fail = None

    def finished(self, result):
        try:
            if self._done is None and self._fail is None:
                return  # detached: la tarea termina en silencio
            if result and self.error is None:
                if self._done is not None:
                    self._done(self.result)
            elif self._fail is not None:
                self._fail(self.error)
        except Exception as exc:  # noqa: BLE001 - un callback roto no tumba QGIS
            QgsMessageLog.logMessage(
                f"Error en la tarea '{self.description()}': {exc}",
                "QGIS2MATSim", Qgis.Critical)
        finally:
            self._work = self._done = self._fail = None
            # deleteLate SOLO desde finished(): corre en el hilo GUI
            # DESPUÉS de que run() volvió, así el worker nunca manipula
            # un objeto C++ ya encolado para borrar (hallazgo del
            # Revisor: el deleteLater por taskTerminated podía correr
            # mientras run() seguía en el stack). Si una terminación
            # externa no llega a finished(), la tarea queda retenida
            # (leak) en vez de tirar QGIS.
            self.deleteLater()


class TaskHost:
    """Mixin con la infra mínima de tareas del plugin (sin estado propio)."""

    def _submit_task(self, task):
        """Arranca una tarea (punto único; los tests headless lo ejecutan inline)."""
        _ACTIVE_TASKS.add(task)
        task.taskCompleted.connect(lambda t=task: _ACTIVE_TASKS.discard(t))
        task.taskTerminated.connect(lambda t=task: _ACTIVE_TASKS.discard(t))
        # El deleteLater NO se conecta a taskTerminated: puede dispararse
        # mientras run() sigue en el stack del worker y destruir un
        # QgsTask en uso. `_CallbackTask.finished` lo hace al final.
        task.taskCompleted.connect(task.deleteLater)
        QgsApplication.taskManager().addTask(task)

    def _run_background(self, description, work, done, fail):
        """Ejecuta ``work`` en un worker y ``done``/``fail`` en el hilo GUI.

        ``work`` puede declararse ``work()`` o ``work(task)`` (recibe la
        tarea para ``setProgress``/``isCanceled`` desde el worker).
        Un fallo dentro de ``done`` (creación de capas, join, persistencia) se
        canaliza a ``fail``: mismo contrato que el antiguo try/except de los
        slots, que nunca propagaba desde un callback Qt.
        """
        def guarded(result):
            try:
                done(result)
            except Exception as exc:  # noqa: BLE001 - se reporta como fail
                fail(exc)

        self._submit_task(_CallbackTask(description, work, guarded, fail))
