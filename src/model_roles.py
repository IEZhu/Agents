"""Verified model roles of one installation: ``<state directory>/models.json``.

The code keeps each role's working built-in model and the call profiles its consumer implements
(``ROLES``); the file keeps only roles that a lead agent verified against official provider
documentation, a check that found no newer model included, and confirmed retirements. A consumer
resolves a role once per prepared contract, task, run or document with ``choose``: an explicit
choice wins, then the role's record when it belongs to the consumer's scope, then the built-in
model. Programs only read the file. The lead agent of a trusted installation writes it with
``update``, ``retire`` and ``rollback`` after its documentation check, never during one.
docs/model-roles.md describes the file, the rule of the routing protocol and recovery.

Standard library only, apart from the state, lock and path helpers that the autodev runner already
imports, so the runner, the MCP server and standalone evals and OCR can all load it.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import threading
from urllib.parse import urlsplit

from src import runtime_paths
from src.daemon import state
from src.file_lock import file_lock

FILE_NAME = "models.json"
LOCK_NAME = ".models.json.lock"
SCHEMA_VERSION = 1
MAX_BYTES = 64 * 1024
MAX_ENTRIES = 64
# Small enough that a file with every role's largest valid record, its rates at most MAX_RATE, and
# this many of the largest valid retirements still fits in MAX_BYTES (tests/test_model_roles.py
# computes it).
MAX_RETIREMENTS = 64
FRESH_FOR = timedelta(days=30)
MAX_ROLLED_BACK = 8  # per record: the models a rollback holds back, newest last; a ninth rollback is refused
PRICE_UNIT = "usd_per_1m_tokens"
# The highest rate a price states, far above any tariff: it keeps a valid rate as the writer writes
# it within 23 characters (a float's repr), which the size bound of MAX_RETIREMENTS counts on.
MAX_RATE = 1_000_000
# The reason a rollback gives the model it rolled back: a later check keeps it a candidate.
ROLLED_BACK = "rolled back; applying it again needs the owner's decision"
# The check date of a built-in model that a record holds while no check ever confirmed it, after
# a rollback restored it or beside a candidate a check of another model recorded: the record then
# asks for a check (`needs_check`) instead of passing for fresh.
UNCHECKED = "1970-01-01T00:00:00Z"


@dataclass(frozen=True)
class Role:
    """What the code implements for one role.

    ``builtin`` is the working model when no record applies; ``profiles`` maps each call profile
    the consumer implements to the call modes an update must verify, the built-in's profile first;
    ``series`` is the stable series an automatic update stays in, a pattern whose group is the
    version (its first number the generation), or None when every change waits for the owner.
    """
    builtin: str
    profiles: Mapping[str, tuple[str, ...]]
    series: str | None
    paid: bool

    @property
    def profile(self) -> str:
        return next(iter(self.profiles))


_SOL, _LUNA = r"gpt-(\d+(?:\.\d+)*)-sol", r"gpt-(\d+(?:\.\d+)*)-luna"
_SONNET, _OPUS = r"claude-sonnet-(\d+(?:-\d{1,2})?)", r"claude-opus-(\d+(?:-\d{1,2})?)"

# Keyed provider.channel.purpose. A role names a programmatic default only; a model the user sets
# (a CLI flag, an environment variable, autodev.json) is an explicit choice and never a role.
ROLES: dict[str, Role] = {
    # Delegated workers launched from Codex (src/engine/model_tiers.py). The client's own catalog
    # comes first; the record replaces the built-in model when no catalog entry fits.
    "openai.codex.delegate.light": Role("gpt-6-luna", {"codex_medium": ("spawn",)}, _LUNA, paid=False),
    "openai.codex.delegate.standard": Role("gpt-6.2-sol", {"codex_medium": ("spawn",)}, _SOL, paid=False),
    # The autodev code review pass, which autodev.json names as policy:openai.codex.review.
    "openai.codex.review": Role("gpt-6.2-sol", {"codex_review": ("first", "followup")}, _SOL, paid=True),
    # Evals over the OpenAI API: answers and the agent picker; the pairwise judge and the A/B grader.
    "openai.direct.eval.responder": Role("gpt-6-luna", {"openai_responder_none": ("generation", "picker")},
                                         _LUNA, paid=True),
    "openai.direct.eval.judge": Role("gpt-6.2-sol", {"openai_judge_low": ("pairwise", "grader")}, _SOL, paid=True),
    # Anthropic: the evals keep their working models, with forced tool_choice for the pairwise judge
    # and the labeler (the A/B grader sends no tool); OCR reads pages.
    "anthropic.direct.eval.responder": Role("claude-sonnet-4-6", {"anthropic_messages": ("generation", "picker")},
                                            _SONNET, paid=True),
    "anthropic.direct.eval.judge": Role("claude-sonnet-4-6", {"anthropic_tool_judge": ("pairwise", "grader")},
                                        _SONNET, paid=True),
    "anthropic.direct.eval.labeler": Role("claude-opus-4-8", {"anthropic_tool_label": ("label",)}, _OPUS, paid=True),
    "anthropic.direct.ocr": Role("claude-sonnet-5-5", {"anthropic_vision": ("page",)}, _SONNET, paid=True),
}

# The model IDs each provider channel accepts in a record.
CHANNEL_IDS: dict[tuple[str, str], re.Pattern] = {
    ("openai", "direct"): re.compile(r"[a-z0-9][a-z0-9.-]{0,63}"),
    ("openai", "codex"): re.compile(r"[a-z0-9][a-z0-9.-]{0,63}"),
    ("anthropic", "direct"): re.compile(r"claude-[a-z0-9-]{1,57}"),
}
# The documentation hosts a record's source may name: an audit trail, never a destination.
DOC_HOSTS: dict[str, frozenset[str]] = {
    "openai": frozenset({"developers.openai.com", "platform.openai.com", "openai.com", "help.openai.com",
                         "learn.chatgpt.com"}),
    "anthropic": frozenset({"platform.claude.com", "docs.claude.com", "docs.anthropic.com", "anthropic.com",
                            "www.anthropic.com"}),
}
# An explicit model as consumers take it: a gateway ID may hold "/", a local tag ":".
_EXPLICIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_SCOPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_PATH = re.compile(r"/[A-Za-z0-9._~/%#-]{0,250}")
_REASON = re.compile(r"[^\x00-\x1f\x7f]{1,240}")
# The owner's decision a record keeps: who decided and their words, quoted, each one line of at
# most these many bytes as the file stores them, so that every role's largest record still fits
# beside MAX_RETIREMENTS retirements (tests/test_model_roles.py computes it).
APPROVER_BYTES, DECISION_BYTES = 80, 400
_LINE = re.compile(r"[^\x00-\x1f\x7f]+")
_KEY_LIKE = re.compile(r"(?i)(?<![A-Za-z0-9])sk[-_][A-Za-z0-9_-]{8,}")
_APPROVAL_FIELDS = {"approved_by", "decision", "approved_at"}
_RECORD_FIELDS = {"model", "profile", "scope", "checked_at", "source", "candidate", "available_at", "price", "previous",
                  "rolled_back", "approval"}
_REQUIRED = {"model", "profile", "scope", "checked_at", "source"}

_local_retirements: dict[tuple[str, str, str, str], dict] = {}
_local_lock = threading.Lock()


class RoleError(ValueError):
    """The choice of a role stops: its constraints cannot be established, or the model it would
    run is retired. The message says why and what restores the choice."""


class UnboundError(ValueError):
    """No trusted state directory can be named: ``AGENTS_SERVICE_DIR`` is not absolute, or no
    installation can be found."""


# --- trusted roots -------------------------------------------------------------------------------

# Where install.sh clones the installation when AGENTS_HOME names no other place (src/uninstall.py
# looks there too), and the marker in which the installation's shared service records its state
# directory (src/daemon/control.py writes it, src/startup.py reads it).
INSTALLER_DIR = ".agents-core"
SERVICE_MARKER = ("data", ".shared-service.json")


def installation_state_dir(environ: Mapping[str, str] | None = None, installation=None) -> Path:
    """The state directory that holds this installation's one ``models.json``, from any checkout.

    ``AGENTS_SERVICE_DIR`` comes first and must be absolute: it is checked while its raw text is
    still visible, before ``resolve``, so a relative value cannot follow the working directory.
    Otherwise the installation is found, never derived from a checkout that is not one: the
    running tree (``installation``, by default ``runtime_paths.installation_root``) when it is an
    installation, that is when its shared service points back at it or it is the installer's
    directory ``~/.agents-core``; else that installer's directory when it holds a checkout. Its
    state directory is the one its shared service records, else the daemon's default for it.
    Nothing here reads the working directory or a project, and nothing is created.
    ``UnboundError`` when no installation can be found.
    """
    environ = os.environ if environ is None else environ
    raw = environ.get("AGENTS_SERVICE_DIR")
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise UnboundError(f"AGENTS_SERVICE_DIR must be an absolute path, not {raw!r}")
        return path.resolve()
    running = Path(installation) if installation is not None else runtime_paths.installation_root()
    if not running.is_absolute():
        raise UnboundError(f"an installation is named by its absolute path, not {str(running)!r}")
    installer = Path.home() / INSTALLER_DIR
    if (service := _service_dir(running)) is not None:
        return service
    if _same(running, installer):
        return state.default_state_dir(running)
    if _checkout(installer):
        return _service_dir(installer) or state.default_state_dir(installer)
    raise UnboundError(f"no installation found: {running} is not one and ~/{INSTALLER_DIR} holds none; set "
                       "AGENTS_SERVICE_DIR to the installation's state directory")


def standalone_root(environ: Mapping[str, str] | None = None, installation=None) -> Path | None:
    """The state directory for a standalone eval or OCR run, or None when it is bound to no installation.

    Call it before the run loads a project ``.env``, and keep the result: a path set there later
    cannot redirect a write. None (a relative ``AGENTS_SERVICE_DIR``, no installation found, or no
    state directory of it yet) means built-in values and no writes anywhere.
    """
    try:
        root = installation_state_dir(environ, installation)
    except UnboundError:
        return None
    return root if root.is_dir() else None


def _service_dir(installation: Path) -> Path | None:
    """The absolute state directory the installation's shared service records, when that service's
    ``service.json`` names this installation as its own (as `src.startup` checks it); else None."""
    try:
        marker = json.loads(installation.joinpath(*SERVICE_MARKER).read_text(encoding="utf-8"))
        directory = Path(marker["directory"])
        if not directory.is_absolute():  # never read relative to the working directory
            return None
        owner = Path(json.loads((directory / "service.json").read_text(encoding="utf-8"))["installation"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return directory.resolve() if owner.is_absolute() and _same(owner, installation) else None


def _same(first: Path, second: Path) -> bool:
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def _checkout(path: Path) -> bool:
    """An Agents-Core checkout, as `src.uninstall.is_checkout` tells one."""
    return (path / ".git").exists() and (path / "scripts/init_repo.sh").is_file() and (path / "src/server.py").is_file()


# The record in which a shared service names the installation it serves (src/daemon/control.py).
SERVICE_RECORD = "service.json"


def writer_refusal(root: Path | str, running: Path | str | None = None) -> str | None:
    """Why the code of this process may not write the ``models.json`` under ``root``; None when it may.

    Every reader of an installation's file runs that installation's code: its daemon, its autodev
    runner, and the evals and OCR started from it. The reader refuses any field, top-level key or
    schema_version its own code does not know, so only that code writes the file, never a clone or
    a worktree whose code may differ. The owner is the installation the state directory's shared
    service records (``service.json``), else the installation whose default state directory it is:
    the running tree's or ``~/.agents-core``'s. A directory no installation claims, such as a
    temporary ``AGENTS_SERVICE_DIR``, is read by no installation's daemon or runner, and may be
    written. ``running`` is the code of this process (``runtime_paths.runtime_root``).
    """
    root = Path(root)
    running = Path(running) if running is not None else runtime_paths.runtime_root()
    try:
        record = json.loads((root / SERVICE_RECORD).read_text(encoding="utf-8"))
    except FileNotFoundError:
        record = None
    except (OSError, ValueError) as error:
        return (f"the shared service's {SERVICE_RECORD} in {root} cannot be read ({error}), so its installation "
                "is unknown")
    if record is not None:
        owner = record.get("installation") if isinstance(record, dict) else None
        if not isinstance(owner, str) or not Path(owner).is_absolute():
            return f"the shared service's {SERVICE_RECORD} in {root} names no installation by its absolute path"
        owner = Path(owner)
    else:
        owner = next((tree for tree in (running, Path.home() / INSTALLER_DIR)
                      if _same(state.default_state_dir(tree), root)), None)
        if owner is None:
            return None
    if _same(owner, running):
        return None
    return (f"the state directory {root} belongs to the installation in {owner}, whose code every reader of "
            f"{FILE_NAME} runs, but this process runs the code in {running}: run the writer in {owner} with its "
            "Python")


# --- reading -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Snapshot:
    """``models.json`` as read once. ``state``: unbound (no trusted root), missing, read or damaged."""
    root: Path | None
    state: str
    entries: Mapping[str, dict] = field(default_factory=dict)  # usable records, by role
    problems: Mapping[str, str] = field(default_factory=dict)  # why a role's record or retirements are unusable
    retirements: Mapping[tuple[str, str, str], dict] = field(default_factory=dict)  # (provider, channel, model)
    document: dict | None = None  # the parsed file, kept as it is by a writer apart from its own change
    error: str | None = None  # why the whole file is unusable


def load(root: Path | str | None) -> Snapshot:
    """Read ``models.json`` under ``root``; reading creates nothing and changes no permissions.

    A missing file means built-in values. A file that cannot be read or fails the checks of its
    version, size, keys and types is damaged, never missing; a record or retirement that fails its
    own checks leaves the other roles usable and is named in ``problems``.
    """
    if root is None:
        return Snapshot(None, "unbound")
    root = Path(root)
    try:
        raw = _read(root / FILE_NAME)
    except FileNotFoundError:
        return Snapshot(root, "missing")
    except (OSError, ValueError) as error:
        return Snapshot(root, "damaged", error=f"{FILE_NAME} cannot be read: {error}")
    try:
        document = _parse(raw)
        entries, problems, retirements = _validate(document)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        return Snapshot(root, "damaged", error=f"{FILE_NAME} is damaged: {error}")
    return Snapshot(root, "read", entries, problems, retirements, document)


# The most digits of an integer the reader converts: Python converts that many in every process,
# however low it sets its limit (sys.int_info.str_digits_check_threshold), and by default refuses
# more than 4,300. A longer integer reads as the float it spells, an infinity, as a float literal
# beyond a float's range does: no rate is one, so its record is unusable and the file is not damaged.
_INT_DIGITS = 640


def _parse(data: bytes):
    """The file's JSON as the reader and the writer's check parse it (``load``, ``_refusal``)."""
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant,
                      parse_int=_integer)


def _integer(text: str) -> int | float:
    return int(text) if len(text.lstrip("-")) <= _INT_DIGITS else float(text)


def _read(path: Path) -> bytes:
    """The file's bytes, refusing a link, a non-regular file and more than ``MAX_BYTES``."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and path.is_symlink():  # Windows has no O_NOFOLLOW
        raise ValueError("it is a symbolic link")
    try:
        fd = os.open(path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError("it is a symbolic link") from None
        raise
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("it is not a regular file")
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"it is larger than {MAX_BYTES} bytes")
    return data


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"the key {key!r} appears twice")
        seen.add(key)
    return dict(pairs)


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not a JSON number")


