"""The day map's transcript reader, settings and command line (#915)."""

from __future__ import annotations

import copy
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import stat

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
#: The modification time of every fixture file the reader lists: noon of the day under test, inside its
#: bounds, so whether a file is listed never depends on the clock of the machine that runs the tests.
WRITTEN = datetime.combine(DAY, time(12), tzinfo=timezone.utc).timestamp()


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


def dated(path: Path) -> Path:
    """``path`` with ``WRITTEN`` as its modification time; a test of an older file sets its own after."""
    os.utime(path, (WRITTEN, WRITTEN))
    return path


def write(config: Path, project: str, session_id: str, lines, *, name: str | None = None) -> Path:
    path = config / "projects" / project / (name or session_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        for line in lines:
            stream.write(line if isinstance(line, bytes) else (json.dumps(line) + "\n").encode())
    return dated(path)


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
    dated(sub)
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
    unreadable = config / "projects" / f"-work-{PLANT}" / (sid(31) + ".jsonl")
    unreadable.mkdir()
    dated(unreadable)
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


def test_fixture_files_are_dated_inside_the_day_under_test(tmp_path):
    """The reader lists a file by its modification time, so a fixture's comes from the day under test,
    never from the clock of the machine that runs the tests (#1008)."""
    start, end = UTC.bounds(DAY)
    assert start.timestamp() <= os.lstat(write(tmp_path, "p", SID, ROWS)).st_mtime < end.timestamp()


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


def test_open_repo_names_a_clone_url_with_its_port_as_the_reader_does(tmp_path, capsys):
    """A clone URL's explicit port is kept, as ``origin_identity`` keeps it, so adding the repository on
    another port, or removing it by that name, never changes the entry of the one on the default port (#1008)."""
    state = tmp_path / "state"
    for repo in ("host.example/owner/name", "host.example:2222/owner/name", "https://host.example:8443/Owner/Name.git"):
        assert cli.main(["--state", str(state), "open-repo", "add", repo]) == 0
    assert settings_module.load(state).open_repositories == (
        "host.example/owner/name", "host.example:2222/owner/name", "host.example:8443/owner/name")
    assert cli.main(["--state", str(state), "open-repo", "remove", "host.example:8443/owner/name"]) == 0
    assert "removed host.example:8443/owner/name" in capsys.readouterr().out
    assert settings_module.load(state).open_repositories == ("host.example/owner/name", "host.example:2222/owner/name")


@pytest.mark.parametrize("given, saved, removed", [
    # An earlier add saved the clone URL without its port, and this version's name is not on the list.
    ("https://host.example:8443/owner/name.git", ("host.example/owner/name",), ["host.example/owner/name"]),
    # One add before the port was kept and one after it: both names are on the list.
    ("ssh://git@host.example:8443/owner/name.git", ("host.example/owner/name", "host.example:8443/owner/name"),
     ["host.example:8443/owner/name", "host.example/owner/name"]),
    # A port that names no repository now: the earlier add's name is the only one left to take off.
    ("https://host.example:99999/owner/name.git", ("host.example/owner/name",), ["host.example/owner/name"]),
])
def test_open_repo_remove_takes_off_every_name_a_clone_url_was_saved_under(tmp_path, capsys, given, saved, removed):
    """An earlier ``open-repo add`` saved a clone URL without its port, a name the reader still shows,
    so removing the URL takes that name off with this version's, and another port's name stays (#1008)."""
    state, other = tmp_path / "state", "host.example:2222/owner/name"
    settings_module.update(state, lambda s: Settings(open_repositories=(*saved, other)))
    assert cli.main(["--state", str(state), "open-repo", "remove", given]) == 0
    shown = capsys.readouterr()
    assert shown.out.splitlines() == [f"removed {name}; saved days rewritten: 0" for name in removed]
    assert "state directory:" in shown.err  # it writes, so it names the state directory
    assert settings_module.load(state).open_repositories == (other,)


@pytest.mark.parametrize("given", ["github.com/owner/other", "https://host.example:8443/owner/name.git"])
def test_open_repo_remove_of_names_not_on_the_list_fails_and_writes_nothing(tmp_path, capsys, given):
    """Removing a repository none of whose names is on the list is an error, not a report of a removal,
    and it neither replaces the file nor creates the directory, nor names the state directory as the
    commands that write do (#1008)."""
    state = tmp_path / "state"
    assert cli.main(["--state", str(state), "open-repo", "remove", given]) == 2
    error = capsys.readouterr().err
    assert "not on the open list" in error and "state directory" not in error
    assert not (state / "daymap").exists()
    settings_module.update(state, lambda s: Settings(open_repositories=("host.example:2222/owner/name",)))
    path = state / "daymap" / "settings.json"
    saved = (path.read_bytes(), path.stat().st_ino)
    assert cli.main(["--state", str(state), "open-repo", "remove", given]) == 2
    error = capsys.readouterr().err
    assert "nothing was removed" in error and "state directory" not in error
    assert (path.read_bytes(), path.stat().st_ino) == saved


@pytest.mark.parametrize("repo", ["https://host.example:99999/owner/name.git", "host.example:99999/owner/name",
                                  "host.example:65536/owner/name", "host.example:08443/owner/name"])
def test_open_repo_refuses_a_port_the_reader_never_names(tmp_path, capsys, repo):
    """A port above 65535 names no repository, as in the reader; one written with a leading zero is
    never how the reader writes it, so it could only list a name no thread ever has (#1008)."""
    state = tmp_path / "state"
    assert cli.main(["--state", str(state), "open-repo", "add", repo]) == 2
    assert "give the repository as host/owner/name" in capsys.readouterr().err
    assert settings_module.load(state) == Settings()


@pytest.mark.parametrize("port, identity", [
    ("8443", "host.example:8443/owner/name"),
    ("08443", "host.example:8443/owner/name"),
    ("0", "host.example:0/owner/name"),
    ("65535", "host.example:65535/owner/name"),
    ("65536", None),
    ("99999", None),
    ("٨٤٤٣", None),  # Arabic-Indic digits, which normalize_origin drops as a port
    ("0" * 4300 + "1", None),  # more digits than int() converts
])
def test_a_remote_and_a_pull_request_url_agree_on_a_port(tmp_path, port, identity):
    """An ``origin`` remote and a pull request's URL with the same port name the same repository, or
    both name none: such a folder keeps its private digest and such a pull request is left out (#1008)."""
    from src.daymap.transcripts import origin_identity
    s, t = sid(91), "2026-12-08T10:00:00Z"
    remote = f"https://host.example:{port}/owner/name.git"
    write(tmp_path, "p", s, [_user(s, sid(911), t, turnOrigin="human", cwd="/work/ported"),
                             {"type": "pr-link", "sessionId": s, "timestamp": t, "prNumber": 1,
                              "prRepository": "owner/name", "prUrl": f"https://host.example:{port}/owner/name/pull/1"}])
    assert origin_identity(remote) == identity
    listed = Settings(timezone="UTC", open_repositories=(identity,) if identity else ())
    record = read(tmp_path, listed, git=lambda folder: origin_identity(remote)).threads[0]
    if identity is None:
        assert (record["workspace"], record["prs"]) == ({"class": "private", "digest": digest("/work/ported")}, [])
    else:
        assert record["workspace"] == {"class": "open", "repo": identity}
        assert record["prs"] == [{"class": "open", "repo": identity, "number": 1}]


def test_the_guide_states_what_is_read_kept_and_never_kept():
    guide = (Path(__file__).parents[1] / "docs" / "day-map.md").read_text(encoding="utf-8")
    for heading in ("## What is read", "## What is kept", "## What is never kept"):
        assert heading in guide


def test_a_project_that_cannot_be_examined_is_skipped_without_its_name(tmp_path, monkeypatch, capsys):
    config, state = tmp_path / "config", tmp_path / "state"
    write(config, "-work-ok", SID, ROWS)
    write(config, f"-work-{PLANT}", sid(60), rows(sid(60)))
    real_lstat, real_stat = os.lstat, os.stat

    def refusing(real):
        def examine(path, *args, **kwargs):
            if os.fspath(path).endswith(PLANT):  # the project directory itself, as with EACCES on it
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)
        return examine

    monkeypatch.setattr("os.lstat", refusing(real_lstat))
    monkeypatch.setattr("os.stat", refusing(real_stat))
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [config])
    assert cli.main(["--state", str(state), "enable", "--timezone", "UTC"]) == 0
    capsys.readouterr()
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08", "--json"]) == 0
    output = capsys.readouterr()
    shown = json.loads(output.out)
    assert [r["thread"] for r in shown["threads"]] == ["claude:" + SID] and shown["skipped_files"] >= 1
    assert PLANT not in output.out + output.err
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs",
                        lambda directory=None: (_ for _ in ()).throw(PermissionError(13, "denied", f"/x/{PLANT}")))
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08"]) == 1
    assert PLANT not in capsys.readouterr().err


