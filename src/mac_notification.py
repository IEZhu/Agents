"""A notification on the user's Mac, through ``osascript``.

The title and the message are data: they go to a constant AppleScript ``on run argv`` handler as its arguments and never
into the script's text (design 10.1 of the autodev plan). Used by the scheduled runs and by the timers.
"""
from __future__ import annotations

from collections.abc import Callable
import re
import subprocess
import sys

OSASCRIPT = "/usr/bin/osascript"
# The constant script: the data arrive as the run handler's arguments (osascript(1): arguments after
# the script go to the run handler as a list of strings; with -e no file name is looked for).
SCRIPT = ("on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run")
NOTIFY_TIMEOUT = 30
TITLE_MAX = 100
MESSAGE_MAX = 600
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean(text: str, limit: int) -> str:
    flat = " ".join(_CONTROL.sub(" ", text).split()).lstrip("-").strip()
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def notify_argv(title: str, message: str, osascript: str = OSASCRIPT) -> list[str]:
    """``osascript -e <SCRIPT line> ... <title> <message>``: the data only as arguments."""
    argv = [osascript]
    for line in SCRIPT:
        argv += ["-e", line]
    return argv + [clean(title, TITLE_MAX) or "Agents-Core", clean(message, MESSAGE_MAX) or "."]


def notify(title: str, message: str, *, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
           osascript: str = OSASCRIPT, platform: str = sys.platform) -> bool:
    """Show a macOS notification; True when ``osascript`` exited with 0. Never raises."""
    if platform != "darwin":
        return False
    try:
        result = runner(notify_argv(title, message, osascript), capture_output=True, text=True,
                        stdin=subprocess.DEVNULL, timeout=NOTIFY_TIMEOUT, check=False,
                        env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"})
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0
