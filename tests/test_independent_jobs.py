"""Offline independent jobs, originless delivery and finite choice contracts."""

import threading
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
from negotiated_transport import CAPABILITIES

from envai import AsyncEnvaiClient, EnvaiClient, RetryPolicy, _transport, models
from envai.errors import (
    CancelledError,
    CompatibilityError,
    DeadlineExceeded,
    ProtocolError,
    TransportError,
)

FEATURES = ["detached_background", "independent_jobs", "finite_choice_classification",
            "originless_deliveries", "native_deliveries", "strict_model"]
ACK = {"X-Envai-Contract-Version": "3", "X-Envai-Extensions": "native-tasks-v1"}
CHOICE = {"request_id": "choice-1", "context": {"output": "full"}, "question": "Next?",
          "choices": [{"label": "Continue", "description": "Ready"},
                      {"label": "Ask", "description": "Missing input"}]}
RESULT = {"request_id": "choice-1", "choice": "Continue", "model": "configured", "invocation_id": "i"}
TASK = {"task_id": "task", "origin_turn_id": "", "target_chat_id": "chat",
        "status": "completed", "output": "final", "result_turn_id": "final-turn"}
JOB = {"workspace_id": "w", "request_id": "job-1", "prompt": "Work", "strict_model": True}
DELIVERY = {"workspace_id": "w", "event_id": "notice", "task_id": "task",
            "status": "completed", "output": "full", "strict_model": True}


def transport(handler, seen, features=FEATURES, ack=ACK):
    def respond(request):
        assert request.headers["X-Envai-Extensions"] == "native-tasks-v1"
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={**CAPABILITIES, "features": features}, headers=ACK)
        seen.append(request)
        response = handler(request)
        response.headers.update(ack)
        return response
    return httpx.MockTransport(respond)


@pytest.mark.parametrize("async_", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("change,valid", [
    ("origin_empty", False), ("origin_omitted", False), ("origin_unknown", True),
    ("target_omitted", True), ("target_conflict", False), ("task_conflict", False),
])
async def test_receipt_only_delegated_identity(async_, change, valid):
    seen = []
    snapshot = {**TASK, "target_chat_id": "target", "origin_turn_id": "unknown-turn"}
    if change == "origin_empty":
        snapshot["origin_turn_id"] = ""
    elif change == "origin_omitted":
        del snapshot["origin_turn_id"]
    elif change == "target_omitted":
        del snapshot["target_chat_id"]
    elif change == "target_conflict":
        snapshot["target_chat_id"] = "other"
    elif change == "task_conflict":
        snapshot["task_id"] = "other"
    receipt = models.TeamDelegationReceipt(task_id="task", target_chat_id="target", turn_id="task")
    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(lambda _: httpx.Response(200, json=snapshot), seen,
                            features=[*FEATURES, "delegated_job_lifecycle"]))
    try:
        with nullcontext() if valid else pytest.raises(ProtocolError):
            job = client.chats.resume_delegated_job("chat", "task", receipt=receipt)
            result = await job if async_ else job
            assert result.task_id == receipt.task_id and result.origin_turn_id == "unknown-turn"
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/api/v1/atp/v3/chats/chat/tasks/task")]


@pytest.mark.parametrize("async_", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("mode", ["independent", "delegated"])
@pytest.mark.parametrize("stop", ["capability.timeout", "capability.cancelled", "shared_budget",
                                  "poll.cancelled_local", "late_delivery", "timely"])
async def test_waiter_budget(async_, mode, stop, monkeypatch):
    # Advance only the SDK clock, not the event loop. Negotiation uses 4 of 10 seconds.
    now = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("envai.client.time", clock)
    monkeypatch.setattr(_transport, "time", clock)
    seen = []
    cancel = threading.Event()
    delegated = mode == "delegated"

    def answer(request):
        nonlocal now
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/capabilities"):
            now = 10 if stop == "capability.timeout" else 4
            if stop == "capability.cancelled":
                cancel.set()
            body = {**CAPABILITIES, "features": [*FEATURES, "delegated_job_lifecycle"]}
        else:
            assert now == 4
            now = 11 if stop == "shared_budget" else 9
            if stop == "poll.cancelled_local":
                cancel.set()
            body = {**TASK, "origin_turn_id": "origin" if delegated else ""}
        return httpx.Response(200, json=body, headers=ACK)

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=httpx.MockTransport(answer))
    if stop == "late_delivery":
        # Deliver a valid decoded task to the waiter *after* transport checks passed.
        read = client.chats._read_job_task

        def delayed(*args, **kwargs):
            nonlocal now
            task = read(*args, **kwargs)
            now = 11
            return task

        async def delayed_async(*args, **kwargs):
            nonlocal now
            task = await read(*args, **kwargs)
            now = 11
            return task

        monkeypatch.setattr(client.chats, "_read_job_task", delayed_async if async_ else delayed)
    options = dict(timeout=10, cancel=cancel)
    waiter = client.chats.wait_for_independent_job
    if delegated:
        options["receipt"] = models.TeamDelegationReceipt(task_id="task", target_chat_id="chat",
                                                        turn_id="task")
        waiter = client.chats.resume_delegated_job
    expected = CancelledError if "cancelled" in stop else DeadlineExceeded
    try:
        with nullcontext() if stop == "timely" else pytest.raises(expected):
            job = waiter("chat", "task", **options)
            result = await job if async_ else job
            assert result.status == "completed"
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    expected_wire = [("GET", "/api/v1/atp/v3/capabilities")]
    if not stop.startswith("capability."):
        expected_wire.append(("GET", "/api/v1/atp/v3/chats/chat/tasks/task"))
    assert seen == expected_wire


