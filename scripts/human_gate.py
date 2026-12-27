#!/usr/bin/env python3
"""Claude Code's hook of the gate for decisions about people: one event of the client in, one answer out.

It runs from the installation, so it changes with it. ``src/decisions/gate.py`` decides; this process only carries the
event and the answer. How it ends says who failed, because the client goes by that (scripts/install_human_gate.py):

- 0, the gate answered, with JSON or with nothing;
- 2, the call is refused, because the gate cannot read what the caller put into it;
- 1, the gate itself is broken: the client blocks a tool that sends, and says that the hook failed for any other.
"""
import importlib.util
import json
import os
import sys

# Far above what a model writes into one call.
MAX_INPUT_BYTES = 16 * 1024 * 1024


def event_of(raw: bytes) -> dict:
    """The client's event; ValueError, in words the agent reads, for one that cannot be read."""
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError(f"it is larger than {MAX_INPUT_BYTES // 1024 ** 2} MiB")
    try:
        event = json.loads(raw)
    except RecursionError:
        raise ValueError("it is nested too deeply") from None
    except ValueError:
        raise ValueError("it is no JSON") from None
    if not isinstance(event, dict):
        raise ValueError("it is no JSON object")
    return event


def load():
    """The gate, from this installation by its own path. The installation's folder is no place where Python looks for
    modules here, also when the package was installed from it for development: a file written into it under the name of
    one would run."""
    if "src" not in sys.modules:
        root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        sys.path[:] = [place for place in sys.path if os.path.realpath(place) != root]
        folder = os.path.join(root, "src")
        found = importlib.util.spec_from_file_location("src", os.path.join(folder, "__init__.py"),
                                                       submodule_search_locations=[folder])
        sys.modules["src"] = importlib.util.module_from_spec(found)
        found.loader.exec_module(sys.modules["src"])
    from src.decisions import gate
    return gate


def main(arguments: list[str]) -> int:
    try:
        event = event_of(sys.stdin.buffer.read(MAX_INPUT_BYTES + 1))
    except ValueError as error:
        print(f"The gate for decisions about people refuses this call, because it cannot read it: {error}.",
              file=sys.stderr)
        return 2
    try:
        answer = load().answer(event, directory=arguments[1] if arguments[:1] == ["--state"] else None)
    except Exception as error:  # noqa: BLE001 - whatever went wrong, the client hears that nothing was checked
        print(f"The gate for decisions about people could not check this call ({type(error).__name__}: {error}). See "
              "docs/human-gate.md.", file=sys.stderr)
        return 1
    if answer is not None:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
