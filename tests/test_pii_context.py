"""New protected context is an opaque complete client-held snapshot."""
import json

import httpx
import pytest
from negotiated_transport import CAPABILITIES

from envai import AsyncEnvaiClient, EnvaiClient
from envai.errors import CompatibilityError, ValidationError
from envai.models import ChatMessageRequest, ProtectedContextInput

CHAT = "cht_01ARZ3NDEKTSV4RRFFQ69G5FAV"
TURN = "cmpl_01ARZ3NDEKTSV4RRFFQ69G5FAV"
SNAPSHOT = {
    "turn_id": TURN,
    "messages": [{"role": "user", "content": "[EMAIL_1]"}],
    "dictionary_revision": 1,
    "source_seq": 42,
    "receipt": "opaque-synthetic-receipt",
    "dictionary": {"[EMAIL_1]": "synthetic@example.test"},
}
ACK = {"X-Envai-Contract-Version": "3", "Cache-Control": "no-store"}


@pytest.mark.parametrize("async_", [False, True])
async def test_protected_context_roundtrip(async_):
    sent = []
    def handler(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={**CAPABILITIES, "features": [
                "pii_anonymization", "protected_client_context_v1", "tool_pii_policy_v1",
            ]}, headers=ACK)
        sent.append(req)
        if req.method == "GET":
            assert req.url.params["turn_id"] == TURN
            return httpx.Response(200, json=SNAPSHOT, headers=ACK)
        return httpx.Response(202, json={"status": "accepted", "turn_id": TURN, "anonymize": True}, headers=ACK)

    c = (AsyncEnvaiClient if async_ else EnvaiClient)("synthetic-key", transport=httpx.MockTransport(handler))
    try:
        recovered = c.chats.recover_protected_context(CHAT, turn_id=TURN)
        if async_:
            recovered = await recovered
        assert recovered.model_dump(mode="json", exclude_unset=True) == SNAPSHOT
        assert "synthetic@example.test" not in repr(recovered)
        body = ChatMessageRequest(message="new", anonymize=True, protected_context=ProtectedContextInput(**SNAPSHOT))
        result = c.chats.send_message(CHAT, body=body, idempotency_key="protected-test")
        if async_:
            result = await result
        assert result.anonymize is True
        assert json.loads(sent[-1].content)["protected_context"] == SNAPSHOT
        assert sent[-1].headers["Idempotency-Key"] == "protected-test"
    finally:
        await c.aclose() if async_ else c.close()


def test_protected_context_invalid_and_missing_capability_are_closed():
    seen = []
    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={**CAPABILITIES, "features": ["pii_anonymization"]}, headers=ACK)
    with EnvaiClient("synthetic-key", transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(ValidationError):
            c.chats.send_message(CHAT, body={"message": "new", "anonymize": True, "protected_context": SNAPSHOT})
        assert seen == []
        with pytest.raises(ValidationError):
            c.chats.send_message(CHAT, idempotency_key='test', body={'message':'new','anonymize':True,'protected_context':SNAPSHOT,'resume_after_seq':41})
        assert seen == []
        with pytest.raises(CompatibilityError):
            c.chats.recover_protected_context(CHAT, turn_id=TURN)
        assert len(seen) == 1


def test_direct_tool_policy_declaration_requires_capability_and_echo():
    from test_http import sample

    from envai._schema import OPERATIONS

    policy = {"output": {"/response": "required"}}
    body = {"name":"echo", "parameters":{"type":"object"}, "pii":policy}
    for mode in ("missing", "mismatch", "match"):
        calls = []
        def handler(req):
            if req.url.path.endswith("/capabilities"):
                return httpx.Response(200, json={**CAPABILITIES, "features":
                    [] if mode == "missing" else ["tool_pii_policy_v1"]}, headers=ACK)
            calls.append(req)
            assert json.loads(req.content)["pii"] == policy
            response = sample(OPERATIONS["createProjectTool"]["response"])
            response["data"]["pii"] = policy if mode == "match" else {}
            return httpx.Response(201, json=response, headers=ACK)
        with EnvaiClient("synthetic-key", transport=httpx.MockTransport(handler)) as client:
            if mode == "match":
                assert client.create_project_tool(body=body).pii is not None
            else:
                with pytest.raises(CompatibilityError):
                    client.create_project_tool(body=body)
            assert len(calls) == (0 if mode == "missing" else 1)

@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize(("operation", "status", "code", "expected"), [
    ("get", 409, "protected_context_unavailable", "protected_context_unavailable"),
    ("get", 503, "protected_context_unavailable", "protected_context_unavailable"),
    ("post", 422, "invalid_protected_context", "invalid_protected_context"),
    ("post", 409, "protected_context_conflict", "protected_context_conflict"),
    ("get", 422, "invalid_protected_context", None),
    ("post", 409, "protected_context_unavailable", None),
    ("ordinary", 409, "protected_context_conflict", None),
    ("dictionary", 409, "protected_context_unavailable", None),
    ("get", 409, "raw_secret_like_data", None),
    ("post", 422, "invalid_protected_context_raw_secret_like_data", None),
    ("get", 409, ["protected_context_unavailable"], None),
])
async def test_protected_recovery_codes_are_endpoint_status_allowlisted(async_, operation, status, code, expected):
    from envai.errors import EnvaiError

    def handler(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={**CAPABILITIES, "features": [
                "pii_anonymization", "protected_client_context_v1", "tool_pii_policy_v1",
            ]}, headers=ACK)
        return httpx.Response(status, json={"error": {
            "code": code, "type": "raw_secret_like_data", "message": "raw_secret_like_data",
            "details": {"value": "raw_secret_like_data"},
        }}, headers={**ACK, "x-request-id": "raw_secret_like_data"})

    c = (AsyncEnvaiClient if async_ else EnvaiClient)("synthetic-key", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(EnvaiError) as caught:
            if operation == "get":
                result = c.chats.recover_protected_context(CHAT, turn_id=TURN)
            elif operation == "dictionary":
                result = c.chats.recover_dictionary(CHAT, turn_id=TURN)
            else:
                body = {"message": "new", "anonymize": True}
                if operation == "post":
                    body["protected_context"] = SNAPSHOT
                result = c.chats.send_message(CHAT, body=body, idempotency_key="protected-test")
            if async_:
                await result
        error = caught.value
        assert error.http_status == status
        assert error.code == expected
        assert error.details is None and error.request_id is None
        assert "raw_secret_like_data" not in repr(vars(error))
    finally:
        await c.aclose() if async_ else c.close()

@pytest.mark.parametrize("body", [
    b'{"error":{"code":"protected_context_unavailable", "details":"' + b"x" * 9000 + b'"}}',
    b'{"error":{"code":"protected_context_unavailable","code":"raw_secret_like_data"}}',
    b'{"error":',
])
def test_unreadable_private_recovery_envelope_remains_status_only(body):
    from envai.errors import EnvaiError
    def handler(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={**CAPABILITIES, "features": [
                "pii_anonymization", "protected_client_context_v1",
            ]}, headers=ACK)
        return httpx.Response(409, content=body, headers=ACK)
    with EnvaiClient("synthetic-key", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(EnvaiError) as caught:
            client.chats.recover_protected_context(CHAT, turn_id=TURN)
        assert caught.value.code is None
        assert caught.value.http_status == 409
        assert caught.value.details is None
