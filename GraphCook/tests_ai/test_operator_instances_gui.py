"""Exercise native operator actions through the real GraphCook editor."""

import json
from pathlib import Path
from threading import Event, current_thread

import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QSettings, Qt
from qtpy.QtWidgets import QMessageBox, QPushButton

from graphcook.gui.graph_panel import NodeActionsPanel
from graphcook.gui.main import ChefMainWindow, ChefSessionView
from graphcook.engine.staged_observable_engine4 import (
    ExecutionSession, NodeId, OperatorFunction, OperatorHandle, StagedGraphExecutorStrategy, SucceededStatus,
)


def test_demo_renders_and_runs_bound_actions_in_the_editor(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_on_warning(parent: object, title: str, message: str) -> None:
        pytest.fail(f"{title}: {message}")

    monkeypatch.setattr(QMessageBox, "warning", fail_on_warning)
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = ChefMainWindow(settings)
    qtbot.addWidget(window)
    demo = Path(__file__).resolve().parents[2] / "examples" / "operator_lifecycle_demo.cook.json"
    data = json.loads(demo.read_text(encoding="utf-8"))
    # This demo predates explicit registration of function operators.
    data["init"] += (
        "\nfrom graphcook.engine.staged_observable_engine4 import operator_function\n"
        "Source = operator_function(Source)\n"
    )
    path = tmp_path / demo.name
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        assert window.openDocument(path)
        window.show()
        entry = window.activeDocument()
        assert entry is not None
        session = entry.model
        tracker, source = NodeId("tracker"), NodeId("source")
        assert isinstance(entry.view, ChefSessionView)
        entry.view._selection.selectNode(entry.view._graphmodel._mapFromSource(tracker))
        qtbot.waitUntil(lambda: isinstance(session.node_status(tracker), SucceededStatus), timeout=5000)
        assert session.node_status(tracker).value.shape == (64, 96, 4)
        with session._lock:
            original = session._operator_instances[tracker]
            assert isinstance(session._operator_instances[source], OperatorFunction)
            assert not isinstance(original, OperatorFunction)

        panel = window.findChild(NodeActionsPanel)
        assert panel is not None
        qtbot.waitUntil(lambda: any(
            button.text() == "Track Forward" and button.isVisible()
            for button in panel.findChildren(QPushButton)
        ))
        track_button = next(
            button for button in panel.findChildren(QPushButton)
            if button.text() == "Track Forward" and button.isVisible()
        )
        qtbot.mouseClick(track_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: len(session.attribute(tracker, "tracks")) == 10, timeout=5000)
        qtbot.waitUntil(lambda: not session.action_running() and panel.isEnabled(), timeout=5000)
        assert original.runs == 1
        assert entry.modified

        session.set_attribute(source, "width", 120)
        qtbot.waitUntil(lambda: (
            isinstance(session.node_status(tracker), SucceededStatus)
            and session.node_status(tracker).value.shape == (64, 120, 4)
        ), timeout=5000)
        with session._lock:
            assert session._operator_instances[tracker] is original

        clear_button = next(
            button for button in panel.findChildren(QPushButton)
            if button.text() == "Clear Tracks" and button.isVisible()
        )
        qtbot.mouseClick(clear_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(lambda: session.attribute(tracker, "tracks") == {}, timeout=5000)
        qtbot.waitUntil(lambda: not session.action_running(), timeout=5000)
        assert original.scratch == {}
    finally:
        window.closeDocument()
        window._closed = True
        window.close()


def test_plain_method_submits_action_and_panel_shows_busy_progress(qtbot: QtBot) -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy, script='''
from collections.abc import Iterator
from threading import current_thread
from graphcook.engine.staged_observable_engine4 import BaseOperator

class Example(BaseOperator):
    def __call__(self, entered, release):
        return lambda frame: 1

    def write(self) -> bool:
        self.submitting_thread = current_thread()
        def work(*, entered, release) -> Iterator[int]:
            self.executing_thread = current_thread()
            yield 1
            entered.set()
            if not release.wait(5):
                raise TimeoutError("GUI test did not release action")
            yield 2
        return self.session.invoke_action(self.node, work)
''')
    node = NodeId("example")
    entered, release = Event(), Event()
    session.add_node(node, OperatorHandle("Example"))
    session.set_attribute(node, "entered", entered)
    session.set_attribute(node, "release", release)
    session.set_current_node(node)
    panel = NodeActionsPanel(parent=None)
    panel.setSession(session)
    qtbot.addWidget(panel)
    panel.show()
    session.start()
    try:
        qtbot.waitUntil(lambda: session.operator_action(node, "write") is not None, timeout=5000)
        qtbot.waitUntil(lambda: any(
            button.text() == "Write" and button.isVisible() and button.isEnabled()
            for button in panel.findChildren(QPushButton)
        ), timeout=5000)
        button = next(button for button in panel.findChildren(QPushButton) if button.text() == "Write")
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(entered.is_set, timeout=5000)
        qtbot.waitUntil(lambda: panel._message.text() == "Work: 1", timeout=5000)
        assert not panel.isEnabled()
        assert not session.invoke_action(node, lambda: None)
        with session._lock:
            operator = session._operator_instances[node]
        assert operator.submitting_thread is current_thread()
        assert operator.executing_thread is session
        release.set()
        qtbot.waitUntil(lambda: panel.isEnabled() and panel._message.text() == "Done", timeout=5000)
    finally:
        release.set()
        session.stop()
        panel.close()
