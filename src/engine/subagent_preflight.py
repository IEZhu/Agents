"""Preflight of a worker brief, before any package is prepared (#895).

Part of the format rejections is created by the brief itself: an assignment that bans the
em dash, bans headings or demands a JSON reply contradicts the fixed plain-text result
format, and a worker that obeys it returns a result the validator rejects. A worktree that
is not cut from the parent the brief states, or a write path that depends on the worker's
working directory, costs the run in the same way. These checks answer before a package
exists.

There are two answers, chosen by what the finding leaves open:

* a **refusal**, a ``PreparationError`` with the finding's own code, where the brief has to
  change before a worker can succeed: a contradiction of the result format, or a named
  worktree that git shows is not cut from the parent the brief states;
* a **warning** on the prepared package and its receipt, where the package may be right as
  it stands: a write path that is not absolute works whenever the worker runs where the
  parent expects.

Everything here is deterministic: patterns over the brief's own English words first, then
read-only git queries about a worktree the brief names, when the caller's workspace
repository lists it as a checkout and a root the caller is authorized for covers that
checkout. No model reads the brief, so a pattern can miss a paraphrase and can match a
sentence that only mentions the rule. An entry that names the result format is therefore
taken to have settled its relation to it and is not refused; that is also the sentence a
worker needs to read next to the ban.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
import contextvars
from dataclasses import dataclass, replace
from itertools import islice
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import threading
import time

from pydantic import ValidationError

from src import executables
from src.engine import subagent_text
from src.engine.subagent_validation import ContractError, bounded_object, diagnostic
from src.schemas.subagent import MAX_ERRORS, MAX_REQUEST_CHARS, Diagnostic, PreparationRequest

# The fields that instruct the worker. ``context`` holds facts and references, which may quote
# such a rule without giving it, so it is not read.
FORMAT_FIELDS = ("task", "acceptance_criteria", "scope", "non_goals")
# Where a brief says where the work happens and where its output goes.
PATH_FIELDS = ("task", "scope")
GIT_TIMEOUT = 3  # seconds for one query; a query that fails or runs out leaves the check undone
DEADLINE = 5  # seconds for the whole inspection: finding the repositories and every git query
MAX_INSPECTIONS = 4  # inspections running at once; one that a stalled filesystem holds keeps its slot
MAX_WORKTREES = 3  # named worktrees whose base is checked; a brief names one
MAX_LINKED_WORKTREES = 64  # entries of a repository's worktree list read to find a named worktree
MAX_POINTER_BYTES = 4096  # a .git file, a gitdir or a commondir holds one path
NAME_CHARS = 28  # of a ref quoted in a message: two of them fit a message of 240 characters
PATH_CHARS = 64  # of a path quoted in a message

logger = logging.getLogger(__name__)
_SLOTS = threading.BoundedSemaphore(MAX_INSPECTIONS)


@dataclass(frozen=True)
class Preflight:
    """What the checks found: ``refusals`` stop the preparation, ``warnings`` travel with it.

    ``worktrees`` are the named worktrees whose base is still to be checked, which
    ``inspect_worktrees`` does for the workspace they have to belong to.
    """
    refusals: tuple[Diagnostic, ...] = ()
    warnings: tuple[Diagnostic, ...] = ()
    worktrees: tuple[NamedWorktree, ...] = ()


# --- the brief against the result format ---------------------------------------------------------

_BAN = r"(?:no|never|without|zero|avoid(?:s|ing)?|forbid(?:s|den|ding)?|ban(?:s|ned|ning)?|prohibit(?:s|ed|ing)?)"
_VERB = (r"(?:us(?:e|es|ing)|writ(?:e|es|ing)|includ(?:e|es|ing)|add(?:s|ing)?|contain(?:s|ing)?|hav(?:e|ing)|has"
         r"|put(?:s|ting)?|insert(?:s|ing)?|emit(?:s|ting)?|introduc(?:e|es|ing)|employ(?:s|ing)?)")
_WORD = (r"(?:be|any|a|an|the|all|more|new|single|extra|further|additional|such|of|on|kind|kinds|type|types"
         r"|or|and|nor|either|neither)")
_GAP = r"[\s,/&'\"`(\[]+"
# What follows the banned thing in a ban: the end of the clause, or a word that goes on about
# where or what else. A noun there makes the thing a qualifier and bans nothing: "no heading
# changes", "no em dash handling", "no headings deeper than three levels".
_BAN_ENDS = (r"(?=[ \t]*(?:$|[\n.,;:!?)\]\"'`(]|[-\N{EN DASH}\N{EM DASH}](?=\s)"
             r"|(?:or|and|nor|but|in|inside|within|on|at|for|from|throughout|across"
             r"|anywhere|everywhere|whatsoever|please|either|ever|here|there|instead|so|because|since|unless|except"
             r"|while|when|where|if|as|to|too|is|are|characters?|chars?|symbols?|signs?|marks?)\b))")
_FORBIDDEN = (r"(?:\s+(?:characters?|chars?|symbols?|marks?))?\s+(?:is|are|must|should|may|can|shall|will)\s+"
              r"(?:(?:not|never)\s+(?:(?:be|ever)\s+)*(?:allowed|permitted|used|accepted|included|written|present"
              r"|appear|occur)|(?:be\s+)?(?:forbidden|banned|prohibited|disallowed|unacceptable|off[- ]limits))\b")


def _ban(named: str, companions: str, literal: str = "") -> re.Pattern[str]:
    """A prohibition of ``named``, in either word order.

    The words between the prohibition and its object come from a closed list: the verbs of
    using something, a few determiners and ``companions``, the things a brief bans in the same
    breath. "Do not edit the docs, keep em dashes" therefore bans nothing, while "no hyphens,
    en dashes or em dashes" does; a comma right after the prohibition ends it ("No, use
    headings"). ``literal`` is a spelling that counts only as the object of the first order:
    an em dash followed by "not" is ordinary punctuation.

    A run of these words reads one way only: no spelling in the lists is also a run of others,
    and none is listed twice, so "bullet lists" is "bullet" and then "lists". A spelling that
    could be read two ways would double the readings of every repetition of it, and a long run
    that bans nothing would then keep the search going longer than any request can wait
    (CWE-1333).
    """
    filler = rf"(?:(?:{_VERB}|{_WORD}|{companions}){_GAP})*"
    things = f"{named}|{literal}" if literal else named
    return re.compile(rf"\b(?:{_BAN}|(?:not|cannot)\s+{_VERB})\b[\s'\"`(\[]+{filler}(?:{things}){_BAN_ENDS}"
                      rf"|(?:{named}){_FORBIDDEN}", re.IGNORECASE)


_SEPARATOR_BAN = _ban(
    r"(?:em[ -]?dash(?:es)?|long dash(?:es)?|dash separators?|u\+2014)\b",
    r"hyphens?|en|em|long|en[ -]dash(?:es)?|unicode|typographic(?:al)?|literal|spaced|unspaced|semicolons?|colons?"
    r"|ellips[ei]s|emojis?|exclamation marks?|bold|italics?",
    literal="\N{EM DASH}(?=['\"`)\\]]|\\s*(?:characters?|chars?|symbols?|signs?)\\b)")
_HEADINGS_BAN = _ban(
    r"(?:(?:sub-?)?headings?|(?:markdown|md|section)[ -]headers?)\b",
    # "bullet lists" is "bullet" and "lists" here: a two-word spelling of it would read it twice over.
    r"markdown|md|section|sections|h[1-6]|top-level|title|bold|italics?|lists?|bullets?|bullet points?"
    r"|tables?|lead-ins?|formatting|emphasis|numbered|nested")
_JSON = r"(?<![\w./-])json\b"  # the word, not the end of config.json
_JSON_KIND = r"(?:(?:valid|raw|pure|strict|plain|bare|a|an|one|single)\s+)*"
# A noun after "JSON" that makes it a kind of thing the work handles, not the form of the reply.
_JSON_THING = (r"(?![\s-]*(?:files?|inputs?|paths?|fields?|keys?|schemas?|documents?|configs?|fixtures?|payloads?"
               r"|bod(?:y|ies)|requests?|lines?)\b)")
# After "only JSON" the clause ends or names the reply; "only a JSON `worker_context`" goes on to a noun.
_JSON_ENDS = r"(?=\s*(?:[.,;:!?)\]]|$|(?:objects?|arrays?|output|reply|response|answer|result|in|as|for)\b))"
# The reply itself is to be JSON: "JSON only", "only JSON", an instruction that opens a sentence
# with reply, respond or answer, or a statement about "your answer". "The endpoint must return
# JSON" describes the work and is not one of them.
_JSON_DEMAND = re.compile(
    rf"{_JSON}[- ]only\b(?!\s+(?:when|where|if|on|after|before|until|while|unless)\b)"
    rf"|\b(?:only|just|nothing but|exclusively|strictly|solely|purely)\s+{_JSON_KIND}{_JSON}{_JSON_ENDS}"
    rf"|(?:^|(?<=[.;:!?]\s)|(?<=\n))(?:please\s+)?(?:respond|reply|answer)\s+"
    rf"(?:(?:only|just|with|in|as|using|strictly|exclusively)\s+)*{_JSON_KIND}{_JSON}{_JSON_THING}"
    rf"|\byour\s+(?:\w+\s+)?(?:answer|reply|response|result|output|report|findings)\b"
    rf"[^.;:!?\n]{{0,30}}?\b(?:as|in|be|is)\s+{_JSON_KIND}{_JSON}{_JSON_THING}"
    rf"|\b(?:reply|answer)\s+(?:must|should|shall|has to|needs to|is to)\s+be\s+{_JSON_KIND}{_JSON}",
    re.IGNORECASE | re.MULTILINE)
# An entry that names the result format has said how its rule relates to it.
_NAMES_RESULT_FORMAT = re.compile(r"\bresult(?:'s)?\s+(?:format|template)\b|\bformat\s+of\s+the\s+result\b",
                                  re.IGNORECASE)
_QUOTES = str.maketrans({"\N{RIGHT SINGLE QUOTATION MARK}": "'", "\N{LEFT SINGLE QUOTATION MARK}": "'",
                         "\N{LEFT DOUBLE QUOTATION MARK}": '"', "\N{RIGHT DOUBLE QUOTATION MARK}": '"'})


@dataclass(frozen=True)
class FormatRule:
    """One way a brief contradicts the plain-text result format."""
    code: str
    pattern: re.Pattern[str]
    says: str  # what the entry says and the format answers, for the message
    remedy: str  # the way out besides naming the result format

    def message(self) -> str:
        return (f"This entry {self.says}. If that covers the work product only, say in the same entry that the "
                f"result format is unchanged; {self.remedy}. Then prepare again.")


def format_rules() -> tuple[FormatRule, ...]:
    """The rules the text format gives rise to, read from the format as it is written now.

    The separator rule exists only while the written separator holds an em dash, so a format
    that named another spelling would stop refusing a ban that no longer conflicts with it.
    """
    separator = subagent_text.WRITE_SEPARATOR.spelling
    banned = (FormatRule("brief_forbids_separator", _SEPARATOR_BAN,
                         f"bans the em dash, which the text result format requires as its '{separator}' separator",
                         "otherwise drop the ban"),) if "\N{EM DASH}" in separator else ()
    return (*banned,
            FormatRule("brief_forbids_headings", _HEADINGS_BAN,
                       "bans headings, which the text result format uses for its '## ' sections",
                       "otherwise drop the ban"),
            FormatRule("brief_demands_json", _JSON_DEMAND,
                       "demands a JSON reply, while the result format is plain text",
                       "for a JSON result pass result_format json"))


def _plain(text: str) -> str:
    """``text`` with typographic quotes straightened and "n't" spelled out, for the patterns."""
    return re.sub(r"n't\b", " not", text.translate(_QUOTES), flags=re.IGNORECASE)


def _entries(request: PreparationRequest, fields: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Each entry of ``fields`` with its path in the request, as a diagnostic names it."""
    for field in fields:
        value = getattr(request, field)
        if isinstance(value, str):
            yield f"$.{field}", value
        else:
            yield from ((f"$.{field}[{index}]", text) for index, text in enumerate(value))


