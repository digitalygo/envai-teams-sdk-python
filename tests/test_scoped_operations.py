import hashlib
import hmac
import json

import httpx
import pytest
from test_http import arguments, sample, snake

import envai
from envai._schema import OPERATIONS
from envai.scoped import SCOPED_OPERATIONS

SECRET = b"synthetic billing signing secret, test only 123"
PROJECT = "prj_01ARZ3NDEKTSV4RRFFQ69G5FAV"
SESSION = "envai-session=fixture; Path=/; Secure"
CLASSES = {
    "human": "HumanSessionClient",
    "public_callback": "PublicCallbackClient",
    "internal_service": "InternalServiceClient",
    "billing_service": "BillingServiceClient",
}


def test_exact_operation_inventory():
    assert len(set(OPERATIONS) | set(SCOPED_OPERATIONS)) == 151
    assert {m: sum(op["mode"] == m for op in SCOPED_OPERATIONS.values()) for m in CLASSES} == {
        "human": 100,
        "public_callback": 9,
        "internal_service": 2,
        "billing_service": 4,
    }
    assert {n for n, op in SCOPED_OPERATIONS.items() if op["paid_stub"]} == {
        "createImageGeneration",
        "uploadImage",
    }


def response_for(op):
    result = sample(op["response"])
    n = op["path"]
    if n.startswith("/images/history/") and "cost" in result.get("data", {}):
        result["data"]["cost"]["amount"] = "0.000000000000"
    if n.endswith("/invitations") or n.endswith("/resend"):
        if "email" in result.get("data", {}):
            result["data"]["email"] = "fixture@example.test"
    if n.endswith("/top-up-quotes"):
        result["data"]["credit_amount"] = "1.000000000000"
        result["data"]["amount_before_tax"] = "1.000000000000"
    if n.endswith("/chat-attachments/resolve"):
        # The generic attachment fixture generator selects the public attachment DTO.
        result = {
            "data": {
                "project_id": PROJECT,
                "api_key_id": "key_fixture",
                "input_id": "cmi_fixture",
                "turn_id": "cmpl_fixture",
                "message": "fixture",
                "prepared_input": "fixture",
                "manifest": [],
                "accepted": True,
            }
        }
    if n.endswith("/billing/reservations"):
        result["data"]["max_amount"] = "1"
        result["data"]["max_price"] = {"prompt": "1", "completion": "1", "request": "1"}
    return result


def args_for(op):
    args = arguments(op)
    for key in list(args):
        if key.startswith("x_envai_billing_"):
            del args[key]
    if op["mode"] == "human" and any(p["name"] == "X-Envai-Project-Id" for p in op["params"]):
        args["x_envai_project_id"] = args.get("project_id", PROJECT)
    if isinstance(args.get("body"), dict):
        if "email" in args["body"]:
            args["body"]["email"] = "fixture@example.test"
        if "credit_amount" in args["body"]:
            args["body"]["credit_amount"] = "1"
        if op["path"].endswith("/chat-attachments/resolve"):
            args["body"] = {
                "project_id": PROJECT,
                "api_key_id": "key_fixture",
                "workspace_id": "wsp_fixture",
                "chat_id": "cht_fixture",
                "message": "fixture",
                "idempotency_key": "fixture",
                "attachment_ids": [],
            }
    if op["path"] == "/webhooks/providers/{provider}":
        args.update(
            webhook_id="fixture-id",
            webhook_timestamp="1786320000",
            webhook_signature="fixture-signature",
        )
    if op["raw_body"]:
        args["body"] = b' {"fixture":true} ' if op["media"] == "application/json" else b"fixture"
    for key in ("hash", "signature"):
        if key in args:
            args[key] = "a" * (40 if key == "hash" else 64)
    return args


