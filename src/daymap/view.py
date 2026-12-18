"""The day view (#918): one saved day of the day map as data and as text.

``build(day, now)`` returns the day as data: the header with the age of the last scan, the sections,
every thread of the day, the links between threads, the counts and the gaps. ``render(view, budget)``
makes the text the ``day_view`` tool returns and ``render_thread`` one thread's whole record with its
links (``thread_links``); the day map's web page is to use ``build`` as well.

The view only reads saved files, through the existing readers: the settings (``settings.load``), the
day (``store.load_days``), the service's last scan (``loop.read_status``) and, for a day that still names
a repository taken off the open list, the digest key (``_unlisted_hidden``). It starts no scan and
writes or repairs no file; the only file it can create is the readers' empty lock file, ``daymap/.lock``,
when it was deleted by hand. Links are computed when read and never saved.

Every failure is a ``ViewError`` whose code has a fixed message (``MESSAGES``): the text of the
exception behind it is dropped, never returned or logged, since a transcript's path names a folder.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from itertools import accumulate
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from . import records, settings as settings_module, store
from .loop import read_status
from .scan import MAX_DAYS
from .settings import SettingsError

DEFAULT_BUDGET = 4_000
MIN_BUDGET = 1_000
MAX_BUDGET = 8_000
#: Waiting threads listed; the rest are counted by age (``AGES``).
WAITING_LISTED = 12
#: ``(label, largest age in days)`` of the buckets that count the waiting threads past the list. An
#: age is the number of days from the day of a thread's latest activity to the viewed day.
AGES = (("1 day", 1), ("2 to 3 days", 3), ("4 to 7 days", None))
SECTIONS = (("waiting", "waiting for you"), ("blocked", "blocked"), ("working", "working"),
            ("other", "other threads of the day"), ("carried", "carried over"))
#: Over budget, the last lines of a section go first, the sections in this order.
DROP_ORDER = ("carried", "other", "working", "blocked", "waiting")
#: The sections whose lines add the app id.
WITH_APP = ("waiting", "blocked", "working")
WAITING = store.WAITING
WORKING = ("working", "waiting")
#: A thread that was never prompted is listed only with one of these statuses.
UNPROMPTED_LISTED = WAITING + ("blocked",)
ID_CHARS = 8
DIGEST_CHARS = 4
#: What a line names of each kind of link, and of its pull requests, before it counts the rest.
LINE_LINKS = 3
LINE_PRS = 3
PLACE_CHARS = 60
#: A thread's own view gives every item of a list field (pull requests, models, senders) while the budget
#: holds them with the links' header and count; otherwise this many, then one, each with a count of the rest.
RECORD_ITEMS = (3, 1)
PREFIX = re.compile(r"[0-9a-f][0-9a-f-]{7,35}")
CLIENTS = "only Claude Code on this machine"
#: What ``cmd.exe`` reads outside double quotes as a command separator, a redirection, a group or, for the
#: command's name, a delimiter.
CMD_OPERATORS = "&|<>^(),;="
#: What ``cmd.exe`` expands even between double quotes: ``%NAME%``, and ``!NAME!`` with delayed expansion on.
CMD_EXPANSION = "%!"

MESSAGES = {
    "invalid_day": "day takes a date as YYYY-MM-DD.",
    "invalid_budget": "budget takes a whole number of characters from 1000 to 8000.",
    "unknown_thread": ("No thread of this day has that name. Name one by claude:<uuid>, local_<uuid> or at "
                       "least 8 characters of its session id, and pass day for a thread of another day."),
    "ambiguous_thread": ("More than one thread of this day has that name. Give more characters of its session "
                         "id, or its claude:<uuid>."),
    "not_saved": ("This day has no saved file. While the day map is enabled the service saves the current day "
                  "every five minutes; python -m src.daymap backfill --days N saves the last N days."),
    "unreadable_settings": "The day map's settings could not be read; python -m src.daymap status shows why.",
    "unknown_zone": ("The day map's saved time zone is not known on this machine; on Windows install the tzdata "
                     "package."),
    "unreadable_day": ("This day's saved file could not be read or does not have the saved form; the day map "
                       "leaves such a file as it is."),
    "internal": "The day view failed.",
}
DISABLED = ("The day map is disabled. Enabling it lets the service read this machine's Claude Code transcripts "
            "every five minutes and save each day's threads. With the user's consent, run command in directory.")
#: ``DISABLED`` when no service is installed with the state directory (it holds no ``service.json``): nothing
#: there scans by itself, so only the day-map commands save days.
DISABLED_NO_SERVICE = ("The day map is disabled, and no service is installed with this state directory, so "
                       "enabling it saves no day by itself: python -m src.daymap scan then saves the current day "
                       "from this machine's Claude Code transcripts. With the user's consent, run command in "
                       "directory.")
#: Added to the disabled message when this machine has no time zone name, which ``enable`` needs.
NEEDS_ZONE = (" This machine has no time zone name: add --timezone and an IANA zone name, such as Europe/Madrid, "
              "to command; on Windows install the tzdata package in the installation's environment first.")
#: The ``unreadable_day`` message for a day that names a repository no longer on the open list when the
#: digest key that would hide it cannot be read.
UNLISTED_WITHOUT_KEY = ("This day still names a repository that is no longer on the open list, and the day map's "
                        "digest key could not be read to hide it. python -m src.daymap open-repo remove with that "
                        "repository rewrites the saved days; when daymap/key in the state directory is there but "
                        "damaged or not a regular file, that command refuses until the file is repaired. An empty "
                        "file (zero bytes) counts as none: the command then creates a new key, as it does when the "
                        "file is deleted, so the digests saved before no longer match those of later days.")
#: ``command_note`` on Windows when an argument or the directory holds one of ``CMD_EXPANSION``, where
#: ``command`` is null.
NO_WINDOWS_COMMAND = ("An argument or the directory holds % or !, which cmd.exe expands even between double "
                      "quotes, so command is null: run argv as an argument list in directory instead, with any "
                      "arguments the message adds to command appended to it.")
#: The ``not_saved`` message when no service is installed with the state directory.
NOT_SAVED_NO_SERVICE = ("This day has no saved file, and no service is installed with this state directory to save "
                        "days by itself; python -m src.daymap scan saves the current day and backfill --days N the "
                        "last N days.")
LINK_WORDS = {"started_by": "started by", "started": "started", "continues": "continues",
              "continued_by": "continued by", "same_pr": "same pull request", "messages_from": "messages from",
              "messages_to": "messages to"}


class ViewError(Exception):
    """A view that cannot be made; ``code`` names its fixed message in ``MESSAGES``, or ``message`` is
    another fixed message of this module for the same code."""

    def __init__(self, code: str, day: date | None = None, extra: dict | None = None, message: str | None = None):
        super().__init__(code)
        self.code, self.day, self.extra, self.message = code, day, extra or {}, message

    def payload(self) -> dict:
        value = {"status": "error", "code": self.code, "message": self.message or MESSAGES[self.code]}
        if self.day is not None:
            value["day"] = self.day.isoformat()
        return {**value, **self.extra}


class Disabled(Exception):
    """The day map is disabled: no day is shown, and nothing is read past the settings."""


def service_state() -> Path:
    """The service's state directory, where its scan saves the days (``state_dir``)."""
    from src.daemon.state import state_dir
    return Path(state_dir())


