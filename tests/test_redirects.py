import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        if self.path == "/elsewhere":
            self.send_response(200)
        else:
            self.send_response(self.server.status)
            self.send_header("Location", self.server.location)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST


class RedirectTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.paths = []
        self.server.location = "/elsewhere"
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.client._get_base_url = lambda: url

    def calls(self):
        args = ("recipe", "entry", {})
        return {
            "sync": lambda: self.client.sync(*args),
            "run_with_tools": lambda: self.client.run_with_tools(*args, [], {}),
            "stream": lambda: list(self.client.stream(*args)),
            "stream_raw": lambda: list(self.client.stream_raw(*args)),
        }

    def assert_refused(self, call):
        self.server.paths.clear()
        with self.assertRaises(requests.HTTPError) as caught:
            call()
        self.assertEqual(
            str(caught.exception),
            f"The server answered with a redirect (status {self.server.status}), which is "
            "not followed because the request carries credentials",
        )
        self.assertEqual(len(self.server.paths), 1)

    def test_no_redirect_is_followed(self):
        for status in (301, 302, 303, 307, 308):
            self.server.status = status
            for name, call in self.calls().items():
                with self.subTest(status=status, call=name):
                    self.assert_refused(call)

    def test_a_malformed_target_gives_the_same_error(self):
        self.server.status = 307
        self.server.location = "http://[made-up"
        for name, call in self.calls().items():
            with self.subTest(call=name):
                self.assert_refused(call)


if __name__ == "__main__":
    unittest.main()
