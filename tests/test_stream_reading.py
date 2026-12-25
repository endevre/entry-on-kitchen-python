"""How stream() and stream_raw() read an answer, against a server on 127.0.0.1."""

import json
import socket
import threading
import unittest
import zlib

import requests

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient
from entry_on_kitchen.Kitchen import _lines

METHODS = ("stream", "stream_raw")
FRAMINGS = ("chunked", "length", "close")
EVENTS = [{"type": "delta", "data": "one"}, {"type": "delta", "data": "two"}]
WAIT = 5  # seconds; far longer than an event needs to arrive on this machine


def line(event):
    return "data: {}\n\n".format(json.dumps(event, ensure_ascii=False)).encode("utf-8")


class Server:
    """Answer one request with ``parts``, holding each back until it is let go."""

    def __init__(self, parts, framing, compressed=False, content_type=True, cut=False, hang=False):
        if compressed:
            # One gzip stream, flushed after each part, as a server streams it.
            packer = zlib.compressobj(wbits=31)
            parts = [packer.compress(part) + packer.flush(zlib.Z_SYNC_FLUSH) for part in parts]
            parts[-1] += packer.flush()
        self.parts = parts
        self.framing = framing
        self.compressed = compressed
        self.content_type = content_type
        self.cut = cut  # close before the announced end
        self.hang = hang  # send nothing more, and do not close
        self.go = threading.Semaphore(0)
        self.done = threading.Event()
        self.waited_out = False
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(1)
        self.url = "http://127.0.0.1:{}".format(self.socket.getsockname()[1])
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def head(self):
        lines = ["HTTP/1.1 200 OK", "Connection: close"]
        if self.content_type:
            lines.append("Content-Type: text/event-stream")
        if self.compressed:
            lines.append("Content-Encoding: gzip")
        if self.framing == "chunked":
            lines.append("Transfer-Encoding: chunked")
        elif self.framing == "length":
            length = sum(map(len, self.parts)) + (100 if self.cut else 0)
            lines.append("Content-Length: {}".format(length))
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def run(self):
        connection, _ = self.socket.accept()
        with connection:
            request = b""
            while not request.endswith(b"\r\n\r\n{}"):
                request += connection.recv(65536)
            connection.sendall(self.head())
            for index, part in enumerate(self.parts):
                # The first part goes at once, each later one when asked for.
                if index and not self.go.acquire(timeout=WAIT):
                    self.waited_out = True
                if self.framing == "chunked":
                    part = b"%x\r\n%s\r\n" % (len(part), part)
                connection.sendall(part)
            if self.hang:
                self.done.wait(WAIT)
            elif self.framing == "chunked" and not self.cut:
                connection.sendall(b"0\r\n\r\n")

    def close(self):
        self.done.set()
        self.thread.join(WAIT)
        self.socket.close()


