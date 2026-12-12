"""TODO

[P1] An older evaluation can overwrite a newer input edit.
In [eager_observable_engine2.py (line 516)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/src/graphcook/engine/eager_observable_engine2.py:516), execution writes directly into the shared cache and later publishes statuses without checking whether the graph changed. I changed an input from 1 to 2 during execution; the final input was 2, but the cache and successful result remained 1, with no rerun. Track a revision and discard outdated results before publishing or caching them.

[P1] Some ordinary execution errors terminate the entire editor.
Signature construction at [engine:456 (line 456)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/src/graphcook/engine/eager_observable_engine2.py:456) sits outside the script’s exception handler. Graph execution also catches only NodeExecutionError, so cycle detection’s ValueError escapes. I reproduced both worker failures. The integration’s [thread exception hook:75 (line 75)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/examples/qt_integration/async_eager_qdageditor4.py:75) then calls os._exit(1), bypassing document saving. Convert these failures into statuses instead.
using inspect.signature(func, eval_str=True) could fail if the annotation cannot be executed, so we dont execute it anymore.
finding the right editor will the delegates responsibility
FIXED: inspect.signature(func, eval_str=False)

[P2] A rejected connection leaves the graph model stuck.
[async_eager_qdageditor4.py (line 303)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/examples/qt_integration/async_eager_qdageditor4.py:303) begins the model notification before the engine validates the link. Connecting to an occupied inlet raises, leaving _message_queue populated. My next valid connection failed with “Message queue should be empty.” Validate before beginning the notification.
FIXED with the support of nested operators in DAGModel and validating a new link before adding it in the SessionGraphModel

[P2] Restoring a deleted operator does not recover its failed nodes.
[engine:464 (line 464)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/src/graphcook/engine/eager_observable_engine2.py:464) computes new_operator_keys, but invalidation considers only updated and removed operators. Removing f and then restoring it left its selected node permanently failed despite f appearing in the catalog. Include newly added handles when finding affected nodes.

[P2] Public graph notifications contain empty changes.
[_on_graph_changed:300 (line 300)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/src/graphcook/engine/eager_observable_engine2.py:300) reads top-level added and removed, but GraphChange nests them under nodes and links. Node/link additions produced empty events; attribute changes produced no attribute_changed event. Extract each nested payload and emit the corresponding signal only when applicable.

[P2] Operator signature changes don’t notify the inspector about changed inlets.
[SessionGraphModel:124 (line 124)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/examples/qt_integration/async_eager_qdageditor4.py:124) subscribes only to status changes. Adding a parameter changed model.inlets(node), but emitted no inletsReset. The inspector can therefore retain outdated fields. Forward operators_change through Qt and reset inlets for affected nodes.

[P2] Displaying an inlet without an explicit value raises KeyError.
[inletData:234 (line 234)](/C:/Users/and/Documents/GitHub/pylive5/GraphCook/examples/qt_integration/async_eager_qdageditor4.py:234) unconditionally reads the node’s kwargs for DisplayRole. Declared parameters—including those with defaults—need not exist there. I reproduced KeyError('x') for a defaulted parameter. Handle absent values explicitly, as the EditRole branch already attempts to do.
FIXED: return EMPTY when an inlet has no data. inlets are coming from operators, 
and the inlet can be 'unset'
"""

from typing import Callable, Iterable, Self, TypedDict, Any, cast

import traceback
import threading
import os
import sys
import json


#################
# import engine #
#################

from graphcook.engine.eager_observable_engine2 import (
    EMPTY,
    ExecutionSession,
    
    NodeId,
    Link,
    OperatorHandle, 
    InletSignature, 
    OperatorSignature,

    NodeStatus,
    SucceededStatus, 
    FailedStatus, 
    DirtyStatus, 
    RunningStatus,
    EagerGraphExecutorStrategy
)
from myqtx.widgets.timeslider import TimeSlider

from graphcook.core.changes import MappingChanges, ObservableValue, ObservableDict, ValueChange


#########################
# import gui components #
#########################

