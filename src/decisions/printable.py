"""Text drawn with nothing in it hidden: what the command line prints from a log and what a question shows of an action."""
from __future__ import annotations

import re
import unicodedata

from src.decisions import validation as v

# What verify draws as an escape: the control, format, separator, private use and unassigned categories, every code
# point of the core's tables of those that draw nothing or no ink and of the overlay marks, every whitespace but
# U+0020, every U+0020 before a line feed or at the end of the text, and every combining mark of a run after the
# second (a mark of the core's table, or of the categories Mn and Me by this Python's own Unicode data).
HIDDEN_CATEGORIES = ("Cc", "Cf", "Zl", "Zp", "Co", "Cn")
MARK_CATEGORIES = ("Mn", "Me")
# How many combining marks of a run verify draws before it draws the next one as an escape, as the page does.
MARKS_SHOWN = 2
_ENDING_SPACES = re.compile(r" +(?=\n|\Z)")


def printable(text: object) -> str:
    """Text as verify prints it: every control, format, separator, private use or unassigned character, every code
    point that draws nothing or no ink, every overlay mark, every whitespace other than U+0020, every U+0020 that ends a
    line or the text, and every combining mark of a run after the second, written as a visible escape
    (``\\u{XXXX}``), so a value from the log can neither move the terminal's cursor, rewrite a line nor hide text in
    what verify shows."""
    value = str(text)
    ending = {index for found in _ENDING_SPACES.finditer(value) for index in range(found.start(), found.end())}
    out, marks = [], 0
    for index, char in enumerate(value):
        marks = marks + 1 if v.MARK.match(char) or unicodedata.category(char) in MARK_CATEGORIES else 0
        if (unicodedata.category(char) in HIDDEN_CATEGORIES or v.INVISIBLE.match(char) or v.BLANK.match(char)
                or v.OVERLAY.match(char) or v.REFUSED_SPACE.match(char) or index in ending or marks > MARKS_SHOWN):
            out.append(f"\\u{{{ord(char):04X}}}")
        else:
            out.append(char)
    return "".join(out)
