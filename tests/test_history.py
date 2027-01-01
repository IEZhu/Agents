"""Tests for the history.md writer/reader and the lazy semantic store."""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
from pathlib import Path

import pytest

from src.memory.history import (
    HistoryEntry,
    HistoryReader,
    HistoryStore,
    HistoryWriter,
    IndexRefreshing,
    MachineHistory,
    RangeError,
    range_bounds,
    set_sync,
)


@pytest.fixture
def history_path(tmp_path):
    return str(tmp_path / "history.md")


@pytest.fixture
def writer(tmp_path, history_path):
    return HistoryWriter(
        history_path=history_path,
        archive_dir=str(tmp_path / "history"),
        rotation_kb=512,
    )


# --- Writer ------------------------------------------------------------------

class TestAppend:
    def test_explicit_history_path_keeps_archive_in_the_same_workspace(self, tmp_path):
        history_path = str(tmp_path / "history.md")
        writer = HistoryWriter(history_path=history_path)
        assert Path(writer.archive_dir) == tmp_path / "history"
        assert writer.append_entry("q", "a", "r")["status"] == "recorded"

    def test_creates_file_with_header(self, writer, history_path):
        result = writer.append_entry("intent A", "did A", "ok A")
        assert result["status"] == "recorded"
        assert os.path.exists(history_path)
        with open(history_path) as f:
            content = f.read()
        # YAML frontmatter
        assert content.startswith("---\n")
        assert "format_version:" in content
        # Record
        assert "intent A" in content
        assert "## " in content

    def test_validation_rejects_empty_fields(self, writer):
        result = writer.append_entry("", "x", "y")
        assert result["status"] == "error"

    def test_returns_entry_id(self, writer):
        r1 = writer.append_entry("intent", "action", "outcome")
        r2 = writer.append_entry("intent", "action", "outcome2")
        assert r1["entry_id"] != r2["entry_id"]
        assert len(r1["entry_id"]) == 12

    def test_entry_id_is_deterministic(self, writer):
        r1 = writer.append_entry("intent X", "act X", "out X")
        # Re-instantiate writer to bypass dedup tail-scan
        os.unlink(writer.history_path)
        r2 = writer.append_entry("intent X", "act X", "out X")
        assert r1["entry_id"] == r2["entry_id"]


class TestDedup:
    def test_duplicate_short_circuits(self, writer):
        r1 = writer.append_entry("same", "same", "same")
        r2 = writer.append_entry("same", "same", "same")
        assert r1["status"] == "recorded"
        assert r2["status"] == "duplicate"
        assert r2["entry_id"] == r1["entry_id"]

    def test_outside_dedup_window_rerecords(self, tmp_path, history_path):
        # Tighten window to 1 so the second identical entry slips in once we
        # have appended a different entry between them.
        w = HistoryWriter(history_path=history_path, dedup_tail=1)
        w.append_entry("a", "a", "a")
        w.append_entry("b", "b", "b")
        # 'a' is now outside the 1-entry tail window, so it can be re-recorded
        r = w.append_entry("a", "a", "a")
        assert r["status"] == "recorded"


class TestFormatRoundtrip:
    def test_files_tags_metadata_roundtrip(self, writer):
        writer.append_entry(
            intent="add HistoryStore",
            action="implemented HistoryStore class",
            outcome="tests pass",
            files=["src/memory/history.py", "tests/test_history.py"],
            tags=["feature", "#memory"],
            metadata={"phase": 3, "loc": 250},
        )
        reader = HistoryReader(writer.history_path)
        entries = reader.read_recent(limit=10)
        assert len(entries) == 1
        e = entries[0]
        assert e.intent == "add HistoryStore"
        assert e.files == ["src/memory/history.py", "tests/test_history.py"]
        # Both tag forms ("feature" and "#memory") are stored as #-prefixed
        assert any("memory" in t for t in e.tags)
        assert e.metadata == {"phase": 3, "loc": 250}


class TestRecency:
    def test_recent_order_newest_first(self, writer):
        writer.append_entry("first", "a", "b")
        time.sleep(1.05)  # ISO timestamp resolution is seconds
        writer.append_entry("second", "a", "b")
        time.sleep(1.05)
        writer.append_entry("third", "a", "b")
        reader = HistoryReader(writer.history_path)
        entries = reader.read_recent(limit=10)
        assert [e.intent for e in entries] == ["third", "second", "first"]

    def test_limit_caps_results(self, writer):
        for i in range(5):
            writer.append_entry(f"intent {i}", "a", "b")
            time.sleep(0.01)
        reader = HistoryReader(writer.history_path)
        assert len(reader.read_recent(limit=3)) == 3

    def test_since_filter(self, writer):
        writer.append_entry("old", "a", "b")
        time.sleep(1.05)
        cutoff = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        time.sleep(1.05)
        writer.append_entry("new", "a", "b")
        reader = HistoryReader(writer.history_path)
        entries = reader.read_recent(limit=10, since=cutoff)
        assert [e.intent for e in entries] == ["new"]


def _block(entry_id: str, timestamp: str, tags: tuple = (), metadata: dict | None = None) -> str:
    lines = ["", f"## {timestamp} | {entry_id}", f"**Intent:** {entry_id}", "**Action:** a", "**Outcome:** o"]
    if tags:
        lines.append("**Tags:** " + " ".join(tags))
    if metadata:
        lines.append("**Meta:** " + json.dumps(metadata))
    return "\n".join(lines) + "\n"


@pytest.fixture
def months(tmp_path, history_path):
    """A journal over three months without sync: two archives and history.md (#584)."""
    archive = tmp_path / "history"
    archive.mkdir()
    (archive / "2026-08.md").write_text(
        _block("aaaaaaaaaaa1", "2026-08-10T10:00:00+00:00", ("#thread-close",), {"record": {"v": 1, "kind": "report"}}))
    (archive / "2026-09.md").write_text(
        _block("bbbbbbbbbbb2", "2026-09-10T10:00:00+00:00", ("#thread-closed",))
        + _block("ccccccccccc3", "2026-09-11T10:00:00+00:00", ("#thread-close-x", "#other")))
    Path(history_path).write_text("---\nrepo: r\n---\n"
                                  + _block("ddddddddddd4", "2026-10-05T10:00:00+00:00", ("#thread-close",)))
    return HistoryReader(history_path)


