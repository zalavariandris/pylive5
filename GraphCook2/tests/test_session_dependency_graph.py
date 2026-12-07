from traits.api import HasTraits, Instance, Dict, Str, Int, Set, ReadOnly
from traits.api import Bool, observe
from traits.observation.events import (
    SetChangeEvent,
    DictChangeEvent,
    TraitChangeEvent,
)
from networkx import MultiDiGraph


class Node(HasTraits):
    name = ReadOnly(Str)
    operator = Instance(object)
    inputs = Dict(Str, Instance(object, allow_none=False))

    def __init__(self, name: str, **traits):
        self._name = name
        super().__init__(**traits)
        

    def __str__(self) -> str:
        return f"Node(name={self.name}, operator={self.operator}, inputs={self.inputs})"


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

class ExecutionSession():
    def __init__(self, dag: DAG) -> None:
        self.dag = dag
        self._deps: MultiDiGraph = MultiDiGraph()

        # keep the dependency graph in sync
        self.dag.observe(
            self._on_nodes_change,
            "nodes.items",
        )

        self.dag.observe(
            self._on_inputs_change,
            "nodes:items:inputs.items",
        )

        self.dag.observe(
            self._on_operators_change,
            [
                "nodes:items:operator", 
            ]
        )

        self._init_dependency_graph()
        # self._init_operator_index()  

    @observe("dag:nodes:items:inputs.items", post_init=True)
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

    def _on_operators_change(self, change: TraitChangeEvent) -> None:
        print("Operators changed:", change)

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

    def _update_dependency_nodes(
        self,
        change: SetChangeEvent | TraitChangeEvent,
    ) -> None:
        if isinstance(change, SetChangeEvent):
            removed = change.removed
            added = change.added
        else:
            removed = change.old - change.new
            added = change.new - change.old

        # Stop watching all removed nodes before changing connections.


        for node in removed:
            if not self._deps.has_node(node):
                continue

            # Input callbacks modify edges, so iterate a snapshot.
            outgoing_edges = list(self._deps.out_edges(node, keys=True))

            for _, consumer, input_name in outgoing_edges:
                if consumer in self.dag.nodes:
                    if consumer.inputs.get(input_name) is node:
                        del consumer.inputs[input_name]

            self._deps.remove_node(node)

        for node in added:
            self._deps.add_node(node)
            self._init_dependency_edges(node)

    def _update_dependency_links(
        self,
        node: Node,
        change: TraitChangeEvent | DictChangeEvent,
    ) -> None:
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


import pytest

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

def test_initial_dependency_chain_is_registered() -> None:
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


def test_removing_node_disconnects_consumers() -> None:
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


def test_replacing_nodes_updates_graph_and_callbacks() -> None:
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

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
