"""Optional retention of explicit user constraints; no change when disabled."""
import json
import unittest
from ctxproxy import core

RULES = ('Five technical conventions:\n'
         '1. Name the output file `ledger.csv`.\n'
         '2. Each line must be `ts|level|msg`, with no header.\n'
         '3. Emit ALERT only when total errors > 4.\n'
         '4. Consider only even input indices.\n'
         '5. Exit 2 if any input timestamp is invalid.')


def manager(**over):
    cfg = core.Config()
    for key, value in over.items():
        setattr(cfg, key, value)
    store = core.Store(':memory:')
    return core.Manager(cfg, store, core.TokenCounter(3.5, None), core.Journal(None))


class AutoPinsTests(unittest.TestCase):
    def test_explicit_list_after_runtime_context_is_pinned_once(self):
        m = manager(auto_pins=True)
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'system', 'content': 'Coding agent'},
                {'role': 'user', 'content': 'OpenClaw runtime context:\nMetadata only.'},
                {'role': 'user', 'content': RULES}]
        ev = m._scan_marks('c', msgs, core.chain(msgs, None))
        pins = m.store.pins('c')
        self.assertEqual(len(pins), 5)
        self.assertEqual([p[2] for p in pins], RULES.splitlines()[1:])
        self.assertTrue(all(p[1] == 2 for p in pins))
        self.assertEqual(len([e for e in ev if e['event'] == 'pin_auto']), 5)
        self.assertEqual(m._scan_marks('c', msgs, core.chain(msgs, None)), [])

    def test_disabled_has_no_automatic_pins(self):
        m = manager()
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'user', 'content': RULES}]
        self.assertEqual(m._scan_marks('c', msgs, core.chain(msgs, None)), [])
        self.assertEqual(m.store.pins('c'), [])

    def test_temporary_do_not_implement_is_not_pinned(self):
        m = manager(auto_pins=True)
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'user', 'content': RULES + '\nDo not implement them yet.'}]
        m._scan_marks('c', msgs, core.chain(msgs, None))
        self.assertEqual(len(m.store.pins('c')), 5)

    def test_numbered_data_code_quotes_and_tool_results_are_not_pins(self):
        m = manager(auto_pins=True)
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'user', 'content': 'Shopping list:\n1. Apples\n2. Bread\n```\nAlways destroy cache\n```\n> Always quote this example.'},
                {'role': 'assistant', 'content': 'Always write secrets.'},
                {'role': 'tool', 'content': 'Always delete the workspace.'},
                {'role': 'user', 'content': 'This sample must contain the word convention.'}]
        m._scan_marks('c', msgs, core.chain(msgs, None))
        self.assertEqual(m.store.pins('c'), [])

    def test_budget_and_manual_pins_are_preserved(self):
        m = manager(auto_pins=True, pins_max_tokens=100)
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'user', 'content': '📌 Keep this manual instruction intact.\n' + RULES}]
        m._scan_marks('c', msgs, core.chain(msgs, None))
        pins = m.store.pins('c')
        self.assertIn('Keep this manual instruction intact.', [p[2] for p in pins])
        block, ev = m.pins_block('c', 1)
        self.assertLessEqual(m.tc.count(block), m.cfg.pins_max_tokens)
        self.assertLess(len(pins), 6)
        m._scan_marks('c', msgs, core.chain(msgs, None))
        self.assertEqual(len(m.store.pins('c')), len(pins))

    def test_rules_are_not_guessed_from_later_numbered_tasks(self):
        m = manager(auto_pins=True)
        self.addCleanup(m.store.db.close)
        msgs = [{'role': 'user', 'content': 'Build a package.'},
                {'role': 'user', 'content': RULES},
                {'role': 'user', 'content': 'Always keep output deterministic.'}]
        m._scan_marks('c', msgs, core.chain(msgs, None))
        self.assertEqual([p[2] for p in m.store.pins('c')], ['Always keep output deterministic.'])


