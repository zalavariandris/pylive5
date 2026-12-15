from functools import partial

from qtpy.QtCore import QObject, QPointF, Property, QRectF, QSignalBlocker, Qt, Signal
from qtpy.QtGui import QPen, QPolygonF
from qtpy.QtWidgets import QGraphicsPolygonItem

from .imagecanvas import ImageCanvas, PointGizmoItem
from .points_editor import Points


class CornerPinGizmo(QObject):
    """Edit four normalized points, with (-1, 1) at the image's top left."""

    cornersChanged = Signal(object)

    def __init__(self, canvas: ImageCanvas) -> None:
        super().__init__(canvas)
        self._corners: Points = ((-1.0, 1.0), (1.0, 1.0), (1.0, -1.0), (-1.0, -1.0))
        self._visible = True
        self._outline = QGraphicsPolygonItem()
        self._outline.setPen(QPen(Qt.GlobalColor.white, 0, Qt.PenStyle.DashLine))
        # Only the handles accept presses. Dragging elsewhere still pans the canvas.
        self._outline.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._points = [PointGizmoItem(QPointF()) for _ in self._corners]
        for index, point in enumerate(self._points):
            point.setParentItem(self._outline)
            point.pointChanged.connect(partial(self._pointMoved, index))

        canvas.add_gizmo(self._outline)
        canvas.imageRectChanged.connect(self._setImageRect)
        self._setImageRect(canvas.image_rect())

    def setVisible(self, visible: bool) -> None:
        self._visible = visible
        self._outline.setVisible(visible and not self._rect.isEmpty())

    def _setImageRect(self, rect: QRectF) -> None:
        self._rect = rect
        self.setVisible(self._visible)
        self._positionPoints()

    def _positionPoints(self) -> None:
        rect = self._rect
        for point, (x, y) in zip(self._points, self._corners, strict=True):
            with QSignalBlocker(point):
                point.setPoint(QPointF(
                    rect.left() + (1 + x) * rect.width() / 2,
                    rect.top() + (1 - y) * rect.height() / 2,
                ))
        self._updateOutline()

    def _updateOutline(self) -> None:
        self._outline.setPolygon(QPolygonF([point.getPoint() for point in self._points]))

    def _pointMoved(self, index: int, position: QPointF) -> None:
        rect = self._rect
        if rect.isEmpty():
            return
        corners = list(self._corners)
        corners[index] = (
            2 * (position.x() - rect.left()) / rect.width() - 1,
            1 - 2 * (position.y() - rect.top()) / rect.height(),
        )
        self._corners = tuple(corners)
        self._updateOutline()
        self.cornersChanged.emit(self._corners)

    def getCorners(self) -> Points:
        return self._corners

    def setCorners(self, corners: Points) -> None:
        if len(corners) != 4:
            raise ValueError("A corner pin requires four points")
        if corners == self._corners:
            return
        self._corners = corners
        self._positionPoints()
        self.cornersChanged.emit(self._corners)

    corners = Property(object, getCorners, setCorners, notify=cornersChanged, user=True)
