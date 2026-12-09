"""The Decisions tab of the web UI: the registered workspaces' decision queues, answered by the user.

A queue lives in ``<workspace>/data/decisions/`` (``src/decisions/store.py``); these routes serve the
queues of the workspaces in the daemon's registry, addressed by the registry's workspace id and never by
a path from the request, behind the UI session and the page header.

- ``GET /ui/api/decisions/list?status=``: per registered workspace that has a queue (its id and display
  name), the decisions the status shows as cards (every field but the history) in the queue's order,
  with counts by status and by group, the answered decisions whose review date has come, counts of
  the answers per signer, the log's head and whether its chain verifies. ``status`` is ``open`` (the
  default, with the deferred decisions now due), ``answered``, ``deferred``, ``withdrawn``,
  ``review_due`` or ``all``. Beside them ``waiting``, the Also waiting strip (work-map nodes that need
  attention, counts only), and ``signing``: whether a passkey is enrolled and the origin it signs at.
- ``GET /ui/api/decisions/one?workspace=&id=``: one decision with its history.
- ``POST /ui/api/decisions/act`` ``{workspace, id, action, …, revision, signed?}``: the user's answer,
  deferral, comment, reopening, outcome or opening of one decision.
- ``POST /ui/api/decisions/batch`` ``{workspace, action: accept_recommended, items: [{id, revision}],
  signed?}``: each listed decision answered with its recommended option, all or none.
- ``GET /ui/api/decisions/enroll-challenge`` and ``POST /ui/api/decisions/enroll``: a passkey enrolled
  with navigator.credentials.create, while none is.
- ``POST /ui/api/decisions/sign-challenge``: the statement an answer, a batch, an outcome or an opening
  would sign, and its challenge for navigator.credentials.get.

Once a passkey is enrolled, the user's answers, outcomes and openings need its signature: the page asks
for a challenge, the user touches the sensor, and the act or batch route checks the assertion (the
challenge this session was given, single use and at most two minutes old, the origin
``http://localhost:<port>``, the relying party, user presence and verification, the counter and the
signature) before the store checks that each decision is still what was signed. A challenge lives in
memory only. The POSTs and the enrollment challenge need the UI session, a matching Origin and the
``X-Agents-UI`` header where every mutation of the page does (``flows_ui.py``); the reads are the page's
polls and are not activity. No answer names a path.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
from pathlib import Path
import secrets
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.decisions import fold
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.signers import SignerBook
from src.decisions.store import DecisionStore, Signed
from src.safe_store import StoreError
from src.workmap import web
from src.workmap.store import WorkmapStore, map_key
from src.workmap.view import needs_attention
from .state import read_json
from .workspaces import WorkspaceError

PREFIX = "/ui/api/decisions"
# The cards of one workspace a listing sends; the rest are counted in ``omitted``.
CARDS_MAX = 200
BODY_MAX = 64 * 1024
ACTIONS = {"answer": ("option", "text", "confidence", "expected", "review_at", "reveal"), "defer": ("until",),
           "comment": ("text",), "reopen": (), "outcome": ("verdict", "note", "links"), "reveal": ()}
SIGN_ACTIONS = ("answer", "accept_recommended", "outcome", "reveal")
LIST_FILTERS = (*v.STATUSES, "review_due", "all")
SIGNED_FIELDS = ("challenge_id", "credential_id", "authenticator_data", "client_data_json", "signature")
ENROLL_FIELDS = ("challenge_id", "label", "credential_id", "public_key", "public_key_algorithm", "client_data_json",
                 "authenticator_data")
# A challenge is single use and lives two minutes; at most this many wait at once.
CHALLENGE_SECONDS = 120
CHALLENGES_MAX = 64
RP_NAME = "Agents-Core"
_STATUS = {"stale_revision": 409, "content_changed": 409, "unknown_decision": 404, "store_full": 507,
           "workspace_invalid": 400, "workspace_required": 400, "signature_required": 403, "signer_enrolled": 409,
           "no_signer": 409, "chain_broken": 409, "needs_newer_reader": 409, "already_open": 409,
           "signers_unreadable": 500}
# Refusals whose message names no path; any other is answered with a plain sentence instead.
_PLAIN = {"invalid_request", "invalid_link", "unknown_option", "unknown_decision", "stale_revision",
          "decision_closed", "invalid_transition", "ui_only", "content_changed", "signature_required",
          "signature_invalid", "statement_mismatch", "challenge_unknown", "challenge_expired", "challenge_used",
          "signer_enrolled", "no_signer", "chain_broken", "needs_newer_reader", "already_open",
          "addendum_conflict", "signers_unreadable"}
_WORDS = {"store_full": "the decision queue is full; archive its file by hand to start a new one"}
_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    """The decision routes' own two threads, made on first use and shared by the process."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agents-decisions")
        return _executor


