"""Behavioral checks for the v4 backend, including the real thread boundary."""

import asyncio
from concurrent.futures import Future
from dataclasses import asdict
import json
from threading import get_ident

import pytest

from GraphCook.examples.qt_integration import async_eager_qdageditor3 as v4


def session(hybrid: bool = False) -> tuple[v4.GraphSession, v4.ScriptExecutor, v4.ResultStore]:
    executor = v4.HybridExecutor() if hybrid else v4.EagerExecutor()
    store = v4.ResultStore()
    return v4.GraphSession(v4.demo_document(hybrid), executor, store), executor, store


def evaluate(backend: v4.GraphSession, target: str, context: v4.Context | None = None) -> v4.Evaluation:
    return backend.evaluate(v4.Evaluate((target,), backend.snapshot().revision, context))


def test_context_union_preserves_correlated_space_and_time() -> None:
    first = v4.Context(("time", "x"), ((10, 0), (10, 1)))
    second = v4.Context(("time", "x"), ((20, 8), (20, 9)))
    merged = first.merge(second)
    assert merged.points == ((10, 0), (10, 1), (20, 8), (20, 9))
    assert merged == second.merge(first)
    assert merged.merge(first) == merged
    assert merged.shifted("time", -2).points == ((8, 0), (8, 1), (18, 8), (18, 9))
    assert json.loads(json.dumps(asdict(merged)))["axes"] == ["time", "x"]


def test_context_and_covered_value_reject_incompatible_or_missing_coverage() -> None:
    with pytest.raises(ValueError):
        v4.Context(("time", "time"), ((1, 2),))
    with pytest.raises(ValueError):
        v4.Context.frames(1).merge(v4.Context(("x",), ((1,),)))
    value = v4.Samples(("time",), {(1,): 10.0})
    with pytest.raises(KeyError):
        value.select(v4.Context.frames(1, 2))
    assert value.merge(v4.Samples(("time",), {(2,): 20.0})).select(v4.Context.frames(2)).data == {(2,): 20.0}


def test_eager_edit_invalidates_descendants_but_keeps_unaffected_inputs() -> None:
    backend, executor, store = session()
    first = evaluate(backend, "multiply")
    assert store.resolve(first.outputs["multiply"]) == 20.0
    changed = backend.apply(v4.ApplyEdits((v4.SetParameter("multiply", "factor", 4),), 0))
    assert changed.invalidated == ("multiply",)
    assert executor.cache == {"source": 10.0}
    second = evaluate(backend, "multiply")
    assert store.resolve(second.outputs["multiply"]) == 40.0
    assert second.reports[0] == v4.NodeReport("source", "cache_hit")
    # Published values survive both invalidation and subsequent computation.
    assert store.resolve(first.outputs["multiply"]) == 20.0
    backend.handle(v4.ReleaseResults((first.outputs["multiply"],)))
    with pytest.raises(KeyError):
        store.resolve(first.outputs["multiply"])


def test_source_parameter_edit_invalidates_the_whole_dependency_chain() -> None:
    backend, executor, store = session()
    evaluate(backend, "multiply")
    changed = backend.apply(v4.ApplyEdits((v4.SetParameter("source", "value", 3),), 0))
    assert set(changed.invalidated) == {"source", "multiply"}
    assert executor.cache == {}
    assert store.resolve(evaluate(backend, "multiply").outputs["multiply"]) == 6


def test_failed_edit_batch_is_atomic_and_does_not_evict_cache() -> None:
    backend, executor, _ = session()
    evaluate(backend, "multiply")
    before = backend.snapshot()
    cached = dict(executor.cache)
    with pytest.raises(ValueError, match="cycle"):
        backend.apply(v4.ApplyEdits((
            v4.SetParameter("source", "value", 99),
            v4.Connect(v4.Connection("multiply", "source", "value")),
        ), 0))
    assert backend.snapshot() == before
    assert executor.cache == cached


def test_revision_conflict_rejects_both_edits_and_evaluations() -> None:
    backend, _, _ = session()
    backend.apply(v4.ApplyEdits((v4.SetParameter("source", "value", 4),), 0))
    with pytest.raises(ValueError, match="Revision conflict"):
        backend.apply(v4.ApplyEdits((v4.RemoveNode("source"),), 0))
    with pytest.raises(ValueError, match="Revision conflict"):
        backend.evaluate(v4.Evaluate(("source",), 0))
    assert "source" in backend.snapshot().document.nodes


def test_deleting_a_source_preserves_old_dependencies_for_invalidation() -> None:
    backend, executor, _ = session()
    evaluate(backend, "multiply")
    changed = backend.apply(v4.ApplyEdits((v4.RemoveNode("source"),), 0))
    assert set(changed.invalidated) == {"source", "multiply"}
    assert changed.document.links == ()
    assert executor.cache == {}
    assert evaluate(backend, "multiply").error is not None


