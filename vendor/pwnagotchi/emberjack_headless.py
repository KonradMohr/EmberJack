#!/usr/bin/env python3
"""
EmberJack Headless Pwnagotchi Supervisor
----------------------------------------
Supervises monitor-mode lifecycle (scripts/pwn_monctl.sh), bettercap REST/WS
daemon, optional pwngrid-peer daemon, and the vendored Pwnagotchi Agent +
EmberJackBridge plugin in a single process group without touching SPI/ePaper
displays, /etc/hostname, or rebooting the host OS.
"""

import argparse
import base64
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import urllib.request

VENDOR_DIR = Path(__file__).resolve().parent
EMBERJACK_ROOT = VENDOR_DIR.parents[1]
if str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

DEFAULT_PID_FILE = "/dev/shm/emberjack_pwnagotchi.pid"
DEFAULT_BCAP_PORT = 8083
DEFAULT_WEB_PORT = 8086


def _parse_kv_lines(stdout: str) -> dict:
    out = {}
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _tail_file(path: Path, max_lines: int = 4) -> str:
    try:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        return " | ".join(lines[-max_lines:])
    except Exception:
        return ""


def _wait_bettercap_ready(port: int, username: str, password: str, proc: subprocess.Popen, timeout: float = 20.0) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}/api/session"
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"bettercap exited early (rc={proc.returncode})"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status == 200:
                    return True, "OK"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.3)
    return False, f"bettercap API timeout on 127.0.0.1:{port} ({last_err})"


