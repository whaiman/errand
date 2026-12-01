#!/usr/bin/env bash

# Install Errand as a client or a build server.
#
# Examples:
#   ./install.sh client
#   ./install.sh client --endpoint http://192.168.1.20:4444 --token TOKEN
#   ./install.sh server --start
#
# The script installs the package from the local checkout when run from this
# repository. When downloaded separately, it installs the public Git repository.

set -Eeuo pipefail

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly DEFAULT_SOURCE="git+https://github.com/whaiman/errand.git"
readonly INSTALL_ROOT="${XDG_DATA_HOME:-${HOME}/.local/share}/errand"
readonly BIN_DIR="${HOME}/.local/bin"
export PATH="${BIN_DIR}:${PATH}"

SOURCE="${ERRAND_SOURCE:-}"
MODE=""
START_SERVER=0
ENDPOINT=""
TOKEN=""

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

info() {
    printf '\n==> %s\n' "$*"
}

usage() {
    cat <<'EOF'
Usage: install.sh <client|server> [options]

Modes:
  client                    Install errand and create errand.yaml
  server                    Install errandd and create errandd.yaml

Options:
  --endpoint URL            Client server URL (otherwise ask interactively)
  --token TOKEN             Shared authentication token (otherwise ask)
  --start                   Start the server after installation
  --source SOURCE           Local path or package URL to install
  -h, --help                Show this help

Environment:
  ERRAND_SOURCE             Same as --source
EOF
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

parse_args() {
    if [[ $# -eq 0 ]]; then
        if [[ -t 0 ]]; then
            read -r -p 'Install client or server [client]: ' MODE
            MODE="${MODE:-client}"
        else
            usage
            exit 2
        fi
    else
        MODE="$1"
        shift
    fi
    case "$MODE" in
        client|server) ;;
        -h|--help) usage; exit 0 ;;
        *) die "mode must be 'client' or 'server'" ;;
    esac

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --endpoint)
                [[ $# -ge 2 ]] || die "--endpoint requires a value"
                ENDPOINT="$2"
                shift 2
                ;;
            --token)
                [[ $# -ge 2 ]] || die "--token requires a value"
                TOKEN="$2"
                shift 2
                ;;
            --source)
                [[ $# -ge 2 ]] || die "--source requires a value"
                SOURCE="$2"
                shift 2
                ;;
            --start)
                START_SERVER=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                die "unknown option: $1"
                ;;
        esac
    done
}

choose_source() {
    if [[ -n "$SOURCE" ]]; then
        printf '%s' "$SOURCE"
    elif [[ -f "$SCRIPT_DIR/pyproject.toml" ]]; then
        printf '%s' "$SCRIPT_DIR"
    else
        printf '%s' "$DEFAULT_SOURCE"
    fi
}

install_with_uv() {
    uv tool install --force --with psutil "$1"
}

install_with_pipx() {
    pipx install --force "$1"
}

install_with_venv() {
    command_exists python3 || die "python3 is required when neither uv nor pipx is installed"
    local venv="${INSTALL_ROOT}/venv"
    mkdir -p "$INSTALL_ROOT" "$BIN_DIR"
    if [[ ! -x "$venv/bin/python" ]]; then
        python3 -m venv "$venv" || die "could not create a Python virtual environment"
    fi
    "$venv/bin/python" -m pip install --upgrade pip
    "$venv/bin/python" -m pip install --upgrade psutil "$1"
    ln -sfn "$venv/bin/errand" "$BIN_DIR/errand"
    ln -sfn "$venv/bin/errandd" "$BIN_DIR/errandd"
}

install_package() {
    local source="$1"
    info "Installing Errand from ${source}"
    if command_exists uv; then
        install_with_uv "$source"
    elif command_exists pipx; then
        install_with_pipx "$source"
    else
        info "Neither uv nor pipx found; using an isolated virtual environment"
        install_with_venv "$source"
    fi
}

install_compilers() {
    [[ "$MODE" == server ]] || return 0
    if command_exists gcc || command_exists g++ || command_exists clang; then
        return 0
    fi
    case "$(uname -s)" in
        Linux*)
            if command_exists apt-get; then
                if [[ "$(id -u)" -eq 0 ]]; then
                    apt-get update
                    apt-get install -y build-essential
                else
                    sudo apt-get update
                    sudo apt-get install -y build-essential
                fi
            elif command_exists dnf; then
                if [[ "$(id -u)" -eq 0 ]]; then
                    dnf install -y gcc gcc-c++
                else
                    sudo dnf install -y gcc gcc-c++
                fi
            elif command_exists pacman; then
                if [[ "$(id -u)" -eq 0 ]]; then
                    pacman -Sy --needed --noconfirm gcc
                else
                    sudo pacman -Sy --needed --noconfirm gcc
                fi
            else
                printf 'Warning: install gcc/g++ manually; no supported package manager found.\n' >&2
            fi
            ;;
        Darwin*)
            if ! command_exists clang; then
                xcode-select --install || true
                printf 'Install the Xcode Command Line Tools, then run this script again.\n' >&2
            fi
            ;;
        *)
            printf 'Warning: install a C/C++ compiler manually on this operating system.\n' >&2
            ;;
    esac
}

verify_python_dependencies() {
    command_exists errandd || die "errandd was installed but is not available on PATH"
    if ! errandd --version >/dev/null 2>&1; then
        die "psutil or another Python dependency could not be imported by errandd"
    fi
}

configure_client() {
    [[ -n "$ENDPOINT" ]] || read -r -p 'Server endpoint [http://127.0.0.1:4444]: ' ENDPOINT
    ENDPOINT="${ENDPOINT:-http://127.0.0.1:4444}"
    [[ -n "$TOKEN" ]] || read -r -s -p 'Shared auth token: ' TOKEN
    printf '\n'
    [[ -n "$TOKEN" ]] || die 'client token cannot be empty'

    umask 077
    cat > errand.yaml <<EOF
client:
  endpoint: ${ENDPOINT}
  auth_token: ${TOKEN}
EOF
    chmod 600 errand.yaml
    info 'Client configuration saved to errand.yaml'
}

configure_server() {
    command_exists errandd || die "errandd is not on PATH; add ${BIN_DIR} to PATH or install it with uv/pipx"
    errandd token >/dev/null
    chmod 600 errandd.yaml
    info 'Server configuration saved to errandd.yaml'
    printf 'Copy the token shown by `errandd token` to each client\n'
    errandd token
    if (( START_SERVER )); then
        info 'Starting errandd'
        exec errandd start
    fi
}

main() {
    parse_args "$@"
    local source
    source="$(choose_source)"
    install_package "$source"
    verify_python_dependencies
    install_compilers
    if [[ "$MODE" == client ]]; then
        configure_client
    else
        configure_server
    fi
    info 'Installation complete'
    printf 'If the command is not found, add %s to PATH and open a new shell.\n' "$BIN_DIR"
}

main "$@"
