import asyncio
from dataclasses import dataclass
from inspect import Parameter
from typing import Any, Callable, Iterable, Mapping, TypedDict, cast
from threading import Thread
from queue import Queue
import json


from unique_names_generator import get_random_name

from qtpy.QtCore import (
    QPointF, QSize, Qt, QObject, QSettings,
    QStringListModel, Signal, Slot
)
from qtpy.QtGui import QTextDocument
from qtpy.QtWidgets import (
    QFrame, QListView,
    QStatusBar, QTabWidget, QVBoxLayout, QWidget, QSplitter
)


from qasync import QEventLoop
import PySide6QtAds as ads


from qdageditor5.core.inspector_roles import InspectorRoles
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)

from concurrent.futures import Future

from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer

from myqtx.selection_dialog_view import SelectionDialog
from myqtx.logview import LogView
from myqtx.widgets.console import PythonConsole

from QtScriptEditorAdvanced import ScriptEditAdvanced

from graphcook.core.cache import MemoryCache
from graphcook.core.graph import Graph, Link, descendants
from graphcook.core.execution_status import (
    DirtyStatus, 
    RunningStatus, 
    SucceededStatus, 
    FailedStatus
)
from graphcook.engine.eager_observable_engine import (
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
from graphcook.engine.eager_observable_engine import OperatorSignature


from myutils.source_diff import ast_functions_diff

from rich.console import Console
from rich.markup import escape


console = Console(stderr=True, force_terminal=True)


class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


def format_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def dirty_nodes(graph: Graph[NodeId, _NodeConfig], changed: Iterable[NodeId]) -> set[NodeId]:
    """The changed nodes and everything downstream of them. Unknown nodes are ignored."""
    existing = set(graph.nodes())
    dirty: set[NodeId] = set()
    for node in changed:
        if node in existing:
            dirty |= {node, *descendants(graph, node)}
    return dirty


def copy_graph(graph: Graph[NodeId, _NodeConfig]) -> Graph[NodeId, _NodeConfig]:
    """Copy structure and kwargs dicts; the kwarg values themselves are shared."""
    return deserialize_graph(serialize_graph(graph))


########################
# THREAD BOUNDARY DATA #
########################


@dataclass(frozen=True)
class Snapshot:
    """What the worker evaluates. The worker never sees the live document."""

    script: str
    graph: Graph[NodeId, _NodeConfig]


@dataclass(frozen=True)
class Evaluation:
    """What the worker hands back."""

    signatures: dict[OperatorHandle, OperatorSignature]
    statuses: dict[NodeId, NodeStatus]
    error: str | None = None
    # Nodes whose cached results were dropped by a script change.
    invalidated: frozenset[NodeId] = frozenset()


############
# EXECUTOR #
############


class EagerExecutor:
    def __init__(self) -> None:
        self._source: str = "" # hold the current script to compare against new submissions
        self._loaded: str | None = None # script the current operators come from
        self._operators: dict[OperatorHandle, Callable] = dict()
        self._signatures: dict[OperatorHandle, OperatorSignature] = dict()
        self.cache = MemoryCache[NodeId, Any]()

    def evaluate(self, snapshot: Snapshot, targets: Iterable[NodeId] | None = None) -> Evaluation:
        """Reload the script if it changed, then run the targets and their ancestors.

        `targets=None` runs the whole graph, an empty `targets` runs no node at all."""
        invalidated: frozenset[NodeId] = frozenset()
        if snapshot.script != self._loaded:
            try:
                invalidated = self._reload_script(snapshot.script, snapshot.graph)
            except Exception as exc:
                console.print_exception(show_locals=False, max_frames=8)
                return Evaluation({}, {}, format_error(exc))

        signatures = dict(self._signatures)
        if targets is None:
            roots: tuple[NodeId, ...] = ()  # no roots means the whole graph
        else:
            roots = tuple(targets)
            if not roots:
                return Evaluation(signatures, {}, invalidated=invalidated)

        try:
            statuses = self.execute_subgraph(snapshot.graph, roots)
        except Exception as exc:
            # The script loaded fine, so its signatures must still be delivered.
            console.print_exception(show_locals=False, max_frames=8)
            return Evaluation(signatures, {}, format_error(exc), invalidated)
        return Evaluation(signatures, statuses, invalidated=invalidated)

    def _revisions(self) -> dict[OperatorHandle, int]:
        return {handle: signature.revision for handle, signature in self._signatures.items()}

    def _reload_script(self, script: str, graph: Graph[NodeId, _NodeConfig]) -> frozenset[NodeId]:
        """Load the script and drop the cache of nodes whose operator changed, and of their descendants.

        Raises when the script fails to load."""
        before = self._revisions()
        self._loaded = None
        self.execute_script(script)
        self._loaded = script

        after = self._revisions()
        changed_operators = {
            handle for handle in before.keys() | after.keys()
            if before.get(handle) != after.get(handle)
        }
        dirty = dirty_nodes(graph, (
            node for node in graph.nodes()
            if graph.attributes(node)["__operator__"] in changed_operators
        ))
        self.delete_cache(dirty)
        return frozenset(dirty)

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
        targets: tuple[NodeId, ...] = (),
    ) -> dict[NodeId, NodeStatus]:
        """Run the targets and their ancestors and report only the nodes that ran.

        Nodes blocked by a failed ancestor, or outside the request, are not reported:
        their dirtiness is owned by the session."""
        statuses: dict[NodeId, NodeStatus] = {}

        def record_status(node: NodeId, status: NodeStatus) -> None:
            statuses[node] = status

        try:
            _execute_graph(
                subgraph,
                self._operators,
                cache=self.cache,
                callback=record_status,
                nodes=targets,
            )
        except NodeExecutionError:
            # The callback already recorded FailedStatus.
            pass

        return statuses

    def delete_cache(self, nodes: Iterable[NodeId]) -> None:
        for node in nodes:
            self.cache.remove(node)


