"""The validated-claims store: the filter's states, contradictions, decay, storage and the two tools."""
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import sys

import pytest

import src.server as server
from src.claims import model
from src.claims.store import (CLAIM_MAX, EVIDENCE_MAX_ITEMS, ClaimError, ClaimStore, claim_key, normalize, view)
from src.engine import config as engine_config
from src.estimation.kalman import SECONDS_PER_DAY

DAY = SECONDS_PER_DAY
START = 1_800_000_000.0


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, days):
        self.now += days * DAY


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return ClaimStore(tmp_path, clock=clock)


def record(store, verdict="confirmed", level="V2", **extra):
    arguments = {"subject": "src/result_size.py", "claim": "INLINE_LIMIT is 50000", "verdict": verdict,
                 "level": level, **extra}
    return store.record(**arguments)


# --- keys --------------------------------------------------------------------------------------------

def test_the_key_ignores_case_spacing_and_a_trailing_full_stop():
    assert claim_key("src/A.py", "Limit  is 5.") == claim_key("src/a.py", "limit is 5")
    assert claim_key("src/a.py", "limit is 5") != claim_key("src/a.py", "limit is 6")
    assert normalize("  Two\tWords. ") == "two words"


# --- the filter --------------------------------------------------------------------------------------

def test_one_executed_check_supports_load_bearing_reuse_but_not_critical(store):
    result = record(store, level="V2")
    claim = result["claim"]
    assert result["status"] == "recorded" and result["previous"] is None and not result["contradiction"]
    assert claim["state"] == "supported" and claim["level"] == "V2" and claim["families"] == ["execution"]
    assert claim["usable_for"] == ["routine", "load_bearing"]
    assert claim["confidence"] == pytest.approx(model.route_accuracy("V2"), abs=1e-4)


def test_a_read_alone_supports_only_routine_reuse(store):
    assert record(store, level="V1")["claim"]["usable_for"] == ["routine"]


def test_owner_acceptance_supports_critical_reuse(store):
    claim = record(store, level="V4", importance="critical")["claim"]
    assert claim["usable_for"] == ["routine", "load_bearing", "critical"]
    assert claim["importance"] == "critical"


def test_one_family_cannot_compound_past_its_common_mode_accuracy(store):
    for _ in range(12):
        claim = record(store, level="V3")["claim"]
    assert claim["confidence"] == pytest.approx(model.FAMILIES["model"], abs=1e-3)
    assert claim["confidence"] <= model.FAMILIES["model"] + 1e-9


def test_independent_families_do_compound(store):
    record(store, level="V2")
    record(store, level="V3")
    claim = record(store, level="V4")["claim"]
    assert claim["confidence"] > 0.999
    assert claim["families"] == ["execution", "model", "owner"]


def test_the_family_cap_matches_brute_force_enumeration():
    # Twelve V3 confirmations of one family, by enumerating the family reading directly.
    c, b = model.FAMILIES["model"], model.ROUTES["V3"].accuracy
    true_side = c * b ** 12 + (1 - c) * (1 - b) ** 12
    false_side = (1 - c) * b ** 12 + c * (1 - b) ** 12
    verdicts = [model.Verdict(START, "confirmed", "V3", "normal", "routine")] * 12
    assert model.assess(verdicts, START).confidence == pytest.approx(true_side / (true_side + false_side))


def test_confidence_relaxes_to_stale_at_the_revalidation_time(store, clock):
    claim = record(store, level="V2", volatility="normal")["claim"]
    found = store.get(claim["key"])
    due = found.assess(clock()).revalidate_at
    assert due is not None and due > clock()
    before = found.assess(due - DAY)
    after = found.assess(due + DAY)
    assert "load_bearing" in before.usable_for and "load_bearing" not in after.usable_for
    assert after.confidence == pytest.approx(model.NEEDS["load_bearing"].confidence, abs=0.01)
    later = found.assess(due + 365 * DAY)
    assert later.state == "stale" and 0.5 < later.confidence < 0.6


def test_the_due_date_is_the_closed_form_crossing():
    p, threshold, rate = 0.97, 0.85, 1 / 120
    days = model.days_until_below(p, threshold, rate)
    assert model.aged(p, days, rate) == pytest.approx(threshold)
    assert model.days_until_below(0.8, 0.85, rate) == 0.0


def test_a_claim_is_dated_by_its_last_verdict(store, clock):
    """#867: ``as_of`` is the newest verdict, and the age and the freshness count from it."""
    claim = record(store)["claim"]
    assert claim["as_of"] == claim["last_checked"] == "2027-01-15T08:00:00Z"
    assert (claim["as_of_source"], claim["age_days"], claim["freshness"]) == ("last_verdict", 0.0, 1.0)
    key = claim["key"]
    due = store.get(key).assess(clock()).revalidate_at
    window = (due - START) / DAY
    clock.advance(window / 4)
    from src.claims.store import view
    later = view(store.get(key), store.get(key).assess(clock()))
    assert later["as_of"] == claim["as_of"] and later["age_days"] == round(window / 4, 1)
    assert later["freshness"] == pytest.approx(0.75, abs=1e-4) and later["state"] == "supported"
    clock.advance(window)  # past the due date
    overdue = view(store.get(key), store.get(key).assess(clock()))
    assert overdue["freshness"] == 0.0 and overdue["age_days"] == round(window * 1.25, 1)
    # A new verdict dates the claim afresh.
    again = record(store)["claim"]
    assert (again["age_days"], again["freshness"]) == (0.0, 1.0) and again["as_of"] > claim["as_of"]


def test_a_claim_due_at_its_last_verdict_has_no_freshness_left(store, clock):
    # Recorded for critical use with a check that cannot carry it: due at once.
    assert record(store, level="V2", importance="critical")["claim"]["freshness"] == 0.0
    record(store, subject="other", claim="held")
    clock.advance(1)
    contested = record(store, subject="other", claim="held", verdict="refuted")
    assert contested["contradiction"] and contested["claim"]["freshness"] == 0.0


def test_freshness_is_the_share_of_the_time_to_the_due_date_still_ahead():
    assert model.freshness(0.0, 100.0, 0.0) == 1.0 and model.freshness(0.0, 100.0, 25.0) == 0.75
    assert model.freshness(0.0, 100.0, 100.0) == 0.0 and model.freshness(0.0, 100.0, 500.0) == 0.0
    assert model.freshness(0.0, 100.0, -5.0) == 1.0  # a clock behind the verdict
    assert model.freshness(50.0, 50.0, 50.0) == 0.0 and model.freshness(50.0, 40.0, 10.0) == 0.0
    assert model.freshness(0.0, None, 1e12) == 1.0  # no due date: never due


def test_volatile_claims_go_stale_sooner(store):
    normal = record(store, subject="a", claim="x", volatility="normal")["claim"]
    volatile = record(store, subject="b", claim="y", volatility="volatile")["claim"]
    assert volatile["revalidate_at"] < normal["revalidate_at"]


def test_a_refutation_against_a_confident_claim_is_a_contradiction(store, clock):
    record(store, level="V2")
    record(store, level="V3")
    clock.advance(1)
    result = record(store, verdict="refuted", level="V4")
    assert result["contradiction"] and result["predictive"] < model.SURPRISE
    assert result["previous"]["state"] == "supported"
    claim = result["claim"]
    assert claim["state"] == "contested" and claim["usable_for"] == []
    assert claim["level"] is None and claim["families"] == []
    assert claim["revalidate_at"] == claim["last_checked"]
    # A second refutation from another family is no longer surprising: the claim settles as refuted.
    settled = record(store, verdict="refuted", level="V2")
    assert not settled["contradiction"] and settled["claim"]["state"] == "refuted"


def test_a_same_family_refutation_is_blamed_on_the_route_and_still_contests(store):
    for _ in range(5):
        record(store, level="V2")
    result = record(store, verdict="refuted", level="V2")
    assert result["contradiction"]
    assert result["claim"]["confidence"] > 0.9  # one execution route erring is the likelier story


def test_a_refutation_of_a_long_unchecked_claim_is_change_not_contradiction(store, clock):
    record(store, level="V2")
    clock.advance(200)
    result = record(store, verdict="refuted", level="V2")
    assert not result["contradiction"] and result["previous"]["state"] == "stale"
    assert result["claim"]["state"] == "refuted"


def test_a_refuted_claim_also_goes_stale(store, clock):
    key = record(store, verdict="refuted", level="V2")["claim"]["key"]
    assert store.get(key).assess(clock()).state == "refuted"
    assert store.get(key).assess(clock() + 400 * DAY).state == "stale"


def test_importance_above_the_checked_level_needs_revalidation_now(store):
    claim = record(store, level="V2", importance="critical")["claim"]
    assert "critical" not in claim["usable_for"]
    assert claim["revalidate_at"] == claim["last_checked"]


