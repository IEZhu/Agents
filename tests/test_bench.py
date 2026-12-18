"""
Tests for the MCP-vs-vanilla benchmark harness.

Covers pure-Python logic — no API calls, no HF dataset fetches:
- swap-aggregation logic (consistency, contradiction, tie handling)
- token-usage normalisation for both providers (OpenAI, Anthropic)
- HTML escaping of user-supplied content (XSS-prevention)
- provider dispatch
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.judges.pairwise_judge import JudgeCall, aggregate_with_swap

if TYPE_CHECKING:
    from evals.runners.run_mcp_vs_vanilla import BenchmarkResult


def _jc(winner: str, *, in_=10, out=20, cc=0, cr=0) -> JudgeCall:
    return JudgeCall(
        winner=winner,  # type: ignore[arg-type]
        reasoning="x",
        criterion_scores={},
        usage={"input_tokens": in_, "output_tokens": out, "cache_creation_input_tokens": cc, "cache_read_input_tokens": cr},
    )


# --------------------------------------------------------------------------- #
# aggregate_with_swap
# --------------------------------------------------------------------------- #


class TestAggregateWithSwap:
    """pos1: LEFT=vanilla, RIGHT=mcp. pos2 is the swap: LEFT=mcp, RIGHT=vanilla."""

    def test_consistent_mcp_wins(self):
        v = aggregate_with_swap(pos1=_jc("right"), pos2=_jc("left"), pos1_left_is="vanilla")
        assert v.final == "mcp"
        assert v.contradicted is False

    def test_consistent_vanilla_wins(self):
        v = aggregate_with_swap(pos1=_jc("left"), pos2=_jc("right"), pos1_left_is="vanilla")
        assert v.final == "vanilla"
        assert v.contradicted is False

    def test_contradiction_resolves_to_tie(self):
        v = aggregate_with_swap(pos1=_jc("left"), pos2=_jc("left"), pos1_left_is="vanilla")
        assert v.final == "tie"
        assert v.contradicted is True

    def test_both_ties(self):
        v = aggregate_with_swap(pos1=_jc("tie"), pos2=_jc("tie"), pos1_left_is="vanilla")
        assert v.final == "tie"
        assert v.contradicted is False

    def test_one_tie_one_winner_falls_to_winner(self):
        v = aggregate_with_swap(pos1=_jc("tie"), pos2=_jc("left"), pos1_left_is="vanilla")
        assert v.final == "mcp"
        assert v.contradicted is False

    def test_one_winner_one_tie_falls_to_winner(self):
        v = aggregate_with_swap(pos1=_jc("right"), pos2=_jc("tie"), pos1_left_is="vanilla")
        assert v.final == "mcp"

    def test_total_usage_is_summed(self):
        v = aggregate_with_swap(
            pos1=_jc("left", in_=100, out=50, cc=5, cr=10),
            pos2=_jc("right", in_=200, out=80, cc=0, cr=30),
            pos1_left_is="vanilla",
        )
        assert v.total_usage["input_tokens"] == 300
        assert v.total_usage["output_tokens"] == 130
        assert v.total_usage["cache_creation_input_tokens"] == 5
        assert v.total_usage["cache_read_input_tokens"] == 40


# --------------------------------------------------------------------------- #
# Token-usage normalisation per provider
# --------------------------------------------------------------------------- #


class FakeAnthropicUsage:
    def __init__(self, **kwargs):
        for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            setattr(self, k, kwargs.get(k, 0))


class FakeOpenAIPromptDetails:
    def __init__(self, cached_tokens: int, cache_write_tokens: int | None = None):
        self.cached_tokens = cached_tokens
        if cache_write_tokens is not None:
            self.cache_write_tokens = cache_write_tokens


class FakeOpenAIUsage:
    def __init__(self, prompt_tokens: int, completion_tokens: int, cached_tokens: int | None = None,
                 cache_write_tokens: int | None = None):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = prompt_tokens + completion_tokens
        if cached_tokens is not None:
            self.prompt_tokens_details = FakeOpenAIPromptDetails(cached_tokens, cache_write_tokens)


class TestUsageNormalisation:
    def test_anthropic_extracts_all_fields(self):
        from evals.runners._providers import normalise_usage_anthropic

        d = normalise_usage_anthropic(
            FakeAnthropicUsage(input_tokens=500, output_tokens=120, cache_creation_input_tokens=2000, cache_read_input_tokens=1500)
        )
        assert d == {
            "input_tokens": 500,
            "output_tokens": 120,
            "cache_creation_input_tokens": 2000,
            "cache_read_input_tokens": 1500,
        }

    def test_anthropic_handles_none_cache_fields(self):
        from evals.runners._providers import normalise_usage_anthropic

        class PartialUsage:
            input_tokens = 100
            output_tokens = 50
            cache_creation_input_tokens = None
            cache_read_input_tokens = None

        d = normalise_usage_anthropic(PartialUsage())
        assert d["cache_creation_input_tokens"] == 0
        assert d["cache_read_input_tokens"] == 0

    def test_openai_without_cache_details(self):
        from evals.runners._providers import normalise_usage_openai

        d = normalise_usage_openai(FakeOpenAIUsage(prompt_tokens=500, completion_tokens=120))
        assert d == {
            "input_tokens": 500,
            "output_tokens": 120,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }

    def test_openai_with_cached_tokens(self):
        """For OpenAI, prompt_tokens is the TOTAL including cached; we subtract cached
        from input_tokens so the four fields sum cleanly when costed against pricing."""
        from evals.runners._providers import normalise_usage_openai

        d = normalise_usage_openai(FakeOpenAIUsage(prompt_tokens=1000, completion_tokens=200, cached_tokens=600))
        assert d == {
            "input_tokens": 400,  # 1000 total - 600 cached
            "output_tokens": 200,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 600,
        }

    def test_openai_cache_writes_are_counted_apart_and_billed_at_their_rate(self):
        """prompt_tokens holds the tokens written to the cache too; GPT-6 bills them above input."""
        from evals.runners._providers import get_pricing, normalise_usage_openai, spend

        d = normalise_usage_openai(FakeOpenAIUsage(prompt_tokens=1000, completion_tokens=200, cached_tokens=100,
                                                   cache_write_tokens=700))
        assert d == {"input_tokens": 200, "output_tokens": 200, "cache_creation_input_tokens": 700,
                     "cache_read_input_tokens": 100}
        written = spend([_answer("generation", {**_usage(), "cache_creation_input_tokens": 1_000_000})],
                        get_pricing("gpt-6-luna"))
        assert abs(written["total_usd"] - 0.125) < 1e-9  # gpt-6-luna: $0.125 per 1M cache writes
        assert get_pricing("gpt-6.2-sol")["cache_creation"] == 2.50 and get_pricing("gpt-6.3-astra")["cache_creation"] == 10.0
        # Before GPT-5.6 a written token costs the input rate: never less than the input it was.
        assert all(get_pricing(m)["cache_creation"] == get_pricing(m)["input"] for m in ("gpt-5.5", "gpt-4o"))


# --------------------------------------------------------------------------- #
# Provider dispatch
# --------------------------------------------------------------------------- #


def _answer(purpose, usage, label=None, model="m"):
    return {"purpose": purpose, "label": label, "provider": "openai", "requested": model, "model": model,
            "usage": usage, "finish": "stop"}


def _usage(inp=0, out=0, cache_read=0, cache_create=0):
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_create}


class TestCostAccounting:
    """Costs come from every answer a run received, per purpose. An unknown price or a missing
    usage shows as unknown, never as a stand-in rate or as zero."""

    PRICE = {"input": 5.0, "output": 30.0, "cache_read": 0.5, "cache_creation": 0.0, "basis": "estimate: test"}

    def test_each_component_uses_its_rate(self):
        from evals.runners._providers import spend

        out = spend([_answer("generation", _usage(1_000_000, 500_000, 200_000))], self.PRICE)
        assert out["usd"] == {"input": 5.0, "output": 15.0, "cache_read": 0.1, "cache_creation": 0.0}
        assert abs(out["total_usd"] - 20.1) < 1e-9
        assert (out["answers"], out["without_usage"], out["basis"]) == (1, 0, "estimate: test")

    def test_zero_usage_costs_nothing(self):
        from evals.runners._providers import spend

        out = spend([_answer("generation", _usage())], self.PRICE)
        assert out["total_usd"] == 0.0 and all(v == 0.0 for v in out["usd"].values())

    def test_an_answer_without_usage_makes_the_cost_unknown_not_zero(self):
        from evals.runners._providers import spend

        out = spend([_answer("generation", _usage(1000, 10)), _answer("generation", None)], self.PRICE)
        assert out["without_usage"] == 1 and out["input_tokens"] == 1000
        assert out["total_usd"] is None and all(v is None for v in out["usd"].values())

    def test_an_unknown_price_is_unknown_and_local_is_free(self):
        from evals.runners._providers import LOCAL_PRICING, spend

        assert spend([_answer("pairwise", _usage(1000, 10))], None)["total_usd"] is None
        assert spend([_answer("pairwise", _usage(1000, 10))], LOCAL_PRICING)["total_usd"] == 0.0

    def test_a_confirmed_price_labels_the_cache_rates_it_does_not_hold(self):
        """A record confirms input and output; cache rates it lacks are estimates, or unknown."""
        from evals.runners._providers import confirmed_pricing

        price = {"input": 2.0, "output": 10.0, "unit": "usd_per_1m_tokens", "checked_at": "2026-12-16T00:00:00Z"}
        mixed = confirmed_pricing({"model": "gpt-6.2-sol", "price": price}, "gpt-6.2-sol")
        assert (mixed["input"], mixed["output"], mixed["cache_read"], mixed["cache_creation"]) == (2.0, 10.0, 0.10, 2.50)
        assert mixed["basis"] == ("confirmed: models.json for input and output, usd_per_1m_tokens, checked "
                                  "2026-12-16T00:00:00Z; estimated: the code's price table for cached input and "
                                  "cache writes")
        new = confirmed_pricing({"model": "gpt-6.9-sol", "price": price}, "gpt-6.9-sol")
        assert (new["cache_read"], new["cache_creation"]) == (None, None)
        assert new["basis"].endswith("; unknown: cached input and cache writes")
        whole = confirmed_pricing({"model": "gpt-6.9-sol", "price": {**price, "cache_read": 0.2, "cache_creation": 2.5}},
                                  "gpt-6.9-sol")
        assert (whole["cache_read"], whole["cache_creation"]) == (0.2, 2.5)
        assert whole["basis"] == "confirmed: models.json, usd_per_1m_tokens, checked 2026-12-16T00:00:00Z"
        assert confirmed_pricing({"model": "gpt-6.2-sol", "price": price}, "gpt-6-luna") is None

    def test_cost_rows_count_purposes_apart_and_total_only_when_every_row_is_known(self):
        from evals.runners._providers import cost_rows

        answers = [_answer("generation", _usage(1_000_000), "vanilla"), _answer("picker", _usage(1_000_000)),
                   _answer("pairwise", _usage(0, 1_000_000)), _answer("pairwise", _usage(0, 1_000_000))]
        rows = {r["label"]: r for r in cost_rows(answers, [
            ("answers", "generation", None, self.PRICE), ("picks", "picker", None, self.PRICE),
            ("judge", "pairwise", None, {**self.PRICE, "output": 10.0})])}
        assert (rows["answers"]["total_usd"], rows["picks"]["total_usd"]) == ("$5.0000", "$5.0000")
        assert rows["judge"]["answers"] == 2 and rows["judge"]["total_usd"] == "$20.0000"
        assert rows["TOTAL"]["total_usd"] == "$30.0000" and rows["TOTAL"]["answers"] == 4
        unknown = {r["label"]: r for r in cost_rows(answers, [
            ("answers", "generation", None, self.PRICE), ("judge", "pairwise", None, None)])}
        assert unknown["judge"]["total_usd"] == "unknown" and unknown["TOTAL"]["total_usd"] == "unknown"
        assert unknown["answers"]["total_usd"] == "$5.0000"


class TestProviderDispatch:
    def test_openai_provider_resolves(self):
        # `get_provider("openai")` imports the openai SDK eagerly. Skip the
        # test cleanly when running outside the `[evals]` extra rather than
        # erroring on a missing optional dependency.
        pytest.importorskip("openai")
        from evals.runners._providers import get_provider

        p = get_provider("openai")
        assert p.name == "openai"
        assert p.env_key == "OPENAI_API_KEY"
        assert p.default_model.startswith("gpt-")
        assert "input" in p.pricing and "output" in p.pricing

    def test_anthropic_provider_resolves(self):
        # Same rationale as the openai test — anthropic SDK is also an
        # `[evals]`-extra dependency.
        pytest.importorskip("anthropic")
        from evals.runners._providers import get_provider

        p = get_provider("anthropic")
        assert p.name == "anthropic"
        assert p.env_key == "ANTHROPIC_API_KEY"
        assert p.default_model.startswith("claude-")

    def test_unknown_provider_raises(self):
        from evals.runners._providers import get_provider

        with pytest.raises(ValueError, match="unknown provider"):
            get_provider("ollama")


# --------------------------------------------------------------------------- #
# OpenAI request parameters
#
# gpt-5.5 and the GPT-6 models reject `max_tokens` with HTTP 400, so requests send
# `max_completion_tokens`. reasoning_effort follows the run's choice: a role's own
# model its profile's effort, an explicit model the lowest effort it takes, a model
# without reasoning nothing. GPT-6.2 Sol rejects `none`.
# --------------------------------------------------------------------------- #


def _openai_choice(kind, explicit=None, environ=None):
    from evals.runners._providers import get_provider, resolve_model
    from src import model_roles

    return resolve_model(get_provider("openai"), kind, explicit, snapshot=model_roles.load(None), environ=environ or {})


class TestOpenAIRequestParameters:
    def _fake_chat_response(self, text: str = "ok"):
        from unittest.mock import MagicMock

        message = MagicMock()
        message.content = text
        message.tool_calls = None
        message.refusal = None
        choice = MagicMock()
        choice.message = message
        choice.finish_reason = "stop"
        response = MagicMock()
        response.choices = [choice]
        response.model = "gpt-6-luna"
        response.usage = FakeOpenAIUsage(prompt_tokens=20, completion_tokens=10)
        return response

    def _complete(self, model, call, max_tokens=500):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from evals.runners._providers import complete_openai

        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=self._fake_chat_response("hi"))
        asyncio.run(complete_openai(client, model, "hello", None, max_tokens, call=call))
        return client.chat.completions.create.call_args.kwargs

    def test_complete_openai_uses_max_completion_tokens_and_no_temperature(self):
        from evals.runners._providers import GENERATION

        kwargs = self._complete("gpt-5.5", _openai_choice("responder", "gpt-5.5").call(GENERATION))
        assert kwargs["max_completion_tokens"] == 500
        assert "max_tokens" not in kwargs, "max_tokens is rejected by gpt-5.x: must use max_completion_tokens"
        assert "temperature" not in kwargs and "top_p" not in kwargs

    def test_the_responder_role_runs_gpt_6_luna_at_reasoning_none_in_both_modes(self):
        from evals.runners._providers import GENERATION, PICKER

        choice = _openai_choice("responder")
        assert (choice.model, choice.source, choice.profile, choice.effort) == (
            "gpt-6-luna", "built-in", "openai_responder_none", "none")
        for purpose in (GENERATION, PICKER):
            kwargs = self._complete(choice.model, choice.call(purpose), 32)
            assert (kwargs["model"], kwargs["reasoning_effort"], kwargs["max_completion_tokens"]) == ("gpt-6-luna", "none", 32)

    def test_explicit_models_send_the_lowest_effort_they_take(self):
        from evals.runners._providers import GENERATION

        expected = {"gpt-5.5": "none", "gpt-6.3-astra": "low", "gpt-6.2-sol": "none", "gpt-5": "minimal",
                    "gpt-4o": None, "gpt-4o-2024-11-20": None, "gemini-3.1-pro-low": None}
        for model, effort in expected.items():
            choice = _openai_choice("responder", model)
            kwargs = self._complete(model, choice.call(GENERATION))
            if model == "gpt-6.2-sol":
                # Sol rejects none: an explicit Sol responder sends low, the lowest it takes.
                assert choice.effort == "low" and kwargs["reasoning_effort"] == "low"
            elif effort is None:
                assert "reasoning_effort" not in kwargs, f"{model} must get no reasoning_effort"
            else:
                assert kwargs["reasoning_effort"] == effort, model
            assert choice.source == "explicit" and choice.strict is False

    def test_openai_efforts_by_family(self):
        from evals.runners._providers import openai_effort, openai_efforts

        assert openai_efforts("gpt-6-luna")[0] == "none" and openai_efforts("gpt-6.4-luna")[0] == "none"
        assert "none" not in openai_efforts("gpt-6.2-sol") and openai_efforts("gpt-6.2-sol")[0] == "low"
        assert "none" not in openai_efforts("gpt-6.3-astra")
        assert openai_efforts("gpt-4o") == () and openai_efforts("gpt-4o-mini") == ()
        assert openai_efforts("some-gateway-alias") is None
        # A role's own model sends its profile's effort; a documented conflict is refused.
        assert openai_effort("gpt-6.2-sol", "low") == "low"
        import pytest as _pytest
        from evals.runners._providers import ModelChoiceError
        with _pytest.raises(ModelChoiceError, match="reasoning effort 'none'"):
            openai_effort("gpt-6.2-sol", "none")

    def test_supports_temperature_anthropic_classifier(self):
        """Claude 4.7 and later reject a non-default temperature; older models accept it."""
        from evals.runners._providers import _supports_temperature_anthropic

        for model in ("claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-5-5", "claude-sonnet-5", "claude-opus-5-5",
                      "claude-haiku-5-5", "claude-fable-5-2", "claude-mythos-preview"):
            assert _supports_temperature_anthropic(model) is False, model
        for model in ("claude-sonnet-4-6", "claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-6",
                      "claude-haiku-4-5-20251001", "claude-3-7-sonnet-20250219"):
            assert _supports_temperature_anthropic(model) is True, model

    def test_the_judge_role_runs_gpt_6_2_sol_at_low_with_a_strict_schema_copy(self):
        import copy as _copy
        from unittest.mock import MagicMock

        from evals.runners._providers import PAIRWISE, call_judge_openai
        from evals.judges.pairwise_judge import JUDGE_SYSTEM_PROMPT, VERDICT_SCHEMA

        before = _copy.deepcopy(VERDICT_SCHEMA)
        response = self._fake_chat_response('{"winner": "tie", "reasoning": "x", "criterion_scores": {}}')
        client = MagicMock()
        client.chat.completions.create = MagicMock(return_value=response)
        choice = _openai_choice("judge")
        assert (choice.model, choice.profile, choice.effort, choice.strict) == ("gpt-6.2-sol", "openai_judge_low", "low", True)
        call_judge_openai(client, "q", "L", "R", choice.model, JUDGE_SYSTEM_PROMPT, 700, VERDICT_SCHEMA,
                          call=choice.call(PAIRWISE))
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["reasoning_effort"] == "low" and kwargs["max_completion_tokens"] == 700
        assert "tools" not in kwargs and "tool_choice" not in kwargs and "temperature" not in kwargs
        schema = kwargs["response_format"]["json_schema"]
        assert schema["strict"] is True and schema["name"] == "submit_verdict"
        root = schema["schema"]
        assert root["additionalProperties"] is False and set(root["required"]) == set(root["properties"])
        scores = root["properties"]["criterion_scores"]
        assert scores["additionalProperties"] is False and set(scores["required"]) == set(scores["properties"])
        assert VERDICT_SCHEMA == before, "the strict copy must not mutate VERDICT_SCHEMA"
        assert "additionalProperties" not in VERDICT_SCHEMA["input_schema"]

    def test_an_explicit_or_gateway_judge_keeps_the_plain_schema(self):
        """An explicit gpt-5.5 judge keeps the transport it had: none, no strict. A gateway, where
        Gemini chokes on strict nested schemas, never gets strict, whatever the model."""
        from unittest.mock import MagicMock

        from evals.runners._providers import PAIRWISE, call_judge_openai
        from evals.judges.pairwise_judge import JUDGE_SYSTEM_PROMPT, VERDICT_SCHEMA

        for choice in (_openai_choice("judge", "gpt-5.5"),
                       _openai_choice("judge", "gemini-3.1-pro-low", {"OPENAI_BASE_URL": "http://localhost:8317/v1"}),
                       _openai_choice("judge", None, {"OPENAI_BASE_URL": "http://localhost:8317/v1"})):
            response = self._fake_chat_response('{"winner": "tie", "reasoning": "x", "criterion_scores": {}}')
            client = MagicMock()
            client.chat.completions.create = MagicMock(return_value=response)
            call_judge_openai(client, "q", "L", "R", choice.model, JUDGE_SYSTEM_PROMPT, 700, VERDICT_SCHEMA,
                              call=choice.call(PAIRWISE))
            kwargs = client.chat.completions.create.call_args.kwargs
            assert "strict" not in kwargs["response_format"]["json_schema"], choice
            assert kwargs["response_format"]["json_schema"]["schema"] is VERDICT_SCHEMA["input_schema"]
        assert _openai_choice("judge", "gpt-5.5").effort == "none"
        gateway = _openai_choice("judge", None, {"OPENAI_BASE_URL": "http://localhost:8317/v1"})
        assert (gateway.channel, gateway.model, gateway.strict) == ("gateway", "gpt-6.2-sol", False)

    def test_call_judge_openai_raises_on_empty_content(self):
        from unittest.mock import MagicMock

        from evals.runners._providers import call_judge_openai
        from evals.judges.pairwise_judge import JUDGE_SYSTEM_PROMPT, VERDICT_SCHEMA

        response = self._fake_chat_response("")
        response.choices[0].finish_reason = "length"
        client = MagicMock()
        client.chat.completions.create = MagicMock(return_value=response)
        with pytest.raises(RuntimeError, match="empty content"):
            call_judge_openai(client, "q", "L", "R", "gpt-6.2-sol", JUDGE_SYSTEM_PROMPT, 100, VERDICT_SCHEMA)

    def test_a_refused_or_empty_answer_is_invalid_not_empty_text(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from evals.runners._providers import GENERATION, Call, InvalidAnswer, complete_openai

        for content, refusal, finish in (("", None, "length"), (None, "I can't help with that.", "stop")):
            response = self._fake_chat_response(content)
            response.choices[0].message.refusal = refusal
            response.choices[0].finish_reason = finish
            client = MagicMock()
            client.chat.completions.create = AsyncMock(return_value=response)
            with pytest.raises(InvalidAnswer):
                asyncio.run(complete_openai(client, "gpt-6-luna", "q", None, 50, call=Call(GENERATION)))


# --------------------------------------------------------------------------- #
# Template / XSS escaping
# --------------------------------------------------------------------------- #


class TestPlatformInstructionStripping:
    """Footer-stripping fix for the BLOCKER: MCP system prompts contain
    Claude-Code-only protocol directives (Agent/Skills/Implants/Rules footer,
    route_and_load imperatives) that would otherwise be echoed by the LLM,
    polluting the bench comparison."""

    def test_strips_append_at_end_footer_instruction(self):
        from evals.runners.run_mcp_vs_vanilla import _strip_platform_instructions

        prompt = (
            "You are a helpful agent.\n"
            "Append at the end (labels in English, values are canonical IDs):\n"
            "**Agent**: [name] · **Skills**: [skills] · **Implants**: [implants] · **Rules**: [rules]\n"
            "\nAnswer the user."
        )
        out = _strip_platform_instructions(prompt)
        assert "Append at the end" not in out
        assert "**Agent**: [name]" not in out
        assert "BENCH MODE" in out

    def test_strips_route_and_load_imperatives(self):
        from evals.runners.run_mcp_vs_vanilla import _strip_platform_instructions

        prompt = (
            "Persona text.\n"
            "CRITICAL: You MUST call `route_and_load(query)` BEFORE answering ANY user query.\n"
            "This is a BLOCKING REQUIREMENT — do NOT answer without routing first.\n"
            "Body of agent prompt continues."
        )
        out = _strip_platform_instructions(prompt)
        assert "route_and_load" not in out
        assert "BLOCKING REQUIREMENT" not in out
        assert "Body of agent prompt continues." in out  # non-platform content preserved

    def test_appends_bench_mode_override(self):
        from evals.runners.run_mcp_vs_vanilla import _strip_platform_instructions

        out = _strip_platform_instructions("Anything.")
        assert "BENCH MODE" in out
        assert "Do NOT append any platform metadata footer" in out

    def test_preserves_unrelated_content(self):
        from evals.runners.run_mcp_vs_vanilla import _strip_platform_instructions

        prompt = "## Role\nYou are a senior engineer.\n## Skills\n- Python\n- Rust\n"
        out = _strip_platform_instructions(prompt)
        assert "You are a senior engineer." in out
        assert "Python" in out
        assert "Rust" in out


class TestTruncationDetection:
    """Per-query truncation flag fires when output_tokens approach the arm cap.
    Catches the case where a long-form prompt hits --max-tokens and gets cut
    mid-sentence — the report shows a ⚠ TRUNCATED badge so the reader knows
    the comparison is unfair."""

    def _build(self, vanilla_out: int, mcp_out: int, cap: int):
        from evals.runners._providers import PRICING
        from evals.runners.run_mcp_vs_vanilla import (
            BenchmarkResult, QueryRun, TrialResult, build_template_context,
        )
        from evals.judges.pairwise_judge import aggregate_with_swap

        def zero_usage(out: int) -> dict[str, int]:
            return {
                "input_tokens": 100,
                "output_tokens": out,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            }
        van = TrialResult(arm="vanilla", response_text="x", usage=zero_usage(vanilla_out), latency_ms=10)
        mcp = TrialResult(arm="mcp", response_text="y", usage=zero_usage(mcp_out), latency_ms=10,
                          mcp_meta={"agent": "u", "tier": "lite", "skills_loaded": [], "implants_loaded": [], "rules_loaded": []})
        jc = JudgeCall(winner="tie", reasoning="x", criterion_scores={},
                       usage={"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0})
        verdict = aggregate_with_swap(pos1=jc, pos2=jc, pos1_left_is="vanilla")
        run = QueryRun(idx=1, query="q", stream_idx=0, vanilla=van, mcp=mcp, verdict=verdict)
        result = BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "gpt-4o", "judge_model": "gpt-4o",
                    "seed": 0, "dataset": "wildbench", "commit_sha": "x", "max_tokens": cap,
                    "judge_max_tokens": 4096, "concurrency": 1},
            runs=[run], dataset_hash="h", wall_time_s=0.0,
            arm_pricing=PRICING["openai"], judge_pricing=PRICING["openai"],
        )
        return build_template_context(result)

    def test_truncated_when_output_near_cap(self):
        from evals.judges.pairwise_judge import JudgeCall  # noqa: F401 — used by _build

        ctx = self._build(vanilla_out=2048, mcp_out=2048, cap=2048)
        assert ctx["per_query"][0]["vanilla_truncated"] is True
        assert ctx["per_query"][0]["mcp_truncated"] is True
        assert ctx["summary"]["truncation_count"] == 1

    def test_not_truncated_when_well_under_cap(self):
        ctx = self._build(vanilla_out=500, mcp_out=800, cap=8192)
        assert ctx["per_query"][0]["vanilla_truncated"] is False
        assert ctx["per_query"][0]["mcp_truncated"] is False
        assert ctx["summary"]["truncation_count"] == 0

    def test_one_arm_truncated_other_not(self):
        ctx = self._build(vanilla_out=400, mcp_out=8100, cap=8192)
        assert ctx["per_query"][0]["vanilla_truncated"] is False
        assert ctx["per_query"][0]["mcp_truncated"] is True
        assert ctx["summary"]["truncation_count"] == 1


class TestInvalidMeasurements:
    """An arm without a usable answer, an unusable pick or a verdict that stays malformed makes
    the query invalid: it is listed among the exclusions and is never a win, a loss or a tie.
    The old synthetic TIE for an empty arm is gone."""

    @staticmethod
    def _trial(arm, text="answer", error=None):
        from evals.runners.run_mcp_vs_vanilla import TrialResult

        usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        return TrialResult(arm=arm, response_text=text, usage=usage, latency_ms=1, error=error,
                           mcp_meta={"agent": "u", "tier": "lite", "routing_path": "llm_picker", "skills_loaded": [],
                                     "implants_loaded": [], "rules_loaded": []} if arm == "mcp" else None)

    def test_an_arm_without_an_answer_is_not_judged(self):
        import asyncio
        from evals.runners.run_mcp_vs_vanilla import judge_arms

        verdict, reason = asyncio.run(judge_arms(None, "q", self._trial("vanilla", "", "InvalidAnswer: no text"),
                                                 self._trial("mcp")))
        assert verdict is None and reason == "vanilla arm: InvalidAnswer: no text"

    def test_an_invalid_answer_becomes_an_arm_error_without_retries(self):
        import asyncio
        from types import SimpleNamespace

        from evals.runners._providers import GENERATION, Call, InvalidAnswer
        from evals.runners.run_mcp_vs_vanilla import run_arm_vanilla

        calls = []

        async def complete(client, model, query, system_prompt, max_tokens, *, call):
            calls.append(call.purpose)
            raise InvalidAnswer("OpenAI generation answer has no text (finish_reason=length)")

        trial = asyncio.run(run_arm_vanilla(SimpleNamespace(complete=complete), None, "q", "m", 10,
                                            call=Call(GENERATION, label="vanilla")))
        assert calls == ["generation"]
        assert trial.response_text == "" and "finish_reason=length" in trial.error

    def test_a_verdict_that_stays_malformed_makes_the_query_invalid(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        import evals.runners.run_mcp_vs_vanilla as mod
        from evals.judges.pairwise_judge import JudgeValidationError
        from evals.runners._providers import Call, PAIRWISE

        attempts = []

        def bad_judge(**kwargs):
            attempts.append(kwargs["call"].purpose)
            raise JudgeValidationError("Judge returned invalid winner: None")

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(mod, "run_judge", bad_judge)
        monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
        plan = SimpleNamespace(judge_provider=None, judge_sync_client=None, judge=SimpleNamespace(model="j"),
                               judge_max_tokens=100, call=lambda purpose, label=None: Call(purpose))
        verdict, reason = asyncio.run(mod.judge_arms(plan, "q", self._trial("vanilla"), self._trial("mcp")))
        assert verdict is None and reason.startswith("judge: JudgeValidationError")
        assert attempts == [PAIRWISE] * 3

    def test_invalid_queries_enter_no_count_and_are_listed(self):
        from evals.runners._providers import PRICING
        from evals.runners.run_mcp_vs_vanilla import BenchmarkResult, QueryRun, build_template_context

        valid = QueryRun(idx=1, query="ok", stream_idx=0, vanilla=self._trial("vanilla"), mcp=self._trial("mcp"),
                         verdict=aggregate_with_swap(pos1=_jc("right"), pos2=_jc("left"), pos1_left_is="vanilla"))
        invalid = QueryRun(idx=2, query="broken", stream_idx=1, vanilla=self._trial("vanilla", "", "InvalidAnswer: refused"),
                           mcp=self._trial("mcp"), verdict=None, invalid="vanilla arm: InvalidAnswer: refused")
        result = BenchmarkResult(config={"provider": "openai", "provider_notes": "", "model": "m", "judge_model": "j",
                                         "seed": 0, "dataset": "d", "max_tokens": 100},
                                 runs=[valid, invalid], dataset_hash="h", wall_time_s=0.0,
                                 arm_pricing=PRICING["openai"], judge_pricing=PRICING["openai"])
        ctx = build_template_context(result)
        summary = ctx["summary"]
        assert (summary["mcp_wins"], summary["vanilla_wins"], summary["ties"]) == (1, 0, 0)
        assert (summary["valid_n"], summary["invalid_n"], ctx["n"], ctx["n_total"]) == (1, 1, 1, 2)
        assert ctx["exclusions"] == [{"idx": 2, "query_preview": "broken", "reason": "vanilla arm: InvalidAnswer: refused"}]
        assert ctx["per_query"][1]["final_verdict"] == "invalid"

    def test_no_valid_query_is_insufficient_data_not_a_tie(self):
        from evals.runners._providers import PRICING
        from evals.runners.run_mcp_vs_vanilla import BenchmarkResult, QueryRun, build_template_context

        invalid = QueryRun(idx=1, query="q", stream_idx=0, vanilla=self._trial("vanilla"), mcp=self._trial("mcp", "", "x"),
                           verdict=None, invalid="mcp arm: x")
        ctx = build_template_context(BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "m", "judge_model": "j", "seed": 0,
                    "dataset": "d"}, runs=[invalid], dataset_hash="h", wall_time_s=0.0,
            arm_pricing=PRICING["openai"], judge_pricing=PRICING["openai"]))
        assert ctx["summary"]["overall_winner"] == "insufficient" and ctx["summary"]["ties"] == 0

    @pytest.mark.parametrize("invalid, expected", [(1, "mcp"), (2, "insufficient")])
    def test_more_than_a_tenth_of_invalid_queries_is_insufficient_data(self, invalid, expected):
        """The valid rest of a run with many invalid queries may be its short or easy pairs: above
        bench_significance.MAX_INVALID_SHARE the headline names no winner, however the valid ones went."""
        from evals.runners._providers import PRICING
        from evals.runners.run_mcp_vs_vanilla import BenchmarkResult, QueryRun, build_template_context
        from evals.scripts.bench_significance import MAX_INVALID_SHARE

        won = aggregate_with_swap(pos1=_jc("right"), pos2=_jc("left"), pos1_left_is="vanilla")
        runs = [QueryRun(idx=i, query=f"q{i}", stream_idx=i, vanilla=self._trial("vanilla"), mcp=self._trial("mcp"),
                         verdict=None if i < invalid else won,
                         invalid="judge: JudgeTruncated: cut" if i < invalid else None)
                for i in range(10)]
        ctx = build_template_context(BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "m", "judge_model": "j", "seed": 0,
                    "dataset": "d"}, runs=runs, dataset_hash="h", wall_time_s=0.0,
            arm_pricing=PRICING["openai"], judge_pricing=PRICING["openai"]))
        summary = ctx["summary"]
        assert MAX_INVALID_SHARE == 0.10 and summary["overall_winner"] == expected
        assert (summary["mcp_wins"], summary["invalid_n"]) == (10 - invalid, invalid)
        if expected == "insufficient":
            assert summary["overall_winner_label"] == "Insufficient data"
            assert summary["overall_winner_margin"].startswith("2 of 10 queries invalid, above the 10%")


class TestJudgeRetry:
    """Judge calls must retry on transient API errors — arms already do, and
    a one-off RateLimitError from the judge should not collapse the whole
    query into a runtime failure."""

    def test_judge_with_swap_retries_on_transient_error(self):
        import asyncio
        from unittest.mock import patch

        from evals.runners._providers import Call, PAIRWISE
        from evals.runners.run_mcp_vs_vanilla import judge_with_swap
        from evals.judges.pairwise_judge import JudgeCall

        # Bypass the retry's SDK-specific exception filter — register our
        # sentinel as a retryable error type for this test.
        class _Transient(Exception):
            pass

        zero_usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        ok_call = JudgeCall(
            winner="left",
            reasoning="r",
            criterion_scores={k: 3 for k in (
                "left_helpfulness", "left_correctness", "left_depth", "left_structure", "left_intent_fit",
                "right_helpfulness", "right_correctness", "right_depth", "right_structure", "right_intent_fit",
            )},
            usage=dict(zero_usage),
        )

        calls = {"n": 0}

        def fake_run_judge(**kwargs):
            calls["n"] += 1
            # Throw transient once on EACH position so we exercise the retry
            # path for both pos1 and pos2.
            if calls["n"] in (1, 3):
                raise _Transient("simulated rate-limit")
            return ok_call

        async def _no_sleep(_seconds):
            return None

        with patch("evals.runners.run_mcp_vs_vanilla._get_retryable", return_value=(_Transient,)), \
             patch("evals.runners.run_mcp_vs_vanilla.run_judge", side_effect=fake_run_judge), \
             patch("evals.runners.run_mcp_vs_vanilla.asyncio.sleep", side_effect=_no_sleep):
            verdict = asyncio.run(judge_with_swap(
                judge_provider=None,  # not used by the mocked run_judge
                judge_sync_client=None,
                query="q",
                vanilla_text="v",
                mcp_text="m",
                judge_model="claude-sonnet-4-6",
                judge_max_tokens=100,
                call=Call(PAIRWISE),
            ))

        # Each position retried once (4 total: pos1 fail+ok, pos2 fail+ok).
        assert calls["n"] == 4
        assert verdict.final in {"vanilla", "mcp", "tie"}

    def test_judge_with_swap_retries_on_malformed_verdict(self):
        """A malformed verdict (e.g. missing `winner`) from a stochastic judge —
        common via a local proxy under concurrent load — is transient and must
        be re-rolled, not abort the whole run. Regression: a single incomplete
        tool_use payload crashed the entire benchmark with
        'Judge returned invalid winner: None'. This exercises the REAL retryable
        set (no `_get_retryable` patch), proving JudgeValidationError is wired in."""
        import asyncio
        from unittest.mock import patch

        from evals.runners._providers import Call, PAIRWISE
        from evals.runners.run_mcp_vs_vanilla import judge_with_swap
        from evals.judges.pairwise_judge import JudgeCall, JudgeValidationError

        zero_usage = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        ok_call = JudgeCall(
            winner="left",
            reasoning="r",
            criterion_scores={k: 3 for k in (
                "left_helpfulness", "left_correctness", "left_depth", "left_structure", "left_intent_fit",
                "right_helpfulness", "right_correctness", "right_depth", "right_structure", "right_intent_fit",
            )},
            usage=dict(zero_usage),
        )
        calls = {"n": 0}

        def fake_run_judge(**kwargs):
            calls["n"] += 1
            if calls["n"] in (1, 3):  # one malformed verdict on each position
                raise JudgeValidationError("Judge returned invalid winner: None (payload keys: [])")
            return ok_call

        async def _no_sleep(_seconds):
            return None

        with patch("evals.runners.run_mcp_vs_vanilla.run_judge", side_effect=fake_run_judge), \
             patch("evals.runners.run_mcp_vs_vanilla.asyncio.sleep", side_effect=_no_sleep):
            verdict = asyncio.run(judge_with_swap(
                judge_provider=None,
                judge_sync_client=None,
                query="q",
                vanilla_text="v",
                mcp_text="m",
                judge_model="claude-opus-4-8",
                judge_max_tokens=100,
                call=Call(PAIRWISE),
            ))

        assert calls["n"] == 4  # each position: malformed once + ok
        assert verdict.final in {"vanilla", "mcp", "tie"}

    def test_malformed_verdict_is_in_real_retryable_set(self):
        """JudgeValidationError must be registered as retryable, else the bench
        aborts on the first malformed verdict instead of re-rolling."""
        from evals.runners.run_mcp_vs_vanilla import _retryable_api_errors
        from evals.judges.pairwise_judge import JudgeValidationError

        assert JudgeValidationError in _retryable_api_errors()

    def test_call_judge_anthropic_raises_validation_error_on_no_tool_use(self):
        """If the (proxy-relayed) judge returns no tool_use block, the provider
        must raise the retryable JudgeValidationError — not a bare RuntimeError
        that aborts the run un-retried. Same root cause as winner=None: an
        intermittently malformed judge response under proxy load."""
        from unittest.mock import MagicMock
        import pytest

        from evals.runners._providers import call_judge_anthropic
        from evals.judges.pairwise_judge import JudgeValidationError, VERDICT_SCHEMA

        client = MagicMock()
        resp = MagicMock()
        resp.content = []  # no tool_use block — judge produced no verdict
        resp.stop_reason = "end_turn"
        client.messages.create.return_value = resp

        with pytest.raises(JudgeValidationError, match="no tool_use"):
            call_judge_anthropic(
                client, "q", "L", "R", "claude-opus-4-8", "sys", 4096, VERDICT_SCHEMA,
            )


class TestHarnessContamination:
    """The bench sends no tools, so any tool-call XML / system-reminder in a
    completion is agentic-harness scaffolding leaked by the backend proxy. Such
    a response is not a faithful arm answer — the runner must re-roll to capture
    a valid one (the leak is intermittent), mirroring the judge's verdict re-roll."""

    def test_has_harness_artifacts_detects_leak_not_legit_code(self):
        from evals.runners._providers import has_harness_artifacts

        # Real leaked scaffolding (from a contaminated bench run) → True.
        assert has_harness_artifacts('ok\n<invocation>\n<parameter name="command">pwd</parameter>\n</invocation>')
        assert has_harness_artifacts("system<system-reminder>The user opened /tmp/</system-reminder>")
        assert has_harness_artifacts('text\n<invoke name="bash">')
        # Legitimate content using `<` must NOT trip the detector.
        assert not has_harness_artifacts("```csharp\npublic List<int> f() {}\n```")
        assert not has_harness_artifacts("Use <summary> tags; if a < b then ...")
        assert not has_harness_artifacts("")
        assert not has_harness_artifacts(None)

    def test_contaminated_response_error_in_retryable_set(self):
        from evals.runners.run_mcp_vs_vanilla import _retryable_api_errors
        from evals.runners._providers import ContaminatedResponseError

        assert ContaminatedResponseError in _retryable_api_errors()

    def test_run_arm_re_rolls_contaminated_completion_until_valid(self):
        """User requirement: a valid arm response must be returned. A contaminated
        completion is re-rolled via the REAL retryable set (no _get_retryable
        patch) until clean — not scored as garbage and not crashing the run."""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import patch

        from evals.runners.run_mcp_vs_vanilla import run_arm_vanilla
        from evals.runners._providers import GENERATION, Call, ContaminatedResponseError

        usage = {"input_tokens": 1, "output_tokens": 1,
                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        calls = {"n": 0}

        async def fake_complete(client, model, query, system_prompt, max_tokens, *, call):
            calls["n"] += 1
            if calls["n"] == 1:  # backend leaks harness scaffolding once
                raise ContaminatedResponseError("leaked <invocation> scaffolding")
            return "clean essay answer", dict(usage), 10

        provider = SimpleNamespace(complete=fake_complete)

        async def _no_sleep(_s):
            return None

        with patch("evals.runners.run_mcp_vs_vanilla.asyncio.sleep", side_effect=_no_sleep):
            res = asyncio.run(run_arm_vanilla(provider, None, "q", "claude-opus-4-8", 100,
                                              call=Call(GENERATION, label="vanilla")))

        assert calls["n"] == 2  # contaminated once, re-rolled, then clean
        assert res.response_text == "clean essay answer"
        assert res.arm == "vanilla"


class TestPerModelPricing:
    """Per-model pricing lookup so report $-numbers stay correct regardless
    of which --model is passed."""

    def test_exact_match(self):
        from evals.runners._providers import get_pricing

        p = get_pricing("gpt-4o")
        assert p["input"] == 2.50
        assert p["output"] == 10.00

    def test_dated_snapshot_falls_back_to_alias(self):
        from evals.runners._providers import get_pricing

        # gpt-4o-2024-11-20 should match the gpt-4o entry via prefix.
        p = get_pricing("gpt-4o-2024-11-20")
        assert p["input"] == 2.50

    def test_anthropic_sonnet(self):
        from evals.runners._providers import get_pricing

        p = get_pricing("claude-sonnet-4-6")
        assert p["input"] == 3.00
        assert p["output"] == 15.00

    def test_anthropic_opus_current_judge(self):
        """Opus 4.8 is the default judge (.env JUDGE_MODEL). It must resolve to
        the real $5/$25 Opus rate, not the conservative unknown-model fallback —
        otherwise reported judge cost silently inflates to $15/$75."""
        from evals.runners._providers import get_pricing

        p = get_pricing("claude-opus-4-8")
        assert p["input"] == 5.00
        assert p["output"] == 25.00

    def test_an_unknown_model_has_no_price(self):
        """No high stand-in rate replaces an unknown price: a report shows the cost as unknown."""
        from evals.runners._providers import get_pricing

        assert get_pricing("some-future-mystery-model") is None
        assert get_pricing("google/gemma-4-31b-it", "openrouter") is None

    def test_table_and_alias_prices_are_marked_as_estimates(self):
        from evals.runners._providers import get_pricing

        assert get_pricing("gpt-6.2-sol")["basis"] == "estimate: the code's price table"
        assert get_pricing("gpt-4o-2024-11-20")["basis"] == "estimate: the code's price of gpt-4o"
        assert (get_pricing("gpt-6-luna")["input"], get_pricing("gpt-6-luna")["output"]) == (0.10, 0.50)
        assert (get_pricing("gpt-6.2-sol")["input"], get_pricing("gpt-6.2-sol")["output"]) == (2.00, 10.00)

    def test_longest_alias_match_wins_for_overlapping_prefixes(self):
        """A dated snapshot of a more-specific alias must not match the shorter
        alias first. Regression: insertion-order iteration let `gpt-5.5-pro-…`
        match `gpt-5.5-` and pick up the cheaper non-Pro rate."""
        from evals.runners._providers import get_pricing

        p = get_pricing("gpt-5.5-pro-2026-01-01")
        # Must resolve to gpt-5.5-pro, not gpt-5.5.
        assert p["input"] == 30.00
        assert p["output"] == 180.00


class TestRunJudgeDocstring:
    """`run_judge.__doc__` must actually be the docstring — a triple-quoted
    string placed after another statement in the body becomes an unused
    runtime literal, not `__doc__`, and that broke `help(run_judge)`."""

    def test_run_judge_has_docstring(self):
        from evals.judges.pairwise_judge import run_judge
        doc = run_judge.__doc__
        # Split per Ruff PT018: distinct assertions give clearer pytest output
        # — `doc is None` and `doc is "" / whitespace-only` are different bugs.
        assert doc is not None, "run_judge has no __doc__ (docstring placed after another statement?)"
        assert doc.strip(), "run_judge.__doc__ is whitespace-only"
        assert "Provider-agnostic" in doc


class TestVerdictValidation:
    """Provider payloads must conform to VERDICT_SCHEMA before being accepted —
    otherwise a malformed response would degrade to a real-looking TIE inside
    aggregate_with_swap, silently skewing benchmark numbers."""

    @staticmethod
    def _scores() -> dict[str, int]:
        return {k: 3 for k in (
            "left_helpfulness", "left_correctness", "left_depth",
            "left_structure", "left_intent_fit",
            "right_helpfulness", "right_correctness", "right_depth",
            "right_structure", "right_intent_fit",
        )}

    def test_accepts_well_formed_payload(self):
        from evals.judges.pairwise_judge import _validate_verdict_payload

        winner, reasoning, scores = _validate_verdict_payload({
            "winner": "left",
            "reasoning": "left is more direct.",
            "criterion_scores": self._scores(),
        })
        assert winner == "left"
        assert reasoning == "left is more direct."
        assert scores == self._scores()

    def test_rejects_invalid_winner(self):
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        with pytest.raises(RuntimeError, match="invalid winner"):
            _validate_verdict_payload({
                "winner": "banana",
                "reasoning": "x",
                "criterion_scores": self._scores(),
            })

    def test_rejects_missing_reasoning(self):
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        with pytest.raises(RuntimeError, match="reasoning"):
            _validate_verdict_payload({
                "winner": "left",
                "criterion_scores": self._scores(),
            })

    def test_rejects_incomplete_criterion_scores(self):
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        with pytest.raises(RuntimeError, match="criterion_scores"):
            _validate_verdict_payload({
                "winner": "left",
                "reasoning": "x",
                "criterion_scores": {"left_helpfulness": 3},
            })

    def test_rejects_non_integer_criterion_score(self):
        """VERDICT_SCHEMA pins `integer 1..10`; a string score must fail-fast,
        not bleed into criterion_scores as garbage analytics data."""
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        bad = self._scores()
        bad["left_helpfulness"] = "five"  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="non-integer"):
            _validate_verdict_payload({"winner": "left", "reasoning": "x", "criterion_scores": bad})

    def test_rejects_boolean_score_disguised_as_int(self):
        """`bool` is a subclass of `int` in Python, so `True` would silently
        sail through a plain `isinstance(int)` check as 1. The validator must
        reject it explicitly."""
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        bad = self._scores()
        bad["left_helpfulness"] = True  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="non-integer"):
            _validate_verdict_payload({"winner": "left", "reasoning": "x", "criterion_scores": bad})

    def test_rejects_out_of_range_criterion_score(self):
        from evals.judges.pairwise_judge import _validate_verdict_payload
        import pytest

        for bad_value in (0, 11, -1, 100):   # scale is 1..10 (Phase 2); 11 is out of range
            bad = self._scores()
            bad["right_correctness"] = bad_value
            with pytest.raises(RuntimeError, match="out-of-range"):
                _validate_verdict_payload({"winner": "right", "reasoning": "x", "criterion_scores": bad})

    def test_scale_is_1_to_10_and_single_sourced(self):
        """Phase 2 widened the scale to 1–10, single-sourced from _SCORE_MAX:
        the schema maxima, the validation range, and the constant must all agree."""
        from evals.judges.pairwise_judge import (
            _SCORE_MAX, _validate_verdict_payload, VERDICT_SCHEMA,
        )
        assert _SCORE_MAX == 10
        props = VERDICT_SCHEMA["input_schema"]["properties"]["criterion_scores"]["properties"]
        assert {p["maximum"] for p in props.values()} == {_SCORE_MAX}
        # A perfect 10 across the board must now validate.
        top = self._scores()
        for k in top:
            top[k] = _SCORE_MAX
        winner, _r, scores = _validate_verdict_payload({"winner": "left", "reasoning": "x", "criterion_scores": top})
        assert scores["left_helpfulness"] == 10

    def test_invalid_payload_raises_judge_validation_error(self):
        """Validation failures must be the typed JudgeValidationError (a
        RuntimeError subclass) so the runner's retry wrapper can re-roll a
        malformed verdict while existing `except RuntimeError` callers and the
        match-based tests above keep working. Mirrors the real crash: the judge
        returned a tool_use payload with no `winner`."""
        from evals.judges.pairwise_judge import _validate_verdict_payload, JudgeValidationError
        import pytest

        assert issubclass(JudgeValidationError, RuntimeError)
        with pytest.raises(JudgeValidationError, match="invalid winner"):
            _validate_verdict_payload({"reasoning": "x", "criterion_scores": self._scores()})  # winner missing


