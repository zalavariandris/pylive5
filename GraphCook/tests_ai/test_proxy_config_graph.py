"""The Qt proxy owns notifications while a plain graph stores configuration."""

from typing import Any

import pytest
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QApplication

from GraphCook.examples.qt_integration import async_eager_qdageditor2 as editor
from graphcook.core.execution_status import DirtyStatus, SucceededStatus
from graphcook.core.graph import Graph, Link
from graphcook.engine.eager_observable_engine import (
    InletSignature, NodeId, OperatorHandle, OperatorSignature,
)
from qdageditor5.core.inspector_roles import InspectorRoles


SOURCE = NodeId("source")
TARGET = NodeId("target")
LINK = ("source", "out", "target", "text")
EDIT = Qt.ItemDataRole.EditRole


@pytest.fixture
def graph() -> Graph[NodeId, editor._NodeConfig]:
    graph = Graph[NodeId, editor._NodeConfig]()
    graph.add_node(SOURCE, editor._NodeConfig(
        __operator__=OperatorHandle("source"), kwargs={"value": "stored"},
    ))
    graph.add_node(TARGET, editor._NodeConfig(
        __operator__=OperatorHandle("target"), kwargs={"extra": 3},
    ))
    graph.add_link(SOURCE, TARGET, "text")
    return graph


@pytest.fixture
def model(
    qapp: QApplication, graph: Graph[NodeId, editor._NodeConfig],
) -> editor.EagerGraphModel:
    return editor.EagerGraphModel(graph)


def test_wraps_existing_nonobservable_graph(model: editor.EagerGraphModel) -> None:
    assert list(model.nodes()) == ["source", "target"]
    assert model._mapToSource(model._mapFromSource(SOURCE)) == SOURCE
    assert model.nodeData("source", 0) == "source"
    assert model.nodeData("source", 1) == "🕸️"
    assert model.inletData("source", "value", EDIT) == "stored"
    assert list(model.inlets("target")) == ["extra", "text"]
    assert list(model.links()) == [LINK]
    assert list(model.inLinks("target", "text")) == [LINK]
    assert list(model.outLinks("source", "out")) == [LINK]
    assert list(model.outLinks("source", "other")) == []


def test_signatures_and_statuses_leave_config_unchanged(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
) -> None:
    config = graph.attributes(TARGET)
    signature = OperatorSignature(
        name="target",
        inlets={"text": InletSignature(annotation=str, default="default")},
        revision=0,
    )
    model.refreshOperatorSignatures({OperatorHandle("target"): signature})
    assert list(model.inlets("target")) == ["text", "extra"]
    assert model.inletData("target", "text", EDIT) == "default"
    assert model.inletData("target", "text", InspectorRoles.DataTypeRole) is str
    assert model.updateNodeStatus("target", SucceededStatus(value="result"))
    assert model.nodeData("target", 1) == "✨ 'result'"

    # An unchanged signature preserves status; clearing it resets derived state.
    model.refreshOperatorSignatures({OperatorHandle("target"): signature})
    assert model.nodeData("target", 1) == "✨ 'result'"
    model.refreshOperatorSignatures({})
    assert model.nodeData("target", 1) == "🕸️"
    assert model.nodeData("target", 0) == "target"
    assert list(model.inlets("target")) == ["extra", "text"]
    assert graph.attributes(TARGET) is config
    assert config == {"__operator__": OperatorHandle("target"), "kwargs": {"extra": 3}}