def test_the_filter_matches_the_exact_hidden_markov_model_on_a_simulated_stream():
    # With one family whose readings never err (c = 1), the filter is the plain two-state forward recursion.
    import random

    random.seed(7)
    original_families = dict(model.FAMILIES)
    try:
        model.FAMILIES.update({name: 1.0 - 1e-12 for name in model.FAMILIES})
        rate, accuracy = model.VOLATILITY["normal"], model.ROUTES["V2"].accuracy
        p, at, verdicts = 0.5, 0.0, []
        for _ in range(40):
            gap = random.uniform(0, 30)
            at += gap
            p = model.aged(p, gap, rate)
            confirmed = random.random() < 0.7
            likelihood = accuracy if confirmed else 1 - accuracy
            p = p * likelihood / (p * likelihood + (1 - p) * (1 - likelihood))
            verdicts.append(model.Verdict(START + at * DAY, "confirmed" if confirmed else "refuted", "V2",
                                          "normal", "routine"))
        assert model.assess(verdicts, START + at * DAY).confidence == pytest.approx(p, abs=1e-6)
    finally:
        model.FAMILIES.clear()
        model.FAMILIES.update(original_families)


def test_predict_does_not_depend_on_how_time_is_split():
    belief, _ = model.update(model.prior_belief(), True, "V3")
    once = model.predict(belief, 14, model.VOLATILITY["volatile"])
    twice = model.predict(model.predict(belief, 7, model.VOLATILITY["volatile"]), 7, model.VOLATILITY["volatile"])
    assert max(abs(once[cell] - twice[cell]) for cell in once) < 1e-12
    assert sum(once.values()) == pytest.approx(1.0)


def test_a_long_gap_forgets_the_old_family_reading():
    # After many switches nothing of the first verdict remains: a same-family refutation then reads
    # as one verdict alone. The readings are redrawn at every switch, not only on a net change.
    rate = model.VOLATILITY["volatile"]
    verdicts = [model.Verdict(START, "confirmed", "V3", "volatile", "routine"),
                model.Verdict(START + 120 * DAY, "refuted", "V3", "volatile", "routine")]
    assert model.assess(verdicts, START + 120 * DAY).settled == pytest.approx(1 - model.route_accuracy("V3"),
                                                                             abs=1e-6)
    assert rate * 120 > 15


def test_days_until_below_never_reaches_a_bound_at_or_below_one_half():
    assert model.days_until_below(0.9, 0.5, 0.01) is None
    assert model.days_until_below(0.9, 0.4, 0.01) is None


def test_assess_orders_its_verdicts_by_time():
    first = model.Verdict(START, "confirmed", "V2", "normal", "routine")
    second = model.Verdict(START + DAY, "confirmed", "V3", "normal", "routine")
    assert model.assess([second, first], START + DAY) == model.assess([first, second], START + DAY)


def test_assess_needs_a_verdict():
    with pytest.raises(ValueError):
        model.assess([], START)


# --- validation --------------------------------------------------------------------------------------

@pytest.mark.parametrize("change, fragment", [
    ({"level": "V0"}, "V0"),
    ({"level": "V5"}, "level"),
    ({"verdict": "maybe"}, "verdict"),
    ({"importance": "vital"}, "importance"),
    ({"volatility": "fast"}, "volatility"),
    ({"subject": " "}, "subject"),
    ({"claim": "x" * (CLAIM_MAX + 1)}, "claim"),
    ({"evidence": ["e"] * (EVIDENCE_MAX_ITEMS + 1)}, "evidence"),
    ({"evidence": [""]}, "evidence"),
    ({"contract_revision": "abc"}, "contract_revision"),
    ({"observed_at": "yesterday"}, "observed_at"),
    ({"source_date": 20261207}, "source_date"),
    ({"observed_at": "2030-01-01"}, "in the future"),
    ({"source_date": "2027-01-17T08:00:00Z"}, "in the future"),  # two days ahead of the clock
    ({"observed_at": "0001-01-01T00:00:00+14:00"}, "observed_at"),  # before the first year in UTC
    ({"source_date": "x" * 500}, "got 'x{79}$"),  # a refused value is repeated in part only
    ({"valid_until": "2020-01-01"}, "not in the future"),
    ({"valid_until": "soon"}, "valid_until"),
    ({"supersedes": "xyz"}, "supersedes"),
    ({"supersedes": "0" * 16}, "names no claim"),
    ({"supersedes": claim_key("src/result_size.py", "INLINE_LIMIT is 50000")}, "replace itself"),
    ({"supersedes": "0" * 16, "verdict": "refuted"}, "confirmed verdict"),
])
def test_bad_requests_are_refused_and_nothing_is_written(store, change, fragment):
    with pytest.raises(ClaimError, match=fragment) as raised:
        record(store, **change)
    assert raised.value.code == "invalid_request"
    assert not store.path.exists()


# --- storage -----------------------------------------------------------------------------------------

def test_the_store_only_appends(store, clock):
    record(store)
    first = store.path.read_text(encoding="utf-8")
    clock.advance(2)
    record(store, verdict="refuted", level="V1", evidence=["pytest -q: 1 failed"])
    text = store.path.read_text(encoding="utf-8")
    assert text.startswith(first) and len(text.splitlines()) == 2
    event = json.loads(text.splitlines()[1])
    assert event["evidence"] == ["pytest -q: 1 failed"] and event["v"] == 1


def test_a_fresh_store_directory_is_ignored_by_git(store):
    record(store)
    assert (store.directory / ".gitignore").read_text(encoding="utf-8") == "*\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_store_is_private(store):
    record(store)
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(store.directory).st_mode) == 0o700


def test_malformed_lines_are_skipped(store):
    key = record(store)["claim"]["key"]
    good = json.loads(store.path.read_text(encoding="utf-8"))
    broken = [{**good, "at": "yesterday"}, {**good, "level": "V9"}, {**good, "verdict": None},
              {**good, "volatility": "fast"}, {**good, "subject": 3}, {**good, "v": 2}]
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n[1]\n{\"v\": 1, \"key\": \"nope\"}\n")
        for event in broken:
            handle.write(json.dumps(event) + "\n")
    assert len(store.claims()) == 1 and len(store.get(key).events) == 1
    assert store.get(key).assess(START).state == "supported"


def test_lines_that_could_break_every_read_are_skipped(store):
    key = record(store)["claim"]["key"]
    good = json.loads(store.path.read_text(encoding="utf-8"))
    hostile = [{**good, "at": 123}, {**good, "at": None}, {**good, "at": ["x"]},
               {k: v for k, v in good.items() if k != "id"}, {k: v for k, v in good.items() if k != "attestation"},
               {**good, "attestation": "x"}, {**good, "evidence": [1]}, {**good, "key": good["key"] + "\n"}]
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write("[" * 200_000 + "\n")
        for event in hostile:
            handle.write(json.dumps(event) + "\n")
    assert list(store.claims()) == [key] and len(store.get(key).events) == 1
    assert [found.key for found, _ in store.search()] == [key]
    record(store)  # and the store still takes verdicts


