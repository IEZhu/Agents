"""Claude desktop stopped-status watcher: interrupt detection, turn lifecycle, ordering and safe exits."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("status_interrupt", ROOT / "scripts/thread_status_interrupt.py")
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)

SESSION = "550e8400-e29b-41d4-a716-446655440000"
PROMPT = "1f68b279-5fc9-4e77-a6c7-9a8bb3b71971"
NEWER = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
DESKTOP = {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
           "CLAUDE_CODE_EXECPATH": "/Users/me/Library/Application Support/Claude/claude-code/2.1.299/"
                                   "claude.app/Contents/MacOS/claude"}
# What Claude Code 2.1.335 gives a hook: the entrypoint, but no CLAUDE_CODE_EXECPATH, which
# only its Bash tool's shell receives. The transcript's records then name the version.
HOOK_ENV = {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}
RELEASE = "2.1.335"


def interrupt(prompt=PROMPT, text="[Request interrupted by user]", **extra):
    record = {"parentUuid": "p", "isSidechain": False, "promptId": prompt, "type": "user",
              "message": {"role": "user", "content": [{"type": "text", "text": text}]}, **extra}
    return json.dumps(record) + "\n"


def typed(prompt=PROMPT, text="Wait a minute"):
    return json.dumps({"type": "user", "isSidechain": False, "promptId": prompt,
                       "message": {"role": "user", "content": text}}) + "\n"


def blocked_stop(prompt=PROMPT):
    """The meta user record Claude Code writes when another Stop hook blocks the stop."""
    return json.dumps({"type": "user", "isMeta": True, "isSidechain": False, "promptId": prompt,
                       "message": {"role": "user", "content": "Stop hook feedback:\n[check]: run the tests"}}) + "\n"


def tool_result(prompt=PROMPT):
    return json.dumps({"type": "user", "isSidechain": False, "promptId": prompt, "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}) + "\n"


def reply(text="Done."):
    return json.dumps({"type": "assistant", "message": {"role": "assistant",
                                                        "content": [{"type": "text", "text": text}]}}) + "\n"


def event(transcript, prompt=PROMPT, **extra):
    return {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "prompt_id": prompt,
            "transcript_path": str(transcript), **extra}


def stop(transcript, state, prompt=PROMPT):
    return watcher.done(event(transcript, prompt, hook_event_name="Stop", stop_hook_active=False),
                        state, environ=DESKTOP)


@pytest.fixture
def transcript(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text(typed())
    return path


def start(transcript, state, prompt=PROMPT, **options):
    """Run one watcher in a thread with fast timings; return its thread and result box."""
    result = {}
    options = {"environ": DESKTOP, "poll": 0.01, "settle": 0.05, "seconds": 5, "linger": 0.2, **options}
    thread = threading.Thread(target=lambda: result.setdefault(
        "code", watcher.watch(event(transcript, prompt), state, **options)))
    thread.start()
    return thread, result


def record(state):
    """The session record, read under its lock as every hook does."""
    try:
        with watcher._locked(state, SESSION, create=False) as value:
            return dict(value)
    except (OSError, watcher._Busy):
        return {}


def register(state, prompt, size=0):
    state.mkdir(exist_ok=True)
    with watcher._locked(state, SESSION) as value:
        value.update(prompt=prompt, size=size, woken=False)


def overwrite_record(state, data):
    """Replace the session record's bytes through a handle holding its lock.

    Every access takes the lock, and on Windows a write into a range another handle has locked
    fails, so a bare ``write_bytes`` would race the watcher's poll.
    """
    path = state / f"{SESSION}.json"
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "r+b") as stream:
        deadline = time.monotonic() + 5
        while True:
            try:
                watcher._lock(stream)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            stream.seek(0)
            stream.truncate()
            stream.write(data)
            stream.flush()
        finally:
            watcher._lock(stream, release=True)


def wait_started(state, prompt=PROMPT):
    for _ in range(500):
        if record(state).get("prompt") == prompt:
            return
        time.sleep(0.01)
    raise AssertionError("watcher did not start")


def append(path, text):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(text)


@pytest.mark.parametrize("environ,expected", [
    (DESKTOP, True),
    ({**DESKTOP, "CLAUDE_CODE_EXECPATH": r"C:\Users\me\AppData\Roaming\Claude\claude-code\2.1.300\claude.exe"}, True),
    ({**DESKTOP, "CLAUDE_CODE_EXECPATH": "/x/claude-code/2.1.287/claude"}, True),
    ({**DESKTOP, "CLAUDE_CODE_EXECPATH": "/x/claude-code/2.1.286/claude"}, False),
    ({**DESKTOP, "CLAUDE_CODE_EXECPATH": "/usr/local/bin/claude"}, False),
    ({"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, False),
    ({**DESKTOP, "CLAUDE_CODE_ENTRYPOINT": "cli"}, False),
])
def test_only_supported_desktop_clients_are_watched(environ, expected):
    assert watcher.supported(environ) is expected


@pytest.mark.parametrize("environ,release,expected", [
    (HOOK_ENV, RELEASE, True),
    (HOOK_ENV, "2.1.287", True),
    (HOOK_ENV, "3.0.0-beta.1", True),
    (HOOK_ENV, "2.1.335+build.7", True),
    (HOOK_ENV, "2.1.288-rc.1", True),
    # A prerelease sorts below its release, so one of the minimum is older than it.
    (HOOK_ENV, "2.1.287-rc.1", False),
    (HOOK_ENV, "2.1.287+build.7", True),
    (HOOK_ENV, "2.1.286", False),
    (HOOK_ENV, "2.1", False),
    (HOOK_ENV, "2.1.287foo", False),
    (HOOK_ENV, "2.1.335 ", False),
    (HOOK_ENV, "2.1.335-", False),
    (HOOK_ENV, "2.1.335-.", False),
    (HOOK_ENV, "2.1.335-foo..bar", False),
    (HOOK_ENV, "2.1.335+build..7", False),
    (HOOK_ENV, "02.1.335", False),
    # semver.org: a numeric prerelease identifier takes no leading zero; a build identifier may.
    (HOOK_ENV, "2.1.335-01", False),
    (HOOK_ENV, "2.1.335-rc.0a", True),
    (HOOK_ENV, "2.1.335+build.007", True),
    (HOOK_ENV, "", False),
    (HOOK_ENV, None, False),
    (HOOK_ENV, 2, False),
    ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, RELEASE, False),
    # The bundled CLI path, when a client passes it, names the version first.
    (DESKTOP, "2.1.200", True),
    ({**DESKTOP, "CLAUDE_CODE_EXECPATH": "/x/claude-code/2.1.200/claude"}, RELEASE, False),
], ids=["hook", "minimum", "prerelease", "build", "prerelease-above-minimum", "prerelease-of-minimum",
        "build-of-minimum", "older", "short", "malformed-suffix", "trailing-space",
        "empty-prerelease", "dot-prerelease", "empty-identifier", "empty-build-identifier", "leading-zero",
        "leading-zero-prerelease", "alphanumeric-prerelease", "leading-zero-build",
        "empty", "none", "not-a-string", "terminal", "path-first", "older-path"])
def test_a_hook_without_the_cli_path_reads_the_version_from_the_transcript(environ, release, expected):
    assert watcher.supported(environ, release) is expected


EARLIER = "3b241101-e2bb-4255-8caf-4136c566a962"


@pytest.mark.parametrize("earlier,own,wakes", [
    # Another prompt's supported version does not clear this prompt's unversioned interrupt,
    (RELEASE, None, False),
    # and another prompt's older version does not retire this prompt's watcher.
    ("2.1.286", RELEASE, True),
], ids=["earlier-supported", "earlier-older"])
def test_only_the_watched_prompts_own_records_name_its_version(tmp_path, capsys, earlier, own, wakes):
    # An earlier prompt that another Claude Code wrote, then this prompt's record with no version.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(versioned(typed(EARLIER), earlier) + reply() + typed())
    state = tmp_path / "state"
    thread, result = start(transcript, state, environ=HOOK_ENV)
    wait_started(state)
    append(transcript, interrupt() if own is None else versioned(interrupt(), own))
    thread.join(5)
    assert not thread.is_alive() and result["code"] == (watcher.WAKE if wakes else 0)
    assert ("🛑" in capsys.readouterr().err) is wakes


def entry(**fields):
    return json.dumps(fields) + "\n"


def versioned(line, release=RELEASE):
    """The record as Claude Code writes it, with the version that wrote it."""
    return json.dumps({**json.loads(line), "version": release}) + "\n"


def compact(text):
    """The same record as Claude Code writes it, without spaces after separators."""
    return json.dumps(json.loads(text), separators=(",", ":")) + "\n"


MARKER = "[Request interrupted by user]"


@pytest.mark.parametrize("text,expected", [
    (interrupt(), "interrupt"),
    (compact(interrupt()), "interrupt"),
    (interrupt(text="[Request interrupted by user for tool use]"), "interrupt"),
    # This prompt's other user records: a typed prompt is a string, a tool result is no interrupt.
    (typed(text=MARKER), "own"),
    (entry(type="user", promptId=PROMPT, message={"content": [{"type": "tool_result", "content": MARKER}]}), "own"),
    (entry(type="user", promptId=PROMPT, message={"content": [
        {"type": "text", "text": MARKER}, {"type": "text", "text": "more"}]}), "own"),
    (entry(type="user", promptId=PROMPT, message=["not", "an", "object"]), "own"),
    # Another prompt's main-thread user record after ours: a newer prompt.
    (interrupt(prompt="another-prompt"), "newer"),
    (compact(typed("another-prompt")), "newer"),
    # Neither this prompt's record nor a newer prompt's.
    (interrupt(isSidechain=True), "ignored"),
    (interrupt(prompt="another-prompt", isSidechain=True), "ignored"),
    (entry(type="assistant", promptId=PROMPT, message={"content": [{"type": "text", "text": MARKER}]}), "ignored"),
    (entry(type="assistant", promptId="another-prompt", message={"content": "text"}), "ignored"),
    (entry(type="user", promptId=None, message={"content": "text"}), "ignored"),
    (entry(type="user", message={"content": [{"type": "text", "text": MARKER}]}), "ignored"),
    ("not json\n", "ignored"),
], ids=["interrupt", "compact-interrupt", "tool-use-interrupt", "typed-marker", "tool-result", "two-blocks",
        "non-object-message", "other-interrupt", "other-compact", "sidechain", "other-sidechain",
        "assistant", "other-assistant", "null-prompt", "no-prompt", "not-json"])
def test_the_follower_matches_only_claude_codes_interrupt_record_for_its_prompt(tmp_path, text, expected):
    # Production detection runs through _Follower: this prompt's typed record, then the line.
    transcript = tmp_path / "session.jsonl"
    first = typed().encode()
    transcript.write_bytes(first + text.encode())
    follower = watcher._Follower(transcript, PROMPT)
    assert follower.read()
    end = len(first) + len(text.encode())
    assert follower.interrupt == (end if expected == "interrupt" else None)
    assert follower.own_end == (end if expected in ("interrupt", "own") else len(first))
    assert follower.activity == (len(first) if expected == "own" else 0)
    assert follower.newer is (expected == "newer")


def test_interrupt_wakes_claude_once_with_the_stopped_title_reminder(transcript, tmp_path, capsys):
    state = tmp_path / "state"
    thread, result = start(transcript, state)
    wait_started(state)
    # Written in two parts, as an appending process may flush a partial line first.
    line = interrupt()
    append(transcript, line[:20])
    time.sleep(0.05)
    append(transcript, line[20:])
    thread.join(5)
    assert result["code"] == watcher.WAKE == 2
    reminder = capsys.readouterr().err
    assert reminder.count("set_session_title") == 1 and "🛑" in reminder and "no text at all" in reminder
    assert reminder.index("get_session") < reminder.index("set_session_title")
    assert record(state)["woken"] is True  # the claim is persisted before the wake


def test_the_hook_environment_wakes_on_a_transcript_that_names_a_supported_version(tmp_path, capsys):
    # Claude Code 2.1.335 gives hooks no CLAUDE_CODE_EXECPATH: before this, every watcher
    # and every Stop record exited at once, and no stop ever reached the title.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(versioned(typed()))
    state = tmp_path / "state"
    assert watcher.done(event(transcript, hook_event_name="Stop"), state, environ=HOOK_ENV) == 0
    assert record(state)["stops"] == {PROMPT: transcript.stat().st_size}
    append(transcript, versioned(tool_result()))
    thread, result = start(transcript, state, environ=HOOK_ENV, linger=5)
    wait_started(state)
    append(transcript, versioned(interrupt()))
    thread.join(5)
    assert result["code"] == watcher.WAKE
    assert "🛑" in capsys.readouterr().err and record(state)["woken"] is True


@pytest.mark.parametrize("release,wakes", [(RELEASE, True), ("2.1.286", False), (None, False)],
                         ids=["supported", "older", "unnamed"])
def test_a_first_turn_wakes_only_when_a_followed_record_names_a_supported_version(tmp_path, capsys,
                                                                                   release, wakes):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed())  # the first turn's watcher cannot tell the version yet
    state = tmp_path / "state"
    thread, result = start(transcript, state, environ=HOOK_ENV)
    wait_started(state)
    append(transcript, interrupt() if release is None else versioned(interrupt(), release))
    thread.join(5)
    assert not thread.is_alive() and result["code"] == (watcher.WAKE if wakes else 0)
    assert ("🛑" in capsys.readouterr().err) is wakes
    assert bool(record(state).get("woken")) is wakes


def test_a_first_turn_watcher_retires_once_a_record_names_an_older_version(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed())
    state = tmp_path / "state"
    thread, result = start(transcript, state, environ=HOOK_ENV, seconds=30)
    wait_started(state)
    append(transcript, versioned(tool_result(), "2.1.286"))  # no interrupt: nothing left to wait for
    thread.join(3)
    assert not thread.is_alive() and result["code"] == 0


@pytest.mark.parametrize("release", ["", "garbage"])
def test_an_unusable_followed_version_never_falls_back_to_an_earlier_one(tmp_path, capsys, release):
    # The earlier record names a supported version, but the interrupt's own record names an
    # unusable one: that newest version decides, so the watcher exits without waking.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(versioned(typed()))
    state = tmp_path / "state"
    thread, result = start(transcript, state, environ=HOOK_ENV)
    wait_started(state)
    append(transcript, versioned(interrupt(), release))
    thread.join(5)
    assert not thread.is_alive() and result["code"] == 0 and capsys.readouterr().err == ""
    assert not record(state).get("woken")


def test_a_prompt_whose_records_name_an_older_version_never_wakes(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(versioned(typed(), "2.1.286") + versioned(interrupt(), "2.1.286"))
    state = tmp_path / "state"
    assert watcher.watch(event(transcript), state, environ=HOOK_ENV, poll=0.01, settle=0.01, seconds=1) == 0
    assert capsys.readouterr().err == "" and not record(state).get("woken")
    # The Stop record wakes nothing, so it does not depend on the transcript's version.
    assert watcher.done(event(transcript, hook_event_name="Stop"), state, environ=HOOK_ENV) == 0
    assert record(state)["stops"] == {PROMPT: transcript.stat().st_size}


def test_a_first_turn_stop_before_any_version_retires_the_watcher_after_the_linger(tmp_path, capsys):
    # The Stop is recorded although no record names a version yet, so the watcher retires
    # after the linger window instead of running until its six-hour deadline.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed())
    state = tmp_path / "state"
    thread, result = start(transcript, state, environ=HOOK_ENV, seconds=30)
    wait_started(state)
    append(transcript, reply())
    assert watcher.done(event(transcript, hook_event_name="Stop"), state, environ=HOOK_ENV) == 0
    assert record(state)["stops"] == {PROMPT: transcript.stat().st_size}
    thread.join(3)
    assert not thread.is_alive() and result["code"] == 0 and capsys.readouterr().err == ""


@pytest.mark.parametrize("final", ["longer-than-the-lookback", "older-version"])
def test_a_normal_stop_keeps_claude_asleep_whatever_the_final_record_says(tmp_path, capsys, final):
    # The interrupt names a supported version, but the final assistant record, which the
    # watcher does not follow, is longer than LOOKBACK_BYTES or names an older version.
    # The Stop must still be recorded.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(versioned(typed()))
    state = tmp_path / "state"
    stopped = []
    last = (versioned(reply("x" * watcher.LOOKBACK_BYTES)) if final == "longer-than-the-lookback"
            else versioned(reply(), "2.1.286"))

    def sleep(seconds):
        if seconds == 0.05 and not stopped:  # the settle window: this prompt then ends normally
            append(transcript, last)
            stopped.append(watcher.done(event(transcript, hook_event_name="Stop"), state, environ=HOOK_ENV))
        time.sleep(min(seconds, 0.01))

    thread, result = start(transcript, state, environ=HOOK_ENV, sleep=sleep)
    wait_started(state)
    append(transcript, versioned(interrupt()))
    thread.join(5)
    assert stopped == [0] and record(state)["stops"] == {PROMPT: transcript.stat().st_size}
    assert result["code"] == 0 and capsys.readouterr().err == "" and not record(state)["woken"]


def test_reminder_lets_a_user_message_in_the_woken_turn_be_handled_normally():
    text = watcher.REMINDER
    # The title body is kept, so the current title is read before the one rename.
    assert text.count("get_session") == 1 and text.count("set_session_title") == 1 and "🛑" in text
    assert text.index("get_session") < text.index("set_session_title")
    assert "replacing only a recognized status emoji" in text
    assert "handle that message normally after the title call" in text
    # Without a user message the turn still ends silently.
    assert "Otherwise end the turn after the title call with no text at all" in text
    # The one wake is spent: an unreadable title leaves the title alone, never a guessed body.
    assert "If the title cannot be read, make no rename rather than guess it" in text
    assert text.index("cannot be read") < text.index("If this turn also carries a user message")
    lowered = text.lower()
    assert not any(phrase in lowered for phrase in ("do not resume", "not resume", "do not continue", "or continue"))


def test_a_normal_stop_retires_the_watcher_after_the_linger_window(transcript, tmp_path, capsys):
    state = tmp_path / "state"
    thread, result = start(transcript, state, linger=1.0)
    wait_started(state)
    append(transcript, reply())
    assert stop(transcript, state) == 0
    time.sleep(0.1)
    assert thread.is_alive()  # another Stop hook might still continue the turn
    thread.join(5)
    assert result["code"] == 0 and capsys.readouterr().err == ""
    assert record(state)["stops"] == {PROMPT: transcript.stat().st_size}


@pytest.mark.parametrize("order", ["feedback-after-stop-record", "feedback-before-stop-record"])
def test_a_stop_another_hook_blocks_keeps_the_watcher_for_a_later_interrupt(transcript, tmp_path, capsys, order):
    state = tmp_path / "state"
    thread, result = start(transcript, state, linger=0.5)
    wait_started(state)
    append(transcript, reply())
    if order == "feedback-after-stop-record":
        assert stop(transcript, state) == 0
        append(transcript, blocked_stop())
    else:
        # A fast foreign hook's feedback can land before this Stop handler reads the size;
        # the continued turn's next tool result then shows the turn going on.
        append(transcript, blocked_stop())
        assert stop(transcript, state) == 0
        append(transcript, tool_result())
    time.sleep(1.0)  # well past the linger window
    assert thread.is_alive()
    append(transcript, interrupt())
    thread.join(5)
    assert result["code"] == 2
    assert capsys.readouterr().err.count("set_session_title") == 1
    # The woken turn inherits the prompt; its own Stop changes nothing and wakes nothing.
    assert stop(transcript, state) == 0
    assert record(state)["woken"] is True and record(state)["prompt"] == PROMPT


def test_a_normal_end_after_the_interrupt_keeps_claude_asleep(transcript, tmp_path, capsys):
    state = tmp_path / "state"

    def sleep(seconds):
        if seconds == 0.05:  # the settle window: this prompt then ends normally
            stop(transcript, state)
        time.sleep(min(seconds, 0.01))

    thread, result = start(transcript, state, sleep=sleep)
    wait_started(state)
    append(transcript, interrupt())
    thread.join(5)
    assert result["code"] == 0 and capsys.readouterr().err == ""


def test_a_newer_prompt_supersedes_and_only_its_own_interrupt_counts(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed("old-prompt"))
    state = tmp_path / "state"
    old, old_result = start(transcript, state, "old-prompt")
    wait_started(state, "old-prompt")
    new, new_result = start(transcript, state)
    old.join(5)
    assert old_result["code"] == 0
    append(transcript, interrupt(prompt="old-prompt"))
    time.sleep(0.1)
    assert new.is_alive()
    append(transcript, typed() + interrupt())
    new.join(5)
    assert new_result["code"] == 2
    assert record(state)["history"] == ["old-prompt"]


def test_a_prompt_typed_right_after_stop_keeps_claude_asleep(transcript, tmp_path):
    state = tmp_path / "state"
    calls = []

    def sleep(seconds):
        calls.append(seconds)
        if seconds == 0.05:  # the settle window after the interrupt record
            register(state, "typed-next", transcript.stat().st_size)
        time.sleep(min(seconds, 0.01))

    thread, result = start(transcript, state, sleep=sleep)
    wait_started(state)
    append(transcript, interrupt())
    thread.join(5)
    assert result["code"] == 0 and 0.05 in calls


def test_a_newer_prompts_record_keeps_claude_asleep_before_its_watcher_starts(transcript, tmp_path, capsys):
    state = tmp_path / "state"

    def sleep(seconds):
        if seconds == 0.05:  # the newer prompt is recorded; its own watcher is still starting
            append(transcript, typed(NEWER, "Actually, do this instead"))
        time.sleep(min(seconds, 0.01))

    thread, result = start(transcript, state, sleep=sleep)
    wait_started(state)
    append(transcript, interrupt())
    thread.join(5)
    assert result["code"] == 0 and capsys.readouterr().err == ""
    assert record(state)["prompt"] == PROMPT and not record(state).get("woken")


@pytest.mark.parametrize("earlier", [False, True])
def test_an_immediate_stop_before_the_watcher_starts_is_still_seen(transcript, tmp_path, earlier):
    state = tmp_path / "state"
    if earlier:
        register(state, "earlier-prompt", 0)  # registered before this prompt was typed
    append(transcript, interrupt())
    thread, result = start(transcript, state)
    thread.join(5)
    assert result["code"] == 2
    assert record(state)["history"] == (["earlier-prompt"] if earlier else [])


@pytest.mark.parametrize("newer_known_from", ["registration", "transcript"])
def test_a_late_watcher_neither_replaces_a_newer_prompt_nor_wakes(tmp_path, capsys, newer_known_from):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + interrupt())  # this prompt was stopped before its watcher ran
    state = tmp_path / "state"
    newer = None
    if newer_known_from == "registration":
        # The newer prompt's watcher registered first; its own record is not written yet.
        newer, newer_result = start(transcript, state, NEWER)
        wait_started(state, NEWER)
    else:
        append(transcript, typed(NEWER))
    code = watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, settle=0.01, seconds=2)
    assert code == 0 and capsys.readouterr().err == ""
    current = record(state)
    assert current.get("prompt") == (NEWER if newer else None)
    assert PROMPT in current["history"] and not current.get("woken")
    # Neither a retry of the late watcher nor its prompt's Stop changes the newer prompt's state.
    assert watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, seconds=1) == 0
    assert stop(transcript, state) == 0
    assert PROMPT not in record(state).get("stops", {})
    if newer:
        assert newer.is_alive()
        append(transcript, typed(NEWER) + interrupt(NEWER))
        newer.join(5)
        assert newer_result["code"] == 2


def assert_only_the_newer_prompt_wakes(transcript, state, capsys, newer, newer_result):
    """This prompt's late watcher is over: the newer one is still current, and its own stop wakes Claude."""
    assert capsys.readouterr().err == ""
    current = record(state)
    assert current["prompt"] == NEWER and current["history"] == [PROMPT] and not current["woken"]
    assert newer.is_alive()
    append(transcript, typed(NEWER) + interrupt(NEWER))
    newer.join(30)
    assert newer_result["code"] == 2


