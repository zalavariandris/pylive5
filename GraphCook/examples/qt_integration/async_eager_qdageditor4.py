"""A graph session hosted on a worker thread, with two execution strategies.

Read in order: regions -> operators -> executors -> messages -> session -> transport
-> Qt adapter. The backend has no Qt dependencies. The GUI reuses v3's display
models, but edits reach the authoritative backend before changing those models.

The context demo uses finite, discrete regions, not a production image buffer:
each point is a coordinate along named axes, e.g. (time, x, y). Unions preserve
disjoint regions exactly. Larger/continuous regions can implement the same
merge/select idea without enumerating pixels.

Run with --hybrid for the time-offset/time-echo demo (or --headless for a console
example). Commands contain data, never callbacks. The thread transport is the
only transport implemented here; remote codecs and GPU presentation are separate
future adapters. Published values are read-only by convention.
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
import inspect
from itertools import product
import json
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, Mapping, Protocol, Self, TypedDict
from uuid import uuid4

# Allow this workspace example to be launched directly, without installing every
# sibling project. Importing the module does not change the caller's search path.
if __name__ == "__main__":
    import sys

    workspace = Path(__file__).resolve().parents[3]
    for package in ("GraphCook", "QDAGEditor5", "myqtx", "myutils", "QtScriptEditorAdvanced"):
        sys.path.insert(0, str(workspace / package / "src"))

from graphcook.core.graph import Graph, descendants, topological_sort

if TYPE_CHECKING:
    from qtpy.QtCore import QSettings
    from qtpy.QtWidgets import QWidget


# Regions and covered values ---------------------------------------------------

@dataclass(frozen=True)
class Context:
    """An exact, finite region of interest in named, discrete dimensions."""

    axes: tuple[str, ...]
    points: tuple[tuple[int, ...], ...]

    def __post_init__(self) -> None:
        if not self.axes or not all(isinstance(axis, str) for axis in self.axes) or len(set(self.axes)) != len(self.axes):
            raise ValueError("Axes must be nonempty and unique")
        if any(len(point) != len(self.axes) for point in self.points):
            raise ValueError("Each point must have one coordinate per axis")
        if any(not isinstance(value, int) for point in self.points for value in point):
            raise ValueError("This discrete context requires integer coordinates")
        object.__setattr__(self, "axes", tuple(self.axes))
        object.__setattr__(self, "points", tuple(sorted({tuple(point) for point in self.points})))

    @classmethod
    def frames(cls, *frames: int) -> Context:
        return cls(("time",), tuple((frame,) for frame in frames))

    @classmethod
    def from_ranges(cls, **ranges: range) -> Context:
        return cls(tuple(ranges), tuple(product(*ranges.values())))

    def merge(self, other: Context) -> Context:
        if self.axes != other.axes:
            raise ValueError("Cannot merge regions with different axes")
        return Context(self.axes, self.points + other.points)

    def shifted(self, axis: str, offset: int) -> Context:
        index = self.axes.index(axis)
        return Context(self.axes, tuple(
            tuple(value + offset if i == index else value for i, value in enumerate(point))
            for point in self.points
        ))


class ContextualValue(Protocol):
    def select(self, context: Context) -> Self:
        """Return the requested coverage; raise KeyError if any of it is missing."""
        ...

    def merge(self, other: Self) -> Self: ...


@dataclass(frozen=True)
class Samples:
    """Small numeric example of a value with coverage. Treat data as read-only."""

    axes: tuple[str, ...]
    data: dict[tuple[int, ...], float]

    def select(self, context: Context) -> Samples:
        if context.axes != self.axes:
            raise KeyError("Different axes")
        return Samples(self.axes, {point: self.data[point] for point in context.points})

    def merge(self, other: Samples) -> Samples:
        if self.axes != other.axes:
            raise ValueError("Cannot merge values with different axes")
        return Samples(self.axes, {**self.data, **other.data})


type GetInput = Callable[[str, Context], ContextualValue]


@dataclass(frozen=True)
class ContextOperator:
    """Declared image/data inputs are separate from ordinary scalar parameters.

    request(ctx, **parameters) returns one region per connected input.
    compute(ctx, get, **parameters) returns a ContextualValue covering ctx.
    Both functions must be deterministic for a fixed document and context.
    """

    inputs: tuple[str, ...]
    request: Callable[..., Mapping[str, Context]]
    compute: Callable[..., ContextualValue]


# Configuration and public metadata -------------------------------------------

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]


class NodeConfig(TypedDict):
    __operator__: str
    kwargs: dict[str, Json]


@dataclass(frozen=True)
class Connection:
    source: str
    target: str
    inlet: str


@dataclass(frozen=True)
class Document:
    script: str = ""
    nodes: dict[str, NodeConfig] = field(default_factory=dict)
    links: tuple[Connection, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "script": self.script,
            "graph": {
                "nodes": deepcopy(self.nodes),
                "links": [vars(link) for link in self.links],
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Document:
        graph = data["graph"]
        return cls(data["script"], deepcopy(graph["nodes"]), tuple(
            Connection(**link) for link in graph["links"]
        ))


type ConfigGraph = Graph[str, NodeConfig]


def make_graph(document: Document) -> ConfigGraph:
    """Validate configuration before committing a transaction."""
    if not isinstance(document.script, str):
        raise ValueError("Script must be a string")
    # Configuration crosses the control channel; arbitrary objects belong in
    # computed results, never parameter values.
    json.dumps(document.to_dict(), allow_nan=False)
    graph = Graph[str, NodeConfig]()
    for node, config in document.nodes.items():
        if not isinstance(node, str) or not isinstance(config["__operator__"], str):
            raise ValueError("Node IDs and operator names must be strings")
        if not isinstance(config["kwargs"], dict) or not all(
            isinstance(key, str) for key in config["kwargs"]
        ):
            raise ValueError("Parameters must be a dictionary with string keys")
        graph.add_node(node, deepcopy(config))
    for link in document.links:
        if not isinstance(link.inlet, str):
            raise ValueError("Inlet names must be strings")
        graph.add_link(link.source, link.target, link.inlet)
    topological_sort(graph)  # Reject cycles atomically, before publishing edits.
    return graph


@dataclass(frozen=True)
class InletInfo:
    name: str
    type_name: str = "Any"
    has_default: bool = False
    default: Json = None


@dataclass(frozen=True)
class OperatorInfo:
    name: str
    inlets: tuple[InletInfo, ...]


def describe_operator(name: str, function: Callable[..., Any], *, skip: int = 0) -> OperatorInfo:
    inlets: list[InletInfo] = []
    for parameter in tuple(inspect.signature(function).parameters.values())[skip:]:
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD, parameter.POSITIONAL_ONLY):
            raise TypeError(f"{name}: parameters must be named (no *args or **kwargs)")
        has_default = parameter.default is not parameter.empty
        default = parameter.default if has_default else None
        if has_default:
            # Unsupported defaults may still execute, but are not sent as objects
            # to a client. The inspector simply has no editable default for them.
            try:
                default = json.loads(json.dumps(default, allow_nan=False))
            except (TypeError, ValueError):
                has_default, default = False, None
        annotation = parameter.annotation
        type_name = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "Any")
        inlets.append(InletInfo(parameter.name, type_name, has_default, default))
    return OperatorInfo(name, tuple(inlets))


# Execution strategies ---------------------------------------------------------

@dataclass(frozen=True)
class NodeReport:
    node: str
    state: Literal["succeeded", "failed", "cache_hit"]
    error: str | None = None


@dataclass
class Execution:
    """Internal values. GraphSession replaces them with references for clients."""

    outputs: dict[str, Any] = field(default_factory=dict)
    reports: list[NodeReport] = field(default_factory=list)
    error: str | None = None


class ExecutionStrategy(Protocol):
    def load_script(self, source: str) -> tuple[OperatorInfo, ...]: ...
    def delete_cache(self, nodes: Iterable[str]) -> None: ...
    def evaluate(self, graph: ConfigGraph, targets: tuple[str, ...], context: Context | None) -> Execution: ...


def error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


class ScriptExecutor:
    """Shared loading only; traversal and cache interpretation stay in subclasses."""

    def __init__(self) -> None:
        self.operators: dict[str, Any] = {}
        self.cache: dict[str, Any] = {}

    def load_script(self, source: str) -> tuple[OperatorInfo, ...]:
        # A script is one module: changes to globals/helpers can affect every
        # operator. The session conservatively invalidates all nodes on reload.
        self.operators = {}
        namespace: dict[str, Any] = {
            "__name__": "graph_script", "Context": Context,
            "Samples": Samples, "ContextOperator": ContextOperator, "GetInput": GetInput,
        }
        exec(compile(source, "<graph script>", "exec"), namespace)
        exports = namespace.get("operators")
        if exports is None:
            exports = {
                name: value for name, value in namespace.items()
                if not name.startswith("_") and inspect.isfunction(value)
                and value.__globals__ is namespace
            }
        if not isinstance(exports, dict) or not all(isinstance(name, str) for name in exports):
            raise TypeError("operators must be a dictionary with string names")
        infos = tuple(self.describe(name, operator) for name, operator in exports.items())
        self.operators = dict(exports)
        return infos

    def describe(self, name: str, operator: Any) -> OperatorInfo:
        raise NotImplementedError

    def delete_cache(self, nodes: Iterable[str]) -> None:
        for node in nodes:
            self.cache.pop(node, None)


class EagerExecutor(ScriptExecutor):
    def describe(self, name: str, operator: Any) -> OperatorInfo:
        if not callable(operator):
            raise TypeError(f"{name} must be callable")
        return describe_operator(name, operator)

    def evaluate(self, graph: ConfigGraph, targets: tuple[str, ...], context: Context | None) -> Execution:
        if context is not None:
            raise ValueError("Eager execution does not accept a context")
        result = Execution()
        if not targets:
            return result
        for node in topological_sort(graph, *targets):
            if node in self.cache:
                result.reports.append(NodeReport(node, "cache_hit"))
                continue
            try:
                config = graph.attributes(node)
                parameters = deepcopy(config["kwargs"])
                for link in graph.in_links(node):
                    parameters[link.inlet] = self.cache[link.source]
                self.cache[node] = self.operators[config["__operator__"]](**parameters)
                result.reports.append(NodeReport(node, "succeeded"))
            except Exception as exc:
                result.error = error_text(exc)
                result.reports.append(NodeReport(node, "failed", result.error))
                return result
        result.outputs = {node: self.cache[node] for node in targets}
        return result


class HybridJob:
    """One evaluation: upstream demand planning, followed by cached pulls.

    As in the older hybrid_engine, cache entries are covered values, not one
    entry per exact context. A partial miss conservatively recomputes the whole
    planned region, then merges it with previously available coverage.
    """

    def __init__(self, graph: ConfigGraph, operators: Mapping[str, ContextOperator],
                 cached: Mapping[str, ContextualValue]) -> None:
        self.graph = graph
        self.operators = operators
        self.cached = dict(cached)
        self.demands: dict[str, Context] = {}
        self.completed: dict[str, ContextualValue] = {}
        self.planning: set[str] = set()
        self.computing: set[str] = set()
        self.result = Execution()

    def _operator(self, node: str) -> ContextOperator:
        return self.operators[self.graph.attributes(node)["__operator__"]]

    def _inputs(self, node: str) -> dict[str, str]:
        return {link.inlet: link.source for link in self.graph.in_links(node)}

    def plan(self, node: str, context: Context) -> None:
        if node in self.planning:
            raise ValueError(f"Dependency cycle at {node}")
        previous = self.demands.get(node)
        combined = context if previous is None else previous.merge(context)
        if combined == previous:
            return
        self.demands[node] = combined
        self.planning.add(node)
        try:
            operator = self._operator(node)
            inputs = self._inputs(node)
            demands = operator.request(combined, **deepcopy(self.graph.attributes(node)["kwargs"]))
            for inlet, region in demands.items():
                if inlet not in operator.inputs:
                    raise ValueError(f"{node}: undeclared input {inlet!r}")
                self.plan(inputs[inlet], region)
        except Exception as exc:
            self.result.reports.append(NodeReport(node, "failed", error_text(exc)))
            raise
        finally:
            self.planning.remove(node)

    def pull(self, node: str, context: Context) -> ContextualValue:
        existing = self.completed.get(node, self.cached.get(node))
        if existing is not None:
            try:
                selected = existing.select(context)
            except KeyError:
                pass
            else:
                self.result.reports.append(NodeReport(node, "cache_hit"))
                return selected

        self.plan(node, context)  # Also supports demands discovered by compute().
        if node in self.computing:
            raise ValueError(f"Dependency cycle at {node}")
        self.computing.add(node)
        try:
            operator = self._operator(node)
            inputs = self._inputs(node)

            def get(inlet: str, region: Context) -> ContextualValue:
                if inlet not in operator.inputs:
                    raise ValueError(f"{node}: undeclared input {inlet!r}")
                return self.pull(inputs[inlet], region)

            fresh = operator.compute(self.demands[node], get, **deepcopy(self.graph.attributes(node)["kwargs"]))
            # Check fresh coverage before merging: an old entry must not hide a
            # broken operator that failed to produce its declared output region.
            fresh.select(self.demands[node])
            combined = fresh if existing is None else existing.merge(fresh)
            selected = combined.select(context)
            self.completed[node] = combined
            self.result.reports.append(NodeReport(node, "succeeded"))
            return selected
        except Exception as exc:
            self.result.reports.append(NodeReport(node, "failed", error_text(exc)))
            raise
        finally:
            self.computing.remove(node)

    def run(self, targets: tuple[str, ...], context: Context) -> Execution:
        try:
            for node in targets:
                self.plan(node, context)
            for node in targets:
                self.result.outputs[node] = self.pull(node, context)
        except Exception as exc:
            self.result.error = error_text(exc)
        return self.result


class HybridExecutor(ScriptExecutor):
    def describe(self, name: str, operator: Any) -> OperatorInfo:
        if not isinstance(operator, ContextOperator):
            raise TypeError(f"{name} must be a ContextOperator; export an operators dictionary")
        parameters = describe_operator(name, operator.compute, skip=2)
        names = (*operator.inputs, *(inlet.name for inlet in parameters.inlets))
        if len(set(names)) != len(names):
            raise ValueError(f"{name}: inputs and parameters must have unique names")
        return OperatorInfo(name, tuple(InletInfo(inlet) for inlet in operator.inputs) + parameters.inlets)

    def evaluate(self, graph: ConfigGraph, targets: tuple[str, ...], context: Context | None) -> Execution:
        if context is None:
            raise ValueError("Hybrid execution requires a context")
        job = HybridJob(graph, self.operators, self.cache)
        result = job.run(targets, context)
        # The session processes commands serially. No configuration edits can
        # occur during this job, so completed values are safe to commit here.
        self.cache.update(job.completed)
        return result


# Control messages: data only --------------------------------------------------

@dataclass(frozen=True)
class AddNode:
    node: str
    operator: str


@dataclass(frozen=True)
class RemoveNode:
    node: str


@dataclass(frozen=True)
class SetParameter:
    node: str
    inlet: str
    value: Json


@dataclass(frozen=True)
class UnsetParameter:
    node: str
    inlet: str


@dataclass(frozen=True)
class Connect:
    link: Connection


@dataclass(frozen=True)
class Disconnect:
    link: Connection


@dataclass(frozen=True)
class SetScript:
    source: str


type Edit = AddNode | RemoveNode | SetParameter | UnsetParameter | Connect | Disconnect | SetScript


@dataclass(frozen=True)
class ApplyEdits:
    edits: tuple[Edit, ...]
    expected_revision: int


@dataclass(frozen=True)
class GetSnapshot:
    pass


@dataclass(frozen=True)
class Evaluate:
    targets: tuple[str, ...]
    revision: int
    context: Context | None = None


@dataclass(frozen=True)
class ResultRef:
    session: str
    number: int


@dataclass(frozen=True)
class ReleaseResults:
    references: tuple[ResultRef, ...]


type Command = GetSnapshot | ApplyEdits | Evaluate | ReleaseResults


@dataclass(frozen=True)
class Snapshot:
    revision: int
    document: Document
    operators: tuple[OperatorInfo, ...]
    invalidated: tuple[str, ...] = ()
    script_error: str | None = None


@dataclass(frozen=True)
class Evaluation:
    revision: int
    outputs: dict[str, ResultRef]
    reports: tuple[NodeReport, ...]
    error: str | None = None


@dataclass(frozen=True)
class Reply:
    request_id: int
    payload: Snapshot | Evaluation | None = None
    error: str | None = None


# Result data is deliberately outside the control channel ----------------------

class ResultProvider(Protocol):
    def resolve(self, reference: ResultRef) -> Any: ...


class ResultStore:
    """A strong reference pins an output until its client explicitly releases it.

    Cache eviction never removes published results. resolve() returns a borrowed,
    read-only object; the caller must keep its reference until presentation ends.
    This lock protects the registry, not access to a GPU resource itself.
    """

    def __init__(self) -> None:
        self._session = uuid4().hex
        self._next = 0
        self._values: dict[ResultRef, Any] = {}
        self._lock = Lock()

    def publish(self, value: Any) -> ResultRef:
        with self._lock:
            self._next += 1
            reference = ResultRef(self._session, self._next)
            self._values[reference] = value
            return reference

    def resolve(self, reference: ResultRef) -> Any:
        with self._lock:
            return self._values[reference]

    def release(self, references: Iterable[ResultRef]) -> None:
        with self._lock:
            for reference in references:
                self._values.pop(reference, None)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


# Authoritative backend session -----------------------------------------------

class GraphSession:
    """Single owner of configuration. All methods run on its hosting thread.

    The session never interprets contexts or cache keys. Script loading belongs
    to the executor; dependency invalidation belongs here. Script errors are
    document diagnostics, so unfinished scripts can still be edited and saved.
    """

    def __init__(self, document: Document, executor: ExecutionStrategy, results: ResultStore) -> None:
        self._document = deepcopy(document)
        self._graph = make_graph(self._document)
        self._executor = executor
        self._results = results
        self._revision = 0
        self._operators: tuple[OperatorInfo, ...] = ()
        self._script_error: str | None = None
        self._load_script()

    def _load_script(self) -> None:
        try:
            self._operators = self._executor.load_script(self._document.script)
            self._script_error = None
        except Exception as exc:
            self._operators = ()
            self._script_error = error_text(exc)

    def snapshot(self, invalidated: Iterable[str] = ()) -> Snapshot:
        return Snapshot(self._revision, deepcopy(self._document), deepcopy(self._operators),
                        tuple(sorted(invalidated)), self._script_error)

    def _check_revision(self, revision: int) -> None:
        if revision != self._revision:
            raise ValueError(f"Revision conflict: expected {revision}, current {self._revision}")

    def apply(self, command: ApplyEdits) -> Snapshot:
        self._check_revision(command.expected_revision)
        # Work on a private candidate. Failed batches leave the live graph alone.
        graph = make_graph(self._document)
        script = self._document.script
        changed: set[str] = set()
        for edit in command.edits:
            match edit:
                case AddNode(node, operator):
                    graph.add_node(node, NodeConfig(__operator__=operator, kwargs={}))
                    changed.add(node)
                case RemoveNode(node):
                    # Preserve the old dependency path before removing its edges.
                    changed.update((node, *descendants(graph, node)))
                    graph.remove_node(node)
                case SetParameter(node, inlet, value):
                    config = graph.attributes(node)
                    config["kwargs"][inlet] = deepcopy(value)
                    changed.add(node)
                case UnsetParameter(node, inlet):
                    graph.attributes(node)["kwargs"].pop(inlet, None)
                    changed.add(node)
                case Connect(link):
                    graph.add_link(link.source, link.target, link.inlet)
                    changed.add(link.target)
                case Disconnect(link):
                    graph.remove_link(link.source, link.target, link.inlet)
                    changed.add(link.target)
                case SetScript(source):
                    script = source
                case _:
                    raise TypeError(f"Unknown edit: {type(edit).__name__}")
        candidate = Document(script, {node: graph.attributes(node) for node in graph.nodes()}, tuple(
            Connection(*link) for link in graph.links()
        ))
        graph = make_graph(candidate)
        if candidate == self._document:
            return self.snapshot()
        script_changed = script != self._document.script
        dirty = set(changed)
        # Include dependencies in both versions, including removed connections.
        for version in (self._graph, graph):
            for node in changed.intersection(version.nodes()):
                dirty.update(descendants(version, node))
        if script_changed:
            dirty.update(self._graph.nodes())
            dirty.update(graph.nodes())
        self._executor.delete_cache(dirty)
        self._document, self._graph = candidate, graph
        self._revision += 1
        if script_changed:
            self._load_script()
        return self.snapshot(dirty)

    def evaluate(self, command: Evaluate) -> Evaluation:
        self._check_revision(command.revision)
        for target in command.targets:
            if target not in self._graph.nodes():
                raise KeyError(f"Unknown target {target!r}")
        if self._script_error is not None:
            return Evaluation(self._revision, {}, (), self._script_error)
        execution = self._executor.evaluate(self._graph, command.targets, command.context)
        outputs = {node: self._results.publish(value) for node, value in execution.outputs.items()}
        return Evaluation(self._revision, outputs, tuple(execution.reports), execution.error)

    def handle(self, command: Command) -> Snapshot | Evaluation | None:
        match command:
            case GetSnapshot():
                return self.snapshot()
            case ApplyEdits():
                return self.apply(command)
            case Evaluate():
                return self.evaluate(command)
            case ReleaseResults(references):
                self._results.release(references)
                return None
        raise TypeError(f"Unknown command: {type(command).__name__}")


# Default transport: one thread, one session, FIFO messages ---------------------

@dataclass
class Envelope:
    request_id: int
    command: Command
    future: Future[Reply]


class ThreadTransport:
    """Only this adapter knows about queues, threads and local result objects.

    Calls run serially, including evaluations. A future remote adapter can expose
    the same request/reply contract. Cancellation of a caller does not cancel an
    executing operator; its orphaned result references are released instead.
    """

    def __init__(self, document: Document, strategy: Literal["eager", "hybrid"] = "eager") -> None:
        if strategy not in ("eager", "hybrid"):
            raise ValueError(f"Unknown strategy {strategy!r}")
        self.results = ResultStore()
        self._queue: Queue[Envelope | None] = Queue()
        self._next = 0
        self._closed = False
        self._lock = Lock()
        self._thread = Thread(target=self._serve, args=(deepcopy(document), strategy),
                              name="GraphSession", daemon=True)
        self._thread.start()

    def _serve(self, document: Document, strategy: str) -> None:
        try:
            executor = EagerExecutor() if strategy == "eager" else HybridExecutor()
            session = GraphSession(document, executor, self.results)
            startup_error = None
        except Exception as exc:
            startup_error = error_text(exc)
        while (envelope := self._queue.get()) is not None:
            # Mark it running so cancelling an awaiting coroutine cannot race
            # set_result(). The client arranges cleanup of abandoned replies.
            if not envelope.future.set_running_or_notify_cancel():
                continue
            try:
                if startup_error:
                    raise RuntimeError(startup_error)
                payload = session.handle(envelope.command)
                reply = Reply(envelope.request_id, payload)
            except Exception as exc:
                reply = Reply(envelope.request_id, error=error_text(exc))
            envelope.future.set_result(reply)
        self.results.clear()

    def submit(self, command: Command) -> Future[Reply]:
        with self._lock:
            if self._closed:
                raise RuntimeError("Transport is closed")
            self._next += 1
            future: Future[Reply] = Future()
            self._queue.put(Envelope(self._next, deepcopy(command), future))
            return future

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(None)
        self._thread.join()


class Transport(Protocol):
    def submit(self, command: Command) -> Future[Reply]: ...


class GraphClient:
    """Awaitable control interface. Result resolution remains a separate service."""

    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    async def request(self, command: Command) -> Snapshot | Evaluation | None:
        future = self.transport.submit(command)
        try:
            reply = await asyncio.shield(asyncio.wrap_future(future))
        except asyncio.CancelledError:
            def release_abandoned(done: Future[Reply]) -> None:
                reply = done.result()
                if isinstance(reply.payload, Evaluation):
                    try:
                        self.transport.submit(ReleaseResults(tuple(reply.payload.outputs.values())))
                    except RuntimeError:
                        # A closed session releases all its published results.
                        pass
            future.add_done_callback(release_abandoned)
            raise
        if reply.error:
            raise RuntimeError(reply.error)
        return reply.payload


# Small scripts which make temporal requests visible ---------------------------

EAGER_SCRIPT = '''def source(value: float = 10.0) -> float:
    return value

def multiply(image: float, factor: float = 2.0) -> float:
    return image * factor
'''

HYBRID_SCRIPT = '''# Context, Samples and ContextOperator are supplied by the executor.
# Every context is a region in named dimensions; here the viewer requests time.

def source_request(ctx: Context, gain: float = 1.0) -> dict[str, Context]:
    return {}

def source_compute(ctx: Context, get: GetInput, gain: float = 1.0) -> Samples:
    time_axis = ctx.axes.index("time")
    return Samples(ctx.axes, {p: p[time_axis] * gain for p in ctx.points})

def offset_request(ctx: Context, offset: int = 2) -> dict[str, Context]:
    return {"image": ctx.shifted("time", -offset)}

def offset_compute(ctx: Context, get: GetInput, offset: int = 2) -> Samples:
    upstream = get("image", ctx.shifted("time", -offset))
    axis = ctx.axes.index("time")
    return Samples(ctx.axes, {
        p: upstream.data[tuple(v - offset if i == axis else v for i, v in enumerate(p))]
        for p in ctx.points
    })

def echo_request(ctx: Context, count: int = 3) -> dict[str, Context]:
    if count < 1:
        raise ValueError("count must be positive")
    needed = ctx
    for step in range(1, count):
        needed = needed.merge(ctx.shifted("time", -step))
    return {"image": needed}

def echo_compute(ctx: Context, get: GetInput, count: int = 3) -> Samples:
    upstream = get("image", echo_request(ctx, count)["image"])
    axis = ctx.axes.index("time")
    return Samples(ctx.axes, {
        p: sum(upstream.data[tuple(v - step if i == axis else v for i, v in enumerate(p))]
               for step in range(count)) / count
        for p in ctx.points
    })

operators = {
    "source": ContextOperator((), source_request, source_compute),
    "time_offset": ContextOperator(("image",), offset_request, offset_compute),
    "time_echo": ContextOperator(("image",), echo_request, echo_compute),
}
'''


def demo_document(hybrid: bool = False) -> Document:
    if hybrid:
        return Document(HYBRID_SCRIPT, {
            "source": NodeConfig(__operator__="source", kwargs={}),
            "offset": NodeConfig(__operator__="time_offset", kwargs={}),
            "echo": NodeConfig(__operator__="time_echo", kwargs={}),
        }, (Connection("source", "offset", "image"), Connection("offset", "echo", "image")))
    return Document(EAGER_SCRIPT, {
        "source": NodeConfig(__operator__="source", kwargs={}),
        "multiply": NodeConfig(__operator__="multiply", kwargs={}),
    }, (Connection("source", "multiply", "image"),))


async def headless_demo(hybrid: bool) -> None:
    transport = ThreadTransport(demo_document(hybrid), "hybrid" if hybrid else "eager")
    client = GraphClient(transport)
    try:
        snapshot = await client.request(GetSnapshot())
        assert isinstance(snapshot, Snapshot)
        target = "echo" if hybrid else "multiply"
        result = await client.request(Evaluate((target,), snapshot.revision,
                                               Context.frames(10) if hybrid else None))
        assert isinstance(result, Evaluation)
        if result.error:
            raise RuntimeError(result.error)
        for node, reference in result.outputs.items():
            print(node, transport.results.resolve(reference))
        await client.request(ReleaseResults(tuple(result.outputs.values())))
    finally:
        transport.close()


# Qt integration is imported lazily so the backend also runs without Qt. -------

def create_window(
    hybrid: bool = False, *, settings: QSettings | None = None, restore: bool = False,
) -> QWidget:
    """Construct the document window; requires an existing QApplication/event loop."""
    from qtpy.QtCore import QObject, QPointF, QSettings, QSize, Qt, QTimer, Signal
    from qtpy.QtGui import QCloseEvent, QTextDocument
    from qtpy.QtWidgets import (
        QHBoxLayout, QInputDialog, QLabel, QPushButton, QSpinBox,
        QSplitter, QStatusBar, QTabWidget, QVBoxLayout, QWidget,
    )
    from myqtx.widgets import DisplayWidget
    from myqtx.widgets.abstract_document_window import AbstractDocumentWindow
    from QtScriptEditorAdvanced import ScriptEditAdvanced
    from qdageditor5.models.abstract_dag_model import AbstractDAGModel, NodeName
    from qdageditor5.models.graph_selection_model import GraphSelectionModel
    from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
    from qdageditor5.views.node_data_viewer import NodeDataViewer, NodeDataViewerDelegate
    from graphcook.eager_observable_engine import InletSignature, OperatorHandle, OperatorSignature
    from graphcook.core.execution_status import DirtyStatus, FailedStatus, RunningStatus, SucceededStatus
    if __package__:
        from .async_eager_qdageditor3 import ConfigGraphModel, ComputedGraphModel, deserialize_graph
    else:
        from async_eager_qdageditor3 import ConfigGraphModel, ComputedGraphModel, deserialize_graph

    class GraphDocument(QObject):
        """Client document: script draft, pending edits and acknowledged snapshot.

        The worker still owns the authoritative graph. File hooks use flush()
        as a barrier: earlier commands finish, pending edits are applied, then
        the accepted configuration is saved. This synchronous hook can wait for
        a running evaluation; it never runs a nested Qt/asyncio event loop.
        """

        editsQueued = Signal()
        snapshotChanged = Signal(object)

        def __init__(self, initial: Document, *, hybrid: bool) -> None:
            super().__init__()
            self.hybrid = hybrid
            self.initial_target = next(reversed(initial.nodes), None)
            self.script = QTextDocument(initial.script, self)
            self.pending: list[Edit] = []
            self.snapshot: Snapshot | None = None
            self.transport = ThreadTransport(initial, "hybrid" if hybrid else "eager")
            self.client = GraphClient(self.transport)
            self.script.contentsChanged.connect(self._script_changed)

        def _script_changed(self) -> None:
            self.enqueue((SetScript(self.script.toPlainText()),))

        def enqueue(self, edits: tuple[Edit, ...]) -> None:
            self.pending.extend(edits)
            self.editsQueued.emit()

        def accept(self, snapshot: Snapshot) -> None:
            # A synchronous save may have advanced the document while an older
            # async reply was waiting to be delivered on the main thread.
            if self.snapshot is not None and snapshot.revision < self.snapshot.revision:
                return
            self.snapshot = snapshot
            self.snapshotChanged.emit(snapshot)

        def _request_snapshot(self, command: GetSnapshot | ApplyEdits) -> Snapshot:
            reply = self.transport.submit(command).result()
            if reply.error:
                raise RuntimeError(reply.error)
            assert isinstance(reply.payload, Snapshot)
            return reply.payload

        def flush(self) -> Document:
            snapshot = self._request_snapshot(GetSnapshot())
            if self.pending:
                snapshot = self._request_snapshot(ApplyEdits(tuple(self.pending), snapshot.revision))
                self.pending.clear()
            self.accept(snapshot)
            return snapshot.document

        def close(self) -> None:
            self.transport.close()

    class DisplayGraphModel(ComputedGraphModel):
        def nodeData(self, node: str, column: int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
            if column == 1 and role == Qt.ItemDataRole.DisplayRole:
                status = super().nodeData(node, column, Qt.ItemDataRole.EditRole)
                if isinstance(status, SucceededStatus):
                    return "Ready"
            return super().nodeData(node, column, role)

        def _validateNewLink(self, link: tuple[str, str, str, str]) -> None:
            # Acknowledged configuration can include links whose operator is
            # missing or whose script is temporarily invalid. Validate structure,
            # not the current script's inlet catalog, while mirroring it.
            self._source._validateNewLink(link)

    class RemoteGraphModel(ConfigGraphModel):
        """Acknowledged local mirror. Mutators send edits without changing state."""

        editsRequested = Signal(object)

        def addNode(self, handle: OperatorHandle) -> str:
            node = f"{handle.name}_{uuid4().hex[:6]}"
            self.editsRequested.emit((AddNode(node, handle.name),))
            return node

        def removeNodes(self, nodes: Iterable[str]) -> bool:
            self.editsRequested.emit(tuple(RemoveNode(str(node)) for node in nodes))
            return True

        def addLinks(self, links: Iterable[tuple[str, str, str, str]]) -> bool:
            self.editsRequested.emit(tuple(Connect(Connection(src, dst, inlet)) for src, _, dst, inlet in links))
            return True

        def removeLinks(self, links: Iterable[tuple[str, str, str, str]]) -> bool:
            self.editsRequested.emit(tuple(Disconnect(Connection(src, dst, inlet)) for src, _, dst, inlet in links))
            return True

        def setInletData(self, node: str, inlet: str, value: Any, role: int) -> bool:
            if role != Qt.ItemDataRole.EditRole:
                return False
            edit = UnsetParameter(node, inlet) if value is self.EMPTY else SetParameter(node, inlet, value)
            self.editsRequested.emit((edit,))
            return True

        def accept(self, document: Document) -> None:
            """Apply a snapshot incrementally, preserving graph selection/layout."""
            incoming = deserialize_graph(document.to_dict()["graph"])
            existing = self._config_graph
            removed_links = set(existing.links()) - set(incoming.links())
            if removed_links:
                ConfigGraphModel.removeLinks(self, [self._map_link(link) for link in removed_links])
            removed_nodes = set(existing.nodes()) - set(incoming.nodes())
            if removed_nodes:
                self._beginRemoveNodes([node.id for node in removed_nodes])
                for node in removed_nodes:
                    existing.remove_node(node)
                self._endRemoveNodes()
            for node in incoming.nodes():
                if node not in existing.nodes():
                    self._beginAddNodes([node.id])
                    existing.add_node(node, incoming.attributes(node))
                    self._endAddNodes()
                elif existing.attributes(node) != incoming.attributes(node):
                    before = existing.attributes(node)["kwargs"]
                    after = incoming.attributes(node)["kwargs"]
                    existing.set_attributes(node, incoming.attributes(node))
                    self.inletsReset.emit(node.id)
                    self.inletDataChanged.emit(node.id, tuple(before.keys() | after.keys()), [])
            added_links = set(incoming.links()) - set(existing.links())
            if added_links:
                ConfigGraphModel.addLinks(self, [self._map_link(link) for link in added_links])

    class EagerNodeDataDelegate(NodeDataViewerDelegate):
        """Display successful values, errors and pending states from column 1.

        Values have already been resolved by the client. The delegate can pass
        images and other objects directly to DisplayWidget without stringifying
        them or knowing anything about the transport.
        """

        def createEditor(
            self, parent: QWidget | None, model: AbstractDAGModel, node: NodeName, column: int,
        ) -> DisplayWidget:
            return DisplayWidget(parent)

        def setEditorData(
            self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
        ) -> None:
            status = model.nodeData(node, column, Qt.ItemDataRole.EditRole)
            match status:
                case SucceededStatus(value=value):
                    editor.display(value)
                case FailedStatus(reason=reason):
                    editor.display(reason)
                case RunningStatus():
                    editor.display("Evaluating…")
                case _:
                    editor.clear()

        def setModelData(
            self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
        ) -> None:
            pass  # The output viewer is read-only.

        def destroyEditor(self, editor: QWidget) -> None:
            editor.setParent(None)
            editor.deleteLater()

    class EngineView(QWidget):
        """Small client: serializes edits, coalesces viewer requests, resolves outputs."""

        def __init__(self, document: GraphDocument, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.document = document
            self.transport = document.transport
            self.client = document.client
            self.results: ResultProvider = self.transport.results
            self.pending = document.pending
            self.generation = 0
            self.current = document.initial_target
            self.references: tuple[ResultRef, ...] = ()
            self.displayed_nodes: set[str] = set()
            self.positions: dict[str, QPointF] = {}
            self.task: asyncio.Task[None] | None = None
            self.closed = False
            self.source = RemoteGraphModel(parent=self)
            self.model = DisplayGraphModel(self.source, parent=self)
            self.source.editsRequested.connect(self.enqueue)
            self.script = ScriptEditAdvanced()
            self.script.setDocument(document.script)
            self.graph = GraphViewWithInspector()
            self.graph.setModel(self.model)
            self.graph.inspector.setModel(self.model)
            self.selection = GraphSelectionModel(self.model, parent=self)
            self.graph.setSelectionModel(self.selection)
            self.graph.inspector.setSelectionModel(self.selection)
            self.selection.currentNodeChanged.connect(self.select)
            self.graph.requestLink.connect(lambda src, out, dst, inlet: self.source.addLinks([(src, out, dst, inlet)]))
            self.graph.requestNode.connect(self.add_node)
            self.output = NodeDataViewer()
            self.output.setDelegate(EagerNodeDataDelegate(self.output))
            self.output.setDisplayColumn(1)
            self.output.setModel(self.model)
            default_selection = self.output.selectionModel()
            self.output.setSelectionModel(self.selection)
            if default_selection is not None:
                default_selection.deleteLater()
            self.frame = QSpinBox()
            self.frame.setRange(-100000, 100000)
            self.frame.setValue(10)
            self.frame.setEnabled(document.hybrid)
            self.frame.valueChanged.connect(self.request_evaluation)
            controls = QHBoxLayout()
            controls.addWidget(QLabel("Frame"))
            controls.addWidget(self.frame)
            run_button = QPushButton("Run")
            run_button.clicked.connect(self.request_evaluation)
            controls.addWidget(run_button)
            controls.addStretch()
            tabs = QTabWidget()
            tabs.addTab(self.graph, "Graph")
            tabs.addTab(self.script, "Script")
            split = QSplitter()
            split.addWidget(tabs)
            split.addWidget(self.output)
            split.setSizes([760, 440])
            layout = QVBoxLayout(self)
            layout.addLayout(controls)
            layout.addWidget(split)
            self.statusbar = QStatusBar(self)
            layout.addWidget(self.statusbar)
            self.timer = QTimer(self)
            self.timer.setSingleShot(True)
            self.timer.setInterval(40)
            self.timer.timeout.connect(self.start_drain)
            document.editsQueued.connect(self.request_evaluation)
            document.snapshotChanged.connect(self.accept_snapshot)
            self.request_evaluation()

        @property
        def snapshot(self) -> Snapshot | None:
            return self.document.snapshot

        def statusBar(self) -> QStatusBar:
            return self.statusbar

        def request_evaluation(self, *_args: Any) -> None:
            self.generation += 1
            if not self.closed:
                self.timer.start()

        def enqueue(self, edits: tuple[Edit, ...]) -> None:
            self.document.enqueue(edits)

        def select(self, current: str | None, *_args: Any) -> None:
            self.current = current
            self.request_evaluation()

        def add_node(self, position: QPointF, *_args: Any) -> None:
            if self.snapshot is None:
                return
            names = [info.name for info in self.snapshot.operators]
            name, accepted = QInputDialog.getItem(self, "Add node", "Operator", names, editable=False)
            if accepted:
                node = self.source.addNode(OperatorHandle(name))
                self.positions[node] = position

        def accept_snapshot(self, snapshot: Snapshot) -> None:
            wanted = self.current
            self.source.accept(snapshot.document)
            builtins = {"int": int, "float": float, "str": str, "bool": bool}
            self.model.setSignatures({
                OperatorHandle(info.name): OperatorSignature(info.name, {
                    inlet.name: InletSignature(builtins.get(inlet.type_name, Any),
                        inlet.default if inlet.has_default else inspect.Parameter.empty)
                    for inlet in info.inlets
                }, 0) for info in snapshot.operators
            })
            for node in snapshot.invalidated:
                self.model.setStatus(node, DirtyStatus())
            if wanted in self.source.nodes():
                self.selection.setCurrentNode(wanted)
            for node, position in tuple(self.positions.items()):
                if node in self.source.nodes():
                    self.graph.setNodePosition(node, position)
                    del self.positions[node]

        def start_drain(self) -> None:
            if self.task is None or self.task.done():
                self.task = asyncio.create_task(self.drain())

        async def drain(self) -> None:
            try:
                if self.snapshot is None:
                    initial = await self.client.request(GetSnapshot())
                    assert isinstance(initial, Snapshot)
                    self.document.accept(initial)
                    for i, node in enumerate(self.source.nodes()):
                        self.graph.setNodePosition(node, QPointF(i * 230, 0))
                    self.graph.fitNodes()
                    self.selection.setCurrentNode(self.current)
                while not self.closed:
                    generation = self.generation
                    edits = tuple(self.pending)
                    self.pending.clear()
                    if edits:
                        changed = await self.client.request(ApplyEdits(edits, self.snapshot.revision))
                        assert isinstance(changed, Snapshot)
                        self.document.accept(changed)
                    targets = (self.current,) if self.current in self.source.nodes() else ()
                    context = Context.frames(self.frame.value()) if self.document.hybrid else None
                    self.statusBar().showMessage("Evaluating…")
                    for target in targets:
                        self.model.setStatus(target, RunningStatus())
                    result = await self.client.request(Evaluate(targets, self.snapshot.revision, context))
                    assert isinstance(result, Evaluation)
                    references = tuple(result.outputs.values())
                    if generation != self.generation or self.closed:
                        await self.client.request(ReleaseResults(references))
                        continue
                    # Only explicit target results are displayed. Upstream nodes
                    # may have computed several different temporal/spatial regions.
                    for node in self.displayed_nodes:
                        self.model.setStatus(node, DirtyStatus())
                    self.displayed_nodes = set(result.outputs)
                    for node, reference in result.outputs.items():
                        value = self.results.resolve(reference)
                        self.model.setStatus(node, SucceededStatus(value))
                    for report in result.reports:
                        if report.state == "failed":
                            self.model.setStatus(report.node, FailedStatus(RuntimeError(report.error)))
                    # Script/loading failures may have no per-node reports, but
                    # the selected target still needs to show why it has no data.
                    if result.error:
                        for target in targets:
                            if target not in result.outputs:
                                self.model.setStatus(target, FailedStatus(RuntimeError(result.error)))
                    # Model notifications update the viewer synchronously, before
                    # releasing the references which pinned the previous output.
                    await self.client.request(ReleaseResults(self.references))
                    self.references = references
                    self.statusBar().showMessage(result.error or f"Revision {result.revision} — complete")
                    if generation == self.generation:
                        break
            except Exception as exc:
                self.statusBar().showMessage(error_text(exc))
                # The backend rejected the batch; the acknowledged graph mirror
                # is still correct. Keep script text as a draft for correction.
            finally:
                self.task = None
                if self.pending and not self.closed:
                    self.timer.start()

        def shutdown(self) -> None:
            if self.closed:
                return
            self.closed = True
            self.timer.stop()
            self.document.editsQueued.disconnect(self.request_evaluation)
            self.document.snapshotChanged.disconnect(self.accept_snapshot)
            self.output.setModel(None)
            if self.task:
                self.task.cancel()

        def closeEvent(self, event: QCloseEvent) -> None:
            self.shutdown()
            event.accept()

    class MainWindow(AbstractDocumentWindow[GraphDocument]):
        file_filter = "GraphCook documents (*.cook.json)"

        def sizeHint(self) -> QSize:
            return QSize(1250, 780)

        def deserializeDocumentModel(self, data: bytes | None) -> GraphDocument:
            if data is None:
                return GraphDocument(demo_document(hybrid), hybrid=hybrid)
            saved = json.loads(data.decode("utf-8"))
            strategy = saved.get("strategy", "hybrid" if hybrid else "eager")
            if strategy not in ("eager", "hybrid"):
                raise ValueError(f"Unknown execution strategy {strategy!r}")
            document = Document.from_dict(saved)
            make_graph(document)
            return GraphDocument(document, hybrid=strategy == "hybrid")

        def createDocumentView(self, document: GraphDocument) -> EngineView:
            return EngineView(document, self)

        def serializeDocumentModel(self, document: GraphDocument) -> bytes:
            saved = document.flush().to_dict()
            saved["strategy"] = "hybrid" if document.hybrid else "eager"
            return json.dumps(saved, indent=2, ensure_ascii=False).encode("utf-8")

        def destroyDocumentView(self, view: QWidget) -> None:
            if isinstance(view, EngineView):
                view.shutdown()
            view.deleteLater()

        def destroyDocumentModel(self, document: GraphDocument) -> None:
            document.close()
            document.deleteLater()

    if settings is None:
        settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                             "BABLab", f"GraphCook4-{'hybrid' if hybrid else 'eager'}")
    window = MainWindow(settings=settings)
    window.setWindowTitle("GraphCook v4")
    window.resize(window.sizeHint())
    if not restore or not window.restoreSession():
        window.newDocument()
    return window


def run_gui(hybrid: bool) -> None:
    import sys
    from qtpy.QtWidgets import QApplication
    from qasync import QEventLoop

    app = QApplication.instance() or QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)
    window = create_window(hybrid, restore=True)
    window.show()
    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hybrid", action="store_true", help="Use the context-aware time demo")
    parser.add_argument("--headless", action="store_true", help="Evaluate the demo without Qt")
    arguments = parser.parse_args()
    if arguments.headless:
        asyncio.run(headless_demo(arguments.hybrid))
    else:
        run_gui(arguments.hybrid)
