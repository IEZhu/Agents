"""read_history keeps its listings under Claude Code's 50,000-character limit, pages through
what a listing left out, and returns one entry whole by its id (#212)."""
from __future__ import annotations

import json
import os
import sys

import pytest

from src import actuality
from src.engine import config as engine_config
from src.memory import record as turn_record
from src.memory.history import HistoryReader, HistoryStore, HistoryWriter, MachineHistory, set_sync
from src.memory.history_results import LIST_ITEMS, RESULT_BUDGET, TEXTS, dated, listing, preview, to_json
from src.result_size import INLINE_LIMIT, shown_size

# Each character class Claude Code's second JSON escape treats differently: Cyrillic, quotes,
# backslashes and plain ASCII.
SAMPLE = 'Ответ "с кавычками" и C:\\путь\\к\\файлу; plain words follow. '


def long_text(index: int, size: int) -> str:
    return (f"{index:03d} " + SAMPLE * (size // len(SAMPLE) + 1))[:size]


@pytest.fixture
def client_root(tmp_path, monkeypatch):
    root = tmp_path / "client_repo"
    root.mkdir()
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(root))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)  # over HTTP, memory needs a registered workspace
    engine_config._reset_client_repo_root_cache()
    yield root.resolve()
    engine_config._reset_client_repo_root_cache()


def write_entries(root, count: int, intent: int = 1_200, outcome: int = 4_000) -> dict:
    """``count`` entries with long texts; returns (intent, outcome) per entry id."""
    writer = HistoryWriter(str(root / "history.md"), str(root / "history"), rotation_kb=100_000)
    texts = {}
    for index in range(count):
        texts_of = long_text(index, intent), long_text(index, outcome)
        texts[writer.append_entry(texts_of[0], f"Agent: software_engineer {index}", texts_of[1])["entry_id"]] = texts_of
    return texts


@pytest.fixture
def long_history(client_root):
    """Forty entries whose texts alone pass the limit twice over."""
    texts = write_entries(client_root, 40)
    assert sum(len(intent) + len(outcome) for intent, outcome in texts.values()) > 2 * INLINE_LIMIT
    return texts


@pytest.mark.asyncio
async def test_a_default_listing_of_a_long_history_stays_inline(long_history):
    import src.server as server

    text = await server.read_history()
    assert shown_size(text) < INLINE_LIMIT and len(text) < INLINE_LIMIT
    result = json.loads(text)
    assert result["mode"] == "recency" and result["total"] == 20 and "omitted" not in result
    assert "entry_id" in result["instruction"]
    for entry in result["entries"]:
        intent, outcome = long_history[entry["id"]]
        assert entry["truncated"] == {"outcome": len(outcome), "intent": len(intent)}
        assert entry["outcome"].endswith("…") and outcome.startswith(entry["outcome"][:-1])
        assert len(entry["outcome"]) <= TEXTS["outcome"] and len(entry["intent"]) <= TEXTS["intent"]


@pytest.mark.asyncio
async def test_claude_code_counts_the_structured_result_this_listing_was_sized_for(long_history):
    import src.server as server

    # Claude Code shows JSON.stringify(structuredContent) and compares its length with the limit.
    content, structured = await server.mcp.call_tool("read_history", {})
    assert json.loads(content[0].text)["total"] == 20
    assert structured == {"result": content[0].text}
    shown = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
    assert len(shown.encode("utf-16-le")) // 2 == shown_size(content[0].text) <= RESULT_BUDGET


@pytest.mark.asyncio
async def test_an_entry_is_read_whole_by_its_id(long_history):
    import src.server as server

    listed = json.loads(await server.read_history(limit=3))["entries"][1]
    whole = json.loads(await server.read_history(entry_id=listed["id"].upper(), query="ignored", limit=1))
    assert whole["mode"] == "entry" and whole["total"] == 1
    entry = whole["entries"][0]
    assert (entry["intent"], entry["outcome"]) == long_history[listed["id"]]
    assert "truncated" not in entry and "instruction" not in whole

    missing = json.loads(await server.read_history(entry_id="0123456789ab"))
    assert (missing["mode"], missing["total"], missing["entries"]) == ("entry", 0, [])
    malformed = json.loads(await server.read_history(entry_id="2026-10-06"))
    assert malformed["status"] == "error" and "12 hexadecimal" in malformed["error"]


