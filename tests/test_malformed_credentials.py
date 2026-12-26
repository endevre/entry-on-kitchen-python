import json
import os
import threading
import traceback
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import entry_on_kitchen
from entry_on_kitchen import (
    Authorization,
    AuthorizationError,
    BearerAuthorization,
    EntryCodeAuthorization,
    KitchenClient,
)


# Made-up values. Neither half may show up anywhere in an error.
HEAD, TAIL = "zq9x", "w7kp"
BAD_VALUES = [
    HEAD + "\n" + TAIL,
    HEAD + "\r" + TAIL,
    HEAD + "\r\n" + TAIL,
    HEAD + "\x00" + TAIL,
    HEAD + "\x01" + TAIL,
    HEAD + "\x7f" + TAIL,
    HEAD + TAIL + "\x0b\n",
    "\x0c" + HEAD + TAIL,
    "\x85" + HEAD + TAIL,
    "\xa0" + HEAD + TAIL,
    HEAD + "\u0100" + TAIL,
    HEAD + TAIL + "\U0001f511",
    HEAD + "\udc80" + TAIL,
]


class CustomAuthorization(Authorization):
    def __init__(self, value, name="Authorization"):
        self.value = value
        self.name = name

    def get_headers(self, force_refresh=False):
        return {self.name: self.value}


KINDS = [
    ("entry code", "X-Entry-Auth-Code", EntryCodeAuthorization),
    ("authorization token", "Authorization", lambda v: BearerAuthorization(lambda f: v)),
    ("authorization token", "Authorization", CustomAuthorization),
    (
        "entry code",
        "X-Entry-Auth-Code",
        lambda v: CustomAuthorization(v, "X-Entry-Auth-Code"),
    ),
]


class CustomPairs(Authorization):
    """Returns whatever it was given as its headers."""

    def __init__(self, returned):
        self.returned = returned

    def get_headers(self, force_refresh=False):
        return self.returned

CALLS = [
    lambda c: c.sync("recipe", "entry", {}),
    lambda c: list(c.stream("recipe", "entry", {})),
    lambda c: list(c.stream_raw("recipe", "entry", {})),
    lambda c: c.run_with_tools("recipe", "entry", {}, tools=[], handlers={}),
]


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.body = body if body is not None else {"status": "finished"}

    def json(self):
        return self.body

    def raise_for_status(self):
        pass

    def iter_content(self):
        return iter(())

    def iter_lines(self, decode_unicode=False):
        return iter(())

    def close(self):
        pass


SDK_DIRECTORY = os.path.dirname(entry_on_kitchen.__file__) + os.sep


