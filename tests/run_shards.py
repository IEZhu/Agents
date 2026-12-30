"""Run a pytest selection as parallel shard processes on one machine.

``AGENTS_TEST_SHARD_COUNT=4 python -B tests/run_shards.py tests/ -q`` starts four pytest processes
with these arguments, one for each shard of the `tests.ci_shard` plugin, so that together they run
what one process would. The Full suite workflow starts the suite this way on each of its runners.

While the shards run it prints their progress, and as soon as one ends how it ended and its failed tests, so
that a launcher that is killed has named them. Once all have ended, each shard's log follows in a group
of its own, and a closing summary names every failed test. The exit status is 0 only when every
shard's pytest came to its own end with every selected test run to its end and nothing failed; a shard
that a test ended with ``os._exit(0)`` or ``pytest.exit(returncode=0)`` did not.

``AGENTS_TEST_SHARD_MINUTES`` limits the whole run: what still runs then is stopped, and the summary
names the test it was in and shows its last lines. SIGINT and SIGTERM stop the shards the same way.
However a shard ends, every process that its tests started and left behind ends with it.

Two settings name a file that lists test files, one a line: ``AGENTS_TEST_LEAVE_OUT`` runs the
selection without them, and ``AGENTS_TEST_ONLY`` adds them to the arguments, so a run that names no
other path runs them alone. That is how the Full suite keeps the files known to fail on Windows
(tests/windows_known_failures.txt) out of the run that has to pass and in one that only warns.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # started as a script, whose own directory is on the path instead
    sys.path.insert(0, str(ROOT))

COUNT, MINUTES = "AGENTS_TEST_SHARD_COUNT", "AGENTS_TEST_SHARD_MINUTES"
LEAVE_OUT, ONLY = "AGENTS_TEST_LEAVE_OUT", "AGENTS_TEST_ONLY"
POLL_SECONDS, PROGRESS_SECONDS, SCAN_SECONDS = 0.2, 60, 5
# GitHub ends a cancelled job's processes 10 seconds after its first signal, so the shards stop
# together and leave time for the logs. Windows only has to wait for its kernel.
STOP_SECONDS = 30 if os.name == "nt" else 3
LAST_LINES, LAST_BYTES = 15, 64 * 1024
NAMED_AT_ONCE = 50  # failed tests that a shard's end names before the logs; the summary names every one
STOP_SIGNALS = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, name)]


def supervision():
    """The autodev runner's process sweep, imported here because it reads signals that Windows lacks."""
    from src.schedules import supervise
    return supervise


def process_table():
    """Every process, with the marker of the shard that it or a process before it belongs to. `ps` shows
    an environment on macOS alone; on Linux it is a file."""
    rows = supervision().process_table()
    if rows and sys.platform == "linux":
        rows = [row._replace(markers=markers(row.pid)) for row in rows]
    return rows


def markers(pid: int) -> frozenset:
    prefix = os.fsencode(supervision().MARKER + "=")
    try:
        environment = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return frozenset()  # it has ended, or belongs to another user
    return frozenset(os.fsdecode(value[len(prefix):]) for value in environment.split(b"\0") if value.startswith(prefix))