def test_a_line_whose_key_or_size_does_not_fit_its_text_is_skipped(store):
    key = record(store)["claim"]["key"]
    good = json.loads(store.path.read_text(encoding="utf-8"))
    other = claim_key("another", "claim")
    forged = [{**good, "key": other},  # a verdict reattached to another claim
              {**good, "claim": "x" * (CLAIM_MAX + 1), "key": claim_key(good["subject"], "x" * (CLAIM_MAX + 1))},
              {**good, "evidence": ["e"] * (EVIDENCE_MAX_ITEMS + 1)},
              {**good, "attestation": {"contract_revision": "nope", "result_sha256": None}},
              {**good, "attestation": {"extra": None}},
              # Text the writer refuses: blank or not encodable as UTF-8.
              {**good, "evidence": [""]}, {**good, "evidence": ["   "]}, {**good, "evidence": ["\ud800x"]},
              {**good, "id": " "}]
    with store.path.open("a", encoding="utf-8") as handle:
        for event in forged:
            handle.write(json.dumps(event) + "\n")
    assert list(store.claims()) == [key] and len(store.get(key).events) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_an_existing_permissive_store_is_made_private_on_write(store):
    store.directory.mkdir(parents=True, mode=0o755)
    os.chmod(store.directory, 0o755)
    store.path.write_text("", encoding="utf-8")
    os.chmod(store.path, 0o644)
    record(store)
    assert stat.S_IMODE(os.stat(store.directory).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600


def test_a_directory_created_by_another_process_first_is_accepted(store, monkeypatch):
    import src.claims.store as module

    real_mkdir = module.os.mkdir

    def mkdir(path, *args, **kwargs):
        # A concurrent writer creates the directory just before this one does.
        real_mkdir(path, *args, **kwargs)
        raise FileExistsError(path)

    monkeypatch.setattr(module.os, "mkdir", mkdir)
    assert record(store)["status"] == "recorded"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptor-relative opens")
def test_a_directory_swapped_for_a_link_after_the_checks_does_not_redirect_the_write(store, tmp_path,
                                                                                      monkeypatch):
    import src.claims.store as module

    record(store, subject="first", claim="one")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    moved = store.directory.with_name("claims-moved")
    real_open = module.os.open

    def open_after_swap(path, flags, *args, **kwargs):
        if path == module.STORE_FILE and not moved.exists():
            store.directory.rename(moved)  # the directory the store already holds open
            store.directory.symlink_to(elsewhere, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(module.os, "open", open_after_swap)
    record(store, subject="second", claim="two")
    assert list(elsewhere.iterdir()) == []
    assert len((moved / module.STORE_FILE).read_text(encoding="utf-8").splitlines()) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX locks the store file itself")
def test_writers_lock_the_store_file_itself_not_a_path_beside_it(store, monkeypatch):
    import src.safe_store as module

    def no_path_lock(*_args, **_kwargs):
        raise AssertionError("a writer resolved a lock by path after anchoring the directory")

    monkeypatch.setattr(module, "file_lock", no_path_lock)
    record(store)
    assert not store.path.with_name(store.path.name + ".lock").exists()


def test_concurrent_writers_never_lose_or_tear_a_verdict(tmp_path):
    import threading

    stores = [ClaimStore(tmp_path) for _ in range(4)]
    errors = []

    def write(store, worker):
        try:
            for index in range(25):
                store.record(subject=f"w{worker}", claim=f"c{index}", verdict="confirmed", level="V2")
        except Exception as error:  # surfaced below
            errors.append(error)

    threads = [threading.Thread(target=write, args=(store, worker)) for worker, store in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    lines = stores[0].path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 100 and all(json.loads(line)["v"] == 1 for line in lines)
    assert len(stores[0].claims()) == 100


def test_a_torn_last_line_does_not_swallow_the_next_verdict(store):
    first = record(store, subject="a", claim="x")["claim"]["key"]
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write('{"v": 1, "key": "torn')  # a write cut short, without its newline
    second = record(store, subject="b", claim="y")["claim"]["key"]
    assert set(store.claims()) == {first, second}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_a_linked_store_file_is_refused_and_its_target_untouched(store, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    store.directory.mkdir(parents=True)
    store.path.symlink_to(outside)
    with pytest.raises(ClaimError) as raised:
        record(store)
    assert raised.value.code == "unsafe_store"
    with pytest.raises(ClaimError):
        store.claims()
    assert outside.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symbolic links")
def test_a_linked_store_directory_is_refused(store, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    store.directory.parent.mkdir(parents=True)
    store.directory.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ClaimError) as raised:
        record(store)
    assert raised.value.code == "unsafe_store"
    assert list(elsewhere.iterdir()) == []


def test_text_that_utf8_cannot_encode_is_an_invalid_request(store):
    for change in ({"subject": "bad \ud800"}, {"evidence": ["bad \ud800"]}):
        with pytest.raises(ClaimError) as raised:
            record(store, **change)
        assert raised.value.code == "invalid_request"


def test_search_filters_by_text_and_state_and_orders_a_state_as_a_queue(store, clock):
    record(store, subject="alpha", claim="one", volatility="normal")
    record(store, subject="beta", claim="two", volatility="volatile")
    record(store, subject="gamma", claim="three", verdict="refuted")
    assert [claim.subject for claim, _ in store.search(query="ALPHA")] == ["alpha"]
    clock.advance(400)
    stale = store.search(state="stale")
    # The refuted claim was due at once (nothing confirms it), the volatile one next.
    assert [claim.subject for claim, _ in stale] == ["gamma", "beta", "alpha"]
    with pytest.raises(ClaimError):
        store.search(state="unknown")


def test_attestation_is_kept_with_the_verdict(store):
    revision, digest = "a" * 64, "b" * 64
    key = record(store, contract_revision=revision, result_sha256=digest)["claim"]["key"]
    [event] = store.get(key).events
    assert event["attestation"] == {"contract_revision": revision, "result_sha256": digest}


# --- the tools ---------------------------------------------------------------------------------------

@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    yield tmp_path
    engine_config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_the_tools_record_and_look_up_a_claim(served):
    recorded = json.loads(await server.claim_record(subject="src/a.py", claim="X is 1", verdict="confirmed",
                                                    level="V2", evidence=["src/a.py:3"]))
    assert recorded["status"] == "recorded" and recorded["workspace"]["root"] == str(served)
    key = recorded["claim"]["key"]
    assert (served / "data" / "claims" / "claims.jsonl").exists()
    by_key = json.loads(await server.claim_lookup(key=key.upper()))
    by_text = json.loads(await server.claim_lookup(subject="SRC/A.PY", claim="x is 1."))
    assert by_key["claims"] == by_text["claims"] and by_key["total"] == 1
    assert by_key["verdicts"][0]["evidence"] == ["src/a.py:3"]
    listing = json.loads(await server.claim_lookup(query="x is"))
    assert listing["mode"] == "listing" and listing["claims"][0]["key"] == key
    missing = json.loads(await server.claim_lookup(key="0" * 16))
    assert missing["total"] == 0
    # Every answer carries the server clock, and every claim its dates against it (#867).
    assert all(answer["now"].endswith("Z") for answer in (by_key, by_text, listing, missing))
    for answer in (by_key, listing):
        [found] = answer["claims"]
        assert found["as_of"] == found["last_checked"] <= answer["now"]
        assert (found["as_of_source"], found["age_days"]) == ("last_verdict", 0.0)
        assert 0.99 < found["freshness"] <= 1.0
    assert "age_days" not in by_key["verdicts"][0]  # a verdict keeps its own ``at``


@pytest.mark.asyncio
async def test_a_lookup_dates_its_claims_against_one_reading_of_the_clock(served, monkeypatch):
    from datetime import datetime

    from src import actuality
    recorded = json.loads(await server.claim_record(subject="s", claim="c", verdict="confirmed", level="V2"))
    checked = recorded["claim"]["last_checked"]
    later = datetime.fromisoformat(checked).timestamp() + 10 * DAY
    readings = []

    def clock():
        readings.append(None)
        return later

    monkeypatch.setattr(actuality, "clock", clock)
    for arguments in ({"key": recorded["claim"]["key"]}, {"query": "c"}):
        readings.clear()
        answer = json.loads(await server.claim_lookup(**arguments))
        [found] = answer["claims"]
        assert len(readings) == 1 and datetime.fromisoformat(answer["now"]).timestamp() == later
        assert (found["as_of"], found["age_days"]) == (checked, 10.0) and 0.0 < found["freshness"] < 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"subject": "only"},
    {"key": "xyz"},
    {"state": "fresh"},
])
async def test_the_lookup_tool_refuses_bad_arguments(served, arguments):
    payload = json.loads(await server.claim_lookup(**arguments))
    assert payload["status"] == "error" and payload["code"] == "invalid_request"
    assert payload["now"].endswith("Z")


@pytest.mark.asyncio
async def test_a_lookup_that_fails_still_carries_the_server_clock(served, monkeypatch):
    """#867: the workspace and the internal error answers say what time it is, like every other."""
    from unittest.mock import AsyncMock

    from src import actuality
    from src.daemon.workspaces import ClientContext
    monkeypatch.setattr(actuality, "clock", lambda: START)

    def broken(self, **arguments):
        raise RuntimeError("the store cannot be read")

    monkeypatch.setattr(ClaimStore, "search", broken)
    internal = json.loads(await server.claim_lookup(query="anything"))
    assert (internal["status"], internal["code"], internal["now"]) == ("error", "internal", "2027-01-15T08:00:00Z")
    monkeypatch.setattr(server, "resolve_client_context", AsyncMock(return_value=ClientContext(
        "request", "http", error="workspace_required", client="claude-code", claimed="/work/one")))
    unresolved = json.loads(await server.claim_lookup(query="anything"))
    assert (unresolved["status"], unresolved["code"], unresolved["now"]) == ("error", "workspace", "2027-01-15T08:00:00Z")


@pytest.mark.asyncio
async def test_json_looking_text_is_looked_up_as_it_was_recorded(served):
    recorded = json.loads(await server.claim_record(subject="config", claim='{"timeout":30}',
                                                    verdict="confirmed", level="V2"))
    found = json.loads(await server.claim_lookup(subject="config", claim='{"timeout":30}'))
    assert found["total"] == 1 and found["claims"][0]["key"] == recorded["claim"]["key"]
    listed = json.loads(await server.claim_lookup(query='{"timeout":30}'))
    assert listed["total"] == 1


@pytest.mark.asyncio
async def test_a_plain_evidence_string_stays_one_item(served):
    output = "ran pytest: 3 passed, 1 skipped, 0 failed"
    recorded = json.loads(await server.claim_record(subject="s", claim="c", verdict="confirmed", level="V2",
                                                    evidence=output))
    found = json.loads(await server.claim_lookup(key=recorded["claim"]["key"]))
    assert found["verdicts"][0]["evidence"] == [output]


@pytest.mark.asyncio
async def test_the_record_tool_reports_a_refused_verdict(served):
    payload = json.loads(await server.claim_record(subject="s", claim="c", verdict="confirmed", level="V0"))
    assert payload["status"] == "error" and payload["code"] == "invalid_request" and "V0" in payload["error"]


@pytest.mark.asyncio
async def test_a_listing_stays_under_the_result_limit(served):
    for index in range(25):
        await server.claim_record(subject=f"s{index}", claim='"' * CLAIM_MAX, verdict="confirmed", level="V2")
    payload = json.loads(await server.claim_lookup(limit=20))
    assert payload["total"] == 25
    assert len(payload["claims"]) + payload.get("omitted", 0) == 20
    assert server.shown_size(server.to_json(payload)) <= server.CLAIM_RESULT_BUDGET


# --- actuality: evidence dates, an end of validity and replacement (#875) ------------------------------

# Every key of a version-1 line before #875. A reader of that time requires exactly these and looks
# at no other key, which is why a line with the newer optional keys still reads there.
VERSION_1_KEYS = {"v", "id", "key", "at", "subject", "claim", "verdict", "level", "importance", "volatility",
                  "evidence", "attestation"}
ACTUALITY_KEYS = {"observed_at", "source_date", "valid_until", "supersedes"}


def iso(seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def lines(store):
    return [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()]


def dated(at, evidence_at=None, verdict="confirmed", level="V2", volatility="normal", valid_until=None):
    return model.Verdict(at, verdict, level, volatility, "routine", evidence_at=evidence_at,
                         valid_until=valid_until)


@pytest.mark.parametrize("volatility", model.VOLATILITY_ORDER)
def test_a_first_verdict_with_earlier_evidence_ages_from_it(volatility):
    # Recorded now about evidence read 30 days ago: the same confidence, at any later moment, as the
    # same verdict recorded when its evidence was read.
    late = [dated(START, evidence_at=START - 30 * DAY, volatility=volatility)]
    on_time = [dated(START - 30 * DAY, volatility=volatility)]
    undated = [dated(START, volatility=volatility)]
    for now in (START, START + 10 * DAY, START + 300 * DAY):
        assert model.assess(late, now).confidence == pytest.approx(model.assess(on_time, now).confidence, abs=1e-12)
    assert model.assess(late, START).confidence < model.assess(undated, START).confidence
    assert model.assess(late, START).last_at == START  # the verdict keeps its own time


def test_older_evidence_brings_the_due_date_forward():
    fresh = model.assess([dated(START)], START)
    week_old = model.assess([dated(START, evidence_at=START - 7 * DAY)], START)
    assert START < week_old.revalidate_at < fresh.revalidate_at
    assert week_old.revalidate_at == pytest.approx(fresh.revalidate_at - 7 * DAY)
    assert week_old.evidence_at == START - 7 * DAY and fresh.evidence_at is None


def test_evidence_dated_at_or_after_its_verdict_is_not_discounted():
    undated = model.assess([dated(START)], START)
    for evidence_at in (START, START + DAY):
        assert model.assess([dated(START, evidence_at=evidence_at)], START).confidence == undated.confidence


@pytest.mark.parametrize("level, days, count, volatility, verdict", [
    ("V2", 40, 2, "normal", "confirmed"), ("V2", 40, 8, "normal", "confirmed"),
    ("V3", 60, 8, "normal", "confirmed"), ("V3", 120, 200, "normal", "confirmed"),
    ("V3", 0.9, 12, "volatile", "confirmed"), ("V3", 60, 8, "normal", "refuted"),
])
def test_verdicts_on_evidence_of_one_age_read_as_if_recorded_then(level, days, count, volatility, verdict):
    # They do not climb to the family's cap as fresh ones would: the family could not know more then.
    then = START - days * DAY
    late = model.assess([dated(START, evidence_at=then, level=level, volatility=volatility, verdict=verdict)] * count,
                        START)
    on_time = model.assess([dated(then, level=level, volatility=volatility, verdict=verdict)] * count, START)
    family_then = model.aged(model.FAMILIES[model.ROUTES[level].family], days, model.VOLATILITY[volatility])
    assert late.confidence == pytest.approx(on_time.confidence, abs=1e-12)
    assert 1.0 - family_then - 1e-12 <= late.confidence <= family_then + 1e-12
    assert (late.state, late.usable_for, late.level, late.revalidate_at) == (
        on_time.state, on_time.usable_for, on_time.level, on_time.revalidate_at)


def test_a_history_with_evidence_in_order_reads_as_if_recorded_on_time():
    # Whatever the verdicts, levels, volatilities and delays: recording late changes nothing but `at`.
    import random

    random.seed(875)
    for _ in range(300):
        at, newest, late, on_time = START, START - 500 * DAY, [], []
        for _ in range(random.randint(1, 6)):
            at += random.choice([0, 3_600, DAY, 30 * DAY]) * random.random()
            read = newest + (at - newest) * random.random()  # after the evidence before it, before `at`
            newest = read
            verdict = (random.choice(["confirmed", "confirmed", "refuted"]), random.choice(model.LEVEL_ORDER),
                       random.choice(model.VOLATILITY_ORDER), random.choice(model.IMPORTANCE_ORDER))
            late.append(model.Verdict(at, *verdict, evidence_at=read))
            on_time.append(model.Verdict(read, *verdict))
        got, wanted = model.assess(late, at + DAY), model.assess(on_time, at + DAY)
        assert got.confidence == pytest.approx(wanted.confidence, abs=1e-12)
        assert got.settled == pytest.approx(wanted.settled, abs=1e-12)
        assert (got.state, got.level, got.families, got.usable_for, got.contested, got.revalidate_at) == (
            wanted.state, wanted.level, wanted.families, wanted.usable_for, wanted.contested, wanted.revalidate_at)
        assert got.last_at == at and wanted.last_at == newest  # only the recording time differs


@pytest.mark.parametrize("level, volatility, days", [("V1", "normal", 16.4), ("V2", "normal", 32.8),
                                                     ("V2", "stable", 199.6), ("V2", "volatile", 1.9)])
def test_the_evidence_age_up_to_which_one_verdict_keeps_a_claim_supported(level, volatility, days):
    # The table docs/validated-claims.md gives a caller who is about to date a source.
    younger, older = (model.assess([dated(START, evidence_at=START - age * DAY, level=level, volatility=volatility)],
                                   START) for age in (days - 0.1, days + 0.1))
    assert younger.state == "supported" and older.state == "stale"


def test_a_line_with_older_evidence_is_read_at_the_newest_evidence_with_full_weight():
    # One the same-day tolerance took, or one an earlier writer left: it is read as if it had been read
    # at the newest evidence already folded, neither weakened nor put back in time.
    for older in (3_600, 30 * DAY):
        history = [dated(START, level="V3"), dated(START, level="V4"),
                   dated(START + DAY, evidence_at=START - older, verdict="refuted"), dated(START + 2 * DAY, level="V1")]
        read_then = [*history[:2], replace(history[2], evidence_at=START), history[3]]
        for now in (START + 2 * DAY, START + 40 * DAY):
            got, wanted = model.assess(history, now), model.assess(read_then, now)
            assert got == wanted  # the newest verdict is the V1, so even evidence_at agrees
        # A refutation of a claim two families confirmed at that moment is a contradiction.
        assert model.assess(history[:3], START + DAY).contested


def test_a_verdict_past_its_valid_until_is_stale_and_usable_for_nothing():
    until = START + 3 * DAY
    plain = [dated(START)]
    limited = [dated(START, valid_until=until)]
    before, after = model.assess(limited, until - 1), model.assess(limited, until)
    assert before.state == "supported" and before.usable_for == ("routine", "load_bearing") and not before.expired
    assert before.revalidate_at == until < model.assess(plain, START).revalidate_at
    assert after.state == "stale" and after.usable_for == () and after.expired
    assert after.confidence == model.assess(plain, until).confidence  # the filter's number does not jump
    assert model.assess([dated(START, verdict="refuted", valid_until=until)], until).state == "stale"
    # A due date that comes first stays.
    far = model.assess([dated(START, valid_until=START + 10_000 * DAY)], START)
    assert far.revalidate_at == model.assess(plain, START).revalidate_at


def test_an_end_of_validity_stands_until_a_verdict_states_another_or_comes_after_it():
    until = START + 3 * DAY
    accepted = dated(START, level="V4", valid_until=until)
    # A weaker verdict before the end says nothing about it: the end stands.
    kept = model.assess([accepted, dated(START + DAY, level="V1")], START + 10 * DAY)
    assert kept.valid_until == until and kept.expired and kept.state == "stale" and kept.usable_for == ()
    # One that states its own end replaces it, also with an earlier one.
    moved = model.assess([accepted, dated(START + DAY, valid_until=START + 30 * DAY)], START + 10 * DAY)
    assert moved.valid_until == START + 30 * DAY and not moved.expired and moved.state == "supported"
    sooner = model.assess([accepted, dated(START + DAY, valid_until=START + 2 * DAY)], START + 2 * DAY)
    assert sooner.valid_until == START + 2 * DAY and sooner.expired
    # One recorded at or after the end is a check made without it: the end is lifted.
    renewed = model.assess([accepted, dated(until)], until + DAY)
    assert renewed.valid_until is None and not renewed.expired and renewed.state == "supported"


def test_passing_an_end_takes_a_check_read_after_it_and_levels_are_earned_anew():
    until = START + 3 * DAY
    accepted = dated(START, level="V4", valid_until=until)
    after = until + DAY
    # A verdict recorded after the end on evidence read before it leaves the end where it is.
    for read_before in (dated(after, evidence_at=until - DAY / 2, verdict="refuted", level="V1"),
                        dated(after, evidence_at=until - DAY, level="V4")):
        kept = model.assess([accepted, read_before], after)
        assert kept.valid_until == until and kept.expired and kept.state == "stale" and kept.usable_for == ()
    # A check made after it lifts it, and only that check counts for the level.
    weak = model.assess([accepted, dated(after, level="V1")], after)
    assert weak.valid_until is None and weak.level == "V1" and weak.families == ("model",)
    assert weak.usable_for == ("routine",)
    strong = model.assess([accepted, dated(after, level="V4")], after)
    assert strong.level == "V4" and strong.usable_for == ("routine", "load_bearing", "critical")
    # Also a level that named no end of its own was given under the end that has passed.
    under_it = model.assess([accepted, dated(START + DAY, level="V3"), dated(after, level="V1")], after)
    assert under_it.level == "V1" and under_it.families == ("model",)
    # A reading taken before an end, recorded after a check of the same UTC day passed it, counts as read then.
    noon = START - START % DAY + DAY / 2
    same_day = [dated(START, level="V4", valid_until=noon), dated(noon + 3_600, level="V1"),
                dated(noon + 7_200, evidence_at=noon - 3_600, level="V3")]
    assert model.assess(same_day, noon + 7_200).level == "V3"


def test_passing_an_end_starts_the_confidence_anew_with_the_level():
    # The second model's release review: the one check read after the end was added to the belief of the
    # check whose validity had ended, so a V3 alone read as fit for critical use, which takes two families.
    until = START + 10 * DAY

    def judged(verdict, level, at=until, **more):
        return model.Verdict(at, verdict, level, "stable", "critical", **more)

    ended = judged("confirmed", "V2", START, valid_until=until)
    for verdict, level in (("confirmed", "V3"), ("confirmed", "V1"), ("refuted", "V2")):
        alone = model.assess([judged(verdict, level)], until)
        after = model.assess([ended, judged(verdict, level)], until)
        assert after.confidence == pytest.approx(alone.confidence), (verdict, level)
        assert (after.state, after.usable_for, after.contested) == (alone.state, alone.usable_for, False)
    assert "critical" not in model.assess([ended, judged("confirmed", "V3")], until).usable_for
    # The same two checks with no end between them still add up.
    assert "critical" in model.assess([judged("confirmed", "V2", START), judged("confirmed", "V3")], until).usable_for
    # A refutation whose end has passed holds nothing against a check read after it.
    lifted = model.assess([judged("refuted", "V2", START, valid_until=until), judged("confirmed", "V2")], until)
    assert lifted.state == "supported" and not lifted.contested
    # Evidence read before the end keeps what stood then.
    early = judged("confirmed", "V3", until + DAY, evidence_at=until - DAY)
    assert model.assess([ended, early], until - DAY).confidence > 0.99


def test_a_level_never_outlasts_its_own_verdicts_end():
    until = START + 3 * DAY
    accepted = dated(START, level="V4", valid_until=until)
    # A weaker check names a later end: the claim's end moves, the stronger level does not.
    weaker = [accepted, dated(START + DAY, level="V1", valid_until=START + 30 * DAY)]
    early, later = model.assess(weaker, START + 2 * DAY), model.assess(weaker, START + 10 * DAY)
    assert early.level == "V4" and early.valid_until == START + 30 * DAY
    # Recorded for routine use, either level will do, so the claim is due with its own end; recorded
    # for load-bearing use, it is due when the one verdict that gives that level ends.
    assert early.revalidate_at == START + 30 * DAY
    for_load = [model.Verdict(START, "confirmed", "V4", "normal", "load_bearing", valid_until=until),
                model.Verdict(START + DAY, "confirmed", "V1", "normal", "routine", valid_until=START + 30 * DAY)]
    assert model.assess(for_load, START + 2 * DAY).revalidate_at == until
    assert model.assess(for_load, START + 10 * DAY).revalidate_at == until  # still that end once it has passed
    assert later.level == "V1" and later.families == ("model",) and later.usable_for == ("routine",)
    assert not later.expired
    # The same end named by an equally strong check keeps the level.
    renewed = model.assess([accepted, dated(START + DAY, level="V4", valid_until=START + 30 * DAY)], START + 10 * DAY)
    assert renewed.level == "V4" and "load_bearing" in renewed.usable_for
    # The claim's own end is a due date also when the level that is needed has none.
    assert model.assess([dated(START, level="V4"), dated(START, level="V1", valid_until=until)],
                        START).revalidate_at == until
    # A level given without an end holds while the claim's end moves.
    open_ended = [dated(START, level="V4"), dated(START, level="V1", valid_until=until),
                  dated(START + DAY, level="V1", valid_until=START + 9 * DAY)]
    assert model.assess(open_ended, START + 5 * DAY).level == "V4"


def test_a_contested_claim_stays_contested_past_its_valid_until():
    verdicts = [dated(START, level="V3"), dated(START, level="V4"),
                dated(START + DAY, verdict="refuted", valid_until=START + 2 * DAY)]
    late = model.assess(verdicts, START + 5 * DAY)
    assert late.state == "contested" and late.expired and late.usable_for == ()


def test_the_due_date_stays_a_levels_end_after_it_has_passed():
    # Blocker 3 of the last review of #875: a V4 whose own end is on day 3 was due on day 3 when read
    # before that day and at its own time when read after it. A due date does not depend on when it is read.
    until = START + 3 * DAY
    for importance in model.IMPORTANCE_ORDER:
        accepted = [model.Verdict(START, "confirmed", "V4", "normal", importance, valid_until=until)]
        due = [model.assess(accepted, now).revalidate_at for now in (START, until - 1, until, START + 30 * DAY)]
        assert due == [until] * 4, importance
    # The claim's own end moved on with a weaker check, and only the level that load-bearing use needs ended.
    for_load = [model.Verdict(START, "confirmed", "V4", "normal", "load_bearing", valid_until=until),
                model.Verdict(START + DAY, "confirmed", "V1", "normal", "routine", valid_until=START + 30 * DAY)]
    assert {model.assess(for_load, now).revalidate_at for now in (START + DAY, START + 10 * DAY)} == {until}
    # A needed level never given is due at once, at the newest evidence, as before.
    never = [model.Verdict(START + DAY, "confirmed", "V1", "normal", "load_bearing")]
    assert model.assess(never, START + 10 * DAY).revalidate_at == START + DAY


def test_a_due_date_is_the_same_whenever_it_is_read():
    # Ends of validity pass while nobody records anything; the due date fixed at the last verdict stays.
    import random

    random.seed(8753)
    for _ in range(300):
        at, verdicts = START, []
        for _ in range(random.randint(1, 6)):
            at += random.choice([3_600, DAY, 7 * DAY]) * random.random()
            until = at + random.random() * 20 * DAY if random.random() < 0.5 else None
            verdicts.append(model.Verdict(at, random.choice(["confirmed", "confirmed", "confirmed", "refuted"]),
                                          random.choice(model.LEVEL_ORDER), random.choice(model.VOLATILITY_ORDER),
                                          random.choice(model.IMPORTANCE_ORDER), valid_until=until))
        due = {model.assess(verdicts, at + days * DAY).revalidate_at for days in (0, 1, 5, 25, 400)}
        assert len(due) == 1, verdicts


def test_a_line_carries_the_new_keys_only_when_they_were_given(store, clock):
    record(store)
    first = record(store, subject="a", claim="old")["claim"]["key"]
    record(store, subject="a", claim="new", observed_at="2026-12-07T12:00:00+03:00", source_date="2026-12-01",
           valid_until=iso(clock() + 5 * DAY), supersedes=first.upper())
    plain, _, full = lines(store)
    assert set(plain) == VERSION_1_KEYS
    assert set(full) == VERSION_1_KEYS | ACTUALITY_KEYS and full["v"] == 1
    # Stored as UTC to the second: an offset is converted, a date alone is the start of its day.
    assert full["observed_at"] == "2026-12-07T09:00:00Z" and full["source_date"] == "2026-12-01T00:00:00Z"
    assert full["valid_until"] == iso(clock() + 5 * DAY) and full["supersedes"] == first


def test_blank_actuality_arguments_are_absent(store):
    record(store, observed_at=" ", source_date="", valid_until=None, supersedes="  ")
    assert set(lines(store)[0]) == VERSION_1_KEYS


def read_by_the_reader_before_875(event):
    """The line check of src/claims/store.py as it was before #875, frozen here.

    A line the writer produces must keep passing it, or an installation that has not been
    updated stops reading a store that an updated one wrote to.
    """
    from datetime import datetime

    def text(value, limit):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
        return True

    def hex64(value):
        return value is None or (isinstance(value, str) and len(value) == 64
                                 and all(character in "0123456789abcdef" for character in value))

    if not isinstance(event, dict) or event.get("v") != 1 or not isinstance(event.get("at"), str):
        return False
    try:
        datetime.fromisoformat(event["at"][:-1] + "+00:00" if event["at"].endswith("Z") else event["at"])
    except ValueError:
        return False
    subject, claim, evidence, attestation = (event.get(name) for name in ("subject", "claim", "evidence",
                                                                           "attestation"))
    return (text(subject, 200) and text(claim, 1_000) and text(event.get("id"), 32)
            and event.get("key") == claim_key(subject, claim)
            and event.get("verdict") in ("confirmed", "refuted") and event.get("level") in ("V1", "V2", "V3", "V4")
            and event.get("importance") in ("routine", "load_bearing", "critical")
            and event.get("volatility") in ("stable", "normal", "volatile")
            and isinstance(evidence, list) and len(evidence) <= 10 and all(text(item, 500) for item in evidence)
            and "attestation" in event
            and (attestation is None or (isinstance(attestation, dict)
                                         and set(attestation) == {"contract_revision", "result_sha256"}
                                         and all(hex64(value) for value in attestation.values()))))


def test_the_reader_before_875_reads_every_line_the_writer_produces(store, clock):
    old = record(store, subject="a", claim="old", evidence=["src/a.py:3"])["claim"]["key"]
    record(store, subject="a", claim="new", observed_at=iso(clock() - DAY), source_date="2026-12-01",
           valid_until=iso(clock() + DAY), supersedes=old, contract_revision="a" * 64, result_sha256="b" * 64)
    clock.advance(10)
    record(store, subject="a", claim="old", verdict="refuted", level="V1", source_date=iso(clock() - 9 * DAY))
    written = lines(store)
    assert len(written) == 3 and all(read_by_the_reader_before_875(event) for event in written)
    assert set(written[1]) == VERSION_1_KEYS | ACTUALITY_KEYS
    # The frozen check can fail, as the reader before the change did.
    assert not read_by_the_reader_before_875({**written[1], "v": 2})
    assert not read_by_the_reader_before_875({**written[1], "attestation": {"contract_revision": "XYZ",
                                                                           "result_sha256": 7}})
    assert not read_by_the_reader_before_875({**written[0], "evidence": ["\ud800"]})


def test_a_version_1_reader_reads_lines_with_keys_it_does_not_know(store, clock):
    # The reader checks the keys it knows and ignores the rest: that is what lets the reader of
    # before #875 read these lines, and this reader the lines of a later one.
    old = record(store, subject="a", claim="old")["claim"]["key"]
    key = record(store, subject="a", claim="new", observed_at=iso(clock() - DAY), supersedes=old)["claim"]["key"]
    [event] = store.get(key).events
    assert VERSION_1_KEYS <= set(event) and event["v"] == 1
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**event, "id": "later", "a_key_of_a_later_version": {"any": "shape"}}) + "\n")
    assert [stored["id"] for stored in store.get(key).events] == [event["id"], "later"]


