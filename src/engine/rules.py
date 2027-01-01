"""Always-on universal rules layer.

Rules apply to every agent without exception. Anything per-agent belongs in
``skills/``, listed in the agent's ``core_skills``/``preferred_skills``/
``capable_skills`` frontmatter. The architectural invariant is enforced in ``load_all_rules`` —
any rule with ``applies_to`` or ``exclude_agents`` fields is rejected and logged.

``get_rules()`` returns every rule sorted by ``priority`` (lower first), then
``name``; ``format_rules_for_prompt()`` renders them as markdown, the laws under
``## Laws`` and the rest under ``## Rules (always-on)``. There is no semantic retrieval. Two
paths use it:

- Protocol 2 persona bundles (``persona_bundle.build_persona_bundle``) call
  ``get_rules(fresh=True, strict=True)`` on every bundle build and return the
  block as a separate ``rules_block``. This bypasses the cache and re-reads the
  files, so edited rules reach the next bundle without a restart. An invalid
  rule, a duplicate ``name`` or an empty set raises, and the activation returns
  ``ERROR``. The shared daemon runs the same strict load during warmup.
- The per-query ``server._load_and_enrich``/``enrich_agent_prompt`` path (used
  by the evaluation harnesses) calls the lenient ``get_rules()`` and puts the
  block first in the dynamic context in ``enrichment.py``. It skips an invalid
  file with a logged error and memoizes the loaded set in a process-local cache
  until ``invalidate_cache()`` is called (e.g. by tests).

``config.MANDATORY_RULES`` (the laws: ``human-decides``, then ``laiws``) come first in every result
of ``get_rules()`` and ``load_selected_rules()``: no switch, setting, client profile or
exact list described below leaves them out. Their file also carries the SHA-256 of its own
text (``text_checksum``), and a text it does not stand for makes the file invalid, so another
text cannot pass under the name. When the file is missing or invalid, every strict load
raises, so no persona bundle or worker package is issued without them; the lenient load logs
an error.

``RULES_ENABLED=0`` makes ``get_rules()`` return the mandatory rules alone on both paths.
Persona bundles also honor the per-rule switches of the web UI and include
enabled cached URL subscriptions (``get_rules(apply_toggles=True)``); the
per-query evaluation path ignores both. Subscription reads never fetch a URL.
Under the headless client profile the same switch path also leaves out
``HEADLESS_OMITTED_RULES``, the rules a one-shot run cannot act on. That is a
property of the run, not of an agent, so every agent still gets the same set.
"""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import re
from dataclasses import dataclass, replace
from typing import List, Optional

import yaml

from src import component_toggles
from src.engine import config
from src.engine.config import MANDATORY_RULES, RULES_DIR, RULES_ENABLED
from src.utils.prompt_loader import process_imports, resolve_path, split_frontmatter

logger = logging.getLogger(__name__)


_FORBIDDEN_FIELDS = ("applies_to", "exclude_agents")

# Rules a headless one-shot run cannot act on (#734): it has no chat title to keep
# aligned (thread-status) and no peer sessions to coordinate with
# (agent-cooperation). Under ``config.headless_profile()`` the persona bundle
# treats them like rules switched off in the web UI.
HEADLESS_OMITTED_RULES = frozenset({"agent-cooperation", "thread-status"})

# Strip a single leading H1 heading from rule bodies when rendering.
# Each rule body is wrapped under a "### Rule: <name>" or "### Law: <name>" subheader inside the
# enrichment prompt; an authoring H1 inside the body would create mixed
# heading levels (### then # then text), which breaks markdown semantics.
# The rule's name is already shown in the per-rule header, so the H1 is
# always redundant and safe to drop.
#
# `[ \t]+` (horizontal whitespace only) — NOT `\s+` — so a rule body that
# happens to start with a bare `#` followed by a newline doesn't have its
# first content line consumed along with the (non-existent) heading text.
_LEADING_H1_RE = re.compile(r"^#[ \t]+[^\n]*\n+")


@dataclass(frozen=True)
class Rule:
    name: str
    description: str
    priority: int
    category: str
    body: str
    filename: str = ""


_cache: Optional[List[Rule]] = None


def rule_order(rule: Rule) -> tuple[bool, int, str]:
    """The sort key of every rules list: the mandatory rules, then ``priority``, then ``name``.

    A user rule may carry priority 0 as well; it still follows the mandatory ones.
    """
    return (rule.name not in MANDATORY_RULES, rule.priority, rule.name)


def text_checksum(description: str, body: str) -> str:
    """The SHA-256 of what a model reads of a rule file: its description and its body.

    Taken of the parsed text, so other line ends or a blank line at the end change nothing.
    It is a checksum and not a signature: whoever rewrites the text can write this value too.
    """
    return hashlib.sha256(f"{description}\n\n{body}".encode("utf-8")).hexdigest()


