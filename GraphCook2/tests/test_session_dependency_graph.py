from typing import Final, cast
from graphcook.core.execution_status import DirtyStatus, RunningStatus, FailedStatus, SucceededStatus
from traits.api import HasTraits, Instance, Dict, Str, Int, Set, ReadOnly
from dataclasses import dataclass
from traits.api import Bool, observe
from traits.observation.events import (
    SetChangeEvent,
    DictChangeEvent,
    TraitChangeEvent,
)
from networkx import MultiDiGraph


class Node(HasTraits):
    name: Final[str] = cast(str, ReadOnly)
    operator = Instance(object)
    inputs = Dict(Str, Instance(object, allow_none=False))

    # def __init__(self,  **traits):
    #     super().__init__(**traits)
    #     if "name" not in traits:
    #         raise ValueError("Node must have a name")

    def __str__(self) -> str:
        return f"Node(name={self.name}, operator={self.operator}, inputs={self.inputs})"

@dataclass(frozen=True)
class OperatorHandle:
    name:str

class DAG(HasTraits):
    nodes:Set = Set(Instance(Node, allow_none=False))

# state = reactive(
#     {
#         "nodes": [
#             {
#                 "name": "groceries", 
#                 "operator": False,
#                 "inputs": {}
#             },
#             {
#                 "name": "dishes", 
#                 "operator": True,
#                 "inputs": {}
#             },
#         ],
#     }
# )

class ExecutionSession(HasTraits):
    script = Str("")
    catalog = Set(Instance(OperatorHandle, allow_none=False))
    dag = Instance(DAG)

    def __init__(self, dag: DAG, **traits) -> None:
        super().__init__(dag=dag, **traits)
        # self.dag = dag
        # self.results:...
        
        # DEPENDENCY GRAPH SYNC
        self._deps: MultiDiGraph = MultiDiGraph()
        self._init_dependency_graph()
        self.dag.observe(
            self._on_nodes_change,
            "nodes.items",
        )

        self.dag.observe(
            self._on_inputs_change,
            "nodes:items:inputs.items",
        )

        # OPERATORS INDEX SYNC
        from myutils.relations import ManyToOneRelation
        self._operator_index = ManyToOneRelation[Node, OperatorHandle|None]()
        self._init_operator_index()
        # self.dag.observe(
        #     self._update_operator_index_on_operator_catalog_mutations,
        #     [
        #         "nodes:items:operator", 
        #     ]
        # )

# <<<<<<< HEAD
#         self.observe(
#             self._update_operator_index_on_operator_catalog_mutations,
#             "catalog:items",
#         )

