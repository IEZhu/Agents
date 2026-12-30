# Agents-Core Memory Subsystem: `describe` + `history.md`

**Status:** implemented design, 2026-04-15. Sections 1–5 carry later corrections, including client-scoped paths (#36), read-only description with explicit `write_repo_summary` persistence, persona attribution and asynchronous `log_interaction` delivery, sidecar locks, the history merged across machines through user library sync (#172) and `read_history` previews within Claude Code's result limit (#212), the `describe_repo` context bundle held to a size budget in shown units (#434). The implementation and test plans (sections 6–7) mostly keep their original wording; Appendix C records deviations between the plan and the implementation. For current behavior, see [Repository memory](memory.md), [service memory behavior](shared-mcp-daemon.md#memory-and-errors) and the [routing reference](routing_flow.md#runtime-and-project-boundaries).

Specification and step-by-step implementation plan for the per-repo memory mechanism of the Agents-Core MCP server.

Current write durability and retry contract: [Memory acceptance (MEM-01)](memory-acceptance.md).

> **Update 2026-04-15 (post-implementation):** The standalone `record_history` MCP tool was merged
> into `log_interaction`. Now `log_interaction(...)` always appends to `history.md` (with optional
> `intent`/`action`/`outcome`/`files`/`tags` for curated entries) and, when Langfuse is configured,
> additionally sends a generation trace. The `HistoryWriter` class and `history.md` format are
> unchanged — everything below about deduplication, rotation, format, and `read_history` still
> applies. The separate `record_history` tool was removed to avoid duplicate instructions for the model.

---

## 1. Context & Motivation

The Agents-Core MCP server in this repo currently lacks persistent per-repo memory: every new Claude Code session re-explores the codebase from scratch and forgets the meaning of past actions. This wastes tokens, loses architectural decisions, and makes work non-reproducible.

We introduce two complementary mechanisms — file-based (markdown), repo-bound, reusable across LLMs:

1. **`describe` mode** — a one-shot bootstrap that distills the repository into a high-quality compressed overview saved into a managed section of `CLAUDE.md`. Future sessions read it instead of re-exploring.
2. **`history.md` mode** — an append-only *intent + action + outcome* log for each meaningful turn; provides a reproducible action history that can be loaded into context on demand.

The subsystem **reuses existing Agents-Core primitives** (FastMCP server, `NumpyVectorStore`, `CLAUDE.md` marker editor, embedder, hash-based invalidation). No new infrastructure is introduced.

### Design Decisions (locked)

| Decision | Choice | Rationale |
|---|---|---|
| Describe generation method | **Read-only prompt + explicit persistence** | `describe_repo` builds a prompt and context bundle without sampling or writing. A needed refresh returns `needs_summary`; the calling model follows its `instruction` and generates the overview. Only `write_repo_summary` persists it. Summary, hash and lock destinations in the running installation/source checkout are rejected before writes; separate linked worktrees remain eligible. |
| `history.md` location | **Repo root; ignored in the Agents-Core checkout only** | The file stays next to the code as local per-repo memory. Agents-Core's own `.gitignore` excludes `history.md` and `history/`, but nothing adds these entries to a client project. By default the log stores raw prompts and responses, so add both entries to the client's ignore rules unless the team wants a versioned log. |
| History write trigger | **`log_interaction(...)`** | The standalone `record_history()` was removed: `log_interaction(...)` always appends an entry to `history.md` and optionally sends a Langfuse generation trace. |
| Semantic search | **Lazy** | `log_interaction(...)` stays fast (append only to `history.md`). `NumpyVectorStore` is built on the first `read_history(query=...)` call and refreshed when the SHA-256 of `history.md` plus the embedding configuration fingerprint differs from the stored `.history_fingerprint`, or the store file is missing. The fingerprint names the snapshot directory the process loaded the model from (`model_fingerprint()` in `src/engine/embedder.py`; `AGENTS_MODEL_ARTIFACT` takes precedence), not a snapshot another process downloaded later. A search checks the index, returns no results for a missing or empty history without loading the model, and checks the index again when the model it loaded has a different fingerprint than the one the index was checked against. When one cache directory matches the model, the fingerprint equals the one read from the cache refs, so existing markers stay valid. While the fingerprint is unchanged, the refresh reuses the stored vector of every entry whose id and document are unchanged and embeds only new or edited entries; a changed fingerprint, a missing marker or a missing store file re-embeds every entry. Reused vectors are read from the store file the marker describes, not from a copy another process may have replaced. Documents are embedded in batches of `EMBEDDING_BATCH_SIZE` (default 4), which bounds inference memory. The index is keyed by workspace and kept outside the client repository (see [service memory behavior](shared-mcp-daemon.md#memory-and-errors)). With user library sync, the index covers the history merged across machines and its hash covers every file of it, which are read under the shared history lock before any embedding. |

### Prior Art Comparison

| Source | Inspiration |
|---|---|
| **claude-recall** (TS, SQLite, hooks-driven) | Outcome-aware memory; content-hash dedup; JIT injection of active rules. **Not adopted:** SQLite (markdown is simpler and git-friendly for our use case), hooks (Phase 2). |
| **mcp-memory-keeper** (TS, SQLite, explicit tools) | Idea of explicit tools instead of hooks; checkpoint semantics; channel-based scoping. **Adapted:** explicit tool surface, no channels (for now). |
| **mcp-memory-service** (Python, REST+MCP) | Idea of autonomous consolidation (decay + compress) — deferred to Phase 5. **Not adopted:** knowledge graph with typed edges. |
| **Mintlify guidance** | Principle: native CLAUDE.md = persistent context; MCP = real-time queries. Our describe writes to CLAUDE.md (read on startup), history is queried on demand via MCP. |

---

## 2. Goals & Non-Goals

**Goals**
- New MCP tools: read-only `describe_repo`, explicit `write_repo_summary`, `read_history`; history writing integrated into existing `log_interaction`.
- Idempotent, non-destructive editing of `CLAUDE.md` via a new marker pair (separate from the existing routing-protocol section).
- Append-only `history.md` at the repo root with content-hash dedup, monthly rotation, optional semantic recall.
- Tests in the style of existing ones (`pytest`, `tmp_path`, mock embedder).
- Describe-mode prompt — production-grade (BLUF, MECE, Mega-Prompting structure).

**Non-Goals**
- Hooks for auto-capture (Phase 2; the repo does not yet have `.claude/settings.json` with hooks).
- Knowledge graph with typed edges.
- Memory consolidation/decay (Phase 5).
- Cross-repo memory federation.
- Modification of the existing routing-protocol section in `CLAUDE.md`.

---

## 3. Architecture

### 3.1 Data Flow

```
describe_repo(repo_path?, force_refresh=False)
  ├─ RepoDescriber.compute_repo_hash()       # MD5 of top-level names, depth-1/2 dir names,
  │                                          # root manifests, README head (skips memory files,
  │                                          # excluded dirs, dot-entries except .env.example)
  ├─ if hash unchanged, managed section present and not force → return {status:"up-to-date"}
  ├─ tree walk (depth ≤ 3, excluding vendor) + reading key files → CONTEXT_BUNDLE
  ├─ render DESCRIBE_PROMPT (template) with CONTEXT_BUNDLE
  └─ without sampling or writing, return
       {status:"needs_summary", workspace_id, repo_hash, repo_path, prompt, instruction}

write_repo_summary(summary, repo_hash, repo_path?, workspace_id?)
  ├─ HTTP transport: error unless workspace_id matches and repo_path is passed back
  ├─ reject protected installation/source destinations before any lock or write
  ├─ {status:"rejected"} if compute_repo_hash() != repo_hash (the repo changed since describe_repo)
  ├─ managed_section.upsert(CLAUDE.md, DESCRIBE_MARKER_BEGIN/END, summary)
  ├─ save hash → DESCRIBE_HASH_FILE
  └─ return {status, path, hash, word_count, in_word_budget, summary_preview}

log_interaction(..., intent, action, outcome, files?, tags?)
  ├─ HistoryWriter.compute_entry_hash()      # SHA256(intent \x1f action \x1f outcome)[:12]
  ├─ scan last 50 entries for duplicate → return {status:"duplicate"} on match
  ├─ format markdown entry
  ├─ sidecar lock + atomic history.md replacement + file/directory fsync
  │    # keyed calls also commit their receipt; see memory-acceptance.md
  ├─ maybe_rotate() if file > 512 KB → archive to history/YYYY-MM.md
  ├─ with user library sync: after the locks are released, mark the checkout for the
  │    sync worker, which shares its new entries of an approved repository later
  │    (src/user_sync/history.py); the append never waits for it
  └─ return {status:"recorded", entry_id, path}

read_history(limit=20, since?, query?, machine?, offset=0, entry_id?)
  ├─ with user library sync for this checkout: entries = history.md + history/*.md
  │    + the shared segments of its key, a union by entry hash (the checkout's copy wins),
  │    read newest month first; unchanged files come from a parse cache
  ├─ if entry_id:
  │    └─ HistoryReader.find()               # the whole entry, read newest month first from
  │                                          # history.md, history/*.md and, with sync, the segments
  ├─ elif query:
  │    ├─ HistoryStore.ensure_index()        # lazy: refresh when the content of the history
  │    │                                     # files or the embedding fingerprint changes; embeds
  │    │                                     # only new or edited entries unless the fingerprint changed
  │    └─ semantic search via NumpyVectorStore + embedder, filtered by machine;
  │         action and outcome come back from each entry's document
  ├─ else:
  │    └─ HistoryReader.read_recent()        # filter by machine and since, newest first
  └─ a listing skips offset entries and goes through history_results.listing(): previews
       of long texts and lists, then shorter previews, then fewer entries, until Claude Code
       keeps it inline (#212)
```

### 3.2 Module Layout

| New file | Role |
|---|---|
| `src/memory/__init__.py` | Package marker |
| `src/memory/config.py` | Constants: markers, thresholds; path constants (`HISTORY_FILE`, `CLAUDE_MD_FILE`, `MEMORY_DATA_DIR`, `DESCRIBE_HASH_FILE`, `HISTORY_ARCHIVE_DIR`) are exposed via PEP 562 `__getattr__` so they resolve lazily against `get_client_repo_root()` / `get_client_data_dir()` — see issue #36. |
| `src/memory/managed_section.py` | Pure Python port of the inline marker editor in `scripts/init_repo.sh` (April 2026). Functions: `upsert_section`, `read_section`, `remove_section`. Atomic writes via `tempfile` + `os.replace`. |
| `src/memory/describer.py` | `RepoDescriber`: read-only hash → bundle → prompt; explicit protected write through `write_repo_summary` |
| `src/memory/history.py` | `HistoryWriter` (append, dedup, rotate) + `HistoryReader` (recent + lazy semantic) + `HistoryStore` (wrapper around NumpyVectorStore) |
| `tests/test_managed_section.py` | Marker editor tests (style of `tests/test_vector_store.py`) |
| `tests/test_describer.py` | Hash, refresh logic, upsert verification, protected write destinations |
| `tests/test_server_describe.py` | Tool level: read-only `needs_summary`, `write_repo_summary` persistence and rejection, installation protection and explicit worktree selection |
| `tests/test_history.py` | Append, dedup, rotation, recent read, semantic search (mock embedder) |

| Modified file | What changes |
|---|---|
| `src/server.py` | Add `@mcp.tool()` for `describe_repo`, `write_repo_summary`, `read_history`; extend `log_interaction` with history append |
| `CLAUDE.md` (project root) | Add short instruction to routing protocol: after protocol steps the agent should call `log_interaction()` at the end of meaningful turns; on first session in an unfamiliar repo — call `describe_repo()` first |
| `.gitignore` | Entries for `history.md` and `history/` |

### 3.3 Reuse Map (do NOT rewrite from scratch)

| Existing | Location | Where reused |
|---|---|---|
| FastMCP `@mcp.tool()` decorator + JSON-string returns | `src/server.py` | All new tools — same registration pattern |
| Read-only context + explicit write | `src/server.py`, `src/memory/describer.py` | `describe_repo` returns `needs_summary` without sampling or writing; `write_repo_summary` checks every write destination before persisting the result |
| Marker editor for CLAUDE.md (inline Python) | Inline marker editor in `scripts/init_repo.sh` (April 2026) | Ported to `src/memory/managed_section.py`. The installers never imported it: they edit the routing section with `scripts/_helpers/inject_claude_md.py`, a separate implementation that also migrates the legacy routing marker pair. Only `describe_repo`/`write_repo_summary` use `managed_section` |
| `SkillRetriever._compute_dir_hash` + `_needs_reindex` | `src/engine/skills.py` | `RepoDescriber.compute_repo_hash` + `plan()` |
| `NumpyVectorStore` (atomic .npz+.json, thread-safe) | `src/engine/vector_store.py` | `HistoryStore` for semantic recall |
| `embed_texts` / `embed_query` (ONNX Runtime) | `src/engine/embedder.py` | Vectorization of entries and queries |
| `LanguageDetector` | `src/engine/language.py` | Planned language tagging of entries; not implemented (Appendix C) |
| `debug_log` | `src/utils/debug_logger.py` | Instrumentation of all tools |
| `@observe` from `langfuse_compat` | `src/utils/langfuse_compat.py` | Optional observability |
| `INSTALL_ROOT`, `INSTALL_DATA_DIR`, `get_client_repo_root()`, `get_client_data_dir()` | `src/engine/config.py` | Two-root model: install-scoped (shipped assets + shared indexes) vs client-scoped (per-repo memory). Deprecated aliases `REPO_ROOT`/`DATA_DIR` map to the install-scoped values via PEP 562 `__getattr__`. |
| pytest fixtures (`tmp_path`, `populated_store`) | `tests/test_vector_store.py` | Mirrored for new tests |

---

## 4. Format Contracts

### 4.1 `CLAUDE.md` (managed section)

Two marker pairs coexist. The repository-memory pair is placed **below** the existing routing-protocol section so that `init_repo.sh` and `write_repo_summary` update separate sections.

```
# >>> Agents-Core Routing Protocol (managed by init_repo) >>>
… existing content …
# <<< Agents-Core Routing Protocol (managed by init_repo) <<<

# >>> Agents-Core Repository Memory (managed by describe_repo) >>>

# Repository: agents-core
> Auto-generated by `describe_repo` on 2026-04-15T10:00:00Z. Hash: a1b2c3.
> Re-run with `describe_repo(force_refresh=True)` to update.

## Project Identity
…
## Tech Stack
…
## Entry Points
…
## Module Map
…
## Conventions
…
## Key Workflows
…
## Architecture Patterns
…
## Test Strategy
…
## Gotchas
…
## Glossary
…

# <<< Agents-Core Repository Memory (managed by describe_repo) <<<
```

The wrapper above retains the generator's literal attribution and refresh hint.
Refreshing now requires `describe_repo(force_refresh=True)` followed, when its
instruction permits persistence, by `write_repo_summary`; the description call
alone changes no file.

**Word budget:** the prompt asks for 800–1500 words to keep `CLAUDE.md` from bloating the context window, and responses report `word_count` and `in_word_budget`. The budget is not enforced and has no upper cap: `write_summary` persists any summary of at least 200 words (`MIN_PERSIST_WORD_COUNT`) that contains a `##`/`###` heading, and rejects anything shorter or without a heading.

### 4.2 `history.md` (append-only, repo root)

File header (written once on first append):
```yaml
---
repo: agents-core
created: 2026-04-15T09:30:00Z
format_version: 1
---
```

Entry template:
```markdown
## 2026-04-15T14:32:00Z | a1b2c3d4e5f6
**Intent:** Enable semantic recall of past actions for context loading.
**Action:** Added `HistoryStore` on top of `NumpyVectorStore` in `src/memory/history.py`; entries are embedded lazily.
**Outcome:** `pytest tests/test_history.py::test_semantic_search_returns_relevant` passes; index rebuilds when history.md content changes.
**Files:** src/memory/history.py, tests/test_history.py
**Tags:** #feature #memory
```

**Rules:**
- `entry_id` (12-hex suffix in the heading) is the first 12 hex digits of `sha256(intent + "\x1f" + action + "\x1f" + outcome)`, computed over the stripped UTF-8 fields. Stable, deduplicated.
- Dedup: scan the last 50 entries by id before append. Duplicates short-circuit.
- Append-only. Past entries are never edited or deleted.
- Writes take a stable sidecar lock next to the target: `.history.md.lock` for history appends and index rebuilds, `.CLAUDE.md.lock` for managed-section writes, and `.agents-description.lock` in the described `repo_path` for summary writes. Each is an OS lock on a lock file that persists in the client repository and serializes concurrent sessions across processes: `flock` on POSIX, `LockFileEx` on Windows. On a Windows file system without byte-range locks, such as some network shares, the lock is in memory and serializes only threads within one process. History appends also hold a process-wide mutex and `fcntl.flock` on `history.md` itself. Readers take `.history.md.lock` shared, so they never see a rotation half way and never keep `history.md` open while rotation moves it (which fails on Windows).
- Index rebuilds read and hash under the shared history lock and embed under the index's own lock in its data directory, so appends and readers never wait for the model. `read_history(query=...)` leaves the refresh to a background thread, one per index, waits for it at most `WARMUP_WAIT_SECONDS` and then answers `status: "warming_up"` with how many entries are embedded and, in place of matches, the newest entries of the range, machine and tag asked for; the refresh goes on, and a later search uses it.
- A refresh stores its progress about once a minute under a marker that names the embedding fingerprint and no content (`unfinished:<fingerprint>`). One that a restart interrupts goes on from there instead of embedding the whole history again.
- A save of the index holds a second lock in that directory, which loads share, only while its files are written, so no process reads half a save. Before each search a process loads the index again when another one has saved it since.
- When the other machines' history cannot be listed, the stored index stays as it is and the answer's `instruction` says that the newest entries may be missing: a failed listing is not a history without other machines.
- With user library sync, the entries of an approved repository are also appended to `repos/<key>/history/<label>/<YYYY-MM>.md` in the library by the sync's worker, with one more field line, `**Machine:** <label>`; the heading and hash stay the same. The parser ignores unknown fields and reads this one into the entry's `machine`. The worker takes the library lock without waiting and never while a history lock is held. See [Repository history](user-sync.md#repository-history).
- Rotation: when `os.path.getsize > 512 KB` — move file to `history/YYYY-MM.md` (month from the last entry's timestamp), create a fresh `history.md` with a header pointing to the archive.
- UTF-8, `\n` line endings.
- `tags` — free-form `#hashtags`; `metadata` — flat JSON, if provided, serialized inline as `**Meta:** {...}`.
  `log_interaction` writes `answer_timestamp`, and `client` when the daemon knows the app that called
  (`X-Agents-Client`, see [Overview and statistics](shared-mcp-daemon.md#overview-and-statistics)).

### 4.3 MCP Tool Signatures (added to `src/server.py`)

```python
@mcp.tool()
async def describe_repo(
    ctx: Context | None = None,
    repo_path: str | None = None,
    force_refresh: bool = False,
    workspace: str | None = None,
) -> str:
    """Read-only repository context; never samples or writes project files,
    including with force_refresh=True. A required refresh returns needs_summary
    with a prompt for the calling model. Follow its instruction before explicitly
    persisting through write_repo_summary. For protected installation/source
    roots, keep the overview in the answer or select a separate worktree.

    repo_path defaults to the client workspace root. A relative path resolves
    against that root, and the path must be an existing directory inside it;
    otherwise the tool returns an error. The same rule applies to
    write_repo_summary.

    Returns JSON whose fields depend on status:
      up-to-date: {status, path, hash, word_count, in_word_budget, summary_preview}
      needs_summary (refresh required; nothing written):
        {status, workspace_id, repo_hash, repo_path, prompt, instruction}
      error: {status, error}; stdio workspace errors also include pid,
        workspace_inputs and, for a server started by Claude Desktop, hint
    """

@mcp.tool()
async def write_repo_summary(
    summary: str,
    repo_hash: str,
    repo_path: str | None = None,
    workspace_id: str | None = None,
    ctx: Context | None = None,
    workspace: str | None = None,
) -> str:
    """Explicitly persist the summary after describe_repo returned needs_summary
    and its instruction permits writing. Pass repo_hash, repo_path and
    workspace_id back unchanged; a changed repo hash is rejected (describe again).
    Refuses the running installation and runtime source root before creating
    a lock, summary or cache. Separate linked worktrees remain eligible.

    Returns JSON whose fields depend on status:
      refreshed: {status, action, path, hash, word_count, in_word_budget, summary_preview}
      rejected, protected installation/source root or stale repo_hash: {status, reason}
      rejected, summary failed the sanity check:
        {status, reason, word_count, has_heading, summary_preview}
      error: {status, error}
    """

@mcp.tool()
async def log_interaction(
    agent_name: str,
    query: str,
    response_content: str,
    request_id: str | None = None,
    reasoning: str | None = None,
    intent: str | None = None,
    action: str | None = None,
    outcome: str | None = None,
    files: list[str] | None = None,
    tags: list[str] | None = None,
    persona: PersonaDescriptor | None = None,
    persona_action: Literal["keep", "switch", "refresh", "restore"] | None = None,
    ctx: Context | None = None,
    workspace: str | None = None,
    idempotency_key: str | None = None,
) -> str:
    """End-of-turn logger. Waits for the durable local journal commit. Pass the
    current user request verbatim as query, except for the redactions below, and
    the exact final answer text, without any time line, as response_content.
    Before the call, replace secrets and capability values in every field with
    safe references and omit prohibited personal details; both sinks receive
    these already-redacted arguments.

    Returns JSON: {request_id, timestamp, langfuse, history, workspace, pid}.
    history.state is durably_accepted after persistence, rejected for a key
    conflict, or unknown on an uncertain I/O failure. history_last_error reports
    this call's I/O failure. Optional idempotency_key replays the original memory
    receipt and timestamp for the same canonical payload in a trusted workspace.
    Unkeyed calls retain content deduplication and fallback journal behavior.
    Langfuse remains asynchronous; indexing and Git sync are separate stages.
    See memory-acceptance.md for retention and storage guarantees.
    """

@mcp.tool()
async def read_history(
    limit: int = 20,
    since: str | None = None,
    query: str | None = None,
    machine: str | None = None,
    offset: int = 0,
    entry_id: str | None = None,
    ctx: Context | None = None,
    workspace: str | None = None,
) -> str:
    """Read recent entries (limit/since), run a lazy semantic search (query), or
    read one entry whole (entry_id; the other arguments are then ignored).
    limit is clamped to 1–500. With user library sync, the entries the user's
    machines shared for this repository are merged in, one per entry hash;
    machine keeps one machine label's entries, or `local` the checkout's own.

    A listing stays under Claude Code's 50,000-character limit: outcome is a
    preview of up to 600 characters, intent and action of up to 300, files and
    tags keep up to 20 items, and a shortened entry carries truncated
    ({field: full length}); then shorter previews, then the last entries left
    out, counted in omitted. offset skips entries, so a later call reads them.

    Returns JSON: {entries: [...], total, mode, omitted?, instruction?, workspace,
    pid, history_last_error?}.
    mode ∈ {"recency", "semantic", "entry"}.
    Without a project, reads the fallback journal for the claimed directory;
    query is then a text match. An unavailable workspace or other failure can
    return {status, error}.

    Entry shape depends on mode (machine is null for the checkout's own entries):
    - recency and entry: {id, timestamp, intent, action, outcome, files, tags, metadata, machine}.
    - semantic: {id, distance, timestamp, intent, action, outcome, tags, machine}.
    """
```

All tools return JSON strings (following the existing pattern in `src/server.py`).

---

## 5. Describe Prompt (central artifact)

`RepoDescriber` builds this prompt and returns it in `needs_summary` for the calling model; it does not send an MCP sampling request. The template has four placeholders: `{REPO_NAME}`, `{WORD_MIN}` and `{WORD_MAX}` (800 and 1500), and `{CONTEXT_BUNDLE}`. They are filled in one pass over the template, so placeholder-like text in the checkout's name or in the bundle stays literal. The `{CONTEXT_BUNDLE}` placeholder is filled deterministically with three parts: the directory tree to depth 3 (skipping `DESCRIBE_EXCLUDED_DIRS`, dot-entries other than `.env.example`, and the contents of symlinked directories); the text of each root manifest that is a regular file and not a symlink (`pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`, `pom.xml`, `build.gradle`, `build.gradle.kts`, `requirements.txt`, `Pipfile`, `Gemfile`, `composer.json`); and the first 200 lines of `README.md`. The bundle stays within 24,000 shown units. A shown unit is what a character adds to the response as Claude Code counts a tool result (`src.result_size.shown_size`): a quote or backslash costs 4, a newline or tab 3, another control character 7, an astral character 2 and any other character 1. The 24,000 units leave room under Claude Code's 50,000-unit inline limit for the template and the instruction. The caps are 10,000 for the tree, 6,000 for all manifests with 3,000 each, and 8,000 for the README head (`src/memory/config.py`). A part within its cap is kept whole; a larger one is cut at a line boundary and ends with a note of what it left out: the tree then lists at most 40 entries per directory below the root and drops its deepest lines first, evenly across directories, so the root's own entries go last, and a line over 1,000 units is shortened with an ellipsis.

> The prompt text is kept in English intentionally — future Claude sessions in any language context will be able to execute it, and the output structure matches the English sections of `CLAUDE.md`.

```
You are a **Repository Analyst** performing a one-time deep study of a codebase.
Produce reusable project memory so future sessions can work effectively without
re-exploring the codebase. Persistence is a separate action governed by the
describe_repo response's instruction and the caller's repository instructions.

## Task
Produce a compressed, LLM-consumable repository overview for `{REPO_NAME}`.

## Input (CONTEXT_BUNDLE)
{CONTEXT_BUNDLE}

## Output Format
Produce exactly these sections in this order. Use compressed markdown
(BLUF, atomic paragraphs, no filler).

### Project Identity
One paragraph: name, purpose, primary language, framework, package manager.

### Tech Stack
Bulleted list of key dependencies with version and purpose. Max 15 items.

### Entry Points
Table: path | purpose. Include: main, tests, config, CI/CD, scripts.

### Module Map
Depth-2 directory listing. One line per directory: `path/ — purpose`.
Skip generated/vendor dirs.

### Conventions
Bulleted list: naming, imports, error handling, logging, frontmatter format,
code style.

### Key Workflows
For each script / Make target / npm script: `name — what it does`. Max 10.

### Architecture Patterns
2–3 paragraphs: data flow, key abstractions, dependency injection style,
async patterns.

### Test Strategy
Runner, fixture patterns, mock strategy, coverage config. One paragraph.

### Gotchas
Bulleted list of non-obvious things: env vars needed, startup order,
known limitations, common mistakes.

### Glossary
Table: term | definition. Domain-specific terms only. Max 15.

## Rules
- BLUF: lead every section with the most important fact.
- Compress: no filler ("this project is", "in order to", "it is worth noting").
- Atomic: one paragraph = one idea.
- Concrete: cite file paths and line numbers, not vague references.
- Skip empty sections rather than writing "N/A".
- Total output: {WORD_MIN}–{WORD_MAX} words. Exceeding wastes context; under-shooting loses info.
- Output ONLY the markdown sections above. No preamble, no closing remarks.
```

---

## 6. Step-by-Step Implementation

### Phase 1 — Foundation (1 PR)

1. Create `src/memory/__init__.py` (empty).
2. Create `src/memory/config.py` with constants: `MEMORY_DATA_DIR`, `HISTORY_FILE`, `DESCRIBE_HASH_FILE`, `DESCRIBE_MARKER_BEGIN/END`, `HISTORY_VECTOR_STORE_NAME`, `HISTORY_ROTATION_THRESHOLD_KB = 512`. All paths bound to `REPO_ROOT`/`DATA_DIR` from `src/engine/config.py`.
3. Create `src/memory/managed_section.py` with `upsert_section`, `read_section`, `remove_section`. Port the inline marker editor in `scripts/init_repo.sh` (April 2026) line-by-line, add atomic writes via `tempfile.NamedTemporaryFile` + `os.replace`. Validate marker uniqueness; raise on partial markers.
4. Write `tests/test_managed_section.py`: create, replace, append, partial-marker rejection, content outside markers preserved, atomic write on failure.

### Phase 2 — Describe (1 PR)

5. Create `src/memory/describer.py`:
   - `RepoDescriber.__init__(repo_path)`.
   - `_compute_repo_hash()` — MD5 of: sorted top-level file names, `pyproject.toml` contents, `package.json` contents, depth-1 + depth-2 directory names, first 200 lines of README.md.
   - `_needs_refresh(force) → (bool, hash)` — pattern from `SkillRetriever._needs_reindex` in `src/engine/skills.py`.
   - `_build_context_bundle() → str` — renders the `{{CONTEXT_BUNDLE}}` block: tree (`Path.rglob` with filters, depth ≤ 3, excluding `node_modules`, `.venv`, `__pycache__`, `.git`, `data/`), key file contents, sample `.mdc` frontmatter.
   - `_render_prompt(bundle, repo_name) → str` — substitutes placeholders in the describe prompt template (stored as a multiline constant in the module).
   - `async describe(ctx, force=False) → dict` — orchestrator: if no refresh needed — return cached summary read via `managed_section.read_section`; otherwise build prompt, call `ctx.session.create_message(...)` (sampling), `managed_section.upsert_section(CLAUDE.md, …, generated)`, save hash, return status. Without sampling, or when the sampling call fails, write nothing and return `needs_summary` with the prompt; `write_repo_summary` later persists the model's summary after re-checking the repo hash.
6. Add `describe_repo` and `write_repo_summary` tools to `src/server.py`. Wrap with `@observe` if Langfuse is loaded. Return JSON.
7. Write `tests/test_describer.py`: deterministic hash, refresh-on-change, refresh-skipped-when-unchanged, mocked `ctx.session.create_message` with a pre-built summary, upsert verification, word-count assertion (800–1500).

### Phase 3 — History (1 PR)

8. Create `src/memory/history.py`:
   - `HistoryWriter`: `__init__(history_path)`, `_compute_entry_hash`, `_is_duplicate` (tail-scan last 50), `append_entry` (format → `flock` → atomic append → `maybe_rotate`), `maybe_rotate`.
   - `HistoryReader`: `read_recent(limit, since)` — bottom-up parsing via regex `## {ts} | {id}`.
   - `HistoryStore`: lazy wrapper around `NumpyVectorStore`. `ensure_index()` compares store and file mtime; if stale — re-embeds all entries (or incrementally: only entries whose id is not in the store). `search(query, limit)` embeds the query, returns top-N with distance.
9. Extend `log_interaction` in `src/server.py` to append history entries. Add `read_history`. Both return JSON.
10. Write `tests/test_history.py`: append creates file with header, format roundtrip, dedup, recent read order, `since` filter, rotation triggers + creates archive, lazy semantic index rebuilds on file change (mock embedder).

### Phase 4 — Wiring & Documentation (1 PR)

11. Update `CLAUDE.md` (project root) — short post-flight instruction inside the routing protocol section: *"After completing a meaningful turn, call `log_interaction(intent, action, outcome, files)`. On first session in an unfamiliar repo, call `describe_repo()` first."* Propagated to `~/.claude/CLAUDE.md` on next `init_repo.sh` run.
12. Update `.gitignore`:
    ```
    # history.md and history/ are gitignored by default for privacy.
    history.md
    history/
    ```
13. Update root `README.md` — short "Repository Memory" section with a link to this specification.

### Phase 5 — Optional Follow-ups (separate PRs, out of current scope)

14. **Hooks:** add a `.claude/settings.json` template with a `PostToolUse` hook that reminds Claude to include curated fields in `log_interaction`. Document in the spec, disabled by default.
15. **Memory consolidation:** nightly task that compresses entries older than N days into monthly summaries.
16. **Integration with `init_repo.sh`:** optional `--describe` flag that runs `describe_repo` during first install.

---

## 7. Test Plan

### 7.1 Unit Tests (pytest)

| Test | What it verifies |
|---|---|
| `test_managed_section_create` | File creation with markers and content |
| `test_managed_section_replace` | Replacing existing section, content outside markers untouched |
| `test_managed_section_append` | Append when no markers exist |
| `test_managed_section_partial_markers` | Error on partial markers (only begin or only end) |
| `test_describer_hash_deterministic` | Same repo → same hash |
| `test_describer_hash_changes_on_file_add` | New top-level file → hash changes |
| `test_describer_skips_when_unchanged` | Second call without force → `status:"up-to-date"` |
| `test_describer_force_refresh_overwrites` | `force_refresh=True` → regeneration even with same hash |
| `test_describer_word_count_in_range` | Generated summary fits within 800–1500 words |
| `test_history_append_creates_file` | First call creates `history.md` with frontmatter |
| `test_history_format_roundtrip` | Append → read → all fields match |
| `test_history_dedup_by_hash` | Repeat call with same intent/action/outcome → `status:"duplicate"` |
| `test_history_read_recent_order` | Returns entries in reverse chronological order |
| `test_history_read_since_filter` | Timestamp filtering works |
| `test_history_rotation_triggers` | File > 512 KB → moves to `history/YYYY-MM.md` |
| `test_history_semantic_lazy_index` | Vector store does not exist until first `read_history(query=...)` |
| `test_history_semantic_returns_relevant` | Mock embedder: query returns the most relevant entry |

### 7.2 Live MCP Checks (manual)

1. Start server: `bash scripts/run_tests.sh && python -m src.server`.
2. In a Claude Code session:
   - `describe_repo()` → confirm that `CLAUDE.md` was updated; routing section untouched.
   - Repeat `describe_repo()` → `status:"up-to-date"`.
   - `describe_repo(force_refresh=True)` → regeneration.
   - `log_interaction(...)` with curated `intent="Verify integration", action="Manual test", outcome="passed"` → entry in `history.md`.
   - Repeat same `log_interaction` → `status:"duplicate"`.
   - `read_history(limit=5)` → entry visible.
   - `read_history(query="verify integration")` → semantic match.
3. Regressions: `pytest tests/test_routing.py` — `route_and_load` correctly routes existing test queries.

### 7.3 Quality Metrics

| Metric | Target |
|---|---|
| Word count of describe summary | 800–1500 |
| Size of `CLAUDE.md` after describe | < 15 KB |
| Latency of `log_interaction` (history append) | < 20 ms (no vectorization) |
| Latency of `read_history(query=...)` (cold) | < 500 ms (including initial indexing of ≤ 100 entries) |
| Semantic search accuracy | top-1 matches expected in ≥ 90% of tests |

---

## 8. Open Questions (non-blocking for v1)

- **Categories in `log_interaction`?** Accept an enum `category` (decision/refactor/fix/feature) for filtered reading? **Recommendation:** skip in v1; tags cover this with zero schema rigidity.
- **Git metadata in describe?** Include current branch and last commit? **Recommendation:** yes — append a `## Git State` block at the end of the managed section, regenerated on each refresh.
- **Phase 2 hooks:** opt-in PostToolUse for auto-reminder to include curated fields in `log_interaction`. **Not in scope for v1;** hook contract to be specified in this doc (Phase 5 section).

---

## Appendix A. Affected Files (quick navigation)

**Created:**
- `src/memory/__init__.py`
- `src/memory/config.py` — constants
- `src/memory/managed_section.py` — marker editor (port from the inline editor in `scripts/init_repo.sh`, April 2026)
- `src/memory/describer.py` — `RepoDescriber` + describe prompt template
- `src/memory/history.py` — `HistoryWriter`, `HistoryReader`, `HistoryStore`
- `tests/test_managed_section.py`
- `tests/test_describer.py`
- `tests/test_history.py`

**Modified:**
- `src/server.py` — new `@mcp.tool()` registrations + extended `log_interaction`
- `CLAUDE.md` — added post-flight instruction (one paragraph) inside routing protocol
- `.gitignore` — `history.md` and `history/` gitignored by default
- `README.md` — one paragraph about the memory subsystem with a link to this spec

## Appendix C. Implementation Notes (what actually shipped)

The implementation as of 2026-04-15 matched the spec, apart from the clarifications that emerged during coding (items 1–10). Items 11–16 record deviations and later changes found when this document was checked against the code on 2026-09-30.

1. **Module `src/memory/config.py`** adds constants not explicitly mentioned in the plan: `CLAUDE_MD_FILE`, `HISTORY_ARCHIVE_DIR`, `DESCRIBE_TREE_MAX_DEPTH`, `DESCRIBE_README_HEAD_LINES`, `DESCRIBE_EXCLUDED_DIRS`, `DESCRIBE_WORD_MIN/MAX`. All are derived from values mentioned in the spec (512 KB, 800–1500 words, depth ≤ 3).

2. **CLAUDE.md/history.md hashes are excluded from the repo hash** (`_HASH_EXCLUDED_FILES` in `describer.py`). Without this, `describe_repo` would invalidate its own cache on every run — the side effect of writing to CLAUDE.md changes the top-level filenames.

3. **`RepoDescriber` is split into `plan() / build_prompt() / write_summary()`**. `describe_repo` only reads and returns `needs_summary` for every required refresh; the caller generates the overview and explicitly persists it through `write_repo_summary`. MCP sampling and its server helper were removed. `write_summary` rejects destinations in the running installation/source checkout before creating a lock or cache, including paths selected through aliases; separate linked worktrees remain eligible. The historical implementation steps above retain the original sampling plan.

4. **`HistoryWriter`/`HistoryReader` are pure stdlib**, without numpy. `HistoryStore` (semantic recall) imports `NumpyVectorStore` and the embedder only on the first `search()`. This is critical for NixOS environments: writer/reader work even when numpy cannot load (semantic-store tests are marked `skipif` in that case).

5. **`HistoryStore.search` accepts `embed_query` / `embed_texts` as arguments** (DI). By default they load `src.engine.embedder.*`; in tests a `FakeEmbedder` with deterministic vectors is injected, requiring no real model download.

6. **fcntl wrapper** `_lock_exclusive` / `_unlock` in `history.py` — no-op on Windows so the module imports cross-platform. Stable sidecar lock files were added later for history, managed-section and summary writes (see 4.2); they exclude other processes on Windows too (`LockFileEx`).

7. **Tag normalization:** hashtags without a `#` prefix are automatically prefixed (`"feature"` → `"#feature"`).

8. **Rotation merge:** if `history/YYYY-MM.md` already exists at rotation time (multiple rotations in one month), the new snapshot is appended with a `<!-- merged on rotation -->` separator rather than overwriting the existing archive.

9. **CLI instruction in `CLAUDE.md`** added as item `4. Repository memory (first session per repo)` — a separate section within the Routing Flow to avoid confusion with post-flight step 3. **Removed on 2026-09-20** with the persona continuity protocol: the current managed section (`scripts/templates/routing-protocol-core.md`) requires `log_interaction` at the end of each answer and `describe_repo` at a conversation's first work in a repository (`src/engine/protocol/first-work.md`). The closing message of `scripts/init_repo.sh` and `scripts/init_repo.bat` suggests `describe_repo`, which is also available as the `describe_repo` MCP prompt (optional `force` argument).

10. **README.md** contains a `Repository Memory` section with a link to this spec and a mention of the `.gitignore` opt-out.

11. **Word budget is reported, not enforced** (see 4.1). A summary of at least 200 words with a heading persists even outside the 800–1500 range, as `tests/test_describer.py::TestWriteSummary::test_word_count_below_budget_still_persists` pins. No test requires the range, as 7.1 planned.

12. **Context bundle and hash.** Entry-point file headers, `.mdc` frontmatter samples, a test list and scripts were not added to the context bundle. Both the bundle and the repo hash cover all eleven root manifests listed in section 5, not only `pyproject.toml` and `package.json`.

13. **History index.** `ensure_index()` does not compare mtimes: a changed content fingerprint triggers a refresh that embeds only new or edited entries, and re-embeds every entry when the embedding fingerprint changes or the marker is missing (see the design decisions in section 1). A refresh runs beside the search that needs it, and an interrupted one continues (section 4.2). The index is keyed by workspace and lives in private daemon state over HTTP, or in a leased stdio slot of the installation (temporary storage where process locking is unavailable), not in the client repository.

14. **Marker editor not shared.** The installers never imported `managed_section`; they use `scripts/_helpers/inject_claude_md.py` (see 3.3).

15. **Language tagging** of history entries (planned reuse of `LanguageDetector`) was not implemented. Entries carry only Intent, Action and Outcome, plus optional Files, Tags and Meta lines.

16. **Later tool additions.** `log_interaction` gained client-reported persona attribution and protocol ERROR responses, and all memory tools resolve the client workspace per request (HTTP requires `X-Agents-Workspace`); see 4.3 and [service memory behavior](shared-mcp-daemon.md#memory-and-errors).

17. **Bounded context bundle (#434).** `src/memory/config.py` gained `DESCRIBE_BUNDLE_MAX_CHARS`, `DESCRIBE_TREE_MAX_CHARS`, `DESCRIBE_MANIFESTS_MAX_CHARS`, `DESCRIBE_MANIFEST_MAX_CHARS`, `DESCRIBE_README_MAX_CHARS`, `DESCRIBE_TREE_MAX_ENTRIES_PER_DIR` and `DESCRIBE_LINE_MAX_CHARS`. The bundle is measured in shown units (`src/result_size.py`) so that a `needs_summary` response stays under Claude Code's 50,000-unit inline limit; see section 5.

---

## Appendix B. References (research)

- `https://github.com/raoulbia-ai/claude-recall` — outcome-aware memory, hooks, JIT injection
- `https://github.com/mkreyman/mcp-memory-keeper` — explicit tool surface, checkpoints, channels
- `https://github.com/doobidoo/mcp-memory-service` — autonomous consolidation, knowledge graph
- `https://www.mintlify.com/blog/how-claudes-memory-and-mcp-work` — split native CLAUDE.md vs MCP
