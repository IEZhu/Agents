"""The eval roles of src/model_roles.py as the evals use them (evals/runners/_providers.py).

The main demonstration: a lead agent records a new compatible judge model, which no source
file names, through the trusted writer; the next run of the same process sends it in both
judge modes, a run already started keeps the old one, an explicit model wins, and the gateway
and Anthropic requests do not change. The OpenAI SDK sends real serialized requests to a stub
transport; no request leaves the process and nothing is paid.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from evals.judges.pairwise_judge import JUDGE_SYSTEM_PROMPT, VERDICT_SCHEMA
from evals.runners import _providers as prov
from src import model_roles as roles

ROOT = Path(__file__).resolve().parents[1]
JUDGE = "openai.direct.eval.judge"
DOCS = "https://developers.openai.com/api/docs/models/"
# A compatible judge ID that no source file names, built at run time so this file does not name it.
NEW_SOL = "gpt-6." + str(40 + 9) + "-sol"
PROJECT = "proj_test_a"
_CRITERIA = ("helpfulness", "correctness", "depth", "structure", "intent_fit")
VERDICT = {"winner": "right", "reasoning": "ok",
           "criterion_scores": {f"{s}_{c}": 6 for s in ("left", "right") for c in _CRITERIA}}


@pytest.fixture(autouse=True)
def no_local_retirements():
    yield
    with roles._local_lock:
        roles._local_retirements.clear()


@pytest.fixture
def state(service_state_dir, monkeypatch):
    """The test's own installation state directory, which standalone_root() finds."""
    monkeypatch.setenv("OPENAI_PROJECT_ID", PROJECT)
    for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "JUDGE_PROVIDER", "JUDGE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert roles.standalone_root() == Path(service_state_dir).resolve()
    return Path(service_state_dir)


def _update_judge(root: Path, model: str = NEW_SOL, scope: str = PROJECT,
                  price: roles.Price = roles.Price(2.0, 10.0)) -> roles.Outcome:
    check = roles.Check(role=JUDGE, scope=scope, model=model, source=DOCS + model, available=True,
                        modes=frozenset({"pairwise", "grader"}), prices={"gpt-6.2-sol": price, model: price})
    return roles.update(root, check, base=roles.load(root))


def _choice(kind: str, explicit: str | None = None, provider: str = "openai", environ=None) -> prov.ModelChoice:
    snapshot = roles.load(roles.standalone_root())
    return prov.resolve_model(prov.get_provider(provider), kind, explicit, snapshot=snapshot, environ=environ)


# --------------------------------------------------------------------------- #
# The OpenAI SDK with a stub transport: real serialized requests, canned answers
# --------------------------------------------------------------------------- #


def _http_module():
    pytest.importorskip("openai")
    import openai._base_client as base

    return getattr(base, "httpx2", None) or getattr(base, "httpx")


def _completion(model: str, content: str, usage=(100, 20)) -> dict:
    return {"id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content, "refusal": None},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}}


class StubOpenAI:
    """Serialized request bodies in, chat completions out: a verdict for a schema request, a PASS
    grade for the grader prompt, an agent for the picker, an answer otherwise. The answer reports a
    dated ID."""

    def __init__(self):
        self.bodies: list[dict] = []

    def handler(self, request):
        http = _http_module()
        body = json.loads(request.content)
        self.bodies.append(body)
        if "response_format" in body:
            content = json.dumps(VERDICT)
        elif "RUBRIC:" in body["messages"][-1]["content"]:
            content = "VERDICT: PASS\nREASON: fine"
        elif "You are a router" in body["messages"][0]["content"]:
            content = "data_analyst"
        else:
            content = "An answer."
        return http.Response(200, json=_completion(body["model"] + "-2026-12-01", content))

    def sync_client(self):
        import openai

        http = _http_module()
        return openai.OpenAI(api_key="test-key", base_url="https://api.openai.com/v1", max_retries=0,
                             http_client=http.Client(transport=http.MockTransport(self.handler)))

    def async_client(self):
        import openai

        http = _http_module()
        return openai.AsyncOpenAI(api_key="test-key", base_url="https://api.openai.com/v1", max_retries=0,
                                  http_client=http.AsyncClient(transport=http.MockTransport(self.handler)))


def _pairwise_body(choice: prov.ModelChoice, stub: StubOpenAI) -> dict:
    prov.call_judge_openai(stub.sync_client(), "q", "L", "R", choice.model, JUDGE_SYSTEM_PROMPT, 4096,
                           VERDICT_SCHEMA, call=choice.call(prov.PAIRWISE))
    return stub.bodies[-1]


def _grader_body(choice: prov.ModelChoice, stub: StubOpenAI) -> dict:
    from evals.scripts import compare_rules as cr

    provider = prov.get_provider("openai")
    case = {"query": "q", "reference": "r", "rubric": "r"}
    verdict = asyncio.run(cr.llm_grade(provider, stub.async_client(), choice.model, case, "an answer",
                                       call=choice.call(prov.GRADER)))
    assert verdict == ("PASS", "fine")
    return stub.bodies[-1]


def _anthropic_judge_request(choice: prov.ModelChoice) -> dict:
    client = MagicMock()
    block = MagicMock(type="tool_use", input=VERDICT)
    block.name = "submit_verdict"
    client.messages.create.return_value = MagicMock(content=[block], stop_reason="tool_use", usage=None)
    prov.call_judge_anthropic(client, "q", "L", "R", choice.model, JUDGE_SYSTEM_PROMPT, 4096, VERDICT_SCHEMA,
                              call=choice.call(prov.PAIRWISE))
    return client.messages.create.call_args.kwargs


# --------------------------------------------------------------------------- #
# The main demonstration
# --------------------------------------------------------------------------- #


def test_a_new_judge_model_reaches_the_next_run_through_models_json_alone(state):
    assert NEW_SOL not in (ROOT / "src/model_roles.py").read_text() + (ROOT / "evals/runners/_providers.py").read_text()
    git_before = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True).stdout
    gateway_env = {"OPENAI_BASE_URL": "http://localhost:8317/v1"}
    started = _choice("judge")  # a run that started before the update
    assert (started.model, started.source, started.effort, started.strict) == ("gpt-6.2-sol", "built-in", "low", True)
    gateway_before = _pairwise_body(_choice("judge", environ=gateway_env), StubOpenAI())
    anthropic_before = _anthropic_judge_request(_choice("judge", provider="anthropic"))

    outcome = _update_judge(state)
    assert outcome.status == "written", outcome.message
    assert json.loads((state / roles.FILE_NAME).read_text())["entries"][JUDGE]["model"] == NEW_SOL

    following = _choice("judge")  # the next run of the same process reads the file afresh
    assert (following.model, following.source, following.profile, following.effort, following.strict) == (
        NEW_SOL, "models.json", "openai_judge_low", "low", True)
    assert following.pricing["basis"].startswith("confirmed: models.json")
    stub = StubOpenAI()
    pairwise = _pairwise_body(following, stub)
    assert (pairwise["model"], pairwise["reasoning_effort"]) == (NEW_SOL, "low")
    assert pairwise["response_format"]["json_schema"]["strict"] is True
    assert pairwise["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
    # A model no price table names: only its record's input and output rates are confirmed.
    assert following.pricing["basis"].endswith("; unknown: cached input and cache writes")
    grader = _grader_body(following, stub)
    # The grader reasons at effort low from its own budget: room for that, not the short 300.
    assert (grader["model"], grader["reasoning_effort"], grader["max_completion_tokens"]) == (NEW_SOL, "low", 4096)
    assert "response_format" not in grader and "temperature" not in grader

    # The run that started before keeps its model; an explicit choice wins over the record.
    assert _pairwise_body(started, StubOpenAI())["model"] == "gpt-6.2-sol"
    explicit = _choice("judge", "gpt-6.2-sol")
    assert (explicit.model, explicit.source, explicit.effort, explicit.strict) == ("gpt-6.2-sol", "explicit", "low", True)
    # A gateway and the Anthropic judge send exactly what they sent before the update.
    assert _pairwise_body(_choice("judge", environ=gateway_env), StubOpenAI()) == gateway_before
    assert gateway_before["model"] == "gpt-6.2-sol" and "strict" not in gateway_before["response_format"]["json_schema"]
    assert _anthropic_judge_request(_choice("judge", provider="anthropic")) == anthropic_before
    # Neighbouring roles keep their built-in models, and Git sees no change.
    assert _choice("responder").model == "gpt-6-luna" and _choice("responder").source == "built-in"
    assert subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True,
                          text=True).stdout == git_before


