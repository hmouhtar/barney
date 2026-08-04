#!/usr/bin/env bash
# Virtual desktop + headful Chrome. Idempotent: safe to re-run.
#
# Chrome runs on the Xvfb display rather than headless so the user can watch it
# work over noVNC and click along. Chrome's remote-debugging port is what
# chrome-devtools-mcp attaches to, so Barney drives this same visible browser
# instead of a second invisible one.
set -uo pipefail

DISPLAY_NUM=99
export DISPLAY=":${DISPLAY_NUM}"

alive() { pgrep -f "$1" >/dev/null 2>&1; }

alive "Xvfb :${DISPLAY_NUM}" || {
  Xvfb ":${DISPLAY_NUM}" -screen 0 1440x900x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
  sleep 1
}

alive "fluxbox" || fluxbox >/tmp/fluxbox.log 2>&1 &

alive "x11vnc" || {
  # -shared so several viewers can watch; -forever so it survives a disconnect.
  x11vnc -display ":${DISPLAY_NUM}" -forever -shared -nopw -quiet \
         -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  sleep 1
}

alive "websockify" || {
  # noVNC's web client, wrapped around the VNC port. 0.0.0.0 because Docker
  # forwards published ports to eth0, never to the container's loopback.
  websockify --web=/usr/share/novnc 0.0.0.0:6080 localhost:5900 \
    >/tmp/novnc.log 2>&1 &
}

alive "chromium.*remote-debugging" || {
  # The profile lives on the barney-home volume, so it OUTLIVES the container.
  # Chromium locks it with the hostname+pid that opened it, and a recreate gives
  # us a new hostname -- so the lock from the dead container looks live and
  # Chromium refuses to start ("profile appears to be in use ... on another
  # computer"). The desktop comes up, port 9222 never does, and Chrome MCP is
  # silently dead. We only reach here when no chromium is running, so any lock
  # present is by definition stale and safe to drop.
  rm -f "$HOME/.chrome-profile/SingletonLock" \
        "$HOME/.chrome-profile/SingletonCookie" \
        "$HOME/.chrome-profile/SingletonSocket"

  # --no-sandbox: Chrome's own sandbox needs privileges the container doesn't
  # grant. The container IS the sandbox here.
  # Closing the last tab takes the DevTools HTTP server down with it, so keep a
  # real start page rather than about:blank, which Chrome may treat as closable.
  chromium \
    --no-sandbox --disable-dev-shm-usage --disable-gpu \
    --remote-debugging-port=9222 \
    --remote-allow-origins='*' \
    --user-data-dir="$HOME/.chrome-profile" \
    --window-position=0,0 --window-size=1440,860 \
    --no-first-run --no-default-browser-check \
    "https://example.com" >/tmp/chromium.log 2>&1 &
  sleep 3
}

alive "kokoro.*tts.py|tts.py" || {
  # Prefer Barney's mounted TTS script so his edits apply on restart.
  KTTS=/opt/kokoro/tts.py
  [ -f /workspace/src/container/kokoro-tts.py ] && KTTS=/workspace/src/container/kokoro-tts.py
  /opt/kokoro/bin/python "$KTTS" >/tmp/kokoro.log 2>&1 &
}

# Whisper STT - transcribes the audio the phone records with getUserMedia.
alive "whisper.*stt.py|stt.py" || {
  WSTT=/opt/whisper/stt.py
  [ -f /workspace/src/container/whisper-stt.py ] && WSTT=/workspace/src/container/whisper-stt.py
  /opt/whisper/bin/python "$WSTT" >/tmp/whisper.log 2>&1 &
}

echo "[barney] desktop up - noVNC on :6080, Chrome debug on :9222, Kokoro on :8791, Whisper on :8792"
