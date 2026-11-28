from abc import abstractmethod
import asyncio
from copy import copy
from dataclasses import dataclass
from inspect import Parameter
from textwrap import dedent
from typing import Any, Callable, Iterable, Mapping, Iterable, Literal, Any, cast

from threading import Thread
from queue import Queue
import concurrent.futures
import json
import logging
import os
from tempfile import NamedTemporaryFile
from xml.dom.minidom import Document

from unique_names_generator import get_random_name
from graphcook.core.changes import ObservableValue
from qasync import QEventLoop, asyncSlot

from qtpy.QtCore import QAbstractListModel, QModelIndex, QPointF, QTimer, Qt, QObject
from qtpy.QtCore import QSettings, QStringListModel
from qtpy.QtCore import Qt
from qtpy.QtCore import Signal, Slot
from qtpy.QtGui import QTextDocument
from qtpy.QtGui import QAction, QCloseEvent, QTextCursor
from qtpy.QtWidgets import QAbstractScrollArea, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QListView, QMenuBar, QSizePolicy, QSplitter, QStackedLayout, QStackedWidget, QStatusBar, QTabWidget, QVBoxLayout, QWidget
from qtpy.QtWidgets import QDockWidget, QMainWindow, QSplitter
from qtpy.QtWidgets import QMenu, QMessageBox, QPlainTextEdit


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

from qdageditor5.views.node_inspector_view import NodeInspectorView
from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.directional_graph_view_5 import DirectionalGraphView5

from myqtx.widgets.displaywidget import DisplayWidget
from myqtx.selection_dialog_view import SelectionDialog
from QtScriptEditorAdvanced import ScriptEditAdvanced

from graphcook.observable_graph import GraphChange, ObservableGraph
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

worker_logger = logging.getLogger("graphcook.worker")
from myutils.source_diff import ast_functions_diff, FunctionsDiff
from qtpy.QtGui import QContextMenuEvent

from rich.console import Console
from rich.markup import escape

console = Console(stderr=True, force_terminal=True)
from typing import TypedDict, Any, Callable

class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


class Executor:
    def __init__(self)->None:
        # internal state?
        self._source: str = "" # hold the current script to compare against new submissions
        self.operators: dict[OperatorHandle, Callable] = dict()
        self.signatures: dict[OperatorHandle, OperatorSignature] = dict()
        self.cache = MemoryCache[NodeId, Any]()

        # computed
        self.node_statuses: dict[NodeId, NodeStatus] = dict()

    def execute_script(
        self, script: str
    ) -> dict[OperatorHandle, OperatorSignature]:
        try:
            operators = _execute_provider(script)
            changes = ast_functions_diff(self._source, script)
            signatures: dict[OperatorHandle, OperatorSignature] = {}

            for handle, func in operators.items():
                previous = self.signatures.get(handle)
                revision = previous.revision if previous is not None else 0

                if previous is not None and handle.name in changes.changed:
                    revision += 1

                signatures[handle] = OperatorSignature.from_func(
                    func, revision=revision
                )
        except Exception:
            self.operators.clear()
            self.signatures.clear()
            raise

        self._source = script
        self.operators = operators
        self.signatures = signatures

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
                self.operators,
                cache=self.cache,
                callback=record_status,
            )
        except NodeExecutionError:
            # The callback already recorded FailedStatus.
            # Nodes not reached remain DirtyStatus.
            pass

        self.node_statuses = statuses
        return statuses


