"""Where assistant rows end and contact rows begin (WI-1.7, step 1).

Assistant conversation history lives in ``conversation_messages`` under a negative key
``-(ASSISTANT_KEY_BASE + profile_id)``; real Telegram user ids are positive, so the two can
never collide. That is a convention, not a structure, so everything that could mix them goes
through this module:

- statistics, rosters and exports count contacts only (``user_id > 0``);
- contact-side features (embeddings, summaries, style, facts, examples) refuse to *write* under
  an assistant key, so an assistant thread can never start feeding contact learning by accident;
- the admin API rejects an assistant key as a contact id.

Step 2 (with WI-1.4) turns the convention into a ``scope`` column.
"""

from __future__ import annotations

# Large enough that -(BASE + id) can never be a real Telegram id (those are positive).
ASSISTANT_KEY_BASE = 10_000_000_000_000


class AssistantScopeError(ValueError):
    """A contact-side feature was asked to handle an assistant key."""


def assistant_key(profile_id: int) -> int:
    """The negative conversation key of an assistant profile."""

    return -(ASSISTANT_KEY_BASE + profile_id)


def is_assistant_key(user_id: int) -> bool:
    """True for any key that does not belong to a real (positive) Telegram user."""

    return user_id <= 0


def ensure_contact_key(user_id: int) -> int:
    """Return ``user_id`` unchanged, or raise when it is an assistant key."""

    if is_assistant_key(user_id):
        raise AssistantScopeError(
            f"Key {user_id} belongs to the assistant, not to a contact; "
            "contact-side features must not handle it."
        )
    return user_id


def ensure_assistant_key(user_id: int) -> int:
    """Return ``user_id`` unchanged, or raise when it is a contact id.

    The mirror image of :func:`ensure_contact_key`, for assistant-only features (history search,
    WI-1.4) that must never be pointed at a contact by a caller's mistake.
    """

    if not is_assistant_key(user_id):
        raise AssistantScopeError(
            f"Key {user_id} belongs to a contact, not to the assistant; "
            "assistant-only features must not handle it."
        )
    return user_id
