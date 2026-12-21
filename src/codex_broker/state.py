from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import state_schema, state_transactions
from .scheduler_errors import ConflictError
from .security import SecretSanitizer
from .util import ensure_dir, json_dumps, json_loads, random_id, utc_now


class StateStore:
    def __init__(self, path: Path, *, sanitizer: SecretSanitizer | None = None) -> None:
        ensure_dir(path.parent)
        os.chmod(path.parent, 0o700)
        self.path = path
        # Keep this boundary safe by default while allowing callers that have
        # explicitly enabled trusted debugging to supply a raw-mode sanitizer.
        self.sanitizer = sanitizer or SecretSanitizer()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("thread_hash", 1, state_transactions.key_digest, deterministic=True)
        self._lock = threading.RLock()
        self._events_condition = threading.Condition(self._lock)
        self._closed = False
        self._init_schema()
        # Late callbacks must not recreate content after the purge commits.
        for table in ("events", "pending_interactions", "audit_logs"):
            self._conn.execute(f"""create temp trigger fence_{table} before insert on {table}
                when new.thread_id is not null and exists (select 1 from deletions
                where owner_hash=new.owner_hash and thread_hash=thread_hash(new.thread_id) and status!='pending')
                begin select raise(ignore); end""")
        self._tighten_file_permissions()

    def _tighten_file_permissions(self) -> None:
        """Keep the state DB and SQLite sidecars private even with a loose umask."""
        for candidate in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            if candidate.exists():
                os.chmod(candidate, 0o600)

    def _sanitize(self, value: Any) -> Any:
        return self.sanitizer.sanitize(value)

    def _redact(self, value: Any) -> Any:
        """Redact fields which are never safe to persist verbatim."""
        return self.sanitizer.redact(value)

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            return

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True
            self._events_condition.notify_all()

    def ping(self) -> bool:
        with self._lock:
            self._conn.execute("select 1").fetchone()
        return True

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            state_schema.initialize_schema(self._conn)

    @staticmethod
    def _future_timestamp(seconds: float | None) -> str | None:
        if seconds is None or seconds <= 0:
            return None
        expires = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return expires.isoformat().replace("+00:00", "Z")

    def ensure_profile(
        self,
        auth_principal_hash: str,
        profile: str,
        auth_type: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                insert into auth_profiles(
                  auth_principal_hash, profile, instance_id, auth_type,
                  auth_status, created_at, updated_at
                )
                values (?, ?, ?, ?, 'unknown', ?, ?)
                on conflict(auth_principal_hash, profile) do update set
                  auth_type = coalesce(excluded.auth_type, auth_profiles.auth_type),
                  updated_at = excluded.updated_at
                """,
                (auth_principal_hash, profile, random_id("ap"), auth_type, now, now),
            )
        return self.get_profile(auth_principal_hash, profile) or {}

    def update_auth_status(
        self,
        auth_principal_hash: str,
        profile: str,
        status: str,
        auth_type: str | None = None,
        auth_fingerprint: str | None = None,
    ) -> None:
        self.ensure_profile(auth_principal_hash, profile, auth_type)
        with self._lock, self._conn:
            self._conn.execute(
                """
                update auth_profiles
                set auth_status = ?,
                    auth_type = coalesce(?, auth_type),
                    auth_fingerprint = coalesce(?, auth_fingerprint),
                    updated_at = ?
                where auth_principal_hash = ? and profile = ?
                """,
                (status, auth_type, auth_fingerprint, utc_now(), auth_principal_hash, profile),
            )

    def get_profile(self, auth_principal_hash: str, profile: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from auth_profiles where auth_principal_hash = ? and profile = ?",
                (auth_principal_hash, profile),
            ).fetchone()
        return dict(row) if row else None

    def delete_profile(self, auth_principal_hash: str, profile: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "delete from auth_profiles where auth_principal_hash = ? and profile = ?",
                (auth_principal_hash, profile),
            )

    def list_profiles(self, auth_principal_hash: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "select * from auth_profiles where auth_principal_hash = ? order by profile asc",
                (auth_principal_hash,),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_thread(
        self,
        owner_hash: str,
        *,
        thread_id: str | None = None,
        auth_principal_hash: str,
        auth_profile_instance_id: str,
        profile: str,
        config_profile: str,
        host_app: str | None,
        bundle_id: str | None,
        cwd: str | None,
    ) -> dict[str, Any]:
        profile_row = self.ensure_profile(auth_principal_hash, profile)
        if profile_row.get("instance_id") != auth_profile_instance_id:
            raise ValueError("Auth profile instance changed while creating the broker thread.")
        now = utc_now()
        caller_supplied_thread_id = thread_id is not None
        thread_id = thread_id or random_id("thr")
        with self._lock, self._conn:
            if self.deletion_for_thread(owner_hash, thread_id):
                raise ConflictError("thread_deleted")
            try:
                self._conn.execute(
                    """
                    insert into threads(
                      owner_hash, thread_id, auth_principal_hash, auth_profile_instance_id,
                      profile, config_profile,
                      host_app, bundle_id, cwd, status, created_at, updated_at
                    )
                    values (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        owner_hash,
                        thread_id,
                        auth_principal_hash,
                        auth_profile_instance_id,
                        profile,
                        config_profile,
                        host_app,
                        bundle_id,
                        cwd,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                if caller_supplied_thread_id:
                    existing = self.get_thread(owner_hash, thread_id)
                    if existing:
                        return existing
                raise
        return self.get_thread(owner_hash, thread_id) or {}

    def deletion_overlays(self) -> set[str]:
        with self._lock:
            ids = {row[0] for row in self._conn.execute(
                """select turn_id from turns join threads using(owner_hash,thread_id)
                   where threads.status='deleting'""")}
            for row in self._conn.execute("select overlays_json from deletions where thread_id is not null"):
                ids.update(json_loads(row[0], []))
            return ids

    def deletion_for_thread(self, owner_hash: str, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from deletions where owner_hash=? and thread_hash=?",
                (owner_hash, state_transactions.key_digest(thread_id)),
            ).fetchone()
            return dict(row) if row else None

    def begin_native_start(self, owner_hash: str, thread_id: str) -> None:
        with self._lock, self._conn:
            changed = self._conn.execute(
                """update threads set native_start_pending=1 where owner_hash=? and thread_id=?
                   and status!='deleting' and native_start_pending=0""", (owner_hash, thread_id))
            if not changed.rowcount:
                raise ConflictError("native_start_unresolved")

    def get_thread(self, owner_hash: str, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from threads where owner_hash = ? and thread_id = ?",
                (owner_hash, thread_id),
            ).fetchone()
        return dict(row) if row else None

    def archive_thread(self, owner_hash: str, thread_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn:
            self._conn.execute(
                "update threads set status = 'archived', updated_at = ? where owner_hash = ? and thread_id = ? and status!='deleting'",
                (utc_now(), owner_hash, thread_id),
            )
        return self.get_thread(owner_hash, thread_id)

    def set_codex_thread_id(self, owner_hash: str, thread_id: str, codex_thread_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "update threads set codex_thread_id = ?, native_start_pending=0, updated_at = ? where owner_hash = ? and thread_id = ?",
                (codex_thread_id, utc_now(), owner_hash, thread_id),
            )

    def find_turn_by_idempotency(self, owner_hash: str, thread_id: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from turns where owner_hash = ? and thread_id = ? and idempotency_key = ?",
                (owner_hash, thread_id, key),
            ).fetchone()
        return self._turn_from_row(row) if row else None

    def blocked_key(self, owner_hash: str, thread_id: str, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "select reason from blocked_turn_keys where owner_hash=? and thread_id=? and key_hash=?",
                (owner_hash, thread_id, state_transactions.key_digest(key)),
            ).fetchone()
        return row[0] if row else None

    def cancel_unsubmitted(self, owner_hash: str, thread_id: str, key: str) -> None:
        # Called under the same scheduler gate as admission. The unique hash
        # also protects the late insert in create_turn.
        with self._lock, self._conn:
            self._conn.execute(
                "insert or ignore into blocked_turn_keys values (?, ?, ?, 'cancelled_before_create', ?)",
                (owner_hash, thread_id, state_transactions.key_digest(key), utc_now()),
            )

    def request_cancellation(self, owner_hash: str, thread_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn:
            self._conn.execute(
                """update turns set cancel_requested=1, updated_at=?
                   where owner_hash=? and thread_id=? and turn_id=? and cancel_requested=0
                   and status in ('starting','running','queued')""",
                (utc_now(), owner_hash, thread_id, turn_id),
            )
            return self.get_turn(owner_hash, thread_id, turn_id)

    def begin_dispatch(self, owner_hash: str, thread_id: str, turn_id: str) -> bool:
        # Linearization point against cancellation. Never replay a claimed
        # dispatch, even if the worker crashes before receiving its native ID.
        now = utc_now()
        with self._lock, self._conn:
            return self._conn.execute(
                """update turns set dispatch_started=1, status='running', started_at=?, updated_at=?
                   where owner_hash=? and thread_id=? and turn_id=? and status='starting'
                   and cancel_requested=0 and dispatch_started=0
                   and exists (select 1 from threads where threads.owner_hash=turns.owner_hash
                       and threads.thread_id=turns.thread_id and threads.status!='deleting')""",
                (now, now, owner_hash, thread_id, turn_id),
            ).rowcount == 1

    def lifecycle_counts(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                """select count(*) filter (where cancel_requested and completed_at is null),
                          count(*) filter (where cancel_requested and completed_at is not null
                            and dispatch_started and not interrupt_confirmed and status!='completed'),
                          count(*) filter (where error_code='broker_restarted')
                   from turns"""
            ).fetchone()
        return dict(zip(("cancellations_pending", "cancellations_unconfirmed", "recovery_failures"), row))

    def create_turn(
        self,
        owner_hash: str,
        thread_id: str,
        *,
        auth_principal_hash: str,
        auth_profile_instance_id: str,
        profile: str,
        config_profile: str,
        host_app: str | None,
        bundle_id: str | None,
        cwd: str | None,
        mode: str,
        input_items: list[dict[str, Any]],
        idempotency_key: str | None,
        product_correlation_id: str | None,
        status: str,
        request_fingerprint: str | None = None,
        comparison_hash: str | None = None,
        bundle_digest: str | None = None,
        resolved_options: dict[str, Any] | None = None,
        broker_version: str | None = None,
    ) -> dict[str, Any]:
        thread = self.get_thread(owner_hash, thread_id)
        if not thread:
            raise ValueError("Thread not found while creating turn.")
        if (
            profile != thread["profile"]
            or auth_principal_hash != thread["auth_principal_hash"]
            or auth_profile_instance_id != thread["auth_profile_instance_id"]
        ):
            raise ValueError("Turn authentication binding must match its broker thread.")
        now = utc_now()
        turn_id = random_id("turn")
        with self._lock, self._conn:
            if self.deletion_for_thread(owner_hash, thread_id):
                raise ConflictError("thread_deleted")
            if idempotency_key:
                blocked = self.blocked_key(owner_hash, thread_id, idempotency_key)
                if blocked:
                    raise ConflictError(blocked)
                existing = self._conn.execute(
                    "select * from turns where owner_hash = ? and thread_id = ? and idempotency_key = ?",
                    (owner_hash, thread_id, idempotency_key),
                ).fetchone()
                if existing:
                    result = self._turn_from_row(existing)
                    if (result.get("comparison_hash") or result.get("request_fingerprint")) != (
                        comparison_hash if result.get("comparison_hash") else request_fingerprint
                    ):
                        raise ConflictError("idempotency_conflict")
                    result["_created"] = False
                    return result
            self._conn.execute(
                """
                insert into turns(
                  owner_hash, thread_id, turn_id, auth_principal_hash, auth_profile_instance_id,
                  profile, config_profile, bundle_id, cwd,
                  host_app, mode, idempotency_key, product_correlation_id, status, input_json,
                  request_fingerprint, comparison_hash, bundle_digest, resolved_options_json, broker_version,
                  created_at, updated_at
                )
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    owner_hash,
                    thread_id,
                    turn_id,
                    auth_principal_hash,
                    auth_profile_instance_id,
                    profile,
                    config_profile,
                    bundle_id,
                    cwd,
                    host_app,
                    mode,
                    idempotency_key,
                    product_correlation_id,
                    status,
                    json_dumps(input_items),
                    request_fingerprint,
                    comparison_hash,
                    bundle_digest,
                    json_dumps(self._sanitize(resolved_options)) if resolved_options is not None else None,
                    broker_version,
                    now,
                    now,
                ),
            )
            sandbox = (resolved_options or {}).get("sandbox")
            external_write = sandbox == "danger-full-access" or (
                sandbox == "workspace-write" and (cwd is not None or not bundle_id)
            )
            self._conn.execute("""update threads set updated_at=?, external_write=max(external_write,?)
                               where owner_hash=? and thread_id=?""",
                               (now, int(external_write), owner_hash, thread_id))
        result = self.get_turn(owner_hash, thread_id, turn_id) or {}
        result["_created"] = True
        return result

    def get_turn(self, owner_hash: str, thread_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from turns where owner_hash = ? and thread_id = ? and turn_id = ?",
                (owner_hash, thread_id, turn_id),
            ).fetchone()
        return self._turn_from_row(row) if row else None

    def find_turn_by_turn_id(self, owner_hash: str, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """select * from turns where owner_hash = ? and turn_id = ?
                   and not exists (select 1 from deletions d where d.owner_hash=turns.owner_hash
                                   and d.thread_hash=thread_hash(turns.thread_id))""",
                (owner_hash, turn_id),
            ).fetchone()
        return self._turn_from_row(row) if row else None

    def update_turn(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str,
        *,
        status: str | None = None,
        codex_turn_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        public_message: str | None = None,
        admin_message: str | None = None,
        started: bool = False,
        completed: bool = False,
    ) -> dict[str, Any] | None:
        row = self.get_turn(owner_hash, thread_id, turn_id)
        if not row:
            return None
        updates = {
            "status": status if status is not None else row["status"],
            "codex_turn_id": codex_turn_id if codex_turn_id is not None else row.get("codex_turn_id"),
            "error": self._sanitize(error),
            "error_code": error_code,
            "public_message": self._sanitize(public_message),
            "admin_message": self._sanitize(admin_message),
            "started_at": utc_now() if started and not row.get("started_at") else row.get("started_at"),
            "completed_at": utc_now() if completed else row.get("completed_at"),
            "updated_at": utc_now(),
        }
        with self._lock, self._conn:
            self._conn.execute(
                """
                update turns set status = ?, codex_turn_id = ?, error = ?,
                  error_code = ?, public_message = ?, admin_message = ?,
                  started_at = ?, completed_at = ?, updated_at = ?
                where owner_hash = ? and thread_id = ? and turn_id = ?
                  and status in ('starting', 'queued', 'running')
                """,
                (
                    updates["status"],
                    updates["codex_turn_id"],
                    updates["error"],
                    updates["error_code"],
                    updates["public_message"],
                    updates["admin_message"],
                    updates["started_at"],
                    updates["completed_at"],
                    updates["updated_at"],
                    owner_hash,
                    thread_id,
                    turn_id,
                ),
            )
        return self.get_turn(owner_hash, thread_id, turn_id)

    def append_event(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str | None,
        event_type: str,
        payload: dict[str, Any],
        *,
        product_correlation_id: str | None = None,
        codex_thread_id: str | None = None,
        codex_turn_id: str | None = None,
        raw_method: str | None = None,
        raw_params: dict[str, Any] | None = None,
        ambiguous: bool = False,
    ) -> int:
        with self._events_condition, self._conn:
            cursor = self._conn.execute(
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
                    json_dumps(self._sanitize(payload)),
                    product_correlation_id,
                    codex_thread_id,
                    codex_turn_id,
                    raw_method,
                    json_dumps(self._redact(raw_params)) if raw_params is not None else None,
                    1 if ambiguous else 0,
                    utc_now(),
                ),
            )
            event_id = int(cursor.lastrowid) if cursor.rowcount else 0
            self._events_condition.notify_all()
            return event_id

    def wait_for_events(self, timeout_seconds: float) -> None:
        with self._events_condition:
            if not self._closed:
                self._events_condition.wait(timeout=max(timeout_seconds, 0))

    def stream_batch(self, owner_hash: str, thread_id: str, *, after: int,
                     turn_id: str | None) -> list[dict[str, Any]] | None:
        # The HTTP worker can outlive the service during restart. Check the
        # stream fence and fetch its batch under the same lock as close().
        with self._lock:
            if self._closed or self.deletion_for_thread(owner_hash, thread_id):
                return None
            return self.list_events(owner_hash, thread_id, after=after, turn_id=turn_id, limit=100)

    def finalize_turn(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str,
        **finalization: Any,
    ) -> bool:
        sanitized = dict(finalization)
        for field in ("error", "public_message", "admin_message", "event_payload", "audit_payload"):
            if field in sanitized and sanitized[field] is not None:
                sanitized[field] = self._sanitize(sanitized[field])
        if sanitized.get("raw_params") is not None:
            sanitized["raw_params"] = self._redact(sanitized["raw_params"])
        return state_transactions.finalize_turn(self, owner_hash, thread_id, turn_id, **sanitized)

    def list_events(
        self,
        owner_hash: str,
        thread_id: str,
        *,
        after: int = 0,
        turn_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: list[Any] = [owner_hash, thread_id, after]
        where = "owner_hash = ? and thread_id = ? and id > ?"
        if turn_id:
            where += " and turn_id = ?"
            params.append(turn_id)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"select * from events where {where} order by id asc limit ?",
                params,
            ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def get_latest_event(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str,
        event_type: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                select * from events
                where owner_hash = ? and thread_id = ? and turn_id = ? and event_type = ?
                order by id desc
                limit 1
                """,
                (owner_hash, thread_id, turn_id, event_type),
            ).fetchone()
        return self._event_from_row(row) if row else None

    def _accepts_interactions(self, owner_hash: str, thread_id: str, turn_id: str) -> bool:
        return self._conn.execute(
            """select 1 from turns where owner_hash=? and thread_id=? and turn_id=?
               and status='running' and cancel_requested=0""", (owner_hash, thread_id, turn_id)
        ).fetchone() is not None

    def create_pending_interaction(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str,
        *,
        kind: str,
        method: str,
        request: dict[str, Any],
        fallback_response: dict[str, Any],
        product_correlation_id: str | None,
        codex_thread_id: str | None,
        codex_turn_id: str | None,
        timeout_seconds: float | None,
        require_live: bool = False,
    ) -> dict[str, Any]:
        now = utc_now()
        interaction_id = random_id("int")
        with self._lock, self._conn:
            if require_live and not self._accepts_interactions(owner_hash, thread_id, turn_id):
                return {}
            self._conn.execute(
                """
                insert into pending_interactions(
                  owner_hash, interaction_id, thread_id, turn_id,
                  product_correlation_id, codex_thread_id, codex_turn_id,
                  kind, method, status, request_json, fallback_json,
                  created_at, expires_at, updated_at
                )
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    owner_hash,
                    interaction_id,
                    thread_id,
                    turn_id,
                    product_correlation_id,
                    codex_thread_id,
                    codex_turn_id,
                    kind,
                    method,
                    json_dumps(self._sanitize(request)),
                    json_dumps(self._sanitize(fallback_response)),
                    now,
                    self._future_timestamp(timeout_seconds),
                    now,
                ),
            )
        interaction = self.get_interaction(owner_hash, interaction_id)
        return interaction or {}

    def get_interaction(self, owner_hash: str, interaction_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from pending_interactions where owner_hash = ? and interaction_id = ?",
                (owner_hash, interaction_id),
            ).fetchone()
        return self._interaction_from_row(row) if row else None

    def list_interactions(
        self,
        owner_hash: str,
        thread_id: str,
        *,
        turn_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: list[Any] = [owner_hash, thread_id]
        where = "owner_hash = ? and thread_id = ?"
        if turn_id:
            where += " and turn_id = ?"
            params.append(turn_id)
        if status:
            where += " and status = ?"
            params.append(status)
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(
                f"select * from pending_interactions where {where} order by created_at asc limit ?",
                params,
            ).fetchall()
        return [self._interaction_from_row(row) for row in rows]

    def complete_interaction(
        self,
        owner_hash: str,
        interaction_id: str,
        *,
        response: dict[str, Any],
        source: str,
        status: str = "resolved",
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self._lock, self._conn:
            if source == "host":
                interaction = self.get_interaction(owner_hash, interaction_id)
                if (not interaction or interaction["status"] != "pending"
                        or not self._accepts_interactions(owner_hash, interaction["thread_id"], interaction["turn_id"])):
                    return None
                if state_schema.grants_workspace_write(interaction["method"], response):
                    self._conn.execute("update threads set external_write=1 where owner_hash=? and thread_id=?",
                                       (owner_hash, interaction["thread_id"]))
            cursor = self._conn.execute(
                """
                update pending_interactions
                set status = ?,
                    response_json = ?,
                    resolution_source = ?,
                    resolved_at = coalesce(resolved_at, ?),
                    updated_at = ?
                where owner_hash = ? and interaction_id = ? and status = 'pending'
                """,
                (status, json_dumps(self._sanitize(response)), source, now, now, owner_hash, interaction_id),
            )
            if cursor.rowcount <= 0:
                return self.get_interaction(owner_hash, interaction_id)
        return self.get_interaction(owner_hash, interaction_id)

    def recover_pending_interactions(self) -> int:
        now = utc_now()
        with self._lock, self._conn:
            rows = self._conn.execute(
                "select * from pending_interactions where status = 'pending'"
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    """
                    update pending_interactions
                    set status = 'failed',
                        response_json = fallback_json,
                        resolution_source = 'broker_restarted',
                        resolved_at = coalesce(resolved_at, ?),
                        updated_at = ?
                    where owner_hash = ? and interaction_id = ?
                    """,
                    (now, now, row["owner_hash"], row["interaction_id"]),
                )
        return len(rows)

    def recover_incomplete_turns(self, message: str) -> int:
        now = utc_now()
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                select turns.*, threads.codex_thread_id as thread_codex_thread_id
                from turns
                left join threads
                  on threads.owner_hash = turns.owner_hash and threads.thread_id = turns.thread_id
                where turns.status in ('starting', 'queued', 'running')
                order by turns.created_at asc
                """
            ).fetchall()
            for row in rows:
                prevented = row["cancel_requested"] and not row["dispatch_started"]
                status = "interrupted" if prevented else "failed"
                reason = "Cancelled before dispatch." if prevented else message
                self._conn.execute(
                    """
                    update turns
                    set status = ?, error = ?, error_code = ?, completed_at = ?, updated_at = ?
                    where owner_hash = ? and thread_id = ? and turn_id = ?
                    """,
                    (status, self._sanitize(reason), None if prevented else "broker_restarted",
                     now, now, row["owner_hash"], row["thread_id"], row["turn_id"]),
                )
                self._conn.execute(
                    """
                    insert into events(owner_hash, thread_id, turn_id, event_type, payload_json,
                      product_correlation_id, codex_thread_id, codex_turn_id,
                      raw_method, raw_params_json, ambiguous, created_at)
                    values (?, ?, ?, ?, ?, ?, ?, ?, null, null, 0, ?)
                    """,
                    (
                        row["owner_hash"],
                        row["thread_id"],
                        row["turn_id"],
                        "turn." + status,
                        json_dumps(self._sanitize({"message": reason, "recovered": True})),
                        row["product_correlation_id"],
                        row["thread_codex_thread_id"],
                        row["codex_turn_id"],
                        now,
                    ),
                )
        return len(rows)

    def prune_raw_events_before(self, cutoff: str) -> int:
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                update events
                set raw_method = null, raw_params_json = null
                where created_at < ? and (raw_method is not null or raw_params_json is not null)
                """,
                (cutoff,),
            )
            return int(cursor.rowcount)

    def prune_history_before(self, cutoff: str) -> dict[str, int]:
        return state_transactions.prune_history_before(self, cutoff)

    def prune_excess_events(self, max_events_per_turn: int) -> int:
        return state_transactions.prune_excess_events(self, max_events_per_turn)

    def _rebuild_audit_counts_locked(self) -> None:
        self._conn.execute("delete from audit_action_counts")
        self._conn.execute(
            "insert into audit_action_counts(action, count) select action, count(*) from audit_logs group by action"
        )

    def record_bundle(self, bundle_id: str, digest: str, source: str, path: str) -> None:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                insert into bundle_digests(bundle_id, digest, source, path, created_at, updated_at)
                values (?, ?, ?, ?, ?, ?)
                on conflict(bundle_id) do update set
                  digest = excluded.digest,
                  source = excluded.source,
                  path = excluded.path,
                  updated_at = excluded.updated_at
                """,
                (bundle_id, digest, source, path, now, now),
            )

    def get_bundle_record(self, bundle_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from bundle_digests where bundle_id = ?",
                (bundle_id,),
            ).fetchone()
        return dict(row) if row else None

    def record_app_server_start(
        self,
        *,
        pool_key_hash: str,
        auth_principal_hash: str,
        profile: str,
        config_profile: str,
        pid: int | None,
    ) -> int:
        now = utc_now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                insert into app_server_processes(
                  pool_key_hash, auth_principal_hash, profile, config_profile, pid, status,
                  started_at, last_seen_at
                )
                values (?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (pool_key_hash, auth_principal_hash, profile, config_profile, pid, now, now),
            )
            return int(cursor.lastrowid)

    def record_app_server_close(self, process_id: int, *, status: str, exit_code: int | None) -> None:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                update app_server_processes
                set status = ?, exit_code = ?, closed_at = coalesce(closed_at, ?), last_seen_at = ?
                where id = ?
                """,
                (status, exit_code, now, now, process_id),
            )

    def list_app_server_processes(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "select * from app_server_processes order by id asc limit ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def append_audit(
        self,
        owner_hash: str,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        auth_principal_hash: str,
        profile: str | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
    ) -> int:
        with self._lock, self._conn:
            return self._insert_audit_locked(
                owner_hash,
                action,
                self._sanitize(payload or {}),
                auth_principal_hash=auth_principal_hash,
                profile=profile,
                thread_id=thread_id,
                turn_id=turn_id,
                created_at=utc_now(),
            )

    def _insert_audit_locked(
        self,
        owner_hash: str,
        action: str,
        payload: dict[str, Any],
        *,
        auth_principal_hash: str,
        profile: str | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
        created_at: str,
    ) -> int:
        cursor = self._conn.execute(
            """
            insert into audit_logs(
              owner_hash, auth_principal_hash, profile, thread_id, turn_id,
              action, payload_json, created_at
            )
            values (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_hash,
                auth_principal_hash,
                profile,
                thread_id,
                turn_id,
                action,
                json_dumps(self._sanitize(payload)),
                created_at,
            ),
        )
        if not cursor.rowcount:
            return 0
        self._conn.execute(
            """
            insert into audit_action_counts(action, count) values (?, 1)
            on conflict(action) do update set count = audit_action_counts.count + 1
            """,
            (action,),
        )
        return int(cursor.lastrowid)

    def list_audit_logs(
        self,
        owner_hash: str | None = None,
        *,
        action: str | None = None,
        profile: str | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
        after: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if owner_hash:
            where.append("owner_hash = ?")
            params.append(owner_hash)
        if after > 0:
            where.append("id > ?")
            params.append(after)
        if action:
            where.append("action = ?")
            params.append(action)
        if profile:
            where.append("profile = ?")
            params.append(profile)
        if thread_id:
            where.append("thread_id = ?")
            params.append(thread_id)
        if turn_id:
            where.append("turn_id = ?")
            params.append(turn_id)
        clause = f"where {' and '.join(where)}" if where else ""
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(
                f"select * from audit_logs {clause} order by id asc limit ?",
                params,
            ).fetchall()
        return [self._audit_from_row(row) for row in rows]

    def count_audit_actions(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("select action, count from audit_action_counts").fetchall()
        return {str(row["action"]): int(row["count"]) for row in rows}

    def _turn_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        # `input_json` is user input, and may intentionally contain a secret.
        # Do not mutate or redact it at this persistence boundary.
        data["input"] = json_loads(data.pop("input_json"), [])
        data["resolved_options"] = self._sanitize(json_loads(data.pop("resolved_options_json", None), None))
        for field in ("error", "public_message", "admin_message", "final_reply"):
            if data.get(field) is not None:
                data[field] = self._sanitize(data[field])
        return data

    def _event_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = self._sanitize(json_loads(data.pop("payload_json"), {}))
        raw = data.pop("raw_params_json")
        # Raw app-server parameters are a mandatory-safe sink even in raw mode.
        data["raw_params"] = self._redact(json_loads(raw, None))
        data["ambiguous"] = bool(data["ambiguous"])
        return data

    def _audit_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = self._sanitize(json_loads(data.pop("payload_json"), {}))
        return data

    def _interaction_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["request"] = self._sanitize(json_loads(data.pop("request_json"), {}))
        data["response"] = self._sanitize(json_loads(data.pop("response_json"), None))
        data["fallback_response"] = self._sanitize(json_loads(data.pop("fallback_json"), {}))
        return data
