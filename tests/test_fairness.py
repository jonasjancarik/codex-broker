from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from codex_broker.fair_executor import FairExecutor
from codex_broker.scheduler_errors import ConflictError
from test_turn_lifecycle import LifecycleFixture


class FairnessTests(LifecycleFixture, unittest.TestCase):
    def test_round_robin_skips_cancelled_jobs(self):
        pool = FairExecutor(1, 0)
        started, release = Event(), Event()
        order = []
        try:
            pool.submit("a", lambda: (started.set(), release.wait(5)))
            self.assertTrue(started.wait(5))
            jobs = [pool.submit(owner, lambda name=name: order.append(name))
                    for owner, name in (("a","a1"), ("a","a2"), ("b","skip"), ("b","b1"), ("b","b2"))]
            self.assertTrue(jobs[2].cancel())
            release.set()
            for job in jobs:
                if not job.cancelled():
                    job.result(5)
            self.assertEqual(order, ["b1", "a1", "b2", "a2"])
        finally:
            release.set()
            pool.shutdown()

    def test_shared_principal_has_independent_owner_capacity(self):
        self.config = replace(self.config, max_active_turns=2, max_active_turns_per_owner=1,
                              max_outstanding_turns_per_owner=2)
        self.restart()
        self.scheduler.create_thread("a", {"threadId": "two"})
        self.scheduler.create_thread("b", {"threadId": "one"})
        started, release, sibling, second = Event(), Event(), Event(), Event()

        def run(owner, thread, *args, **kwargs):
            if owner != self.owner:
                sibling.set()
            elif thread == "one":
                started.set()
                release.wait(5)
            else:
                second.set()

        with patch.object(self.scheduler, "_run_turn", run):
            try:
                first = self.scheduler.start_turn("a", "one", self.body)
                self.assertTrue(started.wait(5))
                self.scheduler.start_turn("a", "two", self.body)
                with self.assertRaisesRegex(ConflictError, "owner_capacity_exceeded"):
                    self.scheduler.start_turn("a", "one", self.body | {"mode": "queue", "idempotencyKey": "other"})
                self.assertEqual(self.scheduler.start_turn("a", "one", self.body)["turnId"], first["turnId"])
                self.scheduler.start_turn("b", "one", self.body)
                self.assertTrue(sibling.wait(5))
                self.assertFalse(second.is_set())
            finally:
                release.set()
                self.scheduler._wait_for_workers(5)
            self.assertTrue(second.is_set())

    def test_prevented_executor_heads_release_capacity_without_waiting_for_other_threads(self):
        self.config = replace(self.config, max_active_turns=1, max_outstanding_turns_per_owner=2)
        self.restart()
        self.scheduler.create_thread("a", {"threadId": "two"})
        release = Event()
        blocker = self.scheduler._executor.submit("other", lambda: release.wait(5))
        try:
            self.scheduler.start_turn("a", "one", self.body)
            self.scheduler.start_turn("a", "one", self.body | {"mode": "queue", "idempotencyKey": "next"})
            self.scheduler.cancel_by_key("a", "one", self.key)
            self.assertEqual(self.scheduler._outstanding_turns, 1)
            self.assertEqual(self.scheduler.lookup_turn("a", "one", {"idempotencyKey": "next"})["status"], "starting")
            self.scheduler.cancel_by_key("a", "one", {"idempotencyKey": "next"})
            self.scheduler.start_turn("a", "one", self.body | {"idempotencyKey": "new"})
            self.assertEqual(self.scheduler.deletions.delete("a", "one")["status"], "completed")
            self.assertEqual(self.scheduler._outstanding_turns, 0)
            self.assertFalse(self.scheduler._executor.pending)
        finally:
            release.set()
            blocker.result(5)