class TestArchivesAndTags:
    def test_recency_reads_the_archives_without_sync_newest_month_first(self, months):
        assert [e.id for e in months.read_recent(limit=10)] == [
            "ddddddddddd4", "ccccccccccc3", "bbbbbbbbbbb2", "aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(limit=2)] == ["ddddddddddd4", "ccccccccccc3"]
        assert [e.id for e in months.read_recent(limit=10, since="2026-09-11")] == ["ddddddddddd4", "ccccccccccc3"]

    def test_newer_entries_that_fill_the_limit_leave_the_archives_unread(self, months, tmp_path):
        (tmp_path / "history" / "2026-08.md").chmod(0)
        try:
            assert [e.id for e in months.read_recent(limit=1)] == ["ddddddddddd4"]
        finally:
            (tmp_path / "history" / "2026-08.md").chmod(0o644)

    @pytest.mark.parametrize("tag", ["thread-close", "#thread-close", "  #thread-close "])
    def test_a_tag_matches_exactly_and_reads_older_months_until_filled(self, months, tag):
        found = months.read_recent(limit=5, tag=tag)
        assert [e.id for e in found] == ["ddddddddddd4", "aaaaaaaaaaa1"]
        assert found[1].metadata == {"record": {"v": 1, "kind": "report"}}
        assert [e.id for e in months.read_recent(limit=1, tag=tag)] == ["ddddddddddd4"]

    def test_a_tag_is_not_a_prefix_or_a_substring(self, months):
        assert [e.id for e in months.read_recent(tag="thread-close-x")] == ["ccccccccccc3"]
        assert months.read_recent(tag="thread") == [] and months.read_recent(tag="close") == []
        assert len(months.read_recent(tag="  ")) == 4 and len(months.read_recent(tag="#")) == 4

    def test_a_record_survives_rotation_whole(self, tmp_path, history_path):
        record = {"v": 1, "kind": "report", "findings": [{"slug": "delegation", "status": "missed",
                                                          "miss_at": "2026-11-19T13:00:00+00:00"}]}
        w = HistoryWriter(history_path, str(tmp_path / "history"), rotation_kb=1)
        archived = w.append_entry("close", "a", "o" * 2_000, tags=["thread-close"], metadata={"record": record})
        w.append_entry("next", "a", "b")
        assert archived["rotated_to"].endswith(".md") and "close" not in Path(history_path).read_text()
        reader = HistoryReader(history_path)
        found, = reader.read_recent(tag="thread-close")
        assert found.id == archived["entry_id"] and found.metadata["record"] == record
        assert reader.find(archived["entry_id"]).metadata["record"] == record


class TestRange:
    """``since`` and ``until`` bound a recency read on both sides (#867)."""

    def test_until_is_a_prefix_that_keeps_its_whole_period(self, months):
        assert [e.id for e in months.read_recent(until="2026-09-10")] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(until="2026-09")] == ["ccccccccccc3", "bbbbbbbbbbb2", "aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(until="2026-09-10T10:00:00+00:00")] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(until="2026-09-10T09:59:59+00:00")] == ["aaaaaaaaaaa1"]
        assert months.read_recent(until="2026-07") == []

    def test_both_bounds_cut_a_window(self, months):
        assert [e.id for e in months.read_recent(since="2026-09-10", until="2026-09-11")] == [
            "ccccccccccc3", "bbbbbbbbbbb2"]
        assert [e.id for e in months.read_recent(since="2026-09-11", until="2026-09-11")] == ["ccccccccccc3"]
        assert months.read_recent(since="2026-09-12", until="2026-09-30") == []
        assert len(months.read_recent(since="  ", until="")) == 4  # blank bounds bound nothing

    def test_until_reads_older_months_until_the_limit_is_filled(self, months):
        # The one entry of history.md is newer than the bound: it must not count towards the limit.
        assert [e.id for e in months.read_recent(limit=1, until="2026-09")] == ["ccccccccccc3"]
        assert [e.id for e in months.read_recent(limit=2, until="2026-09-10")] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]

    def test_a_bound_filters_with_a_tag(self, months):
        assert [e.id for e in months.read_recent(tag="thread-close", until="2026-09")] == ["aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(tag="thread-close", since="2026-09")] == ["ddddddddddd4"]

    @pytest.mark.parametrize("moment", ["2026-09-10T10:00:00Z", "2026-09-10T13:00:00+03:00",
                                        "2026-09-10T05:00:00.250-05:00", "2026-09-10 10:00:00+00:00"])
    def test_a_whole_time_means_the_same_moment_in_any_zone(self, months, moment):
        assert [e.id for e in months.read_recent(since=moment)] == ["ddddddddddd4", "ccccccccccc3", "bbbbbbbbbbb2"]
        assert [e.id for e in months.read_recent(until=moment)] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]

    @pytest.mark.parametrize("moment", ["2026-09-10T10:00:00", "2026-09-10 10:00:00", "2026-09-10 10:00", "2026-09-10T10",
                                        "2026-09-10t10:00"])
    def test_a_time_without_a_zone_is_utcs(self, months, moment):
        assert [e.id for e in months.read_recent(since=moment)] == ["ddddddddddd4", "ccccccccccc3", "bbbbbbbbbbb2"]
        assert [e.id for e in months.read_recent(until=moment)] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]

    @pytest.mark.parametrize("period", ["2026-09-10T10Z", "2026-09-10T10:00z", "2026-09-10T13+03:00", "2026-09-10T15:30+0530",
                                        "2026-09-10T05-05"])
    def test_a_zoned_partial_time_is_read_in_its_zone(self, months, period):
        # Each of these hours and minutes begins at 10:00:00 UTC, the entry's own second, however its zone
        # is spelled. That it also reaches its last second is the next test's and the table's to show.
        assert [e.id for e in months.read_recent(since=period)] == ["ddddddddddd4", "ccccccccccc3", "bbbbbbbbbbb2"]
        assert [e.id for e in months.read_recent(until=period)] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]

    @pytest.mark.parametrize("period", ["2026-09-10T15+05:30", "2026-09-10T15+0530", "2026-09-10T06-03:30"])
    def test_a_zoned_hour_reaches_from_its_first_second_to_its_last(self, months, period):
        # 09:30:00 to 10:29:59 UTC: the entry of 10:00:00 lies inside, after the hour's first second,
        # so an until cut down to that first second would lose it.
        assert [e.id for e in months.read_recent(until=period)] == ["bbbbbbbbbbb2", "aaaaaaaaaaa1"]
        assert [e.id for e in months.read_recent(since=period)] == ["ddddddddddd4", "ccccccccccc3", "bbbbbbbbbbb2"]
        assert [e.id for e in months.read_recent(since=period, until=period)] == ["bbbbbbbbbbb2"]

    def test_a_bound_reads_as_the_first_or_the_last_second_of_its_period(self):
        assert range_bounds("2026-12", "2026-12") == ("2026-12-01T00:00:00", "2026-12-31T23:59:59")
        assert range_bounds("2024", "2024-02") == ("2024-01-01T00:00:00", "2024-02-29T23:59:59")
        assert range_bounds("2026-12-07T10", "2026-12-07T10:30") == ("2026-12-07T10:00:00", "2026-12-07T10:30:59")
        assert range_bounds("2026-12-07T10:00:00.9Z", "2026-12-07T10+05:30") == ("2026-12-07T10:00:00", "2026-12-07T05:29:59")
        assert range_bounds("2026-12-07T10:30+05:30", "2026-12-07T10:30+05:30") == (
            "2026-12-07T05:00:00", "2026-12-07T05:00:59")  # a zoned minute keeps its last second too
        assert range_bounds(" 9999 ", "9999") == ("9999-01-01T00:00:00", "9999-12-31T23:59:59")
        assert range_bounds(None, "  ") == (None, None)

    @pytest.mark.parametrize("value", ["yesterday", "now", "Dec 7", "20261207", "2026-13", "2026-02-30", "2026-12-07Z",
                                       "2026-12-07T24:00", "0000", "2026-12-07T10:00:00+99:00", "2026-12-07T10:00:00 UTC",
                                       "2026-00", "2026-00-07", "2026-12-00", "2026-00-00", "2026-12-00T10:30Z",
                                       "2026-12-07T10:00+00:99", "\u0662\u0660\u0662\u0666-\u0661\u0662-\u0660\u0667",
                                       "\uff12\uff10\uff12\uff16-12-07"])
    def test_a_bound_that_names_no_date_is_refused_not_compared_as_text(self, months, value):
        # Compared as the text it is, such an until kept every entry and such a since kept none or all.
        for argument in ("since", "until"):
            with pytest.raises(RangeError) as refused:
                months.read_recent(**{argument: value})
            assert str(refused.value).startswith(f"{argument} is an ISO 8601 date or time") and value in str(refused.value)

    def test_a_refused_bound_is_repeated_only_in_part(self, months):
        with pytest.raises(RangeError) as refused:
            months.read_recent(until="x" * 5_000)
        assert len(str(refused.value)) < 300

    def test_a_year_alone_is_a_bound(self, months):
        assert len(months.read_recent(since="2026")) == 4 and len(months.read_recent(until="2026")) == 4
        assert months.read_recent(since="2027") == [] and months.read_recent(until="2025") == []


