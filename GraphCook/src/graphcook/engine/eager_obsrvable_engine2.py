from queue import Queue
import time
from typing import Callable, Iterable, Self, TypedDict, Any, cast
from threading import Event, Thread, Lock
import inspect
from dataclasses import dataclass

from ..core.graph import Graph, Link, descendants, topological_sort
from ..core.changes import (
    MappingChanges, ObservableValue, ObservableDict, ValueChange
)
from ..core.observable_graph import ObservableGraph, GraphChange
from ..core.execution_status import (
    SucceededStatus, FailedStatus, DirtyStatus, RunningStatus
)
from ..core.cache import MemoryCache
from ..core.execution_status import (
    ExecutionStatus, 
    SucceededStatus,
    DirtyStatus, 
    RunningStatus, 
    SucceededStatus, 
    FailedStatus
)
from ..core.graph_index import GraphAttributeIndex


########
# DATA #
########


EMPTY = inspect.Parameter.empty
OPERATOR_ATTRIBUTE = "__operator__"

@dataclass(frozen=True)
class OperatorHandle:
    name: str

@dataclass(frozen=True)
class NodeId:
    id: str

class _NodeConfig(TypedDict):
    __operator__: OperatorHandle
    kwargs: dict[str, Any]

type NodeStatus = ExecutionStatus[Any]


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
        sig = signature(func, eval_str=True)
        inlets = {
            name: InletSignature(
                annotation=param.annotation, 
                default=param.default
            )
            for name, param in sig.parameters.items()
        }
        return OperatorSignature(name=func.__name__, inlets=inlets, revision=revision)

ExecutionResult = dict[NodeId, Any]


def _execute_script(script: str) -> dict[str, Callable]:
    namespace:dict[str, Any] = {}
    exec(script, namespace)
    new_functions = {
        k: v 
        for k, v in namespace.items()
        if callable(v)
    }
    return new_functions



class NodeExecutionError(Exception):
    def __init__(self, node: NodeId, reason: Exception) -> None:
        self.node = node
        self.reason = reason
        
        super().__init__(f"Node {node}: {reason}")


def _execute_graph(
    resolved_graph: Graph[NodeId, _NodeConfig], 
    resolved_operators: dict[OperatorHandle, Callable],
    *,
    cache: MemoryCache[NodeId, Any],
    callback: Callable[[NodeId, NodeStatus], None],
    nodes: Iterable[NodeId] = (),   # empty = whole graph
) -> ExecutionResult:
    """execute the plan.

    Args:
        resolved_graph: The resolved graph to execute.
        provider: The script provider to resolve operators.
        cache: The memory cache to use for storing intermediate results.
                This will mutate(!) the cache with the results of executed nodes.
                todo: do not mutate the cache directly; consider updating the cache wiith the returned results.
        callback: A callback function to report node status updates.
        nodes: Nodes to execute together with their ancestors. Empty means the whole graph.

    Returns:
        A dictionary mapping node IDs to their execution results.
    """
    memo: dict[NodeId, Any] = {}
    for current in topological_sort(resolved_graph, *nodes):
        callback(current, RunningStatus())

        # check cache before executing operator
        if current in cache:
            memo[current] = cache[current]
            callback(current, SucceededStatus(value=memo[current]))
            continue

        # get node attributes
        attributes = resolved_graph.attributes(current)

        # resolve operator handle
        operator_handle: OperatorHandle = attributes["__operator__"]
        try:
            resolved_operator = resolved_operators[operator_handle]
        except KeyError as exc:
            callback(current, FailedStatus(reason=exc))
            raise NodeExecutionError(current, exc) from exc

        # resolve inputs
        kwargs = attributes['kwargs']
        assert isinstance(kwargs, dict)
        # Links are authoritative for connected inputs, including after
        # a connection represented by a NodeId attribute is removed.
        resolved_kwargs = {
            key: value for key, value in kwargs.items()
            if not isinstance(value, NodeId)
        }
        for link in resolved_graph.in_links(current):
            resolved_kwargs[link.inlet] = memo[link.source]

        # execute node
        try:
            start_time = time.process_time()
            result = resolved_operator(**resolved_kwargs)
            duration_seconds = time.process_time() - start_time
        except Exception as exc:
            callback(current, FailedStatus(reason=exc))
            raise NodeExecutionError(current, exc) from exc
        else:
            memo[current] = result
            cache.save(current, result)
            callback(current, SucceededStatus(value=result, duration_seconds=duration_seconds))

    return {node: memo[node] for node in memo}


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

from ..core.graph import GraphProtocol


class EagerExecutionSession(Thread):
    def __init__(self, 
        script: str="", 
        graph:Graph[NodeId, _NodeConfig]|None=None
    )->None:
        super().__init__(daemon=True)

        self._stop_event = Event()
        # config
        self.script: ObservableValue[str] = ObservableValue(script)
        self.graph: ObservableGraph[NodeId, _NodeConfig] = ObservableGraph(graph)
        self.current_node: ObservableValue[NodeId | None] = ObservableValue(None)

        self._lock = Lock()

        # self.current_node.listen(lambda change: -> if current_node is _dirty, trigger execution)
        # execution state
        self.script_status: ObservableValue[NodeStatus] = ObservableValue(DirtyStatus())
        self.operator_catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self.statuses: ObservableDict[NodeId, NodeStatus] = ObservableDict()
        self.node_cache = MemoryCache[NodeId]()

        # execution control
        # invalidator
        self._script_dirty: bool = True
        self._operators_dirty: set[str] = set()
        self._unsubscribe_script: Callable | None = None
        self._unsubscribe_graph: Callable | None = None

        # inverse mapping for operator handles to nodes
        self._operator_index = GraphAttributeIndex[NodeId, OperatorHandle](
            self.graph,
            OPERATOR_ATTRIBUTE
        )
        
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

    def start(self) -> None:
        """Start the auto-evaluation engine."""

        # Define a callback to mark the script as dirty and schedule execution when it changes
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
            
        self._unsubscibe_script = self.script.listen(mark_script_dirty_and_schedule_execution)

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

        self._unsubscribe_graph = self.graph.listen(lambda change: mark_downstream_node_changes_dirty_and_schedule_execution(change))
        # Start the execution thread for the graph engine
        super().start()

    def stop(self) -> None:
        # unsubscribe auto evaluation
        if self._unsubscribe_script:
            self._unsubscribe_script()
            self._unsubscribe_script = None
        if self._unsubscribe_graph:
            self._unsubscribe_graph()
            self._unsubscribe_graph = None

        # stop the execution thread for the graph engine
        self._stop_event.set()
        if self.is_alive():
            self.join()

    def asdict(self) -> dict:
        return {
            "script": self.script.get(),
            "graph": serialize_graph(self.graph)
        }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        assert 'script' in data and 'graph' in data
        script = data['script']
        graph = deserialize_graph(data['graph'])
        return cls(script=script, graph=graph)

