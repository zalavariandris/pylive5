"""Phase subscriptions bracket graph mutations without changing event payloads."""

from collections.abc import Callable
from typing import cast

import pytest

from graphcook.core.changes import apply_change
from graphcook.core.graph import Link
from graphcook.core.observable_graph import ChangePhase, GraphChange, ObservableGraph


type AttributeGraph = ObservableGraph[str, dict[str, object]]
type Change = GraphChange[str, dict[str, object]]
type State = tuple[dict[str, dict[str, object]], set[Link[str]]]


def snapshot(graph: AttributeGraph) -> State:
    return (
        {node: dict(graph.attributes(node)) for node in graph.nodes()},
        set(graph.links()),
    )


@pytest.fixture
def graph() -> AttributeGraph:
    result = ObservableGraph[str, dict[str, object]]()
    result.add_node("a", {"value": 1})
    result.add_node("b", {"old": None})
    result.add_link("a", "b", "input")
    result.add_link("b", "b", "self")
    return result


@pytest.mark.parametrize(
    "mutate",
    [
        lambda graph: graph.add_node("c", {"new": True}),
        lambda graph: graph.remove_node("b"),
        lambda graph: graph.add_link("b", "a", "input"),
        lambda graph: graph.remove_link("a", "b", "input"),
        lambda graph: graph.update_attributes("a", value=2, enabled=True),
        lambda graph: graph.set_attributes("a", {"replacement": 3}),
        lambda graph: graph.unset_attribute("a", "value"),
    ],
    ids=["add-node", "remove-node", "add-link", "remove-link", "update", "replace", "unset"],
)
def test_phases_observe_old_and_new_state_with_the_same_change(
    graph: AttributeGraph, mutate: Callable[[AttributeGraph], None],
) -> None:
    old_state = snapshot(graph)
    records: list[tuple[ChangePhase, Change, State]] = []

    def before(change: Change) -> None:
        records.append((ChangePhase.PRE, change, snapshot(graph)))

    def after(change: Change) -> None:
        records.append((ChangePhase.POST, change, snapshot(graph)))

    graph.listen(before, phase=ChangePhase.PRE)
    graph.listen(after, phase=ChangePhase.POST)
    mutate(graph)

    assert [phase for phase, _, _ in records] == [ChangePhase.PRE, ChangePhase.POST]
    assert records[0][2] == old_state
    assert records[1][2] == snapshot(graph)
    change = records[0][1]
    assert records[1][1] is change

    expected_nodes: object = old_state[0]
    expected_links: object = old_state[1]
    if "nodes" in change:
        expected_nodes = apply_change(expected_nodes, change["nodes"])
    if "links" in change:
        expected_links = apply_change(expected_links, change["links"])
    assert records[1][2] == (expected_nodes, expected_links)


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda graph: graph.add_node("a", {}), ValueError),
        (lambda graph: graph.add_node("c", cast(dict[str, object], {1: "bad"})), TypeError),
        (lambda graph: graph.remove_node("missing"), KeyError),
        (lambda graph: graph.add_link("missing", "b", "new"), KeyError),
        (lambda graph: graph.add_link("a", "missing", "new"), KeyError),
        (lambda graph: graph.add_link("a", "b", "input"), ValueError),
        (lambda graph: graph.remove_link("missing", "b", "input"), KeyError),
        (lambda graph: graph.remove_link("a", "missing", "input"), KeyError),
        (lambda graph: graph.remove_link("a", "b", "missing"), KeyError),
        (lambda graph: graph.remove_link("b", "b", "input"), KeyError),
        (lambda graph: graph.update_attributes("missing", value=2), KeyError),
        (lambda graph: graph.set_attributes("missing", {}), KeyError),
        (lambda graph: graph.set_attributes("a", cast(dict[str, object], {1: "bad"})), TypeError),
        (lambda graph: graph.unset_attribute("missing", "value"), KeyError),
        (lambda graph: graph.unset_attribute("a", cast(str, 1)), TypeError),
    ],
)
def test_invalid_mutations_emit_neither_phase(
    graph: AttributeGraph,
    mutate: Callable[[AttributeGraph], None],
    error: type[Exception],
) -> None:
    initial = snapshot(graph)
    events: list[Change] = []
    graph.listen(events.append, phase=ChangePhase.PRE)
    graph.listen(events.append, phase=ChangePhase.POST)

    with pytest.raises(error):
        mutate(graph)

    assert events == []
    assert snapshot(graph) == initial


