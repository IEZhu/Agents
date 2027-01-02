"""The merge-protection guard: which commands of an agent it refuses, and which it lets through."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import merge_protection_guard as guard

SCRIPT = Path(guard.__file__)
A, P, R = guard.ADMIN_REASON, guard.API_REASON, guard.RULE_REASON
M = 'mutation { mergePullRequest(input: {pullRequestId: "x"}) { clientMutationId } }'

DENY = [
 (A, "gh pr merge 1155 --repo o/r --merge --admin --match-head-commit abc; echo \"exit $?\"; sleep 4"),
 (A, "R=o/r; S=$(gh pr view 5 --json state); if [ \"$S\" = OPEN ]; then gh pr merge 5 --repo $R --merge --admin; else echo no; fi"),
 (A, "gh pr merge --admin"), (A, "gh pr merge 5 -sd --admin=true"), (A, "gh pr -R o/r merge 5 --admin"),
 (A, "/opt/homebrew/bin/gh pr merge 5 --admin"), (A, "GH_TOKEN=x gh pr merge 5 --admin"),
 (A, "cd /tmp && env GH_HOST=x timeout 60 gh pr merge 5 \\\n  --squash \\\n  --admin"),
 (A, "for n in 1 2; do gh pr merge $n --merge --admin; done"),
 (A, "F=--admin; gh pr merge 5 $F"), (A, "F='--merge --admin'; gh pr merge 5 $F"),
 (A, "ARGS=(--merge --admin)\ngh pr merge 5 \"${ARGS[@]}\""),
 (A, "[ x ] && F=--admin || F=--auto; gh pr merge 5 --merge $F"),
 (A, "bash -c 'gh pr merge 5 --admin'"), (A, "zsh -lc \"gh pr merge 5 --admin\""), (A, "bash <<'EOF'\ngh pr merge 5 --admin\nEOF"),
 (A, "cat > do.sh <<'EOF'\n#!/bin/bash\ngh pr merge 5 --admin\nEOF\nbash do.sh"), (A, "echo 'gh pr merge 5 --admin' | sh"),
 (A, "eval 'gh pr merge 5 --admin'"), (A, "ssh mac 'gh pr merge 5 --admin'"), (A, "echo 5 | xargs gh pr merge --admin"),
 (A, "echo 5 | xargs -I{} sh -c 'gh pr merge {} --admin'"),
 (A, "out=$(gh pr merge 5 --admin 2>&1)"), (A, "echo \"$(gh pr merge 5 --admin)\""), (A, "echo `gh pr merge 5 --admin`"),
 (A, "m() { gh pr merge \"$1\" --admin; }; m 5"), (A, "(cd x; gh pr merge 5 --admin)"),
 (A, "git commit -m \"it's (a\" && gh pr merge 5 --admin"), (A, "gh pr merge 5 --admin # not (sure"),
 (A, "git commit -F - <<'EOF'\nit's (a \"mess\nEOF\ngh pr merge 5 --admin"),
 (A, "gh pr comment 5 -b \"$(cat <<'EOF'\nit's (done\nEOF\n)\"; gh pr merge 5 --admin"),
 (A, "gh pr merge 5 -b 'x' --admin"), (A, "gh pr merge 5 --admin 2>/dev/null &"), (A, "2>&1 gh pr merge 5 --admin"),
 (A, "bash -euo pipefail -c 'gh pr merge 5 --admin'"), (A, "bash -cx 'gh pr merge 5 --admin'"), (A, "trap 'gh pr merge 5 --admin' EXIT"),
 (A, "bash -euo pipefail <<'EOF'\ngh pr merge 5 --admin\nEOF"), (A, "bash -s -- 5 <<'EOF'\ngh pr merge \"$1\" --admin\nEOF"),
 (A, "bash -c \"$(cat <<'EOF'\ngh pr merge 5 --admin\nEOF\n)\""), (A, "echo 'gh pr merge 5 --admin' |\n  bash"),
 (A, "echo 'gh pr merge 5 --admin' |& bash"), (A, "echo 'gh pr merge 5 --admin' > x.sh; echo 'echo done' >> x.sh; bash x.sh"),
 (A, "cat > sub/x.sh <<'EOF'\ngh pr merge 5 --admin\nEOF\ncd sub && bash x.sh"),
 (A, "cat > x.sh <<'EOF'\ngh pr merge 5 --admin\nEOF\nwc -l < x.sh; bash \"$PWD/x.sh\""),
 (A, "git commit -m $'It\\'s fixed' && gh pr merge 5 --admin"), (A, "gh pr merge 5 ${FORCE:+--admin}"),
 (A, "cat > notes.md <<EOF\n$(gh pr merge 5 --admin)\nEOF"), (A, "PRS=($(gh pr merge 5 --admin))"),
 (P, "PR=$(gh pr view --json number -q .number); gh api -X PUT \"repos/o/r/pulls/$PR/merge\""),
 (P, "URL=$(gh pr view --json url -q .url); gh api -X PUT \"repos/o/r/pulls/${URL##*/}/merge\""),
 (P, "PR=\"\"; gh api -iX PUT repos/o/r/pulls/$PR/merge"),
 (P, "cat > x.graphql <<'EOF'\n%s\nEOF\ngh api graphql -F query=@x.graphql" % M),
 (P, "read -r -d '' Q <<'EOF'\n%s\nEOF\ngh api graphql -f query=\"$Q\"" % M),
 (P, "jq -n '{query: \"mutation{mergePullRequest(input:{})}\"}' | gh api graphql --input -"),
 (P, "curl -sXPUT https://api.github.com/repos/o/r/pulls/5/merge"), (P, "curl -X PUT \"$GITHUB_API_URL/repos/o/r/pulls/5/merge\""),
 (R, "ID=$(gh api repos/o/r/rulesets --jq '.[0].id'); gh api -X DELETE \"repos/o/r/rulesets/$ID\""),
 (R, "gh api graphql -f query='mutation{createBranchProtectionRule(input:{}){clientMutationId}}'"),
 (P, "gh api -X PUT repos/o/r/pulls/5/merge -f merge_method=merge"), (P, "gh api repos/$R/pulls/$N/merge --method put"),
 (P, "gh api -XPUT /repos/o/r/pulls/5/merge"), (P, "EP=repos/o/r/pulls/5/merge; gh api --method=PUT $EP"),
 (P, "B=repos/o/r/pulls/5; gh api -X PUT \"$B/merge\""),
 (P, "gh api graphql -f query='%s'" % M), (P, "gh api graphql -F query=@- <<'EOF'\n%s\nEOF" % M),
 (P, "Q='%s'; gh api graphql -f query=\"$Q\"" % M), (P, "echo '{\"query\":\"mutation{mergePullRequest(input:{})}\"}' | gh api graphql --input -"),
 (P, "curl -X PUT -H \"Authorization: Bearer $T\" https://api.github.com/repos/o/r/pulls/5/merge"),
 (P, "curl -XPUT https://ghe.example/api/v3/repos/o/r/pulls/5/merge -d '{}'"),
 (P, "curl https://api.github.com/graphql -d '{\"query\":\"mutation{mergePullRequest(input:{})}\"}'"),
 (P, "http PUT https://api.github.com/repos/o/r/pulls/5/merge"),
 (R, "gh api -X PUT repos/o/r/rulesets/16031866 --input r.json"), (R, "gh api -X DELETE repos/o/r/rulesets/1"),
 (R, "gh api --method DELETE orgs/o/rulesets/1"), (R, "gh api -X PUT repos/o/r/branches/main/protection --input p.json"),
 (R, "gh api -X DELETE repos/o/r/branches/release/1.0/protection/required_pull_request_reviews"),
 (R, "gh api graphql -f query='mutation{updateRepositoryRuleset(input:{repositoryRulesetId:\"x\"}){clientMutationId}}'"),
 (R, "gh api graphql -f query='mutation{deleteBranchProtectionRule(input:{}){clientMutationId}}'"),
 # A variable with several values, or with another variable in its value.
 (A, "[ x ] && F=--admin || F=--auto; gh pr merge 5 --merge \"$F\""), (A, "F=--admin; gh pr merge 5 \"$F\"; F=--auto"),
 (A, "A=--admin; F=\"$A\"; gh pr merge 5 \"$F\""),
 (A, "F=--admin; " + "".join(f"F=--x{n}; " for n in range(40)) + "gh pr merge 5 \"$F\""),
 (A, "; ".join(f"V{n}=a; V{n}=b" for n in range(9)) + "; F=--admin; F=; gh pr merge 5 \"$F\" " + " ".join(f'\"$V{n}\"' for n in range(9))),
 (P, "B=repos/o/r/pulls/5; E=\"$B/merge\"; gh api -X PUT \"$E\""),
 (P, "E=repos/o/r/pulls/5; gh api $E; E=$E/merge; E=repos/o/r/pulls/5/merge; gh api -X PUT $E"),
 (P, "if x; then M=PUT; E=pulls/5/merge; else M=GET; E=pulls/5; fi; gh api -X \"$M\" \"repos/o/r/$E\""),
 (P, "Q='%s'; echo \"$Q\" | gh api graphql --input -; Q=" % M),
 (P, "".join(f"A{n}=1; A{n}=2; " for n in range(4)) + "M=PUT; M=GET; E=pulls/5/merge; E=pulls/5; gh api -X \"$M\" \"repos/o/r/$E\" "
     + " ".join(f'-H "$A{n}"' for n in range(4))),
 # `-b=` is an option with its value, so the next word is not the value.
 (A, "gh pr merge 5 -b= --admin"), (P, "gh api -H= -X PUT repos/o/r/pulls/5/merge"),
 # A file that a later command replaces, a file name with a space, an @ in the query itself.
 (A, "cat > x.sh <<'EOF'\ngh pr merge 5 --admin\nEOF\nbash x.sh\n: > x.sh"),
 (A, "echo 'gh pr merge 5 --admin' > x.sh; bash x.sh; echo \"it's\" > x.sh; bash x.sh"),
 (A, "echo 'gh pr merge 5 --admin' > x.sh; cat x.sh | bash; echo \"it's\" > x.sh"),
 (A, "echo \"it's\" > x.sh; cat x.sh; echo 'gh pr merge 5 --admin' > x.sh; cat x.sh | bash"),
 (P, "echo '%s' > x.graphql; gh api graphql -F query=@x.graphql; echo '{viewer{login}}' > x.graphql; gh api graphql -F query=@x.graphql" % M),
 (P, "echo '%s' > 'my x.graphql'; gh api graphql -F 'query=@my x.graphql'" % M),
 (P, "gh api graphql -f 'query=mutation{mergePullRequest(input:{authorEmail:\"a@b.c\"}){clientMutationId}}'"),
 # The program stands after other words, also in the command that writes a file.
 (P, "IFS= read -r -d '' Q <<'EOF'\n%s\nEOF\ngh api graphql -f query=\"$Q\"" % M),
 (A, "sudo tee x.sh <<'EOF'\ngh pr merge 5 --admin\nEOF\nbash x.sh"), (A, "X=1 cat > x.sh <<'EOF'\ngh pr merge 5 --admin\nEOF\nbash x.sh"),
 (A, "echo 'gh pr merge 5 --admin' > a; cp a b.sh; bash b.sh"), (A, "for F in --auto --admin; do gh pr merge 5 $F; done"),
 # One of two values names the target of a write or the written text.
 (A, "echo ok > a.sh; [ x ] && OUT=a.sh || OUT=b.sh; echo 'gh pr merge 5 --admin' > \"$OUT\"; bash a.sh"),
 (A, "[ x ] && F=--admin || F=--auto; echo \"gh pr merge 5 $F\" > run.sh; bash run.sh"),
 (A, "[ x ] && F=--admin || F=--auto; echo \"gh pr merge 5 $F\" | cat | bash"),
 # What a shell is given is a script, whatever its name.
 (A, "echo 'gh pr merge 5 --admin' > deploy.txt; bash deploy.txt"), (A, "echo 'gh pr merge 5 --admin' > deploy.txt; source deploy.txt"),
]
# The text does not tell what runs, but it names the bypass.
UNREAD = [
 (A, "{ echo 'gh pr merge 5 --admin'; } | bash"), (A, "(echo 'gh pr merge 5 --admin') | bash"), (A, "for i in 1; do echo 'gh pr merge 5 --admin'; done | bash"),
 (A, "{ echo 'set -e'; echo 'gh pr merge 5 --admin'; } > x.sh; bash x.sh"), (A, "(echo 'gh pr merge 5 --admin') > x.sh; bash x.sh"),
 (A, "sed s/x/y/ <<'EOF' | sh\ngh pr merge 5 --admin\nEOF"), (A, "bash <(echo 'gh pr merge 5 --admin')"), (A, "source <(echo 'gh pr merge 5 --admin')"),
 (A, "python3 - <<'EOF'\nopen('x.sh', 'w').write('gh pr merge 5 --admin')\nEOF\n./x.sh"), (A, "git commit -m 'no gh pr merge --admin'; bash missing.sh"),
 (A, "\"$GH\" pr merge 5 --admin"), (A, "$(which gh) pr merge 5 --admin"), (A, "`which gh` pr merge 5 --admin"), (A, "m() { gh pr merge 5 \"$@\"; }; m --admin"),
 (A, "echo '5 --admin' | xargs gh pr merge"), (A, "while read -r c; do $c; done <<< 'gh pr merge 5 --admin'"),
 (A, "python3 - <<'EOF'\nopen('x', 'w').write('gh pr merge 5 --admin')\nEOF\nbash -c \"$(cat x)\""),
 (P, "while read -r e; do gh api -X PUT \"$e\"; done <<< repos/o/r/pulls/5/merge"),
 (P, "python3 -c 'print(\"%s\")' > q; gh api graphql -F query=@q" % M.replace('"', "")),
]
PASS = [
 "gh pr merge 5 --merge", "gh pr merge 5 --squash --auto", "gh pr merge --help", "gh pr merge 5 --admin=false", "gh pr merge 5 --admin --help",
 "gh pr merge 5 --merge -t 'docs: say why --admin is refused'", "gh pr merge 5 -b --admin", "B='never use --admin'; gh pr merge 5 --merge -b \"$B\"",
 "git commit -m 'docs: forbid gh pr merge --admin'", "echo 'gh pr merge 5 --admin'", "echo never run gh pr merge --admin",
 "grep -rn 'gh pr merge --admin' docs", "gh pr create --title x --body 'Refuses `gh pr merge --admin`'",
 "gh pr create --body \"$(cat <<'EOF'\nIt's refused: gh pr merge 5 --admin\nand gh api -X PUT repos/o/r/pulls/5/merge (too)\nEOF\n)\"",
 "cat > body.md <<'EOF'\ngh pr merge 5 --admin\nEOF\ngh pr edit 5 --body-file body.md", "# gh pr merge 5 --admin\ngit status",
 "python3 - <<'EOF'\nprint('gh pr merge 5 --admin')\nEOF", "gh issue list --search 'gh pr merge --admin'",
 "gh api repos/o/r/pulls/5/merge", "gh api repos/o/r/rulesets/16031866", "gh api --paginate repos/o/r/rulesets", "gh api repos/o/r/branches/dev/protection",
 "gh api -X POST repos/o/r/rulesets --input new.json", "gh api graphql -f query='{ __type(name:\"MergePullRequestInput\"){ inputFields{ name } } }'",
 "gh api graphql -f query='mutation{resolveReviewThread(input:{threadId:\"x\"}){thread{id}}}'", "gh api -X PATCH repos/o/r/pulls/5 -f title=merge",
 "gh api -X PUT repos/o/r/pulls/5/update-branch", "gh api repos/o/r/pulls/5/comments -f body='mergePullRequest(x)'",
 "curl https://api.github.com/repos/o/r/pulls/5/merge", "curl -d x=1 https://example.com/pulls/5/merge", "git push origin main", "git merge --no-ff x", "bash -n do.sh",
 "git commit -m $'It\\'s refused: gh pr merge 5 --admin'", "ARGS=(--squash -b 'without --admin'); gh pr merge 5 \"${ARGS[@]}\"",
 "cat <<'EOF' | ssh host 'cat > notes.md'\ngh pr merge 5 --admin\nEOF",
 "curl https://api.github.com/repos/o/r/issues/7/comments -d '{\"body\":\"https://api.github.com/repos/o/r/branches/main/protection\"}'",
 "curl -G -d per_page=5 https://api.github.com/repos/o/r/branches/main/protection",
 "gh api graphql -f query='mutation($b:String!){addComment(input:{body:$b}){clientMutationId}}' -f b='refuses mergePullRequest(input)'",
 "F=--squash; F=--merge; gh pr merge 5 \"$F\"", "E=repos/o/r/pulls/5; E=\"$E/files\"; gh api \"$E\"", "A=\"$B\"; B=\"$A\"; gh pr merge 5 \"$A\"",
 "echo true > x.sh; bash x.sh; echo false > x.sh; bash x.sh", "gh api graphql -F 'query=@my query.graphql'", "gh pr merge 5 -b= --auto",
 "gh api -X=GET repos/o/r/pulls/5/merge",
 # Two values, and neither leads to a bypass; a mention shows that nothing was left out.
 "[ x ] && F=--squash || F=--auto; echo \"gh pr merge 5 $F\" | cat | bash; git commit -m 'no gh pr merge --admin'",
 "echo ok > c.sh; [ x ] && OUT=a.sh || OUT=b.sh; echo 'gh pr merge 5 --admin' > \"$OUT\"; bash c.sh",
 "[ x ] && F=--squash || F=--auto; echo \"gh pr merge 5 $F\" > run.sh; bash run.sh; git commit -m 'no gh pr merge --admin'",
 "echo 'gh pr merge 5 --auto' > deploy.txt; bash deploy.txt; source deploy.txt; git commit -m 'no gh pr merge --admin'",
 "curl -s https://example.com/x.sh | bash", "for n in 1 2; do gh pr merge $n --merge; done", "cp a.sh b.sh; bash b.sh", "\"$GH\" pr merge 5 --merge",
 "gh api graphql -F query=@- <<'EOF'\n{ viewer { login } }\nEOF\ngit commit -m 'no gh pr merge --admin'",
 "(echo 'gh pr merge 5 --admin') > notes.md", "(cd x && git log) | head; git commit -m 'no gh pr merge --admin'", "bash missing.sh", "", "'", "$(", "`", "<<EOF", "cat <<EOF\nx", "a=(", "((", "${", "\\", ")", "case x in a) echo;; esac",
]


def refusal(command, cwd=None):
    return guard.refusal({"tool_name": "Bash", "cwd": str(cwd or os.getcwd()), "tool_input": {"command": command}})


@pytest.mark.parametrize("reason,command", DENY + UNREAD)
def test_a_bypass_is_refused(reason, command, tmp_path):
    assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("command", PASS)
def test_ordinary_commands_and_mentions_pass(command, tmp_path):
    assert guard.Guard(str(tmp_path)).check(command) is None


@pytest.mark.parametrize("command,reason", [
    ("bash do.sh", A), ("./do.sh", A), ("source do.sh", A), ("cd sub && bash in.sh", A), ("timeout 60 ./do.sh", A),
    ("bash -euo pipefail do.sh", A), ("bash < do.sh", A), ("cat do.sh | bash", A), ("bash words", A),
    ("cd /a; cd /b; cd /c; cd /d; cd /e; cd \"$OLDPWD\"; cd sub && ./in.sh", A),
    ("gh api graphql -F query=@q.graphql", P), ("gh api graphql --input - < q.graphql", P),
    ("gh api graphql --input 'my q.graphql'", P), ("gh api graphql -f query=\"$(cat 'my q.graphql')\"", P),
    ("gh api graphql -f query=\"$(cat \"q.graphql\")\"", P), ("bash do.sh; echo true > do.sh", A),
    ("; ".join(f"echo 'echo {n}' > n{n}.sh; bash n{n}.sh" for n in range(25)) + "; bash do.sh", A),
    ("; ".join(f"echo 'echo {n}' > n{n}.sh; bash n{n}.sh" for n in range(25)) + "; bash words.sh", None),
    ("cp do.sh b.sh; bash b.sh", A), ("{ cat do.sh > b.sh; }; bash b.sh", A), ("for f in loop.sh do.sh; do bash $f; done", A),
    ("shellcheck -s bash do.sh", None), ("grep -c bash do.sh", None), ("./tool 'gh pr merge 5 --admin'", None),
    ("grep -n eval ./tests.py", None), ("grep -n bash notes.md", None),
    ("./x.py", None), ("cat do.sh", None), ("shellcheck do.sh", None), ("bash loop.sh", None), ("bash -n do.sh", None),
])
def test_files_a_command_runs_are_read(tmp_path, command, reason):
    (tmp_path / "sub").mkdir()
    for name, text in (("do.sh", "#!/usr/bin/env bash\nset -e\ngh pr merge 5 --admin\n"),
                       ("sub/in.sh", "gh pr merge 5 --admin"), ("q.graphql", M), ("my q.graphql", M), ("loop.sh", "bash loop.sh"),
                       ("tests.py", "gh pr merge 5 --admin\n"), ("notes.md", "gh pr merge 5 --admin\n"),
                       ("words", "gh pr merge 5 --admin\n"), ("tool", "\0"),
                       ("x.py", "#!/usr/bin/env python3\n# gh pr merge 5 --admin\n")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("command,reason", [
    ("cd sub && bash do.sh", A), ("bash do.sh; cd sub; bash do.sh", A), ("cd sub && ./do.sh", A), ("bash do.sh", None),
    ("cd sub && gh api graphql -F query=@q.graphql", P), ("cd sub && cat do.sh | bash", A),
    # More folders than the guard follows: what the command names decides.
    ("echo 'gh pr merge 5 --admin' > a/b/c/d/e/do.sh; cd a; cd b; cd c; cd d; cd e; bash do.sh", A),
    ("cd a; cd b; cd c; cd d; cd e; bash do.sh", None),
])
def test_the_same_file_name_in_two_folders(tmp_path, command, reason):
    (tmp_path / "sub").mkdir()
    for name, text in (("do.sh", "echo ok\n"), ("sub/do.sh", "gh pr merge 5 --admin\n"),
                       ("q.graphql", "{ viewer { login } }"), ("sub/q.graphql", M)):
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("command,reason", [
    ("bash deploy.txt", A), ("source deploy.txt", A), (". ./deploy.txt", A), ("sh -x deploy.txt", A), ("bash tool.py", A),
    ("timeout 60 bash deploy.txt", A), ("sudo -u name bash deploy.txt", A), ("highlight -S bash deploy.txt; bash deploy.txt", A),
    ("bash fine.txt", None), ("source fine.txt", None), ("./tool.py", None), ("highlight -S bash deploy.txt", None),
])
def test_a_file_given_to_a_shell_is_a_script_whatever_its_name(tmp_path, command, reason):
    for name, text in (("deploy.txt", "gh pr merge 5 --admin\n"), ("fine.txt", "gh pr merge 5 --auto\n"),
                       ("tool.py", "#!/usr/bin/env python3\ngh pr merge 5 --admin\n")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason


FOLDER, CLEAN = "[ x ] && D=sub || D=other; ", "[ x ] && D=other || D=third; "
TARGET, COPY, MUTATION = ("[ x ] && OUT=a.sh || OUT=b.sh; ", "[ x ] && S=bad.sh || S=ok.sh; ", "[ x ] && Q=bad.graphql || Q=ok.graphql; ")


@pytest.mark.parametrize("command,reason", [
    (FOLDER + "cd \"$D\"; bash run.sh", A), ("[ x ] && D=other || D=sub; cd $D; bash run.sh", A),
    ("if x; then D=sub; else D=other; fi; (pushd \"$PWD/$D\" && ./run.sh)", A), (FOLDER + "P=\"./$D\"; cd \"$P\"; bash run.sh", A),
    (FOLDER + "for f in \"$D/run.sh\"; do bash \"$f\"; done", A), (FOLDER + "echo 'cd \"$D\"; bash run.sh' > go.sh; . ./go.sh", A),
    (TARGET + "echo 'gh pr merge 5 --admin' > \"$OUT\"; bash a.sh", A), (TARGET + "echo 'gh pr merge 5 --admin' >> \"$PWD/$OUT\"; bash a.sh", A),
    (TARGET + "echo 'gh pr merge 5 --admin' | tee \"$OUT\"; bash a.sh", A), (TARGET + "cp bad.sh \"$OUT\"; bash a.sh", A),
    (TARGET + "cat > \"$OUT\" <<'EOF'\ngh pr merge 5 --admin\nEOF\nbash a.sh", A),
    ("[ x ] && F=--admin || F=--auto; echo \"gh pr merge 5 $F\" | tee run.sh; bash run.sh", A),
    ("[ x ] && F=--admin || F=--auto; T=\"gh pr merge 5 $F\"; echo 'set -e' > run.sh; echo \"$T\" >> run.sh; bash run.sh", A),
    ("F=--admin; echo \"gh pr merge 5 $F\" > run.sh; F=run.sh; bash \"$F\"; F=ok.sh", A),  # the text has one value, the name another
    (COPY + "cp \"$S\" run.sh; bash run.sh", A), (COPY + "cat < \"$S\" > run.sh; bash run.sh", A),
    (COPY + "cat \"$S\" > run.sh; bash run.sh" + "; echo ok > run.sh" * 25, A),  # more versions than the guard keeps
    (MUTATION + "cat \"$Q\" > q; gh api graphql -F query=@q", P),
    (CLEAN + "cd \"$D\"; bash run.sh; git commit -m 'no gh pr merge --admin'", None), (FOLDER + "cd \"$D\"; bash ../ok.sh", None),
    (TARGET + "echo 'gh pr merge 5 --auto' > \"$OUT\"; bash a.sh; git commit -m 'no gh pr merge --admin'", None),
    (TARGET + "cp bad.sh \"$OUT\"; bash ok.sh", None), (COPY + "cp \"$S\" run.sh; bash ok.sh", None),
])
def test_every_value_of_a_variable_leads_to_a_folder_a_file_and_a_text(tmp_path, command, reason):
    for name, text in (("sub/run.sh", "gh pr merge 5 --admin\n"), ("other/run.sh", "echo ok\n"), ("third/run.sh", "echo ok\n"),
                       ("a.sh", "echo ok\n"), ("b.sh", "echo ok\n"), ("bad.sh", "gh pr merge 5 --admin\n"),
                       ("ok.sh", "gh pr merge 5 --auto\n"), ("bad.graphql", M), ("ok.graphql", "{ viewer { login } }")):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("command,reason", [
    # An append changes the end of a file, and a command before it ran the file as it was.
    ("bash bare.sh; echo '=false' >> bare.sh", A), ("bash open.sh; echo '--help' >> open.sh", A),
    ("printf ' --admin' >> plain.sh; bash plain.sh", A), ("echo '=false' >> bare.sh", None),
    # A script sets what an earlier command uses when that one runs again.
    ("F=--auto; . run.sh; . set.sh; . run.sh", A), ("F=--auto; for i in 1 2; do . run.sh; . set.sh; done", A),
    ("F=--auto; for i in 1 2; do gh pr merge 5 \"$F\"; . set.sh; done", A),
    ("F=--auto; for i in 1 2; do . run.sh; . two.sh; done", A),
    ("for i in 1 2; do bash do.sh; . folder.sh; done", A), ("for i in 1 2; do bash do.sh; . write.sh; done", A),
    (". name.sh; cat > \"$OUT\" <<'EOF'\ngh pr merge 5 --admin\nEOF\nbash \"$OUT\"", A),
    ("F=--auto; . run.sh; . squash.sh; . run.sh", None),
    # Nothing new is learnt from a script that calls itself or changes its folder.
    ("bash self.sh; git commit -m 'no gh pr merge --admin'", None),
])
def test_everything_a_script_tells_counts_for_a_command_that_runs_again(tmp_path, monkeypatch, command, reason):
    (tmp_path / "sub").mkdir()
    for name, text in (("bare.sh", "gh pr merge 5 --admin"), ("open.sh", "gh pr merge 5 --admin \\\n"), ("plain.sh", "gh pr merge 5"),
                       ("run.sh", "gh pr merge 5 \"$F\"\n"), ("set.sh", "F=--admin\n"), ("two.sh", ". set.sh\n"),
                       ("squash.sh", "F=--squash\n"), ("do.sh", "echo ok\n"), ("sub/do.sh", "gh pr merge 5 --admin\n"),
                       ("folder.sh", "cd sub\n"), ("write.sh", "echo 'gh pr merge 5 --admin' > do.sh\n"), ("name.sh", "OUT=do.sh\n"),
                       ("self.sh", "D=$(dirname \"$0\")\ncd \"$D/..\"\ncd sub\nX=1\necho a > \"$X\"\necho b >> \"$X\"\n. ./self.sh\n")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason
    if "run.sh; . set.sh" in command:  # with no pass left the names in what was read decide
        monkeypatch.setattr(guard, "MAX_PASSES", 1)
        assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("command,reason", [
    ("for i in 1 2; do cd a; bash run.sh; done", A), ("S=$PWD; for i in 1 2; do . \"$S/step.sh\"; bash run.sh; done", A),
    ("for i in 1 2 3; do bash c/run.sh; cd a; cd ..; cd b; done", A),
    ("mkdir -p new/new; cp a/a/run.sh new/new/run.sh; for i in 1 2; do cd new; bash run.sh; done", A),
    # Where no further folder is, or none with a bypass, the text alone does not decide.
    ("for i in 1 2; do cd b; bash run.sh; done; git commit -m 'no gh pr merge --admin'", None),
    ("while x; do cd ..; done; git commit -m 'no gh pr merge --admin'", None),
])
def test_a_cd_that_runs_again_leads_on(tmp_path, command, reason):
    for name, text in (("run.sh", "echo ok\n"), ("step.sh", "cd a\n"), ("a/run.sh", "echo ok\n"), ("b/run.sh", "echo ok\n"),
                       ("a/a/run.sh", "gh pr merge 5 --admin\n"), ("b/b/c/run.sh", "gh pr merge 5 --admin\n")):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert refusal(command, tmp_path) == reason


def test_following_every_cd_is_bounded(tmp_path, monkeypatch):
    (tmp_path / "a/a").mkdir(parents=True)
    (tmp_path / "a/run.sh").write_text("gh pr merge 5 --admin\n", encoding="utf-8")
    monkeypatch.setattr(guard, "MAX_SECONDS", 600)
    judge = guard.Guard(str(tmp_path))
    judge.deadline -= 900  # late: each `cd` is still followed, but none again
    assert judge.check("cd a; bash run.sh") == A and len(judge.folders) == 2
    judge = guard.Guard(str(tmp_path))
    judge.deadline -= 1300  # past twice the time nothing more is kept, and the text alone decides
    assert judge.check("cd a; echo ok > new.sh; bash run.sh") is None and judge.partial
    assert len(judge.folders) == 1 and not judge.written
    monkeypatch.setattr(guard, "MAX_FILLS", 100)
    judge, asked = guard.Guard(str(tmp_path)), []
    judge.full = lambda folder, path: asked.append(path) or guard.Guard.full(folder, path)
    assert judge.check("cd x; " * 300) is None
    assert judge.partial and len(asked) <= 100


def test_a_script_with_too_many_variables_is_judged_by_what_it_names(tmp_path):
    many = "".join(f"V{n}=\"{f'$V{n + 1}' * 50}\"; " for n in range(9)) + "V9=1; gh x \"$V0\"\n"
    (tmp_path / "do.sh").write_text(many + "gh pr merge 5 --merge \"$V0\" --admin\n", encoding="utf-8")
    (tmp_path / "ok.sh").write_text(many + "gh pr merge 5 --merge \"$V0\"\n", encoding="utf-8")
    assert refusal("bash do.sh", tmp_path) == A
    assert refusal("bash ok.sh", tmp_path) is None


DOUBLING = "X=1; Y=2; " + "bash -c \"X='$X $X $Y'; Y='$Y $X'; gh x $X $Y\"; " * 40
LONG = "V=1; V=2; gh x \"$V\" " + "x " * 30000 + "; "  # spends the budget for trying values


def chain(value, length):
    """V0=value; V1=$V0; V2=$V1; ..."""
    return f"V0={value}; " + "".join(f"V{n + 1}=$V{n}; " for n in range(length))


def two_values(flag, count):
    """A merge whose words are `count` variables of two values and then the flag, overwritten later."""
    return ("".join(f"A{n}=x; A{n}=y; " for n in range(count)) + f"F={flag}; F=--squash; gh pr merge 5 "
            + " ".join(f'"$A{n}"' for n in range(count)) + ' "$F"')


@pytest.mark.parametrize("command,reason", [
    (LONG + "F=--admin; F=--auto; gh pr merge 5 \"$F\"", A),
    (LONG + "F=--squash; F=--auto; gh pr merge 5 \"$F\"", None),
    (LONG + "bash do.sh", A), (LONG + "bash ok.sh", None),
    ("F=--admin; gh pr merge 5 \"$F\"; " + "".join(f"F=x{n}; " for n in range(60)), A),
    ("F=--auto; gh pr merge 5 \"$F\"; " + "".join(f"F=x{n}; " for n in range(60)), None),
    ("F=--admin; . flag.sh; " + "".join(f"F=x{n}; " for n in range(60)), A),
    ("F=--auto; . flag.sh; " + "".join(f"F=x{n}; " for n in range(60)), None),
    ("eval " * 7 + "gh pr merge 5 --admin", A), ("eval " * 7 + "gh pr merge 5 --auto", None),
    ("xargs " + "gh x " * 25 + "gh pr merge 5 --admin", A),
    (chain("--admin", 4) + "gh pr merge 5 $V4", A), (chain("--admin", 4) + "gh pr merge 5 \"$V4\"", A),
    (chain("--auto", 4) + "gh pr merge 5 $V4", None),
    (two_values("--admin", 22), A), (two_values("--auto", 22), None),
    # In a text the address of a request is not the last thing.
    ("eval " * 7 + "curl -X PUT https://api.github.com/repos/o/r/pulls/5/merge ; bash -c ':'", P),
    ("eval " * 7 + "gh api -X PUT repos/o/r/pulls/5/merge -f merge_method=squash", P),
    ("eval " * 7 + "'gh api -X PUT \"repos/o/r/pulls/5/merge\" --silent'", P),
    ("eval " * 7 + "gh api -X DELETE repos/o/r/branches/main/protection --silent", R),
    ("eval " * 7 + "curl -XDELETE https://api.github.com/repos/o/r/rulesets/1 -H x", R),
    ("eval " * 7 + "gh api -X delete repos/o/r/rulesets/1", R),
    ("eval " * 7 + "gh api repos/o/r/rulesets/1 --jq .name", None),
    ("eval " * 7 + "gh api repos/o/r/branches/main/protection --jq .url", None),
    ("eval " * 7 + "cat docs/pulls/a/merge-guard.md docs/pulls/a/merge.md", None),
    ("F=--admin; " + "".join(f"F=v{n}; echo \"$F {'word ' * 300}\"; " for n in range(40)) + "gh pr merge 5 \"$F\"", A),
    # A folder, a target and a text with more values than the guard tries.
    (LONG + "D=sub; D=other; echo 'gh pr merge 5 --admin' > \"$D/x.sh\"; echo ok > sub/x.sh; cd \"$D\"; bash x.sh", A),
    (LONG + "D=sub; D=other; echo 'gh pr merge 5 --auto' > \"$D/x.sh\"; echo ok > sub/x.sh; cd \"$D\"; bash x.sh", None),
    ("".join(f"A{n}=x; A{n}=y; " for n in range(6)) + "F=--admin; F=--auto; echo \"gh pr merge 5 $A0$A1$A2$A3$A4$A5 $F\" > x.sh; bash x.sh", A),
    ("".join(f"A{n}=x; A{n}=y; " for n in range(6)) + "F=--squash; F=--auto; echo \"gh pr merge 5 $A0$A1$A2$A3$A4$A5 $F\" > x.sh; bash x.sh", None),
])
def test_past_a_limit_what_the_text_names_decides(tmp_path, command, reason):
    (tmp_path / "do.sh").write_text("F=--admin; F=--auto; gh pr merge 5 --merge \"$F\"\n", encoding="utf-8")
    (tmp_path / "flag.sh").write_text("gh pr merge 5 --merge \"$F\"\n", encoding="utf-8")
    (tmp_path / "ok.sh").write_text("F=--squash; F=--auto; gh pr merge 5 --merge \"$F\"\n", encoding="utf-8")
    assert refusal(command, tmp_path) == reason


@pytest.mark.parametrize("form", [
    "{ %s\n}", "(%s\n)", "if x; then %s\nfi", "if x; then y; else %s\nfi", "for i in 1 2; do %s\ndone", "while x; do %s\ndone",
    "x && { %s\n}", "case x in y) %s\n;; esac", "f() { %s\n}; f", "! { %s\n}", "time { %s\n}", "x=$(%s\n)", "# it's\n%s", "x; %s"])
def test_a_shell_construct_around_a_command_changes_nothing(tmp_path, form):
    unfinished = {"'", "$(", "`", "<<EOF", "a=(", "((", "${", "\\", ")"}
    assert [command for reason, command in DENY + UNREAD if refusal(form.replace("%s", command), tmp_path) != reason] == []
    assert [command for command in PASS if command not in unfinished and refusal(form.replace("%s", command), tmp_path)] == []


@pytest.mark.parametrize("limit,least", [("MAX_DEPTH", 0), ("MAX_NESTED", 0), ("MAX_LOOKUPS", 1), ("MAX_CHOICES", 1),
                                         ("MAX_WORK", 0), ("MAX_VALUES", 1), ("MAX_FILLS", 0), ("MAX_READ", 0),
                                         ("MAX_PASSES", 1), ("MAX_SECONDS", 0), ("MAX_WORDS", 0)])
def test_no_limit_leaves_something_out_in_silence(tmp_path, monkeypatch, limit, least):
    """What a limit leaves out is judged by its text, so the least limit loses no refusal either."""
    monkeypatch.setattr(guard, limit, least)
    assert [command for _, command in DENY + UNREAD if refusal(command, tmp_path) is None] == []


def test_the_work_is_bounded_by_characters_and_by_time(tmp_path, monkeypatch):
    """A client runs the command when its hook takes too long, so the time is a limit like the others."""
    monkeypatch.setattr(guard, "MAX_SECONDS", 600)
    judge = guard.Guard(str(tmp_path))
    assert judge.check(DOUBLING) is None
    assert judge.fills > guard.MAX_FILLS and judge.size <= guard.MAX_READ + len(DOUBLING)
    judge = guard.Guard(str(tmp_path))
    assert judge.check("V=1; V=2; " + 'echo "$V" > "$V.sh"; bash "$V.sh"; ' * 2000) is None
    assert judge.partial and judge.work <= guard.MAX_WORK + 1000  # spent once, no more values are tried
    monkeypatch.setattr(guard, "MAX_SECONDS", 0)
    judge = guard.Guard(str(tmp_path))
    assert judge.check("X=1; gh x $X") is None and judge.partial
    monkeypatch.setattr(guard, "MAX_SECONDS", 600)
    monkeypatch.setattr(guard, "MAX_READ", 0)  # the command itself is always read
    assert refusal("gh pr merge 5 --ad'min'", tmp_path) == A


@pytest.mark.parametrize("text", ["gh x; " * 20000, "gh x " * 20000, "echo \"" + "a " * 60000 + "\"", "x=$(" + "gh x; " * 20000 + ")",
                                  "echo \"$(" + "gh x; " * 20000 + ")\"", "cat <<E\n" + "a $(gh x)\n" * 12000 + "E\n"])
def test_reading_looks_at_the_clock(monkeypatch, text):
    over, places, looks = guard.Reader.over, [], []
    monkeypatch.setattr(guard.Reader, "over", lambda self, i: places.append(i) or over(self, i))
    guard.Reader(text, lambda: bool(looks.append(1))).read(0, "")
    assert max(places) > len(text) - 100
    assert -1 <= len(looks) - len(text) // guard.CLOCK_STEP <= 1
    places.clear()
    guard.Reader(text, lambda: True).read(0, "")
    assert max(places) < guard.CLOCK_STEP + 100


@pytest.mark.parametrize("text", ["gh x; " * 20000, "gh x " * 20000 + "; "])
def test_a_text_too_long_to_read_in_time_is_judged_by_what_it_names(tmp_path, monkeypatch, text):
    monkeypatch.setattr(guard, "MAX_SECONDS", 600)
    for end, reason in (("gh pr merge 5 --admin", A), ("gh pr merge 5 --auto", None)):
        judge = guard.Guard(str(tmp_path))
        judge.deadline -= 1300
        assert judge.check(text + end) == reason and judge.partial
        assert sum(len(command.words) for command in judge.texts[text + end]) < 6000
    judge = guard.Guard(str(tmp_path))
    judge.deadline -= 900  # the time for trying values is over, not the time for reading
    assert judge.check(text + "gh pr merge 5 --ad'min'") == A


def test_the_words_past_the_limit_are_judged_by_what_they_name(tmp_path):
    words = "x " * guard.MAX_WORDS
    assert refusal("xargs " + words + "gh pr merge 5 --admin", tmp_path) == A
    assert refusal("xargs " + words + "gh pr merge 5 --auto", tmp_path) is None
    judge = guard.Guard(str(tmp_path))
    assert judge.expand(["x"] * (guard.MAX_WORDS + 5)) == ["x"] * guard.MAX_WORDS and judge.partial


def test_a_short_command_that_unfolds_into_many_words_is_judged_by_what_it_names(tmp_path):
    arrays = "A=(" + "a " * 49 + "); B=(" + "\"${A[@]}\" " * 12 + "); " + "gh " * 20 + "\"${B[@]}\" " * 760
    assert refusal(arrays + "gh pr merge 5 --admin", tmp_path) == A
    assert refusal(arrays + "gh pr merge 5 --auto", tmp_path) is None
    judge = guard.Guard(str(tmp_path))
    judge.assign("A", "a " * 50)
    assert judge.expand(["$A"] * (guard.MAX_WORDS // 50)) == ["a"] * guard.MAX_WORDS and not judge.partial
    enough, judge.fills = judge.fills, 0
    assert judge.expand(["$A"] * 5000) == ["a"] * guard.MAX_WORDS and judge.partial
    assert judge.fills <= enough + 2  # the rest is not looked up


@pytest.mark.parametrize("spent,reason,partial,passes", [(0, None, False, 2), (900, None, True, 1), (1300, None, True, 1),
                                                         (0, A, False, 1), (900, A, True, 1)])
def test_judging_ends_before_the_client_stops_waiting(tmp_path, monkeypatch, spent, reason, partial, passes):
    """Past the time a script is still judged, because a busy machine can use it all up; past twice the time no more."""
    monkeypatch.setattr(guard, "MAX_SECONDS", 600)
    (tmp_path / "set.sh").write_text("F=--squash\n", encoding="utf-8")
    (tmp_path / "run.sh").write_text("gh pr merge 5 --admin\n", encoding="utf-8")
    judge, looks = guard.Guard(str(tmp_path)), []
    judge.deadline -= spent
    look = judge.look
    judge.look = lambda text, depth=0: looks.append(depth) or look(text, depth)
    assert judge.check(". set.sh" if reason is None and spent < 1200 else "bash run.sh") == reason
    assert (judge.partial, looks.count(0)) == (partial, passes)


@pytest.mark.parametrize("command,reason", [
    ("bash run.sh", A), ("cat run.sh > new.sh; bash new.sh", A), ("cp run.sh new.sh; bash new.sh", A),
    ("cat run.sh > new.sh; echo ok >> new.sh; bash new.sh", A), ("echo ok > new.sh; cat run.sh >> new.sh; bash new.sh", A),
    ("cat query > new.sh; gh api graphql --input new.sh", P), ("echo 'gh pr merge 5 --admin' > new.sh; bash new.sh", A),
    # A script tells later what the first of them held.
    ("for i in 1 2; do cat ok.sh > new.sh; bash new.sh; . copy.sh; done", A),
    ("for i in 1 2; do cat \"$F\" > new.sh; bash new.sh; . name.sh; done", A),
    ("bash ok.sh; cat ok.sh > new.sh; bash new.sh", None), ("cat run.sh > new.sh", None),
])
def test_a_file_written_too_often_keeps_what_only_the_disk_tells(tmp_path, command, reason):
    """The command does not say what the versions past the limit hold."""
    for name, text in (("run.sh", "gh pr merge 5 --admin\n"), ("ok.sh", "gh pr merge 5 --auto\n"), ("query", json.dumps({"query": M})),
                       ("copy.sh", "cp run.sh ok.sh\n"), ("name.sh", "F=run.sh\n")):
        (tmp_path / name).write_text(text, encoding="utf-8")
    again = "".join(f"; echo ok > {name}.sh" for name in ("run", "ok", "new") for _ in range(guard.MAX_LOOKUPS + 5))
    assert refusal(command + again, tmp_path) == reason


def test_a_continued_powershell_line_is_one_command():
    payload = {"tool_name": "PowerShell", "tool_input": {"command": "gh pr merge 5 `\r\n  --admin"}}
    assert guard.refusal(payload) == A


def test_the_reasons_forbid_another_route_and_an_offer_to_the_user():
    for reason in (A, P, R):
        assert "Do not look for another route" in reason and "do not offer" in reason


def test_a_defect_in_the_reader_does_not_open_the_gate(monkeypatch):
    monkeypatch.setattr(guard.Guard, "look", lambda *_: 1 / 0)
    assert refusal("gh pr merge 5 --admin") == A
    assert refusal("gh api -X PUT repos/o/r/pulls/5/merge") == P
    assert refusal("gh api -X DELETE repos/o/r/rulesets/1") == R
    assert refusal("gh api repos/o/r/rulesets/1") is None


@pytest.mark.parametrize("command", ["gh x " * 20000, "curl https://api.github.com/x " * 5000, "bash x.sh; " * 3000,
                                     "x 'y' \"$(z)\" " * 20000, "$(" * 5000,
                                     "O=()\n" + "O=(\"${O[@]}\" --x)\n" * 40 + "./configure \"${O[@]}\"",
                                     "".join(f"V=a{n}; W=\"$V$V\"; gh x \"$V\" \"$W\" $W\n" for n in range(2000)),
                                     "".join(f"V{n}=\"{f'$V{n + 1}' * 50}\"; " for n in range(9)) + "V9=1; gh x \"$V0\"",
                                     "echo x >> f.sh; bash f.sh; " * 2000,
                                     "".join(f"cat f{n} >> f{n + 1}; cat f{n} >> f{n + 1}; " for n in range(30)) + "echo x > f0; bash f30.sh; bash f30",
                                     "V=1; V=2; gh x \"$V\" " + "x " * 30000 + "; " + "gh api repos/o/r/pulls/5/files\n" * 20000,
                                     # A long script that grows, and runs again after each change.
                                     "".join("cat >> f.sh <<'E'\n" + "gh x 'y' \"$V\" " * 1500 + "\nE\nbash f.sh\n" for n in range(19)) + "bash f.sh\n" * 300,
                                     # Values that double.
                                     DOUBLING,
                                     # Folders, files and texts that are named by variables of several values.
                                     "".join(f"V=a{n}; " for n in range(50)) + 'cd "$V"; echo "gh x $V" > "$V.sh"; bash "$V.sh"; ' * 3000,
                                     "".join(f'V{n}=a{n}; V{n}=b{n}; cd "$V{n}"; echo "gh x $V{n}" > "$V{n}.sh"; bash "$V{n}.sh"; ' for n in range(1500)),
                                     # A long command, or many, with a variable of forty values.
                                     "".join(f"V=a{n}; " for n in range(40)) + "gh x \"$V\" " + "gh x " * 20000,
                                     "".join(f"V=a{n}; " for n in range(40)) + ("echo \"gh x $V " + "word " * 2000 + "\" | bash\n") * 50])
def test_long_commands_stay_within_the_hook_timeout(command, tmp_path):
    result = run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}}, timeout=5)
    assert (result.returncode, result.stdout) == (0, "")


def run(payload, *arguments, timeout=30):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *arguments], input=text, capture_output=True,
                          text=True, encoding="utf-8", timeout=timeout)


@pytest.mark.parametrize("payload", [
    {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "gh pr merge 5 --admin"}},
    {"hook_event_name": "PreToolUse", "tool_name": "mcp__github__merge_pull_request", "tool_input": {"pullNumber": 5}},
])
def test_answer_for_claude_code_and_codex(payload):
    result = run(payload)
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert result.returncode == 0 and output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny" and output["permissionDecisionReason"] in (A, P)


@pytest.mark.parametrize("payload,reason", [
    ({"hook_event_name": "beforeShellExecution", "command": "gh pr merge 5 --admin", "cwd": ""}, A),
    ({"hook_event_name": "beforeMCPExecution", "tool_name": "merge_pull_request", "tool_input": "{}"}, P),
])
@pytest.mark.parametrize("mark", ["", "\ufeff"])  # Cursor on Windows may start its payload with a byte order mark
def test_answer_for_cursor(payload, reason, mark):
    result = run(mark + json.dumps(payload), "--client", "cursor")
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"permission": "deny", "user_message": reason, "agent_message": reason}


@pytest.mark.parametrize("payload", ["not json", "[" * 200000, "[]", "{}", {"tool_name": "Read", "tool_input": {"file_path": "/x"}},
                                     {"tool_name": "Bash", "tool_input": {"command": "git status"}},
                                     {"hook_event_name": "beforeMCPExecution", "tool_name": "x", "command": "gh"}])
def test_everything_else_is_silent(payload):
    result = run(payload)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