def service_installed(state: Path) -> bool:
    """Whether a service is installed with ``state``: its ``service.json`` is there. Without one nothing
    scans that directory by itself (a server started on its own resolves the default directory, which
    the service may not use). It says installed, not running: a stopped service still has the file."""
    try:
        return (Path(state) / "service.json").is_file()
    except OSError:
        return False


def machine_zone_name() -> str | None:
    """The machine's time zone name, the one ``settings.enable`` saves without ``--timezone``; None when
    only a fixed offset is found (Windows, and any machine without ``TZ`` or ``/etc/localtime``), where
    ``enable`` asks for ``--timezone``."""
    from src.schedules.tick import local_zone
    return getattr(local_zone(), "key", None) or None


def daymap_argv(state: Path, *command: str) -> list:
    """A day-map command for ``state`` with the running interpreter, as an argument list."""
    return [sys.executable, "-m", "src.daymap", "--state", str(state), *command]


def windows_command(argv: list) -> str | None:
    """``argv`` as one command line for ``cmd.exe``: each argument as ``subprocess.list2cmdline`` quotes it
    by the C runtime's rules, and between double quotes also when it holds one of ``CMD_OPERATORS``, which
    ``cmd.exe`` reads as a separator, a redirection or a delimiter outside them (``list2cmdline`` quotes only
    for a space or a tab). None when an argument holds one of ``CMD_EXPANSION``: ``cmd.exe`` expands
    ``%NAME%``, and ``!NAME!`` with delayed expansion on, even between quotes, and no quoting stops it, so
    such a line could name another directory than ``argv``. A Windows path cannot hold ``"``, which would end
    ``cmd.exe``'s quoting early."""
    if any(character in arg for arg in argv for character in CMD_EXPANSION):
        return None
    return " ".join(_quoted(arg) if any(character in arg for character in CMD_OPERATORS)
                    else subprocess.list2cmdline([arg]) for arg in argv)


def _quoted(arg: str) -> str:
    """``arg`` between double quotes by the C runtime's rules, as ``subprocess.list2cmdline`` quotes an
    argument with a space: a quote is escaped, and the backslashes before it or the closing quote doubled."""
    text, slashes = ['"'], 0
    for character in arg:
        if character == "\\":
            slashes += 1
            continue
        text.append("\\" * (2 * slashes + 1) + '"' if character == '"' else "\\" * slashes + character)
        slashes = 0
    return "".join(text) + "\\" * (2 * slashes) + '"'


