"""What a decision may hold and what an operation may ask, checked before anything is written.

Every caller field has one normaliser here. The writer stores only what a normaliser returned, and
the fold (``fold.py``) holds a stored value to the same rule by normalising it again: a value that
does not come back unchanged is a line no writer wrote, and it is skipped. A refusal names the field
and the code and never repeats the caller's own text.

These limits and normalisers decide which events apply, so they are part of the log's format: the
core specification (docs/decisions-spec/0000-core.md, The fold's rules) holds them in a table, a test
fails when this module differs from it, and a later version changes one only through an addendum whose
events are critical. A character is a code point; what whitespace, a refused space, a control character, a
format character, a character that draws nothing and one that draws no ink are is defined here once, by explicit
lists rather than by the Unicode tables of the running Python, so every reader of every version agrees; so is a
combining mark, an overlay mark and how many marks a text holds in a row.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re

from src.decisions.canonical import DIGEST, LINE_DEPTH, canonical, value_nesting
from src.safe_store import StoreError

# One tool call; the import command takes a larger array in one write.
MAX_OPS = 50
IMPORT_MAX_OPS = 1_000
KEY = re.compile(r"[a-z0-9._:/-]{1,120}")
# A decision's id: 16 random bytes made at its first ask, never derived from its key.
UID = re.compile(r"[0-9a-f]{32}")
OPTION_KEY = re.compile(r"[a-z0-9-]{1,16}")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# An ext key names the addendum that defines it: ``<addendum id>/<name>``; the core defines none.
EXT_KEY = re.compile(r"(?!0000/)[0-9]{4}/[a-z0-9][a-z0-9._-]{0,63}")
# The time every event is stamped with, and the only form a stored time takes.
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# Whitespace: the code points a one-line text turns into one space and a text trims at both ends.
WHITESPACE = ("\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
              "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")
# Control characters (Unicode category Cc): plain text keeps tabs and line breaks and refuses the others.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Format characters (category Cf, as Unicode 16.0 assigns it): invisible, or reordering what is drawn around
# them, so no text the owner reads or signs holds one.
FORMAT_RANGES = ((0x00AD, 0x00AD), (0x0600, 0x0605), (0x061C, 0x061C), (0x06DD, 0x06DD), (0x070F, 0x070F),
                 (0x0890, 0x0891), (0x08E2, 0x08E2), (0x180E, 0x180E), (0x200B, 0x200F), (0x202A, 0x202E),
                 (0x2060, 0x2064), (0x2066, 0x206F), (0xFEFF, 0xFEFF), (0xFFF9, 0xFFFB), (0x110BD, 0x110BD),
                 (0x110CD, 0x110CD), (0x13430, 0x1343F), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
                 (0xE0001, 0xE0001), (0xE0020, 0xE007F))
FORMAT = re.compile("[" + "".join(re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high != low else "")
                                  for low, high in FORMAT_RANGES) + "]")
# Code points that draw nothing: every one with the Unicode property Default_Ignorable_Code_Point as of Unicode 17.0,
# reserved ones included (the core's own table, which never follows a later Unicode). A text drops the two emoji
# presentation selectors, U+FE0E and U+FE0F, and holds none of the others: no text the owner reads or signs, and no
# string an export carries, holds a character nobody sees.
INVISIBLE_RANGES = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
                    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
                    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
                    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))
INVISIBLE = re.compile("[" + "".join(re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high != low else "")
                                     for low, high in INVISIBLE_RANGES) + "]")
PRESENTATION_SELECTORS = re.compile("[\ufe0e\ufe0f]")
# Code points that draw no ink although they are neither whitespace nor default-ignorable: U+2800 BRAILLE PATTERN
# BLANK, U+303F IDEOGRAPHIC HALF FILL SPACE, U+13441 and U+13442 EGYPTIAN HIEROGLYPH FULL and HALF BLANK, U+16FE4
# KHITAN SMALL SCRIPT FILLER and U+1D159 MUSICAL SYMBOL NULL NOTEHEAD, as Unicode 17.0 describes them, and U+FFFC
# OBJECT REPLACEMENT CHARACTER, a placeholder a font may draw with no advance and no ink (the system font of a Mac
# does). The core's own frozen table, refused wherever the default-ignorable one is.
BLANK_RANGES = ((0x2800, 0x2800), (0x303F, 0x303F), (0xFFFC, 0xFFFC), (0x13441, 0x13442), (0x16FE4, 0x16FE4),
                (0x1D159, 0x1D159))
BLANK = re.compile("[" + "".join(re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high != low else "")
                                 for low, high in BLANK_RANGES) + "]")
# Combining marks: every code point whose General_Category in Unicode 17.0 is Mn or Me, generated from that version's
# UnicodeData.txt (2,072 code points). The core states the table's size and the SHA-256 of its code points in ascending
# order, each written as UnicodeData.txt writes it and followed by a line feed, and a test holds this table to both. A
# mark draws on the character before it, and marks stacked there can draw over one another: no text, one line, label or
# ext string holds a run of more than MARK_RUN_MAX of them in a row.
MARK_RANGES = ((0x0300, 0x036F), (0x0483, 0x0489), (0x0591, 0x05BD), (0x05BF, 0x05BF), (0x05C1, 0x05C2),
               (0x05C4, 0x05C5), (0x05C7, 0x05C7), (0x0610, 0x061A), (0x064B, 0x065F), (0x0670, 0x0670),
               (0x06D6, 0x06DC), (0x06DF, 0x06E4), (0x06E7, 0x06E8), (0x06EA, 0x06ED), (0x0711, 0x0711),
               (0x0730, 0x074A), (0x07A6, 0x07B0), (0x07EB, 0x07F3), (0x07FD, 0x07FD), (0x0816, 0x0819),
               (0x081B, 0x0823), (0x0825, 0x0827), (0x0829, 0x082D), (0x0859, 0x085B), (0x0897, 0x089F),
               (0x08CA, 0x08E1), (0x08E3, 0x0902), (0x093A, 0x093A), (0x093C, 0x093C), (0x0941, 0x0948),
               (0x094D, 0x094D), (0x0951, 0x0957), (0x0962, 0x0963), (0x0981, 0x0981), (0x09BC, 0x09BC),
               (0x09C1, 0x09C4), (0x09CD, 0x09CD), (0x09E2, 0x09E3), (0x09FE, 0x09FE), (0x0A01, 0x0A02),
               (0x0A3C, 0x0A3C), (0x0A41, 0x0A42), (0x0A47, 0x0A48), (0x0A4B, 0x0A4D), (0x0A51, 0x0A51),
               (0x0A70, 0x0A71), (0x0A75, 0x0A75), (0x0A81, 0x0A82), (0x0ABC, 0x0ABC), (0x0AC1, 0x0AC5),
               (0x0AC7, 0x0AC8), (0x0ACD, 0x0ACD), (0x0AE2, 0x0AE3), (0x0AFA, 0x0AFF), (0x0B01, 0x0B01),
               (0x0B3C, 0x0B3C), (0x0B3F, 0x0B3F), (0x0B41, 0x0B44), (0x0B4D, 0x0B4D), (0x0B55, 0x0B56),
               (0x0B62, 0x0B63), (0x0B82, 0x0B82), (0x0BC0, 0x0BC0), (0x0BCD, 0x0BCD), (0x0C00, 0x0C00),
               (0x0C04, 0x0C04), (0x0C3C, 0x0C3C), (0x0C3E, 0x0C40), (0x0C46, 0x0C48), (0x0C4A, 0x0C4D),
               (0x0C55, 0x0C56), (0x0C62, 0x0C63), (0x0C81, 0x0C81), (0x0CBC, 0x0CBC), (0x0CBF, 0x0CBF),
               (0x0CC6, 0x0CC6), (0x0CCC, 0x0CCD), (0x0CE2, 0x0CE3), (0x0D00, 0x0D01), (0x0D3B, 0x0D3C),
               (0x0D41, 0x0D44), (0x0D4D, 0x0D4D), (0x0D62, 0x0D63), (0x0D81, 0x0D81), (0x0DCA, 0x0DCA),
               (0x0DD2, 0x0DD4), (0x0DD6, 0x0DD6), (0x0E31, 0x0E31), (0x0E34, 0x0E3A), (0x0E47, 0x0E4E),
               (0x0EB1, 0x0EB1), (0x0EB4, 0x0EBC), (0x0EC8, 0x0ECE), (0x0F18, 0x0F19), (0x0F35, 0x0F35),
               (0x0F37, 0x0F37), (0x0F39, 0x0F39), (0x0F71, 0x0F7E), (0x0F80, 0x0F84), (0x0F86, 0x0F87),
               (0x0F8D, 0x0F97), (0x0F99, 0x0FBC), (0x0FC6, 0x0FC6), (0x102D, 0x1030), (0x1032, 0x1037),
               (0x1039, 0x103A), (0x103D, 0x103E), (0x1058, 0x1059), (0x105E, 0x1060), (0x1071, 0x1074),
               (0x1082, 0x1082), (0x1085, 0x1086), (0x108D, 0x108D), (0x109D, 0x109D), (0x135D, 0x135F),
               (0x1712, 0x1714), (0x1732, 0x1733), (0x1752, 0x1753), (0x1772, 0x1773), (0x17B4, 0x17B5),
               (0x17B7, 0x17BD), (0x17C6, 0x17C6), (0x17C9, 0x17D3), (0x17DD, 0x17DD), (0x180B, 0x180D),
               (0x180F, 0x180F), (0x1885, 0x1886), (0x18A9, 0x18A9), (0x1920, 0x1922), (0x1927, 0x1928),
               (0x1932, 0x1932), (0x1939, 0x193B), (0x1A17, 0x1A18), (0x1A1B, 0x1A1B), (0x1A56, 0x1A56),
               (0x1A58, 0x1A5E), (0x1A60, 0x1A60), (0x1A62, 0x1A62), (0x1A65, 0x1A6C), (0x1A73, 0x1A7C),
               (0x1A7F, 0x1A7F), (0x1AB0, 0x1ADD), (0x1AE0, 0x1AEB), (0x1B00, 0x1B03), (0x1B34, 0x1B34),
               (0x1B36, 0x1B3A), (0x1B3C, 0x1B3C), (0x1B42, 0x1B42), (0x1B6B, 0x1B73), (0x1B80, 0x1B81),
               (0x1BA2, 0x1BA5), (0x1BA8, 0x1BA9), (0x1BAB, 0x1BAD), (0x1BE6, 0x1BE6), (0x1BE8, 0x1BE9),
               (0x1BED, 0x1BED), (0x1BEF, 0x1BF1), (0x1C2C, 0x1C33), (0x1C36, 0x1C37), (0x1CD0, 0x1CD2),
               (0x1CD4, 0x1CE0), (0x1CE2, 0x1CE8), (0x1CED, 0x1CED), (0x1CF4, 0x1CF4), (0x1CF8, 0x1CF9),
               (0x1DC0, 0x1DFF), (0x20D0, 0x20F0), (0x2CEF, 0x2CF1), (0x2D7F, 0x2D7F), (0x2DE0, 0x2DFF),
               (0x302A, 0x302D), (0x3099, 0x309A), (0xA66F, 0xA672), (0xA674, 0xA67D), (0xA69E, 0xA69F),
               (0xA6F0, 0xA6F1), (0xA802, 0xA802), (0xA806, 0xA806), (0xA80B, 0xA80B), (0xA825, 0xA826),
               (0xA82C, 0xA82C), (0xA8C4, 0xA8C5), (0xA8E0, 0xA8F1), (0xA8FF, 0xA8FF), (0xA926, 0xA92D),
               (0xA947, 0xA951), (0xA980, 0xA982), (0xA9B3, 0xA9B3), (0xA9B6, 0xA9B9), (0xA9BC, 0xA9BD),
               (0xA9E5, 0xA9E5), (0xAA29, 0xAA2E), (0xAA31, 0xAA32), (0xAA35, 0xAA36), (0xAA43, 0xAA43),
               (0xAA4C, 0xAA4C), (0xAA7C, 0xAA7C), (0xAAB0, 0xAAB0), (0xAAB2, 0xAAB4), (0xAAB7, 0xAAB8),
               (0xAABE, 0xAABF), (0xAAC1, 0xAAC1), (0xAAEC, 0xAAED), (0xAAF6, 0xAAF6), (0xABE5, 0xABE5),
               (0xABE8, 0xABE8), (0xABED, 0xABED), (0xFB1E, 0xFB1E), (0xFE00, 0xFE0F), (0xFE20, 0xFE2F),
               (0x101FD, 0x101FD), (0x102E0, 0x102E0), (0x10376, 0x1037A), (0x10A01, 0x10A03), (0x10A05, 0x10A06),
               (0x10A0C, 0x10A0F), (0x10A38, 0x10A3A), (0x10A3F, 0x10A3F), (0x10AE5, 0x10AE6), (0x10D24, 0x10D27),
               (0x10D69, 0x10D6D), (0x10EAB, 0x10EAC), (0x10EFA, 0x10EFF), (0x10F46, 0x10F50), (0x10F82, 0x10F85),
               (0x11001, 0x11001), (0x11038, 0x11046), (0x11070, 0x11070), (0x11073, 0x11074), (0x1107F, 0x11081),
               (0x110B3, 0x110B6), (0x110B9, 0x110BA), (0x110C2, 0x110C2), (0x11100, 0x11102), (0x11127, 0x1112B),
               (0x1112D, 0x11134), (0x11173, 0x11173), (0x11180, 0x11181), (0x111B6, 0x111BE), (0x111C9, 0x111CC),
               (0x111CF, 0x111CF), (0x1122F, 0x11231), (0x11234, 0x11234), (0x11236, 0x11237), (0x1123E, 0x1123E),
               (0x11241, 0x11241), (0x112DF, 0x112DF), (0x112E3, 0x112EA), (0x11300, 0x11301), (0x1133B, 0x1133C),
               (0x11340, 0x11340), (0x11366, 0x1136C), (0x11370, 0x11374), (0x113BB, 0x113C0), (0x113CE, 0x113CE),
               (0x113D0, 0x113D0), (0x113D2, 0x113D2), (0x113E1, 0x113E2), (0x11438, 0x1143F), (0x11442, 0x11444),
               (0x11446, 0x11446), (0x1145E, 0x1145E), (0x114B3, 0x114B8), (0x114BA, 0x114BA), (0x114BF, 0x114C0),
               (0x114C2, 0x114C3), (0x115B2, 0x115B5), (0x115BC, 0x115BD), (0x115BF, 0x115C0), (0x115DC, 0x115DD),
               (0x11633, 0x1163A), (0x1163D, 0x1163D), (0x1163F, 0x11640), (0x116AB, 0x116AB), (0x116AD, 0x116AD),
               (0x116B0, 0x116B5), (0x116B7, 0x116B7), (0x1171D, 0x1171D), (0x1171F, 0x1171F), (0x11722, 0x11725),
               (0x11727, 0x1172B), (0x1182F, 0x11837), (0x11839, 0x1183A), (0x1193B, 0x1193C), (0x1193E, 0x1193E),
               (0x11943, 0x11943), (0x119D4, 0x119D7), (0x119DA, 0x119DB), (0x119E0, 0x119E0), (0x11A01, 0x11A0A),
               (0x11A33, 0x11A38), (0x11A3B, 0x11A3E), (0x11A47, 0x11A47), (0x11A51, 0x11A56), (0x11A59, 0x11A5B),
               (0x11A8A, 0x11A96), (0x11A98, 0x11A99), (0x11B60, 0x11B60), (0x11B62, 0x11B64), (0x11B66, 0x11B66),
               (0x11C30, 0x11C36), (0x11C38, 0x11C3D), (0x11C3F, 0x11C3F), (0x11C92, 0x11CA7), (0x11CAA, 0x11CB0),
               (0x11CB2, 0x11CB3), (0x11CB5, 0x11CB6), (0x11D31, 0x11D36), (0x11D3A, 0x11D3A), (0x11D3C, 0x11D3D),
               (0x11D3F, 0x11D45), (0x11D47, 0x11D47), (0x11D90, 0x11D91), (0x11D95, 0x11D95), (0x11D97, 0x11D97),
               (0x11EF3, 0x11EF4), (0x11F00, 0x11F01), (0x11F36, 0x11F3A), (0x11F40, 0x11F40), (0x11F42, 0x11F42),
               (0x11F5A, 0x11F5A), (0x13440, 0x13440), (0x13447, 0x13455), (0x1611E, 0x16129), (0x1612D, 0x1612F),
               (0x16AF0, 0x16AF4), (0x16B30, 0x16B36), (0x16F4F, 0x16F4F), (0x16F8F, 0x16F92), (0x16FE4, 0x16FE4),
               (0x1BC9D, 0x1BC9E), (0x1CF00, 0x1CF2D), (0x1CF30, 0x1CF46), (0x1D167, 0x1D169), (0x1D17B, 0x1D182),
               (0x1D185, 0x1D18B), (0x1D1AA, 0x1D1AD), (0x1D242, 0x1D244), (0x1DA00, 0x1DA36), (0x1DA3B, 0x1DA6C),
               (0x1DA75, 0x1DA75), (0x1DA84, 0x1DA84), (0x1DA9B, 0x1DA9F), (0x1DAA1, 0x1DAAF), (0x1E000, 0x1E006),
               (0x1E008, 0x1E018), (0x1E01B, 0x1E021), (0x1E023, 0x1E024), (0x1E026, 0x1E02A), (0x1E08F, 0x1E08F),
               (0x1E130, 0x1E136), (0x1E2AE, 0x1E2AE), (0x1E2EC, 0x1E2EF), (0x1E4EC, 0x1E4EF), (0x1E5EE, 0x1E5EF),
               (0x1E6E3, 0x1E6E3), (0x1E6E6, 0x1E6E6), (0x1E6EE, 0x1E6EF), (0x1E6F5, 0x1E6F5), (0x1E8D0, 0x1E8D6),
               (0x1E944, 0x1E94A), (0xE0100, 0xE01EF))
_MARK_CLASS = "[" + "".join(re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high != low else "")
                            for low, high in MARK_RANGES) + "]"
MARK = re.compile(_MARK_CLASS)
MARK_RUN_MAX = 3
MARK_RUN = re.compile(f"{_MARK_CLASS}{{{MARK_RUN_MAX + 1},}}")
# Overlay marks: every code point whose Canonical_Combining_Class in Unicode 17.0 is 1 (Overlay), each of them a mark.
# One draws over the character before it, whose own ink can cover its ink whole, so the core's own frozen table of them
# is refused wherever the blank one is.
OVERLAY_RANGES = ((0x0334, 0x0338), (0x1CD4, 0x1CD4), (0x1CE2, 0x1CE8), (0x20D2, 0x20D3), (0x20D8, 0x20DA),
                  (0x20E5, 0x20E6), (0x20EA, 0x20EB), (0x10A39, 0x10A39), (0x16AF0, 0x16AF4), (0x1BC9E, 0x1BC9E),
                  (0x1D167, 0x1D169))
OVERLAY = re.compile("[" + "".join(re.escape(chr(low)) + (f"-{re.escape(chr(high))}" if high != low else "")
                                   for low, high in OVERLAY_RANGES) + "]")
# The tab and every space of category Zs other than U+0020: they draw as U+0020 does, so no text, one line, label or
# ext string takes one. The only whitespace a text holds is U+0020 and the line feed, and a one line holds U+0020 only.
SPACES = "\t\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u205f\u3000"
REFUSED_SPACE = re.compile(f"[{re.escape(SPACES)}]")
# Line and paragraph separators (categories Zl and Zp), which no text and no ext string holds: a one line turns
# them into U+0020 with the other whitespace.
SEPARATORS = re.compile("[\u2028\u2029]")
# A line of a text indented by more than this many U+0020 is refused: indentation is the one run of spaces a text
# keeps, and it is drawn, but only so far.
INDENT_MAX = 12
_WHITESPACE_RUN = re.compile(f"[{re.escape(WHITESPACE)}]+")
_WHITESPACE_EDGES = re.compile(f"^[{re.escape(WHITESPACE)}]+|[{re.escape(WHITESPACE)}]+$")
_SPACE_RUN = re.compile(" {2,}")
_EMPTY_LINES = re.compile("\n{3,}")
# A link is never followed by the store, but the page draws it as a link: it holds only printable ASCII, U+0021 to
# U+007E, without the quotation mark, the angle brackets and the backslash, so a stored URL needs no escaping anywhere
# and draws every character it holds (a link to a page whose address is not ASCII is percent-encoded by its writer).
URL_REFUSED = re.compile(r'[^\x21-\x7e]|["<>\\]')
LINK_SCHEMES = ("https://", "claude://")

TITLE_MAX = 160
QUESTION_MAX = 4_000
CONTEXT_MAX = 4_000
OPTIONS_MAX = 8
OPTION_LABEL_MAX = 200
OPTION_DETAIL_MAX = 1_000
RECOMMENDATION_MAX = 1_000
RECOMMENDED_BY_MAX = 80
GROUP_MAX = 80
BLOCKS_MAX = 20
BLOCK_MAX = 200
DEPENDS_MAX = 20
FOLLOWS_MAX = 20
LINKS_MAX = 20
LINK_LABEL_MAX = 120
URL_MAX = 500
SOURCE_KEYS = ("thread", "agent", "flow")
SOURCE_MAX = 80
REASON_MAX = 500
ANSWER_TEXT_MAX = 2_000
QUOTE_MAX = 1_000
RECORDED_BY_MAX = 80
COMMENT_MAX = 2_000
DEFER_MAX_SECONDS = 90 * 24 * 3600
EXPECTED_MAX = 1_000
NOTE_MAX = 2_000
OUTCOME_LINKS_MAX = 10
AGENT_MAX = 80
CONFIDENCE_RANGE = (50, 100)
REVIEW_MAX_DAYS = 730
EXT_KEYS_MAX = 16
EXT_MAX_BYTES = 4_096
# ext sits in a body, which sits in a line: the line's levels of arrays and objects stay within LINE_DEPTH. In a
# statement or an item, which sit in a body, it stands one level deeper, so it goes one level less deep.
EXT_DEPTH_MAX = LINE_DEPTH - 2
EXT_SIGNED_DEPTH_MAX = LINE_DEPTH - 3

PRIORITIES = ("now", "soon", "later")
STATUSES = ("open", "answered", "deferred", "withdrawn")
VERDICTS = ("better", "as_expected", "worse", "mixed", "unclear")
# What an agent asks through decision_update and the import command, and what only the user does,
# through the Decisions tab of the web UI. Both record outcomes: the user's, and the consequences an
# agent observes.
AGENT_OPS = ("ask", "withdraw", "answer_from_chat", "outcome")
UI_OPS = ("answer", "defer", "comment", "reopen", "accept_recommended", "outcome", "reveal", "publish")
# The user's actions a passkey signs once a signer is enrolled; a reopening is signed when the answer
# it takes away is signed, and a deferral never is.
SIGNED_OPS = ("answer", "accept_recommended", "outcome", "reveal", "publish", "comment")
REOPEN = "reopen"
FIELDS = ("title", "question", "context", "options", "recommended", "recommendation", "recommended_by",
          "group", "priority", "blocks", "depends_on", "follows_from", "links", "source")
# The fields a signed statement's content_hash covers: the question as the user saw it.
CONTENT_FIELDS = ("title", "question", "context", "options", "recommended", "recommendation", "recommended_by",
                  "group", "priority", "blocks", "depends_on", "links")
# The fields that name other decisions. An ask names them by key; the log keeps {"id": <uid>} for a
# decision that exists when the ask is written and {"key": <key>} for one not asked yet, so an opened
# decision's body never names a closed decision by its key.
REFERENCE_FIELDS = ("depends_on", "follows_from")
# A signer's label: one line of 1 to 80 characters, as the enrollment route keeps it.
SIGNER_LABEL_MAX = 80
# A new decision's fields where an ask leaves them out; title and question have no default.
DEFAULTS = {"context": "", "options": [], "recommended": None, "recommendation": "", "recommended_by": "",
            "group": "", "priority": "soon", "blocks": [], "depends_on": [], "follows_from": [], "links": [],
            "source": {}}

# The one error type of the queue; codes tell the cases apart.
DecisionError = StoreError


def refuse(code: str, message: str) -> DecisionError:
    return DecisionError(code, message)


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(int(seconds), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds(stamp: str) -> int:
    return int(datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def is_stamp(value: object) -> bool:
    """A real date and time in UTC, YYYY-MM-DDTHH:MM:SSZ: years 0001 to 9999 of the Gregorian calendar, hours
    00 to 23, minutes and seconds 00 to 59 (no leap second), checked field by field."""
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        return False
    try:
        datetime(int(value[0:4]), int(value[5:7]), int(value[8:10]), int(value[11:13]), int(value[14:16]),
                 int(value[17:19]))
    except ValueError:
        return False
    return True


# --- text ---------------------------------------------------------------------------------------


def _not_text(where: str, limit: int, required: bool) -> DecisionError:
    if required:
        return refuse("invalid_request", f"{where} is required text of 1 to {limit} characters")
    return refuse("invalid_request", f"{where} is text of at most {limit} characters")


def _checked(where: str, value: str, limit: int, required: bool) -> str:
    """Text as a normaliser leaves it: a character is a code point, one UTF-8 encodes; no control character
    but the line feed a plain text keeps, no format character, no code point that draws nothing or no ink, no overlay
    mark and no run of more than MARK_RUN_MAX combining marks."""
    if required and not value:
        raise _not_text(where, limit, required)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise refuse("invalid_request", f"{where} holds a character UTF-8 cannot encode") from None
    if CONTROL.search(value):
        raise refuse("invalid_request", f"{where} holds a control character")
    if FORMAT.search(value):
        raise refuse("invalid_request", f"{where} holds a format character, such as a zero-width space or a "
                                        "direction override, which no text here may hold")
    if INVISIBLE.search(value) or BLANK.search(value):
        raise refuse("invalid_request", f"{where} holds a character that draws nothing, such as a variation selector, "
                                        "a Hangul filler or a blank Braille pattern, which no text here may hold")
    if OVERLAY.search(value):
        raise refuse("invalid_request", f"{where} holds an overlay mark, such as U+0334 to U+0338, which the ink of the "
                                        "character before it can cover and no text here may hold")
    if MARK_RUN.search(value):
        raise refuse("invalid_request", f"{where} holds more than {MARK_RUN_MAX} combining marks in a row, which can "
                                        "draw over one another")
    if len(value) > limit:
        raise refuse("invalid_request", f"{where} is {len(value)} characters; at most {limit}")
    return value


def _no_spaces(where: str, value: str) -> None:
    """No tab and no space of category Zs other than U+0020: each draws as U+0020 does, so none is taken, wherever
    text is taken."""
    if REFUSED_SPACE.search(value):
        raise refuse("invalid_request", f"{where} holds a tab or a space other than U+0020, which no text here may "
                                        "hold")


def _trimmed(value: str) -> str:
    return _WHITESPACE_EDGES.sub("", value)


def _shown(value: str) -> str:
    """A text without the emoji presentation selectors, U+FE0E and U+FE0F: an emoji draws without them, and
    every other code point that draws nothing is refused."""
    return PRESENTATION_SELECTORS.sub("", value)


def line(where: str, value: object, limit: int, *, required: bool = False) -> str:
    """One line: the presentation selectors dropped, a tab or a space other than U+0020 refused, then every run of
    whitespace, line breaks included, becomes one U+0020, and none is left at either end."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _not_text(where, limit, required)
    value = _shown(value)
    _no_spaces(where, value)
    return _checked(where, " ".join(part for part in _WHITESPACE_RUN.split(value) if part), limit, required)


