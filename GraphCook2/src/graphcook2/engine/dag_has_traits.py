from traits.api import HasTraits, Instance, Dict, Str, Int
from traits.observation.events import (
    DictChangeEvent,
    TraitChangeEvent,
)
from networkx import DiGraph, MultiDiGraph


class Node(HasTraits):
    operator = Instance(object)
    inputs = Dict(Str, Instance(object, allow_none=False))

class DAG(HasTraits):
    nodes:Dict = Dict(Str, Instance(Node, allow_none=False))


class ExecutionSession:
    def __init__(self, dag: DAG):
        self.dag = dag
        self.dependency_graph = MultiDiGraph()

        # initialize dependency graph with nodes and edges from the DAG
        for node_name, node in dag.nodes.items():
            self.dependency_graph.add_node(node_name)
            for input_name, input_value in node.inputs.items():
                if isinstance(input_value, Node):
                    self.dependency_graph.add_edge(input_value, node_name, key=input_name)

        # keep the dependency graph in sync
        self.dag.observe(
            self._on_nodes_change,
            [
                "nodes:items", 
            ]
        )

        self.dag.observe(
            self._on_inputs_change,
            [
                "nodes:items:*"
            ]
        )

    def _on_nodes_change(self, change: DictChangeEvent):
        print("Nodes changed:", change)
        # for node_name, node in change['value'].items():
        #     if not self.dependency_graph.has_node(node_name):
        #         self.dependency_graph.add_node(node_name)
        #     for input_name, input_value in node.inputs.items():
        #         if isinstance(input_value, Node):
        #             self.dependency_graph.add_edge(input_value, node_name, key=input_name)


    def _on_inputs_change(self, change: TraitChangeEvent):
        print("Inputs changed:", change)

if __name__ == "__main__":
    dag = DAG()
    session = ExecutionSession(dag)