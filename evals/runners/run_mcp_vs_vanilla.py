"""
Benchmark: Agents-Core MCP vs Vanilla LLM (provider-agnostic).

Pipeline (N user queries from a public HF dataset):
  1. Sample queries (deterministic via seed; streaming, no full download).
  2. For each query, run two arms in parallel:
       A) vanilla — provider.complete() with no system prompt
       B) mcp     — provider.complete() with system = enriched prompt built
                    in-process via SemanticRouter + _load_and_enrich, with
                    platform-only footer instructions stripped.
  3. Pairwise LLM-as-judge with positional swap (controls position bias).
     An arm without a usable answer, or a verdict that stays malformed after its
     retries, makes the query invalid: it is listed among the exclusions and
     counted as neither a win, a loss nor a tie. A verdict its budget cut is
     retried once with twice the budget. Above a tenth of invalid queries the
     headline reads "Insufficient data" (bench_significance.MAX_INVALID_SHARE).
  4. Render single-file HTML report (Jinja2 template, Chart.js via CDN).

Provider selection:
    --provider openai     → uses OPENAI_API_KEY
    --provider anthropic  → uses ANTHROPIC_API_KEY
    The models come from the eval roles of src/model_roles.py unless --model,
    --judge-model or JUDGE_MODEL names one: on the direct OpenAI API the answers
    and the agent picker run gpt-6-luna and the judge gpt-6.2-sol, as long as the
    installation's models.json holds no verified update for the run's project
    (OPENAI_PROJECT_ID); Anthropic runs keep claude-sonnet-4-6. Through a gateway
    (OPENAI_BASE_URL naming another host) a run without --model or --judge-model
    sends the same built-in models with the lowest effort they take, gpt-6-luna at
    none and gpt-6.2-sol at low, where it sent gpt-4o before the roles existed; the
    gateway has to serve them. Each run records its choices, the picker's budget,
    the answers' own model IDs and every answer's usage.

Usage:
    python -m evals.runners.run_mcp_vs_vanilla [--n 10] [--seed 42]
        [--provider openai|anthropic] [--model ...] [--judge-model ...]
        [--dataset wildbench|lmsys_chat_1m|...]
        [--concurrency 8] [--max-tokens 2048] [--judge-max-tokens N]
        [--out evals/reports/<date>_mcp_vs_vanilla.html]
        [--save-json] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import hashlib
import importlib
import io
import json
import logging
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.judges.pairwise_judge import (  # noqa: E402
    JudgeTruncated,
    JudgeValidationError,
    SwapVerdict,
    _CRITERIA,
    _SCORE_MAX as JUDGE_SCORE_MAX,
    _SCORE_MIN as JUDGE_SCORE_MIN,
    aggregate_with_swap,
    per_criterion_breakdown,
    rubric_version,
    run_judge,
)
from evals.runners._providers import (  # noqa: E402
    GENERATION,
    PAIRWISE,
    PICKER,
    Call,
    ContaminatedResponseError,
    InvalidAnswer,
    Ledger,
    ModelChoice,
    ModelChoiceError,
    ProviderImpl,
    get_provider,
    judge_env_default,
    judge_model_env,
    judge_user_prompt,
    cost_rows,
    missing_credentials,
    resolve_model,
    usd,
)
from evals.scripts.bench_significance import coverage_problem  # noqa: E402
from evals.scripts.fetch import DATASETS, _require_load_dataset  # noqa: E402
from src import model_roles  # noqa: E402

logger = logging.getLogger("bench")


@dataclass
class TrialResult:
    arm: Literal["vanilla", "mcp"]
    response_text: str
    usage: dict[str, int]
    latency_ms: int
    mcp_meta: dict[str, Any] | None = None
    error: str | None = None  # why the arm has no usable answer; None when it has one


@dataclass
class QueryRun:
    idx: int
    query: str
    # Position in the shuffled streaming iterator at sample time — NOT the
    # HuggingFace split row index. Streaming + `.shuffle(buffer_size=…)`
    # discards the original row index, so this field cannot be passed back to
    # `evals.scripts.fetch --idx` to recover the source row; it only exists
    # for in-run debugging. Provenance lives in `dataset_hash` + the query
    # text itself.
    stream_idx: int
    vanilla: TrialResult
    mcp: TrialResult
    verdict: SwapVerdict | None  # None when the query is invalid
    invalid: str | None = None  # why the query has no comparable result


@dataclass
class BenchmarkResult:
    config: dict[str, Any]
    runs: list[QueryRun]
    dataset_hash: str
    wall_time_s: float
    # Pricing is split per role so cross-provider / different-model judge runs
    # bill arm tokens and judge tokens against the correct per-1M rates. None is
    # an unknown price: the cost shows as unknown, never as a stand-in rate.
    arm_pricing: dict[str, Any] | None
    judge_pricing: dict[str, Any] | None
    # Every actual answer of the run (`_providers.Ledger`): generation, picks and
    # verdicts, retries and unparseable answers included. Costs come from these.
    answers: list[dict[str, Any]] = field(default_factory=list)
    generated_at: str = field(
        default_factory=lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


# --------------------------------------------------------------------------- #
# Sampling
# --------------------------------------------------------------------------- #


def _is_transient_hf_error(exc: BaseException) -> bool:
    """True for transient HuggingFace Hub / network failures worth retrying.

    Retry on 5xx and 429 (rate-limit) HTTP statuses and on connection/timeout
    transport errors. Do NOT retry 4xx like 404 (dataset/revision missing) or
    401/403 (auth) — those are deterministic, so a retry only wastes time.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return status == 429 or 500 <= status < 600
    # No HTTP status attached ⇒ connection/timeout/transport-level failure.
    name = type(exc).__name__
    return any(token in name for token in (
        "Timeout", "ConnectError", "ConnectionError", "ReadError",
        "TransportError", "ProtocolError",
    ))


def _retry_sync_transient(fn, *, what: str, attempts: int = 4, base_delay: float = 3.0):
    """Run a sync callable, retrying transient HF/network errors with backoff.

    HuggingFace Hub returns intermittent 5xx (e.g. 504 Gateway Time-out) when
    resolving dataset files. A fixed seed makes the retried call deterministic,
    so re-running the whole load+sample is safe. Non-transient errors (404,
    auth, schema) propagate immediately rather than burning the retry budget.
    """
    last: BaseException | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — re-raised below unless transient
            if not _is_transient_hf_error(exc) or attempt == attempts - 1:
                raise
            last = exc
            delay = base_delay * (2 ** attempt)
            logger.warning(
                "transient error during %s (%s); retrying in %.0fs (attempt %d/%d)",
                what, type(exc).__name__, delay, attempt + 2, attempts,
            )
            time.sleep(delay)
    assert last is not None  # unreachable: loop either returns or raises
    raise last