class TestRotation:
    def test_triggers_when_threshold_exceeded(self, tmp_path, history_path):
        archive_dir = str(tmp_path / "history")
        # 1 KB threshold so the test stays fast
        w = HistoryWriter(
            history_path=history_path,
            archive_dir=archive_dir,
            rotation_kb=1,
        )
        # Each entry adds ~150 bytes; ~10 entries should trip the 1 KB threshold.
        rotated_to = None
        for i in range(15):
            r = w.append_entry(f"intent {i}", "action " * 10, "outcome " * 10)
            if "rotated_to" in r:
                rotated_to = r["rotated_to"]
                break
        assert rotated_to is not None
        assert os.path.exists(rotated_to)
        # Fresh history.md exists and contains a pointer to the archive
        assert os.path.exists(history_path)
        with open(history_path) as f:
            content = f.read()
        assert "archived to" in content
        # Archive contains the prior content
        with open(rotated_to) as f:
            archived = f.read()
        assert "intent 0" in archived

    def test_rotation_filename_uses_yyyy_mm(self, tmp_path, history_path):
        w = HistoryWriter(
            history_path=history_path,
            archive_dir=str(tmp_path / "history"),
            rotation_kb=1,
        )
        for i in range(20):
            r = w.append_entry(f"i{i}", "a" * 200, "o" * 200)
            if "rotated_to" in r:
                fname = os.path.basename(r["rotated_to"])
                # YYYY-MM.md
                assert len(fname) == 10
                assert fname[4] == "-"
                assert fname.endswith(".md")
                break
        else:
            pytest.fail("rotation never triggered")


# --- Lazy semantic recall ----------------------------------------------------

class FakeEmbedder:
    """Maps each known phrase to a unit vector pointing along a unique axis.

    Provides deterministic embedding for tests. Imports numpy in __init__
    so the ``skipif`` guard can exclude the entire test class when numpy
    is unavailable.
    """

    def __init__(self, vocabulary: list[str], dim: int = 8):
        import numpy as np
        self.np = np
        unique_vocabulary = list(dict.fromkeys(vocabulary))
        # Ensure dimension is large enough to give each phrase its own axis.
        self.dim = max(dim, len(unique_vocabulary))
        # Deterministic, collision-free axis assignment by enumeration.
        self._axis = {
            phrase: axis for axis, phrase in enumerate(unique_vocabulary)
        }

    def _vec(self, text: str):
        v = self.np.zeros(self.dim, dtype=self.np.float32)
        # Anchor on whichever vocabulary phrase appears in the text; otherwise
        # use the text hash directly.
        for phrase, axis in self._axis.items():
            if phrase.lower() in text.lower():
                v[axis] = 1.0
                return v
        v[hash(text) % self.dim] = 1.0
        return v

    def embed_texts(self, texts):
        return self.np.array([self._vec(t) for t in texts])

    def embed_query(self, text):
        return self._vec(text)


def _numpy_available() -> bool:
    try:
        import numpy  # noqa: F401
        return True
    except Exception:
        return False


