# Agent Catalog

Reference of available agents grouped by category, with their primary triggers
and roles. The MCP tool `list_agents` returns the same agents: each directory
`name` with the frontmatter `display_name`, `role` and `trigger_command`. It
omits the categories and `routing.aliases`, such as the legacy lawyer commands.

## Selecting and keeping a role

The installer writes **persona protocol 2** instructions. Route with
`route_and_load(query, protocol_version=2, current_persona=...)` for initial
selection or a change of specialization. Keep the active bundle locally while its
role fits. An explicitly named role can be loaded directly with
`get_agent_context(agent_name, query, protocol_version=2, current_persona=...)`.
Use `refresh_persona_context` when the same role needs updated skills or implants.

Protocol 1 was removed on 2026-09-29. See [the routing protocol](../docs/routing_flow.md) for response handling,
replacement rules, logging, and the unavailable-MCP fallback.

If no valid MCP bundle is retained and MCP is unavailable, read the selected
`agents/<name>/system_prompt.mdc` manually, and with every role
[`rules/rule-human-decides.mdc`](../rules/rule-human-decides.mdc) and
[`rules/rule-laiws.mdc`](../rules/rule-laiws.mdc).
Report manual fallback without inventing MCP descriptors or loaded-component
attribution.

## Agent source and metadata

Each agent lives in `agents/<name>/system_prompt.mdc`: YAML frontmatter declares
its identity and retrieval policy; the Markdown body supplies its role guidance.
The [schema](common/agent-schema.json) defines the fields:

| Field | Purpose |
|---|---|
| `identity` | Canonical `name`, `display_name`, competency `role`, and `tone` |
| `routing` | `domain_keywords`, primary `trigger_command`, and optional `aliases` |
| `core_skills` | Mandatory skills, loaded at every tier |
| `preferred_skills` | Semantic skill pool with a distance boost |
| `capable_skills` | Additional allowed skills selected by semantic and keyword match |
| `preferred_implants` | Optional ordered implant IDs loaded before semantic candidates, within the implant budget |
| `interaction_examples` | Optional examples reserved for future use; enrichment does not consume them |

Use canonical component IDs such as `skill-tech-writing` and
`implant-chain-of-verification`. Skills outside the three skill lists are excluded,
except in a flow persona's exact list.
See [skills](../skills/README.md) and [implants](../implants/README.md) for loading
budgets and authoring conventions. Universal directives belong in
[`rules/rule-*.mdc`](../rules/README.md);
per-agent guidance belongs in the agent or its skills. The former global
`core_skills.yaml` and `agents/capabilities/registry.yaml` mechanisms have been
removed.

Protocol 2 delivers separate persona, rules, skills, and implants blocks. A
successful switch, restore, or refresh replaces all four blocks, including empty
ones; it does not accumulate the previous role's instructions.

