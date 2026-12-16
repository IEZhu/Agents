"""Client model catalogs: read-only, newest-version selection, failures read as empty."""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3

import pytest

from src.engine import model_catalogs


@pytest.fixture(autouse=True)
def fresh_cache():
    model_catalogs.clear_cache()
    yield
    model_catalogs.clear_cache()


def write_codex(path, models):
    path.write_text(json.dumps({"fetched_at": "2026-10-17T00:00:00Z", "models": models}), encoding="utf-8")
    return path


def write_cursor(path, value):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        db.execute("INSERT INTO ItemTable VALUES (?, ?)", (model_catalogs.CURSOR_STATE_KEY, value))
    return path


@pytest.mark.parametrize("slugs,pattern,expected", [
    (["gpt-6-sol", "gpt-6.1-sol", "gpt-5.6-sol"], r"gpt-(\d+(?:\.\d+)*)-sol", "gpt-6.1-sol"),
    (["gpt-5.6-luna", "gpt-6-luna", "gpt-6.1-sol"], r"gpt-(\d+(?:\.\d+)*)-luna", "gpt-6-luna"),
    (["composer-2.5", "composer-10", "composer-2.5-fast"], r"composer-(\d+(?:\.\d+)*)", "composer-10"),
    (["gpt-6-astra"], r"gpt-(\d+(?:\.\d+)*)-luna", None),
    ([], r"composer-(\d+(?:\.\d+)*)", None),
])
def test_newest_compares_numeric_versions(slugs, pattern, expected):
    assert model_catalogs.newest(slugs, re.compile(pattern)) == expected


def test_codex_lists_only_visible_models(tmp_path):
    path = write_codex(tmp_path / "models_cache.json", [
        {"slug": "gpt-6-luna", "visibility": "list"},
        {"slug": "gpt-7-luna", "visibility": "hide"},
        {"slug": 7, "visibility": "list"},
        "not a model",
    ])
    assert model_catalogs.codex_models(path) == ["gpt-6-luna"]


def test_codex_defaults_to_the_codex_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    write_codex(tmp_path / "models_cache.json", [{"slug": "gpt-6-luna", "visibility": "list"}])
    assert model_catalogs.codex_models() == ["gpt-6-luna"]


@pytest.mark.parametrize("content", [None, "{not json", json.dumps(["list"]), json.dumps({"models": "x"})])
def test_codex_failures_read_as_empty(tmp_path, content):
    path = tmp_path / "models_cache.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert model_catalogs.codex_models(path) == []