def sample_queries(dataset_key: str, n: int, seed: int) -> list[tuple[int, str]]:
    """Stream the dataset and yield N (stream_idx, query) pairs with a deterministic shuffle.

    `stream_idx` is the enumerate position after `.shuffle(buffer_size=…)`,
    NOT the original HuggingFace split row index. Don't pass it back to
    `evals.scripts.fetch --idx` — that consumer expects the unshuffled
    split index, which is unrecoverable once streaming + buffered shuffle
    has been applied.
    """
    if dataset_key not in DATASETS:
        raise SystemExit(f"unknown dataset {dataset_key!r}; choices: {sorted(DATASETS)}")
    spec = DATASETS[dataset_key]
    load_dataset = _require_load_dataset()

    def _load_and_sample() -> list[tuple[int, str]]:
        ds = load_dataset(spec.hf_id, name=spec.config, split=spec.split, streaming=True)
        ds = ds.shuffle(seed=seed, buffer_size=max(n * 50, 500))
        collected: list[tuple[int, str]] = []
        for i, row in enumerate(ds):
            try:
                q = spec.extract_query(row)
            except Exception:
                continue
            if not q or len(q.strip()) < 10:
                continue
            collected.append((i, q.strip()))
            if len(collected) >= n:
                break
        return collected

    # HF Hub 5xx/timeouts on dataset resolution are transient; the fixed seed
    # makes the retried load+shuffle deterministic, so retrying is safe.
    out = _retry_sync_transient(_load_and_sample, what=f"load+sample {dataset_key!r}")
    if len(out) < n:
        raise SystemExit(f"dataset {dataset_key} yielded only {len(out)}/{n} usable queries")
    return out


def dataset_hash(queries: list[tuple[int, str]]) -> str:
    h = hashlib.sha256()
    for idx, q in queries:
        h.update(f"{idx}\x00{q}\x01".encode("utf-8"))
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- #
# MCP system-prompt builder (in-process, bypasses MCP protocol)
# --------------------------------------------------------------------------- #


# Patterns that target platform-only instructions baked into agent prompts —
# these tell the LLM to behave as a Claude Code participant (call MCP tools,
# append a routing footer, etc.) and are MEANINGLESS at the bench level.
# Leaving them in pollutes the MCP arm with output that has nothing to do
# with the user's question, biasing the judge.
_PLATFORM_INSTRUCTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "Append at the end (labels in English, ...): **Agent**: [name] · ..."
    re.compile(r"Append at the end[^\n]*?\n[^\n]*?\*\*Agent\*\*:[^\n]*?\n?", re.IGNORECASE),
    # Bare footer template line, with or without preceding "Append".
    re.compile(r"\*\*Agent\*\*:\s*\[[^\]]+\][^\n]*?\*\*Rules\*\*:\s*\[[^\]]+\][^\n]*\n?", re.IGNORECASE),
    # Routing-protocol imperatives that ask the model to call MCP tools.
    re.compile(r"^CRITICAL: You MUST call.*?route_and_load.*?$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"You MUST call .*?route_and_load.*?[\.\n]", re.IGNORECASE),
    re.compile(r"Before answering ANY user query.*?[\.\n]", re.IGNORECASE),
    re.compile(r"This is a BLOCKING REQUIREMENT[^\n]*\n", re.IGNORECASE),
    # "Respond in the same language as the user's query (auto-detect)." line
    # — duplicates language-match rule but is keyed to the routing protocol.
    re.compile(r"Respond in the same language as the user's query \(auto-detect\)\.[^\n]*\n?", re.IGNORECASE),
)

# Appended at the end to override any residual footer-instructions the regexes
# missed. Last-instruction-wins is a stronger nudge than regex stripping.
_BENCH_MODE_OVERRIDE = """

---
BENCH MODE: This is an evaluation context, not an interactive Claude Code session. Do NOT append any platform metadata footer (no "Agent:", "Skills:", "Implants:", "Rules:" lines). Do NOT mention MCP tools, the routing protocol, or any orchestration directives — none of those exist in this context. Respond ONLY with content that addresses the user's query above.
"""


def _strip_platform_instructions(prompt: str) -> str:
    """Remove platform-only directives from an enriched MCP prompt.

    Targets footer-append instructions and routing-protocol imperatives that
    would otherwise be dutifully echoed by the LLM in the MCP arm, polluting
    the comparison with platform metadata noise.
    """
    out = prompt
    for pattern in _PLATFORM_INSTRUCTION_PATTERNS:
        out = pattern.sub("", out)
    return out + _BENCH_MODE_OVERRIDE


# Lazy singleton — SemanticRouter loads .npz vector stores from disk on init;
# re-instantiating per query is wasteful and not thread-safe with concurrent
# .npz reads.
_ROUTER_SINGLETON: Any = None


def _get_router() -> Any:
    global _ROUTER_SINGLETON
    if _ROUTER_SINGLETON is None:
        from src.engine.router import SemanticRouter
        _ROUTER_SINGLETON = SemanticRouter()
    return _ROUTER_SINGLETON


class PickerError(RuntimeError):
    """The picker's answer names no agent of the run's catalog: empty, refused, cut off before a
    name, or naming none or several. Retried like a malformed verdict; never universal_agent."""


def picker_system(catalog: list[dict[str, Any]]) -> str:
    listing = "\n".join(f"- {c['name']}: {c.get('role', '')}" for c in catalog)
    return (
        "You are a router for a multi-agent system. Choose the single best "
        "specialist agent for the user's query from the list below. Reply with "
        "ONLY the agent name (the identifier before the colon), nothing else.\n\n"
        f"Agents:\n{listing}"
    )


