"""Exercise the v3 controller through its Qt models and real worker thread."""

import asyncio
from collections.abc import Callable, Iterator
from threading import Event

import pytest
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QApplication
from qasync import QEventLoop

from GraphCook.examples.qt_integration import async_eager_qdageditor3 as editor
from graphcook.core.execution_status import DirtyStatus, FailedStatus, SucceededStatus
from graphcook.core.graph import Graph
from graphcook.engine.eager_observable_engine import NodeId, NodeStatus, OperatorHandle


SCRIPT = '''
calls = {"source": 0, "branch": 0, "leaf": 0}

def source(value: int = 1):
    calls["source"] += 1
    return value

def branch(value: int = 0):
    calls["branch"] += 1
    return value * 2

def leaf(value: int = 0):
    calls["leaf"] += 1
    return value + 1

def counts():
    return dict(calls)
'''
A, B, C, D = (NodeId(name) for name in "ABCD")
EDIT = Qt.ItemDataRole.EditRole


@pytest.fixture
def loop(qapp: QApplication) -> Iterator[QEventLoop]:
    event_loop = QEventLoop(qapp)
    asyncio.set_event_loop(event_loop)
    try:
        yield event_loop
    finally:
        event_loop.close()
        asyncio.set_event_loop(None)


@pytest.fixture
def document(loop: QEventLoop) -> Iterator[editor.EngineDocument]:
    graph = Graph[NodeId, editor._NodeConfig]()
    for node, operator, inputs in (
        (A, "source", {"value": 1}), (B, "branch", {}),
        (C, "leaf", {}), (D, "source", {"value": 10}),
    ):
        graph.add_node(node, editor._NodeConfig(
            __operator__=OperatorHandle(operator), kwargs=inputs,
        ))
    graph.add_link(A, B, "value")
    graph.add_link(B, C, "value")
    model = editor.EngineDocument(editor.EngineConfig(SCRIPT, graph))
    model.controller._timer.setInterval(10)
    try:
        yield model
    finally:
        model.close()
        loop.run_until_complete(asyncio.sleep(0.01))


