"""
Provider abstraction: OpenAI vs Anthropic vs a local OpenAI-compatible server.

All providers expose the same surface:
  - async `complete(client, model, query, system_prompt | None, max_tokens, *, call) -> (text, usage_dict, latency_ms)`
  - sync `call_judge(client, query, left, right, model, system_prompt, max_tokens, verdict_schema, *, call) -> (payload_dict, usage_dict)`
  - `pricing` dict (USD per 1M tokens, an estimate)
  - `default_model` / `default_judge_model`
  - client factories, which import the SDK only when a client is built

`call` (a `Call`) names what the request is for: generation, picker, pairwise or
grader, the call modes of the eval roles in src/model_roles.py. Nothing infers the
purpose from a token budget or from whether a call samples. `resolve_model` fixes a
run's model for each role once, from an explicit choice, the installation's
models.json or the built-in model, and builds the calls that follow its profile.

Every answer goes into the call's `Ledger` as it arrives, before its text is parsed,
so a retry or an unparseable verdict is counted too. An answer that cannot be used
(refused, empty, cut off before any text) raises `InvalidAnswer`: it is never a
FAIL, a tie, a win or a loss.

Usage normalisation:
  All token counts are mapped to a unified 4-field dict so the rest of the
  runner / report does not need to know which provider produced them:
    {input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens}

  For OpenAI, `prompt_tokens` counts every input token, so the cached tokens it
  reports (`prompt_tokens_details.cached_tokens`) and the tokens it wrote to the
  cache (`prompt_tokens_details.cache_write_tokens`) are taken out of
  `input_tokens` and become `cache_read_input_tokens` and
  `cache_creation_input_tokens`, each billed at its own rate.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from evals.judges.pairwise_judge import (
    JudgeTruncated, JudgeValidationError, _validate_verdict_payload, strict_schema,
)
from src import model_roles


# --------------------------------------------------------------------------- #
# Agentic-harness contamination
# --------------------------------------------------------------------------- #
# The benchmark sends NO `tools`, so a clean Messages API completion can never
# contain tool-call XML or injected system-reminders. When the configured
# backend is an agentic relay (e.g. a Claude-Code-style proxy), it occasionally
# leaks that scaffolding into a plain completion — e.g.
# `<invocation><parameter name="command">pwd</parameter></invocation>` or a
# hallucinated `<system-reminder>...`. These markers detect that leak so the
# runner can re-roll the call and capture a faithful answer instead of garbage.
_HARNESS_ARTIFACT_MARKERS: tuple[str, ...] = (
    "<invocation>",
    "</invocation>",
    "<parameter name=",
    "<system-reminder>",
    "</system-reminder>",
    "<function_calls>",
    "<invoke name=",
    "antml:invoke",
    "antml:parameter",
)


def has_harness_artifacts(text: str | None) -> bool:
    """True if `text` carries agentic-harness scaffolding leaked by the backend.

    High-specificity multi-char markers only — legitimate content that uses `<`
    in code (generics, ``<summary>``, ``a < b``) does not match.
    """
    return bool(text) and any(m in text for m in _HARNESS_ARTIFACT_MARKERS)


class ContaminatedResponseError(RuntimeError):
    """An arm completion leaked agentic-harness scaffolding instead of a faithful
    answer. Raised so the runner re-rolls the call — the leak is intermittent
    backend behavior, the same class as the judge's malformed-verdict case.
    Subclasses RuntimeError; fail-fast survives once retries are exhausted.
    """


class InvalidAnswer(RuntimeError):
    """An answer that cannot be used: refused, without text, or cut off before any text.

    The measurement it belongs to is invalid and left out of every aggregate, never made a
    FAIL, a tie, a win or a loss; its usage is already in the ledger.
    """


# --------------------------------------------------------------------------- #
# Call purposes and the answer ledger
# --------------------------------------------------------------------------- #

# What a request is for: the call modes of the eval roles in src/model_roles.py. The responder
# answers (generation) and picks an agent (picker); the judge compares two answers (pairwise)
# and grades one A/B answer PASS or FAIL (grader).
GENERATION, PICKER, PAIRWISE, GRADER = "generation", "picker", "pairwise", "grader"
PURPOSES = (GENERATION, PICKER, PAIRWISE, GRADER)
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")

# The budgets of the two calls that answer in a few words: the agent picker names an agent, the
# A/B grader gives PASS or FAIL and one sentence. They hold where the call cannot reason: effort
# none or no reasoning on the OpenAI API, a local or OpenRouter model (their picks and grades never
# think), a Claude model that does not think by default. The budget of answers is the run's own
# (--max-tokens); a pairwise verdict's is the run's --judge-max-tokens when given.
SHORT_BUDGETS = {PICKER: 32, GRADER: 300}
# A pairwise verdict that cannot reason: ten scores and the reasons for them fit in 4,096 tokens.
PAIRWISE_BUDGET = 4096
# A call that reasons spends hidden reasoning from the same budget (OpenAI counts reasoning tokens
# in max_completion_tokens, Anthropic counts thinking in max_tokens) and can end before any visible
# text, so it gets room for its effort: a picker or grader 4096 at effort minimal or low, and
# 16,000 above it, which covers a Claude model that thinks by default at its default effort
# (high, medium on Opus 5.5 and Haiku 5.5: platform.claude.com effort, read 2026-12-16) and stays
# below the Anthropic SDK's limit for a request that does not stream (about 21,333 tokens). The
# pairwise judge reasons over two answers of up to --max-tokens each before its verdict, so it gets
# 16,000 from effort low on, and the runner retries a verdict that its budget cut (finish_reason
# length) once with twice the budget (run_mcp_vs_vanilla.JUDGE_RETRY_FACTOR).
LOW_EFFORT_BUDGET = 4096
HIGH_EFFORT_BUDGET = 16_000


@dataclass(frozen=True)
class Call:
    """How a run sends the requests of one purpose, fixed when the run starts.

    `effort` is the OpenAI `reasoning_effort` the request sends (None sends none), `strict`
    sends a pairwise verdict schema in strict mode, `ledger` receives every answer before its
    text is parsed, `label` names the arm a generation answer belongs to, and `thinks` marks a
    Claude model that thinks by default, since the request sends no thinking field.
    """
    purpose: str
    effort: str | None = None
    strict: bool = False
    ledger: "Ledger | None" = None
    label: str | None = None
    thinks: bool = False

    def __post_init__(self) -> None:
        if self.purpose not in PURPOSES:
            raise ValueError(f"unknown call purpose {self.purpose!r}; one of {PURPOSES}")

    @property
    def samples(self) -> bool:
        """Only answers sample; picks, grades and verdicts decode greedily."""
        return self.purpose == GENERATION

    @property
    def budget(self) -> int:
        """max_tokens of a picker, grader or pairwise call: its own budget unless the call can reason.

        A reasoning picker or grader gets 4,096 tokens at effort minimal or low and 16,000 above;
        a reasoning pairwise judge 16,000 from effort low on. Answers take the run's --max-tokens.
        """
        if self.purpose == GENERATION:
            raise ValueError("a generation call takes the run's own budget (--max-tokens)")
        if self.thinks:
            return HIGH_EFFORT_BUDGET
        if self.effort in (None, "none"):
            return SHORT_BUDGETS.get(self.purpose, PAIRWISE_BUDGET)
        if self.effort == "minimal" or (self.effort == "low" and self.purpose != PAIRWISE):
            return LOW_EFFORT_BUDGET
        return HIGH_EFFORT_BUDGET


class Ledger:
    """Every actual answer of one run, recorded as it arrives, before its text is parsed.

    A retry, an unparseable verdict and each judge position is an answer of its own; a cache hit
    or a reused record makes no request and adds none. With `path`, each answer is also appended
    to that JSONL file, so a resumed run adds to the earlier answers instead of counting them again.
    """

    def __init__(self, path: Path | None = None):
        self.path = path
        self._answers: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, call: Call, provider: str, requested: str, model: str | None,
               usage: dict[str, int] | None, finish: str | None) -> None:
        entry = {"purpose": call.purpose, "label": call.label, "provider": provider, "requested": requested,
                 "model": model, "usage": usage, "finish": finish}
        with self._lock:
            self._answers.append(entry)
            if self.path is not None:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def answers(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._answers)

    @staticmethod
    def read(path: Path) -> list[dict[str, Any]]:
        """The answers a ledger file holds; a line cut off by a kill is dropped."""
        if not path.exists():
            return []
        found = []
        for line in path.read_text(encoding="utf-8").split("\n"):
            if line.strip():
                try:
                    found.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return found


def _text_or_none(value) -> str | None:
    return value if isinstance(value, str) else None


def _record(call: Call, provider: str, requested: str, response, finish, normalise) -> dict[str, int]:
    """Put one answer in the call's ledger before its text is read; return its usage.

    The usage returned for display is zero where the response reports none, but the ledger
    keeps None there: a missing usage is an unknown cost, not a free answer.
    """
    raw = getattr(response, "usage", None)
    usage = normalise(raw)
    if call.ledger is not None:
        call.ledger.record(call, provider, requested, _text_or_none(getattr(response, "model", None)),
                           None if raw is None else usage, _text_or_none(finish))
    return usage


# --------------------------------------------------------------------------- #
# Usage normalisation
# --------------------------------------------------------------------------- #


def normalise_usage_anthropic(usage) -> dict[str, int]:
    return {
        "input_tokens": getattr(usage, "input_tokens", 0) or 0,
        "output_tokens": getattr(usage, "output_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
        "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
    }


def normalise_usage_openai(usage) -> dict[str, int]:
    # prompt_tokens holds the cached tokens and those written to the cache, each billed at its own
    # rate: the input that remains is billed at the input rate (prompt caching guide,
    # developers.openai.com, read 2026-12-16).
    prompt = getattr(usage, "prompt_tokens", 0) or 0
    completion = getattr(usage, "completion_tokens", 0) or 0
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", 0) if details else 0) or 0
    written = (getattr(details, "cache_write_tokens", 0) if details else 0) or 0
    return {
        "input_tokens": max(0, prompt - cached - written),
        "output_tokens": completion,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": cached,
    }


# --------------------------------------------------------------------------- #
# Pricing (USD per 1M tokens)
#
# The table is an estimate, never a confirmed tariff: a confirmed rate, with its unit
# and date, comes only from a paid role's verified record in models.json
# (`resolve_model`). Reports mark which one they used and show an unknown cost as
# unknown, never as a stand-in rate.
# --------------------------------------------------------------------------- #


# Per-model pricing (USD per 1M tokens), an estimate. `cache_creation` is the rate of a token
# written to the cache. Cache write rates for Anthropic follow the standard 1.25x input pattern
# (reasoned, not verified for each model).
MODEL_PRICING: dict[str, dict[str, float]] = {
    # OpenAI: gpt-6-luna, gpt-6.2-sol, gpt-6.3-astra, gpt-5.5 and gpt-4o read on their
    # developers.openai.com model pages on 2026-12-15, and the GPT-6 cache writes (the default
    # 30-minute retention) on 2026-12-16; the others earlier. A model before GPT-5.6 bills a token
    # written to the cache at its input rate (prompt caching guide, read 2026-12-16).
    "gpt-6-luna": {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_creation": 0.125},
    "gpt-6.2-sol": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_creation": 2.50},
    "gpt-6.3-astra": {"input": 8.00, "output": 40.00, "cache_read": 0.40, "cache_creation": 10.00},
    "gpt-4o": {"input": 2.50, "output": 10.00, "cache_read": 1.25, "cache_creation": 2.50},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60, "cache_read": 0.075, "cache_creation": 0.15},
    "gpt-5.5": {"input": 5.00, "output": 30.00, "cache_read": 0.50, "cache_creation": 5.00},
    "gpt-5.5-pro": {"input": 30.00, "output": 180.00, "cache_read": 3.00, "cache_creation": 30.00},

    # Anthropic: input and output of claude-sonnet-5-5, claude-sonnet-4-6 and claude-opus-4-8,
    # and the Sonnet 5.5 cache read rate, read on platform.claude.com on 2026-12-15.
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_read": 0.10, "cache_creation": 2.50},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00, "cache_read": 0.10, "cache_creation": 1.25},
    "claude-sonnet-4-6": {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_creation": 3.75},
    "claude-sonnet-4-5": {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_creation": 3.75},
    "claude-opus-4-8": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_creation": 6.25},
    "claude-opus-4-7": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_creation": 6.25},
    "claude-opus-4-6": {"input": 5.00, "output": 25.00, "cache_read": 0.50, "cache_creation": 6.25},

    # Google Gemini, from ai.google.dev/gemini-api/docs/pricing (standard tier, prompts up to 200K).
    # Routed through OPENAI_BASE_URL when a local proxy exposes an OpenAI-compatible /v1 endpoint;
    # Gemini doesn't bill cache creation separately, so a token written to a cache costs the input rate.
    #
    # Some local proxies expose their own aliases (e.g. `gemini-3-pro-high`) that map to Google
    # models with specific reasoning-effort tiers. Pricing below uses Google's published Pro / Flash
    # rates as estimates; costs through a subscription-relaying proxy are phantom anyway.
    "gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00, "cache_read": 0.20, "cache_creation": 2.00},
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50, "cache_read": 0.025, "cache_creation": 0.25},
    "gemini-3-pro-high": {"input": 2.00, "output": 12.00, "cache_read": 0.20, "cache_creation": 2.00},
    "gemini-3-pro-low": {"input": 2.00, "output": 12.00, "cache_read": 0.20, "cache_creation": 2.00},
    "gemini-3.1-pro-low": {"input": 2.00, "output": 12.00, "cache_read": 0.20, "cache_creation": 2.00},
    "gemini-3.1-pro-high": {"input": 2.00, "output": 12.00, "cache_read": 0.20, "cache_creation": 2.00},
    "gemini-3.5-flash-low": {"input": 0.25, "output": 1.50, "cache_read": 0.025, "cache_creation": 0.25},
    "gemini-3-flash": {"input": 0.25, "output": 1.50, "cache_read": 0.025, "cache_creation": 0.25},
}
RATE_KEYS = ("input", "output", "cache_read", "cache_creation")


LOCAL_PRICING: dict[str, Any] = {"input": 0.0, "output": 0.0, "cache_read": 0.0, "cache_creation": 0.0,
                                 "basis": "local: no per-token price"}


def get_pricing(model: str, provider: str | None = None) -> dict[str, Any] | None:
    """Estimated rates for `model` (USD per 1M tokens) with their `basis`, or None when unknown.

    An exact ID uses its own row; a dated snapshot of a listed alias (`gpt-4o-2024-11-20`) uses
    the alias's row, marked as that alias's price. Any other model has no known price: no high
    stand-in replaces it, so a report shows its cost as unknown. Models served by the `local`
    provider cost nothing per token whatever their tag (`qwen3:8b`).
    """
    if provider == "local":
        return LOCAL_PRICING
    if model in MODEL_PRICING:
        return {**MODEL_PRICING[model], "basis": "estimate: the code's price table"}
    # A dated snapshot maps to its alias. Longest alias first, so `gpt-5.5-pro-2026-01-01`
    # matches `gpt-5.5-pro`, not `gpt-5.5`.
    for alias, pricing in sorted(MODEL_PRICING.items(), key=lambda item: len(item[0]), reverse=True):
        if model.startswith((alias + "-", alias + "@")):
            return {**pricing, "basis": f"estimate: the code's price of {alias}"}
    return None


_CACHE_RATE_NAMES = {"cache_read": "cached input", "cache_creation": "cache writes"}


def confirmed_pricing(record: Mapping[str, Any] | None, model: str) -> dict[str, Any] | None:
    """The rates a verified role record carries for `model`, with the basis of each, or None.

    A record confirms input and output, and a cache rate (`cache_read` for cached input,
    `cache_creation` for a cache write) only when it holds one. A cache rate it lacks comes from the
    code's table, labelled an estimate, or is unknown where the table has no row: a mixed set never
    reads as confirmed as a whole.
    """
    price = (record or {}).get("price") if (record or {}).get("model") == model else None
    if not price:
        return None
    estimate = get_pricing(model) or {}
    rates: dict[str, Any] = {"input": float(price["input"]), "output": float(price["output"])}
    confirmed, estimated, unknown = ["input", "output"], [], []
    for key, name in _CACHE_RATE_NAMES.items():
        if price.get(key) is not None:
            rates[key] = float(price[key])
            confirmed.append(name)
        else:
            rates[key] = estimate.get(key)
            (estimated if rates[key] is not None else unknown).append(name)
    checked = f"{price['unit']}, checked {price['checked_at']}"
    if not (estimated or unknown):
        return {**rates, "basis": f"confirmed: models.json, {checked}"}
    basis = [f"confirmed: models.json for {_listing(confirmed)}, {checked}"]
    basis += [f"estimated: the code's price table for {_listing(estimated)}"] if estimated else []
    basis += [f"unknown: {_listing(unknown)}"] if unknown else []
    return {**rates, "basis": "; ".join(basis)}


def _listing(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def spend(answers: list[Mapping[str, Any]], pricing: Mapping[str, Any] | None) -> dict[str, Any]:
    """Answers, tokens and cost of answers from one model.

    Each cost component is None (unknown) when its rate is unknown and tokens used it; every
    component is None when an answer reported no usage, since a missing usage is an unknown cost,
    not a free answer.
    """
    tokens = {key: 0 for key in USAGE_KEYS}
    without_usage = 0
    for answer in answers:
        usage = answer.get("usage")
        if usage is None:
            without_usage += 1
            continue
        for key in USAGE_KEYS:
            tokens[key] += int(usage.get(key, 0) or 0)
    parts: dict[str, float | None] = {}
    for rate_key, token_key in zip(RATE_KEYS, ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                "cache_creation_input_tokens")):
        rate = None if pricing is None else pricing.get(rate_key)
        if without_usage or (rate is None and (tokens[token_key] or pricing is None)):
            parts[rate_key] = None
        else:
            parts[rate_key] = tokens[token_key] / 1_000_000 * (rate or 0.0)
    total = None if any(value is None for value in parts.values()) else sum(parts.values())
    return {"answers": len(answers), "without_usage": without_usage, **tokens, "usd": parts, "total_usd": total,
            "basis": None if pricing is None else pricing.get("basis")}


def usd(value: float | None) -> str:
    return "unknown" if value is None else f"${value:.4f}"


def cost_rows(answers: list[Mapping[str, Any]],
              rows: list[tuple[str, str, str | None, Mapping[str, Any] | None]]) -> list[dict[str, Any]]:
    """A cost table: one row per (title, purpose, answer label or None for any, pricing), then TOTAL.

    Each row counts every answer of its purpose (and label) the run received, from the ledger:
    a retry, an unparseable reply and each judge position included. A component is unknown when
    its rate is, every component of a row is unknown when an answer reported no usage, and TOTAL
    is then unknown too, never a partial sum shown as the whole.
    """
    spent = []
    for title, purpose, label, pricing in rows:
        chosen = [a for a in answers if a.get("purpose") == purpose and (label is None or a.get("label") == label)]
        spent.append({"label": title, **spend(chosen, pricing)})
    token_keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    totals = {"label": "TOTAL", "answers": sum(r["answers"] for r in spent),
              "without_usage": sum(r["without_usage"] for r in spent),
              **{key: sum(r[key] for r in spent) for key in token_keys},
              "usd": {key: None if any(r["usd"][key] is None for r in spent) else sum(r["usd"][key] for r in spent)
                      for key in RATE_KEYS},
              "total_usd": None if any(r["total_usd"] is None for r in spent) else sum(r["total_usd"] for r in spent)}
    return [{"label": r["label"], "answers": r["answers"], "without_usage": r["without_usage"],
             "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
             "cache_read_tokens": r["cache_read_input_tokens"], "cache_creation_tokens": r["cache_creation_input_tokens"],
             "input_usd": usd(r["usd"]["input"]), "output_usd": usd(r["usd"]["output"]),
             "cache_read_usd": usd(r["usd"]["cache_read"]), "cache_creation_usd": usd(r["usd"]["cache_creation"]),
             "total_usd": usd(r["total_usd"]), "_total_usd": r["total_usd"]} for r in [*spent, totals]]


# Provider-level estimates for each provider's built-in model.
PRICING: dict[str, dict[str, Any] | None] = {
    "openai": get_pricing(model_roles.ROLES["openai.direct.eval.responder"].builtin),
    "anthropic": get_pricing(model_roles.ROLES["anthropic.direct.eval.responder"].builtin),
    "local": LOCAL_PRICING,
}


# --------------------------------------------------------------------------- #
# Request parameters per model
# --------------------------------------------------------------------------- #


class ModelChoiceError(ValueError):
    """A model cannot serve a role the way the run would call it; the run stops before any request."""


# What each OpenAI role profile of src/model_roles.py sends as reasoning_effort. The lead agent
# verifies every call mode of a profile before a model joins its role, so a role's own model
# sends its profile's effort as is.
OPENAI_PROFILE_EFFORTS = {"openai_responder_none": "none", "openai_judge_low": "low"}

# The reasoning efforts the OpenAI API takes per model family, lowest first; () is a model
# without reasoning, and a model no pattern matches is unknown and gets no reasoning parameter,
# as unknown models always did. Read on developers.openai.com on 2026-12-15: the gpt-6-luna,
# gpt-6.2-sol, gpt-6.3-astra, gpt-5.5, gpt-5 and gpt-4o model pages, the reasoning guide
# (GPT-6.1 Sol and GPT-6 Astra take no none) and the deployment checklist (6.2 Sol requires at
# least low; 6.1 Terra and 6 Luna take none). Other gpt-5.x keep the none they were sent before;
# the o-series pages list no efforts any more (every o-series model is shut down), so their low
# is recalled, not re-read.
_OPENAI_EFFORTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (re.compile(pattern), efforts) for pattern, efforts in (
        (r"gpt-\d+(?:\.\d+)*-(?:luna|terra)", ("none", "low", "medium", "high", "xhigh", "max")),
        (r"gpt-\d+(?:\.\d+)*-(?:sol|astra)", ("low", "medium", "high", "xhigh", "max")),
        (r"gpt-5\.\d+(?:-[a-z0-9.-]+)?", ("none", "low", "medium", "high", "xhigh")),
        (r"gpt-5(?:-mini|-nano|-pro)?(?:-\d{4}-\d{2}-\d{2})?", ("minimal", "low", "medium", "high")),
        (r"o\d+(?:-[a-z0-9.-]+)?", ("low", "medium", "high")),
        (r"gpt-4o(?:-[a-z0-9.-]+)?|gpt-4\.1(?:-[a-z0-9.-]+)?|gpt-4(?:-[a-z0-9.-]+)?|gpt-3\.5(?:-[a-z0-9.-]+)?", ()),
    ))


def openai_efforts(model: str) -> tuple[str, ...] | None:
    """The reasoning efforts `model` takes on the OpenAI API, () for none, None when unknown."""
    for pattern, efforts in _OPENAI_EFFORTS:
        if pattern.fullmatch(model.lower()):
            return efforts
    return None


def openai_effort(model: str, profile_effort: str | None = None) -> str | None:
    """The reasoning_effort a request for `model` sends.

    A role's own model sends its profile's effort, refused only when the model's documented
    efforts exclude it. Any other model sends the lowest effort it takes, so a model that takes
    none still sends none and one that does not (GPT-6.x Sol and Astra) sends low; a model
    without reasoning, or one the table does not know, sends nothing.
    """
    efforts = openai_efforts(model)
    if profile_effort is not None:
        if efforts is not None and profile_effort not in efforts:
            raise ModelChoiceError(f"{model} does not take reasoning effort {profile_effort!r}, which its role's "
                                   "profile sends: choose another model or fix the role's record")
        return profile_effort
    return efforts[0] if efforts else None


def _claude_version(model: str) -> tuple[int, int] | None:
    """(major, minor) of a Claude model ID: claude-sonnet-4-6 is (4, 6), claude-3-7-sonnet-20250219 (3, 7)."""
    match = re.search(r"(?:^|-)(\d{1,2})(?:-(\d{1,2}))?(?=-|$)", model.lower().removeprefix("claude-"))
    return None if match is None else (int(match.group(1)), int(match.group(2) or 0))


def _supports_temperature_anthropic(model: str) -> bool:
    """False if the model REJECTS a `temperature` other than its default.

    platform.claude.com (model deprecations, read 2026-12-15): API versions before 2026-10-21
    return 400 for a non-default temperature on Claude 4.7 and later models and on Claude Mythos
    Preview. Older models (Sonnet 4.6, Haiku 4.5, Opus 4.6) still accept `temperature=0`,
    confirmed by an N=30 Sonnet 4.6 bench run. A model whose version cannot be read is denied.
    """
    version = _claude_version(model)
    return version is not None and version < (4, 7)


def _anthropic_api_takes_temperature() -> bool:
    """Whether the installed Anthropic SDK still sends API version 2023-06-01.

    SDK 2.0 and later send 2026-10-21, which returns 400 for temperature, top_p and top_k at any
    value and has no such parameters (platform.claude.com migration guide for 2026-10-21, read
    2026-12-15). Such a run samples at the default temperature, and its provenance says so.
    """
    try:
        import anthropic
    except ImportError:
        return False
    major = str(getattr(anthropic, "__version__", "0")).split(".", 1)[0]
    return major.isdigit() and int(major) < 2


def anthropic_temperature(model: str) -> float | None:
    """The temperature an Anthropic request for `model` sends: 0 where both the SDK's API version
    and the model accept it, else None (the default)."""
    return 0.0 if _anthropic_api_takes_temperature() and _supports_temperature_anthropic(model) else None


# Claude models whose API rejects tool_choice `any` and `tool` with 400 whatever the thinking
# settings ("Forcing tool use", platform.claude.com define-tools, read 2026-12-15). The Anthropic
# pairwise judge and the routing labeler force their tool, so these models cannot serve them; the
# A/B grader sends no tool and may use them.
_FORCED_TOOL_USE_REJECTED = re.compile(r"claude-(?:sonnet-5-5|opus-5-5|fable-5-[12]|mythos-5-[12])(?:-.*)?")


def rejects_forced_tool_use(model: str) -> bool:
    return bool(_FORCED_TOOL_USE_REJECTED.fullmatch(model.lower()))


def thinks_by_default(model: str) -> bool:
    """Whether a Claude model thinks when the request sends no thinking field.

    platform.claude.com (thinking, read 2026-12-16): thinking is on by default on Claude 5 and later
    models and on Claude Mythos Preview, and off on Claude Opus 4.8, Sonnet 4.6 and earlier models.
    """
    version = _claude_version(model)
    if version is None:
        return model.lower().startswith("claude-mythos-preview")
    return version >= (5, 0)


# --------------------------------------------------------------------------- #
# Shared judge user-prompt template
# --------------------------------------------------------------------------- #


def judge_user_prompt(query: str, left: str, right: str) -> str:
    # The instruction is provider-neutral: Anthropic submits via the
    # `submit_verdict` tool (tool_choice forces it), and OpenAI returns a
    # JSON object via `response_format=json_schema`. Either path is "matching
    # the verdict schema", so we phrase it that way to avoid telling the
    # OpenAI path it can call a tool that the request never declared.
    return (
        f"USER QUERY:\n{query}\n\n"
        f"---\nLEFT:\n{left}\n\n"
        f"---\nRIGHT:\n{right}\n\n"
        f"---\nSubmit your verdict as a JSON object matching the verdict schema "
        f"(winner, reasoning, criterion_scores)."
    )


# --------------------------------------------------------------------------- #
# OpenAI implementations
# --------------------------------------------------------------------------- #


def _openai_refusal(choice) -> str | None:
    refusal = getattr(choice.message, "refusal", None)
    return refusal if isinstance(refusal, str) and refusal.strip() else None


def _whole_verdict(payload: dict[str, Any], finish: str | None, what: str) -> dict[str, Any]:
    """The verdict object of a judge reply, or JudgeTruncated when its budget cut it short.

    A reply that ended at its budget (finish_reason length) can still parse as an object without
    every field, such as `{"winner": "right"}`: that is a cut verdict, which the runner retries once
    with a larger budget, never a malformed one retried with the budget that cut it. A whole
    verdict that happens to end at the budget is kept, and with a normal stop the object goes on to
    run_judge's validation as before.
    """
    if finish == "length":
        try:
            _validate_verdict_payload(payload)
        except JudgeValidationError as error:
            raise JudgeTruncated(f"{what} ended at its budget before a complete verdict: {error}; "
                                 f"finish_reason={finish}") from error
    return payload


async def complete_openai(
    client,
    model: str,
    query: str,
    system_prompt: str | None,
    max_tokens: int,
    *,
    call: Call,
    seed_key: str | None = None,  # no effect: no seed is sent
) -> tuple[str, dict[str, int], int]:
    # OpenAI's reasoning models need three things the gpt-4 era did not:
    #   1. `max_tokens` is rejected; `max_completion_tokens` is accepted by every chat model.
    #   2. `temperature` is never sent: with any reasoning effort but none, the deployment
    #      checklist says to remove temperature, top_p and top_logprobs.
    #   3. `reasoning_effort` comes from the run's `Call`: a role's own model sends its
    #      profile's effort (none for the responder, low for the judge), an explicit model the
    #      lowest effort it takes, a model without reasoning nothing. Reasoning tokens count
    #      against `max_completion_tokens` and never reach `message.content`, so an answer cut
    #      off before any text is invalid rather than an empty answer.
    t0 = time.perf_counter()
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": query})
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
    }
    if call.effort is not None:
        kwargs["reasoning_effort"] = call.effort
    response = await client.chat.completions.create(**kwargs)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    choice = response.choices[0]
    usage = _record(call, "openai", model, response, choice.finish_reason, normalise_usage_openai)
    if refusal := _openai_refusal(choice):
        raise InvalidAnswer(f"OpenAI {call.purpose} answer refused: {refusal[:200]!r}")
    text = choice.message.content or ""
    if has_harness_artifacts(text):
        raise ContaminatedResponseError(
            f"OpenAI completion leaked agentic-harness scaffolding; re-rolling "
            f"(finish_reason={choice.finish_reason})"
        )
    if not text.strip():
        raise InvalidAnswer(f"OpenAI {call.purpose} answer has no text (finish_reason={choice.finish_reason})")
    return text, usage, latency_ms


def call_judge_openai(
    client,
    query: str,
    left: str,
    right: str,
    model: str,
    system_prompt: str,
    max_tokens: int,
    verdict_schema: dict[str, Any],
    *,
    call: Call | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    call = call or Call(PAIRWISE)
    # Uses `response_format=json_schema` (the modern OpenAI structured-outputs
    # pattern) instead of `tools` + `tool_choice`. Two reasons:
    #   1. Function-calling does NOT pass through reliably via OpenAI-compat proxy
    #      layers that relay to Gemini (observed: finish_reason=None, empty tool_calls).
    #   2. GPT-6.2 Sol and the other 6.x reasoning models need the Responses API for
    #      tool calling; json_schema works on Chat Completions.
    # `call.strict` is set for the judge role on the direct OpenAI API: a closed copy
    # of the schema (`strict_schema`) in strict mode, so the verdict always parses.
    # A gateway never gets it: Gemini through an OpenAI-compat proxy chokes on strict
    # nested-object schemas (finish_reason=malformed_function_call), so there we rely
    # on prompting and validate downstream. `call.effort` is the judge's effort (low
    # for the role; an explicit model sends the lowest it takes).
    json_schema: dict[str, Any] = {"name": verdict_schema["name"], "schema": verdict_schema["input_schema"]}
    if call.strict:
        json_schema = {"name": verdict_schema["name"], "schema": strict_schema(verdict_schema["input_schema"]),
                       "strict": True}
    kwargs: dict[str, Any] = {
        "model": model,
        "max_completion_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": judge_user_prompt(query, left, right)},
        ],
        "response_format": {"type": "json_schema", "json_schema": json_schema},
    }
    if call.effort is not None:
        kwargs["reasoning_effort"] = call.effort
    response = client.chat.completions.create(**kwargs)
    choice = response.choices[0]
    usage = _record(call, "openai", model, response, choice.finish_reason, normalise_usage_openai)
    if refusal := _openai_refusal(choice):
        raise JudgeValidationError(f"OpenAI judge refused: {refusal[:200]!r}")
    # A reply the budget cut (finish_reason length) is JudgeTruncated, which the runner retries
    # with a larger budget instead of the same one.
    unusable = JudgeTruncated if choice.finish_reason == "length" else JudgeValidationError
    content = choice.message.content
    if not content:
        raise unusable(
            f"OpenAI judge returned empty content; finish_reason={choice.finish_reason}"
        )
    try:
        args = json.loads(content)
    except json.JSONDecodeError as exc:
        raise unusable(f"OpenAI judge content is not valid JSON: {exc}; finish_reason={choice.finish_reason}; "
                       f"first 200 chars: {content[:200]!r}") from exc
    if not isinstance(args, dict):
        # Valid JSON but not an object (e.g. `[]` / `null` from a proxy) would raise an
        # untyped AttributeError in _validate_verdict_payload's `.get`, bypassing the
        # JudgeValidationError retry path. Type it here instead.
        raise unusable(
            f"OpenAI judge content is valid JSON but not an object "
            f"(got {type(args).__name__}); first 200 chars: {content[:200]!r}"
        )
    return _whole_verdict(args, choice.finish_reason, "OpenAI judge reply"), usage


# --------------------------------------------------------------------------- #
# Anthropic implementations
# --------------------------------------------------------------------------- #


async def complete_anthropic(
    client,
    model: str,
    query: str,
    system_prompt: str | None,
    max_tokens: int,
    *,
    call: Call,
    seed_key: str | None = None,  # no effect: no seed is sent
) -> tuple[str, dict[str, int], int]:
    # temperature=0 only where both the SDK's API version and the model take it; see
    # anthropic_temperature. Every text block is read, after any thinking block.
    t0 = time.perf_counter()
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": query}],
    }
    if (temperature := anthropic_temperature(model)) is not None:
        kwargs["temperature"] = temperature
    if system_prompt:
        kwargs["system"] = [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
    response = await client.messages.create(**kwargs)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    usage = _record(call, "anthropic", model, response, response.stop_reason, normalise_usage_anthropic)
    if response.stop_reason == "refusal":
        raise InvalidAnswer(f"Anthropic {call.purpose} answer refused (stop_reason=refusal)")
    text = "".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text")
    if has_harness_artifacts(text):
        raise ContaminatedResponseError(
            f"Anthropic completion leaked agentic-harness scaffolding; re-rolling "
            f"(stop_reason={response.stop_reason})"
        )
    if not text.strip():
        raise InvalidAnswer(f"Anthropic {call.purpose} answer has no text (stop_reason={response.stop_reason})")
    return text, usage, latency_ms


# The Anthropic SDK sends a request that does not stream only while it expects the reply within its
# 10-minute default timeout, reckoning 128,000 tokens an hour (about 21,333 tokens, fewer for a few
# models it lists); above that it raises ValueError before sending anything, unless the call names
# its own timeout (anthropic/_base_client.py, _calculate_nonstreaming_timeout). The judge's raised
# retry can pass the bound (twice 16,000), so a judge request names its timeout: the SDK's own 10
# minutes with a 5-second connect, or as long as the SDK reckons a larger budget takes.
ANTHROPIC_READ_SECONDS = 600.0
ANTHROPIC_TOKENS_PER_HOUR = 128_000


def anthropic_timeout(max_tokens: int):
    """The timeout an Anthropic judge request of `max_tokens` names, so the SDK sends it unstreamed."""
    seconds = max(ANTHROPIC_READ_SECONDS, 3600.0 * max_tokens / ANTHROPIC_TOKENS_PER_HOUR)
    timeout = getattr(_anthropic_sdk(), "Timeout", None)
    return seconds if timeout is None else timeout(seconds, connect=5.0)


def call_judge_anthropic(
    client,
    query: str,
    left: str,
    right: str,
    model: str,
    system_prompt: str,
    max_tokens: int,
    verdict_schema: dict[str, Any],
    *,
    call: Call | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    call = call or Call(PAIRWISE)
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
        "tools": [verdict_schema],
        "tool_choice": {"type": "tool", "name": verdict_schema["name"]},
        "messages": [{"role": "user", "content": judge_user_prompt(query, left, right)}],
    }
    if (temperature := anthropic_temperature(model)) is not None:
        kwargs["temperature"] = temperature
    response = client.messages.create(**kwargs, timeout=anthropic_timeout(max_tokens))
    usage = _record(call, "anthropic", model, response, response.stop_reason, normalise_usage_anthropic)
    # The forced tool call is the whole reply, so a reply the budget cut (stop_reason max_tokens) holds no
    # tool_use or one cut short: JudgeTruncated, which the runner retries with a larger budget instead of
    # the same one.
    if response.stop_reason == "max_tokens":
        raise JudgeTruncated(f"Anthropic judge reply ended at its budget; stop_reason={response.stop_reason}")
    payload: dict[str, Any] | None = None
    for block in response.content:
        if getattr(block, "type", None) == "tool_use" and block.name == verdict_schema["name"]:
            payload = dict(block.input)
            break
    if payload is None:
        raise JudgeValidationError(f"Anthropic judge returned no tool_use; stop_reason={response.stop_reason}")
    return payload, usage


# --------------------------------------------------------------------------- #
# Local implementations (OpenAI-compatible server: Ollama, LM Studio,
# llama.cpp `llama-server`, `mlx_lm.server`)
# --------------------------------------------------------------------------- #
# Behaviour pinned against Ollama 0.33.3 on 2026-09-23 (evals/LOCAL_MODELS.md).
# Only Ollama was verified; other servers are expected to work but unchecked.
#   * `max_completion_tokens` is ignored (a 20-token cap produced 1,641 tokens),
#     so the cap goes in `max_tokens`.
#   * Thinking models (qwen3) put their reasoning in `message.reasoning`; the
#     top-level `think: false` is ignored on /v1, `reasoning_effort: "none"`
#     turns it off. Left on, reasoning ate a 200-token judge budget and returned
#     empty content with finish_reason=length.
#   * `response_format` json_schema is honoured, and temperature=0 gives
#     byte-identical repeats whatever the seed (greedy decoding).
# Some servers inline reasoning as <think>…</think> instead; it is stripped,
# including a block left unclosed when max_tokens cut the reasoning short.

LOCAL_BASE_URL_ENV = "LOCAL_LLM_BASE_URL"
LOCAL_DEFAULT_BASE_URL = "http://localhost:11434/v1"
LOCAL_DEFAULT_MODEL = "qwen3:8b"
# LOCAL_LLM_THINKING=1 lets answers think when their budget is at least this
# large. Picks, grades and verdicts never think, by their purpose: with thinking
# on they return nothing, which would leave the measurement without a result.
LOCAL_THINKING_MIN_TOKENS = 1024
_THINK_BLOCK = re.compile(r"<think>.*?(?:</think>\s*|\Z)", re.DOTALL | re.IGNORECASE)
_call_counter = itertools.count()
_seed_attempts: collections.Counter[str] = collections.Counter()
SEED_SCHEME = "identity-v1"


def _sample_seed(base: int, seed_key: str | None) -> int:
    """Seed for one sampled call.

    With a key (a caller's persisted identity such as arm, case and sample) the
    seed depends only on that key and on the attempt number: this process's
    attempts, counted on from those the caller resumed with `resume_seed`.
    A resumed run then regenerates a missing sample with the seed it would have
    had, instead of one that follows call order and may repeat a finished
    sample's. Retries of the same key still get a fresh seed. Without a key,
    call order is used, as before.
    """
    if seed_key is None:
        return base + next(_call_counter)
    attempt = _seed_attempts[seed_key]
    _seed_attempts[seed_key] += 1
    offset = int(hashlib.sha256(seed_key.encode()).hexdigest()[:8], 16) % (1 << 20)
    return base + offset * 64 + attempt


def resume_seed(seed_key: str, attempts: int) -> None:
    """Continue `seed_key` after the `attempts` its caller persisted for it in an earlier process.

    This process's attempt counter starts at zero, so without it a resumed sample that was asked
    before would get its attempt-zero seed again, and a backend that repeats its output for a seed
    would repeat the unusable answer. A sample that never ran (`attempts` 0) keeps attempt zero.
    """
    _seed_attempts[seed_key] = max(_seed_attempts[seed_key], attempts)


def _local_request(
    model: str, messages: list[dict[str, Any]], max_tokens: int, call: Call,
    seed_key: str | None = None,
) -> dict[str, Any]:
    # LOCAL_LLM_TEMPERATURE samples answers only. Picks, grades and verdicts run
    # greedy, so an arm difference under sampling comes from the answers, not
    # from evaluator or routing noise.
    temperature = float(os.getenv("LOCAL_LLM_TEMPERATURE", "0")) if call.samples else 0.0
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if temperature > 0:
        # Sampling: a fresh seed per call so repeated samples and retry re-rolls
        # differ, while a whole run stays reproducible (calls are sequential in
        # the rule A/B). At temperature 0 decoding is greedy and a seed changes
        # nothing, so none is sent.
        kwargs["seed"] = _sample_seed(int(os.getenv("LOCAL_LLM_SEED", "7")), seed_key)
    thinking = (call.purpose == GENERATION and os.getenv("LOCAL_LLM_THINKING", "0") == "1"
                and max_tokens >= LOCAL_THINKING_MIN_TOKENS)
    if not thinking:
        kwargs["reasoning_effort"] = "none"
    return kwargs


def _local_text(response, what: str) -> str:
    choice = response.choices[0]
    text = _THINK_BLOCK.sub("", choice.message.content or "").strip()
    if not text and choice.finish_reason == "length":
        raise InvalidAnswer(
            f"local {what} hit max_tokens with no visible text (reasoning likely consumed "
            f"the budget); raise max_tokens or unset LOCAL_LLM_THINKING"
        )
    return text


async def complete_local(
    client,
    model: str,
    query: str,
    system_prompt: str | None,
    max_tokens: int,
    *,
    call: Call,
    seed_key: str | None = None,
) -> tuple[str, dict[str, int], int]:
    t0 = time.perf_counter()
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": query})
    response = await client.chat.completions.create(**_local_request(model, messages, max_tokens, call, seed_key))
    latency_ms = int((time.perf_counter() - t0) * 1000)
    usage = _record(call, "local", model, response, response.choices[0].finish_reason, normalise_usage_openai)
    text = _local_text(response, "completion")
    if has_harness_artifacts(text):
        raise ContaminatedResponseError(
            f"local completion leaked agentic-harness scaffolding; re-rolling "
            f"(finish_reason={response.choices[0].finish_reason})"
        )
    if not text:
        raise InvalidAnswer(f"local {call.purpose} answer has no text (finish_reason={response.choices[0].finish_reason})")
    return text, usage, latency_ms


def call_judge_local(
    client,
    query: str,
    left: str,
    right: str,
    model: str,
    system_prompt: str,
    max_tokens: int,
    verdict_schema: dict[str, Any],
    *,
    call: Call | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    call = call or Call(PAIRWISE)
    # A verdict never thinks, whatever its budget: run_mcp_vs_vanilla's judge budget
    # defaults to 4096, above LOCAL_THINKING_MIN_TOKENS.
    kwargs = _local_request(
        model,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": judge_user_prompt(query, left, right)},
        ],
        max_tokens,
        call,
    )
    kwargs["response_format"] = {
        "type": "json_schema",
        "json_schema": {"name": verdict_schema["name"], "schema": verdict_schema["input_schema"]},
    }
    response = client.chat.completions.create(**kwargs)
    usage = _record(call, "local", model, response, response.choices[0].finish_reason, normalise_usage_openai)
    # A reply the budget cut (finish_reason length) is JudgeTruncated, as on the OpenAI API.
    unusable = JudgeTruncated if response.choices[0].finish_reason == "length" else JudgeValidationError
    try:
        content = _local_text(response, "judge")
    except RuntimeError as exc:
        raise unusable(str(exc)) from exc
    args = _first_json_object(content)
    if args is None:
        raise unusable(f"local judge returned no JSON object; first 200 chars: {content[:200]!r}")
    return _whole_verdict(args, response.choices[0].finish_reason, "local judge reply"), usage


def _first_json_object(text: str) -> dict[str, Any] | None:
    """First JSON object in *text*, skipping prose that may itself contain braces.

    Servers without structured-output support wrap the verdict in prose; decoding
    from each `{` in turn finds it even when the prose says "use {x}" first.
    """
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


# --------------------------------------------------------------------------- #
# OpenRouter: hosted open-weight models behind one OpenAI-compatible API
# --------------------------------------------------------------------------- #
# Request shape checked against openrouter.ai/docs on 2026-09-24:
#   * `reasoning: {"enabled": false}` turns thinking off. Models whose reasoning
#     is mandatory (claude-opus-5.5: "Reasoning is mandatory for this endpoint")
#     reject it; OPENROUTER_REASONING=low|medium|high asks for that effort
#     instead and keeps the reasoning out of the answer text.
#   * `provider.order` + `allow_fallbacks: false` keeps every call on the listed
#     endpoints. Endpoint slugs name a host and a precision (`novita/bf16`,
#     `deepinfra/bf16`), so one list can pin several models: each call goes to
#     the first listed endpoint that serves its model. Unpinned, one run spreads
#     over hosts with different weights, a difference an A/B cannot tell from
#     an arm effect.
#   * `require_parameters: true` skips hosts that would silently drop `seed`,
#     `reasoning` or `response_format`.
# Unlike a local server, hosts batch requests, and a probe on 2026-09-24 got two
# different answers to one request at temperature 0 with a fixed seed from both
# novita/bf16 (gemma-4-31b-it) and deepinfra/bf16 (qwen3.8-27b).
#   * Hosts share a rate-limit pool across OpenRouter users and answer 429 for
#     minutes at a time ("temporarily rate-limited upstream"), longer than the
#     SDK's retries wait (its backoff is capped at 8 s).

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_MODEL = "google/gemma-4-31b-it"


def _safe_url(url: str) -> str:
    """A base URL as a manifest records it: without credentials, query or fragment."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return url.rstrip("/")
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return f"{parts.scheme}://{host}{parts.path}".rstrip("/")


def request_settings(provider_name: str) -> dict[str, str] | None:
    """Env-driven request settings beyond model and temperature, for run manifests.

    A resumed run must not mix answers or grades made with different settings.
    """
    if provider_name == "openrouter":
        return {"reasoning": os.getenv("OPENROUTER_REASONING", "off"), "seed": os.getenv("OPENROUTER_SEED", "7"),
                "seed_scheme": SEED_SCHEME,
                "grader_temperature": os.getenv("OPENROUTER_GRADER_TEMPERATURE", "0")}
    if provider_name in ("openai", "anthropic"):
        # The SDK clients honour a base-URL override (an OpenAI-compatible proxy,
        # a gateway): another endpoint is another backend under the same model name.
        env = "OPENAI_BASE_URL" if provider_name == "openai" else "ANTHROPIC_BASE_URL"
        return {"base_url": _safe_url(os.getenv(env) or "default")}
    if provider_name == "local":
        # The endpoint is pinned too: the same model name on another server
        # (Ollama vs LM Studio) is a different backend.
        return {"thinking": os.getenv("LOCAL_LLM_THINKING", "0"), "seed": os.getenv("LOCAL_LLM_SEED", "7"),
                "seed_scheme": SEED_SCHEME,
                "base_url": _safe_url(os.getenv(LOCAL_BASE_URL_ENV, LOCAL_DEFAULT_BASE_URL))}
    return None


def openrouter_routing() -> dict[str, Any]:
    """`provider` routing object from OPENROUTER_PROVIDER (comma-separated endpoint slugs)."""
    routing: dict[str, Any] = {"require_parameters": True}
    order = [s.strip() for s in os.getenv("OPENROUTER_PROVIDER", "").split(",") if s.strip()]
    if order:
        routing.update(order=order, allow_fallbacks=False)
    return routing


def _openrouter_request(
    model: str, messages: list[dict[str, Any]], max_tokens: int, sample: bool = True,
    seed_key: str | None = None,
) -> dict[str, Any]:
    # Same sampling contract as the local provider: OPENROUTER_TEMPERATURE applies
    # to answers only; graders and router picks (sample=False) run at 0. Parameters
    # no endpoint of a model accepts must be left out, or `require_parameters` finds
    # no endpoint: OPENROUTER_TEMPERATURE=default omits it for answers,
    # OPENROUTER_GRADER_TEMPERATURE=default for graders (only for a grader whose
    # endpoints reject it, since the endpoint default may sample), and
    # OPENROUTER_SEED=none omits the seed.
    if sample:
        temp_env = os.getenv("OPENROUTER_TEMPERATURE", "0")
        temperature = None if temp_env == "default" else float(temp_env)
    else:
        temperature = None if os.getenv("OPENROUTER_GRADER_TEMPERATURE", "0") == "default" else 0.0
    # Graders and router picks (sample=False) never think: their small budgets
    # would go to reasoning. So the grader must be a model that can turn it off.
    effort = os.getenv("OPENROUTER_REASONING", "off") if sample else "off"
    reasoning = {"enabled": False} if effort == "off" else {"effort": effort, "exclude": True}
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "extra_body": {"reasoning": reasoning, "provider": openrouter_routing()},
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    seed_env = os.getenv("OPENROUTER_SEED", "7")
    if seed_env != "none":
        # Hosts are not deterministic at temperature 0 (see above); a fixed seed
        # is the one lever left there. Sampled calls get a fresh seed each.
        seed = int(seed_env)
        kwargs["seed"] = _sample_seed(seed, seed_key) if temperature else seed
    return kwargs


async def _openrouter_create(client, kwargs: dict[str, Any]):
    """Create a completion, riding out upstream rate limits.

    429s are retried with a pause that doubles up to a minute, for at most
    OPENROUTER_RATE_LIMIT_WAIT seconds in total; other errors propagate.
    """
    from openai import RateLimitError

    budget = float(os.getenv("OPENROUTER_RATE_LIMIT_WAIT", "900"))
    delay, waited = 5.0, 0.0
    while True:
        try:
            return await client.chat.completions.create(**kwargs)
        except RateLimitError:
            pause = min(delay, budget - waited)
            if pause <= 0:
                raise
            await asyncio.sleep(pause)
            waited += pause
            delay = min(delay * 2, 60.0)


def _openrouter_text(response, what: str) -> str:
    choice = response.choices[0]
    text = _THINK_BLOCK.sub("", choice.message.content or "").strip()
    if not text and choice.finish_reason == "length":
        raise InvalidAnswer(f"openrouter {what} hit max_tokens with no visible text; raise max_tokens")
    return text


async def complete_openrouter(
    client,
    model: str,
    query: str,
    system_prompt: str | None,
    max_tokens: int,
    *,
    call: Call,
    seed_key: str | None = None,
) -> tuple[str, dict[str, int], int]:
    t0 = time.perf_counter()
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": query})
    request = _openrouter_request(model, messages, max_tokens, call.samples, seed_key)
    response = await _openrouter_create(client, request)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    usage = _record(call, "openrouter", model, response, response.choices[0].finish_reason, normalise_usage_openai)
    text = _openrouter_text(response, "completion")
    if has_harness_artifacts(text):
        raise ContaminatedResponseError(
            f"openrouter completion leaked agentic-harness scaffolding; re-rolling "
            f"(finish_reason={response.choices[0].finish_reason})"
        )
    if not text:
        raise InvalidAnswer(f"openrouter {call.purpose} answer has no text "
                            f"(finish_reason={response.choices[0].finish_reason})")
    return text, usage, latency_ms


def call_judge_openrouter(
    client,
    query: str,
    left: str,
    right: str,
    model: str,
    system_prompt: str,
    max_tokens: int,
    verdict_schema: dict[str, Any],
    *,
    call: Call | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    call = call or Call(PAIRWISE)
    kwargs = _openrouter_request(
        model,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": judge_user_prompt(query, left, right)},
        ],
        max_tokens,
        sample=call.samples,
    )
    kwargs["response_format"] = {
        "type": "json_schema",
        "json_schema": {"name": verdict_schema["name"], "schema": verdict_schema["input_schema"]},
    }
    response = client.chat.completions.create(**kwargs)
    usage = _record(call, "openrouter", model, response, response.choices[0].finish_reason, normalise_usage_openai)
    # A reply the budget cut (finish_reason length) is JudgeTruncated, as on the OpenAI API.
    unusable = JudgeTruncated if response.choices[0].finish_reason == "length" else JudgeValidationError
    try:
        content = _openrouter_text(response, "judge")
    except RuntimeError as exc:
        raise unusable(str(exc)) from exc
    args = _first_json_object(content)
    if args is None:
        raise unusable(f"openrouter judge returned no JSON object; first 200 chars: {content[:200]!r}")
    return _whole_verdict(args, response.choices[0].finish_reason, "openrouter judge reply"), usage


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ProviderImpl:
    name: str
    default_model: str
    default_judge_model: str
    make_async_client: Callable[[], Any]
    make_sync_client: Callable[[], Any]
    complete: Callable  # async (client, model, query, system_prompt, max_tokens, *, call, seed_key=None)
    call_judge: Callable  # sync (client, query, left, right, model, system_prompt, max_tokens, schema, *, call)
    pricing: dict[str, Any] | None  # an estimate for the built-in model
    env_key: str  # name of the API-key env var; "" when no key is required
    notes: str  # disclaimer text shown in the HTML report


def _openai_sdk():
    import openai

    return openai


def _anthropic_sdk():
    import anthropic

    return anthropic


def _make_openai_provider() -> ProviderImpl:
    # The SDK is imported when a client is built, so the model choice of a run can be
    # resolved (and the shell preflight can ask for it) without the SDK installed.
    return ProviderImpl(
        name="openai",
        default_model=model_roles.ROLES["openai.direct.eval.responder"].builtin,
        default_judge_model=model_roles.ROLES["openai.direct.eval.judge"].builtin,
        make_async_client=lambda: _openai_sdk().AsyncOpenAI(),
        make_sync_client=lambda: _openai_sdk().OpenAI(),
        complete=complete_openai,
        call_judge=call_judge_openai,
        pricing=PRICING["openai"],
        env_key="OPENAI_API_KEY",
        notes="MCP system prompts in this repo are Claude-authored. Running them against OpenAI is valid as a generalisation test, but absolute quality numbers may differ from Claude-on-Claude.",
    )


def _make_anthropic_provider() -> ProviderImpl:
    return ProviderImpl(
        name="anthropic",
        default_model=model_roles.ROLES["anthropic.direct.eval.responder"].builtin,
        default_judge_model=model_roles.ROLES["anthropic.direct.eval.judge"].builtin,
        make_async_client=lambda: _anthropic_sdk().AsyncAnthropic(),
        make_sync_client=lambda: _anthropic_sdk().Anthropic(),
        complete=complete_anthropic,
        call_judge=call_judge_anthropic,
        pricing=PRICING["anthropic"],
        env_key="ANTHROPIC_API_KEY",
        notes="MCP system prompts in this repo are Claude-authored — comparison runs against the same Claude model the prompts were tuned for.",
    )


def _make_local_provider() -> ProviderImpl:
    base_url = os.getenv(LOCAL_BASE_URL_ENV, LOCAL_DEFAULT_BASE_URL)
    model = os.getenv("LOCAL_LLM_MODEL", LOCAL_DEFAULT_MODEL)
    # Local servers ignore the key, but the SDK refuses to build a client without one.
    api_key = os.getenv("LOCAL_LLM_API_KEY", "local")
    # A 31B model on a laptop can take minutes for a long answer, and a model
    # swap between answer and judge adds load time on top.
    timeout = float(os.getenv("LOCAL_LLM_TIMEOUT", "900"))
    return ProviderImpl(
        name="local",
        default_model=model,
        default_judge_model=os.getenv("LOCAL_LLM_JUDGE_MODEL", model),
        # The client names its own base URL and key, so OPENAI_BASE_URL and OPENAI_API_KEY
        # never take a local run to another gateway or to the cloud.
        make_async_client=lambda: _openai_sdk().AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout),
        make_sync_client=lambda: _openai_sdk().OpenAI(base_url=base_url, api_key=api_key, timeout=timeout),
        complete=complete_local,
        call_judge=call_judge_local,
        pricing=LOCAL_PRICING,
        env_key="",
        notes=(
            "Local open-weight model. MCP system prompts in this repo are Claude-authored, so "
            "absolute quality says little about Claude in production; use local runs for "
            "regressions and relative A/B deltas, and confirm decisions on the production model."
        ),
    )


