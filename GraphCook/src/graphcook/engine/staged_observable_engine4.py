from __future__ import annotations
import sys
import time
from collections import OrderedDict
from collections.abc import Iterator
from types import ModuleType
from typing import Callable, Iterable, Mapping, Self, TypedDict, Any
from threading import Event, Thread, Lock, current_thread
import inspect
from dataclasses import dataclass, field

from myutils.relations import ManyToOneRelation
from myutils.source_diff import ast_functions_diff
import networkx as nx
from psygnal import Signal, SignalGroup
from ..core.graph import GraphProtocol, Link

from ..core.execution_status import (
    ExecutionStatus, 
    SucceededStatus,
    DirtyStatus, 
    RunningStatus, 
    FailedStatus
)


from ..core.cache import MemoryCache

EMPTY = inspect.Parameter.empty
OPERATOR_ATTRIBUTE = "__operator__"


class nodemethod(staticmethod):
    """Expose a static method to the inspector as (session, node, ctx, *, ...inputs)."""


############
# PROVIDER #
############

# utils
def __simple_execute_script(script: str) -> dict[str, Callable]:
    namespace:dict[str, Any] = {}
    exec(script, namespace)
    new_functions = {
        k: v 
        for k, v in namespace.items()
        if callable(v)
    }
    return new_functions

def _execute_script(script: str, *, name: str = "<script>") -> dict[str, Callable]:
    """Run a script and collect the callables it exposes as operators.

    With `__all__`, exactly the listed names are exposed. Without it, the
    public callables defined in the script itself are exposed.

    Raises:
        Exception: whatever the script raises, or ValueError for a bad `__all__`.
    """
    module = ModuleType(name)
    module.__package__ = ""
    namespace: dict[str, Any] = module.__dict__
    namespace["nodemethod"] = nodemethod
    exec(compile(script, name, "exec"), namespace)

    callables = {key: value for key, value in namespace.items() if callable(value)}

    if "__all__" in namespace:
        _validate_exported_names(namespace)
        exported = set(namespace["__all__"])
        return {key: value for key, value in callables.items() if key in exported}
    else:
        return {
            key: value
            for key, value in callables.items()
            if isinstance(key, str)
            and not key.startswith("_")
            and getattr(value, "__module__", None) == name
        }

def _validate_exported_names(namespace: Mapping[str, Any]) -> None:
    """Return exported names used by `__all__`. """
    if "__all__" not in namespace:
        raise ValueError("__all__ is not defined in the namespace.")

    names = namespace["__all__"]
    if type(names) not in (list, tuple):
        raise ValueError("__all__ must be a list or tuple of strings")
    
    for key in names:
        if type(key) is not str:
            raise ValueError("__all__ entries must be strings")
        
    for key in names:
        if key not in namespace:
            raise ValueError(f"__all__ references undefined name {key!r}")


@dataclass(frozen=True)
class OperatorHandle:
    name: str


@dataclass(frozen=True)
class InletSignature:
    """Public inlet information."""
    annotation: Any
    default: Any = inspect.Parameter.empty


@dataclass(frozen=True)
class OperatorSignature:
    """Public operator information."""
    name: str
    inlets: dict[str, InletSignature] # todo: move this to the operator's signature
    revision: int
    node_methods: tuple[str, ...] = ()

    @staticmethod
    def from_func(func: Callable[..., Any], revision: int) -> "OperatorSignature":
        from inspect import signature
        sig = signature(func, eval_str=False)
        inlets = {
            name: InletSignature(
                annotation=param.annotation, 
                default=param.default
            )
            for name, param in sig.parameters.items()
        }
        methods = tuple(
            name for name, descriptor in inspect.getmembers_static(func)
            if isinstance(descriptor, nodemethod)
        ) if inspect.isclass(func) else ()
        return OperatorSignature(func.__name__, inlets, revision, methods)



##############
# GRAPH SPEC #
##############

@dataclass(frozen=True)
class NodeId:
    id: str


type NodeStatus = ExecutionStatus[Any]




