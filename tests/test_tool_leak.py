"""The guard against a model that TYPES a tool call instead of making one."""
import unittest

from graph.tool_leak import (
    ToolCallLeakGuard,
    looks_like_leaked_tool_call,
    tool_leak_apology,
)

LEAK = ('<function_calls>\n<invoke name="multi_tool_use.parallel">\n'
        '<parameter name="tool_uses">[{"recipient_name": "functions.find_transit_route"}]</parameter>\n'
        '</invoke>\n</function_calls>\nThe tram is your best bet right now.')
ANSWER = "The tram is your best bet right now. Take Tram 2 from Universitätsbibliothek, seven stops."


def stream(text, size):
    """Feed `text` through a fresh guard in chunks of `size`; return (visible, leaked)."""
    guard = ToolCallLeakGuard()
    out = "".join(guard.feed(text[i:i + size]) for i in range(0, len(text), size))
    out += guard.flush()
    return out, guard.leaked


class LeakDetection(unittest.TestCase):
    def test_openings_that_are_tool_calls(self):
        for text in (LEAK,
                     '<invoke name="get_all_routes">',
                     '<tool_call>{"name": "x"}</tool_call>',
                     '{"recipient_name": "functions.get_building", "parameters": {}}',
                     '[{"tool_uses": []}]',
                     'to=functions.find_transit_route {"origin": "Mensa"}',
                     'functions.get_stop({"query": "Opernhaus"})',
                     '```json\n{"tool_uses": [{"recipient_name": "functions.x"}]}\n```',
                     '   \n<function_calls>'):
            self.assertTrue(looks_like_leaked_tool_call(text), text[:40])

    def test_ordinary_answers_are_not_flagged(self):
        for text in (ANSWER,
                     "Functions of Building 30: library, reading rooms and a cafeteria.",
                     "<b>Tram 2</b> is the quickest.",
                     "{curly} braces can start an answer too.",
                     "To get there, take Tram 2.",
                     ""):
            self.assertFalse(looks_like_leaked_tool_call(text), text[:40])


class StreamingGuard(unittest.TestCase):
    def test_leak_is_never_shown_whatever_the_chunking(self):
        for size in (1, 3, 7, 16, 64, 500):
            visible, leaked = stream(LEAK, size)
            self.assertTrue(leaked, f"chunk size {size}")
            self.assertEqual(visible, "", f"chunk size {size}")

    def test_normal_answer_passes_through_unchanged(self):
        for size in (1, 5, 32, 500):
            visible, leaked = stream(ANSWER, size)
            self.assertFalse(leaked)
            self.assertEqual(visible, ANSWER, f"chunk size {size}")

    def test_short_answer_is_released_at_the_end(self):
        guard = ToolCallLeakGuard()
        self.assertEqual(guard.feed("Hi!"), "")       # still being judged
        self.assertEqual(guard.flush(), "Hi!")
        self.assertFalse(guard.leaked)

    def test_nothing_follows_a_leak(self):
        guard = ToolCallLeakGuard()
        guard.feed(LEAK)
        self.assertTrue(guard.leaked)
        self.assertEqual(guard.feed(" more text"), "")
        self.assertEqual(guard.flush(), "")


class Apology(unittest.TestCase):
    def test_language(self):
        self.assertIn("Sorry", tool_leak_apology("en"))
        self.assertIn("Entschuldigung", tool_leak_apology("de"))
        self.assertIn("Sorry", tool_leak_apology(None))


if __name__ == "__main__":
    unittest.main()
