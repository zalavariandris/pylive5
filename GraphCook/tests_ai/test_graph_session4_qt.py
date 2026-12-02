"""Exercise the v4 Qt mirror against its real worker, without visible windows."""

import asyncio
from collections.abc import Callable, Iterator
import json
from pathlib import Path
from typing import Any

import pytest
from qasync import QEventLoop
from qtpy.QtCore import QSettings, Qt
from qtpy.QtWidgets import QApplication

from GraphCook.examples.qt_integration import async_eager_qdageditor4 as v4


@pytest.fixture
def gui(qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Any, QEventLoop]]:
    root = Path(__file__).resolve().parents[2]
    for package in ("QDAGEditor5", "myqtx", "myutils", "QtScriptEditorAdvanced"):
        monkeypatch.syspath_prepend(str(root / package / "src"))
    previous_quit = qapp.quitOnLastWindowClosed()
    qapp.setQuitOnLastWindowClosed(False)
    loop = QEventLoop(qapp)
    asyncio.set_event_loop(loop)
    settings = QSettings(str(tmp_path / "window.ini"), QSettings.Format.IniFormat)
    main_window = v4.create_window(True, settings=settings)
    window = main_window.activeDocument().view
    try:
        yield window, loop
    finally:
        main_window.close()
        loop.run_until_complete(asyncio.sleep(0.01))
        main_window.deleteLater()
        loop.run_until_complete(asyncio.sleep(0.01))
        loop.close()
        asyncio.set_event_loop(None)
        qapp.setQuitOnLastWindowClosed(previous_quit)


def displayed_value(view: Any) -> Any:
    editor = view.output._editor
    if editor is None or editor._stack.currentWidget() is editor._empty:
        return None
    return editor._cached_data


def output_text(view: Any) -> str:
    return str(displayed_value(view))


async def wait_until(predicate: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + 4
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("Qt client did not reach the expected state")
        await asyncio.sleep(0.01)


def test_gui_frame_requests_and_acknowledged_parameter_edits(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: "7.0" in output_text(window) and window.task is None)
        first_ref = window.references[0]
        window.frame.setValue(20)
        await wait_until(lambda: "17.0" in output_text(window) and window.task is None)
        with pytest.raises(KeyError):
            window.transport.results.resolve(first_ref)
        assert window.source.inletData("offset", "offset", Qt.ItemDataRole.EditRole) is window.source.EMPTY
        window.source.setInletData("offset", "offset", 5, Qt.ItemDataRole.EditRole)
        # The local mirror only changes when the server accepts the command.
        assert window.source.inletData("offset", "offset", Qt.ItemDataRole.EditRole) is window.source.EMPTY
        await wait_until(lambda: window.snapshot.revision == 1 and window.task is None)
        assert window.source.inletData("offset", "offset", Qt.ItemDataRole.EditRole) == 5
        assert "14.0" in output_text(window)
        assert window.snapshot.document.nodes["offset"]["kwargs"]["offset"] == 5
    loop.run_until_complete(scenario())


def test_gui_rejected_edit_keeps_acknowledged_graph_and_recovers(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: window.snapshot is not None and window.task is None)
        window.enqueue((v4.Connect(v4.Connection("echo", "source", "bad")),))
        await wait_until(lambda: "cycle" in window.statusBar().currentMessage())
        assert window.snapshot.revision == 0
        assert len(tuple(window.source.links())) == 2
        window.frame.setValue(11)
        await wait_until(lambda: "8.0" in output_text(window) and window.task is None)
    loop.run_until_complete(scenario())


def test_gui_script_failure_recovers_without_restarting_worker(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: "7.0" in output_text(window) and window.task is None)
        window.script.setPlainText("def broken(:")
        await wait_until(lambda: "SyntaxError" in output_text(window) and window.task is None)
        window.script.setPlainText(v4.HYBRID_SCRIPT)
        await wait_until(lambda: "7.0" in output_text(window) and window.task is None)
        assert window.snapshot.revision == 2
    loop.run_until_complete(scenario())


def test_gui_deleting_node_updates_mirror_and_invalidates_descendants(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: window.snapshot is not None and window.task is None)
        window.source.removeNodes(("offset",))
        assert "offset" in window.source.nodes()
        await wait_until(lambda: window.snapshot.revision == 1 and window.task is None)
        assert "offset" not in window.source.nodes()
        assert tuple(window.source.links()) == ()
        assert "KeyError" in output_text(window)
    loop.run_until_complete(scenario())


def test_gui_adds_nodes_and_connections_only_after_acknowledgement(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: window.snapshot is not None and window.task is None)
        window.enqueue((
            v4.AddNode("extra", "time_offset"),
            v4.SetParameter("extra", "offset", 4),
            v4.Connect(v4.Connection("source", "extra", "image")),
        ))
        assert "extra" not in window.source.nodes()
        await wait_until(lambda: "extra" in window.source.nodes() and window.task is None)
        window.selection.setCurrentNode("extra")
        await wait_until(lambda: "6.0" in output_text(window) and window.task is None)
        assert set(window.displayed_nodes) == {"extra"}
    loop.run_until_complete(scenario())


def test_gui_supersedes_running_frame_request_and_releases_stale_output(gui: tuple[Any, QEventLoop]) -> None:
    window, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: "7.0" in output_text(window) and window.task is None)
        updates: list[str] = []
        window.model.nodesDataChanged.connect(lambda *_args: updates.append(output_text(window)))
        slow_script = "import time\n" + v4.HYBRID_SCRIPT.replace(
            '    time_axis = ctx.axes.index("time")',
            '    time.sleep(0.15)\n    time_axis = ctx.axes.index("time")',
        )
        window.script.setPlainText(slow_script)
        # The edit was acknowledged; the evaluation is now in flight.
        await wait_until(lambda: window.snapshot.revision == 1 and window.task is not None)
        window.frame.setValue(20)
        await wait_until(lambda: "17.0" in output_text(window) and window.task is None)
        assert all("(10,)" not in update for update in updates)
        assert len(window.transport.results._values) == 1
    loop.run_until_complete(scenario())