class NodeSpec:
    def __init__(self, __operator__: OperatorHandle, kwargs: dict[str, Any]|None=None) -> None:
        self.__operator__ = __operator__
        self.kwargs = kwargs or dict()

    def __getitem__(self, key: str) -> Any:
        return self.kwargs[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.kwargs[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self.kwargs

    def operator(self) -> OperatorHandle:
        return self.__operator__


from typing import TypedDict, TYPE_CHECKING
if TYPE_CHECKING:
    GraphSpec = nx.MultiDiGraph[NodeId, dict[str, NodeSpec]]
else:
    GraphSpec = nx.MultiDiGraph

############
# EXECUTOR #
############
class ExecutionNode(TypedDict):
    __operator__: Callable # todo rename to func
    kwargs: dict[str, Any]

if TYPE_CHECKING:
    ExecutionGraphPlan = nx.MultiDiGraph[NodeId, dict[str, ExecutionNode]]
else:
    ExecutionGraphPlan = nx.MultiDiGraph


class NodeExecutionError(Exception):
    def __init__(self, node: NodeId, reason: Exception) -> None:
        self.node = node
        self.reason = reason
        
        super().__init__(f"Node {node}: {reason}")


ExecutionResult = dict[NodeId, Any]
type VideoContext = int

type Processor = Callable[[VideoContext], Any]
type Pipeline = dict[NodeId, Processor]
type FrameCache = dict[VideoContext, Any]
type FrameKey = tuple[NodeId, VideoContext]


@dataclass
class _NodeMethodCall:
    node: NodeId
    name: str
    ctx: VideoContext
    graph_revision: int
    script_revision: int


@dataclass
class FrameBatch:
    """One execution reads stable frame maps and stages successful samples locally."""
    cached: dict[NodeId, FrameCache]
    computed: dict[FrameKey, tuple[Any, int]] = field(default_factory=dict)

    def save(self, key: FrameKey, value: Any) -> None:
        # Measure buffers (including NumPy views) outside the session lock.
        try:
            size = memoryview(value).nbytes
        except (TypeError, ValueError, BufferError):
            size = sys.getsizeof(value, 0)
        self.computed[key] = (value, max(1, size))


class StagedGraphExecutorStrategy:
    def __init__(self, *, cache_budget_bytes: int = 512 * 1024**2) -> None:
        self.cache = MemoryCache[NodeId, FrameCache]()
        self._budget = max(0, cache_budget_bytes)
        self._sizes: OrderedDict[FrameKey, int] = OrderedDict()
        self._used_bytes = 0

    def snapshot(self) -> FrameBatch:
        # Published frame maps are replaced on commit, never mutated in place.
        return FrameBatch(dict(self.cache))

    def cached_frames(self, node: NodeId) -> frozenset[VideoContext]:
        return frozenset(self.cache.get(node, {}))

    def invalidate(self, *nodes: NodeId) -> frozenset[NodeId]:
        changed = frozenset(node for node in nodes if node in self.cache)
        for node in changed:
            for frame in self.cache[node]:
                self._used_bytes -= self._sizes.pop((node, frame))
        self.cache.remove(*changed)
        return changed

    def commit(self, batch: FrameBatch) -> frozenset[NodeId]:
        """Publish successful samples and evict oldest entries to fit the budget."""
        updated: dict[NodeId, FrameCache] = {}

        def writable(node: NodeId) -> FrameCache:
            if node not in updated:
                updated[node] = self.cache.get(node, {}).copy()
            return updated[node]

        for key, (value, size) in batch.computed.items():
            if size > self._budget:
                continue
            node, frame = key
            writable(node)[frame] = value
            self._used_bytes -= self._sizes.pop(key, 0)
            self._sizes[key] = size
            self._used_bytes += size

        while self._used_bytes > self._budget:
            (node, frame), size = self._sizes.popitem(last=False)
            del writable(node)[frame]
            self._used_bytes -= size

        for node, frames in updated.items():
            if frames:
                self.cache.save(node, frames)
            else:
                self.cache.remove(node)
        return frozenset(updated)

    def execute(
        self,
        execution_graph: ExecutionGraphPlan,
        targets: Iterable[NodeId],
        *,
        callback: Callable[[NodeId, NodeStatus], None],
        ctx: VideoContext,
        batch: FrameBatch | None = None,
    ) -> ExecutionResult:
        """Standalone calls commit immediately. Sessions validate their batch first."""
        standalone = batch is None
        if batch is None:
            batch = self.snapshot()

        results: ExecutionResult = {}
        missing: list[NodeId] = []
        for target in targets:
            frames = batch.cached.get(target, {})
            if ctx in frames:
                results[target] = frames[ctx]
                callback(target, SucceededStatus(value=frames[ctx]))
            else:
                missing.append(target)

        if missing:
            pipeline = self.build_pipeline(
                execution_graph, missing, callback=callback, ctx=ctx, batch=batch,
            )
            for target in missing:
                results[target] = pipeline[target](ctx)

        if standalone:
            self.commit(batch)
        return results

    @staticmethod
    def resolve_inputs(
        graph: ExecutionGraphPlan,
        node: NodeId,
        pipeline: Pipeline,
        names: set[str] | None = None,
    ) -> dict[str, Any]:
        """Connected processors take precedence over literal arguments."""
        inputs = {
            key: value for key, value in graph.nodes[node]["kwargs"].items()
            if names is None or key in names
        }
        for source, _, inlet in graph.in_edges(node, keys=True):
            if names is None or inlet in names:
                inputs[inlet] = pipeline[source]
        return inputs

    def method_inputs(
        self, graph: ExecutionGraphPlan, node: NodeId, method: Callable,
        ctx: VideoContext, batch: FrameBatch,
    ) -> dict[str, Any]:
        # The first three arguments are supplied by the session. A method such
        # as clear_tracks() needs no pipeline, even if an input is broken.
        params = tuple(inspect.signature(method).parameters.values())[3:]
        names = None if any(p.kind == p.VAR_KEYWORD for p in params) else {
            p.name for p in params if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
        }
        sources = {
            src for src, _, inlet in graph.in_edges(node, keys=True)
            if names is None or inlet in names
        }
        pipeline = self.build_pipeline(
            graph, sources, callback=lambda *_: None, ctx=ctx, batch=batch,
        )
        inputs = self.resolve_inputs(graph, node, pipeline, names)
        # A literal may be omitted when the operator supplies its default.
        operator = graph.nodes[node]["__operator__"]
        for key, param in inspect.signature(operator).parameters.items():
            if (names is None or key in names) and param.default is not EMPTY:
                inputs.setdefault(key, param.default)
        return inputs

    def build_pipeline(
        self,
        execution_graph: ExecutionGraphPlan,
        targets: Iterable[NodeId],
        *,
        callback: Callable[[NodeId, NodeStatus], None],
        ctx: VideoContext,
        batch: FrameBatch,
    ) -> Pipeline:
        """Build processors for the requested targets and their ancestors."""
        targets = tuple(targets)

        # Collect required nodes
        required = set(targets)
        for target in targets:
            required.update(nx.ancestors(execution_graph, target))

        graph = execution_graph.subgraph(required)
        ordered_nodes = tuple(nx.topological_sort(graph))

        pipeline: Pipeline = {}

        for node in ordered_nodes:
            data = graph.nodes[node]
            kwargs = self.resolve_inputs(graph, node, pipeline)

            try:
                operator = data["__operator__"]
                processor: Processor = operator(**kwargs)

            except Exception as exc:
                callback(node, FailedStatus(reason=exc))
                raise NodeExecutionError(node, exc) from exc

            pipeline[node] = self._manage_processor(
                node, processor, callback=callback, ctx=ctx, batch=batch,
            )

        return pipeline

    def _manage_processor(
        self,
        node: NodeId,
        processor: Processor,
        *,
        callback: Callable[[NodeId, NodeStatus], None],
        ctx: VideoContext,
        batch: FrameBatch,
    ) -> Processor:
        """Cache every sample. Only the requested frame belongs in the viewer."""
        def managed(frame: VideoContext) -> Any:
            key = (node, frame)
            if key in batch.computed:
                return batch.computed[key][0]
            cached = batch.cached.get(node, {})
            if frame in cached:
                if frame == ctx:
                    callback(node, SucceededStatus(value=cached[frame]))
                return cached[frame]

            if frame == ctx:
                callback(node, RunningStatus())
            try:
                start = time.perf_counter()
                result = processor(frame)
                duration = time.perf_counter() - start
            except Exception as exc:
                if frame == ctx:
                    callback(node, FailedStatus(reason=exc))
                if isinstance(exc, NodeExecutionError):
                    raise
                raise NodeExecutionError(node, exc) from exc

            batch.save(key, result)
            if frame == ctx:
                callback(node, SucceededStatus(value=result, duration_seconds=duration))
            return result

        return managed


def _prepare_graph(
    graph_spec: nx.MultiDiGraph[NodeId, Any],
    catalog: dict[OperatorHandle, Callable]
) -> ExecutionGraphPlan:
    """"""
    execution_graph: ExecutionGraphPlan = nx.MultiDiGraph()
    for node_id, data in graph_spec.nodes(data=True):
        spec = data['spec']
        operator_handle: OperatorHandle = spec.__operator__
        execution_graph.add_node(
            node_id,
            __operator__=catalog.get(operator_handle),
            kwargs=dict(spec.kwargs)
        )
    for source, target, key in graph_spec.edges(keys=True):
        execution_graph.add_edge(source, target, key=key)

    return execution_graph

# def serialize_nodespec(node_spec: NodeSpec) -> dict[str, Any]:
#     return {
#         "__operator__": node_spec["__operator__"].name,
#         "kwargs": dict(node_spec["kwargs"])
#     }

# def serialize_graphspec(graph: GraphSpec) -> dict[str, Any]:
#     serialized: dict[str, Any] = {
#         "nodes": {},
#         "links": []
#     }
#     for node_id, data in graph.nodes(data=True):
#         serialized["nodes"][node_id.id] = serialize_nodespec(config)

#     for source, target, inlet in graph.edges(keys=True):
#         serialized["links"].append({
#             "source": source.id,
#             "target": target.id,
#             "inlet": inlet
#         })
#     return serialized


# def deserialize_nodespec(serialized: dict[str, Any]) -> NodeSpec:
#     if (
#         not isinstance(serialized, dict)
#         or not isinstance(serialized.get("__operator__"), str)
#         or not isinstance(serialized.get("kwargs"), dict)
#     ):
#         raise ValueError("Node spec must contain an operator name and kwargs object")
#     return {
#         "__operator__": OperatorHandle(serialized["__operator__"]),
#         "kwargs": dict(serialized["kwargs"])
#     }

# def deserialize_graphspec(serialized: dict[str, Any]) -> GraphSpec:
#     if not isinstance(serialized, dict):
#         raise ValueError("Graph must contain nodes and links")
#     nodes, links = serialized["nodes"], serialized["links"]
#     if not isinstance(nodes, dict) or not isinstance(links, list):
#         raise ValueError("Graph nodes must be an object and links must be a list")
#     graph: GraphSpec = nx.MultiDiGraph()
#     for node_id, config in nodes.items():
#         if (
#             not isinstance(node_id, str)
#             or not isinstance(config, dict)
#             or not isinstance(config.get("__operator__"), str)
#             or not isinstance(config.get("kwargs"), dict)
#         ):
#             raise ValueError("Each node needs a string ID, operator name, and kwargs object")
#         graph.add_node(NodeId(node_id), **deserialize_nodespec(config))
#     occupied_inlets: set[tuple[NodeId, str]] = set()
#     for link in links:
#         if not isinstance(link, dict) or not all(
#             isinstance(link.get(key), str) for key in ("source", "target", "inlet")
#         ):
#             raise ValueError("Each link needs source, target, and inlet strings")
#         source, target, inlet = NodeId(link["source"]), NodeId(link["target"]), link["inlet"]
#         if source not in graph or target not in graph:
#             raise ValueError("Both link endpoints must exist")
#         if (target, inlet) in occupied_inlets:
#             raise ValueError(f"Inlet already connected: {target!r}.{inlet!r}")
#         graph.add_edge(source, target, key=inlet)
#         occupied_inlets.add((target, inlet))
#     return graph


###########
# SESSION #
###########


@dataclass(frozen=True)
class Invalidation:
    dirty: frozenset[NodeId]
    evicted: frozenset[NodeId]


class SessionEvents(SignalGroup):
    """Post-change notifications for one session.

    Collection arguments are immutable snapshots of affected IDs: NodeId for
    nodes, attributes and statuses; Link for links; OperatorHandle for operators.
    Callbacks run in the emitting thread by default. The Qt editor relays these
    notifications through Qt signals to deliver them on the GUI thread.
    """

    # Document edits: affect persistence and invalidate execution.
    script_changed = Signal(str) # new script
    nodes_changed = Signal(frozenset, frozenset) # added, removed
    links_changed = Signal(frozenset, frozenset) # added, removed
    attributes_changed = Signal(frozenset)  # affected node IDs

    # Execution updates: refresh operators, diagnostics, and results.
    operators_changed = Signal(frozenset, frozenset, frozenset) # added, removed, updated
    script_status_changed = Signal(object) # new status
    node_status_changed = Signal(frozenset) # affected node IDs
    cached_frames_changed = Signal(frozenset) # nodes whose frame sets changed
    node_method_finished = Signal(object, str, object)  # node, name, exception or None

    # Selection: controls evaluation/display without modifying the document.
    current_node_changed = Signal()
    context_changed = Signal(int)


class ExecutionSession(Thread):
    """Shared document state protected by _lock; user code runs on snapshots.

    Graph structure and input mappings are copied, but input/result objects are
    shared references and must not be mutated in place during execution.
    Private state helpers require the caller to hold _lock; events are emitted
    after unlocking. Subscribers should reread current state when notified.
    """
    _preview_interval = 1 / 60

    def __init__(self, 
        strategy,
        script: str="", 
        graph: GraphSpec | None = None
    )->None:
        super().__init__(daemon=True)
        self.events = SessionEvents(self)

        # Document state
        self._script: str = script
        self._graph: GraphSpec = nx.MultiDiGraph() if graph is None else nx.MultiDiGraph(graph)
        # todo: is this copy necessary? cause now we are moving to a class based nodespec
        # for node_id, attributes in self._graph.nodes(data=True):
        #     attributes["kwargs"] = dict(attributes["kwargs"])
            
        self._operators_index: ManyToOneRelation[NodeId, OperatorHandle] = ManyToOneRelation()
        # init operator_index
        for node, node_data in self._graph.nodes(data=True):
            spec = node_data['spec']
            if operator := spec.__operator__:
                self._operators_index.set(node, operator)
        
        # Execution state
        self._script_status: NodeStatus = DirtyStatus()
        self._script_revision: int = 0
        self._graph_revision: int = 0
        self._execution_revision: int = 0
        self._operator_catalog: dict[OperatorHandle, OperatorSignature] = {}
        
        self._node_status: dict[NodeId, NodeStatus] = {}
        self._executor = strategy()
        self._method: _NodeMethodCall | None = None

        # Selection
        self._current_node: NodeId | None = None
        self._context: int = 1

        # Execution control and subscriptions
        self._stop_event = Event()
        self._lock = Lock()

    """ serialization """
    def asdict(self) -> dict:
        with self._lock:
            return self._asdict_locked()

    def _asdict_locked(self) -> dict:
        nodes = dict()
        for node_id, node_data in self._graph.nodes(data=True):
            node_spec = node_data["spec"]
            node_dict = dict()
            operator_handle:OperatorHandle = node_spec.__operator__
            node_dict['__operator__'] = operator_handle.name
            for attr, value in node_spec.kwargs.items():
                node_dict[attr] = {
                    "type": "literal",
                    "value": value
                }
            nodes[node_id.id] = node_dict

        for src, dst, inlet in self._graph.edges(keys=True):
            assert isinstance(inlet, str)
            node_dict = nodes[dst.id]
            node_dict[inlet] = {
                "type": "link",
                "value": src.id
            }

        return {
            "version": 5,
            "strategy": self._executor.__class__.__name__,
            "script": self._script,
            "graph": {"nodes": nodes},
        }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        script = data["script"]
        nodes = data["graph"]["nodes"]
        graph: GraphSpec = nx.MultiDiGraph()

        # Deserialize nodes and literal arguments.
        for node_id, node_data in nodes.items():
            kwargs = {
                attr: value["value"]
                for attr, value in node_data.items()
                if attr != "__operator__" and value["type"] == "literal"
            }

            graph.add_node(
                NodeId(node_id),
                spec=NodeSpec(OperatorHandle(node_data["__operator__"]), kwargs),
            )

        # Deserialize edges.
        for node_id, node_data in nodes.items():
            for inlet, value in node_data.items():
                if inlet == "__operator__":
                    continue

                if value["type"] == "link":
                    src_id = value["value"]

                    graph.add_edge(
                        NodeId(src_id),
                        NodeId(node_id),
                        key=inlet,
                    )

        return cls(
            strategy=StagedGraphExecutorStrategy,
            script=script,
            graph=graph,
        )

    """ Script
        stores the current script and its status
    """
    def get_script(self) -> str:
        with self._lock:
            return self._script

    def set_script(self, new_script: str) -> None:
        with self._lock:
            if new_script == self._script:
                return

            self._script = new_script
            self._script_revision += 1
            self._execution_revision += 1
            status = DirtyStatus()
            self._script_status = status

        self.events.script_status_changed.emit(status)
        self.events.script_changed.emit(new_script)

    def get_script_status(self) -> NodeStatus:
        with self._lock:
            return self._script_status

    def _update_script_status(self, status: NodeStatus) -> None:
        with self._lock:
            self._script_status = status
        self.events.script_status_changed.emit(status)

    """ Operators
        stores the available operators and their signatures
    """
    def operators(self) -> Iterable[OperatorHandle]:
        with self._lock:
            return tuple(self._operator_catalog.keys())

    def operator_signature(self, op: OperatorHandle) -> OperatorSignature | None:
        with self._lock:
            signature = self._operator_catalog.get(op)
            if signature is None:
                return None
            return OperatorSignature(
                signature.name, dict(signature.inlets), signature.revision, signature.node_methods,
            )

    def _update_operator_catalog(
        self,
        new_signatures: dict[OperatorHandle, OperatorSignature],
    ) -> tuple[
        frozenset[OperatorHandle],
        frozenset[OperatorHandle],
        frozenset[OperatorHandle],
    ]:
        """Update catalog state. Caller must hold self._lock."""
        previous = self._operator_catalog
        added = frozenset(new_signatures.keys() - previous.keys())
        removed = frozenset(previous.keys() - new_signatures.keys())
        updated = frozenset(
            operator
            for operator in new_signatures.keys() & previous.keys()
            if new_signatures[operator] != previous[operator]
        )

        self._operator_catalog = dict(new_signatures)
        return added, removed, updated

    """ Graph
        stores the dependency between nodes in the graph
    """
    def nodes(self)->tuple[NodeId, ...]:
        with self._lock:
            return tuple(self._graph.nodes)

    def add_node(self, node: NodeId, operator: OperatorHandle|None=None) -> None:
        with self._lock:
            if node in self._graph:
                raise ValueError(f"Node already exists: {node!r}")
            self._graph.add_node(node, spec=NodeSpec(__operator__=operator))
            if operator is not None:
                self._operators_index.set(node, operator)
            changes = self._invalidate_nodes(node)
        self._emit_invalidation(changes)
        self.events.nodes_changed.emit(frozenset({node}), frozenset())

    def remove_node(self, node: NodeId) -> None:
        with self._lock:
            removed_links = frozenset(self._links_locked(node))
            downstream_targets = {
                link.target for link in removed_links
                if link.source == node and link.target != node
            }

            if op := self._graph.nodes[node]["spec"].__operator__:
                self._operators_index.delete(node, op)
            self._graph.remove_node(node)
            self._node_status.pop(node, None)
            evicted = self._executor.invalidate(node)
            selection_changed = self._current_node == node
            if selection_changed:
                self._current_node = None

            changes = self._invalidate_nodes(*downstream_targets)
        self._emit_invalidation(Invalidation(changes.dirty, changes.evicted | evicted))
        self.events.nodes_changed.emit(frozenset(), frozenset({node}))
        if removed_links:
            self.events.links_changed.emit(frozenset(), removed_links)
        if selection_changed:
            self.events.current_node_changed.emit()

    def links(self, node: NodeId|None = None) -> Iterable[Link[NodeId]]:
        with self._lock:
            return self._links_locked(node)

    def _links_locked(self, node: NodeId | None) -> tuple[Link[NodeId], ...]:
        """Return a snapshot. Caller must hold _lock."""
        if node is None:
            return tuple(
                Link(source, target, inlet)
                for source, target, inlet in self._graph.edges(keys=True)
            )

        if node not in self._graph:
            raise KeyError(node)
        incoming = tuple(
            Link(source, target, inlet)
            for source, target, inlet in self._graph.in_edges(node, keys=True)
        )
        outgoing = tuple(
            Link(source, target, inlet)
            for source, target, inlet in self._graph.out_edges(node, keys=True)
            if target != node  # Self-links are already included in incoming.
        )
        return incoming + outgoing

    def can_add_link(self, src: NodeId, dst: NodeId, inlet: str) -> bool:
        with self._lock:
            return self._can_add_link_locked(src, dst, inlet)

    def _can_add_link_locked(self, src: NodeId, dst: NodeId, inlet: str) -> bool:
        """Validate against current graph state. Caller must hold _lock."""
        if src not in self._graph or dst not in self._graph:
            return False
        return not any(
            key == inlet for _, _, key in self._graph.in_edges(dst, keys=True)
        )

    def add_link(self, src: NodeId, dst: NodeId, inlet: str) -> None:
        with self._lock:
            if not self._can_add_link_locked(src, dst, inlet):
                raise ValueError(
                    f"Cannot connect {src!r} to {dst!r}.{inlet!r}: "
                    "an endpoint is missing or the inlet is occupied"
                )
            self._graph.add_edge(src, dst, key=inlet)
            changes = self._invalidate_nodes(dst)
        self._emit_invalidation(changes)
        self.events.links_changed.emit(frozenset({Link(src, dst, inlet)}), frozenset())
    
    def remove_link(self, src: NodeId, dst: NodeId, inlet: str) -> None:
        with self._lock:
            if not self._graph.has_edge(src, dst, key=inlet):
                raise KeyError(f"Link not found: {src!r} -> {dst!r}.{inlet!r}")
            self._graph.remove_edge(src, dst, key=inlet)
            changes = self._invalidate_nodes(dst)
        self._emit_invalidation(changes)
        self.events.links_changed.emit(frozenset(), frozenset({Link(src, dst, inlet)}))

    """ Attributes
        stores the arguments for each node's operator
    """
        
    def attributes(self, node: NodeId) -> Iterable[str]:
        with self._lock:
            return tuple(self._graph.nodes[node]["spec"].kwargs)

    def attribute(self, node: NodeId, key: str) -> Any:
        with self._lock:
            return self._graph.nodes[node]["spec"][key]

    def set_attribute(self, node: NodeId, key: str, value: Any) -> None:
        assert value is not inspect._empty
        with self._lock:
            call = self._method_edit_locked()
            node_config = self._graph.nodes[node]
            kwargs = dict(node_config["spec"].kwargs)
            kwargs[key] = value
            node_config["spec"].kwargs = kwargs
            changes = self._invalidate_nodes(node)
            if call is not None:
                call.graph_revision = self._graph_revision
        self._emit_invalidation(changes)
        self.events.attributes_changed.emit(frozenset({node}))

    def unset_attribute(self, node: NodeId, key: str) -> None:
        with self._lock:
            call = self._method_edit_locked()
            node_config = self._graph.nodes[node]
            if key not in node_config["spec"].kwargs:
                return

            kwargs = dict(node_config["spec"].kwargs)
            del kwargs[key]
            node_config["spec"].kwargs = kwargs
            changes = self._invalidate_nodes(node)
            if call is not None:
                call.graph_revision = self._graph_revision
        self._emit_invalidation(changes)
        self.events.attributes_changed.emit(frozenset({node}))

    # note: operator dont change during runtime
    def operator_of(self, node: NodeId) -> OperatorHandle | None:
        with self._lock:
            return self._graph.nodes[node]["spec"].__operator__

    def nodes_using(self, *operators: OperatorHandle) -> set[NodeId]:
        with self._lock:
            return self._nodes_using_locked(*operators)

    def _nodes_using_locked(self, *operators: OperatorHandle) -> set[NodeId]:
        """Read the operator index. Caller must hold _lock."""
        return {
            node
            for op in operators
            for node in self._operators_index.children_of(op)
        }

    def node_methods(self, node: NodeId) -> tuple[str, ...]:
        with self._lock:
            return self._node_methods_locked(node)

    def _node_methods_locked(self, node: NodeId) -> tuple[str, ...]:
        if node not in self._graph or not isinstance(self._script_status, SucceededStatus):
            return ()
        handle = self._graph.nodes[node]["spec"].operator()
        signature = self._operator_catalog.get(handle)
        return signature.node_methods if signature else ()

    def node_method_running(self) -> bool:
        with self._lock:
            return self._method is not None

    def invoke_node_method(self, node: NodeId, name: str) -> bool:
        """Schedule one inspector action on the session thread at the current frame."""
        with self._lock:
            if (
                self._method is not None or self._stop_event.is_set()
                or name not in self._node_methods_locked(node)
            ):
                return False
            self._method = _NodeMethodCall(
                node, name, self._context, self._graph_revision, self._script_revision,
            )
            return True

    def _check_method_locked(self, call: _NodeMethodCall) -> None:
        if (
            self._stop_event.is_set()
            or call.script_revision != self._script_revision
            or call.graph_revision != self._graph_revision
        ):
            raise RuntimeError("Node method interrupted by a document edit or session shutdown")

    def _method_edit_locked(self) -> _NodeMethodCall | None:
        # A generator can commit multiple times. Only its own writes advance
        # its revision. An intervening GUI edit must win, even mid-step.
        if current_thread() is self and self._method is not None:
            self._check_method_locked(self._method)
            return self._method
        return None

    """ context """
    def context(self) -> VideoContext:
        with self._lock:
            return self._context

    def cached_context(self, node: NodeId) -> frozenset[VideoContext]:
        with self._lock:
            return self._executor.cached_frames(node)

    def set_context(self, frame: VideoContext) -> None:
        with self._lock:
            if frame == self._context:
                return
            self._context = frame
            self._execution_revision += 1
            # Missing statuses are dirty. Keep cache policy with the strategy.
            affected = frozenset(self._node_status)
            self._node_status.clear()

        self.events.context_changed.emit(frame)
        if affected:
            self.events.node_status_changed.emit(affected)

    """ execute """
    def current_node(self)->NodeId | None:
        with self._lock:
            return self._current_node

    def set_current_node(self, node: NodeId | None) -> None:
        with self._lock:
            if node is not None and node not in self._graph:
                raise KeyError(node)
            if node == self._current_node:
                return
            self._current_node = node
            self._execution_revision += 1
        self.events.current_node_changed.emit()

    def _invalidate_script(self) -> None:
        with self._lock:
            self._script_revision += 1
            self._execution_revision += 1
            status = DirtyStatus()
            self._script_status = status
        self.events.script_status_changed.emit(status)

    def _emit_invalidation(self, changes: Invalidation) -> None:
        if changes.evicted:
            self.events.cached_frames_changed.emit(changes.evicted)
        if changes.dirty:
            self.events.node_status_changed.emit(changes.dirty)

    def _invalidate_nodes_using(self, *operators: OperatorHandle) -> Invalidation:
        """Invalidate state without notifications. Caller must hold _lock."""
        return self._invalidate_nodes(*self._nodes_using_locked(*operators))

    def _invalidate_nodes(self, *nodes: NodeId) -> Invalidation:
        """Invalidate state and return affected IDs. Caller must hold _lock."""
        # A removal with no descendants still invalidates an in-flight plan.
        self._graph_revision += 1
        self._execution_revision += 1

        affected = set(nodes)
        for node in nodes:
            affected.update(nx.descendants(self._graph, node))

        self._node_status.update({
            node: DirtyStatus()
            for node in affected
        })
        evicted = self._executor.invalidate(*affected)
        return Invalidation(frozenset(affected), evicted)

    def start(self) -> None:
        """Start the auto-evaluation engine."""

        # Start the execution thread for the graph engine
        super().start()

    def run(self)->None:
        """ runs on the background thread and executes operators as needed """
        delay = 0.0
        operators_cache: dict[OperatorHandle, Callable] = {}
        loaded_script: str = ""
        loaded_script_revision: int | None = None


        print("Starting engine run loop")

        while not self._stop_event.wait(delay): # 
            # EXECUTE OPERATORS
            with self._lock:
                script_is_dirty = isinstance(self._script_status, DirtyStatus)
                script_snapshot = self._script
                script_revision = self._script_revision
            if script_is_dirty: # TODO: consider using a threading.Event instead of repedatly checking the flag
                print("Executing script...")
                begin = time.perf_counter()
                try:
                    new_functions: dict[str, Callable] = _execute_script(script_snapshot)
                    changes = ast_functions_diff(loaded_script, script_snapshot)
                    new_operators_cache = {
                        OperatorHandle(name): func 
                        for name, func in new_functions.items()
                    }

                    new_signatures = {
                        handle: OperatorSignature.from_func(func, revision=-1)
                        for handle, func in new_operators_cache.items()
                    }
                except BaseException as exc:
                    status = FailedStatus(reason=exc)
                    with self._lock:
                        if script_revision != self._script_revision or self._stop_event.is_set():
                            continue
                        self._script_status = status

                    print(f"Error executing script: {exc}")
                    self.events.script_status_changed.emit(status)
                else:
                    with self._lock:
                        if script_revision != self._script_revision or self._stop_event.is_set():
                            continue

                        # Commit this attempt's state.
                        previous_signatures = self._operator_catalog
                        # Structural equality is a heuristic: globals and Python
                        # dependencies can change behavior without changing the AST.
                        potentially_changed = {
                            operator
                            for operator in previous_signatures.keys() | new_signatures.keys()
                            if operator.name not in changes.unchanged
                            or previous_signatures.get(operator) != new_signatures.get(operator)
                        }

                        operators_cache = new_operators_cache
                        catalog_changes = self._update_operator_catalog(new_signatures)
                        invalidation = self._invalidate_nodes_using(*potentially_changed)
                        loaded_script = script_snapshot
                        loaded_script_revision = script_revision
                        status = SucceededStatus(
                            value=None,
                            duration_seconds=time.perf_counter() - begin,
                        )
                        self._script_status = status

                    self.events.script_status_changed.emit(status)
                    self._emit_invalidation(invalidation)
                    if any(catalog_changes):
                        self.events.operators_changed.emit(*catalog_changes)

            with self._lock:
                call = self._method
            if call is not None:
                self._run_node_method(call, operators_cache)
            self._evaluate_current(loaded_script_revision, operators_cache)

            # -> wait for cooldown to avoid excessive re-evaluation
            if self._stop_event.wait(self._preview_interval):
                break 

    def _run_node_method(
        self, call: _NodeMethodCall, operators: dict[OperatorHandle, Callable],
    ) -> None:
        """Run an ordinary method once or give each generator yield a preview pass."""
        error: BaseException | None = None
        try:
            with self._lock:
                self._check_method_locked(call)
                graph = _prepare_graph(self._graph, operators)
                batch = self._executor.snapshot()

            operator = graph.nodes[call.node]["__operator__"]
            descriptor = inspect.getattr_static(operator, call.name)
            if not isinstance(descriptor, nodemethod):
                raise ValueError(f"Unknown node method: {call.name}")
            method = descriptor.__func__
            inputs = self._executor.method_inputs(graph, call.node, method, call.ctx, batch)
            with self._lock:
                self._check_method_locked(call)
            result = method(self, call.node, call.ctx, **inputs)
            steps = result if isinstance(result, Iterator) else iter(())
            done = object()
            while True:
                with self._lock:
                    self._check_method_locked(call)
                step = next(steps, done)
                with self._lock:
                    self._check_method_locked(call)
                    changed = self._executor.commit(batch)
                if changed:
                    self.events.cached_frames_changed.emit(changed)
                if step is done:
                    break

                self._evaluate_current(call.script_revision, operators)
                # Bound the samples held by long actions to one step plus the cache.
                batch.computed.clear()
                self._stop_event.wait(self._preview_interval)
                with self._lock:
                    batch.cached = self._executor.snapshot().cached
        except BaseException as exc:
            error = exc
        finally:
            with self._lock:
                self._method = None
            self.events.node_method_finished.emit(call.node, call.name, error)

    def _evaluate_current(
        self,
        loaded_script_revision: int | None,
        operators: dict[OperatorHandle, Callable],
    ) -> None:
        # Snapshot shared state briefly. User code never holds the session lock.
        with self._lock:
            target = self._current_node
            if (
                self._stop_event.is_set()
                or loaded_script_revision != self._script_revision
                or not isinstance(self._script_status, SucceededStatus)
                or target is None
                or target not in self._graph
                or not isinstance(self._node_status.get(target, DirtyStatus()), DirtyStatus)
            ):
                return

            graph_revision = self._graph_revision
            execution_revision = self._execution_revision
            frame = self._context
            graph = _prepare_graph(self._graph, operators)
            batch = self._executor.snapshot()

        statuses: dict[NodeId, NodeStatus] = {}
        try:
            self._executor.execute(
                graph, targets=(target,), callback=statuses.__setitem__, ctx=frame, batch=batch,
            )
        except BaseException as exc:
            # Planning failures and failed dependencies must terminate the target too.
            for node, status in statuses.items():
                if isinstance(status, RunningStatus):
                    statuses[node] = FailedStatus(reason=exc)
            if not isinstance(statuses.get(target), FailedStatus):
                statuses[target] = FailedStatus(reason=exc)

        with self._lock:
            if (
                graph_revision != self._graph_revision
                or loaded_script_revision != self._script_revision
                or self._stop_event.is_set()
            ):
                return

            # Scrubbing or changing selection only supersedes the visible statuses.
            cached_nodes = self._executor.commit(batch)
            publish = execution_revision == self._execution_revision
            if publish:
                self._node_status.update(statuses)

        if cached_nodes:
            self.events.cached_frames_changed.emit(cached_nodes)
        if publish and statuses:
            self.events.node_status_changed.emit(frozenset(statuses))

    def stop(self) -> None:
        # stop the execution thread for the graph engine
        self._stop_event.set()
        if self.is_alive() and current_thread() is not self:
            self.join()

    def node_status(self, node: NodeId) -> NodeStatus:
        with self._lock:
            return self._node_status.get(node, DirtyStatus())
