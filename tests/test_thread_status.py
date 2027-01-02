"""Title preservation, real hook contracts and explicit SDK-write failure paths."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src.thread_status import STATUSES, STATUS_GUIDANCE, managed_status, status_title

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("status_runtime", ROOT / "scripts/thread_status.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)
SESSION = "550e8400-e29b-41d4-a716-446655440000"


@pytest.fixture(autouse=True)
def terminal_claude(monkeypatch):
    # Tests may run inside a desktop Code-tab session; subprocesses inherit this too.
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)


@pytest.fixture
def still_clock(monkeypatch):
    # The writer gets what the hook has left of its time, so on a slow machine it gets less than its whole share.
    now = [0.0]  # only a wait for the lock moves it, so that such a wait still ends
    monkeypatch.setattr(runtime, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds), time=time.time))


@pytest.mark.parametrize("status", STATUSES)
def test_status_roundtrip_is_idempotent_and_keeps_body(status):
    title = status_title("👀 🔄 🧪 Проверить API — #42", status)
    assert title == STATUSES[status] + " 🧪 Проверить API — #42"
    assert status_title(title, status) == title
    assert managed_status(title) == status


def test_prefix_requires_boundary_and_preserves_unrelated_emoji():
    assert status_title("✅Build status", "working") == "🔄 ✅Build status"
    assert status_title("⏸ Проверить", "ready_to_close") == "🏁 Проверить"
    assert managed_status("🤖 Build") is None


def test_finishing_is_recognized_and_replaced_without_changing_title_body():
    assert STATUSES["finishing"] == "🧹"
    assert managed_status("🧹 Проверить API — #42") == "finishing"
    assert status_title("🏁 🧹 🧪 Проверить API — #42", "finishing") == "🧹 🧪 Проверить API — #42"
    assert status_title("🧹 🧪 Проверить API — #42", "working") == "🔄 🧪 Проверить API — #42"
    assert status_title("🧹Decorative title", "working") == "🔄 🧹Decorative title"


@pytest.mark.parametrize("length", [997, 998, 999, 1000])
@pytest.mark.parametrize("first", STATUSES)
def test_longest_accepted_bodies_survive_every_status_transition(length, first):
    body = "x" * length
    title = status_title(body, first)
    for status in STATUSES:
        title = status_title(title, status)
        assert title == STATUSES[status] + " " + body
        assert status_title(title, status) == title


@pytest.mark.parametrize("title", ["", " ", "🔄", "🔄 👀", "🧹", "🧹 🏁", "line\nbreak", "\x1b[31mTitle", "x" * 1001, None, 12])
def test_invalid_or_missing_title_never_becomes_invented_title(title):
    with pytest.raises(ValueError):
        status_title(title, "working")
    with pytest.raises(ValueError):
        status_title("Task", "done")


def event(name="UserPromptSubmit", **values):
    return {"hook_event_name": name, "session_id": SESSION, **values}


HOOK_CLIENTS = ["claude", "claude-desktop", "codex", "cursor"]


@pytest.fixture
def ask(monkeypatch, capsys, tmp_path):
    """Run the hook in this process on the bytes of an event, with a state folder of its own; what it
    answers and what it says on stderr."""
    monkeypatch.setattr(runtime, "__file__", str(tmp_path / "hook.py"))

    def run(client, raw):
        if client == "claude-desktop":
            monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
        monkeypatch.setattr(runtime.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
        assert runtime.main(["--client", client.removesuffix("-desktop")]) == 0
        output, reason = capsys.readouterr()
        return json.loads(output), reason
    return run


def prompt_event(client, size, turn_id="turn-1"):
    """An event of exactly ``size`` bytes that gives the client its policy; the prompt's text fills it up."""
    fields = event("sessionStart" if client == "cursor" else "UserPromptSubmit", conversation_id=SESSION,
                   turn_id=turn_id, session_title="Task", cwd=str(ROOT))
    fields["prompt"] = "x" * (size - len(json.dumps({**fields, "prompt": ""})))
    return json.dumps(fields).encode()


def policy_of(output):
    return output["additional_context"] if "additional_context" in output else (
        output["hookSpecificOutput"]["additionalContext"])