def format_conflicts(request: PreparationRequest) -> list[Diagnostic]:
    """One refusal per entry and rule that contradicts the text result format.

    A JSON package has no separator, no headings and a JSON reply, so none of the rules can
    conflict with it.
    """
    if request.result_format != "text":
        return []
    rules = format_rules()
    found = []
    for path, text in _entries(request, FORMAT_FIELDS):
        text = _plain(text)
        if _NAMES_RESULT_FORMAT.search(text):
            continue
        found += [diagnostic(path, rule.code, rule.message()) for rule in rules if rule.pattern.search(text)]
    return found


# --- the paths a brief names ---------------------------------------------------------------------

# A path may hold spaces only between backticks: an apostrophe opens no path ("the worktree's base").
# Paths are read from the brief as written, so a typographic apostrophe stays in one (/repos/O’Neil),
# and typographic quotes around one are quotes.
_PATH = (r"(?:`(?P<tick>[^`\n]+)`|'(?P<single>[^'\s]+)'|\"(?P<double>[^\"\s]+)\""
         r"|\N{LEFT SINGLE QUOTATION MARK}(?P<curly>[^\N{RIGHT SINGLE QUOTATION MARK}\s]+)"
         r"\N{RIGHT SINGLE QUOTATION MARK}"
         r"|\N{LEFT DOUBLE QUOTATION MARK}(?P<curlies>[^\N{RIGHT DOUBLE QUOTATION MARK}\s]+)"
         r"\N{RIGHT DOUBLE QUOTATION MARK}"
         r"|(?P<bare>[^\s`'\"<>|\N{LEFT SINGLE QUOTATION MARK}\N{LEFT DOUBLE QUOTATION MARK}][^\s`'\"<>|]*))")