ExecutorTask = Callable[[EagerExecutor], Any]
TaskQueue = Queue[tuple[Future, ExecutorTask | None]]


class ExecutorWorker(Thread):
    def __init__(self, tasks: TaskQueue) -> None:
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
    def __init__(self, tasks: TaskQueue) -> None:
        self._tasks = tasks

    async def submit(self, process: ExecutorTask) -> Any:
        future = Future[Any]()
        self._tasks.put((future, process))
        return await asyncio.wrap_future(future)

    async def evaluate(self, snapshot: Snapshot, targets: Iterable[NodeId] | None = None) -> Evaluation:
        roots = None if targets is None else tuple(targets)
        return await self.submit(lambda executor: executor.evaluate(snapshot, roots))

    def delete_cache(self, nodes: Iterable[NodeId]) -> None:
        """Fire and forget. Tasks run in order, so this lands before any later evaluation."""
        nodes = tuple(nodes)
        self._tasks.put((Future(), lambda executor: executor.delete_cache(nodes)))


#################
# CONFIGURATION #
#################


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

############
# DOCUMENT #
############


class GraphDocument(QObject):
    """What gets saved: the script and the config graph."""

    edited = Signal()

    def __init__(
        self,
        config: EngineConfig | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent=parent)
        if config is None:
            config = EngineConfig("", Graph[NodeId, _NodeConfig]())
        self.script = QTextDocument(config.script, self)
        self.graph = ConfigGraphModel(config.graph, parent=self)

        for signal in (
            self.script.contentsChanged,
            self.graph.nodesAdded, 
            self.graph.nodesRemoved,
            self.graph.inletDataChanged,
            self.graph.linksAdded,
            self.graph.linksRemoved,
        ):
            signal.connect(self._notify_edited)

    def _notify_edited(self, *_args: object) -> None:
        self.edited.emit()

    def config(self) -> EngineConfig:
        return EngineConfig(self.script.toPlainText(), self.graph.toPlainGraph())

    def snapshot(self) -> Snapshot:
        return Snapshot(self.script.toPlainText(), copy_graph(self.graph.toPlainGraph()))


###########
# SESSION #
###########