def _validate(document) -> tuple[dict, dict, dict]:
    if not isinstance(document, dict):
        raise ValueError("the top level must be an object")
    if set(document) != {"schema_version", "entries", "retirements"}:
        raise ValueError("the top level holds exactly schema_version, entries and retirements")
    version = document["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(f"schema_version {version!r} is not supported; this installation reads {SCHEMA_VERSION}")
    entries, retirements = document["entries"], document["retirements"]
    if not isinstance(entries, dict) or not isinstance(retirements, dict):
        raise ValueError("entries and retirements must be objects")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"more than {MAX_ENTRIES} entries")
    usable, problems = {}, {}
    for key, value in entries.items():
        try:
            usable[key] = _record(key, value)
        except ValueError as error:
            problems[key] = f"the record of {key} is unusable: {error}"
    retired = {}
    for provider, channels in retirements.items():
        if not isinstance(channels, dict):
            _unusable(problems, f"{provider}.", f"the retirements of {provider} are unusable: it must be an object")
            continue
        for channel, models in channels.items():
            try:
                found, errors = _retirements(provider, channel, models)
            except ValueError as error:
                _unusable(problems, f"{provider}.{channel}.",
                          f"the retirements of {provider}.{channel} are unusable: {error}")
                continue
            # A damaged retirement never hides its valid siblings: they still forbid their models,
            # while the channel's constraints are incomplete and its automatic choices stop.
            retired.update(found)
            if errors:
                _unusable(problems, f"{provider}.{channel}.",
                          f"the retirements of {provider}.{channel} are incomplete, {len(errors)} of "
                          f"{len(errors) + len(found)} unusable: {errors[0]}")
    if len(retired) > MAX_RETIREMENTS:
        raise ValueError(f"more than {MAX_RETIREMENTS} retirements")
    return usable, problems, retired


