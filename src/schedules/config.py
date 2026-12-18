"""``<state_dir>/schedules/autodev.json``: the autodev schedule's configuration (design 10.3).

The file stays on this machine and is never synced. A missing file means the defaults; a file
without some keys gets them from the defaults, so a newer runner can add keys. Every load and
save is validated, and a save is atomic (`src.daemon.state.write_json`).

``clone`` is the runner's trusted repository (`src.schedules.repos`, design 5.4): an absolute
path, or one that starts with ``~``, that lies neither under ``~/Documents`` nor under the
installation, nor above either of them.

Every writer holds `writing` from its load to its save: the settings page (#348), the runner's
``enable`` and ``disable`` and the decoy tripwire (`src.schedules.decoys.trip`), so none of them
writes back a configuration it loaded before another one's save (a tripwire's ``enabled: false``
is never undone by a save that loaded the file earlier).

**The review's model.** ``delegates.code-review-pass.codex.model`` alone may hold the policy
reference `REVIEW_POLICY` (``policy:openai.codex.review``): the run takes the model the
installation's verified role chooses (`src.model_roles`, docs/model-roles.md), else the role's
built-in model. It is the default, so a new configuration and a file without that field follow
the role; an ID written there, or anywhere else, is explicit and kept as written. `load`, `save`
and every writer keep the reference itself. Only a copy made for one run, probe or page view
(`for_launch`) holds the chosen model, once, before anything checks a model, probes Codex or
computes a launch shape.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
from pathlib import Path
from typing import Any, Iterator

from src import model_roles
from src.daemon.state import private_dir, read_json, write_json
from src.file_lock import file_lock
from src.flow_execution import CLIENTS, CODEX_EFFORTS
from src.runtime_paths import installation_root, runtime_root

from .lease import schedules_dir

CONFIG_NAME = "autodev.json"
LOCK_NAME = "autodev.lock"  # the sidecar lock of `writing`
MODES = ("dry-run", "run")
STAGES = ("select", "implement", "submit")
DELEGATES = ("code-review-pass", "change-premortem")
LIMITS = ("max_reviews", "max_bot_rounds", "max_wait_minutes")
# CODEX_EFFORTS (imported above, src/flow_execution.py): the model_reasoning_effort values
# codex-cli 0.162.1 knows. Codex itself accepts any non-empty string and sends it to the API, so
# the configuration refuses everything else for a Codex profile (#344).
# codex.login modes removed in #344 (round 1): a stored login lives in CODEX_HOME, which model
# commands can read; the key now comes from the keychain only.
REMOVED_CODEX_LOGINS = ("api-key", "chatgpt")
MAX_CATCH_UP_MINUTES = 24 * 60
# Canonical content/state identity, including an explicit daemon runtime override.
INSTALLATION = installation_root()
# The policy reference of the review's Codex model, and the one field that may hold it.
POLICY_PREFIX = "policy:"
REVIEW_ROLE = "openai.codex.review"
REVIEW_POLICY = POLICY_PREFIX + REVIEW_ROLE
REVIEW_FIELD = "delegates.code-review-pass.codex.model"
# The route a stopped choice of the role names (`src.model_roles.choose`): an explicit ID there.
REVIEW_ROUTE = f"an explicit model ID in {REVIEW_FIELD} of autodev.json still works"

DEFAULTS: dict[str, Any] = {
    "id": "autodev",
    "enabled": False,
    "mode": "dry-run",
    "repository": "IEZhu/Agents",
    "clone": "~/.local/share/agents-autodev/IEZhu-Agents",
    "times": ["02:17", "13:47"],
    "catch_up_minutes": 120,
    "allowed_hours": "08:00-23:00,00:00-06:00",
    "require_ac_power": True,
    "stages": {
        "select": {"client": "claude", "claude": {"model": "opus", "effort": "high"}},
        "implement": {"client": "claude", "claude": {"model": "opus", "effort": "xhigh"},
                      "budget": {"timeout_minutes": 180}},
        "submit": {"client": "claude", "claude": {"model": "opus", "effort": "high"}},
    },
    "delegates": {
        # effort_followup: the later reviews' effort (Q10); null keeps the first review's effort.
        # The model is the verified role's (REVIEW_POLICY); an explicit ID written instead is kept.
        "code-review-pass": {"client": "codex", "codex": {"model": REVIEW_POLICY, "effort": "high"},
                             "effort_followup": "medium"},
        # role: the pre-mortem worker's agent (Q2), a setting of the autodev settings page (#348).
        "change-premortem": {"client": "claude", "claude": {"model": "opus", "effort": "high"}, "role": "sysadmin"},
    },
    "limits": {"max_reviews": 3, "max_bot_rounds": 3, "max_wait_minutes": 120},
    "github": {
        "deploy_key": "~/.config/agents-autodev/deploy_key",
        "token": "keychain:agents-autodev-github",
    },
    # The session sandbox (#343, docs/autodev-sandbox.md): "config-dir" (a persistent
    # CLAUDE_CONFIG_DIR the owner logs in once) or "keychain:<service>" (an OAuth token read from
    # that keychain item); decoy_keychain plants the opt-in decoy keychain item; allowed_plugins
    # names the plugins a session's init event may list (built-in ones load even in safe mode;
    # calibrated by the owner's live check, empty by default, so any plugin fails the probes).
    "sandbox": {"login": "config-dir", "decoy_keychain": False, "allowed_plugins": []},
    # Codex workers and stage sessions (#344, docs/autodev-codex.md): "keychain:<service>", the
    # keychain item holding an API key of a separate OpenAI project with a spending limit, passed
    # to the codex process only as CODEX_API_KEY. Unset (null) by default: every Codex step then
    # falls back to the Claude worker with login_missing.
    "codex": {"login": None},
}

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_ROLE = re.compile(r"[a-z0-9][a-z0-9_]{0,79}")


class ConfigError(ValueError):
    """``autodev.json`` is unreadable or invalid; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def config_path(directory: str | Path | None = None) -> Path:
    return schedules_dir(directory) / CONFIG_NAME


