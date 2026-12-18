from __future__ import annotations
import ast
import sys
import time
from collections import OrderedDict
from collections.abc import Iterator
from functools import wraps
from types import MethodType, ModuleType
from typing import Callable, ClassVar, Iterable, Mapping, NamedTuple, Self, TypedDict, Any
from threading import Event, Thread, Lock, current_thread
import inspect
from dataclasses import dataclass, field, replace

from myutils.relations import ManyToOneRelation
import networkx as nx
from psygnal import Signal, SignalGroup
from inspect import signature
from typing import Any
import traceback

from ..core.execution_status import (
    ExecutionStatus, 
    SucceededStatus,
    DirtyStatus, 
    RunningStatus, 
    FailedStatus
)

import importlib
from pathlib import Path
from watchfiles import watch

from ..core.cache import MemoryCache

EMPTY = inspect.Parameter.empty
OPERATOR_ATTRIBUTE = "__operator__"


def _public_operator_methods(operator_class: type) -> tuple[str, ...]:
    """Discover ordinary methods without evaluating properties or other descriptors."""
    return tuple(
        name for name, descriptor in inspect.getmembers_static(operator_class)
        if not name.startswith("_") and name != "signature"
        and (inspect.isfunction(descriptor) or isinstance(descriptor, (staticmethod, classmethod)))
    )


############
# PROVIDER #
############


@dataclass(frozen=True)
class OperatorHandle:
    name: str


@dataclass(frozen=True)
class InletSignature:
    """Public inlet information."""
    annotation: Any
    default: Any = inspect.Parameter.empty


@dataclass(frozen=True)
class SourceLocation:
    """Source file and one-based starting line of a Python definition."""
    path: Path
    line: int


def _source_location(definition: object) -> SourceLocation | None:
    """Return the source location of a Python definition, if available."""
    """Embedded scripts and built-ins may have no source file."""
    try:
        definition = inspect.unwrap(definition)
        filename = inspect.getsourcefile(definition)
        if not filename or not Path(filename).is_file():
            return None
        _, line = inspect.getsourcelines(definition)
        return SourceLocation(Path(filename).resolve(), line)
    except (OSError, TypeError, ValueError, SyntaxError):
        return None


@dataclass(frozen=True)
class OperatorSignature:
    """Public operator information."""
    name: str
    inlets: dict[str, InletSignature] # todo: move this to the operator's signature
    revision: int
    source_location: SourceLocation | None
    actions: tuple[str, ...] = ()

    @staticmethod
    def from_func(func: Callable[..., Any], revision: int) -> "OperatorSignature":
        
        sig = signature(func, eval_str=True)
        inlets = {
            name: InletSignature(
                annotation=param.annotation, 
                default=param.default
            )
            for name, param in sig.parameters.items()
        }
        return OperatorSignature(
            name = getattr(func, "__name__", type(func).__name__), 
            inlets = inlets, 
            revision = revision,
            source_location=_source_location(func),
            actions = tuple()
        )

class Inlet:
    def __init__(
        self,
        annotation: Any = EMPTY,
        *,
        default: Any = EMPTY,
    ) -> None:
        self.name = ""
        self.annotation = annotation
        self.default = default

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(
        self,
        instance: Any,
        owner: type | None = None,
    ) -> Any:
        if instance is None:
            return self

        return instance.session.attribute(instance.node, self.name)

    def __set__(self, instance: Any, value: Any) -> None:
        instance.session.set_attribute(instance.node, self.name, value)

from typing import get_type_hints

class BaseOperator:
    """One runtime instance per node; publish persistent edits through session."""

    def __init__(self, session: 'ExecutionSession', node: 'NodeId') -> None:
        self.session = session
        self.node = node

    def __call__(self, source: Any, **kwargs: Any) -> Any:
        return source

    @classmethod
    def signature(cls) -> OperatorSignature:
        # Walk bases first. Overrides keep their slot, and a non-inlet can
        # shadow an inherited inlet without invoking its descriptor.
        members: dict[str, Any] = {}
        for base in reversed(cls.__mro__):
            members.update(vars(base))

        inlets = {
            name: InletSignature(
                annotation=descriptor.annotation,
                default=descriptor.default,
            )
            for name, descriptor in members.items()
            if isinstance(descriptor, Inlet)
        }

        return OperatorSignature(
            name=cls.__name__,
            inlets=inlets,
            revision=0,
            source_location=_source_location(cls),
            actions=_public_operator_methods(cls),
        )


