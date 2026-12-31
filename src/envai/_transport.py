"""Shared transport policy. Mutation requests are sent once, never retried."""

from __future__ import annotations

import asyncio
import math
import platform
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, TypeAdapter

from ._schema import LEGACY_OPENAPI, OPERATIONS, strict_json, validate, validate_legacy_costs
from .errors import (
    CancelledError,
    CompatibilityError,
    DeadlineExceeded,
    EnvaiError,
    ProtocolError,
    TransportError,
    UnsupportedOperationError,
    ValidationError,
    from_response,
    status_error,
)

CONTRACT_CODES = frozenset(("unsupported_contract_version", "contract_upgrade_required"))
#: Product and resource answers the pinned server produces on 404 and 426. Only
#: these identities may surface as an API error instead of a contract rejection;
#: every other 404 or 426 answer keeps the strict compatibility classification.
PRODUCT_RESOURCE_ERRORS = frozenset(
    (
        "chat_attachments_unavailable",  # 426 attachment handling disabled
        "task_unknown",  # 404 unknown or evicted detached task
        "not_found",  # 404 unknown chat, dictionary, tool call or occurrence
    )
)
PRODUCT_RESOURCE_STATUSES = frozenset((404, 426))
#: Resolvers the pinned gateway advertises only when the matching protected
#: attachment resolver is configured. They gate a protected turn, never an upload.
PROTECTED_ATTACHMENT_RESOLVERS = frozenset(
    (
        "chat_attachment_protected_text",
        "chat_attachment_ocr_pii",
        "chat_attachment_direct_text_pii",
    )
)
#: The capability an explicit protected_text upload requires in addition to the
#: native upload gates; the pinned server guide requires it before sending the mode.
PROTECTED_UPLOAD_FEATURE = "chat_attachment_protected_text"
#: Fixed diagnostics of a protected turn. Nothing the server returns, no returned
#: header and no previous exception reaches the caller on these paths.
PROTECTED_MESSAGE_FAILURE = "Protected message was not accepted"
PROTECTED_CAPABILITY_FAILURE = "Protected message capability read could not be verified"
PROTECTED_ACCEPTANCE_FAILURE = "Protected message acceptance could not be verified"
PROTECTED_UPLOAD_FAILURE = "Protected attachment upload was not confirmed"
#: Fixed diagnostic of a request that never produced a usable answer. On a
#: private operation it is raised outside the handler that caught the underlying
#: failure, so no request, no returned value and no previous exception is kept.
REQUEST_FAILURE = "HTTP transport failed; a mutation may have been accepted"


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2
    base_delay: float = 0.25
    max_delay: float = 10.0

    def __post_init__(self):
        if (
            not isinstance(self.max_retries, int)
            or self.max_retries < 0
            or not all(math.isfinite(v) and v >= 0 for v in (self.base_delay, self.max_delay))
        ):
            raise ValueError("Retry bounds must be nonnegative")


@dataclass(frozen=True)
class RequestOptions:
    timeout: float | None = None
    cancel: threading.Event | None = field(default=None, repr=False)
    deadline: float | None = None

    def __post_init__(self):
        if self.timeout is not None and (not math.isfinite(self.timeout) or self.timeout <= 0):
            raise ValueError("Request timeout must be finite and positive")
        if self.deadline is not None and not math.isfinite(self.deadline):
            raise ValueError("Request deadline must be finite")


def normalize_url(base: str) -> tuple[str, str]:
    p = urlsplit(base)
    if (
        p.scheme not in ("http", "https")
        or not p.netloc
        or p.username
        or p.password
        or p.query
        or p.fragment
    ):
        raise ValueError("base_url must be an HTTP(S) URL without credentials/query/fragment")
    path = p.path.rstrip("/")
    if not path.endswith("/api/v1"):
        path += "/api/v1"
    return urlunsplit((p.scheme, p.netloc, path, "", "")), urlunsplit(
        (p.scheme, p.netloc, "", "", "")
    )


