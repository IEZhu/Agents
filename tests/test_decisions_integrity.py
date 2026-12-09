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
from src.decisions.store import DecisionStore, FoldCache, Signed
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
          batch: int | None = None, of: int = 1, extra: dict | None = None, at: str | None = None) -> dict:
    """One line chained to the header ``previous``, as any process that can write the file makes it; a signed
    line takes its statement's time, which a reader holds its header to."""
    seq, salt = previous["seq"] + 1, new_salt()
    statement = body.get("statement") if signature else None
    at = at or (statement.get("at") if isinstance(statement, dict) else None) or previous["at"]
    header = {"v": 1, "seq": seq, "prev": digest(canonical(previous)), "at": at, "kind": kind, "uid": uid,
              "visibility": visibility, "body_commitment": commitment(salt, body), "signature": signature,
              "uses": [], "batch": batch or seq, "of": of, **(extra or {})}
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
    return {"key_id": passkey.key_id, "credential_id": passkey.credential_id, "alg": "ES256",
            **{name: made[name] for name in ("authenticator_data", "client_data_json", "signature")}}


def owner_signs(setup, passkey: Authenticator, key: str, *, option: str = "a", reveal: bool = False) -> None:
    """The owner's answer, signed with one touch at the daemon's page and written as the route writes it."""
    store = store_of(setup)
    decision = store.get(key)
    payload = {"answer": {"option": option, "text": ""}}
    if reveal:
        payload["reveal"] = {"entries": [hashed for _, hashed in decision.entries]}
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


def exported(setup, capsys, name: str = "shared.jsonl") -> tuple[int, str]:
    """The owner's export, made with this installation's signer file; the text is empty when it is refused."""
    out = setup.tmp / name
    capsys.readouterr()
    code = cli.main(["export", "--workspace", str(setup.project), "--out", str(out)])
    capsys.readouterr()
    return code, out.read_text(encoding="utf-8") if out.exists() else ""


def card_of(listing: dict, key: str) -> dict:
    return next(card for entry in listing["workspaces"] for card in entry["decisions"] if card["key"] == key)


def shown(card: dict) -> dict:
    """What the page posts back of a card as it drew it."""
    return {"revision": card["revision"], "content_hash": card["content_hash"], "entries_hash": card["entries_hash"]}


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
    # So it does when the statement is of a kind this reader does not know either.
    lines = lines_of(setup.project)[:-1]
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
    code, text = exported(setup, capsys)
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
    # Publishing the entry that is not shared yet: one touch, naming the seq it covers.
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
                     "--include-unvouched"]) == 0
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
    code, text = exported(setup, capsys)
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


def test_f17_the_tab_and_the_documents_say_what_stays_a_limit():
    decisions = (ROOT / "docs" / "decisions.md").read_text(encoding="utf-8")
    assert "rewritten and re-linked tail verifies on its own" in " ".join(decisions.split())
    page = (ROOT / "src" / "daemon" / "flows_ui.html").read_text(encoding="utf-8")
    script = page[page.index("// --- Decisions"):page.index("// --- tabs")]
    assert 'code === "signer_enrolled"' in script and "you did not just enroll this one" in script

