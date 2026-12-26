import json
import unittest
from unittest.mock import Mock, patch

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient


TOOL_REQUEST = {
    "status": "requires_tool_outputs",
    "tool_calls": [{"id": "1", "name": "t", "arguments": {}}],
    "continuation": {},
}


def answer(payload):
    return Mock(status_code=200, json=Mock(return_value=payload))


def run(handler, responses, **kwargs):
    client = KitchenClient(EntryCodeAuthorization("made-up-code"))
    with patch("entry_on_kitchen.Kitchen.requests.post", side_effect=responses) as post:
        result = client.run_with_tools("recipe", "entry", {}, [], {"t": handler}, **kwargs)
    return result, post


class LastToolRoundTests(unittest.TestCase):
    def test_the_last_round_runs_no_tools(self):
        for rounds in (1, 3):
            with self.subTest(rounds=rounds):
                handler, on_call, on_result = Mock(return_value="done"), Mock(), Mock()
                result, post = run(
                    handler,
                    [answer(TOOL_REQUEST) for _ in range(rounds)],
                    max_tool_iterations=rounds,
                    on_tool_call=on_call,
                    on_tool_result=on_result,
                )
                self.assertEqual(result["error"], f"Maximum tool iterations reached ({rounds})")
                self.assertEqual(post.call_count, rounds)
                for spy in (handler, on_call, on_result):
                    self.assertEqual(spy.call_count, rounds - 1)


if __name__ == "__main__":
    unittest.main()
