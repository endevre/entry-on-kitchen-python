import json
import unittest
from datetime import datetime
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


class ToolResultTests(unittest.TestCase):
    def test_a_result_that_cannot_be_sent_is_a_tool_error(self):
        cycle = []
        cycle.append(cycle)
        for output in (datetime(2000, 1, 1), cycle):
            with self.subTest(output=type(output)):
                result, post = run(
                    lambda arguments, call: output,
                    [answer(TOOL_REQUEST), answer({"status": "finished"})],
                )
                self.assertEqual(result, {"status": "finished"})
                sent = json.loads(post.call_args.kwargs["data"])["tool_results"][0]
                self.assertEqual(sent["status"], "error")
                self.assertEqual(sent["error"]["code"], "HANDLER_ERROR")


if __name__ == "__main__":
    unittest.main()