@pytest.mark.asyncio
async def test_offset_reads_the_entries_a_listing_left_out(client_root):
    import src.server as server

    write_entries(client_root, 150, intent=400, outcome=900)
    order = [e.id for e in HistoryReader(str(client_root / "history.md")).read_recent(limit=150)]
    first = json.loads(await server.read_history(limit=150))
    shown = first["total"]
    assert first["omitted"] == 150 - shown > 0
    assert f"offset={shown} and limit={150 - shown}" in first["instruction"]
    assert [entry["id"] for entry in first["entries"]] == order[:shown]
    rest = json.loads(await server.read_history(limit=150 - shown, offset=shown))
    assert [entry["id"] for entry in rest["entries"]] == order[shown:shown + rest["total"]]
    page = json.loads(await server.read_history(limit=5, offset=5))
    assert [entry["id"] for entry in page["entries"]] == order[5:10]


def test_an_entry_archived_by_rotation_is_still_found(tmp_path):
    history = tmp_path / "history.md"
    writer = HistoryWriter(str(history), str(tmp_path / "history"), rotation_kb=1)
    recorded = writer.append_entry("the first intent", "action", "o" * 2_000)  # past 1 KB: rotated at once
    first = recorded["entry_id"]
    assert recorded.get("rotated_to")
    writer.append_entry("the second intent", "action", "outcome")
    reader = HistoryReader(str(history), str(tmp_path / "history"))
    assert first not in {entry.id for entry in reader.read_all()}
    assert reader.find(first).outcome == "o" * 2_000
    assert reader.find("0123456789ab") is None


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="chmod 0 does not block reads here")
def test_an_unreadable_archive_fails_only_a_lookup_that_reads_it(tmp_path):
    """A lookup that needs an archive it cannot read raises; one that ends before it does not.

    ``find`` used to skip such an archive and answer "no such entry", which is the one answer
    a fail-closed read must never give (see test_history_artifact_safety). The archive here is
    from an old month, so the current entry's lookup ends at ``history.md`` without opening it.
    An archive of the current month can still hold a later copy of the current entry, so that
    lookup would open it and raise too.
    """
    history, archive_dir = tmp_path / "history.md", tmp_path / "history"
    writer = HistoryWriter(str(history), str(archive_dir), rotation_kb=100_000)
    current = writer.append_entry("current", "action", "outcome")["entry_id"]
    archived = "abcdef012345"
    archive_dir.mkdir(exist_ok=True)
    archive = archive_dir / "2020-01.md"
    archive.write_text(block(archived, "2020-01-10T10:00:00+00:00"), encoding="utf-8")
    reader = HistoryReader(str(history), str(archive_dir))
    assert reader.find(archived).intent == "same intent"  # readable, the archive answers
    os.chmod(archive, 0)
    try:
        assert reader.find(current).intent == "current"
        with pytest.raises(PermissionError):
            reader.find(archived)
    finally:
        os.chmod(archive, 0o644)


def block(entry_id: str, timestamp: str, machine: str | None = None) -> str:
    lines = [f"## {timestamp} | {entry_id}", "**Intent:** same intent", "**Action:** same action",
             "**Outcome:** same outcome"]
    if machine:
        lines.append(f"**Machine:** {machine}")
    return "\n".join(lines) + "\n\n"


def test_with_sync_a_lookup_shows_the_copy_a_merged_read_shows(tmp_path):
    entry_id = "abcdef012345"
    (tmp_path / "history").mkdir()
    (tmp_path / "history.md").write_text("# History\n\n", encoding="utf-8")
    (tmp_path / "history" / "2026-08.md").write_text(block(entry_id, "2026-08-10T10:00:00+00:00"), encoding="utf-8")
    segment = tmp_path / "2026-10.md"
    segment.write_text(block(entry_id, "2026-10-05T10:00:00+00:00", "machine-b"), encoding="utf-8")

    class Sync:
        def machines(self, history_path):
            return MachineHistory("this-mac", (("machine-b", str(segment)),))

        def appended(self, history_path, entry_id):
            pass

    previous = set_sync(Sync())
    try:
        reader = HistoryReader(str(tmp_path / "history.md"), str(tmp_path / "history"))
        merged = {entry.id: entry for entry in reader.read_merged(Sync().machines(None))}
        found = reader.find(entry_id)
        assert (found.timestamp, found.machine) == (merged[entry_id].timestamp, merged[entry_id].machine)
        assert (found.timestamp, found.machine) == ("2026-08-10T10:00:00+00:00", None)  # this checkout's copy
        (tmp_path / "history" / "2026-08.md").unlink()
        assert reader.find(entry_id).machine == "machine-b"
    finally:
        set_sync(previous)