def _terminate_proc(proc: subprocess.Popen | None, name: str, timeout: float = 4.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass
    except Exception as exc:
        logging.debug("Error terminating %s: %s", name, exc)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="EmberJack Headless Pwnagotchi Supervisor")
    p.add_argument("--iface", required=True, help="Physical wireless interface (e.g. wlan1, wlan0)")
    p.add_argument("--mode", choices=["AUTO", "MANU"], default="AUTO", help="Initial operating mode")
    p.add_argument("--base-dir", default=str(EMBERJACK_ROOT), help="EmberJack repository root")
    p.add_argument("--pid-file", default=os.environ.get("PWN_PID_FILE", DEFAULT_PID_FILE))
    p.add_argument("--bcap-port", type=int, default=int(os.environ.get("PWN_BCAP_PORT", str(DEFAULT_BCAP_PORT))))
    p.add_argument("--web-port", type=int, default=int(os.environ.get("PWN_WEB_PORT", str(DEFAULT_WEB_PORT))))
    p.add_argument("--debug", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    base_dir = Path(args.base_dir).resolve()
    cfg_dir = base_dir / "config" / "pwnagotchi"
    loot_dir = base_dir / "loot" / "Pwnagotchi"
    hs_dir = loot_dir / "handshakes"
    logs_dir = loot_dir / "logs"
    monctl = base_dir / "scripts" / "pwn_monctl.sh"

    for d in (
        cfg_dir / "conf.d",
        cfg_dir / "custom-plugins",
        cfg_dir / "sessions",
        cfg_dir / "backups",
        cfg_dir / "shared-plugins" / "available-plugins",
        cfg_dir / "shared-plugins" / "installed-plugins",
        hs_dir,
        logs_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    default_toml = cfg_dir / "default.toml"
    user_toml = cfg_dir / "config.toml"

    os.environ["EMBERJACK_MANAGED"] = "1"
    os.environ["PWNAGOTCHI_DIR"] = str(cfg_dir)
    os.environ["PWNAGOTCHI_CONFIG_FILE"] = str(user_toml)
    os.environ["PWNAGOTCHI_SHARE_DIR"] = str(cfg_dir / "shared-plugins")
    os.environ["PWN_PHY_IFACE"] = args.iface
    os.environ["PWN_INITIAL_MODE"] = args.mode.upper()

    pid_path = Path(args.pid_file)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    # Import vendored pwnagotchi & bridge AFTER setting environment overrides
    import pwnagotchi
    from pwnagotchi import utils as pwn_utils
    from pwnagotchi import log as pwn_log
    from pwnagotchi import plugins
    from pwnagotchi import grid
    from pwnagotchi.identity import KeyPair
    from pwnagotchi.ui import fonts as pwn_fonts
    from pwnagotchi.ui.display import Display
    from pwnagotchi.agent import Agent
    import emberjack_bridge

    bridge = emberjack_bridge.EmberJackBridge.INSTANCE or emberjack_bridge.EmberJackBridge()
    bridge.set_phase("starting", f"Enabling monitor mode on {args.iface}...")

    stop_evt = threading.Event()
    mode_lock = threading.Lock()
    runtime = {"mode": args.mode.upper()}

    def _on_signal(_sig, _frame):
        stop_evt.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def _on_pwn_restart(new_mode="AUTO", _restart_bcap=False):
        with mode_lock:
            runtime["mode"] = "MANU" if str(new_mode).upper() == "MANU" else "AUTO"
        bridge.set_phase("ready", f"Switched to {runtime['mode']} mode")

    def _on_pwn_shutdown(_reason="shutdown"):
        stop_evt.set()

    pwnagotchi.register_lifecycle_callbacks(on_restart=_on_pwn_restart, on_shutdown=_on_pwn_shutdown)

    bcap_proc: subprocess.Popen | None = None
    grid_proc: subprocess.Popen | None = None
    mon_started = False
    mon_iface = ""

    try:
        # 1. Start monitor interface via pwn_monctl.sh
        mon_res = subprocess.run(
            ["bash", str(monctl), "start", args.iface],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        if mon_res.returncode != 0:
            err_msg = (mon_res.stderr or mon_res.stdout or "Monitor mode failed").strip().splitlines()[-1]
            bridge.set_phase("error", f"Monitor mode failed: {err_msg}", error=err_msg, running=False)
            return 2

        kv = _parse_kv_lines(mon_res.stdout)
        mon_iface = kv.get("MON_IFACE") or f"{args.iface[:12]}mon"
        mon_started = True
        os.environ["PWN_MON_IFACE"] = mon_iface

        # 2. Load & normalize Pwnagotchi configuration
        cfg_ns = types.SimpleNamespace(
            config=str(default_toml),
            user_config=str(user_toml),
            debug=bool(args.debug),
            do_manual=(args.mode.upper() == "MANU"),
            skip_session=True,
        )
        config = pwn_utils.load_config(cfg_ns)
        config["main"]["iface"] = mon_iface
        config["main"]["mon_start_cmd"] = ""
        config["main"]["mon_stop_cmd"] = ""
        config["main"]["no_restart"] = True
        config["main"]["confd"] = str(cfg_dir / "conf.d") + "/"
        config["main"]["custom_plugins"] = str(cfg_dir / "custom-plugins") + "/"
        config.setdefault("main", {}).setdefault("log", {})["path"] = str(logs_dir / "pwnagotchi.log")
        config["main"]["log"]["path-debug"] = str(logs_dir / "pwnagotchi-debug.log")

        # Force host-safe defaults
        config.setdefault("fs", {}).setdefault("memory", {})["enabled"] = False
        config.setdefault("main", {}).setdefault("plugins", {}).setdefault("auto-update", {})["enabled"] = False
        config["main"]["plugins"].setdefault("fix_services", {})["enabled"] = False
        config["main"]["plugins"].setdefault("auto_backup", {})["backup_location"] = str(cfg_dir / "backups")
        config["main"]["plugins"].setdefault("session-stats", {})["save_directory"] = str(cfg_dir / "sessions") + "/"

        # Headless display (EmberJack renders its own Obsidian Ember UI)
        config.setdefault("ui", {})["fps"] = float(config.get("ui", {}).get("fps") or 2.0)
        config["ui"].setdefault("display", {})["enabled"] = False
        config["ui"]["display"]["type"] = "dummydisplay"
        config["ui"].setdefault("web", {})["port"] = int(config["ui"].get("web", {}).get("port") or args.web_port)
        if config["ui"]["web"]["port"] == 8080:
            config["ui"]["web"]["port"] = args.web_port

        bcap_cfg = config.setdefault("bettercap", {})
        bcap_host = str(bcap_cfg.get("hostname") or "127.0.0.1")
        bcap_port = int(bcap_cfg.get("port") or args.bcap_port)
        if bcap_port == 8080:
            bcap_port = args.bcap_port
        bcap_cfg["hostname"] = bcap_host
        bcap_cfg["port"] = bcap_port
        bcap_user = str(bcap_cfg.get("username") or "pwnagotchi")
        bcap_pass = str(bcap_cfg.get("password") or "pwnagotchi")
        bcap_cfg["username"] = bcap_user
        bcap_cfg["password"] = bcap_pass
        bcap_cfg["handshakes"] = str(hs_dir)

        pwnagotchi.config = config
        pwn_log.setup_logging(cfg_ns, config)
        pwn_fonts.init(config)
        pwnagotchi.set_name(config["main"].get("name") or "emberpwn")

        # 3. Start dedicated bettercap daemon
        bcap_bin = shutil.which("bettercap") or ("/usr/local/bin/bettercap" if os.path.isfile("/usr/local/bin/bettercap") else "")
        if not bcap_bin:
            err = "bettercap binary not found — run scripts/install_pwnagotchi_port.sh"
            bridge.set_phase("error", err, error=err, running=False)
            return 3

        bridge.set_phase("starting", f"Starting bettercap on {mon_iface} (127.0.0.1:{bcap_port})...")
        bcap_log_path = logs_dir / "bettercap.log"
        bcap_eval = (
            f"set api.rest.address 127.0.0.1; "
            f"set api.rest.port {bcap_port}; "
            f"set api.rest.username {bcap_user}; "
            f"set api.rest.password {bcap_pass}; "
            f"set api.rest.websocket true; "
            f"api.rest on"
        )
        bcap_log_fh = open(bcap_log_path, "a", encoding="utf-8")
        bcap_proc = subprocess.Popen(
            [bcap_bin, "-no-colors", "-iface", mon_iface, "-eval", bcap_eval],
            stdout=bcap_log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(logs_dir),
        )

        ready_ok, ready_msg = _wait_bettercap_ready(bcap_port, bcap_user, bcap_pass, bcap_proc, timeout=20.0)
        if not ready_ok:
            tail = _tail_file(bcap_log_path, max_lines=3)
            detail = f"{ready_msg}" + (f" — {tail}" if tail else "")
            bridge.set_phase("error", detail, error=detail, running=False)
            return 4

        # 4. Optional pwngrid-peer daemon for mesh discovery
        pwngrid_bin = shutil.which("pwngrid") or ("/usr/local/bin/pwngrid" if os.path.isfile("/usr/local/bin/pwngrid") else "")
        if pwngrid_bin and config.get("personality", {}).get("advertise", False):
            inbox_dir = cfg_dir / "inbox"
            inbox_dir.mkdir(parents=True, exist_ok=True)
            grid_log_fh = open(logs_dir / "pwngrid.log", "a", encoding="utf-8")
            grid_proc = subprocess.Popen(
                [
                    pwngrid_bin,
                    "-iface", mon_iface,
                    "-address", "127.0.0.1:8666",
                    "-keys", str(cfg_dir),
                    "-inbox", str(inbox_dir),
                    "-wait",
                ],
                stdout=grid_log_fh,
                stderr=subprocess.STDOUT,
                cwd=str(logs_dir),
            )
        else:
            config.setdefault("personality", {})["advertise"] = False

        # 5. Initialize Display, Plugins, KeyPair & Agent
        bridge.set_phase("starting", "Loading plugins & RSA identity...")
        plugins.load(config)
        plugins.loaded["emberjack_bridge"] = bridge

        display = Display(config=config, state={"name": f"{pwnagotchi.name()}>"})
        keypair = KeyPair(path=str(cfg_dir), view=display)
        agent = Agent(view=display, config=config, keypair=keypair)

        def _supervisor_control_hook(cmd: str, req: dict) -> dict:
            if cmd == "stop":
                stop_evt.set()
                return {"handled": True, "ok": True, "message": "Stopping Pwnagotchi..."}
            if cmd == "set_mode":
                target = str(req.get("mode") or "AUTO").upper()
                if target not in ("AUTO", "MANU"):
                    return {"handled": True, "ok": False, "error": "mode must be AUTO or MANU"}
                with mode_lock:
                    runtime["mode"] = target
                agent.mode = "manual" if target == "MANU" else "auto"
                display.set("mode", target)
                display.update()
                return {"handled": True, "ok": True, "mode": target}
            if cmd == "clear_wifi":
                try:
                    agent.run("wifi.clear", verbose_errors=False)
                    return {"handled": True, "ok": True}
                except Exception as exc:
                    return {"handled": True, "ok": False, "error": str(exc)}
            return {"handled": False}

        bridge.attach_supervisor(agent=agent, ui=display, hook=_supervisor_control_hook)

        # Make agent.wait_for interruptible on stop_evt / mode change
        def _interruptible_wait_for(t, sleeping=True):
            plugins.on("sleep" if sleeping else "wait", agent, t)
            deadline = time.monotonic() + max(0.0, float(t))
            while time.monotonic() < deadline and not stop_evt.is_set():
                with mode_lock:
                    if runtime["mode"] == "MANU" and agent.mode == "auto":
                        break
                stop_evt.wait(min(0.5, max(0.05, deadline - time.monotonic())))
            agent._epoch.track(sleep=True, inc=int(t))

        agent.wait_for = _interruptible_wait_for

        # Start Bettercap session/recon/event loops inside Agent
        agent.start()
        bridge.set_phase("ready", display.get("status") or "Ready to hunt!")

        # 6. Cooperative AUTO <-> MANU Main Loop
        while not stop_evt.is_set():
            if bcap_proc.poll() is not None:
                err = f"bettercap terminated unexpectedly (rc={bcap_proc.returncode})"
                bridge.set_phase("error", err, error=err, running=False)
                return 5

            with mode_lock:
                cur_mode = runtime["mode"]

            if cur_mode == "MANU":
                agent.mode = "manual"
                display.set("mode", "MANU")
                bridge.set_phase("manual", "Manual mode active — passive monitoring")
                try:
                    agent.get_access_points()
                except Exception:
                    pass
                stop_evt.wait(2.5)
                continue

            # AUTO mode epoch cycle
            agent.mode = "auto"
            display.set("mode", "AUTO")
            try:
                bridge.set_phase("recon", display.get("status") or "Scanning wireless spectrum...")
                agent.recon()
                if stop_evt.is_set():
                    break

                channels = agent.get_access_points_by_channel()
                for ch, aps in channels:
                    if stop_evt.is_set():
                        break
                    with mode_lock:
                        if runtime["mode"] != "AUTO":
                            break
                    stop_evt.wait(0.8)
                    agent.set_channel(ch)

                    for ap in aps:
                        if stop_evt.is_set():
                            break
                        with mode_lock:
                            if runtime["mode"] != "AUTO":
                                break
                        agent.associate(ap)
                        for sta in ap.get("clients", []):
                            if stop_evt.is_set():
                                break
                            agent.deauth(ap, sta)
                            stop_evt.wait(0.8)

                if not stop_evt.is_set():
                    agent.next_epoch()
                    if grid.is_connected():
                        plugins.on("internet_available", agent)
            except Exception as exc:
                logging.exception("Pwnagotchi main loop error: %s", exc)
                stop_evt.wait(2.0)

        return 0

    finally:
        bridge.set_phase("stopping", "Stopping Bettercap & restoring Wi-Fi...")
        _terminate_proc(grid_proc, "pwngrid")
        _terminate_proc(bcap_proc, "bettercap")
        if mon_started:
            try:
                subprocess.run(
                    ["bash", str(monctl), "stop", args.iface, mon_iface],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except Exception as exc:
                logging.warning("Failed running pwn_monctl stop: %s", exc)
        bridge.shutdown_bridge("Stopped — Wi-Fi restored to managed mode")
        try:
            if pid_path.exists():
                pid_path.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
