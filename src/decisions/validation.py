"""What a decision may hold and what an operation may ask, checked before anything is written.

Every caller field has one normaliser here. The writer stores only what a normaliser returned, and
the fold (``fold.py``) holds a stored value to the same rule by normalising it again: a value that
does not come back unchanged is a line no writer wrote, and it is skipped. A refusal names the field
and the code and never repeats the caller's own text.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import re

from src.safe_store import StoreError

FORMAT_VERSION = 1
# One tool call; the import command takes a larger array in one write.
MAX_OPS = 50
IMPORT_MAX_OPS = 1_000
KEY = re.compile(r"[a-z0-9._:/-]{1,120}")
ID = re.compile(r"[0-9a-f]{16}")
EVENT_ID = re.compile(r"[0-9a-f]{12}")
OPTION_KEY = re.compile(r"[a-z0-9-]{1,16}")
# The time every event is stamped with, and the only form a stored time takes.
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# Plain text keeps tabs and line breaks; every other control character is refused.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# A link is never followed by the store, but the page makes an anchor of it: whitespace, quotes,
# angle brackets and backslashes are refused, so a stored URL needs no escaping anywhere.
URL_REFUSED = re.compile(r'[\s"<>\\\x00-\x1f\x7f-\x9f]')
LINK_SCHEMES = ("https://", "claude://")

TITLE_MAX = 160
QUESTION_MAX = 4_000
CONTEXT_MAX = 4_000
OPTIONS_MAX = 8
OPTION_LABEL_MAX = 200
OPTION_DETAIL_MAX = 1_000
RECOMMENDATION_MAX = 1_000
RECOMMENDED_BY_MAX = 80
GROUP_MAX = 80
BLOCKS_MAX = 20
BLOCK_MAX = 200
DEPENDS_MAX = 20
LINKS_MAX = 20
LINK_LABEL_MAX = 120
URL_MAX = 500
SOURCE_KEYS = ("thread", "agent", "flow")
SOURCE_MAX = 80
REASON_MAX = 500
ANSWER_TEXT_MAX = 2_000
QUOTE_MAX = 1_000
RECORDED_BY_MAX = 80
COMMENT_MAX = 2_000
DEFER_MAX_SECONDS = 90 * 24 * 3600

PRIORITIES = ("now", "soon", "later")
STATUSES = ("open", "answered", "deferred", "withdrawn")
# What an agent asks through decision_update and the import command, and what only the user does,
# through the Decisions tab of the web UI.
AGENT_OPS = ("ask", "withdraw", "answer_from_chat")
UI_OPS = ("answer", "defer", "comment", "reopen", "accept_recommended")
FIELDS = ("title", "question", "context", "options", "recommended", "recommendation", "recommended_by",
          "group", "priority", "blocks", "depends_on", "links", "source")
# A new decision's fields where an ask leaves them out; title and question have no default.
DEFAULTS = {"context": "", "options": [], "recommended": None, "recommendation": "", "recommended_by": "",
            "group": "", "priority": "soon", "blocks": [], "depends_on": [], "links": [], "source": {}}

# The one error type of the queue; codes tell the cases apart.
DecisionError = StoreError


def refuse(code: str, message: str) -> DecisionError:
    return DecisionError(code, message)


def decision_id(key: str) -> str:
    """The first 16 hexadecimal characters of the SHA-256 of a normalised key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def is_stamp(value: object) -> bool:
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        return False
    try:
        seconds(value)
    except (ValueError, OverflowError, OSError):
        return False
    return True


# --- text ---------------------------------------------------------------------------------------


def _not_text(where: str, limit: int, required: bool) -> DecisionError:
    if required:
        return refuse("invalid_request", f"{where} is required text of 1 to {limit} characters")
    return refuse("invalid_request", f"{where} is text of at most {limit} characters")


def _checked(where: str, value: str, limit: int, required: bool) -> str:
    if required and not value:
        raise _not_text(where, limit, required)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise refuse("invalid_request", f"{where} holds a character UTF-8 cannot encode") from None
    if CONTROL.search(value):
        raise refuse("invalid_request", f"{where} holds a control character")
    if len(value) > limit:
        raise refuse("invalid_request", f"{where} is {len(value)} characters; at most {limit}")
    return value


def line(where: str, value: object, limit: int, *, required: bool = False) -> str:
    """One line: every run of whitespace, line breaks included, becomes one space."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _not_text(where, limit, required)
    return _checked(where, " ".join(value.split()), limit, required)


def text(where: str, value: object, limit: int, *, required: bool = False) -> str:
    """Plain text whose line breaks are kept; only the whole text is trimmed."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _not_text(where, limit, required)
    return _checked(where, value.replace("\r\n", "\n").replace("\r", "\n").strip(), limit, required)


def key(where: str, value: object) -> str:
    """A decision key, trimmed and lower-cased."""
    found = value.strip().lower() if isinstance(value, str) else None
    if found is None or not KEY.fullmatch(found):
        raise refuse("invalid_request", f"{where} is 1 to 120 characters of a-z, 0-9 and . _ : / -")
    return found