@pytest.mark.parametrize("stopped", [
    interrupt(), tool_result() + interrupt(text="[Request interrupted by user for tool use]"),
], ids=["in-a-reply", "in-a-tool-call"])
@pytest.mark.parametrize("before,after", [(0, 0), (40_000, 40_000), (watcher.LOOKBACK_BYTES, 0)],
                         ids=["in-the-last-window", "in-the-window-before-the-registration", "in-neither-window"])
def test_a_late_watcher_whose_interrupt_record_follows_the_newer_registration_does_not_wake(
        tmp_path, capsys, before, after, stopped):
    # The newer prompt registers between this prompt's first record and its last ones.
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + reply("x" * before))
    state = tmp_path / "state"
    newer, newer_result = start(transcript, state, NEWER, seconds=30)
    wait_started(state, NEWER)
    append(transcript, reply("y" * after) + stopped)
    assert watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, settle=0.01, seconds=2) == 0
    assert_only_the_newer_prompt_wakes(transcript, state, capsys, newer, newer_result)


def test_a_late_watcher_that_waits_does_not_take_its_interrupt_record_for_its_first(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    newer, newer_result = start(transcript, state, NEWER, seconds=30)
    wait_started(state, NEWER)
    late, late_result = start(transcript, state, seconds=30)  # neither window shows this prompt
    time.sleep(0.1)
    assert late.is_alive()
    append(transcript, interrupt())
    late.join(30)
    assert late_result["code"] == 0
    assert_only_the_newer_prompt_wakes(transcript, state, capsys, newer, newer_result)


@pytest.mark.parametrize("fields", [
    lambda message: {"type": "user", "promptId": PROMPT, "message": message},
    lambda message: {"type": "user", "message": message, "promptId": PROMPT},
], ids=["id-first", "id-last"])
def test_a_late_watcher_does_not_take_an_oversized_tool_result_for_its_first_record(tmp_path, monkeypatch, capsys, fields):
    monkeypatch.setattr(watcher, "MAX_READ_BYTES", 30_000)
    monkeypatch.setattr(watcher, "MAX_PARTIAL_BYTES", 20_000)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    newer, newer_result = start(transcript, state, NEWER, seconds=30)
    wait_started(state, NEWER)
    append(transcript, entry(**fields({"content": [{"type": "tool_result", "content": "y" * 100_000}]})) + interrupt())
    assert watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, settle=0.01, seconds=2) == 0
    assert_only_the_newer_prompt_wakes(transcript, state, capsys, newer, newer_result)