class Shard:
    """One pytest process, its log, and the report the tests.ci_shard plugin writes while it runs."""

    def __init__(self, index: int, count: int, directory: Path):
        self.index, self.count = index, count
        self.log, self.report = directory / f"{index}.log", directory / f"{index}.report"
        self.process = self.job = None
        self.marker, self.started = secrets.token_hex(16), {}  # what tells the processes of this shard's tests
        self.problem = ""  # why it did not run to its end
        self.seconds, self.end = 0.0, 0.0  # how long it ran, and the time of day it ended

    def start(self, arguments: list[str]) -> bool:
        environment = {name: value for name, value in os.environ.items() if name not in (MINUTES, LEAVE_OUT, ONLY)}
        environment.update({COUNT: str(self.count), "AGENTS_TEST_SHARD_INDEX": str(self.index),
                            "AGENTS_TEST_SHARD_REPORT": str(self.report)})
        if os.name != "nt":
            environment[supervision().MARKER] = self.marker
        command = [sys.executable, "-B", "-m", "pytest", "-p", "tests.ci_shard", *arguments]
        options = {"cwd": ROOT, "env": environment, "stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT}
        try:
            with open(self.log, "wb") as log:
                if os.name == "nt":
                    from src.windows_job import Job
                    self.job = Job()
                    self.process = self.job.start(command, stdout=log,
                                                  creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **options)
                else:
                    # A group and not a session of its own: a session leader could take a test's
                    # pseudo-terminal as its controlling one and end with it.
                    self.process = subprocess.Popen(command, stdout=log, process_group=0, **options)
        except OSError as error:
            self.problem = f"could not start: {error}"
            if self.job is not None:
                self.job.close()
        return self.process is not None

    def ended(self) -> bool:
        """Whether pytest has ended. On POSIX it stays unreaped until `stop`, so its process group is still its own."""
        return self.process.poll() is not None if os.name == "nt" else supervision().exited(self.process.pid)

    def remember(self, rows) -> None:
        """Note what the shard has started so far: the parent of a process may be gone when the shard ends."""
        self.started.update(supervision()._members(self.process.pid, self.marker, rows, self.started))

    def stop(self, why: str) -> None:
        """End the process, for the reason given unless it ended by itself, and everything it started, in
        other sessions and process groups too."""
        try:
            ended = self.ended()
        except OSError:  # the system does not say; then it is stopped as one that still runs
            ended = False
        if not ended:
            self.problem = why
        try:
            if os.name == "nt":
                deadline = time.monotonic() + STOP_SECONDS
                try:
                    emptied = self.job.terminate(STOP_SECONDS)
                finally:
                    self.job.close()  # which ends what is left, and the log is free once pytest is gone
                    self.process.wait(timeout=max(1, deadline - time.monotonic()))
                if not emptied:
                    raise OSError("processes it started still run")
            else:
                supervision().terminate_tree(self.process, marker=self.marker, grace=STOP_SECONDS, table=process_table,
                                         seen=self.started)
        except (OSError, subprocess.SubprocessError) as error:  # the other shards and the logs come all the same
            self.problem = "; ".join(filter(None, [self.problem, f"could not be ended: {error}"]))

    def seen(self) -> dict:
        """What the report says so far: tests selected, begun and done, the last one begun, the failures by
        test, and pytest's status once it came to its end."""
        seen = {"selected": None, "begun": 0, "done": 0, "test": None, "since": 0.0, "failed": {}, "finished": None}
        try:
            lines = self.report.read_text(encoding="utf-8").split("\n")
        except OSError:
            return seen  # not that far yet, or it never loaded the plugin
        for line in lines:
            try:
                kind, *values = json.loads(line)
            except ValueError:
                continue  # empty, or a line still being written
            if kind in ("selected", "finished"):
                seen[kind] = values[0]
            elif kind == "running":
                seen["begun"] += 1
                seen["test"], seen["since"] = values
            elif kind == "done":
                seen["done"] += 1
            else:  # a test's setup, call and teardown each report
                seen["failed"][values[0]] = seen["failed"].get(values[0], "") + values[1] + "\n"
        return seen

    def finished(self) -> bool:
        """Whether pytest itself came to its end, so its log holds its failures and its summary."""
        return not self.problem and self.seen()["finished"] == self.process.returncode

    def complete(self) -> bool:
        """Whether every test it selected ran to its end, teardown included."""
        seen = self.seen()
        return seen["done"] == seen["selected"]

    def outcome(self) -> str:
        seen, code = self.seen(), self.process.returncode if self.process else None
        tests = f"{seen['begun']} of {seen['selected']} tests" if seen["selected"] is not None else "no test collected"
        failed = f", {len(seen['failed'])} failed" if seen["failed"] else ""
        if self.problem or not self.finished():
            ended = self.problem or f"exit {code} before its end"
        elif not self.complete():
            ended = f"exit {code} before every test ran to its end"
        else:
            ended = {0: "failed" if seen["failed"] else "passed", 5: "empty"}.get(code, f"exit {code}")
        return f"shard {self.index}/{self.count}: {ended}, {tests}{failed}, {clock(self.seconds)}"


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}m {int(seconds) % 60:02d}s"