def _make_openrouter_provider() -> ProviderImpl:
    model = os.getenv("OPENROUTER_MODEL", OPENROUTER_DEFAULT_MODEL)
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    timeout = float(os.getenv("OPENROUTER_TIMEOUT", "300"))
    # Concurrent runs meet 429s and upstream 5xx more often than a local server.
    retries = int(os.getenv("OPENROUTER_MAX_RETRIES", "6"))
    kwargs = {"base_url": OPENROUTER_BASE_URL, "api_key": api_key, "timeout": timeout, "max_retries": retries}
    return ProviderImpl(
        name="openrouter",
        default_model=model,
        default_judge_model=os.getenv("OPENROUTER_JUDGE_MODEL", model),
        make_async_client=lambda: _openai_sdk().AsyncOpenAI(**kwargs),
        make_sync_client=lambda: _openai_sdk().OpenAI(**kwargs),
        complete=complete_openrouter,
        call_judge=call_judge_openrouter,
        pricing=get_pricing(model),
        env_key="OPENROUTER_API_KEY",
        notes=(
            "Hosted open-weight model via OpenRouter. MCP system prompts in this repo are "
            "Claude-authored, so absolute quality says little about Claude in production; hosts "
            "are not deterministic at temperature 0, so compare arms against repeated baselines."
        ),
    )


