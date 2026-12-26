import unittest
from unittest.mock import patch

import requests

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient


def answer(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


class SyncAnswerTests(unittest.TestCase):
    def sync(self, status, body):
        client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        with patch("entry_on_kitchen.Kitchen.requests.post", return_value=answer(status, body)):
            return client.sync("recipe", "entry", {})

    def test_an_answer_that_is_not_json_is_an_error(self):
        for status in (200, 201, 204):
            for body in (b"", b"<html></html>", b"nope", b'{"status":'):
                with self.subTest(status=status, body=body):
                    self.assertEqual(
                        self.sync(status, body),
                        {
                            "status": "error",
                            "error": f"The server answered with status {status} "
                            "but without a usable JSON answer",
                            "_statusCode": status,
                        },
                    )

    def test_an_error_status_without_json_still_raises(self):
        for status in (401, 500):
            with self.subTest(status=status), self.assertRaises(requests.HTTPError):
                self.sync(status, b"nope")


if __name__ == "__main__":
    unittest.main()
