from queue import Queue
import time
from typing import Callable, Generic, Iterable, Self, TypedDict, Any, cast
from threading import Event, Thread, Lock
import inspect
from dataclasses import dataclass

from psygnal import Signal, SignalGroup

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
        sig = signature(func, eval_str=False)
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
        for link in resolved_graph.links(current):
            if link.target == current:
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


class SessionEvents(SignalGroup):
    """Post-change notifications for one session.

    Collection arguments are immutable snapshots of affected IDs: NodeId for
    nodes, attributes and statuses; Link for links; OperatorHandle for operators.
    Callbacks run in the emitting thread by default. The Qt editor relays these
    notifications through Qt signals to deliver them on the GUI thread.
    """

    script_changed = Signal(str)
    script_status_changed = Signal(object)
    current_node_changed = Signal()

    nodes_changed = Signal(frozenset, frozenset)  # added, removed
    links_changed = Signal(frozenset, frozenset)  # added, removed

    operators_changed = Signal(
        frozenset, frozenset, frozenset
    )  # added, removed, updated

    attributes_changed = Signal(frozenset)  # affected node IDs

    node_status_changed = Signal(frozenset)  # affected node IDs

from typing import Set

LiteralValue = str | int | float | bool | None

@dataclass(eq=False)
class Node:
    id: NodeId
    operator: OperatorHandle
    attributes: dict[str, LiteralValue | 'Node']