def test_sidechain_rows_and_rows_after_the_day_do_not_count(tmp_path):
    t, s, late = "2026-12-08T10:00:00Z", sid(70), sid(71)
    write(tmp_path, "p", s, [_user(s, sid(701), t, turnOrigin="human"),
                             {**_user(s, sid(702), t, turnOrigin="human"), "isSidechain": True}])
    write(tmp_path, "p", late, [_assistant(late, sid(711), t, "m-l", 4),
                                _user(late, sid(712), "2026-12-09T10:00:00Z", turnOrigin="human"),
                                {"type": "custom-title", "sessionId": late, "customTitle": "🙋 text"}])
    result = read(tmp_path)
    assert [r["prompts"] for r in result.threads] == [1]
    assert result.counted["scheduled"] == {"threads": 1, "out_tokens": 4}


@pytest.mark.parametrize("outside_first", [True, False])
def test_a_copy_of_a_row_not_in_the_day_does_not_hide_one_in_the_day(tmp_path, outside_first):
    """A row without a timestamp takes the time of an earlier row in its own file, so two copies of it in
    two project directories can differ. A copy with no time at all, or with a time before the day, no
    longer keeps one whose time is in the day from counting, whichever directory is read first, and the
    row still counts once (#1008)."""
    s, t = sid(95), "2026-12-08T10:00:00Z"
    prompt = _user(s, sid(951), t, turnOrigin="human")
    del prompt["timestamp"]
    undated, dated_copy, again = ("a", "m", "z") if outside_first else ("z", "a", "m")
    write(tmp_path, undated, s, [prompt])  # the first row of its file: no time at all
    write(tmp_path, dated_copy, s, [_assistant(s, sid(952), t, "m-1", 5), prompt])  # takes 10:00
    write(tmp_path, again, s, [_assistant(s, sid(953), t, "m-2", 7), prompt])
    record = read(tmp_path).threads[0]
    assert (record["prompted"], record["prompts"], record["responses"]) == (True, 1, 2)
    # A copy that takes a time before the day, which starts at 04:00 UTC, does not hide one in the day either.
    config = tmp_path / "before-the-day"
    early, late = ("a", "m") if outside_first else ("m", "a")
    write(config, early, s, [_assistant(s, sid(954), "2026-12-08T01:00:00Z", "m-0", 3), prompt])  # takes 01:00
    write(config, late, s, [_assistant(s, sid(952), t, "m-1", 5), prompt])  # takes 10:00
    record = read(config).threads[0]
    assert (record["prompted"], record["prompts"], record["responses"]) == (True, 1, 1)


def test_the_workspace_and_entry_come_from_the_copy_that_counts_in_either_order(tmp_path):
    """Copies of a row without a timestamp take the times of the rows before them, here one before the
    day and one in it. The copy in the day counts, and its time is also the time of the row's folder and
    entry point, so another row timed between the two copies is the thread's first one with a folder,
    whichever project directory is read first (#1008)."""
    s, t = sid(98), "2026-12-08T10:00:00Z"
    prompt = _user(s, sid(981), t, entry="cli", turnOrigin="human", cwd="/work/copied")
    del prompt["timestamp"]

    def mark(at):  # a row that gives the next one its time and is no activity of its own
        return {"type": "mystery", "sessionId": s, "timestamp": at}

    between = {**mark("2026-12-08T03:00:00Z"), "uuid": sid(982), "entrypoint": "claude-desktop", "cwd": "/work/between"}
    for before_first in (True, False):
        config = tmp_path / str(before_first)
        early, late = ("a", "z") if before_first else ("z", "a")
        write(config, early, s, [mark("2026-12-08T01:00:00Z"), prompt])  # this copy takes 01:00, before the day
        write(config, "m", s, [between])
        write(config, late, s, [mark(t), prompt])  # this one takes 10:00, in the day
        record = read(config).threads[0]
        assert (record["prompts"], record["first"], record["last"]) == (1, t, t), before_first
        assert record["workspace"] == {"class": "private", "digest": digest("/work/between")}, before_first
        assert record["entry"] == "desktop", before_first


