#!/usr/bin/env bash
# EmberJack Pwnagotchi Port Installer & Preflight Bootstrap
# ---------------------------------------------------------
# Sets up the vendored Pwnagotchi runtime (vendor/pwnagotchi) inside an
# isolated Python virtualenv (vendor/.pwn-venv), installs wireless/capture
# dependencies (bettercap, iw, aircrack-ng, hcxtools), initializes
# config/pwnagotchi & loot/Pwnagotchi, and runs a preflight health check.
#
# Flags:
#   -y, --yes             Non-interactive mode
#   --check               Read-only preflight check (no installs or writes)
#   --venv-only           Create/update Python venv & config without OS packages
#   --build-bettercap     Build jayofelony/bettercap (pcapng branch) + caplets via Go
#   --with-pwngrid        Build & install jayofelony/pwngrid for mesh peer discovery
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PWN_SRC_DIR="$ROOT_DIR/vendor/pwnagotchi"
PWN_VENV_DIR="$ROOT_DIR/vendor/.pwn-venv"
PWN_CFG_DIR="$ROOT_DIR/config/pwnagotchi"
PWN_LOOT_DIR="$ROOT_DIR/loot/Pwnagotchi"
MONCTL_SCRIPT="$ROOT_DIR/scripts/pwn_monctl.sh"

AUTO_YES=0
CHECK_ONLY=0
VENV_ONLY=0
BUILD_BETTERCAP=0
WITH_PWNGRID=0

for arg in "$@"; do
  case "$arg" in
    -y|--yes)          AUTO_YES=1 ;;
    --check)           CHECK_ONLY=1 ;;
    --venv-only)       VENV_ONLY=1 ;;
    --build-bettercap) BUILD_BETTERCAP=1 ;;
    --with-pwngrid)    WITH_PWNGRID=1 ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
  esac
done

SUDO="sudo"
if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  SUDO=""
fi