def test_add_node_notifies_before_and_after_mutation(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = iter(("source", "new"))
    monkeypatch.setattr(editor, "get_random_name", lambda: next(names))
    events: list[tuple[str, tuple[str, ...], bool]] = []
    model.nodesAboutToBeAdded.connect(lambda nodes: events.append(
        ("before", nodes, NodeId("new") in graph.nodes())
    ))
    model.nodesAdded.connect(lambda nodes: events.append(
        ("after", nodes, NodeId("new") in graph.nodes())
    ))

    node = model.addNode(OperatorHandle("source"))

    assert node == "new"
    assert events == [("before", ("new",), False), ("after", ("new",), True)]
    assert graph.attributes(NodeId("new")) == {
        "__operator__": OperatorHandle("source"), "kwargs": {},
    }
    assert model.nodeData(node, 1) == "🕸️"


def test_inlet_edits_update_supplied_graph_and_notify_after_mutation(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
) -> None:
    original = graph.attributes(SOURCE)
    assert original is not None
    model.updateNodeStatus("source", SucceededStatus(value="previous"))
    seen: list[Any] = []
    model.inletDataChanged.connect(
        lambda node, inlets, roles: seen.append(model.inletData(node, inlets[0], EDIT))
    )

    assert model.setInletData("source", "value", "edited", EDIT)
    assert graph.attributes(SOURCE) == {
        "__operator__": OperatorHandle("source"), "kwargs": {"value": "edited"},
    }
    assert original["kwargs"] == {"value": "stored"}
    assert model.nodeData("source", 1) == "🕸️"
    assert seen == ["edited"]
    assert not model.setInletData("source", "value", "ignored", Qt.ItemDataRole.DisplayRole)

    resets: list[str] = []
    model.inletsReset.connect(resets.append)
    assert model.setInletData("source", "value", model.EMPTY, EDIT)
    assert list(model.inlets("source")) == []
    assert model.setInletData("source", "new_input", 42, EDIT)
    assert list(model.inlets("source")) == ["new_input"]
    assert resets == ["source", "source"]


def test_link_generators_and_node_removal_notify_incident_links(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
) -> None:
    events: list[tuple[str, bool]] = []
    model.linksAboutToBeRemoved.connect(
        lambda links: events.append(("before link", bool(tuple(graph.links()))))
    )
    model.linksRemoved.connect(
        lambda links: events.append(("after link", bool(tuple(graph.links()))))
    )
    model.nodesAboutToBeRemoved.connect(
        lambda nodes: events.append(("before node", SOURCE in graph.nodes()))
    )
    model.nodesRemoved.connect(
        lambda nodes: events.append(("after node", SOURCE in graph.nodes()))
    )

    # Keep the inlet available without its link, then reconnect through a generator.
    model.setInletData("target", "text", "fallback", EDIT)
    assert model.removeLinks(link for link in [LINK])
    assert model.addLinks(link for link in [LINK])
    assert list(graph.links()) == [Link(SOURCE, TARGET, "text")]
    events.clear()

    assert model.removeNodes(node for node in ["source"])
    assert events == [
        ("before link", True), ("after link", False),
        ("before node", True), ("after node", False),
    ]
    assert graph.nodes() == (TARGET,)
    assert list(model.links()) == []
    assert not model.updateNodeStatus("source", DirtyStatus())


def test_removing_last_link_resets_link_only_inlet(model: editor.EagerGraphModel) -> None:
    resets: list[str] = []
    model.inletsReset.connect(resets.append)
    model.removeLinks([LINK])
    assert list(model.inlets("target")) == ["extra"]
    assert resets == ["target"]


def test_rejected_batches_do_not_partially_mutate_or_leave_notifications_open(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
) -> None:
    events: list[object] = []
    model.linksAboutToBeAdded.connect(events.append)
    model.nodesAboutToBeRemoved.connect(events.append)
    with pytest.raises(ValueError, match="already connected"):
        model.addLinks([("source", "out", "target", "extra"), LINK])
    with pytest.raises(KeyError):
        model.removeNodes(["source", "missing"])
    assert events == []
    assert graph.nodes() == (SOURCE, TARGET)
    assert list(graph.links()) == [Link(SOURCE, TARGET, "text")]

    model.addLinks([("source", "out", "target", "extra")])
    assert len(list(graph.links())) == 2


def test_empty_mutations_do_not_emit_notifications(model: editor.EagerGraphModel) -> None:
    events: list[object] = []
    for signal in (model.nodesRemoved, model.linksAdded, model.linksRemoved):
        signal.connect(events.append)
    assert model.removeNodes(iter(()))
    assert model.addLinks(iter(()))
    assert model.removeLinks(iter(()))
    assert events == []


def test_execution_snapshot_survives_later_edits(
    model: editor.EagerGraphModel, graph: Graph[NodeId, editor._NodeConfig],
) -> None:
    snapshot = model.toGraph()
    model.setInletData("source", "value", "changed", EDIT)
    model.removeNodes(["target"])
    snapshot_config = snapshot.node(SOURCE)
    assert snapshot_config is not None
    snapshot_config["kwargs"]["snapshot_only"] = True
    assert graph.attributes(SOURCE) == {
        "__operator__": OperatorHandle("source"), "kwargs": {"value": "changed"},
    }
    del snapshot_config["kwargs"]["snapshot_only"]
    assert snapshot.nodes() == (SOURCE, TARGET)
    assert list(snapshot.links()) == [Link(SOURCE, TARGET, "text")]

    executor = editor.EagerExecutor()
    executor.execute_script(
        'def source(value): return value\n'
        'def target(text, extra): return f"{text}:{extra}"\n'
    )
    statuses = executor.execute_subgraph(snapshot)
    status = statuses[TARGET]
    assert isinstance(status, SucceededStatus)
    assert status.value == "stored:3"