_PROVIDERS = {
    "openai": _make_openai_provider,
    "anthropic": _make_anthropic_provider,
    "local": _make_local_provider,
    "openrouter": _make_openrouter_provider,
}


def judge_env_default(key: str, provider_name: str) -> str | None:
    """`JUDGE_PROVIDER` / `JUDGE_MODEL` env defaults, unless the run is local or OpenRouter.

    Those variables name first-party cloud judges (e.g. `claude-opus-4-8`).
    Applied to a local run they either send the judge to a cloud API the run is
    meant to avoid, or ask the local server for a model it doesn't have (HTTP
    404); OpenRouter names models differently (`anthropic/claude-...`). Such a
    run uses `LOCAL_LLM_JUDGE_MODEL` / `OPENROUTER_JUDGE_MODEL` or an explicit
    CLI flag instead.
    """
    return None if provider_name in ("local", "openrouter") else os.getenv(key)


def judge_model_env(judge_provider: str) -> str | None:
    """`JUDGE_MODEL` for a judge served by `judge_provider`, when it names that provider's model.

    JUDGE_MODEL belongs to JUDGE_PROVIDER: a judge provider chosen otherwise (a `--judge-provider`
    flag naming another one, or the arm provider a script grades with) does not take it, and
    neither does a local or OpenRouter judge (`judge_env_default`).
    """
    env_provider = (os.getenv("JUDGE_PROVIDER") or "").strip()
    if env_provider and env_provider != judge_provider:
        return None
    return judge_env_default("JUDGE_MODEL", judge_provider)