step() { printf "\e[1;34m[STEP]\e[0m %s\n" "$*"; }
info() { printf "\e[1;32m[INFO]\e[0m %s\n" "$*"; }
warn() { printf "\e[1;33m[WARN]\e[0m %s\n" "$*"; }
fail() { printf "\e[1;31m[FAIL]\e[0m %s\n" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

if [[ ! -d "$PWN_SRC_DIR/pwnagotchi" ]]; then
  fail "Vendored Pwnagotchi source not found at $PWN_SRC_DIR"
fi

run_preflight() {
  local ok=1
  step "Running Pwnagotchi preflight check"

  local py_bin="python3"
  if [[ -x "$PWN_VENV_DIR/bin/python" ]]; then
    py_bin="$PWN_VENV_DIR/bin/python"
    info "Virtualenv: $PWN_VENV_DIR (present)"
  else
    warn "Virtualenv: $PWN_VENV_DIR (not created yet — using $py_bin)"
  fi

  if EMBERJACK_MANAGED=1 PWNAGOTCHI_DIR="$PWN_CFG_DIR" \
     PYTHONPATH="$PWN_SRC_DIR${PYTHONPATH:+:$PYTHONPATH}" \
     "$py_bin" -c "import pwnagotchi, tomlkit, flask, scapy, websockets, Crypto; print(pwnagotchi.__version__)" >/dev/null 2>&1; then
    info "Python runtime & vendored pwnagotchi import: OK"
  else
    warn "Python runtime check: missing Python deps (run ./scripts/install_pwnagotchi_port.sh)"
    ok=0
  fi

  if have bettercap || [[ -x /usr/local/bin/bettercap ]]; then
    info "bettercap binary: $(command -v bettercap || echo /usr/local/bin/bettercap)"
  else
    warn "bettercap binary: NOT FOUND (required to start Pwnagotchi)"
    ok=0
  fi

  for bin in iw ip; do
    if have "$bin"; then
      info "$bin binary: $(command -v "$bin")"
    else
      warn "$bin binary: NOT FOUND"
      ok=0
    fi
  done

  for opt_bin in hcxpcapngtool aircrack-ng pwngrid nmcli; do
    if have "$opt_bin"; then
      info "Optional tool '$opt_bin': available"
    else
      warn "Optional tool '$opt_bin': not installed"
    fi
  done

  if [[ -x "$MONCTL_SCRIPT" ]]; then
    info "Monitor helper: $MONCTL_SCRIPT (executable)"
  else
    warn "Monitor helper: $MONCTL_SCRIPT not executable"
  fi

  if [[ "$ok" -eq 1 ]]; then
    info "Preflight PASSED — Pwnagotchi is ready to launch from EmberJack!"
    return 0
  else
    warn "Preflight INCOMPLETE — install missing items above."
    return 1
  fi
}

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  run_preflight
  exit $?
fi

chmod +x "$MONCTL_SCRIPT" 2>/dev/null || true

# 1. System Packages
if [[ "$VENV_ONLY" -eq 0 ]]; then
  step "Installing system wireless & build dependencies"
  if have apt-get; then
    APT_ARGS=(-y)
    $SUDO apt-get update
    $SUDO apt-get install "${APT_ARGS[@]}" \
      python3 python3-venv python3-pip python3-dev \
      python3-flask python3-scapy python3-yaml python3-requests python3-pil \
      iw iproute2 wireless-tools rfkill aircrack-ng rsync \
      libpcap-dev libusb-1.0-0-dev libnetfilter-queue-dev \
      fonts-dejavu-core git curl build-essential pkg-config || warn "Some base apt packages could not be installed"

    # Optional distro packages (names vary slightly across Debian/Ubuntu/Kali/RPiOS)
    for opt_pkg in bettercap hcxtools python3-pycryptodome python3-tomlkit python3-websockets; do
      $SUDO apt-get install -y "$opt_pkg" >/dev/null 2>&1 && info "Installed $opt_pkg" || true
    done
  elif have pacman; then
    PAC_ARGS=(--needed)
    [[ "$AUTO_YES" -eq 1 ]] && PAC_ARGS+=(--noconfirm)
    $SUDO pacman -Sy "${PAC_ARGS[@]}" \
      python python-pip iw iproute2 wireless_tools aircrack-ng hcxtools \
      libpcap libusb libnetfilter_queue ttf-dejavu rsync git curl base-devel \
      bettercap || warn "Some pacman packages could not be installed"
  elif have dnf; then
    DNF_ARGS=()
    [[ "$AUTO_YES" -eq 1 ]] && DNF_ARGS+=(-y)
    $SUDO dnf install "${DNF_ARGS[@]}" \
      python3 python3-pip python3-devel iw iproute wireless-tools aircrack-ng hcxtools \
      libpcap-devel libusb1-devel libnetfilter_queue-devel dejavu-sans-mono-fonts rsync git curl gcc make \
      bettercap || warn "Some dnf packages could not be installed"
  else
    warn "Unsupported package manager — skipping OS package step (use --venv-only if already satisfied)"
  fi
fi

ensure_go_toolchain() {
  if have go; then
    return 0
  fi
  if [[ -x /usr/local/go/bin/go ]]; then
    export PATH="/usr/local/go/bin:$PATH"
    return 0
  fi
  step "Installing Go toolchain for building source binaries"
  local arch="amd64"
  case "$(uname -m)" in
    aarch64|arm64) arch="arm64" ;;
    armv6l|armv7l) arch="armv6l" ;;
    x86_64)        arch="amd64" ;;
    *) fail "Unsupported architecture $(uname -m) for automatic Go install" ;;
  esac
  local ver
  ver="$(curl -fsSL 'https://go.dev/VERSION?m=text' | head -n1)"
  local tarball="${ver}.linux-${arch}.tar.gz"
  local tmpd
  tmpd="$(mktemp -d)"
  curl -fsSL "https://go.dev/dl/${tarball}" -o "$tmpd/$tarball"
  $SUDO rm -rf /usr/local/go
  $SUDO tar -C /usr/local -xzf "$tmpd/$tarball"
  $SUDO ln -sf /usr/local/go/bin/go /usr/local/bin/go
  rm -rf "$tmpd"
  export PATH="/usr/local/go/bin:$PATH"
}

# 2. Optional: Build jayofelony/bettercap (pcapng branch) if requested or still missing
if [[ "$VENV_ONLY" -eq 0 ]] && { [[ "$BUILD_BETTERCAP" -eq 1 ]] || ! have bettercap; }; then
  step "Building bettercap (pcapng branch) + caplets from source"
  ensure_go_toolchain
  TMP_BUILD="$(mktemp -d)"
  trap 'rm -rf "$TMP_BUILD"' EXIT
  git clone --depth 1 --recurse-submodules --branch pcapng https://github.com/jayofelony/bettercap.git "$TMP_BUILD/bettercap"
  (
    cd "$TMP_BUILD/bettercap"
    go mod tidy
    make
    $SUDO make install
  )
  git clone --depth 1 https://github.com/jayofelony/caplets.git "$TMP_BUILD/caplets"
  (
    cd "$TMP_BUILD/caplets"
    $SUDO make install
  )
  rm -rf "$TMP_BUILD"
  trap - EXIT
