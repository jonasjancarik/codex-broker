import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

from codex_broker.ephemeral import OneShotClient
from codex_broker.scheduler_errors import ConflictError
from test_turn_lifecycle import LifecycleFixture


class EphemeralTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.body = {**self.key, "model": "synthetic", "effort": "low", "modelVerbosity": "low",
                     "input": "ephemeral-sentinel-input"}
        self.root_dir = self.config.data_dir / "ephemeral"

    def test_one_response_no_replay_or_chat_history(self):
        request = self.http()
        with patch.dict(os.environ, {"FAKE_CODEX_RESPONSE_TEXT": "ephemeral-sentinel-answer",
                                     "FAKE_CODEX_EXPECT_TURN_PARAMS": '{"effort":"low","environments":[],"summary":"none","model":"synthetic"}'}):
            reply = request("ephemeral", self.body)
            self.assertEqual(reply["status"], "completed", reply)
            self.assertEqual(reply.pop("finalReply"), "ephemeral-sentinel-answer")
            self.assertEqual(reply["cleanup"], "completed")
            self.assertEqual(request("ephemeral/lookup", self.key), reply)
            self.assertEqual(request("ephemeral/cancel", self.key), reply)
            request("ephemeral", self.body, status=409)
            request("ephemeral/lookup", self.key, owner="b", status=404)
            other = request("ephemeral", self.body, owner="b")
            self.assertNotEqual(other["runId"], reply["runId"])
            self.assertEqual(other["status"], "completed")
        self.assertEqual(list(self.root_dir.iterdir()), [])
        state = self.services.state
        self.assertNotIn("ephemeral-sentinel", "\n".join(state._conn.iterdump()))
        self.assertNotIn(self.key["idempotencyKey"], "\n".join(state._conn.iterdump()))
        self.assertEqual(state._conn.execute("select count(*) from threads").fetchone()[0], 1)
        for table in ("turns", "events", "pending_interactions", "audit_logs"):
            self.assertEqual(state._conn.execute(f"select count(*) from {table}").fetchone()[0], 0)
        self.assertFalse(list(self.config.auth_root.rglob("synthetic-sessions")))

    def test_rejects_capabilities_and_persistent_fallback(self):
        request = self.http()
        for field in ("cwd", "codexOptions", "bundleId", "profile", "authPrincipalId", "tools", "webSearch",
                      "imageGeneration", "threadId", "stream", "retention"):
            request("ephemeral", self.body | {field: "untrusted"}, status=400)
        for flag in ({"retention": {"mode": "ephemeral"}}, {"ephemeral": True}):
            request("threads/one/turns", {"input": [{"type": "text", "text": "test"}]} | flag, status=400)
        self.assertFalse(self.root_dir.exists())

    def test_unverified_isolation_never_sends_prompt(self):
        methods = []
        original = OneShotClient.request

        def observe(client, method, *args, **kwargs):
            methods.append(method)
            return original(client, method, *args, **kwargs)

        with patch.dict(os.environ, {"FAKE_CODEX_IGNORE_ISOLATION": "1"}), patch.object(OneShotClient, "request", observe):
            result = self.scheduler.ephemeral.submit("a", self.body)
        self.assertEqual(result["status"], "isolation_unverified")
        self.assertNotIn("turn/start", methods)
        self.assertEqual(result["cleanup"], "completed")

    def test_cancel_before_start_and_during_execution(self):
        request = self.http()
        result = request("ephemeral/cancel", self.key)
        self.assertEqual(result["status"], "cancelled")
        request("ephemeral", self.body, status=409)
        key = {"idempotencyKey": "running"}
        entered = threading.Event()
        original = OneShotClient.request

        def signal(client, method, *args, **kwargs):
            response = original(client, method, *args, **kwargs)
            if method == "turn/start":
                entered.set()
            return response

        with patch.dict(os.environ, {"FAKE_CODEX_TURN_DELAY": "10"}), patch.object(
            OneShotClient, "request", signal
        ), ThreadPoolExecutor(1) as executor:
            job = executor.submit(request, "ephemeral", self.body | key)
            self.assertTrue(entered.wait(3))
            self.assertEqual(request("ephemeral/lookup", key)["status"], "running")
            self.assertIn(request("ephemeral/cancel", key)["status"], ("stopping", "cancelled"))
            final = job.result(5)
        self.assertEqual(final["status"], "cancelled")
        self.assertNotIn("finalReply", final)
        self.assertEqual(final["cleanup"], "completed")

    def test_restart_reclaims_abandoned_directory_and_blocks_reuse(self):
        with patch("codex_broker.ephemeral.shutil.rmtree", side_effect=PermissionError()):
            reply = self.scheduler.ephemeral.submit("a", self.body)
        self.assertEqual(reply["cleanup"], "incomplete")
        self.assertNotIn("finalReply", reply)
        self.assertTrue((self.root_dir / reply["runId"]).exists())
        with self.services.state._conn:
            self.services.state._conn.execute("update ephemeral_runs set status='running',cleanup='pending'")
        self.restart()
        found = self.scheduler.ephemeral.lookup("a", self.key)
        self.assertEqual((found["status"], found["cleanup"]), ("abandoned", "completed"))
        self.assertEqual(list(self.root_dir.iterdir()), [])
        with self.assertRaises(ConflictError):
            self.scheduler.ephemeral.submit("a", self.body)

    def test_failure_and_timeout_cleanup(self):
        with patch.dict(os.environ, {"FAKE_CODEX_CRASH_ON_TURN": "1"}):
            result = self.scheduler.ephemeral.submit("a", self.body)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cleanup"], "completed")
        self.config = replace(self.config, turn_timeout_seconds=0.5)
        self.restart()
        with patch.dict(os.environ, {"FAKE_CODEX_TURN_DELAY": "10"}):
            result = self.scheduler.ephemeral.submit("a", self.body | {"idempotencyKey": "timeout"})
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(result["cleanup"], "completed")
        self.assertEqual(list(self.root_dir.iterdir()), [])

    def test_queued_cancel_releases_capacity_and_profile_replacement_blocks_dispatch(self):
        self.config = replace(self.config, max_active_turns=1, max_outstanding_turns_per_owner=1)
        self.restart()
        runs = self.scheduler.ephemeral
        release, queued = threading.Event(), threading.Event()
        pool = self.scheduler._executor
        occupying = pool.submit("other", lambda: release.wait(5))
        original = pool.submit

        def observe(*args):
            future = original(*args)
            queued.set()
            return future

        with patch.object(pool, "submit", observe), ThreadPoolExecutor(1) as executor:
            try:
                first = executor.submit(runs.submit, "a", self.body)
                self.assertTrue(queued.wait(3))
                with self.assertRaisesRegex(ConflictError, "owner_capacity_exceeded"):
                    self.scheduler.start_turn("a", "one", {"input": [{"type": "text", "text": "test"}]})
                runs.lookup("a", self.key, cancel=True)
                self.assertEqual(first.result(2)["status"], "cancelled")
                self.assertFalse(pool.pending)
                queued.clear()
                second = executor.submit(runs.submit, "a", self.body | {"idempotencyKey": "second"})
                self.assertTrue(queued.wait(3))
                principal = self.services.auth.resolve_scope("a").auth_principal_hash
                self.services.state.delete_profile(principal, "default")
                self.services.state.ensure_profile(principal, "default")
            finally:
                release.set()
            occupying.result(3)
            self.assertEqual(second.result(3)["status"], "profile_changed")

    def test_missing_runtime_isolation_and_tool_request_fail_closed(self):
        with patch.dict(os.environ, {"FAKE_CODEX_REQUEST_APPROVAL": "1"}):
            result = self.scheduler.ephemeral.submit("a", self.body)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cleanup"], "completed")
        self.assertEqual(self.services.state._conn.execute("select count(*) from pending_interactions").fetchone()[0], 0)

    def test_profile_contention_cannot_outlive_deadline_or_cancellation(self):
        self.config = replace(self.config, turn_timeout_seconds=0.4)
        self.restart()
        runs = self.scheduler.ephemeral
        auth = self.services.auth
        principal = auth.resolve_scope("a").auth_principal_hash
        entered = threading.Event()
        guard = auth.profile_guard

        def observe(*args, **kwargs):
            entered.set()
            return guard(*args, **kwargs)

        with ThreadPoolExecutor(1) as executor, guard(principal), patch.object(auth, "profile_guard", observe), \
                patch("codex_broker.ephemeral.OneShotClient") as start:
            for status in ("timed_out", "cancelled"):
                entered.clear()
                key = {"idempotencyKey": status}
                future = executor.submit(runs.submit, "a", self.body | key)
                self.assertTrue(entered.wait(2))
                if status == "cancelled":
                    runs.lookup("a", key, cancel=True)
                result = future.result(2)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["cleanup"], "completed")
            start.assert_not_called()

    def test_drain_shutdown_allows_an_admitted_one_shot_to_finish(self):
        started, release, waiting = threading.Event(), threading.Event(), threading.Event()
        invoke = self.scheduler.ephemeral._invoke
        wait = self.scheduler._wait_for_workers

        def blocked(*args):
            started.set()
            self.assertTrue(release.wait(5))
            return invoke(*args)

        def observe(timeout):
            waiting.set()
            wait(timeout)

        with patch.object(self.scheduler.ephemeral, "_invoke", blocked), patch.object(
            self.scheduler, "_wait_for_workers", observe
        ), ThreadPoolExecutor(2) as executor:
            result = executor.submit(self.scheduler.ephemeral.submit, "a", self.body)
            try:
                self.assertTrue(started.wait(3))
                shutdown = executor.submit(self.scheduler.shutdown, "drain", 5)
                self.assertTrue(waiting.wait(3))
            finally:
                release.set()
            shutdown.result(5)
            self.assertEqual(result.result(5)["status"], "completed")