def test_a_bench_run_sends_the_updated_judge_and_reports_what_ran(state, monkeypatch, tmp_path):
    """SDK, serialized request, answer and report: one bench run over a stub transport."""
    pytest.importorskip("jinja2")
    import dataclasses

    from evals.runners import run_mcp_vs_vanilla as rmv

    assert _update_judge(state).status == "written"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    stub = StubOpenAI()
    fake = dataclasses.replace(prov.get_provider("openai"), make_async_client=stub.async_client,
                               make_sync_client=stub.sync_client)
    monkeypatch.setattr(rmv, "get_provider", lambda name: fake)
    monkeypatch.setattr(rmv, "sample_queries", lambda dataset, n, seed: [(0, "What is 2+2?")])
    monkeypatch.setattr(rmv, "_get_router", lambda: None)

    async def no_route(query, pick_agent=None):
        return "sys", {"agent": "universal_agent", "tier": "lite", "routing_path": "meta_query",
                       "skills_loaded": [], "implants_loaded": [], "rules_loaded": []}

    monkeypatch.setattr(rmv, "build_mcp_system_prompt", no_route)
    out = tmp_path / "report.html"
    args = rmv.parse_args(["--n", "1", "--concurrency", "1", "--out", str(out), "--save-json"])
    assert asyncio.run(rmv.main_async(args)) == 0

    judged = [b for b in stub.bodies if "response_format" in b]
    answered = [b for b in stub.bodies if "response_format" not in b]
    assert [(b["model"], b["reasoning_effort"]) for b in judged] == [(NEW_SOL, "low")] * 2
    assert [(b["model"], b["reasoning_effort"]) for b in answered] == [("gpt-6-luna", "none")] * 2
    data = json.loads(out.with_suffix(".json").read_text())
    judge = data["config"]["models"]["judge"]
    assert (judge["model"], judge["source"], judge["profile"], judge["effort"], judge["channel"]) == (
        NEW_SOL, "models.json", "openai_judge_low", "low", "direct")
    assert data["config"]["models"]["arms"]["model"] == "gpt-6-luna" and data["config"]["rubric_version"]
    assert data["config"]["models"]["arms"]["budgets"] == {"picker": 32}  # gpt-6-luna picks at effort none
    assert {a["model"] for a in data["answers"] if a["purpose"] == "pairwise"} == {NEW_SOL + "-2026-12-01"}
    assert data["coverage"] == {"queries": 1, "valid": 1, "invalid": 0}
    html = out.read_text()
    assert NEW_SOL + "-2026-12-01" in html and "confirmed: models.json" in html
    assert not (state / "spend.jsonl").exists() and sorted(p.name for p in state.iterdir()) == [
        ".models.json.lock", roles.FILE_NAME]  # the run read the file and wrote nothing


