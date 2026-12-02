# Author: Maurizio Verde — LastReload
"""Admission and quiescence for fast HTTP process shutdown, not a work scheduler.

close() never closes SQLite under an admitted operation or live registered worker.
False leaves stores open: an embedder must retry after its callers finish. The HTTP
process owner instead exits without Python teardown (see server.serve).
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import threading
import time

STOP_WAIT_S = 0.5
STOP_BODY = {"error": {"message": "proxy is stopping", "type": "server_error", "code": "proxy_stopping"}}


class StoppingError(RuntimeError):
    pass


class Lifecycle:
    def __init__(self):
        self.cv = threading.Condition()
        self.stopping = False
        self.active = 0
        self._workers = []
        self._close_lock = threading.Lock()
        self._closed = False

    def check(self):
        """Recheck after waiting for a request lock, before managed work begins."""
        with self.cv:
            if self.stopping:
                raise StoppingError("proxy is stopping")

    @contextmanager
    def operation(self):
        with self.cv:
            if self.stopping:
                raise StoppingError("proxy is stopping")
            self.active += 1
        try:
            yield
        finally:
            with self.cv:
                self.active -= 1
                self.cv.notify_all()

    def start_worker(self, worker, thread):
        # Registration and start are indivisible with respect to stop. No network
        # or request-lock acquisition is allowed while holding this short mutex.
        with self.cv:
            if self.stopping:
                worker.stop()
                return worker
            worker.th = thread
            self._workers.append(worker)
            try:
                thread.start()
            except BaseException:
                self._workers.remove(worker)
                worker.th = None
                raise
        return worker

    def workers(self):
        with self.cv:
            return tuple(self._workers)

    def stop(self):
        with self.cv:
            self.stopping = True
            workers = tuple(self._workers)
            for worker in workers:
                worker.stop()
            self.cv.notify_all()
            return workers

    def close(self, stores, timeout=STOP_WAIT_S):
        """Freeze admissions/workers, wait one shared budget, close only if idle.

        stores is evaluated only after quiescence, so a runtime being constructed
        at stop cannot race dictionary iteration or escape resource cleanup.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        workers = self.stop()
        if not self._close_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            if self._closed:
                return True
            for worker in workers:
                if worker.th is not None:
                    worker.th.join(max(0.0, deadline - time.monotonic()))
            with self.cv:
                while self.active:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self.cv.wait(remaining)
                if any(w.th is not None and w.th.is_alive() for w in workers):
                    return False
            seen = set()
            for store in stores():
                if id(store) not in seen:
                    store.db.close()
                    seen.add(id(store))
            self._closed = True
            return True
        finally:
            self._close_lock.release()


def managed(fn):
    """Protect public in-process operations; raw Store access remains caller-owned."""
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self.lifecycle.operation():
            return fn(self, *args, **kwargs)
    return call


def managed_chat(fn):
    protected = managed(fn)
    @wraps(fn)
    def call(self, *args, **kwargs):
        try:
            return protected(self, *args, **kwargs)
        except StoppingError:
            return 503, STOP_BODY, {}
    return call


def managed_count(fn):
    protected = managed(fn)
    @wraps(fn)
    def call(self, *args, **kwargs):
        try:
            return protected(self, *args, **kwargs)
        except StoppingError:
            return 503, STOP_BODY
    return call


def worker_tick(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        if self.stop_ev.is_set():
            return None
        try:
            with self.proxy.lifecycle.operation():
                return fn(self, *args, **kwargs)
        except StoppingError:
            return None
    return call