def follow_in_parts(monkeypatch, tmp_path, *lines, offset=0):
    """A follower that read these records in small parts, each too large to keep."""
    monkeypatch.setattr(watcher, "MAX_READ_BYTES", 3_001)
    monkeypatch.setattr(watcher, "MAX_PARTIAL_BYTES", 2_000)
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes("".join(lines).encode())  # as the client writes it: no line ending of Windows
    follower = watcher._Follower(transcript, PROMPT, offset)
    while follower.read():
        pass
    return follower


@pytest.mark.parametrize("message, opens", [
    ({"content": [{"type": "text", "text": "tool_result"}, {"type": "image", "data": "y" * 50_000}]}, True),
    ({"content": [{"type": "text", "text": '{"type":"tool_result", "type": "tool_result"}' + "y" * 50_000}]}, True),
    ({"content": [{"type": "tool_result", "content": "y" * 50_000}]}, False),
    ({"content": [{"type": "text", "text": "y" * 50_000}, {"type": "tool_result", "content": "done"}]}, False),
], ids=["its-name-as-a-text", "its-json-as-a-text", "first", "behind-the-first-part"])
@pytest.mark.parametrize("id_first", [True, False], ids=["id-first", "id-last"])
def test_a_huge_record_is_judged_by_all_its_parts_and_not_by_words_in_a_text(monkeypatch, tmp_path, message, opens, id_first):
    fields = {"type": "user", "isSidechain": False, "promptId": PROMPT, "message": message}
    line = entry(**(fields if id_first else dict(reversed(fields.items()))))
    follower = follow_in_parts(monkeypatch, tmp_path, typed("earlier-prompt"), line, reply("done"))
    assert follower.opened is opens and follower.first_end == len(typed("earlier-prompt") + line)