class TestPricingSplitBetweenArmAndJudge:
    """Cross-provider / different-model judge runs bill arm answers and picks against the arm's
    rates and verdicts against the judge's, from every answer the run received."""

    def _build_ctx(self, *, arm_pricing, judge_pricing, answers=None) -> dict:
        from evals.runners.run_mcp_vs_vanilla import (
            BenchmarkResult, QueryRun, TrialResult, build_template_context,
        )
        from evals.judges.pairwise_judge import aggregate_with_swap, JudgeCall

        def usage(out: int, *, cache_create: int = 0) -> dict[str, int]:
            return {"input_tokens": 1_000_000, "output_tokens": out, "cache_creation_input_tokens": cache_create,
                    "cache_read_input_tokens": 0}

        van = TrialResult(arm="vanilla", response_text="x", usage=usage(0), latency_ms=10)
        mcp = TrialResult(arm="mcp", response_text="y", usage=usage(0, cache_create=1_000_000), latency_ms=10,
                          mcp_meta={"agent": "u", "tier": "lite", "skills_loaded": [], "implants_loaded": [], "rules_loaded": []})
        jc = JudgeCall(winner="tie", reasoning="x", criterion_scores={}, usage=usage(1_000_000))
        verdict = aggregate_with_swap(pos1=jc, pos2=jc, pos1_left_is="vanilla")
        run = QueryRun(idx=1, query="q", stream_idx=0, vanilla=van, mcp=mcp, verdict=verdict)
        if answers is None:
            answers = [_answer("generation", usage(0), "vanilla"),
                       _answer("generation", usage(0, cache_create=1_000_000), "mcp"),
                       _answer("pairwise", usage(1_000_000)), _answer("pairwise", usage(1_000_000))]
        result = BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "gpt-4o",
                    "judge_provider": "anthropic", "judge_model": "claude-opus-4-7",
                    "seed": 0, "dataset": "wildbench", "commit_sha": "x", "max_tokens": 2048,
                    "judge_max_tokens": 4096, "concurrency": 1},
            runs=[run], dataset_hash="h", wall_time_s=0.0,
            arm_pricing=arm_pricing, judge_pricing=judge_pricing, answers=answers,
        )
        return build_template_context(result)

    def test_judge_row_uses_judge_pricing_not_arm_pricing(self):
        # Arm: gpt-4o ($2.50 / $10.00). Judge: claude-opus-4-7 ($5.00 / $25.00).
        # The judge answered twice (positional swap): 2M output tokens.
        from evals.runners._providers import get_pricing

        ctx = self._build_ctx(arm_pricing=get_pricing("gpt-4o"), judge_pricing=get_pricing("claude-opus-4-7"))
        rows = {row["label"]: row for row in ctx["cost_breakdown"]}
        # If arm pricing leaked in here, the result would be $20.0000.
        assert rows["Judge, both orders"]["output_usd"] == "$50.0000"
        assert rows["Judge, both orders"]["answers"] == 2
        assert rows["Answers, vanilla arm"]["input_usd"] == "$2.5000"

    def test_cache_creation_column_present_in_every_row(self):
        from evals.runners._providers import get_pricing

        arm = get_pricing("claude-sonnet-4-6")
        ctx = self._build_ctx(arm_pricing=arm, judge_pricing=arm)
        for row in ctx["cost_breakdown"]:
            assert "cache_creation_tokens" in row
            assert "cache_creation_usd" in row
        rows = {row["label"]: row for row in ctx["cost_breakdown"]}
        # The MCP arm's answer created 1M cache tokens; at sonnet $3.75/1M → $3.7500.
        assert rows["Answers, MCP arm"]["cache_creation_usd"] == "$3.7500"

    def test_total_row_sums_dollars_from_per_role_rows(self):
        from evals.runners._providers import get_pricing

        ctx = self._build_ctx(arm_pricing=get_pricing("gpt-4o"), judge_pricing=get_pricing("claude-opus-4-7"))
        rows = {row["label"]: row for row in ctx["cost_breakdown"]}
        total = float(rows["TOTAL"]["total_usd"].lstrip("$"))
        expected = sum(float(rows[label]["total_usd"].lstrip("$")) for label in
                       ("Answers, vanilla arm", "Answers, MCP arm", "Agent picker", "Judge, both orders"))
        assert abs(total - expected) < 1e-4

    def test_total_row_components_consistent_with_total(self):
        from evals.runners._providers import get_pricing

        ctx = self._build_ctx(arm_pricing=get_pricing("gpt-4o"), judge_pricing=get_pricing("claude-opus-4-7"))
        t = {row["label"]: row for row in ctx["cost_breakdown"]}["TOTAL"]
        components = sum(float(t[key].lstrip("$")) for key in ("input_usd", "output_usd", "cache_read_usd",
                                                               "cache_creation_usd"))
        assert abs(components - float(t["total_usd"].lstrip("$"))) < 1e-4

    def test_retries_and_picks_count_and_unknown_stays_unknown(self):
        from evals.runners._providers import get_pricing

        usage = {"input_tokens": 1_000_000, "output_tokens": 0, "cache_creation_input_tokens": 0,
                 "cache_read_input_tokens": 0}
        answers = [_answer("generation", usage, "vanilla"), _answer("generation", usage, "mcp"),
                   _answer("picker", usage), _answer("picker", usage),
                   _answer("pairwise", usage), _answer("pairwise", None), _answer("pairwise", usage)]
        ctx = self._build_ctx(arm_pricing=get_pricing("gpt-4o"), judge_pricing=None, answers=answers)
        rows = {row["label"]: row for row in ctx["cost_breakdown"]}
        assert rows["Agent picker"]["answers"] == 2 and rows["Agent picker"]["total_usd"] == "$5.0000"
        assert rows["Judge, both orders"]["answers"] == 3 and rows["Judge, both orders"]["without_usage"] == 1
        assert rows["Judge, both orders"]["total_usd"] == "unknown" and rows["TOTAL"]["total_usd"] == "unknown"
        assert ctx["summary"]["total_cost_usd"] == "unknown"
        assert ctx["summary"]["cost_arms_usd"] == "$10.0000"  # two answers and two picks at $2.50


