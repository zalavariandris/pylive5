import json

import numpy as np
import pytest
from pytestqt.qtbot import QtBot
from qtpy.QtCore import QPointF, Qt
from qtpy.QtGui import QColor, QPainterPath, QPen

from GraphCook.examples.qt_integration.async_staged_qdageditor6 import (
    EngineView, PaintEditor, json_decode, json_encode,
)
from graphcook.engine.staged_observable_engine4 import (
    ExecutionSession, NodeId, OperatorHandle, StagedGraphExecutorStrategy, SucceededStatus,
)
from graphcook.operators.lazyclips import Paint
from graphcook.operators.paint_rasterizer import POINT_DTYPE, StrokeRenderer, capture_stroke


def test_cache_resize_and_replace() -> None:
    renderer = StrokeRenderer()
    line = QPainterPath(QPointF(25, 50))
    line.lineTo(75, 50)
    paint = capture_stroke(line, QPen(QColor("red"), 10), 100, 100)
    dot = QPainterPath(QPointF(50, 50))
    erase = capture_stroke(dot, QPen(QColor("transparent"), 8), 100, 100)

    first = renderer.render(100, 100, (paint,))
    assert renderer.render(100, 100, (paint,)) is first
    second = renderer.render(100, 100, (paint, erase))
    assert first[50, 50, 3] == 1
    assert second[50, 50, 3] == 0
    np.testing.assert_array_equal(second, StrokeRenderer().render(100, 100, (paint, erase)))

    resized = renderer.render(400, 200, (paint, erase))
    assert resized.shape == (200, 400, 4)
    assert resized.dtype == np.float32
    assert resized[100, 200, 3] == 0
    assert resized[108, 120, 3] == 1
    assert resized[112, 120, 3] == 0
    assert resized[100, 80, 3] == 0
    assert renderer.render(400, 200, (paint,))[100, 200, 3] == 1
    assert not renderer.render(400, 200, (erase,)).any()
    assert not renderer.render(400, 200, ()).any()
    with pytest.raises(ValueError, match="positive"):
        renderer.render(0, 100, ())


def test_legacy_layer_and_background() -> None:
    session = ExecutionSession(StagedGraphExecutorStrategy)
    paint = Paint(session, NodeId("paint"))
    base = np.full((32, 32, 4), (1, 0, 0, 1), dtype=np.float32)
    erase = capture_stroke(
        QPainterPath(QPointF(16, 16)), QPen(QColor("transparent"), 8), 32, 32,
    )

    def background(frame: int) -> np.ndarray:
        return np.full((40, 50, 4), (0, frame, 0, 255), dtype=np.uint8)

    render = paint(width=80, height=60, strokes=(erase,), bg=background, image=base)
    assert render(1).shape == (60, 80, 4)
    np.testing.assert_allclose(render(128)[30, 40], [0, 128 / 255, 0, 1])
    np.testing.assert_allclose(render(255)[30, 40], [0, 1, 0, 1])
    np.testing.assert_allclose(render(1)[0, 0], [1, 0, 0, 1])
    assert base[16, 16, 3] == 1


def test_linked_canvas_size() -> None:
    paint = Paint(ExecutionSession(StagedGraphExecutorStrategy), NodeId("paint"))
    dot = capture_stroke(QPainterPath(QPointF(25, 50)), QPen(QColor("red"), 10), 100, 100)
    render = paint(width=lambda frame: 100 * frame, height=100, strokes=lambda frame: (dot,))
    assert render(1)[50, 25, 3] == 1
    assert render(2)[50, 50, 3] == 1
    assert render(2)[50, 25, 3] == 0


def test_graphcook_draw_resize_erase_and_reopen(qtbot: QtBot) -> None:
    session = ExecutionSession(
        StagedGraphExecutorStrategy, script="from graphcook.operators.lazyclips import Paint",
    )
    node = NodeId("paint")
    session.add_node(node, OperatorHandle("Paint"))
    view = EngineView(session)
    qtbot.addWidget(view)
    view.resize(1500, 700)
    view.show()

    def refresh() -> np.ndarray:
        qtbot.waitUntil(lambda: isinstance(session.node_status(node), SucceededStatus))
        frame = session.node_status(node).value
        qtbot.waitUntil(lambda: canvas.image_rect().width() == frame.shape[1]
                        and canvas.image_rect().height() == frame.shape[0])
        return frame

    session.start()
    try:
        qtbot.waitUntil(lambda: isinstance(session.get_script_status(), SucceededStatus))
        view._selection.selectNode("paint")
        editor = view.findChild(PaintEditor)
        assert editor is not None
        canvas = editor._canvas
        initial = refresh()
        assert initial.shape == (512, 512, 4)
        start = canvas.mapFromScene(QPointF(128, 256))
        end = canvas.mapFromScene(QPointF(384, 256))
        qtbot.mousePress(canvas.viewport(), Qt.MouseButton.LeftButton, pos=start)
        qtbot.mouseMove(canvas.viewport(), pos=end)
        assert "strokes" not in session.attributes(node)
        qtbot.mouseRelease(canvas.viewport(), Qt.MouseButton.LeftButton, pos=end)
        assert refresh()[256, 256, 3] == 1
        assert not initial.any()
        assert "image" not in session.attributes(node)
        strokes = session.attribute(node, "strokes")
        points = strokes[0]["points"]
        assert points.dtype == POINT_DTYPE
        np.testing.assert_allclose(points["x"][[0, -1]], [0.25, 0.75], atol=0.005)
        assert not points.flags.writeable

        controls = view._graphview.inspector._editors
        assert controls["strokes"].text() == "1 stroke"
        controls["width"].setValue(384)
        controls["height"].setValue(256)
        resized = refresh()
        assert resized.shape == (256, 384, 4)
        assert resized[128, 192, 3] == 1
        assert session.attribute(node, "strokes") is strokes
        center = canvas.mapFromScene(QPointF(192, 128))
        qtbot.mouseClick(canvas.viewport(), Qt.MouseButton.RightButton, pos=center)
        erased = refresh()
        assert erased[128, 192, 3] == 0
        assert erased[128, 128, 3] == 1
        saved = json.dumps(json_encode(session.asdict()))
    finally:
        session.stop()

    restored = ExecutionSession.fromdict(json.loads(saved, object_hook=json_decode))
    loaded = restored.attribute(node, "strokes")
    np.testing.assert_array_equal(loaded[0]["points"], points)
    assert loaded[1]["erase"]
    assert len(loaded[1]["points"]) == 1
    np.testing.assert_array_equal(Paint(restored, node)(384, 256, loaded)(1), erased)
