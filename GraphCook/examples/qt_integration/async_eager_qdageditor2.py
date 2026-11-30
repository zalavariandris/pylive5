from abc import abstractmethod
import asyncio
from copy import copy
from dataclasses import dataclass
from inspect import Parameter
from textwrap import dedent
from typing import Any, Callable, Iterable, Mapping, Iterable, Literal, TypedDict, cast
from typing import TypedDict
from typing import Any, Callable, Self
from threading import Thread
from queue import Queue
import concurrent.futures
import json
import logging


from unique_names_generator import get_random_name

from pathlib import Path


from qtpy.QtCore import (
    QAbstractItemModel, QPointF, QSize, QTimer, Qt, QObject, QSettings, 
    QStringListModel, Signal, Slot, SignalInstance
)
from qtpy.QtGui import (
    QColor, QTextDocument, QCloseEvent, QContextMenuEvent
)
from qtpy.QtWidgets import (
    QFileDialog, QFrame, QGridLayout, QListView, QMenuBar, QStackedLayout, QStackedWidget, 
    QStatusBar, QTabWidget, QVBoxLayout, QWidget, QSplitter,QMessageBox
)




from qasync import QEventLoop, asyncSlot
import PySide6QtAds as ads


from qdageditor5.core.inspector_roles import InspectorRoles
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    CellIdx,
    InletName,
    OutletName,
    DirectionalLinkId
)

from concurrent.futures import Future

from qdageditor5.models.graph_selection_model import GraphSelectionModel
# from qdageditor5.views.directional_graph_view_5 import DirectionalGraphView5
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer
from qdageditor5.models.graph_selection_model import GraphSelectionModel

from myqtx.widgets.displaywidget import DisplayWidget
from myqtx.selection_dialog_view import SelectionDialog
from myqtx.selection_dialog_view import SelectionDialog
from myqtx.logview import LogView
from myqtx.widgets.console import PythonConsole
from myqtx.document_model.document_model import (
    DocumentModel,
    FileChangedError,
    # DocumentSession,
    # DocumentActions
)
from QtScriptEditorAdvanced import ScriptEditAdvanced

from graphcook.core.changes import ObservableValue
from graphcook.observable_graph import GraphChange, ObservableGraph
from graphcook.core.graph import descendants
from graphcook.core.cache import MemoryCache
from graphcook.core.graph import Graph, Link
from graphcook.core.execution_status import (
    ExecutionStatus, 
    DirtyStatus, 
    RunningStatus, 
    SucceededStatus, 
    FailedStatus
)
from graphcook.eager_observable_engine import (
    OperatorHandle,
    NodeId,
    OPERATOR_ATTRIBUTE,
    _execute_provider, 
    _execute_graph,
    NodeStatus,
    ProviderStatus,
    NodeExecutionError,
    ExecutionResult
)
from graphcook.eager_observable_engine import OperatorSignature


from myutils.source_diff import ast_functions_diff, FunctionsDiff

from rich.console import Console
from rich.markup import escape


worker_logger = logging.getLogger("graphcook.worker")
console = Console(stderr=True, force_terminal=True)


class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


class EagerExecutor:
    def __init__(self)->None:
        # internal state?
        self._source: str = "" # hold the current script to compare against new submissions
        self._operators: dict[OperatorHandle, Callable] = dict()
        self._signatures: dict[OperatorHandle, OperatorSignature] = dict()
        self.cache = MemoryCache[NodeId, Any]()

        # computed
        self._node_statuses: dict[NodeId, NodeStatus] = dict()

    def execute_script(
        self, script: str
    ) -> dict[OperatorHandle, tuple[Callable, int]]:
        try:
            operators = _execute_provider(script)
            changes = ast_functions_diff(self._source, script)
            signatures: dict[OperatorHandle, OperatorSignature] = {}

            for handle, func in operators.items():
                previous = self._signatures.get(handle)
                revision = previous.revision if previous is not None else 0

                if previous is not None and handle.name in changes.changed:
                    revision += 1

                signatures[handle] = OperatorSignature.from_func(
                    func, revision=revision
                )
        except Exception:
            self._operators.clear()
            self._signatures.clear()
            raise

        self._source = script
        self._operators = operators
        self._signatures = signatures

        return {
            handle: (func, signatures[handle].revision)
            for handle, func in operators.items()
        }

    def execute_subgraph(
        self,
        subgraph: Graph[NodeId, _NodeConfig],
    ) -> dict[NodeId, NodeStatus]:
        statuses: dict[NodeId, NodeStatus] = {
            node: DirtyStatus() for node in subgraph.nodes()
        }

        # Recompute each manual run until invalidation is connected.
        self.cache.clear()

        def record_status(node: NodeId, status: NodeStatus) -> None:
            statuses[node] = status

        try:
            _execute_graph(
                subgraph,
                self._operators,
                cache=self.cache,
                callback=record_status,
            )
        except NodeExecutionError:
            # The callback already recorded FailedStatus.
            # Nodes not reached remain DirtyStatus.
            pass

        self._node_statuses = statuses
        return statuses