@pytest.mark.asyncio
async def test_a_short_history_is_listed_as_before(client_root):
    import src.server as server

    writer = HistoryWriter(str(client_root / "history.md"), str(client_root / "history"))
    writer.append_entry("short intent", "short action", "short outcome", tags=["t"])
    result = json.loads(await server.read_history())
    # The dates of #867 are additions: every key from before is there, with the value it had.
    assert set(result) == {"mode", "total", "entries", "workspace", "pid"} | {"now"}
    [entry] = result["entries"]
    stored = HistoryReader(str(client_root / "history.md")).read_all()[0].to_dict()
    assert {name: entry[name] for name in stored} == stored
    assert set(entry) - set(stored) == {"as_of", "as_of_source", "age_days"}


@pytest.mark.asyncio
async def test_a_semantic_listing_previews_its_outcomes(client_root, monkeypatch):
    import src.server as server

    async def ready(name):
        return None

    def search(self, query, limit=5, machine=None, **kwargs):
        return [{"id": f"{index:012x}", "distance": 0.1 * index, "timestamp": "2026-10-07T10:00:00+00:00",
                 "intent": long_text(index, 900), "action": "Agent: software_engineer",
                 "outcome": long_text(index, 8_000), "tags": ["#t"], "machine": None}
                # The tool ranks the whole index (#876), so the fake holds a fixed number of entries.
                for index in range(min(limit, 12))]

    monkeypatch.setattr(server, "_readiness_problem", ready)
    monkeypatch.setattr(HistoryStore, "search", search)
    text = await server.read_history(query="anything", limit=10, offset=2)
    assert shown_size(text) <= RESULT_BUDGET
    result = json.loads(text)
    assert result["mode"] == "semantic" and result["total"] == 10
    for index, entry in enumerate(result["entries"], start=2):
        assert entry["id"] == f"{index:012x}"
        assert entry["truncated"] == {"outcome": 8_000, "intent": 900}
        assert entry["distance"] == pytest.approx(0.1 * index) and entry["tags"] == ["#t"]


# --- dates and the range (#867) -------------------------------------------------------------------

# 2026-12-23T12:00:00Z, the clock the dated tests read.
NOON = 1_798_027_200.0


@pytest.fixture
def at_noon(monkeypatch):
    monkeypatch.setattr(actuality, "clock", lambda: NOON)


def journal(root, *rows) -> None:
    """``history.md`` with one hand-dated block per ``(id, timestamp, intent)``."""
    (root / "history.md").write_text("---\nrepo: r\n---\n" + "".join(
        f"\n## {timestamp} | {entry_id}\n**Intent:** {intent}\n**Action:** a\n**Outcome:** o\n"
        for entry_id, timestamp, intent in rows), encoding="utf-8")


PROBE = (("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00", "release plan one"),
         ("bbbbbbbbbbb2", "2026-11-24T18:30:00+00:00", "release plan two"),
         ("ccccccccccc3", "2026-12-07T00:00:00+00:00", "bake bread"),
         ("ddddddddddd4", "2026-12-09T12:00:00+00:00", "release plan three"))


@pytest.mark.asyncio
async def test_every_answer_carries_the_server_clock(client_root, at_noon, monkeypatch):
    import src.server as server

    async def warming(name):
        return "warming_up"

    journal(client_root, *PROBE)
    monkeypatch.setattr(server, "_readiness_problem", warming)
    answers = [await server.read_history(), await server.read_history(entry_id="ccccccccccc3"),
               await server.read_history(entry_id="0123456789ab"), await server.read_history(entry_id="not-an-id"),
               await server.read_history(query="anything")]
    assert [json.loads(text).get("status") for text in answers] == [None, None, None, "error", "warming_up"]
    assert json.loads(answers[4])["entries"] == json.loads(answers[0])["entries"]  # the newest until a search can run
    assert all(json.loads(text)["now"] == "2026-12-23T12:00:00Z" for text in answers)