# --------------------------------------------------------------------------- #
# The model of each role, resolved once per run
# --------------------------------------------------------------------------- #

# The eval roles of src/model_roles.py: the responder answers and picks agents, the judge
# compares pairs and grades A/B answers. Local and OpenRouter models are the installation's or
# the user's own choice and have no role.
EVAL_ROLES = {
    ("openai", "responder"): "openai.direct.eval.responder",
    ("openai", "judge"): "openai.direct.eval.judge",
    ("anthropic", "responder"): "anthropic.direct.eval.responder",
    ("anthropic", "judge"): "anthropic.direct.eval.judge",
}
# OpenAI's regional data residency hosts, first-party endpoints for projects whose data stays in
# a region (developers.openai.com/api/docs/guides/data-residency, read 2026-12-22). They serve the
# direct API's model IDs, but bill "a 10% uplift for models released on or after March 5, 2026",
# so a run there has a scope of its own (`eval_scope`) and the code's table holds the standard rates.
OPENAI_REGIONAL_HOSTS = frozenset(f"{region}.api.openai.com"
                                  for region in ("us", "eu", "au", "in", "jp", "ae", "ca", "sg", "kr", "gb"))
REGIONAL_UPLIFT = ("the code's table leaves out the data residency endpoint's 10% uplift for models released "
                   "from 2026-03-05")
