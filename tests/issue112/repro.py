#!/usr/bin/env python3
"""Issue 112 CPU regressions, adapted from the original investigation harness."""
from __future__ import annotations
import argparse, json, os, signal, socket, subprocess, sys, tempfile, threading, time, unittest, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument('repo', type=Path)
parser.add_argument('out', type=Path)
args = parser.parse_args()
REPO, OUT = args.repo.resolve(), args.out.resolve()
OUT.mkdir(parents=True, exist_ok=True)
os.environ.setdefault('TMPDIR', str(OUT / 'scratch'))
Path(os.environ['TMPDIR']).mkdir(parents=True, exist_ok=True)
tempfile.tempdir = os.environ['TMPDIR']
sys.path.insert(0, str(REPO))
from ctxproxy.core import Config, Journal, Store, TokenCounter, NOTES_MARK_EN, AUTO_SUFFIX, chain, rid_for, raw_fp
from ctxproxy.server import Proxy
from ctxproxy.upstream import Upstream
from ctxproxy.fake_engine import FakeEngine, render
from tests.test_proxy import tool_round, SYSTEM, TOOLS

TIMER = 'TIMER_UNICO_112: run the 15 minute timer once.'
STANDING = 'STANDING_UNICO_112: continue your tasks and check the camera.'
CLAIM = 'The user resent the same message (probably a duplicate delivery).'
FALSE = 'That message was redelivered ~14 times — treat as one ask.'


def save(name, value):
    (OUT / (name + '.json')).write_text(json.dumps(value, ensure_ascii=False, indent=2))


def text_count(body, needle):
    return sum(str(m.get('content') or '').count(needle) for m in body['messages'])


