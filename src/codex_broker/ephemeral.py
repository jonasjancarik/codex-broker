"""One-shot text execution. Only content-free admission and cleanup receipts persist."""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from concurrent.futures import CancelledError, Future
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .app_server import AppServerClient, AppServerError
from .scheduler_config import ISOLATED_TOOL_CONFIG
from .scheduler_errors import ConflictError, NotFoundError
from .state_transactions import key_digest
from .util import random_id, utc_now


class OneShotClient(AppServerClient):
    def __init__(self, *args, **kwargs):
        self._close_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def close(self):
        # Profile invalidation can race the worker's final cleanup.
        with self._close_lock:
            super().close()

    def _dispatch_server_request(self, method, message_id, params):
        self._fail_contexts("Unexpected tool or interaction request.")
        self.send({"id": message_id, "error": {"code": -32601, "message": "Tools disabled"}})


class Run:
    """In-memory notification sink. Never forwards events to StateStore."""
    codex_thread_id = None
    codex_turn_id = None
    reply = None
    status = None
    future: Future | None = None

    def __init__(self, owner: str, run_id: str, timeout: float):
        self.owner_hash = owner
        self.run_id = run_id
        self.deadline = time.monotonic() + timeout
        self.done = threading.Event()
        self.lock = threading.RLock()

    def register_thread(self, native_id):
        self.codex_thread_id = native_id

    def register_turn(self, native_id):
        self.codex_turn_id = native_id

    def finish(self, status):
        with self.lock:
            if not self.done.is_set():
                self.status = status
                self.done.set()

    def fail(self, message):
        self.finish("failed")

    def handle_notification(self, method, params, *, ambiguous):
        with self.lock:
            if ambiguous or self.done.is_set():
                return
            if method == "item/completed":
                item = params.get("item") or {}
                if (item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer")
                        and isinstance(item.get("text"), str)):
                    self.reply = item["text"]
            elif method == "turn/completed":
                ok = (params.get("turn") or {}).get("status") == "completed" and self.reply
                self.finish("completed" if ok else "failed")
            elif method == "turn/interrupted":
                self.finish("cancelled")

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.finish("timed_out")
        return max(0, left)