def _unusable(problems: dict, prefix: str, message: str) -> None:
    """Retirements that cannot be read leave every role of their provider (channel) without constraints."""
    problems.update({key: message for key in ROLES if key.startswith(prefix)})
    problems.setdefault("retirements." + prefix.rstrip("."), message)


def _fields(value, required: set[str], allowed: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ValueError("it must be an object")
    if missing := required - set(value):
        raise ValueError(f"it lacks {', '.join(sorted(missing))}")
    if unknown := set(value) - allowed:
        raise ValueError(f"it holds fields no code reads: {', '.join(sorted(unknown))}")
    return value


def _record(key: str, value) -> dict:
    role = ROLES.get(key)
    if role is None:
        raise ValueError("this installation's code has no such role")
    provider, channel = provider_channel(key)
    _fields(value, _REQUIRED, _RECORD_FIELDS)
    model_id(value["model"], provider, channel)
    # A list or an object is no key of role.profiles: the membership test would raise TypeError.
    if not isinstance(value["profile"], str) or value["profile"] not in role.profiles:
        raise ValueError(f"profile {value['profile']!r} is not one the code implements for it")
    _scope(value["scope"])
    parse_time(value["checked_at"])
    _source(value["source"], provider)
    if (candidate := value.get("candidate")) is not None:
        _fields(candidate, {"model", "reason"}, {"model", "reason"})
        model_id(candidate["model"], provider, channel)
        _reason(candidate["reason"])
    if value.get("available_at") is not None:
        parse_time(value["available_at"])
    if value.get("price") is not None:
        price(value["price"])
    if (previous := value.get("previous")) is not None:
        _fields(previous, {"model", "profile", "checked_at", "source"}, {"model", "profile", "checked_at", "source"})
        model_id(previous["model"], provider, channel)
        if not isinstance(previous["profile"], str) or previous["profile"] not in role.profiles:
            raise ValueError(f"the previous profile {previous['profile']!r} is not one the code implements")
        parse_time(previous["checked_at"])
        _source(previous["source"], provider)
    if (held := value.get("rolled_back")) is not None:
        if not isinstance(held, list) or len(held) > MAX_ROLLED_BACK or len(set(map(str, held))) != len(held):
            raise ValueError(f"rolled_back is a list of at most {MAX_ROLLED_BACK} different model IDs")
        for model in held:
            model_id(model, provider, channel)
    if (approval := value.get("approval")) is not None:
        _fields(approval, _APPROVAL_FIELDS, _APPROVAL_FIELDS)
        approval_text(approval["approved_by"], approval["decision"])
        parse_time(approval["approved_at"])
    return value


def approval_text(approved_by, decision) -> tuple[str, str]:
    """The owner's decision as a record keeps it, stripped: who decided and their words, quoted,
    each one line of at most ``APPROVER_BYTES`` and ``DECISION_BYTES`` as stored; never a key."""
    found = []
    for name, text, limit, what in (("approved_by", approved_by, APPROVER_BYTES, "names who decided"),
                                    ("decision", decision, DECISION_BYTES, "quotes the owner's words")):
        text = text.strip() if isinstance(text, str) else ""
        if not _LINE.fullmatch(text) or len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2 > limit:
            raise ValueError(f"{name} {what}, in one line of at most {limit} bytes")
        if _KEY_LIKE.search(text):
            raise ValueError(f"{name} holds something like a key, which an approval never holds")
        found.append(text)
    return found[0], found[1]


def _retirements(provider, channel, models) -> tuple[dict, list[str]]:
    """The valid retirements of one provider channel, and why each of the others is unusable.

    ``ValueError`` when the channel itself cannot be read: no code reads it, or it is no mapping.
    """
    if (provider, channel) not in CHANNEL_IDS:
        raise ValueError("no code reads this provider channel")
    if not isinstance(models, dict):
        raise ValueError("it must map model IDs to retirements")
    found, errors = {}, []
    for model, value in models.items():
        try:
            model_id(model, provider, channel)
            _fields(value, {"retires_at", "source", "checked_at"}, {"retires_at", "source", "checked_at"})
            parse_time(value["retires_at"])
            parse_time(value["checked_at"])
            _source(value["source"], provider)
        except ValueError as error:
            errors.append(f"the retirement of {model[:80]!r}: {error}")
            continue
        found[(provider, channel, model)] = value
    return found, errors


def provider_channel(role: str) -> tuple[str, str]:
    provider, channel, _ = role.split(".", 2)
    return provider, channel


def model_id(value, provider: str, channel: str) -> str:
    pattern = CHANNEL_IDS.get((provider, channel))
    if pattern is None:
        raise ValueError(f"no code reads the channel {provider}.{channel}")
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{value!r} is not a model ID of {provider}.{channel}")
    return value


def _scope(value) -> str:
    if not isinstance(value, str) or not _SCOPE.fullmatch(value) or value.lower().startswith(("sk-", "sk_")):
        raise ValueError("scope must be a short identifier of the access, never a secret or an address")
    return value


def valid_scope(value) -> bool:
    """Whether a record may name ``value`` as its scope."""
    try:
        _scope(value)
    except ValueError:
        return False
    return True


def opaque_scope(kind: str, identifier: str) -> str:
    """A scope for a non-secret ``identifier`` of an access that may not appear in the file itself, such
    as a path or a name with spaces: ``kind``, a dash and the first 12 hex digits of its SHA-256."""
    return _scope(f"{kind}-{hashlib.sha256(identifier.encode('utf-8')).hexdigest()[:12]}")


def _source(value, provider: str) -> str:
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError("source must be an https address of the provider's documentation")
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.hostname not in DOC_HOSTS.get(provider, ()) or parts.username
            or parts.password or parts.port or parts.netloc != parts.hostname or parts.query
            or not _PATH.fullmatch(parts.path + ("#" + parts.fragment if parts.fragment else ""))):
        raise ValueError(f"source {value!r} is not a page of {provider}'s official documentation")
    return value


