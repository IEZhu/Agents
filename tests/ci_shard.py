"""Opt-in deterministic pytest sharding, and the report a shard writes for its launcher.

``AGENTS_TEST_SHARD_COUNT`` and ``AGENTS_TEST_SHARD_INDEX`` select one shard; the first use was the
slow native Git integration checks, and tests/run_shards.py now starts one process per shard of a
whole selection. It also names a report file, to which the shard appends what it does as it does
it, so that a shard which hangs or is killed still says which test ran and which had failed.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping

import pytest

_SHARD = pytest.StashKey[tuple[int, int] | None]()
REPORT = "AGENTS_TEST_SHARD_REPORT"


def shard_settings(environment: Mapping[str, str]) -> tuple[int, int] | None:
    count = environment.get("AGENTS_TEST_SHARD_COUNT")
    index = environment.get("AGENTS_TEST_SHARD_INDEX")
    if count is None and index is None:
        return None
    try:
        total, part = int(count), int(index)
    except (TypeError, ValueError) as exc:
        raise pytest.UsageError("Set both AGENTS_TEST_SHARD_COUNT and AGENTS_TEST_SHARD_INDEX to integers") from exc
    if total < 1 or not 0 <= part < total:
        raise pytest.UsageError("AGENTS_TEST_SHARD_COUNT must be positive and 0 <= AGENTS_TEST_SHARD_INDEX < count")
    return total, part


def shard_for(nodeid: str, count: int) -> int:
    return int.from_bytes(hashlib.sha256(nodeid.encode("utf-8")).digest(), "big") % count


class ShardReport:
    """Appends one JSON array a line: ``["selected", 12]``, ``["running", nodeid, time]``,
    ``["failed", nodeid, traceback]``, which pytest itself prints only at its end, ``["done", nodeid]``
    after a test's teardown, which a test that calls ``pytest.exit`` never reaches, and
    ``["finished", status]`` at the end, which a process that a test ended with ``os._exit`` never writes."""

    def __init__(self, path: str):
        self.path = path

    def write(self, *entry) -> None:
        with open(self.path, "a", encoding="utf-8") as report:
            report.write(json.dumps(entry) + "\n")

    def pytest_collection_finish(self, session):
        self.write("selected", len(session.items))

    def pytest_runtest_logstart(self, nodeid):
        self.write("running", nodeid, time.time())

    def pytest_runtest_logfinish(self, nodeid):
        self.write("done", nodeid)

    def pytest_runtest_logreport(self, report):
        if report.failed:  # an expected failure is reported as skipped
            self.write("failed", report.nodeid, report.longreprtext)

    def pytest_collectreport(self, report):
        if report.failed:
            self.write("failed", report.nodeid, report.longreprtext)

    def pytest_sessionfinish(self, exitstatus):
        self.write("finished", int(exitstatus))


def pytest_configure(config):
    config.stash[_SHARD] = shard_settings(os.environ)
    # Taken out of the environment: a pytest that a test starts must not write into this shard's report.
    path = os.environ.pop(REPORT, None)
    if path:
        config.pluginmanager.register(ShardReport(path), "agents-shard-report")


def pytest_collection_modifyitems(config, items):
    settings = config.stash[_SHARD]
    if settings is None:
        return
    count, index = settings
    selected, deselected = [], []
    for item in items:
        (selected if shard_for(item.nodeid, count) == index else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