def parse_pick(text: str, names: list[str]) -> str:
    """The catalog agent a picker answer names: its first word, else the one name it mentions.

    universal_agent is a pick like any other when the answer names it. An answer that names no
    agent, or several without naming one first, raises PickerError instead of falling back.
    """
    cleaned = (text or "").strip().lower()
    if not cleaned:
        raise PickerError("the picker's answer is empty")
    first = cleaned.split()[0].strip(".,`*:\"'")
    if first in names:
        return first
    found = [name for name in names if re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", cleaned)]
    if len(found) == 1:
        return found[0]
    what = "no agent of the catalog" if not found else f"{len(found)} agents ({', '.join(found[:4])})"
    raise PickerError(f"the picker's answer names {what}: {text.strip()[:80]!r}")


class AgentPicker:
    """Production-faithful stand-in for the ROUTE_REQUIRED LLM-picker, for one run.

    Production returns ROUTE_REQUIRED on a cache miss and lets the *calling* LLM pick an agent
    from the candidate catalog. The bench reproduces that by asking the arm model (the same model
    that then answers) to choose, instead of the keyword stand-in that misroutes free-form
    prompts (financial-statement to fitness_coach, quantum-circuit A* to education_tutor).

    The picker holds the run's catalog and the run's own cache, so another run in the same
    process (another catalog, model or channel) never sees its picks. Only a valid pick is
    cached; an unusable answer is retried and then raised, never cached and never turned into
    universal_agent. Each pick is a tiny completion that the ledger counts as a picker answer,
    apart from the arms' answers. Its budget follows the call: an agent name in 32 tokens where the
    model cannot reason, room for its reasoning where it can (`Call.budget`).
    """

    def __init__(self, provider: ProviderImpl, client, model: str,
                 catalog: list[dict[str, Any]] | Callable[[], list[dict[str, Any]]], *, call: Call):
        if call.purpose != PICKER:
            raise ValueError(f"the agent picker sends picker calls, not {call.purpose}")
        self.provider, self.client, self.model, self.call = provider, client, model, call
        self._catalog = catalog  # a list, or a function read once at the first pick
        self.names: list[str] = []
        self.system = ""
        self._cache: dict[str, str] = {}

    def _load_catalog(self) -> None:
        if not self.names:
            catalog = self._catalog() if callable(self._catalog) else self._catalog
            self.names = [c["name"] for c in catalog]  # stable order
            if not self.names:
                raise ValueError("the agent catalog is empty")
            self.system = picker_system(catalog)

    async def _pick_once(self, query: str) -> str:
        try:
            text, _usage, _latency_ms = await self.provider.complete(
                self.client, self.model, query, self.system, self.call.budget, call=self.call)
        except InvalidAnswer as error:
            raise PickerError(str(error)) from error
        return parse_pick(text, self.names)

    async def pick(self, query: str) -> str:
        self._load_catalog()
        if query not in self._cache:
            self._cache[query] = await _with_retries(lambda: self._pick_once(query))
        return self._cache[query]


async def build_mcp_system_prompt(
    query: str,
    pick_agent: "Callable[[str], Awaitable[str]] | None" = None,
) -> tuple[str, dict[str, Any]]:
    """Replicate `src.server.route_and_load` for the no-LLM-picker portion.

    Production flow on a fresh query (no active persona):
      1. `router.lookup_cache(query)` — semantic cache hit?
         - Hit → apply `keyword_veto`:
             - veto == agent       → cache confirms
             - veto is another id  → keyword override
             - veto == ROUTE_REQUIRED → ambiguous, production hands to LLM-picker
         - Miss → fall to step 2.
      2. `_is_meta_query(query)` → `universal_agent`.
      3. Otherwise → ROUTE_REQUIRED → LLM-picker chooses an agent from
         `router.get_agent_catalog()`.

    When `pick_agent` is provided (the bench wires it to the arm model through the
    run's `AgentPicker`), step 3's ROUTE_REQUIRED is reproduced faithfully: the arm
    model picks from `router.get_agent_catalog()`, mirroring production. When it's
    omitted (unit tests, or a no-LLM context), the bench falls back to the top
    `match_keywords` hit (or `universal_agent` if no hit). Every branch is recorded
    in `mcp_meta["routing_path"]` so the report shows how many queries used a real
    cache hit, the LLM-picker, or the deterministic keyword fallback — that
    distinction matters for interpreting the bench result.
    """
    from src.server import _load_and_enrich, _is_meta_query
    from src.engine.router import KEYWORD_VETO_ROUTE_REQUIRED

    router = _get_router()

    def _keyword_fallback() -> str:
        hits = router.match_keywords(query)
        return hits[0][0] if hits and hits[0][1] > 0 else "universal_agent"

    cached = await router.lookup_cache(query, {})
    if cached is not None:
        veto = router.keyword_veto(query, cached.target_agent)
        if veto is None:
            agent_name = cached.target_agent
            routing_path = "cache_hit"
        elif veto == KEYWORD_VETO_ROUTE_REQUIRED:
            # Production: ambiguous → LLM-picker (or deterministic keyword stand-in).
            if pick_agent is not None:
                agent_name = await pick_agent(query)
                routing_path = "llm_picker_after_ambiguous_veto"
            else:
                agent_name = _keyword_fallback()
                routing_path = "keyword_fallback_after_ambiguous_veto"
        else:
            agent_name = veto
            routing_path = "keyword_override_cached"
    elif _is_meta_query(query):
        agent_name = "universal_agent"
        routing_path = "meta_query"
    else:
        # Production cache miss → ROUTE_REQUIRED → LLM-picker (or keyword stand-in).
        if pick_agent is not None:
            agent_name = await pick_agent(query)
            routing_path = "llm_picker"
        else:
            agent_name = _keyword_fallback()
            routing_path = "keyword_fallback"

    prompt, skills, implants, rules, tier = await _load_and_enrich(agent_name, query, [])
    cleaned = _strip_platform_instructions(prompt)
    return cleaned, {
        "agent": agent_name,
        "tier": tier,
        "routing_path": routing_path,
        "skills_loaded": list(skills),
        "implants_loaded": list(implants),
        "rules_loaded": list(rules),
    }


# --------------------------------------------------------------------------- #
# Transient-error retry wrapper
# --------------------------------------------------------------------------- #


def _retryable_api_errors() -> tuple[type[BaseException], ...]:
    """Collect SDK-specific retryable error classes lazily — avoids importing
    openai/anthropic at module load time when neither is needed."""
    errs: list[type[BaseException]] = []
    try:
        from openai import APIConnectionError as _O1, APITimeoutError as _O2, RateLimitError as _O3
        errs += [_O1, _O2, _O3]
    except ImportError:
        pass
    try:
        from anthropic import APIConnectionError as _A1, APITimeoutError as _A2, RateLimitError as _A3
        errs += [_A1, _A2, _A3]
    except ImportError:
        pass
    # A malformed structured verdict (e.g. missing `winner`) is transient for a
    # stochastic judge — especially via a proxy under concurrent load — so a
    # re-roll is the right treatment, same contract as transient API errors.
    # Once `_with_retries` exhausts its attempts the error propagates, and the query
    # it belonged to is invalid (`_answer_failures`), never a TIE.
    errs.append(JudgeValidationError)
    # A leaked agentic-harness completion is intermittent backend contamination;
    # re-roll the arm call to capture a faithful answer (the bench sends no tools).
    errs.append(ContaminatedResponseError)
    # A picker answer that names no agent is re-rolled the same way.
    errs.append(PickerError)
    return tuple(errs)


def _answer_failures() -> tuple[type[BaseException], ...]:
    """Failures that leave one query without a comparable result while the run goes on.

    An answer refused, empty or cut off before any text (InvalidAnswer), and whatever
    `_with_retries` still raises after its attempts: a transient API error, a malformed verdict,
    a contaminated answer, an unusable pick, a server error. A request the API rejects as such
    (400, 401, 403, 404) is not among them: it would fail every query alike, so it stops the run.
    """
    errs = [*_get_retryable(), InvalidAnswer]
    for module in ("openai", "anthropic"):
        try:
            errs.append(importlib.import_module(module).InternalServerError)
        except (ImportError, AttributeError):
            pass
    return tuple(errs)


def _reason(error: BaseException) -> str:
    return f"{type(error).__name__}: {str(error)[:300]}"


_RETRYABLE_CACHE: tuple[type[BaseException], ...] | None = None


def _get_retryable() -> tuple[type[BaseException], ...]:
    global _RETRYABLE_CACHE
    if _RETRYABLE_CACHE is None:
        _RETRYABLE_CACHE = _retryable_api_errors()
    return _RETRYABLE_CACHE


class _NoRetry(Exception):
    """Carries ``error`` past `_with_retries`, which would otherwise send its call again."""

    def __init__(self, error: BaseException):
        super().__init__(str(error))
        self.error = error


async def _with_retries(coro_factory, *, attempts: int = 3, base_delay: float = 2.0) -> Any:
    """Run an async coroutine factory with exponential backoff on transient API errors."""
    retryable = _get_retryable()
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        try:
            return await coro_factory()
        except retryable as exc:
            last_exc = exc
            if attempt == attempts - 1:
                break
            delay = base_delay * (2 ** attempt)
            logger.warning("transient API error (%s); retrying in %.1fs (attempt %d/%d)", type(exc).__name__, delay, attempt + 2, attempts)
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


# --------------------------------------------------------------------------- #
# Arm runners
# --------------------------------------------------------------------------- #

_NO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


async def _run_arm(arm: str, provider: ProviderImpl, client, query: str, model: str, max_tokens: int,
                   system_prompt: str | None, call: Call, mcp_meta: dict[str, Any] | None = None) -> TrialResult:
    try:
        text, usage, latency_ms = await _with_retries(
            lambda: provider.complete(client, model, query, system_prompt, max_tokens, call=call)
        )
    except _answer_failures() as error:
        logger.warning("%s arm has no usable answer for query=%r: %s", arm, query[:80], _reason(error))
        return TrialResult(arm=arm, response_text="", usage=dict(_NO_USAGE), latency_ms=0, mcp_meta=mcp_meta,
                           error=_reason(error))
    return TrialResult(arm=arm, response_text=text, usage=usage, latency_ms=latency_ms, mcp_meta=mcp_meta)


async def run_arm_vanilla(provider: ProviderImpl, client, query: str, model: str, max_tokens: int, *,
                          call: Call) -> TrialResult:
    return await _run_arm("vanilla", provider, client, query, model, max_tokens, None, call)


async def run_arm_mcp(provider: ProviderImpl, client, query: str, model: str, max_tokens: int, *,
                      call: Call, picker: AgentPicker) -> TrialResult:
    try:
        system_prompt, mcp_meta = await build_mcp_system_prompt(query, pick_agent=picker.pick)
    except _answer_failures() as error:
        logger.warning("mcp arm has no agent for query=%r: %s", query[:80], _reason(error))
        return TrialResult(arm="mcp", response_text="", usage=dict(_NO_USAGE), latency_ms=0,
                           mcp_meta={"routing_path": "picker_error"}, error=f"agent picker: {_reason(error)}")
    return await _run_arm("mcp", provider, client, query, model, max_tokens, system_prompt, call, mcp_meta)


# --------------------------------------------------------------------------- #
# Judge orchestration
# --------------------------------------------------------------------------- #


async def judge_with_swap(
    *,
    judge_provider: ProviderImpl,
    judge_sync_client,
    query: str,
    vanilla_text: str,
    mcp_text: str,
    judge_model: str,
    judge_max_tokens: int,
    call: Call,
) -> SwapVerdict:
    """Judge can be a different provider than arms (e.g. Gemini arms judged
    by Claude). This breaks position bias AND avoids per-provider quirks
    (Gemini is unreliable as a json_schema judge via OpenAI-compat layers).

    Each position is wrapped in `_with_retries` so a transient rate-limit or
    timeout from the judge provider does not fail the whole query: arms
    already retry, the judge must match that contract. Every answer, a
    malformed one included, is in `call.ledger` before it is parsed. The
    ordinary attempts send `judge_max_tokens`; a verdict its budget cut
    (`JudgeTruncated`), on the last ordinary attempt too, ends them and gets
    exactly one attempt at `retry_budget`, run apart from them. That attempt is
    final: a verdict it cuts or a malformed one leaves the query invalid and is
    never sent again with the raised budget; only a transient API error, which
    brings no reply, is retried there.
    """

    async def _position(left_text: str, right_text: str):
        def judged(budget: int):
            return asyncio.to_thread(
                run_judge,
                provider=judge_provider,
                sync_client=judge_sync_client,
                query=query,
                left=left_text,
                right=right_text,
                model=judge_model,
                max_tokens=budget,
                call=call,
            )

        async def ordinary():
            try:
                return await judged(judge_max_tokens)
            except JudgeTruncated as cut:  # the budget cut it: no ordinary attempt follows
                raise _NoRetry(cut) from cut

        async def raised():
            try:
                return await judged(retry_budget(judge_max_tokens))
            except JudgeValidationError as final:  # cut again or malformed: the query is invalid
                raise _NoRetry(final) from final

        try:
            return await _with_retries(ordinary)
        except _NoRetry:
            pass
        try:
            return await _with_retries(raised)
        except _NoRetry as final:
            raise final.error from None

    pos1 = await _position(vanilla_text, mcp_text)
    pos2 = await _position(mcp_text, vanilla_text)
    return aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla")


# A verdict cut at its budget is retried with this many times the budget, once: a reasoning judge
# spends hidden reasoning from the same budget, so the same budget would likely cut it again.
JUDGE_RETRY_FACTOR = 2


def retry_budget(budget: int) -> int:
    """The budget of a judge retry after a verdict ``budget`` cut."""
    return budget * JUDGE_RETRY_FACTOR


@dataclass
class RunPlan:
    """Everything one run fixed at its start: providers, clients, the models of its roles, the
    calls they send, the agent picker and the ledger every answer goes to."""
    provider: ProviderImpl
    async_client: Any
    arms: ModelChoice
    judge_provider: ProviderImpl
    judge_sync_client: Any
    judge: ModelChoice
    ledger: Ledger
    picker: AgentPicker
    max_tokens: int
    judge_max_tokens: int

    def call(self, purpose: str, label: str | None = None) -> Call:
        choice = self.judge if purpose == PAIRWISE else self.arms
        return choice.call(purpose, ledger=self.ledger, label=label)


async def run_arms(plan: RunPlan, query: str) -> tuple[TrialResult, TrialResult]:
    return await asyncio.gather(
        run_arm_vanilla(plan.provider, plan.async_client, query, plan.arms.model, plan.max_tokens,
                        call=plan.call(GENERATION, "vanilla")),
        run_arm_mcp(plan.provider, plan.async_client, query, plan.arms.model, plan.max_tokens,
                    call=plan.call(GENERATION, "mcp"), picker=plan.picker),
    )


async def judge_arms(plan: RunPlan, query: str, vanilla: TrialResult, mcp: TrialResult) -> tuple[SwapVerdict | None, str | None]:
    """The verdict on one query, or None and why the query is invalid.

    An arm without a usable answer is not judged: "" against a real answer would be decided by
    length, not quality, and the query is invalid rather than a TIE.
    """
    if vanilla.error or mcp.error:
        return None, "; ".join(f"{t.arm} arm: {t.error}" for t in (vanilla, mcp) if t.error)
    try:
        verdict = await judge_with_swap(
            judge_provider=plan.judge_provider,
            judge_sync_client=plan.judge_sync_client,
            query=query,
            vanilla_text=vanilla.response_text,
            mcp_text=mcp.response_text,
            judge_model=plan.judge.model,
            judge_max_tokens=plan.judge_max_tokens,
            call=plan.call(PAIRWISE),
        )
    except _answer_failures() as error:
        logger.warning("no verdict for query=%r: %s", query[:80], _reason(error))
        return None, f"judge: {_reason(error)}"
    return verdict, None


async def run_one_query(*, idx: int, stream_idx: int, query: str, plan: RunPlan, semaphore: asyncio.Semaphore) -> QueryRun:
    async with semaphore:
        vanilla, mcp = await run_arms(plan, query)
        verdict, invalid = await judge_arms(plan, query, vanilla, mcp)
    return QueryRun(idx=idx, query=query, stream_idx=stream_idx, vanilla=vanilla, mcp=mcp, verdict=verdict,
                    invalid=invalid)


async def run_answers_then_judge(queries: list[tuple[int, str]], *, plan: RunPlan,
                                 semaphore: asyncio.Semaphore) -> list[QueryRun]:
    """Answer every query before judging any.

    A local server that holds one model at a time would otherwise load the
    answer model and the judge model on every query, as compare_rules avoids too.
    """
    async def bounded(coro):
        async with semaphore:
            return await coro

    arms = await asyncio.gather(*[bounded(run_arms(plan, q)) for _, q in queries])
    verdicts = await asyncio.gather(*[
        bounded(judge_arms(plan, q, vanilla, mcp)) for (_, q), (vanilla, mcp) in zip(queries, arms)
    ])
    return [
        QueryRun(idx=i, query=q, stream_idx=s_idx, vanilla=vanilla, mcp=mcp, verdict=verdict, invalid=invalid)
        for i, ((s_idx, q), (vanilla, mcp), (verdict, invalid)) in enumerate(zip(queries, arms, verdicts), 1)
    ]


# --------------------------------------------------------------------------- #
# Aggregation + rendering
# --------------------------------------------------------------------------- #


def _pricing_note(pricing: dict[str, Any] | None) -> str:
    if pricing is None:
        return "unknown: no price is known for this model, so its cost is shown as unknown"
    rates = ", ".join(f"{key} {'unknown' if pricing.get(key) is None else '$' + format(pricing[key], 'g')}"
                      for key in ("input", "output", "cache_read", "cache_creation"))
    return f"{rates} per 1M tokens ({pricing.get('basis') or 'estimate'})"


# The cost rows of a report: which answers each row holds and whose price bills them.
COST_ROWS = (("Answers, vanilla arm", GENERATION, "vanilla", "arm"), ("Answers, MCP arm", GENERATION, "mcp", "arm"),
             ("Agent picker", PICKER, None, "arm"), ("Judge, both orders", PAIRWISE, None, "judge"))


def cost_breakdown(answers: list[dict[str, Any]], arm_pricing: dict[str, Any] | None,
                   judge_pricing: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The arms' answers apart, then picks and verdicts, and a TOTAL (`_providers.cost_rows`)."""
    return cost_rows(answers, [(title, purpose, label, arm_pricing if priced_by == "arm" else judge_pricing)
                               for title, purpose, label, priced_by in COST_ROWS])


def _answer_models(answers: list[dict[str, Any]]) -> dict[str, list[str]]:
    """The model IDs the answers themselves reported, per purpose: what actually ran."""
    seen: dict[str, set[str]] = {}
    for a in answers:
        if a.get("model"):
            seen.setdefault(a["purpose"], set()).add(a["model"])
    return {purpose: sorted(models) for purpose, models in seen.items()}


def build_template_context(result: BenchmarkResult) -> dict[str, Any]:
    # Invalid queries are counted apart and enter no aggregate: no win, loss or tie.
    all_runs = result.runs
    runs = [r for r in all_runs if r.verdict is not None]
    excluded = [r for r in all_runs if r.verdict is None]
    n = len(runs)
    mcp_wins = sum(1 for r in runs if r.verdict.final == "mcp")
    vanilla_wins = sum(1 for r in runs if r.verdict.final == "vanilla")
    ties = sum(1 for r in runs if r.verdict.final == "tie")
    contradictions = sum(1 for r in runs if r.verdict.contradicted)
    arm_pricing = result.arm_pricing
    judge_pricing = result.judge_pricing

    def tot(usage_key: str, arm: str) -> int:
        return sum(getattr(r, arm).usage[usage_key] for r in runs)

    def total_arm_tokens(arm: str) -> int:
        return sum(sum(getattr(r, arm).usage.values()) for r in runs)

    avg_tokens_vanilla = round(total_arm_tokens("vanilla") / n) if n else 0
    avg_tokens_mcp = round(total_arm_tokens("mcp") / n) if n else 0
    token_overhead_abs = avg_tokens_mcp - avg_tokens_vanilla
    token_overhead_pct = round(100 * token_overhead_abs / avg_tokens_vanilla, 1) if avg_tokens_vanilla else 0

    costs = cost_breakdown(result.answers, arm_pricing, judge_pricing)
    by_label = {row["label"]: row["_total_usd"] for row in costs}
    arm_rows = [by_label[label] for label, _purpose, _arm, priced_by in COST_ROWS if priced_by == "arm"]
    cost_arms = None if any(v is None for v in arm_rows) else sum(arm_rows)

    agents = [r.mcp.mcp_meta["agent"] for r in runs if r.mcp.mcp_meta and r.mcp.mcp_meta.get("agent")]
    agent_counts = dict(Counter(agents))
    routing_summary = ", ".join(f"{a}×{c}" for a, c in sorted(agent_counts.items(), key=lambda kv: -kv[1])[:4])

    # Distribution of routing paths — how many queries used a real cache hit
    # vs. the deterministic keyword fallback vs. meta-query. Surface this so
    # the report makes clear which slice of the bench reflects production
    # routing fidelity vs. the no-LLM-picker stand-in.
    routing_paths = [r.mcp.mcp_meta.get("routing_path", "unknown") for r in all_runs if r.mcp.mcp_meta]
    routing_path_counts = dict(Counter(routing_paths))
    routing_path_summary = ", ".join(
        f"{p}×{c}" for p, c in sorted(routing_path_counts.items(), key=lambda kv: -kv[1])
    )

    def median_lat(arm: str) -> int:
        vals = [getattr(r, arm).latency_ms for r in runs]
        return int(statistics.median(vals)) if vals else 0

    # Too many invalid queries decide nothing: the valid rest may be the short or easy ones.
    thin = coverage_problem(n, len(excluded))
    if not n:
        overall_winner = "insufficient"
        overall_winner_label = "Insufficient data"
        overall_winner_margin = f"no valid query of {len(all_runs)}"
    elif thin:
        overall_winner = "insufficient"
        overall_winner_label = "Insufficient data"
        overall_winner_margin = f"{thin}; valid: {mcp_wins} MCP, {vanilla_wins} Vanilla, {ties} ties"
    elif mcp_wins > vanilla_wins:
        overall_winner = "mcp"
        overall_winner_label = "MCP wins"
        overall_winner_margin = f"{mcp_wins} vs {vanilla_wins} ({ties} ties)"
    elif vanilla_wins > mcp_wins:
        overall_winner = "vanilla"
        overall_winner_label = "Vanilla wins"
        overall_winner_margin = f"{vanilla_wins} vs {mcp_wins} ({ties} ties)"
    else:
        overall_winner = "tie"
        overall_winner_label = "Overall: TIE"
        overall_winner_margin = f"{mcp_wins} MCP · {vanilla_wins} Vanilla · {ties} ties"

    summary = {
        "mcp_wins": mcp_wins,
        "vanilla_wins": vanilla_wins,
        "ties": ties,
        "contradictions": contradictions,
        "mcp_win_pct": round(100 * mcp_wins / n, 1) if n else 0,
        "overall_winner": overall_winner,
        "overall_winner_label": overall_winner_label,
        "overall_winner_margin": overall_winner_margin,
        "avg_tokens_vanilla": avg_tokens_vanilla,
        "avg_tokens_mcp": avg_tokens_mcp,
        "token_overhead_abs": token_overhead_abs,
        "token_overhead_pct": token_overhead_pct,
        "total_cost_usd": costs[-1]["total_usd"],
        "cost_arms_usd": usd(cost_arms),
        "cost_judge_usd": usd(by_label["Judge, both orders"]),
        "valid_n": n,
        "invalid_n": len(excluded),
        "median_latency_vanilla_ms": median_lat("vanilla"),
        "median_latency_mcp_ms": median_lat("mcp"),
        "routing_unique_agents": len(agent_counts),
        "routing_summary": routing_summary or "—",
        "routing_path_summary": routing_path_summary or "—",
        "routing_path_counts": routing_path_counts,
    }

    def _resolved_arm(winner: str, left_arm: str) -> str:
        """Map raw judge winner ('left'/'right'/'tie') to the actual arm name."""
        right_arm = "mcp" if left_arm == "vanilla" else "vanilla"
        if winner == "left":
            return left_arm
        if winner == "right":
            return right_arm
        return "tie"

    def _winner_corner(winner: str) -> str:
        """Display the raw judge pick in boxing terms — left/right corner ('tie' unchanged)."""
        if winner == "left":
            return "left corner"
        if winner == "right":
            return "right corner"
        return "tie"

    # Detect truncation: an arm hitting >= 98% of the max_tokens cap almost
    # certainly stopped at the limit rather than naturally completing.
    arm_max = result.config.get("max_tokens", 0)
    truncation_threshold = int(arm_max * 0.98) if arm_max else 0

    def _is_truncated(usage: dict[str, int]) -> bool:
        return arm_max > 0 and usage["output_tokens"] >= truncation_threshold

    def _cat_winner(margin: float) -> str:
        """Per-category Δ winner for badge colour — sign of (mcp - vanilla)."""
        return "mcp" if margin > 0 else "vanilla" if margin < 0 else "tie"

    truncation_count = 0
    per_query: list[dict[str, Any]] = []
    for r in all_runs:
        vanilla_truncated = _is_truncated(r.vanilla.usage)
        mcp_truncated = _is_truncated(r.mcp.usage)
        if vanilla_truncated or mcp_truncated:
            truncation_count += 1
        if r.verdict is None:
            per_query.append({
                "query": r.query, "query_preview": r.query[:120] + ("…" if len(r.query) > 120 else ""),
                "final_verdict": "invalid", "invalid": r.invalid, "contradicted": False,
                "vanilla_response": r.vanilla.response_text, "vanilla_usage": r.vanilla.usage,
                "vanilla_latency_ms": r.vanilla.latency_ms, "vanilla_truncated": vanilla_truncated,
                "mcp_response": r.mcp.response_text, "mcp_usage": r.mcp.usage,
                "mcp_latency_ms": r.mcp.latency_ms, "mcp_truncated": mcp_truncated,
                "mcp_meta": {"agent": "?", "tier": "?", "routing_path": "?", "skills_loaded": [],
                             "implants_loaded": [], "rules_loaded": [], **(r.mcp.mcp_meta or {})},
            })
            continue
        # Per-category (swap-averaged) scores per arm, None when the verdict is
        # unscored (missing scores); the template hides the table in that case.
        # Column sums equal vanilla_avg / mcp_avg by construction.
        cat_rows = per_criterion_breakdown(r.verdict.pos1.criterion_scores, r.verdict.pos2.criterion_scores, pos1_left_is="vanilla")
        category_scores = None
        if cat_rows is not None:
            category_scores = {
                "rows": [
                    {
                        "criterion": row["criterion"].replace("_", "-"),
                        "vanilla": f"{row['vanilla']:.1f}",
                        "mcp": f"{row['mcp']:.1f}",
                        "margin_str": f"{row['margin']:+.1f}",
                        "winner": _cat_winner(row["margin"]),
                    }
                    for row in cat_rows
                ],
                "total": {
                    "vanilla": f"{r.verdict.vanilla_avg:.1f}",
                    "mcp": f"{r.verdict.mcp_avg:.1f}",
                    "margin_str": f"{r.verdict.margin:+.1f}",
                    "winner": _cat_winner(r.verdict.margin),
                },
            }
        per_query.append({
            "query": r.query,
            "query_preview": r.query[:120] + ("…" if len(r.query) > 120 else ""),
            "final_verdict": r.verdict.final,
            "contradicted": r.verdict.contradicted,
            "margin": r.verdict.margin,
            "final_by_score": r.verdict.final_by_score,
            "margin_str": ("n/a" if r.verdict.margin is None else f"{r.verdict.margin:+.1f}"),
            "margin_scale": len(_CRITERIA) * (result.config.get("judge_score_max", JUDGE_SCORE_MAX) - JUDGE_SCORE_MIN),  # max |mcp−vanilla|: len(_CRITERIA) × (max − min)
            "category_scores": category_scores,
            "vanilla_response": r.vanilla.response_text,
            "vanilla_usage": r.vanilla.usage,
            "vanilla_latency_ms": r.vanilla.latency_ms,
            "vanilla_truncated": vanilla_truncated,
            "mcp_response": r.mcp.response_text,
            "mcp_usage": r.mcp.usage,
            "mcp_latency_ms": r.mcp.latency_ms,
            "mcp_truncated": mcp_truncated,
            "mcp_meta": r.mcp.mcp_meta or {"agent": "?", "tier": "?", "routing_path": "?", "skills_loaded": [], "implants_loaded": [], "rules_loaded": []},
            "judge_pos1": {
                "winner": r.verdict.pos1.winner,
                "winner_arm": _resolved_arm(r.verdict.pos1.winner, "vanilla"),
                "winner_corner": _winner_corner(r.verdict.pos1.winner),
                "reasoning": r.verdict.pos1.reasoning,
            },
            "judge_pos2": {
                "winner": r.verdict.pos2.winner,
                "winner_arm": _resolved_arm(r.verdict.pos2.winner, "mcp"),
                "winner_corner": _winner_corner(r.verdict.pos2.winner),
                "reasoning": r.verdict.pos2.reasoning,
            },
        })

    summary["truncation_count"] = truncation_count
    summary["arm_max_tokens"] = arm_max

    chart_data = {
        "win_rate": {
            "labels": ["MCP wins", "Vanilla wins", "Tie"],
            "values": [mcp_wins, vanilla_wins, ties],
        },
        "tokens": {
            "labels": ["Vanilla", "MCP"],
            "input": [round(tot("input_tokens", "vanilla") / n), round(tot("input_tokens", "mcp") / n)] if n else [0, 0],
            "output": [round(tot("output_tokens", "vanilla") / n), round(tot("output_tokens", "mcp") / n)] if n else [0, 0],
            "cache_read": [round(tot("cache_read_input_tokens", "vanilla") / n), round(tot("cache_read_input_tokens", "mcp") / n)] if n else [0, 0],
            "cache_creation": [round(tot("cache_creation_input_tokens", "vanilla") / n), round(tot("cache_creation_input_tokens", "mcp") / n)] if n else [0, 0],
        },
    }

    return {
        "date": dt.date.today().isoformat(),
        "model": result.config["model"],
        "judge_model": result.config["judge_model"],
        "judge_score_max": result.config.get("judge_score_max", JUDGE_SCORE_MAX),
        "judge_provider": result.config.get("judge_provider", result.config["provider"]),
        "cross_provider_judge": result.config.get("judge_provider") not in (None, result.config["provider"]),
        "provider": result.config["provider"],
        "provider_notes": result.config["provider_notes"],
        "n": n,
        "n_total": len(all_runs),
        "exclusions": [{"idx": r.idx, "query_preview": r.query[:80], "reason": r.invalid} for r in excluded],
        "provenance": result.config.get("models") or {},
        "answer_models": _answer_models(result.answers),
        "seed": result.config["seed"],
        "dataset_key": result.config["dataset"],
        "commit_sha": result.config.get("commit_sha", "unknown"),
        "summary": summary,
        "cost_breakdown": costs,
        "per_query": per_query,
        "chart_data": chart_data,
        "dataset_hash": result.dataset_hash,
        "generated_at": result.generated_at,
        "wall_time_s": round(result.wall_time_s, 1),
        "arm_pricing": arm_pricing,
        "judge_pricing": judge_pricing,
        "arm_pricing_note": _pricing_note(arm_pricing),
        "judge_pricing_note": _pricing_note(judge_pricing),
        "cross_provider_pricing": arm_pricing != judge_pricing,
    }


def render_html(result: BenchmarkResult, template_path: Path) -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(template_path.parent),
        autoescape=select_autoescape(["html", "j2"]),
        trim_blocks=False,
        lstrip_blocks=False,
    )
    tpl = env.get_template(template_path.name)
    return tpl.render(**build_template_context(result))


# --------------------------------------------------------------------------- #
# CLI / main
# --------------------------------------------------------------------------- #


def _git_sha() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, stderr=subprocess.DEVNULL)
        return out.decode().strip()
    except Exception:
        return "nogit"