def test_an_explicit_astra_responder_picks_with_room_to_reason(state, monkeypatch, tmp_path):
    """SDK, serialized pick, answer and report: gpt-6.3-astra takes no effort below low, whose
    reasoning tokens count against max_completion_tokens, so the pick gets a budget for that."""
    pytest.importorskip("jinja2")
    import dataclasses

    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    stub = StubOpenAI()
    fake = dataclasses.replace(prov.get_provider("openai"), make_async_client=stub.async_client,
                               make_sync_client=stub.sync_client)
    monkeypatch.setattr(rmv, "get_provider", lambda name: fake)
    monkeypatch.setattr(rmv, "sample_queries", lambda dataset, n, seed: [(0, "Summarise this table.")])
    router = SimpleNamespace(get_agent_catalog=lambda: [{"name": "data_analyst", "role": "data"},
                                                        {"name": "universal_agent", "role": "any"}])
    monkeypatch.setattr(rmv, "_get_router", lambda: router)

    async def route_by_picker(query, pick_agent=None):
        agent = await pick_agent(query)
        return "sys", {"agent": agent, "tier": "lite", "routing_path": "llm_picker", "skills_loaded": [],
                       "implants_loaded": [], "rules_loaded": []}

    monkeypatch.setattr(rmv, "build_mcp_system_prompt", route_by_picker)
    out = tmp_path / "report.html"
    args = rmv.parse_args(["--n", "1", "--concurrency", "1", "--model", "gpt-6.3-astra", "--out", str(out),
                           "--save-json"])
    assert asyncio.run(rmv.main_async(args)) == 0

    picks = [b for b in stub.bodies if "You are a router" in b["messages"][0]["content"]]
    assert [(b["model"], b["reasoning_effort"], b["max_completion_tokens"]) for b in picks] == [
        ("gpt-6.3-astra", "low", 4096)]
    data = json.loads(out.with_suffix(".json").read_text())
    assert data["coverage"] == {"queries": 1, "valid": 1, "invalid": 0}
    assert data["runs"][0]["mcp"]["mcp_meta"]["agent"] == "data_analyst"
    assert data["config"]["models"]["arms"]["budgets"] == {"picker": 4096}
    assert "picker budget <code>4096</code> tokens" in out.read_text()


class CuttingStub(StubOpenAI):
    """A reasoning judge whose verdict needs ``need`` tokens of reasoning and output: a verdict
    request with a smaller max_completion_tokens ends at that budget (finish_reason length) before
    any visible text, as the reasoning guide says a reply can. Everything else is answered whole."""

    def __init__(self, need: int):
        super().__init__()
        self.need = need

    def handler(self, request):
        body = json.loads(request.content)
        if "response_format" not in body or body["max_completion_tokens"] >= self.need:
            return super().handler(request)
        self.bodies.append(body)
        cut = _completion(body["model"] + "-2026-12-01", "", usage=(100, body["max_completion_tokens"]))
        cut["choices"][0]["finish_reason"] = "length"
        return _http_module().Response(200, json=cut)


async def _no_sleep(_seconds):
    return None


def _bench_with(stub, monkeypatch, tmp_path, *flags):
    """One bench run over ``stub``: one query, the agent chosen without the router; its JSON report."""
    pytest.importorskip("jinja2")
    import dataclasses

    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    fake = dataclasses.replace(prov.get_provider("openai"), make_async_client=stub.async_client,
                               make_sync_client=stub.sync_client)
    monkeypatch.setattr(rmv, "get_provider", lambda name: fake)
    monkeypatch.setattr(rmv, "sample_queries", lambda dataset, n, seed: [(0, "Compare two long essays.")])
    monkeypatch.setattr(rmv, "_get_router", lambda: None)
    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)

    async def no_route(query, pick_agent=None):
        return "sys", {"agent": "universal_agent", "tier": "lite", "routing_path": "meta_query",
                       "skills_loaded": [], "implants_loaded": [], "rules_loaded": []}

    monkeypatch.setattr(rmv, "build_mcp_system_prompt", no_route)
    out = tmp_path / "report.html"
    args = rmv.parse_args(["--n", "1", "--concurrency", "1", "--out", str(out), "--save-json", *flags])
    assert asyncio.run(rmv.main_async(args)) == 0
    return json.loads(out.with_suffix(".json").read_text())


def test_a_reasoning_judge_gets_room_and_one_larger_retry_after_a_cut_verdict(state, monkeypatch, tmp_path):
    """SDK, serialized request, cut reply and report: the judge role's gpt-6.2-sol at effort low gets
    16,000 tokens, not the 4,096 of a judge that cannot reason, and a verdict that budget cuts is
    retried with twice the budget instead of the same one. The report records both budgets."""
    stub = CuttingStub(need=20_000)
    data = _bench_with(stub, monkeypatch, tmp_path)
    judged = [(b["model"], b["reasoning_effort"], b["max_completion_tokens"])
              for b in stub.bodies if "response_format" in b]
    assert judged == [("gpt-6.2-sol", "low", 16_000), ("gpt-6.2-sol", "low", 32_000)] * 2  # each position
    assert (data["config"]["judge_max_tokens"], data["config"]["judge_retry_max_tokens"]) == (16_000, 32_000)
    assert data["coverage"] == {"queries": 1, "valid": 1, "invalid": 0}
    assert [a["finish"] for a in data["answers"] if a["purpose"] == "pairwise"] == ["length", "stop"] * 2
    # An explicit --judge-max-tokens stays the run's budget; only the retry after a cut is raised.
    explicit = CuttingStub(need=10_000)
    data = _bench_with(explicit, monkeypatch, tmp_path, "--judge-max-tokens", "6000")
    assert [b["max_completion_tokens"] for b in explicit.bodies if "response_format" in b] == [6000, 12_000] * 2
    assert (data["config"]["judge_max_tokens"], data["config"]["judge_retry_max_tokens"]) == (6000, 12_000)


def test_the_budget_is_raised_once_and_a_verdict_cut_again_stays_invalid(state, monkeypatch):
    from evals.judges.pairwise_judge import JudgeTruncated
    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)
    stub, choice = CuttingStub(need=40_000), _choice("judge")
    call = choice.call(prov.PAIRWISE)
    with pytest.raises(JudgeTruncated, match="finish_reason=length"):
        asyncio.run(rmv.judge_with_swap(judge_provider=prov.get_provider("openai"),
                                        judge_sync_client=stub.sync_client(), query="q", vanilla_text="v",
                                        mcp_text="m", judge_model=choice.model, judge_max_tokens=call.budget,
                                        call=call))
    # One raised retry: a verdict the raised budget cuts too is never sent again with that budget.
    assert [b["max_completion_tokens"] for b in stub.bodies] == [16_000, 32_000]


