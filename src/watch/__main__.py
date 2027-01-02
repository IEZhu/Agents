"""``wait ID...``: ends when one of the timers no longer waits, and says so in one line.

A session starts it as a background command, and the end of that command wakes the session. The wait itself costs no
tokens. The command needs no package but this source tree: the service's address and token come from its private folder.
"""
import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

if __package__ in (None, ""):  # started by its path, from any folder
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from src.watch import models  # noqa: E402

OUTCOME, UNKNOWN, NO_ANSWER, ABANDONED = 0, 3, 4, 5
POLL_SECONDS = 25
#: How long a due timer's outcome may stay unconfirmed, and how long a service that never answered is tried.
GRACE_SECONDS, PATIENCE_SECONDS = 120, 600
# The service is on loopback: no proxy from http_proxy ever sees the request or its token.
LOOPBACK = build_opener(ProxyHandler({}))


def ask(directory: Path, ids: list[str]) -> tuple[int, dict]:
    """The service's status and answer. Its port and token are read each time, as an update may change them."""
    port = json.loads((directory / "service.json").read_text(encoding="utf-8"))["port"]
    token = (directory / "token").read_text(encoding="utf-8").strip()
    query = urlencode([("id", watch_id) for watch_id in ids] + [("seconds", POLL_SECONDS)])
    request = Request(f"http://127.0.0.1:{port}/watches/wait?{query}", headers={"Authorization": "Bearer " + token})
    try:
        with LOOPBACK.open(request, timeout=POLL_SECONDS + 15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def wait(directory: Path, ids: list[str], *, ask=ask, clock=time.time, sleep=time.sleep, parent=os.getppid) -> tuple[int, str]:
    """The exit code and the line to print."""
    started, family, known, pause = clock(), parent(), {}, 1.0
    while True:
        if parent() != family:
            return ABANDONED, "The session that waited is gone."
        try:
            code, answer = ask(directory, ids)
        except (OSError, HTTPException, ValueError, KeyError, TypeError):  # HTTPException: an answer cut off halfway
            code, answer = 0, {}
        if code == 200 and answer.get("status") == "ended":
            return OUTCOME, "\n".join(map(models.line, answer["watches"]))
        if code == 404 and answer.get("error") == "unknown_watch":
            return UNKNOWN, str(answer.get("message", "No such timer."))
        if code == 200:
            known, pause = {shown["watch_id"]: shown for shown in answer["watches"]}, 1.0
            continue
        # An update, a stopped service or too many waits. The timer itself is safe in the service's store.
        now = clock()
        due = [shown for shown in known.values() if now >= _moment(shown["due_at"]) + GRACE_SECONDS]
        if due:
            named = ", ".join(shown["watch_id"] for shown in due)
            return NO_ANSWER, (f"The time of timer {named} has come, but the Agents-Core service does not answer. "
                               "Read the timer with watch_read once it does.")
        if not known and now - started >= PATIENCE_SECONDS:
            return NO_ANSWER, "The Agents-Core service does not answer, so nobody waits for these timers now."
        sleep(pause)
        pause = min(30.0, pause * 2)


def _moment(shown: str) -> float:
    return models.datetime.fromisoformat(shown).timestamp()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.watch", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    waiting = commands.add_parser("wait", help="end when one of the timers no longer waits")
    waiting.add_argument("--service-dir", type=Path, help="the service's private folder; default: this installation's")
    waiting.add_argument("ids", nargs="+", metavar="ID", help="the watch_id of a timer")
    arguments = parser.parse_args(argv)
    try:
        ids = models.identifiers(arguments.ids)
    except models.WatchError as error:
        parser.error(str(error))
    directory = arguments.service_dir
    if directory is None:
        from src.daemon.state import state_dir
        directory = state_dir()
    try:
        code, said = wait(directory, ids)
    except KeyboardInterrupt:
        return 130
    print(said, flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
