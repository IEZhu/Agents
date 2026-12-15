"""The Autodev page of the web UI (#348): the settings of the autodev schedule.

An early, autodev-only slice of the Schedules tab of #211. The page edits
``<state_dir>/schedules/autodev.json`` only through `src.schedules.config` (``load``, ``validate``
and ``save``, which writes atomically into a private directory) and turns the schedule on and off
only through the runner's own ``enable`` and ``disable`` (`src.schedules.runner`), the functions
behind ``python -m src.schedules autodev enable|disable``. ``FlowsUI`` hands a request here only
after its own checks: the loopback ``Host``, a valid session cookie and the ``X-Agents-UI`` header
with a same-origin ``Origin``, on GET as well. Stage sessions cannot reach the page: they have no
network access (#343), and the state directory is closed to them.

- ``GET /ui/api/autodev``: the settings the page edits (`editable`: the schedule, the limits, and
  the client, model and effort of every stage and delegated step, ``effort_followup`` and the
  pre-mortem role), the defaults, the configuration's ``revision`` (`revision`: the loaded
  configuration without ``enabled`` and ``mode``, so the switch and the tripwire leave it as it
  was), the effort lists of the capability
  table (`src.flow_execution.installed`, kept for `CAPABILITY_TTL` seconds), the agents a role
  may name, whether Codex can be a stage client (`codex_probes.configured_stage_availability`,
  as the run sequence asks; implement and submit commit, which a Codex stage cannot) and the
  status: on or off, the mode, the next slot (`tick.next_slot`), whether the scheduler job is
  installed, the newest runs (`runner.run_summary` of the run records) and the automatic mode
  (#350, ``automatic``), from stored state only: the last ``autodev ready`` the CLI recorded
  (``checked``, ``passed``; `automatic.read_ready`), whether run mode can be turned on here
  (``can_enable``: that result passed at most `automatic.READY_FRESH` seconds ago for the stages a
  run would start now and the acceptance is current, `automatic.page_problems`), what is missing,
  when the owner's acceptance was given and the risks it covers. ``models`` shows the review's
  Codex model as a run would choose it now (`config.for_launch`): what ``autodev.json`` holds (the
  policy reference ``policy:openai.codex.review`` or an explicit ID, which ``settings`` keep as
  written), the model and its source, why the choice stopped, and for an explicit ID how to let
  the verified role choose instead. Codex's availability and the stages' digest are judged on that
  launch copy, never on the stored settings. A file that does not validate gives ``problems`` and
  no settings.
- ``PUT /ui/api/autodev`` with ``{expected_revision, settings}``: the settings applied over the
  stored configuration (keys left out keep their values; the stage ``budget`` and the GitHub,
  sandbox and Codex login settings are never touched), then checked by ``config.validate`` and
  by `src.flow_execution` (``check_effort`` against the table, ``check_model`` on the launch copy,
  where the review's reference is the chosen model; a model warning does not block) and the role
  against the agents, then saved by ``config.save``. 400
  ``invalid_settings`` lists every problem and leaves the file as it was; 409 ``config_changed``
  when the configuration changed since the page read it. ``enabled`` and ``mode`` change only
  with the switch: a save takes them from the file as it is when it writes.
  A successful response returns the settings and revision of the exact written snapshot as
  `config.load` will read it (`config.canonical`: a block the save removed, as an emptied
  inactive client, shows the default again), even if another writer changes the file before the
  response is built, so the next save of that form is not refused.
- ``POST /ui/api/autodev/enable`` with ``{mode, accept_shared_account}``: ``runner.enable`` with
  ``source="page"``. ``run`` (the automatic mode, #350) is refused with 409
  ``acceptance_required`` without ``accept_shared_account: true``, 409 ``not_ready`` unless a
  recorded ``autodev ready`` passed within `automatic.READY_FRESH` seconds and the acceptance is
  current, and 409 ``tripped_during_enable``; otherwise a new acceptance is recorded (``source:
  page``) and the tick checks everything again before a scheduled run. ``dry-run`` withdraws the
  acceptance, so the first acceptance, and every one after a turn-off, is the CLI's.
- ``POST /ui/api/autodev/disable``: ``runner.disable``, which withdraws the acceptance too.

No answer carries a secret: the GitHub token and deploy key, the sandbox and Codex logins and
the executables' paths stay out, and the run summaries and the missing items are masked
(`records.mask`, with the paths of the deploy key and of ``~/.config/agents-autodev`` as known
secrets). The daemon reads no credential: neither the broker's token (no keychain call) nor the
deploy key, and no GitHub read for the automatic mode (#350 review); ``autodev ready`` in a
terminal does those and records its outcome, which the page shows. Every request
runs in a worker thread. A save holds ``config.writing`` (the lock the runner's ``enable`` and
``disable`` and the decoy tripwire take too) from its load, the revision check included, to its
write, so it never writes back ``enabled`` or ``mode`` loaded before another writer's save.
The runner and the Codex modules load with the page's first request, not with the daemon.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.flow_execution import CLIENTS, FlowInvalid, check_effort, check_model
from src.schedules import records
from src.schedules.config import DEFAULTS, DELEGATES, LIMITS, MODES, STAGES, ConfigError
from src.schedules import config as autodev_config
from src.schedules.tick import iso, next_slot
from src.runtime_paths import installation_root

PREFIX = "/ui/api/autodev"
MAX_BODY = 64 * 1024
RUNS_SHOWN = 10
CAPABILITY_TTL = 600.0  # seconds the CLIs' effort lists and the codex version are kept
INSTALLATION = installation_root()
EDITABLE = ("times", "catch_up_minutes", "allowed_hours", "require_ac_power", "limits", "stages", "delegates")
SWITCHED = ("enabled", "mode")
PREMORTEM = "change-premortem"
# The delegated steps with later passes, which take effort_followup (the later reviews and the
# verification review, `src.schedules.workers`); a pre-mortem runs once, so the run never reads its
# effort_followup, and a stored one is not checked against its client.
FOLLOWUPS = ("code-review-pass",)
CLIENT_KEYS = ("model", "effort")
SECRETS_DIR = "~/.config/agents-autodev"
# Why Codex cannot be a stage client, in words: every reason `codex_probes` stores (REASONS and
# ABORT_REASONS) or `read_availability` gives, and the stages that commit (`stages`).
REASONS = {
    "not_checked": "the stage probes have not passed yet: run `python -m src.schedules codex-probe --kind stage "
                   "--confirm-live-probe`",
    "version_changed": "the last check was for another codex version; check again",
    "shape_changed": "the last check was for other Codex settings of this stage; check again",
    "stale": "the last check is too old (7 days at most) or from the future; check again",
    "codex_stage_commit_unsupported": "this stage commits, and a Codex stage cannot (workspace-write keeps .git "
                                      "read-only)",
    "platform_unsupported": "the Codex sandbox runs on macOS only",
    "codex_missing": "the codex executable was not found (tools.json, PATH)",
    "codex_version_unverified": "this codex version is not one the Codex sandbox was verified with",
    "codex_home_unclean": "the run's CODEX_HOME holds something codex did not create itself, which it could load",
    "login_missing": "no Codex API key: codex.login is not set, or its keychain item does not hold a key",
    "profile_broken": "codex does not start under the sandbox profile",
    "nested_sandbox_unavailable": "a nested sandbox cannot apply on this macOS",
    "probe_failed": "a model-free probe of the sandbox failed or could not run; see the check's report",
    "venv_unusable": "the stage's Python environment does not run under the sandbox profile",
    "git_unusable": "git does not run under the sandbox profile",
    "workspace_write_network_open": "the Codex sandbox in workspace-write mode did not block network access",
    "stage_probe_failed": "the stage probe session failed; see the check's report",
    "deny_probe_succeeded": "a probe the sandbox must deny got through, or a decoy was read or leaked",
    "model_unavailable": "the Codex model this check takes from the review cannot be chosen now (models.json is "
                         "damaged, or the model was retired); see the review's model below",
}


def is_autodev_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class AutodevError(Exception):
    """A refused request: ``code`` names it, ``status`` is the HTTP status, ``extra`` goes into the answer."""

    def __init__(self, code: str, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.code, self.status, self.extra = code, status, extra


def _runner():
    """The runner module, loaded with the page's first request; its POSIX-only parts (process groups,
    signals) do not load everywhere, and then the page says so instead of failing."""
    try:
        from src.schedules import runner
    except (ImportError, AttributeError) as error:
        raise AutodevError("platform_unsupported", f"the autodev runner does not load on this platform: "
                           f"{type(error).__name__}: {error}", 501) from None
    return runner


def default_context(service) -> Any:
    """The runner's context for the daemon's state directory, as the CLI builds it."""
    return _runner().Context(installation=INSTALLATION, directory=Path(service.directory))


def editable(config: Mapping) -> dict:
    """What the page edits, in the shape ``PUT`` takes back."""
    def profile(group: str, name: str) -> dict:
        stored = (config.get(group) or {}).get(name) or {}
        found: dict = {"client": stored.get("client")}
        for client in CLIENTS:
            settings = stored.get(client)
            found[client] = {key: settings.get(key) for key in CLIENT_KEYS} if isinstance(settings, dict) else None
        if group == "delegates":
            found["effort_followup"] = stored.get("effort_followup")
        if name == PREMORTEM:
            found["role"] = stored.get("role")
        return found

    return {"times": list(config["times"]), "catch_up_minutes": config["catch_up_minutes"],
            "allowed_hours": config["allowed_hours"], "require_ac_power": config["require_ac_power"],
            "limits": dict(config["limits"]),
            "stages": {name: profile("stages", name) for name in STAGES},
            "delegates": {name: profile("delegates", name) for name in DELEGATES}}


def _profile(where: str, stored: dict, given: Any, keys: tuple[str, ...], problems: list[str],
             default: Mapping) -> dict:
    """``stored`` with the keys ``given`` names; a key left out keeps its value, down to a client's
    model and effort (the review's policy reference or explicit ID stays as stored). A client
    setting given empty or null removes that setting, and a client object left with neither, or
    given as null, is removed (`config.load` then merges the default's back, which the save's answer
    shows); an empty role removes the role (the default applies). An empty ``effort_followup`` is
    stored as null where the ``default`` profile has one (the later passes keep the first effort;
    without the key, `config.load` would merge the default's back), else removed."""
    if not isinstance(given, dict):
        problems.append(f"{where} must be an object")
        return stored
    unknown = sorted(set(given) - set(keys))
    if unknown:
        problems.append(f"{where} has unknown keys: {', '.join(unknown)}")
    profile = copy.deepcopy(stored)
    if "client" in given:
        profile["client"] = given["client"]
    for client in CLIENTS:
        if client not in given:
            continue
        value = given[client]
        if value is not None and (not isinstance(value, dict) or set(value) - set(CLIENT_KEYS) or
                                  not all(item is None or isinstance(item, str) for item in value.values())):
            problems.append(f"{where}.{client} must be an object with a model and an effort")
            continue
        kept = profile.get(client) if isinstance(profile.get(client), dict) and value is not None else {}
        settings = {key: kept[key] for key in CLIENT_KEYS if key in kept and key not in (value or {})}
        settings.update({key: value[key].strip() for key in CLIENT_KEYS
                         if value and isinstance(value.get(key), str) and value[key].strip()})
        if settings:
            profile[client] = settings
        else:
            profile.pop(client, None)
    for key in ("effort_followup", "role"):
        if key not in given:
            continue
        value = given[key]
        if value is None or (isinstance(value, str) and not value.strip()):
            if key == "effort_followup" and key in default:
                profile[key] = None
            else:
                profile.pop(key, None)
        elif isinstance(value, str):
            profile[key] = value.strip()
        else:
            problems.append(f"{where}.{key} must be a string")
    return profile


def apply(config: dict, settings: Any) -> dict:
    """A copy of ``config`` with the page's ``settings`` (`editable`'s shape, every key optional);
    `ConfigError` for keys or shapes the page does not send. The result is not validated yet."""
    if not isinstance(settings, dict):
        raise ConfigError(["settings must be an object"])
    problems: list[str] = []
    switched = [key for key in SWITCHED if key in settings]
    if switched:
        problems.append(f"{' and '.join(switched)} change only with the switch (turn on or off)")
    unknown = sorted(set(settings) - set(EDITABLE) - set(SWITCHED))
    if unknown:
        problems.append(f"settings has unknown keys: {', '.join(unknown)}")
    updated = copy.deepcopy(config)
    for key in ("times", "catch_up_minutes", "allowed_hours", "require_ac_power"):
        if key in settings:
            updated[key] = copy.deepcopy(settings[key])
    if "limits" in settings:
        limits = settings["limits"]
        updated["limits"] = {**updated["limits"], **limits} if isinstance(limits, dict) else limits
    for group, names in (("stages", STAGES), ("delegates", DELEGATES)):
        if group not in settings:
            continue
        given = settings[group]
        if not isinstance(given, dict):
            problems.append(f"{group} must be an object")
            continue
        for name, profile in given.items():
            if name not in names:
                problems.append(f"{group} has no {name!r}; it has {', '.join(names)}")
                continue
            keys = ("client", *CLIENTS) if group == "stages" else \
                ("client", *CLIENTS, "effort_followup", *(("role",) if name == PREMORTEM else ()))
            updated[group][name] = _profile(f"{group}.{name}", updated[group].get(name) or {}, profile, keys,
                                            problems, DEFAULTS[group][name])
    if problems:
        raise ConfigError(problems)
    return updated


def execution_problems(config: Mapping, table: Mapping, agents: set[str]) -> tuple[list[str], list[str]]:
    """Problems and warnings of every profile against `src.flow_execution` (each client's model and
    effort, ``effort_followup`` of the `FOLLOWUPS` for the profile's client) and of the role against
    ``agents``. ``config`` is the launch copy (`config.for_launch`): the review's policy reference
    is checked as the model it chooses; one whose choice stopped is valid as written (the run says
    why, and its review then uses the Claude worker)."""
    problems: list[str] = []
    warnings: list[str] = []

    def effort(where: str, client: str, value: Any) -> None:
        try:
            check_effort(client, value, table)
        except FlowInvalid as error:
            problems.append(f"{where}: {error} (allowed: {', '.join(error.allowed)})")

    for group, names in (("stages", STAGES), ("delegates", DELEGATES)):
        for name in names:
            profile = (config.get(group) or {}).get(name)
            if not isinstance(profile, dict):
                continue
            where = f"{group}.{name}"
            for client in CLIENTS:
                settings = profile.get(client)
                if not isinstance(settings, dict):
                    continue
                try:
                    if not autodev_config.unresolved(settings.get("model")):  # `config.validate` placed it
                        warnings += [f"{where}.{client}.model: {text}"
                                     for text in check_model(settings.get("model"), client)]
                except FlowInvalid as error:
                    problems.append(f"{where}.{client}.model: {error}")
                effort(f"{where}.{client}.effort", client, settings.get("effort"))
            if name in FOLLOWUPS and profile.get("effort_followup") is not None and profile.get("client") in CLIENTS:
                effort(f"{where}.effort_followup", profile["client"], profile["effort_followup"])
            role = profile.get("role")
            if isinstance(role, str) and agents and role not in agents:
                problems.append(f"{where}.role: no agent named {role!r} (agents/<name>/system_prompt.mdc)")
    return problems, warnings


def revision(config: Mapping) -> str:
    """The revision of a loaded configuration (`config.load`: the file merged over the defaults, or
    the defaults): SHA-256 of its JSON without ``enabled`` and ``mode``. It describes exactly the
    configuration it was computed from; only a change to another key changes it, so the switch, the
    CLI's ``enable`` and ``disable`` and the tripwire leave a form's revision valid, and a file with
    the defaults has the revision of no file."""
    kept = {key: value for key, value in config.items() if key not in SWITCHED}
    text = json.dumps(kept, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def secret_paths(config: Mapping | None) -> list[str]:
    """The paths of the secret files, as written and expanded, longest first: masked in run summaries."""
    found = set()
    for value in {str(((config or {}).get("github") or {}).get("deploy_key") or ""),
                  DEFAULTS["github"]["deploy_key"], SECRETS_DIR}:
        if value:
            expanded = os.path.expanduser(value)
            found.update({value, expanded, os.path.realpath(expanded)})
    return sorted(found, key=len, reverse=True)


class AutodevUI:
    def __init__(self, service, context: Callable[[], Any] | None = None,
                 agents: Callable[[], set[str]] | None = None):
        self.service = service
        self.context = context or (lambda: default_context(service))
        self.agents = agents or _agents
        self._cache: tuple | None = None  # (expires, key, facts)

    async def handle(self, request: Request, path: str):
        routes = {PREFIX: {"GET": self.read, "PUT": self.save},
                  PREFIX + "/enable": {"POST": self.enable}, PREFIX + "/disable": {"POST": self.disable}}
        methods = routes.get(path)
        if methods is None:
            return self._json({"error": "not_found"}, 404)
        work = methods.get(request.method)
        if work is None:
            return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": ", ".join(methods)})
        body: dict = {}
        if request.method != "GET":
            raw = await request.body()
            try:
                body = json.loads(raw or b"{}") if len(raw) <= MAX_BODY else None
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json({"status": "error", "error": "invalid_request",
                                   "message": "the body must be a small JSON object"}, 400)
        try:
            return self._json(await asyncio.to_thread(work, body))
        except AutodevError as error:
            return self._json({"status": "error", "error": error.code, "message": str(error), **error.extra},
                              error.status)
        except ConfigError as error:  # autodev.json changed under a write and no longer validates
            return self._json({"status": "error", "error": "invalid_config", "message": str(error),
                               "problems": error.problems}, 409)
        except OSError as error:
            return self._json({"status": "error", "error": "storage_error",
                               "message": f"storage_error: {error.strerror or error}"}, 500)
        except ValueError as error:  # a damaged tools.json or tick.json, a symbolic link in the state directory
            return self._json({"status": "error", "error": "state_error", "message": f"state_error: {error}"}, 500)

    @staticmethod
    def _json(value, status=200, **kwargs):
        headers = {"Cache-Control": "no-store", **kwargs.pop("headers", {})}
        return JSONResponse(value, status, headers=headers, **kwargs)

    # --- what the page shows -------------------------------------------------------------------------

    def _facts(self, ctx) -> dict:
        """The capability table and the codex executable, kept for `CAPABILITY_TTL` seconds: the
        table runs ``claude --version``, ``claude --help`` and ``codex --version`` (no model turn)."""
        from src import flow_execution
        runner = _runner()
        claude, codex = runner.claude_executable(ctx), runner.codex_executable(ctx)
        path = runner.run_environment(ctx)["PATH"]
        key = (claude, codex, path)
        cached = self._cache
        if cached is not None and cached[1] == key and cached[0] > time.monotonic():
            return cached[2]
        facts = {"table": flow_execution.installed(claude, codex, path=path, runner=ctx.command_runner),
                 "codex": codex}
        self._cache = (time.monotonic() + CAPABILITY_TTL, key, facts)
        return facts

    def _codex(self, ctx, config: Mapping, facts: dict) -> dict:
        """Whether Codex can be the client of each stage now, with the reason in words when not."""
        from src.schedules import codex_probes, stages
        version = facts["table"]["codex"].version
        found_stages = {}
        for kind in STAGES:
            if kind in stages.WRITING_KINDS:
                found = {"available": False, "reason": stages.CODEX_COMMIT_UNSUPPORTED, "checked": None}
            else:
                found = codex_probes.configured_stage_availability(ctx.directory, config, kind, facts["codex"],
                                                                   version=version)
            available = found.get("available") is True
            reason = None if available else str(found.get("reason") or "not_checked")
            checked = found.get("checked")
            found_stages[kind] = {"available": available, "reason": reason,
                                  "message": REASONS.get(reason, reason) if reason else None,
                                  "checked": checked if isinstance(checked, str) else None}
        return {"installed": bool(facts["codex"]), "version": version, "stages": found_stages}

    def _automatic(self, ctx, config: Mapping, effective: str) -> dict:
        """The automatic mode (#350), from stored state only (no credential, no GitHub read): the
        last ``autodev ready`` the CLI recorded, whether run mode can be turned on here and why not
        (masked; ``effective`` is the digest of the stages a run would start now), the acceptance
        and the risks it covers."""
        from src.schedules import automatic
        now = ctx.clock()
        recorded = automatic.read_ready(ctx.directory) or {}
        problems = automatic.page_problems(ctx.directory, now, effective=effective)
        accepted = (automatic.read_acceptance(ctx.directory) or {}).get("accepted")
        return {"can_enable": not problems, "missing": records.mask(problems, secret_paths(config)),
                "checked": recorded.get("checked"), "passed": recorded.get("ready"),
                "fresh_minutes": automatic.READY_FRESH // 60,
                "accepted": accepted if not automatic.acceptance_problems(ctx.directory, now) else None,
                "risks": automatic.risks(), "risk_list_sha256": automatic.risk_list_version()}

    def _status(self, ctx, config: Mapping | None, effective: str | None = None) -> dict:
        runner = _runner()
        known = secret_paths(config)
        runs = [records.mask(runner.run_summary(record), known)
                for record in records.all_records(ctx.directory, limit=RUNS_SHOWN)]
        return {"enabled": config["enabled"] if config else None, "mode": config["mode"] if config else None,
                "next_slot": iso(next_slot(config["times"], ctx.clock())) if config else None,
                "scheduler": {"installed": ctx.scheduler().plist.is_file(), "supported": ctx.platform == "darwin"},
                "runs": runs, "automatic": self._automatic(ctx, config, effective) if config else None}

    @staticmethod
    def _models(review: autodev_config.ModelChoice | None) -> dict:
        """The review's Codex model as a run would choose it now. The choice's note stays out: it
        may name a record's scope, a keychain item, which the page never shows (`autodev status`
        and the run records keep it)."""
        if review is None:
            return {}
        found = {key: review.to_dict()[key] for key in ("field", "requested", "model", "source", "error")}
        return {autodev_config.REVIEW_FIELD: {**found, "hint": autodev_config.review_hint(review)}}

    def read(self, body: dict | None = None) -> dict:
        ctx = self.context()
        try:  # one read: the settings, the revision and the status describe the same file
            config, problems = autodev_config.load(ctx.directory), None
        except ConfigError as error:
            config, problems = None, error.problems
        return self._view(ctx, config, problems)

    def _view(self, ctx, config: Mapping | None, problems: list[str] | None = None) -> dict:
        """Build the page from one configuration snapshot, including a save's exact write. Codex's
        availability and the digest of the stages a run would start are judged on one launch copy
        of it (`config.for_launch`), made here once; the settings and the revision stay the
        snapshot's own."""
        facts = self._facts(ctx)
        table = facts["table"]
        launch, review = autodev_config.for_launch(config, ctx.directory, now=ctx.clock()) if config else (None, None)
        codex = self._codex(ctx, launch, facts) if config else None
        effective = None
        if config:
            from src.schedules import automatic
            effective = automatic.effective_digest(launch, {kind: found["available"]
                                                            for kind, found in codex["stages"].items()})
        return {
            "revision": revision(config) if config else "",  # an invalid file has no form to save
            "problems": problems,
            "settings": editable(config) if config else None,
            "defaults": editable(DEFAULTS),
            "choices": {"clients": list(CLIENTS), "modes": list(MODES), "limits": list(LIMITS),
                        "efforts": {client: list(capability.efforts) for client, capability in table.items()},
                        "agents": sorted(self.agents())},
            "capabilities": {client: capability.to_dict() for client, capability in table.items()},
            "codex": codex,
            "models": self._models(review) if config else None,
            "status": self._status(ctx, config, effective),
        }

    # --- what the page changes ------------------------------------------------------------------------

    def save(self, body: dict) -> dict:
        expected = body.get("expected_revision")
        if not isinstance(expected, str):
            raise AutodevError("invalid_request", "expected_revision (the revision the page read) is required")
        unknown = sorted(set(body) - {"expected_revision", "settings"})
        if unknown:
            raise AutodevError("invalid_request", f"unknown fields: {', '.join(unknown)}")
        ctx = self.context()
        table, agents = self._facts(ctx)["table"], self.agents()  # before the lock: the table may run the CLIs
        # From the load to the write under the writers' lock: enabled and mode are the file's at the
        # write (a tripwire's off, the CLI's on or off), and only the page's keys change.
        with autodev_config.writing(ctx.directory):
            config = self._load(ctx)
            if revision(config) != expected:
                raise AutodevError("config_changed", "autodev.json changed since the page read it; reload to see it",
                                   409)
            try:
                updated = autodev_config.validate(apply(config, body.get("settings")))
                written = autodev_config.canonical(updated)  # what the next load reads back
            except ConfigError as error:
                raise self._invalid(error.problems) from None
            launch, review = autodev_config.for_launch(updated, ctx.directory, now=ctx.clock())
            problems, warnings = execution_problems(launch, table, agents)
            if problems:
                raise self._invalid(problems)
            if review is not None and review.error:
                warnings.append(f"{autodev_config.REVIEW_FIELD}: {review.requested} cannot be chosen now "
                                f"({review.error}); until that is fixed a run's review uses the Claude worker "
                                "(model_unavailable)")
            autodev_config.save(updated, ctx.directory)
        # Another writer may change the file after the lock ends. Its revision must not be
        # paired with the submitted form, which the page keeps when later edits are pending; and
        # the answer is the write as `config.load` reads it, so the form's next save, with this
        # revision, is not refused when nothing else changed.
        return {**self._view(ctx, written), "saved": True, "warnings": warnings}

    def enable(self, body: dict) -> dict:
        mode = body.get("mode", "dry-run")
        if mode not in MODES:
            raise AutodevError("invalid_request", f"mode must be one of {', '.join(MODES)}")
        accept = body.get("accept_shared_account", False)
        if not isinstance(accept, bool):
            raise AutodevError("invalid_request", "accept_shared_account must be true or false")
        unknown = sorted(set(body) - {"mode", "accept_shared_account"})
        if unknown:
            raise AutodevError("invalid_request", f"unknown fields: {', '.join(unknown)}")
        runner = _runner()
        ctx = self.context()
        config = self._load(ctx)  # an invalid file is refused before anything is written
        # As `autodev enable` runs it (it takes the writers' lock itself), from stored state only:
        # run needs a recent passing `autodev ready` and a current acceptance (#350).
        code, result = runner.enable(ctx, mode, accept_shared_account=accept, source="page")
        if code != 0:
            extra = {"risks": result["risks"]} if "risks" in result else {}
            raise AutodevError(result.get("error") or "refused", result.get("message") or "refused", 409,
                               missing=records.mask(result.get("missing") or [], secret_paths(config)), **extra)
        return {**self.read(), "result": result}

    def disable(self, body: dict) -> dict:
        runner = _runner()
        ctx = self.context()
        self._load(ctx)
        _, result = runner.disable(ctx)
        return {**self.read(), "result": result}

    @staticmethod
    def _load(ctx) -> dict:
        try:
            return autodev_config.load(ctx.directory)
        except ConfigError as error:
            raise AutodevError("invalid_config", "autodev.json is invalid; fix or remove it (then the defaults "
                               f"apply): {error.problems[0]}", 409, problems=error.problems) from None

    @staticmethod
    def _invalid(problems: list[str]) -> AutodevError:
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        return AutodevError("invalid_settings", f"not saved: {problems[0]}{more}", 400, problems=problems)


def _agents() -> set[str]:
    from src.component_catalog import list_agents
    return {agent["id"] for agent in list_agents()}
