"""Edit a client's JSON configuration as text, so that every byte the edit is not about stays as it was.

A client's settings hold its user's own formatting, escapes and numbers, which reading them as JSON and writing them again
would change. The uninstaller and the installer of the gate for decisions about people both edit them here. Only the
standard library is imported, because the uninstaller also runs without the virtual environment.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Callable, Sequence


@dataclass
class _Node:
    kind: str  # object, array, scalar
    start: int
    end: int
    members: list = field(default_factory=list)  # object: (key, key_start, value_node); array: value_node


class _Parser:
    def __init__(self, text: str):
        self.text = text

    def skip(self, i: int) -> int:
        while i < len(self.text) and self.text[i] in " \t\r\n":
            i += 1
        return i

    def string(self, i: int) -> int:
        i += 1
        while self.text[i] != '"':
            i += 2 if self.text[i] == "\\" else 1
        return i + 1

    def value(self, i: int) -> _Node:
        i = self.skip(i)
        char = self.text[i]
        if char == "{":
            node, i = _Node("object", i, -1), self.skip(i + 1)
            if self.text[i] == "}":
                node.end = i + 1
                return node
            while True:
                key_start = self.skip(i)
                key_end = self.string(key_start)
                key = json.loads(self.text[key_start:key_end])
                i = self.skip(key_end)
                if self.text[i] != ":":
                    raise ValueError("expected ':'")
                child = self.value(i + 1)
                node.members.append((key, key_start, child))
                i = self.skip(child.end)
                if self.text[i] == ",":
                    i += 1
                    continue
                if self.text[i] != "}":
                    raise ValueError("expected '}'")
                node.end = i + 1
                return node
        if char == "[":
            node, i = _Node("array", i, -1), self.skip(i + 1)
            if self.text[i] == "]":
                node.end = i + 1
                return node
            while True:
                child = self.value(i)
                node.members.append(child)
                i = self.skip(child.end)
                if self.text[i] == ",":
                    i += 1
                    continue
                if self.text[i] != "]":
                    raise ValueError("expected ']'")
                node.end = i + 1
                return node
        if char == '"':
            return _Node("scalar", i, self.string(i))
        match = re.compile(r"-?[0-9.eE+-]+|true|false|null").match(self.text, i)
        if not match:
            raise ValueError(f"unexpected character at {i}")
        return _Node("scalar", i, match.end())


def _starts(node: _Node) -> list[int]:
    return [key_start for _, key_start, _ in node.members] if node.kind == "object" else [m.start for m in node.members]


def _ends(node: _Node) -> list[int]:
    return [child.end for _, _, child in node.members] if node.kind == "object" else [m.end for m in node.members]


def _spans(node: _Node, removed: set[int]) -> list[tuple[int, int]]:
    """The text ranges that remove the members ``removed`` of one object or array with their commas."""
    starts, ends = _starts(node), _ends(node)
    kept = [index for index in range(len(starts)) if index not in removed]
    if not kept:
        return [(node.start + 1, node.end - 1)]
    spans = []
    for index in sorted(removed):
        after = next((other for other in kept if other > index), None)
        if after is not None:  # up to the next kept member: this member and the comma after it
            spans.append((starts[index], starts[after]))
        else:  # the last ones: from the end of the last kept member, with the comma before
            spans.append((ends[max(other for other in kept if other < index)], ends[index]))
    return spans


def _find_all(node: _Node, path: Sequence, value_test=None) -> list[tuple[_Node, int]]:
    """Every member at ``path`` (``*``: any key, ``[]``: matching elements, integers: array indices)."""
    if not path:
        return []
    head, rest = path[0], path[1:]
    found: list[tuple[_Node, int]] = []
    if node.kind == "object":
        for index, (key, _, child) in enumerate(node.members):
            if head != "*" and key != head:
                continue
            found += [(node, index)] if not rest else _find_all(child, rest, value_test)
    elif node.kind == "array" and head == "[]" and value_test is not None:
        found += [(node, index) for index, child in enumerate(node.members) if value_test(child)]
    elif node.kind == "array" and isinstance(head, int) and 0 <= head < len(node.members):
        found += [(node, head)] if not rest else _find_all(node.members[head], rest, value_test)
    return found


def _drop(document, path: Sequence, value_test=None) -> None:
    """The same removal on the parsed document, to check the text edit against."""
    head, rest = path[0], path[1:]
    if isinstance(document, dict):
        for key in list(document):
            if head in ("*", key):
                if rest:
                    _drop(document[key], rest, value_test)
                else:
                    del document[key]
    elif isinstance(document, list) and head == "[]":
        document[:] = [value for value in document if not value_test(value)]
    elif isinstance(document, list) and isinstance(head, int) and 0 <= head < len(document):
        if rest:
            _drop(document[head], rest, value_test)
        else:
            del document[head]


def remove_json_members(content: bytes, removals: Sequence[tuple[Sequence, Callable | None]],
                        *, drop_if_empty: Sequence[Sequence[str]] = (), delete_when=None) -> bytes | None:
    """Remove the members at each path, checking the result parses to the same edit of the document.

    ``removals`` holds ``(path, value_test)``: a path of keys (``*`` for any key), ending in ``[]``
    with a ``value_test`` on the raw element text for array elements. ``drop_if_empty`` names
    containers removed once an edit left them empty. Returns None when the result would equal
    ``delete_when`` (a file that only held Agents-Core).
    """
    bom = content.startswith(b"\xef\xbb\xbf")
    text = content[3:].decode("utf-8") if bom else content.decode("utf-8")
    expected = json.loads(text)
    if not isinstance(expected, dict):
        raise ValueError("the file's root is not a JSON object; edit it yourself")
    # One parse: every match is cut from the original offsets, from the end of the text backwards.
    root = _Parser(text).value(0)
    removed: dict[int, tuple[_Node, set[int]]] = {}

    def mark(found: list[tuple[_Node, int]]) -> None:
        for node, index in found:
            removed.setdefault(id(node), (node, set()))[1].add(index)

    for path, test in removals:
        _drop(expected, path, (lambda value, test=test: test(json.dumps(value))) if test else None)
        mark(_find_all(root, path, (lambda node, test=test: test(text[node.start:node.end])) if test else None))
    if not removed:
        return content
    for path in drop_if_empty:
        current = expected
        for key in path[:-1]:
            current = current.get(key) if isinstance(current, dict) else None
        if isinstance(current, dict) and current.get(path[-1]) in ({}, []):
            del current[path[-1]]
            mark(_find_all(root, path))
    spans = sorted(span for node, indexes in removed.values() for span in _spans(node, indexes))
    merged: list[list[int]] = []
    for start, stop in spans:  # spans nest or are disjoint: a removed member may hold removed members
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    for start, stop in reversed(merged):
        text = text[:start] + text[stop:]
    if json.loads(text) != expected:
        raise ValueError("the edit did not leave the rest of the file as it was; edit it yourself")
    if delete_when is not None and expected in delete_when:
        return None
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


def remove_handlers(content: bytes, owned: Callable[[dict], bool], *, delete_when=None) -> bytes | None:
    """Take the hook handlers ``owned`` names out of a client's settings, with the groups, the events and the ``hooks``
    member they leave empty. ``delete_when`` is ``remove_json_members``'s."""
    document = json.loads(content.decode("utf-8-sig"))
    hooks = document.get("hooks") if isinstance(document, dict) else None
    removals, empty = [], []
    for event, groups in hooks.items() if isinstance(hooks, dict) else ():
        for index in reversed(range(len(groups) if isinstance(groups, list) else 0)):
            handlers = groups[index].get("hooks") if isinstance(groups[index], dict) else None
            ours = [place for place, handler in enumerate(handlers if isinstance(handlers, list) else [])
                    if isinstance(handler, dict) and owned(handler)]
            if ours and len(ours) == len(handlers):
                removals.append((("hooks", event, index), None))
            else:
                removals += [(("hooks", event, index, "hooks", place), None) for place in reversed(ours)]
            if ours and ("hooks", event) not in empty:
                empty.append(("hooks", event))
    if not removals:
        return content
    _once(content, [("hooks",), *empty])
    return remove_json_members(content, removals, drop_if_empty=[*empty, ("hooks",)], delete_when=delete_when)