def _lines(where: str, value: str) -> str:
    """The lines of a text as the text normaliser leaves them: no U+0020 before a line feed, a run of U+0020 after a
    line's indentation one U+0020, a run of empty lines one empty line, no U+0020 or line feed at either end, and no
    line indented by more than INDENT_MAX."""
    found = []
    for part in value.split("\n"):
        part = part.rstrip(" ")
        body = part.lstrip(" ")
        found.append(part[:len(part) - len(body)] + _SPACE_RUN.sub(" ", body))
    joined = _EMPTY_LINES.sub("\n\n", "\n".join(found)).strip(" \n")
    if any(len(part) - len(part.lstrip(" ")) > INDENT_MAX for part in joined.split("\n")):
        raise refuse("invalid_request", f"{where} indents a line by more than {INDENT_MAX} spaces")
    return joined


def text(where: str, value: object, limit: int, *, required: bool = False) -> str:
    """Plain text whose line breaks are kept: the presentation selectors dropped, a carriage return, with a line feed
    after it or not, a line feed; a tab, a space other than U+0020 and a line or paragraph separator refused; then every
    U+0020 before a line feed or at either end removed, a run of U+0020 inside a line after its indentation one U+0020,
    a run of empty lines one empty line, and a line indented by more than 12 U+0020 refused."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _not_text(where, limit, required)
    value = _shown(value).replace("\r\n", "\n").replace("\r", "\n")
    _no_spaces(where, value)
    if SEPARATORS.search(value):
        raise refuse("invalid_request", f"{where} holds a line or paragraph separator; a text breaks its lines with a "
                                        "line feed")
    return _checked(where, _lines(where, value), limit, required)


def key(where: str, value: object) -> str:
    """A decision key, trimmed and lower-cased."""
    found = _trimmed(value).lower() if isinstance(value, str) else None
    if found is None or not KEY.fullmatch(found):
        raise refuse("invalid_request", f"{where} is 1 to 120 characters of a-z, 0-9 and . _ : / -")
    return found


def option_key(where: str, value: object) -> str:
    found = _trimmed(value).lower() if isinstance(value, str) else None
    if found is None or not OPTION_KEY.fullmatch(found):
        raise refuse("invalid_request", f"{where} is 1 to 16 characters of a-z, 0-9 and -")
    return found


def decision_ref(where: str, value: object) -> str:
    """A decision id as the web UI names it: 32 lowercase hexadecimal characters."""
    if not isinstance(value, str) or not UID.fullmatch(value):
        raise refuse("invalid_request", f"{where} is a decision id of 32 lowercase hexadecimal characters")
    return value


def _unknown(where: str, value: dict, allowed) -> None:
    if set(value) - set(allowed):
        raise refuse("invalid_request", f"{where} has unknown fields; it takes {', '.join(allowed)}")


def _list(where: str, value: object, limit: int, what: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        raise refuse("invalid_request", f"{where} is a list of at most {limit} {what}")
    return value


# --- the question fields ------------------------------------------------------------------------


def options(where: str, value: object) -> list[dict]:
    found, seen = [], set()
    for index, item in enumerate(_list(where, value, OPTIONS_MAX, "options")):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise refuse("invalid_request", f"{at} is an object {{key, label, detail?}}")
        _unknown(at, item, ("key", "label", "detail"))
        option = {"key": option_key(f"{at}.key", item.get("key")),
                  "label": line(f"{at}.label", item.get("label"), OPTION_LABEL_MAX, required=True),
                  "detail": text(f"{at}.detail", item.get("detail"), OPTION_DETAIL_MAX)}
        if option["key"] in seen:
            raise refuse("invalid_request", f"{at}.key repeats another option's key")
        seen.add(option["key"])
        found.append(option)
    return found


def recommended(where: str, value: object) -> str | None:
    return None if value is None else option_key(where, value)


def priority(where: str, value: object) -> str:
    if value not in PRIORITIES:
        raise refuse("invalid_request", f"{where} is one of {', '.join(PRIORITIES)}")
    return value


def blocks(where: str, value: object) -> list[str]:
    return [line(f"{where}[{index}]", item, BLOCK_MAX, required=True)
            for index, item in enumerate(_list(where, value, BLOCKS_MAX, "items"))]


def _keys(where: str, value: object, limit: int) -> list[str]:
    found = [key(f"{where}[{index}]", item) for index, item in enumerate(_list(where, value, limit, "keys"))]
    if len(set(found)) != len(found):
        raise refuse("invalid_request", f"{where} names a decision twice")
    return found


def depends_on(where: str, value: object) -> list[str]:
    return _keys(where, value, DEPENDS_MAX)


def follows_from(where: str, value: object) -> list[str]:
    """The decisions this one follows from; the record shows the reverse as led_to."""
    return _keys(where, value, FOLLOWS_MAX)


def url(where: str, value: object) -> str:
    """A link's address: the presentation selectors dropped and U+0020 trimmed at both ends, then https:// or
    claude:// and more, holding only printable ASCII (U+0021 to U+007E) other than the quotation mark (U+0022), the
    angle brackets and the backslash."""
    if not isinstance(value, str) or not _shown(value).strip(" "):
        raise refuse("invalid_request", f"{where} is required text of 1 to {URL_MAX} characters")
    value = _shown(value).strip(" ")
    if len(value) > URL_MAX:
        raise refuse("invalid_request", f"{where} is {len(value)} characters; at most {URL_MAX}")
    scheme = next((scheme for scheme in LINK_SCHEMES if value.startswith(scheme)), None)
    if scheme is None or len(value) == len(scheme) or URL_REFUSED.search(value):
        raise refuse("invalid_link", f"{where} starts with https:// or claude:// and holds only printable ASCII "
                                     "without a quotation mark, an angle bracket or a backslash (percent-encode the "
                                     "rest)")
    return value


def links(where: str, value: object, limit: int = LINKS_MAX) -> list[dict]:
    found = []
    for index, item in enumerate(_list(where, value, limit, "links")):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise refuse("invalid_request", f"{at} is an object {{label, url}}")
        _unknown(at, item, ("label", "url"))
        found.append({"label": line(f"{at}.label", item.get("label"), LINK_LABEL_MAX, required=True),
                      "url": url(f"{at}.url", item.get("url"))})
    return found


def source(where: str, value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise refuse("invalid_request", f"{where} is an object {{thread?, agent?, flow?}}")
    _unknown(where, value, SOURCE_KEYS)
    found = {name: line(f"{where}.{name}", value[name], SOURCE_MAX) for name in SOURCE_KEYS if name in value}
    return {name: item for name, item in found.items() if item}


NORMALISERS = {
    "title": lambda where, value: line(where, value, TITLE_MAX, required=True),
    "question": lambda where, value: text(where, value, QUESTION_MAX, required=True),
    "context": lambda where, value: text(where, value, CONTEXT_MAX),
    "options": options,
    "recommended": recommended,
    "recommendation": lambda where, value: text(where, value, RECOMMENDATION_MAX),
    "recommended_by": lambda where, value: line(where, value, RECOMMENDED_BY_MAX),
    "group": lambda where, value: line(where, value, GROUP_MAX),
    "priority": priority,
    "blocks": blocks,
    "depends_on": depends_on,
    "follows_from": follows_from,
    "links": links,
    "source": source,
}


def question_fields(where: str, value: dict) -> dict:
    """The question fields an ask names, each normalised; the ones it leaves out are not set."""
    return {name: NORMALISERS[name](f"{where}.{name}", value[name]) for name in FIELDS if name in value}


def references(where: str, value: object, limit: int) -> list[dict]:
    """The stored form of depends_on or follows_from: each item {"id": <uid>} or {"key": <key>}, and no
    item twice."""
    found = []
    for index, item in enumerate(_list(where, value, limit, "references")):
        at = f"{where}[{index}]"
        if not isinstance(item, dict) or len(item) != 1 or not ({"id", "key"} & set(item)):
            raise refuse("invalid_request", f"{at} is {{id}} or {{key}}")
        found.append({"id": decision_ref(f"{at}.id", item["id"])} if "id" in item else {"key": key(f"{at}.key", item["key"])})
    if len({canonical(item) for item in found}) != len(found):
        raise refuse("invalid_request", f"{where} names a decision twice")
    return found


# The normalisers of the question fields as the log keeps them: the references by id or key.
STORED_NORMALISERS = {**NORMALISERS,
                      "depends_on": lambda where, value: references(where, value, DEPENDS_MAX),
                      "follows_from": lambda where, value: references(where, value, FOLLOWS_MAX)}


def names_itself(reference: object, decision_key: str, uid: str | None) -> bool:
    """Whether a reference, a key as an ask names it or {id}/{key} as the log keeps it, is the decision."""
    if isinstance(reference, str):
        return reference == decision_key
    return isinstance(reference, dict) and (reference.get("key") == decision_key
                                            or (uid is not None and reference.get("id") == uid))


def check_decision(where: str, decision_key: str, fields: dict, uid: str | None = None) -> None:
    """The rules between fields of a whole decision: the recommended key names one of its options,
    and it depends on and follows from no decision twice nor from itself."""
    if fields["recommended"] is not None and fields["recommended"] not in {item["key"] for item in fields["options"]}:
        raise refuse("unknown_option", f"{where}.recommended names no option of this decision")
    for name in REFERENCE_FIELDS:
        if any(names_itself(reference, decision_key, uid) for reference in fields[name]):
            raise refuse("invalid_request", f"{where}.{name} names the decision itself")


def signer_label(where: str, value: object) -> str:
    """A signer's label, one line of 1 to 80 characters: what the enrollment keeps and what a reader of the
    log holds a signer event's label to. As the one-line normaliser leaves it, it holds no control, format
    or line separator character, and no whitespace but single spaces between words."""
    return line(where, value, SIGNER_LABEL_MAX, required=True)


def content(fields: dict) -> dict:
    """The question as the user sees it: what a signed statement's content_hash covers."""
    return {name: fields[name] for name in CONTENT_FIELDS}


