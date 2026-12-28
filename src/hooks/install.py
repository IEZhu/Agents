"""Unified client hook shim installer and private config emitter (#579, Tier 2 Phase 3).

Writes private derived-credential configs (``<state>/hooks/<client>-hooks.json``)
containing ONLY ``hook_token`` and ``workspace_sign_key`` (never the daemon
master token), and registers client hook entries pointing directly to
``<install_root>/bridge/hook_shim.{py,mjs}`` without copying scripts into client
directories. Selects a runtime outside ``<install_root>/.venv`` whenever
available so auto-update venv rebuilds never break active client hooks.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
from typing import Literal

from src.client_paths import client_home
from src.daemon.state import atomic_private, private_dir
from src.hooks.policy import MODES, PolicyStore
from src.hooks.tokens import hook_token, workspace_sign_key
from src.hooks.user_rules import approve_user_rules

SHIM_CLIENTS = ("claude", "codex", "cursor", "antigravity")
CLIENT_EVENTS: dict[str, tuple[str, ...]] = {
    "claude": ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop"),
    "codex": ("PreToolUse", "PostToolUse", "Stop"),
    "cursor": ("PreToolUse", "PostToolUse", "Stop"),
    "antigravity": ("PreToolUse", "PreInvocation"),
}
DEFAULT_PORT = 8765
DEFAULT_TIMEOUT_MS = 2500
WINDOWS_HOOKS = os.name == "nt"


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def resolve_shim_runtime(
    runtime: Literal["auto", "python", "node"] = "auto",
    *,
    install_root: Path | None = None,
) -> dict:
    """Choose a stdlib hook shim and interpreter outside ``<install_root>/.venv``."""
    root = Path(install_root) if install_root is not None else Path(__file__).resolve().parents[2]
    venv_dir = root / ".venv"
    py_shim = root / "bridge" / "hook_shim.py"
    node_shim = root / "bridge" / "hook_shim.mjs"

    def _find_non_venv_python() -> str | None:
        candidates: list[str] = []
        for name in ("python3", "python"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        for standard in ("/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
            if os.path.isfile(standard) and os.access(standard, os.X_OK):
                candidates.append(standard)
        for cand in candidates:
            if not _is_inside(Path(cand), venv_dir):
                return cand
        return None

    def _find_node() -> str | None:
        return shutil.which("node")

    if runtime == "node":
        node_bin = _find_node()
        if not node_bin:
            raise RuntimeError("node runtime requested but `node` was not found on PATH")
        return {
            "runtime": "node",
            "executable": node_bin,
            "shim": node_shim,
            "isolated_from_venv": True,
        }

    py_bin = _find_non_venv_python()
    if py_bin is not None:
        return {
            "runtime": "python",
            "executable": py_bin,
            "shim": py_shim,
            "isolated_from_venv": True,
        }

    if runtime == "auto":
        node_bin = _find_node()
        if node_bin and node_shim.is_file():
            return {
                "runtime": "node",
                "executable": node_bin,
                "shim": node_shim,
                "isolated_from_venv": True,
            }

    return {
        "runtime": "python",
        "executable": sys.executable,
        "shim": py_shim,
        "isolated_from_venv": not _is_inside(Path(sys.executable), venv_dir),
    }


def shim_config_path(state_dir: Path | str, client: str) -> Path:
    if client not in SHIM_CLIENTS:
        raise ValueError(f"Unsupported hook shim client: {client!r}")
    return Path(state_dir) / "hooks" / f"{client}-hooks.json"


def write_shim_config(
    state_dir: Path | str,
    client: str,
    master_token: str,
    *,
    port: int = DEFAULT_PORT,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    offline_merge_guard: bool = True,
) -> Path:
    """Write ``<state_dir>/hooks/<client>-hooks.json`` with derived non-admin keys only."""
    if client not in SHIM_CLIENTS:
        raise ValueError(f"Unsupported hook shim client: {client!r}")
    if not isinstance(master_token, str) or not master_token.strip():
        raise ValueError("master_token must be a non-empty string")
    state = Path(state_dir)
    target = shim_config_path(state, client)
    private_dir(state)
    private_dir(target.parent)
    payload = {
        "v": 1,
        "client": client,
        "endpoint": f"http://127.0.0.1:{int(port)}/v1/hooks/evaluate",
        "hook_token": hook_token(master_token),
        "workspace_sign_key": workspace_sign_key(master_token),
        "timeout_ms": max(200, min(int(timeout_ms), 5000)),
        "offline_merge_guard": bool(offline_merge_guard),
    }
    atomic_private(target, json.dumps(payload, ensure_ascii=True, indent=2) + "\n")
    return target


def client_hooks_config_path(
    client: str, *, home: Path | str | None = None, environ: dict | None = None
) -> Path:
    if client not in SHIM_CLIENTS:
        raise ValueError(f"Unsupported hook shim client: {client!r}")
    resolved_home = Path(home) if home is not None else Path.home()
    if client == "claude":
        return client_home("claude", home=resolved_home, environ=environ) / "settings.json"
    if client == "codex":
        return client_home("codex", home=resolved_home, environ=environ) / "hooks.json"
    if client == "cursor":
        return resolved_home / ".cursor" / "hooks.json"
    return resolved_home / ".gemini" / "config" / "hooks.json"


def _powershell_payload(arguments: list[str]) -> str:
    invocation = " ".join("'" + arg.replace("'", "''") + "'" for arg in arguments)
    return (
        "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [Console]::OutputEncoding; "
        "$hookInputJson = [Console]::In.ReadToEnd(); "
        "$hookInputJson | & " + invocation + "; exit $LASTEXITCODE"
    )


def format_shim_command(
    executable: str, shim: Path, client: str, config_path: Path, *, windows: bool | None = None
) -> str:
    use_win = WINDOWS_HOOKS if windows is None else windows
    arguments = [executable, str(shim), "--client", client, str(config_path)]
    if use_win:
        encoded = base64.b64encode(_powershell_payload(arguments).encode("utf-16-le")).decode("ascii")
        return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded
    return shlex.join(arguments)


def _decode_command(command: str) -> list[str] | None:
    try:
        parts = shlex.split(command, posix=not WINDOWS_HOOKS)
    except ValueError:
        return None
    if parts[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand"] and len(parts) == 5:
        try:
            decoded = base64.b64decode(parts[4], validate=True).decode("utf-16-le")
        except (binascii.Error, UnicodeDecodeError):
            return None
        match = re.search(r"\$hookInputJson \| & (.+); exit \$LASTEXITCODE$", decoded)
        if not match:
            return None
        return [val.replace("''", "'") for val in re.findall(r"'((?:[^']|'')*)'", match.group(1))]
    return parts


def owns_shim_handler(handler: object, client: str) -> bool:
    if not isinstance(handler, dict):
        return False
    command = handler.get("command")
    if not isinstance(command, str):
        return False
    parts = _decode_command(command)
    if not parts or len(parts) < 5:
        return False
    shim_name = Path(parts[1].strip('"')).name
    return shim_name in ("hook_shim.py", "hook_shim.mjs") and parts[2:4] == ["--client", client]


def _owns_group(group: object, client: str) -> bool:
    if not isinstance(group, dict):
        return False
    hooks = group.get("hooks")
    return isinstance(hooks, list) and bool(hooks) and all(owns_shim_handler(h, client) for h in hooks)


def _atomic_write_json(path: Path, data: dict) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to modify symlinked hook config: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        if path.exists():
            os.chmod(tmp_name, path.stat().st_mode & 0o777)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _load_client_document(path: Path) -> tuple[dict, bytes | None]:
    if path.is_symlink():
        raise ValueError(f"Refusing to read symlinked hook config: {path}")
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    parsed = json.loads(original.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return parsed, original


def install_hook_shim(
    client: str,
    *,
    state_dir: Path | str,
    master_token: str,
    install_root: Path | str | None = None,
    port: int = DEFAULT_PORT,
    runtime: Literal["auto", "python", "node"] = "auto",
    config_path: Path | str | None = None,
    home: Path | str | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> dict:
    """Write derived private hook config and idempotently register the client shim."""
    if client not in SHIM_CLIENTS:
        raise ValueError(f"Unsupported hook shim client: {client!r}")
    root = Path(install_root) if install_root is not None else Path(__file__).resolve().parents[2]
    chosen = resolve_shim_runtime(runtime, install_root=root)
    private_cfg = write_shim_config(
        state_dir, client, master_token, port=port, timeout_ms=timeout_ms
    )
    target = Path(config_path) if config_path is not None else client_hooks_config_path(client, home=home)
    document, before_bytes = _load_client_document(target)
    command = format_shim_command(chosen["executable"], chosen["shim"], client, private_cfg)
    handler = {"type": "command", "command": command}
    hooks = document.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"`hooks` in {target} must be a JSON object")

    for event_name in CLIENT_EVENTS[client]:
        entries = hooks.setdefault(event_name, [])
        if not isinstance(entries, list):
            raise ValueError(f"`hooks.{event_name}` in {target} must be a list")
        if client == "antigravity":
            item = dict(handler)
            indices = [i for i, existing in enumerate(entries) if owns_shim_handler(existing, client)]
        else:
            item = {"matcher": "*", "hooks": [dict(handler)]}
            indices = [i for i, existing in enumerate(entries) if _owns_group(existing, client)]
        if indices:
            entries[:] = [
                item if i == indices[0] else existing
                for i, existing in enumerate(entries)
                if i == indices[0] or i not in indices
            ]
        else:
            entries.append(item)

    after_bytes = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    changed = after_bytes != before_bytes
    if changed:
        _atomic_write_json(target, document)
    return {
        "client": client,
        "changed": changed,
        "config": str(target),
        "private_config": str(private_cfg),
        "runtime": chosen["runtime"],
        "executable": chosen["executable"],
        "shim": str(chosen["shim"]),
        "isolated_from_venv": chosen["isolated_from_venv"],
    }


def uninstall_hook_shim(
    client: str,
    *,
    state_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    home: Path | str | None = None,
) -> dict:
    """Remove Agents-Core shim registrations while preserving all other user hooks."""
    if client not in SHIM_CLIENTS:
        raise ValueError(f"Unsupported hook shim client: {client!r}")
    target = Path(config_path) if config_path is not None else client_hooks_config_path(client, home=home)
    changed = False
    if target.exists() or target.is_symlink():
        document, before_bytes = _load_client_document(target)
        hooks = document.get("hooks")
        if isinstance(hooks, dict):
            for event_name in CLIENT_EVENTS[client]:
                entries = hooks.get(event_name)
                if not isinstance(entries, list):
                    continue
                if client == "antigravity":
                    filtered = [e for e in entries if not owns_shim_handler(e, client)]
                else:
                    filtered = [e for e in entries if not _owns_group(e, client)]
                if len(filtered) != len(entries):
                    hooks[event_name] = filtered
        after_bytes = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        changed = after_bytes != before_bytes
        if changed:
            _atomic_write_json(target, document)
    removed_private = False
    if state_dir is not None:
        priv = shim_config_path(state_dir, client)
        if priv.exists() and not priv.is_symlink():
            priv.unlink()
            removed_private = True
    return {
        "client": client,
        "changed": changed,
        "removed_private_config": removed_private,
        "config": str(target),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage Agents-Core hook shim configs and policy.")
    parser.add_argument("--state-dir", required=True, help="Daemon private state directory.")
    parser.add_argument("--install-root", default=None, help="Agents-Core installation root.")
    parser.add_argument("--client", choices=SHIM_CLIENTS, help="Client to install or uninstall.")
    parser.add_argument("--uninstall", action="store_true", help="Remove shim entries for --client.")
    parser.add_argument("--runtime", choices=("auto", "python", "node"), default="auto")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--config-path", default=None, help="Override client hook config JSON path.")
    parser.add_argument("--approve-user-rules", default=None, help="Approve SHA-256 of a rules.yaml file.")
    parser.add_argument("--set-mode", action="append", default=[], help="Set RULE_ID=MODE (off|shadow|advisory|enforce).")
    args = parser.parse_args(argv)

    state_dir = Path(args.state_dir)
    store = PolicyStore(state_dir)

    if args.set_mode:
        policy = store.load()
        rules = dict(policy["rules"])
        for spec in args.set_mode:
            rule_id, sep, mode = spec.partition("=")
            if not sep or mode not in MODES:
                raise SystemExit(f"Invalid --set-mode value {spec!r}; expected RULE_ID=MODE")
            rules[rule_id.strip()] = mode
        policy["rules"] = rules
        store.save(policy)

    if args.approve_user_rules:
        result = approve_user_rules(store, Path(args.approve_user_rules))
        print(json.dumps(result, ensure_ascii=True))

    if args.client:
        if args.uninstall:
            result = uninstall_hook_shim(args.client, state_dir=state_dir, config_path=args.config_path)
            print(json.dumps(result, ensure_ascii=True))
        else:
            token_path = state_dir / "token"
            if not token_path.is_file():
                raise SystemExit(f"Daemon token file not found: {token_path}")
            master_token = token_path.read_text(encoding="utf-8").strip()
            result = install_hook_shim(
                args.client,
                state_dir=state_dir,
                master_token=master_token,
                install_root=args.install_root,
                port=args.port,
                runtime=args.runtime,
                config_path=args.config_path,
            )
            print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
