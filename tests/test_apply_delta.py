import contextlib
import difflib
import io
import json
import random
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from entry_on_kitchen import KitchenClient


apply_delta = KitchenClient.apply_delta
README = Path(__file__).resolve().parent.parent / "README.md"


def make_delta(old, new, rng=None):
    """Operations turning ``old`` into ``new``, with positions in ``old``."""
    rng = rng or random.Random(0)
    delta = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        delete = ["d", i1] if i2 - i1 == 1 and rng.random() < 0.5 else ["d", i1, i2 - i1]
        if tag == "delete":
            delta.append(delete)
        elif tag == "insert":
            delta.append(["i", i1, new[j1:j2]])
        elif rng.random() < 0.5:
            delta.extend([delete, ["i", i2, new[j1:j2]]])
        else:
            delta.extend([["i", i1, new[j1:j2]], delete])
    return delta


def random_value(rng, depth=0):
    pieces = ["a", "b", " ", '"', "\\", "\n", "\t", "\u00e9", "\u20ac", "\u4e2d", "\U0001f600"]
    kind = rng.randrange(3 if depth < 2 else 1)
    if kind == 0:
        return "".join(rng.choice(pieces) for _ in range(rng.randrange(12)))
    if kind == 1:
        return [random_value(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {
        random_value(rng, 2): random_value(rng, depth + 1) for _ in range(rng.randrange(4))
    }


class ApplyDeltaTests(unittest.TestCase):
    def rebuild(self, values, ensure_ascii=True, rng=None):
        text = previous = ""
        for value in values:
            encoded = json.dumps(value, ensure_ascii=ensure_ascii)
            text = apply_delta(text, make_delta(previous, encoded, rng))
            previous = encoded
            self.assertEqual(text, encoded)
            self.assertEqual(json.loads(text), value)
        return text

    def test_string_keeps_its_quotes(self):
        text = apply_delta("", [["i", 0, '"He"']])
        self.assertEqual(text, '"He"')
        text = apply_delta(text, [["i", 3, "llo"]])
        self.assertEqual(text, '"Hello"')
        self.assertEqual(json.loads(text), "Hello")

    def test_inserted_json_string_is_not_decoded(self):
        for piece in ('"a"', '""', '"\\n"', '"', '"\\u00e9"'):
            self.assertEqual(apply_delta("", [["i", 0, piece]]), piece)

    def test_growing_shrinking_and_replaced_values(self):
        sequences = [
            ["He", "Hello", 'Hello "you"', "Hello \\ there\n", "Hello \U0001f600 \u00e9\u4e2d"],
            ['a "long" answer\n\U0001f600', 'a "long"', "a", ""],
            ["first answer", "second\\one", '"', "\u20ac\U0001f600"],
            [{}, {"a": "x"}, {"a": 'x"y', "b": [1]}, {"b": [1, 2, None]}, {}],
            [[], ["a"], ["a", "b\n"], ["b\n"], []],
        ]
        for values in sequences:
            for ensure_ascii in (True, False):
                with self.subTest(values=values, ensure_ascii=ensure_ascii):
                    self.rebuild(values, ensure_ascii)

    def test_randomised_round_trip(self):
        rng = random.Random(20)
        for run in range(400):
            with self.subTest(run=run):
                values = [random_value(rng) for _ in range(6)]
                self.rebuild(values, ensure_ascii=run % 2 == 0, rng=rng)

    def test_empty_delta(self):
        self.assertEqual(apply_delta("", []), "")
        self.assertEqual(apply_delta('"a"', []), '"a"')

    def test_odd_positions_match_the_javascript_sdk(self):
        cases = [
            ([["i", 99, "X"]], "abcdeX"),
            ([["i", -1, "X"]], "abcdXe"),
            ([["i", -99, "X"]], "Xabcde"),
            ([["d", 99]], "abcde"),
            ([["d", -1]], "abcd"),
            ([["d", -2, 5]], "abc"),
            ([["d", -99, 2]], "cde"),
            ([["d", 1, -3]], "abcde"),
            ([["d", 1, -3], ["i", 0, "X"]], "abcXde"),
            ([["d", 1, 2, "extra"]], "acde"),
            ([["r", 0, "X"], ["x"]], "abcde"),
        ]
        for delta, expected in cases:
            with self.subTest(delta=delta):
                self.assertEqual(apply_delta("abcde", delta), expected)

    def test_large_insert(self):
        big = "x" * 10_000_000
        self.assertTrue(apply_delta("ab", [["i", 1, big]]) == "a" + big + "b")

    def test_odd_operations_keep_their_results(self):
        cases = [
            ([["d", 1, 0]], "abcde"),
            ([["d"]], IndexError),
            ([["d", 4, 3], ["i", 4, "X"]], "aXbcd"),
            ([["i", 0, "12"], ["d", 1, 2], ["i", 5, "3"]], "12ade3"),
            ([["i", 1, "\U0001f600"], ["i", 0, "-"]], "a-\U0001f600bcde"),
            ([["i", 1, "\ud83d"], ["i", 1, "\ude00"]], "a\ud83d\ude00bcde"),
            ([["d", 1, -1.5]], "abcde"),
            ([["d", 1, 1.5]], TypeError),
            ([["i", 1.5, "X"]], TypeError),
            ([["d", 1, None]], TypeError),
            ([["i", 0, None]], TypeError),
            ([["i", 0, 5]], TypeError),
            ([["i", 0]], IndexError),
            ([[]], IndexError),
        ]
        for delta, expected in cases:
            with self.subTest(delta=delta):
                if isinstance(expected, str):
                    self.assertEqual(apply_delta("abcde", delta), expected)
                else:
                    with self.assertRaises(expected):
                        apply_delta("abcde", delta)

    def test_texts_that_are_lists_of_characters(self):
        self.assertEqual(apply_delta(["a", "b"], [["i", 1, ["X", "Y"]]]), "aXYb")
        for original in (None, 5):
            with self.assertRaises(TypeError):
                apply_delta(original, [])


class ReadmeStreamingTests(unittest.TestCase):
    def run_example(self, events, heading="Streaming LLM Responses"):
        """Run a README streaming example against a local server."""
        section = README.read_text(encoding="utf-8").split(f"### {heading}\n")[1]
        code = re.search(r"```python\n(.*?)```", section, re.DOTALL).group(1)
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        namespace = {}
        output = io.StringIO()
        try:
            with patch.object(KitchenClient, "_get_base_url", return_value=url):
                with contextlib.redirect_stdout(output):
                    exec(compile(code, "README.md", "exec"), namespace)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        return output.getvalue(), namespace

    def events(self, states):
        previous = ""
        events = []
        for state in states:
            events.append({"type": "delta", "socket": "out", "data": make_delta(previous, state)})
            previous = state
        return events + [{"type": "end", "data": {}}]

    def test_prints_text_as_it_arrives(self):
        answer = 'Hi "you"\n\U0001f600'
        states = [json.dumps(value) for value in ("Hi", 'Hi "you"', answer)]
        output, namespace = self.run_example(self.events(states))
        self.assertEqual(output, answer + "\n\nComplete!\n")
        self.assertEqual(namespace["responses"], {"out": answer})

    def test_incomplete_json_part_way(self):
        output, namespace = self.run_example(self.events(['"Hel', '"Hello\\', '"Hello\\n"']))
        self.assertEqual(output, "Hello\n\n\nComplete!\n")
        self.assertEqual(namespace["responses"], {"out": "Hello\n"})

    def test_rewritten_text_is_printed_again(self):
        output, namespace = self.run_example(self.events(['"cat"', '"dog"']))
        self.assertEqual(output, "cat\ndog\n\nComplete!\n")
        self.assertEqual(namespace["responses"], {"out": "dog"})

    def socket_events(self, updates):
        states = {}
        events = []
        for socket, value in updates:
            state = json.dumps(value)
            delta = make_delta(states.get(socket, ""), state)
            events.append({"type": "delta", "socket": socket, "data": delta})
            states[socket] = state
        return events + [{"type": "end", "data": {}}]

    def test_alternating_sockets_are_named(self):
        updates = [
            ("thoughts", "Let"),
            ("response", "Hi"),
            ("thoughts", "Let me"),
            ("thoughts", "Let me see"),
            ("response", "Hi there"),
            ("response", "Bye"),
            ("thoughts", "Let me see"),
        ]
        output, namespace = self.run_example(self.socket_events(updates))
        self.assertEqual(
            output,
            "Let\n[response]\nHi\n[thoughts]\n me see\n[response]\n there"
            "\n[response]\nBye\n\nComplete!\n",
        )
        self.assertEqual(
            namespace["responses"], {"thoughts": "Let me see", "response": "Bye"}
        )

    def test_progress_example_with_the_default_stream(self):
        events = self.socket_events(
            [("thoughts", "Hm"), ("data", {"a": [1]}), ("thoughts", "Hmm")]
        )
        output, namespace = self.run_example(events, "Streaming with Progress Tracking")
        expected = {"thoughts": "Hmm", "data": {"a": [1]}}
        self.assertEqual(namespace["result_buffer"], expected)
        self.assertIn(f"All results: {expected}", output)
        self.assertNotIn("Progress:", output)

    def test_progress_example_with_progress_and_result_events(self):
        progress = {"blockPosition": 1, "blocksToExitBlock": 2}
        events = [
            {"type": "progress", "data": progress},
            {"type": "result", "socket": "image", "data": "picture"},
        ] + self.socket_events([("text", "Hi")])
        output, namespace = self.run_example(events, "Streaming with Progress Tracking")
        self.assertEqual(namespace["result_buffer"], {"image": "picture", "text": "Hi"})
        self.assertIn("Progress: 1/2 blocks", output)
        self.assertIn("Received result from image", output)


if __name__ == "__main__":
    unittest.main()
