"""Which model a delegated worker runs on: tiers, floors, latest-model resolution, escalation.

The parent rates an assignment ``low``, ``standard`` or ``high``; that names a tier
(``light`` < ``standard`` < ``inherit``). Floors may raise the tier for risky or large
assignments and never lower it. A tier resolves per client to the newest model of its class
in the client's own catalog that takes the tier's effort, then to the installation's verified
model role (src/model_roles.py) and its built-in model, or to an ``AGENTS_SUBAGENT_*``
override; ``inherit`` sets no model, so the worker keeps the parent's. A fresh catalog that
offers no fitting model, a retired model and an override the fresh catalog rules out are refused
before any spawn (``ModelUnavailable``). See docs/subagent-model-tiers.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
import os
import re
from typing import Mapping

from src import model_roles
from src.engine import model_catalogs
from src.schemas.subagent import ContractExecution, Escalation, ExecutionPlan, PreparationRequest, Spawn

logger = logging.getLogger(__name__)

TIER_ORDER = ("light", "standard", "inherit")
COMPLEXITY_TIERS = {"low": "light", "standard": "standard", "high": "inherit"}
TIER_COMPLEXITY = {tier: complexity for complexity, tier in COMPLEXITY_TIERS.items()}

MAX_LIGHT_CRITERIA = 8
MAX_LIGHT_SCOPE = 8
MAX_LIGHT_CHARS = 12000
MAX_LIGHT_ARTIFACT_ENTRIES = 5
MAX_LIGHT_ARTIFACT_BYTES = 65536

# Assignments a wrong answer makes costly. False positives only cost tokens, so these lean wide;
# Russian stems cover parents that write assignments in Russian.
RISKS = {name: re.compile(pattern) for name, pattern in {
    "security": r"secur|vulnerab|exploit|\bcve-|threat model|безопасн|уязвим",
    "auth": r"authenticat|authoriz|\boauth|privilege|авториз|аутентиф",
    "secrets": r"credential|secret|password|api key|private key|парол|секрет",
    "crypto": r"encrypt|decrypt|cryptograph|шифр",
    "data": r"migration|\bmigrate|schema change|drop table|delete data|data loss|backfill|миграц",
    "production": r"production|\bdeploy|rollout|rollback|incident|продакшен|\bпрод\b|деплой|выкат",
    "infrastructure": r"terraform|kubernetes|\bhelm\b|infrastructure|\biam\b|инфраструктур",
    "concurrency": r"concurren|race condition|deadlock|thread.safe|гонк[аиу]|взаимоблокир",
    "architecture": r"architect|system design|design decision|архитектур",
}.items()}

_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,63}")
_EFFORT = re.compile(r"[a-z]{1,16}")
_VERSION = r"(\d+(?:\.\d+)*)"


@dataclass(frozen=True)
class Choice:
    """How one tier picks its model: a fixed name, or the newest catalog entry of a family, then
    the verified record of a src/model_roles.py role and its built-in model."""
    model: str | None = None
    family: re.Pattern | None = None
    catalog: str | None = None  # a model_catalogs function, looked up at call time
    effort: str | None = None
    alias: bool = False
    role: str | None = None


def codex_scope() -> str:
    """The scope of the Codex roles: the Codex home whose model list this process reads
    (``CODEX_HOME``, else ``~/.codex``), as a short hash, so a record verified for one sign-in never
    applies to another and the file holds no path."""
    return model_roles.opaque_scope("codex", str(model_catalogs.codex_home().resolve()))


CHOICES = {
    # Claude Code's aliases always name the latest model of each class.
    "claude": {"light": Choice("haiku", alias=True), "standard": Choice("sonnet", alias=True)},
    "codex": {
        "light": Choice(family=re.compile(rf"gpt-{_VERSION}-luna"), catalog="codex_catalog", effort="medium",
                        role="openai.codex.delegate.light"),
        "standard": Choice(family=re.compile(rf"gpt-{_VERSION}-sol"), catalog="codex_catalog", effort="medium",
                           role="openai.codex.delegate.standard"),
    },
    "cursor": {
        "light": Choice("default"),  # Auto, the first entry of Cursor's model list
        "standard": Choice("composer-2.5", re.compile(rf"composer-{_VERSION}"), "cursor_catalog"),
    },
}


@dataclass(frozen=True)
class Resolution:
    model: str | None
    effort: str | None
    source: str
    # Where the model came from, for the server log only: the contract and ExecutionPlan.source keep
    # their closed values (a models.json record is source "catalog").
    origin: str | None = field(default=None, compare=False)


class ModelUnavailable(ValueError):
    """No allowed model for an automatic choice: refused before any worker is spawned."""


def client_from_app(name: str | None) -> str | None:
    """The launching client for an ``X-Agents-Client`` app or MCP ``clientInfo.name``."""
    name = (name or "").strip().lower()
    if "codex" in name:
        return "codex"
    if "cursor" in name:
        return "cursor"
    if name == "claude" or name.startswith("claude-code"):
        return "claude"
    return None  # the Claude desktop chat, Antigravity and others launch no workers here


def _rank(tier: str) -> int:
    return TIER_ORDER.index(tier)


def artifact_floor(*, entries: int, size_bytes: int) -> list[str]:
    if entries > MAX_LIGHT_ARTIFACT_ENTRIES or size_bytes > MAX_LIGHT_ARTIFACT_BYTES:
        return ["size:artifacts"]
    return []


def floors(request: PreparationRequest) -> list[tuple[str, str]]:
    """Each floor the assignment triggers, as ``(minimum tier, reason)``."""
    # Non-goals name work the worker must not do ("never print secrets"), not the work's risk.
    texts = [request.task, *request.context, *request.scope, *request.acceptance_criteria]
    folded = "\n".join(texts).casefold()
    found = [("inherit", f"risk:{name}") for name, pattern in RISKS.items() if pattern.search(folded)]
    if len(request.acceptance_criteria) > MAX_LIGHT_CRITERIA:
        found.append(("standard", "size:acceptance_criteria"))
    if len(request.scope) > MAX_LIGHT_SCOPE:
        found.append(("standard", "size:scope"))
    if len(request.task) + sum(map(len, request.context)) > MAX_LIGHT_CHARS:
        found.append(("standard", "size:text"))
    if request.artifact_manifest is not None:
        entries = request.artifact_manifest.entries
        found.extend(("standard", reason) for reason in artifact_floor(
            entries=len(entries), size_bytes=sum(entry.artifact.size_bytes for entry in entries)))
    return found


def _disabled(environ: Mapping[str, str]) -> bool:
    return environ.get("AGENTS_SUBAGENT_TIERING", "1").strip().lower() in ("0", "false", "off", "no")


def resolve(client: str | None, tier: str, environ: Mapping[str, str] | None = None, *,
            now: datetime | None = None) -> Resolution:
    """The model and effort ``tier`` names for ``client``; ``inherit`` and unknown clients set none.

    In order: an ``AGENTS_SUBAGENT_MODEL_*`` override, the client's alias, the newest model of the
    tier's family in the client's catalog that takes the effort, then the role's verified record
    and its built-in model. ``ModelUnavailable`` refuses before any spawn: a retired model, a fresh
    catalog that offers no fitting model or rules out the override, and a models.json whose
    retirements cannot be read. A damaged record of the role stops only the fallback to it.
    """
    environ = os.environ if environ is None else environ
    if client is None or tier == "inherit":
        return Resolution(None, None, "inherit")
    choice = CHOICES[client][tier]
    key = f"{client.upper()}_{tier.upper()}"
    effort = choice.effort
    effort_override = environ.get(f"AGENTS_SUBAGENT_EFFORT_{key}")
    if effort_override is not None:
        value = effort_override.strip().lower()
        if not value or _EFFORT.fullmatch(value):
            effort = value or None
        else:
            logger.warning("Ignoring AGENTS_SUBAGENT_EFFORT_%s: not an effort level", key)
    if client == "cursor":
        effort = None  # Cursor's Task tool takes a model only
    override = environ.get(f"AGENTS_SUBAGENT_MODEL_{key}", "").strip()
    if override and not _MODEL_NAME.fullmatch(override):
        logger.warning("Ignoring AGENTS_SUBAGENT_MODEL_%s: not a plain model name", key)
        override = ""
    catalog = getattr(model_catalogs, choice.catalog)() if choice.catalog else None
    snapshot = _role_snapshot() if choice.role else None
    gone = model_roles.retired(snapshot, *model_roles.provider_channel(choice.role), now) if snapshot else {}
    if override:
        _check_override(client, key, override, effort, catalog, gone, now)
        return _resolved(client, tier, Resolution(override, effort, "override", "environment"))
    if choice.alias:
        return Resolution(choice.model, effort, "alias")
    # The routes that still work when the automatic choice stops: an override, which is checked
    # against no unreadable retirements, and complexity high, which sets no model at all.
    route = f"set AGENTS_SUBAGENT_MODEL_{key} or rate complexity high"
    # Without readable retirements no model can be checked against them; a damaged record of the
    # role, whose retirements are intact, leaves the client's own catalog to choose.
    if snapshot is not None and (problem := model_roles.retirements_problem(
            snapshot, *model_roles.provider_channel(choice.role))):
        raise ModelUnavailable(f"{problem}; {route}")
    if catalog is not None:
        latest = _newest_fit(catalog, choice.family, effort, gone)
        if latest is not None:
            return _resolved(client, tier, Resolution(latest, effort, "catalog", f"{client} catalog"))
        if catalog.status == "read" and catalog.fresh(now):
            raise ModelUnavailable(f"the fresh {client} model list offers no {tier} model of its family with effort "
                                   f"{effort}; {route}")
        if client == "cursor" and "default" in catalog.models:
            # A list read without any Composer: the client's own Auto, not a model it does not offer.
            return _resolved(client, tier, Resolution("default", None, "catalog", "cursor list without composer"))
    if choice.role is None:
        return _resolved(client, tier, Resolution(choice.model, effort, "pinned", "built-in"))
    try:
        picked = model_roles.choose(choice.role, scope=codex_scope(), snapshot=snapshot, now=now, route=route)
    except model_roles.RoleError as error:
        raise ModelUnavailable(str(error)) from None
    source = "catalog" if picked.source == "models.json" else "pinned"
    return _resolved(client, tier, Resolution(picked.model, effort, source, picked.source))


def _role_snapshot() -> model_roles.Snapshot:
    """The installation's models.json as read now, so the next preparation sees an update at once."""
    try:
        return model_roles.load(model_roles.installation_state_dir())
    except model_roles.UnboundError as error:
        logger.warning("Delegated model roles are not read: %s", error)
        return model_roles.load(None)


