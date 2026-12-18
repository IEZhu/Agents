"""Libraries attached with AGENTS_FLOW_LIBRARIES: their flows join the personal ones, and a flow
that two libraries hold is applied from neither."""
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

import pytest

import src.server as server
import src.user_flows as user_flows
from src.engine import config
from src.flows import FlowCatalog, FlowError
from src.user_flows import LIBRARIES_ENV, FlowLibrary, attached_libraries
from src.daemon.flows_ui import FlowsUI
from src.user_sync import scope


BUILTIN = "# Review\n\nBuilt-in steps.\n"


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def install(tmp_path):
    flows = tmp_path / "install" / "flows"
    flows.mkdir(parents=True)
    (flows / "README.md").write_text("# Catalog\n", encoding="utf-8")
    (flows / "review.md").write_text(BUILTIN, encoding="utf-8")
    return flows


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                    "https://github.com/Owner/Project.git"], check=True)
    return root


@pytest.fixture
def team(tmp_path):
    directory = tmp_path / "team-library"
    directory.mkdir()
    return directory


@pytest.fixture
def library(install, repo, team, monkeypatch):
    monkeypatch.delenv("AGENTS_USER_FLOWS_DIR", raising=False)
    monkeypatch.setenv(LIBRARIES_ENV, f"team={team}")
    return FlowLibrary(FlowCatalog(install), repo_root=repo)


def single(path, install):
    return FlowLibrary(FlowCatalog(install), user_dir=path)


def committed_paths(directory):
    """Paths the library's own Git history (refs/agents-core/history) has recorded."""
    out = subprocess.run(["git", "-C", str(directory), "log", "--format=", "--name-only",
                          "refs/agents-core/history"], capture_output=True, text=True, check=True)
    return set(out.stdout.split())


# --- configuration ------------------------------------------------------------------------

def test_attached_libraries_accepts_name_path_pairs_and_reports_the_rest(tmp_path):
    primary = tmp_path / "personal"
    primary.mkdir()
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    value = (f"one={one}; two = {two}\n"
             f"Bad={one}\nnoequals\npersonal={one}\none={two}\nrel=relative/dir\n"
             f"missing={tmp_path / 'absent'}\nsame={one}\ninside={primary / 'sub'}\nouter={tmp_path}")
    (primary / "sub").mkdir()
    libraries, issues = attached_libraries(value, primary)
    assert libraries == [("one", one.resolve()), ("two", two.resolve())]
    errors = {issue["library"]: issue["error"] for issue in issues}
    assert set(errors) == {"Bad", "noequals", "personal", "one", "rel", "missing", "same", "inside", "outer"}
    assert all(error.startswith("library_invalid: AGENTS_FLOW_LIBRARIES:") for error in errors.values())
    assert "already used" in errors["personal"] and "absolute" in errors["rel"]
    assert "not a directory" in errors["missing"]
    assert "overlaps the directory of library one" in errors["same"]
    assert "library personal" in errors["inside"] and "library personal" in errors["outer"]


def test_explicit_user_dir_is_one_library_alone(install, team, tmp_path, monkeypatch):
    monkeypatch.setenv(LIBRARIES_ENV, f"team={team}")
    alone = single(tmp_path / "personal", install)
    assert alone.attached == [] and alone.libraries() == [
        {"name": "personal", "path": str((tmp_path / "personal").resolve())}]