def test_a_mark_on_the_edge_between_two_parts_is_seen(monkeypatch, tmp_path):
    def line(padding):
        return entry(type="user", promptId=PROMPT, text="y" * padding, message={"content": [
            {"type": "tool_result", "content": "y" * 9_000}]})

    mark = '"type": "tool_result"'
    for before in range(1, len(mark)):  # so many of its letters end the first part
        divided = line(3_001 - before - line(0).index(mark))
        assert divided[3_001 - before:].startswith(mark)
        assert follow_in_parts(monkeypatch, tmp_path, divided).opened is False, before


def test_a_huge_record_counts_as_a_short_one_does(monkeypatch, tmp_path):
    huge = {"content": [{"type": "image", "data": "y" * 50_000}]}
    own, newer = entry(type="user", promptId=PROMPT, message=huge), entry(type="user", promptId=NEWER, message=huge)
    result = entry(type="user", promptId=PROMPT, message={"content": [{"type": "tool_result", "content": "y" * 50_000}]})
    follower = follow_in_parts(monkeypatch, tmp_path, own, typed(NEWER))
    assert follower.newer and follower.own_end == len(own) and follower.activity == 0
    follower = follow_in_parts(monkeypatch, tmp_path, typed(), interrupt(), result)
    assert follower.activity == len(typed() + interrupt()) and follower.own_end == follower.offset and not follower.newer
    assert follow_in_parts(monkeypatch, tmp_path, typed(), newer).after == {NEWER}
    assert not follow_in_parts(monkeypatch, tmp_path, newer, typed()).newer  # it came before, so it is no newer one


