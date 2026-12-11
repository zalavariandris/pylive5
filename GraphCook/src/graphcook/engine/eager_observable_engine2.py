from __future__ import annotations
import copy
import time
from typing import Callable, Iterable, Self, TypedDict, Any
from threading import Event, Thread, Lock
import inspect
from dataclasses import dataclass

from myutils.relations import ManyToOneRelation
import networkx as nx
from psygnal import Signal, SignalGroup
from pygraphrt.relations import ManyToOneRelation

from ..core.graph import GraphProtocol, Link
from ..core.changes import (
    MappingChanges, ObservableDict, ValueChange
)
from ..core.cache import MemoryCache
from ..core.execution_status import (
    ExecutionStatus, 
    SucceededStatus,
    DirtyStatus, 
    RunningStatus, 
    FailedStatus
)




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

class EagerExecutor:
    def __init__(self)->None:
        self._functions: dict[OperatorHandle, Callable] = {}
        self.cache: MemoryCache[NodeId, Any] = MemoryCache()

    def prepare(
        self,
        graph_spec: nx.MultiDiGraph[NodeId, Any],
        catalog: dict[OperatorHandle, Callable]
    ) -> ExecutionGraphPlan:
        """"""
        execution_graph: ExecutionGraphPlan = nx.MultiDiGraph()
        for node, attributes in graph_spec.nodes(data=True):
            operator_handle: OperatorHandle = attributes["__operator__"]
            execution_graph.add_node(
                node,
                __operator__=catalog[operator_handle],
                kwargs=dict(attributes["kwargs"])
            )
        for source, target, key in graph_spec.edges(keys=True):
            execution_graph.add_edge(source, target, key=key)

        return execution_graph
        
    def execute(
        self,
        execution_graph: ExecutionGraphPlan,
        targets: Iterable[NodeId],
        *,
        callback: Callable[[NodeId, NodeStatus], None]
        # cache: MemoryCache[NodeId, Any]
    ) -> ExecutionResult:
        """execute the plan.
        """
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
    script_changed = Signal(str)
    nodes_changed = Signal(frozenset, frozenset)  # added, removed
    links_changed = Signal(frozenset, frozenset)  # added, removed
    attributes_changed = Signal(frozenset)  # affected node IDs

    # Execution updates: refresh operators, diagnostics, and results.
    operators_changed = Signal(
        frozenset, frozenset, frozenset
    )  # added, removed, updated
    script_status_changed = Signal(object)
    node_status_changed = Signal(frozenset)  # affected node IDs

    # Selection: controls evaluation/display without modifying the document.
    current_node_changed = Signal()


