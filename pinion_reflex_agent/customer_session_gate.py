"""Whether a customer may resume the conversation the client is already in.

Until the first user message is posted, the saved row is still the agent document.
GET /session/{uid} then has no session id, and resume raises
"GET Session UID not found in API response." The opening assistant line is not a turn.
"""
from __future__ import annotations

from typing import Any

RESUME_NEEDS_A_TURN = "Send a message in this conversation before resuming it."


def current_session_uid(client: Any) -> str:
    """The conversation this client is already in. An older library may only keep it on the client."""
    if client is None:
        return ""
    for name in ("session_id", "_session_id"):
        uid = getattr(client, name, None)
        if isinstance(uid, str) and uid.strip():
            return uid.strip()
    var = getattr(client, "var", None)
    uid = var.get("sessionId") if isinstance(var, dict) else None
    return uid.strip() if isinstance(uid, str) else ""


def has_user_turn(client: Any) -> bool:
    """A turn the customer typed."""
    messages = getattr(client, "chat_messages", None) if client is not None else None
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(message, dict)
        and message.get("role") == "user"
        and str(message.get("content") or "").strip()
        for message in messages
    )


def resume_needs_a_turn(client: Any, session_uid: Any) -> bool:
    """True when resume would reload the live session before its first user message."""
    uid = str(session_uid or "").strip()
    return bool(uid) and uid == current_session_uid(client) and not has_user_turn(client)