@contextmanager
def writing(directory: str | Path | None = None) -> Iterator[None]:
    """Hold the lock every writer of ``autodev.json`` takes around its load and its save: a sidecar
    OS lock (`src.file_lock`) that excludes other processes and other threads, and ends with the
    process that holds it. Not reentrant: a holder must not call a function that takes it."""
    path = schedules_dir(directory) / LOCK_NAME
    private_dir(path.parent)
    with file_lock(path):
        yield


def minutes(text: str) -> int:
    """``HH:MM`` as minutes after midnight; ``ValueError`` otherwise."""
    match = _HHMM.match(text) if isinstance(text, str) else None
    if not match:
        raise ValueError(f"{text!r} is not a time of day HH:MM")
    return int(match[1]) * 60 + int(match[2])


def hour_ranges(text: str) -> list[tuple[int, int]]:
    """``"08:00-23:00,00:00-06:00"`` as (start, end) minutes; a range may cross midnight."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("allowed_hours must be ranges such as 08:00-23:00,00:00-06:00")
    ranges = []
    for part in text.split(","):
        start, separator, end = part.strip().partition("-")
        if not separator:
            raise ValueError(f"{part.strip()!r} is not a range HH:MM-HH:MM")
        ranges.append((minutes(start.strip()), minutes(end.strip())))
    return ranges


def runner_location(value: Any, installation: str | Path | None = None, *, what: str = "clone") -> Path:
    """``value`` as a resolved absolute path for the runner's own files (the trusted repository,
    its environments); ``ValueError`` when it is relative, or under or above ``~/Documents`` or
    the installation/runtime source, where a session or the daemon's checkout could reach it."""
    if not _text(value):
        raise ValueError(f"{what} must be a path")
    path = Path(os.path.expanduser(str(value)))
    if not path.is_absolute():
        raise ValueError(f"{what} must be an absolute path or start with ~")
    resolved = Path(os.path.realpath(path))
    for name, root in (("~/Documents", Path.home() / "Documents"),
                       ("the installation", Path(installation) if installation is not None else INSTALLATION),
                       ("the runtime source", runtime_root())):
        root = Path(os.path.realpath(root))
        if resolved.is_relative_to(root) or root.is_relative_to(resolved):
            raise ValueError(f"{what} must lie outside {name} ({root}): {resolved}")
    return resolved


