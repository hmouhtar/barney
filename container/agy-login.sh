#!/usr/bin/env bash
set -euo pipefail

ADDRESS_FILE="$HOME/.barney/agy-dbus-address"
if [ ! -s "$ADDRESS_FILE" ]; then
  echo "AGY D-Bus session is unavailable. Restart the updated Barney container first." >&2
  exit 1
fi
export DBUS_SESSION_BUS_ADDRESS="$(cat "$ADDRESS_FILE")"
# AGY prints a manual OAuth URL and code prompt when it detects a remote shell.
export SSH_CONNECTION="${SSH_CONNECTION:-docker 0 docker 0}"
exec agy