def command_fields(state: Path, *command: str) -> dict:
    """``command`` quoted for this platform's shell, ``cmd.exe`` on Windows (``windows_command``) and
    ``sh`` elsewhere, ``argv`` for a client that quotes for its own shell, and ``directory``, the source
    tree the server runs from, where ``python -m src.daymap`` resolves. On Windows an argument or a
    ``directory`` that ``cmd.exe`` would expand makes ``command`` null and adds ``command_note``, which says
    to run ``argv``: a client changes into ``directory`` with ``cmd.exe`` too."""
    from src.runtime_paths import runtime_root
    argv, directory = daymap_argv(state, *command), str(runtime_root())
    if os.name != "nt":
        line = shlex.join(argv)
    else:
        line = None if any(character in directory for character in CMD_EXPANSION) else windows_command(argv)
    fields = {"command": line, "argv": argv, "directory": directory}
    return fields if line is not None else {**fields, "command_note": NO_WINDOWS_COMMAND}


def disabled(state: Path) -> dict:
    """The answer while the day map is disabled, with the command that enables it and where to run it:
    ``service`` says whether a service is installed with the state directory, ``timezone_required``
    whether the command needs ``--timezone`` on this machine."""
    service = service_installed(state)
    zone = machine_zone_name() is not None
    message = (DISABLED if service else DISABLED_NO_SERVICE) + ("" if zone else NEEDS_ZONE)
    return {"status": "disabled", "message": message, "service": service, "timezone_required": not zone,
            **command_fields(state, "enable")}


