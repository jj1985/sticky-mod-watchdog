# Sticky Modifier Watchdog

A small macOS daemon that fixes the **stuck-Ctrl bug** in Splashtop and similar remote-desktop tools, where the host loses track of a Ctrl key-up across focus changes and starts decorating every mouse / scroll event with a phantom Ctrl bit. Click-to-focus suddenly turns into Ctrl-click (context menu), scrolling turns into zoom, and the only way out is to physically tap Ctrl on the host's keyboard.

This watchdog installs an HID-level event tap, tracks your *real* modifier state, and **strips phantom modifier bits off individual events in real time** — before they ever reach the focused application. A timeout-based backstop catches anything the event-level stripper misses.

It's targeted at Ctrl by default (the most common offender on Splashtop), but works for any of `shift`, `control`, `option`, `command`, `fn`.

---

## How it works

1. **HID-level event tap.** On startup, the script installs a `CGEventTapCreate` at `kCGHIDEventTap` — the lowest-level userspace tap macOS exposes without a kernel extension. The tap sees every keyboard, mouse, and scroll event, real or synthetic, regardless of focused app.

2. **Real-state tracking.** The script watches `flagsChanged` events that carry a *modifier* keycode (Ctrl = keycodes 59/62, Shift = 56/60, etc.). Those events tell us when you actually press or release a modifier on a real keyboard. From them, the script maintains a `down_since` timestamp for each monitored modifier.

3. **Per-event phantom stripping.** For every event passing through the tap, the script reads its modifier-flag bitmask. If a tracked modifier bit is set on the event but `down_since` says that modifier is **not** currently held, the bit is phantom — the script clears it with `CGEventSetFlags` before the event propagates. The focused app sees the event without the bogus modifier.

4. **Timeout backstop.** A background thread checks every 500 ms whether any modifier has been "believed down" longer than the configured threshold (default 5 s). If so, it posts synthetic key-ups for both the left and right keycodes and clears the state. This handles the rare case where a synthetic flagsChanged event from the remote-desktop client itself flips our believed state to down with no matching release.

The result: phantom Ctrl is stripped event-by-event with no perceptible delay, and even pathological cases are recovered within `threshold_seconds`.

## Privacy

The tap is at the HID layer and structurally sees every event, but the script only ever inspects:

- Event type (key down / key up / flags changed / mouse / scroll)
- The modifier-flag bitmask
- The keycode field, **and only against the modifier-key keycode list** (55, 54, 56, 58–63) — character keycodes are never read

The log records modifier names, timestamps, durations, and counts — never typed text.

The only events the script *posts* are synthetic key-ups for modifier keys (during a backstop release). It never injects character keys, mouse clicks, or anything else.

## Files

| File | Purpose |
|---|---|
| `watchdog.py` | The daemon itself. |
| `com.user.stickymodwatchdog.plist` | LaunchAgent template; placeholders are filled in by `install.sh`. |
| `install.sh` | Installs the script, installs `pyobjc-framework-Quartz`, renders the plist, loads the agent. |
| `uninstall.sh` | Reverses the install. |

---

## Install

### Requirements

- macOS (tested on 14+; should work on 12+).
- Python 3 in `PATH` (`brew install python` works fine).
- Permission to grant Accessibility + Input Monitoring to a Python interpreter.

### 1. Try it in the foreground first

Always run it manually once before installing as a daemon — that's how you grant permissions and confirm the bug is fixed.

```bash
git clone https://github.com/jj1985/sticky-mod-watchdog.git
cd sticky-mod-watchdog

# One-time install of the only Python dep
pip3 install --user pyobjc-framework-Quartz

# Run with verbose logging and a tight 3s backstop for testing
python3 watchdog.py --verbose --threshold 3
```

The first run will almost certainly fail with:

```
ERROR: CGEventTapCreate returned NULL.
This means the Python interpreter does not have the required permissions.
Grant BOTH of the following to the Python binary you're running:
  System Settings → Privacy & Security → Accessibility
  System Settings → Privacy & Security → Input Monitoring
Python binary: /opt/homebrew/bin/python3.12
```

Do exactly what it says:

1. **System Settings → Privacy & Security → Accessibility** → click `+`, navigate to and add the Python binary printed in the error. Toggle it on.
2. **Same dialog → Input Monitoring** → add the same Python binary. Toggle on.
3. Re-run `python3 watchdog.py --verbose --threshold 3`.

You should now see a startup line like:

```
v2 started. threshold=3.00s monitoring=['control'] tap=HID log=...
Event tap installed at HID level; entering run loop.
```

Reproduce the stuck-Ctrl symptom over Splashtop. As soon as the host posts the first phantom-Ctrl event, you should see:

```
Stripped phantom control flag from event (burst: 1 events; total this session: 1)
```

…and clicks/scrolls return to normal behavior immediately. Stop the foreground run with Ctrl-C.

### 2. Install as a LaunchAgent

```bash
chmod +x install.sh uninstall.sh
./install.sh
```

The installer:

- Installs `pyobjc-framework-Quartz` for the chosen Python (auto-detected; override with `PYTHON=/path/to/python3 ./install.sh`).
- Copies `watchdog.py` to `~/Library/Application Support/sticky-modifier-watchdog/`.
- Renders `com.user.stickymodwatchdog.plist` with the resolved paths and installs it to `~/Library/LaunchAgents/`.
- `launchctl load -w` it (autostarts at every login from now on).

**The agent will inherit the same permissions you granted in step 1** — but only if the LaunchAgent is invoking the *same* Python binary you granted them to. If the installer picks a different `python3` than the one you tested with, the agent will fail to install the tap. Override with `PYTHON=/path/to/python3 ./install.sh`.

### 3. Verify

```bash
# Should show the agent (PID, exit code 0):
launchctl list | grep stickymodwatchdog

# Tail the log:
tail -f ~/Library/Logs/sticky-modifier-watchdog.log
```

You should see the `v2 started` line. Trigger phantom Ctrl over Splashtop; watch for `Stripped phantom control flag` lines.

---

## Configuration

A default config is written on first run to:

```
~/.config/sticky-modifier-watchdog/config.json
```

```json
{
  "threshold_seconds": 5.0,
  "monitor_modifiers": ["control"],
  "log_path": "~/Library/Logs/sticky-modifier-watchdog.log",
  "verbose": false,
  "phantom_log_throttle_seconds": 1.0
}
```

| Key | Meaning |
|---|---|
| `threshold_seconds` | Backstop only — how long a modifier may be "believed down" before the script posts synthetic key-ups for it. The per-event stripper runs continuously and isn't gated by this. 3–5 s is a sensible range. |
| `monitor_modifiers` | Which modifiers to actively monitor and strip phantoms from. Allowed: `control`, `shift`, `option`, `command`, `fn`. Default `["control"]`. |
| `log_path` | Where the script logs to. `~` is expanded. |
| `verbose` | Log every observed modifier down/up transition (DEBUG level). Noisy; useful for diagnosing. |
| `phantom_log_throttle_seconds` | When stripping a burst of phantom flags, only emit one log line per modifier per this interval. The full count is included in the line. Prevents log spam. |

After editing, reload the agent:

```bash
PLIST=~/Library/LaunchAgents/com.user.stickymodwatchdog.plist
launchctl unload "$PLIST" && launchctl load -w "$PLIST"
```

CLI overrides (when running manually):

```bash
python3 watchdog.py --threshold 3 --monitor control,shift --verbose
```

### Choosing what to monitor

- **`control` (default):** safe and recommended. The phantom-stripper only strips Ctrl bits when no Ctrl key is actually held, so legitimate Ctrl-click / Ctrl-scroll keep working. The backstop releases stuck Ctrl after `threshold_seconds`.
- **`shift`:** safe to add if Shift sticks. Per-event stripping is exact (won't fire while you're holding Shift), so drag-selecting a long range is unaffected.
- **`option`, `command`:** add if those modifiers exhibit the bug. Same guarantee.
- **`fn`:** rarely needed; only if your hardware fn key is involved.