@pytest.mark.asyncio
async def test_a_failed_read_still_carries_the_server_clock(client_root, at_noon, monkeypatch):
    import src.server as server

    def broken(self, *args, **kwargs):
        raise OSError("the journal cannot be read")

    monkeypatch.setattr(HistoryReader, "read_recent", broken)
    failed = json.loads(await server.read_history())
    assert (failed["status"], failed["now"]) == ("error", "2026-12-23T12:00:00Z")


@pytest.mark.asyncio
async def test_every_row_says_what_time_it_speaks_of_and_how_old_that_is(client_root, at_noon):
    import src.server as server

    journal(client_root, *PROBE, ("eeeeeeeeeee5", "2026-12-23T09:36:00+00:00", "this morning"),
            ("fffffffffff6", "2026-12-24T12:00:00+00:00", "a clock ahead of the server's"))
    listed = json.loads(await server.read_history())
    rows = {entry["id"]: entry for entry in listed["entries"]}
    assert [rows[key]["age_days"] for key in ("ddddddddddd4", "ccccccccccc3", "eeeeeeeeeee5", "fffffffffff6")] == [
        14.0, 16.5, 0.1, 0.0]
    assert all(entry["as_of_source"] == "entry_time" for entry in rows.values())
    assert rows["ccccccccccc3"]["as_of"] == "2026-12-07T00:00:00Z"
    assert rows["ccccccccccc3"]["timestamp"] == "2026-12-07T00:00:00+00:00"  # the stored spelling stays
    whole = json.loads(await server.read_history(entry_id="aaaaaaaaaaa1"))["entries"][0]
    assert (whole["as_of"], whole["as_of_source"], whole["age_days"]) == ("2026-11-14T09:00:00Z", "entry_time", 39.1)


@pytest.mark.asyncio
async def test_an_entry_whose_heading_is_no_time_is_undated(client_root, at_noon):
    import src.server as server

    journal(client_root, ("aaaaaaaaaaa1", "sometime-in-2026", "a hand-edited heading"))
    [entry] = json.loads(await server.read_history())["entries"]
    assert entry["timestamp"] == "sometime-in-2026"
    assert (entry["as_of"], entry["as_of_source"], entry["age_days"]) == (None, None, None)


@pytest.mark.asyncio
async def test_a_recency_read_honours_until(client_root, at_noon):
    import src.server as server

    journal(client_root, *PROBE)
    # The probe of #867 in a recency read: nothing from November.
    probe = json.loads(await server.read_history(since="2026-12-07"))
    assert [entry["id"] for entry in probe["entries"]] == ["ddddddddddd4", "ccccccccccc3"]
    until = json.loads(await server.read_history(until=" 2026-11-24 "))
    assert [entry["id"] for entry in until["entries"]] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]
    window = json.loads(await server.read_history(since="2026-11-24", until="2026-12-07T00:00:00Z"))
    assert [entry["id"] for entry in window["entries"]] == ["ccccccccccc3", "bbbbbbbbbbb2"]
    assert "range_excluded" not in until and "range_excluded" not in window  # a recency read does not count them
    # Every bounded answer repeats the range as it was read: a bound without a zone was taken as UTC.
    assert probe["range"] == {"since": "2026-12-07T00:00:00Z", "until": None}
    assert until["range"] == {"since": None, "until": "2026-11-24T23:59:59Z"}
    assert window["range"] == {"since": "2026-11-24T00:00:00Z", "until": "2026-12-07T00:00:00Z"}
    zoned = json.loads(await server.read_history(since="2026-12-07T03:00+03:00", until="2026-12-09T15+03:00"))
    assert zoned["range"] == {"since": "2026-12-07T00:00:00Z", "until": "2026-12-09T12:59:59Z"}
    assert [entry["id"] for entry in zoned["entries"]] == ["ddddddddddd4", "ccccccccccc3"]
    # An unbounded read, and an entry read by its id (which ignores the bounds), carry no range.
    assert "range" not in json.loads(await server.read_history())
    assert "range" not in json.loads(await server.read_history(entry_id="ccccccccccc3", until="2026-11-24"))


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"until": "yesterday"}, {"since": "20261207"}, {"since": "2026-12-07", "until": "now"},
                                       {"query": "release plan", "until": "Dec 7"}])
