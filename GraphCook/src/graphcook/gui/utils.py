import shutil
import sys
import os
import pathlib
import subprocess
from PySide6.QtWidgets import QWidget, QMessageBox
from graphcook.engine.staged_observable_engine4 import SourceLocation

def _open_in_sublime(parent: QWidget, location: SourceLocation) -> None:
    executable = shutil.which("subl")
    if executable is None and sys.platform == "win32":
        program_files = pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        executable = shutil.which(str(program_files / "Sublime Text" / "subl.exe"))

    try:
        if executable is None:
            raise FileNotFoundError("Could not find Sublime Text. Add subl to your PATH.")
        if not location.path.is_file():
            raise FileNotFoundError(f"Source file no longer exists: {location.path}")
        subprocess.Popen(
            [executable, f"{location.path}:{location.line}"],
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except OSError as exc:
        QMessageBox.warning(parent, str(exc))
        