_DIRECT_HOSTS = {"openai": frozenset({"api.openai.com", *OPENAI_REGIONAL_HOSTS}),
                 "anthropic": frozenset({"api.anthropic.com"})}
_BASE_URL_ENV = {"openai": "OPENAI_BASE_URL", "anthropic": "ANTHROPIC_BASE_URL"}
_SCOPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


def _base_host(provider: str, environ: Mapping[str, str]) -> str | None:
    """The https host the provider's base URL names; None when it is unset, and "" for any other scheme."""
    url = (environ.get(_BASE_URL_ENV[provider]) or "").strip()
    if not url:
        return None
    parts = urlsplit(url)
    return (parts.hostname or "") if parts.scheme == "https" else ""


def provider_channel(provider: str, environ: Mapping[str, str] | None = None) -> str:
    """Where a provider's requests go: direct, gateway, local or openrouter.

    The SDK clients honour OPENAI_BASE_URL and ANTHROPIC_BASE_URL. Unset, or naming one of the
    provider's own API hosts over https (OpenAI's regional data residency hosts included), the
    requests reach the direct API the eval roles describe; any other address is a gateway, whose
    models, prices and retirements are its own.
    """
    if provider not in _DIRECT_HOSTS:
        return provider
    environ = os.environ if environ is None else environ
    host = _base_host(provider, environ)
    return "direct" if host is None or host in _DIRECT_HOSTS[provider] else "gateway"


