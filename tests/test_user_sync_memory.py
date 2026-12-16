"""Files under ``memory/`` sync only from a machine that approved them (#981 review): a connection made
before the group existed gains no authority over them, and while they wait for approval the library's
committed copies win, so an approval never uploads a file's absence as a deletion."""
from __future__ import annotations

from tests.test_user_sync import machine, pair, remote, remote_files  # noqa: F401 (fixtures)

NOTE = "memory/team.json"


def write(m, path, text):
    target = m.lib / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def approve(m):
    asked = m.sync.change_scopes(approve=["memory"])
    assert asked["status"] == "confirmation_needed" and NOTE in asked["upload"]
    assert m.sync.change_scopes(approve=["memory"], confirm=asked["hash"])["status"] == "saved"


def test_memory_waits_for_this_machines_approval(pair):
    a, _ = pair
    write(a, NOTE, '{"m1": "registration is closed"}\n')
    result = a.run()
    assert result["status"] == "attention" and a.sync.status()["pending_groups"] == ["memory"]
    assert NOTE not in remote_files(a.remote)
    approve(a)
    assert a.run()["status"] == "synced"
    assert remote_files(a.remote)[NOTE] == b'{"m1": "registration is closed"}\n'


def test_a_machine_without_approval_receives_memory_but_never_deletes_it(pair):
    a, b = pair
    write(a, NOTE, '{"m1": 1}\n')
    approve(a)
    a.run()
    b.run()
    assert b.text(NOTE) == '{"m1": 1}\n'
    # What an older version leaves behind: the file is in the branch, not on disk.
    (b.lib / NOTE).unlink()
    b.run()
    assert NOTE in remote_files(a.remote)
    assert b.text(NOTE) == '{"m1": 1}\n'          # written back while memory waits here
    assert "deletion_undone" in [record.get("kind") or record.get("reason") for record in b.sync.conflicts()]
    approve(b)
    assert b.run()["status"] == "synced"
    assert NOTE in remote_files(a.remote)
    write(b, NOTE, '{"m1": 2}\n')
    b.run()
    a.run()
    assert a.text(NOTE) == '{"m1": 2}\n'


def test_a_library_without_memory_files_waits_for_nothing(pair):
    a, _ = pair
    a.save("user:shared", "# Shared\n\nsecond text\n")
    assert a.run()["status"] == "synced"
    assert a.sync.status().get("pending_groups", []) == []
