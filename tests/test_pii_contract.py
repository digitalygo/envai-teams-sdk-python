"""Client and SSE behavior for synthetic ATP v3 privacy fixtures."""
from __future__ import annotations

import inspect
import json

import httpx
import pytest
from negotiated_transport import ACK, CAPABILITIES

from envai import AsyncEnvaiClient, EnvaiClient, models
from envai.errors import CompatibilityError, NotFoundError, ProtocolError, ValidationError
from envai.event_models import (
    TurnAnonymizationFinishedEvent,
    TurnAnonymizationStartedEvent,
    TurnDictionaryDeltaEvent,
)
from envai.events import parse_event

CHAT = "cht_01ARZ3NDEKTSV4RRFFQ69G5FAV"
TURN = "cmpl_01ARZ3NDEKTSV4RRFFQ69G5FAV"
OTHER_CHAT = CHAT[:-1] + "0"
OTHER_TURN = TURN[:-1] + "0"
SYNTHETIC = "Private synthetic fixture"
MAPPING = {"[CITY_1]": SYNTHETIC}
PII_HEADERS = {**ACK, "Cache-Control": "no-store"}


async def resolve(maybe_awaitable):
    return await maybe_awaitable if inspect.isawaitable(maybe_awaitable) else maybe_awaitable


