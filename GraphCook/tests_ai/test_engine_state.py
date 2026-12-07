import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "examples" / "qt_integration"))

from async_eager_qdageditor3 import EngineState, _NodeConfig  # noqa: E402
from graphcook.core.execution_status import RunningStatus, SucceededStatus  # noqa: E402
from graphcook.core.graph import Graph  # noqa: E402
from graphcook.engine.eager_observable_engine import NodeId, OperatorHandle  # noqa: E402
from graphcook.core.observable_graph import ObservableGraph  # noqa: E402


def config(operator: str, **kwargs: object) -> _NodeConfig:
    return _NodeConfig(__operator__=OperatorHandle(operator), kwargs=dict(kwargs))


@pytest.fixture
def state() -> EngineState:
    state = EngineState()
    state.script.set("def source() -> int: return 1")
    state.graph.add_node(NodeId("a"), config("source"))
    state.graph.add_node(NodeId("b"), config("double", extra=1))
    state.graph.add_link(NodeId("a"), NodeId("b"), "x")
    return state


def test_asdict_round_trip_restores_saved_half_only(state: EngineState) -> None:
    state.statuses.update({NodeId("a"): RunningStatus()})

    restored = EngineState.from_dict(state.asdict())

    assert restored.script.get() == state.script.get()
    assert isinstance(restored.graph, ObservableGraph)
    assert set(restored.graph.nodes()) == {NodeId("a"), NodeId("b")}
    assert set(restored.graph.links()) == set(state.graph.links())
    assert dict(restored.statuses) == {}
    assert "statuses" not in state.asdict()


def test_snapshot_is_an_independent_plain_copy(state: EngineState) -> None:
    snapshot = state.snapshot()

    state.script.set("changed")
    state.graph.set_attributes(NodeId("b"), config("double", extra=2))
    state.graph.remove_node(NodeId("a"))

    assert snapshot.script == "def source() -> int: return 1"
    assert type(snapshot.graph) is Graph
    assert set(snapshot.graph.nodes()) == {NodeId("a"), NodeId("b")}
    assert snapshot.graph.attributes(NodeId("b"))["kwargs"] == {"extra": 1}


def test_removing_a_node_discards_only_its_status(state: EngineState) -> None:
    state.statuses.update({
        NodeId("a"): SucceededStatus(1),
        NodeId("b"): SucceededStatus(2),
    })

    state.graph.remove_node(NodeId("a"))

    assert set(state.statuses) == {NodeId("b")}


def test_status_writes_do_not_notify_graph_listeners(state: EngineState) -> None:
    changes: list[object] = []
    state.graph.listen(changes.append)

    state.statuses.update({NodeId("a"): RunningStatus()})

    assert changes == []


def test_from_dict_rejects_missing_script() -> None:
    with pytest.raises(ValueError):
        EngineState.from_dict({"graph": {"nodes": {}, "links": []}})
