#!/usr/bin/env bash
#
# What run.sh does inside the container as an ordinary user: install, check, install again,
# uninstall. EXPECTED is `system` or `private`; the arguments go to the installer.
set -euo pipefail

cd "$HOME"
export AGENTS_REPO_URL="file://$HOME/source.git"
installation="$HOME/.agents-core"

# shellcheck source=/dev/null
(. /etc/os-release; echo "=== $PRETTY_NAME, $(uname -m), $(python3 --version 2>/dev/null || echo 'no Python')")
SECONDS=0
bash -s -- "$@" < /work/install.sh
echo "=== installed in $SECONDS s"
"$installation/.venv/bin/python" /work/check.py "$installation" "$EXPECTED" "$@"
for directory in "$installation" "$installation/.venv" "$installation/.tools" "$HOME/.cache"; do
    [ ! -d "$directory" ] || echo "$(du -sm "$directory" | cut -f 1) MB in $directory"
done

touch "$HOME/before-the-second-run"
if ! bash -s -- "$@" < /work/install.sh > "$HOME/second.log" 2>&1; then
    cat "$HOME/second.log"
    exit 1
fi
if [ -d "$installation/.tools" ] && [ -n "$(find "$installation/.tools" -type f -name 'python3*' -cnewer "$HOME/before-the-second-run")" ]; then
    echo "the second run downloaded Python again"
    exit 1
fi
echo "=== a second run succeeds and downloads no Python"

if ! "$installation/scripts/uninstall.sh" --yes > "$HOME/uninstall.log" 2>&1 || [ -e "$installation" ]; then
    cat "$HOME/uninstall.log"
    echo "the uninstaller did not remove $installation"
    exit 1
fi
echo "=== uninstalled"