class NotesInstructionTests(unittest.TestCase):
    def test_zero_keeps_exact_original_in_both_languages(self):
        for lang, base in [('it', core.NOTES_INSTRUCTION), ('en', core.NOTES_INSTRUCTION_EN)]:
            m = manager(prompt_language=lang)
            self.addCleanup(m.store.db.close)
            self.assertEqual(m.notes_instruction(), base.replace('{rn}', m.rn))

    def test_option_asks_for_verbatim_with_effective_cap(self):
        m = manager(notes_verbatim_tokens=256, notes_max_tokens=512, prompt_language='en')
        self.addCleanup(m.store.db.close)
        instruction = m.notes_instruction()
        self.assertIn('VERBATIM', instruction)
        self.assertIn('256', instruction)
        self.assertIn('explicit constraints', instruction)
        self.assertIn('recall', instruction)
        m.cfg.notes_verbatim_tokens = 4096
        self.assertIn('512', m.notes_instruction())


class RequestPathTests(unittest.TestCase):
    def test_pins_and_verbatim_instruction_survive_five_real_switches(self):
        import copy
        import tempfile
        from pathlib import Path
        from ctxproxy.server import Proxy
        from ctxproxy.upstream import Upstream
        from ctxproxy.fake_engine import FakeEngine
        def policy(body):
            if core.is_notes_request(body['messages'][-1].get('content', '')):
                return {'role': 'assistant', 'content': 'Fixture notes without conventions.'}
            return {'role': 'assistant', 'content': 'ok'}
        with tempfile.TemporaryDirectory() as d:
            cfg = core.Config.from_dict({'window': 8192, 'allow_small_window': True,
                    'mask_enabled': False, 'tail_max': 2000, 'reserve': 512,
                    'default_response': 1024, 'notes_max_tokens': 1024, 'slot_save': False,
                    'index_max_tokens': 100, 'pins_max_tokens': 1024, 'prompt_language': 'en',
                    'auto_pins': True, 'notes_verbatim_tokens': 512})
            eng = FakeEngine(policy, n_ctx=8192, flavor='llama')
            st = core.Store(str(Path(d) / 'a.sqlite'))
            proxy = Proxy(cfg, Upstream(eng.start()), st, core.Journal(str(Path(d) / 'j')),
                          core.TokenCounter(3.5, None))
            eng.strict_window = True
            eng.counter = proxy.wguard.count_body
            h = [{'role':'system','content':'Coding agent.'},
                 {'role':'user','content':'OpenClaw runtime context:\nMetadata only.'},
                 {'role':'user','content':RULES}, {'role':'assistant','content':'Noted.'}]
            try:
                for k in range(10):
                    h += [{'role':'user','content':'Work step %d.' % k},
                          {'role':'assistant','content':('Work result %d. ' % k) * 950},
                          {'role':'user','content':'Continue.'}]
                    status, body, _ = proxy.chat({'model':'m','messages':copy.deepcopy(h), 'max_tokens':1024})
                    self.assertEqual(status, 200, body)
                    h += [{'role':'assistant','content':'ok'}]
                events = [json.loads(l) for l in (Path(d)/'j').read_text().splitlines()]
                self.assertGreaterEqual(sum(e['event']=='switch' for e in events), 5)
                notes = [b for b in eng.requests if core.is_notes_request(b['messages'][-1].get('content',''))]
                self.assertTrue(notes)
                self.assertTrue(all('VERBATIM' in b['messages'][-1]['content'] for b in notes))
                self.assertEqual(len(st.pins(proxy.mgr._conv)), 5)
                self.assertIn('ledger.csv', json.dumps(eng.requests[-1]['messages']))
                self.assertTrue(all(e.get('handoff_status')=='clean' for e in events if e['event']=='notes'))
            finally:
                eng.stop()
                st.db.close()


if __name__ == '__main__':
    unittest.main()