# --- extensions -----------------------------------------------------------------------------------


def _strings(value: object):
    """Every string of a JSON value at any depth, the members' names of its objects included."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _drawn_whole(text: str) -> bool:
    """A string of ext holds no code point that draws nothing or no ink, no control, format, line or paragraph
    separator, no tab and no space but U+0020, which stands neither at either end nor twice in a row, no overlay mark
    and no run of more than MARK_RUN_MAX combining marks: refused, never normalised, since ext is an addendum's data,
    which this core passes on untouched."""
    return not (INVISIBLE.search(text) or BLANK.search(text) or CONTROL.search(text) or "\n" in text
                or REFUSED_SPACE.search(text) or FORMAT.search(text) or SEPARATORS.search(text)
                or text.startswith(" ") or text.endswith(" ") or "  " in text
                or OVERLAY.search(text) or MARK_RUN.search(text))


def ext(where: str, value: object, depth: int = EXT_DEPTH_MAX) -> dict:
    """An ``ext`` object: keys ``<addendum id>/<name>``, any JSON values the canonical form carries,
    at most 16 keys and 4,096 canonical bytes, its arrays and objects at most ``depth`` levels deep (30 in a body,
    29 in a statement or an item, so the line holding it stays within 32), and every string in it, at any depth,
    drawn whole. It is kept and passed on untouched."""
    message = (f"{where} is an object of at most {EXT_KEYS_MAX} keys <addendum id>/<name> whose canonical JSON "
               f"is at most {EXT_MAX_BYTES} bytes")
    if not isinstance(value, dict) or len(value) > EXT_KEYS_MAX:
        raise refuse("invalid_request", message)
    if not all(isinstance(name, str) and EXT_KEY.fullmatch(name) for name in value):
        raise refuse("invalid_request", f"{where} has a key that is not <addendum id>/<name> (four digits, "
                                        "not 0000, a slash, then a-z, 0-9 and . _ -)")
    if value_nesting(value) > depth:
        raise refuse("invalid_request", f"{where} nests arrays and objects more than {depth} levels deep")
    try:
        size = len(canonical(value))
    except (ValueError, RecursionError):
        raise refuse("invalid_request", f"{where} holds a value canonical JSON cannot carry (a fraction, a large "
                                        "integer or a lone surrogate)") from None
    if size > EXT_MAX_BYTES:
        raise refuse("invalid_request", message)
    if not all(_drawn_whole(item) for item in _strings(value)):
        raise refuse("invalid_request", f"{where} holds a string with a character that draws nothing or no ink, a "
                                        "control, format or separator character, a tab, a space other than U+0020, "
                                        "a U+0020 at an end or beside another, an overlay mark or more than "
                                        f"{MARK_RUN_MAX} combining marks in a row, which no ext string may hold")
    return value


def addenda_of(value: dict) -> list[str]:
    """The addenda an ext object's keys name."""
    return sorted({name.split("/", 1)[0] for name in value})


