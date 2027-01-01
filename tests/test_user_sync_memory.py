"""Files under ``memory/`` sync like flows, and a library holding them takes format 3 (#981 review).

A version without the ``memory`` group would keep those files on the remote yet never write them, so
the raised format stops it with ``format_newer`` instead of letting it carry the notes half.
"""
from __future__ import annotations

import json

import pytest

from src import user_library
from src.library_history import HistoryError
from src.library_history import LibraryHistory
from src.user_sync import engine
from tests.test_user_sync import machine, pair, plain_git, remote, remote_files  # noqa: F401 (fixtures)

NOTE = "memory/team.json"


def write(m, path, text):
    target = m.lib / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))  # write_text would add \r on Windows


def remote_format(m) -> int:
    return json.loads(remote_files(m.remote)[".agents-library.json"])["format"]


def test_memory_syncs_like_flows_and_raises_the_format(pair):
    a, b = pair
    write(a, NOTE, '{"m1": "registration is closed"}\n')
    assert a.run()["status"] == "synced"
    assert remote_files(a.remote)[NOTE] == b'{"m1": "registration is closed"}\n'
    assert remote_format(a) == 3
    assert json.loads(a.text(".agents-library.json"))["format"] == 3  # the file here follows the push
    assert a.run()["status"] == "synced" and a.sync.status()["pending"] == 0
    assert b.run()["status"] == "synced"
    assert b.text(NOTE) == '{"m1": "registration is closed"}\n'
    assert json.loads(b.text(".agents-library.json"))["format"] == 3
    write(b, NOTE, '{"m1": "registration is open"}\n')
    b.run()
    a.run()
    assert a.text(NOTE) == '{"m1": "registration is open"}\n'


def test_a_library_without_memory_keeps_its_format(pair):
    a, _ = pair
    write(a, "memory/.DS_Store", "junk")  # files the group never syncs do not count
    a.save("user:shared", "# Shared\n\nsecond text\n")
    assert a.run()["status"] == "synced"
    assert remote_format(a) == 2 and "memory/.DS_Store" not in remote_files(a.remote)


def test_a_version_without_the_memory_group_stops_instead_of_carrying_it(pair, monkeypatch):
    a, b = pair
    write(a, NOTE, '{"m1": 1}\n')
    a.run()
    monkeypatch.setattr(engine, "READABLE_FORMAT", 2)  # what an older version reads
    result = b.run()
    assert result["status"] == "attention" and result["reason"] == "format_newer"
    assert not (b.lib / NOTE).exists()
    monkeypatch.undo()  # updated again: the notes arrive
    assert b.run()["status"] == "synced" and b.text(NOTE) == '{"m1": 1}\n'


def test_a_deleted_note_is_deleted_everywhere_and_the_format_stays(pair):
    a, b = pair
    write(a, NOTE, '{"m1": 1}\n')
    a.run()
    b.run()
    (b.lib / NOTE).unlink()
    assert b.run()["status"] == "synced"
    assert NOTE not in remote_files(a.remote)
    a.run()
    assert not (a.lib / NOTE).exists()
    assert remote_format(a) == 3  # never lowered: an older version must not take the library back


def test_memory_pushed_without_the_format_is_raised_by_the_next_sync(pair, tmp_path):
    a, b = pair
    clone = tmp_path / "by-hand"
    plain_git("clone", "--quiet", str(a.remote), str(clone))
    (clone / "memory").mkdir()
    (clone / NOTE).write_bytes(b'{"m1": 1}\n')
    plain_git("add", ".", cwd=clone)
    plain_git("commit", "--quiet", "-m", "a note added by hand", cwd=clone)
    plain_git("push", "--quiet", "origin", "main", cwd=clone)
    assert remote_format(a) == 2
    a.save("user:later", "# Later\n")
    assert a.run()["status"] == "synced"
    assert a.text(NOTE) == '{"m1": 1}\n' and remote_format(a) == 3


def test_excluded_memory_stays_on_its_machine(pair):
    a, b = pair
    asked = a.sync.change_scopes(exclude=["memory"])
    a.sync.change_scopes(exclude=["memory"], confirm=asked.get("hash"))
    write(a, NOTE, '{"m1": 1}\n')
    assert a.run()["status"] == "synced"
    assert NOTE not in remote_files(a.remote) and remote_format(a) == 2
    assert a.text(NOTE) == '{"m1": 1}\n'


def test_an_older_flow_history_refuses_the_library_that_pushed_memory(pair, monkeypatch):
    a, _ = pair
    write(a, NOTE, '{"m1": 1}\n')
    a.run()
    monkeypatch.setattr(user_library, "READABLE_FORMAT", 2)  # a rolled-back installation
    with pytest.raises(HistoryError, match="format is newer"):
        LibraryHistory(a.lib).validate_repository()