class Notes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.note_mode = 'false'
        self.note_no = 0
        def policy(body):
            if str(body['messages'][-1].get('content', '')).startswith(NOTES_MARK_EN):
                self.note_no += 1
                if self.note_mode == 'attributed':
                    content = 'The assistant believed the message was resent; this is unverified.'
                elif self.note_mode == 'copy-input':
                    # Do not synthesize the fixture: copy only input evidence, including reasoning.
                    source = json.dumps(body['messages'][:-1], ensure_ascii=False)
                    content = CLAIM if CLAIM in source else 'No redelivery claim in the source.'
                    if STANDING in source:
                        content += '\n' + STANDING
                else:
                    content = FALSE + '\nStanding ask (verbatim): ' + STANDING
                return {'role': 'assistant', 'content': content}
            return {'role': 'assistant', 'content': 'ok'}
        self.eng = FakeEngine(policy)
        self.url = self.eng.start()
        cfg = Config.from_dict({'window':18000, 'reserve':4000, 'default_response':2000,
            'response_floor':2000, 'notes_max_tokens':1000, 'tail_max':6000,
            'mask_enabled':False, 'slot_save':False, 'auto_recall':False,
            'keep_first_user':False, 'prompt_language':'en'})
        self.jpath = Path(self.tmp.name) / 'journal.jsonl'
        self.proxy = Proxy(cfg, Upstream(self.url), Store(str(Path(self.tmp.name)/'archive.sqlite')),
            Journal(str(self.jpath)), TokenCounter(3.5))
        # Align fake usage with the real guard: no calibration artifact.
        self.eng.counter = lambda b: self.proxy.wguard.count(b['messages'], b.get('tools'),
            __import__('ctxproxy.render', fromlist=['template_kwargs']).template_kwargs(b))
        self.eng.strict_window = True
        self.eng.n_ctx = cfg.window

    def tearDown(self):
        self.eng.stop()
        self.proxy.store.db.close()
        self.tmp.cleanup()

    def events(self, name=None):
        values = [json.loads(x) for x in self.jpath.read_text().splitlines()] if self.jpath.exists() else []
        return [v for v in values if name is None or v['event'] == name]

    def send(self, h):
        status, body, _ = self.proxy.chat({'model':'m', 'messages':h, 'tools':TOOLS, 'max_tokens':2000}, hint='issue112')
        self.assertEqual(status, 200, body)
        return self.eng.requests[-1]

    def scenario(self, initial_claim=True):
        h = [SYSTEM, {'role':'user','content':TIMER}]
        trigger = self.send(h)
        self.assertEqual(text_count(trigger, TIMER), 1)
        h += [{'role':'assistant','content':'Working.', 'reasoning_content':CLAIM if initial_claim else 'Working normally.'}]
        # Older bulk first; two nearby user messages in the retained tail.
        for k in range(1, 25):
            h += tool_round(k, 10000)
            if k == 3:
                h += [{'role':'user','content':'Checkpoint: continue the existing work.'},
                      {'role':'assistant','content':'Continuing.'},
                      {'role':'user','content':STANDING}]
            self.send(h)
            if self.events('switch'):
                break
        self.assertTrue(self.events('switch'))
        return h, trigger

    def test_01_notes_overlap_and_propagation(self):
        h, trigger = self.scenario()
        notes = [b for b in self.eng.requests if str(b['messages'][-1].get('content','')).startswith(NOTES_MARK_EN)]
        first = notes[0]
        cut = self.events('switch')[0]['cut_index']
        idx = next(i for i,m in enumerate(h) if m.get('content') == STANDING)
        self.assertGreater(idx, cut)
        self.assertEqual(text_count(first, STANDING), 1)
        self.assertEqual(first['messages'][:-1], h)
        first_source_len = len(h)
        self.assertTrue(any(CLAIM in m.get('reasoning_content','') for m in first['messages']))
        physical = self.eng.requests[-1]
        self.assertEqual(physical['messages'][1]['role'], 'user')
        self.assertIn(FALSE, physical['messages'][1]['content'])
        self.assertEqual(text_count(physical, STANDING), 2)
        self.assertEqual(render(physical).count(STANDING), 2)
        rows = self.proxy.store.db.execute('SELECT rid,idx,role,content FROM archive WHERE content=?',(STANDING,)).fetchall()
        self.assertEqual(len(rows),1)
        self.assertEqual(sum(m.get('role') == 'user' and m.get('content') == STANDING for m in physical['messages']), 1)
        self.assertEqual(self.proxy.store.db.execute('SELECT COUNT(*) FROM archive WHERE content=?',(TIMER,)).fetchone()[0],1)
        self.assertEqual(self.proxy.store.db.execute('SELECT COUNT(*) FROM inserts').fetchone()[0],0)
        before = len(self.events('switch'))
        # Replay same segment twice: note remains, no new user row or insert.
        self.send(h); repeat = self.send(h)
        self.assertIn(FALSE, repeat['messages'][1]['content'])
        for k in range(25, 50):
            h += tool_round(k, 10000)
            self.send(h)
            if len(self.events('switch')) > before:
                break
        self.assertGreater(len(self.events('switch')), before)
        notes = [b for b in self.eng.requests if str(b['messages'][-1].get('content','')).startswith(NOTES_MARK_EN)]
        self.assertIn(FALSE, notes[1]['messages'][1]['content'])
        self.assertIn(FALSE, self.eng.requests[-1]['messages'][1]['content'])
        self.assertEqual(self.eng.violations, [])
        self.assertEqual(self.proxy.tc.scale, 1.0)
        save('notes-input-1',first)
        save('notes-input-2',notes[1])
        save('physical-trigger',trigger)
        save('physical-after-switch',physical)
        save('notes-observations',{'cut_index':cut,'standing_idx_zero_based':idx,
            'standing_archive_rows':rows, 'trigger_timer_occurrences':text_count(trigger,TIMER),
            'standing_occurrences_after_switch':text_count(physical,STANDING),
            'standing_original_user_messages':sum(m.get('role') == 'user' and m.get('content') == STANDING for m in physical['messages']),
            'timer_archive_rows':1,
            'notes_source_messages':len(first['messages'])-1,
            'source_contains_all_pre_switch_messages':len(first['messages'])-1 == first_source_len,
            'render_occurrences':render(physical).count(STANDING), 'inserts':0,
            'notes_output':FALSE+'\nStanding ask (verbatim): '+STANDING,
            'journal':self.events(), 'counter_scale':self.proxy.tc.scale,
            'checked':self.eng.checked, 'violations':self.eng.violations})

    def copy_through_two_switches(self, initial_claim):
        self.note_mode = 'copy-input'
        h, _ = self.scenario(initial_claim)
        first_note = self.eng.requests[-1]['messages'][1]['content']
        self.assertEqual(CLAIM in first_note, initial_claim)
        cut = self.events('switch')[0]['cut_index']
        self.assertGreater(cut, 2, 'initial assistant claim must leave the retained tail')
        self.assertFalse(any(CLAIM in str(m) for m in self.eng.requests[-1]['messages'][2:]))
        for k in range(25, 50):
            h += tool_round(k, 10000)
            self.send(h)
            if len(self.events('switch')) >= 2:
                break
        self.assertGreaterEqual(len(self.events('switch')), 2)
        notes = [b for b in self.eng.requests if str(b['messages'][-1].get('content','')).startswith(NOTES_MARK_EN)]
        self.assertEqual(CLAIM in json.dumps(notes[1]['messages'][:-1]), initial_claim)
        self.assertEqual(CLAIM in self.eng.requests[-1]['messages'][1]['content'], initial_claim)
        save('copy-input-' + ('claim' if initial_claim else 'control'), {
            'notes_input_2': notes[1], 'physical_after_second_switch': self.eng.requests[-1],
            'initial_claim': initial_claim})

    def test_02a_copy_input_propagates_only_present_claim(self):
        self.copy_through_two_switches(True)

    def test_02b_copy_input_without_claim_control(self):
        self.copy_through_two_switches(False)

    def test_02_attribution_not_forced(self):
        self.note_mode = 'attributed'
        h, _ = self.scenario()
        physical = self.eng.requests[-1]
        self.assertNotIn(FALSE, physical['messages'][1]['content'])
        self.assertIn('unverified',physical['messages'][1]['content'])
        self.assertEqual(text_count(physical, STANDING),1)
        save('attributed-control',physical)

    def test_03_auto_insert_replay_positive_control(self):
        h = [SYSTEM, {'role':'user','content':TIMER}, {'role':'assistant','content':'ok'},
             {'role':'user','content':'continue'}]
        body = self.send(h)
        self.assertEqual(text_count(body,TIMER),1)
        hs = chain(h,TOOLS)
        # 0.3.39: gli inserti sono per conversazione (chiave (conv, h)): l'inserto di prova va registrato
        # sulla conversazione di QUESTA richiesta, non su un nome inventato, altrimenti non viene reinserito
        # (ed è proprio il comportamento voluto: un'altra conversazione non si riprende i nostri inserti).
        conv, _ = self.proxy.store.find_conv(hs)
        self.assertTrue(conv)
        self.proxy.store.add_insert(hs[-1]+AUTO_SUFFIX,conv,
            [{'role':'user','content':'[context manager: automatic recall] '+TIMER}],
            rh=raw_fp(h))
        with_insert = self.send(h)
        self.assertEqual(text_count(with_insert,TIMER),2)
        # un inserto di un'ALTRA conversazione con lo stesso hash non viene reinserito
        self.proxy.store.add_insert(hs[-1]+AUTO_SUFFIX,'synthetic',
            [{'role':'user','content':'[context manager: automatic recall] ALIENO-91f0'}])
        other = self.send(h)
        self.assertEqual(text_count(other,'ALIENO-91f0'),0)
        self.assertEqual(self.proxy.store.db.execute('SELECT COUNT(*) FROM archive WHERE content=?',(TIMER,)).fetchone()[0],1)
        # build replays persisted inserts even if auto_recall is currently disabled.
        self.assertFalse(self.proxy.cfg.auto_recall)
        save('auto-insert-positive-control',with_insert)


