from typing import Callable, cast, Any
from bidict import bidict

from qtpy.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout, 
    QFrame, 
    QGraphicsColorizeEffect,
    QLabel,
    QLineEdit,
    QMenu,
    QStackedWidget, 
    QVBoxLayout, 
    QWidget
)

from qtpy.QtCore import (
    QEvent, 
    QObject, 
    Qt, 
    Signal, 
    SignalInstance,
    Slot
)
from qtpy.QtGui import (
    QContextMenuEvent, 
    QAction,
    QFont
)

from myqtx.widgets import QHLine, QHeading

from ..models.abstract_dag_model import AbstractDAGModel, NodeName, InletName
from ..models.graph_selection_model import GraphSelectionModel
from ..views.node_inspector_delegate import NodeInspectorDelegate


class QExpressionDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        namespace: dict | None = None,
    ):
        super().__init__(parent)

        self.setWindowTitle("Set by Expression")
        self.resize(450, 120)

        self._namespace = namespace if namespace is not None else {}
        self._value = None

        self._editor = QLineEdit()
        self._editor.setPlaceholderText("Enter a Python expression...")

        self._preview = QLabel()
        self._preview.setWordWrap(True)
        self._preview.setTextFormat(Qt.TextFormat.PlainText)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )

        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self._editor)
        layout.addWidget(self._preview)
        layout.addWidget(self._buttons)

        self._editor.textChanged.connect(self._evaluate)
        self._evaluate(self._editor.text())

    def _evaluate(self, expression: str):
        ok = self._buttons.button(
            QDialogButtonBox.StandardButton.Ok
        )

        ok.setEnabled(False)
        self._value = None

        if not expression.strip():
            self._preview.setText("Enter an expression")
            return

        try:
            value = eval(expression, self._namespace)
            preview = repr(value)
        except Exception as error:
            self._preview.setText(
                f"{type(error).__name__}: {error}"
            )
            self._preview.setStyleSheet("color: #e05252;")
        else:
            self._value = value
            self._preview.setText(preview)
            self._preview.setStyleSheet("")
            ok.setEnabled(True)

    def value(self) -> object:
        return self._value

    def expression(self) -> str:
        return self._editor.text()