_AT = r"[\s:=(]*(?:(?:is|at|in|under|path|root|dir|directory|folder)\b[\s:=]*)*"
_WORKTREE = re.compile(rf"\bworktrees?\b{_AT}{_PATH}", re.IGNORECASE)
_OUTPUT = re.compile(rf"\bout(?:put)?[ _-]?(?:directory|dir|folder|path|file)\b{_AT}{_PATH}", re.IGNORECASE)
# Not a flag: "--write" is an option of a command the brief quotes. "output" is left to the
# pattern above: as a noun it stands before many other prepositions ("compare the output to x").
_WRITES = re.compile(r"(?<![-\w])(?:writ(?:e|es|ing|ten)|sav(?:e|es|ing|ed)|stor(?:e|es|ing|ed)|export(?:s|ing|ed)?"
                     r"|dump(?:s|ing|ed)?)\b", re.IGNORECASE)
_TARGET = re.compile(r"\b(?P<where>to|into|under|inside|in|as)\s+"
                     rf"(?:(?:the|a|an|file|files|directory|dir|folder|path|named|called)\s+)*{_PATH}", re.IGNORECASE)
MAX_OBJECT_WORDS = 6  # between a verb of writing and the preposition that names its target
# A word between them that makes the preposition belong to something else: "write a test that
# compares the output to x", "save the result as described in y".
_NOT_A_TARGET = frozenset({
    "that", "which", "and", "then", "but", "according", "compare", "compares", "compared", "comparing", "refer",
    "refers", "similar", "relative", "due", "next", "up", "back", "addition", "respect", "described", "specified",
    "defined", "listed", "documented", "given", "shown", "stated", "found", "explained", "outlined"})
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")
# A placeholder, a variable or a URL: nothing here can say where it points.
_UNKNOWN = re.compile(r"[$%{}<>]|://")
_FILE_NAME = re.compile(r"[\w.-]*\w\.[A-Za-z][A-Za-z0-9]{0,7}")  # a.py, report-1.md; v1.2 has no extension
# Abbreviations that look like a file name with an extension, as a brief writes them.
_ABBREVIATIONS = frozenset({"a.k.a", "a.m", "e.g", "i.e", "n.b", "p.m", "p.s", "u.k", "u.s", "w.r.t"})
# Two words around a slash that offer a choice. Capitals alone (CSV/TSV) are read the same way.
_ALTERNATIVES = frozenset({"and/or", "either/or", "read/write", "input/output", "i/o", "n/a", "w/o", "stdout/stderr",
                           "stderr/stdout", "true/false", "yes/no", "on/off", "pass/fail", "client/server"})