def test_at_stays_monotonic_when_the_evidence_is_older(store, clock):
    first = record(store, observed_at=iso(clock() - 10 * DAY))
    assert first["claim"]["last_checked"] == iso(clock()) and first["claim"]["evidence_as_of"] == iso(clock() - 10 * DAY)
    clock.advance(1)
    record(store, verdict="refuted", level="V1", source_date=iso(clock() - 9 * DAY))
    clock.advance(-5)  # the clock steps back: the next verdict still does not go before the last
    third = record(store, observed_at=iso(clock() - 3 * DAY))
    stored = [event["at"] for event in lines(store)]
    assert stored == sorted(stored) == [iso(START), iso(START + DAY), iso(START + DAY)]
    assert third["claim"]["checks"] == 3 and third["claim"]["last_verdict"] == "confirmed"
    # The history is read in the order it was written; its evidence dates came in that order too.
    found = store.get(first["claim"]["key"])
    assert [verdict.verdict for verdict in found.verdicts()] == ["confirmed", "refuted", "confirmed"]
    assert [verdict.evidence_time for verdict in found.verdicts()] == [START - 10 * DAY, START - 8 * DAY,
                                                                       START - 7 * DAY]
    # The claim shows the date of its newest verdict's evidence, and none when that verdict gave none.
    assert third["claim"]["evidence_as_of"] == iso(clock() - 3 * DAY)
    assert record(store)["claim"]["evidence_as_of"] is None