async def test_a_bound_that_names_no_date_is_refused_in_every_mode(client_root, at_noon, monkeypatch, arguments):
    import src.server as server

    journal(client_root, *PROBE)
    monkeypatch.setattr(server, "_readiness_problem", pytest.fail)  # refused before a search is prepared
    refused = json.loads(await server.read_history(**arguments))
    wrong = "since" if arguments.get("since") == "20261207" else "until"
    assert refused["status"] == "error" and refused["error"].startswith(f"{wrong} is an ISO 8601 date or time")
    assert arguments[wrong] in refused["error"] and "entries" not in refused
    assert refused["now"] == "2026-12-23T12:00:00Z" and refused["workspace"]["root"] == str(client_root)


@pytest.mark.asyncio
async def test_an_entry_read_by_its_id_ignores_the_bounds_like_every_other_argument(client_root, at_noon):
    import src.server as server

    journal(client_root, *PROBE)
    whole = json.loads(await server.read_history(entry_id="ccccccccccc3", since="yesterday", until="2020"))
    assert whole["mode"] == "entry" and [entry["id"] for entry in whole["entries"]] == ["ccccccccccc3"]


@pytest.fixture
def fake_model(monkeypatch):
    """The embedder a search loads, replaced by one axis per known phrase: no model is started."""
    import numpy as np

    import src.engine.embedder as embedder
    import src.server as server

    def vector(text):
        out = np.zeros(4, dtype=np.float32)
        out[0 if "release plan" in text.lower() else 1] = 1.0
        return out

    async def ready(name):
        return None

    monkeypatch.setattr(embedder, "embed_query", vector)
    monkeypatch.setattr(embedder, "embed_texts", lambda texts: np.array([vector(text) for text in texts]))
    monkeypatch.setattr(embedder, "_model_fingerprint", "fake-model")
    monkeypatch.setattr(server, "_readiness_problem", ready)
    monkeypatch.setattr(server, "_history_stores", type(server._history_stores)())


@pytest.mark.asyncio
async def test_a_search_honours_since_and_reports_what_the_range_left_out(client_root, at_noon, fake_model):
    """The probe of #867: ``since=2026-12-07`` used to return entries from 14 to 24 November."""
    import src.server as server

    journal(client_root, *PROBE)
    unbounded = json.loads(await server.read_history(query="release plan", limit=2))
    assert unbounded["mode"] == "semantic" and "range_excluded" not in unbounded
    assert {entry["timestamp"][:7] for entry in unbounded["entries"]} >= {"2026-11"}
    probe = json.loads(await server.read_history(query="release plan", since="2026-12-07"))
    assert [entry["id"] for entry in probe["entries"]] == ["ddddddddddd4", "ccccccccccc3"]
    assert all(entry["timestamp"] >= "2026-12-07" for entry in probe["entries"])
    assert probe["range_excluded"] == 2 and probe["now"] == "2026-12-23T12:00:00Z"
    assert probe["range"] == {"since": "2026-12-07T00:00:00Z", "until": None} and "range" not in unbounded
    assert "instruction" not in probe  # nothing was rotated away, so the search covered the whole journal
    assert [entry["age_days"] for entry in probe["entries"]] == [14.0, 16.5]
    assert all(entry["as_of_source"] == "entry_time" and "distance" in entry for entry in probe["entries"])
    until = json.loads(await server.read_history(query="release plan", until="2026-11-30", offset=1))
    assert until["total"] == 1 and until["entries"][0]["timestamp"] < "2026-12" and until["range_excluded"] == 2


@pytest.mark.asyncio
async def test_a_search_whose_range_reaches_into_rotated_months_says_what_it_did_not_cover(client_root, at_noon,
                                                                                         fake_model):
    """The pre-mortem of #867: without library sync a search covers history.md alone, and a bounded
    search that finds nothing in rotated months must say so, not read as an empty period."""
    import src.server as server

    journal(client_root, *PROBE[2:])  # December in history.md
    (client_root / "history").mkdir()
    (client_root / "history" / "2026-11.md").write_text("".join(
        f"\n## {timestamp} | {entry_id}\n**Intent:** {intent}\n**Action:** a\n**Outcome:** o\n"
        for entry_id, timestamp, intent in PROBE[:2]), encoding="utf-8")
    searched = json.loads(await server.read_history(query="release plan", until="2026-11-30"))
    assert (searched["total"], searched["range_excluded"]) == (0, 2)
    assert "history.md alone, whose entries start at 2026-12-07T00:00:00Z" in searched["instruction"]
    assert "without query and with offset 0" in searched["instruction"] and "unsearched_before" not in searched
    assert "raise offset by each page's total until a page comes back with total 0" in searched["instruction"]
    listed = json.loads(await server.read_history(until="2026-11-30"))  # what the note tells the caller to do
    assert [entry["id"] for entry in listed["entries"]] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"] and "instruction" not in listed
    inside = json.loads(await server.read_history(query="release plan", since="2026-12-07"))
    assert inside["total"] == 2 and "instruction" not in inside
    # The note joins the listing's own instruction instead of replacing it.
    journal(client_root, PROBE[2], ("ddddddddddd4", "2026-12-09T12:00:00+00:00", "release plan " + "x" * 2_000))
    long = json.loads(await server.read_history(query="release plan", since="2026-11-01"))
    assert "truncated gives each cut field's full length" in long["instruction"]
    assert "history.md alone" in long["instruction"] and long["total"] == 2


