"""The security review of the decision integrity layer, finding by finding (F1 to F17): each scenario of
the review's proofs played as a process of the same OS user would play it, one that writes the log file,
drives the web UI's routes and calls the tools, and what the fold, the routes, verify and the export do
about it now. The owner's touches come from the software passkey of tests/decisions_webauthn.py; a forger
chains its lines by hand. No model, no network and no browser."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
from types import SimpleNamespace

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
    options = ui.enroll_challenge(SESSION)
    ui.enroll(passkey.register(options, label=label), SESSION)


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
    signer = {"key_id": passkey.key_id, "public_key": b64url_encode(passkey.spki), "label": "owner",
              "created_at": v.iso(store.clock()), "origin": ORIGIN}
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


def listed_seqs(setup) -> str:
    """The seqs of what an export would share that the owner did not open, as the daemon's listing names them:
    what --include-unvouched takes once the person has read the list."""
    entry = next(item for item in setup.ui.listing("all")["workspaces"] if item["workspace"] == setup.workspace)
    return ",".join(str(seq) for seq in dict.fromkeys(item["seq"] for item in entry["unvouched"]))


def card_of(listing: dict, key: str) -> dict:
    return next(card for entry in listing["workspaces"] for card in entry["decisions"] if card["key"] == key)


def shown(card: dict) -> dict:
    """What the page posts back of a card as it drew it (a reader before the entries hash sends none)."""
    return {"revision": card["revision"], "content_hash": card["content_hash"],
            **({"entries_hash": card["entries_hash"]} if "entries_hash" in card else {})}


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
    signers = setup.service.directory / "decision_signers.json"
    signers.rename(signers.with_suffix(".aside"))  # the signer file moved aside for one request
    with pytest.raises(StoreError) as raised:
        setup.ui.act({"workspace": setup.workspace, "id": secret.id, "action": "answer", "option": "b",
                      "revision": 1}, SESSION)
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
    code, text = exported(setup, capsys, "accepted.jsonl", "--include-unvouched", listed_seqs(setup))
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
            "revision": shown["revision"], "content_hash": shown["content_hash"], "entries_hash": shown["entries_hash"]}
    with pytest.raises(StoreError) as raised:  # before the user is asked to touch the sensor
        setup.ui.sign_challenge(dict(body), SESSION)
    assert raised.value.code == "content_changed"
    # The daemon saw the log before the rewrite and warns of it; the owner has checked it and removes the
    # remembered head by hand (T7), so the next signature is asked for.
    (setup.service.directory / "decision_heads.json").unlink()
    # A challenge given for the question as it was, then the question rewritten: the act refuses it too.
    other = card_of(setup.ui.listing("open"), "dev.host")
    body = {"workspace": setup.workspace, "id": other["id"], "action": "answer", "option": "a",
            "revision": other["revision"], "content_hash": other["content_hash"], "entries_hash": other["entries_hash"]}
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
                      "revision": shown["revision"], "content_hash": shown["content_hash"]}, SESSION)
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
            "content_hash": two["content_hash"], "entries_hash": two["entries_hash"]}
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
    # The owner's own comment, signed in the tab, is shared at once.
    body = {"workspace": setup.workspace, "id": card["id"], "action": "comment", "text": "SIGNED-LATER-COMMENT",
            **shown(card)}
    setup.ui.act({**body, "signed": passkey.assertion(setup.ui.sign_challenge(dict(body), SESSION))}, SESSION)
    assert lines_of(setup.project)[-1]["header"]["visibility"] == "open"
    code, text = exported(setup, capsys, "second.jsonl")
    assert "SIGNED-LATER-COMMENT" in text and SECRET not in text
    # Publishing the entry that is not shared yet: one touch, naming it by its header hash.
    card = card_of(setup.ui.listing("answered"), "docs.language")
    assert card["unpublished"] == 1
    body = {"workspace": setup.workspace, "id": card["id"], "action": "publish", **shown(card)}
    given = setup.ui.sign_challenge(dict(body), SESSION)
    setup.ui.act({**body, "signed": passkey.assertion(given)}, SESSION)
    published = lines_of(setup.project)[-1]
    assert published["header"]["kind"] == "publish" and published["body"]["through"] < published["header"]["seq"]
    assert card_of(setup.ui.listing("answered"), "docs.language")["unpublished"] == 0
    code, text = exported(setup, capsys, "third.jsonl")
    assert SECRET in text  # the owner published it
    assert verified(capsys, "--shared", str(setup.tmp / "third.jsonl"))[0] == 0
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
                     "--include-unvouched", listed_seqs(setup)]) == 0
    assert "ROGUE-COMMENT" not in (setup.tmp / "fifth.jsonl").read_text(encoding="utf-8")


def test_f6_a_publish_never_covers_what_comes_after_it(setup, capsys):
    store_of(setup).apply([ask("open.plan")], origin="agent")
    decision = store_of(setup).get("open.plan")
    setup.ui.act({"workspace": setup.workspace, "id": decision.id, "action": "reveal", "revision": 1}, SESSION)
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
    code, text = exported(setup, capsys, "shared.jsonl", "--include-unvouched", listed_seqs(setup))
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
    for action, extra in (("reopen", {}), ("comment", {"text": "Changed my mind, go with B."})):
        with pytest.raises(StoreError) as raised:
            setup.ui.act({"workspace": setup.workspace, "id": decision.id, "action": action, "revision": 2, **extra},
                         "another-session")
        assert raised.value.code == "signature_required", action
    assert store_of(setup).get("deploy.window").answer["signer"] == passkey.key_id
    # A deferral may stay unsigned.
    later = store_of(setup).get("deploy.later")
    until = v.iso(store_of(setup).clock() + 3 * 24 * 3600)
    assert setup.ui.act({"workspace": setup.workspace, "id": later.id, "action": "defer", "until": until,
                         "revision": 1}, SESSION)["result"]["change"] == "deferred"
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
    assert code == 1 and "\x1b" not in out and "\r" not in out and "\\x1b" in out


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

    def broken(self, header):
        if header["seq"] == 3:
            raise RuntimeError("a reader's own bug")
        return original(self, header)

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
    # The opening's body dropped too: its header says the enrolled passkey signed it, so it is named as well.
    reveal = next(line for line in lines if line["header"]["kind"] == "reveal")
    del reveal["body"], reveal["salt"]
    withheld.write_bytes(b"".join(canonical(line) + b"\n" for line in lines))
    code, out = verified(capsys, "--shared", str(withheld))
    assert f"(withheld): 2 (seq {answer['header']['seq']}, {reveal['header']['seq']})" in out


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
                     listed_seqs(setup)]) == 0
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
                       at="2026-12-09T12:00:00Z", signature=signature,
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
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "all.jsonl"),
                        "--include-unvouched", listed_seqs(setup))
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
    result = store.apply([ask("other.one")], origin="agent", noted=server._decision_noted(store))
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
        # A deferral, never signed, is written meanwhile, and its answer says its head could not be noted.
        done = setup.ui.act({"workspace": setup.workspace, "id": card["id"], "action": "defer",
                             "until": v.iso(time.time() + 10 * 86400), **shown(card)}, SESSION)
        assert done["status"] == "applied" and done["head_warning"]["reason"] == "memory_unavailable"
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
    body = {"workspace": setup.workspace, "seen": seen, "head": entry["chain_head"]}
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


@pytest.mark.parametrize("case", ["lock_is_a_link", "file_unreadable", "entry_malformed"])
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
                              "head": listed(setup)["chain_head"]}, SESSION)
    assert raised.value.code == "memory_unavailable"


def test_t8_a_copied_log_is_read_under_its_earlier_ids_only_as_the_lineage_says_and_the_tab_shows_them(setup, capsys):
    """Scenario a: the log of workspace A copied into workspace B is refused; once a process adds A's id to B's
    entry of workspace-lineage.json (a limit, as for the signer file), it is read, and the tab names that id."""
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
    lineage[other_id]["earlier"] = [setup.workspace, "not-a-registry-id", "\ud800"]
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
    store_of(setup).apply([ask("one")], origin="agent")
    owner = Authenticator(counter=False)
    enroll(setup.ui, owner)
    page_act(setup, owner, "one", "answer", option="a")
    lineage_file = setup.service.directory / "workspace-lineage.json"
    lineage = json.loads(lineage_file.read_text())
    lineage[setup.workspace]["earlier"] = ["\ud800"]
    lineage_file.write_text(json.dumps(lineage) + "\n")
    entry = listed(setup)
    assert entry.get("unreadable") is None and entry["integrity"] == {"ok": True} and entry["earlier_ids"] == []
    assert setup.ui.one(setup.workspace, entry["decisions"][0]["id"])["decision"]["status"] == "answered"
    assert server._decision_store(setup.project).state().ok
    card = entry["decisions"][0]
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
    assert f"--include-unvouched {listed_seqs(setup)}" in out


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
    --include-unvouched takes the seqs it accepts, never all at once."""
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
    first, second = str(signer["header"]["seq"]), str(introduced["header"]["seq"])
    (setup.service.directory / "aside.json").rename(setup.service.directory / "decision_signers.json")
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", first)
    assert code == 1 and "the export would share 1 item" in out and f"--include-unvouched {second}" in out
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", f"{first},{second},99")
    assert code == 1 and "names seq 99" in out
    code, out = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(setup.tmp / "z.jsonl"),
                        "--despite-head-warning", "--include-unvouched", first, "--include-unvouched", second)
    assert code == 0
    texts = [item["text"] for item in listed(setup)["unvouched"]]
    assert texts == [f'seq {first}: a signer event that is not the enrolled passkey\'s as it was enrolled: key '
                     f'{signer["body"]["key_id"]}, origin "{ORIGIN}", enrolled "2026-12-01T09:00:00Z", label "laptop"',
                     f'seq {second}: a spec event of an addendum this reader does not pin: addendum "0042", hash '
                     f'"sha256:{"4" * 64}"']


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
    "`ext` bytes": "EXT_MAX_BYTES", "`ext` levels": "EXT_DEPTH_MAX", "signer `label`": "SIGNER_LABEL_MAX",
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
    # Every limit validation.py holds is one the core names.
    limits = {name for name in dir(v) if name.isupper() and ("MAX" in name or name == "CONFIDENCE_RANGE")}
    assert limits - {"MAX_OPS", "IMPORT_MAX_OPS"} == {name for name in CORE_LIMITS.values() if name} - {"OPTION_KEY",
                                                                                                            "KEY"}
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
    # The characters: whitespace, control and format, as the core lists them.
    text = (ROOT / "docs" / "decisions-spec" / "0000-core.md").read_text(encoding="utf-8")
    whitespace = text[text.index("- Whitespace is "):text.index("- A control character")]
    assert code_points(whitespace) == {ord(char) for char in v.WHITESPACE}
    formats = text[text.index("- A format character"):text.index("These lists are the format's own")]
    assert code_points(formats) == {code for low, high in v.FORMAT_RANGES for code in range(low, high + 1)}
    control = text[text.index("- A control character"):text.index("- A format character")]
    assert code_points(control) == {code for code in range(0x110000) if 0xD800 > code and v.CONTROL.match(chr(code))
                                    } | {0x09, 0x0A}


