from __future__ import annotations
import copy
import time
from typing import Callable, Iterable, Self, TypedDict, Any
from threading import Event, Thread, Lock, current_thread
import inspect
from dataclasses import dataclass

from myutils.relations import ManyToOneRelation
from myutils.source_diff import ast_functions_diff
import networkx as nx
from psygnal import Signal, SignalGroup
from myutils.relations import ManyToOneRelation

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

############
# PROVIDER #
############

# utils
def _execute_script(script: str) -> dict[str, Callable]:
    namespace:dict[str, Any] = {}
    exec(script, namespace)
    new_functions = {
        k: v 
        for k, v in namespace.items()
        if callable(v)
    }
    return new_functions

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
        return OperatorSignature(name=func.__name__, inlets=inlets, revision=revision)



##############
# GRAPH SPEC #
##############

@dataclass(frozen=True)
class NodeId:
    id: str


type NodeStatus = ExecutionStatus[Any]


class NodeSpec(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]


from typing import TypedDict, TYPE_CHECKING
if TYPE_CHECKING:
    GraphSpec = nx.MultiDiGraph[NodeId, NodeSpec]
else:
    GraphSpec = nx.MultiDiGraph

############
# EXECUTOR #
############
if TYPE_CHECKING:
    ExecutionGraphPlan = nx.MultiDiGraph[NodeId, ExecutionNode]
else:
    ExecutionGraphPlan = nx.MultiDiGraph

class ExecutionNode(TypedDict):
    __operator__: Callable # todo rename to func
    kwargs: dict[str, Any]

class NodeExecutionError(Exception):
    def __init__(self, node: NodeId, reason: Exception) -> None:
        self.node = node
        self.reason = reason
        
        super().__init__(f"Node {node}: {reason}")


ExecutionResult = dict[NodeId, Any]



class EagerGraphExecutorStrategy:
    def __init__(self)->None:
        self._functions: dict[OperatorHandle, Callable] = {}
        self.cache: MemoryCache[NodeId, Any] = MemoryCache()

    def execute(
        self,
        execution_graph: ExecutionGraphPlan,
        targets: Iterable[NodeId],
        *,
        callback: Callable[[NodeId, NodeStatus], None]
    ) -> ExecutionResult:
        """Evaluate using a supplied working cache, or this strategy's cache synchronously."""
        targets = tuple(targets)
        if len(targets) == 0:
            return {}

        # determine the subgraph containing all required nodes for execution
        required = set(targets)
        for target in targets:
            required.update(nx.ancestors(execution_graph, target))
        subgraph:ExecutionGraphPlan = execution_graph.subgraph(required)

        # determine the execution order of nodes in the subgraph
        order = tuple(nx.topological_sort(subgraph))
        memo: dict[NodeId, Any] = {}
        for current in order:
            callback(current, RunningStatus())

            # check cache before executing operator
            if current in self.cache:
                memo[current] = self.cache[current]
                callback(current, SucceededStatus(value=memo[current]))
                continue

            # resolve inputs
            kwargs = subgraph.nodes[current]['kwargs']
            assert isinstance(kwargs, dict)

            resolved_kwargs = {
                key: value for key, value in kwargs.items()
                if not isinstance(value, NodeId)
            }

            for source, _, inlet in subgraph.in_edges(current, keys=True):
                resolved_kwargs[inlet] = memo[source]

            # execute node
            try:
                start_time = time.process_time()
                resolved_operator = subgraph.nodes[current]['__operator__']
                result = resolved_operator(**resolved_kwargs)
                duration_seconds = time.process_time() - start_time
            except Exception as exc:
                callback(current, FailedStatus(reason=exc))
                raise NodeExecutionError(current, exc) from exc
            else:
                memo[current] = result
                self.cache.save(current, result)
                callback(current, SucceededStatus(value=result, duration_seconds=duration_seconds))

        return {node: memo[node] for node in memo}


@dataclass(frozen=True)
class VideoContext:
    frames: frozenset[int]


type Processor = Callable[[VideoContext], Any]
type Pipeline = dict[NodeId, Processor]