def listed_files(path: str) -> list[str]:
    """The test files that a list names, one a line, with `#` for comments."""
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    return [file for line in lines if (file := line.split("#", 1)[0].strip())]


def progress(shards: list[Shard], running: list[Shard], elapsed: float) -> str:
    parts = []
    for shard in shards:
        seen = shard.seen()
        failed = f", {len(seen['failed'])} failed" if seen["failed"] else ""
        state = "collecting" if seen["selected"] is None else f"{seen['begun']} of {seen['selected']}"
        parts.append(f"shard {shard.index}: {state if shard in running else 'ended'}{failed}")
    return f"[{clock(elapsed)}] " + " | ".join(parts)


def last_lines(log: Path) -> str:
    """The end of a log, read from its end: a shard that hung may have written gigabytes."""
    try:
        with open(log, "rb") as file:
            file.seek(max(0, file.seek(0, os.SEEK_END) - LAST_BYTES))
            lines = file.read().decode("utf-8", "replace").rstrip().splitlines()[-LAST_LINES:]
    except OSError as error:
        return f"  its last lines could not be read: {error}"
    return "\n".join(["  its last lines:", *(f"    {line}" for line in lines)])


def show_end(shard: Shard) -> None:
    """How the shard ended and its failed tests, before any log: a few lines, which hold nothing else up."""
    failed = list(shard.seen()["failed"])
    more = [f"  and {len(failed) - NAMED_AT_ONCE} more"] if len(failed) > NAMED_AT_ONCE else []
    print("\n".join([shard.outcome(), *(f"  failed: {nodeid}" for nodeid in failed[:NAMED_AT_ONCE]), *more]), flush=True)


def show_log(shard: Shard) -> None:
    """The shard's whole log in a group, with the failures that pytest did not come to print. Workflow
    commands in it, such as a failed test's captured ``::warning::`` or ``::endgroup::``, stay text."""
    token = uuid.uuid4().hex
    print(f"::group::{shard.outcome()}\n::stop-commands::{token}", flush=True)
    try:
        with open(shard.log, "rb") as log:
            shutil.copyfileobj(log, sys.stdout.buffer)
    except OSError as error:  # the other shards' logs come all the same
        print(f"its log could not be shown: {error}")
    if not shard.finished():
        for nodeid, traceback in shard.seen()["failed"].items():
            print(f"\n{'_' * 10} {nodeid} {'_' * 10}\n{traceback}")
    print(f"\n::{token}::\n::endgroup::", flush=True)


def summarize(shards: list[Shard], elapsed: float) -> bool:
    """Print how each shard ended and every failed test; whether every shard passed."""
    passed, failed = True, []
    # pytest's status 5, no test selected, is a shard that a small selection left empty: another one ran some.
    empty = not any(shard.seen()["begun"] for shard in shards)
    print(f"\n{'=' * 20} {len(shards)} shards in {clock(elapsed)} {'=' * 20}")
    for shard in shards:
        seen, code = shard.seen(), shard.process.returncode if shard.process else None
        print(shard.outcome())
        failed += [f"  {nodeid} (shard {shard.index})" for nodeid in seen["failed"]]
        fine = (shard.finished() and shard.complete() and not seen["failed"] and not empty
                and code == (0 if seen["selected"] else 5))
        passed = passed and fine
        if not fine and not (shard.finished() and seen["failed"]):  # no failed test says why
            if seen["test"]:
                print(f"  the last test it began, {clock(shard.end - seen['since'])} before it ended: {seen['test']}")
            if shard.process:
                print(last_lines(shard.log))
    if failed:
        print("\n".join([f"\n{len(failed)} failed:", *failed]))
    return passed