def handler_for(name, op, requests):
    def handler(request):
        requests.append(request)
        if request.url.path == "/api/v1/auth/csrf":
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        assert request.method == op["method"]
        path = op["path"]
        expected_args = args_for(op)
        for parameter in op["params"]:
            if parameter["in"] == "path":
                path = path.replace("{" + parameter["name"] + "}", expected_args[parameter["name"]])
        assert request.url.path == ("" if op["root"] else "/api/v1") + path
        assert request.url.host == "example.test"
        if op["mode"] == "human":
            assert request.headers.get("cookie") == "envai-session=fixture"
            assert "authorization" not in request.headers
            if op["method"] != "GET":
                assert request.headers["x-csrf-token"] == "fixture-csrf"
        else:
            assert "cookie" not in request.headers
        if op["mode"] == "internal_service":
            assert request.headers["authorization"] == "Bearer internal-fixture"
        else:
            assert "authorization" not in request.headers
        if op["mode"] == "billing_service":
            assert request.url.path.startswith("/internal/v1/")
            canonical = "\n".join(
                (
                    "envai-billing",
                    request.headers["x-envai-billing-timestamp"],
                    request.headers["x-envai-billing-nonce"],
                    request.method,
                    request.url.raw_path.decode(),
                    hashlib.sha256(request.content).hexdigest(),
                )
            ).encode()
            assert (
                request.headers["x-envai-billing-signature"]
                == hmac.new(SECRET, canonical, hashlib.sha256).hexdigest()
            )
        if op["raw_body"]:
            assert request.content == args_for(op)["body"]
        headers = {"Set-Cookie": SESSION, "X-Envai-Contract-Version": "3"}
        if op["response"] is None:
            return httpx.Response(op["status"], headers=headers)
        if op["response_type"] == "bytes":
            return httpx.Response(op["status"], content=b"fixture", headers=headers)
        return httpx.Response(op["status"], json=response_for(op), headers=headers)

    return handler


def make_options(op, handler):
    kwargs = {"transport": httpx.MockTransport(handler)}
    if op["mode"] == "internal_service":
        kwargs["token"] = "internal-fixture"
    if op["mode"] == "billing_service":
        kwargs["signer"] = envai.HmacBillingSigner(SECRET)
    return kwargs


@pytest.mark.parametrize("name", SCOPED_OPERATIONS)
def test_scoped_sync(name):
    op = SCOPED_OPERATIONS[name]
    seen = []
    cls = getattr(envai, CLASSES[op["mode"]])
    with cls("https://example.test", **make_options(op, handler_for(name, op, seen))) as client:
        if op["paid_stub"]:
            with pytest.raises(envai.errors.UnsupportedOperationError):
                getattr(client, snake(name))(**args_for(op))
            assert seen == []
            return
        if op["mode"] == "human" and name != "getAuthCsrf":
            client.get_auth_csrf()
        getattr(client, snake(name))(**args_for(op))
        assert len(seen) == (2 if op["mode"] == "human" and name != "getAuthCsrf" else 1)


@pytest.mark.parametrize("name", SCOPED_OPERATIONS)
async def test_scoped_async(name):
    op = SCOPED_OPERATIONS[name]
    seen = []
    cls = getattr(envai, "Async" + CLASSES[op["mode"]])
    async with cls(
        "https://example.test", **make_options(op, handler_for(name, op, seen))
    ) as client:
        if op["paid_stub"]:
            with pytest.raises(envai.errors.UnsupportedOperationError):
                await getattr(client, snake(name))(**args_for(op))
            assert seen == []
            return
        if op["mode"] == "human" and name != "getAuthCsrf":
            await client.get_auth_csrf()
        await getattr(client, snake(name))(**args_for(op))
        assert len(seen) == (2 if op["mode"] == "human" and name != "getAuthCsrf" else 1)


def test_credential_modes_fail_before_wire():
    with pytest.raises(ValueError):
        envai.HumanSessionClient("https://example.test", token="internal-fixture")
    with pytest.raises(ValueError):
        envai.InternalServiceClient("https://example.test", token="envai_sk_fixture")
    with pytest.raises(ValueError):
        envai.PublicCallbackClient("https://example.test", signer=envai.HmacBillingSigner(SECRET))
    with pytest.raises(ValueError):
        envai.HumanSessionClient("http://control-plane", allow_private_http=True)
    with pytest.raises(ValueError):
        envai.InternalServiceClient(
            "http://example.test", token="internal-fixture", allow_private_http=True
        )
    with envai.InternalServiceClient(
        "http://control-plane", token="internal-fixture", allow_private_http=True
    ) as c:
        assert c.origin == "http://control-plane"
        with pytest.raises(envai.errors.UnsupportedOperationError):
            c._request("listCompanies", path_params={}, query={}, headers={})
    with pytest.raises(ValueError):
        envai.HmacBillingSigner("é" * 33)


def test_human_csrf_rotates_even_on_uncertain_login_and_cookie_scope():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        raise httpx.ReadError("never expose fixture-secret", request=request)

    with envai.HumanSessionClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        with pytest.raises(ValueError):
            c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        c.get_auth_csrf()
        with pytest.raises(envai.errors.TransportError) as caught:
            c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        assert caught.value.__context__ is None
        assert "fixture-secret" not in str(caught.value)
        with pytest.raises(ValueError):
            c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        assert len(seen) == 2
        c.get_auth_csrf()
        assert len(seen) == 3
    with envai.HumanSessionClient(
        "https://example.test",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"data": {"csrf_token": "fixture-csrf"}},
                headers={"Set-Cookie": "foreign=fixture; Domain=evil.test; Path=/; Secure"},
            )
        ),
    ) as c:
        c.get_auth_csrf()
        with pytest.raises(ValueError):
            c.login(body={"email": "fixture@example.test", "password": "fixture-password"})


