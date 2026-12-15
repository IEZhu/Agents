"""The shell preflight of scripts/eval.sh bench agrees with the runner's real choice.

scripts/eval.sh asks the runner (`preflight_choice`) which providers and models a run will use
and checks those, instead of parsing flags itself. These tests run its preflight block and the
helpers of scripts/_bench_common.sh in bash, with the network checks replaced by recorders.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not BASH, reason="requires bash on Unix")


def _bash(script: str, env: dict[str, str], cwd: Path = ROOT) -> str:
    base = {key: value for key, value in os.environ.items()
            if not key.startswith(("JUDGE_", "OPENAI_", "ANTHROPIC_", "LOCAL_LLM_"))}
    result = subprocess.run([BASH, "-c", script], cwd=cwd, env={**base, **env}, capture_output=True, text=True,
                            check=True)
    return result.stdout


def _preflight_block() -> str:
    """The lines of scripts/eval.sh bench that ask the runner and check its choice."""
    text = (ROOT / "scripts/eval.sh").read_text(encoding="utf-8")
    start = text.index('        BENCH_CHOICE="$(')
    end = text.index("            _bench_check_extras datasets jinja2\n        fi\n", start)
    return text[start:end] + "            _bench_check_extras datasets jinja2\n        fi\n"


RECORDERS = """
_bench_check_extras() { echo "extras: $*"; }
_bench_check_model() { echo "model: $1 $3"; }
_bench_check_judge_model() { echo "judge: $1 $2"; }
DIM=""; NC=""
"""


@pytest.mark.parametrize("args, env, expected", [
    ([], {}, ["extras: datasets jinja2 openai", "model: gpt-6-luna openai", "judge: openai gpt-6.2-sol"]),
    (["--judge-provider", "anthropic"], {"JUDGE_PROVIDER": "openai", "JUDGE_MODEL": "gpt-5.5"},
     ["extras: datasets jinja2 openai anthropic", "model: gpt-6-luna openai", "judge: anthropic claude-sonnet-4-6"]),
    (["--judge-provider=anthropic", "--judge-model=claude-opus-4-8", "--model", "gpt-5.5"], {},
     ["extras: datasets jinja2 openai anthropic", "model: gpt-5.5 openai", "judge: anthropic claude-opus-4-8"]),
    (["--judge_provider", "anthropic", "--judge_model", "claude-opus-4-8"], {"JUDGE_MODEL": "gpt-5.5"},
     ["extras: datasets jinja2 openai anthropic", "model: gpt-6-luna openai", "judge: anthropic claude-opus-4-8"]),
    (["--provider", "local"], {"JUDGE_PROVIDER": "anthropic", "JUDGE_MODEL": "claude-opus-4-8",
                               "LOCAL_LLM_MODEL": "qwen3:8b"},
     ["extras: datasets jinja2 openai", "model: qwen3:8b local", "judge: local qwen3:8b"]),
    (["--help"], {}, ["extras: datasets jinja2"]),
])
def test_the_preflight_checks_what_the_runner_will_run(args, env, expected, service_state_dir):
    script = (f"source scripts/_bench_common.sh\n{RECORDERS}\nPYTHON_BIN={sys.executable!s}\n"
              f"set -- {' '.join(args)}\n{_preflight_block()}")
    lines = [line for line in _bash(script, {**env, "AGENTS_SERVICE_DIR": str(service_state_dir)}).splitlines()
             if not line.startswith("→ runner's choice")]
    assert lines == expected


@pytest.mark.parametrize("args, expected", [
    (["openai"], ["openai"]), (["local"], ["openai"]), (["openrouter"], ["openai"]),
    (["anthropic"], ["anthropic"]), (["openai", "anthropic"], ["openai", "anthropic"]),
    (["local", "local"], ["openai"]), (["anthropic", "openai"], ["anthropic", "openai"]),
])
def test_providers_map_to_the_sdk_modules_they_import(args, expected):
    out = _bash(f"source scripts/_bench_common.sh\n_bench_required_sdk_modules {' '.join(args)}", {})
    assert out.split() == expected
    # The environment's JUDGE_PROVIDER applies only when no judge provider is given.
    if len(args) == 1:
        env_out = _bash(f"source scripts/_bench_common.sh\n_bench_required_sdk_modules {args[0]}",
                        {"JUDGE_PROVIDER": "anthropic"})
        assert env_out.split() == list(dict.fromkeys([expected[0], "anthropic"]))


def test_a_judge_on_another_provider_is_not_checked_against_the_arms_proxy():
    """The judge runs on Anthropic, the OpenAI proxy is local: nothing is queried for the judge."""
    out = _bash("source scripts/_bench_common.sh\n_bench_check_judge_model anthropic claude-opus-4-8; echo rc=$?",
                {"OPENAI_BASE_URL": "http://127.0.0.1:9/v1", "JUDGE_PROVIDER": "openai", "JUDGE_MODEL": "gpt-5.5"})
    assert out.strip().endswith("rc=0") and "not available" not in out


def test_the_env_file_never_moves_the_installation_state(tmp_path):
    (tmp_path / ".env").write_text("AGENTS_SERVICE_DIR=/somewhere/else\nFOO=bar\n")
    script = (f"REPO_ROOT={tmp_path}\nsource {ROOT}/scripts/_bench_common.sh\n_bench_load_env\n"
              'echo "dir=${AGENTS_SERVICE_DIR-unset} foo=$FOO"')
    assert _bash(script, {"AGENTS_SERVICE_DIR": "/the/installation"}).strip() == "dir=/the/installation foo=bar"
    env = {key: value for key, value in os.environ.items() if key != "AGENTS_SERVICE_DIR"}
    result = subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "dir=unset foo=bar"
