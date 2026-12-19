from queue import Queue

from graphcook.engine.staged_observable_engine4 import (
    BaseOperator, ExecutionSession, Property, OperatorHandle, StagedGraphExecutorStrategy,
    operator_function,
)


def test_class_and_function_inlets_follow_declaration_order() -> None:
    class Parent(BaseOperator):
        source = Property()
        radius = Property(int)
        obsolete = Property()

    class Blur(Parent):
        radius = Property(float)
        obsolete = None
        amount = Property(float)

    @operator_function
    def blur(source: object, radius: float, amount: float) -> object:
        return source

    signature = Blur.signature()
    assert tuple(signature.inlets) == tuple(blur.signature().inlets) == ("source", "radius", "amount")
    assert signature.inlets["radius"].annotation is float


def test_reloading_same_script_notifies_when_only_inlet_order_changes() -> None:
    # Keep both the script revision and the inlet values unchanged.
    session = ExecutionSession(StagedGraphExecutorStrategy, script="""
from graphcook.engine.staged_observable_engine4 import BaseOperator, Property

class Example(BaseOperator):
    if session.context() == 1:
        source = Property()
        amount = Property()
    else:
        amount = Property()
        source = Property()
""")
    handle = OperatorHandle("Example")
    changes = Queue()
    session.events.operators_changed.connect(
        lambda added, removed, updated: changes.put((added, updated))
    )
    session.set_context(1)
    session.start()
    try:
        added, _ = changes.get(timeout=3)
        assert handle in added
        before = session.operator_signature(handle)
        assert before is not None and tuple(before.inlets) == ("source", "amount")

        session.set_context(2)
        session.mark_script_dirty()
        _, updated = changes.get(timeout=3)
        assert handle in updated
        after = session.operator_signature(handle)
        assert after is not None and tuple(after.inlets) == ("amount", "source")
        assert after.revision == before.revision
    finally:
        session.stop()
        session.join(timeout=3)
