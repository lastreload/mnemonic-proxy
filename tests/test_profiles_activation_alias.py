"""CPU/loopback regressions for declared engine identities (issue #112)."""
import unittest

import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ctxproxy.core import Config
from ctxproxy.fake_engine import FakeEngine
from ctxproxy.profiles import ProfileProxy, load_profiles
from tests.test_model_profiles import ProfileBase, managed_requests


MODEL = 'Qwen-3.8-Flash-Next'
ALIAS = 'qwen3.8-flash-next-gsq-rco-iq3_s'


class TestAliasConfiguration(unittest.TestCase):
    def test_aliases_are_profile_metadata_not_engine_config(self):
        raw = {'profiles': {MODEL: {'engine_aliases': [ALIAS]}}}
        specs, _ = load_profiles(raw, Config.from_dict(raw))
        self.assertEqual(specs[0].values['engine_aliases'], [ALIAS])
        config, explicit = specs[0].raw_config()
        self.assertNotIn('engine_aliases', config)
        self.assertNotIn('engine_aliases', explicit)

    def test_empty_and_redundant_same_profile_aliases_are_valid(self):
        raw = {'profiles': {MODEL: {'engine_aliases': [ALIAS, ALIAS, MODEL]},
                            'other-*': {'engine_aliases': []}}}
        specs, _ = load_profiles(raw, Config.from_dict(raw))
        self.assertEqual(len(specs), 2)

    def test_invalid_or_ambiguous_alias_declarations_fail_startup(self):
        cases = [
            {MODEL: {'engine_aliases': value}}
            for value in (None, '', ALIAS, {}, [1], [True], [''], ['  '],
                          [' alias'], ['alias '], ['alias*'], ['alias?'], ['alias[ab]'])
        ] + [
            {'qwen-*': {'engine_aliases': [ALIAS]}},
            {'alpha': {'engine_aliases': ['shared']}, 'beta': {'engine_aliases': ['shared']}},
            {'alpha': {'engine_aliases': ['beta']}, 'beta': {}},
            {'beta': {}, 'alpha': {'engine_aliases': ['beta']}},
            {'alpha': {'engine_aliases': ['beta.gguf']}, 'beta*': {}},
        ]
        for profiles in cases:
            with self.subTest(profiles=profiles), self.assertRaisesRegex(ValueError, 'engine_aliases'):
                raw = {'profiles': profiles}
                load_profiles(raw, Config.from_dict(raw))


