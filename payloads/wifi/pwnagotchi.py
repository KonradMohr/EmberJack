#!/usr/bin/env python3
"""
EmberJack Payload -- Pwnagotchi (Native Obsidian Ember Companion UI)
====================================================================
Full-featured, non-ePaper graphical cockpit and background daemon controller
for the vendored jayofelony/pwnagotchi + bettercap stack.

Designed natively in EmberJack's Obsidian Ember palette across HDMI monitors
(640x360+), M5Stack CardputerZero (320x170), 240x240, and 128x128 displays,
and mirrored automatically to the WebUI screen stream.

Controls:
  TAB / KEY2 / 1-6    Switch Tabs (LIVE / RADAR / LOOT / CTRL / CFG / LOGS)
  UP / DOWN           Navigate items or scroll radar/loot/logs
  LEFT / RIGHT        Cycle options / log sources (or switch tabs on 128px)
  ENTER / OK          Start/Toggle mode on LIVE, or activate selected item
  D / KEY1            Quick-toggle Deauth (LIVE), Channel Lock (RADAR), Refresh
  A                   Quick-toggle Association frames
  I                   Select Wi-Fi Monitor Adapter
  X                   Stop Pwnagotchi & restore NetworkManager Wi-Fi
  ESC / KEY3          Exit UI (Pwnagotchi continues running in background)
"""

import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

_RJ_BASE_DIR = os.environ.get("RJ_BASE_DIR") or os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
)
if _RJ_BASE_DIR not in sys.path:
    sys.path.insert(0, _RJ_BASE_DIR)

try:
    import RPi.GPIO as GPIO
except Exception:
    import gpio_shim as GPIO

import LCD_1in44
from PIL import Image, ImageDraw
import rj_env
import rj_pwnagotchi as pwn_ctl
import rj_theme
from payloads._input_helper import (
    close_remote_text_session,
    flush_input,
    format_footer_hint,
    is_action,
    is_back,
    is_confirm,
    open_remote_text_session,
    poll_ui_input,
    text_input_mode,
)

PINS = {
    "UP": 6,
    "DOWN": 19,
    "LEFT": 5,
    "RIGHT": 26,
    "OK": 13,
    "KEY1": 21,
    "KEY2": 20,
    "KEY3": 16,
}

TABS: Tuple[Tuple[str, str], ...] = (
    ("live", "LIVE"),
    ("radar", "RADAR"),
    ("loot", "LOOT"),
    ("ctrl", "CTRL"),
    ("cfg", "CFG"),
    ("logs", "LOGS"),
)

LOG_SOURCES: Tuple[Tuple[str, str], ...] = (
    ("pwnagotchi", "PWNAGOTCHI"),
    ("bettercap", "BETTERCAP"),
    ("supervisor", "SUPERVISOR"),
)

MOOD_STYLE: Dict[str, Tuple[str, str]] = {
    "excited": ("EXCITED", "ok"),
    "happy": ("HAPPY", "ok"),
    "cool": ("COOL", "accent_bright"),
    "intense": ("HUNTING", "accent"),
    "smart": ("SMART", "accent_bright"),
    "friend": ("PEER", "ok"),
    "recon": ("RECON", "warn"),
    "awake": ("AWAKE", "accent"),
    "bored": ("BORED", "warn"),
    "lonely": ("LONELY", "info"),
    "sad": ("SAD", "text_muted"),
    "angry": ("ANGRY", "danger"),
    "sleep": ("SLEEPING", "text_dim"),
    "broken": ("ALERT", "danger"),
}


def load_ui_fonts(width: int, height: int) -> dict:
    f = rj_theme.load_app_fonts(width, height)
    large = f["large"]
    wide = f["wide"]
    mid = (not wide) and width >= 200
    f["mid"] = mid
    f["metric"] = rj_env.load_font(18 if large else (13 if wide else (12 if mid else 10)), bold=True)
    f["kaomoji"] = rj_env.load_font(14 if large else (11 if wide else 9), bold=True, mono=True)
    f["tiny"] = rj_env.load_font(9 if large else (8 if (wide or mid) else 7), bold=False, mono=True)
    return f


def _rssi_to_pct(rssi: int) -> int:
    return max(5, min(100, int((int(rssi) + 95) * 100 / 45)))


# ---------------------------------------------------------------------------
# Custom Anti-Aliased Vector Companion Avatar (Zero Missing Font Glyphs!)
# ---------------------------------------------------------------------------

