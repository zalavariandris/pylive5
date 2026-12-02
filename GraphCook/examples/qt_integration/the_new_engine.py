from queue import Queue
from typing import TypedDict

from graphcook.core.changes import ObservableValue
from graphcook.core.graph import Graph, Link, descendants
from graphcook.observable_graph import ObservableGraph


from graphcook.eager_observable_engine import (
    OperatorHandle,
    NodeId,
    _execute_provider, 
    _execute_graph,
    NodeStatus,
    NodeExecutionError,
)
from pydot import Any

from graphcook.core.execution_status import (
    SucceededStatus, FailedStatus, DirtyStatus, RunningStatus
)
from graphcook.eager_observable_engine import OperatorSignature
from pytestqt.qtbot import QWidget

class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


from concurrent.futures import Future
from threading import Thread
class ExecutorWorker(Thread):
    def __init__(self, tasks: Queue) -> None:
        super().__init__()
        self._tasks = tasks

    def run(self) -> None:
        ...

    def close(self) -> None:
        self._tasks.put((Future(), None))
        self.join()

def format_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"

class ExecutionSession:
    def __init__(self)->None:
        # config
        self._script: ObservableValue[str]
        self._graph: ObservableGraph[NodeId, _NodeConfig]|None = ObservableGraph()
        self._current_node: ObservableValue[NodeId | None] = ObservableValue(None)

        # invalidator
        self._script.listen(->set/emit script dirty, ->schedule_execution)
        self._graph.listen(->set/emit downstream nodes dirty, ->schedule_execution)
        self._invalidator.listen(->schedule execution)

        # executor
        self.executor = ExecutorWorker(Queue())
        self.executor.listen(->update statuses)

        # execution state
        self._catalog: dict[OperatorHandle, OperatorSignature] = {}
        self._statuses: dict[NodeId, NodeStatus] = {}

    def subscribe(self, callback: callable) -> None:
        subscribe to config(script, graph) changes.
        subscribe to catalog
        and node status changes
        # or subscribe direclty to the compontent
        ...

    # invalidator
    def _on_script_change(self, new_script: str) -> None:
        # Handle script changes here
        -> invalidate script
        -> request schedule

    def _on_graph_change(self, new_graph: ObservableGraph[NodeId, _NodeConfig]) -> None:
        # Handle graph changes here
        -> invalidate descendant nodes
        -> request schedule

    # scheduler
    def request_schedule(self) -> None:
        if self._closed:
            return
        self._dirty = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_event_loop().create_task(self._run())

    async def _run_execution(self) -> None:
        delay = 0.0
        cooldown = 1/60
        -> wait for delay, to capture rapid edits
        if script is dirty:
            ->await evaluate script
            ->await update catalog
            ->await invalidate nodes using updated operators

        if current_node is dirty:
            ->await evaluate upstream uncached values
            ->await update statuses
        -> wait for cooldown to avoid excessive re-evaluation


if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication
    from qasync import QEventLoop
    import sys
    import asyncio

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    session = ExecutionSession()
    session.start()

    window = QWidget()
    window.show()

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()