class TestActivationEvidence(unittest.TestCase):
    def proxy(self):
        raw = {'profiles': {MODEL: {'engine_aliases': [ALIAS]}}}
        proxy = ProfileProxy.__new__(ProfileProxy)
        proxy.specs, proxy.default_profile = load_profiles(raw, Config.from_dict(raw))
        proxy.active_model = MODEL
        proxy.up = SimpleNamespace(raw=Mock(return_value=(200, {}, b'{}')))
        return proxy

    def test_only_boolean_loaded_true_allows_alias_reuse(self):
        # Declared alias: only a boolean `loaded: true` allows reuse.
        for loaded in ('missing', False, None, 0, 1, 'true', [], {}):
            with self.subTest(loaded=loaded):
                proxy = self.proxy()
                status = {'model': ALIAS}
                if loaded != 'missing':
                    status['loaded'] = loaded
                with patch('ctxproxy.engines._get_json', return_value=status):
                    proxy._activate_strata(MODEL)
                self.assertEqual(proxy.up.raw.call_count, 1)

    def test_legacy_same_or_absent_name_keeps_original_loaded_tolerance(self):
        # older Strata releases omit `loaded` from /v1/status: a missing field must not force a probe per request.
        expected = [('missing', 0), (False, 1), (None, 1), (0, 1), (1, 0), ('true', 0)]
        for name in (MODEL, None):
            for loaded, calls in expected:
                with self.subTest(name=name, loaded=loaded):
                    proxy = self.proxy()
                    status = {} if name is None else {'model': name}
                    if loaded != 'missing':
                        status['loaded'] = loaded
                    with patch('ctxproxy.engines._get_json', return_value=status):
                        proxy._activate_strata(MODEL)
                    self.assertEqual(proxy.up.raw.call_count, calls)

    def test_post_then_external_switch_never_learns_an_alias(self):
        # Original review counterexample: POST(B) succeeds, then external A wins
        # before any following status read. Repeat B: it MUST activate again.
        proxy = self.proxy()
        proxy.active_model = None
        backend = {'model': 'A.gguf', 'started': 2, 'loaded': True,
                   'context': {'max_positions': 32768}, 'activity': {'requests': 0}}
        posts = []

        def raw(method, path, payload):
            import json
            posts.append(json.loads(payload)['model'])
            backend.update(model='A.gguf', started=2)
            return 200, {}, b'{}'

        proxy.up.raw = raw
        with patch('ctxproxy.engines._get_json', side_effect=lambda *args: dict(backend)):
            proxy._activate_strata(MODEL)
            proxy._activate_strata(MODEL)
        self.assertEqual(posts, [MODEL, MODEL])
        self.assertEqual(proxy.specs[0].values['engine_aliases'], [ALIAS])
        self.assertFalse(hasattr(proxy, '_strata_activation'))

    def test_activation_failure_cannot_enable_alias_reuse(self):
        from ctxproxy.profiles import ProfileError
        proxy = self.proxy()
        proxy.active_model = None
        proxy.up.raw.return_value = (500, {}, b'failed')
        with self.assertRaises(ProfileError):
            proxy._activate_strata(MODEL)
        self.assertIsNone(proxy.active_model)
        proxy.up.raw.return_value = (200, {}, b'{}')
        with patch('ctxproxy.engines._get_json', return_value={'model': ALIAS, 'loaded': True}):
            proxy._activate_strata(MODEL)
        self.assertEqual(proxy.up.raw.call_count, 2)

    def test_status_name_is_literal_and_primary_model_wins(self):
        for status in ({'model': ALIAS.upper(), 'loaded': True},
                       {'model': 'other', 'active_model': ALIAS, 'loaded': True}):
            with self.subTest(status=status):
                proxy = self.proxy()
                with patch('ctxproxy.engines._get_json', return_value=status):
                    proxy._activate_strata(MODEL)
                self.assertEqual(proxy.up.raw.call_count, 1)


class ReportedAliasEngine(FakeEngine):
    """Keep routing IDs separate from the metadata name, like PolyStrata."""
    def __init__(self):
        super().__init__(models={MODEL: 131072, 'beta': 65536})
        self.gpu = False
        self.report_name = 'alias'
        self.report_loaded = True
        self.report_started = True

    def status(self):
        status = super().status()
        if self.report_name == 'alias':
            status['model'] = ALIAS if self.active_model == MODEL else 'beta.gguf'
        elif self.report_name == 'active_model':
            status.pop('model', None)
            status['active_model'] = ALIAS if self.active_model == MODEL else 'beta.gguf'
        elif self.report_name == 'absent':
            status.pop('model', None)
        status['loaded'] = self.loaded
        if not self.report_loaded:
            status.pop('loaded', None)
        if not self.report_started:
            status.pop('started', None)
        return status

    def handle_chat(self, body):
        self.loaded = True
        return super().handle_chat(body)