def _newest_fit(catalog: model_catalogs.Catalog, family: re.Pattern, effort: str | None,
                gone: Mapping[str, str]) -> str | None:
    """The newest offered model of ``family`` that takes ``effort`` and is not retired."""
    return model_catalogs.newest([slug for slug in catalog.models
                                  if slug not in gone and catalog.supports(slug, effort)], family)


def _check_override(client: str, key: str, model: str, effort: str | None, catalog: model_catalogs.Catalog | None,
                    gone: Mapping[str, str], now: datetime | None) -> None:
    """An override is never replaced: a retired model, or one a fresh catalog rules out, is an error.

    A model the list holds but hides is not ruled out: Codex's spawn_agent takes any model of its
    list by its exact name, a hidden one included, and checks the effort against that model's
    levels (``find_model`` and ``ensure_reasoning_effort_supported`` in codex-rs of openai/codex).
    """
    if model in gone:
        raise ModelUnavailable(f"AGENTS_SUBAGENT_MODEL_{key} names {model}, retired on {gone[model]}")
    if catalog is not None and catalog.status == "read" and catalog.fresh(now):
        if model not in catalog.models and model not in catalog.hidden:
            raise ModelUnavailable(f"AGENTS_SUBAGENT_MODEL_{key} names {model}, which the fresh {client} model "
                                   "list does not offer")
        if not catalog.supports(model, effort):
            raise ModelUnavailable(f"the fresh {client} model list gives {model} no effort {effort}; set "
                                   f"AGENTS_SUBAGENT_EFFORT_{key}")


