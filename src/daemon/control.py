"""Explicit service control (macOS launchd, Windows Task Scheduler: `src.daemon.service`).

No model or engine imports on ordinary commands.
"""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from src import executables
from src.file_lock import file_lock
from src.model_migration import DEFAULT_MODEL, GENERATION
from . import service
from .state import default_state_dir, state_dir, private_dir, read_json, write_json, atomic_private


# Seconds a graceful exit may take: the lifespan waits up to 60 s for running work, then flushes
# queued log writes (src/server.py drain_pending_logs).
EXIT_TIMEOUT = 120
# The service is on loopback: no proxy from http_proxy ever sees a request or its bearer token.
LOOPBACK = build_opener(ProxyHandler({}))
# Models fastembed downloads into its Hugging Face cache, by cache directory.
HF_CACHE_MODELS = {"intfloat/multilingual-e5-large": "models--qdrant--multilingual-e5-large-onnx"}


def pin_model(model, cache):
    """`model_path` and `model_artifact` of an already downloaded *model*; downloads nothing.

    A model with a plain-file copy (`embedding_prompts.LOCAL_COPIES`) pins that copy
    and its export revision, the value the standalone fingerprint uses. Models in
    `HF_CACHE_MODELS` pin their cached snapshot.
    """
    from src.engine.embedding_prompts import COMPLETE, local_copy, pinned_revision
    copy = local_copy(model, str(cache))
    if copy is not None:
        if not (Path(copy) / COMPLETE).is_file():
            raise RuntimeError(f"The {model} model must be downloaded before service installation")
        return {"model_artifact": pinned_revision(model), "model_path": copy}
    if model not in HF_CACHE_MODELS:
        raise RuntimeError(f"The service cannot pin {model}; use {DEFAULT_MODEL} or one of {sorted(HF_CACHE_MODELS)}")
    folder = Path(cache) / HF_CACHE_MODELS[model]
    reference = folder / "refs/main"
    revision = reference.read_text().strip() if reference.is_file() else ""
    if not revision or not (folder / "snapshots" / revision).is_dir():
        raise RuntimeError(f"The {model} model must be cached before service installation")
    return {"model_artifact": folder.name + ":" + revision, "model_path": str(folder / "snapshots" / revision)}


def switched_model_config(config):
    """*config* moved to the default model, downloading its plain-file copy when missing."""
    from src.engine.embedding_prompts import materialize
    materialize(DEFAULT_MODEL, config["model_cache"])
    return {**config, "model": DEFAULT_MODEL, "model_generation": GENERATION,
            **pin_model(DEFAULT_MODEL, config["model_cache"])}