import networkx as nx
class EagerExecutionSession(Thread):
    """ Eager Execution Session """
    def __init__(self, 
        script: str="", 
        graph:Graph[NodeId, _NodeConfig]|None=None
    )->None:
        super().__init__(daemon=True)
        self.events = SessionEvents(self)
        self._stop_event = Event()

        # config
        self._script: ObservableValue[str] = ObservableValue(script)
        self._script.listen(lambda change: self.events.script_changed.emit(change['new']))

        self._dag:Set[Node] = dict()
        self._deps = nx.MultiDiGraph()

        self._graph: ObservableGraph[NodeId, _NodeConfig] = ObservableGraph(graph)
        self._graph.listen(lambda change: self._on_graph_changed(change))

        self._current_node: ObservableValue[NodeId | None] = ObservableValue(None)
        self._current_node.listen(lambda change: self.events.current_node_changed.emit())

        self._lock = Lock()

        # self.current_node.listen(lambda change: -> if current_node is _dirty, trigger execution)
        # execution state
        self._script_status: ObservableValue[NodeStatus] = ObservableValue(DirtyStatus())
        self._script_status.listen(lambda change: self.events.script_status_changed.emit(change['new']))

        self._operator_catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self._operator_catalog.listen(self._on_operators_changed)
        self._statuses: ObservableDict[NodeId, NodeStatus] = ObservableDict()
        self._statuses.listen(self._on_statuses_changed)
        self._node_cache = MemoryCache[NodeId]()
        
        # execution control
        # invalidator
        self._script_dirty: bool = True
        self._operators_dirty: set[str] = set()
        self._unsubscribe_script: Callable | None = None
        self._unsubscribe_graph: Callable | None = None

        # inverse mapping for operator handles to nodes
        self._operator_index = GraphAttributeIndex[NodeId, OperatorHandle](
            self._graph,
            OPERATOR_ATTRIBUTE
        )

    """ serialization """
    def asdict(self) -> dict:
        return {
            "script": self._script.get(),
            "graph": serialize_graph(self._graph)
        }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        assert 'script' in data and 'graph' in data
        script = data['script']
        graph = deserialize_graph(data['graph'])
        return cls(script=script, graph=graph)


    """ Hooks """
    def _on_graph_changed(
        self,
        change: GraphChange[NodeId, _NodeConfig],
    ) -> None:
        node_changes = change.get("nodes")
        if node_changes is not None:
            added = frozenset(node_changes.get("added", {}))
            removed = frozenset(node_changes.get("removed", {}))
            updated = frozenset(node_changes.get("updated", {}))

            if added or removed:
                self.events.nodes_changed.emit(added, removed)

            if updated:
                self.events.attributes_changed.emit(updated)

        link_changes = change.get("links")
        if link_changes is not None:
            added_links = frozenset(link_changes.get("added", ()))
            removed_links = frozenset(link_changes.get("removed", ()))

            if added_links or removed_links:
                self.events.links_changed.emit(added_links, removed_links)

    def _on_operators_changed(
        self,
        change: MappingChanges[OperatorHandle, OperatorSignature, ValueChange[OperatorSignature]],
    ) -> None:
        added = frozenset(change.get("added", {}))
        removed = frozenset(change.get("removed", {}))
        updated = frozenset(change.get("updated", {}))
        if added or removed or updated:
            self.events.operators_changed.emit(added, removed, updated)

    def _on_statuses_changed(
        self,
        change: MappingChanges[NodeId, NodeStatus, ValueChange[NodeStatus]],
    ) -> None:
        nodes = (
            frozenset(change.get("added", {}))
            | frozenset(change.get("removed", {}))
            | frozenset(change.get("updated", {}))
        )
        if nodes:
            self.events.node_status_changed.emit(nodes)

    """ Script
        stores the current script and its status
    """
    def get_script(self) -> str:
        return self._script.get()

    def set_script(self, new_script: str) -> None:
        self._script.set(new_script)

    def get_script_status(self) -> NodeStatus:
        return self._script_status.get()

    """ Operators
        stores the available operators and their signatures
    """
    def operators(self) -> Iterable[OperatorHandle]:
        return tuple(self._operator_catalog.keys())

    def operator_signature(self, op: OperatorHandle) -> OperatorSignature | None:
        return self._operator_catalog.get(op)


    """ Graph
        stores the dependency between nodes in the graph
    """
    def nodes(self)->tuple[NodeId, ...]:
        return self._graph.nodes()

    def add_node(self, node: NodeId, operator: OperatorHandle|None=None) -> None:
        self._graph.add_node(
            node, 
            _NodeConfig(
                __operator__= operator, 
                kwargs={

                }
            )
        )

    def remove_node(self, node: NodeId) -> None:
        self._graph.remove_node(node)

    def links(self, node: NodeId|None = None) -> Iterable[Link[NodeId]]:
        return self._graph.links(node)

    def can_add_link(self, src, dst, inlet):
        try:
            self._graph._validate_add_link(src, dst, inlet)
            return True
        except Exception:
            return False

    def add_link(self, src, dst, inlet):
        self._graph.add_link(src, dst, inlet)
    
    def remove_link(self, src, dst, inlet):
        self._graph.remove_link(src, dst, inlet)

    """ Attributes
        stores the arguments for each node's operator
    """
        
    def attributes(self, node: NodeId) -> Iterable[str]:
        attributes: _NodeConfig = self._graph.attributes(node)
        return attributes["kwargs"].keys()

    def attribute(self, node: NodeId, key: str) -> Any:
        attributes: _NodeConfig = self._graph.attributes(node)
        return attributes["kwargs"][key]

    def set_attribute(self, node: NodeId, key: str, value: Any) -> None:
        node_config: _NodeConfig = self._graph.attributes(node)
        op_handle = node_config.get('__operator__')
        kwargs = dict(node_config["kwargs"])
        new_kwargs = dict(kwargs)
        new_kwargs[key] = value
        new_node_config = _NodeConfig(
            __operator__= op_handle,
            kwargs=new_kwargs
        )
        new_node_config["kwargs"][key] = value
        self._graph.set_attributes(node, new_node_config)

    def unset_attribute(self, node: NodeId, key: str) -> None:
        attributes: _NodeConfig = self._graph.attributes(node)
        if key in attributes["kwargs"]:
            del attributes["kwargs"][key]
        self._graph.set_attributes(node, attributes)

    # note: operator dont change during runtime
    def operator_of(self, node: NodeId) -> OperatorHandle | None:
        attributes: _NodeConfig = self._graph.attributes(node)
        return attributes.get('__operator__')

    """ execute """
    def current_node(self)->NodeId | None:
        return self._current_node.get()

    def set_current_node(self, node: NodeId | None) -> None:
        self._current_node.set(node)

    def _invalidate_nodes(self, *nodes: NodeId):
        # invalidate nodes and their descendants.
        # set status to diry, and clear the nodecache
        downstream_nodes:set[NodeId] = set().union(
            set(nodes), 
            *[
                set(descendants(self._graph, nid)) 
                for nid in nodes
            ]
        )
        self._statuses.update({
            node_id: DirtyStatus() 
            for node_id in downstream_nodes
        })
        for nid in downstream_nodes:
            self._node_cache.remove(nid)

    def run(self)->None:
        """ runs on the background thread and executes operators as needed """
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
                    new_functions: dict[str, Callable] = _execute_script(self._script.get())
                    
                except BaseException as e:
                    print(f"Error executing script: {e}")
                    new_signatures = {}
                    self._script_dirty = False
                    self._script_status.set(FailedStatus(reason=e))
                    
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
                        new_operator_keys = set(new_signatures.keys()) - set(self._operator_catalog.keys())
                        removed_operators = set(self._operator_catalog.keys()) - set(new_signatures.keys())
                        updated_operators = set(new_signatures.keys()) & set(self._operators_dirty)

                        for new_op in new_signatures:
                            self._operator_catalog[new_op] = new_signatures[new_op]

                        for removed_op in removed_operators:
                            del self._operator_catalog[removed_op]

                        for updated_op in updated_operators:
                            self._operator_catalog[updated_op] = new_signatures[updated_op]

                        self._script_status.set(SucceededStatus(value=None, duration_seconds=time.perf_counter() - begin))

                # find nodes using the updated or removed operators
                # .... note: consider using an operator_index_mapping to quickly find affected nodes for each operator
                with self._lock:
                    nodes_with_changed_operators = set()
                    for node_id in self._graph.nodes():
                        node_attributes = self._graph.attributes(node_id)
                        if node_attributes['__operator__'] in updated_operators:
                            nodes_with_changed_operators.add(node_id)
                        if node_attributes['__operator__'] in removed_operators:
                            nodes_with_changed_operators.add(node_id)

                    # include descendants as well
                    for node_id in list(nodes_with_changed_operators):
                        nodes_with_changed_operators.update(descendants(self._graph, node_id))

                    # invalidate the nodes
                    self._invalidate_nodes(*nodes_with_changed_operators)
                    # self.statuses.update({node_id: DirtyStatus() for node_id in nodes_with_changed_operators})
                    # for node_id in nodes_with_changed_operators:
                    #     self.node_cache.remove(node_id)
                    
            # EXECUTE GRAPH
            current_node = self._current_node.get()

            is_current_node_dirty =  current_node is not None and self._statuses.get(current_node, DirtyStatus()) == DirtyStatus()
            if current_node and is_current_node_dirty:
                print("Execute current node:", current_node)
                # new_statuses = ->await evaluate upstream un-cached values
                with self._lock:
                    snapshot:Graph[NodeId, _NodeConfig] = Graph(self._graph)

                new_statuses: dict[NodeId, NodeStatus] = {}

                def record_status(node: NodeId, status: NodeStatus) -> None:
                    new_statuses[node] = status

                try:
                    results = _execute_graph(
                        snapshot,
                        operators_cache,
                        cache=self._node_cache,
                        callback=record_status,
                        nodes=[current_node],
                    )
                except NodeExecutionError:
                    # The callback already recorded FailedStatus.
                    pass

                # ->await update statuses
                with self._lock:
                    self._statuses.update(new_statuses)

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
            self._script_status.set(DirtyStatus())
            self._operators_dirty = set(self._operator_catalog.keys()) 
            print(f"Operators marked dirty: {self._operators_dirty}")
            self._script_dirty = True

            # schedule execution for dirty script
            
        self._unsubscibe_script = self._script.listen(mark_script_dirty_and_schedule_execution)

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

        self._unsubscribe_graph = self._graph.listen(lambda change: mark_downstream_node_changes_dirty_and_schedule_execution(change))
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

    def node_status(self, node: NodeId) -> NodeStatus:
        return self._statuses.get(node, DirtyStatus())
