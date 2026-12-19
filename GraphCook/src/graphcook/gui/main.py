
from typing import Callable, Iterable, Self, TypeGuard, TypedDict, Any, cast

import traceback
import pathlib

import subprocess
import sys
import json

import numpy as np



from ..engine.staged_observable_engine4 import (
    ExecutionSession,
    OperatorHandle, 
    SourceLocation,
    StagedGraphExecutorStrategy
)
from graphcook.operators.paint_rasterizer import capture_stroke
from fxgui.fxwidgets import FXTimelineSlider



#########################
# import gui components #
#########################



from qtpy.QtCore import QPointF, QSize, QUrl
from qtpy.QtCore import Qt, Signal, Slot
from qtpy.QtGui import QDesktopServices
from qtpy.QtWidgets import QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton, QSizePolicy, QSpinBox
from qtpy.QtWidgets import QListView, QPlainTextEdit, QSplitter, QStatusBar, QVBoxLayout, QVBoxLayout, QWidget, QWidgetAction

from qtpy.QtWidgets import QWidget, QVBoxLayout, QPlainTextEdit, QStatusBar, QSplitter, QListView


from myqtx.selection_dialog_view import SelectionDialog
from myqtx.widgets import DisplayWidget, ImageCanvas
from myqtx.widgets.corner_pin_gizmo import CornerPinGizmo

from myqtx.widgets.imagecanvas import PaintGizmo, PointGizmoItem

from myqtx.widgets.abstract_document_window import (
    AbstractDocumentWindow
)


from qdageditor5.core.inspector_roles import InspectorRoles
from qdageditor5.models.graph_selection_model import GraphSelectionModel


from qdageditor5.views.node_data_viewer import NodeDataViewer
from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)


################
# import utils #
################


from .utils import _is_point, _is_corners


from .script_panel import OperatorCatalogModel, ScriptView

from .session_graph_model import SessionGraphModel

#########
# Views #
#########


from .viewer_panel import ChefViewerDelegate

from .graph_panel import ChefGraphView, ChefInspectorDelegate, NodeActionsPanel

from .utils import _open_in_sublime


