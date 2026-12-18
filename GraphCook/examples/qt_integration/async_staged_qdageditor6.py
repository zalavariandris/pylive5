
from typing import Callable, Iterable, Self, TypeGuard, TypedDict, Any, cast

import traceback
import threading
import os
import pathlib
import shutil
import subprocess
import sys
import json


#################
# import engine #
#################

from graphcook.engine.staged_observable_engine4 import (
    EMPTY,
    ExecutionSession,
    
    NodeId,
    Link,
    OperatorHandle, 
    InletSignature, 
    OperatorSignature,
    SourceLocation,

    NodeStatus,
    SucceededStatus, 
    FailedStatus, 
    DirtyStatus, 
    RunningStatus,

    StagedGraphExecutorStrategy
)
from graphcook.operators.paint_rasterizer import capture_stroke
from fxgui.fxwidgets import FXTimelineSlider



#########################
# import gui components #
#########################

from qtpy.QtWidgets import QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton, QSizePolicy, QSpinBox
from qtpy.QtGui import QColor, QContextMenuEvent, QDesktopServices, QPainterPath, QPen
from qtpy.QtCore import QMimeData, QUrl
from qtpy.QtWidgets import QListView, QPlainTextEdit, QSplitter, QStatusBar, QVBoxLayout, QVBoxLayout, QWidget, QWidgetAction
from qtpy.QtCore import QAbstractListModel, QObject, QPointF, QSettings, QSignalBlocker, QSize
from qtpy.QtCore import Qt, QAbstractListModel, QModelIndex, Signal, Slot
from qtpy.QtWidgets import QWidget, QVBoxLayout, QPlainTextEdit, QStatusBar, QSplitter, QListView
from qtpy.QtGui import QAction

from myqtx.selection_dialog_view import SelectionDialog
from myqtx.widgets import DisplayWidget, ImageCanvas
from myqtx.widgets.corner_pin_gizmo import CornerPinGizmo
import numpy as np
from myqtx.widgets.imagecanvas import PaintGizmo, PointGizmoItem
from myqtx.widgets.points_editor import Point2D, Points, PointsEditor
from myqtx.widgets.abstract_document_window import (
    AbstractDocumentWindow
)

from QtScriptEditorAdvanced import ScriptEditAdvanced

from qdageditor5.core.inspector_roles import InspectorRoles
from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_inspector_delegate import NodeInspectorDelegate
from qdageditor5.views.node_data_viewer import NodeDataViewer
from qdageditor5.views.node_data_viewer import NodeDataViewerDelegate
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)


################
# import utils #
################

from unique_names_generator import get_random_name

# Setup threading


from types import TracebackType

def _die_on_unhandled_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> None:
    traceback.print_exception(exc_type, exc_value, exc_traceback)
    sys.stderr.flush()
    os._exit(1)

def _die_on_thread_exception(args: threading.ExceptHookArgs) -> None:
    _die_on_unhandled_exception(
        args.exc_type,
        args.exc_value,
        args.exc_traceback,
    )
threading.excepthook = _die_on_thread_exception
# threading.excepthook = lambda args: print("THREAD DIED:", args.exc_type.__name__, args.exc_value)
sys.excepthook = _die_on_unhandled_exception


##########
# Models #
##########
class OperatorCatalogModel(QAbstractListModel):
    # Qt delivers worker notifications on the receiver's GUI thread without polling.
    _catalog_changed = Signal()

    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session

        session.events.operators_changed.connect(
            lambda added, removed, updated: self._catalog_changed.emit())
        self._catalog_changed.connect(self._reset)

        self._operator_indexes: list[OperatorHandle] = [handle for handle in self._session.operators()]

    def _reset(self) -> None:
        self.beginResetModel()
        self._operator_indexes = list(self._session.operators())
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return len(self._operator_indexes)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._operator_indexes)):
            return None
        
        match role:
            case Qt.ItemDataRole.DisplayRole:
                handle = self._operator_indexes[index.row()]
                return str(handle.name)
            
            case Qt.ItemDataRole.EditRole:
                handle = self._operator_indexes[index.row()]
                return handle.name
            
        return None