def test_the_workspace_comes_from_the_folder_origin(tmp_path):
    write(tmp_path, "p", SID, ROWS)
    listed = Settings(timezone="UTC", open_repositories=("github.com/owner/name",))
    record = read(tmp_path, listed, git=lambda folder: "github.com/owner/name").threads[0]
    assert record["workspace"] == {"class": "open", "repo": "github.com/owner/name"}
    unlisted = read(tmp_path, git=lambda folder: "github.com/owner/name").threads[0]
    assert unlisted["workspace"] == {"class": "private", "digest": digest("github.com/owner/name")}


def _git_repository(monkeypatch, folder: Path, url: str) -> None:
    """A repository at ``folder`` with ``url`` as origin, made without an inherited variable such as a
    hook's ``GIT_DIR`` that would make git change another repository; skipped only without git."""
    import subprocess
    from src.daymap.transcripts import GIT_REPOSITORY_VARIABLES
    for name in GIT_REPOSITORY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    try:
        subprocess.run(["git", "init", "-q", str(folder)], check=True, capture_output=True)
    except OSError:
        pytest.skip("git is not available")
    subprocess.run(["git", "-C", str(folder), "remote", "add", "origin", url], check=True, capture_output=True)


def test_git_origin_reads_the_folders_remote(tmp_path, monkeypatch):
    from src.daymap.transcripts import _git_origin
    _git_repository(monkeypatch, tmp_path, "git@github.com:Owner/Name.git")
    assert _git_origin(str(tmp_path)) == "github.com/owner/name"
    assert _git_origin(str(tmp_path / "missing")) is None


def test_a_subagent_file_in_two_project_directories_counts_once(tmp_path):
    for project in ("one", "two"):
        write(tmp_path, project, SID, ROWS)
        sub = tmp_path / "projects" / project / SID / "subagents" / "agent-a1.jsonl"
        sub.parent.mkdir(parents=True)
        sub.write_text(json.dumps({**_assistant(SID, sid(801), "2026-12-08T09:30:00Z", "m-sub", 100),
                                   "isSidechain": True}) + "\n")
        dated(sub)
    assert read(tmp_path).threads[0]["out_tokens"] == 120 + 100


def test_validate_and_settings_refuse_odd_values(tmp_path):
    write(tmp_path, "p", SID, ROWS)
    record = read(tmp_path).threads[0]
    for odd in ("2026-19-99T99:99:99Z", "٢٠٢٦-12-08T09:00:00Z"):
        with pytest.raises(records.InvalidRecord):
            records.validate({**record, "first": odd})
    folder = tmp_path / "state" / "daymap"
    folder.mkdir(parents=True)
    (folder / "settings.json").write_text(json.dumps({"open_repositories": [None]}))
    with pytest.raises(SettingsError):
        settings_module.load(tmp_path / "state")


def _list_by(monkeypatch, by_handle: bool) -> None:
    """The reader lists a directory through a descriptor, as on POSIX, or by path, as on Windows."""
    from src.daymap import transcripts
    if by_handle and not transcripts._LIST_BY_HANDLE:
        pytest.skip("this platform lists a directory by path")
    monkeypatch.setattr(transcripts, "_LIST_BY_HANDLE", by_handle)


@pytest.mark.parametrize("by_handle", [True, False], ids=["by-descriptor", "by-path"])
def test_a_project_that_cannot_be_listed_counts_as_skipped(tmp_path, monkeypatch, by_handle):
    _list_by(monkeypatch, by_handle)
    write(tmp_path, "-work-ok", SID, ROWS)
    write(tmp_path, f"-work-{PLANT}", sid(61), rows(sid(61)))
    real_scandir, real_open = os.scandir, os.open

    def refuse(path):  # the project directory itself, as with EACCES on it; a descriptor passes
        if isinstance(path, (str, os.PathLike)) and os.fspath(path).endswith(PLANT):
            raise PermissionError(13, "Permission denied", os.fspath(path))

    def scandir(path):
        refuse(path)
        return real_scandir(path)

    def opening(path, flags, *args, **kwargs):  # a listing through a descriptor opens the directory first
        refuse(path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    monkeypatch.setattr("src.daymap.transcripts.os.open", opening)
    result = read(tmp_path)
    assert [r["thread"] for r in result.threads] == ["claude:" + SID]
    assert result.skipped_files == 1


def test_each_read_counts_only_the_files_it_skipped(tmp_path):
    """One reader read again reports that read's skipped files, not a total since it was made (#1008)."""
    write(tmp_path, "p", SID, ROWS)
    unreadable = tmp_path / "projects" / "p" / (sid(31) + ".jsonl")
    unreadable.mkdir()
    dated(unreadable)
    reader = Reader(UTC, [tmp_path], KEY, git=lambda folder: None)
    assert [reader.read(DAY).skipped_files for _ in range(2)] == [1, 1]
    unreadable.rmdir()
    assert reader.read(DAY).skipped_files == 0


def test_git_runs_in_the_folder_without_naming_it(tmp_path, monkeypatch):
    import subprocess
    from src.daymap import transcripts
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="git@github.com:Owner/Name.git\n", stderr="")

    monkeypatch.setattr(transcripts.subprocess, "run", run)
    folder = str(tmp_path / f"work-{PLANT}")
    assert transcripts._git_origin.__wrapped__(folder) == "github.com/owner/name"
    (args, kwargs), = calls
    assert not any(PLANT in str(arg) for arg in args) and kwargs["cwd"] == folder