def action(func: Callable[..., Any]) -> Callable[[BaseOperator], bool]:
    """Submit an instance method to the session worker when called without arguments.

    The worker resolves the original method's inlet parameters and emits any
    yielded progress values. The caller gets the submission result immediately.
    """
    @wraps(func)
    def submit(self: BaseOperator) -> bool:
        return self.session.invoke_action(self.node, MethodType(func, self))

    return submit


class OperatorFunction(BaseOperator):
    _function: ClassVar[Callable[..., Any]]

    @classmethod
    def signature(cls) -> OperatorSignature:
        signature = OperatorSignature.from_func(cls._function, revision=0)
        return replace(signature, actions=_public_operator_methods(cls))

    def __call__(self, **kwargs: Any) -> Any:
        return self.__class__._function(**kwargs)


def operator_function(func: Callable[..., Any]) -> type[OperatorFunction]:
    """Adapt a callable to a node-owned operator without invoking it."""
    class WrappedOperator(OperatorFunction):
        _function = staticmethod(func)

    WrappedOperator.__name__ = getattr(func, "__name__", type(func).__name__)
    WrappedOperator.__qualname__ = getattr(func, "__qualname__", WrappedOperator.__name__)
    WrappedOperator.__module__ = getattr(func, "__module__", type(func).__module__)
    WrappedOperator.__doc__ = func.__doc__
    return WrappedOperator


def _unchanged_definitions(before: str, after: str) -> set[str]:
    """Compare complete classes/functions and their named Python dependencies.

    Module-level changes conservatively replace all instances. Dynamic Python
    dependencies cannot be inferred completely from source alone.
    """
    def collect(source: str) -> tuple[dict[str, list[ast.AST]], list[str]]:
        definitions: dict[str, list[ast.AST]] = {}
        statements: list[str] = []
        for statement in ast.parse(source).body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                definitions.setdefault(statement.name, []).append(statement)
            else:
                statements.append(ast.dump(statement, include_attributes=False))
        return definitions, statements

    old, old_statements = collect(before)
    new, new_statements = collect(after)
    if old_statements != new_statements:
        return set()
    changed = {
        name for name in old.keys() | new.keys()
        if [ast.dump(item, include_attributes=False) for item in old.get(name, [])]
        != [ast.dump(item, include_attributes=False) for item in new.get(name, [])]
    }
    dependencies = {
        name: {
            child.id for definition in definitions for child in ast.walk(definition)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
        }
        for name, definitions in new.items()
    }
    while affected := {
        name for name, names in dependencies.items()
        if name not in changed and names & changed
    }:
        changed.update(affected)
    return new.keys() - changed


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

