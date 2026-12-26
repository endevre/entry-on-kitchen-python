import json
import socket
import threading
import time
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import requests

from entry_on_kitchen import (
    Authorization,
    AuthorizationError,
    EntryCodeAuthorization,
    KitchenClient,
)


SECRET_SIG = "sig_9f8e7d6c5b4a3210"
SECRET_PASS = "pass_1a2b3c4d5e6f"
SECRET_FRAG = "frag_77889900"
SECRET_HEAD = "hdr_a1b2c3"
SECRET_TAIL = "hdr_x9y8z7"


def sse_event(event):
    return f"data: {json.dumps(event)}\n\n".encode("utf-8")


def assert_redacted(test_case, error, *secrets):
    test_case.assertIsNone(error.__cause__)
    test_case.assertIsNone(error.__context__)
    test_case.assertIsNone(getattr(error, "request", None))
    test_case.assertIsNone(getattr(error, "response", None))
    formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    for text in (str(error), repr(error), repr(error.args), formatted):
        for secret in secrets:
            test_case.assertNotIn(secret, text)


class SignedResultServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), SignedResultHandler)
        self.final_url = ""
        self.received_headers = []
        self.result_requests = 0
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


class SignedResultHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.received_headers.append(dict(self.headers.items()))
        if self.path.endswith("/stream"):
            end_event = {
                "runId": "run-1",
                "seq": 1,
                "type": "end",
                "data": {
                    "runId": "run-1",
                    "status": "finished",
                    "finalPayloadRef": {"url": self.server.final_url},
                },
            }
            body = sse_event(end_event)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        body = json.dumps({"status": "finished"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.result_requests += 1
        path = self.path.split("?", 1)[0]
        if path == "/forbidden":
            body = f"AccessDenied: {SECRET_SIG}".encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/server-error":
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/slow":
            time.sleep(0.5)
            try:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            except OSError:
                pass
        elif path == "/bad-json":
            body = f"<html>denied {SECRET_SIG}</html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = json.dumps({"status": "finished", "result": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class SignedUrlRedactionTests(unittest.TestCase):
    def setUp(self):
        self.server = SignedResultServer()
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        for patcher in (
            patch.object(KitchenClient, "_get_base_url", return_value=self.server.url),
            patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_http_403_on_signed_result_url_redacts_query_and_preserves_status(self):
        self.server.final_url = (
            f"{self.server.url}/forbidden"
            f"?X-Amz-Signature={SECRET_SIG}&X-Amz-Expires=60#{SECRET_FRAG}"
        )
        with self.assertRaises(requests.HTTPError) as caught:
            list(self.client.stream("recipe", "entry", {}))

        err = caught.exception
        self.assertIn("403", str(err))
        self.assertIn(f"{self.server.url}/forbidden", str(err))
        self.assertNotIn("?", str(err))
        assert_redacted(
            self, err, SECRET_SIG, "X-Amz-Signature", "X-Amz-Expires", SECRET_FRAG
        )

    def test_http_500_on_signed_result_url_strips_userinfo_and_query(self):
        host = f"127.0.0.1:{self.server.server_address[1]}"
        self.server.final_url = (
            f"http://user:{SECRET_PASS}@{host}/server-error"
            f"?X-Amz-Signature={SECRET_SIG}#{SECRET_FRAG}"
        )
        with self.assertRaises(requests.HTTPError) as caught:
            list(self.client.stream("recipe", "entry", {}))

        err = caught.exception
        self.assertIn("500", str(err))
        self.assertIn(f"http://{host}/server-error", str(err))
        assert_redacted(
            self, err, SECRET_PASS, SECRET_SIG, "X-Amz-Signature", SECRET_FRAG
        )

    def test_connection_error_on_signed_result_url_redacts_query(self):
        # Bind and close an ephemeral socket to get a port that refuses connections.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        self.server.final_url = (
            f"http://127.0.0.1:{closed_port}/results/run-1.json"
            f"?X-Amz-Signature={SECRET_SIG}&X-Amz-Expires=60"
        )
        with self.assertRaises(requests.ConnectionError) as caught:
            list(self.client.stream("recipe", "entry", {}))

        err = caught.exception
        self.assertIn(f"http://127.0.0.1:{closed_port}/results/run-1.json", str(err))
        self.assertNotIn("?", str(err))
        assert_redacted(self, err, SECRET_SIG, "X-Amz-Signature", "X-Amz-Expires")

    def test_timeout_on_signed_result_url_redacts_query(self):
        self.server.final_url = (
            f"{self.server.url}/slow"
            f"?X-Amz-Signature={SECRET_SIG}&X-Amz-Expires=60"
        )
        with self.assertRaises(requests.ReadTimeout) as caught:
            list(self.client.stream("recipe", "entry", {}, timeout=(5, 0.15)))

        err = caught.exception
        self.assertIsInstance(err, requests.Timeout)
        self.assertIn(f"{self.server.url}/slow", str(err))
        self.assertNotIn("?", str(err))
        assert_redacted(self, err, SECRET_SIG, "X-Amz-Signature", "X-Amz-Expires")

    def test_invalid_json_on_signed_result_url_redacts_query_and_body(self):
        self.server.final_url = (
            f"{self.server.url}/bad-json"
            f"?X-Amz-Signature={SECRET_SIG}&X-Amz-Expires=60"
        )
        with self.assertRaises(ValueError) as caught:
            list(self.client.stream("recipe", "entry", {}))

        err = caught.exception
        self.assertIn(f"{self.server.url}/bad-json", str(err))
        self.assertNotIn("?", str(err))
        assert_redacted(self, err, SECRET_SIG, "X-Amz-Signature", "X-Amz-Expires")


class CustomHeaderValidationTests(unittest.TestCase):
    def setUp(self):
        self.server = SignedResultServer()
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        for patcher in (
            patch.object(KitchenClient, "_get_base_url", return_value=self.server.url),
            patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _calls(self, headers):
        return (
            ("sync", lambda: self.client.sync("recipe", "entry", {}, headers=headers)),
            ("stream", lambda: list(self.client.stream("recipe", "entry", {}, headers=headers))),
            (
                "run_with_tools",
                lambda: self.client.run_with_tools(
                    "recipe", "entry", {}, tools=[], handlers={}, headers=headers
                ),
            ),
        )

    def test_custom_header_values_with_line_breaks_or_bad_chars_are_rejected_without_echo(self):
        bad_values = [
            SECRET_HEAD + "\n" + SECRET_TAIL,
            SECRET_HEAD + "\r" + SECRET_TAIL,
            SECRET_HEAD + "\r\n" + SECRET_TAIL,
            SECRET_HEAD + SECRET_TAIL + "\n",
            "\n" + SECRET_HEAD + SECRET_TAIL,
            SECRET_HEAD + "\x00" + SECRET_TAIL,
            " " + SECRET_HEAD + SECRET_TAIL,
            "\xa0" + SECRET_HEAD + SECRET_TAIL,
            SECRET_HEAD + "\u0100" + SECRET_TAIL,
            (SECRET_HEAD + "\n" + SECRET_TAIL).encode("utf-8"),
            [SECRET_HEAD, SECRET_TAIL],
        ]
        for value in bad_values:
            headers = {"X-Api-Key": value}
            for call_name, call in self._calls(headers):
                with self.subTest(call=call_name, value=ascii(value)):
                    with self.assertRaises(ValueError) as caught:
                        call()
                    err = caught.exception
                    self.assertIn("X-Api-Key", str(err))
                    self.assertIsNone(err.__cause__)
                    self.assertIsNone(err.__context__)
                    for text in (str(err), repr(err), repr(err.args)):
                        self.assertNotIn(SECRET_HEAD, text)
                        self.assertNotIn(SECRET_TAIL, text)

        self.assertEqual(self.server.received_headers, [])

    def test_custom_header_names_with_invalid_chars_are_rejected_without_echo(self):
        bad_names = [
            f"X-{SECRET_HEAD}\n{SECRET_TAIL}",
            f"X-{SECRET_HEAD}\r{SECRET_TAIL}",
            f"X-{SECRET_HEAD}: {SECRET_TAIL}",
            f"X {SECRET_HEAD}",
            "",
            b"X-" + SECRET_HEAD.encode() + b"\n",
            123,
        ]
        for name in bad_names:
            headers = {name: "value"}
            with self.subTest(name=ascii(name)):
                with self.assertRaises(ValueError) as caught:
                    self.client.sync("recipe", "entry", {}, headers=headers)
                err = caught.exception
                self.assertIn("Malformed header name", str(err))
                for text in (str(err), repr(err), repr(err.args)):
                    self.assertNotIn(SECRET_HEAD, text)
                    self.assertNotIn(SECRET_TAIL, text)

        self.assertEqual(self.server.received_headers, [])

    def test_malformed_auth_header_name_raises_authorization_error_without_echo(self):
        class BadAuthName(Authorization):
            def get_headers(self, force_refresh=False):
                return {f"X-{SECRET_HEAD}\n": SECRET_TAIL}

        client = KitchenClient(BadAuthName())
        with self.assertRaises(AuthorizationError) as caught:
            client.sync("recipe", "entry", {})

        err = caught.exception
        self.assertIn("Malformed authorization header name", str(err))
        for text in (str(err), repr(err), repr(err.args)):
            self.assertNotIn(SECRET_HEAD, text)
            self.assertNotIn(SECRET_TAIL, text)
        self.assertEqual(self.server.received_headers, [])

    def test_valid_custom_headers_reach_the_server(self):
        result = self.client.sync(
            "recipe",
            "entry",
            {},
            headers={
                "X-Custom-Header": "value with spaces\tand tabs",
                "X-Empty": "",
                "X-Omitted": None,
            },
        )
        self.assertEqual(result, {"status": "finished"})
        self.assertEqual(len(self.server.received_headers), 1)
        sent = self.server.received_headers[0]
        self.assertEqual(sent.get("X-Custom-Header"), "value with spaces\tand tabs")
        self.assertEqual(sent.get("X-Empty"), "")
        self.assertNotIn("X-Omitted", sent)


if __name__ == "__main__":
    unittest.main()