def test_document_window_uses_advanced_editor_and_shared_script_document(gui: tuple[Any, QEventLoop]) -> None:
    from myqtx.widgets.abstract_document_window import AbstractDocumentWindow
    from QtScriptEditorAdvanced import ScriptEditAdvanced

    view, _ = gui
    main = view.window()
    assert isinstance(main, AbstractDocumentWindow)
    assert isinstance(view.script, ScriptEditAdvanced)
    assert view.script.document() is main.activeDocument().model.script


def test_save_flushes_recent_typing_and_parameter_edits(
    gui: tuple[Any, QEventLoop], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from qtpy.QtWidgets import QFileDialog

    view, loop = gui
    main = view.window()
    path = tmp_path / "saved.cook.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path), ""))

    async def scenario() -> None:
        await wait_until(lambda: view.snapshot is not None and view.task is None)
        script = v4.HYBRID_SCRIPT + "\n# saved immediately after typing\n"
        view.script.setPlainText(script)
        view.source.setInletData("offset", "offset", 5, Qt.ItemDataRole.EditRole)
        # Do not let the debounce timer run before invoking the synchronous hook.
        assert main.saveDocumentAs()
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["script"] == script
        assert saved["graph"]["nodes"]["offset"]["kwargs"]["offset"] == 5
        assert saved["strategy"] == "hybrid"
        assert view.document.pending == []
        await wait_until(lambda: "4.0" in output_text(view) and view.task is None)
    loop.run_until_complete(scenario())


def test_save_barrier_does_not_allow_older_async_reply_to_restore_old_revision(gui: tuple[Any, QEventLoop]) -> None:
    view, loop = gui
    main = view.window()

    async def scenario() -> None:
        await wait_until(lambda: view.snapshot is not None and view.task is None)
        view.enqueue((v4.SetParameter("offset", "offset", 4),))
        view.start_drain()
        await asyncio.sleep(0)  # ApplyEdits is queued; its reply is not consumed yet.
        view.enqueue((v4.SetParameter("offset", "offset", 5),))
        saved = json.loads(main.serializeDocumentModel(view.document))
        assert saved["graph"]["nodes"]["offset"]["kwargs"]["offset"] == 5
        revision = view.snapshot.revision
        await wait_until(lambda: "4.0" in output_text(view) and view.task is None)
        assert view.snapshot.revision == revision
        assert view.snapshot.document.nodes["offset"]["kwargs"]["offset"] == 5
    loop.run_until_complete(scenario())


def test_document_replacement_and_session_restore_close_old_workers(gui: tuple[Any, QEventLoop]) -> None:
    view, loop = gui
    main = view.window()

    async def scenario() -> None:
        await wait_until(lambda: view.snapshot is not None and view.task is None)
        view.enqueue((v4.SetParameter("offset", "offset", 5),))
        main.storeSession()  # Includes pending edits, and records the strategy.
        assert main.newDocument()
        assert view.closed
        assert not view.transport._thread.is_alive()
        replacement = main.activeDocument().view
        assert main.restoreSession()
        assert replacement.closed
        assert not replacement.transport._thread.is_alive()
        restored = main.activeDocument().view
        await wait_until(lambda: "4.0" in output_text(restored) and restored.task is None)
        assert restored.document.hybrid
        assert restored.script.toPlainText() == v4.HYBRID_SCRIPT
    loop.run_until_complete(scenario())


def test_output_viewer_uses_shared_selection_and_custom_delegate(gui: tuple[Any, QEventLoop]) -> None:
    from qdageditor5.views.node_data_viewer import NodeDataViewer, NodeDataViewerDelegate

    view, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: isinstance(displayed_value(view), v4.Samples) and view.task is None)
        assert isinstance(view.output, NodeDataViewer)
        assert isinstance(view.output.delegate(), NodeDataViewerDelegate)
        assert type(view.output.delegate()).__name__ == "EagerNodeDataDelegate"
        assert view.output.delegate().parent() is view.output
        assert view.output.model() is view.model
        assert view.output.selectionModel() is view.selection
        assert view.output.displayColumn() == 1
        assert displayed_value(view).data == {(10,): 7.0}

        view.selection.setCurrentNode("source")
        await wait_until(lambda: "10.0" in output_text(view) and view.task is None)
        assert displayed_value(view).data == {(10,): 10.0}
        view.selection.setCurrentNode(None)
        assert view.output._editor is None
        assert not view.output._placeholder.isHidden()
        await wait_until(lambda: not view.references and view.task is None)
    loop.run_until_complete(scenario())


