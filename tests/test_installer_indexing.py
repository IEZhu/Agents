"""The program that init_repo.bat gives to Python for the first index, which takes minutes (#200)."""
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
RETRIEVER = """
class {name}Retriever:
    def __init__(self):
        print("build {name}")
        self.store = self
    def count(self):
        return 2
"""
STUBS = {
    "dotenv.py": "def load_dotenv(path): pass\n",
    "src/model_migration.py": "print('test/model')\n",
    "src/engine/embedder.py": "def embed_texts(texts): print('embed', *texts)\n"
                              "def show_progress(label): print('progress of', label)\n",
    "src/engine/skills.py": RETRIEVER.format(name="Skill"),
    "src/engine/implants.py": RETRIEVER.format(name="Implant"),
}

def written_by_echo(batch):
    """The lines that the batch file's echo commands write. cmd drops a caret and keeps the character
    after it; without the caret, a closing parenthesis would end the block of commands."""
    block = batch[batch.index('set "_TMPIDX='):batch.index(') > "!_TMPIDX!"')]
    lines = re.findall(r"^    echo[ .](.*)$", block, re.MULTILINE)
    assert len(lines) > 20 and not [line for line in lines if re.search(r"(?<!\^)[)<>&|]", line)]
    return "\n".join(re.sub(r"\^(.)", r"\1", line) for line in lines) + "\n"

@pytest.mark.parametrize("kind", ["echo", "cmd"])
def test_windows_setup_shows_how_far_the_first_index_is(tmp_path, kind):
    """show_progress comes before each build. Windows runs the section of the installer itself."""
    if kind == "cmd" and sys.platform != "win32":
        pytest.skip("requires native cmd.exe")
    root = tmp_path / "installation with spaces"
    for name, text in STUBS.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    batch = (ROOT / "scripts/init_repo.bat").read_text(encoding="utf-8")
    if kind == "echo":
        program = tmp_path / "index.py"
        program.write_text(written_by_echo(batch), encoding="utf-8")
        command = [sys.executable, str(program)]
    else:
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")], check=True, timeout=60)
        (root / ".env").touch()
        section = batch[batch.index("REM ============== Embedding Model Selection"):
                        batch.index("REM ============== MCP Environment Detection")]
        script = tmp_path / "section.bat"
        script.write_bytes(("@echo off\nsetlocal enabledelayedexpansion\n" + section + "\nexit /b 0\n")
                           .replace("\n", "\r\n").encode())
        command = [os.environ["COMSPEC"], "/d", "/c", str(script)]
    environment = {**os.environ, "REPO_ROOT": str(root), "VENV_PATH": str(root / ".venv"),
                   "ENV_FILE": str(root / ".env"), "SKIP_INDEX": "false", "TEMP": str(tmp_path)}
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=60, cwd=tmp_path, env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    steps = [line for line in result.stdout.splitlines() if line.startswith(("embed", "progress", "build"))]
    assert steps == ["embed warmup", "progress of skills", "build Skill", "progress of implants", "build Implant"]