def eval_scope(provider: str, environ: Mapping[str, str] | None = None) -> str | None:
    """The non-secret access scope whose verified records a run may apply, or None.

    OpenAI: OPENAI_PROJECT_ID, the project the SDK sends its requests under, when it is set. On a
    regional data residency host it is the project, a colon and the region (`proj_abc:eu`): the
    region bills an uplift (`REGIONAL_UPLIFT`), so a record verified at the project's standard
    prices never applies there, nor a regional one at the standard host. An Anthropic client has no
    such identifier, so its runs keep the built-in models and a record of any scope stays a
    candidate there (`model_roles.choose`).
    """
    if provider != "openai":
        return None
    environ = os.environ if environ is None else environ
    value = (environ.get("OPENAI_PROJECT_ID") or "").strip()
    if value and (host := _base_host(provider, environ)) in OPENAI_REGIONAL_HOSTS:
        value = f"{value}:{host.split('.', 1)[0]}"  # too long a project then has no scope at all
    return value if _SCOPE.fullmatch(value) and not value.lower().startswith(("sk-", "sk_")) else None


@dataclass(frozen=True)
class ModelChoice:
    """One role's model for one run, fixed when the run starts and kept to its end.

    `source` is explicit (a flag or JUDGE_MODEL), models.json (the role's verified record),
    built-in (the role's code value) or provider (LOCAL_LLM_* and OPENROUTER_*, or their defaults).
    `purposes` are the calls the run makes with it, which `resolve_model` checked the model can
    serve; `thinks` marks a Claude model that thinks by default.
    """
    provider: str
    kind: str  # responder or judge
    model: str
    channel: str
    source: str
    role: str | None = None
    profile: str | None = None
    effort: str | None = None
    strict: bool = False
    temperature: float | None = None
    scope: str | None = None
    pricing: dict[str, Any] | None = None
    checked_at: str | None = None
    note: str | None = None
    thinks: bool = False
    purposes: tuple[str, ...] = ()

    def call(self, purpose: str, *, ledger: Ledger | None = None, label: str | None = None) -> Call:
        if purpose not in self.purposes:
            raise ValueError(f"{self.model} was chosen for {', '.join(self.purposes) or 'no'} calls, not {purpose}")
        return Call(purpose, effort=self.effort, strict=self.strict and purpose == PAIRWISE, ledger=ledger,
                    label=label, thinks=self.thinks)

    def facts(self) -> dict[str, Any]:
        """What a report or a run manifest records about the choice: no key, address or secret.

        `budgets` holds the max_tokens of its picker or grader calls, which follow the call.
        """
        price = None if self.pricing is None else {key: self.pricing.get(key) for key in (*RATE_KEYS, "basis")}
        budgets = {purpose: self.call(purpose).budget for purpose in self.purposes if purpose in SHORT_BUDGETS}
        return {"provider": self.provider, "channel": self.channel, "model": self.model, "source": self.source,
                "role": self.role, "profile": self.profile, "effort": self.effort, "strict": self.strict,
                "thinks": self.thinks, "budgets": budgets, "temperature": self.temperature, "scope": self.scope,
                "price": price, "checked_at": self.checked_at, "note": self.note}