class NodeInspectorView(QFrame):
    EMPTY = None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameStyle(QFrame.Shape.StyledPanel | QFrame.Shadow.Raised)
        self._model: AbstractDAGModel | None = None
        self._selection_model: GraphSelectionModel | None = None
        self._current_node: NodeName | None = None
        self._model_connections: list[tuple[SignalInstance, Callable]] = []
        self._selection_connections: list[tuple[SignalInstance, Callable]] = []
        self._editor_connections: list[tuple[SignalInstance, Callable]] = []
        self._delegate = NodeInspectorDelegate(self)
        self._delegate.EMPTY = self.EMPTY

        # Labels and editors for each inlet
        self._labels: bidict[InletName, QWidget] = bidict()
        self._editors: dict[InletName, QWidget] = {}
        
        # Stacked widgets for each inlet to switch between editor and connection label
        self._inlet_stacks: dict[InletName, QStackedWidget] = {}
        self._connection_labels: dict[InletName, QLabel] = {}
        

        # Layout
        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(16)

        ## heading
        self._heading = QFrame(self)
        self._heading.setFrameShape(QFrame.Shape.NoFrame)
        # self._heading.setFrameStyle(QFrame.Shape.StyledPanel | QFrame.Shadow.Sunken)
        
        heading_layout = QVBoxLayout(self._heading)
        heading_layout.setContentsMargins(0,0,0,0)
        heading_layout.setSpacing(2)


        # self._title = QLabel("- no selection -", self._heading)
        # font = self._title.font()
        # font.setBold(True)
        # font.setPointSize(int(font.pointSize() * 1.25))
        # self._title.setFont(font)
        self._title = QHeading("- no selection -", 1, self._heading)
        heading_layout.addWidget(self._title)

        self._subtitle = QLabel("- info -", self._heading)
        font = self._subtitle.font()
        font.setPointSize(max(1, font.pointSize() - 1))
        self._subtitle.setFont(font)
        heading_layout.addWidget(self._subtitle)

        main_layout.addWidget(self._heading)


        # separator = QFrame(self)
        # separator.setFrameShape(QFrame.Shape.HLine)
        # separator.setFrameShadow(QFrame.Shadow.Sunken)
        main_layout.addWidget(QHLine())
        main_layout.addWidget(QHeading("Inlets", 3))

        main_layout.addStrut(16)

        ## Body
        self._inlets_form = QFormLayout()
        self._inlets_form.setSpacing(8)
        main_layout.addLayout(self._inlets_form)

        main_layout.addStretch()

    def setModel(self, model: AbstractDAGModel | None) -> None:
        """Install a model and a fresh selection model; None clears the inspector."""
        if model is self._model:
            return

        self.setSelectionModel(None)

        for signal, slot in self._model_connections:
            signal.disconnect(slot)

        self._model_connections.clear()
        self._model = model

        if model is not None:
            self._model_connections = [
                (model.nodesRemoved, self._handle_nodes_removed),
                (model.inletsReset, self._handle_inlets_reset),
                (model.inletDataChanged, self._handle_inlet_data_change),
                (model.linksAdded, self._handle_connections_changed),
                (model.linksRemoved, self._handle_connections_changed),
                (model.linksReset, self._handle_connections_changed),
            ]
            for signal, slot in self._model_connections:
                signal.connect(slot)

        # Replace rather than retarget the old selection model: other views
        # may still share it. Parent the default selection model to this view.
        self.setSelectionModel(
            GraphSelectionModel(model, parent=self) if model is not None else None
        )

    def model(self) -> AbstractDAGModel | None:
        return self._model

    def selectionModel(self) -> GraphSelectionModel | None:
        return self._selection_model

    def setSelectionModel(self, selection_model: GraphSelectionModel | None) -> None:
        """Use a selection model for this model, preserving the previous one."""
        if selection_model is not None and (
            self._model is None or selection_model.model() is not self._model
        ):
            raise ValueError("The selection model must use the inspector's model")

        if selection_model is self._selection_model:
            return

        for signal, slot in self._selection_connections:
            signal.disconnect(slot)
            
        self._selection_connections.clear()
        self._selection_model = selection_model

        if selection_model is not None:
            self._selection_connections = [
                (selection_model.currentNodeChanged, self._on_current_node_changed)
            ]
            for signal, slot in self._selection_connections:
                signal.connect(slot)

        # A shared selection model may already have a current node.
        current = selection_model.currentNode() if selection_model is not None else None
        self._on_current_node_changed(current, self._current_node)

    def _rebuild_inlets_form(self) -> None:
        self._clear_inlets_form()

        if self._current_node is not None:
            self._build_inlets_form()

    def setDelegate(self, delegate: NodeInspectorDelegate) -> None:
        if delegate is self._delegate:
            return

        self._delegate = delegate
        self._delegate.EMPTY = self.EMPTY
        self._rebuild_inlets_form()

    def delegate(self) -> NodeInspectorDelegate:
        return self._delegate

    def setCurrentNode(self, node: NodeName | None) -> None:
        if self._selection_model is None:
            if node is not None:
                raise ValueError("Set a model and selection model before selecting a node")
            return

        self._selection_model.setCurrentNode(node)

    def _on_current_node_changed(self, node: NodeName | None, previous: NodeName | None) -> None:
        self._clear_inlets_form()
        self._current_node = node

        if node is None:
            self._title.setText("- no selection -")
            self._subtitle.setText("- info -")
            return

        assert self._model is not None
        self._title.setText(self._model.nodeHeaderData(node, Qt.ItemDataRole.DisplayRole))
        self._subtitle.setText(self._model.nodeData(node, 0, Qt.ItemDataRole.DisplayRole))
        self._build_inlets_form()

    def _clear_inlets_form(self) -> None:
        for signal, handler in self._editor_connections:
            signal.disconnect(handler)
        self._editor_connections.clear()

        for inlet, editor in self._editors.items():
            self._inlet_stacks[inlet].removeWidget(editor)
            editor.setParent(None)
            self._delegate.destroyEditor(self._model, self._current_node, inlet, editor)

        self._editors.clear()
        self._labels.clear()
        self._inlet_stacks.clear()
        self._connection_labels.clear()

        while self._inlets_form.rowCount():
            self._inlets_form.removeRow(0)

    def _build_inlets_form(self) -> None:
        assert self._model is not None
        node = self._current_node
        assert node is not None

        for inlet in self._model.inlets(node):
            self._build_inlet_row(node, inlet)

    def _build_inlet_row(self, node: NodeName, inlet: InletName) -> None:
        assert self._model is not None

        label = QLabel(str(inlet))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.installEventFilter(self)
        self._labels[inlet] = label

        editor = self._delegate.createEditor(self._model, node, inlet)
        self._editors[inlet] = editor

        connection_label = QLabel()
        connection_label.setTextFormat(Qt.TextFormat.RichText)
        # connection_label.setWordWrap(True)
        self._connection_labels[inlet] = connection_label

        stack = QStackedWidget()
        stack.addWidget(editor)
        stack.addWidget(connection_label)
        self._inlet_stacks[inlet] = stack
        self._inlets_form.addRow(label, stack)

        # Populate before connecting signals to avoid writing back during setup.
        self._delegate.setEditorData(self._model, node, inlet, editor)
        self._update_inlet_presentation(node, inlet)

        user_property = editor.metaObject().userProperty()
        if user_property.isValid() and user_property.hasNotifySignal():
            signal_name = bytes(user_property.notifySignal().name()).decode()
            signal = getattr(editor, signal_name)

            def handle_change(*_args: Any) -> None:
                assert self._model is not None
                self._delegate.setModelData(self._model, node, inlet, editor)

            signal.connect(handle_change)
            self._editor_connections.append((signal, handle_change))

    def _update_inlet_presentation(
        self, node: NodeName, inlet: InletName,
    ) -> None:
        assert self._model is not None

        editor = self._editors.get(inlet)
        if editor is None:
            return

        links = list(self._model.inLinks(node, inlet))
        is_connected = bool(links)
        is_empty = (
            self._model.inletData(node, inlet, Qt.ItemDataRole.EditRole)
            is self.EMPTY
        )

        stack = self._inlet_stacks[inlet]
        connection_label = self._connection_labels[inlet]

        editor.setEnabled(not is_connected)

        effect = editor.graphicsEffect()
        if effect is not None:
            effect.setEnabled(is_connected or is_empty)

        if links:
            sources = ", ".join(
                f"{source}.{outlet}"
                for source, outlet, _, _ in links
            )
            connection_label.setText(f"🔗 <i>{sources}</i>")
            # connection_label.setTextFormat(Qt.TextFormat.RichText)
            tooltip = (
                f"Value supplied by {sources}.\n"
                "Right-click the inlet name and choose Disconnect "
                "to edit manually."
            )
            connection_label.setToolTip(tooltip)
            self._labels[inlet].setToolTip(tooltip)
            stack.setCurrentWidget(connection_label)
        else:
            connection_label.clear()
            connection_label.setToolTip("")
            self._labels[inlet].setToolTip("")
            stack.setCurrentWidget(editor)

    def eventFilter(self, a0: QObject|None, a1: QEvent|None) -> bool:
        if self._model is None:
            return super().eventFilter(a0, a1)
        watched = a0
        event = a1
        
        if watched is not None and event is not None and event.type() == QEvent.Type.ContextMenu:

            # create context menu
            if watched not in self._labels.inverse:
                return False
            label = cast(QLabel, watched)
            
            menu = QMenu(self) # use the inspector widget as parent, its not removed, while the editors might rebuild
            inlet_name = self._labels.inverse[label]
            node_name = self._current_node

            # unset
            is_set = self._model.inletData(node_name, inlet_name, Qt.ItemDataRole.EditRole) is not self.EMPTY
            unset_action = QAction("Unset", menu)
            unset_action.setEnabled(is_set)
            def set_inlet_empty():
                assert self._model is not None
                self._model.setInletData(node_name, inlet_name, self.EMPTY, Qt.ItemDataRole.EditRole)
            unset_action.triggered.connect(set_inlet_empty)
            menu.addAction(unset_action)

            # disconnect
            is_connected = bool(list(self._model.inLinks(node_name, inlet_name)))
            disconnect_action = QAction("Disconnect", menu)
            disconnect_action.setEnabled(is_connected)
            def disconnect_inlet():
                assert self._model is not None
                links = list(self._model.inLinks(node_name, inlet_name))
                self._model.removeLinks(links)
            disconnect_action.triggered.connect(disconnect_inlet)
            menu.addAction(disconnect_action)

            # set by expression
            set_expression_action = QAction("Set by Expression", menu)

            def set_inlet_by_expression():
                dialog = QExpressionDialog(
                    parent=menu.parentWidget(),
                    namespace=globals().copy(),
                )
                dialog.setWindowTitle(f"Set Expression for {inlet_name}")

                if dialog.exec() == QDialog.DialogCode.Accepted:
                    assert self._model is not None
                    self._model.setInletData(
                        node_name,
                        inlet_name,
                        dialog.value(),
                        Qt.ItemDataRole.EditRole,
                    )

            set_expression_action.triggered.connect(set_inlet_by_expression)
            menu.addAction(set_expression_action)

            # show context menu
            event.accept()
            try:
                menu.exec(event.globalPos())
            finally:
                menu.deleteLater()

            return True

        return super().eventFilter(watched, event)

    def _handle_nodes_removed(self, nodes: tuple[NodeName, ...]) -> None:
        if self._current_node in nodes:
            self.setCurrentNode(None)

    def _handle_inlets_reset(self, node: NodeName) -> None:
        if node == self._current_node:
            self._rebuild_inlets_form()

    def _handle_inlet_data_change(
        self, node: NodeName, inlets: tuple[InletName, ...], roles: list[int],
    ) -> None:
        assert self._model is not None

        if node != self._current_node:
            return
        
        for inlet in inlets:
            self._update_inlet_presentation(node, inlet)
            if inlet in self._editors:
                self._delegate.setEditorData(self._model, node, inlet, self._editors[inlet])

    def _handle_connections_changed(self, *_args: object) -> None:
        if self._current_node is not None:
            for inlet in self._editors:
                self._update_inlet_presentation(self._current_node, inlet)
