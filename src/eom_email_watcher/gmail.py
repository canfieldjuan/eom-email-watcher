from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import os
import socket
import ssl
import sys
import unicodedata
import zlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import Annotated, Any, Literal

import httplib2
import httpx
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2 import _client as google_oauth_client
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict, Field
from requests.certs import where as requests_ca_bundle
from urllib3.exceptions import HTTPError as WireReadError

from . import private_storage
from .config import normalize_address
from .mailbox import (
    INBOX_LOCATION,
    MESSAGE_LOCATIONS,
    SENT_LOCATION,
    FolderObservation,
    MailboxChanges,
    MailboxError,
    MailboxMessageInvalid,
    MailboxMessageOutsideScope,
    MailboxMessageUnavailable,
    MessageContent,
    MessageMetadata,
    StaleMailboxCursor,
    normalize_message_id,
    recipient_addresses,
    reply_ids_from_headers,
    validate_content_scope,
    validate_operation_timeout,
)
from .mime import MAX_STORED_BODY_INPUT_CHARS, StoredBodyInvalid, extract_body, extract_stored_body
from .text import within_utf8_bytes

SCOPES = ("https://www.googleapis.com/auth/gmail.readonly",)
TOKEN_LOCK_TIMEOUT_SECONDS = 30
GMAIL_AUTHORIZATION_TIMEOUT_SECONDS = 300
# Each unique history ID, and each one read again after a later change, requires a
# metadata request before exact sender gating.
MAX_INCREMENTAL_MESSAGE_IDS = 200
MAX_HISTORY_CONTINUATION_BYTES = 4096
MAX_HISTORY_CONTINUATION_OFFSET = 50_000
HISTORY_CONTINUATION_PREFIX = "eom-gmail-history-v2:"
LEGACY_HISTORY_CONTINUATION_PREFIX = "eom-gmail-history-v1:"
MAX_GMAIL_LABEL_CATALOG_BYTES = 1_048_576
MAX_GMAIL_LABEL_CATALOG_WIRE_BYTES = MAX_GMAIL_LABEL_CATALOG_BYTES + 65_536
MAX_GMAIL_LABEL_COUNT = 10_000
MAX_GMAIL_LABEL_ID_BYTES = 512
MAX_GMAIL_LABEL_NAME_BYTES = 1_024
# V1d uses the reviewed V1c source byte budget for the complete raw message.
MAX_LEAD_RAW_BYTES = 2_097_152
_MAX_LEAD_RAW_BASE64 = ((MAX_LEAD_RAW_BYTES + 2) // 3) * 4
_MAX_LEAD_RAW_JSON_BYTES = _MAX_LEAD_RAW_BASE64 + MAX_GMAIL_LABEL_CATALOG_BYTES
_MAX_LEAD_RAW_WIRE_BYTES = _MAX_LEAD_RAW_BASE64 + MAX_GMAIL_LABEL_CATALOG_WIRE_BYTES
# Timed-out captures may leave an OS lookup running. Bound the outstanding work.
_RAW_DNS_SLOTS = BoundedSemaphore(8)
MAX_GMAIL_RECOVERY_PAGE_IDS = 200
MAX_GMAIL_PAGE_TOKEN_BYTES = 8_192
GMAIL_LABELS_URL = "https://gmail.googleapis.com/gmail/v1/users/me/labels"
BUNDLED_GOOGLE_OAUTH_CLIENT = Path("eom_email_watcher_data/google-oauth-client.json")
TRANSIENT_GMAIL_LABEL_403_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded"}
)


class GmailError(MailboxError):
    """Gmail operation failed."""


class GmailAuthorizationRejected(GmailError):
    """Gmail rejected credentials that appeared usable locally."""

    code = "gmail_authorization_rejected"


class GmailLabelCatalogInvalid(GmailError):
    """Gmail returned a label catalog that cannot safely be used."""

    code = "gmail_label_catalog_invalid"


class GmailLabelCatalogUnavailable(GmailError):
    """The complete Gmail label catalog could not be fetched."""

    code = "gmail_label_catalog_unavailable"


class GmailRecoveryPageInvalid(GmailError):
    """Gmail returned a recovery page that cannot safely be persisted."""

    code = "gmail_recovery_page_invalid"


class GmailRecoveryPageTokenInvalid(GmailError):
    """Gmail rejected the stored recovery page token."""

    code = "gmail_recovery_page_token_invalid"


class _GmailResponseReadUnavailable(Exception):
    """A successful response body could not be read to completion."""


class GmailRawMessageInvalid(MailboxMessageInvalid):
    """The selected raw message response cannot be used as source evidence."""

    def __init__(self) -> None:
        super().__init__("gmail_raw_message_invalid", "Invalid Gmail raw message response")


class StaleHistoryCursor(GmailError, StaleMailboxCursor):
    """The saved Gmail history cursor requires bounded durable recovery."""


class MessageUnavailable(GmailError, MailboxMessageUnavailable):
    """A specific message could not be fetched -- e.g. it was deleted or
    expunged after the history event that referenced it. Recoverable: the
    caller should skip this one message, not fail the whole run."""


def _message_fetch_error(exc: HttpError, message_id: str, operation: str) -> GmailError:
    """A missing message resource is terminal across every content fetch path."""
    status = getattr(exc.resp, "status", None)
    if status == 404:
        return MessageUnavailable(f"Gmail message {message_id} unavailable (HTTP 404)")
    return GmailError(f"Gmail {operation} fetch failed (HTTP {status})")


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_non_json_numeric_constant(value: str) -> object:
    raise ValueError(f"non-JSON numeric constant: {value}")


def _classify_refresh_error(error: RefreshError) -> Literal["rejected", "transient"]:
    return "transient" if error.retryable else "rejected"


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _contains_control(value: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in value)


def _bounded_text(
    value: object,
    *,
    maximum_bytes: int,
    field: str,
    error_type: type[GmailError],
) -> str:
    if (
        not isinstance(value, str)
        or not value
        or _contains_control(value)
        or not within_utf8_bytes(value, maximum_bytes)
    ):
        raise error_type(f"{field} is invalid")
    return value


def _history_prefix_digest(message_ids: list[str]) -> str:
    return hashlib.sha256(_canonical_json_bytes(message_ids)).hexdigest()


def _decode_history_cursor(cursor: str) -> tuple[str, int, str | None]:
    if not isinstance(cursor, str) or not cursor:
        raise StaleHistoryCursor("Saved Gmail history cursor is invalid")
    if cursor.startswith(LEGACY_HISTORY_CONTINUATION_PREFIX):
        raise StaleHistoryCursor("Saved Gmail history continuation uses the retired stream")
    if not cursor.startswith(HISTORY_CONTINUATION_PREFIX):
        if not cursor.isdecimal() or not within_utf8_bytes(
            cursor, MAX_HISTORY_CONTINUATION_BYTES
        ):
            raise StaleHistoryCursor("Saved Gmail history cursor is invalid")
        return cursor, 0, None
    if not within_utf8_bytes(cursor, MAX_HISTORY_CONTINUATION_BYTES):
        raise StaleHistoryCursor("Saved Gmail history continuation cursor is invalid")
    encoded = cursor.removeprefix(HISTORY_CONTINUATION_PREFIX)
    try:
        payload = json.loads(encoded, object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise StaleHistoryCursor("Saved Gmail history continuation cursor is invalid") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "prefix_sha256",
        "returned",
        "start_history_id",
    }:
        raise StaleHistoryCursor("Saved Gmail history continuation cursor is invalid")
    start_history_id = payload["start_history_id"]
    offset = payload["returned"]
    digest = payload["prefix_sha256"]
    if (
        not isinstance(start_history_id, str)
        or not start_history_id.isdecimal()
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 0 <= offset <= MAX_HISTORY_CONTINUATION_OFFSET
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
    ):
        raise StaleHistoryCursor("Saved Gmail history continuation cursor is invalid")
    if offset == 0 and digest != _history_prefix_digest([]):
        raise StaleHistoryCursor("Saved Gmail history continuation prefix changed")
    return start_history_id, offset, digest


