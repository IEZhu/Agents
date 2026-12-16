"""The web UI's library sync routes (#170): ``/ui/api/sync…`` behind the editor's session.

``FakeSyncer`` of ``test_daemon_user_sync`` stands in for the engine's git work. GitHub is the real
``GitHubAccount`` against the fake GitHub of ``test_user_sync_github`` with an in-memory token store;
scopes and conflicts use the real engine on a temporary library. Nothing reaches the network, an OS
secret store or the real daemon.
"""
import asyncio
from contextlib import asynccontextmanager
import json
import os
import socket
import threading
from types import SimpleNamespace

import httpx
import pytest

from src import user_library
from src.daemon import sync_ui
from src.daemon.sync_loop import DRAINING, UserSync
from src.daemon.sync_ui import ROUTES
from src.flows import FlowCatalog
from src.library_history import LibraryHistory
from src.user_flows import FlowLibrary
from src.user_sync import keys
from src.user_sync.engine import Syncer, SyncError
from src.user_sync.github import GitHubAccount
from tests.test_daemon_user_sync import TOKEN, FakeSyncer, make_app, running, settled, until
from tests.test_user_sync_github import (  # noqa: F401  (fake and no_real_secret_store are fixtures)
    DEVICE_CODE, GRANTED, PENDING, MemoryStore, assert_secret_free, fake, key_material, no_real_secret_store,
    public_key)
from tests.test_user_sync_github import TOKEN as GITHUB_TOKEN

UI = {"X-Agents-UI": "1", "Origin": "http://127.0.0.1:8765"}
PRIVATE = ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAAPrivateKeyMaterialForTestsOnly\n"
           "-----END OPENSSH PRIVATE KEY-----\n")
REPOSITORY = "octocat/agents-library"
THIS_KEY = public_key(3, "agents-core-sync:mac-0001")
OTHER_KEY = public_key(4, "agents-core-sync:linux-9f9f")
KEYS_PATH = f"/api/v3/repos/{REPOSITORY}/keys"


class UISyncer(FakeSyncer):
    """What the web UI calls on the engine. Git work is faked; scopes and conflicts are the real
    engine's on the same library; GitHub is a real account against the fake GitHub."""

    def __init__(self, tmp_path, account, **options):
        super().__init__(tmp_path / "library", **options)
        self.state_dir = tmp_path / "service" / "user-sync"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / keys.KEY_NAME).write_text(PRIVATE)  # served by no route
        (self.state_dir / f"{keys.KEY_NAME}.pub").write_text(THIS_KEY + "\n")
        self.allow_file_remote = False
        self.known_hosts = self.state_dir / "known_hosts"
        self.account = account
        vars(self.config).update(remote=f"git@github.com:{REPOSITORY}.git", name="Me", email="me@example.com",
                                 label="mac-0001", branch="main", private_confirmed=False,
                                 ask_new_repositories=False, deploy_key_id=None)
        self.engine = Syncer(self.library, tmp_path / "engine-state")

    def github_account(self):
        return self.account

    def github_client(self):
        if not self.account.status()["connected"]:
            raise SyncError("not_signed_in", "no GitHub account is connected here")
        return self.account.client()

    def conflicts(self):
        return self.engine.conflicts()

    def scopes(self):
        return self.engine.scopes()

    def change_scopes(self, **arguments):
        self._record("change_scopes", **arguments)
        return self.engine.change_scopes(**arguments)

    def configure(self, **arguments):
        self._record("configure", **arguments)
        return self.status()

    def resolve(self, conflict_id, action):
        self._record("resolve", id=conflict_id, action=action)
        return {"status": "resolved", "id": conflict_id, "action": action}

    def regenerate_key(self):
        self._record("regenerate_key")
        return {"status": "replaced", "deploy_key": "manual", "public_key": THIS_KEY}

    def add_deploy_key(self):
        self._record("add_deploy_key")
        return {"status": "present", "deploy_key": "present", "message": "already there"}

    def setup_github(self, repository, **arguments):
        self._record("setup_github", repository=repository, **arguments)
        return {"status": "waiting_for_access", "repository": repository, "label": "mac-0001"}

    def privacy(self):
        return "private"


class OrderSyncer(UISyncer):
    """``status()`` computes its answer first and then, when told, waits: a read that saw the state of
    when it started, as the engine's does. ``busy``: another runner holds the sync lock."""

    busy = False

    def status(self):
        with self.guard:
            self.statuses += 1
            hold, self.hold_next_status = self.hold_next_status, False
        if not self.set_up:
            answer = {"state": "off", "reason": None, "message": "sync is not set up", "conflicts": 0}
        else:
            state = ("paused" if self.config.paused else "waiting_for_access" if not self.config.started
                     else "syncing" if self.busy else "pending" if self.pending else "synced")
            answer = {"state": state, "reason": None, "message": None, "pending": self.pending,
                      "last_success": "2026-10-05T10:00:00+00:00", "conflicts": 0, "public_key": THIS_KEY,
                      "remote": f"github.com/{REPOSITORY}", "identity": {"name": "Me", "email": "me@example.com"},
                      "label": self.config.label, "retry_at": None, "fetch_minutes": self.config.fetch_minutes}
        if hold:
            self.holding_status.set()
            self.status_released.wait(10)
        return answer


async def wait_event(event, timeout=5):
    assert await asyncio.get_running_loop().run_in_executor(None, event.wait, timeout)


async def scan_now(service):
    """One scan of the loop, now; returns once it ended."""
    loop = service.user_sync
    before = loop.next_scan
    loop.next_scan = 0
    loop.wake()
    await until(lambda: loop.next_scan > before and not loop.calls)


@pytest.fixture
def account(fake, tmp_path):
    return GitHubAccount(tmp_path / "service" / "user-sync", "agents-core-sync-test", host="github.com",
                         web_url=fake.url, api_url=fake.api, client_id="Iv1.test", store=MemoryStore())


def signed_in(fake, account):
    fake.reply("GET", "/api/v3/user", 200, {"login": "octocat"})
    account.complete_sign_in(GITHUB_TOKEN)
    return account


async def sign_in(http):
    code = (await http.post("/admin/ui/code", headers={"Authorization": "Bearer " + TOKEN})).json()["code"]
    assert (await http.post("/ui/api/session", json={"code": code}, headers=UI)).status_code == 200


class Recorder:
    """Every answer's text, to show that none holds a secret."""

    def __init__(self, http):
        self.http, self.texts = http, []

    async def __call__(self, method, path, body=None, headers=UI):
        response = await self.http.request(method, path, headers=headers,
                                           content=None if body is None else json.dumps(body))
        self.texts.append(response.text)
        return response


@asynccontextmanager
async def ui(tmp_path, syncer, **options):
    app, service = make_app(tmp_path, syncer, **options)
    async with running(app) as http:
        await until(lambda: service.user_sync.armed)
        await sign_in(http)
        yield Recorder(http), service


def no_secrets(texts):
    assert_secret_free(*texts)  # the GitHub token and the device code, or any piece of them
    for text in texts:
        assert "PRIVATE KEY" not in text and "PrivateKeyMaterial" not in text


