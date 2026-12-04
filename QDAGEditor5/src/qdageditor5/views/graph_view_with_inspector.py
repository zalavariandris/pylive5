from qdageditor5.models.abstract_dag_model import AbstractDAGModel

from .directional_graph_view_5 import DirectionalGraphView5
from .node_inspector_view import NodeInspectorView
from qtpy.QtCore import Qt
from qtpy.QtGui import QColor, QPalette
from qtpy.QtWidgets import QFrame, QVBoxLayout, QGraphicsDropShadowEffect


class GraphViewWithInspector(DirectionalGraphView5):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.inspector = NodeInspectorView(parent=self)
        self.inspector.setAttribute(
            Qt.WidgetAttribute.WA_NoMousePropagation,
            True,
        )
        # style inspector
        self.inspector.setFrameStyle(
            QFrame.Shape.StyledPanel | QFrame.Shadow.Plain
        )
        # self.inspector.setAutoFillBackground(False)

        palette = self.inspector.palette()
        palette.setBrush(
            QPalette.ColorRole.Base,
            palette.brush(QPalette.ColorRole.Window),
        )
        self.inspector.setPalette(palette)

        inspector_layout = QVBoxLayout(self)
        inspector_layout.setContentsMargins(16, 16, 16, 16)
        inspector_layout.addWidget(
            self.inspector,
            alignment=Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
        )

        # add shadow
        inspector_shadow = QGraphicsDropShadowEffect(parent=self.inspector)
        shadow_color = QColor(0, 0, 0, 128)
        inspector_shadow.setColor(shadow_color)
        inspector_shadow.setBlurRadius(16)
        inspector_shadow.setOffset(2, 2)
        self.inspector.setGraphicsEffect(inspector_shadow)
        
        self.inspector.hide()

    def setModel(self, model: AbstractDAGModel | None):
        super().setModel(model)
        self.inspector.setModel(model)

    def setSelectionModel(self, selection_model) -> None:
        super().setSelectionModel(selection_model)
        self.inspector.setSelectionModel(selection_model)

    def _handleCurrentNodeChanged(self, current, previous) -> None:
        print("handle", current, previous)
        super()._handleCurrentNodeChanged(current, previous)
        if current:
            self.inspector.show()
            
        else:
            self.inspector.hide()

    def _handle_nodesSelectionChanged(self, selected, deselected) -> None:
        super()._handle_nodesSelectionChanged(selected, deselected)
        if self.selectionModel() is None:
            return

        if self.selectionModel().currentNode() in selected:
            self.inspector.show()

        if self.selectionModel().currentNode() in deselected:
            self.inspector.hide()
            