@pytest.mark.asyncio
async def test_a_search_of_an_index_that_could_not_be_refreshed_says_so(client_root, at_noon, fake_model):
    import src.server as server

    class Sync:
        def machines(self, path):
            if len(calls) > 1:
                raise RuntimeError("git config did not answer")
            return MachineHistory("this-mac", ())

    calls = [1]
    journal(client_root, *PROBE[:3])
    previous = set_sync(Sync())
    try:
        assert "instruction" not in json.loads(await server.read_history(query="release plan"))
        journal(client_root, *PROBE)
        calls.append(2)
        stale = json.loads(await server.read_history(query="release plan"))
    finally:
        set_sync(previous)
    assert stale["mode"] == "semantic" and stale["total"] == 3 and "not_refreshed" not in stale
    assert "(git config did not answer): entries added since may be missing" in stale["instruction"]


@pytest.mark.asyncio
async def test_a_search_answers_while_the_index_is_refreshed(client_root, at_noon, fake_model, monkeypatch):
    """#582: it embedded the whole history inside the request, past the client's timeout."""
    import threading

    import src.engine.embedder as embedder
    import src.server as server

    release, vectors = threading.Event(), embedder.embed_texts
    monkeypatch.setattr(embedder, "embed_texts", lambda texts: release.wait(30) and vectors(texts))
    monkeypatch.setattr(server, "WARMUP_WAIT_SECONDS", 0.2)
    journal(client_root, *PROBE)
    try:
        refreshing = json.loads(await server.read_history(query="release plan"))
        assert refreshing["status"] == "warming_up" and refreshing["now"] == "2026-12-23T12:00:00Z"
        assert "being refreshed in the background" in refreshing["error"]
        assert "the newest ones, not matches" in refreshing["error"] and list(refreshing)[:2] == ["status", "error"]
        assert refreshing["mode"] == "recency" and [entry["id"][-1] for entry in refreshing["entries"]] == list("4321")
        narrowed = json.loads(await server.read_history(query="release plan", limit=1, offset=1, until="2026-12-07"))
        assert narrowed["status"] == "warming_up" and [entry["id"] for entry in narrowed["entries"]] == ["bbbbbbbbbbb2"]
        assert narrowed["range"] == {"since": None, "until": "2026-12-07T23:59:59Z"}
    finally:
        release.set()
    monkeypatch.setattr(server, "WARMUP_WAIT_SECONDS", 30)
    assert json.loads(await server.read_history(query="release plan"))["total"] == 4


@pytest.mark.asyncio
async def test_the_newest_entries_in_place_of_matches_are_paged_without_the_query(client_root, monkeypatch):
    """Both reviewers of #1185: the answer said to repeat the call with another offset. With its query, the call
    ranked the matches by then, and the page skipped entries that nobody had shown."""
    import src.server as server

    async def not_ready(_name):
        return "warming_up"

    monkeypatch.setattr(server, "_readiness_problem", not_ready)
    texts = write_entries(client_root, 150)
    first = json.loads(await server.read_history(query="plain words", limit=150, offset=2))
    assert first["status"] == "warming_up" and first["omitted"] > 0
    assert "without query and with offset 0" in first["instruction"] and "offset=" not in first["instruction"]
    assert shown_size(to_json(first)) <= RESULT_BUDGET
    seen, offset = [], 0
    while (rows := json.loads(await server.read_history(limit=150, offset=offset)))["total"]:
        seen += [entry["id"] for entry in rows["entries"]]
        offset += rows["total"]
    assert sorted(seen) == sorted(texts)


