"""Defense regression vectors for foreground scope verification."""
from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from envai import AsyncJwksVerifier, JwksVerifier
from envai.errors import ToolVerificationError
from envai.events import parse_event

CHAT = "cht_01ARZ3NDEKTSV4RRFFQ69G5FAV"
TURN = "cmpl_01ARZ3NDEKTSV4RRFFQ69G5FAV"
CALL = "tc_01ARZ3NDEKTSV4RRFFQ69G5FAV"


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def fixture(scoped=True):
    key = Ed25519PrivateKey.generate()
    legacy = Ed25519PrivateKey.generate()
    payload = (f"envai-teams:client-tool:scope:v1\n{CHAT}\n{TURN}\n{CALL}\nfixture\n".encode() + b'{"num":42}')
    data = {"call_id": CALL, "tool_name": "fixture", "kind": "client", "args": {"num": 42}, "signature": {
        "alg": "EdDSA", "kid": "legacy", "sig": b64(legacy.sign(f"{CALL}\nfixture\n".encode() + b'{"num":42}')),
    }}
    if scoped:
        data["signature"]["scoped"] = {"version": 1, "kid": "scoped", "sig": b64(key.sign(payload))}
    envelope = {
        "v": 3, "id": "evt_01ARZ3NDEKTSV4RRFFQ69G5FAV", "seq": 1,
        "ts": "2026-10-12T08:30:01Z", "chat_id": CHAT, "turn_id": TURN,
        "agent": {"instance_id": "ag_01ARZ3NDEKTSV4RRFFQ69G5FAV",
                  "name": "fixture", "role": "orchestrator", "parent_id": None},
        "type": "agent.tool.request", "data": data,
    }
    jwks = {"keys": [
        {"kid": kid, "kty": "OKP", "crv": "Ed25519", "x": b64(signer.public_key().public_bytes_raw())}
        for kid, signer in [("scoped", key), ("legacy", legacy)]
    ]}
    return parse_event(envelope), jwks, payload


@pytest.mark.parametrize("async_mode", [False, True])
async def test_scoped_validates_its_own_key_and_application_scope(async_mode):
    event, jwks, payload = fixture()
    calls = []

    def fetch():
        calls.append(True)
        return jwks

    async def afetch():
        return fetch()

    verifier = AsyncJwksVerifier(afetch) if async_mode else JwksVerifier(fetch)

    async def check(ev, chat, turn):
        value = verifier.verify_scoped(ev, chat, turn)
        return await value if async_mode else value

    assert await check(event, CHAT, TURN) == payload
    with pytest.raises(ToolVerificationError):
        await check(event, CHAT, TURN[:-1] + "0")
    assert len(calls) == 1

    legacy_event, _, _ = fixture(scoped=False)
    with pytest.raises(ToolVerificationError):
        await check(legacy_event, CHAT, TURN)
    assert len(calls) == 1


@pytest.mark.parametrize("async_mode", [False, True])
async def test_foreground_runner_selects_scoped_verification(async_mode):
    from types import SimpleNamespace

    from envai import AsyncClientToolRunner, ClientToolRegistry, ClientToolRunner, MemoryToolState

    event, jwks, _ = fixture()
    registry = ClientToolRegistry()
    outputs = []

    def sent(*args, **kwargs):
        outputs.append(kwargs["body"]["output"])

    async def sent_async(*args, **kwargs):
        sent(*args, **kwargs)

    async def fetch_async():
        return jwks

    async def handler_async(args, _):
        return args

    registry.register("fixture", handler_async if async_mode else lambda args, _: args,
                      {"type": "object"})
    runner_type = AsyncClientToolRunner if async_mode else ClientToolRunner
    client = SimpleNamespace(chats=SimpleNamespace(submit_tool_output=sent_async if async_mode else sent))
    kwargs = {"store": MemoryToolState(), "scope": "fixture", "chat_id": CHAT,
              "turn_id": TURN, "require_scoped_signatures": True}
    if async_mode:
        async with runner_type(client, registry, verifier=AsyncJwksVerifier(fetch_async), **kwargs) as runner:
            await runner.consume(event)
            await runner.wait()
    else:
        with runner_type(client, registry, verifier=JwksVerifier(lambda: jwks), **kwargs) as runner:
            runner.consume(event)
            runner.wait()
    assert outputs == ['{"num":42}']