The per-event stripper is precise — it consults the believed real state on every event — so adding more modifiers to the watch list doesn't introduce false positives during normal use. The only risk is the backstop: if the script's believed state ever ends up "stuck down" (e.g. a synthetic flagsChanged came through that we couldn't distinguish from a real one), the backstop will release it after `threshold_seconds`. For Shift / Option / Command that means a legitimate hold longer than the threshold could be cut off. Bump the threshold higher if you commonly hold those modifiers a long time.

---

## Tuning the threshold

`threshold_seconds` only affects the backstop. The per-event stripper runs continuously regardless.

- **5 s (default):** safe. Won't interrupt normal modifier-shortcut use; recovers from any state desync within 5 s.
- **3 s:** more aggressive. Use if you want faster recovery and rarely hold non-Ctrl modifiers for more than ~2 s.
- **2 s and lower:** only sensible if `monitor_modifiers` is `["control"]` and you never deliberately hold Ctrl.
- **10 s+:** very conservative. Use if you find the backstop firing during legitimate long modifier holds.

---

## Uninstall

```bash
./uninstall.sh
```

Removes the LaunchAgent and the installed copy of the script. Logs and config are left in place; the uninstaller prints their paths so you can delete them manually.

---

## Notes & known limitations

- This is a workaround, not a fix for the underlying Splashtop bug. The right long-term fix is for Splashtop to send a release-all-modifiers event on focus loss/gain. File a support request with them too.
- The HID event tap is the lowest-level tap macOS exposes without a DriverKit kernel extension. If something else (e.g. an IOHID-level driver) injects events strictly below this layer, we won't see them — but in practice this is fine. Karabiner-Elements operates at the IOHID layer, so the watchdog and Karabiner mostly coexist; if you see weirdness, disable one to isolate.
- Per-event stripping uses `CGEventSetFlags` to clear the phantom bit. Apps see the modified event as if the bit had never been set; there's no flicker or transient state.
- We can't perfectly distinguish "real" vs "synthetic" `flagsChanged` events at the HID layer — both look the same to a tap. The backstop exists specifically to recover from the case where a synthetic flagsChanged from the remote desktop client flips our believed state to "down" with no matching release.
- The script's believed state is per-process and resets on restart. If you reload the agent while you're literally holding Ctrl, the script will think Ctrl is up until you release-and-press it, and during that window per-event stripping won't fire. Releasing once after a reload fixes it.

---

## Troubleshooting

**`ERROR: CGEventTapCreate returned NULL` at startup.**
Permissions. Grant **both** Accessibility and Input Monitoring to the *exact* Python binary printed in the error message, then restart. The agent uses the same Python binary as the installer; if you've granted permissions to a different python, things won't work.

**Agent loads but stuck-Ctrl still happens.**
1. Check `~/Library/Logs/sticky-modifier-watchdog.stderr.log` for the `CGEventTapCreate returned NULL` error — same fix as above.
2. Check the main log (`~/Library/Logs/sticky-modifier-watchdog.log`) for the `v2 started` and `Event tap installed at HID level` lines. If those are missing, the agent isn't actually running — `launchctl list | grep stickymodwatchdog` and check the exit code.
3. If the agent is running and the log shows tap-installed but you don't see `Stripped phantom` lines when the symptom occurs, the events causing the problem might be coming through with a *real* Ctrl flag from a Ctrl-down that the script *did* observe. Try `--verbose` to see modifier transitions and confirm.

**Agent dies immediately after launch.**
Almost always pyobjc not installed for the Python the LaunchAgent is invoking. The installer attempts `pip install --user pyobjc-framework-Quartz`, but if your default `python3` is unusual (e.g. an Anaconda binary), the install may have gone to a different site-packages. Easiest fix: `PYTHON=/path/to/python3 ./install.sh` to force a specific interpreter, then re-grant permissions to that interpreter.

**Backstop fires during legitimate modifier use.**
Bump `threshold_seconds` higher and reload. The per-event stripper is independent of this and won't be affected.

**Want to disable temporarily.**
```bash
launchctl unload ~/Library/LaunchAgents/com.user.stickymodwatchdog.plist
```
Re-enable:
```bash
launchctl load -w ~/Library/LaunchAgents/com.user.stickymodwatchdog.plist
```

---

## License

MIT. See [LICENSE](LICENSE).
