import json
import unittest
from unittest.mock import patch

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient


class FakeResponse:
    def __init__(self, chunks=None, json_body=None, status_code=200):
        self._chunks = chunks or []
        self._json_body = json_body
        self.status_code = status_code
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(response=self)
        return None

    def close(self):
        self.closed = True

    def iter_content(self):
        for chunk in self._chunks:
            yield chunk

    def json(self):
        return self._json_body


def sse_event(event):
    return f"data: {json.dumps(event)}\n\n".encode("utf-8")


class StreamTests(unittest.TestCase):
    def test_stream_decodes_stringified_sse_events(self):
        client = KitchenClient(EntryCodeAuthorization("test-auth-code"))
        inner_data = {
            "runId": None,
            "status": "error",
            "error": "bad request, user does not have permission to execute pipeline",
        }
        stringified_event = json.dumps({
            "runId": None,
            "type": "end",
            "time": 123,
            "data": json.dumps(inner_data),
            "socket": None,
            "statusCode": 400,
        })

        with patch("entry_on_kitchen.Kitchen.requests.post") as mock_post:
            mock_post.return_value = FakeResponse(chunks=[sse_event(stringified_event)])

            events = list(client.stream("recipe", "entry", {"message": "Hello!"}))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "end")
        self.assertEqual(events[0]["statusCode"], 400)
        self.assertEqual(events[0]["data"], inner_data)

    def test_stream_hydrates_terminal_final_payload_refs(self):
        client = KitchenClient(EntryCodeAuthorization("test-auth-code"))
        terminal_event = {
            "runId": "run-1",
            "seq": 1,
            "type": "end",
            "time": 123,
            "data": {
                "runId": "run-1",
                "status": "finished",
                "finalPayloadRef": {"url": "https://signed.example/final.json"},
                "error": None,
            },
            "socket": None,
            "statusCode": 200,
        }
        final_payload = {
            "runId": "run-1",
            "status": "finished",
            "result": "{\"ok\":true}",
        }

        with patch("entry_on_kitchen.Kitchen.requests.post") as mock_post, patch(
            "entry_on_kitchen.Kitchen.requests.get"
        ) as mock_get:
            mock_post.return_value = FakeResponse(chunks=[sse_event(terminal_event)])
            mock_get.return_value = FakeResponse(json_body=final_payload)

            events = list(client.stream("recipe", "entry", {"message": "Hello!"}))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["data"], final_payload)
        mock_get.assert_called_once_with(
            "https://signed.example/final.json", timeout=(10, None)
        )


EVENTS = [
    {"runId": "r", "seq": 1, "type": "delta", "data": [["i", 0, "metadata: x"]]},
    {"runId": "r", "seq": 2, "type": "result", "data": "data:image/png;base64,AAAA"},
    {"runId": "r", "seq": 3, "type": "progress",
     "data": {"a": {}, "b": [1], "c": 'a } "b"\ndata: ] \u00e9 \u20ac \U0001f600'}},
    {"runId": "r", "seq": 4, "type": "end", "data": {"result": "metadata: done"}},
]

CUTS = ['{"type":"cut",', '{"type":"cut","seq":1', '{"type":"cut","data":', '{"type":"cut","data":{"a":[']


def stream_shapes():
    encoded = [json.dumps(event, ensure_ascii=False) for event in EVENTS]
    return {
        "sse frames": "".join(f"data: {j}\n\n" for j in encoded),
        "crlf, no space": "".join(f"data:{j}\r\n\r\n" for j in encoded),
        "one newline": "".join(f"data: {j}\n" for j in encoded),
        "no newline": "".join(f"data: {j}" for j in encoded),
        "no trailing blank line": "\n\n".join(f"data: {j}" for j in encoded),
        "raw concatenated json": "".join(encoded),
        "double-encoded strings": "".join(f"data: {json.dumps(j)}\n\n" for j in encoded),
        "comments and other fields": "".join(
            f': ping {{"type":"no"}}\nevent: message\nid: 1\nretry: 5\ndata: {j}\n\n'
            for j in encoded
        ),
        "after a broken frame": 'data: {"type":"cut\n\ndata: {"type":"cut",\n\ndata: [DONE]\n\n'
        + "".join(f"data: {j}\n\n" for j in encoded),
        "after events cut off outside a string": "".join(
            f"data: {cut}data: {j}\n\n" for cut, j in zip(CUTS, encoded)
        ),
        "after events cut off outside a string, no newlines": "".join(
            f"data: {cut}data: {j}" for cut, j in zip(CUTS, encoded)
        ),
    }


class StreamParsingTests(unittest.TestCase):
    def collect(self, chunks):
        client = KitchenClient(EntryCodeAuthorization("test-auth-code"))
        with patch("entry_on_kitchen.Kitchen.requests.post") as mock_post:
            mock_post.return_value = FakeResponse(chunks=chunks)
            return list(client.stream("recipe", "entry", {}))

    def test_every_shape_at_every_split_point(self):
        for name, payload in stream_shapes().items():
            data = payload.encode("utf-8")
            with self.subTest(name):
                self.assertEqual(self.collect([data]), EVENTS)
                self.assertEqual(self.collect([data[i:i + 1] for i in range(len(data))]), EVENTS)
                for split in range(1, len(data)):
                    self.assertEqual(self.collect([data[:split], data[split:]]), EVENTS, split)

    def test_leading_byte_order_mark_is_skipped(self):
        for name, payload in stream_shapes().items():
            data = payload.encode("utf-8-sig")
            with self.subTest(name):
                self.assertEqual(self.collect([data[i:i + 1] for i in range(len(data))]), EVENTS)
                for split in range(1, len(data)):
                    self.assertEqual(self.collect([data[:split], data[split:]]), EVENTS, split)

    def test_each_event_is_delivered_before_the_stream_ends(self):
        client = KitchenClient(EntryCodeAuthorization("test-auth-code"))
        consumed = []

        def chunks():
            consumed.append(1)
            yield f"data: {json.dumps(EVENTS[0])}".encode("utf-8")
            consumed.append(2)
            yield b"\n\n"

        response = FakeResponse()
        response.iter_content = chunks
        with patch("entry_on_kitchen.Kitchen.requests.post", return_value=response):
            events = client.stream("recipe", "entry", {})
            self.assertEqual(next(events), EVENTS[0])
            self.assertEqual(consumed, [1])
            events.close()


if __name__ == "__main__":
    unittest.main()
