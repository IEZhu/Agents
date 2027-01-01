"""The decision log as a tamper-evident hash chain: every header chained to the one before it, every
body held to its commitment, every signature and the statement it signs checked by the fold and by
``python -m src.decisions verify``; a broken chain read but never written to; the export that shares
the headers and only the open decisions' bodies; and the specification that grows by addenda (a
test-only addendum 9999, tests/fixtures/decisions-spec/9999-test.md) without a reader losing its
way. A forger here rewrites the chain's hashes as a process with the file could."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import threading

import pytest

from src.decisions import __main__ as cli
from src.decisions import fold
from src.decisions import spec
from src.decisions import statement as statements
from src.decisions import validation as v
from src.daemon.state import state_dir
from src.decisions.canonical import GENESIS, canonical, commitment, digest, new_salt
from src.decisions.signers import SignerBook
from src.decisions.store import DecisionStore, Signed, opening_entries
from src.decisions.trust import Trust
from src.decisions.webauthn import b64url_encode
from tests.decisions_webauthn import ORIGIN, Authenticator

START = 1_800_000_000  # 2027-01-15T08:00:00Z
ROOT = Path(__file__).resolve().parents[1]
TEST_ADDENDUM = ROOT / "tests" / "fixtures" / "decisions-spec" / "9999-test.md"
SECRET = "PLANTED-closed-text-5e1f"


class Clock:
    def __init__(self):
        self.now = float(START)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return DecisionStore(tmp_path, clock=clock, cache=None)


def ask(key, **fields):
    return {"op": "ask", "key": key, "title": f"Decide {key}", "question": "Which one?",
            "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "recommended": "a", **fields}


def read(store) -> list[dict]:
    return [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()]


def write(store, lines: list[dict]) -> None:
    store.path.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))


def rechain(lines: list[dict], start: int = 0) -> list[dict]:
    """What a forger with the file does after changing a line: every commitment and prev from
    ``start`` on computed again, so only what no hash can fake is left to catch the change."""
    for index in range(start, len(lines)):
        line = lines[index]
        if "body" in line:
            line["header"]["body_commitment"] = commitment(line["salt"], line["body"])
        line["header"]["prev"] = GENESIS if index == 0 else digest(canonical(lines[index - 1]["header"]))
    return lines


def append_raw(store, entries: list[tuple[dict, dict]], *, at: str | None = None) -> None:
    """Append events as one batch, chained by hand: a writer of a newer specification."""
    lines = read(store)
    last = lines[-1]["header"]
    first, prev = last["seq"] + 1, digest(canonical(last))
    for index, (fields, body) in enumerate(entries):
        salt = new_salt()
        header = {"v": 1, "seq": first + index, "prev": prev, "at": at or last["at"], "kind": "comment", "uid": None,
                  "visibility": "closed", "body_commitment": commitment(salt, body), "signature": None, "uses": [],
                  "batch": first, "of": len(entries), **fields}
        lines.append({"header": header, "body": body, "salt": salt})
        prev = digest(canonical(header))
    write(store, lines)


def verified(path_or_workspace, capsys, *options, shared=False) -> tuple[int, str]:
    capsys.readouterr()
    args = ["verify", "--shared" if shared else "--workspace", str(path_or_workspace), *options]
    code = cli.main(args)
    return code, capsys.readouterr().out


def seeded(store, clock):
    store.apply([ask("first"), ask("second"), ask("third")], origin="agent")
    for key in ("first", "second", "third"):
        clock.now += 60
        store.apply([{"op": "answer_from_chat", "key": key, "option": "a", "quote": "A", "recorded_by": "s"}],
                    origin="agent")


# --- the chain ------------------------------------------------------------------------------------


def test_every_header_names_the_hash_of_the_one_before_and_commits_to_its_body(store, clock):
    seeded(store, clock)
    lines = read(store)
    assert lines[0]["header"]["kind"] == "spec" and lines[0]["body"] == {"addendum": "0000", "hash": spec.ADDENDA["0000"]}
    assert lines[0]["header"]["prev"] == GENESIS == "sha256:" + "0" * 64
    for index, line in enumerate(lines):
        header = line["header"]
        assert header["seq"] == index + 1 and set(line) == {"header", "body", "salt"} and len(line["salt"]) == 64
        if index:
            expected = "sha256:" + hashlib.sha256(canonical(lines[index - 1]["header"])).hexdigest()
            assert header["prev"] == expected
        salted = bytes.fromhex(line["salt"]) + canonical(line["body"])
        assert header["body_commitment"] == "sha256:" + hashlib.sha256(salted).hexdigest()
    assert len({line["salt"] for line in lines}) == len(lines)  # a fresh salt per event
    # The canonical bytes: sorted keys, no whitespace, UTF-8 kept.
    assert canonical({"b": 1, "a": ["é", None, True]}) == '{"a":["é",null,true],"b":1}'.encode("utf-8")
    for refused in (1.5, 2 ** 53, "\ud800"):
        with pytest.raises(ValueError):
            canonical({"x": refused})
    state = store.state()
    assert state.ok and state.head == {"seq": len(lines), "hash": digest(canonical(lines[-1]["header"]))}


@pytest.mark.parametrize("damage,reason,seq", [
    (lambda lines: lines[3]["body"].update(quote="B"), "commitment_mismatch", 4),
    (lambda lines: lines[3]["header"].update(at="2027-01-15T09:00:00Z"), "prev_mismatch", 5),
    (lambda lines: lines.pop(3), "seq_gap", 4),
    (lambda lines: lines.insert(3, {"note": "foreign"}), "line_shape", 4),
    (lambda lines: lines[3].pop("body"), "line_shape", 4),
    (lambda lines: lines[0]["body"].update(hash="sha256:" + "1" * 64), "commitment_mismatch", 1),
])
def test_a_damaged_middle_line_is_found_by_the_fold_and_by_verify(store, clock, capsys, damage, reason, seq):
    seeded(store, clock)
    lines = read(store)
    damage(lines)
    write(store, lines)
    state = store.state()
    assert state.integrity["ok"] is False and (state.integrity["reason"], state.integrity["seq"]) == (reason, seq)
    # Reads still work: the state is what came before the damage.
    assert {decision.key for decision in state.decisions.values()} <= {"first", "second", "third"}
    code, out = verified(store.root, capsys)
    assert code == 1 and f"failure at seq {seq}: {reason}:" in out


def test_a_forger_who_rechains_the_log_still_breaks_the_core_and_the_link_to_what_was_shared(store, clock, capsys):
    seeded(store, clock)
    head = store.state().head
    lines = read(store)
    lines[3]["body"]["quote"] = "Forged"
    write(store, rechain(lines))
    # Every hash agrees again, so the log verifies on its own: what catches a rewrite is a head shared
    # earlier, the signatures, and the core named at seq 1.
    assert store.state().ok and store.state().head["hash"] != head["hash"]
    lines[0]["body"]["hash"] = "sha256:" + "2" * 64
    write(store, rechain(lines))
    assert store.state().integrity["reason"] == "core_mismatch"
    lines = read(store)[1:]
    write(store, rechain(lines))
    for header_seq, line in enumerate(lines, start=1):
        line["header"]["seq"] = header_seq
    write(store, rechain(lines))
    assert store.state().integrity["reason"] == "core_missing"


def test_a_broken_chain_takes_no_write(store, clock, capsys):
    seeded(store, clock)
    lines = read(store)
    lines[2]["body"]["fields"]["title"] = "Changed by hand"
    write(store, lines)
    before = store.path.read_bytes()
    for ops, origin in (([ask("fresh")], "agent"),
                        ([{"op": "comment", "id": lines[2]["header"]["uid"], "text": "x", "revision": 1}], "ui")):
        with pytest.raises(v.DecisionError) as raised:
            store.apply(ops, origin=origin)
        assert raised.value.code == "chain_broken" and "event 3" in str(raised.value)
    assert store.path.read_bytes() == before
    with pytest.raises(v.DecisionError) as raised:
        store.export()
    assert raised.value.code == "chain_broken"


def test_concurrent_appends_keep_one_valid_chain(tmp_path, capsys):
    errors = []

    def write_many(worker):
        own = DecisionStore(tmp_path, cache=None)
        try:
            for index in range(20):
                own.apply([ask(f"w{worker}.{index}")], origin="agent")
        except BaseException as error:  # reported below; a thread's exception is otherwise lost
            errors.append(error)

    threads = [threading.Thread(target=write_many, args=(worker,)) for worker in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    state = DecisionStore(tmp_path, cache=None).state()
    assert state.ok and state.head["seq"] == 61 and len(state.decisions) == 60
    assert verified(tmp_path, capsys)[0] == 0


# --- signatures in the log --------------------------------------------------------------------------------


def signed_answer(store, passkey, key, *, option="a", head=None, registry="ws-1") -> tuple[list, Signed]:
    state = store.state()
    decision = state.get(key)
    item = statements.item(decision, payload={"answer": {"option": option, "text": ""}})
    statement = statements.build("answer", registry, [item], head or state.head, v.iso(store.clock()))
    given = {"challenge_id": "c", "challenge": b64url_encode(statements.challenge(statement))}
    assertion = passkey.assertion(given)
    signature = {name: assertion[name] for name in ("authenticator_data", "client_data_json", "signature")}
    signature.update(key_id=passkey.key_id, alg="ES256")
    signer = {"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
              "created_at": v.iso(store.clock()), "origin": ORIGIN}
    ops = [{"op": "answer", "id": decision.id, "option": option, "revision": decision.revision}]
    return ops, Signed(signature=signature, statement=statement, items={decision.id: item}, signer=signer,
                       origin=ORIGIN)


def test_the_fold_and_verify_check_every_signature_in_the_log(store, clock, capsys):
    seeded(store, clock)
    store.apply([ask("signed.one"), ask("signed.two")], origin="agent")
    passkey = Authenticator()
    for key in ("signed.one", "signed.two"):
        ops, context = signed_answer(store, passkey, key)
        store.apply(ops, origin="ui", signed=context)
    state = store.state()
    assert state.ok and state.get("signed.one").answer["signer"] == passkey.key_id
    assert list(state.signers) == [passkey.key_id]
    code, out = verified(store.root, capsys)
    assert code == 0 and ("answers: 2 signed (not checked against an enrolled passkey), 0 unsigned from the web "
                          "UI, 3 from chat") in out
    signed_at = [index for index, line in enumerate(read(store)) if line["header"]["signature"]]

    def broken(change) -> dict:
        lines = read(store)
        change(lines, lines[signed_at[0]])
        write(store, rechain(lines))
        return store.state().integrity

    original = read(store)
    cases = {
        # Another key's signature, the chain made to agree: only the public key catches it.
        "signature": lambda lines, line: line["header"]["signature"].update(
            signature=Authenticator().assertion({"challenge_id": "c", "challenge": "AA"})["signature"]),
        # The statement changed, so its hash is no longer the challenge that was signed.
        "challenge": lambda lines, line: line["body"]["statement"].update(nonce="0" * 64),
        # The event records another option than the statement signs.
        "answer": lambda lines, line: line["body"].update(option="b"),
        # The signer event is gone: the key is unknown.
        "signer": lambda lines, line: lines[line["header"]["seq"] - 2]["body"].update(key_id="0" * 16),
    }
    expected = {"signature": ("signature_invalid", "signature:"), "challenge": ("signature_invalid", "challenge"),
                "answer": ("statement_mismatch", ""), "signer": ("signer_invalid", "")}
    for name, change in cases.items():
        write(store, original)
        integrity = broken(change)
        assert integrity["ok"] is False and integrity["reason"] == expected[name][0], (name, integrity)
        assert expected[name][1] in integrity["error"], (name, integrity)
        assert verified(store.root, capsys)[0] == 1
    write(store, original)
    assert store.state().ok


def test_a_signature_counter_that_goes_back_or_a_signature_moved_to_another_write_breaks_the_log(store, clock):
    store.apply([ask("one"), ask("two")], origin="agent")
    passkey = Authenticator()
    for key in ("one", "two"):
        ops, context = signed_answer(store, passkey, key)
        store.apply(ops, origin="ui", signed=context)
    lines = read(store)
    first, second = [line for line in lines if line["header"]["signature"]]
    assert store.state().ok
    # The second assertion's counter rewritten to the first one's: a cloned passkey.
    counter = first["header"]["signature"]["authenticator_data"]
    second["header"]["signature"]["authenticator_data"] = counter
    write(store, rechain(lines))
    integrity = store.state().integrity
    assert integrity["reason"] == "signature_invalid" and "sign_count:" in integrity["error"]
    # The first write's signature repeated on another write.
    lines = read(store)
    lines[-1]["header"]["signature"] = dict(first["header"]["signature"])
    write(store, rechain(lines))
    assert store.state().integrity["reason"] == "signature_reused"


def test_a_statement_names_the_head_the_log_had_when_it_was_signed(store, clock):
    store.apply([ask("one")], origin="agent")
    passkey = Authenticator()
    ops, context = signed_answer(store, passkey, "one", head={"seq": 1, "hash": "sha256:" + "3" * 64})
    with pytest.raises(v.DecisionError) as raised:
        store.apply(ops, origin="ui", signed=context)
    # The log no longer holds what the statement was made for: the decision changed after the page showed it.
    assert raised.value.code == "content_changed" and "statement_mismatch" in str(raised.value)
    assert not any(line["header"]["signature"] for line in read(store))


# --- the export ---------------------------------------------------------------------------------------------
# These logs sit in directories no registry knows: the export goes on with --no-workspace-id.


def enrolled_owner() -> Authenticator:
    """The owner's passkey, enrolled in this installation's signer file as the Decisions tab enrolls it: what
    an export shares is what that passkey opened or published."""
    passkey = Authenticator()
    SignerBook(state_dir()).enroll({"key_id": passkey.key_id, "credential_id": passkey.credential_id,
                                    "public_key_spki": b64url_encode(passkey.spki), "label": "owner",
                                    "created_at": "2027-01-15T08:00:00Z", "sign_count": 0,
                                    "origins": [{"origin": ORIGIN}]})
    return passkey


def owner_opens(store, passkey, key) -> None:
    """The owner's signed opening of a decision, as the route writes it: its item names every entry this version
    shows whole."""
    state = store.state()
    decision = state.get(key)
    item = statements.item(decision, payload={"reveal": {"entries": opening_entries(decision)}})
    statement = statements.build("reveal", "ws-1", [item], state.head, v.iso(store.clock()))
    assertion = passkey.assertion({"challenge_id": "c", "challenge": b64url_encode(statements.challenge(statement))})
    signature = {name: assertion[name] for name in ("authenticator_data", "client_data_json", "signature")}
    signature.update(key_id=passkey.key_id, alg="ES256")
    signer = {"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
              "created_at": "2027-01-15T08:00:00Z", "origin": ORIGIN}
    store.apply([{"op": "reveal", "id": decision.id, "revision": decision.revision}], origin="ui",
                signed=Signed(signature=signature, statement=statement, items={decision.id: item}, signer=signer,
                              origin=ORIGIN))


def closed_and_open(store, clock):
    secret = {"title": f"Hire {SECRET}", "question": f"Should we? {SECRET}", "context": SECRET,
              "options": [{"key": "a", "label": SECRET, "detail": SECRET}], "recommended": "a",
              "recommendation": SECRET, "group": SECRET, "links": [{"label": SECRET, "url": f"https://x/{SECRET}"}]}
    store.apply([{"op": "ask", "key": "secret.hire", **secret},
                 ask("public.port", context="OPEN-CONTEXT-TEXT")], origin="agent")
    hire = store.get("secret.hire").id
    port = store.get("public.port").id
    store.apply([{"op": "answer_from_chat", "key": "secret.hire", "option": "a", "quote": SECRET,
                  "recorded_by": SECRET}], origin="agent")
    store.apply([{"op": "outcome", "key": "secret.hire", "verdict": "better", "note": SECRET, "agent": SECRET}],
                origin="agent")
    store.apply([{"op": "comment", "id": port, "text": "OPEN-COMMENT", "revision": 1}], origin="ui")
    return hire, port


def test_the_export_shares_every_header_and_only_open_bodies(store, clock, tmp_path, capsys):
    hire, port = closed_and_open(store, clock)
    # An opening without the owner's passkey, as one taken before it was enrolled: the decision is open for every
    # reader, and the export shares nothing of it.
    store.apply([{"op": "reveal", "id": hire, "revision": 3}], origin="ui")
    assert store.state().visibility(store.get("secret.hire")) == "open"
    owner_opens(store, enrolled_owner(), "public.port")
    out = tmp_path / "shared.jsonl"
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert SECRET not in text and "secret.hire" not in text  # nothing of a closed decision but its headers
    assert "OPEN-CONTEXT-TEXT" in text and "OPEN-COMMENT" in text and "public.port" in text
    lines = [json.loads(line) for line in text.splitlines()]
    assert [line["header"] for line in lines] == [line["header"] for line in read(store)]
    for line in lines:
        kind, uid = line["header"]["kind"], line["header"]["uid"]
        assert ("body" in line) == (uid == port or kind in ("spec", "signer")), line["header"]
    code, report = verified(out, capsys, shared=True)
    assert code == 0 and "events whose body is not shared (closed): 4" in report
    # A shared file with an open body changed does not verify; nor does one with a header changed.
    damaged = [json.loads(line) for line in text.splitlines()]
    next(line for line in damaged if line["header"]["uid"] == port)["body"]["fields"]["title"] = "X"
    out.write_bytes(b"".join(canonical(line) + b"\n" for line in damaged))
    assert verified(out, capsys, shared=True)[0] == 1
    damaged = [json.loads(line) for line in text.splitlines()]
    damaged[1]["header"]["at"] = "2027-01-15T09:00:00Z"
    out.write_bytes(b"".join(canonical(line) + b"\n" for line in damaged))
    assert verified(out, capsys, shared=True)[0] == 1
    out.write_text(text, encoding="utf-8")
    # An existing file is never overwritten.
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(out)]) == 1
    assert "exists" in capsys.readouterr().err


def test_a_decision_opened_later_verifies_against_the_headers_shared_before(store, clock, tmp_path, capsys):
    hire, port = closed_and_open(store, clock)
    owner = enrolled_owner()
    before = tmp_path / "before.jsonl"
    cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(before)])
    owner_opens(store, owner, "secret.hire")
    after = tmp_path / "after.jsonl"
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(after)]) == 0
    earlier = [json.loads(line) for line in before.read_text(encoding="utf-8").splitlines()]
    later = [json.loads(line) for line in after.read_text(encoding="utf-8").splitlines()]
    assert [line["header"] for line in later[:len(earlier)]] == [line["header"] for line in earlier]
    assert SECRET in after.read_text(encoding="utf-8")  # opening covers every earlier event of the decision
    # The headers shared before are the later export's own, and its bodies verify against them: they were
    # committed then. The later export holds the opening that vouches for them.
    code, report = verified(after, capsys, shared=True)
    assert code == 0 and "withheld): 0" in report
    # Without that opening the same bodies vouch for nothing: put into the earlier file, they fail it.
    merged = [dict(line, **{name: later[index][name] for name in ("body", "salt") if name in later[index]})
              for index, line in enumerate(earlier)]
    combined = tmp_path / "combined.jsonl"
    combined.write_bytes(b"".join(canonical(line) + b"\n" for line in merged))
    code, report = verified(combined, capsys, shared=True)
    assert code == 1 and "body_not_vouched" in report


# --- extension by addenda ----------------------------------------------------------------------------------


def test_the_core_specification_is_pinned_by_the_hash_of_its_bytes():
    core = spec.addendum_file("0000")
    assert core == ROOT / "docs" / "decisions-spec" / "0000-core.md"
    assert "sha256:" + hashlib.sha256(core.read_bytes()).hexdigest() == spec.ADDENDA["0000"]
    # Every listed addendum has its file, and every addendum file is listed: the table only grows.
    files = sorted(path.name[:4] for path in spec.DIRECTORY.glob("[0-9][0-9][0-9][0-9]-*.md"))
    assert files == sorted(spec.ADDENDA)
    for addendum, pinned in spec.ADDENDA.items():
        path = spec.addendum_file(addendum)
        assert "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() == pinned, addendum


@pytest.fixture
def newer(monkeypatch):
    """A writer that knows the test-only addendum 9999."""
    pinned = "sha256:" + hashlib.sha256(TEST_ADDENDUM.read_bytes()).hexdigest()
    monkeypatch.setitem(spec.ADDENDA, "9999", pinned)
    return pinned


def test_the_first_write_that_uses_an_addendum_adds_exactly_one_spec_event(store, newer, monkeypatch):
    store.apply([ask("one")], origin="agent")
    assert [line["header"]["kind"] for line in read(store)].count("spec") == 1
    store.apply([ask("two", ext={"9999/tag": "blue"}), ask("three", ext={"9999/tag": "red"})], origin="agent")
    lines = read(store)
    specs = [line for line in lines if line["header"]["kind"] == "spec"]
    assert [spec_line["body"] for spec_line in specs] == [{"addendum": "0000", "hash": spec.ADDENDA["0000"]},
                                                          {"addendum": "9999", "hash": newer}]
    # It comes before the first event that uses the addendum, in the same write.
    added = lines[len(lines) - 3:]
    assert [line["header"]["kind"] for line in added] == ["spec", "ask", "ask"]
    assert [line["header"]["uses"] for line in added] == [[], ["9999"], ["9999"]]
    assert len({line["header"]["batch"] for line in added}) == 1
    store.apply([ask("four", ext={"9999/tag": "green"})], origin="agent")
    assert [line["header"]["kind"] for line in read(store)].count("spec") == 2
    # An ext key of an addendum this writer does not know is passed through, relied on by nothing.
    store.apply([ask("five", ext={"0042/x": {"nested": [1, "two"]}})], origin="agent")
    last = read(store)[-1]
    assert last["header"]["uses"] == [] and last["body"]["ext"] == {"0042/x": {"nested": [1, "two"]}}
    assert store.get("five").ext == {"0042/x": {"nested": [1, "two"]}}


def test_a_log_of_a_newer_specification_folds_and_verifies_with_this_reader(store, newer, monkeypatch, capsys,
                                                                             tmp_path):
    store.apply([ask("one", ext={"9999/tag": "blue"})], origin="agent")
    one = store.get("one")
    append_raw(store, [({"kind": "note9999", "uid": one.id, "uses": ["9999"], "x9999_tag": "t"},
                        {"text": "A note only 9999 folds"})])
    monkeypatch.delitem(spec.ADDENDA, "9999")  # the reader of this version
    state = store.state()
    assert state.ok and state.unknown == [{"seq": 4, "kind": "note9999", "uid": one.id}]
    decision = state.get("one")
    # An event of a kind this reader does not know counts in its decision's revision, as a reader that knows it
    # counts it, and changes nothing else; it is private for this reader.
    assert decision.revision == 2 and decision.ext == {"9999/tag": "blue"} and decision.private == {3, 4}
    assert decision.id not in state.newer
    code, out = verified(store.root, capsys)
    assert code == 0 and "unknown events: 1" in out
    # The unknown header field is hashed as written: changing it breaks the link to the next event.
    store.apply([{"op": "withdraw", "key": "one"}], origin="agent")
    lines = read(store)
    assert lines[3]["header"]["x9999_tag"] == "t"
    lines[3]["header"]["x9999_tag"] = "u"
    write(store, lines)
    assert store.state().integrity["reason"] == "prev_mismatch"
    lines[3]["header"]["x9999_tag"] = "t"
    write(store, lines)
    # What no reader of this version can vouch for (the event of the unknown kind, its header member, the spec
    # event of 9999, the events that use 9999) is listed, and the export shares its headers only when asked to;
    # the bodies of the events that use 9999 stay private for this reader, opened or not.
    owner_opens(store, enrolled_owner(), "one")
    out_file = tmp_path / "shared.jsonl"
    capsys.readouterr()
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(out_file)]) == 1
    refused = capsys.readouterr().err
    assert "error: unvouched:" in refused and "an event of a kind this reader does not know" in refused
    assert re.search(r"seq 4 \(4:[0-9a-f]{32}\): an event of a kind", refused)
    assert '"x9999_tag"' in refused and "a spec event of an addendum this reader does not pin" in refused
    assert not out_file.exists()
    installation = Trust.of(SignerBook(state_dir()).trusted())  # what the export reads with
    tokens = ",".join(dict.fromkeys(item["accept"] for item in fold.unvouched(fold.fold(read(store), trust=installation))))
    # The owner's opening was signed for a wording that holds both events this reader cannot show: the export's own
    # shared check names them, and they are accepted by their seqs once read.
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(out_file),
                     "--include-unvouched", tokens]) == 1
    assert "wording_not_shown" in capsys.readouterr().err and not out_file.exists()
    assert cli.main(["export", "--no-workspace-id", "--workspace", str(store.root), "--out", str(out_file),
                     "--include-unvouched", tokens, "--accept-unshown", "3,4"]) == 0
    assert '"9999/tag":"blue"' not in out_file.read_text(encoding="utf-8")
    assert verified(out_file, capsys, shared=True)[0] == 1
    assert verified(out_file, capsys, "--accept-unshown", "3,4", shared=True)[0] == 0


def test_a_critical_event_of_an_unknown_addendum_asks_for_a_newer_reader(store, newer, monkeypatch, clock):
    store.apply([ask("one", ext={"9999/tag": "blue"}), ask("two")], origin="agent")
    one = store.get("one")
    append_raw(store, [({"kind": "note9999", "uid": one.id, "uses": ["9999"], "critical": True},
                        {"text": "Changes what one means"})])
    monkeypatch.delitem(spec.ADDENDA, "9999")
    state = store.state()
    assert state.ok and one.id in state.newer
    assert fold.card(state, state.get("one"), START)["needs_newer_reader"] is True
    assert fold.card(state, state.get("two"), START)["needs_newer_reader"] is False
    with pytest.raises(v.DecisionError) as raised:
        store.apply([{"op": "withdraw", "key": "one"}], origin="agent")
    assert raised.value.code == "needs_newer_reader"
    store.apply([{"op": "withdraw", "key": "two"}], origin="agent")  # the rest of the queue goes on
    # A critical event that belongs to no decision stops the writes of this version altogether.
    append_raw(store, [({"kind": "rules9999", "uses": ["9999"], "critical": True, "visibility": "open"},
                        {"text": "From here on, another rule"})])
    assert store.state().needs_newer_reader is True
    with pytest.raises(v.DecisionError) as raised:
        store.apply([ask("three")], origin="agent")
    assert raised.value.code == "needs_newer_reader"


def test_a_later_event_may_use_another_hash_algorithm(store, capsys):
    store.apply([ask("one")], origin="agent")
    one = store.get("one")
    lines = read(store)
    salt, body = new_salt(), {"text": "Hashed with SHA3"}
    last = lines[-1]["header"]
    header = {"v": 1, "seq": last["seq"] + 1, "prev": digest(canonical(last), "sha3-256"), "at": last["at"],
              "kind": "comment", "uid": one.id, "visibility": "closed",
              "body_commitment": commitment(salt, body, "sha3-256"), "signature": None, "uses": [],
              "batch": last["seq"] + 1, "of": 1}
    lines.append({"header": header, "body": body, "salt": salt})
    write(store, lines)
    state = store.state()
    assert state.ok and [item["text"] for item in state.get("one").comments] == ["Hashed with SHA3"]
    assert header["body_commitment"].startswith("sha3-256:")
    store.apply([{"op": "withdraw", "key": "one"}], origin="agent")  # the next one is sha256 again
    assert store.state().ok and verified(store.root, capsys)[0] == 0
    # An algorithm this reader cannot compute is a stop, not a guess.
    lines = read(store)
    lines[-1]["header"]["body_commitment"] = "blake9:" + "0" * 64
    write(store, lines)
    assert store.state().integrity["reason"] == "unknown_algorithm"


def test_ext_is_checked_for_size_and_key_shape_only_and_unknown_ops_are_refused(store):
    for ext, fragment in (({"tag": 1}, "<addendum id>/<name>"), ({"0000/x": 1}, "<addendum id>/<name>"),
                          ({"0001/X": 1}, "<addendum id>/<name>"), ({"0001/x": 1.5}, "canonical JSON"),
                          ({"0001/x": "y" * 5000}, "4096 bytes"), ({f"0001/k{i}": i for i in range(17)}, "16 keys"),
                          ("text", "object")):
        with pytest.raises(v.DecisionError) as raised:
            store.apply([ask("one", ext=ext)], origin="agent")
        assert raised.value.code == "invalid_request" and fragment in str(raised.value), ext
    with pytest.raises(v.DecisionError) as raised:
        store.apply([{"op": "erase", "key": "one"}], origin="agent")
    assert raised.value.code == "invalid_request"
    store.apply([ask("one", ext={"0001/x": {"deep": [True, None, "ü"]}})], origin="agent")
    # An ask that sets only ext still revises the decision: its ext.
    assert store.apply([{"op": "ask", "key": "one", "ext": {"0001/y": 2}}], origin="agent")["results"][0][
        "change"] == "revised"
    assert store.get("one").ext == {"0001/x": {"deep": [True, None, "ü"]}, "0001/y": 2}