def _merge(defaults: dict, values: dict) -> dict:
    merged = copy.deepcopy(defaults)
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _profile(where: str, profile: Any, problems: list[str], extra: tuple[str, ...]) -> None:
    if not isinstance(profile, dict):
        problems.append(f"{where} must be an object")
        return
    client = profile.get("client")
    if client not in CLIENTS:
        problems.append(f"{where}.client must be one of {', '.join(CLIENTS)}")
        return
    settings = profile.get(client)
    if not isinstance(settings, dict) or not _text(settings.get("model")) or not _text(settings.get("effort")):
        problems.append(f"{where}.{client} needs a model and an effort")
    for name in CLIENTS:  # the active client's and the kept one's alike
        found = profile.get(name)
        model = found.get("model") if isinstance(found, dict) else None
        if isinstance(model, str) and model.strip().lower().startswith(POLICY_PREFIX):
            if f"{where}.{name}.model" != REVIEW_FIELD:
                problems.append(f"{where}.{name}.model: a policy reference is allowed only in {REVIEW_FIELD}")
            elif model != REVIEW_POLICY:
                problems.append(f"{where}.{name}.model: the only policy reference is {REVIEW_POLICY}")
    unknown = set(profile) - {"client", *CLIENTS, *extra}
    if unknown:
        problems.append(f"{where} has unknown keys: {', '.join(sorted(unknown))}")
    budget = profile.get("budget")
    if budget is not None and (not isinstance(budget, dict) or not _positive_int(budget.get("timeout_minutes"))):
        problems.append(f"{where}.budget.timeout_minutes must be a positive integer")
    followup = profile.get("effort_followup")
    if followup is not None and not _text(followup):  # null: the later passes keep the first effort
        problems.append(f"{where}.effort_followup must be a non-empty string or null")
    if client == "codex":
        efforts = [("effort", settings.get("effort") if isinstance(settings, dict) else None)]
        if followup is not None:
            efforts.append(("effort_followup", followup))
        for name, value in efforts:
            if _text(value) and value not in CODEX_EFFORTS:
                problems.append(f"{where}: the Codex {name} must be one of {', '.join(CODEX_EFFORTS)}")