# --- answers and times ----------------------------------------------------------------------------


def answer_parts(where: str, op: dict, *, chat: bool) -> dict:
    """An answer's option, text and, from the chat, the user's words and who recorded them."""
    found = {"option": recommended(f"{where}.option", op.get("option")),
             "text": text(f"{where}.text", op.get("text"), ANSWER_TEXT_MAX)}
    if found["option"] is None and not found["text"]:
        raise refuse("invalid_request", f"{where} needs an option of the decision or a non-empty text, or both")
    if chat:
        found["quote"] = text(f"{where}.quote", op.get("quote"), QUOTE_MAX, required=True)
        found["recorded_by"] = line(f"{where}.recorded_by", op.get("recorded_by"), RECORDED_BY_MAX, required=True)
    return found


def confidence(where: str, value: object) -> int | None:
    """How sure the user is that the chosen option is right, in percent: 50 to 100."""
    if value is None:
        return None
    low, high = CONFIDENCE_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise refuse("invalid_request", f"{where} is a whole number from {low} to {high}")
    return value


def review_date(where: str, value: object) -> str | None:
    """A UTC date, YYYY-MM-DD, on which to look at the consequences."""
    if value is None:
        return None
    message = f"{where} is a UTC date such as 2027-06-30"
    if not isinstance(value, str) or not DATE.fullmatch(value):
        raise refuse("invalid_request", message)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise refuse("invalid_request", message) from None
    return value


