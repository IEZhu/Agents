#!/usr/bin/env bash
#
# Finds the Python that scripts/init_repo.sh builds .venv from, or downloads a private one into
# the installation's .tools directory. Sourced by init_repo.sh (macOS bash 3.2 included).

# >>> choosing Python: the same lines stand in install.sh, which runs before anything is
# cloned and cannot source this file; tests/test_installer_python.py compares the two >>>
PYTHON_MIN_VERSION="3.11"
# The newest Python that every dependency publishes a build for. onnxruntime decides: it has no
# source package, so pip fails on a newer Python. Raise this when onnxruntime supports the next one.
PYTHON_MAX_VERSION="3.14"

# Says why Agents-Core cannot run here whatever Python there is; says nothing when it can.
# onnxruntime publishes builds only for these systems, and on Linux only for glibc.
platform_problem() {
    case "$(uname -s)-$(uname -m)" in
        Linux-x86_64|Linux-aarch64)
            ! compgen -G '/lib/ld-musl-*' >/dev/null || compgen -G '/lib*/ld-linux-*' >/dev/null ||
                echo "Linux with musl is not supported: onnxruntime, a required package, needs glibc" ;;
        Darwin-arm64) ;;
        *) echo "$(uname -s) on $(uname -m) is not supported: onnxruntime, a required package, has no build for it" ;;
    esac
}

# Says why command $1 cannot create the virtual environment; says nothing when it can.
python_problem() {
    local answer sudo=""
    # Until Apple's Command Line Tools are installed, this file only opens a dialog that offers them.
    if [ "$(command -v "$1")" = /usr/bin/python3 ] && [ "$(uname -s)" = Darwin ] \
            && ! xcode-select -p >/dev/null 2>&1; then
        echo "$1 needs Apple's Command Line Tools, which are not installed"
        return 0
    fi
    # A pyenv shim without a chosen version, for one, exists but answers nothing.
    answer="$("$1" -c '
import sys
version = sys.version_info[:2]
low, high = [tuple(int(part) for part in limit.split(".")) for limit in sys.argv[1:3]]
state = "ok" if low <= version <= high else "version"
if state == "ok":
    try:
        import ensurepip, venv
    except ImportError:
        state = "venv"
print("%s %d.%d" % ((state,) + version))' "$PYTHON_MIN_VERSION" "$PYTHON_MAX_VERSION" 2>/dev/null)" || answer=""
    case "$answer" in
        "ok "*) ;;
        "version "*) echo "$1 is version ${answer#* }, not $PYTHON_MIN_VERSION to $PYTHON_MAX_VERSION" ;;
        "venv "*)
            if [ -f /etc/debian_version ]; then
                [ "$(id -u)" = 0 ] || sudo="sudo "
                echo "$1 (${answer#* }) cannot create virtual environments: the package ${1##*/}-venv is missing (${sudo}apt install ${1##*/}-venv)"
            else
                echo "$1 (${answer#* }) cannot create virtual environments (no venv or ensurepip module)"
            fi ;;
        *) echo "$1 does not run" ;;
    esac
}

