"""The day map's transcript reader, settings and command line (#915)."""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path

import pytest

from src.daymap import __main__ as cli, records, settings as settings_module
from src.daymap.settings import Settings, SettingsError
from src.daymap.transcripts import Reader

FIXTURE = Path(__file__).parent / "fixtures" / "daymap" / "rows.jsonl"
ROWS = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
SID = "11111111-1111-4111-8111-111111111111"
DAY = date(2026, 12, 8)
KEY = b"k" * 32
UTC = Settings(timezone="UTC")


def sid(n: int) -> str:
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def rows(session_id: str, *, at: str = "2026-12-08T09", uuid_prefix: str | None = None) -> list[dict]:
    """The committed rows moved to another session, hour and uuid range."""
    moved = copy.deepcopy(ROWS)
    for index, row in enumerate(moved):
        row["sessionId"] = session_id
        if "uuid" in row:
            row["uuid"] = f"{(uuid_prefix or session_id[:8])}-0000-4000-8000-{index:012x}"
        if "timestamp" in row:
            row["timestamp"] = at + row["timestamp"][13:]
    return moved


def write(config: Path, project: str, session_id: str, lines, *, name: str | None = None) -> Path:
    path = config / "projects" / project / (name or session_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        for line in lines:
            stream.write(line if isinstance(line, bytes) else (json.dumps(line) + "\n").encode())
    return path


def read(config: Path, settings: Settings = UTC, day: date = DAY, git=lambda folder: None):
    return Reader(settings, [config], KEY, git=git).read(day)


def by_thread(result) -> dict:
    return {record["thread"]: record for record in result.threads}


def digest(value: str) -> str:
    return hmac.new(KEY, value.encode(), hashlib.sha256).hexdigest()[:16]


def test_record_has_every_field(tmp_path):
    write(tmp_path, "-work-demo", SID, ROWS)
    result = read(tmp_path, Settings(timezone="UTC", open_repositories=("github.com/owner/name",)))
    assert result.threads == [{
        "thread": "claude:" + SID,
        "app": "local_22222222-2222-4222-8222-222222222222",
        "entry": "desktop",
        "prompted": True,
        "status": "needs_user",
        "status_at": "2026-12-08T09:03:00Z",
        "workspace": {"class": "private", "digest": digest("/work/demo")},
        "prs": [{"class": "open", "repo": "github.com/owner/name", "number": 7}],
        "started_by": "claude:44444444-4444-4444-8444-444444444444",
        "continues": None,
        "first": "2026-12-08T09:00:00Z",
        "last": "2026-12-08T09:04:00Z",
        "prompts": 2,
        "responses": 1,
        "out_tokens": 120,
        "models": ["claude-opus-5-5"],
        "messages_from": {"local_33333333-3333-4333-8333-333333333333": 1},
    }]
    assert set(result.threads[0]) == set(records.FIELDS)
    assert result.counted == {"headless": {"threads": 0, "out_tokens": 0}, "scheduled": {"threads": 0, "out_tokens": 0}}


def _assistant(session_id, uuid, at, message_id, tokens, *, entry="cli", model="claude-sonnet-5-5"):
    return {"type": "assistant", "sessionId": session_id, "uuid": uuid, "timestamp": at, "entrypoint": entry,
            "message": {"id": message_id, "role": "assistant", "model": model, "content": [],
                        "usage": {"output_tokens": tokens}}}


def _user(session_id, uuid, at, *, entry="cli", **extra):
    return {"type": "user", "sessionId": session_id, "uuid": uuid, "timestamp": at, "entrypoint": entry,
            "message": {"role": "user", "content": "text"}, **extra}


def test_fixture_cases(tmp_path):
    t = "2026-12-08T10:00:00Z"
    queued, scheduled, headless, compacted = sid(1), sid(2), sid(3), sid(4)
    parent, fork, split, cleared = sid(5), sid(6), sid(7), sid(8)
    yesterday, started, repeated = sid(9), sid(10), sid(11)
    write(tmp_path, "p", queued, [r for r in rows(queued) if r["type"] in ("attachment", "assistant")])
    write(tmp_path, "p", scheduled, [_user(scheduled, sid(101), t, turnOrigin="scheduled"),
                                     _assistant(scheduled, sid(102), t, "m-s", 7)])
    write(tmp_path, "p", headless, [_user(headless, sid(103), t, entry="sdk-py", turnOrigin="sdk"),
                                    _assistant(headless, sid(104), t, "m-h", 9, entry="sdk-cli")])
    write(tmp_path, "p", compacted, [_user(compacted, sid(105), t, turnOrigin="human", isCompactSummary=True),
                                     _assistant(compacted, sid(106), t, "m-c", 3)])
    write(tmp_path, "p", parent, rows(parent))
    # A fork copies its parent's rows under the parent's sessionId; only its own rows count.
    write(tmp_path, "p", fork, rows(parent) + [_assistant(fork, sid(107), t, "m-f", 5)])
    split_rows = rows(split)
    write(tmp_path, "one", split, split_rows[:3])
    write(tmp_path, "two", split, split_rows[1:])  # the same uuids again in a second project directory
    write(tmp_path, "p", cleared, [_user(cleared, sid(108), t, turnOrigin="human"),
                                   {"type": "derived-from", "v": 1, "sessionId": cleared, "sessions": [
                                       {"type": "claude_code_session", "id": parent, "via": "clear"}]}])
    write(tmp_path, "p", yesterday, [_user(yesterday, sid(109), "2026-12-07T10:00:00Z", turnOrigin="human"),
                                     _assistant(yesterday, sid(110), t, "m-y", 4)])
    write(tmp_path, "p", started, [{"type": "derived-from", "v": 1, "sessionId": started, "sessions": [
                                       {"type": "claude_code_session", "id": parent, "via": "subprocess"}]},
                                   _assistant(started, sid(111), t, "m-st", 6),
                                   {"type": "custom-title", "sessionId": started, "customTitle": "⏳ text"}])
    write(tmp_path, "p", repeated, [_user(repeated, sid(112), t, turnOrigin="human"),
                                    _assistant(repeated, sid(113), t, "m-r", 50),
                                    _assistant(repeated, sid(114), "2026-12-08T10:00:05Z", "m-r", 80),
                                    {"type": "mystery", "sessionId": repeated, "timestamp": t}],
          )
    write(tmp_path, "p", repeated, [b'{"type": "user", "sessionId": "' + repeated.encode()])  # a torn last line
    sub = tmp_path / "projects" / "p" / repeated / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("".join(json.dumps({**_assistant(repeated, sid(115 + i), t, "m-sub", n), "isSidechain": True}) + "\n"
                           for i, n in enumerate((10, 30))))
    result = read(tmp_path)
    threads = by_thread(result)
    assert threads["claude:" + queued]["prompts"] == 1
    assert threads["claude:" + queued]["entry"] == "desktop"
    assert result.counted == {"headless": {"threads": 1, "out_tokens": 9},
                              "scheduled": {"threads": 3, "out_tokens": 7 + 3 + 5}}
    assert "claude:" + compacted not in threads and "claude:" + fork not in threads
    assert threads["claude:" + parent]["prompts"] == 2
    assert threads["claude:" + split]["prompts"] == 2 and threads["claude:" + split]["responses"] == 1
    assert threads["claude:" + split]["status"] == "needs_user"
    assert threads["claude:" + cleared]["continues"] == "claude:" + parent
    assert threads["claude:" + cleared]["status"] is None  # no title at all
    assert threads["claude:" + yesterday]["prompted"] is True and threads["claude:" + yesterday]["prompts"] == 0
    assert threads["claude:" + yesterday]["first"] == "2026-12-08T10:00:00Z"
    assert (threads["claude:" + started]["prompted"], threads["claude:" + started]["status"]) == (False, "waiting")
    assert threads["claude:" + started]["started_by"] == "claude:" + parent
    assert threads["claude:" + repeated]["responses"] == 1
    assert threads["claude:" + repeated]["out_tokens"] == 80 + 30
    assert len(threads) == 7


def test_each_prompt_and_peer_rule_needs_its_row(tmp_path):
    t, s = "2026-12-08T10:00:00Z", sid(20)
    peer = "local_33333333-3333-4333-8333-333333333333"
    write(tmp_path, "p", s, [
        _user(s, sid(201), t, turnOrigin="human"),
        _user(s, sid(202), t, isMeta=True, origin={"kind": "human"}),
        {**_user(s, sid(203), t, turnOrigin="human"),
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "text"}]}},
        _user(s, sid(204), t, turnOrigin="task_notification", origin={"kind": "human"}),
        _user(s, sid(205), t, turnOrigin="peer", origin={"kind": "peer", "from": peer, "handback": True}),
        {"type": "attachment", "sessionId": s, "uuid": sid(206), "timestamp": t,
         "attachment": {"type": "queued_command", "prompt": "text", "origin": {"kind": "peer", "from": peer}}},
        _user(s, sid(207), t, origin={"kind": "human"}),
    ])
    record = read(tmp_path).threads[0]
    assert record["prompts"] == 2  # the first and the last row; turnOrigin absent counts origin.kind
    assert record["messages_from"] == {peer: 1}  # the queued peer message, not the hand-back


