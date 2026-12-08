from psygnal.containers import EventedDict

from GraphCook2.tests.test_session_psygnal import ExecutionSession, OperatorHandle


def test_replacing_node_input_removes_previous_edge() -> None:
    session = ExecutionSession()
    first = session.create_node(OperatorHandle("first"))
    second = session.create_node(OperatorHandle("second"))
    target = session.create_node(OperatorHandle("target"))

    target.inputs["name"] = first
    assert set(session._deps.edges(keys=True)) == {(first, target, "name")}

    target.inputs["name"] = second
    assert set(session._deps.edges(keys=True)) == {(second, target, "name")}

    target.inputs["name"] = "Masa"
    assert session._deps.number_of_edges() == 0


def test_deleting_input_preserves_other_link_to_same_node() -> None:
    session = ExecutionSession()
    source = session.create_node(OperatorHandle("source"))
    target = session.create_node(OperatorHandle("target"))

    target.inputs["name"] = source
    target.inputs["other"] = source
    del target.inputs["name"]
    assert set(session._deps.edges(keys=True)) == {(source, target, "other")}

    del target.inputs["other"]
    assert session._deps.number_of_edges() == 0


def test_events_from_other_node_fields_do_not_create_edges() -> None:
    session = ExecutionSession()
    source = session.create_node(OperatorHandle("source"))
    target = session.create_node(OperatorHandle("target"))
    operator: EventedDict[str, object] = EventedDict()
    target.operator = operator

    operator["name"] = source
    assert session._deps.number_of_edges() == 0

    del operator["name"]
    assert session._deps.number_of_edges() == 0
