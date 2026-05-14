#!/bin/bash
# One-time installer: copies the launchd plist to ~/Library/LaunchAgents and loads it.
# Run on your Mac from inside the repo:
#   bash setup.sh

set -euo pipefail

# Repo root = directory that contains this script
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Change LABEL to whatever filename you used for your local plist.
# (The plist file in $ROOT must be named "$LABEL.plist".)
LABEL="${DAILY_REPORT_LABEL:-com.daily-report}"

PLIST_SRC="$ROOT/$LABEL.plist"
PLIST_DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

# Auto-discover a plist if the default name is missing but exactly one
# com.*.daily-report.plist exists in the repo.
if [ ! -f "$PLIST_SRC" ]; then
    shopt -s nullglob
    candidates=("$ROOT"/com.*.daily-report.plist)
    if [ "${#candidates[@]}" -eq 1 ]; then
        PLIST_SRC="${candidates[0]}"
        LABEL="$(basename "$PLIST_SRC" .plist)"
        PLIST_DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
    fi
fi

if [ ! -f "$PLIST_SRC" ]; then
    echo "ERROR: $PLIST_SRC not found." >&2
    echo "       Create a plist (see README.md) or set DAILY_REPORT_LABEL." >&2
    exit 1
fi

if [ ! -f "$ROOT/config.json" ]; then
    echo "ERROR: $ROOT/config.json not found." >&2
    echo "       cp config.example.json config.json and fill it in." >&2
    exit 1
fi

# Tighten permissions on secrets
chmod 600 "$ROOT/config.json"
chmod 755 "$ROOT/daily_report.py"

mkdir -p "$HOME/Library/LaunchAgents"
cp "$PLIST_SRC" "$PLIST_DEST"

# Unload first (ignore errors if not yet loaded)
launchctl unload "$PLIST_DEST" 2>/dev/null || true
launchctl load   "$PLIST_DEST"

echo "Installed: $PLIST_DEST"
echo "Scheduled: weekdays at exactly 16:50 America/Toronto"
echo ""
echo "Useful commands (also see README.md):"
echo "  Preview only (no Slack post):       /usr/bin/python3 $ROOT/daily_report.py --dry-run"
echo "  Preview without LLM rewrite:        /usr/bin/python3 $ROOT/daily_report.py --dry-run --no-llm"
echo "  Run once now (real post):           /usr/bin/python3 $ROOT/daily_report.py"
echo "  Run as test (real, [TEST] tag):     /usr/bin/python3 $ROOT/daily_report.py --test"
echo "  Pause schedule:                     launchctl unload $PLIST_DEST"
echo "  Resume schedule:                    launchctl load $PLIST_DEST"
echo "  Verify job is loaded:               launchctl list | grep daily-report"
echo "  Tail logs:                          tail -f $ROOT/daily_report.log"