# Skip semantic tests when numpy can't load (NixOS-without-nix-ld scenario);
# the writer/reader tests above stay valid.
@pytest.mark.skipif(not _numpy_available(), reason="numpy unavailable in this env")
class TestSemanticStore:
    def test_index_lazy_until_search(self, tmp_path, writer):
        writer.append_entry("first", "a", "b")
        writer.append_entry("second", "x", "y")
        store_dir = str(tmp_path / "memory_data")
        # No file on disk yet
        assert not os.path.exists(os.path.join(store_dir, "history_store.npz"))
        # Construct without searching — still nothing on disk
        store = HistoryStore(history_path=writer.history_path, data_dir=store_dir)
        assert not os.path.exists(os.path.join(store_dir, "history_store.npz"))

    def test_search_returns_relevant(self, tmp_path, writer):
        writer.append_entry(
            intent="add semantic recall",
            action="wired NumpyVectorStore",
            outcome="search returns relevant entries",
        )
        time.sleep(0.05)
        writer.append_entry(
            intent="bake bread",
            action="kneaded the dough",
            outcome="loaf was tasty",
        )
        store_dir = str(tmp_path / "memory_data")
        store = HistoryStore(history_path=writer.history_path, data_dir=store_dir)

        embedder = FakeEmbedder(["semantic recall", "bake bread"])
        results = store.search(
            "semantic recall",
            limit=2,
            embed_query=embedder.embed_query,
            embed_texts=embedder.embed_texts,
        )
        assert len(results) >= 1
        # Top hit must be the semantic-recall entry
        assert "semantic recall" in results[0]["intent"].lower()
        # Its action and outcome come back from the stored document, which stays internal (#212).
        assert (results[0]["action"], results[0]["outcome"]) == ("wired NumpyVectorStore", "search returns relevant entries")
        assert "document" not in results[0]

    def test_a_tag_keeps_only_the_nearest_entries_carrying_it(self, tmp_path, writer):
        writer.append_entry("semantic recall one", "a", "b", tags=["thread-close"])
        writer.append_entry("semantic recall two", "a", "c", tags=["other"])
        writer.append_entry("bake bread", "a", "d", tags=["thread-close"])
        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["semantic recall", "bake bread"])
        results = store.search("semantic recall", limit=1, embed_query=embedder.embed_query,
                               embed_texts=embedder.embed_texts, tag="#thread-close")
        assert [r["intent"] for r in results] == ["semantic recall one"]
        both = store.search("semantic recall", limit=5, embed_query=embedder.embed_query,
                            embed_texts=embedder.embed_texts, tag="thread-close")
        assert sorted(r["intent"] for r in both) == ["bake bread", "semantic recall one"]

    @pytest.fixture
    def november_and_december(self, tmp_path, history_path):
        """The probe of #867: entries from 14 to 24 November, which a search for them ranks first,
        and two from 7 and 9 December."""
        Path(history_path).write_text("---\nrepo: r\n---\n" + "".join((
            _block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00", ("#probe",)).replace("**Intent:** aaaaaaaaaaa1",
                                                                                     "**Intent:** release plan one"),
            _block("bbbbbbbbbbb2", "2026-11-24T18:30:00+00:00").replace("**Intent:** bbbbbbbbbbb2",
                                                                        "**Intent:** release plan two"),
            _block("ccccccccccc3", "2026-12-07T00:00:00+00:00", ("#probe",)).replace("**Intent:** ccccccccccc3",
                                                                                     "**Intent:** bake bread"),
            _block("ddddddddddd4", "2026-12-09T12:00:00+00:00").replace("**Intent:** ddddddddddd4",
                                                                        "**Intent:** release plan three"))))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["release plan", "bake bread"])

        def search(**arguments):
            counts = {}
            found = store.search("release plan", embed_query=embedder.embed_query, embed_texts=embedder.embed_texts,
                                 counts=counts, **arguments)
            return [row["id"] for row in found], counts
        return search

    def test_a_search_honours_since(self, november_and_december):
        ids, counts = november_and_december(limit=5, since="2026-12-07")
        # Only December, although both November entries are nearer to the query than the bread.
        assert ids == ["ddddddddddd4", "ccccccccccc3"] and counts == {"range_excluded": 2}
        unbounded, counts = november_and_december(limit=5)
        assert len(unbounded) == 4 and unbounded[-1] == "ccccccccccc3" and counts == {}

    def test_a_search_honours_until_and_both_bounds(self, november_and_december):
        ids, counts = november_and_december(limit=5, until="2026-11-24")
        assert sorted(ids) == ["aaaaaaaaaaa1", "bbbbbbbbbbb2"] and counts == {"range_excluded": 2}
        ids, counts = november_and_december(limit=5, since="2026-11-20", until="2026-12-07")
        assert sorted(ids) == ["bbbbbbbbbbb2", "ccccccccccc3"] and counts == {"range_excluded": 2}
        assert november_and_december(limit=5, since="2027") == ([], {"range_excluded": 4})

    def test_the_count_goes_on_past_a_full_page_and_covers_only_what_a_tag_keeps(self, november_and_december):
        ids, counts = november_and_december(limit=1, until="2026-12-07")
        assert len(ids) == 1 and ids[0] in ("aaaaaaaaaaa1", "bbbbbbbbbbb2") and counts == {"range_excluded": 1}
        ids, counts = november_and_december(limit=5, since="2026-12-07", tag="probe")
        assert ids == ["ccccccccccc3"] and counts == {"range_excluded": 1}

    def test_a_search_refuses_a_bound_that_names_no_date_before_it_reads_anything(self, tmp_path, history_path):
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        counts = {}
        with pytest.raises(RangeError):
            store.search("anything", until="yesterday", counts=counts, embed_query=pytest.fail,
                         embed_texts=pytest.fail)
        assert counts == {} and not (tmp_path / "memory_data").exists()

    @pytest.fixture
    def rotated(self, tmp_path, history_path):
        """A journal whose November went to the archive: without sync a search covers December alone."""
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-11.md").write_text(
            _block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00").replace("**Intent:** aaaaaaaaaaa1",
                                                                        "**Intent:** release plan one")
            + _block("bbbbbbbbbbb2", "2026-11-24T18:30:00+00:00").replace("**Intent:** bbbbbbbbbbb2",
                                                                          "**Intent:** release plan two"))
        Path(history_path).write_text("---\nrepo: r\n---\n" + "".join((
            _block("ccccccccccc3", "2026-12-07T00:00:00+00:00").replace("**Intent:** ccccccccccc3",
                                                                        "**Intent:** bake bread"),
            _block("ddddddddddd4", "2026-12-09T12:00:00+00:00").replace("**Intent:** ddddddddddd4",
                                                                        "**Intent:** release plan three"))))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["release plan", "bake bread"])

        def search(**arguments):
            counts = {}
            found = store.search("release plan", limit=5, embed_query=embedder.embed_query,
                                 embed_texts=embedder.embed_texts, counts=counts, **arguments)
            return sorted(row["id"] for row in found), counts
        return search

    def test_a_search_says_when_its_range_reaches_into_archives_it_does_not_hold(self, rotated):
        """The pre-mortem of #867: an empty page must not read as "nothing was recorded then"."""
        assert rotated(until="2026-11-30") == ([], {"range_excluded": 2, "unsearched_before": "2026-12-07T00:00:00"})
        assert rotated(since="2026-11-20") == (["ccccccccccc3", "ddddddddddd4"],
                                               {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"})
        assert rotated(until="2026-12-08")[1] == {"range_excluded": 1, "unsearched_before": "2026-12-07T00:00:00"}
        # The newest archived entry is 24 November 18:30:00, and a bound at that very second reaches it.
        assert rotated(since="2026-11-24T18:30:00")[1] == {"range_excluded": 0,
                                                          "unsearched_before": "2026-12-07T00:00:00"}

    def test_a_range_inside_the_index_or_no_range_says_nothing_of_archives(self, rotated):
        assert rotated(since="2026-12-07") == (["ccccccccccc3", "ddddddddddd4"], {"range_excluded": 0})
        # The archive of November holds nothing later than its newest entry, 24 November 18:30:00,
        # so these ranges are covered although they start before the oldest indexed entry.
        assert rotated(since="2026-12-02") == (["ccccccccccc3", "ddddddddddd4"], {"range_excluded": 0})
        assert rotated(since="2026-11-24T18:30:01") == (["ccccccccccc3", "ddddddddddd4"], {"range_excluded": 0})
        assert rotated(since="2026-12-08", until="2026-12-31") == (["ddddddddddd4"], {"range_excluded": 1})
        assert rotated() == (["ccccccccccc3", "ddddddddddd4"], {})

    def test_an_index_emptied_by_rotation_says_so(self, tmp_path, history_path):
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-11.md").write_text(_block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00"))
        Path(history_path).write_text("---\nrepo: r\n---\n")
        counts = {}
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        assert store.search("anything", until="2026-11-30", counts=counts, embed_query=pytest.fail,
                            embed_texts=pytest.fail) == []
        assert counts == {"range_excluded": 0, "unsearched_before": ""}

    def test_a_rotation_that_finishes_before_the_index_reads_history_is_still_announced(
            self, tmp_path, history_path, monkeypatch):
        """CodeRabbit on #1050: no archive exists when the search starts, and a rotation finishes
        before the index reads history.md, so the index is empty and the archive must count."""
        Path(history_path).write_text("---\nrepo: r\n---\n" + _block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00"))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        read_index = store._ensure

        def rotate_then_read(machines, embed_texts=None):
            (tmp_path / "history").mkdir()
            (tmp_path / "history" / "2026-11.md").write_text(_block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00"))
            Path(history_path).write_text("---\nrepo: r\n---\n")
            return read_index(machines, embed_texts)

        monkeypatch.setattr(store, "_ensure", rotate_then_read)
        counts = {}
        assert store.search("anything", until="2026-11-30", counts=counts, embed_query=pytest.fail,
                            embed_texts=pytest.fail) == []
        assert counts == {"range_excluded": 0, "unsearched_before": ""}

    def test_a_pending_rotation_without_an_archive_is_announced(self, tmp_path, history_path):
        """CodeRabbit on #1050: an interrupted first rotation leaves November in history.md.rotating
        before history/ exists; the index reads history.md alone, so the range is not covered."""
        Path(history_path + ".rotating").write_text("---\nrepo: r\n---\n" + "".join((
            _block("aaaaaaaaaaa1", "2026-11-14T09:00:00+00:00").replace("**Intent:** aaaaaaaaaaa1",
                                                                        "**Intent:** release plan one"),
            _block("bbbbbbbbbbb2", "2026-11-24T18:30:00+00:00").replace("**Intent:** bbbbbbbbbbb2",
                                                                        "**Intent:** release plan two"))))
        Path(history_path).write_text("---\nrepo: r\n---\n" + _block(
            "ccccccccccc3", "2026-12-07T00:00:00+00:00").replace("**Intent:** ccccccccccc3",
                                                                 "**Intent:** release plan three"))
        assert not (tmp_path / "history").exists()
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["release plan"])
        counts = {}
        assert store.search("release plan", limit=5, until="2026-11-30", counts=counts,
                            embed_query=embedder.embed_query, embed_texts=embedder.embed_texts) == []
        assert counts == {"range_excluded": 1, "unsearched_before": "2026-12-07T00:00:00"}
        counts = {}  # the pending file's reach is not read, so a range inside the index is announced too
        store.search("release plan", limit=5, since="2026-12-07", counts=counts,
                     embed_query=embedder.embed_query, embed_texts=embedder.embed_texts)
        assert counts == {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"}

    def test_an_adopted_older_entry_does_not_hide_the_archives(self, tmp_path, history_path):
        """CodeRabbit on #1050: a turn moved in from the fallback journal keeps its time, so
        history.md can start on 1 November while 14 November lies in the archive."""
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-11.md").write_text(_block("bbbbbbbbbbb2", "2026-11-14T09:00:00+00:00"))
        Path(history_path).write_text("---\nrepo: r\n---\n" + "".join((
            _block("ccccccccccc3", "2026-12-07T00:00:00+00:00"),
            _block("aaaaaaaaaaa1", "2026-11-01T08:00:00+00:00"))))  # adopted last, with its own time
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["anything"])
        counts = {}
        assert store.search("anything", limit=5, since="2026-11-10", until="2026-11-30", counts=counts,
                            embed_query=embedder.embed_query, embed_texts=embedder.embed_texts) == []
        assert counts == {"range_excluded": 2, "unsearched_before": "2026-11-01T08:00:00"}

    def test_the_newest_archive_bounds_the_older_ones(self, tmp_path, history_path):
        """Review of #1050: September's archive ends before November's month begins, so a range
        from 15 October reaches November's archive, which only the newest name tells."""
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-09.md").write_text(_block("aaaaaaaaaaa1", "2026-09-10T09:00:00+00:00"))
        (tmp_path / "history" / "2026-11.md").write_text(_block("bbbbbbbbbbb2", "2026-11-14T09:00:00+00:00"))
        Path(history_path).write_text("---\nrepo: r\n---\n" + _block("ccccccccccc3", "2026-12-07T00:00:00+00:00"))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["anything"])
        counts = {}
        store.search("anything", limit=5, since="2026-10-15", counts=counts,
                     embed_query=embedder.embed_query, embed_texts=embedder.embed_texts)
        assert counts == {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"}

    def test_an_archive_whose_own_month_was_deleted_does_not_hide_the_older_ones(self, tmp_path, history_path):
        """An entry deleted from an archive leaves its name: November's archive may then hold only
        an October entry older than October's archive holds, so only the month bounds them."""
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-10.md").write_text(_block("aaaaaaaaaaa1", "2026-10-20T09:00:00+00:00"))
        (tmp_path / "history" / "2026-11.md").write_text(_block("bbbbbbbbbbb2", "2026-10-05T09:00:00+00:00"))
        Path(history_path).write_text("---\nrepo: r\n---\n" + _block("ccccccccccc3", "2026-12-07T00:00:00+00:00"))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["anything"])
        counts = {}
        store.search("anything", limit=5, since="2026-10-15", counts=counts,
                     embed_query=embedder.embed_query, embed_texts=embedder.embed_texts)
        assert counts == {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"}

    def test_a_rotation_inside_this_month_does_not_announce_the_days_after_it(self, tmp_path, history_path):
        """Review of #1050: a rotation on 3 December names its archive 2026-12, and a search of
        the days after it is covered by the index, so it says nothing of archives."""
        (tmp_path / "history").mkdir()
        (tmp_path / "history" / "2026-12.md").write_text(_block("aaaaaaaaaaa1", "2026-12-03T09:00:00+00:00"))
        Path(history_path).write_text("---\nrepo: r\n---\n" + "".join((
            _block("bbbbbbbbbbb2", "2026-12-10T09:00:00+00:00"),
            _block("ccccccccccc3", "2026-12-20T09:00:00+00:00"))))
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        embedder = FakeEmbedder(["anything"])
        counts = {}
        store.search("anything", limit=5, since="2026-12-15", counts=counts,
                     embed_query=embedder.embed_query, embed_texts=embedder.embed_texts)
        assert counts == {"range_excluded": 1}
        counts = {}
        store.search("anything", limit=5, since="2026-12-03", counts=counts,
                     embed_query=embedder.embed_query, embed_texts=embedder.embed_texts)
        assert counts == {"range_excluded": 0, "unsearched_before": "2026-12-10T09:00:00"}

    def test_an_archive_that_cannot_be_read_is_announced(self, rotated, monkeypatch):
        """A range inside the newest archive's month needs that archive's newest entry; when it
        cannot be read, the reach is unknown and the search says so."""
        import src.memory.history as history

        assert rotated(since="2026-11-25") == (["ccccccccccc3", "ddddddddddd4"], {"range_excluded": 0})

        def refused(path, **options):
            raise PermissionError(path)

        monkeypatch.setattr(history, "parsed_file", refused)
        assert rotated(since="2026-11-25") == (["ccccccccccc3", "ddddddddddd4"],
                                               {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"})

    def test_a_merged_history_searches_its_archives_and_says_nothing(self, rotated, history_path):
        class Sync:
            def machines(self, path):
                return MachineHistory("this-mac", ())

            def appended(self, path, entry_id):
                pass

        previous = set_sync(Sync())
        try:
            # With library sync the index holds the archives too: November is found, not announced.
            assert rotated(until="2026-11-30") == (["aaaaaaaaaaa1", "bbbbbbbbbbb2"], {"range_excluded": 2})
        finally:
            set_sync(previous)

    def test_an_archive_directory_that_cannot_be_listed_does_not_fail_a_search(self, rotated, tmp_path, monkeypatch):
        """CodeRabbit on #1050: its reach is unknown, and a recency read reports it as an error, so
        the search answers and says that it covers history.md alone, even for a range inside it."""
        import src.memory.history as history

        def refused(directory, **options):
            raise PermissionError("journal archive directory must not be a link")

        monkeypatch.setattr(history, "_archive_names", refused)
        assert rotated(until="2026-12-08") == (["ccccccccccc3"],
                                               {"range_excluded": 1, "unsearched_before": "2026-12-07T00:00:00"})
        assert rotated(since="2026-12-07") == (["ccccccccccc3", "ddddddddddd4"],
                                               {"range_excluded": 0, "unsearched_before": "2026-12-07T00:00:00"})

    def test_an_empty_index_excludes_nothing(self, tmp_path, history_path):
        Path(history_path).write_text("---\nrepo: r\n---\n")
        counts = {}
        store = HistoryStore(history_path=history_path, data_dir=str(tmp_path / "memory_data"))
        assert store.search("anything", since="2026-12-07", counts=counts, embed_query=pytest.fail,
                            embed_texts=pytest.fail) == []
        assert counts == {"range_excluded": 0}

    def test_index_rebuilds_on_file_change(self, tmp_path, writer):
        writer.append_entry("seed", "a", "b")
        store_dir = str(tmp_path / "memory_data")
        store = HistoryStore(history_path=writer.history_path, data_dir=store_dir)
        embedder = FakeEmbedder(["seed", "fresh"])
        store.search(
            "seed",
            limit=1,
            embed_query=embedder.embed_query,
            embed_texts=embedder.embed_texts,
        )
        npz_path = os.path.join(store_dir, "history_store.npz")
        assert os.path.exists(npz_path)
        first_mtime = os.path.getmtime(npz_path)

        # Append new entry; ensure history.md mtime is strictly newer
        time.sleep(1.05)
        writer.append_entry("fresh", "x", "y")
        os.utime(writer.history_path, None)

        results = store.search(
            "fresh",
            limit=1,
            embed_query=embedder.embed_query,
            embed_texts=embedder.embed_texts,
        )
        assert results
        assert "fresh" in results[0]["intent"].lower()
        # Store file was rewritten
        assert os.path.getmtime(npz_path) >= first_mtime


@pytest.mark.skipif(not _numpy_available(), reason="numpy unavailable in this env")
class TestIncrementalIndex:
    """After the first build, only new or edited entries are embedded (#157)."""

    @pytest.fixture(autouse=True)
    def unloaded_model(self, monkeypatch):
        # Earlier tests may load the real model; these tests label the index
        # with the fingerprint they set, as a process that has not loaded one.
        import src.engine.embedder as embedder

        monkeypatch.setattr(embedder, "_model_fingerprint", None)

    @pytest.fixture
    def embedded(self):
        return []

    @pytest.fixture
    def search(self, tmp_path, writer, embedded):
        embedder = FakeEmbedder(["alpha", "beta", "gamma", "delta"])

        def embed_texts(texts):
            embedded.append(list(texts))
            return embedder.embed_texts(texts)

        def run(query="alpha"):
            store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
            return store.search(query, limit=5, embed_query=embedder.embed_query, embed_texts=embed_texts)

        return run

    @pytest.fixture
    def seeded(self, writer, search, embedded):
        for intent in ("alpha", "beta", "gamma"):
            writer.append_entry(intent, "act", "out")
        search()
        assert [len(batch) for batch in embedded] == [3]
        embedded.clear()

    def test_append_embeds_only_the_new_entry(self, writer, search, embedded, seeded):
        writer.append_entry("delta", "act", "out")

        results = search("delta")

        assert len(embedded) == 1 and len(embedded[0]) == 1
        assert embedded[0][0].startswith("Intent: delta")
        assert results[0]["intent"] == "delta"
        # Reused vectors stay attached to their own entries.
        for intent in ("alpha", "beta", "gamma"):
            assert search(intent)[0]["intent"] == intent
        assert len(search("alpha")) == 4
        assert len(embedded) == 1

    def test_unchanged_history_makes_no_embedding_call(self, search, embedded, seeded):
        search()
        assert embedded == []

    def test_changed_fingerprint_reembeds_everything(self, writer, search, embedded, seeded, monkeypatch):
        import src.engine.fingerprint as fingerprint_module

        monkeypatch.setattr(fingerprint_module, "fingerprint", lambda model=None: "other-model")
        writer.append_entry("delta", "act", "out")

        search()

        assert [len(batch) for batch in embedded] == [4]

    def test_marker_names_the_model_that_embedded(self, tmp_path, writer, search, embedded, seeded, monkeypatch):
        import src.engine.embedder as embedder
        import src.engine.fingerprint as fingerprint_module

        marker = tmp_path / "memory_data" / ".history_fingerprint"
        loaded = marker.read_text().partition(":")[2]
        # This process loaded its model earlier; another process has since
        # downloaded a newer snapshot into the shared model cache.
        monkeypatch.setattr(embedder, "_model_fingerprint", loaded)
        monkeypatch.setattr(fingerprint_module, "fingerprint", lambda model=None: "newer-snapshot")
        writer.append_entry("delta", "act", "out")

        search()

        assert [len(batch) for batch in embedded] == [1]
        assert marker.read_text().endswith(":" + loaded)

        # After a restart the newer snapshot is loaded: every entry is re-embedded.
        monkeypatch.setattr(embedder, "_model_fingerprint", "newer-snapshot")
        embedded.clear()

        search()

        assert [len(batch) for batch in embedded] == [4]
        assert marker.read_text().endswith(":newer-snapshot")

    def test_search_rechecks_the_index_for_a_model_its_query_loaded(self, tmp_path, writer, embedded, seeded, monkeypatch):
        import src.engine.embedder as embedder

        marker = tmp_path / "memory_data" / ".history_fingerprint"
        fake = FakeEmbedder(["alpha", "beta", "gamma", "delta"])

        def embed_query(text):
            # The first query loads a snapshot newer than the cached fingerprint.
            monkeypatch.setattr(embedder, "_model_fingerprint", "newer-snapshot")
            return fake.embed_query(text)

        def embed_texts(texts):
            embedded.append(list(texts))
            return fake.embed_texts(texts)

        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        results = store.search("alpha", limit=5, embed_query=embed_query, embed_texts=embed_texts)

        assert [len(batch) for batch in embedded] == [3]
        assert marker.read_text().endswith(":newer-snapshot")
        assert results[0]["intent"] == "alpha"

    def test_reuse_reads_the_vectors_the_marker_describes(self, tmp_path, writer, embedded, seeded):
        import numpy as np

        fake = FakeEmbedder(["alpha", "beta", "gamma", "delta"])

        def embed_texts(texts):
            embedded.append(list(texts))
            return fake.embed_texts(texts)

        long_lived = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        long_lived.ensure_index(embed_texts=embed_texts)
        # Its copy no longer matches the store file the marker describes, as
        # after another process rewrote that file.
        memory = long_lived._store
        ids, documents, metadatas = list(memory._ids), list(memory._documents), list(memory._metadatas)
        vectors = memory.get_embeddings(ids)
        memory.replace(ids=ids, embeddings=np.stack([vectors[i] for i in reversed(ids)]),
                       documents=documents, metadatas=metadatas)
        writer.append_entry("delta", "act", "out")

        results = long_lived.search("alpha", limit=5, embed_query=fake.embed_query, embed_texts=embed_texts)

        assert [len(batch) for batch in embedded] == [1]
        assert results[0]["intent"] == "alpha"

    def test_a_search_reads_the_index_another_process_has_refreshed(self, tmp_path, writer, search, embedded, seeded):
        """The marker matched the history, so a store that had loaded the index before went on with its old copy."""
        fake = FakeEmbedder(["alpha", "beta", "gamma", "delta"])
        long_lived = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        long_lived.ensure_index(embed_texts=fake.embed_texts)
        writer.append_entry("delta", "act", "out")
        search("delta")

        assert long_lived.search("delta", embed_query=fake.embed_query, embed_texts=fake.embed_texts)[0]["intent"] == "delta"

    def test_a_search_of_a_project_without_history_creates_no_index_directory(self, tmp_path):
        store = HistoryStore(history_path=str(tmp_path / "history.md"), data_dir=str(tmp_path / "memory_data"))

        assert store.search("alpha") == []
        assert not (tmp_path / "memory_data").exists()

    @pytest.mark.parametrize("history", ["missing", "header only"])
    def test_empty_history_returns_nothing_without_the_model(self, tmp_path, writer, embedded, seeded, history):
        if history == "missing":
            os.remove(writer.history_path)
        else:  # as rotation leaves it
            text = Path(writer.history_path).read_text(encoding="utf-8")
            Path(writer.history_path).write_text(text[:text.index("\n## ") + 1], encoding="utf-8")

        def embed_query(text):
            raise AssertionError("an empty history must not load the model")

        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))

        assert store.search("alpha", embed_query=embed_query, embed_texts=embed_query) == []
        assert store._store.count() == 0

    def test_interrupted_rebuild_does_not_vouch_for_saved_vectors(
        self, tmp_path, writer, search, embedded, seeded, monkeypatch
    ):
        import src.daemon.state as state_module
        import src.engine.embedder as embedder
        import src.engine.fingerprint as fingerprint_module

        current = fingerprint_module.fingerprint()
        with monkeypatch.context() as crash:
            crash.setattr(fingerprint_module, "fingerprint", lambda model=None: "other-model")
            crash.setattr(state_module, "atomic_private", lambda *args: (_ for _ in ()).throw(OSError("crash")))
            writer.append_entry("delta", "act", "out")
            with pytest.raises(OSError):
                search()
        assert not (tmp_path / "memory_data" / ".history_fingerprint").exists()
        embedded.clear()

        assert fingerprint_module.fingerprint() == current
        assert embedder._model_fingerprint is None  # class isolation still applies
        search()

        assert [len(batch) for batch in embedded] == [4]

    def test_an_interrupted_refresh_keeps_the_vectors_it_had(self, tmp_path, writer, search, embedded, seeded):
        """Its marker used to go before the refresh began, so a service stopped while it embedded one
        new entry embedded the whole history again at the next search."""
        writer.append_entry("delta", "act", "out")
        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        with pytest.raises(KeyboardInterrupt):
            store.ensure_index(embed_texts=lambda texts: (_ for _ in ()).throw(KeyboardInterrupt))

        assert len(search("delta")) == 4
        assert [len(batch) for batch in embedded] == [1]

    @pytest.mark.parametrize("change", ["first build", "new model"])
    def test_an_interrupted_build_goes_on_from_its_last_save(self, tmp_path, writer, search, embedded, change,
                                                             monkeypatch):
        import src.engine.fingerprint as fingerprint_module
        import src.memory.history as history

        for intent in ("alpha", "beta", "gamma", "delta"):
            writer.append_entry(intent, "act", "out")
        if change == "new model":
            search()
            embedded.clear()
            monkeypatch.setattr(fingerprint_module, "fingerprint", lambda model=None: "other-model")
        monkeypatch.setattr(history, "EMBED_AT_ONCE", 1)
        monkeypatch.setattr(history, "CHECKPOINT_SECONDS", 0)
        fake = FakeEmbedder(["alpha", "beta", "gamma", "delta"])
        done = []

        def interrupted(texts):
            if len(done) == 3:
                raise KeyboardInterrupt
            done.extend(texts)
            return fake.embed_texts(texts)

        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        with pytest.raises(KeyboardInterrupt):
            store.ensure_index(embed_texts=interrupted)

        assert {entry["intent"] for entry in search()} == {"alpha", "beta", "gamma", "delta"}
        assert len(embedded) == 1 and embedded[0][0] not in done
        assert search("delta")[0]["intent"] == "delta" and len(embedded) == 1  # and the index is whole again

    def test_tag_edit_reembeds_only_that_entry(self, writer, search, embedded, seeded):
        text = Path(writer.history_path).read_text(encoding="utf-8")
        text = text.replace("**Intent:** beta\n**Action:** act\n**Outcome:** out\n",
                            "**Intent:** beta\n**Action:** act\n**Outcome:** out\n**Tags:** #edited\n")
        Path(writer.history_path).write_text(text, encoding="utf-8")

        search()

        assert len(embedded) == 1 and len(embedded[0]) == 1
        assert embedded[0][0].startswith("Intent: beta") and "Tags: #edited" in embedded[0][0]

    def test_removed_entry_leaves_the_index(self, writer, search, embedded, seeded):
        text = Path(writer.history_path).read_text(encoding="utf-8")
        head, _, rest = text.partition("**Intent:** beta")
        heading_start = head.rstrip("\n").rfind("## ")
        _, _, tail = rest.partition("**Outcome:** out\n")
        Path(writer.history_path).write_text(head[:heading_start] + tail.lstrip("\n"), encoding="utf-8")

        results = search()

        assert embedded == []
        assert sorted(r["intent"] for r in results) == ["alpha", "gamma"]


@pytest.mark.skipif(not _numpy_available(), reason="numpy unavailable in this env")
class TestRefreshBesideTheSearch:
    """A search with ``wait`` never embeds a history inside the request (#582)."""

    @pytest.fixture
    def model(self):
        """Fake embeddings that wait for ``release`` and count their calls."""
        fake = FakeEmbedder(["alpha", "beta", "gamma"])

        class Model:
            release, started, calls = threading.Event(), threading.Event(), []
            embed_query = staticmethod(fake.embed_query)

            @classmethod
            def embed_texts(cls, texts):
                cls.calls.append(list(texts))
                cls.started.set()
                assert cls.release.wait(30)
                return fake.embed_texts(texts)

        yield Model
        Model.release.set()

    @pytest.fixture
    def search(self, tmp_path, writer, model):
        store = HistoryStore(history_path=writer.history_path, data_dir=str(tmp_path / "memory_data"))
        return lambda text, wait: [entry["intent"] for entry in store.search(
            text, embed_query=model.embed_query, embed_texts=model.embed_texts, wait=wait)]

    def test_a_long_refresh_goes_on_after_the_search_that_began_it(self, writer, search, model):
        writer.append_entry("alpha", "a", "o")
        writer.append_entry("beta", "a", "o")
        with pytest.raises(IndexRefreshing):
            search("alpha", 0.05)
        assert model.started.wait(30)
        with pytest.raises(IndexRefreshing) as refreshing:
            search("beta", 0.05)
        assert (refreshing.value.embedded, refreshing.value.total) == (0, 2)

        model.release.set()

        assert search("beta", 30)[0] == "beta"
        assert [len(batch) for batch in model.calls] == [2]  # one refresh served all three

    def test_a_search_finds_what_was_logged_while_an_earlier_refresh_ran(self, writer, search, model):
        writer.append_entry("alpha", "a", "o")
        with pytest.raises(IndexRefreshing):
            search("alpha", 0.05)
        assert model.started.wait(30)
        writer.append_entry("beta", "a", "o")  # the running refresh has read the journal already
        threading.Timer(0.2, model.release.set).start()

        assert search("beta", 30) == ["beta", "alpha"]
        assert [len(batch) for batch in model.calls] == [1, 1]

    def test_a_failed_refresh_fails_its_search_and_the_next_one_tries_again(self, writer, search, model, monkeypatch):
        writer.append_entry("alpha", "a", "o")
        model.release.set()
        with monkeypatch.context() as broken:
            broken.setattr(model, "embed_texts", lambda texts: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                search("alpha", 30)

        assert search("alpha", 30) == ["alpha"]

    @pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
    def test_a_refresh_that_ends_without_a_result_fails_its_search(self, writer, search, model, monkeypatch):
        """``SystemExit`` ends a thread without a trace, and must not reach the server's event loop either."""
        def leave(texts):
            raise SystemExit
        writer.append_entry("alpha", "a", "o")
        monkeypatch.setattr(model, "embed_texts", leave)

        with pytest.raises(RuntimeError, match="without a result"):
            search("alpha", 30)
        for thread in threading.enumerate():  # its end is reported within this test, where it is expected
            if thread.name == "history-index":
                thread.join(30)


class TestRotationWithOpenHandle:
    """Windows cannot move an open file: rotation must run after the handle closed."""

    def test_rotation_happens_with_append_handle_closed(self, tmp_path, history_path, monkeypatch):
        import builtins

        writer = HistoryWriter(history_path, str(tmp_path / "history"), rotation_kb=1)
        opened = []
        real_open = builtins.open
        real_fdopen = os.fdopen

        def tracking_fdopen(*args, **kwargs):
            handle = real_fdopen(*args, **kwargs)
            opened.append(handle)
            return handle

        def tracking_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if os.path.abspath(str(path)) in (os.path.abspath(history_path), os.path.abspath(history_path + ".tmp")):
                opened.append(handle)
            return handle

        real_rotate = writer._maybe_rotate_locked

        observed = []

        def rotate_checking_handle(directory_info):
            # Recorded, not asserted: append_entry logs a rotation's exception
            # and still reports the entry, so an assertion here would vanish.
            observed.append(bool(opened) and all(handle.closed for handle in opened))
            return real_rotate(directory_info)

        monkeypatch.setattr(builtins, "open", tracking_open)
        monkeypatch.setattr(os, "fdopen", tracking_fdopen)
        monkeypatch.setattr(writer, "_maybe_rotate_locked", rotate_checking_handle)
        statuses = [
            writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)["status"]
            for i in range(4)
        ]
        monkeypatch.undo()
        assert statuses == ["recorded"] * 4
        assert observed and all(observed), observed
        archives = list((tmp_path / "history").glob("*"))
        assert len(archives) >= 1

    def test_rotation_failure_still_reports_recorded(self, tmp_path, history_path, monkeypatch, caplog):
        writer = HistoryWriter(history_path, str(tmp_path / "history"), rotation_kb=1)

        def boom(directory_info):
            raise PermissionError(32, "in use")

        monkeypatch.setattr(writer, "_maybe_rotate_locked", boom)
        with caplog.at_level("WARNING"):
            result = writer.append_entry("q " + "x" * 2000, "a", "o")
        assert result["status"] == "recorded"
        # The injected error itself, not a TypeError from a stub of the wrong shape.
        assert "history rotation failed" in caplog.text and "in use" in caplog.text


def test_failed_merge_rotation_does_not_duplicate_archive(tmp_path, history_path, monkeypatch):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=1)
    for i in range(3):
        writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)
    archives = list(archive_dir.glob("*.md"))
    assert archives
    before = archives[0].read_text(encoding="utf-8")

    from src.memory import history

    real_move = history._move_onto

    def locked(directory, temporary, name, dir_fd):
        # The rotation moves the live journal aside through `_move_onto`, by its
        # directory descriptor where there is one, so that is where Windows'
        # "in use" refusal is simulated.
        if temporary == os.path.basename(history_path):
            raise PermissionError(32, "in use")
        return real_move(directory, temporary, name, dir_fd)

    monkeypatch.setattr("src.memory.history._move_onto", locked)
    for i in range(3, 6):
        assert writer.append_entry(f"q{i} " + "y" * 600, "a", "o" * 600)["status"] == "recorded"
    assert archives[0].read_text(encoding="utf-8") == before


