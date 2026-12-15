"""Shared, language-neutral parity corpus over the real public transport.

The frozen corpus ``fixtures/parity/sdk-parity-accepted.json`` (corpus
``sdk-parity-accepted``, revision 3, 53 cases) is consumed here through a real
loopback HTTP server, the public client constructor and the public operation,
stream and waiter entry points only. No ``httpx.MockTransport`` and no private
transport is used.

Harness rules, all of them faithful to the fixture:

1. **Verbatim responses.** Every scripted status, header and body is served
   exactly as written. The harness never adds, mirrors or removes an
   acknowledgment, so the strict production acknowledgment checks of the SDK
   decide every negotiated answer.
2. **Verbatim stream cursor.** The stream is opened at the ``after`` argument of
   the case. ``resume`` is a language-neutral named argument that is never a
   wire field: this SDK has no same-runtime resume option, so it is ignored and
   the harness asserts that the token never reaches any recorded request.
3. **Per-case native-task opt-in.** The client enables native tasks exactly when
   the declared request headers of the case carry ``X-Envai-Extensions``, and the
   harness asserts that every recorded request matches that opt-in.
4. **Delayed responses.** The second read is in flight before expiry. Hold its
   marked terminal answer until after the budget measured from waiter invocation.
   The corpus permits virtual time: charge the actual poll interval and advance
   past expiry only upon receipt of the terminal request, never on a timer.

Cases without a ``harness`` block use a 10 ms poll interval and a 2 s deadline.
"""

from __future__ import annotations

import copy
import email.policy
import hashlib
import json
import math
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel

from envai import models
from envai._schema import OPERATIONS
from envai.errors import (
    AccessDeniedError,
    AuthenticationError,
    CancelledError,
    CompatibilityError,
    ConflictError,
    DeadlineExceeded,
    EnvaiError,
    NotFoundError,
    PaymentRequiredError,
    ProtocolError,
    RateLimitError,
    ServerError,
    UnsupportedOperationError,
    ValidationError,
)
from envai.events import UnknownEvent

CORPUS_PATH = Path(__file__).parent / "fixtures/parity/sdk-parity-accepted.json"
CORPUS_SHA256 = "fd3f1f8f276dea9e20c39db7bac8ddc645df4af627196083d9724f7b89043e02"
CORPUS_ID = "sdk-parity-accepted"
CORPUS_REVISION = 3
SERVER_PIN = "942e61b745914617d2c146ace2a4b311850729f7"
CASE_COUNT = 53
SYNTHETIC_KEY = "parity-synthetic-project-key"
DEFAULT_POLL_INTERVAL = 0.01
DEFAULT_TIMEOUT = 2.0
RESUME_TOKEN = "same-runtime"
#: Returned fields that would move a field-derived classification. The
#: status-only cases must classify identically when the server answers these.
ADVERSARIAL_ERROR = {
    "type": "provider_error",
    "code": "contract_upgrade_required",
    "message": "adversarial server text",
    "details": {"adversarial": "server detail"},
}
_STATUS_CLASSIFICATION = {
    401: "authentication_required",
    402: "payment_required",
    403: "access_denied",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
    429: "rate_limit",
}


def load_corpus() -> dict[str, Any]:
    raw = CORPUS_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != CORPUS_SHA256:
        raise AssertionError(f"frozen corpus digest mismatch: {digest}")
    corpus = json.loads(raw)
    ids = [case["id"] for case in corpus["cases"]]
    if (
        not corpus["frozen"]
        or corpus["corpus_id"] != CORPUS_ID
        or corpus["revision"] != CORPUS_REVISION
        or corpus["server_pin"] != SERVER_PIN
        or len(ids) != CASE_COUNT
        or len(set(ids)) != CASE_COUNT
    ):
        raise AssertionError("unexpected corpus identity")
    return corpus


def resolve_pointer(corpus: dict[str, Any], ref: str) -> Any:
    current: Any = corpus
    for segment in ref.split("/"):
        if not isinstance(current, dict) or segment not in current:
            raise AssertionError(f"pointer {ref} is not an object path")
        current = current[segment]
    return current