class TestStreamIdxIsNotSourceIdx:
    """`source_idx` used to advertise itself as the HuggingFace split row index,
    but `sample_queries` reads `enumerate` on a shuffled streaming iterator —
    that's the stream position, not a recoverable provenance pointer. The
    field was renamed to `stream_idx` to stop misleading downstream readers."""

    def test_queryrun_has_stream_idx_not_source_idx(self):
        from evals.runners.run_mcp_vs_vanilla import QueryRun
        fields = {f.name for f in QueryRun.__dataclass_fields__.values()}
        assert "stream_idx" in fields
        assert "source_idx" not in fields, (
            "source_idx is misleading (it's the shuffled-stream position, not the HF row index). "
            "Use stream_idx so downstream tooling doesn't try to pass it to fetch --idx."
        )


class TestBuildMcpSystemPromptRoutingFidelity:
    """The MCP arm must replicate `route_and_load`'s routing path, not bypass
    it with raw `match_keywords`. Each routing branch (cache hit, keyword
    override, ambiguous veto, meta-query, cache-miss fallback) must surface
    via `mcp_meta["routing_path"]` so the report can show how many bench
    queries reflect real production routing vs. the deterministic fallback."""

    @staticmethod
    def _patches(*, lookup_cache_result, keyword_veto_result, is_meta, match_keywords_result):
        """Build a context manager that patches the production routing
        primitives for build_mcp_system_prompt. The patched _load_and_enrich
        returns a dummy prompt + empty skill/implant/rule sets so we only
        observe the routing-decision logic.
        """
        import asyncio
        from unittest.mock import patch, AsyncMock, MagicMock

        # router.lookup_cache returns a RouterDecision-like object or None.
        cached_decision = None
        if lookup_cache_result is not None:
            cached_decision = MagicMock()
            cached_decision.target_agent = lookup_cache_result

        async def _async_load(agent_name, query, history, *_):
            return (f"prompt-for-{agent_name}", [], [], [], "lite")

        async def _async_lookup(query, ctx):
            return cached_decision

        fake_router = MagicMock()
        fake_router.lookup_cache = AsyncMock(side_effect=_async_lookup)
        fake_router.keyword_veto = MagicMock(return_value=keyword_veto_result)
        fake_router.match_keywords = MagicMock(return_value=match_keywords_result)
        return patch.multiple(
            "evals.runners.run_mcp_vs_vanilla",
            _get_router=MagicMock(return_value=fake_router),
            _strip_platform_instructions=MagicMock(side_effect=lambda p: p),
        ), patch.multiple(
            "src.server",
            _load_and_enrich=AsyncMock(side_effect=_async_load),
            _is_meta_query=MagicMock(return_value=is_meta),
        )

    def _run(self, *, pick_agent=None, **kwargs) -> dict:
        import asyncio
        from evals.runners.run_mcp_vs_vanilla import build_mcp_system_prompt
        patches = self._patches(**kwargs)
        # ExitStack-like manual entry since _patches returns a tuple
        ctx0 = patches[0]
        ctx1 = patches[1]
        with ctx0, ctx1:
            _prompt, meta = asyncio.run(build_mcp_system_prompt("any query", pick_agent=pick_agent))
        return meta

    def test_cache_hit_no_veto(self):
        meta = self._run(
            lookup_cache_result="software_engineer",
            keyword_veto_result=None,
            is_meta=False,
            match_keywords_result=[],
        )
        assert meta["agent"] == "software_engineer"
        assert meta["routing_path"] == "cache_hit"

    def test_cache_hit_keyword_override(self):
        meta = self._run(
            lookup_cache_result="software_engineer",
            keyword_veto_result="lawyer",
            is_meta=False,
            match_keywords_result=[],
        )
        assert meta["agent"] == "lawyer"
        assert meta["routing_path"] == "keyword_override_cached"

    def test_cache_hit_ambiguous_veto_falls_back_to_keyword(self):
        from src.engine.router import KEYWORD_VETO_ROUTE_REQUIRED
        meta = self._run(
            lookup_cache_result="software_engineer",
            keyword_veto_result=KEYWORD_VETO_ROUTE_REQUIRED,
            is_meta=False,
            match_keywords_result=[("data_analyst", 3)],
        )
        assert meta["agent"] == "data_analyst"
        assert meta["routing_path"] == "keyword_fallback_after_ambiguous_veto"

    def test_cache_miss_meta_query_picks_universal_agent(self):
        meta = self._run(
            lookup_cache_result=None,
            keyword_veto_result=None,
            is_meta=True,
            match_keywords_result=[("software_engineer", 5)],  # ignored — meta wins
        )
        assert meta["agent"] == "universal_agent"
        assert meta["routing_path"] == "meta_query"

    def test_cache_miss_non_meta_uses_keyword_fallback(self):
        meta = self._run(
            lookup_cache_result=None,
            keyword_veto_result=None,
            is_meta=False,
            match_keywords_result=[("debate_moderator", 2)],
        )
        assert meta["agent"] == "debate_moderator"
        assert meta["routing_path"] == "keyword_fallback"

    def test_cache_miss_no_keyword_hits_falls_back_to_universal_agent(self):
        meta = self._run(
            lookup_cache_result=None,
            keyword_veto_result=None,
            is_meta=False,
            match_keywords_result=[],
        )
        assert meta["agent"] == "universal_agent"
        assert meta["routing_path"] == "keyword_fallback"

    def test_cache_miss_uses_llm_picker_when_available(self):
        """With a picker wired in (production parity), cache-miss routing goes to
        the LLM-picker, not the keyword stand-in — the keyword hit is ignored."""
        async def _pick(_q):
            return "system_architect"
        meta = self._run(
            pick_agent=_pick,
            lookup_cache_result=None,
            keyword_veto_result=None,
            is_meta=False,
            match_keywords_result=[("debate_moderator", 9)],  # ignored when picker present
        )
        assert meta["agent"] == "system_architect"
        assert meta["routing_path"] == "llm_picker"

    def test_ambiguous_veto_uses_llm_picker_when_available(self):
        from src.engine.router import KEYWORD_VETO_ROUTE_REQUIRED
        async def _pick(_q):
            return "data_analyst"
        meta = self._run(
            pick_agent=_pick,
            lookup_cache_result="software_engineer",
            keyword_veto_result=KEYWORD_VETO_ROUTE_REQUIRED,
            is_meta=False,
            match_keywords_result=[("debate_moderator", 9)],  # ignored when picker present
        )
        assert meta["agent"] == "data_analyst"
        assert meta["routing_path"] == "llm_picker_after_ambiguous_veto"

    def test_meta_query_ignores_picker(self):
        """Meta-queries route to universal_agent regardless of any picker."""
        async def _pick(_q):
            raise AssertionError("picker must not be called for a meta-query")
        meta = self._run(
            pick_agent=_pick,
            lookup_cache_result=None,
            keyword_veto_result=None,
            is_meta=True,
            match_keywords_result=[],
        )
        assert meta["agent"] == "universal_agent"
        assert meta["routing_path"] == "meta_query"