def _reason(value) -> str:
    if not isinstance(value, str) or not _REASON.fullmatch(value):
        raise ValueError("a reason is one line of at most 240 characters")
    return value


def parse_time(value) -> datetime:
    """A UTC time as the file writes it, ``2026-12-15T12:00:00Z``."""
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise ValueError(f"{value!r} is not a UTC time such as 2026-12-15T12:00:00Z")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def stamp(moment: datetime) -> str:
    return _aware(moment).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("a time must carry its time zone")
    return moment


def _now(now: datetime | None) -> datetime:
    return datetime.now(timezone.utc) if now is None else _aware(now)


# The rates a price may state beside input and output, named as the evals' price table names them
# (evals/runners/_providers.py): cached input and cache writes.
CACHE_RATES = ("cache_read", "cache_creation")


@dataclass(frozen=True)
class Price:
    """A confirmed price in US dollars per million tokens: input and output, and the cache rates
    (``CACHE_RATES``) where the documentation states them, None where it does not."""
    input: float
    output: float
    cache_read: float | None = None
    cache_creation: float | None = None

    def rises_over(self, other: Price) -> bool:
        """Whether a rate both prices state is higher here; a rate only one states compares nothing."""
        pairs = [(self.input, other.input), (self.output, other.output),
                 *((getattr(self, rate), getattr(other, rate)) for rate in CACHE_RATES)]
        return any(mine is not None and theirs is not None and mine > theirs for mine, theirs in pairs)


def price(value) -> Price:
    _fields(value, {"input", "output", "unit", "checked_at"}, {"input", "output", "unit", "checked_at", *CACHE_RATES})
    if value["unit"] != PRICE_UNIT:
        raise ValueError(f"a price is in {PRICE_UNIT}")
    parse_time(value["checked_at"])
    rates = {name: value.get(name) for name in CACHE_RATES}  # absent or null: not stated
    return Price(_rate(value["input"]), _rate(value["output"]),
                 **{name: None if number is None else _rate(number) for name, number in rates.items()})


def _rate(number) -> float:
    """One rate of a price as a float: a number from 0 to ``MAX_RATE``, else ``ValueError``.

    The reader and the writer share it. The bounds are compared before the conversion: an integer
    compares exactly, so one too large for a float, which JSON may hold (10**309), is refused here
    instead of raising ``OverflowError``, and NaN fails both comparisons.
    """
    if isinstance(number, bool) or not isinstance(number, (int, float)) or not 0 <= number <= MAX_RATE:
        raise ValueError(f"a price is a finite number at least 0 and at most {MAX_RATE} USD per 1M tokens")
    return float(number)


def retired(snapshot: Snapshot, provider: str, channel: str, now: datetime | None = None) -> dict[str, str]:
    """The exact IDs of ``provider``.``channel`` retired by ``now``, each with its date: the file's
    retirements and those this process confirmed but may not have written."""
    now = _now(now)
    found = _recorded(snapshot, provider, channel, now)
    if snapshot.root is not None:
        with _local_lock:
            local = [(key[3], value["retires_at"]) for key, value in _local_retirements.items()
                     if key[:3] == (_root_key(snapshot.root), provider, channel)]
        found.update((model, date) for model, date in local if parse_time(date) <= now)
    return found


def _recorded(snapshot: Snapshot, provider: str, channel: str, now: datetime) -> dict[str, str]:
    """The exact IDs of ``provider``.``channel`` that the file itself retires by ``now``, with their dates."""
    return {model: value["retires_at"] for (p, c, model), value in snapshot.retirements.items()
            if (p, c) == (provider, channel) and parse_time(value["retires_at"]) <= now}


def retirements_problem(snapshot: Snapshot, provider: str, channel: str) -> str | None:
    """Why the retirements of ``provider``.``channel`` cannot be established (the file is damaged or
    their block cannot be read), or None. A damaged record of a role is not such a reason."""
    return (snapshot.error or snapshot.problems.get(f"retirements.{provider}.{channel}")
            or snapshot.problems.get(f"retirements.{provider}"))


def _root_key(root: Path | str) -> str:
    return os.path.normcase(os.path.abspath(root))


# --- choosing ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Choice:
    """The model a role runs for one contract, task, run or document: fix it once and keep it.

    ``source``: explicit (the user's choice), models.json (the role's record) or built-in.
    ``note`` says why a record did not apply, which candidate waits, or how old the record is.
    ``approval`` is the owner's decision that applied the record's model, as the record keeps it
    (who decided, their words and when), for the reports that show the choice.
    """
    role: str
    model: str
    profile: str
    source: str
    note: str | None = None
    approval: dict | None = None


# What a stopped choice tells a caller that names no route of its own (``choose``'s ``route``).
EXPLICIT_ROUTE = "an explicit model still works"