def test_failed_archive_append_keeps_recoverable_entries(tmp_path, history_path, monkeypatch):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=1)
    for i in range(3):
        writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)
    assert list(archive_dir.glob("*.md"))
    real_fdopen = os.fdopen

    def refuse_archive(fd, mode="r", *args, **kwargs):
        if mode == "wb":
            raise OSError(28, "no space")
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr("src.memory.history.os.fdopen", refuse_archive)
    result = writer.append_entry("last " + "z" * 2000, "a", "o")
    monkeypatch.undo()
    assert result["status"] == "recorded"
    assert os.path.exists(history_path + ".rotating")
    assert any(entry.intent.startswith("last ") for entry in HistoryReader(history_path).journal_entries())


def test_recent_history_includes_pending_rotation_without_sync(history_path, monkeypatch):
    monkeypatch.setattr("src.memory.history._machine_history", lambda _: None)
    writer = HistoryWriter(history_path, rotation_kb=0)

    def fail_merge(_pending):
        raise OSError("archive temporarily unavailable")

    monkeypatch.setattr(writer, "_merge_pending_locked", fail_merge)
    receipt = writer.append_entry("accepted", "action", "outcome")
    assert os.path.exists(history_path + ".rotating")
    reader = HistoryReader(history_path)
    assert [entry.id for entry in reader.read_recent()] == [receipt["entry_id"]]
    assert reader.read_recent(since="9999") == []


