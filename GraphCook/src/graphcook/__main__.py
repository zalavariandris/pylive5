
from qtpy.QtCore import QSettings
from graphcook.gui.gui import ChefMainWindow



# Setup threading


from types import TracebackType
import traceback
import threading
import os
import sys
def _die_on_unhandled_exception(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> None:
    traceback.print_exception(exc_type, exc_value, exc_traceback)
    sys.stderr.flush()
    os._exit(1)

def _die_on_thread_exception(args: threading.ExceptHookArgs) -> None:
    _die_on_unhandled_exception(
        args.exc_type,
        args.exc_value,
        args.exc_traceback,
    )
threading.excepthook = _die_on_thread_exception
# threading.excepthook = lambda args: print("THREAD DIED:", args.exc_type.__name__, args.exc_value)
sys.excepthook = _die_on_unhandled_exception


if __name__ == "__main__":
    from qtpy.QtWidgets import QApplication, QWidget
    from qasync import QEventLoop
    import sys
    import asyncio

    app = QApplication(sys.argv)
    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    settings = QSettings(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        "BABLab",
        "GraphCook",
    )
    window = ChefMainWindow(settings)
    window.show()
    screen = window.screen()
    if screen is not None:
        print("Scale:", screen.devicePixelRatio())
        print("Available:", screen.availableGeometry())
        print("Window:", window.frameGeometry())

    with loop:
        try:
            loop.run_forever()
        finally:
            window.close()