def _history_continuation_cursor(start_history_id: str, message_ids: list[str]) -> str:
    offset = len(message_ids)
    if offset > MAX_HISTORY_CONTINUATION_OFFSET:
        raise StaleHistoryCursor("Saved Gmail history continuation exceeded replay bounds")
    payload = {
        "prefix_sha256": _history_prefix_digest(message_ids),
        "returned": offset,
        "start_history_id": start_history_id,
    }
    cursor = HISTORY_CONTINUATION_PREFIX + _canonical_json_bytes(payload).decode("utf-8")
    if not within_utf8_bytes(cursor, MAX_HISTORY_CONTINUATION_BYTES):
        raise StaleHistoryCursor("Saved Gmail history continuation exceeded transport bounds")
    return cursor


@dataclass(frozen=True)
class GmailProfile:
    email_address: str
    history_id: str


@dataclass(frozen=True)
class GmailLabel:
    label_id: str
    display_name: str
    label_type: Literal["user", "system"]


@dataclass(frozen=True)
class GmailRawMessage:
    message_id: str
    label_ids: frozenset[str]
    raw: bytes = field(repr=False)


class _LeadRawResponse(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    id: str
    label_ids: list[str] = Field(alias="labelIds")
    raw: Annotated[
        str,
        Field(min_length=2, max_length=_MAX_LEAD_RAW_BASE64, pattern=r"^[A-Za-z0-9_-]+={0,2}$"),
    ]


def decode_gmail_label_catalog(
    body: bytes,
    *,
    content_length: object = None,
) -> tuple[GmailLabel, ...]:
    """Decode one complete bounded Gmail labels response without partial results."""
    string_length_over_cap = (
        isinstance(content_length, str)
        and content_length.strip().isdecimal()
        and int(content_length.strip()) > MAX_GMAIL_LABEL_CATALOG_BYTES
    )
    integer_length_over_cap = (
        isinstance(content_length, int)
        and not isinstance(content_length, bool)
        and content_length > MAX_GMAIL_LABEL_CATALOG_BYTES
    )
    if string_length_over_cap or integer_length_over_cap:
        raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: response is too large")
    if not isinstance(body, bytes) or len(body) > MAX_GMAIL_LABEL_CATALOG_BYTES:
        raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: response is too large")
    try:
        document = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_non_json_numeric_constant,
        )
    except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
        raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: malformed JSON") from exc
    if not isinstance(document, dict) or not isinstance(document.get("labels"), list):
        raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: labels are missing")
    raw_labels = document["labels"]
    if len(raw_labels) > MAX_GMAIL_LABEL_COUNT:
        raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: too many labels")
    labels: list[GmailLabel] = []
    seen_ids: set[str] = set()
    for item in raw_labels:
        if not isinstance(item, dict):
            raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: malformed label")
        label_id = _bounded_text(
            item.get("id"),
            maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
            field="Gmail label ID",
            error_type=GmailLabelCatalogInvalid,
        )
        display_name = _bounded_text(
            item.get("name"),
            maximum_bytes=MAX_GMAIL_LABEL_NAME_BYTES,
            field="Gmail label name",
            error_type=GmailLabelCatalogInvalid,
        )
        label_type = item.get("type")
        if label_type not in ("user", "system"):
            raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: unknown label type")
        if label_id in seen_ids:
            raise GmailLabelCatalogInvalid("gmail_label_catalog_invalid: duplicate label ID")
        seen_ids.add(label_id)
        labels.append(GmailLabel(label_id, display_name, label_type))
    labels.sort(key=lambda label: label.label_id)
    normalized = {
        "labels": [
            {"id": label.label_id, "name": label.display_name, "type": label.label_type}
            for label in labels
        ]
    }
    if len(_canonical_json_bytes(normalized)) > MAX_GMAIL_LABEL_CATALOG_BYTES:
        raise GmailLabelCatalogInvalid(
            "gmail_label_catalog_invalid: normalized response is too large"
        )
    return tuple(labels)


class _GmailBodyBuffer:
    """Bound wire and decoded bytes for both streaming transports."""

    def __init__(self, encoding: str, expected: int | None, body_limit: int, wire_limit: int):
        self.expected = expected
        self.body_limit = body_limit
        self.wire_limit = wire_limit
        self.wire_length = 0
        self.body = bytearray()
        self.decoder = None
        if encoding == "gzip":
            self.decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
        elif encoding == "deflate":
            self.decoder = zlib.decompressobj(zlib.MAX_WBITS)

    def add(self, chunk: bytes) -> bool:
        if not isinstance(chunk, bytes):
            return False
        self.wire_length += len(chunk)
        if self.wire_length > self.wire_limit:
            return False
        remaining = self.body_limit + 1 - len(self.body)
        if self.decoder is None:
            self.body.extend(chunk[:remaining])
        else:
            try:
                self.body.extend(self.decoder.decompress(chunk, remaining))
            except zlib.error:
                return False
            if self.decoder.unused_data or self.decoder.unconsumed_tail:
                return False
        return len(self.body) <= self.body_limit

    def finish(self) -> bytes | None:
        if self.expected is not None and self.wire_length != self.expected:
            return None
        if self.decoder is not None and not self.decoder.eof:
            return None
        return bytes(self.body)


def _gmail_body_buffer(
    headers: object, *, max_body_bytes: int, max_wire_bytes: int,
) -> _GmailBodyBuffer | None:
    if not hasattr(headers, "get"):
        return None
    content_encoding = headers.get("Content-Encoding")
    if content_encoding is None:
        encoding = "identity"
    elif not isinstance(content_encoding, str):
        return None
    else:
        encoding = content_encoding.strip().casefold() or "identity"
    if encoding not in {"identity", "gzip", "deflate"}:
        return None
    content_length = headers.get("Content-Length")
    expected_length: int | None = None
    if content_length is not None:
        if isinstance(content_length, str) and content_length.strip().isdecimal():
            try:
                expected_length = int(content_length.strip())
            except ValueError:
                return None
        elif (
            isinstance(content_length, int)
            and not isinstance(content_length, bool)
            and content_length >= 0
        ):
            expected_length = content_length
        else:
            return None
        if expected_length > max_wire_bytes:
            return None
        if (
            encoding == "identity"
            and expected_length is not None
            and expected_length > max_body_bytes
        ):
            return None
    return _GmailBodyBuffer(encoding, expected_length, max_body_bytes, max_wire_bytes)


