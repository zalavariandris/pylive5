from __future__ import annotations

import numpy as np

from qtpy.QtCore import Property, QPoint, QPointF, QRectF, Qt, Signal
from qtpy.QtGui import QColor, QImage, QKeyEvent, QPainter, QPalette, QPen, QPixmap, QShowEvent, QWheelEvent
from qtpy.QtWidgets import (
    QGraphicsItem,
    QGraphicsObject,
    QGraphicsScene,
    QGraphicsTextItem,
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

    By default the item copies pixels into its own storage. In shared mode
    the QImage wraps the caller's writable RGBA array for in-place editing.
    Call setImage only from the GUI thread, not concurrently with painting.
    """

    def __init__(self) -> None:
        super().__init__()
        self._rect = QRectF()
        self._image = QImage()
        self._byte_buffer: np.ndarray | None = None
        self._float_buffer: np.ndarray | None = None
        self._shared_data: np.ndarray | None = None

        self._info_label = QGraphicsTextItem(self)

    def boundingRect(self) -> QRectF:
        return self._rect

    def hasImage(self) -> bool:
        return not self._image.isNull()

    def sharedImage(self) -> QImage | None:
        return self._image if self._shared_data is not None else None

    def clear(self) -> None:
        if not self._rect.isEmpty():
            self.prepareGeometryChange()
        self._image = QImage()
        self._rect = QRectF()
        self._shared_data = None
        self._byte_buffer = None
        self._float_buffer = None
        self.update()

    def setImage(
        self, data: np.ndarray | QImage | QPixmap, *, channel_axis: int = -1, shared: bool = False,
    ) -> None:
        if shared and not isinstance(data, np.ndarray):
            raise TypeError("Shared images require a NumPy array")
        shared_data = None
        if isinstance(data, QPixmap):
            data = data.toImage()

        if isinstance(data, QImage):
            image = data.copy()  # independent of caller's subsequent changes
        
        elif isinstance(data, np.ndarray):
            if data.ndim == 3:
                data = np.moveaxis(data, channel_axis, -1)
            if data.ndim != 3 or data.shape[2] != 4:
                raise ValueError(f'Expected RGBA data with shape (H, W, 4) got {data.shape}')
            if data.shape[0] == 0 or data.shape[1] == 0:
                raise ValueError('Image dimensions must be positive')

            if data.dtype not in (np.float32, np.uint8):
                raise TypeError(f'Expected float32 or uint8 RGBA NumPy array, got {data.dtype}')

            if shared:
                if not data.flags.c_contiguous or not data.flags.writeable:
                    raise ValueError("Shared RGBA data must be writable and C-contiguous")
                pixels = shared_data = data
            elif data.dtype == np.float32:
                if self._byte_buffer is None or self._byte_buffer.shape != data.shape:
                    self._byte_buffer = np.empty(data.shape, dtype=np.uint8)
                if self._float_buffer is None or self._float_buffer.shape != data.shape:
                    self._float_buffer = np.empty(data.shape, dtype=np.float32)
                np.clip(data, 0.0, 1.0, out=self._float_buffer)
                np.multiply(self._float_buffer, 255.0, out=self._float_buffer)
                np.copyto(self._byte_buffer, self._float_buffer, casting='unsafe')
                pixels = self._byte_buffer
            else:
                # Copy into owned storage: the caller may reuse/modify data immediately.
                if self._byte_buffer is None or self._byte_buffer.shape != data.shape:
                    self._byte_buffer = np.empty(data.shape, dtype=np.uint8)
                np.copyto(self._byte_buffer, data)
                pixels = self._byte_buffer

            height, width = pixels.shape[:2]
            fmt = (
                QImage.Format.Format_RGBA32FPx4
                if pixels.dtype == np.float32 else QImage.Format.Format_RGBA8888
            )
            image = QImage(pixels.data, width, height, pixels.strides[0], fmt)
        else:
            raise TypeError(f'Unsupported image type: {type(data)!r}')

        new_rect = QRectF(0, 0, image.width(), image.height())
        if new_rect != self._rect:
            self.prepareGeometryChange()
            self._rect = new_rect
        self._image = image
        self._shared_data = shared_data
        self.update()
        self._info_label.setPos(self._rect.bottomRight())
        self._info_label.setPlainText(f"{image.width()}x{image.height()}")

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionGraphicsItem,
        widget: QWidget | None = None,
    ) -> None:
        if not self._image.isNull():
            painter.drawImage(self._rect, self._image)
            # draw a dashed line to indicate the image boundary
            pen = QPen(Qt.GlobalColor.black)
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawRect(self._rect)


import numpy as np
from qtpy.QtCore import QPointF, QRectF, Qt, Signal
from qtpy.QtCore import QPoint
from qtpy.QtGui import QMouseEvent, QPainterPath
from qtpy.QtGui import QColor, QPainter, QPen
from qtpy.QtWidgets import QGraphicsObject, QGraphicsSceneMouseEvent, QStyleOptionGraphicsItem, QWidget



class PaintGizmo(QGraphicsObject):
    """Capture strokes over the displayed image or paint into a supplied RGBA array.

    With no array, the owner renders completed paths and calls clearPreview().
    Left drag paints, right drag clears to transparent.
    """

    imageChanged = Signal()
    strokeFinished = Signal()
    strokeCaptured = Signal(QPainterPath, QPen)

    def __init__(
        self, canvas: ImageCanvas, data: np.ndarray | None = None, *, display_target: bool = True,
    ) -> None:
        super().__init__()
        self._preview_enabled = data is None or not display_target
        self._active: QPainterPath | None = None
        self._pending: list[tuple[QPen, QPainterPath]] = []
        if data is None:
            self._surface = None
            self._rect = canvas.image_rect()
            canvas.imageRectChanged.connect(self._setImageRect)
        elif display_target:
            canvas.set_image(data, shared=True)
            self._surface = canvas.shared_image()
            canvas.sharedImageReleased.connect(self._detach, Qt.ConnectionType.SingleShotConnection)
        else:
            # Keep the backing array alive independently of the displayed frame.
            self._target = NumpyImageItem()
            self._target.setImage(data, shared=True)
            self._surface = self._target.sharedImage()
        if data is not None:
            self._rect = QRectF(0, 0, data.shape[1], data.shape[0])
        self._pen = QPen(QColor("orange"), 12)
        self._pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        self._pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        self._preview_pen = QPen(self._pen)
        self._last = QPointF()
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton | Qt.MouseButton.RightButton)
        self.setCursor(Qt.CursorShape.CrossCursor)
        canvas.add_gizmo(self)

    def _setImageRect(self, rect: QRectF) -> None:
        self.prepareGeometryChange()
        self._rect = rect
        self._active = None
        self.clearPreview()

    def _detach(self) -> None:
        self._surface = None
        scene = self.scene()
        if scene is not None:
            scene.removeItem(self)

    def boundingRect(self) -> QRectF:
        return self._rect

    def paint(
        self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None,
    ) -> None:
        if not self._pending and self._active is None:
            return
        painter.setClipRect(self._rect, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for pen, path in self._pending:
            self._drawPreview(painter, pen, path)
        if self._active is not None:
            self._drawPreview(painter, self._preview_pen, self._active)

    @staticmethod
    def _drawPreview(painter: QPainter, pen: QPen, path: QPainterPath) -> None:
        painter.setPen(pen)
        if path.isEmpty():
            painter.drawPoint(path.currentPosition())
        else:
            painter.drawPath(path)

    def clearPreview(self) -> None:
        """Retire completed strokes while keeping any drag in progress."""
        if self._pending:
            self._pending.clear()
            self.update()

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        event.accept()
        erase = event.button() == Qt.MouseButton.RightButton
        self._pen.setColor(QColor("transparent" if erase else "orange"))
        if self._preview_enabled:
            # The source pixels under an erased area arrive with the next composite.
            self._preview_pen = QPen(self._pen)
            if erase:
                self._preview_pen.setColor(QColor(0, 200, 255, 180))
            self._active = QPainterPath(event.pos())
        self._last = event.pos()
        self._stroke(event.pos())

    def mouseMoveEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        self._stroke(event.pos())

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        if event.pos() != self._last:
            self._stroke(event.pos())
        if self._active is not None:
            path = self._active
            self._pending.append((self._preview_pen, path))
            self._active = None
            self.strokeCaptured.emit(path, self._pen)
        self.strokeFinished.emit()

    def _stroke(self, end: QPointF) -> None:
        start = self._last
        if self._surface is not None:
            self._paintSegment(start, end)

        if self._active is not None and start != end:
            self._active.lineTo(end)
        self._last = end
        margin = self._pen.widthF() / 2 + 1
        dirty = QRectF(start, end).normalized().adjusted(-margin, -margin, margin, margin)
        self.update(dirty)
        if self._surface is not None:
            self.imageChanged.emit()

    def _paintSegment(self, start: QPointF, end: QPointF) -> None:
        painter = QPainter(self._surface)
        try:
            # Replace alpha too, so a transparent pen erases the destination.
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.setPen(self._pen)
            if start == end:
                painter.drawPoint(end)
            else:
                painter.drawLine(start, end)
        finally:
            painter.end()


class ImageCanvas(QGraphicsView):
    """Image view with wheel zoom, drag panning and F to fit."""

    imageRectChanged = Signal(QRectF)
    sharedImageReleased = Signal()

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
        self._pan_pos: QPoint | None = None

    def image_rect(self) -> QRectF:
        """Return the image bounds in scene coordinates, independent of pan and zoom."""
        return self._image_item.sceneBoundingRect()

    def shared_image(self) -> QImage | None:
        """Return the editable QImage while the canvas displays a shared array."""
        return self._image_item.sharedImage()

    def set_image(
        self, data: np.ndarray | QImage | QPixmap, *, channel_axis: int = -1, shared: bool = False,
    ) -> None:
        """Use shared=True to display a writable, packed RGBA array without copying."""
        first_image = not self._image_item.hasImage()
        previous = self.image_rect()
        was_shared = self.shared_image() is not None
        self._image_item.setImage(data, channel_axis=channel_axis, shared=shared)
        if was_shared:
            self.sharedImageReleased.emit()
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
        was_shared = self.shared_image() is not None
        self._image_item.clear()
        if was_shared:
            self.sharedImageReleased.emit()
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

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_pos = event.position().toPoint()
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pan_pos is None:
            super().mouseMoveEvent(event)
            return

        pos = event.position().toPoint()
        delta = pos - self._pan_pos
        self._pan_pos = pos

        h = self.horizontalScrollBar()
        v = self.verticalScrollBar()

        h.setValue(h.value() - delta.x())
        v.setValue(v.value() - delta.y())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._pan_pos = None
            event.accept()
            return

        super().mouseReleaseEvent(event)

if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication
    import sys

    app = QApplication(sys.argv)
    canvas = ImageCanvas()
    img = np.random.rand(100, 100, 4).astype(np.float32)
    # make alpha channel fully opaque
    img[..., 3] = 1.0
    canvas.set_image(img)
    
    
    paint_gizmo = PaintGizmo(canvas, img)
    canvas.add_gizmo(paint_gizmo)
    
    point_gizmo = PointGizmoItem(QPointF(50.0, 50.0))
    point_gizmo.pointChanged.connect(lambda p: print("gizmo 1:", p))
    point_gizmo2 = PointGizmoItem(QPointF(70.0, 50.0))
    point_gizmo2.pointChanged.connect(lambda p: print("gizmo 2:", p))
    canvas.add_gizmo(point_gizmo, point_gizmo2)
    
    
    canvas.show()
    sys.exit(app.exec())
