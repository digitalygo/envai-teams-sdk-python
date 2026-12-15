"""Client contract for opt-in encrypted image generation status reads."""

from __future__ import annotations

import inspect

import httpx
import pytest

from envai import AsyncEnvaiClient, EnvaiClient
from envai._schema import OPERATIONS
from envai.errors import NotFoundError

RECORD = "igr_01ARZ3NDEKTSV4RRFFQ69G5FAV"
CREATED_AT = "2026-12-15T12:00:00Z"


@pytest.mark.parametrize("async_client", [False, True])
@pytest.mark.parametrize("service", [False, True])
@pytest.mark.parametrize(
    ("kwargs", "expected_query", "missing_key"),
    [
        ({}, b"", False),
        ({"require_encryption": None}, b"", False),
        ({"require_encryption": "1"}, b"require_encryption=1", False),
        ({"require_encryption": "1"}, b"require_encryption=1", True),
    ],
)
async def test_image_read_encryption_is_opt_in(
    async_client, service, kwargs, expected_query, missing_key
):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == f"/api/v1/images/generations/{RECORD}"
        assert request.url.query == expected_query
        if missing_key:
            return httpx.Response(
                404, json={"error": {"type": "not_found", "message": "Not found"}}
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": RECORD,
                    "status": "queued",
                    "provider": "synthetic",
                    "initial_provider": "synthetic",
                    "routed": False,
                    "model": "synthetic/image",
                    "created_at": CREATED_AT,
                    "submitted_at": None,
                    "completed_at": None,
                    "expires_at": "2026-12-15T14:00:00Z",
                }
            },
        )

    client = (AsyncEnvaiClient if async_client else EnvaiClient)(
        "synthetic", base_url="https://envai.example", transport=httpx.MockTransport(handler)
    )
    getter = client.images.get if service else client.get_image_generation

    async def get():
        result = getter(RECORD, **kwargs)
        return await result if inspect.isawaitable(result) else result

    try:
        if missing_key:
            with pytest.raises(NotFoundError) as err:
                await get()
            assert err.value.http_status == 404
        else:
            assert (await get()).id == RECORD
        assert len(requests) == 1
    finally:
        if async_client:
            await client.aclose()
        else:
            client.close()


def test_session_only_dashboard_reads_stay_out_of_project_sdk():
    assert "listImageGenerations" not in OPERATIONS
    assert "getImageGenerationHistory" not in OPERATIONS
    for client_type in (EnvaiClient, AsyncEnvaiClient):
        assert not hasattr(client_type, "list_image_generations")
        assert not hasattr(client_type, "get_image_generation_history")