class TrackerTests(unittest.TestCase):
    def test_04_foreign_vs_same_tracker(self):
        from ctxproxy.autosave import Tracker
        from tests.test_autosave import AutoBase
        base = AutoBase()
        base.setUp()
        try:
            a = base.conv(first='synthetic A')
            def send(messages, hint):
                tracker = base.proxy.up
                status, response, _ = base.proxy.chat({'model':'m', 'messages':messages,
                    'tools':TOOLS, 'max_tokens':2000}, hint=hint)
                self.assertEqual(status, 200, response)
                self.assertIs(base.proxy.up, tracker)
                return response['strata_context']['conversation_id']
            conv_a = send(a, 'A')
            ev = base.tick()
            self.assertIsNotNone(ev)
            conv_b = send(base.conv(first='synthetic B'), 'B')
            self.assertNotEqual(conv_a, conv_b)
            self.assertEqual(send(a+[{'role':'assistant','content':'ok'}, {'role':'user','content':'return A'}], 'A'), conv_a)
            self.assertFalse(base.events('strata_state_lost'))
            self.assertEqual(base.events('autorestore')[-1]['reason'],'other_state')
            # A second upstream bypasses this Tracker; status counter advances.
            Upstream(base.url).chat({'messages':[{'role':'user','content':'external client'}]})
            expected = base.proxy.up.state['requests']
            observed = base.proxy.up.status()['activity']['requests']
            send(a+[{'role':'assistant','content':'ok'}, {'role':'user','content':'return again'}], 'A')
            losses = base.events('strata_state_lost')
            self.assertEqual(len(losses),1)
            self.assertEqual(losses[0]['reason'],'foreign_request')
            self.assertEqual(losses[0]['expected_requests'], expected)
            self.assertEqual(losses[0]['observed_requests'], observed)
            self.assertEqual(losses[0]['model'], 'm')
            self.assertEqual(losses[0]['tracker_id'], base.proxy.up.tracker_id)
            self.assertTrue(base.events('autorestore'))
            save('tracker-observations',{'journal':base.events(), 'slots':base.eng.slots,
                'same_tracker_A_B_A_losses':0, 'after_bypass_losses':len(losses), 'convs':[conv_a,conv_b]})
        finally:
            base.tearDown()


if __name__ == '__main__':
    suite = unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in (Notes,TrackerTests)])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    save('test-summary',{'tests':result.testsRun,'failures':len(result.failures),'errors':len(result.errors)})
    sys.exit(not result.wasSuccessful())