def validate(config: Any) -> dict:
    """``config`` unchanged when valid; ``ConfigError`` naming every problem otherwise."""
    if not isinstance(config, dict):
        raise ConfigError(["autodev.json must hold a JSON object"])
    problems: list[str] = []
    unknown = set(config) - set(DEFAULTS)
    if unknown:
        problems.append(f"unknown keys: {', '.join(sorted(unknown))}")
    if not isinstance(config.get("id"), str) or not _ID.match(config["id"]):
        problems.append("id must be lowercase letters, digits and hyphens")
    for key in ("enabled", "require_ac_power"):
        if not isinstance(config.get(key), bool):
            problems.append(f"{key} must be true or false")
    if config.get("mode") not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
    if not isinstance(config.get("repository"), str) or not _REPOSITORY.match(config["repository"]):
        problems.append("repository must be OWNER/NAME")
    try:
        runner_location(config.get("clone"))
    except ValueError as error:
        problems.append(str(error))
    times = config.get("times")
    if not isinstance(times, list) or not times:
        problems.append("times must be a non-empty list of HH:MM")
    else:
        for value in times:
            try:
                minutes(value)
            except ValueError as error:
                problems.append(f"times: {error}")
        if len(set(map(str, times))) != len(times):
            problems.append("times must not repeat")
    catch_up = config.get("catch_up_minutes")
    if not _positive_int(catch_up) or catch_up > MAX_CATCH_UP_MINUTES:
        problems.append(f"catch_up_minutes must be an integer from 1 to {MAX_CATCH_UP_MINUTES}")
    try:
        hour_ranges(config.get("allowed_hours"))
    except ValueError as error:
        problems.append(f"allowed_hours: {error}")
    stages = config.get("stages")
    if not isinstance(stages, dict) or set(stages) != set(STAGES):
        problems.append(f"stages must have exactly {', '.join(STAGES)}")
    else:
        for name in STAGES:
            _profile(f"stages.{name}", stages[name], problems, ("budget",))
    delegates = config.get("delegates")
    if not isinstance(delegates, dict) or not set(delegates) <= set(DELEGATES):
        problems.append(f"delegates may have only {', '.join(DELEGATES)}")
    else:
        for name, profile in delegates.items():
            extra = ("effort_followup", "budget", *(("role",) if name == "change-premortem" else ()))
            _profile(f"delegates.{name}", profile, problems, extra)
            role = profile.get("role") if isinstance(profile, dict) else None
            if role is not None and not (isinstance(role, str) and _ROLE.fullmatch(role)):
                problems.append(f"delegates.{name}.role must be an agent name (lowercase letters, digits, underscores)")
    limits = config.get("limits")
    if not isinstance(limits, dict) or set(limits) != set(LIMITS) or \
            not all(_positive_int(limits[name]) for name in LIMITS):
        problems.append(f"limits must have positive integers {', '.join(LIMITS)}")
    github = config.get("github")
    if not isinstance(github, dict) or set(github) != {"deploy_key", "token"}:
        problems.append("github must have deploy_key and token")
    else:
        if not _text(github["deploy_key"]):
            problems.append("github.deploy_key must be a path")
        token = github["token"]
        if not isinstance(token, str) or not token.startswith("keychain:") or not token[len("keychain:"):].strip():
            problems.append("github.token must name a keychain item: keychain:<service>")
    sandbox = config.get("sandbox")
    if not isinstance(sandbox, dict) or set(sandbox) != {"login", "decoy_keychain", "allowed_plugins"}:
        problems.append("sandbox must have login, decoy_keychain and allowed_plugins")
    else:
        login = sandbox["login"]
        if not (login == "config-dir" or (isinstance(login, str) and login.startswith("keychain:")
                                          and login[len("keychain:"):].strip())):
            problems.append("sandbox.login must be config-dir or keychain:<service>")
        if not isinstance(sandbox["decoy_keychain"], bool):
            problems.append("sandbox.decoy_keychain must be true or false")
        plugins = sandbox["allowed_plugins"]
        if not isinstance(plugins, list) or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.@:-]{1,64}", name)
                                                    for name in plugins):
            problems.append("sandbox.allowed_plugins must be a list of plugin names")
    codex = config.get("codex")
    if not isinstance(codex, dict) or set(codex) != {"login"}:
        problems.append("codex must have login")
    else:
        login = codex["login"]
        if login in REMOVED_CODEX_LOGINS:
            problems.append(f"codex.login {login} was removed: Codex reads its API key only from the keychain; "
                            "set codex.login to keychain:<service> (or null to leave Codex unused)")
        elif not (login is None or (isinstance(login, str) and login.startswith("keychain:")
                                    and login[len("keychain:"):].strip())):
            problems.append("codex.login must be keychain:<service> or null")
    if problems:
        raise ConfigError(problems)
    return config


def canonical(stored: Any) -> dict:
    """The configuration `load` returns for a file holding ``stored``: merged over the defaults and
    validated. A writer that answers with what it wrote (the settings page) answers with this, so
    its answer, its revision and the next `load` describe one configuration: a block the write left
    out reads as the default's again."""
    if not isinstance(stored, dict):
        raise ConfigError(["autodev.json must hold a JSON object"])
    return validate(_merge(DEFAULTS, stored))


def load(directory: str | Path | None = None) -> dict:
    """The validated configuration: the file merged over the defaults, or the defaults alone."""
    path = config_path(directory)
    try:
        stored = read_json(path, None)
    except (OSError, ValueError) as error:
        raise ConfigError([f"{path} cannot be read: {type(error).__name__}"]) from None
    if stored is None:
        return copy.deepcopy(DEFAULTS)
    return canonical(stored)


def save(config: dict, directory: str | Path | None = None) -> Path:
    """Validate and write ``config`` atomically into a private directory."""
    validate(config)
    path = config_path(directory)
    private_dir(path.parent)
    write_json(path, config)
    return path


# --- the review's model for one run --------------------------------------------------------------

