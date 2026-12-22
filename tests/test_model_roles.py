"""The installation's verified model roles (src/model_roles.py): reading, the trusted writer, roots.

Every test works on a temporary state directory and stubs the documentation check; nothing here
reaches the network or a paid model.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading

import pytest

from src import model_roles as roles
from src.daemon import state
from src.engine import protocol_text
from src.file_lock import file_lock

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
JUDGE, RESPONDER, OCR = "openai.direct.eval.judge", "openai.direct.eval.responder", "anthropic.direct.ocr"
DELEGATE = "openai.codex.delegate.standard"
OPENAI_DOCS = "https://developers.openai.com/api/docs/models/"
PRICE = roles.Price(2.0, 10.0)
# The owner's decision an approved check carries: who decided and their words, quoted.
OWNER = {"approved": True, "approved_by": "the owner", "decision": "Yes, switch the judge to the new Sol."}
# A compatible ID that no source file names, built at run time so this file does not name it either.
NEW_SOL = "gpt-6." + str(40 + 7) + "-sol"


@pytest.fixture(autouse=True)
def no_local_retirements():
    yield
    with roles._local_lock:
        roles._local_retirements.clear()


@pytest.fixture
def root(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home of the test's own, so that ~/.agents-core is never the live installation."""
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setattr(Path, "home", lambda: directory)
    return directory


def installation(path: Path, service: Path | None = None, owner: Path | None = None) -> Path:
    """An Agents-Core checkout at ``path``; with ``service``, a shared service whose state directory is
    ``service`` and whose service.json names ``owner`` (``path`` itself by default)."""
    for relative in ("scripts/init_repo.sh", "src/server.py"):
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text("", encoding="utf-8")
    (path / ".git").mkdir(exist_ok=True)
    if service is not None:
        (path / "data").mkdir(exist_ok=True)
        (path / "data" / ".shared-service.json").write_text(json.dumps({"directory": str(service)}), encoding="utf-8")
        service.mkdir(parents=True, exist_ok=True)
        (service / "service.json").write_text(json.dumps({"installation": str(owner or path)}), encoding="utf-8")
    return path


def write(root: Path, document) -> bytes:
    data = (document if isinstance(document, str) else json.dumps(document)).encode("utf-8")
    (root / roles.FILE_NAME).write_bytes(data)
    return data


def entry(model="gpt-6.2-sol", profile="openai_judge_low", scope="project-a", checked=NOW, **extra) -> dict:
    return {"model": model, "profile": profile, "scope": scope, "checked_at": roles.stamp(checked),
            "source": OPENAI_DOCS + model, "candidate": None, **extra}


def document(entries=None, retirements=None) -> dict:
    return {"schema_version": 1, "entries": entries or {}, "retirements": retirements or {}}


def judge_check(model=NEW_SOL, scope="project-a", **extra) -> roles.Check:
    values = dict(role=JUDGE, scope=scope, model=model, source=OPENAI_DOCS + model, available=True,
                  modes=frozenset({"pairwise", "grader"}), prices={"gpt-6.2-sol": PRICE, model: PRICE})
    return roles.Check(**{**values, **extra})


def judge(root, scope="project-a", **options) -> roles.Choice:
    return roles.choose(JUDGE, scope=scope, root=root, now=options.pop("now", NOW), **options)


def lead_agent(root, role, scope, fetch, now=NOW, incompatible=False):
    """What the rule of the routing protocol asks of a lead agent; ``fetch`` stands in for its reading
    of the official pages and returns the fields of a ``Check``, or raises OSError when offline."""
    base = roles.load(root)
    if roles.needs_check(role, scope=scope, snapshot=base, now=now, incompatible=incompatible) is None:
        return None
    page = fetch(role)  # the web check, which no lock covers
    return roles.update(root, roles.Check(role=role, scope=scope, **page), base=base, now=now)


# --- reading ---------------------------------------------------------------------------------------

def test_a_missing_file_means_built_in_values_and_reading_creates_nothing(tmp_path):
    root = tmp_path / "absent"
    snapshot = roles.load(root)
    assert snapshot.state == "missing" and not root.exists()
    assert judge(root) == roles.Choice(JUDGE, "gpt-6.2-sol", "openai_judge_low", "built-in")
    assert roles.needs_check(JUDGE, scope="project-a", snapshot=snapshot, now=NOW) == "missing: no verified record"
    assert roles.load(None).state == "unbound" and not root.exists()


def test_reading_changes_no_permissions_and_no_bytes(root):
    path = root / roles.FILE_NAME
    data = write(root, document({JUDGE: entry()}))
    os.chmod(path, 0o644)
    before = (path.stat().st_mode, path.stat().st_mtime_ns, oct(root.stat().st_mode))
    assert roles.load(root).state == "read" and judge(root).source == "models.json"
    assert (path.stat().st_mode, path.stat().st_mtime_ns, oct(root.stat().st_mode)) == before
    assert path.read_bytes() == data and sorted(p.name for p in root.iterdir()) == [roles.FILE_NAME]


@pytest.mark.parametrize("age,reason", [
    (timedelta(days=29, hours=23, minutes=59, seconds=59), None),
    (timedelta(days=30), "stale: checked 30 days ago"),
    (timedelta(days=-1), "the check date lies in the future"),
])
def test_a_record_holds_for_thirty_days_and_age_never_blocks_the_choice(root, age, reason):
    write(root, document({JUDGE: entry(model=NEW_SOL, checked=NOW - age)}))
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) == reason
    assert judge(root).model == NEW_SOL  # a stale or odd date still runs the last allowed choice
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW, incompatible=True) == \
        "a model compatibility error contradicts the record"


@pytest.mark.parametrize("text,reason", [
    ("{not json", "is damaged"),
    ('{"schema_version": 1, "entries": {}, "entries": {}, "retirements": {}}', "appears twice"),
    (json.dumps(document() | {"schema_version": 2}), "schema_version 2 is not supported"),
    (json.dumps(document() | {"schema_version": True}), "schema_version True"),
    (json.dumps(document() | {"extra": 1}), "exactly schema_version, entries and retirements"),
    (json.dumps([document()]), "top level must be an object"),
    (json.dumps({"schema_version": 1, "entries": [], "retirements": {}}), "must be objects"),
    ('{"schema_version": 1, "entries": {}, "retirements": {}, "x": NaN}', "NaN is not a JSON number"),
    (json.dumps(document()) + " " * roles.MAX_BYTES, "larger than"),
    (b"\xff\xfe".decode("latin-1"), "is damaged"),
])
def test_damage_is_never_read_as_absence(root, text, reason):
    path = root / roles.FILE_NAME
    path.write_bytes(text.encode("latin-1") if text.startswith("\xff") else text.encode("utf-8"))
    before = path.read_bytes()
    snapshot = roles.load(root)
    assert snapshot.state == "damaged" and reason in snapshot.error
    with pytest.raises(roles.RoleError, match="stops until the file is repaired, keeping its retirements"):
        judge(root)
    assert judge(root, explicit="gpt-6.2-sol").note.startswith("retirements unchecked")  # manual setting works
    outcome = roles.update(root, judge_check(), base=snapshot, now=NOW)
    assert outcome.status == "not_written" and "left as it is" in outcome.message
    assert path.read_bytes() == before


def test_a_link_or_a_directory_in_place_of_the_file_is_damage(root, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(document()), encoding="utf-8")
    try:
        (root / roles.FILE_NAME).symlink_to(target)
    except OSError:
        pytest.skip("this platform does not let the test create a symbolic link")
    assert "symbolic link" in roles.load(root).error
    (root / roles.FILE_NAME).unlink()
    (root / roles.FILE_NAME).mkdir()
    assert roles.load(root).state == "damaged"


@pytest.mark.parametrize("change,reason", [
    ({"command": "rm -rf ~"}, "fields no code reads: command"),
    ({"api_key": "sk-x"}, "fields no code reads: api_key"),
    ({"base_url": "https://example.com/v1"}, "fields no code reads: base_url"),
    ({"parameters": {"temperature": 2}}, "fields no code reads: parameters"),
    ({"model": "gpt-6.2-sol; rm -rf /"}, "is not a model ID of openai.direct"),
    ({"model": "openai/gpt-6.2-sol"}, "is not a model ID of openai.direct"),
    ({"profile": "anything_goes"}, "profile 'anything_goes'"),
    ({"profile": ["openai_judge_low"]}, "profile ['openai_judge_low']"),
    ({"profile": {"openai_judge_low": 1}}, "profile {'openai_judge_low': 1}"),
    ({"previous": {"model": "gpt-6.1-sol", "profile": ["openai_judge_low"], "checked_at": "2026-12-01T12:00:00Z",
                   "source": OPENAI_DOCS + "gpt-6.1-sol"}}, "previous profile ['openai_judge_low']"),
    ({"scope": "sk-proj-0123456789"}, "never a secret or an address"),
    ({"scope": "https://api.example.com"}, "never a secret or an address"),
    ({"checked_at": "2026-12-15T13:00:00+01:00"}, "is not a UTC time"),
    ({"checked_at": "2026-12-15"}, "is not a UTC time"),
    ({"source": "http://developers.openai.com/api/docs/models"}, "official documentation"),
    ({"source": "https://developers.openai.com.example.net/x"}, "official documentation"),
    ({"source": "https://user:pw@developers.openai.com/x"}, "official documentation"),
    ({"source": "https://developers.openai.com/x?next=https://evil.example"}, "official documentation"),
    ({"source": "https://platform.claude.com/docs/en/about-claude/models"}, "official documentation"),
    ({"candidate": {"model": "gpt-7-sol", "reason": "new generation", "run": "now"}}, "fields no code reads: run"),
    ({"price": {"input": float("inf"), "output": 1, "unit": roles.PRICE_UNIT, "checked_at": "2026-12-15T12:00:00Z"}},
     "is damaged"),
    ({"price": {"input": 1, "output": 1, "unit": "eur", "checked_at": "2026-12-15T12:00:00Z"}}, "usd_per_1m_tokens"),
])
def test_a_bad_record_stops_only_its_own_role(root, change, reason):
    bad = {**entry(), **change}
    write(root, document({JUDGE: bad, RESPONDER: entry(model="gpt-6-luna", profile="openai_responder_none")}))
    snapshot = roles.load(root)
    if snapshot.state == "damaged":  # a value JSON cannot hold, such as Infinity
        assert reason in snapshot.error
        return
    assert reason in snapshot.problems[JUDGE], snapshot.problems
    with pytest.raises(roles.RoleError, match="Its automatic choice stops"):
        judge(root)
    assert roles.choose(RESPONDER, scope="project-a", root=root, now=NOW).source == "models.json"
    assert roles.choose(OCR, scope="project-a", root=root, now=NOW).model == "claude-sonnet-5-5"