_QUOTE_MARKS = ("`'\"\N{LEFT SINGLE QUOTATION MARK}\N{RIGHT SINGLE QUOTATION MARK}"
                "\N{LEFT DOUBLE QUOTATION MARK}\N{RIGHT DOUBLE QUOTATION MARK}")
# The parent is the whole word after the statement, up to a space and without its quotes; a
# commit may follow it (origin/dev 50ec1523, origin/dev@50ec1523), then at most three marks
# that end the clause. The word is judged whole (``_REF``), never cut down to a shorter ref.
_PARENT = re.compile(
    r"\b(?:(?:cut|branched|forked|created)\s+(?:from|off)|based\s+on"
    r"|(?:parent|base)(?:\s+(?:branch|ref|commit))?\s*(?:[:=]|\bis\b))\s*"
    # A ref is at most 255 characters, so a run of parent keywords costs linear time; a longer token
    # leaves the worktree unchecked.
    rf"[{_QUOTE_MARKS}]?(?P<ref>[^\s{_QUOTE_MARKS}]{{1,255}}?)[{_QUOTE_MARKS}]?"
    rf"(?:[\s(,:@]{{1,8}}(?:(?:at|commit)\s+)?[{_QUOTE_MARKS}]?(?P<commit>[0-9a-f]{{7,40}})\b[{_QUOTE_MARKS}]?)?"
    r"[.,;:!?)\]]{0,3}(?!\S)", re.IGNORECASE)
# The refs the check asks git about: a name of these characters (git allows feature+api) or a
# commit. Revision syntax such as feature~1 or feature@{upstream} leaves the worktree unchecked.
_REF = re.compile(r"[A-Za-z0-9][\w./+-]*")
_COMMIT = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)


@dataclass(frozen=True)
class NamedWorktree:
    """A worktree a brief names by absolute path, with the parent the same sentence states."""
    entry: str  # the request path of the entry that names it
    path: str
    ref: str
    commit: str | None  # set when the brief pins the parent to a commit


def _token(match: re.Match[str]) -> str:
    """The path a pattern captured: whole when quoted, without trailing punctuation when bare."""
    quoted = next((match.group(name) for name in ("tick", "single", "double", "curly", "curlies")
                   if match.group(name)), None)
    return quoted.strip() if quoted else match.group("bare").rstrip(".,;:!?)]}")


def is_absolute(path: str) -> bool:
    """Whether ``path`` names one place whatever the working directory, on POSIX or Windows.

    A path starting with ``~`` is not: only a shell expands it, and a file tool given it
    writes under a directory of that name.
    """
    return PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()


