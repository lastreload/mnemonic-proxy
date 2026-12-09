"""CPU-only regression probes through the public Proxy.chat entry point."""
import unittest
from tests.test_uncertain_regressions import MemoryRun, text, delta
from tests.test_uncertain_alarm import BAD, GOOD, INVENTED, history, ASK

class BoundaryRegressions(unittest.TestCase):
    def test_empty_private_channel_cannot_drive_public_act_or_abort(self):
        path = 'kestrel07/amber0007.yaml'
        def scenario(n, body):
            if n > 1:
                return [delta('ALT'), delta(end='stop')]
            return [delta(reasoning_content=path),
                    delta(reasoning_content='', prob=(path, .22, .20)),
                    delta(path), delta(end='stop')]
        for abort in (False, True):
            with self.subTest(abort=abort):
                run = MemoryRun(scenario, twin_uncertain_abort=abort)
                try:
                    status, _, sent, _ = run.ask(tools=[])
                    self.assertEqual(status, 200)
                    self.assertEqual(sent, path)
                    self.assertEqual(len(run.bodies), 1)
                    self.assertEqual(run.events('twin_uncertain_recall'), [])
                finally:
                    run.close()

    def test_client_owned_accepted_probabilities_never_drive_the_alarm(self):
        for mode in ('observe', 'act'):
            with self.subTest(mode=mode):
                run = MemoryRun(lambda n, b: text(BAD, (INVENTED,)) + [delta(end='stop')]
                                if n == 1 else text(GOOD) + [delta(end='stop')],
                                twin_uncertain=mode, twin_uncertain_abort=True)
                try:
                    status, _, sent, _ = run.ask(tools=[], top_logprobs=3)
                    self.assertEqual(status, 200)
                    self.assertEqual(sent, BAD)
                    self.assertEqual(len(run.bodies), 1)
                    self.assertEqual(run.events('twin_uncertain_spans'), [])
                    self.assertEqual(run.events('twin_uncertain_recall'), [])
                finally:
                    run.close()

    def test_a_published_incomplete_round_is_not_replayed_as_success(self):
        run = MemoryRun(lambda n, b: [delta('DRAFT. ')] if n == 1 else
                        [delta('FINAL.'), delta(end='stop')], max_recall_rounds=0)
        try:
            status, _, sent, _ = run.ask()
            self.assertEqual(status, 502)
            self.assertEqual(len(run.bodies), 1)
            self.assertNotIn('FINAL.', sent)
        finally:
            run.close()

    def test_optional_replay_also_accounts_for_the_effective_guard_margin(self):
        run = MemoryRun(lambda n, b: text(BAD, (INVENTED,)) + [delta(end='stop')]
                        if n == 1 else text(GOOD) + [delta(end='stop')],
                        window=32768, reserve=64, window_margin=700)
        original = run.proxy.up.chat_stream
        def guarded(body):
            yield from original(run.proxy.wguard.enforce(body))
        run.proxy.up.chat_stream = guarded
        try:
            status, response, _, _ = run.ask()
            self.assertEqual(status, 200)
            messages = history() + [{'role': 'user', 'content': ASK},
                response['choices'][0]['message'], {'role': 'user', 'content': 'x'*106300}]
            status, response, _, _ = run.ask(messages)
            self.assertEqual(status, 200)
        finally:
            run.close()

    def test_ambiguous_probability_channels_do_not_disable_the_engine(self):
        def scenario(n, body):
            return [delta('OK', prob=('OK', .99, .005), reasoning_content='OK'), delta(end='stop')]
        run = MemoryRun(scenario)
        try:
            self.assertEqual(run.ask()[0], 200)
            self.assertEqual(run.events('twin_uncertain_recall'), [])
            self.assertEqual(run.events('twin_uncertain_off'), [])
        finally:
            run.close()

if __name__ == '__main__':
    unittest.main()