@pytest.mark.parametrize("line", [
    entry(type="user", isSidechain=True, promptId=PROMPT, message={"content": "y" * 50_000}),
    entry(type="user", isSidechain=False, promptId="another", message={"content": f'"promptId": "{PROMPT}"' + "y" * 50_000}),
    entry(type="assistant", promptId=PROMPT, message={"content": "y" * 50_000}),
], ids=["a-subagents", "the-id-in-a-text", "an-answer"])
def test_a_huge_record_of_somebody_else_is_not_the_prompts_first(monkeypatch, tmp_path, line):
    assert follow_in_parts(monkeypatch, tmp_path, line).first_end is None


def test_the_rest_of_a_huge_record_that_began_before_the_window_says_nothing(monkeypatch, tmp_path):
    line = entry(type="user", message={"content": "y" * 50_000}, promptId=PROMPT)
    follower = follow_in_parts(monkeypatch, tmp_path, line, typed(), offset=20_000)
    assert follower.opened is True and follower.first_end == len(line + typed())


@pytest.mark.parametrize("buffered", [True, False], ids=["buffered", "too-large-to-buffer"])
@pytest.mark.parametrize("before_the_watcher", ["record-and-stop", "record", "nothing"])
def test_a_new_prompt_longer_than_the_lookback_registers_by_its_first_record(tmp_path, monkeypatch, capsys,
                                                                            before_the_watcher, buffered):
    # The last window begins inside the prompt's own record, so it shows at most the interrupt.
    if not buffered:
        monkeypatch.setattr(watcher, "MAX_READ_BYTES", 30_000)
        monkeypatch.setattr(watcher, "MAX_PARTIAL_BYTES", 20_000)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed("earlier-prompt") + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    register(state, "earlier-prompt", transcript.stat().st_size)
    own = typed(text="y" * 100_000)
    append(transcript, {"record-and-stop": own + interrupt(), "record": own, "nothing": ""}[before_the_watcher])
    thread, result = start(transcript, state, seconds=30)
    if before_the_watcher == "nothing":
        time.sleep(0.2)
        assert record(state)["prompt"] == "earlier-prompt" and thread.is_alive()  # it waits for the record
        append(transcript, own)
    wait_started(state)
    assert record(state)["history"] == ["earlier-prompt"]
    if before_the_watcher != "record-and-stop":
        append(transcript, interrupt())
    thread.join(30)
    assert result["code"] == 2 and capsys.readouterr().err.count("set_session_title") == 1


