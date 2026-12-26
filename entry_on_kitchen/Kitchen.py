"""
Kitchen Client Library for Entry on Kitchen API.

Provides a simple interface for executing recipes synchronously and
receiving real-time streaming updates.
"""

import codecs
import inspect
import json
import re
import socket
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, Literal, Optional, Tuple, Union
from urllib.parse import urlsplit, urlunsplit

import requests
from urllib3.exceptions import DecodeError, ProtocolError, ReadTimeoutError, SSLError

from .auth import Authorization, AuthorizationError
from .tools import (
    create_tool_error,
    create_tool_result,
    get_tool_call_request,
    with_tool_results,
    with_tools,
)


ThinkingLevel = Literal["off", "low", "medium", "high", "xhigh", "max"]
_THINKING_LEVELS = frozenset(("off", "low", "medium", "high", "xhigh", "max"))
_AUTHORIZATION_EXPIRED_MESSAGE = "Authorization expired or invalid"
_AUTHORIZATION_HEADER_NAMES = frozenset(("authorization", "x-entry-auth-code"))
_SSE_FIELD = re.compile(r"[A-Za-z_-]*:")
# str.splitlines also cuts at characters that a JSON string may hold, such as U+2028.
_LINE_END = re.compile(r"[\r\n]")
_READ_SIZE = 64 * 1024  # the most that is taken from a response in one read
# A header name is a non-empty HTTP token (RFC 9110 tchar).
_VALID_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# A header value can carry a tab, printable ASCII and the bytes 0x80 to 0xFF.
_UNSENDABLE_HEADER_CHARACTER = re.compile(r"[^\t\x20-\x7e\x80-\xff]")
_REWRITABLE_REQUEST_EXCEPTIONS = frozenset(
    (
        requests.TooManyRedirects,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ContentDecodingError,
        requests.exceptions.InvalidURL,
        requests.exceptions.MissingSchema,
        requests.exceptions.InvalidSchema,
        requests.exceptions.URLRequired,
        requests.exceptions.InvalidProxyURL,
        requests.exceptions.RetryError,
        requests.RequestException,
    )
)

# Seconds, or a (connect, read) pair, as requests takes them.
Timeout = Union[float, Tuple[Optional[float], Optional[float]]]


@contextmanager
def _raising_timeouts() -> Iterator[None]:
    """Raise a Timeout where requests raises ConnectionError for running out of time."""
    try:
        yield
    except requests.ConnectionError as error:
        reason = error.args[0] if error.args else None
        details = {"request": error.request, "response": error.response}
        if isinstance(reason, ReadTimeoutError):  # while reading the body
            raise requests.ReadTimeout(reason, **details) from error
        # While sending the request. A time-out of the operating system's own
        # has an error number and stays a connection error.
        cause = reason.args[-1] if isinstance(reason, ProtocolError) else None
        if isinstance(cause, socket.timeout) and cause.errno is None:
            raise requests.Timeout(reason, **details) from error
        raise


def _send(send: Callable[..., Any], url: str, timeout: Optional[Timeout], **kwargs: Any) -> Any:
    """Make one request, with a time limit only if the caller set one."""
    if timeout is not None:
        kwargs["timeout"] = timeout
    with _raising_timeouts():
        return send(url, **kwargs)


def _read(parts: Iterable[Any]) -> Iterator[Any]:
    """Iterate over a response body that is still arriving."""
    with _raising_timeouts():
        yield from parts


def _read1(response: Any) -> Optional[Callable[..., bytes]]:
    """``response.raw.read1``, if the body can be read with it (urllib3 2)."""
    # requests already holds the body: it has been read from raw.
    if getattr(response, "_content_consumed", False) is True:
        return None
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    try:
        if "decode_content" not in inspect.signature(read1).parameters:
            return None
    except (TypeError, ValueError):
        return None
    # urllib3 calls read1 on the file below it, which a custom adapter or a test
    # double may not have.
    if not hasattr(getattr(raw, "_fp", None), "read1"):
        return None
    # read1 leaves the chunks to http.client, which takes them apart only if
    # "chunked" is the whole Transfer-Encoding.
    if getattr(raw, "chunked", False) and not getattr(getattr(raw, "_fp", None), "chunked", False):
        return None
    return read1