from qtpy.QtWidgets import QLabel, QSizePolicy
from qtpy.QtGui import QColor
from qtpy.QtWidgets import QListView, QPlainTextEdit, QSplitter, QStatusBar, QVBoxLayout, QVBoxLayout, QWidget, QWidgetAction
from qtpy.QtCore import QAbstractListModel, QObject, QPointF, QSettings, QSize
from qtpy.QtCore import Qt, QAbstractListModel, QModelIndex, Signal
from qtpy.QtWidgets import QWidget, QVBoxLayout, QPlainTextEdit, QStatusBar, QSplitter, QListView
from qtpy.QtGui import QAction

from myqtx.selection_dialog_view import SelectionDialog
from myqtx.widgets import DisplayWidget
from myqtx.widgets.abstract_document_window import (
    AbstractDocumentWindow
)

from QtScriptEditorAdvanced import ScriptEditAdvanced

from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qdageditor5.views.graph_view_with_inspector import GraphViewWithInspector
from qdageditor5.views.node_data_viewer import NodeDataViewer
from qdageditor5.views.node_data_viewer import NodeDataViewerDelegate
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

from unique_names_generator import get_random_name

# Setup threading


from types import TracebackType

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


##########
# Models #
##########
class OperatorCatalogModel(QAbstractListModel):
    # Qt delivers worker notifications on the receiver's GUI thread without polling.
    _catalog_changed = Signal()

    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session

        session.events.operators_changed.connect(
            lambda added, removed, updated: self._catalog_changed.emit())
        self._catalog_changed.connect(self._reset)

        self._operator_indexes: list[OperatorHandle] = [handle for handle in self._session.operators()]

    def _reset(self) -> None:
        self.beginResetModel()
        self._operator_indexes = list(self._session.operators())
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return len(self._operator_indexes)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._operator_indexes)):
            return None
        
        match role:
            case Qt.ItemDataRole.DisplayRole:
                handle = self._operator_indexes[index.row()]
                return str(handle.name)
            
            case Qt.ItemDataRole.EditRole:
                handle = self._operator_indexes[index.row()]
                return handle.name
            
        return None