class ChefSessionView(QWidget):
    _cache_refresh_requested = Signal()
    _context_changed = Signal()

    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session

        # main layout
        main_layout = QVBoxLayout(self)
        margins = main_layout.contentsMargins()
        margins.setTop(0)
        main_layout.setContentsMargins(margins)
        self.setLayout(main_layout)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(splitter)

        # timeslider
        self._timeslider = FXTimelineSlider(start_frame=1, end_frame=100)
        self._timeslider.set_frame(session.context())
        self._timeslider.frame_changed.connect(session.set_context)

        self._context_changed.connect(self._refresh_context)
        session.events.context_changed.connect(lambda _: self._context_changed.emit())
        self._cache_refresh_requested.connect(self._refresh_cached_frames)
        session.events.cached_frames_changed.connect(self._request_cache_refresh)
        session.events.current_node_changed.connect(self._request_cache_refresh)
        self._refresh_cached_frames()
        
        main_layout.addWidget(self._timeslider)

        # script view
        self._scriptview = ScriptView(session=session)
        splitter.addWidget(self._scriptview)

        # graphview
        self._graphmodel:SessionGraphModel = SessionGraphModel(session=session)
        self._selection = GraphSelectionModel(self._graphmodel)
        self._selection.currentNodeChanged.connect(self._on_current_node_changed)
        self._graphview = ChefGraphView()

        self._graphview.setModel(self._graphmodel)
        self._graphview.setSelectionModel(self._selection)

        self._graphview.nodeRequested.connect(self.open_new_node_dialog)
        self._graphview.linkRequested.connect(self._add_link)
        
        splitter.addWidget(self._graphview)

        # output viewer
        self._viewer = NodeDataViewer()
        self._viewer.setDelegate(ChefViewerDelegate())
        
        self._viewer.setDisplayColumn(1)
        self._viewer.setModel(self._graphmodel)
        self._viewer.setSelectionModel(self._selection)
        splitter.addWidget(self._viewer)

        # splitter configuration
        splitter.setSizes([1000, 1000, 1000])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 3)


    @Slot()
    def _refresh_context(self) -> None:
        self._timeslider.set_frame(self._session.context(), emit=False)

    def _request_cache_refresh(self) -> None:
        # Session notifications may arrive on the execution thread.
        self._cache_refresh_requested.emit()

    @Slot()
    def _refresh_cached_frames(self) -> None:
        node = self._session.current_node()
        frames = self._session.cached_context(node) if node is not None else frozenset()
        self._timeslider.set_marker_frames(
            "cache", 
            frames, 
            color="feedback_success_foreground", 
            style="strip"
        )

    def _on_current_node_changed(
        self,
        node_name: NodeName | None,
        previous: NodeName | None,
    ) -> None:
        node_id = (
            self._graphmodel._mapToSource(node_name)
            if node_name is not None
            else None
        )
        self._session.set_current_node(node_id)

    def open_new_node_dialog(self, scene_pos: QPointF, source: object) -> None:
        session = self._session
        if session is None:
            return
        operators_model = self._scriptview._cataloge_model
        dialog = SelectionDialog(operators_model, self)
        try:
            if (
                dialog.exec() == SelectionDialog.DialogCode.Accepted
                and self._session is session
            ):
                selected_index = dialog.selected_index()
                operator_name = selected_index.data(Qt.ItemDataRole.EditRole)
                assert isinstance(operator_name, str)
                operator_handle = OperatorHandle(operator_name)
                new_node = self._graphmodel.addNode(operator_handle)
                self._graphview.setNodePosition(new_node, scene_pos)
        finally:
            dialog.deleteLater()

    def _add_link(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> None:
        self._graphmodel.addLink(source, outlet, target, inlet)


import base64
import io
import zlib
def json_encode(value):
    if isinstance(value, pathlib.Path):
        return {
            "__type__": "Path",
            "value": str(value),
        }

    if isinstance(value, tuple):
        return {
            "__type__": "tuple",
            "value": [json_encode(v) for v in value],
        }

    if isinstance(value, list):
        return [json_encode(v) for v in value]

    if isinstance(value, dict):
        return {k: json_encode(v) for k, v in value.items()}

    if isinstance(value, np.ndarray):
        buffer = io.BytesIO()
        np.save(buffer, value, allow_pickle=False)

        compressed = zlib.compress(buffer.getvalue())

        return {
            "__type__": "ndarray",
            "value": base64.b64encode(compressed).decode("ascii"),
        }

    if value is None or isinstance(value, (str, int, float, bool)):
        return value

    raise TypeError(
        f"{type(value).__name__} is not JSON serializable"
    )


def json_decode(value):
    match value.get("__type__"):
        case "Path":
            return pathlib.Path(value["value"])

        case "tuple":
            return tuple(value["value"])

        case "ndarray":
            compressed = base64.b64decode(value["value"], validate=True)
            data = zlib.decompress(compressed)

            return np.lib.format.read_array(
                io.BytesIO(data),
                allow_pickle=False,
            )

        case _:
            return value


class ChefMainWindow(AbstractDocumentWindow[ExecutionSession],):
        file_filter = "GraphCook documents (*.cook.json)"

        def _setup_menu(self) -> None:
            super()._setup_menu()
            edit_menu = self.menuBar().addMenu("Edit")
            mark_dirty = edit_menu.addAction("Mark Script Dirty")
            mark_dirty.triggered.connect(self.markScriptDirty)
            reveal = edit_menu.addAction("Reveal Operator Source")
            reveal.triggered.connect(self.revealOperatorSource)
            sublime = edit_menu.addAction("Open Operator Source in Sublime Text")
            sublime.setShortcut('F12')
            sublime.triggered.connect(self.openOperatorSourceInSublime)

            def update_actions() -> None:
                mark_dirty.setEnabled(self.activeDocument() is not None)
                has_source = self._current_operator_source() is not None
                reveal.setEnabled(has_source)
                sublime.setEnabled(has_source)

            edit_menu.aboutToShow.connect(update_actions)

        def markScriptDirty(self) -> None:
            entry = self.activeDocument()
            if entry is not None:
                entry.model.mark_script_dirty()

        def _current_operator_source(self) -> SourceLocation | None:
            entry = self.activeDocument()
            if entry is None:
                return None
            session = entry.model
            node = session.current_node()
            if node is None:
                return None
            handle = session.operator_of(node)
            if handle is None:
                return None
            signature = session.operator_signature(handle)
            return signature.source_location if signature is not None else None

        def openOperatorSourceInSublime(self) -> None:
            location = self._current_operator_source()
            if location is not None:
                _open_in_sublime(self, location)

        def revealOperatorSource(self) -> None:
            location = self._current_operator_source()
            if location is None:
                return
            path = location.path
            try:
                if not path.is_file():
                    raise FileNotFoundError(f"Source file no longer exists: {path}")
                if sys.platform == "win32":
                    subprocess.Popen(["explorer.exe", "/select,", str(path)])
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", "-R", str(path)])
                elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent))):
                    raise OSError(f"Could not open {path.parent}")
            except OSError as exc:
                QMessageBox.warning(self, "Reveal Operator Source", str(exc))

        def sizeHint(self) -> QSize:
            return QSize(2200, 720)

        def deserializeDocumentModel(self, content: bytes | None) -> ExecutionSession:
            if content is None:
                session = ExecutionSession(strategy=StagedGraphExecutorStrategy)
            else:
                data = json.loads(content.decode("utf-8"), object_hook=json_decode)
                session = ExecutionSession.fromdict(data)
            def mark_modified() -> None:
                print("mark modified")
                self.documentChanged.emit(session)
            # documentChanged is itself a Qt signal and relays to GUI receivers.
            session.events.script_changed.connect(mark_modified)
            session.events.nodes_changed.connect(mark_modified)
            session.events.links_changed.connect(mark_modified)
            session.events.attributes_changed.connect(mark_modified)
            return session

        def createDocumentView(self, document: ExecutionSession) -> ChefSessionView:
            view = ChefSessionView(session=document)
            document.start()
            return view

        def serializeDocumentModel(self, document: ExecutionSession) -> bytes:
            data = json_encode(document.asdict())

            return json.dumps(
                data,
                indent=2,
                ensure_ascii=False,
            ).encode("utf-8")

        def destroyDocumentModel(self, document: ExecutionSession) -> None:
            document.stop()

        def destroyDocumentView(self, view: QWidget) -> None:
            view.deleteLater()
