#!/usr/bin/env bash
#
# Remove Agents-Core from this user account (macOS and Linux).
#
#   ~/.agents-core/scripts/uninstall.sh [--dry-run] [--yes] [--keep-data] [--include-credentials]
#
# Stops and removes the service and every scheduled job, removes the Agents-Core entries from
# client configurations and the managed routing section from instruction files (backups first),
# and removes state, data, caches, logs, the autodev clone and the ~/.agents-core installation.
# Credentials (the autodev keychain item and deploy key) need a separate confirmation, or
# --yes --include-credentials. --dry-run lists everything and changes nothing; --keep-data keeps
# the user library and histories. The logic is src/uninstall.py; README "Uninstall".
set -euo pipefail
unset CDPATH  # an exported one makes cd print the directory, and its name is then read twice

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REAL_ROOT="$(cd "$REPO_ROOT" && pwd -P)"
VENV="$(cd "$REPO_ROOT/.venv" 2>/dev/null && pwd -P)" || VENV="$REAL_ROOT/.venv"  # it can be a link out of here

# The names with a version too: setup takes one of them where python3 is too old.
PYTHON=""
for candidate in python3 python3.14 python3.13 python3.12 python3.11 python; do
    while IFS= read -r found; do
        [ -n "$found" ] || continue
        case "$(cd "${found%/*}" 2>/dev/null && pwd -P)" in
            # The installation's own environment, when it is active: it goes away while this runs.
            "$VENV"/*|"$REAL_ROOT"/.venv/*|"$REAL_ROOT"/.venvs/*|"$REAL_ROOT"/.tools/*) continue ;;
        esac
        # Until Apple's Command Line Tools are installed, this file only opens a dialog that offers them.
        if [ "$found" = /usr/bin/python3 ] && [ "$(uname -s)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then
            continue
        fi
        if "$found" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            PYTHON="$found"
            break 2
        fi
    done <<< "$(type -aP "$candidate")"
done
if [ -z "$PYTHON" ]; then
    # The private Python that setup downloaded goes away with the installation: run a copy of it.
    for candidate in "$REPO_ROOT"/.tools/python/cpython-*.*.*-*; do
        [ -x "$candidate/bin/python3" ] || continue
        copy="$(mktemp -d "${TMPDIR:-/tmp}/agents-core-uninstall.XXXXXX")"
        trap 'rm -rf "$copy"' EXIT
        trap 'exit 1' HUP INT TERM
        cp -R "$candidate/." "$copy"
        PYTHON="$copy/bin/python3"
        break
    done
fi
if [ -z "$PYTHON" ]; then
    echo "uninstall.sh: Python 3.11 or newer is required." >&2
    exit 1
fi

# Not the installation's virtual environment, which this removes, and not its directory as the
# working directory: -P keeps the working directory off sys.path, PYTHONPATH names the code.
cd "$HOME"
PYTHONPATH="$REPO_ROOT" "$PYTHON" -P -m src.uninstall "$@"