# --- access -----------------------------------------------------------------------------------


def test_conflict_text_is_read_from_git_with_native_and_legacy_ids(tmp_path):
    library = tmp_path / "library"
    user_library.ensure_root_files(library)
    current = library / "common" / "doc.md"
    current.parent.mkdir(parents=True)
    current.write_text("# Current\n")
    history = LibraryHistory(library)
    history.ensure()
    native = history.record("common/doc.md", b"# Native\n")
    legacy = "20261005T120000000000Z-aaaaaaaaaaaa"
    history.record("common/doc.md", b"# Legacy\n", version=legacy)
    records = [
        {"id": "native", "path": "common/doc.md", "local_version": native},
        {"id": "legacy", "path": "common/doc.md", "local_version": f".history/common/doc/{legacy}.md"},
        {"id": "other", "path": "common/other.md", "local_version": native},
        {"id": "private", "path": ".env", "local_version": native},
    ]
    syncer = SimpleNamespace(library=library, conflicts=lambda: records)
    assert sync_ui._conflict(syncer, "native")["mine"] == "# Native\n"
    assert sync_ui._conflict(syncer, "legacy")["mine"] == "# Legacy\n"
    assert sync_ui._conflict(syncer, "other")["mine"] is None
    assert sync_ui._conflict(syncer, "private")["mine"] is None
    assert not (library / ".history").exists()