@pytest.mark.parametrize("literal", [str(10 ** 309), "9" * 4301, "-" + "9" * 4301])
def test_an_oversized_integer_price_is_an_invalid_price_not_an_abort(root, literal):
    """A JSON integer too large for a float (10**309) is an invalid price, like a negative one, and so
    is one longer than Python converts to an integer (4,301 digits): the reader marks that record
    unusable and serves every other lookup, an explicit one included, and the writer never rewrites
    the literal and answers not_written instead of raising. Ordinary integer and float rates stay valid."""
    huge = {"input": "HUGE", "output": 1, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)}
    responder = entry(model="gpt-6-luna", profile="openai_responder_none",
                      price={"input": 1, "output": 2.5, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)})
    write(root, json.dumps(document({JUDGE: entry(price=huge), RESPONDER: responder})).replace('"HUGE"', literal))
    snapshot = roles.load(root)
    assert snapshot.state == "read", snapshot.error
    assert "a price is a finite number at least 0" in snapshot.problems[JUDGE]
    assert roles.price(snapshot.entries[RESPONDER]["price"]) == roles.Price(1.0, 2.5)
    assert roles.choose(RESPONDER, scope="project-a", root=root, now=NOW).source == "models.json"
    assert judge(root, explicit="gpt-6.2-sol").model == "gpt-6.2-sol"
    neighbour = roles.Check(role=RESPONDER, scope="project-a", model="gpt-6-luna", source=OPENAI_DOCS + "gpt-6-luna",
                            available=True, modes=frozenset({"generation", "picker"}))
    assert roles.update(root, neighbour, base=snapshot, now=NOW).status in ("written", "not_written")
    assert literal in (root / roles.FILE_NAME).read_text(encoding="utf-8")  # written back as it stood, or kept
    assert roles.load(root).problems[JUDGE] == snapshot.problems[JUDGE]
    (root / roles.FILE_NAME).unlink()
    for bad in (roles.Price(10 ** 309, 1.0), roles.Price(10 ** 4300, 1.0),
                roles.Price(1.0, 1.0, cache_read=-(10 ** 400))):
        refused = roles.update(root, judge_check(prices={"gpt-6.2-sol": PRICE, NEW_SOL: bad}), base=roles.load(root),
                               now=NOW)
        assert refused.status == "not_written" and "a price is a finite number at least 0" in refused.message
    assert not (root / roles.FILE_NAME).exists()
    whole = judge_check(prices={"gpt-6.2-sol": roles.Price(2, 10), NEW_SOL: roles.Price(2, 10)})
    assert roles.update(root, whole, base=roles.load(root), now=NOW).status == "written"


@pytest.mark.parametrize("digits,status", [(640, "written"), (641, "not_written")])
def test_an_integer_of_640_digits_is_written_back_and_one_of_641_keeps_the_file(root, digits, status):
    """The reader converts an integer of up to 640 digits, as many as every Python process converts,
    and the writer writes it back as it stood; it reads one of 641 as the infinity it spells, which the
    writer cannot write back, so a write beside it answers not_written and the file keeps the literal."""
    literal = "9" * digits
    huge = {"input": "HUGE", "output": 1, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)}
    data = write(root, json.dumps(document({JUDGE: entry(price=huge)})).replace('"HUGE"', literal))
    snapshot = roles.load(root)
    assert snapshot.state == "read" and "a price is a finite number at least 0" in snapshot.problems[JUDGE]
    neighbour = roles.Check(role=RESPONDER, scope="project-a", model="gpt-6-luna", source=OPENAI_DOCS + "gpt-6-luna",
                            available=True, modes=frozenset({"generation", "picker"}))
    outcome = roles.update(root, neighbour, base=snapshot, now=NOW)
    assert outcome.status == status, outcome.message
    after = roles.load(root)
    assert after.problems[JUDGE] == snapshot.problems[JUDGE]
    if status == "written":
        assert after.document["entries"][JUDGE]["price"]["input"] == int(literal) and RESPONDER in after.entries
    else:
        assert "Infinity is not a JSON number" in outcome.message and (root / roles.FILE_NAME).read_bytes() == data


def test_a_rate_above_a_million_dollars_is_an_invalid_price(root):
    """A rate is at most MAX_RATE, a million dollars per million tokens, so a valid rate is never
    spelled longer than the size bound allows (test_a_file_at_every_bound_still_fits): a 309-digit
    integer, finite as a float, is refused by the reader and the writer alike."""
    stated = {"input": 10 ** 308, "output": 1, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)}
    write(root, document({JUDGE: entry(price=stated)}))
    problem = roles.load(root).problems.get(JUDGE)
    assert problem is not None and "at most 1000000 USD per 1M tokens" in problem, problem
    (root / roles.FILE_NAME).unlink()
    for bad in (roles.Price(2.0, roles.MAX_RATE + 1), roles.Price(1e7, 10.0), roles.Price(2.0, 10.0, cache_read=1e300)):
        refused = roles.update(root, judge_check(prices={"gpt-6.2-sol": PRICE, NEW_SOL: bad}), base=roles.load(root),
                               now=NOW)
        assert refused.status == "not_written" and "at most 1000000" in refused.message, refused.message
    assert not (root / roles.FILE_NAME).exists()
    for good in (0, roles.MAX_RATE, float(roles.MAX_RATE), LONGEST_RATE):
        assert roles._rate(good) == good


def test_unknown_roles_and_unreadable_retirements_are_reported_where_they_bind(root):
    write(root, document({"openai.direct.chat": entry(), RESPONDER: entry(model="gpt-6-luna",
                                                                           profile="openai_responder_none")},
                         {"openai": {"direct": {"gpt-4o": {"retires_at": "soon"}}}}))
    snapshot = roles.load(root)
    assert "no such role" in snapshot.problems["openai.direct.chat"]
    assert "retirements of openai.direct" in snapshot.problems[RESPONDER]  # its constraints are unknown
    with pytest.raises(roles.RoleError):
        roles.choose(RESPONDER, scope="project-a", root=root, now=NOW)
    assert roles.choose(DELEGATE, scope="codex", root=root, now=NOW).model == "gpt-6.2-sol"  # another channel


def test_a_damaged_retirement_keeps_the_valid_ones_of_its_channel(root):
    """One malformed retirement beside an effective one: the channel is incomplete, so its automatic
    choices stop, but the valid retirement still forbids its model to an explicit choice, as in a fresh
    process with nothing retired locally, and an unrelated explicit model runs with the warning."""
    effective = {"retires_at": roles.stamp(NOW - timedelta(days=1)), "source": OPENAI_DOCS + "gpt-4o",
                 "checked_at": roles.stamp(NOW)}
    write(root, document({}, {"openai": {"direct": {"gpt-4o": effective, "gpt-4.1": {"retires_at": "soon"},
                                                    "gpt-4.5": "retired"}}}))
    snapshot = roles.load(root)
    assert snapshot.state == "read" and ("openai", "direct", "gpt-4o") in snapshot.retirements
    problem = roles.retirements_problem(snapshot, "openai", "direct")
    assert problem.startswith("the retirements of openai.direct are incomplete") and "2 of 3" in problem, problem
    with pytest.raises(roles.RoleError, match="gpt-4o was retired"):
        judge(root, explicit="gpt-4o")
    unrelated = judge(root, explicit="gpt-6.1-sol")
    assert unrelated.model == "gpt-6.1-sol" and unrelated.note.startswith("retirements unchecked: the retirements")
    with pytest.raises(roles.RoleError, match="incomplete"):
        judge(root)  # the automatic choice stops on the incomplete channel
    assert roles.choose(DELEGATE, scope="codex", root=root, now=NOW).model == "gpt-6.2-sol"  # another channel


# --- trusted roots ---------------------------------------------------------------------------------

def test_the_state_directory_is_the_installation_s_and_refuses_a_relative_override(tmp_path, monkeypatch, home):
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(tmp_path / "service"))
    assert roles.installation_state_dir() == state.state_dir() == (tmp_path / "service").resolve()
    monkeypatch.delenv("AGENTS_SERVICE_DIR")
    installed = installation(home / ".agents-core")  # where install.sh clones by default
    assert roles.installation_state_dir(installation=installed) == state.default_state_dir(installed)
    for relative in ("state", "./state", "../state"):
        with pytest.raises(roles.UnboundError, match="absolute"):
            roles.installation_state_dir({"AGENTS_SERVICE_DIR": relative})
        assert roles.standalone_root({"AGENTS_SERVICE_DIR": relative}) is None
    with pytest.raises(roles.UnboundError, match="absolute"):
        roles.installation_state_dir({}, installation="relative/checkout")
    expanded = Path("~").expanduser() / "agents-state"
    assert roles.installation_state_dir({"AGENTS_SERVICE_DIR": "~/agents-state"}) == expanded.resolve()


def test_another_working_directory_never_redirects_a_read_or_a_write(root, tmp_path, monkeypatch):
    elsewhere = tmp_path / "project"
    elsewhere.mkdir()
    write(elsewhere, document({JUDGE: entry(model="gpt-6.1-sol")}))
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(root))
    assert roles.standalone_root() == root.resolve()
    assert judge(roles.standalone_root()).model == "gpt-6.2-sol"
    outcome = roles.update(roles.standalone_root(), judge_check(), base=roles.load(root), now=NOW)
    assert outcome.status == "written"
    assert json.loads((elsewhere / roles.FILE_NAME).read_text())["entries"][JUDGE]["model"] == "gpt-6.1-sol"


def test_a_project_env_loaded_later_cannot_redirect_a_standalone_write(root, tmp_path, monkeypatch):
    """Evals and OCR fix the root before they load a project .env; what the .env sets afterwards,
    an absolute path or a relative one, changes nothing."""
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(root))
    fixed = roles.standalone_root()
    other = tmp_path / "from-dotenv"
    other.mkdir()
    for value in (str(other), "relative/state"):
        monkeypatch.setenv("AGENTS_SERVICE_DIR", value)  # what load_dotenv(override=True) would do
        assert roles.update(fixed, judge_check(), base=roles.load(fixed), now=NOW).status == "written"
    assert sorted(path.name for path in other.iterdir()) == []
    assert roles.load(root).entries[JUDGE]["model"] == NEW_SOL


