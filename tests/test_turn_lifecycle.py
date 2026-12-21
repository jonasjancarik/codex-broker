from __future__ import annotations

import hashlib
import http.client
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from codex_broker.http_api import BrokerHandler, BrokerServices
from codex_broker.scheduler_errors import ConflictError, NotFoundError
from codex_broker.services import BrokerHTTPServer
from test_broker import config_for, wait_turn


class LifecycleFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = replace(config_for(self.root), auth_principal_mappings={"a": "shared", "b": "shared"})
        self.services = BrokerServices.build(self.config)
        self.addCleanup(self.close)
        self.scheduler = self.services.scheduler
        self.thread = self.scheduler.create_thread("a", {"threadId": "one"})["threadId"]
        self.owner = self.services.auth.hash_owner("a")
        self.key = {"idempotencyKey": "reservation/1"}
        self.body = {**self.key, "productCorrelationId": "r", "input": [{"type": "text", "text": "Příliš 🐘"}]}

    def close(self):
        self.services.scheduler.shutdown("interrupt", 2)
        self.services.pool.close_all()
        self.services.state.close()

    def restart(self):
        self.close()
        self.services = BrokerServices.build(self.config)
        self.scheduler = self.services.scheduler

    def http(self):
        services = self.services

        class Handler(BrokerHandler):
            broker = services

        server = BrokerHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

        def request(path, body=None, *, status=200, method="POST", owner="a", compat=False):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                url = f"/v1/{path}" if compat else f"/v1/owners/{owner}/{path}"
                key = "blocked" if compat else "test-key"
                conn.request(method, url, json.dumps(body) if body else None,
                             {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
                resp = conn.getresponse()
                result = json.loads(resp.read())
                self.assertEqual(resp.status, status, result)
                return result
            finally:
                conn.close()

        return request


class LifecycleTests(LifecycleFixture, unittest.TestCase):
    def test_lost_response_and_conflicts(self):
        request = self.http()
        path = "threads/one/turns"
        changes = self.services.state._conn.total_changes
        request(path + "/lookup", self.key, status=404)
        self.assertEqual(changes, self.services.state._conn.total_changes)
        self.assertEqual(self.services.pool.metrics().get("pool_size", 0), 0)
        request(path, self.body, status=202)
        recovered = request(path + "/lookup", self.key)
        fingerprint = hashlib.sha256(json.dumps(self.body, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(recovered["execution"]["requestFingerprint"], fingerprint)
        retry = request(path, dict(reversed(self.body.items())), status=202)
        self.assertEqual(retry["turnId"], recovered["turnId"])
        self.assertEqual(retry["execution"]["requestFingerprint"], fingerprint)
        for override in ({"input": [{"text": "different"}]}, {"codexOptions": {"model": "other"}},
                         {"bundleId": "missing"}, {"mode": "steer"}, {"configProfile": "other"}):
            self.assertEqual(request(path, self.body | override, status=409)["error"], "idempotency_conflict")
        self.scheduler.create_thread("b", {"threadId": "one"})
        request(path + "/lookup", self.key, owner="b", status=404)
        self.assertEqual(wait_turn(self.services, "a", "one", recovered["turnId"])["status"], "completed")
        self.assertEqual(self.scheduler.metrics()["turns_started"], 1)

    def test_lookup_survives_restart_and_pruning(self):
        turn = self.scheduler.start_turn("a", "one", self.body)
        wait_turn(self.services, "a", "one", turn["turnId"])
        self.services.state.prune_raw_events_before("9999")
        self.services.state.prune_excess_events(0)
        self.restart()
        found = self.scheduler.lookup_turn("a", "one", self.key)
        self.assertEqual(found["status"], "completed")
        self.assertEqual(found["finalReply"], "hello")
        self.assertEqual(found["turnId"], turn["turnId"])
        self.services.state.prune_history_before("9999")
        for operation in (self.scheduler.lookup_turn, self.scheduler.start_turn):
            with self.assertRaisesRegex(ConflictError, "idempotency_expired"):
                operation("a", "one", self.body)

    def test_preemptive_cancel_and_late_create(self):
        with self.assertRaises(NotFoundError):
            self.scheduler.cancel_by_key("b", "one", self.key)
        first = self.scheduler.cancel_by_key("a", "one", self.key)
        self.assertIsNone(first["turnId"])
        self.restart()
        self.assertEqual(self.scheduler.cancel_by_key("a", "one", self.key), first)
        for operation in (self.scheduler.lookup_turn, self.scheduler.start_turn):
            with self.assertRaisesRegex(ConflictError, "cancelled_before_create"):
                operation("a", "one", self.body)
        self.assertEqual(self.scheduler.metrics()["turns_started"], 0)

    def test_startup_and_queued_cancellation(self):
        entered, release = threading.Event(), threading.Event()
        checkout = self.services.pool.checkout

        def blocked(**kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return checkout(**kwargs)

        with patch.object(self.services.pool, "checkout", blocked), patch.object(
            self.scheduler, "_ensure_codex_thread", side_effect=AssertionError("cancelled work launched")
        ) as launch:
            try:
                first = self.scheduler.start_turn("a", "one", self.body)
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.scheduler.lookup_turn("a", "one", self.key)["status"], "starting")
                queued = self.body | {"idempotencyKey": "queued", "mode": "queue"}
                self.assertEqual(self.scheduler.start_turn("a", "one", queued)["status"], "queued")
                self.assertEqual(self.scheduler.cancel_by_key("a", "one", queued)["cancellationOutcome"], "prevented")
                stopped = self.scheduler.interrupt_turn("a", "one", first["turnId"])
                self.assertEqual(stopped["status"], "interrupted")
                self.assertEqual(self.scheduler.cancel_by_key("a", "one", self.key), stopped)
            finally:
                release.set()
            self.scheduler._wait_for_workers(5)
            launch.assert_not_called()
        self.assertEqual(self.scheduler._outstanding_turns, 0)
        self.assertEqual(len([e for e in self.services.state.list_events(self.owner, "one")
                              if e["event_type"] == "turn.interrupted"]), 2)

    def test_concurrent_cancel_during_tool_request(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        from test_broker import wait_interaction

        self.config = replace(self.config, host_response_timeout_seconds=10)
        with patch.dict(os.environ, {"FAKE_CODEX_REQUEST_MCP_ELICITATION": "1"}):
            self.restart()
            request = self.http()
            turn = self.scheduler.start_turn("a", "one", self.body)
            wait_interaction(self.services, self.owner, "one")
            self.assertEqual(self.scheduler.lookup_turn("a", "one", self.key)["status"], "running")
            path = "threads/one/turns/cancel-by-key"
            request(path, self.key | {"productCorrelationId": "wrong"}, status=409)
            with ThreadPoolExecutor(4) as executor:
                results = list(executor.map(lambda _: request(path, self.key), range(4)))
            self.assertTrue(all(result["cancellationRequested"] for result in results))
            final = wait_turn(self.services, "a", "one", turn["turnId"])
            self.assertEqual(final["cancellationOutcome"], "interrupted")
            self.assertEqual(final["status"], "interrupted")
            self.assertEqual(request(path, self.key)["turnId"], turn["turnId"])
            self.assertEqual(len([e for e in self.services.state.list_events(self.owner, "one")
                                  if e["event_type"] in ("turn.interrupted", "turn.completed", "turn.failed")]), 1)

    def test_completion_wins_and_restart_does_not_confirm_uncertain_stop(self):
        turn = self.scheduler.start_turn("a", "one", self.body)
        final = wait_turn(self.services, "a", "one", turn["turnId"])
        self.assertEqual(self.scheduler.cancel_by_key("a", "one", self.key), final)
        self.scheduler._wait_for_workers(5)
        with patch.object(self.scheduler, "_submit_work"):
            for key in ("before", "after"):
                thread = self.scheduler.create_thread("a", {"threadId": key})
                pending = self.scheduler.start_turn("a", thread["threadId"], self.body)
                if key == "after":
                    self.assertTrue(self.services.state.begin_dispatch(self.owner, key, pending["turnId"]))
                self.services.state.request_cancellation(self.owner, key, pending["turnId"])
        self.restart()
        self.assertEqual(self.scheduler.lookup_turn("a", "before", self.key)["cancellationOutcome"], "prevented")
        unknown = self.scheduler.lookup_turn("a", "after", self.key)
        self.assertEqual(unknown["cancellationOutcome"], "unknown")
        self.assertEqual(unknown["errorCode"], "broker_restarted")
        self.assertEqual(self.scheduler.metrics()["cancellations_unconfirmed"], 1)

    def test_static_readiness_and_pinned_admission(self):
        import os
        request = self.http()
        path = self.root / "bundles" / "research.json"
        endpoint = "bundles/research/readiness"
        secret = "private-callback-secret-789"
        manifest = {"id": "research", "version": "1.0", "tools": [
            {"name": "lookup", "http": {"url": "http://localhost/evidence",
                                        "headers": {"Authorization": "env:SYNTHETIC_TOOL_TOKEN"}}}]}
        with patch.dict(os.environ, {"SYNTHETIC_TOOL_TOKEN": secret}), patch.object(
            self.services.pool, "checkout", side_effect=AssertionError("unexpected runtime")
        ) as checkout:
            def check(ready=False, suffix=""):
                result = request(endpoint + suffix, method="GET")
                self.assertEqual(result["ready"], ready, result)
                self.assertNotIn(secret, str(result))
                self.assertNotIn(str(self.root), str(result))
                return result

            check()
            path.write_text("{bad")
            check()
            path.write_text(json.dumps(manifest).replace("localhost", "blocked.invalid"))
            check()
            path.write_text(json.dumps(manifest))
            check(suffix="?configProfile=missing")
            digest = check(True)["digest"]
            self.assertIsNone(self.services.state.get_bundle_record("research"))
            with patch.dict(os.environ, {"SYNTHETIC_TOOL_TOKEN": ""}):
                self.assertEqual(check()["checks"]["requiredEnvironment"], "failed")
            path.write_text(json.dumps(manifest | {"version": "2.0"}))
            body = self.body | {"bundleId": "research", "expectedBundleDigest": digest}
            error = request("threads/one/turns", body, status=409)
            self.assertEqual(error["error"], "bundle_digest_mismatch")
            self.assertEqual(error["actualDigest"], check(True)["digest"])
            request("threads/one/turns/lookup", self.key, status=404)
            checkout.assert_not_called()

    def test_resource_changes_after_queue_and_idempotent_recovery(self):
        root = self.root / "bundles"
        skill = root / "expert"
        skill.mkdir()
        (skill / "SKILL.md").write_text("v1")
        prompt = root / "instructions.txt"
        manifest = root / "research.json"
        manifest.write_text(json.dumps({"id": "research", "prompts": [{"path": str(prompt)}],
            "skills": [{"name": "expert", "source": {"type": "mount", "path": str(skill)}}]}))
        ready = lambda: self.scheduler.bundle_readiness("a", "research")
        self.assertFalse(ready()["ready"])
        prompt.write_text("first")
        digest = ready()["digest"]
        (skill / "file").write_text("changed")
        self.assertNotEqual(digest, ready()["digest"])
        self.scheduler.create_thread("a", {"threadId": "bound", "bundleId": "research"})
        entered, release = threading.Event(), threading.Event()
        dispatch = self.services.state.begin_dispatch

        def hold(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return dispatch(*args)

        with patch.object(self.services.state, "begin_dispatch", side_effect=hold) as calls:
            try:
                first = self.scheduler.start_turn("a", "bound", self.body)
                self.assertTrue(entered.wait(5))
                body = self.body | {"idempotencyKey": "second", "mode": "queue",
                                    "expectedBundleDigest": ready()["digest"]}
                queued = self.scheduler.start_turn("a", "bound", body)
                prompt.write_text("replacement")
                self.assertNotEqual(body["expectedBundleDigest"], ready()["digest"])
            finally:
                release.set()
            self.assertEqual(wait_turn(self.services, "a", "bound", first["turnId"])["status"], "completed")
            failed = wait_turn(self.services, "a", "bound", queued["turnId"])
            self.assertEqual(failed["errorCode"], "bundle_digest_mismatch")
            self.assertIsNone(failed["finalReply"])
            self.assertEqual(calls.call_count, 1)
        manifest.rename(root / "removed")
        self.assertFalse(ready()["ready"])
        self.assertEqual(self.scheduler.start_turn("a", "bound", body)["turnId"], queued["turnId"])
        with self.assertRaisesRegex(ConflictError, "bundle_unavailable"):
            self.scheduler.start_turn("a", "bound", self.body | {"idempotencyKey": "new"})

    def test_shared_principal_registration_resume_and_final_reply(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        self.scheduler.create_thread("b", {"threadId": "one"})
        with patch.dict(os.environ, {"FAKE_CODEX_RESPONSE_TEXT": "safe synthetic answer"}):
            with ThreadPoolExecutor(2) as executor:
                for key in ("first", "follow-up"):
                    def submit(owner):
                        result = self.scheduler.start_turn(owner, "one", self.body | {"idempotencyKey": key})
                        return wait_turn(self.services, owner, "one", result["turnId"])
                    turns = list(executor.map(submit, ("a", "b")))
                    self.scheduler._wait_for_workers(5)
                    self.assertNotEqual(turns[0]["turnId"], turns[1]["turnId"])
                    for owner, turn in zip(("a", "b"), turns):
                        self.assertEqual(turn["finalReply"], "safe synthetic answer")
                        events = self.services.state.list_events(self.services.auth.hash_owner(owner), "one",
                                                                 turn_id=turn["turnId"])
                        for kind in ("thread.started" if key == "first" else "thread.resumed",
                                     "message.completed", "turn.completed"):
                            self.assertEqual([e["ambiguous"] for e in events if e["event_type"] == kind], [False], kind)

    def test_completion_wins_after_intent_before_interrupt(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        from test_broker import wait_interaction
        self.config = replace(self.config, host_response_timeout_seconds=10)
        with patch.dict(os.environ, {"FAKE_CODEX_REQUEST_APPROVAL": "1"}):
            self.restart()
            turn = self.scheduler.start_turn("a", "one", self.body)
            interaction = wait_interaction(self.services, self.owner, "one")
            entered, release = threading.Event(), threading.Event()

            def hold(context):
                entered.set()
                self.assertTrue(release.wait(5))

            with patch.object(self.scheduler, "_send_cancellation", hold), ThreadPoolExecutor(1) as executor:
                cancel = executor.submit(self.scheduler.cancel_by_key, "a", "one", self.key)
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(self.scheduler.lookup_turn("a", "one", self.key)["cancellationOutcome"], "pending")
                    with self.assertRaises(ConflictError):
                        self.scheduler.resolve_interaction("a", "one", turn["turnId"], interaction["interaction_id"],
                                                           {"decision": "accept"})
                    ctx = self.scheduler._active_context(self.owner, "one")
                    with patch.object(ctx.client, "send") as send:
                        ctx.client._handle_interaction_request("item/commandExecution/requestApproval", 123,
                                                               {}, ctx, False)
                        send.assert_called_once_with({"id": 123, "result": {"decision": "decline"}})
                    # Release the pending request by safe fallback. The fake
                    # runtime can still complete before interrupt delivery.
                    ctx.client.cancel_turn_interactions(ctx)
                    final = wait_turn(self.services, "a", "one", turn["turnId"])
                    self.assertEqual(final["cancellationOutcome"], "completed")
                    self.assertEqual(final["finalReply"], "hello")
                finally:
                    release.set()
                self.assertEqual(cancel.result()["status"], "completed")

    def test_final_reply_is_sanitized_and_ignores_commentary(self):
        from codex_broker.scheduler import BrokerTurnContext
        from codex_broker.security import REDACTED
        secret = "sentinel-must-be-hidden-938"
        self.services.sanitizer.register("test", secret)
        with patch.object(self.scheduler, "_submit_work"):
            turn = self.scheduler.start_turn("a", "one", self.body)
        ctx = BrokerTurnContext(state=self.services.state, owner_hash=self.owner,
            auth_principal_hash=turn["authPrincipalHash"], thread_id="one", turn_id=turn["turnId"],
            codex_thread_id="native", product_correlation_id="r", debug_raw_events=False)
        for text, phase, ambiguous in ((secret, "final_answer", False), ("comment", "commentary", False),
                                       ("ambiguous", "final_answer", True)):
            ctx.handle_notification("item/completed", {"item": {"type": "agentMessage", "id": "test",
                                    "text": text, "phase": phase}}, ambiguous=ambiguous)
        ctx.handle_notification("turn/completed", {"turn": {"status": "completed"}}, ambiguous=False)
        ctx.handle_notification("item/completed", {"item": {"type": "agentMessage", "id": "late",
                                    "text": "must not replace the committed answer"}}, ambiguous=False)
        self.scheduler._persist_context_terminal(ctx)
        self.assertEqual(self.scheduler.lookup_turn("a", "one", self.key)["finalReply"], REDACTED)
        self.assertEqual(self.services.state._conn.execute("select final_reply from turns").fetchone()[0], REDACTED)

    def test_strict_mapping_denies_unmapped_owners_on_every_route(self):
        from codex_broker.openai_auth import compatibility_key_digest
        self.config = replace(self.config, require_owner_mapping=True,
            auth_principal_mappings={"b": "shared"},
            openai_compat_bindings={compatibility_key_digest("blocked"): {"ownerId": "a"}})
        self.restart()
        request = self.http()
        for path, method in (("threads/one", "GET"), ("threads/one/events", "GET"),
                             ("threads/one/turns/lookup", "POST"), ("threads/one/turns/cancel-by-key", "POST"),
                             ("threads/one", "DELETE"), ("auth/status", "GET"), ("audit-logs", "GET"),
                             ("bundles/research/readiness", "GET"), ("threads", "POST")):
            request(path, self.key, method=method, status=403)
        request("threads", {"threadId": "one"}, owner="shared", status=403)
        request("threads", {"threadId": "one"}, owner="b", status=201)
        self.assertFalse(self.services.auth.resolve_scope("b").shared_auth_principal)
        for path in ("models", "responses/missing", "responses/missing/input_items"):
            request(path, method="GET", status=403, compat=True)

    def test_readiness_rejects_malformed_policy_and_mcp_settings(self):
        manifest = self.root / "bundles" / "policy.json"
        tool = {"name": "lookup", "http": {"url": "http://localhost/evidence"}}
        server = {"name": "host", "command": "python"}
        cases = [{"tools": [tool | {"policy": {"approval": value}}]} for value in (False, 0, "", [], None)]
        cases += [{"mcpServers": [server | fields]} for fields in (
            {"args": "abc"}, {"env": ["bad"]}, {"cwd": str(self.root / "workspace" / "missing")})]
        for case in cases:
            with self.subTest(case=case):
                manifest.write_text(json.dumps({"id": "policy"} | case))
                self.assertFalse(self.scheduler.bundle_readiness("a", "policy")["ready"])
                with self.assertRaisesRegex(ConflictError, "bundle_unavailable"):
                    self.scheduler.start_turn("a", "one", self.body | {"bundleId": "policy"})

    def test_interrupt_shutdown_during_checkout_prevents_late_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor
        entered, release, scanned = threading.Event(), threading.Event(), threading.Event()
        checkout = self.services.pool.checkout
        interrupt = self.scheduler._interrupt_active_contexts

        def hold(**kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return checkout(**kwargs)

        def scan(message):
            interrupt(message)
            scanned.set()

        with patch.object(self.services.pool, "checkout", hold), patch.object(
            self.scheduler, "_interrupt_active_contexts", scan
        ), ThreadPoolExecutor(1) as executor:
            turn = self.scheduler.start_turn("a", "one", self.body)
            try:
                self.assertTrue(entered.wait(3))
                shutdown = executor.submit(self.scheduler.shutdown, "interrupt", 5)
                self.assertTrue(scanned.wait(3))
            finally:
                release.set()
            shutdown.result(5)
        result = self.scheduler.get_turn("a", "one", turn["turnId"])
        self.assertEqual(result["status"], "interrupted")
        self.assertIsNone(result["startedAt"])
