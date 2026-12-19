
import traceback

from qtpy.QtCore import QSignalBlocker, Qt, Signal, Slot
from qtpy.QtGui import QContextMenuEvent, QAction
from qtpy.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel, QMenu, QPushButton, QSpinBox

from myqtx.widgets.points_editor import Point2D, Points, PointsEditor
from qdageditor5.views.node_inspector_delegate import NodeInspectorDelegate

from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.models.graph_selection_model import GraphSelectionModel



from .utils import _is_point, _is_corners
from .utils import _open_in_sublime
from .session_graph_model import SessionGraphModel

from ..engine.staged_observable_engine4 import (
    EMPTY,
    ExecutionSession,
    NodeId
)

class ChefInspectorDelegate(NodeInspectorDelegate):
    """Provide specialized editors and summaries for GraphCook inputs."""
    def createEditor(self, model:AbstractDAGModel, node: NodeName, inlet: InletName) -> QWidget:
        value = model.inletData(node, inlet, Qt.ItemDataRole.EditRole)

        if inlet == "pos" and model.nodeData(node, 0) == "Transform" and _is_point(value):
            return PointsEditor(points=(value,), coordinate_range=(-1e6, 1e6))

        datatype = self._datatype(model, node, inlet)

        if isinstance(datatype, type) and datatype.__name__ == 'MyPoint2D':
            return PointsEditor(points=[(0.0, 0.0)])

        if _is_corners(value):
            # Corner pins can extend beyond the image edges.
            if inlet == "corners":
                return PointsEditor(points=value, coordinate_range=(-1e6, 1e6))
            return PointsEditor(points=value)
        
        editor = super().createEditor(model, node, inlet)
        if isinstance(editor, QSpinBox) and inlet in ("width", "height") and model.nodeData(node, 0) == "Paint":
            editor.setMinimum(1)
            editor.setKeyboardTracking(False)
        return editor

    def setEditorData(
        self, model: AbstractDAGModel, node: NodeName, inlet: InletName, widget: QWidget,
    ) -> None:
        if isinstance(widget, PointsEditor) and inlet == "pos" and model.nodeData(node, 0) == "Transform":
            pos = model.inletData(node, inlet, Qt.ItemDataRole.EditRole)
            if _is_point(pos):
                with QSignalBlocker(widget):
                    widget.setPoints((pos,))
            return

        if isinstance(widget, QLabel):
            value = model.inletData(node, inlet, Qt.ItemDataRole.EditRole)
            if inlet == "strokes" and isinstance(value, tuple):
                widget.setText("1 stroke" if len(value) == 1 else f"{len(value)} strokes")
                widget.setToolTip("Draw in the viewer. Right-drag to erase.")
                return
            if isinstance(value, dict):
                widget.setText("1 key" if len(value) == 1 else f"{len(value)} keys")
                widget.setToolTip(str(value))
                return
            
        super().setEditorData(model, node, inlet, widget)

    def setModelData(
        self, model: AbstractDAGModel, node: NodeName, key: InletName, widget: QWidget,
    ) -> None:
        if isinstance(widget, PointsEditor) and key == "pos" and model.nodeData(node, 0) == "Transform":
            model.setInletData(node, key, widget.getPoints()[0], Qt.ItemDataRole.EditRole)
            return
        super().setModelData(model, node, key, widget)

    def destroyEditor(self, model: AbstractDAGModel, node: NodeName, inlet: InletName, editor: QWidget) -> None:
        editor.deleteLater()


from collections.abc import Callable
from psygnal import SignalInstance