def test_a_dated_verdict_counts_for_less_in_the_store(store, clock):
    fresh = record(store, subject="a", claim="fresh")["claim"]
    old = record(store, subject="a", claim="old", observed_at=iso(clock() - 14 * DAY))["claim"]
    both = record(store, subject="a", claim="both", observed_at=iso(clock() - DAY),
                  source_date=iso(clock() - 14 * DAY))["claim"]
    # Two weeks on a claim of normal volatility: still decided, no longer enough for load-bearing reuse.
    assert fresh["usable_for"] == ["routine", "load_bearing"] and old["usable_for"] == ["routine"]
    assert old["confidence"] == pytest.approx(model.aged(model.route_accuracy("V2"), 14, model.VOLATILITY["normal"]),
                                              abs=1e-4)
    # The verdict ages from the earlier of the two dates.
    assert both["confidence"] == old["confidence"] and both["evidence_as_of"] == iso(clock() - 14 * DAY)
    # Old enough, it reads as the same verdict left alone since then: decided once, stale now.
    ancient = record(store, subject="a", claim="ancient", source_date=iso(clock() - 400 * DAY))["claim"]
    assert ancient["state"] == "stale" and ancient["usable_for"] == []
    assert ancient["confidence_at_last_check"] == pytest.approx(model.route_accuracy("V2"), abs=1e-4)
    assert ancient["revalidate_at"] < ancient["last_checked"]
    assert fresh["evidence_as_of"] is None and fresh["valid_until"] is None and fresh["expired"] is False
    assert fresh["superseded_by"] is None


