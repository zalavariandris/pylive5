"""Check nested model notifications and diagnostics for incorrect end calls."""

from collections.abc import Iterable

import pytest
from qtpy.QtCore import Qt

from qdageditor5.models.abstract_dag_model import (
    AddLinkMessage,
    AddNodeMessage,
    DirectionalLinkId,
    InletName,
    NodeName,
    OutletName,
    RemoveNodeMessage,
)
from qdageditor5.models.standard_dag_model import StandardDAGModel


class OperationModel(StandardDAGModel):
    """Fixed endpoints for exercising the base notification protocol."""

    def __init__(self) -> None:
        super().__init__()
        self.connections: list[DirectionalLinkId] = []

    def nodes(self) -> tuple[NodeName, ...]:
        return ("source", "target")

    def nodeColumnCount(self, node: NodeName) -> int:
        return 0

    def nodeData(
        self, node: NodeName, column: int, role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        return None

    def inletData(
        self, node: NodeName, inlet: InletName,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        return ("first", "second")

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ("out",)

    def links(self) -> Iterable[DirectionalLinkId]:
        return tuple(self.connections)


def test_same_kind_operations_complete_in_reverse_order() -> None:
    model = OperationModel()
    outer: DirectionalLinkId = ("source", "out", "target", "first")
    inner: DirectionalLinkId = ("source", "out", "target", "second")
    events: list[tuple[str, tuple[DirectionalLinkId, ...]]] = []
    model.linksAboutToBeAdded.connect(lambda links: events.append(("begin", links)))
    model.linksAdded.connect(lambda links: events.append(("end", links)))

    model._beginAddLinks((outer,))
    model._beginAddLinks((inner,))
    model.connections.append(inner)
    model._endAddLinks()
    model.connections.append(outer)
    model._endAddLinks()

    assert events == [
        ("begin", (outer,)), ("begin", (inner,)),
        ("end", (inner,)), ("end", (outer,)),
    ]
    assert model._pending_operations == []


def test_mixed_operations_complete_in_reverse_order() -> None:
    model = OperationModel()
    link: DirectionalLinkId = ("source", "out", "target", "first")
    model.connections.append(link)
    events: list[str] = []
    model.nodesAboutToBeRemoved.connect(lambda _: events.append("begin nodes"))
    model.linksAboutToBeRemoved.connect(lambda _: events.append("begin links"))
    model.linksRemoved.connect(lambda _: events.append("end links"))
    model.nodesRemoved.connect(lambda _: events.append("end nodes"))

    model._beginRemoveNodes(("target",))
    model._beginRemoveLinks((link,))
    model.connections.remove(link)
    model._endRemoveLinks()
    model._endRemoveNodes()

    assert events == ["begin nodes", "begin links", "end links", "end nodes"]
    assert model._pending_operations == []


def test_empty_nested_removal_does_not_consume_outer_operation() -> None:
    model = OperationModel()
    removed: list[tuple[NodeName, ...]] = []
    model.nodesRemoved.connect(removed.append)

    model._beginRemoveNodes(("target",))
    model._beginRemoveNodes(())
    model._endRemoveNodes()
    assert model._pending_operations == [RemoveNodeMessage(("target",))]
    model._endRemoveNodes()

    assert removed == [(), ("target",)]
    assert model._pending_operations == []


def test_wrong_end_preserves_pending_operations_and_emits_nothing() -> None:
    model = OperationModel()
    completed: list[tuple[NodeName, ...]] = []
    model.nodesAdded.connect(completed.append)
    model._beginAddNodes(("new",))
    model._beginAddLinks(())

    with pytest.raises(RuntimeError, match="Expected AddNodeMessage.*AddLinkMessage"):
        model._endAddNodes()

    assert completed == []
    assert model._pending_operations == [AddNodeMessage(("new",)), AddLinkMessage(())]
    model._endAddLinks()
    model._endAddNodes()
    assert completed == [("new",)]


@pytest.mark.parametrize("end_method", [
    "_endResetModel", "_endAddNodes", "_endRemoveNodes",
    "_endResetInlets", "_endResetOutlets", "_endAddLinks", "_endRemoveLinks",
])
def test_end_without_begin_reports_missing_operation(end_method: str) -> None:
    model = OperationModel()
    with pytest.raises(RuntimeError, match="no pending operation"):
        getattr(model, end_method)()


def test_later_operation_can_complete_above_abandoned_operation() -> None:
    model = OperationModel()
    model._beginAddLinks(())

    model._beginAddNodes(("new",))
    model._endAddNodes()

    assert model._pending_operations == [AddLinkMessage(())]


def test_reset_operations_can_nest() -> None:
    model = OperationModel()
    events: list[str] = []
    model.inletsReset.connect(lambda _: events.append("inlets"))
    model.outletsReset.connect(lambda _: events.append("outlets"))
    model.modelReset.connect(lambda: events.append("model"))

    model._beginResetModel()
    model._beginResetInlets("target")
    model._beginResetOutlets("source")
    model._endResetOutlets()
    model._endResetInlets()
    model._endResetModel()

    assert events == ["outlets", "inlets", "model"]
    assert model._pending_operations == []
