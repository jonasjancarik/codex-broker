from __future__ import annotations

import os
import threading
import unittest
import uuid
from dataclasses import replace
from unittest.mock import patch

from codex_broker.app_server import AppServerError
from codex_broker.bundles import BundleRegistry
from codex_broker.scheduler_errors import ConflictError
from test_broker import wait_turn, wait_interaction
from test_turn_lifecycle import LifecycleFixture


class DeletionTests(LifecycleFixture, unittest.TestCase):

    def complete(self, owner="a", **overrides):
        turn = self.scheduler.start_turn(owner, "one", self.body | overrides)
        result = wait_turn(self.services, owner, "one", turn["turnId"])
        self.scheduler._wait_for_workers(5)
        self.assertEqual(result["status"], "completed", result)
        return result

    def test_selective_purge_receipt_and_sibling_survive_restart(self):
        token = uuid.uuid4().hex
        state = self.services.state
        principal = self.services.auth.resolve_scope("a").auth_principal_hash
        home = self.services.auth.profile_home(principal)
        (home / "auth.json").write_text('{"OPENAI_API_KEY":"synthetic-only"}')
        with patch.dict(os.environ, {"FAKE_CODEX_RESPONSE_TEXT": "reply-" + token}):
            turn = self.complete(input=[{"type": "text", "text": "question-" + token}])
        self.assertEqual(turn["finalReply"], "reply-" + token)
        self.scheduler.create_thread("b", {"threadId": "one"})
        # Fake replies are process environment fixtures. Give the sibling a
        # distinct command configuration so it cannot inherit the sentinel.
        self.assertEqual(self.complete("b", codexOptions={"effort": "low"})["finalReply"], "hello")
        sessions = home / "synthetic-sessions"
        native = sessions / self.scheduler.get_thread("a", "one")["codexThreadId"]
        native.write_text("native-" + token)
        sibling = sessions / self.scheduler.get_thread("b", "one")["codexThreadId"]
        self.assertNotEqual(native, sibling)
        overlay = self.config.overlay_root / turn["turnId"]
        overlay.mkdir()
        (overlay / "result").write_text("artifact-" + token)
        state.append_event(self.owner, "one", turn["turnId"], "tool.completed", {"output": "result-" + token},
                           raw_params={"input": "tool-" + token})
        state.append_audit(self.owner, "approval", {"text": "approval-" + token},
                           auth_principal_hash=principal, thread_id="one")
        state.create_pending_interaction(self.owner, "one", turn["turnId"], kind="test", method="test",
            request={"data": token}, fallback_response={}, product_correlation_id=None, codex_thread_id=None,
            codex_turn_id=None, timeout_seconds=1)
        self.scheduler.cancel_by_key("a", "one", {"idempotencyKey": "unsubmitted"})
        request = self.http()
        receipt = request("threads/one", method="DELETE")
        self.assertEqual(receipt["status"], "completed", receipt)
        self.assertEqual(receipt["remainingData"], [])
        self.assertEqual(request("threads/one", method="DELETE"), receipt)
        request("deletions/" + receipt["deletionId"], method="GET", owner="b", status=404)
        request("threads/one", method="GET", status=404)
        request("threads/one/events", method="GET", status=404)
        request("threads/one/turns/lookup", self.key, status=404)
        request("threads/one/turns", self.body, status=404)
        request("threads", {"threadId": "one"}, status=409)
        self.assertFalse(native.exists())
        self.assertFalse(overlay.exists())
        self.assertTrue(sibling.exists())
        self.assertIn("synthetic-only", (home / "auth.json").read_text())
        state.append_event(self.owner, "one", turn["turnId"], "tool.completed", {"late": token})
        state.append_audit(self.owner, "late", {"data": token}, auth_principal_hash=principal, thread_id="one")
        self.assertNotIn(token, "\n".join(state._conn.iterdump()))
        self.assertFalse(state.list_events(self.owner, "one"))
        self.assertEqual(self.scheduler.metrics()["turn_tombstones"], 0)
        self.restart()
        self.assertEqual(self.scheduler.deletions.get("a", receipt["deletionId"]), receipt)
        with self.assertRaisesRegex(ConflictError, "thread_deleted"):
            self.scheduler.create_thread("a", {"threadId": "one"})
        self.complete("b", idempotencyKey="follow-up")
        self.assertTrue(sibling.exists())

    def test_active_and_queued_delete(self):
        self.config = replace(self.config, host_response_timeout_seconds=10)
        with patch.dict(os.environ, {"FAKE_CODEX_REQUEST_APPROVAL": "1"}):
            self.restart()
            self.scheduler.start_turn("a", "one", self.body)
            wait_interaction(self.services, self.owner, "one")
            self.scheduler.start_turn("a", "one", self.body | {"idempotencyKey": "second", "mode": "queue"})
            receipt = self.scheduler.deletions.delete("a", "one")
            self.scheduler._wait_for_workers(5)
            self.assertEqual(self.scheduler.deletions.get("a", receipt["deletionId"])["status"], "completed")
            self.assertEqual(self.scheduler.metrics()["turns_started"], 1)
            self.assertEqual(self.scheduler._outstanding_turns, 0)
            self.assertFalse(self.services.state.list_interactions(self.owner, "one"))

    def test_startup_fence_and_deletion_status(self):
        request = self.http()
        entered, release = threading.Event(), threading.Event()
        dispatch = self.services.state.begin_dispatch

        def pause(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return dispatch(*args)

        with patch.object(self.services.state, "begin_dispatch", pause):
            self.scheduler.start_turn("a", "one", self.body)
            try:
                self.assertTrue(entered.wait(5))
                receipt = request("threads/one", method="DELETE", status=202)
                self.assertEqual(receipt["status"], "pending")
                request("threads/one/turns", self.body, status=404)
                request("threads", {"threadId": "one"}, status=409)
            finally:
                release.set()
            self.scheduler._wait_for_workers(5)
        self.assertEqual(request("deletions/" + receipt["deletionId"], method="GET")["status"], "completed")

    def test_failed_overlay_cleanup_retries_on_restart(self):
        turn = self.complete()
        artifact = self.config.overlay_root / turn["turnId"]
        artifact.mkdir()
        with patch.object(self.services.bundles, "cleanup_overlay", side_effect=PermissionError()):
            receipt = self.scheduler.deletions.delete("a", "one")
        self.assertEqual(receipt["status"], "incomplete")
        self.assertEqual(receipt["remainingData"], ["turn_overlays"])
        self.assertEqual(self.scheduler.metrics()["deletions_incomplete"], 1)
        self.assertTrue(artifact.exists())
        self.assertTrue(receipt["retryable"])
        cleanup = BundleRegistry.cleanup_overlay

        def fail_only_owned_artifact(registry, turn_id):
            # Linux preflight must still clean up its own sandbox probes.
            if registry.config.overlay_root / turn_id == artifact:
                raise PermissionError()
            return cleanup(registry, turn_id)

        with patch.object(BundleRegistry, "cleanup_overlay", fail_only_owned_artifact):
            self.restart()
            self.assertTrue(artifact.exists())
            self.assertEqual(self.scheduler.deletions.get("a", receipt["deletionId"])["status"], "incomplete")
        self.restart()
        self.assertFalse(artifact.exists())
        self.assertEqual(self.scheduler.deletions.get("a", receipt["deletionId"])["status"], "completed")

    def test_restart_after_native_deletion_before_receipt_commit(self):
        self.complete()
        delete = self.scheduler.deletions._delete_native

        def crash(thread):
            delete(thread)
            raise SystemExit()

        with patch.object(self.scheduler.deletions, "_delete_native", crash), self.assertRaises(SystemExit):
            self.scheduler.deletions.delete("a", "one")
        receipt = self.services.state.deletion_for_thread(self.owner, "one")
        self.restart()
        self.assertEqual(self.scheduler.deletions.get("a", receipt["deletion_id"])["status"], "completed")

    def test_unverified_native_cleanup_and_host_workspace(self):
        self.complete(codexOptions={"sandbox": "workspace-write"})
        with patch.object(self.scheduler.deletions, "_delete_native", side_effect=AppServerError("private")):
            receipt = self.scheduler.deletions.delete("a", "one")
        self.assertEqual(receipt["remainingData"], ["native_session", "host_workspace"])
        retried = self.scheduler.deletions.delete("a", "one")
        self.assertEqual(retried["deletionId"], receipt["deletionId"])
        self.assertEqual(retried["remainingData"], ["host_workspace"])
        self.assertEqual(retried["status"], "incomplete")
        self.assertTrue(self.config.allowed_workspace_roots[0].exists())

    def test_retention_and_tombstone_protection(self):
        self.config = replace(self.config, tombstone_retention_seconds=3600, thread_retention_seconds=86400)
        self.restart()
        self.scheduler.cancel_by_key("a", "one", self.key)
        self.scheduler.deletions.maintain()
        with self.assertRaisesRegex(ConflictError, "cancelled_before_create"):
            self.scheduler.start_turn("a", "one", self.body)
        state = self.services.state
        with state._conn:
            state._conn.execute("update blocked_turn_keys set created_at='2000-01-01'")
        self.scheduler.deletions.maintain()
        self.assertEqual(self.scheduler.metrics()["turn_tombstones"], 0)
        self.complete()
        self.scheduler.archive_thread("a", "one")
        state.prune_history_before("9999")
        self.assertTrue(state.get_thread(self.owner, "one")["codex_thread_id"])
        self.scheduler.create_thread("b", {"threadId": "one"})
        with state._conn:
            state._conn.execute("update threads set updated_at='2000-01-01' where owner_hash=?", (self.owner,))
        self.scheduler.deletions.maintain()
        self.assertEqual(state.deletion_for_thread(self.owner, "one")["status"], "completed")
        self.assertEqual(self.scheduler.get_thread("b", "one")["status"], "active")

    def test_native_collision_and_profile_replacement_fail_closed(self):
        self.complete()
        self.scheduler.create_thread("b", {"threadId": "two"})
        state = self.services.state
        thread = state.get_thread(self.owner, "one")
        principal = thread["auth_principal_hash"]
        sibling = self.services.auth.hash_owner("b")
        state.set_codex_thread_id(sibling, "two", thread["codex_thread_id"])
        native = self.services.auth.profile_home(principal) / "synthetic-sessions" / thread["codex_thread_id"]
        with patch("codex_broker.deletion.AppServerClient") as client:
            receipt = self.scheduler.deletions.delete("a", "one")
            self.assertEqual(receipt["remainingData"], ["native_session"])
            state.set_codex_thread_id(sibling, "two", "other")
            state.delete_profile(principal, "default")
            state.ensure_profile(principal, "default")
            self.assertEqual(self.scheduler.deletions.delete("a", "one")["status"], "incomplete")
            client.assert_not_called()
        self.assertTrue(native.exists())

    def test_unrecorded_native_start_never_claims_verified_deletion(self):
        self.services.state.begin_native_start(self.owner, "one")
        self.restart()
        receipt = self.scheduler.deletions.delete("a", "one")
        self.assertEqual(receipt["remainingData"], ["unidentified_native_session"])
        self.assertFalse(receipt["retryable"])
        self.assertIsNone(receipt["completedAt"])
        self.assertEqual(self.scheduler.deletions.delete("a", "one"), receipt)

    def test_busy_sibling_is_never_evicted_to_finish_deletion(self):
        self.config = replace(self.config, host_response_timeout_seconds=10)
        self.restart()
        self.scheduler.create_thread("b", {"threadId": "one"})
        with patch.dict(os.environ, {"FAKE_CODEX_REQUEST_APPROVAL": "1"}):
            first = self.scheduler.start_turn("a", "one", self.body)
            approval = wait_interaction(self.services, self.owner, "one")
            self.scheduler.resolve_interaction("a", "one", first["turnId"], approval["interaction_id"],
                                               {"decision": "decline"})
            wait_turn(self.services, "a", "one", first["turnId"])
            self.scheduler._wait_for_workers(5)
            sibling = self.scheduler.start_turn("b", "one", self.body)
            approval = wait_interaction(self.services, self.services.auth.hash_owner("b"), "one")
            receipt = self.scheduler.deletions.delete("a", "one")
            self.assertEqual(receipt["remainingData"], ["native_session"])
            self.assertTrue(receipt["retryable"])
            self.scheduler.resolve_interaction("b", "one", sibling["turnId"], approval["interaction_id"],
                                               {"decision": "decline"})
            self.assertEqual(wait_turn(self.services, "b", "one", sibling["turnId"])["status"], "completed")
            self.scheduler._wait_for_workers(5)
            self.scheduler.deletions.maintain()
            self.assertEqual(self.scheduler.deletions.get("a", receipt["deletionId"])["status"], "completed")

    def test_write_permission_grants_survive_restart_and_require_host_cleanup(self):
        state = self.services.state
        with patch.object(self.scheduler, "_submit_work"):
            turn = self.scheduler.start_turn("a", "one", self.body)
        self.assertTrue(state.begin_dispatch(self.owner, "one", turn["turnId"]))
        for scope, grant in (("turn", {"write": ["/synthetic"]}),
                             ("session", {"entries": [{"access": "write", "path": "/synthetic"}]})):
            with state._conn:
                state._conn.execute("update threads set external_write=0")
            pending = state.create_pending_interaction(self.owner, "one", turn["turnId"], kind="permissions",
                method="item/permissions/requestApproval", request={}, fallback_response={}, product_correlation_id=None,
                codex_thread_id=None, codex_turn_id=None, timeout_seconds=1)
            state.complete_interaction(self.owner, pending["interaction_id"], source="host",
                response={"permissions": {"fileSystem": grant}, "scope": scope})
            self.assertTrue(state.get_thread(self.owner, "one")["external_write"])
        with state._conn:
            state._conn.execute("update threads set external_write=0")
        self.restart()
        result = self.scheduler.deletions.delete("a", "one")
        self.assertEqual(result["remainingData"], ["host_workspace"])

    def test_native_deletion_honors_child_capacity(self):
        self.config = replace(self.config, max_pooled_app_servers=1)
        self.restart()
        self.complete()
        pool = self.services.pool
        with pool.isolated_slot(), patch("codex_broker.deletion.AppServerClient") as start:
            result = self.scheduler.deletions.delete("a", "one")
            start.assert_not_called()
            self.assertTrue(result["retryable"])
            self.assertEqual(result["remainingData"], ["native_session"])
        self.assertEqual(self.scheduler.deletions.delete("a", "one")["status"], "completed")
