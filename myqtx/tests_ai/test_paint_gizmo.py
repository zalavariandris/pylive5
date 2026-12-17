import numpy as np
import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QPointF, Qt
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QApplication

from myqtx.widgets import ImageCanvas, PaintGizmo


@pytest.fixture
def canvas(qtbot: QtBot) -> ImageCanvas:
    canvas = ImageCanvas()
    qtbot.addWidget(canvas)
    canvas.resize(520, 410)
    canvas.show()
    QApplication.processEvents()
    return canvas


@pytest.mark.parametrize("dtype", [np.float32, np.uint8])
def test_zoomed_stroke_and_erase(canvas: ImageCanvas, qtbot: QtBot, dtype: type) -> None:
    data = np.zeros((100, 160, 4), dtype=dtype)
    gizmo = PaintGizmo(canvas, data)
    canvas.scale(1.45, 1.45)
    canvas.centerOn(90, 48)
    QApplication.processEvents()
    view = canvas.viewport()
    start = canvas.mapFromScene(QPointF(45, 50))
    end = canvas.mapFromScene(QPointF(125, 50))
    middle = canvas.mapFromScene(QPointF(85, 50))

    with qtbot.waitSignal(gizmo.imageChanged):
        qtbot.mousePress(view, Qt.MouseButton.LeftButton, pos=start)
    qtbot.mouseMove(view, pos=end)
    qtbot.mouseRelease(view, Qt.MouseButton.LeftButton, pos=end)
    assert np.all(data[50, 45:126, 3] == (1 if dtype is np.float32 else 255))
    assert not data[40].any()
    assert view.grab().toImage().pixelColor(middle) == QColor("orange")

    qtbot.mousePress(view, Qt.MouseButton.RightButton, pos=start)
    qtbot.mouseMove(view, pos=end)
    qtbot.mouseRelease(view, Qt.MouseButton.RightButton, pos=end)
    assert not data.any()
    assert view.grab().toImage().pixelColor(middle) != QColor("orange")


def test_click_and_replacement(canvas: ImageCanvas, qtbot: QtBot) -> None:
    data = np.zeros((64, 64, 4), dtype=np.float32)
    gizmo = PaintGizmo(canvas, data)
    center = canvas.mapFromScene(QPointF(32, 32))
    qtbot.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=center)
    assert data[32, 32, 3] == 1
    assert not data[0].any()
    qtbot.mouseClick(canvas.viewport(), Qt.MouseButton.RightButton, pos=center)
    assert not data.any()

    other = np.zeros_like(data)
    canvas.set_image(other, shared=True)
    assert gizmo.scene() is None
    qtbot.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=center)
    assert not data.any()
    assert not other.any()

    next_gizmo = PaintGizmo(canvas, other)
    canvas.clear()
    assert next_gizmo.scene() is None


def test_sharing_is_opt_in(canvas: ImageCanvas) -> None:
    data = np.zeros((32, 32, 4), dtype=np.float32)
    canvas.set_image(data)
    data[:] = 1
    assert canvas.shared_image() is None
    assert canvas._image_item._image.pixelColor(0, 0).alpha() == 0

    canvas.set_image(data, shared=True)
    surface = canvas.shared_image()
    assert surface is not None
    data[:] = 0
    assert surface.pixelColor(0, 0).alpha() == 0
    canvas.clear()
    assert canvas.shared_image() is None


def test_invalid_buffers_are_rejected(canvas: ImageCanvas) -> None:
    data = np.zeros((32, 32, 4), dtype=np.float32)
    with pytest.raises(ValueError, match="contiguous"):
        PaintGizmo(canvas, data[:, ::2])
    data.flags.writeable = False
    with pytest.raises(ValueError, match="writable"):
        PaintGizmo(canvas, data)
    with pytest.raises(TypeError, match="float32 or uint8"):
        PaintGizmo(canvas, data.astype(np.float64))