async def main_async(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # Quiet noisy SDK loggers — keep our bench logger at INFO.
    for noisy in ("httpx", "httpcore", "openai", "anthropic", "urllib3", "datasets", "filelock"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # The installation's models.json is located before anything could read a project .env,
    # read once for the whole run and never written (docs/model-roles.md).
    snapshot = model_roles.load(model_roles.standalone_root())
    try:
        provider, arms, judge_provider, judge = resolve_run_models(args, snapshot=snapshot)
    except (model_roles.RoleError, ModelChoiceError) as error:
        raise SystemExit(f"[bench] {error}") from None

    queries = sample_queries(args.dataset, args.n, args.seed)
    ds_hash = dataset_hash(queries)

    print(
        f"[bench] provider={provider.name} model={arms.model} ({arms.source}, {arms.channel}) "
        f"judge_provider={judge_provider.name} judge_model={judge.model} ({judge.source}, {judge.channel}) "
        f"dataset={args.dataset} n={len(queries)} seed={args.seed} hash={ds_hash} "
        f"concurrency={args.concurrency}",
        file=sys.stderr,
    )
    for note in (arms.note, judge.note):
        if note:
            print(f"[bench] note: {note}", file=sys.stderr)
    for i, (s_idx, q) in enumerate(queries, 1):
        print(f"  [{i:>2}] (stream={s_idx}) {q[:100]}{'…' if len(q) > 100 else ''}", file=sys.stderr)

    if args.dry_run:
        print(f"[bench] --dry-run: skipping API calls", file=sys.stderr)
        return 0

    missing = missing_credentials(provider)
    if missing:
        raise SystemExit(f"{missing} not set in env (required for --provider {provider.name})")
    missing = missing_credentials(judge_provider)
    if missing:
        raise SystemExit(f"{missing} not set in env (required for --judge-provider {judge_provider.name})")

    async_client = provider.make_async_client()
    # Arms use only the async client; the judge runs synchronously inside
    # `asyncio.to_thread`, so it needs a sync client of the judge provider.
    # If judge_provider == arm provider, sharing one sync client is cheaper;
    # otherwise the arm's sync client would be created and never used.
    if judge_provider.name == provider.name:
        judge_sync_client = provider.make_sync_client()
    else:
        judge_sync_client = judge_provider.make_sync_client()
    # Pre-warm the SemanticRouter singleton before launching concurrent tasks.
    # `_get_router` is sync (no `await`) so under asyncio cooperative
    # scheduling it would be atomic anyway, but constructing it eagerly here
    # removes any ambiguity and avoids the first-query latency spike.
    _get_router()
    semaphore = asyncio.Semaphore(args.concurrency)
    ledger = Ledger()
    # --judge-max-tokens stays an explicit choice; otherwise the judge's call sizes its budget: room to
    # reason for a judge that reasons (`Call.budget`).
    judge_max_tokens = args.judge_max_tokens if args.judge_max_tokens is not None else judge.call(PAIRWISE).budget
    plan = RunPlan(
        provider=provider, async_client=async_client, arms=arms, judge_provider=judge_provider,
        judge_sync_client=judge_sync_client, judge=judge, ledger=ledger,
        # The picker's catalog is read once, at the first pick of this run, and stays the run's.
        picker=AgentPicker(provider, async_client, arms.model, lambda: _get_router().get_agent_catalog(),
                           call=arms.call(PICKER, ledger=ledger)),
        max_tokens=args.max_tokens, judge_max_tokens=judge_max_tokens,
    )

    t0 = time.perf_counter()
    if provider.name == "local" and judge_provider.name == "local" and judge.model != arms.model:
        runs = await run_answers_then_judge(queries, plan=plan, semaphore=semaphore)
    else:
        runs = await asyncio.gather(*[
            run_one_query(idx=i, stream_idx=s_idx, query=q, plan=plan, semaphore=semaphore)
            for i, (s_idx, q) in enumerate(queries, 1)
        ])
    wall = time.perf_counter() - t0

    # Arm vs judge pricing is split so cross-provider / different-model judge
    # runs bill each role against its own rates; an unknown price stays unknown.
    result = BenchmarkResult(
        config={
            "provider": provider.name,
            "provider_notes": provider.notes,
            "model": arms.model,
            "judge_provider": judge_provider.name,
            "judge_model": judge.model,
            "seed": args.seed,
            "dataset": args.dataset,
            "commit_sha": _git_sha(),
            "max_tokens": args.max_tokens,
            # The judge's budget and that of a retry after a cut verdict: judge facts that
            # bench_significance compares, since a cut verdict makes its query invalid.
            "judge_max_tokens": judge_max_tokens,
            "judge_retry_max_tokens": retry_budget(judge_max_tokens),
            "judge_score_max": JUDGE_SCORE_MAX,
            "rubric_version": rubric_version(judge_user_prompt("{query}", "{left}", "{right}")),
            "concurrency": args.concurrency,
            # What each role ran with, for the report and for bench_significance's
            # comparability check: provider, channel, model, source, profile, effort,
            # schema mode, thinking, the picker's budget, temperature, scope and price,
            # never a key or an address.
            "models": {"arms": arms.facts(), "judge": judge.facts()},
        },
        runs=runs,
        dataset_hash=ds_hash,
        wall_time_s=wall,
        arm_pricing=arms.pricing,
        judge_pricing=judge.pricing,
        answers=ledger.answers(),
    )

    template_path = REPO_ROOT / "evals" / "templates" / "report.html.j2"
    html = render_html(result, template_path)

    if args.out:
        out_path = Path(args.out)
    else:
        # Timestamp (not just date) so repeated same-day runs don't overwrite.
        stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        out_path = REPO_ROOT / "evals" / "reports" / f"{stamp}_mcp_vs_vanilla_{provider.name}.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")

    valid = [r for r in runs if r.verdict is not None]
    if args.save_json:
        json_path = out_path.with_suffix(".json")
        json_path.write_text(json.dumps({
            "config": result.config,
            "dataset_hash": result.dataset_hash,
            "wall_time_s": result.wall_time_s,
            "generated_at": result.generated_at,
            "arm_pricing": result.arm_pricing,
            "judge_pricing": result.judge_pricing,
            "coverage": {"queries": len(runs), "valid": len(valid), "invalid": len(runs) - len(valid)},
            "answers": result.answers,
            "runs": [
                {
                    "idx": r.idx,
                    "stream_idx": r.stream_idx,
                    "query": r.query,
                    "vanilla": asdict(r.vanilla),
                    "mcp": asdict(r.mcp),
                    "verdict": {"final": "invalid", "reason": r.invalid} if r.verdict is None else {
                        "final": r.verdict.final,
                        "contradicted": r.verdict.contradicted,
                        "margin": r.verdict.margin,
                        "final_by_score": r.verdict.final_by_score,
                        "mcp_avg": r.verdict.mcp_avg,
                        "vanilla_avg": r.verdict.vanilla_avg,
                        "total_usage": r.verdict.total_usage,
                        "pos1": asdict(r.verdict.pos1),
                        "pos2": asdict(r.verdict.pos2),
                    },
                }
                for r in result.runs
            ],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[bench] wrote raw JSON → {json_path}", file=sys.stderr)

    print(f"[bench] wrote report → {out_path}", file=sys.stderr)
    print(
        f"[bench] wall={wall:.1f}s · valid={len(valid)}/{len(runs)} "
        f"· mcp_wins={sum(1 for r in valid if r.verdict.final == 'mcp')}/{len(valid)} "
        f"· contradictions={sum(1 for r in valid if r.verdict.contradicted)}",
        file=sys.stderr,
    )
    return 0


def resolve_run_models(args: argparse.Namespace, *, snapshot: model_roles.Snapshot):
    """The arm provider and model and the judge provider and model of a run, resolved once.

    Precedence inside each role: a CLI flag, then JUDGE_PROVIDER or JUDGE_MODEL (a judge model of
    another provider than the run's judge is not taken; local and OpenRouter runs ignore both),
    then the eval role (models.json, then the built-in model). --model stays the picker's model
    too: the picker is the arm model, as in production. The judge gives pairwise verdicts only.
    """
    provider = get_provider(args.provider)
    judge_provider_name = args.judge_provider or judge_env_default("JUDGE_PROVIDER", args.provider) or args.provider
    judge_provider = get_provider(judge_provider_name)
    arms = resolve_model(provider, "responder", args.model, snapshot=snapshot, purposes=(GENERATION, PICKER))
    judge = resolve_model(judge_provider, "judge", args.judge_model or judge_model_env(judge_provider.name),
                          snapshot=snapshot, purposes=(PAIRWISE,))
    return provider, arms, judge_provider, judge


def preflight_choice(argv: list[str]) -> list[str]:
    """What a run with `argv` would use: arm provider, arm model, judge provider, judge model.

    scripts/eval.sh asks for this before its proxy and SDK checks, so the shell checks the choice
    this runner makes (both flag spellings, JUDGE_PROVIDER and JUDGE_MODEL, models.json) instead
    of guessing it. It only reads; no request is sent. --help or a bad flag exits without output.
    """
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        args = parse_args(argv)
    snapshot = model_roles.load(model_roles.standalone_root())
    provider, arms, judge_provider, judge = resolve_run_models(args, snapshot=snapshot)
    return [provider.name, arms.model, judge_provider.name, judge.model]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="run_mcp_vs_vanilla", description=__doc__)
    p.add_argument("--n", type=int, default=10, help="number of queries to sample (default: 10)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument(
        "--provider",
        default="openai",
        choices=["openai", "anthropic", "local"],
        help="LLM provider for both arms and judge (default: openai)",
    )
    p.add_argument("--model", default=None,
                   help="model under test for both arms and the agent picker (default: the provider's responder "
                        "role, see docs/model-roles.md)")
    p.add_argument(
        "--judge-provider", "--judge_provider",
        default=None,
        choices=["openai", "anthropic", "local"],
        help="separate provider for judge (default: same as --provider). Use to break self-judging bias OR to escape model-specific structured-output bugs (e.g. Gemini → claude-sonnet-4-6 judge).",
    )
    p.add_argument("--judge-model", "--judge_model", default=None,
                   help="judge model (default: JUDGE_MODEL when it belongs to the judge provider, then the "
                        "judge role)")
    p.add_argument(
        "--dataset",
        default="wildbench",
        choices=sorted(DATASETS),
        help="HF source dataset (default: wildbench — open; use lmsys_chat_1m only if you have HF_TOKEN with access)",
    )
    p.add_argument(
        "--max-tokens", "--max_tokens",
        type=int,
        default=8192,
        help="max_tokens cap for each arm response (default: 8192). Long-form prompts (essays, code reviews) "
        "can hit the cap; check the report for the ⚠ TRUNCATED badge. Cost is 'up to' — most responses use less.",
    )
    p.add_argument(
        "--judge-max-tokens", "--judge_max_tokens",
        type=int,
        default=None,
        help="max_tokens for each judge call (default: sized by the judge's call, 4096 where it cannot reason and "
             "16000 from reasoning effort low on or for a Claude model that thinks by default); a verdict the "
             "budget cut is retried once with twice the budget",
    )
    p.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="max queries in flight simultaneously (default: 8). Each query uses 2 arm + 2 judge API calls.",
    )
    p.add_argument("--out", help="output HTML path (default: evals/reports/<date>_<HHMMSS>_mcp_vs_vanilla_<provider>.html)")
    p.add_argument("--save-json", "--save_json", action="store_true", help="also dump raw run data as <out>.json")
    p.add_argument("--dry-run", "--dry_run", action="store_true", help="sample queries and print them; no API calls")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
