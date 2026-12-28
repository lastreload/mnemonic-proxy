"""Mistral pictures: the template writes [IMG], and the guard prices it like any other picture marker."""
import tempfile
import unittest
from pathlib import Path

from ctxproxy.render import VISION
from ctxproxy.window import PromptCountError
from tests.test_vision_passthrough import EXACT, PNG, PNG2, exact_fixture, img, parts, text

MISTRAL = ("{%- macro rc(c) %}{% if c is string %}{{ c }}{% else %}{% for p in c %}"
           "{%- if p.type == 'text' %}{{ p.text }}{% elif p.type == 'image' %}{{ '[IMG]' }}{% endif %}"
           "{%- endfor %}{% endif %}{% endmacro -%}"
           "{% if tools %}{{ tools | tojson }} {% endif %}"
           "{% for m in messages %}{{ m.role }} "
           "{% if m.role == 'assistant' and m.content is not string %}{% else %}{{ rc(m.content) }}{% endif %}"
           "{% for c in m.tool_calls or [] %}{{ c.function.arguments | tojson }}{% endfor %} {% endfor %}")
BOUND = 3080


def user(content):
    return {'role': 'user', 'content': content}


@unittest.skipUnless(EXACT, 'install mnemonic-proxy[exact]')
class MistralVisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fx = exact_fixture(Path(tmp.name), MISTRAL, window=20000, image_tokens=BOUND)
        self.g, self.mgr, self.template = fx['guard'], fx['mgr'], fx['mgr'].tc.prompt_template
        self.addCleanup(fx['store'].db.close)

    def send(self, *messages, tools=None):
        body = {'messages': list(messages), 'max_tokens': 50}
        return self.g.enforce({**body, 'tools': tools} if tools else body)

    def test_pictures_cost_the_bound_in_guard_and_estimate(self):
        plain = [user('hello')]
        two = [user(parts(img(PNG), text('hello'), img(PNG2)))]
        self.g.count(two, None)
        self.assertEqual((self.g.images, self.g.image_allowance), (2, 2 * BOUND))
        self.assertEqual(self.g.count(two, None) - self.g.count(plain, None), 2 * BOUND)
        self.assertEqual(self.mgr.estimate(two, None)[0] - self.mgr.estimate(plain, None)[0], 2 * BOUND)

    def test_the_request_is_forwarded_unchanged(self):
        content = parts(text('hello [IMG]'), img(PNG))
        self.assertEqual(self.send(user(content))['messages'], [user(content)])

    def test_a_tool_result_picture_is_priced(self):
        self.send(user('hello'), {'role': 'tool', 'tool_call_id': 'a', 'content': parts(text('x'), img(PNG))})
        self.assertEqual(self.g.images, 1)

    def test_quoted_marker_is_text_everywhere(self):
        call = {'id': 'a', 'type': 'function',
                'function': {'name': 'f', 'arguments': '{"source": "\\u005bIMG]", "[IMG]": ["[IMG]"]}'}}
        tools = [{'type': 'function', 'function': {'name': 'f', 'description': '[IMG]', 'parameters': {}}}]
        msgs = [user('why [IMG]?'), {'role': 'assistant', 'content': '', 'reasoning_content': '[IMG]',
                                     'tool_calls': [call]},
                {'role': 'tool', 'tool_call_id': 'a', 'content': '[IMG][IMG]'}]
        self.send(*msgs, tools=tools)
        self.assertEqual(self.g.images, 0)
        self.assertLess(self.g.count(msgs, tools), 200)
        self.assertLess(self.mgr.estimate(msgs, tools)[0], 200)
        with_picture = msgs + [user(parts(text('[IMG]'), img(PNG)))]
        rendered, markers = self.template.render(with_picture, tools, {}, with_counts=True)
        self.assertEqual((markers, rendered.count(VISION)), (1, 1))
        self.assertNotIn('base64', rendered)

    def test_a_quote_does_not_stand_in_for_a_dropped_picture(self):
        with self.assertRaises(PromptCountError):
            self.send(user('hello'), {'role': 'assistant', 'content': parts(text('[IMG]'), img(PNG))})

    def test_a_quoted_qwen_marker_is_still_text(self):
        self.send(user(parts(text('what is %s' % VISION), img(PNG))))
        self.assertEqual(self.g.images, 1)

    def test_over_the_window_is_refused(self):
        with self.assertRaises(Exception) as ctx:
            self.send(user(parts(*[img(PNG)] * 7)))
        self.assertEqual(type(ctx.exception).__name__, 'WindowExceeded')