@dataclass(frozen=True)
class ModelChoice:
    """The review's Codex model as one run, probe or page view chose it (`for_launch`).

    ``requested`` is what ``autodev.json`` holds: `REVIEW_POLICY` or an explicit ID. ``model`` is
    what a Codex launch passes, None when the choice stopped; ``source`` is ``explicit``,
    ``models.json`` or ``built-in`` (`src.model_roles.Choice`); ``note`` says why a record did not
    apply or how old it is; ``error`` why the choice stopped (a damaged ``models.json``, a retired
    model). A stopped choice never becomes another model: a Codex step then runs the Claude worker
    with ``model_unavailable`` and this reason. ``approval`` is the owner's decision that applied
    the record's model (who decided, their words and when), which ``status`` and the run report
    show with the choice."""
    requested: str
    model: str | None
    source: str | None
    note: str | None = None
    error: str | None = None
    approval: dict | None = None

    @property
    def reference(self) -> bool:
        return self.requested == REVIEW_POLICY

    def to_dict(self) -> dict:
        return {"field": REVIEW_FIELD, "requested": self.requested, "model": self.model, "source": self.source,
                "note": self.note, "error": self.error, **({"approval": self.approval} if self.approval else {})}


def review_scope(config: Mapping) -> str | None:
    """The access a verified record of `REVIEW_ROLE` must belong to (the ``scope`` of
    `src.model_roles.choose`): the keychain item ``codex.login`` names, which holds the API key of
    autodev's own OpenAI project (Q8), never the key itself; None without such a login. An item
    name a record cannot hold as it is (a space, another sign, a name like a key) becomes
    ``keychain-`` and a short hash of it, the same for the same name. A record verified for another
    item, or for the interactive Codex sign-in, stays a candidate here."""
    login = (config.get("codex") or {}).get("login")
    service = login[len("keychain:"):].strip() if isinstance(login, str) and login.startswith("keychain:") else ""
    if not service:
        return None
    return service if model_roles.valid_scope(service) else model_roles.opaque_scope("keychain", service)


def for_launch(config: Mapping, root: str | Path | None, *,
               now: datetime | None = None) -> tuple[dict, ModelChoice | None]:
    """A copy of ``config`` for one run, probe or page view, and how it chose the review's model.

    The role is read once, here, from ``root`` (the runner's or the daemon's own state directory):
    `REVIEW_POLICY` becomes the model the role's record for this autodev's access names
    (`review_scope`), else the role's built-in model. An explicit ID stays as written and is only
    checked against the retirements the installation confirmed. When the choice stops
    (`src.model_roles.RoleError`), the copy keeps what the configuration holds (a reference, which
    no launch takes, or the retired ID), the choice's ``error`` says why, and a Codex step must not
    start with it. Every other setting is copied as it is, and ``config`` itself is never changed,
    so no writer can store the chosen model in place of the reference. The choice is None when the
    configuration names no review model at all."""
    launch = copy.deepcopy(dict(config))
    codex = ((launch.get("delegates") or {}).get("code-review-pass") or {}).get("codex")
    requested = codex.get("model") if isinstance(codex, dict) else None
    if not isinstance(requested, str) or not requested.strip():
        return launch, None
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    reference = requested == REVIEW_POLICY
    try:
        chosen = model_roles.choose(REVIEW_ROLE, scope=review_scope(config), root=root,
                                    explicit=None if reference else requested, now=moment, route=REVIEW_ROUTE)
    except model_roles.RoleError as error:
        return launch, ModelChoice(requested, None, None, error=str(error))
    if reference:
        codex["model"] = chosen.model
    return launch, ModelChoice(requested, codex["model"], chosen.source, chosen.note, approval=chosen.approval)


def unresolved(model: Any) -> bool:
    """Whether ``model`` is a policy reference that no launch copy resolved (`for_launch`)."""
    return isinstance(model, str) and model.strip().lower().startswith(POLICY_PREFIX)


def review_hint(choice: ModelChoice | None) -> str | None:
    """For a review model written as an explicit ID (every file saved before the reference was the
    default holds one): how to let the verified role choose it instead, by hand. Nothing rewrites
    an existing file."""
    if choice is None or choice.reference:
        return None
    return (f"{REVIEW_FIELD} names {choice.requested}, which stays as written; set it to {REVIEW_POLICY} (the "
            "settings page or autodev.json) to take the installation's verified review model instead")