def review_in_range(review_at: str, stamp: str) -> bool:
    """A review date after the day of ``stamp`` and at most two years after it."""
    day = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").date()
    return day < date.fromisoformat(review_at) <= day + timedelta(days=REVIEW_MAX_DAYS)


def review_seconds(review_at: str) -> int:
    """The first second of a review date, UTC."""
    return int(datetime.combine(date.fromisoformat(review_at), datetime.min.time(), timezone.utc).timestamp())


def quality(where: str, op: dict) -> dict:
    """The optional confidence, expected outcome and review date given with an answer."""
    found = {"confidence": confidence(f"{where}.confidence", op.get("confidence")),
             "expected": text(f"{where}.expected", op.get("expected"), EXPECTED_MAX),
             "review_at": review_date(f"{where}.review_at", op.get("review_at"))}
    return {name: value for name, value in found.items() if value not in (None, "")}


def outcome_parts(where: str, op: dict) -> dict:
    """An outcome's verdict, note and links."""
    if op.get("verdict") not in VERDICTS:
        raise refuse("invalid_request", f"{where}.verdict is one of {', '.join(VERDICTS)}")
    return {"verdict": op["verdict"], "note": text(f"{where}.note", op.get("note"), NOTE_MAX),
            "links": links(f"{where}.links", op.get("links"), OUTCOME_LINKS_MAX)}


