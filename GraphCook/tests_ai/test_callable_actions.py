"""Callable submission is independent of operator method names and decorators."""

import ast
import json
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from queue import Queue
from threading import Event, current_thread

import numpy as np
import pytest

from graphcook.engine import staged_observable_engine4 as engine
from GraphCook.tests_ai.test_operator_instances import (
    instance, make_session, observe_results, operator_script, wait_for,
)


def wait_ready(session: engine.ExecutionSession, node: engine.NodeId) -> engine.BaseOperator:
    wait_for(lambda: instance(session, node) is not None)
    operator = instance(session, node)
    assert operator is not None
    return operator


def completions(session: engine.ExecutionSession) -> Queue[tuple[engine.NodeId, str, BaseException | None]]:
    results: Queue[tuple[engine.NodeId, str, BaseException | None]] = Queue()
    session.events.action_finished.connect(lambda *args: results.put(args))
    return results


def test_action_decorator_submits_bound_method_with_inlets(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
from threading import current_thread
from graphcook.engine.staged_observable_engine4 import action

@operator_function
def Source():
    return lambda frame: frame * 2

class Target(BaseOperator):
    source = Property()
    amount = Property(int, default=3)

    @action
    def run(self, *, source, amount):
        self.worker = current_thread()
        yield source(5) + amount

    def ordinary(self):
        return current_thread()
''')
    source, node = engine.NodeId("source"), engine.NodeId("target")
    session.add_node(source, engine.OperatorHandle("Source"))
    session.add_node(node, engine.OperatorHandle("Target"))
    session.add_link(source, node, "source")
    progress: list[int] = []
    session.events.action_progress.connect(lambda target, name, value: progress.append(value))
    done = completions(session)
    session.start()
    operator = wait_ready(session, node)
    assert session.operator_actions(node) == ("ordinary", "run")
    ordinary = session.operator_action(node, "ordinary")
    run = session.operator_action(node, "run")
    assert ordinary is not None and ordinary() is current_thread()
    assert run is not None and run() is True
    assert done.get(timeout=3) == (node, "run", None)
    assert operator.worker is session
    assert progress == [13]


def test_inline_function_resolves_inputs_on_worker_and_emits_progress(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
from threading import current_thread

@operator_function
def source(build_threads):
    build_threads.append(current_thread())
    return lambda frame: frame * 2

class Target(BaseOperator):
    source = Property()
    amount = Property(int, default=7)

    def __call__(self, source, amount=7):
        return source
''')
    source, node = engine.NodeId("source"), engine.NodeId("target")
    build_threads: list[object] = []
    session.add_node(source, engine.OperatorHandle("source"))
    session.set_attribute(source, "build_threads", build_threads)
    session.add_node(node, engine.OperatorHandle("Target"))
    session.add_link(source, node, "source")
    done = completions(session)
    progress: list[object] = []
    session.events.action_progress.connect(lambda target, name, value: progress.append(value))
    session.start()
    wait_ready(session, node)
    assert build_threads == []
    received: list[object] = []

    def work(*, source: Callable[[int], int], amount: int, extra: int = 3) -> Iterator[dict[str, int]]:
        received.append(current_thread())
        received.append(source(5) + amount + extra)
        yield {"completed": 1, "total": 2}
        yield {"completed": 2, "total": 2}

    assert session.invoke_action(node, work)
    assert done.get(timeout=3) == (node, "work", None)
    assert received == [session, 20]
    assert build_threads == [session]
    assert progress == [{"completed": 1, "total": 2}, {"completed": 2, "total": 2}]
    assert not session.action_running()


