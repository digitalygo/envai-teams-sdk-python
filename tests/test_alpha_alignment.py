"""Public client and SSE vectors for the current alpha contract."""
from __future__ import annotations

import copy
import inspect
import json

import httpx
import pytest
from negotiated_transport import negotiated_transport

from envai import AsyncEnvaiClient, EnvaiClient
from envai.errors import ProtocolError, ServerError
from envai.event_models import AgentArtifactEvent
from envai.events import parse_event

WORKSPACE = "ws_01ARZ3NDEKTSV4RRFFQ69G5FAV"
FIELDS = {
    "path": "/artifact/report.png",
    "generation_id": "gen_example",
    "expires_at": "2027-01-01T10:00:00Z",
}
IMAGE = {"artifact_id": "artifact_example", "name": "report.png", "media_type": "image/png", "size": 8}


@pytest.mark.parametrize("extra", [{}, {"path": FIELDS["path"]}, {k: v for k, v in FIELDS.items() if k != "path"}])
def test_artifact_event_is_typed(valid_events, extra):
    event = copy.deepcopy(next(item for item in valid_events if item["type"] == "agent.started"))
    event.update(v=3, type="agent.artifact", data=IMAGE | extra)
    parsed = parse_event(json.dumps(event))
    assert isinstance(parsed, AgentArtifactEvent)
    assert parsed.data.model_dump(exclude_none=True) == IMAGE | extra
    event["data"]["not_in_contract"] = 1
    with pytest.raises(ProtocolError):
        parse_event(event)


async def close(client):
    if isinstance(client, AsyncEnvaiClient):
        await client.aclose()
    else:
        client.close()


async def resolve(maybe_awaitable):
    return await maybe_awaitable if inspect.isawaitable(maybe_awaitable) else maybe_awaitable


@pytest.mark.parametrize("client_type", [EnvaiClient, AsyncEnvaiClient])
async def test_workspace_file_wiki_entry_is_typed(client_type):
    payload = {
        "path": "/artifact",
        "name": "artifact",
        "type": "directory",
        "size": 0,
        "modified_at": None,
        "mime_type": None,
        "entries": [{
            "path": "/artifact/report.png",
            "name": "report.png",
            "type": "file",
            "size": 8,
            "modified_at": None,
            "mime_type": "image/png",
            "wiki": {"id": "art_example", "kind": "artifact", "revision": 1, "status": "live"},
        }],
    }
    transport = negotiated_transport(lambda _: httpx.Response(200, json={"data": payload}))
    client = client_type("fixture-key", transport=transport)
    try:
        result = await resolve(client.index_workspace_files(WORKSPACE, path="/artifact"))
        assert result.entries[0].wiki.id == "art_example"
        assert result.entries[0].wiki.revision == 1
    finally:
        await close(client)


@pytest.mark.parametrize("client_type", [EnvaiClient, AsyncEnvaiClient])
async def test_images_configuration_failure_preserves_code(client_type):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            503, json={"error": {
                "type": "provider_configuration_error",
                "code": "provider_configuration_error",
                "message": "Provider unavailable",
            }}
        )

    client = client_type("fixture-key", transport=negotiated_transport(respond))
    try:
        with pytest.raises(ServerError) as error:
            await resolve(client.create_image_generation(body={
                "model": "fixture",
                "prompt": "Fixture",
                "webhook_url": "https://example.test/fixture",
            }))
        assert error.value.code == "provider_configuration_error"
        assert [req.method for req in calls] == ["POST"]
    finally:
        await close(client)


@pytest.mark.parametrize("client_type", [EnvaiClient, AsyncEnvaiClient])
@pytest.mark.parametrize("status,error,expected", [
    # Pinned product and resource answers surface as API errors.
    (426, {"type": "chat_attachments_unavailable", "code": "chat_attachments_unavailable"},
     "api"),
    (404, {"type": "not_found", "code": "task_unknown"}, "api"),
    (404, {"type": "not_found"}, "api"),
    # Every other identity keeps the strict contract rejection.
    (426, {"type": "unknown_state"}, "compatibility"),
    (404, {"type": "unknown_state"}, "compatibility"),
    (404, {"type": "not_found", "code": "unsupported_contract_version"}, "compatibility"),
    (404, None, "compatibility"),
])
async def test_only_pinned_product_answers_leave_the_contract_classification(
    client_type, status, error, expected,
):
    """A 404 or 426 surfaces as an API error only for a known pinned identity."""
    from envai.errors import CompatibilityError, EnvaiError

    body = {"error": error} if error is not None else {"detail": "no envelope"}

    def handler(request):
        assert request.url.path.endswith("/tasks/task")
        return httpx.Response(status, json=body)

    client = client_type("secret", native_tasks=True, transport=negotiated_transport(handler))
    try:
        if expected == "compatibility":
            with pytest.raises(CompatibilityError):
                await resolve(client.chats.get_task("chat", "task"))
        else:
            with pytest.raises(EnvaiError) as failure:
                await resolve(client.chats.get_task("chat", "task"))
            assert not isinstance(failure.value, CompatibilityError)
            assert failure.value.http_status == status
    finally:
        await close(client)