class StreamReadingTests(unittest.TestCase):
    def serve(self, parts, framing, **options):
        server = Server(parts, framing, **options)
        self.addCleanup(server.close)
        client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        client._get_base_url = lambda: server.url
        return server, client

    def read(self, method, parts, framing, **options):
        server, client = self.serve(parts, framing, **options)
        server.go.release(len(parts))
        return list(getattr(client, method)("recipe", "entry", {}, timeout=WAIT))

    def expected(self, method, events):
        if method == "stream":
            return events
        return [json.dumps(event, ensure_ascii=False) for event in events]

    def test_each_small_event_arrives_before_the_next_is_sent(self):
        for method in METHODS:
            for framing in FRAMINGS:
                for compressed in (False, True):
                    with self.subTest(method=method, framing=framing, compressed=compressed):
                        server, client = self.serve(
                            [line(event) for event in EVENTS], framing, compressed=compressed
                        )
                        stream = getattr(client, method)("recipe", "entry", {}, timeout=WAIT * 2)
                        received = [next(stream)]
                        # The server sends the second event only now.
                        self.assertFalse(server.waited_out, "the first event was held back")
                        server.go.release()
                        received.extend(stream)
                        self.assertEqual(received, self.expected(method, EVENTS))
                        self.assertFalse(server.waited_out)

    def test_characters_and_line_ends_cut_between_chunks(self):
        events = [{"data": "é € 😀"}, {"data": "a\u2028b\u2029c\x85d"}]
        data = b"\xef\xbb\xbf" + b"".join(
            line(event).replace(b"\n", b"\r\n") for event in events
        )
        parts = [data[i : i + 1] for i in range(len(data))]
        for method in METHODS:
            for framing in FRAMINGS:
                for compressed in (False, True):
                    with self.subTest(method=method, framing=framing, compressed=compressed):
                        received = self.read(method, parts, framing, compressed=compressed)
                        self.assertEqual(received, self.expected(method, events))

    def test_raw_lines_of_a_stream(self):
        data = (
            b': comment\r\nevent: x\rdata: {"a": 1}\n\n\r\n  data: [2]  \ndata: \n'
            b'{"b": 2}{"c": 3}\ndata:{"d": 4}\rlast, with no newline'
        )
        expected = [
            ": comment",
            "event: x",
            '{"a": 1}',
            "[2]",
            "data:",
            '{"b": 2}{"c": 3}',
            'data:{"d": 4}',
            "last, with no newline",
        ]
        for framing in FRAMINGS:
            for size in (1, 2, 3, 7, len(data)):
                with self.subTest(framing=framing, size=size):
                    parts = [data[i : i + size] for i in range(0, len(data), size)]
                    self.assertEqual(self.read("stream_raw", parts, framing), expected)

    def test_no_content_type(self):
        for method in METHODS:
            for framing in FRAMINGS:
                with self.subTest(method=method, framing=framing):
                    parts = [line(event) for event in EVENTS]
                    received = self.read(method, parts, framing, content_type=False)
                    self.assertEqual(received, self.expected(method, EVENTS))

    def test_invalid_bytes(self):
        data = [b'data: {"a": "\xff"}\n', b"cut \xe2\x82"]
        for framing in FRAMINGS:
            with self.subTest(framing=framing):
                self.assertEqual(
                    self.read("stream_raw", data, framing), ['{"a": "\ufffd"}', "cut \ufffd"]
                )
                with self.assertRaises(UnicodeDecodeError):
                    self.read("stream", data, framing)

    def test_broken_connection(self):
        for method in METHODS:
            for framing in ("chunked", "length"):
                with self.subTest(method=method, framing=framing):
                    server, client = self.serve([line(EVENTS[0])], framing, cut=True)
                    stream = getattr(client, method)("recipe", "entry", {}, timeout=WAIT)
                    self.assertEqual(next(stream), self.expected(method, EVENTS)[0])
                    # requests with urllib3 1.26 does not check the announced length.
                    if framing == "length" and requests.packages.urllib3.__version__ < "2":
                        continue
                    with self.assertRaises(
                        (requests.ConnectionError, requests.exceptions.ChunkedEncodingError)
                    ):
                        next(stream)

    def test_read_timeout(self):
        for method in METHODS:
            for framing in FRAMINGS:
                with self.subTest(method=method, framing=framing):
                    server, client = self.serve([line(EVENTS[0])], framing, cut=True, hang=True)
                    stream = getattr(client, method)("recipe", "entry", {}, timeout=0.3)
                    self.assertEqual(next(stream), self.expected(method, EVENTS)[0])
                    with self.assertRaises(requests.ReadTimeout):
                        next(stream)


class LineSplittingTests(unittest.TestCase):
    def test_every_cut_gives_the_same_lines(self):
        text = "a\r\nb\rc\nd\n\r\n\u2028e\x0b\x0cf\x1c\x85g"
        expected = ["a", "b", "c", "d", "\u2028e\x0b\x0cf\x1c\x85g"]
        for first in range(len(text) + 1):
            for second in range(first, len(text) + 1):
                parts = [text[:first], text[first:second], text[second:]]
                self.assertEqual([part for part in _lines(parts) if part], expected, parts)


if __name__ == "__main__":
    unittest.main()
