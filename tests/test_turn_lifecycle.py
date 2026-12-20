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


class LifecycleTests(unittest.TestCase):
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

        def request(path, body=None, *, status=200, method="POST", owner="a"):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, f"/v1/owners/{owner}/{path}", json.dumps(body) if body else None,
                             {"Authorization": "Bearer test-key", "Content-Type": "application/json"})
                resp = conn.getresponse()
                result = json.loads(resp.read())
                self.assertEqual(resp.status, status, result)
                return result
            finally:
                conn.close()

        return request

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
