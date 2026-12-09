"""Pure streaming-filter properties: chunking cannot change semantics or invent marks."""
from __future__ import annotations

import random
import unittest

from ctxproxy import twin


def filtered(chunks):
    scanner = twin.MarkFilter()
    return "".join(scanner.feed(chunk) for chunk in chunks) + scanner.flush()


class TestFilterProperties(unittest.TestCase):
    def test_long_mark_is_removed_for_every_chunk_size(self):
        marker = '<|pin text="' + 'x' * 5000 + '"|>'
        text = "before " + marker + " after"
        for size in (1, 2, 7, 64, 4095, 4096, 4097, len(text)):
            with self.subTest(size=size):
                self.assertEqual(filtered(text[i:i + size] for i in range(0, len(text), size)),
                                 "before  after")
        self.assertEqual(twin.strip_marks(text), "before  after")

    def test_unterminated_mark_under_the_ceiling_is_not_lost(self):
        text = 'before <|pin text="' + 'x' * 1000
        self.assertEqual(filtered(list(text)), text)
        self.assertEqual(filtered([text]), text)

    def test_unterminated_mark_over_the_ceiling_is_released_escaped_and_bounded(self):
        """The ceiling is part of the grammar: a candidate longer than one mark may be is not a mark.

        Retaining it until the end of the stream buffered without bound, blocked every other delta behind
        it and cost quadratic time (third review, security HIGH 10). It is released instead, escaped so no
        live opening ever reaches the client, identically whatever the chunk boundaries are.
        """
        text = 'before <|pin text="' + 'x' * 12000
        expected = 'before ' + twin.neutralize('<|pin text="') + 'x' * 12000
        for chunks in (list(text), [text], [text[:9000], text[9000:]], [text[:20], text[20:]]):
            with self.subTest(n=len(chunks)):
                self.assertEqual(filtered(chunks), expected)
        self.assertEqual(twin.strip_marks(text), expected)
        self.assertNotIn('<|pin', expected)
        held = twin.MarkFilter()
        held.feed(text)
        self.assertLessEqual(held.pending_len, 2 * (twin.MARK_MAX_CHARS + 4))

    def test_invalid_multiline_marker_is_preserved_in_every_partition(self):
        text = '<|pin\ntext="keep"\n|> and <|drop-x id=r1|>'
        for split in range(len(text) + 1):
            with self.subTest(split=split):
                self.assertEqual(filtered([text[:split], text[split:]]), text)
        self.assertEqual(filtered(list(text)), text)

    def test_deletion_at_any_point_cannot_invent_a_mark(self):
        outer = '<|drop id=r123|>'
        inner = '<|pin text="x"|>'
        for point in range(1, len(outer) - 1):
            text = outer[:point] + inner + outer[point:]
            with self.subTest(point=point):
                expected = twin.neutralize(outer)
                self.assertEqual(twin.strip_marks(text), expected)
                self.assertEqual(filtered(list(text)), expected)

    def test_deletion_cannot_invent_a_proxy_marker_opening(self):
        inner = '<|pin text="x"|>'
        for keyword in twin.KEYWORDS + ("/index", "/facts", " /  Index"):
            outer = '<|' + keyword + '|>'
            for point in range(1, len(outer) - 2):
                text = outer[:point] + inner + outer[point:]
                with self.subTest(keyword=keyword, point=point):
                    # No newly assembled live protocol opening, in either direction.
                    result = twin.strip_marks(text)
                    self.assertFalse(twin.has_marker(result), result)
                    self.assertEqual(filtered(list(text)), result)

    def test_seeded_mutations_preserve_nonmarks(self):
        rng = random.Random(1729)
        bases = [twin.marker(kind, [("id", "r1"), ("text", 'a | b "c" \\ d')])
                 for kind in twin.MARK_KINDS]
        alphabet = '<|>\\"= \t\r\nα\u00a0_x7c'
        for case in range(1200):
            base = rng.choice(bases)
            point = rng.randrange(len(base))
            text = base[:point] + rng.choice(alphabet) + base[point + rng.randrange(2):]
            if not twin.parse_marks(text):
                with self.subTest(case=case, text=text):
                    self.assertEqual(twin.strip_marks(text), text)
                    self.assertEqual(filtered(list(text)), text)

    def test_seeded_partitions_have_the_same_result(self):
        rng = random.Random(2718)
        atoms = ['plain α text', '\n', '<', '<|dr', 'op id=r1|>', '<|mem id=r1|>',
                 r'<\|drop id=r2|>', '<|drop-x id=r1|>', '<|pin\ntext="x"|>',
                 '<|pin text="x"|>', '<|failed id=r1|>', '<|fact key=k value=v src=r1|>',
                 twin.marker("pin", [("text", 'a | b "c" \\ d')])]
        for case in range(300):
            text = ''.join(rng.choices(atoms, k=rng.randrange(1, 12)))
            expected = twin.strip_marks(text)
            cuts = sorted({0, len(text), *(rng.randrange(len(text) + 1) for _ in range(12))})
            chunks = [text[a:b] for a, b in zip(cuts, cuts[1:])]
            with self.subTest(case=case):
                self.assertEqual(filtered(chunks), expected)
                self.assertEqual(filtered(list(text)), expected)
                self.assertEqual(twin.parse_marks(expected), [])

    def test_flush_is_repeatable_and_filter_can_be_reused(self):
        scanner = twin.MarkFilter()
        self.assertEqual(scanner.feed("prefix <|dr"), "prefix ")
        self.assertEqual(scanner.flush(), "<|dr")
        self.assertEqual(scanner.flush(), "")
        self.assertEqual(scanner.feed('<|pin text="x"|>tail'), "tail")
        self.assertEqual(scanner.flush(), "")

    def test_nested_deletion_cannot_invent_a_drop(self):
        text = '<|dr<|pin text="x"|>op id=r123|>'
        expected = r'<\|drop id=r123|>'
        self.assertEqual(twin.strip_marks(text), expected)
        for split in range(len(text) + 1):
            with self.subTest(split=split):
                self.assertEqual(filtered([text[:split], text[split:]]), expected)
        self.assertEqual(filtered(list(text)), expected)
        self.assertEqual(twin.parse_marks(expected), [])


if __name__ == "__main__":
    unittest.main()