class MalformedCredentialTests(unittest.TestCase):
    def assert_not_in_sdk_locals(self, error):
        """Check what an error tracker that records local variables would see."""
        captured = traceback.TracebackException.from_exception(error, capture_locals=True)
        frames = [f for f in captured.stack if f.filename.startswith(SDK_DIRECTORY)]
        self.assertTrue(frames)
        for frame in frames:
            for name, text in (frame.locals or {}).items():
                where = f"{frame.name}: {name}"
                self.assertNotIn(HEAD, text, where)
                self.assertNotIn(TAIL, text, where)

    def catch(self, call, client):
        """Return the error with its traceback, which assertRaises would drop."""
        try:
            call(client)
        except AuthorizationError as error:
            self.assertIsNotNone(error.__traceback__)
            return error
        self.fail("AuthorizationError was not raised")

    def assert_safe(self, error, label):
        self.assertEqual(
            str(error),
            f"Malformed {label}: it contains a line break or another character "
            "that a header cannot carry",
        )
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertEqual(vars(error), {})
        self.assert_not_in_sdk_locals(error)
        printed = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )
        for text in (str(error), repr(error), repr(error.args), printed):
            self.assertNotIn(HEAD, text)
            self.assertNotIn(TAIL, text)

    def test_malformed_values_are_refused_before_anything_is_sent(self):
        for label, _, make in KINDS:
            for value in BAD_VALUES:
                for number, call in enumerate(CALLS):
                    with self.subTest(label=label, value=ascii(value), call=number):
                        client = KitchenClient(make(value))
                        with patch("entry_on_kitchen.Kitchen.requests.post") as post:
                            error = self.catch(call, client)
                        post.assert_not_called()
                        self.assert_safe(error, label)

    def test_malformed_bytes_and_other_types_from_a_custom_class_are_refused(self):
        secret = (HEAD + "\n" + TAIL).encode()
        for value in (secret, bytearray(HEAD.encode()), [HEAD, TAIL]):
            with self.subTest(value=type(value).__name__):
                client = KitchenClient(CustomAuthorization(value))
                with patch("entry_on_kitchen.Kitchen.requests.post") as post:
                    error = self.catch(CALLS[0], client)
                post.assert_not_called()
                self.assert_safe(error, "authorization token")

    def test_unusable_bearer_token_is_not_kept_in_sdk_locals(self):
        secret = (HEAD + TAIL).encode()
        for number, call in enumerate(CALLS):
            with self.subTest(call=number):
                client = KitchenClient(BearerAuthorization(lambda f: secret))
                error = self.catch(call, client)
                self.assert_not_in_sdk_locals(error)

    def test_provider_exception_is_not_kept_on_the_error(self):
        def get_token(force_refresh):
            raise RuntimeError(HEAD + TAIL)

        for number, call in enumerate(CALLS):
            with self.subTest(call=number):
                client = KitchenClient(BearerAuthorization(get_token))
                with patch("entry_on_kitchen.Kitchen.requests.post") as post:
                    error = self.catch(call, client)
                post.assert_not_called()
                self.assertEqual(str(error), "Bearer authorization provider failed")
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                self.assert_not_in_sdk_locals(error)
                captured = traceback.TracebackException.from_exception(
                    error, capture_locals=True
                )
                printed = "".join(captured.format())
                self.assertNotIn(HEAD, printed)

    def test_provider_authorization_error_is_passed_on(self):
        raised = AuthorizationError("sign in again")

        def get_token(force_refresh):
            raise raised

        client = KitchenClient(BearerAuthorization(get_token))
        self.assertIs(self.catch(CALLS[0], client), raised)

    def test_custom_class_may_return_pairs(self):
        client = KitchenClient(CustomPairs([("Authorization", "made-up-token\n")]))
        with patch(
            "entry_on_kitchen.Kitchen.requests.post", return_value=FakeResponse()
        ) as post:
            client.sync("recipe", "entry", {})
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "made-up-token")

    def test_custom_class_returning_none_still_raises_type_error(self):
        client = KitchenClient(CustomPairs(None))
        with patch("entry_on_kitchen.Kitchen.requests.post") as post:
            with self.assertRaises(TypeError):
                client.sync("recipe", "entry", {})
        post.assert_not_called()

    def test_custom_class_dict_is_not_changed(self):
        for value in ("made-up-token\n", HEAD + "\n" + TAIL):
            returned = {"Authorization": value}
            client = KitchenClient(CustomPairs(returned))
            with patch(
                "entry_on_kitchen.Kitchen.requests.post", return_value=FakeResponse()
            ):
                try:
                    client.sync("recipe", "entry", {})
                except AuthorizationError:
                    pass
            self.assertEqual(returned, {"Authorization": value})

    def test_surrounding_whitespace_is_trimmed_and_other_characters_are_kept(self):
        good = "Bearer a b\tc\x80\x85\xa0\xff"
        for label, header, make in KINDS:
            for value in (good, good + "\n", "\r\n" + good, " \t" + good + " \t\r\n"):
                with self.subTest(label=label, value=ascii(value)):
                    client = KitchenClient(make(value))
                    with patch(
                        "entry_on_kitchen.Kitchen.requests.post",
                        return_value=FakeResponse(),
                    ) as post:
                        client.sync("recipe", "entry", {})
                    self.assertEqual(post.call_args.kwargs["headers"][header], good)

    def test_malformed_refreshed_token_is_an_error_at_once(self):
        for number, call in enumerate(CALLS):
            with self.subTest(call=number):
                refreshes = []

                def get_token(force_refresh):
                    refreshes.append(force_refresh)
                    return HEAD + "\n" + TAIL if force_refresh else "made-up-token"

                client = KitchenClient(BearerAuthorization(get_token))
                with patch(
                    "entry_on_kitchen.Kitchen.requests.post",
                    return_value=FakeResponse(401, {"error": "Unauthorized"}),
                ) as post:
                    error = self.catch(call, client)
                self.assertEqual(post.call_count, 1)
                self.assertEqual(refreshes, [False, True])
                self.assert_safe(error, "authorization token")


class LocalServerTests(unittest.TestCase):
    def setUp(self):
        received = self.received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.headers.get("X-Entry-Auth-Code"))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.dumps({"type": "end", "status": "finished"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        url = f"http://127.0.0.1:{server.server_port}"
        for patcher in (
            patch.object(KitchenClient, "_get_base_url", return_value=url),
            patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_malformed_value_never_reaches_the_server(self):
        client = KitchenClient(EntryCodeAuthorization(HEAD + "\n" + TAIL))
        for call in CALLS:
            with self.assertRaises(AuthorizationError):
                call(client)
        self.assertEqual(self.received, [])

    def test_header_with_value_none_is_left_out(self):
        client = KitchenClient(CustomAuthorization(None, "X-Entry-Auth-Code"))
        for call in CALLS:
            call(client)
        self.assertEqual(self.received, [None] * len(CALLS))

    def test_good_value_reaches_the_server_without_surrounding_line_breaks(self):
        client = KitchenClient(EntryCodeAuthorization("\nmade-up\tcode \xff\r\n"))
        for call in CALLS:
            call(client)
        self.assertEqual(self.received, ["made-up\tcode \xff"] * len(CALLS))


if __name__ == "__main__":
    unittest.main()
