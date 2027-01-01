from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from email._header_value_parser import get_address_list
from email.utils import getaddresses
from typing import Protocol

from .mime import AttachmentDescriptor
from .text import within_utf8_bytes

DEFAULT_MAIL_PROVIDER = "gmail"
DEFAULT_MAIL_ACCOUNT_ID = "gmail-default"
# RFC 5322 line limit; longer message ids are malformed and dropped.
MAX_MESSAGE_ID_CHARS = 998
MAX_IDS_PER_REPLY_HEADER = 64
_BRACKETED_ID_RE = re.compile(r"<([^<>\s]+)>")


class MailboxError(RuntimeError):
    """A mailbox provider operation failed."""


class StaleMailboxCursor(MailboxError):
    """The provider can no longer continue from a saved change cursor."""


class MailboxMessageUnavailable(MailboxError):
    """A source message disappeared after it was discovered."""


class MailboxMessageOutsideScope(MailboxMessageUnavailable):
    """The source exists, but its response is outside admitted folders."""


class MailboxMessageInvalid(MailboxError):
    """A source message cannot be processed and must not retry forever."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class MailboxAccountUnavailable(MailboxError):
    """The selected local mailbox account cannot currently be opened."""


@dataclass(frozen=True)
class MailboxSession:
    provider: str
    account_id: str
    gateway: MailboxGateway
    identity_key: str | None = None


@dataclass(frozen=True)
class FolderObservation:
    """What a change record says about a message's admitted folders (D-identity).

    locations are the folders the record puts the message in. complete says the
    record carried the message's whole folder set (a Gmail record with the
    message's labels, a Microsoft delta's one folder), as opposed to the labels
    an addition added; only a whole set can stamp a source as fully observed.
    """

    locations: frozenset[str]
    complete: bool


@dataclass(frozen=True)
class MailboxChanges:
    message_ids: tuple[str, ...]
    cursor: str
    # Per id, what the change record says about its folders. An id absent here
    # came with no folder information.
    locations: Mapping[str, FolderObservation] = field(default_factory=dict)
    # A bounded poll can leave later events unread; it cannot authorize retention.
    drained: bool = True
    # Ids an earlier batch returned whose later change could admit them now. They
    # share the batch's limit; any other id outside the batch is never fetched.
    revisit_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MessageMetadata:
    message_id: str
    thread_id: str | None
    sender: str
    sender_name: str | None
    subject: str
    received_at: str
    labels: frozenset[str]
    # RFC 5322 identity for thread keys (contract D-identity); providers that
    # supply their own thread id leave these empty.
    rfc_message_id: str | None = None
    reply_ids: tuple[str, ...] = ()
    # Recipients in stored header order, and the admitted folders this copy is
    # in (contract D-scope, D-attribution). Providers fill them from M2 on.
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    locations: frozenset[str] = frozenset()


# The admitted folders (contract D-scope), as locations are recorded.
INBOX_LOCATION = "inbox"
SENT_LOCATION = "sent"
def read_through_sources[T](
    provider_message_ids: Sequence[str], read: Callable[[str], T]
) -> tuple[str, T]:
    """Read a logical message through any of its source identities (contract D-identity).

    A copy that is gone is not the message being gone: the next recorded source is
    tried, and only when every copy is unavailable does the message count as such.
    Returns the source that served the read with the result, since what it lists
    (an attachment id) belongs to that copy.
    """
    last: MailboxMessageUnavailable | None = None
    for provider_message_id in provider_message_ids:
        try:
            return provider_message_id, read(provider_message_id)
        except MailboxMessageUnavailable as exc:
            last = exc
    if last is None:
        raise MailboxMessageUnavailable("The message has no source to read")
    raise last


def folder_scope_key(folders: frozenset[str]) -> str:
    """One text key for a set of folders in scope, for queries whose pages belong to it."""
    return "+".join(sorted(folders))


FULL_FOLDER_SCOPE = "inbox+sent"  # folder_scope_key of every admitted folder
MESSAGE_LOCATIONS = frozenset({INBOX_LOCATION, SENT_LOCATION})
# An account's Sent scope (contract D-scope), as health reports it.
SENT_SCOPE_AVAILABLE = "available"
SENT_SCOPE_UNAVAILABLE = "unavailable"
SENT_SCOPE_NOT_POLLED = "not_polled"
MAX_RECIPIENT_ADDRESS_BYTES = 512


def recipient_addresses(value: object) -> tuple[str, ...]:
    """Return the distinct casefolded addresses of a To or Cc header, in header order.

    Malformed or oversized entries are dropped; the rest match normalize_address.
    """
    if not isinstance(value, str) or not value.strip():
        return ()
    found: list[str] = []
    for _name, address in getaddresses([value]):
        candidate = address.strip().casefold()
        if (
            "@" in candidate
            and not any(c.isspace() for c in candidate)
            and within_utf8_bytes(candidate, MAX_RECIPIENT_ADDRESS_BYTES)
        ):
            found.append(candidate)
    return tuple(dict.fromkeys(found))


@dataclass(frozen=True)
class MailboxToken:
    address: str
    start: int
    end: int


def header_mailbox_tokens(value: str) -> tuple[MailboxToken, ...]:
    """RFC header mailboxes with normalized identity and exact addr-spec spans.

    The stdlib parser owns header syntax. It also exposes the parse tree needed
    for spans; getaddresses alone loses those positions. Reject a repaired tree
    rather than guessing offsets into the original header. Display names and
    comments never produce mailboxes. Existing recipient_addresses is unchanged.
    """
    from .config import normalize_validated_address

    try:
        tree, remainder = get_address_list(value)
        if remainder or str(tree) != value:
            return ()
        result: list[MailboxToken] = []

        def significant_spans(node, offset):
            if node.token_type == "cfws":
                return []
            if not isinstance(node, list):
                return [(offset, offset + len(str(node)))]
            spans = []
            for child in node:
                spans.extend(significant_spans(child, offset))
                offset += len(str(child))
            return spans

        def visit(node, offset):
            if node.token_type in {"display-name", "cfws", "invalid-mailbox"}:
                return
            if node.token_type == "addr-spec":
                if node.all_defects:
                    return
                spans = significant_spans(node, offset)
                if not spans:
                    return
                start, end = spans[0][0], spans[-1][1]
                raw = value[start:end]
                try:
                    address = normalize_validated_address(raw)
                except ValueError:
                    return
                if within_utf8_bytes(address, MAX_RECIPIENT_ADDRESS_BYTES):
                    result.append(MailboxToken(address, start, end))
                return
            if isinstance(node, list):
                for child in node:
                    visit(child, offset)
                    offset += len(str(child))

        visit(tree, 0)
        return tuple(result)
    except (ValueError, IndexError, RecursionError):
        return ()


def normalize_message_id(value: object) -> str | None:
    """Return one RFC 5322 message id without angle brackets, or None if malformed."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    # left@right with exactly one "@", both sides non-empty, and only printable,
    # non-space characters other than angle brackets. Rare RFC forms with an "@"
    # inside a quoted local part or a domain literal are dropped, which is safe:
    # an id that is dropped just joins no component.
    left, at, right = text.partition("@")
    if (
        len(text) > MAX_MESSAGE_ID_CHARS
        or not at
        or not left
        or not right
        or "@" in right
        or any(not c.isprintable() or c.isspace() or c in "<>" for c in text)
    ):
        return None
    return text