def utc_time(where: str, value: object) -> int:
    """A UTC ISO time (Z or +00:00, fractions of a second dropped) as whole seconds."""
    message = f"{where} is a UTC time in ISO form, such as 2026-12-20T09:00:00Z"
    if not isinstance(value, str) or len(value) > 40:
        raise refuse("invalid_request", message)
    raw = value.strip()
    raw = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise refuse("invalid_request", message) from None
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise refuse("invalid_request", message)
    return int(parsed.timestamp())


def since_time(where: str, value: object) -> int:
    """A time to list answers from: ISO, with an offset or in UTC when it has none; a date is its
    first second."""
    message = f"{where} is an ISO time, such as 2026-12-01T00:00:00Z or 2026-12-01"
    if not isinstance(value, str) or len(value) > 40:
        raise refuse("invalid_request", message)
    raw = value.strip()
    raw = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise refuse("invalid_request", message) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def content_hash_of(where: str, value: object, what: str = "question") -> str | None:
    """The content hash of the question (or the entries hash of the decision's entries) as the page
    showed it, a digest; None when it names none."""
    if value is None:
        return None
    if not isinstance(value, str) or DIGEST.fullmatch(value) is None:
        raise refuse("invalid_request", f"{where} is the digest of the {what} as the page showed it")
    return value