def stop(shards: list[Shard], why: str) -> None:
    """Stop them at the same time: one after the other, the last would outlive a cancelled job."""
    threads = []
    for shard in shards:
        thread = threading.Thread(target=shard.stop, args=(why,))
        try:
            thread.start()
        except RuntimeError:  # no thread to be had
            shard.stop(why)
        else:
            threads.append(thread)
    for thread in threads:
        thread.join()


def run(count: int, arguments: list[str], *, minutes: float | None = None, now=time.monotonic) -> int:
    """Run the shards to their end, to the time limit or to a stop signal; the exit status of all of it."""
    received: list[int] = []
    previous = {number: signal.signal(number, lambda number, frame: received.append(number))
                for number in STOP_SIGNALS}
    started = shown = scanned = now()
    with tempfile.TemporaryDirectory(prefix="agents-shards-", ignore_cleanup_errors=True) as directory:
        shards = [Shard(index, count, Path(directory)) for index in range(count)]
        running: list[Shard] = []
        over: list[Shard] = []  # in the order they ended
        try:
            for shard in shards:
                if received:
                    shard.problem = "never started"
                elif shard.start(arguments):
                    running.append(shard)
                else:
                    print(shard.outcome(), flush=True)
            while running:
                time.sleep(POLL_SECONDS)
                elapsed = now() - started
                why = ""
                if received:
                    why = f"stopped by {signal.Signals(received[0]).name}"
                elif minutes is not None and elapsed >= minutes * 60:
                    why = f"stopped at the limit of {minutes:g} minutes"
                ended = [shard for shard in running if why or shard.ended()]
                stop(ended, why)
                # Out of the list before anything else can go wrong: stopped twice, a shard's process
                # number may be another process's by now.
                running, over = [shard for shard in running if shard not in ended], over + ended
                for shard in ended:
                    shard.seconds, shard.end = now() - started, time.time()
                if received:
                    continue  # no second for anything but the other shards
                for shard in ended:
                    show_end(shard)
                if running and os.name != "nt" and now() - scanned >= SCAN_SECONDS:
                    scanned, rows = now(), process_table()
                    for shard in running:
                        shard.remember(rows)
                if running and now() - shown >= PROGRESS_SECONDS:
                    shown = now()
                    print(progress(shards, running, elapsed), flush=True)
        finally:
            try:
                stop(running, "stopped with its launcher")  # there are any only after an error of its own
                for shard in running:
                    shard.seconds, shard.end = now() - started, time.time()
                # Only now: while a log is copied, nobody watches the time limit and the signals.
                for shard in over + running:
                    show_log(shard)
            finally:
                for number, handler in previous.items():
                    signal.signal(number, signal.SIG_DFL if handler is None else handler)
        passed = summarize(shards, now() - started)
    sys.stdout.flush()
    return 128 + received[0] if received else 0 if passed else 1


def main(arguments: list[str]) -> int:
    try:
        count, minutes = int(os.environ.get(COUNT, "")), os.environ.get(MINUTES)
        limit = float(minutes) if minutes else None
        if count < 1 or not (limit is None or limit > 0):
            raise ValueError
    except ValueError:
        print(f"Set {COUNT} to the number of processes and, for a time limit, {MINUTES} to a positive number.",
              file=sys.stderr)
        return 2
    arguments = list(arguments)
    if left_out := os.environ.get(LEAVE_OUT):
        files = listed_files(left_out)
        arguments += [f"--ignore={file}" for file in files]
        print(f"Left out: the {len(files)} files that {left_out} lists.", flush=True)
    if only := os.environ.get(ONLY):
        files = listed_files(only)
        if not files:  # pytest without a path would run everything
            print(f"{only} lists no file: nothing to run.")
            return 0
        arguments += files
    return run(count, arguments, minutes=limit)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")  # a test's name need not fit the console's encoding
    sys.exit(main(sys.argv[1:]))
