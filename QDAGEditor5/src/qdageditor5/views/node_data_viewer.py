from typing import Callable

from qtpy.QtWidgets import (
    QLabel,
    QSlider,
    QVBoxLayout, 
    QWidget
)
from qtpy.QtCore import (
    QObject,
    Qt, 
    SignalInstance,
)

from myqtx.widgets import DisplayWidget

from ..models.abstract_dag_model import AbstractDAGModel, NodeName
from ..models.graph_selection_model import GraphSelectionModel


class NodeDataViewerDelegate(QObject):
    """Creates, fills and destroys the editor that displays a node's data."""

    def createEditor(
        self, parent: QWidget | None, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> DisplayWidget:
        return DisplayWidget(parent)

    def setEditorData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        editor.display(model.nodeData(node, column, Qt.ItemDataRole.EditRole))

    def setModelData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        pass

    def destroyEditor(self, editor: QWidget) -> None:
        editor.setParent(None)  # leave the layout at once, deleteLater is deferred
        editor.deleteLater()


class NodeDataViewer(QWidget):
    def __init__(self, parent=None)->None:
        super().__init__(parent)
        self.setWindowTitle("Node Output Viewer")
        # self.setMinimumSize(400, 300)

        self._model: AbstractDAGModel | None = None
        self._selection_model: GraphSelectionModel | None = None
        self._model_connections: list[tuple[SignalInstance, Callable]] = []
        self._selection_connections: list[tuple[SignalInstance, Callable]] = []

        self._delegate = NodeDataViewerDelegate(self)
        self._editor: QWidget | None = None
        self._column = 0

        self._layout = QVBoxLayout(self)
        self._placeholder = QLabel("- no selection -", alignment=Qt.AlignmentFlag.AlignCenter)
        self._layout.addWidget(self._placeholder)


    def setDisplayColumn(self, column: int) -> None:
        if column == self._column:
            return

        self._column = column
        self._rebuild_editor()

    def displayColumn(self) -> int:
        return self._column

    def delegate(self) -> NodeDataViewerDelegate:
        return self._delegate

    def setDelegate(self, delegate: NodeDataViewerDelegate) -> None:
        """Use the delegate to create editors. The viewer does not take ownership of it."""
        if delegate is self._delegate:
            return

        self._destroy_editor()  # the delegate that created the editor must destroy it
        self._delegate = delegate
        self._rebuild_editor()

    def setModel(self, model: AbstractDAGModel | None) -> None:
        if model is self._model:
            return

        for signal, slot in self._model_connections:
            signal.disconnect(slot)

        self._model_connections.clear()
        self._model = model

        if model is not None:
            self._model_connections.append(
                (model.nodesDataChanged, self._handle_node_data_changed)
            )
            for signal, slot in self._model_connections:
                signal.connect(slot)

        self.setSelectionModel(
            GraphSelectionModel(model, parent=self) if model is not None else None
        )

    def model(self) -> AbstractDAGModel | None:
        return self._model

    def selectionModel(self) -> GraphSelectionModel | None:
        return self._selection_model

    def setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        if selection_model is self._selection_model:
            return

        if selection_model is not None and (
            self._model is None or selection_model.model() is not self._model
        ):
            raise ValueError("The selection model must use the inspector's model")

        for signal, slot in self._selection_connections:
            signal.disconnect(slot)
            
        self._selection_connections.clear()
        self._selection_model = selection_model

        if selection_model is not None:
            self._selection_connections = [
                (selection_model.currentNodeChanged, self._handle_current_node_changed)
            ]
            for signal, slot in self._selection_connections:
                signal.connect(slot)

        self._rebuild_editor()

    def _current_node(self) -> NodeName | None:
        return self._selection_model.currentNode() if self._selection_model is not None else None

    def _handle_current_node_changed(self, node: NodeName | None, previous: NodeName | None) -> None:
        self._rebuild_editor()

    def _handle_node_data_changed(self, nodes, columns:list[int], roles: list[Qt.ItemDataRole]) -> None:
        node = self._current_node()
        if self._editor is not None and node in nodes and self._column in columns:
            self._delegate.setEditorData(self._editor, self._model, node, self._column)

    def _destroy_editor(self) -> None:
        if self._editor is None:
            return
        self._layout.removeWidget(self._editor)
        self._delegate.destroyEditor(self._editor)
        self._editor = None

    def _rebuild_editor(self) -> None:
        """Destroy the editor and create one for the current node and column."""
        self._destroy_editor()

        node = self._current_node()
        has_node = node is not None and self._model is not None
        self._placeholder.setVisible(not has_node)
        if not has_node:
            return

        self._editor = self._delegate.createEditor(self, self._model, node, self._column)
        self._layout.addWidget(self._editor)
        self._delegate.setEditorData(self._editor, self._model, node, self._column)