def _cut_anthropic(need: int, reached: dict | None):
    """An Anthropic judge whose verdict needs ``need`` tokens: a smaller max_tokens ends the reply there
    (stop_reason max_tokens) with ``reached``, the tool_use input it got to, or with no tool_use."""
    budgets: list[int] = []

    def create(**request):
        budgets.append(request["max_tokens"])
        whole = request["max_tokens"] >= need
        given = VERDICT if whole else reached
        blocks = [] if given is None else [SimpleNamespace(type="tool_use", name="submit_verdict", input=given)]
        return SimpleNamespace(content=blocks, stop_reason="tool_use" if whole else "max_tokens", usage=None,
                               model=request["model"])

    return SimpleNamespace(messages=SimpleNamespace(create=create)), budgets


def _cut_compatible(need: int, reached: str, budget_key: str = "max_tokens"):
    """A Chat Completions judge (local, OpenRouter, or OpenAI with ``max_completion_tokens``) whose
    verdict needs ``need`` tokens: a smaller budget ends the reply there (finish_reason length) with
    ``reached``, the text it got to."""
    budgets: list[int] = []

    def create(**request):
        budgets.append(request[budget_key])
        whole = request[budget_key] >= need
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(VERDICT) if whole else reached),
                                 finish_reason="stop" if whole else "length")
        return SimpleNamespace(choices=[choice], usage=None, model=request["model"])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), budgets


@pytest.mark.parametrize("provider, client", [
    ("anthropic", lambda: _cut_anthropic(6000, None)),
    ("anthropic", lambda: _cut_anthropic(6000, {"winner": "right"})),
    ("local", lambda: _cut_compatible(6000, "")),
    ("local", lambda: _cut_compatible(6000, '{"winner": "right", "reasoning": "the left')),
    ("openrouter", lambda: _cut_compatible(6000, "")),
    ("openrouter", lambda: _cut_compatible(6000, '{"winner": "right", "reasoning": "the left')),
], ids=["anthropic-no-tool-use", "anthropic-cut-tool-use", "local-empty", "local-cut-json", "openrouter-empty",
        "openrouter-cut-json"])
def test_every_judge_provider_retries_a_verdict_its_budget_cut_with_twice_the_budget(provider, client, monkeypatch):
    """A reply the budget cut is JudgeTruncated on every judge provider, as on the OpenAI API, so the
    runner's one raised retry reaches it instead of three attempts at the budget that cut it."""
    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)
    sync_client, budgets = client()
    verdict = asyncio.run(rmv.judge_with_swap(judge_provider=prov.get_provider(provider),
                                              judge_sync_client=sync_client, query="q", vanilla_text="v",
                                              mcp_text="m", judge_model="m", judge_max_tokens=4096,
                                              call=prov.Call(prov.PAIRWISE)))
    assert budgets == [4096, 8192] * 2  # each position: cut once, then whole at twice the budget
    assert verdict.pos1.winner == verdict.pos2.winner == "right"


def _scripted_judge(*replies: tuple[str, str]):
    """A local judge client that answers each request with the next (content, finish_reason) of
    ``replies``: "malformed" stands for a verdict object with a normal stop that fails validation, "cut"
    for an empty reply its budget ended, "whole" for a complete verdict. It records each budget."""
    texts = {"malformed": '{"winner": "maybe"}', "cut": "", "whole": json.dumps(VERDICT)}
    script, budgets = list(replies), []

    def create(**request):
        budgets.append(request["max_tokens"])
        kind = script.pop(0)
        choice = SimpleNamespace(message=SimpleNamespace(content=texts[kind]),
                                 finish_reason="length" if kind == "cut" else "stop")
        return SimpleNamespace(choices=[choice], usage=None, model=request["model"])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), budgets


def _swap(client, monkeypatch):
    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)
    return asyncio.run(rmv.judge_with_swap(judge_provider=prov.get_provider("local"), judge_sync_client=client,
                                           query="q", vanilla_text="v", mcp_text="m", judge_model="m",
                                           judge_max_tokens=4096, call=prov.Call(prov.PAIRWISE)))


def test_a_cut_on_the_last_ordinary_attempt_still_gets_the_raised_one(monkeypatch):
    """Two malformed verdicts and then a cut: the ordinary attempts used the run's budget, and the cut
    ends them with its one attempt at twice the budget, a fourth request, instead of an invalid query."""
    client, budgets = _scripted_judge("malformed", "malformed", "cut", "whole", "whole")
    verdict = _swap(client, monkeypatch)
    assert budgets == [4096, 4096, 4096, 8192, 4096] and verdict.pos1.winner == "right"


def test_a_malformed_verdict_at_the_raised_budget_is_final(monkeypatch):
    """After a cut, the one attempt at twice the budget is final: a malformed reply there leaves the query
    invalid and never sends a second request at the raised budget; a cut there is final too."""
    from evals.judges.pairwise_judge import JudgeTruncated, JudgeValidationError

    client, budgets = _scripted_judge("cut", "malformed", "whole", "whole")
    with pytest.raises(JudgeValidationError, match="invalid winner"):
        _swap(client, monkeypatch)
    assert budgets == [4096, 8192]
    client, budgets = _scripted_judge("cut", "cut", "whole")
    with pytest.raises(JudgeTruncated):
        _swap(client, monkeypatch)
    assert budgets == [4096, 8192]


