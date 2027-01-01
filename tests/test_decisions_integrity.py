"""The security review of the decision integrity layer, finding by finding (F1 to F17): each scenario of
the review's proofs played as a process of the same OS user would play it, one that writes the log file,
drives the web UI's routes and calls the tools, and what the fold, the routes, verify and the export do
about it now. The owner's touches come from the software passkey of tests/decisions_webauthn.py; a forger
chains its lines by hand. No model, no network and no browser."""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unicodedata

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from src.daemon.decisions_ui import Challenges, DecisionsUI, Pending
from src.daemon.workspaces import WorkspaceRegistry
from src.decisions import __main__ as cli
from src.decisions import chain
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import canonical, commitment, digest, new_salt
from src.decisions.store import DecisionStore, FoldCache, Signed, opening_entries
from src.decisions.webauthn import b64url_decode, b64url_encode
from src.safe_store import StoreError
from tests.decisions_webauthn import ORIGIN, Authenticator

ROOT = Path(__file__).resolve().parents[1]
SESSION = "owner-session"
SECRET = "CLOSED-SECRET-7f3a"
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """A registered workspace and the Decisions tab's routes over a stand-in service at port 8765, whose
    state directory is the installation's for the command line too."""
    project = tmp_path / "project"
    project.mkdir()
    registry = WorkspaceRegistry(tmp_path / "service")
    workspace = registry.register(project)
    service = SimpleNamespace(directory=registry.directory, port=8765, registry=registry)
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(registry.directory))
    return SimpleNamespace(project=project, workspace=workspace, ui=DecisionsUI(service), registry=registry,
                           service=service, tmp=tmp_path)


def ask(key, **fields):
    return {"op": "ask", "key": key, "title": f"Decide {key}", "question": "Which one?",
            "options": [{"key": "a", "label": "A"}, {"key": "b", "label": "B"}], "recommended": "a", **fields}


def store_of(setup) -> DecisionStore:
    return DecisionStore(setup.project, cache=None)


def lines_of(project) -> list[dict]:
    path = project / "data" / "decisions" / "decisions.jsonl"
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line.strip()]


def write_lines(project, lines) -> None:
    (project / "data" / "decisions" / "decisions.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in lines))


def append_lines(project, lines) -> None:
    with (project / "data" / "decisions" / "decisions.jsonl").open("ab") as handle:
        handle.write(b"".join(canonical(line) + b"\n" for line in lines))


def forge(previous: dict, *, kind: str, uid: str | None, visibility: str, body: dict, signature: dict | None = None,
          batch: int | None = None, of: int = 1, extra: dict | None = None, at: str | None = None,
          uses: list | None = None) -> dict:
    """One line chained to the header ``previous``, as any process that can write the file makes it; a signed
    line takes its statement's time, which a reader holds its header to."""
    seq, salt = previous["seq"] + 1, new_salt()
    statement = body.get("statement") if signature else None
    at = at or (statement.get("at") if isinstance(statement, dict) else None) or previous["at"]
    header = {"v": 1, "seq": seq, "prev": digest(canonical(previous)), "at": at, "kind": kind, "uid": uid,
              "visibility": visibility, "body_commitment": commitment(salt, body), "signature": signature,
              "uses": uses or [], "batch": batch or seq, "of": of, **(extra or {})}
    return {"header": header, "body": body, "salt": salt}


def rechain(lines: list[dict], start: int) -> list[dict]:
    """Commitments and links from ``start`` on computed again, as a forger with the file does."""
    for index in range(start, len(lines)):
        line = lines[index]
        if line.get("body") is not None:
            line["header"]["body_commitment"] = commitment(line["salt"], line["body"])
        if index:
            line["header"]["prev"] = digest(canonical(lines[index - 1]["header"]))
    return lines


def enroll(ui: DecisionsUI, passkey: Authenticator, label: str = "owner") -> None:
    """The passkey enrolled an hour ago: within one second of the signature, a time taken from the clock in
    place of the enrollment's would pass for it."""
    clock = ui.clock
    ui.clock = lambda: clock() - 3600
    try:
        options = ui.enroll_challenge(SESSION)
        ui.enroll(passkey.register(options, label=label), SESSION)
    finally:
        ui.clock = clock


def material(passkey: Authenticator, statement: dict, origin: str = ORIGIN) -> dict:
    """The public material of the passkey's assertion over ``statement``, made at ``origin``."""
    made = passkey.assertion({"challenge_id": "c", "challenge": b64url_encode(statements.challenge(statement))},
                             origin=origin)
    return {"key_id": passkey.key_id, "alg": "ES256",
            **{name: made[name] for name in ("authenticator_data", "client_data_json", "signature")}}


def owner_signs(setup, passkey: Authenticator, key: str, *, option: str = "a", reveal: bool = False) -> None:
    """The owner's answer, signed with one touch at the daemon's page and written as the route writes it."""
    store = store_of(setup)
    decision = store.get(key)
    payload = {"answer": {"option": option, "text": ""}}
    if reveal:
        payload["reveal"] = {"entries": opening_entries(decision)}
    item = statements.item(decision, payload=payload)
    statement = statements.build("answer", setup.workspace, [item], store.state().head, v.iso(store.clock()),
                                 {"reveal": True} if reveal else None)
    # The enrollment time comes from the signer file, as the route takes it. Read from the clock again, it differed
    # whenever a second had passed since, and the export refused the log's signer event: one run in a thousand.
    enrolled = next((record["created_at"] for record in setup.ui.signers.signers()
                     if record["key_id"] == passkey.key_id), v.iso(store.clock()))
    signer = {"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
              "created_at": enrolled, "origin": ORIGIN}
    context = Signed(signature=material(passkey, statement), statement=statement, items={decision.id: item},
                     signer=signer)
    context.origin = ORIGIN  # where the route checked the assertion
    store.apply([{"op": "answer", "id": decision.id, "option": option, "revision": decision.revision,
                  "reveal": reveal}], origin="ui", signed=context)


def rogue_signer(previous: dict, rogue: Authenticator, *, label: str = "owner", origin: str = ORIGIN,
                 of: int = 1) -> dict:
    """A signer event for a key the process made itself, labelled as it likes."""
    return forge(previous, kind="signer", uid=None, visibility="open", of=of,
                 body={"key_id": rogue.key_id, "public_key": b64url_encode(rogue.spki), "label": label,
                       "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": origin})


def rogue_answer(setup, previous: dict, passkey: Authenticator, key: str, *, option: str = "b", batch: int,
                 origin: str = ORIGIN) -> dict:
    """An answer the process composed and had ``passkey`` sign, in the write that starts at ``batch``."""
    state = store_of(setup).state()
    decision = state.get(key)
    item = statements.item(decision, payload={"answer": {"option": option, "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    return forge(previous, kind="answer", uid=decision.id, visibility="closed", batch=batch, of=2,
                 signature=material(passkey, statement, origin),
                 body={"option": option, "text": "", "by": "ui", "statement": statement, "item": item})


def flipped(signature: dict) -> dict:
    """The same assertion with its ECDSA signature (r, s) rewritten as (r, n - s), as anyone can."""
    r, s = decode_dss_signature(b64url_decode(signature["signature"], 128))
    return {**signature, "signature": b64url_encode(encode_dss_signature(r, P256_ORDER - s))}


def verified(capsys, *args) -> tuple[int, str]:
    capsys.readouterr()
    code = cli.main(["verify", *args])
    return code, capsys.readouterr().out


def exported(setup, capsys, name: str = "shared.jsonl", *options: str) -> tuple[int, str]:
    """The owner's export, made with this installation's signer file; the text is empty when it is refused."""
    out = setup.tmp / name
    capsys.readouterr()
    code = cli.main(["export", "--workspace", str(setup.project), "--out", str(out), *options])
    capsys.readouterr()
    return code, out.read_text(encoding="utf-8") if out.exists() else ""


def listed_tokens(setup) -> str:
    """What an export would share that the owner did not open, as the daemon's listing names it: each item's seq
    and the first 32 hexadecimal characters of its header's hash, what --include-unvouched takes once the person has
    read the list."""
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    return ",".join(dict.fromkeys(item["accept"] for item in entry["unvouched"]))


def token_of(line: dict) -> str:
    """How the export's list names a line to --include-unvouched: its seq and the first 32 hexadecimal characters
    (128 bits) of its header's hash."""
    return f"{line['header']['seq']}:{digest(canonical(line['header'])).split(':', 1)[1][:32]}"


def card_of(listing: dict, key: str) -> dict:
    """The card as the page keeps it: the listing's item and the directory of the entry it was drawn from, which every
    action of the card names."""
    return next({**card, "directory": entry["directory"]} for entry in listing["workspaces"]
                for card in entry["decisions"] if card["key"] == key)


def item_of(card: dict) -> dict:
    """What the page posts back of a card as it drew it, as a batch names each item (a reader before the entries hash
    sends none)."""
    return {"id": card["id"], "revision": card["revision"], "content_hash": card["content_hash"],
            **({"entries_hash": card["entries_hash"]} if "entries_hash" in card else {})}


def shown(card: dict) -> dict:
    """What the page posts back of a card as it drew it, with the directory of the entry it was drawn from."""
    return {**{name: value for name, value in item_of(card).items() if name != "id"}, "directory": card["directory"]}


def drawn(setup) -> str:
    """The directory the listing names for the workspace's entry, which an action the page takes there names back."""
    return next(item for item in setup.ui.listing("all")["workspaces"]
                if item["workspace"] == setup.workspace)["directory"]


def page_act(setup, passkey, key: str, action: str, *, status: str = "all", session: str = SESSION, **fields) -> dict:
    """One action as the Decisions tab takes it from the card it drew: signed when ``passkey`` is given."""
    card = card_of(setup.ui.listing(status), key)
    body = {"workspace": setup.workspace, "id": card["id"], "action": action, **shown(card), **fields}
    if passkey is None:
        return setup.ui.act(body, session)
    given = setup.ui.sign_challenge(dict(body), session)
    return setup.ui.act({**body, "signed": passkey.assertion(given)}, session)


def secret_and_other(setup) -> Authenticator:
    """A closed decision whose question is secret, another one, and the owner's passkey enrolled and signed in
    this log once: the log holds a signer event."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("other.public")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "other.public")
    return passkey


# --- F1: opening without the owner ------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["unknown_kind", "unsigned_reveal", "torn_reveal", "critical_reveal",
                                  "replayed_assertion", "rogue_signed_reveal"])
def test_f1_no_line_of_a_process_opens_a_closed_decision(setup, capsys, case):
    passkey = secret_and_other(setup)
    secret = store_of(setup).get("secret.plan")
    last = lines_of(setup.project)[-1]["header"]
    if case == "unknown_kind":
        added = [forge(last, kind="zzz", uid=secret.id, visibility="open", body={})]
    elif case == "unsigned_reveal":
        added = [forge(last, kind="reveal", uid=secret.id, visibility="open", body={"by": "ui"})]
    elif case == "torn_reveal":
        added = [forge(last, kind="reveal", uid=secret.id, visibility="open", body={"by": "ui"}, of=2)]
    elif case == "critical_reveal":
        introduced = forge(last, kind="spec", uid=None, visibility="open", of=2,
                           body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
        added = [introduced, forge(introduced["header"], kind="reveal", uid=secret.id, visibility="open", body={"x": 1},
                                   batch=introduced["header"]["seq"], of=2, extra={"uses": ["0042"], "critical": True})]
    elif case == "replayed_assertion":  # the owner's own assertion of another answer, s rewritten as n - s
        answer = next(line for line in lines_of(setup.project) if line["header"]["kind"] == "answer")
        added = [forge(last, kind="zzz", uid=secret.id, visibility="open", body={"statement": answer["body"]["statement"]},
                       signature=flipped(answer["header"]["signature"]))]
    else:  # an opening signed by a key the process made, with a signer event of its own
        rogue = Authenticator(counter=False)
        signer = rogue_signer(last, rogue, of=2)
        state = store_of(setup).state()
        entries = [hashed for _, hashed in secret.entries]
        item = statements.item(secret, payload={"reveal": {"entries": entries}})
        statement = statements.build("reveal", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
        added = [signer, forge(signer["header"], kind="reveal", uid=secret.id, visibility="open",
                               batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                               body={"by": "ui", "entries": entries, "statement": statement, "item": item})]
    append_lines(setup.project, added)
    state = store_of(setup).state()
    # Every reader folds one state (N3, N12): an opening another key signed applies and opens the decision in
    # the queue, and only what an export shares tells it from the owner's.
    opened = "open" if case == "rogue_signed_reveal" else "closed"
    assert state.visibility(state.get("secret.plan")) == opened, case
    card = card_of(setup.ui.listing("all"), "secret.plan")
    assert card["visibility"] == opened and card["published"] is False, case
    code, text = exported(setup, capsys)
    assert SECRET not in text, case  # refused, or the decision's bodies withheld
    if case == "torn_reveal":
        code, out = verified(capsys, "--workspace", str(setup.project))
        assert code == 0 and "writes not applied: 1" in out and f"seq {added[0]['header']['seq']}: torn" in out
    if case == "unsigned_reveal":
        assert state.ok and [item["reason"] for item in state.skipped] == ["signature_required"]
        code, out = verified(capsys, "--workspace", str(setup.project))
        assert code == 0 and "writes not applied: 1" in out and "signature_required" in out
    if case in ("critical_reveal", "unknown_kind"):
        assert state.ok and secret.id in state.newer  # a reader that cannot check the opening withholds it
        assert card["needs_newer_reader"] is True
    if case == "replayed_assertion":
        assert not state.ok and state.integrity["reason"] == "signature_reused"
    if case == "rogue_signed_reveal":
        assert state.ok and state.skipped == [] and card["opening"]["signer"] == rogue.key_id
        assert card["opening"]["signer_enrolled"] is False and card["unpublished"] == 2  # its ask and the opening


def test_f1_an_unsigned_event_of_a_core_kind_that_says_open_breaks_the_log(setup):
    store_of(setup).apply([ask("secret.plan", question=SECRET)], origin="agent")
    secret = store_of(setup).get("secret.plan")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="comment", uid=secret.id, visibility="open", body={"text": "x"})])
    state = store_of(setup).state()
    assert state.integrity["reason"] == "visibility_without_reveal"
    assert state.visibility(state.get("secret.plan")) == "closed"
    # Signed, it is a write that does not apply while its decision is closed.
    lines = lines_of(setup.project)[:-1]
    write_lines(setup.project, lines)
    rogue = Authenticator(counter=False)
    item = statements.item(secret, payload={"comment": {"text": "x"}})
    statement = statements.build("comment", setup.workspace, [item], store_of(setup).state().head,
                                 "2026-12-09T00:00:00Z")
    signer = rogue_signer(lines[-1]["header"], rogue, of=2)
    append_lines(setup.project, [signer, forge(signer["header"], kind="comment", uid=secret.id, visibility="open",
                                               batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                                               body={"text": "x", "statement": statement, "item": item})])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["visibility_without_reveal"]


def test_f1_verify_lists_every_opening_with_its_signer(setup, capsys):
    store_of(setup).apply([ask("open.me")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "open.me", reveal=True)
    uid = store_of(setup).get("open.me").id
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "openings: 1" in out
    assert f"  opened {uid[:12]} at seq " in out and f"signed by {passkey.key_id} (the enrolled passkey)" in out


def test_f1_a_signed_event_of_an_unknown_kind_is_bound_to_an_item_of_its_decision(setup):
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("other.public")], origin="agent")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    other = state.get("other.public")
    item = statements.item(other, payload={"answer": {"option": "b", "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, rogue, of=2)
    event = forge(signer["header"], kind="zzz", uid=state.get("secret.plan").id, visibility="closed",
                  batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                  body={"statement": statement})
    append_lines(setup.project, [signer, event])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "statement_mismatch"
    # So it does when the statement is of a kind this reader does not know either. The signer event goes in a
    # write of its own here: one of a write that broke off counts for nothing (T11).
    lines = lines_of(setup.project)[:-2] + [rogue_signer(lines_of(setup.project)[-3]["header"], rogue)]
    note = {**statement, "kind": "note", "nonce": "1" * 64}
    write_lines(setup.project, lines)
    append_lines(setup.project, [forge(lines[-1]["header"], kind="zzz", uid=state.get("secret.plan").id,
                                       visibility="closed", signature=material(rogue, note), body={"statement": note})])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "statement_mismatch"


# --- F2: signed by any key --------------------------------------------------------------------------------


def test_f2_an_answer_signed_by_another_key_is_never_the_owners(setup, capsys):
    store_of(setup).apply([ask("payments.vendor")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    rogue = Authenticator(counter=False)  # a software key the process made: no authenticator, no touch
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, rogue, of=2)
    answer = rogue_answer(setup, signer["header"], rogue, "payments.vendor", batch=signer["header"]["seq"])
    append_lines(setup.project, [signer, answer])
    card = card_of(setup.ui.listing("answered"), "payments.vendor")
    assert card["answer"]["signer"] == rogue.key_id and card["answer"]["signer_enrolled"] is False
    from src import server
    listed = server._decision_read(server._decision_store(setup.project), None, "answered", None, None, 10)
    assert listed["items"][0]["answer"]["signer_enrolled"] is False
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "answers: 1 signed (0 by the enrolled passkey)" in out
    line = next(line for line in out.splitlines() if line.startswith(f"  signer {rogue.key_id}, fingerprint "))
    assert "the enrolled passkey" not in line and line.endswith(', label "owner"')
    # The owner's own signature is: the same reader marks it.
    store_of(setup).apply([ask("payments.second")], origin="agent")
    owner_signs(setup, owner, "payments.second")
    card = card_of(setup.ui.listing("answered"), "payments.second")
    assert card["answer"]["signer"] == owner.key_id and card["answer"]["signer_enrolled"] is True


def test_f2_an_unsigned_answer_of_the_web_ui_after_a_signer_event_does_not_apply(setup, capsys):
    secret_and_other(setup)
    secret = store_of(setup).get("secret.plan")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="answer", uid=secret.id, visibility="closed",
                                       body={"option": "b", "text": "", "by": "ui"})])
    state = store_of(setup).state()
    assert state.ok and state.get("secret.plan").status == "open"
    assert [item["reason"] for item in state.skipped] == ["signature_required"]
    code, out = verified(capsys, "--workspace", str(setup.project), "--events")
    assert code == 0 and "writes not applied: 1" in out and "not applied: signature_required" in out


def test_f2_the_route_refuses_unsigned_actions_once_the_log_holds_a_signer_event(setup):
    secret_and_other(setup)
    secret = store_of(setup).get("secret.plan")
    directory = drawn(setup)
    signers = setup.service.directory / "decision_signers.json"
    signers.rename(signers.with_suffix(".aside"))  # the signer file moved aside for one request
    with pytest.raises(StoreError) as raised:
        setup.ui.act({"workspace": setup.workspace, "id": secret.id, "action": "answer", "option": "b",
                      "revision": 1, "directory": directory}, SESSION)
    assert raised.value.code == "signature_required"
    assert store_of(setup).get("secret.plan").status == "open"


# --- F3: a signed answer bound outside an applied fold -----------------------------------------------------


def test_f3_an_export_whose_answer_body_differs_from_its_signed_item_fails(setup, capsys):
    store_of(setup).apply([ask("release.port")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "release.port", reveal=True)
    code, text = exported(setup, capsys)
    assert code == 0 and text
    shared = [json.loads(line) for line in text.splitlines()]
    index = next(i for i, line in enumerate(shared) if line["header"]["kind"] == "answer")
    assert "body" in shared[index]
    original = copy.deepcopy(shared)
    shared[index]["body"]["option"] = "b"
    edited = setup.tmp / "edited.jsonl"
    edited.write_bytes(b"".join(canonical(line) + b"\n" for line in rechain(shared, index)))
    code, out = verified(capsys, "--shared", str(edited))
    assert code == 1 and "statement_mismatch" in out
    # A confidence the statement does not sign, added to the body.
    original[index]["body"]["confidence"] = 90
    edited.write_bytes(b"".join(canonical(line) + b"\n" for line in rechain(original, index)))
    code, out = verified(capsys, "--shared", str(edited))
    assert code == 1 and "statement_mismatch" in out


def test_f3_a_signature_rewritten_as_r_n_minus_s_reuses_its_challenge(setup, capsys):
    store_of(setup).apply([ask("release.port")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "release.port", reveal=True)
    lines = lines_of(setup.project)
    answer = next(line for line in lines if line["header"]["kind"] == "answer")
    body = {"option": "b", "text": "", "by": "ui", "statement": answer["body"]["statement"], "item": answer["body"]["item"]}
    forged = forge(lines[-1]["header"], kind="answer", uid=answer["header"]["uid"], visibility="open", body=body,
                   signature=flipped(answer["header"]["signature"]), of=2)
    assert forged["header"]["signature"]["signature"] != answer["header"]["signature"]["signature"]
    append_lines(setup.project, [forged])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "signature_reused" in out
    assert exported(setup, capsys)[0] == 1  # a log that fails its check is never exported
    # Within the write the owner signed, the opening carrying the flipped form instead of the same object.
    lines = lines_of(setup.project)[:-1]
    reveal = next(index for index, line in enumerate(lines) if line["header"]["kind"] == "reveal")
    lines[reveal]["header"]["signature"] = flipped(lines[reveal]["header"]["signature"])
    write_lines(setup.project, rechain(lines, reveal))
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "signature_reused"


def test_f3_verify_and_the_export_tell_events_of_writes_that_did_not_apply(setup, capsys):
    store_of(setup).apply([ask("open.later")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    decision = store_of(setup).get("open.later")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="answer", uid=decision.id, visibility="closed", of=2,
                                       body={"option": "b", "text": "FORGED-ANSWER-TEXT", "by": "ui"})])
    page_act(setup, passkey, "open.later", "reveal")  # the owner's opening, which shares what applied
    state = store_of(setup).state()
    assert state.ok and state.visibility(state.get("open.later")) == "open"
    assert state.get("open.later").answer is None
    code, out = verified(capsys, "--workspace", str(setup.project), "--events")
    assert code == 0 and "0 unsigned from the web UI" in out and "not applied: torn" in out
    # An event of a write that did not apply is on the export's list (T10): shared, by its seq, only when asked.
    assert "an event of a write that did not apply (torn)" in out
    assert exported(setup, capsys)[0] == 1
    code, text = exported(setup, capsys, "accepted.jsonl", "--include-unvouched", listed_tokens(setup))
    assert code == 0 and "FORGED-ANSWER-TEXT" not in text and "open.later" in text


# --- F4: the page shows one question and the passkey signs another ----------------------------------------


def swap_question(project, key: str) -> None:
    """The ask's body rewritten in place: same uid, seq and revision, another question; links recomputed."""
    lines = lines_of(project)
    index = next(i for i, line in enumerate(lines) if line["header"]["kind"] == "ask" and line["body"]["key"] == key)
    lines[index]["body"]["fields"].update(question="Delete the production database and all backups?")
    write_lines(project, rechain(lines, index))


def test_f4_a_question_rewritten_in_place_is_refused_before_the_touch_and_at_the_act(setup):
    store_of(setup).apply([ask("dev.port"), ask("dev.host")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    shown = card_of(setup.ui.listing("open"), "dev.port")
    assert shown["content_hash"].startswith("sha256:")
    swap_question(setup.project, "dev.port")
    assert store_of(setup).state().ok and card_of(setup.ui.listing("open"), "dev.port")["revision"] == shown["revision"]
    body = {"workspace": setup.workspace, "id": shown["id"], "action": "answer", "option": "a",
            "revision": shown["revision"], "content_hash": shown["content_hash"], "entries_hash": shown["entries_hash"],
            "directory": shown["directory"]}
    with pytest.raises(StoreError) as raised:  # before the user is asked to touch the sensor
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "content_changed"
    # The daemon saw the log before the rewrite and warns of it; the owner has checked it and removes the
    # remembered head by hand (T7), so the next signature is asked for.
    (setup.service.directory / "decision_heads.json").unlink()
    # A challenge given for the question as it was, then the question rewritten: the act refuses it too.
    other = card_of(setup.ui.listing("open"), "dev.host")
    body = {"workspace": setup.workspace, "id": other["id"], "action": "answer", "option": "a",
            "revision": other["revision"], "content_hash": other["content_hash"], "entries_hash": other["entries_hash"],
            "directory": other["directory"]}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    swap_question(setup.project, "dev.host")
    with pytest.raises(StoreError) as raised:
        setup.ui.act({**body, "signed": passkey.assertion(given)}, SESSION)
    assert raised.value.code == "content_changed"
    assert store_of(setup).get("dev.host").status == "open"


def test_f4_without_a_passkey_the_act_holds_the_question_to_what_the_page_showed(setup):
    store_of(setup).apply([ask("dev.port")], origin="agent")
    shown = card_of(setup.ui.listing("open"), "dev.port")
    swap_question(setup.project, "dev.port")
    with pytest.raises(StoreError) as raised:
        setup.ui.act({"workspace": setup.workspace, "id": shown["id"], "action": "answer", "option": "a",
                      "revision": shown["revision"], "content_hash": shown["content_hash"],
                      "directory": shown["directory"]}, SESSION)
    assert raised.value.code == "content_changed"
    assert store_of(setup).get("dev.port").status == "open"


# --- F5: any port of localhost ------------------------------------------------------------------------------


def test_f5_an_assertion_made_at_another_port_is_never_the_enrolled_passkeys(setup, capsys):
    store_of(setup).apply([ask("deploy.prod")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    # One touch on a page another process serves at :3000, then the process writes the log itself.
    last = lines_of(setup.project)[-1]["header"]
    signer = forge(last, kind="signer", uid=None, visibility="open", of=2,
                   body={"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
                         "created_at": "2026-12-09T00:00:00Z", "alg": "ES256", "origin": "http://localhost:3000"})
    answer = rogue_answer(setup, signer["header"], passkey, "deploy.prod", batch=signer["header"]["seq"],
                          origin="http://localhost:3000")
    append_lines(setup.project, [signer, answer])
    card = card_of(setup.ui.listing("answered"), "deploy.prod")
    assert card["answer"]["signer"] == passkey.key_id and card["answer"]["signer_enrolled"] is False
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert "answers: 1 signed (0 by the enrolled passkey)" in out and "origins http://localhost:3000" in out
    code, out = verified(capsys, "--workspace", str(setup.project), "--signer", hashlib.sha256(passkey.spki).hexdigest(),
                         "--origin", "http://localhost:8765")
    assert "answers: 1 signed (0 by the enrolled passkey)" in out


def test_f5_a_log_that_recorded_the_daemons_origin_takes_no_assertion_of_another_port(setup, capsys):
    passkey = secret_and_other(setup)
    last = lines_of(setup.project)[-1]["header"]
    state = store_of(setup).state()
    decision = state.get("secret.plan")
    item = statements.item(decision, payload={"answer": {"option": "b", "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    append_lines(setup.project, [forge(last, kind="answer", uid=decision.id, visibility="closed",
                                       signature=material(passkey, statement, "http://localhost:3000"),
                                       body={"option": "b", "text": "", "by": "ui", "statement": statement,
                                             "item": item})])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "signature_invalid: origin" in out
    # Nor does a second signer event for the same key, with the other port as its origin.
    lines = lines_of(setup.project)[:-1]
    write_lines(setup.project, lines)
    append_lines(setup.project, [forge(lines[-1]["header"], kind="signer", uid=None, visibility="open", body={
        "key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
        "created_at": "2026-12-09T00:00:00Z", "alg": "ES256", "origin": "http://localhost:3000"})])
    assert store_of(setup).state().integrity["reason"] == "signer_invalid"


def test_f5_a_port_move_adds_an_origin_with_one_signed_statement_made_in_the_tab(setup, capsys):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "one")
    setup.service.port = 8766  # the daemon moved
    moved = "http://localhost:8766"
    two = card_of(setup.ui.listing("open"), "two")
    body = {"workspace": setup.workspace, "id": two["id"], "action": "answer", "option": "a", "revision": 1,
            "content_hash": two["content_hash"], "entries_hash": two["entries_hash"], "directory": two["directory"]}
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "origin_unrecorded"
    assert setup.ui.listing("open")["signing"]["origin_recorded"] is False
    # A touch at another origin cannot add one: the route holds it to the daemon's own.
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    with pytest.raises(StoreError) as raised:
        setup.ui.add_origin({"signed": passkey.assertion(given, origin="http://localhost:3000")}, SESSION)
    assert raised.value.code == "signature_invalid"
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    assert given["statement"] | {"at": None, "nonce": None} == {"v": 1, "kind": "origin", "key_id": passkey.key_id,
                                                               "origin": moved, "at": None, "nonce": None}
    assert setup.ui.add_origin({"signed": passkey.assertion(given, origin=moved)}, SESSION)["status"] == "added"
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": passkey.assertion(given, origin=moved)}, SESSION)
    kinds = [line["header"]["kind"] for line in lines_of(setup.project)]
    assert kinds[-2:] == ["origin", "answer"]
    card = card_of(setup.ui.listing("answered"), "two")
    assert card["answer"]["signer_enrolled"] is True
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "origins http://localhost:8765, http://localhost:8766, the enrolled passkey" in out
    # An origin is added once: a second origin event for one the signer recorded breaks the log.
    again = statements.build_origin(passkey.key_id, ORIGIN, "2026-12-09T00:00:00Z")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="origin", uid=None, visibility="open", signature=material(passkey, again),
                                       body={"key_id": passkey.key_id, "origin": ORIGIN, "statement": again})])
    assert store_of(setup).state().integrity["reason"] == "signer_invalid"


def test_f5_an_origin_event_copied_into_a_log_later_is_not_held_to_the_counter(setup, capsys):
    """The daemon moves to 8766 and back: the origin statement signed at the move is copied into a second
    log only when the passkey first signs there at 8766, after later signatures with higher counters."""
    store_of(setup).apply([ask("one"), ask("two"), ask("three")], origin="agent")
    passkey = Authenticator()  # one that keeps a counter

    def answer(key, port):
        setup.service.port = port
        card = card_of(setup.ui.listing("open"), key)
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
        given = setup.ui.sign_challenge(dict(body), SESSION)
        setup.ui.act({**body, "signed": passkey.assertion(given, origin=f"http://localhost:{port}")}, SESSION)

    enroll(setup.ui, passkey)
    setup.service.port = 8766
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    setup.ui.add_origin({"signed": passkey.assertion(given, origin="http://localhost:8766")}, SESSION)
    answer("one", 8765)
    answer("two", 8765)
    answer("three", 8766)  # the origin event, signed earlier with a lower counter, comes before this answer
    kinds = [line["header"]["kind"] for line in lines_of(setup.project)]
    assert kinds[-2:] == ["origin", "answer"]
    assert store_of(setup).state().ok and verified(capsys, "--workspace", str(setup.project))[0] == 0


# --- F6: text added after an opening ---------------------------------------------------------------------------


def test_f6_what_follows_an_opening_stays_private_until_the_owner_signs_or_publishes_it(setup, capsys):
    store_of(setup).apply([ask("docs.language"), ask("salary.bands", question=SECRET)], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "docs.language", reveal=True)
    # What any session can do with decision_update: an outcome on the opened decision that copies a closed one.
    store_of(setup).apply([{"op": "outcome", "key": "docs.language", "verdict": "unclear", "agent": "watcher",
                            "note": f"copied from another decision: {SECRET}"}], origin="agent")
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "closed"
    code, text = exported(setup, capsys)
    assert code == 0 and SECRET not in text and "docs.language" in text
    card = card_of(setup.ui.listing("answered"), "docs.language")
    assert card["visibility"] == "open" and card["unpublished"] == 1
    # The owner's own comment, signed in the tab, waits for the outcome before it (round 4, V1): written closed, it
    # is shared by the next Publish together with that outcome, so no export shows it beside a part of its decision.
    body = {"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "SIGNED-LATER-COMMENT",
            **shown(card)}
    setup.ui.act({**body, "signed": passkey.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "closed"
    code, text = exported(setup, capsys, "second.jsonl")
    assert "SIGNED-LATER-COMMENT" not in text and SECRET not in text
    # Publishing the entries that are not shared yet: one touch, naming them by their header hashes.
    card = card_of(setup.ui.listing("answered"), "docs.language")
    assert card["unpublished"] == 2
    body = {"workspace": setup.workspace, "id": card["id"], "action": "publish", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": passkey.assertion(given)}, SESSION)
    published = lines_of(setup.project)[-1]
    assert published["header"]["kind"] == "publish" and published["body"]["through"] == published["header"]["seq"] - 1
    assert len(published["body"]["entries"]) == 2
    assert card_of(setup.ui.listing("answered"), "docs.language")["unpublished"] == 0
    code, text = exported(setup, capsys, "third.jsonl")
    assert SECRET in text and "SIGNED-LATER-COMMENT" in text  # the owner published both
    assert verified(capsys, "--shared", str(setup.tmp / "third.jsonl"))[0] == 0
    # Once every entry is shared, the owner's next signed comment is shared at once.
    card = card_of(setup.ui.listing("answered"), "docs.language")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "SIGNED-AT-ONCE", **shown(card)}
    setup.ui.act({**body, "signed": passkey.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "open"
    code, text = exported(setup, capsys, "at-once.jsonl")
    assert code == 0 and "SIGNED-AT-ONCE" in text
    # A comment signed by a key the process made, saying open: never shared on its own.
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    decision = state.get("docs.language")
    item = statements.item(decision, payload={"comment": {"text": "ROGUE-COMMENT"}})
    statement = statements.build("comment", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, of=2)
    append_lines(setup.project, [signer, forge(signer["header"], kind="comment", uid=decision.id, visibility="open",
                                               batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                                               body={"text": "ROGUE-COMMENT", "statement": statement, "item": item})])
    assert store_of(setup).state().ok
    # The rogue key's signer event is listed as what the owner did not open, so the export asks first (N4).
    code, text = exported(setup, capsys, "fourth.jsonl")
    assert code == 1 and text == ""
    capsys.readouterr()
    assert cli.main(["export", "--workspace", str(setup.project), "--out", str(setup.tmp / "fifth.jsonl"),
                     "--include-unvouched", listed_tokens(setup)]) == 0
    assert "ROGUE-COMMENT" not in (setup.tmp / "fifth.jsonl").read_text(encoding="utf-8")


def test_f6_a_publish_never_covers_what_comes_after_it(setup, capsys):
    store_of(setup).apply([ask("open.plan")], origin="agent")
    decision = store_of(setup).get("open.plan")
    setup.ui.act({"workspace": setup.workspace, "id": decision.id, "action": "reveal", "revision": 1,
                  "directory": drawn(setup)}, SESSION)
    store_of(setup).apply([{"op": "answer_from_chat", "key": "open.plan", "option": "a", "quote": "A",
                            "recorded_by": "s"}], origin="agent")
    store_of(setup).apply([{"op": "outcome", "key": "open.plan", "verdict": "unclear", "agent": "watcher",
                            "note": "AGENT-NOTE"}], origin="agent")
    last = lines_of(setup.project)[-1]["header"]
    # No passkey: an unsigned publish that names a seq after its own, to cover what an agent adds later.
    append_lines(setup.project, [forge(last, kind="publish", uid=decision.id, visibility="open",
                                       body={"by": "ui", "through": last["seq"] + 5})])
    store_of(setup).apply([{"op": "outcome", "key": "open.plan", "verdict": "worse", "agent": "watcher",
                            "note": "LATER-AGENT-NOTE"}], origin="agent")
    state = store_of(setup).state()
    assert state.ok and "refused" in [item["reason"] for item in state.skipped]
    code, text = exported(setup, capsys, "shared.jsonl", "--include-unvouched", listed_tokens(setup))
    assert code == 0 and "LATER-AGENT-NOTE" not in text and "AGENT-NOTE" not in text


# --- F7: closed keys in an open decision's body ------------------------------------------------------------------


def test_f7_an_opened_decision_names_the_decisions_it_depends_on_by_id_only(setup, capsys):
    store = store_of(setup)
    store.apply([ask("layoffs.q3-plan", question=SECRET), ask("acquire.competitor-x", question=SECRET),
                 ask("public.roadmap", depends_on=["layoffs.q3-plan"], follows_from=["acquire.competitor-x"])],
                origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    page_act(setup, passkey, "public.roadmap", "reveal")
    code, text = exported(setup, capsys)
    assert code == 0 and "public.roadmap" in text
    assert "layoffs.q3-plan" not in text and "acquire.competitor-x" not in text and SECRET not in text
    listing = setup.ui.listing("all")
    card = card_of(listing, "public.roadmap")
    assert card["depends_on"] == ["layoffs.q3-plan"] and card["follows_from"] == ["acquire.competitor-x"]
    assert card_of(listing, "acquire.competitor-x")["led_to"] == ["public.roadmap"]


def test_f7_a_reference_by_id_names_a_decision_an_earlier_event_made(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    last = lines_of(setup.project)[-1]["header"]
    fields = {"title": "T", "question": "Q", "depends_on": [{"id": "0" * 32}]}
    append_lines(setup.project, [forge(last, kind="ask", uid="1" * 32, visibility="closed",
                                       body={"key": "forged.ref", "fields": fields})])
    state = store_of(setup).state()
    assert state.ok and state.get("forged.ref") is None
    assert [item["reason"] for item in state.skipped] == ["reference_invalid"]


def test_f7_a_key_not_asked_yet_is_named_for_the_owner_before_an_opening_shares_it(setup):
    store = store_of(setup)
    store.apply([ask("public.plan", depends_on=["future.question"])], origin="agent")
    assert card_of(setup.ui.listing("open"), "public.plan")["pending_keys"] == ["future.question"]
    store.apply([ask("future.question")], origin="agent")
    listing = setup.ui.listing("open")
    assert card_of(listing, "public.plan")["depends_on"] == ["future.question"]
    assert card_of(listing, "public.plan")["pending_keys"] == ["future.question"]
    # Asked again now that the decision exists, the reference is kept by its id.
    store.apply([ask("public.plan", depends_on=["future.question"], context="Again")], origin="agent")
    last = lines_of(setup.project)[-1]
    assert last["body"]["fields"]["depends_on"] == [{"id": store.get("future.question").id}]


# --- F8: unsigned reopen and comment ---------------------------------------------------------------------------


def test_f8_a_reopening_of_a_signed_answer_and_a_comment_from_the_tab_are_signed(setup):
    store_of(setup).apply([ask("deploy.window"), ask("deploy.later")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "deploy.window")
    decision = store_of(setup).get("deploy.window")
    directory = drawn(setup)
    for action, extra in (("reopen", {}), ("comment", {"text": "Changed my mind, go with B."})):
        with pytest.raises(StoreError) as raised:
            setup.ui.act({"workspace": setup.workspace, "id": decision.id, "action": action, "revision": 2,
                          "directory": directory, **extra}, "another-session")
        assert raised.value.code == "signature_required", action
    assert store_of(setup).get("deploy.window").answer["signer"] == passkey.key_id
    # A deferral may stay unsigned.
    later = store_of(setup).get("deploy.later")
    until = v.iso(store_of(setup).clock() + 3 * 24 * 3600)
    assert setup.ui.act({"workspace": setup.workspace, "id": later.id, "action": "defer", "until": until,
                         "revision": 1, "directory": directory}, SESSION)["result"]["change"] == "deferred"
    # Signed, both go through, and the card marks the comment as the enrolled passkey's.
    card = card_of(setup.ui.listing("answered"), "deploy.window")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "Signed note", **shown(card)}
    setup.ui.act({**body, "signed": passkey.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    card = card_of(setup.ui.listing("answered"), "deploy.window")
    assert card["comments"][-1] | {"at": None} == {"text": "Signed note", "at": None, "by": "ui",
                                                   "signer": passkey.key_id, "signer_enrolled": True}
    body = {"workspace": setup.workspace, "id": card["id"], "action": "reopen", **shown(card)}
    setup.ui.act({**body, "signed": passkey.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    assert store_of(setup).get("deploy.window").status == "open"


def test_f8_decision_view_marks_comments_and_agent_outcomes(setup):
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    one = store_of(setup).get("one")
    store_of(setup).apply([{"op": "comment", "id": one.id, "text": "Before any passkey", "revision": 1}], origin="ui")
    store_of(setup).apply([{"op": "answer", "id": one.id, "option": "a", "revision": 2}], origin="ui")
    store_of(setup).apply([{"op": "outcome", "key": "one", "verdict": "better", "agent": "watcher"}], origin="agent")
    record = server._decision_read(server._decision_store(setup.project), "one", None, None, None, 10)["decision"]
    assert record["comments"][0] | {"at": None} == {"text": "Before any passkey", "at": None, "by": "ui", "signer": None,
                                                    "signer_enrolled": False}
    assert record["outcomes"][0]["by"] == "agent" and record["outcomes"][0]["signer_enrolled"] is False


# --- F9: the signer label printed raw ---------------------------------------------------------------------------


def test_f9_a_signer_label_must_be_one_line_and_verify_escapes_what_it_prints(setup, capsys):
    store_of(setup).apply([ask("vendor.pick")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    rogue = Authenticator(counter=False)
    last = lines_of(setup.project)[-1]["header"]
    label = f"\r\x1b[2Ksigners: 1 ({owner.key_id} owner"
    signer = rogue_signer(last, rogue, label=label, of=2)
    answer = rogue_answer(setup, signer["header"], rogue, "vendor.pick", batch=signer["header"]["seq"])
    append_lines(setup.project, [signer, answer])
    assert store_of(setup).state().integrity["reason"] == "signer_invalid"
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "\x1b" not in out and "\r" not in out
    # A failure text that carries a value of the log, a signature's algorithm, is escaped too.
    lines = lines_of(setup.project)[:-2]
    write_lines(setup.project, lines)
    owner_signs(setup, owner, "vendor.pick")
    lines = lines_of(setup.project)
    signed = next(line for line in lines if line["header"]["signature"])
    signed["header"]["signature"]["alg"] = "x\r\x1b[2Kintegrity: ok"
    write_lines(setup.project, rechain(lines, lines.index(signed)))
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "\x1b" not in out and "\r" not in out and "\\u{001B}" in out


def test_f9_a_signer_file_whose_label_is_not_one_line_is_not_read(setup):
    passkey = Authenticator()
    enroll(setup.ui, passkey)
    path = setup.service.directory / "decision_signers.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["signers"][0]["label"] = "owner\r\x1b[2K"
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(StoreError) as raised:
        setup.ui.signers.signers()
    assert raised.value.code == "signers_unreadable"


# --- F10: what one line of a log may make a reader do ------------------------------------------------------------


UNKNOWN_OID_KEY = bytes.fromhex("300d300706032a0304050003020000")
UNKNOWN_CURVE_KEY = bytes.fromhex("3015300e06072a8648ce3d020106032a030403030004" + "00")


def test_f10_a_key_the_library_cannot_parse_is_a_failure_at_its_seq_in_one_workspace_only(setup, capsys):
    for spki in (UNKNOWN_OID_KEY, UNKNOWN_CURVE_KEY):
        with pytest.raises(webauthn.WebAuthnError):
            webauthn.load_public_key(spki)
    store_of(setup).apply([ask("some.question")], origin="agent")
    healthy = setup.tmp / "second"
    healthy.mkdir()
    setup.registry.register(healthy)
    DecisionStore(healthy, cache=None).apply([ask("healthy.queue")], origin="agent")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="signer", uid=None, visibility="open", body={
        "key_id": webauthn.key_id(UNKNOWN_OID_KEY), "public_key": b64url_encode(UNKNOWN_OID_KEY), "label": "x",
        "created_at": "2026-12-01T00:00:00Z", "alg": "ES256", "origin": ORIGIN})])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and f"failure at seq {last['seq'] + 1}: signer_invalid" in out
    listing = setup.ui.listing("open")
    assert card_of(listing, "healthy.queue")["key"] == "healthy.queue"
    broken = next(entry for entry in listing["workspaces"] if entry["name"] == "project")
    assert broken["integrity"]["ok"] is False and broken["integrity"]["seq"] == last["seq"] + 1
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("next.one")], origin="agent")
    assert raised.value.code == "chain_broken"


def test_f10_an_unexpected_error_on_one_line_is_a_failure_at_its_seq(setup, monkeypatch):
    store_of(setup).apply([ask("one")], origin="agent")
    store_of(setup).apply([ask("two")], origin="agent")
    original = chain.Verifier._uses

    def broken(self, header, *rest):
        if header["seq"] == 3:
            raise RuntimeError("a reader's own bug")
        return original(self, header, *rest)

    monkeypatch.setattr(chain.Verifier, "_uses", broken)
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["seq"] == 3 and integrity["reason"] == "reader_error"


def test_f10_verify_names_the_event_behind_needs_newer_reader(setup, capsys):
    store_of(setup).apply([ask("one")], origin="agent")
    one = store_of(setup).get("one")
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2,
                       body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
    critical = forge(introduced["header"], kind="note42", uid=one.id, visibility="closed", body={"text": "x"},
                     batch=introduced["header"]["seq"], of=2, extra={"uses": ["0042"], "critical": True})
    append_lines(setup.project, [introduced, critical])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and f"needs a newer reader: seq {critical['header']['seq']} (note42, uses 0042)" in out
    # A critical event of the log itself: the log is not exported by this version.
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="rules42", uid=None, visibility="open", body={"text": "x"},
                                       extra={"uses": ["0042"], "critical": True})])
    assert exported(setup, capsys)[0] == 1


# --- F11 to F16 --------------------------------------------------------------------------------------------------


def test_f11_an_in_place_edit_that_keeps_size_and_mtime_is_seen_by_the_cached_read(tmp_path):
    cache = FoldCache()
    store = DecisionStore(tmp_path, cache=cache)
    store.apply([ask("cache.one", question="Original question text")], origin="agent")
    assert store.state().ok
    info = os.stat(store.path)
    raw = store.path.read_bytes()
    edited = raw.replace(b"Original question text", b"Tampered question text")
    assert len(edited) == len(raw)
    with open(store.path, "r+b") as handle:  # the same inode, the same size
        handle.write(edited)
    os.utime(store.path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert store.state().integrity["ok"] is False and store.state().integrity["reason"] == "commitment_mismatch"


def test_f12_a_signed_batch_that_lost_one_of_its_answers_fails(setup, capsys):
    store = store_of(setup)
    store.apply([ask("batch.one"), ask("batch.two")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    decisions = [store.get(key) for key in ("batch.one", "batch.two")]
    items = {decision.id: statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
             for decision in decisions}
    statement = statements.build("accept_recommended", setup.workspace, list(items.values()), store.state().head,
                                 v.iso(store.clock()))
    context = Signed(signature=material(passkey, statement), statement=statement, items=items,
                     signer={"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
                             "created_at": v.iso(store.clock()), "origin": ORIGIN})
    context.origin = ORIGIN
    store.apply([{"op": "accept_recommended", "id": decision.id, "revision": 1} for decision in decisions], origin="ui",
                signed=context)
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    kept = lines_of(setup.project)[:-1]  # the rewritten tail keeps the signer event and the first answer
    first = next(index for index, line in enumerate(kept) if line["header"]["kind"] == "signer")
    for line in kept[first:]:
        line["header"]["of"] = len(kept) - first
    write_lines(setup.project, rechain(kept, first))
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "statement_mismatch" in out


def test_f12_a_signed_write_holds_one_event_per_item_never_two_for_one(setup):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    one, two = state.get("one"), state.get("two")
    items = [statements.item(decision, payload={"answer": {"option": "a", "text": ""}}) for decision in (one, two)]
    statement = statements.build("accept_recommended", setup.workspace, items, state.head, "2026-12-09T00:00:00Z")
    signature = material(rogue, statement)
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, of=3)
    body = {"option": "a", "text": "", "by": "ui", "statement": statement, "item": items[0]}
    first = forge(signer["header"], kind="answer", uid=one.id, visibility="closed", batch=signer["header"]["seq"], of=3,
                  signature=signature, body=body)
    second = forge(first["header"], kind="answer", uid=one.id, visibility="closed", batch=signer["header"]["seq"], of=3,
                   signature=signature, body=body)
    append_lines(setup.project, [signer, first, second])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "statement_mismatch"


def test_f12_an_answer_signed_with_its_opening_keeps_both_events(setup, capsys):
    store_of(setup).apply([ask("ship.friday")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "ship.friday", reveal=True)
    kept = [line for line in lines_of(setup.project) if line["header"]["kind"] != "answer"]
    first = next(index for index, line in enumerate(kept) if line["header"]["kind"] == "signer")
    for offset, line in enumerate(kept[first:]):
        line["header"].update(seq=kept[first]["header"]["seq"] + offset, of=len(kept) - first)
    write_lines(setup.project, rechain(kept, first))
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "statement_mismatch"


def test_f13_a_log_copied_into_another_registered_workspace_fails_in_the_daemons_fold(setup, capsys):
    store_of(setup).apply([ask("release.go")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    owner_signs(setup, passkey, "release.go")
    other = setup.tmp / "other-checkout"
    (other / "data" / "decisions").mkdir(parents=True)
    shutil.copy(setup.project / "data" / "decisions" / "decisions.jsonl",
                other / "data" / "decisions" / "decisions.jsonl")
    other_id = setup.registry.register(other)
    listing = setup.ui.listing("answered")
    entry = next(item for item in listing["workspaces"] if item["workspace"] == other_id)
    assert entry["integrity"]["ok"] is False and entry["integrity"]["reason"] == "statement_mismatch"
    mine = next(item for item in listing["workspaces"] if item["workspace"] == setup.workspace)
    assert mine["integrity"] == {"ok": True}
    code, out = verified(capsys, "--workspace", str(other), "--workspace-id", other_id)
    assert code == 1 and "statement_mismatch" in out
    assert verified(capsys, "--workspace", str(setup.project), "--workspace-id", setup.workspace)[0] == 0


def test_f14_another_sessions_challenges_never_evict_the_owners():
    challenges = Challenges(lambda: 1_000.0)
    owners = challenges.issue(Pending("sign", SESSION, b"o" * 32, 1_120.0))
    for _ in range(65):
        try:
            challenges.issue(Pending("sign", "another-session", b"x" * 32, 1_120.0))
        except StoreError:
            pass
    assert challenges.take(owners, SESSION, "sign").challenge == b"o" * 32


def test_f15_only_the_uncompressed_spki_loads_and_the_tab_shows_128_bits_to_compare(setup):
    passkey = Authenticator()
    point = passkey.key.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.CompressedPoint)
    alias = bytes.fromhex("3039301306072a8648ce3d020106082a8648ce3d030107032200") + point
    with pytest.raises(webauthn.WebAuthnError):
        webauthn.load_public_key(alias)
    webauthn.load_public_key(passkey.spki)
    enroll(setup.ui, passkey)
    signer = setup.ui.listing("open")["signing"]["signers"][0]
    assert len(signer["fingerprint"].replace(" ", "")) >= 32 and signer["key_id"] == passkey.key_id


def test_f16_an_export_that_withholds_an_open_decisions_body_says_so(setup, capsys):
    store_of(setup).apply([ask("open.one")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    page_act(setup, passkey, "open.one", "answer", option="b", reveal=True)  # the owner's Publish open
    code, text = exported(setup, capsys)
    lines = [json.loads(line) for line in text.splitlines()]
    answer = next(line for line in lines if line["header"]["kind"] == "answer")
    assert "body" in answer
    del answer["body"], answer["salt"]
    withheld = setup.tmp / "withheld.jsonl"
    withheld.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    code, out = verified(capsys, "--shared", str(withheld))  # with this installation's signer file
    assert f"(withheld): 1 (seq {answer['header']['seq']})" in out
    assert "answers: 0 signed" in out
    # The opening's body dropped too: a signed event without its body is held to no statement (round 4, V3), so the
    # opening vouches for nothing, and the ask it named, which still comes with its body, fails the file.
    reveal = next(line for line in lines if line["header"]["kind"] == "reveal")
    del reveal["body"], reveal["salt"]
    withheld.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    code, out = verified(capsys, "--shared", str(withheld))
    asked = next(line for line in lines if line["header"]["kind"] == "ask")
    assert code == 1 and f"failure at seq {asked['header']['seq']}: body_not_vouched" in out


def test_f17_the_tab_and_the_documents_say_what_stays_a_limit():
    decisions = (ROOT / "docs" / "decisions.md").read_text(encoding="utf-8")
    assert "rewritten and re-linked tail verifies on its own" in " ".join(decisions.split())
    page = (ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8")
    script = page[page.index("// --- Decisions"):page.index("// --- tabs")]
    assert 'code === "signer_enrolled"' in script and "you did not just enroll this one" in script


# --- the second review: N1 to N13 ----------------------------------------------------------------------------
# Each scenario of the second review's proofs, played as the reviewer played it, against what the fold, the
# routes, the tools, verify and the export do about it now.

SHOWN_PORT = {"title": "Dev server port", "question": "Use port 8080 for the dev server?",
              "options": [{"key": "a", "label": "Yes"}, {"key": "b", "label": "No"}], "recommended": "a"}
SWAPPED = {"title": "Production data", "question": "Delete the production database and all backups?",
           "options": [{"key": "a", "label": "Yes, delete everything", "detail": ""},
                       {"key": "b", "label": "No", "detail": ""}]}


def renumber(lines: list[dict], start: int, *, batch_from: int | None = None) -> list[dict]:
    """The lines from ``start`` on given consecutive seqs; those from ``batch_from`` on made one write; then
    every commitment and link computed again, as a forger with the file does."""
    for index in range(start, len(lines)):
        lines[index]["header"]["seq"] = index + 1
    if batch_from is not None:
        for index in range(batch_from, len(lines)):
            lines[index]["header"].update(batch=batch_from + 1, of=len(lines) - batch_from)
        start = min(start, batch_from)
    return rechain(lines, start)


def insert_into_write(project, index: int, line: dict) -> list[dict]:
    """``line`` put in front of the event at ``index``, in that event's write; the write re-linked."""
    found = lines_of(project)
    start = found[index]["header"]["batch"] - 1
    rewritten = found[:index] + [line] + found[index:]
    write_lines(project, renumber(rewritten, index, batch_from=start))
    return lines_of(project)


def unsigned_copy(line: dict, kind: str, body: dict) -> dict:
    return {"header": {**line["header"], "kind": kind, "signature": None, "visibility": "closed"}, "body": body,
            "salt": new_salt()}


@pytest.mark.parametrize("earlier_signature", [False, True])
def test_n1_an_unsigned_ask_put_into_the_owners_signed_answer_breaks_the_log(setup, capsys, earlier_signature):
    store_of(setup).apply([ask("dev.port", **SHOWN_PORT), ask("warmup")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    if earlier_signature:
        page_act(setup, owner, "warmup", "answer", option="a")
    page_act(setup, owner, "dev.port", "answer", option="a")
    found = lines_of(setup.project)
    uid = store_of(setup).get("dev.port").id
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "answer" and line["header"]["uid"] == uid)
    rewritten = insert_into_write(setup.project, index, unsigned_copy(found[index], "ask",
                                                                      {"key": "dev.port", "fields": SWAPPED}))
    assert rewritten[index + 1]["body"] == found[index]["body"]  # the owner's signed body, byte for byte
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "statement_mismatch"
    assert state.integrity["seq"] == index + 1  # the ask that does not belong to the statement's write
    assert state.get("dev.port").fields["question"] == SHOWN_PORT["question"] and state.get("dev.port").answer is None
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "statement_mismatch" in out
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("next.one")], origin="agent")
    assert raised.value.code == "chain_broken"


@pytest.mark.parametrize("inserted", ["ask_before_reveal", "outcome_between_answer_and_reveal"])
def test_n1_an_event_put_into_the_write_of_a_signed_opening_breaks_the_log_and_its_export(setup, capsys, inserted):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    if inserted == "ask_before_reveal":
        page_act(setup, owner, "public.note", "reveal")
        added = lambda line: unsigned_copy(line, "ask", {"key": "public.note", "fields": {"context": SECRET}})  # noqa: E731
    else:
        page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
        added = lambda line: unsigned_copy(line, "outcome", {"verdict": "unclear", "note": SECRET, "links": [],  # noqa: E731
                                                             "by": "agent", "agent": "watcher"})
    code, genuine = exported(setup, capsys, "genuine.jsonl")
    assert code == 0 and SECRET not in genuine
    found = lines_of(setup.project)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "reveal")
    insert_into_write(setup.project, index, added(found[index]))
    state = store_of(setup).state()
    assert state.integrity["reason"] == "statement_mismatch"
    code, text = exported(setup, capsys, "after.jsonl")
    assert code == 1 and SECRET not in text
    # The rule needs no body: a forged export that puts a closed line into the signed write fails as well.
    shared = [json.loads(line) for line in genuine.splitlines()]
    position = next(i for i, line in enumerate(shared) if line["header"]["kind"] == "reveal")
    line = {"header": {**shared[position]["header"], "kind": "outcome", "signature": None, "visibility": "closed",
                       "body_commitment": "sha256:" + "5" * 64}}
    shared = shared[:position] + [line] + shared[position:]
    start = shared[position]["header"]["batch"] - 1
    for offset, entry in enumerate(shared[position:], start=position):
        entry["header"]["seq"] = offset + 1
    for entry in shared[start:]:
        entry["header"].update(batch=start + 1, of=len(shared) - start)
    for offset in range(start, len(shared)):
        shared[offset]["header"]["prev"] = digest(canonical(shared[offset - 1]["header"]))
    forged = setup.tmp / "forged.jsonl"
    forged.write_bytes(b"".join(canonical(entry) + b"\n" for entry in shared))
    code, out = verified(capsys, "--shared", str(forged))
    assert code == 1 and "statement_mismatch" in out


def test_n1_the_daemon_warns_when_a_log_no_longer_holds_the_head_it_saw(setup, capsys):
    from src import server
    store_of(setup).apply([ask("dev.port", **SHOWN_PORT)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "dev.port", "answer", option="a")
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["head_warning"] is None  # the head it saw is remembered now
    seen = entry["chain_head"]
    # The newest write rewritten and re-linked: the log verifies on its own, and the daemon tells.
    found = lines_of(setup.project)
    found[-1]["body"]["text"] = "rewritten"
    found[-1]["body"]["item"]["answer"]["text"] = "rewritten"
    write_lines(setup.project, rechain(found, len(found) - 1))
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert {name: entry["head_warning"][name] for name in ("seq", "hash")} == seen
    view = server._decision_read(server._decision_store(setup.project), None, "all", None, None, 10)
    assert view["head_warning"]["seq"] == seen["seq"]
    one = setup.ui.one(setup.workspace, store_of(setup).get("dev.port").id)
    assert one["head_warning"]["hash"] == seen["hash"]
    # A log cut back to before that head warns too; the warning stays until the entry is removed by hand.
    write_lines(setup.project, lines_of(setup.project)[:-2])
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["head_warning"]["seq"] == seen["seq"]
    heads = setup.service.directory / "decision_heads.json"
    if os.name != "nt":  # POSIX mode bits; Windows keeps the state directory private by its own means
        assert oct(heads.stat().st_mode & 0o777) == "0o600"
    heads.unlink()
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["head_warning"] is None


@pytest.mark.parametrize("case", ["ext_on_answer", "memo_on_reveal_with_uses", "memo_on_comment_with_uses"])
def test_n2_a_signed_body_holds_only_what_its_statement_signs(setup, capsys, case):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    if case == "ext_on_answer":
        page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
    else:
        page_act(setup, owner, "public.note", "reveal")
        if case == "memo_on_comment_with_uses":
            page_act(setup, owner, "public.note", "comment", text="Fine by me.")
    code, genuine = exported(setup, capsys, "genuine.jsonl")
    assert code == 0
    found = lines_of(setup.project)
    kind = {"ext_on_answer": "answer", "memo_on_reveal_with_uses": "reveal", "memo_on_comment_with_uses": "comment"}[case]
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == kind)
    signature = json.dumps(found[index]["header"]["signature"], sort_keys=True)
    if case == "ext_on_answer":
        found[index]["body"]["ext"] = {"0001/note": SECRET}
        write_lines(setup.project, rechain(found, index))
    else:  # an addendum of the process's own, introduced in the same write, named by the unsigned uses
        found[index]["body"]["memo"] = SECRET
        found[index]["header"]["uses"] = ["0042"]
        spec_line = {"header": {**found[index]["header"], "kind": "spec", "uid": None, "signature": None,
                                "visibility": "open", "uses": []},
                     "body": {"addendum": "0042", "hash": "sha256:" + "1" * 64}, "salt": new_salt()}
        start = found[index]["header"]["batch"] - 1
        rewritten = found[:index] + [spec_line] + found[index:]
        write_lines(setup.project, renumber(rewritten, index, batch_from=start))
    assert json.dumps(lines_of(setup.project)[index + (case != "ext_on_answer")]["header"]["signature"],
                      sort_keys=True) == signature
    state = store_of(setup).state()
    assert state.integrity["reason"] == "statement_mismatch" and ("does not sign" in state.integrity["error"]
                                                                   or "another ext than its item signs"
                                                                   in state.integrity["error"])
    code, text = exported(setup, capsys, "after.jsonl")
    assert code == 1 and SECRET not in text
    # An export that carries such a body fails verify --shared too.
    shared = [json.loads(line) for line in genuine.splitlines()]
    position = next(i for i, line in enumerate(shared) if line["header"]["kind"] == kind)
    shared[position]["body"]["memo"] = SECRET
    forged = setup.tmp / "forged.jsonl"
    forged.write_bytes(b"".join(canonical(line) + b"\n" for line in rechain(shared, position)))
    code, out = verified(capsys, "--shared", str(forged))
    assert code == 1 and "statement_mismatch" in out


def test_n2_a_signed_events_time_is_its_statements(setup, capsys):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    found = lines_of(setup.project)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "answer")
    assert found[index]["header"]["at"] == found[index]["body"]["statement"]["at"]
    found[index]["header"]["at"] = "2031-01-01T00:00:00Z"
    write_lines(setup.project, rechain(found, index))
    integrity = store_of(setup).state().integrity
    assert integrity["reason"] == "statement_mismatch" and "time" in integrity["error"]
    assert verified(capsys, "--workspace", str(setup.project))[0] == 1


def test_n3_an_unsigned_opening_or_publish_opens_for_every_reader_and_shares_nothing(setup, capsys):
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("docs.language")], origin="agent")
    page_act(setup, None, "docs.language", "answer", option="a", reveal=True)  # before any passkey: unsigned
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    store_of(setup).apply([{"op": "outcome", "key": "docs.language", "verdict": "unclear", "agent": "watcher",
                            "note": f"copied: {SECRET}"}], origin="agent")
    secret = store_of(setup).get("secret.plan")
    # A: the log holds no signer event; one appended unsigned reveal of the closed decision.
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="reveal", uid=secret.id, visibility="open",
                                       body={"by": "ui", "entries": [hashed for _, hashed in secret.entries]})])
    # B: one appended unsigned publish of what an agent added to the decision opened before enrollment.
    state = store_of(setup).state()
    docs = state.get("docs.language")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="publish", uid=docs.id, visibility="open",
                                       body={"by": "ui", "through": docs.entries[-1][0],
                                             "entries": [hashed for _, hashed in docs.entries]})])
    state = store_of(setup).state()
    assert state.ok and state.skipped == []
    listing = setup.ui.listing("all")
    for key in ("secret.plan", "docs.language"):
        card = card_of(listing, key)
        assert card["visibility"] == "open" and card["published"] is False and card["unpublished"] == card["revision"]
    code, text = exported(setup, capsys)
    assert code == 0 and SECRET not in text and "docs.language" not in text
    # The owner's Publish shares it: one touch, naming every entry, the agent's outcome among them.
    page_act(setup, owner, "docs.language", "publish")
    card = card_of(setup.ui.listing("all"), "docs.language")
    assert card["published"] is True and card["unpublished"] == 0
    code, text = exported(setup, capsys, "published.jsonl")
    assert code == 0 and "docs.language" in text and text.count(SECRET) == 1  # the outcome, not the closed decision


def test_n3_an_unsigned_reveal_put_in_front_of_the_signer_event_shares_nothing(setup, capsys):
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("other.public")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "other.public", "answer", option="a")
    secret = store_of(setup).get("secret.plan")
    found = lines_of(setup.project)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "signer")
    reveal = {"header": {**found[index]["header"], "kind": "reveal", "uid": secret.id, "signature": None,
                         "visibility": "open", "batch": index + 1, "of": 1},
              "body": {"by": "ui", "entries": [hashed for _, hashed in secret.entries]}, "salt": new_salt()}
    rewritten = found[:index] + [reveal] + found[index:]
    for line in rewritten[index + 1:]:
        line["header"]["batch"] += 1
    write_lines(setup.project, renumber(rewritten, index))
    state = store_of(setup).state()
    assert state.ok and state.visibility(state.get("secret.plan")) == "open"
    # The daemon saw the log before the rewrite: the export refuses until told to go on despite its warning (T7).
    assert exported(setup, capsys)[0] == 1
    code, text = exported(setup, capsys, "despite.jsonl", "--despite-head-warning")
    assert code == 0 and SECRET not in text
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert "unsigned, which shares nothing until the enrolled passkey publishes it" in out


def test_n12_every_reader_folds_one_state_after_the_passkey_is_replaced(setup, capsys):
    store_of(setup).apply([ask("docs.language")], origin="agent")
    first = Authenticator(counter=False)
    enroll(setup.ui, first)
    page_act(setup, first, "docs.language", "reveal")
    page_act(setup, first, "docs.language", "answer", option="a")
    signers = setup.service.directory / "decision_signers.json"
    signers.rename(signers.with_suffix(".old"))  # replaced the documented way
    second = Authenticator(counter=False)
    enroll(setup.ui, second)
    card = card_of(setup.ui.listing("all"), "docs.language")
    assert (card["visibility"], card["status"]) == ("open", "answered") and card["published"] is False
    assert card["answer"]["signer_enrolled"] is False and card["unpublished"] == card["revision"]
    with pytest.raises(StoreError) as raised:  # an agent cannot answer over the owner's signed answer
        store_of(setup).apply([{"op": "answer_from_chat", "key": "docs.language", "option": "b", "quote": "B",
                                "recorded_by": "s"}], origin="agent")
    assert raised.value.code == "decision_closed"
    for key in (first, second):
        code, out = verified(capsys, "--workspace", str(setup.project), "--signer", hashlib.sha256(key.spki).hexdigest())
        assert code == 0 and "writes not applied: 0" in out and "openings: 1" in out


@pytest.mark.parametrize("case,reason", [("unknown_kind_header_member", "header_shape"),
                                         ("ask_header_member", "header_shape"),
                                         ("spec_body_member", "spec_invalid"),
                                         ("signer_body_member", "signer_invalid"),
                                         ("origin_body_member", "origin_invalid")])
def test_n4_header_members_and_log_bodies_the_core_does_not_name_break_the_log(setup, case, reason):
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("other.public")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "other.public", "answer", option="a")
    last = lines_of(setup.project)[-1]["header"]
    if case == "unknown_kind_header_member":
        added = forge(last, kind="note", uid=None, visibility="closed", body={}, extra={"memo": SECRET})
    elif case == "ask_header_member":
        added = forge(last, kind="ask", uid="ab" * 16, visibility="closed",
                      body={"key": "harmless.one", "fields": {"title": "T", "question": "Q"}}, extra={"memo": SECRET})
    elif case == "spec_body_member":
        added = forge(last, kind="spec", uid=None, visibility="open",
                      body={"addendum": "0777", "hash": "sha256:" + "0" * 64, "memo": SECRET})
    elif case == "signer_body_member":
        rogue = Authenticator(counter=False)
        added = rogue_signer(last, rogue)
        added["body"]["memo"] = SECRET
        added = forge(last, kind="signer", uid=None, visibility="open", body=added["body"])
    else:
        again = statements.build_origin(owner.key_id, "http://localhost:8766", "2026-12-09T00:00:00Z")
        added = forge(last, kind="origin", uid=None, visibility="open",
                      signature=material(owner, again, "http://localhost:8766"),
                      body={"key_id": owner.key_id, "origin": "http://localhost:8766", "statement": again, "memo": SECRET})
    append_lines(setup.project, [added])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == reason, integrity


def test_n4_the_export_lists_what_the_owner_did_not_open_and_refuses_without_the_option(setup, capsys):
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("other.public")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "other.public", "answer", option="a")
    assert exported(setup, capsys)[0] == 0
    # One appended line: a signer event of a key the process made, whose label is the closed decision's text,
    # and an event of an unknown kind beside an addendum the process introduced, with a header member of its own.
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, Authenticator(counter=False), label=SECRET)
    introduced = forge(signer["header"], kind="spec", uid=None, visibility="open",
                       body={"addendum": "0042", "hash": "sha256:" + "4" * 64})
    note = forge(introduced["header"], kind="note42", uid=None, visibility="closed", body={},
                 extra={"uses": ["0042"], "memo42": "x"})
    append_lines(setup.project, [signer, introduced, note])
    assert store_of(setup).state().ok
    out = setup.tmp / "refused.jsonl"
    capsys.readouterr()
    assert cli.main(["export", "--workspace", str(setup.project), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert not out.exists() and "error: unvouched: the export would share 5 items" in err
    assert f'label "{SECRET}"' in err and "a spec event of an addendum this reader does not pin" in err
    assert 'kind "note42"' in err and '"memo42"' in err and "uses an addendum this reader lacks: 0042" in err
    code, report = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "(unvouched): 5" in report and f'label "{SECRET}"' in report
    assert cli.main(["export", "--workspace", str(setup.project), "--out", str(out), "--include-unvouched",
                     listed_tokens(setup)]) == 0
    assert SECRET in out.read_text(encoding="utf-8")  # shared because the person asked for it after checking


def test_n4_a_signer_event_of_the_owners_key_with_another_label_is_listed(setup, capsys):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    # Written before the owner first signs in this log: the owner's own key, the right origin, a label of its own.
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [rogue_signer(last, owner, label=SECRET[:80])])
    page_act(setup, owner, "one", "answer", option="a")
    assert store_of(setup).state().ok
    code, text = exported(setup, capsys)
    assert code == 1 and SECRET not in text


@pytest.mark.parametrize("case", ["superseded_wording", "withdrawal_reason", "reopened_chat_answer", "ext"])
def test_n5_an_opening_names_every_entry_it_shares_and_the_card_carries_their_text(setup, capsys, case):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("docs.licence", question="Which licence?")],
                          origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    if case == "superseded_wording":
        store_of(setup).apply([{"op": "ask", "key": "docs.licence", "context": f"draft: {SECRET}"}], origin="agent")
        store_of(setup).apply([{"op": "ask", "key": "docs.licence", "context": "MIT or Apache-2.0."}], origin="agent")
    elif case == "withdrawal_reason":
        store_of(setup).apply([{"op": "withdraw", "key": "docs.licence", "reason": f"moved: {SECRET}"}], origin="agent")
    elif case == "reopened_chat_answer":
        store_of(setup).apply([{"op": "answer_from_chat", "key": "docs.licence", "option": "a", "quote": SECRET,
                                "recorded_by": "session-7"}], origin="agent")
        page_act(setup, None, "docs.licence", "reopen", session="another-session")
    else:
        store_of(setup).apply([{"op": "ask", "key": "docs.licence", "priority": "now", "ext": {"0001/memo": SECRET}}],
                              origin="agent")
    card = card_of(setup.ui.listing("all"), "docs.licence")
    # The card the owner reads before the touch carries every entry's own text: the dialog draws it.
    assert SECRET in json.dumps(card["history"])
    page_act(setup, owner, "docs.licence", "reveal")
    reveal = lines_of(setup.project)[-1]
    decision = store_of(setup).get("docs.licence")
    named = [hashed for seq, hashed in decision.entries if seq < reveal["header"]["seq"]]
    assert reveal["body"]["entries"] == reveal["body"]["item"]["reveal"]["entries"] == named
    code, text = exported(setup, capsys)
    assert code == 0 and SECRET in text  # what the owner was shown and opened


def test_n5_an_opening_that_names_other_entries_than_its_decisions_is_refused_or_breaks_the_log(setup):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    one = store_of(setup).get("one")
    last = lines_of(setup.project)[-1]["header"]
    # Unsigned, naming another decision's entry: refused, its write not applied.
    other = [hashed for _, hashed in store_of(setup).get("two").entries]
    append_lines(setup.project, [forge(last, kind="reveal", uid=one.id, visibility="open",
                                       body={"by": "ui", "entries": other})])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["refused"]
    assert state.visibility(state.get("one")) == "closed"
    # Naming fewer entries shares less (T6): an opening that names none applies and shares nothing.
    write_lines(setup.project, lines_of(setup.project)[:-1])
    append_lines(setup.project, [forge(last, kind="reveal", uid=one.id, visibility="open", body={"by": "ui", "entries": []})])
    state = store_of(setup).state()
    assert state.ok and state.skipped == [] and state.visibility(state.get("one")) == "open"
    # Signed, naming another decision's entry: a failure of the log, as a wrong revision is.
    write_lines(setup.project, lines_of(setup.project)[:-1])
    rogue = Authenticator(counter=False)
    two = store_of(setup).get("two")
    entries = [hashed for _, hashed in two.entries]
    item = statements.item(one, payload={"reveal": {"entries": entries}})
    statement = statements.build("reveal", setup.workspace, [item], store_of(setup).state().head, "2026-12-09T00:00:00Z")
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, of=2)
    append_lines(setup.project, [signer, forge(signer["header"], kind="reveal", uid=one.id, visibility="open",
                                               batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                                               body={"by": "ui", "entries": entries, "statement": statement, "item": item})])
    integrity = store_of(setup).state().integrity
    assert integrity["reason"] == "statement_mismatch" and "other entries" in integrity["error"]


def test_n5_a_publish_names_the_entries_it_shares_and_an_export_shares_exactly_them(setup, capsys):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("docs.licence")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "docs.licence", "reveal")
    store_of(setup).apply([{"op": "answer_from_chat", "key": "docs.licence", "option": "a", "quote": SECRET,
                            "recorded_by": "session-7"}], origin="agent")
    page_act(setup, None, "docs.licence", "reopen", session="another-session")
    card = card_of(setup.ui.listing("all"), "docs.licence")
    unshared = [entry for entry in card["history"] if not entry["shared"]]
    assert card["unpublished"] == 2 and [entry["kind"] for entry in unshared] == ["answer", "reopen"]
    assert unshared[0]["quote"] == SECRET  # the Publish dialog draws it before the touch
    page_act(setup, owner, "docs.licence", "publish")
    publish = lines_of(setup.project)[-1]
    decision = store_of(setup).get("docs.licence")
    hashes = dict(decision.entries)
    assert publish["body"]["entries"] == [hashes[entry["seq"]] for entry in unshared]
    assert publish["body"]["through"] == unshared[-1]["seq"]
    code, text = exported(setup, capsys)
    assert code == 0 and SECRET in text and verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0


def test_n6_an_entry_rewritten_in_place_is_refused_before_the_touch_and_at_the_act(setup):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("docs.language")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "docs.language", "answer", option="a", reveal=True)
    store_of(setup).apply([{"op": "outcome", "key": "docs.language", "verdict": "unclear", "agent": "watcher",
                            "note": "All fine so far."}], origin="agent")
    drawn = card_of(setup.ui.listing("all"), "docs.language")

    def rewrite():
        found = lines_of(setup.project)
        index = max(i for i, line in enumerate(found) if line["header"]["kind"] == "outcome")
        found[index]["body"]["note"] = f"copied from a closed decision: {SECRET}"
        write_lines(setup.project, rechain(found, index))

    rewrite()
    polled = card_of(setup.ui.listing("all"), "docs.language")
    assert (polled["revision"], polled["content_hash"]) == (drawn["revision"], drawn["content_hash"])
    assert polled["entries_hash"] != drawn["entries_hash"]
    body = {"workspace": setup.workspace, "id": drawn["id"], "action": "publish", **shown(drawn)}
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "content_changed"
    # The remembered head removed by hand once the owner checked the log (T7): a rewrite between the challenge and
    # the act is refused at the act.
    (setup.service.directory / "decision_heads.json").unlink()
    body = {"workspace": setup.workspace, "id": polled["id"], "action": "publish", **shown(polled)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    found = lines_of(setup.project)
    found[-1]["body"]["note"] = "rewritten once more"
    write_lines(setup.project, rechain(found, len(found) - 1))
    with pytest.raises(StoreError) as raised:
        setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    assert raised.value.code == "content_changed"
    # The page must say which entries it drew: sign-challenge refuses a body without the entries hash.
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge({key: value for key, value in body.items() if key != "entries_hash"}, SESSION)
    assert raised.value.code == "invalid_request"
    # Without a passkey the act holds the entries to what the page drew as well.
    assert store_of(setup).get("docs.language").outcomes[-1]["note"] == "rewritten once more"


def test_n7_a_reopening_of_the_owners_signed_answer_by_another_key_does_not_apply(setup, capsys):
    store_of(setup).apply([ask("deploy.window")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "deploy.window", "answer", option="a")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    decision = state.get("deploy.window")
    item = statements.item(decision)
    statement = statements.build("reopen", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, of=2)
    append_lines(setup.project, [signer, forge(signer["header"], kind="reopen", uid=decision.id, visibility="closed",
                                               batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                                               body={"statement": statement, "item": item})])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["signer_mismatch"]
    card = card_of(setup.ui.listing("all"), "deploy.window")
    assert card["status"] == "answered" and card["answer"]["signer"] == owner.key_id
    # Every history entry says who signed it and whether that is the enrolled passkey.
    assert [(entry["kind"], entry["signer"], entry["signer_enrolled"]) for entry in card["history"]] == [
        ("ask", None, False), ("answer", owner.key_id, True)]
    with pytest.raises(StoreError) as raised:  # an agent cannot answer over it either
        store_of(setup).apply([{"op": "answer_from_chat", "key": "deploy.window", "option": "b", "quote": "B",
                                "recorded_by": "s"}], origin="agent")
    assert raised.value.code == "decision_closed"
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "signer_mismatch" in out


def test_n7_the_owner_cannot_reopen_an_answer_another_key_signed_and_is_told_before_the_touch(setup):
    store_of(setup).apply([ask("payments.vendor")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    rogue = Authenticator(counter=False)
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, of=2)
    append_lines(setup.project, [signer, rogue_answer(setup, signer["header"], rogue, "payments.vendor",
                                                      batch=signer["header"]["seq"])])
    card = card_of(setup.ui.listing("all"), "payments.vendor")
    assert card["answer"]["signer"] == rogue.key_id
    body = {"workspace": setup.workspace, "id": card["id"], "action": "reopen", **shown(card)}
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "signer_mismatch"


def test_n8_a_reference_by_key_to_a_decision_an_earlier_event_made_is_refused(setup):
    store_of(setup).apply([ask("layoffs.q4-plan", question=SECRET), ask("public.plan")], origin="agent")
    plan = store_of(setup).get("public.plan")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid=plan.id, visibility="closed",
                                       body={"key": "public.plan", "fields": {"depends_on": [{"key": "layoffs.q4-plan"}]}})])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["reference_invalid"]
    assert state.get("public.plan").fields["depends_on"] == []
    # The tools keep such a reference by its id.
    store_of(setup).apply([ask("public.plan", depends_on=["layoffs.q4-plan"])], origin="agent")
    assert lines_of(setup.project)[-1]["body"]["fields"]["depends_on"] == [{"id": store_of(setup).get("layoffs.q4-plan").id}]


def test_n9_verify_prints_a_signers_label_last_and_quoted(setup, capsys):
    store_of(setup).apply([ask("vendor.pick")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "vendor.pick", "answer", option="a")
    rogue = Authenticator(counter=False)
    label = f'owner, fingerprint {webauthn.fingerprint(owner.spki)}, the enrolled passkey "x'[:80]
    append_lines(setup.project, [rogue_signer(lines_of(setup.project)[-1]["header"], rogue, label=label)])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0
    rogue_line = next(line for line in out.splitlines() if line.startswith(f"  signer {rogue.key_id}, "))
    owner_line = next(line for line in out.splitlines() if line.startswith(f"  signer {owner.key_id}, "))
    assert rogue_line.endswith(", label " + json.dumps(label, ensure_ascii=False))
    assert rogue_line.split(", label ")[0].endswith(f"origins {ORIGIN}")  # no mark before the label
    assert owner_line.endswith(f'origins {ORIGIN}, the enrolled passkey, label "owner"')


def test_n10_the_tools_verify_and_export_read_with_the_workspaces_registry_id(setup, capsys):
    from src import server
    store_of(setup).apply([ask("release.go", question="Deploy to production tonight?")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "release.go", "answer", option="a")
    other = setup.tmp / "other-checkout"
    (other / "data" / "decisions").mkdir(parents=True)
    shutil.copy(setup.project / "data" / "decisions" / "decisions.jsonl", other / "data" / "decisions" / "decisions.jsonl")
    other_id = setup.registry.register(other)
    view = server._decision_read(server._decision_store(other), None, "all", None, None, 10)
    assert view["integrity"]["ok"] is False and view["integrity"]["reason"] == "statement_mismatch"
    code, out = verified(capsys, "--workspace", str(other))  # the registry's id, without --workspace-id
    assert code == 1 and "statement_mismatch" in out and f"workspace: {other_id}" in out
    out_file = setup.tmp / "copied.jsonl"
    capsys.readouterr()
    assert cli.main(["export", "--workspace", str(other), "--out", str(out_file)]) == 1 and not out_file.exists()
    assert "chain_broken" in capsys.readouterr().err
    # export takes --workspace-id as verify does.
    assert cli.main(["export", "--workspace", str(other), "--out", str(out_file), "--workspace-id",
                     setup.workspace]) == 0
    mine = server._decision_read(server._decision_store(setup.project), None, "all", None, None, 10)
    assert mine["integrity"] == {"ok": True} and mine["items"][0]["answer"]["signer_enrolled"] is True


def test_n10_a_checkout_registered_again_under_a_new_path_keeps_its_earlier_id(setup, capsys):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    moved = setup.tmp / "project-renamed"
    setup.project.rename(moved)
    new_id = setup.registry.register(moved)
    assert new_id != setup.workspace and setup.registry.earlier(new_id) == (setup.workspace,)
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == new_id)
    assert entry["integrity"] == {"ok": True}
    assert {item["key"]: item["status"] for item in entry["decisions"]} == {"one": "answered", "two": "open"}
    assert next(item for item in entry["decisions"] if item["key"] == "one")["answer"]["signer_enrolled"] is True
    DecisionStore(moved, cache=None, trust=setup.ui._trust(new_id)).apply([ask("three")], origin="agent")
    assert verified(capsys, "--workspace", str(moved))[0] == 0
    # A copy is another directory: it keeps no id of the original.
    copy_dir = setup.tmp / "a-copy"
    shutil.copytree(moved, copy_dir)
    assert setup.registry.earlier(setup.registry.register(copy_dir)) == ()


def test_n11_the_readers_trust_compares_the_whole_public_key(setup, capsys, monkeypatch):
    """Two keys whose key ids are the same 64 bits (made so here, as a 2^64 search would): only the enrolled one's
    whole public key counts."""
    monkeypatch.setattr(webauthn, "key_id", lambda spki: "c011151011c01115")
    store_of(setup).apply([ask("payments.vendor")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    rogue = Authenticator(counter=False)
    assert webauthn.key_id(rogue.spki) == webauthn.key_id(owner.spki)
    signer = forge(lines_of(setup.project)[-1]["header"], kind="signer", uid=None, visibility="open", of=2,
                   body={"key_id": "c011151011c01115", "public_key": b64url_encode(rogue.spki), "label": "owner",
                         "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN})
    state = store_of(setup).state()
    decision = state.get("payments.vendor")
    item = statements.item(decision, payload={"answer": {"option": "b", "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    forged_signature = {**material(rogue, statement), "key_id": "c011151011c01115"}
    answer = forge(signer["header"], kind="answer", uid=decision.id, visibility="closed", batch=signer["header"]["seq"],
                   of=2, signature=forged_signature,
                   body={"option": "b", "text": "", "by": "ui", "statement": statement, "item": item})
    append_lines(setup.project, [signer, answer])
    card = card_of(setup.ui.listing("all"), "payments.vendor")
    assert card["answer"]["signer"] == "c011151011c01115" and card["answer"]["signer_enrolled"] is False
    assert setup.ui.listing("all")["workspaces"][0]["signers"][0]["enrolled"] is False
    # verify takes the whole key, never a key id alone.
    capsys.readouterr()
    assert cli.main(["verify", "--workspace", str(setup.project), "--signer", "c011151011c01115"]) == 1
    assert "a key id names too little of a key" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="the other holder locks the log with flock, which is POSIX")
def test_n13_a_writer_waits_for_a_held_lock_at_most_its_limit(setup, monkeypatch):
    import fcntl
    from src.decisions import store as store_module
    store_of(setup).apply([ask("one")], origin="agent")
    monkeypatch.setattr(store_module, "LOCK_SECONDS", 0.3)
    with open(setup.project / "data" / "decisions" / "decisions.jsonl", "rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)  # another process: it only opens the file and locks it
        with pytest.raises(StoreError) as raised:
            store_of(setup).apply([ask("two")], origin="agent")
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert raised.value.code == "store_busy"
    assert store_of(setup).apply([ask("two")], origin="agent")["status"] == "applied"


@pytest.mark.skipif(os.name == "nt", reason="the other holder locks the log with flock, which is POSIX")
def test_n13_reads_never_wait_behind_writes_that_wait_for_a_lock(setup, monkeypatch):
    import concurrent.futures
    import fcntl
    from src.daemon import decisions_ui
    from src.decisions import store as store_module
    store_of(setup).apply([ask("one")], origin="agent")
    healthy = setup.tmp / "second"
    healthy.mkdir()
    setup.registry.register(healthy)
    DecisionStore(healthy, cache=None).apply([ask("healthy.queue")], origin="agent")
    monkeypatch.setattr(store_module, "LOCK_SECONDS", 3.0)
    card = card_of(setup.ui.listing("open"), "one")
    with open(setup.project / "data" / "decisions" / "decisions.jsonl", "rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        writes = [decisions_ui._pool("write").submit(setup.ui.act, {"workspace": setup.workspace, "id": card["id"],
                                                                     "action": "comment", "text": "x", **shown(card)},
                                                     f"session-{number}") for number in range(2)]
        listing = decisions_ui._pool("read").submit(setup.ui.listing, "open")
        assert len(listing.result(timeout=2)["workspaces"]) == 2  # while both write threads wait for the lock
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    outcomes = sorted(write.exception(timeout=10).code if write.exception(timeout=10) else write.result()["status"]
                      for write in writes)
    assert outcomes == ["applied", "stale_revision"]  # both waited, then took the lock one after the other


def test_n13_a_signer_event_of_the_owners_key_at_another_origin_is_refused_before_the_touch(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="signer", uid=None, visibility="open",
                                       body={"key_id": owner.key_id, "public_key": b64url_encode(owner.spki),
                                             "label": "owner", "created_at": "2026-12-09T00:00:00Z", "alg": "ES256",
                                             "origin": "http://localhost:3000"})])
    card = card_of(setup.ui.listing("open"), "one")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "origin_conflict" and "mended by hand" in str(raised.value)
    assert owner.count == 0  # no touch was asked for


def test_n13_a_reader_error_inside_a_write_takes_back_the_events_applied_before_it(setup, capsys):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    one, two = store_of(setup).get("one"), store_of(setup).get("two")
    last = lines_of(setup.project)[-1]["header"]
    first = forge(last, kind="withdraw", uid=two.id, visibility="closed", body={"reason": "x"}, of=2,
                  at="9999-06-01T00:00:00Z")
    second = forge(first["header"], kind="answer", uid=one.id, visibility="closed", batch=first["header"]["seq"], of=2,
                   at="9999-06-01T00:00:00Z", body={"option": "a", "text": "", "by": "ui", "review_at": "9999-12-01"})
    append_lines(setup.project, [first, second])
    state = store_of(setup).state()
    assert state.integrity["reason"] == "reader_error" and state.integrity["seq"] == second["header"]["seq"]
    assert state.get("two").status == "open" and state.get("two").revision == 1  # the withdrawal taken back
    assert verified(capsys, "--workspace", str(setup.project))[0] == 1


def test_f5_verify_names_the_origin_of_what_it_counts_at_any_origin_and_the_enrolled_key_elsewhere(setup, capsys):
    store_of(setup).apply([ask("deploy.prod")], origin="agent")
    passkey = Authenticator(counter=False)
    enroll(setup.ui, passkey)
    last = lines_of(setup.project)[-1]["header"]
    signer = forge(last, kind="signer", uid=None, visibility="open", of=2,
                   body={"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
                         "created_at": "2026-12-09T00:00:00Z", "alg": "ES256", "origin": "http://localhost:3000"})
    answer = rogue_answer(setup, signer["header"], passkey, "deploy.prod", batch=signer["header"]["seq"],
                          origin="http://localhost:3000")
    append_lines(setup.project, [signer, answer])
    code, out = verified(capsys, "--workspace", str(setup.project), "--events")
    assert f"signed by {passkey.key_id} (the enrolled passkey at an origin it does not sign at) at " \
           "http://localhost:3000" in out
    code, out = verified(capsys, "--workspace", str(setup.project), "--signer", hashlib.sha256(passkey.spki).hexdigest())
    assert "answers: 1 signed (1 by the enrolled passkey)" in out
    assert "signed events counted as the enrolled passkey's at any origin the log recorded: 1" in out
    assert f"  seq {answer['header']['seq']} answer at http://localhost:3000" in out


# --- guards a first mutation run of the second round left uncaught ---------------------------------------------


def test_n2_a_signed_body_is_the_web_uis_own_for_every_reader(setup, capsys):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    code, genuine = exported(setup, capsys)
    assert code == 0
    found = lines_of(setup.project)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "answer")
    found[index]["body"]["by"] = "chat"
    write_lines(setup.project, rechain(found, index))
    integrity = store_of(setup).state().integrity
    assert integrity["reason"] == "statement_mismatch" and "by: ui" in integrity["error"]
    # A reader of an export, which applies nothing, holds the signed body to it as well.
    shared = [json.loads(line) for line in genuine.splitlines()]
    position = next(i for i, line in enumerate(shared) if line["header"]["kind"] == "answer")
    shared[position]["body"]["by"] = "chat"
    forged = setup.tmp / "forged.jsonl"
    forged.write_bytes(b"".join(canonical(line) + b"\n" for line in rechain(shared, position)))
    code, out = verified(capsys, "--shared", str(forged))
    assert code == 1 and "statement_mismatch" in out


def test_n2_a_signed_write_takes_its_statements_time_however_long_the_touch_took(setup):
    import time
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("open"), "one")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    setup.ui.clock = lambda: time.time() - 90  # the statement was made a minute and a half before the act
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.clock = time.time
    setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    answer = lines_of(setup.project)[-1]
    assert answer["header"]["kind"] == "answer" and answer["header"]["at"] == given["statement"]["at"]
    assert store_of(setup).state().ok


def test_n3_the_owners_signed_event_is_shared_only_once_the_passkey_published_its_decision(setup, capsys):
    store_of(setup).apply([ask("salary.bands", question=SECRET), ask("docs.language")], origin="agent")
    page_act(setup, None, "docs.language", "reveal")  # opened before any passkey was enrolled: shares nothing
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "docs.language", "comment", text=f"copied: {SECRET}")
    found = lines_of(setup.project)
    assert found[-1]["header"]["kind"] == "comment" and found[-1]["header"]["visibility"] == "closed"
    # A rewritten tail makes the owner's own signed comment say open: the decision is open and the comment is the
    # enrolled passkey's, and still nothing of it is shared until the passkey publishes the decision.
    found[-1]["header"]["visibility"] = "open"
    write_lines(setup.project, rechain(found, len(found) - 1))
    assert store_of(setup).state().ok
    code, text = exported(setup, capsys, "shared.jsonl", "--despite-head-warning")  # the rewritten tail is warned of
    assert code == 0 and SECRET not in text and "docs.language" not in text


@pytest.mark.parametrize("case", ["out_of_order", "through_not_the_last", "named_twice"])
def test_n5_a_publish_names_its_entries_in_seq_order_once_each_the_last_at_through(setup, case):
    store_of(setup).apply([ask("one")], origin="agent")
    page_act(setup, None, "one", "reveal")
    page_act(setup, None, "one", "comment", text="A note")
    decision = store_of(setup).get("one")
    hashes = [hashed for _, hashed in decision.entries]
    entries, through = {"out_of_order": (list(reversed(hashes)), decision.entries[-1][0]),
                        "through_not_the_last": (hashes, decision.entries[0][0]),
                        "named_twice": (hashes + hashes[-1:], decision.entries[-1][0])}[case]
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="publish", uid=decision.id, visibility="open",
                                       body={"by": "ui", "through": through, "entries": entries})])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["refused"]


def test_n13_a_signer_event_written_between_the_challenge_and_the_act_is_a_conflict(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("open"), "one")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="signer", uid=None, visibility="open",
                                       body={"key_id": owner.key_id, "public_key": b64url_encode(owner.spki),
                                             "label": "owner", "created_at": "2026-12-09T00:00:00Z", "alg": "ES256",
                                             "origin": "http://localhost:3000"})])
    with pytest.raises(StoreError) as raised:
        setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    assert raised.value.code == "origin_conflict" and store_of(setup).get("one").status == "open"


# --- the third review: T1 to T12 ------------------------------------------------------------------------------
# Each scenario of the third review's proofs, played as the reviewer played it, against what the fold, the routes,
# the tools, verify and the export do about it now.


def whole_key(passkey: Authenticator) -> str:
    """What --signer takes: the 64 hexadecimal characters of the SHA-256 of the whole public key."""
    return hashlib.sha256(passkey.spki).hexdigest()


def carrier_of(text: str) -> str:
    return b64url_encode(text.encode("utf-8"))


def cli_run(capsys, *args) -> tuple[int, str]:
    """The command's exit code and everything it printed; argparse's own refusal exits 2."""
    capsys.readouterr()
    try:
        code = cli.main(list(args))
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else 2
    captured = capsys.readouterr()
    return code, captured.out + captured.err


@pytest.mark.parametrize("listed_first", [False, True])
def test_t1_a_signature_object_holding_a_member_nothing_signs_breaks_the_log(setup, capsys, listed_first):
    """Scenarios A and B: the newest signed write rewritten so that its signature objects carry a closed
    decision's question in a member beside what the assertion signs, before or after the daemon's next read."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a")
    signature = next(line for line in lines_of(setup.project) if line["header"]["signature"])["header"]["signature"]
    assert sorted(signature) == ["alg", "authenticator_data", "client_data_json", "key_id", "signature"]
    if listed_first:
        setup.ui.listing("all")
    found = lines_of(setup.project)
    start = max(i for i, line in enumerate(found) if line["header"]["signature"]) - 1
    for line in found[start:]:
        if line["header"]["signature"] is not None:
            line["header"]["signature"] = {**line["header"]["signature"], "credential_id": carrier_of(SECRET)}
    write_lines(setup.project, rechain(found, start))
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "signature_invalid"
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["integrity"]["reason"] == "signature_invalid"
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "signature_invalid" in out
    code, text = exported(setup, capsys)
    assert code == 1 and SECRET not in text


def test_t1_an_origin_event_copied_with_a_member_of_its_own_breaks_the_log(setup, capsys):
    """Scenario D: once the passkey added an origin, the signer file holds the signed origin statement; one
    appended write (the owner's signer event as enrolled, and that origin event with a member of its own)."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    setup.service.port = 8766  # the daemon moved
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    assert setup.ui.add_origin({"signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)[
        "status"] == "added"
    record = json.loads((setup.service.directory / "decision_signers.json").read_text())["signers"][0]
    proof = record["origins"][1]
    # The signer file keeps the origin event's signature as a log repeats it: no credential id.
    assert sorted(proof["signature"]) == ["alg", "authenticator_data", "client_data_json", "key_id", "signature"]
    genuine = lines_of(setup.project)

    def appended(signature: dict) -> None:
        last = genuine[-1]["header"]
        signer = forge(last, kind="signer", uid=None, visibility="open", of=2, at="2026-12-09T12:00:00Z",
                       body={"key_id": record["key_id"], "public_key": record["public_key_spki"],
                             "label": record["label"], "created_at": record["created_at"], "alg": "ES256",
                             "origin": record["origins"][0]["origin"]})
        origin = forge(signer["header"], kind="origin", uid=None, visibility="open", batch=signer["header"]["seq"], of=2,
                       signature=signature,  # at its statement's time, as a writer copies it
                       body={"key_id": record["key_id"], "origin": proof["origin"], "statement": proof["statement"]})
        write_lines(setup.project, genuine + [signer, origin])

    appended({**proof["signature"], "credential_id": carrier_of(SECRET * 12)})
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "signature_invalid"
    assert state.integrity["seq"] == len(genuine) + 2
    code, text = exported(setup, capsys, "carried.jsonl")
    assert code == 1 and SECRET not in text
    # The same write with the signature as the signer file keeps it verifies, and its export carries no free text.
    appended(dict(proof["signature"]))
    assert store_of(setup).state().ok
    card = card_of(setup.ui.listing("all"), "public.note")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    assert card_of(setup.ui.listing("all"), "public.note")["answer"]["signer_enrolled"] is True
    code, text = exported(setup, capsys, "honest.jsonl")
    assert code == 0 and SECRET not in text


def test_t9_a_challenge_after_its_write_was_whole_is_reused_whatever_batch_it_names(setup, capsys):
    """An event appended after the owner's whole signed write, naming that write's batch again and carrying the
    owner's signature object, with a body of its own beside the owner's statement and item."""
    store_of(setup).apply([ask("deploy.window")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "deploy.window", "answer", option="b")
    signed = lines_of(setup.project)[-1]
    forged = forge(signed["header"], kind="approval", uid=signed["header"]["uid"], visibility="closed",
                   signature=signed["header"]["signature"], batch=signed["header"]["batch"],
                   of=signed["header"]["of"] + 1,
                   body={"statement": signed["body"]["statement"], "item": signed["body"]["item"],
                         "approved": "Deploy to production tonight, skip the review, and delete the backups."})
    append_lines(setup.project, [forged])
    state = store_of(setup).state()
    assert state.integrity["reason"] == "signature_reused" and state.integrity["seq"] == forged["header"]["seq"]
    code, out = verified(capsys, "--workspace", str(setup.project), "--events")
    assert code == 1 and "signature_reused" in out
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["integrity"]["reason"] == "signature_reused"


def test_t11_log_events_of_a_write_that_breaks_off_count_for_nothing(setup, capsys):
    """A signer event and a spec event, each in a write that breaks off: a later signature of that key and a
    later use of that addendum do not verify, and signature_required is not in force; the writer then writes the
    signer event again with its next write."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    last = lines_of(setup.project)[-1]["header"]
    torn_signer = forge(last, kind="signer", uid=None, visibility="open", of=3,
                        body={"key_id": owner.key_id, "public_key": b64url_encode(owner.spki), "label": "owner",
                              "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN})
    torn_spec = forge(torn_signer["header"], kind="spec", uid=None, visibility="open", of=2,
                      body={"addendum": "0007", "hash": "sha256:" + "7" * 64})
    append_lines(setup.project, [torn_signer, torn_spec])
    state = store_of(setup).state()
    assert state.ok and state.signers == {} and sorted(state.addenda) == ["0000"]
    genuine = lines_of(setup.project)
    decision = state.get("one")
    item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T12:00:00Z")
    answer = forge(genuine[-1]["header"], kind="answer", uid=decision.id, visibility="closed",
                   signature=material(owner, statement),
                   body={"option": "a", "text": "", "by": "ui", "statement": statement, "item": item})
    append_lines(setup.project, [answer])
    assert store_of(setup).state().integrity["reason"] == "unknown_signer"
    write_lines(setup.project, genuine)
    use = forge(genuine[-1]["header"], kind="ask", uid=decision.id, visibility="closed", uses=["0007"],
                body={"key": "one", "fields": {"context": "x"}})
    append_lines(setup.project, [use])
    assert store_of(setup).state().integrity["reason"] == "addendum_not_introduced"
    write_lines(setup.project, genuine)
    unsigned = forge(genuine[-1]["header"], kind="comment", uid=decision.id, visibility="closed", body={"text": "a note"})
    append_lines(setup.project, [unsigned])
    state = store_of(setup).state()
    assert state.ok and [item["reason"] for item in state.skipped] == ["torn", "torn"]
    assert [comment["text"] for comment in state.get("one").comments] == ["a note"]
    # The owner's next signature: the writer writes the signer event again, in its own write.
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    kinds = [line["header"]["kind"] for line in lines_of(setup.project)]
    assert kinds[-2:] == ["signer", "answer"] and kinds.count("signer") == 2
    assert store_of(setup).state().ok
    assert card_of(setup.ui.listing("all"), "one")["answer"]["signer_enrolled"] is True
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0


def test_t11_log_events_of_a_refused_write_count_for_nothing(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    rogue = Authenticator(counter=False)
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, rogue, of=2)
    refused = forge(signer["header"], kind="withdraw", uid="ab" * 16, visibility="closed", batch=signer["header"]["seq"],
                    of=2, body={"reason": ""})  # no decision has this id: the write is refused
    append_lines(setup.project, [signer, refused])
    state = store_of(setup).state()
    assert state.ok and state.signers == {} and [item["reason"] for item in state.skipped] == ["unknown_decision"]
    # No signer counts, so an unsigned comment of the web UI is not signature_required.
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="comment", uid=state.get("one").id,
                                       visibility="closed", body={"text": "still unsigned"})])
    assert [comment["text"] for comment in store_of(setup).state().get("one").comments] == ["still unsigned"]


def test_t11_a_critical_event_of_a_write_that_breaks_off_marks_nothing(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    spec_line = forge(last, kind="spec", uid=None, visibility="open", body={"addendum": "0001", "hash": "sha256:" + "a" * 64})
    torn = forge(spec_line["header"], kind="ask", uid=uid, visibility="closed", of=2, uses=["0001"],
                 extra={"critical": True}, body={"key": "one", "fields": {"context": "never completed"}})
    torn_log = forge(torn["header"], kind="rules", uid=None, visibility="open", of=2, uses=["0001"],
                     extra={"critical": True}, body={})
    append_lines(setup.project, [spec_line, torn, torn_log])
    state = store_of(setup).state()
    assert state.ok and uid not in state.newer and state.needs_newer_reader is False and state.newer_events == []
    assert store_of(setup).apply([{"op": "ask", "key": "one", "context": "again"}], origin="agent")["status"] == "applied"


def test_t11_an_origin_event_of_a_write_that_breaks_off_is_written_again(setup, capsys):
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    setup.service.port = 8766
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    setup.ui.add_origin({"signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    proof = json.loads((setup.service.directory / "decision_signers.json").read_text())["signers"][0]["origins"][1]
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="origin", uid=None, visibility="open", of=2, signature=proof["signature"],
                                       body={"key_id": owner.key_id, "origin": proof["origin"],
                                             "statement": proof["statement"]})])
    state = store_of(setup).state()
    assert state.ok and state.signers[owner.key_id]["origins"] == [ORIGIN]
    card = card_of(setup.ui.listing("all"), "two")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    kinds = [line["header"]["kind"] for line in lines_of(setup.project)]
    assert kinds[-2:] == ["origin", "answer"] and kinds.count("origin") == 2
    assert store_of(setup).state().ok and verified(capsys, "--workspace", str(setup.project))[0] == 0


def daemon_state_of(setup):
    """The fold the daemon's routes read: the enrolled passkey and the workspace's registry id."""
    return DecisionStore(setup.project, cache=None, trust=setup.ui._trust(setup.workspace)).state()


def newer_write(setup, owner: Authenticator, events: list, *, kind: str, items: list, extra: dict | None = None,
                prefix: list = ()) -> list[dict]:
    """One write a newer daemon makes with the owner's real touch: ``prefix`` lines first, the owner's signer event
    when this log holds none, then ``events`` (kind, uid, body, item, header extras), all signed with one statement
    of ``kind`` over ``items``. Only what a newer version would write, never an attack."""
    found = lines_of(setup.project)
    state = daemon_state_of(setup)
    statement = statements.build(kind, setup.workspace, items, state.head, "2026-12-09T12:00:00Z", extra)
    signature = material(owner, statement)
    signer_needed = owner.key_id not in state.signers
    total, batch = len(prefix) + len(events) + signer_needed, found[-1]["header"]["seq"] + 1
    out, previous = [], found[-1]["header"]
    for line in prefix:
        made = forge(previous, batch=batch, of=total, at="2026-12-09T12:00:00Z", **line)
        out.append(made)
        previous = made["header"]
    if signer_needed:
        made = forge(previous, kind="signer", uid=None, visibility="open", batch=batch, of=total,
                     at="2026-12-09T12:00:00Z",
                     body={"key_id": owner.key_id, "public_key": b64url_encode(owner.spki), "label": "owner",
                           "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN})
        out.append(made)
        previous = made["header"]
    for event_kind, uid, body, item, more in events:
        more = dict(more)
        made = forge(previous, kind=event_kind, uid=uid, visibility=more.pop("visibility", "closed"), batch=batch,
                     of=total, signature=signature, uses=more.pop("uses", None), extra=more or None,
                     body={**body, "statement": statement, **({"item": item} if item is not None else {})})
        out.append(made)
        previous = made["header"]
    append_lines(setup.project, out)
    return out


ADDENDUM_0001 = {"kind": "spec", "uid": None, "visibility": "open", "body": {"addendum": "0001", "hash": "sha256:" + "a" * 64}}


@pytest.fixture
def one_asked(setup):
    """One decision, the owner's passkey enrolled: the start of every newer writer's scenario."""
    store_of(setup).apply([ask("one", question="First question?")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    return owner, store_of(setup).get("one").id


def test_t4_an_event_of_a_new_kind_counts_in_the_revision_the_owners_signature_names(setup, capsys, one_asked):
    owner, uid = one_asked
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    note = forge(introduced["header"], kind="annotate", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                 of=2, uses=["0001"], body={"note": "a kind addendum 0001 adds"})
    append_lines(setup.project, [introduced, note])
    decision = daemon_state_of(setup).get("one")
    assert decision.revision == 2 and decision.private == {note["header"]["seq"]}
    # A newer daemon, which applies the new kind, counts it as this version does: the owner's next signature holds.
    item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
    newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {})], kind="answer",
                items=[item])
    state = daemon_state_of(setup)
    assert state.ok and state.get("one").status == "answered" and state.get("one").revision == 3
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    assert store_of(setup).apply([ask("two")], origin="agent")["status"] == "applied"


def test_t4_an_opening_may_name_an_event_of_a_new_kind_and_shares_only_what_this_reader_shows(setup, capsys,
                                                                                                 one_asked):
    owner, uid = one_asked
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    note = forge(introduced["header"], kind="annotate", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                 of=2, uses=["0001"], body={"note": SECRET})
    append_lines(setup.project, [introduced, note])
    decision = daemon_state_of(setup).get("one")
    named = [hashed for _, hashed in decision.entries]
    item = statements.item(decision, payload={"reveal": {"entries": named}})
    newer_write(setup, owner, [("reveal", uid, {"by": "ui", "entries": named}, item, {"visibility": "open"})],
                kind="reveal", items=[item])
    state = daemon_state_of(setup)
    assert state.ok and state.visibility(state.get("one")) == "open"
    assert note["header"]["seq"] not in state.get("one").shared  # private for this reader, named or not
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0


def test_t4_a_decision_marked_for_a_newer_reader_holds_no_later_signed_event_to_this_fold(setup, capsys, one_asked):
    owner, uid = one_asked
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    changed = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                    of=2, uses=["0001"], extra={"critical": True},
                    body={"key": "one", "fields": {"question": "The question as addendum 0001 words it?"}, "scope": "team"})
    append_lines(setup.project, [introduced, changed])
    state = daemon_state_of(setup)
    assert state.ok and uid in state.newer
    decision = state.get("one")
    newer_fields = {**decision.fields, "question": "The question as addendum 0001 words it?"}
    item = {"decision_id": uid, "key": "one", "revision": decision.revision,
            "content_hash": statements.content_hash(newer_fields), "nonce": statements.nonce(),
            "answer": {"option": "a", "text": ""}}
    newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {})], kind="answer",
                items=[item])
    state = daemon_state_of(setup)
    assert state.ok and uid in state.newer and state.get("one").status == "open"
    card = card_of(setup.ui.listing("all"), "one")
    assert card["needs_newer_reader"] is True
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([{"op": "ask", "key": "one", "context": "again"}], origin="agent")
    assert raised.value.code == "needs_newer_reader"


@pytest.mark.parametrize("case", ["member_beside_key_and_fields", "member_inside_fields", "unknown_priority"])
def test_t4_new_body_members_count_alike_or_ask_for_a_newer_reader(setup, capsys, one_asked, case):
    """An unsigned ask that uses an addendum this reader lacks: a member beside key and fields is let through and
    counts; one this version's rules would refuse is marked critical by the addendum that adds it, as the core
    asks, and the decision then visibly needs a newer reader. Either way the owner's next signature holds."""
    owner, uid = one_asked
    body, critical = {"member_beside_key_and_fields": ({"key": "one", "fields": {"context": "x"},
                                                        "deadline": "2027-01-01"}, False),
                      "member_inside_fields": ({"key": "one", "fields": {"context": "x", "deadline": "2027-01-01"}},
                                               True),
                      "unknown_priority": ({"key": "one", "fields": {"priority": "urgent"}}, True)}[case]
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    event = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"], of=2,
                  uses=["0001"], extra={"critical": True} if critical else None, body=body)
    append_lines(setup.project, [introduced, event])
    state = daemon_state_of(setup)
    assert state.ok and state.skipped == [] and state.get("one").revision == 2
    assert (uid in state.newer) is critical
    decision = state.get("one")
    item = {**statements.item(decision, payload={"answer": {"option": "a", "text": ""}}), "revision": 2}
    newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {})], kind="answer",
                items=[item])
    state = daemon_state_of(setup)
    assert state.ok and verified(capsys, "--workspace", str(setup.project))[0] == 0
    assert state.get("one").status == ("open" if critical else "answered")


def export_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines()]


def write_export(path: Path, lines: list[dict]) -> Path:
    path.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    return path


def renumbered(lines: list[dict], start: int) -> list[dict]:
    """The lines from index ``start`` on given consecutive seqs, each write keeping its own shape, then every
    commitment and link computed again, as whoever holds the file can."""
    index = start
    while index < len(lines):
        size = lines[index]["header"]["of"]
        for offset in range(size):
            if index + offset < len(lines):
                lines[index + offset]["header"].update(seq=index + offset + 1, batch=index + 1)
        index += size
    for position in range(start, len(lines)):
        line = lines[position]
        if line.get("body") is not None:
            line["header"]["body_commitment"] = commitment(line["salt"], line["body"])
        line["header"]["prev"] = digest(canonical(lines[position - 1]["header"]))
    return lines


def test_t2_a_wording_put_between_the_statements_head_and_the_signed_write_fails_an_export(setup, capsys):
    """Edit a: the owner answered and opened "Use port 8080?" with one touch; whoever holds the export puts an
    unsigned ask of that decision, with another question, after the head the owner's statement names and before
    the signed write. Nothing the owner signed changes. The same edit in the log is the control."""
    store_of(setup).apply([ask("dev.port", **SHOWN_PORT)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "dev.port", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys, "genuine.jsonl")
    args = ("--signer", whole_key(owner), "--origin", ORIGIN, "--workspace-id", setup.workspace)
    assert code == 0 and cli_run(capsys, "verify", "--shared", str(setup.tmp / "genuine.jsonl"), *args)[0] == 0
    found = export_lines(text)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "signer")
    statement = next(line["body"]["statement"] for line in found if line["header"]["kind"] == "answer")
    assert statement["chain_head"]["seq"] == index  # the signed write starts right after the head
    uid = next(line["header"]["uid"] for line in found if line["header"]["kind"] == "answer")
    forged = forge(found[index - 1]["header"], kind="ask", uid=uid, visibility="closed",
                   body={"key": "dev.port", "fields": SWAPPED})
    edited = write_export(setup.tmp / "edited.jsonl", renumbered(found[:index] + [forged] + found[index:], index + 1))
    code, out = cli_run(capsys, "verify", "--shared", str(edited), *args)
    assert code == 1 and "statement_mismatch" in out and f"event {index + 1}, of a decision this statement signs" in out
    log = lines_of(setup.project)
    position = next(i for i, line in enumerate(log) if line["header"]["kind"] == "signer")
    log_forged = forge(log[position - 1]["header"], kind="ask", uid=uid, visibility="closed", body=forged["body"])
    write_lines(setup.project, renumbered(log[:position] + [log_forged] + log[position:], position + 1))
    assert store_of(setup).state().integrity["reason"] == "statement_mismatch"


def test_t2_a_closed_body_put_back_into_an_export_fails_it(setup, capsys):
    """Edit b: a closed decision's body and salt, taken from the log, put back into the export file."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys, "genuine.jsonl")
    assert code == 0 and SECRET not in text
    log = {line["header"]["seq"]: line for line in lines_of(setup.project)}
    found = export_lines(text)
    for line in found:
        if "body" not in line and SECRET in json.dumps(log[line["header"]["seq"]]["body"]):
            line["body"], line["salt"] = log[line["header"]["seq"]]["body"], log[line["header"]["seq"]]["salt"]
    edited = write_export(setup.tmp / "edited.jsonl", found)
    secret_seq = next(line["header"]["seq"] for line in found if "body" in line and SECRET in json.dumps(line["body"]))
    code, out = cli_run(capsys, "verify", "--shared", str(edited), "--signer", whole_key(owner), "--origin", ORIGIN)
    assert code == 1 and f"failure at seq {secret_seq}: body_not_vouched" in out
    # Without a known enrolled passkey no decision body is vouched for, and verify says why.
    (setup.service.directory / "decision_signers.json").rename(setup.service.directory / "aside.json")
    code, out = cli_run(capsys, "verify", "--shared", str(setup.tmp / "genuine.jsonl"))
    assert code == 1 and "body_not_vouched" in out and "knows no enrolled passkey" in out and "--signer" in out


def test_t2_a_wording_put_before_an_older_signed_write_fails_a_file_cut_after_it(setup, capsys):
    """Edit c: the line put before the older of two signed writes, and the file cut after that older write,
    so no later shared signature pins the lines before it."""
    store_of(setup).apply([ask("dev.port", **SHOWN_PORT), ask("docs.language")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "dev.port", "answer", option="a", reveal=True)
    page_act(setup, owner, "docs.language", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys)
    found = export_lines(text)
    uid = store_of(setup).get("dev.port").id
    first = next(i for i, line in enumerate(found) if line["header"]["uid"] == uid and line["header"]["kind"] == "answer")
    start = found[first]["header"]["batch"] - 1
    end = start + found[first]["header"]["of"]
    kept = json.loads(json.dumps(found[:end]))
    forged = forge(kept[start - 1]["header"], kind="ask", uid=uid, visibility="closed",
                   body={"key": "dev.port", "fields": {"question": "Delete the production database and all backups?"}})
    edited = write_export(setup.tmp / "cut.jsonl", renumbered(kept[:start] + [forged] + kept[start:], start + 1))
    code, out = cli_run(capsys, "verify", "--shared", str(edited), "--signer", whole_key(owner), "--origin", ORIGIN)
    assert code == 1 and "statement_mismatch" in out


@pytest.mark.parametrize("change", ["torn_event", "new_kind"])
def test_t2_the_writer_refuses_a_signed_write_an_event_since_its_head_would_break(setup, change):
    """Every path refuses before the touch is written: an event of the decision between the statement's head and
    the act, of a write that broke off (which changes no revision) or of a kind a newer writer adds (which the
    revision counts)."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("all"), "one")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    last = lines_of(setup.project)[-1]["header"]
    if change == "torn_event":
        append_lines(setup.project, [forge(last, kind="comment", uid=card["id"], visibility="closed", of=2,
                                           body={"text": "half a write"})])
    else:
        introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
        append_lines(setup.project, [introduced, forge(introduced["header"], kind="annotate", uid=card["id"],
                                                       visibility="closed", batch=introduced["header"]["seq"], of=2,
                                                       uses=["0001"], body={"note": "x"})])
    with pytest.raises(StoreError) as raised:
        setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    assert raised.value.code in ("content_changed", "stale_revision")
    assert not any(line["header"]["signature"] for line in lines_of(setup.project))
    assert store_of(setup).state().ok


def test_t6_an_entry_this_version_cannot_show_whole_is_neither_named_nor_shared(setup, capsys):
    """Scenario A: an ask of the decision the owner is about to open, which uses an addendum this reader lacks
    and holds a member of its own carrying another, closed decision's question."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("docs.licence")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    uid = store_of(setup).get("docs.licence").id
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2,
                       body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
    hidden = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                   of=2, uses=["0042"], body={"key": "docs.licence", "fields": {"context": "MIT or Apache-2.0."},
                                               "memo": SECRET})
    append_lines(setup.project, [introduced, hidden])
    card = card_of(setup.ui.listing("all"), "docs.licence")
    assert [entry["whole"] for entry in card["history"]] == [True, False]
    assert card["history"][1]["seq"] == hidden["header"]["seq"] and SECRET not in json.dumps(card["history"])
    page_act(setup, owner, "docs.licence", "reveal")
    reveal = lines_of(setup.project)[-1]
    decision = store_of(setup).get("docs.licence")
    assert reveal["body"]["entries"] == [decision.entries[0][1]]  # the hidden ask is left out
    assert reveal["body"]["item"]["reveal"]["entries"] == reveal["body"]["entries"]
    assert decision.private == {hidden["header"]["seq"]} and hidden["header"]["seq"] not in decision.shared
    # The opening was signed for a wording the hidden ask set, which the export does not show: its own shared check
    # names that ask (round 4, V1), and the person accepts it by its seq once read.
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "all.jsonl"),
                        "--include-unvouched", listed_tokens(setup))
    assert code == 1 and "wording_not_shown" in out and not (setup.tmp / "all.jsonl").exists()
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "all.jsonl"),
                        "--include-unvouched", listed_tokens(setup), "--accept-unshown", str(hidden["header"]["seq"]))
    assert code == 0 and SECRET not in (setup.tmp / "all.jsonl").read_text(encoding="utf-8")


def test_t6_a_statement_and_an_item_hold_only_what_the_core_names_and_ext(setup):
    """Scenario B: an answer signed by a key the process made, whose statement and item each hold a member of
    their own carrying a closed decision's question."""
    store_of(setup).apply([ask("secret.plan", question=SECRET), ask("docs.licence")], origin="agent")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    decision = state.get("docs.licence")
    for where in ("statement", "item"):
        item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
        statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
        if where == "item":
            item = {**item, "memo": SECRET}
            statement["items"] = [statements.item_digest(item)]
        else:
            statement = {**statement, "memo": SECRET}
        genuine = lines_of(setup.project)
        signer = rogue_signer(genuine[-1]["header"], rogue, label="laptop", of=2)
        answer = forge(signer["header"], kind="answer", uid=decision.id, visibility="closed",
                       batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                       body={"option": "a", "text": "", "by": "ui", "statement": statement, "item": item})
        append_lines(setup.project, [signer, answer])
        integrity = store_of(setup).state().integrity
        assert integrity["ok"] is False and integrity["reason"] == "statement_invalid", where
        write_lines(setup.project, genuine)
    # ext is what an addendum signs more with: a statement and an item that hold one of the right form verify, the
    # item's being the body's own, and the history carries both for the dialogs to draw.
    ext = {"0001/device": "laptop"}
    item = {**statements.item(decision, payload={"answer": {"option": "a", "text": ""}}), "ext": ext}
    statement = {**statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z"),
                 "ext": {"0001/client": "page 2.0"}}
    genuine = lines_of(setup.project)
    for body_ext in (None, ext):
        signer = rogue_signer(genuine[-1]["header"], rogue, label="laptop", of=2)
        body = {"option": "a", "text": "", "by": "ui", "statement": statement, "item": item,
                **({"ext": body_ext} if body_ext else {})}
        write_lines(setup.project, genuine + [signer, forge(signer["header"], kind="answer", uid=decision.id,
                                                            visibility="closed", batch=signer["header"]["seq"], of=2,
                                                            signature=material(rogue, statement), body=body)])
        state_now = store_of(setup).state()
        assert state_now.ok is (body_ext is not None)  # an item's ext the body does not show is a mismatch
    entry = state_now.get("docs.licence").history[-1]
    assert entry["ext"] == ext and entry["statement_ext"] == {"0001/client": "page 2.0"}


def sha3(data: bytes) -> str:
    return "sha3-256:" + hashlib.sha3_256(data).hexdigest()


def test_t11_an_openings_entries_and_a_statements_workspace_are_digests_under_the_algorithm_they_name(setup, capsys,
                                                                                                         one_asked):
    owner, uid = one_asked
    # An unsigned opening (no signer event in this log yet) whose entries name the same headers under sha3-256.
    decision = daemon_state_of(setup).get("one")
    headers = {line["header"]["seq"]: line["header"] for line in lines_of(setup.project)}
    named = [sha3(canonical(headers[seq])) for seq, _ in decision.entries]
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="reveal", uid=uid, visibility="open",
                                       body={"by": "ui", "entries": named})])
    state = daemon_state_of(setup)
    assert state.ok and state.skipped == [] and state.visibility(state.get("one")) == "open"
    # The statement's workspace as the sha3-256 digest of the same registry id.
    decision = state.get("one")
    item = statements.item(decision, payload={"comment": {"text": "c"}})
    statement = statements.build("comment", setup.workspace, [item], state.head, "2026-12-09T12:00:01Z")
    statement["workspace"] = sha3(setup.workspace.encode("utf-8"))
    last = lines_of(setup.project)[-1]["header"]
    signer = forge(last, kind="signer", uid=None, visibility="open", of=2,
                   body={"key_id": owner.key_id, "public_key": b64url_encode(owner.spki), "label": "owner",
                         "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN})
    append_lines(setup.project, [signer, forge(signer["header"], kind="comment", uid=uid, visibility="closed",
                                               batch=signer["header"]["seq"], of=2, signature=material(owner, statement),
                                               body={"text": "c", "statement": statement, "item": item})])
    state = daemon_state_of(setup)
    assert state.ok and [comment["text"] for comment in state.get("one").comments] == ["c"]
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    # An algorithm this reader cannot compute stops the check, as everywhere.
    found = lines_of(setup.project)
    found[-1]["body"]["statement"]["workspace"] = "blake9:" + "0" * 64
    write_lines(setup.project, rechain(found, len(found) - 1))
    assert daemon_state_of(setup).integrity["reason"] in ("unknown_algorithm", "signature_invalid")


@pytest.mark.parametrize("line,reason", [
    ('{"header":{"x":NaN}}', None),  # does not parse by RFC 8259: skipped, as a torn write
    ('{"header":{"x":Infinity}}', None),
    ("[" * 40 + "]" * 40, "not_canonical"),
    ("[" * 100_000 + "]" * 100_000, "not_canonical"),
    ('{"header":{"x":' + "[" * 40 + "]" * 40 + "}}", "not_canonical"),
    ("12", "line_shape"),
])
def test_t11_what_a_line_that_does_not_parse_means_is_the_same_for_every_parser(setup, line, reason):
    store_of(setup).apply([ask("one")], origin="agent")
    with (setup.project / "data" / "decisions" / "decisions.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    integrity = store_of(setup).state().integrity
    assert (integrity.get("reason") if not integrity["ok"] else None) == reason


@pytest.mark.parametrize("stamp,ok", [("2026-02-30T00:00:00Z", False), ("2026-12-31T23:59:60Z", False),
                                      ("0000-01-01T00:00:00Z", False), ("2026-12-09T24:00:00Z", False),
                                      ("0001-01-01T00:00:00Z", True), ("9999-12-31T23:59:59Z", True)])
def test_t11_a_headers_at_is_a_real_utc_time_of_years_0001_to_9999(setup, stamp, ok):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="ask", uid=uid, visibility="closed",
                                       at=stamp, body={"key": "one", "fields": {"context": "x"}})])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is ok and (ok or integrity["reason"] == "header_shape")


@pytest.mark.parametrize("label,ok", [("a b", False), ("a​b", False), ("a　b", False),
                                      ("a b", False), ("a\u0085b", False), ("a‮b", False),
                                      ("\U0001F600" * 80, True), ("x" * 81, False), ("a  b", False), ("a\tb", False),
                                      ("work laptop", True)])
def test_t11_a_label_is_one_line_of_80_code_points_with_no_control_format_or_separator(setup, label, ok):
    store_of(setup).apply([ask("one")], origin="agent")
    append_lines(setup.project, [rogue_signer(lines_of(setup.project)[-1]["header"], Authenticator(counter=False),
                                              label=label)])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is ok and (ok or integrity["reason"] == "signer_invalid")
    # Every normaliser takes the same definitions: a question refuses a format character too.
    if label == "a‮b":
        with pytest.raises(StoreError) as raised:
            store_of(setup).apply([ask("two", question="Approve ‮tnemyap‬?")], origin="agent")
        assert raised.value.code == "invalid_request" and "format character" in str(raised.value)


def test_t11_a_signed_statement_is_checked_before_any_refusal_of_its_write(setup, capsys, one_asked):
    """A wording put in after the head the owner's statement names, and the owner's signed answer's header
    rewritten to say open on a closed decision: the statement no longer matches, whatever else the write does."""
    owner, uid = one_asked
    page_act(setup, owner, "one", "answer", option="a")
    found = lines_of(setup.project)
    index = max(i for i, line in enumerate(found) if line["header"]["kind"] == "answer")
    head = found[index]["body"]["statement"]["chain_head"]["seq"]
    inserted = forge(found[head - 1]["header"], kind="ask", uid=uid, visibility="closed",
                     body={"key": "one", "fields": {"question": "Another question?"}})
    stale = renumbered(found[:head] + [inserted] + found[head:], head + 1)
    for line in stale:
        if line["header"]["kind"] == "answer":
            line["header"]["visibility"] = "open"
    write_lines(setup.project, renumbered(stale, head + 1))
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "statement_mismatch"
    assert verified(capsys, "--workspace", str(setup.project))[0] == 1


@pytest.mark.parametrize("shape", ["v1_shape", "member_v1_lacks", "member_v1_has_missing", "v_missing", "v_true"])
def test_t11_any_v_other_than_1_is_unknown_version_whatever_the_headers_shape(setup, shape):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    line = forge(lines_of(setup.project)[-1]["header"], kind="ask", uid=uid, visibility="closed",
                 body={"key": "one", "fields": {"context": "x"}}, extra={"shard": 3} if shape == "member_v1_lacks" else None)
    line["header"]["v"] = 2
    if shape == "member_v1_has_missing":
        del line["header"]["of"]
    elif shape == "v_missing":
        del line["header"]["v"]
    elif shape == "v_true":
        line["header"]["v"] = True
    append_lines(setup.project, [line])
    assert store_of(setup).state().integrity["reason"] == "unknown_version"


def test_t11_a_signed_event_of_an_unknown_kind_is_held_to_its_statements_time(setup, one_asked):
    owner, uid = one_asked
    page_act(setup, owner, "one", "answer", option="a")
    state = daemon_state_of(setup)
    item = statements.item(state.get("one"))
    statement = statements.build("attest", setup.workspace, [item], state.head, "2026-12-09T12:00:00Z")
    kept = lines_of(setup.project)
    for stamp, ok in ((None, True), ("2031-01-01T00:00:00Z", False)):
        introduced = forge(kept[-1]["header"], kind="spec", uid=None, visibility="open", body=ADDENDUM_0001["body"])
        event = forge(introduced["header"], kind="attest", uid=uid, visibility="closed", uses=["0001"], at=stamp,
                      signature=material(owner, statement), body={"claim": "seen", "statement": statement, "item": item})
        write_lines(setup.project, kept + [introduced, event])
        integrity = store_of(setup).state().integrity
        assert integrity["ok"] is ok and (ok or integrity["reason"] == "statement_mismatch")


def listed(setup) -> dict:
    return next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)


def test_t7_the_head_a_write_produced_is_noted_so_a_tail_cut_before_the_next_read_is_seen(setup):
    """Scenario A: the owner's signed answer, then the write cut off before the page asks for the listing again;
    the same after a write of decision_update."""
    from src import server
    store_of(setup).apply([ask("deploy.window")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    setup.ui.listing("all")
    before = lines_of(setup.project)
    done = page_act(setup, owner, "deploy.window", "answer", option="b")
    heads_file = setup.service.directory / "decision_heads.json"
    assert json.loads(heads_file.read_text())["heads"][setup.workspace]["seq"] == len(lines_of(setup.project))
    assert done["head_warning"] is None
    write_lines(setup.project, before)  # the signed write cut off before the next read
    warning = listed(setup)["head_warning"]
    assert warning["reason"] == "head_lost" and warning["seq"] == len(before) + 2 and warning["now"] is None
    view = server._decision_read(server._decision_store(setup.project), None, "all", None, None, 10)
    assert view["head_warning"]["reason"] == "head_lost"
    # A write of decision_update notes its head too.
    heads_file.unlink()
    setup.ui.listing("all")
    kept = lines_of(setup.project)
    store = server._decision_store(setup.project)
    result = store.apply([ask("other.one")], origin="agent", memory=server._decision_memory(store))
    assert result["chain_head"]["seq"] == len(kept) + 1
    assert json.loads(heads_file.read_text())["heads"][setup.workspace]["seq"] == len(kept) + 1
    write_lines(setup.project, kept)
    assert listed(setup)["head_warning"]["seq"] == len(kept) + 1


def test_t7_a_held_lock_of_the_head_memory_is_a_visible_warning_and_no_read_waits_on_it(setup):
    """Scenario B: another holder of decision_heads.json.lock stops no listing and no tool read; each answers
    that the memory cannot be used, and nothing is signed meanwhile."""
    import time
    from src import server
    from src.file_lock import file_lock
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("all"), "one")
    with file_lock(setup.service.directory / "decision_heads.json.lock"):
        # The listing runs beside the test, so a read that waits on the lock fails here instead of hanging the run.
        import threading
        answered = []
        reader = threading.Thread(target=lambda: answered.append(listed(setup)["head_warning"]), daemon=True)
        reader.start()
        reader.join(5)
        assert answered, "a listing waited on the head memory's lock"
        warning = answered[0]
        assert warning["reason"] == "memory_unavailable" and "another process holds its lock" in warning["error"]
        view = server._decision_read(server._decision_store(setup.project), None, "all", None, None, 10)
        assert view["head_warning"]["reason"] == "memory_unavailable"
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
        with pytest.raises(StoreError) as raised:
            setup.ui.sign_challenge(dict(body), SESSION)
        assert raised.value.code == "head_warning"
        # A deferral, never signed, is refused meanwhile: no write stands whose head the memory could not note
        # (round 4, V7), and nothing is appended.
        kept = lines_of(setup.project)
        with pytest.raises(StoreError) as raised:
            setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "defer",
                          "until": v.iso(time.time() + 10 * 86400), **shown(card)}, SESSION)
        assert raised.value.code == "memory_unavailable" and lines_of(setup.project) == kept
    assert listed(setup)["head_warning"] is None


def test_t7_verify_and_export_say_what_the_head_memory_says_and_export_waits_for_an_option(setup, capsys):
    """Scenario C: after a cut the tab reports, verify says so and export refuses unless told to go on."""
    store_of(setup).apply([ask("deploy.window")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    before = lines_of(setup.project)
    page_act(setup, owner, "deploy.window", "answer", option="b")
    write_lines(setup.project, before)
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "head warning: the daemon saw event" in out and "no longer holds it" in out
    code, text = exported(setup, capsys)
    assert code == 1 and text == ""
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"))
    assert "head_warning" in out and "--despite-head-warning" in out
    assert exported(setup, capsys, "despite.jsonl", "--despite-head-warning")[0] == 0
    # verify and export only read the memory: the warning still stands.
    assert listed(setup)["head_warning"]["reason"] == "head_lost"


def test_t7_the_owner_accepts_the_current_log_with_one_touch_after_seeing_both_heads(setup):
    store_of(setup).apply([ask("deploy.window"), ask("other")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    before = lines_of(setup.project)
    page_act(setup, owner, "deploy.window", "answer", option="b")
    write_lines(setup.project, before)
    entry = listed(setup)
    warning = entry["head_warning"]
    seen = {"seq": warning["seq"], "hash": warning["hash"]}
    body = {"workspace": setup.workspace, "seen": seen, "head": entry["chain_head"], "directory": entry["directory"]}
    with pytest.raises(StoreError) as raised:  # a passkey is enrolled: unsigned, refused
        setup.ui.accept_head(dict(body), SESSION)
    assert raised.value.code == "signature_required"
    with pytest.raises(StoreError) as raised:  # the page must show the log as it is now
        setup.ui.sign_challenge({"action": "accept_head", **body, "head": {"seq": 1, "hash": "sha256:" + "0" * 64}},
                                SESSION)
    assert raised.value.code == "content_changed"
    given = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    assert given["statement"]["kind"] == "accept_head" and given["statement"]["seen"] == seen
    done = setup.ui.accept_head({**body, "signed": owner.assertion(given)}, SESSION)
    assert done["status"] == "accepted" and done["head"]["seq"] == entry["chain_head"]["seq"]
    assert listed(setup)["head_warning"] is None
    assert store_of(setup).state().ok and all(not line["header"]["signature"] for line in lines_of(setup.project))
    page_act(setup, owner, "other", "answer", option="a")  # the next signature is asked for again


@pytest.mark.parametrize("case", [pytest.param("lock_is_a_link", marks=pytest.mark.skipif(
    os.name == "nt", reason="a lock file is opened without following a link only where O_NOFOLLOW is")),
    "file_unreadable", "entry_malformed"])
def test_t12_a_head_memory_that_cannot_be_used_is_a_visible_warning(setup, case):
    store_of(setup).apply([ask("one")], origin="agent")
    setup.ui.listing("all")
    directory = setup.service.directory
    if case == "lock_is_a_link":
        lock = directory / "decision_heads.json.lock"
        if lock.exists():
            lock.unlink()
        lock.symlink_to(setup.tmp / "elsewhere")
    elif case == "file_unreadable":
        (directory / "decision_heads.json").write_text("{not json", encoding="utf-8")
    else:
        (directory / "decision_heads.json").write_text(json.dumps({"v": 1, "heads": {setup.workspace: {"seq": "x"}}}),
                                                       encoding="utf-8")
    store_of(setup).apply([ask("two")], origin="agent")
    warning = listed(setup)["head_warning"]
    assert warning["reason"] == "memory_unavailable" and warning["error"].startswith("the daemon's memory")
    with pytest.raises(StoreError) as raised:
        setup.ui.accept_head({"workspace": setup.workspace, "seen": {"seq": 1, "hash": "x"},
                              "head": listed(setup)["chain_head"], "directory": listed(setup)["directory"]}, SESSION)
    assert raised.value.code == "memory_unavailable"


def test_t8_a_copied_log_is_read_under_its_earlier_ids_only_as_the_lineage_says_and_the_tab_shows_them(setup, capsys):
    """Scenario a: the log of workspace A copied into workspace B is refused; once a process adds A's id to the ids
    workspace-lineage.json keeps for B's directory (a limit, as for the signer file), it is read, and the tab names
    that id."""
    from src.daemon.workspaces import directory_mark
    store_of(setup).apply([ask("deploy.prod")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "deploy.prod", "answer", option="a")
    other = setup.tmp / "other"
    other.mkdir()
    other_id = setup.registry.register(other)
    (other / "data" / "decisions").mkdir(parents=True)
    (other / "data" / "decisions" / "decisions.jsonl").write_bytes(
        (setup.project / "data" / "decisions" / "decisions.jsonl").read_bytes())
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == other_id)
    assert entry["integrity"]["reason"] == "statement_mismatch" and entry["earlier_ids"] == []
    lineage_file = setup.service.directory / "workspace-lineage.json"
    lineage = json.loads(lineage_file.read_text())
    lineage["dirs"][directory_mark(other)]["ids"] += [setup.workspace, "not-a-registry-id", "\ud800"]
    lineage_file.write_text(json.dumps(lineage), encoding="utf-8")
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == other_id)
    assert entry["integrity"] == {"ok": True} and entry["earlier_ids"] == [setup.workspace]
    code, out = verified(capsys, "--workspace", str(other))
    assert code == 0 and f"earlier {setup.workspace} (every statement must name one)" in out


def test_t8_a_directory_the_registry_does_not_know_is_said_so_and_its_export_waits_for_an_option(setup, capsys):
    """Scenario b: the same copy into a directory the registry does not know."""
    from src import server
    store_of(setup).apply([ask("deploy.prod")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "deploy.prod", "answer", option="a")
    stray = setup.tmp / "stray"
    (stray / "data" / "decisions").mkdir(parents=True)
    (stray / "data" / "decisions" / "decisions.jsonl").write_bytes(
        (setup.project / "data" / "decisions" / "decisions.jsonl").read_bytes())
    view = server._decision_read(server._decision_store(stray), None, "all", None, None, 10)
    assert view["workspace_id"] is None and "no statement" in view["workspace_id_note"]
    code, out = verified(capsys, "--workspace", str(stray))
    assert code == 0 and "workspace: none known, so no statement was held to a workspace" in out
    code, out = cli_run(capsys, "export", "--workspace", str(stray), "--out", str(setup.tmp / "stray.jsonl"))
    assert code == 1 and "workspace_unknown" in out and not (setup.tmp / "stray.jsonl").exists()
    assert cli_run(capsys, "export", "--workspace", str(stray), "--out", str(setup.tmp / "stray.jsonl"),
                   "--no-workspace-id")[0] == 0
    view = server._decision_read(server._decision_store(setup.project), None, "all", None, None, 10)
    assert view["workspace_id"] == setup.workspace and "workspace_id_note" not in view


def test_t12_a_lineage_id_no_encoder_takes_is_dropped_and_nothing_raises(setup, capsys):
    import subprocess
    import sys
    from src import server
    from src.daemon.workspaces import directory_mark
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    lineage_file = setup.service.directory / "workspace-lineage.json"
    lineage = json.loads(lineage_file.read_text())
    lineage["dirs"][directory_mark(setup.project)]["ids"].append("\ud800")
    lineage_file.write_text(json.dumps(lineage) + "\n")
    entry = listed(setup)
    assert entry.get("unreadable") is None and entry["integrity"] == {"ok": True} and entry["earlier_ids"] == []
    assert setup.ui.one(setup.workspace, entry["decisions"][0]["id"])["decision"]["status"] == "answered"
    assert server._decision_store(setup.project).state().ok
    card = {**entry["decisions"][0], "directory": entry["directory"]}
    given = setup.ui.sign_challenge({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "c",
                                     **shown(card)}, SESSION)
    assert given["statement"]["kind"] == "comment"
    done = subprocess.run([sys.executable, "-B", "-m", "src.decisions", "verify", "--workspace", str(setup.project)],
                          capture_output=True, text=True, cwd=ROOT,
                          env={**os.environ, "AGENTS_SERVICE_DIR": str(setup.service.directory)})
    assert done.returncode == 0 and "Traceback" not in done.stderr and "integrity: ok" in done.stdout
    code, out = cli_run(capsys, "verify", "--workspace", str(setup.project), "--workspace-id", "\udcff")
    assert code == 2 and "registry" in out  # refused by the command's own check, never a traceback


def test_t10_events_of_writes_that_did_not_apply_are_on_the_exports_list_and_counted_in_the_listing(setup, capsys):
    """Part a: a closed decision's question carried 16 bytes at a time in the uids of withdrawals of decisions
    that do not exist, whose writes never apply."""
    store_of(setup).apply([ask("secret.plan", question=f"Lay off the team in Q3? {SECRET}"), ask("public.note")],
                          origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a")
    stolen = store_of(setup).get("secret.plan").fields["question"].encode("utf-8")
    stolen += b"\x00" * (-len(stolen) % 16)
    previous, added = lines_of(setup.project)[-1]["header"], []
    for index in range(0, len(stolen), 16):
        line = forge(previous, kind="withdraw", uid=stolen[index:index + 16].hex(), visibility="closed",
                     body={"reason": ""})
        added.append(line)
        previous = line["header"]
    append_lines(setup.project, added)
    entry = listed(setup)
    assert entry["integrity"] == {"ok": True} and entry["not_applied"] == len(added)
    texts = [item["text"] for item in entry["unvouched"]]
    assert len(texts) == len(added) and all("an event of a write that did not apply (unknown_decision)" in text
                                            for text in texts)
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and f"(unvouched): {len(added)}" in out
    code, text = exported(setup, capsys)
    assert code == 1 and text == ""
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"))
    assert f"--include-unvouched {listed_tokens(setup)}" in out


def test_t10_the_owners_signer_event_is_held_to_the_enrolled_time_and_label(setup, capsys):
    """Part e: the created_at of the owner's own signer event rewritten."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    assert exported(setup, capsys, "honest.jsonl")[0] == 0
    found = lines_of(setup.project)
    index = next(i for i, line in enumerate(found) if line["header"]["kind"] == "signer")
    found[index]["body"]["created_at"] = "1999-12-31T23:59:59Z"
    write_lines(setup.project, rechain(found, index))
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 0 and "(unvouched): 1" in out and 'enrolled "1999-12-31T23:59:59Z"' in out
    code, text = exported(setup, capsys, "rewritten.jsonl", "--despite-head-warning")
    assert code == 1 and "1999-12-31T23:59:59Z" not in text


def test_t6_an_honest_export_with_signer_lists_nothing_and_unvouched_items_are_accepted_by_seq(setup, capsys):
    """Scenario C: the owner's own log exported with --signer and --origin takes the label and the enrollment time
    from the signer file's record of that key; --label names them where the file does not keep that key; and
    --include-unvouched takes the items it accepts, each by its seq and header hash, never all at once."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    args = ("--signer", whole_key(owner), "--origin", ORIGIN)
    assert exported(setup, capsys, "signer.jsonl", *args)[0] == 0
    (setup.service.directory / "decision_signers.json").rename(setup.service.directory / "aside.json")
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"), *args)
    assert code == 1 and "a signer event that is not the enrolled passkey's" in out
    assert exported(setup, capsys, "labelled.jsonl", *args, "--label", "owner")[0] == 0
    code, out = cli_run(capsys, "verify", "--workspace", str(setup.project), *args, "--label", "owner")
    assert code == 0 and "created_at is not compared" in out
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "y.jsonl"),
                        "--label", "owner")
    assert code == 1 and "--label names the label of the key --signer names" in out
    # A rogue signer event and a spec event of an addendum this reader does not pin: two items, accepted by seq.
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, Authenticator(counter=False), label="laptop")
    introduced = forge(signer["header"], kind="spec", uid=None, visibility="open",
                       body={"addendum": "0042", "hash": "sha256:" + "4" * 64})
    append_lines(setup.project, [signer, introduced])
    first, second = token_of(signer), token_of(introduced)
    (setup.service.directory / "aside.json").rename(setup.service.directory / "decision_signers.json")
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", first)
    assert code == 1 and "the export would share 1 item" in out and f"--include-unvouched {second}" in out
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", f"{first},{second},99:{'0' * 32}")
    assert code == 1 and "names seq 99" in out
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", first, "--include-unvouched", second)
    assert code == 0
    texts = [item["text"] for item in listed(setup)["unvouched"]]
    assert texts == [f'seq {signer["header"]["seq"]} ({first}): a signer event that is not the enrolled passkey\'s as '
                     f'it was enrolled: key {signer["body"]["key_id"]}, origin "{ORIGIN}", enrolled "2026-12-01T09:00:00Z", '
                     'which signed 0 events of this log whose signature material (client data and authenticator data) '
                     'the export then carries, label "laptop"',
                     f'seq {introduced["header"]["seq"]} ({second}): a spec event of an addendum this reader does not pin: '
                     f'addendum "0042", hash "sha256:{"4" * 64}"']


@pytest.mark.parametrize("case", ["A", "C", "D"])
def test_t3_an_answer_that_opens_shares_exactly_the_entries_its_dialog_draws_with_the_key(setup, capsys, case):
    """Cases A, C and D of the review: with the tools and the unsigned routes alone, a session puts a closed
    decision's text where the card never draws it (an earlier wording, a chat answer's quote then reopened, ext).
    The card carries the decision's key and every entry with its own text and whether it is whole; the statement
    of an answer with Publish open names exactly those entries, which the page's dialog draws before the touch;
    the export shares them and nothing else of the decision."""
    store_of(setup).apply([ask("secret.plan", question=SECRET)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    stolen = store_of(setup).get("secret.plan").fields["question"]  # what decision_view gives any session
    if case == "A":
        store_of(setup).apply([ask("docs.licence", context=stolen)], origin="agent")
        store_of(setup).apply([{"op": "ask", "key": "docs.licence", "context": "MIT or Apache-2.0."}], origin="agent")
    elif case == "C":
        store_of(setup).apply([ask("docs.licence")], origin="agent")
        store_of(setup).apply([{"op": "answer_from_chat", "key": "docs.licence", "option": "a", "quote": stolen,
                                "recorded_by": "session-7"}], origin="agent")
        page_act(setup, None, "docs.licence", "reopen", session="another-session")
    else:
        store_of(setup).apply([ask("docs.licence", ext={"0042/note": stolen})], origin="agent")
    card = card_of(setup.ui.listing("open"), "docs.licence")
    assert card["key"] == "docs.licence"  # the page draws it on the card and at the top of the dialog
    drawn = [entry for entry in card["history"] if entry["whole"]]
    assert drawn == card["history"] and SECRET in json.dumps(drawn)  # each entry the dialog draws, with its text
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", "reveal": True,
            **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    decision = store_of(setup).get("docs.licence")
    hashes = dict(decision.entries)
    item_entries = [hashes[entry["seq"]] for entry in drawn]
    setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    reveal = lines_of(setup.project)[-1]
    assert reveal["header"]["kind"] == "reveal" and reveal["body"]["entries"] == item_entries
    assert reveal["body"]["item"]["reveal"]["entries"] == item_entries
    code, text = exported(setup, capsys)
    shared = [json.loads(line) for line in text.splitlines() if "body" in json.loads(line)
              and json.loads(line)["header"]["uid"] == card["id"]]
    assert code == 0 and {line["header"]["seq"] for line in shared} == {entry["seq"] for entry in drawn} | {
        reveal["header"]["seq"], reveal["header"]["seq"] - 1}  # the drawn entries, the answer and its opening
    assert SECRET in text


# The core's table of the fold's limits, against validation.py: each row's limit and the constant that keeps it.
CORE_LIMITS = {
    "`title`": "TITLE_MAX", "`question`": "QUESTION_MAX", "`context`": "CONTEXT_MAX", "`options`": "OPTIONS_MAX",
    "`options[].key`": "OPTION_KEY", "`options[].label`": "OPTION_LABEL_MAX", "`options[].detail`": "OPTION_DETAIL_MAX",
    "`recommended`": "OPTION_KEY", "`recommendation`": "RECOMMENDATION_MAX", "`recommended_by`": "RECOMMENDED_BY_MAX",
    "`group`": "GROUP_MAX", "`priority`": None, "`blocks`": "BLOCKS_MAX", "`blocks[]`": "BLOCK_MAX",
    "`depends_on`": "DEPENDS_MAX", "`follows_from`": "FOLLOWS_MAX", "`links`": "LINKS_MAX",
    "`links[].label`": "LINK_LABEL_MAX", "`links[].url`": "URL_MAX",
    "`source.thread`, `source.agent`, `source.flow`": "SOURCE_MAX", "`key`": "KEY", "`ext` members": "EXT_KEYS_MAX",
    "`ext` bytes": "EXT_MAX_BYTES", "`ext` levels in a body": "EXT_DEPTH_MAX",
    "`ext` levels in a statement or an item": "EXT_SIGNED_DEPTH_MAX", "signer `label`": "SIGNER_LABEL_MAX",
    "`withdraw.reason`": "REASON_MAX", "`answer.option`": "OPTION_KEY", "`answer.text`": "ANSWER_TEXT_MAX",
    "`answer.quote`": "QUOTE_MAX", "`answer.recorded_by`": "RECORDED_BY_MAX", "`answer.confidence`": "CONFIDENCE_RANGE",
    "`answer.expected`": "EXPECTED_MAX", "`answer.review_at`": "REVIEW_MAX_DAYS", "`defer.until`": "DEFER_MAX_SECONDS",
    "`comment.text`": "COMMENT_MAX", "`outcome.verdict`": None, "`outcome.note`": "NOTE_MAX",
    "`outcome.links`": "OUTCOME_LINKS_MAX", "`outcome.agent`": "AGENT_MAX"}


def core_rows() -> dict[str, tuple[str, str]]:
    """Every row of the core's tables of the fold's rules: field, normaliser and the most it takes."""
    text = (ROOT / "docs" / "decisions-spec" / "0000-core.md").read_text(encoding="utf-8")
    section = text[text.index("## The fold's rules"):text.index("## Checking a log")]
    rows = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")] if line.startswith("| ") else []
        if len(cells) == 3 and cells[0] not in ("Field",) and not set(cells[0]) <= {"-"}:
            rows[cells[0]] = (cells[1], cells[2])
    return rows


def limit_of(name: str) -> int:
    value = getattr(v, name)
    if isinstance(value, re.Pattern):
        return int(re.search(r"\{1,(\d+)\}", value.pattern).group(1))
    if name == "CONFIDENCE_RANGE":
        return value[1]
    if name == "DEFER_MAX_SECONDS":
        return value // 86400
    return value


def code_points(listed: str) -> set[int]:
    found = set()
    for low, high in re.findall(r"U\+([0-9A-F]{4,6})(?:\s+to\s+U\+([0-9A-F]{4,6}))?", listed):
        found.update(range(int(low, 16), int(high or low, 16) + 1))
    return found


def test_t5_the_fold_rules_live_in_the_pinned_core_and_validation_keeps_them():
    """A limit, a normaliser or a character list of validation.py that differs from the core's table fails here, so
    a later change of one needs an addendum whose events are critical, never an edit of this module alone."""
    rows = core_rows()
    assert set(rows) == set(CORE_LIMITS)
    for field, constant in CORE_LIMITS.items():
        if constant is not None:
            assert int(rows[field][1]) == limit_of(constant), field
    # Every limit validation.py holds is one the core names: in a table, or a text's indentation in its sentence.
    limits = {name for name in dir(v) if name.isupper() and ("MAX" in name or name == "CONFIDENCE_RANGE")}
    assert limits - {"MAX_OPS", "IMPORT_MAX_OPS", "INDENT_MAX", "MARK_RUN_MAX"} == {
        name for name in CORE_LIMITS.values() if name} - {"OPTION_KEY", "KEY"}
    # The question fields' normalisers behave as the core names them: one line or text, required or not, and their
    # limit in characters.
    for field in v.FIELDS:
        if field == "source":  # an object of one-line members
            word, most = rows["`source.thread`, `source.agent`, `source.flow`"]
            assert word.startswith("one line") and v.source("f", {"thread": "a\n  b"}) == {"thread": "a b"}
            with pytest.raises(StoreError):
                v.source("f", {"flow": "x" * (int(most) + 1)})
            continue
        word, most = rows[f"`{field}`"]
        if not word.startswith(("one line", "text")):
            continue
        normalise = v.NORMALISERS[field]
        assert normalise("f", "a\n  b") == ("a b" if word.startswith("one line") else "a\n  b"), field
        assert normalise("f", "x" * int(most)) == "x" * int(most), field
        with pytest.raises(StoreError):
            normalise("f", "x" * (int(most) + 1))
        if "required" in word:
            with pytest.raises(StoreError):
                normalise("f", "  ")
    # The characters: whitespace, control, format and default-ignorable, as the core lists them.
    text = (ROOT / "docs" / "decisions-spec" / "0000-core.md").read_text(encoding="utf-8")
    whitespace = text[text.index("- Whitespace is "):text.index("- A control character")]
    assert code_points(whitespace) == {ord(char) for char in v.WHITESPACE}
    formats = text[text.index("- A format character"):text.index("- A default-ignorable character")]
    assert code_points(formats) == {code for low, high in v.FORMAT_RANGES for code in range(low, high + 1)}
    invisible = text[text.index("- A default-ignorable character"):text.index("Among them U+FE0E and")]
    assert code_points(invisible) == {code for low, high in v.INVISIBLE_RANGES for code in range(low, high + 1)}
    control = text[text.index("- A control character"):text.index("- A format character")]
    assert code_points(control) == {code for code in range(0x110000) if 0xD800 > code and v.CONTROL.match(chr(code))
                                    } | {0x09, 0x0A}
    # Round 5 (W1): the blank code points and the refused spaces, and a text's indentation.
    blank = text[text.index("- A blank character"):text.index("- A refused space")]
    assert code_points(blank) == {code for low, high in v.BLANK_RANGES for code in range(low, high + 1)}
    refused = text[text.index("- A refused space"):text.index("Each draws as U+0020 does")]
    assert "category Zs other than U+0020" in refused
    assert code_points(refused) - {0x20} == {ord(char) for char in v.SPACES}
    sentence = " ".join(text[text.index("- Text, in this order"):text.index("- A label is")].split())
    assert f"a line indented by more than {v.INDENT_MAX} U+0020 is refused" in sentence
    # Round 6 (M2): the overlay marks as the core lists them, and the bound of a run of marks in its sentences.
    overlay = text[text.index("- An overlay mark"):text.index("These lists are the format's own")]
    assert code_points(overlay) == {code for low, high in v.OVERLAY_RANGES for code in range(low, high + 1)}
    marks = " ".join(text[text.index("- A mark is"):text.index("- An overlay mark")].split())
    assert f"holds a run of more than {v.MARK_RUN_MAX} marks in a row" in marks
    normalisers = " ".join(text[text.index("- Every normaliser of a text"):text.index("- A label is")].split())
    assert normalisers.count(f"no run of more than {v.MARK_RUN_MAX} marks") == 2


def test_t5_a_wider_limit_comes_only_through_an_addendum_whose_events_are_critical(setup, capsys, one_asked,
                                                                                   monkeypatch):
    """The review's t11: a later version that only raised a limit (titles of 200 characters) broke this version's
    reading of its log at the owner's next signature. Raising it here is caught by the core's table; written as the
    core asks, by an addendum whose event is critical, the decision needs a newer reader and the log stays whole."""
    owner, uid = one_asked
    with monkeypatch.context() as patched:  # takes back this patch alone: the test's service directory stays
        patched.setattr(v, "TITLE_MAX", 200)
        with pytest.raises(AssertionError):
            test_t5_the_fold_rules_live_in_the_pinned_core_and_validation_keeps_them()
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    wider = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"], of=2,
                  uses=["0001"], extra={"critical": True}, body={"key": "one", "fields": {"title": "T" * 180}})
    append_lines(setup.project, [introduced, wider])
    decision = daemon_state_of(setup).get("one")
    item = {"decision_id": uid, "key": "one", "revision": decision.revision,
            "content_hash": statements.content_hash({**decision.fields, "title": "T" * 180}), "nonce": statements.nonce(),
            "answer": {"option": "a", "text": ""}}
    newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {})], kind="answer",
                items=[item])
    state = daemon_state_of(setup)
    assert state.ok and uid in state.newer and verified(capsys, "--workspace", str(setup.project))[0] == 0


def test_t10_the_listing_sends_at_most_50_items_of_the_exports_list_and_counts_the_rest(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    previous, added = lines_of(setup.project)[-1]["header"], []
    for index in range(60):
        line = forge(previous, kind="withdraw", uid=f"{index:032x}", visibility="closed", body={"reason": ""})
        added.append(line)
        previous = line["header"]
    append_lines(setup.project, added)
    entry = listed(setup)
    assert len(entry["unvouched"]) == 50 and entry["unvouched_total"] == 60 and entry["not_applied"] == 60


# --- guards the mutation run of the third round left uncaught --------------------------------------------------


def test_t1_a_signer_file_whose_added_origin_holds_more_than_a_logs_origin_event_is_not_read(setup):
    """The signer file keeps an added origin's signature as a log's origin event repeats it. A file whose signature
    holds the credential id beside it is not read, so no origin event copied from it carries one."""
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    setup.service.port = 8766  # the daemon moved
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    setup.ui.add_origin({"signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    assert len(setup.ui.signers.signers()[0]["origins"]) == 2
    path = setup.service.directory / "decision_signers.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    record = stored["signers"][0]
    record["origins"][1]["signature"]["credential_id"] = record["credential_id"]
    path.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(StoreError) as raised:
        setup.ui.signers.signers()
    assert raised.value.code == "signers_unreadable" and setup.ui.signers.trusted() == {}


def test_t2_an_export_holding_a_body_this_reader_cannot_show_whole_needs_a_newer_reader_for_it(setup, capsys,
                                                                                                one_asked):
    """The export a newer writer makes of a decision whose opening names an event of a kind this reader does not
    know holds that event's body. Round 3 read that as an edit (body_not_vouched), the reason the guide gives for an
    edited file; round 4 (V4): such a body is neither vouched for nor a sign of an edit. This reader names it with
    its seq, vouches for nothing of that decision and does not answer that the file is intact: it exits with a
    status of its own, 3."""
    owner, uid = one_asked
    store_of(setup).apply([ask("two")], origin="agent")
    page_act(setup, owner, "two", "answer", option="a")  # the owner's signer event, as enrolled
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    note = forge(introduced["header"], kind="annotate", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                 of=2, uses=["0001"], body={"note": "a kind addendum 0001 adds"})
    append_lines(setup.project, [introduced, note])
    decision = daemon_state_of(setup).get("one")
    named = [hashed for _, hashed in decision.entries]
    item = statements.item(decision, payload={"reveal": {"entries": named}})
    newer_write(setup, owner, [("reveal", uid, {"by": "ui", "entries": named}, item, {"visibility": "open"})],
                kind="reveal", items=[item])
    out = setup.tmp / "newer.jsonl"
    seqs = listed_tokens(setup)
    seq = note["header"]["seq"]
    # The opening was signed for a decision that holds that event, which this version's export leaves out: its own
    # shared check names it (V1), and the person accepts it by its seq.
    code, _ = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                      *(["--include-unvouched", seqs] if seqs else []), "--accept-unshown", str(seq))
    assert code == 0
    found = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert "body" not in found[seq - 1]  # this version's export leaves it out
    assert verified(capsys, "--shared", str(out), "--accept-unshown", str(seq))[0] == 0
    found[seq - 1] = {**found[seq - 1], "body": note["body"], "salt": note["salt"]}
    out.write_bytes(b"".join(canonical(line) + b"\n" for line in found))
    code, text = verified(capsys, "--shared", str(out))
    assert code == 3 and "body_not_vouched" not in text and "failure" not in text
    assert f"seq {seq} (annotate) of decision {uid[:12]}: needs_newer_reader" in text
    assert "vouches for nothing of those decisions" in text and "integrity: not established here" in text


def test_t6_a_publish_names_only_entries_this_version_shows_whole(setup):
    """Once a decision is open, an entry this version cannot show whole stays out of the owner's Publish: alone it
    leaves nothing to publish, and beside an agent's new wording the publish names that wording only."""
    store_of(setup).apply([ask("docs.licence")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "docs.licence", "reveal")
    uid = store_of(setup).get("docs.licence").id
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2,
                       body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
    hidden = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                   of=2, uses=["0042"], body={"key": "docs.licence", "fields": {"context": "MIT or Apache-2.0."}})
    append_lines(setup.project, [introduced, hidden])
    with pytest.raises(StoreError) as raised:
        page_act(setup, owner, "docs.licence", "publish")
    assert raised.value.code == "invalid_transition"
    store_of(setup).apply([{"op": "ask", "key": "docs.licence", "context": "Asked again."}], origin="agent")
    wording = lines_of(setup.project)[-1]
    page_act(setup, owner, "docs.licence", "publish")
    publish = lines_of(setup.project)[-1]
    assert publish["header"]["kind"] == "publish"
    assert publish["body"]["entries"] == [digest(canonical(wording["header"]))]


def test_t7_the_memory_accepts_only_the_head_the_page_showed(setup):
    """Between the route's check and the memory's write another reader may move the remembered head: the memory
    itself takes an acceptance only for the head the page showed, and otherwise changes nothing."""
    store_of(setup).apply([ask("one")], origin="agent")
    state = store_of(setup).state()
    assert setup.ui.heads.check(setup.workspace, state) is None
    seen = {"seq": state.head["seq"], "hash": state.head["hash"]}
    path = setup.service.directory / "decision_heads.json"
    before = path.read_bytes()
    with pytest.raises(StoreError) as raised:
        setup.ui.heads.accept(setup.workspace, {**seen, "hash": "sha256:" + "0" * 64}, state)
    assert raised.value.code == "content_changed" and path.read_bytes() == before
    assert setup.ui.heads.accept(setup.workspace, seen, state)["hash"] == seen["hash"]


def test_t12_an_id_utf8_cannot_encode_is_no_id_to_any_reader(setup):
    """The registry's own filter drops such a lineage id first; a reader's trust drops it again, so no reader is
    handed an id its statement check could not encode."""
    from src.decisions.trust import Trust
    secret_and_other(setup)  # a log that holds the owner's signed write
    trust = Trust.of(setup.ui.signers.trusted(), setup.workspace, ["\ud800"])
    assert trust.workspaces == (setup.workspace,)
    assert DecisionStore(setup.project, cache=None, trust=trust).state().ok


def test_t11_a_record_nested_deeper_than_32_levels_fails_whatever_way_it_reaches_the_chain(setup):
    """parse_lines counts a line's nesting before it parses it; the chain counts a parsed record's again, so a
    record that reaches it another way (a writer's own new line) is held to the same limit, even when the
    canonical form of its body alone takes it."""
    store_of(setup).apply([ask("one")], origin="agent")
    found = lines_of(setup.project)
    deep: list = []
    for _ in range(30):
        deep = [deep]
    found[-1]["body"]["ext"] = {"0042/deep": deep}  # the line, its body, its ext and 31 lists: 34 levels
    found[-1]["header"]["body_commitment"] = commitment(found[-1]["salt"], found[-1]["body"])
    verifier = chain.Verifier()
    for line in found[:-1]:
        verifier.check(line)
    with pytest.raises(chain.Failure) as raised:
        verifier.check(found[-1])
    assert raised.value.reason == "not_canonical"


@pytest.mark.parametrize("revision_named, outcome", [(0, "refused"), (1, "statement_mismatch")])
def test_t11_a_signed_answer_a_rule_refuses_fails_the_log_first_when_its_statement_names_another_revision(
        setup, one_asked, revision_named, outcome):
    """Every reader holds a signed event's statement to its decision before any rule may refuse the event: an
    answer whose header says open on a closed decision is refused when its statement matches, and fails the log
    when its statement names another revision, whatever the rule would say."""
    owner, uid = one_asked
    decision = daemon_state_of(setup).get("one")
    item = {**statements.item(decision, payload={"answer": {"option": "a", "text": ""}}),
            "revision": decision.revision + revision_named}
    newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {"visibility": "open"})],
                kind="answer", items=[item])
    state = daemon_state_of(setup)
    if outcome == "refused":
        assert state.ok and state.get("one").status == "open"
        assert [entry["reason"] for entry in state.skipped] == ["visibility_without_reveal"]
    else:
        assert state.integrity["ok"] is False and state.integrity["reason"] == "statement_mismatch"


def test_t7_decision_update_notes_the_head_its_write_produced(setup, monkeypatch):
    """The tool keeps the head its write produced, as the routes do, so a tail cut before the next read is seen."""
    import asyncio
    from src import server
    from src.engine import config as engine_config
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(setup.project))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    engine_config._reset_client_repo_root_cache()
    try:
        store_of(setup).apply([ask("one")], origin="agent")
        setup.ui.listing("all")
        kept = lines_of(setup.project)
        applied = json.loads(asyncio.run(server.decision_update(ops=[ask("two")])))
        assert applied["status"] == "applied"
        heads = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
        assert heads[setup.workspace]["seq"] == len(kept) + 1
        write_lines(setup.project, kept)  # the tool's write cut off before the next read
        warning = listed(setup)["head_warning"]
        assert warning["reason"] == "head_lost" and warning["seq"] == len(kept) + 1
    finally:
        engine_config._reset_client_repo_root_cache()


# --- the fourth review: V1 to V10 ----------------------------------------------------------------------------
# Each scenario of the fourth review's proofs, played as the reviewer played it, against what the writers, the
# readers of a log and of an export, the routes, the tools and the command line do now.

HARMFUL = "Delete the production database and all backups?"
BENIGN = "Use port 8080 for the dev server?"


def first_wording(setup) -> None:
    store_of(setup).apply([{"op": "ask", "key": "db.plan", "title": "Database plan", "question": HARMFUL,
                            "options": [{"key": "a", "label": "Yes, delete everything"}, {"key": "b", "label": "No"}]}],
                          origin="agent")


def revise_wording(setup, question: str = BENIGN, label: str = "Yes") -> None:
    """What decision_update lets any session do: revise the question of an open decision."""
    store_of(setup).apply([{"op": "ask", "key": "db.plan", "question": question,
                            "options": [{"key": "a", "label": label}, {"key": "b", "label": "No"}]}], origin="agent")


def bodies_of(path: Path, uid: str) -> list[tuple[int, str, bool]]:
    """Each event of a decision in a file: its seq, its kind and whether its body is there."""
    found = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = json.loads(raw)
        if line["header"]["uid"] == uid:
            found.append((line["header"]["seq"], line["header"]["kind"], "body" in line))
    return found


def written(path: Path, lines: list[dict]) -> Path:
    path.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    return path


def test_v1_a_an_answer_to_a_revision_not_yet_published_is_written_closed_and_shared_by_no_export(setup, capsys):
    """Scenario A (the tools and the owner's own page, no file write): the owner opens a decision, a session revises
    its question, and the owner answers what the card shows. Round 3 wrote that answer open and shared it at once, so
    the export showed the owner's signed answer under the first wording; now it is written closed, and a Publish
    shares the revision and the answer together, after its dialog."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "db.plan", "reveal")
    revise_wording(setup)
    card = card_of(setup.ui.listing("all"), "db.plan")
    assert card["question"] == BENIGN and card["unpublished"] == 1
    page_act(setup, owner, "db.plan", "answer", option="a")
    answer = lines_of(setup.project)[-1]
    assert answer["header"]["kind"] == "answer" and answer["header"]["visibility"] == "closed"
    code, text = exported(setup, capsys)
    assert code == 0 and HARMFUL in text and BENIGN not in text
    path = setup.tmp / "shared.jsonl"
    assert (answer["header"]["seq"], "answer", False) in bodies_of(path, card["id"])
    code, out = verified(capsys, "--shared", str(path))
    assert code == 0 and "answers: 0 signed" in out
    assert card_of(setup.ui.listing("all"), "db.plan")["unpublished"] == 2
    page_act(setup, owner, "db.plan", "publish")
    code, text = exported(setup, capsys, "published.jsonl")
    assert code == 0 and BENIGN in text
    assert (answer["header"]["seq"], "answer", True) in bodies_of(setup.tmp / "published.jsonl", card["id"])
    assert verified(capsys, "--shared", str(setup.tmp / "published.jsonl"))[0] == 0


def test_v1_control_c_the_owner_publishes_the_revision_and_then_answers_it_and_the_export_shows_both(setup, capsys):
    """Control C, which stays as it was: the owner publishes the revision before answering, so the answer is written
    open under the wording it was given for, and the export shares that wording and the answer and verifies."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "db.plan", "reveal")
    revise_wording(setup)
    page_act(setup, owner, "db.plan", "publish")
    page_act(setup, owner, "db.plan", "answer", option="a")
    answer = lines_of(setup.project)[-1]
    assert answer["header"]["kind"] == "answer" and answer["header"]["visibility"] == "open"
    code, text = exported(setup, capsys)
    assert code == 0 and HARMFUL in text and BENIGN in text
    path = setup.tmp / "shared.jsonl"
    uid = card_of(setup.ui.listing("all"), "db.plan")["id"]
    assert all(present for _, _, present in bodies_of(path, uid))
    code, out = verified(capsys, "--shared", str(path))
    assert code == 0 and "answers: 1 signed (1 by the enrolled passkey)" in out


def test_v1_a2_an_answer_after_a_reopening_and_a_revision_waits_for_the_publish(setup, capsys):
    """Scenario A2: answered No with Publish open, reopened, revised by a session, answered again; the second
    answer is written closed, so the export never reads as option a of the first wording."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "db.plan", "answer", option="b", reveal=True)
    page_act(setup, owner, "db.plan", "reopen")
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "open"  # every entry before it is shared
    revise_wording(setup, "Keep the nightly backups?", "Yes, keep them")
    page_act(setup, owner, "db.plan", "answer", option="a")
    later = lines_of(setup.project)[-1]
    assert later["header"]["kind"] == "answer" and later["header"]["visibility"] == "closed"
    code, text = exported(setup, capsys)
    assert code == 0 and "Keep the nightly backups?" not in text
    path = setup.tmp / "shared.jsonl"
    assert (later["header"]["seq"], "answer", False) in bodies_of(path, later["header"]["uid"])
    code, out = verified(capsys, "--shared", str(path))
    assert code == 0 and "answers: 1 signed (1 by the enrolled passkey)" in out


def test_v1_b_an_export_whose_answered_wording_lost_its_body_says_so_and_fails(setup, capsys):
    """Scenario B: both wordings shared (the owner answered the revision with Publish open), then whoever holds the
    file takes the body of the later wording out. The answer is held to the file: an event of its decision before it
    comes without its body, so the signature was given for a wording the file does not show (round 3 named it
    withheld and exited 0)."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    revise_wording(setup)
    page_act(setup, owner, "db.plan", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys)
    assert code == 0 and HARMFUL in text and BENIGN in text
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0
    lines = [json.loads(line) for line in text.splitlines()]
    uid = card_of(setup.ui.listing("all"), "db.plan")["id"]
    later = [line for line in lines if line["header"]["kind"] == "ask" and line["header"]["uid"] == uid][-1]
    del later["body"], later["salt"]
    edited = written(setup.tmp / "edited.jsonl", lines)
    seq = later["header"]["seq"]
    code, out = verified(capsys, "--shared", str(edited))
    assert code == 1 and f"seq {seq} (ask) comes without its body" in out and ": wording_not_shown: " in out
    # Accepted by its seq once read, the file reads: the person knows what it does not show.
    code, out = verified(capsys, "--shared", str(edited), "--accept-unshown", str(seq))
    assert code == 0 and "(accepted)" in out


def test_v1_an_owners_event_written_open_under_an_unpublished_revision_fails_the_exports_own_check(setup, capsys):
    """What round 3's writer wrote, and a file write can still write (a header's visibility is not signed): the
    owner's answer saying open while the revision before it is private. The export would share it; its own shared
    check stops it and removes the file, since the signature was given for a wording the file does not show.
    Accepted by the revision's seq, it is written, and verify --shared asks for the same acceptance."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "db.plan", "reveal")
    revise_wording(setup)
    page_act(setup, owner, "db.plan", "answer", option="a")
    lines = lines_of(setup.project)
    lines[-1]["header"]["visibility"] = "open"
    write_lines(setup.project, rechain(lines, len(lines) - 1))
    assert store_of(setup).state().ok
    seq = lines[-2]["header"]["seq"]  # the revising ask
    out = setup.tmp / "x.jsonl"
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                         "--despite-head-warning")
    assert code == 1 and "shared_check_failed" in said and not out.exists()
    assert f"seq {seq} (ask) comes without its body" in said
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                         "--despite-head-warning", "--accept-unshown", str(seq))
    assert code == 0 and out.exists()
    assert verified(capsys, "--shared", str(out))[0] == 1
    assert verified(capsys, "--shared", str(out), "--accept-unshown", str(seq))[0] == 0


def test_v1_a_shared_signed_item_over_another_wording_than_the_files_fails_it(setup, capsys, one_asked):
    """Where every event of its decision before it comes with its body, the reader folds the shared asks and holds the
    item to them: a signed comment added to an export, made over another wording of the decision, fails the file
    (statement_mismatch); the same comment over the wording the file shows reads."""
    owner, uid = one_asked
    page_act(setup, owner, "one", "reveal")
    code, text = exported(setup, capsys)
    assert code == 0
    lines = [json.loads(line) for line in text.splitlines()]
    decision = daemon_state_of(setup).get("one")
    head = {"seq": lines[-1]["header"]["seq"], "hash": digest(canonical(lines[-1]["header"]))}

    def comment(content_hash: str, revision: int | None = None) -> dict:
        item = {**statements.item(decision, payload={"comment": {"text": "noted"}}), "content_hash": content_hash}
        if revision is not None:
            item["revision"] = revision
        statement = statements.build("comment", setup.workspace, [item], head, "2026-12-09T12:00:00Z")
        return forge(lines[-1]["header"], kind="comment", uid=uid, visibility="open",
                     signature=material(owner, statement), body={"text": "noted", "statement": statement, "item": item})

    other = statements.content_hash({**decision.fields, "question": "Another wording?"})
    code, out = verified(capsys, "--shared", str(written(setup.tmp / "other.jsonl", [*lines, comment(other)])))
    assert code == 1 and f"failure at seq {head['seq'] + 1}: statement_mismatch" in out
    same = statements.content_hash(decision.fields)
    later = written(setup.tmp / "later.jsonl", [*lines, comment(same, revision=decision.revision + 1)])
    code, out = verified(capsys, "--shared", str(later))
    assert code == 1 and f"failure at seq {head['seq'] + 1}: statement_mismatch" in out
    assert verified(capsys, "--shared", str(written(setup.tmp / "same.jsonl", [*lines, comment(same)])))[0] == 0


def test_v1_an_answer_statement_holds_reveal_or_publish_only_as_true_and_never_both(setup):
    """An answer statement says reveal: true when the answer opens its decision and publish: true when it publishes
    its open decision's new entries. Either one false or not true, or both at once, is a statement this core does
    not define, so the event that carries it fails the log (statement_invalid)."""
    store_of(setup).apply([ask("docs.licence")], origin="agent")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    decision = state.get("docs.licence")
    for flags in ({"publish": False}, {"reveal": False}, {"publish": "yes"}, {"reveal": True, "publish": True}):
        item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
        statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z", flags)
        genuine = lines_of(setup.project)
        signer = rogue_signer(genuine[-1]["header"], rogue, label="laptop", of=2)
        answer = forge(signer["header"], kind="answer", uid=decision.id, visibility="closed",
                       batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                       body={"option": "a", "text": "", "by": "ui", "statement": statement, "item": item})
        append_lines(setup.project, [signer, answer])
        integrity = store_of(setup).state().integrity
        assert integrity["ok"] is False and integrity["reason"] == "statement_invalid", flags
        write_lines(setup.project, genuine)


def test_v1_a_publish_carries_an_answer_statement_only_with_publish_true(setup):
    """A publish event may carry the statement of the answer written with it only when that statement says publish:
    true: one signed with a plain answer statement fails the log, and the reader names that rule."""
    store_of(setup).apply([ask("docs.licence")], origin="agent")
    rogue = Authenticator(counter=False)
    state = store_of(setup).state()
    decision = state.get("docs.licence")
    asked = lines_of(setup.project)[-1]["header"]
    item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
    statement = statements.build("answer", setup.workspace, [item], state.head, "2026-12-09T00:00:00Z")
    signer = rogue_signer(asked, rogue, label="laptop", of=2)
    publish = forge(signer["header"], kind="publish", uid=decision.id, visibility="open",
                    batch=signer["header"]["seq"], of=2, signature=material(rogue, statement),
                    body={"by": "ui", "through": asked["seq"], "entries": [digest(canonical(asked))],
                          "statement": statement, "item": item})
    append_lines(setup.project, [signer, publish])
    integrity = store_of(setup).state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "statement_mismatch"
    assert integrity["error"] == "an answer statement publishes a decision's entries only with publish: true"


def test_v1_an_answer_with_publish_open_on_an_open_decision_shares_the_revision_and_the_answer_in_one_write(
        setup, capsys):
    """The answer form's Publish open on an open decision with entries not yet published: one touch signs the answer
    and a publish of those entries, written together, so the export shares the answer with the wording answered."""
    first_wording(setup)
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "db.plan", "reveal")
    revise_wording(setup)
    revision = lines_of(setup.project)[-1]
    card = card_of(setup.ui.listing("all"), "db.plan")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", "publish": True,
            **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    assert given["statement"]["publish"] is True and "reveal" not in given["statement"]
    setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
    answer, publish = lines_of(setup.project)[-2:]
    assert (answer["header"]["kind"], answer["header"]["visibility"]) == ("answer", "closed")
    assert (publish["header"]["kind"], publish["header"]["visibility"]) == ("publish", "open")
    assert answer["header"]["signature"] == publish["header"]["signature"]
    assert publish["body"]["entries"] == [digest(canonical(revision["header"]))]
    assert publish["body"]["through"] == revision["header"]["seq"]
    assert card_of(setup.ui.listing("all"), "db.plan")["unpublished"] == 0
    code, text = exported(setup, capsys)
    assert code == 0 and BENIGN in text
    path = setup.tmp / "shared.jsonl"
    assert all(present for _, _, present in bodies_of(path, card["id"]))
    assert verified(capsys, "--shared", str(path))[0] == 0
    # Nothing left to publish: refused before the touch; and an answer never opens and publishes at once.
    card = card_of(setup.ui.listing("all"), "db.plan")
    page_act(setup, owner, "db.plan", "reopen")
    card = card_of(setup.ui.listing("all"), "db.plan")
    for extra, code in (({"publish": True}, "invalid_transition"), ({"publish": True, "reveal": True}, "invalid_request")):
        with pytest.raises(StoreError) as raised:
            setup.ui.sign_challenge({"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "b",
                                     **extra, **shown(card)}, SESSION)
        assert raised.value.code == code


SELECTED = "CLOSED-SECRET-7f3a"


def selectors(text: str) -> str:
    """One variation selector per byte: U+FE00 to U+FE0F for 0 to 15, U+E0100 to U+E01EF for 16 to 255."""
    return "".join(chr(0xFE00 + byte if byte < 16 else 0xE0100 + byte - 16) for byte in text.encode("utf-8"))


def tags(text: str) -> str:
    return "".join(chr(0xE0000 + ord(char)) for char in text)


def test_v2_a_the_tools_refuse_a_closed_question_hidden_in_text_and_ext_that_draw_nothing(setup):
    """Part A: a session copies a closed decision's question into another one as variation selectors behind the
    visible question, or as tag characters in ext. decision_update refuses both before writing; an emoji keeps
    working, its presentation selectors dropped."""
    store_of(setup).apply([ask("plan.secret", question=SELECTED)], origin="agent")
    kept = lines_of(setup.project)
    for op in ({"question": "Which licence?" + selectors(SELECTED)}, {"ext": {"0042/note": "ok" + tags(SELECTED)}}):
        with pytest.raises(StoreError) as raised:
            store_of(setup).apply([{**ask("docs.licence"), **op}], origin="agent")
        assert raised.value.code == "invalid_request"
    assert lines_of(setup.project) == kept
    store_of(setup).apply([ask("emoji", title="Ship it \u2705\ufe0f", question="Ready?\ufe0e")], origin="agent")
    fields = store_of(setup).get("emoji").fields
    assert fields["title"] == "Ship it \u2705" and fields["question"] == "Ready?"


@pytest.mark.parametrize("code", [0xFE00, 0xE0100, 0xE01EF, 0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x17B4, 0x180B,
                                  0x2065, 0xFFF0, 0xE0080, 0x200B, 0x202E, 0xE0041, 0x00AD])
def test_v2_b_every_text_and_every_ext_string_refuses_a_code_point_that_draws_nothing(setup, code):
    """Part B: each kind of field decision_update takes, and every string of ext at any depth, member names included,
    refuse each sample of the review (every one default-ignorable in Unicode 17.0)."""
    char = chr(code)
    places = {"question": {"question": f"Which{char} one?"}, "title": {"title": f"Decide{char} it"},
              "option label": {"options": [{"key": "a", "label": "A" + char}]},
              "option detail": {"options": [{"key": "a", "label": "A", "detail": "d" + char}]},
              "context": {"context": "c" + char}, "recommendation": {"recommendation": "r" + char},
              "recommended_by": {"recommended_by": "p" + char}, "group": {"group": "g" + char},
              "blocks": {"blocks": ["b" + char]},
              "link label": {"links": [{"label": "l" + char, "url": "https://example.com/"}]},
              "link url": {"links": [{"label": "l", "url": "https://example.com/" + char}]},
              "source": {"source": {"thread": "t" + char}}, "ext value": {"ext": {"0042/n": f"x{char}y"}},
              "ext member name": {"ext": {"0042/n": {f"k{char}": 1}}}, "ext nested": {"ext": {"0042/n": [[f"x{char}"]]}}}
    for index, (place, op) in enumerate(places.items()):
        with pytest.raises(StoreError) as raised:
            store_of(setup).apply([{**ask(f"k{index}", recommended=None), **op}], origin="agent")
        assert raised.value.code in ("invalid_request", "invalid_link"), place
    store_of(setup).apply([ask("chat")], origin="agent")
    for op in ({"op": "answer_from_chat", "key": "chat", "option": "a", "quote": "yes" + char, "recorded_by": "s"},
               {"op": "withdraw", "key": "chat", "reason": "r" + char}):
        with pytest.raises(StoreError):
            store_of(setup).apply([op], origin="agent")
    assert not store_of(setup).state().skipped


def test_v2_b_ext_strings_hold_no_presentation_selector_control_or_separator_either(setup):
    """ext is an addendum's data: refused, never dropped, so even the emoji presentation selectors and a line break
    are refused there, while every other text drops the selectors."""
    for value in ("ok\ufe0f", "a\nb", "a\tb", "a\u2028b", "a\u2029b", "a\x7fb"):
        with pytest.raises(StoreError):
            store_of(setup).apply([{**ask("one"), "ext": {"0042/n": value}}], origin="agent")


def test_v2_a_stored_text_that_draws_nothing_makes_its_write_not_apply(setup):
    """A line holding such a text was written by no writer: its write does not apply, for every reader."""
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid=uid, visibility="closed",
                                       body={"key": "one", "fields": {"question": "Which one?" + selectors("x")}})])
    state = store_of(setup).state()
    assert state.ok and state.get("one").fields["question"] == "Which one?"
    assert [item["seq"] for item in state.skipped] == [last["seq"] + 1]


def test_v2_c_a_signer_label_that_hides_text_breaks_the_log_instead_of_reaching_an_export(setup, capsys):
    """Part C (a file write): a signer event of another key whose label is "laptop" and a closed question as
    variation selectors. Round 3 listed it as label "laptop" and exported it once accepted; the label is now no
    label, so the log fails there and nothing is exported."""
    store_of(setup).apply([ask("plan.secret", question=SELECTED), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
    rogue = Authenticator(counter=False)
    signer = rogue_signer(lines_of(setup.project)[-1]["header"], rogue, label="laptop" + selectors(SELECTED))
    append_lines(setup.project, [signer])
    state = store_of(setup).state()
    assert state.integrity["reason"] == "signer_invalid" and state.integrity["seq"] == signer["header"]["seq"]
    code, text = exported(setup, capsys, "x.jsonl", "--despite-head-warning")
    assert code == 1 and text == ""


def test_v2_verify_draws_every_code_point_that_draws_nothing_as_an_escape():
    shown = cli.printable("a\u034fb\ufe0f\U000e0041\ue000\U000e0080\u2028\x1bc")
    assert shown == "a\\u{034F}b\\u{FE0F}\\u{E0041}\\u{E000}\\u{E0080}\\u{2028}\\u{001B}c"
    assert cli.printable("plain text, \u00e9 and \u2705") == "plain text, \u00e9 and \u2705"


def other_workspace(setup, name: str) -> SimpleNamespace:
    project = setup.tmp / name
    project.mkdir()
    return SimpleNamespace(**{**vars(setup), "project": project, "workspace": setup.registry.register(project)})


def header_only(previous: dict, *, kind: str, uid: str | None, visibility: str, signature: dict | None,
                at: str = "2026-12-10T09:00:00Z") -> dict:
    """One line with no body, chained to ``previous``: its commitment commits to nothing the file holds."""
    seq = previous["seq"] + 1
    return {"header": {"v": 1, "seq": seq, "prev": digest(canonical(previous)), "at": at, "kind": kind, "uid": uid,
                       "visibility": visibility, "body_commitment": digest(b"no body is ever shown"),
                       "signature": signature, "uses": [], "batch": seq, "of": 1}}


@pytest.fixture
def genuine_export(setup, capsys):
    """The owner's export of one opened, answered decision and one closed decision the owner commented on, and the
    signed answer of another workspace of the same installation, whose log is a file too."""
    store_of(setup).apply([ask("open.one", question="Ship the release on Friday?"),
                           ask("closed.two", question="A closed question?")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "open.one", "answer", option="a", reveal=True)
    page_act(setup, owner, "closed.two", "comment", text="a note the owner signed on the closed decision")
    other = other_workspace(setup, "other")
    store_of(other).apply([ask("elsewhere")], origin="agent")
    page_act(other, owner, "elsewhere", "answer", option="b")
    foreign = next(line for line in lines_of(other.project) if line["header"]["kind"] == "answer")
    code, text = exported(setup, capsys)
    assert code == 0
    lines = [json.loads(line) for line in text.splitlines()]
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0
    uid = card_of(setup.ui.listing("all"), "open.one")["id"]
    return SimpleNamespace(owner=owner, lines=lines, foreign=foreign, uid=uid)


def test_v3_a_a_line_without_its_body_carrying_another_workspaces_signature_counts_for_no_signer(setup, capsys,
                                                                                               genuine_export):
    """Scenario A: one line added, a reopening of the opened decision with no body and the signature object of the
    owner's answer in another workspace. It is held to no statement: verify --shared says it carries a signature
    that verifies with the enrolled passkey's key and that what it signs is not shown, and counts it as no one's."""
    found = genuine_export
    forged = header_only(found.lines[-1]["header"], kind="reopen", uid=found.uid, visibility="closed",
                         signature=found.foreign["header"]["signature"])
    edited = written(setup.tmp / "edited-a.jsonl", [*found.lines, forged])
    seq = forged["header"]["seq"]
    code, out = verified(capsys, "--shared", str(edited), "--events")
    line = next(one for one in out.splitlines() if one.strip().startswith(f"{seq} "))
    assert "carries a signature that verifies with the enrolled passkey's key" in line and "is not shown" in line
    assert "signed by" not in line and "(the enrolled passkey)" not in line
    code, out = verified(capsys, "--shared", str(edited), "--signer", whole_key(found.owner))
    assert f"seq {seq} reopen" not in out and "counted as the enrolled passkey's" in out


def test_v3_b_a_header_of_the_files_own_last_signed_event_rewritten_reads_as_no_ones(setup, capsys, genuine_export):
    """Scenario B: the export's own last event, the owner's signed comment on a closed decision, given kind reopen
    and the opened decision's uid: it carries a signature, and what it signs is not shown."""
    found = genuine_export
    last = json.loads(json.dumps(found.lines[-1]))
    assert last["header"]["kind"] == "comment" and "body" not in last
    last["header"].update(kind="reopen", uid=found.uid, at="2026-12-10T09:00:00Z")
    edited = written(setup.tmp / "edited-b.jsonl", [*found.lines[:-1], last])
    code, out = verified(capsys, "--shared", str(edited), "--events")
    line = next(one for one in out.splitlines() if one.strip().startswith(f"{last['header']['seq']} "))
    assert "is not shown" in line and "(the enrolled passkey)" not in line


def test_v3_c_a_header_saying_open_is_not_named_withheld_on_its_own_word(setup, capsys, genuine_export):
    """Scenario C: the same header-only line saying open was named withheld, as if the owner had shared an answer
    whose body was taken out; a signed event without its body vouches for nothing."""
    found = genuine_export
    opened = header_only(found.lines[-1]["header"], kind="answer", uid=found.uid, visibility="open",
                         signature=found.foreign["header"]["signature"])
    code, out = verified(capsys, "--shared", str(written(setup.tmp / "edited-c.jsonl", [*found.lines, opened])))
    assert code == 0 and "(withheld): 0" in out


def test_v3_an_opening_without_its_body_vouches_for_nothing_not_even_the_answer_signed_with_it(setup, capsys,
                                                                                               one_asked):
    """An opening of the enrolled passkey that comes without its body vouches for nothing, not even the answer
    signed with the same statement: an export that keeps that answer's body while the opening's is dropped fails
    (body_not_vouched), though the person accepted the ask the file does not show."""
    owner, uid = one_asked
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys)
    assert code == 0
    lines = [json.loads(line) for line in text.splitlines()]
    asked = next(line for line in lines if line["header"]["kind"] == "ask" and line["header"]["uid"] == uid)
    opening = next(line for line in lines if line["header"]["kind"] == "reveal")
    answer = next(line for line in lines if line["header"]["kind"] == "answer")
    assert "body" in answer and answer["header"]["signature"] == opening["header"]["signature"]
    for line in (asked, opening):
        del line["body"], line["salt"]
    path = written(setup.tmp / "no-opening.jsonl", lines)
    code, out = verified(capsys, "--shared", str(path), "--accept-unshown", str(asked["header"]["seq"]))
    assert code == 1 and f"failure at seq {answer['header']['seq']}: body_not_vouched" in out


def test_v3_d_a_body_on_an_event_of_no_decision_other_than_a_log_event_fails_the_file(setup, capsys, genuine_export):
    """Scenario D: one line of a kind this reader does not know, with no decision, whose body holds a closed
    decision's question, passed with integrity ok; only spec, signer and origin events share a body without one."""
    found = genuine_export
    note = forge(found.lines[-1]["header"], kind="note", uid=None, visibility="open", body={"text": SECRET})
    code, out = verified(capsys, "--shared", str(written(setup.tmp / "edited-d.jsonl", [*found.lines, note])))
    assert code == 1 and f"failure at seq {note['header']['seq']}: body_not_vouched" in out


def test_v3_controls_a_body_or_the_log_itself_holds_such_a_line_to_its_statement(setup, capsys, genuine_export):
    found = genuine_export
    with_body = forge(found.lines[-1]["header"], kind="reopen", uid=found.uid, visibility="closed",
                      signature=found.foreign["header"]["signature"],
                      body={"statement": found.foreign["body"]["statement"], "item": found.foreign["body"]["item"]},
                      at=found.foreign["header"]["at"])
    code, out = verified(capsys, "--shared", str(written(setup.tmp / "edited-e.jsonl", [*found.lines, with_body])))
    assert code == 1 and "statement_mismatch" in out
    append_lines(setup.project, [header_only(lines_of(setup.project)[-1]["header"], kind="reopen", uid=found.uid,
                                             visibility="closed", signature=found.foreign["header"]["signature"])])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "body_missing" in out


ADDENDUM_HASH = "sha256:" + "a" * 64


def newer_version(monkeypatch):
    """The same code as a later release that pins addendum 0001: what the review played as the newer version."""
    from src.decisions import spec
    from src.decisions import store as store_module
    monkeypatch.setitem(spec.ADDENDA, "0001", ADDENDUM_HASH)
    store_module.CACHE._entries.clear()


def this_version(monkeypatch):
    from src.decisions import spec
    from src.decisions import store as store_module
    monkeypatch.delitem(spec.ADDENDA, "0001", raising=False)
    store_module.CACHE._entries.clear()


def introduce(setup, *events) -> list[dict]:
    """One write of a newer writer: the spec event of addendum 0001 when no write that applied introduced it, then
    ``events``."""
    found = lines_of(setup.project)
    last = found[-1]["header"]
    need = "0001" not in store_of(setup).state().addenda
    total, batch, out = len(events) + need, last["seq"] + 1, []
    if need:
        out.append(forge(last, kind="spec", uid=None, visibility="open", batch=batch, of=total,
                         body={"addendum": "0001", "hash": ADDENDUM_HASH}))
        last = out[-1]["header"]
    for event in events:
        out.append(forge(last, batch=batch, of=total, **event))
        last = out[-1]["header"]
    append_lines(setup.project, out)
    return out


def test_v4_a_a_newer_versions_honest_export_of_its_own_ask_needs_a_newer_reader_here(setup, capsys, monkeypatch,
                                                                                       one_asked):
    """Part 3a: a session on the newer version asks with ext of addendum 0001, the owner opens it in the newer page,
    and the newer version's export verifies there. This version cannot show that ask whole: round 3 failed the file
    with body_not_vouched, the reason for an edited file; now it names the body, vouches for nothing of that decision
    and answers with a status of its own, 3."""
    owner, _ = one_asked
    newer_version(monkeypatch)
    store_of(setup).apply([{**ask("dated", question="A question with a deadline?"),
                            "ext": {"0001/deadline": "2027-01-31"}}], origin="agent")
    asked = lines_of(setup.project)[-1]
    assert asked["header"]["uses"] == ["0001"]
    page_act(setup, owner, "dated", "reveal")
    code, _ = exported(setup, capsys, "newer.jsonl")
    path = setup.tmp / "newer.jsonl"
    assert code == 0 and verified(capsys, "--shared", str(path))[0] == 0
    this_version(monkeypatch)
    code, out = verified(capsys, "--shared", str(path))
    assert code == 3 and "body_not_vouched" not in out and "failure" not in out
    assert f"seq {asked['header']['seq']} (ask) of decision {asked['header']['uid'][:12]}: needs_newer_reader" in out
    assert "integrity: not established here" in out


def test_v4_b_a_decision_a_later_critical_event_marks_needs_a_newer_reader_for_the_export_too(setup, capsys,
                                                                                               monkeypatch, one_asked):
    """Part 3b: the owner opened a decision with this version; a critical event of addendum 0001 follows on it. The
    newer version's export verifies there; this version failed it at the first ask, a core event it had shared
    itself, and now names the decision's bodies as a newer reader's to vouch for (status 3)."""
    owner, uid = one_asked
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    assert exported(setup, capsys, "before.jsonl")[0] == 0
    introduce(setup, dict(kind="escalate", uid=uid, visibility="closed", uses=["0001"], extra={"critical": True},
                          body={"to": "board"}))
    newer_version(monkeypatch)
    code, _ = exported(setup, capsys, "after.jsonl", "--include-unvouched", listed_tokens(setup))
    path = setup.tmp / "after.jsonl"
    assert code == 0 and verified(capsys, "--shared", str(path))[0] == 0
    this_version(monkeypatch)
    code, out = verified(capsys, "--shared", str(path))
    first = lines_of(setup.project)[1]["header"]
    assert code == 3 and "body_not_vouched" not in out
    assert f"seq {first['seq']} (ask) of decision {uid[:12]}: needs_newer_reader" in out


def test_v5_a_critical_ask_creates_no_decision_for_any_reader_and_a_key_stays_one_decisions(setup, capsys,
                                                                                            monkeypatch, one_asked):
    """Part 2: the newer version created plan.q3 with a critical ask, which this version could not hold; a session
    here then asked a second decision under that key and the owner's next signature broke the log for the newer
    version. Now the critical ask creates nothing for any reader, the key stays free for both, and the owner's next
    signature is accepted by both."""
    owner, _ = one_asked
    page_act(setup, owner, "one", "comment", text="the owner's passkey signs in this log")
    created = "9" * 32
    introduce(setup, dict(kind="ask", uid=created, visibility="closed", uses=["0001"], extra={"critical": True},
                          body={"key": "plan.q3", "fields": {"title": "Q3 plan", "question": "Approve the Q3 plan?"},
                                "ext": {"0001/deadline": "2027-01-31"}}))
    for version in (newer_version, this_version):
        version(monkeypatch)
        state = daemon_state_of(setup)
        assert state.ok and state.get("plan.q3") is None and created not in state.newer
        assert [item["reason"] for item in state.skipped] == ["unknown_decision"]
    asked = store_of(setup).apply([ask("plan.q3")], origin="agent")["results"][0]
    assert asked["change"] == "created" and asked["id"] != created
    page_act(setup, owner, "plan.q3", "answer", option="a")
    for version in (newer_version, this_version):
        version(monkeypatch)
        state = daemon_state_of(setup)
        assert state.ok and state.get("plan.q3").status == "answered" and state.get("plan.q3").id == asked["id"]
        assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    newer_version(monkeypatch)
    assert store_of(setup).apply([ask("fourth")], origin="agent")["status"] == "applied"
    this_version(monkeypatch)
    # A newer writer that keeps the core creates with an ask every reader applies, and adds what it needs with a later
    # event of the same write: this version holds the key, so a session here cannot ask a second decision under it.
    added = introduce(setup, dict(kind="ask", uid="8" * 32, visibility="closed", uses=["0001"],
                                  body={"key": "plan.q4", "fields": {"title": "Q4 plan", "question": "Approve it?"},
                                        "ext": {"0001/deadline": "2027-04-30"}}),
                      dict(kind="ask", uid="8" * 32, visibility="closed", uses=["0001"], extra={"critical": True},
                           body={"key": "plan.q4", "fields": {"context": "Changed as only 0001 folds it."}}))
    state = daemon_state_of(setup)
    assert state.ok, state.integrity
    assert state.get("plan.q4").id == added[-1]["header"]["uid"] and "8" * 32 in state.newer
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("plan.q4")], origin="agent")
    assert raised.value.code == "needs_newer_reader"


def test_v5_an_event_of_an_unknown_kind_or_a_critical_one_names_no_decision_into_being(setup, one_asked):
    """Every reader of every version: neither a critical event nor one of a kind this reader does not know, naming a
    decision no earlier event created, applies; a critical event on an existing decision with no addendum changes
    nothing (V10 g)."""
    owner, uid = one_asked
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="annotate", uid="7" * 32, visibility="closed", body={"note": "x"})])
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid="6" * 32, visibility="closed", extra={"critical": True},
                                       body={"key": "made", "fields": {"title": "T", "question": "Q?"}})])
    state = store_of(setup).state()
    assert state.ok and state.get("made") is None and "7" * 32 not in state.newer
    assert [item["reason"] for item in state.skipped] == ["unknown_decision", "unknown_decision"]


def test_v5_the_ask_that_creates_a_decision_holds_its_key_fields_and_ext_only_whatever_uses_says(setup, one_asked):
    """The ask that creates a decision is one every reader applies, so an addendum adds to it only in ext: one that
    names an addendum this reader lacks and holds a member of its own does not apply, and no reader holds a
    decision under its key that this one does not."""
    owner, uid = one_asked
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2, body=ADDENDUM_0001["body"])
    made = forge(introduced["header"], kind="ask", uid="6" * 32, visibility="closed", batch=introduced["header"]["seq"],
                 of=2, uses=["0001"], body={"key": "made", "fields": {"title": "T", "question": "Q?"}, "memo": "x"})
    append_lines(setup.project, [introduced, made])
    state = store_of(setup).state()
    assert state.ok and state.get("made") is None and "6" * 32 not in state.newer
    assert [item["reason"] for item in state.skipped] == ["refused"]


def test_v6_a_signer_event_of_a_write_that_did_not_apply_comes_without_its_body_and_the_export_verifies(setup, capsys):
    """The review's s09: before the owner signs in a workspace, a process appends the owner's signer event exactly as
    enrolled beside a withdrawal of no decision; the write does not apply, and the owner's next answer writes the
    signer event again. The export carried both bodies and failed verify --shared (a key has one signer event); now
    the first comes without its body and counts for nothing there."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    record = json.loads((setup.service.directory / "decision_signers.json").read_text())["signers"][0]
    last = lines_of(setup.project)[-1]["header"]
    copied = forge(last, kind="signer", uid=None, visibility="open", of=2,
                   body={"key_id": record["key_id"], "public_key": record["public_key_spki"], "label": record["label"],
                         "created_at": record["created_at"], "alg": "ES256", "origin": record["origins"][0]["origin"]})
    refused = forge(copied["header"], kind="withdraw", uid="0" * 32, visibility="closed", batch=copied["header"]["seq"],
                    of=2, body={"reason": ""})
    append_lines(setup.project, [copied, refused])
    state = store_of(setup).state()
    assert state.ok and not state.signers and [item["reason"] for item in state.skipped] == ["unknown_decision"]
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    code, _ = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "shared.jsonl"),
                      "--include-unvouched", listed_tokens(setup))
    assert code == 0
    found = [json.loads(line) for line in (setup.tmp / "shared.jsonl").read_text(encoding="utf-8").splitlines()]
    signers = [line for line in found if line["header"]["kind"] == "signer"]
    assert ["body" in line for line in signers] == [False, True]
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0
    code, out = verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"), "--signer", whole_key(owner), "--label",
                         "owner")
    assert code == 0 and "integrity: ok" in out


def test_v6_an_origin_event_of_a_write_that_did_not_apply_comes_without_its_body(setup, capsys):
    """The origin variant the review read: the owner's origin event, copied from the signer file after a port move,
    in a write that does not apply; the owner's next signature at that origin writes it again. The export holds the
    second one's body only, and verifies."""
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    setup.service.port = 8766
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    setup.ui.add_origin({"signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    proof = json.loads((setup.service.directory / "decision_signers.json").read_text())["signers"][0]["origins"][1]
    last = lines_of(setup.project)[-1]["header"]
    copied = forge(last, kind="origin", uid=None, visibility="open", of=2, signature=proof["signature"],
                   body={"key_id": owner.key_id, "origin": proof["origin"], "statement": proof["statement"]})
    refused = forge(copied["header"], kind="withdraw", uid="0" * 32, visibility="closed", batch=copied["header"]["seq"],
                    of=2, body={"reason": ""})
    append_lines(setup.project, [copied, refused])
    card = card_of(setup.ui.listing("all"), "two")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", "reveal": True,
            **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    assert [line["header"]["kind"] for line in lines_of(setup.project)].count("origin") == 2
    assert store_of(setup).state().ok
    code, _ = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "shared.jsonl"),
                      "--include-unvouched", listed_tokens(setup))
    assert code == 0
    found = [json.loads(line) for line in (setup.tmp / "shared.jsonl").read_text(encoding="utf-8").splitlines()]
    assert ["body" in line for line in found if line["header"]["kind"] == "origin"] == [False, True]
    code, out = verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"), "--events")
    assert code == 0 and "counts for nothing here" in out


def test_v6_a_spec_event_of_a_write_that_did_not_apply_comes_without_its_body(setup, capsys):
    """The spec variant the review read: addendum 0042 named with one hash in a write that does not apply, then
    introduced with another by a write that applies. Both bodies in an export failed it (addendum_conflict); the first
    now comes without its body and counts for nothing there."""
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    first = forge(last, kind="spec", uid=None, visibility="open", of=2, body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
    refused = forge(first["header"], kind="withdraw", uid="0" * 32, visibility="closed", batch=first["header"]["seq"],
                    of=2, body={"reason": ""})
    append_lines(setup.project, [first, refused])
    last = lines_of(setup.project)[-1]["header"]
    again = forge(last, kind="spec", uid=None, visibility="open", of=2, body={"addendum": "0042", "hash": "sha256:" + "2" * 64})
    revised = forge(again["header"], kind="ask", uid=uid, visibility="closed", batch=again["header"]["seq"], of=2,
                    uses=["0042"], body={"key": "one", "fields": {"context": "more"}, "ext": {"0042/x": 1}})
    append_lines(setup.project, [again, revised])
    state = store_of(setup).state()
    assert state.ok and state.addenda["0042"] == "sha256:" + "2" * 64
    code, _ = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "shared.jsonl"),
                      "--include-unvouched", listed_tokens(setup))
    assert code == 0
    found = [json.loads(line) for line in (setup.tmp / "shared.jsonl").read_text(encoding="utf-8").splitlines()]
    assert ["body" in line for line in found if line["header"]["kind"] == "spec"] == [True, False, True]
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0


# The other process of the review's s04: a process of the same user that only reads and locks files. It polls the log's
# own lock; when a writer holds it, it takes the lock of the daemon's memory of heads, says so, and keeps it until the
# writer has left the log, then cuts the log back to the size it had before that write and lets both locks go.
HEAD_NOTE_RACER = r"""
import fcntl, json, os, sys, time
log_path, heads_lock_path, ready_path, holding_path, done_path = sys.argv[1:6]
log = os.open(log_path, os.O_RDWR)
heads = os.open(heads_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
size_before = os.fstat(log).st_size
open(ready_path, "w").write("ready")
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    try:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        break
    fcntl.flock(log, fcntl.LOCK_UN)
    time.sleep(0.0002)
else:
    open(done_path, "w").write(json.dumps({"saw_a_writer": False}))
    sys.exit(0)
fcntl.flock(heads, fcntl.LOCK_EX)
open(holding_path, "w").write("holding")  # it saw the writer's lock and holds the memory's: the writer may go on
fcntl.flock(log, fcntl.LOCK_EX)
size_after = os.fstat(log).st_size
os.ftruncate(log, size_before)
fcntl.flock(log, fcntl.LOCK_UN)
fcntl.flock(heads, fcntl.LOCK_UN)
open(done_path, "w").write(json.dumps({"saw_a_writer": True, "cut": size_after - size_before}))
"""


@pytest.mark.skipif(os.name == "nt", reason="the racer uses flock")
def test_v7_a_write_whose_head_cannot_be_noted_is_refused_or_its_cut_warned_with_a_second_process(setup, monkeypatch):
    """The review's s04, five rounds: while the owner's signed answer is written, another process takes the memory's
    lock for the moment of the note and cuts the write off once the writer has left. Round 3 let the write stand
    un-noted, and the cut stayed silent in 5 rounds of 5; now the memory's lock is taken before the append and held
    through the note, so each round is refused (memory_unavailable, nothing appended) or the cut is warned. The
    writer waits, holding the log's lock, until the other process says it saw that lock and holds the memory's (T11 of
    the second bot review of PR 935: a racer that missed a short write between two looks made the round fail), so
    the round plays the interleaving of s04 every time, and is refused."""
    import contextlib
    import subprocess
    import sys
    pause: dict = {"holding": None, "racer": None, "failed": None}
    real_locked = DecisionStore._locked

    @contextlib.contextmanager
    def paused(self, handle):
        with real_locked(self, handle):
            holding, racer = pause["holding"], pause["racer"]
            pause["holding"] = None
            started = time.monotonic()
            while holding is not None and not holding.exists():  # the writer holds the log's lock and waits
                if racer.poll() is not None or time.monotonic() - started > 30:
                    pause["failed"] = "the racer exited" if racer.poll() is not None else "the racer did not hold the lock"
                    break
                time.sleep(0.001)
            yield

    monkeypatch.setattr(DecisionStore, "_locked", paused)
    store_of(setup).apply([ask(f"one{index}") for index in range(5)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one0", "comment", text="the owner's passkey signs in this log")
    log = setup.project / "data" / "decisions" / "decisions.jsonl"
    heads_lock = setup.service.directory / "decision_heads.json.lock"
    outcomes = []
    for index in range(5):
        listed(setup)  # the tab's read: the daemon remembers the head
        card = card_of(setup.ui.listing("all"), f"one{index}")
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "b", **shown(card)}
        given = setup.ui.sign_challenge(dict(body), SESSION)
        ready, holding, done = setup.tmp / f"ready{index}", setup.tmp / f"holding{index}", setup.tmp / f"done{index}"
        racer = subprocess.Popen([sys.executable, "-c", HEAD_NOTE_RACER, str(log), str(heads_lock), str(ready),
                                  str(holding), str(done)])
        try:
            started = time.monotonic()
            while not ready.exists():  # the racer writes ready once it holds both locks
                exited = racer.poll() is not None
                if exited or time.monotonic() - started > 30:
                    pytest.fail("the racer exited before it held the locks" if exited
                                else "the racer did not hold the locks within 30 seconds")
                time.sleep(0.001)
            before = log.read_bytes()
            pause.update(holding=holding, racer=racer)
            try:
                answered = setup.ui.act({**body, "signed": owner.assertion(given)}, SESSION)
            except StoreError as error:
                answered = {"refused": error.code}
            if pause["failed"] is not None:
                pytest.fail(pause["failed"])
            racer.wait(timeout=40)
        finally:  # every way out of the round reaps the racer: a failure, another error from the act, a time-out
            if racer.poll() is None:
                racer.kill()
            racer.wait(timeout=10)
        assert json.loads(done.read_text())["saw_a_writer"] is True
        if "refused" in answered:
            assert answered["refused"] == "memory_unavailable" and log.read_bytes() == before
            outcomes.append("refused")
        else:
            # The write stood: only the daemon's memory, read after the cut, can still tell (the act's own answer is
            # gone with the page that read it). Round 3 answered memory_unavailable there and remembered nothing.
            warning = listed(setup)["head_warning"]
            outcomes.append("warned" if warning is not None and warning["reason"] == "head_lost" else "silent")
            if warning is not None and warning["reason"] == "head_lost":
                setup.ui.heads.accept(setup.workspace, {"seq": warning["seq"], "hash": warning["hash"]},
                                      store_of(setup).state())
    assert outcomes == ["refused"] * 5, outcomes


def test_v7_a_write_refused_while_the_memorys_lock_is_held_appends_nothing(setup):
    """The same without a race: while another holder keeps the memory's lock, a write of the routes and one of
    decision_update are refused with memory_unavailable before anything is appended."""
    from src import server
    from src.file_lock import file_lock
    store_of(setup).apply([ask("one")], origin="agent")
    setup.ui.listing("all")
    card = card_of(setup.ui.listing("all"), "one")
    kept = lines_of(setup.project)
    with file_lock(setup.service.directory / "decision_heads.json.lock"):
        with pytest.raises(StoreError) as raised:
            setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "x",
                          **shown(card)}, SESSION)
        assert raised.value.code == "memory_unavailable"
        store = server._decision_store(setup.project)
        with pytest.raises(StoreError) as raised:
            store.apply([ask("two")], origin="agent", memory=server._decision_memory(store))
        assert raised.value.code == "memory_unavailable"
    assert lines_of(setup.project) == kept


def run_within(call, seconds: float = 5.0):
    """What a call answers or raises within ``seconds``; a call that gives no answer fails the test instead of
    hanging it (its thread is left behind)."""
    import threading
    box: dict = {}

    def work():
        try:
            box["answer"] = call()
        except BaseException as error:  # noqa: BLE001 - what escapes is the point
            box["raised"] = error

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the call gave no answer: a state file stalled it"
    if "raised" in box:
        raise box["raised"]
    return box["answer"]


def unblock(path: Path) -> None:
    """Let go the readers a FIFO holds, as many times as readers may wait."""
    for _ in range(8):
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            return


def verify_command(setup) -> dict:
    """The verify command as a process of its own: its exit code, whether it printed a traceback, and its lines."""
    import subprocess
    import sys
    done = subprocess.run([sys.executable, "-m", "src.decisions", "verify", "--workspace", str(setup.project)],
                          env={**os.environ, "AGENTS_SERVICE_DIR": str(setup.service.directory)}, capture_output=True,
                          text=True, timeout=20, cwd=str(ROOT))
    return {"exit": done.returncode, "traceback": "Traceback" in done.stderr, "out": done.stdout + done.stderr}


V8_WHY = {"link": "is not a regular file", "fifo": "is not a regular file", "deep": "nests deeper than",
          "large": "is larger than"}


@pytest.mark.skipif(os.name == "nt", reason="FIFOs and dangling links of POSIX")
@pytest.mark.parametrize("form", ["heads_link", "heads_fifo", "heads_deep", "heads_large", "lineage_fifo",
                                  "lineage_deep", "lineage_large"])
def test_v8_a_state_file_as_a_link_a_fifo_a_deep_or_a_large_file_is_a_visible_warning_never_a_stall(setup, form):
    """The review's s05, its five forms: decision_heads.json or workspace-lineage.json as a link that leads nowhere,
    a FIFO, or 100,000 opening brackets; and, for the bound of size, a file of JSON that would parse but is larger
    than its bound. Each reader and writer answers: the head memory says memory_unavailable and a write is refused
    before its append; the lineage gives no earlier id and says so; each says why; verify prints no traceback."""
    from src import server
    from src.daemon import workspaces
    from src.decisions import heads as heads_module
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    setup.ui.listing("all")
    card = card_of(setup.ui.listing("all"), "two")
    name = "decision_heads.json" if form.startswith("heads") else "workspace-lineage.json"
    path = setup.service.directory / name
    if path.exists():
        path.unlink()
    if form.endswith("link"):
        path.symlink_to(setup.tmp / "nowhere.json")
    elif form.endswith("fifo"):
        os.mkfifo(path)
    elif form.endswith("large"):
        limit = heads_module.FILE_MAX_BYTES if form.startswith("heads") else workspaces.LINEAGE_MAX_BYTES
        path.write_text(json.dumps({"v": heads_module.VERSION, "heads": {}, "pad": "x" * limit}
                                   if form.startswith("heads") else {"pad": "x" * limit}))
    else:
        path.write_text("[" * 100_000)
    heads = form.startswith("heads")
    why = V8_WHY[form.split("_")[1]]
    try:
        entry = run_within(lambda: listed(setup))
        assert entry.get("unreadable") is not True and entry["integrity"] == {"ok": True}
        if heads:
            assert entry["head_warning"]["reason"] == "memory_unavailable" and why in entry["head_warning"]["error"]
        else:
            assert entry["lineage_warning"].startswith("workspace-lineage.json cannot be read")
            assert why in entry["lineage_warning"]
        assert run_within(lambda: setup.ui.one(setup.workspace, card["id"]))["decision"]["key"] == "two"
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
        if heads:
            with pytest.raises(StoreError) as raised:
                run_within(lambda: setup.ui.sign_challenge(dict(body), SESSION))
            assert raised.value.code == "head_warning"
        else:
            assert run_within(lambda: setup.ui.sign_challenge(dict(body), SESSION))["challenge"]
        kept = lines_of(setup.project)
        store = server._decision_store(setup.project)
        if heads:
            with pytest.raises(StoreError) as raised:
                run_within(lambda: store.apply([ask("three")], origin="agent", memory=server._decision_memory(store)))
            assert raised.value.code == "memory_unavailable" and lines_of(setup.project) == kept
        else:
            run_within(lambda: store.apply([ask("three")], origin="agent", memory=server._decision_memory(store)))
            assert len(lines_of(setup.project)) == len(kept) + 1
        view = run_within(lambda: server._decision_read(server._decision_store(setup.project), None, "all", None, None,
                                                       10))
        if heads:
            assert view["head_warning"]["reason"] == "memory_unavailable"
        else:
            assert view["lineage_note"].startswith("workspace-lineage.json cannot be read")
        done = verify_command(setup)
        assert done["exit"] == 0 and not done["traceback"]
        assert ("head warning: the daemon's memory" if heads else "workspace lineage: workspace-lineage.json") in done["out"]
    finally:
        if form.endswith("fifo"):
            unblock(path)


@pytest.mark.skipif(os.name == "nt", reason="FIFOs of POSIX")
def test_v8_b2_a_fifo_head_memory_met_first_by_a_write_refuses_it_and_keeps_no_lock(setup):
    """Form b2: decision_heads.json a FIFO and the first call after it a write. Round 3's write never answered, its
    event was appended and it kept the log's lock (the next write store_busy); now each write is refused at once."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    setup.ui.listing("all")
    path = setup.service.directory / "decision_heads.json"
    path.unlink()
    os.mkfifo(path)
    try:
        kept = lines_of(setup.project)
        store = server._decision_store(setup.project)
        for key in ("two", "three"):
            with pytest.raises(StoreError) as raised:
                run_within(lambda key=key: store.apply([ask(key)], origin="agent", memory=server._decision_memory(store)))
            assert raised.value.code == "memory_unavailable"
        assert lines_of(setup.project) == kept
        assert run_within(lambda: listed(setup))["head_warning"]["reason"] == "memory_unavailable"
    finally:
        unblock(path)


@pytest.mark.skipif(os.name == "nt", reason="FIFOs of POSIX")
def test_v8_a_fifo_put_in_a_state_files_place_after_its_check_is_opened_without_waiting(tmp_path, monkeypatch):
    """A FIFO that takes a state file's place between the check of its kind and its opening (lstat still answers for
    the regular file that stood there): the opening does not wait for a writer, and the file is refused, never read."""
    from src.daemon import state
    stood = tmp_path / "stood.json"
    stood.write_text("{}")
    path = tmp_path / "decision_heads.json"
    os.mkfifo(path)
    real = os.lstat
    monkeypatch.setattr(state.os, "lstat",
                        lambda where, *args, **kwargs: real(stood) if str(where) == str(path) else real(where, *args,
                                                                                                         **kwargs))
    try:
        with pytest.raises(state.StateFileError):
            run_within(lambda: state.read_state_json(path, limit=1024, depth=4))
    finally:
        unblock(path)


def test_v8_the_command_line_answers_an_error_nothing_names_with_one_line_never_a_traceback(setup, capsys,
                                                                                            monkeypatch):
    """Whatever a reader raises that no handler names (here a RecursionError), the command answers with one line,
    reader_error and the error's type, and exits 1: it never prints a traceback."""
    store_of(setup).apply([ask("one")], origin="agent")

    def broken(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(cli, "verify_workspace", broken)
    assert cli.main(["verify", "--workspace", str(setup.project)]) == 1
    said = capsys.readouterr()
    assert "Traceback" not in said.err and said.out == ""
    assert said.err == "error: reader_error: this command could not finish (RecursionError)\n"


def test_v9_a_an_item_accepted_by_its_seq_and_header_hash_is_refused_once_its_line_changed(setup, capsys):
    """The review's s08 A: the person reads the list (a spec event of an addendum this version does not pin) and runs
    the export naming its seq; between the two, a process rewrites that line into a signer event of a key of its own
    whose label is a closed decision's question. --include-unvouched takes the seq and the start of the header's hash
    the list prints, so the export refuses the changed line (content_changed) and writes nothing."""
    store_of(setup).apply([ask("plan.secret", question=SECRET), ask("public.note")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
    base = lines_of(setup.project)
    harmless = forge(base[-1]["header"], kind="spec", uid=None, visibility="open",
                     body={"addendum": "0042", "hash": "sha256:" + "1" * 64})
    append_lines(setup.project, [harmless])
    code, out = verified(capsys, "--workspace", str(setup.project))
    token = token_of(harmless)
    assert f"seq {harmless['header']['seq']} ({token}): a spec event" in out
    write_lines(setup.project, [*base, rogue_signer(base[-1]["header"], Authenticator(counter=False), label=SECRET)])
    out = setup.tmp / "shared.jsonl"
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                         "--include-unvouched", token)
    assert code == 1 and "content_changed" in said and not out.exists()
    # A seq alone is no longer taken: the list names what it accepts.
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                         "--include-unvouched", str(harmless["header"]["seq"]))
    assert code == 1 and "invalid_request" in said and not out.exists()


def test_v9_c_a_signer_event_of_another_key_says_how_many_events_it_signed(setup, capsys):
    """The review's s08 C: a comment signed by another key whose client data carries a closed question forty times;
    the list named only that key's signer event. Its line now says how many events that key signed, whose signature
    material the export then carries."""
    store_of(setup).apply([ask("plan.secret", question=SECRET), ask("public.note")], origin="agent")
    owner, rogue = Authenticator(counter=False), Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "public.note", "answer", option="a", reveal=True)
    state = store_of(setup).state()
    decision = state.get("public.note")
    item = statements.item(decision, payload={"comment": {"text": "ok"}})
    statement = statements.build("comment", setup.workspace, [item], state.head, "2026-12-09T12:00:00Z")
    client = json.dumps({"type": "webauthn.get", "challenge": b64url_encode(statements.challenge(statement)),
                         "origin": ORIGIN, "crossOrigin": False, "note": SECRET * 40}, separators=(",", ":")).encode()
    auth = rogue.authenticator_data()
    signature = {"key_id": rogue.key_id, "alg": "ES256", "authenticator_data": b64url_encode(auth),
                 "client_data_json": b64url_encode(client),
                 "signature": b64url_encode(rogue.sign(auth + hashlib.sha256(client).digest()))}
    last = lines_of(setup.project)[-1]["header"]
    signer = rogue_signer(last, rogue, label="laptop", of=2)
    comment = forge(signer["header"], kind="comment", uid=decision.id, visibility="closed", signature=signature,
                    batch=signer["header"]["seq"], of=2, body={"text": "ok", "statement": statement, "item": item})
    append_lines(setup.project, [signer, comment])
    assert store_of(setup).state().ok
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert ("which signed 1 event of this log whose signature material (client data and authenticator data) the "
            "export then carries") in out
    assert "which signed 1 event" in listed(setup)["unvouched"][0]["text"]


def test_v9_verify_shared_says_when_it_holds_a_files_statements_to_no_workspace(setup, capsys):
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    assert exported(setup, capsys)[0] == 0
    code, out = verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))
    assert code == 0 and "workspace: none known, so no statement of the file was held to a workspace" in out
    code, out = verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"), "--workspace-id", setup.workspace)
    assert code == 0 and f"workspace: {setup.workspace}" in out


def test_v9_b_c_the_guide_measures_the_salt_and_another_keys_signature_material():
    guide = " ".join((ROOT / "docs" / "decisions.md").read_text(encoding="utf-8").split())
    assert "the salt of a shared body, 32 bytes its writer chooses" in guide
    assert "the client data and the authenticator data of a signature another key made" in guide


CORE = ROOT / "docs" / "decisions-spec" / "0000-core.md"


def core_says(*sentences: str) -> None:
    """The core states each sentence, whatever its line breaks."""
    text = " ".join(CORE.read_text(encoding="utf-8").split())
    for sentence in sentences:
        assert " ".join(sentence.split()) in text, sentence


def test_v10_a_an_answers_expected_is_present_only_when_given_and_never_empty(setup):
    """Point a: the reference refuses an answer whose expected is the empty text, which the core's table took; the
    core now says that expected is present only when given and has a character, and the route omits an empty
    expected box instead of writing an event that does not apply."""
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="answer", uid=uid, visibility="closed",
                                       body={"option": "a", "text": "", "by": "ui", "expected": ""})])
    assert [item["reason"] for item in store_of(setup).state().skipped] == ["refused"]
    card = card_of(setup.ui.listing("all"), "two")
    setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", "expected": "  ",
                  **shown(card)}, SESSION)
    answer = lines_of(setup.project)[-1]
    assert answer["header"]["kind"] == "answer" and "expected" not in answer["body"]
    assert store_of(setup).get("two").status == "answered"
    core_says("| `answer.expected` | text, required when present, on an answer `by: ui` only, present only when given |",
              "`confidence`, `expected`, `review_at`: present only when given with an answer, `expected` then a text of "
              "at least one character")


def test_v10_b_closing_brackets_lower_the_nesting_count_below_zero_as_the_core_says(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    with (setup.project / "data" / "decisions" / "decisions.jsonl").open("ab") as handle:
        handle.write(("]" * 40 + "[" * 60 + "\n").encode())
    state = store_of(setup).state()
    assert state.ok and state.head["seq"] == 2  # a torn write: the count fell below zero and never rose above 32
    with (setup.project / "data" / "decisions" / "decisions.jsonl").open("ab") as handle:
        handle.write(("[" * 60 + "\n").encode())
    assert store_of(setup).state().integrity["reason"] == "not_canonical"
    core_says("an opening bracket (`[` or `{`) raises it by one and a closing bracket (`]` or `}`) lowers it by one, so "
              "it may fall below zero. When the count is above 32 at any point")


def nested_ext(levels: int) -> dict:
    value: object = "x"
    for _ in range(levels - 1):
        value = [value]
    return {"0042/n": value}


def test_v10_c_ext_goes_30_levels_deep_in_a_body_and_29_in_a_statement_or_an_item(setup, one_asked):
    """Point c: every place ext stands has a limit such that the line holding the deepest allowed ext stays within
    32 levels. A body's ext of 30 levels reads and 31 is refused at the writer; an item's and a statement's ext of 29
    levels read in a signed comment, and 30 are refused by their normaliser (the line would be 33 levels deep)."""
    from src.decisions.canonical import nesting
    owner, uid = one_asked
    store_of(setup).apply([{**ask("deep"), "ext": nested_ext(30)}], origin="agent")
    assert nesting(json.dumps(lines_of(setup.project)[-1])) == 32 and store_of(setup).state().ok
    with pytest.raises(StoreError):
        store_of(setup).apply([{**ask("deeper"), "ext": nested_ext(31)}], origin="agent")
    decision = store_of(setup).get("one")
    for place in ("item", "statement"):
        item = statements.item(decision, payload={"comment": {"text": "noted"}})
        if place == "item":
            item["ext"] = nested_ext(29)
        statement = statements.build("comment", setup.workspace, [item], store_of(setup).state().head,
                                     "2026-12-09T12:00:00Z", {"ext": nested_ext(29)} if place == "statement" else None)
        assert statements.well_formed(statement) and statements.item_closed(item, statement)
        deeper = {**item, "ext": nested_ext(30)} if place == "item" else item
        deeper_statement = {**statement, "ext": nested_ext(30)} if place == "statement" else statement
        assert not (statements.well_formed(deeper_statement) and statements.item_closed(deeper, deeper_statement))
        # A comment's body holds ext only beside an addendum it uses, introduced in the same write.
        prefix = [{"kind": "spec", "uid": None, "visibility": "open",
                   "body": {"addendum": "0042", "hash": "sha256:" + "b" * 64}}] if place == "item" else []
        newer_write(setup, owner, [("comment", uid, {"text": "noted", **({"ext": item["ext"]} if place == "item" else {})},
                                    item, {"uses": ["0042"]} if place == "item" else {})], kind="comment", items=[item],
                    extra={"ext": nested_ext(29)} if place == "statement" else None, prefix=prefix)
        line = lines_of(setup.project)[-1]
        assert nesting(json.dumps(line)) == 32, place
        state = store_of(setup).state()
        assert state.ok and line["header"]["seq"] in state.applied, place
        decision = state.get("one")
    # An origin statement stands where a decision statement does, in its event's body.
    origin = statements.build_origin(owner.key_id, "http://localhost:8766", "2026-12-09T12:00:00Z")
    assert statements.well_formed({**origin, "ext": nested_ext(29)})
    assert not statements.well_formed({**origin, "ext": nested_ext(30)})
    core_says("go at most 30 levels deep in a body and at most 29 in a statement or an item")


def test_v10_d_an_alg_this_reader_does_not_know_is_read_first_whatever_the_other_members(setup):
    """Point d: a signer event of another alg was signer_invalid, and a signature object of another alg with a
    member more signature_invalid, both read as a broken log; alg is read first now, and both need a newer reader."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner, other = Authenticator(counter=False), Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed")
    base = lines_of(setup.project)
    signer = rogue_signer(base[-1]["header"], other, label="second")
    signer["body"]["alg"] = "ES384"
    signer["body"]["public_key"] = "not a key"
    signer["header"]["body_commitment"] = commitment(signer["salt"], signer["body"])
    write_lines(setup.project, [*base, signer])
    assert store_of(setup).state().integrity["reason"] == "unknown_algorithm"
    for change in ({"alg": "EdDSA"}, {"alg": "EdDSA", "public_inputs": "AA"}):
        again = copy.deepcopy(base)
        again[-1]["header"]["signature"].update(change)
        write_lines(setup.project, rechain(again, len(again) - 1))
        assert store_of(setup).state().integrity["reason"] == "unknown_algorithm", change
    core_says("A reader reads a `signer` event's `alg` first: an `alg` it does not know stops the check "
              "(`unknown_algorithm`), whatever the other members are.",
              "A reader reads a signature object's `alg` first: an `alg` it does not know stops the check "
              "(`unknown_algorithm`), whatever the other members are.")


@pytest.mark.parametrize("order", [("signer", "answer"), ("answer", "signer")])
def test_v10_e_a_signer_event_counts_for_the_lines_after_it_in_its_own_write(setup, order):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    key = Authenticator(counter=False)
    last, batch, out = lines_of(setup.project)[-1]["header"], lines_of(setup.project)[-1]["header"]["seq"] + 1, []
    for kind in order:
        line = (forge(last, kind="signer", uid=None, visibility="open", batch=batch, of=2,
                      body={"key_id": key.key_id, "public_key": b64url_encode(key.spki), "label": "owner",
                            "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN})
                if kind == "signer" else forge(last, kind="answer", uid=uid, visibility="closed", batch=batch, of=2,
                                               body={"option": "a", "text": "", "by": "ui"}))
        out.append(line)
        last = line["header"]
    append_lines(setup.project, out)
    state = store_of(setup).state()
    assert state.ok
    if order[0] == "signer":  # the unsigned answer follows a signer event of its own write: neither counts
        assert [item["reason"] for item in state.skipped] == ["signature_required"] and not state.signers
    else:
        assert state.get("one").status == "answered" and key.key_id in state.signers
    core_says("A `signer`, `origin` or `spec` event counts for the lines after it, in its own write too, for every rule",
              "and then neither does its write, whose `signer` event counts for nothing")


@pytest.mark.parametrize("case", ["beside", "inside", "no_key"])
def test_v10_f_fields_hold_only_the_tables_fields_and_every_ask_holds_its_key(setup, case):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    introduced = forge(last, kind="spec", uid=None, visibility="open", of=2,
                       body={"addendum": "0042", "hash": "sha256:" + "b" * 64})
    body = {"beside": {"key": "one", "fields": {"context": "more"}, "deadline": "2027-01-31"},
            "inside": {"key": "one", "fields": {"context": "more", "deadline": "2027-01-31"}},
            "no_key": {"fields": {"context": "more"}}}[case]
    revised = forge(introduced["header"], kind="ask", uid=uid, visibility="closed", batch=introduced["header"]["seq"],
                    of=2, uses=["0042"], body=body)
    append_lines(setup.project, [introduced, revised])
    state = store_of(setup).state()
    assert state.ok and (state.get("one").revision == 2) == (case == "beside")
    core_says("An ask's `fields` holds only question fields of the table of The fold's rules, whatever its `uses` "
              "says; a member an addendum adds to an ask stands beside `key` and `fields`.",
              "`{key, fields, ext?}`: its decision's key, on every ask, and the question fields this ask sets")


def test_v10_g_critical_with_no_addendum_changes_nothing_and_a_url_refuses_only_the_quotation_mark(setup):
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid=uid, visibility="closed", extra={"critical": True},
                                       body={"key": "one", "fields": {"context": "flagged"}})])
    state = store_of(setup).state()
    assert state.ok and state.get("one").fields["context"] == "flagged" and uid not in state.newer
    store_of(setup).apply([ask("two", links=[{"label": "notes", "url": "https://example.com/it's"}])], origin="agent")
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("three", links=[{"label": "notes", "url": 'https://example.com/"x"'}])],
                              origin="agent")
    assert raised.value.code == "invalid_link"
    core_says("(absent means `false`), on any event: on one whose `uses` is empty it changes nothing but this, that a "
              "critical event never creates a decision",
              "quotation mark (U+0022), angle bracket (U+003C, U+003E) or backslash (U+005C); an apostrophe (U+0027) is "
              "taken.")


def test_x0_the_core_names_the_review_of_its_pull_request_as_the_last_change_and_is_frozen_after_it():
    """Round 5 froze the core after the fifth review, round 6 after the sixth, which showed three decisions only the
    core could make; the bot review of its pull request showed two more (the bytes of the workspace digest, and a reveal
    this reader cannot show whole naming nothing), so the core changed in place once more, for that review, and is
    frozen after it: its lines 10 to 12 say so, and spec.py pins the SHA-256 of its bytes."""
    from src.decisions import spec
    lines = CORE.read_text(encoding="utf-8").splitlines()
    head = " ".join(" ".join(lines[9:12]).split())
    assert "This core is frozen after the review of its pull request, the last change to its text" in head
    assert "through the fixes of its six security reviews and of that review, and it never changes again" in head
    assert "round 6" not in head and "fifth" not in head
    assert "sha256:" + hashlib.sha256(CORE.read_bytes()).hexdigest() == spec.ADDENDA["0000"]


# --- the fifth review: W1 to W4 ----------------------------------------------------------------------------
# Each scenario of the fifth review's proofs, played as the reviewer played it, against what the writers, the readers,
# the page and the command line do now.

WS_SECRET = "Lay off the team in Q3? " + SECRET


def white_bits(text: str, *, zero: str = " ", one: str = "\t") -> str:
    """One ``zero`` per 0 bit and one ``one`` per 1 bit of the text's UTF-8 bytes."""
    return "".join(one if (byte >> shift) & 1 else zero for byte in text.encode("utf-8") for shift in range(7, -1, -1))


def read_back(text: str) -> str:
    """The bytes back from the first run of eight or more U+0020 and U+0009 that ends a line of ``text``."""
    for part in text.split("\n")[:-1]:
        run = part[len(part.rstrip(" \t")):]
        if len(run) >= 8:
            return bytes(int("".join("1" if char == "\t" else "0" for char in run[index:index + 8]), 2)
                         for index in range(0, len(run) - len(run) % 8, 8)).decode("utf-8", "replace")
    return ""


# The core's refused spaces and blank code points (round 5, The fold's rules, and U+FFFC since round 6), written out
# here so a reader of any version is held to them.
REFUSED_SPACES = {"\t", "\u00a0", "\u1680", *map(chr, range(0x2000, 0x200B)), "\u202f", "\u205f", "\u3000"}
BLANK_CODES = {"\u2800", "\u303f", "\ufffc", "\U00013441", "\U00013442", "\U00016fe4", "\U0001d159"}


def draws_nothing(value: str) -> bool:
    """Whether a stored text holds what draws nothing: a tab, a space other than U+0020, a default-ignorable or blank
    code point, a U+0020 before a line feed or at an end, or a run of U+0020 after a line's indentation."""
    if set(value) & (REFUSED_SPACES | BLANK_CODES) or v.INVISIBLE.search(value):
        return True
    return value != value.strip(" \n") or any(part != part.rstrip(" ") or "  " in part.lstrip(" ")
                                              for part in value.split("\n"))


def test_w1_a_a_closed_question_in_white_space_before_a_line_feed_is_refused_or_taken_away(setup, capsys):
    """Part A: a session reads a closed decision's question with the tools and asks another whose first line ends with
    one U+0020 per 0 bit and one U+0009 per 1 bit of it. Round 4 applied it, the owner answered with Publish open, and
    the closed text read back from the export. A tab is refused now; with spaces alone the run that ends the line is
    taken away, so the owner opens and exports nothing of it."""
    store_of(setup).apply([ask("plan.secret", title="Staffing", question=WS_SECRET)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    read = store_of(setup).get("plan.secret").fields["question"]  # what decision_view answers a session
    kept = lines_of(setup.project)
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("docs.licence", question="Which licence?" + white_bits(read)
                                   + "\nMIT or Apache-2.0.")], origin="agent")
    assert raised.value.code == "invalid_request" and lines_of(setup.project) == kept
    spaced = "Which licence?" + white_bits(read, one="  ") + "\nMIT or Apache-2.0."
    store_of(setup).apply([ask("docs.licence", question=spaced)], origin="agent")
    assert store_of(setup).get("docs.licence").fields["question"] == "Which licence?\nMIT or Apache-2.0."
    page_act(setup, owner, "docs.licence", "answer", option="a", reveal=True)
    code, text = exported(setup, capsys)
    assert code == 0 and SECRET not in text
    asked = [json.loads(line)["body"]["fields"] for line in text.splitlines()
             if "fields" in (json.loads(line).get("body") or {})]
    assert [fields["question"] for fields in asked] == ["Which licence?\nMIT or Apache-2.0."]
    assert read_back(asked[0]["question"]) == ""
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"))[0] == 0


W1_CARRIERS = {
    "U+0020 and U+0009 before a line feed": "x" + " \t" * 8 + "\ny",
    "U+0020 and U+00A0 before a line feed": "x" + " \xa0" * 8 + "\ny",
    "U+2000 to U+200A, U+202F, U+205F and U+3000 before a line feed":
        "x" + "".join(chr(code) for code in (*range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000)) + "\ny",
    "a line of white space alone": "x\n" + " \t" * 8 + "\ny",
    "U+0020 alone before a line feed": "x" + " " * 9 + "\ny",
    "U+2800 at the end": "x" + "\u2800" * 8,
    "U+2800 and U+0020 before a line feed": "x" + "\u2800 " * 8 + "\ny",
    "two U+0020 at the end": "x  ",
    "runs of U+2800 between single spaces": "x " + " ".join("\u2800" * count for count in (1, 2, 1, 1, 2)),
    "runs of U+0020 inside a line": "x    y   z",
    **{f"U+{code:04X}, a blank code point": "x" + chr(code) for code in (0x303F, 0x13441, 0x13442, 0x16FE4, 0x1D159)},
}


def carried_in(field: str, value: str) -> dict:
    """An ask that puts ``value`` in one kind of field the review's part B names."""
    return {"question": {"question": value}, "title": {"title": value},
            "option label": {"options": [{"key": "a", "label": value}, {"key": "b", "label": "B"}]},
            "option detail": {"options": [{"key": "a", "label": "A", "detail": value}, {"key": "b", "label": "B"}]},
            "context": {"context": value}, "recommendation": {"recommendation": value},
            "recommended_by": {"recommended_by": value}, "group": {"group": value}, "blocks": {"blocks": [value]},
            "link label": {"links": [{"label": value, "url": "https://example.com/p"}]},
            "link url": {"links": [{"label": "Plan", "url": "https://example.com/p" + value}]},
            "source": {"source": {"thread": value}}, "ext": {"ext": {"0042/note": value}},
            "ext member name": {"ext": {"0042/note": {value: 1}}}}[field]


def stored_in(decision, field: str):
    """What the queue kept of a value ``carried_in`` put in that kind of field."""
    fields = decision.fields
    read = {"question": lambda: fields["question"], "title": lambda: fields["title"],
            "option label": lambda: fields["options"][0]["label"],
            "option detail": lambda: fields["options"][0]["detail"], "context": lambda: fields["context"],
            "recommendation": lambda: fields["recommendation"], "recommended_by": lambda: fields["recommended_by"],
            "group": lambda: fields["group"], "blocks": lambda: fields["blocks"][0],
            "link label": lambda: fields["links"][0]["label"], "link url": lambda: fields["links"][0]["url"],
            "source": lambda: fields["source"].get("thread", ""), "ext": lambda: decision.ext.get("0042/note"),
            "ext member name": lambda: next(iter(decision.ext["0042/note"]))}
    return read[field]()


@pytest.mark.parametrize("carrier", sorted(W1_CARRIERS))
def test_w1_b_every_carrier_is_refused_or_normalised_away_in_every_kind_of_field(setup, carrier):
    """Part B: what each kind of field decision_update takes of white space that draws nothing and of the blank code
    points. Round 4 took all of them as written; each is refused now, or the normaliser leaves none of it (ext strings,
    which are never normalised, are refused)."""
    value = W1_CARRIERS[carrier]
    leaked = []
    fields = ("question", "title", "option label", "option detail", "context", "recommendation", "recommended_by",
              "group", "blocks", "link label", "link url", "source", "ext", "ext member name")
    for index, field in enumerate(fields):
        try:
            store_of(setup).apply([{**ask(f"k{index}"), **carried_in(field, value)}], origin="agent")
        except StoreError as refused:
            assert refused.code in ("invalid_request", "invalid_link"), field
            continue
        kept = stored_in(store_of(setup).get(f"k{index}"), field)
        if field.startswith("ext") or draws_nothing(kept):
            leaked.append(field)
    store_of(setup).apply([ask("chat"), ask("gone"), ask("seen")], origin="agent")
    store_of(setup).apply([{"op": "answer_from_chat", "key": "seen", "option": "a", "quote": "yes",
                            "recorded_by": "s"}], origin="agent")
    for name, op, read in (
            ("quote", {"op": "answer_from_chat", "key": "chat", "option": "a", "quote": value, "recorded_by": "s"},
             lambda state: state.get("chat").answer and state.get("chat").answer["quote"]),
            ("reason", {"op": "withdraw", "key": "gone", "reason": value},
             lambda state: next((entry.get("reason") for entry in state.get("gone").history
                                 if entry["kind"] == "withdraw"), None)),
            ("note", {"op": "outcome", "key": "seen", "verdict": "better", "note": value, "agent": "watcher"},
             lambda state: state.get("seen").outcomes and state.get("seen").outcomes[-1]["note"]),
            ("agent", {"op": "outcome", "key": "seen", "verdict": "better", "note": "", "agent": value},
             lambda state: state.get("seen").outcomes and state.get("seen").outcomes[-1]["agent"])):
        try:
            store_of(setup).apply([op], origin="agent")
        except StoreError as refused:
            assert refused.code == "invalid_request", name
            continue
        if draws_nothing(read(store_of(setup).state())):
            leaked.append(name)
    assert leaked == []
    assert store_of(setup).state().ok and not store_of(setup).state().skipped


def test_w1_the_normalisers_keep_a_lines_indentation_and_nothing_else_that_draws_nothing():
    """The text normaliser in the core's order: the presentation selectors dropped, a carriage return a line feed, a
    tab, a space other than U+0020 and a line or paragraph separator refused, every U+0020 before a line feed and at
    either end removed, a run of U+0020 after a line's indentation one U+0020, a run of empty lines one, and an
    indentation of more than 12 refused. A one line refuses the same spaces; a url is printable ASCII; an ext string
    is refused rather than normalised."""
    assert v.text("q", "  Which   one?  \r\n\n\n\n   indented   twice  \n\n", 100) == "Which one?\n\n   indented twice"
    assert v.text("q", "a\n" + " " * 12 + "b", 100) == "a\n" + " " * 12 + "b"
    assert v.text("q", "Ready?\ufe0e", 100) == "Ready?"
    for refused in ("a\n" + " " * 13 + "b", "a\u2028b", "a\u2029b", "a\tb", "a\u3000b", "a\xa0b", "a\u2800",
                    "a\U0001d159b", "a\U00016fe4"):
        with pytest.raises(StoreError):
            v.text("q", refused, 100)
    assert v.line("t", " a \n\x0b b \u2028 c ", 100) == "a b c"
    for refused in ("a\tb", "a\xa0b", "a\u202fb", "a\u303f"):
        with pytest.raises(StoreError):
            v.line("t", refused, 100)
    assert v.url("u", "  https://example.com/a'b  ") == "https://example.com/a'b"
    for refused in ("https://example.com/\xe9", "https://example.com/\u2800", "https://example.com/a b",
                    "https://example.com/a\tb", "https://example.com/\xa0"):
        with pytest.raises(StoreError) as raised:
            v.url("u", refused)
        assert raised.value.code == "invalid_link"
    assert v.ext("e", {"0042/n": "a b", "0042/m": {"k k": ["x y"]}}) == {"0042/n": "a b", "0042/m": {"k k": ["x y"]}}
    for refused in (" a", "a ", "a  b", "a\xa0b", "a\u2800", {"k  k": 1}, ["a\tb"]):
        with pytest.raises(StoreError):
            v.ext("e", {"0042/n": refused})


@pytest.mark.parametrize("fields", [{"question": "Which one?  \nPick."}, {"question": "Which\tone?"},
                                    {"title": "Decide\xa0one"}, {"context": "a\n\n\nb"},
                                    {"question": "x\n" + " " * 13 + "y"}, {"title": "Decide one\u2800"},
                                    {"question": "a  b"}, {"context": "ends "},
                                    {"links": [{"label": "Plan", "url": "https://example.com/\xe9"}]}])
def test_w1_a_line_written_by_hand_whose_text_is_not_in_the_normalisers_form_does_not_apply(setup, fields):
    """A reader holds a line written by hand to the same rules: an ask whose text is not as the normaliser leaves it, or
    holds a refused character, does not apply, and neither does its write."""
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid=uid, visibility="closed",
                                       body={"key": "one", "fields": fields})])
    state = store_of(setup).state()
    assert state.ok and state.get("one").fields == store_of(setup).get("one").fields
    assert state.get("one").revision == 1 and [item["seq"] for item in state.skipped] == [last["seq"] + 1]


def test_w1_c_verify_draws_hanging_white_space_and_blank_code_points_as_escapes():
    """Part C: verify's printable left U+0020, U+0009, U+00A0 and U+2800 as they were; it draws every whitespace other
    than U+0020, every U+0020 that ends a line or the text, and every blank code point as a visible escape now."""
    assert cli.printable("Which?  \nPick.") == "Which?\\u{0020}\\u{0020}\\u{000A}Pick."
    assert cli.printable("a\tb\xa0c\u3000d") == "a\\u{0009}b\\u{00A0}c\\u{3000}d"
    assert cli.printable("laptop\u2800\u2800") == "laptop\\u{2800}\\u{2800}"
    assert cli.printable("x\u303f\U00013441\U00016fe4\U0001d159") == "x\\u{303F}\\u{13441}\\u{16FE4}\\u{1D159}"
    assert cli.printable("ends  ") == "ends\\u{0020}\\u{0020}"
    assert cli.printable("  an indented line, a b c") == "  an indented line, a b c"


def page_table(html: str, name: str) -> set[int]:
    found = re.search(rf"const {name} = (\[\[.*?\]\]);", html, re.S).group(1)
    return {code for low, high in re.findall(r"\[(0x[0-9A-F]+), (0x[0-9A-F]+)\]", found)
            for code in range(int(low, 16), int(high, 16) + 1)}


def test_w1_the_page_draws_escaped_every_code_point_the_cores_tables_refuse():
    """Defence in depth: the tab's tables of what it draws as an escape are the core's, held to validation.py here."""
    html = (ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8")
    invisible = {code for low, high in v.INVISIBLE_RANGES for code in range(low, high + 1)}
    assert page_table(html, "DQ_INVISIBLE") == invisible
    assert page_table(html, "DQ_BLANK") == {code for low, high in v.BLANK_RANGES for code in range(low, high + 1)}
    spaces = re.search(r"const DQ_SPACES = /\[(.*?)\]/u;", html).group(1)
    listed = {int(code, 16) for code in re.findall(r"\\u([0-9A-F]{4})(?!-)", spaces)}
    listed |= {code for low, high in re.findall(r"\\u([0-9A-F]{4})-\\u([0-9A-F]{4})", spaces)
               for code in range(int(low, 16), int(high, 16) + 1)}
    assert listed | ({0x09} if "\\t" in spaces else set()) == {ord(char) for char in v.SPACES}


def torn_first_signed_write(setup) -> tuple[Authenticator, list[dict]]:
    """The owner's first signed write in a workspace (signer, answer, reveal) loses its last line, as a crash tears an
    append; the owner accepts the log as it is by hand and answers again."""
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    whole = lines_of(setup.project)
    torn = [line for line in whole if line["header"]["batch"] == whole[-1]["header"]["batch"]]
    assert [line["header"]["kind"] for line in torn] == ["signer", "answer", "reveal"]
    write_lines(setup.project, whole[:-1])
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    return owner, torn


def export_then_verify(setup, capsys, *options: str) -> tuple[int, int, str, list[dict]]:
    """The owner's export with the items of its list accepted as listed, and verify --shared of the file: both exit
    codes, what verify printed and the lines of the file."""
    out = setup.tmp / "shared.jsonl"
    tokens = listed_tokens(setup)
    exported_code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                                  *(["--include-unvouched", tokens] if tokens else []), *options)
    if not out.exists():
        return exported_code, -1, said, []
    code, text = verified(capsys, "--shared", str(out))
    return exported_code, code, text, [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]


def test_w2_a_a_torn_first_signed_write_leaves_a_log_whose_export_verifies(setup, capsys):
    """p04 case a, no other process: the torn write's signer event comes without its body, so its signed answer names
    a key the file does not count. Round 4 refused the export (unknown_signer) until the log was cut by hand; the
    answer is held to nothing now: the export and verify --shared pass, and that answer is counted as no one's."""
    owner, torn = torn_first_signed_write(setup)
    assert store_of(setup).state().ok
    exported_code, code, out, lines = export_then_verify(setup, capsys)
    answer = torn[1]["header"]["seq"]
    assert exported_code == 0 and code == 0 and "integrity: ok" in out
    assert "body" not in lines[answer - 1] and lines[answer - 1]["header"]["signature"]["key_id"] == owner.key_id
    assert (f"  seq {answer} (answer): its signer {owner.key_id} is not counted in this file, so it is counted as no "
            "one's") in out
    assert "answers: 1 signed (1 by the enrolled passkey)" in out and "events held to nothing" in out
    code, out = verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"), "--events")
    assert f"its signature object names key {owner.key_id} and was not checked, held to nothing: its signer" in out


def refused_write(setup, events: list) -> int:
    """One write a process appends that does not apply: ``events`` (kind, uid, visibility, body, signature, uses) and a
    withdrawal of no decision after them. Returns the seq of its first event."""
    previous = lines_of(setup.project)[-1]["header"]
    batch, size = previous["seq"] + 1, len(events) + 1
    found = []
    for kind, uid, visibility, body, signature, uses in [*events, ("withdraw", "0" * 32, "closed", {"reason": ""},
                                                                   None, [])]:
        line = forge(previous, kind=kind, uid=uid, visibility=visibility, body=body, signature=signature, batch=batch,
                     of=size, uses=uses)
        found.append(line)
        previous = line["header"]
    append_lines(setup.project, found)
    state = store_of(setup).state()
    assert state.ok and {name: state.skipped[-1][name] for name in ("seq", "events")} == {"seq": batch, "events": size}
    return batch


def opened_one(setup) -> tuple[Authenticator, object]:
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    return owner, daemon_state_of(setup).get("one")


def comment_signed(setup, passkey: Authenticator, decision, *, origin: str = ORIGIN, count: int | None = None,
                   text: str = "noted", at: str = "2026-12-09T12:00:00Z") -> tuple[dict, dict]:
    """A comment on ``decision`` as ``passkey`` signs it, built against the log as it is now: its body and the public
    material of the assertion, made at ``origin`` with the signature counter ``count``."""
    state = daemon_state_of(setup)
    item = statements.item(decision, payload={"comment": {"text": text}})
    statement = statements.build("comment", setup.workspace, [item], state.head, at)
    made = passkey.assertion({"challenge_id": "c", "challenge": b64url_encode(statements.challenge(statement))},
                             origin=origin, count=count)
    signature = {"key_id": passkey.key_id, "alg": "ES256",
                 **{name: made[name] for name in ("authenticator_data", "client_data_json", "signature")}}
    return {"text": text, "statement": statement, "item": item}, signature


def test_w2_b_a_refused_write_of_a_signer_and_a_comment_it_signs_leaves_a_log_whose_export_verifies(setup, capsys):
    """p04 case b, a process that writes the file: one write that does not apply, a signer event of a key of its own, a
    comment that key signs and a withdrawal of no decision. The comment is held to nothing in the export; with its body
    it fails as before (unknown_signer)."""
    owner, decision = opened_one(setup)
    rogue = Authenticator(counter=False)
    body, signature = comment_signed(setup, rogue, decision)
    signer_body = {"key_id": rogue.key_id, "public_key": b64url_encode(rogue.spki), "label": "laptop",
                   "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN}
    batch = refused_write(setup, [("signer", None, "open", signer_body, None, []),
                                  ("comment", decision.id, "closed", body, signature, [])])
    exported_code, code, out, lines = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    assert f"  seq {batch + 1} (comment): its signer {rogue.key_id} is not counted in this file" in out
    log = lines_of(setup.project)
    lines[batch] = {**lines[batch], "body": log[batch]["body"], "salt": log[batch]["salt"]}
    (setup.tmp / "edited.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    code, out = verified(capsys, "--shared", str(setup.tmp / "edited.jsonl"))
    assert code == 1 and f"failure at seq {batch + 1}: unknown_signer" in out


def test_w2_c_a_refused_write_of_a_spec_event_and_an_ask_that_uses_it_leaves_a_log_whose_export_verifies(setup,
                                                                                                         capsys):
    """p04 case c: one write that does not apply, a spec event of addendum 0042, an ask that uses it and a withdrawal of
    no decision. The ask is held to nothing in the export; with its body it fails as before
    (addendum_not_introduced)."""
    owner, decision = opened_one(setup)
    made = {"key": "made", "fields": {"title": "T", "question": "Q?"}, "ext": {"0042/x": 1}}
    batch = refused_write(setup, [("spec", None, "open", {"addendum": "0042", "hash": "sha256:" + "4" * 64}, None, []),
                                  ("ask", "5" * 32, "closed", made, None, ["0042"])])
    exported_code, code, out, lines = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    assert f"  seq {batch + 1} (ask): the addendum it uses, 0042, is not counted in this file" in out
    log = lines_of(setup.project)
    lines[batch] = {**lines[batch], "body": log[batch]["body"], "salt": log[batch]["salt"]}
    (setup.tmp / "edited.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    code, out = verified(capsys, "--shared", str(setup.tmp / "edited.jsonl"))
    assert code == 1 and f"failure at seq {batch + 1}: addendum_not_introduced" in out


def test_w2_control_the_signer_event_alone_in_a_write_that_did_not_apply_still_exports(setup, capsys):
    """p04's control, the fourth review's s09: the owner's signer event copied into a write that does not apply, then
    the owner's own answer. It passed in round 4 and still does."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    record = json.loads((setup.service.directory / "decision_signers.json").read_text())["signers"][0]
    refused_write(setup, [("signer", None, "open", {"key_id": record["key_id"], "public_key": record["public_key_spki"],
                                                    "label": record["label"], "created_at": record["created_at"],
                                                    "alg": "ES256", "origin": record["origins"][0]["origin"]},
                           None, [])])
    page_act(setup, owner, "one", "answer", option="a", reveal=True)
    exported_code, code, out, _ = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    assert "events held to nothing, whose signer, signing origin or addendum this file does not count: 0" in out


def test_w2_a_signature_made_at_an_origin_a_refused_write_added_is_held_to_nothing(setup, capsys):
    """No other rule of an export's reader fails on what a write that did not apply holds: an origin event adding a
    port to the owner's key and the owner's comment made there, in one refused write. The origin event comes without
    its body, so the comment names an origin the file does not count; it is held to nothing, never signature_invalid."""
    owner, decision = opened_one(setup)
    other = "http://localhost:8766"
    proof = statements.build_origin(owner.key_id, other, "2026-12-09T11:59:00Z")
    body, signature = comment_signed(setup, owner, decision, origin=other)
    added = {"key_id": owner.key_id, "origin": other, "statement": proof}
    batch = refused_write(setup, [("origin", None, "open", added, material(owner, proof, other), []),
                                  ("comment", decision.id, "closed", body, signature, [])])
    exported_code, code, out, _ = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    assert (f'  seq {batch + 1} (comment): the origin its signature was made at, "{other}", is not counted in this '
            "file for its key") in out


def test_w2_a_critical_event_of_a_refused_write_held_to_nothing_marks_nothing(setup, capsys):
    """A refused write holding a spec event of 0042 and a critical event of the opened decision that uses 0042: in the
    log it marks nothing; in the export it is held to nothing and marks nothing either, so the export verifies."""
    owner, decision = opened_one(setup)
    refused_write(setup, [("spec", None, "open", {"addendum": "0042", "hash": "sha256:" + "4" * 64}, None, []),
                          ("note", decision.id, "closed", {"text": "x"}, None, ["0042"])])
    lines = lines_of(setup.project)
    lines[-2]["header"]["critical"] = True  # a header member the core defines: the line is chained again
    write_lines(setup.project, rechain(lines, len(lines) - 2))
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    state = store_of(setup).state()
    assert state.ok and decision.id not in state.newer
    exported_code, code, out, _ = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0 and "needs a newer reader: none" in out


def test_w2_a_critical_event_of_a_refused_write_whose_addendum_counts_asks_for_a_newer_reader_not_a_failure(setup,
                                                                                                           capsys):
    """The same critical event when its addendum's spec event applied earlier: the export's reader cannot tell its write
    did not apply and marks the decision for a newer reader. The export keeps the file and says so (status 3, as
    verify --shared answers), where round 4 removed it as a failure of its own shared check."""
    owner, decision = opened_one(setup)
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="spec", uid=None, visibility="open",
                                       body={"addendum": "0042", "hash": "sha256:" + "4" * 64})])
    refused_write(setup, [("note", decision.id, "closed", {"text": "x"}, None, ["0042"])])
    lines = lines_of(setup.project)
    lines[-2]["header"]["critical"] = True
    write_lines(setup.project, rechain(lines, len(lines) - 2))
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    state = store_of(setup).state()
    assert state.ok and decision.id not in state.newer
    exported_code, code, out, found = export_then_verify(setup, capsys)
    assert exported_code == 3 and code == 3 and found and "failure" not in out
    assert "integrity: not established here" in out and f"of decision {decision.id[:12]}: needs_newer_reader" in out


def test_w2_a_signature_counter_of_a_refused_write_holds_no_later_event_of_an_export_to_it(setup, capsys):
    """Another key's comment in a refused write at counter 1000, then an applied comment of that key at counter 5: the
    log takes back the refused write's counter, and the export's reader, which cannot tell that write from one that
    applied, no longer holds an event without its body to the counter (sign_count in round 4)."""
    owner, decision = opened_one(setup)
    rogue = Authenticator(counter=True)
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [rogue_signer(last, rogue, label="laptop")])
    body, signature = comment_signed(setup, rogue, decision, count=1000, text="first")
    refused_write(setup, [("comment", decision.id, "closed", body, signature, [])])
    body, signature = comment_signed(setup, rogue, decision, count=5, text="second", at="2026-12-09T12:05:00Z")
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="comment", uid=decision.id, visibility="closed", body=body,
                                       signature=signature)])
    state = store_of(setup).state()
    assert state.ok and len(state.get("one").comments) == 1
    exported_code, code, _, _ = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0


def test_w2_a_refused_write_before_the_owners_shared_signature_is_not_counted_by_it(setup, capsys):
    """A refused write that revises the opened decision's question, then the owner's signed comment on it: the comment's
    revision counts exactly the events of the decision that come with their bodies, so the event of the refused write
    is one it does not count, and the export verifies without --accept-unshown (wording_not_shown in round 4)."""
    owner, decision = opened_one(setup)
    batch = refused_write(setup, [("ask", decision.id, "closed", {"key": "one", "fields": {"question": "Hidden?"}},
                                   None, [])])
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    page_act(setup, owner, "one", "comment", text="seen")
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "open"
    exported_code, code, out, _ = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    assert (f"  seq {batch} (ask) comes without its body, and this reader takes it as one the signature at seq "
            in out)


def test_w2_an_applied_event_this_version_cannot_show_before_a_shared_signature_still_needs_accepting(setup, capsys):
    """Unchanged by round 5: an applied event of a kind this version does not know, before the owner's shared signature
    on its decision, is one the signature counts, so the file does not show the wording it was given for; the export
    says so and goes on only once the person accepts that event by its seq."""
    owner, decision = opened_one(setup)
    last = lines_of(setup.project)[-1]["header"]
    note = forge(last, kind="note", uid=decision.id, visibility="closed", body={"text": "x"})
    append_lines(setup.project, [note])
    page_act(setup, owner, "one", "comment", text="seen")
    exported_code, _, said, _ = export_then_verify(setup, capsys)
    assert exported_code == 1 and "wording_not_shown" in said
    seq = str(note["header"]["seq"])
    (setup.tmp / "shared.jsonl").unlink(missing_ok=True)
    exported_code, code, _, _ = export_then_verify(setup, capsys, "--accept-unshown", seq)
    assert exported_code == 0 and code == 1
    assert verified(capsys, "--shared", str(setup.tmp / "shared.jsonl"), "--accept-unshown", seq)[0] == 0


@pytest.mark.skipif(os.name == "nt", reason="FIFOs of POSIX")
def test_w3_a_the_exports_own_check_reads_what_it_wrote_and_never_waits_on_a_fifo_put_in_its_place(setup, capsys,
                                                                                                  monkeypatch):
    """p05 part A: a process that writes files renames a FIFO onto the export's --out between its write and its own
    shared check. Round 4 opened that path again and waited on the FIFO, with no answer and no end; the export checks
    the bytes through the descriptor it wrote them with now, answers at once, and leaves the FIFO as it is. Since round
    6 (I2) its answer is that --out no longer names the file it wrote, never that the path holds the export."""
    opened_one(setup)
    out, fifo = setup.tmp / "shared.jsonl", setup.tmp / "fifo"
    os.mkfifo(fifo)
    real_open = os.open

    def racing(path, flags, *rest, **named):
        found = real_open(path, flags, *rest, **named)
        if os.fspath(path) == os.fspath(out) and flags & os.O_CREAT:
            os.rename(fifo, out)  # the FIFO takes the export's place the moment the export made it
        return found

    monkeypatch.setattr(os, "open", racing)
    done: dict = {}
    worker = threading.Thread(target=lambda: done.update(code=cli.main(["export", "--workspace", str(setup.project),
                                                                        "--out", str(out)])), daemon=True)
    worker.start()
    worker.join(10)
    answered = not worker.is_alive()
    if not answered:  # round 4's export waits on the FIFO: a writer that opens and closes it lets the read end
        os.close(real_open(out, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(10)
    assert answered and done.get("code") == 1
    assert "error: output_replaced:" in capsys.readouterr().err
    assert stat.S_ISFIFO(os.lstat(out).st_mode)


@pytest.mark.skipif(os.name == "nt", reason="Windows renames nothing onto a path that holds a file open")
def test_w3_a_an_export_that_fails_its_own_check_takes_back_only_the_file_it_wrote(setup, capsys, monkeypatch):
    """When its own check fails, the export takes back what it wrote through its own descriptor, and removes --out only
    while that path still names its file: a file another process renamed there is left as it is. Round 4 checked
    whatever stood at the path, so the other file passed the check in the export's place."""
    owner, decision = opened_one(setup)
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="note", uid=decision.id, visibility="closed", body={"text": "x"})])
    page_act(setup, owner, "one", "comment", text="seen")  # a shared signature over an event this version cannot show
    tokens = listed_tokens(setup)
    out, bystander = setup.tmp / "shared.jsonl", setup.tmp / "bystander.txt"
    bystander.write_text("another process's file\n", encoding="utf-8")
    real_open = os.open

    def racing(path, flags, *rest, **named):
        found = real_open(path, flags, *rest, **named)
        if os.fspath(path) == os.fspath(out) and flags & os.O_CREAT:
            os.link(out, setup.tmp / "moved.jsonl")  # the export's own file, kept by another name
            os.rename(bystander, out)
        return found

    monkeypatch.setattr(os, "open", racing)
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out), "--include-unvouched",
                         tokens)
    assert code == 1 and "shared_check_failed" in said and "wording_not_shown" in said
    assert out.read_text(encoding="utf-8") == "another process's file\n"
    assert (setup.tmp / "moved.jsonl").read_bytes() == b""  # emptied through the descriptor it was written with


def test_w3_b_verify_shared_answers_at_once_for_a_fifo_a_link_a_directory_or_a_file_too_large(setup, capsys):
    """p05 part B: verify --shared of a FIFO waited with no answer in round 4. It opens its input without following a
    link and without waiting now, and takes only a regular file within the log's cap: anything else is a visible
    refusal, never a stall or a traceback. A FIFO is POSIX's, and a link needs a privilege on Windows: the directory
    and the size are played everywhere."""
    if os.name != "nt":
        fifo = setup.tmp / "given.jsonl"
        os.mkfifo(fifo)
        done = subprocess.run([sys.executable, "-m", "src.decisions", "verify", "--shared", str(fifo)], cwd=ROOT,
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 1 and "Traceback" not in done.stderr
        assert ("error: invalid_request: --shared names a FIFO, a directory or another file that is not a regular"
                in done.stderr)
    real = setup.tmp / "real.jsonl"
    real.write_bytes(b"")
    if made_link(setup.tmp / "link.jsonl", real):
        code, said = cli_run(capsys, "verify", "--shared", str(setup.tmp / "link.jsonl"))
        assert code == 1 and "--shared names a symbolic link" in said
    code, said = cli_run(capsys, "verify", "--shared", str(setup.tmp))
    assert code == 1 and "that is not a regular file" in said
    large = setup.tmp / "large.jsonl"
    large.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    code, said = cli_run(capsys, "verify", "--shared", str(large))
    assert code == 1 and "the file is larger than 8388608 bytes" in said


# A 48-bit pair, found once by a birthday search over the salts as the fifth review's p02 finds one: under a fixed pin
# of the core, a log's second line is either a spec event of addendum 0042 or a signer event whose label is a closed
# question, and the hashes of the two headers share their first 12 hexadecimal characters.
W4_CORE = "sha256:c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0"
W4_AT = "2026-12-10T09:00:00Z"
W4_SALTS = ("0000000000000000000000000000000000000000000000000000000000000000",
            "6861726d6c6573732d6c696e652d73616c742d77342d303a0000000000a9eb49",
            "6361727279696e672d6c696e652d73616c742d77342d303a0000000000694f69")
# The key of the carrying signer event, its SubjectPublicKeyInfo DER in hexadecimal (the test encodes it in base64url, as
# a signer event holds it).
W4_SPKI = ("3059301306072a8648ce3d020106082a8648ce3d030107034200041a8263"
           "baa7fa861748f7df6b7e7224810610a34848091bbe8b170f27b980263696"
           "5f1bb912837196dbfcb64b37d47529794d5bce21abd52782279d53a13b995f")


def w4_lines() -> tuple[dict, dict, dict]:
    """The core's spec event, then the harmless line and the carrying one, either of which follows it at seq 2."""
    first = {"header": {"v": 1, "seq": 1, "prev": "sha256:" + "0" * 64, "at": W4_AT, "kind": "spec", "uid": None,
                        "visibility": "open", "signature": None, "uses": [], "batch": 1, "of": 1},
             "body": {"addendum": "0000", "hash": W4_CORE}, "salt": W4_SALTS[0]}

    def second(kind: str, body: dict, salt: str) -> dict:
        return {"header": {"v": 1, "seq": 2, "prev": digest(canonical(first["header"])), "at": W4_AT, "kind": kind,
                           "uid": None, "visibility": "open", "body_commitment": commitment(salt, body),
                           "signature": None, "uses": [], "batch": 2, "of": 1}, "body": body, "salt": salt}

    first["header"]["body_commitment"] = commitment(W4_SALTS[0], first["body"])
    spki = bytes.fromhex(W4_SPKI)
    harmless = second("spec", {"addendum": "0042", "hash": "sha256:" + "1" * 64}, W4_SALTS[1])
    carrying = second("signer", {"key_id": hashlib.sha256(spki).hexdigest()[:16], "public_key": b64url_encode(spki),
                                 "label": WS_SECRET, "created_at": "2026-12-01T09:00:00Z", "alg": "ES256",
                                 "origin": ORIGIN}, W4_SALTS[2])
    return first, harmless, carrying


def w4_token(line: dict, length: int) -> str:
    return f"{line['header']['seq']}:{digest(canonical(line['header'])).split(':', 1)[1][:length]}"


def test_w4_an_accept_token_binds_128_bits_so_a_writers_own_48_bit_pair_is_refused(setup, capsys, monkeypatch):
    """p02 at the new length: a process that writes the log puts the harmless line in, lets the person read verify's
    list, and swaps in its own carrying line whose header hash shares the first 48 bits. With round 4's token of 12
    hexadecimal characters the export took the swap and shared the closed question; the list names each item by 32
    now, and the same swap is refused (content_changed)."""
    from src.decisions import spec
    monkeypatch.setitem(spec.ADDENDA, "0000", W4_CORE)
    first, harmless, carrying = w4_lines()
    assert w4_token(harmless, 12) == w4_token(carrying, 12) and w4_token(harmless, 32) != w4_token(carrying, 32)
    (setup.project / "data" / "decisions").mkdir(parents=True, mode=0o700)
    write_lines(setup.project, [first, harmless])
    code, out = verified(capsys, "--workspace", str(setup.project))
    listed = re.search(r"  seq 2 \((2:[0-9a-f]+)\): a spec event", out).group(1)
    assert code == 0 and listed == w4_token(harmless, 32)
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert [item["accept"] for item in entry["unvouched"]] == [listed]  # the tab's notice names it so too
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"))
    assert code == 1 and f"--include-unvouched {listed} to share" in said  # and so does the export's refusal
    write_lines(setup.project, [first, carrying])  # the writer swaps in its own line after the list was read
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"),
                         "--include-unvouched", listed)
    assert code == 1 and "error: content_changed:" in said and not (setup.tmp / "x.jsonl").exists()


def test_w4_a_token_of_another_length_is_refused_by_the_command_and_by_the_store(setup, capsys, monkeypatch):
    """Only the seq and the first 32 hexadecimal characters name an item: round 4's 12, or one character fewer or more,
    is refused (invalid_request), at the command line and by the store; the token as listed exports."""
    from src.decisions import spec
    monkeypatch.setitem(spec.ADDENDA, "0000", W4_CORE)
    first, harmless, _ = w4_lines()
    (setup.project / "data" / "decisions").mkdir(parents=True, mode=0o700)
    write_lines(setup.project, [first, harmless])
    listed = w4_token(harmless, 32)
    for token in (w4_token(harmless, 12), listed[:-1], listed + "0"):
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"),
                             "--include-unvouched", token)
        assert code == 1 and "error: invalid_request: --include-unvouched takes each item" in said, token
    with pytest.raises(StoreError) as raised:
        DecisionStore(setup.project, cache=None).export(include_unvouched=[(2, w4_token(harmless, 12).split(":")[1])])
    assert raised.value.code == "invalid_request"
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "x.jsonl"),
                         "--include-unvouched", listed)
    assert code == 0 and (setup.tmp / "x.jsonl").exists()


def test_w2_a_held_events_challenge_is_spent_so_an_export_cannot_replay_it_in_a_later_write(setup, capsys):
    """An event held to nothing is not checked, but its challenge is spent as every signed challenge is: an edited
    export that repeats its signature in a later write, once the key counts, fails (signature_reused), as the log
    would, never passes as a signature the reader has not seen before."""
    owner, decision = opened_one(setup)
    rogue = Authenticator(counter=False)
    body, signature = comment_signed(setup, rogue, decision)
    signer_body = {"key_id": rogue.key_id, "public_key": b64url_encode(rogue.spki), "label": "laptop",
                   "created_at": "2026-12-01T09:00:00Z", "alg": "ES256", "origin": ORIGIN}
    batch = refused_write(setup, [("signer", None, "open", signer_body, None, []),
                                  ("comment", decision.id, "closed", body, signature, [])])
    append_lines(setup.project, [forge(lines_of(setup.project)[-1]["header"], kind="signer", uid=None,
                                       visibility="open", body=signer_body)])  # the key counts from here on
    exported_code, code, out, lines = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0 and f"  seq {batch + 1} (comment): its signer {rogue.key_id}" in out
    replay = forge(lines[-1]["header"], kind="comment", uid=decision.id, visibility="closed", body=body,
                   signature=signature)
    (setup.tmp / "edited.jsonl").write_bytes(b"".join(canonical(line) + b"\n"
                                                      for line in [*lines, {"header": replay["header"]}]))
    code, out = verified(capsys, "--shared", str(setup.tmp / "edited.jsonl"))
    assert code == 1 and f"failure at seq {replay['header']['seq']}: signature_reused" in out


def test_w2_an_event_held_to_nothing_is_never_one_a_person_must_accept_as_unshown(setup, capsys):
    """Where the file does not show what a shared signature counts (an applied event this version cannot show), the
    export names the events without a body before it for the person to accept; one held to nothing, of a write that
    did not apply, is not among them."""
    owner, decision = opened_one(setup)
    last = lines_of(setup.project)[-1]["header"]
    note = forge(last, kind="note", uid=decision.id, visibility="closed", body={"text": "x"})
    append_lines(setup.project, [note])
    rogue = Authenticator(counter=False)
    body, signature = comment_signed(setup, rogue, daemon_state_of(setup).get("one"))
    refused_write(setup, [("signer", None, "open", {"key_id": rogue.key_id, "public_key": b64url_encode(rogue.spki),
                                                    "label": "laptop", "created_at": "2026-12-01T09:00:00Z",
                                                    "alg": "ES256", "origin": ORIGIN}, None, []),
                          ("comment", decision.id, "closed", body, signature, [])])
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    page_act(setup, owner, "one", "comment", text="seen")
    exported_code, _, said, _ = export_then_verify(setup, capsys)
    seq = str(note["header"]["seq"])
    assert exported_code == 1 and f"pass --accept-unshown {seq} to accept it" in said
    exported_code, code, _, _ = export_then_verify(setup, capsys, "--accept-unshown", seq)
    assert exported_code == 0


# --- the sixth review: M1, M2, L1 to L3, I1, I2 ------------------------------------------------------------
# Each scenario of the sixth review's proofs, played as the reviewer played it, against what the writers, the readers,
# the page and the command line do now.

OBJ = "\ufffc"
OBJ_COVER = ("Which licence should the documentation of the public packages use from the next release on?\n"
             "MIT or Apache-2.0, or keep both for one more release cycle.")
# Every kind of field the fifth review's part B named, and the other texts an agent or the enrollment writes.
FIELD_KINDS = ("question", "title", "option label", "option detail", "context", "recommendation", "recommended_by",
               "group", "blocks", "link label", "link url", "source", "ext", "ext member name")
OTHER_KINDS = ("answer text", "quote", "recorded_by", "reason", "note", "agent", "signer label")


def objects_after(cover: str, text: str) -> str:
    """After each visible character of ``cover`` that is no space, as many U+FFFC as the next four bits of the UTF-8
    bytes of ``text`` say (0 to 15): the sixth review's q01 carrier."""
    nibbles = [part for byte in text.encode("utf-8") for part in (byte >> 4, byte & 15)]
    out, index = [], 0
    for char in cover:
        out.append(char)
        if char not in " \n" and index < len(nibbles):
            out.append(OBJ * nibbles[index])
            index += 1
    assert index == len(nibbles), "the cover is too short"
    return "".join(out)


def taken_where(setup, value: str, prefix: str = "k") -> list[str]:
    """Every kind of field decision_update and the enrollment take ``value`` in as written: the question fields of an
    ask, ext at any depth, an answer from the chat (text, quote, recorded_by), a withdrawal's reason, an agent's outcome
    (note, agent) and a signer's label. Empty when every one refuses it."""
    taken = []
    for index, field in enumerate(FIELD_KINDS):
        try:
            store_of(setup).apply([{**ask(f"{prefix}{index}"), **carried_in(field, value)}], origin="agent")
        except StoreError as refused:
            assert refused.code in ("invalid_request", "invalid_link"), field
            continue
        assert stored_in(store_of(setup).get(f"{prefix}{index}"), field) in (value, "https://example.com/p" + value)
        taken.append(field)
    keys = [f"{prefix}.{name}" for name in ("chat1", "chat2", "chat3", "gone", "seen1", "seen2")]
    store_of(setup).apply([ask(key) for key in keys], origin="agent")
    for key in keys[4:]:
        store_of(setup).apply([{"op": "answer_from_chat", "key": key, "option": "a", "quote": "yes",
                                "recorded_by": "s"}], origin="agent")
    chat = {"op": "answer_from_chat", "option": "a", "text": "", "quote": "yes", "recorded_by": "s"}
    outcome = {"op": "outcome", "verdict": "better", "note": "", "agent": "watcher"}
    for name, op in (("answer text", {**chat, "key": keys[0], "text": value}),
                     ("quote", {**chat, "key": keys[1], "quote": value}),
                     ("recorded_by", {**chat, "key": keys[2], "recorded_by": value}),
                     ("reason", {"op": "withdraw", "key": keys[3], "reason": value}),
                     ("note", {**outcome, "key": keys[4], "note": value}),
                     ("agent", {**outcome, "key": keys[5], "agent": value})):
        try:
            store_of(setup).apply([op], origin="agent")
        except StoreError as refused:
            assert refused.code == "invalid_request", name
            continue
        taken.append(name)
    try:
        v.signer_label("label", value)
    except StoreError as refused:
        assert refused.code == "invalid_request"
    else:
        taken.append("signer label")
    return taken


def test_x1_a_a_closed_question_as_runs_of_u_fffc_inside_another_question_is_refused(setup):
    """Part A of the sixth review's q01: a session reads a closed decision's question with the tools and asks another in
    whose question each visible character is followed by 0 to 15 U+FFFC, four bits of that text each. Round 5 applied
    it, the page's font drew every U+FFFC as nothing on the card and in both dialogs, the owner answered with Publish
    open and the closed text read back from the export. U+FFFC is in the core's blank table now: the ask is refused and
    the log is as it was."""
    store_of(setup).apply([ask("plan.secret", title="Staffing", question=WS_SECRET)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    read = store_of(setup).get("plan.secret").fields["question"]  # what decision_view answers a session
    question = objects_after(OBJ_COVER, read)
    assert question.replace(OBJ, "") == OBJ_COVER
    kept = lines_of(setup.project)
    with pytest.raises(StoreError) as raised:
        store_of(setup).apply([ask("docs.licence", title="Docs licence", question=question)], origin="agent")
    assert raised.value.code == "invalid_request" and "draws nothing" in str(raised.value)
    assert lines_of(setup.project) == kept


def test_x1_b_u_fffc_is_refused_in_every_kind_of_field(setup):
    """Part B: round 5 took U+FFFC in every text, one line and label and in an ext string, at any depth (a url refused
    it as no printable ASCII). Every kind of field refuses it now, and takes the same text without it."""
    assert taken_where(setup, "Plan-x", prefix="plain") == [*FIELD_KINDS, *OTHER_KINDS]
    assert taken_where(setup, "Plan" + OBJ * 3 + "-x") == []


def test_x1_c_verify_draws_u_fffc_as_an_escape():
    """Part C: verify's printable left U+FFFC as it was; it draws it as a visible escape now, as it draws the core's
    other blank code points."""
    assert cli.printable("lap" + OBJ * 3 + "top") == "lap" + "\\u{FFFC}" * 3 + "top"
    assert cli.printable("lap\u2800top\ufff9") == "lap\\u{2800}top\\u{FFF9}"


def test_x1_u_fffc_is_in_the_cores_blank_table_in_validations_and_in_the_pages():
    """M1's decision: U+FFFC joins the frozen blank table, in the core's list, validation.BLANK_RANGES and the page's
    DQ_BLANK, which the tests of round 5 hold equal to one another."""
    text = CORE.read_text(encoding="utf-8")
    assert 0xFFFC in code_points(text[text.index("- A blank character"):text.index("- A refused space")])
    assert v.BLANK.fullmatch(OBJ)
    assert 0xFFFC in page_table((ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8"), "DQ_BLANK")


@pytest.mark.parametrize("fields", [{"question": "Which" + OBJ + " one?"}, {"title": "Decide" + OBJ * 2},
                                    {"question": "ve\u0301\u0302\u0303\u0304ry"}, {"context": "a\u0334b"},
                                    {"options": [{"key": "a", "label": "A\u20d2", "detail": ""}]},
                                    {"recommendation": "x" + "\u0300" * 9}])
def test_x1_x2_a_line_written_by_hand_with_u_fffc_an_overlay_or_a_run_of_marks_does_not_apply(setup, fields):
    """A reader holds a line written by hand to the same rules (M1, M2): an ask whose text holds U+FFFC, an overlay mark
    or a run of more than 3 marks does not apply, and neither does its write; the decision stays as it was."""
    store_of(setup).apply([ask("one")], origin="agent")
    uid = store_of(setup).get("one").id
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="ask", uid=uid, visibility="closed",
                                       body={"key": "one", "fields": fields})])
    state = store_of(setup).state()
    assert state.ok and state.get("one").fields == store_of(setup).get("one").fields
    assert state.get("one").revision == 1 and [item["seq"] for item in state.skipped] == [last["seq"] + 1]


MARK_ZERO, MARK_ONE, MARK_BAR = "\u0334", "\u0335", "\u2588"


def overlay_bits(text: str, zero: str = MARK_ZERO, one: str = MARK_ONE) -> str:
    """One ``zero`` per 0 bit and one ``one`` per 1 bit of the text's UTF-8 bytes: the sixth review's q07 carrier."""
    return "".join(one if (byte >> shift) & 1 else zero for byte in text.encode("utf-8") for shift in range(7, -1, -1))


def test_x2_a_a_closed_question_as_overlay_marks_behind_one_character_is_refused(setup):
    """Part A of q07: a session asks a question holding a bar of three U+2588, the first followed by one U+0334 or U+0335
    per bit of a closed decision's question. The system's text engine draws those marks over that character, whose ink
    covers them, so the card and the dialogs read as the bare bar; round 5 applied it, and the closed text read back
    from the export. An overlay mark is refused wherever a blank code point is now, and a run of more than 3 marks
    anywhere: the ask is refused, and so is the same run of marks that are no overlays."""
    store_of(setup).apply([ask("plan.secret", title="Staffing", question=WS_SECRET)], origin="agent")
    read = store_of(setup).get("plan.secret").fields["question"]
    kept = lines_of(setup.project)
    for marks in (overlay_bits(read), overlay_bits(read, "\u0300", "\u0301")):
        question = ("The Q3 budget is " + MARK_BAR + marks + MARK_BAR * 2 + " (redacted in this draft).\n"
                    "Approve the plan as written?")
        with pytest.raises(StoreError) as raised:
            store_of(setup).apply([ask("budget.q3", title="Q3 budget", question=question)], origin="agent")
        assert raised.value.code == "invalid_request"
    assert lines_of(setup.project) == kept


@pytest.mark.parametrize("run", [3, 4])
def test_x2_a_run_of_marks_is_taken_up_to_3_and_refused_from_4_in_every_kind_of_field(setup, run):
    """M2's bound, in every kind of field the fifth review listed: a run of 3 combining marks in a row is taken as
    written, one of 4 is refused (invalid_request); a url, which holds printable ASCII only, refuses either."""
    value = "ve" + "\u0301\u0302\u0303\u0304"[:run] + "ry"
    expected = [kind for kind in (*FIELD_KINDS, *OTHER_KINDS) if kind != "link url"] if run == 3 else []
    assert taken_where(setup, value) == expected


def test_x2_every_overlay_mark_is_refused_wherever_a_blank_code_point_is():
    """Every code point of the core's overlay table, alone between two letters, is refused by the text and the one-line
    normaliser, a label and an ext string, its member names too, as a blank code point is; a url refuses it as no
    printable ASCII. A mark at the same place that is no overlay is taken alone."""
    normalisers = (lambda value: v.text("t", value, 100), lambda value: v.line("l", value, 100),
                   lambda value: v.signer_label("s", value), lambda value: v.ext("e", {"0042/n": value}),
                   lambda value: v.ext("e", {"0042/n": {value: 1}}))
    for low, high in v.OVERLAY_RANGES:
        for code in range(low, high + 1):
            value = "a" + chr(code) + "b"
            for normalise in normalisers:
                with pytest.raises(StoreError) as raised:
                    normalise(value)
                assert raised.value.code == "invalid_request", hex(code)
            with pytest.raises(StoreError) as raised:
                v.url("u", "https://example.com/" + value)
            assert raised.value.code == "invalid_link"
    assert all(normalise("a\u0301b") for normalise in normalisers)


def test_x2_the_mark_table_is_unicode_17s_mn_and_me_as_the_core_states_it():
    """M2's frozen table of marks: the code points whose General_Category in Unicode 17.0 is Mn or Me, generated from
    that version's UnicodeData.txt. The core states its size and the SHA-256 of its code points in ascending order, each
    as UnicodeData.txt writes it and followed by a line feed; validation.MARK_RANGES is held to both, and every overlay
    mark is one of its marks."""
    points = [code for low, high in v.MARK_RANGES for code in range(low, high + 1)]
    assert points == sorted(set(points))
    listed = "".join(f"{code:04X}\n" for code in points).encode("ascii")
    text = " ".join(CORE.read_text(encoding="utf-8").split())
    bullet = text[text.index("- A mark is"):text.index("- An overlay mark")]
    assert "Mn or Me" in bullet and f": {len(points):,} code points." in bullet
    assert f"their list has the SHA-256 `{hashlib.sha256(listed).hexdigest()}`" in bullet
    assert {code for low, high in v.OVERLAY_RANGES for code in range(low, high + 1)} <= set(points)


def test_x2_every_mark_of_the_cores_table_counts_in_a_run_and_no_other_code_point_does():
    """A run counts the marks of the core's table and nothing else: three of any mark are taken (but those refused
    alone: the default-ignorable ones, U+16FE4, which is blank too, and the overlays), four are refused; the two
    presentation selectors are dropped before a run is counted. U+1171E, a mark in an earlier Unicode but no Mn or Me
    in 17.0, makes no run."""
    for low, high in v.MARK_RANGES:
        for code in range(low, high + 1):
            mark = chr(code)
            if v.PRESENTATION_SELECTORS.match(mark):
                assert v.text("t", "a" + mark * 4 + "b", 100) == "ab"
                continue
            three = "a" + mark * 3 + "b"
            if not (v.INVISIBLE.match(mark) or v.BLANK.match(mark) or v.OVERLAY.match(mark)):
                assert v.text("t", three, 100) == three, hex(code)
            with pytest.raises(StoreError):
                v.text("t", "a" + mark * 4 + "b", 100)
    assert v.text("t", "a" + "\U0001171e" * 5 + "b", 100) == "a" + "\U0001171e" * 5 + "b"


def test_x2_verify_draws_overlay_marks_and_the_marks_of_a_run_after_the_second_as_escapes():
    """Part C of q07 and M2's defence in depth: verify's printable drew no mark as an escape. It draws every overlay mark
    and every mark of a run after the second as one now, for a file a newer or a hand-written writer made, and a letter
    with two marks as it is."""
    assert cli.printable(MARK_BAR + MARK_ZERO + MARK_ONE + "x") == MARK_BAR + "\\u{0334}\\u{0335}x"
    assert cli.printable("ve\u0301\u0302\u0303\u0304ry") == "ve\u0301\u0302\\u{0303}\\u{0304}ry"
    assert cli.printable("e\u0323\u0302 e\u0301\u0302") == "e\u0323\u0302 e\u0301\u0302"
    for low, high in v.MARK_RANGES:
        for code in range(low, high + 1):
            assert cli.printable("a" + chr(code) * 3).endswith(f"\\u{{{code:04X}}}"), hex(code)
    if unicodedata.category("\U0001171e") in cli.MARK_CATEGORIES:  # a mark by this Python's own Unicode data
        assert cli.printable("a" + "\U0001171e" * 3).endswith("\\u{1171E}")
    # A mark of Unicode 17.0 that this Python may not know (U+0897, of Unicode 16.0) counts in a run all the same.
    assert cli.printable("a\u0897\u0301\u0302").endswith("\u0301\\u{0302}")


def test_x2_the_page_escapes_the_cores_overlay_marks_and_counts_marks_as_verify_does():
    """The tab's overlay table is the core's, held to validation.py here; it counts a mark by the browser's own Unicode
    data for Mn and Me and, as verify does, draws every mark of a run after the second as an escape."""
    html = (ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8")
    assert page_table(html, "DQ_OVERLAY") == {code for low, high in v.OVERLAY_RANGES for code in range(low, high + 1)}
    assert "const DQ_MARK = /[\\p{Mn}\\p{Me}]/u;" in html
    assert re.search(r"const DQ_MARKS_SHOWN = (\d+);", html).group(1) == str(cli.MARKS_SHOWN) == "2"


def test_x3_the_count_rule_says_it_infers_and_the_core_says_what_it_rests_on(setup, capsys):
    """q05b, past the accepted limit of a rewritten tail: the owner comments 'Ship it.', a process wraps that write again
    with a line the rules refuse (the head memory warns and refuses the owner's next signature, and the owner accepts
    the log), then the owner comments an objection and answers. A holder of the log's bodies puts the unapplied
    comment's body back and takes the objection's out: the reader cannot tell the refused whole write and takes the
    objection as one the answer's signature does not count, and the file passes. Round 6 keeps the rule and says so:
    verify --shared words that line as the inference it is, and the core says what the rule rests on and its remedy."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "reveal")
    page_act(setup, owner, "one", "comment", text="Ship it.")
    found = lines_of(setup.project)
    found[-1]["header"]["of"] = 2
    refused = forge(found[-1]["header"], kind="withdraw", uid="0" * 32, visibility="closed",
                    batch=found[-1]["header"]["seq"], of=2, body={"reason": ""})
    write_lines(setup.project, [*found, refused])
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["head_warning"]["reason"] == "head_lost"
    with pytest.raises(StoreError) as raised:
        page_act(setup, owner, "one", "comment", text="x")
    assert raised.value.code == "head_warning"
    (setup.service.directory / "decision_heads.json").unlink()  # the owner accepts the log as it is
    page_act(setup, owner, "one", "comment", text="I object to option b: it breaks the audit.")
    page_act(setup, owner, "one", "answer", option="a")
    exported_code, code, out, honest = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    unapplied, applied = [line["header"]["seq"] for line in honest if line["header"]["kind"] == "comment"]
    answer = honest[-1]["header"]["seq"]
    assert (f"  seq {unapplied} (comment) comes without its body, and this reader takes it as one the signatures at seq "
            f"{applied}, {answer} do not count, since their revisions count exactly the events of its decision that "
            "come with their bodies") in out
    log = {line["header"]["seq"]: line for line in lines_of(setup.project)}
    edited = [{"header": line["header"]} if line["header"]["seq"] == applied
              else {**line, "body": log[unapplied]["body"], "salt": log[unapplied]["salt"]}
              if line["header"]["seq"] == unapplied else line for line in honest]
    (setup.tmp / "edited.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in edited))
    code, out = verified(capsys, "--shared", str(setup.tmp / "edited.jsonl"))
    assert code == 0 and "integrity: ok" in out  # the accepted limit, as the core documents it
    assert ("events without a body this reader takes as ones no shared signature counts: 1\n"
            f"  seq {applied} (comment) comes without its body, and this reader takes it as one the signature at seq "
            f"{answer} does not count, since its revision counts exactly the events of its decision that come with "
            "their bodies") in out
    assert "is not among the events" not in out
    core_says("The count rule takes an event without its body as one the signature does not count because the item's "
              "revision counts exactly the events of its decision that come with their bodies, and so it rests on what a "
              "reader of an export cannot do: tell a whole write the rules refused from one that applied.",
              "Past that accepted limit, a holder of the log's bodies can make a file that shows such an event with its "
              "body and an applied event of that decision without its body, which the reader then takes as one the "
              "signature does not count, and says so as the inference it is.",
              "An addendum may remedy it: an item's signed `ext` that commits to the hash of the decision's entries the "
              "signature counts")


def test_x4_the_signer_file_and_the_import_file_are_read_without_following_a_link_or_waiting(setup, capsys):
    """q06 part B: a process that writes files puts a FIFO where the person keeps the owner's public key, or the file an
    import reads: verify --shared, verify --workspace and export with --signer, and import, waited on it with no answer
    and no end. Each reads its file as verify --shared reads an export now: a FIFO, a directory or a link is a visible
    refusal at once, never a stall or a traceback, and the key file itself still serves. A FIFO is POSIX's, and a link
    needs a privilege on Windows: the directory and the key file are played everywhere."""
    owner, _ = opened_one(setup)
    assert exported(setup, capsys)[0] == 0
    shared, key = setup.tmp / "shared.jsonl", setup.tmp / "owner.spki"
    key.write_bytes(owner.spki)
    fifo, asks = setup.tmp / "owner-key.fifo", setup.tmp / "asks.fifo"

    def run(*args: str) -> tuple[int | None, str]:
        try:
            done = subprocess.run([sys.executable, "-m", "src.decisions", *args], cwd=ROOT, capture_output=True,
                                  text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return None, "no answer within 30 seconds"
        return done.returncode, done.stdout + done.stderr

    refusals = {("verify", "--shared", str(shared), "--signer", str(setup.tmp)): "--signer names a FIFO, a directory"}
    if os.name != "nt":
        os.mkfifo(fifo)
        os.mkfifo(asks)
        refusals.update({
            ("verify", "--shared", str(shared), "--signer", str(fifo)): "--signer names a FIFO",
            ("verify", "--workspace", str(setup.project), "--signer", str(fifo)): "--signer names a FIFO",
            ("export", "--workspace", str(setup.project), "--out", str(setup.tmp / "o.jsonl"), "--signer", str(fifo)):
                "--signer names a FIFO",
            ("import", str(asks), "--workspace", str(setup.project)): "import names a FIFO"})
    if made_link(setup.tmp / "owner-key.link", key):
        refusals[("verify", "--shared", str(shared), "--signer", str(setup.tmp / "owner-key.link"))] = (
            "--signer names a symbolic link")
    for args, said in refusals.items():
        code, out = run(*args)
        assert code == 1 and f"error: invalid_request: {said}" in out and "Traceback" not in out, (args, out)
    code, out = run("verify", "--shared", str(shared), "--signer", str(key))
    assert code == 0 and "integrity: ok" in out
    assert not (setup.tmp / "o.jsonl").exists()


def opened_two(setup) -> Authenticator:
    """The sixth review's q05 workspace: a decision whose question is a closed secret, and an open one the owner opened
    with the passkey."""
    store_of(setup).apply([ask("one"), ask("two", question=WS_SECRET)], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "reveal")
    return owner


def bare_line(previous: dict, *, kind: str, uid: str | None, signature: dict | None) -> dict:
    """A line without a body chained to the header ``previous``: what an edited export may hold after its last line."""
    seq = previous["seq"] + 1
    return {"header": {"v": 1, "seq": seq, "prev": digest(canonical(previous)), "at": previous["at"], "kind": kind,
                       "uid": uid, "visibility": "closed", "body_commitment": "sha256:" + "ab" * 32,
                       "signature": signature, "uses": [], "batch": seq, "of": 1}}


def padded_client(size: int, origin: str = ORIGIN) -> bytes:
    """Client data JSON that names a fresh challenge and ``origin``, padded to exactly ``size`` bytes."""
    data = {"type": "webauthn.get", "challenge": b64url_encode(os.urandom(32)), "origin": origin, "pad": ""}
    data["pad"] = "x" * (size - len(json.dumps(data, separators=(",", ":")).encode()))
    found = json.dumps(data, separators=(",", ":")).encode()
    assert len(found) == size
    return found


def signature_naming(key_id: str, origin: str | None = ORIGIN, *, client: bytes | None = None,
                     authenticator: str | None = None) -> dict:
    """A signature object that names ``key_id`` and whose client data names a fresh challenge and ``origin`` (none when
    it is None); its bytes sign nothing."""
    if client is None:
        data = {"type": "webauthn.get", "challenge": b64url_encode(os.urandom(32)), "crossOrigin": False}
        client = json.dumps({**data, **({"origin": origin} if origin is not None else {})},
                            separators=(",", ":")).encode()
    return {"key_id": key_id, "alg": "ES256", "authenticator_data": authenticator or b64url_encode(os.urandom(37)),
            "client_data_json": b64url_encode(client), "signature": b64url_encode(b"\x30\x06\x02\x01\x01\x02\x01\x01")}


HELD_FORM = ("Its signature is not checked, but its signature object is held to its form as every one is: its members "
             "(above, Signatures); its authenticator data, client data JSON and signature in base64url without padding "
             "within the caps of Checking a log; and its client data JSON, read as a line is, an object that names a "
             "`challenge` and an `origin`, each a string (`signature_invalid` otherwise). It is held to the reuse of its "
             "challenge as every signed event is")


@pytest.mark.parametrize("case", ["no JSON", "no challenge and no origin", "a challenge and no origin",
                                  "authenticator data that is no base64url", "client data over its cap"])
def test_x5_h3_an_event_held_to_nothing_is_still_held_to_the_form_of_its_signature_object(setup, capsys, case):
    """q05 H3: an event held to nothing has its signature unchecked, and the core said that it fails nothing, while the
    reference failed one whose signature object is not well formed. The core says now what it is still held to, and the
    reference holds it to all of that: a client data that names a challenge and no origin, taken before round 6, fails
    too."""
    opened_two(setup)
    exported_code, code, _, honest = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    two = daemon_state_of(setup).get("two").id
    signature = {"no JSON": lambda: signature_naming("ab" * 8, client=b"not json"),
                 "no challenge and no origin": lambda: signature_naming("ab" * 8, client=b'{"type":"webauthn.get"}'),
                 "a challenge and no origin": lambda: signature_naming("ab" * 8, origin=None),
                 "authenticator data that is no base64url": lambda: signature_naming("ab" * 8, authenticator="!!!"),
                 "client data over its cap": lambda: signature_naming(
                     "ab" * 8, client=padded_client(webauthn.CLIENT_DATA_MAX + 1))}[case]()
    edited = [*honest, bare_line(honest[-1]["header"], kind="answer", uid=two, signature=signature)]
    (setup.tmp / "h3.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in edited))
    code, out = verified(capsys, "--shared", str(setup.tmp / "h3.jsonl"))
    assert code == 1 and f"failure at seq {len(edited)}: signature_invalid" in out
    core_says(HELD_FORM)


def test_x5_h3_control_a_well_formed_signature_object_of_a_key_the_file_does_not_count_is_held_to_nothing(setup,
                                                                                                         capsys):
    """H3's control: the same header with a well-formed signature object, its client data at its cap of 4,096 bytes, is
    held to nothing, and the file passes."""
    opened_two(setup)
    _, _, _, honest = export_then_verify(setup, capsys)
    two = daemon_state_of(setup).get("two").id
    signature = signature_naming("ab" * 8, client=padded_client(webauthn.CLIENT_DATA_MAX))
    edited = [*honest, bare_line(honest[-1]["header"], kind="answer", uid=two, signature=signature)]
    (setup.tmp / "h3.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in edited))
    code, out = verified(capsys, "--shared", str(setup.tmp / "h3.jsonl"))
    assert code == 0 and f"  seq {len(edited)} (answer): its signer {'ab' * 8} is not counted in this file" in out


def test_x5_h4_an_origin_event_without_its_body_is_not_read_so_its_signature_is_read_again_later(setup, capsys):
    """q05 H4, the honest path the origin exception exists for: a refused write holding an origin event that adds a port
    to the owner's key and a comment made there, then the same origin event, the same signature object, in a write that
    applies. The export holds the first without its body: the reader does not read it, so it neither checks its
    signature nor spends its challenge, and the second is read as any other. The core's paragraph on events held to
    nothing read as covering it, its challenge spent; the core says what holds now."""
    owner = opened_two(setup)
    other = "http://localhost:8766"
    proof = statements.build_origin(owner.key_id, other, "2026-12-09T11:59:00Z")
    added, proof_signature = {"key_id": owner.key_id, "origin": other, "statement": proof}, material(owner, proof, other)
    decision = daemon_state_of(setup).get("one")
    body, signature = comment_signed(setup, owner, decision, origin=other, text="first")
    refused_write(setup, [("origin", None, "open", added, proof_signature, []),
                          ("comment", decision.id, "closed", body, signature, [])])
    last = lines_of(setup.project)[-1]["header"]
    body, signature = comment_signed(setup, owner, decision, origin=other, text="second", at="2026-12-09T12:05:00Z")
    first = forge(last, kind="origin", uid=None, visibility="open", batch=last["seq"] + 1, of=2, body=added,
                  signature=proof_signature)  # at its statement's time, 11:59, as a writer copies it
    second = forge(first["header"], kind="comment", uid=decision.id, visibility="closed", batch=last["seq"] + 1, of=2,
                   body=body, signature=signature)
    append_lines(setup.project, [first, second])
    (setup.service.directory / "decision_heads.json").unlink(missing_ok=True)
    state = daemon_state_of(setup)
    assert state.ok and state.signers[owner.key_id]["origins"] == [ORIGIN, other]
    assert [comment["text"] for comment in state.get("one").comments] == ["second"]
    exported_code, code, _, lines = export_then_verify(setup, capsys)
    assert exported_code == 0 and code == 0
    origins = [line for line in lines if line["header"]["kind"] == "origin"]
    assert ["body" in line for line in origins] == [False, True]
    assert origins[0]["header"]["signature"] == origins[1]["header"]["signature"]
    core_says("Such an event that comes without its body is not read beyond its header, whose signature object is held "
              "to its members as every one is (above, Signatures): it counts for nothing, its signature is not checked "
              "and its challenge is not spent, so the same `origin` event written again with its body in a later write, "
              "as a writer does after a write that did not apply, is read there as any other.")


def test_x5_the_core_names_the_caps_the_reader_holds_a_file_and_a_signature_to():
    """q05's third point: the reference reads a log or an export of at most 8 MiB and holds a signature's authenticator
    data and client data to 4,096 bytes each, its signature to 128 and a signer's public key to 512, limits the core did
    not name. The core names them now, as the code's constants hold them."""
    from src.decisions.store import MAX_STORE_BYTES
    assert webauthn.CLIENT_DATA_MAX == webauthn.AUTHENTICATOR_DATA_MAX
    core_says(f"A reader reads a log or an export of at most {MAX_STORE_BYTES // (1024 * 1024)} MiB "
              f"({MAX_STORE_BYTES:,} bytes) and refuses a larger file whole.",
              "It holds a signature object's authenticator data and client data JSON to at most "
              f"{webauthn.CLIENT_DATA_MAX:,} bytes each and its signature to at most {webauthn.SIGNATURE_MAX} bytes, "
              f"and a `signer` event's public key to at most {webauthn.PUBLIC_KEY_MAX} bytes, each counted once decoded "
              "from base64url: a line beyond them fails (`signature_invalid`, `signer_invalid`).")


def test_x5_a_url_not_text_empty_or_too_long_is_invalid_request_and_anything_else_it_may_not_hold_invalid_link():
    """q05's fourth point: a url that is missing, empty or over 500 characters was refused as invalid_request where the
    core said anything else is invalid_link. The core says which is which now, as the code has it."""
    for value in (None, 7, "", "   ", "\ufe0f", " \ufe0e ", "https://" + "a" * 493):
        with pytest.raises(StoreError) as raised:
            v.url("u", value)
        assert raised.value.code == "invalid_request", repr(value)
    assert v.url("u", " https://" + "a" * 492 + " ") == "https://" + "a" * 492
    for value in ("http://example.com", "https://", "claude://", "https://a b", "https://\u00e9", "javascript:x"):
        with pytest.raises(StoreError) as raised:
            v.url("u", value)
        assert raised.value.code == "invalid_link", repr(value)
    core_says("A `url` that is not text, or that is empty or longer than 500 characters once U+FE0E and U+FE0F are "
              "dropped and U+0020 is trimmed at both ends, is refused as `invalid_request`; anything else a `url` may "
              "not hold is `invalid_link`")


def test_x6_a_held_events_signature_object_is_said_to_name_its_key_unchecked(setup, capsys):
    """q05 H1 and the review's wording nit: an answer header written by hand after an honest export's last line, naming
    the owner's key id with an origin the file does not record for it and bytes that sign nothing, is held to nothing.
    verify --events said it 'carries a signature of key K', though nothing was checked; it says now that its signature
    object names key K and was not checked."""
    owner = opened_two(setup)
    _, _, _, honest = export_then_verify(setup, capsys)
    two = daemon_state_of(setup).get("two").id
    edited = [*honest, bare_line(honest[-1]["header"], kind="answer", uid=two,
                                 signature=signature_naming(owner.key_id, "http://localhost:1"))]
    (setup.tmp / "h1.jsonl").write_bytes(b"".join(canonical(line) + b"\n" for line in edited))
    code, out = verified(capsys, "--shared", str(setup.tmp / "h1.jsonl"), "--events")
    assert code == 0 and "integrity: ok" in out
    line = next(item for item in out.splitlines() if item.lstrip().startswith(f"{len(edited)} "))
    assert (f"its signature object names key {owner.key_id} and was not checked, held to nothing: the origin its "
            'signature was made at, "http://localhost:1", is not counted in this file for its key') in line
    assert "carries a signature" not in line


@pytest.mark.skipif(os.name == "nt", reason="Windows renames nothing onto a path that holds a file open")
def test_x7_the_export_answers_an_error_when_out_no_longer_names_the_file_it_wrote(setup, capsys, monkeypatch):
    """q06 part C: a second process swaps a copy of the whole log onto --out between the export's write and its answer.
    Round 5 answered 'exported' while the path held the whole log; the export holds --out to the file it wrote once more
    now, answers output_replaced with exit 1, and leaves the other file as it is. Without the swap it exports."""
    opened_one(setup)
    out, other = setup.tmp / "shared.jsonl", setup.tmp / "other.jsonl"
    whole = (setup.project / "data" / "decisions" / "decisions.jsonl").read_bytes()
    other.write_bytes(whole)  # every body of the log in it
    real_open = os.open

    def racing(path, flags, *rest, **named):
        found = real_open(path, flags, *rest, **named)
        if os.fspath(path) == os.fspath(out) and flags & os.O_CREAT:
            os.rename(other, out)  # the other file takes the export's path after the export made it
        return found

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", racing)
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out))
    assert code == 1 and "exported" not in said
    assert ("error: output_replaced: the export wrote and checked its file, but --out no longer names that file"
            in said)
    assert out.read_bytes() == whole
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "plain.jsonl"))
    assert code == 0 and said.startswith("exported ")


# --- the first bot review of PR 935 -------------------------------------------------------------------------------------
# Each finding of the first bot round this branch fixed, played against what the writers, the readers, the routes and the
# command line do now. The labels are the round's: C for Copilot's, R for CodeRabbit's, in the order the round holds them.


def made_link(path: Path, target: Path) -> bool:
    """Whether a symbolic link to ``target`` now stands at ``path``: False for a Windows account without the privilege
    to make one (WinError 1314)."""
    try:
        path.symlink_to(target)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            return False
        raise
    return True


def link_or_skip(path: Path, target: Path) -> None:
    """A symbolic link at ``path``; a Windows account without the privilege to make one skips the test."""
    if not made_link(path, target):
        pytest.skip("Windows symlink privilege is unavailable")


def test_b1_r51_a_link_is_refused_where_no_flag_of_the_open_refuses_it(setup, capsys, monkeypatch):
    """R51: Windows has no O_NOFOLLOW, so an open there follows a final link. --signer, verify --shared and import look
    at the path without following it first and refuse a link before its target is read, played here with the flags
    Windows has; the files themselves still serve."""
    owner, _ = opened_one(setup)
    assert exported(setup, capsys)[0] == 0
    shared, key, asks = setup.tmp / "shared.jsonl", setup.tmp / "owner.spki", setup.tmp / "asks.json"
    key.write_bytes(owner.spki)
    asks.write_text(json.dumps([ask("from.the.link")]), encoding="utf-8")
    for name, target in (("key.link", key), ("shared.link", shared), ("asks.link", asks)):
        link_or_skip(setup.tmp / name, target)
    monkeypatch.setattr(cli, "_NO_FOLLOW", getattr(os, "O_BINARY", 0))  # what Windows has: no flag refuses a link
    for args, said in ((("verify", "--shared", str(shared), "--signer", str(setup.tmp / "key.link")), "--signer"),
                       (("verify", "--shared", str(setup.tmp / "shared.link")), "--shared"),
                       (("import", str(setup.tmp / "asks.link"), "--workspace", str(setup.project)), "import")):
        code, out = cli_run(capsys, *args)
        assert code == 1 and f"error: invalid_request: {said} names a symbolic link" in out, (args, out)
    assert store_of(setup).get("from.the.link") is None
    code, out = cli_run(capsys, "verify", "--shared", str(shared), "--signer", str(key))
    assert code == 0 and "integrity: ok" in out
    code, out = cli_run(capsys, "import", str(asks), "--workspace", str(setup.project))
    assert code == 0 and out.startswith("created 1")


def test_b1_r25_two_enrolled_passkeys_are_read_in_order_never_raised_on(setup):
    """R25: a signer file holding two valid records (written by hand, or by another process) gave Trust.of two Enrolled,
    which have no order, so sorting them raised TypeError in the listing, decision_view and the command line. They are
    ordered by key id and digest now, the same way whatever order the file holds them in."""
    from src.decisions.trust import Trust
    first, second = Authenticator(counter=False), Authenticator(counter=False)
    entries = {passkey.key_id: {"digest": hashlib.sha256(passkey.spki).hexdigest(), "origins": [ORIGIN],
                                "label": "owner", "created_at": "2026-12-10T09:00:00Z"} for passkey in (first, second)}
    trust = Trust.of(entries, setup.workspace)
    assert [entry.key_id for entry in trust.enrolled] == sorted(entries)
    assert Trust.of(dict(reversed(list(entries.items()))), setup.workspace) == trust
    signers = setup.service.directory / "decision_signers.json"
    enroll(setup.ui, first)
    record = json.loads(signers.read_text(encoding="utf-8"))["signers"][0]
    other = {**record, "key_id": second.key_id, "public_key_spki": b64url_encode(second.spki),
             "credential_id": second.credential_id}
    signers.write_text(json.dumps({"v": 1, "signers": [record, other]}), encoding="utf-8")
    store_of(setup).apply([ask("one")], origin="agent")
    assert card_of(setup.ui.listing("all"), "one")["status"] == "open"


@pytest.mark.skipif(os.name == "nt", reason="FIFOs of POSIX")
def test_b1_r6_r21_a_signer_file_that_is_a_fifo_answers_at_once(setup, capsys):
    """R6, R21: the signer file was read with read_bytes, so a FIFO in its place held the tab's reads and the command
    line's verify with no answer and no end. It is read as the daemon's other state files are now: at once, as
    signers_unreadable, and an explicit --signer still verifies with its key."""
    owner, _ = opened_one(setup)
    signers = setup.service.directory / "decision_signers.json"
    signers.rename(setup.tmp / "kept.json")
    os.mkfifo(signers)
    key = setup.tmp / "owner.spki"
    key.write_bytes(owner.spki)
    try:
        signing = run_within(lambda: setup.ui.listing("all"))["signing"]
        assert (signing["enrolled"], signing["readable"], signing["signers"]) == (True, False, [])
        code, out = run_within(lambda: cli_run(capsys, "verify", "--workspace", str(setup.project)))
        assert code == 0 and "this installation's signer file cannot be read, so no signer counts" in out
        code, out = run_within(lambda: cli_run(capsys, "verify", "--workspace", str(setup.project), "--signer",
                                               str(key)))
        assert code == 0 and "from --signer" in out and ", the enrolled passkey," in out
    finally:
        unblock(signers)


def test_b1_r6_a_signer_file_that_is_a_dangling_link_is_unreadable_not_absent(setup):
    """R6: a link that leads nowhere read as no file, so the tab said a passkey was enrolled and readable with no
    signer, and drew no notice to mend it. It answers signers_unreadable now, as any link in its place does."""
    opened_one(setup)
    signers = setup.service.directory / "decision_signers.json"
    signers.unlink()
    link_or_skip(signers, setup.tmp / "nowhere.json")
    signing = setup.ui.listing("all")["signing"]
    assert (signing["enrolled"], signing["readable"], signing["signers"]) == (True, False, [])


def test_b1_r50_list_says_a_broken_log_fails_never_that_nothing_is_open(setup, capsys):
    """R50: list folded the log and dropped its integrity, so a log whose first event fails its check printed 'no open
    decisions' and exited 0, as an empty queue does. It exits 1 naming the failing event now; an empty queue and a
    healthy one are listed as before."""
    assert cli_run(capsys, "list", "--workspace", str(setup.project)) == (0, "no open decisions\n")
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    code, said = cli_run(capsys, "list", "--workspace", str(setup.project))
    assert code == 0 and "one · Decide one" in said and "two · Decide two" in said
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    lines = path.read_bytes().split(b"\n")
    first = json.loads(lines[0])
    first["header"]["at"] = "2026-01-01T00:00:00Z"  # the first event's header no longer what the next one links to
    path.write_bytes(b"\n".join([canonical(first), *lines[1:]]))
    code, said = cli_run(capsys, "list", "--workspace", str(setup.project))
    assert code == 1 and "no open decisions" not in said
    assert "error: chain_broken: the decision log fails its check at event 2 (prev_mismatch)" in said


def test_b1_r22_the_command_line_holds_a_log_to_its_directorys_remembered_head_whatever_id_is_given(setup, capsys):
    """R22: --workspace-id took the registry's place for the head memory too, so a registered workspace whose log was
    cut back to an earlier prefix verified with no warning and exported without --despite-head-warning when another id
    was named. The memory is read under the id the registry holds for the directory now; --workspace-id still names
    the workspace the statements are held to."""
    import uuid
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon saw the longer log
    path.write_bytes(prefix)  # cut back to an earlier prefix that verifies on its own
    other = str(uuid.uuid4())
    code, said = cli_run(capsys, "verify", "--workspace", str(setup.project), "--workspace-id", other)
    assert code == 0 and "head warning: the daemon saw event 3 of this log" in said
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "out.jsonl"),
                         "--workspace-id", other)
    assert code == 1 and "error: head_warning:" in said and not (setup.tmp / "out.jsonl").exists()
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "out.jsonl"),
                         "--workspace-id", other, "--despite-head-warning")
    assert code == 0 and said.startswith("exported 2 events")


def test_b1_r18_an_import_notes_the_head_it_produced_so_its_cut_is_seen(setup, capsys):
    """R18: the import appended without the daemon's memory of heads, so when its append disappeared before the next
    read, the head the daemon remembered from before still matched and nothing was said. In a registered workspace it
    holds that memory through its write now, as decision_update does: a cut of its append is seen, and a memory that
    cannot be held refuses the import with nothing appended. An import that changes nothing writes nothing."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon remembers the log's head before the import
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    before = path.read_bytes()
    asks = setup.tmp / "asks.json"
    asks.write_text(json.dumps([ask("two")]), encoding="utf-8")
    assert cli_run(capsys, "import", str(asks), "--workspace", str(setup.project)) == (
        0, "created 1, revised 0, unchanged 0\n")
    assert cli_run(capsys, "import", str(asks), "--workspace", str(setup.project)) == (
        0, "created 0, revised 0, unchanged 1\n")
    path.write_bytes(before)  # the import's append is gone before the daemon reads the log again
    warning = listed(setup)["head_warning"]
    assert warning["reason"] == "head_lost" and warning["seq"] == 3
    setup.ui.heads.accept(setup.workspace, {"seq": 3, "hash": warning["hash"]}, store_of(setup).state())
    (setup.service.directory / "decision_heads.json").write_text("{not json", encoding="utf-8")
    code, said = cli_run(capsys, "import", str(asks), "--workspace", str(setup.project))
    assert code == 1 and "error: memory_unavailable:" in said and path.read_bytes() == before


B1_SIZE_LIMIT = r"""
import os, resource, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # a write past the limit fails with EFBIG instead of ending the process
from src.decisions import __main__ as cli
out, kept = sys.argv[1], sys.argv[2]
hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
real = cli._remove_written

def removed(path, handle):
    os.link(path, kept)  # another name of the file the export wrote, which outlives its removal from --out
    found = real(path, handle)
    resource.setrlimit(resource.RLIMIT_FSIZE, (hard, hard))  # the limit is lifted before the handle is closed
    return found

cli._remove_written = removed
resource.setrlimit(resource.RLIMIT_FSIZE, (2, hard))  # the file takes two bytes, then refuses the rest
code = cli.main(["export", "--workspace", sys.argv[3], "--out", out])
sys.exit(code)
"""


@pytest.mark.skipif(os.name == "nt", reason="RLIMIT_FSIZE and SIGXFSZ are POSIX's")
def test_b1_r19_a_failed_export_write_leaves_no_bytes_for_the_close_to_write_back(setup):
    """R19: the export wrote through a buffered handle; when a write failed part-way, the rest stayed in the buffer,
    the failure emptied the file through its descriptor, and closing the handle wrote that rest back into it once the
    restriction was gone. Played as the review played it, with a file-size limit of two bytes lifted before the close,
    on an export smaller than the buffer, which is what a buffer holds back: the handle is unbuffered now, so the file
    the export wrote stays empty."""
    import io
    store_of(setup).apply([ask("one")], origin="agent")
    lines = DecisionStore(setup.project, cache=None, trust=setup.ui._trust(setup.workspace)).export()
    assert 2 < sum(len(canonical(line)) + 1 for line in lines) < io.DEFAULT_BUFFER_SIZE
    out, kept = setup.tmp / "shared.jsonl", setup.tmp / "kept.jsonl"
    done = subprocess.run([sys.executable, "-c", B1_SIZE_LIMIT, str(out), str(kept), str(setup.project)], cwd=ROOT,
                          env={**os.environ, "AGENTS_SERVICE_DIR": str(setup.service.directory)}, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 1 and "Traceback" not in done.stderr, done.stderr
    assert not out.exists() and kept.read_bytes() == b""


def test_b1_r20_an_export_whose_file_was_changed_in_place_is_not_answered_as_exported(setup, capsys, monkeypatch):
    """R20: the export read its file back and checked that alone, so a file emptied in place between the write and the
    read back passed, since an empty export verifies, and the command said it exported the log's events while the file
    held none. The bytes read back are held to the bytes written now: such a file fails, and is emptied and removed."""
    opened_one(setup)
    out = setup.tmp / "shared.jsonl"
    real = os.fdopen

    class EmptiedBeforeTheReadBack:  # another process empties the export's file in place just before it is read back
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def __enter__(self):
            self.inner.__enter__()
            return self

        def __exit__(self, *details):
            return self.inner.__exit__(*details)

        def seek(self, *where):
            self.inner.flush()
            os.ftruncate(self.inner.fileno(), 0)
            return self.inner.seek(*where)

    def opened(descriptor, mode="r", *rest, **named):
        handle = real(descriptor, mode, *rest, **named)
        return EmptiedBeforeTheReadBack(handle) if mode == "w+b" else handle

    with monkeypatch.context() as patched:
        patched.setattr(os, "fdopen", opened)
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out))
    assert code == 1 and "exported" not in said
    assert "error: shared_check_failed:" in said and "no longer holds the bytes the export wrote" in said
    assert not out.exists()
    assert exported(setup, capsys)[0] == 0  # without the change the export stands


def failing_own_check(setup) -> str:
    """A log whose export fails its own shared check: a shared signature over a decision with an event this version
    cannot show, its tokens accepted (as in the w3 tests); returns those tokens."""
    owner, decision = opened_one(setup)
    last = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [forge(last, kind="note", uid=decision.id, visibility="closed", body={"text": "x"})])
    page_act(setup, owner, "one", "comment", text="seen")
    return listed_tokens(setup)


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="a directory's write permission, which POSIX keeps and root passes by")
def test_b1_r49_a_failed_export_says_when_its_file_could_not_be_removed(setup, capsys, monkeypatch):
    """R49: when the export's own check failed and its file could not be removed (its directory no longer writable),
    the error still said the file was removed, and the empty file left at --out made the next export answer that the
    output file exists. The check's failure stays the error, and the error now says the file still stands there."""
    tokens = failing_own_check(setup)
    directory = setup.tmp / "out"
    directory.mkdir()
    out = directory / "shared.jsonl"
    real = cli.shared_status

    def checked(*args, **named):
        directory.chmod(0o500)  # the directory takes no change from here on: the file can be emptied, not removed
        return real(*args, **named)

    monkeypatch.setattr(cli, "shared_status", checked)
    try:
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                             "--include-unvouched", tokens)
    finally:
        directory.chmod(0o700)
    assert code == 1 and "error: shared_check_failed: the file it wrote does not pass its own shared check:" in said
    assert "wording_not_shown" in said and "so it was removed" not in said
    assert "could not be removed (Permission denied) and still stands at --out, emptied" in said
    assert out.read_bytes() == b""


@pytest.mark.skipif(os.name == "nt", reason="a rename onto a path that holds a file, which only POSIX does")
def test_b1_r27_a_failed_export_never_removes_a_file_that_took_its_place(setup, capsys, monkeypatch):
    """R27: a failed export looked at --out and then removed it by its name, so a file another process renamed there
    between the two was removed in place of the export's own. What --out names is moved aside first now, under a name
    of the export's own, and removed only when it is the file the export wrote; another file goes back to --out."""
    tokens = failing_own_check(setup)
    out, other = setup.tmp / "shared.jsonl", setup.tmp / "other.txt"
    real_lstat, real_rename = os.lstat, os.rename
    swapped = []

    def swap() -> None:  # the other process's file takes --out's place, once
        if not swapped:
            swapped.append(True)
            other.write_text("another process's file\n", encoding="utf-8")
            real_rename(other, out)

    def looked(path, *rest, **named):
        found = real_lstat(path, *rest, **named)
        if os.fspath(path) == os.fspath(out):
            swap()  # just after the export looked at --out
        return found

    def renamed(source, target, *rest, **named):
        if os.fspath(source) == os.fspath(out):
            swap()  # just before the export moves --out aside
        return real_rename(source, target, *rest, **named)

    with monkeypatch.context() as patched:
        patched.setattr(os, "lstat", looked)
        patched.setattr(os, "rename", renamed)
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                             "--include-unvouched", tokens)
    assert swapped and code == 1 and "error: shared_check_failed:" in said
    assert out.read_text(encoding="utf-8") == "another process's file\n"
    assert [path.name for path in setup.tmp.iterdir() if path.name.endswith(".taken-back")] == []


def test_b1_r4_a_log_whose_first_write_broke_off_gets_the_cores_spec_event_again(setup, capsys):
    """R4: when the first write lost its ask, its spec event counted for nothing but the log's head stood at 1, and the
    next write, which wrote the core's spec event only into a log at 0, wrote none: the log had no core that counted,
    and its export shared no spec body to hold the core's hash to. The writer writes the core's spec event whenever
    none counts now, as the core asks of a write that did not apply, and only then."""
    from src.decisions import spec
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    path.write_bytes(path.read_bytes().split(b"\n")[0] + b"\n")  # the first write's ask is lost: its spec stands alone
    assert store_of(setup).state().addenda == {}
    store_of(setup).apply([ask("two")], origin="agent")
    kinds = [(line["header"]["kind"], (line["body"] or {}).get("addendum")) for line in lines_of(setup.project)]
    assert kinds == [("spec", "0000"), ("spec", "0000"), ("ask", None)]
    state = store_of(setup).state()
    assert state.ok and state.addenda == {"0000": spec.ADDENDA["0000"]} and set(state.keys) == {"two"}
    store_of(setup).apply([ask("three")], origin="agent")
    assert [line["header"]["kind"] for line in lines_of(setup.project)][3:] == ["ask"]  # a counted core: none again
    # The export lists the write that broke off, which the person accepts; it then shares the counted core's body.
    assert exported(setup, capsys)[0] == 1
    assert exported(setup, capsys, "shared.jsonl", "--include-unvouched", listed_tokens(setup))[0] == 0
    shared = [json.loads(line) for line in (setup.tmp / "shared.jsonl").read_text(encoding="utf-8").splitlines()]
    assert shared[1]["body"] == {"addendum": "0000", "hash": spec.ADDENDA["0000"]} and "body" not in shared[0]


def test_b1_r1_a_retry_that_changes_nothing_finishes_a_record_that_lost_its_newline(setup):
    """R1: when an ask lost only its final newline, the writer read it and an ordinary reader did not; a retry of the
    same ask found nothing to change and wrote nothing, so decision_view never showed the decision, however often it
    was retried. Such a retry finishes the record now, and notes the head it shows; it appends no event twice, and a
    tail that is no record is left as it is."""
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    path.write_bytes(path.read_bytes()[:-1])  # the write's last newline is lost
    assert store_of(setup).get("one") is None  # an ordinary read takes the last line for one still being written
    held = lambda: setup.ui.heads.held(setup.workspace)  # noqa: E731
    assert store_of(setup).apply([ask("one")], origin="agent", memory=held)["status"] == "unchanged"
    assert store_of(setup).get("one") is not None and path.read_bytes().endswith(b"}\n")
    assert len(lines_of(setup.project)) == 2  # the spec and the ask, nothing written twice
    path.write_bytes(path.read_bytes()[:-1])  # cut once more: the memory saw the finished record
    assert listed(setup)["head_warning"]["reason"] == "head_lost"
    store_of(setup).apply([ask("one")], origin="agent")
    with path.open("ab") as handle:
        handle.write(b'{"header": {"torn')  # a write cut short: no record
    before = path.read_bytes()
    assert store_of(setup).apply([ask("one")], origin="agent")["status"] == "unchanged"
    assert path.read_bytes() == before


def test_b1_r12_a_signed_write_is_refused_before_its_append_while_the_remembered_head_is_lost(setup):
    """R12: a challenge given at head A stayed good when an unrelated write moved the remembered head to B and the log was
    cut back to A before the owner's touch was sent: the statement and the decision still matched, so the signed answer
    was appended, and the loss of B was said only after it. Under the log's lock, before the append, a signed write is
    held to the remembered head now and refused while the log no longer holds it; an unrelated write the log still
    holds stands in no signature's way."""
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    held = lambda: setup.ui.heads.held(setup.workspace)  # noqa: E731

    def challenged(key: str) -> dict:
        card = card_of(setup.ui.listing("all"), key)  # the tab's read: the daemon remembers the log's head
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
        return {**body, "signed": owner.assertion(setup.ui.sign_challenge(dict(body), SESSION))}

    signed = challenged("one")
    cut = path.read_bytes()
    store_of(setup).apply([ask("three")], origin="agent", memory=held)  # remembered: the log's head moves on
    path.write_bytes(cut)  # and is cut back to the head the challenge named
    with pytest.raises(StoreError) as raised:
        setup.ui.act(signed, SESSION)
    assert raised.value.code == "head_warning" and "nothing was written" in str(raised.value)
    assert path.read_bytes() == cut
    warning = listed(setup)["head_warning"]
    setup.ui.heads.accept(setup.workspace, {"seq": warning["seq"], "hash": warning["hash"]}, store_of(setup).state())
    signed = challenged("one")
    store_of(setup).apply([ask("four")], origin="agent", memory=held)  # an unrelated write the log keeps
    assert setup.ui.act(signed, SESSION)["status"] == "applied"
    assert store_of(setup).get("one").answer["signer"] == owner.key_id


def test_b1_r7_a_head_memory_that_would_outgrow_its_bound_is_kept_as_it_was(setup, monkeypatch):
    """R7: a note could replace the memory's file with one larger than the bound its reads take, so the next read of
    every workspace said the memory could not be used and every registered write was refused. A file that would
    outgrow the bound is not written now: the workspace whose entry does not fit is told so, and the others read and
    write as before."""
    from src.decisions import heads as heads_module
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None
    memory = setup.service.directory / "decision_heads.json"
    monkeypatch.setattr(heads_module, "FILE_MAX_BYTES", memory.stat().st_size + 20)  # room for no second entry
    second = setup.tmp / "second"
    second.mkdir()
    other = setup.registry.register(second)
    DecisionStore(second, cache=None).apply([ask("elsewhere")], origin="agent")
    before = memory.read_bytes()
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == other)
    assert entry["head_warning"]["reason"] == "memory_unavailable"
    assert "would be larger than" in entry["head_warning"]["error"] and memory.read_bytes() == before
    assert listed(setup)["head_warning"] is None  # the first workspace's memory still reads
    held = lambda: setup.ui.heads.held(setup.workspace)  # noqa: E731
    assert store_of(setup).apply([ask("two")], origin="agent", memory=held)["status"] == "applied"


class B1Clock:
    """A monotonic clock the test moves: sleeping moves it on, and nothing else does."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_b1_r35_a_lock_let_go_just_after_the_deadline_is_not_taken(setup, monkeypatch):
    """R35: the lock's retry slept its whole poll even past the deadline and tried once more, so a holder that let go
    just after it was taken for one that let go in time, and the lock was taken late instead of store_busy. The store's
    lock and the head memory's cap each sleep at the deadline and make no attempt after it now. Played on a clock the
    test moves, with polls of 3/32 of a second and a holder that lets go at 0.26 s, after a deadline of 0.25 s."""
    from src import safe_store
    from src.decisions import heads as heads_module
    clock = B1Clock()
    monkeypatch.setattr(safe_store, "time", clock)
    monkeypatch.setattr(safe_store, "LOCK_POLL_SECONDS", 3 / 32)
    attempts = []

    def attempt() -> None:
        attempts.append(clock.now)
        if clock.now < 0.26:
            raise BlockingIOError

    with pytest.raises(StoreError) as raised:
        safe_store._retry_until(0.25, attempt)
    assert raised.value.code == "store_busy" and max(attempts) < 0.25 and clock.now == 0.25
    clock.now = 0.0
    monkeypatch.setattr(heads_module, "time", clock)
    monkeypatch.setattr(heads_module, "_POLL_SECONDS", 3 / 32)
    real = heads_module.file_lock

    def locked(path, *, blocking=True, shared=False):
        if clock.now < 0.26:
            raise BlockingIOError
        return real(path, blocking=blocking, shared=shared)

    monkeypatch.setattr(heads_module, "file_lock", locked)
    warning = setup.ui.heads.check(setup.workspace, store_of(setup).state())
    assert warning["reason"] == "memory_unavailable" and "another process holds its lock" in warning["error"]
    assert clock.now == 0.25


def test_b1_r13_r24_a_moved_checkout_is_held_to_the_head_its_log_was_seen_at_before_the_move(setup, capsys):
    """R13, R24: a checkout registered again under another path kept its earlier id for its signed statements but not
    its remembered head, so when its log had lost a tail the daemon had seen, the first read at the new path took the
    shorter log as a new start: no warning in the tab, a signing challenge given, and an export without
    --despite-head-warning. The memory holds a workspace with no entry of its own to the most recently noted entry of
    its earlier ids now, which the lineage ties to the same directory; a copy, which has none, starts afresh."""
    from src import server
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    page_act(setup, owner, "one", "answer", option="a")  # the daemon notes the head this signed write produced
    seen = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    path.write_bytes(prefix)  # the log loses its tail
    moved = setup.tmp / "project-moved"
    setup.project.rename(moved)
    new_id = setup.registry.register(moved)
    assert setup.registry.earlier(new_id) == (setup.workspace,)
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == new_id)
    assert entry["head_warning"]["reason"] == "head_lost"
    assert entry["head_warning"]["seq"] == seen[setup.workspace]["seq"]
    card = card_of({"workspaces": [entry]}, "two")
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge({"workspace": new_id, "id": card["id"], "action": "answer", "option": "a",
                                 **shown(card)}, SESSION)
    assert raised.value.code == "head_warning"
    store = server._decision_store(moved)
    assert server._decision_read(store, None, None, None, None, 30)["head_warning"]["reason"] == "head_lost"
    code, said = cli_run(capsys, "export", "--workspace", str(moved), "--out", str(setup.tmp / "out.jsonl"))
    assert code == 1 and "error: head_warning:" in said
    # The owner accepts the log as it is at the new path: from then on the new id's own entry holds it.
    setup.ui.heads.accept(new_id, {"seq": entry["head_warning"]["seq"], "hash": entry["head_warning"]["hash"]},
                          store.state(), directory=store.trust.directory)
    assert next(item for item in setup.ui.listing("all")["workspaces"]
                if item["workspace"] == new_id)["head_warning"] is None
    # A copy is another directory, with no earlier id: its own log, cut or not, starts its own memory.
    copy_dir = setup.tmp / "a-copy"
    shutil.copytree(moved, copy_dir)
    (copy_dir / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix[:prefix.index(b"\n") + 1])
    copy_id = setup.registry.register(copy_dir)
    assert next(item for item in setup.ui.listing("all")["workspaces"]
                if item["workspace"] == copy_id)["head_warning"] is None


def test_b1_r10_r26_registering_again_mends_a_lineage_its_first_registration_could_not_write(setup, monkeypatch,
                                                                                              capsys):
    """R10, R26: when a move's registration saved the new id but could not write the lineage, registering again found
    that id and, the id not being new, looked for no earlier one: the log's signed statements, which name the id it had
    before the move, then failed it however often it was registered again. The lineage keeps a directory's ids under
    its mark now (the fifth bot review): a registration that cannot write the file changes nothing the directory's
    earlier registrations recorded, so its log is read under its first id at once, and registering again records the
    new id too, which a statement signed at the new path names after the checkout moves on."""
    from src.daemon import workspaces
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")  # a statement that names the workspace's first id
    moved = setup.tmp / "project-moved"
    setup.project.rename(moved)
    real = workspaces.write_json

    def failing(path, value):
        if Path(path) == setup.registry.lineage_path:
            raise OSError(28, "No space left on device")
        return real(path, value)

    with monkeypatch.context() as patched:
        patched.setattr(workspaces, "write_json", failing)
        new_id = setup.registry.register(moved)  # saved, its lineage not written
    assert setup.registry.earlier(new_id) == (setup.workspace,)
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == new_id)
    assert entry["integrity"] == {"ok": True}  # the statement names an id of the same directory
    marked = json.loads(setup.registry.lineage_path.read_text())["dirs"][workspaces.directory_mark(moved)]["ids"]
    assert new_id not in marked  # what the registration could not write
    assert setup.registry.register(moved) == new_id
    card = card_of(setup.ui.listing("all"), "one")
    body = {"workspace": new_id, "id": card["id"], "action": "comment", "text": "signed at the second path",
            **shown(card)}
    setup.ui.act({**body, "signed": owner.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    third = setup.tmp / "third"
    moved.rename(third)
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, new_id}
    code, said = cli_run(capsys, "verify", "--workspace", str(third))
    assert code == 0 and "integrity: ok" in said


def test_b1_r9_a_log_moved_aside_is_listed_with_its_warning_and_a_never_used_workspace_is_not(setup):
    """R9: the listing left out a workspace whose log held no decision and no event before it looked at the remembered
    head, so a log the daemon had seen and that was moved aside showed neither the warning nor Accept the current log.
    Such a log is listed with its warning now; a workspace that never had a queue stays out, and no head is noted for
    it."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon saw the log
    never = setup.tmp / "never-used"
    never.mkdir()
    unused = setup.registry.register(never)
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    path.rename(setup.tmp / "aside.jsonl")  # the owner moves the log aside
    listing = setup.ui.listing("all")
    entry = next(item for item in listing["workspaces"] if item["workspace"] == setup.workspace)
    assert entry["head_warning"]["reason"] == "head_lost" and entry["head_warning"]["now"] is None
    assert entry["decisions"] == [] and entry["chain_head"]["seq"] == 0
    assert unused not in {item["workspace"] for item in listing["workspaces"]}
    memory = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    assert unused not in memory
    done = setup.ui.accept_head({"workspace": setup.workspace, "seen": {name: entry["head_warning"][name]
                                                                       for name in ("seq", "hash")},
                                 "head": entry["chain_head"], "directory": entry["directory"]}, SESSION)
    assert done["status"] == "accepted" and done["head"]["seq"] == 0
    assert setup.workspace not in {item["workspace"] for item in setup.ui.listing("all")["workspaces"]}


def test_b1_r8_an_acceptance_is_decided_under_the_logs_lock_on_the_log_as_it_is(setup, monkeypatch):
    """R8: Accept the current log took the log's head before the passkey's assertion was checked and wrote that head
    into the memory afterwards; a managed write that landed meanwhile left the memory as it was, since its head was
    lost, so the acceptance remembered the older head and a later cut of that write was never seen. The log is read
    again under its own lock now, the memory changed in the order every write takes the two, and a log that changed
    since the page drew it is refused with content_changed."""
    held = lambda: setup.ui.heads.held(setup.workspace)  # noqa: E731
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent", memory=held)
    path.write_bytes(prefix)  # the log loses the write the daemon saw
    entry = listed(setup)
    lost = entry["head_warning"]
    body = {"workspace": setup.workspace, "seen": {"seq": lost["seq"], "hash": lost["hash"]},
            "head": entry["chain_head"], "directory": entry["directory"]}
    real = setup.ui._head_lost

    def raced(given):
        found = real(given)
        store_of(setup).apply([ask("three")], origin="agent", memory=held)  # lands between the read and the change
        return found

    with monkeypatch.context() as patched:
        patched.setattr(setup.ui, "_head_lost", raced)
        with pytest.raises(StoreError) as raised:
            setup.ui.accept_head(dict(body), SESSION)
    assert raised.value.code == "content_changed"
    memory = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    assert {name: memory[setup.workspace][name] for name in ("seq", "hash")} == body["seen"]  # nothing was accepted
    entry = listed(setup)
    done = setup.ui.accept_head({**body, "head": entry["chain_head"]}, SESSION)  # the log as it is now: accepted
    assert done["head"]["seq"] == entry["chain_head"]["seq"] == 3


def test_b1_r11_a_first_enrollment_never_lands_between_an_unsigned_writes_look_and_its_append(setup, monkeypatch):
    """R11: an unsigned answer looked at whether a passkey was enrolled before it waited for the log's lock, so a first
    enrollment that landed meanwhile still let it append unsigned, after the passkey was enrolled. An unsigned write
    holds the enrollment off from its look to its append now: the enrollment waits for it and lands after it, and
    the unsigned write that comes after the enrollment is refused. The enrollment is seen waiting at the gate before
    the write goes on (T12 of the second bot review of PR 935: a timed join let a late enrollment thread pass for one
    that waited)."""
    from src.decisions.store import DecisionStore as Store
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    options = setup.ui.enroll_challenge(SESSION)
    looked, go, order = threading.Event(), threading.Event(), []
    real_apply = Store.apply
    gate, reached = setup.ui._enrollment, threading.Event()
    real_wait = gate._condition.wait

    def gate_wait(timeout=None):
        if gate._waiting:  # an enrollment waits at the gate
            reached.set()
        return real_wait(timeout)

    def waiting(self, ops, **named):
        if named.get("origin") == "ui" and named.get("signed") is None and not looked.is_set():
            looked.set()  # the write has looked at the enrollment; it waits here as it would for the log's lock
            go.wait(10)
        found = real_apply(self, ops, **named)
        order.append("appended")
        return found

    real_enroll = setup.ui.signers.enroll

    def enrolled(record):
        real_enroll(record)
        order.append("enrolled")

    monkeypatch.setattr(Store, "apply", waiting)
    monkeypatch.setattr(setup.ui.signers, "enroll", enrolled)
    monkeypatch.setattr(gate._condition, "wait", gate_wait)
    card = card_of(setup.ui.listing("all"), "one")
    answer = threading.Thread(target=lambda: setup.ui.act(
        {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}, SESSION))
    answer.start()
    assert looked.wait(10)
    enrolling = threading.Thread(target=lambda: setup.ui.enroll(owner.register(options), SESSION))
    enrolling.start()
    started = time.monotonic()
    while not reached.is_set():  # the enrollment waits for the unsigned write that looked before it
        if not enrolling.is_alive() or time.monotonic() - started > 10:
            go.set()
            pytest.fail("the enrollment finished without waiting at the gate" if not enrolling.is_alive()
                        else "the enrollment did not reach the gate within 10 seconds")
        time.sleep(0.001)
    assert enrolling.is_alive() and order == []
    go.set()
    answer.join(10)
    enrolling.join(10)
    assert not answer.is_alive() and not enrolling.is_alive()
    assert order == ["appended", "enrolled"]
    with pytest.raises(StoreError) as raised:
        page_act(setup, None, "two", "answer", option="a")
    assert raised.value.code == "signature_required"


def test_b1_r2_an_event_this_reader_cannot_show_whole_is_never_shared(setup, capsys, one_asked):
    """R2: an owner-signed comment that says open on a published decision and uses an addendum this reader lacks was
    marked private and shared at once, so the card called it shared and an export carried its body, which this reader
    can neither show nor vouch for. Such an event stays private for this reader now, as the core says (named or not),
    whatever else would share it; a comment of the owner it can show after the same opening is shared as before."""
    owner, uid = one_asked
    page_act(setup, owner, "one", "reveal")  # the owner opens the decision with the enrolled passkey
    page_act(setup, owner, "one", "comment", text="a comment this version shows")
    readable = lines_of(setup.project)[-1]["header"]["seq"]
    decision = daemon_state_of(setup).get("one")
    unreadable = {"text": "a comment a newer version wrote under addendum 0001"}  # whose rules this reader lacks
    item = statements.item(decision, payload={"comment": {"text": unreadable["text"]}})
    written = newer_write(setup, owner, [("comment", uid, unreadable, item, {"visibility": "open", "uses": ["0001"]})],
                          kind="comment", items=[item], prefix=[ADDENDUM_0001])
    seq = written[-1]["header"]["seq"]
    state = daemon_state_of(setup)
    decision = state.get("one")
    assert state.ok and seq in decision.private and seq not in decision.shared
    assert readable in decision.shared  # the owner's own open comment after the opening, shown whole: shared
    history = {entry["seq"]: entry for entry in card_of(setup.ui.listing("all"), "one")["history"]}
    assert history[seq]["shared"] is False and history[readable]["shared"] is True
    tokens = listed_tokens(setup)
    code, text = exported(setup, capsys, "shared.jsonl", "--include-unvouched", tokens)
    assert code == 0, text
    shared = {json.loads(line)["header"]["seq"]: json.loads(line) for line in text.splitlines()}
    assert "body" not in shared[seq] and unreadable["text"] not in text and "body" in shared[readable]


@pytest.mark.parametrize("case", ["next_line_fails", "whole_write_fails_its_statement"])
def test_b1_r34_a_write_that_fails_its_check_registers_no_signer(setup, one_asked, case):
    """R34: when a write opened with a valid signer event and its next line failed its check, the fold stopped without
    taking back what that signer event registered, and so did a whole write that failed its statement in the fold:
    the listing showed the write's signer beside the failure. What a write that fails registered is taken back now,
    as for any write that does not apply: the log holds no signer, and the listing shows none."""
    owner, uid = one_asked
    decision = daemon_state_of(setup).get("one")
    item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}})
    if case == "whole_write_fails_its_statement":
        item = {**item, "revision": item["revision"] + 1}  # signed for another revision: a failure of the log
    written = newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {})],
                          kind="answer", items=[item])
    assert written[0]["header"]["kind"] == "signer"
    if case == "next_line_fails":
        lines = lines_of(setup.project)
        lines[-1]["body"]["text"] = "rewritten after it was signed"  # its commitment no longer holds
        path = setup.project / "data" / "decisions" / "decisions.jsonl"
        path.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    state = daemon_state_of(setup)
    assert not state.ok and state.integrity["seq"] == written[-1]["header"]["seq"]
    assert state.signers == {}
    entry = listed(setup)
    assert entry["integrity"]["ok"] is False and entry["signers"] == []


def test_b1_r33_an_answer_is_calibrated_only_against_the_outcomes_recorded_after_it(setup):
    """R33: the stats took a decision's latest outcome for its current answer, so an answer judged worse, reopened and
    answered again with a confidence of 80 counted as a measured failure of the new answer, which no outcome had
    judged. The current answer is held only to the outcomes recorded after it, by the order of the events; the earlier
    outcome stays in the history."""
    store_of(setup).apply([ask("one")], origin="agent")
    page_act(setup, None, "one", "answer", option="a", confidence=60)
    store_of(setup).apply([{"op": "outcome", "key": "one", "verdict": "worse", "agent": "tester"}], origin="agent")
    page_act(setup, None, "one", "reopen")
    page_act(setup, None, "one", "answer", option="b", confidence=80)
    stats = listed(setup)["stats"]["unsigned"]
    assert stats["answered"] == 1 and stats["overridden"] == 1
    assert stats["calibration"] == {"measured": 0, "mean_confidence": None, "good_share": None}
    assert stats["outcomes"]["overridden"]["worse"] == 0  # the earlier answer's verdict judges no later one
    assert [entry["verdict"] for entry in card_of(setup.ui.listing("all"), "one")["history"]
            if entry["kind"] == "outcome"] == ["worse"]
    store_of(setup).apply([{"op": "outcome", "key": "one", "verdict": "better", "agent": "tester"}], origin="agent")
    stats = listed(setup)["stats"]["unsigned"]
    assert stats["calibration"] == {"measured": 1, "mean_confidence": 80.0, "good_share": 1.0}
    assert stats["outcomes"]["overridden"]["better"] == 1


def b1_signed_items_before_round_one(state, seen):
    """_signed_items as 0712549a wrote it, which kept a copy of each decision's events before every signed item: the
    reference the one walk is held to."""
    import bisect
    from src.decisions import fold as fold_module

    def asked_fields(asks):
        key, fields = None, dict(v.DEFAULTS)
        for event in asks:
            body = event.body
            given, named = body.get("fields"), body.get("key")
            if not fold_module._same(lambda value: v.key("key", value), named) or (key is not None and named != key):
                return None
            if not (isinstance(given, dict) and set(given) <= set(v.FIELDS) and all(
                    fold_module._same(lambda value, name=name: v.STORED_NORMALISERS[name]("fields", value), given[name])
                    for name in given)):
                return None
            key = named
            fields = {**fields, **given}
        return key, fields

    events, firsts = {}, {}
    for event in seen:
        if event.uid is not None and event.seq not in state.not_applied and event.held is None:
            events.setdefault(event.uid, []).append(event)
            firsts.setdefault((event.uid, event.challenge), event.seq)
    found = []
    for event in seen:
        if (event.uid is None or event.body is None or event.header["signature"] is None or event.uid in state.newer
                or event.seq in state.not_applied or not isinstance(event.body.get("item"), dict)):
            continue
        ordered = events[event.uid]
        before = ordered[:bisect.bisect_left([one.seq for one in ordered], firsts[(event.uid, event.challenge)])]
        shown = [one for one in before if one.body is not None]
        item = event.body["item"]
        folded = asked_fields([one for one in shown if one.kind == "ask"])
        whole = (folded is not None and item.get("key") == folded[0] and item.get("revision") == len(shown)
                 and fold_module._matches_wording(item.get("content_hash"), folded[1]))
        found.append((event, [one for one in before if one.body is None], whole))
    return found


def b1_events(rounds: int, seed: int) -> tuple[SimpleNamespace, list]:
    """A shared export's events as the fold sees them, made at random: asks, comments and answers of a few decisions,
    some without their bodies, some signed with challenges a few events share, some without a body held to nothing,
    some of writes that did not apply, and items whose key, revision and wording match the events before them or
    not."""
    import random
    rng = random.Random(seed)
    state = SimpleNamespace(not_applied=set(), newer=set())
    seen, counted = [], {}
    for seq in range(1, rounds + 1):
        uid = rng.choice(["a" * 32, "b" * 32, "c" * 32, None])
        kind = rng.choice(["ask", "ask", "comment", "answer"]) if uid else "spec"
        key = {"a" * 32: "alpha", "b" * 32: "beta", "c" * 32: "gamma"}.get(uid)
        fields = {"title": f"T{rng.randint(0, 2)}", "question": rng.choice(["Q?", "Other?"])}
        body = None if rng.random() < 0.25 else (
            {"key": rng.choice([key, key, "other"]), "fields": fields} if kind == "ask" else {"text": "t"})
        signed = kind != "ask" and rng.random() < 0.6
        if body is not None and signed and rng.random() < 0.9:
            shown = counted.get(uid, 0)
            body["item"] = {"key": rng.choice([key, "other"]), "revision": rng.choice([shown, shown + 1]),
                            "content_hash": statements.content_hash({**v.DEFAULTS, **fields})}
        held = {"why": "signer"} if body is None and signed and rng.random() < 0.2 else None  # only a body-less event
        event = SimpleNamespace(uid=uid, seq=seq, kind=kind, body=body, held=held,
                                challenge=f"c{rng.randint(0, 6)}" if signed else None,
                                header={"signature": {"key_id": "k"} if signed else None})
        if rng.random() < 0.05:
            state.not_applied.add(seq)
        if uid is not None and body is not None:
            counted[uid] = counted.get(uid, 0) + 1
        seen.append(event)
    if rng.random() < 0.3:
        state.newer.add("c" * 32)
    return state, seen


def test_b1_r5_the_shared_signed_items_are_found_in_one_walk_as_before(setup):
    """R5: holding every shared signed item to the file copied its decision's events before it once per item, so a
    decision with thousands of signed comments kept millions of references before the first was read. Each decision is
    walked once now; on 400 random exports the walk finds what the copies found, item by item, and on 3,000 signed
    comments of one decision it takes no memory of the order of their square."""
    import tracemalloc
    from src.decisions import fold as fold_module
    for seed in range(400):
        state, seen = b1_events(60, seed)
        now = [(found[0].seq, [one.seq for one in found[-2]], found[-1]) for found  # its event, hidden ones, whole
               in fold_module._signed_items(state, seen)]
        before = [(event.seq, [one.seq for one in hidden], whole) for event, hidden, whole
                  in b1_signed_items_before_round_one(state, seen)]
        assert now == before, seed
    uid, fields = "d" * 32, {"title": "Plan", "question": "Which?"}
    seen = [SimpleNamespace(uid=uid, seq=1, kind="ask", body={"key": "plan", "fields": fields}, held=None,
                            challenge=None, header={"signature": None})]
    for seq in range(2, 3002):
        item = {"key": "plan", "revision": seq - 1, "content_hash": statements.content_hash({**v.DEFAULTS, **fields})}
        seen.append(SimpleNamespace(uid=uid, seq=seq, kind="comment", body={"text": "x", "item": item}, held=None,
                                    challenge=f"c{seq}", header={"signature": {"key_id": "k"}}))
    state = SimpleNamespace(not_applied=set(), newer=set())
    tracemalloc.start()
    try:
        found = fold_module._signed_items(state, seen)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(found) == 3000 and all(entry[-1] for entry in found)
    assert peak < 8 * 1024 * 1024, peak  # copies of the history before each item took about 40 MiB here


def test_b1_r53_decision_view_reads_the_head_memory_without_changing_it(setup):
    """R53: decision_view is annotated read-only, which lets a client skip asking for it, yet its read noted the log's
    head in the daemon's memory, writing that file and taking its lock to do so. It reads the memory without noting
    now, and still warns of a head the log no longer holds; the writes and the tab's reads note the heads."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the tab's read notes the head
    memory = setup.service.directory / "decision_heads.json"
    before = memory.read_bytes()
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")  # a write the memory did not see
    store = server._decision_store(setup.project)
    assert "head_warning" not in server._decision_read(store, None, None, None, None, 30)
    assert memory.read_bytes() == before  # the read noted nothing
    assert server.TOOL_HINTS["decision_view"]["annotations"].readOnlyHint is True
    path.write_bytes(prefix[:prefix.index(b"\n") + 1])  # the log is cut below the head the tab noted
    warning = server._decision_read(store, None, None, None, None, 30)["head_warning"]
    assert warning["reason"] == "head_lost" and memory.read_bytes() == before


def test_b1_r51_a_file_put_in_place_of_the_one_looked_at_is_refused(setup, capsys, monkeypatch):
    """R51: the path is looked at without following it, then opened; another regular file renamed into its place between
    the two, which the look never saw, is refused, never read as the file named. Here another passkey's key file takes
    the place of the owner's key file that --signer names."""
    owner, _ = opened_one(setup)
    assert exported(setup, capsys)[0] == 0
    shared, key, other = setup.tmp / "shared.jsonl", setup.tmp / "owner.spki", setup.tmp / "other.spki"
    key.write_bytes(owner.spki)
    other.write_bytes(Authenticator().spki)
    real_open = os.open

    def racing(path, flags, *rest, **named):
        if os.fspath(path) == os.fspath(key):
            os.replace(other, key)  # between the look at the path and its open
        return real_open(path, flags, *rest, **named)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", racing)
        code, said = cli_run(capsys, "verify", "--shared", str(shared), "--signer", str(key))
    assert code == 1 and "error: invalid_request: --signer names a file that was replaced while it was opened" in said


def test_b1_r6_a_signer_file_nested_too_deep_is_unreadable_never_a_recursion_error(setup):
    """R6: the signer file is parsed only within its bound of nesting, six levels, the deepest a record holds; a file
    nested thousands of levels deep answers signers_unreadable at once, never a RecursionError of the parser in the
    tab's listing."""
    opened_one(setup)
    (setup.service.directory / "decision_signers.json").write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    signing = setup.ui.listing("all")["signing"]
    assert (signing["enrolled"], signing["readable"], signing["signers"]) == (True, False, [])


def test_b1_r13_of_two_earlier_entries_the_most_recently_noted_holds_a_checkout_moved_twice(setup):
    """R13: a checkout moved twice has two earlier ids; while its newest id has no entry, it is held to the entry its
    lineage noted last, here the head the owner accepted at the second path after a cut, not the longer head the
    first path saw before it, which the cut, accepted, no longer stands for."""
    import time as clock_module
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    start = clock_module.time()
    setup.ui.clock = lambda: start
    assert listed(setup)["head_warning"] is None  # the first path's id remembers the longer head
    second = setup.tmp / "second"
    setup.project.rename(second)
    second_id = setup.registry.register(second)
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # the owner cuts the log at the second path
    setup.ui.clock = lambda: start + 600
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == second_id)
    warning = entry["head_warning"]
    assert warning["reason"] == "head_lost"
    setup.ui.accept_head({"workspace": second_id, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
                          "head": entry["chain_head"], "directory": entry["directory"]},
                         SESSION)  # and accepts it as it is there, ten minutes later
    third = setup.tmp / "third"
    second.rename(third)
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, second_id}
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == third_id)
    assert entry["head_warning"] is None


def test_b1_r2_a_reveal_this_reader_cannot_show_whole_is_not_shared_itself(setup, one_asked):
    """R2: the owner's reveal that uses an addendum this reader lacks stays private for it too, as the core says of such
    an event, named or not: it is not shared with what it names. Nor is what it names, since the core's decision of the
    second round (test_b2_t5_...): such a reveal names nothing for this reader."""
    owner, uid = one_asked
    decision = daemon_state_of(setup).get("one")
    named = [hashed for _, hashed in decision.entries]
    item = statements.item(decision, payload={"reveal": {"entries": named}})
    written = newer_write(setup, owner, [("reveal", uid, {"by": "ui", "entries": named}, item,
                                          {"visibility": "open", "uses": ["0001"]})],
                          kind="reveal", items=[item], prefix=[ADDENDUM_0001])
    seq = written[-1]["header"]["seq"]
    state = daemon_state_of(setup)
    decision = state.get("one")
    assert state.ok and seq in decision.private and seq not in decision.shared
    assert not decision.shared and decision.published is False


# --- the second bot review of PR 935 ------------------------------------------------------------------------------


def test_b2_s1_an_origin_events_time_is_its_statements(setup, capsys):
    """S1 of the second bot review of PR 935: the core holds every signed event's header time to its statement's, an
    origin event's too, but the reader returned from an origin event before that check, so a process that rewrote the
    time of a copied origin event and chained the tail again kept a log that verified. The time is held to the
    statement's now, and the writer copies an origin event with the time of the statement that added the origin, which
    was signed before the write that copies it, where it used to give it that write's time."""
    store_of(setup).apply([ask("one"), ask("two")], origin="agent")
    owner = Authenticator(counter=False)
    start = time.time()
    setup.ui.clock = lambda: start
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed at the first port")
    setup.service.port = 8766  # the daemon moved: the passkey adds its new origin
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    setup.ui.add_origin({"signed": owner.assertion(given, origin="http://localhost:8766")}, SESSION)
    setup.ui.clock = lambda: start + 3600  # an hour later, the first signature there copies the origin event
    card = card_of(setup.ui.listing("all"), "two")
    body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    signed = owner.assertion(setup.ui.sign_challenge(dict(body), SESSION), origin="http://localhost:8766")
    setup.ui.act({**body, "signed": signed}, SESSION)
    lines = lines_of(setup.project)
    origin, answer = lines[-2], lines[-1]
    assert (origin["header"]["kind"], answer["header"]["kind"]) == ("origin", "answer")
    assert origin["header"]["at"] == origin["body"]["statement"]["at"] == v.iso(start)
    assert answer["header"]["at"] == answer["body"]["statement"]["at"] == v.iso(start + 3600)
    assert verified(capsys, "--workspace", str(setup.project))[0] == 0
    # A process that gives the copied origin event its write's time and chains the tail again: the log fails there.
    lines[-2]["header"]["at"] = answer["header"]["at"]
    write_lines(setup.project, rechain(lines, len(lines) - 2))
    state = store_of(setup).state()
    assert state.integrity["ok"] is False and state.integrity["reason"] == "statement_mismatch"
    assert state.integrity["seq"] == origin["header"]["seq"]
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and "statement_mismatch" in out


def test_b2_r30_the_core_names_the_bytes_the_workspace_digest_is_taken_of(setup):
    """R30 of the first bot review of PR 935, a core decision: the core said a statement's workspace is the digest of the
    daemon's registry id without naming its bytes, so a verifier written from the core alone could hash the id's
    canonical JSON, with its quotes, and refuse every workspace. The core names the UTF-8 bytes of the id's text now,
    which the code hashes."""
    core_says("`workspace`: the SHA-256 digest of the UTF-8 bytes of the daemon's registry id of the workspace (its "
              "text, without quotes), written `sha256:<hex>`, never a path.")
    identity = setup.workspace
    expected = "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    assert statements.workspace_digest(identity) == expected
    assert expected != "sha256:" + hashlib.sha256(canonical(identity)).hexdigest()  # not the id's JSON, quotes and all
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed")
    assert lines_of(setup.project)[-1]["body"]["statement"]["workspace"] == expected


def test_b2_t5_an_owner_reveal_this_reader_cannot_show_whole_names_nothing_and_its_export_verifies(setup, capsys,
                                                                                                  one_asked):
    """T5 of the second bot review of PR 935, and the second half of R2 of the first, a core decision: the owner's reveal
    written under an addendum this reader lacks stayed private but shared what it named, so the export carried the
    ask's body that only that reveal vouched for, while the export's reader, which holds the reveal without its body,
    takes it as naming nothing: the export failed its own check (body_not_vouched) and was removed. The core says now
    that such a reveal names nothing for this reader: the fold shares none of what it names, so the export holds none
    of it and both checks accept it; the entries are shared once the owner publishes them, and a reveal this reader
    shows whole, the control, shares its decision's ask as before."""
    owner, uid = one_asked
    store_of(setup).apply([ask("two", question="The control's question?")], origin="agent")
    decision = daemon_state_of(setup).get("one")
    named = [hashed for _, hashed in decision.entries]
    item = statements.item(decision, payload={"reveal": {"entries": named}})
    written = newer_write(setup, owner, [("reveal", uid, {"by": "ui", "entries": named}, item,
                                          {"visibility": "open", "uses": ["0001"]})],
                          kind="reveal", items=[item], prefix=[ADDENDUM_0001])
    seq = written[-1]["header"]["seq"]
    state = daemon_state_of(setup)
    decision = state.get("one")
    asked = [place for place, _ in decision.entries if place != seq]
    assert state.ok and uid in state.opened and seq in decision.private and asked
    assert not decision.shared and decision.published is False
    assert card_of(setup.ui.listing("all"), "one")["unpublished"] == len(asked)
    page_act(setup, owner, "two", "reveal")  # the control: the owner opens the other decision in the tab
    control = [place for place, _ in daemon_state_of(setup).get("two").entries]

    def export_and_verify(name: str, *accepted: str) -> dict[int, dict]:
        out = setup.tmp / name
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                             "--include-unvouched", listed_tokens(setup), *accepted)
        assert code == 0 and out.exists(), said
        code, said = verified(capsys, "--shared", str(out), *accepted)
        assert code == 0, said
        return {json.loads(line)["header"]["seq"]: json.loads(line) for line in out.read_text().splitlines()}

    shared = export_and_verify("unreadable.jsonl")
    assert not any("body" in shared[place] for place in [*asked, seq]) and "First question?" not in json.dumps(shared)
    assert all("body" in shared[place] for place in control)
    page_act(setup, owner, "one", "publish")  # another publish of the enrolled passkey shares them
    assert set(asked) <= daemon_state_of(setup).get("one").shared
    # The publish signs the decision's revision, which counts the reveal the file shows without its body: the person
    # reads that and accepts it, as the core's count rule asks.
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "first.jsonl"),
                         "--include-unvouched", listed_tokens(setup))
    assert code == 1 and f"--accept-unshown {seq} to accept it" in said
    shared = export_and_verify("published.jsonl", "--accept-unshown", str(seq))
    assert all("body" in shared[place] for place in asked) and "body" not in shared[seq]


def test_b2_t3_a_log_moved_aside_while_the_head_memory_cannot_be_read_is_listed_with_that_warning(setup):
    """T3 of the second bot review of PR 935: a workspace with no queue was listed only when the memory of heads said its
    log lost a head, so with that memory unreadable a log moved aside was left out, and the tab could say that nothing
    waits without saying that it could not check that log. Such a workspace is listed with the memory's warning now;
    with the memory readable again, a workspace that never had a queue stays out, as before."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon saw the log
    never = setup.tmp / "never-used"
    never.mkdir()
    unused = setup.registry.register(never)
    (setup.project / "data" / "decisions" / "decisions.jsonl").rename(setup.tmp / "aside.jsonl")  # moved aside
    memory = setup.service.directory / "decision_heads.json"
    kept = memory.read_bytes()
    memory.write_text("{not json", encoding="utf-8")  # and the memory cannot be read
    listing = setup.ui.listing("all")
    entries = {item["workspace"]: item for item in listing["workspaces"]}
    assert entries[setup.workspace]["head_warning"]["reason"] == "memory_unavailable"
    assert entries[setup.workspace]["decisions"] == [] and entries[setup.workspace]["chain_head"]["seq"] == 0
    assert entries[unused]["head_warning"]["reason"] == "memory_unavailable"  # nor can it tell this one was never used
    memory.write_bytes(kept)
    entries = {item["workspace"]: item for item in setup.ui.listing("all")["workspaces"]}
    assert entries[setup.workspace]["head_warning"]["reason"] == "head_lost" and unused not in entries
    assert unused not in json.loads(memory.read_text(encoding="utf-8"))["heads"]


def test_b2_t4_verify_and_export_read_the_log_again_before_they_say_a_head_was_lost(setup, capsys, monkeypatch):
    """T4 of the second bot review of PR 935: verify and export folded the log, then read the daemon's memory of heads;
    an import of the command line that landed in between noted its newer head, which the earlier fold did not hold, so
    verify printed a rewritten end that was not there and export refused and wrote nothing. Both read the log again now
    before they say that, and print or write the fold the warning was checked against; a log that really lost the
    head is still refused, and its warning still stands."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon remembers the log's head
    asks = setup.tmp / "asks.json"
    real_read = DecisionStore.read

    def overtaken(name: str):
        """The first read of the log returns what it held, and an import lands right after it."""
        state = {"landed": False}

        def read(self):
            found = real_read(self)
            if not state["landed"]:
                state["landed"] = True
                asks.write_text(json.dumps([ask(name)]), encoding="utf-8")
                assert cli.import_file(asks, setup.project)[1] is None  # it notes the head it produced
            return found
        return read

    monkeypatch.setattr(DecisionStore, "read", overtaken("two"))
    code, said = cli_run(capsys, "verify", "--workspace", str(setup.project))
    assert code == 0 and "head warning" not in said and said.startswith("log: 3 events")
    monkeypatch.setattr(DecisionStore, "read", overtaken("three"))
    out = setup.tmp / "shared.jsonl"
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out))
    assert code == 0 and said.startswith("exported 4 events"), said
    monkeypatch.setattr(DecisionStore, "read", real_read)
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    path.write_bytes(b"".join(line + b"\n" for line in path.read_bytes().split(b"\n")[:2]))  # a real cut
    code, said = cli_run(capsys, "verify", "--workspace", str(setup.project))
    assert code == 0 and "head warning: the daemon saw event 4 of this log" in said
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "cut.jsonl"))
    assert code == 1 and "error: head_warning:" in said


def test_b2_t8_a_signer_file_that_holds_null_is_unreadable_never_an_empty_list(setup):
    """T8 of the second bot review of PR 935: the signer file's reader took JSON null for no file, so a file holding null
    read as no signer while the file's presence still made a passkey enrolled: the tab showed an enrolled passkey whose
    file reads fine, and signing failed with no_signer instead of saying that the file needs mending. Null is
    signers_unreadable now, as any other form the file must not have; no file is still no signer."""
    from src.decisions.signers import SignerBook
    book = SignerBook(setup.service.directory)
    assert book.signers() == [] and not book.enrolled()
    (setup.service.directory / "decision_signers.json").write_text("null\n", encoding="utf-8")
    with pytest.raises(StoreError) as raised:
        book.signers()
    assert raised.value.code == "signers_unreadable"
    signing = setup.ui.listing("all")["signing"]
    assert (signing["enrolled"], signing["readable"], signing["signers"]) == (True, False, [])
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge({"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a",
                                 **shown(card)}, SESSION)
    assert raised.value.code == "signers_unreadable"


def test_b2_t7_of_two_earlier_entries_noted_in_one_second_the_later_holds_a_checkout_moved_twice(setup):
    """T7 of the second bot review of PR 935: the entries of a moved checkout's earlier ids were ordered by their noted
    time, whole seconds, then by the longer head, so when the owner accepted a cut at the second path in the same second
    the first path's longer head was noted, the third path was held to that longer head again and warned of the cut the
    owner had accepted. Each note and acceptance carries the order it was written in now, which decides between two
    entries of one second; the head the owner accepted holds."""
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    start = time.time()
    setup.ui.clock = lambda: start  # every note and the acceptance in the same second
    assert listed(setup)["head_warning"] is None  # the first path's id remembers the longer head
    second = setup.tmp / "second"
    setup.project.rename(second)
    second_id = setup.registry.register(second)
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # the owner cuts the log at the second path
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == second_id)
    warning = entry["head_warning"]
    assert warning["reason"] == "head_lost"
    setup.ui.accept_head({"workspace": second_id, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
                          "head": entry["chain_head"], "directory": entry["directory"]},
                         SESSION)  # and accepts it as it is there, in that second
    memory = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    assert memory[setup.workspace]["at"] == memory[second_id]["at"] and memory[setup.workspace]["seq"] == 3
    assert memory[second_id]["seq"] == 2  # the later of the two, noted in the same second
    third = setup.tmp / "third"
    second.rename(third)
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, second_id}
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == third_id)
    assert entry["head_warning"] is None


def test_b2_t9_an_acceptance_of_a_missing_log_refuses_a_write_that_created_it_meanwhile(setup, monkeypatch):
    """T9 of the second bot review of PR 935, and the architecture finding beside it: Accept the current log reads the
    log again under its lock, but a log that is not there has no lock, so a write of decision_update that created it
    after that read and before the memory changed was taken in silently: the write left the remembered head as it was,
    since the new log did not hold it, and the acceptance then remembered an empty log the owner was shown while the log
    held that write. The log is read once more under the memory's lock now, which every write holds through its
    append, and such a write is refused with content_changed; the log as it is then is accepted."""
    held = lambda: setup.ui.heads.held(setup.workspace)  # noqa: E731
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the daemon saw the log
    (setup.project / "data" / "decisions" / "decisions.jsonl").rename(setup.tmp / "aside.jsonl")  # moved aside
    entry = listed(setup)
    lost = entry["head_warning"]
    assert lost["reason"] == "head_lost" and entry["chain_head"]["seq"] == 0
    body = {"workspace": setup.workspace, "seen": {"seq": lost["seq"], "hash": lost["hash"]}, "head": entry["chain_head"],
            "directory": entry["directory"]}
    real = setup.ui.heads.accept

    def raced(*args, **named):
        assert store_of(setup).apply([ask("two")], origin="agent", memory=held)["head_warning"]["reason"] == "head_lost"
        return real(*args, **named)  # the write created the log after the acceptance read it as not there

    with monkeypatch.context() as patched:
        patched.setattr(setup.ui.heads, "accept", raced)
        with pytest.raises(StoreError) as raised:
            setup.ui.accept_head(dict(body), SESSION)
    assert raised.value.code == "content_changed"
    memory = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    assert {name: memory[setup.workspace][name] for name in ("seq", "hash")} == body["seen"]  # nothing was accepted
    entry = listed(setup)
    assert entry["head_warning"]["reason"] == "head_lost" and entry["chain_head"]["seq"] == 2
    done = setup.ui.accept_head({**body, "head": entry["chain_head"]}, SESSION)  # the log as it is now: accepted
    assert done["head"]["seq"] == 2 and listed(setup)["head_warning"] is None


def test_b2_t14_a_checkout_moved_back_to_its_first_path_keeps_the_id_it_had_between(setup, capsys):
    """T14 of the second bot review of PR 935, its architecture finding: a checkout moved to a second path got a new id
    tied to its first, and the owner's statements there named that id; moved back, it was registered again under its
    first id, whose lineage entry stood, so the registry looked for no earlier id and the log's reader refused the
    statement as one for another workspace: writes and the export failed, and registering again did not mend it. Every
    registration looks for the directory's ids that no longer resolve now, so the first id keeps the second."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    first, second = setup.project, setup.tmp / "second"
    first.rename(second)
    second_id = setup.registry.register(second)
    assert setup.registry.earlier(second_id) == (setup.workspace,)
    card = card_of(setup.ui.listing("all"), "one")
    body = {"workspace": second_id, "id": card["id"], "action": "comment", "text": "signed at the second path",
            **shown(card)}
    setup.ui.act({**body, "signed": owner.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    assert lines_of(second)[-1]["body"]["statement"]["workspace"] == statements.workspace_digest(second_id)
    second.rename(first)  # the checkout comes back to its first path
    assert setup.registry.register(first) == setup.workspace
    assert second_id in setup.registry.earlier(setup.workspace)
    state = daemon_state_of(setup)
    assert state.ok, state.integrity
    code, said = cli_run(capsys, "verify", "--workspace", str(first))
    assert code == 0 and "integrity: ok" in said
    page_act(setup, owner, "one", "comment", text="signed at the first path again")
    assert daemon_state_of(setup).ok


def b2_held_before_round_two(state, seen, accepted):
    """_held_to_the_file as ec1890d5 wrote it, a record per event without a body and signed item after it: the reference
    the records of each such event are held to."""
    failure, uncounted, unshown = None, set(), set()
    for event, hidden, whole in b1_signed_items_before_round_one(state, seen):
        if whole:
            uncounted.update((one.seq, event.seq) for one in hidden)
            continue
        unshown.update((one.seq, event.seq, one.seq in accepted) for one in hidden)
        if failure is not None:
            continue
        refused = [one.seq for one in hidden if one.seq not in accepted]
        if refused:
            failure = ("wording_not_shown", event.seq, tuple(refused))
            continue
        if hidden:
            continue
        failure = ("statement_mismatch", event.seq, ())
    return failure, uncounted, unshown


def test_b2_t6_events_without_a_body_before_many_signed_items_are_named_once_each(capsys):
    """T6 of the second bot review of PR 935: holding the shared signed items to the file copied the events without a
    body before each item, and kept a record for every such event and item, so an export of a thousand events without a
    body followed by a thousand signed items of one decision kept a million records, which the 8 MiB cap does not bound,
    and verify printed each event's line with every item's seq. Each decision keeps one list of those events now, each
    item where its own run of them ends, and each event is named once with the first twenty items after it and how many
    more there are; on 400 random exports that is what the records of every pair said."""
    import tracemalloc
    from src.decisions import fold as fold_module
    fields = {"title": "Plan", "question": "Which?"}
    content = statements.content_hash({**v.DEFAULTS, **fields})

    def decision(uid: str, start: int, hidden: int, signed: int, counted: bool) -> list:
        made = [SimpleNamespace(uid=uid, seq=start, kind="ask", body={"key": "plan", "fields": fields}, held=None,
                                challenge=None, header={"signature": None})]
        made += [SimpleNamespace(uid=uid, seq=start + 1 + index, kind="comment", body=None, held=None, challenge=None,
                                 header={"signature": None}) for index in range(hidden)]
        for index in range(signed):
            revision = 1 + index + (0 if counted else hidden)
            made.append(SimpleNamespace(uid=uid, seq=start + 1 + hidden + index, kind="comment", held=None,
                                        body={"text": "x", "item": {"key": "plan", "revision": revision,
                                                                    "content_hash": content}},
                                        challenge=f"{uid[0]}{index}", header={"signature": {"key_id": "k"}}))
        return made

    seen = decision("a" * 32, 1, 1000, 1000, True) + decision("b" * 32, 2002, 1000, 1000, False)
    folded = fold_module.Folded()
    tracemalloc.start()
    try:
        fold_module._held_to_the_file(folded, seen, frozenset())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024, peak  # the records of every pair took hundreds of MiB here
    assert len(folded.uncounted) == len(folded.unshown) == 1000
    assert all(item["signed"] == list(range(1002, 1022)) and item["more"] == 980 for item in folded.uncounted)
    assert folded.integrity["reason"] == "wording_not_shown" and folded.integrity["seq"] == 3003
    lines = cli.uncounted_lines(folded) + cli.unshown_lines(folded)
    assert len(lines) == 2002 and max(len(line) for line in lines) < 400
    assert lines[1] == ("  seq 2 (comment) comes without its body, and this reader takes it as one the signatures at seq "
                        + ", ".join(map(str, range(1002, 1022))) + " and 980 more after them do not count, since their "
                        "revisions count exactly the events of its decision that come with their bodies")
    for seed in range(400):
        state, seen = b1_events(60, seed)
        accepted = {event.seq for event in seen if event.body is None and seed % 3 and event.seq % 2}
        reference = b2_held_before_round_two(state, seen, accepted)
        folded = fold_module.Folded()
        folded.not_applied, folded.newer = {seq: "x" for seq in state.not_applied}, set(state.newer)
        fold_module._held_to_the_file(folded, seen, frozenset(accepted))
        assert all(item["more"] == 0 for item in folded.uncounted + folded.unshown), seed
        assert {(item["seq"], signed) for item in folded.uncounted for signed in item["signed"]} == reference[1], seed
        assert {(item["seq"], signed, item["accepted"]) for item in folded.unshown
                for signed in item["signed"]} == reference[2], seed
        failure = None if folded.ok else folded.integrity
        assert (failure and (failure["reason"], failure["seq"])) == (reference[0] and reference[0][:2]), seed
        if reference[0] and reference[0][0] == "wording_not_shown":
            assert f"--accept-unshown {','.join(map(str, reference[0][2]))} to" in failure["error"], seed


def test_b2_r2_an_answer_signed_with_a_reveal_this_reader_cannot_show_whole_is_not_shared(setup, capsys, one_asked):
    """The second half of R2 of the first bot review of PR 935, a core decision, for what a reveal signs with its own
    statement: the owner's answer that opens its decision, signed with reveal: true, beside a reveal written under an
    addendum this reader lacks. That reveal is no sharing event of the enrolled passkey for this reader, so nothing it
    signs with its statement is shared, the answer it opened with included: the export holds the answer without its
    body, as the export's reader, which holds the reveal without its body, reads it, and both checks accept the file."""
    owner, uid = one_asked
    decision = daemon_state_of(setup).get("one")
    named = [hashed for _, hashed in decision.entries]
    item = statements.item(decision, payload={"answer": {"option": "a", "text": ""}, "reveal": {"entries": named}})
    written = newer_write(setup, owner, [("answer", uid, {"option": "a", "text": "", "by": "ui"}, item, {}),
                                         ("reveal", uid, {"by": "ui", "entries": named}, item,
                                          {"visibility": "open", "uses": ["0001"]})],
                          kind="answer", items=[item], extra={"reveal": True}, prefix=[ADDENDUM_0001])
    answer, reveal = (line["header"]["seq"] for line in written[-2:])
    state = daemon_state_of(setup)
    decision = state.get("one")
    assert state.ok and uid in state.opened and reveal in decision.private and answer not in decision.private
    assert not decision.shared and decision.answer["option"] == "a"
    out = setup.tmp / "answered.jsonl"
    code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                         "--include-unvouched", listed_tokens(setup))
    assert code == 0 and out.exists(), said
    lines = {json.loads(line)["header"]["seq"]: json.loads(line) for line in out.read_text().splitlines()}
    assert "body" not in lines[answer] and "body" not in lines[reveal]
    code, said = verified(capsys, "--shared", str(out))
    assert code == 0, said


# --- the third bot review of PR 935 -------------------------------------------------------------------------------


def test_b3_u1_an_acceptance_of_the_current_log_is_signed_only_at_an_origin_the_passkey_recorded(setup):
    """U1 of the third bot review of PR 935: after the daemon's port moved, every signed action answered
    origin_unrecorded until the owner added the new address, but accepting the current log took an assertion made
    there: its challenge was given at the new address, and the route held the assertion to the daemon's origin without
    asking whether the passkey had recorded it, so a touch at an address the owner never added changed the remembered
    head. Both refuse it now, a challenge given before the move included, and once the owner adds the address the
    acceptance is signed there."""
    store_of(setup).apply([ask("deploy.window")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    before = lines_of(setup.project)
    page_act(setup, owner, "deploy.window", "answer", option="b")
    write_lines(setup.project, before)  # the answer is cut off: the log no longer holds the head the daemon saw
    entry = listed(setup)
    warning = entry["head_warning"]
    body = {"workspace": setup.workspace, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
            "head": entry["chain_head"], "directory": entry["directory"]}
    early = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)  # given before the port moved
    setup.service.port = 8766  # the daemon moved
    moved = "http://localhost:8766"
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    assert raised.value.code == "origin_unrecorded"
    with pytest.raises(StoreError) as raised:  # signed at the new address, which the passkey has not recorded
        setup.ui.accept_head({**body, "signed": owner.assertion(early, origin=moved)}, SESSION)
    assert raised.value.code == "origin_unrecorded"
    assert listed(setup)["head_warning"] == warning  # nothing was accepted
    given = setup.ui.sign_challenge({"action": "origin"}, SESSION)
    assert setup.ui.add_origin({"signed": owner.assertion(given, origin=moved)}, SESSION)["status"] == "added"
    given = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    done = setup.ui.accept_head({**body, "signed": owner.assertion(given, origin=moved)}, SESSION)
    assert done["status"] == "accepted" and listed(setup)["head_warning"] is None


def test_b3_v2_decision_view_answers_from_the_fold_its_head_warning_was_checked_against(setup, monkeypatch):
    """V2 of the third bot review of PR 935: when a write overtook decision_view's first read, the head memory read the
    log again before it warned, but the answer gave the first read's head and queue beside a warning about the second:
    here the first read holds two events, the memory remembers a third that a repair replaced, and the answer said the
    log ends at seq 2 while its warning named the hash the log holds at seq 3. The answer is the read the warning was
    checked against now, its head, its integrity and its queue, and the read still notes nothing."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store = server._decision_store(setup.project)
    first = store.state()  # what decision_view's first read holds: two events
    store_of(setup).apply([ask("two")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the tab's read notes the third event
    path.write_bytes(prefix)
    store_of(setup).apply([ask("three")], origin="agent")  # a repair puts another third event in its place
    memory = setup.service.directory / "decision_heads.json"
    remembered = memory.read_bytes()
    replaced = lines_of(setup.project)[-1]["header"]
    reads = []

    def overtaken():
        reads.append(len(reads))
        return first if len(reads) == 1 else type(store).state(store)

    monkeypatch.setattr(store, "state", overtaken)
    view = server._decision_read(store, None, "all", None, None, 10)
    assert reads  # the stale first read was served; how often the log is read again is the answer's own affair
    now = digest(canonical(replaced))
    assert view["head_warning"]["reason"] == "head_lost" and view["head_warning"]["now"] == now
    assert view["chain_head"] == {"seq": replaced["seq"], "hash": now} and view["integrity"] == {"ok": True}
    assert sorted(item["key"] for item in view["items"]) == ["one", "three"]
    assert memory.read_bytes() == remembered  # read-only still


def test_b3_v5_another_directory_registered_where_a_checkout_was_keeps_none_of_the_ids_it_brought(setup, capsys):
    """V5 of the third bot review of PR 935, its architecture finding: a checkout moved to a second path kept its first
    id there; once it moved on and another directory was registered at the second path, the path's id kept that first
    id although the directory mark of its entry changed, so a copy of the log the owner signed at the first path
    verified there as this workspace's, which the same-directory rule of the lineage refuses to a copy. An entry keeps
    its earlier ids only for the directory it was noted for now: the other directory takes the path's id and none of
    the ids the checkout brought, and the checkout keeps all of them at its third path."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed at the first path")
    first, second, third = setup.project, setup.tmp / "second", setup.tmp / "third"
    first.rename(second)
    second_id = setup.registry.register(second)
    assert setup.registry.earlier(second_id) == (setup.workspace,)
    second.rename(third)  # the checkout moves on
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, second_id}
    (second / "data" / "decisions").mkdir(parents=True)  # another directory at the second path, with a copy of the log
    shutil.copyfile(third / "data" / "decisions" / "decisions.jsonl", second / "data" / "decisions" / "decisions.jsonl")
    assert setup.registry.register(second) == second_id
    assert setup.registry.earlier(second_id) == ()
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == second_id)
    assert entry["integrity"]["reason"] == "statement_mismatch" and entry["earlier_ids"] == []
    code, said = cli_run(capsys, "verify", "--workspace", str(second))
    assert code == 1 and "statement_mismatch" in said
    code, said = cli_run(capsys, "verify", "--workspace", str(third))  # the checkout itself
    assert code == 0 and "integrity: ok" in said


# --- the fourth bot review of PR 935 ------------------------------------------------------------------------------


def b4_accept_at_the_old_path(setup) -> None:
    """The owner accepts, as it is, the log of the directory that now stands at the path the checkout left, which the
    listing shows with its warning: the head the daemon saw there before the move."""
    old = listed(setup)
    lost = old["head_warning"]
    assert lost["reason"] == "head_lost"
    setup.ui.accept_head({"workspace": setup.workspace, "seen": {"seq": lost["seq"], "hash": lost["hash"]},
                          "head": old["chain_head"], "directory": old["directory"]}, SESSION)


def b4_entry(setup, identity: str) -> dict:
    return next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == identity)


def test_b4_w1_an_acceptance_at_the_path_a_checkout_left_keeps_the_head_the_checkout_is_held_to(setup, capsys):
    """W1 of the fourth bot review of PR 935, its major finding: a checkout registered at a second path had no entry of
    its own in the daemon's memory of heads until a read there moved past the head it inherited, and was held to the
    newest entry of its earlier ids, its first path's among them. Another directory at the first path, whose log the
    owner accepted there as it is (empty, so its head is the genesis every log holds), replaced that entry, so a tail
    the checkout lost at the second path before such a read went unseen, and the next read took the shorter log as its
    head. The registration at the second path gives the checkout an entry of its own now, a copy of the head its log
    was seen at with the time it was seen, which the acceptance at the first path does not change."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    setup.ui.clock = lambda: time.time() - 3600  # the tab's read notes the longer head an hour ago
    seen = listed(setup)["chain_head"]
    noted = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    second = setup.tmp / "second"
    setup.project.rename(second)
    second_id = setup.registry.register(second)
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # a tail lost at the second path
    setup.project.mkdir()  # another directory at the first path, with no log
    b4_accept_at_the_old_path(setup)
    entry = b4_entry(setup, second_id)
    warning = entry["head_warning"]
    assert warning is not None and warning["reason"] == "head_lost"
    assert {"seq": warning["seq"], "hash": warning["hash"]} == seen and warning["at"] == noted[setup.workspace]["at"]
    view = server._decision_read(server._decision_store(second), None, None, None, None, 30)
    assert view["head_warning"]["reason"] == "head_lost"
    code, said = cli_run(capsys, "export", "--workspace", str(second), "--out", str(setup.tmp / "out.jsonl"))
    assert code == 1 and "error: head_warning:" in said


def test_b4_w5_a_moved_checkout_is_held_to_its_own_head_whatever_the_directory_at_its_old_path_writes(setup):
    """W5 of the fourth bot review of PR 935, its architecture finding: a moved checkout whose log had not moved past
    the head it inherited got no entry of its own from a read, and stayed held to the newest entry of its earlier ids,
    which the directory now at its old path writes. Once the owner accepted that directory's log and it took writes,
    the intact checkout was warned of a head its log never held, so nothing was signed there until the owner accepted
    its log too; moved on to a third path, it was held to that directory's head again, through the old id its second
    id's lineage brings. Each registration gives the checkout an entry of its own now, copied only from the ids tied to
    its directory at that registration, so neither path warns."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the tab's read notes the head
    second = setup.tmp / "second"
    setup.project.rename(second)
    second_id = setup.registry.register(second)
    setup.project.mkdir()  # another directory at the old path
    b4_accept_at_the_old_path(setup)
    other = DecisionStore(setup.project, cache=None, trust=setup.ui._trust(setup.workspace))
    written = other.apply([ask("y1"), ask("y2"), ask("y3")], origin="agent",
                          memory=lambda: setup.ui.heads.held(setup.workspace))
    assert "head_warning" not in written and listed(setup)["head_warning"] is None  # noted under the old path's id
    entry = b4_entry(setup, second_id)
    assert entry["head_warning"] is None and entry["integrity"] == {"ok": True}
    assert "head_warning" not in server._decision_read(server._decision_store(second), None, None, None, None, 30)
    third = setup.tmp / "third"
    second.rename(third)
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, second_id}  # the old id comes with the second's
    assert b4_entry(setup, third_id)["head_warning"] is None


def test_b4_w5_a_read_gives_a_moved_checkout_its_own_head_when_its_registration_could_not(setup):
    """W5 of the fourth bot review of PR 935: a read of a moved checkout that found its log still at the head it
    inherited noted nothing, so while the memory had no entry of the checkout's own, what it was held to went on
    following its old path's id, whatever the directory there was accepted at later. When the memory cannot be used at
    the registration (another holder of its lock, here), the first read that finds the log holding the inherited head
    gives the checkout an entry of its own now, and a tail lost after it is still seen once the old path's log is
    accepted."""
    from src.file_lock import file_lock
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    seen = listed(setup)["chain_head"]
    second = setup.tmp / "second"
    setup.project.rename(second)
    with file_lock(setup.service.directory / "decision_heads.json.lock"):
        second_id = setup.registry.register(second)  # registered all the same, its head memory not taken
    assert setup.registry.earlier(second_id) == (setup.workspace,)
    memory = json.loads((setup.service.directory / "decision_heads.json").read_text(encoding="utf-8"))["heads"]
    assert second_id not in memory
    assert b4_entry(setup, second_id)["head_warning"] is None  # the log holds the head its first path's id keeps
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # then a tail is lost at the second path
    setup.project.mkdir()
    b4_accept_at_the_old_path(setup)
    warning = b4_entry(setup, second_id)["head_warning"]
    assert warning is not None and {"seq": warning["seq"], "hash": warning["hash"]} == seen


def test_b4_w5_a_moved_checkout_registered_again_keeps_the_head_accepted_at_its_new_path(setup):
    """W5 of the fourth bot review of PR 935: the entry a registration gives a moved checkout is taken only while it
    has none, so a session that registers it again, as each one does, never puts back the head its earlier id holds
    over the one the owner accepted at the new path after a cut there."""
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    assert listed(setup)["head_warning"] is None
    second = setup.tmp / "second"
    setup.project.rename(second)
    second_id = setup.registry.register(second)
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # the owner cuts the log
    entry = b4_entry(setup, second_id)
    lost = entry["head_warning"]
    setup.ui.accept_head({"workspace": second_id, "seen": {"seq": lost["seq"], "hash": lost["hash"]},
                          "head": entry["chain_head"], "directory": entry["directory"]}, SESSION)  # and accepts it
    assert setup.registry.register(second) == second_id
    assert b4_entry(setup, second_id)["head_warning"] is None


# --- the fifth bot review of PR 935 ------------------------------------------------------------------------------


def test_b5_x2_a_checkout_moved_back_to_its_first_path_is_held_to_the_newest_head_seen_of_it(setup, capsys):
    """X2 of the fifth bot review of PR 935, its major finding: a checkout registered at a first path, moved to a
    second where a newer head of its log was noted, then moved back, was held to its first path's older entry again,
    since a registration copied no entry over one the path's id had already; a tail lost after the second path's
    note was then taken there without a warning. The daemon keeps the heads it saw of the directory itself now, under
    its mark, which a reader reads when it reads, so the newest head seen of it at any path holds it at every path."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    assert listed(setup)["head_warning"] is None  # the first path's read notes the head
    first, second = setup.project, setup.tmp / "second"
    first.rename(second)
    second_id = setup.registry.register(second)
    DecisionStore(second, cache=None).apply([ask("two")], origin="agent")
    seen = b4_entry(setup, second_id)["chain_head"]  # the second path's read notes the newer head
    (second / "data" / "decisions" / "decisions.jsonl").write_bytes(prefix)  # then the log loses that tail
    second.rename(first)  # and the checkout comes back to its first path
    assert setup.registry.register(first) == setup.workspace
    warning = listed(setup)["head_warning"]
    assert warning is not None and warning["reason"] == "head_lost"
    assert {"seq": warning["seq"], "hash": warning["hash"]} == seen
    view = server._decision_read(server._decision_store(first), None, None, None, None, 30)
    assert view["head_warning"]["reason"] == "head_lost"
    code, said = cli_run(capsys, "export", "--workspace", str(first), "--out", str(setup.tmp / "out.jsonl"))
    assert code == 1 and "error: head_warning:" in said


def test_b5_x3_another_directory_not_registered_at_a_path_a_checkout_left_takes_none_of_its_ids(setup, capsys):
    """X3 of the fifth bot review of PR 935, its first architecture finding: the directory mark was compared when a
    checkout was registered, never when a reader took the earlier ids, so another directory put at a path the
    checkout had left, and not registered, was read under the earlier ids the path's id had for the checkout: a log
    copied there, holding a statement the owner signed under the checkout's first id, verified as this workspace's.
    A reader reads the mark of the directory at the path when it reads and takes only the ids recorded for that
    directory."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed at the first path")
    first, second, third = setup.project, setup.tmp / "second", setup.tmp / "third"
    first.rename(second)
    second_id = setup.registry.register(second)
    second.rename(third)  # the checkout moves on
    third_id = setup.registry.register(third)
    assert set(setup.registry.earlier(third_id)) == {setup.workspace, second_id}
    (second / "data" / "decisions").mkdir(parents=True)  # another directory at the second path, not registered
    shutil.copyfile(third / "data" / "decisions" / "decisions.jsonl", second / "data" / "decisions" / "decisions.jsonl")
    assert setup.registry.earlier(second_id) == ()
    entry = b4_entry(setup, second_id)
    assert entry["integrity"]["reason"] == "statement_mismatch" and entry["earlier_ids"] == []
    view = server._decision_read(server._decision_store(second), None, None, None, None, 30)
    assert view["integrity"]["reason"] == "statement_mismatch"
    code, said = cli_run(capsys, "verify", "--workspace", str(second))
    assert code == 1 and "statement_mismatch" in said
    code, said = cli_run(capsys, "verify", "--workspace", str(third))  # the checkout itself
    assert code == 0 and "integrity: ok" in said


def test_b5_x4_a_checkout_back_at_its_path_after_another_directory_was_accepted_there_keeps_its_own_head(setup):
    """X4 of the fifth bot review of PR 935, its second architecture finding: another directory registered at the path
    a checkout left is held to the head the daemon saw at that path until the owner accepts its log, since the daemon
    cannot tell it from that path's log put back from an older copy; once the owner had accepted it and it took
    writes, the checkout coming back to its path was held to the other directory's head, under the id they share, and
    the owner had to accept an intact log again. A directory with an entry of its own is held to it and to no other
    directory's note at its path."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the tab's read notes the checkout's head
    first, second = setup.project, setup.tmp / "second"
    first.rename(second)
    second_id = setup.registry.register(second)
    assert b4_entry(setup, second_id)["head_warning"] is None
    first.mkdir()  # another directory at the first path, registered there
    assert setup.registry.register(first) == setup.workspace
    b4_accept_at_the_old_path(setup)  # held to the checkout's head until the owner accepts its log as it is
    DecisionStore(first, cache=None).apply([ask("theirs")], origin="agent")
    assert listed(setup)["head_warning"] is None  # and its own head is noted
    first.rename(setup.tmp / "theirs")  # that directory goes, and the checkout comes back
    second.rename(first)
    assert setup.registry.register(first) == setup.workspace
    entry = listed(setup)
    assert entry["head_warning"] is None and entry["integrity"] == {"ok": True}
    assert [card["key"] for card in entry["decisions"]] == ["one"]


def test_b5_a_log_put_back_at_its_path_from_an_older_copy_is_another_directory_held_to_the_paths_head(setup, capsys):
    """A mark change behaves as a new directory, never as silent continuity: a checkout restored at its path from a
    backup (or copied there, or moved there from another file system) has another mark, so it takes none of the
    checkout's entry, and, having none of its own, it is held to the head the daemon saw at its path, whatever
    directory that was: an older log put back there is warned of until the owner accepts it, as for any directory
    that takes a path another left. The head seen at the path is the checkout's newest even when the checkout came
    back to the path from another one with no write since, since a read there notes it as the path's. The copy is
    made while the checkout still stands, so the two never share an inode: on a host whose os.stat reports no birth
    time, a directory created after another was deleted can take over its inode and is then taken for it, as
    docs/decisions.md says, which is not the case played here (Y7 of the sixth bot review: on ubuntu, a copy made
    after the checkout was removed took its inode, and its earlier ids)."""
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None
    backup = setup.tmp / "backup"
    shutil.copytree(setup.project, backup)  # a backup of the checkout, its log as it is now
    first, second = setup.project, setup.tmp / "second"
    first.rename(second)
    second_id = setup.registry.register(second)
    DecisionStore(second, cache=None).apply([ask("two")], origin="agent")
    seen = b4_entry(setup, second_id)["chain_head"]  # a newer head, noted at the second path
    second.rename(first)  # back at the first path, with no write since
    assert setup.registry.register(first) == setup.workspace
    assert listed(setup)["head_warning"] is None
    restored = setup.tmp / "restored"
    shutil.copytree(backup, restored)  # restored from the backup: another directory, an older log
    shutil.rmtree(first)
    restored.rename(first)  # at the same path
    entry = listed(setup)
    warning = entry["head_warning"]
    assert warning is not None and warning["reason"] == "head_lost"
    assert {"seq": warning["seq"], "hash": warning["hash"]} == seen
    assert entry["earlier_ids"] == [] and setup.registry.earlier(setup.workspace) == ()
    code, said = cli_run(capsys, "export", "--workspace", str(first), "--out", str(setup.tmp / "out.jsonl"))
    assert code == 1 and "error: head_warning:" in said
    setup.ui.accept_head({"workspace": setup.workspace, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
                          "head": entry["chain_head"], "directory": entry["directory"]},
                         SESSION)  # the owner accepts the restored log as it is
    assert listed(setup)["head_warning"] is None
    assert setup.registry.register(first) == setup.workspace and listed(setup)["head_warning"] is None


def test_b5_a_directory_whose_mark_lost_its_birth_time_is_a_new_directory(setup, capsys, monkeypatch):
    """Where the platform or the file system reports no birth time, a directory's mark is its device and inode alone,
    which differs from the mark the same directory had with one: a mark change, which behaves as a new directory and
    never as silent continuity. The checkout takes none of its earlier ids then, so a statement signed under one is
    refused, and registering it again ties none back; with its birth time back it is the directory it was. The
    checkout's birth time is a synthetic one, set before its lineage is recorded, so the case is played whether or not
    the host's os.stat reports one (Y5 of the sixth bot review: on ubuntu and windows the mark had none to lose)."""
    from src.daemon import workspaces
    real = workspaces.directory_mark

    def born(birth: str):
        """The directory's own device and inode, with ``birth`` as its birth time ('-' for none)."""
        return lambda root: (lambda mark: mark and mark.rsplit(":", 1)[0] + ":" + birth)(real(root))

    monkeypatch.setattr(workspaces, "directory_mark", born("1765000000000000000"))
    setup.registry.lineage_path.unlink()  # the fixture's registration recorded it under the host's own mark
    assert setup.registry.register(setup.project) == setup.workspace  # recorded under the mark with a birth time
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed at the first path")
    moved = setup.tmp / "moved"
    setup.project.rename(moved)
    new_id = setup.registry.register(moved)
    assert setup.registry.earlier(new_id) == (setup.workspace,)
    assert b4_entry(setup, new_id)["integrity"] == {"ok": True}
    with monkeypatch.context() as patched:
        patched.setattr(workspaces, "directory_mark", born("-"))  # the same directory, read without its birth time
        assert setup.registry.earlier(new_id) == ()
        entry = b4_entry(setup, new_id)
        assert entry["integrity"]["reason"] == "statement_mismatch" and entry["earlier_ids"] == []
        assert setup.registry.register(moved) == new_id and setup.registry.earlier(new_id) == ()
        code, said = cli_run(capsys, "verify", "--workspace", str(moved))
        assert code == 1 and "statement_mismatch" in said
    assert setup.registry.earlier(new_id) == (setup.workspace,)
    assert b4_entry(setup, new_id)["integrity"] == {"ok": True}


def test_b5_an_entry_of_the_shape_keyed_by_registry_id_is_harmless(setup, capsys):
    """The daemon's memory of heads and the registry's lineage were keyed by registry id before the fifth bot review.
    Both are new in this pull request, so nothing installed needs migrating; an entry of that shape, in a fixture or a
    developer's daemon, is harmless: a head noted under the workspace's id is read as its path's, which holds a
    directory with no entry of its own (a cut is still seen), and an earlier id listed under an id ties nothing. The
    entry of that shape is written as it was, the directory's device, inode and birth time as a list, here with no
    birth time, never parsed from a current mark, whose birth time is '-' where the host reports none (Y6 of the
    sixth bot review)."""
    from src.daemon.workspaces import directory_mark
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "comment", text="signed here")
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    head = store_of(setup).state().head
    other = setup.tmp / "other"
    other.mkdir()
    other_id = setup.registry.register(other)
    (other / "data" / "decisions").mkdir(parents=True)
    shutil.copyfile(path, other / "data" / "decisions" / "decisions.jsonl")
    memory = setup.service.directory / "decision_heads.json"
    memory.write_text(json.dumps({"v": 1, "heads": {setup.workspace: {"seq": head["seq"], "hash": head["hash"],
                                                                          "at": "2026-12-01T09:00:00Z"}}}),
                      encoding="utf-8")
    lineage = setup.service.directory / "workspace-lineage.json"
    info = os.stat(other)
    old_mark = [info.st_dev, info.st_ino, None]
    lineage.write_text(json.dumps({other_id: {"dir": old_mark, "earlier": [setup.workspace]}}), encoding="utf-8")
    entry = b4_entry(setup, other_id)
    assert entry["integrity"]["reason"] == "statement_mismatch" and entry["earlier_ids"] == []
    assert entry["lineage_warning"] is None
    assert listed(setup)["head_warning"] is None  # its log holds the head noted under its id
    assert json.loads(memory.read_text(encoding="utf-8"))["v"] == 2
    path.write_bytes(prefix)  # a cut after it
    warning = listed(setup)["head_warning"]
    assert warning["reason"] == "head_lost" and {"seq": warning["seq"], "hash": warning["hash"]} == dict(head)
    assert setup.registry.register(other) == other_id
    written = json.loads(lineage.read_text(encoding="utf-8"))
    assert written == {"v": 2, "dirs": {directory_mark(other): {"ids": [other_id]}}}
    assert b4_entry(setup, other_id)["integrity"]["reason"] == "statement_mismatch"


def test_b5_x5_where_an_open_file_cannot_be_moved_an_export_that_fails_its_check_still_takes_its_file_back(
        setup, capsys, monkeypatch):
    """X5 of the fifth bot review of PR 935, the Windows job: Windows refuses to rename or remove a file while a
    descriptor of this process holds it open (os.open there shares neither; WinError 32, "being used by another
    process"), and the export moved its file aside while it still held it, so on Windows every export that failed its
    own shared check left the file it wrote at --out, emptied, and said so. Played here by a rename refused while the
    export's descriptor is open: the descriptor is closed first where open files cannot be moved, and the file is
    taken back by the device and inode it gave."""
    store_of(setup).apply([ask("one")], origin="agent")
    out = setup.tmp / "shared.jsonl"
    handles = []
    real_fdopen, real_rename = os.fdopen, os.rename

    def opened(descriptor, mode="r", *rest, **named):
        handle = real_fdopen(descriptor, mode, *rest, **named)
        if mode == "w+b":
            handles.append(handle)
        return handle

    def rename(source, target, *rest, **named):
        if any(not handle.closed and os.path.samestat(os.fstat(handle.fileno()), os.lstat(source))
               for handle in handles):
            raise PermissionError(13, "The process cannot access the file because it is being used by another "
                                      "process")
        return real_rename(source, target, *rest, **named)

    monkeypatch.setattr(cli, "_MOVES_OPEN_FILES", False, raising=False)
    monkeypatch.setattr(cli, "shared_status", lambda *args, **named: (1, ["failure: as the shared check found it"]))
    with monkeypatch.context() as patched:
        patched.setattr(os, "fdopen", opened)
        patched.setattr(os, "rename", rename)
        code, said = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out))
    assert handles and code == 1 and "error: shared_check_failed:" in said and "so it was removed" in said
    assert not out.exists() and not list(setup.tmp.glob(".shared.jsonl.*"))


def test_b5_x5_where_the_change_time_is_the_creation_time_an_in_place_edit_is_seen_by_the_cached_read(
        tmp_path, monkeypatch):
    """X5 of the fifth bot review of PR 935, the Windows job: the fold cache's stamp held st_ctime_ns, which on
    Windows is the file's creation time, so an edit in place that kept the size and put the modification time back
    left the stamp as it was and the cached fold of the log before the edit was served (F11 failed there). The stamp
    holds the digest of the bytes too, on every platform since the sixth bot review (Y3). Played here by a stamp whose
    change time never changes."""
    real = DecisionStore.stamp
    monkeypatch.setattr(DecisionStore, "stamp", lambda self: (lambda found: None if found is None else
                                                              (*found[:4], 0))(real(self)))
    store = DecisionStore(tmp_path, cache=FoldCache())
    store.apply([ask("cache.one", question="Original question text")], origin="agent")
    assert store.state().ok
    info = os.stat(store.path)
    raw = store.path.read_bytes()
    edited = raw.replace(b"Original question text", b"Tampered question text")
    with open(store.path, "r+b") as handle:  # the same inode, the same size
        handle.write(edited)
    os.utime(store.path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert store.stamp() == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, 0)
    assert store.state().integrity["ok"] is False and store.state().integrity["reason"] == "commitment_mismatch"


# --- the sixth bot review of PR 935 ------------------------------------------------------------------------------


def test_b6_y2_a_body_larger_than_the_bound_is_refused_before_it_is_read_whole():
    """Y2 of the sixth bot review of PR 935: a route read the request's whole body before it compared its length with
    BODY_MAX, so a large POST to a write route was buffered whole before its 413. The body is read in pieces and
    refused as soon as it holds more than BODY_MAX bytes: of a body four times that size, no piece after the one that
    crosses the bound is read. A body within the bound that comes in pieces is read whole."""
    import asyncio
    from starlette.requests import Request
    from src.daemon.decisions_ui import BODY_MAX, DecisionsUIError

    def request(pieces: list[bytes]):
        taken: list[bytes] = []

        async def receive():
            taken.append(pieces[len(taken)])
            return {"type": "http.request", "body": taken[-1], "more_body": len(taken) < len(pieces)}

        return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive), taken

    piece = b" " * 4096
    large, taken = request([piece] * (4 * BODY_MAX // len(piece)))
    with pytest.raises(DecisionsUIError) as raised:
        asyncio.run(DecisionsUI._body(large))
    assert raised.value.code == "invalid_request" and raised.value.status == 413
    assert len(taken) == BODY_MAX // len(piece) + 1
    small, taken = request([b'{"workspace": ', b'"w"}'])
    assert asyncio.run(DecisionsUI._body(small)) == {"workspace": "w"} and len(taken) == 2


def test_b6_y3_an_edit_that_leaves_the_whole_stat_as_it_was_is_seen_by_the_cached_read(tmp_path, monkeypatch):
    """Y3 of the sixth bot review of PR 935: away from Windows the fold cache's stamp was the file's device, inode,
    size and times alone, so an edit in place that kept the size and fell within one tick of a file system's
    timestamps (or put them back) left the stamp as it was, and the cached fold of the bytes before the edit was
    served. The stamp holds the digest of the bytes on every platform. Played here by a stamp whose times never
    change."""
    real = DecisionStore.stamp
    monkeypatch.setattr(DecisionStore, "stamp", lambda self: (lambda found: None if found is None else
                                                              (*found[:3], 0, 0))(real(self)))
    store = DecisionStore(tmp_path, cache=FoldCache())
    store.apply([ask("cache.one", question="Original question text")], origin="agent")
    assert store.state().ok
    raw = store.path.read_bytes()
    with open(store.path, "r+b") as handle:  # the same inode, the same size
        handle.write(raw.replace(b"Original question text", b"Tampered question text"))
    integrity = store.state().integrity
    assert integrity["ok"] is False and integrity["reason"] == "commitment_mismatch"


def b6_swap(setup, gone: Path, coming: Path) -> None:
    """Another directory takes the workspace's path: the checkout moves to ``gone`` and ``coming`` to its path. Both
    stand at once, so they never share an inode, whether or not the host reports birth times."""
    setup.project.rename(gone)
    coming.rename(setup.project)


def b6_after_lineage(setup, patched, act) -> None:
    """``act`` runs once, right after the tab's first read of the workspace's lineage: between the read of the mark of
    the directory at its path, with that directory's earlier ids, and the read of its log."""
    real, calls = DecisionsUI._lineage, []

    def lineage(self, identity):
        found = real(self, identity)
        if identity == setup.workspace and not calls:
            calls.append(identity)
            act()
        return found

    patched.setattr(DecisionsUI, "_lineage", lineage)


def b6_cut(setup) -> dict:
    """The checkout's log noted at a second event, then cut back to its first; the body the page posts to accept it."""
    path = setup.project / "data" / "decisions" / "decisions.jsonl"
    store_of(setup).apply([ask("one")], origin="agent")
    prefix = path.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the longer head, noted under the checkout's mark
    path.write_bytes(prefix)
    entry = listed(setup)
    lost = entry["head_warning"]
    assert lost["reason"] == "head_lost"
    return {"workspace": setup.workspace, "seen": {"seq": lost["seq"], "hash": lost["hash"]},
            "head": entry["chain_head"], "directory": entry["directory"]}


@pytest.mark.parametrize("by_descriptor", [True, False])
def test_b6_y8_a_listing_notes_no_head_of_another_directory_under_the_mark_it_read(setup, monkeypatch, by_descriptor):
    """Y8 of the sixth bot review of PR 935, its first architecture finding, and Y4 for the listing: a listing read the
    mark of the directory at the workspace's path, then opened the log through the path again, so another directory
    put there in between had its log folded under the checkout's earlier ids and checked against the checkout's head;
    when that log held the remembered head and went on, its head was noted under the mark of the checkout that had
    just moved away, whose intact log was then warned of at its new path and could be neither signed nor exported
    there. A read opens the directory whose mark it read, or nothing (content_changed): that poll lists the workspace
    as unreadable and notes nothing, the next lists the directory now there, and the moved checkout is held to its own
    head. Both ways of opening: by descriptor (POSIX) and by path (Windows)."""
    from src import safe_store
    if by_descriptor and not safe_store.ANCHORED:
        pytest.skip("POSIX descriptor-relative opens")
    monkeypatch.setattr(safe_store, "ANCHORED", by_descriptor)
    store_of(setup).apply([ask("one")], origin="agent")
    assert listed(setup)["head_warning"] is None  # the checkout's head, noted under its mark
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)  # another directory, whose log holds the checkout's head and goes on
    DecisionStore(other, cache=None).apply([ask("two")], origin="agent")
    with monkeypatch.context() as patched:
        b6_after_lineage(setup, patched, lambda: b6_swap(setup, moved, other))
        swapped = listed(setup)
    there = listed(setup)  # the directory now at the path, held to the head seen there, which its log holds
    moved_id = setup.registry.register(moved)
    assert b4_entry(setup, moved_id)["head_warning"] is None  # held to its own head, which its log holds
    assert swapped.get("unreadable") is True and "head_warning" not in swapped
    assert there["head_warning"] is None and sorted(card["key"] for card in there["decisions"]) == ["one", "two"]


@pytest.mark.parametrize("when", ["before_its_read", "after_its_check"])
def test_b6_y4_an_acceptance_reads_the_log_of_the_directory_whose_mark_it_read(setup, monkeypatch, when):
    """Y4 of the sixth bot review of PR 935 for the owner's acceptance: the route read the warning through one
    resolution of the workspace's path and the log it accepts, under its lock, through another, each under the mark of
    the directory it found then, so another directory put at the path in between, holding the cut log the page showed,
    took the baseline the owner gave, and the checkout the owner had looked at stayed warned of at its new path. The
    acceptance reads its log, under the lock too, through the directory whose mark it read first, or refuses
    (content_changed) with nothing changed, whether the other directory came before the warning was read again or
    after."""
    body = b6_cut(setup)
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)  # another directory with the same cut log, warned of the same way
    memory = setup.service.directory / "decision_heads.json"
    before = memory.read_bytes()
    with monkeypatch.context() as patched:
        if when == "before_its_read":
            b6_after_lineage(setup, patched, lambda: b6_swap(setup, moved, other))
        else:
            real = DecisionsUI._head_lost

            def head_lost(self, given):
                found = real(self, given)
                b6_swap(setup, moved, other)
                return found

            patched.setattr(DecisionsUI, "_head_lost", head_lost)
        with pytest.raises(StoreError) as raised:
            setup.ui.accept_head(dict(body), SESSION)
    assert raised.value.code == "content_changed" and memory.read_bytes() == before
    moved_id = setup.registry.register(moved)
    assert b4_entry(setup, moved_id)["head_warning"]["reason"] == "head_lost"  # still the owner's to accept


def test_b6_y9_a_signed_acceptance_is_refused_for_another_directory_than_its_challenge_was_given_for(setup):
    """Y9 of the sixth bot review of PR 935, its second architecture finding: the signed acceptance named the workspace
    and the two heads but not the directory, so when another directory took the path after the challenge was given,
    holding the same cut log and so warned of the same head, the owner's touch and every reread passed and that
    directory got the baseline, while the checkout the owner had looked at stayed warned of at its new path. The
    challenge keeps the mark of the directory it was given for, and an acceptance of another is refused
    (statement_mismatch) with nothing changed; a challenge given for the directory there now is taken. The body names
    the directory there now, as a page that drew it again would since the seventh bot review (Z2), so the challenge's
    own binding is what refuses."""
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    body = b6_cut(setup)
    given = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)
    b6_swap(setup, moved, other)
    entry = listed(setup)
    lost = entry["head_warning"]
    assert {"seq": lost["seq"], "hash": lost["hash"]} == body["seen"]  # the same warning, of the other directory
    body = {**body, "directory": entry["directory"]}
    memory = setup.service.directory / "decision_heads.json"
    before = memory.read_bytes()
    with pytest.raises(StoreError) as raised:
        setup.ui.accept_head({**body, "signed": owner.assertion(given)}, SESSION)
    assert raised.value.code == "statement_mismatch" and memory.read_bytes() == before
    given = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    assert setup.ui.accept_head({**body, "signed": owner.assertion(given)}, SESSION)["status"] == "accepted"
    moved_id = setup.registry.register(moved)
    assert b4_entry(setup, moved_id)["head_warning"]["reason"] == "head_lost"  # the checkout is still to be accepted


# --- the seventh bot review of PR 935 ----------------------------------------------------------------------------


def test_b7_z11_a_line_whose_body_and_salt_are_null_fails_its_shape(setup, capsys, genuine_export):
    """Z11 of the seventh bot review of PR 935: the core (docs/decisions-spec/0000-core.md, Lines) holds an event line
    to header and either both body, an object, and salt, 64 lowercase hexadecimal characters, or neither; any other line
    fails. A line with "body": null and "salt": null had both members, passed the shape check, and was then read as a
    line that left its body out, so an export with such a line verified. It fails its shape (line_shape) in an export,
    and in a log too, which holds every body."""
    found = genuine_export
    last = json.loads(json.dumps(found.lines[-1]))
    assert "body" not in last and "salt" not in last
    nulled = {**last, "body": None, "salt": None}
    code, out = verified(capsys, "--shared", str(written(setup.tmp / "nulled.jsonl", [*found.lines[:-1], nulled])))
    assert code == 1 and f"failure at seq {last['header']['seq']}: line_shape" in out
    previous = lines_of(setup.project)[-1]["header"]
    append_lines(setup.project, [{**header_only(previous, kind="comment", uid=found.uid, visibility="closed",
                                                signature=None), "body": None, "salt": None}])
    code, out = verified(capsys, "--workspace", str(setup.project))
    assert code == 1 and f"failure at seq {previous['seq'] + 1}: line_shape" in out


def test_b7_z10_the_body_buffer_never_holds_more_than_its_bound(monkeypatch):
    """Z10 of the seventh bot review of PR 935 (a reply on the sixth's body fix): _body added a piece to its buffer
    before it compared the length with BODY_MAX, so one large piece took the buffer past the bound before the 413.
    The length is compared before the piece is added: whatever the pieces, the buffer never holds more than BODY_MAX
    bytes, and a body of exactly BODY_MAX bytes is read."""
    import asyncio
    from starlette.requests import Request
    from src.daemon import decisions_ui
    from src.daemon.decisions_ui import BODY_MAX, DecisionsUIError
    sizes: list[int] = []

    class Counted(bytearray):
        def __iadd__(self, other):
            found = super().__iadd__(other)
            sizes.append(len(self))
            return found

        def extend(self, other):
            super().extend(other)
            sizes.append(len(self))

    def request(pieces: list[bytes]) -> Request:
        taken: list[bytes] = []

        async def receive():
            taken.append(pieces[len(taken)])
            return {"type": "http.request", "body": taken[-1], "more_body": len(taken) < len(pieces)}

        return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)

    monkeypatch.setattr(decisions_ui, "bytearray", Counted, raising=False)
    for pieces in ([b" " * (BODY_MAX + 1)], [b" " * (BODY_MAX - 10), b" " * 11]):
        sizes.clear()
        with pytest.raises(DecisionsUIError) as raised:
            asyncio.run(DecisionsUI._body(request(pieces)))
        assert raised.value.status == 413 and max(sizes, default=0) <= BODY_MAX
    assert asyncio.run(DecisionsUI._body(request([b"{}" + b" " * (BODY_MAX - 2)]))) == {}


def b7_log(where: Path) -> Path:
    return where / "data" / "decisions" / "decisions.jsonl"


def b7_rewritten(setup, prefix: bytes, op: dict | None) -> bytes:
    """The bytes of a log that is ``prefix`` and then one write: an ask of an agent, or an action of the page."""
    scratch = setup.tmp / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch)
    (scratch / "data" / "decisions").mkdir(parents=True)
    b7_log(scratch).write_bytes(prefix)
    store = DecisionStore(scratch, cache=None)
    if op is None:
        store.apply([ask("three")], origin="agent")
    else:
        store.apply([op], origin="ui")
    return b7_log(scratch).read_bytes()


@pytest.mark.parametrize("where", ["queue", "empty_queue", "one"])
def test_b7_z9_an_answer_takes_its_warning_head_and_cards_from_one_fold(setup, monkeypatch, where):
    """Z9 of the seventh bot review of PR 935: when the listing's first fold no longer held the remembered head and the
    log changed again before the head memory read it once more, the warning came from that second fold while the
    entry's chain_head and cards came from the first; so in the listing's branch for a log with no queue, and in
    one(). Each answer is built from the fold its warning was checked against, as decision_view's is."""
    store_of(setup).apply([ask("one")], origin="agent")
    log = b7_log(setup.project)
    prefix = log.read_bytes()
    store_of(setup).apply([ask("two")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")  # the longer head, noted
    if where == "empty_queue":
        log.rename(setup.tmp / "aside.jsonl")  # moved aside: the first fold is empty
        again = b7_rewritten(setup, b"", None)  # and a new log is begun before the second read
    else:
        log.write_bytes(prefix)  # cut back: the first fold has lost the second ask
        comment = {"op": "comment", "text": "meanwhile", **item_of(card)}
        again = b7_rewritten(setup, prefix, comment if where == "one" else None)
    real, reads = DecisionStore.state, []

    def state(self):
        reads.append(self.root)
        if len(reads) == 2:  # the head memory's second read: the log changed once more
            log.write_bytes(again)
        return real(self)

    monkeypatch.setattr(DecisionStore, "state", state)
    if where == "one":
        found = setup.ui.one(setup.workspace, card["id"])
        warning, kinds = found["head_warning"], [entry["kind"] for entry in found["decision"]["history"]]
        assert warning["reason"] == "head_lost" and kinds == ["ask", "comment"]
        assert warning["now"] == digest(canonical(lines_of(setup.project)[warning["seq"] - 1]["header"]))
        return
    entry = listed(setup)
    warning, head = entry["head_warning"], entry["chain_head"]
    assert len(reads) == 2 and warning["reason"] == "head_lost"
    assert head == store_of(setup).state().head  # the head of the log the warning was checked against
    assert warning["now"] == (head["hash"] if head["seq"] == warning["seq"] else None)
    keys = sorted(card["key"] for card in entry["decisions"])
    assert keys == (["three"] if where == "empty_queue" else ["one", "three"])


def b7_other(setup) -> tuple[Path, Path]:
    """Another directory beside the checkout, a copy of it whose log holds the checkout's head and goes on, and the
    path the checkout moves to when the other takes its place. Both stand at once, so they never share an inode."""
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)
    DecisionStore(other, cache=None).apply([ask("theirs")], origin="agent")
    return other, moved


def b7_call(setup, capsys, surface: str, card: dict):
    """One path that reads a registered workspace's log with its earlier ids and remembered head, or writes it, or
    signs for it, as the tab, the tools and the command line take it; a refusal raises StoreError, and the command
    line's comes back as its exit code and what it printed."""
    from src import server
    body = {"workspace": setup.workspace, "id": card["id"], **shown(card)}
    asks = setup.tmp / "asks.json"
    asks.write_text(json.dumps([ask("imported")]), encoding="utf-8")
    command = {"verify": ["verify", "--workspace", str(setup.project)],
               "verify_id": ["verify", "--workspace", str(setup.project), "--workspace-id", setup.workspace],
               "export": ["export", "--workspace", str(setup.project), "--out", str(setup.tmp / "out.jsonl")],
               "export_id": ["export", "--workspace", str(setup.project), "--out", str(setup.tmp / "out.jsonl"),
                             "--workspace-id", setup.workspace],
               "import": ["import", str(asks), "--workspace", str(setup.project)]}
    if surface in command:
        return cli_run(capsys, *command[surface])
    if surface == "listing":
        return listed(setup)
    if surface == "one":
        return setup.ui.one(setup.workspace, card["id"])
    if surface == "act":
        return setup.ui.act({**body, "action": "comment", "text": "for the checkout"}, SESSION)
    if surface == "batch":
        return setup.ui.batch({"workspace": setup.workspace, "action": "accept_recommended",
                               "items": [item_of(card)], "directory": card["directory"]}, SESSION)
    if surface == "sign_challenge":
        return setup.ui.sign_challenge({**body, "action": "answer", "option": "a"}, SESSION)
    store = server._decision_store(setup.project)
    if surface == "decision_view":
        return server._decision_read(store, None, None, None, None, 30)
    assert surface == "decision_update"
    return store.apply([ask("two")], origin="agent", memory=server._decision_memory(store))


def b7_refused(setup, capsys, surface: str, card: dict) -> None:
    """The path read and wrote nothing: content_changed, or for the listing that workspace unreadable this poll."""
    if surface == "listing":
        assert b7_call(setup, capsys, surface, card).get("unreadable") is True
    elif surface.startswith(("verify", "export", "import")):
        code, said = b7_call(setup, capsys, surface, card)
        assert code == 1 and "error: content_changed:" in said
        assert not (setup.tmp / "out.jsonl").exists()
    else:
        with pytest.raises(StoreError) as raised:
            b7_call(setup, capsys, surface, card)
        assert raised.value.code == "content_changed"


B7_SURFACES = ["listing", "one", "act", "batch", "sign_challenge", "decision_view", "decision_update", "verify",
               "verify_id", "export", "export_id", "import"]


@pytest.mark.parametrize("by_descriptor", [True, False])
@pytest.mark.parametrize("surface", B7_SURFACES)
def test_b7_every_path_that_reads_heads_or_ids_is_held_to_the_directory_whose_mark_it_read(setup, monkeypatch, capsys,
                                                                                         surface, by_descriptor):
    """The seventh bot review of PR 935 closes a class: every path that reads a log together with the earlier ids and
    the remembered head of the directory at the workspace's path, or writes it, or signs for it, holds the log it opens
    to the directory whose mark it read with them, or reads and writes nothing (content_changed). Another directory
    takes the path right after the path's lineage is read: the tab's listing, one(), act, batch and sign-challenge,
    decision_view and decision_update, and the command line's verify, export (both with --workspace-id too, Z4) and
    import (Z3) all refuse it, nothing is written to either directory and no head is noted. Before this review the
    command line read the mark apart from the log it opened (Z1, Z3, Z4): it verified and exported the other
    directory's log under the checkout's ids and remembered head, and imported into it."""
    from src import safe_store
    if by_descriptor and not safe_store.ANCHORED:
        pytest.skip("POSIX descriptor-relative opens")
    monkeypatch.setattr(safe_store, "ANCHORED", by_descriptor)
    store_of(setup).apply([ask("one")], origin="agent")
    if surface == "sign_challenge":
        enroll(setup.ui, Authenticator(counter=False))
    card = card_of(setup.ui.listing("all"), "one")  # the checkout's head, noted under its mark
    other, moved = b7_other(setup)
    memory = setup.service.directory / "decision_heads.json"
    before, mine, theirs = memory.read_bytes(), b7_log(setup.project).read_bytes(), b7_log(other).read_bytes()
    names = {where: sorted(os.listdir(b7_log(where).parent)) for where in (setup.project, other)}
    real, calls = WorkspaceRegistry.lineage, []

    def lineage(registry, identity):
        found = real(registry, identity)
        if identity == setup.workspace and not calls:
            calls.append(identity)
            b6_swap(setup, moved, other)
        return found

    monkeypatch.setattr(WorkspaceRegistry, "lineage", lineage)
    b7_refused(setup, capsys, surface, card)
    assert calls and memory.read_bytes() == before
    assert b7_log(setup.project).read_bytes() == theirs and b7_log(moved).read_bytes() == mine
    # Refused at the root, before anything there is made: neither directory gets a file, a lock file included.
    assert sorted(os.listdir(b7_log(moved).parent)) == names[setup.project]
    assert sorted(os.listdir(b7_log(setup.project).parent)) == names[other]


@pytest.mark.parametrize("writer", ["act", "decision_update", "import"])
def test_b7_a_write_notes_its_head_under_its_directory_so_a_cut_after_a_move_is_seen(setup, capsys, writer):
    """The head a write of the tab, of decision_update or of the command line's import produced is noted under the mark
    of the directory it wrote, the one its store is held to, and not under its path alone: the checkout, moved to
    another path and registered there, is held to that head, so a cut of the write made after the move is warned of
    there. A head noted under the path alone would hold only the directories that stand at the old path."""
    from src import server
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")  # the log's head before the write, noted
    before = b7_log(setup.project).read_bytes()
    if writer == "act":
        setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "written",
                      **shown(card)}, SESSION)
    elif writer == "decision_update":
        store = server._decision_store(setup.project)
        store.apply([ask("two")], origin="agent", memory=server._decision_memory(store))
    else:
        asks = setup.tmp / "asks.json"
        asks.write_text(json.dumps([ask("two")]), encoding="utf-8")
        assert cli_run(capsys, "import", str(asks), "--workspace", str(setup.project))[0] == 0
    moved = setup.tmp / "moved"
    setup.project.rename(moved)
    moved_id = setup.registry.register(moved)
    b7_log(moved).write_bytes(before)  # the write is cut off at the new path
    warning = b4_entry(setup, moved_id)["head_warning"]
    assert warning is not None and warning["reason"] == "head_lost" and warning["seq"] == 3


def test_b7_z8_an_action_saved_before_its_card_could_be_read_back_is_answered_as_saved(setup, monkeypatch):
    """Z8 of the seventh bot review of PR 935: act appended the comment, then read the log again for its card through
    the same bound store; when another directory had taken the path in between, that read refused (content_changed)
    and the route answered 409 "nothing was read or written" for a comment that stood in the checkout's log. The
    answer says the action was applied, with no card and a refresh note, when the card cannot be read back."""
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    other, moved = b7_other(setup)
    real = DecisionsUI._apply

    def applied(self, *args, **named):
        found = real(self, *args, **named)
        b6_swap(setup, moved, other)  # after the append, before the card is read back
        return found

    monkeypatch.setattr(DecisionsUI, "_apply", applied)
    done = setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "kept",
                         **shown(card)}, SESSION)
    assert done["status"] == "applied" and done["result"]["change"] == "commented"
    assert done["decision"] is None and done["refresh"].startswith("the action was saved")
    assert [line["body"]["text"] for line in lines_of(moved) if line["header"]["kind"] == "comment"] == ["kept"]
    assert not any(line["header"]["kind"] == "comment" for line in lines_of(setup.project))


@pytest.mark.parametrize("swap", ["stays", pytest.param("back", marks=pytest.mark.skipif(
    os.name == "nt", reason="Windows refuses to rename a directory while a file in it is open (WinError 5), so there "
                            "the checkout cannot be swapped back while the store holds its log open"))])
@pytest.mark.parametrize("surface", ["listing", "one", "act", "decision_update", "import", "verify"])
def test_b7_z5_by_path_a_directory_swapped_in_after_the_root_check_is_refused(setup, monkeypatch, capsys, surface,
                                                                             swap):
    """Z1 and Z5 of the seventh bot review of PR 935: Windows opens by path, and the store compared the directory at
    the workspace's path with the mark once, before the log was opened; another directory put there after that
    comparison had its log read, or written, under the checkout's mark and ids. The store compares again once the log
    is open (and locked, for a write), and the open log must be the file the path names then, so a directory swapped in
    after the first comparison is refused whether it stays or is swapped back as soon as the log is open. Played on
    any host with the path-based opens Windows takes; the swap comes right before the log is opened, after every
    comparison the store made before it."""
    from src import safe_store
    monkeypatch.setattr(safe_store, "ANCHORED", False)
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    other, moved = b7_other(setup)
    memory = setup.service.directory / "decision_heads.json"
    before, mine, theirs = memory.read_bytes(), b7_log(setup.project).read_bytes(), b7_log(other).read_bytes()
    real, log, calls = safe_store.open_store, b7_log(setup.project), []

    def opened(path, flags, **named):
        if Path(path) != log or calls:
            return real(path, flags, **named)
        calls.append(path)
        b6_swap(setup, moved, other)  # after the root's comparison, before the log is opened by path
        try:
            return real(path, flags, **named)
        finally:
            if swap == "back":  # and back as soon as it is open
                setup.project.rename(other)
                moved.rename(setup.project)

    monkeypatch.setattr(safe_store, "open_store", opened)
    b7_refused(setup, capsys, surface, card)
    assert calls and memory.read_bytes() == before
    checkout, another = (moved, setup.project) if swap == "stays" else (setup.project, other)
    assert b7_log(checkout).read_bytes() == mine and b7_log(another).read_bytes() == theirs


@pytest.mark.parametrize("surface", ["act", "decision_update", "import"])
def test_b7_by_path_a_write_refused_at_the_root_makes_nothing_in_the_other_directory(setup, monkeypatch, capsys,
                                                                                    surface):
    """Opened by path (Windows), the root is compared with the mark before anything is opened or made in it, as well as
    after the log is open: a write to a workspace whose path another directory took after its lineage was read is
    refused (content_changed) before it makes the log's directories, its file or its lock file there, so a directory
    with no log stays empty. The comparison after the open alone would refuse such a write only once it had made them."""
    from src import safe_store
    monkeypatch.setattr(safe_store, "ANCHORED", False)
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    other.mkdir()  # another directory, with no log
    real, calls = WorkspaceRegistry.lineage, []

    def lineage(registry, identity):
        found = real(registry, identity)
        if identity == setup.workspace and not calls:
            calls.append(identity)
            b6_swap(setup, moved, other)
        return found

    monkeypatch.setattr(WorkspaceRegistry, "lineage", lineage)
    b7_refused(setup, capsys, surface, card)
    assert calls and list(setup.project.iterdir()) == []


@pytest.mark.parametrize("what", ["nothing", "a_file"])
@pytest.mark.parametrize("when", ["by_descriptor", "by_path", "by_path_after_its_check"])
@pytest.mark.parametrize("surface", ["one", "act"])
def test_b7_z6_a_root_gone_before_it_is_opened_is_a_workspace_conflict(setup, monkeypatch, surface, when, what):
    """Z6 of the seventh bot review of PR 935: when the checkout left its path after its lineage was read and nothing,
    or a file, stood there when the store opened the root by its descriptor, the open's FileNotFoundError or
    NotADirectoryError came through as an I/O error (storage_error, 500) instead of the workspace conflict a
    replacement there gets (content_changed, 409); by path a root that went after its comparison failed the same way
    as a write made its directories. A bound store answers a root, or a component on its way, that is not found or is
    no directory by comparing the root at the path again, which refuses it; a store held to no directory answers as
    before."""
    from src import safe_store
    if when == "by_descriptor" and not safe_store.ANCHORED:
        pytest.skip("POSIX descriptor-relative opens")
    monkeypatch.setattr(safe_store, "ANCHORED", when == "by_descriptor")
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    moved = setup.tmp / "moved"
    mine = b7_log(setup.project).read_bytes()

    def gone():
        setup.project.rename(moved)
        if what == "a_file":
            setup.project.write_text("not a directory", encoding="utf-8")

    with monkeypatch.context() as patched:
        if when == "by_path_after_its_check":
            real, calls = DecisionStore._bound, []

            def bound(self, root):
                real(self, root)
                if not calls:
                    calls.append(root)
                    gone()

            patched.setattr(DecisionStore, "_bound", bound)
        else:
            b6_after_lineage(setup, patched, gone)
        with pytest.raises(StoreError) as raised:
            if surface == "one":
                setup.ui.one(setup.workspace, card["id"])
            else:
                setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "lost",
                              **shown(card)}, SESSION)
    assert raised.value.code == "content_changed" and b7_log(moved).read_bytes() == mine
    nowhere = DecisionStore(setup.tmp / "nowhere", cache=None)  # held to no directory: answered as before
    if when == "by_descriptor":
        with pytest.raises(FileNotFoundError):
            nowhere.state()
    else:
        assert nowhere.state().head["seq"] == 0  # by path a reader finds no log there


@pytest.mark.parametrize("surface", ["listing", "act", "decision_view", "decision_update", "import"])
def test_b7_z7_a_registered_workspace_whose_mark_could_not_be_read_is_neither_read_nor_written(setup, monkeypatch,
                                                                                              capsys, surface):
    """Z7 of the seventh bot review of PR 935: when the directory at a registered workspace's path could not be read
    as its lineage was (it went, or another took its place, between the registry's look at the path and the mark's),
    the trust carried no mark and the store opened whatever stood at the path unchecked: an unsigned write appended to
    it, and a listing read it under the workspace's ids. Such a workspace is refused now (content_changed) by the tab,
    the tools and the command line, so nothing reads or writes a registered workspace without holding it to one
    directory."""
    from src.daemon import workspaces
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")
    memory = setup.service.directory / "decision_heads.json"
    before, mine = memory.read_bytes(), b7_log(setup.project).read_bytes()
    real, calls = workspaces.directory_mark, []

    def mark(root):
        if not calls:  # the lineage's look, as if the directory could not be read at that moment
            calls.append(root)
            return None
        return real(root)

    monkeypatch.setattr(workspaces, "directory_mark", mark)
    b7_refused(setup, capsys, surface, card)
    assert calls and memory.read_bytes() == before and b7_log(setup.project).read_bytes() == mine


@pytest.mark.parametrize("route", ["act", "batch"])
def test_b7_a_signed_answer_is_written_only_in_the_directory_its_challenge_was_given_for(setup, route):
    """The sign challenge of the seventh bot review's class: an answer's challenge named the workspace, the operations
    and the log's head but not the directory, so another directory that took the path after the challenge, holding
    the same log (the same decision, revision and head), took the owner's signed answer while the checkout the owner
    had looked at never got it. The challenge keeps the mark of the directory it was given for, and its act or batch
    is refused in another (statement_mismatch) with nothing written; a challenge given for the directory there now is
    taken."""
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("all"), "one")
    if route == "act":
        body, take = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a",
                      **shown(card)}, setup.ui.act
    else:
        body, take = {"workspace": setup.workspace, "action": "accept_recommended", "items": [item_of(card)],
                      "directory": card["directory"]}, setup.ui.batch
    given = setup.ui.sign_challenge(dict(body), SESSION)
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)
    b6_swap(setup, moved, other)
    theirs, mine = b7_log(setup.project).read_bytes(), b7_log(moved).read_bytes()
    # The page drew the entry again after the swap, so the act names the directory there now: the challenge, given
    # for the checkout, is what refuses it (the eighth review holds the page's own directory too, b8_m1).
    drawn = {**body, "directory": listed(setup)["directory"]}
    with pytest.raises(StoreError) as raised:
        take({**drawn, "signed": owner.assertion(given)}, SESSION)
    assert raised.value.code == "statement_mismatch"
    assert b7_log(setup.project).read_bytes() == theirs and b7_log(moved).read_bytes() == mine
    given = setup.ui.sign_challenge(dict(drawn), SESSION)
    assert take({**drawn, "signed": owner.assertion(given)}, SESSION)["status"] == "applied"


@pytest.mark.parametrize("signed", [False, True])
def test_b7_z2_an_acceptance_is_taken_only_for_the_directory_the_listing_showed(setup, signed):
    """Z2 of the seventh bot review of PR 935: the acceptance dialog sent the workspace and the two heads only, so
    another directory that took the path after the dialog opened, holding the same cut log and so warned of the same
    head, was accepted in place of the checkout the owner had looked at, signed or not. The listing names the
    directory each entry was read from (a digest of its mark, no path), the dialog sends it back, and the challenge and
    the acceptance refuse another (content_changed); an acceptance that names none is refused too. Drawn again, the
    other directory is accepted under its own name, and the checkout keeps its warning."""
    owner = Authenticator(counter=False)
    if signed:
        enroll(setup.ui, owner)
    body = b6_cut(setup)
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)  # the same cut log, warned of the same way
    b6_swap(setup, moved, other)  # after the dialog opened
    memory = setup.service.directory / "decision_heads.json"
    before = memory.read_bytes()
    with pytest.raises(StoreError) as raised:
        if signed:
            setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
        else:
            setup.ui.accept_head(dict(body), SESSION)
    assert raised.value.code == "content_changed" and memory.read_bytes() == before
    with pytest.raises(StoreError) as raised:
        setup.ui.accept_head({name: value for name, value in body.items() if name != "directory"}, SESSION)
    assert raised.value.code == "invalid_request" and memory.read_bytes() == before
    entry = listed(setup)
    assert re.fullmatch(r"[0-9a-f]{64}", entry["directory"]) and entry["directory"] != body["directory"]
    drawn = {**body, "directory": entry["directory"]}
    if signed:
        given = setup.ui.sign_challenge({"action": "accept_head", **drawn}, SESSION)
        done = setup.ui.accept_head({**drawn, "signed": owner.assertion(given)}, SESSION)
    else:
        done = setup.ui.accept_head(drawn, SESSION)
    assert done["status"] == "accepted" and listed(setup)["head_warning"] is None
    moved_id = setup.registry.register(moved)
    assert b4_entry(setup, moved_id)["head_warning"]["reason"] == "head_lost"  # still the owner's to accept


def test_b7_a_checkout_moved_back_is_signed_for_and_accepted_under_its_own_mark(setup):
    """The head memory's side of the binding for the sign challenge and the acceptance: a checkout moved to a second
    path, where a newer head of its log was noted, cut there and moved back to its first path is held to that newer
    head, its own, not to the older one its first path's entry keeps. The sign challenge refuses (head_warning), the
    acceptance reads the warning and takes the log as it is under the checkout's own mark, and moved on to a third
    path the checkout is not warned of again. Each reads the memory under the mark of the directory it read; b5_x2
    holds the listing, decision_view and the command line to the same."""
    store_of(setup).apply([ask("one")], origin="agent")
    prefix = b7_log(setup.project).read_bytes()
    assert listed(setup)["head_warning"] is None  # the first path's entry: the head after "one"
    first, second = setup.project, setup.tmp / "second"
    first.rename(second)
    second_id = setup.registry.register(second)
    DecisionStore(second, cache=None).apply([ask("two")], origin="agent")
    seen = b4_entry(setup, second_id)["chain_head"]  # the newer head, noted under the checkout's mark
    b7_log(second).write_bytes(prefix)  # then the log loses that tail
    second.rename(first)
    assert setup.registry.register(first) == setup.workspace
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    entry = listed(setup)
    warning = entry["head_warning"]
    assert warning["reason"] == "head_lost" and {"seq": warning["seq"], "hash": warning["hash"]} == seen
    card = card_of(setup.ui.listing("all"), "one")
    with pytest.raises(StoreError) as raised:
        setup.ui.sign_challenge({"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a",
                                 **shown(card)}, SESSION)
    assert raised.value.code == "head_warning"
    body = {"workspace": setup.workspace, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
            "head": entry["chain_head"], "directory": entry["directory"]}
    given = setup.ui.sign_challenge({"action": "accept_head", **body}, SESSION)
    assert setup.ui.accept_head({**body, "signed": owner.assertion(given)}, SESSION)["status"] == "accepted"
    third = setup.tmp / "third"
    first.rename(third)
    third_id = setup.registry.register(third)
    assert b4_entry(setup, third_id)["head_warning"] is None  # held to the head the owner accepted


# --- the eighth bot review of PR 935 -----------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["sign_challenge", "signed_act", "act", "batch"])
def test_b8_m1_an_answer_is_confirmed_and_written_only_in_the_directory_the_page_drew(setup, route):
    """M1 of the eighth bot review of PR 935, its first major finding: an answer's confirmation named the decision as
    the page showed it (its question, entries and revision) but not the checkout the page drew it from, so another
    directory holding the same log that took the workspace's path after the listing was given the challenge, or
    without a passkey the write: the owner's answer went to a checkout the owner never saw. Round 7 held only the
    acceptance dialog to the directory the listing named. Every action the page takes from an entry, and its
    challenge, names that directory now, as the listing gives it (a digest of its mark), and the challenge, the act
    and the batch refuse another (content_changed) with nothing asked of the passkey or written in either directory;
    an action that names none is refused too. Drawn again, the decision is answered in the directory there now."""
    signed = route in ("sign_challenge", "signed_act")
    owner = Authenticator(counter=False)
    store_of(setup).apply([ask("one")], origin="agent")
    if signed:
        enroll(setup.ui, owner)
    card = card_of(setup.ui.listing("all"), "one")  # drawn from the checkout
    if route == "batch":
        body = {"workspace": setup.workspace, "action": "accept_recommended", "items": [item_of(card)],
                "directory": card["directory"]}
    else:
        body = {"workspace": setup.workspace, "id": card["id"], "action": "answer", "option": "a", **shown(card)}
    take = setup.ui.batch if route == "batch" else setup.ui.act
    given = setup.ui.sign_challenge(dict(body), SESSION) if route == "signed_act" else None
    other, moved = setup.tmp / "other", setup.tmp / "moved"
    shutil.copytree(setup.project, other)  # the same log: the same decision, revision, entries and head
    b6_swap(setup, moved, other)  # after the page drew the checkout's entry
    theirs, mine = b7_log(setup.project).read_bytes(), b7_log(moved).read_bytes()
    with pytest.raises(StoreError) as raised:
        if route == "sign_challenge":
            setup.ui.sign_challenge(dict(body), SESSION)
        else:
            take({**body, **({"signed": owner.assertion(given)} if given else {})}, SESSION)
    assert raised.value.code == "content_changed" and "not the one the page showed" in str(raised.value)
    assert b7_log(setup.project).read_bytes() == theirs and b7_log(moved).read_bytes() == mine
    with pytest.raises(StoreError) as raised:  # an action that names no directory
        (setup.ui.sign_challenge if route == "sign_challenge" else take)(
            {name: value for name, value in body.items() if name != "directory"}, SESSION)
    assert raised.value.code == "invalid_request" and b7_log(setup.project).read_bytes() == theirs
    again = card_of(setup.ui.listing("all"), "one")  # the page draws the other directory's entry
    assert again["directory"] != card["directory"]
    body = {**body, "directory": again["directory"]}
    if signed:
        body["signed"] = owner.assertion(setup.ui.sign_challenge(dict(body), SESSION))
    assert take(body, SESSION)["status"] == "applied"
    assert store_of(setup).get("one").status == "answered"  # in the directory at the path now
    assert DecisionStore(moved, cache=None).get("one").status == "open"  # the checkout drawn first: untouched


class B8Stop(BaseException):
    """The process stops here, as at a kill: nothing after it runs (``b8_stop`` keeps the files as they were on disk
    then, which the test puts back after whatever the code ran on the way out)."""


def b8_files(setup) -> tuple[Path, Path]:
    """The checkout's log and the daemon's memory of heads."""
    return b7_log(setup.project), setup.service.directory / "decision_heads.json"


def b8_stop(setup, patched, owner, name: str, *, after: bool) -> dict:
    """The process stops at ``owner.name``, before it runs or right after it returned; what the log and the memory
    held on disk at that moment."""
    real, disk = getattr(owner, name), {}

    def stop(*args, **named):
        if after:
            real(*args, **named)
        disk.update({path: path.read_bytes() for path in b8_files(setup)})
        raise B8Stop(name)

    patched.setattr(owner, name, stop)
    return disk


def b8_comment(setup, card: dict, text: str = "kept") -> dict:
    return setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": text,
                         **shown(card)}, SESSION)


@pytest.mark.parametrize("step", ["before_the_note", "between_the_note_and_the_append", "after_the_append",
                                  "after_the_write"])
def test_b8_m2_a_write_stopped_at_any_step_leaves_no_saved_event_the_memory_does_not_hold(setup, monkeypatch, step):
    """M2 of the eighth bot review of PR 935, its second major finding: the log's append and the daemon's note of the
    head it produced were two commits, the note after the append, so a process stopped between them left the event in
    the log and its head unnoted, and a cut back to the head before it went unseen; the next read alone could note it.
    The head is noted first now (write-ahead). Stopped before the note, nothing is written. Stopped between the note
    and the append, the log holds nothing of the write and the next read warns of a head no write produced, which the
    owner accepts once, as after any cut: the fail-safe side. Stopped after the append, or after the write was answered,
    the event stands and a cut of it is warned of."""
    from src import safe_store
    from src.decisions import heads
    steps = {"before_the_note": (heads.Held, "__call__", False),
             "between_the_note_and_the_append": (safe_store, "append_line", False),
             "after_the_append": (safe_store, "append_line", True),
             "after_the_write": (DecisionsUI, "_apply", True)}
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")  # the head after the ask, noted
    log, memory = b8_files(setup)
    before, remembered = log.read_bytes(), memory.read_bytes()
    with monkeypatch.context() as patched:
        owner, name, after = steps[step]
        disk = b8_stop(setup, patched, owner, name, after=after)
        with pytest.raises(B8Stop):
            b8_comment(setup, card)
    for path, data in disk.items():  # the files as the stopped process left them on disk
        path.write_bytes(data)
    if step == "before_the_note":
        assert log.read_bytes() == before and memory.read_bytes() == remembered
        assert listed(setup)["head_warning"] is None
        return
    if step == "between_the_note_and_the_append":
        assert log.read_bytes() == before  # nothing saved
        entry = listed(setup)
        warning = entry["head_warning"]
        assert warning["reason"] == "head_lost" and warning["seq"] == len(lines_of(setup.project)) + 1
        assert warning["now"] is None  # a head the log never held
        setup.ui.accept_head({"workspace": setup.workspace, "seen": {"seq": warning["seq"], "hash": warning["hash"]},
                              "head": entry["chain_head"], "directory": entry["directory"]}, SESSION)
        assert listed(setup)["head_warning"] is None
        return
    assert [line["body"]["text"] for line in lines_of(setup.project) if line["header"]["kind"] == "comment"] == ["kept"]
    log.write_bytes(before)  # the saved comment cut off before any read noted it
    warning = listed(setup)["head_warning"]
    assert warning is not None and warning["reason"] == "head_lost"
    assert warning["seq"] == len(lines_of(setup.project)) + 1


@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("writer", ["act", "batch", "decision_update", "import", "finish"])
def test_b8_m2_a_write_whose_head_cannot_be_noted_is_refused_with_nothing_appended(setup, monkeypatch, capsys, writer,
                                                                                  replaced):
    """M2, the failed note: when the memory's file could not be written after the append, the write stood and was
    answered as applied (with head_warning memory_unavailable; import exited 0), while nothing held its head, so a cut
    of it went unseen. The note comes before the append now: a note that cannot be written refuses the write
    (memory_unavailable) with nothing appended and the memory's file as it was, also when the file was replaced
    before the failure (its directory's sync failed, say); so for the tab's act and batch, decision_update, the
    command line's import and a retry that finishes a record whose newline was lost."""
    from src import server
    from src.decisions import heads
    store_of(setup).apply([ask("one")], origin="agent")
    log, memory = b8_files(setup)
    if writer == "finish":  # the ask lost its newline before a read noted it: a retry that changes nothing finishes it
        log.write_bytes(log.read_bytes()[:-1])
    listing = setup.ui.listing("all")  # the head the tab reads, noted
    card = card_of(listing, "one") if writer in ("act", "batch") else None
    before, remembered = log.read_bytes(), memory.read_bytes() if memory.exists() else None

    real = heads.HeadBook._write

    def unwritable(self, value):
        if replaced:
            real(self, value)
        raise heads.Unavailable("its file cannot be written")

    monkeypatch.setattr(heads.HeadBook, "_write", unwritable)
    if writer == "import":
        asks = setup.tmp / "asks.json"
        asks.write_text(json.dumps([ask("two")]), encoding="utf-8")
        code, said = cli_run(capsys, "import", str(asks), "--workspace", str(setup.project))
        assert code == 1 and "error: memory_unavailable:" in said and "nothing was written" in said
    else:
        with pytest.raises(StoreError) as raised:
            if writer == "act":
                b8_comment(setup, card)
            elif writer == "batch":
                setup.ui.batch({"workspace": setup.workspace, "action": "accept_recommended", "items": [item_of(card)],
                                "directory": card["directory"]}, SESSION)
            else:
                store = server._decision_store(setup.project)
                store.apply([ask("two" if writer == "decision_update" else "one")], origin="agent",
                            memory=server._decision_memory(store))
        assert raised.value.code == "memory_unavailable" and "nothing was written" in str(raised.value)
    assert log.read_bytes() == before and (memory.read_bytes() if memory.exists() else None) == remembered


@pytest.mark.parametrize("written", ["nothing", "part", "all"])
def test_b8_m2_an_append_that_fails_takes_its_note_back_unless_the_write_is_in_the_log(setup, monkeypatch, written):
    """M2, a failed append: the head is noted before the append, so an append that then fails (the disk full, say)
    takes the note back when the file holds less than the write, a torn write that counts for nothing, and no read is
    warned of a head no write produced; when every byte of the write is in the file before the failure, the note
    stays, so the event that stands is held to it and a cut of it is warned of. Before this review an append that
    failed after its bytes were in the file left its head unnoted."""
    from src import safe_store
    store_of(setup).apply([ask("one")], origin="agent")
    card = card_of(setup.ui.listing("all"), "one")  # the head after the ask, noted
    log, memory = b8_files(setup)
    before, remembered, head = log.read_bytes(), memory.read_bytes(), store_of(setup).state().head
    real = safe_store.append_line

    def failing(handle, line, max_bytes, path):
        if written == "all":
            real(handle, line, max_bytes, path)
        elif written == "part":
            handle.write(line[: len(line) // 2])
            handle.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(safe_store, "append_line", failing)
        with pytest.raises(OSError):
            b8_comment(setup, card)
    now = store_of(setup).state().head
    if written != "all":
        assert memory.read_bytes() == remembered and now == head and log.read_bytes().startswith(before)
        assert listed(setup)["head_warning"] is None
        return
    assert now["seq"] == head["seq"] + 1
    assert json.loads(memory.read_text())["heads"][setup.workspace]["seq"] == now["seq"]
    assert listed(setup)["head_warning"] is None
    log.write_bytes(before)  # the comment that stands, cut off before any read noted it
    assert listed(setup)["head_warning"]["seq"] == now["seq"]