class StagedGraphExecutorStrategy:
    def __init__(self):
        self.cache = MemoryCache()

    def execute(
        self,
        execution_graph: ExecutionGraphPlan,
        targets: Iterable[NodeId],
        *,
        callback: Callable[[NodeId, NodeStatus], None],
        ctx: VideoContext,
    ) -> ExecutionResult:

        targets = tuple(targets)
        if not targets:
            return {}

        # Collect required nodes
        required = set(targets)
        for target in targets:
            required.update(nx.ancestors(execution_graph, target))

        graph = execution_graph.subgraph(required)
        ordered_nodes = tuple(nx.topological_sort(graph))

        # Pipeline and contextual memo
        pipeline: Pipeline = {}
        memo: dict[tuple[NodeId, VideoContext], Any] = {}

        def manage(node: NodeId, processor: Processor) -> Processor:
            """Add execution notifications and memoization."""
            def managed(ctx: VideoContext) -> Any:
                key = (node, ctx)

                if key in memo:
                    return memo[key]

                callback(node, RunningStatus())

                try:
                    start = time.perf_counter()
                    result = processor(ctx)
                    duration = time.perf_counter() - start

                except Exception as exc:
                    callback(node, FailedStatus(reason=exc))

                    if isinstance(exc, NodeExecutionError):
                        raise

                    raise NodeExecutionError(node, exc) from exc

                memo[key] = result

                callback(
                    node,
                    SucceededStatus(
                        value=result,
                        duration_seconds=duration,
                    ),
                )

                return result

            return managed

        # Stage 1: Build pipeline
        for node in ordered_nodes:
            data = graph.nodes[node]
            kwargs = dict(data["kwargs"])

            # Connect upstream processors
            for source, _, inlet in graph.in_edges(node, keys=True):
                kwargs[inlet] = pipeline[source]

            try:
                operator = data["__operator__"]
                processor: Processor = operator(**kwargs)

            except Exception as exc:
                callback(node, FailedStatus(reason=exc))
                raise NodeExecutionError(node, exc) from exc

            pipeline[node] = manage(node, processor)

        # Stage 2: Execute pipeline
        return {
            target: pipeline[target](ctx)
            for target in targets
        }


def _prepare_graph(
    graph_spec: nx.MultiDiGraph[NodeId, Any],
    catalog: dict[OperatorHandle, Callable]
) -> ExecutionGraphPlan:
    """"""
    execution_graph: ExecutionGraphPlan = nx.MultiDiGraph()
    for node, attributes in graph_spec.nodes(data=True):
        operator_handle: OperatorHandle = attributes["__operator__"]
        execution_graph.add_node(
            node,
            __operator__=catalog.get(operator_handle),
            kwargs=dict(attributes["kwargs"])
        )
    for source, target, key in graph_spec.edges(keys=True):
        execution_graph.add_edge(source, target, key=key)

    return execution_graph

def serialize_graph_spec(graph: GraphSpec) -> dict[str, Any]:
    serialized: dict[str, Any] = {
        "nodes": {},
        "links": []
    }
    for node_id, config in graph.nodes(data=True):
        serialized["nodes"][node_id.id] = {
            "__operator__": config["__operator__"].name,
            "kwargs": dict(config["kwargs"])
        }
    for source, target, inlet in graph.edges(keys=True):
        serialized["links"].append({
            "source": source.id,
            "target": target.id,
            "inlet": inlet
        })
    return serialized


def deserialize_graph_spec(serialized: dict[str, Any]) -> GraphSpec:
    if not isinstance(serialized, dict):
        raise ValueError("Graph must contain nodes and links")
    nodes, links = serialized["nodes"], serialized["links"]
    if not isinstance(nodes, dict) or not isinstance(links, list):
        raise ValueError("Graph nodes must be an object and links must be a list")
    graph: GraphSpec = nx.MultiDiGraph()
    for node_id, config in nodes.items():
        if (
            not isinstance(node_id, str)
            or not isinstance(config, dict)
            or not isinstance(config.get("__operator__"), str)
            or not isinstance(config.get("kwargs"), dict)
        ):
            raise ValueError("Each node needs a string ID, operator name, and kwargs object")
        graph.add_node(NodeId(node_id),
            __operator__=OperatorHandle(config["__operator__"]),
            kwargs=dict(config["kwargs"]),
        )
    occupied_inlets: set[tuple[NodeId, str]] = set()
    for link in links:
        if not isinstance(link, dict) or not all(
            isinstance(link.get(key), str) for key in ("source", "target", "inlet")
        ):
            raise ValueError("Each link needs source, target, and inlet strings")
        source, target, inlet = NodeId(link["source"]), NodeId(link["target"]), link["inlet"]
        if source not in graph or target not in graph:
            raise ValueError("Both link endpoints must exist")
        if (target, inlet) in occupied_inlets:
            raise ValueError(f"Inlet already connected: {target!r}.{inlet!r}")
        graph.add_edge(source, target, key=inlet)
        occupied_inlets.add((target, inlet))
    return graph


###########
# SESSION #
###########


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

    # Selection: controls evaluation/display without modifying the document.
    current_node_changed = Signal()