def test_a_symbolic_link_cannot_redirect_a_write(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / roles.FILE_NAME
    data = write(outside, document())
    try:
        (root / roles.FILE_NAME).symlink_to(target)
        linked_root = tmp_path / "linked-state"
        linked_root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not let the test create a symbolic link")
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "not_written"
    refused = roles.update(linked_root, judge_check(), base=roles.load(linked_root), now=NOW)
    assert refused.status == "not_written" and "no trusted state directory" in refused.message
    assert target.read_bytes() == data and sorted(path.name for path in outside.iterdir()) == [roles.FILE_NAME]


def test_a_run_bound_to_no_installation_keeps_built_ins_and_writes_nowhere(tmp_path, monkeypatch, home):
    """A checkout with no installation to find (no shared service of its own, nothing at
    ~/.agents-core) reads built-in values, and update, retire and rollback write nothing anywhere."""
    monkeypatch.delenv("AGENTS_SERVICE_DIR")
    checkout = installation(tmp_path / "unrelated-checkout")
    with pytest.raises(roles.UnboundError, match="no installation found"):
        roles.installation_state_dir(installation=checkout)
    assert roles.standalone_root(installation=checkout) is None
    assert judge(None) == roles.Choice(JUDGE, "gpt-6.2-sol", "openai_judge_low", "built-in")
    assert roles.needs_check(JUDGE, scope="project-a", root=None).startswith("no trusted installation")
    unbound = roles.load(None)
    for outcome in (roles.update(None, judge_check(), base=unbound, now=NOW),
                    roles.retire(None, "openai", "direct", "gpt-4o", retires_at=NOW, source=OPENAI_DOCS + "gpt-4o",
                                 base=unbound, now=NOW),
                    roles.rollback(None, JUDGE, scope="project-a", base=unbound, now=NOW)):
        assert outcome.status == "not_written" and "no trusted installation" in outcome.message
    assert not state.default_state_dir(checkout).exists() and list(home.iterdir()) == []


@pytest.mark.parametrize("shared_service", [False, True])
def test_two_checkouts_of_one_installation_share_its_file(tmp_path, monkeypatch, home, shared_service):
    """Without AGENTS_SERVICE_DIR, the installation, a clone and a worktree of it all read one
    models.json: the installation's, at ~/.agents-core or where its shared service records it. No
    checkout derives a state directory of its own. Only the installation's code writes that file:
    run from a worktree, which this test's own code is, the writer refuses and writes nothing; the
    installation's writer records the check, which the clone's evals then read."""
    monkeypatch.delenv("AGENTS_SERVICE_DIR")
    service = tmp_path / "service-state" if shared_service else None
    installed = installation(home / ".agents-core", service=service)
    root = service.resolve() if shared_service else state.default_state_dir(installed)
    root.mkdir(parents=True, exist_ok=True)  # the daemon or the installer made it
    clone, worktree = installation(tmp_path / "clone"), installation(tmp_path / "worktree")
    assert {roles.installation_state_dir(installation=tree) for tree in (installed, clone, worktree)} == {root}
    assert roles.standalone_root(installation=clone) == root
    before = sorted(path.name for path in root.iterdir())
    refused = roles.update(roles.installation_state_dir(installation=worktree), judge_check(), base=roles.load(root),
                           now=NOW)
    assert refused.status == "not_written" and f"run the writer in {installed} with its Python" in refused.message
    assert sorted(path.name for path in root.iterdir()) == before  # no file, no lock
    monkeypatch.setattr(roles.runtime_paths, "runtime_root", lambda: installed)  # the installation's own code
    written = roles.update(roles.installation_state_dir(installation=installed), judge_check(), base=roles.load(root),
                           now=NOW)
    assert written.status == "written"
    assert judge(roles.standalone_root(installation=clone)).model == NEW_SOL
    assert not state.default_state_dir(clone).exists() and not state.default_state_dir(worktree).exists()


def test_only_the_code_of_the_installation_that_owns_the_state_directory_writes(tmp_path, root):
    """The installation a state directory's shared service records owns it: its code, which every
    reader of the file runs, writes there, and any other code (another checkout, a version that may
    read fields the installation's reader refuses) answers not_written for update, retire and
    rollback alike, leaving the file as it was. A record that names no installation refuses too; a
    directory no installation claims, such as the test's own, stays writable."""
    record = root / roles.SERVICE_RECORD
    record.write_text(json.dumps({"installation": str(ROOT)}), encoding="utf-8")  # this code's own service
    assert roles.writer_refusal(root) is None
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "written"
    data = (root / roles.FILE_NAME).read_bytes()
    elsewhere = tmp_path / "installed"
    record.write_text(json.dumps({"installation": str(elsewhere)}), encoding="utf-8")
    for outcome in (roles.update(root, judge_check(model="gpt-6.48-sol"), base=roles.load(root), now=NOW),
                    roles.retire(root, "openai", "direct", "gpt-4o", retires_at=NOW, source=OPENAI_DOCS + "gpt-4o",
                                 base=roles.load(root), now=NOW),
                    roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)):
        assert outcome.status == "not_written", outcome
        assert f"belongs to the installation in {elsewhere}" in outcome.message
        assert f"run the writer in {elsewhere} with its Python" in outcome.message
    assert (root / roles.FILE_NAME).read_bytes() == data
    for broken, reason in (("{", "cannot be read"), (json.dumps({"installation": "relative/tree"}), "names no"),
                           (json.dumps(["not", "an", "object"]), "names no")):
        record.write_text(broken, encoding="utf-8")
        refused = roles.update(root, judge_check(model="gpt-6.48-sol"), base=roles.load(root), now=NOW)
        assert refused.status == "not_written" and reason in refused.message
    assert (root / roles.FILE_NAME).read_bytes() == data
    record.unlink()
    assert roles.writer_refusal(root) is None  # no installation claims it


def test_a_shared_service_counts_only_for_the_installation_it_names(tmp_path, monkeypatch, home):
    """An installation elsewhere with its own shared service keeps its own state directory; a marker
    copied with a checkout, or one naming a relative directory, is never followed."""
    monkeypatch.delenv("AGENTS_SERVICE_DIR")
    custom = installation(tmp_path / "custom", service=tmp_path / "custom-state")
    assert roles.installation_state_dir(installation=custom) == (tmp_path / "custom-state").resolve()
    copied = installation(tmp_path / "copied", service=tmp_path / "other-state", owner=tmp_path / "original")
    with pytest.raises(roles.UnboundError, match="no installation found"):
        roles.installation_state_dir(installation=copied)
    relative = installation(tmp_path / "relative")
    (relative / "data").mkdir()
    (relative / "data" / ".shared-service.json").write_text(json.dumps({"directory": "state"}), encoding="utf-8")
    elsewhere = tmp_path / "cwd"
    (elsewhere / "state").mkdir(parents=True)
    (elsewhere / "state" / "service.json").write_text(json.dumps({"installation": str(relative)}), encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    with pytest.raises(roles.UnboundError, match="no installation found"):
        roles.installation_state_dir(installation=relative)
    installed = installation(home / ".agents-core")
    assert roles.installation_state_dir(installation=copied) == state.default_state_dir(installed)


def test_the_writer_never_creates_a_state_directory(tmp_path):
    """A state directory that does not exist yet is refused, never created: no checkout can start a
    second models.json for its installation."""
    absent = tmp_path / "absent" / "state"
    base = roles.load(absent)
    for outcome in (roles.update(absent, judge_check(), base=base, now=NOW),
                    roles.retire(absent, "openai", "direct", "gpt-4o", retires_at=NOW, source=OPENAI_DOCS + "gpt-4o",
                                 base=base, now=NOW),
                    roles.rollback(absent, JUDGE, scope="project-a", base=base, now=NOW)):
        assert outcome.status == "not_written" and "does not exist, and the writer creates none" in outcome.message
    assert not (tmp_path / "absent").exists()


# --- the trusted writer ----------------------------------------------------------------------------

def test_a_check_without_a_change_of_model_moves_only_the_date(root):
    write(root, document({JUDGE: entry(checked=NOW - timedelta(days=40),
                                       candidate={"model": "gpt-7-sol", "reason": "another generation"})}))
    before = roles.load(root)
    outcome = roles.update(root, judge_check(model="gpt-6.2-sol"), base=before, now=NOW)
    assert outcome.status == "written" and "without a change of model" in outcome.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["checked_at"], record["candidate"]["model"]) == \
        ("gpt-6.2-sol", "2026-12-15T12:00:00Z", "gpt-7-sol")
    assert record["available_at"] == "2026-12-15T12:00:00Z" and record["price"]["input"] == 2.0
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) is None


def test_a_price_may_state_the_cache_rates(root):
    """A price may carry cached input (cache_read) and cache writes (cache_creation) beside input and
    output, as the evals' price table names them: each a finite number at least 0, absent or null
    when the documentation states none. The writer records the rates a check confirmed, and a cache
    rate that rises holds a change like any other rate."""
    stated = {"input": 2.0, "output": 10.0, "unit": roles.PRICE_UNIT, "checked_at": "2026-12-15T12:00:00Z",
              "cache_read": 0.2, "cache_creation": None}
    write(root, document({JUDGE: entry(price=stated)}))
    snapshot = roles.load(root)
    assert not snapshot.problems and judge(root).source == "models.json"
    assert roles.price(snapshot.entries[JUDGE]["price"]) == roles.Price(2.0, 10.0, cache_read=0.2)
    for bad in ({"cache_read": -0.1}, {"cache_creation": "0.5"}, {"cache_read": True}, {"cache_write": 1.0}):
        write(root, document({JUDGE: entry(price={**stated, **bad})}))
        assert JUDGE in roles.load(root).problems, bad
    (root / roles.FILE_NAME).unlink()
    cached = roles.Price(2.0, 10.0, cache_read=0.2, cache_creation=2.5)
    check = judge_check(prices={"gpt-6.2-sol": cached, NEW_SOL: cached})
    assert roles.update(root, check, base=roles.load(root), now=NOW).status == "written"
    written = roles.load(root).entries[JUDGE]["price"]
    assert (written["cache_read"], written["cache_creation"]) == (0.2, 2.5)
    dearer = judge_check(model="gpt-6.48-sol", prices={NEW_SOL: cached,
                                                       "gpt-6.48-sol": roles.Price(2.0, 10.0, cache_read=0.3)})
    held = roles.update(root, dearer, base=roles.load(root), now=NOW)
    assert "price rises" in held.message and judge(root).model == NEW_SOL


def test_a_check_of_another_model_never_renews_the_model_in_use(root):
    """A check that verified another model, here one without the grader mode, records it as the
    candidate and renews nothing of the model in use: its date and page stay, so needs_check still asks
    for a check of it, and a built-in model no check confirmed is recorded unchecked. Neither does a
    check of a retired model. A check of the model in use renews both as before."""
    old = entry(checked=NOW - timedelta(days=40))
    write(root, document({JUDGE: old}))
    held = roles.update(root, judge_check(modes=frozenset({"pairwise"})), base=roles.load(root), now=NOW)
    assert "waits as the candidate" in held.message
    record = roles.load(root).entries[JUDGE]
    assert (record["checked_at"], record["source"], record["candidate"]["model"]) == (
        old["checked_at"], old["source"], NEW_SOL)
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW).startswith("stale")
    roles.retire(root, "openai", "direct", "gpt-6.48-sol", retires_at=NOW, source=OPENAI_DOCS + "gpt-6.48-sol",
                 base=roles.load(root), now=NOW)
    gone = roles.update(root, judge_check(model="gpt-6.48-sol"), base=roles.load(root), now=NOW)
    assert "was retired" in gone.message and roles.load(root).entries[JUDGE]["checked_at"] == old["checked_at"]
    (root / roles.FILE_NAME).unlink()
    roles.update(root, judge_check(modes=frozenset({"pairwise"})), base=roles.load(root), now=NOW)
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["checked_at"]) == ("gpt-6.2-sol", roles.UNCHECKED)
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW).startswith("unverified")
    assert judge(root).note.startswith("not checked: no check has confirmed it")
    renewed = roles.update(root, judge_check(model="gpt-6.2-sol"), base=roles.load(root), now=NOW)
    assert "without a change of model" in renewed.message
    assert roles.load(root).entries[JUDGE]["checked_at"] == roles.stamp(NOW)
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) is None