def test_an_evidence_date_just_ahead_of_the_clock_is_taken(store, clock):
    # A date copied from a page in a zone ahead of UTC is not yet past; it earns no discount.
    claim = record(store, source_date=iso(clock() + 0.5 * DAY))["claim"]
    assert claim["confidence"] == pytest.approx(model.route_accuracy("V2"), abs=1e-4)
    assert record(store, observed_at=iso(clock() + DAY))["status"] == "recorded"  # the last second of tolerance
    with pytest.raises(ClaimError, match="in the future"):
        record(store, observed_at=iso(clock() + DAY + 1))


@pytest.mark.skipif(sys.platform == "win32", reason="time.tzset is POSIX")
def test_a_date_without_an_offset_is_utc_wherever_the_server_runs(store, monkeypatch):
    import time

    try:
        with monkeypatch.context() as zone:  # its own patch object: the test's other patches stay
            zone.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            record(store, observed_at="2026-12-07T09:30:00", source_date="2026-12-01")
    finally:
        time.tzset()
    [event] = lines(store)
    assert event["observed_at"] == "2026-12-07T09:30:00Z" and event["source_date"] == "2026-12-01T00:00:00Z"


def test_an_end_that_is_not_after_the_newest_verdict_is_refused(store, clock):
    record(store)
    clock.advance(-2)  # the clock stepped back: the next verdict keeps the newest verdict's time
    for end in (clock() + DAY, START):  # before the newest verdict's time, and exactly at it
        with pytest.raises(ClaimError, match="not after the time this verdict gets") as raised:
            record(store, valid_until=iso(end))
        assert raised.value.code == "invalid_request" and len(lines(store)) == 1
    assert record(store, valid_until=iso(START + 1))["claim"]["expired"] is False


def test_evidence_older_than_the_claims_newest_is_refused_naming_the_old_dates_and_the_ways_on(store, clock):
    record(store)  # undated: its evidence is its own time, START
    clock.advance(1)
    reading, page = iso(START - DAY), iso(START - 30 * DAY)
    again = "check again and record the new reading, or record the same verdict without observed_at"
    # A fresh read of a source returns the same date, so an old source_date has one way on.
    without = ("a source whose own date is that old goes in without source_date, since reading it again returns "
               "the same date")
    for dates, named, ways in (({"observed_at": reading}, f"observed_at {reading} is", again),
                               ({"source_date": page}, f"source_date {page} is", without),
                               ({"observed_at": reading, "source_date": page},
                                f"observed_at {reading} and source_date {page} are", f"{again}; {without}")):
        with pytest.raises(ClaimError) as raised:
            record(store, verdict="refuted", **dates)
        assert raised.value.code == "invalid_request" and len(lines(store)) == 1
        assert str(raised.value) == (f"{named} before {iso(START)}, the newest evidence this claim holds, and not "
                                     f"on its UTC day, so this evidence cannot be put in its place: {ways}")
    # The newest evidence is what the verdicts' dates say, not when they were recorded.
    other = {"subject": "s", "claim": "dated"}
    record(store, **other, observed_at=iso(clock() - 10 * DAY))
    assert record(store, **other, observed_at=iso(clock() - 9 * DAY))["status"] == "recorded"
    with pytest.raises(ClaimError, match="check again"):
        record(store, **other, observed_at=iso(clock() - 10 * DAY))
    # A claim's first verdict takes any date that is not in the future.
    assert record(store, subject="s", claim="new", source_date=iso(START - 400 * DAY))["status"] == "recorded"