def parse_day(value) -> date | None:
    """The date of ``YYYY-MM-DD``, None for no day (today); ``invalid_day`` for anything else."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    day = store._parse_day(value.strip()) if isinstance(value, str) else None
    if day is None:
        raise ViewError("invalid_day")
    return day


def parse_budget(value) -> int:
    """The budget in characters: ``DEFAULT_BUDGET`` for none, a whole number taken into the range."""
    if value is None:
        return DEFAULT_BUDGET
    if isinstance(value, bool) or not isinstance(value, int):
        raise ViewError("invalid_budget")
    return _clamp(value)


def _clamp(budget: int) -> int:
    return max(MIN_BUDGET, min(budget, MAX_BUDGET))


def answer(day=None, thread=None, budget=None, *, now: datetime | None = None, state: Path | None = None) -> dict:
    """The ``day_view`` tool's object: ``{status: ok, day, view}``, the disabled answer, or
    ``{status: error, code, message}`` with the code's fixed message (and the day, once known).

    ``thread`` names one thread, whose whole record with its links is the view; without it the
    view is the day."""
    state = Path(state) if state is not None else service_state()
    try:
        size = parse_budget(budget)
        wanted = parse_day(day)
        name = None if thread is None else str(thread).strip() or None
        view = build(wanted, now or datetime.now(timezone.utc), state=state)
        text = render(view, size) if name is None else render_thread(view, name, size)
    except Disabled:
        return disabled(state)
    except ViewError as error:
        return error.payload()
    return {"status": "ok", "day": view["day"], "view": text}


# -- the day as data ----------------------------------------------------------------------------


def build(day: date | None, now: datetime, *, state: Path | None = None) -> dict:
    """The saved ``day`` (today, by the day map's own day, when None) as data at the aware time ``now``.

    Raises ``Disabled`` while the day map is disabled, and ``ViewError`` for settings or a day file that
    cannot be read, a zone this machine does not know, a day without a saved file, or a day that names a
    repository taken off the open list while the digest key cannot be read."""
    state = Path(state) if state is not None else service_state()
    try:
        current = settings_module.load(state)
    except (SettingsError, OSError):
        raise ViewError("unreadable_settings", extra=command_fields(state, "status")) from None
    if not current.enabled:
        raise Disabled()
    try:
        today = current.day_of(now)
    except SettingsError:
        raise ViewError("unknown_zone") from None
    day = day or today
    try:
        saved = store.load_days(state, [day]).get(day)
    except (SettingsError, OSError):
        raise ViewError("unreadable_day", day) from None
    if saved is None:
        back = (today - day).days + 1  # backfill saves the last N days, today included
        since = current.enabled_day()
        # A day before the last enable was left unsaved on purpose (#917): saving it needs the user's word.
        offered = 1 <= back <= MAX_DAYS and (since is None or day >= since)
        service = service_installed(state)
        fields = command_fields(state, "backfill", "--days", str(back)) if offered else {}
        raise ViewError("not_saved", day, {**fields, "service": service}, None if service else NOT_SAVED_NO_SERVICE)
    return _view(_unlisted_hidden(saved, current, state, day), current, day, today, now, read_status(state))


def _unlisted_hidden(saved: dict, current: settings_module.Settings, state: Path, day: date) -> dict:
    """``saved`` with each repository that is no longer on the open list replaced by its digest, as the next
    save writes it (``store._privatized``): an ``open-repo remove`` interrupted after the list changed
    leaves days that still name the repository. The key is read as saved and never created, unlike
    ``settings.digest_key``; without a readable key such a day is not shown."""
    listed = current.open_repositories
    if all(place is None or place["class"] != "open" or place["repo"] in listed
           for record in saved["records"] for place in (record["workspace"], *record["prs"])):
        return saved
    try:
        with settings_module._reading(state) as present:
            path = settings_module.directory(state) / settings_module.KEY_FILE
            key = settings_module._key_from(settings_module._read_bytes(path)) if present else None
    except (SettingsError, OSError):
        key = None
    if key is None:
        raise ViewError("unreadable_day", day, message=UNLISTED_WITHOUT_KEY)
    return {**saved, "records": [store._privatized(record, listed, key) for record in saved["records"]]}


def _view(saved: dict, current: settings_module.Settings, day: date, today: date, now: datetime,
          service: dict | None) -> dict:
    threads = {record["thread"]: record for record in saved["records"]}
    shown_on = _shown_on(threads)
    apps = _apps(threads, shown_on)
    same_pr = _pr_groups(threads)
    groups: dict = {}
    for thread in sorted(threads, key=lambda t: (_activity(threads[t]), t)):  # oldest first in a group
        groups.setdefault(shown_on[thread], []).append(threads[thread])
    total = (sum(record["out_tokens"] for record in threads.values()) + saved["scheduled"]["out_tokens"]
             + saved["headless"]["out_tokens"])
    lines = [_line(threads[head], group, total, current, day, now) for head, group in groups.items()]
    pr_heads = {name: list(dict.fromkeys(shown_on[thread] for thread in members)) for name, members in same_pr.items()}
    unions: dict = {}
    for line in lines:
        line["same_pr"] = _same_pr(threads, pr_heads, line, unions)
    lines.sort(key=lambda line: line["thread"])
    lines.sort(key=lambda line: line["activity"], reverse=True)  # most recent activity first
    sections: dict = {key: [] for key, _ in SECTIONS}
    ready = unprompted = 0
    for line in lines:
        place = _section(line)
        if place in sections:
            sections[place].append(line)
        elif place == "ready_to_close":
            ready += 1
        elif place == "never_prompted":
            unprompted += 1
    rest = sections["waiting"][WAITING_LISTED:]
    del sections["waiting"][WAITING_LISTED:]
    by_age = {label: 0 for label, _ in AGES}
    for line in rest:
        by_age[_age_label(line["age"])] += 1
    return {
        "day": day.isoformat(),
        "header": {
            "day": day.isoformat(), "today": day == today, "timezone": current.timezone,
            "day_start_hour": current.day_start_hour, "start": saved["start"], "end": saved["end"],
            # The day keeps the bounds it was saved with when the zone or the start hour changes later.
            "starts": _start_clock(saved["start"], current, day),
            "rebounded": (store.moment(saved["start"]), store.moment(saved["end"])) != current.bounds(day),
            "scanned": saved["scanned"], "scan_age": _seconds(now, saved["scanned"]),
            "service": None if service is None else {**service, "age": _seconds(now, service["at"])},
        },
        "sections": sections,
        "threads": threads,
        "shown_on": shown_on,
        "apps": apps,
        "links": _links(threads, apps),
        "same_pr": same_pr,
        "pr_heads": pr_heads,
        "counts": {
            "waiting_by_age": by_age, "ready_to_close": ready, "never_prompted": unprompted, "out_tokens": total,
            **{name: {**saved[name], "share": saved[name]["out_tokens"] / total if total else 0.0}
               for name in store.BUCKETS},
        },
        "gaps": {"clients": CLIENTS, "unreadable": saved["unreadable"],
                 "without_status": sum(1 for key in sections for line in sections[key] if line["status"] is None)},
    }


def _activity(record: dict) -> str:
    """The later of ``last`` and ``status_at``: a carried thread whose title changed in the day is recent."""
    return max(record["last"], record["status_at"] or record["last"])


def _seconds(now: datetime, text: str) -> int:
    return max(0, int((now - store.moment(text)).total_seconds()))


def _days_before(day: date, text: str, current: settings_module.Settings) -> int:
    return max(0, (day - current.day_of(store.moment(text))).days)


def _age_label(age: int) -> str:
    for label, largest in AGES:
        if largest is None or age <= largest:
            return label
    return AGES[-1][0]


def _shown_on(threads: dict) -> dict:
    """Each thread's line: its own, or that of the thread of the day that continues it, followed to the
    end of the chain. When two continue one thread, the one with the latest activity shows it; a cycle,
    which no transcript should make (a thread that continues itself included), folds nothing."""
    continuer = {}
    for thread in sorted(threads, key=lambda t: (_activity(threads[t]), t)):
        target = threads[thread]["continues"]
        if target in threads:
            continuer[target] = thread
    # A thread continues one thread at most and has one continuer at most, so a walk either ends where
    # nobody continues the thread or comes back to its start, on a cycle, and every thread it passes ends
    # where it does. A walk stops at the first thread already placed, so all the chains cost one pass.
    shown: dict = {}
    for thread in threads:
        if thread in shown:
            continue
        path, current = [thread], thread
        while current in continuer and continuer[current] != thread and continuer[current] not in shown:
            current = continuer[current]
            path.append(current)
        if current not in continuer:
            end = current
        elif continuer[current] == thread:
            end = None  # back at the start: each thread of the cycle keeps its own line
        else:
            end = shown[continuer[current]]
        for member in path:
            shown[member] = member if end is None else end
    return shown


def _apps(threads: dict, shown_on: dict) -> dict:
    """App id -> the thread it names: the one thread of the day with it, or, when several have it (threads
    that continue one desktop session), the only one of them shown on a line of its own; None when no
    single thread is."""
    found: dict = {}
    for thread, record in sorted(threads.items()):
        if record["app"] is not None:
            found.setdefault(record["app"], []).append(thread)
    apps = {}
    for app, matches in found.items():
        heads = matches if len(matches) == 1 else [thread for thread in matches if shown_on[thread] == thread]
        apps[app] = heads[0] if len(heads) == 1 else None
    return apps


def _place_key(place: dict) -> tuple:
    return place["class"], place.get("repo") or place.get("digest")


def _pr_name(pr: dict) -> str:
    """A pull request by its open repository or full private digest, and its number."""
    where = pr["repo"] if pr["class"] == "open" else f"private:{pr['digest']}"
    return f"{where}#{pr['number']}"


def _links(threads: dict, apps: dict) -> dict:
    """Thread -> its direct links in both directions, computed when read: started by and started, continues
    and continued by, and messages from and to with their count. A sender is found by its app id, and stays
    that app id when no thread of the day has it alone. The same pull request is kept by pull request
    (``_pr_groups``), so one that n threads share costs n entries, not n²; ``thread_links`` adds it."""
    links: dict = {thread: [] for thread in threads}
    for thread, record in sorted(threads.items()):
        for kind, back in (("started_by", "started"), ("continues", "continued_by")):
            other = record[kind]
            if other is not None:
                links[thread].append({"kind": kind, "thread": other})
                if other in links:
                    links[other].append({"kind": back, "thread": thread})
        for app, count in record["messages_from"].items():
            sender = apps.get(app) or app
            links[thread].append({"kind": "messages_from", "thread": sender, "count": count})
            if sender in links:
                links[sender].append({"kind": "messages_to", "thread": thread, "count": count})
    return links


def _pr_names(record: dict) -> list:
    """The record's pull requests by name, each once, sorted."""
    return sorted({_pr_name(pr) for pr in record["prs"]})


def _pr_groups(threads: dict) -> dict:
    """Pull request name -> the threads of the day on it, each once, sorted."""
    groups: dict = {}
    for thread, record in sorted(threads.items()):
        for name in _pr_names(record):
            groups.setdefault(name, []).append(thread)
    return groups


def thread_links(view: dict, thread: str) -> list:
    """A thread's links: its direct ones, then one for each other thread on each of its pull requests, by
    pull request name."""
    same = [{"kind": "same_pr", "thread": other, "pr": name} for name in _pr_names(view["threads"][thread])
            for other in view["same_pr"][name] if other != thread]
    return view["links"][thread] + same


def _clock(text: str, current: settings_module.Settings, day: date) -> str:
    """``HH:MM`` in the saved zone, with ``MM-DD`` before it when the time is not in ``day``."""
    moment = store.moment(text)
    local = moment.astimezone(current.zone())
    clock = f"{local.hour:02d}:{local.minute:02d}"
    return clock if current.day_of(moment) == day else f"{local.month:02d}-{local.day:02d} {clock}"


def _start_clock(text: str, current: settings_module.Settings, day: date) -> str:
    """Where a saved day's start lies in the saved zone: ``HH:MM``, with ``MM-DD`` before it when that is
    another date, as after a change to a zone further west."""
    local = store.moment(text).astimezone(current.zone())
    clock = f"{local.hour:02d}:{local.minute:02d}"
    return clock if local.date() == day else f"{local.month:02d}-{local.day:02d} {clock}"


def _line(head: dict, group: list, total: int, current: settings_module.Settings, day: date,
          now: datetime) -> dict:
    """The line of ``head``, with the day's numbers of the threads it continues (``group``) added up."""
    firsts = [record["first"] for record in group if record["first"] is not None]
    first, last = (min(firsts) if firsts else None), max(record["last"] for record in group)
    activity = max(_activity(record) for record in group)
    prs: dict = {}
    for record in group:
        for pr in record["prs"]:
            prs.setdefault(_pr_name(pr), pr)
    tokens = sum(record["out_tokens"] for record in group)
    # The status of the thread most recently active on the line: normally the continuer, which a /clear or
    # a resume starts later, but a carried continuer of a thread active in the day is older than it.
    latest = max(group, key=lambda record: (_activity(record), record["thread"]))
    return {
        "thread": head["thread"], "status": latest["status"], "status_at": latest["status_at"], "app": head["app"],
        "workspace": head["workspace"], "prompted": any(record["prompted"] for record in group),
        "prs": [prs[name] for name in sorted(prs)],
        "prompts": sum(record["prompts"] for record in group),
        "responses": sum(record["responses"] for record in group),
        "out_tokens": tokens, "share": tokens / total if total else 0.0,
        "first": first, "last": last, "activity": activity,
        "clock": {"first": _clock(first, current, day) if first else None, "last": _clock(last, current, day)},
        "since_last": _seconds(now, last),
        "age": _days_before(day, activity, current), "idle": _days_before(day, last, current),
        "continues": [record["thread"] for record in group if record is not head],
    }


def _section(line: dict) -> str | None:
    """The section of a line, ``ready_to_close`` or ``never_prompted`` (counted only), or None for a
    carried ``closed`` thread, which the view leaves out."""
    status = line["status"]
    if not line["prompted"] and status not in UNPROMPTED_LISTED:
        return "never_prompted"
    if status in WAITING:
        return "waiting"
    if status == "blocked":
        return "blocked"
    if status in WORKING:
        return "working"
    if status == "ready_to_close":
        return "ready_to_close"
    if line["first"] is not None:
        return "other"
    return None if status == "closed" else "carried"


def find(view: dict, name: str) -> str:
    """The thread of the day that ``name`` names: ``claude:<uuid>``, ``local_<uuid>`` or a unique prefix of
    at least 8 characters of its session id; ``unknown_thread`` or ``ambiguous_thread`` otherwise."""
    day = date.fromisoformat(view["day"])
    text = name.strip().lower() if isinstance(name, str) else ""
    threads = view["threads"]
    if records.THREAD.fullmatch(text):
        found = [text] if text in threads else []
    elif records.APP.fullmatch(text):
        if text in view["apps"] and view["apps"][text] is None:
            raise ViewError("ambiguous_thread", day)
        found = [view["apps"][text]] if text in view["apps"] else []
    elif PREFIX.fullmatch(text):
        found = [thread for thread in sorted(threads) if thread[len("claude:"):].startswith(text)]
    else:
        found = []
    if not found:
        raise ViewError("unknown_thread", day)
    if len(found) > 1:
        raise ViewError("ambiguous_thread", day)
    return found[0]


# -- the text -----------------------------------------------------------------------------------


def render(view: dict, budget: int = DEFAULT_BUDGET) -> str:
    """The day as text within ``budget`` characters (``MIN_BUDGET`` to ``MAX_BUDGET``, the nearest bound for
    a number outside them).

    The header, the section titles, the count of the waiting threads past the list and the closing lines
    always stay. Over budget, the last lines of a section go, the sections in ``DROP_ORDER``, and a
    section's title says how many it lost."""
    budget = _clamp(budget)
    counts = view["counts"]
    rest = sum(counts["waiting_by_age"].values())
    blocks = []
    for key, title in SECTIONS:
        lines = view["sections"][key]
        if not lines and key != "waiting":
            continue
        body = [_line_text(view, line, key) for line in lines]
        after = [_rest_text(counts["waiting_by_age"], rest)] if key == "waiting" and rest else []
        blocks.append((key, title, len(lines) + (rest if key == "waiting" else 0), body, after))
    top = [_header_text(view["header"])]
    bottom = [f"ready to close: {counts['ready_to_close']}",
              " · ".join(f"{name} sessions: {counts[name]['sessions']}, {_percent(counts[name]['share'])} of output"
                         for name in store.BUCKETS),
              f"gaps: {view['gaps']['clients']} · unreadable files: {view['gaps']['unreadable']} · threads "
              f"without a status: {view['gaps']['without_status']}"]
    kept = {key: len(body) for key, _, _, body, _ in blocks}
    sizes = {key: list(accumulate((len(line) + 1 for line in body), initial=0)) for key, _, _, body, _ in blocks}
    fixed = sum(len(line) + 1 for line in top + bottom) - 1
    for _, _, _, _, after in blocks:
        fixed += sum(len(line) + 1 for line in after)

    def size() -> int:
        return fixed + sum(len(_title(title, total, len(body) - kept[key])) + 1 + sizes[key][kept[key]]
                           for key, title, total, body, _ in blocks)

    for key in DROP_ORDER:
        while kept.get(key) and size() > budget:
            kept[key] -= 1
    shown = list(top)
    for key, title, total, body, after in blocks:
        shown += [_title(title, total, len(body) - kept[key])] + body[:kept[key]] + after
    text = "\n".join(shown + bottom)
    return text if len(text) <= budget else text[:budget - 1] + "…"


def render_thread(view: dict, name: str, budget: int = DEFAULT_BUDGET) -> str:
    """One thread's whole record and its links in both directions, within ``budget``: the day's header
    (how old the last scan is), a title with the line that shows the thread and its number of links,
    every field as saved, then the links. Over budget the lists of the fields are shortened first, to
    each limit of ``RECORD_ITEMS`` in turn with a count of the rest, until they leave room for the
    links' header and count; then the last links go and the view counts them. Fields too long even then
    are cut before the links' header."""
    budget = _clamp(budget)
    thread = find(view, name)
    record, head = view["threads"][thread], view["shown_on"][thread]
    links = [_link_text(view, link) for link in thread_links(view, thread)]
    title = (f"thread {thread} of {view['day']}" + ("" if head == thread else f", shown on the line of {head}")
             + f" · {_plural(len(links), 'link')}")
    top = [_header_text(view["header"]), title]

    def shown(fields: list, kept: int) -> list:
        if not links:
            return top + fields + ["links: none"]
        more = len(links) - kept
        return top + fields + ["links:"] + links[:kept] + ([f"- … {more} more links"] if more else [])

    for limit in (None, *RECORD_ITEMS):
        fields = [f"{field}: {_field_text(record[field], limit)}" for field in records.FIELDS if field != "thread"]
        if len("\n".join(shown(fields, 0))) <= budget:
            break
    # The length of shown(fields, kept) from the lengths of the links, so a thread with many links costs one
    # pass over them, not one join per link dropped.
    base = len("\n".join(top + fields + ["links:"]))
    sizes = list(accumulate((len(link) + 1 for link in links), initial=0))

    def length(kept: int) -> int:
        more = len(links) - kept
        return base + sizes[kept] + (len(f"- … {more} more links") + 1 if more else 0)

    kept = len(links)
    while kept and length(kept) > budget:
        kept -= 1
    text = "\n".join(shown(fields, kept))
    if len(text) <= budget:
        return text
    # Even one item of each list leaves no room: the fields are cut, never the links' header and count.
    tail = "\n".join(shown([], kept)[len(top):])
    return "\n".join(top + fields)[:max(budget - len(tail) - 2, 0)] + "…\n" + tail


def _field_text(value, limit: int | None = None) -> str:
    """A record's value; with ``limit``, a list or a map past that many items shortened with a count of the rest."""
    if limit is not None and isinstance(value, dict) and "class" not in value and len(value) > limit:
        return f"{_value(dict(list(value.items())[:limit]))} +{len(value) - limit} more"
    if limit is not None and isinstance(value, list) and len(value) > limit:
        return f"{_value(value[:limit])} +{len(value) - limit} more"
    return _value(value)


def _header_text(header: dict) -> str:
    """The day, the zone and where the saved day starts in it, and how old the last scan is."""
    text = (f"day {header['day']}" + (" (today)" if header["today"] else "")
            + f" · {header['timezone'] or 'the machine zone'}, the day starts at {header['starts']}"
            + (" as saved, before a change of zone or start hour" if header["rebounded"] else "")
            + f" · last scan {_ago(header['scan_age'])}")
    service = header["service"]
    if service is not None and service["error"]:
        text += f" · the service's last scan failed {_ago(service['age'])}: {service['error']}"
    return text


def _title(title: str, total: int, missing: int) -> str:
    return f"{title} ({total}, {missing} over budget)" if missing else f"{title} ({total})"


def _rest_text(by_age: dict, rest: int) -> str:
    return f"- … {rest} more by age: " + ", ".join(f"{label} {count}" for label, count in by_age.items())


def _line_text(view: dict, line: dict, key: str) -> str:
    head = [line["status"] or "no status", _short(line["thread"]), _place(line["workspace"])] + _pr_texts(line)
    parts = [" ".join(head), _plural(line["prompts"], "prompt")]
    clock = line["clock"]
    parts.append(f"{clock['first']}-{clock['last']}" if clock["first"] else f"last {clock['last']}")
    parts.append(f"{_percent(line['share'])} of output")
    if key == "working":
        parts.append(f"last activity {_ago(line['since_last'])}")
    if key == "carried":
        parts.append(f"idle {_plural(line['idle'], 'day')}")
    parts += _line_links(view, line)
    if key in WITH_APP and line["app"]:
        parts.append(f"app {line['app']}")
    return "- " + " · ".join(parts)


def _line_links(view: dict, line: dict) -> list:
    """A line's links, each thread named by the line that shows it: started by, continues (the threads the
    line adds up first), same pull request, and messages from with their count."""
    shown_on, mine = view["shown_on"], {line["thread"], *line["continues"]}
    found: dict = {"started by": [], "continues": list(line["continues"]), "same PR as": []}
    messages: dict = {}
    for member in sorted(mine):
        for link in view["links"][member]:
            other = shown_on.get(link["thread"], link["thread"])
            if other == line["thread"]:
                continue
            if link["kind"] == "messages_from":
                messages[other] = messages.get(other, 0) + link["count"]
                continue
            label = {"started_by": "started by", "continues": "continues"}.get(link["kind"])
            if label is not None and other not in found[label]:
                found[label].append(other)
    found["same PR as"], same = line["same_pr"]["first"], line["same_pr"]["count"]
    texts = [f"{label} {_names(values, same if label == 'same PR as' else None)}"
             for label, values in found.items() if values]
    if messages:
        senders = sorted(messages.items())
        named = ", ".join(f"{_short(sender)} ({count})" for sender, count in senders[:LINE_LINKS])
        texts.append(f"messages from {named}" + (f" +{len(senders) - LINE_LINKS}" if len(senders) > LINE_LINKS else ""))
    return texts


def _same_pr(threads: dict, heads: dict, line: dict, unions: dict) -> dict:
    """The first ``LINE_LINKS`` other lines that share a pull request with the threads of ``line``, in the
    order of its threads and of their pull requests' names, and how many other lines do. ``heads`` maps a
    pull request to the lines of its threads; ``unions`` keeps the count of each set of pull requests, so
    lines on the same ones build it once. The line itself is among the lines of each of its pull requests,
    since every thread on it shows on it, so the count is the size of their union minus one."""
    shown = line["thread"]
    names = tuple(dict.fromkeys(name for member in sorted({shown, *line["continues"]})
                                for name in _pr_names(threads[member])))
    first: list = []
    for name in names:
        for head in heads[name]:
            if len(first) == LINE_LINKS:
                break
            if head != shown and head not in first:
                first.append(head)
    if not names:
        return {"first": first, "count": 0}
    if names not in unions:
        unions[names] = len(heads[names[0]]) if len(names) == 1 else len(set().union(*(heads[n] for n in names)))
    return {"first": first, "count": unions[names] - 1}


def _names(values: list, total: int | None = None) -> str:
    """The first ``LINE_LINKS`` names, then how many more of ``total`` (all of ``values`` when None)."""
    more = (len(values) if total is None else total) - LINE_LINKS
    return ", ".join(_short(value) for value in values[:LINE_LINKS]) + (f" +{more}" if more > 0 else "")


def _link_text(view: dict, link: dict) -> str:
    words = LINK_WORDS[link["kind"]]
    text = f"{words} {link['pr']} as {link['thread']}" if link["kind"] == "same_pr" else f"{words} {link['thread']}"
    if "count" in link:
        text += f": {link['count']}"
    if view["apps"].get(link["thread"], "") is None:
        text += " (several threads of this day have this app id)"
    elif link["thread"] not in view["threads"]:
        text += " (not a thread of this day)"
    return "- " + text


def _short(identifier: str) -> str:
    """The first 8 characters of a session id, or of the uuid of an app id after ``local_``."""
    if identifier.startswith("claude:"):
        return identifier[len("claude:"):][:ID_CHARS]
    if identifier.startswith("local_"):
        return "local_" + identifier[len("local_"):][:ID_CHARS]
    return identifier[:ID_CHARS]


def _place(place: dict | None) -> str:
    """The open repository, or ``private:`` with 4 characters of its digest."""
    if place is None:
        return "no workspace"
    if place["class"] == "open":
        repo = place["repo"]
        return repo if len(repo) <= PLACE_CHARS else repo[:PLACE_CHARS - 1] + "…"
    return f"private:{place['digest'][:DIGEST_CHARS]}"


def _pr_texts(line: dict) -> list:
    """The pull requests: ``#N`` in the line's own repository, else with their own place."""
    workspace = line["workspace"]
    shown = [f"#{pr['number']}" if workspace is not None and _place_key(pr) == _place_key(workspace)
             else f"{_place(pr)}#{pr['number']}" for pr in line["prs"][:LINE_PRS]]
    more = len(line["prs"]) - LINE_PRS
    return (["PR " + ", ".join(shown)] if shown else []) + ([f"+{more} PRs"] if more > 0 else [])


def _value(value) -> str:
    """A record's value as text: a place as open with its repository or private with its digest."""
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict) and "class" in value:
        where = f"open {value['repo']}" if value["class"] == "open" else f"private {value['digest']}"
        return where + (f" #{value['number']}" if "number" in value else "")
    if isinstance(value, dict):
        return ", ".join(f"{key}: {count}" for key, count in value.items()) or "none"
    if isinstance(value, list):
        return ", ".join(_value(item) for item in value) or "none"
    return str(value)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _percent(share: float) -> str:
    if share <= 0:
        return "0%"
    return "<1%" if share < 0.005 else f"{round(share * 100)}%"


def _ago(seconds: int) -> str:
    if seconds < 60:
        return "under a minute ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h {minutes % 60} min ago" if minutes % 60 else f"{hours} h ago"
    return f"{hours // 24} days ago"
