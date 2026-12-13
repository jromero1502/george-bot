"""`conversations` container — one document per turn (audit trail + memory).
Partition key: /chatId.
"""
from __future__ import annotations

from typing import Any, Optional

from george.repositories.cosmos import get_container
from george.util import new_id, utc_now_iso


def _container():
    return get_container("conversations")


def create_conversation(chat_id: str, **fields: Any) -> dict[str, Any]:
    doc = {
        "id": new_id(),
        "chatId": chat_id,
        "ts": utc_now_iso(),
        "custom": {},
        **fields,
    }
    return _container().create_item(doc)


# How many scheduled messages (reminders/reports) stay in the history.
_HISTORY_REMINDERS = 3


def trim_history(newest_first: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """`limit` counts USER turns: reminders and execution results don't use up
    the window (they used to, leaving George ~7 turns of memory). Only the
    latest few reminders are kept. Returns oldest first."""
    kept: list[dict[str, Any]] = []
    turns = reminders = 0
    for doc in newest_first:
        direction = doc.get("direction")
        if direction == "outbound":
            if reminders >= _HISTORY_REMINDERS:
                continue
            reminders += 1
        kept.append(doc)
        if direction == "inbound":
            turns += 1
            if turns >= limit:
                break
    kept.reverse()
    return kept


def get_recent(chat_id: str, limit: int) -> list[dict[str, Any]]:
    """The history of this chat covering its last `limit` user turns, oldest-first."""
    query = f"SELECT TOP {int(limit) * 4} * FROM c WHERE c.chatId = @chatId ORDER BY c.ts DESC"
    items = list(
        _container().query_items(
            query=query,
            parameters=[{"name": "@chatId", "value": chat_id}],
            partition_key=chat_id,
        )
    )
    return trim_history(items, limit)


def recent_photos(chat_id: str, limit: int) -> list[dict[str, Any]]:
    """[{message_id, file_id}] of the last photos received in this chat, newest first."""
    rows = _container().query_items(
        query=(
            f"SELECT TOP {int(limit)} c.input FROM c WHERE c.chatId = @chatId AND c.input.type = 'photo' "
            "ORDER BY c.ts DESC"
        ),
        parameters=[{"name": "@chatId", "value": chat_id}],
        partition_key=chat_id,
    )
    out = []
    for row in rows:
        inp = row.get("input") or {}
        file_id = (inp.get("image") or {}).get("fileId")
        if file_id:
            out.append({"message_id": inp.get("messageId"), "file_id": file_id})
    return out


def last_reminder_text(chat_id: str, reminder_id: str) -> Optional[str]:
    """What this same scheduled report said last time, so it doesn't repeat it."""
    rows = list(
        _container().query_items(
            query=(
                "SELECT TOP 1 c.output FROM c WHERE c.chatId = @chatId AND c.direction = 'outbound' "
                "AND c.trace.reminderId = @rid ORDER BY c.ts DESC"
            ),
            parameters=[{"name": "@chatId", "value": chat_id}, {"name": "@rid", "value": reminder_id}],
            partition_key=chat_id,
        )
    )
    return (rows[0].get("output") or {}).get("text") if rows else None


def search_by_date(tenant_id: str, since: str, until: str, limit: int = 300) -> list[dict[str, Any]]:
    """Inbound/outbound turns for this TENANT — across every chat that
    belongs to it, not just one — within [since, until) (ISO-8601 UTC),
    oldest first. Used by tools/history.py::recall_chat_history so George
    can read back a past day's real messages once they've scrolled out of
    the automatic HISTORY_TURNS window (see
    function_app.py::_history_to_messages).

    Originally scoped to a single chatId (the partition key), on the theory
    that "recupera lo que te mandé" meant one person's own messages. Real
    incident (2026-10-04): a second team member (different chatId, same
    tenant) asked to recall a day she hadn't personally written in, got an
    empty result, and George told her "la conversación no quedó
    registrada" — implying data loss, when it had simply been written by a
    teammate under a different chatId. A business's conversation history is
    shared operational data for its own team (owner/admin, same roles this
    tool is already gated to), not private per chat, so this is
    intentionally cross-partition (/chatId) and filtered by tenantId
    instead — same tradeoff already made elsewhere at this bot's scale (see
    records.py::summarize_records, or the ad-hoc audits that found this
    very bug)."""
    query = (
        f"SELECT TOP {int(limit)} c.chatId, c.userName, c.ts, c.direction, c.input, c.output FROM c "
        "WHERE c.tenantId = @tenantId AND c.ts >= @since AND c.ts < @until "
        "ORDER BY c.ts ASC"
    )
    return list(
        _container().query_items(
            query=query,
            parameters=[
                {"name": "@tenantId", "value": tenant_id},
                {"name": "@since", "value": since},
                {"name": "@until", "value": until},
            ],
            enable_cross_partition_query=True,
        )
    )


def find_inbound_text_by_message_id(chat_id: str, message_id: int) -> Optional[str]:
    """Transcript/OCR/text of a message we already processed, by its Telegram
    message_id (stored in input.messageId since 2026-11-14; older turns have none).
    Used when someone replies to a voice note or photo: Telegram's payload for
    the replied-to message has no text for those. Partition-scoped, so cheap."""
    rows = list(
        _container().query_items(
            query=(
                "SELECT TOP 1 c.input FROM c WHERE c.chatId = @chatId AND c.direction = 'inbound' "
                "AND c.input.messageId = @mid"
            ),
            parameters=[{"name": "@chatId", "value": chat_id}, {"name": "@mid", "value": message_id}],
            partition_key=chat_id,
        )
    )
    if not rows:
        return None
    inp = rows[0].get("input") or {}
    return inp.get("transcript") or inp.get("text")


def already_processed(chat_id: str, update_id: int) -> bool:
    """Idempotency guard: a queue message can be delivered more than once
    (at-least-once delivery + retries on transient failures)."""
    query = "SELECT VALUE COUNT(1) FROM c WHERE c.chatId = @chatId AND c.trace.updateId = @updateId"
    result = list(
        _container().query_items(
            query=query,
            parameters=[
                {"name": "@chatId", "value": chat_id},
                {"name": "@updateId", "value": update_id},
            ],
            partition_key=chat_id,
        )
    )
    return bool(result) and result[0] > 0