@pytest.mark.parametrize("async_", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("mode", ["independent", "delegated"])
@pytest.mark.parametrize("phase", ["capability", "poll"])
@pytest.mark.parametrize("stop", ["deadline", "cancel", "live"])
@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.DecodingError])
async def test_waiter_final_request_error(async_, mode, phase, stop, error, monkeypatch):
    now = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr("envai.client.time", clock)
    monkeypatch.setattr(_transport, "time", clock)
    cancel = threading.Event()
    seen = []

    def answer(request):
        nonlocal now
        seen.append((request.method, request.url.path))
        if phase == "poll" and request.url.path.endswith("/capabilities"):
            now = 4
            body = {**CAPABILITIES, "features": [*FEATURES, "delegated_job_lifecycle"]}
            return httpx.Response(200, json=body, headers=ACK)
        if stop == "deadline":
            now = 10
        elif stop == "cancel":
            cancel.set()
        raise error("read failed", request=request)

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        retry=RetryPolicy(max_retries=0), transport=httpx.MockTransport(answer))
    options = dict(timeout=10, cancel=cancel)
    waiter = client.chats.wait_for_independent_job
    if mode == "delegated":
        options["receipt"] = models.TeamDelegationReceipt(task_id="task", target_chat_id="chat",
                                                        turn_id="task")
        waiter = client.chats.resume_delegated_job
    expected = {"deadline": DeadlineExceeded, "cancel": CancelledError,
                "live": TransportError if error is httpx.ReadTimeout else error}[stop]
    try:
        with pytest.raises(expected) as caught:
            job = waiter("chat", "task", **options)
            if async_:
                await job
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert type(caught.value) is expected
    if stop != "live":
        assert caught.value.__context__ is caught.value.__cause__ is None
    elif error is httpx.ReadTimeout:
        assert isinstance(caught.value.__cause__, error)
    expected_wire = [("GET", "/api/v1/atp/v3/capabilities")]
    if phase == "poll":
        expected_wire.append(("GET", "/api/v1/atp/v3/chats/chat/tasks/task"))
    assert seen == expected_wire


@pytest.mark.parametrize("async_", [False, True])
async def test_native_routes_and_final_job_wait(async_):
    seen = []
    def handler(request):
        if request.url.path.endswith('/jobs'):
            return httpx.Response(202, json={"task_id": "task", "turn_id": "initial-turn"})
        if request.url.path.endswith('/classify-choice'):
            return httpx.Response(200, json=RESULT)
        if request.url.path.endswith('/deliveries'):
            return httpx.Response(202, json={"event_id": "notice", "status": "queued", "duplicate": False})
        return httpx.Response(200, json=TASK)
    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True, transport=transport(handler, seen))
    async def call(method, *args, **kwargs):
        result = method(*args, **kwargs)
        return await result if async_ else result
    receipt = await call(client.chats.start_job, "chat", body=JOB)
    assert receipt.turn_id == "initial-turn"
    result = await call(client.chats.classify_choice, "chat", body=CHOICE)
    assert result.choice == "Continue"
    await call(client.chats.deliver, "chat", body=DELIVERY)
    await call(client.chats.deliver, "chat", body={**DELIVERY, "origin_turn_id": ""})
    final = await call(client.chats.wait_for_independent_job, "chat", "task", timeout=1, poll_interval=.001)
    assert final.output == "final" and final.result_turn_id != receipt.turn_id
    assert all(request.url.path.startswith('/api/v1/atp/v3/chats/chat/') for request in seen)
    if async_:
        await client.aclose()
    else:
        client.close()


