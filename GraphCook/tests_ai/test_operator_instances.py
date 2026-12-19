"""Per-node operator lifetimes, legacy adapters, and livecoding on the worker."""

import inspect
import json
import time
from collections.abc import Callable, Iterator
from queue import Queue
from threading import Event
from typing import Any

import pytest

from graphcook.engine import staged_observable_engine4 as engine


def operator_script(source: str) -> str:
    return (
        "from graphcook.engine.staged_observable_engine4 import BaseOperator, Property, operator_function\n"
        + source
    )


def wait_for(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 3
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("Timed out waiting for the execution worker")
        Event().wait(0.005)


@pytest.fixture
def make_session() -> Iterator[Callable[[str], engine.ExecutionSession]]:
    sessions: list[engine.ExecutionSession] = []

    def make(script: str) -> engine.ExecutionSession:
        session = engine.ExecutionSession(engine.StagedGraphExecutorStrategy, script=operator_script(script))
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        session.stop()


def observe_results(session: engine.ExecutionSession, node: engine.NodeId) -> Queue[Any]:
    results: Queue[Any] = Queue()

    def on_status(nodes: frozenset[engine.NodeId]) -> None:
        if node in nodes:
            status = session.node_status(node)
            if isinstance(status, engine.SucceededStatus):
                results.put(status.value)

    session.events.node_status_changed.connect(on_status)
    return results


def instance(session: engine.ExecutionSession, node: engine.NodeId) -> engine.BaseOperator | None:
    with session._lock:
        return session._operator_instances.get(node)


def test_exports_are_normalized_without_changing_script_globals() -> None:
    classes = engine._execute_script('''
from graphcook.engine.staged_observable_engine4 import BaseOperator, operator_function
from functools import partial

def helper(value=3):
    return value * 2

def source(value=3):
    return lambda frame: helper(value) + frame

class Native(BaseOperator):
    def __call__(self, value=7):
        return lambda frame: value + frame

@operator_function
def decorated(value=8):
    return lambda frame: value + frame

callable_object = partial(source, value=10)
__all__ = ["source", "Native", "decorated", "callable_object"]
''')
    assert set(classes) == {"source", "Native", "decorated", "callable_object"}
    assert issubclass(classes["source"], engine.OperatorFunction)
    assert issubclass(classes["Native"], engine.BaseOperator)
    assert not issubclass(classes["Native"], engine.OperatorFunction)
    assert classes["decorated"]._function.__name__ == "decorated"
    assert inspect.isfunction(classes["decorated"]._function)
    session = engine.ExecutionSession(engine.StagedGraphExecutorStrategy)
    node = engine.NodeId("example")
    assert classes["source"](session, node)(value=4)(1) == 9
    assert classes["Native"](session, node)()(1) == 8
    assert classes["decorated"](session, node)()(1) == 9
    assert classes["callable_object"](session, node)()(1) == 21


def test_signatures_describe_inputs_without_constructing_operators() -> None:
    classes = engine._execute_script('''
from graphcook.engine.staged_observable_engine4 import BaseOperator, Property, operator_function
@operator_function
def source(value: int = 3):
    return lambda frame: value

class Native(BaseOperator):
    source = Property()
    amount = Property(int, default=2)

    def __init__(self, session, node):
        raise AssertionError("Discovery must not instantiate me")

    def __call__(self, source, *, amount: int = 2):
        return source

    def reset(self):
        pass
''')
    assert classes["source"].signature().inlets["value"].default == 3
    signature = classes["Native"].signature()
    assert set(signature.inlets) == {"source", "amount"}
    assert signature.inlets["source"].default is inspect.Parameter.empty
    assert signature.actions == ("reset",)


COUNTER_SCRIPT = '''
class Counter(BaseOperator):
    def __init__(self, session, node):
        super().__init__(session, node)
        self.calls = 0

    def __call__(self, amount=1):
        self.calls += 1
        calls = self.calls
        return lambda frame: (calls, amount, frame)

def other():
    return lambda frame: 10
'''


def test_instances_are_per_node_and_survive_input_and_frame_changes(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session(COUNTER_SCRIPT)
    first, second = engine.NodeId("first"), engine.NodeId("second")
    for node in (first, second):
        session.add_node(node, engine.OperatorHandle("Counter"))
    results = observe_results(session, first)
    session.set_current_node(first)
    session.start()
    assert results.get(timeout=3) == (1, 1, 1)
    original = instance(session, first)
    assert original is not None
    assert original.session is session and original.node == first
    assert instance(session, second) is not original

    session.set_attribute(first, "amount", 5)
    assert results.get(timeout=3) == (2, 5, 1)
    session.set_context(4)
    assert results.get(timeout=3) == (3, 5, 4)
    assert instance(session, first) is original
    assert session.operator_of(first) == engine.OperatorHandle("Counter")
    assert session._operator_catalog[engine.OperatorHandle("Counter")] is type(original)
    # Runtime fields are not persisted; the document still contains symbols.
    saved = json.loads(json.dumps(session.asdict()))
    assert saved["graph"]["nodes"]["first"] == {
        "__operator__": "Counter", "amount": {"type": "literal", "value": 5},
    }
    restored = engine.ExecutionSession.fromdict(saved)
    try:
        restored_results = observe_results(restored, first)
        restored.set_current_node(first)
        restored.start()
        assert restored_results.get(timeout=3) == (1, 5, 1)
        assert instance(restored, first) is not original
    finally:
        restored.stop()


def test_livecoding_preserves_unaffected_instances_and_replaces_changed_class(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session(COUNTER_SCRIPT)
    node = engine.NodeId("counter")
    session.add_node(node, engine.OperatorHandle("Counter"))
    results = observe_results(session, node)
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == (1, 1, 1)
    original = instance(session, node)
    unrelated = COUNTER_SCRIPT.replace("lambda frame: 10", "lambda frame: 20")
    session.set_script(operator_script(unrelated))
    wait_for(lambda: isinstance(session.get_script_status(), engine.SucceededStatus))
    assert instance(session, node) is original
    assert session.node_status(node).value == (1, 1, 1)

    changed = unrelated.replace("self.calls = 0", "self.calls = 100")
    previous_revision = session.operator_signature(engine.OperatorHandle("Counter")).revision
    session.set_script(operator_script(changed))
    assert results.get(timeout=3) == (101, 1, 1)
    assert instance(session, node) is not original
    assert session.operator_signature(engine.OperatorHandle("Counter")).revision > previous_revision


@pytest.mark.parametrize("kind", ["helper", "base", "global"])
def test_changed_python_dependencies_replace_instances(
    make_session: Callable[[str], engine.ExecutionSession], kind: str,
) -> None:
    scripts = {
        "helper": "def helper():\n    return 10\n\nclass Native(BaseOperator):\n    def __call__(self):\n        return lambda frame: helper()\n",
        "base": "class Parent(BaseOperator):\n    def __call__(self):\n        return lambda frame: 10\n\nclass Native(Parent):\n    pass\n",
        "global": "VALUE = 10\n\nclass Native(BaseOperator):\n    def __call__(self):\n        return lambda frame: VALUE\n",
    }
    script = scripts[kind]
    session = make_session(script)
    node = engine.NodeId("native")
    session.add_node(node, engine.OperatorHandle("Native"))
    results = observe_results(session, node)
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == 10
    original = instance(session, node)
    session.set_script(operator_script(script.replace("10", "20")))
    assert results.get(timeout=3) == 20
    assert instance(session, node) is not original


def test_operator_function_adapts_functions_and_callable_classes(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
@operator_function
def source(offset=2):
    return lambda frame: offset + frame

@operator_function
class Legacy:
    def __init__(self, source, scale=3):
        self.source = source
        self.scale = scale

    def __call__(self, frame):
        return self.source(frame) * self.scale
''')
    source, target = engine.NodeId("source"), engine.NodeId("legacy")
    session.add_node(source, engine.OperatorHandle("source"))
    session.add_node(target, engine.OperatorHandle("Legacy"))
    session.add_link(source, target, "source")
    results = observe_results(session, target)
    session.set_current_node(target)
    session.start()
    assert results.get(timeout=3) == 9
    wrapped = instance(session, target)
    assert isinstance(wrapped, engine.OperatorFunction)
    session.set_attribute(source, "offset", 5)
    assert results.get(timeout=3) == 18
    assert instance(session, target) is wrapped


def test_bound_action_resolves_inputs_and_publishes_attributes(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    native = '''
class Native(BaseOperator):
    source = Property()
    amount = Property(int, default=5)
    published = Property(int, default=0)

    def __init__(self, session, node):
        super().__init__(session, node)
        self.working = 0

    def __call__(self, source, amount=5, published=0):
        return lambda frame: source(frame) + published

    def remember(self, *, source, amount):
        self.working += amount
        self.session.set_attribute(self.node, "published", source(2) + self.working)
        yield 2
'''
    session = make_session("@operator_function\ndef source():\n    return lambda frame: frame * 10\n" + native)
    source, target = engine.NodeId("source"), engine.NodeId("native")
    session.add_node(source, engine.OperatorHandle("source"))
    session.add_node(target, engine.OperatorHandle("Native"))
    session.add_link(source, target, "source")
    results = observe_results(session, target)
    finished: Queue[tuple[engine.NodeId, str, object]] = Queue()
    session.events.action_finished.connect(lambda *args: finished.put(args))
    session.set_current_node(target)
    session.start()
    assert results.get(timeout=3) == 10
    original = instance(session, target)
    assert session.operator_actions(target) == ("remember",)
    assert inspect.ismethod(original.remember)
    assert session.invoke_action(target, original.remember)
    assert finished.get(timeout=3) == (target, "remember", None)
    assert results.get(timeout=3) == 35
    assert session.attribute(target, "published") == 25
    assert instance(session, target) is original
    assert original.working == 5


def test_failed_constructor_is_reported_once_and_recovers_after_livecode(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    script = '''
class Broken(BaseOperator):
    def __init__(self, session, node):
        super().__init__(session, node)
        session.attribute(node, "attempts").append(node)
        raise ValueError("constructor failed")

    def __call__(self, attempts):
        return lambda frame: 42
'''
    session = make_session(script)
    node = engine.NodeId("broken")
    attempts: list[engine.NodeId] = []
    session.add_node(node, engine.OperatorHandle("Broken"))
    session.set_attribute(node, "attempts", attempts)
    session.set_current_node(node)
    results = observe_results(session, node)
    session.start()
    wait_for(lambda: isinstance(session.node_status(node), engine.FailedStatus))
    assert str(session.node_status(node).reason) == "constructor failed"
    assert instance(session, node) is None
    session.set_context(2)
    wait_for(lambda: isinstance(session.node_status(node), engine.FailedStatus))
    assert attempts == [node]
    session.set_script(operator_script(script.replace('raise ValueError("constructor failed")', "pass")))
    assert results.get(timeout=3) == 42
    assert attempts == [node, node]


@pytest.mark.parametrize("edit", ["remove", "replace_node", "script"])
def test_constructor_cannot_install_an_instance_after_its_binding_changes(
    make_session: Callable[[str], engine.ExecutionSession], edit: str,
) -> None:
    script = '''
class Blocking(BaseOperator):
    def __init__(self, session, node):
        super().__init__(session, node)
        session.attribute(node, "entered").set()
        if not session.attribute(node, "release").wait(3):
            raise TimeoutError("Constructor blocked")

    def __call__(self, entered, release):
        return lambda frame: 1

class Replacement(BaseOperator):
    def __call__(self, entered, release):
        return lambda frame: 2
'''
    session = make_session(script)
    entered, release = Event(), Event()
    node = engine.NodeId("node")
    session.add_node(node, engine.OperatorHandle("Blocking"))
    session.set_attribute(node, "entered", entered)
    session.set_attribute(node, "release", release)
    results = observe_results(session, node)
    session.set_current_node(node)
    session.start()
    try:
        assert entered.wait(3)
        if edit in {"remove", "replace_node"}:
            session.remove_node(node)
            if edit == "replace_node":
                session.add_node(node, engine.OperatorHandle("Replacement"))
                session.set_attribute(node, "entered", entered)
                session.set_attribute(node, "release", release)
                session.set_current_node(node)
        else:
            session.set_script(operator_script(script.replace("lambda frame: 1", "lambda frame: 3")))
        release.set()
        if edit == "remove":
            session.stop()
            assert instance(session, node) is None
            assert results.empty()
        else:
            assert results.get(timeout=3) == (2 if edit == "replace_node" else 3)
    finally:
        release.set()


def test_missing_definition_releases_instance_and_recovers_when_restored(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    script = "@operator_function\ndef source():\n    return lambda frame: 7\n"
    session = make_session(script)
    node = engine.NodeId("source")
    session.add_node(node, engine.OperatorHandle("source"))
    results = observe_results(session, node)
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == 7
    original = instance(session, node)
    session.set_script(operator_script(""))
    wait_for(lambda: isinstance(session.node_status(node), engine.FailedStatus))
    assert instance(session, node) is None
    assert session.operator_of(node) == engine.OperatorHandle("source")
    session.set_script(operator_script(script))
    assert results.get(timeout=3) == 7
    assert instance(session, node) is not original


def test_adding_a_node_after_script_load_constructs_it_without_reloading(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session(COUNTER_SCRIPT)
    session.start()
    wait_for(lambda: isinstance(session.get_script_status(), engine.SucceededStatus))
    loaded = session.get_script_status()
    node = engine.NodeId("late")
    session.add_node(node, engine.OperatorHandle("Counter"))
    results = observe_results(session, node)
    session.set_current_node(node)
    assert results.get(timeout=3) == (1, 1, 1)
    assert session.get_script_status() is loaded
    session.remove_node(node)
    assert instance(session, node) is None


def test_action_can_change_working_memory_without_publishing_a_document_edit(
    make_session: Callable[[str], engine.ExecutionSession],
) -> None:
    session = make_session('''
class WorkingMemory(BaseOperator):
    def __init__(self, session, node):
        super().__init__(session, node)
        self.samples = []

    def __call__(self):
        return lambda frame: 9

    def collect(self):
        self.samples.append(self.session.context())
''')
    node = engine.NodeId("memory")
    session.add_node(node, engine.OperatorHandle("WorkingMemory"))
    results = observe_results(session, node)
    finished: Queue[object] = Queue()
    changes: list[object] = []
    session.events.attributes_changed.connect(changes.append)
    session.events.action_finished.connect(lambda *args: finished.put(args))
    session.set_current_node(node)
    session.start()
    assert results.get(timeout=3) == 9
    before = session.asdict()
    original = instance(session, node)
    assert session.invoke_action(node, original.collect)
    assert finished.get(timeout=3) == (node, "collect", None)
    assert original.samples == [1]
    assert session.asdict() == before
    assert changes == []
    assert session.cached_context(node) == {1}
    assert instance(session, node) is original
