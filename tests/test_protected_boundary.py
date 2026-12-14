"""Boundary regressions for protected uploads, protected turns and multipart parts.

Every case runs against both public clients. ``SENTINEL`` stands in for a private
value a gateway could echo: on a protected path no returned field, no returned
header and no previous exception may reach the caller.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import inspect
import json
from pathlib import Path

import httpx
import pytest

from envai import AsyncEnvaiClient, EnvaiClient
from envai._transport import RetryPolicy
from envai.errors import (
    AccessDeniedError,
    AuthenticationError,
    CompatibilityError,
    ConflictError,
    EnvaiError,
    NotFoundError,
    RateLimitError,
    ServerError,
    TransportError,
    ValidationError,
)
from envai.wiki import MAX_SOURCE_BYTES

FIXTURES = Path(__file__).parent / "fixtures"
CAPABILITIES = json.loads((FIXTURES / "capabilities" / "canonical-v3.json").read_text())["body"]
READY = json.loads((FIXTURES / "chat-attachments" / "ready.json").read_text())["data"]
WIKI_SOURCE = json.loads((FIXTURES / "wiki" / "source-accepted.json").read_text())["data"]
ACK = {"X-Envai-Contract-Version": "3"}
WORKSPACE = "wsp_01j5abcdefghjkmnpqrstvwxyz"
CHAT = "cht_01ARZ3NDEKTSV4RRFFQ69G5FAV"
TURN = "cmpl_01ARZ3NDEKTSV4RRFFQ69G5FAV"
SENTINEL = "synthetic-private-value"
ENVELOPE = {
    "error": {
        "type": "provider_error",
        "code": SENTINEL,
        "message": SENTINEL,
        "details": {"echo": SENTINEL},
    }
}
NATIVE_UPLOAD_FEATURES = ("chat_attachments", "chat_attachment_originals")
PROTECTED_UPLOAD_FEATURES = (*NATIVE_UPLOAD_FEATURES, "chat_attachment_protected_text")
PROTECTED_TURN_FEATURES = ("pii_anonymization",)
PROTECTED_BODY = {
    "message": "use [CITY_1]",
    "anonymize": True,
    "dictionary": {"[CITY_1]": SENTINEL},
}


@pytest.fixture(params=[EnvaiClient, AsyncEnvaiClient])
def client_type(request):
    return request.param


def answer(value, status=200, headers=None):
    return httpx.Response(status, json=value, headers=headers or ACK)


def capabilities(features):
    return {**CAPABILITIES, "features": list(features)}


async def call(client, method, *args, **kwargs):
    result = method(*args, **kwargs)
    return await result if inspect.isawaitable(result) else result


@contextlib.asynccontextmanager
async def client_for(client_type, handler, **kwargs):
    client = client_type("synthetic-key", transport=httpx.MockTransport(handler), **kwargs)
    try:
        yield client
    finally:
        if isinstance(client, AsyncEnvaiClient):
            await client.aclose()
        else:
            client.close()


def assert_nothing_returned_reaches_the_caller(error):
    """No returned string, header or previous exception is reachable."""
    surfaced = json.dumps(
        {
            "message": getattr(error, "message", None),
            "type": getattr(error, "type", None),
            "code": getattr(error, "code", None),
            "details": getattr(error, "details", None),
            "request_id": getattr(error, "request_id", None),
            "raw": getattr(error, "raw", None),
            "text": str(error),
            "repr": repr(error),
            "cause": repr(getattr(error, "__cause__", None)),
            "context": repr(getattr(error, "__context__", None)),
        },
        default=str,
    )
    assert SENTINEL not in surfaced
    assert error.__cause__ is None and error.__context__ is None


def upload_method(client, operation):
    if operation == "wiki":
        return client.wiki.upload, (WORKSPACE,)
    return client.attachments.upload, (WORKSPACE, CHAT)


def pdf(tmp_path):
    path = tmp_path / "invoice.pdf"
    path.write_bytes(b"%PDF-1.7 synthetic")
    return path


# --- protected upload: capability gate and exact mode echo -------------------


@pytest.mark.parametrize(
    "features", [NATIVE_UPLOAD_FEATURES, ("chat_attachments",), ()]
)
async def test_explicit_protected_upload_requires_the_protected_text_capability(
    client_type, features, tmp_path
):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(features))
        raise AssertionError("A protected upload must not be sent without the capability")

    async with client_for(client_type, handler) as client:
        with pytest.raises(CompatibilityError) as caught:
            await call(
                client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
                idempotency_key="protected-1", mode="protected_text",
            )
    assert [request.method for request in requests] == ["GET"]
    assert caught.value.message.startswith("Server does not advertise")
    if set(features) >= set(NATIVE_UPLOAD_FEATURES):
        # The native gates pass, so the refusal is the protected-text gate itself.
        assert "chat_attachment_protected_text" in caught.value.message


@pytest.mark.parametrize("echo", ["omitted", "native", "other"])
async def test_protected_upload_without_an_exact_mode_echo_is_unconfirmed(
    client_type, echo, tmp_path
):
    receipt = copy.deepcopy(READY)
    if echo != "omitted":
        receipt["mode"] = echo
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_UPLOAD_FEATURES))
        posts.append(request)
        return answer({"data": receipt}, 201)

    async with client_for(client_type, handler) as client:
        with pytest.raises(CompatibilityError) as caught:
            await call(
                client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
                idempotency_key="protected-1", mode="protected_text",
            )
    # The upload was sent once: it is never retried and never downgraded to native.
    assert len(posts) == 1
    assert b'name="mode"' in posts[0].content
    assert caught.value.raw is None
    assert caught.value.__cause__ is None and caught.value.__context__ is None


async def test_protected_upload_is_confirmed_by_the_exact_mode_echo(client_type, tmp_path):
    receipt = {**copy.deepcopy(READY), "mode": "protected_text"}

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_UPLOAD_FEATURES))
        return answer({"data": receipt}, 201)

    async with client_for(client_type, handler) as client:
        uploaded = await call(
            client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
            idempotency_key="protected-1", mode="protected_text",
        )
    assert uploaded.mode == "protected_text"


@pytest.mark.parametrize("mode", [None, "native"])
async def test_native_upload_needs_no_protected_capability_and_no_echo(
    client_type, mode, tmp_path
):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(NATIVE_UPLOAD_FEATURES))
        posts.append(request)
        return answer({"data": READY}, 201)

    async with client_for(client_type, handler) as client:
        uploaded = await call(
            client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
            idempotency_key="native-1", mode=mode,
        )
    assert uploaded.mode is None
    assert len(posts) == 1
    assert (b'name="mode"' in posts[0].content) is (mode is not None)


@pytest.mark.parametrize(
    ("status", "code"),
    [(426, "chat_attachments_unavailable"), (422, "protected_text_requires_pdf")],
)
async def test_refused_protected_upload_surfaces_the_server_error_once(
    client_type, status, code, tmp_path
):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_UPLOAD_FEATURES))
        posts.append(request)
        return httpx.Response(status, json={"error": {"type": code, "code": code}})

    async with client_for(client_type, handler) as client:
        with pytest.raises(EnvaiError) as caught:
            await call(
                client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
                idempotency_key="protected-1", mode="protected_text",
            )
    assert len(posts) == 1
    assert caught.value.http_status == status and caught.value.type == code
    assert not isinstance(caught.value, CompatibilityError)


# --- protected turn: fixed, status-only diagnostics ---------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, EnvaiError),
        (401, AuthenticationError),
        (403, AccessDeniedError),
        (404, NotFoundError),
        (409, ConflictError),
        (422, ValidationError),
        (429, RateLimitError),
        (500, ServerError),
        (503, ServerError),
    ],
)
async def test_protected_send_errors_are_status_only(client_type, status, expected):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        posts.append(request)
        return httpx.Response(
            status, json=ENVELOPE, headers={**ACK, "x-request-id": SENTINEL}
        )

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(expected) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    error = caught.value
    # The protected payload was sent exactly once and is never resent unprotected.
    assert len(posts) == 1
    assert json.loads(posts[0].content) == PROTECTED_BODY
    assert type(error) is expected
    assert error.http_status == status
    assert error.type == "http_error" and error.code is None
    assert error.details is None and error.request_id is None
    assert_nothing_returned_reaches_the_caller(error)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(500, ServerError), (503, ServerError), (404, CompatibilityError), (426, CompatibilityError)],
)
async def test_protected_send_capability_errors_are_status_only(client_type, status, expected):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(
                status, json=ENVELOPE, headers={**ACK, "x-request-id": SENTINEL}
            )
        raise AssertionError("A protected turn must not be sent after a failed capability read")

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(expected) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    error = caught.value
    assert [request.method for request in requests] == ["GET"]
    assert error.code is None and error.details is None and error.request_id is None
    assert_nothing_returned_reaches_the_caller(error)


async def test_protected_send_transport_failure_has_no_previous_chain(client_type):
    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        raise httpx.ReadError("synthetic interruption " + SENTINEL)

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(TransportError) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    assert_nothing_returned_reaches_the_caller(caught.value)


async def test_protected_send_capability_transport_failure_has_no_previous_chain(client_type):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            raise httpx.ReadError("synthetic interruption " + SENTINEL)
        posts.append(request)
        raise AssertionError("A protected turn must not be sent after a failed capability read")

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(TransportError) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    assert posts == []
    assert_nothing_returned_reaches_the_caller(caught.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "accepted", "turn_id": TURN},
        {"status": "accepted", "turn_id": TURN, "anonymize": False},
        {"status": "accepted", "turn_id": TURN, "anonymize": True, "echo": SENTINEL},
    ],
)
async def test_protected_send_acceptance_stays_strict(client_type, payload):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        posts.append(request)
        return answer(payload, 202)

    async with client_for(client_type, handler) as client:
        if payload.get("anonymize") is True:
            accepted = await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
            assert accepted.anonymize is True
        else:
            with pytest.raises(CompatibilityError) as caught:
                await call(
                    client, client.chats.send_message, CHAT,
                    body=PROTECTED_BODY, idempotency_key="turn-1",
                )
            assert caught.value.raw is None
            assert_nothing_returned_reaches_the_caller(caught.value)
    assert len(posts) == 1
    assert json.loads(posts[0].content) == PROTECTED_BODY


async def test_dictionary_recovery_omits_the_untrusted_request_id(client_type):
    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        return httpx.Response(
            404,
            json=ENVELOPE,
            headers={**ACK, "Cache-Control": "no-store", "x-request-id": SENTINEL},
        )

    async with client_for(client_type, handler) as client:
        with pytest.raises(NotFoundError) as caught:
            await call(client, client.chats.recover_dictionary, CHAT, turn_id=None)
    error = caught.value
    assert error.http_status == 404 and error.request_id is None
    assert error.type == "http_error" and error.code is None and error.details is None
    assert_nothing_returned_reaches_the_caller(error)


# --- underlying protected request failures and malformed private answers ------


#: A benign malformed answer: the declared encoding cannot decode this body, so
#: httpx raises ``DecodingError`` while reading the answer. The failure object
#: still holds the request, with its Authorization header and protected body.
UNDECODABLE = b"\x1f\x8b" + SENTINEL.encode()
MALFORMED_DICTIONARY_ANSWERS = [
    b"{not json " + SENTINEL.encode(),
    json.dumps({"chat_id": CHAT, "leak": SENTINEL}).encode(),
]


def assert_no_request_reaches_the_caller(error):
    """No underlying request, and nothing attached to it, is reachable."""
    assert not hasattr(error, "request")
    assert not hasattr(error, "response")
    assert not any(
        SENTINEL in repr(getattr(error, name, None))
        for name in ("__cause__", "__context__", "__notes__")
    )


async def test_protected_send_decoding_failure_is_sanitized(client_type):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        posts.append(request)
        return httpx.Response(
            202, content=UNDECODABLE, headers={**ACK, "content-encoding": "gzip"}
        )

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(TransportError) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    error = caught.value
    # The protected payload was sent once and is never retried or downgraded.
    assert len(posts) == 1
    assert json.loads(posts[0].content) == PROTECTED_BODY
    assert type(error) is TransportError
    assert_no_request_reaches_the_caller(error)
    assert_nothing_returned_reaches_the_caller(error)


async def test_protected_send_capability_decoding_failure_is_sanitized(client_type):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(
                200, content=UNDECODABLE, headers={**ACK, "content-encoding": "gzip"}
            )
        raise AssertionError("A protected turn must not be sent after a failed capability read")

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(CompatibilityError) as caught:
            await call(
                client, client.chats.send_message, CHAT,
                body=PROTECTED_BODY, idempotency_key="turn-1",
            )
    error = caught.value
    assert [request.method for request in requests] == ["GET"]
    assert type(error) is CompatibilityError
    assert error.raw is None
    assert_no_request_reaches_the_caller(error)
    assert_nothing_returned_reaches_the_caller(error)


@pytest.mark.parametrize("body", MALFORMED_DICTIONARY_ANSWERS)
async def test_dictionary_recovery_malformed_answer_carries_no_previous_chain(
    client_type, body
):
    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(PROTECTED_TURN_FEATURES))
        return httpx.Response(
            200, content=body, headers={**ACK, "Cache-Control": "no-store"}
        )

    async with client_for(client_type, handler) as client:
        with pytest.raises(CompatibilityError) as caught:
            await call(client, client.chats.recover_dictionary, CHAT, turn_id=None)
    error = caught.value
    assert type(error) is CompatibilityError
    assert error.raw is None
    # The previous exception carries the raw private payload: it must be absent.
    assert error.__cause__ is None and error.__context__ is None
    assert_nothing_returned_reaches_the_caller(error)


async def test_unprotected_decoding_failure_keeps_its_own_error(client_type):
    def handler(request):
        return httpx.Response(
            200, content=UNDECODABLE, headers={**ACK, "content-encoding": "gzip"}
        )

    async with client_for(client_type, handler) as client:
        with pytest.raises(httpx.DecodingError) as caught:
            await call(client, client.capabilities.get)
    # An ordinary unprotected failure is unchanged: same class, same request.
    assert caught.value.request is not None


# --- every private send: no underlying request failure reaches the caller -----


#: An explicit protected upload and the private dictionary read. Both carry a
#: private payload or a private answer, so an underlying failure that still holds
#: the request, with its Authorization header and that payload, must not surface.
PRIVATE_OPERATIONS = ("protected-upload", "dictionary")


def private_features(operation):
    if operation == "protected-upload":
        return PROTECTED_UPLOAD_FEATURES
    return PROTECTED_TURN_FEATURES


async def private_send(client, operation, tmp_path):
    """One explicit protected upload or one private dictionary read."""
    if operation == "protected-upload":
        return await call(
            client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
            idempotency_key="protected-1", mode="protected_text",
        )
    return await call(client, client.chats.recover_dictionary, CHAT, turn_id=None)


@pytest.mark.parametrize("operation", PRIVATE_OPERATIONS)
@pytest.mark.parametrize("variant", ["decoding", "request-error"])
async def test_private_send_request_failure_is_sanitized(
    client_type, operation, variant, tmp_path
):
    """A request failure that still holds the private request is never surfaced."""
    sends: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(private_features(operation)))
        sends.append(request)
        if variant == "decoding":
            return httpx.Response(
                200,
                content=UNDECODABLE,
                headers={**ACK, "Cache-Control": "no-store", "content-encoding": "gzip"},
            )
        # A benign request failure that is not a transport failure and that
        # explicitly carries the request that was in flight.
        raise httpx.RequestError("synthetic failure " + SENTINEL, request=request)

    async with client_for(client_type, handler) as client:
        with pytest.raises(TransportError) as caught:
            await private_send(client, operation, tmp_path)
    error = caught.value
    # The private payload was sent exactly once: no retry was added.
    assert len(sends) == 1
    assert type(error) is TransportError
    assert_no_request_reaches_the_caller(error)
    assert_nothing_returned_reaches_the_caller(error)


@pytest.mark.parametrize("operation", PRIVATE_OPERATIONS)
async def test_private_send_transport_failure_has_no_previous_chain(
    client_type, operation, tmp_path
):
    sends: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(private_features(operation)))
        sends.append(request)
        raise httpx.ReadError("synthetic interruption " + SENTINEL)

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(TransportError) as caught:
            await private_send(client, operation, tmp_path)
    error = caught.value
    assert len(sends) == 1
    assert type(error) is TransportError
    assert_no_request_reaches_the_caller(error)
    assert_nothing_returned_reaches_the_caller(error)


@pytest.mark.parametrize("operation", PRIVATE_OPERATIONS)
@pytest.mark.parametrize(
    ("variant", "expected"),
    [("transport", TransportError), ("decoding", CompatibilityError)],
)
async def test_private_capability_read_failure_is_sanitized(
    client_type, operation, variant, expected, tmp_path
):
    """The private preflight is sanitized by the known static classifier alone."""
    sends: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            if variant == "transport":
                raise httpx.ReadError("synthetic interruption " + SENTINEL)
            return httpx.Response(
                200, content=UNDECODABLE, headers={**ACK, "content-encoding": "gzip"}
            )
        sends.append(request)
        raise AssertionError("A private operation must not be sent after a failed read")

    async with client_for(client_type, handler, retry=RetryPolicy(0)) as client:
        with pytest.raises(expected) as caught:
            await private_send(client, operation, tmp_path)
    error = caught.value
    assert sends == []
    assert type(error) is expected
    assert_no_request_reaches_the_caller(error)
    assert_nothing_returned_reaches_the_caller(error)


async def test_unprotected_upload_decoding_failure_keeps_its_own_error(client_type, tmp_path):
    """A native upload is not private: its failure stays unchanged."""

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities(NATIVE_UPLOAD_FEATURES))
        return httpx.Response(
            201, content=UNDECODABLE, headers={**ACK, "content-encoding": "gzip"}
        )

    async with client_for(client_type, handler) as client:
        with pytest.raises(httpx.DecodingError) as caught:
            await call(
                client, client.attachments.upload_file, WORKSPACE, CHAT, pdf(tmp_path),
                idempotency_key="native-1",
            )
    assert caught.value.request is not None


def test_boundary_fixtures_are_unchanged():
    """Every case above reads a frozen fixture; this correction edits none."""
    pinned = {
        "capabilities/canonical-v3.json":
            "48a95a70903d809aff6ca765476552b42c2128bbb3b4932698aac51803dd5995",
        "chat-attachments/ready.json":
            "cc6148ab1dec7af7b73ae8fc5c9d59289b67ddfe5a749cf94f86a990d9459ee8",
        "wiki/source-accepted.json":
            "cafe95db02faedab44139c73c900e22431830a37e870da8fed3cd72bde449801",
        "parity/sdk-parity-accepted.json":
            "fd3f1f8f276dea9e20c39db7bac8ddc645df4af627196083d9724f7b89043e02",
    }
    for name, digest in pinned.items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name


# --- multipart parts: validate every ordered part, send the validated one ------


@pytest.mark.parametrize("operation", ["wiki", "attachment"])
async def test_upload_refuses_repeated_file_parts_before_any_wire(
    client_type, operation, tmp_path
):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        raise AssertionError("A rejected multipart must not reach the wire")

    oversized = tmp_path / "oversized.bin"
    with oversized.open("wb+") as handle:
        handle.truncate(MAX_SOURCE_BYTES + 1)
        parts = [
            ("file", ("oversized.bin", handle, "application/octet-stream")),
            ("file", ("small.txt", b"ok", "text/plain")),
        ]
        async with client_for(client_type, handler) as client:
            method, args = upload_method(client, operation)
            with pytest.raises(ValueError):
                await call(client, method, *args, files=parts, idempotency_key="k")
    assert requests == []


@pytest.mark.parametrize("operation", ["wiki", "attachment"])
@pytest.mark.parametrize(
    "parts",
    [
        [("file", ("a.txt", b"one", "text/plain")), ("mode", (None, "protected_text"))],
        [("file", ("a.txt", b"one", "text/plain")), ("processing", (None, "original"))],
        [("attachment", ("a.txt", b"one", "text/plain"))],
        ["file"],
        {"file": ("a.txt", b"one", "text/plain"), "mode": (None, "protected_text")},
    ],
)
async def test_upload_refuses_unknown_parts_before_any_wire(client_type, operation, parts):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        raise AssertionError("A rejected multipart must not reach the wire")

    async with client_for(client_type, handler) as client:
        method, args = upload_method(client, operation)
        with pytest.raises(ValueError):
            await call(client, method, *args, files=parts, idempotency_key="k")
    assert requests == []


@pytest.mark.parametrize("operation", ["wiki", "attachment"])
async def test_upload_refuses_a_second_file_field_in_multipart_data(client_type, operation):
    requests: list[httpx.Request] = []

    def handler(request):
        requests.append(request)
        raise AssertionError("A rejected multipart must not reach the wire")

    async with client_for(client_type, handler) as client:
        method, args = upload_method(client, operation)
        with pytest.raises(ValueError):
            await call(
                client, method, *args,
                files={"file": ("a.txt", b"one", "text/plain")},
                data={"file": "second"},
                idempotency_key="k",
            )
    assert requests == []


@pytest.mark.parametrize("operation", ["wiki", "attachment"])
async def test_upload_transmits_exactly_the_validated_part(client_type, operation):
    posts: list[httpx.Request] = []

    def handler(request):
        if request.url.path.endswith("/capabilities"):
            return answer(capabilities((*NATIVE_UPLOAD_FEATURES, "wiki_original_sources")))
        posts.append(request)
        return answer({"data": WIKI_SOURCE if operation == "wiki" else READY}, 201)

    async with client_for(client_type, handler) as client:
        method, args = upload_method(client, operation)
        await call(
            client, method, *args,
            files=[("file", ("a.txt", b"one", "text/plain"))],
            idempotency_key="k",
        )
    assert len(posts) == 1
    assert posts[0].content.count(b'name="file"') == 1
    assert b"one" in posts[0].content