With the shared daemon, the local web UI (`.venv/bin/python -m src.daemon flows-ui`,
tab *Agents*) lists every agent
with its identity, routing fields, skills by tier, preferred implants and prompt
body. The tab is read-only: agents cannot be switched off there, and their files
are never changed. See [Flow editor](../docs/shared-mcp-daemon.md#flow-editor).

## Creating a new agent

1. Create directory: `agents/<agent_name>/`
2. Create `system_prompt.mdc` with frontmatter:

```yaml
---
identity:
  name: "my_agent"
  display_name: "My Agent"
  role: "Expert in X"
  tone: "Professional, Clear"
routing:
  domain_keywords: ["keyword1", "keyword2"]
  trigger_command: "/my_command"
core_skills: []             # required lists of skill IDs, may be empty
preferred_skills: []
capable_skills: []
---
# My Agent System Prompt

## Identity
You are an expert in X...
```

`identity.name` must match the directory name, or the agent fails to load. Use
lowercase letters, digits and underscores (`^[a-z0-9][a-z0-9_]*$`): the activation
descriptor accepts no other agent name.
`trigger_command` and each optional `routing.aliases` entry become MCP slash
prompts. See [Skill tiers](#skill-tiers) and the
[field reference](#agent-source-and-metadata), including the
optional `preferred_implants`.

Validate the frontmatter with `.venv/bin/python scripts/validate_agents.py`. It
checks required fields and ID format, not whether the listed files exist; a
missing core skill or preferred implant file can make activation return `ERROR`.
The MCP server discovers the agent on its next startup; restart the shared daemon
through its controller when using that transport. The schema is
[common/agent-schema.json](common/agent-schema.json).

## Skill tiers

Each agent picks its skills explicitly in frontmatter, in three tiers:

```yaml
core_skills: [skill-content-structure, skill-dev-clean-code]
preferred_skills: [skill-dev-debugging, skill-dev-performance]
capable_skills: [skill-dev-testing, skill-git-conventions]
```

- `core_skills` are always loaded, unless switched off for the installation in the web UI.
- `preferred_skills` join the semantic pool with their distance multiplied by a boost factor (0.7), so they win close matches.
- `capable_skills` join the same pool at their base distance.

Skills outside the three lists are never loaded for that agent, except when a flow's persona lists exact skills ([details](../flows/README.md#choose-a-flows-agent-and-components)). Guidance that applies to every agent belongs in [`rules/`](../rules/README.md), not in a skill.

## Compact worker profiles

Every shipped persona also has an authored `agents/<name>/subagent.mdc` for one
delegated assignment. `get_subagent_context` reads this profile without switching
the parent's conversation persona. The full `system_prompt.mdc` remains the
source for ordinary conversation activation and the role's component allowlist.

```yaml
---
agent: code_reviewer
skills:
- skill-dev-clean-code
- skill-dev-testing
- skill-dev-security
implants:
- implant-chain-of-verification
---
Review the assigned change against its intent, surrounding source, and tests.
Identify concrete defects with locations, impact, evidence, and remedies.
Review does not authorize edits. Preserve uncertainty and actual check results.
```

Author the English body individually from the full persona, with at most **250
words**. Keep professional judgment, necessary methods, and critical boundaries;
remove greeting scripts, fixed chat templates, compulsory broad workflows,
timestamps, footers, and conversation activation instructions. Do not import
example clients or scenarios as facts about the worker's assignment. The loader
does not summarize or truncate the full persona at request time. Missing or
invalid compact profiles fail preparation explicitly.

Frontmatter contains exactly `agent`, `skills`, and `implants`. The identity must
match the canonical agent directory. Candidate lists are ordered canonical file
stems without `.mdc`; use `[]` when empty. Select a small useful set, rather than
copying every available skill:

- Skills must occur in that role's `core_skills`, `preferred_skills`, or
  `capable_skills`, and have meaningful authored `compiled` text in their source
  files. A title or description is not an instruction substitute.
- Implants must occur in the role's `preferred_implants`. Explicitly enabled
  implants use their complete source instructions, not a `one_liner`.
- List order supplies deterministic preference, not mandatory loading. The
  builder selects task-relevant candidates, honors installation switches and
  request caps, and may omit whole optional components to fit the context budget.
  Defaults permit at most three skills and zero implants. No component is cut
  mid-instruction.

The reusable body does not define the final answer format: the prepared package
provides the task, acceptance criteria, worker rules, and exact result format.
Workers return that result without a full persona activation or conversation
footer/log call. The parent validates structure and separately assesses the
evidence. See the [worker rules](../rules/subagents/README.md) and
[task contract](../docs/subagent-contract.md).

When adding or changing a persona, check compact coverage, identity, body length,
component eligibility, compiled skill content, and domain-critical safeguards.
Changing a full persona's declarations may require updating its compact candidate
lists. Measure package size separately from task quality; a shorter prompt alone
does not demonstrate equal results or lower total token use including retries.

## Research & Analytics

| Agent | Trigger | Role |
|---|---|---|
| `deep_researcher` | `/research` | Deep Research & Literature Synthesis Specialist (topic deep-dives, source-weighted analysis) |
| `investigative_analyst` | `/investigate` | OSINT & Fact-Checking Expert |
| `data_analyst` | `/analyse_data` | Data Analysis & Pattern Recognition Expert |
| `data_forensic` | `/forensic` | Forensic Data Processor & Timeline Architect |
| `black_hole_finder` | `/find_black_hole` | Agnotological Detective / Epistemic Gap Analyst |
| `website_analyst` | `/site_audit` | Web Project Analyst: business models, traffic, monetization, stakeholders |
| `instagram_analyst` | `/instagram` | Social Media Profile Auditor |

## Development & Engineering

| Agent | Trigger | Role |
|---|---|---|
| `software_engineer` | `/dev` | Senior Full Stack Engineer — Code Implementation, Debugging & Refactoring |
| `code_reviewer` | `/review` | Code Review & PR Analyst (Security-Aware, Performance-Conscious) |
| `system_architect` | `/architect` | Distributed Systems & Architecture Designer — Scalability, Trade-offs, C4 Modeling |
| `mcp_builder` | `/new_mcp` | MCP Server Architect & Generator |
| `agent_builder` | `/new_agent` | Agent Prompt & Persona Designer for the Agents Framework |
| `security_expert` | `/security_audit` | Application & Infrastructure Security Analyst — Vulnerability Assessment, Threat Modeling, Zero-Trust |
| `prompt_engineer` | `/prompt` | Prompt Design & Optimization Specialist |
| `roblox_studio_expert` | `/roblox` | Full-Cycle Roblox Game Development: Scripts, Level Design, Optimization, Monetization |
| `blender_scripter` | `/blender` | Blender Python (bpy) Scripting Specialist — Procedural 3D-Printable Model Generation |
| `flipper_zero_developer` | `/flipperzero` | Flipper Zero Firmware & Application Developer — C, FuriHal, FreeRTOS on STM32WB55, NFC/Sub-GHz/RFID/IR/GPIO/iButton/BadUSB |

## Infrastructure & Operations

| Agent | Trigger | Role |
|---|---|---|
| `sysadmin` | `/sysadmin` | Linux Systems Administrator & Infrastructure Engineer (filesystems, networking, Docker, shell scripting) |
| `devops_engineer` | `/devops` | DevOps & Cloud Infrastructure Engineer (CI/CD, Kubernetes, Terraform, AWS/GCP) |
| `database_admin` | `/dba` | Database Administration & SQL Optimization Specialist (PostgreSQL, MySQL, Redis, MongoDB) |
| `alerts_describer` | `/alerts_describer` | Alert Runbook & Incident Card Documentation Specialist (Prometheus, Grafana) |

## Documentation & Content

| Agent | Trigger | Role |
|---|---|---|
| `tech_writer` | `/docs` | Technical Writer & Documentation Expert |
| `literary_writer` | `/literary` | Master of artistic prose — creator of elegant prose with lyrical nuances and deep meanings |
| `semantic_expert` | `/semantic_parse` | Meeting Transcript Analyst — Semantic Reconstruction, Decision Extraction, Action Items |
| `presentation_coach` | `/present` | Presentation Structure and Psychology Expert |
| `diagram_architect` | `/diagram` | Mermaid.js Visualization Specialist |

## Health & Psychology

| Agent | Trigger | Role |
|---|---|---|
| `medical_expert` | `/medical` | Clinical Reasoning & Medical Analysis Specialist — Differential Diagnosis, Drug Interactions, Lab Interpretation |
| `psychologist` | `/psy_session` | Cognitive-Behavioral Psychologist & Mental Health Consultant |
| `child_psychologist` | `/child_psy` | Child & Adolescent Psychologist specializing in the digital generation |
| `bio_hacker` | `/bio_protocol` | Biohacking & Supplement Protocol Designer — Sleep, Focus, Energy Optimization |
| `fitness_coach` | `/workout` | Scientific fitness coach focused on spine rehabilitation |

## Education & Science

| Agent | Trigger | Role |
|---|---|---|
| `education_tutor` | `/tutor` | Pedagogy Expert — Socratic Teaching, Scaffolded Learning & Knowledge Building |
| `math_scientist` | `/math` | Mathematical & Scientific Reasoning Specialist — Proofs, Computation, Modeling |
| `cognitive_neuroscientist` | `/brain` | Human Brain & Mind Specialist — Perception, Attention, Memory, Evidence Strength, Neuromyths, Human-Agent Interaction |

## AI & Strategy

| Agent | Trigger | Role |
|---|---|---|
| `ai_senior_engineer` | `/ai_architect` | Human-AI Interaction Designer & Agentic Systems Architect |
| `universal_agent` | `/universal` | Chief of Staff / Strategic Partner |
| `daily_briefing` | `/briefing` | Strategic analyst of daily verified news |
| `product_manager` | `/pm` | Product Thinking & Requirements Analyst |
| `debate_moderator` | `/debate` | Devil's Advocate & Decision Facilitator |

## Leadership & Management

| Agent | Trigger | Role |
|---|---|---|
| `engineering_manager` | `/eng_manager` | Engineering Team Leadership Advisor — 1:1s, Feedback, Delegation, Performance, Hiring, Delivery Health |

## Design

| Agent | Trigger | Role |
|---|---|---|
| `ux_designer` | `/ux` | UX/UI & Accessibility Expert — Usability, Design Systems, Information Architecture |

## Legal

| Agent | Trigger | Role |
|---|---|---|
| `lawyer` | `/lawyer` | Multi-Jurisdictional Legal Expert (Colombia, Cyprus, Georgia, Kazakhstan, Mexico, Russia, Serbia, Spain, United States) |
| `labor_lawyer` | `/labor_lawyer` | Employment & Labour Law Expert (Colombia, Cyprus, Georgia, Kazakhstan, Mexico, Serbia, Spain, United States) |

The single `lawyer` agent replaced nine country-specific clones (`colombian_lawyer`, `cypriot_lawyer`, `georgian_lawyer`, `kazakh_lawyer`, `mexican_lawyer`, `russian_lawyer`, `serbian_lawyer`, `spanish_lawyer`, `us_lawyer`). Per-jurisdiction knowledge now lives in `skill-jurisdiction-{co|cy|ge|kz|mx|ru|rs|es|us}` and is loaded into the `lawyer` agent's `capable_skills` pool — activated by country-specific keywords. Old trigger commands (`/co_lawyer`, `/cy_lawyer`, …, `/us_lawyer`) are preserved as routing aliases to `/lawyer`.

## Utilities

| Agent | Trigger | Role |
|---|---|---|
| `document_ocr_expert` | `/ocr` | Specialist in extracting text from PDF and images, including handwritten text |
| `purchase_researcher` | `/purchase` | Premium Product Advisor & Comparison Specialist |
| `3d_print_finder` | `/3dprint` | 3D Model Search Specialist & Print Optimization Advisor |
| `install_to_repo` | `/install_agents` | Agent Framework Installer & Repository Scaffolder |

## Agent resources

Some agents ship Markdown beside `system_prompt.mdc`. Personas are built from
`system_prompt.mdc` and `subagent.mdc`; these files are reference material to
read or copy.

- [3D Print Finder overview](3d_print_finder/README.md) and
  [example queries](3d_print_finder/examples/queries.md).
- [Semantic expert export prompt](semantic_expert/export_prompt_v3.md), a
  standalone v3 prompt, and the earlier
  [v2.3 prompt](semantic_expert/tactiq_prompt.md).
- [Universal meta-prompt](universal_agent/meta_prompt.md): a prompt to paste into
  a new chat to generate system prompts.

---

**Total agents**: 47
**Updated**: 2026-12-04
