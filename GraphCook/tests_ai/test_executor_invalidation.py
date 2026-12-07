import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "examples" / "qt_integration"))

from async_eager_qdageditor3 import EagerExecutor, Snapshot, _NodeConfig  # noqa: E402
from graphcook.core.graph import Graph  # noqa: E402
from graphcook.engine.eager_observable_engine import NodeId, OperatorHandle  # noqa: E402

SCRIPT = """
CALLS = []

def source() -> int:
    CALLS.append("source")
    return 1

def double(x: int) -> int:
    CALLS.append("double")
    return x * 2
"""


def make_graph() -> Graph[NodeId, _NodeConfig]:
    graph = Graph[NodeId, _NodeConfig]()
    graph.add_node(NodeId("a"), _NodeConfig(__operator__=OperatorHandle("source"), kwargs={}))
    graph.add_node(NodeId("b"), _NodeConfig(__operator__=OperatorHandle("double"), kwargs={}))
    graph.add_link(NodeId("a"), NodeId("b"), "x")
    return graph


def calls(executor: EagerExecutor) -> list[str]:
    return executor._operators[OperatorHandle("source")].__globals__["CALLS"]


@pytest.fixture
def executor() -> EagerExecutor:
    return EagerExecutor()


def test_cache_is_reused_between_runs(executor: EagerExecutor) -> None:
    snapshot = Snapshot(SCRIPT, make_graph())
    executor.evaluate(snapshot)
    executor.evaluate(snapshot)
    assert calls(executor) == ["source", "double"]


def test_delete_cache_recomputes_only_deleted_nodes(executor: EagerExecutor) -> None:
    snapshot = Snapshot(SCRIPT, make_graph())
    executor.evaluate(snapshot)
    executor.delete_cache([NodeId("b")])
    executor.evaluate(snapshot)
    assert calls(executor) == ["source", "double", "double"]


def test_targets_run_only_ancestors(executor: EagerExecutor) -> None:
    result = executor.evaluate(Snapshot(SCRIPT, make_graph()), [NodeId("a")])
    assert set(result.statuses) == {NodeId("a")}
    assert calls(executor) == ["source"]


def test_empty_targets_execute_nothing_but_load_the_script(executor: EagerExecutor) -> None:
    result = executor.evaluate(Snapshot(SCRIPT, make_graph()), [])
    assert result.statuses == {}
    assert result.error is None
    assert {handle.name for handle in result.signatures} == {"source", "double"}
    assert len(executor.cache) == 0


def test_changed_operator_invalidates_it_and_descendants(executor: EagerExecutor) -> None:
    executor.evaluate(Snapshot(SCRIPT, make_graph()))
    changed = SCRIPT.replace("return 1", "return 2")
    result = executor.evaluate(Snapshot(changed, make_graph()))
    assert executor.cache[NodeId("b")] == 4
    assert result.error is None
    assert result.invalidated == {NodeId("a"), NodeId("b")}


def test_descendants_of_failed_node_are_not_reported(executor: EagerExecutor) -> None:
    graph = Graph[NodeId, _NodeConfig]()
    graph.add_node(NodeId("bad"), _NodeConfig(__operator__=OperatorHandle("double"), kwargs={}))
    graph.add_node(NodeId("after"), _NodeConfig(__operator__=OperatorHandle("double"), kwargs={}))
    graph.add_link(NodeId("bad"), NodeId("after"), "x")
    result = executor.evaluate(Snapshot(SCRIPT, graph))
    assert set(result.statuses) == {NodeId("bad")}
