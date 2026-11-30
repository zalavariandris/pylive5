"""Qt editor with shared configuration and controller-owned runtime state.

EngineDocument owns the plain config and assembles the Qt models, controller,
and worker. Models edit config and notify the controller. The controller owns
invalidation and published results; the worker executes isolated snapshots.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
from inspect import Parameter
import json
from pathlib import Path
from queue import Queue
from textwrap import dedent
from threading import Thread
from typing import Any, Literal, Self, TypedDict, cast

from unique_names_generator import get_random_name
from qtpy.QtCore import (
    QPointF, QTimer, Qt, QObject, QSettings, QStringListModel,
    Signal, Slot, SignalInstance,
)
from qtpy.QtGui import QTextDocument, QCloseEvent
from qtpy.QtWidgets import (
    QFrame, QListView, QMenuBar, QStatusBar, QTabWidget,
    QVBoxLayout, QWidget, QSplitter, QMessageBox,
)
from qasync import QEventLoop, asyncSlot
import PySide6QtAds as ads

from qdageditor5.core.inspector_roles import InspectorRoles
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, NodeName, InletName, OutletName, DirectionalLinkId,
)
from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer
from myqtx.selection_dialog_view import SelectionDialog
from myqtx.logview import LogView
from myqtx.widgets.console import PythonConsole
from myqtx.document_model.document_model import (
    DocumentModel, DocumentSession, DocumentActions,
)
from QtScriptEditorAdvanced import ScriptEditAdvanced
from graphcook.core.cache import MemoryCache
from graphcook.core.graph import Graph, Link, descendants
from graphcook.core.execution_status import (
    DirtyStatus, RunningStatus, SucceededStatus, FailedStatus,
)
from graphcook.eager_observable_engine import (
    OperatorHandle, OperatorSignature, NodeId, NodeStatus, NodeExecutionError,
    _execute_provider, _execute_graph,
)
from myutils.source_diff import ast_functions_diff
from rich.console import Console
from rich.markup import escape


console = Console(stderr=True, force_terminal=True)


class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


class EagerExecutor:
    def __init__(self)->None:
        self._source: str = "" # hold the current script to compare against new submissions
        self._operators: dict[OperatorHandle, Callable] = dict()
        self._signatures: dict[OperatorHandle, OperatorSignature] = dict()
        self.cache = MemoryCache[NodeId, Any]()

        self._node_statuses: dict[NodeId, NodeStatus] = dict()

    def execute_script(
        self, script: str
    ) -> dict[OperatorHandle, tuple[Callable, int]]:
        self.cache.clear()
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
        dirty_nodes: set[NodeId],
    ) -> dict[NodeId, NodeStatus]:
        statuses: dict[NodeId, NodeStatus] = {
            node: self._node_statuses.get(node, DirtyStatus())
            if node not in dirty_nodes else DirtyStatus()
            for node in subgraph.nodes()
        }

        for node in (set(self.cache) - set(subgraph.nodes())) | dirty_nodes:
            self.cache.remove(node)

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


class ExecutorWorker(Thread):
    def __init__(self, tasks: Queue[tuple[Future[Any], Callable[[EagerExecutor], Any] | None]])->None:
        super().__init__()
        self._tasks = tasks

    def run(self) -> None:
        executor = EagerExecutor()
        while True:
            future, task = self._tasks.get()
            if task is None:
                break
            if not future.set_running_or_notify_cancel():
                continue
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
    def __init__(self, tasks: Queue[tuple[Future[Any], Callable[[EagerExecutor], Any] | None]]) -> None:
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

    async def execute_graph(
        self, graph: Graph[NodeId, _NodeConfig], dirty_nodes: set[NodeId],
    ) -> dict[NodeId, NodeStatus]:
        return await self.submit(
            lambda executor: deepcopy(executor.execute_subgraph(graph, dirty_nodes))
        )



##########
# MODELS #
##########


class EagerGraphModel(AbstractDAGModel):
    """Adapt a plain config graph to Qt, keeping computed state separately.

    Make edits through this model so views receive notifications. The supplied
    graph is shared by reference and does not need to support observation.
    """

    configurationChanged = Signal(object)

    def __init__(
        self,
        config_graph: Graph[NodeId, _NodeConfig],
        state: EngineState,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent=parent)
        self._config_graph = config_graph
        self._state = state

    def _signature(self, node: NodeId) -> OperatorSignature | None:
        handle = self._config_graph.node(node)["__operator__"]
        return self._state.operators.get(handle)

    def refreshOperators(self) -> None:
        for node in self.nodes():
            self.inletsReset.emit(node)
        self.nodesDataChanged.emit(list(self.nodes()), [0, 1], [])

    def refreshStatuses(self, nodes: Iterable[NodeId]) -> None:
        present = set(self._config_graph.nodes())
        names = [self._mapFromSource(node) for node in nodes if node in present]
        if names:
            self.nodesDataChanged.emit(names, [1], [])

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
        # Shared live config: mutations must go through this model's edit methods.
        return self._config_graph

    # READ
    def nodes(self) -> Iterable[NodeName]:
        for node_id in self._config_graph.nodes():
            yield self._mapFromSource(node_id)

    def addNode(
        self,
        handle: OperatorHandle,
    ) -> NodeName:
        node_id = NodeId(get_random_name())
        while node_id in self._config_graph.nodes():
            node_id = NodeId(get_random_name())
        node = self._mapFromSource(node_id)
        self._beginAddNodes([node])
        self._config_graph.add_node(
            node_id, _NodeConfig(__operator__=handle, kwargs={})
        )
        self._endAddNodes()
        self.configurationChanged.emit({node_id})
        return node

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
        status = self._state.statuses.get(node_id, DirtyStatus())
        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        return config["__operator__"].name
                    
            case 1:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        match status:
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
                        match status:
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
        signature = self._signature(node_id)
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
        signature = self._signature(node_id)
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

        affected = set(node_ids)
        for node_id in node_ids:
            affected.update(descendants(self._config_graph, node_id))
        removed_nodes = set(nodes)
        self.removeLinks(
            link for link in self.links()
            if link[0] in removed_nodes or link[2] in removed_nodes
        )
        self._beginRemoveNodes(nodes)
        for node_id in node_ids:
            self._config_graph.remove_node(node_id)
        self._endRemoveNodes()
        self.configurationChanged.emit(affected)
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
        self.configurationChanged.emit({link.target for link in source_links})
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
        self.configurationChanged.emit({self._mapToSource(dst) for _, _, dst, _ in links})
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
        if tuple(self.inlets(node)) != previous_inlets:
            self.inletsReset.emit(node)
        self.configurationChanged.emit({node_id})
        self.inletDataChanged.emit(node, (inlet,), [])
        self.nodesDataChanged.emit([node],[1], [])
        return True

    def setNodeData(
        self, node: NodeName, column: int, value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if column != 0 or role != Qt.ItemDataRole.EditRole:
            return False
        handle = value if isinstance(value, OperatorHandle) else OperatorHandle(str(value))
        node_id = self._mapToSource(node)
        config = self._config_graph.node(node_id)
        self._beginResetInlets(node)
        self._config_graph.set_node(
            node_id, _NodeConfig(__operator__=handle, kwargs=dict(config["kwargs"])),
        )
        self._endResetInlets()
        self.configurationChanged.emit({node_id})
        self.nodesDataChanged.emit([node], [0, 1], [])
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



TaskKind = Literal["script", "graph"]


@dataclass
class EngineState:
    """Published runtime state. Only EngineController writes these mappings."""

    operators: dict[OperatorHandle, OperatorSignature] = field(default_factory=dict)
    statuses: dict[NodeId, NodeStatus] = field(default_factory=dict)


class EngineController(QObject):
    """Coordinate execution of a shared, non-observable EngineConfig.

    Call invalidate_* after editing configuration. The Qt models supply these
    notifications today; an observable config can supply them in the future.
    All public methods and published state belong to the UI thread.
    """

    operatorsChanged = Signal()
    statusesChanged = Signal(object)
    scriptStatusChanged = Signal(str, bool)
    graphStatusChanged = Signal(str, bool)

    def __init__(
        self,
        config: EngineConfig,
        client: ExecutorClient,
        *,
        debounce_ms: int = 16,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if debounce_ms < 0:
            raise ValueError("debounce_ms must be non-negative")
        self.config = config
        self.client = client
        self.state = EngineState(
            statuses={node: DirtyStatus() for node in config.graph.nodes()}
        )
        self._dirty_nodes: set[NodeId] = set(config.graph.nodes())
        self._pending: OrderedDict[TaskKind, Callable[[], Awaitable[None]]] = OrderedDict()
        self._revision = 0
        self._script_revision = 0
        self._running = False
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(debounce_ms)
        self._timer.timeout.connect(self._drain)

    @property
    def is_idle(self) -> bool:
        return not (self._running or self._pending or self._timer.isActive())

    @property
    def dirty_nodes(self) -> frozenset[NodeId]:
        return frozenset(self._dirty_nodes)

    def invalidate_script(self) -> None:
        if self._closed:
            return
        self._script_revision += 1
        self._enqueue("script", self._execute_script)
        # Auto-recompute policy; graph execution is not gated on script success.
        self.invalidate_graph()

    def invalidate_graph(self) -> None:
        self.invalidate_nodes(*self.config.graph.nodes())

    def invalidate_nodes(self, *node_ids: NodeId) -> None:
        if self._closed:
            return
        self._revision += 1
        present = set(self.config.graph.nodes())
        self._dirty_nodes.intersection_update(present)
        for removed in self.state.statuses.keys() - present:
            del self.state.statuses[removed]
        affected: set[NodeId] = set()
        for node in node_ids:
            if node in present:
                affected.add(node)
                affected.update(descendants(self.config.graph, node))
        self._dirty_nodes.update(affected)
        for node in affected:
            self.state.statuses[node] = DirtyStatus()
        self.statusesChanged.emit(affected)
        self._enqueue("graph", self._execute_graph)

    def close(self) -> None:
        self._closed = True
        self._timer.stop()
        self._pending.clear()

    def _enqueue(
        self, kind: TaskKind, callback: Callable[[], Awaitable[None]],
    ) -> None:
        self._pending.pop(kind, None)
        self._pending[kind] = callback
        self._timer.start()

    @asyncSlot()
    async def _drain(self) -> None:
        if self._closed or self._running:
            return
        self._running = True
        try:
            while self._pending and not self._closed and not self._timer.isActive():
                kind, callback = self._pending.popitem(last=False)
                try:
                    await callback()
                except Exception as exc:
                    # Unexpected callback errors must not strand subsequent work.
                    signal = (
                        self.scriptStatusChanged if kind == "script"
                        else self.graphStatusChanged
                    )
                    signal.emit(f"{type(exc).__name__}: {exc}", True)
        finally:
            self._running = False

    async def _execute_script(self) -> None:
        revision = self._script_revision
        self.scriptStatusChanged.emit("Evaluating script...", False)
        try:
            signatures = await self.client.execute_script(self.config.script)
        except Exception as exc:
            signatures = {}
            message, failed = f"{type(exc).__name__}: {exc}", True
        else:
            message, failed = "Script evaluated successfully", False
        if self._closed or revision != self._script_revision:
            return
        self.state.operators.clear()
        self.state.operators.update(signatures)
        self.operatorsChanged.emit()
        self.scriptStatusChanged.emit(message, failed)

    async def _execute_graph(self) -> None:
        revision = self._revision
        # The worker must never traverse a graph being edited by the UI.
        snapshot = deepcopy(self.config.graph)
        dirty = set(self._dirty_nodes)
        for node in dirty:
            self.state.statuses[node] = RunningStatus()
        self.statusesChanged.emit(dirty)
        self.graphStatusChanged.emit("Executing graph...", False)
        try:
            statuses = await self.client.execute_graph(snapshot, dirty)
        except Exception as exc:
            if self._closed or revision != self._revision:
                return
            for node in dirty:
                self.state.statuses[node] = FailedStatus(reason=exc)
            self.statusesChanged.emit(dirty)
            self.graphStatusChanged.emit(f"{type(exc).__name__}: {exc}", True)
            return
        if self._closed or revision != self._revision:
            # Retain all dirty nodes: the next request must recompute this work.
            return
        self.state.statuses.update(statuses)
        self._dirty_nodes = {
            node for node, status in statuses.items()
            if not isinstance(status, SucceededStatus)
        }
        self.statusesChanged.emit(set(statuses))
        failure = next(
            (status for status in statuses.values() if isinstance(status, FailedStatus)),
            None,
        )
        if failure is not None:
            self.graphStatusChanged.emit(f"Execution stopped: {failure.reason}", True)
        else:
            self.graphStatusChanged.emit("Graph executed successfully", False)


class EngineDocument(DocumentModel):
    """Assemble configuration, runtime controller, worker, and Qt adapters."""

    scriptStatusChanged = Signal(str, bool)
    graphStatusChanged = Signal(str, bool)

    def __init__(self, config: EngineConfig, parent: QObject | None = None) -> None:
        super().__init__(parent=parent)
        self._config = config
        self._closed = False
        tasks: Queue[tuple[Future[Any], Callable[[EagerExecutor], Any] | None]] = Queue()
        self.worker = ExecutorWorker(tasks)
        self.client = ExecutorClient(tasks)
        self.controller = EngineController(config, self.client, parent=self)
        self.script_model = QTextDocument(config.script, self)
        self.operators = QStringListModel(self)
        self.graph_model = EagerGraphModel(
            config.graph, self.controller.state, parent=self,
        )
        self.script_model.contentsChanged.connect(self._script_changed)
        self.graph_model.configurationChanged.connect(
            lambda nodes: self.controller.invalidate_nodes(*nodes)
        )
        self.controller.operatorsChanged.connect(self.graph_model.refreshOperators)
        self.controller.operatorsChanged.connect(self._refresh_operators)
        self.controller.statusesChanged.connect(self.graph_model.refreshStatuses)
        self.controller.scriptStatusChanged.connect(self.scriptStatusChanged.emit)
        self.controller.graphStatusChanged.connect(self.graphStatusChanged.emit)
        self.worker.start()

    def _script_changed(self) -> None:
        self._config.script = self.script_model.toPlainText()
        self.controller.invalidate_script()

    def _refresh_operators(self) -> None:
        self.operators.setStringList(
            sorted(handle.name for handle in self.controller.state.operators)
        )

    def create_node(self, handle: OperatorHandle) -> NodeName:
        return self.graph_model.addNode(handle)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.controller.close()
        self.worker.close()

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        return cls(EngineConfig.from_dict(json.loads(contents.decode("utf-8"))))

    def serialize(self) -> bytes:
        return json.dumps(self._config.asdict(), indent=2, ensure_ascii=False).encode("utf-8")


class DocumentWindow(QWidget):
    def __init__(
        self, *, session: DocumentSession[EngineDocument] | None = None,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__()

        self._session = session
        self._engine_model: EngineDocument | None = None
        self._model_connections: list[tuple[SignalInstance, Callable]] = []
        self.graphselection: GraphSelectionModel | None = None
        self._empty_script = QTextDocument(self)
        self.document_actions = DocumentActions(
            document_type=EngineDocument,
            parent=self,
            file_filter="JSON Files (*.cook.json)",
            settings=settings,
        )
        self.document_actions.documentOpened.connect(self._open_document)
        self.document_actions.documentSaved.connect(self._document_saved)
        self.document_actions.errorOccurred.connect(
            lambda message: self._show_status(message, True)
        )

        # main menubar
        self._menubar: QMenuBar | None = None
        self._menubar = self.menuBar()
        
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

        self.resize(1300, 700)
        self.__simple_layout()
        self._update_model_enabled()

    def document(self) -> EngineDocument | None:
        return self._engine_model

    def setDocument(self, model: EngineDocument | None) -> None:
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
        self.document_actions.setDocument(model)
        self.statusbar.clearMessage()
        self.statusbar.setStyleSheet("")
        self.console.reset({"engine": model._config} if model is not None else None)

        self.script_edit.setDocument(model.script_model if model is not None else self._empty_script)
        self.operators_view.setModel(model.operators if model is not None else None)
        graph = model.graph_model if model is not None else None
        self.graph_edit.setModel(graph)
        self.graph_edit.inspector.setModel(graph)
        self.output_viewer.setModel(graph)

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
                (self._execute_script_action.triggered, model.controller.invalidate_script),
                (self._execute_graph_action.triggered, model.controller.invalidate_graph),
                (model.scriptStatusChanged, self._show_status),
                (model.graphStatusChanged, self._show_status),
            ]
            for signal, slot in self._model_connections:
                signal.connect(slot)
        self._update_model_enabled()

    def _setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        self.graphselection = selection_model
        self.graph_edit.setSelectionModel(self.graphselection)
        self.graph_edit.inspector.setSelectionModel(self.graphselection)
        self.output_viewer.setSelectionModel(self.graphselection)

    def _update_model_enabled(self) -> None:
        enabled = self._engine_model is not None
        for action in (
            self._execute_script_action, self._execute_graph_action,
        ):
            action.setEnabled(enabled)
        for widget in (
            self.script_edit, self.operators_view, self.graph_edit,
            self.graph_edit.inspector, self.output_viewer,
        ):
            widget.setEnabled(enabled)

    def menuBar(self) -> QMenuBar:
        if self._menubar is None:
            self._menubar = QMenuBar(self)
            file_menu = self._menubar.addMenu("File")
            file_menu.addAction(self.document_actions.open_action)
            file_menu.addMenu(self.document_actions.open_recent_menu)
            file_menu.addAction(self.document_actions.save_action)
            file_menu.addAction(self.document_actions.save_as_action)

            self.edit_menu = self._menubar.addMenu("Edit")
            self._execute_script_action = self.edit_menu.addAction("execute script")
            self._execute_graph_action = self.edit_menu.addAction("execute graph")
        return self._menubar

    @Slot(object)
    def _open_document(self, document: EngineDocument) -> None:
        previous = self._engine_model
        self.setDocument(document)
        if previous is not None:
            previous.close()
        document.controller.invalidate_script()

    @Slot(object)
    def _document_saved(self, document: DocumentModel) -> None:
        self._show_status(f"Saved {document.path}", False)

    def statusBar(self) -> QStatusBar:
        return self.statusbar

    def __docking_layout(self) -> None:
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

    def __simple_layout(self) -> None:
        gap = 4
        main_layout = QVBoxLayout()
        self.setLayout(main_layout)
        main_layout.setMenuBar(self.menuBar())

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
        model = self._engine_model
        try:
            if self._session is not None and model is not None:
                self._session.save(model)
        except Exception as error:
            answer = QMessageBox.question(
                self, "Session could not be saved",
                f"{error}\n\nClose without saving the session?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.setDocument(None)
        if model is not None:
            model.close()
        self.log_view.setLogger(None)
        event.accept()



if __name__ == "__main__":
    import sys
    from qtpy.QtWidgets import QApplication

    config = EngineConfig(dedent("""\
        def the_name():
            return "Mása"

        def the_greeting():
            return "Hey!"

        def hello_world(name:str, greeting:str="Hello"):
            return f"{greeting}, {name}!"
        """),
        Graph[NodeId, _NodeConfig]()
    )

    app = QApplication(sys.argv)


    settings = QSettings(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, "BABLab", "GraphCook",
    )
    session_path = Path(settings.fileName()).with_name("async_eager_qdageditor3.session.json")
    session = DocumentSession(EngineDocument, session_path)
    
    document = None
    try:
        document = session.restore()
    except Exception as error:
        print(f"Failed to restore session: {error}", file=sys.stderr)

    if document is None:

        document = EngineDocument(config)

    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    window = DocumentWindow(session=session, settings=settings)
    window.setWindowTitle("GraphCook 3")
    window.setDocument(document)
    document.controller.invalidate_script()

    window.show()
    window.graph_edit.centerNodes()
    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()
            document.close()
