#!/usr/bin/env python3
"""
EmberJack Live Telemetry & Control Bridge Plugin for Pwnagotchi
---------------------------------------------------------------
Streams real-time Pwnagotchi UI state, mood, voice lines, nearby APs,
channel histograms, epoch rewards, mesh peers, and handshake captures into
an atomic shared-memory JSON file (/dev/shm/emberjack_pwnagotchi_state.json),
and exposes a local Unix domain socket (/dev/shm/emberjack_pwnagotchi.sock)
for zero-downtime live control from EmberJack's Obsidian Ember UI.
"""

from collections import deque
from datetime import datetime
import json
import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import pwnagotchi
from pwnagotchi import plugins
from pwnagotchi import utils as pwn_utils
import pwnagotchi.ui.faces as faces

DEFAULT_STATE_PATH = "/dev/shm/emberjack_pwnagotchi_state.json"
DEFAULT_SOCK_PATH = "/dev/shm/emberjack_pwnagotchi.sock"


def get_state_path() -> str:
    return os.environ.get("PWN_STATE_PATH", DEFAULT_STATE_PATH)


def get_sock_path() -> str:
    return os.environ.get("PWN_CONTROL_SOCK", DEFAULT_SOCK_PATH)


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    os.replace(tmp, path)


def infer_mood_from_face(face_str: str, phase: str = "ready") -> str:
    """Map a Pwnagotchi face string to a semantic Obsidian Ember mood key."""
    if phase in ("stopped", "stopping"):
        return "sleep"
    if phase == "error":
        return "broken"
    s = str(face_str or "").strip()
    if not s:
        return "awake"

    def _in(attr: str) -> bool:
        val = getattr(faces, attr, None)
        if isinstance(val, (list, tuple, set)):
            return s in val
        return bool(val and s == val)

    for attr, mood in (
        ("BROKEN", "broken"),
        ("EXCITED", "excited"),
        ("COOL", "cool"),
        ("INTENSE", "intense"),
        ("FRIEND", "friend"),
        ("HAPPY", "happy"),
        ("GRATEFUL", "happy"),
        ("MOTIVATED", "excited"),
        ("SMART", "smart"),
        ("SLEEP", "sleep"),
        ("BORED", "bored"),
        ("DEMOTIVATED", "bored"),
        ("LONELY", "lonely"),
        ("SAD", "sad"),
        ("ANGRY", "angry"),
        ("LOOK_R_HAPPY", "happy"),
        ("LOOK_L_HAPPY", "happy"),
        ("LOOK_R", "recon"),
        ("LOOK_L", "recon"),
        ("AWAKE", "awake"),
    ):
        if _in(attr):
            return mood
    return "awake"


