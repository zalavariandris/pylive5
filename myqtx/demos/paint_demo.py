import sys

import numpy as np
from qtpy.QtWidgets import QApplication

from myqtx.widgets import ImageCanvas, PaintGizmo


def main() -> int:
    app = QApplication(sys.argv)
    canvas = ImageCanvas()
    canvas.setWindowTitle("Paint  |  Left drag to paint, right drag to erase")
    canvas.resize(960, 720)

    image = np.zeros((600, 800, 4), dtype=np.float32)
    PaintGizmo(canvas, image)
    canvas.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
