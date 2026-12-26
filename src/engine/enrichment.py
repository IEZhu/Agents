"""Enrichment pipeline: assemble the dynamic context block for an agent.

The block is appended to the agent's base system prompt. Composition order
(top-to-bottom of the final prompt):

    1. base agent prompt (from ``agents/<name>/system_prompt.mdc`` body)
    2. **Rules** — always-on universal directives from ``rules/`` (no retrieval,
       no opt-out). ``RULES_ENABLED=0`` leaves only ``config.MANDATORY_RULES``.
    3. **Skills** — 3-tier per-agent model:
        - core (mandatory)     loaded unconditionally
        - preferred (boost)    in semantic pool with distance × boost_factor
        - capable (base)       in semantic pool with base distance
       Skills outside the three lists are excluded for this agent.
    4. **Implants** — cognitive reasoning patterns (standard/deep tiers only).

The previous global ``core_skills.yaml`` and ``agents/capabilities/registry.yaml``
mechanisms are removed: universals belong in ``rules/``, and per-agent skill
selection is fully explicit through the agent's frontmatter.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import threading
import traceback
from dataclasses import dataclass, field
from typing import List, Optional

from src.engine.config import AGENTS_DEBUG, INTENT_CLASSIFIER_ENABLED, get_debug_log_dir
from src.engine.implants import ImplantRetriever
from src.engine.intent import TaskProfile, Tier, classify_intent
from src.engine.rules import format_rules_for_prompt, get_rules
from src.engine.skills import SkillRetriever

logger = logging.getLogger(__name__)


@dataclass
class EnrichmentResult:
    prompt: str
    skills_loaded: list[str] = field(default_factory=list)
    implants_loaded: list[str] = field(default_factory=list)
    rules_loaded: list[str] = field(default_factory=list)


_retriever_lock = threading.Lock()
_skill_retriever: SkillRetriever | None = None
_implant_retriever: ImplantRetriever | None = None


def get_skill_retriever() -> SkillRetriever:
    """Build the skill retriever on first use (store load can re-index)."""
    global _skill_retriever
    if _skill_retriever is None:
        with _retriever_lock:
            if _skill_retriever is None:
                _skill_retriever = SkillRetriever()
    return _skill_retriever


def get_implant_retriever() -> ImplantRetriever:
    """Build the implant retriever on first use (store load can re-index)."""
    global _implant_retriever
    if _implant_retriever is None:
        with _retriever_lock:
            if _implant_retriever is None:
                _implant_retriever = ImplantRetriever()
    return _implant_retriever

# ``Tier`` now lives in src.engine.intent (single definition, imported above) and
# is re-exported here because server.py, persona_bundle.py and the eval runners
# import it from this module.

_COMPLEX_SIGNALS = re.compile(
    r"(```|```\w|архитектур|рефактор|оптимиз|debug|анализ|исследу|investigate"
    r"|сравни|compare|план|design|ревью|review|audit|deep dive|/deep)",
    re.IGNORECASE,
)


def _legacy_infer_tier(query: str) -> Tier:
    """The original length+regex rule, kept verbatim and callable.

    Retained for two reasons: it is the control arm of the A/B, and it is the
    fallback when ``INTENT_CLASSIFIER_ENABLED`` is off (the default). Measured on
    evals/datasets/routing.jsonl it scores 67/110 = 60.9%.
    """
    stripped = query.strip()
    if len(stripped) < 50 and not _COMPLEX_SIGNALS.search(stripped):
        return "lite"
    if _COMPLEX_SIGNALS.search(stripped) or len(stripped) > 300:
        return "deep"
    return "standard"


def infer_tier(query: str) -> Tier:
    """Resolve the enrichment tier for *query*.

    Signature, name, module and sync-ness are unchanged so every existing caller
    (``server._load_and_enrich``, ``persona_bundle.build_persona_bundle``,
    ``enrich_agent_prompt``, evals/runners/run_tier.py) keeps working. When the
    intent classifier is enabled this is the tier projection of
    :func:`~src.engine.intent.classify_intent`; otherwise it is the legacy rule.

    Callers that also want the mode and the budget should call ``classify_intent``
    directly — this projection deliberately discards everything but the tier.
    """
    if INTENT_CLASSIFIER_ENABLED:
        return classify_intent(query).tier
    return _legacy_infer_tier(query)


def implants_needed(query: str, tier: Tier, profile: Optional[TaskProfile] = None) -> bool:
    """Decide whether *query* earns any implant, for the implant layer only.

    With a profile the budget decides (the classifier already owns every layer).
    Otherwise lite never loads implants, and ``IMPLANT_NEED_GATE=intent`` adds
    the intent classifier's implant budget as a second gate while leaving the
    tier — and with it skills and persona format — on the legacy rule.
    """
    if profile is not None:
        return profile.implant_budget > 0
    if tier not in ("standard", "deep"):
        return False
    from src.engine import config

    if config.IMPLANT_NEED_GATE == "intent":
        return classify_intent(query).implant_budget > 0
    return True


def resolve_profile(query: str, *, tier: Optional[Tier] = None) -> Optional[TaskProfile]:
    """Return the :class:`TaskProfile` for *query*, or ``None`` when disabled.

    ``None`` is the signal to every downstream layer that it must keep deriving
    the budget from the tier string exactly as before, which is what keeps the
    flag-off path byte-identical to the previous release.

    *tier* pins the result when an authority outside the classifier has already
    decided the budget (the ``preferred_implants`` promotion, or an explicit
    ``tier`` that tests and evaluation harnesses pass to ``server._load_and_enrich``
    or ``enrich_agent_prompt``; no production route forces a tier).
    """
    if not INTENT_CLASSIFIER_ENABLED:
        return None
    profile = classify_intent(query)
    if tier is not None and tier != profile.tier:
        profile = profile.with_tier(tier)
    return profile


def _n_results_for_tier(tier: Tier) -> int:
    """How many skills to draw from the semantic pool, on top of mandatory.

    Mandatory skills are loaded regardless of tier (core is always-on).
    """
    if tier == "lite":
        return 0
    if tier == "standard":
        return 2
    return 4  # deep


async def get_dynamic_context_string(
    agent_name: str,
    query: str,
    chat_history: Optional[List[str]] = None,
    *,
    core_skills: Optional[List[str]] = None,
    preferred_skills: Optional[List[str]] = None,
    capable_skills: Optional[List[str]] = None,
    tier: Tier = "standard",
    preferred_implants: Optional[List[str]] = None,
    profile: Optional[TaskProfile] = None,
) -> EnrichmentResult:
    """Assemble the dynamic context block (rules + skills + implants).

    When *profile* is given it is the source of truth for the enrichment budget
    (pool size, skill render mode, implant count) and *tier* is only carried for
    logging and the wire. When it is ``None`` the budget is derived from *tier*
    exactly as before, so the classifier-off path is unchanged.
    """
    if chat_history is None:
        chat_history = []
    loop = asyncio.get_running_loop()
    context_parts: list[str] = []
    loaded_skill_names: list[str] = []
    loaded_implant_names: list[str] = []
    loaded_rule_names: list[str] = []

    # --- Rules layer ------------------------------------------------------
    try:
        rules = get_rules()
        if rules:
            rules_block = format_rules_for_prompt(rules)
            if rules_block:
                context_parts.append(rules_block)
                loaded_rule_names = [r.name for r in rules]
    except Exception as e:
        logger.error("Failed to load rules layer: %s", e, exc_info=True)

    # --- Skills layer (3-tier per-agent model) ----------------------------
    # Core skills load on every tier (including lite) — they're the agent's
    # mandatory baseline. Preferred + capable participate in semantic search
    # only when tier permits (n_results > 0).
    try:
        n_results = profile.skill_pool_size if profile else _n_results_for_tier(tier)
        skills = await loop.run_in_executor(
            None,
            lambda: get_skill_retriever().retrieve(
                query,
                mandatory=core_skills or None,
                preferred=preferred_skills or None,
                capable=capable_skills or None,
                n_results=n_results,
            ),
        )
        if skills:
            # Render density is a separate axis from pool size, so the profile
            # carries it explicitly. Its values still reproduce the legacy
            # mapping (compiled only at standard): making lite render compiled
            # was tried and reverted, because lite is the one tier where the
            # mandatory core_skills ARE the whole skill payload (n_results == 0)
            # and compiling them cut universal_agent's two core skills from
            # 5,498 to 583 chars. The remaining lever is compiled-at-deep, which
            # needs its own flag and its own quality A/B.
            use_compiled = (
                profile.skill_render == "compiled" if profile else tier == "standard"
            )
            context_parts.append(
                get_skill_retriever().format_skills_for_prompt(skills, compiled=use_compiled)
            )
            loaded_skill_names = [
                s.get("filename", "unknown").removesuffix(".mdc") for s in skills
            ]
    except Exception as e:
        logger.error("Failed to retrieve skills: %s", e, exc_info=True)

    # --- Implants layer ---------------------------------------------------
    # Legacy gate is `tier in ("standard", "deep")`; with a profile the gate is
    # the budget itself, so a mode that earns no implants (converse, retrieve)
    # skips the layer the way lite always did. IMPLANT_NEED_GATE can add the
    # intent budget as a gate for this layer alone (see implants_needed).
    implants_enabled = implants_needed(query, tier, profile)
    if implants_enabled:
        try:
            from src.engine.config import (
                IMPLANTS_DEEP_TIER_DEFAULT,
                MAX_PREFERRED_IMPLANTS,
            )

            _n_preferred = len(preferred_implants or [])
            if profile is not None:
                base_implants = profile.implant_budget
            else:
                base_implants = 2 if tier == "standard" else IMPLANTS_DEEP_TIER_DEFAULT
            # The agent's declared preferred_implants are a FLOOR, not a
            # suggestion: 43 of 43 agents declare some, so dropping this term
            # would silently starve every persona. The cap stays authoritative.
            n_implants = min(max(base_implants, _n_preferred), MAX_PREFERRED_IMPLANTS)
            logger.debug(
                "Retrieving implants: tier=%s, n_implants=%d, preferred=%s",
                tier, n_implants, preferred_implants,
            )
            _preferred = preferred_implants  # capture for closure
            implants = await loop.run_in_executor(
                None,
                lambda: get_implant_retriever().retrieve(
                    query,
                    n_results=n_implants,
                    role=agent_name,
                    preferred_implants=_preferred if _preferred else None,
                ),
            )
            logger.debug("Implants retrieved: %d results", len(implants))
            if implants:
                context_parts.append(get_implant_retriever().format_implants_for_prompt(implants))
                loaded_implant_names = [
                    imp.get("metadata", {}).get("short_name")
                    or imp.get("filename", "unknown").removesuffix(".mdc")
                    for imp in implants
                ]
            context_parts.append(
                "**More reasoning implants available** — call `load_implants(query=...)` to load by topic."
            )
        except Exception as e:
            logger.error("Failed to retrieve implants: %s", e, exc_info=True)
            if AGENTS_DEBUG:
                try:
                    debug_dir = get_debug_log_dir()
                    os.makedirs(debug_dir, exist_ok=True)
                    with open(os.path.join(debug_dir, "implant_enrichment_error.log"), "a") as f:
                        f.write(f"\n--- {datetime.datetime.now().isoformat()} ---\n")
                        f.write(traceback.format_exc())
                except Exception:
                    pass

    return EnrichmentResult(
        prompt="\n\n".join(context_parts),
        skills_loaded=loaded_skill_names,
        implants_loaded=loaded_implant_names,
        rules_loaded=loaded_rule_names,
    )


_FENCE_RE = re.compile(r"^[ \t]*(```+|~~~+)")
_H2_RE = re.compile(r"^##[ \t]+(.*?)[ \t]*$")


def strip_output_format(prompt: str) -> str:
    """Remove the persona's ``## Output Format`` section.

    Some task modes are actively harmed by a persona's response template: a
    greeting answered with an "### Analysis / ### Implementation / ###
    Confidence" scaffold. The ``serve-the-request`` rule already says the request
    outranks the persona's Output Format; removing the block gives that rule
    teeth instead of asking the model to disregard text still in its context.

    This is a line scanner rather than a regex because personas put **fenced
    code blocks containing level-2 headings** inside their Output Format section
    (10 of 23 do), and one persona teaches a prompt skeleton that literally
    contains the line ``## Output Format`` inside a fence. A regex that stopped
    at the next ``^## `` therefore cut the section in half, deleting a fence
    opener while leaving its closer — flipping backtick parity and swallowing
    the rest of the persona into a code block — or deleted the taught skeleton's
    line instead of the real section.

    Rules: only the FIRST ``## Output Format`` heading that is not inside a fence
    is matched; the section ends at the next level-2 heading that is not inside a
    fence, or at end of input. Because both boundaries are outside fences, any
    fence opened inside the removed span is also closed inside it, so parity is
    preserved by construction. A persona with no such section — or with an
    unbalanced fence, where that construction does not hold — is returned
    unchanged.
    """
    lines = prompt.splitlines(keepends=True)
    in_fence = False
    fence_marker = None
    start = None
    end = len(lines)

    for index, line in enumerate(lines):
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker[0] == fence_marker[0] and len(marker) >= len(fence_marker):
                # CommonMark: a closer must be at least as long as its opener, and
                # of the same character. Truncating to three characters let a
                # nested ``` line close an outer ````markdown block — which
                # `agents/code_reviewer/system_prompt.mdc:110` actually contains.
                in_fence, fence_marker = False, None
            continue
        if in_fence:
            continue
        heading = _H2_RE.match(line)
        if not heading:
            continue
        if start is None:
            if heading.group(1).strip().lower() == "output format":
                start = index
        else:
            end = index
            break

    if start is None:
        return prompt
    if in_fence:
        # The section opened a fence and never closed it, so the scan swallowed
        # every following line: `end` stayed at EOF and the terminating-heading
        # branch never ran. Cutting here would silently delete the rest of the
        # persona — its Rules, Constraints and Safety sections. Refusing to edit a
        # malformed persona is the safe failure: worst case the response template
        # survives a greeting.
        logger.warning(
            "Unbalanced code fence inside '## Output Format'; leaving the prompt intact."
        )
        return prompt
    remainder = "".join(lines[:start] + lines[end:])
    return remainder.rstrip() + "\n" if remainder.strip() else ""


async def enrich_agent_prompt(
    agent_name: str,
    base_prompt: str,
    query: str,
    chat_history: Optional[List[str]] = None,
    *,
    core_skills: Optional[List[str]] = None,
    preferred_skills: Optional[List[str]] = None,
    capable_skills: Optional[List[str]] = None,
    tier: Optional[Tier] = None,
    preferred_implants: Optional[List[str]] = None,
    profile: Optional[TaskProfile] = None,
) -> EnrichmentResult:
    """Append the dynamic context block (rules, skills, implants) to the
    agent's base system prompt and return the combined prompt.

    Concatenation: ``base_prompt + "\n\n" + dynamic_block``. Agent persona
    keeps primacy; the dynamic block follows. Any sub-layer may be empty
    depending on tier and the agent's frontmatter.
    """
    if chat_history is None:
        chat_history = []
    if tier is None:
        tier = infer_tier(query)
    if profile is None:
        profile = resolve_profile(query, tier=tier)

    if profile is not None and profile.suppress_persona_format:
        base_prompt = strip_output_format(base_prompt)

    enrichment = await get_dynamic_context_string(
        agent_name,
        query,
        chat_history,
        core_skills=core_skills,
        preferred_skills=preferred_skills,
        capable_skills=capable_skills,
        tier=tier,
        preferred_implants=preferred_implants,
        profile=profile,
    )
    if enrichment.prompt:
        base_prompt += f"\n\n{enrichment.prompt}"
    return EnrichmentResult(
        prompt=base_prompt,
        skills_loaded=enrichment.skills_loaded,
        implants_loaded=enrichment.implants_loaded,
        rules_loaded=enrichment.rules_loaded,
    )
