from queue import Queue
from typing import Callable, TypedDict

from graphcook.core.changes import ObservableValue, ObservableDict, ValueChange
from graphcook.core.graph import Graph, Link, descendants
from graphcook.observable_graph import ObservableGraph, GraphChange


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


##################
##### ENGINE #####
##################
class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


from concurrent.futures import Future
from threading import Thread
class ExecutorWorker(Thread):
    def __init__(self, tasks: Queue) -> None:
        super().__init__()
        self._tasks = tasks
        self._function_cache: dict[str, Callable] = {}

    def run(self) -> None:
        ...

    async def execute_script(self, script: str) -> dict[OperatorHandle, OperatorSignature]:
        new_functions = _execute_script(script)
        self._function_cache = new_functions
        return {
            OperatorHandle(name): OperatorSignature.from_func(func, revision=-1)
            for name, func in new_functions.items()
        }

    async def execute_graph(self, graph: Graph, nodes: list[NodeId]):
        ...

    def close(self) -> None:
        self._tasks.put((Future(), None))
        self.join()

def format_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"

def _execute_script(script: str) -> dict[str, Callable]:
    namespace:dict[str, Any] = {}
    exec(script, namespace)
    new_functions = {
        k: v 
        for k, v in namespace.items()
        if callable(v)
    }
    return new_functions

from myutils.source_diff import ast_functions_diff, FunctionsDiff


class ExecutionSession:
    def __init__(self)->None:
        # config
        self.script: ObservableValue[str]
        self.graph: ObservableGraph[NodeId, _NodeConfig] = ObservableGraph()
        self.current_node: ObservableValue[NodeId | None] = ObservableValue(None)

        # invalidator
        
        self._operators_dirty: set[str] = set()
        def mark_script_dirty_and_schedule_execution(change: ValueChange) -> None:
            # mark operators affected by script changes as dirty
            new_script = change.get('new', '')
            old_script = change.get('old', '')
            diff:FunctionsDiff = ast_functions_diff(old_script, new_script)
            self._operators_dirty |= set(diff.added) | set(diff.changed) | set(diff.removed)

            # schedule execution for dirty script
            self.schedule_execution()
            
        self.script.listen(mark_script_dirty_and_schedule_execution)

        def mark_downstream_node_changes_dirty_and_schedule_execution(change: GraphChange):
            # mark downstream nodes dirty
            changed_nodes = set()
            if node_changes:=change.get('nodes'):
                changed_nodes |= set(node_changes.get('added', {}).keys())
                changed_nodes |= set(node_changes.get('updated', {}).keys())

            if link_changes:=change.get('links'):
                changed_nodes |= set([link.target for link in link_changes.get('added', {})])
                changed_nodes |= set([link.target for link in link_changes.get('removed', {})])
                
            downstream_nodes = set().union(*[
                set(descendants(self.graph, node_id)) 
                for node_id in changed_nodes
            ])

            self.statuses.update({node_id: DirtyStatus() for node_id in downstream_nodes})

            # schedule execution for dirty nodes
            self.schedule_execution()

        self.graph.listen(lambda change: mark_downstream_node_changes_dirty_and_schedule_execution(change))

        # executor
        self.worker = ExecutorWorker(Queue())

        # execution state
        self.catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self.statuses: ObservableDict[NodeId, NodeStatus] = ObservableDict()

    # scheduler
    def schedule_execution(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_event_loop().create_task(self._run_execution())

    async def _run_execution(self) -> None:
        delay = 0.0
        cooldown = 1/60
        await asyncio.sleep(delay) # -> wait for delay, to capture rapid edits

        # EXECUTE OPERATORS
        if len(self._operators_dirty):
            new_functions: dict[str, Callable] = await self.worker.execute_script(self.script.get())

            ->await update catalog
            ->await invalidate nodes using updated operators
            # ...note:  instead of just continue, consider to schedule execution for downstream nodes directly.
            #           for this design we would need to set dependencies for each task?

        # EXECUTE GRAPH
        current_node = self.current_node.get()
        is_current_node_dirty =  current_node is not None and self.statuses.get(current_node) == DirtyStatus()
        if is_current_node_dirty:
            new_statuses = ->await evaluate upstream un-cached values
            ->await update statuses
        
        await asyncio.sleep(cooldown) # -> wait for cooldown to avoid excessive re-evaluation


###############
##### GUI #####
###############
...

if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication, QWidget
    from qasync import QEventLoop
    import sys
    import asyncio

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    session = ExecutionSession()

    session.subscribe(lambda event: print(f"Session updated {event}"))

    window = QWidget()
    window.show()

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()