fi

# 3. Optional: Build jayofelony/pwngrid for mesh peer discovery
if [[ "$VENV_ONLY" -eq 0 && "$WITH_PWNGRID" -eq 1 ]]; then
  step "Building pwngrid from source"
  ensure_go_toolchain
  TMP_GRID="$(mktemp -d)"
  git clone --depth 1 https://github.com/jayofelony/pwngrid.git "$TMP_GRID/pwngrid"
  (
    cd "$TMP_GRID/pwngrid"
    go mod tidy
    make
    $SUDO make install
  )
  rm -rf "$TMP_GRID"
fi

# 4. Isolated Python Virtualenv (vendor/.pwn-venv)
step "Setting up isolated Python virtualenv at $PWN_VENV_DIR"
python3 -m venv --system-site-packages "$PWN_VENV_DIR"
"$PWN_VENV_DIR/bin/pip" install --upgrade pip setuptools >/dev/null 2>&1 || true
"$PWN_VENV_DIR/bin/pip" install --no-cache-dir -e "$PWN_SRC_DIR"

# 5. Initialize Config, Loot & Identity Keypair
step "Initializing EmberJack Pwnagotchi directories & default config"
mkdir -p \
  "$PWN_CFG_DIR/conf.d" \
  "$PWN_CFG_DIR/custom-plugins" \
  "$PWN_CFG_DIR/sessions" \
  "$PWN_CFG_DIR/backups" \
  "$PWN_CFG_DIR/shared-plugins/available-plugins" \
  "$PWN_CFG_DIR/shared-plugins/installed-plugins" \
  "$PWN_LOOT_DIR/handshakes" \
  "$PWN_LOOT_DIR/logs"

USER_TOML="$PWN_CFG_DIR/config.toml"
if [[ ! -f "$USER_TOML" ]]; then
  cat > "$USER_TOML" <<EOF
[main]
name = "emberpwn"
lang = "en"
iface = "wlan0mon"
mon_start_cmd = ""
mon_stop_cmd = ""
no_restart = true
whitelist = []
confd = "$PWN_CFG_DIR/conf.d/"
custom_plugins = "$PWN_CFG_DIR/custom-plugins/"

[main.plugins.auto-update]
enabled = false

[main.plugins.fix_services]
enabled = false

[main.plugins.auto_backup]
enabled = false
backup_location = "$PWN_CFG_DIR/backups"

[main.plugins.session-stats]
enabled = true
save_directory = "$PWN_CFG_DIR/sessions/"

[main.plugins.grid]
enabled = false
report = false

[main.plugins.memtemp]
enabled = false

[main.plugins.webcfg]
enabled = true

[main.log]
path = "$PWN_LOOT_DIR/logs/pwnagotchi.log"
path-debug = "$PWN_LOOT_DIR/logs/pwnagotchi-debug.log"

[personality]
advertise = false
deauth = true
associate = true
channels = []

[ui]
fps = 2.0

[ui.display]
enabled = false
type = "dummydisplay"

[ui.web]
enabled = true
address = "127.0.0.1"
port = 8086
auth = false

[bettercap]
hostname = "127.0.0.1"
port = 8083
username = "pwnagotchi"
password = "pwnagotchi"
handshakes = "$PWN_LOOT_DIR/handshakes"

[fs.memory]
enabled = false
EOF
  info "Created initial config: $USER_TOML"
else
  info "Preserved existing user config: $USER_TOML"
fi

step "Ensuring 2048-bit RSA Pwnagotchi identity keypair"
EMBERJACK_MANAGED=1 PWNAGOTCHI_DIR="$PWN_CFG_DIR" \
  "$PWN_VENV_DIR/bin/python" -c "from pwnagotchi.identity import KeyPair; kp = KeyPair(path='$PWN_CFG_DIR'); print('[OK] Fingerprint:', kp.fingerprint[:16] + '...')"

run_preflight || true
info "Launch inside EmberJack: Main Menu -> Pwnagotchi (or Payload -> wifi -> pwnagotchi)"