def is_decisions_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class DecisionsUIError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass
class Pending:
    """A challenge handed to one UI session: for an enrollment, or for a statement and the operations
    it signs."""

    kind: str
    session: str
    challenge: bytes
    expires: float
    workspace: str | None = None
    ops: list | None = None
    statement: dict | None = None
    items: dict = field(default_factory=dict)


class Challenges:
    """The challenges in flight, in memory only: single use, two minutes, bound to a session."""

    def __init__(self, clock):
        self.clock = clock
        self._pending: OrderedDict[str, Pending] = OrderedDict()
        self._used: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self, pending: Pending) -> str:
        identity = secrets.token_urlsafe(18)
        with self._lock:
            now = self.clock()
            for stale in [key for key, item in self._pending.items() if item.expires < now]:
                del self._pending[stale]
            while len(self._pending) >= CHALLENGES_MAX:
                self._pending.popitem(last=False)
            self._pending[identity] = pending
        return identity

    def take(self, identity: object, session: str, kind: str) -> Pending:
        """The challenge, removed so it is never used again; another session's is never found."""
        if not isinstance(identity, str) or len(identity) > 64:
            raise StoreError("challenge_unknown", "the challenge is not one this session was given")
        with self._lock:
            pending = self._pending.get(identity)
            if pending is None or pending.session != session or pending.kind != kind:
                if identity in self._used and pending is None:
                    raise StoreError("challenge_used", "the challenge was used already; ask for a new one")
                raise StoreError("challenge_unknown", "the challenge is not one this session was given")
            del self._pending[identity]
            self._used[identity] = None
            while len(self._used) > 4 * CHALLENGES_MAX:
                self._used.popitem(last=False)
        if self.clock() > pending.expires:
            raise StoreError("challenge_expired", "the challenge is older than two minutes; ask for a new one")
        return pending


