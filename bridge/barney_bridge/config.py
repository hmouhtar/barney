"""Bridge settings from <home>/config.env. Only the bridge reads this file.
It is not loaded into the process environment, so Claude sessions never
inherit the bot token."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HOME = Path(os.environ.get("BARNEY_BRIDGE_HOME", Path.home() / ".barney-bridge"))


def parse_env(text: str) -> dict[str, str]:
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


@dataclass(frozen=True)
class Config:
    home: Path
    token: str = field(repr=False)
    chat_id: int
    allowed_users: frozenset[int]
    projects_root: Path
    general_folder: str
    model: str | None
    effort: str | None = None
    codex_model: str | None = None
    codex_effort: str | None = None
    # "codex" sends messages without a prefix to Codex, and "claude:" to Claude.
    default_codex: bool = False

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def inbox(self) -> Path:
        return self.home / "inbox"


def load(home: Path = DEFAULT_HOME) -> Config:
    values = parse_env((home / "config.env").read_text(encoding="utf-8"))
    missing = [k for k in ("TELEGRAM_BOT_TOKEN", "CHAT_ID", "ALLOWED_USERS") if not values.get(k)]
    if missing:
        raise SystemExit(f"config.env is missing: {', '.join(missing)}")
    try:
        users = frozenset(int(u) for u in values["ALLOWED_USERS"].split(",") if u.strip())
        chat_id = int(values["CHAT_ID"])
    except ValueError:
        raise SystemExit("CHAT_ID and ALLOWED_USERS must contain numeric Telegram IDs.") from None
    if not users or any(user <= 0 for user in users):
        raise SystemExit("ALLOWED_USERS needs at least one valid positive user ID.")
    if chat_id >= 0:
        raise SystemExit("CHAT_ID must be a negative Telegram group ID.")
    return Config(
        home=home,
        token=values["TELEGRAM_BOT_TOKEN"],
        chat_id=chat_id,
        allowed_users=users,
        projects_root=Path(values.get("PROJECTS_ROOT") or "/workspace/projects"),
        general_folder=values.get("GENERAL_FOLDER") or "general",
        # Empty means the model from ~/.claude/settings.json.
        model=values.get("CLAUDE_MODEL") or None,
        # Empty means Claude's default effort, or effortLevel in its settings.
        effort=values.get("CLAUDE_EFFORT") or None,
        # Empty means the model and reasoning effort from ~/.codex/config.toml.
        codex_model=values.get("CODEX_MODEL") or None,
        codex_effort=values.get("CODEX_EFFORT") or None,
        default_codex=(values.get("DEFAULT_AGENT") or "claude").strip().lower() == "codex",
    )