@pytest.mark.asyncio
async def test_every_sync_route_needs_the_session_the_header_and_the_pages_origin(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    app, service = make_app(tmp_path, syncer)
    routes = [(method, path) for path, methods in ROUTES.items() for method in methods]
    assert len(routes) == 22
    async with running(app) as http:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as stranger:
            for method, path in routes:
                assert (await stranger.request(method, path, headers=UI)).status_code == 401, path
                bearer = await stranger.request(method, path, headers={**UI, "Authorization": "Bearer " + TOKEN})
                assert bearer.status_code == 401, path  # the service token is not a session
        await sign_in(http)
        for method, path in routes:
            for headers in ({"Origin": "http://127.0.0.1:8765"},  # no X-Agents-UI: a form or a link
                            {"X-Agents-UI": "1", "Origin": "http://127.0.0.1:9999"},  # another loopback port
                            {"X-Agents-UI": "1", "Origin": "https://attacker.example"}):
                response = await http.request(method, path, headers=headers)
                assert response.status_code == 403 and response.json() == {"error": "origin_not_allowed"}, \
                    (method, path, headers)
            assert (await http.request(method, path, headers={**UI, "Host": "attacker.example"})).status_code == 403
        assert syncer.calls == [] and syncer.runs == []
        # The page's own GET carries the header and, as browsers do on same-origin GETs, no Origin.
        status = await http.get("/ui/api/sync", headers={"X-Agents-UI": "1"})
        assert status.status_code == 200 and status.headers["cache-control"] == "no-store"
        assert "set-cookie" in status.headers  # the session slides like the editor's


@pytest.mark.asyncio
async def test_bad_requests_get_json_answers_and_change_nothing(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        assert (await call("GET", "/ui/api/sync/nothing")).status_code == 404
        wrong = await call("GET", "/ui/api/sync/run")
        assert wrong.status_code == 405 and wrong.headers["allow"] == "POST"
        assert (await call("DELETE", "/ui/api/sync/scopes")).headers["allow"] == "GET, PUT"
        broken = await call.http.post("/ui/api/sync/check", content=b"{not json", headers=UI)
        assert broken.status_code == 400 and broken.json()["error"] == "invalid_request"
        for path, body in [("/ui/api/sync/check", {"force": True}),
                           ("/ui/api/sync/setup", {"name": "Me", "email": "me@example.com"}),
                           ("/ui/api/sync/setup", {"github": REPOSITORY, "remote": "git@x:y/z.git", "name": "Me",
                                                   "email": "me@example.com"}),
                           ("/ui/api/sync/setup", {"github": REPOSITORY, "email": "me@example.com"}),
                           ("/ui/api/sync/setup", {"github": REPOSITORY, "name": "Me", "email": "me@example.com",
                                                   "token": "x"}),
                           ("/ui/api/sync/start", {}), ("/ui/api/sync/start", {"confirm": 5}),
                           ("/ui/api/sync/conflicts/resolve", {"id": "x", "action": "merge"}),
                           ("/ui/api/sync/machines/remove", {"id": "12"}),
                           ("/ui/api/sync/machines/remove", {"id": True})]:
            response = await call("POST", path, body)
            assert response.status_code == 400 and response.json()["error"] == "invalid_request", (path, body)
        for body in ({}, {"fetch_minutes": "5"}, {"paused": "yes"}, {"unknown": 1}, {"name": ["Me"]}):
            assert (await call("PUT", "/ui/api/sync/settings", body)).status_code == 400, body
        for body in ({}, {"exclude": "history"}, {"exclude": [5]}):
            assert (await call("PUT", "/ui/api/sync/scopes", body)).status_code == 400, body
        refused = await call("PUT", "/ui/api/sync/scopes", {"exclude": ["nope/x"]})
        assert refused.status_code == 409 and refused.json()["reason"] == "invalid"
        assert [name for name, _ in syncer.calls] == ["change_scopes"]


# --- status -----------------------------------------------------------------------------------


class ConnectionUISyncer(UISyncer):
    """A mode-bound preview and its text details, without network or library writes."""

    def preview(self, *, connection_mode=None):
        self._record("preview", connection_mode=connection_mode)
        return {"hash": connection_mode or "unselected", "connection_mode": connection_mode,
                "connection_choice_required": True, "allowed_modes": ["merge", "replace"],
                "comparison": {"files": [{"path": "common/a.md", "state": "different"}]},
                "upload": [], "download": []}

    def comparison(self, path, *, confirm, connection_mode=None, text_limit):
        self._record("comparison", path=path, confirm=confirm, connection_mode=connection_mode,
                     text_limit=text_limit)
        if confirm != (connection_mode or "unselected"):
            raise SyncError("confirmation_needed", "the preview changed; review it again")
        side = {"text": "# A\n", "binary": False, "too_large": False, "size": 4, "blob": "a" * 40}
        return {"path": path, "hash": confirm, "connection_mode": connection_mode,
                "entry": {"path": path, "state": "different"}, "local": side, "remote": side,
                "result": side, "base": None}

    def start(self, confirm, *, connection_mode=None):
        self._record("start", confirm=confirm, connection_mode=connection_mode)
        return {"status": "synced", "sent": [], "received": [], "conflicts": [], "pushed": False}


@pytest.mark.asyncio
async def test_connection_modes_and_comparison_parameters_are_checked_before_engine_work(tmp_path, account):
    syncer = ConnectionUISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        for path in ("/ui/api/sync/preview?connection_mode=discard",
                     "/ui/api/sync/preview?unexpected=merge",
                     "/ui/api/sync/comparison",
                     "/ui/api/sync/comparison?path=common/a.md",
                     "/ui/api/sync/comparison?path=common/a.md&confirm=x&connection_mode=discard"):
            response = await call("GET", path)
            assert response.status_code == 400 and response.json()["error"] == "invalid_request"
        for mode in (True, 1, "discard", ""):
            response = await call("POST", "/ui/api/sync/start",
                                  {"confirm": "x", "confirm_private": True, "connection_mode": mode})
            assert response.status_code == 400 and response.json()["error"] == "invalid_request"
        assert syncer.calls == []
        assert not syncer.config.started and not syncer.config.private_confirmed


@pytest.mark.asyncio
async def test_selected_connection_mode_and_hash_bound_details_use_the_sync_queue(tmp_path, account):
    syncer = ConnectionUISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        decided = []
        perform = service.user_sync.perform

        async def recording(command, operation, *, queued, plain=False):
            decided.append((command, queued))
            return await perform(command, operation, queued=queued, plain=plain)
        service.user_sync.perform = recording
        preview = await call("GET", "/ui/api/sync/preview?connection_mode=replace")
        assert preview.status_code == 200 and preview.json()["connection_mode"] == "replace"
        assert preview.json()["comparison"]["files"][0]["path"] == "common/a.md"
        detail = await call("GET", "/ui/api/sync/comparison?path=common%2Fa.md&confirm=replace"
                                  "&connection_mode=replace")
        assert detail.status_code == 200 and detail.json()["result"]["text"] == "# A\n"
        assert detail.headers["cache-control"] == "no-store"
        result = await call("POST", "/ui/api/sync/start", {"confirm": "replace", "connection_mode": "replace"})
        assert result.status_code == 200
        assert decided == [("preview", True), ("comparison", True), ("start", True)]
        assert syncer.calls == [
            ("preview", {"connection_mode": "replace"}),
            ("comparison", {"path": "common/a.md", "confirm": "replace", "connection_mode": "replace",
                             "text_limit": sync_ui.TEXT_LIMIT}),
            ("start", {"confirm": "replace", "connection_mode": "replace"})]


@pytest.mark.asyncio
async def test_stale_comparison_is_refused_without_starting_sync(tmp_path, account):
    syncer = ConnectionUISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        response = await call("GET", "/ui/api/sync/comparison?path=common%2Fa.md&confirm=merge"
                                    "&connection_mode=replace")
        assert response.status_code == 409 and response.json()["reason"] == "confirmation_needed"
        assert not syncer.config.started
        assert [name for name, _ in syncer.calls] == ["comparison"]


@pytest.mark.asyncio
async def test_the_status_says_what_the_page_needs(tmp_path, account):
    syncer = UISyncer(tmp_path, account)
    syncer.result = {"status": "synced", "sent": [], "received": ["common/a.md"], "received_from": ["laptop"],
                     "conflicts": [], "pushed": False}
    record = {"path": "personas/common/doc.json", "flow": "user:doc", "kind": "both_changed", "kept": "remote",
              "machine": "laptop", "time": "2026-10-05T12:00:00+00:00", "local_content": "{\"persona\": \"mine\"}"}
    conflicts = syncer.library / ".agents-sync" / "conflicts"
    conflicts.mkdir(parents=True)
    (conflicts / "20261005T120000000000Z-aaaaaaaaaa.json").write_text(json.dumps(record))
    async with ui(tmp_path, syncer) as (call, service):
        await settled(service, syncer, 1)
        response = await call("GET", "/ui/api/sync")
        status = response.json()
        assert status["state"] == "synced" and status["started"] and status["loop"]["state"] == "running"
        assert (status["repository"], status["github_repository"], status["ssh"]) == (REPOSITORY, REPOSITORY, True)
        assert status["github"] is None  # no account connected
        assert status["loop"]["last_cycle"]["received_from"] == ["laptop"]  # who sent what the cycle received
        assert status["conflict_list"] == [{"id": "20261005T120000000000Z-aaaaaaaaaa", "path": record["path"],
                                            "flow": "user:doc", "repo_key": None, "kind": "both_changed",
                                            "kept": "remote", "machine": "laptop", "time": record["time"],
                                            "deleted_on": None, "reason": None, "overlaps": None,
                                            "mine": "content"}]  # a record from before reasons
        assert "local_content" not in response.text  # the kept text stays out of the status
        no_secrets(call.texts)


@pytest.mark.asyncio
async def test_a_fresh_installation_gets_a_neutral_label_to_suggest(tmp_path, account):
    syncer = UISyncer(tmp_path, account)
    syncer.set_up = False
    async with ui(tmp_path, syncer) as (call, _):
        status = (await call("GET", "/ui/api/sync")).json()
        assert status["state"] == "off" and status["started"] is None
        label = status["suggested_label"]
        assert label.split("-")[0] in ("mac", "linux", "windows") and socket.gethostname().lower() not in label


# --- GitHub sign-in ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sign_in_keeps_the_device_code_and_the_token_in_the_daemon(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    fake.reply("POST", "/login/device/code", 200, {"device_code": DEVICE_CODE, "user_code": "WDJB-MJHT",
                                                   "verification_uri": "https://github.com/login/device",
                                                   "expires_in": 900, "interval": 5})
    async with ui(tmp_path, syncer) as (call, service):
        now = [1000.0]
        service.flows_ui.sync.clock = lambda: now[0]
        started = (await call("POST", "/ui/api/sync/github/device", {})).json()
        assert set(started) == {"attempt", "user_code", "verification_uri", "interval", "expires_in"}
        assert (started["user_code"], started["interval"]) == ("WDJB-MJHT", 5)
        polls = lambda: [request for request in fake.requests if request.path == "/login/oauth/access_token"]  # noqa: E731
        poll = f"/ui/api/sync/github/device?attempt={started['attempt']}"
        assert (await call("GET", "/ui/api/sync/github/device?attempt=guess")).status_code == 404
        early = await call("GET", poll)
        assert early.json() == {"state": "pending", "interval": 5} and polls() == []  # before the interval: no request
        fake.reply("POST", "/login/oauth/access_token", 200, PENDING)
        now[0] += 5
        assert (await call("GET", poll)).json() == {"state": "pending", "interval": 5} and len(polls()) == 1
        fake.reply("POST", "/login/oauth/access_token", 200, GRANTED)
        fake.reply("GET", "/api/v3/user", 200, {"login": "octocat"})
        now[0] += 5
        first, second = await asyncio.gather(call("GET", poll), call("GET", poll))  # one poll at a time
        answers = sorted([first, second], key=lambda response: response.status_code)
        assert answers[0].status_code == 200 and answers[0].json()["state"] == "connected"
        assert answers[0].json()["github"]["login"] == "octocat" and answers[1].status_code == 404
        assert len(polls()) == 2  # the second poll waited, and found the sign-in finished
        assert account._store.token == GITHUB_TOKEN  # kept in the store, never sent to the browser
        status = (await call("GET", "/ui/api/sync")).json()
        assert status["github"]["connected"] and status["github"]["login"] == "octocat"
        forgotten = await call("POST", "/ui/api/sync/github/forget", {})
        assert forgotten.status_code == 200 and forgotten.json()["revoke_url"].endswith("/settings/applications")
        assert account._store.token is None and (await call("GET", "/ui/api/sync")).json()["github"] is None
        no_secrets(call.texts)


