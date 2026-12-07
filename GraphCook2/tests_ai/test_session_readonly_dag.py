from typing import Any

import pytest
from traits.api import TraitError
from traits.observation.events import SetChangeEvent, TraitChangeEvent

from GraphCook2.tests.test_session_dependency_graph import (
    DAG,
    ExecutionSession,
    Node,
)


def test_session_dag_cannot_be_replaced() -> None:
    dag = DAG()
    session = ExecutionSession(dag)

    with pytest.raises(TraitError):
        session.dag = DAG()

    assert session.dag is dag


@pytest.mark.parametrize("invalid_dag", [None, object()])
def test_session_rejects_invalid_dag(invalid_dag: Any) -> None:
    with pytest.raises(TypeError, match="dag must be a DAG"):
        ExecutionSession(invalid_dag)


def test_readonly_dag_remains_mutable_and_observable() -> None:
    dag = DAG()
    session = ExecutionSession(dag)
    changes: list[SetChangeEvent | TraitChangeEvent] = []
    session.observe(changes.append, "dag.nodes.items")
    node = Node()

    dag.nodes.add(node)

    assert len(changes) == 1
    assert isinstance(changes[0], SetChangeEvent)
    assert changes[0].added == {node}
    assert set(session._deps.nodes) == {node}

    dag.nodes = set()

    assert len(changes) == 2
    assert isinstance(changes[1], TraitChangeEvent)
    assert not session._deps.nodes


def test_operator_observer_follows_dag_membership(
    capsys: pytest.CaptureFixture[str],
) -> None:
    initial = Node()
    dag = DAG(nodes={initial})
    session = ExecutionSession(dag)
    added = Node()
    dag.nodes.add(added)

    assert capsys.readouterr().out == ""

    initial.operator = object()
    added.operator = object()

    assert capsys.readouterr().out.count("Operators changed:") == 2

    dag.nodes.remove(added)
    added.operator = object()

    assert capsys.readouterr().out == ""
    assert session.dag is dag