#         # self._init_operator_index()
# =======
#         self._init_dependency_graph()
#         # self._init_operator_index()  
# >>>>>>> de053d4de92e91a1927bdf5c5f86ff61cd1adbbb

    # @observe("dag:nodes:items:inputs.items", post_init=True)
    def _on_inputs_change(
        self,
        change: TraitChangeEvent | DictChangeEvent,
    ) -> None:
        match change:
            case TraitChangeEvent():
                # inputs replaced
                node = change.object
            case DictChangeEvent():
                # inputs changed
                node = change.object.object()
            
            case _:
                raise ValueError("Unexpected change type")

        if isinstance(node, Node):
            self._update_dependency_links(node, change)

    def _on_nodes_change(self, change: SetChangeEvent | TraitChangeEvent) -> None:
        self._update_dependency_nodes(change)

    # sync operator index
    def _init_operator_index(self) -> None:
        self._operator_index.clear()
        for node in self.dag.nodes:
            op: OperatorHandle|None = node.operator
            self._operator_index.set(node, op)

    @observe("dag:nodes:items:operator")
    def _update_operator_index_on_operator_catalog_mutations(self, change: TraitChangeEvent) -> None:
        new_op: OperatorHandle|None = change.new
        old_op: OperatorHandle|None = change.old
        if old_op is not None:
            self._operator_index.delete(change.object, old_op) # todo: this is unnecessary, since setting the new operator will overwrite the old one
        if new_op is not None:
            self._operator_index.set(change.object, new_op)

    def _update_operator_index_on_graph_mutations(self, change: SetChangeEvent | TraitChangeEvent) -> None:
        match change:
            case SetChangeEvent():
                nodes_removed = change.removed
                nodes_added = change.added
            case TraitChangeEvent():
                nodes_removed = change.old - change.new
                nodes_added = change.new - change.old
            case _:
                raise ValueError("Unexpected change type")

        for node in nodes_removed:
            op:OperatorHandle|None = node.operator
            self._operator_index.delete(node, op)

        for node in nodes_added:
            op:OperatorHandle|None = node.operator
            self._operator_index.set(node, op)

    def operator_of(self, node: Node) -> OperatorHandle|None:
        return self._operator_index.parent_of(node)

    def nodes_using(self, op: OperatorHandle) -> set[Node]:
        return set(self._operator_index.children_of(op))

    # sync dependency graph
    def _init_dependency_graph(self) -> None:
        self._deps.clear()
        pending = list(self.dag.nodes)
        visited: set[Node] = set()

        while pending:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)

            self._deps.add_node(node)
            self._init_dependency_edges(node)

            pending.extend(
                value
                for value in node.inputs.values()
            if isinstance(value, Node)
        )

    def _init_dependency_edges(self, node: Node):
        for input_name, input_value in node.inputs.items():
            if isinstance(input_value, Node):
                self.dag.nodes.add(input_value)
                self._deps.add_edge(
                    input_value, node, key=input_name
                )

    def _update_dependency_nodes(self, change: SetChangeEvent | TraitChangeEvent) -> None:
        match change:
            case SetChangeEvent():
                nodes_removed = change.removed
                nodes_added = change.added
            case TraitChangeEvent():
                nodes_removed = change.old - change.new
                nodes_added = change.new - change.old
            case _:
                raise ValueError("Unexpected change type")

        for node in nodes_removed:
            if not self._deps.has_node(node):
                continue

            # Input callbacks modify edges, so iterate a snapshot.
            outgoing_edges = list(self._deps.out_edges(node, keys=True))

            for _, consumer, input_name in outgoing_edges:
                if consumer in self.dag.nodes:
                    if consumer.inputs.get(input_name) is node:
                        del consumer.inputs[input_name]

            self._deps.remove_node(node)

        for node in nodes_added:
            self._deps.add_node(node)
            self._init_dependency_edges(node)

    def _update_dependency_links(self, node: Node, change: TraitChangeEvent | DictChangeEvent) -> None:
        if isinstance(change, DictChangeEvent):
            removed = change.removed
            added = change.added
        else:
            # The entire inputs dictionary was replaced.
            removed = change.old
            added = change.new

        for input_name, old_value in removed.items():
            if isinstance(old_value, Node):
                if self._deps.has_edge(
                    old_value, node, key=input_name
                ):
                    self._deps.remove_edge(
                        old_value, node, key=input_name
                    )

        for input_name, new_value in added.items():
            if isinstance(new_value, Node):
                self.dag.nodes.add(new_value)
                self._deps.add_edge(
                    new_value, node, key=input_name
                )

    # execution
    def execute_script(self) -> None:
        ...

    def invalidate_operator(self, op: OperatorHandle) -> None:
        ...

    def invalidate_node(self, node: Node) -> None:
        ...

    def execute(self) -> None:
        # execute current node
        ...

    


import pytest
# Test Dependency graph synchronization with DAG mutations
def test_dag_initialization_updates_dependency_graph():
    dag = DAG()
    the_name = Node(name="the_name")
    the_greeting = Node(name="the_greeting")
    hello_world = Node(name="hello_world")
    dag.nodes.add(the_name)
    dag.nodes.add(hello_world)
    dag.nodes.add(the_greeting)
    hello_world.inputs['name'] = the_name
    session = ExecutionSession(dag)

    # The dependency graph should reflect the initial DAG structure
    assert len(session._deps.nodes()) == 3
    assert the_name in session._deps.nodes()
    assert the_greeting in session._deps.nodes()
    assert hello_world in session._deps.nodes()
    assert len(session._deps.edges()) == 1
    assert (the_name, hello_world, 'name') in session._deps.edges(keys=True)

    # linkink to a node not yet in the DAG should automatically add it to the DAG
    non_existing_node = Node(name="non_existing_node")
    hello_world.inputs['greeting'] = non_existing_node
    assert non_existing_node in session.dag.nodes

def test_dag_mutation_updates_dependency_graph():
    dag = DAG()
    session = ExecutionSession(dag)
    

    # Add a node to the DAG to trigger the observer
    node1 = Node(name="node1")
    dag.nodes.add(node1)
    assert node1 in session._deps.nodes()

    # Add an input to the node to trigger the input observer
    node2 = Node(name="node2")
    node1.inputs['in1'] = node2
    assert node2 in session.dag.nodes
    assert node2 in session._deps.nodes()
    assert (node2, node1, 'in1') in session._deps.edges(keys=True)

    del node1.inputs['in1']
    assert node2 in session._deps.nodes()
    assert (node2, node1, 'in1') not in session._deps.edges(keys=True)
    dag.nodes.clear()
    assert node1 not in session.dag.nodes
    assert node2 not in session.dag.nodes

    assert node1 not in session._deps.nodes()
    assert node2 not in session._deps.nodes()

