import glob
import logging
import os
import subprocess
import time
import re
from pathlib import Path

from pwnagotchi._version import __version__

_name = None
config = None
_cpu_stats = {}
_restart_callback = None
_shutdown_callback = None


def _is_emberjack_managed() -> bool:
    return os.environ.get("EMBERJACK_MANAGED", "") == "1"


def register_lifecycle_callbacks(on_restart=None, on_shutdown=None):
    global _restart_callback, _shutdown_callback
    _restart_callback = on_restart
    _shutdown_callback = on_shutdown


def set_name(new_name):
    if new_name is None:
        return

    new_name = new_name.strip()
    if new_name == '':
        return

    if not re.match(r'^[a-zA-Z0-9\-_]{2,25}$', new_name):
        logging.warning("name '%s' is invalid: min length is 2, max length 25, only a-zA-Z0-9-_ allowed", new_name)
        return

    global _name
    if _is_emberjack_managed():
        _name = new_name
        return

    current = name()
    if new_name != current:
        logging.info("setting unit hostname '%s' -> '%s'", current, new_name)
        with open('/etc/hostname', 'wt') as fp:
            fp.write(new_name)

        with open('/etc/hosts', 'rt') as fp:
            prev = fp.read()
            logging.debug("old hosts:\n%s\n", prev)

        with open('/etc/hosts', 'wt') as fp:
            patched = prev.replace(current, new_name, -1)
            logging.debug("new hosts:\n%s\n", patched)
            fp.write(patched)

        subprocess.run(["hostname", new_name], check=True)
        reboot()


def name():
    global _name
    if _name is None:
        try:
            with open('/etc/hostname', 'rt') as fp:
                _name = fp.read().strip()
        except Exception:
            _name = "pwnagotchi"
    return _name


def uptime():
    with open('/proc/uptime') as fp:
        return int(fp.read().split('.')[0])


def mem_usage():
    with open('/proc/meminfo') as fp:
        for line in fp:
            line = line.strip()
            if line.startswith("MemTotal:"):
                kb_mem_total = int(line.split()[1])
            if line.startswith("MemFree:"):
                kb_mem_free = int(line.split()[1])
            if line.startswith("Buffers:"):
                kb_main_buffers = int(line.split()[1])
            if line.startswith("Cached:"):
                kb_main_cached = int(line.split()[1])
        kb_mem_used = kb_mem_total - kb_mem_free - kb_main_cached - kb_main_buffers
        return round(kb_mem_used / kb_mem_total, 1)


def _cpu_stat():
    """
    Returns the split first line of the /proc/stat file
    """
    with open('/proc/stat', 'rt') as fp:
        return list(map(int, fp.readline().split()[1:]))


def cpu_load(tag=None):
    """
    Returns the current cpuload
    """
    if tag and tag in _cpu_stats.keys():
        parts0 = _cpu_stats[tag]
    else:
        parts0 = _cpu_stat()
        time.sleep(0.1)     # only need to sleep when no tag
    parts1 = _cpu_stat()
    if tag:
        _cpu_stats[tag] = parts1

    parts_diff = [p1 - p0 for (p0, p1) in zip(parts0, parts1)]
    user, nice, sys, idle, iowait, irq, softirq, steal, _guest, _guest_nice = parts_diff
    idle_sum = idle + iowait
    non_idle_sum = user + nice + sys + irq + softirq + steal
    total = idle_sum + non_idle_sum
    return non_idle_sum / total


def temperature(celsius=True):
    temp = None
    for candidate in ['/sys/class/thermal/thermal_zone0/temp'] + sorted(glob.glob('/sys/class/hwmon/hwmon*/temp1_input')):
        try:
            with open(candidate, 'rt') as fp:
                temp = int(fp.read().strip())
                break
        except Exception:
            continue
    if temp is None:
        return 0 if celsius else 32
    c = int(temp / 1000)
    return c if celsius else ((c * (9 / 5)) + 32)


def shutdown():
    logging.warning("shutting down ...")
    if _is_emberjack_managed():
        if callable(_shutdown_callback):
            _shutdown_callback("shutdown")
        return

    from pwnagotchi.ui import view
    if view.ROOT:
        view.ROOT.on_shutdown()
        # give it some time to refresh the ui
        time.sleep(10)

    logging.warning("syncing...")

    from pwnagotchi import fs
    for m in fs.mounts:
        m.sync()

    subprocess.run(["sync"], check=True)
    try:
        subprocess.run(["halt"], check=True)
    except subprocess.CalledProcessError as e:
        logging.critical("halt command failed: %s", e)


def restart(mode, restart_bettercap=True):
    logging.warning("restarting in %s mode ...", mode)
    mode = str(mode or "AUTO").upper()
    if _is_emberjack_managed():
        if callable(_restart_callback):
            _restart_callback(mode, restart_bettercap)
        return
    if mode == 'AUTO':
        Path("/root/.pwnagotchi-auto").touch()
    else:
        Path("/root/.pwnagotchi-manual").touch()

    if restart_bettercap:
        subprocess.run(["service", "bettercap", "restart"])
        time.sleep(1)
    subprocess.run(["service", "pwnagotchi", "restart"])


def reboot(mode=None):
    if mode is not None:
        mode = mode.upper()
        logging.warning("rebooting in %s mode ...", mode)
    else:
        logging.warning("rebooting ...")

    if _is_emberjack_managed():
        if callable(_restart_callback) and mode in ("AUTO", "MANU"):
            _restart_callback(mode, True)
        elif callable(_shutdown_callback):
            _shutdown_callback("reboot")
        return

    from pwnagotchi.ui import view
    if view.ROOT:
        view.ROOT.on_rebooting()
        # give it some time to refresh the ui
        time.sleep(10)

    if mode == 'AUTO':
        Path("/root/.pwnagotchi-auto").touch()
    elif mode == 'MANU':
        Path("/root/.pwnagotchi-manual").touch()

    logging.warning("syncing...")

    from pwnagotchi import fs
    for m in fs.mounts:
        m.sync()

    subprocess.run(["sync"], check=True)
    subprocess.run(["shutdown", "-r", "now"], check=True)