def _relative(token: str, *, needs_separator: bool = False) -> bool:
    """Whether ``token`` is a path that depends on the working directory.

    A word is a path when it holds a separator and a lowercase letter, which a date
    (2026/12/24) and a choice of formats (CSV/TSV) do not, or, where a separator is not
    required, when it is a file name with an extension and no abbreviation (e.g., i.e.).
    ``needs_separator`` is for "in", which as often names a language or a style: "write it
    in Node.js".
    """
    if not token or _UNKNOWN.search(token) or is_absolute(token):
        return False
    if "/" in token or "\\" in token:
        return any(character.islower() for character in token) and token.casefold() not in _ALTERNATIVES
    return (not needs_separator and token.casefold() not in _ABBREVIATIONS
            and _FILE_NAME.fullmatch(token) is not None)


def _governed(sentence: str, verb: re.Match[str], target: re.Match[str]) -> bool:
    """Whether ``target``'s preposition belongs to ``verb``: a short object and nothing else between."""
    between = sentence[verb.end():target.start()]
    words = between.split()
    return (len(words) <= MAX_OBJECT_WORDS and not any(mark in between for mark in ",;:()")
            and not any(word.lower() in _NOT_A_TARGET for word in words))


def _clip(text: str, limit: int = NAME_CHARS) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\N{HORIZONTAL ELLIPSIS}"


def named_paths(request: PreparationRequest) -> tuple[list[Diagnostic], list[NamedWorktree]]:
    """The write paths that are not absolute, as warnings, and the worktrees whose base can be checked.

    A write path is what follows "worktree", "output directory" (or file, path, folder), or a
    preposition that a verb of writing governs in the same sentence. A worktree counts for the
    base check when its path is absolute and its sentence goes on to state the parent, as in
    ``worktree /repos/w1 (cut from origin/dev 50ec1523)``, before it names another worktree.
    Paths are read from the text as written, which ``_plain`` would change.
    """
    warned: dict[tuple[str, str], Diagnostic] = {}
    worktrees: list[NamedWorktree] = []

    def warn(entry: str, token: str) -> None:
        warned.setdefault((entry, token), diagnostic(
            entry, "relative_write_path",
            f"'{_clip(token, PATH_CHARS)}' is not an absolute path: a worker resolves it against its own working "
            "directory, which the host chooses. Name the absolute path."))

    for entry, text in _entries(request, PATH_FIELDS):
        for sentence in _SENTENCE.split(text):
            named = [(match, _token(match)) for match in _WORKTREE.finditer(sentence)]
            named = [(match, token) for match, token in named if is_absolute(token) or _relative(token)]
            for index, (match, token) in enumerate(named):
                if not is_absolute(token):
                    warn(entry, token)
                    continue
                # A parent stated after the next worktree describes that one.
                end = named[index + 1][0].start() if index + 1 < len(named) else len(sentence)
                parent = _PARENT.search(sentence, match.end(), end)
                if parent is None:
                    continue
                ref, commit = parent.group("ref"), parent.group("commit")
                if commit is None and _COMMIT.fullmatch(ref):
                    commit = ref
                if _REF.fullmatch(ref):
                    worktrees.append(NamedWorktree(entry, token, ref, commit.lower() if commit else None))
            for match in _OUTPUT.finditer(sentence):
                if _relative(_token(match)):
                    warn(entry, _token(match))
            verbs = list(_WRITES.finditer(sentence))
            for match in _TARGET.finditer(sentence, verbs[0].end()) if verbs else ():
                verb = next(verb for verb in reversed(verbs) if verb.end() <= match.start())
                separator = match.group("where").lower() in ("in", "inside")
                if _governed(sentence, verb, match) and _relative(_token(match), needs_separator=separator):
                    warn(entry, _token(match))
    return list(warned.values()), worktrees


# --- the workspace a named worktree belongs to ---------------------------------------------------

@dataclass(frozen=True)
class Workspace:
    """The caller's workspace: ``root``, whose repository is inspected, and the roots it is ``granted``.

    ``granted`` are the directories the caller's existing authorization covers: over HTTP the
    registered memory root and the owner-registered physical checkouts beside it, over stdio
    the client's own MCP roots, else the root alone. A workspace given by its root alone, as a
    string, is granted that root only.
    """
    root: str
    granted: tuple[str, ...]


def _workspace(value: str | Workspace) -> Workspace:
    return Workspace(value, (value,)) if isinstance(value, str) else value


def _pointer(path: str) -> str | None:
    """The path that ``path``, a .git file, a gitdir or a commondir, holds; None when it holds none."""
    try:
        if not os.path.isfile(path):  # a pipe would block the read
            return None
        with open(path, "rb") as stream:
            data = stream.read(MAX_POINTER_BYTES + 1)
        if len(data) > MAX_POINTER_BYTES:
            return None
        return data.decode("utf-8").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _gitdir(checkout: str) -> str | None:
    """The git directory that the .git file of ``checkout`` names, or None."""
    pointer = _pointer(os.path.join(checkout, ".git"))
    if pointer is None or not pointer.startswith("gitdir:"):
        return None
    return os.path.join(checkout, pointer[len("gitdir:"):].strip())


def _same(first: str, second: str) -> bool:
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return False


