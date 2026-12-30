"""Explicit, isolated authentication scopes for the pinned server contract."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel

from . import _scoped_generated as generated
from ._schema import load, strict_json, validate
from ._transport import (
    RequestOptions,
    TransportBase,
    _remaining,
    check_cancel,
)
from .errors import (
    CompatibilityError,
    ProtocolError,
    TransportError,
    UnsupportedOperationError,
    status_error,
)

SCOPED_OPERATIONS = load("scoped-operations.json")
BillingSigner = Callable[[str, str, bytes], Mapping[str, str]]
_BILLING_HEADERS = {
    f"X-Envai-Billing-{name}" for name in ("Audience", "Timestamp", "Nonce", "Signature")
}
_ROTATES = {"login", "registerUser", "registerFromInvitation", "resetPassword", "logout"}


class HmacBillingSigner:
    """Sign the exact method, escaped path and body sent on the wire."""

    def __init__(self, secret: str | bytes):
        if isinstance(secret, str) and not secret.isascii():
            raise ValueError("Billing signing secret must be ASCII")
        raw = secret.encode("ascii") if isinstance(secret, str) else secret
        if not isinstance(raw, bytes) or len(raw) < 32 or not raw.strip() or not raw.isascii():
            raise ValueError("Billing signing secret must contain at least 32 ASCII bytes")
        self._secret = raw

    def __call__(self, method: str, path: str, body: bytes) -> Mapping[str, str]:
        if (
            method != "POST"
            or not path.startswith("/internal/v1/")
            or any(x in path for x in ("?", "#", "@"))
        ):
            raise ValueError("Invalid billing signing target")
        timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
        digest = hashlib.sha256(body).hexdigest()
        canonical = "\n".join(("envai-billing", timestamp, nonce, method, path, digest))
        return {
            "X-Envai-Billing-Audience": "envai-billing",
            "X-Envai-Billing-Timestamp": timestamp,
            "X-Envai-Billing-Nonce": nonce,
            "X-Envai-Billing-Signature": hmac.new(
                self._secret, canonical.encode("ascii"), hashlib.sha256
            ).hexdigest(),
        }


def _url(value: str, private: bool) -> tuple[str, str]:
    if any(ch in value for ch in ("?", "#", "\r", "\n", "\t")):
        raise ValueError("Scoped base URL must identify an origin without query or fragment")
    p = urlsplit(value)
    if (
        not p.hostname
        or p.username is not None
        or p.password is not None
        or p.query
        or p.fragment
        or p.path.rstrip("/") not in ("", "/api/v1")
    ):
        raise ValueError("Scoped base URL must identify an origin or its /api/v1")
    try:
        p.port
    except ValueError:
        raise ValueError("Invalid scoped origin port") from None
    host = p.hostname
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    local = host == "localhost" or (addr is not None and addr.is_loopback)
    trusted = (
        bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", host))
        if addr is None
        else any(
            addr in ipaddress.ip_network(net)
            for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
        )
    )
    if p.scheme != "https" and not (p.scheme == "http" and (local or private and trusted)):
        raise ValueError("Scoped transport requires HTTPS (or explicitly trusted private HTTP)")
    origin = f"{p.scheme}://{p.netloc}"
    return origin + "/api/v1", origin


class _Scoped(TransportBase):
    _mode: str

    def _setup(
        self,
        mode: str,
        base_url: str,
        timeout: float,
        *,
        token: str | None = None,
        signer: BillingSigner | None = None,
        allow_private_http: bool = False,
    ) -> None:
        self.mode = mode
        if type(allow_private_http) is not bool:
            raise ValueError("Private HTTP opt-in must be boolean")
        if token is not None and mode != "internal_service":
            raise ValueError("Service tokens are limited to internal service clients")
        if signer is not None and mode != "billing_service":
            raise ValueError("Billing signers are limited to billing service clients")
        if allow_private_http and mode not in ("internal_service", "billing_service"):
            raise ValueError("Private HTTP is limited to service scopes")
        self.base_url, self.origin = _url(base_url, allow_private_http)
        self.timeout = httpx.Timeout(timeout)
        if not timeout > 0 or timeout == float("inf"):
            raise ValueError("Timeout must be finite and positive")
        if mode == "internal_service" and (
            not token or token.lower().startswith("envai_sk_") or not re.fullmatch(r"[!-~]+", token)
        ):
            raise ValueError("A distinct internal service token is required")
        if mode == "billing_service" and not callable(signer):
            raise ValueError("A billing signer is required")
        self._service_token, self._signer = token, signer
        self._csrf: str | None = None
        self.native_tasks = False

    def _scoped_prepare(
        self,
        operation: str,
        *,
        path_params: dict[str, Any],
        query: dict[str, Any],
        headers: dict[str, Any],
        body: Any = None,
        files: Any = None,
        data: dict[str, Any] | None = None,
        request_options: RequestOptions | None = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        check_cancel(request_options)
        spec = SCOPED_OPERATIONS.get(operation)
        if not spec or spec["mode"] != self.mode or spec["paid_stub"]:
            raise UnsupportedOperationError("Operation is unavailable for this credential scope")
        op: dict[str, Any] = dict(spec, operation=operation)
        op["contract_version"] = 3 if operation in ("getCompletion", "listCompletions") else None
        op["path_params"] = dict(path_params)
        if operation == "getProjectLogs":
            from .project_reports import validate_project_log_query

            validate_project_log_query(query)
            op["view"] = query.get("view") or "events"
        path = op["path"]
        actual_headers = {
            "Accept": "application/octet-stream"
            if op["response_type"] == "bytes"
            else "application/json"
        }
        permitted = {p["name"] for p in op["params"] if p["in"] == "header"}
        if any(k not in permitted or k in _BILLING_HEADERS for k in headers):
            raise ValueError("Header is not available in this operation")
        for p in op["params"]:
            name = p["name"]
            if self.mode == "billing_service" and name in _BILLING_HEADERS:
                continue
            values = {"path": path_params, "query": query, "header": headers}[p["in"]]
            value = values.get(name)
            if value is None:
                if p.get("required"):
                    raise ValueError("Missing required operation parameter")
                continue
            validate(p.get("schema", {}), value, request=True)
            if p["in"] == "path":
                if not isinstance(value, str) or not value or value in (".", ".."):
                    raise ValueError("Invalid path parameter")
                path = path.replace("{" + name + "}", quote(value, safe=""))
            elif p["in"] == "header":
                if (
                    not isinstance(value, str)
                    or not re.fullmatch(r"[ -~]+", value)
                    or not value.strip()
                ):
                    raise ValueError("Invalid header value")
                actual_headers[name] = value
        if "{" in path or "}" in path:
            raise ValueError("Incomplete operation path")
        if self.mode == "human":
            project = headers.get("X-Envai-Project-Id")
            if "X-Envai-Project-Id" in permitted and (
                path.startswith(
                    (
                        "/agents",
                        "/teams",
                        "/workspaces",
                        "/tools",
                        "/api-keys",
                        "/projects/",
                        "/images/",
                    )
                )
                and "workspace_id" not in path_params
                and not project
            ):
                raise ValueError("Human project requests require an explicit project ID")
            if (
                project
                and path_params.get("project_id")
                and project.lower() != path_params["project_id"].lower()
            ):
                raise ValueError("Project header disagrees with path")
            if op["method"] not in ("GET", "HEAD"):
                if not self._csrf:
                    raise ValueError("Obtain a fresh CSRF token before a human session mutation")
                actual_headers["X-CSRF-TOKEN"] = self._csrf
        if self.mode == "internal_service":
            actual_headers["Authorization"] = "Bearer " + str(self._service_token)
        if op["contract_version"]:
            actual_headers["X-Envai-Contract-Version"] = "3"
        if operation == "handleProviderWebhook":
            groups = {
                "replicate": {"webhook-id", "webhook-timestamp", "webhook-signature"},
                "fal": {
                    "X-Fal-Webhook-Request-Id",
                    "X-Fal-Webhook-User-Id",
                    "X-Fal-Webhook-Timestamp",
                    "X-Fal-Webhook-Signature",
                },
                "black-forest-labs": {"X-BFL-Signature"},
            }
            provided = {key for group in groups.values() for key in group if key in actual_headers}
            expected = groups.get(str(path_params.get("provider")), set())
            if provided != expected:
                raise ValueError("Provider signature headers must match the selected provider")
        if operation == "downloadArtifact":
            query = {k: query.get(k) for k in ("artifact", "expires", "generation", "signature")}
        kwargs: dict[str, Any] = {
            "headers": actual_headers,
            "params": {
                k: ("true" if v is True else "false" if v is False else v)
                for k, v in query.items()
                if v is not None
            },
            "timeout": _remaining(
                request_options,
                request_options.timeout
                if request_options and request_options.timeout is not None
                else self.timeout,
            ),
        }
        if isinstance(body, BaseModel):
            body = body.model_dump(mode="json", by_alias=True, exclude_unset=True)
        if op["raw_body"]:
            if body is not None:
                if not isinstance(body, bytes):
                    raise ValueError("Signed callbacks require exact raw bytes")
                if op["media"] == "application/json":
                    malformed = False
                    try:
                        parsed = strict_json(body)
                    except (ValueError, UnicodeError):
                        malformed = True
                    if malformed:
                        raise ValueError("Callback body must contain valid JSON")
                    validate(op["request"], parsed, request=True)
                kwargs["content"] = body
                actual_headers["Content-Type"] = op["media"]
            elif op["request_required"]:
                raise ValueError("Callback body is required")
        elif op["media"] == "multipart/form-data":
            if files is None:
                raise ValueError("Multipart files are required")
            entries = list(files.items()) if isinstance(files, dict) else list(files)
            normalized = []
            for name, value in entries:
                if name not in ("files", "files[]"):
                    raise ValueError("Diagnostic image uploads use the files array")
                for item in value if isinstance(value, list) else [value]:
                    content = item[1] if isinstance(item, tuple) else item
                    if not isinstance(content, (str, bytes)):
                        raise ValueError("Scoped diagnostic image upload requires bytes")
                    if (
                        len(content.encode() if isinstance(content, str) else content)
                        > 10_240 * 1024
                    ):
                        raise ValueError("Diagnostic image too large")
                    normalized.append(("files[]", item))
            validate(
                op["request"], {**(data or {}), "files": ["file"] * len(normalized)}, request=True
            )
            kwargs.update(files=normalized, data=data)
        elif body is not None:
            validate(op["request"], body, request=True)
            kwargs["json"] = body
        elif op["request_required"]:
            raise ValueError("Request body is required")
        if self.mode == "billing_service":
            if kwargs["params"]:
                raise ValueError("Billing signature excludes all query parameters")
            payload = json.dumps(
                body, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if len(payload) > 131072:
                raise ValueError("Billing request is too large")
            kwargs.pop("json", None)
            kwargs["content"] = payload
            actual_headers["Content-Type"] = "application/json"
            assert self._signer is not None
            try:
                signed = dict(self._signer(op["method"], path, payload))
            except Exception:
                signed = {}
            if set(signed) != _BILLING_HEADERS:
                raise ValueError("Billing signer returned invalid headers")
            for p in op["params"]:
                if p["name"] in _BILLING_HEADERS:
                    validate(p["schema"], signed[p["name"]], request=True)
            if abs(int(signed["X-Envai-Billing-Timestamp"]) - int(time.time())) > 60:
                raise ValueError("Billing signature timestamp is outside its window")
            actual_headers.update(signed)
        return op, (self.origin if op["root"] else self.base_url) + path, kwargs

    def _before_send(self, op: dict[str, Any], request: httpx.Request) -> None:
        if self.mode == "human":
            request.headers.pop("Authorization", None)
            if (not op["guest"] or op["method"] not in ("GET", "HEAD")) and not request.headers.get(
                "Cookie"
            ):
                raise ValueError("A human session cookie is required")
            if op["operation"] in _ROTATES or op["operation"] == "getAuthCsrf":
                self._csrf = None
        else:
            request.headers.pop("Cookie", None)

    def _finish(self, op: dict[str, Any], response: httpx.Response) -> Any:
        if response.status_code != op["status"]:
            if self.mode == "human" and response.status_code in (401, 419):
                self._csrf = None
            if 200 <= response.status_code < 300:
                raise ProtocolError("Unexpected success status for scoped operation")
            raise status_error(response.status_code)
        failure: Exception | None = None
        try:
            result = self._decode_response(op, response)
        except CompatibilityError:
            failure = CompatibilityError(
                "Scoped response did not acknowledge the selected contract"
            )
        except Exception:
            failure = ProtocolError("Scoped response did not match the pinned contract")
        if failure is not None:
            raise failure
        if op["operation"] == "getAuthCsrf":
            token = result.csrf_token
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
                raise ProtocolError("Invalid CSRF response")
            self._csrf = token
        return result


class _SyncScoped(_Scoped):
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30,
        transport: httpx.BaseTransport | None = None,
        token: str | None = None,
        signer: BillingSigner | None = None,
        allow_private_http: bool = False,
    ):
        self._setup(
            self._mode,
            base_url,
            timeout,
            token=token,
            signer=signer,
            allow_private_http=allow_private_http,
        )
        self._http = httpx.Client(transport=transport, trust_env=False, follow_redirects=False)
        self._lock = threading.RLock()

    def _request(self, operation: str, **kwargs: Any) -> Any:
        with self._lock:
            op, url, wire = self._scoped_prepare(operation, **kwargs)
            request = self._http.build_request(op["method"], url, **wire)
            self._before_send(op, request)
            failure = False
            try:
                response = self._http.send(request, follow_redirects=False)
            except httpx.RequestError:
                failure = True
            finally:
                if self.mode != "human" or operation == "logout":
                    self._http.cookies.clear()
            if failure:
                check_cancel(kwargs.get("request_options"))
                raise TransportError(
                    "Scoped HTTP transport failed; mutation may have been accepted"
                )
            check_cancel(kwargs.get("request_options"))
            return self._finish(op, response)

    def close(self) -> None:
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class _AsyncScoped(_Scoped):
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30,
        transport: httpx.AsyncBaseTransport | None = None,
        token: str | None = None,
        signer: BillingSigner | None = None,
        allow_private_http: bool = False,
    ):
        self._setup(
            self._mode,
            base_url,
            timeout,
            token=token,
            signer=signer,
            allow_private_http=allow_private_http,
        )
        self._http = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)
        self._lock = asyncio.Lock()

    async def _request(self, operation: str, **kwargs: Any) -> Any:
        async with self._lock:
            op, url, wire = self._scoped_prepare(operation, **kwargs)
            request = self._http.build_request(op["method"], url, **wire)
            self._before_send(op, request)
            failure = False
            try:
                options = kwargs.get("request_options")
                if options is None or (options.cancel is None and options.deadline is None):
                    response = await self._http.send(request, follow_redirects=False)
                else:
                    task = asyncio.create_task(self._http.send(request, follow_redirects=False))
                    try:
                        while not task.done():
                            check_cancel(options)
                            await asyncio.wait({task}, timeout=0.01)
                        response = task.result()
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            except httpx.RequestError:
                failure = True
            finally:
                if self.mode != "human" or operation == "logout":
                    self._http.cookies.clear()
            if failure:
                check_cancel(kwargs.get("request_options"))
                raise TransportError(
                    "Scoped HTTP transport failed; mutation may have been accepted"
                )
            check_cancel(kwargs.get("request_options"))
            return self._finish(op, response)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()


class HumanSessionClient(_SyncScoped, generated.HumanOperations):
    _mode = "human"


class AsyncHumanSessionClient(_AsyncScoped, generated.AsyncHumanOperations):
    _mode = "human"


class PublicCallbackClient(_SyncScoped, generated.PublicCallbackOperations):
    _mode = "public_callback"


class AsyncPublicCallbackClient(_AsyncScoped, generated.AsyncPublicCallbackOperations):
    _mode = "public_callback"


class InternalServiceClient(_SyncScoped, generated.InternalServiceOperations):
    _mode = "internal_service"


class AsyncInternalServiceClient(_AsyncScoped, generated.AsyncInternalServiceOperations):
    _mode = "internal_service"


class BillingServiceClient(_SyncScoped, generated.BillingServiceOperations):
    _mode = "billing_service"


class AsyncBillingServiceClient(_AsyncScoped, generated.AsyncBillingServiceOperations):
    _mode = "billing_service"
