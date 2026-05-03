#!/usr/bin/env python3
"""
Sticky Modifier Watchdog v2
===========================
Active phantom-modifier-flag stripper for macOS. Designed as a workaround for
the stuck-Ctrl bug in Splashtop and similar remote desktop tools, where the
host loses track of a key-up event across focus changes on the client side
and subsequently posts mouse/scroll events with the Ctrl bit set on each
individual event (even though no continuous Ctrl-down state exists in the
OS modifier mask).

ARCHITECTURE
------------
1. Installs a CGEventTap at the HID-level event tap (kCGHIDEventTap), as low
   in the macOS userspace input pipeline as it's possible to go without a
   DriverKit kernel extension. Sees every event — real or synthetic, regardless
   of which window currently has focus.

2. Tracks the user's *real* modifier state by watching flagsChanged events
   that carry a modifier keycode. (We can't perfectly distinguish real from
   synthetic flagsChanged events at this layer, but the time-threshold backstop
   below handles the synthetic-flagsChanged-without-release case.)

3. For every event passing through, checks the per-event flags. If a tracked
   modifier bit is set on the event but our believed real state says that
   modifier is NOT held, the bit is "phantom" — we strip it from the event
   before it propagates.

4. Backstop: if our believed real state shows a modifier as held longer than
   the configured threshold, we post synthetic key-ups for that modifier (the
   v1 behavior).

PRIVACY
-------
The script processes every event but inspects ONLY:
  - Event type
  - Modifier-flag bitmask
  - Keycode (only checked against modifier-key keycode list, not character keys)
The log records modifier names, timestamps, durations, and counts. It does not
record character keys or typed content. The only events posted by this script
are synthetic key-ups for modifier keys.

PERMISSIONS
-----------
Requires Accessibility AND Input Monitoring for the Python interpreter that
runs this script. Without those, CGEventTapCreate returns NULL and the script
exits with a clear message.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FLAG_BIT = {
    "shift":   1 << 17,
    "control": 1 << 18,
    "option":  1 << 19,
    "command": 1 << 20,
    "fn":      1 << 23,
}

KEYCODES = {
    "shift":   {56, 60},   # left, right
    "control": {59, 62},
    "option":  {58, 61},
    "command": {55, 54},
    "fn":      {63},
}

# Reverse: keycode -> modifier name
KEYCODE_TO_MOD = {kc: name for name, kcs in KEYCODES.items() for kc in kcs}

DEFAULT_CONFIG = {
    "threshold_seconds": 5.0,
    "monitor_modifiers": ["shift", "control", "option", "command", "fn"],
    "log_path": "~/Library/Logs/sticky-modifier-watchdog.log",
    "verbose": False,
    "phantom_log_throttle_seconds": 1.0,  # don't spam when stripping many phantom flags in a row
}

CONFIG_PATH = Path.home() / ".config" / "sticky-modifier-watchdog" / "config.json"


# ---------------------------------------------------------------------------
# Quartz import
# ---------------------------------------------------------------------------

try:
    from Quartz import (
        CGEventTapCreate, CGEventTapEnable,
        kCGHIDEventTap, kCGHeadInsertEventTap, kCGEventTapOptionDefault,
        kCGEventKeyDown, kCGEventKeyUp, kCGEventFlagsChanged,
        kCGEventLeftMouseDown, kCGEventLeftMouseUp,
        kCGEventRightMouseDown, kCGEventRightMouseUp,
        kCGEventOtherMouseDown, kCGEventOtherMouseUp,
        kCGEventMouseMoved,
        kCGEventLeftMouseDragged, kCGEventRightMouseDragged, kCGEventOtherMouseDragged,
        kCGEventScrollWheel,
        CGEventGetFlags, CGEventSetFlags,
        CGEventGetIntegerValueField, kCGKeyboardEventKeycode,
        CGEventCreateKeyboardEvent, CGEventPost,
        CFMachPortCreateRunLoopSource, CFRunLoopGetCurrent,
        CFRunLoopAddSource, kCFRunLoopCommonModes, CFRunLoopRun,
    )
except ImportError:
    sys.stderr.write(
        "ERROR: pyobjc is not installed. Install with:\n"
        "    pip install pyobjc-framework-Quartz\n"
        "(Inside your venv, if you're using one.)\n"
    )
    sys.exit(1)


# Event mask: tap fires for these event types only
EVENT_MASK = (
    (1 << kCGEventKeyDown) |
    (1 << kCGEventKeyUp) |
    (1 << kCGEventFlagsChanged) |
    (1 << kCGEventLeftMouseDown) |
    (1 << kCGEventLeftMouseUp) |
    (1 << kCGEventRightMouseDown) |
    (1 << kCGEventRightMouseUp) |
    (1 << kCGEventOtherMouseDown) |
    (1 << kCGEventOtherMouseUp) |
    (1 << kCGEventMouseMoved) |
    (1 << kCGEventLeftMouseDragged) |
    (1 << kCGEventRightMouseDragged) |
    (1 << kCGEventOtherMouseDragged) |
    (1 << kCGEventScrollWheel)
)

# Event types that carry a meaningful keycode field for our purposes.
KEYCODE_EVENTS = {kCGEventKeyDown, kCGEventKeyUp, kCGEventFlagsChanged}

# Event types we should NOT modify flags on — flagsChanged events for the
# modifier key itself need to keep their flag set (otherwise we'd cancel out
# the user's actual press).
NEVER_STRIP_TYPES = {kCGEventFlagsChanged}


# ---------------------------------------------------------------------------
# Watchdog state
# ---------------------------------------------------------------------------

class State:
    def __init__(self, config: dict):
        self.threshold = float(config["threshold_seconds"])
        self.monitored = [m for m in config["monitor_modifiers"] if m in FLAG_BIT]
        if not self.monitored:
            raise ValueError(
                f"No valid modifiers to monitor. Allowed: {sorted(FLAG_BIT.keys())}"
            )
        self.phantom_log_throttle = float(config["phantom_log_throttle_seconds"])

        # Real-state tracking: for each monitored modifier, when did we last
        # observe it transition to "down"? None if currently believed up.
        self.real_down_since: dict[str, float | None] = {m: None for m in self.monitored}

        # Last time we logged a phantom-strip for each modifier (for throttle)
        self.last_phantom_log: dict[str, float] = defaultdict(lambda: 0.0)
        # Pending phantom counts (between throttled logs)
        self.phantom_pending: dict[str, int] = defaultdict(int)

        # Lifetime stats
        self.phantom_total: dict[str, int] = defaultdict(int)
        self.timeout_releases: dict[str, int] = defaultdict(int)

        # Lock for cross-thread access (handler runs on main, backstop on bg thread)
        self.lock = threading.Lock()

        # Logger
        log_path = Path(os.path.expanduser(config["log_path"]))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_level = logging.DEBUG if config.get("verbose") else logging.INFO
        root = logging.getLogger()
        root.setLevel(log_level)
        for h in list(root.handlers):
            root.removeHandler(h)
        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        fh = logging.FileHandler(str(log_path))
        fh.setFormatter(fmt)
        root.addHandler(fh)
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)
        self.log = logging.getLogger("watchdog")

        self.log.info(
            "v2 started. threshold=%.2fs monitoring=%s tap=HID log=%s",
            self.threshold, self.monitored, log_path
        )


# ---------------------------------------------------------------------------
# Event handler (runs on the run-loop thread)
# ---------------------------------------------------------------------------

# Module-level reference so the C callback can reach it.
STATE: State | None = None


def event_handler(proxy, event_type, event, refcon):
    s = STATE
    if s is None:
        return event

    flags = CGEventGetFlags(event)
    keycode = None
    if event_type in KEYCODE_EVENTS:
        keycode = int(CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))

    now = time.time()

    # --- Update believed real state from flagsChanged events ---
    if event_type == kCGEventFlagsChanged and keycode in KEYCODE_TO_MOD:
        mod_name = KEYCODE_TO_MOD[keycode]
        if mod_name in s.monitored:
            with s.lock:
                bit = FLAG_BIT[mod_name]
                is_down = bool(flags & bit)
                if is_down:
                    if s.real_down_since[mod_name] is None:
                        s.real_down_since[mod_name] = now
                        s.log.debug("%s observed DOWN", mod_name)
                else:
                    if s.real_down_since[mod_name] is not None:
                        held = now - s.real_down_since[mod_name]
                        s.log.debug("%s observed UP after %.2fs", mod_name, held)
                    s.real_down_since[mod_name] = None

    # --- Phantom-flag detection on every event ---
    if event_type not in NEVER_STRIP_TYPES:
        new_flags = flags
        modified = []
        with s.lock:
            for name in s.monitored:
                bit = FLAG_BIT[name]
                if (flags & bit) and (s.real_down_since[name] is None):
                    new_flags &= ~bit
                    s.phantom_pending[name] += 1
                    s.phantom_total[name] += 1
                    modified.append(name)
        if new_flags != flags:
            CGEventSetFlags(event, new_flags)
            # Throttled logging — log when this modifier hasn't been logged recently
            for name in modified:
                with s.lock:
                    if (now - s.last_phantom_log[name]) >= s.phantom_log_throttle:
                        count = s.phantom_pending[name]
                        s.phantom_pending[name] = 0
                        s.last_phantom_log[name] = now
                        s.log.warning(
                            "Stripped phantom %s flag from event "
                            "(burst: %d events; total this session: %d)",
                            name, count, s.phantom_total[name]
                        )

    return event


# ---------------------------------------------------------------------------
# Backstop thread (timeout-based release)
# ---------------------------------------------------------------------------

def backstop_loop():
    s = STATE
    if s is None:
        return
    while True:
        time.sleep(0.5)
        now = time.time()
        with s.lock:
            for name in list(s.monitored):
                since = s.real_down_since[name]
                if since is not None and (now - since) >= s.threshold:
                    held = now - since
                    s.real_down_since[name] = None
                    s.timeout_releases[name] += 1
                    # Post synthetic key-ups for both keycodes
                    for kc in KEYCODES[name]:
                        ev = CGEventCreateKeyboardEvent(None, kc, False)
                        if ev is not None:
                            CGEventPost(kCGHIDEventTap, ev)
                    s.log.warning(
                        "Backstop release: %s held %.2fs (>= %.2fs threshold), "
                        "posted synthetic key-up. (timeout releases this session: %d)",
                        name, held, s.threshold, s.timeout_releases[name]
                    )


# ---------------------------------------------------------------------------
# Config + CLI
# ---------------------------------------------------------------------------

def load_config(args: argparse.Namespace) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH) as f:
                user_cfg = json.load(f)
            cfg.update({k: v for k, v in user_cfg.items() if k in DEFAULT_CONFIG})
            print(f"Loaded config from {CONFIG_PATH}", file=sys.stderr)
        except Exception as e:
            print(f"WARNING: could not read {CONFIG_PATH}: {e}", file=sys.stderr)
    else:
        try:
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(CONFIG_PATH, "w") as f:
                json.dump(DEFAULT_CONFIG, f, indent=2)
            print(f"Wrote default config to {CONFIG_PATH}", file=sys.stderr)
        except Exception as e:
            print(f"WARNING: could not write {CONFIG_PATH}: {e}", file=sys.stderr)

    if args.threshold is not None:
        cfg["threshold_seconds"] = args.threshold
    if args.monitor is not None:
        cfg["monitor_modifiers"] = [m.strip() for m in args.monitor.split(",") if m.strip()]
    if args.verbose:
        cfg["verbose"] = True
    return cfg


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    p.add_argument("--threshold", type=float, default=None,
                   help=f"Backstop threshold in seconds (default: {DEFAULT_CONFIG['threshold_seconds']}).")
    p.add_argument("--monitor", type=str, default=None,
                   help="Comma-separated modifiers to monitor. "
                        f"Allowed: {','.join(sorted(FLAG_BIT.keys()))}. "
                        f"Default: {','.join(DEFAULT_CONFIG['monitor_modifiers'])}.")
    p.add_argument("--verbose", action="store_true", help="Debug-level logging.")
    return p.parse_args()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    global STATE
    args = parse_args()
    cfg = load_config(args)
    STATE = State(cfg)

    tap = CGEventTapCreate(
        kCGHIDEventTap,                # lowest userspace tap level
        kCGHeadInsertEventTap,         # earliest position
        kCGEventTapOptionDefault,      # modify mode (NOT listen-only)
        EVENT_MASK,
        event_handler,
        None,
    )
    if not tap:
        sys.stderr.write(
            "ERROR: CGEventTapCreate returned NULL.\n"
            "This means the Python interpreter does not have the required permissions.\n"
            "Grant BOTH of the following to the Python binary you're running:\n"
            "  System Settings → Privacy & Security → Accessibility\n"
            "  System Settings → Privacy & Security → Input Monitoring\n"
            f"Python binary: {sys.executable}\n"
        )
        sys.exit(2)

    src = CFMachPortCreateRunLoopSource(None, tap, 0)
    CFRunLoopAddSource(CFRunLoopGetCurrent(), src, kCFRunLoopCommonModes)
    CGEventTapEnable(tap, True)

    # Backstop thread for timeout-based release
    t = threading.Thread(target=backstop_loop, daemon=True)
    t.start()

    STATE.log.info("Event tap installed at HID level; entering run loop.")
    try:
        CFRunLoopRun()
    except KeyboardInterrupt:
        STATE.log.info("Stopped by user (Ctrl-C).")


if __name__ == "__main__":
    main()