from typing import cast

        
class NodeActionsPanel(QWidget):
    """Call public operator actions normally; observe explicitly submitted work."""
    _refresh_requested = Signal()
    _started = Signal(object, str)
    _progress = Signal(object, str, object)
    _finished = Signal(object, str, object)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._session: ExecutionSession | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._buttons = QHBoxLayout()
        layout.addLayout(self._buttons)
        self._message = QLabel()
        self._message.setTextFormat(Qt.TextFormat.PlainText)
        self._message.setWordWrap(True)
        layout.addWidget(self._message)

        self._refresh_requested.connect(self._refresh)
        self._started.connect(self._on_started)
        self._progress.connect(self._on_progress)
        self._finished.connect(self._on_finished)

        # session.events.current_node_changed.connect(self._refresh_requested.emit)
        # session.events.script_status_changed.connect(lambda _: self._refresh_requested.emit())
        # session.events.operator_instances_changed.connect(lambda _: self._refresh_requested.emit())
        # session.events.action_started.connect(self._started.emit)
        # session.events.action_progress.connect(self._progress.emit)
        # session.events.action_finished.connect(self._finished.emit)
        # self._refresh()

        self._session_connections: list[tuple[SignalInstance, Callable]] = []

    def setSession(self, session: ExecutionSession | None) -> None:
        if session is self._session:
            return

        for signal, slot in self._session_connections:
            signal.disconnect(slot)

        self._session_connections.clear()
        self._session = session

        if session is not None:
            events = session.events

            self._session_connections = [
                (events.current_node_changed, self._refresh_requested.emit),
                (events.script_status_changed, lambda _: self._refresh_requested.emit()),
                (events.operator_instances_changed, lambda _: self._refresh_requested.emit()),
                (events.action_started, self._started.emit),
                (events.action_progress, self._progress.emit),
                (events.action_finished, self._finished.emit),
            ]

            for signal, slot in self._session_connections:
                signal.connect(slot)

        self._refresh()

    def session(self) -> ExecutionSession | None:
        return self._session

    @Slot()
    def _refresh(self) -> None:
        while self._buttons.count():
            button = self._buttons.takeAt(0).widget()
            button.hide()
            button.deleteLater()
        self._message.hide()
        node = self._session.current_node()
        actions = self._session.operator_actions(node) if node is not None else ()
        self.setVisible(bool(actions))
        if node is None:
            return
        for name in actions:
            button = QPushButton(name.replace("_", " ").title())
            button.setEnabled(self._session.operator_action(node, name) is not None)
            button.clicked.connect(lambda checked=False, action=name: self._invoke(node, action))
            self._buttons.addWidget(button)
        self.setEnabled(not self._session.action_running())

    def _invoke(self, node: NodeId, name: str) -> None:
        if self._session.action_running():
            return
        action = self._session.operator_action(node, name)
        if action is None:
            return
        try:
            # The operator decides whether to submit work. Do not occupy the
            # action slot before calling a action that may submit its own action.
            result = action()
        except Exception as error:
            self._message.setText(str(error))
            traceback.print_exception(error)
        else:
            if self._session.action_running():
                self._message.setText(f"Running {name.replace('_', ' ')}…")
            elif result is False:
                self._message.setText("Action was not submitted")
            else:
                self._message.setText("Done")
        self.setEnabled(not self._session.action_running())
        self._message.show()

    @Slot(object, str)
    def _on_started(self, node: NodeId, name: str) -> None:
        self.setEnabled(not self._session.action_running())
        if node == self._session.current_node():
            self._message.setText(f"Running {name.replace('_', ' ')}…")
            self._message.show()

    @Slot(object, str, object)
    def _on_progress(self, node: NodeId, name: str, progress: object) -> None:
        if node == self._session.current_node():
            self._message.setText(f"{name.replace('_', ' ').title()}: {progress}")
            self._message.show()

    @Slot(object, str, object)
    def _on_finished(self, node: NodeId, name: str, error: BaseException | None) -> None:
        self.setEnabled(not self._session.action_running())

        if error is not None:
            traceback.print_exception(error)

        if node == self._session.current_node():
            message = (
                f"{type(error).__name__}: {error}"
                if error is not None
                else "Done"
            )
            self._message.setText(message)
            self._message.show()


class ChefGraphView(GraphViewWithInspector):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.deleteNodeAction = QAction("Delete Node", self)
        self.deleteNodeAction.setShortcut("Delete")
        self.deleteNodeAction.triggered.connect(self.deleteSelectedNodes)
        self.addAction(self.deleteNodeAction)

        inspector = self.inspector
        inspector.setDelegate(ChefInspectorDelegate(inspector))
        inspector_layout = cast(QVBoxLayout, inspector.layout())
        actions_panel = NodeActionsPanel(parent=inspector)
        inspector_layout.insertWidget(
            inspector_layout.count() - 1, actions_panel,
        )
        self._actions_panel = actions_panel
        # actions_panel.setSession(session)

    def setModel(self, model: SessionGraphModel) -> None:
        super().setModel(model)
        self._actions_panel.setSession(model._session)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if self._model is None:
            event.ignore()
            return

        selection = self.selectionModel()
        if selection is None:
            event.ignore()
            return

        if event.reason() == QContextMenuEvent.Reason.Keyboard:
            node = selection.currentNode()
            if node is None:
                event.ignore()
                return
            rect = self._nodeSceneRect(self._nodeStyleOption(node), node)
            global_pos = self.mapToGlobal(self.mapFromScene(rect.center()).toPoint())

        else:
            if self.inspector.isVisible() and self.inspector.geometry().contains(event.pos()):
                event.ignore()
                return
            
            item = self.itemAt(event.pos())
            if item is None or item.kind != "node":
                event.ignore()
                return
            
            node = item.item
            global_pos = event.globalPos()

        # A keyboard or synthetic context event can arrive without a mouse press.
        if node not in selection.selectedNodes():
            flags = GraphSelectionModel.SelectionFlag
            selection.selectNode(node, flags.ClearAndSelect | flags.Current)
        else:
            selection.setCurrentNode(node)

        menu = QMenu(self)
        try:
            if isinstance(self._model, SessionGraphModel):
                location = self._model.operatorSource(node)

                sublime = menu.addAction("Open in Sublime Text")
                sublime.setEnabled(location is not None)

                if location is not None:
                    sublime.triggered.connect(
                        lambda: _open_in_sublime(self, location)
                    )

                menu.addSeparator()

            menu.addAction(self._center_nodes_action)
            menu.addSeparator()

            count = len(selection.selectedNodes())
            self.deleteNodeAction.setText(
                "Delete Node" if count == 1 else f"Delete {count} Nodes"
            )
            menu.addAction(self.deleteNodeAction)

            event.accept()
            menu.exec(global_pos)
        finally:
            menu.deleteLater()

    def deleteSelectedNodes(self) -> None:
        selection = self.selectionModel()
        if self._model is not None and selection is not None:
            self._model.removeNodes(selection.selectedNodes())
