
from __future__ import annotations

from functools import reduce
from collections.abc import Iterable, Sequence
from typing import NamedTuple, Literal
from dataclasses import dataclass

from qdageditor5.core.item_data_roles import SocketDataRole
from qdageditor5.utils.graph_layouts.graph_layout_with_grandalf import layout_graph_model_with_grandalf
from qdageditor5.models.abstract_dag_model import AbstractDAGModel, InletName, NodeName, OutletName, DirectionalLinkId

from qdageditor5.models.graph_selection_model import GraphSelectionModel
from qtpy.QtCore import (
    QObject,
    QRect, 
    Qt, 
    Signal, 
    Slot, 
    QPoint,
    QEvent,
    QRectF,
    QPointF,
    QLineF,
    QSize
)

from qtpy.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QFontMetricsF,
    QPaintEvent,
    QPainter,
    QMouseEvent,
    QPainterPath,
    QPainterPathStroker,
    QPalette,
    QPen,
    QPixmap, 
    QTransform,
    QWheelEvent, 
    QKeyEvent,
    QAction
)

from qtpy.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMenu,
    QStyle,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
    QAction
)

from .styled_graph_node_delegate import StyledGraphNodeDelegate

from qdageditor5.utils import geo


NodeId = NodeName
InletId = tuple[NodeName, InletName]
OutletId = tuple[NodeName, OutletName]

class _GraphItemId(NamedTuple):
    kind: Literal['node', 'inlet', 'outlet', 'tail', 'head']
    item: NodeId | InletId | OutletId | DirectionalLinkId

@dataclass
class _NodeItemCache:
    """View-owned node state in local coordinates; labels stay in the delegate."""

    bounding_rect: QRectF | None = None
    shape: QPainterPath | None = None


@dataclass
class _LinkItemCache:
    """Link geometry in the target node's coordinate system."""

    bounding_rect: QRectF | None = None
    shape: QPainterPath | None = None

@dataclass
class _InletItemCache:
    """Resolved visibility and node-local geometry; hidden inlets have empty geometry."""

    hidden: bool | None = None
    position: QPointF | None = None
    bounding_rect: QRectF | None = None
    shape: QPainterPath | None = None


@dataclass
class _OutletItemCache:
    """Outlet geometry relative to the parent node's origin."""

    position: QPointF | None = None
    bounding_rect: QRectF | None = None
    shape: QPainterPath | None = None


@dataclass
class DraggingNodeToolData:
    _dragged_nodes: list[NodeName]
    _original_positions: dict[NodeName, QPointF]
    _mouse_start_pos: QPointF

@dataclass
class LinkingToolData:
    _source: _GraphItemId
    _target: _GraphItemId | QPointF

@dataclass
class RectSelectionToolData:
    _start_pos: QPointF
    _end_pos: QPointF

@dataclass
class PanAndZoomToolData:
    _mouse_begin_pos: QPointF
    _pan_begin: QPointF
    _zoom_begin: float

def _bounding_rect(rects: list[QRectF]) -> QRectF:
    if not rects:
        return QRectF()
    united_rect = rects[0]
    for rect in rects[1:]:
        united_rect = united_rect.united(rect)
    return united_rect