def test_dated_rows_keep_a_listing_within_its_budget():
    rows = [dated(row, NOON) for row in entries(500)]
    payload = listing("recency", rows, {"now": actuality.utc(NOON), "pid": 1})
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    shown = payload["total"]
    assert 0 < shown < 500 and payload["omitted"] == 500 - shown
    assert all(entry["as_of_source"] == "entry_time" and entry["age_days"] > 70 for entry in payload["entries"])


def test_a_stub_keeps_its_dates():
    rows = [dated(row, NOON) for row in entries(3)]
    rows[0]["metadata"] = {"_raw": "x" * 60_000}
    [first] = listing("recency", rows, {"pid": 1})["entries"]
    assert (first["as_of"], first["as_of_source"]) == ("2026-10-07T00:00:00Z", "entry_time")
    assert first["age_days"] == rows[0]["age_days"] and not {"as_of", "as_of_source", "age_days"} & set(first["truncated"])


@pytest.mark.asyncio
async def test_an_entry_with_a_lone_surrogate_still_comes_back(client_root):
    import src.server as server

    # A hand-edited Meta line can decode to a lone surrogate, which no transport can encode.
    (client_root / "history.md").write_text(
        '## 2026-10-07T10:00:00+00:00 | abcdef012345\n**Intent:** Привет\n**Action:** a\n**Outcome:** o\n'
        '**Meta:** {"note": "\\ud83d"}\n', encoding="utf-8")
    for text in (await server.read_history(entry_id="abcdef012345"), await server.read_history()):
        text.encode("utf-8")
        assert "Привет" in text  # only the surrogate is escaped
        assert json.loads(text)["entries"][0]["metadata"] == {"note": "\ud83d"}


def entries(count: int, outcome: int = 3_000, files: int = 1):
    return [{"id": f"{index:012x}", "timestamp": f"2026-10-07T{index // 60 % 24:02d}:{index % 60:02d}:00",
             "intent": long_text(index, 500), "action": long_text(index, 400), "outcome": long_text(index, outcome),
             "files": [f"src/file_{n}.py" for n in range(files)], "tags": ["#t"], "metadata": None,
             "machine": None} for index in range(count)]


def test_previews_shrink_before_any_entry_is_left_out():
    payload = listing("recency", entries(60), {"pid": 1})
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    assert payload["total"] == 60 and "omitted" not in payload
    assert max(len(entry["outcome"]) for entry in payload["entries"]) < TEXTS["outcome"]


def test_the_last_entries_are_left_out_when_the_shortest_previews_do_not_fit():
    many = entries(500)
    payload = listing("recency", many, {"pid": 1}, offset=40)
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    shown = payload["total"]
    assert 0 < shown < 500 and payload["omitted"] == 500 - shown
    assert f"{500 - shown} more entries" in payload["instruction"]
    assert f"offset={40 + shown} and limit={500 - shown}" in payload["instruction"]
    assert [entry["id"] for entry in payload["entries"]] == [entry["id"] for entry in many[:shown]]


def test_a_long_list_is_cut_and_does_not_hide_the_entries_after_it():
    rows = entries(20)
    rows[0]["files"] = [f"src/a/very/long/path/to/module_{n:04d}.py" for n in range(920)]
    payload = listing("recency", rows, {"pid": 1})
    assert payload["total"] == 20 and "omitted" not in payload
    first = payload["entries"][0]
    assert len(first["files"]) == LIST_ITEMS and first["truncated"]["files"] == 920


def test_a_preview_with_its_ellipsis_stays_within_its_limit():
    assert len(preview("x" * 1_000, 600)) == 600 and preview("x" * 1_000, 600).endswith("…")
    worded = preview("word " * 200, 300)
    assert len(worded) <= 300 and worded.endswith("word…")


def biggest_record() -> dict:
    """A valid record as close to the byte cap as whole findings get it (#584)."""
    findings = []
    value = {"v": 1, "kind": "report", "session": "s" * 64, "findings": findings}
    for n in range(32):
        findings.append({"slug": f"tool-{n:02d}-" + "x" * 52, "status": "missed", "cause": "not-in-context",
                         "miss_at": "2026-11-19T13:24:14+00:00", "level": "V2"})
        if turn_record.size(value) > turn_record.MAX_BYTES:
            findings.pop()
            break
    stored, problems = turn_record.validate(value)
    assert problems == [] and turn_record.size(stored) > turn_record.MAX_BYTES - 200
    return stored