def test_a_refused_confirmation_is_sent_to_a_fresh_check_and_never_told_to_drop_its_dates(store, clock):
    # Without its dates a confirmation would lift a replacement or renew a validity that ended, on old evidence;
    # a refutation can only make the claim less usable, so it alone may go in without them.
    record(store)
    clock.advance(1)
    reading, page = iso(START - DAY), iso(START - 30 * DAY)
    for dates, ways in (({"observed_at": reading}, "check again and record the new reading"),
                        ({"source_date": page}, "reading that source again returns the same date, so check the "
                                                "claim another way and record that")):
        with pytest.raises(ClaimError) as raised:
            record(store, **dates)
        assert str(raised.value).endswith(f"cannot be put in its place: {ways}") and len(lines(store)) == 1
        assert "without" not in str(raised.value)


def test_an_old_source_date_is_named_alone_beside_a_reading_in_order(store, clock):
    record(store)  # evidence at START, 08:00 UTC
    clock.advance(1)
    page = iso(START - 30 * DAY)
    # A reading after the newest evidence, and one earlier on its UTC day: both in order, so neither is named,
    # and checking again would bring back the same source_date.
    for reading in (iso(clock() - 3_600), iso(START - 3_600)):
        with pytest.raises(ClaimError) as raised:
            record(store, verdict="refuted", observed_at=reading, source_date=page)
        message = str(raised.value)
        assert message.startswith(f"source_date {page} is before {iso(START)}, the newest evidence this claim holds")
        assert "observed_at" not in message and "check again" not in message
        assert message.endswith("goes in without source_date, since reading it again returns the same date")
    assert len(lines(store)) == 1
    # Followed, the refusal keeps the reading: the same verdict goes in without source_date, dated when it was read.
    kept = record(store, verdict="refuted", observed_at=iso(clock() - 3_600))["claim"]
    assert kept["checks"] == 2 and kept["evidence_as_of"] == iso(clock() - 3_600)


def test_an_earlier_date_on_the_newest_evidences_utc_day_is_taken_and_read_then(store, clock):
    first = record(store)["claim"]  # evidence at START, 08:00 UTC
    midnight = START - START % DAY
    assert START - midnight == 8 * 3_600
    clock.advance(0.5)  # 20:00 of the same day
    # A date alone is 00:00 UTC of its day, and a reading an hour before the newest evidence is that day's news.
    for dates in ({"source_date": iso(midnight)[:10]}, {"observed_at": iso(START - 3_600)}):
        recorded = record(store, verdict="refuted", **dates)["claim"]
        assert recorded["checks"] == len(lines(store))
    with pytest.raises(ClaimError, match="check again"):
        record(store, verdict="refuted", observed_at=iso(midnight - 1))  # 23:59:59 the day before
    # Both are read at the newest evidence, START, as if they had been read then.
    found = store.get(first["key"])
    read_then = [found.verdicts()[0], *(replace(verdict, evidence_at=START) for verdict in found.verdicts()[1:])]
    assert found.assess(clock()) == replace(model.assess(read_then, clock()), evidence_at=START - 3_600)


def test_a_refused_verdict_goes_in_after_a_fresh_check_or_without_its_date(store, clock):
    record(store)
    clock.advance(1)
    with pytest.raises(ClaimError, match="check again"):
        record(store, verdict="refuted", observed_at=iso(START - DAY))
    # Without its date, the same verdict is read when it is recorded.
    undated = record(store, verdict="refuted")["claim"]
    assert undated["checks"] == 2 and undated["evidence_as_of"] is None and undated["last_verdict"] == "refuted"
    # Checked again, the new reading goes in with its date.
    clock.advance(1)
    fresh = record(store, verdict="refuted", observed_at=iso(clock() - 3_600))["claim"]
    assert fresh["checks"] == 3 and fresh["evidence_as_of"] == iso(clock() - 3_600)


def test_the_reviews_late_evidence_examples_read_as_recorded_on_time(store, clock):
    # Blocker 1 of the last review of #875: V3 and V2 refute at one moment, a V4 confirmation read an hour
    # earlier is recorded a minute later, and a V4 confirms again 27 days on. Its evidence on the newest
    # evidence's UTC day, the V4 is taken and read with the refutations; read before that day's midnight, it
    # is refused, and the owner's check made again a minute later goes in. Either way the claim reads as the
    # on-time history does.
    for start in (START, START - START % DAY + 1_800):  # 08:00 UTC, and 00:30 UTC of that day
        clock.now = start
        claim = {"subject": f"blocker 1 at {start}", "claim": "c"}
        record(store, **claim, verdict="refuted", level="V3")
        record(store, **claim, verdict="refuted", level="V2")
        clock.now = start + 60
        if start == START:
            record(store, **claim, level="V4", observed_at=iso(start - 3_600))
        else:
            with pytest.raises(ClaimError, match="check again"):
                record(store, **claim, level="V4", observed_at=iso(start - 3_600))
            record(store, **claim, level="V4")
        clock.now = start + 27 * DAY
        got = record(store, **claim, level="V4")["claim"]
        on_time = model.assess([model.Verdict(start - 3_600, "confirmed", "V4", "normal", "load_bearing"),
                                model.Verdict(start, "refuted", "V3", "normal", "load_bearing"),
                                model.Verdict(start, "refuted", "V2", "normal", "load_bearing"),
                                model.Verdict(start + 27 * DAY, "confirmed", "V4", "normal", "load_bearing")],
                               start + 27 * DAY)
        assert got["state"] == on_time.state == "uncertain" and got["usable_for"] == []
        assert got["confidence"] == pytest.approx(on_time.confidence, abs=0.005)
    # Blocker 2: a V2 now, and an hour later a V1 from a page dated 21 days ago that names an end three
    # days ahead. Refused with its date; checked another way, the same end goes in and holds.
    clock.now = START
    claim = {"subject": "blocker 2", "claim": "c"}
    record(store, **claim)
    clock.now = START + 3_600
    end = iso(clock() + 3 * DAY)
    with pytest.raises(ClaimError, match="check the claim another way"):
        record(store, **claim, level="V1", source_date=iso(START - 21 * DAY), valid_until=end)
    key = record(store, **claim, level="V1", valid_until=end)["claim"]["key"]
    day_5 = store.get(key).assess(START + 5 * DAY)
    assert day_5.state == "stale" and day_5.expired and day_5.usable_for == ()


def test_a_late_line_an_earlier_writer_left_is_read_at_the_newest_evidence(store, clock):
    key = record(store, level="V3")["claim"]["key"]
    record(store, level="V4")
    clock.advance(1)
    # A refutation read 30 days before, as a writer that took any evidence date would have stored it.
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**lines(store)[0], "id": "late", "at": iso(clock()), "verdict": "refuted",
                                 "observed_at": iso(START - 30 * DAY)}) + "\n")
    found = store.get(key)
    verdicts = found.verdicts()
    assert [verdict.evidence_time for verdict in verdicts] == [START, START, START - 30 * DAY]
    read_then = replace(model.assess([*verdicts[:2], replace(verdicts[2], evidence_at=START)], clock()),
                        evidence_at=START - 30 * DAY)
    assert found.assess(clock()) == read_then and read_then.contested  # in full: it contradicts both checks
    # The store still takes verdicts on it, dated from its newest evidence on.
    assert record(store, verdict="refuted", observed_at=iso(START))["claim"]["checks"] == 4


def test_the_store_reads_a_claim_past_its_valid_until_as_stale(store, clock):
    claim = record(store, valid_until=iso(clock() + 2 * DAY))["claim"]
    assert claim["state"] == "supported" and claim["revalidate_at"] == claim["valid_until"] == iso(clock() + 2 * DAY)
    clock.advance(3)
    [(found, assessment)] = store.search(state="stale")
    assert found.key == claim["key"] and assessment.expired and assessment.usable_for == ()


def test_a_replaced_claim_points_to_its_replacement_and_is_usable_for_nothing(store, clock):
    old = record(store, subject="limits", claim="INLINE_LIMIT is 50000")["claim"]
    assert old["usable_for"] == ["routine", "load_bearing"] and old["superseded_by"] is None
    clock.advance(1)
    result = record(store, subject="limits", claim="INLINE_LIMIT is 60000", supersedes=old["key"])
    new = result["claim"]
    assert result["replaced"] == {"key": old["key"], "subject": "limits", "claim": "INLINE_LIMIT is 50000"}
    assert new["superseded_by"] is None and new["usable_for"] == ["routine", "load_bearing"]
    found = store.get(old["key"])
    seen = view(found, found.assess(clock()))
    # Its own verdicts still say supported; the pointer, not the filter, takes it out of reuse.
    assert seen["state"] == "supported" and seen["usable_for"] == []
    assert seen["superseded_by"] == {"key": new["key"], "subject": "limits", "claim": "INLINE_LIMIT is 60000",
                                     "at": iso(clock())}
    assert "replaced" not in record(store, subject="other", claim="unrelated")