def test_initial_dependency_chain_is_registered():
    leaf = Node(name="leaf")
    middle = Node(name="middle", inputs={"source": leaf})
    root = Node(name="root", inputs={"source": middle})
    dag = DAG(nodes={root})

    session = ExecutionSession(dag)

    assert dag.nodes == {root, middle, leaf}
    assert set(session._deps.nodes) == set(dag.nodes)
    assert set(session._deps.edges(keys=True)) == {
        (leaf, middle, "source"),
        (middle, root, "source"),
    }

    # Discovered dependencies must also have input callbacks.
    extra = Node(name="extra")
    leaf.inputs["source"] = extra

    assert extra in dag.nodes
    assert session._deps.has_edge(extra, leaf, key="source")

def test_removing_node_disconnects_consumers():
    dag = DAG()
    session = ExecutionSession(dag)
    consumer, dependency = Node(name="consumer"), Node(name="dependency")
    dag.nodes.add(consumer)
    consumer.inputs.update({
        "left": dependency,
        "right": dependency,
        "constant": 42,
    })

    dag.nodes.remove(dependency)

    assert consumer.inputs == {"constant": 42}
    assert set(session._deps.nodes) == {consumer}
    assert not session._deps.edges

    # Removed nodes must no longer update this session.
    dependency.inputs["late"] = Node(name="latenode")

    assert dag.nodes == {consumer}
    assert set(session._deps.nodes) == {consumer}

    # Re-adding the node must not restore deleted connections.
    dependency.inputs.clear()
    dag.nodes.add(dependency)

    assert not session._deps.edges

    consumer.inputs["left"] = dependency
    assert session._deps.has_edge(dependency, consumer, key="left")

def test_replacing_nodes_updates_graph_and_callbacks():
    old, retained, new = Node(name="old"), Node(name="retained"), Node(name="new")
    dag = DAG(nodes={old, retained})
    session = ExecutionSession(dag)
    retained.inputs["source"] = old

    dag.nodes = {retained, new}

    assert retained.inputs == {}
    assert set(session._deps.nodes) == {retained, new}
    assert not session._deps.edges

    old.inputs["late"] = Node(name="late")

    assert dag.nodes == {retained, new}
    assert set(session._deps.nodes) == {retained, new}

    extra = Node(name="extra")
    new.inputs["source"] = extra

    assert extra in dag.nodes
    assert session._deps.has_edge(extra, new, key="source")

    retained.inputs["source"] = new
    assert session._deps.has_edge(new, retained, key="source")

# Test OperatorIndex synchronization with operator catalog mutations
def test_operator_index_sync():
    dag = DAG()
    # setup graph with operators
    the_name_op = OperatorHandle("the_name")
    the_greeting_op = OperatorHandle("the_greeting")
    hello_world_op = OperatorHandle("hello_world")
    the_name = Node(operator=the_name_op, name="the_name")
    dag.nodes.add(the_name)
    the_greeting = Node(operator=the_greeting_op, name="the_greeting")
    dag.nodes.add(the_greeting)
    hello_world = Node(operator=hello_world_op, name="hello_world")
    dag.nodes.add(hello_world)
    hello2 = Node(operator=hello_world_op, name="hello_world")
    dag.nodes.add(hello2)
    
    # test_initial operator_idx
    session = ExecutionSession(dag)
    assert all(
        node in session.nodes_using(hello_world_op) 
        for node in {hello_world, hello2}
    )

    # test index sync to DAG
    hello2.operator = the_name_op
    assert hello2 not in session.nodes_using(hello_world_op)
    assert hello2 in session.nodes_using(the_name_op)

def test_session_smoke_test():
    dag = DAG()
    session = ExecutionSession(dag)
    # node = session.create_node(operator_handle...)
    # session.set_node_input(node, "input_name", value:Literal|Node="input_value") # value or link
    # session.delete_node()

    # session.sciprt_failed(...)
    # session.script_executed(...)
    # session.get_script_status

    # session.graph_invalidated...
    # session.graph_executed...
    # session.graph_failed...
    # session.graph_succeeded...
    # session.get_graph_status
    # session.nodes_invalidated(lambda nodes: DirtyStatus)
    # session.nodes_executing(lambda nodes: RunningStatus)
    # session.nodes_failed(lambda nodes: FailedStatus)
    # session.nodes_executed(lambda nodes: SucceededStatus)
    # session.get_node_status
    

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
