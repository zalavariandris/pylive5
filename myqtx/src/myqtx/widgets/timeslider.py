from qtpy.QtWidgets import QWidget, QSlider, QHBoxLayout, QSpinBox, QSizePolicy
from qtpy.QtCore import Qt
from qtpy.QtCore import (
    QPoint, 
    QSignalBlocker, 
    Signal, 
    Qt,
    Property
)

class TimeSlider(QWidget):
    frameChanged = Signal(int)
    def __init__(self, start_frame: int = 1, end_frame: int = 100, parent=None):
        super().__init__(parent)
        self._slider = QSlider(Qt.Orientation.Horizontal, self)
        layout = QHBoxLayout(self)
        layout.addWidget(self._slider)
        self._slider.setMinimum(start_frame)
        self._slider.setMaximum(end_frame)

        self._spinner = QSpinBox(self)
        self._spinner.setMinimum(start_frame)
        self._spinner.setMaximum(end_frame)
        self._spinner.setValue(start_frame)
        layout.addWidget(self._spinner)

        self._slider.setValue(start_frame)

        self._slider.valueChanged.connect(self.setFrame)
        self._spinner.valueChanged.connect(self._slider.setValue)

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def startFrame(self) -> int:
        return self._slider.minimum()

    def setStartFrame(self, start_frame: int) -> None:
        self._slider.setMinimum(start_frame)
        self._spinner.setMinimum(start_frame)

    def setEndFrame(self, end_frame: int) -> None:
        self._slider.setMaximum(end_frame)
        self._spinner.setMaximum(end_frame)

    def endFrame(self) -> int:
        return self._slider.maximum()

    def getFrame(self) -> int:
        return self._slider.value()

    def setFrame(self, frame: int) -> None:
        self._slider.setValue(frame)
        self._spinner.setValue(frame)
        self.frameChanged.emit(frame)

    color = Property(int, getFrame, setFrame, notify=frameChanged, user=True)