def resolve_constants(corpus: dict[str, Any], value: Any) -> Any:
    if isinstance(value, str) and value.startswith("$constants."):
        name = value[len("$constants."):]
        if name not in corpus["constants"]:
            raise AssertionError(f"unknown constant {name}")
        return corpus["constants"][name]
    if isinstance(value, dict):
        return {key: resolve_constants(corpus, child) for key, child in value.items()}
    if isinstance(value, list):
        return [resolve_constants(corpus, child) for child in value]
    return value


def argument(corpus: dict[str, Any], case: dict[str, Any], name: str) -> Any:
    if name in case["client"].get("omit", []):
        return None
    raw = case["client"]["arguments"].get(name)
    if raw is None:
        return None
    return resolve_constants(corpus, raw)


def has_argument(case: dict[str, Any], name: str) -> bool:
    return name not in case["client"].get("omit", []) and name in case["client"]["arguments"]


def case_opted_in(case: dict[str, Any]) -> bool:
    """Native tasks are enabled exactly when the case declares the extension."""
    headers = (case.get("request") or {}).get("headers") or {}
    return any(name.lower() == "x-envai-extensions" for name in headers)


def adversarial_case(case: dict[str, Any]) -> dict[str, Any]:
    """The same case with every returned error field replaced by an adversarial one.

    A classification that depends on a returned field moves under these values;
    a classification derived from the HTTP status alone does not.
    """
    clone = copy.deepcopy(case)
    for route in clone["routes"]:
        for response in route["responses"]:
            body = response.get("body")
            if response["status"] < 400 or not isinstance(body, dict):
                continue
            error = body.get("error")
            if isinstance(error, dict):
                response["body"] = {"error": {**error, **ADVERSARIAL_ERROR}}
    return clone


