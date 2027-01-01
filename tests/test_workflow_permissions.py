"""GitHub workflows grant no write access at the top level, and each token secret
reaches only the jobs that name its own environment, which only protected branches
may use: the routine token the issue-agent dispatch job, from the environment that
only the default branch may use (docs/autodev-plan.md, phase 0), and the Copilot
review token the autodev review request, from the environment of dev and main.
No workflow triggers on pull_request_target, which GitHub restricts on public
repositories by default. A job that reads a token secret on workflow_run, which runs
the default branch's copy with its secrets for any branch or fork, checks nothing
out; the Copilot review sweep is such a job and runs after each Documentation run
of one of this repository's pull requests."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# GitHub loads workflows with either extension.
WORKFLOWS = sorted(path for pattern in ("*.yml", "*.yaml") for path in (ROOT / ".github/workflows").glob(pattern))
# Each token secret and the only environment whose jobs may read it.
SECRET_ENVIRONMENTS = {
    "CLAUDE_ROUTINE_TOKEN": "issue-agent",
    "COPILOT_REVIEW_TOKEN": "copilot-review",
}
# Either of these hands every secret to the code that runs.
ALL_SECRETS = re.compile(r"toJSON\(\s*secrets\s*\)|secrets:\s*inherit", re.IGNORECASE)


def load(path):
    # BaseLoader keeps GitHub's `on` key instead of turning it into True.
    return yaml.load(path.read_text(), Loader=yaml.BaseLoader)


def exposed(text):
    """The secrets a piece of workflow text hands to the code that runs."""
    if ALL_SECRETS.search(text):
        return set(SECRET_ENVIRONMENTS)
    return {name for name in SECRET_ENVIRONMENTS if re.search(name, text, re.IGNORECASE)}


def contained(job):
    """True when the job reads no secret, or only secrets of the one environment it names."""
    environments = {SECRET_ENVIRONMENTS[secret] for secret in exposed(yaml.safe_dump(job))}
    return not environments or environments == {job.get("environment")}


def test_workflows_are_found():
    assert WORKFLOWS


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_top_level_permissions_are_declared_and_read_only(path):
    permissions = load(path).get("permissions")
    assert permissions is not None, f"{path.name} must declare top-level permissions"
    assert isinstance(permissions, dict), f"{path.name} must list permissions, not {permissions!r}"
    assert "write" not in permissions.values(), f"{path.name} grants write access to every job"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_workflow_triggers_on_pull_request_target(path):
    # Such a run ends in startup_failure before any job: copilot-review-autodev's first
    # one did on 2026-12-06, and only an Actions policy for the whole repository lifts it.
    triggers = load(path)["on"]
    names = set(triggers) if isinstance(triggers, (dict, list)) else {triggers}
    assert "pull_request_target" not in names, f"{path.name} triggers on pull_request_target"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_secrets_reach_only_jobs_in_their_own_environment(path):
    workflow = load(path)
    # Workflow-level env and defaults are visible to every job.
    for key in ("env", "defaults"):
        assert not exposed(yaml.safe_dump(workflow.get(key, {}))), f"{path.name}: top-level {key}"
    for name, job in workflow.get("jobs", {}).items():
        assert contained(job), f"{path.name}: job {name} reads a secret outside its environment"


@pytest.mark.parametrize("text, secrets", [
    ("env:\n  T: ${{ secrets.CLAUDE_ROUTINE_TOKEN }}\n", {"CLAUDE_ROUTINE_TOKEN"}),
    ("env:\n  GH_TOKEN: ${{ secrets.COPILOT_REVIEW_TOKEN }}\n", {"COPILOT_REVIEW_TOKEN"}),
    ("jobs:\n  j:\n    steps:\n      - run: echo '${{ toJSON(secrets) }}'\n", set(SECRET_ENVIRONMENTS)),
    ("jobs:\n  j:\n    uses: ./.github/workflows/x.yml\n    secrets: inherit\n", set(SECRET_ENVIRONMENTS)),
    ("env:\n  GH_TOKEN: ${{ github.token }}\n", set()),
])
def test_exposure_catches_known_forms(text, secrets):
    assert exposed(text) == secrets


@pytest.mark.parametrize("job, ok", [
    ({"environment": "copilot-review", "env": {"T": "${{ secrets.COPILOT_REVIEW_TOKEN }}"}}, True),
    ({"env": {"T": "${{ secrets.COPILOT_REVIEW_TOKEN }}"}}, False),
    ({"environment": "issue-agent", "env": {"T": "${{ secrets.COPILOT_REVIEW_TOKEN }}"}}, False),
    ({"environment": "copilot-review", "steps": [{"run": "echo '${{ toJSON(secrets) }}'"}]}, False),
    ({"steps": [{"run": "echo hi"}]}, True),
])
def test_a_job_must_name_the_environment_of_every_secret_it_reads(job, ok):
    assert contained(job) is ok


# Triggers whose runs use the default branch's copy of a workflow and its secrets,
# whatever branch or fork caused them.
PRIVILEGED_TRIGGERS = {"workflow_run"}
CHECKOUT = re.compile(r"^actions/checkout@", re.IGNORECASE)
COPILOT_SWEEP = ROOT / ".github/workflows/copilot-review-autodev.yml"


def trigger_names(workflow):
    on = workflow["on"]
    return set(on) if isinstance(on, (dict, list)) else {on}


def checks_out(job):
    return any(isinstance(step, dict) and CHECKOUT.match(step.get("uses", ""))
               for step in job.get("steps", []))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_a_job_that_reads_a_token_secret_on_workflow_run_checks_nothing_out(path):
    workflow = load(path)
    if not trigger_names(workflow) & PRIVILEGED_TRIGGERS:
        return
    for name, job in workflow.get("jobs", {}).items():
        if exposed(yaml.safe_dump(job)):
            assert not checks_out(job), f"{path.name}: job {name} checks out code next to a token secret"


@pytest.mark.parametrize("job, result", [
    ({"steps": [{"uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"}]}, True),
    ({"steps": [{"run": "echo actions/checkout@v4"}, {"uses": "actions/setup-python@v5"}]}, False),
    ({"uses": "./.github/workflows/x.yml"}, False),
])
def test_checks_out_reads_the_steps(job, result):
    assert checks_out(job) is result


def _sweep_request_function() -> str:
    steps = load(COPILOT_SWEEP)["jobs"]["request"]["steps"]
    script = next(step["run"] for step in steps if "request()" in step.get("run", ""))
    return re.search(r"^request\(\) \{\n.*?^\}\n", script, re.S | re.M).group(0)


def _node(**changes):
    node = {"state": "OPEN", "isDraft": False, "baseRefName": "dev", "labels": {"nodes": [{"name": "autodev"}]},
            "headRefOid": "abc", "reviewRequests": {"nodes": []}}
    return json.dumps({"data": {"node": {**node, **changes}}})


@pytest.mark.skipif(os.name != "posix" or shutil.which("jq") is None, reason="runs the sweep's bash and jq")
@pytest.mark.parametrize("node, requested", [
    (_node(), True),
    (_node(isDraft=True), False),
    (_node(baseRefName="main"), False),
    (_node(baseRefName="claude/autodev-797-retry-contract"), True),
    (_node(baseRefName="agent/claude-autodev-797"), False),
    (_node(baseRefName="claude/autodev-"), False),
    (_node(baseRefName="claude/autodev-797"), False),
    (_node(baseRefName="claude/autodev-not-an-issue"), False),
    (_node(baseRefName="claude/autodev-797-Retry"), False),
    (_node(baseRefName="claude/autodev-123456789-" + "s" * 60), True),
    (_node(baseRefName="claude/autodev-1234567890-retry"), False),
    (_node(baseRefName="claude/autodev-797-" + "s" * 61), False),
    (_node(labels={"nodes": [{"name": "bug"}]}), False),
    (_node(state="CLOSED"), False),
], ids=["eligible", "draft", "other-base", "stacked", "not-an-autodev-base", "bare-prefix", "no-slug",
        "no-issue", "upper-case-slug", "longest-bounds", "issue-too-long", "slug-too-long",
        "no-autodev-label", "closed"])
def test_the_sweep_rechecks_eligibility_before_each_request(tmp_path, node, requested):
    # CodeRabbit on #836: a pull request listed as eligible can turn draft, lose the autodev label,
    # close or change base before its turn; the lookup right before the request skips it then. The
    # fake gh runs the workflow's own --jq filter on a representative answer (Copilot on #909).
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$GH_LOG"\n'
        'filter=""; previous=""\n'
        'for arg in "$@"; do [ "$previous" = "--jq" ] && filter=$arg; previous=$arg; done\n'
        'case "$*" in\n'
        '  *pulls/7/reviews*) echo 0 ;;\n'
        '  *requestCopilotCodeReview*) echo "true none abc copilot-pull-request-reviewer" ;;\n'
        '  *isDraft*) printf \'%s\' "$NODE_JSON" | jq -r "$filter" ;;\n'
        "esac\n", encoding="utf-8")
    gh.chmod(0o755)
    log = tmp_path / "gh.log"
    script = (f"set -euo pipefail\nbot=copilot-pull-request-reviewer\nREPO=owner/repo\n"
              f"{_sweep_request_function()}request 7 NODE abc\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                               "GH_LOG": str(log), "NODE_JSON": node})
    assert done.returncode == 0, done.stderr
    calls = log.read_text(encoding="utf-8")
    assert ("requestCopilotCodeReview" in calls) is requested
    assert ("Copilot requested" in done.stdout) is requested
    assert ("no longer an open, non-draft autodev pull request" in done.stdout) is not requested



def _pull(number, base="dev", labels=("autodev",), draft=False, repo="owner/repo"):
    return {"number": number, "node_id": f"N{number}", "head": {"sha": f"s{number}", "repo": {"full_name": repo}},
            "base": {"ref": base}, "draft": draft, "labels": [{"name": name} for name in labels]}


@pytest.mark.skipif(os.name != "posix" or shutil.which("jq") is None, reason="runs the sweep's bash and jq")
def test_the_sweep_lists_autodev_pull_requests_into_dev_and_stacked_on_autodev_branches(tmp_path):
    # A cloud stack's pull requests target each other's branches, not dev; the sweep used to list
    # only base=dev, so a stacked pull request (#930, #934) never got a Copilot request.
    pulls = [_pull(1), _pull(2, base="claude/autodev-797-retry-contract"), _pull(3, base="main"),
             _pull(4, labels=("bug",)), _pull(5, draft=True), _pull(6, repo="fork/repo"),
             _pull(7, base="agent/claude-autodev-797"), _pull(8, base="claude/autodev-"),
             _pull(9, base="claude/autodev-797"), _pull(10, base="claude/autodev-0-zero-issue"),
             _pull(11, base="claude/autodev-1234567890-retry"), _pull(12, base="claude/autodev-797-" + "s" * 61),
             _pull(13, base="claude/autodev-123456789-" + "s" * 60)]
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$GH_LOG"\n'
        'filter=""; previous=""\n'
        'for arg in "$@"; do [ "$previous" = "--jq" ] && filter=$arg; previous=$arg; done\n'
        'printf \'%s\' "$PULLS_JSON" | jq -r "$filter"\n', encoding="utf-8")
    gh.chmod(0o755)
    steps = load(COPILOT_SWEEP)["jobs"]["request"]["steps"]
    run = next(step["run"] for step in steps if "request()" in step.get("run", ""))
    lines = run.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith("pulls=$(gh api"))
    end = next(index for index in range(start, len(lines)) if ".head.sha" in lines[index])
    listing = "\n".join(lines[start:end + 1]) + "\n"
    script = f"set -euo pipefail\nREPO=owner/repo\n{listing}printf '%s\\n' \"$pulls\"\n"
    log = tmp_path / "gh.log"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                               "GH_LOG": str(log), "PULLS_JSON": json.dumps(pulls)})
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().splitlines() == ["1 N1 s1", "2 N2 s2", "13 N13 s13"]
    # The listing no longer asks GitHub for base=dev only.
    assert "base=dev" not in log.read_text(encoding="utf-8")

def test_the_copilot_sweep_runs_after_each_documentation_run_of_a_pull_request():
    workflow = load(COPILOT_SWEEP)
    on = workflow["on"]
    assert on["workflow_run"] == {"workflows": ["Documentation"], "types": ["completed"]}
    # The schedule stays as the fallback, since GitHub starts it late or drops it.
    assert {"schedule", "workflow_dispatch"} <= set(on)
    # The workflow it waits for exists under that name and runs on every pull request.
    named = [load(path) for path in WORKFLOWS if load(path).get("name") == "Documentation"]
    assert len(named) == 1
    assert named[0]["on"]["pull_request"] == ""
    # Only a pull request of this repository has an autodev head to ask for.
    condition = " ".join(workflow["jobs"]["request"]["if"].split())
    assert condition == (
        "github.event_name != 'workflow_run' || (github.event.workflow_run.event == 'pull_request' "
        "&& github.event.workflow_run.head_repository.full_name == github.repository)")


def test_a_run_that_sweeps_nothing_never_takes_the_sweep_group():
    # A skipped run in the shared group would replace a sweep that waits (cancel-in-progress
    # false keeps one running and one pending), and that sweep would be lost.
    workflow = load(COPILOT_SWEEP)
    condition = workflow["jobs"]["request"]["if"]
    group = workflow["concurrency"]["group"]
    assert "\n" not in condition and "\n" not in group
    assert group == ("${{ (" + condition + ") && 'copilot-review-autodev-sweep'"
                     " || format('copilot-review-autodev-skip-{0}', github.run_id) }}")
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
