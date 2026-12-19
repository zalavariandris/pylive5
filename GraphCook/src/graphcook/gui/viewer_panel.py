
from qtpy.QtWidgets import QWidget, QVBoxLayout
from qtpy.QtCore import Qt, QSignalBlocker, QPointF
from qtpy.QtGui import QPainterPath, QPen
import numpy as np
from graphcook.operators.paint_rasterizer import capture_stroke
from qdageditor5.views.node_data_viewer import NodeDataViewerDelegate
from qdageditor5.views.node_data_viewer import NodeDataViewer
from ..engine.staged_observable_engine4 import (
    SucceededStatus,
    FailedStatus,
    DirtyStatus,
    RunningStatus,
)
from .utils import _is_point, _is_corners
from myqtx.widgets import DisplayWidget, ImageCanvas
from myqtx.widgets.corner_pin_gizmo import CornerPinGizmo
from myqtx.widgets.imagecanvas import PaintGizmo, PointGizmoItem

from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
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


class ChefViewerDelegate(NodeDataViewerDelegate):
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
