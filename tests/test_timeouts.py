import errno
import json
import socket
import socketserver
import threading
import time
import unittest
from unittest.mock import patch

import requests
from urllib3.exceptions import ProtocolError

from entry_on_kitchen import BearerAuthorization, EntryCodeAuthorization, KitchenClient


SHORT = (5, 0.3)

TOOL_REQUEST = {
    "status": "requires_tool_outputs",
    "tool_calls": [{"id": "1", "name": "echo", "arguments": {}}],
    "continuation": {},
}


def head(status=200, length=None):
    lines = [f"HTTP/1.1 {status} Made Up", "Connection: close"]
    lines.append("Content-Type: text/event-stream")
    if length is not None:
        lines.append(f"Content-Length: {length}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def whole(payload):
    body = json.dumps(payload).encode()
    return head(length=len(body)) + body


def frame(event):
    return f"data: {json.dumps(event)}\n\n".encode()


def chunked(data):
    return (
        b"HTTP/1.1 200 Made Up\r\nContent-Type: text/event-stream\r\n"
        + b"Transfer-Encoding: chunked\r\n\r\n"
        + f"{len(data):x}\r\n".encode()
        + data
        + b"\r\n"
    )


EVENT = {"runId": "run-1", "type": "progress", "data": {}}


class Server(socketserver.ThreadingTCPServer):
    """Answers each request with the next reply and then falls silent."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.replies = []
        self.requests = 0
        self.open = 0
        self.lock = threading.Condition()
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.request.recv(65536)
        with server.lock:
            reply = server.replies.pop(0) if server.replies else b""
            server.requests += 1
            server.open += 1
        # Bytes, or a list of bytes with pauses between them.
        for part in reply if isinstance(reply, list) else [reply]:
            time.sleep(0.1)
            self.request.sendall(part)
        self.request.settimeout(5)
        try:
            while self.request.recv(65536):
                pass
        except socket.timeout:
            return  # still open: the test sees it
        except OSError:
            pass
        with server.lock:
            server.open -= 1
            server.lock.notify_all()


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = self.make_client(EntryCodeAuthorization("made-up-code"))

    def make_client(self, authorization):
        client = KitchenClient(authorization)
        client._get_base_url = lambda: self.server.url
        return client

    def assert_all_closed(self):
        with self.server.lock:
            self.assertTrue(self.server.lock.wait_for(lambda: not self.server.open, 2))

    def calls(self, client=None, timeout=SHORT):
        client = client or self.client
        args = ("recipe", "entry", {})
        return {
            "sync": lambda: client.sync(*args, timeout=timeout),
            "run_with_tools": lambda: client.run_with_tools(*args, [], {}, timeout=timeout),
            "stream": lambda: list(client.stream(*args, timeout=timeout)),
            "stream_raw": lambda: list(client.stream_raw(*args, timeout=timeout)),
        }


class TimeoutTests(ServerTestCase):
    def test_a_server_that_stops_answering_raises_timeout(self):
        replies = {
            "no answer": b"",
            "head only": head(length=100),
            "head without a length": head(),
            "inside the body": head() + b'data: {"runId"',
            "inside a chunked body": chunked(b'data: {"runId"'),
            "after an event": chunked(frame(EVENT)),
        }
        for stage, reply in replies.items():
            for name, call in self.calls().items():
                with self.subTest(stage=stage, call=name):
                    self.server.replies = [reply]
                    with self.assertRaises(requests.exceptions.Timeout):
                        call()
                    self.assert_all_closed()

    def test_events_that_arrived_are_given_before_the_timeout(self):
        for name in ("stream", "stream_raw"):
            with self.subTest(call=name):
                self.server.replies = [chunked(frame(EVENT))]
                events = getattr(self.client, name)("recipe", "entry", {}, timeout=SHORT)
                self.assertTrue(next(events))
                with self.assertRaises(requests.exceptions.ReadTimeout):
                    next(events)

    def test_a_silent_error_answer_raises_timeout(self):
        client = self.make_client(BearerAuthorization(lambda refresh: "made-up-token"))
        for status in (401, 500):
            for name, call in self.calls(client).items():
                with self.subTest(status=status, call=name):
                    self.server.replies = [head(status, length=100)]
                    self.server.requests = 0
                    with self.assertRaises(requests.exceptions.Timeout):
                        call()
                    self.assertEqual(self.server.requests, 1)
                    self.assert_all_closed()

    def test_a_slow_answer_within_the_limit_is_returned(self):
        answer = whole({"status": "finished"})
        for timeout in (1, 1.5, (5, 1), (5, None), (None, 1), None):
            with self.subTest(timeout=timeout):
                self.server.replies = [[answer[:20], answer[20:40], answer[40:]]]
                result = self.client.sync("recipe", "entry", {}, timeout=timeout)
                self.assertEqual(result, {"status": "finished"})

    def test_requests_judges_the_value(self):
        for timeout in (0, "soon", (1, 2, 3)):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.client.sync("recipe", "entry", {}, timeout=timeout)

    def test_a_request_that_cannot_be_sent_in_time_raises_timeout(self):
        # A server that accepts and never reads, and a body no buffer can hold.
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.client._get_base_url = lambda: f"http://127.0.0.1:{listener.getsockname()[1]}"
        with self.assertRaises(requests.exceptions.Timeout):
            self.client.sync("recipe", "entry", {"a": "x" * 30_000_000}, timeout=0.5)

    def test_a_timeout_in_a_later_tool_round_is_not_a_tool_error(self):
        self.server.replies = [whole(TOOL_REQUEST)]
        results = []
        with self.assertRaises(requests.exceptions.Timeout):
            self.client.run_with_tools(
                "recipe",
                "entry",
                {},
                [],
                {"echo": lambda arguments, call: "done"},
                on_tool_result=results.append,
                timeout=SHORT,
            )
        self.assertEqual([result["status"] for result in results], ["success"])
        self.assertEqual(self.server.requests, 2)
        self.assert_all_closed()

    def test_a_final_payload_that_hangs_raises_timeout(self):
        end = {
            "runId": "run-1",
            "type": "end",
            "data": {"finalPayloadRef": {"url": f"{self.server.url}/final"}},
        }
        for name, reply in (("no answer", b""), ("head only", head(length=100))):
            with self.subTest(name):
                self.server.replies = [head() + frame(end), reply]
                with self.assertRaises(requests.exceptions.Timeout):
                    list(self.client.stream("recipe", "entry", {}, timeout=SHORT))
                self.assert_all_closed()

    def test_other_connection_errors_stay_as_they_are(self):
        for error in (
            requests.ConnectionError("refused"),
            # The operating system's own time-out has an error number.
            requests.ConnectionError(
                ProtocolError("Connection aborted.", TimeoutError(errno.ETIMEDOUT, "timed out"))
            ),
        ):
            with self.subTest(error=error):
                with patch("entry_on_kitchen.Kitchen.requests.post", side_effect=error):
                    with self.assertRaises(requests.ConnectionError) as raised:
                        self.client.sync("recipe", "entry", {}, timeout=1)
                self.assertIs(raised.exception, error)

    def test_every_request_gets_the_limit(self):
        end = {"type": "end", "data": {"finalPayloadRef": {"url": "https://signed.example/f"}}}
        refused = FakeResponse(401, {})
        client = self.make_client(BearerAuthorization(lambda refresh: "made-up-token"))
        for given in (None, 7, 2.5, (3, None)):
            options = {} if given is None else {"timeout": given}
            for name in ("sync", "run_with_tools", "stream", "stream_raw"):
                with self.subTest(timeout=given, call=name):
                    extra = ([], {}) if name == "run_with_tools" else ()
                    answer = FakeResponse(200, {"status": "finished"}, frame(end))
                    with patch(
                        "entry_on_kitchen.Kitchen.requests.post", side_effect=[refused, answer]
                    ) as post, patch(
                        "entry_on_kitchen.Kitchen.requests.get",
                        return_value=FakeResponse(200, {}),
                    ) as get:
                        result = getattr(client, name)("recipe", "entry", {}, *extra, **options)
                        if name.startswith("stream"):
                            list(result)
                    calls = post.call_args_list + get.call_args_list
                    self.assertEqual(len(calls), 3 if name == "stream" else 2)
                    sent = [call.kwargs.get("timeout", "not sent") for call in calls]
                    expected = "not sent" if given is None else given
                    self.assertEqual(sent, [expected] * len(calls))

    def test_none_is_the_same_as_leaving_it_out(self):
        with patch(
            "entry_on_kitchen.Kitchen.requests.post",
            return_value=FakeResponse(200, {"status": "finished"}),
        ) as post:
            self.client.sync("recipe", "entry", {}, timeout=None)
        self.assertNotIn("timeout", post.call_args.kwargs)

    def test_a_sync_overridden_without_a_timeout_still_runs_tools(self):
        class Recording(KitchenClient):
            def sync(
                self,
                recipe_id,
                entry_id,
                body,
                use_kitchen_billing=False,
                llm_override=None,
                api_key_override=None,
                headers=None,
                thinking_override=None,
            ):
                return {"status": "finished"}

        client = Recording(EntryCodeAuthorization("made-up-code"))
        result = client.run_with_tools("recipe", "entry", {}, [], {})
        self.assertEqual(result, {"status": "finished"})


class FakeResponse:
    def __init__(self, status_code, body, data=b""):
        self.status_code = status_code
        self.body = body
        self.data = data

    def json(self):
        return self.body

    def raise_for_status(self):
        pass

    def iter_content(self):
        yield self.data

    def iter_lines(self, decode_unicode=False):
        yield self.data.decode().strip()


if __name__ == "__main__":
    unittest.main()
