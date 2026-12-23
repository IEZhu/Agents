"""What a Claude Code transcript says its model responses used, counted once per response (#893).

Claude Code writes one transcript entry per content block of a response (thinking, text, each
tool call), and every entry repeats the response's ``message.id`` and ``usage``. Counting entries
would count a response with three parallel tool calls three times, so everything here is keyed
by the response. ``scripts/dev/thread_inventory.py`` counts a thread's responses and tokens with
``Responses``, and the worker exchange counts one worker's transcript with ``usage_of`` when
``validate_subagent_result`` or ``workmap_submit`` reads it by ``result_ref``.

The entries of one response need not agree on a count: one written while the response was still
arriving would carry the count as it stood then. A real agent transcript checked on 2026-12-23
(Claude Code 2.1.332, 124 responses, 108 of them written as several entries) held no such
provisional ``output_tokens``: every entry of a response carried the same counts. The format is
the client's, though, so a response counts, per field, the largest value any of its entries
carries, which is the final one in either case.

Only counts and a model id leave this module, never a transcript's text, a tool's input or a
path. The format belongs to the client and may change: an entry of another shape is skipped, and
a transcript is a file anyone can write, so every count is bounded and a model id is held to the
characters one is made of.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import re

# A response's token counts, under the names its ``usage`` gives them.
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
# Every count of the usage counters, in the order they are stored and shown.
COUNT_FIELDS = ("responses", *TOKEN_FIELDS, "tool_calls")
# The fields of the usage counters: the counts, then the model and the duration, either of which
# may be None.
USAGE_FIELDS = (*COUNT_FIELDS, "model", "duration_s")
# No count is kept above this: a worker stays far below it, a planted number does not.
MAX_COUNT = 10 ** 12
# A model id as the clients write one, such as claude-opus-5-5 or gpt-6.1-sol: no space, no path
# separator and nothing a view would have to escape, so the field cannot carry text or a path.
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,63}")


def _count(value) -> int:
    """A count as an entry gives it, capped; anything that is not a non-negative integer counts nothing."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, MAX_COUNT)


def response_key(entry: dict, message: dict):
    """What names the model response an assistant entry belongs to: its message id, else the
    request's id, else the entry's own. None when it has none, so it cannot be counted once."""
    return message.get("id") or entry.get("requestId") or entry.get("uuid")


class Responses:
    """Model responses, each counted once however many entries it was written as.

    ``add`` takes the key, model and usage of every assistant entry, of one transcript or of
    several (a session and its subagents). Entries that share a key are one response: it keeps
    the first model they name and, per token field, the largest count they carry.
    """

    def __init__(self):
        self._tokens: dict = {}  # key -> {token field: the largest count seen}
        self._models: dict = {}  # key -> the first model named

    def __len__(self) -> int:
        return len(self._tokens)

    def add(self, key, model, usage) -> None:
        counted = self._tokens.setdefault(key, dict.fromkeys(TOKEN_FIELDS, 0))
        if isinstance(usage, dict):
            for field in TOKEN_FIELDS:
                counted[field] = max(counted[field], _count(usage.get(field)))
        if isinstance(model, str) and model:
            self._models.setdefault(key, model)

    def models(self) -> Counter:
        """Responses per model, in the order the models first appear; "unknown" for a response that names none."""
        return Counter(self._models.get(key, "unknown") for key in self._tokens)

    def tokens(self) -> dict:
        """Each token field summed over the responses; empty when there are none."""
        if not self._tokens:
            return {}
        return {field: sum(counted[field] for counted in self._tokens.values()) for field in TOKEN_FIELDS}


def _moment(value) -> float | None:
    """The time of an entry's ``timestamp`` in seconds, or None: only a time that names its zone
    is taken, since a guessed zone would move the duration by hours."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo is not None else None
    except (ValueError, OverflowError):  # no time at all, or one no clock can count from
        return None


def usage_of(lines) -> dict | None:
    """The usage counters of one Claude Code transcript, given its lines; None when it holds no
    model response.

    ``responses`` are its model responses, one per message id; the four token fields are summed
    over them; ``tool_calls`` are the tool-use blocks of its assistant entries, one per block id;
    ``model`` is the model id most responses name (the first of them on a tie), None when none
    names a usable one; ``duration_s`` is the whole seconds from its first timestamped entry to
    its last, None without one. A Codex rollout has no entry of this shape and its own token
    records are not read, so it yields None, as does a file that is no transcript.
    """
    responses = Responses()
    tools: set[str] = set()
    unnamed_tools = 0
    first = last = None
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict):
            continue
        moment = _moment(entry.get("timestamp"))
        if moment is not None:
            first = moment if first is None else min(first, moment)
            last = moment if last is None else max(last, moment)
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        key = response_key(entry, message)
        if isinstance(key, str):  # ids are strings; anything else could not even be looked up
            responses.add(key, message.get("model"), message.get("usage"))
        content = message.get("content")
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if isinstance(block.get("id"), str):
                    tools.add(block["id"])
                else:
                    unnamed_tools += 1  # no id to tell a repeat by: each such block counts
    if not responses:
        return None
    # Only the ids the responses themselves name: "unknown" stands for none and is no model.
    named = Counter(model for model in responses._models.values() if MODEL_ID.fullmatch(model))
    return {"responses": min(len(responses), MAX_COUNT),
            **{field: min(count, MAX_COUNT) for field, count in responses.tokens().items()},
            "tool_calls": min(len(tools) + unnamed_tools, MAX_COUNT),
            "model": max(named, key=named.__getitem__) if named else None,
            "duration_s": None if first is None else min(int(last - first), MAX_COUNT)}


def is_usage(value) -> bool:
    """Whether ``value`` is usage counters exactly as ``usage_of`` returns them: what a store
    holds a record to before it keeps or shows one."""
    if not isinstance(value, dict) or set(value) != set(USAGE_FIELDS):
        return False
    counts = [value[field] for field in COUNT_FIELDS]
    if value["duration_s"] is not None:
        counts.append(value["duration_s"])
    if any(isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= MAX_COUNT
           for count in counts):
        return False
    return value["model"] is None or (isinstance(value["model"], str)
                                      and MODEL_ID.fullmatch(value["model"]) is not None)
