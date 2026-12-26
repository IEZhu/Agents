"""Check the Vulnerability scan's exception file, .trivyignore.yaml, against its policy.

Trivy honours every entry of the ignore file it is given, and the scan reads that
file from the commit it scans, so .github/workflows/vulnerability-scan.yml runs this
check on every event, right before Trivy reads the file: each entry names one
advisory, the reason it is accepted (statement) and an unquoted yyyy-mm-dd expiry
(expired_at) after 0001-01-01 and at most 90 days ahead, with no other key and no
key repeated.
tests/test_vulnerability_gate.py loads this module, so the pull-request tests and
the scan read the policy the same way.

A scan that passed does not cover a publication made after an exception expired,
so .github/workflows/release-version.yml runs this check with --unexpired before
every publication attempt: it also refuses an entry whose expiry is on or before
the current UTC date, from which Trivy no longer ignores the advisory.

Usage: check_scan_exceptions.py [--unexpired] .trivyignore.yaml
"""
import argparse
import datetime
from pathlib import Path
import sys

import yaml

# The fields Trivy 0.76.1 reads for an ignored finding. Its YAML decoder skips any
# other key without an error, so a misspelt expired_at would never expire.
FIELDS = frozenset({"id", "paths", "purls", "expired_at", "statement"})
# How far ahead an exception may expire, so each is renewed by a reviewed change at
# least this often. Counted from today, the bound only loosens as days pass.
HORIZON = datetime.timedelta(days=90)


class PolicyError(ValueError):
    """An exception file the scan must not honour, with the rule it breaks."""


class _Loader(yaml.SafeLoader):
    """PyYAML's safe loader, refusing a key repeated within one mapping.

    PyYAML keeps the last of repeated keys without a word, so a second expired_at
    could hide the first one from this check while another reader takes the first.
    """

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
            repeated = ", ".join(sorted({str(key) for key in keys if keys.count(key) > 1}))
            raise PolicyError(f"line {node.start_mark.line + 1}: a mapping repeats {repeated}")
        return mapping


def utc_today():
    """Today in UTC, the clock Trivy's expiry follows."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def _text(value):
    """Whether a value is a string with more than whitespace in it."""
    return isinstance(value, str) and bool(value.strip())


def _problem(entry, today):
    """The rule an entry breaks, or None."""
    if not isinstance(entry, dict):
        return "an entry must be a mapping"
    unknown = sorted(str(key) for key in entry if key not in FIELDS)
    if unknown:
        return f"keys Trivy does not read: {', '.join(unknown)}"
    if not _text(entry.get("id")):
        return "no advisory id"
    if not _text(entry.get("statement")):
        return "no reason: statement is missing or blank"
    if "expired_at" not in entry:
        return "no expiry: expired_at is missing"
    expiry = entry["expired_at"]
    # PyYAML reads an unquoted yyyy-mm-dd as a date; Trivy rejects a quoted one. A
    # datetime does not end at 00:00 UTC, and Trivy reads 0001-01-01 as its zero
    # time, which it keeps ignoring for good, so only a plain date inside the
    # horizon expires as the documents say.
    if type(expiry) is not datetime.date:
        return "expired_at must be an unquoted yyyy-mm-dd date"
    if expiry == datetime.date.min:
        return "expired_at 0001-01-01 is Trivy's zero time, which never expires"
    if expiry > today + HORIZON:
        return (f"expired_at {expiry} is more than {HORIZON.days} days ahead;"
                f" the latest allowed today is {today + HORIZON}")
    return None


def entries(text, today=None):
    """The exception entries of the file's text, or PolicyError naming the first rule broken."""
    today = utc_today() if today is None else today
    try:
        config = yaml.load(text, Loader=_Loader)  # a SafeLoader: plain data only
    except yaml.YAMLError as error:
        raise PolicyError(f"not readable as YAML: {error}") from None
    if not isinstance(config, dict) or set(config) != {"vulnerabilities"}:
        raise PolicyError("the file must hold the key vulnerabilities and nothing else")
    listed = config["vulnerabilities"]
    if not isinstance(listed, list):
        raise PolicyError("vulnerabilities must be a list; with no exception left, keep `vulnerabilities: []`")
    for number, entry in enumerate(listed, 1):
        problem = _problem(entry, today)
        if problem is not None:
            name = entry.get("id") if isinstance(entry, dict) else None
            label = f"entry {number} ({name.strip()})" if _text(name) else f"entry {number}"
            raise PolicyError(f"{label}: {problem}")
    return listed


def expired(listed, today=None):
    """The checked entries Trivy no longer ignores on ``today``.

    Trivy drops an entry from 00:00 UTC on its expired_at date, so an entry that
    expires today has expired already.
    """
    today = utc_today() if today is None else today
    return [entry for entry in listed if entry["expired_at"] <= today]


def main(argv=None):
    """Check the file named on the command line; exit 1 with the broken rule."""
    parser = argparse.ArgumentParser(
        description="Check the Vulnerability scan's exception file against its policy.")
    parser.add_argument("path", type=Path, help="the exception file, .trivyignore.yaml")
    parser.add_argument("--unexpired", action="store_true",
                        help="also refuse an entry whose expiry is on or before today (UTC), as publication does")
    args = parser.parse_args(argv)
    today = utc_today()
    try:
        listed = entries(args.path.read_text(encoding="utf-8"), today)
    except (OSError, ValueError) as error:  # PolicyError and UnicodeDecodeError are ValueErrors
        raise SystemExit(f"{args.path}: {error}") from None
    summary = f"{len(listed)} exception(s), each with a reason and an expiry by {today + HORIZON}"
    if args.unexpired:
        stale = expired(listed, today)
        if stale:
            names = "; ".join(f"{entry['id'].strip()}, which expired on {entry['expired_at']}" for entry in stale)
            noun = "entry" if len(stale) == 1 else "entries"
            raise SystemExit(f"{args.path}: publication refused on {today} (UTC): Trivy no longer ignores {names}."
                             f" Rescan, then renew or delete the {noun} through dev and promote again.")
        summary += f", none expired on {today} (UTC)"
    print(f"{args.path}: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
