#!/usr/bin/env python3
"""
EmberJack Pwnagotchi Controller & Configuration Engine
------------------------------------------------------
Lightweight pure-Python client used by EmberJack's native Obsidian Ember UI
(payloads/wifi/pwnagotchi.py) to:
  - Inspect dependency & wireless interface preflight readiness
  - Read/write config/pwnagotchi/config.toml safely (preserving comments/keys)
  - Start, stop, restart, and live-control the background Pwnagotchi daemon
  - Read real-time telemetry snapshots (/dev/shm/emberjack_pwnagotchi_state.json)
  - Browse captured handshakes in loot/Pwnagotchi/handshakes/ & tail daemon logs
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import rj_env
except Exception:
    rj_env = None

try:
    from payloads._iface_helper import list_interfaces
except Exception:
    list_interfaces = None

DEFAULT_PID_FILE = "/dev/shm/emberjack_pwnagotchi.pid"
DEFAULT_STATE_FILE = "/dev/shm/emberjack_pwnagotchi_state.json"
DEFAULT_SOCK_FILE = "/dev/shm/emberjack_pwnagotchi.sock"

CURATED_PLUGINS: Tuple[Tuple[str, str, str], ...] = (
    ("session-stats", "Session Stats", "Record per-session epoch, reward & capture JSON logs"),
    ("auto_backup", "Auto Backup", "Periodically back up identity keys & config locally"),
    ("memtemp", "CPU / Mem / Temp", "Track system memory, load & thermal telemetry"),
    ("logtail", "Web Logtail", "Stream live logs on Pwnagotchi's optional :8086 web server"),
    ("webcfg", "Web Config (:8086)", "Enable browser config editor on port 8086"),
    ("grid", "PwnGrid Mesh", "Share peer sightings & Pwngrid stats (requires pwngrid)"),
    ("wpa-sec", "WPA-Sec Upload", "Auto-submit captured handshakes to wpa-sec when online"),
    ("wigle", "WiGLE Wardriving", "Export discovered APs in WiGLE CSV format"),
)

CHANNEL_PRESETS: Tuple[Tuple[str, str, List[int]], ...] = (
    ("all", "All Supported (2.4 + 5 GHz)", []),
    ("24_all", "2.4 GHz Only (Ch 1–13)", list(range(1, 14))),
    ("24_pri", "2.4 GHz Fast (Ch 1, 6, 11)", [1, 6, 11]),
    ("5_unii1", "5 GHz UNII-1 (Ch 36–48)", [36, 40, 44, 48]),
)


def get_base_dir() -> Path:
    env_dir = os.environ.get("RJ_BASE_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    if rj_env is not None:
        try:
            return Path(rj_env.get_base_dir()).resolve()
        except Exception:
            pass
    return Path(__file__).resolve().parent


def get_paths(base_dir: Optional[Path] = None) -> Dict[str, Path]:
    root = Path(base_dir).resolve() if base_dir else get_base_dir()
    cfg_dir = root / "config" / "pwnagotchi"
    loot_dir = root / "loot" / "Pwnagotchi"
    return {
        "root": root,
        "vendor": root / "vendor" / "pwnagotchi",
        "venv": root / "vendor" / ".pwn-venv",
        "venv_python": root / "vendor" / ".pwn-venv" / "bin" / "python",
        "headless": root / "vendor" / "pwnagotchi" / "emberjack_headless.py",
        "installer": root / "scripts" / "install_pwnagotchi_port.sh",
        "monctl": root / "scripts" / "pwn_monctl.sh",
        "cfg_dir": cfg_dir,
        "user_toml": cfg_dir / "config.toml",
        "loot_dir": loot_dir,
        "handshakes_dir": loot_dir / "handshakes",
        "logs_dir": loot_dir / "logs",
        "pwn_log": loot_dir / "logs" / "pwnagotchi.log",
        "bcap_log": loot_dir / "logs" / "bettercap.log",
        "sup_log": loot_dir / "logs" / "supervisor.log",
        "pid_file": Path(os.environ.get("PWN_PID_FILE", DEFAULT_PID_FILE)),
        "state_file": Path(os.environ.get("PWN_STATE_PATH", DEFAULT_STATE_FILE)),
        "sock_file": Path(os.environ.get("PWN_CONTROL_SOCK", DEFAULT_SOCK_FILE)),
    }


def resolve_python_bin(paths: Optional[Dict[str, Path]] = None) -> str:
    p = paths or get_paths()
    if p["venv_python"].is_file() and os.access(p["venv_python"], os.X_OK):
        return str(p["venv_python"])
    if os.path.isfile("/opt/.pwn/bin/python") and os.access("/opt/.pwn/bin/python", os.X_OK):
        return "/opt/.pwn/bin/python"
    return sys.executable or "python3"


def _which_extra(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/local/bin", "/usr/sbin", "/sbin", "/usr/bin"):
        cand = os.path.join(prefix, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


# ---------------------------------------------------------------------------
# Environment & Interface Preflight
# ---------------------------------------------------------------------------

def list_wifi_adapters() -> List[dict]:
    if list_interfaces is not None:
        try:
            return list_interfaces("wifi")
        except Exception:
            pass
    out = []
    sysnet = Path("/sys/class/net")
    if not sysnet.is_dir():
        return out
    for entry in sorted(sysnet.iterdir(), key=lambda x: x.name):
        if (entry / "wireless").is_dir():
            out.append({
                "name": entry.name,
                "driver": "",
                "is_onboard": entry.name == "wlan0",
                "is_wifi": True,
                "is_up": True,
                "ip": "",
                "supports_monitor": True,
            })
    return out


def get_active_wifi_ssids() -> List[str]:
    """Return currently connected Wi-Fi SSIDs so users can 1-click whitelist home Wi-Fi."""
    ssids: List[str] = []
    if shutil.which("nmcli"):
        try:
            res = subprocess.run(
                ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
                capture_output=True, text=True, timeout=4, check=False,
            )
            for ln in (res.stdout or "").splitlines():
                if ln.startswith("yes:"):
                    s = ln.split(":", 1)[1].strip()
                    if s and s not in ssids:
                        ssids.append(s)
        except Exception:
            pass
    if not ssids and shutil.which("iwgetid"):
        try:
            res = subprocess.run(["iwgetid", "-r"], capture_output=True, text=True, timeout=3, check=False)
            s = (res.stdout or "").strip()
            if s:
                ssids.append(s)
        except Exception:
            pass
    return ssids


def check_environment(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = get_paths(base_dir)
    py_bin = resolve_python_bin(p)
    venv_present = p["venv_python"].is_file()
    vendor_present = (p["vendor"] / "pwnagotchi" / "__init__.py").is_file()

    pwn_import_ok = False
    pwn_import_err = ""
    if vendor_present:
        env = os.environ.copy()
        env["EMBERJACK_MANAGED"] = "1"
        env["PWNAGOTCHI_DIR"] = str(p["cfg_dir"])
        env["PYTHONPATH"] = str(p["vendor"]) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            res = subprocess.run(
                [py_bin, "-c", "import pwnagotchi, tomlkit, flask, scapy, websockets, Crypto; print('OK')"],
                env=env, capture_output=True, text=True, timeout=10, check=False,
            )
            pwn_import_ok = res.returncode == 0 and "OK" in (res.stdout or "")
            if not pwn_import_ok:
                blob = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
                pwn_import_err = blob.splitlines()[-1][:80] if blob else "Import failed"
        except Exception as exc:
            pwn_import_err = str(exc)[:80]

    bcap_bin = _which_extra("bettercap")
    iw_bin = _which_extra("iw")
    ip_bin = _which_extra("ip")
    hcx_bin = _which_extra("hcxpcapngtool")
    pwngrid_bin = _which_extra("pwngrid")
    adapters = list_wifi_adapters()

    missing = []
    if not vendor_present:
        missing.append("vendor/pwnagotchi")
    if not pwn_import_ok:
        missing.append("Python deps (.pwn-venv)")
    if not bcap_bin:
        missing.append("bettercap")
    if not iw_bin:
        missing.append("iw")

    ready = len(missing) == 0
    if ready:
        summary = f"Ready ({len(adapters)} Wi-Fi adapter{'s' if len(adapters) != 1 else ''})"
    else:
        summary = "Missing: " + ", ".join(missing)

    return {
        "ready": ready,
        "venv_present": venv_present,
        "python_bin": py_bin,
        "vendor_present": vendor_present,
        "pwn_import_ok": pwn_import_ok,
        "pwn_import_err": pwn_import_err,
        "bettercap_bin": bcap_bin,
        "iw_bin": iw_bin,
        "ip_bin": ip_bin,
        "hcx_bin": hcx_bin,
        "pwngrid_bin": pwngrid_bin,
        "wifi_adapters": adapters,
        "missing": missing,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# User Configuration (config/pwnagotchi/config.toml)
# ---------------------------------------------------------------------------

def _default_settings_dict(paths: Dict[str, Path]) -> Dict[str, Any]:
    return {
        "name": "emberpwn",
        "lang": "en",
        "selected_iface": "",
        "deauth": True,
        "associate": True,
        "advertise": False,
        "channels": [],
        "whitelist": [],
        "web_enabled": True,
        "web_port": 8086,
        "bcap_port": 8083,
        "plugins": {
            "session-stats": True,
            "auto_backup": False,
            "memtemp": False,
            "logtail": False,
            "webcfg": True,
            "grid": False,
            "wpa-sec": False,
            "wigle": False,
        },
        "_paths": paths,
    }


def _load_raw_toml(path: Path) -> dict:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8")
    try:
        import tomlkit
        return dict(tomlkit.loads(raw))
    except Exception:
        pass
    try:
        import tomllib
        return tomllib.loads(raw)
    except Exception:
        return {}


def load_user_settings(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = get_paths(base_dir)
    defaults = _default_settings_dict(p)
    doc = _load_raw_toml(p["user_toml"])
    if not doc:
        return defaults

    main = doc.get("main", {})
    pers = doc.get("personality", {})
    ui_web = doc.get("ui", {}).get("web", {})
    bcap = doc.get("bettercap", {})
    plg_cfg = main.get("plugins", {})

    plugins_out = dict(defaults["plugins"])
    if isinstance(plg_cfg, dict):
        for k, v in plg_cfg.items():
            if isinstance(v, dict) and "enabled" in v:
                plugins_out[str(k)] = bool(v["enabled"])

    return {
        "name": str(main.get("name") or defaults["name"]),
        "lang": str(main.get("lang") or "en"),
        "selected_iface": str(main.get("emberjack_phy_iface") or ""),
        "deauth": bool(pers.get("deauth", True)),
        "associate": bool(pers.get("associate", True)),
        "advertise": bool(pers.get("advertise", False)),
        "channels": [int(c) for c in (pers.get("channels") or []) if str(c).isdigit()],
        "whitelist": [str(x) for x in (main.get("whitelist") or [])],
        "web_enabled": bool(ui_web.get("enabled", True)),
        "web_port": int(ui_web.get("port", 8086) or 8086),
        "bcap_port": int(bcap.get("port", 8083) or 8083),
        "plugins": plugins_out,
    }


def _toml_quote(val: str) -> str:
    escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def save_user_settings(settings: Dict[str, Any], base_dir: Optional[Path] = None) -> Path:
    p = get_paths(base_dir)
    p["cfg_dir"].mkdir(parents=True, exist_ok=True)
    p["handshakes_dir"].mkdir(parents=True, exist_ok=True)
    p["logs_dir"].mkdir(parents=True, exist_ok=True)

    raw_name = re.sub(r"[^a-zA-Z0-9\-_]", "", str(settings.get("name") or "emberpwn"))[:25] or "emberpwn"
    if len(raw_name) < 2:
        raw_name = "emberpwn"
    sel_if = str(settings.get("selected_iface") or "")
    mon_if = f"{sel_if[:12]}mon" if sel_if and not sel_if.endswith("mon") else (sel_if or "wlan0mon")
    wl = [str(x).strip() for x in (settings.get("whitelist") or []) if str(x).strip()]
    channels = [int(c) for c in (settings.get("channels") or []) if str(c).isdigit()]
    plgs = dict(settings.get("plugins") or {})
    plgs["auto-update"] = False
    plgs["fix_services"] = False

    wl_toml = "[" + ", ".join(_toml_quote(x) for x in wl) + "]"
    ch_toml = "[" + ", ".join(str(c) for c in channels) + "]"

    lines = [
        "[main]",
        f"name = {_toml_quote(raw_name)}",
        f"lang = {_toml_quote(settings.get('lang') or 'en')}",
        f"iface = {_toml_quote(mon_if)}",
        f"emberjack_phy_iface = {_toml_quote(sel_if)}",
        'mon_start_cmd = ""',
        'mon_stop_cmd = ""',
        "no_restart = true",
        f"whitelist = {wl_toml}",
        f"confd = {_toml_quote(str(p['cfg_dir'] / 'conf.d') + '/')}",
        f"custom_plugins = {_toml_quote(str(p['cfg_dir'] / 'custom-plugins') + '/')}",
        "",
    ]

    for plg_name, enabled in sorted(plgs.items()):
        key_part = f'"{plg_name}"' if not re.match(r"^[A-Za-z0-9_-]+$", plg_name) else plg_name
        lines.append(f"[main.plugins.{key_part}]")
        lines.append(f"enabled = {'true' if enabled else 'false'}")
        if plg_name == "auto_backup":
            lines.append(f"backup_location = {_toml_quote(str(p['cfg_dir'] / 'backups'))}")
        elif plg_name == "session-stats":
            lines.append(f"save_directory = {_toml_quote(str(p['cfg_dir'] / 'sessions') + '/')}")
        elif plg_name == "grid":
            lines.append(f"report = {'true' if enabled else 'false'}")
        lines.append("")

    lines.extend([
        "[main.log]",
        f"path = {_toml_quote(str(p['pwn_log']))}",
        f"path-debug = {_toml_quote(str(p['logs_dir'] / 'pwnagotchi-debug.log'))}",
        "",
        "[personality]",
        f"advertise = {'true' if settings.get('advertise', False) else 'false'}",
        f"deauth = {'true' if settings.get('deauth', True) else 'false'}",
        f"associate = {'true' if settings.get('associate', True) else 'false'}",
        f"channels = {ch_toml}",
        "",
        "[ui]",
        "fps = 2.0",
        "",
        "[ui.display]",
        "enabled = false",
        'type = "dummydisplay"',
        "",
        "[ui.web]",
        f"enabled = {'true' if settings.get('web_enabled', True) else 'false'}",
        'address = "127.0.0.1"',
        f"port = {int(settings.get('web_port', 8086) or 8086)}",
        "auth = false",
        "",
        "[bettercap]",
        'hostname = "127.0.0.1"',
        f"port = {int(settings.get('bcap_port', 8083) or 8083)}",
        'username = "pwnagotchi"',
        'password = "pwnagotchi"',
        f"handshakes = {_toml_quote(str(p['handshakes_dir']))}",
        "",
        "[fs.memory]",
        "enabled = false",
        "",
    ])

    tmp = p["user_toml"].with_name(f"config.toml.tmp.{os.getpid()}")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, p["user_toml"])
    return p["user_toml"]


def channel_preset_label(channels: List[int]) -> str:
    norm = sorted(int(c) for c in (channels or []))
    for _key, lbl, preset_ch in CHANNEL_PRESETS:
        if sorted(preset_ch) == norm:
            return lbl
    if not norm:
        return CHANNEL_PRESETS[0][1]
    return f"Custom ({','.join(str(c) for c in norm[:5])}{'...' if len(norm) > 5 else ''})"


def cycle_channel_preset(current: List[int], step: int = 1) -> Tuple[str, List[int]]:
    norm = sorted(int(c) for c in (current or []))
    idx = 0
    for i, (_k, _lbl, chs) in enumerate(CHANNEL_PRESETS):
        if sorted(chs) == norm:
            idx = i
            break
    nxt = (idx + step) % len(CHANNEL_PRESETS)
    return CHANNEL_PRESETS[nxt][1], list(CHANNEL_PRESETS[nxt][2])


# ---------------------------------------------------------------------------
# Daemon Lifecycle & Live Control IPC
# ---------------------------------------------------------------------------

def running_pid(base_dir: Optional[Path] = None) -> Optional[int]:
    p = get_paths(base_dir)
    pid_file = p["pid_file"]
    if not pid_file.is_file():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    if pid <= 1:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        try:
            pid_file.unlink()
        except OSError:
            pass
        return None

    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_text(encoding="utf-8", errors="ignore")
            if "emberjack_headless.py" not in raw:
                return None
        except Exception:
            pass
    return pid


def is_daemon_running(base_dir: Optional[Path] = None) -> bool:
    return running_pid(base_dir) is not None


def send_control_command(cmd: str, base_dir: Optional[Path] = None, timeout: float = 2.5, **params) -> Tuple[bool, dict]:
    p = get_paths(base_dir)
    sock_path = p["sock_file"]
    if not sock_path.exists():
        return False, {"error": "Control socket not active"}
    payload = {"cmd": cmd, **params}
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(sock_path))
                s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                buf = b""
                while b"\n" not in buf and len(buf) < 131072:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            resp = json.loads(buf.decode("utf-8", errors="replace").strip() or "{}")
            return bool(resp.get("ok")), resp
        except ConnectionRefusedError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.04)
        except Exception as exc:
            return False, {"error": str(exc)}
    return False, {"error": str(last_exc or "Connection refused")}


def read_live_state(base_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = get_paths(base_dir)
    pid = running_pid(base_dir)
    data: Dict[str, Any] = {}
    if p["state_file"].is_file():
        try:
            data = json.loads(p["state_file"].read_text(encoding="utf-8"))
        except Exception:
            data = {}

    cfg = load_user_settings(base_dir)
    handshakes = list_captured_handshakes(base_dir)

    if not data:
        data = {
            "running": bool(pid),
            "pid": pid or 0,
            "phase": "starting" if pid else "stopped",
            "error": "",
            "name": cfg["name"],
            "mode": "OFF",
            "face": "(◕‿‿◕)" if pid else "(⇀‿‿↼)",
            "mood": "awake" if pid else "sleep",
            "status_text": "Starting Pwnagotchi..." if pid else "Idle — press Start in CTRL or Enter on LIVE",
            "phy_iface": cfg["selected_iface"],
            "mon_iface": "",
            "channel": "-",
            "aps_on_channel": 0,
            "total_aps": 0,
            "total_clients": 0,
            "session_handshakes": 0,
            "total_handshakes": len(handshakes),
            "session_deauths": 0,
            "session_assocs": 0,
            "last_pwnd": handshakes[0]["ssid"] if handshakes else "",
            "last_capture_ts": 0.0,
            "uptime_seconds": 0,
            "uptime_str": "00:00:00",
            "epoch": 0,
            "last_reward": 0.0,
            "avg_reward": 0.0,
            "blind_epochs": 0,
            "deauth_enabled": cfg["deauth"],
            "associate_enabled": cfg["associate"],
            "advertise_enabled": cfg["advertise"],
            "channels_filter": cfg["channels"],
            "whitelist": cfg["whitelist"],
            "web_port": cfg["web_port"],
            "bcap_port": cfg["bcap_port"],
            "aps": [],
            "channel_counts": {},
            "epoch_history": [],
            "recent_captures": [],
            "peers": [],
            "vitals": {"cpu_pct": 0, "mem_pct": 0, "temp_c": 0},
        }
    else:
        if pid is None and data.get("running"):
            data["running"] = False
            if data.get("phase") not in ("error", "stopped"):
                data["phase"] = "stopped"
                data["face"] = "(⇀‿‿↼)"
                data["mood"] = "sleep"
        data.setdefault("total_handshakes", len(handshakes))

    return data


def start_pwnagotchi(iface: str, mode: str = "AUTO", base_dir: Optional[Path] = None) -> Tuple[bool, str]:
    p = get_paths(base_dir)
    existing = running_pid(base_dir)
    if existing:
        if mode.upper() in ("AUTO", "MANU"):
            send_control_command("set_mode", base_dir=base_dir, mode=mode.upper())
        return True, f"Already running (PID {existing})"

    if not iface:
        adapters = list_wifi_adapters()
        if not adapters:
            return False, "No Wi-Fi adapter detected"
        iface = adapters[0]["name"]

    env_info = check_environment(base_dir)
    if not env_info["ready"]:
        return False, env_info["summary"]

    cfg = load_user_settings(base_dir)
    cfg["selected_iface"] = iface
    save_user_settings(cfg, base_dir)

    p["logs_dir"].mkdir(parents=True, exist_ok=True)
    sup_log = open(p["sup_log"], "a", encoding="utf-8")

    env = os.environ.copy()
    env["EMBERJACK_MANAGED"] = "1"
    env["PWNAGOTCHI_DIR"] = str(p["cfg_dir"])
    env["PWNAGOTCHI_CONFIG_FILE"] = str(p["user_toml"])
    env["PWN_PID_FILE"] = str(p["pid_file"])
    env["PWN_STATE_PATH"] = str(p["state_file"])
    env["PWN_CONTROL_SOCK"] = str(p["sock_file"])
    env["PYTHONPATH"] = str(p["vendor"]) + os.pathsep + env.get("PYTHONPATH", "")

    cmd = [
        env_info["python_bin"],
        str(p["headless"]),
        "--iface", iface,
        "--mode", mode.upper(),
        "--base-dir", str(p["root"]),
    ]
    if os.geteuid() != 0 and shutil.which("sudo"):
        cmd = ["sudo", "-E"] + cmd

    proc = subprocess.Popen(
        cmd,
        cwd=str(p["root"]),
        env=env,
        stdout=sup_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            st = read_live_state(base_dir)
            err = st.get("error") or f"Exited early (rc={proc.returncode})"
            return False, err
        if running_pid(base_dir) is not None:
            return True, f"Started Pwnagotchi ({mode.upper()}) on {iface}"
        time.sleep(0.15)

    return True, f"Launching Pwnagotchi on {iface}..."


def stop_pwnagotchi(base_dir: Optional[Path] = None) -> Tuple[bool, str]:
    p = get_paths(base_dir)
    pid = running_pid(base_dir)
    if not pid:
        # Still ensure any leftover monitor interface is cleaned up
        if p["monctl"].is_file() and os.geteuid() == 0:
            subprocess.run(["bash", str(p["monctl"]), "stop"], capture_output=True, timeout=10, check=False)
        return True, "Already stopped"

    send_control_command("stop", base_dir=base_dir, timeout=1.5)

    try:
        os.killpg(pid, signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if running_pid(base_dir) is None:
            return True, "Stopped & restored managed Wi-Fi"
        time.sleep(0.2)

    try:
        os.killpg(pid, signal.SIGKILL)
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    if p["monctl"].is_file():
        stop_cmd = ["bash", str(p["monctl"]), "stop"]
        if os.geteuid() != 0 and shutil.which("sudo"):
            stop_cmd = ["sudo"] + stop_cmd
        subprocess.run(stop_cmd, capture_output=True, timeout=12, check=False)

    return True, "Force-stopped & restored Wi-Fi"


# ---------------------------------------------------------------------------
# Handshake Loot & Log Readers
# ---------------------------------------------------------------------------

def _parse_handshake_filename(filename: str) -> Tuple[str, str]:
    """Parse Bettercap handshake naming `<ssid>_<bssid>.pcapng` or `<bssid>.pcap`."""
    stem = filename
    for ext in (".pcapng", ".pcap", ".cap", ".22000", ".16800"):
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
            break
    m = re.match(r"^(.*)_([0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2})$", stem)
    if m:
        raw_ssid, raw_mac = m.group(1), m.group(2)
        clean_hex = re.sub(r"[^0-9a-fA-F]", "", raw_mac).upper()
        bssid = ":".join(clean_hex[i:i + 2] for i in range(0, 12, 2)) if len(clean_hex) == 12 else raw_mac.upper()
        return (raw_ssid or "<Hidden>"), bssid
    if re.fullmatch(r"[0-9a-fA-F]{12}", stem):
        h = stem.upper()
        return "<Unknown SSID>", ":".join(h[i:i + 2] for i in range(0, 12, 2))
    return stem[:28], ""


def list_captured_handshakes(base_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = get_paths(base_dir)
    hs_dir = p["handshakes_dir"]
    if not hs_dir.is_dir():
        return []
    items: List[Dict[str, Any]] = []
    for entry in hs_dir.iterdir():
        if not entry.is_file():
            continue
        low = entry.name.lower()
        if not low.endswith((".pcapng", ".pcap", ".cap", ".22000")):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        ssid, bssid = _parse_handshake_filename(entry.name)
        fmt = "PCAPNG" if low.endswith(".pcapng") else ("HC22000" if low.endswith(".22000") else "PCAP")
        size_kb = max(1, int(round(st.st_size / 1024.0))) if st.st_size > 0 else 0
        items.append({
            "name": entry.name,
            "path": str(entry),
            "ssid": ssid,
            "bssid": bssid,
            "format": fmt,
            "size_bytes": st.st_size,
            "size_label": f"{size_kb} KB" if size_kb < 1024 else f"{size_kb / 1024.0:.1f} MB",
            "mtime": st.st_mtime,
            "time_str": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
        })
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def tail_daemon_log(kind: str = "pwnagotchi", max_lines: int = 50, base_dir: Optional[Path] = None) -> List[str]:
    p = get_paths(base_dir)
    mapping = {
        "pwnagotchi": p["pwn_log"],
        "bettercap": p["bcap_log"],
        "supervisor": p["sup_log"],
    }
    target = mapping.get(kind, p["pwn_log"])
    if not target.is_file():
        return [f"(No {kind} log entries yet at {target.name})"]
    try:
        with open(target, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 24576), os.SEEK_SET)
            tail_bytes = fh.read()
        lines = [ln.rstrip() for ln in tail_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-max_lines:] if lines else [f"({target.name} is empty)"]
    except Exception as exc:
        return [f"(Error reading {target.name}: {exc})"]
