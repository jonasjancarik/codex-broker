"""Owner-scoped logical deletion. Never walk or erase a principal's shared home."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .app_server import AppServerClient, AppServerError
from .scheduler_errors import ConflictError, NotFoundError
from .state_transactions import key_digest
from .util import json_dumps, random_id, utc_now


class ThreadDeletion:
    def __init__(self, scheduler: Any):
        self.scheduler = scheduler
        self.state = scheduler.state
        self.db = self.state._conn

    @staticmethod
    def public(row: Any) -> dict[str, Any]:
        return {
            "deletionId": row["deletion_id"], "status": "pending" if row["status"] == "cleaning" else row["status"],
            "createdAt": row["created_at"], "completedAt": row["completed_at"],
            "remainingData": json.loads(row["remaining_json"]),
            "scope": "broker_records_and_native_session",
            "retryable": row["status"] == "incomplete" and row["thread_id"] is not None,
            "retainedMetadata": ["deletion_receipt"],
        }

    def get(self, owner_id: str, deletion_id: str) -> dict[str, Any]:
        owner = self.scheduler.auth.resolve_scope(owner_id).owner_hash
        with self.state._lock:
            row = self.db.execute("select * from deletions where owner_hash=? and deletion_id=?",
                                  (owner, deletion_id)).fetchone()
        if not row:
            raise NotFoundError("Deletion not found.")
        return self.public(row)

    def delete(self, owner_id: str, thread_id: str) -> dict[str, Any]:
        owner = self.scheduler.auth.resolve_scope(owner_id).owner_hash
        return self._request(owner, thread_id)

    def _request(self, owner: str, thread_id: str, *, cutoff: str | None = None) -> dict[str, Any]:
        scheduler = self.scheduler
        if not self.state.get_thread(owner, thread_id):
            receipt = self.state.deletion_for_thread(owner, thread_id)
            if receipt:
                return self.public(receipt)
            raise NotFoundError("Thread not found.")
        gate = scheduler._gate(owner, thread_id)
        with gate.binding_lock:
            with scheduler._gates_lock, self.state._lock, self.db:
                receipt = self.state.deletion_for_thread(owner, thread_id)
                if receipt and receipt["thread_id"] is None:
                    return self.public(receipt)
                thread = self.state.get_thread(owner, thread_id)
                if not thread:
                    raise NotFoundError("Thread not found.")
                if not receipt:
                    if cutoff and (gate.running or gate.active_context or thread["updated_at"] >= cutoff):
                        return {}
                    self.db.execute("""insert into deletions
                        (deletion_id,owner_hash,thread_hash,thread_id,status,created_at,remaining_json)
                        values (?,?,?,?,'pending',?,?)""",
                        (random_id("del"), owner, key_digest(thread_id), thread_id, utc_now(),
                         json_dumps(["broker_records", "runtime_cleanup"])))
                    self.db.execute("update threads set status='deleting' where owner_hash=? and thread_id=?",
                                    (owner, thread_id))
                    self.db.execute("""update turns set cancel_requested=1 where owner_hash=? and thread_id=?
                                     and status in ('queued','starting','running')""", (owner, thread_id))
                active = gate.active_context
                count = len(gate.pending())
                gate.pending().clear()
                scheduler._outstanding_turns -= count
                scheduler._metric("queued_turns", -count)
            with scheduler._gates_lock:
                scheduler._cancel_waiting_head(owner, thread_id)
            if active:
                if active.retained:
                    scheduler.continuations.cancel(owner, thread_id, active.turn_id)
                else:
                    scheduler._send_cancellation(active)
            return self.finish(owner, thread_id)

    def finish(self, owner: str, thread_id: str) -> dict[str, Any]:
        gate = self.scheduler._gate(owner, thread_id)
        with gate.binding_lock:
            receipt = self.state.deletion_for_thread(owner, thread_id)
            if not receipt:
                raise NotFoundError("Deletion not found.")
            if not receipt["thread_id"] or gate.running:
                return self.public(receipt)
            if gate.active_context and gate.active_context.retained:
                self.scheduler.continuations.cancel(owner, thread_id, gate.active_context.turn_id)
            if gate.active_context:
                return self.public(receipt)
            thread = self.state.get_thread(owner, thread_id)
            assert thread is not None
            # Keep only the routing data needed for retries. Commit this before
            # filesystem/RPC work so a crash cannot lose the cleanup inventory.
            with self.state._lock, self.db:
                overlays = set(json.loads(receipt["overlays_json"]))
                overlays.update(row[0] for row in self.db.execute(
                    "select turn_id from turns where owner_hash=? and thread_id=?", (owner, thread_id)))
                for table in ("events", "pending_interactions", "audit_logs", "turns", "blocked_turn_keys"):
                    self.db.execute(f"delete from {table} where owner_hash=? and thread_id=?", (owner, thread_id))
                self.state._rebuild_audit_counts_locked()
                self.db.execute("""update threads set host_app=null, cwd=null, bundle_id=null, config_profile='default'
                                   where owner_hash=? and thread_id=?""", (owner, thread_id))
                self.db.execute("""update deletions set status='cleaning', overlays_json=?, remaining_json=?
                                   where deletion_id=?""",
                                (json_dumps(sorted(overlays)), json_dumps(["runtime_cleanup"]), receipt["deletion_id"]))
            self._forget_receipts(thread_id, overlays)
            remaining = []
            failed = []
            for turn_id in overlays:
                try:
                    if not re.fullmatch(r"turn_[a-zA-Z0-9]+", turn_id):
                        raise ValueError("Invalid overlay identity.")
                    path = self.scheduler.config.overlay_root / turn_id
                    if path.is_symlink():
                        raise ValueError("Unexpected overlay symlink.")
                    self.scheduler.bundles.cleanup_overlay(turn_id)
                    if path.exists() or path.is_symlink():
                        raise OSError("Overlay remains.")
                except (OSError, ValueError):
                    failed.append(turn_id)
            if failed:
                remaining.append("turn_overlays")
            native = thread["codex_thread_id"]
            if native:
                try:
                    self._delete_native(thread)
                except (AppServerError, OSError, ValueError, ConflictError):
                    remaining.append("native_session")
            if thread["native_start_pending"]:
                remaining.append("unidentified_native_session")
            if thread["external_write"]:
                remaining.append("host_workspace")
            retry = bool(failed or "native_session" in remaining)
            status = "incomplete" if remaining else "completed"
            with self.state._lock, self.db:
                if not retry:
                    self.db.execute("delete from threads where owner_hash=? and thread_id=?", (owner, thread_id))
                elif "native_session" not in remaining:
                    self.db.execute("update threads set codex_thread_id=null where owner_hash=? and thread_id=?",
                                    (owner, thread_id))
                self.db.execute("""update deletions set status=?, remaining_json=?, overlays_json=?,
                                   thread_id=?, completed_at=? where deletion_id=?""",
                                (status, json_dumps(remaining), json_dumps(sorted(failed)), thread_id if retry else None,
                                 utc_now() if not remaining else None, receipt["deletion_id"]))
            return self.public(self.state.deletion_for_thread(owner, thread_id))

    def _forget_receipts(self, thread_id: str, turn_ids: set[str]) -> None:
        continuations = self.scheduler.continuations
        with continuations.lock:
            for key, (_, result, _) in list(continuations.receipts.items()):
                if result.get("threadId") == thread_id and result.get("turnId") in turn_ids:
                    continuations.receipts.pop(key, None)

    def _delete_native(self, thread: dict[str, Any]) -> None:
        scheduler = self.scheduler
        principal, profile = thread["auth_principal_hash"], thread["profile"]
        native = thread["codex_thread_id"]
        with scheduler.auth.profile_guard(principal, profile):
            scheduler._validate_execution_auth_binding(thread, thread)
            with self.state._lock:
                count = self.db.execute("""select count(*) from threads where auth_principal_hash=?
                    and profile=? and codex_thread_id=?""", (principal, profile, native)).fetchone()[0]
            expected = scheduler.config.auth_root.resolve() / principal / "profiles" / profile / "codex-home"
            if not expected.is_dir() or expected.resolve() != expected.absolute():
                raise ConflictError("Native profile home unavailable.")
            if count != 1 or not scheduler.pool.retire_thread_clients(principal, profile, native):
                raise ConflictError("Native session is shared or busy.")
            # A fresh, tool-free client avoids stale loaded threads. Never
            # accept a caller-provided native ID, path or saved side chat.
            with scheduler.pool.isolated_slot():
                client = AppServerClient(
                    scheduler.config, auth_principal_hash=principal, profile=profile,
                    codex_home=expected,
                    runtime_home=scheduler.auth.runtime_home(principal, profile),
                    config_profile="default", pool_key_hash="deletion", sanitizer=scheduler.sanitizer,
                )
                scheduler.pool.register_isolated(client)
                try:
                    self._verify_deleted(client, native)
                finally:
                    scheduler.pool.close_client(client)

    @staticmethod
    def _verify_deleted(client: AppServerClient, native: str) -> None:
        try:
            client.request("thread/delete", {"threadId": native})
        except AppServerError as exc:
            if str(exc) != f"no rollout found for thread id {native}":
                raise
        try:
            client.request("thread/read", {"threadId": native, "includeTurns": True})
        except AppServerError as exc:
            if str(exc) in {f"thread not loaded: {native}", f"no rollout found for thread id {native}"}:
                return
            raise
        raise ConflictError("Native thread is still readable.")

    def metrics(self) -> dict[str, int]:
        with self.state._lock:
            pending, incomplete = self.db.execute("""select count(*) filter(where status in ('pending','cleaning')),
                count(*) filter(where status='incomplete') from deletions""").fetchone()
            keys = self.db.execute("select count(*) from blocked_turn_keys").fetchone()[0]
        return {"deletions_pending": pending, "deletions_incomplete": incomplete, "turn_tombstones": keys}

    def maintain(self) -> None:
        config = self.scheduler.config
        now = datetime.now(timezone.utc)

        def cutoff(seconds: int) -> str:
            return (now - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

        with self.state._lock, self.db:
            jobs = self.db.execute("select owner_hash, thread_id from deletions where thread_id is not null").fetchall()
            expiry = cutoff(config.thread_retention_seconds) if config.thread_retention_seconds else None
            expired = self.db.execute("""select owner_hash, thread_id from threads where status!='deleting'
                and updated_at < ? and not exists (select 1 from turns where turns.owner_hash=threads.owner_hash
                and turns.thread_id=threads.thread_id and (completed_at is null or completed_at>=?))""",
                (expiry, expiry)).fetchall() if expiry else []
            if config.tombstone_retention_seconds:
                self.db.execute("delete from blocked_turn_keys where created_at < ?",
                                (cutoff(config.tombstone_retention_seconds),))
        for rows, age in ((jobs, None), (expired, expiry)):
            for owner, thread_id in rows:
                if self.scheduler._shutdown.is_set():
                    return
                self._request(owner, thread_id, cutoff=age)
