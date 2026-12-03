from queue import Queue
import time
from typing import Callable, Iterable, TypedDict, Any

from qtpy.QtWidgets import QListView, QPlainTextEdit, QSplitter, QStatusBar, QVBoxLayout, QVBoxLayout, QWidget
from qtpy.QtCore import QAbstractListModel, QObject, QPointF

from graphcook.core.changes import MappingChanges, ObservableValue, ObservableDict, ValueChange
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


from graphcook.core.execution_status import (
    SucceededStatus, FailedStatus, DirtyStatus, RunningStatus
)
from graphcook.eager_observable_engine import OperatorSignature
from pygraphrt.execution_plan import ExecutionResults




##################
##### ENGINE #####
##################
class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


from concurrent.futures import Future
from threading import Thread, Lock
from myutils.source_diff import ast_functions_diff, FunctionsDiff


# class ExecutorWorker(Thread):
#     def __init__(self, tasks: Queue) -> None:
#         super().__init__()
#         self._tasks = tasks
        
#     # async def execute_script(self, script: str) -> dict[OperatorHandle, OperatorSignature]:
#     #     new_functions = _execute_script(script)
#     #     self._function_cache = new_functions
#     #     return {
#     #         OperatorHandle(name): OperatorSignature.from_func(func, revision=-1)
#     #         for name, func in new_functions.items()
#     #     }

#     # async def execute_graph(self, graph: Graph, nodes: list[NodeId]):
#     #     snapshot: Graph[NodeId, _NodeConfig] = Graph(graph)
#     #     return await _execute_graph(snapshot, nodes)

#     def run(self) -> None:
#         self._function_cache: dict[str, Callable] = {}
        

#     def close(self) -> None:
#         self._tasks.put((Future(), None))
#         self.join()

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

# Install a hook that shows thread crashes
import threading
import traceback
import sys
import os
# threading.excepthook = lambda args: print("THREAD DIED:", args.exc_type.__name__, args.exc_value)
def _die_on_thread_exception(args: threading.ExceptHookArgs) -> None:
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
    sys.stderr.flush()
    os._exit(1)
threading.excepthook = _die_on_thread_exception