def _bounded_gmail_label_response_body(response: object) -> bytes | None:
    buffer = _gmail_body_buffer(
        getattr(response, "headers", {}),
        max_body_bytes=MAX_GMAIL_LABEL_CATALOG_BYTES,
        max_wire_bytes=MAX_GMAIL_LABEL_CATALOG_WIRE_BYTES,
    )
    read = getattr(getattr(response, "raw", None), "read", None)
    if buffer is None or not callable(read):
        return None
    while True:
        remaining = buffer.wire_limit + 1 - buffer.wire_length
        try:
            chunk = read(min(65_536, remaining), decode_content=False)
        except (OSError, RuntimeError, WireReadError) as exc:
            raise _GmailResponseReadUnavailable from exc
        except (TypeError, ValueError):
            return None
        if isinstance(chunk, bytes) and not chunk:
            return buffer.finish()
        if not buffer.add(chunk):
            return None


def _new_gmail_raw_client() -> httpx.AsyncClient:
    bundle = (
        os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or requests_ca_bundle()
    )
    location = {"capath": bundle} if Path(bundle).is_dir() else {"cafile": bundle}
    return httpx.AsyncClient(verify=ssl.create_default_context(**location), timeout=None)


def _gmail_raw_event_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()

    async def getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        slots = _RAW_DNS_SLOTS
        if not slots.acquire(blocking=False):
            raise OSError("Gmail capture DNS is busy")
        resolved = loop.create_future()

        def complete(addresses: list[Any], error: Exception | None) -> None:
            if resolved.done():
                return
            if error is None:
                resolved.set_result(addresses)
            else:
                resolved.set_exception(error)

        def lookup() -> None:
            addresses = []
            error = None
            try:
                addresses = socket.getaddrinfo(*args, **kwargs)
            except Exception as exc:
                error = exc
            finally:
                slots.release()
            # asyncio.run can close the capture loop before the OS resolver returns.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(complete, addresses, error)

        try:
            Thread(target=lookup, name="gmail-raw-dns", daemon=True).start()
        except RuntimeError as exc:
            slots.release()
            raise OSError("Gmail capture DNS could not start") from exc
        return await resolved

    # Only this loop owns these lookups, and its shutdown never joins the resolver.
    loop.getaddrinfo = getaddrinfo
    return loop


@dataclass(frozen=True)
class _GmailAuthResponse:
    status: int
    headers: httpx.Headers
    data: bytes = field(repr=False)