def test_connection_replacement_is_one_atomic_edit() -> None:
    backend, _, store = session()
    changed = backend.apply(v4.ApplyEdits((
        v4.AddNode("other", "source"),
        v4.SetParameter("other", "value", 7),
        v4.Disconnect(v4.Connection("source", "multiply", "image")),
        v4.Connect(v4.Connection("other", "multiply", "image")),
    ), 0))
    assert changed.revision == 1
    assert store.resolve(evaluate(backend, "multiply").outputs["multiply"]) == 14


def test_script_globals_and_helpers_invalidate_cached_operators() -> None:
    backend, executor, store = session()
    evaluate(backend, "multiply")
    script = "GAIN = 3\ndef source(value: float = 10.0): return value * GAIN\ndef multiply(image, factor=2): return image * factor"
    first = backend.apply(v4.ApplyEdits((v4.SetScript(script),), 0))
    assert executor.cache == {}
    assert store.resolve(evaluate(backend, "multiply").outputs["multiply"]) == 60
    backend.apply(v4.ApplyEdits((v4.SetScript(script.replace("GAIN = 3", "GAIN = 4")),), first.revision))
    assert store.resolve(evaluate(backend, "multiply").outputs["multiply"]) == 80


def test_script_errors_are_editable_document_state_and_can_recover() -> None:
    backend, executor, store = session()
    evaluate(backend, "multiply")
    broken = backend.apply(v4.ApplyEdits((v4.SetScript("def broken(:"),), 0))
    assert broken.script_error is not None
    assert broken.operators == ()
    assert executor.cache == {}
    assert evaluate(backend, "multiply").outputs == {}
    repaired = backend.apply(v4.ApplyEdits((v4.SetScript(v4.EAGER_SCRIPT),), 1))
    assert repaired.script_error is None
    assert store.resolve(evaluate(backend, "multiply").outputs["multiply"]) == 20


def test_snapshots_and_commands_do_not_share_mutable_configuration() -> None:
    backend, _, _ = session()
    snapshot = backend.snapshot()
    snapshot.document.nodes["source"]["kwargs"]["value"] = 999
    assert backend.snapshot().document.nodes["source"]["kwargs"] == {}
    values = [1, 2]
    backend.apply(v4.ApplyEdits((v4.SetParameter("source", "value", values),), 0))
    values.append(3)
    assert backend.snapshot().document.nodes["source"]["kwargs"]["value"] == [1, 2]


def test_nonserializable_parameters_are_rejected_before_commit() -> None:
    backend, _, _ = session()
    with pytest.raises(TypeError):
        backend.apply(v4.ApplyEdits((v4.SetParameter("source", "value", object()),), 0))
    assert backend.snapshot().revision == 0


def test_empty_targets_do_not_compute_and_unknown_targets_fail() -> None:
    backend, executor, _ = session()
    assert backend.evaluate(v4.Evaluate((), 0)).outputs == {}
    assert executor.cache == {}
    with pytest.raises(KeyError):
        evaluate(backend, "missing")
    with pytest.raises(ValueError, match="does not accept"):
        evaluate(backend, "source", v4.Context.frames(1))


def test_hybrid_temporal_mapping_and_cache_coverage() -> None:
    backend, executor, store = session(True)
    first = evaluate(backend, "echo", v4.Context.frames(10))
    assert first.error is None
    assert store.resolve(first.outputs["echo"]).data == {(10,): 7.0}
    assert executor.cache["source"].data == {(6,): 6.0, (7,): 7.0, (8,): 8.0}
    second = evaluate(backend, "echo", v4.Context.frames(10))
    assert second.reports == (v4.NodeReport("echo", "cache_hit"),)
    third = evaluate(backend, "echo", v4.Context.frames(11))
    assert store.resolve(third.outputs["echo"]).data == {(11,): 8.0}
    assert set(executor.cache["echo"].data) == {(10,), (11,)}
    assert set(executor.cache["source"].data) == {(6,), (7,), (8,), (9,)}
    changed = backend.apply(v4.ApplyEdits((v4.SetParameter("source", "gain", 2.0),), 0))
    assert set(changed.invalidated) == {"source", "offset", "echo"}
    assert executor.cache == {}
    assert store.resolve(evaluate(backend, "echo", v4.Context.frames(10)).outputs["echo"]).data == {(10,): 14.0}


def test_hybrid_requests_preserve_spatial_and_temporal_relationships() -> None:
    backend, executor, store = session(True)
    context = v4.Context(("time", "x"), ((10, 0), (20, 5)))
    result = evaluate(backend, "echo", context)
    assert store.resolve(result.outputs["echo"]).data == {(10, 0): 7.0, (20, 5): 17.0}
    assert set(executor.cache["source"].data) == {
        (6, 0), (7, 0), (8, 0), (16, 5), (17, 5), (18, 5),
    }


