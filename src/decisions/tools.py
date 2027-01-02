"""What a tool does as far as its name says, and which MCP servers are this project's own or the client's.

One expression says which MCP tools send. The gate asks it (``kind``), and the hook's registration carries it to the client
(``SENDING_MATCHER``), which decides by a tool's name alone which hook it starts and what a hook that cannot run stops. So
a broken gate stops the tools that a working one takes for a send by their names, and no other. The tools that change a
page (``CHANGES_PAGE``) send by what the call says, so a broken gate lets them go on (docs/human-gate.md).
"""
from __future__ import annotations

import re

# The client's own tools that publish or write for others, with the values of ``action`` that do; None: every call does.
BUILT_IN = {"Artifact": (None, "publish", "delete"), "ArtifactComments": ("reply", "resolve"),
            "ArtifactData": ("set", "update", "str_replace", "delete", "batch"), "CodeHost": None,
            "ShareOnboardingGuide": None}
# The client's tools that write a file, with the field that names it.
FILE_TOOLS = {"Edit": "file_path", "NotebookEdit": "notebook_path", "Write": "file_path"}

# The words of an MCP tool's name. A name reads when a word of READS stands before every word that changes something.
READS = frozenset("get list search read find fetch query view show download export count describe lookup check status "
                  "preview guide".split())
# These say that something goes to others wherever they stand in the name.
SENDS = frozenset("send sendmail sendemail sendmessage respond publish announce broadcast notify tweet submit deliver "
                  "dial".split())
# These say so unless the name reads, since a post or a comment is also a thing that is read.
POSTS = frozenset("post reply forward comment share invite".split())
# These say so only as the first word: anywhere else they are things, such as a page of a browser or a pull request.
FIRST = frozenset("call page request".split())
BEFORE_FIRST = frozenset("http https api make place".split())
CHANGES = frozenset("create add insert append write update edit replace modify save upload import copy move rename "
                    "delete remove trash batch schedule set compose".split())
# What others read when it is created or changed, and the servers on which everything is such a thing.
THINGS = frozenset("message mail email comment page event issue ticket discussion review document doc canvas article "
                   "call".split())
SHARED = frozenset("drive docs sheets slides notion confluence sharepoint onedrive dropbox canva figma miro airtable "
                   "wordpress webflow".split())
# After one of these a name starts anew: get_and_send.
JOINS = frozenset("and or then".split())
DRAFT = frozenset({"draft"})

# A program connected through this project's server (docs/mcp-proxy.md) is not this project's: its tools carry the
# program's alias and "__" before their name, which no tool of the server itself does.
CORE = r"(?:plugin_agents-core_)?Agents[-_]Core(?:[-_]Desktop)?__"
BEHIND = rf"{CORE}(?=(?:(?!__).)+__.)"
# The names of this project's servers and of the client's own, as they begin a tool's name after ``mcp__``.
OWN = rf"(?!{BEHIND})(?:{CORE}|(?:plugin_agents-core_)?Agents[-_]Readiness__)|ccd_"
OWN_NAMES = frozenset({"Agents-Core", "Agents-Core-Desktop", "Agents-Readiness"})
PLUGIN_NAME = "plugin:agents-core:Agents-Core"
# Where a server comes from when the user or an administrator registered it; a project's file is none of these.
REGISTERED = frozenset({"user", "local", "managed", "enterprise"})