class ExecutionSession(Thread):
    """Shared document state protected by _lock; user code runs on snapshots.

    Graph structure and input mappings are copied, but input/result objects are
    shared references and must not be mutated in place during execution.
    Private state helpers require the caller to hold _lock; events are emitted
    after unlocking. Subscribers should reread current state when notified.
    """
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
        for attributes in self._graph.nodes.values():
            attributes["kwargs"] = dict(attributes["kwargs"])
        self._operators_index: ManyToOneRelation[NodeId, OperatorHandle] = ManyToOneRelation()
        # init operator_index
        for node, node_data in self._graph.nodes(data=True):
            if operator := node_data.get("__operator__"):
                self._operators_index.set(node, operator)
        
        # Execution state
        self._script_status: NodeStatus = DirtyStatus()
        self._script_revision: int = 0
        self._execution_revision: int = 0
        self._operator_catalog: dict[OperatorHandle, OperatorSignature] = {}
        
        self._node_status: dict[NodeId, NodeStatus] = {}
        self._executor = strategy()

        # Selection
        self._current_node: NodeId | None = None

        # Execution control and subscriptions
        self._stop_event = Event()
        self._lock = Lock()

    """ serialization """
    def asdict(self) -> dict:
        with self._lock:
            return {
                "strategy": self._executor.__class__.__name__,
                "script": self._script,
                "graph": serialize_graph_spec(self._graph)
            }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        assert 'script' in data and 'graph' in data
        strategy_name = data.get('strategy')
        strategy: type[EagerGraphExecutorStrategy] | type[StagedGraphExecutorStrategy] = EagerGraphExecutorStrategy
        match strategy_name:
            case "EagerGraphExecutorStrategy":
                strategy = EagerGraphExecutorStrategy
            case "StagedGraphExecutorStrategy":
                strategy = StagedGraphExecutorStrategy
            case "TwoPassGraphExecutorStrategy":
                strategy = TwoPassGraphExecutorStrategy
            case _:
                print("default to EagerGraphExecutorStrategy")
                strategy = EagerGraphExecutorStrategy
        script = data['script']
        graph = deserialize_graph_spec(data['graph'])
        return cls(strategy=strategy, script=script, graph=graph)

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
            return OperatorSignature(signature.name, dict(signature.inlets), signature.revision)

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
            self._graph.add_node(node, __operator__=operator, kwargs={})
            if operator is not None:
                self._operators_index.set(node, operator)
            invalidated_nodes = self._invalidate_nodes(node)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
        self.events.nodes_changed.emit(frozenset({node}), frozenset())

    def remove_node(self, node: NodeId) -> None:
        with self._lock:
            removed_links = frozenset(self._links_locked(node))
            downstream_targets = {
                link.target for link in removed_links
                if link.source == node and link.target != node
            }

            if op := self._graph.nodes[node].get("__operator__"):
                self._operators_index.delete(node, op)
            self._graph.remove_node(node)
            self._node_status.pop(node, None)
            self._executor.cache.remove(node)
            selection_changed = self._current_node == node
            if selection_changed:
                self._current_node = None

            invalidated_nodes = self._invalidate_nodes(*downstream_targets)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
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
            invalidated_nodes = self._invalidate_nodes(dst)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
        self.events.links_changed.emit(frozenset({Link(src, dst, inlet)}), frozenset())
    
    def remove_link(self, src: NodeId, dst: NodeId, inlet: str) -> None:
        with self._lock:
            if not self._graph.has_edge(src, dst, key=inlet):
                raise KeyError(f"Link not found: {src!r} -> {dst!r}.{inlet!r}")
            self._graph.remove_edge(src, dst, key=inlet)
            invalidated_nodes = self._invalidate_nodes(dst)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
        self.events.links_changed.emit(frozenset(), frozenset({Link(src, dst, inlet)}))

    """ Attributes
        stores the arguments for each node's operator
    """
        
    def attributes(self, node: NodeId) -> Iterable[str]:
        with self._lock:
            return tuple(self._graph.nodes[node]["kwargs"])

    def attribute(self, node: NodeId, key: str) -> Any:
        with self._lock:
            return self._graph.nodes[node]["kwargs"][key]

    def set_attribute(self, node: NodeId, key: str, value: Any) -> None:
        assert value is not inspect._empty
        with self._lock:
            node_config = self._graph.nodes[node]
            kwargs = dict(node_config["kwargs"])
            kwargs[key] = value
            node_config["kwargs"] = kwargs
            invalidated_nodes = self._invalidate_nodes(node)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
        self.events.attributes_changed.emit(frozenset({node}))

    def unset_attribute(self, node: NodeId, key: str) -> None:
        with self._lock:
            node_config = self._graph.nodes[node]
            if key not in node_config["kwargs"]:
                return

            kwargs = dict(node_config["kwargs"])
            del kwargs[key]
            node_config["kwargs"] = kwargs
            invalidated_nodes = self._invalidate_nodes(node)
        if invalidated_nodes:
            self.events.node_status_changed.emit(invalidated_nodes)
        self.events.attributes_changed.emit(frozenset({node}))

    # note: operator dont change during runtime
    def operator_of(self, node: NodeId) -> OperatorHandle | None:
        with self._lock:
            return self._graph.nodes[node].get('__operator__')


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

    def _invalidate_nodes_using(self, *operators: OperatorHandle) -> frozenset[NodeId]:
        """Invalidate state without notifications. Caller must hold _lock."""
        return self._invalidate_nodes(*self._nodes_using_locked(*operators))

    def _invalidate_nodes(self, *nodes: NodeId) -> frozenset[NodeId]:
        """Invalidate state and return affected IDs. Caller must hold _lock."""
        # A removal with no descendants still invalidates an in-flight plan.
        self._execution_revision += 1
        if not nodes:
            return frozenset()

        affected = set(nodes)
        for node in nodes:
            affected.update(nx.descendants(self._graph, node))

        self._node_status.update({
            node: DirtyStatus()
            for node in affected
        })
        self._executor.cache.remove(*affected)
        return frozenset(affected)

    def start(self) -> None:
        """Start the auto-evaluation engine."""

        # Start the execution thread for the graph engine
        super().start()

    def run(self)->None:
        """ runs on the background thread and executes operators as needed """
        delay = 0.0
        cooldown = 1/60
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
                        invalidated_nodes = self._invalidate_nodes_using(*potentially_changed)
                        loaded_script = script_snapshot
                        loaded_script_revision = script_revision
                        status = SucceededStatus(
                            value=None,
                            duration_seconds=time.perf_counter() - begin,
                        )
                        self._script_status = status

                    self.events.script_status_changed.emit(status)
                    if invalidated_nodes:
                        self.events.node_status_changed.emit(invalidated_nodes)
                    if any(catalog_changes):
                        self.events.operators_changed.emit(*catalog_changes)

            # Snapshot shared state briefly; user code never holds the session lock.
            with self._lock:
                current_node = self._current_node
                can_execute = (
                    not self._stop_event.is_set()
                    and loaded_script_revision == self._script_revision
                    and isinstance(self._script_status, SucceededStatus)
                    and current_node is not None
                    and current_node in self._graph
                    and isinstance(self._node_status.get(current_node, DirtyStatus()), DirtyStatus)
                )
                if can_execute:
                    execution_revision = self._execution_revision
                    execution_graph = _prepare_graph(self._graph, operators_cache)
                    # evaluation_cache: MemoryCache[NodeId, Any] = MemoryCache()
                    # for node, value in self._executor.cache.items():
                    #     evaluation_cache.save(node, value)

            if can_execute:
                assert current_node is not None
                new_statuses: dict[NodeId, NodeStatus] = {}

                def record_status(node: NodeId, status: NodeStatus) -> None:
                    new_statuses[node] = status

                try:
                    self._executor.execute(
                        execution_graph,
                        targets=(current_node,),
                        callback=record_status,
                        # cache=evaluation_cache,
                    )
                except BaseException as exc:
                    # Planning failures and failed dependencies must also leave
                    # the selected target in a terminal state, without killing run().
                    for node, status in tuple(new_statuses.items()):
                        if isinstance(status, RunningStatus):
                            new_statuses[node] = FailedStatus(reason=exc)
                    if not isinstance(new_statuses.get(current_node), FailedStatus):
                        new_statuses[current_node] = FailedStatus(reason=exc)

                with self._lock:
                    if (
                        execution_revision != self._execution_revision
                        or loaded_script_revision != self._script_revision
                        or self._stop_event.is_set()
                    ):
                        continue  # Discard both statuses and private cache writes.
                    # for node, value in evaluation_cache.items():
                    #     self._executor.cache.save(node, value)
                    self._node_status.update(new_statuses)
                    changed_nodes = frozenset(new_statuses)

                if changed_nodes:
                    self.events.node_status_changed.emit(changed_nodes)

            # -> wait for cooldown to avoid excessive re-evaluation
            if self._stop_event.wait(cooldown): 
                break 

    def stop(self) -> None:
        # stop the execution thread for the graph engine
        self._stop_event.set()
        if self.is_alive() and current_thread() is not self:
            self.join()

    def node_status(self, node: NodeId) -> NodeStatus:
        with self._lock:
            return self._node_status.get(node, DirtyStatus())


# signatures = evaluate_script(script_snapshot)
# executor.invalidate(invalidated_nodes)
# EagerScriptProvider()
# executor = EagerExecutor()

# graph_snapshot = graph_with_real_operators = prepare_graph(graph, operators)
# statuses = executor.execute_graph(
#     graph_snapshot,
#     targets=(current_node,),
# )
