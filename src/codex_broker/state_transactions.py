from __future__ import annotations

import hashlib
from typing import Any, Protocol

from .util import json_dumps, utc_now


def key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class StateConnection(Protocol):
    _conn: Any
    _lock: Any
    _events_condition: Any

    def _sanitize(self, value: Any) -> Any: ...

    def _redact(self, value: Any) -> Any: ...

    def _insert_audit_locked(self, owner_hash: str, action: str, payload: dict[str, Any], **kwargs: Any) -> int: ...

    def _rebuild_audit_counts_locked(self) -> None: ...


def finalize_turn(
    state: StateConnection,
    owner_hash: str,
    thread_id: str,
    turn_id: str,
    *,
    auth_principal_hash: str,
    status: str,
    error: str | None,
    error_code: str | None = None,
    public_message: str | None = None,
    admin_message: str | None = None,
    event_type: str,
    event_payload: dict[str, Any],
    product_correlation_id: str | None = None,
    codex_thread_id: str | None = None,
    codex_turn_id: str | None = None,
    raw_method: str | None = None,
    raw_params: dict[str, Any] | None = None,
    ambiguous: bool = False,
    interrupt_confirmed: bool = False,
    final_reply: str | None = None,
    audit_action: str | None = None,
    audit_payload: dict[str, Any] | None = None,
) -> bool:
    error = state._sanitize(error)
    public_message = state._sanitize(public_message)
    admin_message = state._sanitize(admin_message)
    event_payload = state._sanitize(event_payload)
    raw_params = state._redact(raw_params)
    audit_payload = state._sanitize(audit_payload)
    now = utc_now()
    with state._events_condition, state._conn:
        cursor = state._conn.execute(
            """
            update turns set status = ?, error = ?, error_code = ?, public_message = ?,
              admin_message = ?, interrupt_confirmed = ?, final_reply = ?, completed_at = ?, updated_at = ?
            where owner_hash = ? and thread_id = ? and turn_id = ?
              and status in ('starting', 'queued', 'running')
            """,
            (status, error, error_code, public_message, admin_message, int(interrupt_confirmed), state._sanitize(final_reply), now, now, owner_hash, thread_id, turn_id),
        )
        if cursor.rowcount <= 0:
            return False
        state._conn.execute(
            "update threads set updated_at=? where owner_hash=? and thread_id=?", (now, owner_hash, thread_id)
        )
        state._conn.execute(
            """
            insert into events(owner_hash, thread_id, turn_id, event_type, payload_json,
              product_correlation_id, codex_thread_id, codex_turn_id,
              raw_method, raw_params_json, ambiguous, created_at)
            values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_hash,
                thread_id,
                turn_id,
                event_type,
                json_dumps(event_payload),
                product_correlation_id,
                codex_thread_id,
                codex_turn_id,
                raw_method,
                json_dumps(raw_params) if raw_params is not None else None,
                1 if ambiguous else 0,
                now,
            ),
        )
        if audit_action:
            state._insert_audit_locked(
                owner_hash,
                audit_action,
                audit_payload or {},
                auth_principal_hash=auth_principal_hash,
                thread_id=thread_id,
                turn_id=turn_id,
                created_at=now,
            )
        state._events_condition.notify_all()
        return True


def prune_history_before(state: StateConnection, cutoff: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    with state._lock, state._conn:
        keys = state._conn.execute(
            """select owner_hash, thread_id, idempotency_key from turns
               where completed_at < ? and status not in ('starting', 'queued', 'running')
               and idempotency_key is not null""", (cutoff,)
        )
        state._conn.executemany(
            "insert or ignore into blocked_turn_keys values (?, ?, ?, 'idempotency_expired', ?)",
            ((owner, thread, key_digest(key), utc_now()) for owner, thread, key in keys),
        )
        for table, timestamp, extra in (
            ("events", "created_at", ""),
            ("audit_logs", "created_at", ""),
            ("pending_interactions", "updated_at", "and status != 'pending'"),
            ("app_server_processes", "closed_at", "and status != 'running'"),
            ("turns", "completed_at", """and status not in ('starting', 'queued', 'running')
              and not exists (select 1 from threads where threads.owner_hash=turns.owner_hash
                and threads.thread_id=turns.thread_id and threads.status='deleting')"""),
        ):
            cursor = state._conn.execute(
                f"delete from {table} where {timestamp} is not null and {timestamp} < ? {extra}",
                (cutoff,),
            )
            counts[table] = int(cursor.rowcount)
        cursor = state._conn.execute(
            """
            delete from threads
            where status = 'archived' and updated_at < ? and codex_thread_id is null and native_start_pending=0
              and not exists (
                select 1 from turns
                where turns.owner_hash = threads.owner_hash and turns.thread_id = threads.thread_id
              )
            """,
            (cutoff,),
        )
        counts["threads"] = int(cursor.rowcount)
        state._rebuild_audit_counts_locked()
    return counts


def prune_excess_events(state: StateConnection, max_events_per_turn: int) -> int:
    with state._lock, state._conn:
        cursor = state._conn.execute(
            """
            delete from events where id in (
              select id from (
                select id, row_number() over (
                  partition by owner_hash, thread_id, coalesce(turn_id, '') order by id desc
                ) as position
                from events
              ) where position > ?
            )
            """,
            (max_events_per_turn,),
        )
        return int(cursor.rowcount)