def _common_dir(workspace: str) -> str | None:
    """The git common directory of the repository whose checkout ``workspace`` is, or None.

    Read from git's own files: a main checkout's .git directory is the common one, and a
    linked worktree's .git file names its gitdir, whose commondir leads there. A directory
    above the workspace is not searched, so an enclosing repository is not the workspace's.
    """
    if os.path.isdir(os.path.join(workspace, ".git")):
        return os.path.join(workspace, ".git")
    gitdir = _gitdir(workspace)
    if gitdir is None or not os.path.lexists(os.path.join(gitdir, "commondir")):
        return gitdir  # a separate git directory is its own common one
    common = _pointer(os.path.join(gitdir, "commondir"))
    return os.path.join(gitdir, common) if common else None


def _key(path: str) -> str:
    """``path`` as a string to compare: normalized, and in one case where the system ignores case.

    Nothing is looked up, so a symlink or another spelling of a directory is another key.
    """
    return os.path.normcase(os.path.normpath(path))


# A UNC share or a Windows device path (\\server\share, //server/share, \\?\, \\.\): a lookup there
# can contact another machine.
_REMOTE = re.compile(r"[\\/]{2}")


def is_remote(path: str) -> bool:
    """Whether ``path`` starts with two separators: a UNC share or a Windows device path, never looked up."""
    return _REMOTE.match(path) is not None


def _own_git_dir(checkout: str) -> str | None:
    """The git directory that git uses in ``checkout``: its .git directory, or the one its .git file names."""
    dot_git = os.path.join(checkout, ".git")
    return dot_git if os.path.isdir(dot_git) else _gitdir(checkout)


def _checkouts(common: str, workspace: str) -> dict[str, tuple[str, str | None]]:
    """The checkouts of the repository whose common directory is ``common``, by ``_key``.

    Each maps to the checkout as the workspace or the repository records it, which is the path
    inspected for it, and to the git directory that path has to use, None where nothing needs
    confirming. Each linked worktree has an entry in ``common``/worktrees whose ``gitdir`` file
    names the .git file of its checkout, absolute or relative to the entry; that checkout has to
    use the entry. The main checkout, the directory above ``common`` when that is a .git
    directory, has to use ``common`` itself: ``common`` is read as the system follows it, the
    way git does, and the normalized spelling can lead elsewhere when a symlink precedes a
    parent component. The workspace is inspected as given, the very path the caller's root is,
    so it needs no confirmation. Only the workspace and the repository's files are read here,
    never a path a brief names.
    """
    normalized = os.path.normpath(common)
    listed: dict[str, tuple[str, str | None]] = {}
    try:
        with os.scandir(os.path.join(common, "worktrees")) as listing:
            entries = [entry.path for entry in islice(listing, MAX_LINKED_WORKTREES)]
    except OSError:
        entries = []
    for entry in entries:
        named = _pointer(os.path.join(entry, "gitdir"))
        if named is not None:
            checkout = os.path.dirname(os.path.normpath(os.path.join(entry, named)))
            listed[_key(checkout)] = (checkout, entry)
    if os.path.basename(normalized) == ".git":
        main = os.path.dirname(normalized)
        listed[_key(main)] = (main, common)
    listed[_key(workspace)] = (workspace, None)
    return listed


def _within(key: str, root: str) -> bool:
    """Whether ``key`` is ``root`` or lies inside it, both keys (``_key``), compared as strings."""
    return key == root or key.startswith(root.rstrip(os.sep) + os.sep)


def _covers(root: Path, requested: str) -> bool:
    """Whether ``requested`` resolved is ``root``, which is resolved already, or lies inside it.

    The rule ``_covers`` in src/daemon/workspaces.py applies to a named workspace, restated
    here: the runner imports this module, every module it imports must be an autodev control
    path (tests/test_schedules_paths.py), and that module imports others that are not.
    tests/test_subagent_preflight.py holds the two to the same answers.
    """
    try:
        target = Path(requested).expanduser()
        if not target.is_absolute():
            target = root / target
        return target.resolve().is_relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return False


def _granted(checkout: str, roots: tuple[str, ...]) -> bool:
    """Whether one of ``roots``, the roots the caller is authorized for, covers ``checkout`` (CR #1056).

    The repository's list associates a checkout with the caller's workspace; it does not
    authorize the caller for that checkout, so none is inspected outside the caller's roots.
    A root covers a checkout as it covers a named workspace (``_covers``). The keys are
    compared first, so a checkout outside every root is never looked up.
    """
    key = _key(checkout)
    covering = [root for root in roots if _within(key, _key(root))]
    if not covering:
        return False
    return any(_covers(Path(root), checkout) for root in covering)