def returned_strings(value):
    """Every string the scripted answer returns, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [item for child in value.values() for item in returned_strings(child)]
    if isinstance(value, list):
        return [item for child in value for item in returned_strings(child)]
    return []


@pytest.fixture(params=[EnvaiClient, AsyncEnvaiClient])
async def setup(request):
    clients = []

    def make(respond, *, features=("pii_anonymization",), **kwargs):
        calls = []

        def handler(req):
            calls.append(req)
            if req.url.path.endswith("/capabilities"):
                return httpx.Response(200, headers=ACK, json=CAPABILITIES | {"features": features})
            assert req.headers["x-envai-contract-version"] == "3"
            return respond(req)

        client = request.param("test-key", transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client, calls

    yield make
    for client in clients:
        if isinstance(client, AsyncEnvaiClient):
            await client.aclose()
        else:
            client.close()


@pytest.mark.parametrize("confirmed", [True, False, None])
@pytest.mark.parametrize("representation", ["raw", "typed"])
async def test_protected_send_requires_positive_receipt(setup, confirmed, representation):
    payload = {"status": "accepted", "turn_id": TURN}
    if confirmed is not None:
        payload["anonymize"] = confirmed
    client, calls = setup(lambda _: httpx.Response(202, headers=ACK, json=payload))
    body = {"message": "use [CITY_1]", "anonymize": True, "dictionary": MAPPING}
    request = models.ChatMessageRequest(**body) if representation == "typed" else body
    if confirmed:
        result = await resolve(client.chats.send_message(CHAT, body=request))
        assert result.anonymize is True
        assert SYNTHETIC not in repr(request) or representation == "raw"
    else:
        with pytest.raises(CompatibilityError) as error:
            await resolve(client.chats.send_message(CHAT, body=request))
        assert error.value.raw is None
    assert [req.method for req in calls] == ["GET", "POST"]
    assert json.loads(calls[-1].content) == body


@pytest.mark.parametrize("body", [
    {"anonymize": "yes"},
    {"anonymize": 1},
    {"anonymize": None},
    {"dictionary": MAPPING},
    {"dictionary": MAPPING, "anonymize": False},
    {"anonymize": True, "dictionary": {"[CITY_1]": 42}},
    {"anonymize": True, "dictionary": {"bad": "fixture"}},
    {"anonymize": True, "dictionary": {f"[CITY_{n}]": "x"*4096 for n in range(1,258)}},
])
async def test_invalid_protected_options_stop_before_network(setup, body):
    client, calls = setup(lambda _: pytest.fail("unexpected request"))
    with pytest.raises(ValidationError):
        await resolve(client.chats.send_message(CHAT, body={"message": "hi", **body}, idempotency_key="k"))
    assert not calls


async def test_dictionary_without_anonymize_never_reaches_the_wire(setup):
    """A dictionary value is never transmitted when anonymize was not affirmed."""
    client, calls = setup(lambda _: pytest.fail("unexpected request"))
    with pytest.raises(ValidationError) as error:
        await resolve(client.chats.send_message(
            CHAT, body={"message": "hi", "dictionary": MAPPING}, idempotency_key="k"))
    assert "anonymize" in error.value.message
    assert error.value.http_status is None
    # No message and no capability preflight: the refusal is purely local.
    assert not calls


ATTACHMENT = "catt_01ARZ3NDEKTSV4RRFFQ69G5FAV"
PROTECTED_FEATURES = ("pii_anonymization", "chat_attachments", "chat_attachment_ocr_pii")


@pytest.mark.parametrize("features", [
    ("pii_anonymization", "chat_attachments"),
    ("pii_anonymization", "chat_attachments", "chat_attachment_originals"),
    ("pii_anonymization",),
])
async def test_protected_attachments_require_an_advertised_resolver(setup, features):
    """Without a protected resolver the turn is refused; it is never sent plain."""
    client, calls = setup(lambda _: pytest.fail("unexpected message"), features=features)
    with pytest.raises(CompatibilityError):
        await resolve(client.chats.send_message(
            CHAT, body={"message": "hi", "anonymize": True, "attachment_ids": [ATTACHMENT]},
            idempotency_key="k"))
    assert [req.method for req in calls] == ["GET"]


@pytest.mark.parametrize("confirmed", [True, False])
async def test_protected_attachments_are_accepted_only_with_confirmation(setup, confirmed):
    payload = {"status": "accepted", "turn_id": TURN, "attachment_ids": [ATTACHMENT]}
    if confirmed:
        payload["anonymize"] = True
    client, calls = setup(
        lambda _: httpx.Response(202, headers=ACK, json=payload), features=PROTECTED_FEATURES)
    body = {"message": "hi", "anonymize": True, "attachment_ids": [ATTACHMENT]}
    if confirmed:
        result = await resolve(client.chats.send_message(CHAT, body=body, idempotency_key="k"))
        assert result.anonymize is True and result.attachment_ids == [ATTACHMENT]
        assert [req.method for req in calls] == ["GET", "POST"]
        assert json.loads(calls[-1].content) == body
        assert calls[-1].headers["Idempotency-Key"] == "k"
    else:
        with pytest.raises(CompatibilityError):
            await resolve(client.chats.send_message(CHAT, body=body, idempotency_key="k"))
        # The mutation was sent once and is never retried or downgraded.
        assert [req.method for req in calls] == ["GET", "POST"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_gateway_must_advertise_privacy_only_for_protected_request(setup, enabled):
    client, calls = setup(lambda _: httpx.Response(202, json={
        "status": "accepted", "turn_id": TURN,
    }, headers=ACK), features=())
    if enabled:
        with pytest.raises(CompatibilityError):
            await resolve(client.send_chat_message(CHAT, body={"message": "hi", "anonymize": True}))
        assert [req.method for req in calls] == ["GET"]
    else:
        receipt = await resolve(client.send_chat_message(CHAT, body={"message": "hi", "anonymize": False}))
        assert receipt.turn_id == TURN and receipt.anonymize is None
        assert [req.method for req in calls] == ["GET", "POST"]


@pytest.mark.parametrize("scoped", [False, True])
async def test_recover_dictionary_scope_and_contract(setup, scoped):
    payload = {"chat_id": CHAT, "dictionary_revision": 7}
    payload.update({"turn_id": TURN, "dictionary_delta": MAPPING} if scoped else {"dictionary": MAPPING})

    client, calls = setup(lambda _: httpx.Response(200, headers=PII_HEADERS, json=payload))
    result = await resolve(client.chats.recover_dictionary(CHAT, turn_id=TURN if scoped else None))
    assert isinstance(result, models.TurnDictionaryResponse if scoped else models.ChatDictionaryResponse)
    assert result.dictionary_revision == 7
    assert SYNTHETIC not in repr(result)
    assert calls[-1].url.params.get("turn_id") == (TURN if scoped else None)
    if scoped:
        assert result.dictionary_delta == MAPPING
    else:
        assert result.dictionary == MAPPING


@pytest.mark.parametrize("case", ["missing-cap", "v2", "cache", "redirect", "404", "404-no-version", "404-no-envelope", "404-adversarial", "chat", "turn", "shape", "wrong-version"])
async def test_recover_dictionary_fail_closed_without_exposing_payload(setup, case):
    headers = dict(PII_HEADERS)
    status = 200
    payload = {"chat_id": CHAT, "dictionary_revision": 7, "turn_id": TURN, "dictionary_delta": MAPPING}
    expected = CompatibilityError
    if case == "cache":
        headers["Cache-Control"] = "public"
    elif case == "redirect":
        headers["Location"] = "https://example.test/no-follow"
        status = 307
    elif case in ("404", "404-no-version", "404-no-envelope", "404-adversarial"):
        status = 404
        # An ordinary controlled answer; no returned value may reach the caller.
        payload = {"error": {"message": SYNTHETIC, "details": MAPPING, "type": "not_found",
                             "code": SYNTHETIC}}
        expected = NotFoundError
        if case == "404-no-version":
            headers.pop("X-Envai-Contract-Version")
        if case == "404-no-envelope":
            payload = {"detail": SYNTHETIC}
        if case == "404-adversarial":
            # A returned field that would move a field-derived classification.
            payload = {"error": {"message": SYNTHETIC, "details": MAPPING,
                                 "type": "provider_error", "code": "contract_upgrade_required"}}
    elif case == "chat":
        payload["chat_id"] = OTHER_CHAT
    elif case == "turn":
        payload["turn_id"] = OTHER_TURN
    elif case == "shape":
        payload.pop("turn_id")
    elif case == "wrong-version":
        headers["X-Envai-Contract-Version"] = "2"
    client, calls = setup(
        lambda _: httpx.Response(status, headers=headers, json=payload),
        features=() if case == "missing-cap" else ("pii_anonymization",),
        contract_version=2 if case == "v2" else 3,
    )
    if case == "redirect":
        from envai.errors import EnvaiError
        expected = EnvaiError
    with pytest.raises(expected) as error:
        await resolve(client.recover_chat_dictionary(CHAT, turn_id=TURN))
    assert SYNTHETIC not in str(error.value)
    assert getattr(error.value, "raw", None) is None
    assert getattr(error.value, "details", None) is None
    assert SYNTHETIC not in error.value.message
    if case.startswith("404"):
        # The classification comes from the HTTP status alone and every surfaced
        # field is a stable sanitized value, never a returned one.
        assert type(error.value) is NotFoundError
        assert error.value.http_status == 404
        assert error.value.code is None
        assert error.value.type == "http_error"
        assert error.value.message == "Dictionary recovery failed"
        # Negative sentinel: no string the answer returned reaches the caller.
        surfaced = json.dumps(
            {
                "type": error.value.type,
                "code": error.value.code,
                "message": error.value.message,
                "details": error.value.details,
                "raw": getattr(error.value, "raw", None),
                "text": str(error.value),
            },
            default=str,
        )
        for returned in returned_strings(payload):
            assert returned not in surfaced
    assert len(calls) == {"missing-cap": 1, "v2": 0}.get(case, 2)


def envelope(event_type, data, seq=1, **fields):
    return {
        "v": 3, "id": "evt_01ARZ3NDEKTSV4RRFFQ69G5FAV", "seq": seq,
        "ts": "2026-10-12T08:30:01Z", "chat_id": CHAT, "turn_id": TURN,
        "agent": None, "type": event_type, "data": {"turn_id": TURN, **data},
        **fields,
    }


@pytest.mark.parametrize(("event_type", "event_class", "data"), [
    ("turn.anonymization.started", TurnAnonymizationStartedEvent, {}),
    ("turn.anonymization.finished", TurnAnonymizationFinishedEvent, {"status": "succeeded"}),
    ("turn.dictionary.delta", TurnDictionaryDeltaEvent, {"dictionary_delta": MAPPING, "dictionary_revision": 7}),
])
def test_privacy_events_are_typed_and_turn_bound(event_type, event_class, data):
    raw = envelope(event_type, data)
    event = parse_event(json.dumps(raw))
    assert isinstance(event, event_class) and event.data.turn_id == TURN
    assert SYNTHETIC not in repr(event)
    for invalid in [raw | {"v": 2}, raw | {"turn_id": OTHER_TURN}, raw | {"data": raw["data"] | {"malformed": MAPPING}}]:
        with pytest.raises(ProtocolError) as error:
            parse_event(invalid)
        assert error.value.raw is None


@pytest.mark.parametrize("event_type", ["turn.completed", "turn.cancelled", "turn.failed"])
def test_protected_terminal_events_keep_metadata(event_type):
    result = parse_event(terminal(event_type))
    assert result.terminal and result.data.dictionary_delta == MAPPING
    assert result.data.anonymize is True and result.data.dictionary_revision == 7
    assert SYNTHETIC not in repr(result)


def terminal(event_type="turn.completed", seq=1):
    usage = {"input_tokens": 0, "output_tokens": 0, "duration_ms": 0, "cost_usd": None}
    return envelope(event_type, {
        "usage": usage, "chat_usage": usage, "cost": None, "chat_cost": None,
        "anonymize": True, "dictionary_delta": MAPPING, "dictionary_revision": 7,
    } | {
        "turn.completed": {"finish_reason": "stop"},
        "turn.cancelled": {"reason": "cancelled"},
        "turn.failed": {"code": "fixture_error", "message": "synthetic"},
    }[event_type], seq=seq)


@pytest.mark.parametrize("helper", ["send_and_wait", "send_and_stream"])
async def test_protected_helpers_work_through_sse(setup, helper):
    frames = [
        envelope("ping", {}, seq=0, turn_id=None) | {"data": {}},
        envelope("turn.anonymization.started", {}, seq=1),
        envelope("turn.dictionary.delta", {"dictionary_delta": MAPPING, "dictionary_revision": 7}, seq=2),
        envelope("turn.anonymization.finished", {"status": "succeeded"}, seq=3),
        terminal(seq=4),
    ]

    def respond(request):
        if request.url.path.endswith("/events"):
            return httpx.Response(200, headers=ACK | {"Content-Type": "text/event-stream"},
                                  content="".join("data: "+json.dumps(frame)+"\n\n" for frame in frames))
        assert request.url.path.endswith("/messages")
        assert json.loads(request.content) == {
            "message": "use [CITY_1]", "attachment_ids": [], "anonymize": True, "dictionary": MAPPING
        }
        return httpx.Response(202, headers=ACK, json={"status": "accepted", "turn_id": TURN, "anonymize": True})

    client, calls = setup(respond)
    result = client.chats.__getattribute__(helper)(CHAT, "use [CITY_1]", anonymize=True, dictionary=MAPPING)
    if helper == "send_and_wait":
        assert (await resolve(result)).terminal_event.data.anonymize is True
    else:
        events = [event async for event in result] if isinstance(client, AsyncEnvaiClient) else list(result)
        assert [event.type for event in events] == [frame["type"] for frame in frames[1:]]
        assert isinstance(events[1], TurnDictionaryDeltaEvent)
    assert [req.url.path.rsplit("/", 1)[-1] for req in calls] == ["events", "capabilities", "messages"]


async def test_restore_preserves_typed_provider_tool_calls(setup):
    call = models.OrchestratorContextItemToolCallsItem(
        id="fixture-call", name="fixture_tool", arguments='{"number":42}',
    )
    body = models.RestoreChatRequest(orchestrator_context=[
        models.OrchestratorContextItem(kind="compacted", content="synthetic summary"),
        models.OrchestratorContextItem(kind="assistant", turn_id=TURN, content="",
                                       tool_calls=[call]),
    ])

    def respond(request):
        assert request.url.path.endswith("/restore")
        sent = json.loads(request.content)["orchestrator_context"]
        assert "tool_calls" not in sent[0]
        assert sent[1]["tool_calls"] == [{"id": "fixture-call", "name": "fixture_tool", "arguments": '{"number":42}'}]
        return httpx.Response(200, headers=ACK, json={"status": "restored", "turn_id": TURN})

    client, _ = setup(respond)
    result = await resolve(client.chats.restore(CHAT, body=body))
    assert result.status == "restored"
