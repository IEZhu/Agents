"""The Decisions tab of the web UI: the registered workspaces' decision queues, answered by the user.

A queue lives in ``<workspace>/data/decisions/`` (``src/decisions/store.py``); these routes serve the
queues of the workspaces in the daemon's registry, addressed by the registry's workspace id and never by
a path from the request, behind the UI session and the page header.

- ``GET /ui/api/decisions/list?status=``: per registered workspace that has a queue, or whose log lost a head the
  daemon remembers (one moved aside or cut to nothing, listed with that warning), or that has none while the
  daemon's memory of heads cannot be used to tell (listed with that warning) (its id and display
  name), the decisions the status shows as cards (every field but the history, with the content hash
  of the question as shown) in the queue's order, with counts by status and by group, the answered
  decisions whose review date has come, counts of the answers per signer, the log's signers (which of
  them is the enrolled passkey), the log's head, whether its chain verifies and, when the log no longer
  holds the newest head the daemon saw of it, that head (``head_warning``), and the workspace's earlier
  registry ids, which its statements may name too (``earlier_ids``), or why none is known when the registry's
  lineage cannot be read (``lineage_warning``), and the directory it was read from (``directory``, a digest of
  its mark that names no path). The warning, the head and the cards of an entry come from one fold of its
  log. ``status`` is ``open``
  (the default, with the deferred decisions now due), ``answered``, ``deferred``, ``withdrawn``,
  ``review_due`` or ``all``. Beside them ``waiting``, the Also waiting strip (work-map nodes that need
  attention, counts only), and ``signing``: whether a passkey is enrolled, its fingerprint, the
  origins it signs at and the origin of this page.
- ``GET /ui/api/decisions/one?workspace=&id=``: one decision with its history (every card carries it).
- ``POST /ui/api/decisions/act`` ``{workspace, id, action, …, revision, content_hash?, entries_hash?,
  directory, signed?}``: the user's answer, deferral, comment, reopening, outcome, opening or publish of one
  decision, in the directory the listing named for the entry the page drew it from (``content_changed`` when
  another stands at the path, nothing written), answered with its card, or with ``decision`` null and
  ``refresh`` when the card cannot be read back after the write, which stands.
- ``POST /ui/api/decisions/batch`` ``{workspace, action: accept_recommended, items: [{id, revision,
  content_hash?, entries_hash?}], directory, signed?}``: each listed decision answered with its recommended
  option, all or none, in the directory the page drew them from, as ``act``.
- ``GET /ui/api/decisions/enroll-challenge`` and ``POST /ui/api/decisions/enroll``: a passkey enrolled
  with navigator.credentials.create, while none is.
- ``POST /ui/api/decisions/sign-challenge``: the statement an action would sign, and its challenge for
  navigator.credentials.get, given only for the directory the page drew the decision from (the body names it
  as ``act`` does; ``content_changed`` when another stands at the path, nothing asked of the passkey) and kept
  with it, the only one whose act or batch takes it (``statement_mismatch`` for another that took the path
  since); with ``action: origin``, the statement that adds this page's origin.
- ``POST /ui/api/decisions/origin`` ``{signed}``: the enrolled passkey adds this page's origin, after
  the daemon's port moved.
- ``POST /ui/api/decisions/accept-head`` ``{workspace, seen, head, directory, signed?}``: the owner accepts a
  log that no longer holds the head the daemon remembers, as the page showed both heads, of the directory the
  listing named (``content_changed`` when another stands at the path, here and at its challenge); signed, with
  ``action: accept_head`` at sign-challenge, once a passkey is enrolled, and like every signed action only at an
  origin the passkey recorded (``origin_unrecorded`` otherwise), and only for the directory its challenge was given
  for (``statement_mismatch`` for another that took the path since). Daemon state, never a log event.

A read or a write opens a workspace's log through the directory whose mark it read with the workspace's earlier
ids, or is refused with content_changed (``DecisionStore._bound``), so the queue it folds, the head it notes and
the ids it holds statements to describe one directory; so is a workspace whose mark could not be read with them,
or whose directory is gone by the time it is opened. On POSIX the log is opened from that directory's own
descriptor. Windows opens by path, so there the directory at the path is compared before the log is opened and
again once it is open, with the open log held to the file the path names then (``DecisionStore._still``): a
directory swapped in between, whether it stays or is swapped back, is refused, while a process that swaps
directories at the path several times, each swap timed between two of those comparisons, is not caught by them
(docs/decisions.md, The store).

Every write holds the daemon's memory of heads (``heads.py``) from before its append, while its writer
holds the log's lock, notes there the head it will produce before it appends, and is refused with
memory_unavailable, nothing appended, when that memory cannot be held or that note cannot be written; its
answer carries ``head_warning`` when the log no longer holds the remembered head.
Sign-challenge refuses (``head_warning``) while a workspace's log no longer holds the head the daemon
remembers, or while that memory cannot be used: the owner's next signature would vouch for a tail the
daemon cannot tell from a rewritten one. A signed write is held to the remembered head again under the
log's lock, before its append, so a loss after its challenge refuses it too.

Once a passkey is enrolled, or once the workspace's log holds a signer event, the user's answers,
outcomes, openings, publishes and comments, and a reopening of a signed answer, need its signature:
the page asks for a challenge, the user touches the sensor, and the act or batch route checks the
assertion (the challenge this session was given, single use and at most two minutes old, the origin
``http://localhost:<port>`` of this daemon, which the passkey must sign at, the relying party, user
presence and verification, the counter and the signature) before the store checks that each decision
is still what was signed. The page names the content hash of each question and the entries hash of
each decision's applied entries as it showed them, and the directory the listing named for the entry it
drew them from; a decision that changed since, or another directory at the workspace's path, is refused
with content_changed, before the touch and at the act. A challenge lives in memory only, at most a few per
session. The POSTs and the enrollment challenge need the UI session, a matching Origin
and the ``X-Agents-UI`` header where every mutation of the page does (``flows_ui.py``); the reads are
the page's polls and are not activity. The reads run on threads of their own, so a write that waits
for a log's lock (at most ``store.LOCK_SECONDS``, then ``store_busy``) never holds the listing back; a
write counts in the daemon's work in flight until its thread is done, which the drain at shutdown waits
for even when it cancelled the write's request. No
answer names a path, and one workspace whose queue cannot be read never keeps the others from the
listing.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
import time

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.decisions import fold
from src.decisions import heads
from src.decisions import signers as signer_book
from src.decisions import statement as statements
from src.decisions import validation as v
from src.decisions import webauthn
from src.decisions.canonical import LINE_DEPTH, nesting
from src.decisions.heads import HeadBook
from src.decisions.signers import SignerBook
from src.decisions.store import (DecisionStore, Signed, directory_changed, opening_entries, origin_conflict,
                                 publish_entries)
from src.decisions.trust import Trust
from src.safe_store import StoreError
from src.workmap import web
from src.workmap.store import WorkmapStore, map_key
from src.workmap.view import needs_attention
from .state import read_json
from .workspaces import WorkspaceError

PREFIX = "/ui/api/decisions"
# The cards of one workspace a listing sends; the rest are counted in ``omitted``. So for the items of the
# export's list, the rest counted in ``unvouched_total``.
CARDS_MAX = 200
UNVOUCHED_MAX = 50
BODY_MAX = 64 * 1024
ACTIONS = {"answer": ("option", "text", "confidence", "expected", "review_at", "reveal", "publish"),
           "defer": ("until",),
           "comment": ("text",), "reopen": (), "outcome": ("verdict", "note", "links"), "reveal": (), "publish": ()}
SIGN_ACTIONS = ("answer", "accept_recommended", "outcome", "reveal", "publish", "comment", "reopen")
ORIGIN_ACTION = "origin"
ACCEPT_ACTION = statements.ACCEPT
LIST_FILTERS = (*v.STATUSES, "review_due", "all")
SIGNED_FIELDS = ("challenge_id", "credential_id", "authenticator_data", "client_data_json", "signature")
ENROLL_FIELDS = ("challenge_id", "label", "credential_id", "public_key", "public_key_algorithm", "client_data_json",
                 "authenticator_data")
# A challenge is single use and lives two minutes. A session keeps its newest few, and a new one past
# that drops the session's own oldest, never another session's; the whole table has a ceiling.
CHALLENGE_SECONDS = 120
CHALLENGES_PER_SESSION = 8
CHALLENGES_MAX = 1024
RP_NAME = "Agents-Core"
_STATUS = {"stale_revision": 409, "content_changed": 409, "unknown_decision": 404, "store_full": 507,
           "workspace_invalid": 400, "workspace_required": 400, "signature_required": 403, "signer_enrolled": 409,
           "no_signer": 409, "chain_broken": 409, "needs_newer_reader": 409, "already_open": 409,
           "signers_unreadable": 500, "origin_unrecorded": 409, "challenges_busy": 429,
           "signer_mismatch": 409, "origin_conflict": 409, "store_busy": 503, "head_warning": 409,
           "memory_unavailable": 503}
# Refusals whose message names no path; any other is answered with a plain sentence instead.
_PLAIN = {"invalid_request", "invalid_link", "unknown_option", "unknown_decision", "stale_revision",
          "decision_closed", "invalid_transition", "ui_only", "content_changed", "signature_required",
          "signature_invalid", "statement_mismatch", "challenge_unknown", "challenge_expired", "challenge_used",
          "signer_enrolled", "no_signer", "chain_broken", "needs_newer_reader", "already_open",
          "addendum_conflict", "signers_unreadable", "origin_unrecorded", "challenges_busy", "signer_mismatch",
          "visibility_without_reveal", "origin_conflict", "store_busy", "reference_invalid", "head_warning",
          "memory_unavailable"}
_WORDS = {"store_full": "the decision queue is full; archive its file by hand to start a new one"}
# How the page names a directory it showed: the SHA-256 of the directory's mark, in lowercase hexadecimal.
SHOWN_DIRECTORY = re.compile(r"[0-9a-f]{64}")
_executors: dict[str, ThreadPoolExecutor] = {}
_executor_lock = threading.Lock()


def shown_directory(mark: str | None) -> str | None:
    """How a listing entry names the directory it was read from, and the page names it back with every action it takes
    from that entry, its challenge and the acceptance of its log: the SHA-256 of the directory's mark
    (``workspaces.directory_mark``), which names no path; None without a mark."""
    return None if mark is None else hashlib.sha256(mark.encode("utf-8")).hexdigest()


def _pool(kind: str = "write") -> ThreadPoolExecutor:
    """The decision routes' own threads, made on first use and shared by the process: two for the
    writes, which may wait for a log's lock, and two for the reads, which never wait behind them."""
    with _executor_lock:
        if kind not in _executors:
            _executors[kind] = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"agents-decisions-{kind}")
        return _executors[kind]