PLANT = "zqplanted7f3a"


def test_privacy_no_planted_text_leaves_the_reader(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    s = sid(30)
    lines = rows(s)
    lines[0].update(cwd=f"/work/{PLANT}", gitBranch=PLANT, slug=PLANT,
                    message={"role": "user", "content": PLANT})
    lines[1]["attachment"]["prompt"] = PLANT
    lines[2]["message"]["content"].append({"type": "text", "text": PLANT})
    lines[4]["origin"].update(name=PLANT, body=PLANT)
    lines[5]["customTitle"] = "🙋 " + PLANT
    lines[6].update(prRepository=f"owner/{PLANT}", prUrl=f"https://github.com/owner/{PLANT}/pull/7")
    for kind in ("ai-title", "agent-name", "last-prompt", "frame-link", "relocated"):
        lines.append({"type": kind, "sessionId": s, "aiTitle": PLANT, "agentName": PLANT, "lastPrompt": PLANT,
                      "url": PLANT, "path": PLANT})
    config = tmp_path / "config"
    write(config, f"-work-{PLANT}", s, lines)
    (config / "projects" / f"-work-{PLANT}" / (sid(31) + ".jsonl")).mkdir()  # unreadable
    write(config, f"-work-{PLANT}", sid(32), [PLANT.encode() + b"\xff\xfe{[\n", b"[" * 100000 + b"\n"])
    state = tmp_path / "state"
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    monkeypatch.setattr("src.daymap.transcripts._git_origin", lambda folder: f"github.com/owner/{PLANT}")
    assert cli.main(["--state", str(state), "enable", "--timezone", "UTC"]) == 0
    enabled = capsys.readouterr()
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08", "--json"]) == 0
    as_json = capsys.readouterr()
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08"]) == 0
    as_table = capsys.readouterr()
    shown = json.loads(as_json.out)
    assert len(shown["threads"]) == 1 and shown["skipped_files"] == 1
    assert shown["threads"][0]["status"] == "needs_user"
    assert shown["threads"][0]["workspace"]["class"] == "private"
    assert "1 threads" in as_table.out
    everything = enabled.out + enabled.err + as_json.out + as_json.err + as_table.out + as_table.err + caplog.text
    assert PLANT not in everything
    for path in (state / "daymap").iterdir():
        assert PLANT not in path.read_text(encoding="utf-8", errors="replace")


def test_a_day_in_madrid_starts_at_four_and_follows_daylight_saving():
    madrid = Settings(timezone="Europe/Madrid", day_start_hour=4)
    spring, autumn = madrid.bounds(date(2027, 3, 27)), madrid.bounds(date(2026, 10, 24))
    assert spring[1] - spring[0] == timedelta(hours=23)
    assert autumn[1] - autumn[0] == timedelta(hours=25)
    assert spring[0] == datetime(2027, 3, 27, 3, tzinfo=timezone.utc)
    assert madrid.day_of(datetime(2026, 12, 8, 2, 30, tzinfo=timezone.utc)) == date(2026, 12, 7)
    assert madrid.day_of(datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)) == date(2026, 12, 8)