@pytest.mark.parametrize("size", [70_000, runtime.MAX_EVENT_BYTES], ids=["70-kb", "at-the-limit"])
@pytest.mark.parametrize("client", HOOK_CLIENTS)
def test_a_long_prompt_gets_the_answer_of_a_short_one(ask, client, size):
    # The client sends the whole text of a prompt, so a long pasted log makes the event long.
    short = ask(client, prompt_event(client, 1000))
    assert policy_of(short[0]) and short[1] == ""
    assert ask(client, prompt_event(client, size)) == short


def test_both_hooks_read_an_event_as_long_as_the_gate_for_decisions_does():
    from scripts import human_gate, thread_status_interrupt
    assert runtime.MAX_EVENT_BYTES == thread_status_interrupt.MAX_EVENT_BYTES == human_gate.MAX_INPUT_BYTES


@pytest.mark.parametrize("client", HOOK_CLIENTS)
def test_an_event_over_the_limit_gets_the_policy_that_needs_no_field_of_it(ask, client):
    output, reason = ask(client, prompt_event(client, runtime.MAX_EVENT_BYTES + 1))
    assert "exceeds its byte limit" in reason
    context = policy_of(output)
    if client == "claude-desktop":
        assert context == runtime.DESKTOP_PROMPT_LINE
    else:
        assert context.startswith(STATUS_GUIDANCE)
    if client != "cursor":
        assert set(output["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}
        assert output["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert SESSION not in context and "--set-status" not in context


def test_an_event_over_the_limit_is_taken_to_its_end():
    # A hook that stopped reading would break the client's pipe, and the client may then drop the answer.
    with subprocess.Popen([sys.executable, str(ROOT / "scripts/thread_status.py"), "--client", "claude"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        process.stdin.write(prompt_event("claude", runtime.MAX_EVENT_BYTES + (2 << 20)))
        process.stdin.close()
        output = json.loads(process.stdout.read())
    assert process.returncode == 0 and policy_of(output).startswith(STATUS_GUIDANCE)


def test_claude_prompt_adds_native_title_without_reading_transcript(tmp_path):
    out = runtime.hook_output(event(session_title="Task", cwd=str(tmp_path),
                                    transcript_path="/must/not/be/read"), "claude")
    fields = out["hookSpecificOutput"]
    assert fields["sessionTitle"] == "🔄 Task"
    assert SESSION in fields["additionalContext"]
    assert "--set-status" in fields["additionalContext"]
    assert "must/not/be/read" not in json.dumps(out)


def test_claude_desktop_prompt_gets_one_line_and_not_the_guidance(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
    fields = runtime.hook_output(event(session_title="Task", cwd=str(tmp_path)), "claude")["hookSpecificOutput"]
    assert "sessionTitle" not in fields
    context = fields["additionalContext"]
    assert len(context) < 600 and STATUS_GUIDANCE not in context
    assert "mcp__ccd_session_mgmt__set_session_title" in context and "mark_chapter" in context
    # Before a call that stops for the user only needs_user may be set; review and ready_to_close may not.
    assert "Only 🙋 may come earlier" in context


def test_claude_desktop_points_to_app_title_tools_instead_of_cli_title(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
    fields = runtime.hook_output(event("SessionStart", session_title="Task", cwd=str(tmp_path)),
                                 "claude")["hookSpecificOutput"]
    assert "sessionTitle" not in fields
    context = fields["additionalContext"]
    assert context.startswith(STATUS_GUIDANCE)
    assert 'session_id "self" (not the chat identity above)' in context
    assert '"select:mcp__ccd_session_mgmt__get_session,mcp__ccd_session_mgmt__set_session_title"' in context
    # The SDK helper writes only the CLI title, so the desktop context must not offer it.
    assert "--set-status" not in context
    assert "the helper is for the Claude Code CLI" in context


def test_other_claude_entrypoints_keep_cli_title_and_sdk_helper(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    fields = runtime.hook_output(event(session_title="Task", cwd=str(tmp_path)), "claude")["hookSpecificOutput"]
    assert fields["sessionTitle"] == "🔄 Task"
    assert "--set-status" in fields["additionalContext"]
    assert "mcp__ccd_session_mgmt" not in fields["additionalContext"]


def test_claude_prompt_reminds_to_mark_a_new_phase(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    prompt = runtime.hook_output(event(cwd=str(tmp_path)), "claude")["hookSpecificOutput"]
    assert "mark_chapter" in prompt["additionalContext"]
    assert "If the client exposes a chapter tool" in prompt["additionalContext"]
    assert "this request moves the work to a meaningfully different phase of the session" in prompt["additionalContext"]
    assert "first message" in prompt["additionalContext"]
    start = runtime.hook_output(event("SessionStart", cwd=str(tmp_path)), "claude")["hookSpecificOutput"]
    assert "mark_chapter" not in start["additionalContext"]
    codex = runtime.hook_output(event(), "codex")["hookSpecificOutput"]
    assert "mark_chapter" not in codex["additionalContext"]
    # Like the rest of the hook's context, the reminder needs a known chat identity.
    assert runtime.hook_output(event(session_id=None, cwd=str(tmp_path)), "claude") == {}


@pytest.mark.parametrize("title", ["⏸️ Paused", "🛑 Stopped", "🧹 Remaining obligations", "✅ Closed", "🏁 Finished", "🙋 Need answer", "👀 Review", "⏳ CI", "🚧 Blocked"])
def test_lifecycle_alone_does_not_reopen_task(title):
    output = runtime.hook_output(event(session_title=title), "claude")
    assert "sessionTitle" not in output["hookSpecificOutput"]


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_session_start_gives_policy_without_claiming_work_started(client):
    fields = runtime.hook_output(event("SessionStart", source="resume", session_title="✅ Task"), client)["hookSpecificOutput"]
    assert "sessionTitle" not in fields
    assert "ready_to_close=🏁" in fields["additionalContext"]


@pytest.mark.parametrize("client,event_name", [("claude", "SessionStart"), ("claude", "UserPromptSubmit"),
                                              ("codex", "SessionStart"), ("codex", "UserPromptSubmit"),
                                              ("cursor", "sessionStart")])
def test_all_clients_receive_finishing_and_final_handoff_policy(client, event_name):
    output = runtime.hook_output(event(event_name, conversation_id=SESSION), client)
    context = (output["additional_context"] if client == "cursor"
               else output["hookSpecificOutput"]["additionalContext"])
    assert context.startswith(STATUS_GUIDANCE)
    for phrase in ("finishing=🧹", "required work remains from a closure audit; task is unfinished",
                   "Use needs_user, review or ready_to_close only at the final handoff",
                   "a tool, CI or a subagent is working/waiting, never human review",
                   "At a closure-audit handoff, use finishing when required obligations remain",
                   "unless essential input or required human approval calls for needs_user/review",
                   "finish or explicitly resolve each before ready_to_close",
                   "Resume implementation as working", "a new work request after closed is also working",
                   "Set needs_user, review or ready_to_close last: after the final log_interaction and any closing call",
                   "immediately before a closing call that shows no text after it",
                   "A hook that sends the turn back for more work returns it to working"):
        assert phrase in context


@pytest.mark.parametrize("client,event_name", [("claude", "SessionStart"), ("claude", "UserPromptSubmit"),
                                              ("codex", "SessionStart"), ("codex", "UserPromptSubmit"),
                                              ("cursor", "sessionStart")])
def test_all_clients_mark_a_wait_for_the_user_inside_the_turn(client, event_name):
    output = runtime.hook_output(event(event_name, conversation_id=SESSION), client)
    context = (output["additional_context"] if client == "cursor"
               else output["hookSpecificOutput"]["additionalContext"])
    exception = ("One exception to the final-handoff rule above and to setting the status last "
                 "below: just before a call that stops the turn to wait for the user")
    for phrase in (exception,
                   "a permission prompt that a hook, permission rule or tool always raises for it",
                   "or a host question tool whose answer returns within the turn",
                   "set needs_user, and set working again as soon as it returns, approved or refused",
                   "never for a call that only might ask",
                   # Each marker is two renames, so a rename that asks would add two prompts.
                   "nor where a rename itself asks the user for approval",
                   "If the user stops the turn while that call waits, the next turn replaces that "
                   "needs_user with stopped unless its request resumes work"):
        assert phrase in context
    # The exception also covers setting the status last, so it has to stand above that sentence,
    # and it names the final-handoff rule as the one above it.
    assert context.index(exception) < context.index("Set needs_user, review or ready_to_close last")
    assert (context.index("Use needs_user, review or ready_to_close only at the final handoff")
            < context.index(exception))


def _reference() -> str:
    """The reference, docs/thread-status.md, with its line wrapping undone."""
    return " ".join((ROOT / "docs" / "thread-status.md").read_text(encoding="utf-8").split())


def test_reference_says_a_live_session_may_not_show_a_hook_written_title():
    # The helper confirms persistence, not a live refresh, so the reference must not say that a
    # terminal hook could put needs_user on screen during a permission prompt.
    text = _reference()
    assert ("In terminal and IDE sessions a hook could persist the title through the SDK helper, "
            "though a live session may not show it "
            "(see [Explicit helper and limits](#explicit-helper-and-limits)), "
            "and none is installed for a permission prompt") in text
    assert "a hook could write the title" not in text
    limits = text.split("## Explicit helper and limits", 1)[1].split(" ## ", 1)[0]
    assert "`live_ui_refresh_verified: false`" in limits


def test_reference_bounds_both_places_the_wait_marker_may_be_set():
    # "With no other call in between" binds the previous message and the same message alike.
    assert ("sets `needs_user` just before the call, in the message immediately before the call "
            "or earlier in the same message, with no other call in between, and sets `working` "
            "again") in _reference()


def test_no_unsupported_title_fields_in_codex_or_cursor(monkeypatch):
    # A desktop entrypoint applies only to Claude events.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
    codex = runtime.hook_output(event(session_title="Task"), "codex")
    assert "sessionTitle" not in codex["hookSpecificOutput"]
    assert "mcp__ccd_session_mgmt" not in codex["hookSpecificOutput"]["additionalContext"]
    cursor = runtime.hook_output({"hook_event_name": "sessionStart", "conversation_id": SESSION}, "cursor")
    assert set(cursor) == {"additional_context"}
    assert "Classic IDE" in cursor["additional_context"]


@pytest.mark.parametrize("extra", [{"agent_id": "child"}, {"is_sidechain": True}, {"is_background_agent": True}])
def test_worker_events_cannot_rename_parent(extra):
    assert runtime.hook_output(event(session_title="Task", **extra), "claude") == {}


@pytest.mark.parametrize("bad", [{}, [], None, event("Stop"), event("SessionEnd"), event(session_id="../other")])
def test_unknown_or_missing_identity_and_stop_are_inert(bad):
    assert runtime.hook_output(bad, "claude") == {}


def test_confirmed_current_turn_interrupt_persists_stopped_only(monkeypatch, still_clock, tmp_path):
    writes = []
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *args, **kw: writes.append((args, kw)) or {"persisted": True})
    runtime.handle_hook_event(event(turn_id="turn-1"), "codex", state_directory=tmp_path)
    receipt = runtime.handle_hook_event(event("Interrupt", turn_id="turn-1"), "codex", state_directory=tmp_path)
    assert writes == [((SESSION, "stopped"), {"timeout": 2.4, "expected_turn_id": "turn-1", "recorded_turn_id": "turn-1"})]
    assert "Stopped" in receipt["systemMessage"]
    assert "unverified" in receipt["systemMessage"]
    saved = json.loads((tmp_path / (SESSION + ".json")).read_text())["last_interrupt"]
    assert saved["outcome"] == "persisted" and saved["persisted"] is True


@pytest.mark.parametrize("previous_turn", [None, "previous-turn"])
def test_early_interrupt_uses_public_turn_check_before_prompt_hook(monkeypatch, still_clock, tmp_path, previous_turn):
    if previous_turn:
        runtime.handle_hook_event(event(turn_id=previous_turn), "codex", state_directory=tmp_path)
    calls = []
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *a, **kw: calls.append(kw) or {"persisted": True})
    assert "Stopped" in runtime.handle_hook_event(event("Interrupt", turn_id="early-turn"),
                                                 "codex", state_directory=tmp_path)["systemMessage"]
    assert calls == [{"timeout": 2.4, "expected_turn_id": "early-turn", "recorded_turn_id": previous_turn}]
    runtime.handle_hook_event(event(turn_id="resumed-turn"), "codex", state_directory=tmp_path)
    saved = json.loads((tmp_path / (SESSION + ".json")).read_text())
    assert saved["turn_id"] == "resumed-turn"
    assert saved["last_interrupt"]["turn_id"] == "early-turn"
    assert saved["last_interrupt"]["outcome"] == "persisted"


def test_stale_interrupt_and_normal_completion_do_not_overwrite_new_work(monkeypatch, still_clock, tmp_path):
    calls = []
    # The metadata adapter rejects an old turn before performing any title write.
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *a, **kw: calls.append(kw) or {
        "persisted": False, "reason": "stale_interrupt"})
    runtime.handle_hook_event(event(turn_id="new-turn"), "codex", state_directory=tmp_path)
    for stale in [event("Interrupt", turn_id="old-turn"), event("Interrupt"), event("Stop", turn_id="new-turn")]:
        assert runtime.handle_hook_event(stale, "codex", state_directory=tmp_path) == {}
    assert runtime.handle_hook_event(event("Interrupt", turn_id="new-turn", agent_id="child"),
                                     "codex", state_directory=tmp_path) == {}
    assert calls == [{"timeout": 2.4, "expected_turn_id": "old-turn", "recorded_turn_id": "new-turn"}]
    saved = json.loads((tmp_path / (SESSION + ".json")).read_text())
    assert saved["turn_id"] == "new-turn" and saved["last_interrupt"]["outcome"] == "skipped"


def test_a_long_prompt_between_an_interrupt_and_its_write_keeps_the_title(monkeypatch, still_clock, ask, tmp_path):
    monkeypatch.setattr(runtime, "_HOOK_STARTED_AT", 0.0)
    # How the metadata adapter answers while the App Server's turn list still lacks the new prompt.
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *a, expected_turn_id, recorded_turn_id, **kw: (
        {"persisted": True} if recorded_turn_id == expected_turn_id
        else {"persisted": False, "reason": "unconfirmed_prompt_order"}))
    ask("codex", json.dumps(event(turn_id="old-turn")).encode())
    take_record = runtime._turn_record

    def overtaken(*args):
        monkeypatch.setattr(runtime, "_turn_record", take_record)
        assert policy_of(ask("codex", prompt_event("codex", 70_000, turn_id="new-turn"))[0])
        return take_record(*args)

    monkeypatch.setattr(runtime, "_turn_record", overtaken)
    assert ask("codex", json.dumps(event("Interrupt", turn_id="old-turn")).encode()) == ({}, "")
    saved = json.loads((tmp_path / "agents-core-thread-status-state" / (SESSION + ".json")).read_text())
    assert saved["turn_id"] == "new-turn" and saved["last_interrupt"]["outcome"] == "skipped"


@pytest.mark.parametrize("hold_seconds", [0.05, 2.6])
def test_new_prompt_waits_for_our_older_interrupt_write(monkeypatch, tmp_path, hold_seconds):
    assert hold_seconds < runtime._INTERRUPT_LIMIT
    monkeypatch.setattr(runtime, "_INTERRUPT_LIMIT", 60)  # a busy runner can hold either thread for seconds
    started, release, prompt_finished = threading.Event(), threading.Event(), threading.Event()
    def writer(*a, **kw):
        started.set()
        assert release.wait(60)
        return {"persisted": True}
    monkeypatch.setattr(runtime, "rename_codex_session", writer)
    runtime.handle_hook_event(event(turn_id="old-turn"), "codex", state_directory=tmp_path)
    errors = []
    def run(payload, done=None):
        try:
            runtime.handle_hook_event(payload, "codex", state_directory=tmp_path)
        except Exception as error:
            errors.append(error)
        finally:
            if done:
                done.set()
    interrupt = threading.Thread(target=run, args=(event("Interrupt", turn_id="old-turn"),))
    interrupt.start()
    assert started.wait(30)
    prompt = threading.Thread(target=run, args=(event(turn_id="new-turn"), prompt_finished))
    prompt.start()
    try:
        assert not prompt_finished.wait(hold_seconds)
    finally:
        release.set()
        interrupt.join(30)
        prompt.join(30)
    assert not interrupt.is_alive() and not prompt.is_alive() and not errors
    assert json.loads((tmp_path / (SESSION + ".json")).read_text())["turn_id"] == "new-turn"


@pytest.mark.parametrize("import_elapsed", [0.45, 2.5])
def test_codex_adapter_import_consumes_writer_deadline(monkeypatch, import_elapsed):
    import builtins

    clock, calls = [100.0], []
    real_import = builtins.__import__
    adapter = SimpleNamespace(rename_codex_thread=lambda *a, **kw:
                              calls.append(kw) or {"persisted": True})

    def import_adapter(name, *args, **kwargs):
        if name == "agents_core_codex_titles":
            clock[0] += import_elapsed
            return adapter
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(builtins, "__import__", import_adapter)
    if import_elapsed < 2.4:
        assert runtime.rename_codex_session(SESSION, "stopped", timeout=2.4)["persisted"] is True
        assert calls[0]["timeout"] == pytest.approx(2.4 - import_elapsed)
    else:
        with pytest.raises(RuntimeError, match="deadline"):
            runtime.rename_codex_session(SESSION, "stopped", timeout=2.4)
        assert calls == []


@pytest.mark.parametrize("elapsed,expected_timeout", [(1.1, 1.6), (2.8, None)])
def test_interrupt_main_accounts_for_startup_before_writer(monkeypatch, tmp_path, capsys,
                                                          elapsed, expected_timeout):
    import io

    monkeypatch.setattr(runtime, "_HOOK_STARTED_AT", 100.0 - elapsed, raising=False)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(runtime, "__file__", str(tmp_path / "hook.py"))
    payload = event("Interrupt", turn_id="01a14e91-da9f-75f0-b282-911dfe1f8bbe")
    monkeypatch.setattr(runtime.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))
    calls = []
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *args, **kwargs:
                        calls.append(kwargs) or {"persisted": True})
    assert runtime.main(["--client", "codex"]) == 0
    output = json.loads(capsys.readouterr().out)
    receipt = json.loads((tmp_path / "agents-core-thread-status-state" / (SESSION + ".json")).read_text())["last_interrupt"]
    if expected_timeout is None:
        assert calls == [] and output == {}
        assert receipt["outcome"] == "failed" and receipt["persisted"] is False
        assert "deadline" in receipt["error"]
    else:
        assert calls[0]["timeout"] == pytest.approx(expected_timeout)
        assert "Stopped" in output["systemMessage"] and receipt["persisted"] is True


def test_interrupt_writer_failure_is_not_reported_as_saved(monkeypatch, tmp_path):
    def failure(*a, **kw):
        raise RuntimeError("write failed")
    monkeypatch.setattr(runtime, "rename_codex_session", failure)
    runtime.handle_hook_event(event(turn_id="turn-1"), "codex", state_directory=tmp_path)
    with pytest.raises(RuntimeError, match="write failed"):
        runtime.handle_hook_event(event("Interrupt", turn_id="turn-1"), "codex", state_directory=tmp_path)
    saved = json.loads((tmp_path / (SESSION + ".json")).read_text())["last_interrupt"]
    assert saved["outcome"] == "failed" and saved["persisted"] is False
    assert saved["error"] == "write failed"


@pytest.fixture(params=["read-only-folder", "held-lock"])
def unwritable_record(request, still_clock, tmp_path):
    """A turn record that cannot be written while the test runs; what the hook says about it."""
    folder = tmp_path / "agents-core-thread-status-state"
    folder.mkdir()
    if request.param == "held-lock":
        with runtime._turn_record(folder, SESSION, 1):
            yield "turn record is busy"
        return
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("the folder's mode stops no write here")
    folder.chmod(0o500)
    yield "Permission denied"
    folder.chmod(0o700)


def test_a_prompt_whose_turn_cannot_be_recorded_still_gets_the_full_policy(ask, unwritable_record):
    output, reason = ask("codex", prompt_event("codex", 1000))
    assert output == runtime.hook_output(event(), "codex") and policy_of(output).startswith(STATUS_GUIDANCE)
    assert reason.startswith("Thread status: ") and unwritable_record in reason


def test_an_interrupt_whose_record_cannot_be_written_writes_no_title(monkeypatch, ask, tmp_path, unwritable_record):
    writes = []
    monkeypatch.setattr(runtime, "rename_codex_session", lambda *a, **kw: writes.append(a) or {"persisted": True})
    stopped = event("Interrupt", turn_id="turn-1")
    with pytest.raises((OSError, RuntimeError), match=unwritable_record):
        runtime.handle_hook_event(stopped, "codex", state_directory=tmp_path / "agents-core-thread-status-state")
    output, reason = ask("codex", json.dumps(stopped).encode())
    assert output == {} and unwritable_record in reason and writes == []


def test_turn_state_never_follows_links_into_client_files(tmp_path, capsys):
    victim = tmp_path / "client.json"
    victim.write_text("preserve")
    state = tmp_path / "state"
    state.mkdir()
    (state / (SESSION + ".json")).symlink_to(victim)
    with pytest.raises(ValueError, match="symbolic link"):
        runtime.handle_hook_event(event("Interrupt", turn_id="turn-1"), "codex", state_directory=state)
    assert policy_of(runtime.handle_hook_event(event(turn_id="turn-1"), "codex", state_directory=state))
    assert "symbolic link" in capsys.readouterr().err
    assert victim.read_text() == "preserve"


@pytest.fixture
def sdk(monkeypatch):
    state = {"title": "👀 Test task", "writes": []}
    def info(session_id, directory):
        assert session_id == SESSION and Path(directory).is_absolute()
        return SimpleNamespace(custom_title=state["title"], summary="Original task")
    def rename(session_id, title, directory):
        state["writes"].append((session_id, title, directory))
        state["title"] = title
    module = SimpleNamespace(get_session_info=info, rename_session=rename)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", module)
    return state, module


@pytest.mark.parametrize("status,prefix", [("ready_to_close", "🏁"), ("finishing", "🧹")])
def test_sdk_uses_explicit_session_reads_back_and_avoids_duplicate_writes(sdk, tmp_path, status, prefix):
    state, _ = sdk
    result = runtime.rename_claude_session(SESSION, str(tmp_path), status)
    assert result["title"] == prefix + " Test task" and result["persisted"] is True
    assert result["live_ui_refresh_verified"] is False
    assert result["claude_desktop_sidebar_updated"] is False
    assert "Claude Code CLI session title" in result["note"]
    assert "desktop app sidebar does not show it" in result["note"]
    assert 'mcp__ccd_session_mgmt__set_session_title and session_id "self"' in result["note"]
    assert len(state["writes"]) == 1
    assert runtime.rename_claude_session(SESSION, str(tmp_path), status)["changed"] is False
    assert len(state["writes"]) == 1


def test_sdk_result_in_claude_desktop_says_the_sidebar_did_not_change(monkeypatch, sdk, tmp_path):
    # An agent in a desktop Code tab ran this helper and reported the title as set,
    # although the app keeps its own title and never showed the CLI one.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
    result = runtime.rename_claude_session(SESSION, str(tmp_path), "review")
    assert result["persisted"] is True and result["claude_desktop_sidebar_updated"] is False
    assert result["note"] == runtime.DESKTOP_HELPER_NOTE
    assert "sidebar title did NOT change" in result["note"]
    assert 'mcp__ccd_session_mgmt__set_session_title and session_id "self"' in result["note"]


def test_sdk_failure_or_missing_session_is_not_reported_as_applied(sdk, tmp_path):
    state, module = sdk
    module.rename_session = lambda *a, **kw: None
    with pytest.raises(RuntimeError, match="readback"):
        runtime.rename_claude_session(SESSION, str(tmp_path), "ready_to_close")
    module.get_session_info = lambda *a, **kw: None
    with pytest.raises(FileNotFoundError):
        runtime.rename_claude_session(SESSION, str(tmp_path), "working")
    assert state["writes"] == []


@pytest.mark.parametrize("session,directory", [("../other", "/tmp"), (SESSION, "relative")])
def test_sdk_rejects_unknown_session_scope_before_access(sdk, session, directory):
    with pytest.raises(ValueError):
        runtime.rename_claude_session(session, directory, "working")
    assert sdk[0]["writes"] == []


@pytest.mark.parametrize("client,event_name", [("claude", "UserPromptSubmit"), ("codex", "SessionStart"),
                                              ("cursor", "sessionStart")])
def test_installed_runtime_runs_outside_checkout_with_sibling_core(tmp_path, client, event_name):
    hook = tmp_path / "hooks/agents-core-thread-status.py"
    hook.parent.mkdir()
    shutil.copyfile(ROOT / "scripts/thread_status.py", hook)
    shutil.copyfile(ROOT / "src/thread_status.py", hook.with_name("agents_core_thread_titles.py"))
    result = subprocess.run([sys.executable, str(hook), "--client", client], cwd=tmp_path,
                            input=json.dumps(event(event_name, session_title="Task", conversation_id=SESSION)),
                            capture_output=True, text=True, check=True)
    output = json.loads(result.stdout)
    if client == "claude":
        assert output["hookSpecificOutput"]["sessionTitle"] == "🔄 Task"
    context = (output["additional_context"] if client == "cursor"
               else output["hookSpecificOutput"]["additionalContext"])
    assert context.startswith(STATUS_GUIDANCE)
    assert "finishing=🧹" in context
    # JSON remains ASCII safe even under legacy terminal encodings.
    assert result.stdout.isascii()


@pytest.mark.parametrize("event_name", ["SessionStart", "UserPromptSubmit"])
def test_installed_runtime_in_claude_desktop_names_app_title_tool(monkeypatch, tmp_path, event_name):
    # Claude Code hands its own environment, with the entrypoint the desktop app set, to hook processes.
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", runtime.DESKTOP_ENTRYPOINT)
    hook = tmp_path / "hooks/agents-core-thread-status.py"
    hook.parent.mkdir()
    shutil.copyfile(ROOT / "scripts/thread_status.py", hook)
    shutil.copyfile(ROOT / "src/thread_status.py", hook.with_name("agents_core_thread_titles.py"))
    result = subprocess.run([sys.executable, str(hook), "--client", "claude"], cwd=tmp_path,
                            input=json.dumps(event(event_name, session_title="Task", cwd=str(tmp_path))),
                            capture_output=True, text=True, check=True)
    assert result.stdout.isascii()
    fields = json.loads(result.stdout)["hookSpecificOutput"]
    assert fields["hookEventName"] == event_name and "sessionTitle" not in fields
    context = fields["additionalContext"]
    assert "mcp__ccd_session_mgmt__set_session_title" in context and 'session_id "self"' in context
    assert "--set-status" not in context and str(hook) not in context
    assert (STATUS_GUIDANCE in context) == (event_name == "SessionStart")


@pytest.mark.parametrize("client", ["claude", "codex", "cursor"])
@pytest.mark.parametrize("status,prefix", [("ready_to_close", "🏁"), ("finishing", "🧹")])
def test_cli_format_is_explicitly_not_an_applied_write(client, status, prefix):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/thread_status.py"), "--client", client,
                             "--title", "Task", "--set-status", status],
                            capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {"title": prefix + " Task", "applied": False}


@pytest.mark.parametrize("options,reason", [
    (["--title", "Review API changes"], "require --set-status"),
    (["--title", ""], "require --set-status"),
    (["--session-id", SESSION], "require --set-status"),
    (["--directory", str(ROOT)], "require --set-status"),
    (["--session-id", SESSION, "--directory", str(ROOT)], "require --set-status"),
    (["--title", "", "--set-status", "review"], "title"),
    (["--set-status", "review"], "--session-id"),
    (["--session-id", "unknown", "--directory", str(ROOT), "--set-status", "review"], "UUID"),
], ids=["title", "empty-title", "session", "directory", "session-and-directory", "nothing-to-format",
        "nothing-to-rename", "unknown-session"])
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_a_failed_helper_call_ends_nonzero_and_is_never_taken_for_a_hook(client, options, reason):
    # A good event stands on stdin, and a helper call must not answer it.
    result = subprocess.run([sys.executable, str(ROOT / "scripts/thread_status.py"), "--client", client, *options],
                            input=json.dumps(event("SessionStart")), capture_output=True, text=True)
    assert result.returncode == 1 and json.loads(result.stdout) == {}
    assert result.stderr.startswith("Thread status: ") and reason in result.stderr


def test_help_names_both_title_writers():
    result = subprocess.run([sys.executable, str(ROOT / "scripts/thread_status.py"), "--help"],
                            capture_output=True, text=True, check=True)
    summary = " ".join(result.stdout.split())
    assert "Claude SDK" in summary and "Codex App Server" in summary


@pytest.mark.parametrize("raw", [b"not json", b"\xff"], ids=["invalid-json", "invalid-utf8"])
def test_bad_hook_input_fails_open_without_leaking_input(raw):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/thread_status.py"), "--client", "codex"],
                            input=raw, capture_output=True, check=True)
    assert json.loads(result.stdout) == {}
    assert b"Thread status:" in result.stderr