def draw_companion_avatar(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    mood: str,
    accent_hex: str,
    anim_tick: float = 0.0,
    channel_str: str = "-",
) -> None:
    """Draw an expressive, resolution-adaptive Obsidian Ember Pwnagotchi avatar."""
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    w = max(24, x1 - x0)
    h = max(20, y1 - y0)
    cx = (x0 + x1) // 2
    cy = (y0 + y1) // 2

    # Subtle stage well + ambient corner brackets
    rj_theme.draw_card(
        d, (x0, y0, x1, y1),
        fill=ET["bg_well"], outline=ET["border_subtle"], radius=6 if w >= 120 else 4,
    )
    br = max(4, min(10, w // 14))
    for bx, by, sx, sy in ((x0 + 4, y0 + 4, 1, 1), (x1 - 4, y0 + 4, -1, 1), (x0 + 4, y1 - 4, 1, -1), (x1 - 4, y1 - 4, -1, -1)):
        d.line([(bx, by), (bx + sx * br, by)], fill=accent_hex, width=1)
        d.line([(bx, by), (bx, by + sy * br)], fill=accent_hex, width=1)

    # Gentle vertical idle bobbing
    bob = int(round(math.sin(anim_tick * 2.2) * (2 if h >= 70 else 1))) if mood != "sleep" else 0
    cy += bob

    eye_dx = max(10, int(min(w * 0.22, h * 0.36)))
    eye_r = max(4, int(min(w * 0.095, h * 0.19)))
    eye_y = cy - max(3, int(h * 0.08))
    mouth_y = cy + max(5, int(h * 0.16))
    mouth_w = max(6, int(eye_dx * 0.72))

    # Periodic natural blink
    blinking = (mood not in ("sleep", "broken", "cool", "happy", "excited")) and ((anim_tick % 4.6) > 4.42)
    look_offset = 0
    if mood == "recon" or channel_str == "*":
        look_offset = int(round(math.sin(anim_tick * 3.1) * max(2, eye_r // 2)))

    eye_col = ET["text_bright"]
    stroke_w = 3 if h >= 80 else 2

    # Eyes by mood
    for side in (-1, 1):
        ex = cx + side * eye_dx
        if mood == "sleep" or blinking:
            d.arc(
                (ex - eye_r, eye_y - eye_r // 2, ex + eye_r, eye_y + eye_r // 2 + 2),
                start=15, end=165, fill=ET["text_muted"] if mood == "sleep" else eye_col, width=stroke_w,
            )
        elif mood in ("happy", "excited"):
            d.arc(
                (ex - eye_r, eye_y - eye_r, ex + eye_r, eye_y + eye_r),
                start=195, end=345, fill=accent_hex if mood == "excited" else eye_col, width=stroke_w,
            )
        elif mood == "cool":
            # Sunglasses lenses + bridge
            gw, gh = int(eye_r * 1.35), max(4, int(eye_r * 0.95))
            d.rounded_rectangle(
                (ex - gw, eye_y - gh, ex + gw, eye_y + gh),
                radius=2, fill=ET["select_bg"], outline=accent_hex, width=stroke_w,
            )
            d.line([(ex - gw + 3, eye_y - gh + 2), (ex - gw + 3 + max(2, gw // 2), eye_y + gh - 2)], fill=ET["text_bright"], width=1)
            if side == 1:
                d.line([(cx - eye_dx + gw, eye_y - 1), (cx + eye_dx - gw, eye_y - 1)], fill=accent_hex, width=stroke_w)
        elif mood == "broken":
            r2 = max(3, int(eye_r * 0.8))
            d.line([(ex - r2, eye_y - r2), (ex + r2, eye_y + r2)], fill=ET["danger"], width=stroke_w)
            d.line([(ex - r2, eye_y + r2), (ex + r2, eye_y - r2)], fill=ET["danger"], width=stroke_w)
        elif mood == "friend":
            # Warm diamond/heart glow eyes
            pts = [(ex, eye_y - eye_r), (ex + eye_r, eye_y), (ex, eye_y + eye_r), (ex - eye_r, eye_y)]
            d.polygon(pts, fill=ET["ok"], outline=ET["text_bright"])
        else:
            # Crisp circular eyes + tracking pupil + highlight glint
            d.ellipse((ex - eye_r, eye_y - eye_r, ex + eye_r, eye_y + eye_r), fill=eye_col, outline=accent_hex, width=1)
            pr = max(2, int(eye_r * 0.48))
            px = ex + look_offset
            py = eye_y + (1 if mood in ("sad", "lonely", "bored") else 0)
            d.ellipse((px - pr, py - pr, px + pr, py + pr), fill=ET["bg_base"])
            gr = max(1, pr // 2)
            d.ellipse((px - pr // 2 - gr, py - pr // 2 - gr, px - pr // 2 + gr, py - pr // 2 + gr), fill=ET["text_bright"])

            if mood in ("angry", "intense"):
                # Determined angled brow
                by0 = eye_y - eye_r - (4 if side == -1 else 2)
                by1 = eye_y - eye_r - (1 if side == -1 else 4)
                if side == 1:
                    by0, by1 = eye_y - eye_r - 1, eye_y - eye_r - 4
                else:
                    by0, by1 = eye_y - eye_r - 4, eye_y - eye_r - 1
                d.line([(ex - eye_r, by0), (ex + eye_r, by1)], fill=accent_hex, width=stroke_w)
            elif mood == "bored":
                # Half-lidded flat top
                d.rectangle((ex - eye_r, eye_y - eye_r, ex + eye_r, eye_y - 1), fill=ET["bg_well"])
                d.line([(ex - eye_r, eye_y - 1), (ex + eye_r, eye_y - 1)], fill=ET["text_muted"], width=stroke_w)

    # Mouth expression
    if mood in ("happy", "excited", "friend", "cool", "awake", "smart"):
        d.arc(
            (cx - mouth_w, mouth_y - mouth_w // 2, cx + mouth_w, mouth_y + mouth_w // 2),
            start=15, end=165, fill=accent_hex if mood in ("excited", "cool") else eye_col, width=stroke_w,
        )
    elif mood in ("sad", "lonely", "angry", "broken"):
        d.arc(
            (cx - mouth_w, mouth_y - 2, cx + mouth_w, mouth_y + mouth_w),
            start=200, end=340, fill=ET["danger"] if mood in ("angry", "broken") else ET["text_muted"], width=stroke_w,
        )
    elif mood == "intense":
        mh = max(3, eye_r // 2)
        d.rounded_rectangle((cx - mouth_w // 2, mouth_y - mh // 2, cx + mouth_w // 2, mouth_y + mh), radius=2, outline=accent_hex, width=stroke_w)
    else:
        d.line([(cx - mouth_w // 2, mouth_y), (cx + mouth_w // 2, mouth_y)], fill=ET["text_muted"], width=stroke_w)

    # Floating sleep 'z Z'
    if mood == "sleep" and w >= 80:
        zx = cx + eye_dx + eye_r + 4
        zy = eye_y - eye_r - int((anim_tick * 4) % 6)
        f_z = rj_env.load_font(max(7, min(11, h // 7)), bold=True, mono=True)
        d.text((zx, zy), "zZ", font=f_z, fill=ET["text_dim"])


# ---------------------------------------------------------------------------
# Mini Charts: Channel Histogram & Epoch Sparkline
# ---------------------------------------------------------------------------

def _draw_channel_bars(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    channel_counts: Dict[str, int],
    active_ch: str,
    fonts: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    d.text((x0, y0), "2.4G CHANNELS", font=fonts["badge"], fill=ET["text_muted"])
    chart_y0 = y0 + 13
    chart_y1 = y1 - 11
    if chart_y1 <= chart_y0 + 6:
        return

    chs = list(range(1, 14))
    vals = [int(channel_counts.get(str(c), 0)) for c in chs]
    peak = max(1, max(vals) if vals else 1)
    avail_w = max(26, x1 - x0)
    step = avail_w / len(chs)
    bar_w = max(2, int(step) - 2)

    for idx, ch in enumerate(chs):
        bx = x0 + int(idx * step)
        cnt = vals[idx]
        bh = max(2 if cnt > 0 else 1, int((chart_y1 - chart_y0) * (cnt / peak)))
        is_cur = str(ch) == str(active_ch)
        col = ET["accent_bright"] if is_cur else (ET["accent"] if cnt > 0 else ET["border_subtle"])
        d.rectangle((bx, chart_y1 - bh, bx + bar_w, chart_y1), fill=col)
        if ch in (1, 6, 11, 13):
            d.text((bx, chart_y1 + 2), str(ch), font=fonts["tiny"], fill=ET["accent_bright"] if is_cur else ET["text_dim"])


def _draw_epoch_sparkline(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    epoch_history: List[dict],
    vitals: dict,
    fonts: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    d.text((x0, y0), "EPOCH ACTIVITY", font=fonts["badge"], fill=ET["text_muted"])
    vy = y1 - 11
    cpu = int(vitals.get("cpu_pct", 0))
    mem = int(vitals.get("mem_pct", 0))
    tmp = int(vitals.get("temp_c", 0))
    vital_txt = f"CPU {cpu}% · RAM {mem}%" + (f" · {tmp}C" if tmp > 0 else "")
    d.text((x0, vy), rj_theme.truncate_text(d, vital_txt, x1 - x0, fonts["tiny"]), font=fonts["tiny"], fill=ET["text_dim"])

    gy0 = y0 + 14
    gy1 = vy - 4
    if gy1 <= gy0 + 6 or x1 <= x0 + 12:
        return
    d.rectangle((x0, gy0, x1, gy1), fill=ET["bg_well"], outline=ET["border_subtle"])

    pts_src = [float(e.get("activity", 0)) for e in (epoch_history or [])[-20:]]
    if len(pts_src) < 2:
        pts_src = [0.0, 0.0]
    lo, hi = min(pts_src), max(max(pts_src), 1.0)
    span = max(1.0, hi - lo)
    pts = []
    for i, val in enumerate(pts_src):
        px = x0 + 2 + int((x1 - x0 - 4) * (i / max(1, len(pts_src) - 1)))
        py = gy1 - 2 - int((gy1 - gy0 - 4) * ((val - lo) / span))
        pts.append((px, py))
    if len(pts) >= 2:
        d.line(pts, fill=ET["ok"] if pts_src[-1] > 0 else ET["accent_dim"], width=2)


# ---------------------------------------------------------------------------
# Pure Frame Renderer (All Resolutions & All 6 Tabs)
# ---------------------------------------------------------------------------

def build_ctrl_items(state: dict, settings: dict, env_info: dict) -> List[Tuple[str, str, str, str]]:
    running = bool(state.get("running"))
    mode = str(state.get("mode") or "OFF")
    sel_if = settings.get("selected_iface") or state.get("phy_iface") or (
        env_info["wifi_adapters"][0]["name"] if env_info.get("wifi_adapters") else "none"
    )
    deauth_on = bool(state.get("deauth_enabled") if running else settings.get("deauth", True))
    assoc_on = bool(state.get("associate_enabled") if running else settings.get("associate", True))
    chs = state.get("channels_filter") if running else settings.get("channels", [])
    ready = bool(env_info.get("ready"))

    return [
        ("start_auto", "Start Pwnagotchi (AUTO)", "ACTIVE" if (running and mode == "AUTO") else "START", "ok" if (running and mode == "AUTO") else "accent"),
        ("start_manu", "Manual Mode (Passive)", "ACTIVE" if (running and mode == "MANU") else "MANU", "warn" if (running and mode == "MANU") else "muted"),
        ("stop", "Stop & Restore Wi-Fi", "STOP" if running else "IDLE", "danger" if running else "muted"),
        ("iface", "Monitor Wi-Fi Adapter", str(sel_if), "accent"),
        ("deauth", "Deauth Client Stations", "ON" if deauth_on else "OFF", "ok" if deauth_on else "muted"),
        ("assoc", "PMKID Association", "ON" if assoc_on else "OFF", "ok" if assoc_on else "muted"),
        ("channels", "Channel Band Scope", pwn_ctl.channel_preset_label(chs), "accent"),
        ("preflight", "Install / Check Dependencies", "READY" if ready else "SETUP", "ok" if ready else "warn"),
    ]


def build_cfg_items(settings: dict) -> List[Tuple[str, str, str, str]]:
    wl = settings.get("whitelist") or []
    adv = bool(settings.get("advertise", False))
    items: List[Tuple[str, str, str, str]] = [
        ("wl_active", "Whitelist Connected Wi-Fi", "PROTECT", "ok"),
        ("wl_add", "Add Whitelist SSID / MAC", "+ ADD", "accent"),
        ("wl_manage", "Manage Whitelist Entries", f"{len(wl)} SAVED", "accent" if wl else "muted"),
        ("rename", "Pwnagotchi Unit Name", str(settings.get("name") or "emberpwn"), "accent"),
        ("advertise", "Mesh Peer Advertising", "ON" if adv else "OFF", "ok" if adv else "muted"),
    ]
    plgs = settings.get("plugins") or {}
    for key, label, _desc in pwn_ctl.CURATED_PLUGINS:
        on = bool(plgs.get(key, False))
        items.append((f"plg:{key}", f"Plugin: {label}", "ON" if on else "OFF", "ok" if on else "muted"))
    return items


def render_pwnagotchi_frame(
    width: int,
    height: int,
    tab_idx: int,
    state: Dict[str, Any],
    settings: Dict[str, Any],
    env_info: Dict[str, Any],
    handshakes: List[Dict[str, Any]],
    log_lines: List[str],
    log_source_idx: int = 0,
    log_follow: bool = True,
    cursor: int = 0,
    scroll: int = 0,
    anim_tick: float = 0.0,
    toast: str = "",
    toast_kind: str = "info",
    overlay: Optional[Dict[str, Any]] = None,
    fonts: Optional[dict] = None,
) -> Image.Image:
    """Render a complete Obsidian Ember Pwnagotchi frame for any display resolution."""
    ET = rj_theme.EMBER_THEME
    f = fonts or load_ui_fonts(width, height)
    large = bool(f.get("large"))
    wide = bool(f.get("wide"))
    mid = bool(f.get("mid"))

    img = Image.new("RGB", (width, height), ET["bg_base"])
    d = ImageDraw.Draw(img)

    running = bool(state.get("running"))
    phase = str(state.get("phase") or ("ready" if running else "stopped"))
    mode = str(state.get("mode") or ("AUTO" if running else "OFF"))
    unit_name = str(state.get("name") or settings.get("name") or "emberpwn")
    mon_if = str(state.get("mon_iface") or settings.get("selected_iface") or "")
    ch_str = str(state.get("channel") or "-")
    uptime = str(state.get("uptime_str") or "00:00:00")

    # 1. Top App Header
    hdr_h = 28 if large else (22 if wide else (20 if mid else 16))
    d.rectangle((0, 0, width - 1, hdr_h - 1), fill=ET["bg_elevated"])
    d.rectangle((0, 0, 3 if large else 2, hdr_h - 1), fill=ET["accent"])
    d.line([(0, hdr_h - 1), (width - 1, hdr_h - 1)], fill=ET["border_subtle"], width=1)

    title_str = "PWNAGOTCHI" if (wide or mid) else "PWN"
    tb = rj_theme.measure_text(f["title"], title_str, d)
    tx = 9 if large else 5
    d.text((tx, (hdr_h - (tb[3] - tb[1])) // 2 - tb[1]), title_str, font=f["title"], fill=ET["accent_bright"])
    tx += (tb[2] - tb[0]) + (8 if large else 4)

    if wide:
        nw, _ = rj_theme.draw_pill(
            d, tx, max(2, (hdr_h - (16 if large else 13)) // 2),
            f"{unit_name}>", f["badge"],
            bg=ET["bg_surface"], fg=ET["text_primary"], outline=ET["border_subtle"],
            pad_x=5 if large else 3, pad_y=1, radius=3,
        )
        tx += nw + 6

    # Right header status pills
    rx = width - (8 if large else 4)
    mode_lbl = "START..." if phase == "starting" else ("ERR" if phase == "error" else (mode if running else "STOPPED"))
    if phase == "error":
        m_bg, m_fg, m_out = ET["danger_bg"], ET["danger"], ET["danger"]
    elif running and mode == "AUTO":
        m_bg, m_fg, m_out = ET["ok_bg"], ET["ok"], ET["ok"]
    elif running:
        m_bg, m_fg, m_out = ET["warn_bg"], ET["warn"], ET["warn"]
    else:
        m_bg, m_fg, m_out = ET["bg_well"], ET["text_muted"], ET["border_subtle"]

    mb = rj_theme.measure_text(f["badge"], mode_lbl, d)
    mw = (mb[2] - mb[0]) + (12 if large else 6)
    rj_theme.draw_pill(
        d, rx - mw, max(2, (hdr_h - (16 if large else 12)) // 2),
        mode_lbl, f["badge"], bg=m_bg, fg=m_fg, outline=m_out,
        pad_x=5 if large else 3, pad_y=1, radius=3,
    )
    rx -= mw + 6

    if wide and mon_if:
        if_lbl = f"{mon_if} CH:{ch_str}" if running else mon_if
        ib = rj_theme.measure_text(f["badge"], if_lbl, d)
        iw_px = (ib[2] - ib[0]) + 10
        if rx - iw_px > tx + 8:
            rj_theme.draw_pill(
                d, rx - iw_px, max(2, (hdr_h - (16 if large else 12)) // 2),
                if_lbl, f["badge"], bg=ET["select_bg"], fg=ET["accent_bright"], outline=ET["border_accent"],
                pad_x=4, pad_y=1, radius=3,
            )
            rx -= iw_px + 6

    if large and running and rx - tx > 64:
        ub = rj_theme.measure_text(f["sub"], uptime, d)
        d.text((rx - (ub[2] - ub[0]), (hdr_h - (ub[3] - ub[1])) // 2 - ub[1]), uptime, font=f["sub"], fill=ET["text_muted"])

    # 2. Tab Strip
    tab_h = 22 if large else (17 if wide else (15 if mid else 13))
    ty0 = hdr_h
    d.rectangle((0, ty0, width - 1, ty0 + tab_h - 1), fill=ET["bg_surface"])
    d.line([(0, ty0 + tab_h - 1), (width - 1, ty0 + tab_h - 1)], fill=ET["border_subtle"], width=1)

    tab_idx = max(0, min(len(TABS) - 1, int(tab_idx)))
    tab_w = width / len(TABS)
    for i, (_tkey, tlbl) in enumerate(TABS):
        tx0 = int(i * tab_w)
        tx1 = int((i + 1) * tab_w) - 1
        active = i == tab_idx
        if active:
            d.rectangle((tx0, ty0, tx1, ty0 + tab_h - 2), fill=ET["select_bg"])
            d.rectangle((tx0, ty0 + tab_h - 3, tx1, ty0 + tab_h - 1), fill=ET["accent_bright"])
        short_lbl = tlbl if (wide or mid) else tlbl[:3]
        lb = rj_theme.measure_text(f["badge"], short_lbl, d)
        d.text(
            (tx0 + ((tx1 - tx0) - (lb[2] - lb[0])) // 2, ty0 + (tab_h - (lb[3] - lb[1])) // 2 - lb[1]),
            short_lbl, font=f["badge"], fill=ET["accent_bright"] if active else ET["text_muted"],
        )

    # 3. Footer Hint Bar
    tab_key = TABS[tab_idx][0]
    hint_map = {
        "live": (
            "OK:Run K1:Deauth K2:Tab",
            "OK:Run/Mode K1:Deauth K2:Tab",
            "Enter:Run/Mode D:Deauth Tab:View Esc:Bg",
            "Enter:Start/Mode  D:Deauth  A:Assoc  I:Adapter  X:Stop  Tab:Views  Esc:Back",
        ),
        "radar": (
            "OK:WL K1:Ch K2:Tab",
            "OK:Whitelist K1:LockCh K2:Tab",
            "Enter:Whitelist C:LockCh Tab:View",
            "Up/Down:Select AP  Enter:Toggle Whitelist  C:Lock/Clear Channel  Tab:Views",
        ),
        "loot": (
            "OK:Info K2:Tab K3:Bk",
            "OK:Inspect K1:Crack K2:Tab",
            "Enter:Details C:Crack Tab:View",
            "Up/Down:Select Capture  Enter:Inspect  C:Open WPA Cracker  Tab:Views",
        ),
        "ctrl": (
            "OK:Act K2:Tab K3:Bk",
            "OK:Toggle/Run K2:Tab K3:Back",
            "Enter:Select <-/->:Cycle Tab:View",
            "Up/Down:Navigate  Enter:Run/Toggle  Left/Right:Cycle Option  Tab:Views",
        ),
        "cfg": (
            "OK:Edit K2:Tab K3:Bk",
            "OK:Toggle/Edit K2:Tab K3:Back",
            "Enter:Edit/Toggle Tab:View Esc:Back",
            "Up/Down:Select Setting/Plugin  Enter:Toggle or Edit  Tab:Views",
        ),
        "logs": (
            "L/R:Src OK:Pause K2:Tab",
            "L/R:Source OK:Follow K2:Tab",
            "<-/->:Log Up/Dn:Scroll Enter:Follow",
            "Left/Right:Switch Log (Pwnagotchi/Bettercap/Supervisor)  Up/Down:Scroll  Enter:Pause/Follow",
        ),
    }
    hh = hint_map[tab_key]
    hint = format_footer_hint(width, height, hat_hint=hh[0], hat_240_hint=hh[1], cardputer_hint=hh[2], hdmi_hint=hh[3])
    ftr_h = rj_theme.draw_app_footer(
        d, width, height, hint, f,
        right_text=f"{tab_idx + 1}/{len(TABS)}",
        ftr_h=20 if large else (15 if wide else (14 if mid else 12)),
    )

    pad = 8 if large else (5 if (wide or mid) else 3)
    cy0 = ty0 + tab_h + pad
    cy1 = height - ftr_h - pad

    # 4. Recent Handshake Celebration Banner (docks cleanly above tab content — zero overlap)
    now = time.time()
    last_cap_ts = float(state.get("last_capture_ts") or 0.0)
    if running and last_cap_ts > 0 and (now - last_cap_ts) < 8.0 and not overlay:
        cap_ssid = str(state.get("last_pwnd") or "Network")
        banner_h = 22 if large else 15
        rj_theme.draw_card(
            d, (pad, cy0, width - pad, cy0 + banner_h),
            fill=ET["ok_bg"], outline=ET["ok"], radius=4, accent_left=ET["ok"], accent_width=3,
        )
        msg = rj_theme.truncate_text(d, f"HANDSHAKE CAPTURED: {cap_ssid}", width - pad * 2 - 18, f["body_bold"])
        d.text((pad + 10, cy0 + (3 if large else 2)), msg, font=f["body_bold"], fill=ET["ok"])
        cy0 += banner_h + (5 if large else 3)

    # 5. Tab Content Dispatch
    if tab_key == "live":
        _render_live_tab(d, width, (pad, cy0, width - pad, cy1), state, settings, env_info, anim_tick, f)
    elif tab_key == "radar":
        _render_radar_tab(d, (pad, cy0, width - pad, cy1), state, settings, cursor, scroll, f)
    elif tab_key == "loot":
        _render_loot_tab(d, (pad, cy0, width - pad, cy1), handshakes, cursor, scroll, f)
    elif tab_key == "ctrl":
        items = build_ctrl_items(state, settings, env_info)
        _render_action_list(d, (pad, cy0, width - pad, cy1), items, cursor, scroll, f)
    elif tab_key == "cfg":
        items = build_cfg_items(settings)
        _render_action_list(d, (pad, cy0, width - pad, cy1), items, cursor, scroll, f)
    elif tab_key == "logs":
        _render_logs_tab(d, (pad, cy0, width - pad, cy1), log_lines, log_source_idx, log_follow, scroll, f)

    # 6. Toast Notification
    if toast and not overlay:
        t_col = ET["danger"] if toast_kind == "err" else (ET["ok"] if toast_kind == "ok" else (ET["warn"] if toast_kind == "warn" else ET["accent_bright"]))
        th = 20 if large else 15
        ty = cy1 - th
        rj_theme.draw_card(
            d, (pad + 2, ty, width - pad - 2, cy1),
            fill=ET["bg_overlay"], outline=t_col, radius=4, accent_left=t_col, accent_width=3,
        )
        t_str = rj_theme.truncate_text(d, toast, width - pad * 2 - 18, f["sub"])
        d.text((pad + 10, ty + (th - 10) // 2), t_str, font=f["sub"], fill=ET["text_bright"])

    # 7. Modal Overlays (Text Input, Adapter Picker, Whitelist Manager, Loot Detail, Installer Output)
    if overlay:
        _render_overlay(d, width, height, overlay, f)

    return img


def _render_live_tab(
    d: ImageDraw.ImageDraw,
    width: int,
    box: Tuple[int, int, int, int],
    state: dict,
    settings: dict,
    env_info: dict,
    anim_tick: float,
    f: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    large = f["large"]
    wide = f["wide"]

    running = bool(state.get("running"))
    mood = str(state.get("mood") or ("awake" if running else "sleep"))
    mood_lbl, mood_color_key = MOOD_STYLE.get(mood, ("AWAKE", "accent"))
    mood_col = ET.get(mood_color_key, ET["accent"])
    status_txt = str(state.get("status_text") or "")
    if not running and not env_info.get("ready"):
        status_txt = f"Setup needed ({env_info.get('summary', '')}) — open CTRL -> Install / Check"

    shakes_ses = int(state.get("session_handshakes", 0))
    shakes_tot = int(state.get("total_handshakes", 0))
    aps_ch = int(state.get("aps_on_channel", 0))
    aps_tot = int(state.get("total_aps", 0))
    clients_tot = int(state.get("total_clients", 0))
    epoch_num = int(state.get("epoch", 0))
    reward = float(state.get("last_reward", 0.0))
    ch_str = str(state.get("channel") or "-")
    deauth_on = bool(state.get("deauth_enabled", settings.get("deauth", True)))
    assoc_on = bool(state.get("associate_enabled", settings.get("associate", True)))

    if not wide:
        # Compact vertical layout for 128x128 & 240x240
        av_h = max(36, int((y1 - y0) * 0.44))
        draw_companion_avatar(d, (x0, y0, x1, y0 + av_h), mood, mood_col, anim_tick=anim_tick, channel_str=ch_str)
        rj_theme.draw_pill(
            d, x0 + 4, y0 + 4, mood_lbl[:7], f["badge"],
            bg=ET["bg_surface"], fg=mood_col, outline=mood_col, pad_x=3, pad_y=1, radius=3,
        )
        wy0 = y0 + av_h + 3
        stat_h = 18 if f["mid"] else 14
        wy1 = y1 - stat_h - 2
        rj_theme.draw_card(d, (x0, wy0, x1, wy1), fill=ET["bg_surface"], outline=ET["border_subtle"], radius=4)
        wrapped = rj_theme.wrap_text(d, status_txt, (x1 - x0) - 8, f["sub"])[: (3 if f["mid"] else 2)]
        ly = wy0 + 3
        for ln in wrapped:
            d.text((x0 + 4, ly), ln, font=f["sub"], fill=ET["text_primary"])
            ly += 11 if f["mid"] else 9
        strip = f"PWND {shakes_ses}({shakes_tot})  AP {aps_tot}  CH {ch_str}"
        d.text((x0 + 2, y1 - stat_h + 2), rj_theme.truncate_text(d, strip, x1 - x0 - 4, f["badge"]), font=f["badge"], fill=ET["accent_bright"])
        return

    # Widescreen 2-column layout (HDMI 640x360 & Cardputer 320x170)
    gap = 8 if large else 5
    left_w = int((x1 - x0 - gap) * (0.45 if large else 0.46))
    lx0, lx1 = x0, x0 + left_w
    rx0, rx1 = lx1 + gap, x1

    # Left Hero Companion Stage Card
    rj_theme.draw_card(
        d, (lx0, y0, lx1, y1),
        fill=ET["bg_surface"], outline=ET["border_subtle"],
        radius=7 if large else 5, accent_left=mood_col, accent_width=4 if large else 3,
    )
    in_pad = 10 if large else 6
    hdr_y = y0 + (7 if large else 4)
    d.text((lx0 + in_pad + 2, hdr_y), mood_lbl, font=f["badge"], fill=mood_col)
    if large:
        d_sub = f"DEAUTH {int(state.get('session_deauths', 0))} · ASSOC {int(state.get('session_assocs', 0))}"
        fb = rj_theme.measure_text(f["tiny"], d_sub, d)
        d.text((lx1 - in_pad - (fb[2] - fb[0]), hdr_y + 1), d_sub, font=f["tiny"], fill=ET["text_dim"])

    peer_h = (22 if large else 0)
    bubble_h = 58 if large else 34
    av_y0 = hdr_y + (16 if large else 12)
    av_y1 = y1 - in_pad - bubble_h - peer_h - (6 if large else 3)
    draw_companion_avatar(
        d, (lx0 + in_pad, av_y0, lx1 - in_pad, max(av_y0 + 24, av_y1)),
        mood, mood_col, anim_tick=anim_tick, channel_str=ch_str,
    )

    # Voice Speech Bubble Well
    by0 = max(av_y0 + 26, av_y1) + (5 if large else 3)
    by1 = by0 + bubble_h
    rj_theme.draw_card(
        d, (lx0 + in_pad, by0, lx1 - in_pad, min(y1 - 4, by1)),
        fill=ET["bg_well"], outline=ET["border_subtle"], radius=5 if large else 3,
    )
    max_lines = 3 if large else 2
    lines = rj_theme.wrap_text(d, status_txt, (lx1 - lx0) - in_pad * 2 - 12, f["sub"])[:max_lines]
    vy = by0 + (6 if large else 3)
    for ln in lines:
        d.text((lx0 + in_pad + 6, vy), ln, font=f["sub"], fill=ET["text_primary"])
        vy += 15 if large else 12

    # Mesh Peer / Identity Footer inside Left Card (HDMI)
    if large and by1 + 18 <= y1:
        peers = state.get("peers") or []
        py = y1 - 19
        if peers:
            p0 = peers[0]
            rj_theme.draw_signal_bars(d, lx0 + in_pad + 2, py + 2, 11, _rssi_to_pct(p0.get("rssi", -80)), active_color=ET["ok"])
            ptxt = f"Peer: {p0.get('name', 'unit')} ({p0.get('pwnd_total', 0)} pwnd)"
            d.text((lx0 + in_pad + 20, py + 1), rj_theme.truncate_text(d, ptxt, lx1 - lx0 - in_pad * 2 - 24, f["sub"]), font=f["sub"], fill=ET["ok"])
        else:
            fp = str(state.get("fingerprint") or "")[:12]
            ftxt = f"ID {fp}..." if fp else "Mesh: 0 peers nearby"
            d.text((lx0 + in_pad + 2, py + 1), ftxt, font=f["tiny"], fill=ET["text_dim"])

    # Right Column: 2x2 Stat Tiles + Spectrum/Epoch Card
    rw = rx1 - rx0
    tile_gap = 6 if large else 4
    charts_h = 92 if large else 0
    grid_h = (y1 - y0) - (charts_h + tile_gap if charts_h else 0)
    tw = (rw - tile_gap) // 2
    th = (grid_h - tile_gap) // 2

    last_pwn = str(state.get("last_pwnd") or "None yet")
    tiles = [
        ("HANDSHAKES", f"{shakes_ses} ({shakes_tot})", f"Last: {last_pwn}", ET["ok"] if shakes_ses > 0 else ET["accent"]),
        ("ACCESS POINTS", f"{aps_ch} ({aps_tot})", f"Clients: {clients_tot}", ET["accent_bright"]),
        ("EPOCH / AI", f"#{epoch_num:03d}", f"Reward: {reward:+.2f}", ET["info"]),
        ("RADIO", f"CH {ch_str}", f"D:{'ON' if deauth_on else 'OFF'} A:{'ON' if assoc_on else 'OFF'}", ET["ok"] if deauth_on else ET["warn"]),
    ]

    for idx, (lbl, val, sub, tcol) in enumerate(tiles):
        col_i, row_i = idx % 2, idx // 2
        tx0 = rx0 + col_i * (tw + tile_gap)
        ty0 = y0 + row_i * (th + tile_gap)
        tx1 = tx0 + tw
        ty1 = ty0 + th
        rj_theme.draw_card(
            d, (tx0, ty0, tx1, ty1),
            fill=ET["bg_surface"], outline=ET["border_subtle"], radius=5 if large else 4,
        )
        pad_t = 8 if large else 5
        d.text((tx0 + pad_t, ty0 + (5 if large else 3)), rj_theme.truncate_text(d, lbl, tw - pad_t * 2, f["badge"]), font=f["badge"], fill=ET["text_muted"])
        d.text((tx0 + pad_t, ty0 + (20 if large else 13)), rj_theme.truncate_text(d, val, tw - pad_t * 2, f["metric"]), font=f["metric"], fill=tcol)
        if th >= 44:
            d.text((tx0 + pad_t, ty1 - (17 if large else 12)), rj_theme.truncate_text(d, sub, tw - pad_t * 2, f["sub"]), font=f["sub"], fill=ET["text_dim"])

    if charts_h > 0:
        cy_top = y0 + grid_h + tile_gap
        rj_theme.draw_card(
            d, (rx0, cy_top, rx1, y1),
            fill=ET["bg_surface"], outline=ET["border_subtle"], radius=6,
        )
        mid_x = rx0 + rw // 2
        _draw_channel_bars(d, (rx0 + 8, cy_top + 6, mid_x - 6, y1 - 5), state.get("channel_counts") or {}, ch_str, f)
        d.line([(mid_x, cy_top + 6), (mid_x, y1 - 6)], fill=ET["border_subtle"], width=1)
        _draw_epoch_sparkline(d, (mid_x + 8, cy_top + 6, rx1 - 8, y1 - 5), state.get("epoch_history") or [], state.get("vitals") or {}, f)


def _render_radar_tab(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    state: dict,
    settings: dict,
    cursor: int,
    scroll: int,
    f: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    aps = state.get("aps") or []
    wl_lower = {str(w).lower() for w in (state.get("whitelist") or settings.get("whitelist") or [])}

    if not aps:
        msg = "Scanning spectrum for APs..." if state.get("running") else "Pwnagotchi is stopped"
        sub = "Nearby APs appear live once Bettercap recon runs" if state.get("running") else "Start Pwnagotchi in CTRL or press Enter on LIVE"
        rj_theme.draw_status_card(d, x1 + x0, y1 + y0, msg, sub, kind="info", fonts=f)
        return

    row_h = 32 if f["large"] else (22 if (f["wide"] or f["mid"]) else 16)
    vis = max(1, (y1 - y0) // row_h)
    cur = max(0, min(len(aps) - 1, cursor))
    off = max(0, min(max(0, len(aps) - vis), scroll))

    for i in range(vis):
        idx = off + i
        if idx >= len(aps):
            break
        ap = aps[idx]
        ry0 = y0 + i * row_h
        ry1 = ry0 + row_h - 2
        sel = idx == cur
        rj_theme.draw_card(
            d, (x0, ry0, x1 - 6, ry1),
            fill=ET["select_bg"] if sel else ET["bg_surface"],
            outline=ET["select_border"] if sel else ET["border_subtle"],
            radius=4, accent_left=ET["accent_bright"] if sel else None, accent_width=3,
        )

        ssid = str(ap.get("ssid") or "<Hidden>")
        bssid = str(ap.get("bssid") or "")
        ch = ap.get("channel", 0)
        rssi = int(ap.get("rssi", -95))
        cli = int(ap.get("clients", 0))
        enc = str(ap.get("encryption") or "WPA2")
        is_wl = ssid.lower() in wl_lower or bssid.lower() in wl_lower
        is_pwnd = bool(ap.get("pwnd"))

        rx = x1 - 12
        rj_theme.draw_signal_bars(d, rx - 14, ry0 + (row_h - 12) // 2, 11, _rssi_to_pct(rssi))
        rx -= 20

        if f["wide"]:
            meta = f"CH{ch:02d} · {cli}c · {rssi}dBm" if f["large"] else f"C{ch} {rssi}"
            mb = rj_theme.measure_text(f["tiny"], meta, d)
            d.text((rx - (mb[2] - mb[0]), ry0 + (row_h - (mb[3] - mb[1])) // 2 - mb[1]), meta, font=f["tiny"], fill=ET["text_muted"])
            rx -= (mb[2] - mb[0]) + 8

        if is_pwnd:
            pw, _ = rj_theme.draw_pill(d, rx - 38, ry0 + (row_h - 14) // 2, "PWND", f["badge"], bg=ET["ok_bg"], fg=ET["ok"], outline=ET["ok"], pad_x=4, pad_y=1, radius=3)
            rx -= pw + 6
        elif is_wl:
            pw, _ = rj_theme.draw_pill(d, rx - 28, ry0 + (row_h - 14) // 2, "WL", f["badge"], bg=ET["warn_bg"], fg=ET["warn"], outline=ET["warn"], pad_x=4, pad_y=1, radius=3)
            rx -= pw + 6
        elif f["large"]:
            pw, _ = rj_theme.draw_pill(d, rx - 38, ry0 + (row_h - 14) // 2, enc[:5], f["badge"], bg=ET["bg_well"], fg=ET["text_muted"], outline=ET["border_subtle"], pad_x=4, pad_y=1, radius=3)
            rx -= pw + 6

        tx = x0 + (10 if f["large"] else 6)
        lbl = rj_theme.truncate_text(d, ssid, max(36, rx - tx - 4), f["body_bold"] if sel else f["body"])
        d.text((tx, ry0 + (4 if f["large"] else 3)), lbl, font=f["body_bold"] if sel else f["body"], fill=ET["text_bright"] if sel else ET["text_primary"])
        if f["large"] and bssid:
            d.text((tx, ry0 + 18), bssid, font=f["tiny"], fill=ET["text_dim"])

    rj_theme.draw_scrollbar(d, x1 - 3, y0, y1, off, vis, len(aps))


def _render_loot_tab(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    handshakes: List[dict],
    cursor: int,
    scroll: int,
    f: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    if not handshakes:
        rj_theme.draw_status_card(
            d, x1 + x0, y1 + y0,
            "No Handshakes Yet",
            "Captures save to loot/Pwnagotchi/handshakes/",
            kind="info", fonts=f,
        )
        return

    row_h = 32 if f["large"] else (22 if (f["wide"] or f["mid"]) else 16)
    vis = max(1, (y1 - y0) // row_h)
    cur = max(0, min(len(handshakes) - 1, cursor))
    off = max(0, min(max(0, len(handshakes) - vis), scroll))

    for i in range(vis):
        idx = off + i
        if idx >= len(handshakes):
            break
        hs = handshakes[idx]
        ry0 = y0 + i * row_h
        ry1 = ry0 + row_h - 2
        sel = idx == cur
        rj_theme.draw_card(
            d, (x0, ry0, x1 - 6, ry1),
            fill=ET["select_bg"] if sel else ET["bg_surface"],
            outline=ET["select_border"] if sel else ET["border_subtle"],
            radius=4, accent_left=ET["ok"] if sel else None, accent_width=3,
        )
        rx = x1 - 12
        if f["wide"]:
            meta = f"{hs.get('size_label', '')} · {hs.get('time_str', '')}"
            mb = rj_theme.measure_text(f["tiny"], meta, d)
            d.text((rx - (mb[2] - mb[0]), ry0 + (row_h - (mb[3] - mb[1])) // 2 - mb[1]), meta, font=f["tiny"], fill=ET["text_muted"])
            rx -= (mb[2] - mb[0]) + 8

        fmt = str(hs.get("format") or "PCAP")
        fw = rj_theme.measure_text(f["badge"], fmt, d)[2] + 8
        rj_theme.draw_pill(d, rx - fw, ry0 + (row_h - 14) // 2, fmt, f["badge"], bg=ET["ok_bg"], fg=ET["ok"], outline=ET["ok"], pad_x=4, pad_y=1, radius=3)
        rx -= fw + 6

        tx = x0 + (10 if f["large"] else 6)
        title = rj_theme.truncate_text(d, str(hs.get("ssid") or hs.get("name")), max(36, rx - tx - 4), f["body_bold"] if sel else f["body"])
        d.text((tx, ry0 + (4 if f["large"] else 3)), title, font=f["body_bold"] if sel else f["body"], fill=ET["text_bright"] if sel else ET["text_primary"])
        if f["large"]:
            sub = hs.get("bssid") or hs.get("name") or ""
            d.text((tx, ry0 + 18), rj_theme.truncate_text(d, sub, rx - tx - 4, f["tiny"]), font=f["tiny"], fill=ET["text_dim"])

    rj_theme.draw_scrollbar(d, x1 - 3, y0, y1, off, vis, len(handshakes))


def _render_action_list(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    items: List[Tuple[str, str, str, str]],
    cursor: int,
    scroll: int,
    f: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    row_h = 30 if f["large"] else (21 if (f["wide"] or f["mid"]) else 16)
    vis = max(1, (y1 - y0) // row_h)
    cur = max(0, min(len(items) - 1, cursor))
    off = max(0, min(max(0, len(items) - vis), scroll))

    tone_map = {
        "ok": (ET["ok_bg"], ET["ok"], ET["ok"]),
        "warn": (ET["warn_bg"], ET["warn"], ET["warn"]),
        "danger": (ET["danger_bg"], ET["danger"], ET["danger"]),
        "accent": (ET["select_bg"], ET["accent_bright"], ET["border_accent"]),
        "muted": (ET["bg_well"], ET["text_muted"], ET["border_subtle"]),
    }

    for i in range(vis):
        idx = off + i
        if idx >= len(items):
            break
        _key, label, badge_txt, tone = items[idx]
        ry0 = y0 + i * row_h
        ry1 = ry0 + row_h - 2
        sel = idx == cur
        rj_theme.draw_card(
            d, (x0, ry0, x1 - 6, ry1),
            fill=ET["select_bg"] if sel else ET["bg_surface"],
            outline=ET["select_border"] if sel else ET["border_subtle"],
            radius=4, accent_left=ET["accent_bright"] if sel else None, accent_width=3,
        )
        p_bg, p_fg, p_out = tone_map.get(tone, tone_map["muted"])
        b_short = rj_theme.truncate_text(d, badge_txt, (160 if f["large"] else (90 if f["wide"] else 46)), f["badge"])
        bb = rj_theme.measure_text(f["badge"], b_short, d)
        bw = (bb[2] - bb[0]) + (10 if f["large"] else 6)
        rx = x1 - 11
        rj_theme.draw_pill(
            d, rx - bw, ry0 + max(1, (row_h - 2 - (16 if f["large"] else 12)) // 2),
            b_short, f["badge"], bg=p_bg, fg=p_fg, outline=p_out,
            pad_x=5 if f["large"] else 3, pad_y=1, radius=3,
        )
        tx = x0 + (10 if f["large"] else 6)
        lbl = rj_theme.truncate_text(d, label, max(32, rx - bw - tx - 8), f["body_bold"] if sel else f["body"])
        lb = rj_theme.measure_text(f["body"], lbl, d)
        d.text(
            (tx, ry0 + (row_h - 2 - (lb[3] - lb[1])) // 2 - lb[1]),
            lbl, font=f["body_bold"] if sel else f["body"], fill=ET["text_bright"] if sel else ET["text_primary"],
        )

    rj_theme.draw_scrollbar(d, x1 - 3, y0, y1, off, vis, len(items))


def _render_logs_tab(
    d: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    log_lines: List[str],
    log_source_idx: int,
    log_follow: bool,
    scroll: int,
    f: dict,
) -> None:
    ET = rj_theme.EMBER_THEME
    x0, y0, x1, y1 = box
    sub_h = 20 if f["large"] else 15
    rj_theme.draw_card(d, (x0, y0, x1, y0 + sub_h), fill=ET["bg_elevated"], outline=ET["border_subtle"], radius=3)
    src_lbl = LOG_SOURCES[log_source_idx % len(LOG_SOURCES)][1]
    d.text((x0 + 6, y0 + 3), f"LOG: {src_lbl}", font=f["badge"], fill=ET["accent_bright"])
    state_lbl = "FOLLOW" if log_follow else "PAUSED"
    sb = rj_theme.measure_text(f["badge"], state_lbl, d)
    d.text((x1 - (sb[2] - sb[0]) - 6, y0 + 3), state_lbl, font=f["badge"], fill=ET["ok"] if log_follow else ET["warn"])

    vy0 = y0 + sub_h + 3
    rj_theme.draw_card(d, (x0, vy0, x1, y1), fill=ET["bg_well"], outline=ET["border_subtle"], radius=4)
    lh = 14 if f["large"] else (11 if f["wide"] else 9)
    vis = max(1, (y1 - vy0 - 6) // lh)
    total = len(log_lines)
    off = max(0, total - vis) if log_follow else max(0, min(max(0, total - vis), scroll))

    for i in range(vis):
        idx = off + i
        if idx >= total:
            break
        raw = log_lines[idx]
        low = raw.lower()
        col = ET["text_primary"]
        if "handshake" in low or "[ok]" in low:
            col = ET["ok"]
        elif "error" in low or "critical" in low or "fail" in low:
            col = ET["danger"]
        elif "warn" in low or "deauth" in low:
            col = ET["warn"]
        elif "[epoch" in low:
            col = ET["accent_bright"]
        trimmed = rj_theme.truncate_text(d, raw, (x1 - x0) - 14, f["tiny"])
        d.text((x0 + 6, vy0 + 3 + i * lh), trimmed, font=f["tiny"], fill=col)

    rj_theme.draw_scrollbar(d, x1 - 4, vy0 + 2, y1 - 2, off, vis, total)


def _render_overlay(d: ImageDraw.ImageDraw, width: int, height: int, overlay: dict, f: dict) -> None:
    ET = rj_theme.EMBER_THEME
    kind = overlay.get("type", "info")
    mw = min(width - 16, max(118, int(width * 0.84)))
    mh = min(height - 20, max(84, int(height * 0.74)))
    mx0 = (width - mw) // 2
    my0 = (height - mh) // 2
    mx1, my1 = mx0 + mw, my0 + mh

    rj_theme.draw_card(
        d, (mx0, my0, mx1, my1),
        fill=ET["bg_elevated"], outline=ET["accent_bright"],
        radius=7 if f["large"] else 4, accent_left=ET["accent"], accent_width=4, width=2,
    )
    pad = 12 if f["large"] else 6
    title = str(overlay.get("title") or "Details")
    d.text((mx0 + pad, my0 + pad - 2), rj_theme.truncate_text(d, title, mw - pad * 2, f["title"]), font=f["title"], fill=ET["accent_bright"])
    y_cur = my0 + pad + (20 if f["large"] else 14)

    if kind == "text_input":
        prompt = str(overlay.get("prompt") or "Type value and press Enter:")
        d.text((mx0 + pad, y_cur), rj_theme.truncate_text(d, prompt, mw - pad * 2, f["sub"]), font=f["sub"], fill=ET["text_muted"])
        y_cur += 18 if f["large"] else 13
        val = str(overlay.get("value") or "") + "█"
        rj_theme.draw_card(d, (mx0 + pad, y_cur, mx1 - pad, y_cur + (28 if f["large"] else 20)), fill=ET["bg_well"], outline=ET["border_accent"], radius=4)
        d.text((mx0 + pad + 6, y_cur + (6 if f["large"] else 4)), rj_theme.truncate_text(d, val, mw - pad * 2 - 12, f["mono"]), font=f["mono"], fill=ET["text_bright"])
        d.text((mx0 + pad, my1 - pad - 12), "Enter: Save   Esc: Cancel", font=f["sub"], fill=ET["text_dim"])
        return

    if kind == "list_picker":
        rows = overlay.get("items") or []
        sel = max(0, min(max(0, len(rows) - 1), int(overlay.get("cursor", 0))))
        rh = 24 if f["large"] else 17
        vis = max(1, (my1 - y_cur - 20) // rh)
        off = max(0, min(max(0, len(rows) - vis), sel - vis // 2))
        if not rows:
            d.text((mx0 + pad, y_cur + 6), str(overlay.get("empty", "No entries")), font=f["body"], fill=ET["text_muted"])
        for i in range(vis):
            idx = off + i
            if idx >= len(rows):
                break
            r_lbl = str(rows[idx])
            ry = y_cur + i * rh
            is_s = idx == sel
            if is_s:
                rj_theme.draw_card(d, (mx0 + pad, ry, mx1 - pad, ry + rh - 2), fill=ET["select_bg"], outline=ET["select_border"], radius=3)
            d.text((mx0 + pad + 6, ry + 3), rj_theme.truncate_text(d, r_lbl, mw - pad * 2 - 12, f["body"]), font=f["body_bold"] if is_s else f["body"], fill=ET["text_bright"] if is_s else ET["text_primary"])
        foot = str(overlay.get("footer") or "Enter: Select   Esc: Close")
        d.text((mx0 + pad, my1 - pad - 12), rj_theme.truncate_text(d, foot, mw - pad * 2, f["sub"]), font=f["sub"], fill=ET["text_dim"])
        return

    # Info / Preflight / Installer live log overlay
    lines = overlay.get("lines") or []
    lh = 15 if f["large"] else 11
    vis = max(1, (my1 - y_cur - 20) // lh)
    for ln in lines[-vis:]:
        d.text((mx0 + pad, y_cur), rj_theme.truncate_text(d, str(ln), mw - pad * 2, f["tiny"]), font=f["tiny"], fill=ET["text_primary"])
        y_cur += lh
    foot = str(overlay.get("footer") or "Enter / Esc: Close")
    d.text((mx0 + pad, my1 - pad - 12), rj_theme.truncate_text(d, foot, mw - pad * 2, f["sub"]), font=f["sub"], fill=ET["accent_bright"])


# ---------------------------------------------------------------------------
# Interactive Application Loop
# ---------------------------------------------------------------------------

def _clamp_scroll(cursor: int, scroll: int, total: int, visible: int) -> Tuple[int, int]:
    if total <= 0:
        return 0, 0
    cur = max(0, min(total - 1, cursor))
    sc = scroll
    if cur < sc:
        sc = cur
    elif cur >= sc + visible:
        sc = cur - visible + 1
    sc = max(0, min(max(0, total - visible), sc))
    return cur, sc


def main() -> int:
    stop_sig = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_sig.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_sig.set())

    GPIO.setmode(GPIO.BCM)
    for pin in PINS.values():
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    lcd = LCD_1in44.LCD()
    lcd.LCD_Init(LCD_1in44.SCAN_DIR_DFT)
    width, height = lcd.width, lcd.height
    fonts = load_ui_fonts(width, height)

    settings = pwn_ctl.load_user_settings()
    env_info = pwn_ctl.check_environment()
    if not settings.get("selected_iface") and env_info.get("wifi_adapters"):
        settings["selected_iface"] = env_info["wifi_adapters"][0]["name"]

    state = pwn_ctl.read_live_state()
    handshakes = pwn_ctl.list_captured_handshakes()
    log_source_idx = 0
    log_follow = True
    log_lines = pwn_ctl.tail_daemon_log(LOG_SOURCES[0][0])

    tab_idx = 0
    cursors = [0] * len(TABS)
    scrolls = [0] * len(TABS)
    toast = ""
    toast_kind = "info"
    toast_until = 0.0
    overlay: Optional[Dict[str, Any]] = None
    text_sess_id: Optional[str] = None

    installer_state = {"running": False, "lines": []}

    def set_toast(msg: str, kind: str = "info", duration: float = 3.2) -> None:
        nonlocal toast, toast_kind, toast_until
        toast, toast_kind, toast_until = msg, kind, time.monotonic() + duration

    def open_adapter_picker() -> None:
        nonlocal overlay
        adapters = pwn_ctl.list_wifi_adapters()
        labels = []
        raw_names = []
        for ad in adapters:
            tag = "USB" if not ad.get("is_onboard") else "ONBOARD"
            mon_tag = "MON" if ad.get("supports_monitor") else "NO-MON"
            ip_warn = f" [IP:{ad['ip']}]" if ad.get("ip") else ""
            labels.append(f"{ad['name']} ({tag} · {mon_tag}){ip_warn}")
            raw_names.append(ad["name"])
        overlay = {
            "type": "list_picker",
            "action": "pick_iface",
            "title": "Select Monitor Wi-Fi Adapter",
            "items": labels,
            "values": raw_names,
            "cursor": 0,
            "empty": "No wireless adapters detected",
            "footer": "Enter: Select Adapter   Esc: Cancel",
        }

    def start_installer_job() -> None:
        nonlocal overlay
        if installer_state["running"]:
            return
        installer_state["running"] = True
        installer_state["lines"] = ["Starting scripts/install_pwnagotchi_port.sh --yes ..."]
        overlay = {
            "type": "installer",
            "title": "Installing Pwnagotchi Dependencies",
            "lines": installer_state["lines"],
            "footer": "Running installer... please wait",
        }

        def _worker():
            nonlocal env_info
            p = pwn_ctl.get_paths()
            cmd = ["bash", str(p["installer"]), "--yes"]
            if os.geteuid() != 0:
                cmd = ["sudo"] + cmd
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                assert proc.stdout is not None
                for ln in proc.stdout:
                    clean = re_ansi_strip(ln.strip())
                    if clean:
                        installer_state["lines"].append(clean)
                        if len(installer_state["lines"]) > 60:
                            installer_state["lines"] = installer_state["lines"][-60:]
                rc = proc.wait()
                installer_state["lines"].append(f"Installer finished (exit code {rc})")
            except Exception as exc:
                installer_state["lines"].append(f"Installer error: {exc}")
            finally:
                installer_state["running"] = False
                env_info = pwn_ctl.check_environment()
                if overlay and overlay.get("type") == "installer":
                    overlay["footer"] = "Done! Press Enter or Esc to close"

        threading.Thread(target=_worker, daemon=True).start()

    def re_ansi_strip(s: str) -> str:
        import re as _re
        return _re.sub(r"\x1b\[[0-9;]*m", "", s)

    last_poll_ts = 0.0
    last_slow_ts = 0.0
    vis_rows = max(3, (height - 70) // (30 if fonts["large"] else 20))

    flush_input()
    with text_input_mode():
        while not stop_sig.is_set():
            now_m = time.monotonic()
            if now_m - last_poll_ts >= 0.45:
                state = pwn_ctl.read_live_state()
                if tab_idx == 5:
                    log_lines = pwn_ctl.tail_daemon_log(LOG_SOURCES[log_source_idx][0], max_lines=80)
                last_poll_ts = now_m

            if now_m - last_slow_ts >= 2.5:
                handshakes = pwn_ctl.list_captured_handshakes()
                last_slow_ts = now_m

            active_toast = toast if now_m < toast_until else ""
            frame = render_pwnagotchi_frame(
                width, height, tab_idx, state, settings, env_info, handshakes, log_lines,
                log_source_idx=log_source_idx, log_follow=log_follow,
                cursor=cursors[tab_idx], scroll=scrolls[tab_idx],
                anim_tick=now_m, toast=active_toast, toast_kind=toast_kind,
                overlay=overlay, fonts=fonts,
            )
            lcd.LCD_ShowImage(frame, 0, 0)

            act, ch = poll_ui_input(PINS, GPIO)
            if not act and not ch:
                time.sleep(0.05)
                continue

            # Handle active modal overlay first
            if overlay is not None:
                otype = overlay.get("type")
                if otype == "text_input":
                    cur_val = str(overlay.get("value") or "")
                    if is_back(act, allow_backspace=False):
                        if text_sess_id:
                            close_remote_text_session(text_sess_id)
                            text_sess_id = None
                        overlay = None
                    elif act in ("BACKSPACE", "DELETE"):
                        overlay["value"] = cur_val[:-1]
                    elif is_confirm(act):
                        submitted = cur_val.strip()
                        target = overlay.get("target")
                        if text_sess_id:
                            close_remote_text_session(text_sess_id)
                            text_sess_id = None
                        overlay = None
                        if submitted and target == "rename":
                            settings["name"] = submitted[:25]
                            pwn_ctl.save_user_settings(settings)
                            if state.get("running"):
                                pwn_ctl.send_control_command("set_name", name=settings["name"])
                            set_toast(f"Unit renamed to {settings['name']}", "ok")
                        elif submitted and target == "wl_add":
                            if submitted not in settings["whitelist"]:
                                settings["whitelist"].append(submitted)
                                pwn_ctl.save_user_settings(settings)
                                if state.get("running"):
                                    pwn_ctl.send_control_command("update_whitelist", action="add", item=submitted)
                            set_toast(f"Whitelisted: {submitted}", "ok")
                    elif ch and ch.isprintable() and len(cur_val) < 32:
                        overlay["value"] = cur_val + ch
                    continue

                if otype == "list_picker":
                    vals = overlay.get("values") or []
                    if is_back(act):
                        overlay = None
                    elif act == "UP" and vals:
                        overlay["cursor"] = (int(overlay.get("cursor", 0)) - 1) % len(vals)
                    elif act == "DOWN" and vals:
                        overlay["cursor"] = (int(overlay.get("cursor", 0)) + 1) % len(vals)
                    elif is_confirm(act) and vals:
                        chosen = vals[int(overlay.get("cursor", 0))]
                        oact = overlay.get("action")
                        overlay = None
                        if oact == "pick_iface":
                            settings["selected_iface"] = chosen
                            pwn_ctl.save_user_settings(settings)
                            set_toast(f"Selected adapter: {chosen}", "ok")
                        elif oact == "wl_remove":
                            settings["whitelist"] = [w for w in settings["whitelist"] if w != chosen]
                            pwn_ctl.save_user_settings(settings)
                            if state.get("running"):
                                pwn_ctl.send_control_command("update_whitelist", action="remove", item=chosen)
                            set_toast(f"Removed {chosen} from whitelist", "info")
                    continue

                if otype == "preflight":
                    if is_confirm(act):
                        start_installer_job()
                    elif is_back(act):
                        overlay = None
                    continue

                if otype == "loot_detail":
                    hs_path = overlay.get("path", "")
                    if is_action(act, ch, "KEY1", "c") and hs_path:
                        overlay = None
                        cracker = Path(_RJ_BASE_DIR) / "payloads" / "credentials" / "wpa_cracker.py"
                        if cracker.is_file():
                            subprocess.run([sys.executable, str(cracker)], cwd=_RJ_BASE_DIR, check=False)
                            flush_input()
                    elif is_confirm(act) or is_back(act):
                        overlay = None
                    continue

                if otype == "installer":
                    if not installer_state["running"] and (is_confirm(act) or is_back(act)):
                        overlay = None
                    continue

                if is_confirm(act) or is_back(act):
                    overlay = None
                continue

            # Global Tab & Exit Controls
            if is_back(act):
                break
            if act in ("TAB", "KEY2"):
                tab_idx = (tab_idx + 1) % len(TABS)
                if tab_idx == 5:
                    log_lines = pwn_ctl.tail_daemon_log(LOG_SOURCES[log_source_idx][0], max_lines=80)
                continue
            if ch in ("1", "2", "3", "4", "5", "6"):
                tab_idx = int(ch) - 1
                continue

            # Global Hotkeys (D: Deauth, A: Assoc, I: Adapter, X: Stop)
            if is_action(act, ch, "", "x"):
                ok, msg = pwn_ctl.stop_pwnagotchi()
                state = pwn_ctl.read_live_state()
                set_toast(msg, "ok" if ok else "err")
                continue
            if is_action(act, ch, "", "i"):
                open_adapter_picker()
                continue
            if is_action(act, ch, "", "a"):
                settings["associate"] = not bool(state.get("associate_enabled") if state.get("running") else settings.get("associate", True))
                pwn_ctl.save_user_settings(settings)
                if state.get("running"):
                    pwn_ctl.send_control_command("set_personality", associate=settings["associate"])
                state = pwn_ctl.read_live_state()
                set_toast(f"Association {'ON' if settings['associate'] else 'OFF'}", "ok")
                continue

            tkey = TABS[tab_idx][0]

            if tkey == "live":
                if is_action(act, ch, "KEY1", "d"):
                    settings["deauth"] = not bool(state.get("deauth_enabled") if state.get("running") else settings.get("deauth", True))
                    pwn_ctl.save_user_settings(settings)
                    if state.get("running"):
                        pwn_ctl.send_control_command("set_personality", deauth=settings["deauth"])
                    state = pwn_ctl.read_live_state()
                    set_toast(f"Deauth {'ON' if settings['deauth'] else 'OFF'}", "ok" if settings["deauth"] else "warn")
                elif is_confirm(act):
                    if not state.get("running"):
                        env_info = pwn_ctl.check_environment()
                        if not env_info["ready"]:
                            tab_idx = 3
                            cursors[3] = 7
                            set_toast(env_info["summary"], "warn")
                        else:
                            ok, msg = pwn_ctl.start_pwnagotchi(settings.get("selected_iface", ""), mode="AUTO")
                            state = pwn_ctl.read_live_state()
                            set_toast(msg, "ok" if ok else "err")
                    else:
                        nxt_mode = "MANU" if state.get("mode") == "AUTO" else "AUTO"
                        pwn_ctl.send_control_command("set_mode", mode=nxt_mode)
                        state = pwn_ctl.read_live_state()
                        set_toast(f"Switched to {nxt_mode} mode", "ok")

            elif tkey == "radar":
                aps = state.get("aps") or []
                if act == "UP" and aps:
                    cursors[1], scrolls[1] = _clamp_scroll(cursors[1] - 1, scrolls[1], len(aps), vis_rows)
                elif act == "DOWN" and aps:
                    cursors[1], scrolls[1] = _clamp_scroll(cursors[1] + 1, scrolls[1], len(aps), vis_rows)
                elif is_confirm(act) and aps:
                    ap = aps[min(cursors[1], len(aps) - 1)]
                    ssid = str(ap.get("ssid") or "")
                    target_wl = ssid if (ssid and not ssid.startswith("<")) else str(ap.get("bssid") or "")
                    if target_wl:
                        wl_low = {w.lower() for w in settings["whitelist"]}
                        if target_wl.lower() in wl_low:
                            settings["whitelist"] = [w for w in settings["whitelist"] if w.lower() != target_wl.lower()]
                            if state.get("running"):
                                pwn_ctl.send_control_command("update_whitelist", action="remove", item=target_wl)
                            set_toast(f"Un-whitelisted {target_wl}", "info")
                        else:
                            settings["whitelist"].append(target_wl)
                            if state.get("running"):
                                pwn_ctl.send_control_command("update_whitelist", action="add", item=target_wl)
                            set_toast(f"Whitelisted {target_wl}", "ok")
                        pwn_ctl.save_user_settings(settings)
                elif is_action(act, ch, "KEY1", "c") and aps:
                    ap = aps[min(cursors[1], len(aps) - 1)]
                    ap_ch = int(ap.get("channel") or 0)
                    if settings.get("channels") == [ap_ch]:
                        settings["channels"] = []
                        msg = "Cleared channel lock (hopping all)"
                    elif ap_ch > 0:
                        settings["channels"] = [ap_ch]
                        msg = f"Locked scan to Channel {ap_ch}"
                    else:
                        msg = "Invalid AP channel"
                    pwn_ctl.save_user_settings(settings)
                    if state.get("running"):
                        pwn_ctl.send_control_command("set_personality", channels=settings["channels"])
                    set_toast(msg, "ok")

            elif tkey == "loot":
                if act == "UP" and handshakes:
                    cursors[2], scrolls[2] = _clamp_scroll(cursors[2] - 1, scrolls[2], len(handshakes), vis_rows)
                elif act == "DOWN" and handshakes:
                    cursors[2], scrolls[2] = _clamp_scroll(cursors[2] + 1, scrolls[2], len(handshakes), vis_rows)
                elif is_confirm(act) and handshakes:
                    hs = handshakes[min(cursors[2], len(handshakes) - 1)]
                    overlay = {
                        "type": "loot_detail",
                        "title": f"Capture: {hs['ssid']}",
                        "path": hs["path"],
                        "lines": [
                            f"SSID:   {hs['ssid']}",
                            f"BSSID:  {hs['bssid'] or 'N/A'}",
                            f"Format: {hs['format']} ({hs['size_label']})",
                            f"Saved:  {hs['time_str']}",
                            f"File:   {hs['name']}",
                        ],
                        "footer": "C / KEY1: Launch WPA Cracker   Esc: Close",
                    }
                elif is_action(act, ch, "KEY1", "c") and handshakes:
                    cracker = Path(_RJ_BASE_DIR) / "payloads" / "credentials" / "wpa_cracker.py"
                    if cracker.is_file():
                        subprocess.run([sys.executable, str(cracker)], cwd=_RJ_BASE_DIR, check=False)
                        flush_input()

            elif tkey == "ctrl":
                c_items = build_ctrl_items(state, settings, env_info)
                if act == "UP":
                    cursors[3], scrolls[3] = _clamp_scroll(cursors[3] - 1, scrolls[3], len(c_items), vis_rows)
                elif act == "DOWN":
                    cursors[3], scrolls[3] = _clamp_scroll(cursors[3] + 1, scrolls[3], len(c_items), vis_rows)
                elif is_confirm(act) or act in ("LEFT", "RIGHT"):
                    sel_key = c_items[cursors[3]][0]
                    step_dir = -1 if act == "LEFT" else 1
                    if sel_key == "start_auto" and is_confirm(act):
                        ok, msg = pwn_ctl.start_pwnagotchi(settings.get("selected_iface", ""), mode="AUTO")
                        state = pwn_ctl.read_live_state()
                        set_toast(msg, "ok" if ok else "err")
                    elif sel_key == "start_manu" and is_confirm(act):
                        ok, msg = pwn_ctl.start_pwnagotchi(settings.get("selected_iface", ""), mode="MANU")
                        state = pwn_ctl.read_live_state()
                        set_toast(msg, "ok" if ok else "err")
                    elif sel_key == "stop" and is_confirm(act):
                        ok, msg = pwn_ctl.stop_pwnagotchi()
                        state = pwn_ctl.read_live_state()
                        set_toast(msg, "ok" if ok else "err")
                    elif sel_key == "iface":
                        if is_confirm(act):
                            open_adapter_picker()
                        else:
                            ads = [a["name"] for a in pwn_ctl.list_wifi_adapters()]
                            if ads:
                                cur_i = ads.index(settings["selected_iface"]) if settings.get("selected_iface") in ads else 0
                                settings["selected_iface"] = ads[(cur_i + step_dir) % len(ads)]
                                pwn_ctl.save_user_settings(settings)
                                set_toast(f"Adapter: {settings['selected_iface']}", "info")
                    elif sel_key == "deauth":
                        settings["deauth"] = not bool(state.get("deauth_enabled") if state.get("running") else settings.get("deauth", True))
                        pwn_ctl.save_user_settings(settings)
                        if state.get("running"):
                            pwn_ctl.send_control_command("set_personality", deauth=settings["deauth"])
                        state = pwn_ctl.read_live_state()
                    elif sel_key == "assoc":
                        settings["associate"] = not bool(state.get("associate_enabled") if state.get("running") else settings.get("associate", True))
                        pwn_ctl.save_user_settings(settings)
                        if state.get("running"):
                            pwn_ctl.send_control_command("set_personality", associate=settings["associate"])
                        state = pwn_ctl.read_live_state()
                    elif sel_key == "channels":
                        lbl, new_chs = pwn_ctl.cycle_channel_preset(settings.get("channels", []), step=step_dir)
                        settings["channels"] = new_chs
                        pwn_ctl.save_user_settings(settings)
                        if state.get("running"):
                            pwn_ctl.send_control_command("set_personality", channels=new_chs)
                        set_toast(f"Band: {lbl}", "info")
                    elif sel_key == "preflight" and is_confirm(act):
                        env_info = pwn_ctl.check_environment()
                        overlay = {
                            "type": "preflight",
                            "title": "Pwnagotchi Preflight Status",
                            "lines": [
                                f"Status:    {env_info['summary']}",
                                f"Venv:      {'READY' if env_info['venv_present'] else 'Not built yet'}",
                                f"Python:    {'OK' if env_info['pwn_import_ok'] else env_info['pwn_import_err'] or 'Missing deps'}",
                                f"bettercap: {env_info['bettercap_bin'] or 'MISSING'}",
                                f"iw / ip:   {'OK' if env_info['iw_bin'] else 'MISSING'}",
                                f"hcxtools:  {env_info['hcx_bin'] or 'Optional (not installed)'}",
                                f"pwngrid:   {env_info['pwngrid_bin'] or 'Optional (not installed)'}",
                                f"Adapters:  {', '.join(a['name'] for a in env_info['wifi_adapters']) or 'None'}",
                            ],
                            "footer": "Enter: Run Installer Script   Esc: Close",
                        }

            elif tkey == "cfg":
                g_items = build_cfg_items(settings)
                if act == "UP":
                    cursors[4], scrolls[4] = _clamp_scroll(cursors[4] - 1, scrolls[4], len(g_items), vis_rows)
                elif act == "DOWN":
                    cursors[4], scrolls[4] = _clamp_scroll(cursors[4] + 1, scrolls[4], len(g_items), vis_rows)
                elif is_confirm(act):
                    g_key = g_items[cursors[4]][0]
                    if g_key == "wl_active":
                        active_ssids = pwn_ctl.get_active_wifi_ssids()
                        if not active_ssids:
                            set_toast("No active connected Wi-Fi SSID detected", "warn")
                        else:
                            added = 0
                            for s in active_ssids:
                                if s not in settings["whitelist"]:
                                    settings["whitelist"].append(s)
                                    added += 1
                                    if state.get("running"):
                                        pwn_ctl.send_control_command("update_whitelist", action="add", item=s)
                            pwn_ctl.save_user_settings(settings)
                            set_toast(f"Protected {', '.join(active_ssids)} ({added} new)", "ok")
                    elif g_key == "wl_add":
                        text_sess_id = open_remote_text_session("Add Whitelist", "", max_len=32)
                        overlay = {
                            "type": "text_input",
                            "target": "wl_add",
                            "title": "Add to Whitelist",
                            "prompt": "Enter SSID or BSSID MAC to protect:",
                            "value": "",
                        }
                    elif g_key == "wl_manage":
                        wl_list = list(settings.get("whitelist") or [])
                        overlay = {
                            "type": "list_picker",
                            "action": "wl_remove",
                            "title": "Saved Whitelist (Enter Removes)",
                            "items": wl_list,
                            "values": wl_list,
                            "cursor": 0,
                            "empty": "Whitelist is currently empty",
                            "footer": "Enter: Remove Entry   Esc: Close",
                        }
                    elif g_key == "rename":
                        cur_n = str(settings.get("name") or "emberpwn")
                        text_sess_id = open_remote_text_session("Unit Name", cur_n, max_len=25)
                        overlay = {
                            "type": "text_input",
                            "target": "rename",
                            "title": "Rename Pwnagotchi",
                            "prompt": "Letters, numbers, '-' or '_' (host hostname untouched):",
                            "value": cur_n,
                        }
                    elif g_key == "advertise":
                        settings["advertise"] = not bool(settings.get("advertise", False))
                        pwn_ctl.save_user_settings(settings)
                        if state.get("running"):
                            pwn_ctl.send_control_command("set_personality", advertise=settings["advertise"])
                    elif g_key.startswith("plg:"):
                        plg_name = g_key.split(":", 1)[1]
                        cur_p = bool(settings.get("plugins", {}).get(plg_name, False))
                        settings.setdefault("plugins", {})[plg_name] = not cur_p
                        pwn_ctl.save_user_settings(settings)
                        set_toast(f"{plg_name}: {'ON' if not cur_p else 'OFF'} (applies on start)", "info")

            elif tkey == "logs":
                if act in ("LEFT", "RIGHT"):
                    step_dir = -1 if act == "LEFT" else 1
                    log_source_idx = (log_source_idx + step_dir) % len(LOG_SOURCES)
                    log_lines = pwn_ctl.tail_daemon_log(LOG_SOURCES[log_source_idx][0], max_lines=80)
                    log_follow = True
                elif is_confirm(act):
                    log_follow = not log_follow
                    if not log_follow:
                        scrolls[5] = max(0, len(log_lines) - vis_rows)
                elif act == "UP":
                    log_follow = False
                    scrolls[5] = max(0, scrolls[5] - 2)
                elif act == "DOWN":
                    scrolls[5] = min(max(0, len(log_lines) - 4), scrolls[5] + 2)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
