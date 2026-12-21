"""Schedule runnable thread heads by owner, without parking workers on semaphores."""
from __future__ import annotations

import threading
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable


class FairExecutor:
    def __init__(self, workers: int, owner_limit: int) -> None:
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codex-turn")
        self.workers = workers
        self.limit = owner_limit or workers
        self.lock = threading.RLock()
        self.pending: dict[str, deque[tuple[Future, Callable]]] = {}
        self.active: Counter[str] = Counter()
        self.last: str | None = None
        self.closed = False

    def submit(self, owner: str, task: Callable) -> Future:
        future = Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("Broker executor is closed.")
            self.pending.setdefault(owner, deque()).append((future, task))
            future.add_done_callback(lambda f: self._discard(owner, f) if f.cancelled() else None)
            self._dispatch()
        return future

    def _discard(self, owner, future):
        # A cancelled one-shot must not leave the prompt captured in a
        # waiting callable until the owner's next available worker.
        with self.lock:
            queue = self.pending.get(owner)
            if queue:
                remaining = deque(item for item in queue if item[0] is not future)
                if len(remaining) != len(queue):
                    # Future.cancel alone does not wake concurrent.futures.wait.
                    future.set_running_or_notify_cancel()
                if remaining:
                    self.pending[owner] = remaining
                else:
                    del self.pending[owner]

    def _dispatch(self) -> None:
        while not self.closed and self.active.total() < self.workers:
            eligible = [owner for owner in self.pending if self.active[owner] < self.limit]
            if not eligible:
                return
            owner = next((key for key in eligible if key != self.last), eligible[0])
            queue = self.pending.pop(owner)
            future, task = queue.popleft()
            if queue:
                self.pending[owner] = queue
            if not future.set_running_or_notify_cancel():
                continue
            self.active[owner] += 1
            self.last = owner
            self.pool.submit(self._run, owner, future, task)

    def _run(self, owner: str, future: Future, task: Callable) -> None:
        try:
            future.set_result(task())
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            with self.lock:
                self.active[owner] -= 1
                if not self.active[owner]:
                    del self.active[owner]
                self._dispatch()

    def shutdown(self) -> None:
        with self.lock:
            self.closed = True
            pending = self.pending
            self.pending = {}
        for queue in pending.values():
            for future, _ in queue:
                future.cancel()
                future.set_running_or_notify_cancel()
        self.pool.shutdown(wait=False)
