"""Libraries attached with AGENTS_FLOW_LIBRARIES: their flows join the personal ones, and a flow
that two libraries hold is applied from neither."""
import hashlib
import json
import subprocess

import pytest

import src.server as server
from src.engine import config
from src.flows import FlowCatalog, FlowError
from src.user_flows import LIBRARIES_ENV, FlowLibrary, attached_libraries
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