def test_a_linked_file_or_directory_under_projects_is_not_read(tmp_path):
    outside = tmp_path / "outside"
    write(outside, "real", sid(40), rows(sid(40)))
    config = tmp_path / "config"
    (config / "projects" / "p").mkdir(parents=True)
    try:
        (config / "projects" / "linked").symlink_to(outside / "projects" / "real", target_is_directory=True)
        (config / "projects" / "p" / (sid(40) + ".jsonl")).symlink_to(
            outside / "projects" / "real" / (sid(40) + ".jsonl"))
    except OSError:
        pytest.skip("symlinks are not available")
    assert read(config).threads == []


def test_a_file_older_than_the_day_is_not_opened(tmp_path):
    path = write(tmp_path, "p", SID, ROWS)
    old = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()
    os.utime(path, (old, old))
    assert read(tmp_path).threads == []


def test_odd_rows_leave_fields_empty_and_keep_the_thread(tmp_path):
    t, s = "2026-12-08T10:00:00Z", sid(50)
    write(tmp_path, "p", s, [
        _user(s, sid(501), t, turnOrigin="human"),
        {"type": 7, "sessionId": s, "timestamp": t},
        {"type": "assistant", "sessionId": s, "uuid": sid(502), "timestamp": "0001-01-01T00:00:00+14:00",
         "message": {"id": 5, "usage": {"output_tokens": "many"}}},
        {"type": "custom-title", "sessionId": s, "customTitle": ["not", "text"]},
        {"type": "pr-link", "sessionId": s, "prNumber": True, "prRepository": "o/n", "prUrl": "https://h/o/n/pull/1"},
        _user(s, sid(503), "9999-12-31T23:59:59-23:00", turnOrigin="human"),
    ])
    record = read(tmp_path).threads[0]
    # Both out-of-range times count as missing, so those rows take the earlier row's time.
    assert (record["prompts"], record["responses"], record["status"], record["prs"]) == (2, 0, None, [])


