#!/usr/bin/env python3
"""Interactive, dependency-free setup for the ByMeVPN Media bot .env file."""

from __future__ import annotations

import base64
import getpass
import os
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
EXAMPLE_PATH = ROOT / ".env.example"


def is_valid_fernet_key(value: str) -> bool:
    try:
        decoded = base64.urlsafe_b64decode(value.encode("ascii"))
    except (UnicodeEncodeError, ValueError):
        return False
    return (
        len(decoded) == 32
        and base64.urlsafe_b64encode(decoded).decode("ascii") == value
    )


def generate_fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def set_env_value(lines: list[str], key: str, value: str) -> list[str]:
    prefix = f"{key}="
    for index, line in enumerate(lines):
        if line.startswith(prefix):
            lines[index] = prefix + value
            return lines
    lines.append(prefix + value)
    return lines


def parse_admin_ids(value: str) -> bool:
    parts = value.split(",")
    return bool(parts) and all(
        part.isdigit() and int(part) > 0 for part in parts
    )


def configure() -> None:
    if not ENV_PATH.exists():
        if not EXAMPLE_PATH.is_file():
            raise SystemExit("ERROR: .env.example was not found.")
        ENV_PATH.write_text(EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    original_lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    current = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in original_lines
        if "=" in line and not line.lstrip().startswith("#")
    }

    print("ByMeVPN Media — environment setup")
    print("Press Enter to keep an existing value where one is available.\n")

    token = getpass.getpass("Media bot token (hidden): ").strip()
    if not token:
        token = current.get("BOT_TOKEN", "").strip()
    if not token or any(char.isspace() for char in token):
        raise SystemExit("ERROR: BOT_TOKEN is missing or contains whitespace.")

    old_admin_ids = current.get("ADMIN_IDS", "").strip()
    admin_prompt = f"Telegram admin IDs, comma-separated [{old_admin_ids}]: "
    admin_ids = input(admin_prompt).strip() or old_admin_ids
    if not parse_admin_ids(admin_ids):
        raise SystemExit("ERROR: ADMIN_IDS must contain positive numeric Telegram IDs.")

    encryption_key = current.get("PAYOUT_ENCRYPTION_KEY", "").strip()
    if encryption_key:
        if not is_valid_fernet_key(encryption_key):
            raise SystemExit(
                "ERROR: Existing PAYOUT_ENCRYPTION_KEY is invalid. "
                "It was not replaced; check your backup before changing it."
            )
        key_status = "existing encryption key preserved"
    else:
        encryption_key = generate_fernet_key()
        key_status = "new encryption key generated"

    updated = original_lines[:]
    for key, value in (
        ("BOT_TOKEN", token),
        ("ADMIN_IDS", admin_ids),
        ("PAYOUT_ENCRYPTION_KEY", encryption_key),
    ):
        updated = set_env_value(updated, key, value)

    temporary_path = ROOT / ".env.tmp"
    temporary_path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    os.chmod(temporary_path, 0o600)
    os.replace(temporary_path, ENV_PATH)
    os.chmod(ENV_PATH, 0o600)

    print("\n.env configured successfully.")
    print(f"ADMIN_IDS: {admin_ids}")
    print(f"Encryption: {key_status}")
    print("Secrets were not printed. Keep .env private and back it up securely.")


if __name__ == "__main__":
    try:
        configure()
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled; .env was not updated.", file=sys.stderr)
        raise SystemExit(1)