class EmberJackBridge(plugins.Plugin):
    __author__ = "EmberJack"
    __version__ = "1.0.0"
    __license__ = "MIT"
    __description__ = "Real-time shared-memory telemetry & live control socket for EmberJack UI."
    __name__ = "emberjack_bridge"

    INSTANCE: Optional["EmberJackBridge"] = None

    def __init__(self):
        self.options = {}
        self._lock = threading.RLock()
        self._agent = None
        self._ui = None
        self._supervisor_hook: Optional[Callable[[str, dict], dict]] = None
        self._stop_evt = threading.Event()
        self._last_flush = 0.0
        self._sock_server: Optional[socket.socket] = None

        self._epoch_history = deque(maxlen=24)
        self._recent_captures = deque(maxlen=25)
        self._pwnd_bssids = set()
        self._aps_snapshot: List[Dict[str, Any]] = []
        self._channel_counts: Dict[str, int] = {}
        self._peers_snapshot: List[Dict[str, Any]] = []

        self._state: Dict[str, Any] = {
            "running": True,
            "pid": os.getpid(),
            "phase": "starting",
            "error": "",
            "name": os.environ.get("PWN_UNIT_NAME", "emberpwn"),
            "version": getattr(pwnagotchi, "__version__", "unknown"),
            "fingerprint": "",
            "mode": os.environ.get("PWN_INITIAL_MODE", "AUTO"),
            "face": "(◕‿‿◕)",
            "mood": "awake",
            "status_text": "Warming up radio & Automata...",
            "phy_iface": os.environ.get("PWN_PHY_IFACE", ""),
            "mon_iface": os.environ.get("PWN_MON_IFACE", ""),
            "channel": "-",
            "aps_on_channel": 0,
            "total_aps": 0,
            "total_clients": 0,
            "session_handshakes": 0,
            "total_handshakes": 0,
            "session_deauths": 0,
            "session_assocs": 0,
            "last_pwnd": "",
            "last_capture_ts": 0.0,
            "uptime_seconds": 0,
            "uptime_str": "00:00:00",
            "started_at": time.time(),
            "epoch": 0,
            "last_reward": 0.0,
            "avg_reward": 0.0,
            "blind_epochs": 0,
            "deauth_enabled": True,
            "associate_enabled": True,
            "advertise_enabled": False,
            "channels_filter": [],
            "whitelist": [],
            "web_port": 8086,
            "bcap_port": 8083,
            "aps": [],
            "channel_counts": {},
            "epoch_history": [],
            "recent_captures": [],
            "peers": [],
            "vitals": {"cpu_pct": 0, "mem_pct": 0, "temp_c": 0},
            "updated_at": time.time(),
        }
        type(self).INSTANCE = self

    def attach_supervisor(self, agent=None, ui=None, hook: Optional[Callable[[str, dict], dict]] = None) -> None:
        with self._lock:
            if agent is not None:
                self._agent = agent
                self._sync_config_fields(agent.config())
                try:
                    self._state["fingerprint"] = agent.fingerprint()
                except Exception:
                    pass
            if ui is not None:
                self._ui = ui
            if hook is not None:
                self._supervisor_hook = hook
        self._start_background_workers()
        self.flush(force=True)

    def _sync_config_fields(self, cfg: dict) -> None:
        if not isinstance(cfg, dict):
            return
        main_cfg = cfg.get("main", {})
        pers = cfg.get("personality", {})
        ui_web = cfg.get("ui", {}).get("web", {})
        bcap = cfg.get("bettercap", {})
        self._state["name"] = str(main_cfg.get("name") or self._state["name"])
        self._state["mon_iface"] = str(main_cfg.get("iface") or self._state["mon_iface"])
        self._state["whitelist"] = [str(x) for x in (main_cfg.get("whitelist") or [])]
        self._state["deauth_enabled"] = bool(pers.get("deauth", True))
        self._state["associate_enabled"] = bool(pers.get("associate", True))
        self._state["advertise_enabled"] = bool(pers.get("advertise", False))
        self._state["channels_filter"] = [int(c) for c in (pers.get("channels") or []) if str(c).isdigit()]
        self._state["web_port"] = int(ui_web.get("port", 8086) or 8086)
        self._state["bcap_port"] = int(bcap.get("port", 8083) or 8083)
        hs_dir = bcap.get("handshakes")
        if hs_dir and os.path.isdir(hs_dir):
            try:
                self._state["total_handshakes"] = int(pwn_utils.total_unique_handshakes(hs_dir))
            except Exception:
                pass

    def set_phase(self, phase: str, status_text: Optional[str] = None, error: str = "", running: Optional[bool] = None) -> None:
        with self._lock:
            self._state["phase"] = phase
            if status_text is not None:
                self._state["status_text"] = status_text
            if error or phase != "error":
                self._state["error"] = error
            if running is not None:
                self._state["running"] = bool(running)
            self._state["mood"] = infer_mood_from_face(self._state.get("face", ""), phase=phase)
        self.flush(force=True)

    def _start_background_workers(self) -> None:
        if self._sock_server is None:
            sock_path = get_sock_path()
            parent = os.path.dirname(sock_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            try:
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
            except OSError:
                pass
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(sock_path)
                os.chmod(sock_path, 0o600)
                srv.listen(8)
                srv.settimeout(1.0)
                self._sock_server = srv
            except Exception as exc:
                srv.close()
                logging.error("EmberJackBridge could not bind control socket %s: %s", sock_path, exc)
                return
            threading.Thread(target=self._control_socket_loop, name="EJBridgeSock", daemon=True).start()
            threading.Thread(target=self._heartbeat_loop, name="EJBridgeBeat", daemon=True).start()

    def shutdown_bridge(self, reason: str = "Stopped") -> None:
        self._stop_evt.set()
        sock_path = get_sock_path()
        if self._sock_server is not None:
            try:
                self._sock_server.close()
            except Exception:
                pass
            self._sock_server = None
        try:
            if os.path.exists(sock_path):
                os.unlink(sock_path)
        except OSError:
            pass
        with self._lock:
            self._state["running"] = False
            self._state["phase"] = "stopped"
            self._state["status_text"] = reason
            self._state["face"] = "(⇀‿‿↼)"
            self._state["mood"] = "sleep"
            self._state["channel"] = "-"
        self.flush(force=True)

    def flush(self, force: bool = False) -> None:
        now = time.time()
        with self._lock:
            if not force and (now - self._last_flush) < 0.22:
                return
            self._last_flush = now
            elapsed = max(0, int(now - float(self._state.get("started_at") or now)))
            self._state["uptime_seconds"] = elapsed
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            self._state["uptime_str"] = f"{h:02d}:{m:02d}:{s:02d}"
            self._state["aps"] = list(self._aps_snapshot)
            self._state["channel_counts"] = dict(self._channel_counts)
            self._state["epoch_history"] = list(self._epoch_history)
            self._state["recent_captures"] = list(self._recent_captures)
            self._state["peers"] = list(self._peers_snapshot)
            self._state["updated_at"] = now
            snapshot = dict(self._state)
        try:
            atomic_write_json(get_state_path(), snapshot)
        except Exception as exc:
            logging.debug("EmberJackBridge flush failed: %s", exc)

    def _heartbeat_loop(self) -> None:
        while not self._stop_evt.wait(1.0):
            try:
                cpu = int(round(pwnagotchi.cpu_load("ej_bridge") * 100))
            except Exception:
                cpu = 0
            try:
                mem = int(round(pwnagotchi.mem_usage() * 100))
            except Exception:
                mem = 0
            try:
                temp = int(pwnagotchi.temperature(celsius=True))
            except Exception:
                temp = 0
            with self._lock:
                self._state["vitals"] = {"cpu_pct": cpu, "mem_pct": mem, "temp_c": temp}
                if self._agent is not None:
                    self._state["mode"] = "MANU" if getattr(self._agent, "mode", "auto") == "manual" else "AUTO"
                    self._sync_config_fields(self._agent.config())
            self.flush(force=True)

    def _control_socket_loop(self) -> None:
        srv = self._sock_server
        if srv is None:
            return
        while not self._stop_evt.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(3.0)
            try:
                raw = b""
                while b"\n" not in raw and len(raw) < 65536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                req = json.loads(raw.decode("utf-8", errors="replace").strip() or "{}")
                resp = self.handle_command(req)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            try:
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except Exception:
                pass

    def handle_command(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd") or "").strip().lower()
        if cmd == "ping":
            return {"ok": True, "pid": os.getpid(), "phase": self._state.get("phase")}
        if cmd == "status":
            with self._lock:
                return {"ok": True, "state": dict(self._state)}

        if self._supervisor_hook is not None:
            res = self._supervisor_hook(cmd, req)
            if isinstance(res, dict) and res.get("handled"):
                self.flush(force=True)
                return res

        with self._lock:
            agent = self._agent
            cfg = agent.config() if agent is not None else pwnagotchi.config

            if cmd == "set_personality" and isinstance(cfg, dict):
                pers = cfg.setdefault("personality", {})
                if "deauth" in req:
                    pers["deauth"] = bool(req["deauth"])
                if "associate" in req:
                    pers["associate"] = bool(req["associate"])
                if "advertise" in req:
                    pers["advertise"] = bool(req["advertise"])
                if "channels" in req and isinstance(req["channels"], list):
                    pers["channels"] = [int(c) for c in req["channels"] if str(c).isdigit()]
                self._persist_live_config(cfg)
                self._sync_config_fields(cfg)
                self.flush(force=True)
                return {"ok": True, "personality": dict(pers)}

            if cmd == "update_whitelist" and isinstance(cfg, dict):
                wl = [str(x) for x in (cfg.setdefault("main", {}).get("whitelist") or [])]
                action = str(req.get("action") or "add").lower()
                item = str(req.get("item") or "").strip()
                if action == "add" and item and item not in wl:
                    wl.append(item)
                elif action == "remove" and item:
                    wl = [x for x in wl if x.lower() != item.lower()]
                elif action == "set" and isinstance(req.get("items"), list):
                    wl = [str(x).strip() for x in req["items"] if str(x).strip()]
                cfg["main"]["whitelist"] = wl
                self._persist_live_config(cfg)
                self._sync_config_fields(cfg)
                self.flush(force=True)
                return {"ok": True, "whitelist": wl}

            if cmd == "set_name" and isinstance(cfg, dict):
                new_name = str(req.get("name") or "").strip()
                if new_name:
                    pwnagotchi.set_name(new_name)
                    cfg.setdefault("main", {})["name"] = pwnagotchi.name()
                    if self._ui is not None:
                        try:
                            self._ui.set("name", f"{pwnagotchi.name()}>")
                        except Exception:
                            pass
                    self._persist_live_config(cfg)
                    self._sync_config_fields(cfg)
                    self.flush(force=True)
                    return {"ok": True, "name": pwnagotchi.name()}
                return {"ok": False, "error": "Invalid name"}

        return {"ok": False, "error": f"Unsupported command: {cmd}"}

    @staticmethod
    def _persist_live_config(cfg: dict) -> None:
        cfg_file = os.environ.get("PWNAGOTCHI_CONFIG_FILE", "")
        if cfg_file:
            try:
                pwn_utils.save_config(cfg, cfg_file)
            except Exception as exc:
                logging.warning("Could not persist live config to %s: %s", cfg_file, exc)

    # ------------------------------------------------------------------
    # Pwnagotchi Plugin Callbacks
    # ------------------------------------------------------------------

    def on_loaded(self):
        self._start_background_workers()
        self.flush(force=True)

    def on_ui_setup(self, ui):
        with self._lock:
            self._ui = ui
        ui.on_render(self._on_canvas_rendered)

    def _on_canvas_rendered(self, _canvas):
        if self._ui is not None:
            self._pull_ui_state(self._ui)
            self.flush(force=False)

    def _pull_ui_state(self, ui) -> None:
        with self._lock:
            try:
                face_val = str(ui.get("face") or self._state["face"])
                status_val = str(ui.get("status") or self._state["status_text"])
                ch_val = str(ui.get("channel") or self._state["channel"]).strip()
                mode_val = str(ui.get("mode") or self._state["mode"]).strip()
                name_val = str(ui.get("name") or "").rstrip("█ >").strip()
                self._state["face"] = face_val
                self._state["status_text"] = status_val
                self._state["channel"] = ch_val or "-"
                if mode_val in ("AUTO", "MANU"):
                    self._state["mode"] = mode_val
                if name_val:
                    self._state["name"] = name_val
                self._state["mood"] = infer_mood_from_face(face_val, phase=self._state.get("phase", "ready"))
            except Exception:
                pass

    def on_ui_update(self, ui):
        self._pull_ui_state(ui)
        self.flush(force=False)

    def on_ready(self, agent):
        with self._lock:
            self._agent = agent
            self._state["phase"] = "ready"
            self._sync_config_fields(agent.config())
            try:
                self._state["fingerprint"] = agent.fingerprint()
            except Exception:
                pass
        self.flush(force=True)

    def on_channel_hop(self, agent, channel):
        with self._lock:
            self._state["channel"] = str(channel)
            self._state["phase"] = "hunting"
        self.flush(force=False)

    def on_unfiltered_ap_list(self, agent, aps):
        self._ingest_aps(aps or [])

    def on_wifi_update(self, agent, aps):
        if aps:
            self._ingest_aps(aps)

    def _ingest_aps(self, aps: list) -> None:
        cleaned = []
        ch_hist: Dict[str, int] = {}
        total_clients = 0
        with self._lock:
            pwnd_set = set(self._pwnd_bssids)

        for ap in aps:
            if not isinstance(ap, dict):
                continue
            bssid = str(ap.get("mac") or "").upper()
            ssid = str(ap.get("hostname") or "").strip()
            if not ssid or ssid == "<hidden>":
                ssid = "<Hidden SSID>"
            ch = int(ap.get("channel") or 0)
            rssi = int(ap.get("rssi") or -100)
            enc = str(ap.get("encryption") or "OPEN").upper()
            clients = ap.get("clients") or []
            n_cli = len(clients) if isinstance(clients, list) else 0
            total_clients += n_cli
            if ch > 0:
                ch_hist[str(ch)] = ch_hist.get(str(ch), 0) + 1
            cleaned.append({
                "ssid": ssid[:32],
                "bssid": bssid,
                "channel": ch,
                "rssi": rssi,
                "encryption": enc[:12],
                "vendor": str(ap.get("vendor") or "")[:18],
                "clients": n_cli,
                "pwnd": bssid.lower() in pwnd_set,
            })

        cleaned.sort(key=lambda x: x["rssi"], reverse=True)
        with self._lock:
            self._aps_snapshot = cleaned[:64]
            self._channel_counts = ch_hist
            self._state["total_aps"] = len(cleaned)
            self._state["total_clients"] = total_clients
            cur_ch = str(self._state.get("channel") or "")
            if cur_ch.isdigit():
                self._state["aps_on_channel"] = ch_hist.get(cur_ch, 0)
            else:
                self._state["aps_on_channel"] = len(cleaned)
        self.flush(force=False)

    def on_association(self, agent, ap):
        with self._lock:
            self._state["session_assocs"] = int(self._state.get("session_assocs", 0)) + 1
            self._state["phase"] = "hunting"
        self.flush(force=False)

    def on_deauthentication(self, agent, ap, sta):
        with self._lock:
            self._state["session_deauths"] = int(self._state.get("session_deauths", 0)) + 1
            self._state["phase"] = "hunting"
        self.flush(force=False)

    def on_handshake(self, agent, filename, ap, client):
        if isinstance(ap, dict):
            ssid = str(ap.get("hostname") or ap.get("mac") or "Unknown")
            bssid = str(ap.get("mac") or "").upper()
            ch = int(ap.get("channel") or 0)
            rssi = int(ap.get("rssi") or 0)
        else:
            ssid = str(ap or "Unknown")
            bssid = str(ap or "").upper()
            ch = 0
            rssi = 0
        sta_mac = str(client.get("mac") if isinstance(client, dict) else (client or "")).upper()

        now = time.time()
        with self._lock:
            if bssid:
                self._pwnd_bssids.add(bssid.lower())
            self._recent_captures.appendleft({
                "ts": now,
                "time_str": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
                "ssid": ssid[:32],
                "bssid": bssid,
                "station": sta_mac,
                "channel": ch,
                "rssi": rssi,
                "file": os.path.basename(str(filename or "")),
                "path": str(filename or ""),
            })
            self._state["session_handshakes"] = len(getattr(agent, "_handshakes", {}) or {}) or (
                int(self._state.get("session_handshakes", 0)) + 1
            )
            self._state["last_pwnd"] = ssid[:28]
            self._state["last_capture_ts"] = now
            hs_dir = agent.config().get("bettercap", {}).get("handshakes", "")
            if hs_dir and os.path.isdir(hs_dir):
                try:
                    self._state["total_handshakes"] = int(pwn_utils.total_unique_handshakes(hs_dir))
                except Exception:
                    pass
        self.flush(force=True)

    def on_epoch(self, agent, epoch, epoch_data):
        d = epoch_data if isinstance(epoch_data, dict) else {}
        reward = round(float(d.get("reward", 0.0) or 0.0), 3)
        deauths = int(d.get("num_deauths", 0) or 0)
        assocs = int(d.get("num_assocs", 0) or 0)
        shakes = int(d.get("num_shakes", 0) or 0)
        hops = int(d.get("num_hops", 0) or 0)
        blind = int(d.get("blind_for", 0) or 0)
        with self._lock:
            self._epoch_history.append({
                "epoch": int(epoch),
                "reward": reward,
                "deauths": deauths,
                "assocs": assocs,
                "handshakes": shakes,
                "hops": hops,
                "activity": deauths + assocs + shakes * 3 + max(1, hops // 3),
            })
            rewards = [e["reward"] for e in self._epoch_history]
            self._state["epoch"] = int(epoch) + 1
            self._state["last_reward"] = reward
            self._state["avg_reward"] = round(sum(rewards) / max(1, len(rewards)), 3)
            self._state["blind_epochs"] = blind
        self.flush(force=True)

    def on_peer_detected(self, agent, peer):
        self._refresh_peers(agent)

    def on_peer_lost(self, agent, peer):
        self._refresh_peers(agent)

    def _refresh_peers(self, agent) -> None:
        peers_map = getattr(agent, "_peers", {}) or {}
        items = []
        for ident, p in peers_map.items():
            try:
                items.append({
                    "identity": str(ident)[:16],
                    "name": str(p.name())[:24],
                    "face": str(p.face()),
                    "rssi": int(getattr(p, "rssi", -90)),
                    "pwnd_run": int(p.pwnd_run()),
                    "pwnd_total": int(p.pwnd_total()),
                    "encounters": int(getattr(p, "encounters", 1)),
                })
            except Exception:
                continue
        items.sort(key=lambda x: x["rssi"], reverse=True)
        with self._lock:
            self._peers_snapshot = items[:16]
        self.flush(force=True)
