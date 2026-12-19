"""Frame selection and publication in the staged session."""

from queue import Queue
from threading import Event

import networkx as nx

from graphcook.engine.staged_observable_engine4 import (
    DirtyStatus,
    ExecutionSession,
    FailedStatus,
    NodeId,
    OperatorHandle,
    StagedGraphExecutorStrategy,
    SucceededStatus,
)


def observe_results(session: ExecutionSession, target: NodeId) -> Queue[int]:
    results: Queue[int] = Queue()

    def on_status(nodes: frozenset[NodeId]) -> None:
        if target in nodes:
            status = session.node_status(target)
            if isinstance(status, SucceededStatus):
                results.put(status.value)

    session.events.node_status_changed.connect(on_status)
    return results


def test_frame_changes_rerender_selected_node_without_reloading_script() -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy, script="""
from graphcook.engine.staged_observable_engine4 import operator_function

@operator_function
def source():
    return lambda frame: frame

@operator_function
def echo(source):
    return lambda frame: source(frame) + source(frame + 1)
""")
    source, target = NodeId("source"), NodeId("echo")
    session.add_node(source, OperatorHandle("source"))
    session.add_node(target, OperatorHandle("echo"))
    session.add_link(source, target, "source")
    session.set_current_node(target)
    results = observe_results(session, target)
    changes: list[int] = []
    session.events.context_changed.connect(changes.append)
    session.start()
    try:
        assert results.get(timeout=3) == 3
        loaded = session.get_script_status()
        session.set_context(7)
        assert results.get(timeout=3) == 15
        assert session.get_script_status() is loaded
        # The last upstream sample was frame 8, but the viewer is at 7.
        status = session.node_status(source)
        assert isinstance(status, SucceededStatus) and status.value == 7
        session.set_context(7)
        assert changes == [7]
        assert session.node_status(source) is status
    finally:
        session.stop()


def test_scrubbing_while_rendering_publishes_only_latest_frame() -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy, script="""
from graphcook.engine.staged_observable_engine4 import operator_function

@operator_function
def source(entered, release):
    def render(frame):
        if frame == 1:
            entered.set()
            if not release.wait(3):
                raise TimeoutError("Frame change blocked")
        return frame
    return render
""")
    entered, release = Event(), Event()
    node = NodeId("source")
    session.add_node(node, OperatorHandle("source"))
    session.set_attribute(node, "entered", entered)
    session.set_attribute(node, "release", release)
    session.set_current_node(node)
    results = observe_results(session, node)
    session.start()
    try:
        assert entered.wait(3)
        session.set_context(4)
        session.set_context(9)
        release.set()
        assert results.get(timeout=3) == 9
        assert session.cached_context(node) == {1, 9}
    finally:
        release.set()
        session.stop()


def test_echo_reuses_samples_and_invalidates_only_edited_branch() -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy, script="""
from graphcook.engine.staged_observable_engine4 import operator_function

@operator_function
def source(calls, offset=0):
    def render(frame):
        calls.append(frame)
        return frame + offset
    return render

@operator_function
def echo(source, builds, duration=2):
    builds.append(duration)
    return lambda frame: sum(source(frame + i) for i in range(duration))
""")
    source, echo = NodeId("source"), NodeId("echo")
    calls: list[int] = []
    builds: list[int] = []
    session.add_node(source, OperatorHandle("source"))
    session.add_node(echo, OperatorHandle("echo"))
    session.set_attribute(source, "calls", calls)
    session.set_attribute(echo, "builds", builds)
    session.add_link(source, echo, "source")
    session.set_current_node(echo)
    results = observe_results(session, echo)
    changes: list[frozenset[NodeId]] = []
    session.events.cached_frames_changed.connect(changes.append)
    session.start()
    try:
        assert results.get(timeout=3) == 3
        session.set_context(2)
        assert results.get(timeout=3) == 5
        assert session.cached_context(source) == {1, 2, 3}
        assert session.cached_context(echo) == {1, 2}
        assert calls == [1, 2, 3]
        assert session.node_status(source) == SucceededStatus(value=2)

        session.set_context(1)
        assert results.get(timeout=3) == 3
        assert builds == [2, 2]  # A target hit bypasses even the factories.
        assert session.node_status(source) == DirtyStatus()

        session.set_current_node(None)
        session.set_attribute(echo, "duration", 3)
        assert changes[-1] == {echo}
        assert session.cached_context(echo) == set()
        assert session.cached_context(source) == {1, 2, 3}
        session.set_current_node(echo)
        assert results.get(timeout=3) == 6
        assert calls == [1, 2, 3]

        session.set_current_node(None)
        session.set_attribute(source, "offset", 10)
        assert changes[-1] == {source, echo}
        assert not session.cached_context(source)
        assert not session.cached_context(echo)
        session.set_current_node(echo)
        assert results.get(timeout=3) == 36
        session.remove_node(source)
        assert not session.cached_context(source)
        assert not session.cached_context(echo)
    finally:
        session.stop()