def test_interrupted_rotation_is_recovered_not_overwritten(tmp_path, history_path):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=1)
    for i in range(3):
        writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)
    Path(history_path + ".rotating").write_text("PENDING-ENTRIES", encoding="utf-8")
    writer.append_entry("more " + "y" * 2000, "a", "o")
    archived = "".join(p.read_text(encoding="utf-8") for p in archive_dir.glob("*.md"))
    assert "PENDING-ENTRIES" in archived


def test_partial_archive_write_never_reaches_the_archive(tmp_path, history_path, monkeypatch):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=1)
    for i in range(3):
        writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)
    archive = next(archive_dir.glob("*.md"))
    before = archive.read_bytes()
    real_fdopen = os.fdopen

    def partial(fd, mode="r", *args, **kwargs):
        handle = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "wb":
            class Boom:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    handle.close()

                def write(self, data):
                    handle.write(data[:5])
                    handle.flush()
                    raise OSError(28, "no space")
            return Boom()
        return handle

    monkeypatch.setattr("src.memory.history.os.fdopen", partial)
    assert writer.append_entry("last " + "z" * 2000, "a", "o")["status"] == "recorded"
    monkeypatch.undo()
    assert archive.read_bytes() == before
    assert not list(archive_dir.glob("*.tmp"))
    assert any(entry.intent.startswith("last ") for entry in HistoryReader(history_path).journal_entries())


