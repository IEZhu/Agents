#!/usr/bin/env python3
"""Claude Code's hook of the gate for decisions about people: one event of the client in, one answer out.

It runs from the installation, so it changes with it. ``src/decisions/gate.py`` decides; this process only carries the
event and the answer, and ends with 1 when it could not: the registration then has the client block a tool that sends,
and say that the hook failed for any other (scripts/install_human_gate.py).
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# A tool's whole input, with attachments; a larger event is none the gate can check.
MAX_INPUT_BYTES = 64 * 1024 * 1024


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("the event is larger than 64 MiB")
        from src.decisions import gate
        answer = gate.answer(json.loads(raw))
    except Exception as error:  # noqa: BLE001 - whatever went wrong, the client hears that nothing was checked
        print(f"The gate for decisions about people could not check this call ({type(error).__name__}: {error}). See "
              "docs/human-gate.md.", file=sys.stderr)
        return 1
    if answer is not None:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
