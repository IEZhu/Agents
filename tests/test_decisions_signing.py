"""Signed answers through the Decisions tab's routes: a passkey enrolled with a WebAuthn registration and
answers, batches, outcomes and openings signed with assertions, built by a software P-256 key with the
client data and authenticator data a browser would send (tests/decisions_webauthn.py). Every check of
an assertion is refused on its own, and a refused write leaves the log as it was. A test daemon; no
model and no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import stat
import sys
import time

import httpx
import pytest
import pytest_asyncio

from src.daemon.decisions_ui import shown_directory
from src.daemon.workspaces import directory_mark
from src.decisions import __main__ as cli
from src.decisions import fold
from src.decisions import statement as statements
from src.decisions.canonical import canonical
from src.decisions.webauthn import b64url_decode
from src.decisions.signers import FILE as SIGNERS_FILE
from src.decisions.store import DecisionStore
from tests.decisions_webauthn import UP, UV, Authenticator
from tests.test_decisions_ui import NOW_KEY, PLAIN_KEY, SOON_KEY, UI, daemon, login  # noqa: F401 (a fixture)

LOCAL = {"X-Agents-UI": "1", "Origin": "http://localhost:8765"}


def service_of(http):
    return http._transport.app.state.service


def log_of(project) -> bytes:
    return (project / "data" / "decisions" / "decisions.jsonl").read_bytes()


def uid(project, key):
    return DecisionStore(project, cache=None).get(key).id


def content_of(project, key):
    """The content hash of a decision's question, as the listing sends it and the page posts it back."""
    return statements.content_hash(DecisionStore(project, cache=None).get(key).fields)


def entries_of(project, key):
    """The entries hash of a decision's applied entries, as the listing sends it and the page posts it back."""
    return fold.entries_hash(DecisionStore(project, cache=None).get(key))


def drawn(project):
    """The directory the listing names for the workspace's entry (a digest of its mark), which the page names back."""
    return shown_directory(directory_mark(project))


def shown(project, key):
    """What the page posts back of a card as it drew it: the content hash, the entries hash and the directory of the
    entry it was drawn from."""
    return {"content_hash": content_of(project, key), "entries_hash": entries_of(project, key),
            "directory": drawn(project)}


async def enroll(http, passkey, **bent) -> httpx.Response:
    options = (await http.get("/ui/api/decisions/enroll-challenge", headers=UI)).json()
    return await http.post("/ui/api/decisions/enroll", json=passkey.register(options, **bent), headers=UI)


async def challenge(http, body) -> dict:
    response = await http.post("/ui/api/decisions/sign-challenge", json=body, headers=UI)
    assert response.status_code == 200, response.text
    return response.json()


async def signed_act(http, passkey, body, **bent) -> httpx.Response:
    given = await challenge(http, body)
    return await http.post("/ui/api/decisions/act", json={**body, "signed": passkey.assertion(given, **bent)},
                           headers=UI)


@pytest_asyncio.fixture
async def enrolled(daemon):  # noqa: F811
    http, ids, project, tmp_path = daemon
    await login(http)
    passkey = Authenticator()
    response = await enroll(http, passkey)
    assert response.status_code == 200, response.text
    return http, ids, project, passkey


def answer_body(ids, project, key=SOON_KEY, **fields):
    return {"workspace": ids["project"], "id": uid(project, key), "action": "answer", "option": "a", "revision": 1,
            **shown(project, key), **fields}


def item_of(project, key, revision=1):
    return {"id": uid(project, key), "revision": revision, "content_hash": content_of(project, key),
            "entries_hash": entries_of(project, key)}