def delay(policy: RetryPolicy, attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = (
                    parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                ).total_seconds()
            except (ValueError, TypeError, OverflowError):
                seconds = -1
        if seconds >= 0:
            return min(seconds, policy.max_delay)
    return random.uniform(0, min(policy.max_delay, policy.base_delay * 2**attempt))


def _stop_error(options: RequestOptions | None) -> CancelledError | DeadlineExceeded | None:
    # Request handlers must raise outside the except block to avoid chaining private data.
    if options and options.cancel and options.cancel.is_set():
        return CancelledError("Request cancelled locally")
    if options and options.deadline is not None and time.monotonic() >= options.deadline:
        return DeadlineExceeded("Operation deadline expired; outcome remains unknown")
    return None


def check_cancel(options: RequestOptions | None) -> None:
    if (error := _stop_error(options)) is not None:
        raise error


def _remaining(options: RequestOptions | None, timeout: Any) -> Any:
    check_cancel(options)
    if options and options.deadline is not None:
        remaining = options.deadline - time.monotonic()
        if isinstance(timeout, httpx.Timeout):
            return httpx.Timeout(**{name: min(value, remaining) if value is not None else remaining
                for name, value in timeout.as_dict().items()})
        return min(timeout, remaining) if isinstance(timeout, (int, float)) else remaining
    return timeout


async def poll_sleep(seconds: float, options: RequestOptions) -> None:
    """Keep cooperative cancellation responsive while waiting between safe reads."""
    until = time.monotonic()+seconds
    while time.monotonic() < until:
        check_cancel(options)
        wait = min(0.01, max(0, until-time.monotonic()))
        if options.deadline is not None:
            wait = min(wait, max(0, options.deadline-time.monotonic()))
        await asyncio.sleep(wait)
    check_cancel(options)


def _capabilities_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    data = value.get("data")
    return data if isinstance(data, dict) else value


def _normalize_features(features: Any) -> list[str]:
    if isinstance(features, list):
        if all(isinstance(feature, str) for feature in features):
            return features
        raise ProtocolError("Capabilities features list must contain strings")
    if isinstance(features, dict):
        if all(
            isinstance(feature, str) and isinstance(enabled, bool)
            for feature, enabled in features.items()
        ):
            return [feature for feature, enabled in features.items() if enabled]
        raise ProtocolError("Capabilities feature map must contain boolean values")
    raise ProtocolError("Capabilities features must be a list or a boolean map")


class TransportBase:
    def _configure(
        self,
        api_key: str,
        base_url: str,
        jwks_url: str | None,
        timeout: float,
        connect_timeout: float,
        stream_read_timeout: float,
        retry: RetryPolicy | None,
        observer: Callable[[str, dict[str, Any]], None] | None,
        contract_version: int,
        native_tasks: bool = False,
    ):
        if type(contract_version) is not int or contract_version not in (2, 3):
            raise ValueError("contract_version must be exactly 2 or 3")
        if type(native_tasks) is not bool or (native_tasks and contract_version != 3):
            raise ValueError("Native tasks require contract 3 and a boolean opt-in")
        self.native_tasks = native_tasks
        self._contract_version = contract_version
        self.base_url, self.origin = normalize_url(base_url)
        self.jwks_url = jwks_url or self.origin + "/.well-known/jwks.json"
        p = urlsplit(self.jwks_url)
        if (
            p.scheme not in ("http", "https")
            or not p.netloc
            or p.username
            or p.password
            or p.fragment
        ):
            raise ValueError("jwks_url must be an HTTP(S) URL without credentials or fragment")
        if not all(
            math.isfinite(v) and v > 0 for v in (timeout, connect_timeout, stream_read_timeout)
        ):
            raise ValueError("Timeouts must be positive")
        self._headers = {
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "User-Agent": "envai-python/0.1.0a1 (python/" + platform.python_version() + ")",
        }
        if native_tasks:
            self._headers["X-Envai-Extensions"] = "native-tasks-v1"
        self.timeout = httpx.Timeout(timeout, connect=connect_timeout)
        self.stream_timeout = httpx.Timeout(stream_read_timeout, connect=connect_timeout)
        self.retry = retry or RetryPolicy()
        self.observer = observer

    def _configure_headers(self, headers: dict[str, str] | None) -> None:
        reserved = {"authorization", "host", "content-length", "x-envai-contract-version", "x-envai-extensions"}
        for name, value in (headers or {}).items():
            if not isinstance(name, str) or not isinstance(value, str) or name.lower() in reserved:
                raise ValueError("Custom headers cannot override authentication or protocol negotiation")
            # HTTPX validates invalid bytes before any request is dispatched.
            httpx.Headers({name: value})
            self._headers[name] = value

    @property
    def contract_version(self) -> int:
        return self._contract_version

    @staticmethod
    def _error_envelope(response: httpx.Response) -> dict[str, Any] | None:
        """Readable server error envelope, or None when the answer carries none."""
        try:
            payload = strict_json(response.content)
        except (ValueError, UnicodeError):
            return None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(error, dict):
            return None
        if not isinstance(error.get("type"), str) and not isinstance(error.get("code"), str):
            return None
        return error

    @staticmethod
    def _error_identities(envelope: dict[str, Any] | None) -> frozenset[str]:
        """The returned error identities of a readable server envelope."""
        if not envelope:
            return frozenset()
        return frozenset(
            value for value in (envelope.get("code"), envelope.get("type")) if isinstance(value, str)
        )

    @classmethod
    def _known_product_answer(cls, status: int, envelope: dict[str, Any] | None) -> bool:
        """True only for a pinned product or resource answer on 404 or 426."""
        identities = cls._error_identities(envelope)
        return (
            status in PRODUCT_RESOURCE_STATUSES
            and bool(identities & PRODUCT_RESOURCE_ERRORS)
            and not (identities & CONTRACT_CODES)
        )

    def _response_gate(self, op: dict[str, Any], response: httpx.Response) -> None:
        """Surface a contract rejection or a known pinned server answer before decoding.

        A 404 or 426 answer surfaces as an API error only when it carries the
        identity of a pinned product or resource answer. An envelope-less answer,
        a contract code and every unknown identity keep the strict contract
        rejection, so the compatibility classification is never broadened.
        """
        version = op.get("contract_version")
        status = response.status_code
        if 200 <= status < 300:
            if version is not None:
                self._acknowledge(
                    response,
                    version,
                    native=self.native_tasks and op.get("path", "").startswith("/atp/v3/"),
                )
            return
        envelope = self._error_envelope(response)
        contract_code = bool(self._error_identities(envelope) & CONTRACT_CODES)
        if not self._known_product_answer(status, envelope):
            if status == 426 or (
                version == 3
                and status == 404
                and (
                    op.get("operation") == "getCapabilities"
                    or (
                        op.get("path", "").startswith("/atp/v3/")
                        and response.headers.get_list("X-Envai-Contract-Version") != ["3"]
                    )
                )
            ):
                raise CompatibilityError("Server does not support the selected contract")
            if version is not None and contract_code:
                raise CompatibilityError("Server rejected the selected contract")
        try:
            payload = strict_json(response.content)
        except (ValueError, UnicodeError):
            payload = None
        raise from_response(status, payload, response.headers.get("x-request-id"))

    @staticmethod
    def _negotiated(operation: str) -> bool:
        op = OPERATIONS[operation]
        return (
            (op["path"].startswith("/chats/") or op["path"].startswith("/atp/v3/"))
            or operation
            in ("getCapabilities", "getCapabilitiesLegacy", "getCompletion", "listCompletions")
            or "ChatAttachment" in operation
            or ("Wiki" in operation and operation != "getWikiWebhookJwks")
        )

    def _acknowledge(self, response: httpx.Response, version: int, *, native: bool = False) -> None:
        if response.headers.get_list("X-Envai-Contract-Version") != [str(version)]:
            raise CompatibilityError("Server did not acknowledge the selected contract")
        if native and "native-tasks-v1" not in {
            token.strip() for value in response.headers.get_list("X-Envai-Extensions")
            for token in value.split(",")
        }:
            raise CompatibilityError(
                "Server did not acknowledge native-tasks-v1; mutation outcome may be unknown"
            )

    def __repr__(self):
        return f"{self.__class__.__name__}()"

    def _observe(self, name: str, **details: Any) -> None:
        if self.observer:
            try:
                self.observer(name, details)
            except Exception:
                pass  # Observability must not change request delivery semantics.

    def _prepare(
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
        negotiated_gate: str | None = None,
    ):
        check_cancel(request_options)
        op = dict(OPERATIONS[operation])
        if op["path"] == "/api-keys" or op["path"].startswith("/api-keys/"):
            raise UnsupportedOperationError(
                "API key management requires a human session and CSRF; "
                "bearer/project-key clients are unsupported",
                code="session_required",
            )
        op["path_params"] = dict(path_params)
        if operation == "getProjectLogs":
            from .project_reports import validate_project_log_query

            validate_project_log_query(query)
            op["view"] = query.get("view") or "events"
        if operation == "uploadWikiSource" and data is not None:
            if not isinstance(data, dict):
                raise ValueError("Multipart data must be a dictionary")
            if "processing" in data:
                processing = data["processing"]
                if processing not in ("convert", "original"):
                    raise ValueError("Wiki source processing must be convert or original")
                op["wiki_processing"] = processing
        negotiated = self._negotiated(operation)
        if self.contract_version == 2 and (
            op["method"] != "GET"
            or operation in ("recoverChatDictionary", "recoverProtectedContext")
            or "ChatAttachment" in operation
            or ("Wiki" in operation and operation != "getWikiWebhookJwks")
        ):
            raise CompatibilityError("Legacy contract 2 is read-only and cannot access Wiki V1")
        op["operation"] = operation
        # A job waiter that already negotiated its own capability reads the task
        # snapshot under that gate instead of the generic detached_background one.
        op["negotiated_gate"] = negotiated_gate
        op["independent_jobs"] = negotiated_gate == "independent_jobs"
        op["contract_version"] = self.contract_version if negotiated else None
        path = op["path"]
        if operation.endswith("Legacy") and self.contract_version != 2:
            raise CompatibilityError("Legacy endpoints require explicit contract_version=2")
        if self.contract_version == 2 and operation == "getCapabilities":
            path = "/capabilities"
            op["response"] = {"$ref": "#/components/schemas/Capabilities"}
        for parameter in op["params"]:
            source = (
                path_params
                if parameter["in"] == "path"
                else query
                if parameter["in"] == "query"
                else headers
            )
            value = source.get(parameter["name"])
            if value is not None and parameter["in"] != "path":
                validate(parameter.get("schema", {}), value, request=True)
            elif value is None and parameter.get("required"):
                raise ValueError("Missing required parameter " + parameter["name"])
        for key, value in path_params.items():
            if not isinstance(value, str) or not value or value in (".", ".."):
                raise ValueError("Path parameters must be nonempty opaque strings")
            path = path.replace("{" + key + "}", quote(value, safe=""))
        url = (
            self.jwks_url
            if operation == "getJwks"
            else self.origin + "/.well-known/wiki-webhook-jwks.json"
            if operation == "getWikiWebhookJwks"
            else self.base_url + path
        )
        if operation == "downloadArtifact":
            query = {
                key: query.get(key) for key in ("artifact", "expires", "generation", "signature")
            }
        auth_headers = dict(self._headers)
        if op["response_type"] == "bytes":
            auth_headers["Accept"] = "application/octet-stream"
        if not op["auth"] or operation == "getJwks":
            auth_headers.pop("Authorization", None)
        if negotiated:
            auth_headers["X-Envai-Contract-Version"] = str(self.contract_version)
        # Header params are operation-specific, never arbitrary auth overrides.
        auth_headers.update({k: str(v) for k, v in headers.items() if v is not None})
        kwargs: dict[str, Any] = {
            "headers": auth_headers,
            "params": {
                k: ("true" if v is True else "false" if v is False else v)
                for k, v in query.items()
                if v is not None
            },
            "timeout": request_options.timeout
            if request_options and request_options.timeout is not None
            else self.timeout,
            "follow_redirects": False,
        }
        if isinstance(body, BaseModel):
            body = body.model_dump(mode="json", by_alias=True, exclude_unset=True)
        if operation == "updateChat" and (
            not isinstance(body, dict) or set(body) - {"title"}
        ):
            raise ValidationError("Chat update accepts only title", type="validation_error")
        if body is not None:
            validate(op["request"], body, request=True)
            kwargs["json"] = body
        elif op["request_required"] and op["media"] == "application/json":
            raise ValueError("Request body is required")
        if operation == "getWikiCategoryIndex":
            from .wiki import _index_options

            _index_options(
                {"from_": query.get("from"), "to": query.get("to"), "all": query.get("all")}
            )
            op["exhaustive"] = query.get("all") is True
        if files is not None:
            if operation == "testGenerateImage":
                entries = list(files.items()) if isinstance(files, dict) else list(files)
                normalized = []
                for name, value in entries:
                    if name not in ("files", "files[]"):
                        raise ValueError("Diagnostic image uploads use the files array")
                    values = value if isinstance(value, list) else [value]
                    for item in values:
                        content = item[1] if isinstance(item, tuple) else item
                        if isinstance(content, (bytes, str)):
                            size = len(content.encode() if isinstance(content, str) else content)
                        else:
                            try:
                                position = content.tell()
                                content.seek(0, 2)
                                size = content.tell()
                                content.seek(position)
                            except (AttributeError, OSError) as exc:
                                raise ValueError("Image upload requires bytes or a seekable file") from exc
                        if size > 10_240 * 1024:
                            raise ValueError("Diagnostic image exceeds 10240 KB")
                        normalized.append(("files[]", item))
                validate(op["request"], {**(data or {}), "files": ["file"] * len(normalized)}, request=True)
                files = normalized
            if operation in ("uploadWikiSource", "uploadChatAttachment"):
                from .wiki import _validate_upload

                # Every ordered part is validated before any wire, and the part
                # this validation accepted, not the caller's sequence, is sent.
                files = _validate_upload(files)
                if isinstance(data, dict) and "file" in data:
                    raise ValueError("Multipart data must not repeat the file part")
            if operation == "uploadChatAttachment":
                if data is not None and not isinstance(data, dict):
                    raise ValueError("Multipart data must be a dictionary")
                # The contract owns the upload mode enum and forbids extra parts.
                validate(op["request"], {"file": "attachment", **(data or {})}, request=True)
                # The exact validated mode is retained for the capability gate and
                # the response echo; a private copy of it is what gets transmitted.
                mode = (data or {}).get("mode")
                data = {"mode": mode} if mode is not None else None
                op["upload_mode"] = mode
            kwargs["files"], kwargs["data"] = files, data
        attachment_ids = (
            (kwargs.get("json") or {}).get("attachment_ids", [])
            if operation == "sendChatMessage"
            else []
        )
        if attachment_ids and not headers.get("Idempotency-Key"):
            raise ValueError("Attachment messages require Idempotency-Key")
        op["attachment_ids"] = attachment_ids
        if operation == "sendChatMessage":
            message_body = kwargs["json"]
            protected = message_body.get("anonymize") is True
            dictionary = message_body.get("dictionary", {})
            # A dictionary value is never transmitted when the caller did not
            # affirm anonymize: the refusal happens before any wire, including the
            # capability preflight.
            if dictionary and not protected:
                raise ValidationError("A dictionary requires anonymize=true")
            if sum(len(value) for value in dictionary.values()) > 1_048_576:
                raise ValidationError("The dictionary seed exceeds the total character limit")
            if "protected_context" in message_body or "resume_after_seq" in message_body:
                if not protected:
                    raise ValidationError("Protected context requires anonymize=true")
                if "protected_context" in message_body and "resume_after_seq" in message_body and message_body["resume_after_seq"] < message_body["protected_context"]["source_seq"]:
                    raise ValidationError("Resume cursor precedes protected context")
                if not headers.get("Idempotency-Key"):
                    raise ValidationError("Protected context requires Idempotency-Key")
                op["protected_context"] = True
            op["protected_message"] = protected
            # A protected turn with attachments needs an advertised protected
            # attachment resolver; it is never downgraded to an unprotected send.
            op["protected_attachments"] = bool(protected and attachment_ids)
        if operation in ("recoverChatDictionary", "recoverProtectedContext"):
            op["requested_turn_id"] = query.get("turn_id")
        op["body"] = kwargs.get("json", {})
        op["tool_pii_requested"] = any(key in op["body"] for key in ("pii", "pii_fields", "tool_pii_fields")) if isinstance(op["body"], dict) else False
        op["native_tasks"] = self.native_tasks
        from .native_contract import validate_native_request
        validate_native_request(operation, op["body"])
        if not self.native_tasks and (operation in (
            "deliverWorkflowResult", "delegateToTeam", "getDetachedTask",
            "cancelDetachedTask", "classifyPhase", "classifyChoice", "startIndependentJob"
        ) or op["body"].get("strict_model")):
            raise CompatibilityError("Native operations require native_tasks=True")
        return op, url, kwargs

    @staticmethod
    def _capability_preflight(operation: str, op: dict[str, Any], capabilities: Any) -> None:
        features = capabilities.features
        op["independent_jobs"] = "independent_jobs" in features
        required = {
            "deliverWorkflowResult": ("native_deliveries",),
            "delegateToTeam": ("cross_team_delegation", "delegated_job_lifecycle"),
            "getDetachedTask": ("detached_background",),
            "cancelDetachedTask": ("detached_background",),
            "classifyPhase": ("phase_classification",),
            "classifyChoice": ("finite_choice_classification",),
            "startIndependentJob": ("independent_jobs",),
        }.get(operation, ())
        if op.get("native_tasks") and op["method"] != "GET" and op["path"].startswith("/atp/v3/chats/"):
            required += ("detached_background",)
        if operation == "deliverWorkflowResult" and not op.get("body", {}).get("origin_turn_id"):
            required += ("originless_deliveries",)
        if op.get("body", {}).get("strict_model"):
            required += ("strict_model",)
        if op.get("body", {}).get("notify_origin") is False:
            required += ("delegation_notify_origin",)
        if op.get("protected_message") or operation in ("recoverChatDictionary", "recoverProtectedContext"):
            required += ("pii_anonymization",)
        if op.get("protected_context") or operation == "recoverProtectedContext":
            required += ("protected_client_context_v1",)
        if op.get("tool_pii_requested"):
            required += ("tool_pii_policy_v1",)
        for feature in required:
            if feature not in features:
                raise CompatibilityError("Server does not advertise " + feature)
        if op.get("protected_attachments") and not (PROTECTED_ATTACHMENT_RESOLVERS & set(features)):
            raise CompatibilityError("Server does not advertise a protected attachment resolver")
        if operation == "uploadChatAttachment":
            if "chat_attachments" not in features:
                raise CompatibilityError("Server does not advertise chat_attachments")
            if "chat_attachment_originals" not in features:
                raise CompatibilityError("Server does not advertise chat_attachment_originals")
            if op.get("upload_mode") == "protected_text" and PROTECTED_UPLOAD_FEATURE not in features:
                raise CompatibilityError("Server does not advertise " + PROTECTED_UPLOAD_FEATURE)
        elif (
            "ChatAttachment" in operation or op.get("attachment_ids")
        ) and "chat_attachments" not in features:
            raise CompatibilityError("Server does not advertise chat_attachments")
        if op.get("wiki_processing") == "original" and "wiki_original_sources" not in features:
            raise CompatibilityError("Server does not advertise wiki_original_sources")

    @classmethod
    def _requires_preflight(cls, operation: str, op: dict[str, Any]) -> bool:
        if op.get("negotiated_gate"):
            return False
        return (op["method"] != "GET" and cls._negotiated(operation)) or operation in (
            "getDetachedTask", "recoverChatDictionary", "recoverProtectedContext"
        ) or bool(op.get("tool_pii_requested"))

    @staticmethod
    def _private_send(op: dict[str, Any]) -> bool:
        """True when the operation carries a private payload or a private answer.

        A protected turn, an explicit protected_text upload and the private
        dictionary read all qualify. An underlying failure of such a send still
        holds the request, with its Authorization header and its private body,
        so no exception raised by httpx may reach the caller.
        """
        return bool(
            op.get("protected_message")
            or op.get("upload_mode") == "protected_text"
            or op.get("operation") in ("recoverChatDictionary", "recoverProtectedContext")
        )

    @staticmethod
    def _capability_read_failure(exc: BaseException) -> BaseException:
        """The fixed diagnostic of a failed capability read on a private operation.

        A returned answer is classified from its HTTP status alone; a transport
        failure keeps its own class and still carries no previous exception.
        """
        status = getattr(exc, "http_status", None)
        if type(status) is int:
            return status_error(status, message=PROTECTED_CAPABILITY_FAILURE)
        if isinstance(exc, TransportError):
            return TransportError("Protected message capability read failed")
        return CompatibilityError(PROTECTED_CAPABILITY_FAILURE)

    @staticmethod
    def _protected_context_error_code(op: dict[str, Any], response: httpx.Response) -> str | None:
        # Only the static recovery condition emitted by this exact endpoint/status
        # can survive. Never retain the server's message, type, details or headers.
        expected = None
        if op.get("operation") == "recoverProtectedContext" and response.status_code in (409, 503):
            expected = "protected_context_unavailable"
        elif op.get("operation") == "sendChatMessage" and op.get("protected_context"):
            expected = {422: "invalid_protected_context", 409: "protected_context_conflict"}.get(response.status_code)
        if expected is not None and len(response.content) <= 8192:
            try:
                payload = strict_json(response.content)
                envelope = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(envelope, dict) and envelope.get("code") == expected:
                    return expected
            except Exception:
                pass  # malformed or hostile response remains status-only
        return None

    def _decode_protected_message(self, op: dict[str, Any], response: httpx.Response) -> Any:
        """Decode a protected turn into a fixed, status-only outcome.

        The payload is already on the wire, so nothing the server returns may
        reach the caller except a static protected-context recovery code: no
        arbitrary returned error field, header or previous exception. The classification comes from the status alone and
        the acceptance stays as strict as for any other protected turn.
        """
        status = response.status_code
        failure: BaseException = CompatibilityError(PROTECTED_ACCEPTANCE_FAILURE)
        if not 200 <= status < 300:
            failure = (
                CompatibilityError("Server does not support the selected contract")
                if status == 426
                else status_error(status, message=PROTECTED_MESSAGE_FAILURE)
            )
            if isinstance(failure, EnvaiError):
                failure.code = self._protected_context_error_code(op, response)
        else:
            try:
                return self._decode_response(op, response)
            except Exception:
                pass  # the fixed diagnostic below is raised without the previous chain
        raise failure from None

    def _decode_protected_upload(self, op: dict[str, Any], response: httpx.Response) -> Any:
        """Confirm an explicit protected_text upload by its exact mode echo.

        A refused upload stays the server's API error and is never retried or
        downgraded. An accepted answer that does not echo ``protected_text``
        is an unconfirmed upload, not a native one.
        """
        if not 200 <= response.status_code < 300:
            return self._decode_response(op, response)
        failure: BaseException = CompatibilityError(PROTECTED_UPLOAD_FAILURE)
        try:
            uploaded = self._decode_response(op, response)
        except Exception:
            pass  # the fixed diagnostic below is raised without the previous chain
        else:
            if getattr(uploaded, "mode", None) == "protected_text":
                return uploaded
        raise failure from None

    def _decode(self, op: dict[str, Any], response: httpx.Response) -> Any:
        if op.get("protected_message"):
            return self._decode_protected_message(op, response)
        if op.get("upload_mode") == "protected_text":
            return self._decode_protected_upload(op, response)
        failure: BaseException | None = None
        try:
            if op.get("negotiated_gate") and op.get("operation") == "getDetachedTask":
                return self._decode_task_snapshot(op, response)
            if op.get("operation") in ("recoverChatDictionary", "recoverProtectedContext"):
                # Preserve only fixed, endpoint/status-specific recovery codes;
                # no returned type, message, details or headers are retained.
                if not 200 <= response.status_code < 300:
                    if response.status_code == 426:
                        raise CompatibilityError("Dictionary recovery requires contract 3")
                    error = status_error(response.status_code, message="Dictionary recovery failed")
                    error.code = self._protected_context_error_code(op, response)
                    raise error
                if response.status_code != 200 or "no-store" not in {
                    directive.strip().lower()
                    for value in response.headers.get_list("Cache-Control")
                    for directive in value.split(",")
                }:
                    raise CompatibilityError("Dictionary recovery did not return a no-store response")
            return self._decode_response(op, response)
        except ProtocolError as exc:
            if op.get("operation") in ("recoverChatDictionary", "recoverProtectedContext"):
                # The previous exception carries the raw private payload, so the
                # fixed diagnostic is raised outside this handler: neither the
                # payload nor the previous exception can reach the caller.
                failure = CompatibilityError(
                    "Dictionary recovery response is unavailable or malformed"
                )
            elif op.get("operation") == "getCapabilities":
                raise CompatibilityError(
                    "Server capabilities do not establish the selected contract"
                ) from exc
            else:
                raise
        if failure is not None:
            raise failure
        raise AssertionError("unreachable")

    def _decode_task_snapshot(self, op: dict[str, Any], response: httpx.Response) -> dict[str, Any]:
        """Return the raw snapshot so a job waiter reports the precise violation."""
        self._response_gate(op, response)
        try:
            value = strict_json(response.content)
        except (ValueError, UnicodeError) as exc:
            raise ProtocolError("Response is not valid JSON", raw=response.content) from exc
        if not isinstance(value, dict):
            raise ProtocolError("Task snapshot is not a JSON object", raw=value)
        return value

    def _decode_response(self, op: dict[str, Any], response: httpx.Response) -> Any:
        import copy

        version = op.get("contract_version")
        self._response_gate(op, response)
        if op["response"] is None:
            return None
        if op["response_type"] == "bytes":
            return response.content
        try:
            value = strict_json(response.content)
        except (ValueError, UnicodeError) as exc:
            raise ProtocolError("Response is not valid JSON", raw=response.content) from exc
        if op.get("operation") == "getProjectLogs":
            from .project_reports import normalize_project_log_payload

            value = normalize_project_log_payload(value)
        if version == 2:
            if op.get("operation") in ("getCompletion", "listCompletions"):
                validate_legacy_costs(value)
            schema = op["response"]
            if op.get("operation") in ("getCapabilities", "getCapabilitiesLegacy"):
                # Additive families and features are accepted exactly as in contract 3;
                # the protocol version and every other legacy field stay strict.
                schema = copy.deepcopy(LEGACY_OPENAPI["components"]["schemas"]["Capabilities"])
                for key in ("families", "features"):
                    schema["properties"][key]["items"].pop("enum", None)
            legacy = {"components": LEGACY_OPENAPI["components"], **schema}
            if next(
                Draft202012Validator(legacy, format_checker=FormatChecker()).iter_errors(value),
                None,
            ):
                raise ProtocolError(
                    "Response is not a truthful numeric legacy representation", raw=value
                )
        else:
            if op.get("operation") == "getCapabilities":
                from ._schema import OPENAPI

                schema = copy.deepcopy(OPENAPI["components"]["schemas"]["Capabilities"])
                schema["properties"]["features"]["items"].pop("enum", None)
                schema["properties"]["families"]["items"].pop("enum", None)
                target = _capabilities_payload(value)
                if target is not None and "features" in target:
                    normalized = _normalize_features(target["features"])
                    if normalized is not target["features"]:
                        value = copy.deepcopy(value)
                        target = _capabilities_payload(value)
                        if target is not None:
                            target["features"] = normalized
                validate(schema, value)
            elif op.get("operation") == "listModels":
                # The active catalog emits null for an unconfigured platform role.
                # Allow only explicit null in these two required response fields;
                # never change the pinned canonical contract or other operations.
                from ._schema import OPENAPI

                schemas = OPENAPI["components"]["schemas"]
                schema = copy.deepcopy(schemas["ModelList"])
                defaults = copy.deepcopy(schemas["ModelDefaults"])
                for role in ("orchestrator", "subagent"):
                    defaults["properties"][role]["type"] = ["string", "null"]
                schema["properties"]["defaults"] = defaults
                validate(schema, value)
            else:
                validate(op["response"], value)
        if op.get("operation") in ("getCapabilities", "getCapabilitiesLegacy") and version == 2:
            if type(value.get("protocol_version")) is not int or value["protocol_version"] != 2:
                raise CompatibilityError("Legacy capabilities must acknowledge protocol 2")
        if op.get("operation") == "getCapabilities" and version == 3:
            caps = value.get("data", value)
            if (
                type(caps.get("protocol_version")) is not int
                or caps["protocol_version"] != 3
                or caps.get("contract_version") != 3
                or caps.get("supported_contract_versions") != [2, 3]
                or caps.get("legacy_v2_mode") != "historical_reads_replay_only"
            ):
                raise CompatibilityError("Server capabilities do not establish contract 3")
        if op.get("operation") == "getWikiCategoryIndex":
            index = value["data"]
            if index["returned_count"] != len(index["entries"]) or (
                op.get("exhaustive")
                and (not index["is_complete"] or index["returned_count"] != index["total_count"])
            ):
                raise ProtocolError(
                    "The category index was truncated or has inconsistent counts", raw=value
                )
        if op.get("operation") in ("getCompletion", "listCompletions"):
            rows = value.get("data", value)
            for row in rows if isinstance(rows, list) else [rows]:
                snapshot = row.get("terminal_snapshot")
                if snapshot and snapshot["data"]["turn_id"] != row["id"]:
                    raise ProtocolError(
                        "Terminal snapshot belongs to a different completion", raw=value
                    )
        if op.get("protected_message") and (
            response.status_code != 202 or not isinstance(value, dict) or value.get("anonymize") is not True
        ):
            raise CompatibilityError("Protected message acceptance was not confirmed")
        if op.get("operation") == "recoverChatDictionary":
            requested_turn = op["requested_turn_id"]
            if value.get("chat_id") != op["path_params"]["chat_id"] or (
                ("turn_id" in value) != (requested_turn is not None)
                or value.get("turn_id") != requested_turn
            ):
                raise CompatibilityError("Dictionary recovery returned a different scope")
        if op.get("operation") == "recoverProtectedContext" and value.get("turn_id") != op["requested_turn_id"]:
            raise CompatibilityError("Protected context recovery returned a different turn")
        if op.get("attachment_ids") and value.get("attachment_ids") != op["attachment_ids"]:
            raise ProtocolError("Message acceptance omitted or changed attachment IDs", raw=value)
        if op["unwrap"]:
            value = value["data"]
        if op.get("operation") in ("createProjectTool", "updateProjectTool") and "pii" in op.get("body", {}):
            def nonempty_policy(policy):
                return {k: v for k, v in policy.items() if v}
            if nonempty_policy(value.get("pii", {})) != nonempty_policy(op["body"]["pii"]):
                raise CompatibilityError("Tool response did not confirm requested PII policy")
        from .native_contract import validate_native_response
        validate_native_response(op, value)
        from ._generated import RESPONSE_TYPES

        annotation: Any = RESPONSE_TYPES[op["response_type"]]
        if version == 2 and op.get("operation") in ("getCapabilities", "getCapabilitiesLegacy"):
            from .models import CapabilitiesLegacy

            annotation = CapabilitiesLegacy
        if version == 2 and op.get("operation") in ("getCompletion", "listCompletions"):
            from .models import LegacyCompletion, LegacyCompletionCollection

            annotation = LegacyCompletionCollection if op["operation"] == "listCompletions" else LegacyCompletion
        try:
            hydrated = TypeAdapter(annotation).validate_python(value)
        except ValueError as exc:
            raise ProtocolError(
                "Response cannot be hydrated under the selected contract", raw=value
            ) from exc
        if op.get("operation") == "getProjectLogs":
            from .project_reports import PROJECT_LOG_VIEW_TYPES

            expected = PROJECT_LOG_VIEW_TYPES[op.get("view", "events")]
            if not isinstance(hydrated, expected):
                raise ProtocolError(
                    "Project log view did not match the returned payload", raw=value
                )
        return hydrated


class SyncTransport(TransportBase):
    _http: httpx.Client

    def _read_capabilities(self, op: dict[str, Any], options: RequestOptions | None) -> Any:
        """Read the advertisement a mutation negotiates against.

        A private operation reads it before its payload is on the wire and still
        surfaces only a fixed, status-only diagnostic: no returned field, no
        returned header and no previous exception reach the caller.
        """
        if not self._private_send(op):
            return self._request(
                "getCapabilities", path_params={}, query={}, headers={}, request_options=options
            )
        failure: BaseException = CompatibilityError(PROTECTED_CAPABILITY_FAILURE)
        try:
            return self._request(
                "getCapabilities", path_params={}, query={}, headers={}, request_options=options
            )
        except (CancelledError, DeadlineExceeded):
            raise
        except Exception as exc:
            failure = self._capability_read_failure(exc)
        # Raised outside the handler so the previous exception is not chained.
        raise failure from None

    def _request(self, operation: str, **kwargs: Any) -> Any:
        options = kwargs.get("request_options")
        op, url, request = self._prepare(operation, **kwargs)
        if self._requires_preflight(operation, op):
            capabilities = self._read_capabilities(op, options)
            self._capability_preflight(operation, op, capabilities)
        private = self._private_send(op)
        for attempt in range(self.retry.max_retries + 1):
            check_cancel(options)
            request["timeout"] = _remaining(options, request["timeout"])
            failure: BaseException | None = None
            try:
                response = self._http.request(op["method"], url, **request)
            except httpx.RequestError as exc:
                if (stop := _stop_error(options)) is not None:
                    failure = stop
                elif not isinstance(exc, httpx.TransportError):
                    # A request failure that is not a transport failure, such as
                    # an answer that cannot be decoded, still holds the request:
                    # its Authorization header and its private body.
                    if not private:
                        raise  # an ordinary unprotected failure stays unchanged
                    # A private send keeps no previous exception: the fixed
                    # diagnostic below is raised outside this handler.
                    failure = TransportError(REQUEST_FAILURE)
                elif op["method"] != "GET" or attempt == self.retry.max_retries:
                    if private:
                        # A private send keeps no previous exception: the fixed
                        # diagnostic below is raised outside this handler.
                        failure = TransportError(REQUEST_FAILURE)
                    else:
                        raise TransportError(REQUEST_FAILURE) from exc
                else:
                    wait = delay(self.retry, attempt)
            else:
                if (
                    op["method"] != "GET"
                    or response.status_code not in (429, 502, 503, 504)
                    or attempt == self.retry.max_retries
                ):
                    check_cancel(options)
                    return self._decode(op, response)
                wait = delay(self.retry, attempt, response.headers.get("retry-after"))
            if failure is not None:
                raise failure
            check_cancel(options)
            if options and options.deadline is not None:
                wait = min(wait, max(0, options.deadline - time.monotonic()))
            self._observe("http.retry", operation=operation, attempt=attempt + 1)
            if options and options.cancel:
                options.cancel.wait(wait)
            else:
                time.sleep(wait)
        raise AssertionError("unreachable")


class AsyncTransport(TransportBase):
    _http: httpx.AsyncClient

    async def _send(self, method: str, url: str, options: RequestOptions | None,
                    request: dict[str, Any]) -> httpx.Response:
        if options is None or (options.deadline is None and options.cancel is None):
            return await self._http.request(method, url, **request)
        task = asyncio.create_task(self._http.request(method, url, **request))
        try:
            while True:
                check_cancel(options)
                wait = 0.01
                if options.deadline is not None:
                    wait = min(wait, max(0, options.deadline-time.monotonic()))
                done, _ = await asyncio.wait((task,), timeout=wait)
                if done:
                    check_cancel(options)
                    return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _read_capabilities(self, op: dict[str, Any], options: RequestOptions | None) -> Any:
        """Read the advertisement a mutation negotiates against.

        A private operation reads it before its payload is on the wire and still
        surfaces only a fixed, status-only diagnostic: no returned field, no
        returned header and no previous exception reach the caller.
        """
        if not self._private_send(op):
            return await self._request(
                "getCapabilities", path_params={}, query={}, headers={}, request_options=options
            )
        failure: BaseException = CompatibilityError(PROTECTED_CAPABILITY_FAILURE)
        try:
            return await self._request(
                "getCapabilities", path_params={}, query={}, headers={}, request_options=options
            )
        except (CancelledError, DeadlineExceeded):
            raise
        except Exception as exc:
            failure = self._capability_read_failure(exc)
        # Raised outside the handler so the previous exception is not chained.
        raise failure from None

    async def _request(self, operation: str, **kwargs: Any) -> Any:
        options = kwargs.get("request_options")
        op, url, request = self._prepare(operation, **kwargs)
        if self._requires_preflight(operation, op):
            capabilities = await self._read_capabilities(op, options)
            self._capability_preflight(operation, op, capabilities)
        private = self._private_send(op)
        for attempt in range(self.retry.max_retries + 1):
            check_cancel(options)
            request["timeout"] = _remaining(options, request["timeout"])
            failure: BaseException | None = None
            try:
                response = await self._send(op["method"], url, options, request)
            except httpx.RequestError as exc:
                if (stop := _stop_error(options)) is not None:
                    failure = stop
                elif not isinstance(exc, httpx.TransportError):
                    # A request failure that is not a transport failure, such as
                    # an answer that cannot be decoded, still holds the request:
                    # its Authorization header and its private body.
                    if not private:
                        raise  # an ordinary unprotected failure stays unchanged
                    # A private send keeps no previous exception: the fixed
                    # diagnostic below is raised outside this handler.
                    failure = TransportError(REQUEST_FAILURE)
                elif op["method"] != "GET" or attempt == self.retry.max_retries:
                    if private:
                        # A private send keeps no previous exception: the fixed
                        # diagnostic below is raised outside this handler.
                        failure = TransportError(REQUEST_FAILURE)
                    else:
                        raise TransportError(REQUEST_FAILURE) from exc
                else:
                    wait = delay(self.retry, attempt)
            else:
                if (
                    op["method"] != "GET"
                    or response.status_code not in (429, 502, 503, 504)
                    or attempt == self.retry.max_retries
                ):
                    check_cancel(options)
                    return self._decode(op, response)
                wait = delay(self.retry, attempt, response.headers.get("retry-after"))
            if failure is not None:
                raise failure
            check_cancel(options)
            if options and options.deadline is not None:
                wait = min(wait, max(0, options.deadline - time.monotonic()))
            self._observe("http.retry", operation=operation, attempt=attempt + 1)
            until = time.monotonic()+wait
            while time.monotonic() < until:
                check_cancel(options)
                await asyncio.sleep(min(0.01, max(0, until-time.monotonic())))
        raise AssertionError("unreachable")
