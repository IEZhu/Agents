"""Wording pins for skill-chat-reaction-feedback.

The skill is served to models as instructions, so its wording is its behaviour.
The standard tier renders only the ``compiled`` line and the other tiers render
the body, so the body, the compiled line, the Host requirements and the Actions
have to say the same: each test pins one rule in every place that states it.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from src.utils.prompt_loader import split_frontmatter

SKILL = Path(__file__).resolve().parents[1] / "skills" / "skill-chat-reaction-feedback.mdc"


def _skill() -> tuple[str, str]:
    """The compiled line and the body, as the loader splits them."""
    frontmatter, body = split_frontmatter(SKILL.read_text(encoding="utf-8"))
    return " ".join(yaml.safe_load(frontmatter)["compiled"].split()), body


def _line(body: str, start: str) -> str:
    """The one body line that starts with ``start``."""
    lines = [" ".join(line.split()) for line in body.splitlines() if line.startswith(start)]
    assert len(lines) == 1, f"expected one line starting with {start!r}, found {len(lines)}"
    return lines[0]


def _section(body: str, heading: str) -> str:
    """The lines under ``heading`` up to the next heading."""
    lines = body.splitlines()
    start = lines.index(heading) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
    return " ".join(" ".join(lines[start:end]).split())


def test_each_recheck_outcome_goes_out_at_most_once_per_version():
    # The cap bounded the check, not the reply: a later reaction reused the result
    # and could send the same correction, line or question again.
    compiled, body = _skill()
    once = "each outcome goes out at most once per version"
    assert (once + ": a later reaction reuses that result and sends nothing already sent"
            in _line(body, "- **Re-check:**"))
    assert ("each outcome sent at most once per version (a later reaction reuses the result "
            "and sends nothing already sent)" in compiled)
    assert (once + " (a later reaction reuses the result and sends nothing already sent)"
            in _line(body, "- `recheck(message)`:"))


def test_the_host_keeps_what_each_version_was_sent():
    # The agent acts on each update it is given, so the host carries what was already sent and
    # the re-check result: a re-check that sent nothing, such as a bystander's with no flaw found,
    # leaves no follow-up that could say the version was already re-checked.
    compiled, body = _skill()
    host = _section(body, "### Host requirements (Telegram Bot API)")
    assert ("Keep, per message version, whether it was re-checked, the result and the "
            "follow-ups sent, or pass the agent's earlier follow-ups and the re-check result "
            "on that message with the update" in host)
    assert ("without that record a later reaction would repeat the re-check or a follow-up "
            "already sent" in host)
    assert ("keeps per message version whether it was re-checked, the result and the "
            "follow-ups sent, or passes the agent's earlier follow-ups and the re-check result "
            "on that message with the update" in compiled)


def test_confusion_and_a_surprising_figure_recheck_on_the_same_conditions_everywhere():
    # on_confusion() re-checked any doubt on a claim and on_context_dependent() any surprising
    # figure, whatever the emoji: wider than the body and the compiled line.
    compiled, body = _skill()
    doubt, figure = "🤨 or 🤔 on a factual claim", "😱 or 🤯 on a surprising figure"
    assert doubt + " reads as doubt: re-check the claim" in _line(body, "- **Confusion:**")
    assert figure + ": re-check that figure" in _line(body, "- **Context-dependent:**")
    assert "(" + doubt + ": re-check instead)" in compiled
    assert figure + ": re-check)" in compiled
    for action, condition in (("- `on_confusion(message)`:", doubt),
                              ("- `on_context_dependent(message)`:", figure)):
        line = _line(body, action)
        assert line.count("`recheck(message)`") == 1, line
        assert condition + ": `recheck(message)`" in line


def test_only_the_asker_gets_the_confirming_line_and_the_question():
    # A bystander's reaction may start the single re-check, but only a flaw earns them a
    # reply: the confirming or skipped line and the question answer the asker.
    compiled, body = _skill()
    to_asker = "when the reactor is the asker, one line to them that"
    rejection = _line(body, "- **Rejection:**")
    assert "When the reactor is the asker, follow a confirming line with one short question" in rejection
    assert "a bystander gets neither" in rejection
    recheck = _line(body, "- **Re-check:**")
    assert "No flaw found: " + to_asker + " the re-check confirmed the claim" in recheck
    assert "A skipped check confirms nothing: " + to_asker + " the claim was not re-checked" in recheck
    assert "A bystander gets nothing unless a flaw turns up" in recheck
    assert ("re-check, and when the reactor is the asker, after a confirming line one short "
            "question to them" in compiled)
    assert "no flaw: " + to_asker + " the re-check confirmed it" in compiled
    assert "skipped: " + to_asker + " it was not re-checked" in compiled
    assert ("when the reactor is the asker, after a confirming line one short question to them"
            in _line(body, "- `on_rejection(message)`:"))
    action = _line(body, "- `recheck(message)`:")
    assert "with no flaw found, " + to_asker + " the re-check confirmed it" in action
    assert "with the check skipped, " + to_asker + " it was not re-checked" in action
    # No unconditioned line to the asker is left anywhere.
    assert "one line to the asker" not in compiled + body
    assert "the asker gets one line" not in body