class DirectionalGraphView5(QFrame):
    linkRequested = Signal(object, object, object, object) # source, outlet, target, inlet
    nodeRequested = Signal(QPointF, object) # scene_pos, tuple[NodeName, OutletName] | None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFrameShadow(QFrame.Shadow.Sunken)
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._model: AbstractDAGModel | None = None
        self._model_connections = []
        self._selection_model: GraphSelectionModel | None = None
        self._selection_model_connections = []
        self._nodes_delegate = StyledGraphNodeDelegate()

        # Positions for nodes whose model does not provide one.
        self._node_positions: dict[NodeName, QPointF] = {}

        # cache
        self._node_item_cache: dict[NodeName, _NodeItemCache] = {}
        self._inlet_item_cache: dict[NodeName, dict[InletName, _InletItemCache]] = {}
        self._outlet_item_cache: dict[NodeName, dict[OutletName, _OutletItemCache]] = {}
        self._link_item_cache: dict[DirectionalLinkId, _LinkItemCache] = {}

        # Bounds of the body, ports and port labels, relative to the node origin.
        self._node_local_painted_rects: dict[NodeName, QRectF] = {}
        self._geometry_metrics: QFontMetrics | None = None
        self._hovered_item: _GraphItemId | None = None

        self._tool: DraggingNodeToolData | LinkingToolData | RectSelectionToolData | PanAndZoomToolData | None = None

        self._press_pos: QPointF | None = None
        self._pressed:bool = False

        self.setMouseTracking(True)
        self.setWindowTitle(DirectionalGraphView5.__name__)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus) # required for the WidgetWithChildrenShortcut action to trigger

        self._pan = QPointF(0, 0)
        self._zoom = 1.0

        self._center_nodes_action = QAction("Fit Nodes", self)
        self._center_nodes_action.setShortcut("f")
        self._center_nodes_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._center_nodes_action.triggered.connect(lambda: self.fitNodes())
        self.addAction(self._center_nodes_action)

        self._layout_action = QAction("Layout Nodes", self)
        self._layout_action.setShortcut("l")
        self._layout_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._layout_action.triggered.connect(lambda: self.layout_nodes())
        self.addAction(self._layout_action)

    def setModel(self, model: AbstractDAGModel|None):
        if self._model is not None:
            for signal, slot in self._model_connections:
                signal.disconnect(slot)
            self._model_connections.clear()

        self._node_positions.clear()
        self._node_item_cache.clear()
        self._inlet_item_cache.clear()
        self._outlet_item_cache.clear()
        self._link_item_cache.clear()

        self._node_local_painted_rects.clear()
        self._geometry_metrics = None
        if model is not None:
            self._model_connections = [
                (model.modelReset,
                    self._on_model_reset),

                (model.nodesDataChanged, self._on_node_presentation_changed),
                (model.inletsReset, self._on_ports_changed),
                (model.outletsReset, self._on_ports_changed),
                (model.inletDataChanged, self._on_inlet_data_changed),
                (model.nodesRemoved, self._on_nodes_removed),

                (model.nodeAboutToMove, 
                    lambda node: self.updateScene(
                        self._get_affected_rect(node))),

                (model.nodeMoved, self._on_node_moved),

                (model.nodesAdded, 
                    lambda nodes: self.updateScene(
                        _bounding_rect([self._get_affected_rect(node) 
                                   for node in nodes]))),

                (model.nodesAboutToBeRemoved, 
                    lambda nodes: self.updateScene(
                        _bounding_rect([self._get_affected_rect(node) 
                                   for node in nodes]))),

                (model.linksAdded, self._on_links_changed),
                (model.linksRemoved, self._on_links_changed),
                (model.linksReset, self._on_links_reset),

                (model.linksAboutToBeRemoved, 
                    lambda links: [self.updateScene(
                        _bounding_rect([self._linkSceneRect(link).adjusted(-2, -2, 2, 2)
                                   for link in links]))]),
            ]
            outlet_data_changed = getattr(model, "outletDataChanged", None)
            if outlet_data_changed is not None:
                self._model_connections.append(
                    (outlet_data_changed, self._on_outlet_data_changed)
                )
            for signal, slot in self._model_connections:
                signal.connect(slot)
        self._model = model
        self.layout_nodes()
        self.fitNodes()
        self.update()

    def _on_node_presentation_changed(
        self, nodes: Iterable[NodeName], columns: Sequence[int]=[], roles: Sequence[int] = (),
    ) -> None:
        nodes = tuple(nodes)
        for node in nodes:
            self._node_item_cache.pop(node, None)
            self._inlet_item_cache.pop(node, None)
            self._outlet_item_cache.pop(node, None)
            self._node_local_painted_rects.pop(node, None)
        self._invalidateLinkCaches(nodes)
        # Port changes move links and can shrink old painted bounds. Invalidate
        # the whole view so both old and new geometry are repainted.
        self.update()

    def _invalidateLinkCaches(self, nodes: Iterable[NodeName]) -> None:
        nodes = set(nodes)
        for link in tuple(self._link_item_cache):
            source, _, target, _ = link
            if source in nodes or target in nodes:
                self._link_item_cache.pop(link)

    def _on_node_moved(self, node: NodeName) -> None:
        # Local node and port geometry stays valid; incident links change shape.
        self._invalidateLinkCaches((node,))
        self.updateScene(self._get_affected_rect(node))

    def _on_ports_changed(self, node: NodeName) -> None:
        self._on_node_presentation_changed([node])

    def _on_inlet_data_changed(
        self, node: NodeName, inlets: Sequence[InletName], roles: Sequence[int],
    ) -> None:
        #todo: consider repainting the inlet only instead of the whole node
        self._on_node_presentation_changed([node])

    def _on_outlet_data_changed(
        self, node: NodeName, outlets: Sequence[OutletName], roles: Sequence[int],
    ) -> None:
        self._on_node_presentation_changed([node])

    def _on_nodes_removed(self, nodes: Iterable[NodeName]) -> None:
        nodes = tuple(nodes)

        # Deleted nodes may still be referenced by hover or drag state.
        self._hovered_item = None
        self._tool = None
        self._press_pos = None
        self._pressed = False

        for node in nodes:
            self._node_positions.pop(node, None)

        self._on_node_presentation_changed(nodes)

    def _on_links_changed(self, links: Sequence[DirectionalLinkId]) -> None:
        # Connections reveal hidden inlets and can move every port on a node.
        targets = {target for _, _, target, _ in links}
        self._on_node_presentation_changed(targets)

    def _on_links_reset(self) -> None:
        self._link_item_cache.clear()
        if self._model is not None:
            self._on_node_presentation_changed(self._model.nodes())

    def _on_model_reset(self) -> None:
        """Discard interactions whose node/link references may be stale."""
        self._node_positions.clear()
        self._node_item_cache.clear()
        self._inlet_item_cache.clear()
        self._outlet_item_cache.clear()
        self._link_item_cache.clear()
        self._node_local_painted_rects.clear()
        self._tool = None
        self._hovered_item = None
        self._press_pos = None
        self._pressed = False
        self.update()

    def setSelectionModel(self, selection_model: GraphSelectionModel|None):
        if self._selection_model is not None:
            for signal, slot in self._selection_model_connections:
                signal.disconnect(slot)
            self._selection_model_connections.clear()

        if selection_model is not None:
            self._selection_model_connections = [
                (selection_model.linksSelectionChanged, self.update),
                (selection_model.nodesSelectionChanged, self._handle_nodesSelectionChanged),
                (selection_model.currentNodeChanged, self._handleCurrentNodeChanged),
                (selection_model.currentLinkChanged, self.update),
            ]
            for signal, slot in self._selection_model_connections:
                signal.connect(slot)
        self._selection_model = selection_model
        self.update()

    def selectionModel(self) -> GraphSelectionModel|None:
        return self._selection_model

    def _handleCurrentNodeChanged(self, current:NodeName|None, previous:NodeName|None = None) -> None:
        self.update()

    def _handle_nodesSelectionChanged(self, selected, deselected) -> None:
        self.update()

    def nodePosition(self, node: NodeName) -> QPointF:
        """Return the effective scene position of a node."""
        assert self._model is not None
        position = self._model.nodePosition(node)
        if position is not None:
            return QPointF(position)
        return QPointF(self._node_positions.get(node, QPointF()))

    def setNodePosition(self, node: NodeName, position: QPointF) -> bool:
        """Move a node through its model, or store its position in this view."""
        if self._model is None or not self._model.hasNode(node):
            return False
        if self._model.nodePosition(node) is not None:
            return self._model.setNodePosition(node, position)
        if self.nodePosition(node) == position:
            return True

        self.updateScene(self._get_affected_rect(node))
        self._node_positions[node] = QPointF(position)
        self._on_node_moved(node)
        return True

    def _nodeStyleOption(self, node: NodeName) -> QStyleOptionViewItem:
        """Build current paint state with a node-local body rectangle."""
        assert self._model is not None, "Model must be set before creating style option"
        option = QStyleOptionViewItem()
        option.initFrom(self)
        option.state = QStyle.StateFlag.State_Active
        option.state |= QStyle.StateFlag.State_Enabled
        option.font = self.font()
        option.fontMetrics = QFontMetrics(option.font, self)
        option.widget = self
        if ('node', node) == self._hovered_item:
            option.state |= QStyle.StateFlag.State_MouseOver
            # option.state |= QStyle.StateFlag.State_Active # this is not default, but now we can see if its hovered
            # option.state |= QStyle.StateFlag.State_HasFocus
        if self._selection_model is not None:
            if node in self._selection_model.selectedNodes():
                option.state |= QStyle.StateFlag.State_Selected
            if node == self._selection_model.currentNode():
                option.state |= QStyle.StateFlag.State_HasFocus

        text = self._model.nodeData(node, 0, Qt.ItemDataRole.DisplayRole)
        option.text = str(text) if text is not None else ""
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasDisplay
        option.displayAlignment = Qt.AlignmentFlag.AlignCenter
        option.rect = self._nodeLocalShape(option, node).boundingRect().toAlignedRect()
        foreground: QColor | QBrush | None = self._model.nodeData(
            node, 0, Qt.ItemDataRole.ForegroundRole
        )
        if foreground is not None:
            foreground_brush = QBrush(foreground)
            for color_role in (
                QPalette.ColorRole.Text,
                QPalette.ColorRole.PlaceholderText,
                QPalette.ColorRole.HighlightedText,
            ):
                option.palette.setBrush(color_role, foreground_brush)

        background: QColor | QBrush | None = self._model.nodeData(
            node, 0, Qt.ItemDataRole.BackgroundRole
        )
        option.backgroundBrush = (
            QBrush(background)
            if background is not None
            else option.palette.base()
        )
        if background is not None:
            # Preserve status colors when selected, with a lighter selection tint.
            option.palette.setColor(
                QPalette.ColorRole.Highlight, option.backgroundBrush.color().lighter(115),
            )
            # Side labels sit outside the colored body and use the view's theme.
            option.palette.setBrush(QPalette.ColorRole.PlaceholderText, self.palette().placeholderText())
        return option

    def _updateGeometryMetrics(self, metrics: QFontMetrics) -> None:
        """Invalidate local geometry when the font or paint-device metrics change."""
        if self._geometry_metrics != metrics:
            self._geometry_metrics = QFontMetrics(metrics)
            self._node_item_cache.clear()
            self._inlet_item_cache.clear()
            self._outlet_item_cache.clear()
            self._link_item_cache.clear()
            self._node_local_painted_rects.clear()

    # nodes delegate
    def _nodeItemCache(self, node: NodeName) -> _NodeItemCache:
        """Lazy caching with explicit invalidation."""
        if node not in self._node_item_cache:
            self._node_item_cache[node] = _NodeItemCache()
        return self._node_item_cache[node]

    def _nodeLocalRect(self, option: QStyleOptionViewItem, node: NodeName) -> QRectF:
        """Return bounds relative to the node origin, independent of its position."""
        if self._model is None:
            return QRectF()
        self._updateGeometryMetrics(option.fontMetrics)
        cache = self._nodeItemCache(node)
        if cache.bounding_rect is None:
            cache.bounding_rect = QRectF(
                self._nodes_delegate._nodeLocalRect(option, self._model, node)
            )
        return QRectF(cache.bounding_rect)

    def _nodeLocalShape(self, option: QStyleOptionViewItem, node: NodeName) -> QPainterPath:
        """Return the node body shape relative to the node origin."""
        assert self._model is not None
        self._updateGeometryMetrics(option.fontMetrics)
        cache = self._nodeItemCache(node)
        if cache.shape is None:
            cache.shape = QPainterPath(
                self._nodes_delegate._nodeLocalShape(option, self._model, node)
            )
        return QPainterPath(cache.shape)

    def _nodeSceneRect(self, option: QStyleOptionViewItem, node: NodeName) -> QRectF:
        """Translate local bounds to scene coordinates, before view pan and zoom."""
        if self._model is None:
            return QRectF()
        return self._nodeLocalRect(option, node).translated(self.nodePosition(node))

    def _nodeSceneShape(self, option: QStyleOptionViewItem, node: NodeName) -> QPainterPath:
        """Translate the local body shape to scene coordinates."""
        assert self._model is not None
        return self._nodeLocalShape(option, node).translated(self.nodePosition(node))

    def _paintNode(self, painter: QPainter, option: QStyleOptionViewItem, node: NodeName) -> None:
        assert self._model is not None
        painter.save()
        try:
            painter.translate(self.nodePosition(node))
            self._nodes_delegate.paint(painter, option, self._model, node)
        finally:
            painter.restore()

    def _choose_inlet_link(
        self,
        source: NodeName,
        outlet: OutletName,
        target: NodeName,
        global_pos: QPoint,
    ) -> DirectionalLinkId | None:
        """Choose from all inlets only when the node has undrawn inlets."""
        model = self._model
        if model is None:
            return None

        inlets = tuple(model.inlets(target))
        if not any(self._inletHidden(target, inlet) for inlet in inlets):
            return None

        menu = QMenu(self)
        choices: dict[QAction, DirectionalLinkId] = {}
        for inlet in inlets:
            label = model.inletHeaderData(target, inlet, Qt.ItemDataRole.DisplayRole)
            text = str(inlet) if label is None else str(label)
            link = (source, outlet, target, inlet)
            action = menu.addAction(text.replace("&", "&&"))
            action.setEnabled(model.canCompleteLink(*link))
            choices[action] = link

        try:
            selected = menu.exec(global_pos)
            link = choices.get(selected)
        finally:
            menu.deleteLater()

        # A menu runs an event loop: the model or its ports may have changed.
        if link is None or self._model is not model:
            return None
        source, outlet, target, inlet = link
        if (
            not model.hasNode(source)
            or not model.hasNode(target)
            or outlet not in model.outlets(source)
            or inlet not in model.inlets(target)
        ):
            return None
        return link if model.canCompleteLink(*link) else None

    # inlets delegate
    def _inletItemCache(self, node: NodeName, inlet: InletName) -> _InletItemCache:
        if node not in self._inlet_item_cache:
            self._inlet_item_cache[node] = {}
        if inlet not in self._inlet_item_cache[node]:
            self._inlet_item_cache[node][inlet] = _InletItemCache()
        return self._inlet_item_cache[node][inlet]

    def _inletHidden(self, node: NodeName, inlet: InletName) -> bool:
        assert self._model is not None
        cache = self._inletItemCache(node, inlet)
        if cache.hidden is None:
            # A hovered inlet may have been removed since the last mouse event.
            cache.hidden = inlet not in self._model.inlets(node) or (
                self._model.inletHeaderData(node, inlet, SocketDataRole.HiddenRole) is True
                and not any(self._model.inLinks(node, inlet))
            )
        return cache.hidden

    def _inletLocalPos(self, node: NodeName, inlet: InletName) -> QPointF:
        assert self._model is not None
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._inletItemCache(node, inlet)
        if cache.position is None:
            if self._inletHidden(node, inlet):
                cache.position = QPointF()
            else:
                visible_inlets = [
                    name for name in self._model.inlets(node)
                    if not self._inletHidden(node, name)
                ]
                option = self._nodeStyleOption(node)
                node_rect = self._nodeLocalShape(option, node).boundingRect()
                height = 7
                spacing = 10
                first_x = node_rect.center().x() - (len(visible_inlets) - 1) * spacing / 2
                # Resolve positions together because inlet spacing is shared.
                for index, name in enumerate(visible_inlets):
                    self._inletItemCache(node, name).position = QPointF(
                        first_x + index * spacing, node_rect.top() - height / 2,
                    )
        return QPointF(cache.position)

    def _inletLocalShape(self, node: NodeName, inlet: InletName) -> QPainterPath:
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._inletItemCache(node, inlet)
        if cache.shape is None:
            shape = QPainterPath()
            if not self._inletHidden(node, inlet):
                position = self._inletLocalPos(node, inlet)
                width, height = 7, 7
                shape.addEllipse(QRectF(
                    position.x() - width / 2, position.y() - height / 2, width, height,
                ))
            cache.shape = shape
        return QPainterPath(cache.shape)

    def _inletLocalRect(self, node: NodeName, inlet: InletName) -> QRectF:
        assert self._model is not None
        metrics = QFontMetrics(self.font(), self)
        self._updateGeometryMetrics(metrics)
        cache = self._inletItemCache(node, inlet)
        if cache.bounding_rect is None:
            if self._inletHidden(node, inlet):
                cache.bounding_rect = QRectF()
            else:
                body_rect = self._inletLocalShape(node, inlet).boundingRect()
                text = str(self._model.inletHeaderData(node, inlet, Qt.ItemDataRole.DisplayRole))
                text_rect = QRectF(metrics.boundingRect(text))
                text_rect.moveBottomLeft(body_rect.topRight())
                cache.bounding_rect = body_rect.united(text_rect)
        return QRectF(cache.bounding_rect)

    def _inletPos(self, node: NodeName, inlet: InletName) -> QPointF:
        """Return the inlet anchor in scene coordinates."""
        assert self._model is not None
        return self._inletLocalPos(node, inlet) + self.nodePosition(node)

    def _inletSceneShape(self, node: NodeName, inlet: InletName) -> QPainterPath:
        """Return the scene shape, or an empty path for a hidden inlet."""
        assert self._model is not None
        return self._inletLocalShape(node, inlet).translated(self.nodePosition(node))
        
    def _inletSceneRect(self, node: NodeName, inlet: InletName) -> QRectF | None:
        """Return scene bounds including hover text, or None for a hidden inlet."""
        assert self._model is not None
        if self._inletHidden(node, inlet):
            return None
        return self._inletLocalRect(node, inlet).translated(self.nodePosition(node))

    def _paintInlet(
        self, painter: QPainter, option: QStyleOptionViewItem, node: NodeName, inlet: InletName,
    ) -> None:
        assert self._model is not None
        if self._inletHidden(node, inlet):
            return
        scene_rect = self._inletSceneShape(node, inlet).boundingRect()
        palette = option.palette

        painter.setPen(Qt.PenStyle.NoPen)
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.setBrush(palette.highlight())
        else:
            painter.setBrush(palette.text().color())
            s = 1
            scene_rect = scene_rect.adjusted(s, s, -s, -s) # make the port slightly smaller than the original rect
            
        painter.drawRoundedRect(scene_rect, 5, 5)
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(QPen(palette.highlight().color()))
            painter.drawText(scene_rect.topRight(), f"{self._model.inletHeaderData(node, inlet, Qt.ItemDataRole.DisplayRole)}")

    # outlets delegate
    def _outletItemCache(self, node: NodeName, outlet: OutletName) -> _OutletItemCache:
        if node not in self._outlet_item_cache:
            self._outlet_item_cache[node] = {}
        if outlet not in self._outlet_item_cache[node]:
            self._outlet_item_cache[node][outlet] = _OutletItemCache()
        return self._outlet_item_cache[node][outlet]

    def _outletLocalPos(self, node: NodeName, outlet: OutletName) -> QPointF:
        assert self._model is not None
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._outletItemCache(node, outlet)
        if cache.position is None:
            option = self._nodeStyleOption(node)
            node_rect = self._nodeLocalShape(option, node).boundingRect()
            outlets = list(self._model.outlets(node))
            height = 7
            spacing = 10
            count = max(len(outlets), 1)
            first_x = node_rect.center().x() - (count - 1) * spacing / 2
            for index, name in enumerate(outlets):
                self._outletItemCache(node, name).position = QPointF(
                    first_x + index * spacing, node_rect.bottom() + height / 2,
                )
            # A hovered outlet may have been removed since the last mouse event.
            if cache.position is None:
                cache.position = QPointF(first_x, node_rect.bottom() + height / 2)
        return QPointF(cache.position)

    def _outletLocalShape(self, node: NodeName, outlet: OutletName) -> QPainterPath:
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._outletItemCache(node, outlet)
        if cache.shape is None:
            position = self._outletLocalPos(node, outlet)
            width, height = 7, 7
            shape = QPainterPath()
            shape.addEllipse(QRectF(
                position.x() - width / 2, position.y() - height / 2, width, height,
            ))
            cache.shape = shape
        return QPainterPath(cache.shape)

    def _outletLocalRect(self, node: NodeName, outlet: OutletName) -> QRectF:
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._outletItemCache(node, outlet)
        if cache.bounding_rect is None:
            body_rect = self._outletLocalShape(node, outlet).boundingRect()
            metrics = QFontMetrics(self.font())
            text_rect = QRectF(metrics.boundingRect(str(outlet)))
            text_rect.moveTopRight(body_rect.bottomLeft())
            cache.bounding_rect = body_rect.united(text_rect)
        return QRectF(cache.bounding_rect)

    def _outletPos(self, node: NodeName, outlet: OutletName) -> QPointF:
        """Return the outlet anchor in scene coordinates."""
        assert self._model is not None
        return self._outletLocalPos(node, outlet) + self.nodePosition(node)

    def _outletShape(self, node: NodeName, outlet: OutletName) -> QPainterPath:
        assert self._model is not None
        return self._outletLocalShape(node, outlet).translated(self.nodePosition(node))

    def _outletRect(self, node: NodeName, outlet: OutletName) -> QRectF:
        assert self._model is not None
        return self._outletLocalRect(node, outlet).translated(self.nodePosition(node))

    def _paintOutlet(
        self, painter: QPainter, option: QStyleOptionViewItem, node: NodeName, outlet: OutletName,
    ) -> None:
        scene_pos = self._outletPos(node, outlet)
        w, h = 7, 7
        scene_rect = QRectF(scene_pos.x() - w/2, scene_pos.y() - h/2, w, h)
        palette:QPalette = option.palette

        painter.setPen(Qt.PenStyle.NoPen)
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.setBrush(palette.highlight())
        else:
            painter.setBrush(palette.text().color())
            s = 1
            scene_rect = scene_rect.adjusted(s, s, -s, -s) # make the port slightly smaller than the original recWt
            
        painter.drawRoundedRect(scene_rect, 5, 5)
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(QPen(palette.highlight().color()))
            text_rect = QFontMetrics(option.font).boundingRect(f"{outlet}")
            painter.drawText(scene_rect.bottomLeft()-QPointF(text_rect.topRight()), f"{outlet}")

    # links delegate
    def _linkItemCache(self, link: DirectionalLinkId) -> _LinkItemCache:
        if link not in self._link_item_cache:
            self._link_item_cache[link] = _LinkItemCache()
        return self._link_item_cache[link]

    def _linkLocalShape(self, link: DirectionalLinkId) -> QPainterPath:
        assert self._model is not None
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._linkItemCache(link)
        if cache.shape is None:
            source, outlet = self._model.linkSource(link)
            target, inlet = self._model.linkTarget(link)
            origin = self.nodePosition(target)
            endpoints = QLineF(
                self._outletPos(source, outlet) - origin,
                self._inletPos(target, inlet) - origin,
            )
            cache.shape = geo.makeVerticalRoundedPath(endpoints, 1)
        return QPainterPath(cache.shape)

    def _linkLocalRect(self, link: DirectionalLinkId) -> QRectF:
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cache = self._linkItemCache(link)
        if cache.bounding_rect is None:
            # Include hover pen width and give straight links nonzero width.
            cache.bounding_rect = self._linkLocalShape(link).boundingRect().adjusted(-2, -2, 2, 2)
        return QRectF(cache.bounding_rect)

    def _linkSceneShape(self, link: DirectionalLinkId) -> QPainterPath:
        """Return the link path in scene coordinates."""
        assert self._model is not None
        target, _ = self._model.linkTarget(link)
        return self._linkLocalShape(link).translated(self.nodePosition(target))

    def _linkSceneRect(self, link: DirectionalLinkId) -> QRectF:
        """Return cached painted bounds translated into scene coordinates."""
        assert self._model is not None
        target, _ = self._model.linkTarget(link)
        return self._linkLocalRect(link).translated(self.nodePosition(target))

    def _draftLinkShape(self) -> QPainterPath|None:
        if isinstance(self._tool, LinkingToolData):
            line = self.__draft_link_line()
            draft_link_path = geo.makeVerticalRoundedPath(QLineF(line.p1(), line.p2()), 1)
            return draft_link_path
        else:
            return None

    def _paintLink(self, painter: QPainter, option: QStyleOptionViewItem, link:DirectionalLinkId|None):
        palette = option.palette
        
        if option.state & QStyle.StateFlag.State_MouseOver:
            painter.setPen(QPen(palette.highlight().color(), 3))
        else:
            painter.setPen(QPen(palette.text().color(), 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)

        link_path:QPainterPath = self._linkSceneShape(link)
        painter.drawPath(link_path)

    def _paintDraftLink(self, painter: QPainter):
        if draft_link_shape := self._draftLinkShape():
            style = self.style()
            assert style is not None
            palette = style.standardPalette()
            painter.setPen(QPen(palette.text().color(), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(draft_link_shape)

    def __draft_link_line(self)->QLineF:
        if not isinstance(self._tool, LinkingToolData):
            raise ValueError("Invalid tool for drafting link line")

        assert self._model is not None

        start_pos = None
        match self._tool._source:
            case ('inlet', _):
                node, inlet = self._tool._source[1]
                start_pos = self._inletPos(node, inlet)
            case ('outlet', _):
                node, outlet = self._tool._source[1]
                start_pos = self._outletPos(node, outlet)

            case ('head', _):
                _, link = self._tool._source
                source, outlet = self._model.linkSource(link)
                start_pos = self._outletPos(source, outlet)

            case ('tail', _):
                _, link = self._tool._source
                target, inlet = self._model.linkTarget(link)
                start_pos = self._inletPos(target, inlet)

            case _:
                raise ValueError("Invalid linking start item")

        end_pos = None
        match self._tool._target:
            case ('inlet', _):
                node, inlet = self._tool._target[1]
                end_pos = self._inletPos(node, inlet)

            case ('outlet', _):
                node, outlet = self._tool._target[1]
                end_pos = self._outletPos(node, outlet)

            case QPointF():
                end_pos = self._tool._target

            case _:
                raise ValueError("Invalid linking end item")

        if start_pos is None or end_pos is None:
            raise ValueError("Invalid start or end position for link line")

        if self._tool._source.kind in ('inlet', 'tail'):
            return QLineF(end_pos, start_pos)

        return QLineF(start_pos, end_pos)

    # methods
    def _nodeLocalPaintedRect(self, node: NodeName) -> QRectF:
        """Cached node-local bounds covering body, ports and their hover labels.

        Moving a node only translates these bounds; presentation/port changes
        invalidate them alongside the node and inlet item caches.
        """
        assert self._model is not None
        self._updateGeometryMetrics(QFontMetrics(self.font(), self))
        cached = self._node_local_painted_rects.get(node)
        if cached is not None:
            return QRectF(cached)

        option = self._nodeStyleOption(node)
        bounds = [self._nodeLocalRect(option, node)]
        bounds.extend(
            self._inletLocalRect(node, inlet)
            for inlet in self._model.inlets(node)
            if not self._inletHidden(node, inlet)
        )
        bounds.extend(
            self._outletLocalRect(node, outlet)
            for outlet in self._model.outlets(node)
        )
        result = _bounding_rect(bounds)
        self._node_local_painted_rects[node] = QRectF(result)
        return result

    def _get_affected_rect(self, node: NodeName) -> QRectF:
        """Union cached node/port bounds with current incident link bounds."""
        assert self._model is not None
        model = self._model
        rect = self._nodeLocalPaintedRect(node).translated(self.nodePosition(node))

        # A self-link can be listed on both sides; inspect it only once.
        links = set()
        for inlet in model.inlets(node):
            if not self._inletHidden(node, inlet):
                links.update(model.inLinks(node, inlet))

        for outlet in model.outlets(node):
            links.update(model.outLinks(node, outlet))
            
        for link in links:
            rect = rect.united(self._linkSceneRect(link))

        return rect.adjusted(-4, -4, 4, 4)

    def updateScene(self, scene_rect: QRectF):
        self.update(self.mapFromScene(scene_rect).toAlignedRect())
        # self.update()

    def itemAt(self, viewpos: QPoint) -> _GraphItemId | None:
        """Return the graph item at the given view position, or None if no item is found."""
        assert self._model is not None
        # Node and port hit-test rectangles are in scene coordinates.
        scene_pos = self.mapToScene(QPointF(viewpos))
        for node in self._model.nodes():
            for inlet in self._model.inlets(node):
                inlet_rect = self._inletSceneRect(node, inlet)
                if inlet_rect is not None and inlet_rect.contains(scene_pos):
                    if self._inletSceneShape(node, inlet).contains(scene_pos):
                        return _GraphItemId('inlet', (node, inlet))
                
            for outlet in self._model.outlets(node):
                if self._outletRect(node, outlet).contains(scene_pos):
                    if self._outletShape(node, outlet).contains(scene_pos):
                        return _GraphItemId('outlet', (node, outlet))

            option = self._nodeStyleOption(node)
            if self._nodeSceneRect(option, node).contains(scene_pos):
                if self._nodeSceneShape(option, node).contains(scene_pos):
                    return _GraphItemId('node', node)
            
        for link in self._model.links():
            if self._linkSceneRect(link).contains(scene_pos):
                if self._linkSceneShape(link).contains(scene_pos):
                    source, outlet = self._model.linkSource(link)
                    source_pos = self._outletRect(source, outlet).center()
                    target, inlet = self._model.linkTarget(link)
                    target_rect = self._inletSceneRect(target, inlet)
                    if target_rect is None:
                        continue
                    target_pos = target_rect.center()
                    # find out if the mouse is closer to the start or end of the link
                    dist_to_start = (scene_pos - source_pos).manhattanLength()
                    dist_to_end = (scene_pos - target_pos).manhattanLength()
                    if dist_to_start < dist_to_end:
                        # closer to the start
                        return _GraphItemId('tail', link)
                    else:
                        # closer to the end
                        return _GraphItemId('head', link)
                    
        return None

    def _sceneTransform(self) -> QTransform:
        """single source of truth for the pan/zoom transform: view = scene * zoom + pan"""
        transform = QTransform()
        transform.translate(self._pan.x(), self._pan.y())
        transform.scale(self._zoom, self._zoom)
        return transform

    def mapFromScene(self, pos: QPointF|QRectF|QPainterPath) -> QPointF|QRectF|QPainterPath:
        """map a point/rect from scene (model) coordinates to view (widget) coordinates"""
        match pos:
            case QRectF()|QRect():
                return self._sceneTransform().mapRect(QRectF(pos))
            case QPointF()|QPoint():
                return self._sceneTransform().map(QPointF(pos))
            case QPainterPath():
                return self._sceneTransform().map(pos)
            case _:
                raise TypeError(f"Unsupported type: {type(pos)}")

    def mapToScene(self, pos: QPointF|QRectF|QPainterPath) -> QPointF|QRectF|QPainterPath:
        """map a point/rect from view (widget) coordinates to scene (model) coordinates"""
        inverse, invertible = self._sceneTransform().inverted()
        if not invertible:
            raise ValueError("scene transform is not invertible")
        match pos:
            case QRectF()|QRect():
                return inverse.mapRect(QRectF(pos))
            case QPointF()|QPoint():
                return inverse.map(QPointF(pos))
            case QPainterPath():
                return inverse.map(pos)
            case _:
                raise TypeError(f"Unsupported type: {type(pos)}")

    def sizeHint(self):
        return QSize(800, 800)

    # events
    def _dropAction(self, event: QDropEvent) -> Qt.DropAction:
        model = self._model
        if model is None or not any(event.mimeData().hasFormat(fmt) for fmt in model.mimeTypes()):
            return Qt.DropAction.IgnoreAction
        allowed = event.possibleActions() & model.supportedDropActions()
        if allowed & event.proposedAction():
            return event.proposedAction()
        # A file manager may propose moving a file even when copying is available.
        if allowed & Qt.DropAction.CopyAction:
            return Qt.DropAction.CopyAction
        return Qt.DropAction.IgnoreAction

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        action = self._dropAction(event)
        if action == Qt.DropAction.IgnoreAction:
            event.ignore()
            return
        event.setDropAction(action)
        event.accept()

    def _dropNode(self, event: QDropEvent) -> NodeName | None:
        item = self.itemAt(event.position().toPoint())
        return item.item if item is not None and item.kind == "node" else None

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        action = self._dropAction(event)
        if (self._model is not None and action != Qt.DropAction.IgnoreAction
                and self._model.canDropMimeData(event.mimeData(), action, self._dropNode(event))):
            event.setDropAction(action)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        action = self._dropAction(event)
        if (self._model is not None and action != Qt.DropAction.IgnoreAction
                and self._model.dropMimeData(event.mimeData(), action, self._dropNode(event))):
            event.setDropAction(action)
            event.accept()
        else:
            event.ignore()

    def mouseDoubleClickEvent(self, event: QMouseEvent, /) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        scene_pos = self.mapToScene(event.pos())
        self.nodeRequested.emit(scene_pos, None)
        event.accept()

    def paintEvent(self, event:QPaintEvent, /):
        super().paintEvent(event)
        if self._model is None:
            return
        
        painter = QPainter(self)
        try:
            painter.save()
            painter.setWorldTransform(self._sceneTransform(), False)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            dirty_scene_rect = self.mapToScene(QRectF(event.rect()))

            # draw links
            for link in self._model.links():
                if isinstance(self._tool, LinkingToolData) and link == self._tool._source[1]:
                    continue # skip drawing the link if is being dragged by the tool
                if dirty_scene_rect.intersects(self._linkSceneRect(link)):
                    link_option = QStyleOptionViewItem()
                    link_option.initFrom(self)
                    link_option.state = QStyle.StateFlag.State_Enabled
                    if ('head', link) == self._hovered_item or ('tail', link) == self._hovered_item:
                        link_option.state |= QStyle.StateFlag.State_MouseOver

                    self._paintLink(painter, link_option, link)

            # draw nodes and ports
            for node in self._model.nodes():
                node_option = self._nodeStyleOption(node)
                node_rect = self._nodeSceneRect(node_option, node)
                if dirty_scene_rect.intersects(node_rect):
                    painter.save()
                    self._paintNode(painter, option=node_option, node=node)
                    painter.restore()

                for inlet in self._model.inlets(node):
                    inlet_rect = self._inletSceneRect(node, inlet)
                    if inlet_rect is not None and dirty_scene_rect.intersects(inlet_rect):
                        inlet_option = QStyleOptionViewItem()
                        inlet_option.initFrom(self)
                        inlet_option.state = QStyle.StateFlag.State_Enabled
                        if ('inlet', (node, inlet)) == self._hovered_item:
                            inlet_option.state |= QStyle.StateFlag.State_MouseOver

                        # highlight ports involved in linking
                        if isinstance(self._tool, LinkingToolData):
                            if self._tool._source == ('inlet', (node, inlet)) or self._tool._target == ('inlet', (node, inlet)):
                                inlet_option.state |= QStyle.StateFlag.State_MouseOver
                                
                        
                        painter.save()
                        self._paintInlet(painter, inlet_option, node, inlet)
                        painter.restore()

                for outlet in self._model.outlets(node):
                    outlet_rect = self._outletRect(node, outlet)
                    if dirty_scene_rect.intersects(outlet_rect):
                        outlet_option = QStyleOptionViewItem()
                        outlet_option.initFrom(self)
                        outlet_option.state = QStyle.StateFlag.State_Enabled
                        if ('outlet', (node, outlet)) == self._hovered_item:
                            outlet_option.state |= QStyle.StateFlag.State_MouseOver

                        # highlight ports involved in linking
                        if isinstance(self._tool, LinkingToolData):
                            if self._tool._source == ('outlet', (node, outlet)) or self._tool._target == ('outlet', (node, outlet)):
                                outlet_option.state |= QStyle.StateFlag.State_MouseOver

                        
                        painter.save()
                        self._paintOutlet(painter, outlet_option, node, outlet)
                        painter.restore()

            # paint tools
            match self._tool:
                case RectSelectionToolData():
                    selection_rect = QRectF(self._tool._start_pos, self._tool._end_pos).normalized()
                    painter.save()
                    painter.setPen(QPen(Qt.PenStyle.DashLine))
                    painter.drawRect(selection_rect)
                    painter.restore()

                case LinkingToolData():
                    painter.save()
                    self._paintDraftLink(painter)
                    painter.restore()

            painter.restore()
        finally:
            painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._model is None or self._tool is not None:
            event.ignore()
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        mouse_pos = QPointF(event.pos())
        button = event.button()

        if button == Qt.MouseButton.MiddleButton:
            self._tool = PanAndZoomToolData(mouse_pos, self._pan, self._zoom)
            event.accept()
            return
        if button not in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
            event.ignore()
            return

        item = self.itemAt(event.pos())
        sm = self._selection_model
        # Both buttons make the node current without breaking an existing group.
        if sm is not None and item is not None and item.kind == 'node':
            node = item.item
            if node in sm.selectedNodes():
                sm.setCurrentNode(node)
            else:
                flags = GraphSelectionModel.SelectionFlag
                sm.selectNode(node, flags.ClearAndSelect | flags.Current)

        event.accept()
        if button == Qt.MouseButton.RightButton:
            return

        self._press_pos = event.pos()
        self._pressed = True
        match item:
            case ('node', node):
                dragged_nodes = list(sm.selectedNodes()) if sm is not None else []
                if node not in dragged_nodes:
                    dragged_nodes = [node]

                original_positions = {
                    dragged_node: self.nodePosition(dragged_node)
                    for dragged_node in dragged_nodes
                }
                self._tool = DraggingNodeToolData(
                    dragged_nodes,
                    original_positions,
                    self.mapToScene(mouse_pos),
                )

            case ('inlet', _):
                self._tool = LinkingToolData(item, mouse_pos)

            case ('outlet', _):
                self._tool = LinkingToolData(item, mouse_pos)

            case ('head', _):
                _, current_link = item
                assert isinstance(current_link, tuple) and len(current_link) == 4, f"Expected a 4-tuple for current_link, got {current_link}"
                self._tool = LinkingToolData(item, mouse_pos)
                self.updateScene(self._linkSceneRect(current_link).adjusted(-2, -2, 2, 2))

            case ('tail', _):
                _, current_link = item
                assert isinstance(current_link, tuple) and len(current_link) == 4, f"Expected a 4-tuple for current_link, got {current_link}"              
                self._tool = LinkingToolData(item, mouse_pos)
                self.updateScene(self._linkSceneRect(current_link).adjusted(-2, -2, 2, 2))

            case None:
                scene_pos = self.mapToScene(mouse_pos)
                self._tool = RectSelectionToolData(_start_pos=scene_pos, _end_pos=scene_pos)
                
    def _update_rect_selection(self, scene_rect: QRectF, mouse_pos: QPointF) -> None:
        if self._model is None or self._selection_model is None:
            return

        nodes_intersecting = [
            node for node in self._model.nodes()
            if self._nodeSceneRect(self._nodeStyleOption(node), node).intersects(scene_rect)
        ]
        self._selection_model.selectNodes(nodes_intersecting)

        # QListView makes the item under the pointer current while selecting.
        # Moving across empty space preserves the last current item.
        item = self.itemAt(mouse_pos)
        if item is not None and item.kind == 'node':
            self._selection_model.setCurrentNode(item.item)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._model is None:
            return
        mouse_view_pos = QPointF(event.pos())

        match self._tool:
            case DraggingNodeToolData():
                # mouse delta is in scene coordinates
                mouse_scene_pos:QPointF = self.mapToScene(mouse_view_pos)
                delta = mouse_scene_pos - self._tool._mouse_start_pos
                for node in self._tool._dragged_nodes:
                    original_position = self._tool._original_positions[node]
                    self.setNodePosition(node, original_position + delta)

            case LinkingToolData():
                old_line = self.__draft_link_line()
                old_rect = geo.makeVerticalRoundedPath(old_line).boundingRect() # DRY: makeVerticalRounded path should be used only in one place. That means, we need to get the draft link boundingrect from the same source as an 'existin' link.

                item_under_mouse = self.itemAt(event.pos())
                match self._tool._source.kind, item_under_mouse:
                    case 'inlet', ('outlet', _):
                        self._tool._target = item_under_mouse

                    case 'outlet', ('inlet', _):
                        self._tool._target = item_under_mouse

                    case 'head', ('inlet', _):
                        self._tool._target = item_under_mouse

                    case 'tail', ('outlet', _):
                        self._tool._target = item_under_mouse

                    case _:
                        self._tool._target = self.mapToScene(mouse_view_pos)

                new_line = self.__draft_link_line()

                new_rect = geo.makeVerticalRoundedPath(new_line).boundingRect()
                if old_rect is not None:
                    self.updateScene(new_rect.united(old_rect).adjusted(-2, -2, 2, 2))
                else:
                    self.updateScene(new_rect.adjusted(-2, -2, 2, 2))

            case RectSelectionToolData():
                old_rect = QRectF(self._tool._start_pos, self._tool._end_pos).normalized()
                self._tool._end_pos = self.mapToScene(mouse_view_pos)
                new_rect = QRectF(self._tool._start_pos, self._tool._end_pos).normalized()
                self.updateScene(new_rect.united(old_rect).adjusted(-2, -2, 2, 2))
                self._update_rect_selection(new_rect, mouse_view_pos)

            case PanAndZoomToolData():
                # pan is expressed in view coordinates, so the mouse delta can be applied directly
                delta = mouse_view_pos - self._tool._mouse_begin_pos
                self._pan = self._tool._pan_begin + delta
                self.update()

            case _:
                # update hovered items
                prev_rect:QRectF|None = None
                if self._hovered_item is not None:
                    match self._hovered_item:
                        case ('node', _):
                            new_rect = self._nodeSceneRect(self._nodeStyleOption(self._hovered_item[1]), self._hovered_item[1]).adjusted(-2, -2, 2, 2)
                            prev_rect = new_rect
                        case ('inlet', _):
                            node, inlet = self._hovered_item[1]
                            inlet_rect = self._inletSceneRect(node, inlet)
                            if inlet_rect is not None:
                                prev_rect = inlet_rect.adjusted(-2, -2, 2, 2)
                        case ('outlet', _):
                            node, outlet = self._hovered_item[1]
                            prev_rect = self._outletRect(node, outlet).adjusted(-2, -2, 2, 2)
                        case ('tail', _) | ('head', _):
                            link = self._hovered_item[1]
                            prev_rect = self._linkSceneRect(link).adjusted(-2, -2, 2, 2)
                    self._hovered_item = None

                new_rect:QRectF|None = None
                item_under_mouse:_GraphItemId|None = self.itemAt(mouse_view_pos)
                match item_under_mouse:
                    case ('inlet', _):
                        inlet_under_mouse:tuple[NodeName, InletName] = item_under_mouse[1]
                        inlet_rect = self._inletSceneRect(*inlet_under_mouse)
                        new_rect = inlet_rect.adjusted(-2, -2, 2, 2) if inlet_rect is not None else None
                        self._hovered_item = ('inlet', inlet_under_mouse)

                    case ('outlet', _):
                        outlet_under_mouse:tuple[NodeName, OutletName] = item_under_mouse[1]
                        new_rect = self._outletRect(*outlet_under_mouse).adjusted(-2, -2, 2, 2)
                        self._hovered_item = ('outlet', outlet_under_mouse)

                    case ('node', _):
                        node_under_mouse:NodeName = item_under_mouse[1]
                        new_rect = self._nodeSceneRect(self._nodeStyleOption(node_under_mouse), node_under_mouse).adjusted(-2, -2, 2, 2)
                        self._hovered_item = ('node', node_under_mouse)

                    case ('head', _):
                        link_under_mouse:DirectionalLinkId = item_under_mouse[1]
                        new_rect = self._linkSceneRect(link_under_mouse).adjusted(-2, -2, 2, 2)
                        self._hovered_item = ('head', link_under_mouse)

                    case ('tail', _):
                        link_under_mouse:DirectionalLinkId = item_under_mouse[1]
                        new_rect = self._linkSceneRect(link_under_mouse).adjusted(-2, -2, 2, 2)
                        self._hovered_item = ('tail', link_under_mouse)

                    case None:
                        new_rect = None
                        self._hovered_item = None

                if prev_rect is not None:
                    self.updateScene(prev_rect)

                if new_rect is not None:
                    self.updateScene(new_rect)

    def _mouse_click_event(self, event: QMouseEvent) -> None:
        # Handle mouse click event here
        item_under_mouse:_GraphItemId | None = self.itemAt(event.pos())
        if self._selection_model:
            
            match item_under_mouse:
                case ('node', _):
                    kind, node_name = item_under_mouse
                    flags = GraphSelectionModel.SelectionFlag
                    self._selection_model.selectNode(node_name, flags.ClearAndSelect | flags.Current)
                case None:
                    self._selection_model.clearSelection()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        button = event.button()
        if button == Qt.MouseButton.RightButton:
            if (
                self._tool is None
                and self._model is not None
                and self._selection_model is not None
                and self.itemAt(event.pos()) is None
            ):
                self._selection_model.clearSelection()
            event.accept()
            return
        if button == Qt.MouseButton.MiddleButton:
            if isinstance(self._tool, PanAndZoomToolData):
                self._tool = None
            event.accept()
            return
        if button != Qt.MouseButton.LeftButton or isinstance(self._tool, PanAndZoomToolData):
            event.ignore()
            return

        if self._pressed:
            # Check that release is still inside the widget
            # and that the mouse didn't move too far
            threshold = 5  # pixels
            if (self.rect().contains(event.pos()) and
                    (event.pos() - self._press_pos).manhattanLength() < threshold):
                self._mouse_click_event(event)

            self._pressed = False

        match self._tool:
            case RectSelectionToolData():
                old_rect = QRectF(self._tool._start_pos, self._tool._end_pos).normalized()
                self._tool._end_pos = self.mapToScene(QPointF(event.pos()))
                selection_rect = QRectF(self._tool._start_pos, self._tool._end_pos).normalized()
                self._tool = None
                self.updateScene(selection_rect.united(old_rect).adjusted(-2, -2, 2, 2))
                self._update_rect_selection(selection_rect, QPointF(event.pos()))

            case DraggingNodeToolData():
                self._tool = None

            case LinkingToolData():
                assert self._model is not None, "Model must be set before linking"
                if draft_link_shape := self._draftLinkShape():
                    self.updateScene(draft_link_shape.boundingRect().adjusted(-2, -2, 2, 2))
                if self._tool._source.kind in ('head', 'tail'):
                    # The original link was hidden while dragging. Repaint it
                    # when the gesture ends, including when removal is refused.
                    current_link = self._tool._source.item
                    self.updateScene(self._linkSceneRect(current_link).adjusted(-2, -2, 2, 2))

                item_under_mouse = self.itemAt(event.pos())
                match self._tool._source, item_under_mouse:
                    case ('outlet' | 'head', _), ('node', target):
                        model = self._model
                        start = self._tool._source
                        current_link: DirectionalLinkId | None = None
                        if start.kind == 'head':
                            current_link = start.item
                            source, outlet = model.linkSource(current_link)
                        else:
                            source, outlet = start.item

                        self._tool = None
                        self._hovered_item = None
                        self.update()
                        link = self._choose_inlet_link(
                            source, outlet, target, self.mapToGlobal(event.pos()),
                        )
                        if link is not None:
                            if current_link is not None:
                                if current_link == link or current_link not in model.links():
                                    return
                                if not model.removeLinks((current_link,)):
                                    return
                            self.linkRequested.emit(*link)

                    case ('outlet', _), ('inlet', _):
                        target, inlet = item_under_mouse[1]
                        source, outlet = self._tool._source[1]
                        self.linkRequested.emit(source, outlet, target, inlet)

                    case ('inlet', _), ('outlet', _):
                        target, inlet = self._tool._source[1]
                        source, outlet = item_under_mouse[1]
                        self.linkRequested.emit(source, outlet, target, inlet)

                    case ('outlet', _), None:
                        print("outlet dropped on none")
                        # remove the link
                        _, current_link = self._tool._source
                        
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        source, outlet = self._tool._source[1]
                        scene_pos = self.mapToScene(event.pos())
                        self.nodeRequested.emit(scene_pos, ('outlet', (source, outlet)))
                        self._tool = None

                    case ('inlet', _), None:
                        print("inlet dropped on none")
                        # remove the link
                        _, current_link = self._tool._source
                        
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        target, inlet = self._tool._source[1]
                        scene_pos = self.mapToScene(event.pos())
                        self.nodeRequested.emit(scene_pos, ('inlet', (target, inlet)))
                        self._tool = None

                    case ('head', _), None:
                        print("head dropped on none")
                        # remove the link
                        _, current_link = self._tool._source
                        self._tool = None
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        if not self._model.removeLinks([current_link]):
                            return

                    case ('tail', _), None:
                        print("tail dropped on none")
                        # remove the link
                        _, current_link = self._tool._source
                        self._tool = None
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        if not self._model.removeLinks([current_link]):
                            return

                    case ('head', _), ('inlet', _):
                        print("head dropped on inlet")
                        # remove the link
                        _, current_link = self._tool._source
                        self._tool = None
                        
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        source, outlet = self._model.linkSource(current_link)
                        target, inlet = item_under_mouse[1]
                        if not self._model.removeLinks([current_link]):
                            return
                        self.linkRequested.emit(source, outlet, target, inlet)

                    case ('tail', _), ('outlet', _):
                        print("tail dropped on outlet")
                        # remove the link
                        _, current_link = self._tool._source
                        self._tool = None
                        self._hovered_item = None # todo: removing this line will result in an error. Investigate. I dont like this solution. Maybe Hovering Should be a tool as well.
                        source, outlet = item_under_mouse[1]
                        target, inlet = self._model.linkTarget(current_link)
                        if not self._model.removeLinks([current_link]):
                            return
                        self.linkRequested.emit(source, outlet, target, inlet)

                    case _:
                        pass

                self._tool = None

            case None:
                pass

    def wheelEvent(self, event: QWheelEvent):
        if self._model is None:
            return
        mouse_pos = QPointF(event.position())
        zoom_factor = 1.0015 ** event.angleDelta().y()
        new_zoom = max(0.1, min(10.0, self._zoom * zoom_factor)) # can zoom out, but never in past 1.0

        # keep the scene point under the cursor fixed while zooming
        scene_pos = self.mapToScene(mouse_pos)
        self._zoom = new_zoom
        self._pan = mouse_pos - scene_pos * new_zoom
        self.update()

    def leaveEvent(self, event: QEvent):
        if self._hovered_item is not None:
            match self._hovered_item:
                case ('node', _):
                    self.updateScene(self._nodeSceneRect(self._nodeStyleOption(self._hovered_item[1]), self._hovered_item[1]).adjusted(-2, -2, 2, 2))
                case ('inlet', _):
                    node, inlet = self._hovered_item[1]
                    inlet_rect = self._inletSceneRect(node, inlet)
                    if inlet_rect is not None:
                        self.updateScene(inlet_rect.adjusted(-2, -2, 2, 2))
                case ('outlet', _):
                    node, outlet = self._hovered_item[1]
                    self.updateScene(self._outletRect(node, outlet).adjusted(-2, -2, 2, 2))
            self._hovered_item = None

    # actions
    def resetZoom(self):
        self._zoom = 1.0
        self._pan = QPointF(0, 0)
        self.update()

    def fitNodes(self, limit_zoom: bool = True) -> None:
        if self._model is None:
            return

        view_rect = QRectF(self.contentsRect())
        if view_rect.isEmpty():
            return

        if (
            self._selection_model is not None
            and self._selection_model.hasNodesSelection()
        ):
            nodes = self._selection_model.selectedNodes()
        else:
            nodes = self._model.nodes()

        scene_rect = _bounding_rect([
            self._nodeSceneRect(self._nodeStyleOption(node), node)
            for node in nodes
        ])
        if scene_rect.isEmpty():
            return

        zoom = min(
            view_rect.width() / scene_rect.width(),
            view_rect.height() / scene_rect.height(),
        )
        if limit_zoom:
            zoom = min(zoom, 1.0)

        self._zoom = zoom
        self._pan = view_rect.center() - scene_rect.center() * zoom
        self.update()

    def centerNodes(self):
        print("Centering nodes in view")
        if self._model is None:
            return
        bounding_rect = reduce(lambda r, n: r.united(self._nodeSceneRect(self._nodeStyleOption(n), n)), self._model.nodes(), QRectF())
        if bounding_rect.isNull():
            return
        view_rect = self.rect()
        if view_rect.isNull():
            return
        # _nodeSceneRect is already in scene coordinates
        scene_bounding_rect = bounding_rect
        self._pan = QPointF(view_rect.center()) - scene_bounding_rect.center() * self._zoom
        self.update()

    def layout_nodes(self) -> None:
        if self._model is None:
            return
        positions = layout_graph_model_with_grandalf(self._model)
        for node_name, (x, y) in positions.items():
            self.setNodePosition(node_name, QPointF(x, y))
        self.update()



if __name__ == "__main__":
    import sys
    from qtpy.QtWidgets import QApplication
    from qdageditor5.models.standard_dag_model import StandardDAGModel
    model = StandardDAGModel()
    selection = GraphSelectionModel(model)
    nodes = model.addNodes(5)
    for n in nodes:
        model.setInlets(n, ["in1", "in2"])  # Example inlets, replace with actual inlet names
        model.setOutlets(n, ["out"])  # Example outlets, replace with actual outlet names

    model.addLinks([(nodes[0], "out", nodes[1], "in1")])  # Example link, replace with actual links

    for idx, n in enumerate(nodes):
        model.setNodePosition(n, QPointF(150, 150 + 50 * idx))

    app = QApplication(sys.argv)
    window = QWidget()
    window.setWindowTitle("Directional Graph View 5 Example")
    delete_action = QAction("Delete", window)
    window.addAction(delete_action)
    delete_action.setShortcut("Delete")
    def delete_selected_nodes():
        selected_nodes = selection.selectedNodes()
        model.removeNodes(selected_nodes)

    delete_action.triggered.connect(delete_selected_nodes)
    layout = QHBoxLayout(window)
    
    
    def link_nodes(source:NodeName, outlet:OutletName, target:NodeName, inlet:OutletName):
        new_link = (source, outlet, target, inlet)
        model.addLinks([new_link])
    
    def add_node(scene_pos: QPointF, dragsource: _GraphItemId|None):
        new_nodes = model.addNodes(1)
        if new_nodes:
            for new_node in new_nodes:
                model.setInlets(new_node, ["in1", "in2"])  # Example inlets, replace with actual inlet names
                model.setOutlets(new_node, ["out"])  # Example outlets, replace with actual outlet names
                model.setNodePosition(new_node, scene_pos)
                print(f"Adding new node from source: {dragsource}")
                match dragsource:
                    case ('outlet', _):
                        print("Adding link from dragsource to new node")
                        _, (node, outlet) = dragsource
                        model.addLinks([(node, outlet, new_node, "in1")])  # Example inlet, replace with actual inlet name
                    case ('inlet', _):
                        print("Adding link from new node to dragsource")
                        _, (node, inlet) = dragsource
                        model.addLinks([(new_node, "out", node, inlet)])  # Example outlet, replace with actual outlet name
                    case _:
                        pass

    for i in range(2):
        view = DirectionalGraphView5()
        view.linkRequested.connect(link_nodes)
        view.nodeRequested.connect(add_node)
        view.setModel(model)
        view.setSelectionModel(selection)
        layout.addWidget(view)

    window.show()
    sys.exit(app.exec())