class SessionGraphModel(AbstractDAGModel):
    node_status_changed = Signal(object)

    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        self._session.events.node_status_changed.connect(
            lambda nodes: self.node_status_changed.emit(nodes))
        self.node_status_changed.connect(self._on_node_statuses_changed)

    # Adapter
    def _mapFromSource(self, node_id: NodeId) -> NodeName:
        return str(node_id.id)

    def _mapToSource(self, node_name: NodeName) -> NodeId:
        return NodeId(str(node_name))

    def _mapLinkToSource(self, link: Link[NodeId]) -> DirectionalLinkId:
        return (
            self._mapFromSource(link.source),
            "out",
            self._mapFromSource(link.target),
            link.inlet,
        )

    def _on_node_statuses_changed(self, changed: frozenset[NodeId]) -> None:
        # A node may have been removed while this notification was queued.
        changed = changed.intersection(self._session.nodes())
        if not changed:
            return
        self.nodesDataChanged.emit(
            [self._mapFromSource(node_id) for node_id in changed], 
            [1], 
            []
        )

    # READ
    def nodes(self) -> Iterable[NodeName]:
        return tuple(self._mapFromSource(node_id) for node_id in self._session.nodes())

    def nodeColumnCount(self, node: NodeName) -> int:
        return 2

    def nodeData(self, node_name: NodeName, column:int, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        match column:
            case 0:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        handle = self._session.operator_of(node_id)
                        if handle is None:
                            return "<No Op>"
                        return handle.name
            case 1:
                match role:
                    case Qt.ItemDataRole.DisplayRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        match status:
                            case SucceededStatus() as success:
                                return f"✨{success.duration_seconds}s"
                            case RunningStatus() as running:
                                return f"🧠..."
                            case FailedStatus() as failure:
                                return f"💥{failure.reason}"
                            case DirtyStatus():
                                return "🕸️"
                            case None:
                                return "<No Status>"

                    case Qt.ItemDataRole.ForegroundRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        match status:
                            case SucceededStatus():
                                return None
                            case RunningStatus():
                                return QColor(Qt.GlobalColor.yellow)
                            case FailedStatus():
                                return QColor(Qt.GlobalColor.red)
                            case None:
                                return None
                    
                    case Qt.ItemDataRole.EditRole:
                        node_id = self._mapToSource(node_name)
                        status: NodeStatus | None = self._session.node_status(node_id)
                        return status
            case _:
                return None

    def inlets(self, node: NodeName) -> Iterable[InletName]:
        node_id = self._mapToSource(node)
        input_inlets = self._session.attributes(node_id)
        linked_inlets = [
            link.inlet for link
            in self._session.links(node_id)
            if self._mapFromSource(link.target) == node
        ]

        signatures: dict[OperatorHandle, OperatorSignature] = {
            op: self._session.operator_signature(op)
            for op in self._session.operators()
        }

        handle = self._session.operator_of(node_id)
        if handle:
            signature = signatures.get(handle)
            declared_inlets = signature.inlets if signature is not None else {}
        else:
            declared_inlets = {}
        yield from dict.fromkeys((*declared_inlets, *input_inlets, *linked_inlets))

    def inletData(self, node: NodeName, inlet: InletName, role:int=Qt.ItemDataRole.DisplayRole) -> Any:
        attributes = list(self._session.attributes(self._mapToSource(node)))
        handle = self._session.operator_of(self._mapToSource(node))
        node_id = self._mapToSource(node)
        match role:
            case Qt.ItemDataRole.DisplayRole:
                try:
                    return f"{self._session.attribute(node_id, str(inlet))}"
                except Exception:
                    return self.EMPTY
            
            case Qt.ItemDataRole.EditRole:
                if inlet in attributes:
                    try:
                        return self._session.attribute(node_id, str(inlet))
                    except Exception:
                        return self.EMPTY
                    
                elif signature:=self._session.operator_signature(handle):
                    if str(inlet) not in signature.inlets:
                        return
                    
                    inlet_signature: InletSignature = signature.inlets[str(inlet)]

                    if inlet_signature.default!=EMPTY:
                        return inlet_signature.default
                    
                    if annotation:=inlet_signature.annotation:
                        if isinstance(annotation, str):
                            try:
                                annotation = eval(annotation)
                            except Exception:
                                pass
                        try:
                            return annotation()
                        
                        except Exception:
                            print(f"Failed to instantiate annotation for inlet {inlet!r}: {annotation!r}")
                            return self.EMPTY

            case _:
                return None

    def outlets(self, node: NodeName) -> Iterable[OutletName]:
        return ['out']

    def outletData(self, node: NodeName, outlet: OutletName, role:int) -> Any:
        return None

    def inLinks(self, target_node: NodeName, inlet: InletName) -> Iterable[DirectionalLinkId]:
        for link in self._session.links(self._mapToSource(target_node)):
            if self._mapFromSource(link.target) == target_node and link.inlet == inlet:
                yield self._mapLinkToSource(link)

    def outLinks(self, source_node: NodeName, outlet: OutletName) -> Iterable[DirectionalLinkId]:
        if outlet != "out":
            return
        for link in self._session.links(self._mapToSource(source_node)):
            src, dst, inlet = link.source, link.target, link.inlet
            if self._mapFromSource(src) == source_node:
                yield self._mapLinkToSource(link)

    def links(self) -> Iterable[DirectionalLinkId]:
        for link in self._session.links():
            yield self._mapLinkToSource(link)

    # CREATE
    def addNode(self, handle: OperatorHandle) -> NodeName:
        # generate a unique node id for the new node
        node_id = NodeId(get_random_name())
        while node_id in self._session.nodes():
            node_id = NodeId(get_random_name())

        node_name = self._mapFromSource(node_id)

        self._beginAddNodes([node_name])
        self._session.add_node(node_id, handle)
        self._endAddNodes()
        return node_name

    def addLink(
        self, source: NodeName, outlet: OutletName, target: NodeName, inlet: InletName,
    ) -> bool:
        source_id = self._mapToSource(source)
        target_id = self._mapToSource(target)
        if not self._session.can_add_link(source_id, target_id, str(inlet)):
            return False
        self._beginAddLinks([(source, outlet, target, inlet)])
        self._session.add_link(source_id, target_id, str(inlet))
        self._endAddLinks()
        return True

    # UPDATE
    def setInletData(self, node: NodeName, inlet: InletName, value: Any, role:int=Qt.ItemDataRole.EditRole) -> bool:
        if role != Qt.ItemDataRole.EditRole:
            return False

        node_id = self._mapToSource(node)

        if value is self.EMPTY:
            self._session.unset_attribute(node_id, inlet)
        else:

            self._session.set_attribute(
                node_id,
                inlet, 
                value
            )

        self.inletDataChanged.emit(node, (inlet,), [])
        return True

    # DELETE
    def removeNodes(self, nodes: Iterable[NodeName]) -> bool:
        nodes = tuple(dict.fromkeys(nodes))
        if not nodes:
            return True
        node_ids = tuple(self._mapToSource(node) for node in nodes)
        existing_nodes = set(self._session.nodes())
        for node_id in node_ids:
            if node_id not in existing_nodes:
                raise KeyError(node_id)

        removed_nodes = set(nodes)
        self.removeLinks(
            link for link in self.links()
            if link[0] in removed_nodes or link[2] in removed_nodes
        )

        self._beginRemoveNodes(nodes)
        for node_id in node_ids:
            self._session.remove_node(node_id)
        self._endRemoveNodes()
        return True

    def removeLinks(self, links: Iterable[DirectionalLinkId]) -> bool:
        links = tuple(dict.fromkeys(links))
        if not links:
            return True
        previous_inlets = {dst: tuple(self.inlets(dst)) for _, _, dst, _ in links}

        self._beginRemoveLinks(links)
        for src, outlet, dst, inlet in links:
            self._session.remove_link(
                self._mapToSource(src), self._mapToSource(dst), cast(str, inlet)
            )
        self._endRemoveLinks()
        for node, inlets in previous_inlets.items():
            if tuple(self.inlets(node)) != inlets:
                self.inletsReset.emit(node)
        return True


#########
# Views #
#########
class ScriptView(QWidget):
    _status_changed = Signal(object)
    _script_changed = Signal(str)

    def __init__(self, session: ExecutionSession, parent:QWidget|None=None):
        super().__init__(parent=parent)
        self._session = session
        self._session.events.script_changed.connect(
            lambda script: self._script_changed.emit(script))
        self._script_changed.connect(self.on_script_changed)

        self._editor_widget = ScriptEditAdvanced(parent=self)
        self._editor_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._editor_widget.setPlainText(self._session.get_script())
        self._editor_widget.textChanged.connect(self.on_editor_text_changed)

        self._session.events.script_status_changed.connect(
            lambda status: self._status_changed.emit(status))
        self._status_changed.connect(self.on_script_status_changed)
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter()
        splitter.addWidget(self._editor_widget)
        
        self._cataloge_model = OperatorCatalogModel(session=session)
        self._operator_list_view = QListView()
        self._operator_list_view.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self._operator_list_view.setSizeAdjustPolicy(QListView.SizeAdjustPolicy.AdjustToContents)
        self._operator_list_view.setModel(self._cataloge_model)
        splitter.addWidget(self._operator_list_view)
        splitter.setStretchFactor(0, 1)   # editor takes the extra space
        splitter.setStretchFactor(1, 0)   # list stays at its preferred size
        
        main_layout.addWidget(splitter)
        self.setLayout(main_layout)
        self.statusbar = QStatusBar(parent=self)
        self.statusbar.setSizeGripEnabled(False)
        self.statusbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        main_layout.addWidget(self.statusbar)

    def on_script_status_changed(self, new_status):
        # A queued notification may describe an older edit. Read current state.
        new_status = self._session.get_script_status()
        print(new_status)
        match new_status:
            case DirtyStatus():
                self.statusbar.setStyleSheet("")
                self.statusbar.clearMessage()
            case SucceededStatus() as success:
                self.statusbar.setStyleSheet("")
                self.statusbar.showMessage(f"Script compiled in {success.duration_seconds}s")
            case FailedStatus() as failure:
                self.statusbar.setStyleSheet(
                    "QStatusBar { color: red; }"
                )
                self.statusbar.showMessage(f"{failure.reason}")

    def on_editor_text_changed(self):
        if self._session.get_script() == self._editor_widget.toPlainText():
            return
        self._session.set_script(self._editor_widget.toPlainText())

    def on_script_changed(self, new_script:str):
        if self._editor_widget.toPlainText() == self._session.get_script():
            return
        self._editor_widget.blockSignals(True)
        self._editor_widget.setPlainText(self._session.get_script())
        self._editor_widget.blockSignals(False)


class EagerNodeDataDelegate(NodeDataViewerDelegate):
    """Creates, fills and destroys the editor that displays a node's data."""

    def createEditor(
        self, parent: QWidget | None, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> DisplayWidget:
        return DisplayWidget(parent)

    def setEditorData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        status = model.nodeData(node, column, Qt.ItemDataRole.EditRole)
        match status:
            case SucceededStatus() as success:
                editor.display(success.value)
            case FailedStatus() as failed:
                editor.display(failed.reason)
            case _:
                editor.display(f"{status!r}")

    def setModelData(
        self, editor: DisplayWidget, model: AbstractDAGModel, node: NodeName, column: int,
    ) -> None:
        pass

    def destroyEditor(self, editor: QWidget) -> None:
        editor.setParent(None)  # leave the layout at once, deleteLater is deferred
        editor.deleteLater()


class EngineView(QWidget):
    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        
        main_layout = QVBoxLayout(self)
        margins = main_layout.contentsMargins()
        margins.setTop(0)
        main_layout.setContentsMargins(margins)
        self.setLayout(main_layout)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        main_layout.addWidget(splitter)
        self._timeslider = TimeSlider(start_frame=1, end_frame=100)
        main_layout.addWidget(self._timeslider)

        self._script_view = ScriptView(session=session)
    
        splitter.addWidget(self._script_view)

        self._graphmodel:SessionGraphModel = SessionGraphModel(session=session)
        self._selection = GraphSelectionModel(self._graphmodel)
        self._selection.currentNodeChanged.connect(self._on_current_node_changed)
        self._graphview = GraphViewWithInspector()

        self._graphview.setModel(self._graphmodel)
        self._graphview.setSelectionModel(self._selection)
        self._graphview.nodeRequested.connect(self.open_new_node_dialog)
        self._graphview.linkRequested.connect(self._add_link)
        
        splitter.addWidget(self._graphview)
        execution_strategy_label = QLabel(f"{self._session._executor.__class__.__name__}")
        execution_strategy_label.setStyleSheet("""
        color: rgba(0, 100, 170, 0.5);
        """)
        execution_strategy_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        execution_strategy_label.setParent(self._graphview)
        
        self._node_data_viewer = NodeDataViewer()
        self._node_data_viewer.setDelegate(EagerNodeDataDelegate())
        
        self._node_data_viewer.setDisplayColumn(1)
        self._node_data_viewer.setModel(self._graphmodel)
        self._node_data_viewer.setSelectionModel(self._selection)
        splitter.addWidget(self._node_data_viewer)

        splitter.setSizes([1000, 1000, 1000])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 3)

        delete_node_action = QAction("Delete Node", parent=self)
        delete_node_action.setShortcut("Delete")
        delete_node_action.triggered.connect(lambda: self._graphmodel.removeNodes(self._selection.selectedNodes()))
        self.addAction(delete_node_action)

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
        operators_model = self._script_view._cataloge_model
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


class MainWindow(AbstractDocumentWindow[ExecutionSession],):
        file_filter = "GraphCook documents (*.cook.json)"

        def sizeHint(self) -> QSize:
            return QSize(2200, 720)

        def deserializeDocumentModel(self, content: bytes | None) -> ExecutionSession:
            if content is None:
                session = ExecutionSession(strategy=EagerGraphExecutorStrategy)
            else:
                data = json.loads(content.decode("utf-8"))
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

        def createDocumentView(self, document: ExecutionSession) -> EngineView:
            view = EngineView(session=document)
            document.start()
            return view

        def serializeDocumentModel(self, document: ExecutionSession) -> bytes:
            data = document.asdict()
            return json.dumps(
                data, indent=2, ensure_ascii=False
            ).encode("utf-8")

        def destroyDocumentModel(self, document: ExecutionSession) -> None:
            document.stop()

        def destroyDocumentView(self, view: QWidget) -> None:
            view.deleteLater()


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
    window = MainWindow(settings)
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