class ExecutionSession(Thread):
    def __init__(self)->None:
        super().__init__(daemon=True)
        # config
        self.script: ObservableValue[str] = ObservableValue("")
        self.graph: ObservableGraph[NodeId, _NodeConfig] = ObservableGraph()
        self.current_node: ObservableValue[NodeId | None] = ObservableValue(None)

        self._lock = Lock()

        # invalidator
        self._script_dirty: bool = False
        self._operators_dirty: set[str] = set()
        def mark_script_dirty_and_schedule_execution(change: ValueChange) -> None:
            # mark operators affected by script changes as dirty
            new_script = change.get('new', '')
            old_script = change.get('old', '')
            # diff:FunctionsDiff = ast_functions_diff(old_script, new_script)
            # self._operators_dirty = set(diff.added) | set(diff.changed) | set(diff.removed)
            self.script_status.set(DirtyStatus())
            self._operators_dirty = set(self.operator_catalog.keys()) 
            print(f"Operators marked dirty: {self._operators_dirty}")
            self._script_dirty = True

            # schedule execution for dirty script
            # self._schedule_execution()
            
        self.script.listen(mark_script_dirty_and_schedule_execution)

        # def mark_downstream_node_changes_dirty_and_schedule_execution(change: GraphChange):
        #     # mark downstream nodes dirty
        #     changed_nodes = set()
        #     if node_changes:=change.get('nodes'):
        #         changed_nodes |= set(node_changes.get('added', {}).keys())
        #         changed_nodes |= set(node_changes.get('updated', {}).keys())

        #     if link_changes:=change.get('links'):
        #         changed_nodes |= set([link.target for link in link_changes.get('added', {})])
        #         changed_nodes |= set([link.target for link in link_changes.get('removed', {})])
                
        #     downstream_nodes = set().union(*[
        #         set(descendants(self.graph, node_id)) 
        #         for node_id in changed_nodes
        #     ])

        #     self.statuses.update({node_id: DirtyStatus() for node_id in downstream_nodes})

        #     # schedule execution for dirty nodes
        #     self._schedule_execution()

        # self.graph.listen(lambda change: mark_downstream_node_changes_dirty_and_schedule_execution(change))


        # execution state
        self.script_status: ObservableValue[DirtyStatus] = ObservableValue(DirtyStatus())
        self.operator_catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self.statuses: ObservableDict[NodeId, NodeStatus] = ObservableDict()

    def run(self)->None:
        delay = 0.0
        cooldown = 1/60
        functions: dict[OperatorHandle, OperatorSignature] = {}

        print("Starting engine run loop")

        while True:
            time.sleep(delay)
            # print("Engine loop iteration...")

            # EXECUTE OPERATORS
            if self._script_dirty:
                updated_operators: set[OperatorHandle] = set()
                removed_operators: set[OperatorHandle] = set()
                begin = time.perf_counter()
                try:
                    new_functions: dict[str, Callable] = _execute_script(self.script.get())
                except BaseException as e:
                    print(f"Error executing script: {e}")
                    new_operators = {}
                    self._script_dirty = False
                    self.script_status.set(FailedStatus(reason=e))
                    
                else:
                    new_operators = {
                        OperatorHandle(name): OperatorSignature.from_func(func, revision=-1)
                        for name, func in new_functions.items()
                    }
                    self._script_dirty = False

                    # find diff operators
                    with self._lock:
                        new_operator_keys = set(new_operators.keys()) - set(self.operator_catalog.keys())
                        removed_operators = set(self.operator_catalog.keys()) - set(new_operators.keys())
                        updated_operators = set(new_operators.keys()) & set(self._operators_dirty)

                        for new_op in new_operators:
                            self.operator_catalog[new_op] = new_operators[new_op]

                        for removed_op in removed_operators:
                            del self.operator_catalog[removed_op]

                        for updated_op in updated_operators:
                            self.operator_catalog[updated_op] = new_operators[updated_op]

                        self.script_status.set(SucceededStatus(value=None, duration_seconds=time.perf_counter() - begin))

                # find nodes using the updated or removed operators
                # .... note: consider using an operator_index_mapping to quickly find affected nodes for each operator
                with self._lock:
                    affected_nodes = set()
                    for node_id in self.graph.nodes():
                        node_attributes = self.graph.attributes(node_id)
                        if node_attributes['__operator__'] in updated_operators:
                            affected_nodes.add(node_id)
                        if node_attributes['__operator__'] in removed_operators:
                            affected_nodes.add(node_id)

                    # invalidate the nodes
                    for node_id in affected_nodes:
                        self.statuses[node_id] = DirtyStatus()

            # EXECUTE GRAPH
            current_node = self.current_node.get()
            is_current_node_dirty =  current_node is not None and self.statuses.get(current_node) == DirtyStatus()
            if is_current_node_dirty:
                # new_statuses = ->await evaluate upstream un-cached values
                with self._lock:
                    snapshot:Graph[NodeId, _NodeConfig] = Graph(self.graph)
                results:ExecutionResults = _execute_graph(snapshot, self.current_node.get())

                new_statuses = {}
                for node_id, result in results.outputs:
                    new_statuses[node_id] = SucceededStatus(value=result)

                for node_id, failure in results.failures:
                    new_statuses[node_id] = FailedStatus(reason=failure)
                
                # ->await update statuses
                with self._lock:
                    self.statuses.update(new_statuses)
            
            time.sleep(cooldown) # -> wait for cooldown to avoid excessive re-evaluation


from qtpy.QtCore import Qt, QAbstractListModel, QModelIndex, Signal
from qtpy.QtWidgets import QWidget, QVBoxLayout, QPlainTextEdit, QStatusBar, QSplitter, QListView

class OperatorCatalogModel(QAbstractListModel):
    _catalog_changed = Signal()
    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session

        self._catalog_changed.connect(self._reset)
        session.operator_catalog.listen(lambda event: self._catalog_changed.emit())

        self._operator_indexes: list[OperatorHandle] = [handle for handle in session.operator_catalog]

    def _reset(self) -> None:
        self.beginResetModel()
        self._operator_indexes = list(self._session.operator_catalog)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return len(self._operator_indexes)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._operator_indexes)):
            return None
        if role == Qt.DisplayRole:
            handle = self._operator_indexes[index.row()]
            return str(handle.name)
        return None
    
###############
##### GUI #####
###############
from QtScriptEditorAdvanced import ScriptEditAdvanced
from qtpy.QtWidgets import QSizePolicy

