# Entry on Kitchen Python Library
[![PyPI - Downloads](https://img.shields.io/pypi/dm/entry-on-kitchen)](https://pypi.org/project/entry-on-kitchen/)
[![PyPI - Version](https://img.shields.io/pypi/v/entry-on-kitchen)](https://pypi.org/project/entry-on-kitchen/)

Official Python module for executing recipes on the Entry on Kitchen API. Supports both synchronous execution and real-time HTTP streaming.

## Installation

```bash
pip install entry-on-kitchen
```

## Quick Start

```python
from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

# Initialize the client with a static entry code
client = KitchenClient(
    authorization=EntryCodeAuthorization("your-auth-code-here"),
    entry_point="beta"  # Optional: use "" for production
)

# Synchronous execution
result = client.sync(
    recipe_id="your-recipe-id",
    entry_id="your-entry-id",
    body={"message": "Hello, Kitchen!"}
)

print(result)
```

## KitchenClient Class

The `KitchenClient` class provides a simple interface for executing recipes.

### Constructor

```python
KitchenClient(authorization, entry_point="entry")
```

**Parameters:**
- `authorization` (required): An `EntryCodeAuthorization` or `BearerAuthorization` capability
- `entry_point` (str, optional): Entry point environment (e.g., "beta" for beta). Defaults to `"entry"`

**Raises:**
- `ValueError`: If authorization is not provided or a credential is empty
- `TypeError`: If `authorization` is not an authorization capability

### Authorization capabilities

`KitchenClient` stores an authorization capability instead of a bearer token.
Use `EntryCodeAuthorization` for a static entry code:

```python
from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

client = KitchenClient(
    authorization=EntryCodeAuthorization("your-entry-code"),
)
```

For a browser or service session that can refresh, use
`BearerAuthorization`. Its callback is called synchronously immediately
before every authenticated request and receives `force_refresh=True` only for
the client's single bounded recovery attempt. The callback's return value is
used as the raw `Authorization` header value; include `Bearer ` yourself when
your API expects that scheme.

Spaces, tabs and line breaks around an entry code or token are trimmed. A value
that still holds a character a header cannot carry raises `AuthorizationError`
before the request is sent.

```python
from entry_on_kitchen import BearerAuthorization, KitchenClient

def get_token(force_refresh):
    # Call the owning auth client here; do not cache the returned token in
    # KitchenClient or in a long-lived request closure.
    return auth_client.get_token(force_refresh=force_refresh)

client = KitchenClient(authorization=BearerAuthorization(get_token))
```

Bearer requests are retried at most once after HTTP 401 or the Runner's exact
`Authorization expired or invalid` response, provided no run identity or
stream event has been emitted. Generic 403 responses and static entry-code
requests are never retried.

No request that carries a code or token follows a redirect: a 3xx answer raises
`requests.HTTPError`.

### Methods

#### `sync(recipe_id, entry_id, body, use_kitchen_billing=False, llm_override=None, api_key_override=None, headers=None, thinking_override=None, timeout=None)`

Execute a recipe synchronously and wait for the complete result.

**Parameters:**
- `recipe_id` (str): The ID of the pipeline/recipe
- `entry_id` (str): The ID of the entry block
- `body` (dict or str): Request body data
- `use_kitchen_billing` (bool, optional): Enable Kitchen billing
- `llm_override` (str, optional): Override the LLM model (e.g., "gpt-4", "claude-3")
- `api_key_override` (dict, optional): Override API keys for external services
- `thinking_override` (str, optional): Standardized runtime thinking level: `off`, `low`, `medium`, `high`, `xhigh`, or `max`
- `timeout` (float or tuple, optional): See [Timeouts](#timeouts)

With any of the four overrides, a `body` that is neither a dict nor `None`,
given as it is or as JSON text, raises `ValueError` before anything is sent.

**Returns:**
Dictionary containing:
- `runId`: The execution run ID
- `status`: Execution status ("finished", "error", etc.)
- `result`: The execution result (if successful)
- `error`: Error message (if failed)
- `exitBlock`: Exit block information

An answer that is empty or not JSON gives `status` `"error"` with `error` and
`_statusCode`, or raises `requests.HTTPError` if its status is an error.

`run_with_tools` does not run the tools asked for in the last round that
`max_tool_iterations` allows, since no request would carry their results.

**Example:**
```python
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={
        "message": "Hello!",
        "provider": "google_genai",
        "model": "gemini-2.5-flash"
    }
)

if result["status"] == "finished":
    print("Success:", result["result"])
else:
    print("Error:", result["error"])
```

#### `stream(recipe_id, entry_id, body, use_kitchen_billing=False, llm_override=None, api_key_override=None, headers=None, thinking_override=None, timeout=None)`

Execute a recipe with real-time streaming. Yields events as they arrive.

**Parameters:**
- `recipe_id` (str): The ID of the pipeline/recipe
- `entry_id` (str): The ID of the entry block
- `body` (dict or str): Request body data
- `use_kitchen_billing` (bool, optional): Enable Kitchen billing
- `llm_override` (str, optional): Override the LLM model (e.g., "gpt-4", "claude-3")
- `api_key_override` (dict, optional): Override API keys for external services
- `thinking_override` (str, optional): Standardized runtime thinking level: `off`, `low`, `medium`, `high`, `xhigh`, or `max`
- `timeout` (float or tuple, optional): See [Timeouts](#timeouts)

**Yields:**
Dictionary objects representing stream events with keys:
- `runId`: The execution run ID
- `type`: Event type (see types below)
- `time`: Timestamp of the event
- `data`: Event-specific data
- `socket`: Socket ID (for "result" and "delta" events)
- `statusCode`: HTTP status code

**Event Types:**
- `"progress"`: Execution progress updates
- `"result"`: Output data from blocks
- `"delta"`: Incremental content updates (for streaming LLM responses)
- `"info"`: Informational messages
- `"end"`: Final event of a run, successful or not
- `"error"`: The run failed
- `"cancel"`: The run was cancelled

A run failed when the event's `type` is `"error"`, or it is an `"end"` whose
`statusCode` is not 200. The reason is `data["error"]`; if `data` is plain text
or has no `error` field, show `data` itself. Stop reading at the first failed
event: another may follow. An HTTP error status instead of a stream raises
`requests.HTTPError` before any event.

The `data` of a `"delta"` event is a list of operations, not text. Pass it to
`apply_delta` to rebuild the output of that socket. See
[Streaming LLM Responses](#streaming-llm-responses).

By default, outputs arrive as `"delta"` events. `"progress"` and `"result"`
events are only sent when the request asks for them, which this SDK does not do
by default.

**Example:**
```python
for event in client.stream(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Hello!"}
):
    event_type = event["type"]

    if event_type == "progress":
        # Only sent when the request asks for progress events
        data = event["data"]
        print(f"Progress: {data['blockPosition']}/{data['blocksToExitBlock']}")

    elif event_type == "result":
        # Only sent when the request asks for result events
        socket = event["socket"]
        data = event["data"]
        print(f"Result from {socket}: {data}")

    elif event_type == "delta":
        socket = event["socket"]
        delta = event["data"]
        print(f"Delta update for {socket}: {delta}")

    elif event_type == "error" or (event_type == "end" and event.get("statusCode", 200) != 200):
        data = event["data"]
        reason = (data.get("error") or data) if isinstance(data, dict) else data
        print(f"Failed: {reason}")
        break

    elif event_type == "end":
        print("Complete!")
        print(f"Final result: {event['data']}")
```

#### `stream_raw(recipe_id, entry_id, body, thinking_override=None, timeout=None)`

Execute a recipe with streaming, yielding raw JSON strings. Useful for custom parsing.

**Example:**
```python
for raw_json in client.stream_raw(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Hello!"},
    thinking_override="high",
):
    print(raw_json)
```

#### `apply_delta(original, delta)`

Apply the operations of one `"delta"` event to the text rebuilt so far, and
return the new text. The text is JSON: a string keeps its quotes and escapes.
Start from `""`, keep one text per socket, and call `json.loads` on the finished
text.

```python
import json

from entry_on_kitchen import KitchenClient

text = KitchenClient.apply_delta("", [["i", 0, '"He"']])
text = KitchenClient.apply_delta(text, [["i", 3, "llo"]])

print(text)              # "Hello"  (with the quotes)
print(json.loads(text))  # Hello
```

### Timeouts

`sync`, `run_with_tools`, `stream` and `stream_raw` take a `timeout`: seconds,
or a `(connect, read)` pair, with the meaning `requests` gives it. It applies to
every request the call makes. A single number sets both limits. There is a limit
only when you set one: without `timeout`, or with `None` in a pair, `requests`
waits as long as it takes.

The read limit is the longest silence, not the whole duration. Set it longer
than the longest wait between two events or, with `sync`, than the whole run.
The connect limit also covers sending the request, so allow for large inputs on
a slow line.

```python
import requests

try:
    result = client.sync(
        recipe_id="recipe-123",
        entry_id="entry-456",
        body={"message": "Hello!"},
        timeout=(10, 600),
    )
except requests.exceptions.Timeout:
    print("Gave up waiting")
```

Giving up ends the waiting, not the run on the server.

## Complete Examples

### Synchronous Execution

```python
from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

client = KitchenClient(
    authorization=EntryCodeAuthorization("your-auth-code"),
    entry_point="beta",
)

result = client.sync(
    recipe_id="my-recipe",
    entry_id="my-entry",
    body={"input": "value"}
)

print(f"Run ID: {result['runId']}")
print(f"Status: {result['status']}")
print(f"Result: {result.get('result')}")
```

### Streaming with Progress Tracking

By default, outputs arrive as `"delta"` events, which this example rebuilds into
one value for each socket. `"progress"` and `"result"` events are only sent when
the request asks for them, which this SDK does not do by default. The example
works with and without them.

```python
import json

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"))

texts = {}  # JSON text rebuilt so far, by socket
result_buffer = {}  # finished values, by socket

for event in client.stream(
    recipe_id="my-recipe",
    entry_id="my-entry",
    body={"input": "value"}
):
    if event["type"] == "progress":
        # Show progress
        block = event["data"]["blockPosition"]
        total = event["data"]["blocksToExitBlock"]
        print(f"\rProgress: {block}/{total} blocks", end="", flush=True)

    elif event["type"] == "delta":
        socket = event["socket"]
        texts[socket] = client.apply_delta(texts.get(socket, ""), event["data"])

    elif event["type"] == "result":
        # Store results
        socket = event["socket"]
        result_buffer[socket] = event["data"]
        print(f"\nReceived result from {socket}")

    elif event["type"] == "error" or (event["type"] == "end" and event.get("statusCode", 200) != 200):
        data = event["data"]
        reason = (data.get("error") or data) if isinstance(data, dict) else data
        print(f"\nExecution failed: {reason}")
        break

    elif event["type"] == "end":
        for socket, text in texts.items():
            if text:
                result_buffer[socket] = json.loads(text)
        print("\nExecution complete!")
        print(f"Final result: {event['data']}")

print("\nAll results:", result_buffer)
```

### Streaming LLM Responses

```python
import json

from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"))

texts = {}  # JSON text rebuilt so far, by socket
printed = {}  # text already printed, by socket
responses = {}  # finished values, by socket
current = None  # socket printed last

for event in client.stream(
    recipe_id="llm-recipe",
    entry_id="llm-entry",
    body={"prompt": "Tell me a story"}
):
    if event["type"] == "delta":
        socket = event["socket"]
        texts[socket] = client.apply_delta(texts.get(socket, ""), event["data"])

        # Print text as it arrives. Skip while the JSON is not complete.
        try:
            value = json.loads(texts[socket])
        except json.JSONDecodeError:
            continue
        if isinstance(value, str) and value != printed.get(socket, ""):
            shown = printed.get(socket, "")
            rewritten = not value.startswith(shown)
            if rewritten:  # Earlier text changed: print it again from the start
                shown = ""
            # Name the socket when the output moves to another one
            if current not in (None, socket) or (rewritten and len(printed) > 1):
                print(f"\n[{socket}]")
            elif rewritten:
                print()
            print(value[len(shown):], end="", flush=True)
            printed[socket] = value
            current = socket

    elif event["type"] == "error" or (event["type"] == "end" and event.get("statusCode", 200) != 200):
        data = event["data"]
        reason = (data.get("error") or data) if isinstance(data, dict) else data
        print(f"\n\nFailed: {reason}")
        break

    elif event["type"] == "end":
        responses = {socket: json.loads(text) for socket, text in texts.items() if text}
        print("\n\nComplete!")
```

## Environment Configuration

### Production
```python
client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"), entry_point="")
# Uses: https://entry.on.kitchen
```

### Beta
```python
client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"), entry_point="beta")
# Uses: https://beta.entry.on.kitchen
```

### Custom Entry Point
```python
client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"), entry_point="custom")
# Uses: https://custom.entry.on.kitchen
```

## Optional Features

### Kitchen Billing

Enable Kitchen billing for your recipe execution:

```python
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Hello!"},
    use_kitchen_billing=True
)
```

### LLM Model Override

Override the LLM model used in your recipe:

```python
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Write a poem"},
    llm_override="gpt-4"
)

# Or with streaming
for event in client.stream(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Write a poem"},
    llm_override="claude-3"
):
    # Handle events
    pass
```

### Thinking Override

Set a standardized runtime thinking level for the selected model. Omit
`thinking_override` to use the recipe/Chef default; `auto` is not sent as a
runtime override.

```python
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Solve this carefully"},
    thinking_override="high",
)
```

### Combining Options

You can use both options together:

```python
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body={"message": "Hello!"},
    use_kitchen_billing=True,
    llm_override="gpt-4"
)
```

## Requirements

- Python 3.8 or higher
- `requests` library

## Error Handling

```python
from entry_on_kitchen import EntryCodeAuthorization, KitchenClient
import requests

client = KitchenClient(authorization=EntryCodeAuthorization("your-auth-code"))

try:
    result = client.sync(
        recipe_id="recipe-123",
        entry_id="entry-456",
        body={"input": "value"}
    )
except requests.HTTPError as e:
    print(f"HTTP Error: {e}")
except ValueError as e:
    print(f"Value Error: {e}")
except Exception as e:
    print(f"Unexpected error: {e}")
```

## Migration from v0.x

Version 0.4.0 is a breaking change from 0.3.x: pass an explicit authorization
capability instead of `auth_code`. Here's how to migrate:

### Old API (v0.x)
```python
from entry_on_kitchen.Kitchen import EntryBlock

entry = EntryBlock(
    pipelineId="recipe-123",
    entryBlockId="entry-456",
    entryAuthCode="your-auth-code",
    entryPoint="beta"
)

# Synchronous
result = entry.runSync(input_data)

# Asynchronous with polling
result = await entry.runAsync(input_data)
```

### New API (v0.4.0)
```python
from entry_on_kitchen import EntryCodeAuthorization, KitchenClient

client = KitchenClient(
    authorization=EntryCodeAuthorization("your-auth-code"),
    entry_point="beta",
)

# Synchronous
result = client.sync(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body=input_data
)

# Streaming (replaces async/polling)
for event in client.stream(
    recipe_id="recipe-123",
    entry_id="entry-456",
    body=input_data
):
    handle_event(event)
```

## License

Copyright © Endevre Technologies

## Support

For issues and questions, contact: contact@endevre.com
