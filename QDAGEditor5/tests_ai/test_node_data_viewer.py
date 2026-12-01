"""NodeDataViewer creates, updates and destroys its editor through the delegate."""

from collections.abc import Iterable
from typing import Any

import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QWidget
from shiboken6 import isValid

from myqtx.widgets import DisplayWidget
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel,
    DirectionalLinkId,
    InletName,
    NodeName,
    OutletName,
)
from qdageditor5.views.node_data_viewer import NodeDataViewer, NodeDataViewerDelegate


class DataModel(AbstractDAGModel):
    """Two nodes with two columns of plain strings each."""

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[tuple[NodeName, int], str] = {
            (node, column): f"{node}/{column}"
            for node in ("first", "second") for column in (0, 1)
        }

    def nodes(self) -> Iterable[NodeName]:
        return ("first", "second")

    def nodeData(self, node: NodeName, column: int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        return self.values.get((node, column)) if role == Qt.ItemDataRole.EditRole else None

    def setValue(self, node: NodeName, column: int, value: str) -> None:
        self.values[node, column] = value
        self.nodesDataChanged.emit([node], [column], [])

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        return ()

    def inletData(self, node: NodeName, inlet: InletName, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        return None

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ("out",)

    def outletData(self, node: NodeName, outlet: OutletName, role: int) -> Any:
        return None

    def inLinks(self, node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        return ()

    def outLinks(self, node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        return ()

    def links(self) -> Iterable[DirectionalLinkId]:
        return ()


@pytest.fixture
def model() -> DataModel:
    return DataModel()


@pytest.fixture
def viewer(qtbot: QtBot, model: DataModel) -> NodeDataViewer:
    viewer = NodeDataViewer()
    qtbot.addWidget(viewer)
    viewer.setModel(model)
    return viewer


def shown(viewer: NodeDataViewer) -> object:
    assert isinstance(viewer._editor, DisplayWidget)
    return viewer._editor._cached_data


def test_no_editor_without_a_current_node(viewer: NodeDataViewer) -> None:
    assert viewer._editor is None
    assert not viewer._placeholder.isHidden()


def test_editor_is_created_for_the_current_node(viewer: NodeDataViewer, model: DataModel) -> None:
    first, _ = model.nodes()
    viewer.selectionModel().setCurrentNode(first)
    assert shown(viewer) == f"{first}/0"
    assert viewer._placeholder.isHidden()


def test_changing_the_node_destroys_the_old_editor(
    qtbot: QtBot, viewer: NodeDataViewer, model: DataModel,
) -> None:
    first, second = model.nodes()
    viewer.selectionModel().setCurrentNode(first)
    old = viewer._editor
    viewer.selectionModel().setCurrentNode(second)

    assert viewer._editor is not old
    assert shown(viewer) == f"{second}/0"
    qtbot.waitUntil(lambda: not isValid(old))


def test_changing_the_column_rebuilds_the_editor(viewer: NodeDataViewer, model: DataModel) -> None:
    first, _ = model.nodes()
    viewer.selectionModel().setCurrentNode(first)
    old = viewer._editor
    viewer.setDisplayColumn(1)

    assert viewer._editor is not old
    assert shown(viewer) == f"{first}/1"


def test_data_change_on_the_display_column_updates_the_same_editor(
    viewer: NodeDataViewer, model: DataModel,
) -> None:
    first, second = model.nodes()
    viewer.selectionModel().setCurrentNode(first)
    editor = viewer._editor

    model.setValue(first, 1, "other column")
    model.setValue(second, 0, "other node")
    assert shown(viewer) == f"{first}/0"

    model.setValue(first, 0, "changed")
    assert viewer._editor is editor
    assert shown(viewer) == "changed"


def test_clearing_the_current_node_restores_the_placeholder(
    viewer: NodeDataViewer, model: DataModel,
) -> None:
    first, _ = model.nodes()
    viewer.selectionModel().setCurrentNode(first)
    viewer.selectionModel().setCurrentNode(None)
    assert viewer._editor is None
    assert not viewer._placeholder.isHidden()


class RecordingDelegate(NodeDataViewerDelegate):
    def __init__(self) -> None:
        super().__init__()
        self.created: list[DisplayWidget] = []
        self.destroyed: list[QWidget] = []

    def createEditor(self, parent, model, node, column):
        editor = super().createEditor(parent, model, node, column)
        self.created.append(editor)
        return editor

    def setEditorData(self, editor, model, node, column):
        editor.display(f"custom {node}/{column}")

    def destroyEditor(self, editor) -> None:
        self.destroyed.append(editor)
        super().destroyEditor(editor)


def test_set_delegate_replaces_the_editor_and_uses_the_new_delegate(
    viewer: NodeDataViewer, model: DataModel,
) -> None:
    first, _ = model.nodes()
    default = viewer.delegate()
    viewer.selectionModel().setCurrentNode(first)
    old_editor = viewer._editor

    delegate = RecordingDelegate()
    viewer.setDelegate(delegate)

    assert viewer.delegate() is delegate
    assert viewer._editor is not old_editor
    assert delegate.created == [viewer._editor]
    assert shown(viewer) == f"custom {first}/0"
    assert viewer.delegate() is not default


def test_set_delegate_lets_the_old_delegate_destroy_its_editor(
    viewer: NodeDataViewer, model: DataModel,
) -> None:
    first, second = model.nodes()
    first_delegate = RecordingDelegate()
    viewer.setDelegate(first_delegate)
    viewer.selectionModel().setCurrentNode(first)
    editor = viewer._editor

    viewer.setDelegate(RecordingDelegate())
    assert first_delegate.destroyed == [editor]

    # Later changes no longer involve the replaced delegate.
    viewer.selectionModel().setCurrentNode(second)
    assert first_delegate.destroyed == [editor]
    assert first_delegate.created == [editor]
