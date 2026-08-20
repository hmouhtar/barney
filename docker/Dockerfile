# Barney's image definition.
#
# This file is bind-mounted into the container at /workspace/docker, so Barney
# can edit it himself. Changes only take effect when a human runs
# `docker compose up -d --build` on the host -- that build step is the review
# gate. Read the diff before you run it: an agent with permissions skipped can
# bake anything in here, including a rewrite of the token gate on the
# internet-facing channel server.
FROM node:24-bookworm-slim

# Core dev toolchain available to the agent inside the sandbox.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git gnupg less procps unzip zip \
      ripgrep jq tmux vim nano openssh-client \
      python3 python3-pip python3-venv \
      build-essential \
  && rm -rf /var/lib/apt/lists/*

# Virtual desktop: Xvfb is the screen, fluxbox gives Chrome a window manager
# (without one, dialogs and popups misbehave), x11vnc shares the screen, and
# noVNC serves it to a browser over HTTP so the user can watch AND click.
RUN apt-get update && apt-get install -y --no-install-recommends \
      xvfb fluxbox x11vnc novnc websockify \
      chromium \
      espeak-ng libespeak-ng1 \
      fonts-liberation fonts-noto-color-emoji \
  && rm -rf /var/lib/apt/lists/*

# GitHub CLI.
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
  && echo "deb [signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
  && apt-get update && apt-get install -y --no-install-recommends gh \
  && rm -rf /var/lib/apt/lists/*

RUN npm install -g @anthropic-ai/claude-code

# Bitwarden CLI, for the assistant's own credential vault.
# Baked into the image so a container rebuild can't wipe it - the vault state
# in ~/.config/Bitwarden CLI persists on a volume, but the `bw` binary lived
# only in a per-user npm prefix and was lost on rebuild. Installed system-wide
# here so it's on PATH for the `node` user without a reinstall.
RUN npm install -g @bitwarden/cli

# uv, for Python projects.
RUN curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin sh

# Bun. Required by Anthropic's official Telegram channel plugin, whose MCP server
# runs on it -- without Bun on PATH the channel silently never connects.
RUN curl -fsSL https://bun.sh/install | BUN_INSTALL=/usr/local bash

# Kokoro TTS: natural-sounding speech on CPU, no API key, no cloud. Replaces
# the phone browser's robotic speechSynthesis voice. ~353MB of model weights.
RUN python3 -m venv /opt/kokoro \
  && /opt/kokoro/bin/pip install --no-cache-dir kokoro-onnx soundfile flask
RUN mkdir -p /opt/kokoro/models \
  && curl -fsSL -o /opt/kokoro/models/kokoro-v1.0.onnx \
       https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx \
  && curl -fsSL -o /opt/kokoro/models/voices-v1.0.bin \
       https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin

# Whisper STT: transcribes audio the phone records with getUserMedia+MediaRecorder.
# This is the ONLY way to have voice both ways on iOS -- getUserMedia coexists with
# audio playback (video calls prove it), unlike webkitSpeechRecognition which goes
# permanently deaf after any playback. faster-whisper pulls PyAV, which bundles
# ffmpeg, so it decodes the mp4/AAC that iOS Safari's MediaRecorder produces.
# Model pre-downloaded so the first press doesn't stall on a fetch.
RUN python3 -m venv /opt/whisper \
  && /opt/whisper/bin/pip install --no-cache-dir faster-whisper flask \
  && /opt/whisper/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='/opt/whisper/models')"

# Tailscale, so a phone on the tailnet can SSH straight into this container
# (Tailscale SSH -- tailscaled is the SSH server, no sshd, no keys). tailscaled
# is started AS ROOT by the host-side `barney tailscale` command via
# `docker exec -u root`, deliberately NOT from the entrypoint (which runs as
# node) and with NO sudo in this image: the agent cannot start, stop, or
# reconfigure it, and the root-owned control socket keeps the `tailscale` CLI
# off-limits to it too. Userspace networking mode: no TUN device, no extra
# capabilities, and no SOCKS proxy -- the tailnet can reach in, but processes
# in here get no route out to your other tailnet devices.
RUN curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.noarmor.gpg \
      -o /usr/share/keyrings/tailscale-archive-keyring.gpg \
  && echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian bookworm main" \
      > /etc/apt/sources.list.d/tailscale.list \
  && apt-get update && apt-get install -y --no-install-recommends tailscale \
  && rm -rf /var/lib/apt/lists/*

# Docker-in-Docker: Barney's OWN daemon (daemon + CLI + containerd + runc), so it
# can build images and run per-project stacks. The container is privileged (see
# compose) and the daemon runs as root; a NARROW sudoers rule lets the node
# entrypoint start the one root-owned starter script (baked here, not in the
# agent-writable mount). node joins the docker group to reach the socket.
RUN apt-get update && apt-get install -y --no-install-recommends docker.io sudo \
  && rm -rf /var/lib/apt/lists/* \
  && groupadd -f docker && usermod -aG docker node
COPY container/barney-dockerd.sh /usr/local/sbin/barney-dockerd
RUN chmod 0755 /usr/local/sbin/barney-dockerd \
  && echo 'node ALL=(root) NOPASSWD: /usr/local/sbin/barney-dockerd' > /etc/sudoers.d/barney-dockerd \
  && chmod 0440 /etc/sudoers.d/barney-dockerd

# docker buildx, as a CLI plugin on the inner daemon. Debian's docker.io ships no
# buildx, and DDEV v1.25.1+ refuses to build project images without 0.17.0 or
# later, so `ddev start` fails at the first build without this.
RUN ARCH="$(dpkg --print-architecture)" \
  && mkdir -p /usr/local/lib/docker/cli-plugins \
  && curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
     "https://github.com/docker/buildx/releases/download/v0.35.0/buildx-v0.35.0.linux-${ARCH}" \
  && chmod 0755 /usr/local/lib/docker/cli-plugins/docker-buildx

# DDEV, for running the user's WordPress/Drupal/PHP stacks inside the sandbox.
# Its own tarball carries mkcert, which DDEV uses to issue local TLS certs.
# DDEV warns that Docker 20.10 (what bookworm's docker.io provides) is below its
# supported 25.0, but it was verified working here regardless: a project starts,
# builds its images, and the router comes up. Treat the warning as advisory.
RUN ARCH="$(dpkg --print-architecture)" \
  && DDEV_VERSION=1.25.3 \
  && curl -fsSL -o /tmp/ddev.tar.gz \
     "https://github.com/ddev/ddev/releases/download/v${DDEV_VERSION}/ddev_linux-${ARCH}.v${DDEV_VERSION}.tar.gz" \
  && mkdir -p /tmp/ddev \
  && tar -xzf /tmp/ddev.tar.gz -C /tmp/ddev \
  && install -m 0755 /tmp/ddev/ddev /tmp/ddev/ddev-hostname /tmp/ddev/mkcert /usr/local/bin/ \
  && rm -rf /tmp/ddev /tmp/ddev.tar.gz

# gVisor (runsc): the sandbox runtime for the PixelHawk "AI workflows" browser
# AGENTS, which drive untrusted web content and so must run kernel-isolated. It
# is registered as a Docker runtime on Barney's INNER daemon, so a run can be
# launched with `docker run --runtime=runsc ...` and gets its own guest kernel
# (gVisor's userspace kernel) instead of sharing the host's. Installed via
# gVisor's official checksum-verified method for the build arch (aarch64/x86_64);
# systrap platform needs no hardware virtualization (works KVM-less, nested).
# NOTE: --ignore-cgroups is required ONLY because this image itself runs as a
# nested cgroup-v2 container; on a real bare-metal host drop it to regain
# per-sandbox resource limits.
RUN ARCH="$(uname -m)" \
  && URL="https://storage.googleapis.com/gvisor/releases/release/latest/${ARCH}" \
  && curl -fsSL -o /tmp/runsc "${URL}/runsc" \
  && curl -fsSL -o /tmp/runsc.sha512 "${URL}/runsc.sha512" \
  && curl -fsSL -o /tmp/containerd-shim-runsc-v1 "${URL}/containerd-shim-runsc-v1" \
  && curl -fsSL -o /tmp/containerd-shim-runsc-v1.sha512 "${URL}/containerd-shim-runsc-v1.sha512" \
  && ( cd /tmp && sha512sum -c runsc.sha512 && sha512sum -c containerd-shim-runsc-v1.sha512 ) \
  && chmod a+rx /tmp/runsc /tmp/containerd-shim-runsc-v1 \
  && mv /tmp/runsc /tmp/containerd-shim-runsc-v1 /usr/local/bin/ \
  && rm -f /tmp/runsc.sha512 /tmp/containerd-shim-runsc-v1.sha512
RUN mkdir -p /etc/docker \
  && printf '%s\n' \
     '{' \
     '  "runtimes": {' \
     '    "runsc": {' \
     '      "path": "/usr/local/bin/runsc",' \
     '      "runtimeArgs": ["--platform=systrap", "--ignore-cgroups"]' \
     '    }' \
     '  }' \
     '}' > /etc/docker/daemon.json

# Claude Code refuses --dangerously-skip-permissions as root, so we run as the
# stock non-root `node` user. This is the reason the flag is safe to use here.
RUN mkdir -p /workspace && chown -R node:node /workspace

# Baked fallback copies of everything Barney can edit. These are used ONLY if
# the source mount at /workspace/src is absent. In normal operation the live
# mounted source wins, so edits apply on a restart with no rebuild.
COPY --chown=node:node container/ /opt/barney/container/
COPY --chown=node:node config/ /opt/barney/config/
COPY --chown=node:node channel/ /opt/barney/channel/
RUN chmod +x /opt/barney/container/*.sh /opt/barney/config/hooks/*.py \
    && cp /opt/barney/container/kokoro-tts.py /opt/kokoro/tts.py \
    && cp /opt/barney/container/whisper-stt.py /opt/whisper/stt.py \
    && cd /opt/barney/channel && npm install --omit=dev --no-audit --no-fund \
    && chmod -R a+rX /opt/barney/channel

# Thin shims on PATH. Each prefers the mounted source (so Barney's edits apply
# on the next restart) and falls back to the baked copy if unmounted.
RUN for s in entrypoint barney-session desktop; do \
      printf '#!/usr/bin/env bash\nfor b in /workspace/src /opt/barney; do [ -f "$b/container/%s.sh" ] && exec bash "$b/container/%s.sh" "$@"; done\nexec "$@"\n' "$s" "$s" \
        > /usr/local/bin/$s.sh && chmod +x /usr/local/bin/$s.sh; \
    done

USER node
WORKDIR /workspace

# NOTE: do not set CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC here. It blocks the
# feature-flag fetch that gates the channels research preview, and channels are
# how voice reaches this container.
ENV BARNEY_HOME=/home/node/.barney \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    DISPLAY=:99 \
    CHROME_BIN=/usr/bin/chromium

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["sleep", "infinity"]
