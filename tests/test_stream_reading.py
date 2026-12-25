"""How stream() and stream_raw() read an answer, against a server on 127.0.0.1."""

import io
import json
import socket
import threading
import unittest
import zlib
from unittest.mock import patch

import requests
import urllib3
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

    def __init__(
        self,
        parts,
        framing,
        compressed=False,
        content_type=True,
        cut=False,
        hang=False,
        status=200,
        coding="chunked",
    ):
        self.status = status
        self.coding = coding  # the Transfer-Encoding of a chunked answer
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
        lines = ["HTTP/1.1 {} OK".format(self.status), "Connection: close"]
        if self.content_type:
            lines.append("Content-Type: text/event-stream")
        if self.compressed:
            lines.append("Content-Encoding: gzip")
        if self.framing == "chunked":
            lines.append("Transfer-Encoding: " + self.coding)
        elif self.framing == "length":
            length = sum(map(len, self.parts)) + (100 if self.cut else 0)
            lines.append("Content-Length: {}".format(length))
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def run(self):
        try:
            self.answer()
        except OSError:
            pass  # the client closed first

    def answer(self):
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

    def test_events_before_an_invalid_byte_arrive(self):
        good = b"\xef\xbb\xbf" + line(EVENTS[0]) + line({"data": "\u20ac"})
        data = good + b"data: \xff\n\n"
        cut = good.index("\u20ac".encode("utf-8")) + 1  # inside a character
        for parts in ([data], [data[:cut], data[cut:]], [good + b"\xe2", b"x"]):
            for framing in FRAMINGS:
                with self.subTest(framing=framing, parts=len(parts)):
                    server, client = self.serve(parts, framing)
                    server.go.release(len(parts))
                    received = []
                    with self.assertRaises(UnicodeDecodeError):
                        for event in client.stream("recipe", "entry", {}, timeout=WAIT):
                            received.append(event)
                    self.assertEqual(received, [EVENTS[0], {"data": "\u20ac"}])

    def test_broken_connection(self):
        for method in METHODS:
            for framing in ("chunked", "length"):
                for compressed in (False, True):
                    with self.subTest(method=method, framing=framing, compressed=compressed):
                        parts = [line(event) for event in EVENTS]
                        server, client = self.serve(
                            parts, framing, compressed=compressed, cut=True
                        )
                        server.go.release(len(parts))
                        stream = getattr(client, method)("recipe", "entry", {}, timeout=WAIT)
                        received, error = self.error_of(stream)
                        self.assertEqual(received, self.expected(method, EVENTS))
                        # requests with urllib3 1.26 does not check the announced length.
                        if framing == "length" and urllib3.__version__ < "2":
                            continue
                        self.assertEqual(error, requests.exceptions.ChunkedEncodingError)

    def error_of(self, stream):
        """Read on until it fails; give what came and the type of the error."""
        received = []
        try:
            for item in stream:
                received.append(item)
        except requests.RequestException as error:
            return received, type(error)
        return received, None

    def test_events_in_an_unfinished_chunk_arrive(self):
        # The announced chunk is longer than what is sent.
        sent = b"".join(line(event) for event in EVENTS)
        head = b"%x\r\n" % (len(sent) + 50)
        for method in METHODS:
            for hang, error in ((False, requests.exceptions.ChunkedEncodingError),
                                (True, requests.ReadTimeout)):
                with self.subTest(method=method, hang=hang):
                    server, client = self.serve([head + sent], "close", hang=hang)
                    server.head = lambda: b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    stream = getattr(client, method)("recipe", "entry", {}, timeout=0.5)
                    self.assertEqual(
                        self.error_of(stream), (self.expected(method, EVENTS), error)
                    )

    def test_broken_compression(self):
        for method in METHODS:
            for framing in FRAMINGS:
                with self.subTest(method=method, framing=framing):
                    server, client = self.serve([b"this is not gzip\n"], framing)
                    head = server.head()
                    server.head = lambda: head.replace(
                        b"\r\n\r\n", b"\r\nContent-Encoding: gzip\r\n\r\n"
                    )
                    stream = getattr(client, method)("recipe", "entry", {}, timeout=WAIT)
                    self.assertEqual(
                        self.error_of(stream), ([], requests.exceptions.ContentDecodingError)
                    )

    def test_body_that_is_already_read(self):
        # For a status other than 200 the client looks at the JSON first.
        for method in METHODS:
            for framing in FRAMINGS:
                with self.subTest(method=method, framing=framing):
                    client_events = [line(event) for event in EVENTS]
                    server, client = self.serve(client_events, framing, status=201)
                    server.go.release(len(client_events))
                    client.authorization.can_refresh = True
                    received = list(getattr(client, method)("recipe", "entry", {}, timeout=WAIT))
                    self.assertEqual(received, self.expected(method, EVENTS))

    def test_chunked_among_other_transfer_codings(self):
        for method in METHODS:
            with self.subTest(method=method):
                parts = [line(event) for event in EVENTS]
                received = self.read(method, parts, "chunked", coding="identity, chunked")
                self.assertEqual(received, self.expected(method, EVENTS))

    def test_raw_file_without_read1(self):
        class File:
            def __init__(self, data):
                self.data = io.BytesIO(data)
                self.read = self.data.read
                self.close = self.data.close

            @property
            def closed(self):
                return self.data.closed

        client = KitchenClient(EntryCodeAuthorization("made-up-code"))
        for method in METHODS:
            with self.subTest(method=method):
                response = requests.Response()
                response.status_code = 200
                body = File(b"".join(line(event) for event in EVENTS))
                response.raw = urllib3.HTTPResponse(body=body, preload_content=False)
                with patch("entry_on_kitchen.Kitchen.requests.post", return_value=response):
                    received = list(getattr(client, method)("recipe", "entry", {}))
                self.assertEqual(received, self.expected(method, EVENTS))

    @unittest.skipUnless(hasattr(urllib3.HTTPResponse, "read1"), "urllib3 without read1")
    def test_a_normal_stream_is_not_read_through_iter_content(self):
        for method in METHODS:
            for framing in FRAMINGS:
                with self.subTest(method=method, framing=framing):
                    parts = [line(event) for event in EVENTS]
                    with patch.object(
                        requests.Response, "iter_content", side_effect=AssertionError
                    ):
                        received = self.read(method, parts, framing)
                    self.assertEqual(received, self.expected(method, EVENTS))

    def test_connection_is_closed_when_the_caller_stops(self):
        for method in METHODS:
            with self.subTest(method=method):
                server, client = self.serve([line(event) for event in EVENTS], "chunked")
                responses = []
                post = requests.post

                def keep(*args, **kwargs):
                    responses.append(post(*args, **kwargs))
                    return responses[-1]

                with patch("entry_on_kitchen.Kitchen.requests.post", keep):
                    stream = getattr(client, method)("recipe", "entry", {}, timeout=WAIT)
                    next(stream)
                    stream.close()
                server.go.release()
                self.assertTrue(responses[0].raw.closed or responses[0].raw.isclosed())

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
