"""The day map's settings in ``<state dir>/daymap/settings.json``, and the only computation of a day.

A day starts at ``day_start_hour`` in the saved time zone, so a night's work after midnight belongs
to the day before, and travelling does not move the day. ``day_of`` and ``bounds`` are the only
place a day is computed; bounds are converted to UTC before any comparison.

Files under the directory are written only with ``private_dir``, ``atomic_private`` and ``write_json``
of ``src.daemon.state`` under ``file_lock``, and read only through ``open_regular``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
import json
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.environments import is_link

DIRECTORY = "daymap"
SETTINGS_FILE = "settings.json"
KEY_FILE = "key"
LOCK_FILE = ".lock"
MAX_FILE_BYTES = 1 << 20


class SettingsError(Exception):
    """A setting that cannot be read, saved or applied; the message is safe to print."""


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    timezone: str | None = None
    day_start_hour: int = 4
    open_repositories: tuple[str, ...] = field(default_factory=tuple)
    weekly_cap: int = 85
    page_titles: bool = False
    #: The day ``enable`` last turned the day map on, in its zone, as ``YYYY-MM-DD``, or None: the
    #: service's scan never reaches a day before it, so the days the map was disabled stay unsaved (#917).
    enabled_on: str | None = None

    def enabled_day(self) -> date | None:
        return date.fromisoformat(self.enabled_on) if self.enabled_on else None

    def zone(self) -> tzinfo:
        """The saved zone, or the machine's while none is saved."""
        if self.timezone:
            return _zone(self.timezone)
        from src.schedules.tick import local_zone
        return local_zone()

    def day_of(self, now: datetime) -> date:
        """The day whose ``bounds`` hold ``now``: before ``day_start_hour`` it is still the previous date.

        The bounds decide, not the local hour: when a clock change skips the start hour, its UTC start
        can lie after the change, and ``now`` between the two still belongs to the day before. A date
        the zone skipped altogether (Pacific/Apia, 2011-12-30) has empty bounds and is passed over."""
        day = now.astimezone(self.zone()).date()
        moment = now.astimezone(timezone.utc)
        for _ in range(4):  # each end is the next day's start, so this only moves one way
            begin, end = self.bounds(day)
            if moment < begin:
                day -= timedelta(days=1)
            elif moment >= end:
                day += timedelta(days=1)
            else:
                return day
        raise AssertionError("no day's bounds hold the moment")

    def bounds(self, day: date) -> tuple[datetime, datetime]:
        """The day's start and end in UTC; the end is the next day's start, so a day can have 23 or 25 hours."""
        zone, start = self.zone(), time(self.day_start_hour)
        begin = datetime.combine(day, start, tzinfo=zone).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), start, tzinfo=zone).astimezone(timezone.utc)
        return begin, end

    def to_json(self) -> dict:
        value = asdict(self)
        value["open_repositories"] = list(self.open_repositories)
        return value


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise SettingsError("unknown time zone name; on Windows install the tzdata package") from None


def directory(state: Path) -> Path:
    return Path(state) / DIRECTORY