def _chunks(response: Any) -> Iterator[Any]:
    """The body of a response, each part as soon as it has arrived."""
    read1 = _read1(response)
    if read1 is None:
        # Byte by byte (the default): for a larger size, or for None, requests
        # would wait until that much, the chunk or the end has arrived.
        yield from response.iter_content()
        return
    # The errors are turned into those of requests, as iter_content does it.
    try:
        while True:
            data = read1(_READ_SIZE, decode_content=True)
            if not data:
                return
            yield data
    except ProtocolError as error:
        raise requests.exceptions.ChunkedEncodingError(error)
    except DecodeError as error:
        raise requests.exceptions.ContentDecodingError(error)
    except ReadTimeoutError as error:
        raise requests.ConnectionError(error)
    except SSLError as error:
        raise requests.exceptions.SSLError(error)


def _text(response: Any, errors: str = "strict") -> Iterator[str]:
    """Decode a response body as UTF-8, each piece as soon as it has arrived.

    With ``errors="replace"``, invalid bytes and a character cut off at the end
    become U+FFFD. Otherwise invalid bytes raise and a cut off end is dropped.
    """
    # Incremental decoding: a multi-byte character may span chunks. Like
    # TextDecoder, "utf-8-sig" drops a leading byte order mark.
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors)
    for chunk in _read(_chunks(response)):
        if chunk:
            try:
                text = decoder.decode(chunk) if isinstance(chunk, bytes) else str(chunk)
            except UnicodeDecodeError as error:
                # What stands before the bad byte can hold whole events: give it
                # first. error.object includes bytes kept from the last piece.
                yield error.object[: error.start].decode("utf-8")
                raise
            yield text
    if errors == "replace":
        yield decoder.decode(b"", True)


def _lines(texts: Iterable[str]) -> Iterator[str]:
    """Split text that arrives in pieces into lines at CR, LF and CRLF.

    CR and LF each end a line, so a CRLF also gives an empty line, wherever the
    pieces are cut. The caller has to skip empty lines.
    """
    pending: List[str] = []  # the pieces of the unfinished line, joined only once
    for text in texts:
        first, *rest = _LINE_END.split(text)
        pending.append(first)
        if rest:
            yield "".join(pending)
            yield from rest[:-1]
            pending = [rest[-1]]
    yield "".join(pending)


_MALFORMED = object()


def _refuse_redirect(response: Any, **_: Any) -> None:
    """Raise for a 3xx answer to a request that carries credentials.

    Run as a response hook, so that requests never reads the Location header:
    for a malformed one it raises errors of other kinds.
    """
    if 300 <= response.status_code < 400:
        response.close()
        raise requests.HTTPError(
            f"The server answered with a redirect (status {response.status_code}), which is "
            "not followed because the request carries credentials",
            response=response,
        )


def _is_valid_header_name(name: Any) -> bool:
    """Return True if ``name`` is a valid HTTP header name."""
    if isinstance(name, bytes):
        try:
            name = name.decode("ascii")
        except UnicodeDecodeError:
            return False
    return isinstance(name, str) and bool(_VALID_HEADER_NAME.fullmatch(name))


def _is_valid_header_value(value: Any) -> bool:
    """Return True if ``value`` can be sent as an HTTP header value.

    Does not raise: the traceback would keep the value in its locals.
    """
    if value is None:  # requests leaves such a header out
        return True
    if not isinstance(value, (str, bytes)):
        return False
    if isinstance(value, str):
        # requests refuses leading whitespace (including U+0085, U+00A0) and
        # CR/LF; http.client refuses control characters and non-latin-1 chars.
        if value[:1].isspace():
            return False
        text = value
    else:
        if value[:1] in (b" ", b"\t", b"\r", b"\n", b"\x0b", b"\x0c"):
            return False
        text = value.decode("latin-1")
    return not _UNSENDABLE_HEADER_CHARACTER.search(text)


def _redact_url(url: Any) -> Optional[str]:
    """Return an HTTP(S) URL without its userinfo, query string or fragment."""
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    try:
        parts = urlsplit(stripped)
        hostname = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return None
    netloc = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else parts.netloc
    if not netloc:
        return None
    return urlunsplit((parts.scheme, netloc, parts.path, "", "")) or None


