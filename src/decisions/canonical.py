"""The canonical bytes of a JSON value and the digests written over them.

Every hash and commitment of a decision log is computed over canonical JSON
(docs/decisions-spec/0000-core.md): UTF-8, object keys sorted by code point, no whitespace,
JSON's own escapes only, and integers as the only numbers. A value the form cannot carry (a
fraction, an integer beyond what a double holds exactly, a lone surrogate) raises ValueError,
so no two readers can disagree about the bytes. A digest is written with its algorithm:
``sha256:<64 hex>``.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets

# The algorithms a reader of this version checks; writers of this version use sha256.
HASHES = {"sha256": hashlib.sha256, "sha3-256": hashlib.sha3_256}
WRITER_HASH = "sha256"
DIGEST = re.compile(r"([a-z0-9][a-z0-9-]{0,31}):([0-9a-f]{64})")
# The prev of a log's first header.
GENESIS = "sha256:" + "0" * 64
SALT = re.compile(r"[0-9a-f]{64}")
# Integers a double holds exactly, so a reader in any language gets the same number.
INTEGER_LIMIT = 2 ** 53 - 1
# Nesting a canonical value may have; deeper values are refused rather than walked.
DEPTH_LIMIT = 32


class UnknownAlgorithm(ValueError):
    """A digest names an algorithm this reader cannot compute."""


def _check(value: object, depth: int = 0) -> None:
    if depth > DEPTH_LIMIT:
        raise ValueError("the value is nested too deeply")
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if abs(value) > INTEGER_LIMIT:
            raise ValueError("an integer is beyond 2**53 - 1")
        return
    if isinstance(value, float):
        raise ValueError("a number has a fraction or an exponent")
    if isinstance(value, str):
        return
    if isinstance(value, list):
        for item in value:
            _check(item, depth + 1)
        return
    if isinstance(value, dict):
        for name, item in value.items():
            if not isinstance(name, str):
                raise ValueError("an object key is not text")
            _check(item, depth + 1)
        return
    raise ValueError(f"{type(value).__name__} is not a JSON value")


def canonical(value: object) -> bytes:
    """The canonical bytes of ``value``; ValueError when it holds what the form cannot carry."""
    _check(value)
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a text holds a lone surrogate") from None


def digest(data: bytes, algorithm: str = WRITER_HASH) -> str:
    return f"{algorithm}:{HASHES[algorithm](data).hexdigest()}"


def algorithm_of(value: object) -> str:
    """The algorithm a digest names; ValueError for a malformed one, UnknownAlgorithm for one this
    reader cannot compute."""
    match = DIGEST.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("a digest is <algorithm>:<64 lowercase hexadecimal characters>")
    if match.group(1) not in HASHES:
        raise UnknownAlgorithm(match.group(1))
    return match.group(1)


def matches(value: object, data: bytes) -> bool:
    """Whether the digest ``value`` is the digest of ``data`` under the algorithm it names."""
    return digest(data, algorithm_of(value)) == value


def value_digest(value: object, algorithm: str = WRITER_HASH) -> str:
    return digest(canonical(value), algorithm)


def commitment(salt: str, body: object, algorithm: str = WRITER_HASH) -> str:
    """The digest of the salt's 32 bytes followed by the body's canonical bytes."""
    return digest(bytes.fromhex(salt) + canonical(body), algorithm)


def commits(value: object, salt: str, body: object) -> bool:
    return matches(value, bytes.fromhex(salt) + canonical(body))


def new_salt() -> str:
    return secrets.token_hex(32)


def is_digest(value: object) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None