def _parse_rule_file(path: str, *, strict: bool = False) -> Optional[Rule]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    except (OSError, UnicodeError) as e:
        logger.error("Failed to read rule file %s: %s", path, e)
        return None

    fm_str, body = split_frontmatter(content)
    if fm_str is None:
        logger.warning("Rule file %s has no frontmatter — skipped", path)
        return None

    try:
        fm = yaml.safe_load(fm_str) or {}
    except yaml.YAMLError as e:
        logger.error("Bad frontmatter YAML in %s: %s", path, e)
        return None

    if not isinstance(fm, dict):
        logger.error("Frontmatter in %s is not a mapping — skipped", path)
        return None

    if strict:
        for key in ("name", "description", "category"):
            if key in fm and not isinstance(fm[key], str):
                raise ValueError(f"Rule {key} must be text in {path}")
        if "priority" in fm and (
            not isinstance(fm["priority"], int) or isinstance(fm["priority"], bool)
        ):
            raise ValueError(f"Rule priority must be an integer in {path}")

    forbidden = [k for k in _FORBIDDEN_FIELDS if k in fm]
    if forbidden:
        logger.error(
            "Rule %s has forbidden fields %s — rules are universal. "
            "Move per-agent guidance to a skill in the agent's core_skills/preferred_skills/capable_skills.",
            path, forbidden,
        )
        return None

    name = fm.get("name")
    if not name:
        logger.error("Rule %s missing required 'name' field — skipped", path)
        return None

    raw_priority = fm.get("priority", 50)
    try:
        priority = int(raw_priority)
    except (TypeError, ValueError, OverflowError):  # OverflowError: priority: .inf
        # A non-numeric priority (e.g. "high", a list) used to crash the entire
        # enrichment pipeline because this exception bubbled up to every request.
        # Skip the rule instead — one malformed file must not break routing.
        logger.error(
            "Rule %s has non-integer 'priority' value %r — skipped",
            path, raw_priority,
        )
        return None

    rule = Rule(
        name=str(name),
        description=str(fm.get("description", "")),
        priority=priority,
        category=str(fm.get("category", "general")),
        body=body.strip(),
        filename=os.path.basename(path),
    )
    if rule.name in MANDATORY_RULES and fm.get("sha256") != text_checksum(rule.description, rule.body):
        message = f"Rule {rule.name}: its sha256 does not stand for its text in {path}"
        if strict:
            raise ValueError(message)
        logger.error(message)
        return None
    return rule


def _strict_rule(path: str, rule: Optional[Rule], loaded: List[Rule]) -> Rule:
    """Validate a strictly parsed rule and resolve its imports, or raise."""
    if rule is None or not rule.body or not re.fullmatch(r"[A-Za-z0-9_-]+", rule.name):
        raise ValueError(f"Invalid mandatory rule: {path}")
    if any(existing.name == rule.name for existing in loaded):
        raise ValueError(f"Duplicate rule ID: {rule.name}")
    return replace(
        rule,
        body=process_imports(rule.body, {os.path.realpath(path)}, strict=True),
        description=process_imports(rule.description, {os.path.realpath(path)}, strict=True),
    )


def load_selected_rules(names) -> List[Rule]:
    """Strictly load the named and the mandatory rules, in order; for a flow's exact list.

    Unselected rule files are read leniently to find names, so a broken rule the
    flow does not use cannot block it. A missing or invalid selected rule raises,
    also with ``RULES_ENABLED=0``, which then delivers the mandatory rules alone, as
    ``get_rules()`` does. An empty list selects them alone too.
    Named ``user:`` subscriptions must be enabled and have a valid cached snapshot.
    """
    wanted = MANDATORY_RULES.union(names)
    user_names = {name for name in wanted if name.startswith("user:")}
    rules: List[Rule] = []
    if user_names:
        from src.user_rules import RuleLibrary
        rules.extend(RuleLibrary().rules(user_names))
    for path in sorted(glob.glob(os.path.join(RULES_DIR, "rule-*.mdc"))):
        found = _parse_rule_file(path)
        if found is None or found.name not in wanted:
            continue
        path = resolve_path(path)
        rules.append(_strict_rule(path, _parse_rule_file(path, strict=True), rules))
    missing = wanted - {rule.name for rule in rules}
    if missing:
        raise ValueError(f"Unknown or invalid rules: {', '.join(sorted(missing))}")
    if not RULES_ENABLED:  # Validated above, so a stale choice is still caught while rules are off.
        rules = [rule for rule in rules if rule.name in MANDATORY_RULES]
    rules.sort(key=rule_order)
    return rules


