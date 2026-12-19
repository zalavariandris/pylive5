"""Graph structure with dictionary node data; no evaluation or observation."""
from __future__ import annotations

from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Generic, NamedTuple, Protocol, cast
from typing_extensions import TypeVar

NodeKeyT = TypeVar("NodeKeyT", bound=Hashable)
AttributesT = TypeVar("AttributesT", bound=Mapping[str, object])
AttributesT_co = TypeVar("AttributesT_co", bound=Mapping[str, object], covariant=True)


def _copy_attributes(attributes: Mapping[str, object]) -> dict[str, object]:
    """Copy a mapping and reject non-string attribute keys before mutation."""
    if not isinstance(attributes, Mapping):
        raise TypeError("Attributes must be a mapping")
    copied = dict(attributes)
    if any(not isinstance(key, str) for key in copied):
        raise TypeError("Attribute keys must be strings")
    return copied


@dataclass(eq=False, frozen=True)
class Node:
    """Convenient identity-based node. Any hashable object may also be a node."""
    label: str = ""

class Link(Generic[NodeKeyT], NamedTuple):
    source: NodeKeyT
    target: NodeKeyT
    inlet: str



class GraphProtocol(Protocol[NodeKeyT, AttributesT_co]):
    def nodes(self) -> Iterable[NodeKeyT]: ...
    def links(self, node: NodeKeyT | None = None) -> Iterable[Link[NodeKeyT]]: ...
    def attributes(self, node: NodeKeyT) -> AttributesT_co: ...


def ancestors(graph: GraphProtocol[NodeKeyT, AttributesT], node: NodeKeyT) -> set[NodeKeyT]:
    if node not in graph.nodes():
        raise ValueError("Node is not in graph")
    found, pending = set(), [link.source for link in graph.links(node) if link.target == node]
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(link.source for link in graph.links(current) if link.target == current)
    return found

def descendants(graph: GraphProtocol[NodeKeyT, AttributesT], node: NodeKeyT) -> set[NodeKeyT]:
    if node not in graph.nodes():
        raise ValueError("Node is not in graph")
    found, pending = set(), [link.target for link in graph.links(node) if link.source == node]
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(link.target for link in graph.links(current) if link.source == current)
    return found

def topological_sort(graph: GraphProtocol[NodeKeyT, AttributesT], *roots: NodeKeyT) -> tuple[NodeKeyT, ...]:
    nodes = tuple(graph.nodes())
    known_nodes = set(nodes)
    for root in roots:
        if root not in known_nodes:
            raise ValueError(f"Root is not in graph: {root!r}")

    visited: set[NodeKeyT] = set()
    active: set[NodeKeyT] = set()
    order: list[NodeKeyT] = []

    def visit(node: NodeKeyT) -> None:
        if node in active:
            raise ValueError("Graph contains a cycle")
        if node in visited:
            return
        active.add(node)
        for link in graph.links(node):
            if link.target == node:
                visit(link.source)
        active.remove(node)
        visited.add(node)
        order.append(node)

    for node in roots if roots else nodes:
        visit(node)

    return tuple(order)