def is_decisions_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class DecisionsUIError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass
class Pending:
    """A challenge handed to one UI session: for an enrollment, or for a statement and the operations
    it signs, or for an acceptance of a log; the last two with the mark of the directory whose log (and
    remembered head) it was given for (``directory``), the only one that takes it."""

    kind: str
    session: str
    challenge: bytes
    expires: float
    workspace: str | None = None
    ops: list | None = None
    statement: dict | None = None
    items: dict = field(default_factory=dict)
    directory: str | None = None


class Challenges:
    """The challenges in flight, in memory only: single use, two minutes, bound to a session."""

    def __init__(self, clock):
        self.clock = clock
        self._pending: OrderedDict[str, Pending] = OrderedDict()
        self._used: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self, pending: Pending) -> str:
        """Keep a new challenge: past the session's own few, its oldest goes; another session's never."""
        identity = secrets.token_urlsafe(18)
        with self._lock:
            now = self.clock()
            for stale in [key for key, item in self._pending.items() if item.expires < now]:
                del self._pending[stale]
            mine = [key for key, item in self._pending.items() if item.session == pending.session]
            while len(mine) >= CHALLENGES_PER_SESSION:
                del self._pending[mine.pop(0)]
            if len(self._pending) >= CHALLENGES_MAX:
                raise StoreError("challenges_busy", "too many passkey prompts are waiting; try again in two minutes")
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


