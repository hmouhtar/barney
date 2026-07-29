#!/usr/bin/env bash
# Starts Barney's INNER Docker daemon (privileged Docker-in-Docker).
#
# This is baked into the image at /usr/local/sbin (root-owned) and is the ONLY
# thing `node` may run as root, via a narrow NOPASSWD sudoers rule. That keeps
# the agent from getting a general root shell -- though under privileged DinD it
# can reach root via `docker run` anyway, so this is about tidiness, not a wall.
#
# dockerd needs root; the container entrypoint runs as node, hence the sudo.
set -uo pipefail

pgrep -x dockerd >/dev/null 2>&1 && exit 0   # already running

# A hard container restart kills dockerd without cleanup, leaving a stale pid
# file (and socket) that makes the next dockerd refuse to start with "pid file
# found". dockerd isn't running (checked above), so clear them.
rm -f /var/run/docker.pid /run/docker.pid /var/run/docker.sock 2>/dev/null

# /var/lib/docker is a named volume (see compose), so images persist across
# restarts and we avoid overlay2-on-overlay2 quirks. --group docker makes the
# socket group-owned so node (in the docker group) can talk to it without 666.
dockerd --group docker >/tmp/dockerd.log 2>&1 &

# Wait for the socket, then confirm.
for _ in $(seq 1 20); do [ -S /var/run/docker.sock ] && break; sleep 1; done
if docker version >/dev/null 2>&1; then
  echo "[barney] inner docker daemon up ($(docker --version 2>/dev/null))"
else
  echo "[barney] WARNING: inner dockerd failed to start (see /tmp/dockerd.log)"
fi
