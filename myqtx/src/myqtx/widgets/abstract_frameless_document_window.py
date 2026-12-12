from qtpy.QtCore import QByteArray, QObject, QSettings, QSize, Qt
from qtpy.QtGui import QAction, QCloseEvent
from qtpy.QtWidgets import (
    QFileDialog, QLabel, QMenuBar, QMessageBox, QPushButton, QSizePolicy, QStackedWidget,
    QToolButton, QVBoxLayout, QWidget,
)

from .abstract_document_window import AbstractDocumentWindow, DocumentT
from qtframelesskit.core.frameless_mixin import FramelessWindowMixin


from qtframelesskit import FramelessMainWindow, WindowCornerPreference, FramelessWidget, FramelessWidget
from qtframelesskit import TitleBar

class AbstractFramelessDocumentWindow(
    FramelessWindowMixin,
    AbstractDocumentWindow[DocumentT],
):
    """Document window using qtframelesskit's title bar and frame handling."""

    def __init__(
        self,
        settings: QSettings,
        parent: QWidget | None = None,
    ) -> None:
        # The inherited constructor may call setWindowTitle().
        self._titleBar: TitleBar | None = None
        super().__init__(settings, parent)

        # Initialize qtframelesskit after QWidget and document setup.
        self._initVal()
        self._initUi(hint=["min", "max", "close"])

        icon = self.windowIcon()
        if icon.isNull():
            icon = QFileIconProvider().icon(
                QFileInfo(QCoreApplication.applicationFilePath())
            )

        self.setWindowIcon(icon)

        layout = self.layout()
        layout.setContentsMargins(0, 0, 0, 0)
        assert isinstance(layout, QVBoxLayout)

        title_bar = self.getTitleBar()
        assert title_bar is not None

        # Replace the layout's menu row with the complete title bar.
        layout.setMenuBar(title_bar)
        title_bar.setMenuBar(self._menubar)
        layout.setSpacing(0)

        self._update_window_title()
        self.adjustSize()