# --- enrollment --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enrollment_checks_the_registration_and_keeps_the_signer_private(daemon):  # noqa: F811
    http, _, _, _ = daemon
    await login(http)
    listed = (await http.get("/ui/api/decisions/list", headers=UI)).json()
    assert listed["signing"] | {"signers": None} == {"enrolled": False, "readable": True, "signers": None,
                                                    "rp_id": "localhost", "origin": "http://localhost:8765",
                                                    "origin_recorded": False}
    passkey = Authenticator()
    options = (await http.get("/ui/api/decisions/enroll-challenge", headers=UI)).json()
    assert options["rp"] == {"id": "localhost", "name": "Agents-Core"} and options["algorithms"] == [-7]
    assert len(options["user_id"]) == 22 and options["timeout"] == 120_000
    # Each refused registration spends its challenge and enrolls nothing.
    for bent, check in (({"origin": "http://127.0.0.1:8765"}, "origin"), ({"origin": "http://localhost:9999"}, "origin"),
                        ({"rp_id": "example.com"}, "rp_id_hash"), ({"flags": UP}, "user_verified"),
                        ({"flags": UV}, "user_present"), ({"algorithm": -257}, "algorithm")):
        response = await enroll(http, passkey, **bent)
        assert (response.status_code, response.json()["code"]) == (400, "signature_invalid"), bent
        assert response.json()["error"].startswith(f"signature_invalid: {check}:"), bent
    registration = passkey.register((await http.get("/ui/api/decisions/enroll-challenge", headers=UI)).json(),
                                    label="Alex")
    registration["client_data_json"] = registration["client_data_json"][:-2] + "xx"
    assert (await http.post("/ui/api/decisions/enroll", json=registration, headers=UI)).status_code == 400
    assert not (service_of(http).directory / SIGNERS_FILE).exists()
    response = await enroll(http, passkey, label="  Alex  ")
    assert response.status_code == 200 and response.json()["signer"]["key_id"] == passkey.key_id
    signers = service_of(http).directory / SIGNERS_FILE
    record = json.loads(signers.read_text(encoding="utf-8"))["signers"][0]
    assert record | {"created_at": None} == {"key_id": passkey.key_id, "credential_id": passkey.credential_id,
                                             "public_key_spki": record["public_key_spki"], "label": "Alex",
                                             "created_at": None, "sign_count": 0,
                                             "origins": [{"origin": "http://localhost:8765"}]}
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(signers).st_mode) == 0o600
    listed = (await http.get("/ui/api/decisions/list", headers=UI)).json()
    assert listed["signing"]["enrolled"] is True and listed["signing"]["signers"][0]["label"] == "Alex"
    assert listed["signing"]["origin_recorded"] is True
    assert listed["signing"]["signers"][0]["origins"] == ["http://localhost:8765"]
    assert len(listed["signing"]["signers"][0]["fingerprint"].replace(" ", "")) == 32  # 128 bits
    # One passkey per installation through the page: a second is refused before a challenge is made.
    again = await http.get("/ui/api/decisions/enroll-challenge", headers=UI)
    assert (again.status_code, again.json()["code"]) == (409, "signer_enrolled")


@pytest.mark.asyncio
async def test_an_enrollment_challenge_is_single_use_and_bound_to_its_session(daemon):  # noqa: F811
    http, _, _, _ = daemon
    await login(http)
    passkey = Authenticator()
    options = (await http.get("/ui/api/decisions/enroll-challenge", headers=UI)).json()
    other = httpx.AsyncClient(transport=http._transport, base_url="http://127.0.0.1:8765")
    await login(other)
    foreign = await other.post("/ui/api/decisions/enroll", json=passkey.register(options), headers=UI)
    assert foreign.json()["code"] == "challenge_unknown"
    assert (await http.post("/ui/api/decisions/enroll", json=passkey.register(options), headers=UI)).status_code == 200
    await other.aclose()