def test_public_callback_no_cookie_redirect_retry_or_signature_rewrite():
    seen = []
    body = b'{ "fixture" : true }'

    def handler(request):
        seen.append(request)
        assert request.content == body
        assert request.headers["stripe-signature"] == "fixture-signature"
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if len(seen) == 1:
            return httpx.Response(
                200,
                json=sample(SCOPED_OPERATIONS["receiveStripeBillingWebhook"]["response"]),
                headers={"Set-Cookie": SESSION},
            )
        return httpx.Response(302, headers={"Location": "https://evil.test"})

    with envai.PublicCallbackClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        c.receive_stripe_billing_webhook(body=body, stripe_signature="fixture-signature")
        with pytest.raises(envai.errors.EnvaiError):
            c.receive_stripe_billing_webhook(body=body, stripe_signature="fixture-signature")
        assert len(seen) == 2


async def test_async_human_session_rotation():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        return httpx.Response(200, json=sample(SCOPED_OPERATIONS["login"]["response"]))

    async with envai.AsyncHumanSessionClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        await c.get_auth_csrf()
        await c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        with pytest.raises(ValueError):
            await c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        assert len(seen) == 2


@pytest.mark.parametrize(
    "signer", [lambda *args: {}, lambda *args: {"Authorization": "Bearer fixture"}]
)
def test_bad_billing_signer_never_sends(signer):
    with envai.BillingServiceClient(
        "https://example.test",
        signer=signer,
        transport=httpx.MockTransport(lambda r: pytest.fail("unexpected wire")),
    ) as c:
        with pytest.raises(ValueError):
            c.reserve_billing(**args_for(SCOPED_OPERATIONS["reserveBilling"]))


def test_session_get_requires_cookie_and_project_header():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
        )

    with envai.HumanSessionClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        with pytest.raises(ValueError):
            c.list_workspaces(x_envai_project_id=PROJECT)
        c.get_auth_csrf()
        with pytest.raises(ValueError):
            c.list_workspaces()
        assert len(seen) == 1


def test_real_loopback_session_and_billing():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers), b""))
            self._reply(
                {"data": {"csrf_token": "fixture-csrf"}},
                cookie="envai-session=fixture; Path=/api/v1; HttpOnly",
            )

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, dict(self.headers), body))
            if self.path == "/api/v1/auth/login":
                self._reply(sample(SCOPED_OPERATIONS["login"]["response"]))
            else:
                self._reply(response_for(SCOPED_OPERATIONS["reserveBilling"]))

        def _reply(self, payload, cookie=None):
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with envai.HumanSessionClient(origin) as c:
                c.get_auth_csrf()
                c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
            with envai.BillingServiceClient(origin, signer=envai.HmacBillingSigner(SECRET)) as c:
                c.reserve_billing(**args_for(SCOPED_OPERATIONS["reserveBilling"]))
        finally:
            server.shutdown()
            worker.join(timeout=3)
    assert [r[0] for r in seen] == [
        "/api/v1/auth/csrf",
        "/api/v1/auth/login",
        "/internal/v1/billing/reservations",
    ]
    human = {k.lower(): v for k, v in seen[1][1].items()}
    assert human["cookie"] == "envai-session=fixture"
    assert human["x-csrf-token"] == "fixture-csrf"
    assert "authorization" not in human
    path, headers, body = seen[2]
    headers = {k.lower(): v for k, v in headers.items()}
    assert "cookie" not in headers and "authorization" not in headers
    canonical = "\n".join(
        (
            "envai-billing",
            headers["x-envai-billing-timestamp"],
            headers["x-envai-billing-nonce"],
            "POST",
            path,
            hashlib.sha256(body).hexdigest(),
        )
    ).encode()
    assert hmac.compare_digest(
        headers["x-envai-billing-signature"],
        hmac.new(SECRET, canonical, hashlib.sha256).hexdigest(),
    )