class _GmailRawTransport:
    """One deadline shared by credential transport and the RAW request."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline

    @asynccontextmanager
    async def client(self, timeout: float | None = None) -> AsyncIterator[httpx.AsyncClient]:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        if timeout is not None:
            remaining = min(remaining, timeout)
        async with asyncio.timeout(remaining), _new_gmail_raw_client() as client:
            yield client

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _GmailAuthResponse:
        async def refresh() -> _GmailAuthResponse:
            async with self.client(timeout) as client:
                reply = await client.request(
                    method, url, headers=headers, content=body, follow_redirects=True,
                )
                if reply.status_code != 200:
                    try:
                        data = json.loads(reply.content.decode("utf-8"))
                    except ValueError:
                        data = None
                    # Keep the SDK's classification, but let the caller retry with a
                    # new capture budget instead of entering its synchronous backoff.
                    if google_oauth_client._can_retry(reply.status_code, data):
                        raise RefreshError(
                            "Gmail token endpoint temporarily unavailable", retryable=True,
                        )
                return _GmailAuthResponse(reply.status_code, reply.headers, reply.content)

        return asyncio.run(refresh(), loop_factory=_gmail_raw_event_loop)

    async def read(
        self, uri: str, headers: dict[str, str], remaining_timeout: Callable[[], float],
    ) -> bytes | None:
        async with (
            self.client() as client,
            client.stream("GET", uri, headers=headers, follow_redirects=False) as response,
        ):
            if response.status_code == 401:
                raise GmailAuthorizationRejected("Gmail rejected the configured authorization")
            if response.status_code in {404, 410}:
                raise MessageUnavailable("Gmail raw message is unavailable")
            if response.status_code != 200:
                raise GmailError("Gmail raw message request failed")
            buffer = _gmail_body_buffer(
                response.headers,
                max_body_bytes=_MAX_LEAD_RAW_JSON_BYTES,
                max_wire_bytes=_MAX_LEAD_RAW_WIRE_BYTES,
            )
            if buffer is None:
                return None
            chunks = response.aiter_raw(chunk_size=65_536)
            while True:
                validate_operation_timeout(remaining_timeout())
                chunk = await anext(chunks, None)
                if chunk is None:
                    return buffer.finish()
                if not buffer.add(chunk):
                    return None


def _gmail_error_reasons(body: bytes) -> frozenset[str]:
    try:
        payload = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_non_json_numeric_constant,
        )
    except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError):
        return frozenset()
    if not isinstance(payload, dict):
        return frozenset()
    error = payload.get("error")
    if not isinstance(error, dict):
        return frozenset()
    errors = error.get("errors")
    if not isinstance(errors, list) or not errors:
        return frozenset()
    reasons: set[str] = set()
    for item in errors:
        if not isinstance(item, dict):
            return frozenset()
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason:
            return frozenset()
        reasons.add(reason)
    return frozenset(reasons)


def resolve_gmail_credentials_file(configured_file: Path) -> Path:
    """Prefer an explicit operator file, then a packaged desktop client."""
    if configured_file.is_file():
        return configured_file
    bundle_root = getattr(sys, "_MEIPASS", None)
    if isinstance(bundle_root, str):
        bundled_file = Path(bundle_root) / BUNDLED_GOOGLE_OAUTH_CLIENT
        if bundled_file.is_file():
            return bundled_file
    return configured_file


def gmail_credentials_configured(configured_file: Path) -> bool:
    return resolve_gmail_credentials_file(configured_file).is_file()


# The headers one metadata fetch needs: sender and subject as before, plus the
# recipients and RFC ids of contract D-attribution and D-identity.
GMAIL_METADATA_HEADERS = [
    "From", "To", "Cc", "Subject", "Date", "Message-ID", "In-Reply-To", "References",
]
# Gmail system labels that are admitted folders (contract D-scope).
GMAIL_LOCATION_LABELS = {"INBOX": INBOX_LOCATION, "SENT": SENT_LOCATION}
# Gmail's own labels that neither place a message in an admitted folder nor can be
# selected for admission. Any label not named here may admit a message.
GMAIL_NEVER_ADMITTING_LABELS = frozenset(
    {
        "TRASH",
        "SPAM",
        "UNREAD",
        "STARRED",
        "IMPORTANT",
        "DRAFT",
        "CHAT",
        "CATEGORY_PERSONAL",
        "CATEGORY_SOCIAL",
        "CATEGORY_PROMOTIONS",
        "CATEGORY_UPDATES",
        "CATEGORY_FORUMS",
    }
)


class _HistoryFolderObservations:
    """Fold fields within a record, then records within a drained history range."""

    def __init__(self) -> None:
        self._hints: dict[str, FolderObservation] = {}
        self._whole_in_record: set[str] = set()

    def begin_record(self) -> None:
        self._whole_in_record.clear()

    def add(self, message_id: str, added: object, message: object) -> None:
        added_labels = added.get("labelIds") if isinstance(added, dict) else None
        whole = message.get("labelIds") if isinstance(message, dict) else None
        if isinstance(whole, list):
            self._whole_in_record.add(message_id)
            locations = locations_from_labels(whole)
        elif isinstance(added_labels, list):
            locations = locations_from_labels(added_labels)
        else:
            return
        complete = message_id in self._whole_in_record
        earlier = self._hints.get(message_id)
        if earlier is not None:
            if not complete and not locations:
                return
            locations |= earlier.locations
        self._hints[message_id] = FolderObservation(locations, complete=complete)

    def snapshot(self, *, drained: bool) -> dict[str, FolderObservation]:
        return {
            message_id: FolderObservation(
                observation.locations, complete=drained and observation.complete
            )
            for message_id, observation in self._hints.items()
        }


def _event_could_admit(added: dict[str, Any]) -> bool:
    """Whether a history event may admit a message that an earlier read did not.

    An event that names no added labels, such as a message addition, always may.
    """
    labels = added.get("labelIds")
    if not isinstance(labels, list) or not labels:
        return True
    return any(
        not isinstance(label, str) or label not in GMAIL_NEVER_ADMITTING_LABELS
        for label in labels
    )


def recovery_folder_query(folders: frozenset[str]) -> str:
    """The Gmail search clause for the admitted folders in scope (contract D-ops)."""
    return "(in:inbox OR in:sent)" if SENT_LOCATION in folders else "in:inbox"


def locations_from_labels(label_ids: object) -> frozenset[str]:
    """The admitted folders a Gmail label list names (contract D-scope)."""
    if not isinstance(label_ids, (list, tuple, frozenset, set)):
        return frozenset()
    return frozenset(
        GMAIL_LOCATION_LABELS[label]
        for label in label_ids
        if isinstance(label, str) and label in GMAIL_LOCATION_LABELS
    )


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {
        str(item.get("name", "")).casefold(): str(item.get("value", ""))
        for item in payload.get("headers") or []
        if isinstance(item, dict)
    }


def _received_at(message: dict[str, Any], headers: dict[str, str]) -> str:
    millis = message.get("internalDate")
    if millis:
        try:
            return datetime.fromtimestamp(int(millis) / 1000, tz=UTC).isoformat()
        except (OverflowError, TypeError, ValueError, OSError):
            pass
    try:
        parsed = parsedate_to_datetime(headers.get("date", ""))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (OverflowError, TypeError, ValueError):
        # Keep malformed source time invalid so retention admission rejects it.
        return ""


def _validated_label_ids(
    message: dict[str, Any], *, require_complete: bool = False
) -> frozenset[str]:
    raw_labels = message.get("labelIds")
    if raw_labels is None and not require_complete:
        raw_labels = []
    if not isinstance(raw_labels, list) or len(raw_labels) > MAX_GMAIL_LABEL_COUNT:
        raise MailboxMessageInvalid(
            "gmail_message_invalid",
            "Gmail message metadata contained invalid label IDs",
        )
    try:
        labels = frozenset(
            _bounded_text(
                label,
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="Gmail metadata label ID",
                error_type=GmailError,
            )
            for label in raw_labels
        )
    except GmailError as exc:
        raise MailboxMessageInvalid(
            "gmail_message_invalid",
            "Gmail message metadata contained invalid label IDs",
        ) from exc
    return labels


def _decode_lead_raw_message(
    body: bytes, message_id: str, scope: frozenset[str],
) -> GmailRawMessage:
    try:
        document = _LeadRawResponse.model_validate(json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_non_json_numeric_constant,
        ))
        labels = _validated_label_ids({"labelIds": document.label_ids}, require_complete=True)
    except (ValueError, RecursionError, MailboxMessageInvalid):
        raise GmailRawMessageInvalid from None
    if document.id != message_id:
        raise GmailRawMessageInvalid
    if not (locations_from_labels(labels) & scope):
        raise MailboxMessageOutsideScope("Gmail raw message is outside the selected folders")
    unpadded = document.raw.rstrip("=")
    if len(unpadded) * 3 // 4 > MAX_LEAD_RAW_BYTES:
        raise GmailRawMessageInvalid
    try:
        raw = base64.b64decode(unpadded + "=" * (-len(unpadded) % 4), b"-_", validate=True)
    except binascii.Error:
        raise GmailRawMessageInvalid from None
    canonical = base64.urlsafe_b64encode(raw).decode("ascii")
    if document.raw not in {canonical, canonical.rstrip("=")}:
        raise GmailRawMessageInvalid
    return GmailRawMessage(document.id, labels, raw)


def parse_metadata(message: dict[str, Any]) -> MessageMetadata:
    payload = message.get("payload") or {}
    headers = _headers(payload)
    raw_from = headers.get("from", "")
    from email.utils import parseaddr

    sender_name, _address = parseaddr(raw_from)
    labels = _validated_label_ids(message)
    return MessageMetadata(
        message_id=str(message["id"]),
        thread_id=str(message["threadId"]) if message.get("threadId") else None,
        sender=normalize_address(raw_from),
        sender_name=sender_name.strip() or None,
        subject=headers.get("subject", "(no subject)").strip() or "(no subject)",
        received_at=_received_at(message, headers),
        labels=labels,
        rfc_message_id=normalize_message_id(headers.get("message-id")),
        reply_ids=reply_ids_from_headers(headers.get("in-reply-to"), headers.get("references")),
        to=recipient_addresses(headers.get("to")),
        cc=recipient_addresses(headers.get("cc")),
        locations=locations_from_labels(labels),
    )


def _decode_attachment_data(value: object) -> bytes:
    if not isinstance(value, str):
        raise GmailError("Gmail attachment response did not contain data")
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GmailError("Gmail attachment response contained invalid data") from exc


def _find_part(payload: dict[str, Any], part_id: str) -> dict[str, Any] | None:
    candidate = payload.get("partId")
    if isinstance(candidate, str) and candidate.strip() == part_id:
        return payload
    for child in payload.get("parts") or []:
        if isinstance(child, dict):
            found = _find_part(child, part_id)
            if found is not None:
                return found
    return None


class GmailGateway:
    def __init__(
        self,
        service: Any,
        mailbox_identity_key: str | None = None,
        credentials: Credentials | None = None,
    ):
        self.service = service
        self._mailbox_identity_key = mailbox_identity_key
        self._credentials = credentials

    def _execute_request(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        budget = getattr(self, "_reconcile_budget", None)
        if budget is not None:
            remaining = budget.before_call()
            timeout_seconds = (
                min(timeout_seconds, remaining) if timeout_seconds is not None else remaining
            )
        try:
            if timeout_seconds is None:
                return request.execute()
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds)
                or timeout_seconds <= 0
            ):
                raise ValueError("Gmail request timeout must be a positive finite number")
            if self._credentials is None:
                return request.execute()
            transport = AuthorizedHttp(
                self._credentials,
                http=httplib2.Http(timeout=float(timeout_seconds)),
            )
            return request.execute(http=transport)
        except (OSError, httplib2.HttpLib2Error) as exc:
            if budget is not None:
                raise GmailError("Gmail reconcile transport failed") from exc
            raise
        except RefreshError as exc:
            if _classify_refresh_error(exc) == "rejected":
                raise GmailAuthorizationRejected(
                    "Gmail rejected the configured authorization"
                ) from exc
            raise GmailError("Gmail authorization refresh failed; retry") from exc

    @staticmethod
    def _credential_identity(credentials: Credentials) -> str:
        refresh_token = credentials.refresh_token
        if not isinstance(refresh_token, str) or not refresh_token:
            raise GmailAuthorizationRejected(
                "Gmail authorization does not contain a durable refresh token"
            )
        value = "\0".join(("gmail-credential-v1", refresh_token)).encode("utf-8")
        return hashlib.sha256(value).hexdigest()

    def mailbox_identity_key(self) -> str:
        if self._mailbox_identity_key is None:
            raise GmailAuthorizationRejected("Gmail mailbox identity is unavailable")
        return self._mailbox_identity_key

    def set_operation_timeout(self, timeout_seconds: float) -> None:
        timeout = validate_operation_timeout(timeout_seconds)
        authorized_http = getattr(self.service, "_http", None)
        transport = getattr(authorized_http, "http", authorized_http)
        if transport is None or not hasattr(transport, "timeout"):
            raise GmailError("Gmail transport timeout cannot be configured")
        transport.timeout = timeout

    def mailbox_address(self) -> str:
        return self.profile().email_address

    @classmethod
    def from_token(
        cls,
        credentials_file: Path,
        token_file: Path,
        remaining_timeout: Callable[[], float] | None = None,
    ) -> GmailGateway:
        private_storage.prepare_file(token_file)
        operation_timeout = (
            validate_operation_timeout(remaining_timeout())
            if remaining_timeout is not None
            else None
        )
        token_lock_timeout = (
            min(float(TOKEN_LOCK_TIMEOUT_SECONDS), operation_timeout)
            if operation_timeout is not None
            else TOKEN_LOCK_TIMEOUT_SECONDS
        )
        resolved_credentials_file = resolve_gmail_credentials_file(credentials_file)
        if not resolved_credentials_file.is_file():
            raise GmailError(
                f"OAuth desktop credentials not found: {credentials_file}. "
                "Download them from Google Cloud Console after enabling Gmail API."
            )
        token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            with FileLock(f"{token_file}.lock", timeout=token_lock_timeout):
                credentials: Credentials | None = None
                if token_file.exists():
                    try:
                        credentials = Credentials.from_authorized_user_file(str(token_file), SCOPES)
                    except (ValueError, json.JSONDecodeError) as exc:
                        raise GmailAuthorizationRejected(
                            f"Invalid OAuth token file: {token_file}"
                        ) from exc
                if credentials and credentials.expired and credentials.refresh_token:
                    try:
                        refresh_request = Request()
                        if remaining_timeout is not None:
                            refresh_timeout = validate_operation_timeout(remaining_timeout())
                            unbounded_request = refresh_request

                            def refresh_request(*args: Any, **kwargs: Any) -> Any:
                                try:
                                    requested_timeout = validate_operation_timeout(
                                        kwargs.get("timeout")
                                    )
                                except ValueError:
                                    requested_timeout = refresh_timeout
                                kwargs["timeout"] = min(
                                    requested_timeout,
                                    refresh_timeout,
                                )
                                return unbounded_request(*args, **kwargs)

                        credentials.refresh(refresh_request)
                    except RefreshError as exc:
                        if _classify_refresh_error(exc) == "transient":
                            raise GmailError("Gmail authorization refresh failed; retry") from exc
                        raise GmailAuthorizationRejected(
                            "Gmail rejected the configured authorization"
                        ) from exc
                    private_storage.write_text(token_file, credentials.to_json())
                if not credentials or not credentials.valid:
                    raise GmailAuthorizationRejected(
                        "Gmail is not authorized. Run: eom-mail-watch setup"
                    )
        except FileLockTimeout as exc:
            raise GmailError("Gmail token is busy; retry the operation") from exc
        assert credentials is not None
        identity_key = cls._credential_identity(credentials)
        gateway = cls(
            build("gmail", "v1", credentials=credentials, cache_discovery=False),
            identity_key,
            credentials,
        )
        if remaining_timeout is not None:
            gateway.set_operation_timeout(
                validate_operation_timeout(remaining_timeout())
            )
        return gateway

    @classmethod
    def authorize(cls, credentials_file: Path, token_file: Path) -> GmailGateway:
        gateway, _authorization_changed = cls.authorize_with_status(credentials_file, token_file)
        return gateway

    @classmethod
    def authorize_with_status(
        cls,
        credentials_file: Path,
        token_file: Path,
        *,
        force_reauthorize: bool = False,
    ) -> tuple[GmailGateway, bool]:
        private_storage.prepare_file(token_file)
        resolved_credentials_file = resolve_gmail_credentials_file(credentials_file)
        if not resolved_credentials_file.is_file():
            raise GmailError(
                f"OAuth desktop credentials not found: {credentials_file}. "
                "Enable Gmail API and place the downloaded JSON at that path."
            )
        token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            with FileLock(f"{token_file}.lock", timeout=TOKEN_LOCK_TIMEOUT_SECONDS):
                credentials: Credentials | None = None
                if token_file.exists() and not force_reauthorize:
                    try:
                        credentials = Credentials.from_authorized_user_file(str(token_file), SCOPES)
                    except (ValueError, json.JSONDecodeError):
                        credentials = None
                    if credentials and credentials.expired and credentials.refresh_token:
                        try:
                            credentials.refresh(Request())
                        except RefreshError:
                            credentials = None
                        else:
                            private_storage.write_text(token_file, credentials.to_json())
                authorization_changed = not credentials or not credentials.valid
                if authorization_changed:
                    flow = InstalledAppFlow.from_client_secrets_file(
                        str(resolved_credentials_file), SCOPES
                    )
                    try:
                        credentials = flow.run_local_server(
                            host="127.0.0.1",
                            port=0,
                            authorization_prompt_message=None,
                            open_browser=True,
                            prompt="consent",
                            timeout_seconds=GMAIL_AUTHORIZATION_TIMEOUT_SECONDS,
                        )
                    except WSGITimeoutError as exc:
                        raise GmailError("Gmail authorization timed out; retry setup") from exc
                    private_storage.write_text(token_file, credentials.to_json())
        except FileLockTimeout as exc:
            raise GmailError("Gmail token is busy; retry setup") from exc
        assert credentials is not None
        identity_key = cls._credential_identity(credentials)
        return (
            cls(
                build("gmail", "v1", credentials=credentials, cache_discovery=False),
                identity_key,
                credentials,
            ),
            authorization_changed,
        )

    def profile(self) -> GmailProfile:
        try:
            result = self.service.users().getProfile(userId="me").execute()
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 401:
                raise GmailAuthorizationRejected(
                    "Gmail rejected the configured authorization"
                ) from exc
            raise GmailError(f"Gmail profile request failed (HTTP {exc.resp.status})") from exc
        email_address = normalize_address(str(result.get("emailAddress", "")))
        local, separator, domain = email_address.rpartition("@")
        if (
            separator != "@"
            or not local
            or not domain
            or "@" in local
            or any(
                character.isspace() or not character.isprintable() for character in email_address
            )
        ):
            raise GmailError("Gmail profile response did not contain an email address")
        history_id = str(result.get("historyId", "")).strip()
        if (
            not history_id.isdecimal()
            or not within_utf8_bytes(history_id, MAX_HISTORY_CONTINUATION_BYTES)
        ):
            raise GmailError("Gmail profile response did not contain a history cursor")
        return GmailProfile(email_address=email_address, history_id=history_id)

    def profile_history_id(self) -> str:
        return self.profile().history_id

    def initial_cursor(self) -> str:
        return self.profile_history_id()

    def label_catalog(self) -> tuple[GmailLabel, ...]:
        if self._credentials is None:
            raise GmailLabelCatalogUnavailable(
                "gmail_label_catalog_unavailable: authenticated transport is unavailable"
            )
        try:
            with AuthorizedSession(self._credentials) as session:
                response = session.get(GMAIL_LABELS_URL, stream=True, timeout=120)
                if response.status_code == 401:
                    raise GmailAuthorizationRejected(
                        "Gmail rejected the configured authorization"
                    )
                if response.status_code == 403:
                    try:
                        body = _bounded_gmail_label_response_body(response)
                    except Exception as exc:
                        raise GmailAuthorizationRejected(
                            "Gmail rejected the configured authorization"
                        ) from exc
                    reasons = _gmail_error_reasons(body) if body is not None else frozenset()
                    if reasons and reasons <= TRANSIENT_GMAIL_LABEL_403_REASONS:
                        raise GmailLabelCatalogUnavailable(
                            "gmail_label_catalog_unavailable: Gmail labels request was throttled"
                        )
                    raise GmailAuthorizationRejected(
                        "Gmail rejected the configured authorization"
                    )
                if response.status_code >= 300:
                    raise GmailLabelCatalogUnavailable(
                        "gmail_label_catalog_unavailable: "
                        f"Gmail labels request failed (HTTP {response.status_code})"
                    )
                body = _bounded_gmail_label_response_body(response)
                if body is None:
                    raise GmailLabelCatalogInvalid(
                        "gmail_label_catalog_invalid: response is too large"
                    )
                return decode_gmail_label_catalog(body)
        except (GmailAuthorizationRejected, GmailLabelCatalogInvalid):
            raise
        except GmailLabelCatalogUnavailable:
            raise
        except RefreshError as exc:
            if _classify_refresh_error(exc) == "rejected":
                raise GmailAuthorizationRejected(
                    "Gmail rejected the configured authorization"
                ) from exc
            raise GmailLabelCatalogUnavailable(
                "gmail_label_catalog_unavailable: Gmail authorization refresh failed"
            ) from exc
        except Exception as exc:
            raise GmailLabelCatalogUnavailable(
                "gmail_label_catalog_unavailable: Gmail labels request failed"
            ) from exc

    def history_message_ids(self, start_history_id: str) -> tuple[list[str], str]:
        changes = self._history_changes(start_history_id)
        return list(changes.message_ids), changes.cursor

    def _history_changes(self, start_history_id: str) -> MailboxChanges:
        """The changed ids, the newest cursor, and each record's admitted folders.

        A history record says which folders a message was added to, so a known
        id's change travels with it and needs no fetch (plan step 6). The
        observations may name ids outside the returned batch: those of the prefix
        a continuation replays, whose later events would otherwise be lost.

        A prefix id is named for another read only when an event after the prefix
        could admit it. Those reads and the new ids share one limit
        (plans/PR-Gmail-Backlog-Replay.md B1, B2).
        """
        request_start_history_id, skip_unique_ids, expected_prefix_digest = (
            _decode_history_cursor(start_history_id)
        )
        ids: list[str] = []
        hints = _HistoryFolderObservations()
        seen_ids: set[str] = set()
        ordered_unique_ids: list[str] = []
        prefix_ids: frozenset[str] = frozenset()
        revisit_ids: dict[str, None] = {}

        def bounded_batch() -> MailboxChanges:
            if not ids:
                # The cursor counts returned ids, so it cannot record this progress.
                raise StaleHistoryCursor(
                    "Saved Gmail history continuation has too many later changes"
                )
            prefix = ordered_unique_ids[: skip_unique_ids + len(ids)]
            return MailboxChanges(
                tuple(ids),
                _history_continuation_cursor(request_start_history_id, prefix),
                hints.snapshot(drained=False),
                drained=False,
                revisit_ids=tuple(revisit_ids),
            )

        page_token: str | None = None
        newest = request_start_history_id
        prefix_verified = skip_unique_ids == 0
        try:
            while True:
                request = (
                    self.service.users()
                    .history()
                    .list(
                        userId="me",
                        startHistoryId=request_start_history_id,
                        historyTypes=["messageAdded", "labelAdded"],
                        pageToken=page_token,
                        maxResults=500,
                    )
                )
                response = request.execute()
                if not isinstance(response, dict):
                    raise GmailError("Gmail history response is invalid")
                candidate_newest = response.get("historyId", newest)
                if not isinstance(candidate_newest, str) or not candidate_newest.isdecimal():
                    raise GmailError("Gmail history response contained an invalid cursor")
                newest = candidate_newest
                events = response.get("history", [])
                if not isinstance(events, list):
                    raise GmailError("Gmail history response is invalid")
                for event in events:
                    if not isinstance(event, dict):
                        raise GmailError("Gmail history response is invalid")
                    hints.begin_record()
                    for event_field in ("messagesAdded", "labelsAdded"):
                        additions = event.get(event_field, [])
                        if not isinstance(additions, list):
                            raise GmailError("Gmail history response is invalid")
                        for added in additions:
                            message = added.get("message") if isinstance(added, dict) else None
                            message_id = _bounded_text(
                                message.get("id") if isinstance(message, dict) else None,
                                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                                field="Gmail history message ID",
                                error_type=GmailError,
                            )
                            hints.add(message_id, added, message)
                            if message_id in seen_ids:
                                if (
                                    message_id in prefix_ids
                                    and message_id not in revisit_ids
                                    and _event_could_admit(added)
                                ):
                                    if len(ids) + len(revisit_ids) == MAX_INCREMENTAL_MESSAGE_IDS:
                                        return bounded_batch()
                                    revisit_ids[message_id] = None
                                continue
                            seen_ids.add(message_id)
                            ordered_unique_ids.append(message_id)
                            unique_ids_seen = len(ordered_unique_ids)
                            if unique_ids_seen > MAX_HISTORY_CONTINUATION_OFFSET:
                                raise StaleHistoryCursor(
                                    "Saved Gmail history continuation exceeded replay bounds"
                                )
                            if unique_ids_seen == skip_unique_ids:
                                actual_prefix_digest = _history_prefix_digest(ordered_unique_ids)
                                if actual_prefix_digest != expected_prefix_digest:
                                    raise StaleHistoryCursor(
                                        "Saved Gmail history continuation prefix changed"
                                    )
                                prefix_verified = True
                                prefix_ids = frozenset(ordered_unique_ids)
                                continue
                            if unique_ids_seen < skip_unique_ids:
                                continue
                            if len(ids) + len(revisit_ids) == MAX_INCREMENTAL_MESSAGE_IDS:
                                return bounded_batch()
                            ids.append(message_id)
                page_token = response.get("nextPageToken")
                if page_token is not None:
                    page_token = _bounded_text(
                        page_token,
                        maximum_bytes=MAX_GMAIL_PAGE_TOKEN_BYTES,
                        field="Gmail history page token",
                        error_type=GmailError,
                    )
                if not page_token:
                    break
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 404:
                raise StaleHistoryCursor(
                    "Saved Gmail history cursor is no longer available"
                ) from exc
            raise GmailError(f"Gmail history request failed (HTTP {exc.resp.status})") from exc
        if not prefix_verified:
            raise StaleHistoryCursor("Saved Gmail history continuation cursor cannot be resumed")
        # Every id whose record this call saw keeps its observation, the replayed
        # prefix included: a later event for an id returned in an earlier batch
        # arrives here only, so it travels as an observation outside the batch.
        return MailboxChanges(
            tuple(ids), newest, hints.snapshot(drained=True), revisit_ids=tuple(revisit_ids)
        )

    def changes_since(self, cursor: str) -> MailboxChanges:
        return self._history_changes(cursor)

    def metadata(
        self,
        message_id: str,
        *,
        timeout_seconds: float | None = None,
    ) -> MessageMetadata:
        try:
            request = (
                self.service.users()
                .messages()
                .get(
                    userId="me",
                    id=message_id,
                    format="metadata",
                    metadataHeaders=GMAIL_METADATA_HEADERS,
                )
            )
            message = self._execute_request(request, timeout_seconds=timeout_seconds)
        except HttpError as exc:
            raise _message_fetch_error(exc, message_id, "metadata") from exc
        except (TimeoutError, OSError, httplib2.HttpLib2Error) as exc:
            raise GmailError("Gmail metadata fetch timed out or failed") from exc
        return parse_metadata(message)

    def _full_message(self, message_id: str) -> dict[str, Any]:
        try:
            request = (
                self.service.users()
                .messages()
                .get(userId="me", id=message_id, format="full")
            )
            message = self._execute_request(request)
        except HttpError as exc:
            raise _message_fetch_error(exc, message_id, "body") from exc
        return message

    def full_payload(self, message_id: str) -> dict[str, Any]:
        return self._full_message(message_id).get("payload") or {}

    def lead_raw_message(
        self,
        message_id: str,
        *,
        mailbox_identity_key: str,
        scope: frozenset[str],
        remaining_timeout: Callable[[], float],
    ) -> GmailRawMessage:
        """Fetch exact transient bytes for a prepared V1d capture on this account."""
        scope = validate_content_scope(scope)
        if not scope or mailbox_identity_key != self.mailbox_identity_key():
            raise MailboxMessageOutsideScope("Gmail raw message is outside the selected mailbox")
        if self._credentials is None:
            raise GmailAuthorizationRejected("Gmail raw message transport is unavailable")
        request = self.service.users().messages().get(
            userId="me", id=message_id, format="raw", fields="id,labelIds,raw",
        )
        deadline = monotonic() + validate_operation_timeout(remaining_timeout())
        transport = _GmailRawTransport(deadline)
        headers = {"accept-encoding": "gzip, deflate, identity"}
        try:
            self._credentials.before_request(transport, "GET", request.uri, headers)
            body = asyncio.run(
                transport.read(request.uri, headers, remaining_timeout),
                loop_factory=_gmail_raw_event_loop,
            )
        except RefreshError as exc:
            if _classify_refresh_error(exc) == "rejected":
                raise GmailAuthorizationRejected(
                    "Gmail rejected the configured authorization"
                ) from None
            raise GmailError("Gmail authorization refresh failed; retry") from None
        except (OSError, TransportError, httpx.HTTPError):
            raise GmailError("Gmail raw message fetch timed out or failed") from None
        if body is None:
            raise GmailRawMessageInvalid
        result = _decode_lead_raw_message(body, message_id, scope)
        validate_operation_timeout(remaining_timeout())
        return result

    def _scoped_full_message(self, message_id: str, scope: frozenset[str]):
        scope = validate_content_scope(scope)
        message = self._full_message(message_id)
        try:
            labels = _validated_label_ids(message, require_complete=True)
        except MailboxMessageInvalid as exc:
            raise MessageUnavailable("Gmail body response has invalid folder evidence") from exc
        if not (locations_from_labels(labels) & scope):
            raise MailboxMessageOutsideScope(
                f"Gmail message {message_id} is outside the active folder scope"
            )
        return message

    def stored_body(self, message_id: str, *, scope: frozenset[str]) -> tuple[str, int]:
        message = self._scoped_full_message(message_id, scope)

        def load_text(part):
            body = part["body"]
            request = (
                self.service.users()
                .messages()
                .attachments()
                .get(userId="me", messageId=message_id, id=body["attachmentId"])
            )
            try:
                response = self._execute_request(request)
            except HttpError as exc:
                raise _message_fetch_error(exc, message_id, "text part") from exc
            data = response.get("data")
            if not isinstance(data, str):
                raise StoredBodyInvalid("Gmail text part response contained invalid data")
            if len(data) > (MAX_STORED_BODY_INPUT_CHARS + 2) // 3 * 4:
                raise StoredBodyInvalid("Gmail text part exceeds the safe input limit")
            return data

        try:
            return extract_stored_body(message.get("payload"), load_text=load_text)
        except StoredBodyInvalid as exc:
            raise MailboxMessageInvalid("gmail_body_invalid", str(exc)) from exc

    def content(
        self, message_id: str, body_char_limit: int, *, scope: frozenset[str]
    ) -> MessageContent:
        message = self._scoped_full_message(message_id, scope)
        body, attachment_names, attachments, body_source_chars = extract_body(
            message.get("payload") or {}, body_char_limit
        )
        return MessageContent(body, attachment_names, attachments, body_source_chars)

    def attachment_bytes(self, message_id: str, part_id: str, attachment_id: str | None) -> bytes:
        if attachment_id:
            try:
                response = (
                    self.service.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=message_id, id=attachment_id)
                    .execute()
                )
            except HttpError as exc:
                raise _message_fetch_error(exc, message_id, "attachment") from exc
            return _decode_attachment_data(response.get("data"))

        part = _find_part(self.full_payload(message_id), part_id)
        if part is None:
            raise MessageUnavailable("Gmail attachment part is no longer available")
        body = part.get("body") or {}
        if not isinstance(body, dict):
            raise GmailError("Gmail attachment part contained an invalid body")
        inline_data = body.get("data")
        if isinstance(inline_data, str):
            return _decode_attachment_data(inline_data)
        current_attachment_id = body.get("attachmentId")
        if isinstance(current_attachment_id, str) and current_attachment_id.strip():
            return self.attachment_bytes(message_id, part_id, current_attachment_id.strip())
        raise GmailError("Gmail attachment part did not contain retrievable data")

    def search_since(self, addresses: frozenset[str], since: datetime) -> list[str]:
        sender_terms = " ".join(f"from:{address}" for address in sorted(addresses))
        folders = recovery_folder_query(self.query_folders)
        query = f"{folders} {{{sender_terms}}} after:{int(since.timestamp())}"
        ids: list[str] = []
        page_token: str | None = None
        while True:
            try:
                response = (
                    self.service.users()
                    .messages()
                    .list(userId="me", q=query, pageToken=page_token, maxResults=500)
                    .execute()
                )
            except HttpError as exc:
                raise GmailError(f"Gmail recovery search failed (HTTP {exc.resp.status})") from exc
            ids.extend(str(item["id"]) for item in response.get("messages") or [])
            page_token = response.get("nextPageToken")
            if not page_token:
                return list(dict.fromkeys(ids))

    # The folders a check has in scope (contract D-ops); set once per check by the
    # watcher, so no query reads the Sent scope while it is gated off.
    query_folders: frozenset[str] = MESSAGE_LOCATIONS

    def scope_folders(self, folders: frozenset[str]) -> None:
        self.query_folders = folders

    reconcile_transport_budget = True

    def reconcile_preflight(self, message_id, *, start, cutoff):
        """Read no headers until the exact date and current folders are admitted."""
        try:
            request = self.service.users().messages().get(
                userId="me", id=message_id, format="minimal", fields="id,internalDate,labelIds"
            )
            message = self._execute_request(request)
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 404:
                raise MessageUnavailable("Gmail reconcile candidate disappeared") from exc
            raise GmailError("Gmail reconcile preflight failed") from exc
        if not isinstance(message, dict) or message.get("id") != message_id:
            raise MailboxMessageInvalid("invalid_message_id", "Gmail reconcile identity is invalid")
        received = _received_at(message, {})
        if not received:
            raise MailboxMessageInvalid("invalid_received_at", "Gmail reconcile date is invalid")
        return (
            cutoff <= datetime.fromisoformat(received) < start
            and bool(locations_from_labels(_validated_label_ids(message)) & self.query_folders)
        )

    def reconcile_page(self, unit, *, start, cutoff):
        from .reconcile import ReconcileItem, ReconcilePage, ReconcileTokenInvalid

        since = datetime.fromisoformat(unit["since"]) if unit.get("since") else cutoff
        query = (f"{recovery_folder_query(self.query_folders)} "
                 f"after:{int(since.timestamp()) - 1} before:{math.ceil(start.timestamp())}")
        addresses = unit.get("addresses")
        if addresses:
            terms = [
                f"{kind}:{json.dumps(address, ensure_ascii=False)}"
                for address in addresses
                for kind in ("from", "to", "cc")
            ]
            query += " (" + " OR ".join(terms) + ")"
        token = unit.get("token")
        if token is not None:
            _bounded_text(
                token,
                maximum_bytes=MAX_GMAIL_PAGE_TOKEN_BYTES,
                field="reconcile token",
                error_type=GmailError,
            )
        try:
            request = (
                self.service.users()
                .messages()
                .list(userId="me", q=query, pageToken=token, maxResults=200)
            )
            response = self._execute_request(request)
        except HttpError as exc:
            if token is not None and getattr(exc.resp, "status", None) == 400:
                raise ReconcileTokenInvalid("Gmail rejected reconcile page token") from exc
            raise GmailError("Gmail reconcile listing failed") from exc
        except (OSError, TimeoutError, httplib2.HttpLib2Error) as exc:
            raise GmailError("Gmail reconcile transport failed") from exc
        if (
            not isinstance(response, dict)
            or not isinstance(response.get("messages", []), list)
            or len(response.get("messages", [])) > 200
        ):
            raise GmailError("Invalid Gmail reconcile page")
        items = []
        for value in response.get("messages", []):
            source = _bounded_text(
                value.get("id") if isinstance(value, dict) else None,
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="reconcile message id",
                error_type=GmailError,
            )
            native = value.get("threadId")
            if native is not None:
                native = _bounded_text(
                    native,
                    maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                    field="reconcile thread id",
                    error_type=GmailError,
                )
            items.append(ReconcileItem(source, native))
        token = response.get("nextPageToken")
        if token is not None:
            token = _bounded_text(
                token,
                maximum_bytes=MAX_GMAIL_PAGE_TOKEN_BYTES,
                field="reconcile next token",
                error_type=GmailError,
            )
        return ReconcilePage(tuple(items), token)

    def recovery_page(
        self,
        page_token: str | None,
        after_exclusive_epoch: int,
        before_exclusive_epoch: int,
        max_results: int = MAX_GMAIL_RECOVERY_PAGE_IDS,
        *,
        timeout_seconds: float | None = None,
    ) -> tuple[tuple[str, ...], str | None]:
        if (
            isinstance(after_exclusive_epoch, bool)
            or not isinstance(after_exclusive_epoch, int)
            or after_exclusive_epoch < 0
            or isinstance(before_exclusive_epoch, bool)
            or not isinstance(before_exclusive_epoch, int)
            or before_exclusive_epoch <= after_exclusive_epoch
            or isinstance(max_results, bool)
            or max_results != MAX_GMAIL_RECOVERY_PAGE_IDS
        ):
            raise GmailRecoveryPageInvalid("gmail_recovery_page_invalid: invalid request bounds")
        if page_token is not None:
            _bounded_text(
                page_token,
                maximum_bytes=MAX_GMAIL_PAGE_TOKEN_BYTES,
                field="Gmail recovery page token",
                error_type=GmailRecoveryPageInvalid,
            )
        query = (
            f"{recovery_folder_query(self.query_folders)} after:{after_exclusive_epoch} "
            f"before:{before_exclusive_epoch}"
        )
        try:
            request = (
                self.service.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    pageToken=page_token,
                    maxResults=MAX_GMAIL_RECOVERY_PAGE_IDS,
                )
            )
            response = self._execute_request(request, timeout_seconds=timeout_seconds)
        except HttpError as exc:
            if page_token is not None and getattr(exc.resp, "status", None) == 400:
                raise GmailRecoveryPageTokenInvalid(
                    "gmail_recovery_page_token_invalid: Gmail rejected the page token"
                ) from exc
            raise GmailError(
                f"Gmail recovery search failed (HTTP {exc.resp.status})"
            ) from exc
        except (TimeoutError, OSError, httplib2.HttpLib2Error) as exc:
            raise GmailError("Gmail recovery search timed out or failed") from exc
        if not isinstance(response, dict):
            raise GmailRecoveryPageInvalid("gmail_recovery_page_invalid: malformed response")
        messages = response.get("messages", [])
        if not isinstance(messages, list) or len(messages) > MAX_GMAIL_RECOVERY_PAGE_IDS:
            raise GmailRecoveryPageInvalid("gmail_recovery_page_invalid: malformed response")
        ids: list[str] = []
        seen_ids: set[str] = set()
        for item in messages:
            message_id = _bounded_text(
                item.get("id") if isinstance(item, dict) else None,
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="Gmail recovery message ID",
                error_type=GmailRecoveryPageInvalid,
            )
            if message_id in seen_ids:
                raise GmailRecoveryPageInvalid(
                    "gmail_recovery_page_invalid: duplicate message ID"
                )
            seen_ids.add(message_id)
            ids.append(message_id)
        next_page_token = response.get("nextPageToken")
        if next_page_token is not None:
            next_page_token = _bounded_text(
                next_page_token,
                maximum_bytes=MAX_GMAIL_PAGE_TOKEN_BYTES,
                field="Gmail recovery next page token",
                error_type=GmailRecoveryPageInvalid,
            )
        return tuple(ids), next_page_token

    def recover_since(self, addresses: frozenset[str], since: datetime) -> MailboxChanges:
        recovery_cursor = self.initial_cursor()
        return MailboxChanges(tuple(self.search_since(addresses, since)), recovery_cursor)
