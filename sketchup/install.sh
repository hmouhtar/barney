#!/usr/bin/env bash
# Installs Barney's SketchUp bridge on the Mac. Run it on the host, not in the
# container. It is safe to run again.
#
# 1. Creates the shared token at workspace/.sketchup/token (mode 600). The
#    container sees the same file at /workspace/.sketchup/token.
# 2. Copies the plugin loader into SketchUp's Plugins folder.
#
# Restart SketchUp after the first install. Later edits to
# sketchup/plugin/barney_sketchup/server.rb need only a "reload" request.
#
# Usage: sketchup/install.sh [SketchUp version, default 2026]
set -euo pipefail

VERSION="${1:-2026}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGINS="$HOME/Library/Application Support/SketchUp $VERSION/SketchUp/Plugins"
SERVER="$ROOT/sketchup/plugin/barney_sketchup/server.rb"
SHARED="$ROOT/workspace/.sketchup"

[ "$(uname)" = Darwin ] || { echo "Run this on the Mac, not in the container." >&2; exit 1; }
[ -d "$PLUGINS" ] || { echo "No SketchUp $VERSION Plugins folder at $PLUGINS." >&2; exit 1; }

mkdir -p "$SHARED"
chmod 700 "$SHARED"
if [ ! -s "$SHARED/token" ]; then
  ( umask 077; openssl rand -hex 32 > "$SHARED/token" )
  echo "Created $SHARED/token"
fi
chmod 600 "$SHARED/token"

sed "s|__SERVER_PATH__|$SERVER|" "$ROOT/sketchup/plugin/barney_sketchup.rb" > "$PLUGINS/barney_sketchup.rb"
echo "Installed $PLUGINS/barney_sketchup.rb"
echo "Restart SketchUp $VERSION to start the bridge."