# The calls each kind of model makes: the responder answers and picks agents, the judge gives
# pairwise verdicts and grades A/B answers.
KIND_PURPOSES = {"responder": (GENERATION, PICKER), "judge": (PAIRWISE, GRADER)}
# How each kind is chosen explicitly in every eval script, which a stopped choice names.
EXPLICIT_ROUTES = {"responder": "an explicit --model still works", "judge": "an explicit --judge-model still works"}


def resolve_model(provider: ProviderImpl, kind: str, explicit: str | None = None, *,
                  snapshot: model_roles.Snapshot | None = None,
                  environ: Mapping[str, str] | None = None,
                  purposes: tuple[str, ...] | None = None) -> ModelChoice:
    """The `kind` (responder or judge) model a run uses on `provider`, resolved once at its start.

    An explicit model wins and is never replaced. On the direct OpenAI and Anthropic APIs the
    eval role decides otherwise: its verified record in models.json when it belongs to the run's
    scope, else its built-in model (`model_roles.choose`); a retired model or a damaged file stops
    the run with `model_roles.RoleError`. The role's own model sends its profile's parameters; an
    explicit model the ones it takes. A gateway, a local server and OpenRouter serve their own
    models: no record, price or retirement of the direct API applies there. Without an explicit
    model a gateway gets the role's built-in model with the lowest effort it takes: gpt-6-luna at
    none for the responder and gpt-6.2-sol at low for the judge on OpenAI (gpt-4o, without an
    effort, before the roles existed), claude-sonnet-4-6 on Anthropic.

    `purposes` are the calls the run makes with the model, every call of `kind` by default. Forced
    tool use is required only where it is sent: an Anthropic model that rejects it may grade A/B
    answers, which sends no tool, but never give pairwise verdicts.
    """
    if kind not in KIND_PURPOSES:
        raise ValueError(f"unknown role kind {kind!r}")
    purposes = KIND_PURPOSES[kind] if purposes is None else tuple(purposes)
    if not purposes or not set(purposes) <= set(KIND_PURPOSES[kind]):
        raise ValueError(f"a {kind} makes {', '.join(KIND_PURPOSES[kind])} calls, not {purposes}")
    environ = os.environ if environ is None else environ
    explicit = (explicit or "").strip() or None
    if provider.name not in _DIRECT_HOSTS:
        model = explicit or (provider.default_model if kind == "responder" else provider.default_judge_model)
        return ModelChoice(provider.name, kind, model, provider.name, "explicit" if explicit else "provider",
                           pricing=get_pricing(model, provider.name), purposes=purposes)
    role = EVAL_ROLES[(provider.name, kind)]
    spec = model_roles.ROLES[role]
    channel = provider_channel(provider.name, environ)
    if channel != "direct":
        model = explicit or spec.builtin
        estimate = get_pricing(model, provider.name)
        if estimate is not None:
            estimate = {**estimate, "basis": f"{estimate['basis']} (a direct API rate; a gateway bills its own)"}
        choice = ModelChoice(provider.name, kind, model, channel, "explicit" if explicit else "built-in",
                             effort=openai_effort(model) if provider.name == "openai" else None,
                             temperature=anthropic_temperature(model) if provider.name == "anthropic" else None,
                             pricing=estimate, note="through a gateway: models.json does not apply",
                             thinks=provider.name == "anthropic" and thinks_by_default(model), purposes=purposes)
    else:
        scope = eval_scope(provider.name, environ)
        snapshot = model_roles.load(None) if snapshot is None else snapshot
        picked = model_roles.choose(role, scope=scope, snapshot=snapshot, explicit=explicit,
                                    route=EXPLICIT_ROUTES[kind])
        record = snapshot.entries.get(role)
        record = record if record is not None and record.get("scope") == scope else None
        # A role's own model follows its profile: the record's or the built-in model, also when
        # it is named explicitly. Any other explicit model sends what it takes.
        managed = (picked.source != "explicit" or picked.model == spec.builtin
                   or (record is not None and record["model"] == picked.model))
        effort = None
        if provider.name == "openai":
            effort = openai_effort(picked.model, OPENAI_PROFILE_EFFORTS[picked.profile] if managed else None)
        confirmed = confirmed_pricing(record, picked.model) if spec.paid else None
        pricing = confirmed or get_pricing(picked.model, provider.name)
        # A record of a regional scope states the rates its region bills; a rate from the table does not.
        stated = record["price"] if confirmed else {}
        if pricing is not None and _base_host(provider.name, environ) in OPENAI_REGIONAL_HOSTS and any(
                pricing.get(key) is not None and stated.get(key) is None for key in RATE_KEYS):
            pricing = {**pricing, "basis": f"{pricing['basis']}; {REGIONAL_UPLIFT}"}
        choice = ModelChoice(provider.name, kind, picked.model, channel, picked.source, role=role,
                             profile=picked.profile if managed else None, effort=effort,
                             strict=provider.name == "openai" and PAIRWISE in purposes and managed,
                             temperature=anthropic_temperature(picked.model) if provider.name == "anthropic" else None,
                             scope=scope, pricing=pricing,
                             checked_at=record["checked_at"] if record is not None and picked.source == "models.json"
                             else None, note=picked.note,
                             thinks=provider.name == "anthropic" and thinks_by_default(picked.model),
                             purposes=purposes)
    if provider.name == "anthropic" and PAIRWISE in purposes and rejects_forced_tool_use(choice.model):
        raise ModelChoiceError(f"{choice.model} rejects forced tool use, which the Anthropic pairwise judge needs "
                               "(tool_choice tool); choose another judge model")
    return choice


def missing_credentials(provider: ProviderImpl) -> str | None:
    """Name of the unset API-key env var the provider needs, or None if ready."""
    if provider.env_key and not os.getenv(provider.env_key):
        return provider.env_key
    return None


def get_provider(name: str) -> ProviderImpl:
    if name not in _PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; choices: {sorted(_PROVIDERS)}")
    return _PROVIDERS[name]()
