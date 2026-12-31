"""Envai Teams SDK: explicit clients, strict ATP events, opt-in client tools."""

from . import errors, models
from ._transport import RequestOptions, RetryPolicy
from .attachments import AttachmentMode
from .client import AsyncEnvaiClient, EnvaiClient
from .errors import CompatibilityError, WebhookStoreError, WebhookVerificationError
from .events import Event, InnerEvent, TurnResult, UnknownEvent, parse_event
from .scoped import (
    AsyncBillingServiceClient,
    AsyncHumanSessionClient,
    AsyncInternalServiceClient,
    AsyncPublicCallbackClient,
    BillingServiceClient,
    HmacBillingSigner,
    HumanSessionClient,
    InternalServiceClient,
    PublicCallbackClient,
)
from .stream import AsyncEventStream, EventStream
from .wiki_inbox import (
    PostgresWikiWebhookInbox,
    ReceiptOutcome,
    SqliteWikiWebhookInbox,
    WikiOutboxJob,
)
from .wiki_webhooks import AsyncWikiWebhookVerifier, WikiWebhookVerifier

__version__ = "1.1.0"
__all__ = [
    "EnvaiClient",
    "AsyncEnvaiClient",
    "RetryPolicy",
    "RequestOptions",
    "Event",
    "InnerEvent",
    "AttachmentMode",
    "UnknownEvent",
    "TurnResult",
    "parse_event",
    "EventStream",
    "AsyncEventStream",
    "models",
    "errors",
]
from .pii import PIIMode, PIIToolOutput, ToolPIIPolicy
from .postgres_tool_state import PostgresToolState
from .tool_state import MemoryToolState, SQLiteToolState, ToolStateStore
from .tool_verification import AsyncJwksVerifier, JwksVerifier
from .tools import (
    AsyncBackgroundClientToolRunner,
    AsyncClientToolRunner,
    BackgroundClientToolRunner,
    ClientToolRegistry,
    ClientToolRunner,
    ToolContext,
)

__all__ += [
    "BackgroundClientToolRunner",
    "AsyncBackgroundClientToolRunner",
    "ClientToolRegistry",
    "ClientToolRunner",
    "AsyncClientToolRunner",
    "ToolContext",
    "PIIToolOutput",
    "PIIMode",
    "ToolPIIPolicy",
    "PostgresToolState",
    "MemoryToolState",
    "SQLiteToolState",
    "ToolStateStore",
    "JwksVerifier",
    "AsyncJwksVerifier",
]

__all__ += [
    "CompatibilityError",
    "WebhookStoreError",
    "WebhookVerificationError",
    "WikiWebhookVerifier",
    "AsyncWikiWebhookVerifier",
    "SqliteWikiWebhookInbox",
    "PostgresWikiWebhookInbox",
    "ReceiptOutcome",
    "WikiOutboxJob",
]



__all__ += [
    "HumanSessionClient", "AsyncHumanSessionClient",
    "PublicCallbackClient", "AsyncPublicCallbackClient",
    "InternalServiceClient", "AsyncInternalServiceClient",
    "BillingServiceClient", "AsyncBillingServiceClient", "HmacBillingSigner",
]