def test_a_late_watcher_whose_records_precede_the_lookback_does_not_replace_a_newer_prompt(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + interrupt())  # this prompt was stopped; its watcher is delayed
    state = tmp_path / "state"
    newer, newer_result = start(transcript, state, NEWER)
    wait_started(state, NEWER)
    # The newer turn writes more than the registration lookback before the late watcher starts.
    append(transcript, typed(NEWER) + reply("x" * watcher.LOOKBACK_BYTES))
    code = watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, settle=0.01, seconds=1)
    assert code == 0 and capsys.readouterr().err == ""
    current = record(state)
    assert current["prompt"] == NEWER and current["history"] == [PROMPT] and not current["woken"]
    assert newer.is_alive()
    append(transcript, interrupt(NEWER))
    newer.join(5)
    assert newer_result["code"] == 2


def filler(size):
    """An assistant record of exactly ``size`` bytes."""
    return reply("x" * (size - len(reply("")))).encode()


def before_the_edge(line, inside):
    """A transcript that ends ``LOOKBACK_BYTES`` after a window's first byte, which lies ``inside`` bytes
    before the record."""
    # What the edge leaves of a record that began a byte earlier still parses: only its start tells.
    line = (b" " if inside < 0 else b"") + line.encode()
    return filler(1000) + line + filler(watcher.LOOKBACK_BYTES - inside - len(line))


window_edge = pytest.mark.parametrize("inside,read", [(0, True), (1, True), (-1, False)],
                                      ids=["on-the-first-byte", "one-byte-inside", "one-byte-before"])


@window_edge
def test_the_last_window_reads_a_record_from_its_first_byte_on(tmp_path, capsys, inside, read):
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(before_the_edge(interrupt(), inside))
    assert transcript.stat().st_size - watcher.LOOKBACK_BYTES == 1000 - inside
    code = watcher.watch(event(transcript), tmp_path / "state", environ=DESKTOP, poll=0.01, settle=0.01,
                         seconds=5 if read else 0.2)
    assert code == (watcher.WAKE if read else 0)
    assert ("🛑" in capsys.readouterr().err) is read


@window_edge
def test_the_window_before_a_registration_reads_a_record_from_its_first_byte_on(tmp_path, inside, read):
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(before_the_edge(typed(), inside))
    state = tmp_path / "state"
    register(state, NEWER, transcript.stat().st_size)
    append(transcript, typed(NEWER) + reply("y" * watcher.LOOKBACK_BYTES))
    assert watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, seconds=1, appear=0.05) == 0
    # Only a record that was read shows that this prompt is the older one.
    assert record(state)["prompt"] == NEWER and record(state).get("history", []) == ([PROMPT] if read else [])


def test_a_newer_prompt_after_a_turn_longer_than_the_lookback_still_supersedes_it(transcript, tmp_path):
    state = tmp_path / "state"
    old, old_result = start(transcript, state)
    wait_started(state)
    append(transcript, reply("x" * watcher.LOOKBACK_BYTES))
    # The newer prompt's own record is not written yet when its watcher registers.
    new, new_result = start(transcript, state, NEWER)
    old.join(5)
    assert old_result["code"] == 0
    assert record(state)["prompt"] == NEWER and record(state)["history"] == [PROMPT]
    append(transcript, typed(NEWER) + interrupt(NEWER))
    new.join(5)
    assert new_result["code"] == 2


