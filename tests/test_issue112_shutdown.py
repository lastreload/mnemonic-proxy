"""Deterministic stop/lock interleavings; all threads are collected even on RED."""
import threading
import time
import unittest
import http.client
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ctxproxy.profiles import ProfileAutoSaver
from tests.test_model_profiles import ProfileBase
from tests.test_proxy import Base
from ctxproxy.server import make_handler
from http.server import ThreadingHTTPServer


class ObservedLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempted = threading.Event()
        self.after_acquire = None

    def acquire(self, *args, **kwargs):
        self.attempted.set()
        ok = self.lock.acquire(*args, **kwargs)
        if ok and self.after_acquire:
            self.after_acquire()
        return ok

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class TestStopAwareProfileSaver(unittest.TestCase):
    def make_saver(self):
        lock = ObservedLock()
        tick = Mock()
        current = SimpleNamespace(autosaver=SimpleNamespace(tick=tick),
                                  cfg=SimpleNamespace(autosave=True, autosave_poll_s=0),
                                  up=SimpleNamespace(state=None))
        dispatcher = SimpleNamespace(lock=lock, contexts={'m': current}, active_model='m', journal=Mock())
        saver = ProfileAutoSaver(dispatcher)
        return saver, lock, tick

    def test_stop_while_waiting_does_not_need_lock_or_start_tick(self):
        saver, lock, tick = self.make_saver()
        lock.lock.acquire()
        thread = threading.Thread(target=saver._loop, daemon=True)
        thread.start()
        try:
            self.assertTrue(lock.attempted.wait(2))
            saver.stop()
            thread.join(.35)
            self.assertFalse(thread.is_alive(), 'stop must be observable without obtaining dispatcher lock')
        finally:
            saver.stop()
            lock.lock.release()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        tick.assert_not_called()

    def test_stop_racing_successful_acquisition_does_not_start_tick(self):
        saver, lock, tick = self.make_saver()
        lock.after_acquire = saver.stop
        thread = threading.Thread(target=saver._loop, daemon=True)
        thread.start()
        thread.join(2)
        try:
            self.assertFalse(thread.is_alive())
            tick.assert_not_called()
            self.assertTrue(lock.lock.acquire(blocking=False), 'lock must be released in finally')
            lock.lock.release()
        finally:
            saver.stop()
            thread.join(2)


class TestCoordinatedClose(ProfileBase):
    def test_stop_during_runtime_creation_freezes_worker_registry(self):
        proxy = self.build({'auto_config': False, 'autosave': True, 'kv_archive': False,
                            'profiles': {'alpha': {}}})
        entered, release = threading.Event(), threading.Event()
        from ctxproxy import engines
        original = engines.setup
        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release setup')
            return original(*args, **kwargs)
        results, errors = [], []
        def request():
            try:
                results.append(proxy.chat({'model':'alpha', 'messages':[{'role':'user','content':'hello'}]}))
            except BaseException as exc:
                errors.append(exc)
        with patch.object(engines, 'setup', delayed):
            thread = threading.Thread(target=request, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertIs(proxy.close(), False)
                frozen = proxy.workers()
                self.assertEqual(frozen, [])
            finally:
                release.set()
                thread.join(3)
        self.assertFalse(errors, errors)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0][0], 503)
        self.assertEqual(proxy.workers(), frozen)
        self.assertNotIn('alpha', proxy.contexts, 'interrupted runtime must not be published')
        self.assertEqual(len(proxy._initializing_stores), 1)
        store = proxy._initializing_stores[0]
        self.assertEqual(store.db.execute('SELECT 1').fetchone()[0], 1)
        self.assertIs(proxy.close(), True)
        with self.assertRaises(sqlite3.ProgrammingError):
            store.db.execute('SELECT 1')

    def test_profile_close_does_not_close_store_under_active_request(self):
        proxy = self.build({'auto_config': False, 'autosave': False, 'kv_archive': False,
                            'profiles': {'alpha': {}}})
        self.send('alpha')
        entered, release = threading.Event(), threading.Event()
        def policy(body):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release upstream')
            return {'role': 'assistant', 'content': 'done'}
        self.engine.policy = policy
        results, errors = [], []
        def request():
            try:
                results.append(proxy.chat({'model': 'alpha', 'messages': [{'role':'user','content':'slow'}]}))
                proxy.contexts['alpha'].store.kv_set('after_request', 'readable')
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=request, daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            start = time.monotonic()
            self.assertIs(proxy.close(), False)
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual(proxy.store.db.execute('SELECT 1').fetchone()[0], 1)
            self.assertEqual(proxy.contexts['alpha'].store.db.execute('SELECT 1').fetchone()[0], 1)
            self.assertEqual(proxy.chat({'model':'beta', 'messages':[]})[0], 503)
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(results[0][0], 200)
        self.assertEqual(proxy.contexts['alpha'].store.kv_get('after_request'), 'readable')
        self.assertIs(proxy.close(), True)
        self.assertIs(proxy.close(), True)