_OPERATION_TEMPLATES = [
    (re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", op["path"]) + "$"), op["method"], name)
    for name, op in OPERATIONS.items()
]


def operation_of(method: str, path: str, headers: dict[str, str]) -> str:
    """Resolve the operation id the public client actually sent."""
    for pattern, op_method, name in _OPERATION_TEMPLATES:
        if op_method == method and pattern.match(path):
            if path == "/capabilities" and headers.get("x-envai-contract-version") == "2":
                return "getCapabilitiesLegacy"
            return name
    return "unscripted"


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    parts: dict[str, list[str]] = {}
    files: dict[str, list[str]] = {}
    if not content_type.split(";", 1)[0].strip().lower() == "multipart/form-data":
        return parts, files
    raw = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        if filename:
            files.setdefault(name, []).append(filename)
            continue
        payload = part.get_payload(decode=True) or b""
        parts.setdefault(name, []).append(payload.decode("utf-8", "replace"))
    return parts, files


class WaiterClock:
    """One timeline for SDK deadlines, poll waits and loopback observations."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.sleep(seconds)

    def expire(self, deadline: float) -> None:
        assert self.now < deadline
        self.now = math.nextafter(deadline, math.inf)


@dataclass
class Recorded:
    operation: str = "unscripted"
    method: str = ""
    path: str = ""
    query: dict[str, list[str]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    parts: dict[str, list[str]] = field(default_factory=dict)
    files: dict[str, list[str]] = field(default_factory=dict)
    status: int = 0
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: bytes = b""
    received_at: float = field(default_factory=time.monotonic)
    attempted_at: float | None = None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "envai-parity-harness/1"

    def log_message(self, *args: Any) -> None:  # pragma: no cover - silence the server
        return

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def do_PUT(self) -> None:
        self._serve()

    def do_DELETE(self) -> None:
        self._serve()

    def do_PATCH(self) -> None:
        self._serve()

    def _serve(self) -> None:
        harness: HarnessServer = self.server.harness  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path[len("/api/v1"):] if parsed.path.startswith("/api/v1") else parsed.path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        headers = {key.lower(): value for key, value in self.headers.items()}
        record = Recorded(
            received_at=harness.monotonic(),
            operation=operation_of(self.command, path, headers),
            method=self.command,
            path=path,
            query=parse_qs(parsed.query, keep_blank_values=True),
            headers=headers,
            body=body,
        )
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() == "multipart/form-data":
            record.parts, record.files = parse_multipart(headers["content-type"], body)
        route = harness.match(record)
        if route is None:
            record.status = 501
            harness.unscripted.append(f"{record.method} {record.path}")
            harness.append(record)
            self.send_response(501)
            self.send_header("Content-Type", "application/json")
            payload = b'{"error":{"type":"unscripted","message":"no route"}}'
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        response = harness.next_response(route)
        body_bytes = b""
        if response.get("body_ref"):
            body_bytes = json.dumps(resolve_pointer(harness.corpus, response["body_ref"])).encode()
        elif response.get("body") is not None:
            body_bytes = json.dumps(response["body"]).encode()
        sent = dict(response.get("headers", {}))
        frames = (response.get("sse") or {}).get("frames")
        record.response_headers = {key.lower(): value for key, value in sent.items()}
        record.response_body = body_bytes
        record.status = response["status"]
        harness.before_write(record)
        # Publish the record before any byte is written so the harness never reads
        # the request list while this answer is still in flight.
        harness.append(record)
        self.send_response(response["status"])
        for name, value in sent.items():
            self.send_header(name, value)
        if frames is None:
            self.send_header("Content-Length", str(len(body_bytes)))
        # send_header reopens the connection for a scripted Connection: keep-alive;
        # a finite answer still ends with the response.
        self.close_connection = True
        if response.get("after_deadline"):
            # Keep this request pending. Attempt the complete answer even if the
            # transport abandons the socket as soon as the deadline expires.
            assert harness.deadline is not None
            if harness.clock is not None:
                harness.clock.expire(harness.deadline)
            else:
                # The standalone delivery test uses a real wall-clock delay.
                time.sleep(max(0, harness.deadline - time.monotonic()) + 0.02)
            record.attempted_at = harness.monotonic()
            try:
                self.end_headers()
                self.wfile.write(body_bytes)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                harness.terminal_attempted.set()
            return
        self.end_headers()
        if frames is None:
            if body_bytes:
                self.wfile.write(body_bytes)
            return
        for frame in frames:
            self.wfile.write(frame.encode())
            self.wfile.flush()
        if path.startswith("/atp/v3/"):
            # A contract 3 stream stays open; a contract 2 read is a finite snapshot.
            self.connection.settimeout(0.2)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not harness.stop.is_set():
                try:
                    if not self.rfile.read1(65536):
                        break
                except (TimeoutError, socket.timeout, OSError):
                    continue


class HarnessServer:
    """Loopback server that serves one case and records every outbound request."""

    def __init__(self, corpus: dict[str, Any], case: dict[str, Any]):
        self.corpus, self.case = corpus, case
        self.requests: list[Recorded] = []
        self.unscripted: list[str] = []
        self.exhausted: list[str] = []
        self.served: dict[int, int] = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.cancel = threading.Event()
        self.clock: WaiterClock | None = None
        self.deadline: float | None = None
        self.terminal_attempted = threading.Event()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.harness = self  # type: ignore[attr-defined]
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def match(self, record: Recorded) -> dict[str, Any] | None:
        for index, route in enumerate(self.case["routes"]):
            if route["method"] == record.method and route["path"] == record.path:
                return {**route, "_index": index}
        return None

    def monotonic(self) -> float:
        return self.clock.monotonic() if self.clock else time.monotonic()

    def start_waiter(self, timeout: float) -> None:
        assert self.deadline is None
        self.deadline = self.monotonic() + timeout

    def assert_late_terminal(self) -> None:
        assert self.terminal_attempted.wait(timeout=2), "no terminal answer attempted"
        reads = self.recorded()
        assert [(r.method, r.operation) for r in reads] == [
            ("GET", "getCapabilities"), ("GET", "getDetachedTask"), ("GET", "getDetachedTask"),
        ]
        assert [json.loads(r.response_body)["status"] for r in reads[1:]] == ["running", "completed"]
        terminal = reads[-1]
        assert self.deadline is not None and terminal.attempted_at is not None
        interval, timeout = waiter_bounds(self.case)
        assert self.deadline == timeout  # The virtual invocation starts at zero.
        assert terminal.received_at - reads[1].received_at == interval
        assert terminal.received_at < self.deadline < terminal.attempted_at

    def next_response(self, route: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            index = route["_index"]
            served = self.served.get(index, 0)
            responses = route["responses"]
            if served >= len(responses):
                if not route.get("repeat_last") or not responses:
                    self.exhausted.append(f"{route['method']} {route['path']}")
                    return {"status": 501, "headers": {"Content-Type": "application/json"},
                            "body": {"error": {"type": "unscripted", "message": "exhausted"}}}
                return responses[-1]
            self.served[index] = served + 1
            return responses[served]

    def before_write(self, record: Recorded) -> None:
        """Trigger the scripted caller cancellation once the read bound is reached."""
        block = self.case.get("harness") or {}
        bound = block.get("cancel_after_task_reads") or 0
        if not bound or record.operation != "getDetachedTask":
            return
        with self.lock:
            reads = sum(1 for seen in self.requests if seen.operation == "getDetachedTask")
        if reads + 1 >= bound:
            self.cancel.set()

    def append(self, record: Recorded) -> None:
        with self.lock:
            self.requests.append(record)

    def recorded(self) -> list[Recorded]:
        with self.lock:
            return list(self.requests)


def scripted_frames(case: dict[str, Any]) -> list[dict[str, Any]]:
    frames = []
    for route in case["routes"]:
        for response in route["responses"]:
            for frame in (response.get("sse") or {}).get("frames", []):
                payload = frame.strip()
                if payload.startswith("data:"):
                    payload = payload[5:].strip()
                frames.append(json.loads(payload))
    return frames


def stream_cursor(case: dict[str, Any]) -> int:
    """The corpus cursor of a stream case; never normalized by the harness.

    The pinned replay filter emits only events with a sequence greater than
    ``after``, so a scripted replay must start at ``after + 1``. The harness
    proves that the fixture is contiguous instead of moving the cursor, which
    keeps the replay-gap detector of the SDK enabled.
    """
    raw = case["client"]["arguments"].get("after", 0)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise AssertionError(f"{case['id']}: unsupported stream cursor {raw!r}")
    frames = scripted_frames(case)
    if frames and frames[0]["seq"] != raw + 1:
        raise AssertionError(
            f"{case['id']}: scripted replay starts at seq {frames[0]['seq']} on a stream "
            f"opened at after={raw}"
        )
    return raw


def to_document(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, dict):
        return value
    raise AssertionError("result is not a JSON document")


def path_value(document: Any, path: str) -> tuple[Any, bool]:
    current = document
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return None, False
        current = current[segment]
    return current, True


def pointer_value(document: Any, pointer: str) -> tuple[Any, bool]:
    current = document
    for segment in pointer.lstrip("/").split("/"):
        if not isinstance(current, dict) or segment not in current:
            return None, False
        current = current[segment]
    return current, True


def _classification(err: BaseException) -> str:
    for cls, name in (
        (NotFoundError, "not_found"),
        (ValidationError, "validation_error"),
        (AccessDeniedError, "access_denied"),
        (AuthenticationError, "authentication_required"),
        (ConflictError, "conflict"),
        (RateLimitError, "rate_limit"),
        (PaymentRequiredError, "payment_required"),
        (ServerError, "server_error"),
    ):
        if isinstance(err, cls):
            return name
    return "http_error"


def classify(err: BaseException) -> tuple[str, dict[str, Any]]:
    if isinstance(err, UnsupportedOperationError) or (
        isinstance(err, ValidationError) and err.http_status is None
    ):
        return "local_unsupported", {"reason": err.message}
    if isinstance(err, (DeadlineExceeded, TimeoutError)):
        return "timeout", {}
    if isinstance(err, CancelledError):
        return "cancelled", {}
    if isinstance(err, CompatibilityError):
        return "compatibility", {"reason": err.message}
    if isinstance(err, ProtocolError):
        return "protocol", {"reason": err.message}
    if isinstance(err, EnvaiError) and err.http_status is not None:
        return "api", {
            "http_status": err.http_status,
            "error_type": err.type,
            "error_code": err.code,
            "classification": _classification(err),
        }
    return "unknown", {}


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def assert_wire(case: dict[str, Any], requests: list[Recorded]) -> None:
    wire = case["expect"].get("wire")
    if not wire:
        return
    if wire.get("zero_wire") and requests:
        raise AssertionError(f"expected zero wire, recorded {len(requests)} requests")
    for request in requests:
        if wire.get("allowed_operations") and request.operation not in wire["allowed_operations"]:
            raise AssertionError(f"operation {request.operation} is not allowed")
        if request.operation in (wire.get("forbidden_operations") or []):
            raise AssertionError(f"forbidden operation {request.operation} was sent")
    bound = wire.get("max_task_reads")
    if bound is not None:
        reads = sum(1 for request in requests if request.operation == "getDetachedTask")
        if reads > bound:
            raise AssertionError(f"{reads} task reads exceed the bound {bound}")


def assert_negotiation(case: dict[str, Any], requests: list[Recorded]) -> None:
    """Every recorded request must match the native-task opt-in of the case."""
    opted_in = case_opted_in(case)
    for request in requests:
        sent = "x-envai-extensions" in request.headers
        if sent != opted_in:
            raise AssertionError(
                f"{request.method} {request.path} sent X-Envai-Extensions={sent}, "
                f"case opt-in is {opted_in}"
            )
    if "resume" not in case["client"]["arguments"]:
        return
    token = str(case["client"]["arguments"]["resume"])
    if token != RESUME_TOKEN:
        raise AssertionError(f"unsupported resume acknowledgement {token!r}")
    for request in requests:
        sent = (
            token in json.dumps(request.query)
            or token in json.dumps(request.headers)
            or token in request.body.decode("utf-8", "replace")
        )
        if sent:
            raise AssertionError(f"{request.method} {request.path} sent the resume token")


def assert_verbatim(case: dict[str, Any], requests: list[Recorded]) -> None:
    """Every served answer must carry exactly the headers the fixture scripts."""
    for request in requests:
        scripted = [
            {name.lower(): value for name, value in (response.get("headers") or {}).items()}
            for route in case["routes"]
            if route["method"] == request.method and route["path"] == request.path
            for response in route["responses"]
            if response["status"] == request.status
        ]
        if request.response_headers not in scripted:
            raise AssertionError(
                f"{request.method} {request.path} answered with headers "
                f"{request.response_headers}, which the fixture does not script"
            )


def assert_request(case: dict[str, Any], requests: list[Recorded]) -> None:
    spec = case.get("request") or {}
    assertions = spec.get("assertions") or []
    if not assertions:
        return
    if not requests:
        raise AssertionError("no request recorded for wire assertions")
    request = requests[-1]
    if spec.get("method") and request.method != spec["method"]:
        raise AssertionError(f"method {request.method}")
    if spec.get("path") and request.path != spec["path"]:
        raise AssertionError(f"path {request.path}")
    for assertion in assertions:
        kind, name = assertion["kind"], assertion.get("name")
        if kind == "header_present":
            if not request.headers.get(name.lower()):
                raise AssertionError(f"header {name} missing")
        elif kind == "header_absent":
            if request.headers.get(name.lower()):
                raise AssertionError(f"header {name} present")
        elif kind == "header_equals":
            if request.headers.get(name.lower()) != assertion["value"]:
                raise AssertionError(f"header {name} = {request.headers.get(name.lower())!r}")
        elif kind == "query_present":
            if name not in request.query:
                raise AssertionError(f"query {name} missing")
        elif kind == "query_absent":
            if name in request.query:
                raise AssertionError(f"query {name} present")
        elif kind == "query_equals":
            if (request.query.get(name) or [None])[0] != assertion["value"]:
                raise AssertionError(f"query {name} = {request.query.get(name)}")
        elif kind == "multipart_part_present":
            if not request.parts.get(name) and not request.files.get(name):
                raise AssertionError(f"multipart part {name} missing")
        elif kind == "multipart_part_absent":
            if request.parts.get(name) or request.files.get(name):
                raise AssertionError(f"multipart part {name} present")
        elif kind == "multipart_part_equals":
            values = request.parts.get(name) or []
            if values != [assertion["value"]]:
                raise AssertionError(f"multipart part {name} = {values}")
        elif kind in ("json_field_present", "json_field_absent", "json_field_equals"):
            try:
                body = json.loads(request.body)
            except ValueError as exc:
                raise AssertionError("request body is not JSON") from exc
            value, present = pointer_value(body, assertion["pointer"])
            if kind == "json_field_present" and not present:
                raise AssertionError(f"json field {assertion['pointer']} missing")
            if kind == "json_field_absent" and present:
                raise AssertionError(f"json field {assertion['pointer']} present")
            if kind == "json_field_equals" and (not present or value != assertion["value"]):
                raise AssertionError(f"json field {assertion['pointer']} = {value}")
        else:
            raise AssertionError(f"unsupported assertion kind {kind}")


def assert_not_surfaced(err: BaseException, fields: list[str], response_body: bytes) -> None:
    """No field listed in ``must_not_surface`` may reach the caller."""
    if not fields:
        return
    try:
        payload = json.loads(response_body)
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        error = {}
    surfaced = json.dumps(
        {
            "message": getattr(err, "message", None),
            "code": getattr(err, "code", None),
            "details": getattr(err, "details", None),
            "raw": getattr(err, "raw", None),
            "text": str(err),
        },
        default=str,
    )
    for surfaced_field in fields:
        name = surfaced_field.split(".")[-1]
        if name in ("code", "details") and getattr(err, name, None) is not None:
            raise AssertionError(f"{surfaced_field} reached the caller as {getattr(err, name)!r}")
        value = error.get(name)
        if value is None:
            continue
        if json.dumps(value, default=str) in surfaced:
            raise AssertionError(f"{surfaced_field} reached the caller")


def assert_error(case: dict[str, Any], err: BaseException | None, requests: list[Recorded]) -> None:
    want = case["expect"].get("error")
    if not want:
        raise AssertionError("error expectation missing")
    if err is None:
        raise AssertionError(f"expected {want['category']} error")
    category, detail = classify(err)
    if category != want["category"]:
        raise AssertionError(f"error category {category} ({err!r}), want {want['category']}")
    if want.get("must_not_send_request") and requests:
        raise AssertionError(f"local refusal sent {len(requests)} requests")
    if want.get("http_status") and detail.get("http_status") != want["http_status"]:
        raise AssertionError(f"http status {detail.get('http_status')}")
    if want.get("error_type") and detail.get("error_type") != want["error_type"]:
        raise AssertionError(f"error type {detail.get('error_type')!r}")
    if want.get("error_code") and detail.get("error_code") != want["error_code"]:
        raise AssertionError(f"error code {detail.get('error_code')!r}")
    if want.get("reason") and _normalized(detail.get("reason", "")) != _normalized(want["reason"]):
        raise AssertionError(f"reason {detail.get('reason')!r}, want {want['reason']!r}")
    if want.get("outcome_unknown") and category not in ("timeout", "cancelled"):
        raise AssertionError(f"outcome_unknown requires timeout or cancelled, got {category}")
    if want.get("classification") and detail.get("classification") != want["classification"]:
        raise AssertionError(
            f"classification {detail.get('classification')!r}, want {want['classification']!r}"
        )
    derived = want.get("classification_derived_from")
    if derived is not None:
        if derived != "http_status":
            raise AssertionError(f"unsupported classification source {derived}")
        expected = _STATUS_CLASSIFICATION.get(want.get("http_status"))
        if expected is None or detail.get("classification") != expected:
            raise AssertionError(
                f"classification {detail.get('classification')!r} is not derived from "
                f"HTTP status {want.get('http_status')}"
            )
    if want.get("must_not_surface"):
        body = requests[-1].response_body if requests else b""
        assert_not_surfaced(err, want["must_not_surface"], body)


def assert_result(case: dict[str, Any], value: Any, requests: list[Recorded]) -> None:
    expect = case["expect"]
    if not (expect.get("match") or expect.get("present") or expect.get("absent")
            or expect.get("response_headers")):
        return
    document = to_document(value)
    for match in expect.get("match", []):
        got, present = path_value(document, match["path"])
        if not present or got != match["equals"]:
            raise AssertionError(f"result {match['path']} = {got} (present={present})")
    for path in expect.get("present", []):
        if not path_value(document, path)[1]:
            raise AssertionError(f"result {path} must be present")
    for path in expect.get("absent", []):
        got, present = path_value(document, path)
        if present:
            raise AssertionError(f"result {path} must be absent, got {got}")
    for header in expect.get("response_headers", []):
        if not requests:
            raise AssertionError("no response recorded")
        got = requests[-1].response_headers.get(header["name"].lower())
        if got != header["equals"]:
            raise AssertionError(f"response header {header['name']} = {got!r}")


def assert_events(case: dict[str, Any], events: list[Any]) -> None:
    expected = case["expect"].get("events") or []
    if not expected:
        return
    if len(events) != len(expected):
        raise AssertionError(f"decoded {len(events)} events, want {len(expected)}")
    for index, (event, want) in enumerate(zip(events, expected)):
        if want.get("index") != index:
            raise AssertionError(f"event {index} index {want.get('index')}")
        typed = not isinstance(event, UnknownEvent)
        if typed != want["typed"]:
            raise AssertionError(f"event {index} typed={typed}, want {want['typed']}")
        if typed and not isinstance(event.data, BaseModel):
            raise AssertionError(f"event {index} payload is not hydrated")
        if not typed and not isinstance(event.data, dict):
            raise AssertionError(f"event {index} unknown payload is not verbatim")
        for match in want.get("match", []):
            got, present = path_value(event.raw, match["path"])
            if not present or got != match["equals"]:
                raise AssertionError(f"event {index} {match['path']} = {got} (present={present})")
        if "inner_typed_event" not in want:
            continue
        inner = event.inner_event()
        if inner is None:
            raise AssertionError(f"event {index} is not a task.event wrapper")
        if want["inner_typed_event"] is None:
            if inner.typed:
                raise AssertionError(f"event {index} inner type {inner.type} must stay unknown")
            continue
        if not inner.typed or inner.type != want["inner_typed_event"]:
            raise AssertionError(f"event {index} inner typed event {inner.type} (typed={inner.typed})")
        if not isinstance(inner.payload, BaseModel):
            raise AssertionError(f"event {index} inner payload is not hydrated")


def message_body(corpus: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {"message": argument(corpus, case, "message")}
    for name in ("attachment_ids", "anonymize", "dictionary"):
        if has_argument(case, name):
            body[name] = argument(corpus, case, name)
    return body


def receipt_model(corpus: dict[str, Any], case: dict[str, Any]) -> models.TeamDelegationReceipt:
    raw = argument(corpus, case, "receipt")
    return models.TeamDelegationReceipt(**raw)


def waiter_bounds(case: dict[str, Any]) -> tuple[float, float]:
    block = case.get("harness") or {}
    interval = block.get("poll_interval_ms", 0) / 1000 or DEFAULT_POLL_INTERVAL
    timeout = block.get("timeout_ms", 0) / 1000 or DEFAULT_TIMEOUT
    return interval, timeout