def test_a_held_candidate_says_how_to_renew_the_model_in_use(root):
    """A check that holds the newest model as the candidate verifies nothing of the model in use, which
    stays unverified however often that check is repeated: the message says so and names the check that
    renews it, as the rule of the routing protocol does. A retired model in use is not offered."""
    dear = judge_check(model="gpt-6.3-sol", prices={"gpt-6.2-sol": PRICE, "gpt-6.3-sol": roles.Price(3.0, 12.0)})
    for day in (0, 1):
        held = roles.update(root, dear, base=roles.load(root), now=NOW + timedelta(days=day))
        assert "waits as the candidate" in held.message and "price rises" in held.message
        assert held.message.endswith(
            "gpt-6.2-sol stays unverified by this check: a check of gpt-6.2-sol itself renews its date"), held.message
        assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW).startswith("unverified")
    renewed = roles.update(root, judge_check(model="gpt-6.2-sol"), base=roles.load(root), now=NOW)
    assert "without a change of model" in renewed.message
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) is None
    assert roles.load(root).entries[JUDGE]["candidate"]["model"] == "gpt-6.3-sol"
    rule = " ".join(protocol_text.part("models", "full").split())
    assert "only a check of the model in use renews its date" in rule
    roles.retire(root, "openai", "direct", "gpt-6.2-sol", retires_at=NOW, source=OPENAI_DOCS + "gpt-6.2-sol",
                 base=roles.load(root), now=NOW)
    gone = roles.update(root, judge_check(model="gpt-6.48-sol", stable=False), base=roles.load(root), now=NOW)
    assert "waits as the candidate" in gone.message and "renews its date" not in gone.message


@pytest.mark.parametrize("change,reason", [
    (dict(available=False), "availability for this scope unconfirmed"),
    (dict(modes=frozenset({"pairwise"})), "modes not verified: grader"),
])
def test_a_check_of_the_model_in_use_that_verifies_less_moves_nothing(root, change, reason):
    write(root, document({JUDGE: entry(checked=NOW - timedelta(days=40))}))
    before = roles.load(root)
    outcome = roles.update(root, judge_check(model="gpt-6.2-sol", **change), base=before, now=NOW)
    assert outcome.status == "not_written" and reason in outcome.message
    assert roles.load(root).entries[JUDGE] == before.entries[JUDGE]
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) is not None


@pytest.mark.parametrize("change,reason", [
    (dict(model="gpt-7-sol"), "another generation or series"),
    (dict(model="gpt-6.3-astra"), "another generation or series"),
    (dict(model="gpt-6.1-sol"), "not newer than the model in use"),
    (dict(stable=False), "not a stable release"),
    (dict(available=False), "availability for this scope unconfirmed"),
    (dict(modes=frozenset({"pairwise"})), "modes not verified: grader"),
    (dict(prices={}), "price unconfirmed"),
    (dict(prices={"gpt-6.2-sol": PRICE, NEW_SOL: roles.Price(2.5, 10.0)}), "price rises"),
    (dict(explicit=True), "an explicit choice pins this role"),
])
def test_a_change_the_rules_do_not_allow_waits_as_the_candidate(root, change, reason):
    check = judge_check(**change)
    outcome = roles.update(root, check, base=roles.load(root), now=NOW)
    assert outcome.status == "written" and reason in outcome.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["candidate"]["model"]) == ("gpt-6.2-sol", check.model)
    assert reason in record["candidate"]["reason"]
    choice = judge(root)
    assert choice.model == "gpt-6.2-sol" and f"candidate {check.model}" in choice.note  # never executed


def test_a_paid_update_is_priced_against_the_model_the_consumer_runs(root):
    """A record whose model is retired no longer runs: choose falls back to the built-in model, so an
    update is priced against that model, never against the retired record. Without the built-in's
    price, or with no model left to run, the newer model waits for the owner."""
    dear, offered = roles.Price(5.0, 20.0), roles.Price(4.0, 15.0)
    gone = {"retires_at": roles.stamp(NOW - timedelta(days=1)), "source": OPENAI_DOCS + "gpt-6.3-sol",
            "checked_at": roles.stamp(NOW)}
    stored = {"input": 5.0, "output": 20.0, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)}
    write(root, document({JUDGE: entry(model="gpt-6.3-sol", price=stored)},
                         {"openai": {"direct": {"gpt-6.3-sol": gone}}}))
    assert judge(root).model == "gpt-6.2-sol"  # the consumer runs the built-in model, at 2 and 10
    every = {"gpt-6.3-sol": dear, "gpt-6.2-sol": PRICE, "gpt-6.4-sol": offered}
    held = roles.update(root, judge_check(model="gpt-6.4-sol", prices=every), base=roles.load(root), now=NOW)
    assert held.status == "written" and "price rises" in held.message, held.message
    assert judge(root).model == "gpt-6.2-sol"
    unknown = roles.update(root, judge_check(model="gpt-6.4-sol", prices={"gpt-6.3-sol": dear, "gpt-6.4-sol": offered}),
                           base=roles.load(root), now=NOW)
    assert "price unconfirmed" in unknown.message and judge(root).model == "gpt-6.2-sol"
    roles.retire(root, "openai", "direct", "gpt-6.2-sol", retires_at=NOW - timedelta(hours=1),
                 source=OPENAI_DOCS + "gpt-6.2-sol", base=roles.load(root), now=NOW)
    nothing = roles.update(root, judge_check(model="gpt-6.4-sol", prices=every), base=roles.load(root), now=NOW)
    assert "price unconfirmed" in nothing.message and "no model of the role runs" in nothing.message
    with pytest.raises(roles.RoleError, match="built-in gpt-6.2-sol"):
        judge(root)  # nothing runs until the owner decides
    decided = roles.update(root, judge_check(model="gpt-6.4-sol", prices=every, **OWNER), base=roles.load(root),
                           now=NOW)
    assert decided.status == "written" and judge(root).model == "gpt-6.4-sol"


def test_the_owner_s_decision_applies_a_held_candidate_through_data_alone(root):
    roles.update(root, judge_check(model="gpt-7-sol"), base=roles.load(root), now=NOW)
    approved = judge_check(model="gpt-7-sol", prices={}, **OWNER)
    assert roles.update(root, approved, base=roles.load(root), now=NOW).status == "written"
    assert judge(root).model == "gpt-7-sol"
    unavailable = roles.update(root, judge_check(model="gpt-7.1-sol", available=False, **OWNER),
                               base=roles.load(root), now=NOW)
    assert "availability" in unavailable.message and judge(root).model == "gpt-7-sol"


def test_an_approval_carries_the_owner_s_words_which_the_record_keeps(root):
    """approved=True is the agent's own flag: without the owner's decision as text, who decided and
    their words quoted, it answers not_written. With it the record keeps the decision and its time,
    the choice shows it, and the model replaced stays the previous one, so the owner can roll back."""
    first = roles.update(root, judge_check(model="gpt-6.3-sol", prices={"gpt-6.2-sol": PRICE, "gpt-6.3-sol": PRICE}),
                         base=roles.load(root), now=NOW)
    assert first.status == "written" and "approval" not in roles.load(root).entries[JUDGE]
    data = (root / roles.FILE_NAME).read_bytes()
    for options, reason in (({"approved": True}, "approved=True needs the owner's decision as text"),
                            ({**OWNER, "decision": "   "}, "decision quotes the owner's words"),
                            ({**OWNER, "approved_by": "line one\nline two"}, "approved_by names who decided"),
                            ({**OWNER, "decision": "x" * (roles.DECISION_BYTES + 1)}, "at most 400 bytes"),
                            ({**OWNER, "decision": "use sk-proj-0123456789abcdef as the key"}, "like a key"),
                            ({"approved_by": "the owner", "decision": "yes"}, "which needs approved=True")):
        refused = roles.update(root, judge_check(model="gpt-7-sol", prices={}, **options), base=roles.load(root),
                               now=NOW)
        assert refused.status == "not_written" and reason in refused.message, (options, refused.message)
        assert (root / roles.FILE_NAME).read_bytes() == data
    decided = roles.update(root, judge_check(model="gpt-7-sol", prices={}, **OWNER), base=roles.load(root), now=NOW)
    assert decided.status == "written" and decided.message.endswith(", as the owner decided")
    record = roles.load(root).entries[JUDGE]
    assert record["approval"] == {"approved_by": "the owner", "decision": OWNER["decision"],
                                  "approved_at": "2026-12-15T12:00:00Z"}
    assert record["previous"]["model"] == "gpt-6.3-sol"
    assert judge(root).approval == record["approval"] and judge(root, scope="project-b").approval is None
    later = roles.update(root, judge_check(model="gpt-7-sol"), base=roles.load(root), now=NOW + timedelta(days=31))
    assert "without a change of model" in later.message and roles.load(root).entries[JUDGE]["approval"]
    assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    back = roles.load(root).entries[JUDGE]
    assert back["model"] == "gpt-6.3-sol" and "approval" not in back and judge(root).approval is None


def test_a_rollback_to_the_built_in_asks_for_a_new_check(root):
    """The first update away from the built-in model leaves no previous check of it: the rollback
    dates the restored built-in as never checked, so the lead agent verifies it again."""
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "written"
    assert roles.load(root).entries[JUDGE]["previous"] is None
    assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["checked_at"], record["source"]) == ("gpt-6.2-sol", "1970-01-01T00:00:00Z",
                                                                         OPENAI_DOCS + NEW_SOL)
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW).startswith("unverified")
    assert judge(root).note.startswith("not checked: no check has confirmed it")
    checked = roles.update(root, judge_check(model="gpt-6.2-sol"), base=roles.load(root), now=NOW)
    assert "without a change of model" in checked.message
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW) is None


def test_a_record_whose_previous_model_is_its_own_has_nothing_to_roll_back_to(root):
    """The built-in model a held candidate's check recorded, or a record whose previous model is the one
    it runs, has nothing to roll back to: the rollback answers not_written, spends no hold and keeps the
    record, its candidate and its evidence as they were."""
    dear = judge_check(model="gpt-6.3-sol", prices={"gpt-6.2-sol": PRICE, "gpt-6.3-sol": roles.Price(3.0, 12.0)})
    assert roles.update(root, dear, base=roles.load(root), now=NOW).status == "written"
    previous = {"model": "gpt-6.3-sol", "profile": "openai_judge_low", "source": OPENAI_DOCS + "gpt-6.3-sol",
                "checked_at": roles.stamp(NOW - timedelta(days=5))}
    for setup in (None, entry(model="gpt-6.3-sol", previous=previous)):
        if setup is not None:
            write(root, document({JUDGE: setup}))
        data = (root / roles.FILE_NAME).read_bytes()
        refused = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
        assert refused.status == "not_written" and "nothing to roll back to" in refused.message, refused.message
        assert (root / roles.FILE_NAME).read_bytes() == data
        assert "rolled_back" not in roles.load(root).entries[JUDGE]
    assert judge(root).model == "gpt-6.3-sol"