def test_the_anthropic_judge_s_raised_retry_reaches_the_api(monkeypatch):
    """The real Anthropic SDK refuses, before sending, a request that does not stream and whose
    max_tokens it expects to outlast its 10-minute default (about 21,333 tokens). The judge's raised
    retry after a cut 16,000-token verdict asks for 32,000, so it names its own timeout and is sent;
    the first attempt keeps the SDK's default timeout."""
    anthropic = pytest.importorskip("anthropic")
    from evals.runners import run_mcp_vs_vanilla as rmv
    import anthropic._base_client as base

    http = getattr(base, "httpx2", None) or getattr(base, "httpx")
    budgets: list[int] = []

    def handler(request):
        body = json.loads(request.content)
        budgets.append(body["max_tokens"])
        whole = body["max_tokens"] >= 20_000
        content = [{"type": "tool_use", "id": "toolu_1", "name": "submit_verdict", "input": VERDICT}] if whole else []
        return http.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                                        "content": content, "stop_reason": "tool_use" if whole else "max_tokens",
                                        "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 20}})

    client = anthropic.Anthropic(api_key="test-key", max_retries=0,
                                 http_client=http.Client(transport=http.MockTransport(handler)))
    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)
    verdict = asyncio.run(rmv.judge_with_swap(judge_provider=prov.get_provider("anthropic"), judge_sync_client=client,
                                              query="q", vanilla_text="v", mcp_text="m",
                                              judge_model="claude-sonnet-4-6", judge_max_tokens=16_000,
                                              call=prov.Call(prov.PAIRWISE)))
    assert budgets == [16_000, 32_000] * 2 and verdict.pos1.winner == verdict.pos2.winner == "right"
    # Up to the SDK's bound a request keeps the SDK's own default; above it, the time the SDK reckons.
    assert prov.anthropic_timeout(16_000) == anthropic.Timeout(600.0, connect=5.0)
    assert prov.anthropic_timeout(32_000) == anthropic.Timeout(900.0, connect=5.0)


@pytest.mark.parametrize("provider, budget_key", [("openai", "max_completion_tokens"), ("local", "max_tokens"),
                                                  ("openrouter", "max_tokens")])
def test_a_verdict_object_its_budget_cut_is_retried_with_twice_the_budget(provider, budget_key, monkeypatch):
    """A reply the budget cut can still parse as an object without every field ({"winner": "right"}):
    it is JudgeTruncated, retried once with twice the budget, never three times with the budget that
    cut it. A whole verdict that ends at its budget is kept, and a malformed reply with a normal stop
    stays an ordinary validation error."""
    from evals.judges.pairwise_judge import JudgeTruncated, JudgeValidationError
    from evals.runners import run_mcp_vs_vanilla as rmv

    monkeypatch.setattr(rmv.asyncio, "sleep", _no_sleep)
    judge = prov.get_provider(provider)
    sync_client, budgets = _cut_compatible(6000, '{"winner": "right"}', budget_key)
    verdict = asyncio.run(rmv.judge_with_swap(judge_provider=judge, judge_sync_client=sync_client, query="q",
                                              vanilla_text="v", mcp_text="m", judge_model="m",
                                              judge_max_tokens=4096, call=prov.Call(prov.PAIRWISE)))
    assert budgets == [4096, 8192] * 2  # each position: cut once, then whole at twice the budget
    assert verdict.pos1.winner == verdict.pos2.winner == "right"

    def reply(content: str, finish: str):
        choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish)
        response = SimpleNamespace(choices=[choice], usage=None, model="m")
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: response)))

    def judged(client):
        return judge.call_judge(client, "q", "L", "R", "m", JUDGE_SYSTEM_PROMPT, 4096, VERDICT_SCHEMA,
                                call=prov.Call(prov.PAIRWISE))[0]
    assert judged(reply(json.dumps(VERDICT), "length")) == VERDICT
    with pytest.raises(JudgeTruncated, match="ended at its budget"):
        judged(reply('{"winner": "right"}', "length"))
    # With a normal stop the same object goes on as it is: run_judge's validation raises an ordinary
    # JudgeValidationError for it, which the runner retries with the same budget.
    assert judged(reply('{"winner": "right"}', "stop")) == {"winner": "right"}
    with pytest.raises(JudgeValidationError):
        rmv.run_judge(provider=judge, sync_client=reply('{"winner": "right"}', "stop"), query="q", left="L",
                      right="R", model="m", call=prov.Call(prov.PAIRWISE))


@pytest.mark.parametrize("effort, thinks, budget", [
    (None, False, 4096), ("none", False, 4096), ("minimal", False, 4096),
    ("low", False, 16_000), ("medium", False, 16_000), (None, True, 16_000)])
def test_the_pairwise_judge_s_budget_follows_its_call(effort, thinks, budget):
    """A judge that cannot reason keeps 4,096 tokens; from effort low on, or on a Claude model that
    thinks by default, it gets the larger budget. Pickers and graders keep their own rule."""
    assert prov.Call(prov.PAIRWISE, effort=effort, thinks=thinks).budget == budget
    assert prov.Call(prov.GRADER, effort="low").budget == 4096 and prov.Call(prov.PICKER).budget == 32
    with pytest.raises(ValueError, match="--max-tokens"):
        prov.Call(prov.GENERATION).budget


@pytest.mark.parametrize("model, budget", [("claude-sonnet-5-5", 16_000), ("claude-opus-5-5", 16_000),
                                           ("claude-sonnet-4-6", 32), ("claude-opus-4-8", 32)])