def test_validate_refuses_unknown_keys_and_values_without_echoing_them(tmp_path):
    write(tmp_path, "p", SID, ROWS)
    record = read(tmp_path).threads[0]
    with pytest.raises(records.InvalidRecord) as unknown:
        records.validate({**record, PLANT: 1})
    with pytest.raises(records.InvalidRecord) as bad:
        records.validate({**record, "workspace": {"class": "private", "digest": PLANT}})
    assert PLANT not in str(unknown.value) + str(bad.value)
    assert "workspace" in str(bad.value)


def test_settings_commands_and_a_linked_directory(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    assert cli.main(["--state", str(state), "open-repo", "add", "git@github.com:Owner/Name.git"]) == 0
    assert cli.main(["--state", str(state), "open-repo", "list"]) == 0
    assert capsys.readouterr().out.strip().endswith("github.com/owner/name")
    assert cli.main(["--state", str(state), "enable", "--timezone", "Europe/Madrid"]) == 0
    assert settings_module.load(state).timezone == "Europe/Madrid" and settings_module.load(state).enabled
    assert cli.main(["--state", str(state), "disable"]) == 0
    assert settings_module.load(state) == Settings(timezone="Europe/Madrid", open_repositories=("github.com/owner/name",))
    assert "no service.json" in capsys.readouterr().err
    monkeypatch.setattr("src.schedules.tick.local_zone", lambda: timezone(timedelta(hours=1)))
    with pytest.raises(SettingsError):
        settings_module.enable(Settings())
    linked = tmp_path / "linked-state"
    linked.mkdir()
    try:
        (linked / "daymap").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    (tmp_path / "elsewhere").mkdir()
    for attempt in (lambda: settings_module.update(linked, lambda s: s), lambda: settings_module.load(linked),
                    lambda: settings_module.digest_key(linked)):
        with pytest.raises(SettingsError):
            attempt()
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_the_guide_states_what_is_read_kept_and_never_kept():
    guide = (Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8")
    for heading in ("## What is read", "## What is kept", "## What is never kept"):
        assert heading in guide
