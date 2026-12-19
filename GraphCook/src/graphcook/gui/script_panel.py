from qtpy.QtCore import QAbstractListModel, QModelIndex, Qt, Signal
from qtpy.QtWidgets import QListView, QPushButton, QSizePolicy, QSplitter, QStatusBar, QVBoxLayout, QWidget
from graphcook.engine.staged_observable_engine4 import ExecutionSession, OperatorHandle

from QtScriptEditorAdvanced import ScriptEditAdvanced

from graphcook.engine.staged_observable_engine4 import (
    ExecutionSession,
    OperatorHandle, 
    NodeStatus,
    SucceededStatus, 
    FailedStatus, 
    DirtyStatus, 
    RunningStatus,
)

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
        mark_dirty_button = QPushButton("Mark Script Dirty", parent=self)
        mark_dirty_button.clicked.connect(
            lambda: self._session.mark_script_dirty()
        )
        main_layout.addWidget(mark_dirty_button)
        
        self.statusbar = QStatusBar(parent=self)
        self.statusbar.setSizeGripEnabled(False)
        self.statusbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        main_layout.addWidget(self.statusbar)

        self.setLayout(main_layout)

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
