"""Value forms of a day-map record and their validation.

A record carries identifiers, counters, times and digests only: no text a user or a model wrote,
no folder, no file name and no repository the user did not list as open. ``validate`` refuses any
other key or value, and its errors name the field, never the value.

A record carried into a later day (#916) has ``first`` null and the day's counters at zero.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import re

from src.thread_status import STATUSES

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
THREAD = re.compile(r"claude:" + UUID)
APP = re.compile(r"local_" + UUID)
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
DIGEST = re.compile(r"[0-9a-f]{16}")
#: The largest port: one above it names no repository, as ``urlsplit`` refuses it in a URL.
MAX_PORT = 65535
#: A port as the reader writes it, a number from 0 to ``MAX_PORT`` without leading zeros.
PORT = r"(?:0|[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])"
REPOSITORY = re.compile(r"[a-z0-9.-]+(?::" + PORT + r")?(?:/[a-z0-9_.-]+){2,}")
MODEL = re.compile(r"claude-[a-z0-9.-]{1,40}")
OTHER_MODEL = "other"
ENTRIES = ("desktop", "cli", "other")

#: The fields every record has, in the order the command line prints them.
FIELDS = ("thread", "app", "entry", "prompted", "status", "status_at", "workspace", "prs", "started_by",
          "continues", "first", "last", "prompts", "responses", "out_tokens", "models", "messages_from")


class InvalidRecord(ValueError):
    """A record that does not have the closed form; the message names the field only."""


def thread_id(session_id: str) -> str | None:
    """``claude:<uuid>`` for a Claude Code session id, or None for anything else."""
    value = "claude:" + session_id if isinstance(session_id, str) else ""
    return value if THREAD.fullmatch(value) else None


def app_id(value) -> str | None:
    """The desktop app's id ``local_<uuid>``, or None for anything else."""
    return value if isinstance(value, str) and APP.fullmatch(value) else None


def model_name(value) -> str:
    """A Claude model id as given, or ``other``."""
    return value if isinstance(value, str) and MODEL.fullmatch(value) else OTHER_MODEL


def repository(value) -> str | None:
    """``host[:port]/owner/name`` in lower case, or None when the value is not one (``PORT``)."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if REPOSITORY.fullmatch(value) else None


def digest(key: bytes, value: str) -> str:
    """The private digest: HMAC-SHA256 of ``value`` keyed with the installation's key, 16 hex characters."""
    return hmac.new(key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:16]


def private_place(key: bytes, repo: str) -> dict:
    return {"class": "private", "digest": digest(key, repo)}


def time_text(moment: datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SSZ`` in UTC, the year padded to four digits on every platform."""
    moment = moment.astimezone(timezone.utc)
    return (f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
            f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}Z")


def _fail(field: str) -> None:
    raise InvalidRecord(f"invalid day-map field: {field}")


def _counter(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _text(value, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def is_time(value) -> bool:
    """A time in the record's form that is also a real date and time."""
    return _time(value)


def _time(value) -> bool:
    """A time in the record's form that is also a real date and time."""
    if not _text(value, TIME):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _place(value, field: str, extra=()) -> None:
    """An open repository or a private digest, plus the keys ``extra`` names."""
    if not isinstance(value, dict):
        _fail(field)
    kind = value.get("class")
    if kind == "open":
        keys, ok = {"class", "repo", *extra}, _text(value.get("repo"), REPOSITORY)
    elif kind == "private":
        keys, ok = {"class", "digest", *extra}, _text(value.get("digest"), DIGEST)
    else:
        keys, ok = set(), False
    if not ok or set(value) != keys:
        _fail(field)


def validate(record) -> dict:
    """``record`` itself when it has exactly the closed form, else ``InvalidRecord`` naming a field."""
    if not isinstance(record, dict):
        _fail("record")
    for key in record:
        if key not in FIELDS:
            _fail("unknown key")
    for key in FIELDS:
        if key not in record:
            _fail(key)
    checks = {
        "thread": _text(record["thread"], THREAD),
        "app": record["app"] is None or _text(record["app"], APP),
        "entry": record["entry"] in ENTRIES,
        "prompted": isinstance(record["prompted"], bool),
        "status": record["status"] is None or (isinstance(record["status"], str) and record["status"] in STATUSES),
        "status_at": record["status_at"] is None or _time(record["status_at"]),
        "started_by": record["started_by"] is None or _text(record["started_by"], THREAD),
        "continues": record["continues"] is None or _text(record["continues"], THREAD),
        "first": record["first"] is None or _time(record["first"]),
        "last": _time(record["last"]),
        "prompts": _counter(record["prompts"]),
        "responses": _counter(record["responses"]),
        "out_tokens": _counter(record["out_tokens"]),
        "models": isinstance(record["models"], list) and all(
            value == OTHER_MODEL or _text(value, MODEL) for value in record["models"]),
        "messages_from": isinstance(record["messages_from"], dict) and all(
            _text(key, APP) and _counter(count) for key, count in record["messages_from"].items()),
        "prs": isinstance(record["prs"], list),
    }
    for field, ok in checks.items():
        if not ok:
            _fail(field)
    if record["first"] is None and (record["prompts"] or record["responses"] or record["out_tokens"]
                                    or record["models"] or record["messages_from"]):
        _fail("first")
    if record["workspace"] is not None:
        _place(record["workspace"], "workspace")
    for pr in record["prs"]:
        _place(pr, "prs", extra=("number",))
        if not _counter(pr["number"]):
            _fail("prs")
    return record