# The client's own server for pages, its two tools that can make a new one, with the field that holds what is on it, and
# the other fields of such a call.
PAGES = "claude-artifacts"
NEW_PAGE = {f"mcp__{PAGES}__publish_files": "files", f"mcp__{PAGES}__publish_version": "content"}
NEW_PAGE_FIELDS = frozenset("contract icon label shared_live title".split())
# The one of them whose update of a page can pass: the server says of it that it refuses an update which does not name the
# page's readers. Nobody has read what it says of the other.
UPDATES_PAGE = f"mcp__{PAGES}__publish_files"
# What an update of a page that is there names besides: which page, by its id, and the version that it replaces.
UPDATE_FIELDS = frozenset({"slug", "base_version"})
PAGE_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Of its one file: its name on the page, and where it lies, as a path or as what the client makes of one.
PAGE_FILE_FIELDS = frozenset({"as", "path", "uri"})
# The server's tools that change a page which is there and whose names do not say that anybody else reads it.
CHANGES_PAGE = frozenset(f"mcp__{PAGES}__{name}" for name in (
    "edit_version copy_file upload_asset copy_asset delete_asset declare_capabilities db_write db_write_files "
    "db_str_replace").split())
# The field in which the server's tools say whom a page is open to, and its value for a page that is not shared.
READERS, NOT_SHARED = "shared_live", "owner"


def _any(words: frozenset[str], end: str = "") -> str:
    """The words as a tool's name spells them: send_it, sendIt, SEND_IT. The character before a word belongs to it, so a
    name is searched from the underscore that stands before it."""
    lower = "|".join(sorted(words))
    title, upper = "|".join(sorted(map(str.capitalize, words))), lower.upper()
    return (f"(?:[^a-z](?:{lower}){end}(?![a-z])|(?:{title}){end}(?![a-z])|[^A-Z](?:{upper}){end.upper()}(?![A-Z]))")


_SERVER = "(?:(?!__).)+_(?=_)"
_PAST = f"(?:{BEHIND}|(?!{BEHIND}))"  # a program behind this project's server is judged like a server of its own
_ANEW = f"(?:.*{_any(JOINS)})?"
_UNREAD = f"{_ANEW}(?:(?!{_any(READS)}).)*"  # nothing before this place reads
_LETTERS = "|".join("".join(f"[{letter.upper()}{letter}]" for letter in word) for word in sorted(SHARED))
_FIRST = f"{_ANEW}_*{_any(BEFORE_FIRST)}*{_any(FIRST)}(?!.*{_any(READS)})"


def _sending(but: str = "") -> str:
    """The MCP tools that send, by name, except the servers whose names ``but`` matches."""
    server = f"mcp__{f'(?!{but})' if but else ''}{_PAST}"
    return (f"{server}{_SERVER}(?:.*{_any(SENDS)}|{_UNREAD}{_any(POSTS)}|{_FIRST})"
            f"|{server}(?=(?:(?!__).)*(?:{_LETTERS}|_(?=_).*{_any(THINGS, 's?')})){_SERVER}(?!.*{_any(DRAFT)})"
            f"{_UNREAD}{_any(CHANGES)}")


# The three matchers of the hook's registration before a call, each tested by the client against a tool's name. The first
# holds the tools that send; the second every other MCP tool, for the calls that carry a marked message elsewhere, and
# the servers with this project's or the client's names, which the hook tells apart by where they come from; the third
# the tools that write a file.
SENDING_MATCHER = f"^(?:{'|'.join(BUILT_IN)})$|^(?:{_sending(OWN)})"
OTHER_MATCHER = f"^(?!{_sending(OWN)})mcp__"
FILE_MATCHER = "|".join(sorted(FILE_TOOLS))

_SENDS = re.compile(_sending())
# An alias can end with one underscore, and the proxy lets no tool's name begin with one. So of three in a row the first is
# the alias's, and a rule for the program ``mail`` does not cover the program ``mail_``.
_PROGRAM = re.compile(f"mcp__{BEHIND}(?:(?!__).)+_?(?=__.)")
_READS = re.compile(f"mcp__{_PAST}{_SERVER}(?:.*{_any(DRAFT)}|(?:(?!{_any(POSTS | CHANGES)}).)*{_any(READS)})")