def test_a_claude_responder_that_thinks_by_default_picks_with_room_to_think(model, budget):
    """Claude 5 and later think when the request sends no thinking field, and thinking counts
    toward max_tokens; Opus 4.8 and Sonnet 4.6 do not think by default and keep the 32 tokens."""
    from evals.runners.run_mcp_vs_vanilla import AgentPicker

    choice = prov.resolve_model(prov.get_provider("anthropic"), "responder", model, snapshot=roles.load(None),
                                environ={})
    reply = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="which agent?"),
                                     SimpleNamespace(type="text", text="data_analyst")],
                            stop_reason="end_turn", usage=None, model=model)
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=reply)
    picker = AgentPicker(prov.get_provider("anthropic"), client, choice.model, [{"name": "data_analyst"}],
                         call=choice.call(prov.PICKER))
    assert asyncio.run(picker.pick("q")) == "data_analyst"
    request = client.messages.create.call_args.kwargs
    assert request["max_tokens"] == budget and "thinking" not in request
    assert choice.facts()["thinks"] is (budget == 16_000)


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_the_tool_less_ab_grader_takes_a_model_that_rejects_forced_tool_use(model):
    """Forced tool use binds the pairwise judge only: the A/B grader sends no tool_choice."""
    from evals.scripts import compare_rules as cr

    anthropic = prov.get_provider("anthropic")
    with pytest.raises(prov.ModelChoiceError, match="forced tool use"):
        prov.resolve_model(anthropic, "judge", model, snapshot=roles.load(None), environ={}, purposes=(prov.PAIRWISE,))
    grader = prov.resolve_model(anthropic, "judge", model, snapshot=roles.load(None), environ={},
                                purposes=(prov.GRADER,))
    assert (grader.model, grader.source, grader.thinks, grader.facts()["budgets"]) == (
        model, "explicit", True, {"grader": 16_000})
    with pytest.raises(ValueError, match="not pairwise"):
        grader.call(prov.PAIRWISE)  # chosen to grade, never to give a forced-tool verdict
    reply = SimpleNamespace(content=[SimpleNamespace(type="text", text="VERDICT: FAIL\nREASON: invented")],
                            stop_reason="end_turn", usage=None, model=model)
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=reply)
    case = {"query": "q", "reference": "r", "rubric": "r"}
    assert asyncio.run(cr.llm_grade(anthropic, client, model, case, "an answer",
                                    call=grader.call(prov.GRADER))) == ("FAIL", "invented")
    request = client.messages.create.call_args.kwargs
    assert request["max_tokens"] == 16_000 and not {"tools", "tool_choice", "thinking", "temperature"} & set(request)


def test_a_gateway_run_without_a_model_sends_the_built_ins_at_their_lowest_effort():
    """docs/model-roles.md: through a gateway, no record applies and the built-in models run."""
    gateway = {"OPENAI_BASE_URL": "https://gateway.example/v1"}
    responder, judge = _choice_plain("responder", environ=gateway), _choice_plain("judge", environ=gateway)
    assert (responder.model, responder.effort, responder.source, responder.channel) == (
        "gpt-6-luna", "none", "built-in", "gateway")
    assert (judge.model, judge.effort, judge.source, judge.strict) == ("gpt-6.2-sol", "low", "built-in", False)
    assert judge.facts()["budgets"] == {"grader": 4096}


# --------------------------------------------------------------------------- #
# Scopes, channels, retirements and damage
# --------------------------------------------------------------------------- #


def test_projects_a_and_b_and_a_gateway_with_the_same_id_never_share_a_confirmation(state, monkeypatch):
    assert _update_judge(state).status == "written"
    assert _choice("judge").model == NEW_SOL
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj_test_b")
    other = _choice("judge")
    assert (other.model, other.source) == ("gpt-6.2-sol", "built-in")
    assert "stays a candidate" in other.note
    assert not other.pricing["basis"].startswith("confirmed")
    monkeypatch.delenv("OPENAI_PROJECT_ID")
    assert _choice("judge").model == "gpt-6.2-sol"  # no scope: built-in values
    monkeypatch.setenv("OPENAI_PROJECT_ID", PROJECT)
    gateway = _choice("judge", NEW_SOL, environ={"OPENAI_BASE_URL": "http://localhost:8317/v1"})
    assert (gateway.channel, gateway.strict, gateway.profile) == ("gateway", False, None)
    assert "confirmed" not in gateway.pricing["basis"] if gateway.pricing else True
    assert "models.json does not apply" in gateway.note


def test_a_retired_explicit_model_stops_the_run_on_the_direct_api_only(state):
    from datetime import datetime, timezone

    retires = datetime(2027, 1, 14, tzinfo=timezone.utc)
    roles.retire(state, "openai", "direct", "gpt-4o", retires_at=retires, source=DOCS + "gpt-4o",
                 base=roles.load(state))
    assert _choice("judge", "gpt-4o").model == "gpt-4o"  # before its date it still runs
    with roles._local_lock:
        roles._local_retirements.clear()
    snapshot = roles.load(state)
    with pytest.raises(roles.RoleError, match="gpt-4o was retired"):
        roles.choose(JUDGE, scope=PROJECT, snapshot=snapshot, explicit="gpt-4o", now=retires)
    # A gateway with the same name keeps its own dates: the direct API's retirement never applies.
    gateway = prov.resolve_model(prov.get_provider("openai"), "judge", "gpt-4o", snapshot=snapshot,
                                 environ={"OPENAI_BASE_URL": "https://gateway.example/v1"})
    assert gateway.model == "gpt-4o" and gateway.channel == "gateway"