def test_scopes_never_share_confirmation_price_or_replacement(root):
    """One installation, projects A and B on the direct API, and a CLI channel with the same ID."""
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "written"
    a = judge(root)
    assert (a.model, a.source) == (NEW_SOL, "models.json")
    b = judge(root, scope="project-b")
    assert (b.model, b.source) == ("gpt-6.2-sol", "built-in") and "stays a candidate" in b.note
    assert judge(root, scope=None).model == "gpt-6.2-sol"  # an undeterminable scope borrows nothing
    refused = roles.update(root, judge_check(model="gpt-6.48-sol", scope="project-b"), base=roles.load(root), now=NOW)
    assert refused.status == "not_written" and "belongs to scope project-a" in refused.message
    assert roles.load(root).entries[JUDGE]["model"] == NEW_SOL and roles.load(root).entries[JUDGE]["price"]
    retired = roles.retire(root, "openai", "direct", NEW_SOL, retires_at=NOW, source=OPENAI_DOCS + NEW_SOL,
                           base=roles.load(root), now=NOW)
    assert retired.status == "written"
    assert roles.choose(DELEGATE, scope="codex", root=root, explicit=NEW_SOL, now=NOW).model == NEW_SOL
    with pytest.raises(roles.RoleError, match="retired"):
        judge(root, explicit=NEW_SOL)


def test_a_consumer_without_a_scope_is_asked_only_about_retirements(root):
    """Anthropic evals and OCR, or OpenAI evals without a project, name no scope: no record ever applies
    to them, so needs_check asks only whether the model is retired, never for a full record, and an
    update for them answers not_written instead of raising."""
    for snapshot in (roles.load(root), roles.Snapshot(root, "read", entries={OCR: {"scope": "anthropic-key"}})):
        answer = roles.needs_check(OCR, scope=None, snapshot=snapshot, now=NOW)
        assert answer.startswith("retirements only") and "whether its model is retired" in answer
    signalled = roles.needs_check(OCR, scope=None, root=root, now=NOW, incompatible=True)
    assert signalled.startswith("a model compatibility error: retirements only")
    pages = dict(role=OCR, model="claude-sonnet-5-5", source="https://platform.claude.com/docs/en/about-claude/models",
                 available=True, modes=frozenset({"page"}))
    unscoped = roles.update(root, roles.Check(scope=None, **pages), base=roles.load(root), now=NOW)
    assert unscoped.status == "not_written" and "a consumer without a scope takes no record" in unscoped.message
    secret = roles.update(root, roles.Check(scope="sk-proj-0123", **pages), base=roles.load(root), now=NOW)
    assert secret.status == "not_written" and "never a secret or an address" in secret.message
    assert not (root / roles.FILE_NAME).exists()
    roles.retire(root, "anthropic", "direct", "claude-sonnet-5-5", retires_at=NOW, source=pages["source"],
                 base=roles.load(root), now=NOW)
    with pytest.raises(roles.RoleError, match="retired"):
        roles.choose(OCR, scope=None, root=root, now=NOW)


def test_a_retirement_outlives_the_replacement_and_blocks_its_rollback(root):
    base = roles.load(root)
    assert roles.update(root, judge_check(), base=base, now=NOW).status == "written"  # A -> B
    assert roles.retire(root, "openai", "direct", "gpt-6.2-sol", retires_at=NOW - timedelta(hours=1),
                        source=OPENAI_DOCS + "gpt-6.2-sol", base=roles.load(root), now=NOW).status == "written"
    assert judge(root).model == NEW_SOL
    refused = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert refused.status == "not_written" and "gpt-6.2-sol was retired" in refused.message
    assert ("openai", "direct", "gpt-6.2-sol") in roles.load(root).retirements
    with pytest.raises(roles.RoleError, match="retired"):
        judge(root, explicit="gpt-6.2-sol")
    with pytest.raises(roles.RoleError, match="built-in gpt-6.2-sol"):
        judge(root, scope="project-b")  # without its own record, B has no allowed model left
    later = roles.update(root, judge_check(model="gpt-6.2-sol"), base=roles.load(root), now=NOW)
    assert "retired" in later.message and judge(root).model == NEW_SOL  # the documentation cannot revive it


def test_a_rollback_holds_over_later_checks_and_other_candidates_until_the_owner_decides(root):
    """A rolled-back model is never applied again by a check, however many follow and whatever other
    candidate one of them records; only the owner's decision applies it, and that ends the hold."""
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "written"
    assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    for days in (31, 62, 93):
        later = NOW + timedelta(days=days)
        again = roles.update(root, judge_check(), base=roles.load(root), now=later)
        assert again.status == "written" and "rolled back earlier" in again.message, days
        assert judge(root, now=later).model == "gpt-6.2-sol"
    other = "gpt-6.48-sol"
    preview = roles.update(root, judge_check(model=other, stable=False), base=roles.load(root), now=NOW)
    record = roles.load(root).entries[JUDGE]
    assert "not a stable release" in preview.message and record["candidate"]["model"] == other
    assert record["rolled_back"] == [NEW_SOL]
    still = roles.update(root, judge_check(), base=roles.load(root), now=NOW + timedelta(days=124))
    assert "rolled back earlier" in still.message and judge(root).model == "gpt-6.2-sol"
    decided = roles.update(root, judge_check(**OWNER), base=roles.load(root), now=NOW)
    assert f"now runs {NEW_SOL}" in decided.message and "rolled_back" not in roles.load(root).entries[JUDGE]


def test_a_rollback_never_releases_a_hold_to_make_room(root):
    """A record holds at most MAX_ROLLED_BACK rolled-back models. A rollback that would push the oldest
    hold out is refused and the file stays as it was, so no rolled-back model comes back without the
    owner's decision, however many are held; the refusal says how the owner frees a place."""
    models = [f"gpt-6.{3 + number}-sol" for number in range(roles.MAX_ROLLED_BACK + 1)]
    for model in models[:-1]:
        applied = roles.update(root, judge_check(model=model, prices={"gpt-6.2-sol": PRICE, model: PRICE}),
                               base=roles.load(root), now=NOW)
        assert applied.status == "written" and judge(root).model == model, applied.message
        back = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
        assert back.status == "written" and judge(root).model == "gpt-6.2-sol"
    assert roles.load(root).entries[JUDGE]["rolled_back"] == models[:-1]
    last = models[-1]
    roles.update(root, judge_check(model=last, prices={"gpt-6.2-sol": PRICE, last: PRICE}), base=roles.load(root),
                 now=NOW)
    data = (root / roles.FILE_NAME).read_bytes()
    refused = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert refused.status == "not_written", refused.message
    assert f"already holds {roles.MAX_ROLLED_BACK} rolled-back models" in refused.message
    assert "approved=True" in refused.message and "by hand" in refused.message
    assert (root / roles.FILE_NAME).read_bytes() == data and judge(root).model == last
    # The oldest hold still binds: a check of that model waits for the owner whatever runs.
    oldest = roles.update(root, judge_check(model=models[0], prices={last: PRICE, models[0]: PRICE}),
                          base=roles.load(root), now=NOW)
    assert "rolled back earlier" in oldest.message and judge(root).model == last


def test_a_hold_on_a_retired_model_takes_no_place(root, monkeypatch):
    """No check applies a retired model, so a hold on one the file records as retired binds nothing:
    it takes none of the MAX_ROLLED_BACK places and the next rollback drops it. A retirement this
    process alone knows, whose write failed, ends no hold, since other processes would not know it."""
    models = [f"gpt-6.{3 + number}-sol" for number in range(roles.MAX_ROLLED_BACK + 1)]
    for model in models[:-1]:
        roles.update(root, judge_check(model=model, prices={"gpt-6.2-sol": PRICE, model: PRICE}), base=roles.load(root),
                     now=NOW)
        assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    for model in models[1:-1]:
        written = roles.retire(root, "openai", "direct", model, retires_at=NOW - timedelta(days=1),
                               source=OPENAI_DOCS + model, base=roles.load(root), now=NOW)
        assert written.status == "written", written.message
    with monkeypatch.context() as patch:
        patch.setattr(roles, "file_lock", _no_lock)
        local = roles.retire(root, "openai", "direct", models[0], retires_at=NOW - timedelta(days=1),
                             source=OPENAI_DOCS + models[0], base=roles.load(root), now=NOW)
    assert local.status == "not_written" and "this process only" in local.message
    last = models[-1]
    roles.update(root, judge_check(model=last, prices={"gpt-6.2-sol": PRICE, last: PRICE}), base=roles.load(root),
                 now=NOW)
    assert judge(root).model == last
    back = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert back.status == "written" and judge(root).model == "gpt-6.2-sol", back.message
    assert roles.load(root).entries[JUDGE]["rolled_back"] == [models[0], last]
    with roles._local_lock:
        roles._local_retirements.clear()  # another process, which reads only the file
    oldest = roles.update(root, judge_check(model=models[0], prices={"gpt-6.2-sol": PRICE, models[0]: PRICE}),
                          base=roles.load(root), now=NOW)
    assert "rolled back earlier" in oldest.message and judge(root).model == "gpt-6.2-sol"


def test_a_rollback_off_a_retired_model_adds_no_hold(root):
    """A rollback off a model the file retires adds no hold for it, since no check applies a retired
    model, and so needs no place for it: beside MAX_ROLLED_BACK live holds it is written and keeps them
    all, where a rollback off a live model is refused (test_a_rollback_never_releases_a_hold_to_make_room)."""
    def apply_and_retire(model):
        roles.update(root, judge_check(model=model, prices={"gpt-6.2-sol": PRICE, model: PRICE}), base=roles.load(root),
                     now=NOW)
        roles.retire(root, "openai", "direct", model, retires_at=NOW - timedelta(days=1), source=OPENAI_DOCS + model,
                     base=roles.load(root), now=NOW)
        assert roles.load(root).entries[JUDGE]["model"] == model and judge(root).model == "gpt-6.2-sol"
    apply_and_retire("gpt-6.3-sol")
    back = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert back.status == "written" and "rolled_back" not in roles.load(root).entries[JUDGE], back.message
    models = [f"gpt-6.{4 + number}-sol" for number in range(roles.MAX_ROLLED_BACK + 1)]
    for model in models[:-1]:
        roles.update(root, judge_check(model=model, prices={"gpt-6.2-sol": PRICE, model: PRICE}), base=roles.load(root),
                     now=NOW)
        assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    assert roles.load(root).entries[JUDGE]["rolled_back"] == models[:-1]
    apply_and_retire(models[-1])
    full = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert full.status == "written", full.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["rolled_back"]) == ("gpt-6.2-sol", models[:-1])