def _refuse_link(path: Path) -> None:
    if is_link(path):
        raise SettingsError("the day-map directory or one of its files is a link; it is not used")


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes, None when it does not exist; a link or a non-regular file is refused."""
    from src.memory.native import Refused, open_regular
    _refuse_link(path.parent)
    try:
        with open_regular(path) as stream:
            return stream.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    except Refused:
        raise SettingsError("a day-map file is a link or not a regular file; it is not used") from None


def _parse(raw: dict) -> Settings:
    defaults = Settings().to_json()  # in the file's own shapes, so a missing key passes its check
    if not isinstance(raw, dict):
        raise SettingsError("settings.json is not an object")

    def pick(name, check):
        value = raw.get(name, defaults[name])
        if not check(value):
            raise SettingsError(f"settings.json has an invalid {name}")
        return value

    from .records import repository
    repos = pick("open_repositories",
                 lambda v: isinstance(v, list) and all(isinstance(r, str) and repository(r) == r for r in v))
    return Settings(
        enabled=pick("enabled", lambda v: isinstance(v, bool)),
        timezone=pick("timezone", lambda v: v is None or (isinstance(v, str) and 0 < len(v) <= 64)),
        day_start_hour=pick("day_start_hour", lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 23),
        open_repositories=tuple(repos),
        weekly_cap=pick("weekly_cap", lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 100),
        page_titles=pick("page_titles", lambda v: isinstance(v, bool)),
        enabled_on=pick("enabled_on", lambda v: v is None or _iso_day(v)),
    )


def _iso_day(value) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


@contextmanager
def _reading(state: Path):
    """A shared lock on the day-map directory while it is read, so a writer waits instead of failing.

    Yields False, and creates nothing, while the directory does not exist."""
    from src.file_lock import file_lock
    folder = directory(state)
    _refuse_link(folder)
    if not folder.is_dir():
        yield False
        return
    with file_lock(folder / LOCK_FILE, shared=True):
        yield True


def load(state: Path) -> Settings:
    """The saved settings, or the defaults when nothing is saved."""
    with _reading(state) as present:
        return _load_unlocked(state) if present else Settings()


def _load_unlocked(state: Path) -> Settings:
    data = _read_bytes(directory(state) / SETTINGS_FILE)
    if data is None:
        return Settings()
    if len(data) > MAX_FILE_BYTES:
        raise SettingsError("settings.json is too large")
    try:
        return _parse(json.loads(data.decode("utf-8")))
    except (ValueError, RecursionError):
        raise SettingsError("settings.json is not valid JSON") from None


@contextmanager
def _locked(state: Path):
    """The day-map directory made private, then its lock held; a linked directory is refused first."""
    from src.daemon.state import private_dir
    from src.file_lock import file_lock
    folder = directory(state)
    _refuse_link(folder)
    try:
        private_dir(folder)
    except ValueError:
        raise SettingsError("the day-map directory is a link; it is not used") from None
    with file_lock(folder / LOCK_FILE):
        yield folder


def update(state: Path, change) -> Settings:
    """Load, apply ``change`` and save under one lock.

    The bytes are written as they were measured, so a result past the reader's ceiling is refused
    here, before it replaces the file, and the saved settings stay loadable for the next command."""
    from src.daemon.state import atomic_private
    with _locked(state) as folder:
        current = change(_load_unlocked(state))
        data = (json.dumps(current.to_json(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise SettingsError("the settings would be too large to load again; nothing was saved")
        _refuse_link(folder / SETTINGS_FILE)
        atomic_private(folder / SETTINGS_FILE, data)
        return current


def digest_key(state: Path) -> bytes:
    """The random key of the private digests, created on first use."""
    with _reading(state) as present:
        existing = _key_from(_read_bytes(directory(state) / KEY_FILE)) if present else None
    if existing is not None:
        return existing
    from src.daemon.state import atomic_private
    with _locked(state) as folder:
        existing = _key_from(_read_bytes(folder / KEY_FILE))
        if existing is None:
            _refuse_link(folder / KEY_FILE)
            atomic_private(folder / KEY_FILE, secrets.token_hex(32) + "\n")
            existing = _key_from(_read_bytes(folder / KEY_FILE))
        if existing is None:
            raise SettingsError("the digest key could not be created")
        return existing


def _key_from(data: bytes | None) -> bytes | None:
    if not data:
        return None
    text = data.strip()
    try:
        key = bytes.fromhex(text.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        raise SettingsError("the digest key file is damaged") from None
    if len(key) < 16:
        raise SettingsError("the digest key file is damaged")
    return key


def machine_zone_name() -> str | None:
    """The machine's time zone name, which ``enable`` saves without ``--timezone``; None when only a fixed
    offset is found (Windows, and any machine without ``TZ`` or ``/etc/localtime``)."""
    from src.schedules.tick import local_zone
    return getattr(local_zone(), "key", None) or None


def enable(settings: Settings, zone_name: str | None = None, now: datetime | None = None) -> Settings:
    """Enabled with a zone name: the given one, or the machine's; a fixed offset is not a name.

    With ``now``, a day map that was disabled records the day it is enabled on (``enabled_on``); one
    that was already enabled keeps its day, so changing the zone never moves it to a later day. A zone
    further west can then put today before ``enabled_on`` for some hours, which the service's scan
    waits out (``BeforeEnabled``): moving the day back instead would outlast a later change back east
    and open a day on which the map was disabled."""
    if zone_name is None:
        zone_name = machine_zone_name()
        if not zone_name:
            raise SettingsError("no time zone name found on this machine; pass --timezone, for example Europe/Madrid")
    _zone(zone_name)
    changed = replace(settings, enabled=True, timezone=zone_name)
    if now is not None and not settings.enabled:
        changed = replace(changed, enabled_on=changed.day_of(now).isoformat())
    return changed


def replace_enabled(settings: Settings, enabled: bool) -> Settings:
    return replace(settings, enabled=enabled)


def with_repository(settings: Settings, repo: str, *, present: bool) -> Settings:
    repos = [r for r in settings.open_repositories if r != repo]
    if present:
        repos.append(repo)
    return replace(settings, open_repositories=tuple(sorted(repos)))