def append_json(content: bytes, path: Sequence[str], items: Sequence) -> bytes:
    """Put ``items`` at the end of the array at ``path``, a path of object keys, and the objects and the array that are
    missing at the end of what holds them. Every byte that was there stays, and what is added is written in the file's own
    style, so ``remove_json_members`` takes out exactly what this put in."""
    bom = content.startswith(b"\xef\xbb\xbf")
    text = content[3:].decode("utf-8") if bom else content.decode("utf-8")
    json.loads(text)  # the parser below takes only what is JSON
    _once(content, [path[:end + 1] for end in range(len(path))])
    node, missing, depth = _Parser(text).value(0), list(path), 0
    while missing and node.kind == "object":
        inner = [child for key, _, child in node.members if key == missing[0]]
        if not inner:
            break
        node, missing, depth = inner[0], missing[1:], depth + 1
    if node.kind != ("object" if missing else "array"):
        raise ValueError(f"expected an {'object' if missing else 'array'} on the way to {'.'.join(path)}")
    value = list(items)
    for key in reversed(missing[1:]):
        value = {key: value}
    # The space before the last member shows the style of the file here, which an only member on the same line and an empty
    # object or array do not.
    starts, ends = _starts(node), _ends(node)
    line = "\r\n" if "\r\n" in text else "\n"
    unit = re.match(r"\{\s*\n([ \t]+)", text)
    unit = unit[1] if unit else "  "
    if starts:
        space = text[ends[-2]:starts[-1]].partition(",")[2] if len(ends) > 1 else text[node.start + 1:starts[-1]] or " "
        after = ""
    else:
        space, after = (line + unit * (depth + 1), line + unit * depth) if "\n" in text else ("", "")
    margin = space.rpartition("\n")[2] if "\n" in space else None

    def written(item) -> str:
        if margin is None:
            return json.dumps(item, ensure_ascii=False)
        return json.dumps(item, ensure_ascii=False, indent=unit).replace("\n", line + margin)
    added = ([f"{json.dumps(missing[0], ensure_ascii=False)}: {written(value)}"] if missing else
             [written(item) for item in value])
    place = ends[-1] if ends else node.start + 1
    new = "".join(("," if number or ends else "") + space + item for number, item in enumerate(added)) + after
    text = text[:place] + new + text[place:]
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


def _once(content: bytes, paths: Sequence[Sequence[str]]) -> None:
    """Refuse a file that names a member on one of the paths twice: readers take the last one and drop the other, so an
    edit of either would change what nobody sees."""
    root = _Parser(content.decode("utf-8-sig")).value(0)
    for path in paths:
        if len(_find_all(root, path)) > 1:
            raise ValueError(f"the file names {'.'.join(path)} twice; edit it yourself")
