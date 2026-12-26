import json
import unittest
from unittest.mock import Mock, patch

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient


OVERRIDES = {
    "billing": {"use_kitchen_billing": True},
    "model": {"llm_override": "made-up-model"},
    "thinking": {"thinking_override": "low"},
    "api keys": {"api_key_override": {"service": {"key": "made-up-key"}}},
}


class OverrideBodyTests(unittest.TestCase):
    def setUp(self):
        self.client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        patcher = patch("entry_on_kitchen.Kitchen.requests.post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.post.return_value = Mock(status_code=200, json=Mock(return_value={}))

    def test_a_body_that_is_not_an_object_is_refused_before_sending(self):
        for name, override in OVERRIDES.items():
            for body in ([1, 2], (1,), '"text"', "[1]", 7, True):
                with self.subTest(override=name, body=body):
                    with self.assertRaisesRegex(ValueError, "The body must be an object"):
                        self.client.sync("recipe", "entry", body, **override)
                    with self.assertRaisesRegex(ValueError, "The body must be an object"):
                        next(self.client.stream("recipe", "entry", body, **override))
        with self.assertRaisesRegex(ValueError, "The body must be an object"):
            next(self.client.stream_raw("recipe", "entry", [1], thinking_override="low"))
        self.post.assert_not_called()

    def test_no_body_still_takes_an_override(self):
        for name, override in OVERRIDES.items():
            for body in (None, "null"):
                with self.subTest(override=name, body=body):
                    self.client.sync("recipe", "entry", body, **override)
                    self.assertEqual(len(json.loads(self.post.call_args.kwargs["data"])), 1)

    def test_any_body_is_sent_without_an_override(self):
        self.client.sync("recipe", "entry", [1, 2], api_key_override={}, thinking_override=" ")
        self.assertEqual(self.post.call_args.kwargs["data"], "[1, 2]")


if __name__ == "__main__":
    unittest.main()
