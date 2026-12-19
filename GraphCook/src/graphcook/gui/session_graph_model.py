from typing import Iterable, Any
import pathlib 

from qtpy.QtCore import Signal, Slot, Qt
from qtpy.QtGui import QColor
from qtpy.QtCore import QMimeData

from qdageditor5.models.abstract_dag_model import (
    AbstractDAGModel, 
    NodeName,
    InletName,
    OutletName,
    DirectionalLinkId
)
from qdageditor5.core.inspector_roles import InspectorRoles

from ..engine.staged_observable_engine4 import (
    EMPTY,
    ExecutionSession,
    InletSignature,
    NodeId,
    OperatorHandle,
    NodeStatus,
    OperatorSignature,
    SucceededStatus,
    FailedStatus,
    DirtyStatus,
    RunningStatus,
    SourceLocation,
    Link
)

from unique_names_generator import get_random_name

class SessionGraphModel(AbstractDAGModel):
    node_status_changed = Signal(object)
    _attributes_changed = Signal(object)
    _operators_changed = Signal(object)

    def __init__(self, session: ExecutionSession, parent=None):
        super().__init__(parent)
        self._session = session
        self._session.events.node_status_changed.connect(
            lambda nodes: self.node_status_changed.emit(nodes))
        self.node_status_changed.connect(self._on_node_statuses_changed)
        self._session.events.attributes_changed.connect(
            lambda nodes: self._attributes_changed.emit(nodes))
        self._attributes_changed.connect(self._on_attributes_changed)
        self._session.events.operators_changed.connect(
            lambda added, removed, updated: self._operators_changed.emit(added | removed | updated))
        self._operators_changed.connect(self._on_operators_changed)

    @Slot(object)
    def _on_attributes_changed(self, nodes: frozenset[NodeId]) -> None:
        for node in nodes.intersection(self._session.nodes()):
            name = self._mapFromSource(node)
            self.inletDataChanged.emit(name, tuple(self.inlets(name)), [])

    @Slot(object)
    def _on_operators_changed(self, operators: frozenset[OperatorHandle]) -> None:
        for node in self._session.nodes_using(*operators):
            self.inletsReset.emit(self._mapFromSource(node))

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

    def operatorSource(self, node: NodeName) -> SourceLocation | None:
        handle = self._session.operator_of(self._mapToSource(node))
        if handle is None:
            return None
        signature = self._session.operator_signature(handle)
        return signature.source_location if signature is not None else None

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
                                if success.duration_seconds is None:
                                    return "Cached"
                                return f"{1000 * success.duration_seconds:.1f} ms"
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
                                return self.EMPTY
                        try:
                            return annotation()
                        
                        except Exception:
                            print(f"Failed to instantiate annotation for inlet {inlet!r}: {annotation!r}")
                            return self.EMPTY

            case InspectorRoles.EditTypeRole:
                signature = self._session.operator_signature(handle)
                if signature is None:
                    return None
                inlet_signature = signature.inlets.get(str(inlet))
                if inlet_signature is None:
                    return None
                return inlet_signature.annotation

            case InspectorRoles.DefaultValueRole:
                signature = self._session.operator_signature(handle)
                if signature is None:
                    return EMPTY
                inlet_signature = signature.inlets.get(str(inlet))
                if inlet_signature is None:
                    return EMPTY
                return inlet_signature.default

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

    # File drops
    def mimeTypes(self) -> list[str]:
        return ["text/uri-list"]

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction

    @staticmethod
    def _imagePaths(data: QMimeData) -> Iterable[pathlib.Path]:
        extensions = {".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".bmp", ".webp"}
        for url in data.urls():
            if url.isLocalFile():
                path = pathlib.Path(url.toLocalFile())
                if path.suffix.lower() in extensions and path.is_file():
                    yield path

    def canDropMimeData(
        self, data: QMimeData, action: Qt.DropAction, node: NodeName | None,
    ) -> bool:
        return action == Qt.DropAction.CopyAction and any(self._imagePaths(data))

    def dropMimeData(
        self, data: QMimeData, action: Qt.DropAction, node: NodeName | None,
    ) -> bool:
        if action != Qt.DropAction.CopyAction:
            return False
        added = False
        for path in self._imagePaths(data):
            reader = self.addNode(OperatorHandle("Read"))
            self.setInletData(reader, "path", path, Qt.ItemDataRole.EditRole)
            added = True
        return added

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
