# Quality checks and badges

The README header reports concrete test, documentation and dependency signals.
This table is the one description of every README badge and its scope; the
README's [Checks](../README.md#checks) section links here. The GitHub badges
show the latest matching `push` run on the integration branch, `dev`, using
[GitHub's workflow badge parameters](https://docs.github.com/en/actions/how-tos/monitor-workflows/add-a-status-badge).
Click a status badge to inspect its run and commit, and use each pull request's
Checks tab for that change's results. A new workflow has no verified status until
it is published and executes; a local test result does not set the remote badge.

| Badge | Evidence | Scope and limits |
|---|---|---|
| Full suite | [Workflow](../.github/workflows/full-suite.yml) | Every pull request and pushes to `main`/`dev`: the whole regular test suite, the slow marker's tests and the checks around them on Linux, macOS and Windows, one hosted runner each, as the [test guide](../tests/README.md#the-suite-in-ci) describes. On the runners it also installs, queries and removes a real scheduled job, and on macOS and Windows it writes and deletes a uniquely named Keychain or Credential Manager item. Linux and Windows leave out the autodev runner files they cannot run, Windows also the local-inference ones, and on Windows the failures of the files in [windows_known_failures.txt](../tests/windows_known_failures.txt) are a warning, so a green badge does not cover them. Real Redis, native inference and live clients are not part of it, and passing the signing tests does not claim runtime enforcement or a general security audit |
| Documentation | [Workflow](../.github/workflows/documentation-quality.yml) | Every pull request and pushes to `main`/`dev`: local Markdown navigation, MCP tool-index coverage, numeric badge freshness, parser regressions, runtime registration comparison, flow contracts, runtime version regressions, workflow permissions, the PR-thread helper, the thread-close inventory helper and the verifier-accuracy harness. Uses read-only repository permissions and requires no secrets or live models |
| MCP API docs | [Tool index](mcp-tools.md), [checker](../scripts/check_docs.py), [generated SVG](badges/mcp-api-docs.svg) | Registered main-server tools with a row in the maintained reference index divided by registered tools. Derived from this source revision and checked in CI; measures reference discoverability, not semantic completeness, parameter coverage or test coverage |
| Vulnerability scan | [Workflow](../.github/workflows/vulnerability-scan.yml), [exception check](../.github/scripts/check_scan_exceptions.py), [gate tests](../tests/test_vulnerability_gate.py) | The complete committed `uv.lock` inventory, including declared extras, plus independently resolved universal `requirements.txt` dependencies. The editable root project itself, whose version is read from `VERSION`, is not a dependency and is not audited. Every severity, unfixed advisory, missing package and scanner/resolver error fails the gate; the only exceptions are the entries of [`.trivyignore.yaml`](../.trivyignore.yaml), each with a reason and an expiry from which it fails the gate again, and every run checks that policy before Trivy reads the file. Findings are printed in the job log. Runs on pull requests, merge groups, `main`/`dev` pushes, daily on the default branch and on manual dispatch; [releases](releases.md#release-pipeline) reuse it for their exact merge commit and publish nothing while an exception there has expired. A pass describes known dependency advisories within that inventory, not an application security audit |
| Glama score | [Listing](https://glama.ai/mcp/servers/IEZhu/Agents), [Glama operations](glama.md) | The directory's own score of the listed server, computed and served by Glama. No check of this repository produces it |

The [Clean install workflow](../.github/workflows/clean-install.yml) has no badge. It installs
Agents-Core in fresh Ubuntu, Debian and Fedora containers when an installer file changes and
weekly on the default branch ([what it checks](../tests/README.md#clean-installation)).

Badges report workflow status; merge enforcement requires the corresponding
required checks in repository branch protection or rulesets.

These badges do not measure line/branch test coverage, maintainability scores,
model quality or the proportion of all repository prose that is correct. See
the [test guide](../tests/README.md) for test selection and the
[documentation audit](records/documentation-audit-2026-12-30.md) for bounded source review.
The API-reference denominator excludes dynamic aliases supplied by the
[HTTP/stdio MCP proxy](mcp-proxy.md), optional servers and client-side hooks.
Adding their guides does not increase the native-tool coverage count or establish
live-client or release acceptance.

## Update the documentation metric

When adding or removing a public MCP tool, update its row in the tool index and
regenerate the source-derived badge from a development worktree:

```bash
.venv/bin/python scripts/check_docs.py --update-badge
.venv/bin/python scripts/check_docs.py
```

Review and commit the SVG with the corresponding source/reference change. The
default checker is read-only and fails on a missing or stale badge, a missing tool
reference or an obsolete tool row. A failing check can still write an accurate
partial-coverage badge when `--update-badge` is explicitly requested; it does not
turn that partial coverage into a passing result. CI never edits or pushes files.