async def wait_until(predicate: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + 3
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("Controller did not reach the expected state")
        await asyncio.sleep(0.005)


async def initialize(document: editor.EngineDocument) -> None:
    document.controller.invalidate_script()
    await wait_until(lambda: document.controller.is_idle)
    assert result(document, C) == 3


def result(document: editor.EngineDocument, node: NodeId) -> object:
    status = document.controller.state.statuses[node]
    assert isinstance(status, SucceededStatus)
    return status.value


async def counts(document: editor.EngineDocument) -> dict[str, int]:
    return await document.client.submit(
        lambda executor: executor._operators[OperatorHandle("counts")]()
    )


def test_shared_config_runtime_and_serialization(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        assert document.controller.config is document._config
        assert document.graph_model.toPlainGraph() is document._config.graph
        assert document.graph_model._state is document.controller.state
        new_script = SCRIPT.replace("return value + 1", "return value + 5")
        document.script_model.setPlainText(new_script)
        assert document._config.script == new_script
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 7
        restored = editor.EngineDocument.deserialize(document.serialize())
        try:
            assert restored._config.asdict() == document._config.asdict()
        finally:
            restored.close()
    loop.run_until_complete(scenario())


def test_invalidations_union_descendants_and_reuse_upstream_cache(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        await initialize(document)
        messages: list[str] = []
        document.graphStatusChanged.connect(lambda message, error: messages.append(message))
        document.controller.invalidate_nodes(B)
        assert document.controller.dirty_nodes == {B, C}
        assert isinstance(document.controller.state.statuses[C], DirtyStatus)
        document.controller.invalidate_nodes(D)
        document.controller.invalidate_nodes(B)
        assert document.controller.dirty_nodes == {B, C, D}
        await wait_until(lambda: document.controller.is_idle)
        assert await counts(document) == {"source": 3, "branch": 2, "leaf": 2}
        assert messages.count("Executing graph...") == 1
        assert document.controller.dirty_nodes == set()
    loop.run_until_complete(scenario())


def test_script_requests_coalesce_and_graph_errors_are_not_gated(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        messages: list[str] = []
        document.scriptStatusChanged.connect(lambda message, error: messages.append(message))
        document.controller.invalidate_script()
        document.controller.invalidate_script()
        await wait_until(lambda: document.controller.is_idle)
        assert messages.count("Evaluating script...") == 1
        document.script_model.setPlainText("def broken(")
        await wait_until(lambda: document.controller.is_idle)
        assert not document.controller.state.operators
        assert isinstance(document.controller.state.statuses[A], FailedStatus)
        assert document.graph_model.nodeData("A", 0) == "source"
        document.script_model.setPlainText(SCRIPT)
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 3
    loop.run_until_complete(scenario())


def test_graph_can_run_before_script_evaluation(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        document.controller.invalidate_graph()
        await wait_until(lambda: document.controller.is_idle)
        assert isinstance(document.controller.state.statuses[A], FailedStatus)
    loop.run_until_complete(scenario())


def test_link_and_node_removal_invalidate_former_dependents(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        await initialize(document)
        document.graph_model.removeLinks([("A", "out", "B", "value")])
        assert document.controller.dirty_nodes == {B, C}
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 1
        document.graph_model.addLinks([("A", "out", "B", "value")])
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 3
        document.graph_model.removeNodes(["B"])
        assert C in document.controller.dirty_nodes
        assert B not in document.controller.state.statuses
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 1
    loop.run_until_complete(scenario())


@pytest.mark.parametrize("fail", [False, True])
def test_busy_worker_uses_snapshot_and_discards_stale_responses(
    document: editor.EngineDocument, loop: QEventLoop,
    monkeypatch: pytest.MonkeyPatch, fail: bool,
) -> None:
    entered, release = Event(), Event()
    original = editor.EagerExecutor.execute_subgraph
    observed: list[int] = []

    def execute(
        executor: editor.EagerExecutor,
        graph: Graph[NodeId, editor._NodeConfig], dirty: set[NodeId],
    ) -> dict[NodeId, NodeStatus]:
        if not entered.is_set():
            entered.set()
            if not release.wait(3):
                raise TimeoutError("Test failed to release worker")
            observed.append(graph.attributes(A)["kwargs"]["value"])
            if fail:
                raise ValueError("obsolete error")
        return original(executor, graph, dirty)

    async def scenario() -> None:
        await initialize(document)
        published: list[object] = []
        errors: list[str] = []
        def record(nodes: set[NodeId]) -> None:
            status = document.controller.state.statuses[A]
            if A in nodes and isinstance(status, SucceededStatus):
                published.append(status.value)
        document.controller.statusesChanged.connect(record)
        document.graphStatusChanged.connect(
            lambda message, error: errors.append(message) if error else None
        )
        with monkeypatch.context() as patch:
            patch.setattr(editor.EagerExecutor, "execute_subgraph", execute)
            try:
                document.graph_model.setInletData("A", "value", 2, EDIT)
                await wait_until(entered.is_set)
                document.graph_model.setInletData("A", "value", 3, EDIT)
                await asyncio.sleep(0.03)  # Timer expires while drain is busy.
                release.set()
                await wait_until(lambda: document.controller.is_idle)
            finally:
                release.set()
        assert observed == [2]
        assert published == [3]
        assert result(document, C) == 7
        assert errors == []
    loop.run_until_complete(scenario())


def test_window_commands_and_runtime_notifications_do_not_loop(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    window = editor.DocumentWindow()
    window.setDocument(document)
    async def scenario() -> None:
        window._execute_script_action.trigger()
        await wait_until(lambda: document.controller.is_idle)
        assert result(document, C) == 3
        before = await counts(document)
        document.graph_model.refreshStatuses({A, B, C})
        document.graph_model.refreshOperators()
        await asyncio.sleep(0.04)
        assert await counts(document) == before
        window._execute_graph_action.trigger()
        await wait_until(lambda: document.controller.is_idle)
        assert (await counts(document))["source"] == before["source"] + 2
    try:
        loop.run_until_complete(scenario())
    finally:
        window.setDocument(None)
        window.close()


def test_close_discards_queued_work(document: editor.EngineDocument) -> None:
    document.controller.invalidate_script()
    document.close()
    document.controller.invalidate_graph()
    assert document.controller.is_idle
    assert not document.worker.is_alive()


def test_published_mutable_values_do_not_share_worker_cache(
    document: editor.EngineDocument, loop: QEventLoop,
) -> None:
    async def scenario() -> None:
        document.script_model.setPlainText(SCRIPT.replace("return value\n", "return [value]\n"))
        # Remove consumers whose operators expect numbers.
        document.graph_model.removeNodes(["B", "C"])
        await wait_until(lambda: document.controller.is_idle)
        published = result(document, A)
        assert published == [1]
        assert isinstance(published, list)
        published.append(99)
        cached = await document.client.submit(lambda executor: list(executor.cache[A]))
        assert cached == [1]
    loop.run_until_complete(scenario())