def test_edit_during_render_rejects_obsolete_cache_write() -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy, script="""
from graphcook.engine.staged_observable_engine4 import operator_function

@operator_function
def source(entered, release, offset=0):
    def render(frame):
        entered.set()
        if not release.wait(3):
            raise TimeoutError()
        return frame + offset
    return render
""")
    entered, release = Event(), Event()
    node = NodeId("source")
    session.add_node(node, OperatorHandle("source"))
    session.set_attribute(node, "entered", entered)
    session.set_attribute(node, "release", release)
    session.set_current_node(node)
    results = observe_results(session, node)
    session.start()
    try:
        assert entered.wait(3)
        session.set_attribute(node, "offset", 10)
        release.set()
        assert results.get(timeout=3) == 11
        assert session.cached_context(node) == {1}
    finally:
        release.set()
        session.stop()


def test_failed_target_retains_successful_samples_through_script_edit() -> None:
    script = """
from graphcook.engine.staged_observable_engine4 import operator_function

@operator_function
def source():
    return lambda frame: frame

@operator_function
def target(source):
    return lambda frame: source(frame + 1) / 0
"""
    session = ExecutionSession(StagedGraphExecutorStrategy, script=script)
    source, target = NodeId("source"), NodeId("target")
    session.add_node(source, OperatorHandle("source"))
    session.add_node(target, OperatorHandle("target"))
    session.add_link(source, target, "source")
    session.set_current_node(target)
    results = observe_results(session, target)
    failed = Event()

    def observe_failure(nodes: frozenset[NodeId]) -> None:
        if target in nodes and isinstance(session.node_status(target), FailedStatus):
            failed.set()

    session.events.node_status_changed.connect(observe_failure)
    session.start()
    try:
        assert failed.wait(3)
        assert not session.cached_context(target)
        assert session.cached_context(source) == {2}
        session.set_script(script.replace("/ 0", "+ 1"))
        assert results.get(timeout=3) == 3
        assert session.cached_context(target) == {1}
        session.set_script(script.replace("/ 0", "+ 2"))
        assert results.get(timeout=3) == 4
        assert session.cached_context(source) == {2}
    finally:
        session.stop()


def test_budget_eviction_preserves_in_flight_snapshot() -> None:
    strategy = StagedGraphExecutorStrategy(cache_budget_bytes=4)
    node = NodeId("source")
    graph = nx.MultiDiGraph()
    graph.add_node(node, __operator__=lambda: lambda frame: bytes(frame), kwargs={})
    strategy.execute(graph, [node], ctx=2, callback=lambda *_: None)
    snapshot = strategy.snapshot()
    strategy.execute(graph, [node], ctx=3, callback=lambda *_: None)
    assert strategy.cached_frames(node) == {3}
    assert snapshot.cached[node] == {2: bytes(2)}
    assert strategy.execute(graph, [node], ctx=5, callback=lambda *_: None) == {node: bytes(5)}
    assert strategy.cached_frames(node) == {3}
    strategy.invalidate(node)
    assert not strategy.cached_frames(node)
    strategy.execute(graph, [node], ctx=4, callback=lambda *_: None)
    assert strategy.cached_frames(node) == {4}
