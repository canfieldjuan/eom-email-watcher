"""Authenticate one bounded lead message and preserve its root MIME body bytes."""

from __future__ import annotations

import base64
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from email import policy
from email.errors import MessageError
from email.parser import BytesHeaderParser
from enum import StrEnum
from typing import Literal

import dkim
from dkim.util import InvalidTagValueList, parse_tag_value

from ..gmail import MAX_LEAD_RAW_BYTES, GmailRawMessage
from ..mailbox import validate_operation_timeout

_HEADER_LIMIT = 64 * 1024
_SIGNATURE_LIMIT = 8 * 1024
_TXT_LIMIT = 4096
# Matches the pinned V1c FormPart owner. The joined proof checks parity.
MAX_LEAD_FORM_CHARS = 200_000
_MAX_FORM_BASE64 = ((MAX_LEAD_FORM_CHARS * 4 + 2) // 3) * 4
_SILENT_DKIM_LOG = logging.Logger(__name__, level=logging.CRITICAL + 1)
_REQUIRED_HEADERS = ("from", "mime-version", "content-type", "content-transfer-encoding")
_DISPOSITION = "content-disposition"


class LeadFormRefusal(StrEnum):
    SOURCE = "source"
    MIME = "mime"
    SENDER = "sender"
    SIGNATURE = "signature"
    COVERAGE = "coverage"
    RESOLVER = "resolver"
    DEADLINE = "deadline"


class LeadFormRefused(ValueError):
    def __init__(self, reason: LeadFormRefusal) -> None:
        self.reason = reason
        super().__init__(f"lead form refused ({reason.value})")


@dataclass(frozen=True)
class VerifiedLeadForm:
    body: bytes = field(repr=False)
    body_sha256: str
    raw_sha256: str
    signing_domain: str
    signing_selector: str
    part_id: Literal["1"] = "1"


def _mime_selection(
    header_bytes: bytes, expected_sender: str
) -> tuple[list[bytes], frozenset[bytes]]:
    try:
        message = BytesHeaderParser(policy=policy.default).parsebytes(header_bytes + b"\r\n\r\n")
        fields = {name: message.get_all(name, []) for name in (*_REQUIRED_HEADERS, _DISPOSITION)}
    except (MessageError, ValueError, RecursionError):
        raise LeadFormRefused(LeadFormRefusal.MIME) from None
    if (
        message.defects
        or any(len(fields[name]) != 1 for name in _REQUIRED_HEADERS)
        or len(fields[_DISPOSITION]) > 1
        or any(header.defects for values in fields.values() for header in values)
    ):
        raise LeadFormRefused(LeadFormRefusal.MIME)
    sender = fields["from"][0]
    if (
        len(sender.addresses) != 1
        or any(group.display_name is not None for group in sender.groups)
        or sender.addresses[0].addr_spec.casefold() != expected_sender
    ):
        raise LeadFormRefused(LeadFormRefusal.SENDER)
    mime_type = fields["content-type"][0]
    parameters = {name: value.casefold() for name, value in mime_type.params.items()}
    disposition = fields[_DISPOSITION]
    if (
        fields["mime-version"][0].version != "1.0"
        or mime_type.content_type != "text/plain"
        or parameters != {"charset": "utf-8"}
        or fields["content-transfer-encoding"][0].cte != "base64"
        or disposition
        and (disposition[0].content_disposition != "inline" or disposition[0].params)
    ):
        raise LeadFormRefused(LeadFormRefusal.MIME)
    header_names = [name.lower().encode("ascii") for name in message]
    signed_names = frozenset(name.encode("ascii") for name, values in fields.items() if values)
    return header_names, signed_names


def _verify_signature(
    raw: bytes,
    header_names: list[bytes],
    signed_names: frozenset[bytes],
    domain: bytes,
    selector: bytes,
    lookup: Callable[..., bytes | None],
    remaining: Callable[[], float],
) -> tuple[str, str]:
    try:
        verifier = dkim.DKIM(raw, logger=_SILENT_DKIM_LOG, timeout=remaining())
        if [name.lower() for name, _ in verifier.headers] != header_names:
            raise LeadFormRefused(LeadFormRefusal.MIME)
        signatures = (
            value for name, value in verifier.headers if name.lower() == b"dkim-signature"
        )
        candidates = []
        for index, signature in enumerate(signatures):
            if len(signature) > _SIGNATURE_LIMIT:
                raise LeadFormRefused(LeadFormRefusal.SIGNATURE)
            fields = parse_tag_value(signature)
            if (
                fields.get(b"d", b"").lower() == domain
                and fields.get(b"s", b"").lower() == selector
            ):
                candidates.append((index, fields))
        if len(candidates) != 1:
            raise LeadFormRefused(LeadFormRefusal.SIGNATURE)
        index, fields = candidates[0]
        if fields.get(b"a") != b"rsa-sha256":
            raise LeadFormRefused(LeadFormRefusal.SIGNATURE)
        if b"l" in fields:
            raise LeadFormRefused(LeadFormRefusal.COVERAGE)
        valid = verifier.verify(idx=index, dnsfunc=lookup)
    except LeadFormRefused:
        raise
    except (dkim.DKIMException, InvalidTagValueList, ValueError, IndexError, RecursionError):
        raise LeadFormRefused(LeadFormRefusal.SIGNATURE) from None
    if not valid:
        raise LeadFormRefused(LeadFormRefusal.SIGNATURE)
    if not signed_names.issubset(name.lower() for name, _ in verifier.signed_headers):
        raise LeadFormRefused(LeadFormRefusal.COVERAGE)
    return verifier.domain.decode("ascii").lower(), verifier.selector.decode("ascii").lower()


def _decode_body(wire: bytes) -> bytes:
    encoded = wire.translate(None, b" \t\r\n")
    if not 0 < len(encoded) <= _MAX_FORM_BASE64:
        raise LeadFormRefused(LeadFormRefusal.MIME)
    try:
        body = base64.b64decode(encoded, validate=True)
        characters = len(body.decode("utf-8"))
    except ValueError:
        raise LeadFormRefused(LeadFormRefusal.MIME) from None
    if characters > MAX_LEAD_FORM_CHARS or base64.b64encode(body) != encoded:
        raise LeadFormRefused(LeadFormRefusal.MIME)
    return body


def verify_lead_form(
    message: GmailRawMessage,
    *,
    message_id: str,
    expected_sender: str,
    signing_domain: str,
    signing_selector: str,
    resolve_txt: Callable[[bytes, float], bytes | None],
    remaining_timeout: Callable[[], float],
) -> VerifiedLeadForm:
    """Bind an already scoped RAW message to its exact authenticated body."""
    raw = message.raw
    if message.message_id != message_id or not 0 < len(raw) <= MAX_LEAD_RAW_BYTES:
        raise LeadFormRefused(LeadFormRefusal.SOURCE)

    def remaining() -> float:
        try:
            return validate_operation_timeout(remaining_timeout())
        except (ValueError, TimeoutError):
            raise LeadFormRefused(LeadFormRefusal.DEADLINE) from None

    remaining()
    # Require the same wire line boundaries for DKIM and MIME before either parses it.
    line_breaks = raw.count(b"\r\n")
    if raw.count(b"\r") != line_breaks or raw.count(b"\n") != line_breaks:
        raise LeadFormRefused(LeadFormRefusal.MIME)
    headers, separator, wire_body = raw.partition(b"\r\n\r\n")
    if not separator or len(headers) > _HEADER_LIMIT:
        raise LeadFormRefused(LeadFormRefusal.MIME)
    header_names, signed_names = _mime_selection(headers, expected_sender)
    domain = signing_domain.encode("ascii").lower()
    selector = signing_selector.encode("ascii").lower()
    expected_query = selector + b"._domainkey." + domain + b"."

    def lookup(name: bytes, *, timeout: float) -> bytes | None:
        if name.lower() != expected_query:
            raise LeadFormRefused(LeadFormRefusal.RESOLVER)
        try:
            record = resolve_txt(expected_query, min(remaining(), timeout))
        except TimeoutError:
            raise LeadFormRefused(LeadFormRefusal.DEADLINE) from None
        remaining()
        if record is not None and (not isinstance(record, bytes) or len(record) > _TXT_LIMIT):
            raise LeadFormRefused(LeadFormRefusal.RESOLVER)
        return record

    verified_domain, verified_selector = _verify_signature(
        raw, header_names, signed_names, domain, selector, lookup, remaining
    )
    remaining()
    body = _decode_body(wire_body)
    result = VerifiedLeadForm(
        body,
        hashlib.sha256(body).hexdigest(),
        hashlib.sha256(raw).hexdigest(),
        verified_domain,
        verified_selector,
    )
    remaining()
    return result
