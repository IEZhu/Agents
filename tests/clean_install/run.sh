#!/usr/bin/env bash
#
# Installs the committed state of this checkout in a fresh container the way the README command
# does (install.sh on bash's standard input) and checks what came out.
#
#   tests/clean_install/run.sh IMAGE system|private [--packages "python3 ..."] [-- installer arguments]
#
# The second argument is the Python the environment must end up with. The container gets git, curl,
# certificates and the packages named, and an ordinary user without sudo runs the installer.
set -euo pipefail

image="$1" expected="$2" packages=""
shift 2
if [ "${1:-}" = --packages ]; then packages="$2"; shift 2; fi
if [ "${1:-}" = -- ]; then shift; fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="$(mktemp -d "${TMPDIR:-/tmp}/agents-clean-install.XXXXXX")"
container=""
trap 'rm -rf "$work"; [ -z "$container" ] || docker rm -f "$container" >/dev/null' EXIT
# A repository whose main is the commit under test, whatever branch or detached head this is.
git init -q --bare "$work/source.git"
git -C "$work/source.git" fetch -q --depth 1 "file://$root" HEAD:refs/heads/main
git -C "$root" show HEAD:install.sh > "$work/install.sh"
cp "$root/tests/clean_install/check.py" "$root/tests/clean_install/steps.sh" "$work/"
chmod -R a+rX "$work"

# Copied, not mounted: a Docker machine on macOS sees only some of the host's directories.
container="$(docker run -d "$image" sleep infinity)"
docker cp -q "$work/." "$container:/work"
docker exec -i "$container" bash -s -- "$packages" <<'PREPARE'
set -euo pipefail
read -r -a packages <<< "git curl ca-certificates $1"
if command -v apt-get >/dev/null; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${packages[@]}" >/dev/null 2>&1
else
    dnf install -y -q "${packages[@]}" >/dev/null 2>&1
fi
useradd --create-home tester
cp -R /work/source.git /home/tester/source.git
chown -R tester /home/tester/source.git
PREPARE
docker exec -u tester -e HOME=/home/tester -e USER=tester -e EXPECTED="$expected" "$container" \
    bash /work/steps.sh "$@"