class EagerExecutionSession(Thread):
    """ Eager Execution Session """
    def __init__(self, 
        script: str="", 
        graph: GraphSpec | None = None
    )->None:
        super().__init__(daemon=True)
        self.events = SessionEvents(self)

        # Document state
        self._script: str = script
        self._graph: GraphSpec = nx.MultiDiGraph() if graph is None else nx.MultiDiGraph(graph)
        self._operators_index: ManyToOneRelation[NodeId, OperatorHandle] = ManyToOneRelation()
        # init operator_index
        for node, node_data in self._graph.nodes(data=True):
            if operator := node_data.get("__operator__"):
                self._operators_index.set(node, operator)
        
        # Execution state
        self._script_status: NodeStatus = DirtyStatus()
        self._operator_catalog: ObservableDict[OperatorHandle, OperatorSignature] = ObservableDict()
        self._statuses: dict[NodeId, NodeStatus] = {}
        self._executor = EagerExecutor()
        # self._node_cache = MemoryCache[NodeId]()
        self._operators_dirty: set[OperatorHandle] = set()

        # Selection
        self._current_node: NodeId | None = None

        # Execution control and subscriptions
        self._stop_event = Event()
        self._lock = Lock()
        self._operator_catalog.listen(self._on_operators_changed)

    """ serialization """
    def asdict(self) -> dict:
        return {
            "script": self._script,
            "graph": serialize_graph_spec(self._graph)
        }

    @classmethod
    def fromdict(cls, data: dict) -> Self:
        assert 'script' in data and 'graph' in data
        script = data['script']
        graph = deserialize_graph_spec(data['graph'])
        return cls(script=script, graph=graph)

    """ Hooks """
    def _on_operators_changed(
        self,
        change: MappingChanges[OperatorHandle, OperatorSignature, ValueChange[OperatorSignature]],
    ) -> None:
        added = frozenset(change.get("added", {}))
        removed = frozenset(change.get("removed", {}))
        updated = frozenset(change.get("updated", {}))
        if added or removed or updated:
            self.events.operators_changed.emit(added, removed, updated)

    """ Script
        stores the current script and its status
    """
    def get_script(self) -> str:
        return self._script

    def set_script(self, new_script: str) -> None:
        if new_script == self._script:
            return

        self._script = new_script
        self._invalidate_script()
        self.events.script_changed.emit(new_script)

    def get_script_status(self) -> NodeStatus:
        return self._script_status

    def _update_script_status(self, status: NodeStatus) -> None:
        self._script_status = status
        self.events.script_status_changed.emit(status)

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
        return tuple(self._graph.nodes)

    def add_node(self, node: NodeId, operator: OperatorHandle|None=None) -> None:
        if node in self._graph:
            raise ValueError(f"Node already exists: {node!r}")
        self._graph.add_node(node, __operator__=operator, kwargs={})
        if operator is not None:
            self._operators_index.add(node, operator)
        self._invalidate_nodes(node)
        self.events.nodes_changed.emit(frozenset({node}), frozenset())

    def remove_node(self, node: NodeId) -> None:
        removed_links = frozenset(self.links(node))
        downstream_targets = {
            link.target for link in removed_links
            if link.source == node and link.target != node
        }
        
        if op:=self._graph.nodes[node].get("__operator__"):
            self._operators_index.delete(node, op)
        self._graph.remove_node(node)
        self._statuses.pop(node, None)
        self._executor.cache.remove(node)
        selection_changed = self._current_node == node
        if selection_changed:
            self._current_node = None

        self._invalidate_nodes(*downstream_targets)
        self.events.nodes_changed.emit(frozenset(), frozenset({node}))
        if removed_links:
            self.events.links_changed.emit(frozenset(), removed_links)
        if selection_changed:
            self.events.current_node_changed.emit()

    def links(self, node: NodeId|None = None) -> Iterable[Link[NodeId]]:
        if node is None:
            for source, target, inlet in self._graph.edges(keys=True):
                yield Link(source, target, inlet)
            return

        if node not in self._graph:
            raise KeyError(node)
        for source, target, inlet in self._graph.in_edges(node, keys=True):
            yield Link(source, target, inlet)
        for source, target, inlet in self._graph.out_edges(node, keys=True):
            if target != node:  # Self-links were already yielded as incoming edges.
                yield Link(source, target, inlet)

    def can_add_link(self, src: NodeId, dst: NodeId, inlet: str) -> bool:
        if src not in self._graph or dst not in self._graph:
            return False
        return not any(
            key == inlet for _, _, key in self._graph.in_edges(dst, keys=True)
        )

    def add_link(self, src: NodeId, dst: NodeId, inlet: str) -> None:
        if not self.can_add_link(src, dst, inlet):
            raise ValueError(
                f"Cannot connect {src!r} to {dst!r}.{inlet!r}: "
                "an endpoint is missing or the inlet is occupied"
            )
        self._graph.add_edge(src, dst, key=inlet)
        self._invalidate_nodes(dst)
        self.events.links_changed.emit(frozenset({Link(src, dst, inlet)}), frozenset())
    
    def remove_link(self, src: NodeId, dst: NodeId, inlet: str) -> None:
        if not self._graph.has_edge(src, dst, key=inlet):
            raise KeyError(f"Link not found: {src!r} -> {dst!r}.{inlet!r}")
        self._graph.remove_edge(src, dst, key=inlet)
        self._invalidate_nodes(dst)
        self.events.links_changed.emit(frozenset(), frozenset({Link(src, dst, inlet)}))

    """ Attributes
        stores the arguments for each node's operator
    """
        
    def attributes(self, node: NodeId) -> Iterable[str]:
        attributes = self._graph.nodes[node]
        return attributes["kwargs"].keys()

    def attribute(self, node: NodeId, key: str) -> Any:
        attributes = self._graph.nodes[node]
        return attributes["kwargs"][key]

    def set_attribute(self, node: NodeId, key: str, value: Any) -> None:
        node_config = self._graph.nodes[node]
        kwargs = dict(node_config["kwargs"])
        kwargs[key] = value
        node_config["kwargs"] = kwargs
        self._invalidate_nodes(node)
        self.events.attributes_changed.emit(frozenset({node}))

    def unset_attribute(self, node: NodeId, key: str) -> None:
        node_config = self._graph.nodes[node]
        if key not in node_config["kwargs"]:
            return

        kwargs = dict(node_config["kwargs"])
        del kwargs[key]
        node_config["kwargs"] = kwargs
        self._invalidate_nodes(node)
        self.events.attributes_changed.emit(frozenset({node}))

    # note: operator dont change during runtime
    def operator_of(self, node: NodeId) -> OperatorHandle | None:
        attributes = self._graph.nodes[node]
        return attributes.get('__operator__')

    def nodes_using(self, operator: OperatorHandle) -> set[NodeId]:
        return self._operators_index.children_of(operator)
        return {
            node_id
            for node_id, node_data in self._graph.nodes(data=True)
            if node_data.get('__operator__') == operator
        }

    """ execute """
    def current_node(self)->NodeId | None:
        return self._current_node

    def set_current_node(self, node: NodeId | None) -> None:
        self._current_node = node
        self.events.current_node_changed.emit()

    def _invalidate_script(self) -> None:
        self._operators_dirty = set(self._operator_catalog)
        self._update_script_status(DirtyStatus())

    def _invalidate_nodes(self, *nodes: NodeId) -> None:
        if not nodes:
            return

        # invalidate nodes and their descendants.
        # set status to diry, and clear the nodecache
        downstream_nodes:set[NodeId] = set().union(
            set(nodes), 
            *[
                nx.descendants(self._graph, nid)
                for nid in nodes
            ]
        )
        self._statuses.update({
            node_id: DirtyStatus() 
            for node_id in downstream_nodes
        })
        for nid in downstream_nodes:
            self._executor.cache.remove(nid)
        self.events.node_status_changed.emit(frozenset(downstream_nodes))

    def start(self) -> None:
        """Start the auto-evaluation engine."""

        # Start the execution thread for the graph engine
        super().start()

    def run(self)->None:
        """ runs on the background thread and executes operators as needed """
        delay = 0.0
        cooldown = 1/60
        operators_cache: dict[OperatorHandle, Callable] = {}


        print("Starting engine run loop")

        while not self._stop_event.wait(delay): # 
            # EXECUTE OPERATORS
            if isinstance(self._script_status, DirtyStatus): # TODO: consider using a threading.Event instead of repedatly checking the flag
                print("Executing script...")
                updated_operators: set[OperatorHandle] = set()
                removed_operators: set[OperatorHandle] = set()
                begin = time.perf_counter()
                try:
                    new_functions: dict[str, Callable] = _execute_script(self._script)
                except BaseException as exc:
                    print(f"Error executing script: {exc}")
                    new_signatures = {}
                    # self._observable_script_status.set(FailedStatus(reason=e))
                    self._update_script_status(FailedStatus(reason=exc))
                    
                else:
                    operators_cache = {
                        OperatorHandle(name): func 
                        for name, func in new_functions.items()
                    }
                    new_signatures = {
                        OperatorHandle(name): OperatorSignature.from_func(func, revision=-1)
                        for name, func in new_functions.items()
                    }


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


                        self._update_script_status(SucceededStatus(value=None, duration_seconds=time.perf_counter() - begin))

                # find nodes using the updated or removed operators
                # .... note: consider using an operator_index_mapping to quickly find affected nodes for each operator
                with self._lock:
                    nodes_with_changed_operators = set(
                        node_id
                        for updated_op in updated_operators
                        for node_id in self.nodes_using(updated_op)
                    ) | set(
                        node_id
                        for removed_op in removed_operators
                        for node_id in self.nodes_using(removed_op)
                    )

                    # include descendants as well
                    for node_id in list(nodes_with_changed_operators):
                        nodes_with_changed_operators.update(nx.descendants(self._graph, node_id))

                    print("Nodes with changed operators:", nodes_with_changed_operators)

                    # invalidate the nodes
                    self._invalidate_nodes(*nodes_with_changed_operators)
                    
            # EXECUTE GRAPH
            current_node = self._current_node

            is_current_node_dirty =  current_node is not None and isinstance(self._statuses.get(current_node, DirtyStatus()), DirtyStatus)
            if current_node and is_current_node_dirty:
                print("Execute current node:", current_node)
                # new_statuses = ->await evaluate upstream un-cached values
                with self._lock:
                    execution_graph = self._executor.prepare(
                        graph_spec=self._graph, 
                        catalog=operators_cache
                    )

                new_statuses: dict[NodeId, NodeStatus] = {}

                def record_status(node: NodeId, status: NodeStatus) -> None:
                    new_statuses[node] = status

                try:
                    results = self._executor.execute(
                        execution_graph,
                        targets=[current_node],
                        callback=record_status
                    )
                except NodeExecutionError:
                    # The callback already recorded FailedStatus.
                    pass
                else:
                    # the callback already recorded success status as well
                    pass

                with self._lock:
                    self._statuses.update(new_statuses)
                    self.events.node_status_changed.emit(frozenset(new_statuses))

            # -> wait for cooldown to avoid excessive re-evaluation
            if self._stop_event.wait(cooldown): 
                break 

    def stop(self) -> None:
        # stop the execution thread for the graph engine
        self._stop_event.set()
        if self.is_alive():
            self.join()

    def node_status(self, node: NodeId) -> NodeStatus:
        return self._statuses.get(node, DirtyStatus())


# signatures = evaluate_script(script_snapshot)
# executor.invalidate(invalidated_nodes)
# EagerScriptProvider()
# executor = EagerExecutor()

# graph_snapshot = graph_with_real_operators = prepare_graph(graph, operators)
# statuses = executor.execute_graph(
#     graph_snapshot,
#     targets=(current_node,),
# )