def test_invalid_entries_are_listed_without_breaking_the_listing(install, repo, tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTS_USER_FLOWS_DIR", raising=False)
    monkeypatch.setenv(LIBRARIES_ENV, f"team={tmp_path / 'absent'}")
    listing = FlowLibrary(FlowCatalog(install), repo_root=repo).list()
    assert [flow["id"] for flow in listing["flows"]] == ["review"]
    assert listing["libraries"][0]["name"] == "personal"
    assert listing["libraries"][1]["library"] == "team" and "library_invalid" in listing["libraries"][1]["error"]


# --- reading -------------------------------------------------------------------------------

def test_an_unresolvable_path_is_an_issue_of_its_entry(tmp_path, monkeypatch):
    primary, one = tmp_path / "personal", tmp_path / "one"
    primary.mkdir()
    one.mkdir()
    expand = Path.expanduser

    def ghost(self):
        if str(self).startswith("~ghost"):
            raise RuntimeError("Could not determine home directory.")
        return expand(self)
    monkeypatch.setattr(Path, "expanduser", ghost)
    libraries, issues = attached_libraries(f"ghost=~ghost/library\none={one}", primary)
    assert libraries == [("one", one.resolve())]
    assert issues[0]["library"] == "ghost" and "cannot be resolved" in issues[0]["error"]


def test_the_web_editor_shows_the_personal_library_alone(library, install, team, monkeypatch):
    monkeypatch.setattr("src.daemon.flows_ui.FlowCatalog", lambda: FlowCatalog(install))
    single(team, install).save("shared", "# Shared\n")
    editor = FlowsUI._library(SimpleNamespace(service=None), None)
    assert editor.attached == [] and "user:shared" not in [f["id"] for f in editor.list()["flows"]]


def test_flows_of_both_libraries_are_listed_with_their_library(library, install, team):
    library.save("mine", "# Mine\n")
    single(team, install).save("shared", "# Shared\n")
    listing = library.list()
    assert [(flow["id"], flow.get("library")) for flow in listing["flows"]] == [
        ("review", None), ("user:mine", "personal"), ("user:shared", "team")]
    assert [entry["name"] for entry in listing["libraries"]] == ["personal", "team"]
    assert "overlaps" not in listing
    assert library.resolve("shared").content == "# Shared\n"
    assert library.get("shared")["flow"]["library"] == "team"


def test_a_flow_in_two_libraries_is_not_applied(library, install, team):
    library.save("deploy", "# Deploy mine\n")
    single(team, install).save("deploy", "# Deploy team\n")
    listing = library.list()
    assert "user:deploy" not in [flow["id"] for flow in listing["flows"]]
    assert listing["overlaps"] == [{"id": "user:deploy", "libraries": ["personal", "team"],
                                    "error": listing["overlaps"][0]["error"]}]
    assert listing["overlaps"][0]["error"].startswith("flow_overlap: user:deploy is in the libraries personal, team")
    for call in (lambda: library.resolve("deploy"), lambda: library.resolve("user:deploy"),
                 lambda: library.get("deploy"), lambda: library.history("user", "deploy"),
                 lambda: library.set_persona("deploy", None),
                 lambda: library.save("deploy", "# Other\n", expected_revision=revision("# Deploy mine\n")),
                 lambda: library.delete("deploy", expected_revision=revision("# Deploy mine\n"))):
        with pytest.raises(FlowError, match="flow_overlap"):
            call()
    # Each copy stays readable by its library, so the owner can choose which to keep.
    assert library.get("deploy", library="team")["content"] == "# Deploy team\n"
    assert library.get("deploy", library="personal")["content"] == "# Deploy mine\n"
    library.delete("deploy", expected_revision=revision("# Deploy mine\n"), library="personal")
    assert library.resolve("deploy").content == "# Deploy team\n"
    assert "overlaps" not in library.list()


def test_an_overlapping_id_never_falls_back_to_the_builtin(library, install, team):
    library.save("review", "# Mine\n", override=True)
    single(team, install).save("review", "# Team\n", override=True)
    with pytest.raises(FlowError, match="flow_overlap"):
        library.resolve("review")
    assert library.resolve("builtin:review").content == BUILTIN


def test_repository_flows_join_across_libraries(library, install, team, repo):
    team_view = FlowLibrary(FlowCatalog(install), user_dir=team, repo_root=repo)
    team_view.save("release", "# Release\n", scope="repo")
    flow = library.resolve("release")
    assert flow.id == "repo:release" and dict(flow.details)["library"] == "team"
    keyed = FlowLibrary(FlowCatalog(install), repo_key=team_view.repo()[0])
    assert [f["id"] for f in keyed.list("repo")["flows"]] == ["repo:release"]


# --- writing -------------------------------------------------------------------------------

def test_new_flows_go_to_the_personal_library_unless_one_is_named(library, team):
    created = library.save("mine", "# Mine\n")
    assert created["status"] == "created" and created["flow"]["library"] == "personal"
    assert (library.user_dir / "common" / "mine.md").is_file()
    created = library.save("team-only", "# Team\n", library="team")
    assert created["flow"]["library"] == "team"
    assert (team / "common" / "team-only.md").read_text() == "# Team\n"
    assert "common/team-only.md" in committed_paths(team)
    assert "common/team-only.md" not in committed_paths(library.user_dir)
    assert not (library.user_dir / "common" / "team-only.md").exists()


def test_updates_stay_in_the_holding_library(library, team):
    library.save("team-only", "# Team\n", library="team")
    saved = library.save("team-only", "# Team v2\n", expected_revision=revision("# Team\n"))
    assert saved["status"] == "saved" and saved["flow"]["library"] == "team"
    assert (team / "common" / "team-only.md").read_text() == "# Team v2\n"
    assert [entry["version"] for entry in library.history("user", "team-only")]
    with pytest.raises(FlowError, match="flow_conflict"):
        library.save("team-only", "# Duplicate\n")  # creating an existing flow is a revision conflict


def test_saving_into_another_library_would_overlap_and_is_refused(library):
    library.save("team-only", "# Team\n", library="team")
    with pytest.raises(FlowError, match="flow_overlap: user:team-only is already in the library team"):
        library.save("team-only", "# Mine\n", library="personal")
    with pytest.raises(FlowError, match="unknown library 'nope'"):
        library.save("x", "# X\n", library="nope")


def test_persona_choice_is_stored_in_the_holding_library(library, team):
    library.save("team-only", "# Team\n", library="team")
    result = library.set_persona("team-only", None)
    assert result["status"] == "saved"
    assert json.loads((team / "personas" / "common" / "team-only.json").read_text()) == {"persona": None}
    assert not (library.user_dir / "personas" / "common" / "team-only.json").exists()


def test_versions_of_an_attached_library_are_found(library):
    library.save("team-only", "# Team\n", library="team")
    library.save("team-only", "# Team v2\n", expected_revision=revision("# Team\n"))
    versions = library.versions("team-only")["history"]
    old = versions[-1]["version"]
    assert library.get("team-only", old)["content"] == "# Team\n"
    assert library.get("user:team-only", old)["content"] == "# Team\n"


def test_a_deleted_flow_keeps_its_versions_in_its_library(library):
    library.save("team-only", "# Team\n", library="team")
    library.save("team-only", "# Team v2\n", expected_revision=revision("# Team\n"))
    library.delete("team-only", expected_revision=revision("# Team v2\n"))
    for name in ("team-only", "user:team-only"):
        versions = library.versions(name)
        assert versions["id"] == "user:team-only" and len(versions["history"]) == 2
    assert len(library.history("user", "team-only")) == 2
    old = library.versions("team-only")["history"][-1]["version"]
    assert library.get("team-only", old)["content"] == "# Team\n"


def test_a_version_of_an_overlapping_flow_is_refused_unless_a_library_is_named(library, install, team):
    library.save("deploy", "# Deploy mine\n")
    team_view = single(team, install)
    team_view.save("deploy", "# Deploy team\n")
    team_view.save("deploy", "# Deploy team v2\n", expected_revision=revision("# Deploy team\n"))
    version = team_view.history("user", "deploy")[0]["version"]  # the first text, kept on update
    for name in ("deploy", "user:deploy"):
        with pytest.raises(FlowError, match="flow_overlap"):
            library.get(name, version)
    assert library.get("deploy", version, library="team")["content"] == "# Deploy team\n"


def test_a_named_library_resolves_a_bare_id_among_its_own_flows(library, install, team, repo):
    library.save("deploy", "# Deploy mine\n")
    FlowLibrary(FlowCatalog(install), user_dir=team, repo_root=repo).save("deploy", "# Team\n", scope="repo")
    assert library.get("deploy", library="personal")["flow"]["id"] == "user:deploy"
    deleted = library.delete("deploy", expected_revision=revision("# Deploy mine\n"), library="personal")
    assert deleted["id"] == "user:deploy"
    assert library.resolve("deploy").id == "repo:deploy"


def test_a_persona_overlay_is_never_written_where_the_flow_is_gone(library, install, team, monkeypatch):
    single(team, install).save("deploy", "# Team\n")
    # The flow moved between choosing the holder and taking its lock: the stale holder is personal.
    monkeypatch.setattr(FlowLibrary, "_owner", lambda self, scope, flow_id, library=None: self)
    with pytest.raises(FlowError, match="flow_not_found"):
        library.set_persona("deploy", None)
    assert not (library.user_dir / "personas" / "common" / "deploy.json").exists()


def test_an_overlap_marks_the_builtin_it_hides(library, install, team):
    library.save("review", "# Mine\n", override=True)
    single(team, install).save("review", "# Team\n", override=True)
    builtin = next(flow for flow in library.list()["flows"] if flow["id"] == "review")
    assert builtin["overridden_by"] == "user:review"


def test_a_repository_key_of_an_attached_library_reaches_its_versions(library, install, team, repo):
    team_view = FlowLibrary(FlowCatalog(install), user_dir=team, repo_root=repo)
    team_view.save("release", "# Release\n", scope="repo")
    team_view.save("release", "# Release v2\n", scope="repo", expected_revision=revision("# Release\n"))
    keyed = FlowLibrary(FlowCatalog(install), repo_key=team_view.repo()[0])
    old = keyed.versions("repo:release")["history"][-1]["version"]
    assert keyed.get("release", old)["content"] == "# Release\n"
    team_view.delete("repo:release", expected_revision=revision("# Release v2\n"))
    found = library.get("release", old, library="team")
    assert found["content"] == "# Release\n" and found["flow"]["library"] == "team"
    assert library.get("release", old)["flow"]["library"] == "team"


def test_a_version_lookup_never_creates_a_missing_library(library, install, team):
    team_view = single(team, install)
    team_view.save("t", "# T\n")
    team_view.save("t", "# T2\n", expected_revision=revision("# T\n"))
    old = team_view.history("user", "t")[0]["version"]
    assert not library.user_dir.exists()
    assert library.get("t", old)["content"] == "# T\n"
    assert not library.user_dir.exists()
    assert "library" not in team_view.get("t", old)["flow"]  # one library alone names none


def test_one_id_created_in_two_libraries_at_once_is_an_overlap_until_one_copy_goes(library, monkeypatch):
    choose, both_chose = FlowLibrary._write_target, threading.Barrier(2, timeout=10)

    def together(self, scope, flow_id, name):
        target = choose(self, scope, flow_id, name)
        both_chose.wait()  # both creators have checked before either writes
        return target
    monkeypatch.setattr(FlowLibrary, "_write_target", together)
    results = {}

    def create(name):
        results[name] = library.save("same", f"# {name}\n", library=name)["status"]
    threads = [threading.Thread(target=create, args=(name,)) for name in ("personal", "team")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    monkeypatch.undo()
    assert results == {"personal": "created", "team": "created"}
    assert [entry["id"] for entry in library.list("user")["overlaps"]] == ["user:same"]
    with pytest.raises(FlowError, match="flow_overlap"):
        library.get("same")
    assert library.get("same", library="team")["content"] == "# team\n"  # both copies are kept
    library.delete("same", expected_revision=revision("# team\n"), library="team")
    assert library.get("same")["content"] == "# personal\n"


def test_an_unknown_library_never_redirects_a_save(install):
    alone = FlowLibrary(FlowCatalog(install), libraries=())  # the team directory was not attached
    with pytest.raises(FlowError, match="unknown library 'team'"):
        alone.save("release", "# Release\n", library="team")
    assert alone.list("user")["flows"] == []
    assert alone.save("release", "# Release\n", library="personal")["status"] == "created"


def test_an_attachment_that_cannot_be_read_is_an_issue_of_its_entry(tmp_path, monkeypatch):
    primary, locked, one = tmp_path / "personal", tmp_path / "locked", tmp_path / "one"
    for directory in (primary, locked, one):
        directory.mkdir()
    is_dir = Path.is_dir

    def refuse(self, *args, **kwargs):
        if self == locked.resolve():
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return is_dir(self, *args, **kwargs)
    monkeypatch.setattr(Path, "is_dir", refuse)
    libraries, issues = attached_libraries(f"locked={locked}\none={one}", primary)
    assert libraries == [("one", one.resolve())]
    assert issues[0]["library"] == "locked" and "cannot be resolved or read" in issues[0]["error"]


def test_a_directory_this_process_cannot_enter_is_not_attached(tmp_path, monkeypatch):
    primary, closed, readonly = tmp_path / "personal", tmp_path / "closed", tmp_path / "readonly"
    for directory in (primary, closed, readonly):
        directory.mkdir()
    access = os.access

    def deny(path, mode, *args, **kwargs):  # a mode-000 directory still passes is_dir
        if Path(path) == closed.resolve():
            return False
        if Path(path) == readonly.resolve() and mode & os.W_OK:
            return False
        return access(path, mode, *args, **kwargs)
    monkeypatch.setattr(os, "access", deny)
    libraries, issues = attached_libraries(f"closed={closed}\nreadonly={readonly}", primary)
    assert libraries == [("readonly", readonly.resolve())]  # readable but not writable stays attached
    assert issues[0]["library"] == "closed" and "cannot be listed or entered" in issues[0]["error"]


def test_a_personal_root_linked_to_an_attachment_is_not_attached_twice(tmp_path):
    team = tmp_path / "team"
    team.mkdir()
    personal = tmp_path / "personal"
    try:
        personal.symlink_to(team, target_is_directory=True)
    except OSError:  # Windows without the symlink privilege
        pytest.skip("symbolic links are not available")
    libraries, issues = attached_libraries(f"team={team}", personal)
    assert libraries == [] and "overlaps the directory of library personal" in issues[0]["error"]


def test_a_repository_version_wins_over_overlapping_user_copies(library, install, team):
    library.save("deploy", "# Deploy\n", scope="repo")
    library.save("deploy", "# Deploy v2\n", scope="repo", expected_revision=revision("# Deploy\n"))
    old = library.history("repo", "deploy")[0]["version"]
    library.save("deploy", "# Mine\n")
    single(team, install).save("deploy", "# Team\n")
    assert library.get("deploy", old)["content"] == "# Deploy\n"


def test_the_web_editor_cannot_create_an_id_an_attached_library_holds(library, install, team, monkeypatch):
    monkeypatch.setattr("src.daemon.flows_ui.FlowCatalog", lambda: FlowCatalog(install))
    single(team, install).save("shared", "# Shared\n")
    editor = FlowsUI._library(SimpleNamespace(service=None), None, saving=True)
    with pytest.raises(FlowError, match="flow_overlap"):
        editor.save("shared", "# Mine\n", library="personal")
    assert "user:shared" not in [f["id"] for f in single(library.user_dir, install).list("user")["flows"]]


# --- MCP tools and sync -------------------------------------------------------------------

@pytest.fixture
def stdio(install, repo, team, monkeypatch):
    monkeypatch.setattr(server, "FlowCatalog", lambda: FlowCatalog(install))
    monkeypatch.setenv("AGENTS_CLIENT_REPO_ROOT", str(repo))
    monkeypatch.delenv("AGENTS_TRANSPORT", raising=False)
    monkeypatch.delenv("AGENTS_USER_FLOWS_DIR", raising=False)
    monkeypatch.setenv(LIBRARIES_ENV, f"team={team}")
    config._reset_client_repo_root_cache()
    yield
    config._reset_client_repo_root_cache()


@pytest.mark.asyncio
async def test_tools_report_and_refuse_overlaps(stdio, install, team):
    created = json.loads(await server.save_flow("ship", "# Ship\n", library="team"))
    assert created["flow"]["library"] == "team"
    single(team.parent / "install" / "flows" / ".user", install).save("ship", "# Mine\n")
    listing = json.loads(await server.list_flows())
    assert listing["overlaps"][0]["id"] == "user:ship"
    refused = json.loads(await server.run_flow("ship"))
    assert refused["status"] == "error" and refused["error"].startswith("flow_overlap:")
    copy = json.loads(await server.get_flow("ship", library="personal"))
    deleted = json.loads(await server.delete_flow("ship", copy["flow"]["revision"], library="personal"))
    assert deleted["status"] == "deleted"
    bundle = json.loads(await server.run_flow("ship"))
    assert bundle["status"] == "needs_execution" and bundle["content"] == "# Ship\n"


def test_memory_files_are_a_sync_scope_group():
    assert "memory" in scope.KIND_GROUPS and scope.is_group("memory")
    assert scope.groups("memory/team.json") == ("memory",)
    assert scope.groups("memory/notes/2026-12.md") == ("memory",)
    assert scope.groups("memory/.lock") is None
    assert scope.is_content("memory/team.json")


def test_a_read_only_library_is_read_without_its_versions(library, team, monkeypatch):
    library.save("shared", "# Shared\n", library="team")
    access = os.access

    def read_only(path, mode, *args, **kwargs):
        if Path(path) == team.resolve() and mode & os.W_OK:
            return False
        return access(path, mode, *args, **kwargs)
    monkeypatch.setattr(os, "access", read_only)
    found = library.get("shared")
    assert found["content"] == "# Shared\n" and found["history"] == []
    assert library.get("shared", library="team")["content"] == "# Shared\n"


def test_a_repository_version_without_a_workspace_names_the_missing_workspace(library, install):
    without_workspace = FlowLibrary(FlowCatalog(install))  # the team library is attached all the same
    assert without_workspace.attached
    with pytest.raises(FlowError, match="repo_scope_unavailable"):
        without_workspace.get("repo:release", "git-" + "0" * 40)
