"""scripts/clean_whitespace.py leaves the installation's environments alone (#181)
and changes no file when it is given an argument."""
import subprocess
import sys

import pytest

from scripts import clean_whitespace


def test_environments_under_venv_and_venvs_are_not_cleaned(tmp_path, monkeypatch):
    messy = "x = 1\n\n\n\n"
    for relative in (".venv/lib/site.py", ".venvs/py313-0123456789ab/lib/site.py",
                     ".tools/python/lib/site.py", "src/module.py"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(messy)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as finished:
        clean_whitespace.main()
    assert finished.value.code == 1  # it changed a file
    assert (tmp_path / "src/module.py").read_text() == "x = 1\n"
    assert (tmp_path / ".venv/lib/site.py").read_text() == messy
    assert (tmp_path / ".venvs/py313-0123456789ab/lib/site.py").read_text() == messy
    assert (tmp_path / ".tools/python/lib/site.py").read_text() == messy


@pytest.mark.parametrize("arguments, code", [
    (["--help"], 0),
    (["--dry-run"], 2),
    (["src"], 2),
])
def test_an_argument_changes_no_file(tmp_path, arguments, code):
    messy = tmp_path / "module.py"
    messy.write_text("x = 1\n\n\n\n")
    finished = subprocess.run(
        [sys.executable, clean_whitespace.__file__, *arguments],
        cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert finished.returncode == code, finished.stderr
    assert "usage:" in finished.stdout + finished.stderr
    assert messy.read_text() == "x = 1\n\n\n\n"


def test_without_arguments_the_script_still_cleans(tmp_path):
    messy = tmp_path / "module.py"
    messy.write_text("x = 1\n\n\n\n")
    finished = subprocess.run(
        [sys.executable, clean_whitespace.__file__],
        cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert finished.returncode == 1, finished.stderr
    assert messy.read_text() == "x = 1\n"