@pytest.mark.asyncio
async def test_an_enrollment_takes_only_the_key_its_authenticator_data_attests(daemon):  # noqa: F811
    """The first bot review of PR 935 (C1): the page posts the public key beside the authenticator data, so a process
    on the way could put a key of its own in its place while keeping the passkey's registration. The key posted must
    be the one the attested credential data carries, as an ES256 COSE key on P-256 holding kty, alg, crv, x and y."""
    http, _, _, _ = daemon
    await login(http)
    passkey, other = Authenticator(), Authenticator()
    pairs = passkey.cose_key[1:]  # the five members after the map's head
    bent = ({"public_key": other.spki},  # another key posted beside the passkey's attested one
            {"cose": other.cose_key},  # the passkey's key posted, another one attested
            {"cose": passkey.cose_key.replace(b"\x03\x26", b"\x03\x27", 1)},  # alg -8, not ES256
            {"cose": passkey.cose_key.replace(b"\x20\x01", b"\x20\x02", 1)},  # crv P-384
            {"cose": passkey.cose_key[:-1]},  # y cut short
            {"cose": b"\xa4" + pairs[:41]},  # no y: kty, alg, crv and x
            {"cose": b"\xa6" + pairs + b"\x05\x00"},  # a member no ES256 key holds
            {"cose": b"\xa6" + pairs + b"\x01\x02"},  # kty twice
            {"cose": b"\xbf" + pairs + b"\xff"},  # a map of indefinite length
            {"cose": b"\x80"})  # an array, not a map
    for change in bent:
        response = await enroll(http, passkey, **change)
        assert (response.status_code, response.json()["code"]) == (400, "signature_invalid"), change
        assert response.json()["error"].startswith("signature_invalid: public_key:"), change
    assert not (service_of(http).directory / SIGNERS_FILE).exists()
    response = await enroll(http, passkey)
    assert response.status_code == 200 and response.json()["signer"]["key_id"] == passkey.key_id


# --- signed answers -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_signed_answer_carries_its_signature_and_the_log_verifies_alone(enrolled, capsys):
    http, ids, project, passkey = enrolled
    review = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
    body = answer_body(ids, project, confidence=80, expected="Cheaper runs", review_at=review)
    given = await challenge(http, body)
    assert given["rp_id"] == "localhost" and given["allow_credentials"] == [passkey.credential_id]
    # The statement comes with its challenge, which is the SHA-256 of its canonical bytes.
    statement = given["statement"]
    assert statement["kind"] == "answer" and statement["confidence"] == 80 and len(statement["items"]) == 1
    assert hashlib.sha256(canonical(statement)).digest() == b64url_decode(given["challenge"], 32)
    response = await http.post("/ui/api/decisions/act", json={**body, "signed": passkey.assertion(given)}, headers=UI)
    assert response.status_code == 200, response.text
    answer = response.json()["decision"]["answer"]
    assert answer | {"at": None} == {"option": "a", "text": "", "by": "ui", "at": None, "signer": passkey.key_id,
                                     "signer_enrolled": True, "followed_recommendation": True, "confidence": 80,
                                     "expected": "Cheaper runs", "review_at": review}
    lines = [json.loads(line) for line in log_of(project).decode("utf-8").splitlines()]
    signer, event = lines[-2], lines[-1]
    assert signer["header"]["kind"] == "signer" and signer["body"]["key_id"] == passkey.key_id
    assert signer["header"]["batch"] == event["header"]["batch"] and event["header"]["of"] == 2
    assert event["header"]["signature"]["key_id"] == passkey.key_id and event["header"]["signature"]["alg"] == "ES256"
    assert event["body"]["statement"]["kind"] == "answer" and event["body"]["statement"]["confidence"] == 80
    assert event["body"]["item"]["key"] == SOON_KEY and event["body"]["item"]["revision"] == 1
    assert "statement" not in event["header"]["signature"]  # the statement stays in the private body
    # The signer file keeps the counter the passkey showed.
    record = json.loads((service_of(http).directory / SIGNERS_FILE).read_text(encoding="utf-8"))["signers"][0]
    assert record["sign_count"] == passkey.count == 1
    capsys.readouterr()
    # The whole key, never the key id alone: its SHA-256.
    assert cli.main(["verify", "--workspace", str(project), "--signer", hashlib.sha256(passkey.spki).hexdigest()]) == 0
    out = capsys.readouterr().out
    assert "answers: 1 signed (1 by the enrolled passkey), 0 unsigned from the web UI, 0 from chat" in out
    assert "integrity: ok" in out and "signers: 1\n" in out
    # What verify computes first, then the signer event's own label, quoted (N9).
    assert f"  signer {passkey.key_id}, fingerprint " in out
    assert 'origins http://localhost:8765, the enrolled passkey, label "owner"' in out
    # A second answer of the same key adds no second signer event.
    second = await signed_act(http, passkey, answer_body(ids, project, NOW_KEY))
    assert second.status_code == 200
    kinds = [json.loads(line)["header"]["kind"] for line in log_of(project).decode("utf-8").splitlines()]
    assert kinds.count("signer") == 1


