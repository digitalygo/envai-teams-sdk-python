"""The 93 shared operation ids, their auth classes and the three no-wire stubs.

The shared inventory ``fixtures/parity/operations.json`` is the frozen evidence
inventory at server commit ``942e61b745914617d2c146ace2a4b311850729f7``. The
per-operation wire assertions live in ``test_http.py``; this module checks the
identity, auth and callable crosswalk and proves the stubs send nothing through a
real loopback transport.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from envai import AsyncEnvaiClient, EnvaiClient
from envai._schema import OPERATIONS
from envai.errors import UnsupportedOperationError

SHARED = Path(__file__).parent / "fixtures/parity/operations.json"
SHARED_SHA256 = "0124990525820cb4c4e0c168d7555ea83549c7f68cea8384c61b1d7ebcde532d"
SERVER_PIN = "942e61b745914617d2c146ace2a4b311850729f7"
STREAMS = ("streamChatEvents", "streamChatEventsLegacy")
STUBS = ("createApiKey", "listApiKeys", "deleteApiKey")


def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def shared_inventory() -> dict[str, Any]:
    raw = SHARED.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == SHARED_SHA256
    return json.loads(raw)


class _Recorder(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args: Any) -> None:
        return

    def _answer(self) -> None:
        self.server.seen.append(f"{self.command} {self.path}")  # type: ignore[attr-defined]
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _answer


class _Loopback:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        self.server.seen = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_shared_inventory_is_frozen_and_complete():
    inventory = shared_inventory()
    assert inventory["server"]["pin"] == SERVER_PIN
    operations = inventory["operations"]
    assert len(operations) == 93
    assert inventory["summary"]["by_auth_class"] == {
        "project_api_key": 84,
        "public": 3,
        "session_only_no_wire_stub": 3,
        "local_environment_only": 1,
        "signed_url": 1,
        "provider_callback": 1,
    }
    assert inventory["summary"]["no_wire_stubs"] == list(STUBS)


def test_every_shared_id_matches_the_sdk_inventory():
    operations = shared_inventory()["operations"]
    assert {entry["id"] for entry in operations} == set(OPERATIONS) - {'recoverProtectedContext'}
    for entry in operations:
        operation = OPERATIONS[entry["id"]]
        assert operation["method"] == entry["method"], entry["id"]
        assert operation["path"] == entry["path"], entry["id"]
        # The SDK sends its bearer only where the contract declares SDK security:
        # the project API key surface and the three session-only stubs.
        authenticated = entry["auth"]["class"] in ("project_api_key", "session_only_no_wire_stub")
        assert operation["auth"] is authenticated, entry["id"]
        assert entry["wire"] is (entry["id"] not in STUBS), entry["id"]


def test_every_shared_id_has_a_public_callable():
    operations = shared_inventory()["operations"]
    for entry in operations:
        name = entry["id"]
        if name in STREAMS:
            attribute = "stream_chat_events_legacy" if name.endswith("Legacy") else "stream_chat_events"
        else:
            attribute = snake(name)
        assert hasattr(EnvaiClient, attribute), name
        assert hasattr(AsyncEnvaiClient, attribute), name


def test_per_operation_wire_cases_cover_every_non_stream_id():
    from test_http import OPS

    covered = {name for name, _ in OPS}
    assert covered == set(OPERATIONS) - set(STREAMS)
    assert len(covered) == 92


@pytest.mark.parametrize("async_", [False, True])
async def test_session_only_stubs_never_reach_the_wire(async_):
    loopback = _Loopback()
    client = (AsyncEnvaiClient if async_ else EnvaiClient)(
        "synthetic", base_url=loopback.base_url
    )
    calls = (
        (lambda: client.api_keys.create(body={"name": "parity-stub-key"})),
        (lambda: client.api_keys.list()),
        (lambda: client.api_keys.delete("key_01j5abcdefghjkmnpqrstvwxyz")),
    )
    try:
        for stub in calls:
            with pytest.raises(UnsupportedOperationError):
                result = stub()
                if async_:
                    await result
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
        seen = list(loopback.server.seen)  # type: ignore[attr-defined]
        loopback.close()
    assert seen == []
