# Node-owned operators

## Implementation plan

1. Normalize the script's selected exports to `BaseOperator` subclasses.
2. Keep operator symbols in `NodeSpec` and classes in the session catalog.
3. Construct one instance per node on the execution worker, before actions and evaluation.
4. Reuse instances across input/frame changes; replace affected instances on livecoding.
5. Let ordinary operator methods explicitly submit callables to the single action slot.
6. Exercise the lifecycle through worker tests and the GraphCook editor.

## Script interface

Ordinary exported functions and callable classes are automatically wrapped in an
`OperatorFunction` subclass. `BaseOperator` subclasses are used directly.
`__all__` and the existing implicit export rules still determine what is exported.
Normalization does not replace ordinary functions in the script's namespace.

```python
from collections.abc import Callable
from graphcook.engine.staged_observable_engine4 import BaseOperator, ExecutionSession, NodeId, nodemethod

class Counter(BaseOperator):
    def __init__(self, session: ExecutionSession, node: NodeId) -> None:
        super().__init__(session, node)
        self.calls = 0

    def __call__(self, amount: int = 1) -> Callable[[int], int]:
        self.calls += 1
        return lambda frame: amount * frame

    def reset(self) -> None:
        self.calls = 0
```

`__init__(session, node)` runs once for that node and operator definition.
`__call__` receives graph inputs when the executor builds its frame-processing
pipeline; its returned callable renders individual frames. Pipeline rebuilding
does not reconstruct the operator.

`self.node` is a `NodeId`; `self.session` provides graph operations.
`self.calls` is ordinary working memory. Changing it neither marks the document
modified nor invalidates computed results. To publish persistent graph changes,
call `self.session.set_attribute(self.node, name, value)`. Publish a fresh value
instead of mutating an existing attribute in place.

The inspector exposes public operator methods, excluding private names and the
`signature()` infrastructure method. Buttons call these methods directly on the
caller/UI thread, without resolving any graph inputs. For example, `reset()` is
ordinary Python code and needs no decorator. Long synchronous work in such a
method will block its caller; submitting an action is the operator author's choice.

`BaseOperator.signature()` inspects `__call__`, excluding `self`.
`OperatorFunction.signature()` inspects the original callable. Constructors are
never invoked during catalog discovery. The optional `@operator_function`
decorator explicitly creates the same wrapper class; decoration changes that
Python name into a class, whereas automatic adaptation leaves script globals alone.
Script dependencies such as `BaseOperator` must be explicitly imported.

## Callable actions

`session.invoke_action(node, callable)` accepts a plain function, an inline closure,
or a bound method. It returns `True` on acceptance and `False` if the slot is busy,
the session is stopping, or the node's operator is not ready. Passing a method name
is no longer supported. No action decorator is required.

```python
from collections.abc import Iterator

class Example(BaseOperator):
    def __call__(self, value: int = 0) -> Callable[[int], int]:
        return lambda frame: value

    def count(self) -> bool:
        def counting(*, value: int) -> Iterator[int]:
            for step in range(10):
                self.session.set_attribute(self.node, "value", value + step)
                yield step + 1

        return self.session.invoke_action(self.node, counting)
```

The worker inspects the submitted callable and resolves only its requested inputs
from the specified node's connections and literal attributes. Missing literal inputs
use the operator's defaults where available, then the callable's own defaults.
A callable requesting no inputs does not execute upstream nodes. Closures retain
captured state, including `self`.

Only one action can be pending or running; there is no queue. Once the worker takes
the action, automatic script processing, operator reconstruction, and preview
evaluation wait until it finishes. Upstream computations explicitly requested by
the action still run. Generator yields report progress without triggering previews.
Regular callables simply run until they return. The next normal worker iteration
processes accumulated edits and updates the preview.

Session events are:

- `action_started(node, name)` before input resolution and execution.
- `action_progress(node, name, value)` for each yielded value, without interpreting it.
- `action_finished(node, name, error)` after completion or failure (`error` is `None`
  on success). The slot is released before this event is emitted.

`action_running()` covers both pending and running work. `operator_method(node, name)`
returns a current public bound method for ordinary invocation; it does not submit it.
An operator's instance can therefore decide when and what to submit.

Script/graph edits or node replacement invalidate a submitted action. Checks happen
before execution, between generator steps, and during session attribute writes.
The action's own attribute updates are allowed. Cancellation is cooperative: an
ordinary long function cannot be forcibly interrupted. Generator cleanup runs on
interruption. Async coroutine actions are not supported.

Input processing uses a snapshot. Action-local samples are not committed into the
shared frame cache, because the action may invalidate it through its own edits.
Yielding clears newly computed samples between steps to bound working memory.

## Runtime ownership

| Data | Owner |
| --- | --- |
| Operator handle and literal inputs | `NodeSpec`, serialized in the document |
| Operator classes | `_operator_catalog` |
| UI signatures and revisions | `_operator_signatures` |
| Nodes using a handle | `_operators_index` |
| One instance per node | `_operator_instances` |
| Pending construction / construction failures | `_dirty_operators` / `_operator_errors` |

Instances are constructed outside the session lock, on the worker. Before a
constructor's result is installed, the session checks the script revision and
the node's identity. Removed/replaced nodes cannot receive an obsolete result.
Construction failures are reported without retrying on every evaluation. A
changed/restored definition or a newly created node triggers another attempt.

Livecoding compares complete class/function definitions and named dependencies.
Unaffected definitions retain their classes and instances. Changes to module-level
statements conservatively replace all operators. Dynamically selected Python
dependencies and changes outside the script are not fully detectable from ASTs.
Operator replacement discards instance-local working memory; only graph attributes
are restored by document serialization. Node removal and session shutdown release
the session's instance references.

## Try it in GraphCook

Open `examples/operator_lifecycle_demo.cook.json` in
`GraphCook/examples/qt_integration/async_staged_qdageditor6.py`.
It generates its own images and requires no media files.

1. Select the `tracker` node to see the moving orange square.
2. Click **Track Forward**. It submits an inline `tracking` function. Ten simulated
   offsets are published to `tracks`, progress is reported, and the preview updates
   at completion.
3. Change frames or edit source inputs: the tracker instance survives.
4. Click **Clear Tracks** to remove the published offsets synchronously.
5. Edit the body of `Tracker`: livecoding creates a new tracker instance, while
   the persisted `tracks` attribute remains part of the node.

The tracking action keeps `runs` and `scratch` on the instance; neither is saved.
The demo intentionally uses simulated offsets to demonstrate ownership and actions,
not an actual tracking algorithm.

The `WriteVideo` operator in `examples/staged_video_demo_v6.cook.json` uses the same
pattern. Set `path` to a PNG filename pattern such as `renders/frame.{frame:04d}.png`
and choose `first`/`last`. Clicking **Write** submits an inline `writing` function;
its resolved source is sampled and written only on the worker. Existing output
files at those paths are overwritten. The full video example also depends on the
optional media/filter libraries imported by its script.

Run the headless demonstration from the repository root in PowerShell:

```powershell
$env:PYTHONPATH = "GraphCook/src;myutils/src"
.venv/Scripts/python.exe GraphCook/examples/operator_lifecycle_demo.py
```
