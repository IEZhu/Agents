#!/usr/bin/env bash
#
# Agents-Core one-command installer (macOS and Linux)
#
#   curl -fsSL https://raw.githubusercontent.com/IEZhu/Agents/main/install.sh | bash
#
# Clones (or fast-forward updates) the repository into ~/.agents-core and runs
# scripts/init_repo.sh after a single confirmation. Extra arguments are passed to
# init_repo.sh: `... | bash -s -- --skip-index`. Windows: use init_repo.bat.
#
# Needs git and, for a new installation, about 2.1 GB of free disk space. When something is
# missing it lists everything at once and stops before it changes anything. Without a usable
# Python, init_repo.sh downloads a private one into the installation (docs/install.md).
#
# --dev selects the development branch (overrides AGENTS_BRANCH) before clone/update.
# Other flags are passed to init_repo.sh. Setup accepts lifecycle hooks and, on
# macOS, shared daemon/cooperation; use --skip-daemon or --skip-cooperation to opt out.
#
# Environment:
#   AGENTS_HOME       install directory (default: ~/.agents-core)
#   AGENTS_REPO_URL   repository URL (default: https://github.com/IEZhu/Agents.git)
#   AGENTS_BRANCH     branch to install (default: main): `dev` takes every merged pull
#                     request, `main` only releases. init_repo.sh writes it into a new
#                     .env as AGENTS_AUTO_UPDATE_BRANCH, so the updaters follow it, and
#                     warns when an existing .env names another branch
#   AGENTS_ASSUME_YES=1  skip the confirmation (also the behavior without a TTY)
#   AGENTS_USER_SYNC_*   set up sync between machines without questions; init_repo.sh
#                        never asks about it under --yes (README, "Sync between machines")
#   AGENTS_GITHUB_TOKEN  for that setup on GitHub: passed to init_repo.sh only, never to git

unset CDPATH  # an exported one makes cd print the directory, and its name is then read twice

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

# A new installation takes about INSTALL_MB in its directory (the clone, a private Python and the
# virtual environment, which pip's cache accompanies) and the embedding model about MODEL_MB.
INSTALL_MB=1000
MODEL_MB=1100
MODEL_CACHE_NAME="local/microsoft--harrier-oss-v1-270m/*/"