def test_pending_file_is_recovered_before_size_check(tmp_path, history_path):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=512)
    Path(history_path + ".rotating").write_text(
        "## 2026-01-02T03:04:05+00:00 | abcdef123456\nPENDING-ENTRIES\n", encoding="utf-8")
    writer.append_entry("small", "a", "o")
    archived = "".join(p.read_text(encoding="utf-8") for p in archive_dir.glob("*.md"))
    assert "PENDING-ENTRIES" in archived
    assert (archive_dir / "2026-01.md").exists()
    assert not os.path.exists(history_path + ".rotating") or Path(history_path + ".rotating").stat().st_size == 0


def test_empty_pending_file_never_touches_the_archive(tmp_path, history_path):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=512)
    archive_dir.mkdir()
    month = _dt.datetime.now(_dt.timezone.utc).isoformat()[:7]
    archive = archive_dir / f"{month}.md"
    archive.write_text("ARCHIVE", encoding="utf-8")
    Path(history_path + ".rotating").write_text("", encoding="utf-8")
    writer.append_entry("small", "a", "o")
    assert archive.read_text(encoding="utf-8") == "ARCHIVE"
    assert not os.path.exists(history_path + ".rotating")


def test_committed_pending_payload_is_not_archived_twice(tmp_path, history_path):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=512)
    archive_dir.mkdir()
    payload = "## 2026-01-02T03:04:05+00:00 | abcdef123456\nENTRY\n"
    archive = archive_dir / "2026-01.md"
    archive.write_text("OLD\n\n<!-- merged on rotation -->\n\n" + payload, encoding="utf-8")
    Path(history_path + ".rotating").write_text(payload, encoding="utf-8")
    writer.append_entry("small", "a", "o")
    assert archive.read_text(encoding="utf-8").count("ENTRY") == 1
    assert not os.path.exists(history_path + ".rotating") or Path(history_path + ".rotating").stat().st_size == 0


