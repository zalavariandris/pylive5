from qtpy.QtCore import Property, QSignalBlocker, Signal
from qtpy.QtWidgets import (
    QAbstractSpinBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QVBoxLayout,
    QWidget,
)


type Point2D = tuple[float, float]
type Points = tuple[Point2D, ...]


class PointsEditor(QWidget):
    pointsChanged = Signal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        points: Points = (
            (-1.0, -1.0),
            ( 1.0, -1.0),
            ( 1.0,  1.0),
            (-1.0,  1.0),
        ),
        *,
        coordinate_range: tuple[float, float] = (0.0, 1.0),
    ) -> None:
        super().__init__(parent)
        self._coordinate_range = coordinate_range

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        self._editors: list[
            tuple[QWidget, QDoubleSpinBox, QDoubleSpinBox]
        ] = []

        self.setPoints(points)

    def _addRow(self) -> None:
        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)

        x_edit = QDoubleSpinBox(row)
        y_edit = QDoubleSpinBox(row)

        for editor in (x_edit, y_edit):
            editor.setRange(*self._coordinate_range)
            editor.setDecimals(6)
            editor.setSingleStep(0.01)
            editor.setButtonSymbols(
                QAbstractSpinBox.ButtonSymbols.NoButtons
            )
            editor.valueChanged.connect(self._updatePoints)
            layout.addWidget(editor)

        self._layout.addWidget(row)
        self._editors.append((row, x_edit, y_edit))

    def _removeRow(self) -> None:
        row, _, _ = self._editors.pop()
        self._layout.removeWidget(row)
        row.hide()
        row.deleteLater()

    def _updatePoints(self) -> None:
        self.pointsChanged.emit(self.getPoints())

    def getPoints(self) -> Points:
        return tuple(
            (x_edit.value(), y_edit.value())
            for _, x_edit, y_edit in self._editors
        )

    def setPoints(self, points: Points) -> None:
        previous = self.getPoints()

        if previous == points:
            return

        while len(self._editors) < len(points):
            self._addRow()

        while len(self._editors) > len(points):
            self._removeRow()

        for (_, x_edit, y_edit), (x, y) in zip(
            self._editors, points, strict=True
        ):
            with QSignalBlocker(x_edit), QSignalBlocker(y_edit):
                x_edit.setValue(x)
                y_edit.setValue(y)

        if previous != self.getPoints():
            self._updatePoints()

    points = Property(
        object,
        getPoints,
        setPoints,
        notify=pointsChanged,
        user=True,
    )

if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication
    import sys

    app = QApplication(sys.argv)

    points_editor = PointsEditor()
    points_editor.pointsChanged.connect(
        lambda points: print("Points changed:", points)
    )

    

    points_editor.show()
    sys.exit(app.exec())