def message_id_list(value: object, limit: int | None = None) -> tuple[str, ...]:
    """Return the distinct message ids of an In-Reply-To or References value, in order."""
    if not isinstance(value, str):
        return ()
    found = _BRACKETED_ID_RE.findall(value) or value.split()
    ids = tuple(dict.fromkeys(i for i in map(normalize_message_id, found) if i is not None))
    return ids if limit is None else ids[:limit]


def reply_ids_from_headers(in_reply_to: object, references: object) -> tuple[str, ...]:
    """Return a message's parent ids: In-Reply-To, then References, each bounded.

    One owner for every provider (contract D-identity's id set).
    """
    parents = message_id_list(_header_text(in_reply_to), MAX_IDS_PER_REPLY_HEADER)
    history = message_id_list(_header_text(references), MAX_IDS_PER_REPLY_HEADER)
    return tuple(dict.fromkeys((*parents, *history)))


def _header_text(value: object) -> str:
    return "" if value is None else str(value)


@dataclass(frozen=True)
class MessageContent:
    body: str
    attachment_names: tuple[str, ...]
    attachments: tuple[AttachmentDescriptor, ...]
    body_source_chars: int


class MailboxGateway(Protocol):
    def set_operation_timeout(self, timeout_seconds: float) -> None: ...

    def mailbox_address(self) -> str: ...

    def mailbox_identity_key(self) -> str: ...

    def initial_cursor(self) -> str: ...

    def changes_since(self, cursor: str) -> MailboxChanges: ...

    def recover_since(self, addresses: frozenset[str], since: datetime) -> MailboxChanges: ...

    def metadata(self, message_id: str) -> MessageMetadata: ...

    def content(
        self, message_id: str, body_char_limit: int, *, scope: frozenset[str]
    ) -> MessageContent: ...

    def stored_body(self, message_id: str, *, scope: frozenset[str]) -> tuple[str, int]: ...

    def attachment_bytes(
        self, message_id: str, part_id: str, attachment_id: str | None
    ) -> bytes: ...