class TestAgentPicker:
    """The picker of one run maps the arm model's answer to a catalog agent. universal_agent is a
    pick only when the answer names it: an empty, refused, cut-off or unknown answer is an error,
    retried and then raised, never cached and never turned into universal_agent."""

    CATALOG = [{"name": n, "role": f"{n} role"} for n in ("system_architect", "data_analyst", "universal_agent")]

    @staticmethod
    def _provider(replies, seen=None):
        from types import SimpleNamespace

        from evals.runners._providers import InvalidAnswer

        replies = iter(replies)

        async def complete(client, model, query, system_prompt, max_tokens, *, call):
            if seen is not None:
                seen.append({"model": model, "query": query, "max_tokens": max_tokens, "call": call,
                             "system": system_prompt})
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            if reply == "":
                raise InvalidAnswer("OpenAI picker answer has no text (finish_reason=length)")
            return reply, {}, 1

        return SimpleNamespace(name="openai", complete=complete)

    def _picker(self, replies, catalog=None, seen=None, ledger=None):
        from evals.runners._providers import PICKER, Call
        from evals.runners.run_mcp_vs_vanilla import AgentPicker

        return AgentPicker(self._provider(replies, seen), None, "m", catalog or self.CATALOG,
                           call=Call(PICKER, effort="none", ledger=ledger))

    @staticmethod
    def _run(coro, monkeypatch):
        import asyncio

        import evals.runners.run_mcp_vs_vanilla as mod

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
        return asyncio.run(coro)

    def test_exact_name_and_a_name_in_a_sentence(self, monkeypatch):
        assert self._run(self._picker(["system_architect"]).pick("q"), monkeypatch) == "system_architect"
        assert self._run(self._picker(["The best fit is data_analyst."]).pick("q"), monkeypatch) == "data_analyst"

    def test_naming_universal_agent_is_a_regular_pick(self, monkeypatch):
        assert self._run(self._picker(["universal_agent"]).pick("q"), monkeypatch) == "universal_agent"

    def test_the_request_is_a_32_token_picker_call_of_the_arm_model(self, monkeypatch):
        seen = []
        self._run(self._picker(["data_analyst"], seen=seen).pick("q"), monkeypatch)
        assert seen[0]["max_tokens"] == 32 and seen[0]["model"] == "m"
        assert seen[0]["call"].purpose == "picker" and seen[0]["call"].effort == "none"
        assert "- data_analyst: data_analyst role" in seen[0]["system"]

    @pytest.mark.parametrize("replies, message", [
        (["none of the above"] * 3, "names no agent"),
        (["", "", ""], "no text"),
        (["Either system_architect or data_analyst"] * 3, "names 2 agents"),
    ])
    def test_unusable_answers_are_errors_after_retries(self, monkeypatch, replies, message):
        from evals.runners.run_mcp_vs_vanilla import PickerError

        with pytest.raises(PickerError, match=message):
            self._run(self._picker(replies).pick("q"), monkeypatch)

    def test_a_refusal_is_retried_and_a_later_valid_pick_is_kept(self, monkeypatch):
        from evals.runners._providers import InvalidAnswer

        picker = self._picker([InvalidAnswer("OpenAI picker answer refused: 'no'"), "data_analyst"])
        assert self._run(picker.pick("q"), monkeypatch) == "data_analyst"

    def test_an_error_is_never_cached_but_a_valid_pick_is(self, monkeypatch):
        from evals.runners.run_mcp_vs_vanilla import PickerError

        seen = []
        picker = self._picker(["", "", "", "data_analyst"], seen=seen)
        with pytest.raises(PickerError):
            self._run(picker.pick("q"), monkeypatch)
        assert self._run(picker.pick("q"), monkeypatch) == "data_analyst"
        assert self._run(picker.pick("q"), monkeypatch) == "data_analyst"
        assert len(seen) == 4  # three failed attempts, one valid pick, then the cache

    def test_two_runs_with_the_same_model_and_query_keep_their_own_catalogs(self, monkeypatch):
        first = self._picker(["data_analyst"], catalog=[{"name": "data_analyst"}, {"name": "universal_agent"}])
        second = self._picker(["data_analyst"] * 3, catalog=[{"name": "lawyer"}, {"name": "universal_agent"}])
        assert self._run(first.pick("same query"), monkeypatch) == "data_analyst"
        from evals.runners.run_mcp_vs_vanilla import PickerError
        with pytest.raises(PickerError):
            # The second run's catalog has no data_analyst; the first run's pick does not leak in.
            self._run(second.pick("same query"), monkeypatch)

    @pytest.mark.parametrize("explicit, model, effort, budget", [
        ("gpt-6.2-sol", "gpt-6.2-sol", "low", 4096),
        ("gpt-6.3-astra", "gpt-6.3-astra", "low", 4096),
        (None, "gpt-6-luna", "none", 32),  # the responder role: effort none, nothing to reason with
        ("gpt-4o", "gpt-4o", None, 32),  # no reasoning at all
    ])
    def test_the_picker_budget_leaves_room_for_the_arm_model_s_reasoning(self, monkeypatch, explicit, model, effort,
                                                                         budget):
        """An explicit Sol or Astra responder picks at effort low, whose reasoning counts against
        max_completion_tokens: 32 tokens would end the pick before the agent's name."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from evals.runners._providers import PICKER, complete_openai
        from evals.runners.run_mcp_vs_vanilla import AgentPicker

        choice = _openai_choice("responder", explicit)
        message = MagicMock(content="data_analyst", refusal=None)
        response = MagicMock(choices=[MagicMock(message=message, finish_reason="stop")], model=model,
                             usage=FakeOpenAIUsage(prompt_tokens=300, completion_tokens=3))
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=response)
        picker = AgentPicker(SimpleNamespace(complete=complete_openai), client, choice.model, self.CATALOG,
                             call=choice.call(PICKER))
        assert self._run(picker.pick("q"), monkeypatch) == "data_analyst"
        kwargs = client.chat.completions.create.call_args.kwargs
        assert (kwargs["model"], kwargs.get("reasoning_effort"), kwargs["max_completion_tokens"]) == (model, effort, budget)
        assert choice.facts()["budgets"] == {"picker": budget}  # the run records it with the arms' model

    def test_picks_are_counted_as_picker_answers(self, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        from evals.runners._providers import Ledger, PICKER, Call, complete_openai
        from evals.runners.run_mcp_vs_vanilla import AgentPicker
        from types import SimpleNamespace

        message = MagicMock(content="data_analyst", refusal=None)
        response = MagicMock(choices=[MagicMock(message=message, finish_reason="stop")], model="gpt-6-luna",
                             usage=FakeOpenAIUsage(prompt_tokens=300, completion_tokens=3))
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=response)
        ledger = Ledger()
        picker = AgentPicker(SimpleNamespace(complete=complete_openai), client, "gpt-6-luna", self.CATALOG,
                             call=Call(PICKER, effort="none", ledger=ledger))
        assert self._run(picker.pick("q"), monkeypatch) == "data_analyst"
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["max_completion_tokens"] == 32 and kwargs["reasoning_effort"] == "none"
        assert [(a["purpose"], a["model"], a["usage"]["input_tokens"]) for a in ledger.answers()] == [
            ("picker", "gpt-6-luna", 300)]


class TestTransientHfErrorClassification:
    """Dataset-load retries must fire on transient HF/network failures (5xx,
    429, connection/timeout) but NOT on deterministic ones (404, auth)."""

    @staticmethod
    def _http(code):
        class _Resp:
            status_code = code
        class _Err(Exception):
            response = _Resp()
        return _Err(f"http {code}")

    def test_5xx_is_transient(self):
        from evals.runners.run_mcp_vs_vanilla import _is_transient_hf_error
        assert _is_transient_hf_error(self._http(504)) is True
        assert _is_transient_hf_error(self._http(500)) is True

    def test_429_is_transient(self):
        from evals.runners.run_mcp_vs_vanilla import _is_transient_hf_error
        assert _is_transient_hf_error(self._http(429)) is True

    def test_4xx_not_transient(self):
        from evals.runners.run_mcp_vs_vanilla import _is_transient_hf_error
        assert _is_transient_hf_error(self._http(404)) is False
        assert _is_transient_hf_error(self._http(403)) is False

    def test_connection_error_by_name_is_transient(self):
        from evals.runners.run_mcp_vs_vanilla import _is_transient_hf_error
        class ConnectTimeout(Exception):
            pass
        assert _is_transient_hf_error(ConnectTimeout("x")) is True

    def test_plain_exception_not_transient(self):
        from evals.runners.run_mcp_vs_vanilla import _is_transient_hf_error
        assert _is_transient_hf_error(ValueError("nope")) is False


class TestSampleQueriesRetry:
    """A transient HF 504 during dataset load is retried (fixed seed ⇒ the
    retried load is deterministic); a non-transient 404 propagates."""

    class _DS:
        def __init__(self, rows):
            self.rows = rows
        def shuffle(self, **_kwargs):
            return self
        def __iter__(self):
            return iter(self.rows)

    class _Spec:
        hf_id = "x"
        config = None
        split = "train"
        @staticmethod
        def extract_query(row):
            return row["q"]

    def _patch(self, loader, monkeypatch):
        import evals.runners.run_mcp_vs_vanilla as mod
        monkeypatch.setattr(mod, "DATASETS", {"wildbench": self._Spec()})
        monkeypatch.setattr(mod, "_require_load_dataset", lambda: loader)
        monkeypatch.setattr(mod.time, "sleep", lambda *_a, **_k: None)  # skip real backoff
        return mod

    def test_retries_then_succeeds(self, monkeypatch):
        class _Resp:
            status_code = 504
        class _HfErr(Exception):
            response = _Resp()
        calls = {"n": 0}

        def loader(*_a, **_k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _HfErr("504 Gateway Time-out")
            return TestSampleQueriesRetry._DS(
                [{"q": f"this is usable query number {i}"} for i in range(10)]
            )

        mod = self._patch(loader, monkeypatch)
        out = mod.sample_queries("wildbench", 3, seed=42)
        assert calls["n"] == 2          # failed once, retried, succeeded
        assert len(out) == 3

    def test_non_transient_propagates(self, monkeypatch):
        import pytest
        class _Resp:
            status_code = 404
        class _HfErr(Exception):
            response = _Resp()

        def loader(*_a, **_k):
            raise _HfErr("404 not found")

        mod = self._patch(loader, monkeypatch)
        with pytest.raises(_HfErr):
            mod.sample_queries("wildbench", 3, seed=42)


class TestScoreMarginAggregation:
    """Swap-averaged score margin in aggregate_with_swap: additive L/R position
    bias cancels; ε dead-zone falls back to the holistic winner; missing scores
    degrade to 'unscored' without touching the winner-based `final`."""

    @staticmethod
    def _scores(left, right):
        keys = ["helpfulness", "correctness", "depth", "structure", "intent_fit"]
        d = {}
        for i, k in enumerate(keys):
            d["left_" + k] = left[i]
            d["right_" + k] = right[i]
        return d

    def _call(self, winner, scores):
        from evals.judges.pairwise_judge import JudgeCall
        return JudgeCall(winner=winner, reasoning="r", criterion_scores=scores, usage={})

    def test_swap_cancels_additive_position_bias(self):
        from evals.judges.pairwise_judge import aggregate_with_swap
        # True totals: vanilla=10, mcp=11 (mcp better by 1). Inject +1/criterion
        # bias on whatever sits LEFT. pos1 left=vanilla, pos2 left=mcp.
        pos1 = self._call("left", self._scores((3, 3, 3, 3, 3), (2, 2, 2, 2, 3)))   # left=van+bias=15, right=mcp=11
        pos2 = self._call("left", self._scores((3, 3, 3, 3, 4), (2, 2, 2, 2, 2)))   # left=mcp+bias=16, right=van=10
        v = aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla")
        assert v.mcp_avg == 13.5 and v.vanilla_avg == 12.5
        assert v.margin == 1.0            # recovers the true +1, bias cancelled
        assert v.final_by_score == "mcp"

    def test_epsilon_dead_zone_falls_back_to_holistic(self):
        from evals.judges.pairwise_judge import aggregate_with_swap
        pos1 = self._call("left", self._scores((3, 3, 3, 3, 3), (2, 2, 2, 2, 3)))
        pos2 = self._call("left", self._scores((3, 3, 3, 3, 4), (2, 2, 2, 2, 2)))
        # margin = +1.0; with ε>=1 it's inside the dead-zone → use holistic `final`.
        # pos1 winner=left→vanilla, pos2 winner=left→mcp → contradiction → final=tie.
        v = aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla", epsilon=2.0)
        assert v.margin == 1.0
        assert v.final == "tie" and v.contradicted is True
        assert v.final_by_score == "tie"          # fell back to holistic
        v0 = aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla", epsilon=0.0)
        assert v0.final_by_score == "mcp"         # outside dead-zone → margin decides

    def test_unscored_when_scores_missing(self):
        from evals.judges.pairwise_judge import aggregate_with_swap
        v = aggregate_with_swap(pos1=self._call("left", {}), pos2=self._call("right", {}), pos1_left_is="vanilla")
        assert v.margin is None and v.mcp_avg is None and v.vanilla_avg is None
        assert v.final_by_score == "unscored"
        assert v.final == "vanilla"               # winner-based verdict untouched

    def test_margin_sign_flips_with_pos1_left_is(self):
        from evals.judges.pairwise_judge import aggregate_with_swap
        p1 = self._call("left", self._scores((5, 5, 5, 5, 5), (1, 1, 1, 1, 1)))
        p2 = self._call("left", self._scores((4, 4, 4, 4, 4), (2, 2, 2, 2, 2)))
        m_v = aggregate_with_swap(pos1=p1, pos2=p2, pos1_left_is="vanilla").margin
        m_m = aggregate_with_swap(pos1=p1, pos2=p2, pos1_left_is="mcp").margin
        assert m_v == -m_m and m_v != 0          # which arm is "mcp" only flips the sign


class TestTemplateEscaping:
    """User-supplied query/response text must be HTML-escaped to prevent XSS."""

    def _render(self, query: str, response_text: str) -> str:
        from evals.runners.run_mcp_vs_vanilla import (
            BenchmarkResult,
            QueryRun,
            TrialResult,
            render_html,
        )
        from evals.runners._providers import PRICING
        from evals.judges.pairwise_judge import aggregate_with_swap

        jc_left = _jc("left")
        jc_right = _jc("right")
        verdict = aggregate_with_swap(pos1=jc_left, pos2=jc_right, pos1_left_is="vanilla")

        usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        van = TrialResult(arm="vanilla", response_text=response_text, usage=usage, latency_ms=10)
        mcp = TrialResult(
            arm="mcp",
            response_text=response_text,
            usage=usage,
            latency_ms=10,
            mcp_meta={"agent": "x", "tier": "lite", "skills_loaded": [], "implants_loaded": [], "rules_loaded": []},
        )
        run = QueryRun(idx=1, query=query, stream_idx=0, vanilla=van, mcp=mcp, verdict=verdict)

        result = BenchmarkResult(
            config={
                "provider": "openai",
                "provider_notes": "test provider",
                "model": "m",
                "judge_model": "m",
                "seed": 0,
                "dataset": "d",
                "commit_sha": "sha",
                "max_tokens": 1,
            },
            runs=[run],
            dataset_hash="hash",
            wall_time_s=0.0,
            arm_pricing=PRICING["openai"],
            judge_pricing=PRICING["openai"],
        )
        template_path = REPO_ROOT / "evals" / "templates" / "report.html.j2"
        return render_html(result, template_path)

    def test_script_tag_in_query_is_escaped(self):
        pytest.importorskip("jinja2")
        html = self._render('<script>alert("xss")</script>', "ok")
        assert "<script>alert" not in html
        assert "&lt;script&gt;alert" in html

    def test_script_tag_in_response_is_escaped(self):
        pytest.importorskip("jinja2")
        html = self._render("benign", '<img src=x onerror="alert(1)">')
        assert '<img src=x onerror="alert(1)">' not in html
        assert "&lt;img src=x onerror=" in html

    def test_html_entities_in_query_are_preserved_literally(self):
        pytest.importorskip("jinja2")
        html = self._render("Hello & welcome <user>", "ok")
        assert "Hello &amp; welcome &lt;user&gt;" in html

    def test_judge_verdicts_use_boxing_round_corner_labels(self):
        """Judge verdicts render in boxing terms: Round N + left/right corner,
        not Position N + LEFT/RIGHT. winner shows the corner ('left corner'/
        'right corner'), and the swap seating stays truthful per round."""
        pytest.importorskip("jinja2")
        html = self._render("benign query", "ok")  # pos1 winner=left, pos2 winner=right
        # New vocabulary present
        assert "Round 1" in html and "Round 2" in html
        assert "left corner=vanilla" in html and "right corner=mcp" in html   # Round 1 seating
        assert "left corner=mcp" in html and "right corner=vanilla" in html   # Round 2 seating (swap)
        assert "<code>left corner</code>" in html   # pos1 winner=left → left corner
        assert "<code>right corner</code>" in html  # pos2 winner=right → right corner
        # Old vocabulary gone
        assert "Position 1" not in html and "Position 2" not in html
        assert "LEFT=" not in html and "RIGHT=" not in html


# --------------------------------------------------------------------------- #
# Per-category (swap-averaged) scores — helper, context, and render
# --------------------------------------------------------------------------- #


class TestPerCriterionBreakdown:
    """`per_criterion_breakdown` re-derives each arm's swap-averaged score per
    category. Convention (judge_with_swap): pos1 left=vanilla/right=mcp;
    pos2 left=mcp/right=vanilla."""

    def test_swap_averaged_values_and_order(self):
        from evals.judges.pairwise_judge import per_criterion_breakdown, _CRITERIA

        pos1 = {f"left_{c}": 8 for c in _CRITERIA}   # vanilla in pos1
        pos1.update({f"right_{c}": 6 for c in _CRITERIA})  # mcp in pos1
        pos2 = {f"left_{c}": 7 for c in _CRITERIA}   # mcp in pos2
        pos2.update({f"right_{c}": 9 for c in _CRITERIA})  # vanilla in pos2

        rows = per_criterion_breakdown(pos1, pos2)
        assert [row["criterion"] for row in rows] == list(_CRITERIA)
        for row in rows:
            assert row["vanilla"] == 8.5   # (8 + 9) / 2
            assert row["mcp"] == 6.5       # (6 + 7) / 2
            assert row["margin"] == -2.0

    def test_sums_match_aggregate_with_swap(self):
        """Column sums must equal the SwapVerdict vanilla_avg / mcp_avg — the
        per-category table and the headline Score margin cannot drift."""
        from evals.judges.pairwise_judge import (
            per_criterion_breakdown, aggregate_with_swap, JudgeCall, _CRITERIA,
        )

        zero = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        pos1_scores: dict[str, int] = {}
        pos2_scores: dict[str, int] = {}
        for i, c in enumerate(_CRITERIA):
            pos1_scores[f"left_{c}"] = 5 + i        # vanilla, pos1
            pos1_scores[f"right_{c}"] = 8 - i       # mcp, pos1
            pos2_scores[f"left_{c}"] = 6 + (i % 3)  # mcp, pos2
            pos2_scores[f"right_{c}"] = 4 + i       # vanilla, pos2
        pos1 = JudgeCall(winner="left", reasoning="r", criterion_scores=pos1_scores, usage=dict(zero))
        pos2 = JudgeCall(winner="right", reasoning="r", criterion_scores=pos2_scores, usage=dict(zero))

        v = aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla")
        rows = per_criterion_breakdown(pos1_scores, pos2_scores)
        assert sum(r["mcp"] for r in rows) == v.mcp_avg
        assert sum(r["vanilla"] for r in rows) == v.vanilla_avg
        assert abs(sum(r["margin"] for r in rows) - v.margin) < 1e-9
        # Pin the convention on the first criterion.
        assert rows[0]["vanilla"] == (pos1_scores["left_helpfulness"] + pos2_scores["right_helpfulness"]) / 2.0
        assert rows[0]["mcp"] == (pos1_scores["right_helpfulness"] + pos2_scores["left_helpfulness"]) / 2.0

    def test_missing_or_partial_scores_return_none(self):
        from evals.judges.pairwise_judge import per_criterion_breakdown, _CRITERIA

        full = {f"{side}_{c}": 5 for side in ("left", "right") for c in _CRITERIA}
        assert per_criterion_breakdown({}, full) is None
        assert per_criterion_breakdown(full, None) is None
        assert per_criterion_breakdown(full, {"left_helpfulness": 5}) is None  # partial


class TestPerCategoryScoresInReport:
    """`build_template_context` must surface per-category scores per test, and
    the template must render them as a table — present when scored, absent when
    the verdict is unscored (synthetic empty-tie)."""

    @staticmethod
    def _scores(left_val: int, right_val: int) -> dict[str, int]:
        from evals.judges.pairwise_judge import _CRITERIA

        d = {f"left_{c}": left_val for c in _CRITERIA}
        d.update({f"right_{c}": right_val for c in _CRITERIA})
        return d

    def _build(self, *, scored: bool) -> tuple[BenchmarkResult, dict[str, Any]]:
        from evals.runners._providers import PRICING
        from evals.runners.run_mcp_vs_vanilla import (
            BenchmarkResult, QueryRun, TrialResult, build_template_context,
        )
        from evals.judges.pairwise_judge import aggregate_with_swap, JudgeCall

        usage = {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        van = TrialResult(arm="vanilla", response_text="x", usage=dict(usage), latency_ms=10)
        mcp = TrialResult(arm="mcp", response_text="y", usage=dict(usage), latency_ms=10,
                          mcp_meta={"agent": "u", "tier": "lite", "routing_path": "cache_hit",
                                    "skills_loaded": [], "implants_loaded": [], "rules_loaded": []})
        if scored:
            pos1 = JudgeCall(winner="left", reasoning="r", criterion_scores=self._scores(8, 6), usage=dict(usage))
            pos2 = JudgeCall(winner="right", reasoning="r", criterion_scores=self._scores(7, 9), usage=dict(usage))
        else:
            empty = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
            pos1 = JudgeCall(winner="tie", reasoning="r", criterion_scores={}, usage=dict(empty))
            pos2 = JudgeCall(winner="tie", reasoning="r", criterion_scores={}, usage=dict(empty))
        verdict = aggregate_with_swap(pos1=pos1, pos2=pos2, pos1_left_is="vanilla")
        run = QueryRun(idx=1, query="q", stream_idx=0, vanilla=van, mcp=mcp, verdict=verdict)
        result = BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "gpt-4o", "judge_model": "gpt-4o",
                    "seed": 0, "dataset": "wildbench", "commit_sha": "x", "max_tokens": 8192,
                    "judge_max_tokens": 4096, "concurrency": 1},
            runs=[run], dataset_hash="h", wall_time_s=0.0,
            arm_pricing=PRICING["openai"], judge_pricing=PRICING["openai"],
        )
        return result, build_template_context(result)

    def test_category_scores_present_and_correct_when_scored(self):
        from evals.judges.pairwise_judge import _CRITERIA

        _result, ctx = self._build(scored=True)
        cs = ctx["per_query"][0]["category_scores"]
        assert cs is not None
        assert [row["criterion"] for row in cs["rows"]] == [c.replace("_", "-") for c in _CRITERIA]
        # vanilla_c=(8+9)/2=8.5 ; mcp_c=(6+7)/2=6.5 ; Δ=-2.0 → vanilla better.
        first = cs["rows"][0]
        assert (first["vanilla"], first["mcp"], first["margin_str"], first["winner"]) == ("8.5", "6.5", "-2.0", "vanilla")
        # Totals (5 criteria) tie to the headline margin.
        assert cs["total"]["vanilla"] == "42.5"
        assert cs["total"]["mcp"] == "32.5"
        assert cs["total"]["margin_str"] == ctx["per_query"][0]["margin_str"]
        assert cs["total"]["winner"] == "vanilla"

    def test_category_scores_none_when_unscored(self):
        _result, ctx = self._build(scored=False)
        assert ctx["per_query"][0]["category_scores"] is None

    def test_render_includes_per_category_table(self):
        pytest.importorskip("jinja2")
        from evals.runners.run_mcp_vs_vanilla import render_html

        result, _ctx = self._build(scored=True)
        html = render_html(result, REPO_ROOT / "evals" / "templates" / "report.html.j2")
        assert "Per-category scores" in html
        assert "intent-fit" in html          # criterion label uses hyphen form
        assert "<td>TOTAL</td>" in html

    def test_render_omits_table_when_unscored(self):
        pytest.importorskip("jinja2")
        from evals.runners.run_mcp_vs_vanilla import render_html

        result, _ctx = self._build(scored=False)
        html = render_html(result, REPO_ROOT / "evals" / "templates" / "report.html.j2")
        assert "Per-category scores" not in html


class TestEveryAnswerIsCounted:
    """An unparseable verdict with usage, its successful retry and the second position are three
    answers for one verdict: all three are in the ledger, before any of them is parsed."""

    def test_three_answers_for_one_verdict(self, monkeypatch):
        import asyncio
        import json as _json
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        import evals.runners.run_mcp_vs_vanilla as mod
        from evals.judges.pairwise_judge import _CRITERIA
        from evals.runners._providers import PAIRWISE, Call, Ledger, call_judge_openai, cost_rows, get_pricing

        verdict = _json.dumps({"winner": "left", "reasoning": "r",
                               "criterion_scores": {f"{s}_{c}": 5 for s in ("left", "right") for c in _CRITERIA}})

        def response(content, prompt, completion):
            message = MagicMock(content=content, refusal=None)
            return MagicMock(choices=[MagicMock(message=message, finish_reason="stop")], model="gpt-6.2-sol",
                             usage=FakeOpenAIUsage(prompt_tokens=prompt, completion_tokens=completion))

        client = MagicMock()
        client.chat.completions.create = MagicMock(side_effect=[
            response("{not json", 1000, 50), response(verdict, 1000, 60), response(verdict, 1000, 70)])

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(mod.asyncio, "sleep", no_sleep)
        ledger = Ledger()
        result = asyncio.run(mod.judge_with_swap(
            judge_provider=SimpleNamespace(call_judge=call_judge_openai), judge_sync_client=client, query="q",
            vanilla_text="v", mcp_text="m", judge_model="gpt-6.2-sol", judge_max_tokens=4096,
            call=Call(PAIRWISE, effort="low", strict=True, ledger=ledger)))
        assert result.final in {"vanilla", "mcp", "tie"}
        answers = ledger.answers()
        assert [(a["purpose"], a["usage"]["output_tokens"]) for a in answers] == [
            ("pairwise", 50), ("pairwise", 60), ("pairwise", 70)]
        judge = {r["label"]: r for r in cost_rows(answers, [("judge", "pairwise", None, get_pricing("gpt-6.2-sol"))])}
        assert judge["judge"]["answers"] == 3 and judge["judge"]["output_tokens"] == 180
        # The verdict's own usage holds only the two accepted positions: the report bills the ledger.
        assert result.total_usage["output_tokens"] == 130

    def test_the_report_marks_an_invalid_query_and_an_unknown_cost(self):
        pytest.importorskip("jinja2")
        from evals.runners.run_mcp_vs_vanilla import BenchmarkResult, QueryRun, TrialResult, render_html

        usage = {"input_tokens": 5, "output_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        vanilla = TrialResult(arm="vanilla", response_text="", usage=usage, latency_ms=1, error="InvalidAnswer: refused")
        mcp = TrialResult(arm="mcp", response_text="fine", usage=usage, latency_ms=1,
                          mcp_meta={"agent": "lawyer", "tier": "lite", "routing_path": "llm_picker",
                                    "skills_loaded": [], "implants_loaded": [], "rules_loaded": []})
        run = QueryRun(idx=1, query="q", stream_idx=0, vanilla=vanilla, mcp=mcp, verdict=None,
                       invalid="vanilla arm: InvalidAnswer: refused")
        result = BenchmarkResult(
            config={"provider": "openai", "provider_notes": "", "model": "gpt-6-luna", "judge_model": "gpt-6.2-sol",
                    "seed": 0, "dataset": "d", "max_tokens": 100,
                    "models": {"judge": {"provider": "openai", "model": "gpt-6.2-sol", "channel": "direct",
                                         "source": "built-in", "profile": "openai_judge_low", "effort": "low",
                                         "strict": True, "note": None}}},
            runs=[run], dataset_hash="h", wall_time_s=0.0, arm_pricing=None, judge_pricing=None,
            answers=[_answer("generation", usage, "vanilla"), _answer("generation", None, "mcp")])
        html = render_html(result, REPO_ROOT / "evals" / "templates" / "report.html.j2")
        assert "EXCLUDED" in html and "Invalid: excluded from every count" in html
        assert "vanilla arm: InvalidAnswer: refused" in html and "Insufficient data" in html
        assert "unknown: no price is known for this model" in html and "(1 without usage)" in html
        assert "profile <code>openai_judge_low</code>" in html and "Round 1" not in html
