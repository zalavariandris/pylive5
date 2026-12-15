"""Run the same operator lifecycle demo that can be opened in GraphCook."""

import json
from pathlib import Path
from queue import Queue
from typing import Any

from graphcook.engine.staged_observable_engine4 import ExecutionSession, NodeId, SucceededStatus


def main() -> None:
    path = Path(__file__).resolve().parents[2] / "examples" / "operator_lifecycle_demo.cook.json"
    session = ExecutionSession.fromdict(json.loads(path.read_text(encoding="utf-8")))
    tracker = NodeId("tracker")
    frames: Queue[Any] = Queue()
    actions: Queue[tuple[NodeId, str, BaseException | None]] = Queue()

    def on_status(nodes: frozenset[NodeId]) -> None:
        if tracker in nodes:
            status = session.node_status(tracker)
            if isinstance(status, SucceededStatus):
                frames.put(status.value)

    session.events.node_status_changed.connect(on_status)
    session.events.action_finished.connect(lambda *args: actions.put(args))
    session.events.action_progress.connect(lambda node, name, value: print(f"{name}: {value}"))
    session.set_current_node(tracker)
    session.start()
    try:
        first = frames.get(timeout=5)
        print(f"Rendered initial frame: {first.shape}")
        track_forward = session.operator_action(tracker, "track_forward")
        if track_forward is None or not track_forward():
            raise RuntimeError("Tracking action could not start")
        _, _, error = actions.get(timeout=5)
        if error is not None:
            raise error
        print(f"Published {len(session.attribute(tracker, 'tracks'))} tracks; current frame: {session.context()}")
        saved = session.asdict()["graph"]["nodes"]["tracker"]
        assert "runs" not in saved and "scratch" not in saved
        print("Saved node contains tracks; instance working memory stays out of the document.")
        clear_tracks = session.operator_action(tracker, "clear_tracks")
        if clear_tracks is None:
            raise RuntimeError("Clear method is not available")
        clear_tracks()
        print(f"Cleared tracks: {session.attribute(tracker, 'tracks')}")
    finally:
        session.stop()


if __name__ == "__main__":
    main()
