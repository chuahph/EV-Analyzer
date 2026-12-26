"""Settings typed in the app, in place of the server's own (environment) ones.

Kept in the database and laid over get_settings(), which every part of the app
already reads, so a change works at once: no restart, no SSH. One process serves
the app (run.py), so one settings object is the whole picture. A setting never
typed here stays the server's.
"""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session

from . import state
from .config import get_settings

# Telegram's own shapes: 123456789:AA..., and a chat number (minus for groups).
_TEXT = {
    "telegram_bot_token": (re.compile(r"\d{5,15}:[A-Za-z0-9_-]{25,80}"),
                           "That does not look like a bot token. It is a number, a colon, then letters."),
    "telegram_chat_id": (re.compile(r"-?\d{3,20}"), "That does not look like a chat number."),
}
_PCT = {"low_soc_notify_pct": 90.0, "sentry_drain_notify_pct": 50.0, "charge_soon_min": 60.0}
FIELDS = (*_TEXT, *_PCT)


def typed(session: Session) -> dict[str, Any]:
    try:
        own = json.loads(state.get(session, state.APP_SETTINGS_KEY) or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in own.items() if k in FIELDS} if isinstance(own, dict) else {}


def apply(session: Session) -> None:
    """Lay the typed settings over the server's. At start, and after a save."""
    s = get_settings()
    for f, value in typed(session).items():
        setattr(s, f, value)


def save(session: Session, changes: dict[str, Any]) -> None:
    """Check and keep some settings. Raises ValueError with what to tell the
    person. An empty text switches that one off, whatever the server has."""
    own = typed(session)
    for f, value in changes.items():
        if f in _TEXT:
            text, (shape, wrong) = re.sub(r"\s", "", str(value or "")), _TEXT[f]
            if text and not shape.fullmatch(text):
                raise ValueError(wrong)
            own[f] = text
        elif f in _PCT:
            try:
                pct = float(value or 0)
            except (TypeError, ValueError):
                pct = -1.0
            if not 0.0 <= pct <= _PCT[f]:
                raise ValueError(f"Choose a number from 0 (off) to {_PCT[f]:.0f}.")
            own[f] = pct
        else:
            raise ValueError("Unknown setting.")
    state.put(session, state.APP_SETTINGS_KEY, json.dumps(own))
    session.commit()
    apply(session)