def choose(role: str, *, scope: str | None, root: Path | str | None = None, snapshot: Snapshot | None = None,
           explicit: str | None = None, now: datetime | None = None, route: str = EXPLICIT_ROUTE) -> Choice:
    """The model of ``role`` for one consumer in ``scope``, read afresh unless ``snapshot`` is given.

    An explicit model wins and is never replaced; a retired one is an error. Otherwise the role's
    record applies when it belongs to ``scope`` and its model is not retired; a record of another
    or an unknown scope leaves its model a candidate here. Without one the built-in model applies.
    A damaged file or record stops the automatic choice (``RoleError``); other roles keep working.
    ``route`` is how this consumer chooses explicitly (a flag, a variable, a field), which the error
    of a stopped choice names; a consumer that takes no explicit model says so there.
    """
    spec = _role(role)
    snapshot = load(root) if snapshot is None else snapshot
    now = _now(now)
    provider, channel = provider_channel(role)
    gone = retired(snapshot, provider, channel, now)
    record = snapshot.entries.get(role)
    if explicit is not None:
        if not isinstance(explicit, str) or not _EXPLICIT.fullmatch(explicit.strip()):
            raise RoleError(f"{explicit!r} is not a model name the consumers of {role} take")
        explicit = explicit.strip()
        if explicit in gone:
            raise RoleError(f"{explicit} was retired on {gone[explicit]}: choose another model for {role}")
        problem = snapshot.error or snapshot.problems.get(role)
        profile = record["profile"] if record is not None and record["model"] == explicit else spec.profile
        return Choice(role, explicit, profile, "explicit", f"retirements unchecked: {problem}" if problem else None)
    if snapshot.state == "damaged":
        raise RoleError(f"{snapshot.error}. The automatic choice of {role} stops until the file is repaired, "
                        f"keeping its retirements (docs/model-roles.md, Recovery); {route}")
    if role in snapshot.problems:
        raise RoleError(f"{snapshot.problems[role]}. Its automatic choice stops; {route}")
    notes = []
    if record is not None:
        if scope is None or record["scope"] != scope:
            notes.append(f"the record verifies {record['model']} for scope {record['scope']}, not "
                         f"{'an unknown scope' if scope is None else scope}: here it stays a candidate")
        elif record["model"] in gone:
            notes.append(f"the record's {record['model']} was retired on {gone[record['model']]}")
        else:
            return Choice(role, record["model"], record["profile"], "models.json", _record_note(record, now),
                          record.get("approval"))
    if spec.builtin in gone:
        # A consumer without a scope takes no record, so only its explicit route replaces the model.
        writer = "update the role through the trusted writer; " if scope is not None else ""
        raise RoleError(f"the built-in {spec.builtin} of {role} was retired on {gone[spec.builtin]}: {writer}{route}")
    return Choice(role, spec.builtin, spec.profile, "built-in", "; ".join(notes) or None)


def _record_note(record: dict, now: datetime) -> str | None:
    notes = []
    age = now - parse_time(record["checked_at"])
    if record["checked_at"] == UNCHECKED:
        notes.append("not checked: no check has confirmed it")
    elif age >= FRESH_FOR:
        notes.append(f"checked {age.days} days ago")
    if record.get("candidate"):
        notes.append(f"candidate {record['candidate']['model']}: {record['candidate']['reason']}")
    return "; ".join(notes) or None


# How `needs_check` answers for a consumer without a scope, which takes no record: only a
# retirement of its model binds it.
RETIREMENTS_ONLY = "retirements only"


def needs_check(role: str, *, scope: str | None, root: Path | str | None = None, snapshot: Snapshot | None = None,
                now: datetime | None = None, incompatible: bool = False) -> str | None:
    """Why the lead agent must verify ``role`` against the documentation now; None when its record holds.

    A record holds for 30 days (``FRESH_FOR``) from its check. ``incompatible`` reports a model
    compatibility error that contradicts the record. Age alone never blocks a choice: ``choose``
    keeps using a stale record until a check replaces it. A consumer without a scope never takes a
    record, so it is never told to verify one: the answer starts with ``RETIREMENTS_ONLY`` and asks
    only whether its model is retired.
    """
    _role(role)
    snapshot = load(root) if snapshot is None else snapshot
    now = _now(now)
    if snapshot.state == "unbound":
        return "no trusted installation here: the record can be neither read nor updated"
    if snapshot.state == "damaged":
        return snapshot.error
    if role in snapshot.problems:
        return snapshot.problems[role]
    if scope is None:
        signal = "a model compatibility error: " if incompatible else ""
        return (f"{signal}{RETIREMENTS_ONLY}: this consumer has no scope, so no record applies to it and none is "
                "verified for it; check only whether its model is retired (the provider's Deprecations page) "
                "and record a confirmed retirement with retire")
    if incompatible:
        return "a model compatibility error contradicts the record"
    record = snapshot.entries.get(role)
    if record is None:
        return "missing: no verified record"
    if record["scope"] != scope:
        return f"missing for this scope: the record belongs to {record['scope']}"
    checked = parse_time(record["checked_at"])
    if checked > now:
        return "the check date lies in the future"
    if record["checked_at"] == UNCHECKED:
        return (f"unverified: no check has confirmed {record['model']}, which a rollback restored or a check "
                "of another model recorded beside its candidate")
    if now - checked >= FRESH_FOR:
        return f"stale: checked {(now - checked).days} days ago"
    if record["model"] in retired(snapshot, *provider_channel(role), now):
        return f"{record['model']} is retired"
    return None


def _role(role: str) -> Role:
    try:
        return ROLES[role]
    except KeyError:
        raise ValueError(f"{role!r} is not a role of this installation's code") from None


# --- the trusted writer --------------------------------------------------------------------------

@dataclass(frozen=True)
class Check:
    """What the lead agent established from the provider's official pages for one role."""
    role: str
    scope: str
    model: str  # the model the documentation names for this role now
    source: str  # the official page that says so
    profile: str | None = None  # the profile that model needs; None keeps the one in use
    stable: bool = True  # a stable release, not a preview
    available: bool = False  # available to this scope by data the agent may already read
    modes: frozenset[str] = frozenset()  # the call modes verified for the model
    prices: Mapping[str, Price] = field(default_factory=dict)  # confirmed prices, by model
    explicit: bool = False  # an explicit choice pins this role where the check was made
    # The owner decided a change of generation, series, profile or price. It needs the decision as
    # text: who decided (approved_by) and their words, quoted (decision), which the record keeps
    # with the time and autodev status and its run report show. Nothing here proves that the owner
    # said it: binding approval to an act only the owner performs is not part of this module.
    approved: bool = False
    approved_by: str | None = None
    decision: str | None = None


@dataclass(frozen=True)
class Outcome:
    """What a write did.

    ``status``: written (read back under the lock), not_written (the old record holds),
    unconfirmed (the new record is visible, its durability unconfirmed; nothing was rolled back)
    or unknown (the result cannot be determined: stop the dependent choice until the file is
    checked). ``message`` is what the lead agent reports.
    """
    status: str
    message: str
    record: dict | None = None
    reevaluated: bool = False


def update(root: Path | str, check: Check, *, base: Snapshot, now: datetime | None = None) -> Outcome:
    """Record ``check`` for its role under the inter-process lock, after the web check.

    ``base`` is the snapshot read before the check. The file is read again under the lock: another
    role's change since then is kept, and a change of the same role is decided again against what is
    there now. The model changes only inside the role's stable series and profile, to a stable,
    available, not retired, not more expensive model verified in every mode of its profile, when no
    explicit choice pins the role, or after the owner's decision (``approved`` with its text, which
    the record keeps as ``approval``); otherwise the role keeps its model and the newer one waits as
    the candidate. A successful check moves ``checked_at`` even when the model stays. A record of
    another scope is never replaced. A check that is not valid, a scope of None or an approval
    without the owner's words included, answers not_written.
    """
    try:
        spec = _check(check)
    except ValueError as error:
        reason = ("a consumer without a scope takes no record, only a retirement of its model (retire)"
                  if check.scope is None else str(error))
        return Outcome("not_written", f"the check of {check.role} is not valid: {reason}; the record was not updated")
    if now is not None:
        _aware(now)

    def change(current: Snapshot, document: dict) -> str | Outcome:
        if problem := current.problems.get(check.role):
            return _left_alone(problem)
        record = current.entries.get(check.role)
        if record is not None and record["scope"] != check.scope:
            return Outcome("not_written", f"the record of {check.role} belongs to scope {record['scope']} and was "
                                          f"not replaced: {check.scope} keeps its own value and {check.model} "
                                          "stays a candidate there")
        # The time is read once the lock is held: a retirement that took effect while the writer
        # waited for it binds this write.
        moment = _now(now)
        gone = retired(current, *provider_channel(check.role), moment)
        # The check read its prices before any change another writer made to this role meanwhile.
        changed = base.entries.get(check.role) != record
        new, message = _decide(spec, record, check, gone, moment, changed)
        if new is None:
            return Outcome("not_written", message)
        document["entries"][check.role] = new
        return message
    return _write(root, base, check.role, change)