def test_a_passed_retirement_is_never_moved_later(root):
    """A rollback drops a hold on a model whose retirement the file records as passed, and a later date
    would not bring that hold back: retire keeps such a retirement, in the file and in this process, and
    answers not_written with the hand repair, so the rolled-back model never returns without the owner's
    decision. An earlier date of a passed retirement, and a later one of a retirement still ahead, are
    recorded as before."""
    held, other = "gpt-6.3-sol", "gpt-6.4-sol"
    every = {"gpt-6.2-sol": PRICE, held: PRICE, other: PRICE}
    yesterday = NOW - timedelta(days=1)
    for model in (held, other):
        applied = roles.update(root, judge_check(model=model, prices=every), base=roles.load(root), now=NOW)
        assert applied.status == "written" and judge(root).model == model, applied.message
        assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
        if model == held:
            assert roles.retire(root, "openai", "direct", held, retires_at=yesterday, source=OPENAI_DOCS + held,
                                base=roles.load(root), now=NOW).status == "written"
    assert roles.load(root).entries[JUDGE]["rolled_back"] == [other]  # the hold on the retired model is gone
    data = (root / roles.FILE_NAME).read_bytes()
    with roles._local_lock:  # as if another process had retired it: this one knows the date from the file only
        roles._local_retirements.clear()
    later = roles.retire(root, "openai", "direct", held, retires_at=NOW + timedelta(days=90),
                         source=OPENAI_DOCS + held, base=roles.load(root), now=NOW)
    assert later.status == "not_written", later.message
    assert f"{held} on openai.direct retired on {roles.stamp(yesterday)}" in later.message, later.message
    assert "by hand" in later.message and "this process only" not in later.message
    # The hand repair is one edit, as the outcome and the documentation both say: between two saves a
    # rollback drops the hold just added, since the file still records the passed date.
    repair = ("in the same edit that adds {} to the {} of each role that must not run it again: between two "
              "saves, a rollback drops a hold added beside the passed date")
    assert repair.format(held, "rolled_back") in later.message, later.message
    documentation = " ".join((ROOT / "docs" / "model-roles.md").read_text(encoding="utf-8").split())
    assert repair.format("the model", "`rolled_back`") in documentation
    assert (root / roles.FILE_NAME).read_bytes() == data
    # This process takes the recorded date, which it knew from the file only: with the later one it would
    # list no retirement of the model once the file's entry became unusable.
    with roles._local_lock:
        local = roles._local_retirements[(roles._root_key(root), "openai", "direct", held)]
    assert local["retires_at"] == roles.stamp(yesterday), local
    damaged = json.loads(data)
    damaged["retirements"]["openai"]["direct"][held]["retires_at"] = "not a date"
    write(root, damaged)
    assert roles.retired(roles.load(root), "openai", "direct", NOW) == {held: roles.stamp(yesterday)}
    (root / roles.FILE_NAME).write_bytes(data)
    with roles._local_lock:
        roles._local_retirements.clear()  # another process, which reads only the file
    again = roles.update(root, judge_check(model=held, prices=every), base=roles.load(root), now=NOW)
    assert f"{held} was retired" in again.message and judge(root).model == "gpt-6.2-sol", again.message
    earlier = roles.retire(root, "openai", "direct", held, retires_at=yesterday - timedelta(days=1),
                           source=OPENAI_DOCS + held, base=roles.load(root), now=NOW)
    assert earlier.status == "written", earlier.message
    ahead = NOW + timedelta(days=30)
    for date in (ahead, ahead + timedelta(days=60)):  # a retirement still ahead may move later
        moved = roles.retire(root, "openai", "direct", "gpt-4o", retires_at=date, source=OPENAI_DOCS + "gpt-4o",
                             base=roles.load(root), now=NOW)
        assert moved.status == "written", moved.message
    retirements = roles.load(root).retirements
    assert retirements[("openai", "direct", held)]["retires_at"] == roles.stamp(yesterday - timedelta(days=1))
    assert retirements[("openai", "direct", "gpt-4o")]["retires_at"] == roles.stamp(ahead + timedelta(days=60))


def test_a_passed_date_this_process_knows_is_never_moved_later(root):
    """retire puts its date into this process before the write decides, and a passed date this process
    already knows stays there when the new one is later, on every path: left alone at the model's
    unusable entry, and written once that entry is gone, the later date leaves the model retired here,
    and the outcome says so."""
    held, yesterday, ahead = "gpt-6.3-sol", NOW - timedelta(days=1), NOW + timedelta(days=90)
    assert roles.retire(root, "openai", "direct", held, retires_at=yesterday, source=OPENAI_DOCS + held,
                        base=roles.load(root), now=NOW).status == "written"
    damaged = json.loads((root / roles.FILE_NAME).read_bytes())
    damaged["retirements"]["openai"]["direct"][held]["retires_at"] = "not a date"
    write(root, damaged)
    keeps = f"this process keeps the passed date {roles.stamp(yesterday)} it already knew, so {held} stays retired here"
    left = roles.retire(root, "openai", "direct", held, retires_at=ahead, source=OPENAI_DOCS + held,
                        base=roles.load(root), now=NOW)
    assert left.status == "not_written" and "left as it is" in left.message, left.message
    assert roles.retired(roles.load(root), "openai", "direct", NOW) == {held: roles.stamp(yesterday)}
    with pytest.raises(roles.RoleError, match=f"{held} was retired on {roles.stamp(yesterday)}"):
        judge(root, explicit=held)
    assert keeps in left.message and "this process only" not in left.message, left.message
    del damaged["retirements"]["openai"]["direct"][held]  # the owner removes the unusable entry by hand
    write(root, damaged)
    moved = roles.retire(root, "openai", "direct", held, retires_at=ahead, source=OPENAI_DOCS + held,
                         base=roles.load(root), now=NOW)
    assert moved.status == "written" and keeps in moved.message, moved.message
    assert roles.load(root).retirements[("openai", "direct", held)]["retires_at"] == roles.stamp(ahead)
    assert roles.retired(roles.load(root), "openai", "direct", NOW) == {held: roles.stamp(yesterday)}


def test_a_scheduled_retirement_binds_from_its_date(root):
    retires = NOW + timedelta(days=30)
    roles.retire(root, "openai", "direct", "gpt-4o", retires_at=retires, source=OPENAI_DOCS + "gpt-4o",
                 base=roles.load(root), now=NOW)
    assert judge(root, explicit="gpt-4o").model == "gpt-4o"
    with pytest.raises(roles.RoleError, match="gpt-4o was retired"):
        judge(root, explicit="gpt-4o", now=retires)


def test_a_retirement_that_could_not_be_written_holds_in_this_process_and_says_so(root, monkeypatch):
    monkeypatch.setattr(roles, "file_lock", _no_lock)
    outcome = roles.retire(root, "openai", "direct", "gpt-6.2-sol", retires_at=NOW, source=OPENAI_DOCS + "x",
                           base=roles.load(root), now=NOW)
    assert outcome.status == "not_written" and "other processes do not know of it yet" in outcome.message
    assert not (root / roles.FILE_NAME).exists()
    with pytest.raises(roles.RoleError, match="built-in gpt-6.2-sol"):
        judge(root)


@contextmanager
def _no_lock(path, **options):
    yield None


def test_without_an_inter_process_lock_nothing_is_written(root, monkeypatch):
    data = write(root, document({JUDGE: entry()}))
    monkeypatch.setattr(roles, "file_lock", _no_lock)
    outcome = roles.update(root, judge_check(), base=roles.load(root), now=NOW)
    assert outcome.status == "not_written" and "no inter-process lock" in outcome.message
    assert (root / roles.FILE_NAME).read_bytes() == data


def test_a_refused_write_keeps_the_old_record(root, monkeypatch):
    data = write(root, document({JUDGE: entry()}))

    def refuse(*args, **options):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(state.tempfile, "mkstemp", refuse)
    outcome = roles.update(root, judge_check(), base=roles.load(root), now=NOW)
    assert outcome.status == "not_written" and "old record is kept" in outcome.message
    assert (root / roles.FILE_NAME).read_bytes() == data and judge(root).model == "gpt-6.2-sol"
    other = roles.update(root, judge_check(scope="project-b"), base=roles.load(root), now=NOW)
    assert other.status == "not_written" and (root / roles.FILE_NAME).read_bytes() == data


def test_a_failure_before_the_replace_keeps_the_old_record(root, monkeypatch):
    data = write(root, document({JUDGE: entry()}))

    def refuse(source, target):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(state.os, "replace", refuse)
    outcome = roles.update(root, judge_check(), base=roles.load(root), now=NOW)
    assert outcome.status == "not_written" and "before the file was replaced" in outcome.message
    assert (root / roles.FILE_NAME).read_bytes() == data
    assert sorted(path.name for path in root.iterdir()) == [roles.LOCK_NAME, roles.FILE_NAME]


@pytest.mark.skipif(os.name != "posix", reason="Windows cannot fsync a directory, so atomic_private skips it")
def test_a_failed_directory_fsync_after_the_replace_reports_unconfirmed_durability(root, monkeypatch):
    write(root, document({JUDGE: entry()}))
    real = state.os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        return real(fd)
    monkeypatch.setattr(state.os, "fsync", fsync)
    outcome = roles.update(root, judge_check(), base=roles.load(root), now=NOW)
    assert outcome.status == "unconfirmed" and "durability is not confirmed" in outcome.message
    assert "nothing was rolled back" in outcome.message
    assert judge(root).model == NEW_SOL  # the new record is visible and stays


def test_a_readback_that_differs_stops_the_dependent_choice(root, monkeypatch):
    real = roles.load
    calls = []

    def load(path):
        calls.append(path)
        snapshot = real(path)
        if len(calls) == 2:  # the read back under the lock
            return roles.Snapshot(snapshot.root, "read", document=document({JUDGE: entry(model="gpt-6.1-sol")}))
        return snapshot
    monkeypatch.setattr(roles, "load", load)
    outcome = roles.update(root, judge_check(), base=real(root), now=NOW)
    assert outcome.status == "unknown" and "stop the dependent choice" in outcome.message