@pytest.mark.parametrize("method,body,missing", [("start_job", JOB, "independent_jobs"),
    ("start_job", JOB, "strict_model"), ("classify_choice", CHOICE, "finite_choice_classification"),
    ("deliver", DELIVERY, "originless_deliveries"), ("deliver", DELIVERY, "strict_model")])
def test_missing_capability_never_mutates(method, body, missing):
    seen = []
    with EnvaiClient("test", native_tasks=True, transport=transport(lambda r: pytest.fail('mutation'), seen,
            [feature for feature in FEATURES if feature != missing])) as client:
        with pytest.raises(CompatibilityError):
            getattr(client.chats, method)("chat", body=body)
    assert not seen


@pytest.mark.parametrize("patch", [{"context": None}, {"question": " "},
    {"question": "é" * 5000}, {"request_id": " "}, {"context": "x" * (1 << 20)},
    {"choices": [{"label": "Same", "description": "x"}] * 2},
    {"choices": [{"label": " edge", "description": "x"}, CHOICE['choices'][1]]},
    {"choices": [{"label": "bad\nlabel", "description": "x"}, CHOICE['choices'][1]]},
    {"choices": [{"label": "é"*100, "description": "x"}, CHOICE['choices'][1]]},
    {"choices": [{"label": "Ok", "description": " "}, CHOICE['choices'][1]]},
    {"choices": [{"label": "Ok", "description": "é"*3000}, CHOICE['choices'][1]]}])
def test_invalid_choices_fail_before_network(patch):
    with EnvaiClient("test", native_tasks=True, transport=httpx.MockTransport(lambda r: pytest.fail('network'))) as client:
        with pytest.raises(ValueError):
            client.chats.classify_choice("chat", body={**CHOICE, **patch})


@pytest.mark.parametrize("method,body,response", [("start_job", JOB, {"task_id": "", "turn_id": "t"}),
    ("start_job", JOB, {"task_id": "task", "turn_id": ""}),
    *[("classify_choice", CHOICE, {**RESULT, **patch}) for patch in [{"choice": "Invented"},
       {"request_id": "other"}, {"model": ""}, {"invocation_id": ""}]]])
def test_response_identity_is_closed(method, body, response):
    seen = []
    with EnvaiClient("test", native_tasks=True, transport=transport(lambda r: httpx.Response(200,json=response), seen)) as client:
        with pytest.raises(ProtocolError):
            getattr(client.chats, method)("chat", body=body)
    assert len(seen) == 1


@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize("patch", [{"task_id": "wrong"}, {"origin_turn_id": "other"}, {"target_chat_id": "other"}])
async def test_independent_wait_rejects_other_identity(async_, patch):
    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(lambda r: httpx.Response(200,json={**TASK, **patch}), []))
    with pytest.raises(ProtocolError):
        result = client.chats.wait_for_independent_job("chat", "task", timeout=.2)
        if async_:
            await result
    if async_:
        await client.aclose()
    else:
        client.close()


@pytest.mark.parametrize("method,body", [("start_job",JOB),("classify_choice",CHOICE),("deliver",DELIVERY)])
def test_uncertain_mutations_are_never_retried(method, body):
    seen=[]
    def lost(request):
        raise httpx.ReadError('lost')
    with EnvaiClient("test", native_tasks=True, transport=transport(lost,seen)) as client:
        with pytest.raises(TransportError):
            getattr(client.chats,method)("chat",body=body)
    assert len(seen)==1


def test_empty_origin_requires_capability_and_ack():
    with EnvaiClient("test", native_tasks=True, transport=transport(lambda r: httpx.Response(200,json=TASK),[],
            [feature for feature in FEATURES if feature!='independent_jobs'])) as client:
        with pytest.raises(CompatibilityError):
            client.chats.get_task("chat","task")
    with EnvaiClient("test", native_tasks=True, transport=transport(lambda r: httpx.Response(200,json=RESULT),[],ack={})) as client:
        with pytest.raises(CompatibilityError):
            client.chats.classify_choice("chat",body=CHOICE)
    with EnvaiClient("test") as client:
        with pytest.raises(CompatibilityError):
            client.chats.start_job("chat",body=JOB)
        with pytest.raises(CompatibilityError):
            client.chats.wait_for_independent_job("chat","task")