def test_delegate_preserves_image_values_and_displays_error_and_dirty_states(gui: tuple[Any, QEventLoop]) -> None:
    from qtpy.QtGui import QImage
    from graphcook.core.execution_status import DirtyStatus, FailedStatus, SucceededStatus
    from myqtx.widgets.imagecanvas import ImageCanvas

    view, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: isinstance(displayed_value(view), v4.Samples) and view.task is None)
        image = QImage(4, 3, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        view.model.setStatus("echo", SucceededStatus(image))
        assert displayed_value(view) is image
        assert isinstance(view.output._editor._stack.currentWidget(), ImageCanvas)

        error = ValueError("bad frame")
        view.model.setStatus("echo", FailedStatus(error))
        assert displayed_value(view) is error
        view.model.setStatus("echo", DirtyStatus())
        assert displayed_value(view) is None
    loop.run_until_complete(scenario())


def test_removing_displayed_node_destroys_its_editor(gui: tuple[Any, QEventLoop]) -> None:
    view, loop = gui

    async def scenario() -> None:
        await wait_until(lambda: isinstance(displayed_value(view), v4.Samples) and view.task is None)
        reference = view.references[0]
        view.source.removeNodes(("echo",))
        await wait_until(lambda: "echo" not in view.source.nodes() and view.task is None)
        assert view.selection.currentNode() is None
        assert view.output._editor is None
        with pytest.raises(KeyError):
            view.results.resolve(reference)
    loop.run_until_complete(scenario())