def test_replaced_claims_are_listed_after_the_rest(store, clock):
    keys = {}
    for name in ("first", "second", "third"):
        keys[name] = record(store, subject=name, claim="holds")["claim"]["key"]
        clock.advance(1)
    record(store, subject="fourth", claim="holds", supersedes=keys["third"])
    assert [claim.subject for claim, _ in store.search()] == ["fourth", "second", "first", "third"]
    clock.advance(400)
    queue = [claim.subject for claim, _ in store.search(state="stale")]
    assert queue == ["first", "second", "fourth", "third"]


def test_a_later_confirmation_of_the_replaced_claim_lifts_the_pointer(store, clock):
    old = record(store, subject="s", claim="old")["claim"]["key"]
    new = record(store, subject="s", claim="new", supersedes=old)["claim"]["key"]
    clock.advance(1)
    # A refutation of the replaced claim changes nothing about the pointer.
    assert record(store, subject="s", claim="old", verdict="refuted")["claim"]["superseded_by"]["key"] == new
    # It was confirmed again: direct evidence that it holds outranks the older pointer.
    assert record(store, subject="s", claim="old")["claim"]["superseded_by"] is None
    assert store.get(old).replaced_by is None and store.get(new).replaced_by is None
    # And replacing back is one verdict: the old claim is current, the new one points to it.
    record(store, subject="s", claim="new", supersedes=old)
    clock.advance(1)
    record(store, subject="s", claim="old", supersedes=new)
    assert store.get(old).replaced_by is None and store.get(new).replaced_by["key"] == old


def test_a_reading_from_before_the_replacement_does_not_lift_the_pointer(store, clock):
    old = record(store, subject="s", claim="X does not clear Y")["claim"]["key"]
    clock.advance(2)
    new = record(store, subject="s", claim="X clears Y after a delay", supersedes=old)["claim"]["key"]
    replaced_at = clock()
    clock.advance(1)
    # Confirmed again, but on a reading taken before the replacement was recorded: not news.
    early = record(store, subject="s", claim="X does not clear Y", observed_at=iso(replaced_at - DAY))["claim"]
    assert early["superseded_by"]["key"] == new and early["usable_for"] == []
    # A reading taken at or after it is, and so is a confirmation that gives no date.
    assert record(store, subject="s", claim="X does not clear Y",
                  observed_at=iso(replaced_at))["claim"]["superseded_by"] is None
    record(store, subject="s", claim="X clears Y after a delay", supersedes=old)
    assert store.get(old).replaced_by is not None
    assert record(store, subject="s", claim="X does not clear Y")["claim"]["superseded_by"] is None


def test_replacing_back_lifts_the_pointer_whatever_its_evidence_date(store, clock):
    old = record(store, subject="s", claim="old")["claim"]["key"]
    clock.advance(2)
    new = record(store, subject="s", claim="new", supersedes=old)["claim"]["key"]
    clock.advance(1)
    # Read two days before the replacement was recorded: a plain confirmation of that reading would not lift it.
    record(store, subject="s", claim="old", supersedes=new, observed_at=iso(clock() - 3 * DAY))
    assert store.get(old).replaced_by is None and store.get(new).replaced_by["key"] == old


def test_a_confirmation_dated_ahead_of_a_clock_that_stepped_back_lifts_only_as_the_filter_reads_it(store, clock):
    old = record(store, subject="s", claim="old")["claim"]["key"]  # at START
    clock.advance(1)
    new = record(store, subject="s", claim="new", supersedes=old)["claim"]["key"]  # at START + 24h
    clock.now = START + 12 * 3_600  # the clock stepped back
    # Dated an hour after the replacement but within the future tolerance: the filter reads it at its own time,
    # twelve hours before the replacement, so it does not say the old claim holds again.
    record(store, subject="s", claim="old", source_date=iso(START + 25 * 3_600))
    assert store.get(old).replaced_by["key"] == new
    clock.now = START + 2 * DAY
    record(store, subject="s", claim="old", observed_at=iso(clock() - 3_600))
    assert store.get(old).replaced_by is None


def test_the_newest_naming_verdict_is_the_pointer_and_a_chain_is_followed_one_step_at_a_time(store, clock):
    first = record(store, subject="s", claim="one")["claim"]["key"]
    second = record(store, subject="s", claim="two", supersedes=first)["claim"]["key"]
    third = record(store, subject="s", claim="three", supersedes=second)["claim"]["key"]
    record(store, subject="s", claim="three", supersedes=first)  # one claim may replace several
    assert store.get(first).replaced_by["key"] == third and store.get(second).replaced_by["key"] == third
    assert store.get(third).replaced_by is None


def test_lines_with_optional_keys_the_writer_would_not_write_are_skipped(store, clock):
    old = record(store, subject="a", claim="old")["claim"]["key"]
    key = record(store, subject="a", claim="new", observed_at=iso(clock() - DAY),
                 valid_until=iso(clock() + DAY), supersedes=old)["claim"]["key"]
    good = lines(store)[1]
    refuted = {**good, "verdict": "refuted"}
    broken = [{**good, "observed_at": "yesterday"}, {**good, "observed_at": "2026-12-07"},
              {**good, "source_date": None}, {**good, "valid_until": 1_800_000_000},
              {**good, "valid_until": good["valid_until"][:-1] + "+00:00"},
              {**good, "supersedes": "nope"}, {**good, "supersedes": good["key"]},
              {**good, "supersedes": old + "\n"}, {**good, "supersedes": None}, refuted]
    with store.path.open("a", encoding="utf-8") as handle:
        for event in broken:
            handle.write(json.dumps(event) + "\n")
    assert len(store.get(key).events) == 1 and len(store.claims()) == 2
    # The same lines without the offending key are verdicts like any other.
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({key_: value for key_, value in refuted.items() if key_ != "supersedes"}) + "\n")
    assert len(store.get(key).events) == 2


@pytest.mark.asyncio
async def test_the_tools_take_and_show_the_actuality_arguments(served):
    old = json.loads(await server.claim_record(subject="svc", claim="X does not clear Y", verdict="confirmed",
                                               level="V2"))["claim"]["key"]
    import time

    # Relative to the real clock, which these tools read: an hour ago, and the day before that.
    observed, source_day = iso(time.time() - 3_600), iso(time.time() - 3_600 - DAY)[:10]
    recorded = json.loads(await server.claim_record(
        subject="svc", claim="X clears Y after a delay", verdict="confirmed", level="V2",
        observed_at=observed, source_date=source_day, valid_until="2999-01-01",
        supersedes=old.upper(), volatility="volatile"))
    assert recorded["status"] == "recorded" and recorded["replaced"]["key"] == old
    new = recorded["claim"]
    assert new["evidence_as_of"] == f"{source_day}T00:00:00Z" and new["valid_until"] == "2999-01-01T00:00:00Z"
    found = json.loads(await server.claim_lookup(key=new["key"]))
    assert found["verdicts"][0] == {**found["verdicts"][0], "observed_at": observed,
                                    "source_date": f"{source_day}T00:00:00Z",
                                    "valid_until": "2999-01-01T00:00:00Z", "supersedes": old}
    replaced = json.loads(await server.claim_lookup(key=old))
    assert replaced["claims"][0]["superseded_by"]["key"] == new["key"]
    assert replaced["claims"][0]["usable_for"] == []
    assert replaced["verdicts"][0] == {**replaced["verdicts"][0], "observed_at": None, "source_date": None,
                                       "valid_until": None, "supersedes": None}
    listing = json.loads(await server.claim_lookup(query="svc"))
    assert [claim["key"] for claim in listing["claims"]] == [new["key"], old]
    refused = json.loads(await server.claim_record(subject="svc", claim="Z", verdict="confirmed", level="V2",
                                                   supersedes="f" * 16))
    assert refused["status"] == "error" and refused["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_the_claim_tool_descriptions_fit_claude_codes_limit_and_state_the_conventions():
    """The bound of tests/test_read_history_size.py: Claude Code cuts a description at 2,048 characters."""
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}
    for name in ("claim_record", "claim_lookup"):
        description = tools[name].description
        stripped_indent = 4 * description.count("\n") if sys.version_info >= (3, 13) else 0
        assert len(description) + stripped_indent < 2_048, name
    record_tool = tools["claim_record"]
    flat = " ".join(record_tool.description.split())
    assert "A state read right after changing it is a reading, not a rule" in flat
    assert "``volatility: volatile``, or read again before generalising" in flat
    assert ("A date before the UTC day of the claim's newest evidence is refused: check again and record the new "
            "reading. Only a refutation may go in without its date.") in flat
    evidence = " ".join(record_tool.inputSchema["properties"]["evidence"]["description"].split())
    assert ('<source> | as_of=<date or unknown> (<kind>, <from>) | fetched=<UTC> via <route> | rev=<revision> | '
            '"<quote>"') in evidence
    assert ACTUALITY_KEYS <= set(record_tool.inputSchema["properties"])
    assert "superseded_by" in tools["claim_lookup"].description
