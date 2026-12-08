from typing import Final, cast
from graphcook.core.execution_status import DirtyStatus, RunningStatus, FailedStatus, SucceededStatus


from networkx import MultiDiGraph
import psygnal

from dataclasses import dataclass, field
from typing import ClassVar, Final
from functools import partial
from typing import Callable
from psygnal import Signal, SignalGroupDescriptor, evented
from psygnal.containers import EventedDict, EventedSet

import pytest
from unique_names_generator import get_random_name


@evented
@dataclass(eq=False)
class Node:
    name: Final[str]
    operator: object
    inputs: EventedDict[str, object] = field(
        default_factory=EventedDict
    )

@dataclass(frozen=True)
class OperatorHandle:
    name: str

class ExecutionSession:
    def __init__(self) -> None:
        self._nodes: EventedSet = EventedSet()
        self._deps: MultiDiGraph = MultiDiGraph()

        self._nodes.events.connect(self._handle_nodes_event)

        self._node_callbacks: dict[
            Node, Callable[[psygnal.EmissionInfo], None]
        ] = {}

    def _handle_nodes_event(self, event: psygnal.EmissionInfo) -> None:
        added, removed = event.args
        if added:
            self._deps.add_nodes_from(added)
            for node in added:
                callback = partial(self._on_nodeitem_event, node)
                self._node_callbacks[node] = callback
                node.events.connect(callback)
                
        if removed:
            self._deps.remove_nodes_from(removed)
            for node in removed:
                callback = self._node_callbacks.pop(node, None)
                if callback:
                    node.events.disconnect(callback)

    def _on_nodeitem_event(self, node: Node, event: psygnal.EmissionInfo) -> None:
        if event.signal.instance is not node.inputs.events:
            return

        match event.signal.name:
            case "added":
                key, value = event.args
                if isinstance(value, Node):
                    self._deps.add_edge(value, node, key=key)

            case "removed":
                key, value = event.args
                if isinstance(value, Node):
                    self._deps.remove_edge(value, node, key=key)

            case "changed":
                key, old_value, new_value = event.args

                if isinstance(old_value, Node):
                    self._deps.remove_edge(old_value, node, key=key)

                if isinstance(new_value, Node):
                    self._deps.add_edge(new_value, node, key=key)
        

    def create_node(self, operator:OperatorHandle) -> Node:
        name = get_random_name()
        n = Node(name, operator)
        self._nodes.add(n)
        return n

def test_deps_tracking() -> None:
    session = ExecutionSession()
    name_node = session.create_node(OperatorHandle("op1"))
    name2_node = session.create_node(OperatorHandle("op3"))
    hello_node = session.create_node(OperatorHandle("op2"))
    assert name_node in session._deps.nodes
    assert name2_node in session._deps.nodes
    assert hello_node in session._deps.nodes

    hello_node.inputs["name"] = "Masa"
    assert len(session._deps.edges()) == 0
    hello_node.inputs["name"] = name_node
    assert (name_node, hello_node, "name") in session._deps.edges(keys=True)
    hello_node.inputs["name"] = name2_node
    assert (name2_node, hello_node, "name") in session._deps.edges(keys=True)
    assert (name_node, hello_node, "name") not in session._deps.edges(keys=True)
    hello_node.inputs["name"] = "Masa"
    assert len(session._deps.edges()) == 0
    del hello_node.inputs["name"]
    assert len(session._deps.edges()) == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

        