@pytest.mark.asyncio
async def test_an_unsigned_answer_is_refused_once_a_passkey_is_enrolled(enrolled):
    http, ids, project, passkey = enrolled
    before = log_of(project)
    for body in (answer_body(ids, project), {"workspace": ids["project"], "id": uid(project, SOON_KEY),
                                             "action": "reveal", "revision": 1, "directory": drawn(project)}):
        response = await http.post("/ui/api/decisions/act", json=body, headers=UI)
        assert (response.status_code, response.json()["code"]) == (403, "signature_required"), body
    batch = await http.post("/ui/api/decisions/batch", headers=UI, json={
        "workspace": ids["project"], "action": "accept_recommended",
        "items": [{"id": uid(project, SOON_KEY), "revision": 1}], "directory": drawn(project)})
    assert (batch.status_code, batch.json()["code"]) == (403, "signature_required")
    # A comment from the tab is signed too; a deferral stays unsigned.
    comment = await http.post("/ui/api/decisions/act", headers=UI, json={
        "workspace": ids["project"], "id": uid(project, SOON_KEY), "action": "comment", "text": "Hm", "revision": 1,
        "directory": drawn(project)})
    assert (comment.status_code, comment.json()["code"]) == (403, "signature_required")
    assert log_of(project) == before
    deferred = await http.post("/ui/api/decisions/act", headers=UI, json={
        "workspace": ids["project"], "id": uid(project, SOON_KEY), "action": "defer", "revision": 1,
        "directory": drawn(project),
        "until": (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    assert deferred.status_code == 200, deferred.text
    assert log_of(project).startswith(before) and len(log_of(project)) > len(before)


@pytest.mark.parametrize("bent,check", [
    ({"origin": "http://localhost:9999"}, "origin"),
    ({"origin": "http://127.0.0.1:8765"}, "origin"),
    ({"rp_id": "example.com"}, "rp_id_hash"),
    ({"flags": UV}, "user_present"),
    ({"flags": UP}, "user_verified"),
    ({"kind": "webauthn.create"}, "type"),
])
@pytest.mark.asyncio
async def test_each_check_of_an_assertion_refuses_it(enrolled, bent, check):
    http, ids, project, passkey = enrolled
    before = log_of(project)
    response = await signed_act(http, passkey, answer_body(ids, project), **bent)
    assert (response.status_code, response.json()["code"]) == (400, "signature_invalid"), response.text
    assert response.json()["error"].startswith(f"signature_invalid: {check}:")
    assert log_of(project) == before


@pytest.mark.asyncio
async def test_a_signature_by_another_key_or_over_another_statement_is_refused(enrolled):
    http, ids, project, passkey = enrolled
    before = log_of(project)
    forged = await signed_act(http, passkey, answer_body(ids, project), signer=Authenticator())
    assert forged.json()["error"].startswith("signature_invalid: signature:")
    other = await challenge(http, answer_body(ids, project, NOW_KEY))
    response = await signed_act(http, passkey, answer_body(ids, project), other_challenge=other["challenge"])
    assert response.json()["error"].startswith("signature_invalid: challenge:")
    # The answer must be the one the statement signs.
    given = await challenge(http, answer_body(ids, project))
    changed = await http.post("/ui/api/decisions/act", headers=UI, json={
        **answer_body(ids, project), "option": "b", "signed": passkey.assertion(given)})
    assert changed.json()["code"] == "statement_mismatch"
    assert log_of(project) == before


@pytest.mark.asyncio
async def test_a_challenge_is_single_use_expires_and_belongs_to_its_session(enrolled):
    http, ids, project, passkey = enrolled
    body = answer_body(ids, project)
    given = await challenge(http, body)
    # Another session of the same page, signed in on its own, cannot use it.
    other = httpx.AsyncClient(transport=http._transport, base_url="http://127.0.0.1:8765")
    await login(other)
    foreign = await other.post("/ui/api/decisions/act", json={**body, "signed": passkey.assertion(given)}, headers=UI)
    assert (foreign.status_code, foreign.json()["code"]) == (400, "challenge_unknown")
    await other.aclose()
    signed = passkey.assertion(given)
    assert (await http.post("/ui/api/decisions/act", json={**body, "signed": signed}, headers=UI)).status_code == 200
    again = await http.post("/ui/api/decisions/act", json={**body, "revision": 2, "signed": signed}, headers=UI)
    assert again.json()["code"] == "challenge_used"
    # Two minutes after it was given, it has expired.
    later = answer_body(ids, project, NOW_KEY)
    given = await challenge(http, later)
    decisions_ui = service_of(http).flows_ui.decisions
    decisions_ui.clock = lambda: time.time() + 121
    expired = await http.post("/ui/api/decisions/act", json={**later, "signed": passkey.assertion(given)}, headers=UI)
    assert expired.json()["code"] == "challenge_expired"
    decisions_ui.clock = time.time


@pytest.mark.asyncio
async def test_the_signature_counter_must_increase(daemon):  # noqa: F811
    http, ids, project, _ = daemon
    await login(http)
    passkey = Authenticator()
    passkey.count = 5
    assert (await enroll(http, passkey)).status_code == 200
    assert (await signed_act(http, passkey, answer_body(ids, project), count=7)).status_code == 200
    before = log_of(project)
    for count in (7, 6):
        response = await signed_act(http, passkey, answer_body(ids, project, NOW_KEY), count=count)
        assert response.json()["error"].startswith("signature_invalid: sign_count:"), count
    assert log_of(project) == before
    assert (await signed_act(http, passkey, answer_body(ids, project, NOW_KEY), count=8)).status_code == 200


@pytest.mark.asyncio
async def test_a_passkey_without_a_counter_signs_every_time(daemon):  # noqa: F811
    http, ids, project, _ = daemon
    await login(http)
    passkey = Authenticator(counter=False)
    assert (await enroll(http, passkey)).status_code == 200
    for key in (SOON_KEY, NOW_KEY):
        assert (await signed_act(http, passkey, answer_body(ids, project, key))).status_code == 200
    assert cli.main(["verify", "--workspace", str(project)]) == 0


@pytest.mark.asyncio
async def test_a_decision_that_changed_after_the_challenge_is_refused(enrolled):
    http, ids, project, passkey = enrolled
    body = answer_body(ids, project)
    # A comment moves the revision and leaves the question as it was.
    given = await challenge(http, body)
    DecisionStore(project).apply([{"op": "comment", "id": body["id"], "text": "Meanwhile", "revision": 1}],
                                 origin="ui")
    before = log_of(project)
    stale = await http.post("/ui/api/decisions/act", json={**body, "signed": passkey.assertion(given)}, headers=UI)
    assert (stale.status_code, stale.json()["code"]) == (409, "stale_revision")
    assert log_of(project) == before  # the signed request appended nothing
    # An agent revising the question changes what the user saw.
    body = answer_body(ids, project, NOW_KEY)
    given = await challenge(http, body)
    DecisionStore(project).apply([{"op": "ask", "key": NOW_KEY, "question": "Another question"}], origin="agent")
    before = log_of(project)
    changed = await http.post("/ui/api/decisions/act", json={**body, "signed": passkey.assertion(given)}, headers=UI)
    assert (changed.status_code, changed.json()["code"]) == (409, "content_changed")
    assert log_of(project) == before


@pytest.mark.asyncio
async def test_a_batch_is_one_statement_and_one_touch(enrolled, capsys):
    http, ids, project, passkey = enrolled
    items = [item_of(project, SOON_KEY), item_of(project, NOW_KEY)]
    body = {"workspace": ids["project"], "action": "accept_recommended", "items": items, "directory": drawn(project)}
    given = await challenge(http, body)
    response = await http.post("/ui/api/decisions/batch", json={**body, "signed": passkey.assertion(given)},
                               headers=UI)
    assert response.status_code == 200, response.text
    assert passkey.count == 1  # one touch
    events = [json.loads(line) for line in log_of(project).decode("utf-8").splitlines()][-2:]
    assert [event["header"]["kind"] for event in events] == ["answer", "answer"]
    assert events[0]["header"]["signature"] == events[1]["header"]["signature"]
    statement = events[0]["body"]["statement"]
    assert statement == events[1]["body"]["statement"] and statement["kind"] == "accept_recommended"
    # The statement holds each decision's item only as a digest: opening one reveals nothing of the other.
    assert len(statement["items"]) == 2 and all(item.startswith("sha256:") for item in statement["items"])
    assert SOON_KEY not in json.dumps(statement) and NOW_KEY not in json.dumps(statement)
    assert cli.main(["verify", "--workspace", str(project)]) == 0
    assert "answers: 2 signed" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_signed_outcomes_and_an_opening_that_is_once_and_for_good(enrolled):
    http, ids, project, passkey = enrolled
    decision = uid(project, SOON_KEY)
    # Publish open: the answer and the opening, one statement, one write.
    body = answer_body(ids, project, reveal=True)
    response = await signed_act(http, passkey, body)
    assert response.status_code == 200, response.text
    card = response.json()["decision"]
    assert card["visibility"] == "open" and card["status"] == "answered" and card["revision"] == 3
    lines = [json.loads(line) for line in log_of(project).decode("utf-8").splitlines()]
    assert [line["header"]["kind"] for line in lines[-2:]] == ["answer", "reveal"]
    assert [line["header"]["visibility"] for line in lines[-2:]] == ["closed", "open"]
    again = await signed_act(http, passkey, {"workspace": ids["project"], "id": decision, "action": "reveal",
                                             "revision": 3, **shown(project, SOON_KEY)})
    assert (again.status_code, again.json()["code"]) == (409, "already_open")
    outcome = {"workspace": ids["project"], "id": decision, "action": "outcome", "verdict": "as_expected",
               "note": "It held up.", "links": [{"label": "Run", "url": "https://example.com/run"}], "revision": 3,
               **shown(project, SOON_KEY)}
    response = await signed_act(http, passkey, outcome)
    assert response.status_code == 200, response.text
    recorded = response.json()["decision"]["outcomes"]
    assert recorded[0] | {"at": None} == {"verdict": "as_expected", "note": "It held up.", "by": "ui", "at": None,
                                          "links": [{"label": "Run", "url": "https://example.com/run"}],
                                          "signer": passkey.key_id, "signer_enrolled": True}
    # A closed decision opened on its own, from its card.
    other = uid(project, PLAIN_KEY)
    opened = await signed_act(http, passkey, {"workspace": ids["project"], "id": other, "action": "reveal",
                                              "revision": 1, **shown(project, PLAIN_KEY)})
    assert opened.status_code == 200 and opened.json()["decision"]["visibility"] == "open"
    state = DecisionStore(project, cache=None).state()
    assert state.ok and set(state.opened) == {decision, other}
    assert fold.card(state, state.decisions[other], time.time())["opened_at"]
