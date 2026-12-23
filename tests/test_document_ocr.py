"""The document OCR server: its model role, the request it sends, and how it reads replies.

No network and no poppler: the Anthropic client and pdf2image are stubs, and every reply is
canned. OCR → pages → result runs end to end on those stubs.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")
PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from src import model_roles as roles  # noqa: E402

SERVER = Path(__file__).resolve().parents[1] / "src" / "mcp_servers" / "document_ocr" / "server.py"


def _load(monkeypatch, order=None, dotenv_values=None):
    """A fresh copy of the server module, as its MCP entry starts it, without reading any .env;
    ``dotenv_values`` stands in for the lines a .env would set when the server loads it."""
    import dotenv

    def no_dotenv(*args, **kwargs):
        if order is not None:
            order.append("load_dotenv")
        for name, value in (dotenv_values or {}).items():
            monkeypatch.setenv(name, value)
        return bool(dotenv_values)

    real_root = roles.standalone_root

    def root(*args, **kwargs):
        if order is not None:
            order.append("standalone_root")
        return real_root(*args, **kwargs)

    monkeypatch.setattr(dotenv, "load_dotenv", no_dotenv)
    monkeypatch.setattr(roles, "standalone_root", root)
    spec = importlib.util.spec_from_file_location("document_ocr_server_under_test", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _message(*blocks, stop_reason="end_turn"):
    content = [SimpleNamespace(type=kind, text=text) if kind == "text" else SimpleNamespace(type=kind, thinking=text)
               for kind, text in blocks]
    return SimpleNamespace(content=content, stop_reason=stop_reason, model="claude-sonnet-5-5")


class FakeAnthropic:
    """Stands in for anthropic.AsyncAnthropic: records each request, returns the next reply."""

    replies: list = []
    requests: list = []

    def __init__(self, api_key=None, **_):
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        FakeAnthropic.requests.append(kwargs)
        return FakeAnthropic.replies.pop(0)


@pytest.fixture
def fake_anthropic(monkeypatch, service_state_dir):
    anthropic = pytest.importorskip("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    for name in ("ANTHROPIC_BASE_URL", "AGENTS_OCR_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeAnthropic)
    FakeAnthropic.replies, FakeAnthropic.requests = [], []


@pytest.fixture
def ocr(monkeypatch, fake_anthropic):
    return _load(monkeypatch)


def _image(tmp_path, size=(400, 200), mode="RGB", name="scan.png") -> Path:
    path = tmp_path / name
    Image.new(mode, size, color=(255, 255, 255, 255) if mode == "RGBA" else "white").save(path)
    return path


def test_the_installation_root_is_fixed_before_the_project_env_loads(monkeypatch, service_state_dir):
    order: list[str] = []
    module = _load(monkeypatch, order)
    assert order == ["standalone_root", "load_dotenv"]
    assert module.MODELS_ROOT == Path(service_state_dir).resolve()


def test_an_image_is_read_by_the_ocr_role_with_every_text_block(ocr, tmp_path, service_state_dir):
    FakeAnthropic.replies = [_message(("thinking", "Let me read it."), ("text", "First line.\n"),
                                      ("thinking", "and the rest"), ("text", "Second line."))]
    result = asyncio.run(ocr.extract_text_from_image(str(_image(tmp_path, mode="RGBA")), mode="compact"))
    assert result == "First line.\nSecond line."
    request = FakeAnthropic.requests[0]
    assert (request["model"], request["max_tokens"]) == ("claude-sonnet-5-5", ocr.OCR_MAX_TOKENS)
    assert not {"temperature", "top_p", "top_k", "tool_choice", "tools", "thinking"} & set(request)
    image, prompt = request["messages"][0]["content"]
    assert image["source"]["media_type"] == "image/jpeg" and prompt["text"] == ocr.OCR_PROMPT_COMPACT
    decoded = Image.open(io.BytesIO(base64.b64decode(image["source"]["data"])))
    assert decoded.mode == "RGB" and decoded.size == (400, 200)
    assert sorted(p.name for p in Path(service_state_dir).iterdir()) == []  # read only, nothing written


def test_a_large_image_is_bounded_even_without_enhancement(ocr, tmp_path):
    FakeAnthropic.replies = [_message(("text", "ok"))]
    path = _image(tmp_path, size=(6000, 3000), mode="LA", name="big.png")
    assert asyncio.run(ocr.extract_text_from_image(str(path), enhance=False)) == "ok"
    data = FakeAnthropic.requests[0]["messages"][0]["content"][0]["source"]["data"]
    assert max(Image.open(io.BytesIO(base64.b64decode(data))).size) == ocr.MAX_IMAGE_EDGE


def test_an_image_too_large_for_the_api_is_refused_before_any_request(ocr, tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "MAX_IMAGE_BASE64", 100)
    result = asyncio.run(ocr.extract_text_from_image(str(_image(tmp_path))))
    assert result.startswith("Error during OCR:") and "above the API's 100" in result
    assert FakeAnthropic.requests == []


@pytest.mark.parametrize("reply, message", [
    (_message(("thinking", "hmm"), stop_reason="end_turn"), "holds no text"),
    (_message(stop_reason="refusal"), "declined"),
    (_message(("thinking", "a long thought"), stop_reason="max_tokens"), "budget ran out before any text"),
])
def test_a_reply_without_a_reading_is_an_error_never_an_empty_page(ocr, tmp_path, reply, message):
    FakeAnthropic.replies = [reply]
    result = asyncio.run(ocr.extract_text_from_image(str(_image(tmp_path))))
    assert result.startswith("Error during OCR:") and message in result


def test_a_reply_cut_off_after_some_text_is_marked(ocr):
    text = ocr.page_text(_message(("text", "Partial page"), stop_reason="max_tokens"))
    assert text.startswith("Partial page") and f"[Truncated: the reply reached the {ocr.OCR_MAX_TOKENS}-token limit]" in text


def test_one_model_reads_every_page_of_a_pdf(ocr, tmp_path, monkeypatch):
    pdf2image = pytest.importorskip("pdf2image")
    pages = [Image.new("RGB", (300, 400), "white") for _ in range(3)]
    monkeypatch.setattr(pdf2image, "convert_from_path", lambda *a, **k: pages)
    models = iter(["claude-sonnet-5-5", "a-model-written-meanwhile", "another"])
    chosen = []

    def choose(role, **kwargs):
        chosen.append(role)
        return roles.Choice(role, next(models), "anthropic_vision", "built-in")

    monkeypatch.setattr(roles, "choose", choose)
    FakeAnthropic.replies = [_message(("text", "Page one")), _message(stop_reason="refusal"),
                             _message(("thinking", "t"), ("text", "Page three"))]
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    result = asyncio.run(ocr.extract_text_from_pdf(str(pdf)))
    assert chosen == ["anthropic.direct.ocr"]
    assert [r["model"] for r in FakeAnthropic.requests] == ["claude-sonnet-5-5"] * 3
    assert result.split("\n\n---\n\n") == [
        "## Page 1\n\nPage one",
        "## Page 2\n\n[Error: the model declined to read this image (stop_reason=refusal)]",
        "## Page 3\n\nPage three"]


def test_a_page_too_large_for_the_api_is_an_error_of_that_page_alone(ocr, tmp_path, monkeypatch):
    """The conversion of a page runs inside its own try: an oversized page keeps the pages read before
    and after it, as a refused page does."""
    pdf2image = pytest.importorskip("pdf2image")
    pages = [Image.new("RGB", (300, 400), "white") for _ in range(3)]
    monkeypatch.setattr(pdf2image, "convert_from_path", lambda *a, **k: pages)
    real = ocr.image_to_base64
    calls = []

    def image_to_base64(image):
        calls.append(image)
        if len(calls) == 2:
            raise ValueError(f"the image is 12000000 bytes in base64, above the API's {ocr.MAX_IMAGE_BASE64}")
        return real(image)

    monkeypatch.setattr(ocr, "image_to_base64", image_to_base64)
    FakeAnthropic.replies = [_message(("text", "Page one")), _message(("text", "Page three"))]
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    result = asyncio.run(ocr.extract_text_from_pdf(str(pdf)))
    assert result.split("\n\n---\n\n") == [
        "## Page 1\n\nPage one",
        f"## Page 2\n\n[Error: the image is 12000000 bytes in base64, above the API's {ocr.MAX_IMAGE_BASE64}]",
        "## Page 3\n\nPage three"]
    assert len(FakeAnthropic.requests) == 2  # the oversized page was never sent


def test_a_retired_ocr_model_stops_without_a_substitute(ocr, tmp_path, service_state_dir):
    retirement = {"retires_at": "2026-12-01T00:00:00Z", "checked_at": "2026-12-01T00:00:00Z",
                  "source": "https://platform.claude.com/docs/en/about-claude/model-deprecations"}
    (Path(service_state_dir) / roles.FILE_NAME).write_text(json.dumps(
        {"schema_version": 1, "entries": {}, "retirements": {"anthropic": {"direct": {"claude-sonnet-5-5": retirement}}}}))
    result = asyncio.run(ocr.extract_text_from_image(str(_image(tmp_path))))
    assert "claude-sonnet-5-5 of anthropic.direct.ocr was retired" in result
    assert FakeAnthropic.requests == []


def test_a_record_of_any_scope_stays_a_candidate_for_ocr(ocr, service_state_dir):
    record = {"model": "claude-sonnet-5-6", "profile": "anthropic_vision", "scope": "team",
              "checked_at": "2026-12-15T12:00:00Z", "candidate": None,
              "source": "https://platform.claude.com/docs/en/about-claude/models/overview"}
    (Path(service_state_dir) / roles.FILE_NAME).write_text(json.dumps(
        {"schema_version": 1, "entries": {"anthropic.direct.ocr": record}, "retirements": {}}))
    assert ocr.ocr_model() == "claude-sonnet-5-5"


def test_a_gateway_keeps_the_built_in_model_without_reading_models_json(ocr, service_state_dir, monkeypatch):
    (Path(service_state_dir) / roles.FILE_NAME).write_text("{damaged")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:8317")
    assert ocr.ocr_model() == "claude-sonnet-5-5"
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    with pytest.raises(roles.RoleError, match="damaged"):
        ocr.ocr_model()


def test_a_syntax_error_in_models_json_leaves_ocr_its_explicit_route(monkeypatch, fake_anthropic, tmp_path,
                                                                     service_state_dir):
    """A damaged models.json stops the role's automatic choice, and the error names the route OCR
    really has: AGENTS_OCR_MODEL in the server's environment, which then reads every page."""
    (Path(service_state_dir) / roles.FILE_NAME).write_text("{damaged")
    stopped = _load(monkeypatch)
    result = asyncio.run(stopped.extract_text_from_image(str(_image(tmp_path))))
    assert result.startswith("Error during OCR: models.json is damaged") and "AGENTS_OCR_MODEL" in result
    assert "set in the server's environment" in result and FakeAnthropic.requests == []
    monkeypatch.setenv("AGENTS_OCR_MODEL", " claude-opus-4-8 ")
    explicit = _load(monkeypatch)
    assert explicit.OCR_MODEL == "claude-opus-4-8"
    FakeAnthropic.replies = [_message(("text", "Read all the same."))]
    assert asyncio.run(explicit.extract_text_from_image(str(_image(tmp_path)))) == "Read all the same."
    assert [request["model"] for request in FakeAnthropic.requests] == ["claude-opus-4-8"]
    assert (Path(service_state_dir) / roles.FILE_NAME).read_text() == "{damaged"  # never rewritten


