#!/bin/bash
# Sticky Modifier Watchdog uninstaller.
set -euo pipefail

INSTALL_DIR="$HOME/Library/Application Support/sticky-modifier-watchdog"
LAUNCH_AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST_NAME="com.user.stickymodwatchdog.plist"
PLIST_DST="$LAUNCH_AGENT_DIR/$PLIST_NAME"

if [[ -f "$PLIST_DST" ]]; then
    echo "Unloading and removing LaunchAgent ..."
    launchctl unload "$PLIST_DST" 2>/dev/null || true
    rm -f "$PLIST_DST"
fi

if [[ -d "$INSTALL_DIR" ]]; then
    echo "Removing $INSTALL_DIR ..."
    rm -rf "$INSTALL_DIR"
fi

echo "Done. Logs left in place at:"
echo "  $HOME/Library/Logs/sticky-modifier-watchdog.log"
echo "  $HOME/Library/Logs/sticky-modifier-watchdog.stdout.log"
echo "  $HOME/Library/Logs/sticky-modifier-watchdog.stderr.log"
echo "  $HOME/.config/sticky-modifier-watchdog/config.json"
echo "Delete those manually if you want a fully clean removal."