class DecisionsUI:
    def __init__(self, service, maps: web.FoldCache | None = None, clock=time.time):
        self.service = service
        # The Work map tab's cache when the page serves both: one fold of a map per change.
        self.maps = maps or web.FoldCache()
        self.clock = clock
        self.challenges = Challenges(lambda: self.clock())
        self.signers = SignerBook(service.directory)
        self._signing = threading.Lock()

    @property
    def origin(self) -> str:
        """The only origin a passkey signs at: WebAuthn refuses IP addresses, so localhost."""
        return f"http://localhost:{self.service.port}"

    async def handle(self, request: Request, path: str):
        query = request.query_params
        session = str(request.scope.get("agents_ui_session") or "")
        reads = {PREFIX + "/list": lambda: self.listing(query.get("status", "")),
                 PREFIX + "/one": lambda: self.one(query.get("workspace", ""), query.get("id", "")),
                 PREFIX + "/enroll-challenge": lambda: self.enroll_challenge(session)}
        writes = {PREFIX + "/act": self.act, PREFIX + "/batch": self.batch, PREFIX + "/enroll": self.enroll,
                  PREFIX + "/sign-challenge": self.sign_challenge}
        if path in reads:
            if request.method != "GET":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "GET"})
            work = reads[path]
        elif path in writes:
            if request.method != "POST":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "POST"})
            try:
                body = await self._body(request)
            except DecisionsUIError as error:
                return self._refusal(error.code, str(error), error.status)
            work = lambda: writes[path](body, session)  # noqa: E731
        else:
            return self._json({"error": "not_found"}, 404)
        try:
            answer = await asyncio.get_running_loop().run_in_executor(_pool(), work)
        except DecisionsUIError as error:
            return self._refusal(error.code, str(error), error.status)
        except StoreError as error:  # DecisionError and WorkmapError are StoreError
            message = str(error) if error.code in _PLAIN else _WORDS.get(
                error.code, "the repository's decision queue cannot be read")
            return self._refusal(error.code, message, _STATUS.get(error.code, 400 if error.code in _PLAIN else 500))
        except WorkspaceError as error:
            return self._refusal(str(error), "the workspace is not registered or is gone", 400)
        except OSError as error:
            return self._refusal("storage_error", error.strerror or "read failed", 500)
        try:
            return self._json(answer)
        except (ValueError, UnicodeError):  # a value JSON cannot carry: one queue never takes a route down
            return self._refusal("unencodable", "the queue holds a value that cannot be sent", 500)

    @staticmethod
    def _json(value, status=200, **kwargs):
        headers = {"Cache-Control": "no-store", **kwargs.pop("headers", {})}
        return JSONResponse(value, status, headers=headers, **kwargs)

    def _refusal(self, code: str, message: str, status: int):
        return self._json({"status": "error", "code": code, "error": f"{code}: {message}"}, status)

    @staticmethod
    async def _body(request: Request) -> dict:
        raw = await request.body()
        if len(raw) > BODY_MAX:
            raise DecisionsUIError("invalid_request", f"the request is larger than {BODY_MAX} bytes", 413)
        try:
            value = json.loads(raw or b"{}")
        except ValueError:
            raise DecisionsUIError("invalid_request", "the body is JSON") from None
        if not isinstance(value, dict):
            raise DecisionsUIError("invalid_request", "the body is a JSON object")
        return value

    # --- workspaces ------------------------------------------------------------------------------

    def _workspaces(self) -> list[tuple[str, Path]]:
        """The registered workspaces that still resolve, as the other tabs accept them."""
        try:
            records = read_json(self.service.registry.path, {})
        except ValueError:
            raise DecisionsUIError("registry_unreadable", "the workspace registry cannot be read", 500) from None
        found = []
        for identity in (records if isinstance(records, dict) else {}):
            try:
                found.append((identity, Path(self.service.registry.resolve(identity))))
            except WorkspaceError:
                continue
        return found

    def _store(self, workspace: object) -> DecisionStore:
        if not isinstance(workspace, str):
            raise WorkspaceError("workspace_required")
        return DecisionStore(self.service.registry.resolve(workspace))

    def _attention(self, root: Path) -> dict | None:
        """How many nodes of the workspace's open work maps need attention, and in how many maps,
        among the maps the Work map tab lists; None when none does or the maps cannot be read."""
        store = WorkmapStore(root)
        try:
            names, _ = store.newest()
        except (StoreError, OSError):
            return None
        nodes = maps = 0
        for name in names:
            try:
                workmap = self.maps.fold(store, name).workmap
            except (StoreError, OSError):
                continue
            if workmap is None or workmap.closed or f"{map_key(workmap.task_id)}.jsonl" != name:
                continue
            count = sum(1 for node in workmap.nodes.values() if needs_attention(node))
            nodes, maps = nodes + count, maps + bool(count)
        return {"nodes": nodes, "maps": maps} if nodes else None

    def _signing_state(self) -> dict:
        try:
            signers = [{name: record[name] for name in ("key_id", "label", "created_at")}
                       for record in self.signers.signers()]
            readable = True
        except StoreError:
            signers, readable = [], False
        return {"enrolled": self.signers.enrolled(), "readable": readable, "signers": signers,
                "rp_id": webauthn.RP_ID, "origin": self.origin}

    # --- reads -------------------------------------------------------------------------------------

    def listing(self, status: str) -> dict:
        status = status or "open"
        if status not in LIST_FILTERS:
            raise StoreError("invalid_request", f"status is one of {', '.join(LIST_FILTERS)}")
        now, out, waiting = self.clock(), [], []
        for identity, root in self._workspaces():
            try:
                state = DecisionStore(root).state()
            except (StoreError, OSError):
                out.append({"workspace": identity, "name": root.name, "unreadable": True, "total": 0,
                            "counts": {}, "groups": {}, "decisions": [], "omitted": 0, "review": [], "stats": {},
                            "chain_head": None, "integrity": None})
                state = None
            if state is not None and (state.decisions or state.head["seq"]):
                decisions = state.decisions
                shown = fold.ordered([item for item in decisions.values() if fold.listed(item, status, now)])
                groups: dict[str, int] = {}
                for item in shown:
                    groups[item.fields["group"]] = groups.get(item.fields["group"], 0) + 1
                review = fold.ordered([item for item in decisions.values() if fold.review_due(item, now)])
                out.append({"workspace": identity, "name": root.name, "total": len(decisions),
                            "counts": fold.counts(state, decisions.values(), now), "groups": groups,
                            "decisions": [fold.card(state, item, now) for item in shown[:CARDS_MAX]],
                            "omitted": max(0, len(shown) - CARDS_MAX),
                            "review": [fold.card(state, item, now) for item in review[:CARDS_MAX]],
                            "stats": fold.stats(decisions.values()), "chain_head": dict(state.head),
                            "integrity": dict(state.integrity)})
            attention = self._attention(root)
            if attention:
                waiting.append({"workspace": identity, "name": root.name, **attention})
        out.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        waiting.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        return {"status": status, "workspaces": out, "waiting": waiting, "signing": self._signing_state()}

    def one(self, workspace: str, decision_id: str) -> dict:
        store = self._store(workspace)
        state = store.state()
        found = state.decisions.get(v.decision_ref("id", decision_id))
        if found is None:
            raise StoreError("unknown_decision", "no decision has this id")
        return {"workspace": workspace, "name": store.root.name, "decision": fold.record(state, found, self.clock())}

    # --- the user's actions --------------------------------------------------------------------------

    @staticmethod
    def _act_ops(body: dict, *, extra=()) -> list[dict]:
        action = body.get("action")
        if action not in ACTIONS:
            raise StoreError("invalid_request", f"action is one of {', '.join(ACTIONS)}")
        fields = ACTIONS[action]
        if set(body) - {"workspace", "id", "action", "revision", *fields, *extra}:
            raise StoreError("invalid_request", f"{action} takes workspace, id, revision"
                                                + "".join(f", {name}" for name in fields))
        return [{"op": action, "id": body.get("id"), "revision": body.get("revision"),
                 **{name: body[name] for name in fields if name in body}}]

    @staticmethod
    def _batch_ops(body: dict, *, extra=()) -> list[dict]:
        if body.get("action") != "accept_recommended":
            raise StoreError("invalid_request", "action is accept_recommended")
        if set(body) - {"workspace", "action", "items", *extra}:
            raise StoreError("invalid_request", "accept_recommended takes workspace, action and items")
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= v.MAX_OPS:
            raise StoreError("invalid_request", f"items is a list of 1 to {v.MAX_OPS} {{id, revision}}")
        ops = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or set(item) - {"id", "revision"}:
                raise StoreError("invalid_request", f"items[{index}] is {{id, revision}}")
            ops.append({"op": "accept_recommended", "id": item.get("id"), "revision": item.get("revision")})
        return ops

    @staticmethod
    def _parsed(ops: list[dict]) -> list[dict]:
        """The operations as the store normalises them, for comparing with what was signed."""
        return [{name: value for name, value in v.parse_op(op, f"ops[{index}]", "ui").items() if name != "where"}
                for index, op in enumerate(ops)]

    def _apply(self, store: DecisionStore, ops: list[dict], body: dict, session: str) -> dict:
        """The operations applied, signed when the body carries a signature, and refused unsigned once
        a passkey is enrolled."""
        signed = body.get("signed")
        if signed is None:
            return store.apply(ops, origin="ui", signature_required=self.signers.enrolled())
        context = self._verified(signed, body.get("workspace"), ops, session)
        return store.apply(ops, origin="ui", signed=context, signature_required=True)

    def _verified(self, signed: object, workspace: object, ops: list[dict], session: str) -> Signed:
        """The assertion checked against the challenge this session was given for exactly these
        operations, and the enrolled signer's key."""
        if not isinstance(signed, dict) or set(signed) != set(SIGNED_FIELDS):
            raise StoreError("invalid_request", f"signed is {{{', '.join(SIGNED_FIELDS)}}}")
        pending = self.challenges.take(signed["challenge_id"], session, "sign")
        if pending.workspace != workspace or pending.ops != self._parsed(ops):
            raise StoreError("statement_mismatch", "the action is not the one the challenge was given for")
        with self._signing:
            signer = self.signers.by_credential(signed["credential_id"]) if isinstance(
                signed["credential_id"], str) else None
            if signer is None:
                raise StoreError("signature_invalid", "the credential is not an enrolled passkey")
            try:
                auth_data = webauthn.b64url_decode(signed["authenticator_data"], webauthn.AUTHENTICATOR_DATA_MAX)
                client_data = webauthn.b64url_decode(signed["client_data_json"], webauthn.CLIENT_DATA_MAX)
                signature = webauthn.b64url_decode(signed["signature"], webauthn.SIGNATURE_MAX)
                spki = webauthn.b64url_decode(signer["public_key_spki"], webauthn.PUBLIC_KEY_MAX)
                count = webauthn.check_assertion(spki, auth_data, client_data, signature, challenge=pending.challenge,
                                                 origin=self.origin, last_count=signer["sign_count"])
            except webauthn.WebAuthnError as error:
                raise StoreError("signature_invalid", f"{error.check}: {error}") from None
            self.signers.counted(signer["key_id"], count)
        material = {"key_id": signer["key_id"], "credential_id": signer["credential_id"],
                    "authenticator_data": signed["authenticator_data"], "client_data_json": signed["client_data_json"],
                    "signature": signed["signature"], "alg": webauthn.ALG_NAME}
        return Signed(signature=material, statement=pending.statement, items=pending.items,
                      signer={"key_id": signer["key_id"], "public_key": signer["public_key_spki"],
                              "label": signer["label"], "created_at": signer["created_at"]})

    def act(self, body: dict, session: str) -> dict:
        ops = self._act_ops(body, extra=("signed",))
        store = self._store(body.get("workspace"))
        result = self._apply(store, ops, body, session)["results"][0]
        state = store.state()
        return {"status": "applied", "workspace": body["workspace"], "result": result,
                "decision": fold.card(state, state.decisions[result["id"]], self.clock())}

    def batch(self, body: dict, session: str) -> dict:
        ops = self._batch_ops(body, extra=("signed",))
        store = self._store(body.get("workspace"))
        return {"status": "applied", "workspace": body["workspace"],
                "results": self._apply(store, ops, body, session)["results"]}

    # --- passkeys ------------------------------------------------------------------------------------

    def enroll_challenge(self, session: str) -> dict:
        if self.signers.enrolled():
            raise StoreError("signer_enrolled", "a passkey is enrolled already; move its file aside by hand to "
                                                "enroll another")
        challenge, user = secrets.token_bytes(32), secrets.token_bytes(16)
        identity = self.challenges.issue(Pending("enroll", session, challenge, self.clock() + CHALLENGE_SECONDS))
        return {"challenge_id": identity, "challenge": webauthn.b64url_encode(challenge),
                "rp": {"id": webauthn.RP_ID, "name": RP_NAME}, "user_id": webauthn.b64url_encode(user),
                "algorithms": [webauthn.ALG_ES256], "timeout": CHALLENGE_SECONDS * 1000, "origin": self.origin}

    def enroll(self, body: dict, session: str) -> dict:
        if set(body) - set(ENROLL_FIELDS):
            raise StoreError("invalid_request", f"enroll takes {', '.join(ENROLL_FIELDS)}")
        label = v.line("label", body.get("label") or "owner", 80, required=True)
        pending = self.challenges.take(body.get("challenge_id"), session, "enroll")
        try:
            credential = webauthn.b64url_decode(body.get("credential_id"), webauthn.CREDENTIAL_ID_MAX, "credential_id")
            spki = webauthn.b64url_decode(body.get("public_key"), webauthn.PUBLIC_KEY_MAX, "public_key")
            auth_data = webauthn.b64url_decode(body.get("authenticator_data"), webauthn.AUTHENTICATOR_DATA_MAX)
            client_data = webauthn.b64url_decode(body.get("client_data_json"), webauthn.CLIENT_DATA_MAX)
            count = webauthn.check_registration(spki, body.get("public_key_algorithm"), auth_data, client_data,
                                                credential, challenge=pending.challenge, origin=self.origin)
        except webauthn.WebAuthnError as error:
            raise StoreError("signature_invalid", f"{error.check}: {error}") from None
        record = {"key_id": webauthn.key_id(spki), "credential_id": body["credential_id"],
                  "public_key_spki": body["public_key"], "label": label, "created_at": v.iso(self.clock()),
                  "sign_count": count}
        self.signers.enroll(record)
        return {"status": "enrolled", "signer": {name: record[name] for name in ("key_id", "label", "created_at")}}

    def sign_challenge(self, body: dict, session: str) -> dict:
        """The statement an action would sign, kept for this session with the operations it covers."""
        action = body.get("action")
        if action not in SIGN_ACTIONS:
            raise StoreError("invalid_request", f"action is one of {', '.join(SIGN_ACTIONS)}")
        if action == "accept_recommended":
            ops = self._batch_ops(body)
        else:
            ops = self._act_ops({name: value for name, value in body.items() if name != "items"}
                                | self._one_item(body))
        signers = self.signers.signers()
        if not signers:
            raise StoreError("no_signer", "no passkey is enrolled; answer without signing, or enroll one first")
        parsed = self._parsed(ops)
        store = self._store(body.get("workspace"))
        state = store.state()
        if not state.ok:
            raise StoreError("chain_broken", f"the decision log fails its check at event {state.integrity['seq']}")
        items, extra = [], {}
        for op in parsed:
            decision = state.decisions.get(op["id"])
            if decision is None:
                raise StoreError("unknown_decision", "no decision has this id")
            if op["revision"] != decision.revision:
                raise StoreError("stale_revision", f"the decision is at revision {decision.revision}, "
                                                   f"not {op['revision']}")
            items.append(statements.item(decision, payload=self._payload(op, decision)))
        first = parsed[0]
        if action == "answer":
            extra = {name: first[name] for name in fold.QUALITY if name in first}
            if first.get("reveal"):
                extra["reveal"] = True
        statement = statements.build(action, body["workspace"], items, state.head, v.iso(self.clock()), extra)
        challenge = statements.challenge(statement)
        identity = self.challenges.issue(Pending("sign", session, challenge, self.clock() + CHALLENGE_SECONDS,
                                                 workspace=body["workspace"], ops=parsed, statement=statement,
                                                 items={entry["decision_id"]: entry for entry in items}))
        return {"challenge_id": identity, "challenge": webauthn.b64url_encode(challenge), "statement": statement,
                "rp_id": webauthn.RP_ID, "allow_credentials": [record["credential_id"] for record in signers],
                "timeout": CHALLENGE_SECONDS * 1000}

    @staticmethod
    def _one_item(body: dict) -> dict:
        """One decision's id and revision, from ``items: [{id, revision}]`` or the body itself."""
        items = body.get("items")
        if items is None:
            return {}
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or set(items[0]) - {
                "id", "revision"}:
            raise StoreError("invalid_request", "items is one {id, revision} for this action")
        return {"id": items[0].get("id"), "revision": items[0].get("revision")}

    @staticmethod
    def _payload(op: dict, decision: fold.Decision) -> dict | None:
        if op["op"] == "answer":
            return {"answer": {"option": op["option"], "text": op["text"]}}
        if op["op"] == "accept_recommended":
            if decision.fields["recommended"] is None:
                raise StoreError("invalid_transition", "the decision has no recommended option")
            return {"answer": {"option": decision.fields["recommended"], "text": ""}}
        if op["op"] == "outcome":
            return {"outcome": {name: op[name] for name in ("verdict", "note", "links")}}
        return None
