import os
from pathlib import Path

import pytest

from src.daemon import state
from src.daemon.state import atomic_private


def test_atomic_private_replaces_content_without_leftovers(tmp_path):
    # Windows used to raise PermissionError here: it cannot open the parent
    # directory to fsync it, which broke every stdio server start.
    target = tmp_path / "state" / "marker"
    atomic_private(target, "first")
    atomic_private(target, b"second")
    assert target.read_bytes() == b"second"
    assert [path.name for path in target.parent.iterdir()] == ["marker"]


def test_a_state_file_replaced_while_it_is_opened_is_read_again(tmp_path, monkeypatch):
    """Every writer replaces the file, so a reader without the writer's lock can meet a new one between its look and
    its opening. It took that for a file somebody had exchanged, and a gate that reads its state refused a send."""
    path, real, replaced = tmp_path / "state.json", os.open, []
    path.write_text('{"at": 0}')

    def open_after_a_writer(where, *args, **kwargs):
        if Path(where) == path and len(replaced) < writers:
            replaced.append(1)
            state.write_json(path, {"at": len(replaced)})
        return real(where, *args, **kwargs)

    monkeypatch.setattr(state.os, "open", open_after_a_writer)
    writers = 2
    assert state.read_state_json(path, limit=1024, depth=4) == {"at": 2}
    replaced.clear()
    writers = 1000  # one that never stands still is refused, and nobody waits for it
    with pytest.raises(state.StateFileError, match="changed while it was opened"):
        state.read_state_json(path, limit=1024, depth=4)