def test_reads_take_a_shared_lock_and_threads_refuses_a_missing_state(tmp_path, monkeypatch, capsys):
    import contextlib
    import src.file_lock
    state = tmp_path / "state"
    assert settings_module.load(state) == Settings() and not state.exists()
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08"]) == 2
    assert not state.exists() and "does not exist" in capsys.readouterr().err
    settings_module.update(state, lambda s: settings_module.replace_enabled(s, True))
    settings_module.digest_key(state)
    seen = []
    real = src.file_lock.file_lock

    @contextlib.contextmanager
    def recording(path, **kwargs):
        seen.append(kwargs.get("shared", False))
        with real(path, **kwargs) as lease:
            yield lease

    monkeypatch.setattr(src.file_lock, "file_lock", recording)
    assert settings_module.load(state).enabled
    settings_module.digest_key(state)
    assert seen == [True, True]


@pytest.mark.parametrize("zone, day", [("UTC", "9999-12-31"), ("Asia/Tokyo", "0001-01-01")])
def test_threads_refuses_a_day_whose_bounds_cannot_be_represented(tmp_path, monkeypatch, capsys, zone, day):
    """The day after 9999-12-31 does not exist, and 0001-01-01 04:00 in Tokyo is a time before the first
    UTC date; such a day is refused like a malformed one, not raised past the command's errors (#1008)."""
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [])
    state = tmp_path / "state"
    assert cli.main(["--state", str(state), "enable", "--timezone", zone]) == 0
    capsys.readouterr()
    assert cli.main(["--state", str(state), "threads", "--day", day]) == 2
    assert "error: --day" in capsys.readouterr().err
    assert cli.main(["--state", str(state), "threads", "--day", "9999-12-30"]) == 0


@pytest.mark.parametrize("saved, noted", [(None, True), (b"", True), (b"ab" * 32 + b"\n", False)])
def test_threads_notes_the_state_directory_whenever_it_writes_the_key(tmp_path, monkeypatch, capsys, saved, noted):
    """A missing or empty key file gets a new key, and then ``threads`` names the state directory as the
    commands that write do; reading a valid key stays quiet (#1008)."""
    monkeypatch.setattr("src.daemon.client_dirs.claude_config_dirs", lambda directory=None: [])
    state = tmp_path / "state"
    settings_module.update(state, lambda s: s)  # the day-map directory, with no key yet
    if saved is not None:
        (state / "daymap" / settings_module.KEY_FILE).write_bytes(saved)
    assert cli.main(["--state", str(state), "threads", "--day", "2026-12-08"]) == 0
    assert ("state directory:" in capsys.readouterr().err) is noted
    assert len(settings_module.digest_key(state)) == 32


@pytest.mark.parametrize("command", [["threads", "--day", "2026-12-08"], ["status"], ["enable", "--timezone", "UTC"]],
                         ids=["threads", "status", "enable"])
@pytest.mark.parametrize("as_on_3_13", [False, True], ids=["this-python", "as-on-3.13"])
def test_a_state_directory_in_a_symlink_loop_is_an_error_without_its_path(tmp_path, monkeypatch, capsys,
                                                                          as_on_3_13, command):
    """Resolving a state directory through a symlink loop raises RuntimeError naming the path on Python
    3.11 and 3.12, and returns the path unresolved on 3.13 and later, which the second case makes this
    Python do too. Either way every command reports the same error, without the path (#1008)."""
    loop = tmp_path / f"loop-{PLANT}"
    try:
        loop.symlink_to(loop)
    except OSError:
        pytest.skip("symlinks are not available")
    if as_on_3_13:  # resolve as realpath alone, which leaves a loop unresolved instead of raising
        monkeypatch.setattr(Path, "resolve",
                            lambda self, strict=False: type(self)(os.path.realpath(self, strict=strict)))
    assert cli.main(["--state", str(loop / "state"), *command]) == 2
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(loop / "state"))
    assert cli.main(command) == 2
    shown = capsys.readouterr()
    assert shown.err.count("error: the state directory cannot be resolved") == 2
    assert PLANT not in shown.out + shown.err


def test_day_of_agrees_with_bounds_when_a_clock_change_skips_the_start_hour():
    troll = Settings(timezone="Antarctica/Troll", day_start_hour=2)
    jump = datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc)  # local 03:30: the clock went from 01:00 to 03:00
    assert troll.day_of(jump) == date(2026, 3, 28)
    cases = ((troll, datetime(2026, 3, 27, tzinfo=timezone.utc)), (troll, datetime(2026, 10, 23, tzinfo=timezone.utc)),
             (Settings(timezone="Europe/Madrid", day_start_hour=2), datetime(2027, 3, 26, tzinfo=timezone.utc)),
             (Settings(timezone="Pacific/Apia", day_start_hour=4), datetime(2011, 12, 28, tzinfo=timezone.utc)),
             # 2010-11-07 03:15Z to 03:45Z in Goose_Bay with a start at midnight belong to the next date
             (Settings(timezone="America/Goose_Bay", day_start_hour=0), datetime(2010, 11, 5, tzinfo=timezone.utc)))
    for settings, start in cases:
        for step in range(6 * 24 * 4):
            moment = start + timedelta(minutes=15 * step)
            begin, end = settings.bounds(settings.day_of(moment))
            assert begin <= moment < end, (settings.timezone, moment)


def test_a_subagent_beside_an_old_transcript_counts_when_another_is_from_the_day(tmp_path):
    old = write(tmp_path, "one", SID, ROWS)
    stamp = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()
    os.utime(old, (stamp, stamp))
    write(tmp_path, "two", SID, ROWS)
    sub = tmp_path / "projects" / "one" / SID / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(json.dumps(_assistant(SID, sid(801), "2026-12-08T09:30:00Z", "m-sub", 100)) + "\n")
    dated(sub)
    assert read(tmp_path).threads[0]["out_tokens"] == 120 + 100
    os.utime(tmp_path / "projects" / "two" / (SID + ".jsonl"), (stamp, stamp))
    assert read(tmp_path).threads == []


