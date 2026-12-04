from queue import Queue
import time
from typing import Callable, Iterable, TypedDict, Any, cast

from qtpy.QtWidgets import QListView, QPlainTextEdit, QSplitter, QStatusBar, QVBoxLayout, QVBoxLayout, QWidget, QWidgetAction
from qtpy.QtCore import QAbstractListModel, QObject, QPointF, QSettings, QSize

from graphcook.core.changes import MappingChanges, ObservableValue, ObservableDict, ValueChange
from graphcook.core.graph import Graph, Link, descendants
from graphcook.observable_graph import ObservableGraph, GraphChange


from graphcook.eager_observable_engine import (
    OperatorHandle,
    NodeId,
    _execute_provider, 
    _execute_graph,
    ExecutionResult,
    NodeStatus,
    NodeExecutionError,
)


from graphcook.core.execution_status import (
    SucceededStatus, FailedStatus, DirtyStatus, RunningStatus
)
from graphcook.eager_observable_engine import OperatorSignature



##################
##### ENGINE #####
##################
class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


from concurrent.futures import Future
from threading import Event, Thread, Lock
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

def serialize_graph(graph: Graph[NodeId, _NodeConfig]) -> dict[str, Any]:
    serialized: dict[str, Any] = {
        "nodes": {},
        "links": []
    }
    for node_id in graph.nodes():
        config = graph.attributes(node_id)
        serialized["nodes"][node_id.id] = {
            "__operator__": config["__operator__"].name,
            "kwargs": dict(config["kwargs"])
        }
    for link in graph.links():
        serialized["links"].append({
            "source": link.source.id,
            "target": link.target.id,
            "inlet": link.inlet
        })
    return serialized


def deserialize_graph(serialized: dict[str, Any]) -> Graph[NodeId, _NodeConfig]:
    if not isinstance(serialized, dict):
        raise ValueError("Graph must contain nodes and links")
    nodes, links = serialized["nodes"], serialized["links"]
    if not isinstance(nodes, dict) or not isinstance(links, list):
        raise ValueError("Graph nodes must be an object and links must be a list")
    graph = Graph[NodeId, _NodeConfig]()
    for node_id, config in nodes.items():
        if (
            not isinstance(node_id, str)
            or not isinstance(config, dict)
            or not isinstance(config.get("__operator__"), str)
            or not isinstance(config.get("kwargs"), dict)
        ):
            raise ValueError("Each node needs a string ID, operator name, and kwargs object")
        graph.add_node(NodeId(node_id), _NodeConfig(
            __operator__=OperatorHandle(config["__operator__"]),
            kwargs=dict(config["kwargs"])
        ))
    for link in links:
        if not isinstance(link, dict) or not all(
            isinstance(link.get(key), str) for key in ("source", "target", "inlet")
        ):
            raise ValueError("Each link needs source, target, and inlet strings")
        graph.add_link(
            NodeId(link["source"]), NodeId(link["target"]), link["inlet"]
        )
    return graph