def test_the_lock_is_free_during_the_check_and_held_through_the_read_back(root, monkeypatch):
    def fetch(role):
        with file_lock(root / roles.LOCK_NAME, blocking=False):  # nobody holds it during the web check
            pass
        return dict(model=NEW_SOL, source=OPENAI_DOCS + NEW_SOL, available=True,
                    modes=frozenset({"pairwise", "grader"}), prices={"gpt-6.2-sol": PRICE, NEW_SOL: PRICE})
    real, held = roles.load, []

    def load(path):
        snapshot = real(path)
        if (Path(path) / roles.FILE_NAME).exists() and os.name == "posix":
            def probe():
                try:
                    with file_lock(Path(path) / roles.LOCK_NAME, blocking=False):
                        held.append(False)
                except BlockingIOError:
                    held.append(True)
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join()
        return snapshot
    monkeypatch.setattr(roles, "load", load)
    outcome = lead_agent(root, JUDGE, "project-a", fetch)
    assert outcome.status == "written"
    if os.name == "posix":
        assert held == [True]  # the read back ran while the write still held the lock


def test_a_change_of_the_same_role_during_the_check_is_decided_again(root):
    base = roles.load(root)
    other = roles.update(root, judge_check(model="gpt-6.3-sol", prices={"gpt-6.2-sol": PRICE, "gpt-6.3-sol": PRICE}),
                         base=base, now=NOW)
    assert other.status == "written"
    late = roles.update(root, judge_check(), base=base, now=NOW)  # its check began before the other write
    assert late.status == "written" and late.reevaluated and "decided again" in late.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["previous"]["model"]) == (NEW_SOL, "gpt-6.3-sol")


def _price(value: float) -> dict:
    return {"input": value, "output": 10.0, "unit": roles.PRICE_UNIT, "checked_at": roles.stamp(NOW)}


def test_a_late_check_never_prices_against_its_older_reading_alone(root):
    """Another writer corrected the price of the model in use during a check: the late check read 5
    before the correction to 2 and offers 4. The offer may rise over neither the locked price nor the
    check's reading, and the locked record keeps the corrected price, never the older reading."""
    write(root, document({JUDGE: entry(price=_price(5.0))}))
    base = roles.load(root)  # the late check starts here and reads 5 for gpt-6.2-sol
    corrected = roles.update(root, judge_check(model="gpt-6.2-sol", prices={"gpt-6.2-sol": roles.Price(2.0, 10.0)}),
                             base=roles.load(root), now=NOW)
    assert corrected.status == "written" and roles.load(root).entries[JUDGE]["price"]["input"] == 2.0
    readings = {"gpt-6.2-sol": roles.Price(5.0, 10.0), NEW_SOL: roles.Price(4.0, 10.0)}
    late = roles.update(root, judge_check(prices=readings), base=base, now=NOW)
    assert late.reevaluated and "price rises" in late.message, late.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["price"]["input"]) == ("gpt-6.2-sol", 2.0) and judge(root).model == "gpt-6.2-sol"


def test_a_late_check_waits_when_the_changed_record_states_no_price(root):
    """The record changed during the check and states no price of the model in use: no price read after
    the change exists, so the update waits instead of trusting the check's older reading."""
    base = roles.load(root)
    other = roles.update(root, judge_check(model="gpt-6.2-sol", prices={}), base=roles.load(root), now=NOW)
    assert other.status == "written" and roles.load(root).entries[JUDGE]["price"] is None
    late = roles.update(root, judge_check(), base=base, now=NOW)
    assert late.reevaluated and "price unconfirmed" in late.message, late.message
    assert judge(root).model == "gpt-6.2-sol"


def test_an_update_never_writes_a_rise_over_the_stored_price(root):
    """Without any concurrent change, the record states 2 for the model in use while the check reads 5:
    an offer of 4 rises over the stored price and waits for the owner."""
    write(root, document({JUDGE: entry(price=_price(2.0))}))
    readings = {"gpt-6.2-sol": roles.Price(5.0, 10.0), NEW_SOL: roles.Price(4.0, 10.0)}
    held = roles.update(root, judge_check(prices=readings), base=roles.load(root), now=NOW)
    assert not held.reevaluated and "price rises" in held.message, held.message
    assert judge(root).model == "gpt-6.2-sol"


def test_a_concurrent_retirement_is_honoured_by_a_write_that_began_before_it(root):
    base = roles.load(root)
    roles.retire(root, "openai", "direct", NEW_SOL, retires_at=NOW, source=OPENAI_DOCS + NEW_SOL,
                 base=roles.load(root), now=NOW)
    with roles._local_lock:  # as if another process had retired it: this one only reads the file
        roles._local_retirements.clear()
    outcome = roles.update(root, judge_check(), base=base, now=NOW)
    assert outcome.status == "written" and f"{NEW_SOL} was retired" in outcome.message
    record = roles.load(root).entries[JUDGE]
    assert (record["model"], record["candidate"]) == ("gpt-6.2-sol", None)


def test_retirements_bind_at_the_time_the_writer_holds_the_lock(root, monkeypatch):
    """update, rollback and retire read the clock once the lock is theirs: a retirement that takes effect
    while they wait for it binds them, so neither update nor rollback applies or restores a model retired
    by then, the working judge stays, and retire keeps that retirement's date instead of moving it later.
    An injected time still decides alone, which keeps tests deterministic."""
    clock = [NOW]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    effective = NOW + timedelta(hours=1)
    for model in (NEW_SOL, "gpt-6.2-sol"):
        roles.retire(root, "openai", "direct", model, retires_at=effective, source=OPENAI_DOCS + model,
                     base=roles.load(root), now=NOW)
    real = roles.file_lock

    @contextmanager
    def slow(path, **options):
        with real(path, **options) as lease:
            clock[0] = NOW + timedelta(hours=2)  # the wait for the lock outlasted the retirement's date
            yield lease
    monkeypatch.setattr(roles, "datetime", Clock)
    monkeypatch.setattr(roles, "file_lock", slow)
    late = roles.update(root, judge_check(), base=roles.load(root))
    assert f"{NEW_SOL} was retired" in late.message, late.message
    assert roles.load(root).entries[JUDGE]["model"] == "gpt-6.2-sol"
    # A working judge whose rollback target retires while the rollback waits keeps running.
    working = {**entry(model="gpt-6.3-sol"), "previous": {key: entry()[key] for key in
                                                          ("model", "profile", "checked_at", "source")}}
    document_now = json.loads((root / roles.FILE_NAME).read_text(encoding="utf-8"))
    document_now["entries"][JUDGE] = working
    write(root, document_now)
    clock[0] = NOW
    refused = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root))
    assert refused.status == "not_written" and "gpt-6.2-sol was retired" in refused.message, refused.message
    assert judge(root, now=clock[0]).model == "gpt-6.3-sol"
    # An injected time is used as given, wherever the clock stands.
    clock[0] = NOW
    assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "written"
    # The retirement of NEW_SOL passes while retire waits for the lock, so its later date is refused.
    clock[0] = NOW
    later = roles.retire(root, "openai", "direct", NEW_SOL, retires_at=NOW + timedelta(days=90),
                         source=OPENAI_DOCS + NEW_SOL, base=roles.load(root))
    assert later.status == "not_written" and f"retired on {roles.stamp(effective)}" in later.message, later.message


def test_other_roles_changed_during_a_check_are_kept(root):
    base = roles.load(root)
    responder = roles.Check(role=RESPONDER, scope="project-a", model="gpt-6-luna", source=OPENAI_DOCS + "gpt-6-luna",
                            available=True, modes=frozenset({"generation", "picker"}))
    assert roles.update(root, responder, base=base, now=NOW).status == "written"
    assert roles.update(root, judge_check(), base=base, now=NOW).status == "written"
    assert set(roles.load(root).entries) == {RESPONDER, JUDGE}


def test_the_writer_never_writes_a_file_the_reader_would_refuse(tmp_path):
    """The new file is checked with the reader's size and validation before it replaces the old one:
    exactly MAX_BYTES is written and read back, one byte more is refused and the old file stays,
    for an update and for a retirement, which then holds in this process only."""
    check = judge_check(model="gpt-6.2-sol")  # no change of model: the record it writes is known

    def run(length):
        """An update over a file that keeps ``length`` bytes of an entry no role of this code reads."""
        root = tmp_path / f"state-{length}"
        root.mkdir(mode=0o700)
        write(root, document({"vendor.direct.notes": "x" * length}))
        before = (root / roles.FILE_NAME).read_bytes()
        return root, before, roles.update(root, check, base=roles.load(root), now=NOW)
    root, _, outcome = run(0)
    assert outcome.status == "written"
    exact = roles.MAX_BYTES - (root / roles.FILE_NAME).stat().st_size
    root, _, outcome = run(exact)
    assert outcome.status == "written" and (root / roles.FILE_NAME).stat().st_size == roles.MAX_BYTES
    assert roles.load(root).state == "read" and judge(root).source == "models.json"
    full = (root / roles.FILE_NAME).read_bytes()
    retired = roles.retire(root, "openai", "direct", "gpt-4o", retires_at=NOW, source=OPENAI_DOCS + "gpt-4o",
                           base=roles.load(root), now=NOW)
    assert retired.status == "not_written" and f"larger than {roles.MAX_BYTES} bytes" in retired.message
    assert "holds in this process only" in retired.message and (root / roles.FILE_NAME).read_bytes() == full
    with pytest.raises(roles.RoleError, match="gpt-4o was retired"):
        judge(root, explicit="gpt-4o")
    root, before, outcome = run(exact + 1)
    assert outcome.status == "not_written" and f"larger than {roles.MAX_BYTES} bytes" in outcome.message
    assert (root / roles.FILE_NAME).read_bytes() == before and roles.load(root).state == "read"
    assert sorted(path.name for path in root.iterdir()) == [roles.LOCK_NAME, roles.FILE_NAME]


def test_a_stray_surrogate_escape_answers_not_written_instead_of_raising(root):
    """JSON reads an escape of half a surrogate pair, such as \\ud800, as a character UTF-8 cannot store.
    The reader accepts it in a candidate's reason and every role stays usable, but no write can store
    the file again: update, retire and rollback answer not_written, naming the escape, the record that
    holds it and the hand repair in ASCII alone, instead of raising, and the file stays as it was."""
    responder = entry(model="gpt-6-luna", profile="openai_responder_none",
                      candidate={"model": "gpt-6.1-luna", "reason": "STRAY"})
    text = json.dumps(document({JUDGE: entry(model="gpt-6.3-sol"), RESPONDER: responder}))
    data = write(root, text.replace("STRAY", "waits \\ud800 here"))
    snapshot = roles.load(root)
    assert snapshot.state == "read" and not snapshot.problems, snapshot.problems
    assert judge(root).model == "gpt-6.3-sol"
    for outcome in (roles.update(root, judge_check(model="gpt-6.3-sol"), base=roles.load(root), now=NOW),
                    roles.retire(root, "openai", "direct", "gpt-4o", retires_at=NOW + timedelta(days=30),
                                 source=OPENAI_DOCS + "gpt-4o", base=roles.load(root), now=NOW),
                    roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)):
        assert outcome.status == "not_written", outcome.message
        assert f"holds the escape \\ud800 in the record of {RESPONDER}" in outcome.message, outcome.message
        assert "by hand" in outcome.message and outcome.message.isascii()
    assert (root / roles.FILE_NAME).read_bytes() == data