def validate_content_scope(scope: frozenset[str]) -> frozenset[str]:
    """Validate the consumer's explicit folder policy before reading content."""
    if not isinstance(scope, frozenset) or not scope <= MESSAGE_LOCATIONS:
        raise ValueError("Content scope must be a frozenset of admitted locations")
    return scope


def validate_operation_timeout(timeout_seconds: float) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("Mailbox operation timeout must be a positive finite number")
    return float(timeout_seconds)


@contextmanager
def mailbox_polling_session(gateway: MailboxGateway) -> Iterator[None]:
    """Use a provider's optional poll-scoped transport without imposing it on all adapters."""
    provider_session = getattr(gateway, "polling_session", None)
    with provider_session() if callable(provider_session) else nullcontext():
        yield


def default_mailbox_session(gateway: MailboxGateway) -> MailboxSession:
    return MailboxSession(DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID, gateway)


def mailbox_session_identity_key(session: MailboxSession) -> str:
    """Resolve and validate the credential-backed identity of an open gateway."""
    key = session.identity_key
    if key is None:
        resolver = getattr(session.gateway, "mailbox_identity_key", None)
        if not callable(resolver):
            raise MailboxAccountUnavailable(
                "The selected email provider cannot prove its mailbox identity"
            )
        key = resolver()
    if (
        not isinstance(key, str)
        or len(key) != 64
        or any(character not in "0123456789abcdef" for character in key)
    ):
        raise MailboxAccountUnavailable(
            "The selected email provider returned an invalid mailbox identity"
        )
    return key


def mailbox_session_address(session: MailboxSession) -> str | None:
    """Return a supported adapter's authenticated mailbox address when exposed."""
    resolver = getattr(session.gateway, "mailbox_address", None)
    if not callable(resolver):
        return None
    address = resolver()
    if not isinstance(address, str) or not address.strip():
        raise MailboxAccountUnavailable(
            "The selected email provider returned an invalid mailbox address"
        )
    return address.strip().casefold()


def scoped_message_id(
    provider: str,
    account_id: str,
    provider_message_id: str,
    mailbox_identity_key: str | None = None,
) -> str:
    """Return a stable local identifier for a provider-owned message."""
    if not provider or not account_id or not provider_message_id:
        raise ValueError("Mailbox message identity must be complete")
    # Preserve the public/local identifiers already emitted by the single-account
    # Gmail application. Additional accounts receive a namespaced local identity.
    if (
        mailbox_identity_key is None
        and provider == DEFAULT_MAIL_PROVIDER
        and account_id == DEFAULT_MAIL_ACCOUNT_ID
    ):
        return provider_message_id
    identity = (
        (provider, account_id, mailbox_identity_key, provider_message_id)
        if mailbox_identity_key is not None
        else (provider, account_id, provider_message_id)
    )
    encoded = "\0".join(identity).encode("utf-8")
    return f"mail-{hashlib.sha256(encoded).hexdigest()}"