class Scheduler(QObject):
    """Run one evaluation at a time and publish only up-to-date results."""

    started = Signal()
    finished = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        take_snapshot: Callable[[], Any],
        evaluate: Callable[[Any], Any],
        parent: QObject | None = None,
        delay: float = 1/60, # wait before running the evaluation
        cooldown: float = 0, # wait after running the evaluation before accepting new requests
    ) -> None:
        super().__init__(parent=parent)
        self._take_snapshot = take_snapshot
        self._evaluate = evaluate  # async
        self._delay = delay
        self._cooldown = cooldown
        self._dirty = False
        self._closed = False
        self._task: asyncio.Task | None = None

    def request(self, *_args: object) -> None:
        if self._closed:
            return
        self._dirty = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_event_loop().create_task(self._run())

    def close(self) -> None:
        self._closed = True

    async def _run(self) -> None:
        while self._dirty and not self._closed:
            await asyncio.sleep(self._delay)     # 0 = run right away
            if self._closed:
                return
            self._dirty = False
            try:
                self.started.emit()
                result = await self._evaluate(self._take_snapshot())
            except Exception as exc:
                if not self._closed:
                    self.failed.emit(format_error(exc))
            else:
                if not self._dirty and not self._closed:
                    self.finished.emit(result)
            await asyncio.sleep(self._cooldown)  # cool-down: merge further edits


class ExecutionSession(QObject):
    """Run a document: owns the worker, the scheduler and computed state."""

    statusChanged = Signal(str, bool)

    def __init__(self, document: GraphDocument, parent: QObject | None = None) -> None:
        super().__init__(parent=parent)
        self.document = document
        self.graph = ComputedGraphModel(document.graph, parent=self)
        self.operators = QStringListModel(self)
        self._closed = False
        self._current: NodeId | None = None

        tasks: TaskQueue = Queue()
        self._worker = ExecutorWorker(tasks)
        self._client = ExecutorClient(tasks)
        self._worker.start()

        self._scheduler = Scheduler(document.snapshot, self._evaluate, parent=self)
        self._scheduler.started.connect(self._report_started)
        self._scheduler.finished.connect(self._apply)
        self._scheduler.failed.connect(self._report_failure)

        graph = document.graph
        self._bindings = (
            (document.edited, self._scheduler.request),
            (graph.nodesRemoved, self._on_nodes_removed),
            (graph.inletDataChanged, self._on_inlet_data_changed),
            (graph.linksAdded, self._on_links_changed),
            (graph.linksRemoved, self._on_links_changed),
        )
        for signal, slot in self._bindings:
            signal.connect(slot)

    def _invalidate(self, nodes: Iterable[NodeName]) -> None:
        """Mark nodes and their descendants dirty and drop their cached results."""
        graph = self.document.graph.toPlainGraph()
        dirty = dirty_nodes(graph, (NodeId(str(name)) for name in nodes))
        if not dirty:
            return
        self._client.delete_cache(dirty)
        for node in dirty:
            self.graph.setStatus(node.id, DirtyStatus())

    def _on_inlet_data_changed(self, node: NodeName, *_args: object) -> None:
        self._invalidate([node])

    def _on_links_changed(self, links: tuple[DirectionalLinkId, ...]) -> None:
        self._invalidate(link[2] for link in links)

    def _on_nodes_removed(self, nodes: tuple[NodeName, ...]) -> None:
        # Downstream nodes were already invalidated when the node's links were removed.
        self._client.delete_cache(NodeId(str(node)) for node in nodes)

    def setCurrentNode(self, node: NodeName | None, *_args: object) -> None:
        """Execute the graph with the current node as the root; with no current node, execute nothing."""
        current = NodeId(str(node)) if node is not None else None
        if current == self._current:
            return
        self._current = current
        self._scheduler.request()

    async def _evaluate(self, snapshot: Snapshot) -> Evaluation:
        # The script is still loaded without a current node, so signatures stay available.
        current = self._current
        targets = (current,) if current in set(snapshot.graph.nodes()) else ()
        return await self._client.evaluate(snapshot, targets)

    def run(self) -> None:
        self._scheduler.request()

    def close(self) -> None:
        """Stop the worker. Waits for an evaluation that is already running."""
        if self._closed:
            return
        self._closed = True
        for signal, slot in self._bindings:
            signal.disconnect(slot)
        self._scheduler.close()
        self._worker.close()

    def _report_started(self) -> None:
        self.statusChanged.emit("Evaluating...", False)

    def _report_failure(self, message: str) -> None:
        self.statusChanged.emit(message, True)

    def _apply(self, result: Evaluation) -> None:
        self.operators.setStringList(
            sorted(handle.name for handle in result.signatures)
        )
        self.graph.setSignatures(result.signatures)

        for node_id in result.invalidated:
            self.graph.setStatus(node_id.id, DirtyStatus())

        error = result.error
        for node_id, status in result.statuses.items():
            self.graph.setStatus(node_id.id, status)
            if error is None and isinstance(status, FailedStatus):
                error = f"Execution stopped: {status.reason}"

        self.statusChanged.emit(self._summary(error), error is not None)

    def _summary(self, error: str | None) -> str:
        if error is not None:
            return error
        if self._current is None:
            return "Select a node to execute it"
        return "Graph executed successfully"