# Prints "<free megabytes> <mount point>" of the file system that holds path $1, which need not
# exist yet; prints nothing when df does not say.
disk_space() {
    local path="$1"
    while [ ! -d "$path" ]; do  # each round shortens the path, down to / or .
        case "$path" in
            */*) path="${path%/*}"; path="${path:-/}" ;;
            *) path=. ;;
        esac
    done
    # The percentage ends the numbers; the name before them and the mount point may contain spaces.
    df -Pk "$path" 2>/dev/null | awk 'NR > 1 { for (i = 2; i < NF; i++) if ($i ~ /^[0-9]+%$/) {
        free = int($(i - 1) / 1024); mount = $0
        for (; i > 0; i--) sub(/^ *[^ ]+ +/, "", mount)
        print free, mount; exit } }' 2>/dev/null || true
}

# Says which disks lack room for a new installation in $1, one per line; $2 is true when setup
# also downloads the model. Disks are compared by mount point: often one holds both.
disk_problems() {
    local home_dir="$1" cache="${FASTEMBED_CACHE_DIR:-$HOME/.cache/fastembed}"
    local install_mb="$INSTALL_MB" model_mb=0 free mount model_free model_mount
    # AGENTS_MODEL_PATH names a model directory of the user's own: nothing is downloaded then.
    if [ "$2" = true ] && [ -z "${AGENTS_MODEL_PATH:-}" ] && ! compgen -G "$cache/$MODEL_CACHE_NAME" >/dev/null; then
        model_mb="$MODEL_MB"
    fi
    read -r free mount <<< "$(disk_space "$home_dir")"
    read -r model_free model_mount <<< "$(disk_space "$cache")"
    if [ "$mount" = "$model_mount" ]; then
        install_mb=$((install_mb + model_mb))
        model_mb=0
    fi
    if [ -n "$free" ] && [ "$free" -lt "$install_mb" ]; then
        echo "disk space: $home_dir needs about $install_mb MB, and $mount has $free MB free"
    fi
    if [ -n "$model_free" ] && [ "$model_free" -lt "$model_mb" ]; then
        echo "disk space: the embedding model in $cache needs about $model_mb MB, and $model_mount has $model_free MB free"
    fi
}

# Says which package command installs $1 here.
install_command() {
    local sudo="sudo "
    [ "$(id -u)" != 0 ] || sudo=""
    if [ "$(uname -s)" = Darwin ]; then echo "xcode-select --install"
    elif command -v apt-get >/dev/null 2>&1; then echo "${sudo}apt-get update && ${sudo}apt-get install $1"
    elif command -v dnf >/dev/null 2>&1; then echo "${sudo}dnf install $1"
    elif command -v pacman >/dev/null 2>&1; then echo "${sudo}pacman -S $1"
    elif command -v zypper >/dev/null 2>&1; then echo "${sudo}zypper install $1"
    else echo "install $1 with this system's package manager"
    fi
}

# Everything above only defines names. All work happens in main(), called on the last
# line, so a truncated download never runs a partial script.
main() {
    set -euo pipefail
    # Inherited Git variables (hooks, wrappers) could redirect git to another repository.
    unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE \
          GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX
    # A GitHub token for sync setup reaches init_repo.sh only, as a prefix assignment on its
    # exec, never git or any other child: keep it in a variable that is not exported (a local
    # inherits the export attribute of a variable of the same name that the caller exported).
    local sync_github_token="${AGENTS_GITHUB_TOKEN:-}"
    export -n sync_github_token
    unset AGENTS_GITHUB_TOKEN

    local home_dir="${AGENTS_HOME:-$HOME/.agents-core}"
    local repo_url="${AGENTS_REPO_URL:-https://github.com/IEZhu/Agents.git}"
    # AGENTS_BRANCH picks the branch; without it a rerun keeps the checked-out branch (the
    # updaters move it, with their downgrade check: README, "Update channel") and a new
    # clone gets main.
    local branch="${AGENTS_BRANCH:-}"
    local chosen_branch="${AGENTS_BRANCH:-}"
    local with_model=true
    local arg
    for arg in "$@"; do
        case "$arg" in
            --dev) branch=dev; chosen_branch=dev ;;
            --skip-index) with_model=false ;;
        esac
    done

    # Before anything is downloaded or changed: everything this computer lacks, in one list.
    local problems=() problem python_line
    # On macOS without the Command Line Tools, /usr/bin/git only opens a dialog that offers them.
    if ! command -v git >/dev/null 2>&1 || { [ "$(command -v git)" = /usr/bin/git ] \
            && [ "$(uname -s)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; }; then
        problems+=("git is required but was not found; to install it: $(install_command git)")
    fi
    problem="$(platform_problem)"
    if [ -n "$problem" ]; then
        problems+=("$problem")
    elif find_python "$home_dir"; then
        python_line="$FOUND_PYTHON"
    elif [ -x "$home_dir/.venv/bin/python" ] || compgen -G "$home_dir/.tools/python/cpython-*/bin/python3" >/dev/null; then
        # Nothing in that directory runs before it is known as a checkout and the user agrees, so
        # init_repo.sh finds out whether this Python works, and says what to do when it does not.
        python_line="the one already in $home_dir, or a private copy there if it does not work ($PYTHON_PROBLEM)"
    else
        python_line="a private copy in $home_dir/.tools ($PYTHON_PROBLEM)"
        problem="$(private_python_problem)"
        if [ -n "$problem" ]; then
            problems+=("Python $PYTHON_MIN_VERSION to $PYTHON_MAX_VERSION is required: $PYTHON_PROBLEM; $problem")
        fi
    fi
    if [ ! -d "$home_dir/.git" ]; then
        while IFS= read -r problem; do
            [ -z "$problem" ] || problems+=("$problem")
        done <<< "$(disk_problems "$home_dir" "$with_model")"
    fi
    if [ "${#problems[@]}" -gt 0 ]; then
        {
            echo "install.sh: this computer is not ready for Agents-Core:"
            printf '  - %s\n' "${problems[@]}"
            echo "Nothing was downloaded or changed. Once this is solved, run the same command again."
        } >&2
        return 1
    fi

    # Under `curl | bash` stdin is the pipe; prompts must read from the terminal.
    local have_tty=false
    if { : </dev/tty; } 2>/dev/null; then
        have_tty=true
    fi

    local assume_yes=false
    case "${AGENTS_ASSUME_YES:-}" in 1|true|yes) assume_yes=true ;; esac
    for arg in "$@"; do
        case "$arg" in --yes|-y) assume_yes=true ;; esac
    done
    [ "$have_tty" = true ] || assume_yes=true

    local action="clone into"
    if [ -d "$home_dir/.git" ]; then
        if [ ! -f "$home_dir/scripts/init_repo.sh" ]; then
            echo "install.sh: $home_dir is a git repository but not an Agents-Core checkout." >&2
            return 1
        fi
        action="update (git pull --ff-only) in"
        if [ -z "$branch" ]; then
            branch="$(git -C "$home_dir" symbolic-ref --quiet --short HEAD 2>/dev/null || true)"
        fi
    elif [ -e "$home_dir" ] && [ -n "$(ls -A "$home_dir" 2>/dev/null)" ]; then
        echo "install.sh: $home_dir exists and is not an Agents-Core checkout." >&2
        return 1
    fi

    if [ -z "$branch" ]; then
        branch=main
        [ -d "$home_dir/.git" ] || chosen_branch=main
    fi

    echo "Agents-Core installer"
    echo "  Repository : $repo_url ($branch)"
    echo "  Directory  : $action $home_dir"
    echo "  Python     : $python_line"
    echo "  Then runs  : scripts/init_repo.sh --yes"
    echo "               (Python venv, the default embedding model,"
    echo "                MCP registration, routing instructions and lifecycle hooks for detected clients)"

    if [ "$assume_yes" = false ]; then
        local reply=""
        if ! read -r -p "Proceed with these defaults? [Y/n]: " reply </dev/tty; then
            echo "install.sh: no answer received; aborting." >&2
            return 1
        fi
        case "$reply" in
            [Nn]*)
                echo "Aborted. For step-by-step prompts run: git clone $repo_url \"$home_dir\" && \"$home_dir/scripts/init_repo.sh\""
                return 0
                ;;
        esac
    fi

    if [ -d "$home_dir/.git" ]; then
        # Only tracked changes block an update; untracked files are left alone.
        if [ -n "$(git -C "$home_dir" status --porcelain --untracked-files=no)" ]; then
            echo "install.sh: $home_dir has local changes to tracked files; commit or stash them first." >&2
            return 1
        fi
        git -C "$home_dir" fetch --quiet origin "$branch"
        git -C "$home_dir" checkout --quiet "$branch"
        git -C "$home_dir" pull --ff-only --quiet origin "$branch" || {
            echo "install.sh: cannot fast-forward $home_dir; resolve it manually." >&2
            return 1
        }
    else
        git clone --quiet --branch "$branch" "$repo_url" "$home_dir"
    fi

    local init_args=("--yes")
    for arg in "$@"; do
        case "$arg" in --yes|-y|--dev) ;; *) init_args+=("$arg") ;; esac
    done
    if [ "$have_tty" = true ] && [ ! -t 0 ]; then
        AGENTS_GITHUB_TOKEN="$sync_github_token" AGENTS_BRANCH="$chosen_branch" exec "$home_dir/scripts/init_repo.sh" "${init_args[@]}" </dev/tty
    fi
    AGENTS_GITHUB_TOKEN="$sync_github_token" AGENTS_BRANCH="$chosen_branch" exec "$home_dir/scripts/init_repo.sh" "${init_args[@]}"
}

main "$@"