class TestProfileInitializationFailure(ProfileBase):
    def missing_zstd(self, api):
        proxy = self.build({'auto_config': False, 'autosave': False, 'kv_archive': True,
                            'profiles': {'alpha': {}}})
        request = {'model': 'alpha', 'messages': [{'role': 'user', 'content': 'hello'}]}
        with patch('ctxproxy.kvarchive.zstd', None):
            responses = [getattr(proxy, api)(request) for _ in range(2)]
        self.assertEqual([r[0] for r in responses], [400, 400])
        self.assertEqual(proxy.contexts, {})
        self.assertEqual(proxy.context_specs, {})
        self.assertIs(proxy.close(), True)

    def test_chat_repeatedly_refuses_missing_zstd(self):
        self.missing_zstd('chat')

    def test_count_repeatedly_refuses_missing_zstd(self):
        self.missing_zstd('count_tokens')

    def test_failed_initializer_is_not_reused_and_store_remains_owned(self):
        from ctxproxy.server import Proxy
        proxy = self.build({'auto_config': False, 'autosave': True, 'kv_archive': False,
                            'profiles': {'alpha': {}}})
        stores = []
        def fail(child, start=True):
            stores.append(child.store)
            raise RuntimeError('synthetic initialization failure')
        request = {'model': 'alpha', 'messages': [{'role': 'user', 'content': 'hello'}]}
        with patch.object(Proxy, 'enable_autosave', autospec=True, side_effect=fail):
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, 'synthetic initialization failure'):
                    proxy.count_tokens(request)
        self.assertEqual(proxy.contexts, {})
        self.assertEqual(proxy.context_specs, {})
        self.assertEqual(len(stores), 2)
        self.assertEqual(len({id(store) for store in stores}), 2, 'retry must not reuse a partial runtime')
        for store in stores:
            self.assertEqual(store.db.execute('SELECT 1').fetchone()[0], 1)
        self.assertIs(proxy.close(), True)
        for store in stores:
            with self.assertRaises(sqlite3.ProgrammingError):
                store.db.execute('SELECT 1')


class TestLegacyAndHTTP(Base):
    def test_queued_chat_is_refused_after_stop_before_prepare(self):
        proxy = self.proxy
        lock = ObservedLock()
        proxy.lock = lock
        lock.lock.acquire()
        results = []
        thread = threading.Thread(target=lambda: results.append(proxy.chat({'messages':[]})), daemon=True)
        thread.start()
        try:
            self.assertTrue(lock.attempted.wait(2))
            self.assertIs(proxy.close(), False)
            self.assertEqual(proxy.store.db.execute('SELECT 1').fetchone()[0], 1)
        finally:
            lock.lock.release()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0][0], 503)
        self.assertEqual(self.eng.requests, [])
        self.assertIs(proxy.close(), True)

    def test_http_reads_and_posts_after_close_are_503_without_store_access(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.proxy))
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertIs(self.proxy.close(), True)
            for method, path in (('GET','/v1/strata/archive/rmissing'),
                                 ('GET','/health'), ('POST','/v1/chat/completions')):
                with self.subTest(method=method, path=path):
                    connection = http.client.HTTPConnection(*server.server_address, timeout=2)
                    try:
                        connection.request(method, path, body=b'{}' if method == 'POST' else None)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 503)
                        self.assertEqual(response.getheader('Connection'), 'close')
                        response.read()
                    finally:
                        connection.close()
            self.assertEqual(self.eng.requests, [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class TestWorkerQuiescence(unittest.TestCase):
    def test_inflight_autosave_io_leaves_store_open_and_late_worker_is_refused(self):
        from tests.test_autosave import AutoBase
        from ctxproxy.autosave import AutoSaver
        base = AutoBase()
        base.setUp()
        entered, release = threading.Event(), threading.Event()
        worker = base.saver
        try:
            base.send(base.conv())
            base.proxy.cfg.autosave_poll_s = .01
            base.proxy.cfg.autosave_idle_s = 0
            status = base.proxy.up.status
            def slow_status():
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test did not release status')
                return status()
            base.proxy.up.status = slow_status
            worker.start()
            self.assertTrue(entered.wait(2))
            self.assertIs(base.proxy.close(), False)
            frozen = base.proxy.lifecycle.workers()
            late = AutoSaver(base.proxy).start()
            self.assertIsNone(late.th)
            self.assertTrue(late.stop_ev.is_set())
            self.assertEqual(base.proxy.lifecycle.workers(), frozen)
            self.assertEqual(base.proxy.store.db.execute('SELECT 1').fetchone()[0], 1)
        finally:
            release.set()
            worker.stop()
            if worker.th:worker.th.join(3)
        try:
            self.assertFalse(worker.th.is_alive())
            self.assertEqual(len(base.proxy.store.autosaves()), 1, 'already-admitted tick may finish safely')
            self.assertIsNone(worker.tick())
            self.assertIs(base.proxy.close(), True)
        finally:
            base.tearDown()