def test_cursor_reads_model_names_read_only(tmp_path):
    value = json.dumps({"availableDefaultModels2": [
        {"serverModelName": "default"}, {"serverModelName": "composer-2.5"}, {"name": "no server name"}]})
    path = write_cursor(tmp_path / "state with space.vscdb", value.encode("utf-8"))
    before = path.read_bytes()
    assert model_catalogs.cursor_models(path) == ["default", "composer-2.5"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", ["{broken", json.dumps({"other": 1}), json.dumps([1])])
def test_cursor_failures_read_as_empty(tmp_path, value):
    assert model_catalogs.cursor_models(write_cursor(tmp_path / "state.vscdb", value)) == []
    assert model_catalogs.cursor_models(tmp_path / "missing.vscdb") == []
    (tmp_path / "garbage.vscdb").write_bytes(b"not a database")
    assert model_catalogs.cursor_models(tmp_path / "garbage.vscdb") == []


def test_reads_are_cached_per_path_while_the_file_is_unchanged(tmp_path, monkeypatch):
    """Changed deliberately: a list rewritten inside the 600 seconds is read again at once, keyed by
    the file's st_mtime_ns and st_size, where the copy cached by path alone was kept until then."""
    path = write_codex(tmp_path / "models_cache.json", [{"slug": "gpt-6-luna", "visibility": "list"}])
    first = model_catalogs.codex_catalog(path)
    assert model_catalogs.codex_catalog(path) is first  # unchanged: served from the process cache
    moment = path.stat().st_mtime_ns + 1_000_000
    write_codex(path, [{"slug": "gpt-7-luna", "visibility": "list"}])  # the same size
    os.utime(path, ns=(moment, moment))
    assert model_catalogs.codex_models(path) == ["gpt-7-luna"]
    write_codex(path, [{"slug": "gpt-7.1-luna", "visibility": "list"}])  # another size, the same time
    os.utime(path, ns=(moment, moment))
    assert model_catalogs.codex_models(path) == ["gpt-7.1-luna"]
    path.unlink()
    assert model_catalogs.codex_catalog(path).status == "missing"
    write_codex(path, [{"slug": "gpt-7.2-luna", "visibility": "list"}])
    assert model_catalogs.codex_models(path) == ["gpt-7.2-luna"]  # a list that appears is read too
    monkeypatch.setattr(model_catalogs, "CACHE_SECONDS", 0)
    assert model_catalogs.codex_models(path) == ["gpt-7.2-luna"]


@pytest.mark.parametrize("platform,variable,expected", [
    ("darwin", None, "Library/Application Support/Cursor/User/globalStorage/state.vscdb"),
    ("linux", "XDG_CONFIG_HOME", "xdg/Cursor/User/globalStorage/state.vscdb"),
    ("win32", "APPDATA", "xdg/Cursor/User/globalStorage/state.vscdb"),
])
def test_cursor_state_path_per_platform(tmp_path, monkeypatch, platform, variable, expected):
    monkeypatch.setattr(model_catalogs.sys, "platform", platform)
    monkeypatch.setattr(model_catalogs.Path, "home", lambda: tmp_path)
    for name in ("XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    if variable:
        monkeypatch.setenv(variable, str(tmp_path / "xdg"))
    assert model_catalogs.cursor_state_path() == tmp_path / expected


def test_a_catalog_tells_a_read_list_from_a_missing_or_unreadable_one(tmp_path):
    path = write_codex(tmp_path / "models_cache.json", [
        {"slug": "gpt-6.2-sol", "visibility": "list", "supported_reasoning_levels": [
            {"effort": "low", "description": "x"}, {"effort": "medium", "description": "y"}]},
        {"slug": "gpt-6-luna", "visibility": "list", "supported_reasoning_levels": []},
        {"slug": "codex-auto-review", "visibility": "hide"},
    ])
    catalog = model_catalogs.codex_catalog(path)
    assert (catalog.status, catalog.models, catalog.hidden) == ("read", ("gpt-6.2-sol", "gpt-6-luna"),
                                                                frozenset({"codex-auto-review"}))
    assert catalog.efforts == {"gpt-6.2-sol": frozenset({"low", "medium"})}  # an empty list names no efforts
    assert catalog.supports("gpt-6.2-sol", "medium") and not catalog.supports("gpt-6.2-sol", "high")
    assert catalog.supports("gpt-6-luna", "max") and catalog.supports("gpt-6.2-sol", None)
    assert catalog.fetched_at == datetime(2026, 10, 17, tzinfo=timezone.utc)
    assert catalog.ttl == model_catalogs.CODEX_CACHE_TTL == timedelta(seconds=300)
    assert model_catalogs.codex_catalog(tmp_path / "absent.json").status == "missing"
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    assert model_catalogs.codex_catalog(tmp_path / "broken.json").status == "unreadable"
    assert model_catalogs.cursor_catalog(tmp_path / "missing.vscdb").status == "missing"
    garbage = tmp_path / "garbage.vscdb"
    garbage.write_bytes(b"not a database")
    assert model_catalogs.cursor_catalog(garbage).status == "unreadable"
    cursor = model_catalogs.cursor_catalog(write_cursor(tmp_path / "state.vscdb", json.dumps(
        {"availableDefaultModels2": [{"serverModelName": "default"}]})))
    assert (cursor.status, cursor.models, cursor.fetched_at, cursor.fresh()) == ("read", ("default",), None, None)


@pytest.mark.parametrize("stamp,known", [(None, False), ("yesterday", False), ("2026-10-17T00:00:00", False),
                                         ("2026-10-30T08:03:02.533339Z", True)])
def test_a_list_without_a_usable_date_has_unknown_freshness(tmp_path, stamp, known):
    path = tmp_path / "models_cache.json"
    data = {"models": [{"slug": "gpt-6-luna", "visibility": "list"}]}
    if stamp is not None:
        data["fetched_at"] = stamp
    path.write_text(json.dumps(data), encoding="utf-8")
    catalog = model_catalogs.codex_catalog(path)
    assert (catalog.fetched_at is not None) is known
    assert (catalog.fresh() is None) is not known


def test_the_process_cache_never_extends_the_freshness_of_a_list(tmp_path, monkeypatch):
    """The process keeps a list for CACHE_SECONDS (600); the client uses it for 300 seconds from its
    fetched_at, and a verified role holds for 30 days: three separate clocks."""
    fetched = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps({"fetched_at": "2026-12-15T12:00:00Z",
                                "models": [{"slug": "gpt-6-luna", "visibility": "list"}]}), encoding="utf-8")
    first = model_catalogs.codex_catalog(path)
    assert model_catalogs.codex_catalog(path) is first  # served from the process cache
    assert first.fresh(fetched + timedelta(seconds=300)) is True
    assert first.fresh(fetched + timedelta(seconds=301)) is False
    assert first.fresh(fetched - timedelta(seconds=1)) is None
    assert model_catalogs.CACHE_SECONDS == 600 != model_catalogs.CODEX_CACHE_TTL.total_seconds()