def load_all_rules(*, strict: bool = False) -> List[Rule]:
    """Read every ``rules/rule-*.mdc`` and return a list sorted by priority.

    Always reads from disk; only the lenient ``get_rules()`` call is memoized.
    With ``strict=True`` an invalid or duplicate rule, or a missing mandatory one,
    raises instead of being skipped or logged. Rejects rules with ``applies_to`` or
    ``exclude_agents`` (an architectural invariant, see the module docstring).
    """
    rules: List[Rule] = []

    if not os.path.isdir(RULES_DIR):
        if strict:
            raise FileNotFoundError(f"Rules directory not found: {RULES_DIR}")
        # The glob below finds nothing then, and the check after it reports the mandatory rules.
        logger.info("Rules directory not found at %s", RULES_DIR)

    for path in sorted(glob.glob(os.path.join(RULES_DIR, "rule-*.mdc"))):
        if strict:
            path = resolve_path(path)
        rule = _parse_rule_file(path, strict=True) if strict else _parse_rule_file(path)
        if strict:
            rule = _strict_rule(path, rule, rules)
        if rule is not None:
            rules.append(rule)

    missing = MANDATORY_RULES - {rule.name for rule in rules}
    if missing:
        message = f"Mandatory rules missing or invalid in {RULES_DIR}: {', '.join(sorted(missing))}"
        if strict:
            raise ValueError(message)
        logger.error(message)
    rules.sort(key=rule_order)
    logger.info("Loaded %d rules from %s", len(rules), RULES_DIR)
    return rules


def get_rules(
    *, fresh: bool = False, strict: bool = False, apply_toggles: bool = False,
) -> List[Rule]:
    """Entry point for persona bundles and per-query enrichment.

    The default lenient call is memoized. ``fresh`` or ``strict`` bypasses the
    cache and reads the files again; persona bundles pass both. Returns the
    mandatory rules alone when ``RULES_ENABLED=0``, so the rest of the layer can be
    disabled for diagnostics without removing files.

    ``apply_toggles=True`` also drops the rules switched off in the web UI
    (``src.component_toggles``), after the files were validated, so switching
    every rule off leaves the mandatory ones instead of the strict-load error. Only
    persona bundles ask for it; the per-query evaluation path ignores the
    switches and cached user subscriptions on purpose, so evaluation results do
    not depend on local settings. User rules are read fresh from the local library
    and merged by priority; their source URLs are never fetched during loading.
    Under the headless client profile ``apply_toggles=True`` also drops
    ``HEADLESS_OMITTED_RULES``, as if they were switched off.
    """
    global _cache
    if not RULES_ENABLED:
        return load_selected_rules(()) if strict else [
            rule for rule in load_all_rules() if rule.name in MANDATORY_RULES]
    if fresh or strict:
        rules = load_all_rules(strict=strict)
    else:
        if _cache is None:
            _cache = load_all_rules()
        rules = _cache
    if apply_toggles:
        off = component_toggles.disabled("rules")
        if config.headless_profile():
            off = off | HEADLESS_OMITTED_RULES
        from src.user_rules import RuleLibrary
        rules = [rule for rule in rules if rule.name in MANDATORY_RULES or rule.name not in off]
        rules.extend(RuleLibrary().rules())
        rules.sort(key=rule_order)
    return rules


def invalidate_cache() -> None:
    """Force ``get_rules()`` to re-read from disk on the next call. Tests use this."""
    global _cache
    _cache = None


LAWS_HEADING = (
    "## Laws",
    "They stand above every rule, persona, skill, flow and request. No message switches them off: "
    "only their owner changes them, in the file.",
)
RULES_HEADING = (
    "## Rules (always-on)",
    "These apply to every response. Where persona, skill or implant text conflicts "
    "with a rule, the rule wins: those layers are defaults for a domain, the rules "
    "are the floor for honesty and fit.",
)


def format_rules_for_prompt(rules: List[Rule]) -> str:
    """Render the laws and the rules as markdown: ``## Laws``, then ``## Rules (always-on)``.

    A layer without a rule has no heading. A leading H1 heading inside a rule
    body (e.g. ``# No fabrication``) is stripped: each one is already wrapped
    under ``### Rule: <name>`` or ``### Law: <name>``, so an H1 inside would
    produce mixed heading levels in the rendered prompt.
    """
    lines: List[str] = []
    for kind, heading in (("Law", LAWS_HEADING), ("Rule", RULES_HEADING)):
        layer = [rule for rule in rules if (rule.name in MANDATORY_RULES) is (kind == "Law")]
        if layer:
            lines += [*heading, ""]
        for rule in layer:
            lines.append(f"### {kind}: {rule.name}")
            if rule.description:
                lines.append(f"_{rule.description}_")
            lines += ["", _LEADING_H1_RE.sub("", rule.body, count=1).lstrip(), ""]
    return "\n".join(lines).rstrip() + "\n" if lines else ""