@pytest.mark.parametrize("error, skipped", [(PermissionError, 1), (FileNotFoundError, 0)])
def test_a_subagent_directory_that_cannot_be_listed_counts_as_skipped(tmp_path, monkeypatch, error, skipped):
    write(tmp_path, "p", SID, ROWS)
    nested = tmp_path / "projects" / "p" / SID / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-a1.jsonl").write_text(
        json.dumps(_assistant(SID, sid(801), "2026-12-08T09:30:00Z", "m-sub", 100)) + "\n")
    dated(nested / "agent-a1.jsonl")
    real_scandir = os.scandir

    def scandir(path):  # a project listed through a descriptor passes
        if isinstance(path, (str, os.PathLike)) and Path(os.fspath(path)) == nested:
            raise error(13 if error is PermissionError else 2, "cannot list", os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    result = read(tmp_path)
    assert result.skipped_files == skipped and result.threads[0]["out_tokens"] == 120


def test_an_implausible_output_count_counts_as_missing(tmp_path):
    """A count of thousands of digits is malformed: it adds nothing, in the session's rows and a
    subagent's alike, and the response still counts. Summed, such counts would pass 4300 digits, which
    ``str`` and ``json.dumps`` refuse, and abort the export (#1008)."""
    huge, t = int("9" * 4300), "2026-12-08T10:00:00Z"  # the most digits json.loads converts
    s, quiet = sid(96), sid(97)
    write(tmp_path, "p", s, [_user(s, sid(961), t, turnOrigin="human"), _assistant(s, sid(962), t, "m-1", huge),
                             _assistant(s, sid(963), t, "m-2", huge), _assistant(s, sid(964), t, "m-3", 11)])
    sub = tmp_path / "projects" / "p" / s / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("".join(json.dumps(_assistant(s, sid(965 + i), t, f"m-sub-{i}", n)) + "\n"
                           for i, n in enumerate((huge, 13))))
    dated(sub)
    write(tmp_path, "p", quiet, [_assistant(quiet, sid(971), t, "m-q1", huge),
                                 _assistant(quiet, sid(972), t, "m-q2", 5)])
    result = read(tmp_path)
    record = result.threads[0]
    assert (record["responses"], record["out_tokens"]) == (3, 11 + 13)
    assert result.counted["scheduled"] == {"threads": 1, "out_tokens": 5}
    assert json.loads(json.dumps(result.to_json()))["threads"][0]["out_tokens"] == 24


def test_a_response_whose_content_is_not_a_list_still_counts(tmp_path):
    s = sid(70)
    reply = _assistant(s, sid(702), "2026-12-08T10:01:00Z", "m-odd", 33)
    reply["message"]["content"] = 7
    write(tmp_path, "p", s, [_user(s, sid(701), "2026-12-07T23:00:00Z", turnOrigin="human"), reply])
    record = read(tmp_path).threads[0]
    assert (record["responses"], record["out_tokens"], record["first"]) == (1, 33, "2026-12-08T10:01:00Z")


def test_the_app_id_does_not_depend_on_the_order_of_project_directories(tmp_path):
    write(tmp_path, "a", SID, [ROWS[3]])  # the result row alone, read before the call that asked for it
    write(tmp_path, "z", SID, ROWS)
    assert read(tmp_path).threads[0]["app"] == "local_22222222-2222-4222-8222-222222222222"
    for config, change in (("other-tool", {"name": "mcp__other__get_session"}),
                           ("other-session", {"input": {"session_id": "local_55555555-5555-4555-8555-555555555555"}})):
        other = copy.deepcopy(ROWS)
        other[2]["message"]["content"][0].update(change)
        write(tmp_path / config, "a", SID, other)
        assert read(tmp_path / config).threads[0]["app"] is None, config


@pytest.mark.parametrize("in_subagent, largest", [(50, 120), (500, 500)])
def test_a_message_id_in_the_session_and_a_subagent_counts_once_with_its_largest_count(tmp_path, in_subagent, largest):
    write(tmp_path, "p", SID, ROWS)  # msg_1 with 120 output tokens
    sub = tmp_path / "projects" / "p" / SID / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("".join(json.dumps(row) + "\n" for row in (
        _assistant(SID, sid(801), "2026-12-08T09:30:00Z", "msg_1", in_subagent),
        _assistant(SID, sid(802), "2026-12-08T09:31:00Z", "m-sub", 7))))
    dated(sub)
    record = read(tmp_path).threads[0]
    assert (record["responses"], record["out_tokens"]) == (1, largest + 7)


@pytest.mark.parametrize("inherited", [("GIT_DIR", "GIT_WORK_TREE"), ("GIT_COMMON_DIR",)])
def test_git_ignores_inherited_variables_that_select_another_repository(tmp_path, monkeypatch, inherited):
    from src.daymap.transcripts import _git_origin
    mine, other = tmp_path / "mine", tmp_path / "other"
    _git_repository(monkeypatch, mine, "git@github.com:Owner/Mine.git")
    _git_repository(monkeypatch, other, "git@github.com:Owner/Other.git")
    values = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other), "GIT_COMMON_DIR": str(other / ".git")}
    for name in inherited:
        monkeypatch.setenv(name, values[name])
    assert _git_origin.__wrapped__(str(mine)) == "github.com/owner/mine"


@pytest.mark.parametrize("message", [None, "text", 7, ["list"]])
@pytest.mark.parametrize("prompted", [True, False])
def test_an_assistant_row_without_a_message_object_still_makes_the_session_active(tmp_path, message, prompted):
    s, at = sid(80), "2026-12-08T10:00:00Z"
    reply = {"type": "assistant", "sessionId": s, "uuid": sid(802), "timestamp": at, "entrypoint": "sdk-py"}
    if message is not None:
        reply["message"] = message
    earlier = [_user(s, sid(801), "2026-12-07T23:00:00Z", entry="sdk-py", turnOrigin="human")] if prompted else []
    write(tmp_path, "p", s, [*earlier, reply])
    result = read(tmp_path)
    if prompted:
        record = result.threads[0]
        assert (record["responses"], record["out_tokens"], record["models"], record["first"]) == (0, 0, [], at)
    else:
        assert result.threads == []
        assert result.counted["headless"] == {"threads": 1, "out_tokens": 0}