def test_hybrid_plans_all_targets_before_computing_shared_sources() -> None:
    backend, executor, store = session(True)
    backend.apply(v4.ApplyEdits((
        v4.AddNode("other", "time_offset"),
        v4.SetParameter("other", "offset", 5),
        v4.Connect(v4.Connection("source", "other", "image")),
    ), 0))
    result = backend.evaluate(v4.Evaluate(("offset", "other"), 1, v4.Context.frames(10)))
    assert store.resolve(result.outputs["offset"]).data == {(10,): 8.0}
    assert store.resolve(result.outputs["other"]).data == {(10,): 5.0}
    assert executor.cache["source"].data == {(5,): 5.0, (8,): 8.0}
    assert sum(report == v4.NodeReport("source", "succeeded") for report in result.reports) == 1


def test_hybrid_can_discover_demands_during_compute() -> None:
    backend, _, store = session(True)
    script = v4.HYBRID_SCRIPT.replace('return {"image": ctx.shifted("time", -offset)}', 'return {}')
    backend.apply(v4.ApplyEdits((v4.SetScript(script),), 0))
    result = evaluate(backend, "offset", v4.Context.frames(10))
    assert result.error is None
    assert store.resolve(result.outputs["offset"]).data == {(10,): 8.0}


def test_hybrid_operator_must_produce_requested_coverage() -> None:
    backend, executor, _ = session(True)
    script = v4.HYBRID_SCRIPT.replace('return Samples(ctx.axes, {p: p[time_axis] * gain for p in ctx.points})',
                                     'return Samples(ctx.axes, {})')
    backend.apply(v4.ApplyEdits((v4.SetScript(script),), 0))
    result = evaluate(backend, "echo", v4.Context.frames(10))
    assert result.error is not None
    assert "source" not in executor.cache
    assert any(report.node == "source" and report.state == "failed" for report in result.reports)


def test_control_replies_contain_serializable_metadata_and_refs_only() -> None:
    backend, _, store = session(True)
    json.dumps(asdict(backend.snapshot()), allow_nan=False)
    result = evaluate(backend, "echo", v4.Context.frames(10))
    payload = json.loads(json.dumps(asdict(result)))
    assert set(payload["outputs"]["echo"]) == {"session", "number"}
    assert isinstance(store.resolve(result.outputs["echo"]), v4.Samples)


def test_thread_transport_owns_execution_and_survives_rejected_requests() -> None:
    document = v4.Document("from threading import get_ident\ndef thread_id(): return get_ident()", {
        "thread": v4.NodeConfig(__operator__="thread_id", kwargs={}),
    })
    transport = v4.ThreadTransport(document)
    try:
        bad = transport.submit(v4.Evaluate(("missing",), 0)).result(timeout=3)
        assert bad.error is not None
        good = transport.submit(v4.Evaluate(("thread",), 0)).result(timeout=3)
        assert good.request_id > bad.request_id
        assert isinstance(good.payload, v4.Evaluation)
        assert transport.results.resolve(good.payload.outputs["thread"]) != get_ident()
        transport.submit(v4.ReleaseResults(tuple(good.payload.outputs.values()))).result(timeout=3)
        with pytest.raises(KeyError):
            transport.results.resolve(good.payload.outputs["thread"])
    finally:
        transport.close()
        transport.close()
    with pytest.raises(RuntimeError, match="closed"):
        transport.submit(v4.GetSnapshot())


def test_async_client_and_document_roundtrip() -> None:
    async def scenario() -> None:
        original = v4.demo_document(True)
        restored = v4.Document.from_dict(json.loads(json.dumps(original.to_dict())))
        assert restored == original
        transport = v4.ThreadTransport(restored, "hybrid")
        client = v4.GraphClient(transport)
        try:
            changed = await client.request(v4.ApplyEdits((v4.SetParameter("offset", "offset", 4),), 0))
            assert isinstance(changed, v4.Snapshot)
            result = await client.request(v4.Evaluate(("echo",), changed.revision, v4.Context.frames(10)))
            assert isinstance(result, v4.Evaluation)
            assert transport.results.resolve(result.outputs["echo"]).data == {(10,): 5.0}
        finally:
            transport.close()
    asyncio.run(scenario())


def test_cancelled_client_releases_the_eventual_result() -> None:
    class DelayedTransport:
        def __init__(self) -> None:
            self.future: Future[v4.Reply] = Future()
            self.commands: list[v4.Command] = []

        def submit(self, command: v4.Command) -> Future[v4.Reply]:
            self.commands.append(command)
            return self.future

    async def scenario() -> None:
        transport = DelayedTransport()
        client = v4.GraphClient(transport)
        task = asyncio.create_task(client.request(v4.Evaluate(("a",), 0)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        reference = v4.ResultRef("session", 1)
        transport.future.set_result(v4.Reply(1, v4.Evaluation(0, {"a": reference}, ())))
        assert transport.commands[-1] == v4.ReleaseResults((reference,))
    asyncio.run(scenario())