def _execute_script(
    script: str, *, 
    session: ExecutionSession | None = None,
    name: str = "<script>"
) -> dict[str, type[BaseOperator]]:
    """Run a script and normalize its exported callables to operator classes.

    With `__all__`, exactly the listed names are exposed. Without it, the
    public callables defined in the script itself are exposed.

    Raises:
        Exception: whatever the script raises, or ValueError for a bad `__all__`.
    """
    module = ModuleType(name)
    module.__package__ = ""
    sys.modules[name] = module

    namespace: dict[str, Any] = module.__dict__
    namespace["session"] = session # inject the execution session into the script's namespace
    exec(compile(script, name, "exec", dont_inherit=True), namespace)

    callables = {key: value for key, value in namespace.items() if callable(value)}

    if "__all__" in namespace:
        _validate_exported_names(namespace)
        exported = set(namespace["__all__"])
        selected = {key: value for key, value in callables.items() if key in exported}
    else:
        selected = {
            key: value
            for key, value in callables.items()
            if isinstance(key, str)
            and not key.startswith("_")
            and (
                getattr(value, "__module__", None) == name
                or (
                    inspect.isclass(value)
                    and value is not BaseOperator
                    and issubclass(value, BaseOperator)
                )
            )
        }
        
    # Keep the script namespace untouched: functions can still call one another.
    return {
        key: value if inspect.isclass(value) and issubclass(value, BaseOperator)
        else operator_function(value)
        for key, value in selected.items()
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


##############
# GRAPH SPEC #
##############

@dataclass(frozen=True)
class NodeId:
    id: str

class Link(NamedTuple):
    source: NodeId
    target: NodeId
    inlet: str

type NodeStatus = ExecutionStatus[Any]


class NodeSpec:
    def __init__(self, __operator__: OperatorHandle | None, kwargs: dict[str, Any]|None=None) -> None:
        self.__operator__ = __operator__
        self.kwargs = kwargs or dict()

    def __getitem__(self, key: str) -> Any:
        return self.kwargs[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.kwargs[key] = value

    def __contains__(self, key: str) -> bool:
        return key in self.kwargs

    def operator(self) -> OperatorHandle | None:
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
    __operator__: Callable | None
    kwargs: dict[str, Any]
    operator_error: BaseException | None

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
class _ActionCall:
    node: NodeId
    function: Callable[..., Any]
    name: str
    operator: BaseOperator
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
    def __init__(self, *, 
        cache_budget_bytes: int = 8 * 1024**3 # 8 GiB
    ) -> None:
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

    def action_inputs(
        self, graph: ExecutionGraphPlan, node: NodeId, action: Callable[..., Any],
        ctx: VideoContext, batch: FrameBatch,
    ) -> dict[str, Any]:
        # Bound methods already exclude self; inline functions need no special case.
        # An action with no inputs needs no upstream pipeline.
        params = tuple(inspect.signature(action).parameters.values())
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
        parameters = (
            type(operator).signature().inlets if isinstance(operator, BaseOperator)
            else inspect.signature(operator).parameters
        )
        for key, param in parameters.items():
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
                if error := data.get("operator_error"):
                    raise error
                operator = data["__operator__"]
                if operator is None:
                    raise RuntimeError(f"Operator for node {node.id!r} is not available")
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
    instances: Mapping[NodeId, BaseOperator],
    errors: Mapping[NodeId, BaseException],
) -> ExecutionGraphPlan:
    """Snapshot inputs and references to existing per-node operator instances."""
    execution_graph: ExecutionGraphPlan = nx.MultiDiGraph()
    for node_id, data in graph_spec.nodes(data=True):
        spec = data['spec']
        execution_graph.add_node(
            node_id,
            __operator__=instances.get(node_id),
            kwargs=dict(spec.kwargs),
            operator_error=errors.get(node_id),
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
    operator_instances_changed = Signal(frozenset)
    action_started = Signal(object, str)  # node, callable name
    action_progress = Signal(object, str, object)  # node, callable name, yielded value
    action_finished = Signal(object, str, object)  # node, callable name, exception or None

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

        # watch modules
        self._watched_modules: dict[Path, ModuleType] = {}
        self._watch_threads: dict[Path, Thread] = {}
        self._pending_module_reloads: set[str] = set()

        # Execution state
        self._script_status: NodeStatus = DirtyStatus()
        self._script_revision: int = 0

        self._graph_revision: int = 0
        self._execution_revision: int = 0
        self._operator_catalog: dict[OperatorHandle, type[BaseOperator]] = {}
        self._operator_signatures: dict[OperatorHandle, OperatorSignature] = {}
        self._operator_instances: dict[NodeId, BaseOperator] = {}
        self._dirty_operators: set[NodeId] = set(self._graph.nodes)
        self._operator_errors: dict[NodeId, BaseException] = {}
        
        self._node_status: dict[NodeId, NodeStatus] = {}
        self._executor = strategy()
        self._current_action_call: _ActionCall | None = None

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
            "init": self._script,
            "graph": {"nodes": nodes},
        }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        script = data["init"]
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

    def mark_script_dirty(self) -> None:
        with self._lock:
            self._script_status = DirtyStatus()
        self.events.script_status_changed.emit(self._script_status)
    
    def _update_script_status(self, status: NodeStatus) -> None:
        with self._lock:
            self._script_status = status
        self.events.script_status_changed.emit(status)

    

    """ Watched Modules
        stores the modules being watched for changes
    """
    def watch_module(self, module: ModuleType) -> None:
        if not isinstance(module, ModuleType):
            raise TypeError("watch_module() expects a module")

        filename = getattr(module, "__file__", None)
        if filename is None:
            raise ValueError(f"{module.__name__!r} has no source file")

        path = Path(filename).resolve()
        if path.suffix not in {".py", ".pyw"}:
            raise ValueError("Only Python source modules can be watched")

        with self._lock:
            if self._stop_event.is_set():
                return

            self._watched_modules[path] = module

            directory = path.parent
            if directory in self._watch_threads:
                return

            thread = Thread(
                target=self._watch_directory,
                args=(directory,),
                daemon=True,
            )
            self._watch_threads[directory] = thread
            thread.start()


    def _watch_directory(self, directory: Path) -> None:
        for changes in watch(
            directory,
            recursive=False,
            stop_event=self._stop_event,
            debounce=200,
            rust_timeout=250,
            raise_interrupt=False,
        ):
            changed_paths = {
                Path(filename).resolve()
                for _, filename in changes
            }

            with self._lock:
                if self._stop_event.is_set():
                    return

                changed_modules = {
                    module.__name__
                    for path, module in self._watched_modules.items()
                    if path in changed_paths
                }
                if not changed_modules:
                    continue

                self._pending_module_reloads.update(changed_modules)
                self._script_revision += 1
                self._execution_revision += 1
                status = DirtyStatus()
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
            signature = self._operator_signatures.get(op)
            if signature is None:
                return None
            return replace(signature, inlets=dict(signature.inlets))

    def _update_operator_catalog(
        self,
        new_classes: dict[OperatorHandle, type[BaseOperator]],
        new_signatures: dict[OperatorHandle, OperatorSignature],
    ) -> tuple[
        frozenset[OperatorHandle],
        frozenset[OperatorHandle],
        frozenset[OperatorHandle],
    ]:
        """Update catalog state. Caller must hold self._lock."""
        previous = self._operator_signatures
        added = frozenset(new_signatures.keys() - previous.keys())
        removed = frozenset(previous.keys() - new_signatures.keys())
        updated = frozenset(
            operator
            for operator in new_signatures.keys() & previous.keys()
            if new_signatures[operator] != previous[operator]
            or tuple(new_signatures[operator].inlets) != tuple(previous[operator].inlets)
        )

        self._operator_catalog = dict(new_classes)
        self._operator_signatures = dict(new_signatures)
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
            self._dirty_operators.add(node)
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
            self._operator_instances.pop(node, None)
            self._operator_errors.pop(node, None)
            self._dirty_operators.discard(node)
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
            call = self._action_edit_locked()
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
            call = self._action_edit_locked()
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

    """ Operator method """
    def operator_actions(self, node: NodeId) -> tuple[str, ...]:
        with self._lock:
            return self._actions_locked(node)

    def _actions_locked(self, node: NodeId) -> tuple[str, ...]:
        if node not in self._graph or not isinstance(self._script_status, SucceededStatus):
            return ()
        handle = self._graph.nodes[node]["spec"].operator()
        signature = self._operator_signatures.get(handle)
        return signature.actions if signature else ()

    def action_running(self) -> bool:
        with self._lock:
            return self._current_action_call is not None

    def operator_action(self, node: NodeId, name: str) -> Callable[..., Any] | None:
        """Return a public bound method for ordinary, caller-thread invocation."""
        with self._lock:
            if (
                self._stop_event.is_set() or node in self._dirty_operators
                or name not in self._actions_locked(node)
            ):
                return None
            operator = self._operator_instances.get(node)
        if operator is None:
            return None
        method = getattr(operator, name, None)
        return method if callable(method) else None

    def invoke_action(self, node: NodeId, action: Callable[..., Any]) -> bool:
        """Submit a callable for worker-side input resolution and execution.

        One pending/running action is allowed. Submission never executes user code.
        Generator yields are progress values; plain callables run until they return.
        """
        if not callable(action):
            raise TypeError("An action must be callable")
        name = getattr(action, "__name__", type(action).__name__)
        bound_owner = action.__self__ if inspect.ismethod(action) else None
        with self._lock:
            if (
                self._current_action_call is not None or self._stop_event.is_set()
                or not isinstance(self._script_status, SucceededStatus)
                or node in self._dirty_operators or node not in self._operator_instances
            ):
                return False
            operator = self._operator_instances[node]
            if isinstance(bound_owner, BaseOperator) and bound_owner is not operator:
                return False
            self._current_action_call = _ActionCall(
                node, action, name, operator, self._context,
                self._graph_revision, self._script_revision,
            )
            return True

    def _check_action_locked(self, call: _ActionCall) -> None:
        if (
            self._stop_event.is_set()
            or call.script_revision != self._script_revision
            or call.graph_revision != self._graph_revision
            or self._operator_instances.get(call.node) is not call.operator
        ):
            raise RuntimeError("Action interrupted by a document edit or session shutdown")

    def _action_edit_locked(self) -> _ActionCall | None:
        # A generator can commit multiple times. Only its own writes advance
        # its revision. An intervening GUI edit must win, even mid-step.
        if current_thread() is self and self._current_action_call is not None:
            self._check_action_locked(self._current_action_call)
            return self._current_action_call
        return None

    def _run_operator_action(self, call: _ActionCall) -> None:
        """Run the submitted callable exclusively; yields report progress, not previews."""
        error: BaseException | None = None
        steps: Iterator[Any] | None = None
        try:
            with self._lock:
                self._check_action_locked(call)
                graph = _prepare_graph(self._graph, self._operator_instances, self._operator_errors)
                batch = self._executor.snapshot()
            self.events.action_started.emit(call.node, call.name)
            inputs = self._executor.action_inputs(
                graph, call.node, call.function, call.ctx, batch,
            )
            with self._lock:
                self._check_action_locked(call)
            result = call.function(**inputs)
            if inspect.iscoroutine(result):
                result.close()
                raise TypeError("Actions must be synchronous callables or iterators")
            steps = result if isinstance(result, Iterator) else iter(())
            done = object()
            while True:
                with self._lock:
                    self._check_action_locked(call)
                step = next(steps, done)
                with self._lock:
                    self._check_action_locked(call)
                if step is done:
                    break
                self.events.action_progress.emit(call.node, call.name, step)
                # Samples belong to this action's input snapshot. Do not publish
                # them into caches that its own attribute edits may invalidate.
                batch.computed.clear()
        except BaseException as exc:
            error = exc
        finally:
            # Run generator cleanup even when a revision check interrupts the job.
            close = getattr(steps, "close", None)
            if callable(close):
                try:
                    close()
                except BaseException as exc:
                    if error is None:
                        error = exc
            with self._lock:
                self._current_action_call = None
            self.events.action_finished.emit(call.node, call.name, error)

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

    def _instantiate_operators(self, script_revision: int | None) -> bool:
        """Construct on the worker, installing only results that are still current."""
        with self._lock:
            if (
                script_revision != self._script_revision
                or not isinstance(self._script_status, SucceededStatus)
                or self._stop_event.is_set()
            ):
                return False
            pending = tuple(self._dirty_operators)

        for node in pending:
            with self._lock:
                if script_revision != self._script_revision or self._stop_event.is_set():
                    return False
                if node not in self._graph or node not in self._dirty_operators:
                    continue
                spec = self._graph.nodes[node]["spec"]
                handle = spec.operator()
                operator_class = self._operator_catalog.get(handle)

            instance: BaseOperator | None = None
            error: BaseException | None = None
            try:
                if operator_class is None:
                    name = handle.name if handle is not None else "<unassigned>"
                    raise LookupError(f"Operator {name!r} is not available")
                # Constructors are user code; they must never hold the session lock.
                instance = operator_class(self, node)
            except BaseException as exc:
                error = exc

            with self._lock:
                if script_revision != self._script_revision or self._stop_event.is_set():
                    return False
                if (
                    node not in self._graph
                    or self._graph.nodes[node]["spec"] is not spec
                    or self._operator_catalog.get(handle) is not operator_class
                ):
                    continue
                self._dirty_operators.discard(node)
                self._operator_instances.pop(node, None)
                self._operator_errors.pop(node, None)
                if error is not None:
                    self._operator_errors[node] = error
                    self._node_status[node] = FailedStatus(reason=error)
                else:
                    assert instance is not None
                    self._operator_instances[node] = instance
            self.events.operator_instances_changed.emit(frozenset({node}))
            if error is not None:
                self.events.node_status_changed.emit(frozenset({node}))

        with self._lock:
            return not self._dirty_operators

    def run(self)->None:
        """ runs on the background thread and executes operators as needed """
        delay = 0.0
        loaded_script: str = ""
        loaded_script_revision: int | None = None


        print("Starting engine run loop")

        while not self._stop_event.wait(delay): # 
            with self._lock:
                call = self._current_action_call
            if call is not None:
                self._run_operator_action(call)
                continue

            # EXECUTE Script
            with self._lock:
                script_is_dirty = isinstance(self._script_status, DirtyStatus)
                script_snapshot = self._script
                script_revision = self._script_revision
                module_reloads = self._pending_module_reloads.copy()

            if script_is_dirty: # TODO: consider using a threading.Event instead of repedatly checking the flag
                print("Executing script...")
                begin = time.perf_counter()
                try:
                    # reload watched modules
                    importlib.invalidate_caches()

                    for module_name in sorted(module_reloads):
                        importlib.reload(sys.modules[module_name])

                    # Execute the script and collect new operator classes and signatures.
                    namespace = dict()
                    namespace["session"] = self
                    exec(script_snapshot, namespace)
                    new_classes = {
                        OperatorHandle(name): operator_class
                        for name, operator_class in namespace.items()
                        if isinstance(operator_class, type) and issubclass(operator_class, BaseOperator)
                    }
                    # new_classes = {
                    #     OperatorHandle(name): operator_class
                    #     for name, operator_class in _execute_script(
                    #         script_snapshot,
                    #         session=self,
                    #     ).items()
                    # }
                    unchanged = _unchanged_definitions(loaded_script, script_snapshot)

                    # If any modules were reloaded, we need to check for unchanged definitions carefully.
                    if module_reloads:
                        # Local definitions might depend on a changed module.
                        unchanged.clear()

                        if script_snapshot == loaded_script:
                            with self._lock:
                                previous_classes = dict(self._operator_catalog)

                            for handle, new_class in new_classes.items():
                                old_class = previous_classes.get(handle)
                                if old_class is None:
                                    continue

                                old_definition = getattr(old_class, "_function", old_class)
                                new_definition = getattr(new_class, "_function", new_class)

                                if (
                                    old_definition is new_definition
                                    and new_definition.__module__ != "<script>"
                                    and new_definition.__module__ not in module_reloads
                                ):
                                    unchanged.add(handle.name)

                    # Compute the new operator signatures after executing the script.
                    new_signatures = {
                        handle: operator_class.signature()
                        for handle, operator_class in new_classes.items()
                    }

                except BaseException as exc:
                    status = FailedStatus(reason=exc)
                    with self._lock:
                        if script_revision != self._script_revision or self._stop_event.is_set():
                            continue
                        self._script_status = status
                    
                    print(f"Error executing script: {exc}")
                    traceback.print_exc()
                    self.events.script_status_changed.emit(status)

                else:
                    with self._lock:
                        if script_revision != self._script_revision or self._stop_event.is_set():
                            continue

                        self._pending_module_reloads.difference_update(module_reloads)

                        # Commit this attempt's state.
                        previous_signatures = self._operator_signatures
                        potentially_changed = {
                            operator
                            for operator in previous_signatures.keys() | new_signatures.keys()
                            if operator.name not in unchanged
                            or operator not in previous_signatures
                            or operator not in new_signatures
                            or tuple(previous_signatures[operator].inlets.items())
                            != tuple(new_signatures[operator].inlets.items())
                            or previous_signatures[operator].actions != new_signatures[operator].actions
                        }
                        for handle, signature in new_signatures.items():
                            if handle not in potentially_changed:
                                # Keep the class and instances together for unchanged definitions.
                                new_classes[handle] = self._operator_catalog[handle]
                                new_signatures[handle] = replace(
                                    previous_signatures[handle],
                                    source_location=signature.source_location,
                                )
                            else:
                                new_signatures[handle] = replace(
                                    signature, name=handle.name, revision=script_revision,
                                )
                        catalog_changes = self._update_operator_catalog(new_classes, new_signatures)
                        self._dirty_operators.update(self._nodes_using_locked(*potentially_changed))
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

            ready = self._instantiate_operators(loaded_script_revision)
            with self._lock:
                action_pending = self._current_action_call is not None
            if ready and not action_pending:
                self._evaluate_current(loaded_script_revision)

            # -> wait for cooldown to avoid excessive re-evaluation
            if self._stop_event.wait(self._preview_interval):
                break 

        # A request accepted just before shutdown still receives completion.
        with self._lock:
            pending = self._current_action_call
        if pending is not None:
            self._run_operator_action(pending)
        with self._lock:
            self._operator_instances.clear()
            self._operator_errors.clear()

    def _evaluate_current(
        self,
        loaded_script_revision: int | None,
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
            graph = _prepare_graph(self._graph, self._operator_instances, self._operator_errors)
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

        # stop all watch threads before exiting the stop method
        with self._lock:
            watchers = tuple(self._watch_threads.values())

        for thread in watchers:
            if thread is not current_thread():
                thread.join()

    def node_status(self, node: NodeId) -> NodeStatus:
        with self._lock:
            return self._node_status.get(node, DirtyStatus())

