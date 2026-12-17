"""The service's own day-map scan (#917): every five minutes on a thread of its own, filling in missed days.

``ScanLoop`` reads the settings at every tick, so ``enable`` and ``disable`` need no restart; while the
day map is disabled a tick opens nothing. A scan starts from the newest saved day, at most
``CATCH_UP_DAYS`` back and never before the day ``enable`` last turned the map on, from that day
when nothing is saved yet, so the first tick after the day changed completes yesterday and a day missed
while the machine slept or the service was off is filled in, but a day the map was disabled stays
unsaved. A tick whose day is more than ``CLOCK_JUMP_DAYS`` after both the newest saved day and the day
the map was enabled scans nothing (``ClockAhead``): a clock set far ahead would otherwise save a day in
the future and prune the saved history before it. Nor does a tick whose day is before the day the map
was enabled (``BeforeEnabled``). A ``Memory`` of the last completed scan keeps a transcript unchanged since then
from being opened.

The loop runs on one daemon thread, never on the service's shared executor, and is not counted in
``io_pending``. ``stop`` (``/admin/drain``) and ``close`` (the lifespan's shutdown, after which it never
starts again) end a running scan within ``STOP_EVERY`` lines or before its save writes anything, and
such a scan saves nothing; a stop that comes while the save writes lets it finish. ``resume``
(``/admin/resume``) runs it again, and ``start`` (readiness) runs it unless a drain came first and no
resume since. No exception leaves the thread, since stderr goes to ``service.log``: an error is logged
and recorded by its class only, never with its message, which may hold a path. The last scan's time,
duration and error class are kept in ``<state dir>/daymap/last-scan.json`` for ``python -m src.daymap
status``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import threading
import time

from src.environments import is_link

from . import records, settings as settings_module, store
from .scan import scan
from .settings import SettingsError
from .transcripts import Memory, Stopped, _git_origin

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 5 * 60
#: The oldest day a tick scans, counted back from today.
CATCH_UP_DAYS = 14
#: A tick scans nothing when today is more than this many days after both the newest saved day and
#: the day the map was last enabled: ``store`` prunes the days ``RETENTION_DAYS`` before the newest one
#: written, so a clock jump of a year would otherwise delete the saved history (#952).
CLOCK_JUMP_DAYS = 30
STATUS_FILE = "last-scan.json"
STATUS_FIELDS = ("at", "seconds", "error")
ERROR_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


class ClockAhead(Exception):
    """Today is more than ``CLOCK_JUMP_DAYS`` after both the newest saved day and the day the map was enabled."""


class BeforeEnabled(Exception):
    """Today is before the day the map was enabled: the zone moved west after ``enable``, or the clock went back."""


def _newest_named_day(state: Path) -> date | None:
    """The date of the newest entry named as a saved day, by its name alone: a link, a directory or
    another entry that is not a regular file counts too, so a tick never scans a range that holds one."""
    with settings_module._reading(state) as present:
        named = store._named(store._folder(state)) if present else []
    return named[-1][0] if named else None


def catch_up_days(state: Path, current: settings_module.Settings, now: datetime) -> int:
    """The number of days the next scan covers: from the newest saved day to today, at most
    ``CATCH_UP_DAYS`` back and never before ``enabled_on``; from ``enabled_on`` when nothing is saved,
    or only today when ``enabled_on`` is unknown too; one, today, when the newest day is not before
    today. ``BeforeEnabled`` when today is before ``enabled_on``, and ``ClockAhead`` when today is more
    than ``CLOCK_JUMP_DAYS`` after both the newest saved day and ``enabled_on``.

    A newest day whose file cannot be read or validated, or whose name a directory or a link holds,
    is left as it is, as ``scan`` leaves an earlier day it cannot read, and the range starts the day
    after it, so the days since are still saved instead of every tick failing on that entry."""
    today, newest, since = current.day_of(now), _newest_named_day(state), current.enabled_day()
    if since is not None and today < since:
        raise BeforeEnabled()
    anchor = max((day for day in (newest, since) if day is not None), default=None)
    if anchor is not None and (today - anchor).days > CLOCK_JUMP_DAYS:
        raise ClockAhead()
    if newest is None:
        first = since if since is not None else today
    else:
        first = newest
        try:
            store.load_days(state, [newest])
        except (SettingsError, OSError):
            first = newest + timedelta(days=1)
        if since is not None:
            first = max(first, since)
    behind = (today - first).days
    return min(max(behind, 0), CATCH_UP_DAYS) + 1


def earliest_day(current: settings_module.Settings, now: datetime) -> date:
    """The oldest day a tick may write: ``CATCH_UP_DAYS`` back, and not before ``enabled_on``."""
    oldest = current.day_of(now) - timedelta(days=CATCH_UP_DAYS)
    since = current.enabled_day()
    return max(oldest, since) if since is not None else oldest


def record_status(state: Path, at: datetime, seconds: float, error: str | None) -> None:
    """Save the last scan's time, duration and error class under the day map's lock."""
    from src.daemon.state import atomic_private
    value = {"at": records.time_text(at), "seconds": round(max(seconds, 0.0), 1), "error": error}
    data = (json.dumps(_valid_status(value), indent=2) + "\n").encode("utf-8")
    with settings_module._locked(state) as folder:
        settings_module._refuse_link(folder / STATUS_FILE)
        atomic_private(folder / STATUS_FILE, data)


def read_status(state: Path) -> dict | None:
    """The last scan's ``{at, seconds, error}``; None before the first scan or when the file is not
    in its closed form or cannot be read (a directory or a link holds its name), since it only informs
    ``status``."""
    try:
        with settings_module._reading(state) as present:
            data = settings_module._read_bytes(settings_module.directory(state) / STATUS_FILE) if present else None
    except (SettingsError, OSError):
        return None
    if data is None or len(data) > settings_module.MAX_FILE_BYTES:
        return None
    try:
        return _valid_status(json.loads(data.decode("utf-8")))
    except (ValueError, RecursionError):
        return None


def _valid_status(value) -> dict:
    """``value`` itself when it has exactly the closed form, else ``ValueError``."""
    seconds = value.get("seconds") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or set(value) != set(STATUS_FIELDS) or not records.is_time(value["at"])
            or not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not 0 <= seconds < 1e9
            or not (value["error"] is None or (isinstance(value["error"], str)
                                               and ERROR_CLASS.fullmatch(value["error"])))):
        raise ValueError("last-scan.json is not in its closed form")
    return value


class ScanLoop:
    """The day map's scan on its own thread; ``tick`` is one scan, ``start`` and ``stop`` run and end it.

    ``clock``, ``config_dirs``, ``git`` and ``link_check`` replace the real ones in tests."""

    def __init__(self, state, *, interval: float = INTERVAL_SECONDS, clock=None, config_dirs=None, git=None,
                 link_check=is_link):
        self.state = Path(state)
        self.interval = interval
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.config_dirs, self.git, self.link_check = config_dirs, git, link_check
        self.memory = Memory()
        self._guard = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._held = False  # a drain came and no resume since: readiness starts nothing

    @property
    def alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Readiness: run the loop, its first tick at once, unless a drain came first, which only
        ``resume`` or ``release`` ends; nothing changes while it already runs and is not stopped. After ``close`` it
        does nothing."""
        with self._guard:
            if not self._held:
                self._launch()

    def resume(self) -> None:
        """``/admin/resume``: end a drain and run the loop again at once, as ``start`` does."""
        with self._guard:
            self._held = False
            self._launch()

    def release(self) -> None:
        """``/admin/resume`` before readiness: end a drain without starting, so readiness starts the loop."""
        with self._guard:
            self._held = False

    def _launch(self) -> None:
        """Start a thread under ``_guard``. A loop stopped a moment ago may still be ending its scan:
        the new thread waits for it, so only one scan reads the transcripts and the memory at a time."""
        if self._closed or (self.alive and not self._stop.is_set()):
            return
        previous, self._stop = self._thread, threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop, previous),
                                        name="agents-daymap", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """End the loop until ``resume`` (or ``release``): a running scan stops within ``STOP_EVERY``
        lines, or before its save writes anything, and saves nothing; one whose save is already
        writing finishes it. Never waits."""
        with self._guard:
            self._held = True
            self._stop.set()

    def close(self) -> None:
        """``stop`` for good: the service shuts down, and a readiness that comes later starts nothing."""
        with self._guard:
            self._closed = True
            self._stop.set()

    def _run(self, stop: threading.Event, previous: threading.Thread | None) -> None:
        try:
            if previous is not None:
                previous.join()
            while not stop.is_set():
                self.tick(stop)
                stop.wait(self.interval)
        except BaseException as error:  # never past the thread: stderr goes to service.log
            logger.warning("Day map loop ended: %s", type(error).__name__)

    def tick(self, stop: threading.Event | None = None) -> str:
        """One scan: ``disabled`` (nothing opened), ``stopped`` (nothing saved), ``saved`` or ``failed``.

        Every outcome but ``disabled`` and ``stopped`` is recorded with its time, duration and error class."""
        started, begun = self.clock(), time.monotonic()
        error = None
        try:
            current = settings_module.load(self.state)
            if not current.enabled:
                return "disabled"
            days = catch_up_days(self.state, current, started)
            if self.git is None:
                # The lookup is cached per process, and the service runs for days: a session read
                # again looks its folder up again, as a scan from the command line would.
                _git_origin.cache_clear()
            # The days are planned and read with one snapshot of the settings, so a zone changed
            # meanwhile cannot shift them; the save reads them again under its lock.
            scan(self.state, days, started, config_dirs=self.config_dirs, git=self.git, link_check=self.link_check,
                 memory=self.memory, stop=stop, settings=current, earliest=earliest_day(current, started))
        except Stopped:
            return "stopped"
        except Exception as caught:  # its message may hold a path; only the class is kept
            error = type(caught).__name__
            logger.warning("Day map scan failed: %s", error)
        try:
            record_status(self.state, started, time.monotonic() - begun, error)
        except (SettingsError, OSError, ValueError) as caught:
            logger.warning("Day map scan status not saved: %s", type(caught).__name__)
        return "failed" if error else "saved"
