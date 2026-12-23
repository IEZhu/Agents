"""Every MCP tool carries a human title and the hints Claude's plugin directory checks (#362)."""
import asyncio

import src.server as server

# Their changes reach the user library or the history, which user sync pushes to a remote.
SYNCED = {"save_flow", "delete_flow", "set_flow_persona", "log_interaction"}
EXTERNAL = SYNCED | {"subscribe_user_rule", "refresh_user_rule"}


def tools():
    return asyncio.run(server.mcp.list_tools())


def test_every_tool_has_a_title_and_a_read_only_or_destructive_hint():
    listed = tools()
    assert listed
    for tool in listed:
        annotations = tool.annotations
        assert tool.title and annotations is not None and annotations.title == tool.title, tool.name
        assert annotations.readOnlyHint is not None, tool.name
        if not annotations.readOnlyHint:
            assert annotations.destructiveHint is not None, tool.name
        assert annotations.openWorldHint is (tool.name in EXTERNAL), tool.name


def test_hints_cover_exactly_the_registered_tools():
    assert {tool.name for tool in tools()} == set(server.TOOL_HINTS)


def test_tools_that_delete_or_replace_are_destructive_and_readers_are_read_only():
    """Registered MCP hints distinguish explicit writes from repository inspection."""
    hints = {tool.name: tool.annotations for tool in tools()}
    for name in ("delete_flow", "clear_session_cache", "write_repo_summary"):
        assert hints[name].readOnlyHint is False and hints[name].destructiveHint is True, name
    for name in ("list_flows", "get_flow", "list_agents", "read_history", "read_shared_memory", "describe_repo",
                 "validate_subagent_result"):
        assert hints[name].readOnlyHint is True, name


def test_validation_stays_read_only_and_the_work_map_submission_states_its_write():
    """Clients such as Codex skip an approval for a read-only call: validation writes no workspace
    or work-map state (its only write is the installation's own usage ledger), and workmap_submit,
    which records a bound contract's submissions on its node, says it writes."""
    hints = {tool.name: tool.annotations for tool in tools()}
    validate = hints["validate_subagent_result"]
    assert (validate.readOnlyHint, validate.idempotentHint) == (True, True)
    submit = hints["workmap_submit"]
    assert (submit.readOnlyHint, submit.destructiveHint, submit.idempotentHint) == (False, False, False)
    assert hints["get_subagent_context"].idempotentHint is False