class Graph(Generic[NodeKeyT, AttributesT]):
    """Store node dictionaries and one incoming link per (target, inlet).

    Incoming mappings are shallow-copied into dictionaries with string keys.
    attributes() returns a read-only view that reflects attribute edits.
    set_attributes() replaces the dictionary; existing views retain the old one.
    Nested values remain shared and may be mutable. AttributesT describes the
    mapping's schema, including TypedDict schemas; per-key edits do not validate
    that schema or preserve a custom mapping implementation.
    """

    def __init__(self, graph:GraphProtocol[NodeKeyT, AttributesT]|None = None) -> None:
        super().__init__()


        self._nodes: dict[NodeKeyT, dict[str, object]] = {}
        self._inputs: dict[NodeKeyT, dict[str, NodeKeyT]] = {} # [dst, [inlet: source]]
        self._outputs: dict[NodeKeyT, dict[NodeKeyT, set[str]]] = {} # [src, [dst: {in1, in2, ...}]]

        if graph is not None:
            for node in graph.nodes():
                self.add_node(node, graph.attributes(node))
            for link in graph.links():
                self.add_link(link.source, link.target, link.inlet)

    # read
    def nodes(self) -> tuple[NodeKeyT, ...]:
        return tuple(self._nodes)

    def attributes(self, node: NodeKeyT) -> AttributesT:
        """Return a live, shallow read-only view of the node's attributes."""
        return cast(AttributesT, MappingProxyType(self._nodes[node]))

    def links(self, node: NodeKeyT|None = None) -> Iterable[Link[NodeKeyT]]:
        if node is None:
            # return all links
            for dst, inlets in self._inputs.items():
                for inlet, src in inlets.items():
                    yield Link(src, dst, inlet)
        else:
            # return all links connected to the specified node
            for inlet, src in self._inputs[node].items():
                yield Link(src, node, inlet)

            for dst, inlets in self._outputs[node].items():
                if dst == node:
                    continue  # Self-links were already yielded above.
                for inlet in inlets:
                    yield Link(node, dst, inlet)


    # mutate
    def add_node(self, node: NodeKeyT, attributes: AttributesT) -> None:
        """Add a new node with a shallow copy of its string-keyed attributes."""
        self._validate_add_node(node)
        self._nodes[node] = _copy_attributes(attributes)
        self._outputs[node] = {}
        self._inputs[node] = {}

    def _validate_add_node(self, node: NodeKeyT) -> None:
        if node in self._nodes:
            raise ValueError(f"Node already exists: {node!r}")

    def remove_node(self, node: NodeKeyT) -> None:
        if node not in self._nodes:
            raise KeyError(node)

        for link in list(self.links(node)):
            self.__remove_link(link.source, link.target, link.inlet)

        del self._inputs[node]
        del self._outputs[node]
        del self._nodes[node]

    def add_link(self, source: NodeKeyT, target: NodeKeyT, inlet: str) -> None:
        """Add a link from source to target.inlet.
        Raises if the inlet is already connected.
        """
        self._validate_add_link(source, target, inlet)
        self._inputs[target].setdefault(inlet, source)
        self._outputs[source].setdefault(target, set()).add(inlet)

    def _validate_add_link(self, source: NodeKeyT, target: NodeKeyT, inlet: str) -> None:
        if source not in self._nodes or target not in self._nodes:
            raise KeyError("Both link endpoints must exist")

        if target in self._inputs and inlet in self._inputs[target]:
            raise ValueError(f"Inlet already connected: {target!r}.{inlet!r}")

    def remove_link(self, source: NodeKeyT, target: NodeKeyT, inlet: str) -> None:
        """Remove a link from source to target.inlet.
        Raises if the link does not exist.
        """
        self._validate_remove_link(source, target, inlet)
        self.__remove_link(source, target, inlet)

    def _validate_remove_link(self, source: NodeKeyT, target: NodeKeyT, inlet: str) -> None:
        if source not in self._outputs:
            raise KeyError(f"Source node not found: {source!r}")
        
        if target not in self._inputs:
            raise KeyError(f"Target node not found: {target!r}")

        if inlet not in self._inputs[target]:
            raise KeyError(f"Inlet not found: {target!r}.{inlet!r}")
            
        if self._inputs[target][inlet] != source:
            raise KeyError(f"Link not found: {source!r} -> {target!r}.{inlet!r}")

    def __remove_link(self, source: NodeKeyT, target: NodeKeyT, inlet: str) -> None:
        """Remove a link from source to target.inlet"""
        self._inputs[target].pop(inlet, None)
        if target in self._outputs[source]:
            self._outputs[source][target].discard(inlet)
            if not self._outputs[source][target]:
                del self._outputs[source][target]

    def set_attributes(self, node: NodeKeyT, new_attributes: AttributesT) -> None:
        """Replace an existing node's attributes, preserving its links."""
        if node not in self._nodes:
            raise KeyError(node)
        self._nodes[node] = _copy_attributes(new_attributes)

    def update_attributes(self, node: NodeKeyT, /, **attributes: object) -> None:
        """Merge supplied attributes into an existing node's dictionary."""
        self._nodes[node].update(attributes)

    def unset_attribute(self, node: NodeKeyT, key: str) -> None:
        """Remove an attribute if present; a missing node raises KeyError."""
        if not isinstance(key, str):
            raise TypeError("Attribute keys must be strings")
        self._nodes[node].pop(key, None)

def _copy_graph(graph: GraphProtocol) -> Graph:
    """Copy topology and input dictionaries, sharing the individual input values.

    Accept the previous graph protocol when constructing a session from a graph.
    All session storage and evaluation snapshots use a plain MultiDiGraph.
    """

    copied = Graph()
    for node in graph.nodes():
        copied.add_node(node, **graph.attributes(node))
    for link in graph.links():
        copied.add_link(link.source, link.target, key=link.inlet)

    for attributes in copied.nodes.values():
        attributes["kwargs"] = dict(attributes["kwargs"])
    return copied