def kind(tool: str, value: dict) -> str:
    """What a call the hook sees does, as far as the tool's name says: it ``sends``, publishes or changes something for
    others, it only ``reads`` or prepares a draft, or its name says ``neither``. A change of a page sends when the call
    names other readers, whoever registered the server: a name that is not the client's own only has the gate ask."""
    if tool in BUILT_IN:
        return "sends" if BUILT_IN[tool] is None or value.get("action") in BUILT_IN[tool] else "reads"
    if tool in CHANGES_PAGE and names_readers(value):
        return "sends"
    return "sends" if _SENDS.match(tool) else "reads" if _READS.match(tool) else "neither"


def names_readers(value: dict) -> bool:
    """Whether a call says that others can open the page it is about. A value that is not known counts as others."""
    return value.get(READERS, NOT_SHARED) != NOT_SHARED


def seen(tool: str) -> bool:
    """Whether the hook looks at what the tool may do to others; every other tool, a shell command first, is outside."""
    return tool in BUILT_IN or tool.startswith("mcp__")


def program(tool: str) -> str:
    """How the tools of a program connected through this project's server begin, without the last "__"; empty for every
    other tool."""
    found = _PROGRAM.match(tool)
    return found[0] if found else ""


def own(tool: str, event: dict) -> bool:
    """Whether the call goes to a server whose tools reach no other person: this project's own, registered by the user, an
    administrator or its plugin, or one of the client's own for its sessions. A project's file can give any server such a
    name, so the name counts only together with where the client says that the server comes from. A program connected
    through this project's server is another one, whatever server the client names."""
    if program(tool):
        return False
    name, source, clients = _server(event)
    if name.replace("_", "-") in OWN_NAMES:
        return source in REGISTERED
    return (name == PLUGIN_NAME and source == "plugin") or (name.startswith("ccd_") and clients)


def new_page(tool: str, value: dict, event: dict) -> bool:
    """Whether the call makes a new page that nobody but the user can open, on the client's own server for pages. The
    server says that a page made without a ``slug`` is private (docs/human-gate.md)."""
    return _one_file(tool, value, event, frozenset())


def page_update(tool: str, value: dict, event: dict) -> bool:
    """Whether the call puts a new version of its one file on a page that is there, on the same server and in the same
    form, and names nobody else. Somebody can open such a page even where its readers are the ``owner``, which the call
    does not show: ``pages.users_alone`` looks at what the server said of it."""
    return (tool == UPDATES_PAGE and _one_file(tool, value, event, UPDATE_FIELDS)
            and PAGE_ID.fullmatch(value["slug"]) is not None)


def _one_file(tool: str, value: dict, event: dict, names: frozenset[str]) -> bool:
    """Whether the call saves a page of one index.html on the client's own server, with exactly the fields ``names``
    besides the usual ones. Such a page is no detour: index.html is the one file which the server copies into no other
    page. Any field that is not known here, of the call or of its file, one that is no text, and any other value of
    ``shared_live``, makes it no such call."""
    name, _, clients = _server(event)
    if tool not in NEW_PAGE or name != PAGES or not clients:
        return False
    holds = NEW_PAGE[tool]
    if value.keys() - NEW_PAGE_FIELDS != {holds} | names or names_readers(value):
        return False
    page = value[holds]
    if not all(isinstance(value[field], str) for field in value.keys() - {holds}):
        return False
    if holds == "content":
        return isinstance(page, str)
    if not (isinstance(page, list) and len(page) == 1 and isinstance(page[0], dict)):
        return False
    file = page[0]
    return (file.get("as") == "index.html" and 1 < len(file) and file.keys() <= PAGE_FILE_FIELDS
            and all(isinstance(where, str) for where in file.values()))


def _server(event: dict) -> tuple[str, str, bool]:
    """The name of the server a call goes to, where it comes from, and whether it is the client's own or belongs to the
    program that runs the client. Nothing of it from a client before 2.1.274, which does not say it."""
    server = event.get("mcp_server")
    name, source = (server.get("name"), server.get("source")) if isinstance(server, dict) else (None, None)
    if not isinstance(name, str) or not isinstance(source, str):
        return "", "", False
    return name, source, source == "sdk" or server.get("built_in") is True