# class Invalidator:
#     def __init__(self, graph: ObservableGraph[NodeId]) -> None:
#         self.graph = graph
#         self._subscribers: list[Callable[[list[NodeId]], None]] = []
#         self._unsubscribe_graph: Callable[[], None] | None = graph.listen(self._handle_graph_change)

#     def close(self) -> None:
#         """Stop observing the graph. Safe to call more than once."""
#         if self._unsubscribe_graph is not None:
#             self._unsubscribe_graph()
#             self._unsubscribe_graph = None

#     def _handle_graph_change(self, change: GraphChange) -> None:
#         nodes_to_invalidate: set[NodeId] = set()
#         if nodes_change:=change.get("nodes"):
#             for node_id in nodes_change.get("added", []):
#                 nodes_to_invalidate.add(node_id)

#             for node_id in nodes_change.get("removed", []):
#                 ...

#             for node_id in nodes_change.get("updated", []):
#                 nodes_to_invalidate.add(node_id)
#                 for dep in descendants(self.graph, node_id):
#                     nodes_to_invalidate.add(dep)

#         if links_change:=change.get("links"):
#             for link in links_change.get("added", []):
#                 src, dst, inlet = link
#                 nodes_to_invalidate.add(dst)
#                 for dep in descendants(self.graph, dst):
#                     nodes_to_invalidate.add(dep)

#             for link in links_change.get("removed", []):
#                 src, dst, inlet = link
#                 if dst not in self.graph.nodes():
#                     continue
#                 nodes_to_invalidate.add(dst)
#                 for dep in descendants(self.graph, dst):
#                     nodes_to_invalidate.add(dep)

#         if nodes_to_invalidate:
#             self._notify_subscribers(nodes_to_invalidate)

#     def _notify_subscribers(self, nodes: set[NodeId]) -> None:
#         for subscriber in tuple(self._subscribers):
#             subscriber(list(nodes))

#     def invalidate(self, *nodes: NodeId) -> None:
#         """manually trigger invalidation for the given nodes and their descendants"""
#         nodes_to_invalidate: set[NodeId] = set(nodes)
#         for node in nodes:
#             for dep in descendants(self.graph, node):
#                 nodes_to_invalidate.add(dep)

#         if nodes_to_invalidate:
#             self._notify_subscribers(nodes_to_invalidate)

#     def listen(self, callback: Callable[[Iterable[NodeId]], None]) -> Callable[[], None]:
#         """listen for nodes invalidated"""
#         self._subscribers.append(callback)
#         def unsubscribe():
#             self._subscribers.remove(callback)
#         return unsubscribe


class Engine:
    def __init__(self)->None:
        # self.script:ObservableValue[str] = ObservableValue("")
        # self.graph:ObservableGraph[NodeId] = ObservableGraph()
        # self.invalidator: Invalidator = Invalidator(self.graph)
        # self.invalidator.listen(lambda nodes: self._handle_invalidation(nodes))
        self.executor: EagerExecutor = EagerExecutor()
        # self._operators: dict[OperatorHandle, object] = dict()
        # self._status: dict[NodeId, Any] = dict() # consider using an ObservableDict?

    # def operator_handle(self, node: NodeId) -> OperatorHandle|None:
    #     attributes = self.graph.attributes(node)
    #     handle: OperatorHandle|None = attributes.get('operator', None)
    #     return handle

    # def _handle_script_change(self, new_script: str) -> None:
    #     """ Handle script changes here """
    #     # - notify connected clients
    #     ...

    #     # - execute operators and update relevant nodes with the changed oprators
    #     ...

    # def _handle_invalidation(self, nodes: Iterable[NodeId]) -> None:
    #     """ Handle invalidated nodes here """
    #     # - notify connected clients about the invalidated nodes
    #     ...

    #     # - execute nodes that have been invalidated and update their state accordingly using the executor
    #     ...

    #     # notify clients about the new status
    #     self._handle_status_change({node: self._status.get(node) for node in nodes})

    # def _handle_status_change(self, changes: dict[NodeId, NodeStatus]) -> None:
    #     """ Handle state changes here """
    #     # notify connected clients about the state changes
    #     ...


class ExecutorWorker(Thread):
    def __init__(self, tasks: Queue[tuple[Future, Callable[[EagerExecutor], Any]]])->None:
        super().__init__()
        self._tasks = tasks

    def run(self) -> None:
        executor = EagerExecutor()
        while True:
            future, task = self._tasks.get()
            if task is None:
                break
            task_repr = getattr(task, "__qualname__", task)
            try:
                response = task(executor)
            except Exception as exc:
                future.set_exception(exc)
                console.print(f"[bold red]✗ {escape(str(task_repr))}[/] failed: {escape(str(exc))}")
                console.print_exception(show_locals=False, max_frames=8)
            else:
                future.set_result(response)
                console.print(f"[green]✓ {escape(str(task_repr))}[/]")

    def close(self) -> None:
        self._tasks.put((Future(), None))
        self.join()