def test_the_explicit_ocr_model_is_read_before_dotenv_and_checked_against_retirements(monkeypatch, fake_anthropic,
                                                                                        tmp_path, service_state_dir):
    """The setting belongs to the server's own environment: a .env loaded afterwards cannot set it.
    Like any explicit choice it is checked against the confirmed retirements, and through a gateway,
    where the direct API's file does not apply, it is taken as it is."""
    from_dotenv = _load(monkeypatch, dotenv_values={"AGENTS_OCR_MODEL": "claude-opus-4-8"})
    assert from_dotenv.OCR_MODEL is None and from_dotenv.ocr_model() == "claude-sonnet-5-5"
    monkeypatch.setenv("AGENTS_OCR_MODEL", "claude-opus-4-8")
    retirement = {"retires_at": "2026-12-01T00:00:00Z", "checked_at": "2026-12-01T00:00:00Z",
                  "source": "https://platform.claude.com/docs/en/about-claude/model-deprecations"}
    (Path(service_state_dir) / roles.FILE_NAME).write_text(json.dumps(
        {"schema_version": 1, "entries": {}, "retirements": {"anthropic": {"direct": {"claude-opus-4-8": retirement}}}}))
    module = _load(monkeypatch)
    result = asyncio.run(module.extract_text_from_image(str(_image(tmp_path))))
    assert "claude-opus-4-8 was retired on 2026-12-01T00:00:00Z" in result and FakeAnthropic.requests == []
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:8317")
    assert module.ocr_model() == "claude-opus-4-8"


def test_the_server_starts_as_a_script_from_another_directory(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.delenv("AGENTS_OCR_MODEL", raising=False)
    code = ("import runpy, sys; sys.argv = ['server.py']; "
            f"g = runpy.run_path({str(SERVER)!r}, run_name='not_main'); print(g['ocr_model']())")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "claude-sonnet-5-5"
