"""``python -m src.daymap``: list a day's threads, save days and manage the day map's settings.

``threads`` and ``coverage`` work while the day map is disabled; ``scan`` and ``backfill`` save days
only while it is enabled. Commands that write print the state directory and
warn when it holds no ``service.json``: a state directory belongs to one installation, and the
running service may use another.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import errno
import json
import os
from pathlib import Path
import sys

from . import records, settings as settings_module
from .settings import SettingsError

UNRESOLVED = "the state directory cannot be resolved: a link loop or no home directory"
REPOSITORY_FORM = "give the repository as host/owner/name or as its clone URL"
#: Windows' ERROR_CANT_RESOLVE_FILENAME, its error for a symbolic link loop, which pathlib checked before 3.13.
CANT_RESOLVE_FILENAME = 1921


def _state(argument) -> Path:
    """The resolved state directory; a link loop or "~" without a home is a ``SettingsError`` without the path.

    Python 3.11 and 3.12 raise RuntimeError for a loop while resolving; 3.13 and later return the path
    unresolved, so the result is examined as 3.11 and 3.12 do, and a loop fails the same way on every
    version. Any other error examining it is left to the command, as a missing directory is."""
    try:
        if argument is not None:
            state = Path(argument).expanduser().resolve()
        else:
            from src.daemon.state import state_dir
            state = Path(state_dir())
    except RuntimeError:  # pathlib's symlink loop (Python 3.11, 3.12) or "~" without a home; it names the path
        raise SettingsError(UNRESOLVED) from None
    try:
        os.stat(state)
    except OSError as error:
        if error.errno == errno.ELOOP or getattr(error, "winerror", None) == CANT_RESOLVE_FILENAME:
            raise SettingsError(UNRESOLVED) from None
    return state


def _note_write(state: Path) -> None:
    print(f"state directory: {state}", file=sys.stderr)
    if not (state / "service.json").is_file():
        print("warning: this state directory holds no service.json; the running service may use another one",
              file=sys.stderr)


def _day(text: str | None, current: settings_module.Settings) -> date:
    if text is None:
        return current.day_of(datetime.now(timezone.utc))
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise SettingsError("--day takes YYYY-MM-DD") from None
    try:
        current.bounds(day)
    except OverflowError:  # its start or its end lies outside the dates a datetime can hold
        raise SettingsError("--day names a day whose start or end cannot be represented") from None
    return day


def _threads(state: Path, arguments) -> int:
    from src.daemon.client_dirs import claude_config_dirs
    from .transcripts import Reader
    if not state.is_dir():
        raise SettingsError("the state directory does not exist; pass --state with an installation's state directory")
    current = settings_module.load(state)
    day = _day(arguments.day, current)
    key, written = settings_module.ensure_digest_key(state)
    if written:  # also an empty key file replaced, which a check for the file would miss
        _note_write(state)
    result = Reader(current, claude_config_dirs(state), key).read(day)
    if arguments.json:
        print(json.dumps(result.to_json(), ensure_ascii=False, indent=2))
        return 0
    print(f"day {result.day.isoformat()}: {len(result.threads)} threads")
    for record in result.threads:
        place = record["workspace"] or {}
        where = place.get("repo") or ("private" if place else "-")
        print(f"{record['thread']}  {record['first'][11:16]}-{record['last'][11:16]}  {record['entry']:<7}  "
              f"{record['status'] or '-':<14}  prompts {record['prompts']}  responses {record['responses']}  "
              f"tokens {record['out_tokens']}  {where}")
    for kind, count in result.counted.items():
        print(f"{kind}: {count['threads']} threads, {count['out_tokens']} output tokens")
    if result.skipped_files:
        print(f"skipped files: {result.skipped_files}")
    return 0


def _scan(state: Path, days: int) -> int:
    from .scan import scan
    _note_write(state)
    saved = scan(state, days)
    for value in saved:
        print(f"day {value['day']}: {len(value['records'])} threads saved, "
              f"scheduled {value['scheduled']['sessions']}, headless {value['headless']['sessions']}, "
              f"unreadable {value['unreadable']}")
    for day in saved.left:
        print(f"day {day.isoformat()}: not changed, another scan saved it meanwhile with other bounds; "
              "the next scan reads it with those")
    for day in saved.beside:
        print(f"day {day.isoformat()}: not saved, another scan saved the day before it meanwhile with other bounds; "
              "the next scan saves it")
    for day in saved.blocked:
        print(f"day {day.isoformat()}: not filled in, its name in the days directory holds an entry that is not "
              "a regular file; no day before the first one scanned was filled in")
    for day in saved.refused:
        print(f"error: day {day.isoformat()}: not saved, its file would be too large to read back, now or once "
              "open-repo remove replaced its open repositories by digests; it is left as it was", file=sys.stderr)
    return 1 if saved.refused else 0


def _coverage(state: Path, arguments) -> int:
    from .scan import coverage
    report = coverage(state, arguments.days)
    if arguments.json:
        print(json.dumps(report, indent=2))
        return 0
    for day in report["days"]:
        print(f"day {day['day']}: prompted {day['prompted']}, stored {day['stored']}"
              + ("" if day["saved"] else " (not saved)"))
        for thread in day["missing"]:
            print(f"  missing {thread}")
    waiting = report["waiting"]
    print(f"waiting: {waiting['transcripts']} transcripts, {waiting['stored']} in {waiting['newest_day'] or 'no saved day'}")
    for thread in waiting["missing"]:
        print(f"  not shown waiting {thread}")
    for thread in waiting["extra"]:
        print(f"  shown waiting, not waiting in its transcript {thread}")
    if report["unreadable"]:
        print(f"unreadable files: {report['unreadable']}")
    return 0


def _status(state: Path) -> int:
    current = settings_module.load(state)
    print(json.dumps({**current.to_json(), "today": current.day_of(datetime.now(timezone.utc)).isoformat()},
                     indent=2))
    return 0


def _added(text: str) -> str | None:
    """The name ``open-repo add`` saves for ``text``: a clone URL named as the reader names a remote, port kept."""
    from .transcripts import origin_identity
    return records.repository(origin_identity(text) or text)


def _removed(text: str) -> list[str]:
    """The names ``open-repo remove`` takes off the list for ``text``: the one ``add`` saves for it and the
    one an earlier ``add`` saved, which named a clone URL with ``normalize_origin`` and so dropped an
    explicit port. The two differ only for a clone URL with a port; any other name is only itself."""
    from src.user_flows import normalize_origin
    names = (_added(text), records.repository(normalize_origin(text) or text))
    return list(dict.fromkeys(name for name in names if name))


def _remove(state: Path, names: list[str]) -> int:
    """Takes each of ``names`` that is listed off the list and replaces it by its digest in the saved days.

    When none is listed, the saved days are still rewritten, since a removal interrupted after the list
    changed leaves days that name the repository; when no day named one either, an error, and nothing is
    written."""
    from .store import DAYS, forget_repository

    def listed(current: settings_module.Settings) -> list[str]:
        found = [name for name in names if name in current.open_repositories]
        if not found:
            raise SettingsError("not on the open list: " + ", ".join(names) + "; nothing was removed")
        return found

    current = settings_module.load(state)
    if not any(name in current.open_repositories for name in names) and (
            settings_module.directory(state) / DAYS).is_dir():
        rewritten, refused, superseded = forget_repository(state, settings_module.digest_key(state), names[0])
        if superseded:
            return _added_again(names[0])
        if rewritten or refused:
            _note_write(state)
            print(f"not on the open list: {', '.join(names)}; saved days rewritten: {rewritten}")
            return _refused_days(refused)
    listed(current)  # before the lock, so a refused remove creates no directory
    _note_write(state)  # after that check, so a refused remove prints only its error
    removed: list[str] = []

    def change(current: settings_module.Settings) -> settings_module.Settings:
        removed[:] = listed(current)  # again under the lock, since another command may have changed the list
        for name in removed:
            current = settings_module.with_repository(current, name, present=False)
        return current

    settings_module.update(state, change)
    key, failed = settings_module.digest_key(state), 0
    for name in removed:
        rewritten, refused, superseded = forget_repository(state, key, name)
        if superseded:
            failed = _added_again(name)
            continue
        print(f"removed {name}; saved days rewritten: {rewritten}")
        failed = _refused_days(refused) or failed
    return failed


def _added_again(name: str) -> int:
    """The exit status 1, and an error, when another command put ``name`` back on the open list meanwhile."""
    print(f"error: {name} was added to the open list again before the saved days were rewritten; "
          "they still name it", file=sys.stderr)
    return 1


def _refused_days(refused: list[str]) -> int:
    """The exit status after a rewrite of the saved days: 1, and an error that names them, when some were refused."""
    if refused:
        print("error: these saved days or their temporary copies could not be rewritten or deleted and may "
              "still name it: " + ", ".join(refused), file=sys.stderr)
    return 1 if refused else 0


def _open_repo(state: Path, arguments) -> int:
    if arguments.action == "list":
        for repo in settings_module.load(state).open_repositories:
            print(repo)
        return 0
    if arguments.action == "remove":
        names = _removed(arguments.repo)
        if not names:
            raise SettingsError(REPOSITORY_FORM)
        return _remove(state, names)
    repo = _added(arguments.repo)
    if repo is None:
        raise SettingsError(REPOSITORY_FORM)
    _note_write(state)
    settings_module.update(state, lambda s: settings_module.with_repository(s, repo, present=True))
    print("added " + repo)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.daymap", description=__doc__.splitlines()[0])
    parser.add_argument("--state", type=Path, help="the service state directory (default: this installation's)")
    commands = parser.add_subparsers(dest="command", required=True)
    threads = commands.add_parser("threads", help="list the day's threads")
    threads.add_argument("--day", help="YYYY-MM-DD; default: the current day")
    threads.add_argument("--json", action="store_true")
    commands.add_parser("scan", help="save the current day and fill in the days since the newest saved one, "
                                     "when it ended at most 7 days before, days the day map was disabled included")
    backfill = commands.add_parser("backfill", help="save the last N days, the current one included, and fill in the "
                                                    "days since the newest saved one before them, when it ended at "
                                                    "most 7 days before, days the day map was disabled included")
    backfill.add_argument("--days", type=int, required=True, help="1 to 30")
    report = commands.add_parser("coverage", help="compare the saved days with a second count of the transcripts")
    report.add_argument("--days", type=int, default=1, help="1 to 30 (default 1)")
    report.add_argument("--json", action="store_true")
    commands.add_parser("status", help="show the settings")
    enable = commands.add_parser("enable", help="enable the day map and save the time zone name")
    enable.add_argument("--timezone", help="an IANA zone name such as Europe/Madrid")
    commands.add_parser("disable", help="disable the day map")
    repo = commands.add_parser("open-repo", help="manage the repositories shown by name")
    repo_actions = repo.add_subparsers(dest="action", required=True)
    for action in ("add", "remove"):
        repo_actions.add_parser(action).add_argument("repo")
    repo_actions.add_parser("list")
    arguments = parser.parse_args(argv)
    try:
        state = _state(arguments.state)
        if arguments.command == "threads":
            return _threads(state, arguments)
        if arguments.command == "scan":
            return _scan(state, 1)
        if arguments.command == "backfill":
            return _scan(state, arguments.days)
        if arguments.command == "coverage":
            return _coverage(state, arguments)
        if arguments.command == "status":
            return _status(state)
        if arguments.command == "open-repo":
            return _open_repo(state, arguments)
        _note_write(state)
        if arguments.command == "enable":
            saved = settings_module.update(state, lambda s: settings_module.enable(s, arguments.timezone))
            print(f"enabled, time zone {saved.timezone}")
        else:
            settings_module.update(state, lambda s: settings_module.replace_enabled(s, False))
            print("disabled")
        return 0
    except SettingsError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        # The message of an OSError holds a path, which may name a project; only its kind is shown.
        print(f"error: a file or directory could not be read or written ({type(error).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
