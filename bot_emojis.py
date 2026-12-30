"""Render reviewed Telegram premium emoji with safe Unicode fallbacks."""
from __future__ import annotations

import html
import json
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)
_PROFILE = Path(__file__).with_name("emoji-style.json")
_CUSTOM_EMOJI_RE = re.compile(
    r'<tg-emoji\s+emoji-id=["\'][0-9]+["\']>(.*?)</tg-emoji>',
    flags=re.IGNORECASE | re.DOTALL,
)


def _load_profile() -> dict:
    try:
        data = json.loads(_PROFILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("roles"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        log.exception("Could not load emoji-style.json; using Unicode fallbacks")
    return {"roles": {}}


PROFILE = _load_profile()


def emoji(role: str) -> str:
    """Render a reviewed role as a Telegram custom emoji."""
    item = PROFILE["roles"].get(role)
    if not isinstance(item, dict):
        return "✨"
    emoji_id = str(item.get("id", "")).strip()
    fallback = str(item.get("fallback", "")).strip()
    if not emoji_id.isdigit() or not fallback:
        return html.escape(fallback or "✨")
    return f'<tg-emoji emoji-id="{emoji_id}">{html.escape(fallback)}</tg-emoji>'


def strip_custom_emoji(value: str) -> str:
    """Replace our custom-emoji tags with their Unicode alternatives."""
    return _CUSTOM_EMOJI_RE.sub(lambda match: match.group(1), value)