def _hold_locally(key: tuple[str, str, str, str], entry: dict, now: datetime) -> str | None:
    """Put ``entry`` into this process's retirements unless the date already there has passed by ``now``
    and ``entry``'s is later, since a passed date this process knows never moves later. Returns the date
    kept instead, or None when ``entry`` holds."""
    with _local_lock:
        known = _local_retirements.get(key)
        if (known is not None and parse_time(known["retires_at"]) <= now
                and parse_time(entry["retires_at"]) > parse_time(known["retires_at"])):
            return known["retires_at"]
        _local_retirements[key] = dict(entry)
        return None


def retire(root: Path | str, provider: str, channel: str, model: str, *, retires_at: datetime, source: str,
           base: Snapshot, now: datetime | None = None) -> Outcome:
    """Record the confirmed retirement of one exact model ID on one provider channel.

    It holds in this process at once, whatever the write does; when the write fails the outcome
    warns that other processes do not know of it yet. Replacing a model never lifts its retirement,
    and a retirement whose date the file records as passed is never moved later: a rollback may
    have dropped a hold on its model since, which a later date would not bring back. Nor does a
    passed date this process knows, from an earlier retire or from the file, move later here: the
    model stays retired in this process whatever the write does, even when the file's entry becomes
    unusable, and the outcome says so.
    """
    model_id(model, provider, channel)
    _source(source, provider)
    value = {"retires_at": stamp(retires_at), "source": source, "checked_at": stamp(_now(now))}
    if root is None:
        return Outcome("not_written", "no trusted installation here: the retirement was not recorded anywhere")
    key = (_root_key(root), provider, channel, model)
    earlier = _hold_locally(key, value, _now(now))  # the passed date this process keeps instead, if any
    kept: list[dict] = []  # the passed retirement the file keeps, which binds every process already

    def change(current: Snapshot, document: dict) -> str | Outcome:
        if problem := retirements_problem(current, provider, channel):
            return _left_alone(problem)
        recorded = current.retirements.get((provider, channel, model))
        # A rollback drops a hold on a model the file retires (rollback), so once the recorded date has
        # passed, a later one could let a rolled-back model run again without the owner's decision. The
        # time is read under the lock, as a rollback reads it: a date that passed while retire waited counts.
        moment = _now(now)
        if (recorded is not None and parse_time(recorded["retires_at"]) <= moment
                and parse_time(value["retires_at"]) > parse_time(recorded["retires_at"])):
            kept.append(recorded)
            # This process takes the file's passed date too, unless it knows an earlier passed one.
            _hold_locally(key, recorded, moment)
            return Outcome("not_written", f"{model} on {provider}.{channel} retired on {recorded['retires_at']}, as "
                                          f"{FILE_NAME} records, so retire keeps that date: since it passed, a "
                                          f"rollback may have dropped a hold on {model}, which the later date "
                                          f"{value['retires_at']} would not bring back, and nothing was written. If "
                                          "the provider did move the date, the owner writes it into "
                                          f"{FILE_NAME} by hand in the same edit that adds {model} to the "
                                          "rolled_back of each role that must not run it again: between two saves, "
                                          "a rollback drops a hold added beside the passed date, and a check may "
                                          f"apply {model} beside a moved date without its hold")
        if recorded is None and len(current.retirements) >= MAX_RETIREMENTS:
            return Outcome("not_written", f"the file already holds {MAX_RETIREMENTS} retirements")
        document["retirements"].setdefault(provider, {}).setdefault(channel, {})[model] = value
        return f"{model} on {provider}.{channel} retires on {value['retires_at']}"
    outcome = _write(root, base, None, change)
    if earlier is not None and not kept:
        outcome = Outcome(outcome.status, f"{outcome.message}; this process keeps the passed date {earlier} it "
                                          f"already knew, so {model} stays retired here", outcome.record,
                          outcome.reevaluated)
    elif outcome.status != "written" and not kept:
        outcome = Outcome(outcome.status, f"{outcome.message}; the retirement holds in this process only: other "
                                          "processes do not know of it yet", outcome.record, outcome.reevaluated)
    return outcome


def rollback(root: Path | str, role: str, *, scope: str, base: Snapshot, now: datetime | None = None) -> Outcome:
    """Return one role to its previous allowed model and profile, keeping every retirement.

    The previous model is the record's ``previous``, or the built-in model when the record replaced
    it; a retired one is refused, and so is the model the record runs, since nothing would be rolled
    back. The rolled-back model joins the record's ``rolled_back`` and stays
    its candidate: no later check applies it again without the owner's decision
    (``Check.approved``), however many checks follow and whatever candidate they record. A record
    keeps at most ``MAX_ROLLED_BACK`` such holds, and a rollback that would need one more is refused
    rather than releasing one; a model the file records as retired takes no place, since no check
    applies it: a rollback neither keeps a hold on it nor adds one when it rolls back off it.
    """
    spec = _role(role)
    if now is not None:
        _aware(now)

    def change(current: Snapshot, document: dict) -> str | Outcome:
        if problem := current.problems.get(role):
            return _left_alone(problem)
        record = current.entries.get(role)
        if record is None or record["scope"] != scope:
            return Outcome("not_written", f"{role} has no record of scope {scope} to roll back")
        # No check ever confirmed a built-in model the record replaced: UNCHECKED makes needs_check
        # ask for one instead of passing the replaced record's date and page off as its own.
        previous = record.get("previous") or {"model": spec.builtin, "profile": spec.profile,
                                              "checked_at": UNCHECKED, "source": record["source"]}
        if previous["model"] == record["model"]:
            # Such a rollback would hold back the model it keeps and discard the record's evidence.
            return Outcome("not_written", f"{role} has nothing to roll back to: {record['model']}, which it "
                                          "runs, is also its previous model; nothing was written")
        # Read under the lock: a target retired while the rollback waited for it is refused.
        moment = _now(now)
        gone = retired(current, *provider_channel(role), moment)
        if previous["model"] in gone:
            return Outcome("not_written", f"{previous['model']} was retired on {gone[previous['model']]}: "
                                          f"{role} cannot roll back to it")
        # No check applies a retired model, so a hold on one the file retires binds nothing: it takes no
        # place and the new record drops it. A retirement this process alone knows, whose write failed,
        # ends no hold, since the processes that read the file would not know the model is retired.
        ended = _recorded(current, *provider_channel(role), moment)
        held = [model for model in record.get("rolled_back") or [] if model != record["model"] and model not in ended]
        # For the same reason the model rolled back is held, and takes a place, only while the file
        # does not retire it.
        holds = held if record["model"] in ended else [*held, record["model"]]
        if len(holds) > MAX_ROLLED_BACK:
            # Only the owner's decision ends a hold: a full list is never shortened to make room.
            return Outcome("not_written", f"{role} already holds {MAX_ROLLED_BACK} rolled-back models "
                                          f"({', '.join(held)}), the most a record keeps, and rolling back "
                                          f"{record['model']} would release one of them without the owner's "
                                          "decision, so nothing was written. The owner frees a place by applying "
                                          "a held model again (update with approved=True) or by removing it "
                                          f"from rolled_back in {FILE_NAME} by hand; meanwhile an explicit "
                                          f"model replaces {record['model']}")
        document["entries"][role] = {
            "model": previous["model"], "profile": previous["profile"], "scope": scope,
            "checked_at": previous["checked_at"], "source": previous["source"],
            "candidate": {"model": record["model"], "reason": ROLLED_BACK}, "available_at": None,
            "price": None, "previous": None, **({"rolled_back": holds} if holds else {})}
        return f"{role} rolled back from {record['model']} to {previous['model']}"
    return _write(root, base, role, change)