##########
# MODELS #
##########


class ConfigGraphModel(AbstractDAGModel):
    """Adapt a plain config graph to Qt. Holds only what gets saved.

    Make edits through this model so views receive notifications. The supplied
    graph is shared by reference and does not need to support observation.
    """

    def __init__(
        self,
        config_graph: Graph[NodeId, _NodeConfig]|None = None,
        parent: QObject | None = None
    ) -> None:
        super().__init__(parent=parent)
        self._config_graph = config_graph if config_graph is not None else Graph[NodeId, _NodeConfig]()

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

    def operator(self, node: NodeName) -> OperatorHandle:
        return self._config_graph.attributes(self._mapToSource(node))["__operator__"]

    def nodeHeaderData(self, node_name: NodeName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return f"{node_name}"
        return None

    def nodeColumnCount(self, node: NodeName) -> int:
        return 1 # operator

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if column == 0 and role == Qt.ItemDataRole.DisplayRole:
            return self.operator(node_name).name
        return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        node_id = self._mapToSource(node)
        inputs = self._config_graph.attributes(node_id)["kwargs"]
        linked_inlets = [link.inlet for link in self._config_graph.in_links(node_id)]
        yield from dict.fromkeys((*inputs, *linked_inlets))

    def inletHeaderData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return str(inlet)
            case _:
                return None

    def inletData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        inputs = self._config_graph.attributes(self._mapToSource(node))["kwargs"]
        match role:
            case Qt.ItemDataRole.DisplayRole:
                return str(inputs[inlet]) if inlet in inputs else self.EMPTY
            case Qt.ItemDataRole.EditRole:
                # Preserve explicitly assigned values, including None.
                return inputs[inlet] if inlet in inputs else self.EMPTY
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

    # UPDATE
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

    def _validateNewLink(self, link: DirectionalLinkId) -> None:
        # OVERRIDE: Validate a new link before adding it to the model.
        # so its possible to add links without existing inlets
        src, outlet, dst, _inlet = link
        if src not in self.nodes():
            raise ValueError(f"Source node {src!r} does not exist in the model.")
        if outlet not in self.outlets(src):
            raise ValueError(f"Outlet {outlet!r} does not exist for source node {src!r}.")
        if dst not in self.nodes():
            raise ValueError(f"Target node {dst!r} does not exist in the model.")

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
        config = self._config_graph.attributes(node_id)
        inputs = dict(config["kwargs"])
        previous_inlets = tuple(self.inlets(node))

        if value is self.EMPTY:
            inputs.pop(inlet, None)
        else:
            inputs[inlet] = value

        self._config_graph.set_attributes(
            node_id,
            _NodeConfig(__operator__=config["__operator__"], kwargs=inputs),
        )
        if tuple(self.inlets(node)) != previous_inlets:
            self.inletsReset.emit(node)
        self.inletDataChanged.emit(node, (inlet,), [])
        return True

    def setNodeData(self, node: NodeName, column: int, value: Any, role: int=Qt.ItemDataRole.EditRole) -> bool:
        return False


class ComputedGraphModel(AbstractDAGModel):
    """Proxy that adds signatures and execution statuses to a config model.

    Edits are delegated to the source. Computed state lives only here.
    """

    def __init__(self, source: ConfigGraphModel, parent: QObject | None = None) -> None:
        super().__init__(parent=parent)
        self._source = source
        self._catalog: dict[OperatorHandle, OperatorSignature] = {}
        self._signatures: dict[NodeName, OperatorSignature | None] = {}
        self._statuses: dict[NodeName, NodeStatus] = {}
        self._nodes_being_added: tuple[NodeName, ...] = ()
        self._nodes_being_removed: tuple[NodeName, ...] = ()
        # Last inlet list per node, to tell whether a source reset matters here.
        self._inlet_names: dict[NodeName, tuple[InletName, ...]] = {
            node: tuple(source.inlets(node)) for node in source.nodes()
        }

        # Bound methods, so Qt disconnects them when the proxy is destroyed.
        source.nodesAboutToBeAdded.connect(self._before_add_nodes)
        source.nodesAdded.connect(self._after_add_nodes)
        source.nodesAboutToBeRemoved.connect(self._before_remove_nodes)
        source.nodesRemoved.connect(self._after_remove_nodes)
        source.linksAboutToBeAdded.connect(self._before_add_links)
        source.linksAdded.connect(self._after_add_links)
        source.linksAboutToBeRemoved.connect(self._before_remove_links)
        source.linksRemoved.connect(self._after_remove_links)
        source.inletsReset.connect(self._on_inlets_reset)
        source.inletDataChanged.connect(self._on_inlet_data_changed)

    # FORWARDING
    def _before_add_nodes(self, nodes: Iterable[NodeName]) -> None:
        self._nodes_being_added = tuple(nodes)
        self._beginAddNodes(list(self._nodes_being_added))

    def _after_add_nodes(self, *_args: object) -> None:
        for node in self._nodes_being_added:
            self._signatures[node] = self._catalog.get(self._source.operator(node))
            self._inlet_names[node] = tuple(self.inlets(node))
        self._endAddNodes()

    def _before_remove_nodes(self, nodes: Iterable[NodeName]) -> None:
        self._nodes_being_removed = tuple(nodes)
        self._beginRemoveNodes(self._nodes_being_removed)

    def _after_remove_nodes(self, *_args: object) -> None:
        for node in self._nodes_being_removed:
            self._signatures.pop(node, None)
            self._statuses.pop(node, None)
            self._inlet_names.pop(node, None)
        self._endRemoveNodes()

    def _before_add_links(self, links: Iterable[DirectionalLinkId]) -> None:
        self._beginAddLinks(links)

    def _after_add_links(self, *_args: object) -> None:
        self._endAddLinks()

    def _before_remove_links(self, links: Iterable[DirectionalLinkId]) -> None:
        self._beginRemoveLinks(links)

    def _after_remove_links(self, *_args: object) -> None:
        self._endRemoveLinks()

    def _on_inlets_reset(self, node: NodeName) -> None:
        inlets = tuple(self.inlets(node))
        if inlets != self._inlet_names.get(node):
            self._inlet_names[node] = inlets
            self.inletsReset.emit(node)

    def _on_inlet_data_changed(self, node: NodeName, inlets: Any, roles: Any) -> None:
        self._statuses.pop(node, None)
        self.inletDataChanged.emit(node, inlets, roles)
        self.nodesDataChanged.emit([node], [1], [])

    # COMPUTED STATE, written by the session
    def setSignatures(
        self, signatures: Mapping[OperatorHandle, OperatorSignature]
    ) -> None:
        self._catalog = dict(signatures)
        for node in list(self.nodes()):
            signature = self._catalog.get(self._source.operator(node))
            if self._signatures.get(node) == signature:
                continue
            self._beginResetInlets(node)
            self._signatures[node] = signature
            self._statuses.pop(node, None)
            self._inlet_names[node] = tuple(self.inlets(node))
            self._endResetInlets()
            self.nodesDataChanged.emit([node], [0, 1], [])

    def setStatus(self, node: NodeName, status: NodeStatus) -> bool:
        if node not in self.nodes():
            return False
        self._statuses[node] = status
        self.nodesDataChanged.emit([node], [1], [])
        return True

    # READS that add computed information
    def nodeColumnCount(self, node: NodeName) -> int:
        return 2 # Two columns: operator and status

    def nodeData(self, node: NodeName, column: int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:

        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        return self._source.nodeData(node, 0, role)
                    
                    case Qt.ItemDataRole.EditRole:
                        return self._source.nodeData(node, 0, role)
        
            case 1:
                status = self._statuses.get(node, DirtyStatus())
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        match status:
                            case FailedStatus():
                                return f"💥{type(status.reason).__name__}: {status.reason}"
                            case RunningStatus():
                                return "🧠 running..."
                            case SucceededStatus():
                                return f"✨ {status.value!r}"
                            case DirtyStatus():
                                return "🕸️"
                            
                    case Qt.ItemDataRole.EditRole:
                        return status
                        # match status:
                        #     case FailedStatus():
                        #         return f"💥{type(status.reason).__name__}: {status.reason}"
                        #     case RunningStatus():
                        #         return "🧠 running..."
                        #     case SucceededStatus():
                        #         return f"✨ {status.value!r}"
                        #     case DirtyStatus():
                        #         return "🕸️"
                            
                    case Qt.ItemDataRole.ForegroundRole:
                        match status:
                            case FailedStatus():
                                return Qt.GlobalColor.red
                            case RunningStatus():
                                return Qt.GlobalColor.yellow

        return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        signature = self._signatures.get(node)
        declared = signature.inlets if signature is not None else {}
        yield from dict.fromkeys((*declared, *self._source.inlets(node)))

    def inletData(self, node: NodeName, inlet: InletName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        signature = self._signatures.get(node)
        spec = signature.inlets.get(inlet) if signature is not None else None

        if role == InspectorRoles.DataTypeRole:
            return spec.annotation if spec is not None else None
        if role == InspectorRoles.DefaultValueRole:
            return spec.default if spec is not None else Parameter.empty

        value = self._source.inletData(node, inlet, role)
        if role != Qt.ItemDataRole.EditRole or value is not self.EMPTY or spec is None:
            return value

        # Nothing assigned: offer the declared default to the editor.
        if spec.default is not Parameter.empty:
            return spec.default
        if spec.annotation in (str, int, float, bool):
            return spec.annotation()
        return self.EMPTY

    # DELEGATION
    def nodes(self) -> Iterable[NodeName]:
        return self._source.nodes()

    def nodeHeaderData(self, node: NodeName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        return self._source.nodeHeaderData(node, role)

    def inletHeaderData(self, node: NodeName, inlet: InletName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        return self._source.inletHeaderData(node, inlet, role)

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return self._source.outlets(node)

    def outletData(self, node: NodeName, outlet: OutletName, role: int) -> Any:
        return self._source.outletData(node, outlet, role)

    def inLinks(self, target_node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        return self._source.inLinks(target_node, inlet)

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        return self._source.outLinks(source_node, outlet)

    def links(self) -> Iterable[DirectionalLinkId]:
        return self._source.links()

    def addNode(self, handle: OperatorHandle) -> NodeName:
        return self._source.addNode(handle)

    def removeNodes(self, nodes: Iterable[NodeName]) -> bool:
        return self._source.removeNodes(nodes)

    def addLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        links = tuple(links)
        # Check against this model's inlets, which include the declared ones the source doesn't know.
        for link in links:
            self._validateNewLink(link)
        return self._source.addLinks(links)

    def removeLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        return self._source.removeLinks(links)

    def setInletData(self, node: NodeName, inlet: InletName, value: Any, role: int) -> bool:
        return self._source.setInletData(node, inlet, value, role)

    def setNodeData(self, node: NodeName, column: int, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        return False



########
# VIEW #
########
from qdageditor5.views.node_data_viewer import NodeDataViewerDelegate
from myqtx.widgets import DisplayWidget
from graphcook.core.execution_status import SucceededStatus, FailedStatus, DirtyStatus, RunningStatus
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
                ...

    def setModelData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        pass

    def destroyEditor(self, editor: QWidget) -> None:
        editor.setParent(None)  # leave the layout at once, deleteLater is deferred
        editor.deleteLater()

class EngineView(QWidget):
    def __init__(self) -> None:
        super().__init__()

        # model
        self._session: ExecutionSession | None = None
        self._graphselection: GraphSelectionModel | None = None
        self._empty_script = QTextDocument(self)

        # views
        self.script_edit = ScriptEditAdvanced()
        self.script_edit.setDocument(self._empty_script)

        self.operators_view = QListView()

        self.graph_edit = GraphViewWithInspector()
        self.graph_edit.setFrameShape(QFrame.Shape.NoFrame)
        self.graph_edit.nodeRequested.connect(self.open_new_node_dialog)
        self.graph_edit.linkRequested.connect(self._add_link)

        self.output_viewer = NodeDataViewer()
        self.output_viewer.setDelegate(EagerNodeDataDelegate())
        self.output_viewer.setDisplayColumn(1)

        self.statusbar = QStatusBar()
        self.log_view = LogView()
        self.console = PythonConsole()

        self.resize(1300, 700)
        self._simple_layout()

    def session(self) -> ExecutionSession | None:
        return self._session

    def setSession(self, session: ExecutionSession | None) -> None:
        """Rebind the view without closing the previously attached session."""
        if session is self._session:
            return

        self._detach_session()
        self._session = session
        self._show_session(session)
        if session is not None:
            self._attach_session(session)

    def _detach_session(self) -> None:
        if self._session is not None:
            self._session.statusChanged.disconnect(self._show_status)

        previous_selection = self._graphselection
        self._setSelectionModel(None)
        if previous_selection is not None:
            previous_selection.deleteLater()

    def _show_session(self, session: ExecutionSession | None) -> None:
        """Point every widget at the session's models, or clear them when there is none."""
        document = session.document if session is not None else None
        graph = session.graph if session is not None else None

        self.statusbar.clearMessage()
        self.statusbar.setStyleSheet("")
        self.console.reset(
            {"document": document, "session": session} if session is not None else None
        )

        self.script_edit.setDocument(document.script if document is not None else self._empty_script)
        self.operators_view.setModel(session.operators if session is not None else None)
        self.graph_edit.setModel(graph)
        self.graph_edit.inspector.setModel(graph)
        self.output_viewer.setModel(graph)

    def _attach_session(self, session: ExecutionSession) -> None:
        # Replace the views' automatic selections with one shared selection.
        default_selections = (
            self.graph_edit.inspector.selectionModel(), self.output_viewer.selectionModel(),
        )
        selection = GraphSelectionModel(session.graph, parent=self)
        self._setSelectionModel(selection)
        for default_selection in default_selections:
            if default_selection is not None:
                default_selection.deleteLater()

        session.statusChanged.connect(self._show_status)
        selection.currentNodeChanged.connect(session.setCurrentNode)
        session.setCurrentNode(selection.currentNode())
        session.run()

    def _setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        self._graphselection = selection_model
        self.graph_edit.setSelectionModel(self._graphselection)
        self.graph_edit.inspector.setSelectionModel(self._graphselection)
        self.output_viewer.setSelectionModel(self._graphselection)

    def statusBar(self):
        return self.statusbar

    def _docking_layout(self):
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

    def _simple_layout(self):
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
        if self._session is not None:
            self._session.graph.addLinks([(source, outlet, target, inlet)])

    def open_new_node_dialog(self, scene_pos: QPointF, source: object) -> None:
        session = self._session
        if session is None:
            return
        dialog = SelectionDialog(session.operators, self)
        try:
            if (
                dialog.exec() == SelectionDialog.DialogCode.Accepted
                and self._session is session
            ):
                selected_index = dialog.selected_index()
                operator_name = selected_index.data(Qt.ItemDataRole.EditRole)
                operator_handle = OperatorHandle(operator_name)
                new_node = session.graph.addNode(operator_handle)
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


if __name__ == "__main__":
    import sys
    from qtpy.QtWidgets import QApplication
    from myqtx.widgets.abstract_document_window import AbstractDocumentWindow


    class MainWindow(AbstractDocumentWindow[GraphDocument]):
        file_filter = "GraphCook documents (*.cook.json)"

        def sizeHint(self) -> QSize:
            return QSize(1400, 950)

        def deserializeDocumentModel(self, data: bytes | None) -> GraphDocument:
            if data is None:
                return GraphDocument()
            config = EngineConfig.from_dict(json.loads(data.decode("utf-8")))
            return GraphDocument(config)

        def createDocumentView(self, document: GraphDocument) -> EngineView:
            view = EngineView()
            session = ExecutionSession(document, parent=view)
            try:
                view.setSession(session)
            except Exception:
                session.close()
                view.deleteLater()
                raise
            return view

        def serializeDocumentModel(self, document: GraphDocument) -> bytes:
            return json.dumps(
                document.config().asdict(), indent=2, ensure_ascii=False
            ).encode("utf-8")

        def destroyDocumentModel(self, document: GraphDocument) -> None:
            document.deleteLater()

        def destroyDocumentView(self, view: QWidget) -> None:
            if isinstance(view, EngineView):
                session = view.session()
                view.setSession(None)
                if session is not None:
                    session.close()
            view.deleteLater()

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    settings = QSettings(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        "BABLab",
        "GraphCook",
    )
    window = MainWindow(settings=settings)
    window.setWindowTitle("GraphCook")
    window.restoreSession()
    window.show()

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()