def _resolved(client: str, tier: str, resolution: Resolution) -> Resolution:
    logger.info("Delegated %s %s workers run %s (%s, effort %s)", client, tier, resolution.model,
                resolution.origin, resolution.effort)
    return resolution


def spawn(client: str | None, resolution: Resolution) -> Spawn | None:
    """Arguments for the host's worker-launching tool; None for a client that launches none here."""
    if client is None:
        return None
    arguments = {"model": resolution.model} if resolution.model else {}
    if client == "codex":
        if resolution.effort:
            arguments["reasoning_effort"] = resolution.effort
        return Spawn(tool="spawn_agent", arguments={**arguments, "fork_turns": "none"})
    if client == "claude":
        if resolution.effort:
            arguments["effort"] = resolution.effort
        return Spawn(tool="Agent", arguments=arguments)
    return Spawn(tool="Task", arguments=arguments)


def plan(request: PreparationRequest, client: str | None,
         environ: Mapping[str, str] | None = None) -> ExecutionPlan:
    """The execution for a request with ``complexity``: tier after floors, model and spawn hint."""
    environ = os.environ if environ is None else environ
    requested = COMPLEXITY_TIERS[request.complexity]
    triggered = floors(request)
    reasons = [reason for level, reason in triggered if _rank(level) > _rank(requested)]
    tier = max([requested, *(level for level, _ in triggered)], key=_rank)
    if client is None:
        tier = "inherit"  # no lighter model can be launched for an unknown host
        if requested != "inherit":
            reasons.append("client:unknown")  # tells the parent to pass client
    if _disabled(environ):
        tier, resolution = "inherit", Resolution(None, None, "disabled")
    else:
        resolution = resolve(client, tier, environ)
    return ExecutionPlan(
        complexity=request.complexity, tier=tier, client=client, model=resolution.model,
        reasoning_effort=resolution.effort, requested_tier=requested, floor_reasons=reasons,
        source=resolution.source, spawn=spawn(client, resolution))


def escalation(execution: ContractExecution, *, valid: bool, status: str | None,
               failed_checks: int) -> Escalation | None:
    """The next tier when a result falls short; None when acceptable or already ``inherit``."""
    if execution.tier == "inherit":
        return None
    reason = ("invalid_result" if not valid else "status_failed" if status == "failed"
              else "status_partial" if status == "partial" else "check_failed" if failed_checks else None)
    if reason is None:
        return None
    tier = TIER_ORDER[_rank(execution.tier) + 1]
    return Escalation(complexity=TIER_COMPLEXITY[tier], tier=tier, reason=reason)