@pytest.mark.asyncio
async def test_an_expired_or_refused_sign_in_ends_with_its_reason(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    code = {"device_code": DEVICE_CODE, "user_code": "WDJB-MJHT", "verification_uri": "https://github.com/login/device",
            "expires_in": 900, "interval": 5}
    async with ui(tmp_path, syncer) as (call, service):
        now = [1000.0]
        service.flows_ui.sync.clock = lambda: now[0]
        fake.reply("POST", "/login/device/code", 200, code)
        attempt = (await call("POST", "/ui/api/sync/github/device", {})).json()["attempt"]
        fake.reply("POST", "/login/oauth/access_token", 200, {"error": "access_denied"})
        now[0] += 5
        denied = await call("GET", f"/ui/api/sync/github/device?attempt={attempt}")
        assert denied.status_code == 409 and denied.json()["reason"] == "access_denied"
        assert (await call("GET", f"/ui/api/sync/github/device?attempt={attempt}")).status_code == 404
        fake.reply("POST", "/login/device/code", 200, code)
        attempt = (await call("POST", "/ui/api/sync/github/device", {})).json()["attempt"]
        now[0] += 901
        expired = await call("GET", f"/ui/api/sync/github/device?attempt={attempt}")
        assert expired.status_code == 409 and expired.json()["reason"] == "expired_token"
        no_secrets(call.texts)


# --- the sync task decides when git runs ------------------------------------------------------


@pytest.mark.asyncio
async def test_operations_that_run_git_wait_for_the_cycle_and_settings_do_not(tmp_path, account):
    syncer = UISyncer(tmp_path, account)
    async with ui(tmp_path, syncer) as (call, service):
        await settled(service, syncer, 1)
        syncer.release.clear()
        user_library.notify(syncer.library, ["common/a.md"])
        await until(syncer.running.is_set)  # a cycle runs
        checking = asyncio.create_task(call("POST", "/ui/api/sync/check", {}))
        paused = await call("PUT", "/ui/api/sync/settings", {"paused": True})
        assert paused.status_code == 200 and ("pause", {}) in syncer.calls  # at once, during the cycle
        await asyncio.sleep(.3)
        assert not checking.done() and ("check", {}) not in syncer.calls
        assert service.inflight == 0  # a waiting sync request does not hold a drain
        syncer.release.set()
        assert (await checking).status_code == 200 and ("check", {}) in syncer.calls
        assert service.user_sync.active is False  # the pause holds


@pytest.mark.asyncio
async def test_each_route_uses_the_queue_only_for_git_and_the_network(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        decided = []
        perform = service.user_sync.perform

        async def recording(command, operation, *, queued, plain=False):
            decided.append((command, queued) + (("plain",) if plain else ()))
            return await perform(command, operation, queued=queued, plain=plain)
        service.user_sync.perform = recording
        setup = {"github": REPOSITORY, "name": "Me", "email": "me@example.com", "label": "mac-0001"}
        for method, path, body in [
                ("POST", "/ui/api/sync/setup", setup),
                ("POST", "/ui/api/sync/setup", {"remote": "git@git.example.com:me/lib.git", "name": "Me",
                                                "email": "me@example.com", "trust_host_key": "SHA256:x"}),
                ("POST", "/ui/api/sync/check", {}), ("GET", "/ui/api/sync/preview", None),
                ("POST", "/ui/api/sync/start", {"confirm": "abc123", "confirm_private": True}),
                ("POST", "/ui/api/sync/run", {"confirm": "abc123"}), ("POST", "/ui/api/sync/key/regenerate", {}),
                ("PUT", "/ui/api/sync/settings", {"fetch_minutes": 10, "name": "New Me", "label": "desk"}),
                ("PUT", "/ui/api/sync/settings", {"paused": False}),
                ("PUT", "/ui/api/sync/scopes", {"exclude": ["history"]}),
                ("POST", "/ui/api/sync/conflicts/resolve", {"id": "20261005T120000000000Z-aaaaaaaaaa", "action": "keep"}),
                ("POST", "/ui/api/sync/github/add-key", {}),
                ("POST", "/ui/api/sync/setup", {"again": True, "trust_host_key": "SHA256:y"}),
                ("GET", "/ui/api/sync/machines", None), ("POST", "/ui/api/sync/machines/remove", {"id": 12}),
                ("POST", "/ui/api/sync/disconnect", {})]:
            response = await call(method, path, body)
            expected = 409 if path.endswith("/machines/remove") else 200  # signed out: not_signed_in
            assert response.status_code == expected, (path, response.text)
        # The machines read this machine's key, which a new key may be replacing: queued, but "plain",
        # as they change nothing the task tracks, so it reads no status after them.
        assert decided == [("setup", True), ("setup", True), ("check", True), ("preview", True), ("start", True),
                           ("run", True), ("regenerate_key", True), ("configure", False), ("resume", False),
                           ("scopes", False), ("resolve", False), ("add_key", True), ("setup", True),
                           ("machines", True, "plain"), ("remove_machine", True, "plain"), ("disconnect", True)]
        names = [name for name, _ in syncer.calls]
        assert names == ["setup_github", "setup", "check", "preview", "setup", "start", "regenerate_key", "configure",
                         "resume", "change_scopes", "resolve", "add_deploy_key", "setup", "disconnect"]
        # Setup again takes what sync keeps: the remote, the identity, the label and the branch.
        assert syncer.calls[12][1] == {"remote": f"git@github.com:{REPOSITORY}.git", "name": "Me",
                                       "email": "me@example.com", "label": "mac-0001", "branch": "main",
                                       "trust_host_key": "SHA256:y"}
        assert syncer.calls[0][1] == {"repository": REPOSITORY, "name": "Me", "email": "me@example.com",
                                      "label": "mac-0001"}
        assert syncer.calls[1][1]["trust_host_key"] == "SHA256:x"
        # Start with the owner's privacy confirmation records it with setup on the same remote, then starts.
        assert syncer.calls[4][1]["confirm_private"] is True and syncer.calls[5][1] == {"confirm": "abc123"}
        assert [run.confirm for run in syncer.runs if run.force] == ["abc123"]  # Sync now, with a confirmation
        assert syncer.calls[7][1] == {"fetch_minutes": 10, "name": "New Me", "label": "desk"}


# --- scopes, conflicts, machines --------------------------------------------------------------


@pytest.mark.asyncio
async def test_including_a_scope_again_needs_the_hash_of_its_upload_list(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    flows = FlowLibrary(FlowCatalog(), user_dir=syncer.library)
    flows.save("user:a", "# A\n")
    flows.save("user:a", "# A\n\nagain\n", expected_revision=flows.get("user:a")["flow"]["revision"])
    async with ui(tmp_path, syncer) as (call, _):
        groups = (await call("GET", "/ui/api/sync/scopes")).json()
        assert {group["group"]: group["syncs"] for group in groups["groups"]} == {
            "common": True, "personas": True, "history": True, "components": True, "mcp": True,
            "memory": True}
        assert groups["ask_new_repositories"] is False
        excluded = (await call("PUT", "/ui/api/sync/scopes", {"exclude": ["history"]})).json()
        assert excluded["status"] == "saved" and {"group": "history", "syncs": False} in excluded["groups"]
        asked = (await call("PUT", "/ui/api/sync/scopes", {"include": ["history"]})).json()
        assert asked["status"] == "confirmation_needed" and len(asked["hash"]) == 64
        assert asked["upload"] == []
        assert asked["history_versions"] == 1 and asked["history_blocked"] == []
        wrong = (await call("PUT", "/ui/api/sync/scopes", {"include": ["history"], "confirm": "0" * 64})).json()
        assert wrong == asked  # nothing changed
        assert "history" in json.loads((syncer.library / ".agents-sync" / "scopes.json").read_text())["exclude"]
        done = (await call("PUT", "/ui/api/sync/scopes", {"include": ["history"], "confirm": asked["hash"]})).json()
        assert done["status"] == "saved" and {"group": "history", "syncs": True} in done["groups"]
        assert json.loads((syncer.library / ".agents-sync" / "scopes.json").read_text())["exclude"] == []


@pytest.mark.asyncio
async def test_a_conflict_shows_its_texts_from_inside_the_library_only(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    library = syncer.library
    (library / "common").mkdir(parents=True)
    (library / "common" / "doc.md").write_text("# Current\n")
    version = ".history/common/doc/20261005T120000000000Z-aaaaaaaaaaaa.md"
    (library / version).parent.mkdir(parents=True)
    (library / version).write_text("# Mine\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("not the library's")
    (library / "common" / "link.md").symlink_to(outside)
    records = {"20261005T120000000000Z-aaaaaaaaaa": {"path": "common/doc.md", "flow": "user:doc", "kind": "both_changed",
                                                     "kept": "remote", "local_version": version},
               "20261005T120100000000Z-bbbbbbbbbb": {"path": "../outside.txt", "kind": "both_changed",
                                                     "local_content": "kept text"},
               "20261005T120200000000Z-cccccccccc": {"path": "common/link.md", "kind": "both_changed",
                                                     "local_version": "../outside.txt"}}
    (library / ".agents-sync" / "conflicts").mkdir(parents=True)
    for record_id, record in records.items():
        (library / ".agents-sync" / "conflicts" / f"{record_id}.json").write_text(json.dumps(record))
    async with ui(tmp_path, syncer) as (call, _):
        async def detail(record_id):
            return (await call("GET", f"/ui/api/sync/conflict?id={record_id}")).json()
        flow = await detail("20261005T120000000000Z-aaaaaaaaaa")
        assert (flow["current"], flow["mine"], flow["binary"]) == ("# Current\n", "# Mine\n", False)
        outside_path = await detail("20261005T120100000000Z-bbbbbbbbbb")
        assert (outside_path["current"], outside_path["mine"]) == (None, "kept text")
        linked = await detail("20261005T120200000000Z-cccccccccc")
        assert (linked["current"], linked["mine"]) == (None, None)
        unknown = await call("GET", "/ui/api/sync/conflict?id=20261005T120300000000Z-dddddddddd")
        assert unknown.status_code == 409 and unknown.json()["reason"] == "invalid"
        assert all("not the library's" not in text for text in call.texts)


@pytest.mark.asyncio
async def test_machines_are_the_deploy_keys_and_this_one_cannot_be_removed(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, signed_in(fake, account))
    listed = [{"id": 11, "title": "Agents-Core mac-0001", "key": key_material(THIS_KEY), "read_only": False},
              {"id": 12, "title": "Agents-Core linux-9f9f", "key": key_material(OTHER_KEY), "read_only": False,
               "created_at": "2026-10-01T08:00:00Z"},
              {"id": 13, "title": "CI deploy", "key": key_material(public_key(5)), "read_only": True}]
    fake.reply("GET", KEYS_PATH, 200, listed, repeat=True)
    async with ui(tmp_path, syncer) as (call, _):
        machines = (await call("GET", "/ui/api/sync/machines")).json()
        assert machines["available"] and machines["repository"] == REPOSITORY and machines["label"] == "mac-0001"
        assert [(m["id"], m["label"], m["this"], m["managed"]) for m in machines["machines"]] == [
            (11, "mac-0001", True, True), (12, "linux-9f9f", False, True), (13, "CI deploy", False, False)]
        foreign = await call("POST", "/ui/api/sync/machines/remove", {"id": 13})
        assert foreign.status_code == 409 and foreign.json()["reason"] == "not_a_machine"
        own = await call("POST", "/ui/api/sync/machines/remove", {"id": 11})
        assert own.status_code == 409 and own.json()["reason"] == "this_machine"
        missing = await call("POST", "/ui/api/sync/machines/remove", {"id": 99})
        assert missing.status_code == 409 and missing.json()["reason"] == "invalid"
        fake.reply("DELETE", f"{KEYS_PATH}/12", 204, None)
        removed = await call("POST", "/ui/api/sync/machines/remove", {"id": 12})
        assert removed.json() == {"status": "removed", "id": 12, "title": "Agents-Core linux-9f9f"}
        assert [r.path for r in fake.requests if r.method == "DELETE"] == [f"{KEYS_PATH}/12"]
        assert "authorization" in fake.requests[-1].headers  # the daemon called GitHub, with the token
        no_secrets(call.texts)


@pytest.mark.asyncio
async def test_machines_need_a_github_repository_and_an_account(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, _):
        signed_out = (await call("GET", "/ui/api/sync/machines")).json()
        assert signed_out["available"] is False and "Sign in to GitHub" in signed_out["message"]
        syncer.config.remote = "git@git.example.com:me/lib.git"
        elsewhere = (await call("GET", "/ui/api/sync/machines")).json()
        assert elsewhere == {"available": False, "label": "mac-0001", "machines": [],
                             "message": "The machines are listed for a repository on GitHub."}
        assert (await call("POST", "/ui/api/sync/machines/remove", {"id": 12})).json()["reason"] == "not_signed_in"


@pytest.mark.asyncio
async def test_this_machine_is_found_by_its_recorded_deploy_key_when_its_public_file_is_gone(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, signed_in(fake, account))
    (syncer.state_dir / f"{keys.KEY_NAME}.pub").unlink()  # a new key whose public file could not be written
    syncer.config.deploy_key_id = 11
    listed = [{"id": 11, "title": "Agents-Core mac-0001", "key": key_material(public_key(6)), "read_only": False},
              {"id": 12, "title": "Agents-Core linux-9f9f", "key": key_material(OTHER_KEY), "read_only": False}]
    fake.reply("GET", KEYS_PATH, 200, listed, repeat=True)
    async with ui(tmp_path, syncer) as (call, service):
        machines = (await call("GET", "/ui/api/sync/machines")).json()["machines"]
        assert [(machine["id"], machine["this"]) for machine in machines] == [(11, True), (12, False)]
        own = await call("POST", "/ui/api/sync/machines/remove", {"id": 11})
        assert own.status_code == 409 and own.json()["reason"] == "this_machine"
        await settled(service, syncer, 1)
        fake.reply("DELETE", f"{KEYS_PATH}/11", 204, None)
        done = (await call("POST", "/ui/api/sync/disconnect", {})).json()
        assert done["deploy_key"] == "removed"  # found by the recorded id
        assert [r.path for r in fake.requests if r.method == "DELETE"] == [f"{KEYS_PATH}/11"]


@pytest.mark.asyncio
async def test_the_machines_wait_for_a_running_cycle_like_a_new_key(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, signed_in(fake, account))
    fake.reply("GET", KEYS_PATH, 200, [{"id": 11, "title": "Agents-Core mac-0001", "key": key_material(THIS_KEY),
                                       "read_only": False}], repeat=True)
    async with ui(tmp_path, syncer) as (call, service):
        await settled(service, syncer, 1)
        syncer.release.clear()
        user_library.notify(syncer.library, ["common/a.md"])
        await until(syncer.running.is_set)  # a cycle runs, as one would around a new key
        listing = asyncio.create_task(call("GET", "/ui/api/sync/machines"))
        await asyncio.sleep(.3)
        assert not listing.done()
        syncer.release.set()
        assert (await listing).json()["machines"][0]["this"] is True


@pytest.mark.asyncio
async def test_disconnect_removes_this_machines_deploy_key_only_after_it_disconnected(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, signed_in(fake, account))
    fake.reply("GET", KEYS_PATH, 200, [{"id": 11, "title": "Agents-Core mac-0001", "key": key_material(THIS_KEY),
                                       "read_only": False}], repeat=True)
    async with ui(tmp_path, syncer) as (call, service):
        await settled(service, syncer, 1)
        syncer.errors["disconnect"] = SyncError("lock_held", "another sync of this library is running", state="busy")
        refused = await call("POST", "/ui/api/sync/disconnect", {})
        assert refused.status_code == 409 and refused.json()["reason"] == "lock_held"
        assert not [r for r in fake.requests if r.method == "DELETE"]  # GitHub stays as it was
        del syncer.errors["disconnect"]
        fake.reply("DELETE", f"{KEYS_PATH}/11", 204, None)
        done = (await call("POST", "/ui/api/sync/disconnect", {})).json()
        assert done["status"] == "off" and done["deploy_key"] == "removed"
        assert "Agents-Core mac-0001" in done["deploy_key_message"]
        assert [r.path for r in fake.requests if r.method == "DELETE"] == [f"{KEYS_PATH}/11"]
        no_secrets(call.texts)


@pytest.mark.asyncio
async def test_disconnect_reports_a_deploy_key_it_could_not_remove(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, signed_in(fake, account))
    fake.reply("GET", KEYS_PATH, 502, None)
    async with ui(tmp_path, syncer) as (call, _):
        done = (await call("POST", "/ui/api/sync/disconnect", {})).json()
        assert done["status"] == "off" and done["deploy_key"] == "failed"
        assert "remove it on GitHub" in done["deploy_key_message"] and ("disconnect", {}) in syncer.calls


@pytest.mark.asyncio
async def test_setup_again_on_github_adds_this_machines_deploy_key(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, _):
        signed_out = (await call("POST", "/ui/api/sync/setup", {"again": True})).json()
        assert signed_out["steps"] == [f"sign in to GitHub, then add this machine's key to {REPOSITORY}"]
        assert "add_deploy_key" not in [name for name, _ in syncer.calls]
        signed_in(fake, account)
        again = (await call("POST", "/ui/api/sync/setup", {"again": True})).json()
        assert (again["status"], again["repository"], again["deploy_key"]) == ("waiting_for_access", REPOSITORY,
                                                                              "present")
        assert again["steps"] == ["already there"] and [name for name, _ in syncer.calls][-1] == "add_deploy_key"
        syncer.config.remote = "git@git.example.com:me/lib.git"  # another host: the owner adds the key
        elsewhere = (await call("POST", "/ui/api/sync/setup", {"again": True})).json()
        assert "steps" not in elsewhere and [name for name, _ in syncer.calls].count("add_deploy_key") == 1


# --- polls, the status cache, draining and limits ---------------------------------------------


@pytest.mark.asyncio
async def test_the_pages_polls_leave_the_service_idle(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        assert (await call("PUT", "/ui/api/sync/settings", {"fetch_minutes": 10})).status_code == 200
        acted, idle = service.last_activity, []
        for path in ("/ui/api/sync", "/ui/api/sync/scopes", "/ui/api/sync/machines",
                     "/ui/api/sync/conflict?id=x", "/ui/api/sync/github/device?attempt=x"):
            await asyncio.sleep(.06)
            await call("GET", path)
            idle.append(service.health()["idle_seconds"])
        assert service.last_activity == acted  # an open page never holds back an automatic update
        assert idle == sorted(idle) and idle[-1] >= .2
        await call("POST", "/ui/api/sync/check", {})
        assert service.last_activity > acted  # what the owner asks for is activity


@pytest.mark.asyncio
async def test_a_sign_ins_polls_are_activity_while_it_waits_for_the_code(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    fake.reply("POST", "/login/device/code", 200, {"device_code": DEVICE_CODE, "user_code": "WDJB-MJHT",
                                                   "verification_uri": "https://github.com/login/device",
                                                   "expires_in": 900, "interval": 5})
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        now = [1000.0]
        service.flows_ui.sync.clock = lambda: now[0]
        attempt = (await call("POST", "/ui/api/sync/github/device", {})).json()["attempt"]
        poll = f"/ui/api/sync/github/device?attempt={attempt}"
        before = service.last_activity
        await asyncio.sleep(.05)
        assert (await call("GET", poll)).json()["state"] == "pending"  # sooner than the interval
        assert service.last_activity > before  # an update now would end the sign-in
        now[0] += 901
        assert (await call("GET", poll)).json()["reason"] == "expired_token"
        idle = service.last_activity
        await asyncio.sleep(.05)
        assert (await call("GET", poll)).status_code == 404  # none in progress: a poll is passive again
        assert service.last_activity == idle


@pytest.mark.asyncio
async def test_polls_reuse_the_kept_status_and_share_a_read_and_a_fresh_read_is_its_own(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        await until(lambda: service.user_sync.last_status is not None)  # the first scan read it
        before = syncer.statuses
        cached = (await call("GET", "/ui/api/sync")).json()
        assert cached["state"] == "waiting_for_access" and cached["loop"]["state"] == "running"
        assert syncer.statuses == before  # within a scan interval: what the loop keeps
        await call("GET", "/ui/api/sync?fresh=1")
        assert syncer.statuses == before + 1
        service.user_sync.last_status_at -= 31  # older than a scan interval: polls read again, together
        syncer.hold_next_status = True
        polls = asyncio.gather(call("GET", "/ui/api/sync"), call("GET", "/ui/api/sync"))
        await wait_event(syncer.holding_status)
        syncer.status_released.set()
        assert [response.status_code for response in await polls] == [200, 200]
        assert syncer.statuses == before + 2  # the two polls shared one read
        syncer.holding_status.clear()
        syncer.status_released.clear()
        syncer.hold_next_status = True
        first = asyncio.create_task(call("GET", "/ui/api/sync?fresh=1"))
        await wait_event(syncer.holding_status)
        second = await call("GET", "/ui/api/sync?fresh=1")  # never joins a read that began before it
        assert second.status_code == 200 and syncer.statuses == before + 4
        syncer.status_released.set()
        assert (await first).status_code == 200
        assert (await call.http.get("/admin/user-sync/status")).status_code == 200
        assert syncer.statuses == before + 5  # the admin endpoint always reads


@pytest.mark.asyncio
async def test_a_read_that_began_before_sync_now_answers_no_fresh_read_and_is_not_kept(tmp_path, account):
    syncer = OrderSyncer(tmp_path, account)
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        loop = service.user_sync
        await settled(service, syncer, 1)
        await scan_now(service)
        syncer.pending = 1                      # a change: a read that starts now sees it
        loop.last_status_at -= 31               # the cache expired: the next poll reads
        syncer.hold_next_status = True
        poll = asyncio.create_task(call("GET", "/ui/api/sync"))  # a timer's poll, slow to answer
        await wait_event(syncer.holding_status)
        assert (await call("POST", "/ui/api/sync/run", {})).status_code == 200  # Sync now uploads it
        assert loop.last_status["state"] == "synced"
        fresh = await call("GET", "/ui/api/sync?fresh=1")  # the page's read after its action: its own
        assert fresh.json()["state"] == "synced"
        syncer.status_released.set()
        assert (await poll).status_code == 200
        assert loop.last_status["state"] == "synced"  # the poll's read landed last, but began first
        for _ in range(3):  # nothing changes: the scans confirm what the loop keeps
            await scan_now(service)
        assert (await call("GET", "/ui/api/sync")).json()["state"] == "synced" == syncer.status()["state"]


@pytest.mark.asyncio
async def test_a_pause_right_after_the_page_opens_is_what_the_page_and_its_polls_show(tmp_path, account):
    syncer = OrderSyncer(tmp_path, account)
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        loop = service.user_sync
        await settled(service, syncer, 1)
        syncer.hold_next_status = True
        opening = asyncio.create_task(call("GET", "/ui/api/sync?fresh=1"))  # showSyncPage(), slow to answer
        await wait_event(syncer.holding_status)
        paused = await call("PUT", "/ui/api/sync/settings", {"paused": True})  # Pause, at once
        assert paused.json()["state"] == "paused"
        after = await call("GET", "/ui/api/sync?fresh=1")  # refreshSync(true) after it
        assert after.json()["state"] == "paused"
        syncer.status_released.set()
        assert (await opening).json()["state"] == "synced"  # what that read saw; the page dropped it
        assert loop.last_status["state"] == "paused"
        assert (await call("GET", "/ui/api/sync")).json()["state"] == "paused"


@pytest.mark.asyncio
async def test_what_the_command_line_changes_in_syncs_own_files_shows_within_a_scan(tmp_path, account):
    syncer = OrderSyncer(tmp_path, account)
    settings_file = syncer.state_dir / "user-sync.json"
    settings_file.write_text("{}\n")
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        await settled(service, syncer, 1)
        await scan_now(service)
        reads = syncer.statuses
        await scan_now(service)
        assert syncer.statuses == reads  # nothing changed: the scan confirms what the loop keeps
        # python -m src.user_sync configure --label desk --fetch-minutes 10: user-sync.json changes
        syncer.config.label, syncer.config.fetch_minutes = "desk", 10
        settings_file.write_text('{"label": "desk", "fetch_minutes": 10}\n')
        await scan_now(service)
        polled = (await call("GET", "/ui/api/sync")).json()
        assert (polled["label"], polled["fetch_minutes"]) == ("desk", 10)
        # github regenerate-key: the key pair changes
        reads = syncer.statuses
        (syncer.state_dir / f"{keys.KEY_NAME}.pub").write_text(OTHER_KEY + "\n")
        await scan_now(service)
        assert syncer.statuses == reads + 1
        # disconnect: the settings go. Every answer says at once that sync is not set up; the status
        # follows with the next scan.
        syncer.set_up = False
        settings_file.unlink()
        early = (await call("GET", "/ui/api/sync")).json()
        assert (early["set_up"], early["started"], early["repository"]) == (False, None, None)
        await scan_now(service)
        assert (await call("GET", "/ui/api/sync")).json()["state"] == "off"


@pytest.mark.asyncio
async def test_a_scan_confirms_only_the_status_read_at_the_fingerprint_it_finds(tmp_path, account):
    syncer = OrderSyncer(tmp_path, account)
    async with ui(tmp_path, syncer, scan_every=30) as (call, service):
        loop = service.user_sync
        await settled(service, syncer, 1)
        await scan_now(service)
        syncer.busy = True  # python -m src.user_sync run holds the sync lock and changed nothing yet
        assert (await call("GET", "/ui/api/sync?fresh=1")).json()["state"] == "syncing"
        kept_at = loop.last_status_at
        for _ in range(2):  # the files did not change, but no scan confirms "syncing"
            await scan_now(service)
        assert loop.last_status_at == kept_at
        syncer.busy = False  # the other runner ended without a change
        loop.last_status_at -= 31  # a scan interval later
        assert (await call("GET", "/ui/api/sync")).json()["state"] == "synced"


def test_an_operation_that_brings_no_status_outdates_the_kept_one():
    """Resolve, scopes: polls read the status again, and a read that began before is not kept."""
    loop = UserSync(service=None)
    assert loop._keep_status({"state": "synced"}, loop._number())
    begun = loop._number()  # a read that starts before the operation ends
    loop._note_job("resolve", {"code": 200, "result": {"status": "resolved"}, "seen": None, "settings": None,
                               "fingerprint": None, "status": None, "number": loop._number()})
    assert loop.last_status_at is None
    assert not loop._keep_status({"state": "pending"}, begun)
    assert loop.last_status == {"state": "synced"}
    assert loop._keep_status({"state": "synced", "conflicts": 0}, loop._number())  # a read after it


@pytest.mark.asyncio
async def test_a_draining_service_says_so_and_a_large_body_is_refused_unread(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, service):
        big = await call.http.post("/ui/api/sync/check", content=b"{" + b" " * (70 * 1024) + b"}", headers=UI)
        assert big.status_code == 413 and big.json()["reason"] == "too_large"
        exact = await call.http.post("/ui/api/sync/check", content=b"{" + b" " * (64 * 1024 - 2) + b"}", headers=UI)
        assert exact.status_code == 200
        service.state = "draining"
        try:
            draining = await call("GET", "/ui/api/sync")
        finally:
            service.state = "ready"
        assert draining.status_code == 503 and draining.json() == DRAINING


@pytest.mark.asyncio
async def test_an_identity_git_cannot_hold_is_refused_before_anything_is_stored(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, _):
        for body in ({"email": "me\x01@example.com"}, {"name": "Me\x02"}, {"label": "Desk"}, {"name": " "}):
            refused = await call("PUT", "/ui/api/sync/settings", body)
            assert refused.status_code == 400, body
            assert (refused.json()["status"], refused.json()["reason"]) == ("error", "identity"), body
        setup = await call("POST", "/ui/api/sync/setup", {"github": REPOSITORY, "name": "Me", "email": "me\x01@x.com"})
        assert setup.status_code == 400 and setup.json()["reason"] == "identity"
        assert syncer.calls == []


# --- sign-in against Forget account ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sign_in_that_ends_after_forget_account_keeps_nothing(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    fake.reply("POST", "/login/device/code", 200, {"device_code": DEVICE_CODE, "user_code": "WDJB-MJHT",
                                                   "verification_uri": "https://github.com/login/device",
                                                   "expires_in": 900, "interval": 5})
    async with ui(tmp_path, syncer) as (call, service):
        now = [1000.0]
        service.flows_ui.sync.clock = lambda: now[0]
        attempt = (await call("POST", "/ui/api/sync/github/device", {})).json()["attempt"]
        waiting, release = threading.Event(), threading.Event()
        make_flow = account.device_flow

        class Slow:  # GitHub grants the sign-in while another tab forgets the account
            def poll(self, device):
                waiting.set()
                release.wait(10)
                return make_flow().poll(device)
        account.device_flow = Slow
        fake.reply("POST", "/login/oauth/access_token", 200, GRANTED)
        now[0] += 5
        polling = asyncio.create_task(call("GET", f"/ui/api/sync/github/device?attempt={attempt}"))
        await asyncio.get_running_loop().run_in_executor(None, waiting.wait, 5)
        assert (await call("POST", "/ui/api/sync/github/forget", {})).status_code == 200
        release.set()
        polled = await polling
        assert polled.status_code == 409 and polled.json()["reason"] == "cancelled"
        assert account._store.token is None and account.status()["connected"] is False
        assert not [request for request in fake.requests if request.path == "/api/v3/user"]  # never even checked
        no_secrets(call.texts)


@pytest.mark.asyncio
async def test_a_sign_in_that_starts_while_forget_account_runs_keeps_nothing(fake, tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    fake.reply("POST", "/login/device/code", 200, {"device_code": DEVICE_CODE, "user_code": "WDJB-MJHT",
                                                   "verification_uri": "https://github.com/login/device",
                                                   "expires_in": 900, "interval": 5})
    async with ui(tmp_path, syncer) as (call, service):
        now = [1000.0]
        service.flows_ui.sync.clock = lambda: now[0]
        waiting, release = threading.Event(), threading.Event()
        start_sign_in = account.start_sign_in

        def slow_start():  # GitHub hands out the code while another tab forgets the account
            waiting.set()
            release.wait(10)
            return start_sign_in()
        account.start_sign_in = slow_start
        starting = asyncio.create_task(call("POST", "/ui/api/sync/github/device", {}))
        await wait_event(waiting)
        assert (await call("POST", "/ui/api/sync/github/forget", {})).status_code == 200
        release.set()
        attempt = (await starting).json()["attempt"]
        fake.reply("POST", "/login/oauth/access_token", 200, GRANTED)
        fake.reply("GET", "/api/v3/user", 200, {"login": "octocat"})
        now[0] += 5
        polled = await call("GET", f"/ui/api/sync/github/device?attempt={attempt}")
        assert polled.status_code == 409 and polled.json()["reason"] == "cancelled"
        assert account._store.token is None and account.status()["connected"] is False
        assert not [request for request in fake.requests if request.path == "/api/v3/user"]
        no_secrets(call.texts)


# --- conflicts and the status's extras ------------------------------------------------------


@pytest.mark.asyncio
async def test_conflict_texts_come_only_from_files_sync_handles(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    library = syncer.library
    (library / ".git").mkdir(parents=True)
    (library / ".git" / "config").write_text("[core]\n\tsecret = not for the page\n")
    version = ".history/common/doc/20261005T120000000000Z-aaaaaaaaaaaa.md"
    (library / version).parent.mkdir(parents=True)
    (library / version).write_bytes(b"\xff\xfe not UTF-8")
    conflicts = library / ".agents-sync" / "conflicts"
    conflicts.mkdir(parents=True)
    (conflicts / "20261005T120000000000Z-aaaaaaaaaa.json").write_text(json.dumps(
        {"path": ".git/config", "kind": "both_changed", "kept": "remote", "local_version": version}))
    for number in range(1, 55):  # 55 records in all
        (conflicts / f"20261005T{number:012d}Z-{number:010x}.json").write_text(json.dumps(
            {"path": f"common/f{number}.md", "kind": "both_changed", "kept": "remote", "local_content": "x"}))
    async with ui(tmp_path, syncer) as (call, _):
        detail = (await call("GET", "/ui/api/sync/conflict?id=20261005T120000000000Z-aaaaaaaaaa")).json()
        assert (detail["current"], detail["current_binary"]) == (None, False)  # .git is not the library's
        assert (detail["mine"], detail["binary"]) == (None, True)  # kept, but not text
        status = (await call("GET", "/ui/api/sync?fresh=1")).json()
        assert len(status["conflict_list"]) == 50 and status["conflict_total"] == 55
        assert all("not for the page" not in text for text in call.texts)


@pytest.mark.asyncio
async def test_the_status_says_when_the_hosts_key_waits_for_confirmation(tmp_path, account):
    syncer = UISyncer(tmp_path, account, started=False)
    async with ui(tmp_path, syncer) as (call, _):
        assert (await call("GET", "/ui/api/sync?fresh=1")).json()["host_key_unconfirmed"] is True
        syncer.known_hosts.write_text("github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBmFjZWJvb2t\n")
        assert (await call("GET", "/ui/api/sync?fresh=1")).json()["host_key_unconfirmed"] is False


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_put_in_a_files_place_after_the_checks_is_not_waited_for(tmp_path, monkeypatch):
    library = tmp_path / "library"
    (library / "common").mkdir(parents=True)
    (library / "common" / "doc.md").write_text("# Doc\n")
    os.mkfifo(library / "common" / "pipe.md")
    checked = os.lstat(library / "common" / "doc.md")
    real_lstat = os.lstat
    monkeypatch.setattr(sync_ui.os, "lstat", lambda path: checked if str(path).endswith("pipe.md") else real_lstat(path))
    answer = []
    reader = threading.Thread(target=lambda: answer.append(sync_ui._read_library(library, "common/pipe.md")),
                              daemon=True)
    reader.start()
    reader.join(5)
    assert answer == [(None, False)]  # opened without waiting for a writer, then refused as no regular file