def test_cleanup_failure_after_archive_commit_does_not_restore_pending(tmp_path, history_path, monkeypatch, caplog):
    archive_dir = tmp_path / "history"
    writer = HistoryWriter(history_path, str(archive_dir), rotation_kb=1)
    for i in range(3):
        writer.append_entry(f"q{i} " + "x" * 600, "a", "o" * 600)
    real_unlink = os.unlink
    real_open = open

    def locked_unlink(path, *args, **kwargs):
        if str(path).endswith(".rotating"):
            raise PermissionError(32, "in use")
        return real_unlink(path, *args, **kwargs)

    def locked_open(path, mode="r", *args, **kwargs):
        if str(path).endswith(".rotating") and ("w" in mode or "+" in mode):
            raise PermissionError(32, "in use")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("src.memory.history.os.unlink", locked_unlink)
    monkeypatch.setattr("src.memory.history.open", locked_open, raising=False)
    with caplog.at_level("WARNING"):
        writer.append_entry("tail " + "y" * 2000, "a", "o" * 600)
        writer.append_entry("again", "a", "o")
        writer.append_entry("and again", "a", "o")
    monkeypatch.undo()
    assert len([r for r in caplog.records if "could not clear archived pending" in r.getMessage()]) == 1
    assert "tail " in Path(history_path + ".rotating").read_text(encoding="utf-8")
    live = Path(history_path).read_text(encoding="utf-8")
    archived = "".join(p.read_text(encoding="utf-8") for p in archive_dir.glob("*.md"))
    assert "tail " in archived
    assert "tail " not in live
    # The leftover payload is recognized as archived on the next call.
    writer.append_entry("next", "a", "o")
    archived_after = "".join(p.read_text(encoding="utf-8") for p in archive_dir.glob("*.md"))
    assert archived_after.count("tail ") == archived.count("tail ")
