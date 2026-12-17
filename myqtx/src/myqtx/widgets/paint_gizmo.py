from __future__ import annotations

import numpy as np
from qtpy.QtCore import QPointF, QRectF, Qt, Signal
from qtpy.QtGui import QColor, QPainter, QPen
from qtpy.QtWidgets import QGraphicsObject, QGraphicsSceneMouseEvent, QStyleOptionGraphicsItem, QWidget

from .imagecanvas import ImageCanvas


class PaintGizmo(QGraphicsObject):
    """Paint into a writable (H, W, 4) float32 or uint8 array on the GUI thread.

    Left drag paints, right drag clears to transparent. Replacing the canvas
    image deactivates this gizmo so it cannot edit a hidden image.
    """

    imageChanged = Signal()

    def __init__(self, canvas: ImageCanvas, data: np.ndarray) -> None:
        super().__init__()
        canvas.set_image(data, shared=True)
        self._surface = canvas.shared_image()
        self._rect = canvas.image_rect()
        self._pen = QPen(QColor("orange"), 12)
        self._pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        self._last = QPointF()
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton | Qt.MouseButton.RightButton)
        self.setCursor(Qt.CursorShape.CrossCursor)
        canvas.sharedImageReleased.connect(self._detach, Qt.ConnectionType.SingleShotConnection)
        canvas.add_gizmo(self)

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
        # The canvas image item draws the pixels. This item only handles input.
        pass

    def mousePressEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        event.accept()
        erase = event.button() == Qt.MouseButton.RightButton
        self._pen.setColor(QColor("transparent" if erase else "orange"))
        self._last = event.pos()
        self._stroke(event.pos())

    def mouseMoveEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        self._stroke(event.pos())

    def mouseReleaseEvent(self, event: QGraphicsSceneMouseEvent) -> None:
        if event.pos() != self._last:
            self._stroke(event.pos())

    def _stroke(self, end: QPointF) -> None:
        if self._surface is None:
            return
        start = self._last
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

        self._last = end
        margin = self._pen.widthF() / 2 + 1
        dirty = QRectF(start, end).normalized().adjusted(-margin, -margin, margin, margin)
        self.update(dirty)
        self.imageChanged.emit()