def option_key(where: str, value: object) -> str:
    found = value.strip().lower() if isinstance(value, str) else None
    if found is None or not OPTION_KEY.fullmatch(found):
        raise refuse("invalid_request", f"{where} is 1 to 16 characters of a-z, 0-9 and -")
    return found


def decision_ref(where: str, value: object) -> str:
    """A decision id as the web UI names it: 16 lowercase hexadecimal characters."""
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise refuse("invalid_request", f"{where} is a decision id of 16 lowercase hexadecimal characters")
    return value


def _unknown(where: str, value: dict, allowed) -> None:
    if set(value) - set(allowed):
        raise refuse("invalid_request", f"{where} has unknown fields; it takes {', '.join(allowed)}")


def _list(where: str, value: object, limit: int, what: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        raise refuse("invalid_request", f"{where} is a list of at most {limit} {what}")
    return value


# --- the question fields ------------------------------------------------------------------------


def options(where: str, value: object) -> list[dict]:
    found, seen = [], set()
    for index, item in enumerate(_list(where, value, OPTIONS_MAX, "options")):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise refuse("invalid_request", f"{at} is an object {{key, label, detail?}}")
        _unknown(at, item, ("key", "label", "detail"))
        option = {"key": option_key(f"{at}.key", item.get("key")),
                  "label": line(f"{at}.label", item.get("label"), OPTION_LABEL_MAX, required=True),
                  "detail": text(f"{at}.detail", item.get("detail"), OPTION_DETAIL_MAX)}
        if option["key"] in seen:
            raise refuse("invalid_request", f"{at}.key repeats another option's key")
        seen.add(option["key"])
        found.append(option)
    return found


def recommended(where: str, value: object) -> str | None:
    return None if value is None else option_key(where, value)


def priority(where: str, value: object) -> str:
    if value not in PRIORITIES:
        raise refuse("invalid_request", f"{where} is one of {', '.join(PRIORITIES)}")
    return value


def blocks(where: str, value: object) -> list[str]:
    return [line(f"{where}[{index}]", item, BLOCK_MAX, required=True)
            for index, item in enumerate(_list(where, value, BLOCKS_MAX, "items"))]


def depends_on(where: str, value: object) -> list[str]:
    found = [key(f"{where}[{index}]", item) for index, item in enumerate(_list(where, value, DEPENDS_MAX, "keys"))]
    if len(set(found)) != len(found):
        raise refuse("invalid_request", f"{where} names a decision twice")
    return found


def url(where: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise refuse("invalid_request", f"{where} is required text of 1 to {URL_MAX} characters")
    value = value.strip()
    if len(value) > URL_MAX:
        raise refuse("invalid_request", f"{where} is {len(value)} characters; at most {URL_MAX}")
    scheme = next((scheme for scheme in LINK_SCHEMES if value.startswith(scheme)), None)
    if scheme is None or len(value) == len(scheme) or URL_REFUSED.search(value):
        raise refuse("invalid_link", f"{where} starts with https:// or claude:// and holds no whitespace, "
                                     "control character, quote, angle bracket or backslash")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise refuse("invalid_link", f"{where} holds a character UTF-8 cannot encode") from None
    return value


def links(where: str, value: object) -> list[dict]:
    found = []
    for index, item in enumerate(_list(where, value, LINKS_MAX, "links")):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise refuse("invalid_request", f"{at} is an object {{label, url}}")
        _unknown(at, item, ("label", "url"))
        found.append({"label": line(f"{at}.label", item.get("label"), LINK_LABEL_MAX, required=True),
                      "url": url(f"{at}.url", item.get("url"))})
    return found


def source(where: str, value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise refuse("invalid_request", f"{where} is an object {{thread?, agent?, flow?}}")
    _unknown(where, value, SOURCE_KEYS)
    found = {name: line(f"{where}.{name}", value[name], SOURCE_MAX) for name in SOURCE_KEYS if name in value}
    return {name: item for name, item in found.items() if item}


NORMALISERS = {
    "title": lambda where, value: line(where, value, TITLE_MAX, required=True),
    "question": lambda where, value: text(where, value, QUESTION_MAX, required=True),
    "context": lambda where, value: text(where, value, CONTEXT_MAX),
    "options": options,
    "recommended": recommended,
    "recommendation": lambda where, value: text(where, value, RECOMMENDATION_MAX),
    "recommended_by": lambda where, value: line(where, value, RECOMMENDED_BY_MAX),
    "group": lambda where, value: line(where, value, GROUP_MAX),
    "priority": priority,
    "blocks": blocks,
    "depends_on": depends_on,
    "links": links,
    "source": source,
}


def question_fields(where: str, value: dict) -> dict:
    """The question fields an ask names, each normalised; the ones it leaves out are not set."""
    return {name: NORMALISERS[name](f"{where}.{name}", value[name]) for name in FIELDS if name in value}


def check_decision(where: str, decision_key: str, fields: dict) -> None:
    """The rules between fields of a whole decision: the recommended key names one of its options,
    and it depends on no decision twice nor on itself."""
    if fields["recommended"] is not None and fields["recommended"] not in {item["key"] for item in fields["options"]}:
        raise refuse("unknown_option", f"{where}.recommended names no option of this decision")
    if decision_key in fields["depends_on"]:
        raise refuse("invalid_request", f"{where}.depends_on names the decision itself")


# --- answers and times ----------------------------------------------------------------------------


def answer_parts(where: str, op: dict, *, chat: bool) -> dict:
    """An answer's option, text and, from the chat, the user's words and who recorded them."""
    found = {"option": recommended(f"{where}.option", op.get("option")),
             "text": text(f"{where}.text", op.get("text"), ANSWER_TEXT_MAX)}
    if found["option"] is None and not found["text"]:
        raise refuse("invalid_request", f"{where} needs an option of the decision or a non-empty text, or both")
    if chat:
        found["quote"] = text(f"{where}.quote", op.get("quote"), QUOTE_MAX, required=True)
        found["recorded_by"] = line(f"{where}.recorded_by", op.get("recorded_by"), RECORDED_BY_MAX, required=True)
    return found


def utc_time(where: str, value: object) -> int:
    """A UTC ISO time (Z or +00:00, fractions of a second dropped) as whole seconds."""
    message = f"{where} is a UTC time in ISO form, such as 2026-12-20T09:00:00Z"
    if not isinstance(value, str) or len(value) > 40:
        raise refuse("invalid_request", message)
    raw = value.strip()
    raw = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise refuse("invalid_request", message) from None
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise refuse("invalid_request", message)
    return int(parsed.timestamp())


def since_time(where: str, value: object) -> int:
    """A time to list answers from: ISO, with an offset or in UTC when it has none; a date is its
    first second."""
    message = f"{where} is an ISO time, such as 2026-12-01T00:00:00Z or 2026-12-01"
    if not isinstance(value, str) or len(value) > 40:
        raise refuse("invalid_request", message)
    raw = value.strip()
    raw = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise refuse("invalid_request", message) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def revision(where: str, value: object, *, required: bool) -> int | None:
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise refuse("invalid_request", f"{where} is the decision's revision, a whole number")
    return value


# --- operations -----------------------------------------------------------------------------------

_SHAPES = {
    "ask": ("op", "key", "revision", *FIELDS),
    "withdraw": ("op", "key", "reason", "revision"),
    "answer_from_chat": ("op", "key", "option", "text", "quote", "recorded_by", "revision"),
    "answer": ("op", "id", "option", "text", "revision"),
    "defer": ("op", "id", "until", "revision"),
    "comment": ("op", "id", "text", "revision"),
    "reopen": ("op", "id", "revision"),
    "accept_recommended": ("op", "id", "revision"),
}


def parse_op(op: object, where: str, origin: str) -> dict:
    """One operation, its shape checked and its fields normalised: what does not depend on the
    queue's state. ``origin`` is ``agent`` (decision_update, the import command) or ``ui`` (the
    web UI), and each takes only its own operations; an agent naming one of the user's is refused
    with ui_only."""
    if not isinstance(op, dict) or not isinstance(op.get("op"), str):
        raise refuse("invalid_request", f"{where} is an object whose op names the operation")
    name = op["op"]
    if origin == "agent":
        if name in UI_OPS:
            raise refuse("ui_only", f"{where}: {name} is the user's own action, taken in the Decisions tab "
                                    "of the web UI")
        if name not in AGENT_OPS:
            raise refuse("invalid_request", f"{where}.op is one of {', '.join(AGENT_OPS)}")
    elif name not in UI_OPS:
        raise refuse("invalid_request", f"{where}.op is one of {', '.join(UI_OPS)}")
    _unknown(where, op, _SHAPES[name])
    found: dict = {"op": name, "where": where}
    if origin == "agent":
        found["key"] = key(f"{where}.key", op.get("key"))
        found["revision"] = revision(f"{where}.revision", op.get("revision"), required=False)
    else:
        found["id"] = decision_ref(f"{where}.id", op.get("id"))
        found["revision"] = revision(f"{where}.revision", op.get("revision"), required=True)
    if name == "ask":
        found["fields"] = question_fields(where, op)
    elif name == "withdraw":
        found["reason"] = text(f"{where}.reason", op.get("reason"), REASON_MAX)
    elif name in ("answer_from_chat", "answer"):
        found.update(answer_parts(where, op, chat=name == "answer_from_chat"))
    elif name == "defer":
        found["until"] = utc_time(f"{where}.until", op.get("until"))
    elif name == "comment":
        found["text"] = text(f"{where}.text", op.get("text"), COMMENT_MAX, required=True)
    return found