class TestActivationAlias(ProfileBase):
    def setUp(self):
        super().setUp()
        self.engine.stop()
        self.engine = ReportedAliasEngine()
        self.url = self.engine.start()
        self.addCleanup(self.engine.stop)
        self.messages = [{'role': 'system', 'content': 'Be precise.'},
                         {'role': 'user', 'content': 'Persistent prefix ' + 'abcde ' * 2000}]
        self.build({'auto_config': False, 'engine': 'strata', 'autosave': True, 'slot_save': True,
                    'slot_dir': self.tmp.name + '/slots', 'autosave_poll_s': 1000000000,
                    'autosave_min_tokens': 100, 'autosave_min_free_gb': 0,
                    'autorestore_min_gain': 100, 'mask_enabled': False,
                    'mask_anchor': False, 'segments_enabled': False,
                    'profiles': {MODEL: {'engine_aliases': [ALIAS]},
                                 'beta': {'engine_aliases': ['beta.gguf']}}})

    def probes(self):
        return len(self.engine.requests) - len(managed_requests(self.engine))

    def turn(self, save=True):
        response = self.send(MODEL, self.messages)
        child = self.proxy.contexts[MODEL]
        if save:
            with self.proxy.lock:
                self.assertIsNotNone(child.autosaver.tick(now=time.time() + 200))
        self.messages += [response['choices'][0]['message'],
                          {'role': 'user', 'content': 'Continue.'}]
        return response['strata_context']['conversation_id']

    def count(self, model=MODEL):
        status, response = self.proxy.count_tokens({'model': model, 'messages': self.messages})
        self.assertEqual(status, 200, response)

    def test_metadata_alias_is_not_a_client_routing_id(self):
        response = self.send(ALIAS, expect=400)
        self.assertEqual(response['error']['code'], 'unknown_model')
        self.assertEqual(self.probes(), 0)
        status, _ = self.proxy.count_tokens({'model': ALIAS, 'messages': self.messages})
        self.assertEqual(status, 400)
        self.assertEqual(self.probes(), 0)

    def test_declared_alias_preserves_saved_conversation_without_repeated_probes(self):
        convs = [self.turn() for _ in range(5)]
        self.assertEqual(len(set(convs)), 1)
        self.assertEqual(self.probes(), 1)
        self.assertEqual(self.events('strata_state_lost'), [])
        self.assertEqual(self.events('autorestore'), [])
        self.assertEqual(sum(slot[0] == 'restore' for slot in self.engine.slots), 0)
        self.assertEqual(sum(slot[0] == 'save' for slot in self.engine.slots), 5)

    def test_count_tokens_same_alias_does_not_mutate_live_session(self):
        self.turn()
        for _ in range(3):
            before = self.engine.n_requests, self.engine.live
            self.count()
            self.assertEqual((self.engine.n_requests, self.engine.live), before)
        self.turn()
        self.assertEqual(self.probes(), 1)
        self.assertEqual(self.events('strata_state_lost'), [])
        self.assertEqual(self.events('autorestore'), [])

    def test_first_count_tokens_activates_once_and_chat_does_not_reprobe(self):
        self.count()
        self.assertEqual(self.probes(), 1)
        self.count()
        self.turn()
        self.assertEqual(self.probes(), 1)

    def test_undeclared_alias_does_not_lose_or_restore_state(self):
        """Issue #112: with no declared alias the activation probe is a real engine request the
        Tracker never saw, so it must not read as a foreign_request and force a restore."""
        self.proxy.specs[0].values.pop('engine_aliases')
        for _ in range(5):
            self.turn()
        self.assertEqual(self.probes(), 6)
        self.assertEqual(self.events('strata_state_lost'), [])
        self.assertEqual(sum(slot[0] == 'restore' for slot in self.engine.slots), 0)

    def test_undeclared_alias_count_tokens_does_not_lose_state(self):
        """#112: count_tokens probes as well; the counter adoption covers both entry points."""
        self.proxy.specs[0].values.pop('engine_aliases')
        for _ in range(5):
            self.count()
            self.turn()
        self.assertEqual(self.events('strata_state_lost'), [])
        self.assertEqual(sum(slot[0] == 'restore' for slot in self.engine.slots), 0)

    def test_real_foreign_request_still_invalidates_and_restores(self):
        from ctxproxy.upstream import Upstream
        self.turn()
        child = self.proxy.contexts[MODEL]
        expected = child.up.state['requests']
        Upstream(self.url).chat({'model': MODEL, 'messages': [{'role': 'user', 'content': 'Other client'}]})
        self.turn()
        lost = self.events('strata_state_lost')
        self.assertEqual(len(lost), 1)
        self.assertEqual(lost[0]['reason'], 'foreign_request')
        self.assertEqual((lost[0]['expected_requests'], lost[0]['observed_requests']), (expected, expected + 1))
        self.assertEqual(len(self.events('autorestore')), 1)
        self.assertEqual(self.probes(), 1)

    def test_restart_same_identity_is_still_seen_by_tracker(self):
        self.turn()
        self.engine.restart()
        self.turn()
        self.assertEqual(self.probes(), 1, 'declared identity survives a restart; Tracker checks generation')
        self.assertEqual(self.events('strata_state_lost')[-1]['reason'], 'strata_restart')

    def test_unloaded_same_alias_requires_activation(self):
        self.turn()
        before = self.probes()
        self.engine.loaded = False
        self.turn()
        self.assertEqual(self.probes(), before + 1)
        self.assertTrue(self.engine.loaded)

    def test_external_model_change_requires_activation_for_chat_and_count(self):
        self.turn()
        for count in (True, False):
            with self.subTest(count=count):
                before = self.probes()
                self.engine.active_model = 'beta'
                self.engine.n_ctx = self.engine.models['beta']
                if count:
                    self.count()
                else:
                    self.turn()
                self.assertEqual(self.probes(), before + 1)
                self.assertEqual(self.engine.active_model, MODEL)
                self.assertEqual(self.proxy.contexts[MODEL].cfg.window, 131072)

    def test_profile_switch_and_count_switch_back_each_activate_once(self):
        self.turn()
        self.send('beta', self.messages)
        self.count()
        self.turn()
        self.assertEqual(self.probes(), 3)
        self.assertEqual(self.engine.active_model, MODEL)

    def test_matching_name_and_missing_name_keep_legacy_behavior(self):
        for mode in ('match', 'absent'):
            with self.subTest(mode=mode):
                self.engine.report_name = mode
                self.turn()
                before = self.probes()
                self.count()
                self.turn()
                self.assertEqual(self.probes(), before)
                self.assertEqual(self.events('strata_state_lost'), [])

    def test_active_model_status_field_accepts_declared_alias(self):
        self.engine.report_name = 'active_model'
        self.turn()
        self.count()
        self.turn()
        self.assertEqual(self.probes(), 1)
        self.assertEqual(self.events('strata_state_lost'), [])

    def test_declared_alias_does_not_require_a_learned_generation(self):
        self.engine.report_started = False
        self.turn(save=False)
        before = self.engine.n_requests, self.engine.live
        self.count()
        self.assertEqual((self.engine.n_requests, self.engine.live), before)
        self.assertEqual(self.probes(), 1)

    def test_tracker_lag_tolerance_is_unchanged(self):
        self.turn()
        tracker = self.proxy.contexts[MODEL].up
        status = tracker.status()
        expected = tracker.state['requests']
        status['activity']['requests'] = expected - 1
        self.assertIsNotNone(tracker.check(status, 'lag_witness'))
        status['activity']['requests'] = expected + 1
        self.assertIsNone(tracker.check(status, 'foreign_witness'))
        self.assertEqual(self.events('strata_state_lost')[-1]['reason'], 'foreign_request')

    def test_adding_alias_preserves_existing_archive_directory_and_conversation(self):
        import hashlib
        from pathlib import Path
        self.proxy.specs[0].values.pop('engine_aliases')
        conv = self.turn(save=False)
        digest = hashlib.sha256(MODEL.encode('utf-8', 'surrogatepass')).hexdigest()[:20]
        self.assertEqual(digest, 'a957348fcc6dfef47ca7')
        directory = Path(self.tmp.name) / 'models' / digest
        archive = directory / 'archive.sqlite'
        self.assertTrue(archive.is_file())
        raw = self.proxy.raw_cfg
        raw['profiles'][MODEL]['engine_aliases'] = [ALIAS]
        self.assertTrue(self.proxy.close())
        self.build(raw)
        self.assertEqual(self.turn(save=False), conv)
        self.assertTrue(self.proxy.contexts[MODEL].store.has_conv(conv))
        self.assertEqual(list((Path(self.tmp.name) / 'models').iterdir()), [directory])