def revision(where: str, value: object, *, required: bool) -> int | None:
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise refuse("invalid_request", f"{where} is the decision's revision, a whole number")
    return value


# --- operations -----------------------------------------------------------------------------------

_AGENT_SHAPES = {
    "ask": ("op", "key", "revision", *FIELDS, "ext"),
    "withdraw": ("op", "key", "reason", "revision", "ext"),
    "answer_from_chat": ("op", "key", "option", "text", "quote", "recorded_by", "revision", "ext"),
    "outcome": ("op", "key", "verdict", "note", "links", "agent", "revision", "ext"),
}
# Every operation of the web UI may name the content hash of the question and the entries hash of the
# decision's applied entries, as the page showed them.
_SHOWN = ("revision", "content_hash", "entries_hash")
_UI_SHAPES = {
    "answer": ("op", "id", "option", "text", "confidence", "expected", "review_at", "reveal", "publish", *_SHOWN),
    "defer": ("op", "id", "until", *_SHOWN),
    "comment": ("op", "id", "text", *_SHOWN),
    "reopen": ("op", "id", *_SHOWN),
    "accept_recommended": ("op", "id", *_SHOWN),
    "outcome": ("op", "id", "verdict", "note", "links", *_SHOWN),
    "reveal": ("op", "id", *_SHOWN),
    "publish": ("op", "id", *_SHOWN),
}