# The longest text a rate _rate accepts takes in the file as the writer writes it, the repr of a float
# (an integer up to MAX_RATE has 7 digits): at most 17 significant digits, so a rate below 1e-4, in
# exponent form with three exponent digits, takes 23 characters, more than any in fixed-point form.
LONGEST_RATE = 2.2250738585072014e-308


def _largest_record(key: str, stamp: str = "2026-12-15T12:00:00Z") -> dict:
    """The largest record of ``key`` the reader accepts: every field at its longest."""
    spec, (provider, channel) = roles.ROLES[key], roles.provider_channel(key)
    profile = max(spec.profiles, key=len)

    def model(number: int) -> str:
        prefix = "claude-" if provider == "anthropic" else ""
        return prefix + f"{number:03d}" + "a" * (64 - len(prefix) - 3)
    source = "https://" + max(roles.DOC_HOSTS[provider], key=len) + "/" + "a" * 250
    return {"model": model(0), "profile": profile, "scope": "A" * 64, "checked_at": stamp, "source": source,
            "candidate": {"model": model(1), "reason": "\U0001F600" * 240}, "available_at": stamp,
            "price": {"input": LONGEST_RATE, "output": LONGEST_RATE, "unit": roles.PRICE_UNIT,
                      "checked_at": stamp, **{rate: LONGEST_RATE for rate in roles.CACHE_RATES}},
            "previous": {"model": model(2), "profile": profile, "checked_at": stamp, "source": source},
            "rolled_back": [model(10 + number) for number in range(roles.MAX_ROLLED_BACK)],
            "approval": {"approved_by": "\U0001F600" * (roles.APPROVER_BYTES // 4),
                         "decision": "\U0001F600" * (roles.DECISION_BYTES // 4), "approved_at": stamp}}


def test_a_file_at_every_bound_still_fits(root):
    """Every role's largest valid record and MAX_RETIREMENTS of the largest valid retirements fit in
    MAX_BYTES, so the bound on retirements never lets a valid file outgrow the reader."""
    assert roles._rate(LONGEST_RATE) == LONGEST_RATE and len(json.dumps(LONGEST_RATE)) == 23
    assert max(len(json.dumps(rate)) for rate in (roles.MAX_RATE, float(roles.MAX_RATE), 0.00012345678901234567)) < 23
    channels = sorted(roles.CHANNEL_IDS)
    retirements: dict = {}
    for number in range(roles.MAX_RETIREMENTS):
        provider, channel = channels[number % len(channels)]
        prefix = "claude-" if provider == "anthropic" else ""
        model = prefix + f"{100 + number:03d}" + "a" * (64 - len(prefix) - 3)
        retirements.setdefault(provider, {}).setdefault(channel, {})[model] = {
            "retires_at": "2027-01-14T00:00:00Z", "checked_at": "2026-12-15T12:00:00Z",
            "source": "https://" + max(roles.DOC_HOSTS[provider], key=len) + "/" + "a" * 250}
    data = roles._text(document({key: _largest_record(key) for key in roles.ROLES}, retirements)).encode("utf-8")
    assert len(data) <= roles.MAX_BYTES, len(data)
    (root / roles.FILE_NAME).write_bytes(data)
    snapshot = roles.load(root)
    assert snapshot.state == "read" and not snapshot.problems, snapshot.problems or snapshot.error
    assert len(snapshot.retirements) == roles.MAX_RETIREMENTS and set(snapshot.entries) == set(roles.ROLES)


_WRITER = """
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from src import model_roles as roles
root, role, model, count = Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4])
start = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
statuses = set()
for step in range(count):
    check = roles.Check(role=role, scope="project-a", model=model, source="https://developers.openai.com/x",
                        available=True, modes=frozenset({"pairwise", "grader", "generation", "picker"})
                        & {m for ms in roles.ROLES[role].profiles.values() for m in ms})
    outcome = roles.update(root, check, base=roles.load(root), now=start + timedelta(minutes=step))
    statuses.add(outcome.status)
print(",".join(sorted(statuses)))
"""


@pytest.mark.parametrize("second", [RESPONDER, JUDGE])
def test_two_processes_writing_the_same_or_different_roles_lose_nothing(root, second):
    count = 25
    environment = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    models = {JUDGE: "gpt-6.2-sol", RESPONDER: "gpt-6-luna"}
    processes = [subprocess.Popen([sys.executable, "-B", "-c", _WRITER, str(root), role, models[role], str(count)],
                                  cwd=ROOT, env=environment, stdout=subprocess.PIPE, text=True)
                 for role in (JUDGE, second)]
    results = [process.communicate(timeout=120)[0].strip() for process in processes]
    assert [process.returncode for process in processes] == [0, 0] and results == ["written", "written"]
    snapshot = roles.load(root)
    assert snapshot.state == "read" and not snapshot.problems
    last = roles.stamp(datetime(2026, 12, 15, 12, tzinfo=timezone.utc) + timedelta(minutes=count - 1))
    for role in {JUDGE, second}:
        assert snapshot.entries[role]["checked_at"] == last


# --- the rule, the demonstration and recovery ------------------------------------------------------

def test_offline_the_record_and_its_date_stay(root):
    data = write(root, document({JUDGE: entry(checked=NOW - timedelta(days=31))}))

    def offline(role):
        raise OSError("network unreachable")
    with pytest.raises(OSError):
        lead_agent(root, JUDGE, "project-a", offline)
    assert (root / roles.FILE_NAME).read_bytes() == data
    assert judge(root).model == "gpt-6.2-sol"
    assert roles.needs_check(JUDGE, scope="project-a", root=root, now=NOW).startswith("stale")


def test_a_new_compatible_model_reaches_the_next_call_through_data_alone(root, monkeypatch):
    """The main demonstration: a model no source names is verified against stubbed official pages,
    written only into models.json and picked up by the next call of the same process, while a run
    already started keeps its model, an explicit choice wins, neighbours and Git stay as they were,
    and one record rolls back."""
    assert subprocess.run(["git", "grep", "-q", "-F", NEW_SOL], cwd=ROOT).returncode == 1  # absent from sources
    rule = " ".join(protocol_text.part("models", "full").split())
    assert "check that role's entry" in rule and "trusted writer" in rule  # what the lead agent is told
    git_before = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    ocr = {"model": "claude-sonnet-5-5", "profile": "anthropic_vision", "scope": "anthropic-key",
           "checked_at": "2026-12-10T08:00:00Z", "source": "https://platform.claude.com/docs/en/about-claude/models",
           "candidate": None}
    responder = entry(model="gpt-6-luna", profile="openai_responder_none")
    write(root, document({OCR: ocr, RESPONDER: responder}))
    neighbours = {key: roles.load(root).entries[key] for key in (OCR, RESPONDER)}
    started = judge(root)  # a run fixes its model once, at its start
    pages = {JUDGE: dict(model=NEW_SOL, source=OPENAI_DOCS + NEW_SOL, available=True,
                         modes=frozenset({"pairwise", "grader"}), prices={"gpt-6.2-sol": PRICE, NEW_SOL: PRICE})}
    half = lead_agent(root, JUDGE, "project-a", lambda role: {**pages[role], "modes": frozenset({"pairwise"})})
    assert "modes not verified: grader" in half.message and judge(root).model == "gpt-6.2-sol"
    outcome = lead_agent(root, JUDGE, "project-a", pages.get, incompatible=True)
    assert outcome.status == "written" and f"now runs {NEW_SOL}" in outcome.message
    assert judge(root).model == NEW_SOL  # the next call, same process, no restart
    assert started.model == "gpt-6.2-sol"  # the run that had started keeps its model
    assert judge(root, explicit="gpt-6.2-sol").model == "gpt-6.2-sol"  # an explicit choice wins
    assert judge(root, explicit="gpt-4o").model == "gpt-4o"  # so does an earlier explicit judge
    assert {key: roles.load(root).entries[key] for key in (OCR, RESPONDER)} == neighbours
    assert roles.choose(OCR, scope="anthropic-key", root=root, now=NOW).model == "claude-sonnet-5-5"
    assert roles.choose(DELEGATE, scope="codex", root=root, now=NOW).model == "gpt-6.2-sol"  # the CLI channel
    assert sorted(path.name for path in root.iterdir()) == [roles.LOCK_NAME, roles.FILE_NAME]
    assert subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                          text=True).stdout == git_before
    back = roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW)
    assert back.status == "written" and judge(root).model == "gpt-6.2-sol"
    assert roles.load(root).entries[JUDGE]["candidate"] == {"model": NEW_SOL, "reason": roles.ROLLED_BACK}
    assert {key: roles.load(root).entries[key] for key in (OCR, RESPONDER)} == neighbours
    again = roles.update(root, judge_check(), base=roles.load(root), now=NOW + timedelta(days=31))
    assert "rolled back earlier" in again.message and judge(root).model == "gpt-6.2-sol"


def test_the_worked_example_of_the_documentation_runs(root, monkeypatch):
    """docs/model-roles.md shows a lead agent reading and updating a role; this runs its code."""
    text = (ROOT / "docs" / "model-roles.md").read_text(encoding="utf-8")
    example = text.split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.setenv("AGENTS_SERVICE_DIR", str(root))
    printed = []
    namespace = {"print": lambda *values: printed.append(" ".join(map(str, values)))}
    exec(compile(example, "docs/model-roles.md", "exec"), namespace)  # noqa: S102 - the repository's own text
    assert printed[0] == "missing: no verified record"
    assert printed[-1].startswith("openai.codex.delegate.standard checked without a change of model")
    assert roles.load(root).entries[DELEGATE]["model"] == "gpt-6.2-sol"


def test_a_damaged_record_or_retirement_is_never_overwritten(root):
    write(root, document({JUDGE: {**entry(), "command": "x"}},
                         {"anthropic": {"direct": {"claude-sonnet-4-20250514": "retired"}}}))
    data = (root / roles.FILE_NAME).read_bytes()
    assert roles.update(root, judge_check(), base=roles.load(root), now=NOW).status == "not_written"
    assert roles.rollback(root, JUDGE, scope="project-a", base=roles.load(root), now=NOW).status == "not_written"
    refused = roles.retire(root, "anthropic", "direct", "claude-opus-4-8", retires_at=NOW,
                           source="https://platform.claude.com/docs/en/about-claude/model-deprecations",
                           base=roles.load(root), now=NOW)
    assert refused.status == "not_written" and "left as it is" in refused.message
    assert (root / roles.FILE_NAME).read_bytes() == data
    responder = roles.Check(role=RESPONDER, scope="project-a", model="gpt-6-luna", source=OPENAI_DOCS + "gpt-6-luna",
                            available=True, modes=frozenset({"generation", "picker"}))
    assert roles.update(root, responder, base=roles.load(root), now=NOW).status == "written"  # its neighbour
    assert roles.load(root).document["entries"][JUDGE]["command"] == "x"  # kept as it was
