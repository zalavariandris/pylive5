"""Serializable brush strokes and a per-node raster cache."""

from typing import TypedDict

import cv2
import numpy as np
from qtpy.QtCore import QPointF, Qt
from qtpy.QtGui import QColor, QImage, QPainter, QPainterPath, QPen


POINT_DTYPE = np.dtype([("x", "f4"), ("y", "f4"), ("pressure", "f4")])


class Stroke(TypedDict):
    """Positions are fractions of each axis, width a fraction of the shorter side."""

    points: np.ndarray
    color: tuple[float, float, float, float]
    width: float
    erase: bool


def capture_stroke(path: QPainterPath, pen: QPen, width: int, height: int) -> Stroke:
    """Convert a mouse polyline into document data, with constant mouse pressure."""
    points = np.empty(path.elementCount(), dtype=POINT_DTYPE)
    for i in range(len(points)):
        point = path.elementAt(i)
        points[i] = (point.x / width, point.y / height, 1.0)
    points.flags.writeable = False
    return Stroke(
        points=points,
        color=pen.color().getRgbF(),
        width=pen.widthF() / min(width, height),
        erase=pen.color().alpha() == 0,
    )


def _draw_stroke(painter: QPainter, stroke: Stroke, width: int, height: int) -> None:
    points = stroke["points"]
    if not len(points):
        return

    mode = QPainter.CompositionMode
    painter.setCompositionMode(
        mode.CompositionMode_Clear if stroke["erase"] else mode.CompositionMode_SourceOver
    )
    pen = QPen(QColor.fromRgbF(*stroke["color"]))
    pen.setWidthF(stroke["width"] * min(width, height))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)

    xs = points["x"] * width
    ys = points["y"] * height
    start = QPointF(xs[0], ys[0])
    if len(points) == 1:
        painter.drawPoint(start)
        return
    path = QPainterPath(start)
    for x, y in zip(xs[1:], ys[1:]):
        path.lineTo(x, y)
    painter.drawPath(path)


class StrokeRenderer:
    """Keep the last result on the worker. Published strokes must be replaced on edit."""

    def __init__(self) -> None:
        self._strokes: tuple[Stroke, ...] = ()
        self._base: np.ndarray | None = None
        self._layer: np.ndarray | None = None

    def render(
        self, width: int, height: int, strokes: tuple[Stroke, ...], base: np.ndarray | None = None,
    ) -> np.ndarray:
        if width <= 0 or height <= 0:
            raise ValueError("Paint width and height must be positive")

        count = len(self._strokes)
        if (
            self._layer is not None
            and self._layer.shape[:2] == (height, width)
            and base is self._base
            and len(strokes) >= count
            and (strokes is self._strokes or all(a is b for a, b in zip(self._strokes, strokes)))
        ):
            if len(strokes) == count:
                return self._layer
            # Earlier frames and viewers may still reference the published array.
            layer = self._layer.copy()
            pending = strokes[count:]
        else:
            pending = strokes
            if base is None:
                layer = np.zeros((height, width, 4), dtype=np.float32)
            else:
                # Documents created by the original Paint stored an RGBA image.
                if base.ndim != 3 or base.shape[2] != 4:
                    raise ValueError("Paint requires an RGBA base image")
                layer = np.array(base, dtype=np.float32, order="C", copy=True)
                if base.dtype == np.uint8:
                    layer /= 255.0
                if layer.shape[:2] != (height, width):
                    layer = cv2.resize(layer, (width, height))

        if pending:
            image = QImage(layer.data, width, height, layer.strides[0], QImage.Format.Format_RGBA32FPx4)
            painter = QPainter(image)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                for stroke in pending:
                    _draw_stroke(painter, stroke, width, height)
            finally:
                painter.end()

        self._layer = layer
        self._base = base
        self._strokes = strokes
        return layer
