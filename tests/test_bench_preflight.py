"""The shell preflight of scripts/eval.sh bench and the bench wrappers agrees with the runner.

scripts/eval.sh and every scripts/bench_*.sh wrapper call one helper of scripts/_bench_common.sh,
`_bench_preflight`, which asks the runner (`preflight_choice`) which providers and models a run
will use and checks those, instead of parsing flags itself. These tests run the helper and the
wrappers in bash, with the network checks and the run itself replaced by recorders.
"""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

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


RECORDERS = """
_bench_check_extras() { echo "extras: $*"; }
_bench_check_model() { echo "model: $1 $3"; }
_bench_check_judge_model() { echo "judge: $1 $2"; }
DIM=""; NC=""
"""


def test_eval_sh_bench_runs_the_shared_preflight_with_the_runner_s_arguments():
    """eval.sh checks exactly the arguments it then gives the runner, through the shared helper."""
    text = (ROOT / "scripts/eval.sh").read_text(encoding="utf-8")
    bench = text[text.index("    bench)\n"):text.index("    show)\n")]
    assert '_bench_preflight "" "$@"' in bench and "preflight_choice" not in bench
    assert bench.index("_bench_preflight") < bench.index('-m evals.runners.run_mcp_vs_vanilla "$@"')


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
              f"_bench_preflight '' {' '.join(args)}")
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


# --------------------------------------------------------------------------- #
# The bench_*.sh wrappers: their pinned defaults and the user's arguments
# --------------------------------------------------------------------------- #

# The wrappers run under `set -u`, so the recorders read their arguments with a default.
WRAPPER_STUBS = """
_bench_resolve_python() {{ PYTHON_BIN={python}; }}
_bench_probe_endpoint() {{ :; }}
_bench_check_extras() {{ echo "extras: $*"; }}
_bench_check_model() {{ echo "model: ${{1-}} ${{3-}} (${{2-}})"; }}
_bench_check_judge_model() {{ echo "judge: ${{1-}} ${{2-}}"; }}
_bench_run() {{ shift; echo "run: $*"; }}
_bench_open_report() {{ :; }}
"""


def _wrapper(tmp_path: Path, name: str, args: list[str], env: dict[str, str]) -> list[str]:
    """Run a copy of scripts/<name> whose helpers record what they would check and run.

    The copy's _bench_common.sh is the real one, with the Python lookup, the network checks and the
    run itself replaced afterwards; the preflight asks this checkout's runner (PYTHONPATH).
    """
    scripts = Path(tempfile.mkdtemp(dir=tmp_path)) / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts" / name, scripts / name)
    common = (ROOT / "scripts/_bench_common.sh").read_text(encoding="utf-8")
    (scripts / "_bench_common.sh").write_text(common + WRAPPER_STUBS.format(python=shlex.quote(sys.executable)),
                                              encoding="utf-8")
    base = {key: value for key, value in os.environ.items()
            if not key.startswith(("JUDGE_", "OPENAI_", "ANTHROPIC_", "LOCAL_LLM_"))}
    result = subprocess.run([BASH, str(scripts / name), *args], cwd=scripts.parent, capture_output=True, text=True,
                            env={**base, "PYTHONPATH": str(ROOT), **env}, check=True)
    return [line for line in result.stdout.splitlines()
            if line.startswith(("extras:", "model:", "judge:", "run:")) or "Gemini-as-judge" in line]


@pytest.mark.parametrize("name, args, env, expected", [
    ("bench_gpt_5_5.sh", ["--judge-provider", "anthropic", "--judge-model=claude-opus-4-8"], {},
     ["extras: datasets jinja2 openai anthropic", "model: gpt-5.5 openai (ChatGPT (Codex))",
      "judge: anthropic claude-opus-4-8"]),
    ("bench_opus_4_8.sh", [], {"JUDGE_PROVIDER": "openai", "JUDGE_MODEL": "gpt-5.5"},
     ["extras: datasets jinja2 anthropic openai", "model: claude-opus-4-8 anthropic (Claude Code)",
      "judge: openai gpt-5.5"]),
    ("bench_sonnet_4_6.sh", ["--model", "claude-sonnet-4-5"], {},
     ["extras: datasets jinja2 anthropic", "model: claude-sonnet-4-5 anthropic (Claude Code)",
      "judge: anthropic claude-sonnet-4-6"]),
    # A local Gemini proxy and no JUDGE_*: the run sends the judge role's model there, so the
    # preflight checks that model at the proxy instead of skipping the judge.
    ("bench_gemini_3_1_pro_low.sh", [], {"OPENAI_BASE_URL": "http://127.0.0.1:9/v1"},
     ["extras: datasets jinja2 openai", "model: gemini-3.1-pro-low openai (Gemini)", "judge: openai gpt-6.2-sol"]),
])
def test_a_wrapper_checks_the_models_its_run_will_use(tmp_path, name, args, env, expected):
    lines = _wrapper(tmp_path, name, args, env)
    assert [line for line in lines if not line.startswith("run:")] == expected
    # The wrapper's pinned model stays its default, and the user's arguments come after it.
    pinned = {"bench_gpt_5_5.sh": "gpt-5.5", "bench_opus_4_8.sh": "claude-opus-4-8",
              "bench_sonnet_4_6.sh": "claude-sonnet-4-6", "bench_gemini_3_1_pro_low.sh": "gemini-3.1-pro-low"}
    run = [line for line in lines if line.startswith("run:")]
    assert len(run) == 1 and run[0].split()[3:5] == ["--model", pinned[name]]
    assert run[0].split()[len(run[0].split()) - len(args):] == args


def test_the_gemini_warning_reads_the_judge_the_run_resolves(tmp_path):
    gemini = _wrapper(tmp_path, "bench_gemini_3_1_pro_low.sh", ["--judge-model", "gemini-3-pro-high"],
                      {"OPENAI_BASE_URL": "http://127.0.0.1:9/v1"})
    assert "judge: openai gemini-3-pro-high" in gemini and any("Gemini-as-judge" in line for line in gemini)
    # JUDGE_MODEL names a Gemini model, but the run is judged by the model on its command line.
    claude = _wrapper(tmp_path, "bench_gemini_3_1_pro_low.sh",
                      ["--judge-provider", "anthropic", "--judge-model", "claude-opus-4-8"],
                      {"JUDGE_MODEL": "gemini-3-pro-high", "OPENAI_BASE_URL": "http://127.0.0.1:9/v1"})
    assert "judge: anthropic claude-opus-4-8" in claude and not any("Gemini-as-judge" in line for line in claude)