class SessionGraphModel(AbstractDAGModel):
    node_status_changed = Signal(object)
    _attributes_changed = Signal(object)
    _operators_changed = Signal(object)

    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        self._session.events.node_status_changed.connect(
            lambda nodes: self.node_status_changed.emit(nodes))
        self.node_status_changed.connect(self._on_node_statuses_changed)
        self._session.events.attributes_changed.connect(
            lambda nodes: self._attributes_changed.emit(nodes))
        self._attributes_changed.connect(self._on_attributes_changed)
        self._session.events.operators_changed.connect(
            lambda added, removed, updated: self._operators_changed.emit(added | removed | updated))
        self._operators_changed.connect(self._on_operators_changed)

    @Slot(object)
    def _on_attributes_changed(self, nodes: frozenset[NodeId]) -> None:
        for node in nodes.intersection(self._session.nodes()):
            name = self._mapFromSource(node)
            self.inletDataChanged.emit(name, tuple(self.inlets(name)), [])

    @Slot(object)
    def _on_operators_changed(self, operators: frozenset[OperatorHandle]) -> None:
        for node in self._session.nodes_using(*operators):
            self.inletsReset.emit(self._mapFromSource(node))

    # Adapter
    def _mapFromSource(self, node_id: NodeId) -> NodeName:
        return str(node_id.id)

    def _mapToSource(self, node_name: NodeName) -> NodeId:
        return NodeId(str(node_name))

    def _mapLinkToSource(self, link: Link[NodeId]) -> DirectionalLinkId:
        return (
            self._mapFromSource(link.source),
            "out",
            self._mapFromSource(link.target),
            link.inlet,
        )

    def _on_node_statuses_changed(self, changed: frozenset[NodeId]) -> None:
        # A node may have been removed while this notification was queued.
        changed = changed.intersection(self._session.nodes())
        if not changed:
            return
        self.nodesDataChanged.emit(
            [self._mapFromSource(node_id) for node_id in changed], 
            [1], 
            []
        )

    # READ
    def nodes(self) -> Iterable[NodeName]:
        return tuple(self._mapFromSource(node_id) for node_id in self._session.nodes())

    def operatorSource(self, node: NodeName) -> SourceLocation | None:
        handle = self._session.operator_of(self._mapToSource(node))
        if handle is None:
            return None
        signature = self._session.operator_signature(handle)
        return signature.source_location if signature is not None else None

    def nodeColumnCount(self, node: NodeName) -> int:
        return 2

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        handle = self._session.operator_of(node_id)
                        if handle is None:
                            return "<No Op>"
                        return handle.name
            case 1:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        match status:
                            case SucceededStatus() as success:
                                if success.duration_seconds is None:
                                    return "Cached"
                                return f"{1000 * success.duration_seconds:.1f} ms"
                            case RunningStatus() as running:
                                return f"🧠..."
                            case FailedStatus() as failure:
                                return f"💥{failure.reason}"
                            case DirtyStatus():
                                return "🕸️"
                            case None:
                                return "<No Status>"

                    case Qt.ItemDataRole.ForegroundRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        match status:
                            case SucceededStatus():
                                return None
                            case RunningStatus():
                                return QColor(Qt.GlobalColor.yellow)
                            case FailedStatus():
                                return QColor(Qt.GlobalColor.red)
                            case None:
                                return None
                    
                    case Qt.ItemDataRole.EditRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        return status
            case _:
                return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        node_id = self._mapToSource(node)
        input_inlets = self._session.attributes(node_id)
        linked_inlets = [
            link.inlet for link
            in self._session.links(node_id)
            if self._mapFromSource(link.target) == node
        ]

        signatures: dict[OperatorHandle, OperatorSignature] = {
            op: self._session.operator_signature(op)
            for op in self._session.operators()
        }

        handle = self._session.operator_of(node_id)
        if handle:
            signature = signatures.get(handle)
            declared_inlets = signature.inlets if signature is not None else {}
        else:
            declared_inlets = {}
        yield from dict.fromkeys((*declared_inlets, *input_inlets, *linked_inlets))

    def inletData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        attributes = list(self._session.attributes(self._mapToSource(node)))
        handle = self._session.operator_of(self._mapToSource(node))
        node_id = self._mapToSource(node)
        match role:
            case Qt.ItemDataRole.DisplayRole:
                try:
                    return f"{self._session.attribute(node_id, str(inlet))}"
                except Exception:
                    return self.EMPTY
            
            case Qt.ItemDataRole.EditRole:
                if inlet in attributes:
                    try:
                        return self._session.attribute(node_id, str(inlet))
                    except Exception:
                        return self.EMPTY
                    
                elif signature:=self._session.operator_signature(handle):
                    if str(inlet) not in signature.inlets:
                        return
                    
                    inlet_signature: InletSignature = signature.inlets[str(inlet)]

                    if inlet_signature.default!=EMPTY:
                        return inlet_signature.default
                    
                    if annotation:=inlet_signature.annotation:
                        if isinstance(annotation, str):
                            try:
                                annotation = eval(annotation)
                            except Exception:
                                return self.EMPTY
                        try:
                            return annotation()
                        
                        except Exception:
                            print(f"Failed to instantiate annotation for inlet {inlet!r}: {annotation!r}")
                            return self.EMPTY

            case InspectorRoles.EditTypeRole:
                signature = self._session.operator_signature(handle)
                if signature is None:
                    return None
                inlet_signature = signature.inlets.get(str(inlet))
                if inlet_signature is None:
                    return None
                return inlet_signature.annotation

            case InspectorRoles.DefaultValueRole:
                signature = self._session.operator_signature(handle)
                if signature is None:
                    return EMPTY
                inlet_signature = signature.inlets.get(str(inlet))
                if inlet_signature is None:
                    return EMPTY
                return inlet_signature.default

            case _:
                return None

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ['out']

    def outletData(self, node: NodeName, outlet: OutletName, role:int) -> Any:
        return None

    def inLinks(self, target_node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        for link in self._session.links(self._mapToSource(target_node)):
            if self._mapFromSource(link.target) == target_node and link.inlet == inlet:
                yield self._mapLinkToSource(link)

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        if outlet != "out":
            return
        for link in self._session.links(self._mapToSource(source_node)):
            src, dst, inlet = link.source, link.target, link.inlet
            if self._mapFromSource(src) == source_node:
                yield self._mapLinkToSource(link)

    def links(self) -> Iterable[DirectionalLinkId]:
        for link in self._session.links():
            yield self._mapLinkToSource(link)

    # File drops
    def mimeTypes(self) -> list[str]:
        return ["text/uri-list"]

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction

    @staticmethod
    def _imagePaths(data: QMimeData) -> Iterable[pathlib.Path]:
        extensions = {".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".bmp", ".webp"}
        for url in data.urls():
            if url.isLocalFile():
                path = pathlib.Path(url.toLocalFile())
                if path.suffix.lower() in extensions and path.is_file():
                    yield path

    def canDropMimeData(
        self, data: QMimeData, action: Qt.DropAction, node: NodeName | None,
    ) -> bool:
        return action == Qt.DropAction.CopyAction and any(self._imagePaths(data))

    def dropMimeData(
        self, data: QMimeData, action: Qt.DropAction, node: NodeName | None,
    ) -> bool:
        if action != Qt.DropAction.CopyAction:
            return False
        added = False
        for path in self._imagePaths(data):
            reader = self.addNode(OperatorHandle("Read"))
            self.setInletData(reader, "path", path, Qt.ItemDataRole.EditRole)
            added = True
        return added

    # CREATE
    def addNode(self, handle: OperatorHandle) -> NodeName:
        # generate a unique node id for the new node
        node_id = NodeId(get_random_name())
        while node_id in self._session.nodes():
            node_id = NodeId(get_random_name())

        node_name = self._mapFromSource(node_id)

        self._beginAddNodes([node_name])
        self._session.add_node(node_id, handle)
        self._endAddNodes()
        return node_name

    def addLink(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> bool:
        source_id = self._mapToSource(source)
        target_id = self._mapToSource(target)
        if not self._session.can_add_link(source_id, target_id, str(inlet)):
            return False
        self._beginAddLinks([(source, outlet, target, inlet)])
        self._session.add_link(source_id, target_id, str(inlet))
        self._endAddLinks()
        return True

    # UPDATE
    def setInletData(self, node: NodeName, inlet: InletName, value: Any, role:int=Qt.ItemDataRole.EditRole) -> bool:
        if role != Qt.ItemDataRole.EditRole:
            return False

        node_id = self._mapToSource(node)

        if value is self.EMPTY:
            self._session.unset_attribute(node_id, inlet)
        else:

            self._session.set_attribute(
                node_id,
                inlet, 
                value
            )

        return True

    # DELETE
    def removeNodes(self, nodes: Iterable[NodeName]) -> bool:
        nodes = tuple(dict.fromkeys(nodes))
        if not nodes:
            return True
        node_ids = tuple(self._mapToSource(node) for node in nodes)
        existing_nodes = set(self._session.nodes())
        for node_id in node_ids:
            if node_id not in existing_nodes:
                raise KeyError(node_id)

        removed_nodes = set(nodes)
        self.removeLinks(
            link for link in self.links()
            if link[0] in removed_nodes or link[2] in removed_nodes
        )

        self._beginRemoveNodes(nodes)
        for node_id in node_ids:
            self._session.remove_node(node_id)
        self._endRemoveNodes()
        return True

    def removeLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        links = tuple(dict.fromkeys(links))
        if not links:
            return True
        previous_inlets = {dst: tuple(self.inlets(dst)) for _, _, dst, _ in links}

        self._beginRemoveLinks(links)
        for src, outlet, dst, inlet in links:
            self._session.remove_link(
                self._mapToSource(src), self._mapToSource(dst), cast(str, inlet)
            )
        self._endRemoveLinks()
        for node, inlets in previous_inlets.items():
            if tuple(self.inlets(node)) != inlets:
                self.inletsReset.emit(node)
        return True


#########
# Views #
#########
class ScriptView(QWidget):
    _status_changed = Signal(object)
    _script_changed = Signal(str)

    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session
        self._session.events.script_changed.connect(
            lambda script: self._script_changed.emit(script))
        self._script_changed.connect(self.on_script_changed)

        self._editor_widget = ScriptEditAdvanced(parent=self)
        self._editor_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._editor_widget.setPlainText(self._session.get_script())
        self._editor_widget.textChanged.connect(self.on_editor_text_changed)

        self._session.events.script_status_changed.connect(
            lambda status: self._status_changed.emit(status))
        self._status_changed.connect(self.on_script_status_changed)
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter()
        splitter.addWidget(self._editor_widget)
        
        self._cataloge_model = OperatorCatalogModel(session=session)
        self._operator_list_view = QListView()
        self._operator_list_view.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self._operator_list_view.setSizeAdjustPolicy(QListView.SizeAdjustPolicy.AdjustToContents)
        self._operator_list_view.setModel(self._cataloge_model)
        splitter.addWidget(self._operator_list_view)
        splitter.setStretchFactor(0, 1)   # editor takes the extra space
        splitter.setStretchFactor(1, 0)   # list stays at its preferred size
        
        main_layout.addWidget(splitter)
        mark_dirty_button = QPushButton("Mark Script Dirty", parent=self)
        mark_dirty_button.clicked.connect(
            lambda: self._session.mark_script_dirty()
        )
        main_layout.addWidget(mark_dirty_button)
        
        self.statusbar = QStatusBar(parent=self)
        self.statusbar.setSizeGripEnabled(False)
        self.statusbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        main_layout.addWidget(self.statusbar)

        self.setLayout(main_layout)


    def on_script_status_changed(self, new_status):
        # A queued notification may describe an older edit. Read current state.
        new_status = self._session.get_script_status()
        print(new_status)
        match new_status:
            case DirtyStatus():
                self.statusbar.setStyleSheet("")
                self.statusbar.clearMessage()
            case SucceededStatus() as success:
                self.statusbar.setStyleSheet("")
                self.statusbar.showMessage(f"Script compiled in {success.duration_seconds}s")
            case FailedStatus() as failure:
                self.statusbar.setStyleSheet(
                    "QStatusBar { color: red; }"
                )
                self.statusbar.showMessage(f"{failure.reason}")

    def on_editor_text_changed(self):
        if self._session.get_script() == self._editor_widget.toPlainText():
            return
        self._session.set_script(self._editor_widget.toPlainText())

    def on_script_changed(self, new_script:str):
        if self._editor_widget.toPlainText() == self._session.get_script():
            return
        self._editor_widget.blockSignals(True)
        self._editor_widget.setPlainText(self._session.get_script())
        self._editor_widget.blockSignals(False)


def _is_point(value: object) -> TypeGuard[Point2D]:
    return (
        isinstance(value, tuple)
        and len(value) == 2
        and all(isinstance(coord, (int, float)) for coord in value)
    )


def _is_corners(value: object) -> TypeGuard[Points]:
    return (
        isinstance(value, tuple)
        and len(value) == 4
        and all(_is_point(point) for point in value)
    )


class PaintEditor(QWidget):
    """Preview mouse paths locally and publish one stroke per release."""

    def __init__(
        self, model: AbstractDAGModel, node: NodeName, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._model = model
        self._node = node
        self._canvas = ImageCanvas(self)
        self._gizmo = PaintGizmo(self._canvas)
        self._gizmo.strokeCaptured.connect(self.commitStroke)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._canvas)

    def setImage(self, image: np.ndarray) -> None:
        previous = self._canvas.image_rect()
        self._canvas.set_image(image)
        if not previous.isEmpty() and previous != self._canvas.image_rect():
            self._canvas.fit_image()
        self._gizmo.clearPreview()
        self._gizmo.setVisible(not any(self._model.inLinks(self._node, "strokes")))

    def commitStroke(self, path: QPainterPath, pen: QPen) -> None:
        rect = self._canvas.image_rect()
        if rect.isEmpty() or any(self._model.inLinks(self._node, "strokes")):
            return
        role = Qt.ItemDataRole.EditRole
        strokes = self._model.inletData(self._node, "strokes", role)
        stroke = capture_stroke(path, pen, int(rect.width()), int(rect.height()))
        self._model.setInletData(self._node, "strokes", (*strokes, stroke), role)


class EagerNodeDataViewerDelegate(NodeDataViewerDelegate):
    """Creates, fills and destroys the editor that displays a node's data."""

    def createEditor(
        self, parent: QWidget | None, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> QWidget:
        print("Creating editor for node:", node)
        match model.nodeData(node, 0, Qt.ItemDataRole.DisplayRole):
            case "Paint":
                return PaintEditor(model, node, parent)
            case _:
                return DisplayWidget(parent)

    def setEditorData(
        self, editor: QWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        status = model.nodeData(node, column, Qt.ItemDataRole.EditRole)
        if isinstance(editor, PaintEditor):
            if isinstance(status, SucceededStatus):
                editor.setImage(status.value)
            return

        assert isinstance(editor, DisplayWidget)
        match status:
            case SucceededStatus() as success:
                try:
                    editor.display(success.value)
                except Exception as e:
                    editor.display(f"{e}")

            case DirtyStatus():
                pass # keep the current display as is

            case RunningStatus() if (
                isinstance(editor.currentWidget(), ImageCanvas)
                and model.nodeData(node, 0) in ("CornerPin", "Transform")
            ):
                # Keep the mouse grab while a drag triggers a new render.
                pass

            case FailedStatus() as failed:
                editor.display(failed.reason)

            case _:
                editor.display(f"{status!r}")

        # A change in the inspector invalidates the node before its next frame is ready.
        self.setGizmoData(editor, model, node, column)

    def setGizmoData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        canvas = editor.currentWidget()
        if not isinstance(canvas, ImageCanvas):
            return

        if model.nodeData(node, 0) == "Transform":
            handle = canvas.findChild(PointGizmoItem, "transformPosition")
            pos = model.inletData(node, "pos", Qt.ItemDataRole.EditRole)
            rect = canvas.image_rect()
            if rect.isEmpty() or not _is_point(pos) or any(model.inLinks(node, "pos")):
                if handle is not None:
                    handle.hide()
                return

            if handle is None:
                handle = PointGizmoItem(QPointF())
                handle.setObjectName("transformPosition")
                handle.setParent(canvas)
                canvas.add_gizmo(handle)
                handle.pointChanged.connect(
                    lambda _: self.setModelData(editor, model, node, column)
                )
            x, y = pos
            with QSignalBlocker(handle):
                handle.setPoint(rect.center() + QPointF(x * rect.width() / 2, -y * rect.height() / 2))
            handle.show()
            return

        gizmo = canvas.findChild(CornerPinGizmo)
        corners = None
        if model.nodeData(node, 0) == "CornerPin" and not any(model.inLinks(node, "corners")):
            corners = model.inletData(node, "corners", Qt.ItemDataRole.EditRole)
        if not _is_corners(corners):
            if gizmo is not None:
                gizmo.setVisible(False)
            return

        if gizmo is None:
            gizmo = CornerPinGizmo(canvas)
            gizmo.cornersChanged.connect(
                lambda _: self.setModelData(editor, model, node, column)
            )
        with QSignalBlocker(gizmo):
            gizmo.setCorners(corners)
        gizmo.setVisible(True)

    def setModelData(
        self, editor: QWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        if not isinstance(editor, DisplayWidget):
            return
        canvas = editor.currentWidget()
        if not isinstance(canvas, ImageCanvas):
            return
        if model.nodeData(node, 0) == "Transform":
            handle = canvas.findChild(PointGizmoItem, "transformPosition")
            rect = canvas.image_rect()
            if handle is None or rect.isEmpty() or any(model.inLinks(node, "pos")):
                return
            delta = handle.getPoint() - rect.center()
            pos = (2 * delta.x() / rect.width(), -2 * delta.y() / rect.height())
            model.setInletData(node, "pos", pos, Qt.ItemDataRole.EditRole)
            return

        gizmo = canvas.findChild(CornerPinGizmo)
        if gizmo is not None and not any(model.inLinks(node, "corners")):
            model.setInletData(node, "corners", gizmo.getCorners(), Qt.ItemDataRole.EditRole)

    def destroyEditor(self, editor: QWidget) -> None:
        editor.setParent(None)  # leave the layout at once, deleteLater is deferred
        editor.deleteLater()


class StagedInspectorDelegate(NodeInspectorDelegate):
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


class NodeActionsPanel(QWidget):
    """Call public operator actions normally; observe explicitly submitted work."""
    _refresh_requested = Signal()
    _started = Signal(object, str)
    _progress = Signal(object, str, object)
    _finished = Signal(object, str, object)

    def __init__(self, session: ExecutionSession, parent: QWidget) -> None:
        super().__init__(parent)
        self._session = session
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
        session.events.current_node_changed.connect(self._refresh_requested.emit)
        session.events.script_status_changed.connect(lambda _: self._refresh_requested.emit())
        session.events.operator_instances_changed.connect(lambda _: self._refresh_requested.emit())
        session.events.action_started.connect(self._started.emit)
        session.events.action_progress.connect(self._progress.emit)
        session.events.action_finished.connect(self._finished.emit)
        self._refresh()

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



_SUBLIME_ACTION_TEXT = "Open Operator Source in Sublime Text"


def _open_in_sublime(parent: QWidget, location: SourceLocation) -> None:
    executable = shutil.which("subl")
    if executable is None and sys.platform == "win32":
        program_files = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        executable = shutil.which(str(program_files / "Sublime Text" / "subl.exe"))

    try:
        if executable is None:
            raise FileNotFoundError("Could not find Sublime Text. Add subl to your PATH.")
        if not location.path.is_file():
            raise FileNotFoundError(f"Source file no longer exists: {location.path}")
        subprocess.Popen(
            [executable, f"{location.path}:{location.line}"],
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as exc:
        QMessageBox.warning(parent, _SUBLIME_ACTION_TEXT, str(exc))


class NodeGraphWithInspectorView(GraphViewWithInspector):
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
            window = self.window()
            if isinstance(window, MainWindow):
                has_source = window._current_operator_source() is not None
                sublime = menu.addAction(_SUBLIME_ACTION_TEXT)
                sublime.setEnabled(has_source)
                sublime.triggered.connect(window.openOperatorSourceInSublime)
                reveal = menu.addAction("Reveal Operator Source")
                reveal.setEnabled(has_source)
                reveal.triggered.connect(window.revealOperatorSource)
                menu.addSeparator()
            elif isinstance(self._model, SessionGraphModel):
                location = self._model.operatorSource(node)
                sublime = menu.addAction(_SUBLIME_ACTION_TEXT)
                sublime.setEnabled(location is not None)
                if location is not None:
                    sublime.triggered.connect(lambda: _open_in_sublime(self, location))
                menu.addSeparator()
            menu.addAction(self._center_nodes_action)
            menu.addSeparator()
            count = len(selection.selectedNodes())
            self.deleteNodeAction.setText("Delete Node" if count == 1 else f"Delete {count} Nodes")
            menu.addAction(self.deleteNodeAction)
            event.accept()
            menu.exec(global_pos)
        finally:
            menu.deleteLater()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.deleteNodeAction = QAction("Delete Node", self)
        self.deleteNodeAction.setShortcut("Delete")
        self.deleteNodeAction.triggered.connect(self.deleteSelectedNodes)
        self.addAction(self.deleteNodeAction)

    def deleteSelectedNodes(self) -> None:
        selection = self.selectionModel()
        if self._model is not None and selection is not None:
            self._model.removeNodes(selection.selectedNodes())


class EngineView(QWidget):
    _cache_refresh_requested = Signal()
    _context_changed = Signal()

    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        
        main_layout = QVBoxLayout(self)
        margins = main_layout.contentsMargins()
        margins.setTop(0)
        main_layout.setContentsMargins(margins)
        self.setLayout(main_layout)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(splitter)
        self._timeslider = FXTimelineSlider(start_frame=1, end_frame=100)
        self._timeslider.set_frame(session.context())
        self._timeslider.frame_changed.connect(session.set_context)
        self._context_changed.connect(self._refresh_context)
        session.events.context_changed.connect(lambda _: self._context_changed.emit())
        self._cache_refresh_requested.connect(self._refresh_cached_frames)
        session.events.cached_frames_changed.connect(self._request_cache_refresh)
        session.events.current_node_changed.connect(self._request_cache_refresh)
        self._refresh_cached_frames()
        
        main_layout.addWidget(self._timeslider)

        self._script_view = ScriptView(session=session)
    
        splitter.addWidget(self._script_view)

        self._graphmodel:SessionGraphModel = SessionGraphModel(session=session)
        self._selection = GraphSelectionModel(self._graphmodel)
        self._selection.currentNodeChanged.connect(self._on_current_node_changed)
        self._graphview = NodeGraphWithInspectorView()

        self._graphview.setModel(self._graphmodel)
        self._graphview.setSelectionModel(self._selection)
        inspector = self._graphview.inspector
        inspector._delegate = StagedInspectorDelegate(inspector)
        inspector_layout = cast(QVBoxLayout, inspector.layout())
        inspector_layout.insertWidget(
            inspector_layout.count() - 1, NodeActionsPanel(session, inspector),
        )
        self._graphview.nodeRequested.connect(self.open_new_node_dialog)
        self._graphview.linkRequested.connect(self._add_link)
        
        splitter.addWidget(self._graphview)
        # execution_strategy_label = QLabel(f"{self._session._executor.__class__.__name__}")
        # execution_strategy_label.setStyleSheet("""
        # color: rgba(0, 100, 170, 0.5);
        # """)
        # execution_strategy_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        # execution_strategy_label.setParent(self._graphview)
        
        self._node_data_viewer = NodeDataViewer()
        self._node_data_viewer.setDelegate(EagerNodeDataViewerDelegate())
        
        self._node_data_viewer.setDisplayColumn(1)
        self._node_data_viewer.setModel(self._graphmodel)
        self._node_data_viewer.setSelectionModel(self._selection)
        splitter.addWidget(self._node_data_viewer)

        splitter.setSizes([1000, 1000, 1000])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 3)


    @Slot()
    def _refresh_context(self) -> None:
        self._timeslider.set_frame(self._session.context(), emit=False)

    def _request_cache_refresh(self) -> None:
        # Session notifications may arrive on the execution thread.
        self._cache_refresh_requested.emit()

    @Slot()
    def _refresh_cached_frames(self) -> None:
        node = self._session.current_node()
        frames = self._session.cached_context(node) if node is not None else frozenset()
        self._timeslider.set_marker_frames(
            "cache", 
            frames, 
            color="feedback_success_foreground", 
            style="strip"
        )

    def _on_current_node_changed(
        self,
        node_name: NodeName | None,
        previous: NodeName | None,
    ) -> None:
        node_id = (
            self._graphmodel._mapToSource(node_name)
            if node_name is not None
            else None
        )
        self._session.set_current_node(node_id)

    def open_new_node_dialog(self, scene_pos: QPointF, source: object) -> None:
        session = self._session
        if session is None:
            return
        operators_model = self._script_view._cataloge_model
        dialog = SelectionDialog(operators_model, self)
        try:
            if (
                dialog.exec() == SelectionDialog.DialogCode.Accepted
                and self._session is session
            ):
                selected_index = dialog.selected_index()
                operator_name = selected_index.data(Qt.ItemDataRole.EditRole)
                assert isinstance(operator_name, str)
                operator_handle = OperatorHandle(operator_name)
                new_node = self._graphmodel.addNode(operator_handle)
                self._graphview.setNodePosition(new_node, scene_pos)
        finally:
            dialog.deleteLater()

    def _add_link(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        self._graphmodel.addLink(source, outlet, target, inlet)

import base64
import io
import zlib
def json_encode(value):
    if isinstance(value, pathlib.Path):
        return {
            "__type__": "Path",
            "value": str(value),
        }

    if isinstance(value, tuple):
        return {
            "__type__": "tuple",
            "value": [json_encode(v) for v in value],
        }

    if isinstance(value, list):
        return [json_encode(v) for v in value]

    if isinstance(value, dict):
        return {k: json_encode(v) for k, v in value.items()}

    if isinstance(value, np.ndarray):
        buffer = io.BytesIO()
        np.save(buffer, value, allow_pickle=False)

        compressed = zlib.compress(buffer.getvalue())

        return {
            "__type__": "ndarray",
            "value": base64.b64encode(compressed).decode("ascii"),
        }

    if value is None or isinstance(value, (str, int, float, bool)):
        return value

    raise TypeError(
        f"{type(value).__name__} is not JSON serializable"
    )


def json_decode(value):
    match value.get("__type__"):
        case "Path":
            return pathlib.Path(value["value"])

        case "tuple":
            return tuple(value["value"])

        case "ndarray":
            compressed = base64.b64decode(value["value"], validate=True)
            data = zlib.decompress(compressed)

            return np.lib.format.read_array(
                io.BytesIO(data),
                allow_pickle=False,
            )

        case _:
            return value


class MainWindow(AbstractDocumentWindow[ExecutionSession],):
        file_filter = "GraphCook documents (*.cook.json)"

        def _setup_menu(self) -> None:
            super()._setup_menu()
            edit_menu = self.menuBar().addMenu("Edit")
            mark_dirty = edit_menu.addAction("Mark Script Dirty")
            mark_dirty.triggered.connect(self.markScriptDirty)
            reveal = edit_menu.addAction("Reveal Operator Source")
            reveal.triggered.connect(self.revealOperatorSource)
            sublime = edit_menu.addAction(_SUBLIME_ACTION_TEXT)
            sublime.setShortcut('F12')
            sublime.triggered.connect(self.openOperatorSourceInSublime)

            def update_actions() -> None:
                mark_dirty.setEnabled(self.activeDocument() is not None)
                has_source = self._current_operator_source() is not None
                reveal.setEnabled(has_source)
                sublime.setEnabled(has_source)

            edit_menu.aboutToShow.connect(update_actions)

        def markScriptDirty(self) -> None:
            entry = self.activeDocument()
            if entry is not None:
                entry.model.mark_script_dirty()

        def _current_operator_source(self) -> SourceLocation | None:
            entry = self.activeDocument()
            if entry is None:
                return None
            session = entry.model
            node = session.current_node()
            if node is None:
                return None
            handle = session.operator_of(node)
            if handle is None:
                return None
            signature = session.operator_signature(handle)
            return signature.source_location if signature is not None else None

        def openOperatorSourceInSublime(self) -> None:
            location = self._current_operator_source()
            if location is not None:
                _open_in_sublime(self, location)

        def revealOperatorSource(self) -> None:
            location = self._current_operator_source()
            if location is None:
                return
            path = location.path
            try:
                if not path.is_file():
                    raise FileNotFoundError(f"Source file no longer exists: {path}")
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", "/select,", str(path)])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", str(path)])
                elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
                    raise OSError(f"Could not open {path.parent}")
            except OSError as exc:
                QMessageBox.warning(self, "Reveal Operator Source", str(exc))

        def sizeHint(self) -> QSize:
            return QSize(2200, 720)

        def deserializeDocumentModel(self, content: bytes | None) -> ExecutionSession:
            if content is None:
                session = ExecutionSession(strategy=StagedGraphExecutorStrategy)
            else:
                data = json.loads(content.decode("utf-8"), object_hook=json_decode)
                session = ExecutionSession.fromdict(data)
            def mark_modified() -> None:
                print("mark modified")
                self.documentChanged.emit(session)
            # documentChanged is itself a Qt signal and relays to GUI receivers.
            session.events.script_changed.connect(mark_modified)
            session.events.nodes_changed.connect(mark_modified)
            session.events.links_changed.connect(mark_modified)
            session.events.attributes_changed.connect(mark_modified)
            return session

        def createDocumentView(self, document: ExecutionSession) -> EngineView:
            view = EngineView(session=document)
            document.start()
            return view

        def serializeDocumentModel(self, document: ExecutionSession) -> bytes:
            data = json_encode(document.asdict())

            return json.dumps(
                data,
                indent=2,
                ensure_ascii=False,
            ).encode("utf-8")

        def destroyDocumentModel(self, document: ExecutionSession) -> None:
            document.stop()

        def destroyDocumentView(self, view: QWidget) -> None:
            view.deleteLater()


if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication, QWidget
    from qasync import QEventLoop
    import sys
    import asyncio

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    settings = QSettings(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        "BABLab",
        "GraphCook",
    )
    window = MainWindow(settings)
    window.show()
    screen = window.screen()
    if screen is not None:
        print("Scale:", screen.devicePixelRatio())
        print("Available:", screen.availableGeometry())
        print("Window:", window.frameGeometry())

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()



