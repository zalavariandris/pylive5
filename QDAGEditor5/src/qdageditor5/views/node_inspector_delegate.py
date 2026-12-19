import pathlib
from typing import Any
import inspect
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import QFileDialog, QGraphicsOpacityEffect, QLabel
from qtpy.QtCore import Qt, QObject, QSignalBlocker
from qtpy.QtWidgets import  (
    QDoubleSpinBox, 
    QLineEdit, 
    QSpinBox,
    QWidget
)

from ..models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName, 
    InletName,
    OutletName
)

from ..core.inspector_roles import InspectorRoles

from myqtx.widgets import QPathEdit

class NodeInspectorDelegate(QObject):
    EMPTY = None

    def __init__(self, parent:QObject|None=None):
        super().__init__(parent=parent)
        self._model = None

    def _datatype(
        self, model: AbstractDAGModel, node: NodeName, inlet: InletName,
    ) -> object:
        datatype = model.inletData(node, inlet, InspectorRoles.EditTypeRole)
        if (
            datatype is not None
            and datatype is not Any
            and datatype is not inspect.Parameter.empty
        ):
            return datatype

        value = model.inletData(node, inlet, Qt.ItemDataRole.EditRole)
        if value is not self.EMPTY:
            return type(value)

        default = model.inletData(node, inlet, InspectorRoles.DefaultValueRole)
        if default is not None and default is not inspect.Parameter.empty:
            return type(default)

        return None

    def createEditor(self, model:AbstractDAGModel, node: NodeName, inlet: InletName) -> QWidget:
        datatype = self._datatype(model, node, inlet)

        # match editor based on datatype
        editor:QWidget|None = None
        if datatype is str:
            editor = QLineEdit()

        if datatype is int:
            editor = QSpinBox()
            editor.setRange(-(2**31), 2**31 - 1)
            editor.clear()

        if datatype is float:
            editor = QDoubleSpinBox()
            editor.setRange(-999, 999)
            editor.clear()

        optional_path = datatype == (pathlib.Path | None)
        if optional_path or (
            isinstance(datatype, type) and issubclass(datatype, pathlib.Path)
        ):
            editor = QPathEdit(allow_none=optional_path)
            effect = QGraphicsOpacityEffect(editor)
            effect.setOpacity(0.5)
            effect.setEnabled(False)
            editor.setGraphicsEffect(effect)


        if editor is None:
            if datatype is None:
                reason = "No edit type specified."
                details = "No edit type is available from the model, value, or default."
            else:
                type_name = datatype.__name__ if isinstance(datatype, type) else str(datatype)
                reason = f"No editor available for: {type_name!r}"
                details = f"This delegate does not support creating an editor for {type_name}."
            label = QLabel(reason)
            label.setToolTip(details)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
            return label

        return editor

    def setEditorData(self, model:AbstractDAGModel, node: NodeName, inlet: InletName, editor: QWidget) -> None:
        value = model.inletData(node, inlet, Qt.ItemDataRole.EditRole)
        is_empty = value is self.EMPTY

        with QSignalBlocker(editor):
            if isinstance(editor, QPathEdit):
                if editor.getPath() != value:
                    editor.setPath(value)
                effect = editor.graphicsEffect()
                if effect is not None:
                    effect.setEnabled(is_empty)
                return

            metaobject = editor.metaObject()
            if metaobject is None:
                return

            user_property = metaobject.userProperty()
            if not user_property.isValid():
                return

            if is_empty:
                try:
                    editor.clear()
                except AttributeError:
                    pass
            else:
                # write the value to the widget's user property
                if user_property.read(editor) != value:
                    user_property.write(editor, value)

    def setModelData(self, model:AbstractDAGModel, node: NodeName, key: InletName, editor: QWidget) -> None:
        if isinstance(editor, QPathEdit):
            model.setInletData(node, key, editor.getPath(), Qt.ItemDataRole.EditRole)
            return

        metaobject = editor.metaObject()
        if metaobject is None:
            return
        
        user_property = metaobject.userProperty()
        if not user_property.isValid():
            return
        
        new_value = user_property.read(editor)
        model.setInletData(node, key, new_value, Qt.ItemDataRole.EditRole)

    def destroyEditor(self, model:AbstractDAGModel, node: NodeName, inlet: InletName, editor: QWidget, ) -> None:
        editor.deleteLater()