class ScriptView(QWidget):
    _status_changed = Signal(object)
    _script_changed = Signal(str)
    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session
        self._session.script.listen(lambda event: self._script_changed.emit(event['new']))
        self._script_changed.connect(self.on_script_changed)

        self._editor_widget = ScriptEditAdvanced(parent=self)
        self._editor_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._editor_widget.setPlainText(self._session.script.get())
        self._editor_widget.textChanged.connect(self.on_editor_text_changed)

        self._session.script_status.listen(lambda event: self._status_changed.emit(event['new']))
        self._status_changed.connect(self.on_script_status_changed)
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter()
        splitter.addWidget(self._editor_widget)
        
        self._cataloge_model = OperatorCatalogModel(session=session)
        self._operator_list_view = QListView()
        self._operator_list_view.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self._operator_list_view.setSizeAdjustPolicy(QListView.SizeAdjustPolicy.AdjustToContents)
        self._operator_list_view.setModel(self._cataloge_model)
        splitter.addWidget(self._operator_list_view)
        splitter.setStretchFactor(0, 1)   # editor takes the extra space
        splitter.setStretchFactor(1, 0)   # list stays at its preferred size
        
        main_layout.addWidget(splitter)
        self.setLayout(main_layout)
        self.statusbar = QStatusBar(parent=self)
        self.statusbar.setSizeGripEnabled(False)
        self.statusbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        main_layout.addWidget(self.statusbar)

    def on_script_status_changed(self, new_status):
        print(new_status)
        match new_status:
            case SucceededStatus() as success:
                self.statusbar.setStyleSheet("")
                self.statusbar.showMessage(f"Script compiled in {success.duration_seconds}s")
            case FailedStatus() as failure:
                self.statusbar.setStyleSheet(
                    "QStatusBar { color: red; }"
                )
                self.statusbar.showMessage(f"{failure.reason}")


    def on_editor_text_changed(self):
        if self._session.script.get() == self._editor_widget.toPlainText():
            return
        self._session.script.set(self._editor_widget.toPlainText())

    def on_script_changed(self, new_script):
        if self._editor_widget.toPlainText() == new_script:
            return
        self._editor_widget.blockSignals(True)
        self._editor_widget.setPlainText(new_script)
        self._editor_widget.blockSignals(False)

from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)

from unique_names_generator import get_random_name
class SessionGraphModel(AbstractDAGModel):
    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        self._config_graph = self._session.graph

    # READ
    def nodes(self) -> Iterable[NodeName]:
        return tuple(self._session.graph.nodes())

    def nodeColumnCount(self, node: NodeName) -> int:
        return 2

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match column:
            case 0:
                return str(node_name)
            case 1:
                return "Some other data"
            case _:
                return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        return ['in1']

    def inletData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return f"Inlet {inlet}"
            case _:
                return None

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ['out']

    def outletData(self, node: NodeName, outlet: OutletName, role:int) -> Any:
        return None

    def inLinks(self, target_node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        return []

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        return []

    def links(self) -> Iterable[DirectionalLinkId]:
        return []

    # CREATE
    def addNode(self, handle: OperatorHandle) -> NodeName:
        node_id = NodeId(get_random_name())
        while node_id in self._config_graph.nodes():
            node_id = NodeId(get_random_name())
            
        node = self._mapFromSource(node_id)

        self._beginAddNodes([node])
        self._config_graph.add_node(
            node_id, _NodeConfig(__operator__=handle, kwargs={})
        )
        self._endAddNodes()
        return node
    
from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer
from myqtx.selection_dialog_view import SelectionDialog

class EngineView(QWidget):
    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        
        main_layout = QVBoxLayout(self)
        # main_layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(main_layout)

        splitter = QSplitter(Qt.Horizontal)
        self._script_view = ScriptView(session=session)
        splitter.addWidget(self._script_view)

        self._graphmodel = SessionGraphModel(session=session)
        self._graphview = GraphViewWithInspector()
        self._graphview.setModel(self._graphmodel)
        self._graphview.nodeRequested.connect(self.open_new_node_dialog)
        splitter.addWidget(self._graphview)
        main_layout.addWidget(splitter)

        splitter.setSizes([200, 200])
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 2)

    def open_new_node_dialog(self, scene_pos: QPointF, source: object) -> None:
        session = self._session
        if session is None:
            return
        operators_model = self._script_view._cataloge_model
        dialog = SelectionDialog(operators_model, self)
        try:
            if (
                dialog.exec() == SelectionDialog.DialogCode.Accepted
                and self._session is session
            ):
                selected_index = dialog.selected_index()
                operator_name = selected_index.data(Qt.ItemDataRole.EditRole)
                operator_handle = OperatorHandle(operator_name)
                new_node = self._graphmodel.addNode(operator_handle)
                self._graphview.setNodePosition(new_node, scene_pos)
        finally:
            dialog.deleteLater()
        

if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication, QWidget
    from qasync import QEventLoop
    import sys
    import asyncio

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    session = ExecutionSession()
    session.start()

    window = EngineView(session=session)
    window.show()

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()