def test_a_damaged_file_stops_the_automatic_choice_but_not_an_explicit_one(state):
    """The error names the flag of the stopped kind, which every eval script takes."""
    (state / roles.FILE_NAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(roles.RoleError, match="damaged.*an explicit --judge-model still works$"):
        _choice("judge")
    with pytest.raises(roles.RoleError, match="damaged.*an explicit --model still works$"):
        _choice("responder")
    explicit = _choice("judge", "gpt-6.2-sol")
    assert explicit.model == "gpt-6.2-sol" and "retirements unchecked" in explicit.note


def test_openai_regional_hosts_are_the_direct_api_under_a_scope_of_their_own(state):
    """OpenAI's regional data residency hosts are first-party: a run there gets the strict judge schema
    and the direct API's retirements. Its scope is the project's and the region's, since the region
    bills a 10% uplift for newer models: a record verified at the project's standard prices stays a
    candidate there, while one verified for the regional scope applies at the rates it states, and the
    price basis says that a rate from the code's table lacks the uplift. A look-alike or plain-http
    host stays a gateway."""
    for host in ("eu", "us", "jp", "gb"):
        assert prov.provider_channel("openai", {"OPENAI_BASE_URL": f"https://{host}.api.openai.com/v1"}) == "direct"
    for gateway in ("https://eu.api.openai.com.example.net/v1", "http://eu.api.openai.com/v1",
                    "https://xx.api.openai.com/v1", "https://eu.api.anthropic.com"):
        assert prov.provider_channel("openai", {"OPENAI_BASE_URL": gateway}) == "gateway", gateway
    standard, eu = {"OPENAI_PROJECT_ID": PROJECT}, PROJECT + ":eu"
    regional = {"OPENAI_BASE_URL": "https://eu.api.openai.com/v1", **standard}
    assert (prov.eval_scope("openai", standard), prov.eval_scope("openai", regional)) == (PROJECT, eu)
    assert _update_judge(state).status == "written"  # verified at the project's standard prices
    assert _choice("judge", environ=standard).model == NEW_SOL
    judge = _choice("judge", environ=regional)
    assert (judge.model, judge.source, judge.channel, judge.strict, judge.scope) == (
        "gpt-6.2-sol", "built-in", "direct", True, eu)
    assert "stays a candidate" in judge.note and "10% uplift" in judge.pricing["basis"]
    (state / roles.FILE_NAME).unlink()
    region_rates = roles.Price(2.2, 11.0, cache_read=0.22, cache_creation=2.75)
    assert _update_judge(state, scope=eu, price=region_rates).status == "written"
    judge = _choice("judge", environ=regional)
    assert (judge.model, judge.source, judge.pricing["input"]) == (NEW_SOL, "models.json", 2.2)
    assert judge.pricing["basis"].startswith("confirmed: models.json") and "uplift" not in judge.pricing["basis"]
    assert _choice("judge", environ=standard).model == "gpt-6.2-sol"  # the standard host keeps its own scope
    (state / roles.FILE_NAME).unlink()
    assert _update_judge(state, model="gpt-6.2-sol", scope=eu).status == "written"  # no cache rate stated
    basis = _choice("judge", environ=regional).pricing["basis"]
    assert "estimated: the code's price table" in basis and "10% uplift" in basis, basis
    roles.retire(state, "openai", "direct", "gpt-4o", retires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                 source=DOCS + "gpt-4o", base=roles.load(state))
    with pytest.raises(roles.RoleError, match="gpt-4o was retired"):
        _choice("judge", "gpt-4o", environ=regional)


def test_channels_and_scopes_name_no_secret_or_address():
    assert prov.provider_channel("openai", {}) == "direct"
    assert prov.provider_channel("openai", {"OPENAI_BASE_URL": "https://api.openai.com/v1"}) == "direct"
    assert prov.provider_channel("openai", {"OPENAI_BASE_URL": "http://api.openai.com/v1"}) == "gateway"
    assert prov.provider_channel("openai", {"OPENAI_BASE_URL": "http://localhost:8317/v1"}) == "gateway"
    assert prov.provider_channel("anthropic", {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}) == "direct"
    assert prov.provider_channel("local", {}) == "local"
    assert prov.eval_scope("openai", {"OPENAI_PROJECT_ID": "proj_abc123"}) == "proj_abc123"
    assert prov.eval_scope("openai", {"OPENAI_PROJECT_ID": "sk-proj-secret"}) is None
    assert prov.eval_scope("openai", {"OPENAI_PROJECT_ID": "a b"}) is None
    assert prov.eval_scope("anthropic", {"OPENAI_PROJECT_ID": "proj_abc123"}) is None
    eu = {"OPENAI_BASE_URL": "https://eu.api.openai.com/v1"}
    assert prov.eval_scope("openai", eu) is None  # a region without a project has no scope either
    assert prov.eval_scope("openai", {**eu, "OPENAI_PROJECT_ID": "p" * 61}) == "p" * 61 + ":eu"
    assert prov.eval_scope("openai", {**eu, "OPENAI_PROJECT_ID": "p" * 62}) is None  # too long with its region
    facts = prov.resolve_model(prov.get_provider("openai"), "judge", None, snapshot=roles.load(None),
                               environ={"OPENAI_BASE_URL": "https://user:token@gateway.example/v1?key=x"}).facts()
    assert "token" not in json.dumps(facts) and "gateway.example" not in json.dumps(facts)
    assert prov.request_settings("openai") is not None
    assert prov._safe_url("https://user:token@gateway.example/v1/?key=x") == "https://gateway.example/v1"


# --------------------------------------------------------------------------- #
# Explicit choices, other providers and the Anthropic contract
# --------------------------------------------------------------------------- #


def test_judge_model_env_belongs_to_judge_provider(monkeypatch):
    monkeypatch.setenv("JUDGE_PROVIDER", "anthropic")
    monkeypatch.setenv("JUDGE_MODEL", "claude-opus-4-8")
    assert prov.judge_model_env("anthropic") == "claude-opus-4-8"
    assert prov.judge_model_env("openai") is None  # a --judge-provider openai run never takes it
    assert prov.judge_model_env("local") is None and prov.judge_model_env("openrouter") is None
    monkeypatch.delenv("JUDGE_PROVIDER")
    assert prov.judge_model_env("openai") == "claude-opus-4-8"


def test_local_and_openrouter_keep_their_own_models_and_ids(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3:8b")
    monkeypatch.setenv("OPENROUTER_MODEL", "google/gemma-4-31b-it")
    for provider, explicit, model in (("local", None, "qwen3:8b"), ("local", "gemma3:27b", "gemma3:27b"),
                                      ("openrouter", None, "google/gemma-4-31b-it"),
                                      ("openrouter", "qwen/qwen3.8-27b", "qwen/qwen3.8-27b")):
        choice = prov.resolve_model(prov.get_provider(provider), "judge", explicit, snapshot=roles.load(None))
        assert (choice.model, choice.channel, choice.role, choice.effort) == (model, provider, None, None)
    assert prov.resolve_model(prov.get_provider("local"), "responder", None,
                              snapshot=roles.load(None)).pricing == prov.LOCAL_PRICING


def test_the_local_client_never_reaches_another_gateway(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-cloud-key")
    monkeypatch.setenv("LOCAL_LLM_BASE_URL", "http://127.0.0.1:11435/v1")
    monkeypatch.delenv("LOCAL_LLM_API_KEY", raising=False)
    client = prov.get_provider("local").make_sync_client()
    assert str(client.base_url).rstrip("/") == "http://127.0.0.1:11435/v1" and client.api_key == "local"


@pytest.mark.parametrize("version, sends", [("1.99.0", True), ("2.21.0", False)])
def test_anthropic_temperature_follows_the_sdk_api_version_and_the_model(monkeypatch, version, sends):
    anthropic = pytest.importorskip("anthropic")
    monkeypatch.setattr(anthropic, "__version__", version)
    assert (prov.anthropic_temperature("claude-sonnet-4-6") == 0.0) is sends
    for model in ("claude-opus-4-8", "claude-sonnet-5-5", "claude-mythos-preview"):
        assert prov.anthropic_temperature(model) is None
    kwargs = _anthropic_judge_request(prov.resolve_model(prov.get_provider("anthropic"), "judge", None,
                                                         snapshot=roles.load(None), environ={}))
    assert kwargs["tool_choice"] == {"type": "tool", "name": "submit_verdict"}
    assert ("temperature" in kwargs) is sends and "top_p" not in kwargs and "top_k" not in kwargs


def test_the_anthropic_judge_refuses_models_that_reject_forced_tool_use():
    for model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"):
        with pytest.raises(prov.ModelChoiceError, match="forced tool use"):
            prov.resolve_model(prov.get_provider("anthropic"), "judge", model, snapshot=roles.load(None), environ={})
    choice = prov.resolve_model(prov.get_provider("anthropic"), "judge", None, snapshot=roles.load(None), environ={})
    assert (choice.model, choice.source) == ("claude-sonnet-4-6", "built-in")
    # The responder takes no tool, so Sonnet 5.5 may answer there.
    assert prov.resolve_model(prov.get_provider("anthropic"), "responder", "claude-sonnet-5-5",
                              snapshot=roles.load(None), environ={}).model == "claude-sonnet-5-5"


def test_gpt_6_3_astra_only_on_an_explicit_choice_and_never_at_none():
    for kind in ("responder", "judge"):
        assert _choice_plain(kind).model != "gpt-6.3-astra"
        astra = _choice_plain(kind, "gpt-6.3-astra")
        assert (astra.source, astra.effort) == ("explicit", "low")


def _choice_plain(kind, explicit=None, environ=None):
    return prov.resolve_model(prov.get_provider("openai"), kind, explicit, snapshot=roles.load(None),
                              environ=environ or {})


# --------------------------------------------------------------------------- #
# The shell preflight asks the runner for its real choice
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("argv, env, expected", [
    ([], {}, ["openai", "gpt-6-luna", "openai", "gpt-6.2-sol"]),
    (["--judge-provider", "anthropic"], {"JUDGE_PROVIDER": "openai", "JUDGE_MODEL": "gpt-5.5"},
     ["openai", "gpt-6-luna", "anthropic", "claude-sonnet-4-6"]),
    (["--judge-provider=anthropic", "--judge-model=claude-opus-4-8"], {"JUDGE_MODEL": "gpt-5.5"},
     ["openai", "gpt-6-luna", "anthropic", "claude-opus-4-8"]),
    (["--judge_model", "gpt-5.5", "--model=gpt-6.3-astra"], {"JUDGE_PROVIDER": "anthropic"},
     ["openai", "gpt-6.3-astra", "anthropic", "gpt-5.5"]),
    ([], {"JUDGE_PROVIDER": "anthropic", "JUDGE_MODEL": "claude-opus-4-8"},
     ["openai", "gpt-6-luna", "anthropic", "claude-opus-4-8"]),
    (["--provider", "local"], {"JUDGE_PROVIDER": "anthropic", "JUDGE_MODEL": "claude-opus-4-8",
                               "LOCAL_LLM_MODEL": "qwen3:8b"}, ["local", "qwen3:8b", "local", "qwen3:8b"]),
])
def test_preflight_choice_is_the_runner_s_choice(monkeypatch, argv, env, expected):
    from evals.runners import run_mcp_vs_vanilla as rmv

    for name in ("JUDGE_PROVIDER", "JUDGE_MODEL", "OPENAI_BASE_URL", "LOCAL_LLM_JUDGE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert rmv.preflight_choice(argv) == expected


def test_preflight_choice_prints_nothing_for_help(capsys):
    from evals.runners import run_mcp_vs_vanilla as rmv

    with pytest.raises(SystemExit):
        rmv.preflight_choice(["--help"])
    assert capsys.readouterr().out == ""


def test_hosted_ablation_keeps_its_required_model(tmp_path, monkeypatch, state):
    """hosted.py needs --model and never takes one from models.json."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("ablation_hosted_roles", ROOT / "evals/ablation/hosted.py")
    hosted = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hosted)
    assert _update_judge(state).status == "written"
    with pytest.raises(SystemExit):
        hosted.main(["probe"])
    seen = {}

    def fake_chat(model, max_tokens, *, sample, reasoning):
        seen["model"] = model

        async def chat(messages, seed_key):
            return "ready"
        return chat, {"model": model}

    monkeypatch.setattr(hosted, "openrouter_chat", fake_chat)
    assert hosted.main(["probe", "--model", "qwen/qwen3.8-27b"]) == 0
    assert seen["model"] == "qwen/qwen3.8-27b"
    assert "model_roles" not in (ROOT / "evals/ablation/hosted.py").read_text()


def test_the_runner_resolves_models_without_the_sdk(monkeypatch):
    """The shell preflight asks before it checks the SDK modules, so resolving imports none."""
    code = ("import sys; sys.modules['openai'] = None; sys.modules['anthropic'] = None; "
            "from evals.runners import run_mcp_vs_vanilla as r; print(' '.join(r.preflight_choice([])))")
    for name in ("JUDGE_PROVIDER", "JUDGE_MODEL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert out.split() == ["openai", "gpt-6-luna", "openai", "gpt-6.2-sol"]