class ExecutorClient:
    def __init__(self, tasks: Queue[tuple[Future, Callable[[EagerExecutor], Any]]]) -> None:
        self._tasks = tasks

    async def submit(self, process: Callable[[EagerExecutor], Any]) -> Any:
        future = Future[Any]()
        self._tasks.put((future, process))
        return await asyncio.wrap_future(future)

    async def execute_script(self, new_script: str) -> dict[OperatorHandle, OperatorSignature]:
        def execute(
            executor: EagerExecutor,
        ) -> dict[OperatorHandle, OperatorSignature]:
            operators = executor.execute_script(new_script)
            return {
                handle: OperatorSignature.from_func(func, revision=revision)
                for handle, (func, revision) in operators.items()
            }

        return await self.submit(execute)

    async def execute_graph(self, subgraph: Graph[NodeId, _NodeConfig]) -> dict[NodeId, NodeStatus]:
        return await self.submit(lambda executor: executor.execute_subgraph(subgraph))


##########
# MODELS #
##########


class _ComputedNodeState(TypedDict):
    signature: OperatorSignature | None
    status: NodeStatus


class EagerGraphModel(AbstractDAGModel):
    """Adapt a plain config graph to Qt, keeping computed state separately.

    Make edits through this model so views receive notifications. The supplied
    graph is shared by reference and does not need to support observation.
    """

    def __init__(
        self,
        config_graph: Graph[NodeId, _NodeConfig]|None = None,
        parent: QObject | None = None
    ) -> None:
        super().__init__(parent=parent)
        # consider creating a deep copy,
        # or turn this model a ProxyModel with a setSource(self, graph: Graph[NodeId, _NodeConfig]) method.
        # for latter the graphview will also need a revisit, especially the caching implementation
        self._config_graph = config_graph if config_graph is not None else Graph[NodeId, _NodeConfig]()
        self._computed_node_states: dict[NodeId, _ComputedNodeState] = {
            node_id: _ComputedNodeState(signature=None, status=DirtyStatus())
            for node_id in self._config_graph.nodes()
        }

    # Adapter
    def _mapToSource(self, nodename: NodeName) -> NodeId:
        return NodeId(str(nodename))

    def _mapFromSource(self, node_id: NodeId) -> NodeName:
        return node_id.id

    def _map_link(self, link: Link[NodeId]) -> DirectionalLinkId:
        return (
            self._mapFromSource(link.source),
            "out",
            self._mapFromSource(link.target),
            link.inlet,
        )

    def toPlainGraph(self) -> Graph[NodeId, _NodeConfig]:
        # consider returning a deep copy to prevent external modifications from bypassing the model's notifications.
        return self._config_graph

    # READ
    def nodes(self) -> Iterable[NodeName]:
        for node_id in self._config_graph.nodes():
            yield self._mapFromSource(node_id)

    def addNode(
        self,
        handle: OperatorHandle,
        signature: OperatorSignature | None = None,
    ) -> NodeName:
        node_id = NodeId(get_random_name())
        while node_id in self._config_graph.nodes():
            node_id = NodeId(get_random_name())
        node = self._mapFromSource(node_id)
        self._beginAddNodes([node])
        self._config_graph.add_node(
            node_id, _NodeConfig(__operator__=handle, kwargs={})
        )
        self._computed_node_states[node_id] = _ComputedNodeState(
            signature=signature,
            status=DirtyStatus()
        )
        self._endAddNodes()
        return node

    def setNodeOperator(
        self,
        node: NodeName,
        operator: OperatorSignature | None,
    ) -> None:
        state = self._computed_node_states[self._mapToSource(node)]
        if state["signature"] == operator:
            return

        self._beginResetInlets(node)
        state["signature"] = operator
        state["status"] = DirtyStatus()
        self._endResetInlets()
        self.nodesDataChanged.emit([node],[0, 1], [])

    def refreshOperatorSignatures(
        self,
        signatures: Mapping[OperatorHandle, OperatorSignature],
    ) -> None:
        for node in self.nodes():
            handle = self._config_graph.node(self._mapToSource(node))["__operator__"]
            self.setNodeOperator(node, signatures.get(handle))

    def nodeHeaderData(self, node_name: NodeName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return f"{node_name}"
        return None

    def nodeColumnCount(self, node: NodeName) -> int:
        return 2 # Two columns: operator and status

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        node_id = self._mapToSource(node_name)
        config = self._config_graph.node(node_id)
        state = self._computed_node_states[node_id]
        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        return config["__operator__"].name
                    
            case 1:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        match state["status"]:
                            case FailedStatus() as failed:
                                return f"💥{type(failed.reason).__name__}: {failed.reason}"
                            case RunningStatus():
                                return "🧠 running..."
                            case SucceededStatus() as success:
                                return f"✨ {success.value!r}"
                            case DirtyStatus():
                                return "🕸️"
                            case _:
                                return None
                            
                    case Qt.ItemDataRole.ForegroundRole:
                        match state["status"]:
                            case FailedStatus():
                                return Qt.GlobalColor.red
                            case RunningStatus():
                                return Qt.GlobalColor.yellow
                            case SucceededStatus():
                                return None
                            case DirtyStatus():
                                return None
                            case _:
                                return None
                    
        return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        node_id = self._mapToSource(node)
        signature = self._computed_node_states[node_id]["signature"]
        parameters = signature.inlets if signature is not None else {}
        inputs = self._config_graph.node(node_id)["kwargs"]
        linked_inlets = [link.inlet for link in self._config_graph.in_links(node_id)]
        yield from dict.fromkeys((*parameters, *inputs, *linked_inlets))

    def inletHeaderData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return str(inlet)
            case _:
                return None

    def inletData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        node_id = self._mapToSource(node)
        signature = self._computed_node_states[node_id]["signature"]
        inlet_signature = signature.inlets.get(inlet) if signature is not None else None
        inputs = self._config_graph.node(node_id)["kwargs"]
        match role:
            case Qt.ItemDataRole.DisplayRole:
                if inlet in inputs:
                    return str(inputs.get(inlet))
                else:
                    return self.EMPTY

            case Qt.ItemDataRole.EditRole:
                # Preserve explicitly assigned values, including None.
                if inlet in inputs:
                    return inputs[inlet]

                if inlet_signature is None:
                    return self.EMPTY

                default = inlet_signature.default
                if default is not Parameter.empty:
                    return default

                annotation = inlet_signature.annotation
                if annotation in (str, int, float, bool):
                    return annotation()

                return self.EMPTY

            case InspectorRoles.DataTypeRole:
                return inlet_signature.annotation if inlet_signature is not None else None

            case InspectorRoles.DefaultValueRole:
                return inlet_signature.default if inlet_signature is not None else Parameter.empty
            
            case _:
                return None

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ['out']

    def outletData(self, node: NodeName, outlet: OutletName, role:int) -> Any:
        return None

    def inLinks(self, target_node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        for link in self._config_graph.in_links(self._mapToSource(target_node)):
            if link.inlet == inlet:
                yield self._map_link(link)

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        if outlet != "out":
            return
        for link in self._config_graph.out_links(self._mapToSource(source_node)):
            yield self._map_link(link)

    def links(self) -> Iterable[DirectionalLinkId]:
        for link in self._config_graph.links():
            yield self._map_link(link)

    # update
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
            del self._computed_node_states[node_id]
        self._endRemoveNodes()
        return True

    def addLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        links = tuple(links)
        if not links:
            return True

        # Validate occupied inlets before beginning a Qt notification batch.
        occupied = {(link.target, link.inlet) for link in self._config_graph.links()}
        source_links: list[Link[NodeId]] = []
        for src, outlet, dst, inlet in links:
            if not isinstance(inlet, str):
                raise TypeError("Config graph inlet names must be strings")
            source_link = Link(self._mapToSource(src), self._mapToSource(dst), inlet)
            if (source_link.target, inlet) in occupied:
                raise ValueError(f"Inlet already connected: {dst!r}.{inlet!r}")
            occupied.add((source_link.target, inlet))
            source_links.append(source_link)

        self._beginAddLinks(links)
        for link in source_links:
            self._config_graph.add_link(*link)
        self._endAddLinks()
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

    def setInletData(
        self,
        node: NodeName,
        inlet: InletName,
        value: Any,
        role: int,
    ) -> bool:
        if role != Qt.ItemDataRole.EditRole or not isinstance(inlet, str):
            return False

        node_id = self._mapToSource(node)
        config = self._config_graph.node(node_id)
        inputs = dict(config["kwargs"])
        previous_inlets = tuple(self.inlets(node))

        if value is self.EMPTY:
            inputs.pop(inlet, None)
        else:
            inputs[inlet] = value

        self._config_graph.set_node(
            node_id,
            _NodeConfig(__operator__=config["__operator__"], kwargs=inputs),
        )
        self._computed_node_states[node_id]["status"] = DirtyStatus()
        if tuple(self.inlets(node)) != previous_inlets:
            self.inletsReset.emit(node)
        self.inletDataChanged.emit(node, (inlet,), [])
        self.nodesDataChanged.emit([node],[1], [])
        return True

    def setNodeData(self, node: NodeName, column: int, value: Any, role: int=Qt.ItemDataRole.EditRole) -> bool:
        return False

    def updateNodeStatus(self, node: NodeName, status: NodeStatus) -> bool:
        state = self._computed_node_states.get(self._mapToSource(node))
        if state is None:
            return False
        state["status"] = status
        self.nodesDataChanged.emit([node], [1], [])
        return True


@dataclass
class EngineConfig:
    script: str
    graph: Graph[NodeId, _NodeConfig]

    def asdict(self) -> dict[str, Any]:
        return {
            'script': self.script,
            'graph': serialize_graph(self.graph),
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "EngineConfig":
        if not isinstance(data, dict) or not isinstance(data.get("script"), str):
            raise ValueError("Engine configuration must contain a script string")
        return EngineConfig(
            script=data['script'],
            graph=deserialize_graph(data['graph']),
        )


def serialize_graph(graph: Graph[NodeId, _NodeConfig]) -> dict[str, Any]:
    serialized: dict[str, Any] = {
        "nodes": {},
        "links": []
    }
    for node_id in graph.nodes():
        config = graph.node(node_id)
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


class EagerEngineModel(DocumentModel):
    scriptStatusChanged = Signal(str, bool)
    graphStatusChanged = Signal(str, bool)

    def __init__(self,
        config: EngineConfig | None = None,
        parent: QObject|None = None
    ) -> None:
        super().__init__(parent=parent)

        self._closed = False
        self._executing = False
        self._operator_signatures: dict[
            OperatorHandle, OperatorSignature
        ] = {}

        # async client worker setup
        self._tasks: Queue[tuple[Future, Callable[[EagerExecutor], Any]]] = Queue()
        self.worker = ExecutorWorker(self._tasks)
        self.client = ExecutorClient(self._tasks)

        # models
        self._config = (
            config
            if config is not None
            else EngineConfig("", Graph[NodeId, _NodeConfig]())
        )
        self.script_model = QTextDocument(self._config.script, self)
        self.operators = QStringListModel(self)

        self.worker.start()
        self.graph_model = EagerGraphModel(self._config.graph, parent=self)

        self._script_pending = False
        self._graph_pending = False
        self._draining = False
        self._script_valid = False

        self._execution_timer = QTimer(self)
        self._execution_timer.setSingleShot(True)
        self._execution_timer.setInterval(1000//60)
        self._execution_timer.timeout.connect(self._drain_execution)

        self.script_model.contentsChanged.connect(self.request_script_execution)
        self.graph_model.nodesDataChanged.connect(lambda nodes, columns, roles: 
            self.request_graph_execution() if 0 in columns else None)

        for signal in (
            self.graph_model.nodesAdded,
            self.graph_model.nodesRemoved,
            self.graph_model.inletDataChanged,
            self.graph_model.linksAdded,
            self.graph_model.linksRemoved,
        ):
            signal.connect(self.request_graph_execution)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._execution_timer.stop()
        self._script_pending = False
        self._graph_pending = False
        self.worker.close()

    def create_node(self, handle: OperatorHandle) -> NodeName:
        signature = self._operator_signatures[handle]
        return self.graph_model.addNode(handle, signature)

    @asyncSlot()
    async def execute_script(self) -> None:
        if self._closed or self._executing:
            return

        self._executing = True
        self.scriptStatusChanged.emit("Evaluating script...", False)

        try:
            signatures = await self.client.execute_script(
                self.script_model.toPlainText()
            )
        except Exception as exc:
            if self._closed or self._script_pending:
                return

            self._script_valid = False
            self._operator_signatures.clear()
            self.operators.setStringList([])
            self.scriptStatusChanged.emit(
                f"{type(exc).__name__}: {exc}", True
            )

            # update graphmodel
            self.graph_model.refreshOperatorSignatures({})
        else:
            if self._closed or self._script_pending:
                return

            self._script_valid = True
            self._operator_signatures = signatures
            self.operators.setStringList(
                sorted(handle.name for handle in signatures)
            )
            self.scriptStatusChanged.emit(
                "Script evaluated successfully", False
            )

            # # update graphmodel
            self.graph_model.refreshOperatorSignatures(signatures)

                
        finally:
            self._executing = False

    @asyncSlot()
    async def execute_graph(self) -> None:
        if self._closed or self._executing:
            return

        self._executing = True
        self.graphStatusChanged.emit("Executing graph...", False)

        try:
            compute_graph = self.graph_model.toPlainGraph()
            statuses = await self.client.execute_graph(compute_graph)

            # Edits made during execution belong to the next snapshot.
            if self._closed or self._script_pending or self._graph_pending:
                return

            for node_id, status in statuses.items():
                node = self.graph_model._mapFromSource(node_id)
                if node in self.graph_model.nodes():
                    self.graph_model.updateNodeStatus(node, status)

            failure = next(
                (
                    status
                    for status in statuses.values()
                    if isinstance(status, FailedStatus)
                ),
                None,
            )

            if failure is not None:
                self.graphStatusChanged.emit(
                    f"Execution stopped: {failure.reason}", True
                )
            else:
                self.graphStatusChanged.emit(
                    "Graph executed successfully", False
                )

        except Exception as exc:
            if self._closed or self._script_pending or self._graph_pending:
                return

            self.graphStatusChanged.emit(
                f"{type(exc).__name__}: {exc}", True
            )
        finally:
            self._executing = False

    def request_script_execution(self, *_args: object) -> None:
        if self._closed:
            return
        self._script_pending = True
        self._graph_pending = True
        self._execution_timer.start()

    def request_graph_execution(self, *_args: object) -> None:
        if self._closed:
            return
        self._graph_pending = True
        self._execution_timer.start()

    @asyncSlot()
    async def _drain_execution(self) -> None:
        if self._closed or self._draining:
            return

        self._draining = True
        try:
            while self._script_pending or self._graph_pending:
                if self._script_pending:
                    self._script_pending = False
                    await self.execute_script()

                    if self._script_pending:
                        continue

                if self._graph_pending:
                    self._graph_pending = False
                    if self._script_valid:
                        await self.execute_graph()
        finally:
            self._draining = False

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        config = EngineConfig.from_dict(json.loads(contents.decode("utf-8")))
        return cls(config)

    def serialize(self) -> bytes:
        config = EngineConfig(self.script_model.toPlainText(), self.graph_model.toPlainGraph())
        return json.dumps(config.asdict(), indent=2, ensure_ascii=False).encode("utf-8")


class EagerEngineView(QWidget):
    def __init__(self) -> None:
        super().__init__()

        self._engine_model: EagerEngineModel | None = None
        self._model_connections: list[tuple[SignalInstance, Callable]] = []
        self.graphselection: GraphSelectionModel | None = None
        self._empty_script = QTextDocument(self)
        
        # views
        self.script_edit = ScriptEditAdvanced()
        self.script_edit.setDocument(self._empty_script)

        self.operators_view = QListView()

        self.graph_edit = GraphViewWithInspector()
        self.graph_edit.setFrameShape(QFrame.Shape.NoFrame)
        self.graph_edit.requestNode.connect(self.open_new_node_dialog)
        self.graph_edit.requestLink.connect(self._add_link)

        self.output_viewer = NodeDataViewer()
        self.output_viewer.setDisplayColumn(1)

        self.statusbar = QStatusBar()

        # setup logging
        self.log_view = LogView()
        self.console = PythonConsole()

        # actions
        # self._execute_script_action = QAction("execute script", self)
        # self._execute_script_action.triggered.connect(self._execute_script)
        # self._execute_graph_action = QAction("execute graph", self)
        # self._execute_graph_action.triggered.connect(self._execute_graph)

        self.resize(1300, 700)
        self.__simple_layout()

    def model(self) -> EagerEngineModel | None:
        return self._engine_model

    def setModel(self, model: EagerEngineModel | None) -> None:
        """Rebind the window without closing the previously attached model."""
        if model is self._engine_model:
            return

        for signal, slot in self._model_connections:
            signal.disconnect(slot)
        self._model_connections.clear()

        previous_selection = self.graphselection
        self._setSelectionModel(None)
        if previous_selection is not None:
            previous_selection.deleteLater()

        self._engine_model = model
        # self.document_actions.setDocument(model)
        self.statusbar.clearMessage()
        self.statusbar.setStyleSheet("")
        self.console.reset({"engine": model._config} if model is not None else None)

        self.script_edit.setDocument(model.script_model if model is not None else self._empty_script)
        self.operators_view.setModel(model.operators if model is not None else None)
        graph = model.graph_model if model is not None else None
        self.graph_edit.setModel(graph)
        self.graph_edit.inspector.setModel(graph)
        self.output_viewer.setModel(graph)

        if model is None:
            self._execute_script_action.setEnabled(False)
            self._execute_graph_action.setEnabled(False)

        if model is not None:
            # Replace the views' automatic selections with one shared selection.
            default_selections = (
                self.graph_edit.inspector.selectionModel(), self.output_viewer.selectionModel(),
            )
            self._setSelectionModel(GraphSelectionModel(model.graph_model, parent=self))
            for selection in default_selections:
                if selection is not None:
                    selection.deleteLater()

            self._model_connections = [
                (model.scriptStatusChanged, self._show_status),
                (model.graphStatusChanged, self._show_status),
            ]
            for signal, slot in self._model_connections:
                signal.connect(slot)

            # self._execute_script_action.setEnabled(True)
            # self._execute_graph_action.setEnabled(True)

    def _setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        self.graphselection = selection_model
        self.graph_edit.setSelectionModel(self.graphselection)
        self.graph_edit.inspector.setSelectionModel(self.graphselection)
        self.output_viewer.setSelectionModel(self.graphselection)

    def statusBar(self):
        return self.statusbar

    def __docking_layout(self):
        # Docking layout
        def _create_dock(
            title: str,
            name: str,
            widget: QWidget,
        ) -> ads.CDockWidget:
            dock = ads.CDockWidget(self.dock_manager, title)
            dock.setObjectName(name)
            dock.setWidget(widget)
            self.view_menu.addAction(dock.toggleViewAction())
            return dock
        
        self.dock_manager = ads.CDockManager(self)
        self.view_menu = self._menubar.addMenu("View")

        self.graph_dock = _create_dock(
            "Graph", "graph", self.graph_edit,
        )
        self.script_dock = _create_dock(
            "Script", "script", self.script_edit,
        )
        self.operators_dock = _create_dock(
            "Operators", "operators", self.operators_view,
        )

        self.output_dock = _create_dock(
            "Output", "output", self.output_viewer,
        )

        script_area = self.dock_manager.addDockWidget(
            ads.CenterDockWidgetArea,
            self.script_dock
        )

        graph_area = self.dock_manager.addDockWidget(
            ads.CenterDockWidgetArea,
            self.graph_dock,
            script_area
        )



        self.dock_manager.addDockWidget(
            ads.RightDockWidgetArea,
            self.output_dock
        )

        self.dock_manager.addDockWidget(
            ads.RightDockWidgetArea,
            self.operators_dock,
            script_area,
        )
        self.operators_dock.toggleView(False)

        self.dock_manager.setStyleSheet(
            self.dock_manager.styleSheet() + """
            ads--CDockSplitter {
                qproperty-handleWidth: 4;
            }

            ads--CDockContainerWidget ads--CDockSplitter::handle {
                background: palette(window);
            }

            ads--CDockContainerWidget ads--CDockSplitter::handle:hover {
                background: palette(window);
            }
            """
        )

    def __simple_layout(self):
        gap = 4
        main_layout = QVBoxLayout()
        self.setLayout(main_layout)
        # main_layout.setMenuBar(self.menuBar())

        vertical_splitter = QSplitter(Qt.Orientation.Vertical)
        main_layout.addWidget(vertical_splitter)

        vertical_splitter.setContentsMargins(0, 0, 0, 0)
        vertical_splitter.setHandleWidth(gap)

        bottom_area = QTabWidget()
        bottom_area.addTab(self.console, "Console")
        bottom_area.addTab(self.log_view, "Log")

        # Simple Layout
        horizontal_splitter = QSplitter(Qt.Orientation.Horizontal)
        horizontal_splitter.setHandleWidth(gap)
        left_area = QTabWidget()
        right_area = QTabWidget()
        horizontal_splitter.addWidget(left_area)
        horizontal_splitter.addWidget(right_area)
        vertical_splitter.addWidget(horizontal_splitter)
        vertical_splitter.addWidget(bottom_area)

        left_area.addTab(self.script_edit, "Script")
   

        left_area.addTab(self.graph_edit, "Graph")
        left_area.setCurrentWidget(self.graph_edit)
        
        right_area.addTab(self.output_viewer, "Output")
        
        
        horizontal_splitter.setSizes([self.width() // 2, self.width() // 2])

        # self.setCentralWidget(main_layout)

    def _add_link(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        if self._engine_model is not None:
            self._engine_model.graph_model.addLinks([(source, outlet, target, inlet)])

    def open_new_node_dialog(self, scene_pos: QPointF, source: object) -> None:
        model = self._engine_model
        if model is None:
            return
        dialog = SelectionDialog(model.operators, self)
        try:
            if (
                dialog.exec() == SelectionDialog.DialogCode.Accepted
                and self._engine_model is model
            ):
                selected_index = dialog.selected_index()
                operator_name = selected_index.data(Qt.ItemDataRole.EditRole)
                operator_handle = OperatorHandle(operator_name)
                new_node = model.create_node(operator_handle)
                self.graph_edit.setNodePosition(new_node, scene_pos)
        finally:
            dialog.deleteLater()

    @Slot(str, bool)
    def _show_status(self, message: str, is_error: bool) -> None:
        status_bar = self.statusBar()
        status_bar.setStyleSheet(
            "QStatusBar { color: red; }" if is_error else ""
        )
        status_bar.showMessage(message)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._engine_model is not None:
            self._engine_model.close()
        super().closeEvent(event)


class MainWindow(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._layout = QVBoxLayout(self)

        self._current_document_view: EagerEngineView | None = None
        settings = QSettings(
            QSettings.Format.IniFormat, QSettings.Scope.UserScope, "BABLab", "GraphCook",
        )
        session_path = Path(settings.fileName()).with_name("async_eager_qdageditor3.session.json")
        self._recent_files: list[str] = (
            settings.value("recentFiles", [], type=list)[:5]
            if settings is not None else []
        )

        # main menubar
        self._menubar: QMenuBar | None = None
        self._menubar = self.menuBar()

        

    def menuBar(self) -> QMenuBar:
        if self._menubar is None:
            self._menubar = QMenuBar(self)
            file_menu = self._menubar.addMenu("File")
            new_action = file_menu.addAction("New", "Ctrl+N")
            new_action.triggered.connect(self.newDocument)
            file_menu.addSeparator()
            open_action = file_menu.addAction("Open...", "Ctrl+O")
            open_recent_menu = file_menu.addMenu("Open Recent")
            file_menu.addSeparator()
            save_action = file_menu.addAction("Save", "Ctrl+S")
            save_action.triggered.connect(self.saveDocument)
            save_as_action = file_menu.addAction("Save As", "Ctrl+Shift+S")
            save_as_action.triggered.connect(self.saveDocumentAs)
            file_menu.addSeparator()
            close_action = file_menu.addAction("Close", "Ctrl+W")
            close_action.triggered.connect(self.closeDocument)
            open_action.triggered.connect(self.openDocument)

            # self.edit_menu = self._menubar.addMenu("Edit")
            # self._execute_script_action = self.edit_menu.addAction("execute script")
            # self._execute_graph_action = self.edit_menu.addAction("execute graph")
        return self._menubar

    def sizeHint(self) -> QSize:
        return QSize(800, 600)

    def newDocument(self) -> None:
        if self._current_document_view is not None:
            self.closeDocument()

        # document factory        
        new_view = EagerEngineView()
        new_document = EagerEngineModel()
        new_view.setModel(new_document)

        self._layout.addWidget(new_view)
        self._current_document_view = new_view

    def closeDocument(self) -> None:
        if self._current_document_view is not None:
            self._current_document_view.close()
            self._layout.removeWidget(self._current_document_view)
            self._current_document_view.deleteLater()
            self._current_document_view = None

    def saveDocument(self) -> None:
        view = self._current_document_view
        if view is None:
            return
        
        model = view.model()
        if model is None:
            return
        
        if model.path is None:
            self.saveDocumentAs()
            return

        try:
            try:
                model.save()
            except FileChangedError as error:
                answer = QMessageBox.question(
                    self,
                    "File changed externally",
                    f"{error}\n\nOverwrite it with this document?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if (
                    answer != QMessageBox.StandardButton.Yes
                    or self._current_document_view is not view
                    or view.model() is not model
                ):
                    return
                model.save(force=True)
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))

    def saveDocumentAs(self) -> None:
        view = self._current_document_view
        if view is None:
            return
        model = view.model()
        if model is None:
            return

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Document As",
            str(model.path) if model.path is not None else "",
            "JSON Files (*.cook.json)",
        )
        if (
            not path
            or self._current_document_view is not view
            or view.model() is not model
        ):
            return

        try:
            # The file dialog confirms replacement of an existing file.
            model.save_as(path, force=True)
        except Exception as error:
            QMessageBox.warning(self, "Could not save document", str(error))

    def openDocument(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Document", "", "JSON Files (*.cook.json)"
        )
        if path:
            if self._current_document_view is not None:
                self.closeDocument()
            new_view = EagerEngineView()
            new_document = EagerEngineModel.open(path)
            new_view.setModel(new_document)

            self._layout.addWidget(new_view)
            self._current_document_view = new_view
    
    def _rememberFile(self, path: Path|None) -> None:
        if path is None:
            return

        filename = str(path.resolve())
        path_key = os.path.normcase(filename)


    def closeEvent(self, event: QCloseEvent) -> None:
        self.closeDocument()
        event.accept()
        # model = self._engine_model
        # try:
        #     if self._session is not None and model is not None:
        #         self._session.save(model)
        # except Exception as error:
        #     answer = QMessageBox.question(
        #         self, "Session could not be saved",
        #         f"{error}\n\nClose without saving the session?",
        #         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        #         QMessageBox.StandardButton.No,
        #     )
        #     if answer != QMessageBox.StandardButton.Yes:
        #         event.ignore()
        #         return
        # self.setModel(None)
        # if model is not None:
        #     model.close()
        # self.log_view.setLogger(None)
        # event.accept()


if __name__ == "__main__":
    import sys
    from qtpy.QtWidgets import QApplication

    # config = EngineConfig(dedent("""\
    #     def the_name():
    #         return "Mása"

    #     def the_greeting():
    #         return "Hey!"

    #     def hello_world(name:str, greeting:str="Hello"):
    #         return f"{greeting}, {name}!"
    #     """),
    #     Graph[NodeId, _NodeConfig]()
    # )

    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()


    # settings = QSettings(
    #     QSettings.Format.IniFormat, QSettings.Scope.UserScope, "BABLab", "GraphCook",
    # )
    # session_path = Path(settings.fileName()).with_name("async_eager_qdageditor2.session.json")
    # session = DocumentSession(EagerEngineModel, session_path)
    
    # document = None
    # try:
    #     document = session.restore()
    # except Exception as error:
    #     print(f"Failed to restore session: {error}", file=sys.stderr)

    # if document is None:
    #     document = EagerEngineModel(config)

    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    # window = EagerEngineView()

    window.setWindowTitle("GraphCook")
    # window.setModel(document)
    # document.request_script_execution()

    window.show()
    # window.graph_edit.centerNodes()
    # loop.call_soon(editor.submit_execute_script)
    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()
            # document.close()
