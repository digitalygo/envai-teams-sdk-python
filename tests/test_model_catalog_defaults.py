"""The active catalog may explicitly report an unconfigured role default."""

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError

from envai import AsyncEnvaiClient, EnvaiClient, models
from envai.errors import ProtocolError


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("orchestrator,subagent", [
    (None, None), ("vendor/root", None), (None, "vendor/child"),
    ("vendor/root", "vendor/child"),
])
async def test_catalog_accepts_explicit_nullable_required_defaults(async_mode, orchestrator, subagent):
    defaults = {"orchestrator": orchestrator, "subagent": subagent}
    payload = {"object": "list", "data": [], "defaults": defaults}
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json=payload)

    client = (AsyncEnvaiClient if async_mode else EnvaiClient)(
        "key", transport=httpx.MockTransport(handler)
    )
    try:
        result = await client.models.list() if async_mode else client.models.list()
        assert isinstance(result, models.ModelList)
        assert result.defaults.model_dump(exclude_unset=True) == defaults
        assert result.defaults.orchestrator == orchestrator
        assert result.defaults.subagent == subagent
        assert len(seen) == 1 and seen[0][0] == "GET" and seen[0][1].endswith("/models")
    finally:
        if async_mode:
            await client.aclose()
        else:
            client.close()


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("payload", [
    {"object": "list", "data": []},
    {"object": "list", "data": [], "defaults": None},
    {"object": "list", "data": [], "defaults": []},
    {"object": "list", "data": [], "defaults": {}},
    {"object": "list", "data": [], "defaults": {"orchestrator": None}},
    {"object": "list", "data": [], "defaults": {"subagent": None}},
    {"object": "list", "data": [], "defaults": {"orchestrator": 1, "subagent": None}},
    {"object": "list", "data": [], "defaults": {"orchestrator": None, "subagent": True}},
    {"object": "list", "data": [], "defaults": {"orchestrator": [], "subagent": None}},
    {"object": "list", "data": [], "defaults": {"orchestrator": None, "subagent": {}}},
    {"object": "wrong", "data": [], "defaults": {"orchestrator": None, "subagent": None}},
    {"object": "list", "data": [{}], "defaults": {"orchestrator": None, "subagent": None}},
])
async def test_catalog_still_rejects_missing_or_malformed_defaults_and_other_fields(async_mode, payload):
    client = (AsyncEnvaiClient if async_mode else EnvaiClient)(
        "key", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    try:
        with pytest.raises(ProtocolError):
            if async_mode:
                await client.models.list()
            else:
                client.models.list()
    finally:
        if async_mode:
            await client.aclose()
        else:
            client.close()


@pytest.mark.parametrize("value", [b"vendor/model", bytearray(b"vendor/model"), 1, True, [], {}])
@pytest.mark.parametrize("role", ["orchestrator", "subagent"])
def test_defaults_dto_never_coerces_non_string_non_null_values(role, value):
    with pytest.raises(PydanticValidationError):
        models.ModelDefaults.model_validate({"orchestrator": None, "subagent": None, role: value})


@pytest.mark.parametrize("value", [{}, {"subagent": None}, {"orchestrator": None}])
def test_defaults_dto_requires_both_roles_even_if_unconfigured(value):
    with pytest.raises(PydanticValidationError):
        models.ModelDefaults.model_validate(value)