def parse_op(op: object, where: str, origin: str) -> dict:
    """One operation, its shape checked and its fields normalised: what does not depend on the
    queue's state. ``origin`` is ``agent`` (decision_update, the import command) or ``ui`` (the
    web UI), and each takes only its own operations; an agent naming one of the user's is refused
    with ui_only."""
    if not isinstance(op, dict) or not isinstance(op.get("op"), str):
        raise refuse("invalid_request", f"{where} is an object whose op names the operation")
    name = op["op"]
    if origin == "agent":
        if name in UI_OPS and name not in AGENT_OPS:
            raise refuse("ui_only", f"{where}: {name} is the user's own action, taken in the Decisions tab "
                                    "of the web UI")
        if name not in AGENT_OPS:
            raise refuse("invalid_request", f"{where}.op is one of {', '.join(AGENT_OPS)}")
        _unknown(where, op, _AGENT_SHAPES[name])
    else:
        if name not in UI_OPS:
            raise refuse("invalid_request", f"{where}.op is one of {', '.join(UI_OPS)}")
        _unknown(where, op, _UI_SHAPES[name])
    found: dict = {"op": name, "where": where}
    if origin == "agent":
        found["key"] = key(f"{where}.key", op.get("key"))
        found["revision"] = revision(f"{where}.revision", op.get("revision"), required=False)
        if op.get("ext") is not None:
            found["ext"] = ext(f"{where}.ext", op["ext"])
    else:
        found["id"] = decision_ref(f"{where}.id", op.get("id"))
        found["revision"] = revision(f"{where}.revision", op.get("revision"), required=True)
        found["content_hash"] = content_hash_of(f"{where}.content_hash", op.get("content_hash"))
        found["entries_hash"] = content_hash_of(f"{where}.entries_hash", op.get("entries_hash"), "entries")
    if name == "ask":
        found["fields"] = question_fields(where, op)
    elif name == "withdraw":
        found["reason"] = text(f"{where}.reason", op.get("reason"), REASON_MAX)
    elif name in ("answer_from_chat", "answer"):
        found.update(answer_parts(where, op, chat=name == "answer_from_chat"))
        if name == "answer":
            found.update(quality(where, op))
            # reveal: the answer also opens a closed decision; publish: it also shares what an open decision added
            # since its opening or its last publish. One write, one touch, after the page's dialog.
            for flag in ("reveal", "publish"):
                if not isinstance(op.get(flag, False), bool):
                    raise refuse("invalid_request", f"{where}.{flag} is true or false")
                found[flag] = op.get(flag, False)
            if found["reveal"] and found["publish"]:
                raise refuse("invalid_request", f"{where}: an answer opens a closed decision or publishes an open "
                                                "one's new entries, not both")
    elif name == "outcome":
        found.update(outcome_parts(where, op))
        if origin == "agent":
            found["agent"] = line(f"{where}.agent", op.get("agent"), AGENT_MAX, required=True)
    elif name == "defer":
        found["until"] = utc_time(f"{where}.until", op.get("until"))
    elif name == "comment":
        found["text"] = text(f"{where}.text", op.get("text"), COMMENT_MAX, required=True)
    return found