def _checkout(path: str, checkouts: dict[str, tuple[str, str | None]], granted: tuple[str, ...]) -> str | None:
    """The checkout to inspect for ``path``, a path a brief names; None when it is none of ``checkouts``.

    ``path`` is compared with them as a string and never touched itself: a UNC or device path,
    and a path that no checkout has (another spelling of one included), are skipped without a
    lookup, so a brief can make the server neither contact a network share nor read another
    directory. A match answers with the checkout as recorded, which alone is looked up and
    given to git from then on: the brief's own spelling has the same key but can lead
    elsewhere, as ``/repos/main/link/..`` does when ``link`` is a symlink (CR #1056). A recorded
    checkout that no root of ``granted`` covers is skipped too, before it is looked up
    (``_granted``). A recorded checkout is then confirmed from its own side: a linked worktree
    has to use the entry that lists it, the main checkout the common directory.
    """
    if is_remote(path) or (key := _key(path)) not in checkouts:
        return None
    checkout, git_dir = checkouts[key]
    if not _granted(checkout, granted):
        return None
    if git_dir is None:
        return checkout
    used = _own_git_dir(checkout)
    return checkout if used is not None and _same(used, git_dir) else None


# --- the base of a named worktree ----------------------------------------------------------------

# Where a repository says which branch is its default, most telling first.
_DEFAULT_REFS = ("refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master",
                 "refs/heads/main", "refs/heads/master")


