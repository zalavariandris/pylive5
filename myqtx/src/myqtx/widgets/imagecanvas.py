from __future__ import annotations

import numpy as np

from qtpy.QtCore import Property, QPointF, QRectF, Qt, Signal
from qtpy.QtGui import QColor, QImage, QKeyEvent, QPainter, QPalette, QPen, QPixmap, QShowEvent, QWheelEvent
from qtpy.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsScene,
    QGraphicsView,
    QStyle,
    QStyleOptionGraphicsItem,
    QWidget,
)


class PointGizmoItem(QGraphicsObject):
    """A draggable point in image coordinates with a fixed screen-size handle."""

    pointChanged = Signal(QPointF)

    def __init__(self, point: QPointF) -> None:
        super().__init__()
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.setAcceptHoverEvents(True)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setPoint(point)

    def getPoint(self) -> QPointF:
        return QPointF(self.x(), self.y())

    def setPoint(self, point: QPointF) -> None:
        self.setPos(point)

    point = Property(object, getPoint, setPoint, notify=pointChanged, user=True)

    def itemChange(
        self, change: QGraphicsItem.GraphicsItemChange, value: object,
    ) -> object:
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.pointChanged.emit(self.getPoint())
        return super().itemChange(change, value)

    def boundingRect(self) -> QRectF:
        return QRectF(-7, -7, 14, 14)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        highlighted = option.state & (
            QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Sunken
        )

        highlighted_color = option.palette.color(QPalette.ColorRole.Highlight)
        color = Qt.GlobalColor.white
        painter.setPen(color)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        R = 3
        offset = 1
        # draw shadow for contrast
        painter.setPen(QColor(0, 0, 0, 255*2//3))
        painter.drawEllipse(QRectF(-R+offset, -R+offset, 2*R, 2*R))
        painter.drawLine(QPointF(-R+offset, 0+offset), QPointF(R+offset, 0+offset))
        painter.drawLine(QPointF(0+offset, -R+offset), QPointF(0+offset, R+offset))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(highlighted_color if highlighted else color)
        painter.drawEllipse(QRectF(-R, -R, 2*R, 2*R))
        painter.drawLine(QPointF(-R, 0), QPointF(R, 0))
        painter.drawLine(QPointF(0, -R), QPointF(0, R))




class NumpyImageItem(QGraphicsItem):
    """Paint an RGBA image without constructing a QPixmap per frame.

    The cached uint8 array backs QImage's pixels. Both are owned by this item.
    Call setImage only from the GUI thread, not concurrently with painting.
    """

    def __init__(self) -> None:
        super().__init__()
        self._rect = QRectF()
        self._image = QImage()
        self._byte_buffer: np.ndarray | None = None
        self._float_buffer: np.ndarray | None = None
        self._image_owner: np.ndarray | None = None

    def boundingRect(self) -> QRectF:
        return self._rect

    def hasImage(self) -> bool:
        return not self._image.isNull()

    def clear(self) -> None:
        if not self._rect.isEmpty():
            self.prepareGeometryChange()
        self._image = QImage()
        self._rect = QRectF()
        self._image_owner = None
        self._byte_buffer = None
        self._float_buffer = None
        self.update()

    def setImage(self, data: np.ndarray | QImage | QPixmap, *, channel_axis: int = -1) -> None:
        if isinstance(data, QPixmap):
            data = data.toImage()

        if isinstance(data, QImage):
            image = data.copy()  # independent of caller's subsequent changes
            owner = None
        elif isinstance(data, np.ndarray):
            if data.ndim == 3:
                data = np.moveaxis(data, channel_axis, -1)
            if data.ndim != 3 or data.shape[2] != 4:
                raise ValueError(f'Expected RGBA data with shape (H, W, 4) got {data.shape}')
            if data.shape[0] == 0 or data.shape[1] == 0:
                raise ValueError('Image dimensions must be positive')

            if data.dtype == np.float32:
                if self._byte_buffer is None or self._byte_buffer.shape != data.shape:
                    self._byte_buffer = np.empty(data.shape, dtype=np.uint8)
                    self._float_buffer = np.empty(data.shape, dtype=np.float32)
                assert self._float_buffer is not None
                np.clip(data, 0.0, 1.0, out=self._float_buffer)
                np.multiply(self._float_buffer, 255.0, out=self._float_buffer)
                np.copyto(self._byte_buffer, self._float_buffer, casting='unsafe')
                pixels = self._byte_buffer
            elif data.dtype == np.uint8:
                # Copy into owned storage: the caller may reuse/modify data immediately.
                if self._byte_buffer is None or self._byte_buffer.shape != data.shape:
                    self._byte_buffer = np.empty(data.shape, dtype=np.uint8)
                np.copyto(self._byte_buffer, data)
                pixels = self._byte_buffer
            else:
                raise TypeError(f'Expected float32 or uint8 RGBA NumPy array, got {data.dtype}')

            height, width = pixels.shape[:2]
            owner = pixels
            image = QImage(
                pixels.data, width, height, pixels.strides[0],
                QImage.Format.Format_RGBA8888,
            )
        else:
            raise TypeError(f'Unsupported image type: {type(data)!r}')

        new_rect = QRectF(0, 0, image.width(), image.height())
        if new_rect != self._rect:
            self.prepareGeometryChange()
            self._rect = new_rect
        self._image_owner = owner
        self._image = image
        self.update()

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        if not self._image.isNull():
            painter.drawImage(self._rect, self._image)


class ImageCanvas(QGraphicsView):
    """Image view with wheel zoom, drag panning and F to fit."""

    imageRectChanged = Signal(QRectF)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self._scene.setSceneRect(-1e6, -1e6, 2e6, 2e6)
        self.setScene(self._scene)

        self._image_item = NumpyImageItem()
        self._image_item.setZValue(-1)
        self._image_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._scene.addItem(self._image_item)

        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        # ScrollHandDrag pans only when no scene item accepts the press.
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self._fit_pending = False

    def image_rect(self) -> QRectF:
        """Return the image bounds in scene coordinates, independent of pan and zoom."""
        return self._image_item.sceneBoundingRect()

    def set_image(self, data: np.ndarray | QImage | QPixmap, *, channel_axis: int = -1) -> None:
        first_image = not self._image_item.hasImage()
        previous = self.image_rect()
        self._image_item.setImage(data, channel_axis=channel_axis)
        if self.image_rect() != previous:
            self.imageRectChanged.emit(self.image_rect())
        if first_image:
            self.fit_image()

    def fit_image(self) -> None:
        if not self._image_item.hasImage():
            return
        if not self.isVisible():
            self._fit_pending = True
            return

        horizontal = self.horizontalScrollBarPolicy()
        vertical = self.verticalScrollBarPolicy()
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        try:
            self.fitInView(self._image_item, Qt.AspectRatioMode.KeepAspectRatio)
        finally:
            self.setHorizontalScrollBarPolicy(horizontal)
            self.setVerticalScrollBarPolicy(vertical)
        self._fit_pending = False

    def clear(self) -> None:
        had_image = self._image_item.hasImage()
        self._image_item.clear()
        if had_image:
            self.imageRectChanged.emit(self.image_rect())
        self._scene.setSceneRect(self._image_item.boundingRect())
        self.resetTransform()
        self._fit_pending = False

    def clear_gizmos(self) -> None:
        for item in self._scene.items():
            if item is not self._image_item and item.parentItem() is None:
                self._scene.removeItem(item)

    def add_gizmo(self, *item: QGraphicsItem) -> None:
        # Keep gizmos independent so each one receives its own mouse events.
        for i in item:
            self._scene.addItem(i)

    def remove_gizmo(self, item: QGraphicsItem) -> None:
        self._scene.removeItem(item)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._fit_pending:
            self.fit_image()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if not self._image_item.hasImage() or delta == 0:
            event.ignore()
            return
        factor = 1.25 if delta > 0 else 0.8
        self.scale(factor, factor)
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_F:
            self.fit_image()
            event.accept()
        else:
            super().keyPressEvent(event)

if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication
    import sys

    app = QApplication(sys.argv)
    canvas = ImageCanvas()
    img = np.random.rand(100, 100, 4).astype(np.float32)
    # make alpha channel fully opaque
    img[..., 3] = 1.0
    canvas.set_image(img)
    point_gizmo = PointGizmoItem(QPointF(50.0, 50.0))
    point_gizmo.pointChanged.connect(lambda p: print("gizmo 1:", p))
    point_gizmo2 = PointGizmoItem(QPointF(70.0, 50.0))
    point_gizmo2.pointChanged.connect(lambda p: print("gizmo 2:", p))
    canvas.add_gizmo(point_gizmo, point_gizmo2)
    canvas.show()
    sys.exit(app.exec())