def _left_alone(problem: str) -> Outcome:
    """A damaged record or retirement is never overwritten: its owner fixes or removes it by hand."""
    return Outcome("not_written", f"{problem}; it was left as it is and nothing was written")


def _check(check: Check) -> Role:
    spec = _role(check.role)
    provider, channel = provider_channel(check.role)
    _scope(check.scope)
    model_id(check.model, provider, channel)
    _source(check.source, provider)
    if check.profile is not None and check.profile not in spec.profiles:
        raise ValueError(f"profile {check.profile!r} is not one the code implements for {check.role}")
    modes = {mode for modes in spec.profiles.values() for mode in modes}
    if unknown := set(check.modes) - modes:
        raise ValueError(f"{check.role} has no call modes {', '.join(sorted(unknown))}")
    for model, value in check.prices.items():
        model_id(model, provider, channel)
        for number in (value.input, value.output, *(getattr(value, name) for name in CACHE_RATES)):
            if number is not None:
                _rate(number)
    if check.approved:
        if check.approved_by is None or check.decision is None:
            raise ValueError("approved=True needs the owner's decision as text: approved_by, who decided, and "
                             "decision, their words quoted")
        approval_text(check.approved_by, check.decision)
    elif check.approved_by is not None or check.decision is not None:
        raise ValueError("approved_by and decision record the owner's decision, which needs approved=True")
    return spec


def _version(series: str | None, model: str) -> tuple[int, ...] | None:
    match = re.fullmatch(series, model) if series else None
    return None if match is None else tuple(int(part) for part in re.split(r"[.-]", match.group(1)))


def _decide(spec: Role, record: dict | None, check: Check, gone: Mapping[str, str],
            now: datetime, changed: bool = False) -> tuple[dict | None, str]:
    """The role's next record for ``check`` and a sentence saying what changed; no record when the check of the
    model in use verified neither its availability nor every mode of its profile. ``changed``: another
    writer changed the role's record during the check, so the check's price readings predate it."""
    in_use = record["model"] if record else spec.builtin
    in_use_profile = record["profile"] if record else spec.profile
    profile = check.profile or in_use_profile
    candidate = record.get("candidate") if record else None
    if candidate is not None and candidate["model"] in gone:
        candidate = None
    rolled_back = list((record or {}).get("rolled_back") or [])
    held: list[str] = []
    verified = False  # the check verified the model in use, whose evidence it then renews
    if check.model in gone:
        message = f"{check.model} was retired on {gone[check.model]}; {check.role} keeps {in_use}"
    elif check.model == in_use and profile == in_use_profile:
        if unverified := _unverified(spec, check, profile):
            # Not a check of the model in use: its date would say the record holds for another 30 days.
            return None, (f"the check of {check.role} did not verify {in_use}: {'; '.join(unverified)}; "
                          "the record was not updated")
        verified = True
        message = f"{check.role} checked without a change of model: {in_use}"
    else:
        held = _held(spec, record, check, in_use, in_use_profile, profile, gone, changed)
        if held:
            candidate = {"model": check.model, "reason": "; ".join(held)[:240]}
            message = f"{check.role} keeps {in_use}; {check.model} waits as the candidate: {candidate['reason']}"
            if in_use not in gone:
                # Checking the candidate again renews nothing, so the lead agent is told what does.
                message += f". {in_use} stays unverified by this check: a check of {in_use} itself renews its date"
        else:
            # The model it replaces becomes ``previous``, so the owner can roll the role back to it.
            previous = ({key: record[key] for key in ("model", "profile", "checked_at", "source")}
                        if record else None)
            # Only the owner's decision applies a rolled-back model again, and it ends that hold.
            rolled_back = [model for model in rolled_back if model != check.model]
            approval = None
            if check.approved:  # the record keeps who decided, their words and when
                approved_by, decision = approval_text(check.approved_by, check.decision)
                approval = {"approved_by": approved_by, "decision": decision, "approved_at": stamp(now)}
            return ({"model": check.model, "profile": profile, "scope": check.scope, "checked_at": stamp(now),
                     "source": check.source, "candidate": None, "available_at": stamp(now),
                     "price": _price_record(check.prices.get(check.model), now), "previous": previous,
                     **({"rolled_back": rolled_back} if rolled_back else {}),
                     **({"approval": approval} if approval else {})},
                    f"{check.role} now runs {check.model} instead of {in_use}"
                    + (f", as {approval['approved_by']} decided" if approval else ""))
    # Only a check that verified the model in use renews its date, page and availability. A check of
    # another model, a candidate or a retired one, leaves them as they were, and a built-in model no
    # check ever confirmed is recorded unchecked: needs_check keeps asking for a check of what runs.
    if verified:
        checked_at, source = stamp(now), check.source
    elif record is not None:
        checked_at, source = record["checked_at"], record["source"]
    else:
        checked_at, source = UNCHECKED, check.source
    # A reading taken before another writer's change never replaces the price that writer left.
    known = None if changed else check.prices.get(in_use)
    # A model that stays keeps the decision that applied it.
    approval = (record or {}).get("approval")
    return ({"model": in_use, "profile": in_use_profile, "scope": check.scope, "checked_at": checked_at,
             "source": source, "candidate": candidate,
             "available_at": stamp(now) if verified else (record or {}).get("available_at"),
             "price": _price_record(known, now) if known else (record or {}).get("price"),
             "previous": (record or {}).get("previous"), **({"rolled_back": rolled_back} if rolled_back else {}),
             **({"approval": approval} if approval else {})},
            message)


def _held(spec: Role, record: dict | None, check: Check, in_use: str, in_use_profile: str,
          profile: str, gone: Mapping[str, str], changed: bool = False) -> list[str]:
    """Why ``check.model`` cannot replace the model in use without the owner; empty when it can."""
    held = []
    if check.explicit:
        held.append("an explicit choice pins this role")
    if not check.approved:
        old, new = _version(spec.series, in_use), _version(spec.series, check.model)
        if old is None or new is None or old[0] != new[0]:
            held.append("another generation or series")
        elif new <= old:
            held.append("not newer than the model in use")
        if profile != in_use_profile:
            held.append(f"needs the profile {profile}")
        if not check.stable:
            held.append("not a stable release")
        if record and check.model in (record.get("rolled_back") or ()):
            held.append("rolled back earlier, so only the owner's decision applies it again")
        if spec.paid:
            running = _running(spec, record, gone)
            stored = _stored_price(running, record)
            offered = check.prices.get(check.model)
            # Every price known for the model the consumer runs: the one its locked record states and
            # the check's own reading. An offer may rise over none of them.
            known = [each for each in (stored, check.prices.get(running)) if each is not None]
            if running is None:
                held.append("price unconfirmed (no model of the role runs)")
            elif changed and stored is None:
                # Another writer changed the record during the check, and only a price read after that
                # change could stand for the model in use now: the record states none.
                held.append("price unconfirmed (the record changed during the check)")
            elif not known or offered is None:
                held.append("price unconfirmed")
            elif any(offered.rises_over(each) for each in known):
                held.append("price rises")
    return held + _unverified(spec, check, profile)


