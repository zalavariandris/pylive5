from qtpy.QtGui import QDesktopServices
from qtpy.QtWidgets import QWidget, QMessageBox
from qtpy.QtCore import QProcess, QUrl, QStandardPaths
from typing import Sequence

from graphcook.engine.staged_observable_engine4 import SourceLocation


def _open_source_location(
    parent: QWidget,
    location: SourceLocation,
    editor_command: Sequence[str] | None = None,
) -> None:
    title = "Open Operator Source"

    if not location.path.is_file():
        QMessageBox.warning(parent, title, f"File not found: {location.path}")
        return

    if editor_command is None:
        url = QUrl.fromLocalFile(str(location.path))
        if not QDesktopServices.openUrl(url):
            QMessageBox.warning(parent, title, f"Could not open: {location.path}")
        return

    if not editor_command:
        QMessageBox.warning(parent, title, "Empty editor command.")
        return

    executable, *args = editor_command
    arguments = [
        arg.format(path=location.path, line=location.line)
        for arg in args
    ]

    started, _ = QProcess.startDetached(executable, arguments)

    if not started:
        QMessageBox.warning(parent, title, f"Could not start: {executable}")


def _open_in_sublime(parent: QWidget, location: SourceLocation) -> None:
    executable = (
        QStandardPaths.findExecutable("subl")
        or QStandardPaths.findExecutable(
            "subl", ["C:/Program Files/Sublime Text"]
        )
    )

    if not executable:
        QMessageBox.warning(parent, "Sublime Text", "Sublime Text not found.")
        return

    _open_source_location(parent, location, [executable, "{path}:{line}"])


from typing import TypeGuard
from myqtx.widgets.points_editor import Point2D, Points
def _is_point(value: object) -> TypeGuard[Point2D]:
    return (
        isinstance(value, tuple)
        and len(value) == 2
        and all(isinstance(coord, (int, float)) for coord in value)
    )


def _is_corners(value: object) -> TypeGuard[Points]:
    return (
        isinstance(value, tuple)
        and len(value) == 4
        and all(_is_point(point) for point in value)
    )