def test_a_record_at_its_cap_never_makes_an_entry_a_stub():
    record = biggest_record()
    rows = entries(40, files=LIST_ITEMS)
    for row in rows:
        row["metadata"] = {"answer_timestamp": "2026.11.19 13:00:00", "record": record}
    payload = listing("recency", rows, {"pid": 1})
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    shown = payload["entries"]
    assert len(shown) >= 5 and payload["total"] + payload.get("omitted", 0) == 40
    assert all("metadata" not in entry.get("truncated", {}) for entry in shown)
    assert all(entry["metadata"]["record"] == record for entry in shown)
    # One entry at the shortest previews leaves most of the budget: the record alone cannot stub it.
    alone = listing("recency", rows[:1], {"pid": 1})
    assert shown_size(to_json(alone)) < RESULT_BUDGET // 4


@pytest.mark.asyncio
async def test_records_rotated_and_squeezed_are_paged_back_whole_by_tag(client_root):
    import src.server as server

    record = biggest_record()
    writer = HistoryWriter(str(client_root / "history.md"), str(client_root / "history"), rotation_kb=40)
    tagged = []
    for index in range(30):
        tagged.append(writer.append_entry(long_text(index, 1_200), "Flow: thread-close (apply)",
                                          long_text(index, 4_000), tags=["thread-close"],
                                          metadata={"record": record})["entry_id"])
    for index in range(30, 60):
        writer.append_entry(long_text(index, 1_200), "Agent: software_engineer", long_text(index, 4_000))
    assert list((client_root / "history").glob("*.md"))  # most of the closes were rotated away
    seen, offset = [], 0
    while True:
        page = json.loads(await server.read_history(tag="#thread-close", limit=30 - offset, offset=offset))
        assert page["mode"] == "recency" and page["total"] > 0
        seen += page["entries"]
        offset += page["total"]
        if not page.get("omitted"):
            break
    assert sorted(entry["id"] for entry in seen) == sorted(tagged)
    assert all(entry["metadata"]["record"] == record and "truncated" in entry for entry in seen)


def test_an_entry_too_large_even_alone_comes_as_a_stub_and_paging_moves_on():
    rows = entries(5)
    rows[0]["metadata"] = {"_raw": "x" * 60_000}  # a hand-edited Meta line that is not JSON
    payload = listing("recency", rows, {"pid": 1}, offset=7)
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    assert (payload["total"], payload["omitted"]) == (1, 4)
    [first] = payload["entries"]
    assert (first["id"], first["timestamp"]) == (rows[0]["id"], rows[0]["timestamp"])
    assert first["truncated"]["metadata"] > 60_000 and first["truncated"]["outcome"] == 3_000
    assert "offset=8 and limit=4" in payload["instruction"]


def test_a_stub_keeps_its_own_fields_short():
    rows = entries(2)
    rows[0]["metadata"] = {"_raw": "x" * 60_000}
    rows[0]["timestamp"] = "2026-10-07T" + "9" * 60_000  # a hand-edited heading
    rows[0]["machine"] = "m" * 60_000
    payload = listing("recency", rows, {"pid": 1})
    assert shown_size(to_json(payload)) <= RESULT_BUDGET
    [first] = payload["entries"]
    assert first["id"] == rows[0]["id"] and len(first["timestamp"]) <= 100 and len(first["machine"]) <= 100
    assert first["truncated"]["timestamp"] == len(rows[0]["timestamp"]) and first["truncated"]["machine"] == 60_000


@pytest.mark.asyncio
async def test_the_tool_description_fits_claude_codes_limit():
    import src.server as server

    # Claude Code cuts a tool description at 2,048 characters. Python before 3.13 keeps the
    # docstring's four-space indent, so there the description is measured as served. From 3.13
    # the compiler strips that indent, and the bound adds it back to hold a server on an older
    # interpreter to the same limit. Adding it on 3.11 as well counted the indent twice.
    description = {tool.name: tool for tool in await server.mcp.list_tools()}["read_history"].description
    stripped_indent = 4 * description.count("\n") if sys.version_info >= (3, 13) else 0
    assert len(description) + stripped_indent < 2_048