class Controller:
    def __init__(self, directory=None):
        self.directory = Path(directory or state_dir())
        self.config = read_json(self.directory / "service.json", {})

    @property
    def label(self):
        return "local.agents-core." + self.directory.name

    @property
    def manager(self):
        """How the OS runs the service here (`src.daemon.service`)."""
        return service.manager(self)

    @property
    def plist(self): return service.Launchd(self).path

    def launchctl(self, *args, check=True):
        return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, check=check)

    def request(self, path="/health", *, method="GET", body=None, timeout=3, status=False):
        """The service's JSON answer; with ``status``, ``(HTTP status, JSON)``."""
        token = (self.directory / "token").read_text().strip()
        headers = {"Authorization": "Bearer " + token}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(f"http://127.0.0.1:{self.config['port']}{path}", data=data, method=method,
                          headers=headers)
        try:
            with LOOPBACK.open(request, timeout=timeout) as response:
                value = json.load(response)
                return (response.status, value) if status else value
        except HTTPError as error:
            try: value = json.load(error)
            except (ValueError, OSError): raise RuntimeError(f"Service HTTP {error.code}") from None
            return (error.code, value) if status else value

    def status(self):
        if not self.config: return {"state": "not_installed"}
        try: return self.request()
        except (OSError, URLError):
            try:
                supervised = self.manager.loaded()
            except Exception as error:  # status reports; it never fails on the OS scheduler
                return {"state": "unknown", "supervised": None, "error": f"{type(error).__name__}: {error}",
                        "maintenance": (self.directory / "maintenance.json").exists(),
                        "transaction": (self.directory / "transaction.json").exists()}
            return {"state": "starting" if supervised else "stopped",
                    "supervised": supervised,
                    "maintenance": (self.directory / "maintenance.json").exists(),
                    "transaction": (self.directory / "transaction.json").exists()}

    def user_sync(self, command, arguments=None):
        """A user-sync command through the service, or through the engine here when it is down.

        Returns ``(failed, result)``; ``result["via"]`` says which ran it. Only a refused
        connection (nothing listens: the service is stopped) falls back; a slow or failing service
        does not, so an operation it may still finish never runs twice. The engine's sync lock
        keeps a direct run from overlapping the service's loop: one of them reports ``lock_held``.
        """
        from .sync_loop import LONG_REQUEST_TIMEOUT, REQUEST_TIMEOUTS, direct
        arguments = arguments or {}
        if self.config.get("port") and (self.directory / "token").is_file():
            method = "GET" if command == "status" else "POST"
            try:
                code, result = self.request("/admin/user-sync/" + command, method=method,
                                            body=None if method == "GET" else arguments, status=True,
                                            timeout=REQUEST_TIMEOUTS.get(command, LONG_REQUEST_TIMEOUT))
            except (OSError, RuntimeError, ValueError) as error:
                reason = error.reason if isinstance(error, URLError) else error
                if isinstance(reason, TimeoutError):
                    return True, {"status": "error", "reason": "timeout", "via": "service",
                                  "message": "the service did not answer in time; the operation may still finish there"}
                if isinstance(reason, (RuntimeError, ValueError)):  # an answer that is not the service's JSON
                    return True, {"status": "error", "reason": "service_error", "via": "service",
                                  "message": f"{type(reason).__name__}: {reason}"}
                if not isinstance(reason, ConnectionRefusedError):
                    return True, {"status": "error", "reason": "service_unreachable",
                                  "message": f"{type(reason).__name__}: {reason}", "via": "service"}
            else:
                return self._sync_failed(code, result), {**result, "via": "service"}
        code, result = direct(self.directory, self.config.get("installation") or Path(__file__).resolve().parents[2],
                              command, arguments)
        return self._sync_failed(code, result), {**result, "via": "direct"}

    @staticmethod
    def _sync_failed(code, result):
        """Exit 1 for an error or a state that needs attention; ``busy`` (another runner or an update
        holds the library) is not a failure, as in ``python -m src.user_sync``."""
        state = result.get("state") or result.get("status")  # status answers name it "state"
        if state == "busy":
            return False
        return code >= 400 or state in ("attention", "error")

    def sync_summary(self):
        """The short sync status when the service does not answer; never raises."""
        try:
            from .sync_loop import direct_summary
            return direct_summary(self.directory, self.config.get("installation") or Path(__file__).resolve().parents[2])
        except Exception as error:
            return {"state": "unknown", "reason": type(error).__name__}

    def wait_ready(self, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.status()
            if status.get("state") == "ready":
                if status.get("install_root") != self.config["installation"]:
                    raise RuntimeError("Port belongs to a different installation")
                return status
            if status.get("state") == "failed": raise RuntimeError("Runtime warmup failed; inspect service.log")
            time.sleep(.2)
        raise TimeoutError("Service did not become ready within the warmup budget")

    def install(self, *, port=8765, python=None, node=None, model=None):
        private_dir(self.directory)
        root = Path(__file__).resolve().parents[2]
        with file_lock(self.directory / "control.lock", blocking=False), file_lock(root / "data/.sessions.lock", blocking=False):
            if self.config: raise RuntimeError("Service already installed; use start or explicit uninstall")
            adopt_sync_state(root, self.directory)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
            python = os.path.abspath(python or sys.executable)
            # Absolute paths for the service's tools; it runs with system directories only (#244).
            tools = executables.find_all()
            if not tools["git"]: raise RuntimeError("An absolute Git executable is required")
            node = node or shutil.which("node")
            config = {"installation": str(root), "python": python, "node": os.path.abspath(node) if node else None,
                      **{executables.CONFIG_KEYS[name]: tool and tool.path for name, tool in tools.items()},
                      "port": port, "model": model or DEFAULT_MODEL,
                      "model_cache": str(Path(os.environ.get("FASTEMBED_CACHE_DIR", "").strip() or "~/.cache/fastembed").expanduser()),
                      # The installer's PATH: where a tool installed later is looked up, not the service's PATH.
                      "path": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"), "autostart": True,
                      "model_generation": GENERATION}
            config.update(pin_model(config["model"], config["model_cache"]))
            write_json(self.directory / "service.json", config)
            atomic_private(self.directory / "token", secrets.token_urlsafe(48) + "\n")
            self.config = config
            try:
                self.manager.install()
            except BaseException:
                # Without its OS definition nothing is installed: the next install starts over.
                for name in ("service.json", "token"):
                    (self.directory / name).unlink(missing_ok=True)
                self.config = {}
                raise
            write_json(root / "data/.shared-service.json", {"directory": str(self.directory)})
            # Stdio servers of this installation serve through the service from now on (#266).
            from .bootstrap import stdio_bridge
            stdio_bridge(self.directory)
        installed = {"state": "installed", "directory": str(self.directory), "port": port,
                     "tools": {name: tool and tool.path for name, tool in tools.items()}}
        if warnings := [executables.warning(tool) for tool in tools.values() if tool and not tool.protected]:
            installed["warnings"] = warnings
        return {**installed, "scheduled_sync": stop_scheduled_sync(root), "user_sync": sync_note(self.directory)}

    def write_plist(self, probation=None):
        """Record the service definition (a LaunchAgent plist, a Task Scheduler task) without starting it."""
        self.manager.write(probation)

    def _start(self, probation=None):
        self.manager.start(probation)

    def start(self):
        with file_lock(self.directory / "control.lock", blocking=False):
            from .bootstrap import assert_service_safe
            assert_service_safe(self.directory)
            self._start()
        return self.wait_ready()

    def _drain(self, timeout=60):
        try: self.request("/admin/drain", method="POST")
        except (OSError, URLError): return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.request()
            # Streams end on drain; waiting for them lets each client receive
            # its final chunk before launchd stops the process.
            if not any(status.get(key, 0) for key in ("inflight", "hook_inflight", "io_pending", "streams", "local_inference_pending")): return
            time.sleep(.1)
        self.request("/admin/resume", method="POST")
        raise TimeoutError("Drain timed out; runtime resumed without killing active work")

    def exit_gracefully(self, timeout=EXIT_TIMEOUT):
        """Ask the service to shut down as on SIGTERM; True once it has released ``.daemon.lock``.

        False at once when it does not answer or does not know ``/admin/exit`` (a service started
        from older code), else after ``timeout``: the caller then ends the process the hard way.
        """
        try:
            code, answer = self.request("/admin/exit", method="POST", status=True)
        except (OSError, URLError, RuntimeError, ValueError):
            return False
        if code != 200 or answer.get("state") != "exiting":
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with file_lock(self.directory / ".daemon.lock", blocking=False):
                    return True
            except BlockingIOError:
                time.sleep(.1)
        return False

    def _stop(self):
        self._drain()
        try:
            self.manager.stop()
        except BaseException:
            # A service the OS scheduler did not stop keeps serving instead of staying drained.
            try: self.request("/admin/resume", method="POST")
            except (OSError, URLError, RuntimeError, ValueError): pass
            raise
        deadline = time.monotonic() + 60
        while True:
            try:
                with file_lock(self.directory / ".daemon.lock", blocking=False): return
            except BlockingIOError:
                if time.monotonic() > deadline: raise TimeoutError("Daemon still holds its lease")
                time.sleep(.1)

    def stop(self):
        with file_lock(self.directory / "control.lock", blocking=False):
            self._stop()
        return {"state": "stopped"}

    def restart(self):
        self.stop()
        return self.start()

    def uninstall(self):
        from .autoupdate import disable
        disable(self)
        with file_lock(self.directory / "control.lock", blocking=False):
            self._stop()
            self.manager.remove()
            marker = Path(self.config["installation"]) / "data/.shared-service.json"
            if read_json(marker, {}).get("directory") == str(self.directory): marker.unlink()
            (self.directory / "service.json").unlink()
        return {"state": "uninstalled", "retained": "private backups, token, workspace registry and history indexes",
                "user_sync": "the daemon no longer syncs the library; to keep syncing without it run "
                             "`python -m src.user_sync schedule enable`"}


def adopt_sync_state(installation, directory):
    """Make sure a Windows install finds user sync's settings in ``<directory>\\user-sync``.

    ``install`` removes the scheduled sync run, so sync must not stay where the service will not
    look. Without the service, sync keeps its settings in the service's default directory, and kept
    them in ``%LOCALAPPDATA%`` before #256: such a state moves to the default directory as sync
    itself moves it (`adopt_appdata_state`), never straight into another ``--state``, which an
    install that fails later would leave where nothing looks. An install with another ``--state``
    refuses while the default directory holds the settings.
    """
    if service.PLATFORM != "win32":
        return
    from src.user_sync.engine import SETTINGS_FILE, adopt_appdata_state
    default = default_state_dir(installation) / "user-sync"
    new = Path(directory) / "user-sync"
    if (new / SETTINGS_FILE).exists():
        return
    adopt_appdata_state(default, default.parent.name)
    if (default / SETTINGS_FILE).is_file() and new.resolve() != default.resolve():
        raise RuntimeError(
            f"User sync is set up for this installation in {default}, but this service keeps sync's settings "
            f"in {new}. Run `python -m src.user_sync schedule disable`, move {default} to {new}, then run "
            "install again.")


def sync_note(directory):
    """What ``install`` says about user library sync (#171): set up, pending or off, and what to do.

    ``directory`` is the service's state directory, the one ``install --state`` chose: the service
    and the engine keep sync's settings in its ``user-sync``.
    """
    try:
        settings = read_json(Path(directory) / "user-sync" / "user-sync.json")
    except (OSError, ValueError):
        settings = None
    finish = ("run `python -m src.daemon start`, then `python -m src.daemon flows-ui` and open its Sync page, "
              "or `python -m src.user_sync setup` in a terminal")
    if isinstance(settings, dict) and settings.get("started"):
        return ("set up: the service runs the sync loop once it starts; "
                "`python -m src.daemon user-sync status` shows its state")
    if isinstance(settings, dict):
        return "pending: sync is set up but has not started; to finish it, " + finish
    return "off: to sync personal flows between machines, " + finish


def stop_scheduled_sync(installation=None):
    """Remove the scheduled sync run (#168): the daemon runs the sync loop itself, and a job from
    before the install would only compete with it for the sync lock.

    Returns ``removed``, ``none`` (nothing was scheduled) or ``failed: <reason>``; never raises.
    """
    try:
        from src.user_sync import schedule
        options = {"installation": installation} if installation else {}
        found = schedule.status(**options)
        # A plist that launchd has not loaded yet (``interval_minutes``) would load at the next login.
        if not (found.get("scheduled") or found.get("interval_minutes")):
            return "none"
        if schedule.disable(**options).get("scheduled"):
            return "failed: the scheduled run is still loaded"
        return "removed"
    except Exception as error:  # the sync lock still keeps the two from overlapping
        return f"failed: {error}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Shared Agents-Core service")
    parser.add_argument("--state", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install")
    install.add_argument("--port", type=int, default=8765)
    install.add_argument("--python"); install.add_argument("--node")
    install.add_argument("--model", help=f"embedding model (default {DEFAULT_MODEL}); it must already be downloaded")
    serve = commands.add_parser("serve"); serve.add_argument("--probation")
    for command in ("start", "status", "stop", "restart", "uninstall", "update", "recover", "clear-cache"):
        commands.add_parser(command)
    audit = commands.add_parser("audit")
    audit.add_argument("--workspace", type=Path)
    audit.add_argument("--client-config", action="append", default=[], metavar="CLIENT=PATH")
    flows_ui = commands.add_parser("flows-ui", help="open the local flow editor in a browser")
    flows_ui.add_argument("--no-open", action="store_true", help="print the one-use URL only")
    flows_ui.add_argument("--revoke", action="store_true", help="end every browser session of the editor")
    flows_ui.add_argument("--auto", choices=["on", "off"],
                          help="allow or refuse sign-in without a code for browsers of this OS user; "
                               "off also ends every session")
    workspace = commands.add_parser("workspace")
    workspace.add_argument("action", choices=["register", "list"]); workspace.add_argument("path", nargs="?")
    migrate = commands.add_parser("migrate")
    migrate.add_argument("--workspace", type=Path)
    migrate.add_argument("--clients", default="codex,claude,cursor")
    migrate.add_argument("--client-config", action="append", default=[], metavar="CLIENT=PATH")
    migrate.add_argument("--force-claude-code-mcp", action="store_true",
                         help="write Claude Code's Agents-Core entry even when the agents-core plugin is "
                              "installed and enabled (also AGENTS_FORCE_CLAUDE_CODE_MCP=1)")
    restore = commands.add_parser("restore-clients"); restore.add_argument("backup", type=Path)
    registrations = commands.add_parser(
        "registrations", help="client registrations this installation wrote; the service brings them "
                              "up to date at every start (#292)")
    registrations.add_argument("action", choices=["status", "run", "enable", "disable"],
                               help="run: now, also while turned off; disable: leave them as they are")
    registrations.add_argument("--force-claude-code-mcp", action="store_true",
                               help="run: upgrade Claude Code's entries even when the agents-core plugin "
                                    "serves it (also AGENTS_FORCE_CLAUDE_CODE_MCP=1)")
    history = commands.add_parser("history", help="the fallback journal: turns whose project did not resolve (#292)")
    history_commands = history.add_subparsers(dest="history_command", required=True)
    history_commands.add_parser("unresolved", help="list them by the directory each session named")
    adopt = history_commands.add_parser("adopt", help="move them into a project's history.md")
    adopt.add_argument("--to", type=Path, required=True, help="the project; it is registered as a workspace")
    adopt.add_argument("--claimed", help="move the entries of this claimed directory")
    adopt.add_argument("--entry", action="append", default=[], metavar="ID", help="move this entry (repeatable)")
    adopt.add_argument("--dry-run", action="store_true", help="only list what would move")
    token = commands.add_parser("token"); token.add_argument("action", choices=["rotate"])
    channel = commands.add_parser("channel", help="the branch this installation follows (#381); `update` or the "
                                                   "next scheduled run applies a change")
    channel_commands = channel.add_subparsers(dest="channel_command", required=True)
    channel_commands.add_parser("show", help="configured branch and its source, checked-out branch, HEAD, "
                                             "remote tip and the last update result")
    channel_set = channel_commands.add_parser("set", help="follow another branch")
    channel_set.add_argument("branch")
    channel_set.add_argument("--allow-downgrade", action="store_true",
                             help="confirm a switch to a branch that does not contain the installed code")
    auto = commands.add_parser("auto-update", help="unattended updates from the tracked branch")
    auto.add_argument("action", choices=["enable", "disable", "status", "run"])
    auto.add_argument("--interval", type=int, help="seconds between checks (default 900)")
    auto.add_argument("--idle-seconds", type=int, help="apply only after this long without requests (default 120)")
    sync = commands.add_parser("user-sync", help="sync the personal flow library through the service; "
                                                 "uses the engine directly when the service is down")
    sync_commands = sync.add_subparsers(dest="sync_command", required=True)
    for name, text in (("status", "show the sync state and the service's loop"),
                       ("check", "check access to the remote"),
                       ("pause", "pause sync on this machine"), ("resume", "resume sync on this machine"),
                       ("disconnect", "stop syncing on this machine; files and .git stay")):
        sync_commands.add_parser(name, help=text)
    sync_run = sync_commands.add_parser("run", help="sync now, also during the retry delay after a network error")
    sync_run.add_argument("--confirm", metavar="HASH", help="confirm a previewed join or rewritten remote")
    sync_start = sync_commands.add_parser("start", help="start sync after reviewing the preview")
    sync_start.add_argument("--confirm", metavar="HASH", required=True, help="the preview's hash")
    sync_preview = sync_commands.add_parser("preview", help="compare libraries and review the connection result")
    sync_comparison = sync_commands.add_parser("comparison", help="inspect a path from a confirmed preview")
    sync_comparison.add_argument("path", help="library-relative path from the comparison")
    sync_comparison.add_argument("--confirm", metavar="HASH", required=True, help="the preview's hash")
    for command in (sync_preview, sync_comparison, sync_start):
        command.add_argument("--connection-mode", choices=["merge", "replace"],
                             help="explicitly choose the result when connecting an existing library")
    sync_setup = sync_commands.add_parser("setup", help="configure the remote, identity and this machine's key")
    sync_setup.add_argument("--remote", required=True, help="git@host:owner/repo, ssh://… or https://…")
    sync_setup.add_argument("--name", required=True, help="commit author name")
    sync_setup.add_argument("--email", required=True, help="commit author email")
    sync_setup.add_argument("--label", help="this machine's label (default: platform and a random suffix)")
    sync_setup.add_argument("--branch", default="main")
    sync_setup.add_argument("--ask-new-repositories", action="store_true", default=None,
                            help="ask before uploading flows of a repository that is new to the library")
    sync_setup.add_argument("--trust-host-key", metavar="SHA256:…", help="confirm the host key fingerprint")
    sync_setup.add_argument("--confirm-private", action="store_true", default=None,
                            help="confirm the repository is private when the host cannot be checked")
    mcp = commands.add_parser("mcp", help="manage HTTP and stdio MCP proxy connections")
    mcp_commands = mcp.add_subparsers(dest="mcp_command", required=True)
    mcp_commands.add_parser("list")
    mcp_add = mcp_commands.add_parser("add")
    mcp_add.add_argument("alias")
    transport = mcp_add.add_mutually_exclusive_group(required=True)
    transport.add_argument("--url")
    transport.add_argument("--command", dest="stdio_command", help="absolute stdio executable path")
    mcp_add.add_argument("--arg", action="append", default=[], help="one nonsecret stdio argument; repeat as needed")
    mcp_add.add_argument("--env", action="append", default=[], help="one nonsecret NAME=VALUE stdio setting; repeat as needed")
    mcp_add.add_argument("--bearer", action="store_true", help="read bearer token from stdin")
    mcp_add.add_argument("--apps", required=True, help="comma-separated apps to enable")
    for name in ("connect", "disable"):
        child = mcp_commands.add_parser(name); child.add_argument("alias")
    args = parser.parse_args(argv)
    controller = Controller(args.state)
    overrides = []
    claude_code_skipped = None
    if args.command == "mcp":
        from .mcp_cli import run
        try:
            if not controller.config.get("port"):
                raise RuntimeError("service_not_installed")
            result = run(controller, args)
        except (ValueError, RuntimeError) as error:
            result = {"error": str(error) or "invalid_request"}
        except (OSError, URLError):
            result = {"error": "MCP management failed; check the running service and connection status"}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int("error" in result)
    if args.command in ("audit", "migrate"):
        from src.client_paths import parse_client_configs, CLIENTS
        try:
            overrides = parse_client_configs(args.client_config, multiple=args.command == "audit")
        except ValueError as error:
            parser.error(str(error))
        if args.command == "migrate":
            clients = [client.strip() for client in args.clients.split(",")]
            if any(client not in CLIENTS for client in clients):
                parser.error("Unknown client in --clients")
            if "desktop" in clients: clients.append("claude-deny-desktop")
            if "claude" in clients and args.workspace and (args.workspace / ".mcp.json").exists(): clients.append("claude-project")
            if any(client not in clients for client, _ in overrides):
                parser.error("Each --client-config target must be selected by --clients")
            if "claude" in clients:
                # The agents-core plugin serves this Claude Code profile: no second user-level
                # Agents-Core entry (#367). A project's shared .mcp.json (claude-project) is still
                # written: collaborators may not have the plugin.
                from src.claude_plugin import profile_for_config
                from src.client_paths import client_config_path
                from .clients import claude_code_plugin_skip
                from .registrations import forced_profiles
                claude_profile = profile_for_config(dict(overrides).get("claude") or client_config_path("claude"))
                claude_code_skipped = claude_code_plugin_skip(
                    profile=claude_profile, workspaces=[args.workspace] if args.workspace else (),
                    force=args.force_claude_code_mcp
                    or str(claude_profile) in forced_profiles(controller.directory))
                if claude_code_skipped:
                    clients = [client for client in clients if client != "claude"]
    # Commands of an installed service start its tools as the service does (#244).
    if controller.config: executables.configure(controller.config)
    exit_code = 0
    if args.command == "serve":
        from .bootstrap import serve
        serve(controller.directory, args.probation)
        return
    if args.command == "install": result = controller.install(port=args.port, python=args.python, node=args.node,
                                                                     model=args.model)
    elif args.command == "audit":
        from .audit import inventory
        result = inventory(workspace=args.workspace, client_configs=overrides, directory=controller.directory)
    elif args.command == "workspace":
        from .workspaces import WorkspaceRegistry
        registry = WorkspaceRegistry(controller.directory)
        if args.action == "register":
            if not args.path: parser.error("workspace register requires a path")
            result = {"workspace_id": registry.register(args.path)}
        else: result = read_json(registry.path, {})
    elif args.command == "migrate":
        from .clients import ClientMigration
        selected = dict(overrides)
        with file_lock(controller.directory / "control.lock", blocking=False):
            from .bootstrap import assert_service_safe
            assert_service_safe(controller.directory)
            migration = ClientMigration(controller.directory)
            changes = [migration.prepare(client, args.workspace, config_path=selected.get(client)) for client in dict.fromkeys(clients)]
            blocked = None
            if args.workspace is None:
                # Codex merges a server's fields across its layers: the project layers take the
                # user layer's new transport in the same transaction (#292).
                from .registrations import Blocked, find_layers, plan_client
                layers = find_layers(controller.directory)
                for client in ("codex", "cursor"):
                    if client in clients and client not in selected:
                        projects = [layer for layer in layers[client] if layer.workspace is not None]
                        try:
                            changes += plan_client(migration, client, projects,
                                                   transport=migration.layer_transport(client))[0]
                        except Blocked as error:
                            blocked = f"{client}: {error.reason}"
            if blocked:
                result, exit_code = {"state": "not_migrated", "error": blocked + "; nothing was changed"}, 1
            elif not changes:
                result = {"files": []}
            else:
                result = {"backup": str(migration.apply(changes)), "files": [str(p) for p, _, _ in changes]}
            from src.claude_plugin import force_requested
            if claude_code_skipped:
                result["claude_code"] = "skipped: " + claude_code_skipped
            elif (args.force_claude_code_mcp or force_requested()) and "claude" in clients and not blocked:
                # The service's upkeep keeps this profile's forced entry current too (#367).
                from .registrations import remember_force
                remember_force(controller.directory, [claude_profile])
    elif args.command == "restore-clients":
        from .clients import ClientMigration
        from .bootstrap import assert_service_safe
        with file_lock(controller.directory / "control.lock", blocking=False):
            assert_service_safe(controller.directory)
            controller._stop()
            ClientMigration(controller.directory).restore(args.backup)
        result = {"state": "restored"}
    elif args.command == "registrations":
        from . import registrations
        if args.action == "status":
            result = registrations.state(controller.directory)
            warnings = registrations.duplicate_warnings(controller.directory)
            if warnings:
                result["warnings"] = warnings
        elif args.action == "run":
            try:
                result = registrations.run(controller.directory, force=True,
                                           force_claude_code=args.force_claude_code_mcp)
            except BlockingIOError:
                result = {"state": "not_run",
                          "error": "another control command is running or the service is in maintenance; try again"}
        else:
            result = registrations.set_auto(controller.directory, args.action == "enable")
    elif args.command == "history":
        from src.memory import fallback
        # The journal the servers write: next to user sync's state, found as they find it, unless
        # --state names another service.
        journal = controller.directory / "unresolved" if args.state else fallback.journal_root()
        if args.history_command == "unresolved":
            result = {"journal": str(journal / "history.md"), "groups": fallback.unresolved_groups(journal)}
        else:
            if not args.claimed and not args.entry:
                parser.error("history adopt needs --claimed or --entry")
            from src.engine.config import ClientRootError, client_root_from_directory
            from .workspaces import WorkspaceRegistry
            try:
                target = Path(client_root_from_directory(str(args.to.expanduser()), launch_directory=False))
            except ClientRootError as error:
                parser.error(f"--to: {error}")
            try:  # the arguments are checked before anything is registered or moved
                result = fallback.adopt(target, claimed=args.claimed, entry_ids=args.entry, root=journal,
                                        dry_run=True)
            except ValueError as error:
                parser.error(str(error))
            if not args.dry_run:
                WorkspaceRegistry(controller.directory).register(target)
                # As in a server: user sync hears the appends and forgets the moved entries it shared.
                from src.memory import history as journal_module
                from src.user_sync import history as history_sync
                previous = journal_module.set_sync(history_sync.Integration())
                try:
                    result = fallback.adopt(target, claimed=args.claimed, entry_ids=args.entry, root=journal)
                finally:
                    history_sync.drain(history_sync.CLI_WAIT_SECONDS)
                    journal_module.set_sync(previous)
    elif args.command in ("update", "recover"):
        from src.schedules import lease as run_lease
        from .update import (NotInstalled, WrongSource, offline_update, recover, require_installation_source,
                             require_service)
        try:  # as the auto-update: never replace the code under an autodev run
            # Before the lease, which creates the state directory: a checkout that is not the
            # installation gets the refusal and no directory of its own, and one that is not the
            # installation's tree never updates it from there (#592).
            require_service(controller, args.command)
            require_installation_source(controller, args.command)
            with run_lease.hold(controller.directory):
                # Both reread service.json under the control lock, where the precheck checks the tree again.
                if args.command == "recover":
                    result = recover(
                        controller, precheck=lambda: require_installation_source(controller, args.command))
                else:
                    result = offline_update(
                        controller, precheck=lambda: require_installation_source(controller, args.command))
        except run_lease.LeaseBusy as error:
            result, exit_code = {"state": "refused", "error": f"{error}; try again once it ends"}, 1
        except NotInstalled as error:
            result, exit_code = {"state": "not_installed", "error": str(error)}, 1
        except WrongSource as error:
            result, exit_code = {"state": "refused", "error": str(error)}, 1
    elif args.command == "clear-cache": result = controller.request("/admin/cache/clear", method="POST")
    elif args.command == "flows-ui" and (args.revoke or args.auto):
        from .flows_ui import auto_sign_in_enabled, replace_session_key, set_auto_sign_in
        try:
            with file_lock(controller.directory / "control.lock", blocking=False):
                state_dir = private_dir(controller.directory)
                if args.auto:
                    set_auto_sign_in(state_dir, args.auto == "on")
                if args.revoke:
                    replace_session_key(state_dir)
                auto = "on" if auto_sign_in_enabled(state_dir) else "off"
            result = {"auto_sign_in": auto}
            if args.revoke or args.auto == "off":
                result.update(state="revoked", note="every session ended; " + (
                    "browsers of this OS user sign in again by themselves" if auto == "on"
                    else "every browser needs a one-use code from flows-ui"))
        except BlockingIOError:
            result = {"state": "not_revoked" if args.revoke else "not_changed",
                      "error": "another control command is running; try again"}
    elif args.command == "flows-ui":
        result = controller.request("/admin/ui/code", method="POST")
        if "url" in result and not args.no_open:
            import webbrowser
            webbrowser.open(result["url"])
        result = {"url": result.get("url"), "error": result.get("error"),
                  "note": "one-use link, valid for 2 minutes; the browser then stays signed in for 30 days after its last visit"}
    elif args.command == "channel":
        result, exit_code = channel_command(controller, args)
    elif args.command == "auto-update":
        from . import autoupdate
        if args.action == "enable":
            result = autoupdate.enable(controller, autoupdate.DEFAULT_INTERVAL if args.interval is None else args.interval,
                                       autoupdate.DEFAULT_IDLE_SECONDS if args.idle_seconds is None else args.idle_seconds)
        else:
            result = getattr(autoupdate, args.action)(controller)
    elif args.command == "token":
        from .rotation import rotate_token
        result = rotate_token(controller)
    elif args.command == "user-sync":
        failed, result = controller.user_sync(args.sync_command, _sync_arguments(args))
        exit_code = 1 if failed else 0
    else: result = getattr(controller, args.command)()
    if args.command == "status" and "user_sync" not in result:
        result["user_sync"] = controller.sync_summary()  # the service does not answer
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


def channel_command(controller, args):
    """``channel show|set`` (#381): ``(result, exit code)``. ``set`` writes under ``control.lock``.

    Without an installed service it acts on the installation this code runs from, as
    ``python -m src.update_channel`` does.
    """
    from src import update_channel
    root = Path(controller.config.get("installation") or update_channel.INSTALL_ROOT)
    if args.channel_command == "show":
        return update_channel.show(root, state_dir=controller.directory if controller.config else None), 0
    try:
        with ExitStack() as locks:
            if controller.config:
                locks.enter_context(file_lock(controller.directory / "control.lock", blocking=False))
            result = update_channel.set_branch(root, args.branch, allow_downgrade=args.allow_downgrade)
    except BlockingIOError:
        return {"state": "not_changed", "error": "another control command is running; try again"}, 1
    except update_channel.ChannelError as error:
        return {"state": "refused", "code": error.code, "error": str(error)}, 1
    return {"state": "saved", **result}, 0


def _sync_arguments(args):
    """The JSON arguments of a user-sync command, as /admin/user-sync takes them."""
    if args.sync_command == "setup":
        values = {"remote": args.remote, "name": args.name, "email": args.email, "label": args.label,
                  "branch": args.branch, "ask_new_repositories": args.ask_new_repositories,
                  "trust_host_key": args.trust_host_key, "confirm_private": args.confirm_private}
        return {key: value for key, value in values.items() if value is not None}
    if args.sync_command in ("run", "start", "preview", "comparison"):
        return {key: getattr(args, key) for key in ("confirm", "connection_mode", "path")
                if getattr(args, key, None) is not None}
    return {}