class EphemeralRuns:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.state = scheduler.state
        self.db = self.state._conn
        self.root = scheduler.config.data_dir / "ephemeral"
        self.active: dict[tuple[str, str], Run] = {}
        with self.state._lock, self.db:
            self.db.execute("""update ephemeral_runs set status='abandoned',updated_at=?
                               where cleanup='pending'""", (utc_now(),))
        self.maintain()

    def _cleanup(self, run_id: str) -> str:
        if not re.fullmatch("run_[a-zA-Z0-9]+", run_id) or self.root.is_symlink():
            return "incomplete"
        path = self.root / run_id
        try:
            if path.is_symlink():
                return "incomplete"
            if path.exists():
                shutil.rmtree(path)
            return "completed" if not path.exists() else "incomplete"
        except OSError:
            return "incomplete"

    def maintain(self):
        with self.state._lock:
            rows = self.db.execute("""select run_id from ephemeral_runs where cleanup='incomplete'
                                    or (status='abandoned' and cleanup='pending')""").fetchall()
        for row in rows:
            outcome = self._cleanup(row[0])
            with self.state._lock, self.db:
                self.db.execute("update ephemeral_runs set cleanup=? where run_id=?", (outcome, row[0]))
        seconds = self.scheduler.config.tombstone_retention_seconds
        if seconds:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=seconds)
            with self.state._lock, self.db:
                self.db.execute("delete from ephemeral_runs where cleanup='completed' and updated_at<?",
                                (cutoff.isoformat().replace("+00:00", "Z"),))

    def metrics(self):
        with self.state._lock:
            pending, incomplete = self.db.execute("""select count(*) filter(where cleanup='pending'),
                                      count(*) filter(where cleanup='incomplete') from ephemeral_runs""").fetchone()
            return {"ephemeral_pending": pending, "ephemeral_cleanup_incomplete": incomplete}

    def _receipt(self, key):
        with self.state._lock:
            row = self.db.execute("select * from ephemeral_runs where owner_hash=? and key_hash=?", key).fetchone()
        if row:
            return {"runId": row["run_id"], "status": row["status"], "cleanup": row["cleanup"],
                    "updatedAt": row["updated_at"]}
        return None

    def _insert(self, key, run, status, cleanup):
        with self.state._lock, self.db:
            self.db.execute("insert into ephemeral_runs values (?,?,?,?,?,?)",
                            (*key, run.run_id, status, cleanup, utc_now()))

    def _update(self, run, status, cleanup="pending"):
        with self.state._lock, self.db:
            self.db.execute("update ephemeral_runs set status=?,cleanup=?,updated_at=? where run_id=?",
                            (status, cleanup, utc_now(), run.run_id))

    def _stop(self, run, status):
        with run.lock:
            if run.done.is_set():
                return
            self._update(run, "stopping")
            run.finish(status)
        if run.future:
            run.future.cancel()

    def shutdown(self):
        with self.scheduler._gates_lock:
            for run in list(self.active.values()):
                self._stop(run, "cancelled")

    def lookup(self, owner_id, body, *, cancel=False):
        if set(body) != {"idempotencyKey"}:
            raise ValueError("Provide only idempotencyKey.")
        key = self.scheduler.auth.resolve_scope(owner_id).owner_hash, key_digest(self.scheduler._turn_key(body))
        with self.scheduler._gates_lock:
            if cancel:
                if run := self.active.get(key):
                    self._stop(run, "cancelled")
                elif not self._receipt(key):
                    self._insert(key, Run(key[0], random_id("run"), 0), "cancelled", "completed")
            receipt = self._receipt(key)
            if not receipt:
                raise NotFoundError("ephemeral_run_not_found")
            return receipt

    def submit(self, owner_id: str, body: dict[str, Any]):
        if set(body) - {"idempotencyKey", "input", "model", "effort", "modelVerbosity"}:
            raise ValueError("Unsupported ephemeral option.")
        if not isinstance(body.get("input"), str) or not body["input"].strip():
            raise ValueError("input must be a non-empty string.")
        if not isinstance(body.get("model"), str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", body["model"]):
            raise ValueError("Provide a model ID.")
        if "effort" in body and body["effort"] not in ("none", "minimal", "low", "medium", "high", "xhigh"):
            raise ValueError("Invalid effort.")
        if "modelVerbosity" in body and body["modelVerbosity"] not in ("low", "medium", "high"):
            raise ValueError("Invalid modelVerbosity.")
        s = self.scheduler
        scope = s.auth.resolve_scope(owner_id)
        key = scope.owner_hash, key_digest(s._turn_key(body))
        with s._gates_lock:
            if self._receipt(key):
                raise ConflictError("ephemeral_key_used")
            s._check_capacity(scope.owner_hash)
            run = Run(scope.owner_hash, random_id("run"), s.config.turn_timeout_seconds or 120)
            profile = self.state.get_profile(scope.auth_principal_hash, "default")
            if not profile:
                raise ConflictError("ephemeral_profile_unavailable")
            run.profile_instance = profile["instance_id"]
            self._insert(key, run, "queued", "pending")
            self.active[key] = run
            s._outstanding_turns += 1
            future = s._executor.submit(scope.owner_hash, lambda: self._execute(run, scope, body))
            run.future = future
            with s._workers_lock:
                s._workers.add(future)
            future.add_done_callback(lambda f: self._finished(key, run, f))
        if not run.done.wait(run.remaining()):
            with s._gates_lock:
                self._stop(run, "timed_out")
        try:
            # A child in a blocking RPC may still be shutting down. Return
            # its durable receipt instead of waiting indefinitely for cleanup.
            return future.result(timeout=1 if run.status in ("cancelled", "timed_out") else None)
        except (CancelledError, TimeoutError):
            return self._receipt(key)

    def _finished(self, key, run, future):
        with self.scheduler._gates_lock:
            if future.cancelled():
                self._update(run, run.status or "cancelled", "completed")
            run.future = None
            run.reply = None
            self.active.pop(key, None)
            self.scheduler._work_done(future)

    def _execute(self, run, scope, body):
        s = self.scheduler
        path = self.root / run.run_id
        try:
            if s._sandbox_preflight_error({"resolved_options": {"permissionProfile": "broker-read-only"}}):
                raise AppServerError("Sandbox unavailable.")
            if self.root.is_symlink():
                raise AppServerError("Unsafe temporary root.")
            path.mkdir(mode=0o700, parents=True)
            with s.pool.isolated_slot():
                with s.auth.profile_guard(scope.auth_principal_hash, "default",
                                          deadline=run.deadline, stop=run.done):
                    if not run.remaining() or run.done.is_set():
                        raise AppServerError("Stopped.")
                    profile = self.state.get_profile(scope.auth_principal_hash, "default")
                    if not profile or profile["instance_id"] != run.profile_instance:
                        run.finish("profile_changed")
                        raise AppServerError("Profile changed.")
                    home = s.auth.profile_home(scope.auth_principal_hash)
                    s.auth.refresh_profile_secrets(scope.auth_principal_hash)
                    args = [("sqlite_home", json.dumps(str(path))), ("log_dir", json.dumps(str(path))),
                            ("history.persistence", '"none"'), ("memories.use_memories", "false"),
                            ("memories.generate_memories", "false")]
                    if "modelVerbosity" in body:
                        args.append(("model_verbosity", json.dumps(body["modelVerbosity"])))
                    client = OneShotClient(
                        replace(s.config, json_logs=False, codex_passthrough_env=(),
                                request_timeout_seconds=min(run.remaining(), s.config.request_timeout_seconds or 60)),
                        auth_principal_hash=scope.auth_principal_hash, profile="default", codex_home=home,
                        runtime_home=path, config_profile="default", pool_key_hash="ephemeral",
                        codex_config_args=tuple(args), sanitizer=s.sanitizer, private_tmp=True)
                    s.pool.register_isolated(client)
                try:
                    self._invoke(client, run, path, body)
                finally:
                    s.pool.close_client(client)
        except Exception:
            if time.monotonic() >= run.deadline:
                run.finish("timed_out")
            run.fail("Execution failed.")
        finally:
            run.finish("failed")
            cleanup = self._cleanup(run.run_id)
            self._update(run, run.status, cleanup)
        result = self._receipt((scope.owner_hash, key_digest(body["idempotencyKey"])))
        if run.status == "completed" and cleanup == "completed":
            result["finalReply"] = s.sanitizer.redact(run.reply)
        return result

    def _invoke(self, client, run, path, body):
        if run.done.is_set() or not run.remaining():
            return
        client.register_context(run)
        params = {
            "cwd": str(path), "model": body["model"], "ephemeral": True, "isolatedDynamicTools": True,
            "dynamicTools": [], "environments": [], "permissions": "broker-read-only",
            "approvalPolicy": "never", "approvalsReviewer": "user",
            "baseInstructions": "Answer using only the supplied text.",
            "developerInstructions": "Do not use tools, external sources or stored memory.",
            "config": dict(ISOLATED_TOOL_CONFIG),
        }
        result = client.request("thread/start", params, timeout=run.remaining())
        thread = result.get("thread") or {}
        if not (result.get("isolatedDynamicTools") is True and thread.get("ephemeral") is True
                and thread.get("id") and thread.get("path", False) is None and thread.get("environments") == []
                and result.get("instructionSources") == [] and result.get("runtimeWorkspaceRoots") == []
                and (result.get("activePermissionProfile") or {}).get("id") == "broker-read-only"
                and result.get("sandbox") == {"type": "readOnly", "networkAccess": False}):
            run.finish("isolation_unverified")
            return
        client.register_thread_for_context(run, thread["id"])
        turn = {"threadId": thread["id"], "input": [{"type": "text", "text": body["input"], "text_elements": []}],
                "environments": [], "model": body["model"], "summary": "none"}
        if "effort" in body:
            turn["effort"] = body["effort"]
        with run.lock:
            if run.done.is_set() or not run.remaining():
                return
            self._update(run, "running")
        client.request("turn/start", turn, timeout=run.remaining())
        if not run.done.wait(run.remaining()):
            run.finish("timed_out")
        if run.status in ("cancelled", "timed_out") and run.codex_turn_id:
            client.request("turn/interrupt", {"threadId": thread["id"], "turnId": run.codex_turn_id}, timeout=3)