def _running(spec: Role, record: dict | None, gone: Mapping[str, str]) -> str | None:
    """The model ``choose`` runs for the record's scope: the record's while it is not retired, else the
    built-in model while that is not, else none. A paid update is priced against this model: the
    consumer no longer pays for a retired record's."""
    if record is not None and record["model"] not in gone:
        return record["model"]
    return None if spec.builtin in gone else spec.builtin


def _stored_price(model: str | None, record: dict | None) -> Price | None:
    """The price the locked record states for ``model``; None when it states none for it."""
    if model is not None and record is not None and record["model"] == model and record.get("price"):
        return price(record["price"])
    return None


def _unverified(spec: Role, check: Check, profile: str) -> list[str]:
    """What ``check`` left unverified of its model in ``profile``: availability for the scope and each mode."""
    unverified = []
    if not check.available:
        unverified.append("availability for this scope unconfirmed")
    if missing := sorted(set(spec.profiles[profile]) - set(check.modes)):
        unverified.append(f"modes not verified: {', '.join(missing)}")
    return unverified


def _price_record(value: Price | None, now: datetime) -> dict | None:
    if value is None:
        return None
    return {"input": value.input, "output": value.output, "unit": PRICE_UNIT, "checked_at": stamp(now),
            **{rate: getattr(value, rate) for rate in CACHE_RATES if getattr(value, rate) is not None}}


def _empty() -> dict:
    return {"schema_version": SCHEMA_VERSION, "entries": {}, "retirements": {}}


def _write(root: Path | str | None, base: Snapshot, role: str | None,
           change: Callable[[Snapshot, dict], str | Outcome]) -> Outcome:
    """Apply ``change`` to the file under its inter-process lock, read back before the lock ends.

    The state directory must exist: the writer never creates one, so no checkout that is not the
    installation can start a second file. Only the code of the installation that owns it writes
    there (``writer_refusal``).
    """
    if root is None:
        return Outcome("not_written", "no trusted installation here: the record was not updated")
    try:
        root = Path(root)
        if not root.is_absolute():
            raise ValueError("the state directory must be an absolute path")
        if root.is_symlink():
            raise ValueError("it is a symbolic link")
        if not root.is_dir():
            return Outcome("not_written", f"the state directory {root} does not exist, and the writer creates "
                                          "none: write from the installation (docs/model-roles.md, Trusted "
                                          "roots); the record was not updated")
        if refusal := writer_refusal(root):
            return Outcome("not_written", f"{refusal} (docs/model-roles.md, The trusted writer); the record was "
                                          "not updated")
        root = state.private_dir(root)
    except (OSError, ValueError) as error:
        return Outcome("not_written", f"no trusted state directory ({error}): the record was not updated")
    path = root / FILE_NAME
    try:
        with file_lock(root / LOCK_NAME) as lease:
            if lease is None:
                return Outcome("not_written", "this file system offers no inter-process lock, so the record "
                                              "was not updated")
            current = load(root)
            if current.state == "damaged":
                return Outcome("not_written", f"{current.error}; the file was left as it is and the record "
                                              "was not updated")
            document = copy.deepcopy(current.document) if current.document is not None else _empty()
            result = change(current, document)
            if isinstance(result, Outcome):
                return result
            reevaluated = role is not None and base.entries.get(role) != current.entries.get(role)
            if reevaluated:
                result += " (another writer changed this role during the check; decided again against its record)"
            # The reader's own size and validation decide before the old file is replaced, and exactly
            # the checked bytes are written: never a file the reader would call damaged.
            try:
                data = _text(document).encode("utf-8")
            except UnicodeEncodeError as error:
                return Outcome("not_written", _stray_escape(error, document))
            if refusal := _refusal(data, current):
                return Outcome("not_written", f"the reader would refuse the new {FILE_NAME} ({refusal}): the old "
                                              "file is kept and nothing was written")
            try:
                # write_json's own atomic write, given the checked UTF-8 bytes: text mode could re-encode
                # them or turn each newline into two bytes on Windows.
                state.atomic_private(path, data)
            except (OSError, ValueError) as error:
                return _after_failure(root, current.document, document, error, role)
            readback = load(root)
            if readback.document != document:
                return Outcome("unknown", f"{FILE_NAME} reads back differently after the write: stop the "
                                          "dependent choice until the file is checked")
            return Outcome("written", result, readback.entries.get(role) if role else None, reevaluated)
    except OSError as error:
        return Outcome("not_written", f"the lock could not be taken ({error}): the record was not updated")


def _after_failure(root: Path, old: dict | None, new: dict, error: Exception, role: str | None) -> Outcome:
    """A failed write: before ``os.replace`` the old file stands, after it the new one may."""
    found = load(root)
    if found.state != "damaged" and found.document == old:
        return Outcome("not_written", f"the write failed before the file was replaced ({error}): the old "
                                      "record is kept")
    if found.document == new:
        return Outcome("unconfirmed", f"the new record is in place but its durability is not confirmed "
                                      f"({error}); nothing was rolled back",
                       found.entries.get(role) if role else None)
    return Outcome("unknown", f"the write failed ({error}) and its result cannot be determined: stop the "
                              "dependent choice until the file is checked")


def _text(document: dict) -> str:
    """The file's text for ``document``: indented JSON, which the writer stores as UTF-8."""
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def _stray_escape(error: UnicodeEncodeError, document: dict) -> str:
    """Why ``document`` cannot be stored, as ``_text`` failed to encode it, and the owner's hand repair.

    JSON reads an escape such as ``\\ud800``, half of a surrogate pair, as a character of its own,
    which the reader accepts in free text but UTF-8 cannot store. The writer adds no such text, so
    the escape stands in the file, and no write that keeps it can store the file until the owner
    repairs it. The message spells the escape and the record or retirements that hold it in ASCII,
    so it prints wherever the outcome is shown.
    """
    stray = error.object[error.start:error.end]

    def spelled(text: str) -> str:
        return text.encode("ascii", "backslashreplace").decode("ascii")
    holder = next((f" in the {'record' if part == 'entries' else 'retirements'} of {spelled(key)}"
                   for part in document if part in ("entries", "retirements")
                   for key, value in document[part].items() if stray in json.dumps({key: value}, ensure_ascii=False)),
                  "")
    return (f"{FILE_NAME} holds the escape {spelled(stray)}{holder}, half of a surrogate pair, which JSON reads "
            "but UTF-8 cannot store, so the file cannot be written back: the old file is kept and nothing was "
            f"written. Replace or remove that escape in {FILE_NAME} by hand")


def _refusal(data: bytes, current: Snapshot) -> str | None:
    """Why the reader would call ``data`` damaged, or find a part of it unusable that ``current`` could
    use; None when it reads as written. The writer checks this before it replaces the file."""
    if len(data) > MAX_BYTES:
        return f"it would be larger than {MAX_BYTES} bytes"
    try:
        _, problems, _ = _validate(_parse(data))
    except (ValueError, RecursionError) as error:
        return str(error)
    return next((problem for key, problem in problems.items() if current.problems.get(key) != problem), None)