def _git(worktree: str, deadline: float, *arguments: str) -> subprocess.CompletedProcess | None:
    """One read-only git query in ``worktree``; None when git is missing, cannot start or runs out.

    A query runs at most GIT_TIMEOUT seconds and never past ``deadline`` (``time.monotonic``).
    The path comes from a brief, so the repository is not declared safe: git's own ownership
    check stays in force, and a repository it distrusts is left unchecked. The queries read
    refs and history only, which run no hook, and a partial clone is never asked to fetch.
    """
    timeout = min(GIT_TIMEOUT, deadline - time.monotonic())
    if timeout <= 0:
        return None
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        # Never the server's stdin: under stdio it is the MCP pipe, where git for Windows blocks.
        return subprocess.run(
            [executables.path("git"), "--no-optional-locks", "-C", worktree, *arguments], capture_output=True,
            stdin=subprocess.DEVNULL, text=True, timeout=timeout, check=False, env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None


def _output(done: subprocess.CompletedProcess | None) -> str:
    return done.stdout.strip() if done is not None and done.returncode == 0 else ""


def _commit(worktree: str, deadline: float, name: str) -> str | None:
    """The commit ``name`` resolves to in the worktree's repository, or None."""
    value = _output(_git(worktree, deadline, "rev-parse", "--verify", "--quiet", "--end-of-options",
                         f"{name}^{{commit}}"))
    return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None


def _count(worktree: str, deadline: float, *revisions: str) -> int | None:
    """How many commits ``revisions`` select, or None when git could not say."""
    value = _output(_git(worktree, deadline, "rev-list", "--count", *revisions))
    return int(value) if value.isdigit() else None


def _default_branch(worktree: str, deadline: float) -> tuple[str, str] | None:
    """The default branch as this repository knows it, as (name, commit); None when it names none."""
    listed = {}
    for line in _output(_git(worktree, deadline, "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                             *_DEFAULT_REFS)).splitlines():
        name, _, rest = line.partition(" ")
        commit, _, target = rest.partition(" ")
        listed[name] = (target or name, commit)
    for name in _DEFAULT_REFS:
        if name in listed:
            target, commit = listed[name]
            return re.sub(r"^refs/(?:remotes|heads)/", "", target), commit
    return None


def base_mismatch(named: NamedWorktree, deadline: float = float("inf")) -> Diagnostic | None:
    """The refusal for a worktree that is not cut from the parent its brief states, else None.

    A parent pinned to a commit is exact: the worktree's HEAD contains that commit or it does
    not. A parent named only by a ref may have moved on since the worktree was cut, so a
    worktree that is merely behind passes; it is refused when it holds none of the commits
    that ref has beyond the default branch, which is what a worktree cut from the default
    branch looks like. History cannot tell that from a worktree cut from the parent before
    the parent had those commits, or whose base the default branch has since taken in: there
    the brief is right, and a commit after the ref pins the check. A ref that is the default
    branch itself has no such commits, so only a commit can show a wrong base under it.
    Whatever git cannot answer (no such directory, no repository, an unknown ref, no default
    branch, no answer before ``deadline``) leaves the worktree unchecked.
    """
    if not os.path.isdir(named.path):
        return None
    head = _commit(named.path, deadline, "HEAD")
    parent = _commit(named.path, deadline, named.commit or named.ref) if head else None
    if parent is None or parent == head:
        return None
    contained = _git(named.path, deadline, "merge-base", "--is-ancestor", parent, head)
    if contained is None or contained.returncode != 1:
        return None  # 0: the worktree holds the parent; anything else: git could not say
    if named.commit:
        return diagnostic(named.entry, "worktree_base_mismatch",
                          f"The worktree named here does not contain {_clip(named.commit, 12)}, the commit this "
                          "entry says it is cut from. Cut it from that commit or state the base it has, then "
                          "prepare again.")
    default = _default_branch(named.path, deadline)
    if default is None:
        return None
    name, tip = default
    own = _count(named.path, deadline, parent, f"^{tip}")
    if not own or _count(named.path, deadline, parent, f"^{tip}", f"^{head}") != own:
        return None  # the parent adds nothing to the default branch, or the worktree holds some of it
    return diagnostic(named.entry, "worktree_base_mismatch",
                      f"The worktree named here holds nothing of {_clip(named.ref)} beyond the default branch "
                      f"{_clip(name)}: it looks cut from that branch. Cut it from that ref, or name its base commit "
                      "after the ref, then prepare again.")


def _inspected(worktrees: tuple[NamedWorktree, ...], workspace: Workspace, deadline: float) -> list[Diagnostic]:
    """The refusals for those of ``worktrees`` that are checkouts of the workspace's repository it is granted."""
    common = _common_dir(workspace.root)
    checkouts = _checkouts(common, workspace.root) if common is not None else {}
    found = []
    for named in worktrees if checkouts else ():
        if time.monotonic() >= deadline:
            break
        checkout = _checkout(named.path, checkouts, workspace.granted)
        if checkout is not None and (refusal := base_mismatch(replace(named, path=checkout), deadline)) is not None:
            found.append(refusal)
    return found


def inspect_worktrees(preflight: Preflight,
                      workspace: str | Workspace | Callable[[], str | Workspace | None] | None) -> Preflight:
    """``preflight`` with the base of its worktrees checked, of those in the workspace's repository.

    ``workspace`` is the caller's workspace (``Workspace``, or its root alone), or a function
    that finds it, which is then called in the inspection's own thread and under its deadline:
    the MCP endpoint resolves its caller's workspace there, so that a path lookup that stalls
    holds neither the server's loop nor a shared worker. A named worktree is inspected only
    when the workspace's repository lists it as a checkout and one of the roots the caller is
    granted covers that checkout, and then at the path the listing records (``_checkout``); any
    other is skipped without a diagnostic, and so is every worktree when there is no
    workspace. The inspection reads the disk and asks git about checkouts a brief chose, so it
    runs in a thread of its own and is given up after DEADLINE seconds in all, finding the
    workspace included: a stalled filesystem then holds that thread and no shared worker, and
    the worktrees stay unchecked. While MAX_INSPECTIONS such threads are running, nothing more
    is inspected.
    """
    unchecked = Preflight(preflight.refusals, preflight.warnings)
    if not preflight.worktrees or preflight.refusals or workspace is None or not _SLOTS.acquire(blocking=False):
        return unchecked
    deadline, done, found = time.monotonic() + DEADLINE, threading.Event(), []

    def run() -> None:
        try:
            caller = workspace() if callable(workspace) else workspace
            if caller is not None:
                found.extend(_inspected(preflight.worktrees, _workspace(caller), deadline))
        except Exception:  # advisory: whatever goes wrong leaves the worktrees unchecked
            logger.warning("The brief preflight could not inspect the named worktrees", exc_info=True)
        finally:
            _SLOTS.release()
            done.set()

    try:
        # In the caller's context: finding the workspace may read the request's own variables.
        threading.Thread(target=contextvars.copy_context().run, args=(run,), name="brief-preflight",
                         daemon=True).start()
    except RuntimeError:  # no thread to be had
        _SLOTS.release()
        return unchecked
    if not done.wait(DEADLINE):
        return unchecked
    return Preflight(tuple(found[:MAX_ERRORS]), preflight.warnings)


# --- the whole preflight -------------------------------------------------------------------------

def check(request: PreparationRequest, workspace: str | Workspace | None = None) -> Preflight:
    """Every finding for one valid request, the cheap checks first.

    The patterns over the brief run before anything touches the disk, and a brief they refuse
    is answered without asking git: a worktree is inspected only for a brief whose words
    already pass, and only for a caller that names its ``workspace`` (``inspect_worktrees``),
    within the roots that workspace is granted. Without one the worktrees to check are
    returned in ``worktrees``, unchecked.
    """
    refusals = format_conflicts(request)
    warnings, worktrees = named_paths(request)
    found = Preflight(tuple(refusals[:MAX_ERRORS]), tuple(warnings[:MAX_ERRORS]),
                      () if refusals else tuple(dict.fromkeys(worktrees))[:MAX_WORKTREES])
    return inspect_worktrees(found, workspace) if workspace is not None else found


def check_arguments(arguments: dict) -> Preflight | None:
    """``check`` for raw tool arguments; None when they are not a valid request.

    The MCP endpoint calls this before it touches the work map or the artifact store, so a
    refused brief publishes nothing. An invalid request is left for the preparation itself to
    report, with the diagnostics it always gave.
    """
    try:
        return check(PreparationRequest.model_validate(bounded_object(arguments, max_chars=MAX_REQUEST_CHARS)))
    except (ContractError, ValidationError):
        return None
