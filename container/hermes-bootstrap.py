#!/usr/bin/env python3
"""Prepare Barney's persistent Hermes home without exposing credentials."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
from pathlib import Path

import yaml
from dotenv import dotenv_values


HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
SOURCE = Path("/workspace/src/config")
FALLBACK = Path("/opt/barney/config")
PROVIDER_SOURCE = Path("/opt/hermes-antigravity-provider/plugins/model-providers/antigravity")
DASHBOARD_STATE = Path.home() / ".barney"
DASHBOARD_PASSWORD = DASHBOARD_STATE / "hermes-dashboard-password"
DASHBOARD_PASSWORD_HASH = DASHBOARD_STATE / "hermes-dashboard-password-hash"
DASHBOARD_SECRET = DASHBOARD_STATE / "hermes-dashboard-secret"


def source_file(name: str) -> Path:
    mounted = SOURCE / name
    return mounted if mounted.is_file() else FALLBACK / name


def merge_missing(target: dict, defaults: dict) -> bool:
    changed = False
    for key, value in defaults.items():
        if key not in target:
            target[key] = value
            changed = True
        elif isinstance(value, dict) and isinstance(target[key], dict):
            changed = merge_missing(target[key], value) or changed
    return changed


def prepare_config() -> None:
    path = HOME / "config.yaml"
    defaults = yaml.safe_load(source_file("hermes-config.yaml").read_text()) or {}
    if path.exists():
        current = yaml.safe_load(path.read_text()) or {}
        if not isinstance(current, dict):
            raise RuntimeError(f"{path} must contain a YAML mapping")
    else:
        current = {}

    changed = merge_missing(current, defaults)

    # Migrate the old Barney queue default once. Later explicit user choices
    # remain intact; merge_missing alone cannot replace an existing queue key.
    steer_migration = HOME / ".barney-steer-migrated"
    if not steer_migration.exists():
        display = current.setdefault("display", {})
        if display.get("busy_input_mode") == "queue":
            display["busy_input_mode"] = "steer"
            changed = True

    # Barney's browser policy is intentional. Keep the built-in browser tools
    # disabled so website work goes through the configured Chrome MCP server.
    disabled = current.setdefault("agent", {}).setdefault("disabled_toolsets", [])
    if "browser" not in disabled:
        disabled.append("browser")
        changed = True

    if changed or not path.exists():
        if path.exists():
            backup = path.with_suffix(".yaml.bak-barney")
            if not backup.exists():
                shutil.copy2(path, backup)
        temporary = path.with_suffix(".yaml.tmp")
        temporary.write_text(yaml.safe_dump(current, sort_keys=False, allow_unicode=True))
        temporary.replace(path)

    if not steer_migration.exists():
        steer_migration.touch(mode=0o600)


def telegram_credentials() -> tuple[str, str]:
    token = os.environ.get("BARNEY_TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.environ.get("BARNEY_TELEGRAM_OWNER_ID", "").strip()
    if token and owner:
        return token, owner

    # Earlier starts wrote both values to the Hermes profile. Reuse them so a
    # restart does not need the Compose variables.
    saved_env = HOME / ".env"
    if saved_env.is_file():
        saved = dotenv_values(saved_env)
        token = token or str(saved.get("TELEGRAM_BOT_TOKEN") or "").strip()
        owner = owner or str(saved.get("TELEGRAM_ALLOWED_USERS") or "").strip()

    if not token:
        legacy_env = Path.home() / ".claude" / "channels" / "telegram" / ".env"
        if legacy_env.is_file():
            token = str(dotenv_values(legacy_env).get("TELEGRAM_BOT_TOKEN") or "").strip()
    return token, owner


def _private_value(path: Path, factory) -> str:
    """Read or create a private persistent value without writing it to stdout."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        value = path.read_text().strip()
        if value:
            return value
    value = factory()
    path.write_text(value + "\n")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return value


def dashboard_credentials() -> tuple[str, str, str]:
    """Return the dashboard username, password hash, and signing secret.

    The plaintext password stays in Barney's private persistent home so the host
    launcher can copy it to the user's clipboard. Hermes receives only a scrypt
    hash and a separate session signing secret.
    """
    password = _private_value(DASHBOARD_PASSWORD, lambda: secrets.token_urlsafe(24))
    signing_secret = _private_value(DASHBOARD_SECRET, lambda: secrets.token_urlsafe(48))

    if DASHBOARD_PASSWORD_HASH.is_file():
        password_hash = DASHBOARD_PASSWORD_HASH.read_text().strip()
    else:
        sys.path.insert(0, "/opt/hermes")
        from plugins.dashboard_auth.basic import hash_password

        password_hash = hash_password(password)
        DASHBOARD_PASSWORD_HASH.write_text(password_hash + "\n")
        DASHBOARD_PASSWORD_HASH.chmod(stat.S_IRUSR | stat.S_IWUSR)

    return "barney", password_hash, signing_secret


def opencode_zen_api_key() -> str:
    """Reuse the OpenCode CLI's existing Zen credential without exposing it."""
    path = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    if not path.is_file():
        return ""
    try:
        entry = (json.loads(path.read_text()) or {}).get("opencode", {})
    except (OSError, json.JSONDecodeError, AttributeError):
        return ""
    if not isinstance(entry, dict) or entry.get("type") != "api":
        return ""
    return str(entry.get("key") or "").strip()


def write_env() -> None:
    token, owner = telegram_credentials()
    if not token or not owner:
        raise RuntimeError("Telegram token or owner ID is missing")
    dashboard_user, dashboard_password_hash, dashboard_secret = dashboard_credentials()

    path = HOME / ".env"
    existing = path.read_text().splitlines() if path.exists() else []
    replacements = {
        "TELEGRAM_BOT_TOKEN": token,
        "TELEGRAM_ALLOWED_USERS": owner,
        "TELEGRAM_HOME_CHANNEL": owner.split(",", 1)[0].strip(),
        "HERMES_ANTIGRAVITY_API_KEY": "local-bridge",
        "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": dashboard_user,
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH": dashboard_password_hash,
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET": dashboard_secret,
    }
    zen_key = opencode_zen_api_key()
    if zen_key:
        replacements["OPENCODE_ZEN_API_KEY"] = zen_key
    output: list[str] = []
    seen: set[str] = set()
    for line in existing:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key in replacements:
            output.append(f"{key}={replacements[key]}")
            seen.add(key)
        else:
            output.append(line)
    output.extend(f"{key}={value}" for key, value in replacements.items() if key not in seen)
    path.write_text("\n".join(output) + "\n")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def prepare_files() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    for directory in ("logs", "sessions", "memories", "skills", "plugins/model-providers"):
        (HOME / directory).mkdir(parents=True, exist_ok=True)

    soul = HOME / "SOUL.md"
    soul_source = source_file("hermes-SOUL.md")
    source_text = soul_source.read_text()
    if not soul.exists() or soul.read_text() != source_text:
        if soul.exists():
            backup = soul.with_suffix(".md.bak-barney")
            if not backup.exists():
                shutil.copy2(soul, backup)
        temporary = soul.with_suffix(".md.tmp")
        temporary.write_text(source_text)
        temporary.replace(soul)

    provider_target = HOME / "plugins" / "model-providers" / "antigravity"
    if provider_target.exists():
        shutil.rmtree(provider_target)
    shutil.copytree(PROVIDER_SOURCE, provider_target)


def main() -> None:
    prepare_files()
    prepare_config()
    write_env()
    print("[barney] Hermes home prepared")


if __name__ == "__main__":
    main()
