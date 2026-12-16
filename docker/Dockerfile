# Barney's image definition.
#
# This file is bind-mounted into the container at /workspace/src/docker, so Barney
# can edit it himself. Changes only take effect when a human runs
# `docker compose up -d --build` on the host -- that build step is the review
# gate. Read the diff before you run it: an agent with permissions skipped can
# bake anything in here.
FROM node:26-bookworm-slim

# Core dev toolchain available to the agent inside the sandbox.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git gnupg less procps unzip zip \
      ripgrep jq tmux vim nano openssh-client \
      dbus-x11 gnome-keyring \
      python3 python3-pip python3-venv \
      build-essential \
  && rm -rf /var/lib/apt/lists/*

# Virtual desktop: Xvfb is the screen, fluxbox gives Chrome a window manager
# (without one, dialogs and popups misbehave), x11vnc shares the screen, and
# noVNC serves it to a browser over HTTP so the user can watch AND click.
RUN apt-get update && apt-get install -y --no-install-recommends \
      xvfb fluxbox x11vnc novnc websockify \
      chromium \
      fonts-liberation fonts-noto-color-emoji \
  && rm -rf /var/lib/apt/lists/*

# GitHub CLI.
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
  && echo "deb [signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
  && apt-get update && apt-get install -y --no-install-recommends gh \
  && rm -rf /var/lib/apt/lists/*

ARG CLAUDE_VERSION=2.1.303
ARG CODEX_VERSION=0.177.4
RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_VERSION} @openai/codex@${CODEX_VERSION}

# Antigravity CLI (agy), Google's current terminal agent CLI. The official
# installer verifies the downloaded release with the published SHA-512 hash.
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin

# OpenCode CLI. Its saved Zen credential gives Hermes the opencode-zen provider.
RUN curl -fsSL https://opencode.ai/install | bash \
  && install -m 0755 /root/.opencode/bin/opencode /usr/local/bin/opencode

# Bitwarden CLI, for the assistant's own credential vault.
# Baked into the image so a container rebuild can't wipe it - the vault state
# in ~/.config/Bitwarden CLI persists on a volume, but the `bw` binary lived
# only in a per-user npm prefix and was lost on rebuild. Installed system-wide
# here so it's on PATH for the `node` user without a reinstall.
RUN npm install -g @bitwarden/cli

# uv, for Python projects.
RUN curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin sh

# Hermes Agent and the Antigravity provider. Both source trees are pinned so a
# rebuild cannot silently install a different gateway or provider.
ARG HERMES_COMMIT=d923a5eb487a17c0a68801bba9ef0f56c81040a8
ARG HERMES_ANTIGRAVITY_COMMIT=ae8797100786b136449203a6864c458a26d6acc0
RUN git init /opt/hermes \
  && git -C /opt/hermes remote add origin https://github.com/NousResearch/hermes-agent.git \
  && git -C /opt/hermes fetch --depth 1 origin "${HERMES_COMMIT}" \
  && git -C /opt/hermes checkout --detach FETCH_HEAD \
  && git init /opt/hermes-antigravity-provider \
  && git -C /opt/hermes-antigravity-provider remote add origin https://github.com/Aryan-Pardeshi/hermes-antigravity-provider.git \
  && git -C /opt/hermes-antigravity-provider fetch --depth 1 origin "${HERMES_ANTIGRAVITY_COMMIT}" \
  && git -C /opt/hermes-antigravity-provider checkout --detach FETCH_HEAD
# Hermes pins Python 3.14, which uv downloads. Keep that interpreter outside
# /root so the node user can run the virtual environment.
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN cd /opt/hermes \
  && UV_PROJECT_ENVIRONMENT=/opt/hermes/.venv uv sync --frozen --extra all --extra messaging \
  && uv pip install --python /opt/hermes/.venv/bin/python --no-cache-dir \
       -e /opt/hermes-antigravity-provider \
  && ln -s /opt/hermes/.venv/bin/hermes /usr/local/bin/hermes \
  && ln -s /opt/hermes/.venv/bin/hermes-antigravity /usr/local/bin/hermes-antigravity \
  && printf 'docker\n' > /opt/hermes/.install_method

# Tailscale SSH uses tailscaled as its server. The entrypoint starts the
# userspace daemon as node, with state and socket in /workspace/.tailscale.
# The agent can reconfigure that daemon.
RUN curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.noarmor.gpg \
      -o /usr/share/keyrings/tailscale-archive-keyring.gpg \
  && echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian bookworm main" \
      > /etc/apt/sources.list.d/tailscale.list \
  && apt-get update && apt-get install -y --no-install-recommends tailscale \
  && rm -rf /var/lib/apt/lists/*

# cloudflared runs the optional desktop connector (container/desk-tunnel.sh).
RUN curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg \
      -o /usr/share/keyrings/cloudflare-main.gpg \
  && echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared bookworm main" \
      > /etc/apt/sources.list.d/cloudflared.list \
  && apt-get update && apt-get install -y --no-install-recommends cloudflared \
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

# gVisor (runsc): an optional sandbox runtime for browser agents that
# process untrusted web content. The nested Docker daemon registers it
# as a runtime. Use `docker run --runtime=runsc ...` to launch a container
# with its own guest kernel
# (gVisor's userspace kernel) instead of sharing the host's. Installed via
# gVisor's official checksum-verified method for the build arch (aarch64/x86_64);
# systrap platform needs no hardware virtualization (works KVM-less, nested).
# NOTE: --ignore-cgroups is required ONLY because this image itself runs as a
# nested cgroup-v2 container; on a real bare-metal host drop it to regain
# per-sandbox resource limits.
RUN apt-get update && apt-get install -y --no-install-recommends zstd \
  && rm -rf /var/lib/apt/lists/* \
  && ARCH="$(uname -m)" \
  && URL="https://storage.googleapis.com/gvisor/releases/release/latest/${ARCH}" \
  && curl -fsSL -o /tmp/gvisor.tar.zstd "${URL}/gvisor.tar.zstd" \
  && curl -fsSL -o /tmp/gvisor.tar.zstd.sha512 "${URL}/gvisor.tar.zstd.sha512" \
  && ( cd /tmp && sha512sum -c gvisor.tar.zstd.sha512 ) \
  && tar --zstd -xf /tmp/gvisor.tar.zstd -C /usr/local/bin \
  && rm -f /tmp/gvisor.tar.zstd /tmp/gvisor.tar.zstd.sha512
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
# stock non-root `node` user. This does not isolate a privileged Docker member.
RUN mkdir -p /workspace && chown -R node:node /workspace

# Baked fallback copies of everything Barney can edit. These are used ONLY if
# the source mount at /workspace/src is absent. In normal operation the live
# mounted source wins, so edits apply on a restart with no rebuild.
COPY --chown=node:node container/ /opt/barney/container/
COPY --chown=node:node config/ /opt/barney/config/
RUN chmod +x /opt/barney/container/*.sh

# Thin shims on PATH. Each prefers the mounted source (so Barney's edits apply
# on the next restart) and falls back to the baked copy if unmounted.
RUN for s in entrypoint desktop; do \
      printf '#!/usr/bin/env bash\nfor b in /workspace/src /opt/barney; do [ -f "$b/container/%s.sh" ] && exec bash "$b/container/%s.sh" "$@"; done\nexec "$@"\n' "$s" "$s" \
        > /usr/local/bin/$s.sh && chmod +x /usr/local/bin/$s.sh; \
    done

# Isolate AGY continuations, convert cumulative usage to request deltas, avoid
# repeated tool schemas, exclude AGY's inherited MCP tools, and fail once when
# AGY reports success without usable output.
# Keep this late in the image so patch iterations do not
# invalidate the large browser and sandbox layers above.
COPY patches/hermes-antigravity-context-continuity.patch /tmp/hermes-antigravity-context-continuity.patch
COPY patches/hermes-antigravity-headless-permissions.patch /tmp/hermes-antigravity-headless-permissions.patch
RUN git -C /opt/hermes-antigravity-provider apply /tmp/hermes-antigravity-context-continuity.patch \
  && rm /tmp/hermes-antigravity-context-continuity.patch \
  && git -C /opt/hermes-antigravity-provider apply /tmp/hermes-antigravity-headless-permissions.patch \
  && rm /tmp/hermes-antigravity-headless-permissions.patch \
  && /opt/hermes/.venv/bin/python /opt/barney/container/test/hermes-antigravity-continuity.test.py \
  && /opt/hermes/.venv/bin/python /opt/barney/container/test/hermes-bootstrap.test.py

# Prebuild the dashboard and terminal chat so container startup never tries to
# install JavaScript dependencies into the root-owned Hermes checkout.
RUN cd /opt/hermes \
  && npm ci --include=dev --workspace web --workspace ui-tui --include-workspace-root \
  && npm run build --workspace web \
  && npm run build --workspace ui-tui

# The stable Hermes release includes the newest-client Codex catalog and
# account-scoped cache fixes. Run their upstream regressions without leaving
# test dependencies in the runtime environment.
RUN cd /opt/hermes \
  && uv pip install --python .venv/bin/python --target /tmp/hermes-catalog-test-deps pytest==9.1.1 pytest-asyncio==1.3.0 \
  && PYTHONPATH=/tmp/hermes-catalog-test-deps:/opt/hermes .venv/bin/python -m pytest tests/hermes_cli/test_codex_models.py tests/hermes_cli/test_models.py tests/hermes_cli/test_model_cache_swr.py tests/agent/test_codex_cloudflare_headers.py -q \
  && rm -rf /tmp/hermes-catalog-test-deps

# Native Blender and its Python API for geometry generation and CPU rendering.
# Keep this late so adding Blender preserves the expensive layers above.
RUN apt-get update && apt-get install -y --no-install-recommends blender \
  && blender --background --factory-startup --python-exit-code 1 \
       --python-expr 'import bpy; print("Blender Python ready:", bpy.app.version_string)' \
  && rm -rf /var/lib/apt/lists/*

# FreeCAD, the official release AppImage, extracted to the image disk. FreeCAD
# cannot scan its material library on the Mac-shared /workspace mount, so an
# extract there loads no materials and cannot open most documents. The check
# fails the build unless the built-in materials load.
ARG FREECAD_VERSION=1.1.4
RUN ARCH="$(uname -m)" \
  && NAME="FreeCAD_${FREECAD_VERSION}-Linux-${ARCH}-py311.AppImage" \
  && URL="https://github.com/FreeCAD/FreeCAD/releases/download/${FREECAD_VERSION}" \
  && cd /tmp \
  && curl -fsSL -o "${NAME}" "${URL}/${NAME}" \
  && curl -fsSL -o "${NAME}-SHA256.txt" "${URL}/${NAME}-SHA256.txt" \
  && sha256sum -c "${NAME}-SHA256.txt" \
  && chmod +x "${NAME}" && "./${NAME}" --appimage-extract >/dev/null \
  && mv squashfs-root /opt/freecad && chmod -R a+rX /opt/freecad \
  && rm -f "${NAME}" "${NAME}-SHA256.txt" \
  && ln -s /opt/freecad/AppRun /usr/local/bin/freecad \
  && ln -s /opt/freecad/usr/bin/freecadcmd /usr/local/bin/freecadcmd \
  && HOME=/tmp/freecad-check freecadcmd -c "import Materials,sys; n=len(Materials.MaterialManager().Materials); print('FreeCAD materials:',n); sys.exit(0 if n>100 else 1)" \
  && rm -rf /tmp/freecad-check

# Keep per-topic model choices when Hermes reconstructs a routing entry, and
# prevent delegated worker identities from replacing the parent Telegram topic.
COPY patches/hermes-session-model-recovery.patch /tmp/hermes-session-model-recovery.patch
COPY container/test/hermes-session-model-recovery.test.py /tmp/hermes-session-model-recovery.test.py
RUN git -C /opt/hermes apply --check /tmp/hermes-session-model-recovery.patch \
  && git -C /opt/hermes apply /tmp/hermes-session-model-recovery.patch \
  && PYTHONPATH=/opt/hermes /opt/hermes/.venv/bin/python /tmp/hermes-session-model-recovery.test.py \
  && rm /tmp/hermes-session-model-recovery.patch /tmp/hermes-session-model-recovery.test.py

# Barney's Telegram bridge (bridge/): one forum topic per project folder, each
# a Claude Code session in that folder. The image holds only its locked Python
# dependencies; the code runs from /workspace/src/bridge. Private config and
# state stay in /home/node/.barney-bridge.
COPY bridge/pyproject.toml bridge/uv.lock /opt/barney-bridge/
COPY bridge/barney_bridge /tmp/bridge-src/barney_bridge
COPY bridge/tests /tmp/bridge-src/tests
RUN cd /opt/barney-bridge \
  && UV_PROJECT_ENVIRONMENT=/opt/barney-bridge/.venv uv sync --frozen --no-cache --python /usr/bin/python3 \
  && PYTHONPATH=/tmp/bridge-src /opt/barney-bridge/.venv/bin/python -m unittest discover /tmp/bridge-src/tests \
  && PYTHONPATH=/tmp/bridge-src /opt/barney-bridge/.venv/bin/python -c "import barney_bridge.bot" \
  && rm -rf /tmp/bridge-src

USER node
WORKDIR /workspace

ENV BARNEY_HOME=/home/node/.barney \
    HERMES_HOME=/home/node/.hermes \
    HERMES_TUI_DIR=/opt/hermes/ui-tui \
    HERMES_DISABLE_LAZY_INSTALLS=1 \
    HERMES_ANTIGRAVITY_COMMAND=/usr/local/bin/agy \
    HERMES_ANTIGRAVITY_PYTHON=/opt/hermes/.venv/bin/python \
    HERMES_ANTIGRAVITY_API_KEY=local-bridge \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    DISPLAY=:99 \
    CHROME_BIN=/usr/bin/chromium

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["sleep", "infinity"]