from graphcook.core.cache import MemoryCache
class ExecutionSession(Thread):
    def __init__(self, script: str="", graph:Graph[NodeId, _NodeConfig]=Graph())->None:
        super().__init__(daemon=True)
        self._stop_event = Event()
        # config
        self.script: ObservableValue[str] = ObservableValue(script)
        self.graph: ObservableGraph[NodeId, _NodeConfig] = ObservableGraph(graph)
        self.current_node: ObservableValue[NodeId | None] = ObservableValue(None)

        self._lock = Lock()

        # invalidator
        self._script_dirty: bool = True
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

        def mark_downstream_node_changes_dirty_and_schedule_execution(change: GraphChange):
            # mark downstream nodes dirty
            changed_nodes = set()
            if node_changes:=change.get('nodes'):
                changed_nodes |= set(node_changes.get('added', {}).keys())
                changed_nodes |= set(node_changes.get('updated', {}).keys())

            print("changed links: ", change.get('links', {}))
            if link_changes:=change.get('links'):
                changed_nodes |= set([link.target for link in link_changes.get('added', {})])
                changed_nodes |= set([link.target for link in link_changes.get('removed', {})])
                
            self._invalidate_nodes(*changed_nodes)

            # schedule execution for dirty nodes
            # self._schedule_execution()

        self.graph.listen(lambda change: mark_downstream_node_changes_dirty_and_schedule_execution(change))

        # self.current_node.listen(lambda change: -> if current_node is _dirty, trigger execution)
        # execution state
        self.script_status: ObservableValue[NodeStatus] = ObservableValue(DirtyStatus())
        self.operator_catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self.statuses: ObservableDict[NodeId, NodeStatus] = ObservableDict()
        self.node_cache = MemoryCache()

    def _invalidate_nodes(self, *nodes: NodeId):
        # invalidate nodes and their descendants.
        # set status to diry, and clear the nodecache
        downstream_nodes:set[NodeId] = set().union(
            set(nodes), 
            *[
                set(descendants(self.graph, nid)) 
                for nid in nodes
            ]
        )
        self.statuses.update({nid: DirtyStatus() for nid in downstream_nodes})
        for nid in downstream_nodes:
            self.node_cache.remove(nid)

    def run(self)->None:
        delay = 0.0
        cooldown = 1/60
        operators_cache: dict[OperatorHandle, Callable] = {}


        print("Starting engine run loop")

        while not self._stop_event.wait(delay): # 
            # print("Engine loop iteration...")

            # EXECUTE OPERATORS
            if self._script_dirty: # TODO: consider using a threading.Event instead of repedatly checking the flag
                
                print("Executing script...")
                updated_operators: set[OperatorHandle] = set()
                removed_operators: set[OperatorHandle] = set()
                begin = time.perf_counter()
                try:
                    new_functions: dict[str, Callable] = _execute_script(self.script.get())
                    
                except BaseException as e:
                    print(f"Error executing script: {e}")
                    new_signatures = {}
                    self._script_dirty = False
                    self.script_status.set(FailedStatus(reason=e))
                    
                else:
                    operators_cache = {
                        OperatorHandle(name): func 
                        for name, func in new_functions.items()
                    }
                    new_signatures = {
                        OperatorHandle(name): OperatorSignature.from_func(func, revision=-1)
                        for name, func in new_functions.items()
                    }
                    self._script_dirty = False

                    # find diff operators
                    with self._lock:
                        new_operator_keys = set(new_signatures.keys()) - set(self.operator_catalog.keys())
                        removed_operators = set(self.operator_catalog.keys()) - set(new_signatures.keys())
                        updated_operators = set(new_signatures.keys()) & set(self._operators_dirty)

                        for new_op in new_signatures:
                            self.operator_catalog[new_op] = new_signatures[new_op]

                        for removed_op in removed_operators:
                            del self.operator_catalog[removed_op]

                        for updated_op in updated_operators:
                            self.operator_catalog[updated_op] = new_signatures[updated_op]

                        self.script_status.set(SucceededStatus(value=None, duration_seconds=time.perf_counter() - begin))

                # find nodes using the updated or removed operators
                # .... note: consider using an operator_index_mapping to quickly find affected nodes for each operator
                with self._lock:
                    nodes_with_changed_operators = set()
                    for node_id in self.graph.nodes():
                        node_attributes = self.graph.attributes(node_id)
                        if node_attributes['__operator__'] in updated_operators:
                            nodes_with_changed_operators.add(node_id)
                        if node_attributes['__operator__'] in removed_operators:
                            nodes_with_changed_operators.add(node_id)

                    # include descendants as well
                    for node_id in list(nodes_with_changed_operators):
                        nodes_with_changed_operators.update(descendants(self.graph, node_id))

                    # invalidate the nodes
                    self._invalidate_nodes(*nodes_with_changed_operators)
                    # self.statuses.update({node_id: DirtyStatus() for node_id in nodes_with_changed_operators})
                    # for node_id in nodes_with_changed_operators:
                    #     self.node_cache.remove(node_id)
                    

            # EXECUTE GRAPH
            current_node = self.current_node.get()

            is_current_node_dirty =  current_node is not None and self.statuses.get(current_node, DirtyStatus()) == DirtyStatus()
            if current_node and is_current_node_dirty:
                print("Execute current node:", current_node)
                # new_statuses = ->await evaluate upstream un-cached values
                with self._lock:
                    snapshot:Graph[NodeId, _NodeConfig] = Graph(self.graph)

                new_statuses: dict[NodeId, NodeStatus] = {}

                def record_status(node: NodeId, status: NodeStatus) -> None:
                    new_statuses[node] = status

                try:
                    results = _execute_graph(
                        snapshot,
                        operators_cache,
                        cache=self.node_cache,
                        callback=record_status,
                        nodes=[current_node],
                    )
                except NodeExecutionError:
                    # The callback already recorded FailedStatus.
                    pass

                # ->await update statuses
                with self._lock:
                    self.statuses.update(new_statuses)

            # -> wait for cooldown to avoid excessive re-evaluation
            if self._stop_event.wait(cooldown): 
                break 

    def stop(self) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join()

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

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._operator_indexes)):
            return None
        
        match role:
            case Qt.ItemDataRole.DisplayRole:
                handle = self._operator_indexes[index.row()]
                return str(handle.name)
            case Qt.ItemDataRole.EditRole:
                handle = self._operator_indexes[index.row()]
                return handle.name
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
    node_status_changed = Signal(object)
    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        self._config_graph = self._session.graph
        self._session.statuses.listen(lambda change: self.node_status_changed.emit(change))
        self.node_status_changed.connect(self._on_node_statuses_changed)

    # Adapter
    def _mapFromSource(self, node_id: NodeId) -> NodeName:
        return str(node_id.id)

    def _mapToSource(self, node_name: NodeName) -> NodeId:
        return NodeId(str(node_name))

    def _mapLinkToSource(self, link: Link[NodeId]) -> DirectionalLinkId:
        return (
            self._mapFromSource(link.source),
            "out",
            self._mapFromSource(link.target),
            link.inlet,
        )

    def _on_node_statuses_changed(self, change: MappingChanges):
        nodes_needs_update:set[NodeId] = set()
        for node_id in change.get("added", {}):
            nodes_needs_update.add(node_id)

        for node_id in change.get("removed", {}):
            nodes_needs_update.add(node_id)

        for node_id in change.get("updated", {}):
            nodes_needs_update.add(node_id)
        print("Nodes needs update:", nodes_needs_update)
        self.nodesDataChanged.emit(
            [self._mapFromSource(node_id) for node_id in nodes_needs_update], 
            [1], 
            []
        )

    # READ
    def nodes(self) -> Iterable[NodeName]:
        return tuple(self._mapFromSource(node_id) for node_id in self._session.graph.nodes())

    def nodeColumnCount(self, node: NodeName) -> int:
        return 2

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        node_data:_NodeConfig = self._config_graph.attributes(node_id)
                        handle = node_data['__operator__']
                        if handle is None:
                            return "<No Op>"
                        return handle.name
            case 1:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.statuses.get(node_id)
                        match status:
                            case SucceededStatus() as success:
                                return f"{success.duration_seconds}s"
                            case RunningStatus() as running:
                                return f"..."
                            case FailedStatus() as failure:
                                return f"{failure.reason}"
                            case None:
                                return "<No Status>"
                    
                    case Qt.ItemDataRole.EditRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.statuses.get(node_id)
                        return status
            case _:
                return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        node_id = self._mapToSource(node)
        input_inlets = self._config_graph.attributes(node_id)["kwargs"]
        linked_inlets = [link.inlet for link in self._config_graph.in_links(node_id)]

        signatures: dict[OperatorHandle, OperatorSignature] = self._session.operator_catalog
        node_data:_NodeConfig = self._config_graph.attributes(node_id)
        handle = node_data['__operator__']
        if handle:
            signature = signatures.get(handle)
            declared_inlets = signature.inlets if signature is not None else {}
        else:
            declared_inlets = {}
        yield from dict.fromkeys((*declared_inlets, *input_inlets, *linked_inlets))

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
        for link in self._config_graph.in_links(self._mapToSource(target_node)):
            if link.inlet == inlet:
                yield self._mapLinkToSource(link)

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        if outlet != "out":
            return
        for link in self._config_graph.out_links(self._mapToSource(source_node)):
            yield self._mapLinkToSource(link)

    def links(self) -> Iterable[DirectionalLinkId]:
        for link in self._config_graph.links():
            yield self._mapLinkToSource(link)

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

    def addLink(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        source_id = self._mapToSource(source)
        target_id = self._mapToSource(target)
        self._beginAddLinks([(source, outlet, target, inlet)])
        self._config_graph.add_link(source_id, target_id, str(inlet))
        self._endAddLinks()

    # DELETE
    def removeNodes(self, nodes: Iterable[NodeName]) -> bool:
        nodes = tuple(dict.fromkeys(nodes))
        if not nodes:
            return True
        node_ids = tuple(self._mapToSource(node) for node in nodes)
        existing_nodes = set(self._config_graph.nodes())
        for node_id in node_ids:
            if node_id not in existing_nodes:
                raise KeyError(node_id)

        removed_nodes = set(nodes)
        self.removeLinks(
            link for link in self.links()
            if link[0] in removed_nodes or link[2] in removed_nodes
        )

        self._beginRemoveNodes(nodes)
        for node_id in node_ids:
            self._config_graph.remove_node(node_id)
        self._endRemoveNodes()
        return True

    def removeLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        links = tuple(dict.fromkeys(links))
        if not links:
            return True
        previous_inlets = {dst: tuple(self.inlets(dst)) for _, _, dst, _ in links}

        self._beginRemoveLinks(links)
        for src, outlet, dst, inlet in links:
            self._config_graph.remove_link(
                self._mapToSource(src), self._mapToSource(dst), cast(str, inlet)
            )
        self._endRemoveLinks()
        for node, inlets in previous_inlets.items():
            if tuple(self.inlets(node)) != inlets:
                self.inletsReset.emit(node)
        return True

from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer
from myqtx.selection_dialog_view import SelectionDialog
from qtpy.QtGui import QAction
from qdageditor5.views.node_data_viewer import NodeDataViewerDelegate
from myqtx.widgets import DisplayWidget
class EagerNodeDataDelegate(NodeDataViewerDelegate):
    """Creates, fills and destroys the editor that displays a node's data."""

    def createEditor(
        self, parent: QWidget | None, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> DisplayWidget:
        return DisplayWidget(parent)

    def setEditorData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        status = model.nodeData(node, column, Qt.ItemDataRole.EditRole)
        match status:
            case SucceededStatus() as success:
                editor.display(success.value)
            case FailedStatus() as failed:
                editor.display(failed.reason)
            case _:
                editor.display(f"{status!r}")

    def setModelData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        pass

    def destroyEditor(self, editor: QWidget) -> None:
        editor.setParent(None)  # leave the layout at once, deleteLater is deferred
        editor.deleteLater()

class EngineView(QWidget):
    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        
        main_layout = QVBoxLayout(self)
        margins = main_layout.contentsMargins()
        margins.setTop(0)
        main_layout.setContentsMargins(margins)
        self.setLayout(main_layout)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(splitter)

        self._script_view = ScriptView(session=session)
    
        splitter.addWidget(self._script_view)

        self._graphmodel:SessionGraphModel = SessionGraphModel(session=session)
        self._selection = GraphSelectionModel(self._graphmodel)
        self._selection.currentNodeChanged.connect(self._on_current_node_changed)
        self._graphview = GraphViewWithInspector()

        self._graphview.setModel(self._graphmodel)
        self._graphview.setSelectionModel(self._selection)
        self._graphview.nodeRequested.connect(self.open_new_node_dialog)
        self._graphview.linkRequested.connect(self._add_link)
        splitter.addWidget(self._graphview)
        
        self._node_data_viewer = NodeDataViewer()
        self._node_data_viewer.setDelegate(EagerNodeDataDelegate())
        
        self._node_data_viewer.setDisplayColumn(1)
        self._node_data_viewer.setModel(self._graphmodel)
        self._node_data_viewer.setSelectionModel(self._selection)
        splitter.addWidget(self._node_data_viewer)

        splitter.setSizes([1000, 1000, 1000])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 3)

        delete_node_action = QAction("Delete Node", parent=self)
        delete_node_action.setShortcut("Delete")
        delete_node_action.triggered.connect(lambda: self._graphmodel.removeNodes(self._selection.selectedNodes()))
        self.addAction(delete_node_action)

    def _on_current_node_changed(
        self,
        node_name: NodeName | None,
        previous: NodeName | None,
    ) -> None:
        node_id = (
            self._graphmodel._mapToSource(node_name)
            if node_name is not None
            else None
        )
        self._session.current_node.set(node_id)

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
                assert isinstance(operator_name, str)
                operator_handle = OperatorHandle(operator_name)
                new_node = self._graphmodel.addNode(operator_handle)
                self._graphview.setNodePosition(new_node, scene_pos)
        finally:
            dialog.deleteLater()

    def _add_link(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        self._graphmodel.addLink(source, outlet, target, inlet)

from myqtx.widgets.abstract_document_window import (
    AbstractDocumentWindow, AbstractFramelessDocumentWindow
)
import json
class MainWindow(AbstractFramelessDocumentWindow[ExecutionSession],):
        file_filter = "GraphCook documents (*.cook.json)"


        def sizeHint(self) -> QSize:
            return QSize(2200, 720)

        def deserializeDocumentModel(self, content: bytes | None) -> ExecutionSession:
            if content is None:
                return ExecutionSession(script="", graph=Graph())
            data = json.loads(content.decode("utf-8"))
            script = data['script']
            graph = deserialize_graph(data['graph'])
            return ExecutionSession(script=script, graph=graph)

        def createDocumentView(self, document: ExecutionSession) -> EngineView:
            view = EngineView(session=document)
            document.start()
            return view

        def serializeDocumentModel(self, document: ExecutionSession) -> bytes:
            data = {
                "script": document.script.get(),
                "graph": serialize_graph(document.graph)
            }
            return json.dumps(
                data, indent=2, ensure_ascii=False
            ).encode("utf-8")

        def destroyDocumentModel(self, document: ExecutionSession) -> None:
            document.stop()

        def destroyDocumentView(self, view: QWidget) -> None:
            view.deleteLater()

        
if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication, QWidget
    from qasync import QEventLoop
    import sys
    import asyncio
    from textwrap import dedent

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    # session = ExecutionSession(dedent("""\
    # def the_name():
    #     return "Mása"

    # def the_greeting():
    #     return "Hey"

    # def hello(name:str, greeting:str='Hello'):
    #     return f"{greeting}, {name}!"
    # """))
    # session.start()
    # window = EngineView(session=session)
    # window.show()
    settings = QSettings(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        "BABLab",
        "GraphCook",
    )
    window = MainWindow(settings)
    # window.restoreSession()
    # window.resize(window.sizeHint())
    window.show()
    screen = window.screen()
    if screen is not None:
        print("Scale:", screen.devicePixelRatio())
        print("Available:", screen.availableGeometry())
        print("Window:", window.frameGeometry())

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()