@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize("with_cancel", [False, True])
async def test_independent_wait_polls_until_final_without_mutation(async_, with_cancel):
    import threading

    seen = []
    def handler(request):
        return httpx.Response(200, json={**TASK, "status": "running" if len(seen) == 1 else "completed"})
    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(handler, seen))
    result = client.chats.wait_for_independent_job("chat", "task", timeout=1,
        poll_interval=.001, cancel=threading.Event() if with_cancel else None)
    if async_:
        result = await result
        await client.aclose()
    else:
        client.close()
    assert result.output == "final" and len(seen) == 2
    assert all(request.method == "GET" for request in seen)


async def test_async_wait_requires_opt_in_and_feature():
    async with AsyncEnvaiClient("test") as client:
        with pytest.raises(CompatibilityError):
            await client.chats.wait_for_independent_job("chat", "task")
    async with AsyncEnvaiClient("test", native_tasks=True,
            transport=transport(lambda r: pytest.fail("task read"), [], [])) as client:
        with pytest.raises(CompatibilityError):
            await client.chats.wait_for_independent_job("chat", "task")


@pytest.mark.parametrize("async_", [False, True])
async def test_delayed_terminal_answer_ends_at_the_deadline_without_mutation(async_):
    """A delayed terminal answer stays a timeout and never cancels remotely."""
    import time

    seen = []

    def handler(request):
        time.sleep(0.25)
        return httpx.Response(200, json={**TASK, "status": "completed"})

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(handler, seen))
    try:
        with pytest.raises(DeadlineExceeded):
            result = client.chats.wait_for_independent_job("chat", "task", timeout=0.1,
                poll_interval=.001)
            if async_:
                await result
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert seen and all(request.method == "GET" for request in seen)
    assert not any("cancel" in request.url.path for request in seen)


@pytest.mark.parametrize("async_", [False, True])
@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_terminal_snapshot_read_after_the_deadline_is_not_an_outcome(
    async_, terminal, monkeypatch,
):
    """The deadline owns the result even when the read itself already returned."""
    import time

    seen = []
    gates = []

    def late(chat_id, task_id, *, gate, request_options):
        gates.append(gate)
        time.sleep(0.15)
        return {**TASK, "status": terminal}

    async def late_async(chat_id, task_id, *, gate, request_options):
        return late(chat_id, task_id, gate=gate, request_options=request_options)

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(lambda r: httpx.Response(200, json=TASK), seen))
    monkeypatch.setattr(client.chats, "_read_job_task", late_async if async_ else late)
    try:
        with pytest.raises(DeadlineExceeded):
            result = client.chats.wait_for_independent_job("chat", "task", timeout=0.05,
                poll_interval=.001)
            if async_:
                await result
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert gates == ["independent_jobs"]
    assert all(request.method == "GET" for request in seen)


@pytest.mark.parametrize("async_", [False, True])
async def test_cancellation_is_correlated_before_a_terminal_snapshot_is_accepted(
    async_, monkeypatch,
):
    """A caller cancellation observed before the read returns wins over the status."""
    import threading
    import time

    seen = []
    cancel = threading.Event()

    def late(chat_id, task_id, *, gate, request_options):
        cancel.set()
        time.sleep(0.01)
        return {**TASK, "status": "completed"}

    async def late_async(chat_id, task_id, *, gate, request_options):
        return late(chat_id, task_id, gate=gate, request_options=request_options)

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(lambda r: httpx.Response(200, json=TASK), seen))
    monkeypatch.setattr(client.chats, "_read_job_task", late_async if async_ else late)
    try:
        with pytest.raises(CancelledError):
            result = client.chats.wait_for_independent_job("chat", "task", timeout=1,
                poll_interval=.001, cancel=cancel)
            if async_:
                await result
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert all(request.method == "GET" for request in seen)


@pytest.mark.parametrize("async_", [False, True])
async def test_delegated_late_terminal_answer_ends_at_the_deadline(async_):
    """The delegated waiter applies the same late-read rule and never mutates."""
    import time

    from envai import models

    seen = []
    receipt = models.TeamDelegationReceipt(task_id="task", target_chat_id="chat",
        turn_id="task")

    def handler(request):
        time.sleep(0.25)
        return httpx.Response(200, json={**TASK, "status": "completed"})

    client = (AsyncEnvaiClient if async_ else EnvaiClient)("test", native_tasks=True,
        transport=transport(handler, seen, features=[*FEATURES, "delegated_job_lifecycle"]))
    try:
        with pytest.raises(DeadlineExceeded):
            result = client.chats.resume_delegated_job("chat", "task", receipt=receipt,
                timeout=0.1, poll_interval=.001)
            if async_:
                await result
    finally:
        if async_:
            await client.aclose()
        else:
            client.close()
    assert seen and all(request.method == "GET" for request in seen)