def test_provider_specific_signature_and_json_contract():
    with envai.PublicCallbackClient(
        "https://example.test",
        transport=httpx.MockTransport(lambda r: pytest.fail("unexpected wire")),
    ) as c:
        with pytest.raises(ValueError):
            c.handle_provider_webhook("replicate", body=b"{}", x_bfl_signature="fixture")
        with pytest.raises(ValueError):
            c.handle_provider_webhook("replicate", body=b"{}")
        with pytest.raises(envai.errors.ValidationError):
            c.receive_stripe_billing_webhook(body=b"[]", stripe_signature="fixture")


def test_cookie_path_and_expiry_do_not_authorize_mutation():
    for cookie in ("fixture=1; Path=/other; Secure", "fixture=1; Max-Age=0; Path=/; Secure"):
        with envai.HumanSessionClient(
            "https://example.test",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={"data": {"csrf_token": "fixture-csrf"}},
                    headers={"Set-Cookie": cookie},
                )
            ),
        ) as c:
            c.get_auth_csrf()
            with pytest.raises(ValueError):
                c.login(body={"email": "fixture@example.test", "password": "fixture-password"})


async def test_async_cancellation_does_not_repeat_and_invalidates_csrf():
    import asyncio
    import threading

    cancel = threading.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        cancel.set()
        await asyncio.sleep(10)
        pytest.fail("operation was not cancelled")

    async with envai.AsyncHumanSessionClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        await c.get_auth_csrf()
        with pytest.raises(envai.errors.CancelledError):
            await c.login(
                body={"email": "fixture@example.test", "password": "fixture-password"},
                request_options=envai.RequestOptions(cancel=cancel),
            )
        with pytest.raises(ValueError):
            await c.login(body={"email": "fixture@example.test", "password": "fixture-password"})
        assert len(calls) == 2


@pytest.mark.parametrize(
    "origin",
    [
        "https://@example.test",
        "https://example.test?",
        "https://example.test#",
        "https://example.test:wrong",
        "https://example.test/somewhere",
    ],
)
def test_scoped_rejects_noncanonical_origin(origin):
    with pytest.raises(ValueError):
        envai.HumanSessionClient(origin)


def test_scoped_negotiated_read_rejects_missing_ack_without_raw_response():
    op = SCOPED_OPERATIONS["getCompletion"]

    def handler(request):
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        assert request.headers["x-envai-contract-version"] == "3"
        return httpx.Response(200, json=sample(op["response"]))

    with envai.HumanSessionClient(
        "https://example.test", transport=httpx.MockTransport(handler)
    ) as c:
        c.get_auth_csrf()
        with pytest.raises(envai.errors.CompatibilityError) as caught:
            c.get_completion(**args_for(op))
        assert caught.value.__context__ is None


NULLABLE_FIELDS = {
    "createProject": ["description"],
    "updateProject": ["description"],
    "createCompanyBillingTopup": ["consent_version"],
    "updateCompanyAutoRecharge": ["amount", "threshold", "consent_version"],
    "reserveBilling": ["chat_id", "claim_token", "claim_fence"],
    "settleBilling": ["chat_id", "claim_token", "claim_fence", "observation_id"],
    "releaseBilling": ["chat_id", "claim_token", "claim_fence"],
}


@pytest.mark.parametrize("name", NULLABLE_FIELDS)
@pytest.mark.parametrize("explicit_null", [False, True])
async def test_nullable_request_fields_on_sync_and_async_wire(name, explicit_null):
    op = SCOPED_OPERATIONS[name]
    args = args_for(op)
    cls = getattr(envai.models, op["request"]["$ref"].split("/")[-1])
    fields = NULLABLE_FIELDS[name]
    args["body"] = cls(**args["body"], **({f: None for f in fields} if explicit_null else {}))
    seen = []

    def handler(request):
        if request.url.path.endswith("/auth/csrf"):
            return httpx.Response(
                200, json={"data": {"csrf_token": "fixture-csrf"}}, headers={"Set-Cookie": SESSION}
            )
        body = json.loads(request.content)
        seen.append(body)
        for f in fields:
            if explicit_null:
                assert f in body and body[f] is None
            else:
                assert f not in body
        return httpx.Response(op["status"], json=response_for(op))

    sync_cls = getattr(envai, CLASSES[op["mode"]])
    async_cls = getattr(envai, "Async" + CLASSES[op["mode"]])
    with sync_cls("https://example.test", **make_options(op, handler)) as c:
        if op["mode"] == "human":
            c.get_auth_csrf()
        getattr(c, snake(name))(**args)
    async with async_cls("https://example.test", **make_options(op, handler)) as c:
        if op["mode"] == "human":
            await c.get_auth_csrf()
        await getattr(c, snake(name))(**args)
    assert len(seen) == 2 and seen[0] == seen[1]
