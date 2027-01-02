"""The four tools over the service's timers. Only the shared service holds timers, so a stdio server refuses."""
from __future__ import annotations

from pathlib import Path
import shlex
import sqlite3
import sys
from typing import Any

from mcp.server.fastmcp import Context

from src.cooperation.store import CooperationError
from src.daemon.workspaces import WorkspaceError, WorkspaceMismatch, resolve_client_context
from src.schemas import tool_args as ta

TOOL_NAMES = ("watch_create", "watch_list", "watch_read", "watch_cancel")
IDS = "The watch_id that watch_create returned, or a JSON array of up to 20."


def register_tools(mcp, hints):
    for name in TOOL_NAMES:
        mcp.add_tool(globals()[name], **hints[name])


def wait_command(directory, watch_id: str) -> str:
    """The shell command that ends when the timer fires. It names the folder, so it works from any directory."""
    return shlex.join([sys.executable, str(Path(__file__).with_name("__main__.py")), "wait", "--service-dir",
                       str(directory), watch_id])


async def _call(ctx, workspace, work) -> dict[str, Any]:
    """``work(service, root)`` for the session's own project, or the refusal."""
    try:
        request = ctx.request_context.request
    except (AttributeError, ValueError):
        request = None
    service = getattr(getattr(request, "state", None), "watch_service", None)
    if service is None:
        return _refusal("service_unavailable", "Timers need the shared Agents-Core service, and this server runs without "
                                               "it. Use the client's own timer instead.")
    try:
        client = await resolve_client_context(ctx, workspace, allow_install_fallback=False)
        root = str(client.require_root())
        client.require_workspace_match()
        return {"status": "ok", **await work(service, root), "workspace": root}
    except WorkspaceMismatch as error:
        return {**error.details(), **_refusal("workspace_mismatch", str(error))}
    except WorkspaceError as error:
        code = str(error).split(":", 1)[0]
        return _refusal(code if code in ("workspace_required", "workspace_unsafe") else "workspace_invalid", str(error))
    except CooperationError as error:
        return _refusal(error.code, error.message)
    except (sqlite3.Error, OSError, RuntimeError):
        # Nothing of the private store goes into an answer.
        return _refusal("store_unavailable", "The timers cannot be read now; try again.")


def _refusal(code: str, message: str) -> dict[str, Any]:
    return {"status": "error", "code": code, "error": message}


async def watch_create(
    purpose: ta.unparsed_arg("string", "What to do when it fires, one line up to 500 characters, readable by a chat that "
                                       "remembers nothing. No secrets."),
    due_at: ta.unparsed_arg("string", "When it fires: ISO 8601 with a UTC offset. Give this or due_in_seconds.") = None,
    due_in_seconds: ta.unparsed_arg("number", "Or how many seconds from now, up to 366 days.") = None,
    task_id: ta.unparsed_arg("string", "Optional work map that waits for it.") = None,
    node: ta.unparsed_arg("string", "Optional step of that map.") = None,
    session_id: ta.unparsed_arg("string", "Optional id of this chat, if the client shows it.") = None,
    operation_id: ta.unparsed_arg("string", "Optional fresh UUID; the same request sent again returns the same timer.") = None,
    workspace: ta.unparsed_arg("string", ta.WORKSPACE_DESC) = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Set a timer that the Agents-Core service keeps, so it outlives a restart, a compaction and this chat.

    Use it instead of a background sleep. Then run wait_command as a background command: it ends
    when the timer fires, which wakes this chat, and waiting costs no tokens. Without it the
    timer still fires and stays open in watch_list until watch_cancel closes it.

    It belongs to the registered workspace; a workspace argument outside it is refused with
    workspace_mismatch. Returns {status: ok, created (false for a repeated operation_id), watch,
    wait_command}, or {status: error, code, error}.
    """
    async def work(service, root):
        watch, created = await service.create(root, purpose=purpose, due_at=due_at, due_in_seconds=due_in_seconds,
                                              task_id=task_id, node=node, session_id=session_id, operation_id=operation_id)
        return {"created": created, "watch": watch,
                "wait_command": wait_command(service.store.directory.parent, watch["watch_id"])}
    return await _call(ctx, workspace, work)


async def watch_list(
    state: ta.unparsed_arg("string", "open (the default: waiting and fired), waiting, fired, handled, cancelled or all.") = "open",
    task_id: ta.unparsed_arg("string", "Optional work map whose timers to list.") = None,
    limit: ta.unparsed_arg("integer", "1 to 100, default 30.") = 30,
    cursor: ta.unparsed_arg("integer", "next_cursor of the page before.") = None,
    workspace: ta.unparsed_arg("string", ta.WORKSPACE_DESC) = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """List this project's timers, oldest first: what still waits, and what fired with nobody having handled it.

    Every chat of the project sees them all. waited_on says whether a command waits for the timer
    now. A timer that ended stays readable for 30 days. A workspace argument outside the
    registered root is refused with workspace_mismatch. Returns {status, now, watches, next_cursor}.
    """
    async def work(service, root):
        return await service.listing(root, state=state, task_id=task_id, cursor=cursor, limit=limit)
    return await _call(ctx, workspace, work)


async def watch_read(
    watch_id: ta.strict_str_list(IDS),
    workspace: ta.unparsed_arg("string", ta.WORKSPACE_DESC) = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Read timers by id: state, purpose, map step, when each was due, fired, first told to a chat and ended.

    wait_command waits again for one that has not fired, as after a restart of the client. A
    workspace argument outside the registered root is refused with workspace_mismatch.
    """
    async def work(service, root):
        answer = await service.read(root, watch_id)
        for watch in answer["watches"]:
            if watch["state"] == "waiting":
                watch["wait_command"] = wait_command(service.store.directory.parent, watch["watch_id"])
        return answer
    return await _call(ctx, workspace, work)


async def watch_cancel(
    watch_id: ta.strict_str_list(IDS),
    note: ta.unparsed_arg("string", "Optional line: what came of it, or why it is not needed.") = None,
    workspace: ta.unparsed_arg("string", ta.WORKSPACE_DESC) = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Close timers: one that still waits is cancelled, one that fired is marked handled.

    Close a fired timer only when its purpose is done: until then every chat of the project sees it
    in watch_list. One that ended before stays as it is. A workspace argument outside the
    registered root is refused with workspace_mismatch, and nothing is closed.
    """
    async def work(service, root):
        return await service.cancel(root, watch_id, note)
    return await _call(ctx, workspace, work)