@pytest.mark.parametrize("saved, expected", [
    ({}, Settings()),
    ({"day_start_hour": 6}, Settings(day_start_hour=6)),
    ({"enabled": True, "timezone": "UTC"}, Settings(enabled=True, timezone="UTC")),
])
def test_settings_without_a_key_take_its_default(tmp_path, saved, expected):
    folder = tmp_path / "state" / "daymap"
    folder.mkdir(parents=True)
    (folder / "settings.json").write_text(json.dumps(saved))
    assert settings_module.load(tmp_path / "state") == expected
    assert settings_module.update(tmp_path / "state", lambda s: s) == expected
    (folder / "settings.json").write_text(json.dumps({**saved, "open_repositories": "github.com/o/n"}))
    with pytest.raises(SettingsError):
        settings_module.load(tmp_path / "state")


def test_a_change_the_store_could_not_load_again_is_not_saved(tmp_path, monkeypatch, capsys):
    """The writer keeps the reader's ceiling: a result past it is refused, the file stays loadable."""
    monkeypatch.setattr(settings_module, "MAX_FILE_BYTES", 4096)  # the reader's ceiling, kept small here
    state = tmp_path / "state"
    assert cli.main(["--state", str(state), "open-repo", "add", "github.com/owner/name"]) == 0
    saved = (state / "daymap" / "settings.json").read_bytes()
    capsys.readouterr()
    too_long = "github.com/owner/" + "n" * settings_module.MAX_FILE_BYTES
    assert cli.main(["--state", str(state), "open-repo", "add", too_long]) == 2
    assert "too large" in capsys.readouterr().err
    assert (state / "daymap" / "settings.json").read_bytes() == saved
    assert cli.main(["--state", str(state), "open-repo", "remove", "github.com/owner/name"]) == 0
    assert settings_module.load(state) == Settings()


def test_the_settings_ceiling_is_the_size_on_disk(tmp_path, monkeypatch):
    """A file of exactly the ceiling is saved and loads, one byte more is refused: the bytes measured
    are the bytes on disk, with no newline translation, and the writer's limit is the reader's."""
    monkeypatch.setattr(settings_module, "MAX_FILE_BYTES", 4096)
    state = tmp_path / "state"
    path = state / "daymap" / "settings.json"
    short = "github.com/owner/n"
    settings_module.update(state, lambda s: Settings(open_repositories=(short,)))
    exact = short + "n" * (settings_module.MAX_FILE_BYTES - path.stat().st_size)
    settings_module.update(state, lambda s: Settings(open_repositories=(exact,)))
    assert path.stat().st_size == settings_module.MAX_FILE_BYTES
    assert settings_module.load(state).open_repositories == (exact,)
    on_disk = path.read_bytes()
    with pytest.raises(SettingsError, match="too large"):
        settings_module.update(state, lambda s: Settings(open_repositories=(exact + "n",)))
    assert path.read_bytes() == on_disk


def test_a_multi_day_read_replays_each_file_only_into_the_days_it_is_listed_for(tmp_path):
    """#950: a file a read of the later day alone does not list never changes that day in ``read_days``."""
    before, day = DAY - timedelta(days=1), DAY
    prompted = write(tmp_path, "a", SID, [_user(SID, sid(901), f"{before}T09:00:00Z", turnOrigin="human")])
    stamp = datetime(2026, 12, 7, 10, tzinfo=timezone.utc).timestamp()
    os.utime(prompted, (stamp, stamp))
    write(tmp_path, "b", SID, [_assistant(SID, sid(902), f"{day}T09:00:00Z", "m-b", 7, entry="sdk-py")])
    reader = Reader(UTC, [tmp_path], KEY)
    spans = [(d, *UTC.bounds(d)) for d in (before, day)]
    together = reader.read_days(spans)
    assert together[1] == read(tmp_path, day=day)
    assert together[0] == read(tmp_path, day=before)


def test_a_subagent_file_counts_only_for_days_its_session_has_a_main_file_from(tmp_path, monkeypatch):
    """#950: a subagent file newer than every main file of its session is listed only up to the newest one."""
    from src.memory import native
    before = DAY - timedelta(days=1)
    main = write(tmp_path, "p", SID, rows(SID, at=f"{before}T09"))
    stamp = datetime(2026, 12, 7, 10, tzinfo=timezone.utc).timestamp()
    os.utime(main, (stamp, stamp))
    sub = tmp_path / "projects" / "p" / SID / "subagents" / "agent-a1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text(json.dumps(_assistant(SID, sid(903), f"{DAY}T09:30:00Z", "m-sub", 100)) + "\n")
    spans = [(d, *UTC.bounds(d)) for d in (before, DAY)]
    together = Reader(UTC, [tmp_path], KEY).read_days(spans)
    assert together[1] == read(tmp_path, day=DAY)
    assert together[1].threads == [] and together[1].counted["headless"]["out_tokens"] == 0
    real_open = native.open_in_store  # the reader opens transcripts through it, looked up at call time

    def open_in_store(store, path):  # the subagent file cannot be read
        if Path(path) == sub:
            raise PermissionError(13, "held open", os.fspath(path))
        return real_open(store, path)

    monkeypatch.setattr(native, "open_in_store", open_in_store)
    together = Reader(UTC, [tmp_path], KEY).read_days(spans)
    assert [r.skipped_files for r in together] == [1, 0] and read(tmp_path, day=DAY).skipped_files == 0