def test_only_one_action_runs_and_yields_do_not_evaluate_the_preview(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
class Target(BaseOperator):
    def __init__(self, session, node):
        super().__init__(session, node)
        self.builds = 0

    def __call__(self, value=0):
        self.builds += 1
        return lambda frame: value
''')
    node = engine.NodeId("target")
    session.add_node(node, engine.OperatorHandle("Target"))
    results = observe_results(session, node)
    done = completions(session)
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == 0
    operator = wait_ready(session, node)
    entered, release = Event(), Event()
    progress: list[int] = []
    session.events.action_progress.connect(lambda target, name, value: progress.append(value))

    def work() -> Iterator[int]:
        session.set_attribute(node, "value", 1)
        yield 1
        entered.set()
        if not release.wait(3):
            raise TimeoutError("Test did not release action")
        session.set_attribute(node, "value", 2)
        yield 2

    try:
        assert session.invoke_action(node, work)
        assert entered.wait(3)
        assert session.action_running()
        assert not session.invoke_action(node, lambda: None)
        assert operator.builds == 1
        assert results.empty()
        assert progress == [1]
    finally:
        release.set()
    assert done.get(timeout=3) == (node, "work", None)
    assert results.get(timeout=3) == 2
    assert operator.builds == 2
    assert progress == [1, 2]


@pytest.mark.parametrize("edit", ["attribute", "script", "remove"])
def test_external_edits_interrupt_actions_and_run_generator_cleanup(
    make_session: Callable[[str], engine.ExecutionSession], edit: str,
) -> None:
    script = "class Target(BaseOperator):\n    pass\n"
    session = make_session(script)
    node = engine.NodeId("target")
    session.add_node(node, engine.OperatorHandle("Target"))
    done = completions(session)
    session.start()
    original = wait_ready(session, node)
    entered, release, closed = Event(), Event(), Event()

    def work() -> Iterator[int]:
        try:
            yield 1
            entered.set()
            if not release.wait(3):
                raise TimeoutError("Test did not release action")
            session.set_attribute(node, "obsolete", True)
            yield 2
        finally:
            closed.set()

    try:
        assert session.invoke_action(node, work)
        assert entered.wait(3)
        if edit == "attribute":
            session.set_attribute(node, "edited", True)
        elif edit == "script":
            session.set_script(operator_script(script.replace("pass", "value = 2")))
            # Automatic script execution is deferred for the entire action.
            assert isinstance(session.get_script_status(), engine.DirtyStatus)
            assert instance(session, node) is original
        else:
            session.remove_node(node)
    finally:
        release.set()
    target, name, error = done.get(timeout=3)
    assert (target, name) == (node, "work")
    assert isinstance(error, RuntimeError) and "interrupted" in str(error)
    assert closed.is_set()
    assert not session.action_running()
    if edit != "remove":
        assert "obsolete" not in session.attributes(node)
    if edit == "script":
        wait_for(lambda: isinstance(session.get_script_status(), engine.SucceededStatus))
        wait_for(lambda: instance(session, node) is not original)


def test_action_input_samples_do_not_poison_cache_after_its_own_edits(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
@operator_function
def source(offset=0):
    return lambda frame: offset + frame

class Target(BaseOperator):
    pass
''')
    source_node, node = engine.NodeId("source"), engine.NodeId("target")
    session.add_node(source_node, engine.OperatorHandle("source"))
    session.add_node(node, engine.OperatorHandle("Target"))
    session.add_link(source_node, node, "source")
    results = observe_results(session, node)
    done = completions(session)
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == 1

    def work(*, source: Callable[[int], int]) -> Iterator[int]:
        session.set_attribute(source_node, "offset", 10)
        assert source(2) == 2  # This action intentionally uses its original inputs.
        yield 2

    assert session.invoke_action(node, work)
    assert done.get(timeout=3) == (node, "work", None)
    assert results.get(timeout=3) == 11
    session.set_context(2)
    assert results.get(timeout=3) == 12


def test_errors_release_the_slot_and_no_input_actions_skip_broken_upstream(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
def broken():
    raise AssertionError("This upstream operator must not be evaluated")

class Target(BaseOperator):
    pass
''')
    source, node = engine.NodeId("source"), engine.NodeId("target")
    session.add_node(source, engine.OperatorHandle("broken"))
    session.add_node(node, engine.OperatorHandle("Target"))
    session.add_link(source, node, "source")
    done = completions(session)
    session.start()
    wait_ready(session, node)

    def fail() -> None:
        raise ValueError("failure from the action")

    assert session.invoke_action(node, fail)
    assert isinstance(done.get(timeout=3)[2], ValueError)
    assert not session.action_running()
    values: list[int] = []
    action = partial(values.append, 42)
    assert session.invoke_action(node, action)
    assert done.get(timeout=3) == (node, "partial", None)
    assert values == [42]
    with pytest.raises(TypeError, match="callable"):
        session.invoke_action(node, "a method name is not a callable")


def test_discovery_lists_public_methods_without_calling_properties(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
class Target(BaseOperator):
    def ordinary(self):
        return 42

    def _private(self):
        pass

    @property
    def expensive(self):
        raise AssertionError("Discovery executed a property")
''')
    node = engine.NodeId("target")
    session.add_node(node, engine.OperatorHandle("Target"))
    session.start()
    wait_ready(session, node)
    assert session.operator_actions(node) == ("ordinary",)
    assert session.operator_action(node, "ordinary")() == 42
    assert session.operator_action(node, "_private") is None
    assert session.operator_action(node, "signature") is None
    assert not session.action_running()


def test_example_write_method_submits_inline_writer_and_writes_requested_frames(
    make_session: Callable[[str], engine.ExecutionSession], tmp_path: Path,
) -> None:
    path = Path(__file__).resolve().parents[2] / "examples" / "staged_video_demo_v6.cook.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    # Exercise the actual writer without importing unrelated optional blur models.
    definition = next(
        item for item in ast.parse(data["init"]).body
        if isinstance(item, ast.ClassDef) and item.name == "WriteVideo"
    )
    script = (
        "from pathlib import Path\nfrom collections.abc import Callable, Iterator\n"
        "import numpy as np\nfrom vfxops.image.io import encode_png\n"
        "type Video = Callable[[int], np.ndarray]\n"
        + ast.get_source_segment(data["init"], definition)
    )
    session = make_session(script)
    node = engine.NodeId("write")
    session.add_node(node, engine.OperatorHandle("WriteVideo"))
    sample_threads: list[object] = []

    def source(frame: int) -> np.ndarray:
        sample_threads.append(current_thread())
        return np.full((2, 3, 4), frame / 10, dtype=np.float32)

    for key, value in {
        "source": source, "path": str(tmp_path / "frame.{frame:04d}.png"),
        "first": 2, "last": 3,
    }.items():
        session.set_attribute(node, key, value)
    done = completions(session)
    progress: list[int] = []
    session.events.action_progress.connect(lambda target, name, value: progress.append(value))
    session.start()
    wait_ready(session, node)
    write = session.operator_action(node, "write")
    assert write is not None and write()
    assert done.get(timeout=5) == (node, "writing", None)
    assert progress == [2, 3]
    assert sample_threads == [session, session]
    assert sorted(item.name for item in tmp_path.iterdir()) == ["frame.0002.png", "frame.0003.png"]
    assert (tmp_path / "frame.0002.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