# Prints the first command $2 on PATH that is not in an environment of installation $1: setup may
# have to remove that one, also while it is active. Directories are compared by what they are, since
# the installation can be named with a link or a slash at the end, and .venv can be a link out of it.
command_outside_environments() {
    local root venv found directory
    root="$(cd "$1" 2>/dev/null && pwd -P)" || root="$1"
    venv="$(cd "$1/.venv" 2>/dev/null && pwd -P)" || venv="$root/.venv"
    while IFS= read -r found; do
        [ -n "$found" ] && directory="$(cd "${found%/*}" 2>/dev/null && pwd -P)" || continue
        case "$directory" in
            "$venv"/*|"$root"/.venv/*|"$root"/.venvs/*) ;;
            *) echo "$found"; return 0 ;;
        esac
    done <<< "$(type -aP "$2")"
    return 1
}

# shellcheck disable=SC2034  # both variables are the function's result
# Sets FOUND_PYTHON to a Python that can create the virtual environment of installation $1: one on
# PATH, else one of the other arguments. Otherwise fails and says why in PYTHON_PROBLEM.
find_python() {
    local installation="$1" candidate found problem
    shift
    FOUND_PYTHON=""
    PYTHON_PROBLEM=""
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 "$@"; do
        found="$(command_outside_environments "$installation" "$candidate")" || continue
        # Its path only where the plain name would run the installation's own environment.
        [ "$found" = "$(command -v "$candidate")" ] || candidate="$found"
        problem="$(python_problem "$candidate")"
        if [ -z "$problem" ]; then
            FOUND_PYTHON="$candidate"
            PYTHON_PROBLEM=""
            return 0
        fi
        PYTHON_PROBLEM="${PYTHON_PROBLEM:-$problem}"
    done
    PYTHON_PROBLEM="${PYTHON_PROBLEM:-Python was not found}"
    return 1
}

# Says why this computer cannot download a private Python; says nothing when it can.
private_python_problem() {
    local command missing=""
    for command in curl tar gzip; do
        command -v "$command" >/dev/null 2>&1 || missing="$missing $command"
    done
    command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 || missing="$missing sha256sum"
    [ -z "$missing" ] || echo "downloading a private Python needs:$missing"
}
# <<< choosing Python <<<

# find_python, with the private Python of an earlier setup of installation $1 after those on PATH.
find_any_python() {
    find_python "$1" "$1"/.tools/python/cpython-*.*.*-*/bin/python3
}

# Succeeds when virtual environment $1 can stay: it is complete, and its Python is in the supported
# range and has pip or can install it.
venv_usable() {
    [ -f "$1/bin/activate" ] && "$1/bin/python" -c '
import sys
try:
    import pip
except ImportError:
    import ensurepip
low, high = [tuple(int(part) for part in limit.split(".")) for limit in sys.argv[1:3]]
sys.exit(not low <= sys.version_info[:2] <= high)' "$PYTHON_MIN_VERSION" "$PYTHON_MAX_VERSION" >/dev/null 2>&1
}

# uv downloads one standalone CPython build. The four values change together: take a uv release,
# put the SHA-256 of its three archives below (each release publishes them as <archive>.sha256),
# and pick a Python that `uv python list --only-downloads` of that release names. uv carries the
# SHA-256 of every Python build it knows and refuses another file, so these sums cover both.
UV_VERSION="0.14.0"
PRIVATE_PYTHON_VERSION="3.13.18"

uv_archive() {
    case "$(uname -s)-$(uname -m)" in
        Linux-x86_64) echo "uv-x86_64-unknown-linux-gnu 5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9" ;;
        Linux-aarch64) echo "uv-aarch64-unknown-linux-gnu 8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef" ;;
        Darwin-arm64) echo "uv-aarch64-apple-darwin 9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1" ;;
    esac
}

# Downloads PRIVATE_PYTHON_VERSION into directory $1/python. Nothing from the network runs before
# its SHA-256 is checked, and nothing needs administrator rights. The body is a subshell, so that
# its EXIT trap removes the download however this ends; a killed one leaves it to the uninstaller
# (PRIVATE_PYTHON_FILE in src/uninstall.py names these files), since another setup may be using it.
download_private_python_into() (
    tools="$1"
    read -r name expected <<< "$(uv_archive)"
    url="https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$name.tar.gz"
    mkdir -p "$tools" && download="$(mktemp -d "$tools/.download.XXXXXX")" || exit 1
    trap 'rm -rf "$download"' EXIT
    trap 'exit 1' HUP INT TERM
    if ! curl --proto '=https' --tlsv1.2 -fsSL --retry 3 -o "$download/uv.tar.gz" "$url"; then
        echo "could not download $url" >&2
        exit 1
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        actual="$(sha256sum < "$download/uv.tar.gz")"
    else
        actual="$(shasum -a 256 < "$download/uv.tar.gz")"
    fi
    if [ "${actual%% *}" != "$expected" ]; then
        echo "$url has SHA-256 ${actual%% *}, expected $expected; it was deleted and nothing from it ran" >&2
        exit 1
    fi
    # The caller's own uv settings must not redirect this: another list of builds would bring
    # its own checksums. A mirror (UV_PYTHON_INSTALL_MIRROR) stays, its files are checked too.
    if ! tar -xzf "$download/uv.tar.gz" -C "$download" \
            || ! env -u UV_PYTHON_DOWNLOADS_JSON_URL -u UV_PYTHON_PREFERENCE -u UV_NO_MANAGED_PYTHON \
                UV_PYTHON_DOWNLOADS=manual UV_PYTHON_INSTALL_DIR="$tools/python" \
                "$download/$name/uv" --no-config --no-cache python install --no-bin "$PRIVATE_PYTHON_VERSION"; then
        echo "uv $UV_VERSION could not install Python $PRIVATE_PYTHON_VERSION; its message is above" >&2
        exit 1
    fi
)

# Gives installation $1 a private Python and sets FOUND_PYTHON to it.
install_private_python() {
    download_private_python_into "$1/.tools" || return 1
    find_any_python "$1" && return 0
    echo "the downloaded Python does not work here: $PYTHON_PROBLEM" >&2
    return 1
}