@pytest.mark.parametrize("failing", ["list", "folder", "file"])
def test_an_unlistable_subagent_directory_counts_only_for_days_its_session_is_listed(tmp_path, monkeypatch, failing):
    """#950: a subagent directory, folder or file that cannot be examined counts for the days a daily read walks it."""
    before = DAY - timedelta(days=1)
    main = write(tmp_path, "p", SID, rows(SID, at=f"{before}T09"))
    stamp = datetime(2026, 12, 7, 10, tzinfo=timezone.utc).timestamp()
    os.utime(main, (stamp, stamp))
    nested = tmp_path / "projects" / "p" / SID / "subagents"
    nested.mkdir(parents=True)
    agent = nested / "agent-a1.jsonl"
    agent.write_text(json.dumps(_assistant(SID, sid(904), f"{DAY}T09:30:00Z", "m-sub", 100)) + "\n")
    real_scandir, real_lstat = os.scandir, os.lstat
    target = {"folder": nested.parent, "file": agent}.get(failing)

    def scandir(path):
        if failing == "list" and not isinstance(path, int) and Path(os.fspath(path)) == nested:
            raise PermissionError(13, "cannot list", os.fspath(path))
        return real_scandir(path)

    def lstat(path, *args, **kwargs):
        if target is not None and Path(os.fspath(path)) == target:
            raise PermissionError(13, "cannot examine", os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    monkeypatch.setattr("src.daymap.transcripts.os.lstat", lstat)
    days = (before - timedelta(days=1), before, DAY)  # the session's newest main file is from the middle day
    together = Reader(UTC, [tmp_path], KEY).read_days([(d, *UTC.bounds(d)) for d in days])
    assert [r.skipped_files for r in together] == [1, 1, 0]
    assert read(tmp_path, day=DAY).skipped_files == 0


def _swap_when_asked(real, target: Path, outside: Path, *, about: Path, nth: int = 1):
    """A link test that answers like ``real`` but, when asked about ``about`` for the ``nth`` time, first
    replaces the directory ``target`` with a link to ``outside``: the race between a check and its use."""
    asked = {"count": 0}

    def check(path):
        answer = real(path)
        if Path(path) == about:
            asked["count"] += 1
            if asked["count"] == nth:
                target.rename(target.with_name(target.name + "-moved"))
                target.symlink_to(outside, target_is_directory=True)
        return answer
    return check


def _symlinks_or_skip(tmp_path):
    try:
        (tmp_path / "probe").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")


#: What Windows' ``lstat`` answers for a directory junction besides its own identity: a directory that is a
#: reparse point with a mount point's tag, never ``S_IFLNK``.
JUNCTION = {"st_file_attributes": getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
            | getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
            "st_reparse_tag": getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)}


class _Seen:
    """An ``lstat`` result with some of its fields answered otherwise."""

    def __init__(self, real, **fields):
        self._real = real
        vars(self).update(fields)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _lstat_as_on_windows(monkeypatch, *, file_ids: bool = True) -> None:
    """``os.lstat`` answers as on Windows, where a test's symbolic link stands for a directory junction;
    without ``file_ids`` every file ID is 0, as on a file system that reports none."""
    real = os.lstat

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        fields = {} if file_ids else {"st_ino": 0}
        if stat.S_ISLNK(info.st_mode):
            fields.update(JUNCTION, st_mode=stat.S_IFDIR | stat.S_IMODE(info.st_mode))
        return _Seen(info, **fields) if fields else info

    monkeypatch.setattr("os.lstat", lstat)


@pytest.mark.parametrize("by_handle", [True, False], ids=["by-descriptor", "by-path"])
def test_a_project_swapped_for_a_link_after_its_check_is_not_read(tmp_path, monkeypatch, by_handle):
    """Listed through a descriptor or by path, the swapped project is refused as it is listed, so nothing
    in the link's target is listed or read. A directory swapped only after its listing is refused as its
    file is opened (``test_a_subagent_file_read_through_a_directory_swapped_after_listing_is_refused``)."""
    from src.environments import is_link
    _list_by(monkeypatch, by_handle)
    _symlinks_or_skip(tmp_path)
    outside = tmp_path / "outside"
    write(outside, "real", sid(70), rows(sid(70)))
    config = tmp_path / "config"
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    # The second question about the project is the listing's own, after _directory examined it.
    check = _swap_when_asked(is_link, project, outside / "projects" / "real", about=project, nth=2)
    result = Reader(UTC, [config], KEY, link_check=check).read(DAY)
    assert (result.threads, result.skipped_files) == ([], 1)


