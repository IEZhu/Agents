"""Check an installation made by install.sh, with the interpreter of its own environment.

    .venv/bin/python check.py INSTALLATION system|private [the installer's arguments]

The environment's Python comes from where the case expects, the server answers over stdio as a
client starts it, and the indexes hold every skill and implant unless --skip-index was given.
"""
import asyncio
from datetime import timedelta
from pathlib import Path
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def tools(installation: Path, log) -> list[str]:
    """The tools the server lists after a handshake, started as a client's registration starts it."""
    server = StdioServerParameters(command=str(installation / ".venv/bin/python"),
                                   args=[str(installation / "src/server.py")])
    async with stdio_client(server, errlog=log) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=120)) as session:
            await session.initialize()
            return [tool.name for tool in (await session.list_tools()).tools]


def check_indexes(installation: Path) -> None:
    """The indexes as setup left them: before the server starts, and without the rebuilding that
    the retrievers do when one is missing or out of date."""
    sys.path.insert(0, str(installation))
    from src.engine.implants import ImplantRetriever
    from src.engine.skills import SkillRetriever

    def rebuild(retriever):
        sys.exit(f"setup left no current index for {type(retriever).__name__}")

    SkillRetriever.index_skills = ImplantRetriever.index_implants = rebuild
    for kind, retriever in (("skills", SkillRetriever), ("implants", ImplantRetriever)):
        count, files = retriever().store.count(), len(list((installation / kind).rglob("*.mdc")))
        print(f"{kind}: {count} of {files} files indexed")
        if count != files:
            sys.exit(f"the {kind} index is incomplete")


def main() -> None:
    installation, expected, arguments = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
    base = Path(sys._base_executable).resolve()
    origin = "private" if base.is_relative_to(installation / ".tools/python") else "system"
    print(f"Python {sys.version.split()[0]} ({origin}): {base}")
    if origin != expected:
        sys.exit(f"expected the {expected} Python")
    if expected == "system" and (installation / ".tools").exists():
        sys.exit("a Python was downloaded although the system's is usable")

    if "--skip-index" not in arguments:
        check_indexes(installation)

    # Leaving while the server still loads its model makes it log errors: shown only on a failure.
    with tempfile.TemporaryFile("w+", errors="replace") as log:
        try:
            names = asyncio.run(tools(installation, log))
        except BaseException:
            log.seek(0)
            print(log.read()[-20000:])
            raise
    print(f"the server answers over stdio with {len(names)} tools")
    if "route_and_load" not in names:
        sys.exit(f"route_and_load is missing: {names}")


if __name__ == "__main__":
    main()