def test_no_op_edits_emit_neither_phase(graph: AttributeGraph) -> None:
    events: list[Change] = []
    graph.listen(events.append, phase=ChangePhase.PRE)
    graph.listen(events.append, phase=ChangePhase.POST)

    graph.update_attributes("a")
    graph.unset_attribute("a", "missing")

    assert events == []


def test_default_subscriptions_and_notifications_use_post(graph: AttributeGraph) -> None:
    pre: list[Change] = []
    post: list[Change] = []
    unsubscribe_pre = graph.listen(pre.append, phase=ChangePhase.PRE)
    unsubscribe_post = graph.listen(post.append)
    manual_change: Change = {}

    graph.notify(manual_change, ChangePhase.PRE)
    assert pre == [manual_change]
    assert post == []
    graph.notify(manual_change)
    assert post == [manual_change]

    unsubscribe_pre()
    graph.update_attributes("a", value=2)
    assert len(pre) == 1
    assert len(post) == 2
    unsubscribe_post()
    graph.update_attributes("a", value=3)
    assert len(post) == 2


def test_pre_subscription_changes_apply_to_post(graph: AttributeGraph) -> None:
    calls: list[str] = []

    def later(change: Change) -> None:
        calls.append("later-post")

    def before(change: Change) -> None:
        calls.append("pre")
        unsubscribe_before()
        unsubscribe_after()
        graph.listen(later)

    def after(change: Change) -> None:
        calls.append("original-post")

    unsubscribe_before = graph.listen(before, phase=ChangePhase.PRE)
    unsubscribe_after = graph.listen(after)

    graph.update_attributes("a", value=2)
    assert calls == ["pre", "later-post"]
    graph.update_attributes("a", value=3)
    assert calls == ["pre", "later-post", "later-post"]


@pytest.mark.parametrize("phase", [ChangePhase.PRE, ChangePhase.POST])
def test_listener_errors_propagate_immediately(
    graph: AttributeGraph, phase: ChangePhase,
) -> None:
    calls: list[str] = []
    failure = ValueError("listener failed")

    def before(change: Change) -> None:
        calls.append("pre")
        assert graph.attributes("a")["value"] == 1
        if phase is ChangePhase.PRE:
            raise failure

    def after(change: Change) -> None:
        calls.append("post")
        assert graph.attributes("a")["value"] == 2
        if phase is ChangePhase.POST:
            raise failure

    def later(change: Change) -> None:
        calls.append("later")

    graph.listen(before, phase=ChangePhase.PRE)
    graph.listen(after)
    graph.listen(later, phase=phase)

    with pytest.raises(ValueError) as raised:
        graph.update_attributes("a", value=2)

    assert raised.value is failure
    if phase is ChangePhase.PRE:
        assert calls == ["pre"]
        assert graph.attributes("a")["value"] == 1
    else:
        assert calls == ["pre", "post"]
        assert graph.attributes("a")["value"] == 2


@pytest.mark.parametrize("replace", [False, True])
def test_input_attributes_are_prepared_before_pre_callbacks(
    graph: AttributeGraph, replace: bool,
) -> None:
    supplied: dict[str, object] = {"planned": True}
    post: list[Change] = []

    def before(change: Change) -> None:
        supplied.clear()
        supplied["unexpected"] = True

    graph.listen(before, phase=ChangePhase.PRE)
    graph.listen(post.append)
    if replace:
        graph.set_attributes("a", supplied)
        assert graph.attributes("a") == {"planned": True}
        change = post[0]["nodes"]["updated"]["a"]
        assert change["kind"] == "value"
        assert change["new"] == {"planned": True}
    else:
        graph.add_node("c", supplied)
        assert graph.attributes("c") == {"planned": True}
        assert post[0]["nodes"]["added"]["c"] == {"planned": True}
