#!/bin/bash
# Sticky Modifier Watchdog installer.
# Copies the script into ~/Library/Application Support, installs the LaunchAgent,
# and loads it. Idempotent — safe to re-run.
set -euo pipefail

cd "$(dirname "$0")"

INSTALL_DIR="$HOME/Library/Application Support/sticky-modifier-watchdog"
LAUNCH_AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST_NAME="com.user.stickymodwatchdog.plist"
PLIST_DST="$LAUNCH_AGENT_DIR/$PLIST_NAME"

# Resolve a usable Python.
PYTHON="${PYTHON:-$(command -v python3 || true)}"
if [[ -z "$PYTHON" ]]; then
    echo "ERROR: python3 not found in PATH. Install Python 3 (e.g. 'brew install python') and re-run." >&2
    exit 1
fi
echo "Using Python: $PYTHON"

# Verify pyobjc Quartz is importable; install if not.
if ! "$PYTHON" -c "import Quartz" 2>/dev/null; then
    echo "Installing pyobjc-framework-Quartz for $PYTHON ..."
    "$PYTHON" -m pip install --user pyobjc-framework-Quartz
fi

# Create install dir, copy script.
mkdir -p "$INSTALL_DIR"
cp -f watchdog.py "$INSTALL_DIR/watchdog.py"
chmod +x "$INSTALL_DIR/watchdog.py"
echo "Installed script to: $INSTALL_DIR/watchdog.py"

# Render plist with substitutions.
mkdir -p "$LAUNCH_AGENT_DIR"
sed \
    -e "s|__PYTHON__|$PYTHON|g" \
    -e "s|__SCRIPT__|$INSTALL_DIR/watchdog.py|g" \
    -e "s|__HOME__|$HOME|g" \
    -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    "$PLIST_NAME" > "$PLIST_DST"
echo "Installed LaunchAgent to: $PLIST_DST"

# (Re)load the agent.
if launchctl list | grep -q com.user.stickymodwatchdog; then
    echo "Unloading existing agent ..."
    launchctl unload "$PLIST_DST" || true
fi
launchctl load -w "$PLIST_DST"
echo "Agent loaded."

cat <<EOF

Done. The watchdog should now be running and will auto-start at login.

NEXT STEPS — you almost certainly need to grant permissions:
  1. Open System Settings → Privacy & Security → Accessibility.
     Add (or enable) the Python interpreter at:
       $PYTHON
  2. Same dialog, but → Input Monitoring. Add the same Python interpreter.
  3. After granting, restart the agent:
       launchctl unload "$PLIST_DST"
       launchctl load -w  "$PLIST_DST"

VERIFY:
  tail -f "\$HOME/Library/Logs/sticky-modifier-watchdog.log"
  # You should see the "Started." line and (when triggered) "Released stuck control".

CONFIGURE:
  Edit ~/.config/sticky-modifier-watchdog/config.json
  Then: launchctl unload "$PLIST_DST" && launchctl load -w "$PLIST_DST"

UNINSTALL:
  ./uninstall.sh
EOF
