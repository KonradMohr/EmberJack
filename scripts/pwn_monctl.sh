#!/usr/bin/env bash
# EmberJack Pwnagotchi Monitor-Mode & NetworkManager Isolation Helper
# -------------------------------------------------------------------
# Usage:
#   pwn_monctl.sh start <phy_iface> [mon_iface]
#   pwn_monctl.sh stop  [phy_iface] [mon_iface]
#   pwn_monctl.sh status [phy_iface] [mon_iface]
#
# Isolates ONLY <phy_iface> from NetworkManager while Pwnagotchi runs,
# supports both virtual VIF monitor creation (iw phy ... interface add)
# and direct monitor fallback (for Realtek USB adapters), and cleanly
# restores managed Wi-Fi on stop.
set -euo pipefail

SYSNET_DIR="${PWN_SYSNET_DIR:-/sys/class/net}"
STATE_FILE="${PWN_IFSTATE_FILE:-/dev/shm/emberjack_pwn_ifstate.json}"

have_cmd() { command -v "$1" >/dev/null 2>&1; }

derive_mon_name() {
  local base="$1"
  # Respect Linux IFNAMSIZ-1 (15 chars max): e.g. wlx00c0ca123456 -> wlx00c0ca123mon
  if [[ "$base" == *mon && ${#base} -le 15 ]]; then
    printf "%s" "$base"
  else
    printf "%smon" "${base:0:12}"
  fi
}

iface_exists() {
  [[ -e "$SYSNET_DIR/$1" ]]
}

iface_is_monitor() {
  local iface="$1"
  if [[ -f "$SYSNET_DIR/$iface/type" ]]; then
    local t
    t="$(cat "$SYSNET_DIR/$iface/type" 2>/dev/null || true)"
    [[ "$t" == "803" || "$t" == "802" ]] && return 0
  fi
  if have_cmd iw; then
    iw dev "$iface" info 2>/dev/null | grep -qE "type[[:space:]]+monitor" && return 0
  fi
  return 1
}

phy_for_iface() {
  local iface="$1"
  if [[ -f "$SYSNET_DIR/$iface/phy80211/name" ]]; then
    cat "$SYSNET_DIR/$iface/phy80211/name"
    return 0
  fi
  if [[ -L "$SYSNET_DIR/$iface/phy80211" ]]; then
    basename "$(readlink -f "$SYSNET_DIR/$iface/phy80211")"
    return 0
  fi
  if have_cmd iw; then
    iw dev "$iface" info 2>/dev/null | awk '/wiphy/ {print "phy" $2; exit}'
    return 0
  fi
  return 1
}

write_state() {
  local phy_if="$1" mon_if="$2" mode="$3" nm_managed="$4"
  mkdir -p "$(dirname "$STATE_FILE")"
  python3 - "$STATE_FILE" "$phy_if" "$mon_if" "$mode" "$nm_managed" <<'PY'
import json, os, sys, time
path, phy_if, mon_if, mode, nm_managed = sys.argv[1:6]
tmp = f"{path}.tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({
        "phy_iface": phy_if,
        "mon_iface": mon_if,
        "mode": mode,
        "nm_was_managed": nm_managed == "1",
        "ts": time.time(),
    }, fh, indent=2)
os.replace(tmp, path)
PY
}

read_state_field() {
  local key="$1"
  [[ -f "$STATE_FILE" ]] || return 0
  python3 - "$STATE_FILE" "$key" <<'PY' 2>/dev/null || true
import json, sys
with open(sys.argv[1], "r", encoding="utf-8") as fh:
    d = json.load(fh)
val = d.get(sys.argv[2], "")
if isinstance(val, bool):
    print("1" if val else "0")
else:
    print(val)
PY
}

nm_was_iface_managed() {
  local iface="$1"
  have_cmd nmcli || { printf "0"; return 0; }
  local state
  state="$(nmcli -g GENERAL.STATE device show "$iface" 2>/dev/null | head -n1 || true)"
  if [[ -n "$state" && "$state" != *"unmanaged"* ]]; then
    printf "1"
  else
    printf "0"
  fi
}

do_start() {
  local phy_iface="${1:-}"
  if [[ -z "$phy_iface" ]]; then
    echo "Usage: $0 start <phy_iface> [mon_iface]" >&2
    exit 2
  fi
  local req_mon="${2:-$(derive_mon_name "$phy_iface")}"

  # Already in monitor mode on requested mon_iface?
  if iface_exists "$req_mon" && iface_is_monitor "$req_mon"; then
    ip link set "$req_mon" up 2>/dev/null || true
    have_cmd iw && iw dev "$req_mon" set power_save off 2>/dev/null || true
    printf "MON_IFACE=%s\nPHY_IFACE=%s\nMODE=existing\n" "$req_mon" "$phy_iface"
    return 0
  fi

  if ! iface_exists "$phy_iface"; then
    echo "Wireless interface '$phy_iface' not found in $SYSNET_DIR" >&2
    exit 1
  fi

  have_cmd rfkill && rfkill unblock wifi 2>/dev/null || true

  local nm_managed="0"
  nm_managed="$(nm_was_iface_managed "$phy_iface")"
  if have_cmd nmcli; then
    nmcli device set "$phy_iface" managed no >/dev/null 2>&1 || true
    nmcli device disconnect "$phy_iface" >/dev/null 2>&1 || true
  fi

  # If phy_iface itself is already in monitor mode, ensure it is up and record direct mode
  if iface_is_monitor "$phy_iface"; then
    ip link set "$phy_iface" up
    have_cmd iw && iw dev "$phy_iface" set power_save off 2>/dev/null || true
    write_state "$phy_iface" "$phy_iface" "direct" "$nm_managed"
    printf "MON_IFACE=%s\nPHY_IFACE=%s\nMODE=direct\n" "$phy_iface" "$phy_iface"
    return 0
  fi

  local phy=""
  phy="$(phy_for_iface "$phy_iface" || true)"

  # Clean stale virtual monitor interface if present
  if [[ "$req_mon" != "$phy_iface" ]] && iface_exists "$req_mon"; then
    ip link set "$req_mon" down 2>/dev/null || true
    iw dev "$req_mon" del 2>/dev/null || true
  fi

  # Strategy 1: Virtual monitor VIF (cleanest for Nexmon/ath9k/mt76/iwlwifi)
  if [[ -n "$phy" && "$req_mon" != "$phy_iface" ]] && iw phy "$phy" interface add "$req_mon" type monitor 2>/dev/null; then
    ip link set "$phy_iface" down 2>/dev/null || true
    if ip link set "$req_mon" up 2>/dev/null; then
      iw dev "$req_mon" set power_save off 2>/dev/null || true
      write_state "$phy_iface" "$req_mon" "virtual" "$nm_managed"
      printf "MON_IFACE=%s\nPHY_IFACE=%s\nMODE=virtual\n" "$req_mon" "$phy_iface"
      return 0
    fi
    # Virtual VIF couldn't come up (single-VIF constraint while parent existed); remove and try direct
    iw dev "$req_mon" del 2>/dev/null || true
  fi

  # Strategy 2: Direct monitor switch on phy_iface (Realtek rtl88XXau / rtl8812au / rtl8188eus, etc.)
  ip link set "$phy_iface" down
  if iw dev "$phy_iface" set type monitor; then
    ip link set "$phy_iface" up
    iw dev "$phy_iface" set power_save off 2>/dev/null || true
    write_state "$phy_iface" "$phy_iface" "direct" "$nm_managed"
    printf "MON_IFACE=%s\nPHY_IFACE=%s\nMODE=direct\n" "$phy_iface" "$phy_iface"
    return 0
  fi

  # Restore managed state on failure
  ip link set "$phy_iface" up 2>/dev/null || true
  if [[ "$nm_managed" == "1" ]] && have_cmd nmcli; then
    nmcli device set "$phy_iface" managed yes >/dev/null 2>&1 || true
  fi
  echo "Failed to enable monitor mode on '$phy_iface'" >&2
  exit 1
}

do_stop() {
  local saved_phy saved_mon saved_mode saved_nm
  saved_phy="$(read_state_field phy_iface)"
  saved_mon="$(read_state_field mon_iface)"
  saved_mode="$(read_state_field mode)"
  saved_nm="$(read_state_field nm_was_managed)"

  local phy_iface="${1:-$saved_phy}"
  local mon_iface="${2:-$saved_mon}"
  if [[ -z "$mon_iface" && -n "$phy_iface" ]]; then
    mon_iface="$(derive_mon_name "$phy_iface")"
  fi

  if [[ -n "$mon_iface" && "$mon_iface" != "$phy_iface" ]] && iface_exists "$mon_iface"; then
    ip link set "$mon_iface" down 2>/dev/null || true
    iw dev "$mon_iface" del 2>/dev/null || true
  fi

  if [[ -n "$phy_iface" ]] && iface_exists "$phy_iface"; then
    if [[ "$saved_mode" == "direct" ]] || iface_is_monitor "$phy_iface"; then
      ip link set "$phy_iface" down 2>/dev/null || true
      iw dev "$phy_iface" set type managed 2>/dev/null || true
    fi
    ip link set "$phy_iface" up 2>/dev/null || true
    have_cmd iw && iw dev "$phy_iface" set power_save off 2>/dev/null || true

    if have_cmd nmcli && [[ "${saved_nm:-1}" != "0" ]]; then
      nmcli device set "$phy_iface" managed yes >/dev/null 2>&1 || true
      nmcli --wait 3 device connect "$phy_iface" >/dev/null 2>&1 || true
    fi
  fi

  rm -f "$STATE_FILE"
  printf "STOPPED=1\nPHY_IFACE=%s\nMON_IFACE=%s\n" "${phy_iface:-}" "${mon_iface:-}"
}

do_status() {
  local saved_phy saved_mon saved_mode
  saved_phy="$(read_state_field phy_iface)"
  saved_mon="$(read_state_field mon_iface)"
  saved_mode="$(read_state_field mode)"

  local phy_iface="${1:-$saved_phy}"
  local mon_iface="${2:-$saved_mon}"
  if [[ -z "$mon_iface" && -n "$phy_iface" ]]; then
    mon_iface="$(derive_mon_name "$phy_iface")"
  fi

  local active=0
  if [[ -n "$mon_iface" ]] && iface_exists "$mon_iface" && iface_is_monitor "$mon_iface"; then
    active=1
  elif [[ -n "$phy_iface" ]] && iface_exists "$phy_iface" && iface_is_monitor "$phy_iface"; then
    active=1
    mon_iface="$phy_iface"
  fi
  printf "ACTIVE=%d\nPHY_IFACE=%s\nMON_IFACE=%s\nMODE=%s\n" \
    "$active" "${phy_iface:-}" "${mon_iface:-}" "${saved_mode:-none}"
}

ACTION="${1:-status}"
shift || true
case "$ACTION" in
  start)  do_start "$@" ;;
  stop)   do_stop "$@" ;;
  status) do_status "$@" ;;
  *)
    echo "Usage: $0 {start|stop|status} [phy_iface] [mon_iface]" >&2
    exit 2
    ;;
esac