from graphcook.core.graph import descendants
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
        self.executor: Executor = Executor()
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
    def __init__(self, tasks: Queue[tuple[Future, Callable[[Executor], Any]]])->None:
        super().__init__()
        self._tasks = tasks

    def run(self) -> None:
        executor = Executor()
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
    def __init__(self, tasks: Queue[tuple[Future, Callable[[Executor], Any]]]) -> None:
        self._tasks = tasks

    async def submit(self, process: Callable[[Executor], Any]) -> Any:
        future = Future[Any]()
        self._tasks.put((future, process))
        return await asyncio.wrap_future(future)

    async def execute_script(self, new_script: str) -> dict[OperatorHandle, OperatorSignature]:
        def execute(
            executor: Executor,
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
from typing import TypedDict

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

from pathlib import Path
from typing import Self


class FileChangedError(RuntimeError):
    """The destination differs from the last opened or saved version."""


@dataclass(frozen=True)
class FileStamp:
    st_mtime_ns: int
    st_size: int

    @classmethod
    def from_stat(cls, stat: os.stat_result) -> Self:
        return cls(stat.st_mtime_ns, stat.st_size)


def write_bytes_atomic(path: Path, contents: bytes) -> FileStamp:
    """Replace a file only after its complete contents have been written."""
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
            stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
        temporary_path.replace(path)
        return stamp
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


class DocumentModel(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._path: Path | None = None
        self._file_stamp: FileStamp | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def file_stamp(self) -> FileStamp | None:
        return self._file_stamp

    def restore_file_binding(self, path: Path | None, stamp: FileStamp | None) -> None:
        """Restore the remembered baseline without reading today's file."""
        self._path = path.resolve() if path is not None else None
        self._file_stamp = stamp if path is not None else None

    @classmethod
    def open(cls, path: str | Path) -> Self:
        path = Path(path).resolve()
        with path.open("rb") as stream:
            contents = stream.read()
            stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
        document = cls.deserialize(contents)
        document.restore_file_binding(path, stamp)
        return document

    def save(self, *, force: bool = False) -> None:
        if self._path is None:
            raise ValueError("Document has no path; use save_as() first.")

        self.save_as(self._path, force=force)

    def save_as(self, path: str | Path, *, force: bool = False) -> None:
        """Write the document, requiring force if the file's stamp has changed.

        Compare stamps before writing. This does not lock the file
        against concurrent writers. Update the path and baseline only on success.
        """
        path = Path(path).resolve()
        contents = self.serialize()
        if not force:
            try:
                current_stamp = FileStamp.from_stat(path.stat())
            except FileNotFoundError:
                current_stamp = None
            expected_stamp = self._file_stamp if path == self._path else None
            if current_stamp != expected_stamp:
                raise FileChangedError(
                    f"The file '{path}' has changed externally."
                )
        written_stamp = write_bytes_atomic(path, contents)
        self.restore_file_binding(path, written_stamp)

    def serialize(self) -> bytes:
        """Encode this document's content."""
        raise NotImplementedError

    @classmethod
    def deserialize(cls, contents: bytes) -> Self:
        """Decode content and construct a new document."""
        raise NotImplementedError


class DocumentSession[DocumentT: DocumentModel]:
    """Store a JSON document and its file binding between app launches."""

    def __init__(self, document_type: type[DocumentT], path: str | Path) -> None:
        self._document_type = document_type
        self._path = Path(path)

    def save(self, document: DocumentT) -> None:
        stamp = document.file_stamp
        session = {
            "session_version": 1,
            "document": json.loads(document.serialize()),
            "file_path": str(document.path) if document.path is not None else None,
            "file_stamp": {
                "mtime_ns": stamp.st_mtime_ns,
                "size": stamp.st_size,
            } if stamp is not None else None,
        }
        contents = json.dumps(session, indent=2, ensure_ascii=False).encode("utf-8")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(self._path, contents)

    def restore(self) -> DocumentT | None:
        """Return the saved document, or None if no session file exists."""
        try:
            contents = self._path.read_bytes()
        except FileNotFoundError:
            return None

        session = json.loads(contents)
        if (
            not isinstance(session, dict)
            or type(session.get("session_version")) is not int
            or session["session_version"] != 1
        ):
            raise ValueError("Unsupported session format.")
        file_path = session.get("file_path")
        if file_path is not None and (not isinstance(file_path, str) or not file_path):
            raise ValueError("Invalid session document path.")
        path = Path(file_path).resolve() if file_path is not None else None

        stamp_data = session.get("file_stamp")
        stamp = None
        if stamp_data is not None:
            if (
                path is None or not isinstance(stamp_data, dict)
                or type(stamp_data.get("mtime_ns")) is not int
                or type(stamp_data.get("size")) is not int
                or stamp_data["size"] < 0
            ):
                raise ValueError("Invalid session file stamp.")
            stamp = FileStamp(stamp_data["mtime_ns"], stamp_data["size"])

        document = self._document_type.deserialize(
            json.dumps(session["document"]).encode("utf-8"),
        )
        document.restore_file_binding(path, stamp)
        return document


class DocumentActions(QObject):
    """File actions for a document, with dialogs parented to the host widget.

    The host handles documentOpened to display the new document and retire the
    previous one. Binding a document here does not close or take ownership of it.
    Optional application settings persist the five most recently opened/saved files.
    """

    documentOpened = Signal(object)  # DocumentModel
    documentSaved = Signal(object)  # DocumentModel
    errorOccurred = Signal(str)

    def __init__(
        self,
        document_type: type[DocumentModel],
        parent: QWidget | None = None,
        *,
        file_filter: str = "All Files (*)",
        settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self._document_type = document_type
        self._dialog_parent = parent
        self._file_filter = file_filter
        self._settings = settings
        self._recent_files: list[str] = (
            settings.value("recentFiles", [], type=list)[:5]
            if settings is not None else []
        )
        self._document: DocumentModel | None = None

        self.open_action = QAction("Open...", self)
        self.open_recent_menu = QMenu("Open Recent", parent)
        self.open_recent_menu.aboutToShow.connect(self._populate_recent_files_menu)
        self._populate_recent_files_menu()
        self.save_action = QAction("Save", self)
        self.save_as_action = QAction("Save As...", self)
        self.open_action.triggered.connect(self.open)
        self.save_action.triggered.connect(self.save)
        self.save_as_action.triggered.connect(self.save_as)
        self.setDocument(None)

    def document(self) -> DocumentModel | None:
        return self._document

    def setDocument(self, document: DocumentModel | None) -> None:
        if document is not None and not isinstance(document, self._document_type):
            raise TypeError(f"Expected {self._document_type.__name__} or None")
        self._document = document
        self.save_action.setEnabled(document is not None)
        self.save_as_action.setEnabled(document is not None)

    @Slot()
    def open(self) -> bool:
        filename, _ = QFileDialog.getOpenFileName(
            self._dialog_parent, "Open", "", self._file_filter,
        )
        if not filename:
            return False
        return self.open_file(filename)

    def open_file(self, path: str | Path) -> bool:
        """Open a chosen path through the same flow as the file dialog."""
        try:
            document = self._document_type.open(path)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not open file: {exc}")
            return False
        self.setDocument(document)
        self._remember_file(document.path)
        self.documentOpened.emit(document)
        return True

    def _remember_file(self, path: Path | None) -> None:
        if path is None:
            return
        filename = str(path.resolve())
        path_key = os.path.normcase(filename)
        previous = [
            existing for existing in self._recent_files
            if os.path.normcase(existing) != path_key
        ]
        self._recent_files = [filename, *previous][:5]
        self.open_recent_menu.setEnabled(True)
        if self._settings is not None:
            self._settings.setValue("recentFiles", self._recent_files)
            self._settings.sync()

    def _populate_recent_files_menu(self) -> None:
        self.open_recent_menu.clear()
        self.open_recent_menu.setEnabled(bool(self._recent_files))
        for filename in self._recent_files:
            action = self.open_recent_menu.addAction(filename)
            action.triggered.connect(
                lambda checked=False, path=filename: self.open_file(path)
            )

    @Slot()
    def save(self) -> bool:
        document = self._document
        if document is None:
            return False
        if document.path is None:
            return self.save_as()
        try:
            try:
                document.save()
            except FileChangedError as exc:
                answer = QMessageBox.question(
                    self._dialog_parent,
                    "File changed externally",
                    f"{exc}\n\nOverwrite it with this document?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes or self._document is not document:
                    return False
                document.save(force=True)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not save file: {exc}")
            return False
        self._remember_file(document.path)
        self.documentSaved.emit(document)
        return True

    @Slot()
    def save_as(self) -> bool:
        document = self._document
        if document is None:
            return False
        filename, _ = QFileDialog.getSaveFileName(
            self._dialog_parent, "Save As",
            str(document.path) if document.path is not None else "",
            self._file_filter,
        )
        # A modal dialog can process events that switch the active document.
        if not filename or self._document is not document:
            return False
        try:
            # The save dialog confirms replacement of an existing destination.
            document.save_as(filename, force=True)
        except Exception as exc:
            self.errorOccurred.emit(f"Could not save file: {exc}")
            return False
        self._remember_file(document.path)
        self.documentSaved.emit(document)
        return True


class EngineDocument(DocumentModel):
    scriptStatusChanged = Signal(str, bool)
    graphStatusChanged = Signal(str, bool)

    def __init__(self,
        script: str,
        graph: Graph[NodeId, _NodeConfig],
        parent: QObject|None = None
    ) -> None:
        super().__init__(parent=parent)
        self._closed = False
        self._executing = False
        self._operator_signatures: dict[
            OperatorHandle, OperatorSignature
        ] = {}

        # async client worker setup
        self._tasks: Queue[tuple[Future, Callable[[Executor], Any]]] = Queue()
        self.worker = ExecutorWorker(self._tasks)
        self.client = ExecutorClient(self._tasks)

        # models
        self.script = QTextDocument(script, self)
        self.operators = QStringListModel(self)

        self.worker.start()
        self.graph = EagerGraphModel(graph, parent=self)

        # Graph Execution Scheduler
        class Scheduler(QObject):
            def __init__(self, parent: QObject|None = None):
                super().__init__(parent=parent)

        self._script_pending = False
        self._graph_pending = False
        self._draining = False
        self._script_valid = False

        self._execution_timer = QTimer(self)
        self._execution_timer.setSingleShot(True)
        self._execution_timer.setInterval(1000//60)
        self._execution_timer.timeout.connect(self._drain_execution)

        self.script.contentsChanged.connect(self.request_script_execution)
        self.graph.nodesDataChanged.connect(lambda nodes, columns, roles: 
            self.request_graph_execution() if 0 in columns else None)

        for signal in (
            self.graph.nodesAdded,
            self.graph.nodesRemoved,
            self.graph.inletDataChanged,
            self.graph.linksAdded,
            self.graph.linksRemoved,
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
        return self.graph.addNode(handle, signature)

    def _handle_client_changes(self, changes):
        if operator_changes:=changes.get("operators", dict):
            fut = self.client.get_operators()
            def refresh_operator_model(oparetos: dict):
                self.operators.setStringList([op["name"] for op in oparetos.values()])

            fut.add_done_callback(lambda f: (
                self._operator_signatures.update({
                    op.handle: op.signature 
                    for op in f.result()
                }),
                refresh_operator_model({op.handle: {"name": op.signature.name} for op in f.result()})
            ))

        if graph_changes:=changes.get("graph", dict):
            if node_changes:=graph_changes.get("nodes", dict):
                print(node_changes)

            if link_changes:=graph_changes.get("links", dict):
                print(link_changes)

    @asyncSlot()
    async def execute_script(self) -> None:
        if self._closed or self._executing:
            return

        self._executing = True
        self.scriptStatusChanged.emit("Evaluating script...", False)

        try:
            signatures = await self.client.execute_script(
                self.script.toPlainText()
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
            self.graph.refreshOperatorSignatures({})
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
            self.graph.refreshOperatorSignatures(signatures)

                
        finally:
            self._executing = False

    @asyncSlot()
    async def execute_graph(self) -> None:
        if self._closed or self._executing:
            return

        self._executing = True
        self.graphStatusChanged.emit("Executing graph...", False)

        try:
            compute_graph = self.graph.toPlainGraph()
            statuses = await self.client.execute_graph(compute_graph)

            # Edits made during execution belong to the next snapshot.
            if self._closed or self._script_pending or self._graph_pending:
                return

            for node_id, status in statuses.items():
                node = self.graph._mapFromSource(node_id)
                if node in self.graph.nodes():
                    self.graph.updateNodeStatus(node, status)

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
        return cls(script=config.script, graph=config.graph)

    def serialize(self) -> bytes:
        config = EngineConfig(self.script.toPlainText(), self.graph.toPlainGraph())
        return json.dumps(config.asdict(), indent=2, ensure_ascii=False).encode("utf-8")


from qdageditor5.views.node_inspector_view import NodeInspectorView
from qdageditor5.views.node_data_viewer import NodeDataViewer
from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.directional_graph_view_5 import DirectionalGraphView5


from myqtx.selection_dialog_view import SelectionDialog
from myqtx.logview import LogView

from qtpy.QtCore import (
    QEvent, 
    QObject, 
    Qt, 
    Signal, 
    SignalInstance,
    Slot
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

import PySide6QtAds as ads
class Window(QWidget):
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

        self.graph_edit = DirectionalGraphView5()
        self.graph_edit.setFrameShape(QFrame.Shape.NoFrame)
        self.graph_edit.requestNode.connect(self.open_new_node_dialog)
        self.graph_edit.requestLink.connect(self._add_link)

        self.inspector = NodeInspectorView()
        self.inspector.setFrameShape(QFrame.Shape.NoFrame)

        self.output_viewer = NodeDataViewer()
        self.output_viewer.setDisplayColumn(1)

        self.statusbar = QStatusBar()

        # setup logging
        self.log_view = LogView()

        self.resize(1300, 700)
        self.__simple_layout()
        self._update_model_enabled()

    def model(self) -> EngineDocument | None:
        return self._engine_model

    def setModel(self, model: EngineDocument | None) -> None:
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

        self.script_edit.setDocument(model.script if model is not None else self._empty_script)
        self.operators_view.setModel(model.operators if model is not None else None)
        graph = model.graph if model is not None else None
        self.graph_edit.setModel(graph)
        self.inspector.setModel(graph)
        self.output_viewer.setModel(graph)

        if model is not None:
            # Replace the views' automatic selections with one shared selection.
            default_selections = (
                self.inspector.selectionModel(), self.output_viewer.selectionModel(),
            )
            self._setSelectionModel(GraphSelectionModel(model.graph, parent=self))
            for selection in default_selections:
                if selection is not None:
                    selection.deleteLater()

            self._model_connections = [
                (self._execute_script_action.triggered, model.request_script_execution),
                (self._execute_graph_action.triggered, model.request_graph_execution),
                (model.scriptStatusChanged, self._show_status),
                (model.graphStatusChanged, self._show_status),
            ]
            for signal, slot in self._model_connections:
                signal.connect(slot)
        self._update_model_enabled()

    def _setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        self.graphselection = selection_model
        self.graph_edit.setSelectionModel(self.graphselection)
        self.inspector.setSelectionModel(self.graphselection)
        self.output_viewer.setSelectionModel(self.graphselection)

    def _update_model_enabled(self) -> None:
        enabled = self._engine_model is not None
        for action in (
            self._execute_script_action, self._execute_graph_action,
        ):
            action.setEnabled(enabled)
        for widget in (
            self.script_edit, self.operators_view, self.graph_edit,
            self.inspector, self.output_viewer,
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
        self.setModel(document)
        if previous is not None:
            previous.close()
        document.request_script_execution()

    @Slot(object)
    def _document_saved(self, document: DocumentModel) -> None:
        self._show_status(f"Saved {document.path}", False)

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
        self.inspector_dock = _create_dock(
            "Inspector", "inspector", self.inspector,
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

        inspector_area = self.dock_manager.addDockWidget(
            ads.RightDockWidgetArea,
            self.inspector_dock,
            graph_area,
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
        # Simple Layout
        splitter = QSplitter()
        left_area = QTabWidget()
        left_area.addTab(self.script_edit, "Script")
        graph_with_inspector = QWidget()
        grid_layout = QGridLayout()
        grid_layout.setContentsMargins(0, 0, 0, 0)
        grid_layout.addWidget(self.graph_edit, 0, 0)
        grid_layout.addWidget(
            self.inspector,
            0, 0,
            alignment=Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight
        )
        graph_with_inspector.setLayout(grid_layout)
        left_area.addTab(graph_with_inspector, "Graph")
        left_area.setCurrentWidget(graph_with_inspector)
        right_area = QTabWidget()
        right_area.addTab(self.output_viewer, "Output")
        
        splitter.addWidget(left_area)
        splitter.addWidget(right_area)
        splitter.setSizes([self.width() // 2, self.width() // 2])
        main_layout = QVBoxLayout()
        main_layout.setMenuBar(self.menuBar())
        main_layout.addWidget(splitter)
        main_layout.addWidget(self.log_view)
        self.setLayout(main_layout)
        # self.setCentralWidget(main_layout)

    def _add_link(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        if self._engine_model is not None:
            self._engine_model.graph.addLinks([(source, outlet, target, inlet)])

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
        self.setModel(None)
        if model is not None:
            model.close()
        self.log_view.setLogger(None)
        event.accept()


if __name__ == "__main__":
    import sys
    from qtpy.QtWidgets import QApplication

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    settings = QSettings(
        QSettings.Format.IniFormat, QSettings.Scope.UserScope, "BABLab", "GraphCook",
    )
    session_path = Path(settings.fileName()).with_name("async_eager_qdageditor2.session.json")
    session = DocumentSession(EngineDocument, session_path)
    editor = Window(session=session, settings=settings)
    model = None
    try:
        model = session.restore()
    except Exception as error:
        print(f"Failed to restore session: {error}", file=sys.stderr)

    if model is None:
        model = EngineDocument(
            dedent("""\
                def the_name():
                    return "Mása"

                def the_greeting():
                    return "Hey!"

                def hello_world(name:str, greeting:str="Hello"):
                    return f"{greeting}, {name}!"
            """),
            Graph[NodeId, _NodeConfig](),
        )

    editor.setModel(model)
    model.request_script_execution()

    editor.show()
    editor.graph_edit.centerNodes()
    # loop.call_soon(editor.submit_execute_script)
    with loop:
        try:
            loop.run_forever()
        finally:
            editor.close()
            model.close()



