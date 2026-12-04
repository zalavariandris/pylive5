
from collections.abc import Callable, Hashable, Mapping
from enum import Enum
from typing import TypedDict
from .core.graph import Graph, NodeKeyT, AttributesT, Link, GraphProtocol


from .core.changes import (
    SetChanges,
    ValueChange,
    MappingChanges,
)

type AttributeChanges = MappingChanges[str, object, ValueChange[object]]


class ChangePhase(Enum):
    PRE = "pre"
    POST = "post"


class GraphChange[N: Hashable, A: Mapping[str, object]](TypedDict, total=False):
    nodes: MappingChanges[N, A, ValueChange[A] | AttributeChanges]
    links: SetChanges[Link[N]]


class ObservableGraph(Graph[NodeKeyT, AttributesT]):
    """Observable graph with separate pre- and post-mutation subscriptions.
    """
    def __init__(self, graph:GraphProtocol[NodeKeyT, AttributesT]|None = None) -> None:
        self._listeners_pre: list[Callable[[GraphChange[NodeKeyT, AttributesT]], None]] = []
        self._listeners_post: list[Callable[[GraphChange[NodeKeyT, AttributesT]], None]] = [] 
        super().__init__(graph)
        
    def _listeners_for(
        self, phase: ChangePhase
    ) -> list[Callable[[GraphChange[NodeKeyT, AttributesT]], None]]:
        return self._listeners_pre if phase is ChangePhase.PRE else self._listeners_post

    def listen(
        self,
        callback: Callable[[GraphChange[NodeKeyT, AttributesT]], None],
        *,
        phase: ChangePhase = ChangePhase.POST,
    ) -> Callable[[], None]:
        """Subscribe to one phase; callbacks receive only the change payload."""
        listeners = self._listeners_for(phase)
        listeners.append(callback)

        def unsubscribe() -> None:
            listeners.remove(callback)

        return unsubscribe

    def notify(
        self,
        change: GraphChange[NodeKeyT, AttributesT],
        phase: ChangePhase = ChangePhase.POST,
    ) -> None:
        """Notify one phase; callback exceptions propagate to the caller."""
        for callback in tuple(self._listeners_for(phase)):
            callback(change)

    def add_node(self, node: NodeKeyT, attributes: AttributesT) -> None:
        self._validate_add_node(node)
        change = GraphChange[NodeKeyT, AttributesT](
            nodes=MappingChanges(kind="map", added={node: attributes}),
        )
        self.notify(change, ChangePhase.PRE)
        super().add_node(node, attributes)
        self.notify(change, ChangePhase.POST)

    def remove_node(self, node: NodeKeyT) -> None:
        attributes = self.attributes(node)
        removed_links = set(self.in_links(node)).union(self.out_links(node))
        change = GraphChange[NodeKeyT, AttributesT](
            nodes=MappingChanges(kind="map", removed={node: attributes}),
            links=SetChanges(kind="set", removed=removed_links)
        )
        self.notify(change, ChangePhase.PRE)
        super().remove_node(node)
        self.notify(change, ChangePhase.POST)

    def add_link(
        self, source: NodeKeyT, target: NodeKeyT, inlet: str
    ) -> None:
        self._validate_add_link(source, target, inlet)
        change = GraphChange[NodeKeyT, AttributesT](
            links=SetChanges(kind="set", added={Link(source, target, inlet)}),
        )
        self.notify(change, ChangePhase.PRE)
        super().add_link(source, target, inlet)
        self.notify(change, ChangePhase.POST)

    def remove_link(
        self, source: NodeKeyT, target: NodeKeyT, inlet: str
    ) -> None:
        self._validate_remove_link(source, target, inlet)
        change = GraphChange[NodeKeyT, AttributesT](
            links=SetChanges(kind="set", removed={Link(source, target, inlet)}),
        )
        self.notify(change, ChangePhase.PRE)
        super().remove_link(source, target, inlet)
        self.notify(change, ChangePhase.POST)

    def update_attributes(self, node: NodeKeyT, /, **attributes: object) -> None:
        """Merge attributes and emit a mapping patch in each phase."""
        old = self.attributes(node)

        if not attributes:
            return

        added = {key: value for key, value in attributes.items() if key not in old}
        updated = {
            key: ValueChange(kind="value", old=old[key], new=value)
            for key, value in attributes.items()
            if key in old
        }
        change = GraphChange[NodeKeyT, AttributesT](
            nodes=MappingChanges(
                kind="map",
                updated={node: MappingChanges(kind="map", added=added, updated=updated)},
            ),
        )
        self.notify(change, ChangePhase.PRE)
        super().update_attributes(node, **attributes)
        self.notify(change, ChangePhase.POST)

    def set_attributes(self, node: NodeKeyT, new_attributes: AttributesT) -> None:
        """Replace all attributes and emit a whole-value change in each phase."""
        old = self.attributes(node)
        change = GraphChange[NodeKeyT, AttributesT](
            nodes=MappingChanges(
                kind="map",
                updated={node: ValueChange(kind="value", old=old, new=new_attributes)},
            ),
        )
        self.notify(change, ChangePhase.PRE)
        super().set_attributes(node, new_attributes)
        self.notify(change, ChangePhase.POST)

    def unset_attribute(self, node: NodeKeyT, key: str) -> None:
        if not isinstance(key, str):
            raise TypeError("Attribute keys must be strings")
        attributes = self.attributes(node)
        if key not in attributes:
            return
        old = attributes[key]

        change = GraphChange[NodeKeyT, AttributesT](
            nodes=MappingChanges(
                kind="map",
                updated={node: MappingChanges(kind="map", removed={key: old})},
            ),
        )
        self.notify(change, ChangePhase.PRE)
        super().unset_attribute(node, key)
        self.notify(change, ChangePhase.POST)