class EnrollmentGate:
    """What keeps a first enrollment from landing between an unsigned write's look at whether a passkey is enrolled and
    its append: the unsigned writes hold it together, an enrollment alone, and an enrollment that waits keeps new
    unsigned writes waiting behind it, so a stream of them never holds it off."""

    def __init__(self):
        self._condition = threading.Condition()
        self._shared = self._waiting = 0
        self._exclusive = False

    @contextlib.contextmanager
    def unsigned(self):
        with self._condition:
            while self._exclusive or self._waiting:
                self._condition.wait()
            self._shared += 1
        try:
            yield
        finally:
            with self._condition:
                self._shared -= 1
                self._condition.notify_all()

    @contextlib.contextmanager
    def enrolling(self):
        with self._condition:
            self._waiting += 1
            try:
                while self._exclusive or self._shared:
                    self._condition.wait()
            finally:
                self._waiting -= 1
            self._exclusive = True
        try:
            yield
        finally:
            with self._condition:
                self._exclusive = False
                self._condition.notify_all()


class DecisionsUI:
    def __init__(self, service, maps: web.FoldCache | None = None, clock=time.time):
        self.service = service
        # The Work map tab's cache when the page serves both: one fold of a map per change.
        self.maps = maps or web.FoldCache()
        self.clock = clock
        self.challenges = Challenges(lambda: self.clock())
        self.signers = SignerBook(service.directory)
        self.heads = HeadBook(service.directory, clock=lambda: self.clock())
        self._signing = threading.Lock()
        self._enrollment = EnrollmentGate()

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
                  PREFIX + "/sign-challenge": self.sign_challenge, PREFIX + "/origin": self.add_origin,
                  PREFIX + "/accept-head": self.accept_head}
        if path in reads:
            if request.method != "GET":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "GET"})
            work, pool = reads[path], _pool("read")
        elif path in writes:
            if request.method != "POST":
                return self._json({"error": "method_not_allowed"}, 405, headers={"Allow": "POST"})
            try:
                body = await self._body(request)
            except DecisionsUIError as error:
                return self._refusal(error.code, str(error), error.status)
            work, pool = (lambda: writes[path](body, session)), _pool("write")  # noqa: E731
        else:
            return self._json({"error": "not_found"}, 404)
        try:
            answer = await (self._tracked(pool, work) if path in writes else
                            asyncio.get_running_loop().run_in_executor(pool, work))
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

    async def _tracked(self, pool: ThreadPoolExecutor, work):
        """A write run on the write threads and counted in the daemon's work in flight until its thread is done, not
        only while a request waits for it: a request cancelled at shutdown leaves its write running, and the daemon's
        drain, which waits for that count, waits for the write too."""
        loop, service = asyncio.get_running_loop(), self.service
        counted = isinstance(getattr(service, "inflight", None), int)

        def release() -> None:
            service.inflight -= 1

        if counted:
            service.inflight += 1
        future = pool.submit(work)
        if counted:
            future.add_done_callback(lambda _: loop.call_soon_threadsafe(release))
        return await asyncio.wrap_future(future)

    @staticmethod
    def _json(value, status=200, **kwargs):
        headers = {"Cache-Control": "no-store", **kwargs.pop("headers", {})}
        return JSONResponse(value, status, headers=headers, **kwargs)

    def _refusal(self, code: str, message: str, status: int):
        return self._json({"status": "error", "code": code, "error": f"{code}: {message}"}, status)

    @staticmethod
    async def _body(request: Request) -> dict:
        """The body as a JSON object of UTF-8, read in pieces and refused (413) as soon as a piece would take it past
        ``BODY_MAX`` bytes, before that piece is added, so the buffer never holds more (a piece the server already
        delivered is its own), then its arrays and objects counted outside its strings before it is parsed and refused
        deeper than a line of the log may go, so a deep body is the same typed refusal as any other and never a
        RecursionError of the parser."""
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > BODY_MAX:
                raise DecisionsUIError("invalid_request", f"the request is larger than {BODY_MAX} bytes", 413)
            raw += chunk
        try:
            text = (bytes(raw) or b"{}").decode("utf-8")
        except UnicodeDecodeError:
            raise DecisionsUIError("invalid_request", "the body is JSON in UTF-8") from None
        if nesting(text) > LINE_DEPTH:
            raise DecisionsUIError("invalid_request", f"the body nests deeper than {LINE_DEPTH} levels")
        try:
            value = json.loads(text)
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

    def _lineage(self, identity: str) -> tuple[str | None, tuple[str, ...], str | None]:
        """The mark of the directory that stands at the workspace's path now, read now, the registry ids recorded for
        that directory at its other paths, and why none is known when the registry's lineage cannot be read."""
        found = getattr(self.service.registry, "lineage", None)
        return found(identity) if found else (None, (), None)

    def _trust(self, identity: str, lineage: tuple | None = None) -> Trust:
        """What the daemon's folds know beyond a log: the passkey enrolled here (its whole public key, the
        origins it signs at and its label), and the workspace's registry id with the ids the registry keeps
        for the directory at its path, one of which every statement in its log names, and that directory's
        mark, under which the daemon remembers the heads it saw of it. A workspace whose directory's mark could
        not be read with those ids (it went, or another took its path, meanwhile) is refused (content_changed):
        no route reads or writes a registered workspace without holding it to one directory."""
        mark, earlier, _ = self._lineage(identity) if lineage is None else lineage
        if mark is None:
            raise directory_changed()
        return Trust.of(self.signers.trusted(), identity, earlier, directory=mark)

    def _store(self, workspace: object) -> DecisionStore:
        if not isinstance(workspace, str):
            raise WorkspaceError("workspace_required")
        return DecisionStore(self.service.registry.resolve(workspace), trust=self._trust(workspace))

    def _attention(self, root: Path) -> dict | None:
        """How many nodes of the workspace's open work maps need attention, and in how many maps,
        among the maps the Work map tab lists; None when none does or the maps cannot be read."""
        store = WorkmapStore(root)
        try:
            names, _ = store.newest()
        except Exception:  # noqa: BLE001 - one workspace never takes the listing down
            return None
        nodes = maps = 0
        for name in names:
            try:
                workmap = self.maps.fold(store, name).workmap
            except Exception:  # noqa: BLE001 - one map never takes the listing down
                continue
            if workmap is None or workmap.closed or f"{map_key(workmap.task_id)}.jsonl" != name:
                continue
            count = sum(1 for node in workmap.nodes.values() if needs_attention(node))
            nodes, maps = nodes + count, maps + bool(count)
        return {"nodes": nodes, "maps": maps} if nodes else None

    def _signing_state(self) -> dict:
        """The enrolled passkey as the tab shows it: its key id, the fingerprint the user compares with
        their own, its label and the origins it signs at, and whether this page's origin is one."""
        try:
            records = self.signers.signers()
            readable = True
        except StoreError:
            records, readable = [], False
        signers = [{"key_id": record["key_id"], "label": record["label"], "created_at": record["created_at"],
                    "fingerprint": webauthn.fingerprint(webauthn.b64url_decode(record["public_key_spki"],
                                                                               webauthn.PUBLIC_KEY_MAX)),
                    "origins": signer_book.origins(record)} for record in records]
        return {"enrolled": self.signers.enrolled(), "readable": readable, "signers": signers,
                "rp_id": webauthn.RP_ID, "origin": self.origin,
                "origin_recorded": any(self.origin in signer["origins"] for signer in signers)}

    @staticmethod
    def _log_signers(state: fold.Folded) -> list[dict]:
        """The signers of one log, each with its fingerprint and whether it is the enrolled passkey."""
        found = []
        for key, signer in sorted(state.signers.items(), key=lambda pair: pair[1]["seq"]):
            spki = webauthn.b64url_decode(signer["public_key"], webauthn.PUBLIC_KEY_MAX)
            found.append({"key_id": key, "label": signer["label"], "fingerprint": webauthn.fingerprint(spki),
                          "origins": list(signer["origins"]), "enrolled": state.trust.key(key, spki) is not None})
        return found

    # --- reads -------------------------------------------------------------------------------------

    def listing(self, status: str) -> dict:
        status = status or "open"
        if status not in LIST_FILTERS:
            raise StoreError("invalid_request", f"status is one of {', '.join(LIST_FILTERS)}")
        now, out, waiting = self.clock(), [], []
        for identity, root in self._workspaces():
            try:
                entry = self._queue(identity, root, status, now)
            except Exception:  # noqa: BLE001 - one workspace's queue never takes the others down
                entry = {"workspace": identity, "name": root.name, "unreadable": True, "total": 0, "counts": {},
                         "groups": {}, "decisions": [], "omitted": 0, "review": [], "stats": {}, "signers": [],
                         "chain_head": None, "integrity": None}
            if entry is not None:
                out.append(entry)
            attention = self._attention(root)
            if attention:
                waiting.append({"workspace": identity, "name": root.name, **attention})
        out.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        waiting.sort(key=lambda item: (item["name"].lower(), item["workspace"]))
        return {"status": status, "workspaces": out, "waiting": waiting, "signing": self._signing_state()}

    def _queue(self, identity: str, root: Path, status: str, now: float) -> dict | None:
        """One workspace's entry of the listing; None while it has no queue and the daemon's memory of heads says
        nothing of it: a log moved aside or cut to nothing is listed with its warning, and so is a workspace with no
        queue while that memory cannot be used, which then cannot tell such a log from one never used; a workspace
        never used is not listed."""
        lineage = self._lineage(identity)
        trust = self._trust(identity, lineage)
        store = DecisionStore(root, trust=trust)
        state = store.state()
        # A log with no queue is asked without noting, so a workspace with no queue gets no entry in the memory. The
        # entry is built from the fold the warning was checked against, which a write that overtook the first read
        # makes a second one.
        warning, state = self._checked(identity, store, state, note=bool(state.decisions or state.head["seq"]))
        if not (state.decisions or state.head["seq"]) and warning is None:
            return None
        decisions = state.decisions
        unvouched = fold.unvouched(state)
        shown = fold.ordered([item for item in decisions.values() if fold.listed(item, status, now)])
        groups: dict[str, int] = {}
        for item in shown:
            groups[item.fields["group"]] = groups.get(item.fields["group"], 0) + 1
        review = fold.ordered([item for item in decisions.values() if fold.review_due(item, now)])
        return {"workspace": identity, "name": root.name, "earlier_ids": list(trust.workspaces[1:]),
                "lineage_warning": lineage[2], "total": len(decisions),
                "counts": fold.counts(state, decisions.values(), now), "groups": groups,
                "decisions": [fold.card(state, item, now) for item in shown[:CARDS_MAX]],
                "omitted": max(0, len(shown) - CARDS_MAX),
                "review": [fold.card(state, item, now) for item in review[:CARDS_MAX]],
                "stats": fold.stats(decisions.values()), "signers": self._log_signers(state),
                "chain_head": dict(state.head), "integrity": dict(state.integrity), "head_warning": warning,
                # The directory the entry was read from, as the page names it back to accept its log.
                "directory": shown_directory(trust.directory),
                # What an export would share that the owner did not open, as the export lists it, and how many
                # events of writes that did not apply the log holds (the product's own writers write none).
                "unvouched": [{**item, "text": fold.unvouched_text(item)} for item in unvouched[:UNVOUCHED_MAX]],
                "unvouched_total": len(unvouched), "not_applied": len(state.not_applied)}

    def _checked(self, identity: str, store: DecisionStore, state: fold.Folded, *,
                 note: bool = True) -> tuple[dict | None, fold.Folded]:
        """The head warning for the workspace's log as ``state`` holds it, and the fold it was checked against: a fold a
        write overtook is read again before it warns (``HeadBook.check``), and then that second fold is the one an
        answer is built from, so its warning, its chain_head and its cards describe one log state, as decision_view's
        do (``_decision_head_warning`` in src/server.py)."""
        folds = [state]

        def reread() -> fold.Folded:
            folds.append(store.state())
            return folds[-1]

        warning = self.heads.check(identity, state, note=note, reread=reread, directory=store.trust.directory)
        return warning, folds[-1]

    def one(self, workspace: str, decision_id: str) -> dict:
        store = self._store(workspace)
        state = store.state()
        wanted = v.decision_ref("id", decision_id)
        warning, state = self._checked(workspace, store, state)
        found = state.decisions.get(wanted)
        if found is None:
            raise StoreError("unknown_decision", "no decision has this id")
        return {"workspace": workspace, "name": store.root.name, "decision": fold.record(state, found, self.clock()),
                "head_warning": warning}

    # --- the user's actions --------------------------------------------------------------------------

    @staticmethod
    def _act_ops(body: dict, *, extra=()) -> list[dict]:
        action = body.get("action")
        if not isinstance(action, str) or action not in ACTIONS:  # an array is no key: refused, never a TypeError
            raise StoreError("invalid_request", f"action is one of {', '.join(ACTIONS)}")
        fields = ACTIONS[action]
        if set(body) - {"workspace", "id", "action", "revision", "content_hash", "entries_hash", *fields, *extra}:
            raise StoreError("invalid_request", f"{action} takes workspace, id, revision, content_hash, entries_hash"
                                                + "".join(f", {name}" for name in fields))
        return [{"op": action, "id": body.get("id"), "revision": body.get("revision"),
                 **{name: body[name] for name in (*fields, "content_hash", "entries_hash") if name in body}}]

    @staticmethod
    def _batch_ops(body: dict, *, extra=()) -> list[dict]:
        if body.get("action") != "accept_recommended":
            raise StoreError("invalid_request", "action is accept_recommended")
        if set(body) - {"workspace", "action", "items", *extra}:
            raise StoreError("invalid_request", "accept_recommended takes workspace, action and items")
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= v.MAX_OPS:
            raise StoreError("invalid_request", f"items is a list of 1 to {v.MAX_OPS} {{id, revision, content_hash, "
                                                "entries_hash}")
        ops = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or set(item) - {"id", "revision", "content_hash", "entries_hash"}:
                raise StoreError("invalid_request", f"items[{index}] is {{id, revision, content_hash, entries_hash}}")
            ops.append({"op": "accept_recommended", "id": item.get("id"), "revision": item.get("revision"),
                        **{name: item[name] for name in ("content_hash", "entries_hash") if name in item}})
        return ops

    @staticmethod
    def _parsed(ops: list[dict]) -> list[dict]:
        """The operations as the store normalises them, for comparing with what was signed."""
        return [{name: value for name, value in v.parse_op(op, f"ops[{index}]", "ui").items() if name != "where"}
                for index, op in enumerate(ops)]

    def _apply(self, store: DecisionStore, ops: list[dict], body: dict, session: str) -> dict:
        """The operations applied, signed when the body carries a signature, and refused unsigned once
        a passkey is enrolled; the store refuses them too once the log holds a signer event, whether
        or not the signer file is there. The daemon's memory of heads is held from before the append,
        inside the log's lock, through the note of the head the write produced, so a tail cut before the
        next read is seen too; when it cannot be held the write is refused with memory_unavailable."""
        signed = body.get("signed")
        workspace = body.get("workspace")
        memory = (lambda: self.heads.held(workspace, directory=store.trust.directory))  # noqa: E731
        if signed is None:
            # Whether a passkey is enrolled is looked at, and the write appended, with no first enrollment between.
            with self._enrollment.unsigned():
                return store.apply(ops, origin="ui", signature_required=self.signers.enrolled(), memory=memory)
        context = self._verified(signed, workspace, ops, session, store)
        return store.apply(ops, origin="ui", signed=context, signature_required=True, memory=memory)

    def _asserted(self, signed: object, session: str, kind: str) -> tuple[Pending, dict, dict]:
        """The assertion checked against the challenge this session was given and the enrolled
        signer's key, at this daemon's origin; the challenge, the signer and the public material."""
        if not isinstance(signed, dict) or set(signed) != set(SIGNED_FIELDS):
            raise StoreError("invalid_request", f"signed is {{{', '.join(SIGNED_FIELDS)}}}")
        pending = self.challenges.take(signed["challenge_id"], session, kind)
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
        # What the log keeps of the assertion: what it signs and the key id of its signer, never the credential id
        # the page posted, which only names the passkey to this route.
        material = {"key_id": signer["key_id"], "authenticator_data": signed["authenticator_data"],
                    "client_data_json": signed["client_data_json"], "signature": signed["signature"],
                    "alg": webauthn.ALG_NAME}
        return pending, signer, material

    def _origin_recorded(self, records: list[dict]) -> None:
        """Refuses a signature at this daemon's origin unless one of ``records``, the enrolled passkeys, recorded it:
        after the daemon's port moved, the owner adds the new address with one touch, and until then the page signs
        nothing, the acceptance of a log included."""
        if not any(self.origin in signer_book.origins(record) for record in records):
            raise StoreError("origin_unrecorded", f"your passkey has not signed at {self.origin} before; add this "
                                                  "address in the Decisions tab first")

    def _verified(self, signed: object, workspace: object, ops: list[dict], session: str,
                  store: DecisionStore) -> Signed:
        """The assertion checked against the challenge this session was given for exactly these
        operations, in the directory ``store`` is held to, and the enrolled signer's key, which must sign at
        this daemon's origin."""
        pending, signer, material = self._asserted(signed, session, "sign")
        if pending.workspace != workspace or pending.ops != self._parsed(ops):
            raise StoreError("statement_mismatch", "the action is not the one the challenge was given for")
        if pending.directory != store.trust.directory:  # another directory took the path since the challenge
            raise StoreError("statement_mismatch", "the directory at the workspace's path is not the one the challenge "
                                                   "was given for; nothing was saved")
        self._origin_recorded([signer])
        added = {entry["origin"]: entry for entry in signer["origins"]}[self.origin]
        return Signed(signature=material, statement=pending.statement, items=pending.items,
                      signer={"key_id": signer["key_id"], "public_key": signer["public_key_spki"],
                              "label": signer["label"], "created_at": signer["created_at"],
                              "origin": signer["origins"][0]["origin"]},
                      origin=self.origin, origin_proof=added if "statement" in added else None)

    def _drawn_store(self, body: dict, done: str) -> DecisionStore:
        """The store of the workspace the body names, held to the directory the page drew the entry from (``directory``,
        as the listing named it): another directory that took the workspace's path since is refused (content_changed)
        before anything is read or written, so an action, its challenge or an acceptance the owner confirmed on what
        the page showed is never taken by a checkout the page did not show; ``done`` says what was not done. A body that
        names no directory, or names it in another form, is refused (invalid_request) before the workspace is read."""
        shown = body.get("directory")
        if not isinstance(shown, str) or not SHOWN_DIRECTORY.fullmatch(shown):
            raise StoreError("invalid_request", "directory names the directory the page showed, as the listing gave it")
        store = self._store(body.get("workspace"))
        if shown_directory(store.trust.directory) != shown:  # another directory took the path since the page drew it
            raise StoreError("content_changed", "the directory at the workspace's path is not the one the page showed: "
                                                f"another took its path since; {done}")
        return store

    def act(self, body: dict, session: str) -> dict:
        """The action applied, and its decision's card as the log holds it now, in the directory the page drew it from
        (``_drawn_store``). The write stands once it is appended: when the card cannot be read back after it (another
        directory took the workspace's path since, say), the answer still says that it was applied, with ``decision``
        null and ``refresh`` saying why, never a refusal that would claim nothing was written."""
        ops = self._act_ops(body, extra=("signed", "directory"))
        store = self._drawn_store(body, "nothing was saved")
        applied = self._apply(store, ops, body, session)
        result = applied["results"][0]
        answer = {"status": "applied", "workspace": body["workspace"], "result": result,
                  "head_warning": applied.get("head_warning")}
        try:
            state = store.state()
            answer["decision"] = fold.card(state, state.decisions[result["id"]], self.clock())
        except (StoreError, OSError, KeyError):
            answer.update(decision=None, refresh="the action was saved, but its decision could not be read back "
                                                 "after it; read the queue again")
        return answer

    def batch(self, body: dict, session: str) -> dict:
        ops = self._batch_ops(body, extra=("signed", "directory"))
        store = self._drawn_store(body, "nothing was saved")
        applied = self._apply(store, ops, body, session)
        return {"status": "applied", "workspace": body["workspace"], "results": applied["results"],
                "head_warning": applied.get("head_warning")}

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
        label = v.signer_label("label", body.get("label") or "owner")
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
                  "sign_count": count, "origins": [{"origin": self.origin}]}
        with self._enrollment.enrolling():  # after every unsigned write that looked before it, before any after it
            self.signers.enroll(record)
        return {"status": "enrolled", "signer": {name: record[name] for name in ("key_id", "label", "created_at")}}

    def sign_challenge(self, body: dict, session: str) -> dict:
        """The statement an action would sign, kept for this session with the operations it covers. The
        page names the content hash of each question and the entries hash of each decision as it showed
        them; a decision that changed since is refused before the user is asked to touch the sensor, and
        so is a signature the log could not take (a reopening of an answer another key signed, or a log
        whose signer event for the passkey records another address)."""
        action = body.get("action")
        if action == ORIGIN_ACTION:
            return self._origin_challenge(body, session)
        if action == ACCEPT_ACTION:
            return self._accept_challenge(body, session)
        if action not in SIGN_ACTIONS:
            raise StoreError("invalid_request", f"action is one of {', '.join(SIGN_ACTIONS)}, {ORIGIN_ACTION}, "
                                                f"{ACCEPT_ACTION}")
        if action == "accept_recommended":
            ops = self._batch_ops(body, extra=("directory",))
        else:
            ops = self._act_ops({name: value for name, value in body.items() if name != "items"}
                                | self._one_item(body), extra=("directory",))
        signers = self.signers.signers()
        if not signers:
            raise StoreError("no_signer", "no passkey is enrolled; answer without signing, or enroll one first")
        self._origin_recorded(signers)
        parsed = self._parsed(ops)
        # Only for the directory the page drew the decision from: the owner confirms what the page showed, and the
        # challenge then keeps that directory's mark for the act or batch (_verified).
        store = self._drawn_store(body, "nothing was asked of the passkey")
        state = store.state()
        if not state.ok:
            raise StoreError("chain_broken", f"the decision log fails its check at event {state.integrity['seq']}")
        self._origin_held(signers, state)
        items, extra = [], {}
        for op in parsed:
            decision = state.decisions.get(op["id"])
            if decision is None:
                raise StoreError("unknown_decision", "no decision has this id")
            if op["content_hash"] is None or op["entries_hash"] is None:
                raise StoreError("invalid_request", "content_hash and entries_hash name the decision as the page "
                                                    "showed it")
            if op["content_hash"] != statements.content_hash(decision.fields):
                raise StoreError("content_changed", "the question changed after the page showed it; nothing was asked "
                                                    "of the passkey")
            if op["revision"] != decision.revision:
                raise StoreError("stale_revision", f"the decision is at revision {decision.revision}, "
                                                   f"not {op['revision']}")
            if op["entries_hash"] != fold.entries_hash(decision):
                raise StoreError("content_changed", "the decision's entries changed after the page showed them; "
                                                    "nothing was asked of the passkey")
            if op["op"] == "reopen" and decision.answer and decision.answer.get("signer") not in (
                    None, *(record["key_id"] for record in signers)):
                raise StoreError("signer_mismatch", "this answer was signed by another key than your passkey, and only "
                                                    "the key that signed an answer reopens it; ask the decision again "
                                                    "under a new key instead")
            items.append(statements.item(decision, payload=self._payload(op, decision, state)))
        # The owner's next signature vouches for the log up to the head its statement names: never for a tail the
        # daemon cannot tell from a rewritten one. After the per-decision checks, whose conflict redraws the card.
        warning = self.heads.check(body["workspace"], state, reread=store.state, directory=store.trust.directory)
        if warning is not None:
            raise StoreError("head_warning", f"{heads.words(warning)}; nothing is asked of the passkey until then")
        first = parsed[0]
        if action == "answer":
            extra = {name: first[name] for name in fold.QUALITY if name in first}
            for flag in statements.ANSWER_FLAGS:  # the answer also opens its decision, or publishes its new entries
                if first.get(flag):
                    extra[flag] = True
        statement = statements.build(action, body["workspace"], items, state.head, v.iso(self.clock()), extra)
        challenge = statements.challenge(statement)
        # The challenge keeps the directory it was given for: the act takes it only there (_verified).
        identity = self.challenges.issue(Pending("sign", session, challenge, self.clock() + CHALLENGE_SECONDS,
                                                 workspace=body["workspace"], ops=parsed, statement=statement,
                                                 items={entry["decision_id"]: entry for entry in items},
                                                 directory=store.trust.directory))
        return {"challenge_id": identity, "challenge": webauthn.b64url_encode(challenge), "statement": statement,
                "rp_id": webauthn.RP_ID, "allow_credentials": [record["credential_id"] for record in signers],
                "timeout": CHALLENGE_SECONDS * 1000}

    @staticmethod
    def _one_item(body: dict) -> dict:
        """One decision's id, revision and content hash, from ``items: [{id, revision, content_hash}]``
        or the body itself."""
        items = body.get("items")
        if items is None:
            return {}
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or set(items[0]) - {
                "id", "revision", "content_hash", "entries_hash"}:
            raise StoreError("invalid_request", "items is one {id, revision, content_hash, entries_hash} for this "
                                                "action")
        return {name: items[0][name] for name in ("id", "revision", "content_hash", "entries_hash") if name in items[0]}

    def _origin_held(self, signers: list[dict], state: fold.Folded) -> None:
        """A log whose signer event for the enrolled passkey records other origins than the daemon's,
        which is the one the passkey was enrolled at, takes no signature made here: refused before the
        touch, since only mending the log by hand helps."""
        for record in signers:
            logged = state.signers.get(record["key_id"])
            if logged is None or self.origin in logged["origins"]:
                continue
            if self.origin == signer_book.origins(record)[0]:
                raise origin_conflict()

    @staticmethod
    def _payload(op: dict, decision: fold.Decision, state: fold.Folded) -> dict | None:
        """What the item signs about its decision: the answer (and, opened or published with it, the entries the
        opening or the publish shares), the outcome, the comment, or the entries an opening or a publish shares."""
        if op["op"] == "answer":
            found = {"answer": {"option": op["option"], "text": op["text"]}}
            if op.get("reveal"):
                found["reveal"] = {"entries": opening_entries(decision)}
            elif op.get("publish"):
                through, entries = publish_entries(state, decision)
                found["publish"] = {"through": through, "entries": entries}
            return found
        if op["op"] == "accept_recommended":
            if decision.fields["recommended"] is None:
                raise StoreError("invalid_transition", "the decision has no recommended option")
            return {"answer": {"option": decision.fields["recommended"], "text": ""}}
        if op["op"] == "outcome":
            return {"outcome": {name: op[name] for name in ("verdict", "note", "links")}}
        if op["op"] == "comment":
            return {"comment": {"text": op["text"]}}
        if op["op"] == "reveal":
            return {"reveal": {"entries": opening_entries(decision)}}
        if op["op"] == "publish":
            through, entries = publish_entries(state, decision)
            return {"publish": {"through": through, "entries": entries}}
        return None

    # --- the remembered head -------------------------------------------------------------------------

    @staticmethod
    def _head_pair(value: object, where: str) -> dict:
        if (not isinstance(value, dict) or set(value) != {"seq", "hash"} or not isinstance(value["seq"], int)
                or isinstance(value["seq"], bool) or not isinstance(value["hash"], str)):
            raise StoreError("invalid_request", f"{where} is {{seq, hash}} as the page showed it")
        return {"seq": value["seq"], "hash": value["hash"]}

    def _head_lost(self, body: dict) -> tuple[str, dict, dict, DecisionStore]:
        """The workspace, the remembered head and the log's head as the page showed them, after checking that
        they are still the warning and the log as they are now, of the directory the page showed (``directory``, as
        the listing named it), and the store that read them: held to the directory whose mark it read
        (``DecisionStore._bound``), so what accepts the log reads that directory again or nothing."""
        seen, head = self._head_pair(body.get("seen"), "seen"), self._head_pair(body.get("head"), "head")
        store = self._drawn_store(body, "nothing was changed")
        state = store.state()
        warning = self.heads.check(body["workspace"], state, note=False, directory=store.trust.directory)
        if warning is None:
            raise StoreError("invalid_transition", "this workspace's log holds the head the daemon saw; there is "
                                                   "nothing to accept")
        if warning["reason"] != heads.LOST:
            raise StoreError("memory_unavailable", f"{warning['error']}; mend decision_heads.json in the daemon's "
                                                   "state directory by hand")
        if {"seq": warning["seq"], "hash": warning["hash"]} != seen or dict(state.head) != head:
            raise StoreError("content_changed", "the log or the remembered head changed after the page showed them; "
                                                "nothing was changed")
        return body["workspace"], seen, head, store

    def _accept_challenge(self, body: dict, session: str) -> dict:
        """The statement that accepts a workspace's log as it is now, for the passkey to sign."""
        if set(body) - {"action", "workspace", "seen", "head", "directory"}:
            raise StoreError("invalid_request", f"{ACCEPT_ACTION} takes action, workspace, seen, head and directory")
        signers = self.signers.signers()
        if not signers:
            raise StoreError("no_signer", "no passkey is enrolled; accept the log without signing")
        self._origin_recorded(signers)  # as for every other signed action, before the log is read
        workspace, seen, head, store = self._head_lost(body)
        statement = statements.build_accept(workspace, seen, head, v.iso(self.clock()))
        challenge = statements.challenge(statement)
        identity = self.challenges.issue(Pending(ACCEPT_ACTION, session, challenge, self.clock() + CHALLENGE_SECONDS,
                                                 workspace=workspace, statement=statement,
                                                 directory=store.trust.directory))
        return {"challenge_id": identity, "challenge": webauthn.b64url_encode(challenge), "statement": statement,
                "rp_id": webauthn.RP_ID, "allow_credentials": [record["credential_id"] for record in signers],
                "timeout": CHALLENGE_SECONDS * 1000}

    def accept_head(self, body: dict, session: str) -> dict:
        """The owner accepts a workspace's log as it is now, after the page showed the head the daemon remembers
        and the head the log holds: the daemon's memory takes the log's head. Signed with one touch once a
        passkey is enrolled; daemon state, never a log event."""
        if (set(body) - {"workspace", "seen", "head", "directory", "signed", "action"}
                or body.get("action", ACCEPT_ACTION) != ACCEPT_ACTION):
            raise StoreError("invalid_request", "accept-head takes workspace, seen, head, directory and signed")
        workspace, seen, head, store = self._head_lost(body)
        with self._enrollment.unsigned():  # an acceptance taken unsigned is never taken after a first enrollment
            if self.signers.enrolled():
                if body.get("signed") is None:
                    raise StoreError("signature_required", "a passkey is enrolled, so accepting the log is signed with "
                                                           "it")
                pending, signer, _ = self._asserted(body["signed"], session, ACCEPT_ACTION)
                if (pending.workspace != workspace or pending.statement["seen"] != seen
                        or pending.statement["head"] != head):
                    raise StoreError("statement_mismatch", "the acceptance is not the one the challenge was given for")
                if pending.directory != store.trust.directory:  # another directory took the path since the challenge
                    raise StoreError("statement_mismatch", "the directory at the workspace's path is not the one the "
                                                           "challenge was given for; nothing was changed")
                self._origin_recorded([signer])  # a challenge given before the port moved is no way around it
            elif "signed" in body:
                raise StoreError("no_signer", "no passkey is enrolled to sign this")
            # The log is read again under its own lock, which a write takes before the memory's, and the memory changed
            # in that order: a write that landed since the page drew the heads is refused, never left out of what is
            # accepted. A log that is not there has no lock to take: it is read once more under the memory's, which
            # every write holds through its append, so a write that created it after that first read is refused too.
            # Both through the store that read the heads, held to the directory whose mark it read: another directory
            # put at the path since is refused (content_changed), never accepted under that mark.
            with store.holding() as locked:
                if dict(locked.head) != head:
                    raise StoreError("content_changed", "the log changed after the page showed it; nothing was changed")
                accepted = self.heads.accept(workspace, seen, locked, directory=locked.trust.directory,
                                             reread=store.state)
        return {"status": "accepted", "workspace": workspace, "head": accepted}

    # --- origins ------------------------------------------------------------------------------------

    def _origin_challenge(self, body: dict, session: str) -> dict:
        """The statement that adds this page's origin to the enrolled passkey, after the port moved."""
        if set(body) - {"action"}:
            raise StoreError("invalid_request", "origin takes action only")
        records = self.signers.signers()
        if not records:
            raise StoreError("no_signer", "no passkey is enrolled; enroll one first")
        record = records[0]
        if self.origin in signer_book.origins(record):
            raise StoreError("invalid_request", f"your passkey signs at {self.origin} already")
        statement = statements.build_origin(record["key_id"], self.origin, v.iso(self.clock()))
        challenge = statements.challenge(statement)
        identity = self.challenges.issue(Pending(ORIGIN_ACTION, session, challenge, self.clock() + CHALLENGE_SECONDS,
                                                 statement=statement))
        return {"challenge_id": identity, "challenge": webauthn.b64url_encode(challenge), "statement": statement,
                "rp_id": webauthn.RP_ID, "allow_credentials": [record["credential_id"]],
                "timeout": CHALLENGE_SECONDS * 1000}

    def add_origin(self, body: dict, session: str) -> dict:
        """The enrolled passkey signs, at this page's origin, the statement that adds that origin; the
        statement and its signature are kept for the logs it signs in later."""
        if set(body) != {"signed"}:
            raise StoreError("invalid_request", "origin takes signed")
        pending, signer, material = self._asserted(body["signed"], session, ORIGIN_ACTION)
        if pending.statement["key_id"] != signer["key_id"]:
            raise StoreError("statement_mismatch", "the statement names another passkey")
        self.signers.add_origin(signer["key_id"], {"origin": self.origin, "statement": pending.statement,
                                                   "signature": material})
        return {"status": "added", "origin": self.origin}
