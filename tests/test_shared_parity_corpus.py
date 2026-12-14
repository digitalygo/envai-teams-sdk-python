"""The frozen shared parity corpus, run through the real public transport.

Every case of ``fixtures/parity/sdk-parity-accepted.json`` (corpus
``sdk-parity-accepted``, revision 3, 53 case ids) is consumed in both the
synchronous and the asynchronous client through a loopback HTTP server, the
public client constructor and the public operation, stream and waiter entry
points only.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import parity_harness as harness
import pytest

from envai import AsyncEnvaiClient, EnvaiClient

CORPUS = harness.load_corpus()
CASES = CORPUS["cases"]
MODES = ("sync", "async")
STATUS_ONLY_CASES = [
    case for case in CASES
    if (case["expect"].get("error") or {}).get("classification_derived_from")
]


def make_client(mode: str, server: harness.HarnessServer, case: dict[str, Any]):
    legacy = case["operation"].endswith("Legacy")
    cls = AsyncEnvaiClient if mode == "async" else EnvaiClient
    return cls(
        harness.SYNTHETIC_KEY,
        base_url=server.base_url,
        contract_version=2 if legacy else 3,
        native_tasks=False if legacy else harness.case_opted_in(case),
        timeout=10,
        connect_timeout=5,
        stream_read_timeout=10,
    )


async def call(kind: str, method: Any, *args: Any, **kwargs: Any) -> Any:
    result = method(*args, **kwargs)
    return await result if kind == "async" else result


async def call_operation(mode: str, client: Any, case: dict[str, Any], tmp: Path) -> Any:
    operation = case["client"]["entry"]["id"]
    if operation == "createApiKey":
        return await call(mode, client.api_keys.create, body={"name": harness.argument(CORPUS, case, "name")})
    if operation == "listApiKeys":
        return await call(mode, client.api_keys.list)
    if operation == "deleteApiKey":
        return await call(mode, client.api_keys.delete, harness.argument(CORPUS, case, "api_key_id"))
    if operation == "uploadChatAttachment":
        spec = harness.argument(CORPUS, case, "file")
        path = tmp / spec["filename"]
        path.write_bytes(b"x" * int(spec["bytes"]))
        kwargs: dict[str, Any] = {
            "idempotency_key": harness.argument(CORPUS, case, "idempotency_key"),
        }
        if harness.has_argument(case, "mode"):
            kwargs["mode"] = harness.argument(CORPUS, case, "mode")
        return await call(
            mode,
            client.attachments.upload_file,
            harness.argument(CORPUS, case, "workspace_id"),
            harness.argument(CORPUS, case, "chat_id"),
            path,
            **kwargs,
        )
    if operation == "sendChatMessage":
        body = harness.message_body(CORPUS, case)
        return await call(
            mode,
            client.chats.send_message,
            harness.argument(CORPUS, case, "chat_id"),
            body=body,
            idempotency_key=harness.argument(CORPUS, case, "idempotency_key"),
        )
    if operation == "recoverChatDictionary":
        turn_id = harness.argument(CORPUS, case, "turn_id") if harness.has_argument(case, "turn_id") else None
        return await call(
            mode, client.chats.recover_dictionary,
            harness.argument(CORPUS, case, "chat_id"), turn_id=turn_id,
        )
    if operation == "getCapabilities":
        return await call(mode, client.capabilities.get)
    if operation == "getCapabilitiesLegacy":
        return await call(mode, client.get_capabilities_legacy)
    if operation == "listWorkspaces":
        project = harness.argument(CORPUS, case, "project_id") if harness.has_argument(case, "project_id") else None
        return await call(mode, client.workspaces.list, x_envai_project_id=project)
    raise AssertionError(f"unsupported operation entry {operation}")


async def call_stream(mode: str, client: Any, case: dict[str, Any], after: int) -> list[Any]:
    entry = case["client"]["entry"]["id"]
    chat_id = harness.argument(CORPUS, case, "chat_id")
    method = client.stream_chat_events_legacy if entry.endswith("Legacy") else client.stream_chat_events
    stream = method(chat_id, after=after)
    events: list[Any] = []
    # An error case expects no decoded event; one read still proves the answer.
    try:
        for _ in range(max(1, len(case["expect"].get("events") or []))):
            if mode == "async":
                events.append(await stream.__anext__())
            else:
                events.append(next(stream))
    finally:
        if mode == "async":
            await stream.aclose()
        else:
            stream.close()
    return events


async def call_waiter(mode: str, client: Any, case: dict[str, Any], server: harness.HarnessServer) -> Any:
    interval, timeout = harness.waiter_bounds(case)
    chat_id = harness.argument(CORPUS, case, "chat_id")
    task_id = harness.argument(CORPUS, case, "task_id")
    if case["client"]["entry"]["mode"] == "independent":
        with pytest.MonkeyPatch.context() as patch:
            if case["id"] == "independent.timeout.terminal_after_deadline":
                # Override only the SDK's clock and poll waits, not the event loop,
                # HTTP timeouts, socket operations or the process-wide time module.
                clock = server.clock = harness.WaiterClock()
                patch.setattr("envai.client.time", clock)
                patch.setattr("envai._transport.time", clock)
                patch.setattr(server.cancel, "wait", clock.sleep)
                patch.setattr("envai._transport.asyncio", SimpleNamespace(
                    **{**vars(asyncio), "sleep": clock.async_sleep}
                ))
            server.start_waiter(timeout)
            return await call(
                mode, client.chats.wait_for_independent_job, chat_id, task_id,
                timeout=timeout, poll_interval=interval, cancel=server.cancel,
            )
    server.start_waiter(timeout)
    request = harness.argument(CORPUS, case, "request")
    return await call(
        mode, client.chats.resume_delegated_job, chat_id, task_id,
        receipt=harness.receipt_model(CORPUS, case),
        origin_turn_id=request["origin_turn_id"] if isinstance(request, dict) else None,
        timeout=timeout, poll_interval=interval, cancel=server.cancel,
    )


async def run_case(
    mode: str, case: dict[str, Any], tmp: Path, served: dict[str, Any] | None = None,
) -> tuple[Any, list[Any], BaseException | None, list[Any]]:
    server = harness.HarnessServer(CORPUS, served or case)
    client = make_client(mode, server, case)
    value: Any = None
    events: list[Any] = []
    error: BaseException | None = None
    try:
        kind = case["client"]["entry"]["kind"]
        if kind == "operation":
            value = await call_operation(mode, client, case, tmp)
        elif kind == "stream":
            events = await call_stream(mode, client, case, harness.stream_cursor(case))
        elif kind == "waiter":
            value = await call_waiter(mode, client, case, server)
        else:
            raise AssertionError(f"unsupported client entry {case['client']['entry']}")
    except Exception as exc:  # the harness classifies every SDK answer
        error = exc
    finally:
        if mode == "async":
            await client.aclose()
        else:
            client.close()
    try:
        if case["id"] == "independent.timeout.terminal_after_deadline":
            server.assert_late_terminal()
            terminal = server.recorded()[-1]
            print(f"{mode} (virtual seconds from invocation): GET capabilities, GET running, GET completed in flight at "
                  f"{terminal.received_at}, deadline {server.deadline}, attempted at "
                  f"{terminal.attempted_at}, {type(error).__name__}; no retry or mutation")
        requests = server.recorded()
    finally:
        server.close()
    if server.unscripted:
        raise AssertionError(f"unscripted requests: {server.unscripted}")
    if server.exhausted:
        raise AssertionError(f"exhausted routes: {server.exhausted}")
    return value, events, error, requests


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
async def test_shared_parity_corpus(mode: str, case: dict[str, Any], tmp_path: Path) -> None:
    value, events, error, requests = await run_case(mode, case, tmp_path)
    harness.assert_wire(case, requests)
    harness.assert_negotiation(case, requests)
    harness.assert_verbatim(case, requests)
    harness.assert_request(case, requests)
    if case["expect"]["outcome"] == "error":
        harness.assert_error(case, error, requests)
        return
    if error is not None:
        raise AssertionError(f"{case['id']}: unexpected error {error!r}")
    harness.assert_result(case, value, requests)
    harness.assert_events(case, events)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", STATUS_ONLY_CASES, ids=[case["id"] for case in STATUS_ONLY_CASES])
async def test_classification_is_derived_from_the_status_alone(
    mode: str, case: dict[str, Any], tmp_path: Path,
) -> None:
    """A returned field must never decide the classification of the failure."""
    adversarial = harness.adversarial_case(case)
    _, _, error, requests = await run_case(mode, case, tmp_path, served=adversarial)
    harness.assert_wire(case, requests)
    harness.assert_negotiation(case, requests)
    harness.assert_error(case, error, requests)
    harness.assert_not_surfaced(
        error, ["error.code", "error.message", "error.details"], requests[-1].response_body
    )


def test_every_case_id_is_consumed() -> None:
    ids = [case["id"] for case in CASES]
    assert len(ids) == harness.CASE_COUNT == len(set(ids))
    assert set(ids) == {case["id"] for case in CASES}
    for case in CASES:
        assert case["client"]["entry"]["kind"] in ("operation", "stream", "waiter")


def test_corpus_identity_is_frozen() -> None:
    raw = harness.CORPUS_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == harness.CORPUS_SHA256
    assert CORPUS["corpus_id"] == harness.CORPUS_ID
    assert CORPUS["server_pin"] == harness.SERVER_PIN
    assert CORPUS["revision"] == harness.CORPUS_REVISION
    assert len(CORPUS["cases"]) == harness.CASE_COUNT


def test_successful_answers_script_their_acknowledgment() -> None:
    """The corpus acknowledges every successful answer; the harness adds nothing."""
    for case in CASES:
        for route in case["routes"]:
            for response in route["responses"]:
                headers = {
                    name.lower(): value
                    for name, value in (response.get("headers") or {}).items()
                }
                if 200 <= response["status"] < 300:
                    assert headers.get("x-envai-contract-version") in ("2", "3"), case["id"]


def test_delayed_response_is_held_until_the_waiter_deadline() -> None:
    """An ``after_deadline`` answer is served only after harness.timeout_ms elapsed."""
    import time

    import httpx

    case = next(
        case for case in CASES if case["id"] == "independent.timeout.terminal_after_deadline"
    )
    route = next(route for route in case["routes"] if "/tasks/" in route["path"])
    headers = {
        "Authorization": f"Bearer {harness.SYNTHETIC_KEY}",
        "X-Envai-Contract-Version": "3",
        "X-Envai-Extensions": "native-tasks-v1",
    }
    server = harness.HarnessServer(CORPUS, case)
    try:
        url = server.base_url + "/api/v1" + route["path"]
        with httpx.Client(timeout=5) as client:
            server.start_waiter(harness.waiter_bounds(case)[1])
            assert client.get(url, headers=headers).json()["status"] == "running"
            assert time.monotonic() < server.deadline
            assert client.get(url, headers=headers).json()["status"] == "completed"
            assert time.monotonic() > server.deadline
            assert server.terminal_attempted.wait(timeout=2)
            assert len(server.recorded()) == 2
    finally:
        server.close()
