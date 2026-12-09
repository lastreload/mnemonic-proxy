# Author: Maurizio Verde — LastReload
"""Fifth-review C1: client extension fields retain release semantics with twin off."""
from __future__ import annotations

import copy
import unittest

from tests.test_uncertain_alarm import Run


class TestProtocolOffClientExtensions(unittest.TestCase):
    def test_managed_chat_forwards_the_reviewers_message_fields_with_protocol_off(self):
        """The exact C1 message must reach the engine in sync and streaming requests."""
        message = {"role": "user", "content": "x", "_twin_synth": "client-extension",
                   "_twin_carried": {"client": True}}
        for stream in (False, True):
            for alarm in ("", "observe", "act"):
                with self.subTest(stream=stream, alarm=alarm):
                    run = Run(lambda _: {"role": "assistant", "content": "ok"},
                              {"twin_protocol": "", "twin_uncertain": alarm})
                    try:
                        body = {"model": "m", "messages": [copy.deepcopy(message)], "max_tokens": 128}
                        if stream:
                            body["stream"] = True
                        status, _, _ = run.proxy.chat(body, emit=(lambda *_: None) if stream else None)
                        self.assertEqual(status, 200)
                        self.assertTrue(run.eng.requests)
                        self.assertEqual(run.eng.requests[0]["messages"], [message])
                    finally:
                        run.close()


if __name__ == "__main__":
    unittest.main()
