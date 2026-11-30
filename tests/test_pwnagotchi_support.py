#!/usr/bin/env python3
"""Unit and integration tests for EmberJack Pwnagotchi support & Obsidian Ember UI."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

EMBERJACK_ROOT = Path(__file__).resolve().parents[1]
VENDOR_PWN = EMBERJACK_ROOT / "vendor" / "pwnagotchi"

for p in (str(EMBERJACK_ROOT), str(VENDOR_PWN)):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ["RJ_HDMI_NO_AUTOHOST"] = "1"
os.environ["RJ_NO_EVDEV_AUTOSTART"] = "1"
os.environ["RJ_DISPLAY_TYPE"] = "HDMI"
os.environ["RJ_HDMI_RES"] = "640x360"
os.environ["RJ_BASE_DIR"] = str(EMBERJACK_ROOT)
os.environ["RJ_ALLOW_NONROOT"] = "1"
os.environ["RJ_FAST_BOOT"] = "1"
os.environ["EMBERJACK_MANAGED"] = "1"


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestVendoredPwnagotchiCompat(unittest.TestCase):
    def test_host_safety_set_name_and_lifecycle_hooks(self):
        import pwnagotchi

        os.environ["EMBERJACK_MANAGED"] = "1"
        events = []
        pwnagotchi.register_lifecycle_callbacks(
            on_restart=lambda m, b: events.append(("restart", m, b)),
            on_shutdown=lambda r: events.append(("shutdown", r)),
        )

        with mock.patch("builtins.open", side_effect=AssertionError("Must never open /etc/hostname!")):
            pwnagotchi.set_name("ember_unit-01")
        self.assertEqual(pwnagotchi.name(), "ember_unit-01")

        pwnagotchi.restart("MANU", restart_bettercap=False)
        pwnagotchi.shutdown()
        pwnagotchi.reboot()
        self.assertEqual(
            events,
            [("restart", "MANU", False), ("shutdown", "shutdown"), ("shutdown", "reboot")],
        )

    def test_pillow10_dummydisplay_and_fonts_init(self):
        from pwnagotchi.ui import fonts as pwn_fonts
        from pwnagotchi.ui.hw.dummydisplay import DummyDisplay

        cfg = {
            "ui": {
                "font": {"name": "DejaVuSansMono", "size_offset": 0},
                "display": {"enabled": False, "type": "dummydisplay", "rotation": 0},
            }
        }
        pwn_fonts.init(cfg)
        dd = DummyDisplay(cfg)
        layout = dd.layout()
        self.assertEqual(layout["width"], 480)
        self.assertEqual(layout["height"], 720)
        self.assertGreater(layout["status"]["max"], 10)

    def test_pure_python_rsa_keypair_without_pwngrid(self):
        try:
            import Crypto  # noqa: F401
        except ImportError:
            self.skipTest("pycryptodome not installed in test interpreter")

        from pwnagotchi.identity import KeyPair

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("shutil.which", return_value=None):
                kp = KeyPair(path=td, view=None)
            self.assertTrue(os.path.isfile(os.path.join(td, "id_rsa")))
            self.assertTrue(os.path.isfile(os.path.join(td, "id_rsa.pub")))
            self.assertEqual(len(kp.fingerprint), 64)
            sig, sig_b64 = kp.sign("emberjack-test")
            self.assertTrue(len(sig) > 0 and len(sig_b64) > 0)


class TestMonitorControlScript(unittest.TestCase):
    def _setup_mock_env(self, tmp: Path, iface: str = "wlan1", allow_virtual_vif: bool = True):
        mock_bin = tmp / "bin"
        sysnet = tmp / "sysnet"
        mock_bin.mkdir()
        (sysnet / iface / "phy80211").mkdir(parents=True)
        (sysnet / iface / "phy80211" / "name").write_text("phy1\n", encoding="utf-8")
        (sysnet / iface / "type").write_text("1\n", encoding="utf-8")
        log_file = tmp / "calls.log"
        log_file.write_text("", encoding="utf-8")

        bash_bin = shutil.which("bash") or "/bin/bash"

        _write_exec(
            mock_bin / "rfkill",
            f"#!{bash_bin}\necho \"rfkill $*\" >> \"{log_file}\"\nexit 0\n",
        )
        _write_exec(
            mock_bin / "nmcli",
            f"#!{bash_bin}\n"
            f'echo "nmcli $*" >> "{log_file}"\n'
            f'if [[ "$1" == "-g" ]]; then echo "100 (connected)"; exit 0; fi\n'
            f"exit 0\n",
        )
        _write_exec(
            mock_bin / "ip",
            f"#!{bash_bin}\necho \"ip $*\" >> \"{log_file}\"\nexit 0\n",
        )
        _write_exec(
            mock_bin / "iw",
            f"#!{bash_bin}\n"
            f'echo "iw $*" >> "{log_file}"\n'
            f'if [[ "$1" == "phy" && "$3" == "interface" && "$4" == "add" ]]; then\n'
            f"  if [[ {1 if allow_virtual_vif else 0} -eq 1 ]]; then\n"
            f'    mkdir -p "{sysnet}/$5"\n'
            f'    echo "803" > "{sysnet}/$5/type"\n'
            f"    exit 0\n"
            f"  else\n"
            f"    exit 95\n"
            f"  fi\n"
            f"fi\n"
            f'if [[ "$1" == "dev" && "$3" == "del" ]]; then\n'
            f'  rm -rf "{sysnet}/$2"\n'
            f"  exit 0\n"
            f"fi\n"
            f'if [[ "$1" == "dev" && "$3" == "set" && "$4" == "type" && "$5" == "monitor" ]]; then\n'
            f'  echo "803" > "{sysnet}/$2/type"\n'
            f"  exit 0\n"
            f"fi\n"
            f'if [[ "$1" == "dev" && "$3" == "set" && "$4" == "type" && "$5" == "managed" ]]; then\n'
            f'  echo "1" > "{sysnet}/$2/type"\n'
            f"  exit 0\n"
            f"fi\n"
            f"exit 0\n",
        )

        env = os.environ.copy()
        env["PATH"] = f"{mock_bin}:{env.get('PATH', '')}"
        env["PWN_SYSNET_DIR"] = str(sysnet)
        env["PWN_IFSTATE_FILE"] = str(tmp / "ifstate.json")
        return env, log_file, sysnet

    def test_virtual_vif_start_and_stop_restores_nm(self):
        script = EMBERJACK_ROOT / "scripts" / "pwn_monctl.sh"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env, log_file, sysnet = self._setup_mock_env(tmp, iface="wlan1", allow_virtual_vif=True)

            res = subprocess.run(["bash", str(script), "start", "wlan1"], env=env, capture_output=True, text=True, check=True)
            self.assertIn("MON_IFACE=wlan1mon", res.stdout)
            self.assertIn("MODE=virtual", res.stdout)
            self.assertTrue((sysnet / "wlan1mon").exists())

            st_res = subprocess.run(["bash", str(script), "status"], env=env, capture_output=True, text=True, check=True)
            self.assertIn("ACTIVE=1", st_res.stdout)

            subprocess.run(["bash", str(script), "stop"], env=env, capture_output=True, text=True, check=True)
            self.assertFalse((sysnet / "wlan1mon").exists())
            calls = log_file.read_text(encoding="utf-8")
            self.assertIn("nmcli device set wlan1 managed no", calls)
            self.assertIn("nmcli device set wlan1 managed yes", calls)

    def test_direct_monitor_fallback_and_long_wlx_name(self):
        script = EMBERJACK_ROOT / "scripts" / "pwn_monctl.sh"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            long_if = "wlx00c0ca123456"
            env, log_file, sysnet = self._setup_mock_env(tmp, iface=long_if, allow_virtual_vif=False)

            res = subprocess.run(["bash", str(script), "start", long_if], env=env, capture_output=True, text=True, check=True)
            self.assertIn(f"MON_IFACE={long_if}", res.stdout)
            self.assertIn("MODE=direct", res.stdout)
            calls = log_file.read_text(encoding="utf-8")
            # Attempted virtual interface name must be <= 15 chars (wlx00c0ca123mon)
            self.assertIn("interface add wlx00c0ca123mon type monitor", calls)
            self.assertIn(f"iw dev {long_if} set type monitor", calls)

            subprocess.run(["bash", str(script), "stop"], env=env, capture_output=True, text=True, check=True)
            self.assertEqual((sysnet / long_if / "type").read_text(encoding="utf-8").strip(), "1")


class TestControllerAndBridgeIPC(unittest.TestCase):
    def test_settings_roundtrip_loot_parsing_and_bridge_socket(self):
        import rj_pwnagotchi as ctl
        import emberjack_bridge as eb

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state_path = base / "state.json"
            sock_path = base / "ctrl.sock"
            with mock.patch.dict(os.environ, {"PWN_STATE_PATH": str(state_path), "PWN_CONTROL_SOCK": str(sock_path)}):
                cfg = ctl.load_user_settings(base)
                cfg["name"] = "cyberfox"
                cfg["selected_iface"] = "wlan1"
                cfg["deauth"] = False
                cfg["whitelist"] = ["MyHomeWiFi", "AA:BB:CC:DD:EE:FF"]
                cfg["plugins"]["memtemp"] = True
                ctl.save_user_settings(cfg, base)

                loaded = ctl.load_user_settings(base)
                self.assertEqual(loaded["name"], "cyberfox")
                self.assertEqual(loaded["selected_iface"], "wlan1")
                self.assertFalse(loaded["deauth"])
                self.assertIn("MyHomeWiFi", loaded["whitelist"])
                self.assertTrue(loaded["plugins"]["memtemp"])

                # Handshake filename parsing & listing
                hs_dir = ctl.get_paths(base)["handshakes_dir"]
                (hs_dir / "CorpLab_001122334455.pcapng").write_bytes(b"\x0a\x0d\x0d\x0a" * 64)
                loot = ctl.list_captured_handshakes(base)
                self.assertEqual(len(loot), 1)
                self.assertEqual(loot[0]["ssid"], "CorpLab")
                self.assertEqual(loot[0]["bssid"], "00:11:22:33:44:55")
                self.assertEqual(loot[0]["format"], "PCAPNG")

                # Live Bridge IPC socket roundtrip
                bridge = eb.EmberJackBridge()
                fake_cfg = {"main": {"name": "cyberfox", "iface": "wlan1mon", "whitelist": []}, "personality": {"deauth": True, "associate": True}}
                fake_agent = mock.MagicMock()
                fake_agent.config.return_value = fake_cfg
                fake_agent.fingerprint.return_value = "deadbeef" * 8
                bridge.attach_supervisor(agent=fake_agent)
                try:
                    deadline = time.monotonic() + 2.0
                    while not sock_path.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    ok, ping = ctl.send_control_command("ping", base_dir=base)
                    self.assertTrue(ok)
                    self.assertIn("pid", ping)

                    ok2, wl_resp = ctl.send_control_command("update_whitelist", base_dir=base, action="add", item="OfficeNet")
                    self.assertTrue(ok2)
                    self.assertIn("OfficeNet", wl_resp["whitelist"])
                finally:
                    bridge.shutdown_bridge("Test complete")


class TestObsidianEmberPwnagotchiUI(unittest.TestCase):
    def test_render_all_tabs_resolutions_moods_and_overlays(self):
        from payloads.wifi import pwnagotchi as pwn_ui
        import rj_pwnagotchi as ctl

        sample_state = {
            "running": True,
            "phase": "hunting",
            "name": "emberpwn",
            "mode": "AUTO",
            "face": "(⌐■_■)",
            "mood": "cool",
            "status_text": "Sniffing EAPOL frames on channel 6 — 3 clients active!",
            "phy_iface": "wlan1",
            "mon_iface": "wlan1mon",
            "channel": "6",
            "aps_on_channel": 4,
            "total_aps": 19,
            "total_clients": 27,
            "session_handshakes": 3,
            "total_handshakes": 14,
            "last_pwnd": "AcmeGuest",
            "last_capture_ts": time.time() - 2.0,
            "uptime_str": "01:18:42",
            "epoch": 23,
            "last_reward": 0.68,
            "deauth_enabled": True,
            "associate_enabled": True,
            "fingerprint": "9f86d081884c7d659a2feaa0c55ad015",
            "whitelist": ["HomeWiFi"],
            "aps": [
                {"ssid": "AcmeGuest", "bssid": "AA:11:22:33:44:55", "channel": 6, "rssi": -52, "encryption": "WPA2", "clients": 5, "pwnd": True},
                {"ssid": "HomeWiFi", "bssid": "BB:11:22:33:44:66", "channel": 1, "rssi": -61, "encryption": "WPA2", "clients": 3, "pwnd": False},
                {"ssid": "<Hidden SSID>", "bssid": "CC:11:22:33:44:77", "channel": 11, "rssi": -78, "encryption": "WPA3", "clients": 1, "pwnd": False},
            ],
            "channel_counts": {"1": 5, "6": 8, "11": 6},
            "epoch_history": [{"epoch": i, "reward": 0.2 * (i % 4), "activity": (i * 3) % 11 + 1} for i in range(12)],
            "peers": [{"name": "ghostpwn", "face": "(◕‿‿◕)", "rssi": -64, "pwnd_run": 2, "pwnd_total": 31}],
            "vitals": {"cpu_pct": 18, "mem_pct": 41, "temp_c": 47},
        }
        settings = ctl._default_settings_dict(ctl.get_paths())
        settings["whitelist"] = ["HomeWiFi"]
        env_info = {
            "ready": True,
            "venv_present": True,
            "pwn_import_ok": True,
            "bettercap_bin": "/usr/bin/bettercap",
            "iw_bin": "/usr/sbin/iw",
            "hcx_bin": "/usr/bin/hcxpcapngtool",
            "pwngrid_bin": "",
            "wifi_adapters": [{"name": "wlan1", "is_onboard": False, "supports_monitor": True, "ip": ""}],
            "summary": "Ready (1 Wi-Fi adapter)",
        }
        handshakes = [
            {"name": "AcmeGuest_aa1122334455.pcapng", "path": "/tmp/a.pcapng", "ssid": "AcmeGuest", "bssid": "AA:11:22:33:44:55", "format": "PCAPNG", "size_label": "14 KB", "time_str": "11-29 21:40"},
        ]
        logs = [
            "[2026-11-29 21:40:01] [INFO] [epoch 22] duration=00:00:34 shakes=1 reward=0.68",
            "[2026-11-29 21:40:12] [WARNING] deauthing DE:AD:BE:EF:00:01 from AcmeGuest",
            "[2026-11-29 21:40:15] [WARNING] !!! captured new handshake on channel 6 !!!",
        ]

        for w, h in ((640, 360), (320, 170), (240, 240), (128, 128)):
            fonts = pwn_ui.load_ui_fonts(w, h)
            for tab_i in range(len(pwn_ui.TABS)):
                img = pwn_ui.render_pwnagotchi_frame(
                    w, h, tab_i, sample_state, settings, env_info, handshakes, logs,
                    anim_tick=1.25, toast="Test toast", fonts=fonts,
                )
                self.assertEqual(img.size, (w, h))
                self.assertEqual(img.mode, "RGB")
                # Ensure frame actually rendered UI content beyond flat background
                raw = img.tobytes()
                sample_rgb = {(raw[idx], raw[idx + 1], raw[idx + 2]) for idx in range(0, len(raw), max(3, (len(raw) // 600) * 3))}
                self.assertGreater(len(sample_rgb), 4)

        # Verify all mood expressions & modal overlays render cleanly
        fonts_hdmi = pwn_ui.load_ui_fonts(640, 360)
        for mood in ("excited", "happy", "cool", "intense", "recon", "awake", "bored", "sad", "angry", "sleep", "broken", "friend"):
            st_m = dict(sample_state, mood=mood, last_capture_ts=0.0)
            img_m = pwn_ui.render_pwnagotchi_frame(640, 360, 0, st_m, settings, env_info, handshakes, logs, anim_tick=4.48, fonts=fonts_hdmi)
            self.assertEqual(img_m.size, (640, 360))

        for ov in (
            {"type": "text_input", "title": "Rename Pwnagotchi", "prompt": "Enter name:", "value": "emberpwn"},
            {"type": "list_picker", "title": "Select Adapter", "items": ["wlan1 (USB · MON)"], "values": ["wlan1"], "cursor": 0},
            {"type": "preflight", "title": "Preflight", "lines": ["Status: Ready", "bettercap: OK"]},
        ):
            img_ov = pwn_ui.render_pwnagotchi_frame(640, 360, 3, sample_state, settings, env_info, handshakes, logs, overlay=ov, fonts=fonts_hdmi)
            self.assertEqual(img_ov.size, (640, 360))


class TestMenuAndCatalogRegistration(unittest.TestCase):
    def test_catalog_and_menu_icons_contain_pwnagotchi_and_raspygotchi_lite(self):
        import rj_tool_catalog as cat

        wifi_tools = {entry["id"]: entry for entry in cat.TOOL_CATALOG["wifi"]}
        self.assertIn("pwnagotchi", wifi_tools)
        self.assertIn("raspygotchi", wifi_tools)
        self.assertEqual(wifi_tools["pwnagotchi"]["title"], "Pwnagotchi")
        self.assertEqual(wifi_tools["raspygotchi"]["title"], "Raspygotchi (Lite)")

        icons = json.loads((EMBERJACK_ROOT / "menu_icons.json").read_text(encoding="utf-8"))
        self.assertIn(" Pwnagotchi", icons["main_menu"])


if __name__ == "__main__":
    unittest.main()