@pytest.mark.parametrize("swapped", ["the project", "the projects directory above it"])
def test_a_directory_swapped_for_a_link_after_its_check_is_not_listed(tmp_path, swapped):
    """A project, or the directory above it, swapped for a link between the project's check and its
    listing is not listed through the link: the listing opens each directory from the configuration
    directory down without following a link, so no name in the link's target is seen, and the project
    counts as skipped. A platform that cannot open a directory that way lists it by path (#1008)."""
    from src.environments import is_link
    if not (os.open in os.supports_dir_fd and os.scandir in os.supports_fd
            and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")):
        pytest.skip("this platform lists a directory by path")
    _symlinks_or_skip(tmp_path)
    outside = tmp_path / "outside"
    write(outside, "p", sid(72), rows(sid(72)))
    config = tmp_path / "config"
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    target, link = (project, outside / "projects" / "p") if swapped == "the project" else (
        config / "projects", outside / "projects")
    reader = Reader(UTC, [config], KEY, link_check=_swap_when_asked(is_link, target, link, about=project))
    assert (reader._children(project), reader.skipped) == ([], 1)


@pytest.mark.parametrize("change", ["a link", "another directory", "a junction, with no file IDs"])
def test_a_directory_listed_by_path_that_changes_while_it_is_listed_is_refused(tmp_path, monkeypatch, change):
    """Where a directory cannot be listed through a descriptor (Windows), it is listed by path, and its
    identity is read before and after: a project that became a link or another directory while it was
    listed is not listed through it and counts as skipped (#1008, item 7). A junction, which Windows'
    ``lstat`` reports as a directory, is refused as one even where no file ID tells the two apart."""
    from src.daymap import transcripts
    if change != "another directory":
        _symlinks_or_skip(tmp_path)
    monkeypatch.setattr(transcripts, "_LIST_BY_HANDLE", False)
    outside = tmp_path / "outside"
    write(outside, "p", sid(73), rows(sid(73)))
    config = tmp_path / "config"
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    if change == "a junction, with no file IDs":
        _lstat_as_on_windows(monkeypatch, file_ids=False)
    real_scandir = os.scandir

    def scandir(path):  # the swap lands between the identity read before the listing and the listing
        if Path(path) == project:
            project.rename(project.with_name("p-moved"))
            if change != "another directory":
                project.symlink_to(outside / "projects" / "p", target_is_directory=True)
            else:
                project.mkdir()
                (project / f"{sid(74)}.jsonl").write_text("")
        return real_scandir(path)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    reader = Reader(UTC, [config], KEY)
    assert (reader._children(project), reader.skipped) == ([], 1)


def test_a_directory_listed_by_path_that_holds_still_is_listed(tmp_path, monkeypatch):
    from src.daymap import transcripts
    monkeypatch.setattr(transcripts, "_LIST_BY_HANDLE", False)
    project = tmp_path / "config" / "projects" / "p"
    project.mkdir(parents=True)
    (project / f"{sid(75)}.jsonl").write_text("")
    reader = Reader(UTC, [tmp_path / "config"], KEY)
    assert (reader._children(project), reader.skipped) == ([project / f"{sid(75)}.jsonl"], 0)


def test_a_project_swapped_for_a_junction_after_its_check_is_not_listed_by_path(tmp_path, monkeypatch):
    """Windows' ``lstat`` reports a directory junction as a directory carrying ``FILE_ATTRIBUTE_REPARSE_POINT``,
    with the junction's own identity before and after the listing. Listed by path, a project swapped for one
    after its check is refused before anything is listed through it, and counts as skipped (#1008)."""
    from src.daymap import transcripts
    from src.environments import is_link
    _symlinks_or_skip(tmp_path)
    monkeypatch.setattr(transcripts, "_LIST_BY_HANDLE", False)
    outside = tmp_path / "outside"
    write(outside, "p", sid(76), rows(sid(76)))
    config = tmp_path / "config"
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    _lstat_as_on_windows(monkeypatch)
    real_scandir, listed = os.scandir, []

    def scandir(path):
        listed.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    check = _swap_when_asked(is_link, project, outside / "projects" / "p", about=project)
    reader = Reader(UTC, [config], KEY, link_check=check)
    assert (reader._children(project), reader.skipped, listed) == ([], 1, [])


@pytest.mark.parametrize("kind", ["a symbolic link", "a junction"])
@pytest.mark.parametrize("swapped", ["projects", "the configuration directory"])
def test_a_project_below_a_directory_swapped_for_a_link_is_not_listed_by_path(tmp_path, monkeypatch, swapped, kind):
    """Listed by path, each directory from the configuration directory down to the project is read before
    and after the listing, as the listing through a descriptor opens each one: a project below ``projects``
    or a configuration directory swapped for a link or a junction after the project's check is refused
    before anything is listed through it, and counts as skipped (#1008)."""
    from src.daymap import transcripts
    from src.environments import is_link
    _symlinks_or_skip(tmp_path)
    monkeypatch.setattr(transcripts, "_LIST_BY_HANDLE", False)
    outside = tmp_path / "outside"
    write(outside, "p", sid(77), rows(sid(77)))
    config = tmp_path / "config"
    project = config / "projects" / "p"
    project.mkdir(parents=True)
    if kind == "a junction":
        _lstat_as_on_windows(monkeypatch)
    real_scandir, listed = os.scandir, []

    def scandir(path):
        listed.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr("src.daymap.transcripts.os.scandir", scandir)
    target, destination = (config / "projects", outside / "projects") if swapped == "projects" else (config, outside)
    check = _swap_when_asked(is_link, target, destination, about=project)
    reader = Reader(UTC, [config], KEY, link_check=check)
    assert (reader._children(project), reader.skipped, listed) == ([], 1, [])


def test_a_subagent_file_read_through_a_directory_swapped_after_listing_is_refused(tmp_path):
    from src.environments import is_link
    _symlinks_or_skip(tmp_path)
    write(tmp_path, "p", SID, ROWS)
    nested = tmp_path / "projects" / "p" / SID / "subagents"
    nested.mkdir(parents=True)
    listed = nested / "agent-a1.jsonl"
    listed.write_text(json.dumps(_assistant(SID, sid(801), "2026-12-08T09:30:00Z", "m-sub", 100)) + "\n")
    outside = tmp_path / "outside-subagents"
    outside.mkdir()
    (outside / listed.name).write_text(
        json.dumps(_assistant(SID, sid(802), "2026-12-08T09:30:00Z", "m-out", 999)) + "\n")
    dated(listed)
    dated(outside / listed.name)
    check = _swap_when_asked(is_link, nested, outside, about=listed)
    result = Reader(UTC, [tmp_path], KEY, link_check=check).read(DAY)
    # 120 are the session's own; neither the listed file's 100 nor the outside file's 999 count.
    assert (result.threads[0]["out_tokens"], result.skipped_files) == (120, 1)


@pytest.mark.parametrize("url, identity", [
    ("https://Host.example:8443/Owner/Name.git", "host.example:8443/owner/name"),
    ("ssh://git@host.example:2222/owner/name.git", "host.example:2222/owner/name"),
    ("https://user@host.example:08443/owner/name", "host.example:8443/owner/name"),
    ("git@host.example:owner/name.git", "host.example/owner/name"),
    ("https://host.example/owner/name", "host.example/owner/name"),
])
def test_a_remote_keeps_its_explicit_port(url, identity):
    from src.daymap.transcripts import origin_identity
    assert origin_identity(url) == identity


def test_git_origin_keeps_the_port_of_the_folders_remote(tmp_path, monkeypatch):
    from src.daymap.transcripts import _git_origin
    _git_repository(monkeypatch, tmp_path, "https://host.example:8443/Owner/Name.git")
    assert _git_origin(str(tmp_path)) == "host.example:8443/owner/name"


def test_a_repository_on_another_port_is_not_the_open_one(tmp_path):
    from src.daymap.transcripts import origin_identity
    s, t = sid(90), "2026-12-08T10:00:00Z"

    def link(number, url):
        return {"type": "pr-link", "sessionId": s, "timestamp": t, "prNumber": number,
                "prRepository": "owner/name", "prUrl": url}
    write(tmp_path, "p", s, [_user(s, sid(901), t, turnOrigin="human", cwd="/work/ported"),
                             link(3, "https://host.example:8443/owner/name/pull/3"),
                             link(4, "https://host.example:99999/owner/name/pull/4"),
                             link(5, "https://host.example/owner/name/pull/5")])
    listed = Settings(timezone="UTC", open_repositories=("host.example/owner/name",))
    record = read(tmp_path, listed,
                  git=lambda folder: origin_identity("https://host.example:8443/owner/name.git")).threads[0]
    assert record["workspace"] == {"class": "private", "digest": digest("host.example:8443/owner/name")}
    # A port out of range names no repository, so that link is left out.
    assert record["prs"] == [
        {"class": "open", "repo": "host.example/owner/name", "number": 5},
        {"class": "private", "digest": digest("host.example:8443/owner/name"), "number": 3},
    ]
