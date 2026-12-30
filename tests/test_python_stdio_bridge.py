"""Real subprocess coverage for the Python bridge, with only a local fake daemon."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from unittest import mock
import importlib.util
import ntpath
import nturl2path
from types import SimpleNamespace


BRIDGE = Path(__file__).resolve().parents[1] / "bridge" / "stdio.py"
TOKEN = "bridge-test-secret"
# A paced test runs a bridge whose default renewal wait is this and not 30 seconds.
PACE = 1.0
PACED = {"LEASE_INTERVAL": PACE}
# A scaled test runs a bridge, and a daemon, whose seconds are a hundredth of the real ones.
SCALE = 100
SCALED = {"LEASE_INTERVAL": 30 / SCALE, "LEASE_UNANSWERED_FOR": 3600 / SCALE}


def bridge_with(directory, constants):
    """A copy of the bridge in ``directory`` whose named constants have these values, everything else as it is."""
    source = BRIDGE.read_text(encoding="utf-8")
    for name, value in constants.items():
        source, found = re.subn(rf"^{name} = [\d.]+", f"{name} = {value}", source, flags=re.MULTILINE)
        if found != 1:
            raise AssertionError(f"{name} stands {found} times in {BRIDGE.name}")
    copy = Path(directory) / BRIDGE.name
    copy.write_text(source, encoding="utf-8")
    return copy


def call(identity, workspace=None, signature=None, name="describe_repo"):
    args = {}
    if workspace is not None:
        args["workspace"] = workspace
    if signature is not None:
        args["workspace_signature"] = signature
    return {"jsonrpc": "2.0", "id": identity, "method": "tools/call", "params": {"name": name, "arguments": args}}


def signature(workspace):
    return hmac.new(TOKEN.encode(), ("workspace:" + workspace).encode(), hashlib.sha256).hexdigest()


class Daemon:
    def __init__(self, registration=None, response=None, renewal=None):
        self.registrations, self.calls, self.authorization = [], [], []
        # `renewals` holds the lease keys posted to /cooperation/lease and `times` when each arrived;
        # `order` tells them from tool calls.
        self.renewals, self.times, self.order = [], [], []
        self.registration = registration or self.bind
        self.response = response
        self.renewal = renewal or (lambda _count: (200, {"renewed": 1, "renew_after": 0.05}))
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                authorization = self.headers.get("Authorization")
                daemon.authorization.append(authorization)
                if authorization != "Bearer " + TOKEN:
                    self.send_error(401)
                    return
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/workspaces":
                    daemon.registrations.append(message)
                    status, payload = daemon.registration(message, len(daemon.registrations))
                elif self.path == "/cooperation/lease":
                    daemon.times.append(time.monotonic())
                    daemon.renewals.append(message.get("lease"))
                    daemon.order.append("renewal")
                    answer = daemon.renewal(len(daemon.renewals))
                    if answer is None:
                        self.close_connection = True
                        return
                    status, payload = answer
                else:
                    event = {"message": message, "workspace": self.headers.get("X-Agents-Workspace"),
                        "claimed": self.headers.get("X-Agents-Claimed-Workspace"), "refused": self.headers.get("X-Agents-Workspace-Refused"),
                        "protocol": self.headers.get("MCP-Protocol-Version"), "lease": self.headers.get("X-Agents-Lease")}
                    daemon.calls.append(event)
                    daemon.order.append((message.get("params") or {}).get("name") or message["method"])
                    if daemon.response:
                        custom = daemon.response(event)
                        if custom is None:
                            self.close_connection = True
                            return
                        status, payload = custom
                    elif "id" not in message:
                        status, payload = 202, None
                    else:
                        result = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "Agents-Core"}, "capabilities": {"tools": {}, "resources": {}}} if message["method"] == "initialize" else {}
                        status, payload = 200, {"jsonrpc": "2.0", "id": message["id"], "result": result}
                raw = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"

    @staticmethod
    def bind(message, _count):
        path = message["path"]
        if "roots" in message:
            roots = [os.path.normcase(os.path.realpath(url2pathname(urlsplit(uri).path))) for uri in message["roots"]]
            selected = os.path.normcase(os.path.realpath(path))
            if not any(selected == root or selected.startswith(root.rstrip(os.sep) + os.sep) for root in roots):
                return 400, {"error": "workspace_invalid", "message": "outside the roots"}
        return 200, {"workspace_id": "id-" + hashlib.sha256(path.encode()).hexdigest()[:12]}

    def event(self, identity):
        return next(event for event in self.calls if event["message"].get("id") == identity)

    def renewed(self, count, timeout=8.0):
        """Wait until `count` renewals have arrived; whether they did."""
        deadline = time.monotonic() + timeout
        while len(self.renewals) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return len(self.renewals) >= count

    def paced(self, paced=2, since=0, gap=0.9 * PACE, timeout=8.0):
        """Wait until `paced` renewals have come at the default pace; how many came before it began.

        The pace begins at the first renewal after the first `since` that came `gap` seconds or
        more after the one before, and every later renewal has to keep it: one that comes sooner
        fails, and so does a loop that stops before `paced` renewals have kept it. A test that
        holds a renewal back passes `since`, so that the time it held one is not read as the pace.
        """
        deadline = time.monotonic() + timeout
        while True:
            times = list(self.times)
            gaps = [after - before for before, after in zip(times, times[1:])]
            first = next((index for index, value in enumerate(gaps) if index >= since and value >= gap), None)
            if first is not None and any(value < gap for value in gaps[first:]):
                raise AssertionError(f"a renewal came before the default pace: {gaps} {self.order}")
            if first is not None and len(gaps) - first >= paced:
                return first + 1
            if time.monotonic() >= deadline:
                raise AssertionError(f"renewals did not go on at the default pace: {gaps} {self.order}")
            time.sleep(0.01)

    def settled(self, quiet=0.5, timeout=8.0):
        """Wait until the renewals stop; how many there were. Fails if they do not stop."""
        deadline, seen = time.monotonic() + timeout, -1
        while seen != len(self.renewals) and time.monotonic() < deadline:
            seen = len(self.renewals)
            time.sleep(quiet)
        if seen != len(self.renewals):
            raise AssertionError(f"renewals did not stop: {self.order}")
        return seen

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


class Client:
    def __init__(self, directory, daemon, settings=None, env=None, cwd=None, roots=None, capabilities=None, answer_roots=True,
                 constants=None):
        self.roots = roots if roots is not None else []
        self.roots_asked = 0
        self.messages = queue.Queue()
        self.saved, self.stderr = {}, []
        config = Path(directory) / "config.json"
        config.write_text(json.dumps({"url": daemon.url, "headers": {"Authorization": "Bearer " + TOKEN}, **(settings or {})}))
        config.chmod(0o600)
        environment = dict(os.environ)
        for key in ("AGENTS_CLIENT_REPO_ROOT", "CLAUDE_PROJECT_DIR", "PYTHONPATH"):
            environment.pop(key, None)
        environment.update({key: value for key, value in (env or {}).items() if value is not None})
        # No PATH or PYTHONPATH lookup is needed by the installed fallback.
        environment["PATH"] = ""
        command = [sys.executable, str(bridge_with(directory, constants) if constants else BRIDGE), str(config)]
        self.process = subprocess.Popen(command, cwd=cwd or directory,
            env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1)

        def read_output():
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                    if message.get("method") == "roots/list":
                        self.roots_asked += 1
                        if answer_roots:
                            self.send({"jsonrpc": "2.0", "id": message["id"], "result": {"roots": [{"uri": root} for root in self.roots]}})
                    else:
                        self.messages.put(message)
                except Exception as error:
                    self.messages.put(error)

        self.reader = threading.Thread(target=read_output, daemon=True)
        self.errors = threading.Thread(target=lambda: self.stderr.extend(self.process.stderr), daemon=True)
        self.reader.start()
        self.errors.start()
        self.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": capabilities if capabilities is not None else {"roots": {}}}})
        self.wait("init")

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def wait(self, identity):
        while identity not in self.saved:
            message = self.messages.get(timeout=8)
            if isinstance(message, Exception):
                raise message
            self.saved[message["id"]] = message
        return self.saved.pop(identity)

    def request(self, message):
        self.send(message)
        return self.wait(message["id"])

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(2)
                raise
        self.reader.join(2)
        self.errors.join(2)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if not stream.closed:
                stream.close()
        if self.process.returncode:
            raise AssertionError("bridge failed: " + "".join(self.stderr))


class PythonStdioBridgeTests(unittest.TestCase):
    @contextmanager
    def session(self, registration=None, response=None, renewal=None, **options):
        daemon = Daemon(registration, response, renewal)
        try:
            with tempfile.TemporaryDirectory(prefix="python-bridge-") as directory:
                client = Client(directory, daemon, **options)
                try:
                    yield daemon, client
                finally:
                    client.close()
        finally:
            daemon.close()

    def test_absolute_script_binds_empty_launch_directory_without_import_path(self):
        with tempfile.TemporaryDirectory(prefix="empty-project-") as cwd:
            self.assertEqual(list(Path(cwd).iterdir()), [])
            with self.session(settings={"workspace": "auto"}, cwd=cwd, capabilities={}) as (daemon, client):
                response = client.request(call(1))
                self.assertNotIn("error", response)
                self.assertEqual(len(daemon.registrations), 1)
                self.assertEqual(Path(daemon.registrations[0]["path"]).resolve(), Path(cwd).resolve())
                self.assertIsNotNone(daemon.event(1)["workspace"])
                self.assertEqual(client.roots_asked, 0)
                self.assertEqual(daemon.event("init")["message"]["params"]["capabilities"], {})

    def test_cooperation_call_starts_renewals_under_this_process_key(self):
        """#900: the bridge vouches for its client between the model's own calls."""
        # The daemon names the interval; an answer it cannot mean keeps the last one.
        answers = [0.05, 10000, "soon", None, -1]
        renewal = lambda count: (200, {"renewed": 1, "renew_after": answers[min(count, len(answers)) - 1]})
        with self.session(renewal=renewal) as (daemon, client):
            client.request(call(1))
            client.request(call(2, name="cooperation_register"))
            self.assertTrue(daemon.renewed(6), daemon.renewals)
            lease = daemon.event(2)["lease"]
            self.assertRegex(lease, r"\A[A-Za-z0-9_-]{43}\Z")
            # One key for the whole process, on every renewal, and on no call but those that bind it.
            self.assertEqual(set(daemon.renewals), {lease})
            self.assertEqual([daemon.event(identity)["lease"] for identity in ("init", 1)], [None, None])
            # Nothing is renewed for a session that has made no cooperation call.
            self.assertEqual(daemon.order[:daemon.order.index("renewal")], ["initialize", "describe_repo", "cooperation_register"])
            with self.session() as (other_daemon, other):
                other.request(call(1, name="cooperation_apply"))
                self.assertTrue(other_daemon.renewed(1))
                self.assertNotEqual(other_daemon.renewals[0], lease)
        self.assertNotIn(lease, "".join(client.stderr))

    def test_a_refused_renewal_stops_until_the_next_cooperation_call(self):
        with self.session(renewal=lambda _count: (409, {"error": "unauthorized_actor"})) as (daemon, client):
            client.request(call(1, name="cooperation_register"))
            self.assertTrue(daemon.renewed(1))
            # The loop has ended: another round trip and a wait of several intervals bring none.
            client.request(call(2))
            self.assertFalse(daemon.renewed(2, timeout=0.5), daemon.order)
            client.request(call(3, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(2))
            self.assertFalse(daemon.renewed(3, timeout=0.5), daemon.order)

    def test_renewals_reach_the_daemon_inside_its_window_after_an_outage(self):
        # Scaled 1:100. The start that ends an outage gives every participant 120 seconds to
        # reconnect (#901). A model inside one tool call makes no call in them, so the bridge must
        # still be asking, however long ago its participants' time by the last answer ran out.
        for outage in (135, 600):
            away = threading.Event()

            def renewal(count):
                if away.is_set():  # a daemon that drains or starts, or no answer at all
                    return (503, {"error": "draining"}) if count % 2 else None
                return 200, {"renewed": 1, "renew_after": 30 / SCALE, "renew_for": 120 / SCALE, "live_for": 120 / SCALE}

            with self.subTest(outage=outage), self.session(renewal=renewal, constants=SCALED) as (daemon, client):
                client.request(call(1, name="cooperation_apply"))
                self.assertTrue(daemon.renewed(2))
                away.set()
                before = len(daemon.renewals)
                time.sleep(outage / SCALE)
                asked = len(daemon.renewals)
                away.clear()
                self.assertTrue(daemon.renewed(asked + 1, timeout=120 / SCALE), daemon.order)
                self.assertTrue(daemon.renewed(asked + 3), daemon.order)
                # The outage cost one request for every 30 seconds of it.
                self.assertLessEqual(asked - before, outage // 30 + 1, daemon.order)
                self.assertGreater(asked - before, 0)

    def test_a_refusal_after_an_outage_ends_the_renewals_at_once(self):
        # Scaled 1:100. Nobody is live any more when the daemon is back after 150 seconds.
        def renewal(count):
            if count == 1:
                return 200, {"renewed": 1, "renew_after": 30 / SCALE, "renew_for": 120 / SCALE, "live_for": 120 / SCALE}
            return (503, {"error": "starting"}) if count < 7 else (409, {"error": "unauthorized_actor"})

        with self.session(renewal=renewal, constants=SCALED) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(7), daemon.order)
            self.assertFalse(daemon.renewed(8, timeout=1.0), daemon.order)

    def test_unanswered_renewals_end_at_the_bound_counted_from_the_last_answer(self):
        # A daemon that is gone for good is asked until no renewal could help any more, here 1.5
        # seconds, and then no longer. Every answer starts that time anew.
        renewal = lambda count: ((200, {"renewed": 1, "renew_after": 0.1, "renew_for": 0.4, "live_for": 0.4})
                                 if count <= 8 else (503, {"error": "draining"}))
        with self.session(renewal=renewal, constants={"LEASE_INTERVAL": 0.1, "LEASE_UNANSWERED_FOR": 1.5}) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            ended = daemon.settled()
            asked_for = daemon.times[-1] - daemon.times[7]
            self.assertGreater(asked_for, 1.0, daemon.order)
            self.assertLess(asked_for, 2.5, daemon.order)
            # The model's next cooperation call starts over.
            client.request(call(2, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(ended + 1))

    def test_a_cooperation_call_gives_unanswered_renewals_the_whole_bound_again(self):
        # The call may have bound a participant that renewals can carry for as long.
        with self.session(renewal=lambda _count: (503, {"error": "draining"}),
                          constants={"LEASE_INTERVAL": 0.1, "LEASE_UNANSWERED_FOR": 1.5}) as (daemon, client):
            client.request(call(1, name="cooperation_register"))
            time.sleep(1.0)
            client.request(call(2, name="cooperation_apply"))
            called = time.monotonic()
            daemon.settled()
            asked_for = daemon.times[-1] - called
            self.assertGreater(asked_for, 1.0, daemon.order)
            self.assertLess(asked_for, 2.5, daemon.order)

    def test_a_cooperation_call_right_after_the_last_unanswered_renewal_starts_over(self):
        # The second renewal is the last one, past a bound of half a second. A loop that still waited
        # out an interval after it would swallow the call.
        renewal = lambda count: ((200, {"renewed": 1, "renew_after": 1.0, "renew_for": 0.5, "live_for": 0.5})
                                 if count == 1 else (503, {"error": "draining"}))
        with self.session(renewal=renewal, constants={"LEASE_UNANSWERED_FOR": 0.5}) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(2))
            client.request(call(2, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(3), daemon.order)

    def test_a_cooperation_call_does_not_hurry_unanswered_renewals(self):
        # The second renewal goes unanswered only after the time the first answer named for its short
        # interval is over, and after a second call: the loop goes on at the default interval. A
        # running loop only counts the next call too, so that one starts no renewal at once either.
        crossed = threading.Event()

        def renewal(count):
            if count == 2:
                crossed.wait(8)
            return ((200, {"renewed": 1, "renew_after": 0.05, "renew_for": 0.3, "live_for": 0.3})
                    if count == 1 else (503, {"error": "draining"}))

        with self.session(renewal=renewal, constants=PACED) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(2))
            time.sleep(0.4)
            client.request(call(2, name="cooperation_apply"))
            crossed.set()
            self.assertEqual(daemon.paced(since=1), 2, daemon.order)
            client.request(call(3, name="cooperation_apply"))
            self.assertEqual(daemon.paced(len(daemon.renewals), since=1), 2, daemon.order)

    def test_a_short_interval_without_a_time_to_hold_ends_with_its_answer(self):
        # An answer that names a short interval and no usable time for it must not set the pace of
        # the hour in which nobody answers: the first unanswered renewal is followed at the default one.
        for held in ({}, {"renew_for": 10000}):
            renewal = lambda count: ((200, {"renewed": 0, "renew_after": 0.05, "live_for": 3, **held})
                                     if count == 1 else (503, {"error": "draining"}))
            with self.subTest(held=held), self.session(renewal=renewal, constants=PACED) as (daemon, client):
                client.request(call(1, name="cooperation_apply"))
                self.assertEqual(daemon.paced(1), 2, daemon.order)

    def test_a_short_interval_lasts_only_for_the_renew_for_its_answer_names(self):
        # Beside a longer-lived participant, an answer names a short wait for a held-out one near
        # its end and a long live_for. Unanswered renewals keep that wait for its renew_for, and go
        # at the default pace once it is over, although live_for is not.
        renewal = lambda count: ((200, {"renewed": 1, "renew_after": 0.05, "renew_for": 0.4, "live_for": 3})
                                 if count == 1 else (503, {"error": "draining"}))
        with self.session(renewal=renewal, constants=PACED) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(2))
            quick = daemon.paced(1)
            self.assertGreaterEqual(quick, 3, daemon.order)
            self.assertLess(quick, 20, daemon.order)
            client.request(call(2, name="cooperation_apply"))
            self.assertEqual(daemon.paced(len(daemon.renewals) - quick + 2), quick, daemon.order)

    def test_a_slow_answer_does_not_put_off_the_next_renewal(self):
        # The daemon decides renew_after on the answer's way: counted from when the answer arrives,
        # a slow one would push the next renewal past the deadline a short wait was named for.
        def renewal(count):
            if count == 1:
                time.sleep(1.5)
            return 200, {"renewed": 1, "renew_after": 2.0, "renew_for": 60, "live_for": 60}

        with self.session(renewal=renewal) as (daemon, client):
            client.request(call(1, name="cooperation_apply"))
            self.assertTrue(daemon.renewed(2), daemon.order)
            gap = daemon.times[1] - daemon.times[0]
            self.assertGreater(gap, 1.8)
            self.assertLess(gap, 3.0)

    def test_renewals_go_on_while_forwarded_calls_hold_every_worker(self):
        # Forwarded calls share the loop's default executor; a renewal queued behind them would
        # wait while the lease runs out, so renewals have a thread of their own.
        release = threading.Event()

        def response(event):
            message = event["message"]
            if message.get("method") == "tools/call" and message["params"]["name"] == "describe_repo":
                release.wait(10)
            if "id" not in message:
                return 202, None
            result = ({"protocolVersion": "2025-11-25", "serverInfo": {"name": "Agents-Core"},
                       "capabilities": {"tools": {}, "resources": {}}} if message["method"] == "initialize" else {})
            return 200, {"jsonrpc": "2.0", "id": message["id"], "result": result}

        with self.session(response=response) as (daemon, client):
            try:
                client.request(call(1, name="cooperation_apply"))
                self.assertTrue(daemon.renewed(2))
                # As many as the bridge takes at once, more than any default executor has workers.
                for identity in range(10, 42):
                    client.send(call(identity))
                held, deadline = -1, time.monotonic() + 8
                while held != len(daemon.calls) and time.monotonic() < deadline:
                    held = len(daemon.calls)
                    time.sleep(0.3)
                self.assertGreater(held, 2, daemon.order)
                self.assertTrue(daemon.renewed(len(daemon.renewals) + 5, timeout=2), daemon.order)
            finally:
                release.set()
            for identity in range(10, 42):
                client.wait(identity)

    def test_a_refusal_that_crosses_a_cooperation_call_asks_again_at_once(self):
        # The daemon decided the refusal before the second call bound a participant, and
        # answers it only after that call: the bridge must not take it as the last word.
        crossed = threading.Event()

        def renewal(count):
            if count == 1:
                crossed.wait(8)
            return 409, {"error": "unauthorized_actor"}

        with self.session(renewal=renewal) as (daemon, client):
            client.request(call(1, name="cooperation_register"))
            self.assertTrue(daemon.renewed(1))
            client.request(call(2, name="cooperation_apply"))
            crossed.set()
            self.assertTrue(daemon.renewed(2), daemon.order)
            # That second refusal crossed nothing, so it ends the renewals.
            self.assertFalse(daemon.renewed(3, timeout=0.5), daemon.order)

    def test_a_client_that_leaves_ends_a_renewal_that_is_on_its_way(self):
        """The daemon does not answer: the process waited out LEASE_TIMEOUT, ten seconds, before it ended."""
        release = threading.Event()

        def renewal(_count):
            release.wait(30)

        with self.session(renewal=renewal) as (daemon, client):
            try:
                client.request(call(1, name="cooperation_register"))
                self.assertTrue(daemon.renewed(1))
                began = time.monotonic()
                client.process.stdin.close()
                self.assertEqual(client.process.wait(30), 0)
                self.assertLess(time.monotonic() - began, 5)
            finally:
                release.set()

    def test_a_client_that_leaves_ends_the_renewals_before_its_open_calls(self):
        """The renewals went on for a client that was gone, as long as one of its calls was open: two minutes at most."""
        release, waiting = threading.Event(), threading.Event()

        def respond(event):
            identity = event["message"].get("id")
            if identity == 2:
                waiting.set()
                release.wait(30)
            return 200, {"jsonrpc": "2.0", "id": identity, "result": {}}

        with self.session(response=respond) as (daemon, client):
            try:
                client.request(call(1, name="cooperation_register"))
                client.send(call(2, name="cooperation_apply"))
                self.assertTrue(waiting.wait(8) and daemon.renewed(3))
                client.process.stdin.close()
                renewed = daemon.settled()
                self.assertIsNone(client.process.poll())
                release.set()
                self.assertNotIn("error", client.wait(2))  # the open call is still answered
                self.assertEqual(client.process.wait(8), 0)
                self.assertEqual(len(daemon.renewals), renewed)  # and starts no renewals again
            finally:
                release.set()

    def test_a_client_that_stops_reading_first_does_not_hold_the_process(self):
        release = threading.Event()

        def renewal(_count):
            release.wait(30)

        daemon = Daemon(renewal=renewal)
        try:
            with tempfile.TemporaryDirectory(prefix="python-bridge-") as directory:
                config = Path(directory) / "config.json"
                config.write_text(json.dumps({"url": daemon.url, "headers": {"Authorization": "Bearer " + TOKEN}}))
                config.chmod(0o600)
                process = subprocess.Popen([sys.executable, str(BRIDGE), str(config)], cwd=directory,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    process.stdin.write(json.dumps(call(1, name="cooperation_register")).encode() + b"\n")
                    process.stdin.flush()
                    process.stdout.readline()
                    self.assertTrue(daemon.renewed(1))
                    process.stdout.close()
                    began = time.monotonic()
                    process.stdin.write(b"not a message\n")  # its refusal cannot be delivered
                    process.stdin.flush()
                    process.wait(30)
                    self.assertLess(time.monotonic() - began, 5)
                finally:
                    process.kill()
                    process.wait(8)
                    try:
                        process.stdin.close()
                    except OSError:
                        pass  # what is left in its buffer has no reader
        finally:
            release.set()
            daemon.close()

    def test_environment_override_decides_alone_and_strips_hook_signature(self):
        with self.session(settings={"workspace": "auto"}, env={"AGENTS_CLIENT_REPO_ROOT": "relative-folder", "CLAUDE_PROJECT_DIR": "/ignored"}, roots=["file:///other"]) as (daemon, client):
            client.request(call(1, "/signed", signature("/signed")))
            registration = daemon.registrations[0]
            self.assertEqual(Path(registration["path"]).name, "relative-folder")
            self.assertTrue(Path(registration["path"]).is_absolute())
            self.assertEqual(registration["origin"], "AGENTS_CLIENT_REPO_ROOT")
            self.assertEqual(len(daemon.registrations), 1)
            self.assertEqual(client.roots_asked, 0)
            self.assertNotIn("workspace_signature", daemon.event(1)["message"]["params"]["arguments"])

    def test_claude_project_directory_names_auto_session(self):
        with self.session(settings={"workspace": "auto"}, env={"CLAUDE_PROJECT_DIR": "/claude/session"}, capabilities={}) as (daemon, client):
            client.request(call(1))
            self.assertEqual(daemon.registrations, [{"path": "/claude/session", "origin": "CLAUDE_PROJECT_DIR"}])
            self.assertIsNotNone(daemon.event(1)["workspace"])

    def test_forwarded_standalone_signature_uses_native_key_scoped_to_installation(self):
        with tempfile.TemporaryDirectory(prefix="native-auth-") as directory:
            config = Path(directory) / "native.json"
            workspace = str(Path(directory).resolve())
            proof = hmac.new(b"native-test-secret", ("workspace:" + workspace).encode(), hashlib.sha256).hexdigest()
            for installation, accepted in ((str(BRIDGE.parent.parent), True), (directory, False)):
                config.write_text(json.dumps({"transport": "stdio", "installation": installation,
                    "headers": {"Authorization": "Bearer native-test-secret"}}))
                config.chmod(0o600)
                with self.session(settings={"workspace": "auto"}, capabilities={},
                        env={"AGENTS_WORKSPACE_AUTH_CONFIG": str(config)}) as (daemon, client):
                    client.request(call(1, workspace, proof))
                    hook = [item for item in daemon.registrations if item.get("origin") == "hook"]
                    self.assertEqual(bool(hook), accepted)
                    self.assertTrue(all(value == "Bearer " + TOKEN for value in daemon.authorization))
                    self.assertNotIn("workspace_signature", daemon.event(1)["message"]["params"]["arguments"])
                    self.assertEqual("workspace" not in daemon.event(1)["message"]["params"]["arguments"], accepted)

    def test_shared_bridge_uses_current_sole_root_without_global_pinning(self):
        with tempfile.TemporaryDirectory(prefix="native-roots-") as directory:
            first_path, second_path = Path(directory) / "first folder", Path(directory) / "second"
            first_path.mkdir(); second_path.mkdir()
            self._check_sole_root_switch(first_path.resolve(), second_path.resolve())

    def _check_sole_root_switch(self, first_path, second_path):
        with self.session(roots=[first_path.as_uri()]) as (daemon, client):
            self.assertEqual(daemon.registrations, [])
            client.request(call(1))
            self.assertEqual(daemon.registrations[-1], {"path": str(first_path), "roots": [first_path.as_uri()]})
            first = daemon.event(1)["workspace"]
            client.roots = [second_path.as_uri()]
            client.request(call(2))
            self.assertNotEqual(daemon.event(2)["workspace"], first)
            self.assertEqual([item["path"] for item in daemon.registrations], [str(first_path), str(second_path)])

    def test_multiple_roots_are_ambiguous_and_explicit_paths_are_checked(self):
        with self.session(roots=["file:///projects/a", "file:///projects/b"]) as (daemon, client):
            response = client.request(call(1))
            self.assertNotIn("error", response)
            self.assertEqual(daemon.registrations, [])
            self.assertIsNone(daemon.event(1)["workspace"])
            client.request(call(2, "/projects/b/sub"))
            self.assertIsNotNone(daemon.event(2)["workspace"])
            refusal = client.request(call(3, "/outside"))
            self.assertEqual(refusal["error"]["code"], -32602)
            self.assertFalse(any(event["message"].get("id") == 3 for event in daemon.calls))

    def test_root_changes_invalidate_verified_registration(self):
        with self.session(roots=["file:///projects/a"]) as (daemon, client):
            client.request(call(1, "/projects/a"))
            client.roots = ["file:///projects/b"]
            client.send({"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
            refusal = client.request(call(2, "/projects/a"))
            self.assertEqual(refusal["error"]["code"], -32602)
            self.assertEqual(len(daemon.registrations), 2)

    def test_auto_session_is_safe_fallback_after_root_refusal(self):
        with self.session(settings={"workspace": "auto"}, env={"CLAUDE_PROJECT_DIR": "/session"}, roots=["file:///allowed"]) as (daemon, client):
            client.request(call(1, "/outside"))
            self.assertEqual(daemon.event(1)["workspace"], daemon.event("init")["workspace"])
            self.assertIsNotNone(daemon.event(1)["workspace"])

    def test_signed_hook_works_without_roots_and_does_not_pin_shared_bridge(self):
        with self.session(capabilities={}) as (daemon, client):
            client.request(call(1, "/signed", signature("/signed")))
            self.assertEqual(daemon.registrations, [{"path": "/signed", "origin": "hook"}])
            self.assertNotIn("workspace_signature", daemon.event(1)["message"]["params"]["arguments"])
            client.request(call(2))
            self.assertIsNone(daemon.event(2)["workspace"])

    def test_signed_hook_cannot_seed_unsigned_roots_cache(self):
        with self.session(roots=["file:///allowed"]) as (daemon, client):
            client.request(call(1, "/outside", signature("/outside")))
            refusal = client.request(call(2, "/outside"))
            self.assertEqual(refusal["error"]["code"], -32602)
            self.assertEqual(daemon.registrations[-1], {"path": "/outside", "roots": ["file:///allowed"]})

    def test_bad_signature_is_stripped_and_never_registers(self):
        with self.session(capabilities={}) as (daemon, client):
            client.request(call(1, "/forged", "0" * 64))
            self.assertEqual(daemon.registrations, [])
            self.assertIsNone(daemon.event(1)["workspace"])
            self.assertNotIn("workspace_signature", daemon.event(1)["message"]["params"]["arguments"])

    def test_signed_workspace_replaces_refused_cwd_and_tracks_switches(self):
        def register(message, _):
            if message.get("origin") != "hook":
                return 400, {"error": "workspace_unsafe", "message": "unsafe launch directory"}
            return 200, {"workspace_id": message["path"]}

        with self.session(registration=register, settings={"workspace": "auto"}, cwd="/", capabilities={}) as (daemon, client):
            for identity, workspace in ((1, "/first"), (2, "/second")):
                client.request(call(identity, workspace, signature(workspace)))
                client.request(call(str(identity)))
                self.assertEqual(daemon.event(str(identity))["workspace"], workspace)
            self.assertEqual([item["path"] for item in daemon.registrations], [str(Path("/").resolve()), "/first", "/second"])

    def test_concurrent_signed_switches_keep_newer_request(self):
        second_forwarded = threading.Event()

        def register(message, _):
            if message.get("origin") != "hook":
                return 400, {"error": "workspace_unsafe", "message": "unsafe launch directory"}
            if message["path"] == "/first":
                self.assertTrue(second_forwarded.wait(5))
            return 200, {"workspace_id": message["path"]}

        def respond(event):
            message = event["message"]
            if message.get("id") == 2:
                second_forwarded.set()
            return 200, {"jsonrpc": "2.0", "id": message["id"], "result": {}}

        with self.session(registration=register, response=respond, settings={"workspace": "auto"}, cwd="/", capabilities={}) as (daemon, client):
            client.send(call(1, "/first", signature("/first")))
            client.send(call(2, "/second", signature("/second")))
            client.wait(1)
            client.wait(2)
            client.request(call(3))
            self.assertEqual(daemon.event(3)["workspace"], "/second")

    def test_registration_transient_failure_retries_but_rpc_write_never_replays(self):
        def register(message, count):
            return (503, {}) if count == 1 else Daemon.bind(message, count)

        def respond(event):
            message = event["message"]
            return None if message.get("id") == 1 else (200, {"jsonrpc": "2.0", "id": message["id"], "result": {}})

        with self.session(registration=register, response=respond, settings={"workspace": "auto"}, capabilities={}) as (daemon, client):
            failure = client.request(call(1, name="write_file"))
            self.assertEqual(failure["error"]["code"], -32000)
            self.assertIn("no automatic retry", failure["error"]["message"])
            self.assertEqual(sum(event["message"].get("id") == 1 for event in daemon.calls), 1)
            self.assertEqual(len(daemon.registrations), 2)
            self.assertIsNotNone(daemon.event(1)["workspace"])

    def test_history_refusal_carries_only_safe_claim_metadata(self):
        with self.session(roots=["file:///allowed"], env={"CLAUDE_PROJECT_DIR": "/projects/ünicode dir"}) as (daemon, client):
            client.request(call(1, "/outside", name="log_interaction"))
            event = daemon.event(1)
            self.assertIsNone(event["workspace"])
            self.assertEqual(unquote(event["claimed"]), "/outside")
            self.assertEqual(event["refused"], "workspace_invalid")
            client.roots = []
            client.request(call(2, name="read_history"))
            self.assertEqual(unquote(daemon.event(2)["claimed"]), "/projects/ünicode dir")
            client.request(call(3, "/" + "a" * 5000, name="log_interaction"))
            self.assertIsNone(daemon.event(3)["claimed"])

    def test_pinned_workspace_never_sends_claim(self):
        settings = {"headers": {"Authorization": "Bearer " + TOKEN, "X-Agents-Workspace": "pinned-id"}}
        with self.session(settings=settings, roots=["file:///another-project"]) as (daemon, client):
            client.request(call(1, name="read_history"))
            client.request(call(2, "/outside"))
            client.request(call(3, "/signed", signature("/signed")))
            for identity in (1, 2, 3):
                self.assertEqual(daemon.event(identity)["workspace"], "pinned-id")
                self.assertIsNone(daemon.event(identity)["claimed"])
            self.assertEqual(daemon.registrations, [])
            self.assertEqual(client.roots_asked, 0)
            self.assertNotIn("workspace_signature", daemon.event(3)["message"]["params"]["arguments"])

    def test_auto_session_does_not_hide_ambiguous_client_roots(self):
        with self.session(settings={"workspace": "auto"}, roots=["file:///first", "file:///second"]) as (daemon, client):
            self.assertIsNotNone(daemon.event("init")["workspace"])
            response = client.request(call(1))
            self.assertNotIn("error", response)
            self.assertIsNone(daemon.event(1)["workspace"])

    def test_alias_filters_tools_and_preserves_compatibility_view(self):
        def respond(event):
            message = event["message"]
            result = {"tools": [{"name": "native"}, {"name": "example__run"}, {"name": "other__run"}]} if message["method"] == "tools/list" else {
                "serverInfo": {"name": "Agents-Core", "version": "test"}, "capabilities": {"tools": {}, "resources": {}}, "instructions": "native"}
            return 200, {"jsonrpc": "2.0", "id": message["id"], "result": result}

        with self.session(settings={"alias": "example"}, response=respond, roots=["file:///irrelevant-project"]) as (daemon, client):
            initialize = client.request({"jsonrpc": "2.0", "id": "init-again", "method": "initialize", "params": {"capabilities": {"roots": {}}}})
            self.assertEqual(initialize["result"]["serverInfo"]["name"], "example")
            self.assertEqual(initialize["result"]["capabilities"], {"tools": {}})
            tools = client.request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(tools["result"]["tools"], [{"name": "run"}])
            client.request(call(2, name="run"))
            self.assertEqual(daemon.event(2)["message"]["params"]["name"], "example__run")
            refusal = client.request({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            self.assertEqual(refusal["error"]["code"], -32601)
            self.assertFalse(any(event["message"].get("id") == 3 for event in daemon.calls))
            self.assertEqual(daemon.registrations, [])
            self.assertEqual(client.roots_asked, 0)

    def test_protocol_input_and_uncertain_responses_do_not_pollute_stdout(self):
        def respond(event):
            message = event["message"]
            if "id" not in message:
                return 202, None
            if message["id"] == 2:
                return 200, b"not-json"
            return 200, {"jsonrpc": "2.0", "id": "wrong" if message["id"] == 3 else message["id"], "result": {}}

        with self.session(response=respond, capabilities={}) as (daemon, client):
            client.process.stdin.write("invalid-json\n")
            client.process.stdin.flush()
            self.assertEqual(client.wait(None)["error"]["code"], -32700)
            client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            for identity in (2, 3):
                self.assertEqual(client.request(call(identity))["error"]["code"], -32000)
                self.assertEqual(sum(event["message"].get("id") == identity for event in daemon.calls), 1)
            self.assertNotIn(TOKEN, "".join(client.stderr))

    def test_deeply_nested_input_does_not_disconnect_the_bridge(self):
        with self.session(capabilities={}) as (daemon, client):
            client.process.stdin.write("[" * 2000 + "0" + "]" * 2000 + "\n")
            client.process.stdin.flush()
            self.assertEqual(client.wait(None)["error"]["code"], -32700)
            self.assertNotIn("error", client.request(call(1, name="route_and_load")))

    def test_persona_routing_survives_ambiguous_roots(self):
        with self.session(roots=["file:///one", "file:///two"]) as (daemon, client):
            response = client.request(call(1, name="route_and_load"))
            self.assertNotIn("error", response)
            self.assertIsNone(daemon.event(1)["workspace"])

    def test_sole_unc_root_uses_windows_path_policy(self):
        spec = importlib.util.spec_from_file_location("tested_stdio_bridge", BRIDGE)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with mock.patch.object(bridge, "os", SimpleNamespace(name="nt", path=ntpath)), mock.patch.object(
                bridge, "url2pathname", nturl2path.url2pathname):
            self.assertEqual(bridge.Bridge.sole_root(["file://server/share/project"]), r"\\server\share\project")

    @unittest.skipIf(os.name == "nt", "Windows supports UNC file roots")
    def test_nonlocal_sole_root_fails_without_registration(self):
        with self.session(roots=["file://remote/project"]) as (daemon, client):
            response = client.request(call(1))
            self.assertNotIn("error", response)
            self.assertIsNone(daemon.event(1)["workspace"])
            self.assertEqual(daemon.registrations, [])

    def test_missing_roots_answer_has_bounded_failure(self):
        with self.session(roots=["file:///allowed"], answer_roots=False) as (daemon, client):
            started = time.monotonic()
            refusal = client.request(call(1, "/allowed"))
            self.assertEqual(refusal["error"]["code"], -32602)
            self.assertLess(time.monotonic() - started, 7)
            self.assertEqual(daemon.registrations, [])

    def test_upstream_errors_and_redirects_are_attempted_once(self):
        def respond(event):
            message = event["message"]
            status = {1: 503, 2: 307}.get(message["id"], 200)
            return status, {"jsonrpc": "2.0", "id": message["id"], "result": {}}

        with self.session(response=respond, capabilities={}) as (daemon, client):
            for identity in (1, 2):
                response = client.request(call(identity, name="write_file"))
                self.assertEqual(response["error"]["code"], -32000)
                self.assertEqual(sum(event["message"].get("id") == identity for event in daemon.calls), 1)

    def test_http_deadline_closes_slow_response(self):
        def respond(event):
            time.sleep(0.5)
            return 200, {"jsonrpc": "2.0", "id": event["message"]["id"], "result": {}}

        daemon = Daemon(response=respond)
        try:
            script = ("import runpy,sys; m=runpy.run_path(sys.argv[1]); "
                "c={'url':sys.argv[2],'headers':{'Authorization':sys.argv[3]}}; "
                "b=m['Bridge'](c,m['urlsplit'](c['url']));\n"
                "try: b.http('/mcp',{'jsonrpc':'2.0','id':1,'method':'tools/list'},c['headers'],0.1)\n"
                "except Exception: sys.exit(0)\n"
                "sys.exit(1)\n")
            result = subprocess.run([sys.executable, "-c", script, str(BRIDGE), daemon.url, "Bearer " + TOKEN], capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(daemon.calls), 1)
        finally:
            daemon.close()

    def test_invalid_private_config_and_endpoints_fail_before_http(self):
        daemon = Daemon()
        try:
            with tempfile.TemporaryDirectory(prefix="python-bridge-bad-") as directory:
                config_path = Path(directory) / "config.json"
                valid = {"url": daemon.url, "headers": {"Authorization": "Bearer " + TOKEN}}
                invalid = [[], {}, {**valid, "alias": "invalid__alias"}, {**valid, "headers": {"Authorization": "Bearer token\r\nBad: value"}},
                    *({**valid, "url": url} for url in (
                        "https://127.0.0.1:8765/mcp", "http://localhost:8765/mcp", "http://127.0.0.2:8765/mcp", "http://example.com/mcp",
                        "http://user:password@127.0.0.1:8765/mcp", "http://127.0.0.1:8765/other", "http://127.0.0.1:8765/mcp?redirect=1",
                        "http://127.0.0.1:8765/mcp#fragment", "http://127.0.0.1:bad/mcp", "http://127.0.0.1:0/mcp"))]
                for config in invalid:
                    with self.subTest(config=config):
                        config_path.write_text(json.dumps(config))
                        config_path.chmod(0o600)
                        result = subprocess.run([sys.executable, str(BRIDGE), str(config_path)], input="", text=True, capture_output=True, timeout=5)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn(TOKEN, result.stderr)
                if os.name != "nt":
                    config_path.write_text(json.dumps(valid))
                    config_path.chmod(0o644)
                    result = subprocess.run([sys.executable, str(BRIDGE), str(config_path)], input="", text=True, capture_output=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    fifo = Path(directory) / "config.fifo"
                    os.mkfifo(fifo, 0o600)
                    result = subprocess.run([sys.executable, str(BRIDGE), str(fifo)], input="", text=True, capture_output=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                self.assertEqual(daemon.authorization, [])
        finally:
            daemon.close()


if __name__ == "__main__":
    unittest.main()
