# Protected context and field-level PII policy

Use one authoritative private snapshot per chat. Fetch
`recoverProtectedContext` / `recover_protected_context` with the completed
turn ID; persist the returned messages, dictionary, revision and receipt
atomically in the application. Do not send the dictionary or receipt to a
model, log it, or mix snapshots across chats. Send the unchanged complete
snapshot as `protected_context` on a new protected message with
`anonymize: true` and an idempotency key. A top-level dictionary is an optional,
append-only overlay, not a replacement for the signed dictionary.

Tool declarations carry `pii: {input: {...}, output: {...}}` with JSON Pointer
paths mapped to `none`, `required`, or `optional`. Unlisted fields are none.
Use `tool_pii_fields` on the message to select optional fields for one turn.
A signed local tool handler may return the explicit SDK `PIIToolOutput`
wrapper to select declared optional output paths for only that call. The
wrapper is serialized as output plus separate `pii_fields`; it does not
modify the tool's application output. The server validates policy and scope.
Required rules cannot be disabled.

The SDK retains the reviewed 150-operation base and adds the protected
context endpoint (151-operation supported subset), extracting the new PII
schemas into a separately provenanced overlay. It does not claim support for
the eight unrelated newer routes. The original OpenAPI and event sources
remain byte-exact; regenerate the derived contract using the pinned source
and `scripts/extract-pii-overlay.py`.

Recovery failures expose only the HTTP status and one fixed recovery code when
it exactly matches the endpoint and status: protected-context GET 409/503
`protected_context_unavailable`; protected-context POST 422
`invalid_protected_context` or 409 `protected_context_conflict`. Ordinary
protected messages and dictionary recovery do not accept those codes. Other
server code, message, type, details and request headers remain redacted.
