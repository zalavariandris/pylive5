"""Derived, explicitly updated index of a node attribute's hashable values."""
# from __future__ import annotations
from typing import Any, Generic, Hashable, TypeVar
from myutils.relations import ManyToOneRelation
from .graph import Graph
from .observable_graph import GraphChange


NodeKeyT = TypeVar("NodeKeyT", bound=Hashable)
AttributeT = TypeVar("AttributeKeyT", bound=Hashable)
from typing import cast

class GraphAttributeIndex(Generic[NodeKeyT, AttributeT]):
    """Index nodes by a non-None, hashable attribute value of the requested type.

    The graph is the source of truth; this is only a derived reverse lookup.

    The owner calls update(change) after a graph mutation has been emitted.
    The index deliberately does not subscribe on its own, so the owner can
    update it before acting on the same change (e.g. cache invalidation).
    """

    def __init__(self, graph: Graph[NodeKeyT, Any], attribute: str) -> None:
        self.graph = graph
        self.attribute = attribute
        self._relation = ManyToOneRelation[NodeKeyT, AttributeT]()
        for node in graph.nodes():
            self._sync(node)

    def value_of(self, node: NodeKeyT) -> AttributeT | None:
        return self._relation.parent_of(node)

    def nodes_with(self, value: AttributeT) -> frozenset[NodeKeyT]:
        return self._relation.children_of(value)

    def update(self, change: GraphChange) -> None:
        node_changes = change.get("nodes", {})

        for node in node_changes.get("removed", {}):
            self._remove(node)

        for node in node_changes.get("added", {}):
            self._sync(node)

        for node in node_changes.get("updated", {}):
            self._sync(node)

    def _remove(self, node: NodeKeyT) -> None:
        previous = self._relation.parent_of(node)
        if previous is not None:
            self._relation.delete(node, previous)

    def _sync(self, node: NodeKeyT) -> None:
        value = self.graph.attributes(node).get(self.attribute)

        if value is None:
            self._remove(node)
            return

        typed_value = cast(AttributeT, value)
        if self._relation.parent_of(node) != typed_value:
            self._relation.set(node, typed_value)