def test_a_late_watcher_whose_records_precede_both_windows_leaves_the_current_prompt_and_its_stop(
        tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    # This prompt was stopped before its watcher ran; another turn then wrote more than the
    # lookback before the newer prompt registered, and the newer turn more than it after.
    transcript.write_text(typed() + interrupt() + typed("middle-prompt") + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    newer, newer_result = start(transcript, state, NEWER, seconds=10, linger=5)
    wait_started(state, NEWER)
    append(transcript, typed(NEWER) + reply("y" * watcher.LOOKBACK_BYTES))
    assert stop(transcript, state, NEWER) == 0  # the newer turn's Stop is pending
    stopped = transcript.stat().st_size
    code = watcher.watch(event(transcript), state, environ=DESKTOP, poll=0.01, settle=0.01, seconds=2,
                         appear=0.2)
    assert code == 0 and capsys.readouterr().err == ""
    current = record(state)
    assert current["prompt"] == NEWER and current["stops"] == {NEWER: stopped}
    assert current["history"] == [] and not current["woken"]
    # The newer turn continues past its Stop, and an interrupt of it still wakes Claude.
    assert newer.is_alive()
    append(transcript, blocked_stop(NEWER) + interrupt(NEWER))
    newer.join(5)
    assert newer_result["code"] == 2


def test_a_new_prompt_the_windows_cannot_order_registers_once_its_first_record_follows(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed("earlier-prompt") + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    old, old_result = start(transcript, state)
    wait_started(state)
    append(transcript, typed() + reply("y" * watcher.LOOKBACK_BYTES))
    # The newer prompt's watcher starts before Claude Code writes its first record, which
    # neither lookback window can tell from a late watcher's: it waits for that record.
    new, new_result = start(transcript, state, NEWER)
    time.sleep(0.2)
    assert record(state)["prompt"] == PROMPT and old.is_alive() and new.is_alive()
    append(transcript, typed(NEWER))
    old.join(5)
    assert old_result["code"] == 0
    wait_started(state, NEWER)
    assert record(state)["history"] == [PROMPT]
    append(transcript, interrupt(NEWER))
    new.join(5)
    assert new_result["code"] == 2 and capsys.readouterr().err.count("set_session_title") == 1


def test_a_waiting_watcher_ignores_the_woken_turn_of_a_prompt_that_registered_meanwhile(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed("earlier-prompt") + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    register(state, "current-prompt", transcript.stat().st_size)
    append(transcript, typed("current-prompt") + reply("y" * watcher.LOOKBACK_BYTES))
    waiting, waiting_result = start(transcript, state, NEWER)
    time.sleep(0.2)
    assert record(state)["prompt"] == "current-prompt" and waiting.is_alive()
    # A delayed watcher registers the stopped prompt typed before this one and wakes Claude. The
    # woken turn keeps that prompt's ID, so its tool result follows this prompt's first record.
    append(transcript, typed() + interrupt())
    with watcher._locked(state, SESSION) as value:
        value.update(prompt=PROMPT, size=transcript.stat().st_size, woken=True, history=["current-prompt"])
    append(transcript, typed(NEWER, "Then do this") + tool_result())
    wait_started(state, NEWER)
    assert record(state)["history"] == ["current-prompt", PROMPT]
    append(transcript, interrupt(NEWER))
    waiting.join(5)
    assert waiting_result["code"] == 2 and capsys.readouterr().err.count("set_session_title") == 1


def test_a_waiting_watcher_reads_every_record_before_the_size_it_registers_at(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "MAX_READ_BYTES", 4096)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed("earlier-prompt") + reply("x" * watcher.LOOKBACK_BYTES))
    state = tmp_path / "state"
    register(state, "current-prompt", transcript.stat().st_size)
    append(transcript, typed("current-prompt") + reply("y" * watcher.LOOKBACK_BYTES))
    waiting, waiting_result = start(transcript, state)
    time.sleep(0.2)
    assert record(state)["prompt"] == "current-prompt" and waiting.is_alive()
    # This prompt's first record, a reply longer than several reads and a newer prompt's record
    # arrive together: the newer prompt's record lies before the size a registration would save.
    append(transcript, typed() + reply("z" * 10 * 4096) + typed(NEWER))
    waiting.join(5)
    assert waiting_result["code"] == 0
    current = record(state)
    assert current["prompt"] == "current-prompt" and current["history"] == [PROMPT]
    newer, newer_result = start(transcript, state, NEWER)
    wait_started(state, NEWER)
    append(transcript, interrupt(NEWER))
    newer.join(5)
    assert newer_result["code"] == 2


def test_a_superseded_prompts_record_after_ours_does_not_retire_the_current_watcher(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + interrupt())
    state = tmp_path / "state"
    register(state, PROMPT, transcript.stat().st_size)
    with watcher._locked(state, SESSION) as value:
        value["woken"] = True  # the stopped prompt woke Claude
    # A message sent right after stop fires its own prompt, then the woken turn, which keeps
    # the stopped prompt's ID, writes a record after the new prompt's.
    new, new_result = start(transcript, state, NEWER)
    wait_started(state, NEWER)
    append(transcript, typed(NEWER, "Then do this") + tool_result())
    time.sleep(0.2)
    assert new.is_alive()
    assert record(state)["history"] == [PROMPT]
    append(transcript, interrupt(NEWER))
    new.join(5)
    assert new_result["code"] == 2 and capsys.readouterr().err.count("set_session_title") == 1


def test_a_woken_prompts_record_before_the_next_prompts_registration_does_not_refuse_it(tmp_path, capsys):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(typed() + interrupt())
    state = tmp_path / "state"
    register(state, PROMPT, transcript.stat().st_size)
    with watcher._locked(state, SESSION) as value:
        value["woken"] = True  # the stopped prompt woke Claude
    # The message sent right after stop is carried into the woken turn, which keeps the stopped
    # prompt's ID: its record (the title call's tool result) lands before the message's watcher
    # has registered.
    append(transcript, typed(NEWER, "Then do this") + tool_result())
    new, new_result = start(transcript, state, NEWER)
    wait_started(state, NEWER)
    time.sleep(0.2)
    assert new.is_alive()
    current = record(state)
    assert current["history"] == [PROMPT] and not current["woken"]
    append(transcript, interrupt(NEWER))
    new.join(5)
    assert new_result["code"] == 2 and capsys.readouterr().err.count("set_session_title") == 1


def test_two_watchers_of_one_prompt_wake_once(transcript, tmp_path, capsys):
    state = tmp_path / "state"
    first, first_result = start(transcript, state)
    second, second_result = start(transcript, state)
    wait_started(state)
    time.sleep(0.1)
    assert first.is_alive() and second.is_alive()
    append(transcript, interrupt())
    first.join(5)
    second.join(5)
    assert sorted((first_result["code"], second_result["code"])) == [0, 2]
    assert capsys.readouterr().err.count("set_session_title") == 1


def test_stop_registration_and_wake_wait_for_the_session_lock(transcript, tmp_path, monkeypatch):
    state = tmp_path / "state"
    register(state, PROMPT, 0)
    monkeypatch.setattr(watcher, "LOCK_SECONDS", 0.05)
    with watcher._locked(state, SESSION):
        # Another handle of the same record: flock on POSIX, msvcrt.locking on Windows.
        assert stop(transcript, state) == 0
        assert watcher.watch(event(transcript, NEWER), state, environ=DESKTOP, poll=0.01, seconds=1) == 0
    assert record(state) == {"prompt": PROMPT, "size": 0, "woken": False}
    assert stop(transcript, state) == 0
    assert record(state)["stops"] == {PROMPT: transcript.stat().st_size}


def test_a_first_turn_transcript_created_after_the_watcher_starts_is_followed(tmp_path):
    transcript = tmp_path / "projects" / "session.jsonl"
    state = tmp_path / "state"
    thread, result = start(transcript, state, appear=5)
    wait_started(state)
    time.sleep(0.1)
    assert thread.is_alive()
    transcript.parent.mkdir()
    transcript.write_text(typed() + interrupt())
    thread.join(5)
    assert result["code"] == 2


def test_a_transcript_that_never_appears_ends_the_watcher_quietly(tmp_path):
    state = tmp_path / "state"
    began = time.monotonic()
    thread, result = start(tmp_path / "absent.jsonl", state, appear=0.1)
    thread.join(5)
    assert result["code"] == 0 and time.monotonic() - began < 3


def test_unrelated_turn_end_and_deadline_return_quietly(transcript, tmp_path):
    state = tmp_path / "state"
    thread, result = start(transcript, state, seconds=0.2)
    thread.join(5)
    assert result["code"] == 0


@pytest.mark.parametrize("change", ["terminal", "old-client", "subagent", "sidechain", "relative", "directory",
                                    "bad-session", "no-prompt"])
def test_unsupported_or_untrusted_events_never_wake(transcript, tmp_path, change):
    state = tmp_path / "state"
    environ = DESKTOP
    hook = event(transcript)
    if change == "terminal":
        environ = {**DESKTOP, "CLAUDE_CODE_ENTRYPOINT": "cli"}
    elif change == "old-client":
        environ = {**DESKTOP, "CLAUDE_CODE_EXECPATH": "/x/claude-code/2.1.200/claude"}
    elif change == "subagent":
        hook["agent_id"] = "child"
    elif change == "sidechain":
        hook["is_sidechain"] = True
    elif change == "relative":
        hook["transcript_path"] = "session.jsonl"
    elif change == "directory":
        hook["transcript_path"] = str(tmp_path)
    elif change == "bad-session":
        hook["session_id"] = "../other"
    else:
        del hook["prompt_id"]
    append(transcript, interrupt())
    assert watcher.watch(hook, state, environ=environ, poll=0.01, settle=0.01, seconds=1) == 0
    assert watcher.done({**hook, "hook_event_name": "Stop"}, state, environ=environ) == 0
    assert not state.exists()


def test_a_stop_before_the_sessions_first_watcher_is_kept_until_the_linger_retires_it(transcript, tmp_path,
                                                                                         capsys):
    state = tmp_path / "state"
    assert watcher.done(event(transcript, hook_event_name="Stop"), state, environ={}) == 0
    assert not state.exists()  # an unsupported client creates nothing
    append(transcript, reply())
    # A short first turn ends before its watcher has started.
    assert stop(transcript, state) == 0
    assert record(state) == {"stops": {PROMPT: transcript.stat().st_size}}
    if os.name != "nt":
        assert state.stat().st_mode & 0o777 == 0o700
        assert (state / f"{SESSION}.json").stat().st_mode & 0o777 == 0o600
    thread, result = start(transcript, state, linger=0.2)
    thread.join(3)
    assert not thread.is_alive() and result["code"] == 0 and capsys.readouterr().err == ""
    assert record(state)["prompt"] == PROMPT and not record(state)["woken"]


@pytest.mark.parametrize("corrupt", [b"\x00\xff{not json", b"[]"], ids=["garbage", "array"])
def test_a_corrupt_session_record_ends_the_watcher_quietly_and_a_stop_rewrites_it(transcript, tmp_path, capsys,
                                                                                    corrupt):
    state = tmp_path / "state"
    thread, result = start(transcript, state)
    wait_started(state)
    path = state / f"{SESSION}.json"
    overwrite_record(state, corrupt)
    append(transcript, interrupt())
    thread.join(5)
    assert result["code"] == 0 and capsys.readouterr().err == ""
    assert path.read_bytes() == corrupt  # the watcher only read it
    assert stop(transcript, state) == 0
    assert json.loads(path.read_bytes()) == {"stops": {PROMPT: transcript.stat().st_size}}


def test_history_and_stops_keep_only_the_newest_entries(tmp_path):
    transcript = tmp_path / "session.jsonl"
    late = [f"late-{index}" for index in range(40)]
    transcript.write_text("".join(typed(prompt) for prompt in late))
    state = tmp_path / "state"
    register(state, NEWER, transcript.stat().st_size)
    for prompt in late:  # each watcher started after the newer prompt registered
        assert watcher.watch(event(transcript, prompt), state, environ=DESKTOP, poll=0.01, seconds=1) == 0
    assert watcher.HISTORY == 32 and record(state)["history"] == late[-32:]
    assert record(state)["prompt"] == NEWER
    stopped = [f"stop-{index}" for index in range(10)]
    for prompt in stopped:
        assert stop(transcript, state, prompt) == 0
    assert watcher.STOPS == 8 and list(record(state)["stops"]) == stopped[-8:]
    append(transcript, reply())
    assert stop(transcript, state, "stop-2") == 0  # a later Stop of a continued turn is the newest
    assert list(record(state)["stops"]) == stopped[3:] + ["stop-2"]
    assert record(state)["stops"]["stop-2"] == transcript.stat().st_size


def test_linked_state_directory_is_refused(transcript, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    append(transcript, interrupt())
    assert watcher.watch(event(transcript), link / "state", environ=DESKTOP, poll=0.01, seconds=1) == 0
    assert stop(transcript, link / "state") == 0
    assert not list(real.iterdir())


def run_installed(tmp_path, arguments, stdin):
    script = tmp_path / "hooks" / "agents-core-thread-status-interrupt.py"
    script.parent.mkdir()
    script.write_bytes((ROOT / "scripts/thread_status_interrupt.py").read_bytes())
    return subprocess.run([sys.executable, str(script), *arguments], input=stdin, capture_output=True,
                          env={**os.environ, **DESKTOP})


@pytest.mark.parametrize("arguments,stdin", [
    (["--watch", "extra"], b"{}"), (["--unknown"], b"{}"), ([], b"{}"),
    (["--watch"], b"not json"), (["--done"], b"\xff"), (["--watch"], b"x" * (watcher.MAX_EVENT_BYTES + 1)),
# Short IDs: Windows rejects PYTEST_CURRENT_TEST longer than 32767 characters.
], ids=["extra-argument", "unknown-mode", "no-mode", "invalid-json", "invalid-utf8", "oversized-event"])
def test_cli_failures_exit_zero_never_the_wake_code(tmp_path, arguments, stdin):
    completed = run_installed(tmp_path, arguments, stdin)
    assert completed.returncode == 0 and completed.stderr == b""


@pytest.mark.parametrize("size,code", [(70_000, watcher.WAKE), (watcher.MAX_EVENT_BYTES, watcher.WAKE),
                                       (watcher.MAX_EVENT_BYTES + 1, 0)],
                         ids=["70-kb", "at-the-limit", "over-the-limit"])
def test_the_stop_of_a_long_prompt_wakes_claude_up_to_the_limit_of_its_event(transcript, tmp_path, size, code):
    append(transcript, interrupt())
    hook = {**event(transcript), "prompt": ""}
    hook["prompt"] = "x" * (size - len(json.dumps(hook)))
    completed = run_installed(tmp_path, ["--watch"], json.dumps(hook).encode())
    assert completed.returncode == code
    assert ("🛑" in completed.stderr.decode("utf-8")) is (code == watcher.WAKE)


def test_a_rewritten_shorter_transcript_is_rescanned(transcript, tmp_path):
    append(transcript, "x" * 4096 + "\n")
    state = tmp_path / "state"
    thread, result = start(transcript, state)
    wait_started(state)
    time.sleep(0.05)
    transcript.write_text(interrupt())  # shorter than the watcher's current offset
    thread.join(5)
    assert result["code"] == 2


def test_an_oversized_record_is_skipped_without_buffering_it(transcript, tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "MAX_PARTIAL_BYTES", 512)
    state = tmp_path / "state"
    thread, result = start(transcript, state)
    wait_started(state)
    append(transcript, "y" * 1000)  # one record far beyond the cap, still unterminated
    time.sleep(0.1)
    append(transcript, "\n" + interrupt())
    thread.join(5)
    assert result["code"] == 2