def test_t5_a_wider_limit_comes_only_through_an_addendum_whose_events_are_critical(setup, capsys, one_asked,
                                                                                   monkeypatch):
    """The review's t11: a later version that only raised a limit (titles of 200 characters) broke this version's
    reading of its log at the owner's next signature. Raising it here is caught by the core's table; written as the
    core asks, by an addendum whose event is critical, the decision needs a newer reader and the log stays whole."""
    owner, uid = one_asked
    monkeypatch.setattr(v, "TITLE_MAX", 200)
    with pytest.raises(AssertionError):
        test_t5_the_fold_rules_live_in_the_pinned_core_and_validation_keeps_them()
    monkeypatch.undo()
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


def test_t2_an_export_holding_a_body_this_reader_cannot_show_whole_fails_for_it_named_or_not(setup, capsys,
                                                                                                one_asked):
    """The export a newer writer makes of a decision whose opening names an event of a kind this reader does not
    know holds that event's body: this reader vouches only for what it can show whole, so the file fails there
    (body_not_vouched) instead of carrying a body this reader cannot show."""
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
    seqs = listed_seqs(setup)
    code, _ = cli_run(capsys, "export", "--workspace", str(setup.project), "--out", str(out),
                      *(["--include-unvouched", seqs] if seqs else []))
    assert code == 0
    found = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    seq = note["header"]["seq"]
    assert "body" not in found[seq - 1]  # this version's export leaves it out
    assert verified(capsys, "--shared", str(out))[0] == 0
    found[seq - 1] = {**found[seq - 1], "body": note["body"], "salt": note["salt"]}
    out.write_bytes(b"".join(canonical(line) + b"\n" for line in found))
    code, text = verified(capsys, "--shared", str(out))
    assert code == 1 and f"failure at seq {seq}: body_not_vouched" in text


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