def _authorization_header_value(value: Any) -> Any:
    """Trim a credential, or answer ``_MALFORMED`` if it cannot be sent.

    The HTTP library's own errors quote the whole value, so check it first.
    This does not raise: the traceback would keep the value in its locals.
    """
    if value is None:  # requests leaves such a header out
        return None
    if isinstance(value, (str, bytes)):
        value = value.strip(" \t\r\n" if isinstance(value, str) else b" \t\r\n")
        text = value if isinstance(value, str) else value.decode("latin-1")
        # requests also refuses a str that starts with U+0085 or U+00A0.
        refused_start = isinstance(value, str) and value[:1].isspace()
        if not refused_start and not _UNSENDABLE_HEADER_CHARACTER.search(text):
            return value
    return _MALFORMED


class KitchenClient:
    """Client for interacting with the Entry on Kitchen API.

    Example:
        from entry_on_kitchen import BearerAuthorization, KitchenClient

        client = KitchenClient(
            authorization=BearerAuthorization(
                lambda force_refresh: get_current_token(force_refresh)
            ),
            entry_point="beta",
        )
        result = client.sync(
            recipe_id="abc123", entry_id="entry1", body={"key": "value"}
        )

        for event in client.stream(
            recipe_id="abc123", entry_id="entry1", body={"key": "value"}
        ):
            print(f"Event: {event['type']}")
    """

    def __init__(self, authorization: Authorization, entry_point: str = "entry"):
        """Initialize the KitchenClient.

        Args:
            authorization: An :class:`EntryCodeAuthorization` or
                :class:`BearerAuthorization` capability.  The client stores
                this capability, never a bearer token returned by it.
            entry_point: Entry point environment (default: ``"entry"`` for
                production). Use ``"beta"`` for the beta environment.

        Raises:
            ValueError: If authorization is not provided.
            TypeError: If authorization is not an authorization capability.
        """
        if authorization is None:
            raise ValueError("authorization is required")
        if not isinstance(authorization, Authorization):
            raise TypeError("authorization must be an Authorization capability")

        self.authorization = authorization
        self.entry_point = entry_point

    def _get_headers(
        self,
        custom_headers: Optional[Dict[str, str]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, str]:
        """Build one request's headers and acquire auth immediately before it."""
        request_headers: Dict[Any, Any] = {"Content-Type": "application/json"}
        malformed_custom: Optional[str] = None
        if custom_headers:
            for name, value in dict(custom_headers).items():
                if not _is_valid_header_name(name):
                    malformed_custom = "header name"
                    break
                if not _is_valid_header_value(value):
                    safe_name = name.decode("ascii") if isinstance(name, bytes) else name
                    malformed_custom = f"header {safe_name!r}"
                    break
                # Auth headers are client-owned. Skip case variants supplied by
                # a caller before putting the capability's current value in place.
                normalized_name = (
                    name.decode("ascii").lower() if isinstance(name, bytes) else name.lower()
                )
                if normalized_name in _AUTHORIZATION_HEADER_NAMES:
                    continue
                request_headers[name] = value

        if malformed_custom:
            # Error trackers record local variables, so hold no header values here.
            del custom_headers, request_headers, name, value
            raise ValueError(
                f"Malformed {malformed_custom}: it contains a line break or another "
                "character that a header cannot carry"
            )

        auth_headers = dict(self.authorization.get_headers(force_refresh=force_refresh))
        malformed = None
        for name, value in auth_headers.items():
            if not _is_valid_header_name(name):
                malformed = "authorization header name"
                break
            value = _authorization_header_value(value)
            if value is _MALFORMED:
                is_entry_code = (
                    name.decode("ascii").lower() if isinstance(name, bytes) else name.lower()
                ) == "x-entry-auth-code"
                malformed = "entry code" if is_entry_code else "authorization token"
                break
            request_headers[name] = value

        if malformed:
            # Error trackers record local variables, so hold no credential here.
            del auth_headers, request_headers, name, value
            raise AuthorizationError(
                f"Malformed {malformed}: it contains a line break or another character "
                "that a header cannot carry"
            )
        return request_headers

    def _get_base_url(self) -> str:
        """Get the base URL for API requests."""
        entry_point_prefix = f"{self.entry_point}." if self.entry_point else ""
        return f"https://{entry_point_prefix}entry.on.kitchen"

    def _prepare_body(
        self,
        body: Any,
        use_kitchen_billing: bool = False,
        llm_override: str = None,
        api_key_override: Dict[str, Dict[str, str]] = None,
        thinking_override: ThinkingLevel = None,
    ) -> str:
        """Prepare a request body and apply optional Kitchen overrides."""
        body_obj = json.loads(body) if isinstance(body, str) else json.loads(json.dumps(body))

        has_override = (
            use_kitchen_billing
            or llm_override
            or (thinking_override is not None and str(thinking_override).strip() != "")
            or (api_key_override and isinstance(api_key_override, dict))
        )
        # An override can only be added to an object: the given data would be lost.
        if has_override and body_obj is not None and not isinstance(body_obj, dict):
            raise ValueError(
                "The body must be an object to take an override, not a list, a text or a number"
            )

        if use_kitchen_billing:
            if isinstance(body_obj, dict):
                body_obj = {**body_obj, "KITCHEN_BILLING_OVERRIDE": True}
            else:
                body_obj = {"KITCHEN_BILLING_OVERRIDE": True}

        if llm_override:
            existing_model_overrides = {}
            if isinstance(body_obj, dict) and isinstance(
                body_obj.get("KITCHEN_MODELS_OVERRIDE"), dict
            ):
                existing_model_overrides = body_obj["KITCHEN_MODELS_OVERRIDE"]

            if isinstance(body_obj, dict):
                body_obj = {
                    **body_obj,
                    "KITCHEN_MODELS_OVERRIDE": {
                        **existing_model_overrides,
                        "models__llm_override": llm_override,
                    },
                }
            else:
                body_obj = {"KITCHEN_MODELS_OVERRIDE": {"models__llm_override": llm_override}}

        if thinking_override is not None and str(thinking_override).strip() != "":
            normalized_thinking = str(thinking_override).strip().lower()
            if normalized_thinking not in _THINKING_LEVELS:
                raise ValueError(
                    "Invalid thinking_override. Expected one of: "
                    + ", ".join(("off", "low", "medium", "high", "xhigh", "max"))
                )
            if isinstance(body_obj, dict):
                body_obj = {**body_obj, "KITCHEN_THINKING_OVERRIDE": normalized_thinking}
            else:
                body_obj = {"KITCHEN_THINKING_OVERRIDE": normalized_thinking}

        if api_key_override and isinstance(api_key_override, dict) and len(api_key_override) > 0:
            if isinstance(body_obj, dict):
                body_obj = {**body_obj, "KITCHEN_APIKEYS_OVERRIDE": api_key_override}
            else:
                body_obj = {"KITCHEN_APIKEYS_OVERRIDE": api_key_override}

        return json.dumps(body_obj)

    @staticmethod
    def _parse_stream_event(value: Any) -> Optional[Dict[str, Any]]:
        """Parse a stream event, including twice-JSON-encoded payloads."""
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            return parsed if isinstance(parsed, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    @staticmethod
    def _is_final_payload_ref(value: Any) -> bool:
        return isinstance(value, dict) and (
            ("bucket" in value and "key" in value) or "url" in value
        )

    @staticmethod
    def _payload_has_run_id(value: Any) -> bool:
        if isinstance(value, str):
            value = KitchenClient._parse_stream_event(value)
        if not isinstance(value, dict):
            return False
        if value.get("runId") or value.get("run_id"):
            return True
        for key in ("data", "body", "response", "error"):
            nested = value.get(key)
            if isinstance(nested, (dict, str)) and KitchenClient._payload_has_run_id(nested):
                return True
        return False

    @staticmethod
    def _is_authorization_expired_payload(value: Any) -> bool:
        """Match only the Runner's explicit expired/invalid authorization payload."""
        if isinstance(value, str):
            if value == _AUTHORIZATION_EXPIRED_MESSAGE:
                return True
            parsed = KitchenClient._parse_stream_event(value)
            if parsed is None:
                return False
            value = parsed
        if not isinstance(value, dict):
            return False

        for key in ("error", "message", "error_message", "error_description"):
            if value.get(key) == _AUTHORIZATION_EXPIRED_MESSAGE:
                return True
        for key in ("data", "body", "response", "error"):
            nested = value.get(key)
            if isinstance(nested, (dict, str)) and KitchenClient._is_authorization_expired_payload(
                nested
            ):
                return True
        return False

    def _response_json(self, response: Any) -> Any:
        try:
            with _raising_timeouts():
                return response.json()
        except requests.Timeout:
            raise
        except Exception:
            return None

    def _should_retry_authorization_response(self, response: Any) -> bool:
        if not self.authorization.can_refresh:
            return False
        status_code = getattr(response, "status_code", None)
        if status_code == 401:
            payload = self._response_json(response)
            return not self._payload_has_run_id(payload)
        # Never call response.json() on a successful streaming response: doing
        # so would consume the live body before the event parser sees it.
        if status_code == 200:
            return False

        payload = self._response_json(response)
        return self._is_authorization_expired_payload(payload) and not self._payload_has_run_id(
            payload
        )

    def _should_retry_authorization_event(self, event: Dict[str, Any], response_status: int) -> bool:
        if not self.authorization.can_refresh:
            return False
        if self._payload_has_run_id(event):
            return False

        status_code = event.get("statusCode", response_status)
        if status_code not in (400, 401):
            return False
        return self._is_authorization_expired_payload(event) or self._is_authorization_expired_payload(
            event.get("data")
        )

    @staticmethod
    def _close_response(response: Any) -> None:
        close = getattr(response, "close", None)
        if callable(close):
            close()

    def _post(
        self,
        url: str,
        body: str,
        headers: Optional[Dict[str, str]] = None,
        stream: bool = False,
        force_refresh: bool = False,
        retry_auth: bool = True,
        timeout: Optional[Timeout] = None,
    ) -> Any:
        """POST with one bounded bearer-auth recovery attempt.

        All arguments after ``url`` are named deliberately.  This keeps the
        Python transport from reintroducing the duplicate positional-URL bug
        that previously made ``requests.post(url, url, data=...)`` invalid.
        """
        # A stream-level recovery already consumed the one allowed replay;
        # the forced request must not open a second retry budget of its own.
        max_attempts = 1 if force_refresh or not retry_auth else 2
        for attempt in range(max_attempts):
            request_kwargs = {
                "data": body,
                "headers": self._get_headers(
                    headers, force_refresh=force_refresh or attempt == 1
                ),
                "allow_redirects": False,
                "hooks": {"response": _refuse_redirect},
            }
            if stream:
                request_kwargs["stream"] = True

            response = _send(requests.post, url, timeout, **request_kwargs)
            if (
                retry_auth
                and not force_refresh
                and attempt == 0
                and self._should_retry_authorization_response(response)
            ):
                self._close_response(response)
                continue
            return response

        # The loop always returns; keep a defensive error for type checkers.
        raise RuntimeError("unreachable authorization retry state")

    def _fetch_final_payload(
        self, ref: Dict[str, Any], timeout: Optional[Timeout] = None
    ) -> Dict[str, Any]:
        url = ref.get("url")
        if not url:
            raise ValueError("Final payload reference does not include a URL")

        safe_url = _redact_url(url)
        location = f" from {safe_url}" if safe_url else ""
        failure_cls: Optional[type] = None
        failure_message: Optional[str] = None
        response = None

        # Signed final-payload URLs carry their own authorization and must not
        # receive Kitchen credentials. Errors are re-raised outside the except
        # block with no request/response attached so signed query parameters
        # never leak via str(), repr(), __cause__, __context__, or attributes.
        try:
            response = _send(requests.get, url, timeout, stream=True)
            response.raise_for_status()
            status_code = getattr(response, "status_code", None)
            if isinstance(status_code, int) and 300 <= status_code < 400:
                failure_cls = requests.HTTPError
                failure_message = (
                    f"Could not fetch the run result (status {status_code}){location}"
                )
            else:
                try:
                    with _raising_timeouts():
                        return response.json()
                except ValueError:
                    failure_cls = ValueError
                    failure_message = (
                        f"Could not fetch the run result{location}: invalid JSON response"
                    )
        except requests.HTTPError as error:
            status_code = getattr(response, "status_code", None)
            if status_code is None:
                status_code = getattr(getattr(error, "response", None), "status_code", None)
            failure_cls = requests.HTTPError
            if status_code is not None:
                failure_message = (
                    f"Could not fetch the run result (status {status_code}){location}"
                )
            else:
                failure_message = f"Could not fetch the run result{location}"
        except requests.ReadTimeout:
            failure_cls = requests.ReadTimeout
            failure_message = f"Could not fetch the run result{location}: request timed out"
        except requests.ConnectTimeout:
            failure_cls = requests.ConnectTimeout
            failure_message = f"Could not fetch the run result{location}: request timed out"
        except requests.Timeout:
            failure_cls = requests.Timeout
            failure_message = f"Could not fetch the run result{location}: request timed out"
        except requests.exceptions.SSLError:
            failure_cls = requests.exceptions.SSLError
            failure_message = f"Could not fetch the run result{location}: TLS/SSL error"
        except requests.exceptions.ProxyError:
            failure_cls = requests.exceptions.ProxyError
            failure_message = (
                f"Could not fetch the run result{location}: proxy connection failed"
            )
        except requests.ConnectionError:
            failure_cls = requests.ConnectionError
            failure_message = f"Could not fetch the run result{location}: connection failed"
        except requests.RequestException as error:
            failure_cls = (
                type(error)
                if type(error) in _REWRITABLE_REQUEST_EXCEPTIONS
                else requests.RequestException
            )
            failure_message = f"Could not fetch the run result{location}: request failed"
        except (UnicodeError, ValueError):
            failure_cls = requests.RequestException
            failure_message = f"Could not fetch the run result{location}: request failed"
        finally:
            self._close_response(response)
            response = None

        if failure_cls is not None and failure_message is not None:
            del url, ref, response
            raise failure_cls(failure_message)

        raise RuntimeError("unreachable final payload fetch state")

    def _hydrate_terminal_event(
        self, event: Dict[str, Any], timeout: Optional[Timeout] = None
    ) -> Dict[str, Any]:
        if event.get("type") not in ("end", "error"):
            return event

        data = event.get("data")
        if isinstance(data, str):
            parsed_data = self._parse_stream_event(data)
            if parsed_data is not None:
                data = parsed_data
                event = {**event, "data": data}

        if not isinstance(data, dict):
            return event

        has_inline_error = data.get("error") not in (None, "", "null")
        has_inline_payload = "result" in data or has_inline_error or "exitBlock" in data
        ref = data.get("finalPayloadRef")
        if has_inline_payload or not self._is_final_payload_ref(ref):
            return event

        return {**event, "data": self._fetch_final_payload(ref, timeout)}

    def sync(
        self,
        recipe_id: str,
        entry_id: str,
        body: Any,
        use_kitchen_billing: bool = False,
        llm_override: str = None,
        api_key_override: Dict[str, Dict[str, str]] = None,
        headers: Dict[str, str] = None,
        thinking_override: ThinkingLevel = None,
        timeout: Optional[Timeout] = None,
    ) -> Dict[str, Any]:
        """Execute a recipe synchronously.

        ``timeout`` is seconds, or a ``(connect, read)`` pair, as in requests;
        running out of it raises ``requests.exceptions.Timeout``. Without it
        there is no limit.
        """
        base_url = self._get_base_url()
        stringified_body = self._prepare_body(
            body,
            use_kitchen_billing,
            llm_override,
            api_key_override,
            thinking_override,
        )
        url = f"{base_url}/{recipe_id}/{entry_id}/sync"
        response = self._post(url, stringified_body, headers=headers, timeout=timeout)

        try:
            result = response.json()
            if response.status_code != 200:
                if isinstance(result, dict):
                    result = dict(result)
                    result["_statusCode"] = response.status_code
                    return result
                return {"result": result, "_statusCode": response.status_code}
            return result
        except Exception:
            response.raise_for_status()
            return {
                "status": "error",
                "error": f"The server answered with status {response.status_code} "
                "but without a usable JSON answer",
                "_statusCode": response.status_code,
            }

    def run_with_tools(
        self,
        recipe_id: str,
        entry_id: str,
        body: Any,
        tools: List[Dict[str, Any]],
        handlers: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Any]],
        use_kitchen_billing: bool = False,
        llm_override: str = None,
        api_key_override: Dict[str, Dict[str, str]] = None,
        headers: Dict[str, str] = None,
        max_tool_iterations: int = 5,
        on_tool_call: Callable[[Dict[str, Any]], Any] = None,
        on_tool_result: Callable[[Dict[str, Any]], Any] = None,
        thinking_override: ThinkingLevel = None,
        timeout: Optional[Timeout] = None,
    ) -> Dict[str, Any]:
        """Execute a recipe and automatically satisfy external LLM tool calls.

        ``timeout`` applies to each request, as in :meth:`sync`.
        """
        current_body = with_tools(body, tools)
        last_response = None
        # Only when given, so that a sync() overridden without it still works.
        limit = {} if timeout is None else {"timeout": timeout}

        for iteration in range(max_tool_iterations):
            # sync() acquires the current authorization immediately before each
            # iteration, including every continuation request.
            response = self.sync(
                recipe_id=recipe_id,
                entry_id=entry_id,
                body=current_body,
                use_kitchen_billing=use_kitchen_billing,
                llm_override=llm_override,
                api_key_override=api_key_override,
                headers=headers,
                thinking_override=thinking_override,
                **limit,
            )
            last_response = response

            request = get_tool_call_request(response)
            if not request:
                return response
            # No request would carry the results of the last round.
            if iteration == max_tool_iterations - 1:
                break

            tool_results = []
            for tool_call in request.get("tool_calls", []):
                if on_tool_call:
                    on_tool_call(tool_call)

                name = tool_call.get("name")
                handler = handlers.get(name)
                if handler is None:
                    tool_result = create_tool_error(
                        tool_call_id=tool_call.get("id"),
                        name=name,
                        message=f"No handler registered for tool '{name}'",
                        code="HANDLER_NOT_FOUND",
                    )
                else:
                    try:
                        output = handler(tool_call.get("arguments", {}), tool_call)
                        # Fails here, as this call's error, for a result that cannot be sent.
                        # NaN and Infinity are not JSON, though dumps writes them by default.
                        json.dumps(output, allow_nan=False)
                        tool_result = create_tool_result(
                            tool_call_id=tool_call.get("id"), name=name, output=output
                        )
                    except Exception as exc:
                        tool_result = create_tool_error(
                            tool_call_id=tool_call.get("id"),
                            name=name,
                            message=str(exc),
                            code="HANDLER_ERROR",
                        )

                if on_tool_result:
                    on_tool_result(tool_result)
                tool_results.append(tool_result)

            current_body = with_tool_results(body, tool_results, request["continuation"])

        result = dict(last_response or {})
        result["status"] = "error"
        result["error"] = f"Maximum tool iterations reached ({max_tool_iterations})"
        return result

    @staticmethod
    def _split_stream_values(texts: Iterable[str]) -> Iterator[str]:
        """Split streamed text into complete JSON objects and JSON strings.

        Handles SSE "data:" lines and raw concatenated JSON. Inside a JSON
        string, "data:" is ordinary content. Comments and other SSE fields are
        skipped. State is kept across texts, so the result does not depend on
        where chunks are split.
        """
        value = ""  # the JSON value being read
        depth = 0
        in_string = False
        escaped = False
        matched = 0  # characters of "data:" seen outside a string
        pending = ""  # text seen between values
        skip_line = False

        for text in texts:
            for char in text:
                newline = char in "\r\n"
                if value:
                    value += char
                    if in_string:
                        # A JSON string cannot hold a raw newline: the value is broken.
                        if newline:
                            value = ""
                        elif escaped:
                            escaped = False
                        elif char == "\\":
                            escaped = True
                        elif char == '"':
                            in_string = False
                    else:
                        if char == '"':
                            in_string = True
                        elif char == "{":
                            depth += 1
                        elif char == "}":
                            depth -= 1
                        # Valid JSON has no bare "data:", so this is the next field
                        # and the unfinished value will never close.
                        matched = matched + 1 if char == "data:"[matched] else int(char == "d")
                        if matched == 5:
                            value = ""
                    if value and not in_string and depth == 0:
                        yield value
                        value = ""
                elif skip_line:
                    skip_line = not newline
                elif newline:
                    pending = ""
                elif char == "{" or (char == '"' and not pending):
                    value = char
                    depth = 1 if char == "{" else 0
                    in_string = char == '"'
                    escaped = False
                    matched = 0
                    pending = ""
                elif pending or not char.isspace():
                    pending += char
                    if char == ":" and _SSE_FIELD.fullmatch(pending):
                        skip_line = pending != "data:"
                        pending = ""

    def _iter_response_events(self, response: Any) -> Iterator[Dict[str, Any]]:
        """Parse SSE and concatenated JSON response chunks into events."""
        for value in self._split_stream_values(_text(response)):
            event = self._parse_stream_event(value)
            if event:
                yield event

    def stream(
        self,
        recipe_id: str,
        entry_id: str,
        body: Any,
        use_kitchen_billing: bool = False,
        llm_override: str = None,
        api_key_override: Dict[str, Dict[str, str]] = None,
        headers: Dict[str, str] = None,
        thinking_override: ThinkingLevel = None,
        timeout: Optional[Timeout] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Execute a recipe with streaming responses.

        ``timeout`` applies to each request, as in :meth:`sync`; its read limit
        is the longest silence, not the duration of the stream.
        """
        base_url = self._get_base_url()
        stringified_body = self._prepare_body(
            body,
            use_kitchen_billing,
            llm_override,
            api_key_override,
            thinking_override,
        )
        url = f"{base_url}/{recipe_id}/{entry_id}/stream"

        for attempt in range(2):
            response = self._post(
                url,
                stringified_body,
                headers=headers,
                stream=True,
                force_refresh=attempt == 1,
                retry_auth=False,
                timeout=timeout,
            )
            retry_before_event = False
            yielded_event = False
            try:
                if attempt == 0 and self._should_retry_authorization_response(response):
                    retry_before_event = True
                else:
                    response.raise_for_status()
                if retry_before_event:
                    continue
                for event in self._iter_response_events(response):
                    if (
                        attempt == 0
                        and not yielded_event
                        and self._should_retry_authorization_event(
                            event, getattr(response, "status_code", 200)
                        )
                    ):
                        retry_before_event = True
                        break

                    yielded_event = True
                    yield self._hydrate_terminal_event(event, timeout)
            finally:
                self._close_response(response)

            if retry_before_event:
                continue
            return

    def stream_raw(
        self,
        recipe_id: str,
        entry_id: str,
        body: Any,
        thinking_override: ThinkingLevel = None,
        timeout: Optional[Timeout] = None,
    ) -> Iterator[str]:
        """Execute a recipe with streaming responses, yielding raw JSON strings.

        ``timeout`` works as in :meth:`stream`.
        """
        base_url = self._get_base_url()
        stringified_body = self._prepare_body(body, thinking_override=thinking_override)
        url = f"{base_url}/{recipe_id}/{entry_id}/stream"

        for attempt in range(2):
            response = self._post(
                url,
                stringified_body,
                stream=True,
                force_refresh=attempt == 1,
                retry_auth=False,
                timeout=timeout,
            )
            retry_before_event = False
            yielded_event = False
            try:
                if attempt == 0 and self._should_retry_authorization_response(response):
                    retry_before_event = True
                else:
                    response.raise_for_status()
                if retry_before_event:
                    continue
                for line in _lines(_text(response, "replace")):
                    if not line:
                        continue
                    line = line.strip()
                    if line.startswith("data: "):
                        line = line[6:]
                    if not line:
                        continue

                    parsed = self._parse_stream_event(line)
                    if (
                        attempt == 0
                        and not yielded_event
                        and parsed is not None
                        and self._should_retry_authorization_event(
                            parsed, getattr(response, "status_code", 200)
                        )
                    ):
                        retry_before_event = True
                        break

                    yielded_event = True
                    yield line
            finally:
                self._close_response(response)

            if retry_before_event:
                continue
            return

    @staticmethod
    def apply_delta(original: str, delta: List[List[Any]]) -> str:
        """Apply the operations of one ``delta`` event to the text so far.

        Delta events rebuild an output as JSON text: a string keeps its quotes
        and escapes. Start from ``""``, apply each event's ``data`` in order for
        its socket, and call ``json.loads`` on the finished text. Inserted text
        is added exactly as given.

        Args:
            original: The text rebuilt so far.
            delta: Operations ``["i", position, text]``, ``["d", position]`` or
                ``["d", position, length]``. Positions refer to ``original``.
                A replacement is a delete and an insert.

        Returns:
            The new text.
        """
        result = original if isinstance(original, str) else "".join(original)
        offset = 0

        def index(position: int) -> int:
            # A negative position counts from the end.
            return position if position >= 0 else max(len(result) + position, 0)

        for operation in delta:
            op_type = operation[0]
            if op_type == "d":
                start = index(operation[1] + offset)
                length = operation[2] if len(operation) == 3 else 1
                result = result[:start] + result[start + max(length, 0) :]
                offset -= length
            elif op_type == "i":
                start = index(operation[1] + offset)
                text = operation[2]
                inserted = text if isinstance(text, str) else "".join(text)
                result = "".join((result[:start], inserted, result[start:]))
                offset += len(text)

        return result
