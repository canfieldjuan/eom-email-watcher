from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from connect_automate import connect
from pydantic import ValidationError

from . import (
    body_state,
    deployment,
    private_storage,
    reconcile_state,
    removal,
    source_locks,
    thread_migration,
)
from .automation.lead_capture import (
    LeadBodyRule,
    LeadCaptureIntent,
    LeadCaptureTarget,
    LeadCaptureUnavailable,
    LeadDeliveryReceipt,
    LeadRecovery,
    LeadRecoveryOperations,
    LeadReservation,
    LeadUploadReference,
)
from .automation.rules import (
    MAX_AUTOMATION_ATTACHMENTS,
    MAX_AUTOMATION_RULES,
    AutomationFanoutLimit,
    MatchRule,
    RuleDefinition,
    RuleValidationError,
    canonical_rule_definition,
    match_rules,
    parse_rule_definition,
    parse_stored_rule_definition,
)
from .config import (
    EXACT_SENDER_SELECTOR_PREFIX,
    MAX_RETENTION_DAYS,
    THREAD_ADMISSION_SELECTOR_PREFIXES,
    exact_sender_selector_id,
    normalize_validated_address,
)
from .connect_selection import decode_selection, encode_selection
from .deployment import database_admission
from .mailbox import (
    DEFAULT_MAIL_ACCOUNT_ID,
    DEFAULT_MAIL_PROVIDER,
    FULL_FOLDER_SCOPE,
    INBOX_LOCATION,
    MESSAGE_LOCATIONS,
    SENT_SCOPE_NOT_POLLED,
    normalize_message_id,
)
from .mime import AttachmentDescriptor, body_was_truncated
from .text import within_utf8_bytes
from .thread_state import VendorIndex, vendor_index

SCHEMA_VERSION = 36


class LocalRemovalHeld(RuntimeError):
    """No held unit was changed; a clear may have removed other units."""

    def __init__(self, message_ids: Sequence[str], *, deleted: int = 0):
        super().__init__(
            "Can't delete this yet, the local upgrade is still finishing; try again later"
        )
        self.message_ids = tuple(message_ids)
        self.deleted = deleted


@dataclass(frozen=True)
class VendorRemoval:
    removed: bool
    addresses: tuple[str, ...] = ()
    held_message_ids: tuple[str, ...] = ()

    @property
    def notice(self) -> str | None:
        if not self.held_message_ids:
            return None
        return (
            "Saved. Removing this thread's stored email text is waiting for the local upgrade "
            "to finish; it will finish automatically."
        )


MAX_CONNECT_REQUEST_BYTES = 128 * 1024
MAX_CONNECT_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_CERTIFICATE_LEDGER_RESPONSE_BYTES = MAX_CONNECT_OUTPUT_BYTES - 4096
MAX_CERTIFICATE_LEDGER_EVIDENCE_BYTES = 8 * 1024 * 1024
MAX_CONNECT_RESULT_BYTES = 24 * 1024 * 1024
MAX_CONNECT_RESULT_METADATA_BYTES = 64 * 1024
AUTOMATION_CLEANUP_CHUNK_SIZE = 500
AUTOMATION_RETRY_DELAYS_SECONDS = (60, 300, 900, 3600)
MAX_AUTOMATION_PROPOSAL_ATTENDEES = 64
SCHEDULING_AUTOMATION_ID = "email.schedule_event"
SCHEDULING_AUTOMATION_VERSION = 1
SCHEDULING_EXTRACTION_SCHEMA_VERSION = 1
CONNECT_QUEUE_MAX_JOBS = 25
CONNECT_QUEUE_ADMISSION_WINDOW = timedelta(hours=2)
CONNECT_RETRY_DELAYS_SECONDS = (2, 4, 8, 16, 30)
CONNECT_PROVIDER_ABSENCE_DELAY_SECONDS = 30
MAX_CONNECT_DISPATCH_ERROR_CODE_BYTES = 128
MAX_CONNECT_DISPATCH_ERROR_MESSAGE_BYTES = 1024
SOURCE_CLEANUP_LOCK_BATCH_SIZE = 32
AUTOMATION_FIRE_STATES = (
    "pending_dispatch",
    "entitlement_paused",
    "awaiting_confirmation",
    "submitted",
    "completed",
    "failed",
    "declined",
    "manual_review",
    "source_unavailable",
)
AUTOMATION_FIRE_TERMINAL_STATES = frozenset(
    {"completed", "failed", "declined", "manual_review", "source_unavailable"}
)
AUTOMATION_FIRE_TRANSITIONS = frozenset(
    {
        ("pending_dispatch", "entitlement_paused"),
        ("pending_dispatch", "awaiting_confirmation"),
        ("pending_dispatch", "submitted"),
        ("pending_dispatch", "manual_review"),
        ("pending_dispatch", "source_unavailable"),
        ("entitlement_paused", "pending_dispatch"),
        ("entitlement_paused", "submitted"),
        ("entitlement_paused", "completed"),
        ("entitlement_paused", "failed"),
        ("entitlement_paused", "manual_review"),
        ("entitlement_paused", "source_unavailable"),
        ("awaiting_confirmation", "pending_dispatch"),
        ("awaiting_confirmation", "declined"),
        ("awaiting_confirmation", "manual_review"),
        ("awaiting_confirmation", "source_unavailable"),
        ("submitted", "completed"),
        ("submitted", "failed"),
        ("submitted", "entitlement_paused"),
        ("submitted", "pending_dispatch"),
        ("submitted", "manual_review"),
        ("submitted", "source_unavailable"),
    }
)
AUTOMATION_FIRE_MAX_ATTEMPTS = 2
_AUTOMATION_FAILURE_RETRY_KINDS = {
    "connect_queue_deadline_exceeded": "admission_deadline",
    "PROVIDER_RESOURCE_BUSY": "resource_busy",
}


_FIRE_SELECT = """SELECT f.*, lead.fire_id AS lead_fire_id FROM automation_fires AS f
    LEFT JOIN lead_capture_intents AS lead ON lead.fire_id = f.fire_id"""
_FIRE_BY_ID = _FIRE_SELECT + " WHERE f.fire_id = ?"


def _automation_fire_retry_row(db: sqlite3.Connection, fire_id: str) -> sqlite3.Row | None:
    return db.execute(
        f"""SELECT f.*, j.status AS linked_status, j.error_code AS linked_error_code,
            j.error_retryable AS linked_retryable,
            d.highest_provider_state AS linked_highest_provider_state,
            d.capability_authority_known AS linked_authority_known,
            d.capability_external_effects AS linked_external_effects
        FROM ({_FIRE_SELECT}) AS f
        JOIN connect_attachment_jobs AS j ON j.job_id = f.job_id
        JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
        WHERE f.fire_id = ?""",
        (fire_id,),
    ).fetchone()


def _automation_failure_retry_kind(row: sqlite3.Row | None) -> str | None:
    """One authority rule, read for settlement and repeated under the retry write lock."""
    if row is None or row["linked_status"] != "failed":
        return None
    kind = _AUTOMATION_FAILURE_RETRY_KINDS.get(row["linked_error_code"])
    if kind == "admission_deadline" and row["linked_highest_provider_state"] == "requested":
        return kind
    if (
        kind == "resource_busy"
        and row["linked_retryable"] == 1
        and row["linked_authority_known"] == 1
        and row["linked_external_effects"] == 0
    ):
        return kind
    return None


AUTOMATION_FIRE_PENDING_WINDOW = timedelta(hours=2)
MAX_AUTOMATION_PREPARED_IDENTITY_BYTES = 32 * 1024
MAX_GMAIL_LABEL_SELECTORS = 100
MAX_GMAIL_LABEL_ID_BYTES = 512
MAX_GMAIL_LABEL_NAME_BYTES = 1024
MAX_GMAIL_RECOVERY_SNAPSHOT_BYTES = 1024 * 1024
MAX_GMAIL_RECOVERY_PAGE_JSON_BYTES = 512 * 1024
MAX_GMAIL_RECOVERY_PAGE_IDS = 200
MAX_GMAIL_RECOVERY_PAGE_TOKEN_BYTES = 8192
MAX_GMAIL_RECOVERY_CURSOR_BYTES = 4096
SQLITE_MAX_INTEGER = (1 << 63) - 1


class GmailLabelStoreError(RuntimeError):
    """Stable store failure surfaced through the engine protocol."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _has_control_character(value: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in value)


def _require_bounded_text(
    value: object,
    *,
    maximum_bytes: int,
    field: str,
) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not within_utf8_bytes(value, maximum_bytes)
        or _has_control_character(value)
    ):
        raise ValueError(f"{field} is invalid")
    return value


def _require_mailbox_identity_key(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError("mailbox identity key must be a lower-case SHA-256 digest")
    return value


def _require_revision(value: object) -> int:
    if type(value) is not int or not 0 <= value <= SQLITE_MAX_INTEGER:
        raise ValueError("revision must be a non-negative SQLite integer")
    return value


def _validate_utc_timestamp(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value or not within_utf8_bytes(value, 64):
        raise ValueError(f"{field} must be a UTC ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a UTC ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{field} must be a UTC ISO-8601 timestamp")
    return value


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _decode_json_bytes(value: object, *, field: str) -> object:
    if not isinstance(value, bytes):
        raise RuntimeError(f"{field} is invalid")

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        decoded: dict[str, object] = {}
        for key, item in pairs:
            if key in decoded:
                raise ValueError("duplicate JSON key")
            decoded[key] = item
        return decoded

    try:
        return json.loads(value.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"{field} is invalid") from exc


CERTIFICATE_RESULT_MEDIA_TYPE = "application/vnd.local-connect.certificate+json"
CERTIFICATE_CAPABILITY_ID = "certificate.extract"
CERTIFICATE_CAPABILITY_VERSION = "1.0"
CERTIFICATE_RECORD_VERSION = "1.0"
MAX_CERTIFICATE_POLICY_ROWS = 100


def _sqlite_casefold(value: object) -> str:
    return value.casefold() if isinstance(value, str) else ""


def _sqlite_aware_iso_epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return None
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        return (parsed.astimezone(UTC) - epoch).total_seconds()
    except (OverflowError, ValueError):
        return None


def _message_suppression_key(
    provider: str,
    account_id: str,
    provider_message_id: str,
    mailbox_identity_key: str | None = None,
) -> str:
    identity = (
        (provider, account_id, mailbox_identity_key, provider_message_id)
        if mailbox_identity_key is not None
        else (provider, account_id, provider_message_id)
    )
    encoded = "\0".join(identity).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _legacy_message_suppression_key(provider_message_id: str) -> str:
    return hashlib.sha256(provider_message_id.encode("utf-8")).hexdigest()


def _suppression_expiry(received_at: str, now: datetime) -> str:
    try:
        received = datetime.fromisoformat(received_at)
        if received.tzinfo is None:
            raise ValueError("received_at must include a timezone")
        received = received.astimezone(UTC)
    except (OverflowError, ValueError):
        received = now
    # A future-dated source message must not create an effectively unbounded marker.
    return (min(received, now) + timedelta(days=MAX_RETENTION_DAYS)).isoformat()


def _automation_expiry(observed_at: str, admitted_at: datetime) -> str:
    try:
        observed = datetime.fromisoformat(observed_at)
        if observed.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        observed = observed.astimezone(UTC)
    except (OverflowError, ValueError):
        observed = admitted_at
    return (min(observed, admitted_at) + timedelta(days=MAX_RETENTION_DAYS)).isoformat()


def _calendar_run_live_sql(alias: str) -> str:
    """One run-lifetime boundary for proposal issuance, consent and handoff."""
    return f"aware_iso_epoch({alias}.expires_at) > ?"


_CONNECT_JOBS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS connect_attachment_jobs (
    job_id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    part_id TEXT NOT NULL,
    protocol_version INTEGER NOT NULL DEFAULT 1 CHECK (protocol_version IN (1, 2)),
    capability_id TEXT NOT NULL,
    capability_version TEXT NOT NULL,
    provider_app_id TEXT,
    provider_app_version TEXT,
    provider_instance_id TEXT,
    invocation_fingerprint TEXT NOT NULL CHECK (
        (protocol_version = 1 AND invocation_fingerprint = 'v1')
        OR (protocol_version = 2 AND length(invocation_fingerprint) = 64)
    ),
    input_artifact_id TEXT NOT NULL,
    input_media_type TEXT NOT NULL,
    input_byte_size INTEGER NOT NULL CHECK (
        (protocol_version = 1 AND input_byte_size > 0)
        OR (protocol_version = 2 AND input_byte_size >= 0)
    ),
    input_sha256 TEXT NOT NULL CHECK (length(input_sha256) = 64),
    input_display_name TEXT,
    source_app_id TEXT,
    request_json BLOB CHECK (
        request_json IS NULL OR (
            typeof(request_json) = 'blob'
            AND length(request_json) BETWEEN 1 AND 131072
        )
    ),
    status TEXT NOT NULL CHECK (
        status IN ('requested', 'accepted', 'processing', 'completed', 'failed')
    ),
    output_artifact_id TEXT,
    output_media_type TEXT,
    output_byte_size INTEGER CHECK (
        output_byte_size IS NULL OR output_byte_size > 0
    ),
    output_sha256 TEXT CHECK (
        output_sha256 IS NULL OR length(output_sha256) = 64
    ),
    summary_version TEXT,
    summary_text TEXT,
    warnings_json TEXT,
    result_json BLOB CHECK (
        result_json IS NULL OR (
            typeof(result_json) = 'blob'
            AND length(result_json) BETWEEN 1 AND 25165824
        )
    ),
    result_metadata_json BLOB CHECK (
        result_metadata_json IS NULL OR (
            typeof(result_metadata_json) = 'blob'
            AND length(result_metadata_json) BETWEEN 1 AND 65536
        )
    ),
    error_code TEXT,
    error_message TEXT,
    error_retryable INTEGER CHECK (
        error_retryable IS NULL OR error_retryable IN (0, 1)
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        protocol_version = 1 OR (
            provider_app_id IS NOT NULL
            AND provider_app_version IS NOT NULL
            AND provider_instance_id IS NOT NULL
            AND input_display_name IS NOT NULL
            AND length(input_display_name) > 0
            AND source_app_id IS NOT NULL
            AND length(source_app_id) > 0
            AND request_json IS NOT NULL
        )
    ),
    CHECK (
        (status = 'completed'
            AND error_code IS NULL
            AND error_message IS NULL
            AND error_retryable IS NULL
            AND (
                (protocol_version = 1
                    AND output_artifact_id IS NOT NULL
                    AND output_media_type IS NOT NULL
                    AND output_byte_size IS NOT NULL
                    AND output_sha256 IS NOT NULL
                    AND summary_version IS NOT NULL
                    AND summary_text IS NOT NULL
                    AND length(summary_text) > 0
                    AND warnings_json IS NOT NULL
                    AND result_json IS NULL
                    AND result_metadata_json IS NULL)
                OR (protocol_version = 2
                    AND output_artifact_id IS NULL
                    AND output_media_type IS NULL
                    AND output_byte_size IS NULL
                    AND output_sha256 IS NULL
                    AND summary_version IS NULL
                    AND summary_text IS NULL
                    AND warnings_json IS NULL
                    AND result_json IS NOT NULL
                    AND result_metadata_json IS NOT NULL)
            ))
        OR (status = 'failed'
            AND error_code IS NOT NULL
            AND error_message IS NOT NULL
            AND error_retryable IS NOT NULL
            AND output_artifact_id IS NULL
            AND output_media_type IS NULL
            AND output_byte_size IS NULL
            AND output_sha256 IS NULL
            AND summary_version IS NULL
            AND summary_text IS NULL
            AND warnings_json IS NULL
            AND result_json IS NULL
            AND result_metadata_json IS NULL)
        OR (status IN ('requested', 'accepted', 'processing')
            AND output_artifact_id IS NULL
            AND output_media_type IS NULL
            AND output_byte_size IS NULL
            AND output_sha256 IS NULL
            AND summary_version IS NULL
            AND summary_text IS NULL
            AND warnings_json IS NULL
            AND result_json IS NULL
            AND result_metadata_json IS NULL
            AND error_code IS NULL
            AND error_message IS NULL
            AND error_retryable IS NULL)
    )
)
"""

_CONNECT_JOBS_LOOKUP_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_connect_attachment_jobs_lookup
ON connect_attachment_jobs(
    message_id, part_id, protocol_version, capability_id, capability_version,
    invocation_fingerprint, created_at
)
"""

_CONNECT_JOBS_ACTIVE_INDEX_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_connect_attachment_jobs_active
ON connect_attachment_jobs(
    message_id, part_id, protocol_version, capability_id, capability_version,
    invocation_fingerprint
)
WHERE status IN ('requested', 'accepted', 'processing')
  AND protocol_version = 1
"""

_CONNECT_JOBS_DELETE_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS messages_delete_connect_attachment_jobs
AFTER DELETE ON messages
BEGIN
    DELETE FROM connect_attachment_jobs WHERE message_id = OLD.message_id;
END
"""

_CONNECT_DISPATCH_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS connect_job_dispatch (
    job_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (
        state IN ('waiting', 'dispatching', 'reconciling', 'provider_owned', 'terminal')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    reconciliation_failure_count INTEGER NOT NULL DEFAULT 0 CHECK (
        reconciliation_failure_count >= 0
    ),
    next_attempt_at TEXT,
    admission_deadline TEXT NOT NULL,
    submission_possible INTEGER NOT NULL DEFAULT 0 CHECK (submission_possible IN (0, 1)),
    source_available INTEGER NOT NULL DEFAULT 1 CHECK (source_available IN (0, 1)),
    capability_external_effects INTEGER NOT NULL DEFAULT 0 CHECK (
        capability_external_effects IN (0, 1)
    ),
    capability_confirmation_required INTEGER NOT NULL DEFAULT 0 CHECK (
        capability_confirmation_required IN (0, 1)
    ),
    capability_authority_known INTEGER NOT NULL DEFAULT 0 CHECK (
        capability_authority_known IN (0, 1)
    ),
    capability_produces_json TEXT NOT NULL DEFAULT '[]' CHECK (
        length(capability_produces_json) BETWEEN 2 AND 4096
    ),
    required_manifest_features_json TEXT NOT NULL DEFAULT '[]' CHECK (
        length(required_manifest_features_json) BETWEEN 2 AND 256
    ),
    selection_json TEXT CHECK (length(selection_json) BETWEEN 2 AND 65536),
    interactive_authorized_at TEXT,
    automation_paused_at TEXT,
    highest_provider_state TEXT NOT NULL DEFAULT 'requested' CHECK (
        highest_provider_state IN ('requested', 'accepted', 'processing')
    ),
    last_error_code TEXT,
    last_error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_CONNECT_DISPATCH_LANE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_connect_job_dispatch_lane
ON connect_attachment_jobs(
    protocol_version, provider_app_id, provider_instance_id, created_at, job_id
)
WHERE protocol_version = 2 AND status IN ('requested', 'accepted', 'processing')
"""

_CONNECT_JOBS_ACTIVE_V2_INDEX_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_connect_attachment_jobs_active_v2
ON connect_attachment_jobs(message_id, part_id, invocation_fingerprint)
WHERE protocol_version = 2 AND status IN ('requested', 'accepted', 'processing')
"""

_CONNECT_DISPATCH_DELETE_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS connect_jobs_delete_dispatch
AFTER DELETE ON connect_attachment_jobs
BEGIN
    DELETE FROM connect_job_dispatch WHERE job_id = OLD.job_id;
END
"""

_CONNECT_TABLE_TRIGGER_NAMES = (
    "messages_delete_connect_attachment_jobs",
    "connect_jobs_delete_dispatch",
    "messages_delete_pending_automation_fires",
    "connect_jobs_delete_linked_automation_fires",
)

# Bind provider-admitted attempts before either logical or physical source removal.
# The physical-delete trigger and deferred invalidation consume this same rule.
_AUTOMATION_SOURCE_BINDING_SQL = """
    UPDATE automation_fire_attempts
    SET job_id = dispatch_request_id
    WHERE job_id IS NULL
      AND fire_id IN (
        SELECT fire_id FROM automation_fires
        WHERE message_id = {message_id}
          AND state IN ('pending_dispatch', 'entitlement_paused')
      )
      AND EXISTS (
        SELECT 1
        FROM connect_attachment_jobs AS job
        JOIN connect_job_dispatch AS dispatch ON dispatch.job_id = job.job_id
        WHERE job.job_id = automation_fire_attempts.dispatch_request_id
          AND job.protocol_version = 2
          AND job.status IN ('requested', 'accepted', 'processing', 'completed', 'failed')
          AND dispatch.capability_authority_known = 1
          AND NOT (
            dispatch.state = 'waiting' AND dispatch.submission_possible = 0
          )
      );
    UPDATE automation_fires
    SET state = 'submitted',
        state_version = state_version + 1,
        reason = 'source_removed_after_provider_admission',
        job_id = (
            SELECT attempt.job_id
            FROM automation_fire_attempts AS attempt
            WHERE attempt.fire_id = automation_fires.fire_id
              AND attempt.attempt_no = automation_fires.current_attempt_no
        ),
        pending_since = NULL,
        updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
    WHERE message_id = {message_id}
      AND state IN ('pending_dispatch', 'entitlement_paused')
      AND job_id IS NULL
      AND EXISTS (
        SELECT 1
        FROM automation_fire_attempts AS attempt
        WHERE attempt.fire_id = automation_fires.fire_id
          AND attempt.attempt_no = automation_fires.current_attempt_no
          AND attempt.job_id IS NOT NULL
      );
"""

_CONNECT_SOURCE_INVALIDATION_SQL = """
    DELETE FROM connect_attachment_jobs
    WHERE message_id = {message_id}
      AND (
        protocol_version = 1
        OR (
          status IN ('completed', 'failed')
          AND NOT EXISTS (
            SELECT 1 FROM automation_fires AS fire
            WHERE fire.job_id = connect_attachment_jobs.job_id
              AND fire.state = 'entitlement_paused'
              AND (
                NOT EXISTS (
                  SELECT 1 FROM automation_fire_attempts AS attempt
                  WHERE attempt.dispatch_request_id = connect_attachment_jobs.job_id
                )
                OR EXISTS (
                  SELECT 1 FROM connect_job_dispatch AS dispatch
                  WHERE dispatch.job_id = connect_attachment_jobs.job_id
                    AND dispatch.interactive_authorized_at IS NOT NULL
                )
              )
          )
          AND NOT (
            capability_id = 'certificate.extract'
            AND EXISTS (
              SELECT 1 FROM automation_fires AS fire
              WHERE fire.job_id = connect_attachment_jobs.job_id
                AND fire.state IN ('submitted', 'entitlement_paused')
            )
          )
        )
        OR job_id IN (
            SELECT job_id FROM connect_job_dispatch
            WHERE state = 'waiting' AND submission_possible = 0
        )
      );
    UPDATE connect_job_dispatch
    SET source_available = 0,
        updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
    WHERE job_id IN (
        SELECT job_id FROM connect_attachment_jobs WHERE message_id = {message_id}
    );
"""

# Physical deletion uses SQLite's BEFORE/AFTER phases; deferred acceptance
# composes the same binding and invalidation rules in this order.
_CONNECT_SOURCE_UNAVAILABLE_SQL = (
    _AUTOMATION_SOURCE_BINDING_SQL + _CONNECT_SOURCE_INVALIDATION_SQL
)

_CONNECT_JOBS_DELETE_TRIGGER_V19_SQL = (
    "CREATE TRIGGER messages_delete_connect_attachment_jobs AFTER DELETE ON messages BEGIN\n"
    + _CONNECT_SOURCE_INVALIDATION_SQL.format(message_id="OLD.message_id")
    + "END"
)

_AUTOMATE_CORE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS automation_rule_set (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL CHECK (revision >= 0)
);
INSERT OR IGNORE INTO automation_rule_set(id, revision) VALUES (1, 0);
CREATE TABLE IF NOT EXISTS legacy_mailbox_markers (
    provider TEXT NOT NULL CHECK (provider <> ''),
    account_id TEXT NOT NULL CHECK (account_id <> ''),
    message_key TEXT NOT NULL CHECK (length(message_key) = 64),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (provider, account_id, message_key)
);
CREATE TABLE IF NOT EXISTS automation_rules (
    rule_id TEXT PRIMARY KEY CHECK (length(rule_id) = 36),
    current_version INTEGER NOT NULL CHECK (current_version >= 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    system INTEGER NOT NULL DEFAULT 0 CHECK (system IN (0, 1)),
    deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS automation_rule_versions (
    rule_id TEXT NOT NULL CHECK (length(rule_id) = 36),
    version INTEGER NOT NULL CHECK (version >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('definition', 'deleted')),
    definition_json BLOB CHECK (
        (kind = 'deleted' AND definition_json IS NULL)
        OR (kind = 'definition' AND typeof(definition_json) = 'blob'
            AND length(definition_json) BETWEEN 1 AND 16384)
    ),
    definition_sha256 TEXT CHECK (
        (kind = 'deleted' AND definition_sha256 IS NULL)
        OR (kind = 'definition' AND length(definition_sha256) = 64)
    ),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    scope_mailbox_identity_key TEXT CHECK (
        scope_mailbox_identity_key IS NULL OR length(scope_mailbox_identity_key) = 64
    ),
    global_revision INTEGER NOT NULL UNIQUE CHECK (global_revision >= 1),
    accepted_at TEXT NOT NULL,
    PRIMARY KEY (rule_id, version)
);
CREATE INDEX IF NOT EXISTS idx_automation_rule_versions_revision
    ON automation_rule_versions(rule_id, global_revision);
CREATE TRIGGER IF NOT EXISTS automation_rule_versions_immutable_update
BEFORE UPDATE ON automation_rule_versions
BEGIN
    SELECT RAISE(ABORT, 'automation rule versions are immutable');
END;
CREATE TRIGGER IF NOT EXISTS automation_rule_versions_immutable_delete
BEFORE DELETE ON automation_rule_versions
BEGIN
    SELECT RAISE(ABORT, 'automation rule versions are immutable');
END;
"""

_AUTOMATION_FIRE_TABLES_SQL = f"""
CREATE TABLE IF NOT EXISTS automation_fires (
    fire_id TEXT PRIMARY KEY CHECK (length(fire_id) = 36),
    event_id TEXT NOT NULL CHECK (length(event_id) = 64),
    rule_id TEXT NOT NULL CHECK (length(rule_id) = 36),
    rule_version INTEGER NOT NULL CHECK (rule_version >= 1),
    message_id TEXT NOT NULL CHECK (message_id <> ''),
    part_id TEXT NOT NULL,
    action_kind TEXT NOT NULL CHECK (action_kind = 'connect.invoke'),
    state TEXT NOT NULL CHECK (state IN (
        'pending_dispatch', 'entitlement_paused', 'awaiting_confirmation',
        'submitted', 'completed', 'failed', 'declined', 'manual_review',
        'source_unavailable'
    )),
    state_version INTEGER NOT NULL CHECK (state_version >= 1),
    reason TEXT CHECK (reason IS NULL OR (reason <> '' AND length(reason) <= 128)),
    current_attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (current_attempt_no IN (1, 2)),
    job_id TEXT CHECK (job_id IS NULL OR length(job_id) = 36),
    prepared_identity_sha256 TEXT CHECK (
        prepared_identity_sha256 IS NULL OR length(prepared_identity_sha256) = 64
    ),
    prepared_identity_json BLOB CHECK (
        prepared_identity_json IS NULL OR (
            typeof(prepared_identity_json) = 'blob'
            AND length(prepared_identity_json) BETWEEN 2
                AND {MAX_AUTOMATION_PREPARED_IDENTITY_BYTES}
        )
    ),
    confirmed INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0, 1)),
    pending_since TEXT,
    authorized_pending_seconds INTEGER NOT NULL DEFAULT 0 CHECK (
        authorized_pending_seconds >= 0
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (prepared_identity_sha256 IS NULL AND prepared_identity_json IS NULL)
        OR (prepared_identity_sha256 IS NOT NULL AND prepared_identity_json IS NOT NULL)
    ),
    CHECK (state <> 'submitted' OR job_id IS NOT NULL),
    UNIQUE (message_id, part_id, rule_id, rule_version)
);
CREATE INDEX IF NOT EXISTS idx_automation_fires_state
    ON automation_fires(state, created_at, fire_id);
CREATE INDEX IF NOT EXISTS idx_automation_fires_message
    ON automation_fires(message_id, part_id);
CREATE TABLE IF NOT EXISTS lead_capture_intents (
    fire_id TEXT PRIMARY KEY CHECK (length(fire_id) = 36),
    intent_json BLOB NOT NULL CHECK (typeof(intent_json) = 'blob'
        AND length(intent_json) BETWEEN 2 AND 4096 AND json_valid(CAST(intent_json AS TEXT))),
    fence_generation INTEGER CHECK (fence_generation BETWEEN 1 AND 2147483647),
    reservation_expires_at TEXT,
    capture_started_at TEXT,
    CHECK ((fence_generation IS NULL) = (reservation_expires_at IS NULL)
        AND (fence_generation IS NULL) = (capture_started_at IS NULL))
);
CREATE TRIGGER IF NOT EXISTS lead_capture_intents_immutable
BEFORE UPDATE ON lead_capture_intents
WHEN NEW.fire_id <> OLD.fire_id OR NEW.intent_json <> OLD.intent_json
    OR OLD.capture_started_at IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'lead capture intent is immutable after start');
END;
CREATE TABLE IF NOT EXISTS lead_delivery_uploads (
    fire_id TEXT PRIMARY KEY REFERENCES lead_capture_intents(fire_id) ON DELETE CASCADE,
    reference_json BLOB NOT NULL CHECK (typeof(reference_json) = 'blob'
        AND length(reference_json) BETWEEN 2 AND 1024
        AND json_valid(CAST(reference_json AS TEXT))),
    lead_id TEXT CHECK (length(lead_id) = 36)
);
CREATE TABLE IF NOT EXISTS lead_recovery_operations (
    fire_id TEXT PRIMARY KEY REFERENCES lead_capture_intents(fire_id) ON DELETE CASCADE,
    operations_json BLOB NOT NULL
);
CREATE TRIGGER IF NOT EXISTS automation_fires_delete_lead_intent
AFTER DELETE ON automation_fires
BEGIN
    DELETE FROM lead_capture_intents WHERE fire_id = OLD.fire_id;
END;
CREATE TRIGGER IF NOT EXISTS automation_fires_require_sources
BEFORE INSERT ON automation_fires
WHEN NOT EXISTS (
        SELECT 1 FROM automation_rule_versions
        WHERE rule_id = NEW.rule_id AND version = NEW.rule_version
          AND kind = 'definition'
    ) OR (NOT EXISTS (
        SELECT 1 FROM message_attachments
        WHERE message_id = NEW.message_id AND part_id = NEW.part_id
    ) AND NOT (
        NEW.part_id = 'body'
        AND EXISTS (SELECT 1 FROM lead_capture_intents WHERE fire_id = NEW.fire_id)
    ))
BEGIN
    SELECT RAISE(ABORT, 'automation fire source is invalid');
END;
CREATE TABLE IF NOT EXISTS automation_fire_attempts (
    fire_id TEXT NOT NULL CHECK (length(fire_id) = 36),
    attempt_no INTEGER NOT NULL CHECK (attempt_no IN (1, 2)),
    dispatch_request_id TEXT NOT NULL UNIQUE CHECK (length(dispatch_request_id) = 36),
    job_id TEXT CHECK (job_id IS NULL OR length(job_id) = 36),
    created_at TEXT NOT NULL,
    PRIMARY KEY (fire_id, attempt_no)
);
CREATE TRIGGER IF NOT EXISTS automation_fire_attempts_immutable_update
BEFORE UPDATE ON automation_fire_attempts
WHEN NEW.fire_id <> OLD.fire_id OR NEW.attempt_no <> OLD.attempt_no
  OR NEW.dispatch_request_id <> OLD.dispatch_request_id
  OR NEW.created_at <> OLD.created_at
  OR (OLD.job_id IS NOT NULL AND NEW.job_id IS NOT OLD.job_id)
BEGIN
    SELECT RAISE(ABORT, 'automation fire attempts are immutable');
END;
CREATE TRIGGER IF NOT EXISTS automation_fire_attempts_require_fire
BEFORE INSERT ON automation_fire_attempts
WHEN NOT EXISTS (SELECT 1 FROM automation_fires WHERE fire_id = NEW.fire_id)
BEGIN
    SELECT RAISE(ABORT, 'automation fire attempt source is invalid');
END;
CREATE TABLE IF NOT EXISTS automation_fire_confirmations (
    fire_id TEXT PRIMARY KEY CHECK (length(fire_id) = 36),
    prepared_identity_sha256 TEXT NOT NULL CHECK (length(prepared_identity_sha256) = 64),
    confirmed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS automation_run_source_identities (
    run_id TEXT PRIMARY KEY CHECK (run_id <> ''),
    mailbox_identity_key TEXT NOT NULL CHECK (length(mailbox_identity_key) = 64)
);
CREATE TRIGGER IF NOT EXISTS messages_delete_pending_automation_fires
BEFORE DELETE ON messages
BEGIN
""" + _AUTOMATION_SOURCE_BINDING_SQL.format(message_id="OLD.message_id") + """
    DELETE FROM automation_fire_confirmations
    WHERE fire_id IN (
        SELECT fire_id FROM automation_fires
        WHERE message_id = OLD.message_id
          AND NOT EXISTS (SELECT 1 FROM lead_capture_intents AS lead
                          WHERE lead.fire_id = automation_fires.fire_id)
          AND (
            state IN ('pending_dispatch', 'awaiting_confirmation')
            OR (state = 'entitlement_paused' AND job_id IS NULL)
          )
    );
    DELETE FROM automation_fire_attempts
    WHERE fire_id IN (
        SELECT fire_id FROM automation_fires
        WHERE message_id = OLD.message_id
          AND NOT EXISTS (SELECT 1 FROM lead_capture_intents AS lead
                          WHERE lead.fire_id = automation_fires.fire_id)
          AND (
            state IN ('pending_dispatch', 'awaiting_confirmation')
            OR (state = 'entitlement_paused' AND job_id IS NULL)
          )
    );
    DELETE FROM automation_fires
    WHERE message_id = OLD.message_id
      AND NOT EXISTS (SELECT 1 FROM lead_capture_intents AS lead
                      WHERE lead.fire_id = automation_fires.fire_id)
      AND (
        state IN ('pending_dispatch', 'awaiting_confirmation')
        OR (state = 'entitlement_paused' AND job_id IS NULL)
      );
END;
CREATE TRIGGER IF NOT EXISTS connect_jobs_delete_linked_automation_fires
AFTER DELETE ON connect_attachment_jobs
BEGIN
    UPDATE automation_fires SET
        state = CASE OLD.status
            WHEN 'completed' THEN 'completed'
            WHEN 'failed' THEN 'failed'
            ELSE 'source_unavailable'
        END,
        state_version = state_version + 1,
        reason = CASE OLD.status
            WHEN 'completed' THEN 'connect_completed'
            WHEN 'failed' THEN substr(COALESCE(OLD.error_code, 'connect_failed'), 1, 128)
            ELSE 'job_removed'
        END,
        job_id = CASE
            WHEN OLD.status IN ('completed', 'failed') THEN OLD.job_id
            ELSE NULL
        END,
        pending_since = NULL,
        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
    WHERE job_id = OLD.job_id
      AND state IN ('submitted', 'entitlement_paused');
END;
"""

_AUTOMATION_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS automation_runs (
    run_id TEXT PRIMARY KEY CHECK (length(run_id) = 36),
    provider TEXT NOT NULL CHECK (provider <> ''),
    account_id TEXT NOT NULL CHECK (account_id <> ''),
    calendar_principal_key TEXT NOT NULL CHECK (length(calendar_principal_key) = 64),
    source_message_key TEXT NOT NULL CHECK (length(source_message_key) = 64),
    automation_id TEXT NOT NULL CHECK (automation_id <> ''),
    automation_version INTEGER NOT NULL CHECK (automation_version > 0),
    extraction_schema_version INTEGER NOT NULL CHECK (extraction_schema_version > 0),
    state TEXT NOT NULL CHECK (state IN (
        'detected', 'extracting', 'ambiguous', 'manual_review', 'proposing',
        'awaiting_confirmation', 'declined', 'write_authorized', 'writing',
        'completed', 'failed', 'unresolved', 'source_unavailable', 'reconciling'
    )),
    state_version INTEGER NOT NULL CHECK (state_version >= 1),
    failure_code TEXT,
    source_content_sha256 TEXT CHECK (
        source_content_sha256 IS NULL OR length(source_content_sha256) = 64
    ),
    extraction_context_at TEXT,
    extraction_timezone TEXT,
    extraction_body_char_limit INTEGER CHECK (
        extraction_body_char_limit IS NULL OR extraction_body_char_limit > 0
    ),
    current_payload_id TEXT CHECK (
        current_payload_id IS NULL OR length(current_payload_id) = 36
    ),
    current_payload_sha256 TEXT CHECK (
        current_payload_sha256 IS NULL OR length(current_payload_sha256) = 64
    ),
    review_notified_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (
        provider, account_id, source_message_key, automation_id, automation_version
    ),
    CHECK (state <> 'detected' OR failure_code IS NULL),
    CHECK (
        state <> 'source_unavailable'
        OR failure_code = 'source_unavailable'
    )
);
CREATE INDEX IF NOT EXISTS idx_automation_runs_recovery
    ON automation_runs(state, updated_at);
CREATE TABLE IF NOT EXISTS automation_events (
    event_id TEXT PRIMARY KEY CHECK (length(event_id) = 36),
    run_id TEXT NOT NULL CHECK (run_id <> ''),
    sequence_no INTEGER NOT NULL CHECK (sequence_no >= 0),
    previous_state TEXT CHECK (previous_state IS NULL OR previous_state IN (
        'detected', 'extracting', 'ambiguous', 'manual_review', 'proposing',
        'awaiting_confirmation', 'declined', 'write_authorized', 'writing',
        'completed', 'failed', 'unresolved', 'source_unavailable', 'reconciling'
    )),
    next_state TEXT NOT NULL CHECK (next_state IN (
        'detected', 'extracting', 'ambiguous', 'manual_review', 'proposing',
        'awaiting_confirmation', 'declined', 'write_authorized', 'writing',
        'completed', 'failed', 'unresolved', 'source_unavailable', 'reconciling'
    )),
    state_version INTEGER NOT NULL CHECK (state_version >= 1),
    automation_id TEXT NOT NULL CHECK (automation_id <> ''),
    automation_version INTEGER NOT NULL CHECK (automation_version > 0),
    extraction_schema_version INTEGER NOT NULL CHECK (extraction_schema_version > 0),
    calendar_principal_key TEXT NOT NULL CHECK (length(calendar_principal_key) = 64),
    transition_kind TEXT NOT NULL CHECK (transition_kind IN (
        'detected', 'extracting', 'ambiguous', 'manual_review', 'proposing',
        'awaiting_confirmation', 'declined', 'write_authorized', 'writing',
        'completed', 'failed', 'unresolved', 'source_unavailable', 'reconciling'
    )),
    failure_code TEXT,
    payload_id TEXT CHECK (payload_id IS NULL OR length(payload_id) = 36),
    payload_sha256 TEXT CHECK (payload_sha256 IS NULL OR length(payload_sha256) = 64),
    decision TEXT CHECK (decision IS NULL OR decision IN ('confirmed', 'declined')),
    transaction_id TEXT CHECK (transaction_id IS NULL OR length(transaction_id) = 36),
    graph_event_id TEXT CHECK (
        graph_event_id IS NULL OR length(CAST(graph_event_id AS BLOB)) BETWEEN 1 AND 512
    ),
    created_at TEXT NOT NULL,
    UNIQUE (run_id, sequence_no),
    UNIQUE (run_id, state_version),
    CHECK (
        (next_state = 'detected' AND previous_state IS NULL
            AND sequence_no = 0 AND state_version = 1
            AND transition_kind = 'detected' AND failure_code IS NULL)
        OR (next_state <> 'detected' AND previous_state IS NOT NULL
            AND sequence_no >= 1 AND state_version = sequence_no + 1)
    )
);
CREATE INDEX IF NOT EXISTS idx_automation_events_run
    ON automation_events(run_id, sequence_no);
CREATE TRIGGER IF NOT EXISTS automation_events_no_update
BEFORE UPDATE ON automation_events
BEGIN
    SELECT RAISE(ABORT, 'automation_events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS automation_events_no_delete
BEFORE DELETE ON automation_events
WHEN EXISTS (SELECT 1 FROM automation_runs WHERE run_id = OLD.run_id)
BEGIN
    SELECT RAISE(ABORT, 'automation_events are immutable');
END;
CREATE TABLE IF NOT EXISTS automation_extraction_payloads (
    payload_id TEXT PRIMARY KEY CHECK (length(payload_id) = 36),
    run_id TEXT NOT NULL CHECK (run_id <> ''),
    attempt_no INTEGER NOT NULL CHECK (attempt_no IN (1, 2)),
    request_id TEXT NOT NULL UNIQUE CHECK (length(request_id) = 36),
    status TEXT NOT NULL CHECK (status IN ('reserved', 'accepted', 'rejected')),
    source_content_sha256 TEXT NOT NULL CHECK (length(source_content_sha256) = 64),
    context_at TEXT NOT NULL CHECK (context_at <> ''),
    timezone TEXT NOT NULL CHECK (timezone <> ''),
    body_char_limit INTEGER NOT NULL CHECK (body_char_limit > 0),
    organizer_address TEXT NOT NULL CHECK (
        organizer_address <> '' AND length(organizer_address) <= 320
    ),
    failure_count INTEGER NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
    next_retry_at TEXT,
    last_error_code TEXT CHECK (
        last_error_code IS NULL OR length(last_error_code) BETWEEN 1 AND 64
    ),
    result_sha256 TEXT CHECK (result_sha256 IS NULL OR length(result_sha256) = 64),
    result_json BLOB CHECK (
        result_json IS NULL OR (
            typeof(result_json) = 'blob' AND length(result_json) BETWEEN 1 AND 32768
        )
    ),
    violations_json BLOB CHECK (
        violations_json IS NULL OR (
            typeof(violations_json) = 'blob' AND length(violations_json) BETWEEN 2 AND 8192
        )
    ),
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (run_id, attempt_no),
    CHECK (
        (status = 'reserved' AND result_sha256 IS NULL AND result_json IS NULL
            AND violations_json IS NULL AND completed_at IS NULL)
        OR (status = 'accepted' AND result_sha256 IS NOT NULL AND result_json IS NOT NULL
            AND violations_json = X'5B5D' AND completed_at IS NOT NULL)
        OR (status = 'rejected' AND result_sha256 IS NOT NULL AND result_json IS NOT NULL
            AND violations_json IS NOT NULL AND violations_json <> X'5B5D'
            AND completed_at IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_automation_extraction_payloads_run
    ON automation_extraction_payloads(run_id, attempt_no);
CREATE TRIGGER IF NOT EXISTS automation_runs_delete_extraction_payloads
AFTER DELETE ON automation_runs
BEGIN
    DELETE FROM automation_extraction_payloads WHERE run_id = OLD.run_id;
END;
CREATE TABLE IF NOT EXISTS automation_proposal_payloads (
    payload_id TEXT PRIMARY KEY CHECK (length(payload_id) = 36),
    run_id TEXT NOT NULL CHECK (run_id <> ''),
    proposal_version INTEGER NOT NULL CHECK (proposal_version > 0),
    status TEXT NOT NULL CHECK (status IN ('accepted', 'no_suggestions')),
    request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64),
    proposal_sha256 TEXT NOT NULL CHECK (length(proposal_sha256) = 64),
    subject TEXT NOT NULL CHECK (length(CAST(subject AS BLOB)) <= 512),
    attendees_json BLOB NOT NULL CHECK (
        typeof(attendees_json) = 'blob'
        AND length(attendees_json) BETWEEN 2 AND 32768
    ),
    start TEXT CHECK (start IS NULL OR length(CAST(start AS BLOB)) <= 64),
    end TEXT CHECK (end IS NULL OR length(CAST(end AS BLOB)) <= 64),
    timezone TEXT CHECK (timezone IS NULL OR length(CAST(timezone AS BLOB)) <= 128),
    suggestion_reason TEXT CHECK (
        suggestion_reason IS NULL OR length(CAST(suggestion_reason AS BLOB)) <= 512
    ),
    empty_reason TEXT CHECK (
        empty_reason IS NULL OR length(CAST(empty_reason AS BLOB)) <= 512
    ),
    observed_at TEXT NOT NULL CHECK (observed_at <> ''),
    expires_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (run_id, proposal_version),
    CHECK (
        (status = 'accepted' AND start IS NOT NULL AND end IS NOT NULL
            AND timezone IS NOT NULL AND suggestion_reason IS NOT NULL
            AND empty_reason IS NULL AND expires_at IS NOT NULL)
        OR (status = 'no_suggestions' AND start IS NULL AND end IS NULL
            AND timezone IS NULL AND suggestion_reason IS NULL
            AND empty_reason IS NOT NULL AND expires_at IS NULL)
    )
);
CREATE TRIGGER IF NOT EXISTS automation_runs_delete_proposal_payloads
AFTER DELETE ON automation_runs
BEGIN
    DELETE FROM automation_proposal_payloads WHERE run_id = OLD.run_id;
END;
CREATE TABLE IF NOT EXISTS automation_calendar_writes (
    run_id TEXT PRIMARY KEY CHECK (run_id <> ''),
    transaction_id TEXT NOT NULL UNIQUE CHECK (length(transaction_id) = 36),
    proposal_version INTEGER NOT NULL CHECK (proposal_version > 0),
    proposal_sha256 TEXT NOT NULL CHECK (length(proposal_sha256) = 64),
    calendar_principal_key TEXT NOT NULL CHECK (length(calendar_principal_key) = 64),
    calendar_id TEXT NOT NULL CHECK (calendar_id = 'primary'),
    start TEXT NOT NULL CHECK (length(CAST(start AS BLOB)) <= 64),
    end TEXT NOT NULL CHECK (length(CAST(end AS BLOB)) <= 64),
    timezone TEXT NOT NULL CHECK (length(CAST(timezone AS BLOB)) <= 128),
    status TEXT NOT NULL CHECK (
        status IN (
            'authorized', 'writing', 'unresolved', 'reconciling',
            'completed', 'failed', 'cancelled'
        )
    ),
    graph_event_id TEXT CHECK (
        graph_event_id IS NULL OR length(CAST(graph_event_id AS BLOB)) BETWEEN 1 AND 512
    ),
    failure_code TEXT CHECK (
        failure_code IS NULL OR length(failure_code) BETWEEN 1 AND 64
    ),
    confirmed_at TEXT NOT NULL,
    submitted_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    CHECK (
        (status = 'completed' AND graph_event_id IS NOT NULL AND completed_at IS NOT NULL)
        OR (status <> 'completed' AND graph_event_id IS NULL AND completed_at IS NULL)
    )
);
CREATE TRIGGER IF NOT EXISTS automation_runs_delete_calendar_writes
AFTER DELETE ON automation_runs
BEGIN
    DELETE FROM automation_calendar_writes WHERE run_id = OLD.run_id;
END;
"""

_CERTIFICATE_LEDGER_TABLES_SQL = (
    """CREATE TABLE IF NOT EXISTS automation_fire_source_identities (
        fire_id TEXT PRIMARY KEY CHECK (length(fire_id) = 36),
        provider TEXT NOT NULL CHECK (provider <> ''),
        account_id TEXT NOT NULL CHECK (account_id <> ''),
        mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
        ),
        message_id TEXT NOT NULL CHECK (message_id <> ''),
        part_id TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS automation_fire_source_identities_immutable
    BEFORE UPDATE ON automation_fire_source_identities
    BEGIN
        SELECT RAISE(ABORT, 'automation fire source identities are immutable');
    END""",
    """CREATE TRIGGER IF NOT EXISTS automation_fires_delete_source_identity
    AFTER DELETE ON automation_fires
    BEGIN
        DELETE FROM automation_fire_source_identities WHERE fire_id = OLD.fire_id;
    END""",
    """CREATE TABLE IF NOT EXISTS certificate_records (
        certificate_id TEXT PRIMARY KEY CHECK (length(certificate_id) = 36),
        provider TEXT NOT NULL CHECK (provider <> ''),
        account_id TEXT NOT NULL CHECK (account_id <> ''),
        mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
        ),
        source_message_id TEXT NOT NULL CHECK (source_message_id <> ''),
        source_part_id TEXT NOT NULL,
        connect_job_id TEXT NOT NULL CHECK (length(connect_job_id) = 36),
        source_display_reference TEXT,
        result_sha256 TEXT NOT NULL CHECK (
            length(result_sha256) = 64 AND result_sha256 NOT GLOB '*[^0-9a-f]*'
        ),
        canonical_result_json BLOB NOT NULL CHECK (
            typeof(canonical_result_json) = 'blob'
            AND length(canonical_result_json) BETWEEN 2 AND 2097152
        ),
        certificate_holder TEXT,
        certificate_holder_provenance_json BLOB,
        insured TEXT,
        insured_provenance_json BLOB,
        producer TEXT,
        producer_provenance_json BLOB,
        review_reasons_json BLOB NOT NULL CHECK (
            typeof(review_reasons_json) = 'blob'
            AND length(review_reasons_json) BETWEEN 2 AND 8192
        ),
        terminal_replay_failure TEXT CHECK (
            terminal_replay_failure IS NULL
            OR terminal_replay_failure IN (
                'CERTIFICATE_RESULT_CONFLICT', 'CERTIFICATE_RESULT_INVALID'
            )
        ),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (
            provider, account_id, mailbox_identity_key,
            source_message_id, source_part_id, connect_job_id
        ),
        CHECK (
            (certificate_holder IS NULL AND certificate_holder_provenance_json IS NULL)
            OR (certificate_holder IS NOT NULL
                AND typeof(certificate_holder_provenance_json) = 'blob')
        ),
        CHECK (
            (insured IS NULL AND insured_provenance_json IS NULL)
            OR (insured IS NOT NULL AND typeof(insured_provenance_json) = 'blob')
        ),
        CHECK (
            (producer IS NULL AND producer_provenance_json IS NULL)
            OR (producer IS NOT NULL AND typeof(producer_provenance_json) = 'blob')
        )
    )""",
    """CREATE TABLE IF NOT EXISTS certificate_policy_rows (
        policy_id TEXT PRIMARY KEY CHECK (length(policy_id) = 36),
        certificate_id TEXT NOT NULL CHECK (length(certificate_id) = 36),
        ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 0 AND 99),
        coverage TEXT,
        coverage_provenance_json BLOB,
        insurer TEXT,
        insurer_provenance_json BLOB,
        policy_number TEXT,
        policy_number_provenance_json BLOB,
        effective_date_iso TEXT,
        effective_date_ambiguous INTEGER CHECK (
            effective_date_ambiguous IS NULL OR effective_date_ambiguous IN (0, 1)
        ),
        effective_date_candidates_json BLOB,
        effective_date_provenance_json BLOB,
        expiration_date_iso TEXT,
        expiration_date_ambiguous INTEGER CHECK (
            expiration_date_ambiguous IS NULL OR expiration_date_ambiguous IN (0, 1)
        ),
        expiration_date_candidates_json BLOB,
        expiration_date_provenance_json BLOB,
        review_reasons_json BLOB NOT NULL CHECK (
            typeof(review_reasons_json) = 'blob'
            AND length(review_reasons_json) BETWEEN 2 AND 8192
        ),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (certificate_id, ordinal),
        CHECK (
            (coverage IS NULL AND coverage_provenance_json IS NULL)
            OR (coverage IS NOT NULL AND typeof(coverage_provenance_json) = 'blob')
        ),
        CHECK (
            (insurer IS NULL AND insurer_provenance_json IS NULL)
            OR (insurer IS NOT NULL AND typeof(insurer_provenance_json) = 'blob')
        ),
        CHECK (
            (policy_number IS NULL AND policy_number_provenance_json IS NULL)
            OR (policy_number IS NOT NULL
                AND typeof(policy_number_provenance_json) = 'blob')
        ),
        CHECK (
            (effective_date_iso IS NULL AND effective_date_ambiguous IS NULL
                AND effective_date_candidates_json IS NULL
                AND effective_date_provenance_json IS NULL)
            OR (effective_date_ambiguous = 0 AND effective_date_iso IS NOT NULL
                AND typeof(effective_date_candidates_json) = 'blob'
                AND typeof(effective_date_provenance_json) = 'blob')
            OR (effective_date_ambiguous = 1 AND effective_date_iso IS NULL
                AND typeof(effective_date_candidates_json) = 'blob'
                AND typeof(effective_date_provenance_json) = 'blob')
        ),
        CHECK (
            (expiration_date_iso IS NULL AND expiration_date_ambiguous IS NULL
                AND expiration_date_candidates_json IS NULL
                AND expiration_date_provenance_json IS NULL)
            OR (expiration_date_ambiguous = 0 AND expiration_date_iso IS NOT NULL
                AND typeof(expiration_date_candidates_json) = 'blob'
                AND typeof(expiration_date_provenance_json) = 'blob')
            OR (expiration_date_ambiguous = 1 AND expiration_date_iso IS NULL
                AND typeof(expiration_date_candidates_json) = 'blob'
                AND typeof(expiration_date_provenance_json) = 'blob')
        )
    )""",
    """CREATE INDEX IF NOT EXISTS idx_certificate_policy_expiration
    ON certificate_policy_rows(expiration_date_iso, certificate_id, ordinal)""",
)


def _ensure_certificate_ledger_schema(db: sqlite3.Connection) -> None:
    for statement in _CERTIFICATE_LEDGER_TABLES_SQL:
        db.execute(statement)
    certificate_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(certificate_records)").fetchall()
    }
    if "terminal_replay_failure" not in certificate_columns:
        db.execute(
            """ALTER TABLE certificate_records ADD COLUMN terminal_replay_failure TEXT
            CHECK (
                terminal_replay_failure IS NULL
                OR terminal_replay_failure IN (
                    'CERTIFICATE_RESULT_CONFLICT', 'CERTIFICATE_RESULT_INVALID'
                )
            )"""
        )
    db.execute(
        """INSERT OR IGNORE INTO automation_fire_source_identities(
            fire_id, provider, account_id, mailbox_identity_key,
            message_id, part_id, created_at
        )
        SELECT fire.fire_id, message.provider, message.account_id,
            message.mailbox_identity_key, fire.message_id, fire.part_id, fire.created_at
        FROM automation_fires AS fire
        JOIN messages AS message ON message.message_id = fire.message_id
        WHERE message.mailbox_identity_key IS NOT NULL"""
    )


def _microsoft_principal_key_v1(
    home_account_id: str,
    tenant_id: str,
    object_id: str,
) -> str:
    value = "\0".join((home_account_id, tenant_id, object_id))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _microsoft_principal_key_v2(home_account_id: str, object_id: str) -> str:
    value = "\0".join(("msal-principal-v2", home_account_id, object_id.casefold()))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _migrate_microsoft_principal_keys_v2(db: sqlite3.Connection) -> None:
    rows = db.execute(
        """SELECT account_id, principal_key, home_account_id, tenant_id, object_id
        FROM microsoft_calendar_grants
        WHERE principal_key IS NOT NULL
            AND home_account_id IS NOT NULL
            AND tenant_id IS NOT NULL
            AND object_id IS NOT NULL"""
    ).fetchall()
    migrations: dict[tuple[str, str], str] = {}
    for row in rows:
        account_id = str(row["account_id"])
        old_key = str(row["principal_key"])
        home_account_id = str(row["home_account_id"])
        tenant_id = str(row["tenant_id"])
        object_id = str(row["object_id"])
        legacy_key = _microsoft_principal_key_v1(
            home_account_id,
            tenant_id,
            object_id,
        )
        new_key = _microsoft_principal_key_v2(home_account_id, object_id)
        if old_key not in {legacy_key, new_key}:
            continue
        source = (account_id, legacy_key)
        previous = migrations.setdefault(source, new_key)
        if previous != new_key:
            raise RuntimeError("Microsoft calendar grants contain conflicting principal identities")

    _rewrite_microsoft_principal_keys(db, migrations)


def _rewrite_microsoft_principal_keys(
    db: sqlite3.Connection,
    migrations: dict[tuple[str, str], str],
) -> None:
    if not migrations:
        return

    db.execute("DROP TRIGGER IF EXISTS automation_events_no_update")
    for (account_id, old_key), new_key in sorted(migrations.items()):
        run_ids = [
            str(row["run_id"])
            for row in db.execute(
                """SELECT run_id FROM automation_runs
                WHERE provider = 'microsoft365' AND account_id = ?
                    AND calendar_principal_key = ?""",
                (account_id, old_key),
            ).fetchall()
        ]
        for run_id in run_ids:
            db.execute(
                """UPDATE automation_events SET calendar_principal_key = ?
                WHERE run_id = ? AND calendar_principal_key = ?""",
                (new_key, run_id, old_key),
            )
            db.execute(
                """UPDATE automation_calendar_writes SET calendar_principal_key = ?
                WHERE run_id = ? AND calendar_principal_key = ?""",
                (new_key, run_id, old_key),
            )
        db.execute(
            """UPDATE automation_runs SET calendar_principal_key = ?
            WHERE provider = 'microsoft365' AND account_id = ?
                AND calendar_principal_key = ?""",
            (new_key, account_id, old_key),
        )
        db.execute(
            """UPDATE microsoft_calendar_windows SET principal_key = ?
            WHERE account_id = ? AND principal_key = ?""",
            (new_key, account_id, old_key),
        )
        db.execute(
            """UPDATE microsoft_calendar_grants SET principal_key = ?
            WHERE account_id = ? AND principal_key = ?""",
            (new_key, account_id, old_key),
        )
    db.execute(
        """CREATE TRIGGER automation_events_no_update
        BEFORE UPDATE ON automation_events
        BEGIN
            SELECT RAISE(ABORT, 'automation_events are immutable');
        END"""
    )


@dataclass(frozen=True)
class AnalysisRequest:
    request_id: str
    context_at: str
    body_char_limit: int


@dataclass(frozen=True)
class CalendarGrant:
    account_id: str
    profile: str
    state: str
    principal_key: str | None
    home_account_id: str | None
    tenant_id: str | None
    object_id: str | None
    email_address: str | None
    updated_at: str


@dataclass(frozen=True)
class CalendarWindow:
    account_id: str
    principal_key: str
    window_start: str
    window_end: str
    cursor: str
    updated_at: str


@dataclass(frozen=True)
class CalendarEventProjection:
    event_id: str
    subject: str
    start_date_time: str
    start_time_zone: str
    end_date_time: str
    end_time_zone: str
    is_all_day: bool
    location: str


@dataclass(frozen=True)
class CalendarEventMutation:
    event_id: str
    event: CalendarEventProjection | None


@dataclass(frozen=True)
class PurgeOutcome:
    messages: int
    automation_review_required: int


@dataclass(frozen=True)
class AutomationRun:
    run_id: str
    provider: str
    account_id: str
    calendar_principal_key: str
    source_message_key: str
    automation_id: str
    automation_version: int
    extraction_schema_version: int
    state: str
    state_version: int
    failure_code: str | None
    source_content_sha256: str | None
    extraction_context_at: str | None
    extraction_timezone: str | None
    extraction_body_char_limit: int | None
    current_payload_id: str | None
    current_payload_sha256: str | None
    review_notified_at: str | None
    expires_at: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AutomationEvent:
    event_id: str
    run_id: str
    sequence_no: int
    previous_state: str | None
    next_state: str
    state_version: int
    automation_id: str
    automation_version: int
    extraction_schema_version: int
    calendar_principal_key: str
    transition_kind: str
    failure_code: str | None
    payload_id: str | None
    payload_sha256: str | None
    decision: str | None
    transaction_id: str | None
    graph_event_id: str | None
    created_at: str


@dataclass(frozen=True)
class AutomationExtractionPayload:
    payload_id: str
    run_id: str
    attempt_no: int
    request_id: str
    status: str
    source_content_sha256: str
    context_at: str
    timezone: str
    body_char_limit: int
    organizer_address: str | None
    failure_count: int
    next_retry_at: str | None
    last_error_code: str | None
    result_sha256: str | None
    result_json: bytes | None
    violations_json: bytes | None
    created_at: str
    completed_at: str | None


@dataclass(frozen=True)
class AutomationProposalPayload:
    payload_id: str
    run_id: str
    proposal_version: int
    status: str
    request_sha256: str
    proposal_sha256: str
    subject: str
    attendees_json: bytes
    start: str | None
    end: str | None
    timezone: str | None
    suggestion_reason: str | None
    empty_reason: str | None
    observed_at: str
    expires_at: str | None
    created_at: str

    @property
    def attendees(self) -> tuple[str, ...]:
        value = json.loads(self.attendees_json)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise RuntimeError("Stored automation proposal attendees are invalid")
        return tuple(value)


@dataclass(frozen=True)
class AutomationWork:
    run: AutomationRun
    message_id: str
    provider_message_id: str
    sender: str
    sender_name: str | None
    subject: str
    received_at: str
    organizer_address: str
    extraction_organizer_address: str | None
    source_mailbox_identity_key: str | None = None


@dataclass(frozen=True)
class AutomationProposalWork:
    run: AutomationRun
    message_id: str
    subject: str
    organizer_address: str
    extraction_payload: AutomationExtractionPayload


@dataclass(frozen=True)
class AutomationCalendarWrite:
    run_id: str
    transaction_id: str
    proposal_version: int
    proposal_sha256: str
    calendar_principal_key: str
    calendar_id: str
    start: str
    end: str
    timezone: str
    status: str
    graph_event_id: str | None
    failure_code: str | None
    confirmed_at: str
    submitted_at: str | None
    completed_at: str | None
    updated_at: str


class AutomationCalendarWriteStateChanged(RuntimeError):
    """A caller selected an admission whose run advanced before its handoff."""


def automation_source_loss_requires_review(cause: object) -> bool:
    """Only an explicitly persisted deliberate unfollow suppresses review."""
    return cause != "thread_unfollowed"


@dataclass(frozen=True)
class AutomationCalendarWriteCancelled:
    """The exact terminal admission, including replay after its current row is replaced."""

    run: AutomationRun
    outcome: dict[str, object]


def calendar_write_outcome(
    run: AutomationRun | sqlite3.Row,
    write: AutomationCalendarWrite | sqlite3.Row,
) -> dict[str, object]:
    """Content-free projection for a current write or immutable cancellation event."""
    run_values = asdict(run) if isinstance(run, AutomationRun) else run
    values = asdict(write) if isinstance(write, AutomationCalendarWrite) else write
    return {
        "run_id": run_values["run_id"],
        "state_version": run_values["state_version"],
        "transaction_id": values["transaction_id"],
        "status": values["status"],
        "failure_code": values["failure_code"],
        "graph_event_id": values["graph_event_id"],
    }


@dataclass(frozen=True)
class AutomationCalendarWriteWork:
    run: AutomationRun
    proposal: AutomationProposalPayload | None
    write: AutomationCalendarWrite


@dataclass(frozen=True)
class AutomationRuleSummary:
    rule_id: str
    version: int
    enabled: bool
    system: bool
    valid: bool
    name: str | None
    invalid_reason: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AutomationRuleDetail:
    summary: AutomationRuleSummary
    definition: dict[str, object] | None
    selection: dict[str, object] | None = None


@dataclass(frozen=True)
class AutomationFire:
    fire_id: str
    event_id: str
    rule_id: str
    rule_version: int
    message_id: str
    part_id: str
    action_kind: str
    state: str
    state_version: int
    reason: str | None
    current_attempt_no: int
    job_id: str | None
    prepared_identity_sha256: str | None
    prepared_identity_json: bytes | None
    confirmed: bool
    pending_since: str | None
    authorized_pending_seconds: int
    created_at: str
    updated_at: str
    source_kind: Literal["attachment", "message_body"] = "attachment"


@dataclass(frozen=True)
class AutomationFireAttempt:
    fire_id: str
    attempt_no: int
    dispatch_request_id: str
    job_id: str | None
    created_at: str


class AutomationRuleNotFound(KeyError):
    """The requested live rule identity does not exist."""


class AutomationRuleStale(RuntimeError):
    """A mutation did not name the current rule version."""


class AutomationRuleLimitExceeded(RuntimeError):
    """The live non-deleted rule cap has been reached."""


class AutomationRuleSystemProtected(RuntimeError):
    """A system-owned rule cannot be edited or deleted."""


class VendorAddressConflict(RuntimeError):
    """An address already belongs to another vendor (contract D-vendor uniqueness)."""

    def __init__(self, address: str, vendor_name: str):
        super().__init__(f"{address} already belongs to vendor {vendor_name}")
        self.vendor_name = vendor_name


class MailboxIdentityChanged(RuntimeError):
    """A polling or mutation session no longer owns the active mailbox key."""


class AutomationSourceChanged(RuntimeError):
    """A recoverable automation source no longer matches its first extraction input."""


def _automation_run(row: sqlite3.Row) -> AutomationRun:
    return AutomationRun(**dict(row))


def _automation_fire(row: sqlite3.Row) -> AutomationFire:
    prepared = row["prepared_identity_json"]
    return AutomationFire(
        fire_id=str(row["fire_id"]),
        event_id=str(row["event_id"]),
        rule_id=str(row["rule_id"]),
        rule_version=int(row["rule_version"]),
        message_id=str(row["message_id"]),
        part_id=str(row["part_id"]),
        action_kind=str(row["action_kind"]),
        state=str(row["state"]),
        state_version=int(row["state_version"]),
        reason=row["reason"],
        current_attempt_no=int(row["current_attempt_no"]),
        job_id=row["job_id"],
        prepared_identity_sha256=row["prepared_identity_sha256"],
        prepared_identity_json=bytes(prepared) if prepared is not None else None,
        confirmed=bool(row["confirmed"]),
        pending_since=row["pending_since"],
        authorized_pending_seconds=int(row["authorized_pending_seconds"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        source_kind="message_body" if row["lead_fire_id"] is not None else "attachment",
    )


def _insert_automation_fire(
    db: sqlite3.Connection,
    *,
    fire_id: str,
    request_id: str,
    event_id: str,
    rule_id: str,
    rule_version: int,
    message_id: str,
    part_id: str,
    provider: str,
    account_id: str,
    mailbox_identity_key: str,
    stamp: str,
) -> None:
    db.execute(
        """INSERT INTO automation_fires(
            fire_id, event_id, rule_id, rule_version, message_id, part_id,
            action_kind, state, state_version, pending_since, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'connect.invoke', 'pending_dispatch', 1, ?, ?, ?)""",
        (fire_id, event_id, rule_id, rule_version, message_id, part_id, stamp, stamp, stamp),
    )
    db.execute(
        """INSERT INTO automation_fire_source_identities(
            fire_id, provider, account_id, mailbox_identity_key, message_id, part_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (fire_id, provider, account_id, mailbox_identity_key, message_id, part_id, stamp),
    )
    db.execute(
        """INSERT INTO automation_fire_attempts(
            fire_id, attempt_no, dispatch_request_id, created_at
        ) VALUES (?, 1, ?, ?)""",
        (fire_id, request_id, stamp),
    )


def _current_lead_body_source(
    db: sqlite3.Connection, message_id: str, rule_id: str, rule_version: int
) -> tuple[LeadBodyRule, str]:
    if not removal.CONTENT.message_available(db, message_id):
        raise LeadCaptureUnavailable("lead source is unavailable")
    row = db.execute(
        """SELECT m.provider, m.account_id, m.mailbox_identity_key, m.provider_message_id,
                  m.sender, m.admission_kind, m.admission_selector_id,
                  v.definition_json, v.definition_sha256
        FROM messages AS m
        JOIN mail_accounts AS a ON a.provider = m.provider AND a.account_id = m.account_id
            AND a.mailbox_identity_key = m.mailbox_identity_key
        JOIN automation_rules AS r ON r.rule_id = ? AND r.current_version = ?
        JOIN automation_rule_versions AS v
            ON v.rule_id = r.rule_id AND v.version = r.current_version
        WHERE m.message_id = ? AND r.enabled = 1 AND r.deleted = 0 AND v.kind = 'definition'
            AND v.scope_mailbox_identity_key = m.mailbox_identity_key""",
        (rule_id, rule_version, message_id),
    ).fetchone()
    if row is None:
        raise LeadCaptureUnavailable("lead rule or mailbox is no longer current")
    encoded = bytes(row["definition_json"])
    try:
        rule = LeadBodyRule.model_validate_json(encoded)
    except ValidationError:
        raise LeadCaptureUnavailable("lead rule is invalid") from None
    if (
        hashlib.sha256(encoded).hexdigest() != row["definition_sha256"]
        or canonical_rule_definition(rule) != encoded
        or (row["provider"], row["account_id"], row["mailbox_identity_key"], row["sender"])
        != (rule.provider, rule.account_id, rule.mailbox_identity_key, rule.sender)
        or row["admission_kind"] != "exact_sender"
        or row["admission_selector_id"] != exact_sender_selector_id(rule.sender)
    ):
        raise LeadCaptureUnavailable("lead source does not match its selected rule")
    return rule, str(row["provider_message_id"])


def _automation_event(row: sqlite3.Row) -> AutomationEvent:
    return AutomationEvent(**dict(row))


def _automation_extraction_payload(row: sqlite3.Row) -> AutomationExtractionPayload:
    return AutomationExtractionPayload(**dict(row))


def _automation_proposal_payload(row: sqlite3.Row) -> AutomationProposalPayload:
    return AutomationProposalPayload(**dict(row))


def _automation_calendar_write(row: sqlite3.Row) -> AutomationCalendarWrite:
    return AutomationCalendarWrite(**dict(row))


def _append_automation_event(
    db: sqlite3.Connection,
    *,
    run_id: str,
    sequence_no: int,
    previous_state: str | None,
    next_state: str,
    state_version: int,
    automation_id: str,
    automation_version: int,
    extraction_schema_version: int,
    calendar_principal_key: str,
    transition_kind: str,
    failure_code: str | None,
    created_at: str,
    payload_id: str | None = None,
    payload_sha256: str | None = None,
    decision: str | None = None,
    transaction_id: str | None = None,
    graph_event_id: str | None = None,
) -> None:
    db.execute(
        """INSERT INTO automation_events(
            event_id, run_id, sequence_no, previous_state, next_state, state_version,
            automation_id, automation_version, extraction_schema_version,
            calendar_principal_key, transition_kind, failure_code, payload_id,
            payload_sha256, decision, transaction_id, graph_event_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            run_id,
            sequence_no,
            previous_state,
            next_state,
            state_version,
            automation_id,
            automation_version,
            extraction_schema_version,
            calendar_principal_key,
            transition_kind,
            failure_code,
            payload_id,
            payload_sha256,
            decision,
            transaction_id,
            graph_event_id,
            created_at,
        ),
    )


def _admit_scheduling_automation(
    db: sqlite3.Connection,
    *,
    provider: str,
    account_id: str,
    calendar_principal_key: str,
    provider_message_id: str,
    mailbox_identity_key: str,
    created_at: str,
    expires_at: str,
) -> None:
    source_message_key = _message_suppression_key(
        provider,
        account_id,
        provider_message_id,
        mailbox_identity_key,
    )
    run_id = str(uuid.uuid4())
    inserted = db.execute(
        """INSERT INTO automation_runs(
            run_id, provider, account_id, calendar_principal_key, source_message_key,
            automation_id, automation_version, extraction_schema_version,
            state, state_version, failure_code, expires_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'detected', 1, NULL, ?, ?, ?)
        ON CONFLICT(
            provider, account_id, source_message_key, automation_id, automation_version
        ) DO NOTHING""",
        (
            run_id,
            provider,
            account_id,
            calendar_principal_key,
            source_message_key,
            SCHEDULING_AUTOMATION_ID,
            SCHEDULING_AUTOMATION_VERSION,
            SCHEDULING_EXTRACTION_SCHEMA_VERSION,
            expires_at,
            created_at,
            created_at,
        ),
    )
    if inserted.rowcount != 1:
        return
    db.execute(
        """INSERT INTO automation_run_source_identities(run_id, mailbox_identity_key)
        VALUES (?, ?)""",
        (run_id, mailbox_identity_key),
    )
    _append_automation_event(
        db,
        run_id=run_id,
        sequence_no=0,
        previous_state=None,
        next_state="detected",
        state_version=1,
        automation_id=SCHEDULING_AUTOMATION_ID,
        automation_version=SCHEDULING_AUTOMATION_VERSION,
        extraction_schema_version=SCHEDULING_EXTRACTION_SCHEMA_VERSION,
        calendar_principal_key=calendar_principal_key,
        transition_kind="detected",
        failure_code=None,
        created_at=created_at,
    )


_CALENDAR_PENDING_STATES = frozenset({
    "detected", "extracting", "proposing", "awaiting_confirmation",
})
_CALENDAR_REVIEW_STATES = frozenset({"manual_review", "ambiguous"})


def _cancel_automation_source(
    db: sqlite3.Connection,
    row: sqlite3.Row | dict,
    *,
    updated_at: str,
    cause: Literal["source_unavailable", "thread_unfollowed"],
) -> bool:
    """Atomically invalidate preparation and cancel only an unsubmitted admission."""
    run_id = str(row["run_id"])
    db.execute(
        "DELETE FROM automation_extraction_payloads WHERE run_id = ?",
        (run_id,),
    )
    db.execute(
        "DELETE FROM automation_proposal_payloads WHERE run_id = ?",
        (run_id,),
    )
    previous_state = str(row["state"])
    if (previous_state not in _CALENDAR_PENDING_STATES | {"write_authorized"}
        and not (cause == "thread_unfollowed" and previous_state in _CALENDAR_REVIEW_STATES)):
        return False
    previous_version = int(row["state_version"])
    next_version = previous_version + 1
    if previous_state == "write_authorized":
        cancelled = db.execute(
            """UPDATE automation_calendar_writes SET status = 'cancelled',
                failure_code = ?, updated_at = ?
            WHERE run_id = ? AND status = 'authorized'""",
            (cause, updated_at, run_id),
        )
        if cancelled.rowcount != 1:
            raise RuntimeError("Automation source cleanup lost its write-state race")
    changed = db.execute(
        """UPDATE automation_runs SET
            state = 'source_unavailable', state_version = ?,
            failure_code = 'source_unavailable', review_notified_at = ?,
            updated_at = ?
        WHERE run_id = ? AND state = ? AND state_version = ?""",
        (
            next_version,
            None if automation_source_loss_requires_review(cause) else updated_at,
            updated_at,
            run_id,
            previous_state,
            previous_version,
        ),
    )
    if changed.rowcount != 1:
        raise RuntimeError("Automation source cleanup lost its expected-state race")
    _append_automation_event(
        db,
        run_id=run_id,
        sequence_no=next_version - 1,
        previous_state=previous_state,
        next_state="source_unavailable",
        state_version=next_version,
        automation_id=str(row["automation_id"]),
        automation_version=int(row["automation_version"]),
        extraction_schema_version=int(row["extraction_schema_version"]),
        calendar_principal_key=str(row["calendar_principal_key"]),
        transition_kind="source_unavailable",
        failure_code=cause,
        created_at=updated_at,
        payload_id=(
            str(row["current_payload_id"]) if row["current_payload_id"] is not None else None
        ),
        payload_sha256=(
            str(row["current_payload_sha256"])
            if row["current_payload_sha256"] is not None
            else None
        ),
        transaction_id=(
            str(row["transaction_id"])
            if previous_state == "write_authorized" and row["transaction_id"] is not None
            else None
        ),
    )
    return True


def _automation_message_binding_sql(run: str, identity: str, message: str) -> str:
    """Bind a live physical source to its immutable automation admission."""
    return f"""{message}.provider={run}.provider AND {message}.account_id={run}.account_id
        AND (
            ({identity}.mailbox_identity_key IS NOT NULL
             AND {message}.mailbox_identity_key={identity}.mailbox_identity_key
             AND message_source_key({message}.provider,{message}.account_id,
                    {message}.provider_message_id,{message}.mailbox_identity_key)
                    ={run}.source_message_key)
            OR ({identity}.mailbox_identity_key IS NULL
                AND {message}.mailbox_identity_key IS NULL
                AND message_source_key({message}.provider,{message}.account_id,
                        {message}.provider_message_id)={run}.source_message_key)
        )"""


def _calendar_unfollow_lineage_sql(event: str) -> str:
    """The durable cause shared by alias recovery and fresh preparation."""
    return f"""{event}.next_state='source_unavailable'
        AND {event}.transition_kind='source_unavailable'
        AND {event}.failure_code='thread_unfollowed'"""


def _calendar_unfollow_candidate_sql(run: str, write: str) -> str:
    """Only a still-pending admission or an authorized write can be revoked."""
    pending = ",".join(
        f"'{state}'" for state in sorted(_CALENDAR_PENDING_STATES | _CALENDAR_REVIEW_STATES)
    )
    return f"""({run}.state IN (
        {pending}
    ) OR ({run}.state='write_authorized' AND {write}.status='authorized'))"""


def _scheduling_source_join_sql(run: str, identity: str, source: str, logical: str) -> str:
    """Resolve the physical admission before its current logical owner.

    Ordinary duplicate runs remain suppressed. An unfollowed
    admission retains its explicit fresh-consent lifecycle after coalescing;
    immutable evidence keeps that identity usable after its current state changes.
    The canonical run wins if present; otherwise the oldest admitted alias owns
    recovery, with run_id as a stable tie-breaker independent of mutable state.
    """
    return f"""JOIN messages {source}
        ON {_automation_message_binding_sql(run, identity, source)}
        JOIN logical_messages {logical}
          ON {logical}.message_id=COALESCE({source}.logical_of,{source}.message_id)
         AND ({source}.logical_of IS NULL OR (
             NOT EXISTS (
                 SELECT 1 FROM automation_runs canonical_run
                 LEFT JOIN automation_run_source_identities canonical_identity
                   ON canonical_identity.run_id=canonical_run.run_id
                 WHERE {_automation_message_binding_sql(
                     "canonical_run", "canonical_identity", logical
                 )}
             )
             AND {run}.run_id=(
                 SELECT candidate.run_id FROM automation_runs candidate
                 LEFT JOIN automation_run_source_identities candidate_identity
                   ON candidate_identity.run_id=candidate.run_id
                 JOIN messages candidate_source ON {_automation_message_binding_sql(
                     "candidate", "candidate_identity", "candidate_source"
                 )}
                 WHERE candidate_source.logical_of={logical}.message_id
                   AND EXISTS (
                       SELECT 1 FROM automation_events lineage
                       WHERE lineage.run_id=candidate.run_id
                         AND {_calendar_unfollow_lineage_sql('lineage')}
                   )
                 ORDER BY candidate.created_at,candidate.run_id LIMIT 1
             )
         ))"""


def _automation_run_for_message(
    db: sqlite3.Connection,
    message_id: str,
    *,
    with_calendar_write: bool = False,
) -> sqlite3.Row | None:
    record_eligible = removal.RECORD.available_sql("m") if removal.has_schema(db) else "1"
    columns = "r.*"
    calendar_join = ""
    if with_calendar_write:
        columns = (
            "r.run_id,r.state,r.state_version,w.transaction_id,w.status,w.failure_code,"
            "w.graph_event_id"
        )
        calendar_join = "JOIN automation_calendar_writes w ON w.run_id=r.run_id"
    row = db.execute(
        f"""SELECT {columns} FROM automation_runs AS r
        {calendar_join}
        LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
        {_scheduling_source_join_sql("r", "i", "source", "m")}
        WHERE m.message_id = ? AND ({record_eligible})""",
        (message_id,),
    ).fetchone()
    return row


def _calendar_write_outcome_for_message(
    db: sqlite3.Connection,
    message_id: str,
) -> dict[str, object] | None:
    # Resolve source/RECORD binding and both ledger rows in one SQLite snapshot.
    row = _automation_run_for_message(db, message_id, with_calendar_write=True)
    if row is None:
        return None
    if row["status"] == "cancelled" and row["state"] in {"manual_review", "ambiguous"}:
        # A fresh payload-less review supersedes the prior cancelled admission.
        return None
    return calendar_write_outcome(row, row)


def _calendar_proposal_generation(
    db: sqlite3.Connection,
    run_id: str,
    *,
    before_state_version: int | None = None,
) -> int:
    """Proposal generations survive payload cleanup in their immutable transitions."""
    return int(
        db.execute(
            """SELECT COUNT(*) FROM automation_events WHERE run_id=?
        AND previous_state='proposing' AND next_state IN ('awaiting_confirmation','manual_review')
        AND (? IS NULL OR state_version<?)""",
            (run_id, before_state_version, before_state_version),
        ).fetchone()[0]
    )


def _cancelled_calendar_admission(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    confirmed_version: int,
    *,
    proposal_sha256: str | None = None,
    proposal_version: int | None = None,
) -> AutomationCalendarWriteCancelled | None:
    # Immutable adjacent events prove this particular confirmed admission was
    # cancelled before handoff, even after payload deletion or a fresh approval.
    event = db.execute(
        """SELECT c.transaction_id, c.failure_code, c.state_version, c.created_at,
            c.automation_id, c.automation_version, c.extraction_schema_version,
            c.calendar_principal_key, c.payload_id, c.payload_sha256,
            'cancelled' AS status, NULL AS graph_event_id
        FROM automation_events a JOIN automation_events c
          ON c.run_id=a.run_id AND c.state_version=a.state_version+1
         AND c.transaction_id=a.transaction_id
        WHERE a.run_id=? AND a.state_version=? AND a.decision='confirmed'
          AND a.previous_state='awaiting_confirmation' AND a.next_state='write_authorized'
          AND a.transition_kind='write_authorized'
          AND c.previous_state='write_authorized' AND c.next_state='source_unavailable'
          AND c.transition_kind='source_unavailable'
          AND c.failure_code IN ('source_unavailable','thread_unfollowed')
          AND (? IS NULL OR a.payload_sha256=?)""",
        (row["run_id"], confirmed_version, proposal_sha256, proposal_sha256),
    ).fetchone()
    if event is None:
        return None
    if proposal_version is not None and proposal_version != _calendar_proposal_generation(
        db,
        str(row["run_id"]),
        before_state_version=confirmed_version,
    ):
        return None
    current = db.execute(
        "SELECT transaction_id,status,failure_code FROM automation_calendar_writes WHERE run_id=?",
        (row["run_id"],),
    ).fetchone()
    if current is None or (
        current["transaction_id"] == event["transaction_id"]
        and (current["status"] != "cancelled" or current["failure_code"] != event["failure_code"])
    ):
        raise RuntimeError("Cancelled automation admission ledger is inconsistent")
    run = replace(
        _automation_run(row),
        state="source_unavailable",
        state_version=int(event["state_version"]),
        failure_code="source_unavailable",
        automation_id=str(event["automation_id"]),
        automation_version=int(event["automation_version"]),
        extraction_schema_version=int(event["extraction_schema_version"]),
        calendar_principal_key=str(event["calendar_principal_key"]),
        # No immutable extraction context was retained after content cleanup.
        # A replay is a terminal historical projection, never current consent.
        source_content_sha256=None,
        extraction_context_at=None,
        extraction_timezone=None,
        extraction_body_char_limit=None,
        current_payload_id=event["payload_id"],
        current_payload_sha256=event["payload_sha256"],
        review_notified_at=(
            None
            if automation_source_loss_requires_review(event["failure_code"])
            else str(event["created_at"])
        ),
        updated_at=str(event["created_at"]),
    )
    return AutomationCalendarWriteCancelled(run, calendar_write_outcome(run, event))


def _mark_automation_sources_unavailable(
    db: sqlite3.Connection,
    message_ids: Sequence[str],
    *,
    updated_at: str,
    cause: Literal["source_unavailable", "thread_unfollowed"],
) -> int:
    if cause not in {"source_unavailable", "thread_unfollowed"}:
        raise ValueError("Unknown automation source invalidation cause")
    if not message_ids:
        return 0
    for message_id in message_ids:
        _execute_transactional_script(
            db, _CONNECT_SOURCE_UNAVAILABLE_SQL.format(message_id="?"), (message_id,)
        )
    transitioned = 0
    for offset in range(0, len(message_ids), AUTOMATION_CLEANUP_CHUNK_SIZE):
        chunk = message_ids[offset : offset + AUTOMATION_CLEANUP_CHUNK_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        runs = db.execute(
            f"""SELECT r.run_id, r.automation_id, r.automation_version,
                r.extraction_schema_version, r.calendar_principal_key, r.state,
                r.state_version, r.current_payload_id, r.current_payload_sha256,
                w.transaction_id
            FROM automation_runs AS r
            LEFT JOIN automation_calendar_writes AS w ON w.run_id = r.run_id
            LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
            JOIN messages AS m ON {_automation_message_binding_sql("r", "i", "m")}
            WHERE m.message_id IN ({placeholders})
            ORDER BY r.run_id""",
            tuple(chunk),
        ).fetchall()
        for row in runs:
            transitioned += _cancel_automation_source(db, row, updated_at=updated_at, cause=cause)
    return transitioned


def _purge_expired_automation_tombstones(
    db: sqlite3.Connection,
    *,
    now: str,
) -> None:
    rows = db.execute(
        """SELECT run_id FROM automation_runs
        WHERE state NOT IN ('writing', 'reconciling')
          AND (
              aware_iso_epoch(expires_at) IS NULL
              OR aware_iso_epoch(expires_at) <= aware_iso_epoch(?)
          )
        ORDER BY run_id""",
        (now,),
    ).fetchall()
    run_ids = [str(row["run_id"]) for row in rows]
    for offset in range(0, len(run_ids), AUTOMATION_CLEANUP_CHUNK_SIZE):
        chunk = run_ids[offset : offset + AUTOMATION_CLEANUP_CHUNK_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        db.execute(
            f"DELETE FROM automation_runs WHERE run_id IN ({placeholders})",
            tuple(chunk),
        )
        db.execute(
            f"DELETE FROM automation_events WHERE run_id IN ({placeholders})",
            tuple(chunk),
        )


@dataclass(frozen=True)
class PendingMessage:
    message_id: str
    provider: str
    account_id: str
    provider_message_id: str
    thread_id: str | None
    sender: str
    sender_name: str | None
    subject: str
    received_at: str
    attempts: int
    fallback_notified_at: str | None
    analysis_request_id: str | None
    analysis_context_at: str | None
    analysis_body_char_limit: int | None
    mailbox_identity_key: str | None = None


@dataclass(frozen=True)
class AnalyzedMessage:
    message_id: str
    sender: str
    sender_name: str | None
    subject: str
    received_at: str
    attempts: int
    fallback_notified_at: str | None
    category: str
    priority: str
    summary: str
    action_required: int
    suggested_action: str | None
    deadline_text: str | None
    deadline_iso: str | None
    confidence: float
    analysis_body_chars: int | None
    analysis_body_source_chars: int | None


@dataclass(frozen=True)
class NotificationIntent:
    subject_type: str
    subject_id: str
    revision: str
    message_id: str
    kind: str
    sender: str
    sender_name: str | None
    subject: str
    analysis_at: str | None
    priority: str | None
    summary: str | None
    suggested_action: str | None
    deadline_iso: str | None
    last_error: str | None
    analysis_body_chars: int | None
    analysis_body_source_chars: int | None


@dataclass(frozen=True)
class MessageSource:
    message_id: str
    provider: str
    account_id: str
    provider_message_id: str
    received_at: str
    discovered_at: str
    mailbox_identity_key: str | None = None


@dataclass(frozen=True)
class MailAccount:
    provider: str
    account_id: str
    display_name: str
    address: str | None
    active: bool
    created_at: str
    updated_at: str
    mailbox_identity_key: str | None = None
    legacy_identity_status: str = "unresolved"
    legacy_identity_key: str | None = None


@dataclass(frozen=True)
class GmailLabelSelectorSet:
    provider: str
    account_id: str
    current_mailbox_identity_key: str = field(repr=False)
    revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class GmailLabelSelector:
    selector_id: str
    provider: str
    account_id: str
    mailbox_identity_key: str = field(repr=False)
    label_id: str
    selected_display_name: str
    created_at: str


@dataclass(frozen=True)
class GmailLabelSelectorValidation:
    selector_id: str
    label_id: str
    status: str
    display_name: str


@dataclass(frozen=True)
class GmailLabelValidationSnapshot:
    provider: str
    account_id: str
    mailbox_identity_key: str = field(repr=False)
    selector_revision: int
    validated_at: str
    catalog_state: str
    selectors: tuple[GmailLabelSelectorValidation, ...]


@dataclass(frozen=True)
class GmailLabelSelectorSnapshot:
    selector_id: str
    label_id: str
    display_name: str


@dataclass(frozen=True)
class AdmissionProvenance:
    kind: str
    selector_id: str
    display_name: str | None
    mailbox_identity_key: str = field(repr=False)
    admitted_at: str


@dataclass(frozen=True)
class GmailRecoveryMessage:
    message_id: str
    thread_id: str | None
    sender: str
    sender_name: str | None
    subject: str
    received_at: str
    # Thread view M2.1: what polling also stores (contract D-identity, D-scope).
    rfc_message_id: str | None = None
    reply_ids: tuple[str, ...] = ()
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    locations: frozenset[str] = frozenset()
    capture_timezone: str | None = None
    # Whether every admitted folder was in scope at the fetch (D-ops gates Sent).
    scope_complete: bool = True


@dataclass(frozen=True)
class GmailRecoveryState:
    provider: str
    account_id: str
    mailbox_identity_key: str = field(repr=False)
    selector_revision: int
    sender_snapshot: tuple[tuple[str, str | None], ...]
    selector_snapshot: tuple[GmailLabelSelectorSnapshot, ...]
    recovery_after_exclusive_epoch: int
    recovery_before_exclusive_epoch: int
    retention_cutoff: str
    replacement_history_cursor: str
    page_token: str | None
    current_page_ids: tuple[str, ...]
    page_loaded: bool
    next_index: int
    page_count: int
    terminal_candidate_count: int
    invalid_page_token_count: int
    consecutive_retry_count: int
    state: str
    failure_code: str | None
    next_retry_at: str | None
    created_at: str
    updated_at: str
    # The folder scope the saved page belongs to (mailbox.folder_scope_key); a page
    # token is never reused against a query of another scope.
    query_scope: str = FULL_FOLDER_SCOPE


def _mail_account(row: sqlite3.Row) -> MailAccount:
    return MailAccount(
        provider=str(row["provider"]),
        account_id=str(row["account_id"]),
        display_name=str(row["display_name"]),
        address=str(row["address"]) if row["address"] is not None else None,
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        mailbox_identity_key=(
            str(row["mailbox_identity_key"]) if row["mailbox_identity_key"] is not None else None
        ),
        legacy_identity_status=str(row["legacy_identity_status"]),
        legacy_identity_key=(
            str(row["legacy_identity_key"]) if row["legacy_identity_key"] is not None else None
        ),
    )


def _gmail_label_selector_set(row: sqlite3.Row) -> GmailLabelSelectorSet:
    return GmailLabelSelectorSet(
        provider=str(row["provider"]),
        account_id=str(row["account_id"]),
        current_mailbox_identity_key=str(row["current_mailbox_identity_key"]),
        revision=int(row["revision"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _gmail_label_selector(row: sqlite3.Row) -> GmailLabelSelector:
    return GmailLabelSelector(
        selector_id=str(row["selector_id"]),
        provider=str(row["provider"]),
        account_id=str(row["account_id"]),
        mailbox_identity_key=str(row["mailbox_identity_key"]),
        label_id=str(row["label_id"]),
        selected_display_name=str(row["selected_display_name"]),
        created_at=str(row["created_at"]),
    )


def _gmail_recovery_state(row: sqlite3.Row) -> GmailRecoveryState:
    page_ids = decode_gmail_recovery_page(row["current_page_ids_json"])
    page_loaded = bool(row["page_loaded"])
    next_index = int(row["next_index"])
    if (not page_loaded and (page_ids or next_index != 0)) or next_index > len(page_ids):
        raise RuntimeError("gmail recovery page state is invalid")
    page_token = str(row["page_token"]) if row["page_token"] is not None else None
    if page_token is not None and not within_utf8_bytes(
        page_token, MAX_GMAIL_RECOVERY_PAGE_TOKEN_BYTES
    ):
        raise RuntimeError("gmail recovery page token is invalid")
    return GmailRecoveryState(
        provider=str(row["provider"]),
        account_id=str(row["account_id"]),
        mailbox_identity_key=str(row["mailbox_identity_key"]),
        selector_revision=int(row["selector_revision"]),
        sender_snapshot=decode_gmail_sender_snapshot(row["sender_snapshot_json"]),
        selector_snapshot=decode_gmail_selector_snapshot(row["selector_snapshot_json"]),
        recovery_after_exclusive_epoch=int(row["recovery_after_exclusive_epoch"]),
        recovery_before_exclusive_epoch=int(row["recovery_before_exclusive_epoch"]),
        retention_cutoff=_validate_utc_timestamp(
            row["retention_cutoff"], field="gmail recovery retention cutoff"
        ),
        replacement_history_cursor=str(row["replacement_history_cursor"]),
        page_token=page_token,
        current_page_ids=page_ids,
        page_loaded=page_loaded,
        next_index=next_index,
        page_count=int(row["page_count"]),
        terminal_candidate_count=int(row["terminal_candidate_count"]),
        invalid_page_token_count=int(row["invalid_page_token_count"]),
        query_scope=str(row["query_scope"]),
        consecutive_retry_count=int(row["consecutive_retry_count"]),
        state=str(row["state"]),
        failure_code=(str(row["failure_code"]) if row["failure_code"] is not None else None),
        next_retry_at=(str(row["next_retry_at"]) if row["next_retry_at"] is not None else None),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


@dataclass(frozen=True)
class ConnectJob:
    job_id: str
    message_id: str
    part_id: str
    protocol_version: int
    capability_id: str
    capability_version: str
    provider_app_id: str | None
    provider_app_version: str | None
    provider_instance_id: str | None
    invocation_fingerprint: str
    input_artifact_id: str
    input_media_type: str
    input_byte_size: int
    input_sha256: str
    input_display_name: str | None
    source_app_id: str | None
    request_json: bytes | None = field(repr=False)
    status: str
    output_artifact_id: str | None
    output_media_type: str | None
    output_byte_size: int | None
    output_sha256: str | None
    summary_version: str | None
    summary_text: str | None
    warnings_json: str | None
    result_json: bytes | None = field(repr=False)
    result_metadata_json: bytes | None = field(repr=False)
    error_code: str | None
    error_message: str | None
    error_retryable: int | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ConnectDispatch:
    job_id: str
    state: str
    attempt_count: int
    reconciliation_failure_count: int
    next_attempt_at: str | None
    admission_deadline: str
    submission_possible: bool
    source_available: bool
    capability_external_effects: bool
    capability_confirmation_required: bool
    capability_authority_known: bool
    capability_produces: tuple[str, ...]
    required_manifest_features: tuple[str, ...]
    selection: connect.DiscoveredCapability | None
    interactive_authorized_at: str | None
    automation_paused_at: str | None
    highest_provider_state: str
    last_error_code: str | None
    last_error_message: str | None
    created_at: str
    updated_at: str


class ConnectQueueFull(RuntimeError):
    pass


class CertificateResultInvalid(ValueError):
    """A completed provider result does not satisfy the certificate record contract."""


class CertificateResultConflict(RuntimeError):
    """A source and Connect job already have a different certificate result."""


@dataclass(frozen=True)
class _ValidatedCertificateResult:
    record: dict[str, object]
    canonical_json: bytes
    sha256: str


_CERTIFICATE_TOP_REASONS = (
    "INSURED_MISSING",
    "NO_POLICY_ROWS",
    "POLICY_DATE_REVIEW",
    "POLICY_ASSOCIATION_UNCLEAR",
    "CONFLICTING_VALUES",
)
_CERTIFICATE_POLICY_REASONS = (
    "EFFECTIVE_DATE_MISSING",
    "EFFECTIVE_DATE_AMBIGUOUS",
    "EXPIRATION_DATE_MISSING",
    "EXPIRATION_DATE_AMBIGUOUS",
    "DATE_RANGE_INVALID",
    "ASSOCIATION_UNCLEAR",
)
_CERTIFICATE_DATE_REASONS = frozenset(_CERTIFICATE_POLICY_REASONS[:5])
_CERTIFICATE_WITHHELD_REASONS = frozenset(
    {
        "SPAN_UNKNOWN",
        "VALUE_NOT_VERBATIM",
        "VALUE_AMBIGUOUS_IN_SPAN",
        "VALUE_BOUNDARY_INVALID",
        "DATE_UNPARSEABLE",
        "POLICY_ASSOCIATION_UNCLEAR",
        "CONFLICTING_VALUES",
    }
)
_CERTIFICATE_WITHHELD_FIELD_RE = re.compile(
    r"(?:insured|certificate_holder|producer|"
    r"policies\[(?:0|[1-9]\d?)\]\."
    r"(?:coverage|insurer|policy_number|effective_date|expiration_date))\Z"
)
_CERTIFICATE_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_CERTIFICATE_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\Z"
)


def _certificate_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise CertificateResultInvalid("certificate result contains duplicate JSON keys")
        value[key] = item
    return value


def _certificate_reject_constant(value: str) -> object:
    raise CertificateResultInvalid(f"certificate result contains invalid JSON constant {value}")


def _certificate_canonical_json(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            separators=(",", ":"),
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise CertificateResultInvalid("certificate result cannot be canonically encoded") from exc


def _certificate_object(
    value: object,
    *,
    keys: set[str],
    label: str,
) -> dict[str, object]:
    if type(value) is not dict or set(value) != keys:
        raise CertificateResultInvalid(f"certificate {label} has invalid members")
    return value


def _certificate_string(value: object, *, label: str, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise CertificateResultInvalid(f"certificate {label} is invalid")
    return value


def _certificate_iso_date(value: object, *, label: str) -> str:
    if not isinstance(value, str) or _CERTIFICATE_DATE_RE.fullmatch(value) is None:
        raise CertificateResultInvalid(f"certificate {label} is not an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise CertificateResultInvalid(f"certificate {label} is not a valid date") from exc
    if parsed.isoformat() != value:
        raise CertificateResultInvalid(f"certificate {label} is not canonical")
    return value


def _certificate_provenance(
    value: object,
    *,
    label: str,
    page_count: int,
) -> dict[str, object]:
    provenance = _certificate_object(
        value,
        keys={"span_id", "page", "bbox", "exact_text", "token_start", "token_end"},
        label=f"{label} provenance",
    )
    _certificate_string(provenance["span_id"], label=f"{label} span id")
    page = provenance["page"]
    if type(page) is not int or not 1 <= page <= page_count:
        raise CertificateResultInvalid(f"certificate {label} page is invalid")
    bbox = provenance["bbox"]
    if type(bbox) is not list or len(bbox) != 4 or any(
        type(coordinate) not in {int, float} for coordinate in bbox
    ):
        raise CertificateResultInvalid(f"certificate {label} coordinates are invalid")
    ordered_bbox = bbox[0] <= bbox[2] and bbox[1] <= bbox[3]
    try:
        normalized_bbox = [float(coordinate) for coordinate in bbox]
        exact_bbox = all(
            type(original) is not int or int(normalized) == original
            for original, normalized in zip(bbox, normalized_bbox, strict=True)
        )
        finite_bbox = all(math.isfinite(coordinate) for coordinate in normalized_bbox)
    except (OverflowError, ValueError):
        normalized_bbox = []
        exact_bbox = False
        finite_bbox = False
    if (
        not ordered_bbox
        or not exact_bbox
        or not finite_bbox
        or normalized_bbox[0] > normalized_bbox[2]
        or normalized_bbox[1] > normalized_bbox[3]
    ):
        raise CertificateResultInvalid(f"certificate {label} coordinates are invalid")
    provenance["bbox"] = [0.0 if coordinate == 0 else coordinate for coordinate in normalized_bbox]
    exact_text = _certificate_string(provenance["exact_text"], label=f"{label} source text")
    token_start = provenance["token_start"]
    token_end = provenance["token_end"]
    if (
        type(token_start) is not int
        or type(token_end) is not int
        or token_start < 0
        or token_end <= token_start
    ):
        raise CertificateResultInvalid(f"certificate {label} token range is invalid")
    if not exact_text:
        raise CertificateResultInvalid(f"certificate {label} source text is empty")
    return provenance


def _certificate_text_value(
    value: object,
    *,
    label: str,
    page_count: int,
) -> dict[str, object] | None:
    if value is None:
        return None
    text_value = _certificate_object(
        value,
        keys={"text", "whole_span", "provenance"},
        label=f"{label} value",
    )
    text = _certificate_string(text_value["text"], label=f"{label} text")
    whole_span = text_value["whole_span"]
    if type(whole_span) is not bool:
        raise CertificateResultInvalid(f"certificate {label} whole_span is invalid")
    provenance = _certificate_provenance(
        text_value["provenance"],
        label=label,
        page_count=page_count,
    )
    source_text = str(provenance["exact_text"])
    if text not in source_text or (whole_span and text != source_text):
        raise CertificateResultInvalid(f"certificate {label} text does not match its provenance")
    return text_value


def _certificate_date_value(
    value: object,
    *,
    label: str,
    page_count: int,
) -> dict[str, object] | None:
    if value is None:
        return None
    date_value = _certificate_object(
        value,
        keys={"iso", "ambiguous", "candidates", "provenance"},
        label=f"{label} value",
    )
    iso = date_value["iso"]
    ambiguous = date_value["ambiguous"]
    candidates = date_value["candidates"]
    if type(ambiguous) is not bool or type(candidates) is not list:
        raise CertificateResultInvalid(f"certificate {label} date state is invalid")
    parsed_candidates = [
        _certificate_iso_date(candidate, label=f"{label} candidate") for candidate in candidates
    ]
    if len(set(parsed_candidates)) != len(parsed_candidates):
        raise CertificateResultInvalid(f"certificate {label} candidates are duplicated")
    if ambiguous:
        if iso is not None or len(parsed_candidates) < 2:
            raise CertificateResultInvalid(f"certificate {label} ambiguous date is inconsistent")
    else:
        parsed_iso = _certificate_iso_date(iso, label=label)
        if parsed_candidates != [parsed_iso]:
            raise CertificateResultInvalid(f"certificate {label} unambiguous date is inconsistent")
    _certificate_provenance(
        date_value["provenance"],
        label=label,
        page_count=page_count,
    )
    return date_value


def _certificate_reason_list(value: object, *, allowed: tuple[str, ...], label: str) -> list[str]:
    if type(value) is not list or any(
        not isinstance(item, str) or item not in allowed for item in value
    ):
        raise CertificateResultInvalid(f"certificate {label} reasons are invalid")
    reasons = list(value)
    ordered = [reason for reason in allowed if reason in reasons]
    if len(set(reasons)) != len(reasons) or reasons != ordered:
        raise CertificateResultInvalid(f"certificate {label} reasons are not unique and ordered")
    return reasons


def _certificate_policy_review(
    effective_date: dict[str, object] | None,
    expiration_date: dict[str, object] | None,
    reasons: list[str],
) -> list[str]:
    expected: set[str] = set()
    if effective_date is None:
        expected.add("EFFECTIVE_DATE_MISSING")
    elif effective_date["ambiguous"] is True:
        expected.add("EFFECTIVE_DATE_AMBIGUOUS")
    if expiration_date is None:
        expected.add("EXPIRATION_DATE_MISSING")
    elif expiration_date["ambiguous"] is True:
        expected.add("EXPIRATION_DATE_AMBIGUOUS")
    if (
        effective_date is not None
        and expiration_date is not None
        and effective_date["iso"] is not None
        and expiration_date["iso"] is not None
        and expiration_date["iso"] < effective_date["iso"]
    ):
        expected.add("DATE_RANGE_INVALID")
    if "ASSOCIATION_UNCLEAR" in reasons:
        expected.add("ASSOCIATION_UNCLEAR")
    return [reason for reason in _CERTIFICATE_POLICY_REASONS if reason in expected]


def _validate_certificate_record(
    payload: bytes,
    *,
    input_sha256: str | None = None,
    input_byte_size: int | None = None,
    input_display_name: str | None = None,
) -> _ValidatedCertificateResult:
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_CONNECT_OUTPUT_BYTES:
        raise CertificateResultInvalid("certificate result size is invalid")
    try:
        decoded = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_certificate_json_object,
            parse_constant=_certificate_reject_constant,
        )
    except CertificateResultInvalid:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise CertificateResultInvalid("certificate result JSON is invalid") from exc
    record = _certificate_object(
        decoded,
        keys={
            "record_version",
            "source",
            "insured",
            "certificate_holder",
            "producer",
            "policies",
            "withheld",
            "review",
            "extracted_at",
        },
        label="record",
    )
    if record["record_version"] != CERTIFICATE_RECORD_VERSION:
        raise CertificateResultInvalid("certificate record version is unsupported")

    source = _certificate_object(
        record["source"],
        keys={"sha256", "byte_size", "page_count", "display_name", "parser"},
        label="source",
    )
    source_sha256 = _certificate_string(source["sha256"], label="source digest")
    if len(source_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in source_sha256
    ):
        raise CertificateResultInvalid("certificate source digest is invalid")
    byte_size = source["byte_size"]
    page_count = source["page_count"]
    if type(byte_size) is not int or byte_size < 0 or type(page_count) is not int or page_count < 1:
        raise CertificateResultInvalid("certificate source dimensions are invalid")
    display_name = _certificate_string(source["display_name"], label="source display name")
    parser = _certificate_object(
        source["parser"],
        keys={"id", "version", "settings"},
        label="source parser",
    )
    for key in ("id", "version", "settings"):
        _certificate_string(parser[key], label=f"source parser {key}")
    if (
        (input_sha256 is not None and source_sha256 != input_sha256)
        or (input_byte_size is not None and byte_size != input_byte_size)
        or (input_display_name is not None and display_name != input_display_name)
    ):
        raise CertificateResultInvalid("certificate source does not match its Connect job")

    insured = _certificate_text_value(record["insured"], label="insured", page_count=page_count)
    _certificate_text_value(
        record["certificate_holder"],
        label="certificate holder",
        page_count=page_count,
    )
    _certificate_text_value(record["producer"], label="producer", page_count=page_count)

    raw_policies = record["policies"]
    if type(raw_policies) is not list or len(raw_policies) > MAX_CERTIFICATE_POLICY_ROWS:
        raise CertificateResultInvalid("certificate policy rows are invalid")
    policies: list[dict[str, object]] = []
    policy_keys: set[bytes] = set()
    for ordinal, raw_policy in enumerate(raw_policies):
        policy = _certificate_object(
            raw_policy,
            keys={
                "coverage",
                "insurer",
                "policy_number",
                "effective_date",
                "expiration_date",
                "review_reasons",
            },
            label=f"policy {ordinal}",
        )
        text_fields = {
            name: _certificate_text_value(
                policy[name],
                label=f"policy {ordinal} {name}",
                page_count=page_count,
            )
            for name in ("coverage", "insurer", "policy_number")
        }
        dates = {
            name: _certificate_date_value(
                policy[name],
                label=f"policy {ordinal} {name}",
                page_count=page_count,
            )
            for name in ("effective_date", "expiration_date")
        }
        if all(value is None for value in (*text_fields.values(), *dates.values())):
            raise CertificateResultInvalid("certificate policy row contains no extracted field")
        reasons = _certificate_reason_list(
            policy["review_reasons"],
            allowed=_CERTIFICATE_POLICY_REASONS,
            label=f"policy {ordinal}",
        )
        expected_reasons = _certificate_policy_review(
            dates["effective_date"], dates["expiration_date"], reasons
        )
        if reasons != expected_reasons:
            raise CertificateResultInvalid("certificate policy review reasons contradict its dates")
        canonical_key = _certificate_canonical_json(policy)
        if canonical_key in policy_keys:
            raise CertificateResultInvalid("certificate policy rows contain a duplicate row")
        policy_keys.add(canonical_key)
        policies.append(policy)

    withheld = record["withheld"]
    if type(withheld) is not list:
        raise CertificateResultInvalid("certificate withheld values are invalid")
    for ordinal, item in enumerate(withheld):
        withheld_item = _certificate_object(
            item,
            keys={"field", "reason", "detail"},
            label=f"withheld item {ordinal}",
        )
        for key in ("field", "reason", "detail"):
            _certificate_string(withheld_item[key], label=f"withheld {key}")
        if _CERTIFICATE_WITHHELD_FIELD_RE.fullmatch(str(withheld_item["field"])) is None:
            raise CertificateResultInvalid("certificate withheld field is invalid")
        if withheld_item["reason"] not in _CERTIFICATE_WITHHELD_REASONS:
            raise CertificateResultInvalid("certificate withheld reason is invalid")

    review = _certificate_object(
        record["review"],
        keys={"required", "reasons"},
        label="review",
    )
    top_reasons = _certificate_reason_list(
        review["reasons"], allowed=_CERTIFICATE_TOP_REASONS, label="top-level"
    )
    if type(review["required"]) is not bool:
        raise CertificateResultInvalid("certificate review flag is invalid")
    date_review = any(
        _CERTIFICATE_DATE_REASONS.intersection(
            policy["review_reasons"]  # type: ignore[arg-type]
        )
        for policy in policies
    )
    association_review = any(
        "ASSOCIATION_UNCLEAR" in policy["review_reasons"] for policy in policies
    ) or any(item["reason"] == "POLICY_ASSOCIATION_UNCLEAR" for item in withheld)
    conflicting_values = any(item["reason"] == "CONFLICTING_VALUES" for item in withheld)
    expected_top_reasons: set[str] = set()
    if insured is None:
        expected_top_reasons.add("INSURED_MISSING")
    if not policies:
        expected_top_reasons.add("NO_POLICY_ROWS")
    if date_review:
        expected_top_reasons.add("POLICY_DATE_REVIEW")
    if association_review:
        expected_top_reasons.add("POLICY_ASSOCIATION_UNCLEAR")
    if conflicting_values:
        expected_top_reasons.add("CONFLICTING_VALUES")
    expected_top_order = [
        reason for reason in _CERTIFICATE_TOP_REASONS if reason in expected_top_reasons
    ]
    if top_reasons != expected_top_order or review["required"] is not bool(top_reasons):
        raise CertificateResultInvalid("certificate review contradicts the extracted record")

    extracted_at = _certificate_string(record["extracted_at"], label="extracted_at")
    if _CERTIFICATE_TIMESTAMP_RE.fullmatch(extracted_at) is None:
        raise CertificateResultInvalid("certificate extracted_at is not UTC RFC 3339")
    try:
        timestamp = datetime.fromisoformat(extracted_at[:-1] + "+00:00")
    except ValueError as exc:
        raise CertificateResultInvalid("certificate extracted_at is invalid") from exc
    if timestamp.utcoffset() != UTC.utcoffset(timestamp):
        raise CertificateResultInvalid("certificate extracted_at is not UTC")

    canonical_json = _certificate_canonical_json(record)
    if len(canonical_json) > MAX_CONNECT_OUTPUT_BYTES:
        raise CertificateResultInvalid("canonical certificate result is too large")
    return _ValidatedCertificateResult(
        record=record,
        canonical_json=canonical_json,
        sha256=hashlib.sha256(canonical_json).hexdigest(),
    )


def validate_certificate_result_json(
    payload: bytes,
    *,
    input_sha256: str | None = None,
    input_byte_size: int | None = None,
    input_display_name: str | None = None,
) -> tuple[dict[str, object], bytes, str]:
    """Validate and canonicalize a provider-owned certificate.extract v1.0 result."""
    result = _validate_certificate_record(
        payload,
        input_sha256=input_sha256,
        input_byte_size=input_byte_size,
        input_display_name=input_display_name,
    )
    return result.record, result.canonical_json, result.sha256


def _certificate_json_bytes(value: object) -> bytes:
    return _certificate_canonical_json(value)


def _certificate_party_projection(
    value: dict[str, object] | None,
) -> tuple[str | None, bytes | None]:
    if value is None:
        return None, None
    return str(value["text"]), _certificate_json_bytes(value["provenance"])


def _certificate_date_projection(
    value: dict[str, object] | None,
) -> tuple[str | None, int | None, bytes | None, bytes | None]:
    if value is None:
        return None, None, None, None
    return (
        str(value["iso"]) if value["iso"] is not None else None,
        int(bool(value["ambiguous"])),
        _certificate_json_bytes(value["candidates"]),
        _certificate_json_bytes(value["provenance"]),
    )


def _certificate_parent_projection(
    record: dict[str, object],
) -> dict[str, object]:
    holder, holder_provenance = _certificate_party_projection(record["certificate_holder"])
    insured, insured_provenance = _certificate_party_projection(record["insured"])
    producer, producer_provenance = _certificate_party_projection(record["producer"])
    review = record["review"]
    assert isinstance(review, dict)
    return {
        "certificate_holder": holder,
        "certificate_holder_provenance_json": holder_provenance,
        "insured": insured,
        "insured_provenance_json": insured_provenance,
        "producer": producer,
        "producer_provenance_json": producer_provenance,
        "review_reasons_json": _certificate_json_bytes(review["reasons"]),
    }


def _certificate_child_projection(policy: dict[str, object]) -> dict[str, object]:
    row: dict[str, object] = {}
    for name in ("coverage", "insurer", "policy_number"):
        value = policy[name]
        if value is None:
            row[name] = None
            row[f"{name}_provenance_json"] = None
        else:
            assert isinstance(value, dict)
            row[name] = value["text"]
            row[f"{name}_provenance_json"] = _certificate_json_bytes(value["provenance"])
    for name in ("effective_date", "expiration_date"):
        value = policy[name]
        iso, ambiguous, candidates, provenance = _certificate_date_projection(value)
        row[f"{name}_iso"] = iso
        row[f"{name}_ambiguous"] = ambiguous
        row[f"{name}_candidates_json"] = candidates
        row[f"{name}_provenance_json"] = provenance
    row["review_reasons_json"] = _certificate_json_bytes(policy["review_reasons"])
    return row


def _certificate_assert_projection(
    db: sqlite3.Connection,
    parent: sqlite3.Row,
    record: dict[str, object],
) -> None:
    for column, expected in _certificate_parent_projection(record).items():
        if parent[column] != expected:
            raise RuntimeError("Stored certificate parent projection is inconsistent")
    expected_rows = [_certificate_child_projection(policy) for policy in record["policies"]]
    stored_rows = db.execute(
        "SELECT * FROM certificate_policy_rows WHERE certificate_id = ? ORDER BY ordinal",
        (parent["certificate_id"],),
    ).fetchall()
    if len(stored_rows) != len(expected_rows):
        raise RuntimeError("Stored certificate policy projection is incomplete")
    for ordinal, (stored, expected) in enumerate(zip(stored_rows, expected_rows, strict=True)):
        if int(stored["ordinal"]) != ordinal or any(
            stored[key] != value for key, value in expected.items()
        ):
            raise RuntimeError("Stored certificate policy projection is inconsistent")


def _automation_source_available_sql(alias: str, *, eligibility) -> str:
    """Resolve the existing run source key through live and frozen bindings."""
    return f"""NOT EXISTS (
        SELECT 1 FROM (
            SELECT message_id,provider,account_id,mailbox_identity_key,provider_message_id,
                mailbox_identity_key AS binding_key FROM messages
            UNION ALL
            SELECT t.message_id,t.provider,t.account_id,t.stored_identity_key,
                t.provider_message_id,i.mailbox_identity_key
            FROM message_removal_targets t
            JOIN message_removal_intents i ON i.intent_id=t.intent_id
            UNION ALL
            SELECT t.message_id,json_extract(s.value,'$.provider'),
                json_extract(s.value,'$.account_id'),
                json_extract(s.value,'$.mailbox_identity_key'),
                json_extract(s.value,'$.provider_message_id'),
                json_extract(s.value,'$.mailbox_identity_key')
            FROM message_removal_targets t JOIN json_each(t.source_identities_json) s
        ) source
        LEFT JOIN automation_run_source_identities identity ON identity.run_id={alias}.run_id
        WHERE source.provider={alias}.provider AND source.account_id={alias}.account_id
          AND (
            (identity.mailbox_identity_key IS NOT NULL
             AND source.binding_key IS identity.mailbox_identity_key
             AND message_source_key(source.provider,source.account_id,
                    source.provider_message_id,identity.mailbox_identity_key)
                    ={alias}.source_message_key)
            OR (identity.mailbox_identity_key IS NULL
                AND source.mailbox_identity_key IS NULL
                AND message_source_key(source.provider,source.account_id,
                        source.provider_message_id)={alias}.source_message_key)
          ) AND NOT ({eligibility.available_sql("source")})
    )"""


def _scheduling_preparation_available_sql(db: sqlite3.Connection, alias: str) -> str:
    if not removal.has_schema(db):
        return f"{alias}.state IN ('detected','extracting')"
    return f"""({alias}.state IN ('detected','extracting') OR (
        {alias}.state='source_unavailable'
        AND EXISTS (SELECT 1 FROM automation_events unfollow
                    WHERE unfollow.run_id={alias}.run_id
                      AND unfollow.state_version={alias}.state_version
                      AND {_calendar_unfollow_lineage_sql('unfollow')})
        AND ({_automation_source_available_sql(alias, eligibility=removal.CONTENT)})
        AND EXISTS (
            SELECT 1 FROM automation_runs followed_run
            LEFT JOIN automation_run_source_identities i ON i.run_id=followed_run.run_id
            {_scheduling_source_join_sql("followed_run", "i", "source", "m")}
            JOIN thread_follow f ON {_followed_message_sql("m")}
            WHERE followed_run.run_id={alias}.run_id
        )
    ))"""


def _automation_source_available(db: sqlite3.Connection, run_id: str, *, eligibility) -> bool:
    eligible = (
        _automation_source_available_sql("r", eligibility=eligibility)
        if removal.has_schema(db)
        else "1"
    )
    row = db.execute(
        f"SELECT ({eligible}) FROM automation_runs r WHERE r.run_id=?", (run_id,),
    ).fetchone()
    return row is not None and bool(row[0])


def _connect_source_available(db: sqlite3.Connection, job: ConnectJob) -> bool:
    """The retained Connect binding feeds the shared eligibility owner."""
    bindings = db.execute(
        """SELECT identity.provider,identity.account_id,identity.mailbox_identity_key
        FROM automation_fire_source_identities identity
        JOIN automation_fires fire ON fire.fire_id=identity.fire_id
        WHERE fire.job_id=? AND identity.message_id=? AND identity.part_id=?""",
        (job.job_id, job.message_id, job.part_id),
    ).fetchall()
    return removal.CONTENT.message_available(
        db, job.message_id, require_source=False, retained_bindings=bindings
    )


def _certificate_source_for_job(
    db: sqlite3.Connection,
    job: ConnectJob,
) -> tuple[dict[str, str] | None, tuple[str, ...]]:
    fire_rows = db.execute(
        "SELECT * FROM automation_fires WHERE job_id = ? ORDER BY fire_id", (job.job_id,)
    ).fetchall()
    fire_ids: list[str] = []
    identities: list[tuple[sqlite3.Row, sqlite3.Row | None]] = []
    for fire in fire_rows:
        fire_id = str(fire["fire_id"])
        fire_ids.append(fire_id)
        if (
            fire["action_kind"] != "connect.invoke"
            or fire["message_id"] != job.message_id
            or fire["part_id"] != job.part_id
            or fire["state"]
            not in {"submitted", "entitlement_paused", "completed", "failed"}
        ):
            raise CertificateResultInvalid("certificate job and automation fire binding disagree")
        attempt = db.execute(
            """SELECT dispatch_request_id, job_id FROM automation_fire_attempts
            WHERE fire_id = ? AND attempt_no = ?""",
            (fire_id, fire["current_attempt_no"]),
        ).fetchone()
        if (
            attempt is None
            or attempt["job_id"] != job.job_id
        ):
            raise CertificateResultInvalid(
                "certificate job and automation attempt binding disagree"
            )
        identity = db.execute(
            "SELECT * FROM automation_fire_source_identities WHERE fire_id = ?", (fire_id,)
        ).fetchone()
        identities.append((fire, identity))

    live_source = db.execute(
        """SELECT message.provider, message.account_id, message.mailbox_identity_key,
            EXISTS (
                SELECT 1 FROM message_attachments AS attachment
                WHERE attachment.message_id = message.message_id AND attachment.part_id = ?
            ) AS attachment_available
        FROM messages AS message WHERE message.message_id = ?""",
        (job.part_id, job.message_id),
    ).fetchone()
    retained_sources: list[dict[str, str]] = []
    for _fire, identity in identities:
        if identity is None:
            continue
        retained = {
            "provider": str(identity["provider"]),
            "account_id": str(identity["account_id"]),
            "mailbox_identity_key": str(identity["mailbox_identity_key"]),
        }
        if identity["message_id"] != job.message_id or identity["part_id"] != job.part_id:
            raise CertificateResultInvalid("certificate source identity and job binding disagree")
        retained_sources.append(retained)
    if retained_sources and any(source != retained_sources[0] for source in retained_sources[1:]):
        raise CertificateResultInvalid("certificate retained source identities disagree")

    live = None
    if live_source is not None and bool(live_source["attachment_available"]):
        live = {
            "provider": str(live_source["provider"]),
            "account_id": str(live_source["account_id"]),
            "mailbox_identity_key": str(live_source["mailbox_identity_key"]),
        }
    if retained_sources:
        source = retained_sources[0]
        if live_source is not None and (live is None or live != source):
            raise CertificateResultInvalid("certificate retained source identity changed")
    elif live is not None:
        source = live
    else:
        raise CertificateResultInvalid("certificate source identity is unavailable")

    if not removal.CONTENT.message_available(
        db, job.message_id, require_source=False, retained_bindings=(source,)
    ):
        return None, tuple(fire_ids)

    for fire, identity in identities:
        if identity is not None:
            continue
        if not source["mailbox_identity_key"]:
            raise CertificateResultInvalid("certificate source mailbox identity is unavailable")
        db.execute(
            """INSERT INTO automation_fire_source_identities(
                fire_id, provider, account_id, mailbox_identity_key,
                message_id, part_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                str(fire["fire_id"]),
                source["provider"],
                source["account_id"],
                source["mailbox_identity_key"],
                job.message_id,
                job.part_id,
                str(fire["created_at"]),
            ),
        )
    mailbox_key = source["mailbox_identity_key"]
    if (
        len(mailbox_key) != 64
        or any(character not in "0123456789abcdef" for character in mailbox_key)
    ):
        raise CertificateResultInvalid("certificate source mailbox identity is invalid")
    return source, tuple(fire_ids)


def _discard_settled_source_less_certificate_job(
    db: sqlite3.Connection,
    *,
    job_id: str,
    failure_reason: str | None,
    stamp: str,
) -> bool:
    dispatch = db.execute(
        "SELECT source_available FROM connect_job_dispatch WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if dispatch is None or bool(dispatch["source_available"]):
        return False
    active_fire = db.execute(
        """SELECT 1 FROM automation_fires
        WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')
        LIMIT 1""",
        (job_id,),
    ).fetchone()
    if active_fire is not None:
        return False
    deleted = db.execute(
        "DELETE FROM connect_attachment_jobs WHERE job_id = ? AND status = 'completed'",
        (job_id,),
    )
    if deleted.rowcount != 1:
        raise RuntimeError("Settled source-less certificate job was not discarded")
    if failure_reason is not None:
        db.execute(
            """UPDATE automation_fires SET state = 'failed', reason = ?,
                pending_since = NULL, updated_at = ?
            WHERE job_id = ?""",
            (failure_reason, stamp, job_id),
        )
    return True


def _persist_certificate_projection(
    db: sqlite3.Connection,
    *,
    job: ConnectJob,
    result: _ValidatedCertificateResult,
    stamp: str,
) -> tuple[str | None, tuple[str, ...]]:
    source, fire_ids = _certificate_source_for_job(db, job)
    if source is None:
        return None, fire_ids
    source_tuple = (
        source["provider"],
        source["account_id"],
        source["mailbox_identity_key"],
        job.message_id,
        job.part_id,
        job.job_id,
    )
    existing = db.execute(
        """SELECT * FROM certificate_records WHERE provider = ? AND account_id = ?
            AND mailbox_identity_key = ? AND source_message_id = ? AND source_part_id = ?
            AND connect_job_id = ?""",
        source_tuple,
    ).fetchone()
    if existing is not None:
        if (
            existing["result_sha256"] != result.sha256
            or bytes(existing["canonical_result_json"]) != result.canonical_json
        ):
            raise CertificateResultConflict(
                "certificate result digest conflicts with prior evidence"
            )
        _certificate_assert_projection(db, existing, result.record)
        return str(existing["certificate_id"]), fire_ids

    certificate_id = str(uuid.uuid4())
    parent = _certificate_parent_projection(result.record)
    db.execute(
        """INSERT INTO certificate_records(
            certificate_id, provider, account_id, mailbox_identity_key,
            source_message_id, source_part_id, connect_job_id, source_display_reference,
            result_sha256, canonical_result_json, certificate_holder,
            certificate_holder_provenance_json, insured, insured_provenance_json,
            producer, producer_provenance_json, review_reasons_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            certificate_id,
            *source_tuple[:3],
            job.message_id,
            job.part_id,
            job.job_id,
            job.input_display_name,
            result.sha256,
            result.canonical_json,
            parent["certificate_holder"],
            parent["certificate_holder_provenance_json"],
            parent["insured"],
            parent["insured_provenance_json"],
            parent["producer"],
            parent["producer_provenance_json"],
            parent["review_reasons_json"],
            stamp,
            stamp,
        ),
    )
    for ordinal, policy in enumerate(result.record["policies"]):
        assert isinstance(policy, dict)
        projected = _certificate_child_projection(policy)
        db.execute(
            """INSERT INTO certificate_policy_rows(
                policy_id, certificate_id, ordinal, coverage, coverage_provenance_json,
                insurer, insurer_provenance_json, policy_number, policy_number_provenance_json,
                effective_date_iso, effective_date_ambiguous, effective_date_candidates_json,
                effective_date_provenance_json, expiration_date_iso, expiration_date_ambiguous,
                expiration_date_candidates_json, expiration_date_provenance_json,
                review_reasons_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                certificate_id,
                ordinal,
                projected["coverage"],
                projected["coverage_provenance_json"],
                projected["insurer"],
                projected["insurer_provenance_json"],
                projected["policy_number"],
                projected["policy_number_provenance_json"],
                projected["effective_date_iso"],
                projected["effective_date_ambiguous"],
                projected["effective_date_candidates_json"],
                projected["effective_date_provenance_json"],
                projected["expiration_date_iso"],
                projected["expiration_date_ambiguous"],
                projected["expiration_date_candidates_json"],
                projected["expiration_date_provenance_json"],
                projected["review_reasons_json"],
                stamp,
                stamp,
            ),
        )
    inserted = db.execute(
        "SELECT * FROM certificate_records WHERE certificate_id = ?", (certificate_id,)
    ).fetchone()
    if inserted is None:
        raise RuntimeError("Certificate parent was not readable after insertion")
    _certificate_assert_projection(db, inserted, result.record)
    return certificate_id, fire_ids


@dataclass(frozen=True)
class ConnectOutput:
    artifact_id: str
    media_type: str
    display_name: str
    byte_size: int
    sha256: str
    payload: bytes = field(repr=False)

    def metadata(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "media_type": self.media_type,
            "display_name": self.display_name,
            "byte_size": self.byte_size,
            "sha256": self.sha256,
        }


def _ensure_connect_jobs_schema(db: sqlite3.Connection, current_version: int) -> None:
    table_exists = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'connect_attachment_jobs'"
        ).fetchone()
        is not None
    )
    legacy_table = False
    if table_exists:
        columns = {
            str(row["name"])
            for row in db.execute("PRAGMA table_info(connect_attachment_jobs)").fetchall()
        }
        legacy_table = "protocol_version" not in columns
    if legacy_table:
        for trigger in _CONNECT_TABLE_TRIGGER_NAMES:
            db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        db.execute("DROP INDEX IF EXISTS idx_connect_attachment_jobs_lookup")
        db.execute("DROP INDEX IF EXISTS idx_connect_attachment_jobs_active")
        db.execute("ALTER TABLE connect_attachment_jobs RENAME TO connect_attachment_jobs_v5")
    elif table_exists and current_version < 7:
        db.execute("DROP INDEX IF EXISTS idx_connect_attachment_jobs_active")

    db.execute(_CONNECT_JOBS_TABLE_SQL)
    db.execute(_CONNECT_JOBS_LOOKUP_INDEX_SQL)
    db.execute(_CONNECT_JOBS_ACTIVE_INDEX_SQL)
    db.execute(_CONNECT_JOBS_DELETE_TRIGGER_SQL)

    if not legacy_table:
        return
    db.execute(
        """INSERT INTO connect_attachment_jobs(
            job_id, message_id, part_id, protocol_version,
            capability_id, capability_version,
            provider_app_id, provider_app_version, provider_instance_id,
            invocation_fingerprint,
            input_artifact_id, input_media_type, input_byte_size, input_sha256,
            input_display_name, source_app_id, request_json, status,
            output_artifact_id, output_media_type, output_byte_size, output_sha256,
            summary_version, summary_text, warnings_json, result_json,
            result_metadata_json,
            error_code, error_message, error_retryable, created_at, updated_at
        )
        SELECT
            job_id, message_id, part_id, 1,
            capability_id, capability_version,
            provider_app_id, NULL, provider_instance_id,
            'v1',
            input_artifact_id, input_media_type, input_byte_size, input_sha256,
            NULL, 'email-watcher', NULL, status,
            output_artifact_id, output_media_type, output_byte_size, output_sha256,
            summary_version, summary_text, warnings_json, NULL, NULL,
            error_code, error_message, error_retryable, created_at, updated_at
        FROM connect_attachment_jobs_v5
        ORDER BY rowid"""
    )
    db.execute("DROP TABLE connect_attachment_jobs_v5")


def _connect_admission_deadline(created_at: str) -> str:
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        raise ValueError("Connect job creation time must include a timezone")
    return (created.astimezone(UTC) + CONNECT_QUEUE_ADMISSION_WINDOW).isoformat()


def _ensure_connect_dispatch_schema(db: sqlite3.Connection) -> None:
    db.execute(_CONNECT_DISPATCH_TABLE_SQL)
    dispatch_columns = {
        str(row["name"])
        for row in db.execute("PRAGMA table_info(connect_job_dispatch)").fetchall()
    }
    missing_capability_produces = "capability_produces_json" not in dispatch_columns
    for column, definition in {
        "capability_external_effects": (
            "INTEGER NOT NULL DEFAULT 0 CHECK (capability_external_effects IN (0, 1))"
        ),
        "capability_confirmation_required": (
            "INTEGER NOT NULL DEFAULT 0 CHECK (capability_confirmation_required IN (0, 1))"
        ),
        "capability_authority_known": (
            "INTEGER NOT NULL DEFAULT 0 CHECK (capability_authority_known IN (0, 1))"
        ),
        "capability_produces_json": (
            "TEXT NOT NULL DEFAULT '[]' CHECK (length(capability_produces_json) BETWEEN 2 AND 4096)"
        ),
        "required_manifest_features_json": (
            "TEXT NOT NULL DEFAULT '[]' "
            "CHECK (length(required_manifest_features_json) BETWEEN 2 AND 256)"
        ),
        "selection_json": "TEXT CHECK (length(selection_json) BETWEEN 2 AND 65536)",
        "interactive_authorized_at": "TEXT",
        "automation_paused_at": "TEXT",
    }.items():
        if column not in dispatch_columns:
            db.execute(f"ALTER TABLE connect_job_dispatch ADD COLUMN {column} {definition}")
    if missing_capability_produces:
        db.execute("UPDATE connect_job_dispatch SET capability_authority_known = 0")
    db.execute("""CREATE TRIGGER IF NOT EXISTS connect_dispatch_feature_identity_immutable
        BEFORE UPDATE OF required_manifest_features_json, selection_json
        ON connect_job_dispatch
        WHEN NEW.required_manifest_features_json <> OLD.required_manifest_features_json
          OR NEW.selection_json IS NOT OLD.selection_json
        BEGIN
            SELECT RAISE(ABORT, 'Connect feature identity is immutable');
        END""")
    rows = db.execute(
        """SELECT job_id, status, created_at, updated_at
        FROM connect_attachment_jobs
        WHERE protocol_version = 2
        ORDER BY created_at, job_id"""
    ).fetchall()
    for row in rows:
        status = str(row["status"])
        state = {
            "requested": "reconciling",
            "accepted": "provider_owned",
            "processing": "provider_owned",
            "completed": "terminal",
            "failed": "terminal",
        }[status]
        highest = status if status in {"accepted", "processing"} else "requested"
        db.execute(
            """INSERT OR IGNORE INTO connect_job_dispatch(
                job_id, state, admission_deadline, submission_possible,
                source_available, highest_provider_state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)""",
            (
                str(row["job_id"]),
                state,
                _connect_admission_deadline(str(row["created_at"])),
                int(status in {"requested", "accepted", "processing"}),
                highest,
                str(row["created_at"]),
                str(row["updated_at"]),
            ),
        )
    legacy_duplicate = db.execute(
        """SELECT 1
        FROM connect_attachment_jobs
        WHERE protocol_version = 2
          AND status IN ('requested', 'accepted', 'processing')
        GROUP BY message_id, part_id, invocation_fingerprint
        HAVING COUNT(*) > 1
        LIMIT 1"""
    ).fetchone()
    if legacy_duplicate is None:
        db.execute(_CONNECT_JOBS_ACTIVE_V2_INDEX_SQL)
    db.execute(_CONNECT_DISPATCH_LANE_INDEX_SQL)
    db.execute(_CONNECT_DISPATCH_DELETE_TRIGGER_SQL)
    db.execute("DROP TRIGGER IF EXISTS messages_delete_connect_attachment_jobs")
    db.execute(_CONNECT_JOBS_DELETE_TRIGGER_V19_SQL)


def _execute_transactional_script(db: sqlite3.Connection, script: str, parameters=()) -> None:
    """Execute complete SQL statements without executescript's implicit commit."""
    pending: list[str] = []
    for line in script.splitlines():
        pending.append(line)
        statement = "\n".join(pending).strip()
        if statement and sqlite3.complete_statement(statement):
            db.execute(statement, parameters)
            pending.clear()
    if "\n".join(pending).strip():
        raise RuntimeError("automation schema script ended with an incomplete statement")


# Thread identity and vendor records (schema 29, thread-view contract M1).
THREAD_IDENTITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors (
    vendor_id TEXT PRIMARY KEY CHECK (length(vendor_id) = 36),
    display_name TEXT NOT NULL CHECK (
        display_name <> '' AND length(CAST(display_name AS BLOB)) <= 200
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendor_addresses (
    address TEXT PRIMARY KEY CHECK (
        address <> '' AND length(CAST(address AS BLOB)) <= 512
    ),
    vendor_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vendor_addresses_vendor
    ON vendor_addresses(vendor_id, created_at, address);
CREATE TRIGGER IF NOT EXISTS vendor_addresses_require_vendor
BEFORE INSERT ON vendor_addresses
WHEN NOT EXISTS (SELECT 1 FROM vendors WHERE vendor_id = NEW.vendor_id)
BEGIN
    SELECT RAISE(ABORT, 'vendor address requires a vendor');
END;
CREATE TABLE IF NOT EXISTS vendor_address_dismissals (
    vendor_id TEXT NOT NULL,
    address TEXT NOT NULL CHECK (address <> '' AND length(CAST(address AS BLOB)) <= 512),
    created_at TEXT NOT NULL,
    PRIMARY KEY (vendor_id, address)
);
CREATE TRIGGER IF NOT EXISTS vendors_delete_children
AFTER DELETE ON vendors
BEGIN
    DELETE FROM vendor_addresses WHERE vendor_id = OLD.vendor_id;
    DELETE FROM vendor_address_dismissals WHERE vendor_id = OLD.vendor_id;
END;
CREATE TABLE IF NOT EXISTS imap_thread_ids (
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    mailbox_identity_key TEXT NOT NULL,
    rfc_id TEXT NOT NULL CHECK (rfc_id <> '' AND length(rfc_id) <= 998),
    thread_key TEXT NOT NULL,
    PRIMARY KEY (provider, account_id, mailbox_identity_key, rfc_id)
);
-- Component rows are found by provider, account, and UUIDv4 key, never by
-- mailbox identity, so legacy rows stored without one are included.
CREATE INDEX IF NOT EXISTS idx_imap_thread_ids_key
    ON imap_thread_ids(provider, account_id, thread_key);
CREATE TABLE IF NOT EXISTS thread_key_aliases (
    old_key TEXT PRIMARY KEY,
    survivor_key TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_key_aliases_survivor
    ON thread_key_aliases(survivor_key);
CREATE INDEX IF NOT EXISTS idx_messages_thread_key
    ON messages(provider, account_id, thread_key, received_at);
CREATE INDEX IF NOT EXISTS idx_messages_rfc_message_id
    ON messages(provider, account_id, mailbox_identity_key, rfc_message_id);
CREATE TRIGGER IF NOT EXISTS messages_release_imap_component
AFTER DELETE ON messages
WHEN OLD.provider = 'imap' AND OLD.thread_key IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM messages
      WHERE provider = OLD.provider AND account_id = OLD.account_id
        AND thread_key = OLD.thread_key
  )
BEGIN
    DELETE FROM imap_thread_ids
    WHERE provider = OLD.provider AND account_id = OLD.account_id
      AND thread_key = OLD.thread_key;
    DELETE FROM thread_key_aliases WHERE survivor_key = OLD.thread_key;
END;
CREATE TABLE IF NOT EXISTS imap_reply_header_gaps (
    message_id TEXT PRIMARY KEY
);
CREATE TRIGGER IF NOT EXISTS messages_release_imap_reply_header_gap
AFTER DELETE ON messages
WHEN OLD.provider = 'imap'
BEGIN
    DELETE FROM imap_reply_header_gaps WHERE message_id = OLD.message_id;
END;
"""


# Schema 30 (thread view M2.1): Sent cursors, recipients, locations.
SENT_CAPTURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS mailbox_folder_state (
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    mailbox_identity_key TEXT NOT NULL,
    folder TEXT NOT NULL CHECK (folder IN ('sent')),
    cursor TEXT NOT NULL,
    last_success_at TEXT NOT NULL,
    PRIMARY KEY (provider, account_id, mailbox_identity_key, folder)
);
CREATE TABLE IF NOT EXISTS mailbox_sent_scope (
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('available', 'unavailable')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, account_id)
);
CREATE TABLE IF NOT EXISTS mailbox_sent_poll_failures (
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    mailbox_identity_key TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason = 'unreadable'),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, account_id)
);
CREATE TRIGGER IF NOT EXISTS mail_accounts_clear_sent_poll_failure
AFTER UPDATE OF mailbox_identity_key, active ON mail_accounts
WHEN NEW.mailbox_identity_key IS NOT OLD.mailbox_identity_key OR NEW.active = 0
BEGIN
    DELETE FROM mailbox_sent_poll_failures
    WHERE provider = OLD.provider AND account_id = OLD.account_id;
END;
CREATE TRIGGER IF NOT EXISTS mail_accounts_delete_sent_poll_failure
AFTER DELETE ON mail_accounts
BEGIN
    DELETE FROM mailbox_sent_poll_failures
    WHERE provider = OLD.provider AND account_id = OLD.account_id;
END;
CREATE TABLE IF NOT EXISTS message_recipients (
    message_id TEXT NOT NULL,
    field TEXT NOT NULL CHECK (field IN ('to', 'cc')),
    position INTEGER NOT NULL CHECK (position >= 0),
    address TEXT NOT NULL CHECK (address <> '' AND length(CAST(address AS BLOB)) <= 512),
    PRIMARY KEY (message_id, field, position)
);
CREATE TABLE IF NOT EXISTS message_locations (
    message_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    mailbox_identity_key TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    location TEXT NOT NULL CHECK (location IN ('inbox', 'sent')),
    -- Confirmation cache computed by the source-observation owner (D-identity).
    recorded_at TEXT,
    -- The copy's own receive time when this location came from a captured copy that
    -- got no row of its own (contract D-identity); the purge keeps the logical
    -- message while any copy is within retention. NULL when the row carries it.
    received_at TEXT,
    PRIMARY KEY (provider, account_id, mailbox_identity_key, provider_message_id, location)
);
CREATE INDEX IF NOT EXISTS idx_message_locations_message ON message_locations(message_id);
CREATE INDEX IF NOT EXISTS idx_messages_logical_of ON messages(logical_of);
CREATE TRIGGER IF NOT EXISTS messages_delete_recipients_and_locations
AFTER DELETE ON messages
BEGIN
    DELETE FROM message_recipients WHERE message_id = OLD.message_id;
    DELETE FROM message_locations WHERE message_id = OLD.message_id;
    DELETE FROM message_bodies WHERE message_id = OLD.message_id;
    DELETE FROM message_body_unavailable WHERE message_id = OLD.message_id;
    -- Rows that are the same logical message go with their canonical row, on
    -- every deletion path (recursive triggers are on).
    DELETE FROM messages WHERE logical_of = OLD.message_id;
END;
"""


SOURCE_OBSERVATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS message_source_observations (
    message_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    account_id TEXT NOT NULL,
    mailbox_identity_key TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    headers_observed_at TEXT CHECK (headers_observed_at IS NULL OR headers_observed_at <> ''),
    folder_observed_at TEXT NOT NULL CHECK (folder_observed_at <> ''),
    folder_complete INTEGER NOT NULL CHECK (folder_complete IN (0, 1)),
    PRIMARY KEY (provider, account_id, mailbox_identity_key, provider_message_id)
);
CREATE INDEX IF NOT EXISTS idx_source_observations_message
    ON message_source_observations(message_id);
CREATE TRIGGER IF NOT EXISTS messages_delete_source_observations
AFTER DELETE ON messages
BEGIN
    DELETE FROM message_source_observations WHERE message_id = OLD.message_id;
END;
"""


def _reparent_logical_sources(db: sqlite3.Connection, old: str, new: str) -> None:
    """Move logical-owned sources, preserving all per-row historical payloads."""
    body_state.reparent(db, old, new)
    for table in ("message_locations", "message_source_observations"):
        db.execute(f"UPDATE {table} SET message_id = ? WHERE message_id = ?", (new, old))
    recipients = db.execute(
        "SELECT field, address FROM message_recipients WHERE message_id = ? ORDER BY position",
        (old,),
    ).fetchall()
    _record_recipients(
        db,
        message_id=new,
        to=tuple(str(r["address"]) for r in recipients if r["field"] == "to"),
        cc=tuple(str(r["address"]) for r in recipients if r["field"] == "cc"),
    )


def _inbox_filter_predicates(
    *,
    sender=None,
    sender_query=None,
    priority=None,
    category=None,
    status=None,
    keyword=None,
    provider=None,
    account_id=None,
) -> tuple[list[str], list[object]]:
    """One member must satisfy every predicate, for flat and conversation reads."""
    clauses, parameters = [], []
    for column, value in (("sender", sender), ("provider", provider), ("account_id", account_id)):
        if value is not None:
            clauses.append(f"{column} = ?")
            parameters.append(value)
    for value, columns in (
        (sender_query, ("sender", "sender_name")),
        (keyword, ("subject", "summary")),
    ):
        if value is not None:
            clauses.append(
                "("
                + " OR ".join(
                    f"instr(casefold(COALESCE({column}, '')), ?) > 0" for column in columns
                )
                + ")"
            )
            parameters.extend([value.casefold()] * len(columns))
    for column, value, unknown in (
        ("priority", priority, "untriaged"),
        ("category", category, "unclassified"),
    ):
        if value == unknown:
            clauses.append(f"{column} IS NULL")
        elif value is not None:
            clauses.append(f"{column} = ?")
            parameters.append(value)
    if status is not None:
        clauses.append("status = ?")
        parameters.append(status)
    return clauses, parameters


def _effective_message_identity_sql(alias: str) -> str:
    """Logical scope without changing stored source identity or authorization."""
    return f"""COALESCE({alias}.mailbox_identity_key, (
        SELECT account.legacy_identity_key FROM mail_accounts AS account
        WHERE account.provider = {alias}.provider AND account.account_id = {alias}.account_id
          AND account.legacy_identity_status = 'continuity_proven'
    ))"""


_INBOX_ITEM_SELECT = f"""SELECT message_id, provider, account_id, received_at,
    {_effective_message_identity_sql("m")} AS thread_entry_identity,
    sender, sender_name, subject, status,
    analysis_at, category, priority, summary, action_required, suggested_action,
    deadline_text, deadline_iso, confidence, attempts, next_retry_at,
    fallback_notified_at, notified_at, last_error, analysis_retryable,
    analysis_error_code, analysis_retry_after_seconds,
    analysis_body_chars, analysis_body_source_chars,
    admission_kind, admission_selector_id, admission_display_name, admitted_at
    FROM logical_messages AS m"""


def _followed_message_sql(alias: str, follow: str = "f") -> str:
    """D-derived's followed membership, shared by body and transition owners."""
    return f"""{follow}.provider={alias}.provider AND {follow}.account_id={alias}.account_id
        AND {follow}.mailbox_identity_key={_effective_message_identity_sql(alias)}
        AND {follow}.thread_key={alias}.thread_key AND {follow}.followed=1"""


def _logical_message_rank_sql(alias: str) -> str:
    """Prefer completed work, then canonical source order, during lookup and upgrade."""
    return f"""CASE
        WHEN {alias}.notified_at IS NOT NULL THEN 0
        WHEN {alias}.status = 'summarized' THEN 1
        WHEN {alias}.status = 'analyzed' THEN 2
        WHEN {alias}.status = 'pending' THEN 3
        ELSE 4
    END"""


def _logical_message_id(
    db: sqlite3.Connection,
    provider: str,
    account_id: str,
    mailbox_identity_key: str,
    rfc_message_id: str,
    *,
    other_than: str,
) -> str | None:
    """The stored logical message a source identity duplicates (contract D-identity)."""
    row = db.execute(
        f"""SELECT m.message_id FROM (
            SELECT * FROM messages
            WHERE provider = ?1 AND account_id = ?2 AND mailbox_identity_key = ?3
              AND rfc_message_id = ?4 AND logical_of IS NULL AND provider_message_id <> ?5
            UNION ALL
            SELECT * FROM messages
            WHERE provider = ?1 AND account_id = ?2 AND mailbox_identity_key IS NULL
              AND rfc_message_id = ?4 AND logical_of IS NULL AND provider_message_id <> ?5
        ) AS m
        WHERE {_effective_message_identity_sql("m")} = ?3
        ORDER BY {_logical_message_rank_sql("m")}, m.provider_message_id
        LIMIT 1""",
        (provider, account_id, mailbox_identity_key, rfc_message_id, other_than),
    ).fetchone()
    return str(row["message_id"]) if row is not None else None


def _stored_source_membership_sql() -> str:
    """Canonical rows for a source; parameters are provider, account, mailbox, source."""
    return f"""SELECT COALESCE(m.logical_of, m.message_id) AS logical_id FROM (
        SELECT provider, account_id, mailbox_identity_key, logical_of, message_id FROM messages
        WHERE provider = ?1 AND account_id = ?2
          AND mailbox_identity_key = ?3 AND provider_message_id = ?4
        UNION ALL
        SELECT provider, account_id, mailbox_identity_key, logical_of, message_id FROM messages
        WHERE provider = ?1 AND account_id = ?2
          AND mailbox_identity_key IS NULL AND provider_message_id = ?4
    ) AS m
    WHERE {_effective_message_identity_sql("m")} = ?3
    UNION ALL
    SELECT message_id AS logical_id FROM message_locations
    WHERE provider = ?1 AND account_id = ?2
      AND mailbox_identity_key = ?3 AND provider_message_id = ?4"""


def _bind_pending_legacy_identity(
    db: sqlite3.Connection,
    provider: str,
    account_id: str,
    *,
    message_id: str | None = None,
) -> None:
    """Bind only workable legacy rows whose effective identity is the connected mailbox."""
    rows = db.execute(
        f"""SELECT m.message_id, m.provider_message_id,
            {_effective_message_identity_sql("m")} AS identity
        FROM messages AS m
        WHERE m.provider = ?1 AND m.account_id = ?2
          AND m.mailbox_identity_key IS NULL AND m.status = 'pending'
          AND m.logical_of IS NULL AND (?3 IS NULL OR m.message_id = ?3)
          AND {_effective_message_identity_sql("m")} = (
              SELECT account.mailbox_identity_key FROM mail_accounts AS account
              WHERE account.provider = m.provider AND account.account_id = m.account_id
          )""",
        (provider, account_id, message_id),
    ).fetchall()
    for row in rows:
        root = str(row["message_id"])
        collision = db.execute(
            """SELECT message_id, logical_of FROM messages
            WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?
              AND provider_message_id = ?""",
            (provider, account_id, row["identity"], row["provider_message_id"]),
        ).fetchone()
        if collision is None:
            db.execute(
                "UPDATE messages SET mailbox_identity_key = ? WHERE message_id = ?",
                (row["identity"], root),
            )
            continue
        if collision["logical_of"] != root:
            raise RuntimeError("legacy pending source collides outside its logical unit")
        # The current copy already owns the immutable source identity. Promote it
        # instead of assigning that identity twice; stored history stays on each row.
        successor = str(collision["message_id"])
        db.execute("UPDATE messages SET logical_of = NULL WHERE message_id = ?", (successor,))
        db.execute(
            "UPDATE messages SET logical_of = ? WHERE message_id = ? OR logical_of = ?",
            (successor, root, root),
        )
        _reparent_logical_sources(db, root, successor)
        _requeue_if_skipped(db, successor)


# A run whose source row duplicates another message (logical_of) is not work
# (contract D-identity): the queues read logical rows, and so do the notifications.
_RUN_OF_A_CHILD_ROW = """EXISTS (
    SELECT 1 FROM messages AS child
    WHERE child.logical_of IS NOT NULL
      AND child.provider = r.provider AND child.account_id = r.account_id
      AND (
          (child.mailbox_identity_key IS NOT NULL
           AND message_source_key(
                 child.provider, child.account_id, child.provider_message_id,
                 child.mailbox_identity_key
               ) = r.source_message_key)
          OR (child.mailbox_identity_key IS NULL
              AND message_source_key(
                    child.provider, child.account_id, child.provider_message_id
                  ) = r.source_message_key)
      )
)"""


def _effective_cutoff_sql(alias: str, *, include_recovery: bool = True) -> str:
    """The cutoff for a copy under `alias`: an account under Gmail recovery keeps
    the recovery's frozen cutoff when it is earlier. Takes two parameters, both the
    cutoff epoch."""
    if not include_recovery:
        return "MIN(?, ?)"
    return f"""MIN(?, COALESCE((
        SELECT aware_iso_epoch(recovery.retention_cutoff)
        FROM gmail_recovery_state AS recovery
        WHERE recovery.provider = {alias}.provider
          AND recovery.account_id = {alias}.account_id
          AND recovery.mailbox_identity_key = {alias}.mailbox_identity_key
    ), ?))"""


def _logical_messages_past_cutoff_sql(
    cutoff_epoch: float, stamp_epoch: float, *, include_recovery: bool = True,
    canonical_ids: Iterable[str] | None = None,
) -> tuple[str, tuple[float, ...]]:
    """The logical messages whose received time is past the cutoff (contract D-scope).

    A logical message's received time is its newest copy's (contract D-identity):
    a row by its received time (a future-dated row by its discovery time), or a
    copy recorded only as a location by its own received time. An account under
    Gmail recovery keeps the recovery's frozen cutoff when it is earlier. Fetching,
    analysis, and Connect act only on messages not named here. The purge deletes
    them today; a purge that keeps more (a followed thread, contract D-scope)
    decides that separately and must not widen what is fetched.
    """
    selected = tuple(canonical_ids) if canonical_ids is not None else ()
    selection = (
        "WHERE COALESCE(logical_of,message_id) IN (" + ",".join("?" for _ in selected) + ")"
        if selected else ("WHERE 0" if canonical_ids is not None else "")
    )
    row_expired = f"""aware_iso_epoch(received_at) IS NULL
        OR (
            aware_iso_epoch(received_at) > ?
            AND (
                aware_iso_epoch(discovered_at) IS NULL
                OR aware_iso_epoch(discovered_at) < ?
                OR aware_iso_epoch(discovered_at) > ?
            )
        )
        OR (
            aware_iso_epoch(received_at) <= ?
            AND aware_iso_epoch(received_at) <
                {_effective_cutoff_sql("messages", include_recovery=include_recovery)}
        )"""
    sql = f"""SELECT canonical FROM (
            SELECT COALESCE(logical_of, message_id) AS canonical,
                   MIN(CASE WHEN ({row_expired}) THEN 1 ELSE 0 END) AS all_expired
            FROM messages {selection} GROUP BY canonical
        ) WHERE all_expired = 1
          AND NOT EXISTS (
              SELECT 1 FROM message_locations AS l
              WHERE l.message_id = canonical AND l.received_at IS NOT NULL
                AND aware_iso_epoch(l.received_at) >=
                    {_effective_cutoff_sql("l", include_recovery=include_recovery)}
          )"""
    return sql, (
        stamp_epoch, cutoff_epoch, stamp_epoch, stamp_epoch, cutoff_epoch, cutoff_epoch,
        *selected, cutoff_epoch, cutoff_epoch,
    )


def _requeue_if_skipped(db: sqlite3.Connection, message_id: str) -> None:
    """A message skipped because its only copy was gone is analyzed once a copy exists.

    Called wherever a source identity is recorded for a logical message (the
    capture of a second copy, and a polled location), so the one path that can
    make the message readable again is the one that queues it.
    """
    cursor = db.execute(
        """UPDATE messages SET status = 'pending', attempts = 0, next_retry_at = NULL,
            last_error = NULL
        WHERE message_id = ? AND status = 'skipped'""",
        (message_id,),
    )
    if cursor.rowcount:
        row = db.execute(
            "SELECT provider, account_id FROM messages WHERE message_id = ?", (message_id,),
        ).fetchone()
        _bind_pending_legacy_identity(
            db, str(row["provider"]), str(row["account_id"]), message_id=message_id,
        )


def _record_recipients(
    db: sqlite3.Connection, *, message_id: str, to: tuple[str, ...], cc: tuple[str, ...]
) -> int:
    """Store a logical message's To and Cc once (D-attribution reads them).

    A row that has recipients keeps them. A retained row has none, since the
    migration cannot reconstruct headers, and gets them from the first fetch
    that carries them: a second copy, or a known id polled again.
    """
    rows = [
        (message_id, field, position, address)
        for field, addresses in (("to", to), ("cc", cc))
        for position, address in enumerate(addresses)
    ]
    if not rows:
        return 0
    present = db.execute(
        "SELECT 1 FROM message_recipients WHERE message_id = ? LIMIT 1", (message_id,)
    ).fetchone()
    if present is not None:
        return 0
    db.executemany(
        """INSERT OR IGNORE INTO message_recipients(message_id, field, position, address)
        VALUES (?, ?, ?, ?)""",
        rows,
    )
    return len(rows)


def _record_locations(
    db: sqlite3.Connection,
    *,
    message_id: str,
    provider: str,
    account_id: str,
    mailbox_identity_key: str,
    provider_message_id: str,
    locations: Iterable[str],
    observed_at: str,
    scope_complete: bool,
    headers_observed: bool,
    received_at: str | None = None,
) -> int:
    """One transactional source-observation owner (contract D-identity)."""
    locations = frozenset(locations)
    if locations:
        body_state.note_returned_source(db, message_id)
    if not locations <= MESSAGE_LOCATIONS:
        raise ValueError("unknown message location")
    if headers_observed and not locations:
        raise ValueError("header observation requires an admitted location")
    at = datetime.fromisoformat(observed_at)
    if at.tzinfo is None:
        raise ValueError("source observation time requires a timezone")
    at = at.astimezone(UTC)
    stamp = at.isoformat()
    source = (provider, account_id, mailbox_identity_key, provider_message_id)
    earlier = db.execute(
        """SELECT headers_observed_at, folder_observed_at, folder_complete
        FROM message_source_observations WHERE provider = ? AND account_id = ?
        AND mailbox_identity_key = ? AND provider_message_id = ?""",
        source,
    ).fetchone()
    header_at = stamp if headers_observed else None
    selected_at, complete = stamp, scope_complete
    if earlier is not None:
        prior_at = datetime.fromisoformat(earlier["folder_observed_at"])
        # Wall-clock rollback can defer a genuinely newer event;
        # the next observation/discovery repairs it (accepted plan oversight P3).
        if prior_at > at:
            selected_at, complete = earlier["folder_observed_at"], bool(earlier["folder_complete"])
        elif prior_at == at:
            complete = scope_complete and bool(earlier["folder_complete"])
        prior_header = earlier["headers_observed_at"]
        if prior_header is not None and (
            header_at is None or datetime.fromisoformat(prior_header) > at
        ):
            header_at = prior_header
    db.execute(
        """INSERT INTO message_source_observations(
            message_id, provider, account_id, mailbox_identity_key, provider_message_id,
            headers_observed_at, folder_observed_at, folder_complete
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider, account_id, mailbox_identity_key, provider_message_id)
        DO UPDATE SET message_id = excluded.message_id,
            headers_observed_at = excluded.headers_observed_at,
            folder_observed_at = excluded.folder_observed_at,
            folder_complete = excluded.folder_complete""",
        (message_id, *source, header_at, selected_at, int(complete)),
    )
    recorded_at = selected_at if complete and header_at is not None else None
    recorded = 0
    for location in sorted(locations):
        recorded += db.execute(
            """INSERT OR IGNORE INTO message_locations(
                message_id, provider, account_id, mailbox_identity_key,
                provider_message_id, location, recorded_at, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (message_id, *source, location, recorded_at, received_at),
        ).rowcount
    db.execute(
        """UPDATE message_locations
        SET recorded_at = ?, received_at = COALESCE(?, received_at)
        WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?
          AND provider_message_id = ?""",
        (recorded_at, received_at, *source),
    )
    return recorded


def _migrate_source_observations(db: sqlite3.Connection, observed_at: str) -> None:
    """Do not reconstruct header evidence from schema-30 proxies."""
    rows = db.execute(
        """SELECT DISTINCT message_id, provider, account_id, mailbox_identity_key,
        provider_message_id FROM message_locations"""
    ).fetchall()
    # Discard proxy evidence if a test/partially initialized old schema carries it.
    db.execute("DELETE FROM message_source_observations")
    for row in rows:
        _record_locations(
            db,
            message_id=row["message_id"],
            provider=row["provider"],
            account_id=row["account_id"],
            mailbox_identity_key=row["mailbox_identity_key"],
            provider_message_id=row["provider_message_id"],
            locations=(),
            observed_at=observed_at,
            scope_complete=False,
            headers_observed=False,
        )


def _ensure_sent_capture_tables(db: sqlite3.Connection) -> None:
    """Schema 30 tables and columns. They precede the thread-identity step, whose
    survivor ranking reads message_locations."""
    columns = {str(row["name"]) for row in db.execute("PRAGMA table_info(messages)").fetchall()}
    for column, definition in {
        "logical_of": "TEXT",
        "capture_timezone": "TEXT CHECK (capture_timezone IS NULL OR capture_timezone <> '')",
    }.items():
        if column not in columns:
            db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
    recovery_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(gmail_recovery_state)").fetchall()
    }
    if "query_scope" not in recovery_columns:
        # Pages saved before schema 30 were read under both folders.
        db.execute(
            "ALTER TABLE gmail_recovery_state ADD COLUMN query_scope TEXT NOT NULL"
            f" DEFAULT '{FULL_FOLDER_SCOPE}'"
        )
    _execute_transactional_script(db, SENT_CAPTURE_SCHEMA)
    location_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(message_locations)").fetchall()
    }
    if "received_at" not in location_columns:
        db.execute("ALTER TABLE message_locations ADD COLUMN received_at TEXT")
    attachment_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(message_attachments)").fetchall()
    }
    if "source_provider_message_id" not in attachment_columns:
        db.execute("ALTER TABLE message_attachments ADD COLUMN source_provider_message_id TEXT")


@dataclass(frozen=True)
class _SourceIdentity:
    provider: str
    account_id: str
    mailbox_identity_key: str | None
    provider_message_id: str
    received_at: str


@dataclass(frozen=True)
class _LogicalUnit:
    rows: tuple[str, ...]
    sources: tuple[_SourceIdentity, ...]


def _unit_rows(db: sqlite3.Connection, canonicals: Sequence[str]) -> list[str]:
    """Every row of the logical messages with these canonical ids (D-identity)."""
    if not canonicals:
        return []
    rows = set()
    for offset in range(0, len(canonicals), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
        chunk = canonicals[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
        placeholders = ", ".join("?" for _ in chunk)
        rows.update(
            str(row["message_id"])
            for row in db.execute(
                f"""SELECT message_id FROM messages
            WHERE message_id IN ({placeholders}) OR logical_of IN ({placeholders})
            ORDER BY message_id""",
                (*chunk, *chunk),
            )
        )
    return sorted(rows)


def _logical_unit_members_sql(alias: str, canonical: str) -> str:
    return f"({alias}.message_id={canonical} OR {alias}.logical_of={canonical})"


def _logical_unit(db: sqlite3.Connection, message_id: str) -> _LogicalUnit | None:
    """The rows and source identities that are one logical message (D-identity)."""
    row = db.execute(
        "SELECT COALESCE(logical_of, message_id) AS canonical FROM messages WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    if row is None:
        return None
    canonical = str(row["canonical"])
    members = db.execute(
        f"""SELECT message_id, provider, account_id, mailbox_identity_key,
            provider_message_id, received_at
        FROM messages member WHERE {_logical_unit_members_sql("member", "?")}
        ORDER BY message_id""",
        (canonical, canonical),
    ).fetchall()
    sources = {
        (
            str(m["provider"]),
            str(m["account_id"]),
            str(m["mailbox_identity_key"]) if m["mailbox_identity_key"] is not None else None,
            str(m["provider_message_id"]),
        ): str(m["received_at"])
        for m in members
    }
    located = db.execute(
        """SELECT m.provider, m.account_id, l.mailbox_identity_key, l.provider_message_id,
            COALESCE(l.received_at, m.received_at) AS received_at
        FROM message_locations AS l JOIN messages AS m ON m.message_id = l.message_id
        WHERE l.message_id = ?""",
        (canonical,),
    ).fetchall()
    for located_row in located:
        key = (
            str(located_row["provider"]),
            str(located_row["account_id"]),
            str(located_row["mailbox_identity_key"]),
            str(located_row["provider_message_id"]),
        )
        sources.setdefault(key, str(located_row["received_at"]))
    return _LogicalUnit(
        rows=tuple(str(m["message_id"]) for m in members),
        sources=tuple(_SourceIdentity(*key, received_at) for key, received_at in sources.items()),
    )


def _refresh_logical_messages_view(db: sqlite3.Connection) -> None:
    """The rows that are messages to readers (contract D-identity), defined once.

    A row that duplicates another through logical_of is a stored copy: it keeps its
    summary, attachments, and automation runs, and is listed, queued, counted, and
    notified only through its canonical row. Every reader that treats rows as
    messages selects from this view; readers of storage units (delete, suppress,
    locations) read the table. Recreated after the migrations, so the columns are
    always the current ones.
    """
    db.execute("DROP VIEW IF EXISTS logical_messages")
    eligible = " AND " + removal.RECORD.available_sql("messages") if removal.has_schema(db) else ""
    db.execute(
        "CREATE VIEW logical_messages AS SELECT * FROM messages WHERE logical_of IS NULL" + eligible
    )


def _migrate_sent_capture(db: sqlite3.Connection, observed_at: str) -> None:
    """Schema 30 rows: every message has a location; rows that are one message coalesce."""
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_messages_logical_identity
        ON messages(provider, account_id, mailbox_identity_key, rfc_message_id)"""
    )
    # Every retained row was captured from the Inbox. A legacy row without a
    # mailbox identity records a location only under a proven legacy identity,
    # as M1 keyed it.
    unlocated = db.execute(
        f"""SELECT m.message_id, m.provider, m.account_id,
            {_effective_message_identity_sql("m")} AS effective_identity,
            m.provider_message_id, m.discovered_at
        FROM messages AS m
        WHERE m.logical_of IS NULL
          AND NOT EXISTS (SELECT 1 FROM message_locations AS l WHERE l.message_id = m.message_id)
        ORDER BY m.message_id"""
    ).fetchall()
    for row in unlocated:
        identity = row["effective_identity"]
        if identity is None:
            continue
        _record_locations(
            db,
            message_id=str(row["message_id"]),
            provider=str(row["provider"]),
            account_id=str(row["account_id"]),
            mailbox_identity_key=str(identity),
            provider_message_id=str(row["provider_message_id"]),
            locations=(INBOX_LOCATION,),
            # Assumed, not observed: the pre-M2 poller admitted from the Inbox only.
            observed_at=observed_at,
            scope_complete=False,
            headers_observed=False,
        )
    # Rows sharing a logical identity are one message (contract D-identity): the
    # row in the most advanced processing state keeps the identity (notified, then
    # analyzed, then pending; ties to the smallest source identity), so the message
    # is neither analyzed nor notified twice and no completed result hides behind a
    # pending copy. The others point to it and their locations move. No row is
    # deleted, so per-row history survives.
    # A legacy row without an identity belongs to the account's proven one, as the
    # locations and threads above keyed it; the rank orders completed work first.
    candidates = db.execute(
        f"""SELECT m.message_id, m.provider, m.account_id,
            {_effective_message_identity_sql("m")} AS effective_identity,
            m.rfc_message_id, m.provider_message_id,
            {_logical_message_rank_sql("m")} AS rank
        FROM messages AS m
        WHERE m.logical_of IS NULL AND m.rfc_message_id IS NOT NULL
        ORDER BY rank, m.provider_message_id"""
    ).fetchall()
    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for row in candidates:
        identity = row["effective_identity"]
        if identity is None:
            continue
        key = (
            str(row["provider"]),
            str(row["account_id"]),
            str(identity),
            str(row["rfc_message_id"]),
        )
        groups.setdefault(key, []).append(str(row["message_id"]))
    for members in groups.values():
        if len(members) < 2:
            continue
        canonical = members[0]
        for duplicate in members[1:]:
            db.execute(
                "UPDATE messages SET logical_of = ? WHERE message_id = ?", (canonical, duplicate)
            )
            _reparent_logical_sources(db, duplicate, canonical)


MAX_THREAD_KEY_BYTES = 512


def _provider_thread_key(thread_id: str | None) -> str:
    """Gmail threadId or Microsoft conversationId as the thread key (contract D-identity).

    An id over the key bound is hashed, so every message of that thread still
    shares one key; a message without one forms its own thread.
    """
    if not thread_id:
        return str(uuid.uuid4())
    encoded = thread_id.encode("utf-8")
    if len(encoded) <= MAX_THREAD_KEY_BYTES:
        return thread_id
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _require_vendor(db: sqlite3.Connection, vendor_id: str) -> None:
    if db.execute("SELECT 1 FROM vendors WHERE vendor_id = ?", (vendor_id,)).fetchone() is None:
        raise KeyError(vendor_id)


def _migrate_thread_identity(db: sqlite3.Connection) -> None:
    """Add schema-29 thread keys and vendor records; key retained rows once."""
    columns = {str(row["name"]) for row in db.execute("PRAGMA table_info(messages)").fetchall()}
    for column, definition in {
        "thread_key": (
            "TEXT CHECK (thread_key IS NULL OR "
            f"length(CAST(thread_key AS BLOB)) <= {MAX_THREAD_KEY_BYTES})"
        ),
        "rfc_message_id": "TEXT CHECK (rfc_message_id IS NULL OR length(rfc_message_id) <= 998)",
    }.items():
        if column not in columns:
            db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
    _execute_transactional_script(db, THREAD_IDENTITY_SCHEMA)
    # Every retained row gets a key (contract D-identity), through the same
    # functions as capture.
    # IMAP stored the raw Message-ID header as thread_id. Each row goes through
    # the same parser and keying functions as capture. A row without a valid id,
    # or a legacy row stored without an identity whose mailbox was never proven
    # continuous with the current one, forms its own component. Reply headers
    # were never fetched, so every row is listed for M2's sync to complete.
    legacy = db.execute(
        f"""SELECT m.message_id, m.provider, m.account_id,
            {_effective_message_identity_sql("m")} AS effective_identity, m.thread_id
        FROM messages AS m WHERE m.thread_key IS NULL ORDER BY m.message_id"""
    ).fetchall()
    for row in legacy:
        provider, account_id = str(row["provider"]), str(row["account_id"])
        if provider != "imap":
            db.execute(
                "UPDATE messages SET thread_key = ? WHERE message_id = ?",
                (_provider_thread_key(row["thread_id"]), row["message_id"]),
            )
            continue
        identity = row["effective_identity"]
        rfc_id = normalize_message_id(row["thread_id"])
        thread_key = str(uuid.uuid4())
        if rfc_id is not None and identity is not None:
            scope = (provider, account_id, str(identity))
            thread_key, merged = _imap_thread_key(db, scope=scope, ids=(rfc_id,))
            _apply_imap_component(
                db, scope=scope, thread_key=thread_key, merged=merged, ids=(rfc_id,)
            )
        db.execute(
            "UPDATE messages SET thread_key = ?, rfc_message_id = ? WHERE message_id = ?",
            (thread_key, rfc_id, row["message_id"]),
        )
        db.execute(
            "INSERT OR IGNORE INTO imap_reply_header_gaps(message_id) VALUES (?)",
            (row["message_id"],),
        )


def _imap_thread_key(
    db: sqlite3.Connection,
    *,
    scope: tuple[str, str, str],
    ids: tuple[str, ...],
    cached_rank: bool = False,
    existing_thread_key: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Return (thread key, components to merge into it) for an IMAP message's ids.

    The survivor is the component whose smallest member, under the canonical
    order (source identity in byte order), sorts first (contract D-identity).
    """
    if not ids:
        return existing_thread_key or str(uuid.uuid4()), ()
    placeholders = ", ".join("?" for _ in ids)
    keys = [
        str(row["thread_key"])
        for row in db.execute(
            f"""SELECT DISTINCT thread_key FROM imap_thread_ids
            WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?
              AND rfc_id IN ({placeholders})""",
            (*scope, *ids),
        ).fetchall()
    ]
    if existing_thread_key is not None and existing_thread_key not in keys:
        keys.append(existing_thread_key)
    if not keys:
        return str(uuid.uuid4()), ()

    def rank(key: str) -> tuple[int, str]:
        if cached_rank:
            row = db.execute(
                "SELECT canonical_source_identity FROM thread_follow WHERE provider=? "
                "AND account_id=? AND mailbox_identity_key=? AND thread_key=?",
                (*scope, key),
            ).fetchone()
            return (0, str(row[0])) if row is not None else (1, key)
        # Canonical order (contract D-identity): a logical message sorts by the
        # smallest source identity across every recorded location.
        smallest = db.execute(
            """SELECT MIN(source) AS smallest FROM (
                SELECT provider_message_id AS source FROM messages
                WHERE provider = ?1 AND account_id = ?2 AND thread_key = ?3
                UNION ALL
                SELECT l.provider_message_id FROM message_locations AS l
                JOIN messages AS m ON m.message_id = l.message_id
                WHERE m.provider = ?1 AND m.account_id = ?2 AND m.thread_key = ?3
            )""",
            (scope[0], scope[1], key),
        ).fetchone()["smallest"]
        return (0, str(smallest)) if smallest is not None else (1, key)

    survivor = min(keys, key=rank)
    return survivor, tuple(key for key in keys if key != survivor)


def _apply_imap_component(
    db: sqlite3.Connection,
    *,
    scope: tuple[str, str, str],
    thread_key: str,
    merged: tuple[str, ...],
    ids: tuple[str, ...],
) -> None:
    """Merge components into the survivor and register ids; the single re-key owner."""
    if (
        merged
        and db.execute("SELECT 1 FROM sqlite_master WHERE name='thread_watermarks'").fetchone()
    ):
        for key in (thread_key, *merged):
            db.execute(
                "DELETE FROM thread_watermarks WHERE provider=? AND account_id=? "
                "AND mailbox_identity_key=? AND thread_key=?",
                (*scope, key),
            )
    if merged and db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='reconcile_catchup'"
    ).fetchone():
        # Re-key obligations before D-derived removes the losing follow rows.
        for old_key in merged:
            db.execute(
                """INSERT INTO reconcile_catchup(
                provider,account_id,mailbox_identity_key,generation,thread_key,target)
                SELECT provider,account_id,mailbox_identity_key,generation,?,target
                FROM reconcile_catchup WHERE provider=? AND account_id=?
                AND mailbox_identity_key=? AND thread_key=?
                ON CONFLICT(provider,account_id,mailbox_identity_key,generation,thread_key)
                DO UPDATE SET target=MAX(target,excluded.target)""",
                (thread_key, *scope, old_key),
            )
            db.execute(
                "DELETE FROM reconcile_catchup WHERE provider=? AND account_id=? "
                "AND mailbox_identity_key=? AND thread_key=?", (*scope, old_key),
            )
    for old_key in merged:
        # Keys are UUIDv4s, so provider, account, and key identify a component's
        # rows, including legacy messages stored without a mailbox identity.
        for table in ("messages", "imap_thread_ids"):
            db.execute(
                f"""UPDATE {table} SET thread_key = ?
                WHERE provider = ? AND account_id = ? AND thread_key = ?""",
                (thread_key, scope[0], scope[1], old_key),
            )
        db.execute(
            "UPDATE thread_key_aliases SET survivor_key = ? WHERE survivor_key = ?",
            (thread_key, old_key),
        )
        db.execute(
            """INSERT INTO thread_key_aliases(old_key, survivor_key) VALUES (?, ?)
            ON CONFLICT(old_key) DO UPDATE SET survivor_key = excluded.survivor_key""",
            (old_key, thread_key),
        )
    for rfc_id in ids:
        db.execute(
            """INSERT OR IGNORE INTO imap_thread_ids(
                provider, account_id, mailbox_identity_key, rfc_id, thread_key
            ) VALUES (?, ?, ?, ?, ?)""",
            (*scope, rfc_id, thread_key),
        )


def _migrate_automation_fires_v21(db: sqlite3.Connection) -> None:
    for trigger in (
        "messages_delete_connect_attachment_jobs",
        "connect_jobs_delete_linked_automation_fires",
        "messages_delete_pending_automation_fires",
        "automation_fire_attempts_immutable_update",
        "automation_fire_attempts_require_fire",
        "automation_fires_require_sources",
    ):
        db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    db.execute("DROP INDEX IF EXISTS idx_automation_fires_state")
    db.execute("DROP INDEX IF EXISTS idx_automation_fires_message")
    db.execute("ALTER TABLE automation_fire_attempts RENAME TO automation_fire_attempts_v20")
    db.execute("ALTER TABLE automation_fires RENAME TO automation_fires_v20")
    _execute_transactional_script(db, _AUTOMATION_FIRE_TABLES_SQL)
    migrated_at = datetime.now(UTC).isoformat()
    db.execute(
        """INSERT INTO automation_fires(
            fire_id, event_id, rule_id, rule_version, message_id, part_id,
            action_kind, state, state_version, reason, current_attempt_no, job_id,
            prepared_identity_sha256, prepared_identity_json, confirmed,
            pending_since, authorized_pending_seconds, created_at, updated_at
        ) SELECT fire_id, event_id, rule_id, rule_version, message_id, part_id,
            action_kind, state, state_version, NULL, 1, NULL, NULL, NULL, 0,
            ?, 0, created_at, updated_at
        FROM automation_fires_v20""",
        (migrated_at,),
    )
    db.execute(
        """INSERT INTO automation_fire_attempts(
            fire_id, attempt_no, dispatch_request_id, job_id, created_at
        ) SELECT fire_id, attempt_no, dispatch_request_id, NULL, created_at
        FROM automation_fire_attempts_v20"""
    )
    db.execute("DROP TABLE automation_fire_attempts_v20")
    db.execute("DROP TABLE automation_fires_v20")


def _migrate_automation_fires_v22(db: sqlite3.Connection) -> None:
    for trigger in (
        "messages_delete_connect_attachment_jobs",
        "connect_jobs_delete_linked_automation_fires",
        "messages_delete_pending_automation_fires",
        "automation_fire_attempts_immutable_update",
        "automation_fire_attempts_require_fire",
        "automation_fires_require_sources",
    ):
        db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    db.execute("DROP INDEX IF EXISTS idx_automation_fires_state")
    db.execute("DROP INDEX IF EXISTS idx_automation_fires_message")
    db.execute("ALTER TABLE automation_fire_attempts RENAME TO automation_fire_attempts_v21")
    db.execute("ALTER TABLE automation_fires RENAME TO automation_fires_v21")
    _execute_transactional_script(db, _AUTOMATION_FIRE_TABLES_SQL)
    db.execute(
        """INSERT INTO automation_fires(
            fire_id, event_id, rule_id, rule_version, message_id, part_id,
            action_kind, state, state_version, reason, current_attempt_no, job_id,
            prepared_identity_sha256, prepared_identity_json, confirmed,
            pending_since, authorized_pending_seconds, created_at, updated_at
        ) SELECT fire_id, event_id, rule_id, rule_version, message_id, part_id,
            action_kind, state, state_version, reason, current_attempt_no, job_id,
            prepared_identity_sha256, prepared_identity_json, confirmed,
            pending_since, authorized_pending_seconds, created_at, updated_at
        FROM automation_fires_v21"""
    )
    db.execute(
        """INSERT INTO automation_fire_attempts(
            fire_id, attempt_no, dispatch_request_id, job_id, created_at
        ) SELECT fire_id, attempt_no, dispatch_request_id, job_id, created_at
        FROM automation_fire_attempts_v21"""
    )
    db.execute("DROP TABLE automation_fire_attempts_v21")
    db.execute("DROP TABLE automation_fires_v21")


def _ensure_automate_core_schema(db: sqlite3.Connection, current_version: int) -> None:
    """Install automation authority and cross-version completion fences."""
    _execute_transactional_script(db, _AUTOMATE_CORE_TABLES_SQL)
    _execute_transactional_script(db, _AUTOMATION_FIRE_TABLES_SQL)
    fire_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(automation_fires)").fetchall()
    }
    if "job_id" not in fire_columns:
        _migrate_automation_fires_v21(db)
    elif current_version == 21:
        _migrate_automation_fires_v22(db)
    db.execute("DROP TRIGGER IF EXISTS messages_delete_pending_automation_fires")
    db.execute("DROP TRIGGER IF EXISTS connect_jobs_delete_linked_automation_fires")
    db.execute("DROP TRIGGER IF EXISTS automation_fires_require_sources")
    _execute_transactional_script(db, _AUTOMATION_FIRE_TABLES_SQL)
    db.execute("DROP TRIGGER IF EXISTS messages_delete_connect_attachment_jobs")
    db.execute(_CONNECT_JOBS_DELETE_TRIGGER_V19_SQL)

    account_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(mail_accounts)").fetchall()
    }
    for column, definition in {
        "mailbox_identity_key": (
            "TEXT CHECK (mailbox_identity_key IS NULL OR length(mailbox_identity_key) = 64)"
        ),
        "legacy_identity_status": (
            "TEXT NOT NULL DEFAULT 'unresolved' CHECK "
            "(legacy_identity_status IN ('continuity_proven', 'replacement', 'unresolved'))"
        ),
        "legacy_identity_key": (
            "TEXT CHECK (legacy_identity_key IS NULL OR length(legacy_identity_key) = 64)"
        ),
    }.items():
        if column not in account_columns:
            db.execute(f"ALTER TABLE mail_accounts ADD COLUMN {column} {definition}")

    message_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(messages)").fetchall()
    }
    for column, definition in {
        "mailbox_identity_key": (
            "TEXT CHECK (mailbox_identity_key IS NULL OR length(mailbox_identity_key) = 64)"
        ),
        "rules_revision_at_analysis": (
            "INTEGER CHECK (rules_revision_at_analysis IS NULL OR rules_revision_at_analysis >= 0)"
        ),
        "rules_evaluation_error": (
            "TEXT CHECK (rules_evaluation_error IS NULL OR rules_evaluation_error = "
            "'automation_fanout_limit')"
        ),
    }.items():
        if column not in message_columns:
            db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")

    attachment_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(message_attachments)").fetchall()
    }
    if "byte_size_known" not in attachment_columns:
        db.execute(
            "ALTER TABLE message_attachments ADD COLUMN byte_size_known "
            "INTEGER NOT NULL DEFAULT 1 CHECK (byte_size_known IN (0, 1))"
        )

    if current_version < 20:
        analyzed_predicate = (
            "status <> 'pending' OR analysis_at IS NOT NULL"
            if "analysis_at" in message_columns
            else "status <> 'pending'"
        )
        db.execute(f"UPDATE messages SET rules_revision_at_analysis = 0 WHERE {analyzed_predicate}")
        db.execute(
            """INSERT OR IGNORE INTO legacy_mailbox_markers(
                provider, account_id, message_key, expires_at
            ) SELECT provider, account_id, message_key, expires_at
            FROM suppressed_messages"""
        )

    db.execute("DROP INDEX IF EXISTS idx_messages_source_identity")
    db.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_source_identity_v20
        ON messages(provider, account_id, mailbox_identity_key, provider_message_id)"""
    )
    _execute_transactional_script(
        db,
        """
        CREATE TRIGGER IF NOT EXISTS messages_require_mailbox_identity_insert
        BEFORE INSERT ON messages
        WHEN NEW.mailbox_identity_key IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'message mailbox identity is required');
        END;
        CREATE TRIGGER IF NOT EXISTS messages_require_rule_revision_completion
        BEFORE UPDATE OF status ON messages
        WHEN OLD.status = 'pending' AND NEW.status = 'analyzed'
          AND NEW.rules_revision_at_analysis IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'analysis rule revision is required');
        END;
        """,
    )


def _ensure_gmail_label_schema(db: sqlite3.Connection) -> None:
    recovery_table = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='gmail_recovery_state'"
    ).fetchone()
    legacy_recovery_table = False
    if recovery_table is not None:
        recovery_columns = {
            str(row["name"])
            for row in db.execute("PRAGMA table_info(gmail_recovery_state)").fetchall()
        }
        legacy_recovery_table = "retention_cutoff" not in recovery_columns
        if legacy_recovery_table:
            db.execute("DROP TRIGGER IF EXISTS gmail_recovery_state_immutable")
            db.execute(
                "ALTER TABLE gmail_recovery_state RENAME TO gmail_recovery_state_v24"
            )
    db.execute("DROP TRIGGER IF EXISTS gmail_label_validations_require_snapshot_selector")
    _execute_transactional_script(
        db,
        """
        CREATE TABLE IF NOT EXISTS gmail_label_selector_sets (
          provider TEXT NOT NULL CHECK (provider = 'gmail'),
          account_id TEXT NOT NULL CHECK (
            account_id <> '' AND length(CAST(account_id AS BLOB)) <= 128
          ),
          current_mailbox_identity_key TEXT NOT NULL CHECK (
            length(current_mailbox_identity_key) = 64
            AND current_mailbox_identity_key = lower(current_mailbox_identity_key)
            AND current_mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
          ),
          revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (provider, account_id)
        );
        CREATE TABLE IF NOT EXISTS gmail_label_selectors (
          selector_id TEXT PRIMARY KEY CHECK (length(selector_id) = 36),
          provider TEXT NOT NULL CHECK (provider = 'gmail'),
          account_id TEXT NOT NULL CHECK (
            account_id <> '' AND length(CAST(account_id AS BLOB)) <= 128
          ),
          mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key = lower(mailbox_identity_key)
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
          ),
          label_id TEXT NOT NULL CHECK (
            label_id <> '' AND length(CAST(label_id AS BLOB)) <= 512
          ),
          selected_display_name TEXT NOT NULL CHECK (
            selected_display_name <> ''
            AND length(CAST(selected_display_name AS BLOB)) <= 1024
          ),
          created_at TEXT NOT NULL,
          UNIQUE (provider, account_id, mailbox_identity_key, label_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gmail_label_selectors_account
          ON gmail_label_selectors(provider, account_id, selector_id);
        CREATE TRIGGER IF NOT EXISTS gmail_label_selectors_immutable
        BEFORE UPDATE ON gmail_label_selectors
        BEGIN
          SELECT RAISE(ABORT, 'gmail label selectors are immutable');
        END;
        CREATE TABLE IF NOT EXISTS gmail_label_validation_sets (
          provider TEXT NOT NULL CHECK (provider = 'gmail'),
          account_id TEXT NOT NULL CHECK (
            account_id <> '' AND length(CAST(account_id AS BLOB)) <= 128
          ),
          mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key = lower(mailbox_identity_key)
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
          ),
          selector_revision INTEGER NOT NULL CHECK (selector_revision >= 0),
          validated_at TEXT NOT NULL CHECK (validated_at <> ''),
          catalog_state TEXT NOT NULL CHECK (
            catalog_state IN ('current', 'invalid_catalog')
          ),
          PRIMARY KEY (provider, account_id)
        );
        CREATE TABLE IF NOT EXISTS gmail_label_selector_validations (
          selector_id TEXT PRIMARY KEY CHECK (length(selector_id) = 36),
          provider TEXT NOT NULL CHECK (provider = 'gmail'),
          account_id TEXT NOT NULL CHECK (
            account_id <> '' AND length(CAST(account_id AS BLOB)) <= 128
          ),
          mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key = lower(mailbox_identity_key)
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
          ),
          selector_revision INTEGER NOT NULL CHECK (selector_revision >= 0),
          label_id TEXT NOT NULL CHECK (
            label_id <> '' AND length(CAST(label_id AS BLOB)) <= 512
          ),
          status TEXT NOT NULL CHECK (status IN ('active', 'deleted', 'not_user')),
          display_name TEXT NOT NULL CHECK (
            display_name <> '' AND length(CAST(display_name AS BLOB)) <= 1024
          ),
          UNIQUE (provider, account_id, mailbox_identity_key, selector_revision, label_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gmail_label_selector_validations_account
          ON gmail_label_selector_validations(provider, account_id, selector_id);
        CREATE TRIGGER IF NOT EXISTS gmail_label_validation_sets_require_current_scope
        BEFORE INSERT ON gmail_label_validation_sets
        WHEN NOT EXISTS (
          SELECT 1
          FROM gmail_label_selector_sets AS s
          JOIN mail_accounts AS a
            ON a.provider = s.provider AND a.account_id = s.account_id
          WHERE s.provider = NEW.provider AND s.account_id = NEW.account_id
            AND s.current_mailbox_identity_key = NEW.mailbox_identity_key
            AND s.revision = NEW.selector_revision
            AND a.mailbox_identity_key = NEW.mailbox_identity_key
        )
        BEGIN
          SELECT RAISE(ABORT, 'gmail label validation scope is stale');
        END;
        CREATE TRIGGER IF NOT EXISTS gmail_label_validations_require_snapshot_selector
        BEFORE INSERT ON gmail_label_selector_validations
        WHEN NOT EXISTS (
          SELECT 1
          FROM gmail_label_validation_sets AS v
          JOIN gmail_label_selectors AS l
            ON l.provider = v.provider AND l.account_id = v.account_id
          WHERE v.provider = NEW.provider AND v.account_id = NEW.account_id
            AND v.catalog_state = 'current'
            AND v.mailbox_identity_key = NEW.mailbox_identity_key
            AND v.selector_revision = NEW.selector_revision
            AND l.selector_id = NEW.selector_id
            AND l.mailbox_identity_key = NEW.mailbox_identity_key
            AND l.label_id = NEW.label_id
        )
        BEGIN
          SELECT RAISE(ABORT, 'gmail label validation selector is stale');
        END;
        CREATE TRIGGER IF NOT EXISTS gmail_label_validation_sets_immutable
        BEFORE UPDATE ON gmail_label_validation_sets
        BEGIN
          SELECT RAISE(ABORT, 'gmail label validation sets are immutable');
        END;
        CREATE TRIGGER IF NOT EXISTS gmail_label_selector_validations_immutable
        BEFORE UPDATE ON gmail_label_selector_validations
        BEGIN
          SELECT RAISE(ABORT, 'gmail label selector validations are immutable');
        END;
        CREATE TABLE IF NOT EXISTS gmail_recovery_state (
          provider TEXT NOT NULL CHECK (provider = 'gmail'),
          account_id TEXT NOT NULL CHECK (
            account_id <> '' AND length(CAST(account_id AS BLOB)) <= 128
          ),
          mailbox_identity_key TEXT NOT NULL CHECK (
            length(mailbox_identity_key) = 64
            AND mailbox_identity_key = lower(mailbox_identity_key)
            AND mailbox_identity_key NOT GLOB '*[^0-9a-f]*'
          ),
          selector_revision INTEGER NOT NULL CHECK (selector_revision >= 0),
          sender_snapshot_json BLOB NOT NULL CHECK (
            typeof(sender_snapshot_json) = 'blob'
            AND length(sender_snapshot_json) <= 1048576
          ),
          selector_snapshot_json BLOB NOT NULL CHECK (
            typeof(selector_snapshot_json) = 'blob'
            AND length(selector_snapshot_json) <= 1048576
          ),
          recovery_after_exclusive_epoch INTEGER NOT NULL CHECK (
            recovery_after_exclusive_epoch >= 0
          ),
          recovery_before_exclusive_epoch INTEGER NOT NULL CHECK (
            recovery_before_exclusive_epoch > recovery_after_exclusive_epoch
          ),
          retention_cutoff TEXT NOT NULL CHECK (
            aware_iso_epoch(retention_cutoff) IS NOT NULL
            AND aware_iso_epoch(retention_cutoff) >= 0
          ),
          replacement_history_cursor TEXT NOT NULL CHECK (
            replacement_history_cursor <> ''
            AND length(CAST(replacement_history_cursor AS BLOB)) <= 4096
          ),
          page_token TEXT CHECK (
            page_token IS NULL OR length(CAST(page_token AS BLOB)) <= 8192
          ),
          current_page_ids_json BLOB NOT NULL CHECK (
            typeof(current_page_ids_json) = 'blob'
            AND length(current_page_ids_json) <= 524288
          ),
          page_loaded INTEGER NOT NULL DEFAULT 0 CHECK (page_loaded IN (0, 1)),
          next_index INTEGER NOT NULL DEFAULT 0 CHECK (next_index BETWEEN 0 AND 200),
          page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
          terminal_candidate_count INTEGER NOT NULL DEFAULT 0 CHECK (
            terminal_candidate_count >= 0
          ),
          invalid_page_token_count INTEGER NOT NULL DEFAULT 0 CHECK (
            invalid_page_token_count >= 0
          ),
          consecutive_retry_count INTEGER NOT NULL DEFAULT 0 CHECK (
            consecutive_retry_count BETWEEN 0 AND 31
          ),
          state TEXT NOT NULL CHECK (state IN ('collecting', 'backoff', 'degraded')),
          failure_code TEXT,
          next_retry_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY (provider, account_id)
        );
        CREATE TRIGGER IF NOT EXISTS gmail_recovery_state_immutable
        BEFORE UPDATE ON gmail_recovery_state
        WHEN NEW.provider IS NOT OLD.provider
          OR NEW.account_id IS NOT OLD.account_id
          OR NEW.mailbox_identity_key IS NOT OLD.mailbox_identity_key
          OR NEW.selector_revision IS NOT OLD.selector_revision
          OR NEW.sender_snapshot_json IS NOT OLD.sender_snapshot_json
          OR NEW.selector_snapshot_json IS NOT OLD.selector_snapshot_json
          OR NEW.recovery_after_exclusive_epoch IS NOT OLD.recovery_after_exclusive_epoch
          OR NEW.recovery_before_exclusive_epoch IS NOT OLD.recovery_before_exclusive_epoch
          OR NEW.retention_cutoff IS NOT OLD.retention_cutoff
          OR NEW.replacement_history_cursor IS NOT OLD.replacement_history_cursor
          OR NEW.created_at IS NOT OLD.created_at
          OR NEW.page_count < OLD.page_count
          OR NEW.terminal_candidate_count < OLD.terminal_candidate_count
          OR NEW.invalid_page_token_count < OLD.invalid_page_token_count
        BEGIN
          SELECT RAISE(ABORT, 'gmail recovery state is immutable');
        END;
        """,
    )
    validation_set_columns = {
        str(row["name"])
        for row in db.execute("PRAGMA table_info(gmail_label_validation_sets)").fetchall()
    }
    if "catalog_state" not in validation_set_columns:
        db.execute(
            "ALTER TABLE gmail_label_validation_sets ADD COLUMN catalog_state "
            "TEXT NOT NULL DEFAULT 'current' "
            "CHECK (catalog_state IN ('current', 'invalid_catalog'))"
        )
    if legacy_recovery_table:
        # The old row did not record the exact retention boundary, so it cannot
        # be resumed without changing admission based on the current setting.
        # Dropping only that row is fail closed: the unchanged mailbox cursor
        # will re-enter stale recovery with a complete schema-25 capture.
        db.execute("DROP TABLE gmail_recovery_state_v24")
    message_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(messages)").fetchall()
    }
    columns = {
        "admission_kind": (
            "TEXT CHECK (admission_kind IS NULL OR "
            "admission_kind IN ('exact_sender', 'gmail_user_label'))"
        ),
        "admission_selector_id": (
            "TEXT CHECK (admission_selector_id IS NULL OR "
            "(admission_selector_id <> '' AND "
            "length(CAST(admission_selector_id AS BLOB)) <= 512))"
        ),
        "admission_display_name": (
            "TEXT CHECK (admission_display_name IS NULL OR "
            "length(CAST(admission_display_name AS BLOB)) <= 1024)"
        ),
        "admission_mailbox_identity_key": (
            "TEXT CHECK (admission_mailbox_identity_key IS NULL OR "
            "(length(admission_mailbox_identity_key) = 64 "
            "AND admission_mailbox_identity_key = lower(admission_mailbox_identity_key) "
            "AND admission_mailbox_identity_key NOT GLOB '*[^0-9a-f]*'))"
        ),
        "admitted_at": (
            "TEXT CHECK (admitted_at IS NULL OR "
            "(admitted_at <> '' AND length(CAST(admitted_at AS BLOB)) <= 64))"
        ),
    }
    for column, definition in columns.items():
        if column not in message_columns:
            db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
    db.execute("DROP TRIGGER IF EXISTS messages_admission_provenance_immutable")
    _execute_transactional_script(
        db,
        """
        CREATE TRIGGER IF NOT EXISTS messages_require_admission_provenance_insert
        BEFORE INSERT ON messages
        WHEN NEW.admission_kind IS NULL
          OR NEW.admission_selector_id IS NULL
          OR NEW.admission_mailbox_identity_key IS NULL
          OR NEW.admitted_at IS NULL
          OR NEW.admission_mailbox_identity_key <> NEW.mailbox_identity_key
        BEGIN
          SELECT RAISE(ABORT, 'message admission provenance is required');
        END;
        CREATE TRIGGER messages_admission_provenance_immutable
        BEFORE UPDATE OF admission_kind, admission_selector_id,
          admission_display_name, admission_mailbox_identity_key, admitted_at,
          mailbox_identity_key ON messages
        WHEN NEW.admission_kind IS NOT OLD.admission_kind
          OR NEW.admission_selector_id IS NOT OLD.admission_selector_id
          OR NEW.admission_display_name IS NOT OLD.admission_display_name
          OR NEW.admission_mailbox_identity_key IS NOT OLD.admission_mailbox_identity_key
          OR NEW.admitted_at IS NOT OLD.admitted_at
          OR (
            NEW.mailbox_identity_key IS NOT OLD.mailbox_identity_key
            AND NOT (
              OLD.admission_kind IS NULL
              AND OLD.admission_selector_id IS NULL
              AND OLD.admission_display_name IS NULL
              AND OLD.admission_mailbox_identity_key IS NULL
              AND OLD.admitted_at IS NULL
              AND NEW.admission_kind IS NULL
              AND NEW.admission_selector_id IS NULL
              AND NEW.admission_display_name IS NULL
              AND NEW.admission_mailbox_identity_key IS NULL
              AND NEW.admitted_at IS NULL
            )
          )
        BEGIN
          SELECT RAISE(ABORT, 'message admission provenance is immutable');
        END;
        """,
    )


def _valid_uuid_v4(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def _canonical_connect_capability_produces(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= 16:
        raise ValueError("Connect capability output authority is invalid")
    if any(
        not isinstance(media_type, str)
        or not 0 < len(media_type) <= 127
        or media_type != media_type.casefold()
        or media_type.count("/") != 1
        for media_type in value
    ):
        raise ValueError("Connect capability output authority is invalid")
    return tuple(sorted(set(value)))


def _encode_connect_capability_produces(value: object) -> str:
    return json.dumps(
        _canonical_connect_capability_produces(value),
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _decode_connect_capability_produces(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise RuntimeError("Stored Connect capability output authority is invalid")
    if value == "[]":
        return ()
    try:
        decoded = json.loads(value)
        canonical = _canonical_connect_capability_produces(decoded)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("Stored Connect capability output authority is invalid") from exc
    if _encode_connect_capability_produces(canonical) != value:
        raise RuntimeError("Stored Connect capability output authority is invalid")
    return canonical


def encode_gmail_selector_snapshot(
    selectors: Sequence[object],
) -> bytes:
    if len(selectors) > MAX_GMAIL_LABEL_SELECTORS:
        raise ValueError("gmail selector snapshot exceeds its item limit")
    items: list[dict[str, str]] = []
    selector_ids: set[str] = set()
    for selector in selectors:
        selector_id = getattr(selector, "selector_id", None)
        label_id = getattr(selector, "label_id", None)
        display_name = getattr(
            selector,
            "selected_display_name",
            getattr(selector, "display_name", None),
        )
        if not _valid_uuid_v4(selector_id) or selector_id in selector_ids:
            raise ValueError("gmail selector snapshot has an invalid selector id")
        selector_ids.add(selector_id)
        items.append(
            {
                "selector_id": selector_id,
                "label_id": _require_bounded_text(
                    label_id,
                    maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                    field="gmail label id",
                ),
                "display_name": _require_bounded_text(
                    display_name,
                    maximum_bytes=MAX_GMAIL_LABEL_NAME_BYTES,
                    field="gmail label display name",
                ),
            }
        )
    items.sort(key=lambda item: item["selector_id"])
    encoded = _canonical_json_bytes(items)
    if len(encoded) > MAX_GMAIL_RECOVERY_SNAPSHOT_BYTES:
        raise GmailLabelStoreError("gmail_recovery_snapshot_too_large")
    return encoded


def decode_gmail_selector_snapshot(value: object) -> tuple[GmailLabelSelectorSnapshot, ...]:
    if not isinstance(value, bytes) or len(value) > MAX_GMAIL_RECOVERY_SNAPSHOT_BYTES:
        raise RuntimeError("gmail selector snapshot is invalid")
    decoded = _decode_json_bytes(value, field="gmail selector snapshot")
    if not isinstance(decoded, list) or len(decoded) > MAX_GMAIL_LABEL_SELECTORS:
        raise RuntimeError("gmail selector snapshot is invalid")
    selectors: list[GmailLabelSelectorSnapshot] = []
    selector_ids: set[str] = set()
    for item in decoded:
        if not isinstance(item, dict) or set(item) != {
            "selector_id",
            "label_id",
            "display_name",
        }:
            raise RuntimeError("gmail selector snapshot is invalid")
        selector_id = item["selector_id"]
        try:
            label_id = _require_bounded_text(
                item["label_id"],
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="gmail label id",
            )
            display_name = _require_bounded_text(
                item["display_name"],
                maximum_bytes=MAX_GMAIL_LABEL_NAME_BYTES,
                field="gmail label display name",
            )
        except ValueError as exc:
            raise RuntimeError("gmail selector snapshot is invalid") from exc
        if not _valid_uuid_v4(selector_id) or selector_id in selector_ids:
            raise RuntimeError("gmail selector snapshot is invalid")
        selector_ids.add(selector_id)
        selectors.append(
            GmailLabelSelectorSnapshot(
                selector_id=str(selector_id),
                label_id=label_id,
                display_name=display_name,
            )
        )
    if tuple(selector.selector_id for selector in selectors) != tuple(
        sorted(selector_ids)
    ):
        raise RuntimeError("gmail selector snapshot is not canonical")
    if _canonical_json_bytes(decoded) != value:
        raise RuntimeError("gmail selector snapshot is not canonical")
    return tuple(selectors)


def encode_gmail_sender_snapshot(
    senders: Sequence[tuple[str, str | None]],
) -> bytes:
    items: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for raw_email, raw_name in senders:
        email = normalize_validated_address(raw_email)
        if email != raw_email or email in seen:
            raise ValueError("gmail sender snapshot is invalid")
        seen.add(email)
        if raw_name is not None and (
            not isinstance(raw_name, str)
            or not raw_name.strip()
            or raw_name != raw_name.strip()
            or any(not character.isprintable() for character in raw_name)
        ):
            raise ValueError("gmail sender snapshot is invalid")
        items.append({"email": email, "name": raw_name})
    items.sort(key=lambda item: (str(item["email"]), str(item["name"] or "")))
    encoded = _canonical_json_bytes(items)
    if len(encoded) > MAX_GMAIL_RECOVERY_SNAPSHOT_BYTES:
        raise GmailLabelStoreError("gmail_recovery_snapshot_too_large")
    return encoded


def decode_gmail_sender_snapshot(value: object) -> tuple[tuple[str, str | None], ...]:
    if not isinstance(value, bytes) or len(value) > MAX_GMAIL_RECOVERY_SNAPSHOT_BYTES:
        raise RuntimeError("gmail sender snapshot is invalid")
    decoded = _decode_json_bytes(value, field="gmail sender snapshot")
    if not isinstance(decoded, list):
        raise RuntimeError("gmail sender snapshot is invalid")
    senders: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for item in decoded:
        if not isinstance(item, dict) or set(item) != {"email", "name"}:
            raise RuntimeError("gmail sender snapshot is invalid")
        email = item["email"]
        name = item["name"]
        try:
            if not isinstance(email, str) or normalize_validated_address(email) != email:
                raise ValueError("invalid email")
        except ValueError as exc:
            raise RuntimeError("gmail sender snapshot is invalid") from exc
        if email in seen or (
            name is not None
            and (
                not isinstance(name, str)
                or not name.strip()
                or name != name.strip()
                or any(not character.isprintable() for character in name)
            )
        ):
            raise RuntimeError("gmail sender snapshot is invalid")
        seen.add(email)
        senders.append((email, name))
    if senders != sorted(senders, key=lambda item: (item[0], item[1] or "")):
        raise RuntimeError("gmail sender snapshot is not canonical")
    if _canonical_json_bytes(decoded) != value:
        raise RuntimeError("gmail sender snapshot is not canonical")
    return tuple(senders)


def encode_gmail_recovery_page(message_ids: Sequence[str]) -> bytes:
    if len(message_ids) > MAX_GMAIL_RECOVERY_PAGE_IDS:
        raise GmailLabelStoreError("gmail_recovery_page_invalid")
    seen: set[str] = set()
    validated: list[str] = []
    for message_id in message_ids:
        try:
            bounded = _require_bounded_text(
                message_id,
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="gmail provider message id",
            )
        except ValueError as exc:
            raise GmailLabelStoreError("gmail_recovery_page_invalid") from exc
        if bounded in seen:
            raise GmailLabelStoreError("gmail_recovery_page_invalid")
        seen.add(bounded)
        validated.append(bounded)
    encoded = json.dumps(validated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_GMAIL_RECOVERY_PAGE_JSON_BYTES:
        raise GmailLabelStoreError("gmail_recovery_page_invalid")
    return encoded


def decode_gmail_recovery_page(value: object) -> tuple[str, ...]:
    if not isinstance(value, bytes) or len(value) > MAX_GMAIL_RECOVERY_PAGE_JSON_BYTES:
        raise RuntimeError("gmail recovery page is invalid")
    decoded = _decode_json_bytes(value, field="gmail recovery page")
    if not isinstance(decoded, list) or len(decoded) > MAX_GMAIL_RECOVERY_PAGE_IDS:
        raise RuntimeError("gmail recovery page is invalid")
    try:
        encoded = encode_gmail_recovery_page(decoded)
    except (GmailLabelStoreError, ValueError) as exc:
        raise RuntimeError("gmail recovery page is invalid") from exc
    if encoded != value:
        raise RuntimeError("gmail recovery page is not canonical")
    return tuple(decoded)


def _validate_admission_provenance(
    admission: AdmissionProvenance,
    *,
    mailbox_identity_key: str,
) -> None:
    if admission.kind not in thread_migration.ADMISSION_KINDS:
        raise ValueError("admission kind is invalid")
    _require_bounded_text(
        admission.selector_id,
        maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
        field="admission selector id",
    )
    if admission.display_name is not None and not within_utf8_bytes(admission.display_name, 1024):
        raise ValueError("admission display name is invalid")
    if admission.display_name is not None and _has_control_character(admission.display_name):
        raise ValueError("admission display name is invalid")
    if admission.kind == "gmail_user_label" and not _valid_uuid_v4(admission.selector_id):
        raise ValueError("gmail label admission selector id is invalid")
    if admission.kind == "exact_sender":
        prefix = EXACT_SENDER_SELECTOR_PREFIX
        if not admission.selector_id.startswith(prefix):
            raise ValueError("exact sender admission selector id is invalid")
        address = admission.selector_id[len(prefix) :]
        try:
            expected_selector_id = exact_sender_selector_id(address)
        except ValueError as exc:
            raise ValueError("exact sender admission selector id is invalid") from exc
        if expected_selector_id != admission.selector_id:
            raise ValueError("exact sender admission selector id is invalid")
    if admission.kind in THREAD_ADMISSION_SELECTOR_PREFIXES:
        prefix = THREAD_ADMISSION_SELECTOR_PREFIXES[admission.kind]
        if (
            not admission.selector_id.startswith(prefix)
            or re.fullmatch(r"[0-9a-f]{64}", admission.selector_id[len(prefix) :]) is None
        ):
            raise ValueError("vendor/thread admission selector id is invalid")
    if _require_mailbox_identity_key(admission.mailbox_identity_key) != mailbox_identity_key:
        raise MailboxIdentityChanged("mailbox identity changed")
    _validate_utc_timestamp(admission.admitted_at, field="admitted_at")


def _decode_v2_request(request_json: bytes) -> dict[str, object]:
    if not 0 < len(request_json) <= MAX_CONNECT_REQUEST_BYTES:
        raise ValueError("Connect v2 request bytes are invalid")
    try:
        request = json.loads(request_json)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Connect v2 request bytes are invalid") from exc
    if not isinstance(request, dict) or set(request) != {
        "protocol_version",
        "job_id",
        "capability",
        "inputs",
        "parameters",
    }:
        raise ValueError("Connect v2 request provenance is invalid")
    return request


def _canonical_v2_parameters(value: object) -> dict[str, str | int | bool]:
    if not isinstance(value, dict) or len(value) > 16:
        raise ValueError("Connect v2 request provenance is invalid")
    normalized: dict[str, str | int | bool] = {}
    for name, raw in value.items():
        if not isinstance(name, str) or not 0 < len(name) <= 100:
            raise ValueError("Connect v2 request provenance is invalid")
        if (
            isinstance(raw, str)
            and len(raw) <= 1000
            or type(raw) is bool
            or type(raw) is int
            and -9_007_199_254_740_991 <= raw <= 9_007_199_254_740_991
        ):
            normalized[name] = raw
        elif (
            type(raw) is float
            and math.isfinite(raw)
            and raw.is_integer()
            and -9_007_199_254_740_991 <= raw <= 9_007_199_254_740_991
        ):
            normalized[name] = int(raw)
        else:
            raise ValueError("Connect v2 request provenance is invalid")
    return normalized


def _v2_invocation_fingerprint(
    request: dict[str, object],
    *,
    capability_id: str,
    capability_version: str,
    provider_app_id: str,
    provider_app_version: str,
    provider_instance_id: str,
    required_manifest_features: tuple[str, ...] = (),
) -> str:
    capability = request.get("capability")
    inputs = request.get("inputs")
    if (
        request.get("protocol_version") != 2
        or capability != {"id": capability_id, "version": capability_version}
        or not isinstance(inputs, list)
        or len(inputs) != 1
        or not isinstance(inputs[0], dict)
        or set(inputs[0])
        != {
            "artifact_id",
            "media_type",
            "byte_size",
            "sha256",
            "display_name",
            "source_app_id",
        }
    ):
        raise ValueError("Connect v2 request provenance is invalid")
    input_artifact = inputs[0]
    identity = {
        "protocol_version": 2,
        "provider": {
            "app_id": provider_app_id,
            "version": provider_app_version,
            "instance_id": provider_instance_id,
        },
        "capability": capability,
        "input": {
            key: input_artifact[key]
            for key in (
                "media_type",
                "byte_size",
                "sha256",
                "display_name",
                "source_app_id",
            )
        },
        "parameters": _canonical_v2_parameters(request.get("parameters")),
    }
    features = connect.validate_manifest_features(required_manifest_features)
    if features:
        identity["required_manifest_features"] = list(features)
    encoded = json.dumps(
        identity,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_v2_request_record(
    request_json: bytes,
    *,
    job_id: str,
    capability_id: str,
    capability_version: str,
    provider_app_id: str,
    provider_app_version: str,
    provider_instance_id: str,
    input_artifact_id: str,
    input_media_type: str,
    input_byte_size: int,
    input_sha256: str,
    input_display_name: str,
    source_app_id: str,
    required_manifest_features: tuple[str, ...] = (),
) -> str:
    request = _decode_v2_request(request_json)
    inputs = request.get("inputs")
    if (
        request.get("job_id") != job_id
        or not isinstance(inputs, list)
        or len(inputs) != 1
        or inputs[0]
        != {
            "artifact_id": input_artifact_id,
            "media_type": input_media_type,
            "byte_size": input_byte_size,
            "sha256": input_sha256,
            "display_name": input_display_name,
            "source_app_id": source_app_id,
        }
    ):
        raise ValueError("Connect v2 request provenance is invalid")
    return _v2_invocation_fingerprint(
        request,
        capability_id=capability_id,
        capability_version=capability_version,
        provider_app_id=provider_app_id,
        provider_app_version=provider_app_version,
        provider_instance_id=provider_instance_id,
        required_manifest_features=required_manifest_features,
    )


def _lookup_invocation_fingerprint(
    *,
    protocol_version: int,
    capability_id: str,
    capability_version: str,
    provider_app_id: str | None,
    provider_app_version: str | None,
    provider_instance_id: str | None,
    request_json: bytes | None,
    required_manifest_features: tuple[str, ...] = (),
) -> str:
    required_manifest_features = connect.validate_manifest_features(required_manifest_features)
    if protocol_version == 1:
        if required_manifest_features:
            raise ValueError("Connect v1 lookup cannot use manifest features")
        if any(
            value is not None
            for value in (
                provider_app_version,
                request_json,
            )
        ):
            raise ValueError("Connect v1 lookup cannot use v2 request identity")
        return "v1"
    if protocol_version != 2:
        raise ValueError("Connect protocol version is unsupported")
    if (
        not provider_app_id
        or not provider_app_version
        or not provider_instance_id
        or request_json is None
    ):
        raise ValueError("Connect v2 lookup identity is incomplete")
    return _v2_invocation_fingerprint(
        _decode_v2_request(request_json),
        capability_id=capability_id,
        capability_version=capability_version,
        provider_app_id=provider_app_id,
        provider_app_version=provider_app_version,
        provider_instance_id=provider_instance_id,
        required_manifest_features=required_manifest_features,
    )


def _validate_generic_result(value: object) -> tuple[ConnectOutput, ...]:
    if not isinstance(value, dict) or set(value) != {"outputs"}:
        raise ValueError("Completed Connect v2 result is invalid")
    raw_outputs = value["outputs"]
    if not isinstance(raw_outputs, list) or not 1 <= len(raw_outputs) <= 8:
        raise ValueError("Completed Connect v2 result is invalid")

    outputs: list[ConnectOutput] = []
    artifact_ids: set[str] = set()
    expected_keys = {
        "artifact_id",
        "media_type",
        "display_name",
        "byte_size",
        "sha256",
        "payload_base64",
    }
    for raw_output in raw_outputs:
        if not isinstance(raw_output, dict) or set(raw_output) != expected_keys:
            raise ValueError("Completed Connect v2 result is invalid")
        artifact_id = raw_output["artifact_id"]
        media_type = raw_output["media_type"]
        display_name = raw_output["display_name"]
        byte_size = raw_output["byte_size"]
        sha256 = raw_output["sha256"]
        payload_base64 = raw_output["payload_base64"]
        if (
            not _valid_uuid_v4(artifact_id)
            or artifact_id in artifact_ids
            or not isinstance(media_type, str)
            or not 0 < len(media_type) <= 127
            or media_type != media_type.casefold()
            or not isinstance(display_name, str)
            or not 0 < len(display_name) <= 255
            or type(byte_size) is not int
            or not 0 <= byte_size <= MAX_CONNECT_OUTPUT_BYTES
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or any(character not in "0123456789abcdef" for character in sha256)
            or not isinstance(payload_base64, str)
        ):
            raise ValueError("Completed Connect v2 result is invalid")
        try:
            payload = base64.b64decode(payload_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Completed Connect v2 result is invalid") from exc
        if (
            base64.b64encode(payload).decode("ascii") != payload_base64
            or len(payload) != byte_size
            or hashlib.sha256(payload).hexdigest() != sha256
        ):
            raise ValueError("Completed Connect v2 result failed integrity validation")
        artifact_ids.add(artifact_id)
        outputs.append(
            ConnectOutput(
                artifact_id=artifact_id,
                media_type=media_type,
                display_name=display_name,
                byte_size=byte_size,
                sha256=sha256,
                payload=payload,
            )
        )
    return tuple(outputs)


def _encode_generic_result(result: dict[str, object]) -> tuple[bytes, bytes]:
    outputs = _validate_generic_result(result)
    metadata = {"outputs": [output.metadata() for output in outputs]}
    encoded = json.dumps(
        {
            "outputs": [
                {
                    **output.metadata(),
                    "payload_base64": base64.b64encode(output.payload).decode("ascii"),
                }
                for output in outputs
            ]
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    if len(encoded) > MAX_CONNECT_RESULT_BYTES:
        raise ValueError("Completed Connect v2 result is too large")
    encoded_metadata = json.dumps(
        metadata,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    if len(encoded_metadata) > MAX_CONNECT_RESULT_METADATA_BYTES:
        raise ValueError("Completed Connect v2 result metadata is too large")
    return encoded, encoded_metadata


def _decode_generic_result(result_json: bytes) -> tuple[ConnectOutput, ...]:
    if not 0 < len(result_json) <= MAX_CONNECT_RESULT_BYTES:
        raise RuntimeError("Completed Connect v2 result is invalid")
    try:
        value = json.loads(result_json)
        return _validate_generic_result(value)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("Completed Connect v2 result is invalid") from exc


def _decode_generic_result_metadata(
    result_metadata_json: bytes,
) -> list[dict[str, object]]:
    if not 0 < len(result_metadata_json) <= MAX_CONNECT_RESULT_METADATA_BYTES:
        raise RuntimeError("Completed Connect v2 result metadata is invalid")
    try:
        value = json.loads(result_metadata_json)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("Completed Connect v2 result metadata is invalid") from exc
    if not isinstance(value, dict) or set(value) != {"outputs"}:
        raise RuntimeError("Completed Connect v2 result metadata is invalid")
    outputs = value["outputs"]
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= 8:
        raise RuntimeError("Completed Connect v2 result metadata is invalid")
    artifact_ids: set[str] = set()
    for output in outputs:
        if not isinstance(output, dict) or set(output) != {
            "artifact_id",
            "media_type",
            "display_name",
            "byte_size",
            "sha256",
        }:
            raise RuntimeError("Completed Connect v2 result metadata is invalid")
        artifact_id = output["artifact_id"]
        media_type = output["media_type"]
        display_name = output["display_name"]
        byte_size = output["byte_size"]
        sha256 = output["sha256"]
        if (
            not _valid_uuid_v4(artifact_id)
            or artifact_id in artifact_ids
            or not isinstance(media_type, str)
            or not 0 < len(media_type) <= 127
            or media_type != media_type.casefold()
            or not isinstance(display_name, str)
            or not 0 < len(display_name) <= 255
            or type(byte_size) is not int
            or not 0 <= byte_size <= MAX_CONNECT_OUTPUT_BYTES
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or any(character not in "0123456789abcdef" for character in sha256)
        ):
            raise RuntimeError("Completed Connect v2 result metadata is invalid")
        artifact_ids.add(artifact_id)
    return outputs


def _ensure_mailbox_scope_schema(db: sqlite3.Connection) -> None:
    message_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(messages)").fetchall()
    }
    if "provider" not in message_columns:
        db.execute("ALTER TABLE messages ADD COLUMN provider TEXT NOT NULL DEFAULT 'gmail'")
    if "account_id" not in message_columns:
        db.execute(
            "ALTER TABLE messages ADD COLUMN account_id TEXT NOT NULL DEFAULT 'gmail-default'"
        )
    if "provider_message_id" not in message_columns:
        db.execute("ALTER TABLE messages ADD COLUMN provider_message_id TEXT")
        db.execute("UPDATE messages SET provider_message_id = message_id")
    # Before mailbox epochs, this is the source key. Once that column exists,
    # _ensure_automate_core_schema owns the mailbox-scoped index; installing the
    # old constraint even temporarily would reject valid retained source copies.
    if "mailbox_identity_key" not in message_columns:
        db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_source_identity
            ON messages(provider, account_id, provider_message_id)"""
        )
    db.execute(
        """
        CREATE TRIGGER IF NOT EXISTS messages_require_source_identity_insert
        BEFORE INSERT ON messages
        WHEN NEW.provider = '' OR NEW.account_id = ''
          OR NEW.provider_message_id IS NULL OR NEW.provider_message_id = ''
        BEGIN
            SELECT RAISE(ABORT, 'message source identity is required');
        END
        """
    )
    db.execute(
        """
        CREATE TRIGGER IF NOT EXISTS messages_require_source_identity_update
        BEFORE UPDATE OF provider, account_id, provider_message_id ON messages
        WHEN NEW.provider = '' OR NEW.account_id = ''
          OR NEW.provider_message_id IS NULL OR NEW.provider_message_id = ''
        BEGIN
            SELECT RAISE(ABORT, 'message source identity is required');
        END
        """
    )

    state_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(mailbox_state)").fetchall()
    }
    if "provider" not in state_columns:
        db.execute("ALTER TABLE mailbox_state RENAME TO mailbox_state_v8")
        db.execute(
            """CREATE TABLE mailbox_state (
                provider TEXT NOT NULL,
                account_id TEXT NOT NULL,
                cursor TEXT NOT NULL,
                last_success_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_id)
            )"""
        )
        db.execute(
            """INSERT INTO mailbox_state(provider, account_id, cursor, last_success_at)
            SELECT ?, ?, history_id, last_success_at FROM mailbox_state_v8 WHERE id = 1""",
            (DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID),
        )
        db.execute("DROP TABLE mailbox_state_v8")

    suppression_columns = {
        str(row["name"]) for row in db.execute("PRAGMA table_info(suppressed_messages)").fetchall()
    }
    if "provider" not in suppression_columns:
        db.execute("DROP INDEX IF EXISTS idx_suppressed_messages_expiry")
        db.execute("ALTER TABLE suppressed_messages RENAME TO suppressed_messages_v8")
        db.execute(
            """CREATE TABLE suppressed_messages (
                provider TEXT NOT NULL,
                account_id TEXT NOT NULL,
                message_key TEXT NOT NULL CHECK (length(message_key) = 64),
                expires_at TEXT NOT NULL,
                PRIMARY KEY (provider, account_id, message_key)
            )"""
        )
        db.execute(
            """INSERT INTO suppressed_messages(
                provider, account_id, message_key, expires_at
            ) SELECT ?, ?, message_key, expires_at FROM suppressed_messages_v8""",
            (DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID),
        )
        db.execute("DROP TABLE suppressed_messages_v8")
        db.execute(
            """CREATE INDEX idx_suppressed_messages_expiry
            ON suppressed_messages(expires_at)"""
        )


def _resume_automation_dispatch(
    db: sqlite3.Connection,
    *,
    job_id: str,
    observed_at: datetime,
    stamp: str,
) -> None:
    dispatch = db.execute(
        """SELECT admission_deadline, automation_paused_at
        FROM connect_job_dispatch WHERE job_id = ?""",
        (job_id,),
    ).fetchone()
    if dispatch is None:
        raise RuntimeError("Automation entitlement resume lost its Connect job")
    paused_at_value = dispatch["automation_paused_at"]
    if paused_at_value is None:
        return
    admission_deadline = datetime.fromisoformat(str(dispatch["admission_deadline"]))
    paused_at = datetime.fromisoformat(str(paused_at_value))
    if admission_deadline.tzinfo is None:
        raise RuntimeError("Connect admission deadline is missing its timezone")
    if paused_at.tzinfo is None:
        raise RuntimeError("Automation entitlement pause is missing its timezone")
    paused_seconds = max(
        0,
        int((observed_at - paused_at.astimezone(UTC)).total_seconds()),
    )
    extended = db.execute(
        """UPDATE connect_job_dispatch
        SET admission_deadline = ?, automation_paused_at = NULL, updated_at = ?
        WHERE job_id = ? AND automation_paused_at = ?""",
        (
            (
                admission_deadline.astimezone(UTC) + timedelta(seconds=paused_seconds)
            ).isoformat(),
            stamp,
            job_id,
            paused_at_value,
        ),
    )
    if extended.rowcount != 1:
        raise RuntimeError("Automation entitlement resume lost its pause interval")


def _pause_linked_automation_fires(
    db: sqlite3.Connection,
    *,
    job_id: str,
    stamp: str,
) -> int:
    paused = db.execute(
        """UPDATE automation_fires SET
            state = 'entitlement_paused', state_version = state_version + 1,
            reason = 'entitlement_inactive', pending_since = NULL, updated_at = ?
        WHERE job_id = ? AND state = 'submitted'""",
        (stamp, job_id),
    )
    return paused.rowcount


def _connect_job_requires_automation_entitlement(
    db: sqlite3.Connection,
    job_id: str,
) -> bool:
    row = db.execute(
        """SELECT 1
        FROM automation_fire_attempts AS attempt
        JOIN connect_job_dispatch AS dispatch
          ON dispatch.job_id = attempt.dispatch_request_id
        WHERE attempt.dispatch_request_id = ?
          AND dispatch.interactive_authorized_at IS NULL
        LIMIT 1""",
        (job_id,),
    ).fetchone()
    return row is not None


DERIVED_INPUT_TABLES = frozenset(
    {
        "messages",
        "message_locations",
        "message_recipients",
        "mail_accounts",
        "vendors",
        "vendor_addresses",
        "vendor_domains",
        "message_removal_intents",
        "message_removal_targets",
    }
)

DERIVED_MESSAGE_COLUMNS = frozenset(
    {
        "message_id",
        "provider",
        "account_id",
        "provider_message_id",
        "thread_id",
        "thread_key",
        "sender",
        "received_at",
        "discovered_at",
        "logical_of",
        "mailbox_identity_key",
        "rfc_message_id",
    }
)

THREAD_DERIVED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS message_derived (
        message_id TEXT PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
        direction TEXT NOT NULL CHECK(direction IN ('inbound', 'outbound')),
        vendor_id TEXT, match TEXT CHECK(match IN ('exact', 'domain')),
        CHECK((vendor_id IS NULL) = (match IS NULL)))""",
    """CREATE TABLE IF NOT EXISTS thread_follow (
        provider TEXT NOT NULL, account_id TEXT NOT NULL,
        mailbox_identity_key TEXT NOT NULL, thread_key TEXT NOT NULL,
        followed INTEGER NOT NULL CHECK(followed IN (0, 1)), owner_vendor_id TEXT,
        owner_received_epoch REAL, owner_source_identity TEXT,
        canonical_source_identity TEXT NOT NULL,
        PRIMARY KEY(provider, account_id, mailbox_identity_key, thread_key),
        CHECK((followed = 0) = (owner_vendor_id IS NULL)))""",
    """CREATE TABLE IF NOT EXISTS thread_watermarks (
        provider TEXT NOT NULL, account_id TEXT NOT NULL,
        mailbox_identity_key TEXT NOT NULL, thread_key TEXT NOT NULL,
        synced_through TEXT NOT NULL,
        PRIMARY KEY(provider, account_id, mailbox_identity_key, thread_key))""",
)


def _derived_record_scopes_sql(table: str, record: str) -> str:
    """The one OLD/NEW scope selection for both sides of a local input write."""
    def columns(row):
        return (
            f"{row}.provider AS provider,{row}.account_id AS account_id,"
            f"{_effective_message_identity_sql(row)} AS identity,{row}.thread_key AS thread_key"
        )
    if table == "messages":
        return (f"SELECT {columns(record)} UNION "
                f"SELECT {columns('canonical')} FROM messages canonical "
                f"WHERE canonical.message_id={record}.logical_of")
    return f"""SELECT {columns('a')} FROM messages a
        WHERE a.message_id={record}.message_id OR a.message_id=(
            SELECT logical_of FROM messages WHERE message_id={record}.message_id)"""


def _derived_scope_match_sql(message: str, scope: str) -> str:
    return f"""{message}.provider={scope}.provider AND {message}.account_id={scope}.account_id
        AND {_effective_message_identity_sql(message)} IS {scope}.identity
        AND {message}.thread_key={scope}.thread_key"""


def _capture_followed_content_sql(scopes: str | None) -> str:
    """Before evidence: complete units bearing retained content, never body text."""
    condition = "1" if scopes is None else (
        f"EXISTS (SELECT 1 FROM ({scopes}) scope "
        f"WHERE {_derived_scope_match_sql('m', 'scope')})"
    )
    return f"""INSERT OR IGNORE INTO derived_previous_followed(message_id)
        SELECT member.message_id FROM (
            SELECT DISTINCT COALESCE(content.logical_of,content.message_id) AS canonical
            FROM (SELECT message_id FROM message_bodies UNION
                  SELECT message_id FROM message_body_unavailable) retained
            JOIN messages content ON content.message_id=retained.message_id
        ) unit JOIN messages m ON m.message_id=unit.canonical
        JOIN thread_follow f ON {_followed_message_sql('m')}
        JOIN messages member ON {_logical_unit_members_sql('member', 'm.message_id')}
        WHERE {condition};"""


def _capture_followed_calendar_sql(scopes: str | None) -> str:
    """Retain pending or approved, bound admissions before a follow input changes."""
    condition = "1" if scopes is None else (
        f"EXISTS (SELECT 1 FROM ({scopes}) scope "
        f"WHERE {_derived_scope_match_sql('m', 'scope')})"
    )
    return f"""INSERT OR IGNORE INTO derived_previous_followed(message_id,calendar_run_id)
        SELECT source.message_id,r.run_id FROM automation_runs r
        LEFT JOIN automation_calendar_writes w ON w.run_id=r.run_id
        LEFT JOIN automation_run_source_identities i ON i.run_id=r.run_id
        JOIN messages source ON {_automation_message_binding_sql("r", "i", "source")}
        JOIN messages m ON m.message_id=COALESCE(source.logical_of,source.message_id)
        JOIN thread_follow f ON {_followed_message_sql("m")}
        WHERE {_calendar_unfollow_candidate_sql('r', 'w')} AND {condition};"""


def _track_derived_rows(db: sqlite3.Connection) -> None:
    """Connection-local row evidence; no extra persistent state or writer lists."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='message_derived'").fetchone():
        return
    db.execute("CREATE TEMP TABLE derived_changed_messages(message_id TEXT PRIMARY KEY)")
    db.execute("""CREATE TEMP TABLE derived_previous_followed(
        message_id TEXT NOT NULL, calendar_run_id TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(message_id,calendar_run_id))""")
    db.execute("""CREATE TEMP TABLE derived_changed_threads (
        provider TEXT, account_id TEXT, identity TEXT, thread_key TEXT,
        UNIQUE(provider, account_id, identity, thread_key))""")
    db.execute("CREATE TEMP TABLE derived_changed_config(table_name TEXT PRIMARY KEY)")
    capture = removal.has_schema(db)
    coverage = reconcile_state.track_coverage_inputs(db)
    global_inputs = DERIVED_INPUT_TABLES - {"messages", "message_locations", "message_recipients"}
    for table in sorted(global_inputs):
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        for event in ("INSERT", "DELETE", "UPDATE"):
            if capture:
                # Config changes already cause FULL recomputation. Mirror it once,
                # starting from content-bearing units, without per-config rules.
                db.execute(f"""CREATE TEMP TRIGGER derived_before_{table}_{event}
                    BEFORE {event} ON main.{table}
                    WHEN NOT EXISTS (SELECT 1 FROM derived_changed_config)
                    BEGIN {_capture_followed_content_sql(None)}
                    {_capture_followed_calendar_sql(None)}
                    INSERT OR IGNORE INTO derived_changed_config VALUES ('{table}'); END""")
            evidence = reconcile_state.coverage_input_sql(table, event) if coverage else ""
            db.execute(f"""CREATE TEMP TRIGGER derived_{table}_{event}
                AFTER {event} ON main.{table} BEGIN
                INSERT OR IGNORE INTO derived_changed_config VALUES ('{table}'); {evidence} END""")
    for table in ("messages", "message_locations", "message_recipients"):
        for event, records in (
            ("INSERT", ("NEW",)),
            ("DELETE", ("OLD",)),
            ("UPDATE", ("OLD", "NEW")),
        ):
            scopes = " UNION ".join(_derived_record_scopes_sql(table, r) for r in records)
            statements = [
                f"INSERT OR IGNORE INTO derived_changed_messages VALUES ({r}.message_id);"
                for r in records
            ]
            statements.append("INSERT OR IGNORE INTO derived_changed_threads " + scopes + ";")
            update = (
                " OF " + ",".join(sorted(DERIVED_MESSAGE_COLUMNS))
                if event == "UPDATE" and table == "messages"
                else ""
            )
            if capture:
                fresh_scopes = f"""SELECT * FROM ({scopes}) scope WHERE NOT EXISTS (
                    SELECT 1 FROM derived_changed_threads seen WHERE seen.provider=scope.provider
                    AND seen.account_id=scope.account_id AND seen.identity IS scope.identity
                    AND seen.thread_key IS scope.thread_key)"""
                # Existing changed-thread evidence is also the once-per-scope
                # boundary. A prior FULL capture covers every local scope.
                db.execute(f"""CREATE TEMP TRIGGER derived_before_{table}_{event}
                    BEFORE {event}{update} ON main.{table}
                    WHEN NOT EXISTS (SELECT 1 FROM derived_changed_config)
                      AND EXISTS ({fresh_scopes})
                    BEGIN {_capture_followed_content_sql(fresh_scopes)}
                    {_capture_followed_calendar_sql(fresh_scopes)}
                    INSERT OR IGNORE INTO derived_changed_threads {scopes}; END""")
            db.execute(f"""CREATE TEMP TRIGGER derived_{table}_{event}
                AFTER {event}{update} ON main.{table} BEGIN {"".join(statements)} END""")


def _thread_member(
    db: sqlite3.Connection, row: sqlite3.Row, vendor: str | None
) -> tuple[float, str, str | None]:
    unit = _logical_unit(db, str(row["message_id"]))
    assert unit is not None
    timestamps = [_sqlite_aware_iso_epoch(source.received_at) for source in unit.sources]
    # Malformed legacy dates have no received-time ordering, so valid dates lead.
    newest = max((stamp for stamp in timestamps if stamp is not None), default=float("inf"))
    return newest, min(source.provider_message_id for source in unit.sources), vendor


def _follow_owner(
    members: Iterable[tuple[float, str, str | None]],
) -> tuple[float, str, str | None] | None:
    return min((member for member in members if member[2] is not None), default=None)


def _recompute_derived(db: sqlite3.Connection, changed: frozenset[str]) -> None:
    """D-derived's sole owner: local work before the input transaction commits."""
    if (
        not changed
        or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='message_derived' AND type='table'"
        ).fetchone()
    ):
        return
    reconcile_state.flush_coverage_inputs(db)
    global_inputs = changed - {"messages", "message_locations", "message_recipients"}
    tracked = db.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE name='derived_changed_messages'"
    ).fetchone()
    full = not tracked
    if tracked:
        full = bool(db.execute("SELECT 1 FROM derived_changed_config LIMIT 1").fetchone())
        # A global table introduced during this transaction has no entry-time
        # tracker. Conservatively backfill rather than losing its first write.
        full = full or any(
            not db.execute(
                "SELECT 1 FROM sqlite_temp_master WHERE type='trigger' AND name=?",
                (f"derived_{table}_INSERT",),
            ).fetchone()
            for table in global_inputs
        )
        if not full and not db.execute(
            "SELECT 1 FROM derived_changed_messages LIMIT 1"
        ).fetchone():
            return
    index = vendor_index(db)
    scopes: set[tuple[str, str, str, str]] = set()
    if tracked and not full:
        scopes = {
            tuple(row)
            for row in db.execute("SELECT * FROM derived_changed_threads")
            if row[2] is not None
        }
        condition = f"""WHERE m.message_id IN (SELECT message_id FROM derived_changed_messages)
            OR EXISTS (SELECT 1 FROM derived_changed_threads t
                WHERE {_derived_scope_match_sql("m", "t")})"""
    else:
        condition = ""
    rows = db.execute(f"""SELECT m.*, {_effective_message_identity_sql("m")} AS identity
        FROM logical_messages m {condition}""").fetchall()
    if full:
        db.execute(
            "DELETE FROM message_derived WHERE message_id NOT IN "
            "(SELECT message_id FROM logical_messages)"
        )
    else:
        db.execute("""DELETE FROM message_derived WHERE
            message_id IN (SELECT message_id FROM derived_changed_messages)
            AND NOT EXISTS (SELECT 1 FROM logical_messages m
                WHERE m.message_id=message_derived.message_id)""")
    groups: dict[tuple[str, str, str, str], list[tuple[float, str, str | None]]] = {}
    for row in rows:
        message_id = str(row["message_id"])
        unit = _logical_unit(db, message_id)
        assert unit is not None
        placeholders = ",".join("?" for _ in unit.rows)
        outbound = (
            db.execute(
                f"SELECT 1 FROM message_locations WHERE message_id IN ({placeholders}) "
                "AND location='sent' LIMIT 1",
                unit.rows,
            ).fetchone()
            is not None
        )
        recipients = db.execute(
            "SELECT field, address FROM message_recipients WHERE message_id=? "
            "ORDER BY CASE field WHEN 'to' THEN 0 ELSE 1 END, position",
            (message_id,),
        ).fetchall()
        match = index.attribute(
            str(row["sender"]),
            outbound=outbound,
            to=tuple(str(r["address"]) for r in recipients if r["field"] == "to"),
            cc=tuple(str(r["address"]) for r in recipients if r["field"] == "cc"),
        )
        db.execute(
            """INSERT INTO message_derived VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET direction=excluded.direction,
                vendor_id=excluded.vendor_id, match=excluded.match""",
            (
                message_id,
                "outbound" if outbound else "inbound",
                match[0] if match else None,
                match[2] if match else None,
            ),
        )
        if row["identity"] is None:
            continue
        scope = (
            str(row["provider"]),
            str(row["account_id"]),
            str(row["identity"]),
            str(row["thread_key"]),
        )
        groups.setdefault(scope, []).append(_thread_member(db, row, match[0] if match else None))
    follow_source = "thread_follow f" if full else """derived_changed_threads t
        CROSS JOIN thread_follow f
        WHERE f.provider=t.provider AND f.account_id=t.account_id
        AND f.mailbox_identity_key=t.identity AND f.thread_key=t.thread_key"""
    old = [
        tuple(row)
        for row in db.execute(
            "SELECT f.provider, f.account_id, f.mailbox_identity_key, f.thread_key FROM "
            + follow_source
        )
    ]
    for scope in old:
        if scope not in groups and (full or not tracked or scope in scopes):
            db.execute(
                "DELETE FROM thread_follow WHERE provider=? AND account_id=? "
                "AND mailbox_identity_key=? AND thread_key=?",
                scope,
            )
    for scope, members in groups.items():
        winner = _follow_owner(members)
        owner = winner[2] if winner is not None else None
        previous = db.execute(
            "SELECT followed FROM thread_follow WHERE provider=? AND account_id=? "
            "AND mailbox_identity_key=? AND thread_key=?", scope,
        ).fetchone()
        db.execute(
            """INSERT INTO thread_follow VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider,account_id,mailbox_identity_key,thread_key)
            DO UPDATE SET followed=excluded.followed, owner_vendor_id=excluded.owner_vendor_id,
                owner_received_epoch=excluded.owner_received_epoch,
                owner_source_identity=excluded.owner_source_identity,
                canonical_source_identity=excluded.canonical_source_identity""",
            (*scope, int(owner is not None), owner,
             winner[0] if winner else None, winner[1] if winner else None,
             min(member[1] for member in members)),
        )
        if owner is not None and (previous is None or not previous[0]):
            reconcile_state.record_follow_transition(db, scope)
    watermark_scope = "" if full else """(
        provider,account_id,mailbox_identity_key,thread_key) IN (
        SELECT provider,account_id,identity,thread_key FROM derived_changed_threads) AND """
    db.execute("DELETE FROM thread_watermarks WHERE " + watermark_scope + """NOT EXISTS (
        SELECT 1 FROM thread_follow f WHERE f.provider=thread_watermarks.provider
        AND f.account_id=thread_watermarks.account_id
        AND f.mailbox_identity_key=thread_watermarks.mailbox_identity_key
        AND f.thread_key=thread_watermarks.thread_key AND f.followed=1)""")

    if tracked and removal.has_schema(db):
        # Consume the admission before-image here, before physical body cleanup.
        # This does not fabricate body-removal evidence or invalidate Connect.
        admissions = db.execute(f"""SELECT DISTINCT r.*,
            CASE WHEN r.state='write_authorized' THEN w.transaction_id END AS transaction_id
            FROM derived_previous_followed prior
            JOIN automation_runs r ON r.run_id=prior.calendar_run_id
            LEFT JOIN automation_calendar_writes w ON w.run_id=r.run_id
            WHERE {_calendar_unfollow_candidate_sql('r', 'w')} AND NOT EXISTS (
                SELECT 1 FROM messages source
                JOIN messages m ON m.message_id=COALESCE(source.logical_of,source.message_id)
                JOIN thread_follow f ON {_followed_message_sql("m")}
                WHERE source.message_id=prior.message_id)""").fetchall()
        if admissions:
            authority = getattr(db, "_removal_transaction", None)
            if type(authority) is not removal._RuntimeTransaction:
                raise RuntimeError("Fresh unfollow requires its guarded write transaction")
            authority.require(db)
        for admission in admissions:
            _cancel_automation_source(
                db, admission, updated_at=datetime.now(UTC).isoformat(), cause="thread_unfollowed"
            )
        # Only units followed before one of this transaction's input writes
        # can become fresh unfollows. The shared helper tests current membership,
        # retained content and pending targets, then uses the one issuer/freeze.
        db._accepted_unfollow = removal.accept_unfollow_units(
            db, [r[0] for r in db.execute(
                "SELECT message_id FROM derived_previous_followed WHERE calendar_run_id=''"
            )],
            now=datetime.now(UTC), authority=getattr(db, "_removal_transaction", None),
        )
    body_state.recompute(db)


class _DerivedCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        self.connection._prepare_derived_write(sql, parameters)
        return super().execute(sql, parameters)

    def executemany(self, sql, parameters):
        items = iter(parameters)
        try:
            first = next(items)
        except StopIteration:
            return super().executemany(sql, ())
        self.connection._prepare_derived_write(sql, first)
        return super().executemany(sql, chain((first,), items))


class _DerivedConnection(sqlite3.Connection):
    # Main-schema dependencies of the TEMP trigger SQL generated by
    # _track_derived_rows, including followed-content and coverage capture.
    _derived_referenced_tables = DERIVED_INPUT_TABLES | {
        "thread_follow",
        "message_bodies",
        "message_body_unavailable",
        "automation_runs",
        "automation_calendar_writes",
        "automation_run_source_identities",
    }
    _derived_enabled = False
    _derived_ready = False
    _derived_input_seen = False
    _held_body_cleanup: tuple[str, ...] = ()
    _accepted_unfollow: str | None = None

    @contextmanager
    def _derived_schema_step(self):
        """Suspend runtime triggers only across a migration's schema replacement.

        Keep the connection-local evidence tables and their accumulated rows;
        restoring the same SQL keeps pre- and post-DDL writes at one owner.
        """
        enabled = self._derived_enabled
        self._derived_enabled = False
        try:
            triggers = self.execute(
                "SELECT name, sql FROM sqlite_temp_master "
                "WHERE type='trigger' AND name GLOB 'derived_*' ORDER BY name"
            ).fetchall()
            for trigger in triggers:
                name = str(trigger["name"]).replace('"', '""')
                self.execute(f'DROP TRIGGER temp."{name}"')
            yield
            for trigger in triggers:
                # sqlite_temp_master normalizes away TEMP in the saved SQL.
                self.execute(
                    str(trigger["sql"]).replace(
                        "CREATE TRIGGER ",
                        "CREATE TEMP TRIGGER ",
                        1,
                    )
                )
            self._derived_ready = bool(
                self.execute(
                    "SELECT 1 FROM sqlite_temp_master WHERE name='derived_changed_messages'"
                ).fetchone()
            )
        finally:
            self._derived_enabled = enabled

    def _prepare_derived_write(self, sql, parameters):
        if not self._derived_enabled or self._derived_ready:
            return
        # EXPLAIN itself is read-only. For all other statements SQLite's own
        # compiler/authorizer detects input writes, including CTEs and triggers.
        if sql.lstrip().upper().startswith("EXPLAIN "):
            return
        probe = sqlite3.Connection.cursor(self)
        probe.execute("EXPLAIN " + sql, parameters)
        probe.close()
        if self._derived_input_seen:
            self._derived_ready = True
            _track_derived_rows(self)

    def cursor(self, factory=_DerivedCursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters):
        return self.cursor().executemany(sql, parameters)


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def derived_connection(self, operation=None):
        """The derived writer's explicit segment opens before its transaction."""
        if operation is None:
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                yield db
            return
        removal.require_operation_owner(operation, self.path)
        with operation.acceptance() as acceptance, acceptance.transaction(self) as db:
            yield db
        if db._accepted_unfollow:
            # The segment's transaction and guard have fully exited. Keep the
            # existing native operation owner while physical work takes sources.
            removal.resume(self)
            with self.connection() as settled:
                db._held_body_cleanup = tuple(r[0] for r in settled.execute(
                    "SELECT t.message_id FROM message_removal_targets t "
                    "JOIN message_removal_intents i ON i.intent_id=t.intent_id "
                    "WHERE i.request_id=? AND t.state='pending' ORDER BY t.message_id",
                    (db._accepted_unfollow,),
                ))

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with database_admission():
            private_storage.validate_database(self.path)
            thread_migration.validate_backups(self.path)
            connection = sqlite3.connect(self.path, factory=_DerivedConnection)
            try:
                private_storage.validate_file(self.path)
                connection.execute("PRAGMA recursive_triggers = ON")
                connection.execute("PRAGMA secure_delete = ON")
                connection.execute("PRAGMA foreign_keys = ON")
                # #363 R5: SQLite fixes its temp directory at import, before a scheduled
                # command confines itself, so temporary tables and sorts stay in memory.
                connection.execute("PRAGMA temp_store = MEMORY")
                connection.row_factory = sqlite3.Row
                connection.create_function("casefold", 1, _sqlite_casefold, deterministic=True)
                connection.create_function(
                    "aware_iso_epoch",
                    1,
                    _sqlite_aware_iso_epoch,
                    deterministic=True,
                )
                connection.create_function(
                    "message_source_key",
                    3,
                    _message_suppression_key,
                    deterministic=True,
                )
                connection.create_function(
                    "message_source_key",
                    4,
                    _message_suppression_key,
                    deterministic=True,
                )
                changed: set[str] = set()

                def track_inputs(action, table, column, database, trigger):
                    if action == sqlite3.SQLITE_TRANSACTION and table in {"COMMIT", "ROLLBACK"}:
                        for name in ("_migration_owner", "_removal_transaction"):
                            owner = getattr(connection, name, None)
                            if owner is not None:
                                owner._invalidate()
                    if (
                        action
                        in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE)
                        and table in DERIVED_INPUT_TABLES
                        and (
                            table != "messages"
                            or action != sqlite3.SQLITE_UPDATE
                            or column in DERIVED_MESSAGE_COLUMNS
                        )
                    ):
                        changed.add(table)
                        connection._derived_input_seen = True
                    return sqlite3.SQLITE_OK

                connection.set_authorizer(track_inputs)
                connection._derived_enabled = True
                yield connection
                _recompute_derived(connection, frozenset(changed))
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()
            finally:
                connection.close()

    @contextmanager
    def source_locks(
        self,
        message_ids: Iterable[str],
        *,
        timeout_seconds: float = 0,
        busy_message: str = "The Connect source attachment is being changed",
    ) -> Iterator[None]:
        with source_locks.selected_source_locks(
            self, message_ids, timeout_seconds=timeout_seconds, busy_message=busy_message
        ):
            yield

    def _source_cleanup_locks(self, message_ids: Iterable[str]):
        return source_locks.selected_source_locks(
            self,
            message_ids,
            timeout_seconds=source_locks.SOURCE_LOCK_WAIT_SECONDS,
            busy_message="The Connect source attachment is being handed off",
            legacy_limit=SOURCE_CLEANUP_LOCK_BATCH_SIZE,
        )

    def _source_cleanup_groups(self, units):
        with self.connection() as db:
            limit = None if source_locks.protocol_ready(db) else SOURCE_CLEANUP_LOCK_BATCH_SIZE
        return source_locks.cleanup_groups(units, legacy_limit=limit)

    def source_lock_notice(self) -> str | None:
        with self.connection() as db:
            return source_locks.protocol_notice(db)

    def initialize(self) -> None:
        private_storage.validate_database(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Serialize backup plus migration across simultaneous desktop/scheduler
        # starts. Version is also read inside BEGIN IMMEDIATE below.
        with thread_migration.upgrade_owner(self.path) as migration_owner:
            fresh = not self.path.exists()
            backup_target = SCHEMA_VERSION if SCHEMA_VERSION >= 36 else 33
            if self.path.exists():
                with self.connection() as source:
                    version = source.execute("PRAGMA user_version").fetchone()[0]
                    retained = source.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
                    ).fetchone()
                    fresh = retained is None
                    if retained is not None and version < backup_target:
                        thread_migration.write_backup(
                            self.path, source, target_schema=backup_target,
                        )
            try:
                self._initialize_locked(migration_owner)
            except Exception:
                thread_migration.cleanup_backups(
                    self.path, success=False, target_schema=backup_target,
                )
                raise
            thread_migration.cleanup_backups(
                self.path, success=True, target_schema=backup_target,
            )
            if SCHEMA_VERSION >= 35:
                try:
                    source_locks.initialize_protocol(self, fresh=fresh)
                except (source_locks.SourceProtocolUnavailable, deployment.DeploymentError) as exc:
                    # The schema is available; source-protected work remains refused.
                    logging.getLogger(__name__).warning("Source-lock cutover deferred: %s", exc)

    def _initialize_locked(self, migration_owner) -> None:
        private_storage.validate_database(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        migration_observed_at = datetime.now(UTC).isoformat()
        with migration_owner.transaction(self) as db:
            version = migration_owner.version
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema version {version} is newer than supported "
                    f"version {SCHEMA_VERSION}"
                )
            _execute_transactional_script(
                db,
                """
                CREATE TABLE IF NOT EXISTS mailbox_state (
                    provider TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    cursor TEXT NOT NULL,
                    last_success_at TEXT NOT NULL,
                    PRIMARY KEY (provider, account_id)
                );
                CREATE TABLE IF NOT EXISTS mail_accounts (
                    provider TEXT NOT NULL CHECK (provider <> ''),
                    account_id TEXT NOT NULL CHECK (account_id <> ''),
                    display_name TEXT NOT NULL CHECK (display_name <> ''),
                    address TEXT CHECK (address IS NULL OR address <> ''),
                    active INTEGER NOT NULL CHECK (active IN (0, 1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (provider, account_id),
                    UNIQUE (provider, address)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_mail_accounts_one_active
                    ON mail_accounts(active) WHERE active = 1;
                CREATE TABLE IF NOT EXISTS microsoft_calendar_grants (
                    account_id TEXT NOT NULL CHECK (account_id <> ''),
                    profile TEXT NOT NULL CHECK (profile IN ('read', 'proposal', 'write')),
                    state TEXT NOT NULL CHECK (
                        state IN (
                            'not_requested', 'consent_pending', 'ready', 'rejected', 'revoked'
                        )
                    ),
                    principal_key TEXT CHECK (
                        principal_key IS NULL OR length(principal_key) = 64
                    ),
                    home_account_id TEXT,
                    tenant_id TEXT,
                    object_id TEXT,
                    email_address TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, profile),
                    CHECK (
                        state <> 'ready' OR (
                            principal_key IS NOT NULL
                            AND home_account_id IS NOT NULL
                            AND tenant_id IS NOT NULL
                            AND object_id IS NOT NULL
                            AND email_address IS NOT NULL
                        )
                    )
                );
                CREATE TABLE IF NOT EXISTS microsoft_calendar_windows (
                    account_id TEXT PRIMARY KEY CHECK (account_id <> ''),
                    principal_key TEXT NOT NULL CHECK (length(principal_key) = 64),
                    window_start TEXT NOT NULL CHECK (window_start <> ''),
                    window_end TEXT NOT NULL CHECK (window_end <> ''),
                    cursor TEXT NOT NULL CHECK (
                        cursor <> '' AND length(CAST(cursor AS BLOB)) <= 32768
                    ),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS microsoft_calendar_events (
                    account_id TEXT NOT NULL CHECK (account_id <> ''),
                    event_id TEXT NOT NULL CHECK (
                        event_id <> '' AND length(CAST(event_id AS BLOB)) <= 512
                    ),
                    subject TEXT NOT NULL CHECK (length(CAST(subject AS BLOB)) <= 512),
                    start_date_time TEXT NOT NULL CHECK (
                        start_date_time <> ''
                        AND length(CAST(start_date_time AS BLOB)) <= 64
                    ),
                    start_time_zone TEXT NOT NULL CHECK (
                        start_time_zone <> ''
                        AND length(CAST(start_time_zone AS BLOB)) <= 128
                    ),
                    end_date_time TEXT NOT NULL CHECK (
                        end_date_time <> ''
                        AND length(CAST(end_date_time AS BLOB)) <= 64
                    ),
                    end_time_zone TEXT NOT NULL CHECK (
                        end_time_zone <> ''
                        AND length(CAST(end_time_zone AS BLOB)) <= 128
                    ),
                    is_all_day INTEGER NOT NULL CHECK (is_all_day IN (0, 1)),
                    location TEXT NOT NULL CHECK (length(CAST(location AS BLOB)) <= 512),
                    PRIMARY KEY (account_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS messages (
                    message_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    provider_message_id TEXT NOT NULL,
                    thread_id TEXT,
                    sender TEXT NOT NULL,
                    sender_name TEXT,
                    subject TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    discovered_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    analysis_at TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    analysis_request_id TEXT,
                    analysis_context_at TEXT,
                    analysis_body_char_limit INTEGER,
                    analysis_retryable INTEGER,
                    analysis_error_code TEXT,
                    analysis_retry_after_seconds INTEGER,
                    fallback_notified_at TEXT,
                    notified_at TEXT,
                    category TEXT,
                    priority TEXT,
                    summary TEXT,
                    action_required INTEGER,
                    suggested_action TEXT,
                    deadline_text TEXT,
                    deadline_iso TEXT,
                    confidence REAL,
                    last_error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_messages_pending
                    ON messages(status, next_retry_at);
                CREATE INDEX IF NOT EXISTS idx_messages_inbox_order
                    ON messages(received_at DESC, message_id DESC);
                CREATE TABLE IF NOT EXISTS suppressed_messages (
                    provider TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    message_key TEXT NOT NULL CHECK (length(message_key) = 64),
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY (provider, account_id, message_key)
                );
                CREATE INDEX IF NOT EXISTS idx_suppressed_messages_expiry
                    ON suppressed_messages(expires_at);
                CREATE TABLE IF NOT EXISTS message_attachments (
                    message_id TEXT NOT NULL,
                    part_id TEXT NOT NULL,
                    attachment_id TEXT,
                    filename TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
                    position INTEGER NOT NULL CHECK (position >= 0),
                    source_provider_message_id TEXT,
                    PRIMARY KEY (message_id, part_id),
                    UNIQUE (message_id, position)
                );
                CREATE INDEX IF NOT EXISTS idx_message_attachments_message
                    ON message_attachments(message_id, position);
                CREATE TRIGGER IF NOT EXISTS messages_delete_attachments
                AFTER DELETE ON messages
                BEGIN
                    DELETE FROM message_attachments WHERE message_id = OLD.message_id;
                END;
                CREATE TABLE IF NOT EXISTS outbound_sends (
                    dedupe_key TEXT PRIMARY KEY,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    gmail_message_id TEXT NOT NULL,
                    sent_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outbound_reservations (
                    dedupe_key TEXT PRIMARY KEY,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('reserved', 'ambiguous')),
                    reserved_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT
                );
                """
                + _AUTOMATION_TABLES_SQL,
            )
            db.execute("""CREATE TABLE IF NOT EXISTS automation_rule_selections (
                rule_id TEXT NOT NULL, version INTEGER NOT NULL,
                selection_json TEXT NOT NULL CHECK (length(selection_json) BETWEEN 2 AND 65536),
                PRIMARY KEY (rule_id, version),
                FOREIGN KEY (rule_id, version) REFERENCES automation_rule_versions(rule_id, version)
            )""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS automation_rule_selection_immutable
                BEFORE UPDATE ON automation_rule_selections BEGIN
                    SELECT RAISE(ABORT, 'Rule selection is immutable'); END""")
            _ensure_mailbox_scope_schema(db)
            _ensure_connect_jobs_schema(db, version)
            _ensure_connect_dispatch_schema(db)
            _ensure_automate_core_schema(db, version)
            _ensure_gmail_label_schema(db)
            _ensure_certificate_ledger_schema(db)
            if version < 18:
                _migrate_microsoft_principal_keys_v2(db)
            automation_run_columns = {
                str(row["name"])
                for row in db.execute("PRAGMA table_info(automation_runs)").fetchall()
            }
            automation_run_migrations = {
                "source_content_sha256": "TEXT",
                "extraction_context_at": "TEXT",
                "extraction_timezone": "TEXT",
                "extraction_body_char_limit": "INTEGER",
                "current_payload_id": "TEXT",
                "current_payload_sha256": "TEXT",
                "review_notified_at": "TEXT",
            }
            for column, definition in automation_run_migrations.items():
                if column not in automation_run_columns:
                    db.execute(f"ALTER TABLE automation_runs ADD COLUMN {column} {definition}")
            automation_event_columns = {
                str(row["name"])
                for row in db.execute("PRAGMA table_info(automation_events)").fetchall()
            }
            automation_event_migrations = {
                "payload_id": "TEXT",
                "payload_sha256": "TEXT",
                "decision": "TEXT",
                "transaction_id": "TEXT",
                "graph_event_id": "TEXT",
            }
            for column, definition in automation_event_migrations.items():
                if column not in automation_event_columns:
                    db.execute(f"ALTER TABLE automation_events ADD COLUMN {column} {definition}")
            if version < 17:
                db.execute("DROP TRIGGER IF EXISTS automation_runs_delete_proposal_payloads")
                db.execute(
                    "ALTER TABLE automation_proposal_payloads "
                    "RENAME TO automation_proposal_payloads_v16"
                )
                db.execute(
                    """CREATE TABLE automation_proposal_payloads (
                        payload_id TEXT PRIMARY KEY CHECK (length(payload_id) = 36),
                        run_id TEXT NOT NULL CHECK (run_id <> ''),
                        proposal_version INTEGER NOT NULL CHECK (proposal_version > 0),
                        status TEXT NOT NULL CHECK (status IN ('accepted', 'no_suggestions')),
                        request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64),
                        proposal_sha256 TEXT NOT NULL CHECK (length(proposal_sha256) = 64),
                        subject TEXT NOT NULL CHECK (length(CAST(subject AS BLOB)) <= 512),
                        attendees_json BLOB NOT NULL CHECK (
                            typeof(attendees_json) = 'blob'
                            AND length(attendees_json) BETWEEN 2 AND 32768
                        ),
                        start TEXT CHECK (start IS NULL OR length(CAST(start AS BLOB)) <= 64),
                        end TEXT CHECK (end IS NULL OR length(CAST(end AS BLOB)) <= 64),
                        timezone TEXT CHECK (
                            timezone IS NULL OR length(CAST(timezone AS BLOB)) <= 128
                        ),
                        suggestion_reason TEXT CHECK (
                            suggestion_reason IS NULL
                            OR length(CAST(suggestion_reason AS BLOB)) <= 512
                        ),
                        empty_reason TEXT CHECK (
                            empty_reason IS NULL
                            OR length(CAST(empty_reason AS BLOB)) <= 512
                        ),
                        observed_at TEXT NOT NULL CHECK (observed_at <> ''),
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        UNIQUE (run_id, proposal_version),
                        CHECK (
                            (status = 'accepted' AND start IS NOT NULL AND end IS NOT NULL
                                AND timezone IS NOT NULL AND suggestion_reason IS NOT NULL
                                AND empty_reason IS NULL AND expires_at IS NOT NULL)
                            OR (status = 'no_suggestions' AND start IS NULL AND end IS NULL
                                AND timezone IS NULL AND suggestion_reason IS NULL
                                AND empty_reason IS NOT NULL AND expires_at IS NULL)
                        )
                    )"""
                )
                db.execute(
                    """INSERT INTO automation_proposal_payloads(
                        payload_id, run_id, proposal_version, status, request_sha256,
                        proposal_sha256, subject, attendees_json, start, end, timezone,
                        suggestion_reason, empty_reason, observed_at, expires_at, created_at
                    )
                    SELECT payload_id, run_id, proposal_version, status, request_sha256,
                        proposal_sha256, subject, attendees_json, start, end, timezone,
                        suggestion_reason, empty_reason, observed_at, expires_at, created_at
                    FROM automation_proposal_payloads_v16"""
                )
                db.execute("DROP TABLE automation_proposal_payloads_v16")
                db.execute(
                    """CREATE TRIGGER automation_runs_delete_proposal_payloads
                    AFTER DELETE ON automation_runs
                    BEGIN
                        DELETE FROM automation_proposal_payloads WHERE run_id = OLD.run_id;
                    END
                    """
                )
            automation_payload_columns = {
                str(row["name"])
                for row in db.execute(
                    "PRAGMA table_info(automation_extraction_payloads)"
                ).fetchall()
            }
            automation_payload_migrations = {
                "organizer_address": "TEXT",
                "failure_count": "INTEGER NOT NULL DEFAULT 0",
                "next_retry_at": "TEXT",
                "last_error_code": "TEXT",
            }
            for column, definition in automation_payload_migrations.items():
                if column not in automation_payload_columns:
                    db.execute(
                        "ALTER TABLE automation_extraction_payloads "
                        f"ADD COLUMN {column} {definition}"
                    )
            stamp = datetime.now(UTC).isoformat()
            db.execute(
                """INSERT INTO mail_accounts(
                    provider, account_id, display_name, address, active,
                    created_at, updated_at
                ) SELECT ?, ?, 'Gmail', NULL, 1, ?, ?
                WHERE NOT EXISTS (SELECT 1 FROM mail_accounts)""",
                (DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID, stamp, stamp),
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)").fetchall()}
            if "analysis_at" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN analysis_at TEXT")
            migrations = {
                "analysis_request_id": "TEXT",
                "analysis_context_at": "TEXT",
                "analysis_body_char_limit": "INTEGER",
                "analysis_retryable": "INTEGER",
                "analysis_error_code": "TEXT",
                "analysis_retry_after_seconds": "INTEGER",
                "analysis_body_chars": (
                    "INTEGER CHECK (analysis_body_chars IS NULL OR analysis_body_chars >= 0)"
                ),
                "analysis_body_source_chars": (
                    "INTEGER CHECK (analysis_body_source_chars IS NULL "
                    "OR analysis_body_source_chars >= 0)"
                ),
            }
            for column, definition in migrations.items():
                if column not in columns:
                    db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
            _execute_transactional_script(
                db,
                """
                CREATE TRIGGER IF NOT EXISTS messages_body_counts_consistent_insert
                BEFORE INSERT ON messages
                WHEN (NEW.analysis_body_chars IS NULL) <> (NEW.analysis_body_source_chars IS NULL)
                  OR NEW.analysis_body_chars > NEW.analysis_body_source_chars
                BEGIN
                    SELECT RAISE(ABORT, 'message body counts are inconsistent');
                END;
                CREATE TRIGGER IF NOT EXISTS messages_body_counts_consistent_update
                BEFORE UPDATE OF analysis_body_chars, analysis_body_source_chars ON messages
                WHEN (NEW.analysis_body_chars IS NULL) <> (NEW.analysis_body_source_chars IS NULL)
                  OR NEW.analysis_body_chars > NEW.analysis_body_source_chars
                BEGIN
                    SELECT RAISE(ABORT, 'message body counts are inconsistent');
                END;
                """,
            )
            body_state.ensure_schema(db)
            db.execute("DROP TRIGGER IF EXISTS messages_delete_recipients_and_locations")
            _ensure_sent_capture_tables(db)
            _execute_transactional_script(db, SOURCE_OBSERVATION_SCHEMA)
            _migrate_thread_identity(db)
            _migrate_sent_capture(db, migration_observed_at)
            if version < 31:
                _migrate_source_observations(db, migration_observed_at)
            if SCHEMA_VERSION >= 36:
                removal.ensure_schema(db)
            _refresh_logical_messages_view(db)
            if version < 33:
                thread_migration.rebuild_messages(db)
            for statement in THREAD_DERIVED_SCHEMA:
                db.execute(statement)
            if version < 33:
                _recompute_derived(db, DERIVED_INPUT_TABLES)
            if version < 33:
                thread_migration.check_database(db)
            reconcile_state.ensure_schema(db)
            if version < 35:
                db.execute("DELETE FROM reconcile_coverage")
            if SCHEMA_VERSION >= 36:
                if version < 36:
                    removal.convert_saved_unfollow(db, migration_owner, now=datetime.now(UTC))
                thread_migration.check_database(db)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.path.chmod(0o600)

    def list_certificate_expiry_ledger(
        self,
        *,
        today: str,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        if not isinstance(today, str) or _CERTIFICATE_DATE_RE.fullmatch(today) is None:
            raise ValueError("Certificate ledger today must be YYYY-MM-DD")
        try:
            calendar_today = date.fromisoformat(today)
        except ValueError as exc:
            raise ValueError("Certificate ledger today must be a valid YYYY-MM-DD date") from exc
        if calendar_today.isoformat() != today:
            raise ValueError("Certificate ledger today must be canonical YYYY-MM-DD")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Certificate ledger limit must be between 1 and 500")

        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            eligible = (
                removal.CONTENT.retained_available_sql(
                    "certificate", message_id_field="source_message_id"
                )
                if removal.has_schema(db)
                else "1"
            )
            rows = db.execute(
                f"""SELECT certificate.certificate_id, policy.policy_id, policy.ordinal,
                    length(certificate.canonical_result_json) AS canonical_result_bytes,
                    CASE WHEN COALESCE(dispatch.source_available, 1) = 1 AND EXISTS (
                        SELECT 1 FROM messages AS message
                        JOIN message_attachments AS attachment
                          ON attachment.message_id = message.message_id
                        WHERE message.message_id = certificate.source_message_id
                          AND message.provider = certificate.provider
                          AND message.account_id = certificate.account_id
                          AND message.mailbox_identity_key = certificate.mailbox_identity_key
                          AND attachment.part_id = certificate.source_part_id
                    ) THEN 1 ELSE 0 END AS source_available
                FROM certificate_records AS certificate
                LEFT JOIN certificate_policy_rows AS policy
                  ON policy.certificate_id = certificate.certificate_id
                LEFT JOIN connect_job_dispatch AS dispatch
                  ON dispatch.job_id = certificate.connect_job_id
                WHERE ({eligible})
                ORDER BY CASE WHEN policy.expiration_date_iso IS NULL THEN 1 ELSE 0 END,
                    policy.expiration_date_iso, certificate.certificate_id, policy.ordinal
                LIMIT ?""",
                (limit,),
            ).fetchall()
            grouped: dict[str, list[tuple[int, sqlite3.Row]]] = {}
            for index, row in enumerate(rows):
                grouped.setdefault(str(row["certificate_id"]), []).append((index, row))
            values: list[dict[str, object] | None] = [None] * len(rows)
            response_bytes = len(b'{"items":[]}')
            evidence_bytes = 0
            rendered_count = 0
            for certificate_id, selections in grouped.items():
                canonical_result_bytes = selections[0][1]["canonical_result_bytes"]
                if type(canonical_result_bytes) is not int or canonical_result_bytes < 2:
                    raise RuntimeError("Stored certificate ledger evidence size is invalid")
                evidence_bytes += canonical_result_bytes
                if evidence_bytes > MAX_CERTIFICATE_LEDGER_EVIDENCE_BYTES:
                    raise RuntimeError(
                        "Certificate ledger evidence size exceeds the local API limit"
                    )
                parent = db.execute(
                    "SELECT * FROM certificate_records WHERE certificate_id = ?",
                    (certificate_id,),
                ).fetchone()
                if parent is None:
                    raise RuntimeError("Stored certificate ledger parent is missing")
                try:
                    canonical_json = bytes(parent["canonical_result_json"])
                    validated = _validate_certificate_record(canonical_json)
                except (CertificateResultInvalid, TypeError, ValueError) as exc:
                    raise RuntimeError("Stored certificate ledger record is invalid") from exc
                if (
                    validated.canonical_json != canonical_json
                    or validated.sha256 != parent["result_sha256"]
                ):
                    raise RuntimeError("Stored certificate ledger digest is invalid")
                mailbox_identity_key = str(parent["mailbox_identity_key"])
                if (
                    len(mailbox_identity_key) != 64
                    or any(
                        character not in "0123456789abcdef"
                        for character in mailbox_identity_key
                    )
                    or not parent["provider"]
                    or not parent["account_id"]
                    or not parent["source_message_id"]
                    or not parent["connect_job_id"]
                ):
                    raise RuntimeError("Stored certificate source identity is invalid")
                record = validated.record
                _certificate_assert_projection(db, parent, record)
                association_review_ordinals: set[int] = set()
                has_unmapped_association_review = False
                for item in record["withheld"]:
                    if item["reason"] != "POLICY_ASSOCIATION_UNCLEAR":
                        continue
                    match = re.fullmatch(
                        r"policies\[(\d+)\]\.[a-z_]+",
                        str(item["field"]),
                    )
                    if match is None:
                        has_unmapped_association_review = True
                    else:
                        association_review_ordinals.add(int(match.group(1)))
                stored_policies = record["policies"]
                if type(stored_policies) is not list:
                    raise RuntimeError("Stored certificate policies are invalid")
                has_unmapped_association_review = has_unmapped_association_review or any(
                    ordinal >= len(stored_policies)
                    for ordinal in association_review_ordinals
                )

                for index, selection in selections:
                    policy: dict[str, object] | None = None
                    policy_id: str | None = None
                    policy_ordinal: int | None = None
                    if selection["policy_id"] is not None:
                        policy_id = str(selection["policy_id"])
                        policy_ordinal = int(selection["ordinal"])
                        if (
                            not 0 <= policy_ordinal < len(stored_policies)
                        ):
                            raise RuntimeError("Stored certificate policy ordinal is invalid")
                        policy = stored_policies[policy_ordinal]
                        if type(policy) is not dict:
                            raise RuntimeError("Stored certificate policy is invalid")

                    review = record["review"]
                    assert isinstance(review, dict)
                    review_reasons = list(review["reasons"])
                    if policy is None:
                        expiry_status = "review"
                    else:
                        review_reasons = [
                            reason
                            for reason in review_reasons
                            if reason
                            not in {
                                "POLICY_DATE_REVIEW",
                                *(
                                    ()
                                    if has_unmapped_association_review
                                    else ("POLICY_ASSOCIATION_UNCLEAR",)
                                ),
                            }
                        ]
                        policy_reasons = list(policy["review_reasons"])
                        if (
                            policy_ordinal in association_review_ordinals
                            and "ASSOCIATION_UNCLEAR" not in policy_reasons
                        ):
                            policy_reasons.append("ASSOCIATION_UNCLEAR")
                        review_reasons.extend(policy_reasons)
                        expiration = policy["expiration_date"]
                        if expiration is None or expiration["iso"] is None:
                            expiry_status = "review"
                        else:
                            expiry_date = date.fromisoformat(str(expiration["iso"]))
                            if expiry_date < calendar_today:
                                expiry_status = "expired"
                            elif expiry_date == calendar_today:
                                expiry_status = "expires_today"
                            else:
                                expiry_status = "upcoming"
                    rendered = {
                        "certificate_id": certificate_id,
                        "certificate_holder": self._certificate_text_value_from_record(
                            record, "certificate_holder"
                        ),
                        "insured": self._certificate_text_value_from_record(record, "insured"),
                        "producer": self._certificate_text_value_from_record(record, "producer"),
                        "policy_id": policy_id,
                        "policy_ordinal": policy_ordinal,
                        "coverage": self._certificate_text_from_policy(policy, "coverage"),
                        "insurer": self._certificate_text_from_policy(policy, "insurer"),
                        "policy_number": self._certificate_text_from_policy(
                            policy, "policy_number"
                        ),
                        "effective_date_iso": self._certificate_date_field(
                            policy, "effective_date", "iso"
                        ),
                        "effective_date_ambiguous": self._certificate_date_field(
                            policy, "effective_date", "ambiguous"
                        ),
                        "effective_date_candidates": self._certificate_date_candidates(
                            policy, "effective_date"
                        ),
                        "expiration_date_iso": self._certificate_date_field(
                            policy, "expiration_date", "iso"
                        ),
                        "expiration_date_ambiguous": self._certificate_date_field(
                            policy, "expiration_date", "ambiguous"
                        ),
                        "expiration_date_candidates": self._certificate_date_candidates(
                            policy, "expiration_date"
                        ),
                        "expiry_status": expiry_status,
                        "review_state": "needs_review" if review_reasons else "extracted",
                        "review_reasons": review_reasons,
                        "source_message_id": str(parent["source_message_id"]),
                        "source_part_id": str(parent["source_part_id"]),
                        "connect_job_id": str(parent["connect_job_id"]),
                        "source_available": bool(selection["source_available"]),
                    }
                    encoded = json.dumps(
                        rendered,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8")
                    response_bytes += len(encoded) + (1 if rendered_count else 0)
                    if response_bytes > MAX_CERTIFICATE_LEDGER_RESPONSE_BYTES:
                        raise RuntimeError(
                            "Certificate ledger response size exceeds the local API limit"
                        )
                    rendered_count += 1
                    values[index] = rendered
        if any(value is None for value in values):
            raise RuntimeError("Stored certificate ledger row was not rendered")
        return [value for value in values if value is not None]

    @staticmethod
    def _certificate_text_value_from_record(
        record: dict[str, object],
        name: str,
    ) -> str | None:
        value = record[name]
        if value is None:
            return None
        if type(value) is not dict or not isinstance(value.get("text"), str):
            raise RuntimeError("Stored certificate party text is invalid")
        return str(value["text"])

    @staticmethod
    def _certificate_text_from_policy(
        policy: dict[str, object] | None,
        name: str,
    ) -> str | None:
        if policy is None or policy[name] is None:
            return None
        value = policy[name]
        if type(value) is not dict or not isinstance(value.get("text"), str):
            raise RuntimeError("Stored certificate policy text is invalid")
        return str(value["text"])

    @staticmethod
    def _certificate_date_field(
        policy: dict[str, object] | None,
        name: str,
        field_name: str,
    ) -> str | bool | None:
        if policy is None or policy[name] is None:
            return None
        value = policy[name]
        if type(value) is not dict:
            raise RuntimeError("Stored certificate policy date is invalid")
        field_value = value[field_name]
        if field_name == "iso":
            return str(field_value) if field_value is not None else None
        return bool(field_value)

    @staticmethod
    def _certificate_date_candidates(
        policy: dict[str, object] | None,
        name: str,
    ) -> list[str] | None:
        if policy is None or policy[name] is None:
            return []
        value = policy[name]
        if type(value) is not dict or type(value.get("candidates")) is not list:
            raise RuntimeError("Stored certificate policy date candidates are invalid")
        return [str(candidate) for candidate in value["candidates"]]

    def mail_accounts(self) -> list[MailAccount]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT provider, account_id, display_name, address, active,
                    created_at, updated_at, mailbox_identity_key,
                    legacy_identity_status, legacy_identity_key
                FROM mail_accounts
                ORDER BY active DESC, casefold(display_name), provider, account_id"""
            ).fetchall()
        return [_mail_account(row) for row in rows]

    def mail_account(self, provider: str, account_id: str) -> MailAccount | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT provider, account_id, display_name, address, active,
                    created_at, updated_at, mailbox_identity_key,
                    legacy_identity_status, legacy_identity_key
                FROM mail_accounts WHERE provider = ? AND account_id = ?""",
                (provider, account_id),
            ).fetchone()
        if row is None:
            return None
        return _mail_account(row)

    def mail_account_by_address(self, provider: str, address: str) -> MailAccount | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT provider, account_id, display_name, address, active,
                    created_at, updated_at, mailbox_identity_key,
                    legacy_identity_status, legacy_identity_key
                FROM mail_accounts WHERE provider = ? AND address = ?""",
                (provider, address),
            ).fetchone()
        if row is None:
            return None
        return _mail_account(row)

    def mail_account_has_history(self, provider: str, account_id: str) -> bool:
        with self.connection() as db:
            row = db.execute(
                """SELECT
                    EXISTS(
                        SELECT 1 FROM mailbox_state
                        WHERE provider = ?1 AND account_id = ?2
                    ) OR EXISTS(
                        SELECT 1 FROM messages
                        WHERE provider = ?1 AND account_id = ?2
                    ) AS has_history""",
                (provider, account_id),
            ).fetchone()
        return bool(row["has_history"])

    def active_mail_account(self) -> MailAccount | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT provider, account_id, display_name, address, active,
                    created_at, updated_at, mailbox_identity_key,
                    legacy_identity_status, legacy_identity_key
                FROM mail_accounts WHERE active = 1"""
            ).fetchone()
        if row is None:
            return None
        return _mail_account(row)

    def register_mail_account(
        self,
        provider: str,
        account_id: str,
        *,
        display_name: str,
        address: str | None = None,
        active: bool = False,
        operation=None,
    ) -> MailAccount:
        if not provider or not account_id or not display_name:
            raise ValueError("Mail account identity and display name must be non-empty")
        stamp = datetime.now(UTC).isoformat()
        with self.derived_connection(operation) as db:
            if active:
                db.execute(
                    "UPDATE mail_accounts SET active = 0, updated_at = ? WHERE active = 1",
                    (stamp,),
                )
            db.execute(
                """INSERT INTO mail_accounts(
                    provider, account_id, display_name, address, active,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (provider, account_id, display_name, address, int(active), stamp, stamp),
            )
        account = self.mail_account(provider, account_id)
        assert account is not None
        return account

    def update_mail_account_identity(
        self,
        provider: str,
        account_id: str,
        *,
        display_name: str,
        address: str,
        operation=None,
    ) -> MailAccount:
        stamp = datetime.now(UTC).isoformat()
        with self.derived_connection(operation) as db:
            cursor = db.execute(
                """UPDATE mail_accounts
                SET display_name = ?, address = ?, updated_at = ?
                WHERE provider = ? AND account_id = ?""",
                (display_name, address, stamp, provider, account_id),
            )
            if cursor.rowcount != 1:
                raise KeyError((provider, account_id))
        account = self.mail_account(provider, account_id)
        assert account is not None
        return account

    def reconcile_mailbox_identity(
        self,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        *,
        legacy_status: str | None = None,
        preserve_cursor: bool = False,
        operation=None,
    ) -> MailAccount:
        _require_mailbox_identity_key(mailbox_identity_key)
        if legacy_status not in {None, "continuity_proven", "replacement", "unresolved"}:
            raise ValueError("legacy mailbox identity status is invalid")
        stamp = datetime.now(UTC).isoformat()
        with self.derived_connection(operation) as db:
            row = db.execute(
                """SELECT mailbox_identity_key, legacy_identity_status,
                    legacy_identity_key FROM mail_accounts
                WHERE provider = ? AND account_id = ?""",
                (provider, account_id),
            ).fetchone()
            if row is None:
                raise KeyError((provider, account_id))
            previous = (
                str(row["mailbox_identity_key"])
                if row["mailbox_identity_key"] is not None
                else None
            )
            status = legacy_status or str(row["legacy_identity_status"])
            legacy_key = (
                str(row["legacy_identity_key"]) if row["legacy_identity_key"] is not None else None
            )
            if previous is not None and previous != mailbox_identity_key:
                status = "replacement"
                legacy_key = previous
            elif previous is None and status == "continuity_proven":
                legacy_key = mailbox_identity_key
            db.execute(
                """UPDATE mail_accounts
                SET mailbox_identity_key = ?, legacy_identity_status = ?,
                    legacy_identity_key = ?, updated_at = ?
                WHERE provider = ? AND account_id = ?""",
                (mailbox_identity_key, status, legacy_key, stamp, provider, account_id),
            )
            if previous != mailbox_identity_key and not preserve_cursor:
                db.execute(
                    "DELETE FROM mailbox_state WHERE provider = ? AND account_id = ?",
                    (provider, account_id),
                )
            if previous is None and status == "continuity_proven":
                _bind_pending_legacy_identity(db, provider, account_id)
            if provider == "gmail":
                selector_set = db.execute(
                    """SELECT current_mailbox_identity_key, revision
                    FROM gmail_label_selector_sets
                    WHERE provider = 'gmail' AND account_id = ?""",
                    (account_id,),
                ).fetchone()
                if selector_set is None:
                    db.execute(
                        """INSERT INTO gmail_label_selector_sets(
                            provider, account_id, current_mailbox_identity_key,
                            revision, created_at, updated_at
                        ) VALUES ('gmail', ?, ?, 0, ?, ?)""",
                        (account_id, mailbox_identity_key, stamp, stamp),
                    )
                    self._delete_gmail_label_validation(db, account_id)
                elif selector_set["current_mailbox_identity_key"] != mailbox_identity_key:
                    revision = int(selector_set["revision"])
                    if revision == SQLITE_MAX_INTEGER:
                        raise GmailLabelStoreError("gmail_selector_revision_overflow")
                    db.execute(
                        """UPDATE gmail_label_selector_sets
                        SET current_mailbox_identity_key = ?, revision = ?, updated_at = ?
                        WHERE provider = 'gmail' AND account_id = ?""",
                        (mailbox_identity_key, revision + 1, stamp, account_id),
                    )
                    self._delete_gmail_label_validation(db, account_id)
                    db.execute(
                        """DELETE FROM gmail_recovery_state
                        WHERE provider = 'gmail' AND account_id = ?""",
                        (account_id,),
                    )
        account = self.mail_account(provider, account_id)
        assert account is not None
        return account

    def require_mailbox_identity(
        self, provider: str, account_id: str, mailbox_identity_key: str
    ) -> None:
        with self.connection() as db:
            row = db.execute(
                """SELECT 1 FROM mail_accounts
                WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?""",
                (provider, account_id, mailbox_identity_key),
            ).fetchone()
        if row is None:
            raise MailboxIdentityChanged("mailbox identity changed")

    def gmail_label_selector_set(self, account_id: str) -> GmailLabelSelectorSet | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT provider, account_id, current_mailbox_identity_key,
                    revision, created_at, updated_at
                FROM gmail_label_selector_sets
                WHERE provider = 'gmail' AND account_id = ?""",
                (account_id,),
            ).fetchone()
        return _gmail_label_selector_set(row) if row is not None else None

    def gmail_label_selectors(
        self,
        account_id: str,
        *,
        mailbox_identity_key: str | None = None,
    ) -> tuple[GmailLabelSelector, ...]:
        parameters: list[object] = [account_id]
        identity_clause = ""
        if mailbox_identity_key is not None:
            _require_mailbox_identity_key(mailbox_identity_key)
            identity_clause = " AND mailbox_identity_key = ?"
            parameters.append(mailbox_identity_key)
        with self.connection() as db:
            rows = db.execute(
                """SELECT selector_id, provider, account_id, mailbox_identity_key,
                    label_id, selected_display_name, created_at
                FROM gmail_label_selectors
                WHERE provider = 'gmail' AND account_id = ?"""
                + identity_clause
                + " ORDER BY selector_id",
                parameters,
            ).fetchall()
        return tuple(_gmail_label_selector(row) for row in rows)

    def gmail_current_label_selectors(
        self,
        account_id: str,
        mailbox_identity_key: str,
    ) -> tuple[GmailLabelSelector, ...]:
        _require_mailbox_identity_key(mailbox_identity_key)
        with self.connection() as db:
            selector_set = db.execute(
                """SELECT current_mailbox_identity_key
                FROM gmail_label_selector_sets
                WHERE provider = 'gmail' AND account_id = ?""",
                (account_id,),
            ).fetchone()
            account = db.execute(
                """SELECT mailbox_identity_key FROM mail_accounts
                WHERE provider = 'gmail' AND account_id = ?""",
                (account_id,),
            ).fetchone()
            if (
                selector_set is None
                or account is None
                or selector_set["current_mailbox_identity_key"] != mailbox_identity_key
                or account["mailbox_identity_key"] != mailbox_identity_key
            ):
                raise MailboxIdentityChanged("mailbox identity changed")
            rows = db.execute(
                """SELECT selector_id, provider, account_id, mailbox_identity_key,
                    label_id, selected_display_name, created_at
                FROM gmail_label_selectors
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ?
                ORDER BY selector_id""",
                (account_id, mailbox_identity_key),
            ).fetchall()
        return tuple(_gmail_label_selector(row) for row in rows)

    @staticmethod
    def _delete_gmail_label_validation(
        db: sqlite3.Connection,
        account_id: str,
    ) -> None:
        db.execute(
            """DELETE FROM gmail_label_selector_validations
            WHERE provider = 'gmail' AND account_id = ?""",
            (account_id,),
        )
        db.execute(
            """DELETE FROM gmail_label_validation_sets
            WHERE provider = 'gmail' AND account_id = ?""",
            (account_id,),
        )

    def persist_gmail_label_validation(
        self,
        account_id: str,
        mailbox_identity_key: str,
        expected_revision: int,
        catalog_labels: Sequence[tuple[str, str, str]],
        *,
        now: datetime | None = None,
    ) -> GmailLabelValidationSnapshot:
        _require_mailbox_identity_key(mailbox_identity_key)
        expected = _require_revision(expected_revision)
        labels: dict[str, tuple[str, str]] = {}
        for raw_label_id, raw_display_name, raw_label_type in catalog_labels:
            label_id = _require_bounded_text(
                raw_label_id,
                maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
                field="gmail label id",
            )
            display_name = _require_bounded_text(
                raw_display_name,
                maximum_bytes=MAX_GMAIL_LABEL_NAME_BYTES,
                field="gmail label display name",
            )
            if raw_label_type not in {"user", "system"}:
                raise ValueError("gmail label type is invalid")
            if label_id in labels:
                raise ValueError("gmail label ids must be unique")
            labels[label_id] = (display_name, raw_label_type)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            selector_set = self._require_current_gmail_selector_set(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if int(selector_set["revision"]) != expected:
                raise GmailLabelStoreError("stale_revision")
            previous_names = {
                str(row["selector_id"]): str(row["display_name"])
                for row in db.execute(
                    """SELECT selector_id, display_name
                    FROM gmail_label_selector_validations
                    WHERE provider = 'gmail' AND account_id = ?
                      AND mailbox_identity_key = ?""",
                    (account_id, mailbox_identity_key),
                ).fetchall()
            }
            selectors = tuple(
                _gmail_label_selector(row)
                for row in db.execute(
                    """SELECT selector_id, provider, account_id, mailbox_identity_key,
                        label_id, selected_display_name, created_at
                    FROM gmail_label_selectors
                    WHERE provider = 'gmail' AND account_id = ?
                      AND mailbox_identity_key = ?
                    ORDER BY selector_id""",
                    (account_id, mailbox_identity_key),
                ).fetchall()
            )
            validations: list[GmailLabelSelectorValidation] = []
            for selector in selectors:
                catalog_label = labels.get(selector.label_id)
                if catalog_label is None:
                    status = "deleted"
                    display_name = previous_names.get(
                        selector.selector_id,
                        selector.selected_display_name,
                    )
                else:
                    display_name, label_type = catalog_label
                    status = "active" if label_type == "user" else "not_user"
                validations.append(
                    GmailLabelSelectorValidation(
                        selector_id=selector.selector_id,
                        label_id=selector.label_id,
                        status=status,
                        display_name=display_name,
                    )
                )
            self._delete_gmail_label_validation(db, account_id)
            db.execute(
                """INSERT INTO gmail_label_validation_sets(
                    provider, account_id, mailbox_identity_key,
                    selector_revision, validated_at, catalog_state
                ) VALUES ('gmail', ?, ?, ?, ?, 'current')""",
                (account_id, mailbox_identity_key, expected, stamp),
            )
            db.executemany(
                """INSERT INTO gmail_label_selector_validations(
                    selector_id, provider, account_id, mailbox_identity_key,
                    selector_revision, label_id, status, display_name
                ) VALUES (?, 'gmail', ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        validation.selector_id,
                        account_id,
                        mailbox_identity_key,
                        expected,
                        validation.label_id,
                        validation.status,
                        validation.display_name,
                    )
                    for validation in validations
                ),
            )
        return GmailLabelValidationSnapshot(
            provider="gmail",
            account_id=account_id,
            mailbox_identity_key=mailbox_identity_key,
            selector_revision=expected,
            validated_at=stamp,
            catalog_state="current",
            selectors=tuple(validations),
        )

    def persist_gmail_label_invalid_catalog(
        self,
        account_id: str,
        mailbox_identity_key: str,
        expected_revision: int,
        *,
        now: datetime | None = None,
    ) -> GmailLabelValidationSnapshot:
        _require_mailbox_identity_key(mailbox_identity_key)
        expected = _require_revision(expected_revision)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            selector_set = self._require_current_gmail_selector_set(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if int(selector_set["revision"]) != expected:
                raise GmailLabelStoreError("stale_revision")
            self._delete_gmail_label_validation(db, account_id)
            db.execute(
                """INSERT INTO gmail_label_validation_sets(
                    provider, account_id, mailbox_identity_key,
                    selector_revision, validated_at, catalog_state
                ) VALUES ('gmail', ?, ?, ?, ?, 'invalid_catalog')""",
                (account_id, mailbox_identity_key, expected, stamp),
            )
        return GmailLabelValidationSnapshot(
            provider="gmail",
            account_id=account_id,
            mailbox_identity_key=mailbox_identity_key,
            selector_revision=expected,
            validated_at=stamp,
            catalog_state="invalid_catalog",
            selectors=(),
        )

    def gmail_label_validation_snapshot(
        self,
        account_id: str,
        mailbox_identity_key: str,
        selector_revision: int,
    ) -> GmailLabelValidationSnapshot | None:
        _require_mailbox_identity_key(mailbox_identity_key)
        revision = _require_revision(selector_revision)
        with self.connection() as db:
            snapshot = db.execute(
                """SELECT v.provider, v.account_id, v.mailbox_identity_key,
                    v.selector_revision, v.validated_at, v.catalog_state
                FROM gmail_label_validation_sets AS v
                JOIN gmail_label_selector_sets AS s
                  ON s.provider = v.provider AND s.account_id = v.account_id
                JOIN mail_accounts AS a
                  ON a.provider = v.provider AND a.account_id = v.account_id
                WHERE v.provider = 'gmail' AND v.account_id = ?
                  AND v.mailbox_identity_key = ? AND v.selector_revision = ?
                  AND s.current_mailbox_identity_key = v.mailbox_identity_key
                  AND s.revision = v.selector_revision
                  AND a.mailbox_identity_key = v.mailbox_identity_key""",
                (account_id, mailbox_identity_key, revision),
            ).fetchone()
            if snapshot is None:
                return None
            selectors = db.execute(
                """SELECT selector_id, label_id
                FROM gmail_label_selectors
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ?
                ORDER BY selector_id""",
                (account_id, mailbox_identity_key),
            ).fetchall()
            rows = db.execute(
                """SELECT selector_id, label_id, status, display_name
                FROM gmail_label_selector_validations
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ? AND selector_revision = ?
                ORDER BY selector_id""",
                (account_id, mailbox_identity_key, revision),
            ).fetchall()
        catalog_state = str(snapshot["catalog_state"])
        expected_selectors = [
            (str(row["selector_id"]), str(row["label_id"])) for row in selectors
        ]
        validated_selectors = [
            (str(row["selector_id"]), str(row["label_id"])) for row in rows
        ]
        if catalog_state == "current" and validated_selectors != expected_selectors:
            return None
        if catalog_state == "invalid_catalog" and rows:
            return None
        return GmailLabelValidationSnapshot(
            provider=str(snapshot["provider"]),
            account_id=str(snapshot["account_id"]),
            mailbox_identity_key=str(snapshot["mailbox_identity_key"]),
            selector_revision=int(snapshot["selector_revision"]),
            validated_at=str(snapshot["validated_at"]),
            catalog_state=catalog_state,
            selectors=tuple(
                GmailLabelSelectorValidation(
                    selector_id=str(row["selector_id"]),
                    label_id=str(row["label_id"]),
                    status=str(row["status"]),
                    display_name=str(row["display_name"]),
                )
                for row in rows
            ),
        )

    def invalidate_gmail_label_validation(
        self,
        account_id: str,
        mailbox_identity_key: str,
        selector_revision: int,
    ) -> bool:
        _require_mailbox_identity_key(mailbox_identity_key)
        revision = _require_revision(selector_revision)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = db.execute(
                """SELECT 1 FROM gmail_label_validation_sets
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ? AND selector_revision = ?""",
                (account_id, mailbox_identity_key, revision),
            ).fetchone()
            if snapshot is None:
                return False
            self._delete_gmail_label_validation(db, account_id)
        return True

    @staticmethod
    def _require_current_gmail_selector_set(
        db: sqlite3.Connection,
        *,
        account_id: str,
        mailbox_identity_key: str,
    ) -> sqlite3.Row:
        row = db.execute(
            """SELECT s.current_mailbox_identity_key, s.revision
            FROM gmail_label_selector_sets AS s
            JOIN mail_accounts AS a
              ON a.provider = s.provider AND a.account_id = s.account_id
            WHERE s.provider = 'gmail' AND s.account_id = ?""",
            (account_id,),
        ).fetchone()
        if (
            row is None
            or row["current_mailbox_identity_key"] != mailbox_identity_key
            or db.execute(
                """SELECT 1 FROM mail_accounts
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ?""",
                (account_id, mailbox_identity_key),
            ).fetchone()
            is None
        ):
            raise MailboxIdentityChanged("mailbox identity changed")
        return row

    def add_gmail_label_selector(
        self,
        account_id: str,
        mailbox_identity_key: str,
        label_id: str,
        display_name: str,
        expected_revision: int,
        *,
        now: datetime | None = None,
    ) -> tuple[int, GmailLabelSelector]:
        _require_mailbox_identity_key(mailbox_identity_key)
        expected = _require_revision(expected_revision)
        bounded_label_id = _require_bounded_text(
            label_id,
            maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
            field="gmail label id",
        )
        bounded_display_name = _require_bounded_text(
            display_name,
            maximum_bytes=MAX_GMAIL_LABEL_NAME_BYTES,
            field="gmail label display name",
        )
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        selector_id = str(uuid.uuid4())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            selector_set = self._require_current_gmail_selector_set(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            revision = int(selector_set["revision"])
            if revision != expected:
                raise GmailLabelStoreError("stale_revision")
            if revision == SQLITE_MAX_INTEGER:
                raise GmailLabelStoreError("gmail_selector_revision_overflow")
            if (
                db.execute(
                    """SELECT 1 FROM gmail_label_selectors
                    WHERE provider = 'gmail' AND account_id = ?
                      AND mailbox_identity_key = ? AND label_id = ?""",
                    (account_id, mailbox_identity_key, bounded_label_id),
                ).fetchone()
                is not None
            ):
                raise GmailLabelStoreError("conflict")
            count = int(
                db.execute(
                    """SELECT COUNT(*) FROM gmail_label_selectors
                    WHERE provider = 'gmail' AND account_id = ?""",
                    (account_id,),
                ).fetchone()[0]
            )
            if count >= MAX_GMAIL_LABEL_SELECTORS:
                raise GmailLabelStoreError("limit_exceeded")
            db.execute(
                """INSERT INTO gmail_label_selectors(
                    selector_id, provider, account_id, mailbox_identity_key,
                    label_id, selected_display_name, created_at
                ) VALUES (?, 'gmail', ?, ?, ?, ?, ?)""",
                (
                    selector_id,
                    account_id,
                    mailbox_identity_key,
                    bounded_label_id,
                    bounded_display_name,
                    stamp,
                ),
            )
            new_revision = revision + 1
            changed = db.execute(
                """UPDATE gmail_label_selector_sets
                SET revision = ?, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?
                  AND current_mailbox_identity_key = ? AND revision = ?""",
                (new_revision, stamp, account_id, mailbox_identity_key, revision),
            )
            if changed.rowcount != 1:
                raise GmailLabelStoreError("stale_revision")
            self._delete_gmail_label_validation(db, account_id)
        selector = GmailLabelSelector(
            selector_id=selector_id,
            provider="gmail",
            account_id=account_id,
            mailbox_identity_key=mailbox_identity_key,
            label_id=bounded_label_id,
            selected_display_name=bounded_display_name,
            created_at=stamp,
        )
        return new_revision, selector

    def remove_gmail_label_selector(
        self,
        account_id: str,
        mailbox_identity_key: str,
        selector_id: str,
        expected_revision: int,
        *,
        now: datetime | None = None,
    ) -> int:
        _require_mailbox_identity_key(mailbox_identity_key)
        if not _valid_uuid_v4(selector_id):
            raise ValueError("selector id must be a canonical UUIDv4")
        expected = _require_revision(expected_revision)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            selector_set = self._require_current_gmail_selector_set(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            revision = int(selector_set["revision"])
            if revision != expected:
                raise GmailLabelStoreError("stale_revision")
            if revision == SQLITE_MAX_INTEGER:
                raise GmailLabelStoreError("gmail_selector_revision_overflow")
            deleted = db.execute(
                """DELETE FROM gmail_label_selectors
                WHERE provider = 'gmail' AND account_id = ? AND selector_id = ?""",
                (account_id, selector_id),
            )
            if deleted.rowcount != 1:
                raise GmailLabelStoreError("not_found")
            new_revision = revision + 1
            changed = db.execute(
                """UPDATE gmail_label_selector_sets
                SET revision = ?, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?
                  AND current_mailbox_identity_key = ? AND revision = ?""",
                (new_revision, stamp, account_id, mailbox_identity_key, revision),
            )
            if changed.rowcount != 1:
                raise GmailLabelStoreError("stale_revision")
            self._delete_gmail_label_validation(db, account_id)
        return new_revision

    def gmail_label_selector_is_current(
        self,
        account_id: str,
        mailbox_identity_key: str,
        selector_id: str,
        label_id: str,
    ) -> bool:
        _require_mailbox_identity_key(mailbox_identity_key)
        if not _valid_uuid_v4(selector_id):
            return False
        with self.connection() as db:
            return (
                db.execute(
                    """SELECT 1 FROM gmail_label_selectors AS l
                    JOIN gmail_label_selector_sets AS s
                      ON s.provider = l.provider AND s.account_id = l.account_id
                    JOIN mail_accounts AS a
                      ON a.provider = l.provider AND a.account_id = l.account_id
                    WHERE l.provider = 'gmail' AND l.account_id = ?
                      AND l.mailbox_identity_key = ?
                      AND l.selector_id = ? AND l.label_id = ?
                      AND s.current_mailbox_identity_key = l.mailbox_identity_key
                      AND a.mailbox_identity_key = l.mailbox_identity_key""",
                    (account_id, mailbox_identity_key, selector_id, label_id),
                ).fetchone()
                is not None
            )

    def create_gmail_recovery_state(
        self,
        account_id: str,
        mailbox_identity_key: str,
        selector_revision: int,
        sender_snapshot: Sequence[tuple[str, str | None]],
        selector_snapshot: Sequence[object],
        recovery_after_exclusive_epoch: int,
        recovery_before_exclusive_epoch: int,
        replacement_history_cursor: str,
        *,
        retention_cutoff: datetime | None = None,
        query_scope: str = FULL_FOLDER_SCOPE,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        _require_mailbox_identity_key(mailbox_identity_key)
        revision = _require_revision(selector_revision)
        if (
            type(recovery_after_exclusive_epoch) is not int
            or type(recovery_before_exclusive_epoch) is not int
            or recovery_after_exclusive_epoch < 0
            or recovery_before_exclusive_epoch <= recovery_after_exclusive_epoch
            or recovery_before_exclusive_epoch > SQLITE_MAX_INTEGER
        ):
            raise ValueError("gmail recovery window is invalid")
        cursor = _require_bounded_text(
            replacement_history_cursor,
            maximum_bytes=MAX_GMAIL_RECOVERY_CURSOR_BYTES,
            field="gmail replacement history cursor",
        )
        if retention_cutoff is None:
            retention_cutoff = datetime.fromtimestamp(
                recovery_after_exclusive_epoch, tz=UTC
            )
        if (
            not isinstance(retention_cutoff, datetime)
            or retention_cutoff.tzinfo is None
            or retention_cutoff.utcoffset() != timedelta(0)
            or retention_cutoff < datetime(1970, 1, 1, tzinfo=UTC)
        ):
            raise ValueError("gmail recovery retention cutoff is invalid")
        retention_cutoff_stamp = retention_cutoff.astimezone(UTC).isoformat()
        sender_json = encode_gmail_sender_snapshot(sender_snapshot)
        selector_json = encode_gmail_selector_snapshot(selector_snapshot)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            selector_set = self._require_current_gmail_selector_set(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            active = db.execute(
                """SELECT active FROM mail_accounts
                WHERE provider = 'gmail' AND account_id = ?""",
                (account_id,),
            ).fetchone()
            if active is None or not bool(active["active"]):
                raise GmailLabelStoreError("account_not_active")
            if int(selector_set["revision"]) != revision:
                raise GmailLabelStoreError("stale_revision")
            for frozen_selector in decode_gmail_selector_snapshot(selector_json):
                if (
                    db.execute(
                        """SELECT 1 FROM gmail_label_selectors
                        WHERE provider = 'gmail' AND account_id = ?
                          AND mailbox_identity_key = ? AND selector_id = ?
                          AND label_id = ?""",
                        (
                            account_id,
                            mailbox_identity_key,
                            frozen_selector.selector_id,
                            frozen_selector.label_id,
                        ),
                    ).fetchone()
                    is None
                ):
                    raise GmailLabelStoreError("gmail_recovery_grant_revoked")
            try:
                db.execute(
                    """INSERT INTO gmail_recovery_state(
                        provider, account_id, mailbox_identity_key, selector_revision,
                        sender_snapshot_json, selector_snapshot_json,
                        recovery_after_exclusive_epoch, recovery_before_exclusive_epoch,
                        retention_cutoff, replacement_history_cursor,
                        page_token, current_page_ids_json,
                        page_loaded, next_index, page_count, terminal_candidate_count,
                        invalid_page_token_count, consecutive_retry_count,
                        state, failure_code, next_retry_at, created_at, updated_at,
                        query_scope
                    ) VALUES (
                        'gmail', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, X'5B5D',
                        0, 0, 0, 0, 0, 0, 'collecting', NULL, NULL, ?, ?, ?
                    )""",
                    (
                        account_id,
                        mailbox_identity_key,
                        revision,
                        sender_json,
                        selector_json,
                        recovery_after_exclusive_epoch,
                        recovery_before_exclusive_epoch,
                        retention_cutoff_stamp,
                        cursor,
                        stamp,
                        stamp,
                        query_scope,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise GmailLabelStoreError("conflict") from exc
            row = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        assert row is not None
        return _gmail_recovery_state(row)

    def gmail_recovery_state(self, account_id: str) -> GmailRecoveryState | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        return _gmail_recovery_state(row) if row is not None else None

    @staticmethod
    def _require_current_gmail_recovery(
        db: sqlite3.Connection,
        *,
        account_id: str,
        mailbox_identity_key: str,
    ) -> tuple[sqlite3.Row, GmailRecoveryState]:
        Store._require_current_gmail_selector_set(
            db,
            account_id=account_id,
            mailbox_identity_key=mailbox_identity_key,
        )
        row = db.execute(
            "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
            (account_id,),
        ).fetchone()
        if row is None:
            raise GmailLabelStoreError("not_found")
        state = _gmail_recovery_state(row)
        if state.mailbox_identity_key != mailbox_identity_key:
            raise MailboxIdentityChanged("mailbox identity changed")
        active = db.execute(
            """SELECT active FROM mail_accounts
            WHERE provider = 'gmail' AND account_id = ?""",
            (account_id,),
        ).fetchone()
        if active is None or not bool(active["active"]):
            raise GmailLabelStoreError("account_not_active")
        return row, state

    def store_gmail_recovery_page(
        self,
        account_id: str,
        mailbox_identity_key: str,
        message_ids: Sequence[str],
        next_page_token: str | None,
        *,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        _require_mailbox_identity_key(mailbox_identity_key)
        page_json = encode_gmail_recovery_page(message_ids)
        if next_page_token is not None:
            next_page_token = _require_bounded_text(
                next_page_token,
                maximum_bytes=MAX_GMAIL_RECOVERY_PAGE_TOKEN_BYTES,
                field="gmail recovery page token",
            )
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if state.page_loaded:
                raise GmailLabelStoreError("gmail_recovery_page_already_loaded")
            if state.page_count == SQLITE_MAX_INTEGER:
                raise GmailLabelStoreError("gmail_recovery_counter_overflow")
            db.execute(
                """UPDATE gmail_recovery_state
                SET page_token = ?, current_page_ids_json = ?, page_loaded = 1,
                    next_index = 0, page_count = page_count + 1,
                    consecutive_retry_count = 0, state = 'collecting',
                    failure_code = NULL, next_retry_at = NULL, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (next_page_token, page_json, stamp, account_id),
            )
            updated = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        assert updated is not None
        return _gmail_recovery_state(updated)

    def finish_gmail_recovery_page(
        self,
        account_id: str,
        mailbox_identity_key: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Retire a drained non-final page; return True when the final page is ready."""
        _require_mailbox_identity_key(mailbox_identity_key)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if not state.page_loaded or state.next_index != len(state.current_page_ids):
                raise GmailLabelStoreError("gmail_recovery_page_not_drained")
            if state.page_token is None:
                return True
            db.execute(
                """UPDATE gmail_recovery_state
                SET current_page_ids_json = X'5B5D', page_loaded = 0,
                    next_index = 0, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (stamp, account_id),
            )
        return False

    def record_gmail_recovery_backoff(
        self,
        account_id: str,
        mailbox_identity_key: str,
        *,
        failure_code: str,
        next_retry_at: str,
        degraded: bool = False,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        if failure_code not in {
            "gmail_recovery_provider_unavailable",
            "gmail_recovery_page_invalid",
        }:
            raise ValueError("gmail recovery failure code is invalid")
        _require_mailbox_identity_key(mailbox_identity_key)
        _validate_utc_timestamp(next_retry_at, field="next_retry_at")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            retry_count = min(31, state.consecutive_retry_count + 1)
            db.execute(
                """UPDATE gmail_recovery_state
                SET consecutive_retry_count = ?, state = ?, failure_code = ?,
                    next_retry_at = ?, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (
                    retry_count,
                    "degraded" if degraded else "backoff",
                    failure_code,
                    next_retry_at,
                    stamp,
                    account_id,
                ),
            )
            updated = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        assert updated is not None
        return _gmail_recovery_state(updated)

    def record_gmail_recovery_invalid_page_token(
        self,
        account_id: str,
        mailbox_identity_key: str,
        *,
        next_retry_at: str,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        _require_mailbox_identity_key(mailbox_identity_key)
        _validate_utc_timestamp(next_retry_at, field="next_retry_at")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if state.invalid_page_token_count == SQLITE_MAX_INTEGER:
                raise GmailLabelStoreError("gmail_recovery_counter_overflow")
            invalid_count = state.invalid_page_token_count + 1
            retry_count = min(31, state.consecutive_retry_count + 1)
            db.execute(
                """UPDATE gmail_recovery_state
                SET page_token = NULL, current_page_ids_json = X'5B5D',
                    page_loaded = 0, next_index = 0,
                    invalid_page_token_count = ?, consecutive_retry_count = ?,
                    state = ?, failure_code = 'gmail_recovery_page_token_invalid',
                    next_retry_at = ?, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (
                    invalid_count,
                    retry_count,
                    "degraded" if invalid_count >= 5 else "backoff",
                    next_retry_at,
                    stamp,
                    account_id,
                ),
            )
            updated = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        assert updated is not None
        return _gmail_recovery_state(updated)

    def clear_gmail_recovery_backoff(
        self,
        account_id: str,
        mailbox_identity_key: str,
        *,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        _require_mailbox_identity_key(mailbox_identity_key)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            db.execute(
                """UPDATE gmail_recovery_state
                SET state = 'collecting',
                    failure_code = NULL, next_retry_at = NULL, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (stamp, account_id),
            )
            updated = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        assert updated is not None
        return _gmail_recovery_state(updated)

    def restart_gmail_recovery_page(
        self,
        account_id: str,
        mailbox_identity_key: str,
        query_scope: str,
        *,
        now: datetime | None = None,
    ) -> GmailRecoveryState:
        """Drop the saved page so the next page is read under query_scope.

        A page token belongs to the query that produced it; when the folders in
        scope change mid-recovery (contract D-ops), the recovery restarts its paging
        under the new scope, keeping its window, and ids already captured are
        skipped as seen.
        """
        _require_mailbox_identity_key(mailbox_identity_key)
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_current_gmail_recovery(
                db, account_id=account_id, mailbox_identity_key=mailbox_identity_key
            )
            db.execute(
                """UPDATE gmail_recovery_state
                SET page_token = NULL, current_page_ids_json = X'5B5D',
                    page_loaded = 0, next_index = 0, query_scope = ?, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?""",
                (query_scope, stamp, account_id),
            )
            row = db.execute(
                "SELECT * FROM gmail_recovery_state WHERE provider='gmail' AND account_id=?",
                (account_id,),
            ).fetchone()
        return _gmail_recovery_state(row)

    def finish_gmail_recovery_candidate(
        self,
        account_id: str,
        mailbox_identity_key: str,
        provider_message_id: str,
        *,
        message: GmailRecoveryMessage | None = None,
        admission: AdmissionProvenance | None = None,
        metadata_label_ids: frozenset[str] | None = None,
        now: datetime | None = None,
        operation=None,
    ) -> bool:
        """Advance one terminal candidate, atomically inserting an admitted message."""
        _require_mailbox_identity_key(mailbox_identity_key)
        bounded_provider_message_id = _require_bounded_text(
            provider_message_id,
            maximum_bytes=MAX_GMAIL_LABEL_ID_BYTES,
            field="gmail provider message id",
        )
        if (message is None) != (admission is None) or (
            message is None and metadata_label_ids is not None
        ):
            raise ValueError("message, admission, and metadata labels are inconsistent")
        if message is not None and (
            not isinstance(metadata_label_ids, frozenset)
            or not all(isinstance(label_id, str) for label_id in metadata_label_ids)
            or not message.locations
        ):
            # D-scope: an admitted message names the folder (Inbox or Sent) it
            # was admitted from; _record_locations refuses any other folder.
            raise ValueError("admitted recovery metadata must name an admitted folder")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if (
                not state.page_loaded
                or state.next_index >= len(state.current_page_ids)
                or state.current_page_ids[state.next_index] != bounded_provider_message_id
            ):
                raise GmailLabelStoreError("gmail_recovery_candidate_mismatch")
            if state.terminal_candidate_count == SQLITE_MAX_INTEGER:
                raise GmailLabelStoreError("gmail_recovery_counter_overflow")
            inserted = False
            if message is not None and admission is not None:
                _validate_admission_provenance(
                    admission,
                    mailbox_identity_key=mailbox_identity_key,
                )
                if admission.kind == "gmail_user_label":
                    frozen_by_id = {
                        selector.selector_id: selector
                        for selector in state.selector_snapshot
                    }
                    current_rows = db.execute(
                        """SELECT selector_id, label_id
                        FROM gmail_label_selectors
                        WHERE provider = 'gmail' AND account_id = ?
                          AND mailbox_identity_key = ?
                        ORDER BY selector_id""",
                        (account_id, mailbox_identity_key),
                    ).fetchall()
                    matching_ids = [
                        str(row["selector_id"])
                        for row in current_rows
                        if str(row["selector_id"]) in frozen_by_id
                        and str(row["label_id"])
                        == frozen_by_id[str(row["selector_id"])].label_id
                        and str(row["label_id"]) in metadata_label_ids
                    ]
                    winning_id = min(matching_ids) if matching_ids else None
                    frozen = frozen_by_id.get(admission.selector_id)
                    if (
                        frozen is None
                        or winning_id != admission.selector_id
                        or frozen.display_name != admission.display_name
                    ):
                        raise GmailLabelStoreError("gmail_recovery_grant_revoked")
                else:
                    prefix = "sender:"
                    sender_address = (
                        admission.selector_id[len(prefix) :]
                        if admission.selector_id.startswith(prefix)
                        else ""
                    )
                    frozen_sender = next(
                        (
                            item
                            for item in state.sender_snapshot
                            if item[0] == sender_address
                        ),
                        None,
                    )
                    if frozen_sender is None or frozen_sender[1] != admission.display_name:
                        raise GmailLabelStoreError("gmail_recovery_grant_revoked")
                inserted = self._insert_message_in_transaction(
                    db,
                    message_id=message.message_id,
                    provider="gmail",
                    account_id=account_id,
                    provider_message_id=bounded_provider_message_id,
                    mailbox_identity_key=mailbox_identity_key,
                    thread_id=message.thread_id,
                    sender=message.sender,
                    sender_name=message.sender_name,
                    subject=message.subject,
                    received_at=message.received_at,
                    admission=admission,
                    discovered_at=stamp,
                    rfc_message_id=message.rfc_message_id,
                    reply_ids=message.reply_ids,
                    to=message.to,
                    cc=message.cc,
                    locations=message.locations,
                    scope_complete=message.scope_complete,
                    capture_timezone=message.capture_timezone,
                )
            changed = db.execute(
                """UPDATE gmail_recovery_state
                SET next_index = next_index + 1,
                    terminal_candidate_count = terminal_candidate_count + 1,
                    consecutive_retry_count = 0, state = 'collecting',
                    failure_code = NULL, next_retry_at = NULL, updated_at = ?
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ? AND next_index = ?
                  AND terminal_candidate_count = ?""",
                (
                    stamp,
                    account_id,
                    mailbox_identity_key,
                    state.next_index,
                    state.terminal_candidate_count,
                ),
            )
            if changed.rowcount != 1:
                raise GmailLabelStoreError("gmail_recovery_candidate_mismatch")
        return inserted

    def complete_gmail_recovery(
        self,
        account_id: str,
        mailbox_identity_key: str,
        *,
        now: datetime | None = None,
        operation=None,
    ) -> str:
        _require_mailbox_identity_key(mailbox_identity_key)
        with self.derived_connection(operation) as db:
            _row, state = self._require_current_gmail_recovery(
                db,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
            )
            if (
                not state.page_loaded
                or state.page_token is not None
                or state.next_index != len(state.current_page_ids)
            ):
                raise GmailLabelStoreError("gmail_recovery_page_not_drained")
            db.execute(
                """INSERT INTO mailbox_state(provider, account_id, cursor, last_success_at)
                VALUES ('gmail', ?, ?, ?)
                ON CONFLICT(provider, account_id) DO UPDATE SET
                  cursor=excluded.cursor, last_success_at=excluded.last_success_at""",
                (account_id, state.replacement_history_cursor, state.created_at),
            )
            deleted = db.execute(
                """DELETE FROM gmail_recovery_state
                WHERE provider = 'gmail' AND account_id = ?
                  AND mailbox_identity_key = ?""",
                (account_id, mailbox_identity_key),
            )
            if deleted.rowcount != 1:
                raise GmailLabelStoreError("not_found")
            reconcile_state.ReconcileState(self, ("gmail", account_id, mailbox_identity_key)).gap(
                now=now, db=db
            )
        return state.replacement_history_cursor

    @staticmethod
    def _automation_rule_detail(row: sqlite3.Row) -> AutomationRuleDetail:
        definition: dict[str, object] | None = None
        name: str | None = None
        invalid_reason: str | None = None
        try:
            if str(row["kind"]) != "definition":
                raise RuleValidationError("current rule version is not a definition")
            encoded = bytes(row["definition_json"])
            if hashlib.sha256(encoded).hexdigest() != str(row["definition_sha256"]):
                raise RuleValidationError("stored definition digest does not match")
            parsed = parse_stored_rule_definition(json.loads(encoded))
            if canonical_rule_definition(parsed) != encoded:
                raise RuleValidationError("stored definition is not canonical")
            definition = parsed.model_dump(mode="json", exclude_defaults=False)
            name = parsed.name
        except (
            AttributeError,
            json.JSONDecodeError,
            TypeError,
            UnicodeDecodeError,
            UnicodeEncodeError,
            RuleValidationError,
        ) as exc:
            invalid_reason = str(exc)[:128] or "stored definition is invalid"
        summary = AutomationRuleSummary(
            rule_id=str(row["rule_id"]),
            version=int(row["current_version"]),
            enabled=bool(row["enabled"]),
            system=bool(row["system"]),
            valid=invalid_reason is None,
            name=name,
            invalid_reason=invalid_reason,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
        snapshot = row["selection_json"]
        return AutomationRuleDetail(
            summary=summary,
            definition=definition,
            selection=decode_selection(snapshot).public_dict() if snapshot is not None else None,
        )

    @staticmethod
    def _next_automation_rules_revision(db: sqlite3.Connection) -> int:
        row = db.execute("SELECT revision FROM automation_rule_set WHERE id = 1").fetchone()
        if row is None:
            raise RuntimeError("automation rule-set authority is missing")
        current = int(row["revision"])
        changed = db.execute(
            "UPDATE automation_rule_set SET revision = ? WHERE id = 1 AND revision = ?",
            (current + 1, current),
        )
        if changed.rowcount != 1:
            raise RuntimeError("automation rule-set revision lost its transaction race")
        return current + 1

    @staticmethod
    def _automation_rule_scope_identity(
        db: sqlite3.Connection,
        definition: RuleDefinition | LeadBodyRule,
        expected_account_identity: str | None,
    ) -> str | None:
        scope = definition if isinstance(definition, LeadBodyRule) else definition.scope
        if scope.account_id is None:
            if expected_account_identity is not None:
                raise ValueError("mailbox identity is only valid for account-scoped rules")
            return None
        if expected_account_identity is None:
            raise MailboxIdentityChanged("account-scoped rule requires a mailbox identity")
        row = db.execute(
            """SELECT mailbox_identity_key FROM mail_accounts
            WHERE provider = ? AND account_id = ?""",
            (scope.provider, scope.account_id),
        ).fetchone()
        if row is None or row["mailbox_identity_key"] != expected_account_identity:
            raise MailboxIdentityChanged("mailbox identity changed")
        return expected_account_identity

    def automation_rules_snapshot(self) -> tuple[int, list[AutomationRuleSummary]]:
        with self.connection() as db:
            db.execute("BEGIN")
            revision = db.execute(
                "SELECT revision FROM automation_rule_set WHERE id = 1"
            ).fetchone()
            rows = db.execute(
                """SELECT r.*,
                    (SELECT selection_json FROM automation_rule_selections AS s
                     WHERE s.rule_id = v.rule_id AND s.version = v.version) AS selection_json,
                    v.kind, v.definition_json, v.definition_sha256,
                    v.scope_mailbox_identity_key, v.global_revision
                FROM automation_rules AS r
                JOIN automation_rule_versions AS v
                  ON v.rule_id = r.rule_id AND v.version = r.current_version
                WHERE r.deleted = 0
                ORDER BY r.created_at, r.rule_id"""
            ).fetchall()
        if revision is None:
            raise RuntimeError("automation rule-set authority is missing")
        return int(revision["revision"]), [
            self._automation_rule_detail(row).summary for row in rows
        ]

    def require_automation_rule_create_capacity(self) -> None:
        """Reject a full live rule set without mutating mailbox or rule state."""
        with self.connection() as db:
            count = db.execute(
                "SELECT COUNT(*) AS count FROM automation_rules WHERE deleted = 0"
            ).fetchone()
        if count is None or int(count["count"]) >= MAX_AUTOMATION_RULES:
            raise AutomationRuleLimitExceeded("automation rule limit exceeded")

    def automation_rule(self, rule_id: str) -> AutomationRuleDetail:
        with self.connection() as db:
            row = db.execute(
                """SELECT r.*,
                    (SELECT selection_json FROM automation_rule_selections AS s
                     WHERE s.rule_id = v.rule_id AND s.version = v.version) AS selection_json,
                    v.kind, v.definition_json, v.definition_sha256,
                    v.scope_mailbox_identity_key, v.global_revision
                FROM automation_rules AS r
                JOIN automation_rule_versions AS v
                  ON v.rule_id = r.rule_id AND v.version = r.current_version
                WHERE r.rule_id = ? AND r.deleted = 0""",
                (rule_id,),
            ).fetchone()
        if row is None:
            raise AutomationRuleNotFound(rule_id)
        return self._automation_rule_detail(row)

    def put_automation_rule(
        self,
        definition: object,
        *,
        rule_id: str | None = None,
        expected_version: int | None = None,
        expected_account_identity: str | None = None,
        selection: connect.DiscoveredCapability | None = None,
        now: datetime | None = None,
    ) -> AutomationRuleDetail:
        if isinstance(definition, LeadBodyRule):
            parsed = LeadBodyRule.model_validate(definition)
            if selection is not None:
                raise RuleValidationError("lead capture uses its pinned receiver route")
            expected_account_identity = parsed.mailbox_identity_key
        else:
            parsed = parse_rule_definition(
                definition.model_dump(mode="python", exclude_defaults=False)
                if isinstance(definition, RuleDefinition)
                else definition
            )
        encoded = canonical_rule_definition(parsed)
        digest = hashlib.sha256(encoded).hexdigest()
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        identity = rule_id or str(uuid.uuid4())
        if not _valid_uuid_v4(identity):
            raise ValueError("automation rule id must be a lower-case UUIDv4")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?", (identity,)
            ).fetchone()
            scope_identity = self._automation_rule_scope_identity(
                db, parsed, expected_account_identity
            )
            if existing is None:
                if expected_version is not None:
                    raise AutomationRuleNotFound(identity)
                count = db.execute(
                    "SELECT COUNT(*) AS count FROM automation_rules WHERE deleted = 0"
                ).fetchone()
                if count is None or int(count["count"]) >= MAX_AUTOMATION_RULES:
                    raise AutomationRuleLimitExceeded("automation rule limit exceeded")
                version = 1
                version_enabled = 1
                global_revision = self._next_automation_rules_revision(db)
                db.execute(
                    """INSERT INTO automation_rules(
                        rule_id, current_version, enabled, system, deleted,
                        created_at, updated_at
                    ) VALUES (?, 1, 1, 0, 0, ?, ?)""",
                    (identity, stamp, stamp),
                )
            else:
                if bool(existing["deleted"]):
                    raise AutomationRuleNotFound(identity)
                current_version = int(existing["current_version"])
                if expected_version is None or expected_version != current_version:
                    raise AutomationRuleStale("automation rule version is stale")
                if bool(existing["system"]):
                    raise AutomationRuleSystemProtected("system automation rule is protected")
                version = current_version + 1
                version_enabled = int(existing["enabled"])
                global_revision = self._next_automation_rules_revision(db)
                changed = db.execute(
                    """UPDATE automation_rules
                    SET current_version = ?, updated_at = ?
                    WHERE rule_id = ? AND current_version = ? AND deleted = 0""",
                    (version, stamp, identity, current_version),
                )
                if changed.rowcount != 1:
                    raise AutomationRuleStale("automation rule version is stale")
            db.execute(
                """INSERT INTO automation_rule_versions(
                    rule_id, version, kind, definition_json, definition_sha256,
                    enabled, scope_mailbox_identity_key, global_revision, accepted_at
                ) VALUES (?, ?, 'definition', ?, ?, ?, ?, ?, ?)""",
                (
                    identity,
                    version,
                    encoded,
                    digest,
                    version_enabled,
                    scope_identity,
                    global_revision,
                    stamp,
                ),
            )
            if selection is not None:
                connect.validate_capability_parameters(selection, dict(parsed.action.parameters))
                db.execute(
                    "INSERT INTO automation_rule_selections VALUES (?, ?, ?)",
                    (identity, version, encode_selection(selection)),
                )
        return self.automation_rule(identity)

    def set_automation_rule_enabled(
        self,
        rule_id: str,
        expected_version: int,
        enabled: bool,
        *,
        now: datetime | None = None,
    ) -> AutomationRuleDetail:
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT r.*,
                    (SELECT selection_json FROM automation_rule_selections AS s
                     WHERE s.rule_id = v.rule_id AND s.version = v.version) AS selection_json,
                    v.kind, v.definition_json, v.definition_sha256,
                    v.scope_mailbox_identity_key
                FROM automation_rules AS r
                JOIN automation_rule_versions AS v
                  ON v.rule_id = r.rule_id AND v.version = r.current_version
                WHERE r.rule_id = ?""",
                (rule_id,),
            ).fetchone()
            if row is None or bool(row["deleted"]):
                raise AutomationRuleNotFound(rule_id)
            current_version = int(row["current_version"])
            if expected_version != current_version:
                raise AutomationRuleStale("automation rule version is stale")
            if bool(row["system"]):
                raise AutomationRuleSystemProtected("system automation rule is protected")
            if str(row["kind"]) != "definition":
                raise RuntimeError("live automation rule is not a definition")
            encoded = bytes(row["definition_json"])
            if hashlib.sha256(encoded).hexdigest() != str(row["definition_sha256"]):
                raise RuleValidationError("stored definition digest does not match")
            definition = parse_stored_rule_definition(json.loads(encoded))
            if canonical_rule_definition(definition) != encoded:
                raise RuleValidationError("stored definition is not canonical")
            scope_identity = (
                str(row["scope_mailbox_identity_key"])
                if row["scope_mailbox_identity_key"] is not None
                else None
            )
            if bool(row["enabled"]) == enabled:
                return self._automation_rule_detail(row)
            version = current_version + 1
            global_revision = self._next_automation_rules_revision(db)
            changed = db.execute(
                """UPDATE automation_rules SET current_version = ?, enabled = ?, updated_at = ?
                WHERE rule_id = ? AND current_version = ? AND deleted = 0""",
                (version, int(enabled), stamp, rule_id, current_version),
            )
            if changed.rowcount != 1:
                raise AutomationRuleStale("automation rule version is stale")
            db.execute(
                """INSERT INTO automation_rule_versions(
                    rule_id, version, kind, definition_json, definition_sha256,
                    enabled, scope_mailbox_identity_key, global_revision, accepted_at
                ) VALUES (?, ?, 'definition', ?, ?, ?, ?, ?, ?)""",
                (
                    rule_id,
                    version,
                    encoded,
                    str(row["definition_sha256"]),
                    int(enabled),
                    scope_identity,
                    global_revision,
                    stamp,
                ),
            )
            db.execute(
                """INSERT INTO automation_rule_selections(rule_id, version, selection_json)
                SELECT rule_id, ?, selection_json FROM automation_rule_selections
                WHERE rule_id = ? AND version = ?""",
                (version, rule_id, current_version),
            )
        return self.automation_rule(rule_id)

    def delete_automation_rule(
        self,
        rule_id: str,
        expected_version: int,
        *,
        now: datetime | None = None,
    ) -> int:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM automation_rules WHERE rule_id = ?", (rule_id,)
            ).fetchone()
            if row is None or bool(row["deleted"]):
                raise AutomationRuleNotFound(rule_id)
            current_version = int(row["current_version"])
            if expected_version != current_version:
                raise AutomationRuleStale("automation rule version is stale")
            if bool(row["system"]):
                raise AutomationRuleSystemProtected("system automation rule is protected")
            version = current_version + 1
            global_revision = self._next_automation_rules_revision(db)
            changed = db.execute(
                """UPDATE automation_rules
                SET current_version = ?, enabled = 0, deleted = 1, updated_at = ?
                WHERE rule_id = ? AND current_version = ? AND deleted = 0""",
                (version, stamp, rule_id, current_version),
            )
            if changed.rowcount != 1:
                raise AutomationRuleStale("automation rule version is stale")
            db.execute(
                """INSERT INTO automation_rule_versions(
                    rule_id, version, kind, definition_json, definition_sha256,
                    enabled, scope_mailbox_identity_key, global_revision, accepted_at
                ) VALUES (?, ?, 'deleted', NULL, NULL, 0, NULL, ?, ?)""",
                (rule_id, version, global_revision, stamp),
            )
        return version

    @staticmethod
    def _current_match_rules(db: sqlite3.Connection) -> list[MatchRule]:
        rows = db.execute(
            """SELECT r.rule_id, r.current_version, r.created_at,
                v.definition_json, v.definition_sha256, v.scope_mailbox_identity_key
            FROM automation_rules AS r
            JOIN automation_rule_versions AS v
              ON v.rule_id = r.rule_id AND v.version = r.current_version
            WHERE r.deleted = 0 AND r.enabled = 1 AND v.kind = 'definition'
            ORDER BY r.created_at, r.rule_id"""
        ).fetchall()
        rules: list[MatchRule] = []
        for row in rows:
            try:
                encoded = bytes(row["definition_json"])
                if hashlib.sha256(encoded).hexdigest() != str(row["definition_sha256"]):
                    continue
                definition = parse_rule_definition(json.loads(encoded))
                if canonical_rule_definition(definition) != encoded:
                    continue
            except (
                json.JSONDecodeError,
                TypeError,
                UnicodeDecodeError,
                UnicodeEncodeError,
                RuleValidationError,
            ):
                continue
            rules.append(
                MatchRule(
                    rule_id=str(row["rule_id"]),
                    version=int(row["current_version"]),
                    scope_mailbox_identity_key=(
                        str(row["scope_mailbox_identity_key"])
                        if row["scope_mailbox_identity_key"] is not None
                        else None
                    ),
                    definition=definition,
                )
            )
        return rules

    def automation_fires_for_message(self, message_id: str) -> list[AutomationFire]:
        with self.connection() as db:
            rows = db.execute(
                _FIRE_SELECT + " WHERE f.message_id = ? ORDER BY f.created_at, f.fire_id",
                (message_id,),
            ).fetchall()
        return [_automation_fire(row) for row in rows]

    def automation_fire_attempts(self, fire_id: str) -> list[AutomationFireAttempt]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT * FROM automation_fire_attempts
                WHERE fire_id = ? ORDER BY attempt_no""",
                (fire_id,),
            ).fetchall()
        return [AutomationFireAttempt(**dict(row)) for row in rows]

    def automation_fire(self, fire_id: str) -> AutomationFire | None:
        with self.connection() as db:
            row = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
        if row is None:
            return None
        return _automation_fire(row)

    def automation_fires_in_states(
        self,
        states: Sequence[str],
        *,
        limit: int = CONNECT_QUEUE_MAX_JOBS,
        include_lead_body: bool = False,
    ) -> tuple[AutomationFire, ...]:
        normalized = tuple(states)
        if (
            not normalized
            or any(state not in AUTOMATION_FIRE_STATES for state in normalized)
            or isinstance(limit, bool)
            or not 1 <= limit <= CONNECT_QUEUE_MAX_JOBS
        ):
            raise ValueError("Automation fire query boundary is invalid")
        placeholders = ",".join("?" for _ in normalized)
        with self.connection() as db:
            rows = db.execute(
                f"""{_FIRE_SELECT}
                WHERE f.state IN ({placeholders})
                  AND (lead.fire_id IS NULL OR ?)
                ORDER BY f.updated_at, f.fire_id LIMIT ?""",
                (*normalized, include_lead_body, limit),
            ).fetchall()
        return tuple(_automation_fire(row) for row in rows)

    def admit_lead_body(
        self,
        *,
        message_id: str,
        rule_id: str,
        rule_version: int,
        target: LeadCaptureTarget,
        now: datetime | None = None,
    ) -> str:
        """Admit one already-selected message into the existing fire and attempt queue."""
        timestamp = now or datetime.now(UTC)
        stamp = timestamp.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rule, physical_message_id = _current_lead_body_source(
                db, message_id, rule_id, rule_version
            )
            if rule.route_digest != target.route_digest:
                raise LeadCaptureUnavailable("lead receiver route changed")
            existing = db.execute(
                """SELECT f.fire_id, lead.intent_json FROM automation_fires AS f
                JOIN lead_capture_intents AS lead ON lead.fire_id = f.fire_id
                WHERE f.message_id = ? AND f.rule_id = ? AND f.rule_version = ?""",
                (message_id, rule_id, rule_version),
            ).fetchone()
            if existing is not None:
                intent = LeadCaptureIntent.model_validate_json(existing["intent_json"])
                if (intent.rule, intent.target, intent.physical_message_id) != (
                    rule, target, physical_message_id
                ):
                    raise LeadCaptureUnavailable("lead prepare identity changed")
                return str(existing["fire_id"])
            intent = LeadCaptureIntent(
                target=target,
                handoff_id=uuid.uuid4(),
                control_id=uuid.uuid4(),
                job_id=uuid.uuid4(),
                receiver_event_id=uuid.uuid4(),
                watcher_event_id=_message_suppression_key(
                    rule.provider, rule.account_id, physical_message_id, rule.mailbox_identity_key
                ),
                rule_id=uuid.UUID(rule_id),
                rule_version=rule_version,
                physical_message_id=physical_message_id,
                rule=rule,
                created_at=timestamp,
            )
            fire_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO lead_capture_intents (fire_id, intent_json) VALUES (?, ?)",
                (fire_id, intent.model_dump_json().encode()),
            )
            _insert_automation_fire(
                db,
                fire_id=fire_id,
                request_id=str(intent.job_id),
                event_id=intent.watcher_event_id,
                rule_id=rule_id,
                rule_version=rule_version,
                message_id=message_id,
                part_id="body",
                provider=rule.provider,
                account_id=rule.account_id,
                mailbox_identity_key=rule.mailbox_identity_key,
                stamp=stamp,
            )
            return fire_id

    def lead_capture_intent(self, fire_id: str) -> tuple[LeadCaptureIntent, bool] | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT intent_json, capture_started_at
                FROM lead_capture_intents WHERE fire_id = ?""",
                (fire_id,),
            ).fetchone()
        if row is None:
            return None
        return (
            LeadCaptureIntent.model_validate_json(row["intent_json"]),
            row["capture_started_at"] is not None,
        )

    def require_lead_capture_source(self, fire: AutomationFire, intent: LeadCaptureIntent) -> None:
        with self.connection() as db:
            db.execute("BEGIN")
            self._require_lead_capture_source(db, fire, intent)

    @staticmethod
    def _require_lead_capture_source(
        db: sqlite3.Connection, fire: AutomationFire, intent: LeadCaptureIntent
    ) -> None:
        current = db.execute(
            """SELECT f.state, f.state_version, f.event_id, f.message_id, f.part_id,
                      f.rule_id, f.rule_version, a.dispatch_request_id,
                      l.intent_json, l.capture_started_at
            FROM automation_fires AS f
            JOIN automation_fire_attempts AS a
                ON a.fire_id = f.fire_id AND a.attempt_no = f.current_attempt_no
            JOIN lead_capture_intents AS l ON l.fire_id = f.fire_id
            WHERE f.fire_id = ?""",
            (fire.fire_id,),
        ).fetchone()
        if (
            current is None
            or current["state"] != "pending_dispatch"
            or current["state_version"] != fire.state_version
            or current["capture_started_at"] is not None
            or (current["message_id"], current["part_id"]) != (fire.message_id, "body")
            or (current["rule_id"], current["rule_version"])
            != (str(intent.rule_id), intent.rule_version)
            or current["event_id"] != intent.watcher_event_id
            or current["dispatch_request_id"] != str(intent.job_id)
            or LeadCaptureIntent.model_validate_json(current["intent_json"]) != intent
        ):
            raise LeadCaptureUnavailable("lead capture is no longer pending")
        rule, physical_message_id = _current_lead_body_source(
            db, fire.message_id, fire.rule_id, fire.rule_version
        )
        if (rule, physical_message_id) != (intent.rule, intent.physical_message_id):
            raise LeadCaptureUnavailable("lead capture source changed")

    def begin_lead_capture(
        self,
        fire: AutomationFire,
        reservation: LeadReservation,
        *,
        current_time: Callable[[], datetime],
    ) -> None:
        """Commit the reservation and single capture start before returning to dispatch."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_lead_capture_source(db, fire, reservation.intent)
            now = current_time()
            if reservation.expires_at <= now:
                raise LeadCaptureUnavailable("lead capture reservation expired")
            changed = db.execute(
                """UPDATE lead_capture_intents
                SET fence_generation = ?, reservation_expires_at = ?, capture_started_at = ?
                WHERE fire_id = ?""",
                (reservation.fence_generation, reservation.expires_at.isoformat(),
                 now.isoformat(), fire.fire_id),
            )
            if changed.rowcount != 1:
                raise LeadCaptureUnavailable("lead capture start could not be recorded")

    def record_lead_upload(self, fire_id: str, reference: LeadUploadReference) -> None:
        """Freeze the upload identity after capture start and before transport."""
        reference = LeadUploadReference.model_validate(reference)
        encoded = reference.model_dump_json().encode()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO lead_delivery_uploads (fire_id, reference_json)
                SELECT fire_id, ? FROM lead_capture_intents
                WHERE fire_id = ? AND fence_generation = ?
                  AND json_extract(CAST(intent_json AS TEXT), '$.handoff_id') = ?
                  AND NOT EXISTS (SELECT 1 FROM lead_recovery_operations AS recovery
                                  WHERE recovery.fire_id = lead_capture_intents.fire_id)
                ON CONFLICT (fire_id) DO NOTHING""",
                (encoded, fire_id, reference.fence_generation, str(reference.handoff_id)),
            )
            row = db.execute(
                "SELECT reference_json FROM lead_delivery_uploads WHERE fire_id = ?", (fire_id,)
            ).fetchone()
            if row is None or row["reference_json"] != encoded:
                raise LeadCaptureUnavailable("lead upload does not match the committed capture")

    def lead_delivery(self, fire_id: str) -> tuple[LeadUploadReference, str | None] | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT reference_json, lead_id FROM lead_delivery_uploads WHERE fire_id = ?",
                (fire_id,),
            ).fetchone()
        if row is None:
            return None
        return LeadUploadReference.model_validate_json(row["reference_json"]), row["lead_id"]

    def lead_recovery(self, fire: AutomationFire) -> LeadRecovery | None:
        """Freeze control IDs before the first status lookup, including on older captures."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT intent_json, fence_generation, reservation_expires_at,
                          reference_json, operations_json
                FROM automation_fires AS f
                JOIN lead_capture_intents USING (fire_id)
                LEFT JOIN lead_delivery_uploads USING (fire_id)
                LEFT JOIN lead_recovery_operations USING (fire_id)
                WHERE f.fire_id = ? AND f.state = 'pending_dispatch' AND f.state_version = ?
                  AND capture_started_at IS NOT NULL""",
                (fire.fire_id, fire.state_version),
            ).fetchone()
            if row is None:
                return None
            intent = LeadCaptureIntent.model_validate_json(row["intent_json"])
            reservation = LeadReservation(
                intent,
                row["fence_generation"],
                datetime.fromisoformat(row["reservation_expires_at"]),
            )
            upload = None
            if row["reference_json"] is not None:
                upload = LeadUploadReference.model_validate_json(row["reference_json"])
            if row["operations_json"] is None:
                operations = LeadRecoveryOperations(
                    settle_job=uuid.uuid4(),
                    settle_control=uuid.uuid4(),
                    resume_job=uuid.uuid4(),
                    resume_control=uuid.uuid4(),
                )
                db.execute(
                    "INSERT INTO lead_recovery_operations (fire_id, operations_json) VALUES (?, ?)",
                    (fire.fire_id, operations.model_dump_json().encode()),
                )
            else:
                operations = LeadRecoveryOperations.model_validate_json(row["operations_json"])
            return LeadRecovery(reservation, upload, operations)

    def complete_lead_delivery(self, fire_id: str, receipt: LeadDeliveryReceipt) -> None:
        """Bind the acknowledgement and finish the original fire in one transaction."""
        receipt = LeadDeliveryReceipt.model_validate(receipt)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT intent_json, reference_json, lead_id
                FROM lead_capture_intents JOIN lead_delivery_uploads USING (fire_id)
                WHERE fire_id = ?""",
                (fire_id,),
            ).fetchone()
            if row is None:
                raise LeadCaptureUnavailable("lead completion has no committed upload")
            intent = LeadCaptureIntent.model_validate_json(row["intent_json"])
            upload = LeadUploadReference.model_validate_json(row["reference_json"])
            if (
                receipt.job_id != upload.job_id
                or receipt.organization_id != intent.target.organization_id
                or receipt.event_id != intent.receiver_event_id
                or receipt.payload_digest != upload.payload_digest
            ):
                raise LeadCaptureUnavailable("lead completion does not match the pending upload")
            lead_id = str(receipt.lead_id)
            if row["lead_id"] is not None:
                if row["lead_id"] != lead_id:
                    raise LeadCaptureUnavailable("lead completion conflicts with prior receipt")
                return
            changed = db.execute(
                """UPDATE automation_fires
                SET state = 'completed', state_version = state_version + 1,
                    reason = 'lead_received', pending_since = NULL, updated_at = ?
                WHERE fire_id = ? AND state = 'pending_dispatch'""",
                (datetime.now(UTC).isoformat(), fire_id),
            )
            if changed.rowcount != 1:
                raise LeadCaptureUnavailable("lead fire is no longer pending")
            db.execute(
                "UPDATE lead_delivery_uploads SET lead_id = ? WHERE fire_id = ?",
                (lead_id, fire_id),
            )

    def automation_rule_selection(
        self, rule_id: str, version: int
    ) -> connect.DiscoveredCapability | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT selection_json FROM automation_rule_selections "
                "WHERE rule_id = ? AND version = ?",
                (rule_id, version),
            ).fetchone()
        return decode_selection(row["selection_json"]) if row is not None else None

    def automation_fire_definition(self, fire: AutomationFire) -> RuleDefinition:
        with self.connection() as db:
            row = db.execute(
                """SELECT definition_json, definition_sha256
                FROM automation_rule_versions
                WHERE rule_id = ? AND version = ? AND kind = 'definition'""",
                (fire.rule_id, fire.rule_version),
            ).fetchone()
        if row is None:
            raise RuntimeError("Automation fire rule definition is unavailable")
        encoded = bytes(row["definition_json"])
        if hashlib.sha256(encoded).hexdigest() != str(row["definition_sha256"]):
            raise RuntimeError("Automation fire rule definition failed integrity validation")
        try:
            definition = parse_rule_definition(json.loads(encoded))
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError, RuleValidationError) as exc:
            raise RuntimeError("Automation fire rule definition is invalid") from exc
        if canonical_rule_definition(definition) != encoded:
            raise RuntimeError("Automation fire rule definition is noncanonical")
        return definition

    def touch_automation_fire(
        self,
        *,
        fire_id: str,
        expected_state: str,
        expected_version: int,
        now: datetime | None = None,
    ) -> bool:
        if expected_state not in AUTOMATION_FIRE_STATES:
            raise ValueError("Automation fire state is invalid")
        if type(expected_version) is not int or not 1 <= expected_version <= 2**63 - 1:
            raise ValueError("Automation fire version is invalid")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            changed = db.execute(
                """UPDATE automation_fires SET updated_at = ?
                WHERE fire_id = ? AND state = ? AND state_version = ?""",
                (stamp, fire_id, expected_state, expected_version),
            )
        return changed.rowcount == 1

    @staticmethod
    def automation_pending_seconds(fire: AutomationFire, *, now: datetime | None = None) -> int:
        seconds = fire.authorized_pending_seconds
        if fire.state != "pending_dispatch" or fire.pending_since is None:
            return seconds
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        started_at = datetime.fromisoformat(fire.pending_since)
        if started_at.tzinfo is None:
            raise RuntimeError("Automation pending time is missing its timezone")
        return seconds + max(0, int((observed_at - started_at.astimezone(UTC)).total_seconds()))

    def transition_automation_fire(
        self,
        *,
        fire_id: str,
        expected_state: str,
        expected_version: int,
        next_state: str,
        reason: str | None = None,
        job_id: str | None = None,
        prepared_identity: dict[str, object] | None = None,
        confirmed: bool | None = None,
        now: datetime | None = None,
    ) -> AutomationFire:
        if (expected_state, next_state) not in AUTOMATION_FIRE_TRANSITIONS:
            raise ValueError(
                f"Invalid automation fire transition: {expected_state} -> {next_state}"
            )
        if isinstance(expected_version, bool) or expected_version < 1:
            raise ValueError("Automation fire version is invalid")
        if reason is not None and (not reason or not within_utf8_bytes(reason, 128)):
            raise ValueError("Automation fire reason is invalid")
        if job_id is not None and not _valid_uuid_v4(job_id):
            raise ValueError("Automation fire job identity is invalid")
        prepared_json: bytes | None = None
        prepared_sha256: str | None = None
        if prepared_identity is not None:
            prepared_json = json.dumps(
                prepared_identity,
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
            if not 2 <= len(prepared_json) <= MAX_AUTOMATION_PREPARED_IDENTITY_BYTES:
                raise ValueError("Automation prepared identity is invalid")
            prepared_sha256 = hashlib.sha256(prepared_json).hexdigest()
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
            if row is None:
                raise KeyError(fire_id)
            current = _automation_fire(row)
            if current.state != expected_state or current.state_version != expected_version:
                raise RuntimeError("Automation fire transition lost its expected-state race")
            accumulated = (
                current.authorized_pending_seconds
                if current.state == "pending_dispatch" and next_state == "entitlement_paused"
                else self.automation_pending_seconds(current, now=observed_at)
            )
            next_job_id = job_id if job_id is not None else current.job_id
            next_prepared_json = (
                prepared_json if prepared_json is not None else current.prepared_identity_json
            )
            next_prepared_sha256 = (
                prepared_sha256 if prepared_sha256 is not None else current.prepared_identity_sha256
            )
            next_confirmed = current.confirmed if confirmed is None else confirmed
            if next_state == "submitted" and next_job_id is None:
                raise ValueError("Submitted automation fire requires a Connect job")
            if next_state == "awaiting_confirmation" and next_prepared_json is None:
                raise ValueError("Confirmation requires a prepared invocation identity")
            if next_state == "entitlement_paused" and next_job_id is not None:
                dispatch = db.execute(
                    "SELECT 1 FROM connect_job_dispatch WHERE job_id = ?",
                    (next_job_id,),
                ).fetchone()
                if dispatch is None:
                    raise RuntimeError("Automation entitlement pause lost its Connect job")
                if _connect_job_requires_automation_entitlement(db, next_job_id):
                    db.execute(
                        """UPDATE connect_job_dispatch
                        SET automation_paused_at = COALESCE(automation_paused_at, ?)
                        WHERE job_id = ?""",
                        (stamp, next_job_id),
                    )
            if next_state == "submitted":
                assert next_job_id is not None
                _resume_automation_dispatch(
                    db,
                    job_id=next_job_id,
                    observed_at=observed_at,
                    stamp=stamp,
                )
                attempt = db.execute(
                    """UPDATE automation_fire_attempts SET job_id = ?
                    WHERE fire_id = ? AND attempt_no = ? AND job_id IS NULL""",
                    (next_job_id, fire_id, current.current_attempt_no),
                )
                if attempt.rowcount != 1:
                    bound = db.execute(
                        """SELECT job_id FROM automation_fire_attempts
                        WHERE fire_id = ? AND attempt_no = ?""",
                        (fire_id, current.current_attempt_no),
                    ).fetchone()
                    if bound is None or bound["job_id"] != next_job_id:
                        raise RuntimeError("Automation fire attempt job binding conflicted")
            cursor = db.execute(
                """UPDATE automation_fires SET
                    state = ?, state_version = state_version + 1, reason = ?, job_id = ?,
                    prepared_identity_sha256 = ?, prepared_identity_json = ?, confirmed = ?,
                    pending_since = ?, authorized_pending_seconds = ?, updated_at = ?
                WHERE fire_id = ? AND state = ? AND state_version = ?""",
                (
                    next_state,
                    reason,
                    next_job_id,
                    next_prepared_sha256,
                    next_prepared_json,
                    int(next_confirmed),
                    stamp if next_state == "pending_dispatch" else None,
                    accumulated,
                    stamp,
                    fire_id,
                    expected_state,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Automation fire transition lost its expected-state race")
            if next_state in {"completed", "failed"} and next_job_id is not None:
                db.execute(
                    """DELETE FROM connect_attachment_jobs
                    WHERE job_id = ? AND status IN ('completed', 'failed')
                      AND job_id IN (
                        SELECT job_id FROM connect_job_dispatch WHERE source_available = 0
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM automation_fires
                        WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')
                      )""",
                    (next_job_id, next_job_id),
                )
            updated = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
        if updated is None:
            raise RuntimeError("Automation fire disappeared after transition")
        return _automation_fire(updated)

    def decide_automation_fire(
        self,
        *,
        fire_id: str,
        expected_version: int,
        prepared_identity_sha256: str,
        confirmed: bool,
        now: datetime | None = None,
    ) -> AutomationFire:
        if len(prepared_identity_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in prepared_identity_sha256
        ):
            raise ValueError("Automation confirmation identity is invalid")
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
            if row is None:
                raise KeyError(fire_id)
            current = _automation_fire(row)
            if (
                current.state != "awaiting_confirmation"
                or current.state_version != expected_version
                or current.prepared_identity_sha256 != prepared_identity_sha256
            ):
                raise RuntimeError("Automation confirmation lost its expected-state race")
            next_state = "pending_dispatch" if confirmed else "declined"
            if confirmed:
                db.execute(
                    """INSERT INTO automation_fire_confirmations(
                        fire_id, prepared_identity_sha256, confirmed_at
                    ) VALUES (?, ?, ?)""",
                    (fire_id, prepared_identity_sha256, stamp),
                )
            cursor = db.execute(
                """UPDATE automation_fires SET state = ?, state_version = state_version + 1,
                    reason = ?, confirmed = ?, pending_since = ?, updated_at = ?
                WHERE fire_id = ? AND state = 'awaiting_confirmation' AND state_version = ?""",
                (
                    next_state,
                    None if confirmed else "declined_by_user",
                    int(confirmed),
                    stamp if confirmed else None,
                    stamp,
                    fire_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Automation confirmation lost its expected-state race")
            updated = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
        if updated is None:
            raise RuntimeError("Automation fire disappeared after confirmation")
        return _automation_fire(updated)

    def automation_confirmation_matches(self, fire: AutomationFire) -> bool:
        if fire.prepared_identity_sha256 is None or not fire.confirmed:
            return False
        with self.connection() as db:
            row = db.execute(
                """SELECT 1 FROM automation_fire_confirmations
                WHERE fire_id = ? AND prepared_identity_sha256 = ?""",
                (fire.fire_id, fire.prepared_identity_sha256),
            ).fetchone()
        return row is not None

    def automation_fires_linked_to_job(self, job_id: str) -> tuple[AutomationFire, ...]:
        with self.connection() as db:
            rows = db.execute(
                f"""{_FIRE_SELECT}
                WHERE f.job_id = ? AND f.state IN ('submitted', 'entitlement_paused')
                ORDER BY f.created_at, f.fire_id""",
                (job_id,),
            ).fetchall()
        return tuple(_automation_fire(row) for row in rows)

    def pause_interactive_job_automation_fires(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> int:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute(
                """SELECT dispatch.interactive_authorized_at
                FROM connect_attachment_jobs AS job
                JOIN connect_job_dispatch AS dispatch ON dispatch.job_id = job.job_id
                WHERE job.job_id = ?
                  AND job.status IN ('requested', 'accepted', 'processing')""",
                (job_id,),
            ).fetchone()
            if job is None:
                raise RuntimeError("Only active Connect jobs can pause joined automation fires")
            automation_origin = db.execute(
                """SELECT 1 FROM automation_fire_attempts
                WHERE dispatch_request_id = ? LIMIT 1""",
                (job_id,),
            ).fetchone()
            if automation_origin is not None and job["interactive_authorized_at"] is None:
                raise RuntimeError(
                    "Automation-origin jobs require durable interactive authority"
                )
            return _pause_linked_automation_fires(db, job_id=job_id, stamp=stamp)

    def authorize_connect_job_interactively(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> ConnectJob:
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT job.* FROM connect_attachment_jobs AS job
                JOIN connect_job_dispatch AS dispatch ON dispatch.job_id = job.job_id
                WHERE job.job_id = ? AND job.protocol_version = 2""",
                (job_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Only persisted Connect v2 jobs can be authorized interactively")
            current = self._connect_job(row)
            if current.status in {"completed", "failed"}:
                return current
            if current.status not in {"requested", "accepted", "processing"}:
                raise RuntimeError("Only active Connect v2 jobs can be authorized interactively")
            authorized = db.execute(
                """UPDATE connect_job_dispatch
                SET interactive_authorized_at = COALESCE(interactive_authorized_at, ?)
                WHERE job_id = ?""",
                (stamp, job_id),
            )
            if authorized.rowcount != 1:
                raise RuntimeError("Only active Connect v2 jobs can be authorized interactively")
            _resume_automation_dispatch(
                db,
                job_id=job_id,
                observed_at=observed_at,
                stamp=stamp,
            )
            updated = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if updated is None:
                raise RuntimeError("Connect v2 job disappeared after interactive authorization")
            return self._connect_job(updated)

    def connect_job_requires_automation_entitlement(self, job_id: str) -> bool:
        with self.connection() as db:
            return _connect_job_requires_automation_entitlement(db, job_id)

    def automation_fire_settlement_due(self) -> bool:
        with self.connection() as db:
            candidates = db.execute(
                """SELECT fire.fire_id, fire.state, fire.current_attempt_no,
                    job.job_id AS linked_job_id, job.status AS linked_status,
                    dispatch.interactive_authorized_at,
                    EXISTS (
                      SELECT 1 FROM automation_fire_attempts AS attempt
                      WHERE attempt.dispatch_request_id = fire.job_id
                    ) AS has_attempt
                FROM automation_fires AS fire
                LEFT JOIN connect_attachment_jobs AS job ON job.job_id = fire.job_id
                LEFT JOIN connect_job_dispatch AS dispatch ON dispatch.job_id = fire.job_id
                WHERE fire.state IN ('submitted', 'entitlement_paused')
                  AND fire.job_id IS NOT NULL
                  AND (job.job_id IS NULL OR job.status IN ('completed', 'failed'))"""
            )
            for row in candidates:
                if row["linked_job_id"] is None:
                    return True
                if row["state"] == "entitlement_paused":
                    kind = _automation_failure_retry_kind(
                        _automation_fire_retry_row(db, row["fire_id"])
                    )
                    if kind is not None:
                        if row["current_attempt_no"] >= AUTOMATION_FIRE_MAX_ATTEMPTS:
                            return True
                        continue
                    if row["interactive_authorized_at"] is not None or not row["has_attempt"]:
                        continue
                return True
        return False

    def resume_automation_fire_job(
        self,
        *,
        fire_id: str,
        expected_version: int,
        now: datetime | None = None,
    ) -> AutomationFire:
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
            if row is None:
                raise KeyError(fire_id)
            current = _automation_fire(row)
            if (
                current.state != "entitlement_paused"
                or current.state_version != expected_version
                or current.job_id is None
            ):
                raise RuntimeError("Automation entitlement resume lost its expected-state race")
            _resume_automation_dispatch(
                db,
                job_id=current.job_id,
                observed_at=observed_at,
                stamp=stamp,
            )
            cursor = db.execute(
                """UPDATE automation_fires SET state = 'submitted',
                    state_version = state_version + 1, reason = NULL, updated_at = ?
                WHERE fire_id = ? AND state = 'entitlement_paused' AND state_version = ?""",
                (stamp, fire_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Automation entitlement resume lost its expected-state race")
            updated = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
        if updated is None:
            raise RuntimeError("Automation fire disappeared after entitlement resume")
        return _automation_fire(updated)

    def automation_fire_retry_kind(self, fire_id: str) -> str | None:
        with self.connection() as db:
            return _automation_failure_retry_kind(_automation_fire_retry_row(db, fire_id))

    def retry_automation_fire_after_failure(
        self,
        *,
        fire_id: str,
        expected_version: int,
        now: datetime | None = None,
    ) -> AutomationFire:
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _automation_fire_retry_row(db, fire_id)
            if row is None:
                raise KeyError(fire_id)
            current = _automation_fire(row)
            kind = _automation_failure_retry_kind(row)
            if (
                current.state != "submitted"
                or current.state_version != expected_version
                or current.current_attempt_no != 1
                or kind is None
            ):
                raise RuntimeError("Automation retry lacks authoritative recovery proof")
            dispatch_request_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO automation_fire_attempts(
                    fire_id, attempt_no, dispatch_request_id, job_id, created_at
                ) VALUES (?, 2, ?, NULL, ?)""",
                (fire_id, dispatch_request_id, stamp),
            )
            cursor = db.execute(
                """UPDATE automation_fires SET state = 'pending_dispatch',
                    state_version = state_version + 1, reason = ?,
                    current_attempt_no = 2, job_id = NULL, confirmed = 0,
                    prepared_identity_sha256 = NULL, prepared_identity_json = NULL,
                    pending_since = ?, authorized_pending_seconds = 0, updated_at = ?
                WHERE fire_id = ? AND state = 'submitted' AND state_version = ?""",
                ("first_" + kind, stamp, stamp, fire_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Automation retry lost its expected-state race")
            db.execute(
                "DELETE FROM automation_fire_confirmations WHERE fire_id = ?",
                (fire_id,),
            )
            updated = db.execute(_FIRE_BY_ID, (fire_id,)).fetchone()
        if updated is None:
            raise RuntimeError("Automation fire disappeared after retry")
        return _automation_fire(updated)

    def activate_mail_account(
        self, provider: str, account_id: str, *, operation=None,
    ) -> MailAccount:
        stamp = datetime.now(UTC).isoformat()
        with self.derived_connection(operation) as db:
            if (
                db.execute(
                    "SELECT 1 FROM mail_accounts WHERE provider = ? AND account_id = ?",
                    (provider, account_id),
                ).fetchone()
                is None
            ):
                raise KeyError((provider, account_id))
            db.execute(
                "UPDATE mail_accounts SET active = 0, updated_at = ? WHERE active = 1",
                (stamp,),
            )
            db.execute(
                """UPDATE mail_accounts SET active = 1, updated_at = ?
                WHERE provider = ? AND account_id = ?""",
                (stamp, provider, account_id),
            )
        account = self.mail_account(provider, account_id)
        assert account is not None
        return account

    def calendar_grant(
        self,
        account_id: str,
        profile: str = "read",
    ) -> CalendarGrant | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT account_id, profile, state, principal_key,
                    home_account_id, tenant_id, object_id, email_address, updated_at
                FROM microsoft_calendar_grants
                WHERE account_id = ? AND profile = ?""",
                (account_id, profile),
            ).fetchone()
        return CalendarGrant(**dict(row)) if row is not None else None

    def migrate_calendar_principal_references(
        self,
        account_id: str,
        legacy_principal_keys: Iterable[str],
        current_principal_key: str,
    ) -> int:
        if not account_id:
            raise ValueError("calendar account ID is required")
        keys = set(legacy_principal_keys)
        if any(
            len(key) != 64 or any(character not in "0123456789abcdef" for character in key)
            for key in keys | {current_principal_key}
        ):
            raise ValueError("calendar principal keys must be SHA-256 hex digests")
        migrations = {
            (account_id, legacy_key): current_principal_key
            for legacy_key in keys
            if legacy_key != current_principal_key
        }
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _rewrite_microsoft_principal_keys(db, migrations)
            row = db.execute(
                """SELECT COUNT(*) FROM automation_runs
                WHERE provider = 'microsoft365' AND account_id = ?
                    AND calendar_principal_key <> ?
                    AND state IN (
                        'detected', 'extracting', 'proposing', 'awaiting_confirmation',
                        'write_authorized', 'writing', 'unresolved', 'reconciling'
                    )""",
                (account_id, current_principal_key),
            ).fetchone()
        return int(row[0])

    def set_calendar_grant(
        self,
        account_id: str,
        profile: str,
        state: str,
        *,
        principal_key: str | None = None,
        home_account_id: str | None = None,
        tenant_id: str | None = None,
        object_id: str | None = None,
        email_address: str | None = None,
    ) -> CalendarGrant:
        if profile not in {"read", "proposal", "write"}:
            raise ValueError("calendar grant profile is invalid")
        if state not in {"not_requested", "consent_pending", "ready", "rejected", "revoked"}:
            raise ValueError("calendar grant state is invalid")
        identity = (principal_key, home_account_id, tenant_id, object_id, email_address)
        if state == "ready" and any(value is None for value in identity):
            raise ValueError("a ready calendar grant requires an immutable principal")
        if state == "not_requested":
            identity = (None, None, None, None, None)
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute(
                """INSERT INTO microsoft_calendar_grants(
                    account_id, profile, state, principal_key, home_account_id,
                    tenant_id, object_id, email_address, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, profile) DO UPDATE SET
                    state=excluded.state,
                    principal_key=excluded.principal_key,
                    home_account_id=excluded.home_account_id,
                    tenant_id=excluded.tenant_id,
                    object_id=excluded.object_id,
                    email_address=excluded.email_address,
                    updated_at=excluded.updated_at""",
                (account_id, profile, state, *identity, stamp),
            )
        grant = self.calendar_grant(account_id, profile)
        assert grant is not None
        return grant

    def revoke_calendar_grant_if_current(self, grant: CalendarGrant) -> bool:
        """Persist revocation only if validation still describes the stored grant."""
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE microsoft_calendar_grants
                SET state = 'revoked', updated_at = ?
                WHERE account_id = ? AND profile = ?
                    AND state = 'ready' AND updated_at = ?""",
                (stamp, grant.account_id, grant.profile, grant.updated_at),
            )
        return cursor.rowcount == 1

    def disconnect_calendar_grant(self, account_id: str, profile: str) -> CalendarGrant:
        if profile not in {"read", "proposal", "write"}:
            raise ValueError("calendar grant profile is invalid")
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO microsoft_calendar_grants(
                    account_id, profile, state, principal_key, home_account_id,
                    tenant_id, object_id, email_address, updated_at
                ) VALUES (?, ?, 'not_requested', NULL, NULL, NULL, NULL, NULL, ?)
                ON CONFLICT(account_id, profile) DO UPDATE SET
                    state='not_requested', principal_key=NULL, home_account_id=NULL,
                    tenant_id=NULL, object_id=NULL, email_address=NULL,
                    updated_at=excluded.updated_at""",
                (account_id, profile, stamp),
            )
            if profile == "read":
                db.execute(
                    "DELETE FROM microsoft_calendar_events WHERE account_id = ?",
                    (account_id,),
                )
                db.execute(
                    "DELETE FROM microsoft_calendar_windows WHERE account_id = ?",
                    (account_id,),
                )
        grant = self.calendar_grant(account_id, profile)
        assert grant is not None
        return grant

    def disconnect_calendar_read(self, account_id: str) -> CalendarGrant:
        return self.disconnect_calendar_grant(account_id, "read")

    def calendar_window(self, account_id: str) -> CalendarWindow | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT account_id, principal_key, window_start, window_end,
                    cursor, updated_at
                FROM microsoft_calendar_windows WHERE account_id = ?""",
                (account_id,),
            ).fetchone()
        return CalendarWindow(**dict(row)) if row is not None else None

    @staticmethod
    def _calendar_event_rows(rows: Iterable[sqlite3.Row]) -> list[CalendarEventProjection]:
        return [
            CalendarEventProjection(
                event_id=str(row["event_id"]),
                subject=str(row["subject"]),
                start_date_time=str(row["start_date_time"]),
                start_time_zone=str(row["start_time_zone"]),
                end_date_time=str(row["end_date_time"]),
                end_time_zone=str(row["end_time_zone"]),
                is_all_day=bool(row["is_all_day"]),
                location=str(row["location"]),
            )
            for row in rows
        ]

    def calendar_events(self, account_id: str) -> list[CalendarEventProjection]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT event_id, subject, start_date_time, start_time_zone,
                    end_date_time, end_time_zone, is_all_day, location
                FROM microsoft_calendar_events
                WHERE account_id = ?
                ORDER BY start_date_time, event_id""",
                (account_id,),
            ).fetchall()
        return self._calendar_event_rows(rows)

    def calendar_projection(
        self,
        account_id: str,
    ) -> tuple[CalendarWindow | None, list[CalendarEventProjection]]:
        """Read one completed calendar window and its events from one snapshot."""
        with self.connection() as db:
            db.execute("BEGIN")
            window_row = db.execute(
                """SELECT account_id, principal_key, window_start, window_end,
                    cursor, updated_at
                FROM microsoft_calendar_windows WHERE account_id = ?""",
                (account_id,),
            ).fetchone()
            event_rows = db.execute(
                """SELECT event_id, subject, start_date_time, start_time_zone,
                    end_date_time, end_time_zone, is_all_day, location
                FROM microsoft_calendar_events
                WHERE account_id = ?
                ORDER BY start_date_time, event_id""",
                (account_id,),
            ).fetchall()
        window = CalendarWindow(**dict(window_row)) if window_row is not None else None
        return window, self._calendar_event_rows(event_rows)

    def commit_calendar_round(
        self,
        *,
        account_id: str,
        principal_key: str,
        window_start: str,
        window_end: str,
        cursor: str,
        changes: Sequence[CalendarEventMutation],
        replace: bool,
    ) -> CalendarWindow:
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                """SELECT principal_key, window_start, window_end
                FROM microsoft_calendar_windows WHERE account_id = ?""",
                (account_id,),
            ).fetchone()
            if not replace and (
                previous is None
                or str(previous["principal_key"]) != principal_key
                or str(previous["window_start"]) != window_start
                or str(previous["window_end"]) != window_end
            ):
                raise ValueError("calendar delta does not match the completed projection")
            if replace:
                db.execute(
                    "DELETE FROM microsoft_calendar_events WHERE account_id = ?",
                    (account_id,),
                )
            for change in changes:
                if change.event is None:
                    db.execute(
                        """DELETE FROM microsoft_calendar_events
                        WHERE account_id = ? AND event_id = ?""",
                        (account_id, change.event_id),
                    )
                    continue
                event = change.event
                if event.event_id != change.event_id:
                    raise ValueError("calendar mutation identity is inconsistent")
                db.execute(
                    """INSERT INTO microsoft_calendar_events(
                        account_id, event_id, subject, start_date_time,
                        start_time_zone, end_date_time, end_time_zone,
                        is_all_day, location
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, event_id) DO UPDATE SET
                        subject=excluded.subject,
                        start_date_time=excluded.start_date_time,
                        start_time_zone=excluded.start_time_zone,
                        end_date_time=excluded.end_date_time,
                        end_time_zone=excluded.end_time_zone,
                        is_all_day=excluded.is_all_day,
                        location=excluded.location""",
                    (
                        account_id,
                        event.event_id,
                        event.subject,
                        event.start_date_time,
                        event.start_time_zone,
                        event.end_date_time,
                        event.end_time_zone,
                        int(event.is_all_day),
                        event.location,
                    ),
                )
            event_count = int(
                db.execute(
                    """SELECT COUNT(*) FROM microsoft_calendar_events
                    WHERE account_id = ?""",
                    (account_id,),
                ).fetchone()[0]
            )
            if event_count > 3_200:
                raise ValueError("calendar projection exceeded its event limit")
            db.execute(
                """INSERT INTO microsoft_calendar_windows(
                    account_id, principal_key, window_start, window_end, cursor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    principal_key=excluded.principal_key,
                    window_start=excluded.window_start,
                    window_end=excluded.window_end,
                    cursor=excluded.cursor,
                    updated_at=excluded.updated_at""",
                (account_id, principal_key, window_start, window_end, cursor, stamp),
            )
        window = self.calendar_window(account_id)
        assert window is not None
        return window

    def state(
        self,
        *,
        provider: str = DEFAULT_MAIL_PROVIDER,
        account_id: str = DEFAULT_MAIL_ACCOUNT_ID,
    ) -> tuple[str, str] | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT cursor, last_success_at FROM mailbox_state
                WHERE provider = ? AND account_id = ?""",
                (provider, account_id),
            ).fetchone()
        return (row["cursor"], row["last_success_at"]) if row else None

    def set_state(
        self,
        cursor: str,
        at: datetime | None = None,
        *,
        provider: str = DEFAULT_MAIL_PROVIDER,
        account_id: str = DEFAULT_MAIL_ACCOUNT_ID,
        mailbox_identity_key: str | None = None,
        drained: bool = True,
    ) -> None:
        """Save a position. Recovery starts from last_success_at, so a batch that left
        changes unread keeps the earlier time."""
        stamp = (at or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if mailbox_identity_key is not None:
                current = db.execute(
                    """SELECT mailbox_identity_key FROM mail_accounts
                    WHERE provider = ? AND account_id = ?""",
                    (provider, account_id),
                ).fetchone()
                if current is None or current["mailbox_identity_key"] != mailbox_identity_key:
                    raise MailboxIdentityChanged("mailbox identity changed")
            db.execute(
                """INSERT INTO mailbox_state(
                    provider, account_id, cursor, last_success_at
                ) VALUES(?, ?, ?, ?)
                ON CONFLICT(provider, account_id) DO UPDATE SET cursor=excluded.cursor,
                last_success_at=CASE WHEN ? THEN excluded.last_success_at
                    ELSE last_success_at END""",
                (provider, account_id, cursor, stamp, drained),
            )

    def has_message(self, message_id: str) -> bool:
        with self.connection() as db:
            return (
                db.execute("SELECT 1 FROM messages WHERE message_id = ?", (message_id,)).fetchone()
                is not None
            )

    def has_unexpired_legacy_mailbox_markers(
        self,
        provider: str,
        account_id: str,
        *,
        retention_cutoff: datetime,
        now: datetime | None = None,
    ) -> bool:
        cutoff = retention_cutoff.astimezone(UTC)
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        cutoff_epoch = (cutoff - epoch).total_seconds()
        observed_epoch = (observed_at - epoch).total_seconds()
        with self.connection() as db:
            return (
                db.execute(
                    """SELECT 1 FROM messages
                    WHERE provider = ?1 AND account_id = ?2
                      AND mailbox_identity_key IS NULL
                      AND (
                          aware_iso_epoch(received_at) IS NULL
                          OR aware_iso_epoch(received_at) >= ?3
                      )
                    UNION ALL
                    SELECT 1 FROM legacy_mailbox_markers
                    WHERE provider = ?1 AND account_id = ?2
                      AND (
                          aware_iso_epoch(expires_at) IS NULL
                          OR aware_iso_epoch(expires_at) >= ?4
                      )
                    LIMIT 1""",
                    (provider, account_id, cutoff_epoch, observed_epoch),
                ).fetchone()
                is not None
            )

    def logical_message_id(
        self,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        rfc_message_id: str,
        *,
        other_than: str,
    ) -> str | None:
        """The stored logical message a source identity would duplicate, if any."""
        with self.connection() as db:
            return _logical_message_id(
                db, provider, account_id, mailbox_identity_key, rfc_message_id,
                other_than=other_than,
            )

    def reconcile_source(self, provider, account_id, mailbox_identity_key, source_id):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.RECORD.source_available(
                db,
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=source_id,
            ):
                return None
            row = db.execute(
                _stored_source_membership_sql() + " LIMIT 1",
                (provider, account_id, mailbox_identity_key, source_id),
            ).fetchone()
            if row is None:
                return None
            unit = _logical_unit(db, row["logical_id"])
            dates = [_sqlite_aware_iso_epoch(source.received_at) for source in unit.sources]
            dates = [stamp for stamp in dates if stamp is not None]
            locations = db.execute(
                """SELECT recorded_at FROM message_locations WHERE
                provider=? AND account_id=? AND mailbox_identity_key=? AND provider_message_id=?""",
                (provider, account_id, mailbox_identity_key, source_id),
            ).fetchall()
            return dict(
                message_id=row["logical_id"],
                received_epoch=max(dates) if dates else None,
                confirmed=bool(locations) and all(r[0] is not None for r in locations),
            )

    def record_reconcile_headers(
        self,
        provider,
        account_id,
        mailbox_identity_key,
        metadata,
        *,
        locations,
        observed_at,
        scope_complete,
        operation=None,
    ):
        with self.derived_connection(operation) as db:
            row = db.execute(
                _stored_source_membership_sql() + " LIMIT 1",
                (provider, account_id, mailbox_identity_key, metadata.message_id),
            ).fetchone()
            if row is None or not removal.RECORD.message_available(db, row["logical_id"]):
                return
            logical_id = row["logical_id"]
            _record_locations(
                db,
                message_id=logical_id,
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=metadata.message_id,
                locations=locations,
                observed_at=observed_at.isoformat(),
                scope_complete=scope_complete,
                headers_observed=True,
                received_at=metadata.received_at,
            )
            _record_recipients(db, message_id=logical_id, to=metadata.to, cc=metadata.cc)
            if provider == "imap":
                ids = tuple(
                    dict.fromkeys(i for i in (metadata.rfc_message_id, *metadata.reply_ids) if i)
                )
                existing = db.execute(
                    "SELECT thread_key FROM messages WHERE message_id=?", (logical_id,)
                ).fetchone()[0]
                key, merged = _imap_thread_key(
                    db,
                    scope=(provider, account_id, mailbox_identity_key),
                    ids=ids,
                    existing_thread_key=existing,
                )
                _apply_imap_component(
                    db,
                    scope=(provider, account_id, mailbox_identity_key),
                    thread_key=key,
                    merged=merged,
                    ids=ids,
                )
                db.execute("DELETE FROM imap_reply_header_gaps WHERE message_id=?", (logical_id,))
            _requeue_if_skipped(db, logical_id)

    def clear_location_stamps(
        self,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        *,
        now: datetime | None = None,
        operation=None,
    ) -> None:
        """Record an account's polling gap through the source-observation owner."""
        reconcile_state.ReconcileState(
            self, (provider, account_id, mailbox_identity_key), operation=operation,
        ).gap(
            now=now
        )

    @staticmethod
    def _clear_location_stamps(db, provider, account_id, mailbox_identity_key, *, now=None):
        """The source-observation gap owner, within its caller's transaction."""
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        rows = db.execute(
            """SELECT DISTINCT message_id, provider_message_id FROM message_locations
            WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?""",
            (provider, account_id, mailbox_identity_key),
        ).fetchall()
        for row in rows:
            _record_locations(
                db,
                message_id=row["message_id"],
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=row["provider_message_id"],
                locations=(),
                observed_at=stamp,
                scope_complete=False,
                headers_observed=False,
            )

    def message_sources(self, message_id: str) -> tuple[MessageSource, ...]:
        """Every source identity a logical message can be read from (contract D-identity).

        The canonical row's own source comes first, then each recorded location's,
        so a reader can try another copy when one is gone.
        """
        canonical = self.message_source(message_id)
        with self.connection() as db:
            rows = db.execute(
                """SELECT DISTINCT mailbox_identity_key, provider_message_id
                FROM message_locations WHERE message_id = ?
                ORDER BY provider_message_id""",
                (message_id,),
            ).fetchall()
        others = tuple(
            MessageSource(
                message_id=canonical.message_id,
                provider=canonical.provider,
                account_id=canonical.account_id,
                provider_message_id=str(row["provider_message_id"]),
                received_at=canonical.received_at,
                discovered_at=canonical.discovered_at,
                mailbox_identity_key=str(row["mailbox_identity_key"]),
            )
            for row in rows
            if str(row["provider_message_id"]) != canonical.provider_message_id
        )
        return (canonical, *others)

    def source_start(
        self,
        message_id=None,
        *,
        provider=None,
        account_id=None,
        mailbox_identity_key=None,
        provider_message_id=None,
        eligibility,
        automation_run_id=None,
    ) -> bool:
        """Serialize source admission with acceptance; release before external work."""
        if eligibility is not removal.CONTENT and eligibility is not removal.RECORD:
            raise TypeError("source_start requires CONTENT or RECORD eligibility")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if automation_run_id is not None:
                return _automation_source_available(db, automation_run_id, eligibility=eligibility)
            if message_id is not None:
                return eligibility.message_available(db, message_id)
            return eligibility.source_available(
                db,
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=provider_message_id,
            )

    def message_source(self, message_id: str) -> MessageSource:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                raise KeyError(message_id)
            row = db.execute(
                """SELECT message_id, provider, account_id, provider_message_id,
                    received_at, discovered_at, mailbox_identity_key
                FROM messages WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
        if row is None:
            raise KeyError(message_id)
        return MessageSource(**dict(row))

    def has_seen_message(
        self,
        provider_message_id: str,
        *,
        provider: str = DEFAULT_MAIL_PROVIDER,
        account_id: str = DEFAULT_MAIL_ACCOUNT_ID,
        mailbox_identity_key: str | None = None,
    ) -> bool:
        message_key = _message_suppression_key(
            provider, account_id, provider_message_id, mailbox_identity_key
        )
        legacy_message_key = _legacy_message_suppression_key(provider_message_id)
        with self.connection() as db:
            if mailbox_identity_key is not None:
                return (
                    db.execute(
                        f"""SELECT 1 FROM ({_stored_source_membership_sql()})
                        UNION ALL
                        SELECT 1 FROM suppressed_messages
                        WHERE provider = ?1 AND account_id = ?2 AND message_key = ?5
                        UNION ALL
                        SELECT 1 FROM suppressed_messages
                        WHERE provider = ?1 AND account_id = ?2 AND message_key IN (?6, ?7)
                          AND EXISTS (
                              SELECT 1 FROM mail_accounts
                              WHERE provider = ?1 AND account_id = ?2
                                AND legacy_identity_status = 'continuity_proven'
                                AND legacy_identity_key = ?3
                          )
                        LIMIT 1""",
                        (
                            provider,
                            account_id,
                            mailbox_identity_key,
                            provider_message_id,
                            message_key,
                            _message_suppression_key(provider, account_id, provider_message_id),
                            legacy_message_key,
                        ),
                    ).fetchone()
                    is not None
                )
            return (
                db.execute(
                    """SELECT 1 FROM messages
                    WHERE provider = ?1 AND account_id = ?2 AND provider_message_id = ?3
                    UNION ALL
                    SELECT 1 FROM message_locations
                    WHERE provider = ?1 AND account_id = ?2 AND provider_message_id = ?3
                    UNION ALL
                    SELECT 1 FROM suppressed_messages
                    WHERE provider = ?1 AND account_id = ?2 AND message_key IN (?4, ?5)
                    LIMIT 1""",
                    (provider, account_id, provider_message_id, message_key, legacy_message_key),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _insert_message_in_transaction(
        db: sqlite3.Connection,
        *,
        message_id: str,
        thread_id: str | None,
        sender: str,
        sender_name: str | None,
        subject: str,
        received_at: str,
        provider: str = DEFAULT_MAIL_PROVIDER,
        account_id: str = DEFAULT_MAIL_ACCOUNT_ID,
        provider_message_id: str | None = None,
        mailbox_identity_key: str | None = None,
        admission: AdmissionProvenance,
        discovered_at: str,
        rfc_message_id: str | None = None,
        reply_ids: tuple[str, ...] = (),
        to: tuple[str, ...] = (),
        cc: tuple[str, ...] = (),
        locations: frozenset[str] = frozenset({INBOX_LOCATION}),
        scope_complete: bool = True,
        capture_timezone: str | None = None,
    ) -> bool:
        if mailbox_identity_key is None:
            raise ValueError("mailbox identity key is required")
        _validate_admission_provenance(
            admission,
            mailbox_identity_key=mailbox_identity_key,
        )
        source_message_id = provider_message_id or message_id
        message_key = _message_suppression_key(
            provider, account_id, source_message_id, mailbox_identity_key
        )
        account = db.execute(
            """SELECT mailbox_identity_key, legacy_identity_status, legacy_identity_key
            FROM mail_accounts WHERE provider = ? AND account_id = ?""",
            (provider, account_id),
        ).fetchone()
        if account is None or account["mailbox_identity_key"] != mailbox_identity_key:
            raise MailboxIdentityChanged("mailbox identity changed")
        if not removal.RECORD.source_available(
            db,
            message_id=message_id,
            provider=provider,
            account_id=account_id,
            mailbox_identity_key=mailbox_identity_key,
            provider_message_id=source_message_id,
        ):
            return False
        if admission.kind == "gmail_user_label" and (
            db.execute(
                """SELECT 1 FROM gmail_label_selectors AS l
                JOIN gmail_label_selector_sets AS s
                  ON s.provider = l.provider AND s.account_id = l.account_id
                WHERE l.provider = ? AND l.account_id = ?
                  AND l.mailbox_identity_key = ? AND l.selector_id = ?
                  AND s.current_mailbox_identity_key = l.mailbox_identity_key""",
                (provider, account_id, mailbox_identity_key, admission.selector_id),
            ).fetchone()
            is None
        ):
            raise GmailLabelStoreError("gmail_recovery_grant_revoked")
        suppression_keys = [message_key]
        if (
            account["legacy_identity_status"] == "continuity_proven"
            and account["legacy_identity_key"] == mailbox_identity_key
        ):
            suppression_keys.extend(
                (
                    _message_suppression_key(provider, account_id, source_message_id),
                    _legacy_message_suppression_key(source_message_id),
                )
            )
        # Thread key (contract D-identity): provider thread ids for Gmail and
        # Microsoft; an IMAP component found or merged from the RFC ids. Every
        # message gets one, so a message without ids forms its own thread.
        scope = (provider, account_id, mailbox_identity_key)
        thread_ids: tuple[str, ...] = ()
        merged: tuple[str, ...] = ()
        rfc_message_id = normalize_message_id(rfc_message_id)
        logical_id = None
        if rfc_message_id is not None:
            logical_id = _logical_message_id(
                db,
                provider,
                account_id,
                mailbox_identity_key,
                rfc_message_id,
                other_than=source_message_id,
            )
        if logical_id is not None and not removal.RECORD.message_available(db, logical_id):
            return False
        if provider == "imap":
            thread_ids = tuple(
                dict.fromkeys(
                    i for i in map(normalize_message_id, (rfc_message_id, *reply_ids)) if i
                )
            )
            thread_key, merged = _imap_thread_key(db, scope=scope, ids=thread_ids)
        else:
            thread_key = _provider_thread_key(thread_id)
        if not locations:
            raise ValueError("a captured message names at least one admitted folder")
        placeholders = ", ".join("?" for _ in suppression_keys)
        if (
            db.execute(
                f"SELECT 1 FROM suppressed_messages WHERE provider = ? AND account_id = ? "
                f"AND message_key IN ({placeholders}) LIMIT 1",
                (provider, account_id, *suppression_keys),
            ).fetchone()
            is not None
        ):
            return False
        # A second location of an already-captured logical identity is recorded,
        # not captured again (contract D-identity).
        if logical_id is not None:
            _record_locations(
                db,
                message_id=logical_id,
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=source_message_id,
                locations=locations,
                observed_at=discovered_at,
                scope_complete=scope_complete,
                headers_observed=True,
                received_at=received_at,
            )
            _record_recipients(db, message_id=logical_id, to=to, cc=cc)
            _requeue_if_skipped(db, logical_id)
            if provider == "imap":
                # The copy's reply headers may bridge components (contract
                # D-identity): the one re-key owner applies them as for a new row.
                _apply_imap_component(
                    db, scope=scope, thread_key=thread_key, merged=merged, ids=thread_ids
                )
            return False
        cursor = db.execute(
            """INSERT OR IGNORE INTO messages(
                message_id, provider, account_id, mailbox_identity_key, provider_message_id,
                thread_id, sender, sender_name, subject, received_at, discovered_at,
                admission_kind, admission_selector_id, admission_display_name,
                admission_mailbox_identity_key, admitted_at, thread_key, rfc_message_id,
                capture_timezone
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                message_id,
                provider,
                account_id,
                mailbox_identity_key,
                source_message_id,
                thread_id,
                sender,
                sender_name,
                subject,
                received_at,
                discovered_at,
                admission.kind,
                admission.selector_id,
                admission.display_name,
                admission.mailbox_identity_key,
                admission.admitted_at,
                thread_key,
                rfc_message_id,
                capture_timezone,
            ),
        )
        inserted = cursor.rowcount == 1
        if inserted and provider == "imap":
            _apply_imap_component(
                db, scope=scope, thread_key=thread_key, merged=merged, ids=thread_ids
            )
        if inserted:
            _record_recipients(db, message_id=message_id, to=to, cc=cc)
            _record_locations(
                db,
                message_id=message_id,
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=source_message_id,
                locations=locations,
                observed_at=discovered_at,
                scope_complete=scope_complete,
                headers_observed=True,
            )
        return inserted

    def add_message(
        self,
        *,
        message_id: str,
        thread_id: str | None,
        sender: str,
        sender_name: str | None,
        subject: str,
        received_at: str,
        provider: str = DEFAULT_MAIL_PROVIDER,
        account_id: str = DEFAULT_MAIL_ACCOUNT_ID,
        provider_message_id: str | None = None,
        mailbox_identity_key: str | None = None,
        admission: AdmissionProvenance,
        rfc_message_id: str | None = None,
        reply_ids: tuple[str, ...] = (),
        to: tuple[str, ...] = (),
        cc: tuple[str, ...] = (),
        locations: frozenset[str] = frozenset({INBOX_LOCATION}),
        scope_complete: bool = True,
        capture_timezone: str | None = None,
        observed_at: datetime | None = None,
        operation=None,
    ) -> bool:
        stamp = (observed_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            return self._insert_message_in_transaction(
                db,
                message_id=message_id,
                provider=provider,
                account_id=account_id,
                provider_message_id=provider_message_id,
                mailbox_identity_key=mailbox_identity_key,
                thread_id=thread_id,
                sender=sender,
                sender_name=sender_name,
                subject=subject,
                received_at=received_at,
                admission=admission,
                discovered_at=stamp,
                rfc_message_id=rfc_message_id,
                reply_ids=reply_ids,
                to=to,
                cc=cc,
                locations=locations,
                scope_complete=scope_complete,
                capture_timezone=capture_timezone,
            )

    # Sent capture (thread view M2.1): folder cursors, locations, Sent scope.
    def folder_state(
        self, *, provider: str, account_id: str, mailbox_identity_key: str, folder: str
    ) -> tuple[str, str] | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT cursor, last_success_at FROM mailbox_folder_state
                WHERE provider = ? AND account_id = ? AND mailbox_identity_key = ?
                  AND folder = ?""",
                (provider, account_id, mailbox_identity_key, folder),
            ).fetchone()
        return (str(row["cursor"]), str(row["last_success_at"])) if row else None

    def set_folder_state(
        self,
        cursor: str,
        *,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        folder: str,
        at: datetime | None = None,
        drained: bool = True,
    ) -> None:
        """Save a folder's position; an undrained batch keeps the earlier time (set_state)."""
        stamp = (at or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                """SELECT mailbox_identity_key FROM mail_accounts
                WHERE provider = ? AND account_id = ?""",
                (provider, account_id),
            ).fetchone()
            if current is None or current["mailbox_identity_key"] != mailbox_identity_key:
                raise MailboxIdentityChanged("mailbox identity changed")
            db.execute(
                """INSERT INTO mailbox_folder_state(
                    provider, account_id, mailbox_identity_key, folder, cursor, last_success_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, account_id, mailbox_identity_key, folder)
                DO UPDATE SET cursor = excluded.cursor,
                    last_success_at = CASE WHEN ? THEN excluded.last_success_at
                        ELSE last_success_at END""",
                (provider, account_id, mailbox_identity_key, folder, cursor, stamp, drained),
            )

    def sent_scope(self, provider: str, account_id: str) -> str:
        """'available', 'unavailable', or 'not_polled' (contract D-scope).

        Only an active account is polled, so an inactive one reports not polled
        whatever its last check recorded.
        """
        with self.connection() as db:
            row = db.execute(
                """SELECT s.scope FROM mailbox_sent_scope AS s
                JOIN mail_accounts AS a ON a.provider = s.provider AND a.account_id = s.account_id
                WHERE s.provider = ? AND s.account_id = ? AND a.active = 1""",
                (provider, account_id),
            ).fetchone()
        return str(row["scope"]) if row else SENT_SCOPE_NOT_POLLED

    def sent_poll_failure(self, provider: str, account_id: str) -> str | None:
        """Read only a failure belonging to the active, verified mailbox."""
        with self.connection() as db:
            row = db.execute(
                """SELECT f.reason FROM mailbox_sent_poll_failures f
                JOIN mail_accounts a USING(provider, account_id)
                WHERE f.provider=? AND f.account_id=? AND a.active=1
                    AND a.mailbox_identity_key=f.mailbox_identity_key""",
                (provider, account_id),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def record_sent_poll_failure(
        self,
        provider: str,
        account_id: str,
        mailbox_identity_key: str | None,
        *,
        now: datetime | None = None,
    ) -> None:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT mailbox_identity_key,active FROM mail_accounts "
                "WHERE provider=? AND account_id=?",
                (provider, account_id),
            ).fetchone()
            if current is None or not current["active"] or mailbox_identity_key is None:
                return
            if current["mailbox_identity_key"] != mailbox_identity_key:
                raise MailboxIdentityChanged("mailbox identity changed")
            db.execute(
                """INSERT INTO mailbox_sent_poll_failures VALUES (?,?,?,'unreadable',?)
                ON CONFLICT(provider,account_id) DO UPDATE SET
                    mailbox_identity_key=excluded.mailbox_identity_key,
                    reason=excluded.reason,updated_at=excluded.updated_at""",
                (provider, account_id, mailbox_identity_key, stamp),
            )

    def set_sent_scope(
        self, provider: str, account_id: str, scope: str, *, now: datetime | None = None
    ) -> None:
        """Record what the last check found about Sent (contract D-scope).

        'not_polled' is the absence of a record: an account whose Sent folder the
        gated class does not cover right now reports it, whatever an earlier
        active check recorded.
        """
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute(
                "DELETE FROM mailbox_sent_poll_failures WHERE provider=? AND account_id=?",
                (provider, account_id),
            )
            if scope == SENT_SCOPE_NOT_POLLED:
                db.execute(
                    "DELETE FROM mailbox_sent_scope WHERE provider = ? AND account_id = ?",
                    (provider, account_id),
                )
                return
            db.execute(
                """INSERT INTO mailbox_sent_scope(provider, account_id, scope, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider, account_id)
                DO UPDATE SET scope = excluded.scope, updated_at = excluded.updated_at""",
                (provider, account_id, scope, stamp),
            )

    def message_locations(self, message_id: str) -> list[str]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT DISTINCT location FROM message_locations WHERE message_id = ?
                ORDER BY location""",
                (message_id,),
            ).fetchall()
        return [str(row["location"]) for row in rows]

    def record_message_location(
        self,
        *,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        provider_message_id: str,
        locations: frozenset[str],
        to: tuple[str, ...] = (),
        cc: tuple[str, ...] = (),
        scope_complete: bool = True,
        headers_observed: bool,
        now: datetime | None = None,
        operation=None,
    ) -> int:
        """Record an observation of a stored source identity's folders; new rows.

        The folders may be empty (the message is in none of the folders in scope);
        the observation still stamps or clears the source's rows (_record_locations).
        The source-observation owner computes confirmation (contract D-identity).
        Only accepted header observations may fill missing recipients.
        """
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            # A source identity is known through its row or a recorded location, the
            # same two places has_seen_message reads (contract D-identity).
            row = db.execute(
                f"{_stored_source_membership_sql()} LIMIT 1",
                (provider, account_id, mailbox_identity_key, provider_message_id),
            ).fetchone()
            if row is None or not removal.RECORD.message_available(db, row["logical_id"]):
                return 0
            recorded = _record_locations(
                db,
                message_id=str(row["logical_id"]),
                provider=provider,
                account_id=account_id,
                mailbox_identity_key=mailbox_identity_key,
                provider_message_id=provider_message_id,
                locations=locations,
                observed_at=stamp,
                scope_complete=scope_complete,
                headers_observed=headers_observed,
            )
            if headers_observed:
                _record_recipients(db, message_id=str(row["logical_id"]), to=to, cc=cc)
            if locations:
                # A folder observed again is a readable source again, new row or not.
                _requeue_if_skipped(db, str(row["logical_id"]))
            return recorded

    # Vendor records (contract D-vendor). Addresses arrive normalized.
    def list_vendors(self) -> list[dict[str, object]]:
        with self.connection() as db:
            vendors = db.execute(
                """SELECT vendor_id, display_name, created_at, updated_at FROM vendors
                ORDER BY display_name, vendor_id"""
            ).fetchall()
            addresses = db.execute(
                "SELECT vendor_id, address FROM vendor_addresses ORDER BY created_at, address"
            ).fetchall()
        by_vendor: dict[str, list[str]] = {}
        for row in addresses:
            by_vendor.setdefault(str(row["vendor_id"]), []).append(str(row["address"]))
        return [
            {**dict(row), "addresses": by_vendor.get(str(row["vendor_id"]), [])}
            for row in vendors
        ]

    def vendor(self, vendor_id: str) -> dict[str, object]:
        for item in self.list_vendors():
            if item["vendor_id"] == vendor_id:
                return item
        raise KeyError(vendor_id)

    def vendor_index(self) -> VendorIndex:
        with self.connection() as db:
            return vendor_index(db)

    def vendor_for_address(self, address: str) -> dict[str, object] | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT v.vendor_id, v.display_name FROM vendor_addresses AS a
                JOIN vendors AS v ON v.vendor_id = a.vendor_id WHERE a.address = ?""",
                (address,),
            ).fetchone()
        return dict(row) if row is not None else None

    def followed_thread_for_metadata(
        self,
        *,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
        thread_id: str | None,
        rfc_message_id: str | None = None,
        reply_ids: tuple[str, ...] = (),
    ) -> tuple[str, str] | None:
        with self.connection() as db:
            # Component lookup, source ranking and vendor names share one WAL
            # snapshot; a concurrent removal cannot split this admission read.
            db.execute("BEGIN")
            scope = (provider, account_id, mailbox_identity_key)
            if provider == "imap":
                ids = tuple(dict.fromkeys(i for i in (rfc_message_id, *reply_ids) if i is not None))
                key, merged = _imap_thread_key(db, scope=scope, ids=ids, cached_rank=True)
                keys = (key, *merged)
            elif thread_id is not None:
                key = _provider_thread_key(thread_id)
                keys = (key,)
            else:
                return None
            marks = ",".join("?" for _ in keys)
            rows = db.execute(
                f"""SELECT f.owner_received_epoch, f.owner_source_identity,
                    v.vendor_id, v.display_name FROM thread_follow f
                    JOIN vendors v ON v.vendor_id=f.owner_vendor_id
                    WHERE f.provider=? AND f.account_id=? AND f.mailbox_identity_key=?
                    AND f.thread_key IN ({marks}) AND f.followed=1""",
                (*scope, *keys),
            ).fetchall()
            winner = _follow_owner(
                (row["owner_received_epoch"], row["owner_source_identity"], row["vendor_id"])
                for row in rows
            )
            if winner is None:
                return None
            name = next(row["display_name"] for row in rows if row["vendor_id"] == winner[2])
            return (key, str(name))

    def create_vendor(
        self, display_name: str, *, now: datetime | None = None, operation=None,
    ) -> str:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        vendor_id = str(uuid.uuid4())
        with self.derived_connection(operation) as db:
            db.execute(
                """INSERT INTO vendors(vendor_id, display_name, created_at, updated_at)
                VALUES (?, ?, ?, ?)""",
                (vendor_id, display_name, stamp, stamp),
            )
        return vendor_id

    def rename_vendor(
        self, vendor_id: str, display_name: str, *, now: datetime | None = None,
        operation=None,
    ) -> None:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            updated = db.execute(
                "UPDATE vendors SET display_name = ?, updated_at = ? WHERE vendor_id = ?",
                (display_name, stamp, vendor_id),
            )
        if updated.rowcount != 1:
            raise KeyError(vendor_id)

    def add_vendor_address(
        self, vendor_id: str, address: str, *, now: datetime | None = None,
        operation=None,
    ) -> bool:
        """Link an address; False if this vendor already has it."""
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            _require_vendor(db, vendor_id)
            owner = db.execute(
                """SELECT a.vendor_id, v.display_name FROM vendor_addresses AS a
                JOIN vendors AS v ON v.vendor_id = a.vendor_id WHERE a.address = ?""",
                (address,),
            ).fetchone()
            if owner is not None:
                if owner["vendor_id"] == vendor_id:
                    return False
                raise VendorAddressConflict(address, str(owner["display_name"]))
            db.execute(
                "INSERT INTO vendor_addresses(address, vendor_id, created_at) VALUES (?, ?, ?)",
                (address, vendor_id, stamp),
            )
        return True

    def remove_vendor_address(
        self, vendor_id: str, address: str, *, now: datetime | None = None,
        operation=None,
    ) -> VendorRemoval:
        """Unlink an address and report the committed change and any held body cleanup."""
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.derived_connection(operation) as db:
            _require_vendor(db, vendor_id)
            removed = db.execute(
                "DELETE FROM vendor_addresses WHERE vendor_id = ? AND address = ?",
                (vendor_id, address),
            )
            if removed.rowcount != 1:
                return VendorRemoval(False)
            db.execute(
                """INSERT OR IGNORE INTO vendor_address_dismissals(vendor_id, address, created_at)
                VALUES (?, ?, ?)""",
                (vendor_id, address, stamp),
            )
        return VendorRemoval(True, held_message_ids=db._held_body_cleanup)

    def delete_vendor(self, vendor_id: str, *, operation=None) -> VendorRemoval:
        """Delete a vendor and report its addresses and any held body cleanup."""
        with self.derived_connection(operation) as db:
            addresses = [
                str(row["address"])
                for row in db.execute(
                    "SELECT address FROM vendor_addresses WHERE vendor_id = ? ORDER BY address",
                    (vendor_id,),
                ).fetchall()
            ]
            deleted = db.execute("DELETE FROM vendors WHERE vendor_id = ?", (vendor_id,))
            if deleted.rowcount != 1:
                raise KeyError(vendor_id)
        return VendorRemoval(True, tuple(addresses), db._held_body_cleanup)

    def request_removal(
        self, kind, parameters, *, acceptance=None, request_id=None, retention_days=30, now=None,
    ):
        removal.require_runtime_acceptance(acceptance, self.path)
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        if request_id is None:
            request_id = removal.issue_key(
                self, kind, parameters, retention_days=retention_days, now=stamp
            )
        return removal.accept(self, request_id, kind, parameters, now=stamp, acceptance=acceptance)

    def delete_message(
        self, message_id: str, *, acceptance=None, now: datetime | None = None,
    ) -> bool:
        try:
            result = self.request_removal(
                "delete", {"message_id": message_id}, now=now, acceptance=acceptance,
            )
            return bool(result.requested)
        except KeyError:
            return False

    def replace_attachments(
        self,
        message_id: str,
        attachments: Iterable[AttachmentDescriptor],
        *,
        source_provider_message_id: str | None = None,
    ) -> None:
        """Store a message's attachment catalog, remembering the copy that listed it."""
        items = tuple(attachments)
        with self._source_cleanup_locks((message_id,)) as acquired, self.connection() as db:
            if not acquired:
                raise RuntimeError("Single-source cleanup cannot exceed the legacy batch bound")
            db.execute("BEGIN IMMEDIATE")
            if (
                db.execute("SELECT 1 FROM messages WHERE message_id = ?", (message_id,)).fetchone()
                is None
            ):
                raise KeyError(message_id)
            db.execute("DELETE FROM message_attachments WHERE message_id = ?", (message_id,))
            db.executemany(
                """INSERT INTO message_attachments(
                        message_id, part_id, attachment_id, filename,
                        media_type, byte_size, position, byte_size_known,
                        source_provider_message_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        message_id,
                        item.part_id,
                        item.attachment_id,
                        item.filename,
                        item.media_type,
                        item.byte_size,
                        item.position,
                        int(item.byte_size_known),
                        source_provider_message_id,
                    )
                    for item in items
                ],
            )

    def attachment(self, message_id: str, part_id: str) -> AttachmentDescriptor:
        with self.connection() as db:
            row = db.execute(
                """SELECT part_id, attachment_id, filename, media_type, byte_size, position,
                    byte_size_known, source_provider_message_id
                FROM message_attachments WHERE message_id = ? AND part_id = ?""",
                (message_id, part_id),
            ).fetchone()
        if row is None:
            raise KeyError((message_id, part_id))
        return AttachmentDescriptor(
            part_id=str(row["part_id"]),
            attachment_id=row["attachment_id"],
            filename=str(row["filename"]),
            media_type=str(row["media_type"]),
            byte_size=int(row["byte_size"]),
            position=int(row["position"]),
            byte_size_known=bool(row["byte_size_known"]),
            source_provider_message_id=row["source_provider_message_id"],
        )

    @staticmethod
    def _connect_job(row: sqlite3.Row) -> ConnectJob:
        return ConnectJob(**dict(row))

    def connect_job(self, job_id: str, *, source_start: bool = False) -> ConnectJob | None:
        with self.connection() as db:
            if source_start:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            job = self._connect_job(row)
            if source_start and not _connect_source_available(db, job):
                return None
        return job

    @staticmethod
    def _connect_dispatch(row: sqlite3.Row) -> ConnectDispatch:
        values = dict(row)
        values["submission_possible"] = bool(values["submission_possible"])
        values["source_available"] = bool(values["source_available"])
        values["capability_external_effects"] = bool(
            values["capability_external_effects"]
        )
        values["capability_confirmation_required"] = bool(
            values["capability_confirmation_required"]
        )
        values["capability_authority_known"] = bool(values["capability_authority_known"])
        values["capability_produces"] = _decode_connect_capability_produces(
            values.pop("capability_produces_json")
        )
        values["required_manifest_features"] = connect.validate_manifest_features(
            json.loads(values.pop("required_manifest_features_json"))
        )
        encoded_selection = values.pop("selection_json")
        values["selection"] = (
            decode_selection(encoded_selection) if encoded_selection is not None else None
        )
        return ConnectDispatch(**values)

    def connect_dispatch(self, job_id: str) -> ConnectDispatch | None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM connect_job_dispatch WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            job = db.execute(
                "SELECT message_id FROM connect_attachment_jobs WHERE job_id = ?", (job_id,),
            ).fetchone()
            if job is None:
                raise RuntimeError("Connect dispatch is missing its job")
            eligible = removal.CONTENT.message_available(db, str(job["message_id"]))
            values = dict(row)
            values["source_available"] = bool(row["source_available"]) and eligible
        return self._connect_dispatch(values)

    def connect_queue_ahead(self, job_id: str) -> int:
        with self.connection() as db:
            row = db.execute(
                """WITH ranked AS (
                    SELECT j.job_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY j.provider_app_id, j.provider_instance_id
                            ORDER BY CASE
                                WHEN d.state = 'dispatching' THEN 0
                                WHEN d.state IN ('reconciling', 'provider_owned') THEN 1
                                ELSE 2 END,
                                j.created_at, j.job_id
                        ) AS lane_rank
                    FROM connect_attachment_jobs AS j
                    JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                    WHERE j.protocol_version = 2
                      AND j.status IN ('requested', 'accepted', 'processing')
                      AND d.state IN (
                          'waiting', 'dispatching', 'reconciling', 'provider_owned'
                      )
                      AND (
                          d.automation_paused_at IS NULL
                          OR d.state IN ('dispatching', 'reconciling', 'provider_owned')
                      )
                )
                SELECT lane_rank - 1 AS queue_ahead
                FROM ranked WHERE job_id = ?""",
                (job_id,),
            ).fetchone()
        return int(row["queue_ahead"]) if row else 0

    def connect_queue_wakeups(
        self, *, now: datetime | None = None
    ) -> tuple[tuple[str, datetime], ...]:
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        with self.connection() as db:
            head_rows = db.execute(
                """WITH ranked AS (
                    SELECT j.job_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY j.provider_app_id, j.provider_instance_id
                            ORDER BY CASE
                                WHEN d.state = 'dispatching' THEN 0
                                WHEN d.state IN ('reconciling', 'provider_owned') THEN 1
                                ELSE 2 END,
                                j.created_at, j.job_id
                        ) AS lane_rank,
                        d.state, d.next_attempt_at, d.automation_paused_at
                    FROM connect_attachment_jobs AS j
                    JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                    WHERE j.protocol_version = 2
                      AND j.status IN ('requested', 'accepted', 'processing')
                      AND d.state IN (
                          'waiting', 'dispatching', 'reconciling', 'provider_owned'
                      )
                      AND (
                          d.automation_paused_at IS NULL
                          OR d.state IN ('dispatching', 'reconciling', 'provider_owned')
                      )
                )
                SELECT job_id, state, next_attempt_at FROM ranked
                WHERE lane_rank = 1
                  AND (
                      automation_paused_at IS NULL
                      OR state IN ('dispatching', 'reconciling', 'provider_owned')
                  )"""
            ).fetchall()
            deadline_rows = db.execute(
                """SELECT j.job_id, d.admission_deadline
                FROM connect_attachment_jobs AS j
                JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                WHERE j.protocol_version = 2
                  AND j.status = 'requested'
                  AND d.state = 'waiting'
                  AND d.submission_possible = 0
                  AND d.automation_paused_at IS NULL"""
            ).fetchall()

        candidates: list[tuple[str, datetime]] = []
        for row in head_rows:
            value = row["next_attempt_at"]
            if row["state"] == "dispatching" or value is None:
                candidates.append((str(row["job_id"]), observed_at))
                continue
            candidate = datetime.fromisoformat(str(value))
            if candidate.tzinfo is None:
                raise RuntimeError("Connect queue wakeup time is missing its timezone")
            candidates.append((str(row["job_id"]), candidate.astimezone(UTC)))
        for row in deadline_rows:
            candidate = datetime.fromisoformat(str(row["admission_deadline"]))
            if candidate.tzinfo is None:
                raise RuntimeError("Connect queue deadline is missing its timezone")
            candidates.append((str(row["job_id"]), candidate.astimezone(UTC)))
        return tuple(candidates)

    def due_connect_lane_heads(
        self,
        *,
        now: datetime | None = None,
        limit: int = CONNECT_QUEUE_MAX_JOBS,
    ) -> tuple[ConnectJob, ...]:
        if isinstance(limit, bool) or not 1 <= limit <= CONNECT_QUEUE_MAX_JOBS:
            raise ValueError(
                f"Connect queue pump limit must be between 1 and {CONNECT_QUEUE_MAX_JOBS}"
            )
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_waiting_connect_jobs_transaction(db, stamp)
            rows = db.execute(
                """WITH ranked AS (
                    SELECT j.job_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY j.provider_app_id, j.provider_instance_id
                            ORDER BY CASE
                                WHEN d.state = 'dispatching' THEN 0
                                WHEN d.state IN ('reconciling', 'provider_owned') THEN 1
                                ELSE 2 END,
                                j.created_at, j.job_id
                        ) AS lane_rank,
                        d.state,
                        d.next_attempt_at,
                        d.automation_paused_at
                    FROM connect_attachment_jobs AS j
                    JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                    WHERE j.protocol_version = 2
                      AND j.status IN ('requested', 'accepted', 'processing')
                      AND d.state IN (
                          'waiting', 'dispatching', 'reconciling', 'provider_owned'
                      )
                      AND (
                          d.automation_paused_at IS NULL
                          OR d.state IN ('dispatching', 'reconciling', 'provider_owned')
                      )
                )
                SELECT j.*
                FROM ranked AS r
                JOIN connect_attachment_jobs AS j ON j.job_id = r.job_id
                WHERE r.lane_rank = 1
                  AND (
                      r.automation_paused_at IS NULL
                      OR r.state IN ('dispatching', 'reconciling', 'provider_owned')
                  )
                  AND (
                      r.state = 'dispatching'
                      OR r.next_attempt_at IS NULL
                      OR aware_iso_epoch(r.next_attempt_at) <= aware_iso_epoch(?)
                  )
                ORDER BY j.created_at, j.job_id
                LIMIT ?""",
                (stamp, limit),
            ).fetchall()
        return tuple(self._connect_job(row) for row in rows)

    def defer_connect_job(
        self,
        *,
        job_id: str,
        expected_dispatch_state: str,
        next_dispatch_state: str,
        error_code: str,
        error_message: str,
        delay_seconds: int,
        pause_automation_deadline: bool = False,
        pause_linked_automation_fires: bool = False,
        now: datetime | None = None,
    ) -> ConnectDispatch:
        if expected_dispatch_state not in {
            "dispatching",
            "reconciling",
            "provider_owned",
        }:
            raise ValueError("Connect retry expected state is invalid")
        if next_dispatch_state not in {"waiting", "reconciling", "provider_owned"}:
            raise ValueError("Connect retry next state is invalid")
        if isinstance(delay_seconds, bool) or not 0 <= delay_seconds <= 30:
            raise ValueError("Connect retry delay must be between 0 and 30 seconds")
        if type(pause_automation_deadline) is not bool:
            raise ValueError("Connect automation pause flag is invalid")
        if type(pause_linked_automation_fires) is not bool:
            raise ValueError("Connect linked automation pause flag is invalid")
        if pause_linked_automation_fires and not pause_automation_deadline:
            raise ValueError("Linked automation fires require a paused dispatch deadline")
        code = error_code.encode("utf-8")[:MAX_CONNECT_DISPATCH_ERROR_CODE_BYTES].decode(
            "utf-8", errors="ignore"
        )
        message = error_message.encode("utf-8")[:MAX_CONNECT_DISPATCH_ERROR_MESSAGE_BYTES].decode(
            "utf-8", errors="ignore"
        )
        if not code or not message:
            raise ValueError("Connect retry diagnostics cannot be empty")
        observed_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = observed_at.isoformat()
        next_attempt_at = (observed_at + timedelta(seconds=delay_seconds)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT j.status, d.*
                FROM connect_attachment_jobs AS j
                JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                WHERE j.job_id = ?""",
                (job_id,),
            ).fetchone()
            if row is None or row["state"] != expected_dispatch_state:
                raise RuntimeError("Connect retry lost its expected dispatch-state race")
            if row["status"] not in {"requested", "accepted", "processing"}:
                raise RuntimeError("Only active Connect jobs can be deferred")
            if next_dispatch_state == "waiting" and (
                row["status"] != "requested" or row["highest_provider_state"] != "requested"
            ):
                raise RuntimeError("Provider-owned Connect work cannot return to waiting")
            if next_dispatch_state == "provider_owned" and row["status"] == "requested":
                raise RuntimeError("Requested Connect work cannot become provider-owned")
            if next_dispatch_state == "waiting":
                deadline = datetime.fromisoformat(str(row["admission_deadline"]))
                if deadline.tzinfo is None:
                    raise RuntimeError("Connect admission deadline must include a timezone")
                if deadline < datetime.fromisoformat(next_attempt_at):
                    next_attempt_at = deadline.astimezone(UTC).isoformat()
            cursor = db.execute(
                """UPDATE connect_job_dispatch SET
                    state = ?,
                    reconciliation_failure_count = reconciliation_failure_count + CASE
                        WHEN ? IN ('reconciling', 'provider_owned') THEN 1 ELSE 0 END,
                    next_attempt_at = ?,
                    submission_possible = CASE WHEN ? = 'waiting' THEN 0 ELSE 1 END,
                    automation_paused_at = CASE WHEN ?
                        THEN COALESCE(automation_paused_at, ?)
                        ELSE automation_paused_at END,
                    last_error_code = ?, last_error_message = ?, updated_at = ?
                WHERE job_id = ? AND state = ?""",
                (
                    next_dispatch_state,
                    next_dispatch_state,
                    next_attempt_at,
                    next_dispatch_state,
                    int(pause_automation_deadline),
                    stamp,
                    code,
                    message,
                    stamp,
                    job_id,
                    expected_dispatch_state,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Connect retry lost its expected dispatch-state race")
            if pause_linked_automation_fires:
                _pause_linked_automation_fires(db, job_id=job_id, stamp=stamp)
            if next_dispatch_state == "waiting":
                self._expire_waiting_connect_jobs_transaction(db, stamp)
            updated = db.execute(
                "SELECT * FROM connect_job_dispatch WHERE job_id = ?", (job_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Deferred Connect job is missing dispatch state")
        return self._connect_dispatch(updated)

    @staticmethod
    def _expire_waiting_connect_jobs_transaction(
        db: sqlite3.Connection, stamp: str
    ) -> tuple[str, ...]:
        rows = db.execute(
            """SELECT d.job_id
            FROM connect_job_dispatch AS d
            JOIN connect_attachment_jobs AS j ON j.job_id = d.job_id
            WHERE j.protocol_version = 2
              AND j.status = 'requested'
              AND d.state = 'waiting'
              AND d.submission_possible = 0
              AND d.automation_paused_at IS NULL
              AND aware_iso_epoch(d.admission_deadline) <= aware_iso_epoch(?)
            ORDER BY d.admission_deadline, d.job_id""",
            (stamp,),
        ).fetchall()
        job_ids = tuple(str(row["job_id"]) for row in rows)
        for job_id in job_ids:
            db.execute(
                """UPDATE connect_attachment_jobs
                SET status = 'failed', error_code = 'connect_queue_deadline_exceeded',
                    error_message = 'The provider queue admission deadline expired.',
                    error_retryable = 0, updated_at = ?
                WHERE job_id = ? AND status = 'requested'""",
                (stamp, job_id),
            )
            db.execute(
                """UPDATE connect_job_dispatch
                SET state = 'terminal', next_attempt_at = NULL, updated_at = ?
                WHERE job_id = ? AND state = 'waiting' AND submission_possible = 0""",
                (stamp, job_id),
            )
        return job_ids

    def expire_waiting_connect_jobs(self, *, now: datetime | None = None) -> tuple[str, ...]:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job_ids = self._expire_waiting_connect_jobs_transaction(db, stamp)
        return job_ids

    def claim_connect_lane_head(
        self,
        *,
        provider_app_id: str,
        provider_instance_id: str,
        expected_job_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ConnectJob, ConnectDispatch] | None:
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_waiting_connect_jobs_transaction(db, stamp)
            row = db.execute(
                """SELECT j.*, d.state AS claim_dispatch_state,
                    d.submission_possible AS claim_submission_possible,
                    CASE WHEN d.next_attempt_at IS NULL
                              OR aware_iso_epoch(d.next_attempt_at) <= aware_iso_epoch(?)
                         THEN 1 ELSE 0 END AS claim_is_due
                FROM connect_attachment_jobs AS j
                JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
                WHERE j.protocol_version = 2
                  AND j.provider_app_id = ? AND j.provider_instance_id = ?
                  AND j.status IN ('requested', 'accepted', 'processing')
                  AND d.state IN ('waiting', 'dispatching', 'reconciling', 'provider_owned')
                  AND (
                      d.automation_paused_at IS NULL
                      OR d.state IN ('dispatching', 'reconciling', 'provider_owned')
                  )
                ORDER BY CASE
                    WHEN d.state = 'dispatching' THEN 0
                    WHEN d.state IN ('reconciling', 'provider_owned') THEN 1
                    ELSE 2 END,
                    j.created_at, j.job_id
                LIMIT 1""",
                (stamp, provider_app_id, provider_instance_id),
            ).fetchone()
            if row is None:
                return None
            job_id = str(row["job_id"])
            if expected_job_id is not None and job_id != expected_job_id:
                return None
            if row["claim_dispatch_state"] != "dispatching" and not bool(row["claim_is_due"]):
                return None
            eligible = removal.CONTENT.message_available(db, str(row["message_id"]))
            if (not eligible and row["claim_dispatch_state"] == "waiting"
                    and not bool(row["claim_submission_possible"])):
                return None
            db.execute(
                """UPDATE connect_job_dispatch
                SET state = CASE
                        WHEN state = 'dispatching' THEN 'reconciling'
                        WHEN state = 'waiting' THEN 'dispatching'
                        ELSE state
                    END,
                    attempt_count = attempt_count + CASE
                        WHEN state = 'waiting' THEN 1
                        ELSE 0
                    END,
                    submission_possible = CASE
                        WHEN state IN ('waiting', 'dispatching') THEN 1
                        ELSE submission_possible
                    END,
                    next_attempt_at = NULL, updated_at = ?
                WHERE job_id = ?""",
                (stamp, job_id),
            )
            dispatch_row = db.execute(
                "SELECT * FROM connect_job_dispatch WHERE job_id = ?", (job_id,)
            ).fetchone()
            job_row = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if dispatch_row is None or job_row is None:
            raise RuntimeError("Claimed Connect job is missing dispatch state")
        dispatch_values = dict(dispatch_row)
        dispatch_values["source_available"] = bool(dispatch_row["source_available"]) and eligible
        return self._connect_job(job_row), self._connect_dispatch(dispatch_values)

    @staticmethod
    def completed_connect_warnings(job: ConnectJob) -> list[dict[str, str]]:
        if (
            job.status != "completed"
            or job.output_artifact_id is None
            or job.output_media_type != "application/vnd.local-connect.document-summary+json"
            or job.output_byte_size is None
            or job.output_sha256 is None
            or job.summary_version is None
            or job.summary_text is None
            or job.warnings_json is None
        ):
            raise RuntimeError("Completed Connect job is missing its durable result")
        try:
            warnings = json.loads(job.warnings_json)
        except (json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError("Completed Connect job warnings are invalid") from exc
        if not isinstance(warnings, list) or any(
            not isinstance(warning, dict)
            or set(warning) != {"code", "message"}
            or not isinstance(warning["code"], str)
            or not isinstance(warning["message"], str)
            for warning in warnings
        ):
            raise RuntimeError("Completed Connect job warnings are invalid")
        content = {
            "summary_version": job.summary_version,
            "text": job.summary_text,
            "warnings": warnings,
            "input_artifact": {
                "artifact_id": job.input_artifact_id,
                "media_type": job.input_media_type,
                "byte_size": job.input_byte_size,
                "sha256": job.input_sha256,
            },
        }
        encoded = json.dumps(content, separators=(",", ":"), ensure_ascii=False).encode()
        if (
            len(encoded) != job.output_byte_size
            or hashlib.sha256(encoded).hexdigest() != job.output_sha256
        ):
            raise RuntimeError("Completed Connect job failed its integrity check")
        return warnings

    @staticmethod
    def completed_connect_outputs(job: ConnectJob) -> tuple[ConnectOutput, ...]:
        if job.status != "completed" or job.protocol_version != 2 or job.result_json is None:
            raise RuntimeError("Completed Connect v2 job is missing its durable result")
        return _decode_generic_result(job.result_json)

    @staticmethod
    def canonical_connect_parameters(value: object) -> dict[str, str | int | bool]:
        return _canonical_v2_parameters(value)

    def connect_job_parameters(self, job: ConnectJob) -> dict[str, str | int | bool]:
        if (
            job.protocol_version != 2
            or job.provider_app_id is None
            or job.provider_app_version is None
            or job.provider_instance_id is None
            or job.input_display_name is None
            or job.source_app_id is None
            or job.request_json is None
        ):
            raise RuntimeError("Connect v2 job is missing its durable request")
        try:
            dispatch = self.connect_dispatch(job.job_id)
            if dispatch is None:
                raise ValueError("Missing dispatch authority")
            fingerprint = _validate_v2_request_record(
                job.request_json,
                job_id=job.job_id,
                capability_id=job.capability_id,
                capability_version=job.capability_version,
                provider_app_id=job.provider_app_id,
                provider_app_version=job.provider_app_version,
                provider_instance_id=job.provider_instance_id,
                input_artifact_id=job.input_artifact_id,
                input_media_type=job.input_media_type,
                input_byte_size=job.input_byte_size,
                input_sha256=job.input_sha256,
                input_display_name=job.input_display_name,
                source_app_id=job.source_app_id,
                required_manifest_features=dispatch.required_manifest_features,
            )
            request = _decode_v2_request(job.request_json)
            parameters = _canonical_v2_parameters(request.get("parameters"))
        except ValueError as exc:
            raise RuntimeError("Connect v2 job has an invalid durable request") from exc
        if fingerprint != job.invocation_fingerprint:
            raise RuntimeError("Connect v2 job has an invalid durable request")
        return parameters

    def active_connect_job(
        self,
        *,
        message_id: str,
        part_id: str,
        capability_id: str,
        capability_version: str,
        protocol_version: int = 1,
        provider_app_id: str | None = None,
        provider_app_version: str | None = None,
        provider_instance_id: str | None = None,
        request_json: bytes | None = None,
        required_manifest_features: tuple[str, ...] = (),
    ) -> ConnectJob | None:
        invocation_fingerprint = _lookup_invocation_fingerprint(
            protocol_version=protocol_version,
            capability_id=capability_id,
            capability_version=capability_version,
            provider_app_id=provider_app_id,
            provider_app_version=provider_app_version,
            provider_instance_id=provider_instance_id,
            request_json=request_json,
            required_manifest_features=required_manifest_features,
        )
        with self.connection() as db:
            row = db.execute(
                """SELECT * FROM connect_attachment_jobs
                WHERE message_id = ? AND part_id = ?
                  AND capability_id = ? AND capability_version = ?
                  AND protocol_version = ?
                  AND invocation_fingerprint = ?
                  AND status IN ('requested', 'accepted', 'processing')
                ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (
                    message_id,
                    part_id,
                    capability_id,
                    capability_version,
                    protocol_version,
                    invocation_fingerprint,
                ),
            ).fetchone()
        return self._connect_job(row) if row else None

    def completed_connect_job(
        self,
        *,
        message_id: str,
        part_id: str,
        capability_id: str,
        capability_version: str,
        protocol_version: int = 1,
        provider_app_id: str | None = None,
        provider_app_version: str | None = None,
        provider_instance_id: str | None = None,
        request_json: bytes | None = None,
        required_manifest_features: tuple[str, ...] = (),
    ) -> ConnectJob | None:
        invocation_fingerprint = _lookup_invocation_fingerprint(
            protocol_version=protocol_version,
            capability_id=capability_id,
            capability_version=capability_version,
            provider_app_id=provider_app_id,
            provider_app_version=provider_app_version,
            provider_instance_id=provider_instance_id,
            request_json=request_json,
            required_manifest_features=required_manifest_features,
        )
        with self.connection() as db:
            row = db.execute(
                """SELECT * FROM connect_attachment_jobs
                WHERE message_id = ? AND part_id = ?
                  AND capability_id = ? AND capability_version = ?
                  AND protocol_version = ?
                  AND invocation_fingerprint = ?
                  AND status = 'completed'
                ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (
                    message_id,
                    part_id,
                    capability_id,
                    capability_version,
                    protocol_version,
                    invocation_fingerprint,
                ),
            ).fetchone()
        return self._connect_job(row) if row else None

    def create_connect_job(
        self,
        *,
        job_id: str,
        message_id: str,
        part_id: str,
        capability_id: str,
        capability_version: str,
        provider_app_id: str,
        provider_instance_id: str,
        input_artifact_id: str,
        input_media_type: str,
        input_byte_size: int,
        input_sha256: str,
        protocol_version: int = 1,
        provider_app_version: str | None = None,
        input_display_name: str | None = None,
        source_app_id: str | None = None,
        request_json: bytes | None = None,
        required_manifest_features: tuple[str, ...] = (),
        selection: connect.DiscoveredCapability | None = None,
        capability_produces: tuple[str, ...] = (),
        capability_external_effects: bool = False,
        capability_confirmation_required: bool = False,
        now: datetime | None = None,
    ) -> ConnectJob:
        required_manifest_features = connect.validate_manifest_features(required_manifest_features)
        if selection is not None and (
            selection.acknowledged_manifest_features != required_manifest_features
        ):
            raise ValueError("Selection and feature requirement disagree")
        features_json = json.dumps(list(required_manifest_features), separators=(",", ":"))
        selection_json = encode_selection(selection) if selection is not None else None
        if protocol_version not in {1, 2}:
            raise ValueError("Connect protocol version is unsupported")
        if type(capability_external_effects) is not bool or type(
            capability_confirmation_required
        ) is not bool:
            raise ValueError("Connect capability authority is invalid")
        if protocol_version == 1:
            if (
                request_json is not None
                or required_manifest_features
                or selection is not None
                or capability_produces
                or capability_external_effects
                or capability_confirmation_required
            ):
                raise ValueError("Connect v1 jobs cannot store a v2 request")
            invocation_fingerprint = "v1"
            capability_produces_json = "[]"
        else:
            if (
                not provider_app_version
                or not input_display_name
                or not source_app_id
                or request_json is None
            ):
                raise ValueError("Connect v2 job provenance is incomplete")
            capability_produces_json = _encode_connect_capability_produces(
                capability_produces
            )
            invocation_fingerprint = _validate_v2_request_record(
                request_json,
                job_id=job_id,
                capability_id=capability_id,
                capability_version=capability_version,
                provider_app_id=provider_app_id,
                provider_app_version=provider_app_version,
                provider_instance_id=provider_instance_id,
                input_artifact_id=input_artifact_id,
                input_media_type=input_media_type,
                input_byte_size=input_byte_size,
                input_sha256=input_sha256,
                input_display_name=input_display_name,
                source_app_id=source_app_id,
                required_manifest_features=required_manifest_features,
            )
        if selection is not None:
            parameters = _canonical_v2_parameters(
                _decode_v2_request(request_json).get("parameters")
            )
            if connect.validate_capability_parameters(selection, parameters) != parameters:
                raise ValueError("Selection does not match durable request")
        created_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = created_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                raise KeyError((message_id, part_id))
            if (
                db.execute(
                    """SELECT 1 FROM message_attachments
                WHERE message_id = ? AND part_id = ?""",
                    (message_id, part_id),
                ).fetchone()
                is None
            ):
                raise KeyError((message_id, part_id))
            if protocol_version == 2:
                self._expire_waiting_connect_jobs_transaction(db, stamp)
                existing = db.execute(
                    """SELECT * FROM connect_attachment_jobs
                    WHERE message_id = ? AND part_id = ?
                      AND protocol_version = 2 AND invocation_fingerprint = ?
                      AND status IN ('requested', 'accepted', 'processing')
                    ORDER BY created_at, job_id LIMIT 1""",
                    (message_id, part_id, invocation_fingerprint),
                ).fetchone()
                if existing is not None:
                    if existing["job_id"] == job_id:
                        raise sqlite3.IntegrityError("Connect job identity already exists")
                    return self._connect_job(existing)
                lane_size = db.execute(
                    """SELECT COUNT(*)
                    FROM connect_attachment_jobs AS job
                    JOIN connect_job_dispatch AS dispatch ON dispatch.job_id = job.job_id
                    WHERE job.protocol_version = 2
                      AND job.provider_app_id = ? AND job.provider_instance_id = ?
                      AND job.status IN ('requested', 'accepted', 'processing')
                      AND dispatch.state IN (
                        'waiting', 'dispatching', 'reconciling', 'provider_owned'
                      )
                      AND (
                        dispatch.automation_paused_at IS NULL
                        OR dispatch.state IN ('dispatching', 'reconciling', 'provider_owned')
                      )""",
                    (provider_app_id, provider_instance_id),
                ).fetchone()[0]
                if int(lane_size) >= CONNECT_QUEUE_MAX_JOBS:
                    raise ConnectQueueFull("Connect provider queue is full")
            db.execute(
                """INSERT INTO connect_attachment_jobs(
                    job_id, message_id, part_id, protocol_version,
                    capability_id, capability_version,
                    provider_app_id, provider_app_version, provider_instance_id,
                    invocation_fingerprint,
                    input_artifact_id, input_media_type, input_byte_size, input_sha256,
                    input_display_name, source_app_id, request_json, status,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', ?, ?
                )""",
                (
                    job_id,
                    message_id,
                    part_id,
                    protocol_version,
                    capability_id,
                    capability_version,
                    provider_app_id,
                    provider_app_version,
                    provider_instance_id,
                    invocation_fingerprint,
                    input_artifact_id,
                    input_media_type,
                    input_byte_size,
                    input_sha256,
                    input_display_name,
                    source_app_id,
                    request_json,
                    stamp,
                    stamp,
                ),
            )
            if protocol_version == 2:
                db.execute(
                    """INSERT INTO connect_job_dispatch(
                        job_id, state, admission_deadline, submission_possible,
                        source_available, capability_external_effects,
                        capability_confirmation_required, capability_authority_known,
                        capability_produces_json, required_manifest_features_json,
                        selection_json,
                        highest_provider_state,
                        created_at, updated_at
                    ) VALUES (?, 'waiting', ?, 0, 1, ?, ?, 1, ?, ?, ?, 'requested', ?, ?)""",
                    (
                        job_id,
                        (created_at + CONNECT_QUEUE_ADMISSION_WINDOW).isoformat(),
                        int(capability_external_effects),
                        int(capability_confirmation_required),
                        capability_produces_json,
                        features_json,
                        selection_json,
                        stamp,
                        stamp,
                    ),
                )
            row = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("Connect job was not readable after creation")
        return self._connect_job(row)

    def transition_connect_job(
        self,
        *,
        job_id: str,
        expected_state: str,
        next_state: str,
        provider_app_id: str,
        provider_instance_id: str,
        result: dict[str, object] | None = None,
        error: dict[str, object] | None = None,
    ) -> ConnectJob:
        allowed = {
            "requested": {"accepted", "processing", "completed", "failed"},
            "accepted": {"processing", "completed", "failed"},
            "processing": {"completed", "failed"},
        }
        if next_state not in allowed.get(expected_state, set()):
            raise ValueError(f"Invalid Connect job transition: {expected_state} -> {next_state}")
        if next_state == "completed":
            if result is None or error is not None:
                raise ValueError("Completed Connect jobs require only a result")
        elif next_state == "failed":
            if error is None or result is not None:
                raise ValueError("Failed Connect jobs require only an error")
        elif result is not None or error is not None:
            raise ValueError("Active Connect jobs cannot contain terminal data")

        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if current is None or current["status"] != expected_state:
                raise RuntimeError("Connect job transition lost its expected-state race")
            current_job = self._connect_job(current)
            target_available = _connect_source_available(db, current_job)
            if current_job.protocol_version == 2 and (
                current_job.provider_app_id != provider_app_id
                or current_job.provider_instance_id != provider_instance_id
            ):
                raise ValueError("Connect v2 provider provenance cannot change")
            dispatch_before = None
            if current_job.protocol_version == 2:
                dispatch_before = db.execute(
                    "SELECT * FROM connect_job_dispatch WHERE job_id = ?", (job_id,)
                ).fetchone()
                if dispatch_before is None:
                    raise RuntimeError("Connect job transition is missing dispatch state")
            certificate_job = bool(
                current_job.protocol_version == 2
                and current_job.capability_id == CERTIFICATE_CAPABILITY_ID
            )
            certificate_outcome: str | None = None
            if next_state == "completed" and current_job.protocol_version == 1:
                assert result is not None
                output = result.get("output") if isinstance(result.get("output"), dict) else None
                if output is None:
                    raise ValueError("Completed Connect job result is invalid")
                warnings = output.get("warnings")
                if not isinstance(warnings, list):
                    raise ValueError("Completed Connect job warnings are invalid")
                values = (
                    output.get("artifact_id"),
                    output.get("media_type"),
                    output.get("byte_size"),
                    output.get("sha256"),
                    output.get("summary_version"),
                    output.get("text"),
                    json.dumps(warnings, separators=(",", ":"), ensure_ascii=False),
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            elif next_state == "completed":
                assert result is not None
                result_json, result_metadata_json = _encode_generic_result(result)
                values = (None,) * 7 + (
                    result_json,
                    result_metadata_json,
                    None,
                    None,
                    None,
                )
                if certificate_job:
                    try:
                        if current_job.capability_version != CERTIFICATE_CAPABILITY_VERSION:
                            raise CertificateResultInvalid(
                                "certificate capability version is unsupported"
                            )
                        outputs = _validate_generic_result(result)
                        if (
                            len(outputs) != 1
                            or outputs[0].media_type != CERTIFICATE_RESULT_MEDIA_TYPE
                        ):
                            raise CertificateResultInvalid(
                                "certificate result output is invalid"
                            )
                        certificate_result = _validate_certificate_record(
                            outputs[0].payload,
                            input_sha256=current_job.input_sha256,
                            input_byte_size=current_job.input_byte_size,
                            input_display_name=current_job.input_display_name,
                        )
                        _persist_certificate_projection(
                            db,
                            job=current_job,
                            result=certificate_result,
                            stamp=stamp,
                        )
                        certificate_outcome = "valid"
                    except CertificateResultConflict:
                        certificate_outcome = "conflict"
                    except CertificateResultInvalid:
                        certificate_outcome = "invalid"
            elif next_state == "failed":
                assert error is not None
                values = (None,) * 9 + (
                    error.get("code"),
                    error.get("message"),
                    int(bool(error.get("retryable"))),
                )
            else:
                values = (None,) * 12
            terminal_job = None
            if next_state in {"completed", "failed"}:
                terminal_job = ConnectJob(
                    **{
                        **dict(current),
                        "provider_app_id": provider_app_id,
                        "provider_instance_id": provider_instance_id,
                        "status": next_state,
                        "output_artifact_id": values[0],
                        "output_media_type": values[1],
                        "output_byte_size": values[2],
                        "output_sha256": values[3],
                        "summary_version": values[4],
                        "summary_text": values[5],
                        "warnings_json": values[6],
                        "result_json": values[7],
                        "result_metadata_json": values[8],
                        "error_code": values[9],
                        "error_message": values[10],
                        "error_retryable": values[11],
                        "updated_at": stamp,
                    }
                )
                if next_state == "completed" and terminal_job.protocol_version == 1:
                    try:
                        self.completed_connect_warnings(terminal_job)
                    except RuntimeError as exc:
                        raise ValueError("Completed Connect job result failed validation") from exc
            deferred_interactive_fire = bool(
                terminal_job is not None
                and dispatch_before is not None
                and not bool(dispatch_before["source_available"])
                and db.execute(
                    """SELECT 1 FROM automation_fires AS fire
                    WHERE fire.job_id = ? AND fire.state = 'entitlement_paused'
                      AND (
                        EXISTS (
                          SELECT 1 FROM connect_job_dispatch AS dispatch
                          WHERE dispatch.job_id = ?
                            AND dispatch.interactive_authorized_at IS NOT NULL
                        )
                        OR NOT EXISTS (
                          SELECT 1 FROM automation_fire_attempts AS attempt
                          WHERE attempt.dispatch_request_id = ?
                        )
                      )
                    LIMIT 1""",
                    (job_id, job_id, job_id),
                ).fetchone()
                is not None
            )
            discard_terminal = bool(
                terminal_job is not None
                and not certificate_job
                and dispatch_before is not None
                and not bool(dispatch_before["source_available"])
                and (not deferred_interactive_fire or not target_available)
            )
            if discard_terminal:
                fire_state = "completed" if next_state == "completed" else "failed"
                fire_reason = (
                    "connect_completed"
                    if next_state == "completed"
                    else str((error or {}).get("code") or "connect_failed")[:128]
                )
                db.execute(
                    """UPDATE automation_fires SET
                        state = ?, state_version = state_version + 1, reason = ?,
                        pending_since = NULL, updated_at = ?
                    WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')""",
                    (fire_state, fire_reason, stamp, job_id),
                )
                cursor = db.execute(
                    "DELETE FROM connect_attachment_jobs WHERE job_id = ? AND status = ?",
                    (job_id, expected_state),
                )
            else:
                cursor = db.execute(
                    """UPDATE connect_attachment_jobs SET
                        provider_app_id = ?, provider_instance_id = ?, status = ?,
                        output_artifact_id = ?, output_media_type = ?, output_byte_size = ?,
                        output_sha256 = ?, summary_version = ?, summary_text = ?, warnings_json = ?,
                        result_json = ?, result_metadata_json = ?,
                        error_code = ?, error_message = ?,
                        error_retryable = ?, updated_at = ?
                    WHERE job_id = ? AND status = ?""",
                    (
                        provider_app_id,
                        provider_instance_id,
                        next_state,
                        *values,
                        stamp,
                        job_id,
                        expected_state,
                    ),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("Connect job transition lost its expected-state race")
            if current_job.protocol_version == 2 and not discard_terminal:
                dispatch_state = (
                    "provider_owned" if next_state in {"accepted", "processing"} else "terminal"
                )
                dispatch_cursor = db.execute(
                    """UPDATE connect_job_dispatch SET
                        state = ?,
                        submission_possible = CASE
                            WHEN ? IN ('accepted', 'processing', 'completed') THEN 1
                            ELSE submission_possible END,
                        highest_provider_state = CASE
                            WHEN ? = 'processing' THEN 'processing'
                            WHEN ? = 'accepted' AND highest_provider_state = 'requested'
                                THEN 'accepted'
                            ELSE highest_provider_state END,
                        reconciliation_failure_count = CASE
                            WHEN ? IN ('accepted', 'processing') THEN 0
                            ELSE reconciliation_failure_count END,
                        last_error_code = CASE
                            WHEN ? IN ('accepted', 'processing') THEN NULL
                            ELSE last_error_code END,
                        last_error_message = CASE
                            WHEN ? IN ('accepted', 'processing') THEN NULL
                            ELSE last_error_message END,
                        next_attempt_at = NULL, updated_at = ?
                    WHERE job_id = ?""",
                    (
                        dispatch_state,
                        next_state,
                        next_state,
                        next_state,
                        next_state,
                        next_state,
                        next_state,
                        stamp,
                        job_id,
                    ),
                )
                if dispatch_cursor.rowcount != 1:
                    raise RuntimeError("Connect job transition is missing dispatch state")
            if certificate_outcome is not None:
                if certificate_outcome == "valid":
                    db.execute(
                        """UPDATE automation_fires SET state = 'completed',
                            state_version = state_version + 1, reason = 'connect_completed',
                            pending_since = NULL, updated_at = ?
                        WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')""",
                        (stamp, job_id),
                    )
                else:
                    reason = (
                        "CERTIFICATE_RESULT_CONFLICT"
                        if certificate_outcome == "conflict"
                        else "CERTIFICATE_RESULT_INVALID"
                    )
                    db.execute(
                        """UPDATE automation_fires SET state = 'failed',
                            state_version = state_version + 1, reason = ?,
                            pending_since = NULL, updated_at = ?
                        WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')""",
                        (reason, stamp, job_id),
                    )
            if certificate_outcome is not None and terminal_job is not None:
                failure_reason = None
                if certificate_outcome != "valid":
                    failure_reason = (
                        "CERTIFICATE_RESULT_CONFLICT"
                        if certificate_outcome == "conflict"
                        else "CERTIFICATE_RESULT_INVALID"
                    )
                settled_source_less_certificate = (
                    _discard_settled_source_less_certificate_job(
                        db,
                        job_id=job_id,
                        failure_reason=failure_reason,
                        stamp=stamp,
                    )
                )
            else:
                settled_source_less_certificate = False
            if settled_source_less_certificate:
                discard_terminal = True
            row = None
            if not discard_terminal:
                row = db.execute(
                    "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
        if discard_terminal:
            assert terminal_job is not None
            return terminal_job
        if row is None:
            raise RuntimeError("Connect job was not readable after transition")
        return self._connect_job(row)

    def reconcile_certificate_completed_replay(
        self,
        *,
        job_id: str,
        provider_app_id: str,
        provider_instance_id: str,
        result: dict[str, object],
    ) -> ConnectJob:
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if current is None:
                raise RuntimeError("Certificate replay job is missing")
            job = self._connect_job(current)
            if (
                job.protocol_version != 2
                or job.capability_id != CERTIFICATE_CAPABILITY_ID
                or job.status != "completed"
            ):
                raise RuntimeError("Certificate replay job is not a completed certificate job")
            if (
                job.provider_app_id != provider_app_id
                or job.provider_instance_id != provider_instance_id
            ):
                raise ValueError("Connect v2 provider provenance cannot change")

            parents = db.execute(
                "SELECT * FROM certificate_records WHERE connect_job_id = ?",
                (job_id,),
            ).fetchall()
            dispatch = db.execute(
                "SELECT last_error_code FROM connect_job_dispatch WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if dispatch is None:
                raise RuntimeError("Certificate replay job is missing dispatch state")
            if len(parents) > 1:
                raise RuntimeError("Completed certificate job has multiple durable projections")
            if not parents:
                encoded_replay, _metadata = _encode_generic_result(result)
                replay_conflicts = (
                    dispatch["last_error_code"] == "CERTIFICATE_RESULT_CONFLICT"
                    or job.result_json != encoded_replay
                )
                if not replay_conflicts:
                    db.execute(
                        """UPDATE automation_fires SET state = 'failed',
                            state_version = state_version + 1,
                            reason = 'CERTIFICATE_RESULT_INVALID',
                            pending_since = NULL, updated_at = ?
                        WHERE job_id = ?
                            AND state IN ('submitted', 'entitlement_paused')""",
                        (stamp, job_id),
                    )
                    unsettled = db.execute(
                        """SELECT 1 FROM automation_fires WHERE job_id = ?
                        AND NOT (
                            state = 'failed' AND reason = 'CERTIFICATE_RESULT_INVALID'
                        ) LIMIT 1""",
                        (job_id,),
                    ).fetchone()
                    if unsettled is not None:
                        raise RuntimeError(
                            "Certificate invalid replay could not settle its automation fires"
                        )
                    _discard_settled_source_less_certificate_job(
                        db,
                        job_id=job_id,
                        failure_reason="CERTIFICATE_RESULT_INVALID",
                        stamp=stamp,
                    )
                    return job
                if replay_conflicts:
                    fence = db.execute(
                        """UPDATE connect_job_dispatch SET last_error_code = ?,
                            last_error_message = ?, updated_at = ?
                        WHERE job_id = ?""",
                        (
                            "CERTIFICATE_RESULT_CONFLICT",
                            "completed certificate replay conflicts with stored evidence",
                            stamp,
                            job_id,
                        ),
                    )
                    if fence.rowcount != 1:
                        raise RuntimeError("Certificate replay conflict was not durably fenced")
                    db.execute(
                        """UPDATE automation_fires SET state = 'failed',
                            state_version = state_version + 1,
                            reason = 'CERTIFICATE_RESULT_CONFLICT',
                            pending_since = NULL, updated_at = ?
                        WHERE job_id = ? AND (
                            state IN ('completed', 'submitted', 'entitlement_paused')
                            OR (state = 'failed' AND reason = 'CERTIFICATE_RESULT_INVALID')
                        )""",
                        (stamp, job_id),
                    )
                    unsettled = db.execute(
                        """SELECT 1 FROM automation_fires WHERE job_id = ? AND (
                            state IN ('completed', 'submitted', 'entitlement_paused')
                            OR (state = 'failed' AND reason = 'CERTIFICATE_RESULT_INVALID')
                        ) LIMIT 1""",
                        (job_id,),
                    ).fetchone()
                    if unsettled is not None:
                        raise RuntimeError(
                            "Certificate replay conflict could not settle its automation fires"
                        )
                    _discard_settled_source_less_certificate_job(
                        db,
                        job_id=job_id,
                        failure_reason="CERTIFICATE_RESULT_CONFLICT",
                        stamp=stamp,
                    )
                    return job
                raise RuntimeError("Completed certificate job is missing its durable projection")

            outcome: str | None = None
            parent = parents[0]
            try:
                if job.capability_version != CERTIFICATE_CAPABILITY_VERSION:
                    raise CertificateResultInvalid("certificate capability version is unsupported")
                outputs = _validate_generic_result(result)
                if len(outputs) != 1 or outputs[0].media_type != CERTIFICATE_RESULT_MEDIA_TYPE:
                    raise CertificateResultInvalid("certificate result output is invalid")
                replay = _validate_certificate_record(
                    outputs[0].payload,
                    input_sha256=job.input_sha256,
                    input_byte_size=job.input_byte_size,
                    input_display_name=job.input_display_name,
                )
                if (
                    parent["result_sha256"] != replay.sha256
                    or bytes(parent["canonical_result_json"]) != replay.canonical_json
                ):
                    raise CertificateResultConflict(
                        "certificate result digest conflicts with prior evidence"
                    )
                _certificate_assert_projection(db, parent, replay.record)
            except CertificateResultConflict:
                outcome = "CERTIFICATE_RESULT_CONFLICT"
            except (CertificateResultInvalid, ValueError):
                outcome = "CERTIFICATE_RESULT_INVALID"

            prior_outcome = parent["terminal_replay_failure"]
            if (
                prior_outcome == "CERTIFICATE_RESULT_CONFLICT"
                or outcome == "CERTIFICATE_RESULT_CONFLICT"
            ):
                outcome = "CERTIFICATE_RESULT_CONFLICT"
            elif prior_outcome == "CERTIFICATE_RESULT_INVALID" and outcome is None:
                outcome = "CERTIFICATE_RESULT_INVALID"

            if outcome is not None:
                fence = db.execute(
                    """UPDATE certificate_records
                    SET terminal_replay_failure = ?, updated_at = ?
                    WHERE connect_job_id = ?""",
                    (outcome, stamp, job_id),
                )
                if fence.rowcount != 1:
                    raise RuntimeError("Certificate replay failure was not durably fenced")
                db.execute(
                    """UPDATE automation_fires SET state = 'failed',
                        state_version = state_version + 1, reason = ?,
                        pending_since = NULL, updated_at = ?
                    WHERE job_id = ? AND (
                        state IN ('completed', 'submitted', 'entitlement_paused')
                        OR (
                            ? = 'CERTIFICATE_RESULT_CONFLICT'
                            AND state = 'failed'
                            AND reason = 'CERTIFICATE_RESULT_INVALID'
                        )
                    )""",
                    (outcome, stamp, job_id, outcome),
                )
                existing = db.execute(
                    "SELECT state, reason FROM automation_fires WHERE job_id = ?", (job_id,)
                ).fetchall()
                if any(
                    fire["state"] in {"completed", "submitted", "entitlement_paused"}
                    or (
                        outcome == "CERTIFICATE_RESULT_CONFLICT"
                        and fire["state"] == "failed"
                        and fire["reason"] == "CERTIFICATE_RESULT_INVALID"
                    )
                    for fire in existing
                ):
                    raise RuntimeError("Certificate replay could not settle its automation fires")
                _discard_settled_source_less_certificate_job(
                    db,
                    job_id=job_id,
                    failure_reason=outcome,
                    stamp=stamp,
                )
            return job

    def reconcile_certificate_completed_join(self, *, job_id: str) -> ConnectJob:
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if current is None:
                raise RuntimeError("Certificate join job is missing")
            job = self._connect_job(current)
            if (
                job.protocol_version != 2
                or job.capability_id != CERTIFICATE_CAPABILITY_ID
                or job.status != "completed"
            ):
                raise RuntimeError("Certificate join job is not a completed certificate job")

            replay_fences = db.execute(
                """SELECT terminal_replay_failure FROM certificate_records
                WHERE connect_job_id = ?""",
                (job_id,),
            ).fetchall()
            if len(replay_fences) > 1:
                raise RuntimeError("Completed certificate job has multiple durable projections")
            replay_failure = (
                None if not replay_fences else replay_fences[0]["terminal_replay_failure"]
            )
            dispatch = db.execute(
                "SELECT last_error_code FROM connect_job_dispatch WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if dispatch is None:
                raise RuntimeError("Certificate join job is missing dispatch state")
            if replay_failure is not None:
                outcome = str(replay_failure)
            elif dispatch["last_error_code"] == "CERTIFICATE_RESULT_CONFLICT":
                outcome = "CERTIFICATE_RESULT_CONFLICT"
            else:
                outcome = "valid"
            if outcome == "valid":
                try:
                    _certificate_source_for_job(db, job)
                    if job.capability_version != CERTIFICATE_CAPABILITY_VERSION:
                        raise CertificateResultInvalid(
                            "certificate capability version is unsupported"
                        )
                    if job.result_json is None:
                        raise CertificateResultInvalid("certificate result output is unavailable")
                    outputs = _decode_generic_result(job.result_json)
                    if (
                        len(outputs) != 1
                        or outputs[0].media_type != CERTIFICATE_RESULT_MEDIA_TYPE
                    ):
                        raise CertificateResultInvalid("certificate result output is invalid")
                    result = _validate_certificate_record(
                        outputs[0].payload,
                        input_sha256=job.input_sha256,
                        input_byte_size=job.input_byte_size,
                        input_display_name=job.input_display_name,
                    )
                    _persist_certificate_projection(db, job=job, result=result, stamp=stamp)
                except CertificateResultConflict:
                    outcome = "CERTIFICATE_RESULT_CONFLICT"
                except (CertificateResultInvalid, ValueError):
                    outcome = "CERTIFICATE_RESULT_INVALID"

            if outcome == "valid":
                db.execute(
                    """UPDATE automation_fires SET state = 'completed',
                        state_version = state_version + 1, reason = 'connect_completed',
                        pending_since = NULL, updated_at = ?
                    WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')""",
                    (stamp, job_id),
                )
            else:
                db.execute(
                    """UPDATE automation_fires SET state = 'failed',
                        state_version = state_version + 1, reason = ?,
                        pending_since = NULL, updated_at = ?
                    WHERE job_id = ? AND state IN ('submitted', 'entitlement_paused')""",
                    (outcome, stamp, job_id),
                )
            _discard_settled_source_less_certificate_job(
                db,
                job_id=job_id,
                failure_reason=None if outcome == "valid" else outcome,
                stamp=stamp,
            )
            return job

    def reset_connect_job_for_resubmission(
        self,
        *,
        job_id: str,
        expected_state: str,
        provider_app_id: str,
        provider_instance_id: str,
    ) -> ConnectJob:
        if expected_state not in {"requested", "accepted", "processing"}:
            raise ValueError("Only active Connect jobs can be reset for resubmission")
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if current is None or current["status"] != expected_state:
                raise RuntimeError("Connect job resubmission lost its expected-state race")
            if not removal.CONTENT.message_available(db, str(current["message_id"])):
                raise KeyError(str(current["message_id"]))
            is_v2 = int(current["protocol_version"]) == 2
            if is_v2:
                dispatch = db.execute(
                    "SELECT * FROM connect_job_dispatch WHERE job_id = ?", (job_id,)
                ).fetchone()
                if dispatch is None:
                    raise RuntimeError("Connect job resubmission is missing dispatch state")
                if dispatch["highest_provider_state"] != "requested":
                    raise RuntimeError(
                        "Connect job cannot be resubmitted after authoritative provider acceptance"
                    )
                if dispatch["state"] not in {"waiting", "dispatching", "reconciling"}:
                    raise RuntimeError("Connect job resubmission has incompatible dispatch state")
            cursor = db.execute(
                """UPDATE connect_attachment_jobs SET
                    status = 'requested',
                    output_artifact_id = NULL, output_media_type = NULL,
                    output_byte_size = NULL, output_sha256 = NULL,
                    summary_version = NULL, summary_text = NULL, warnings_json = NULL,
                    result_json = NULL, result_metadata_json = NULL,
                    error_code = NULL, error_message = NULL, error_retryable = NULL,
                    updated_at = ?
                WHERE job_id = ? AND status = ?
                  AND provider_app_id = ? AND provider_instance_id = ?""",
                (
                    stamp,
                    job_id,
                    expected_state,
                    provider_app_id,
                    provider_instance_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Connect job resubmission lost its expected-state race")
            if is_v2:
                dispatch_cursor = db.execute(
                    """UPDATE connect_job_dispatch SET
                        state = 'waiting', submission_possible = 0,
                        next_attempt_at = NULL, updated_at = ?
                    WHERE job_id = ?
                      AND highest_provider_state = 'requested'
                      AND state IN ('waiting', 'dispatching', 'reconciling')""",
                    (stamp, job_id),
                )
                if dispatch_cursor.rowcount != 1:
                    raise RuntimeError("Connect job resubmission lost its dispatch-state race")
            row = db.execute(
                "SELECT * FROM connect_attachment_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise RuntimeError("Connect job was not readable after resubmission reset")
        return self._connect_job(row)

    def pending(
        self,
        now: datetime | None = None,
        limit: int = 25,
        *,
        provider: str | None = None,
        account_id: str | None = None,
    ) -> list[PendingMessage]:
        if (provider is None) != (account_id is None):
            raise ValueError("provider and account_id must be supplied together")
        stamp = (now or datetime.now(UTC)).isoformat()
        scope = ""
        parameters: list[object] = [stamp]
        if provider is not None and account_id is not None:
            scope = " AND provider = ? AND account_id = ?"
            parameters.extend((provider, account_id))
        parameters.append(limit)
        with self.connection() as db:
            eligible = removal.CONTENT.available_sql("m") if removal.has_schema(db) else "1"
            rows = db.execute(
                f"""SELECT message_id, provider, account_id, provider_message_id,
                mailbox_identity_key, thread_id, sender, sender_name, subject, received_at,
                attempts, fallback_notified_at, analysis_request_id, analysis_context_at,
                analysis_body_char_limit FROM logical_messages AS m
                WHERE ({eligible}) AND status = 'pending' AND COALESCE(analysis_retryable, 1) = 1
                AND (next_retry_at IS NULL OR next_retry_at <= ?){scope}
                ORDER BY received_at LIMIT ?""",
                parameters,
            ).fetchall()
        return [PendingMessage(**dict(row)) for row in rows]

    def has_current_pending_mailbox_work(
        self,
        provider: str,
        account_id: str,
        mailbox_identity_key: str,
    ) -> bool:
        _require_mailbox_identity_key(mailbox_identity_key)
        with self.connection() as db:
            eligible = removal.CONTENT.available_sql("m") if removal.has_schema(db) else "1"
            row = db.execute(
                f"""SELECT 1 FROM logical_messages AS m
                JOIN mail_accounts AS a
                  ON a.provider = m.provider AND a.account_id = m.account_id
                 AND a.mailbox_identity_key = m.mailbox_identity_key
                WHERE ({eligible}) AND m.status = 'pending'
                  AND COALESCE(m.analysis_retryable, 1) = 1
                  AND m.provider = ? AND m.account_id = ? AND m.mailbox_identity_key = ?
                LIMIT 1""",
                (provider, account_id, mailbox_identity_key),
            ).fetchone()
        return row is not None

    def recoverable_automation_runs(
        self,
        limit: int = 25,
        *,
        after: tuple[str, str] | None = None,
        now: datetime | None = None,
    ) -> list[AutomationWork]:
        if limit < 1:
            raise ValueError("limit must be positive")
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        now_epoch = (stamp - epoch).total_seconds()
        page = ""
        parameters: list[object] = [now_epoch]
        if after is not None:
            page = " AND (r.created_at > ? OR (r.created_at = ? AND r.run_id > ?))"
            parameters.extend((after[0], after[0], after[1]))
        parameters.append(limit)
        with self.connection() as db:
            rows = db.execute(
                f"""SELECT r.*, m.message_id AS work_message_id,
                    m.provider_message_id AS work_provider_message_id,
                    m.sender AS work_sender, m.sender_name AS work_sender_name,
                    m.subject AS work_subject, m.received_at AS work_received_at,
                    a.address AS organizer_address,
                    p.organizer_address AS extraction_organizer_address,
                    i.mailbox_identity_key AS source_mailbox_identity_key
                FROM automation_runs AS r
                LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
                {_scheduling_source_join_sql("r", "i", "m", "logical_source")}
                JOIN mail_accounts AS a
                  ON a.provider = r.provider AND a.account_id = r.account_id
                LEFT JOIN automation_extraction_payloads AS p
                  ON p.payload_id = r.current_payload_id
                WHERE {_scheduling_preparation_available_sql(db, "r")}
                  AND a.address IS NOT NULL
                  AND (
                      p.next_retry_at IS NULL
                      OR aware_iso_epoch(p.next_retry_at) <= ?
                  )
                  {page}
                ORDER BY r.created_at, r.run_id
                LIMIT ?""",
                parameters,
            ).fetchall()
        names = AutomationRun.__dataclass_fields__
        return [
            AutomationWork(
                run=AutomationRun(**{name: row[name] for name in names}),
                message_id=str(row["work_message_id"]),
                provider_message_id=str(row["work_provider_message_id"]),
                sender=str(row["work_sender"]),
                sender_name=(
                    str(row["work_sender_name"]) if row["work_sender_name"] is not None else None
                ),
                subject=str(row["work_subject"]),
                received_at=str(row["work_received_at"]),
                organizer_address=str(row["organizer_address"]),
                extraction_organizer_address=(
                    str(row["extraction_organizer_address"])
                    if row["extraction_organizer_address"] is not None
                    else None
                ),
                source_mailbox_identity_key=(
                    str(row["source_mailbox_identity_key"])
                    if row["source_mailbox_identity_key"] is not None
                    else None
                ),
            )
            for row in rows
        ]

    def automation_extraction_payloads(self, run_id: str) -> list[AutomationExtractionPayload]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                return []
            rows = db.execute(
                """SELECT * FROM automation_extraction_payloads
                WHERE run_id = ? ORDER BY attempt_no""",
                (run_id,),
            ).fetchall()
        return [_automation_extraction_payload(row) for row in rows]

    def proposable_automation_runs(
        self,
        limit: int = 25,
        *,
        after: tuple[str, str] | None = None,
    ) -> list[AutomationProposalWork]:
        if limit < 1:
            raise ValueError("limit must be positive")
        page = ""
        parameters: list[object] = []
        if after is not None:
            page = " AND (r.created_at > ? OR (r.created_at = ? AND r.run_id > ?))"
            parameters.extend((after[0], after[0], after[1]))
        parameters.append(limit)
        with self.connection() as db:
            rows = db.execute(
                f"""SELECT r.*, m.message_id AS work_message_id,
                    m.subject AS work_subject, a.address AS organizer_address,
                    p.payload_id AS extraction_payload_id,
                    p.run_id AS extraction_run_id, p.attempt_no, p.request_id,
                    p.status AS extraction_status, p.source_content_sha256,
                    p.context_at, p.timezone AS extraction_payload_timezone,
                    p.body_char_limit, p.organizer_address AS extraction_organizer_address,
                    p.failure_count, p.next_retry_at, p.last_error_code,
                    p.result_sha256, p.result_json, p.violations_json,
                    p.created_at AS extraction_created_at, p.completed_at
                FROM automation_runs AS r
                LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
                {_scheduling_source_join_sql("r", "i", "m", "logical_source")}
                JOIN mail_accounts AS a
                  ON a.provider = r.provider AND a.account_id = r.account_id
                JOIN automation_extraction_payloads AS p
                  ON p.run_id = r.run_id AND p.status = 'accepted'
                WHERE r.state = 'proposing' AND p.status = 'accepted'
                  AND a.address IS NOT NULL
                  {page}
                ORDER BY r.created_at, r.run_id
                LIMIT ?""",
                parameters,
            ).fetchall()
        run_fields = AutomationRun.__dataclass_fields__
        return [
            AutomationProposalWork(
                run=AutomationRun(**{name: row[name] for name in run_fields}),
                message_id=str(row["work_message_id"]),
                subject=str(row["work_subject"]),
                organizer_address=str(row["organizer_address"]),
                extraction_payload=AutomationExtractionPayload(
                    payload_id=str(row["extraction_payload_id"]),
                    run_id=str(row["extraction_run_id"]),
                    attempt_no=int(row["attempt_no"]),
                    request_id=str(row["request_id"]),
                    status=str(row["extraction_status"]),
                    source_content_sha256=str(row["source_content_sha256"]),
                    context_at=str(row["context_at"]),
                    timezone=str(row["extraction_payload_timezone"]),
                    body_char_limit=int(row["body_char_limit"]),
                    organizer_address=(
                        str(row["extraction_organizer_address"])
                        if row["extraction_organizer_address"] is not None
                        else None
                    ),
                    failure_count=int(row["failure_count"]),
                    next_retry_at=(
                        str(row["next_retry_at"]) if row["next_retry_at"] is not None else None
                    ),
                    last_error_code=(
                        str(row["last_error_code"]) if row["last_error_code"] is not None else None
                    ),
                    result_sha256=(
                        str(row["result_sha256"]) if row["result_sha256"] is not None else None
                    ),
                    result_json=(
                        bytes(row["result_json"]) if row["result_json"] is not None else None
                    ),
                    violations_json=(
                        bytes(row["violations_json"])
                        if row["violations_json"] is not None
                        else None
                    ),
                    created_at=str(row["extraction_created_at"]),
                    completed_at=(
                        str(row["completed_at"]) if row["completed_at"] is not None else None
                    ),
                ),
            )
            for row in rows
        ]

    def automation_proposal(self, run_id: str) -> AutomationProposalPayload | None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                return None
            row = db.execute(
                """SELECT p.* FROM automation_proposal_payloads AS p
                JOIN automation_runs AS r
                  ON r.run_id = p.run_id AND r.current_payload_id = p.payload_id
                WHERE p.run_id = ?""",
                (run_id,),
            ).fetchone()
        return _automation_proposal_payload(row) if row is not None else None

    def automation_proposal_for_message(self, message_id: str) -> AutomationProposalPayload | None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                return None
            run = _automation_run_for_message(db, message_id)
            if run is None or not _automation_source_available(
                db, str(run["run_id"]), eligibility=removal.CONTENT
            ):
                return None
            row = db.execute(
                """SELECT * FROM automation_proposal_payloads
                WHERE run_id=? AND payload_id=?""",
                (run["run_id"], run["current_payload_id"]),
            ).fetchone()
        return _automation_proposal_payload(row) if row is not None else None

    def record_automation_proposal(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        extraction_payload_id: str,
        request_sha256: str,
        subject: str,
        attendees: Sequence[str],
        start: str | None,
        end: str | None,
        timezone: str | None,
        suggestion_reason: str | None,
        empty_reason: str | None,
        observed_at: datetime,
    ) -> AutomationRun:
        try:
            valid_request_hash = (
                len(request_sha256) == 64 and len(bytes.fromhex(request_sha256)) == 32
            )
        except (TypeError, ValueError):
            valid_request_hash = False
        if not valid_request_hash:
            raise ValueError("proposal request hash must be a SHA-256 digest")
        try:
            subject_bytes = subject.encode("utf-8")
            normalized_attendees = tuple(
                normalize_validated_address(attendee) for attendee in attendees
            )
            attendees_json = json.dumps(
                list(normalized_attendees), ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        except (AttributeError, TypeError, UnicodeEncodeError, ValueError) as exc:
            raise ValueError("automation proposal content is invalid") from exc
        if (
            len(subject_bytes) > 512
            or len(normalized_attendees) > MAX_AUTOMATION_PROPOSAL_ATTENDEES
            or len(set(normalized_attendees)) != len(normalized_attendees)
            or not 2 <= len(attendees_json) <= 32768
        ):
            raise ValueError("automation proposal content is not bounded")
        for value, byte_limit in (
            (start, 64),
            (end, 64),
            (timezone, 128),
            (suggestion_reason, 512),
            (empty_reason, 512),
        ):
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("automation proposal content is invalid")
                if not within_utf8_bytes(value, byte_limit):
                    raise ValueError("automation proposal content is not bounded")
        accepted = (
            all(value is not None for value in (start, end, timezone, suggestion_reason))
            and bool(suggestion_reason)
            and empty_reason is None
        )
        no_suggestions = (
            all(value is None for value in (start, end, timezone, suggestion_reason))
            and isinstance(empty_reason, str)
            and bool(empty_reason)
        )
        if accepted == no_suggestions:
            raise ValueError("automation proposal outcome is incomplete")
        if observed_at.tzinfo is None:
            raise ValueError("automation proposal observation time must be timezone-aware")
        stamp = observed_at.astimezone(UTC)
        expires_at: str | None = None
        status = "accepted" if accepted else "no_suggestions"
        next_state = "awaiting_confirmation" if accepted else "manual_review"
        failure_code = None if accepted else "proposal_no_suggestions"
        if accepted:
            assert start is not None and end is not None and timezone is not None
            try:
                parsed_start = datetime.fromisoformat(start)
                parsed_end = datetime.fromisoformat(end)
                zone = ZoneInfo(timezone)
            except (ValueError, ZoneInfoNotFoundError) as exc:
                raise ValueError("automation proposal time is invalid") from exc
            if (
                parsed_start.tzinfo is None
                or parsed_end.tzinfo is None
                or parsed_start.astimezone(UTC) <= stamp
                or parsed_end.astimezone(UTC) <= parsed_start.astimezone(UTC)
                or parsed_start.astimezone(zone).replace(tzinfo=None)
                != parsed_start.replace(tzinfo=None)
                or parsed_end.astimezone(zone).replace(tzinfo=None)
                != parsed_end.replace(tzinfo=None)
                or parsed_start.astimezone(zone).utcoffset() != parsed_start.utcoffset()
                or parsed_end.astimezone(zone).utcoffset() != parsed_end.utcoffset()
            ):
                raise ValueError("automation proposal time is invalid")
            expires_at = min(
                stamp + timedelta(minutes=15), parsed_start.astimezone(UTC)
            ).isoformat()
        proposal_document = {
            "attendees": list(normalized_attendees),
            "calendar": "primary",
            "empty_reason": empty_reason,
            "end": end,
            "online_meeting": False,
            "principal_key": None,
            "start": start,
            "subject": subject,
            "suggestion_reason": suggestion_reason,
            "timezone": timezone,
            "version": 1,
        }
        payload_id = str(uuid.uuid4())
        created_at = stamp.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                raise KeyError(run_id)
            now_epoch = (stamp - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()
            row = db.execute(
                f"SELECT r.* FROM automation_runs AS r WHERE r.run_id = ? "
                f"AND ({_calendar_run_live_sql('r')})",
                (run_id, now_epoch),
            ).fetchone()
            extraction = db.execute(
                """SELECT status FROM automation_extraction_payloads
                WHERE payload_id = ? AND run_id = ?""",
                (extraction_payload_id, run_id),
            ).fetchone()
            if row is None or extraction is None:
                raise KeyError(run_id)
            if (
                row["state"] != "proposing"
                or int(row["state_version"]) != expected_state_version
                or extraction["status"] != "accepted"
            ):
                raise RuntimeError("Automation proposal lost its expected-state race")
            prior_proposal = db.execute(
                """SELECT MAX(
                    COALESCE((SELECT MAX(proposal_version)
                              FROM automation_proposal_payloads WHERE run_id=?),0),
                    COALESCE((SELECT proposal_version
                              FROM automation_calendar_writes WHERE run_id=?),0)
                ) AS latest""",
                (run_id, run_id),
            ).fetchone()
            proposal_version = max(
                int(prior_proposal["latest"]), _calendar_proposal_generation(db, run_id),
            ) + 1
            if expires_at is not None:
                expires_at = min(
                    datetime.fromisoformat(expires_at),
                    datetime.fromisoformat(str(row["expires_at"])).astimezone(UTC),
                ).isoformat()
            proposal_document["principal_key"] = str(row["calendar_principal_key"])
            proposal_document["version"] = proposal_version
            proposal_json = json.dumps(
                proposal_document,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            proposal_sha256 = hashlib.sha256(proposal_json).hexdigest()
            db.execute(
                """INSERT INTO automation_proposal_payloads(
                    payload_id, run_id, proposal_version, status, request_sha256,
                    proposal_sha256, subject, attendees_json, start, end, timezone,
                    suggestion_reason, empty_reason, observed_at, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    payload_id,
                    run_id,
                    proposal_version,
                    status,
                    request_sha256,
                    proposal_sha256,
                    subject,
                    sqlite3.Binary(attendees_json),
                    start,
                    end,
                    timezone,
                    suggestion_reason,
                    empty_reason,
                    created_at,
                    expires_at,
                    created_at,
                ),
            )
            next_version = expected_state_version + 1
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?,
                    failure_code = ?, current_payload_id = ?, current_payload_sha256 = ?,
                    review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = 'proposing' AND state_version = ?""",
                (
                    next_state,
                    next_version,
                    failure_code,
                    payload_id,
                    proposal_sha256,
                    created_at,
                    run_id,
                    expected_state_version,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation proposal lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state="proposing",
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=created_at,
                payload_id=payload_id,
                payload_sha256=proposal_sha256,
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation proposal was not readable")
        return _automation_run(updated)

    def decide_automation_proposal(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        proposal_version: int,
        proposal_sha256: str,
        decision: str,
        write_authorized: bool = True,
        now: datetime | None = None,
    ) -> AutomationRun | AutomationCalendarWriteCancelled:
        if decision not in {"confirm", "decline"}:
            raise ValueError("automation proposal decision is invalid")
        if (type(expected_state_version) is not int or expected_state_version < 1
            or type(proposal_version) is not int or proposal_version < 1
            or len(proposal_sha256) != 64):
            raise ValueError("automation proposal identity is invalid")
        selected_now = now or datetime.now(UTC)
        if selected_now.tzinfo is None:
            raise ValueError("automation proposal decision time must be timezone-aware")
        stamp = selected_now.astimezone(UTC)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            proposal = db.execute(
                """SELECT * FROM automation_proposal_payloads
                WHERE run_id = ? AND proposal_version = ? AND proposal_sha256 = ?""",
                (run_id, proposal_version, proposal_sha256),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            if decision == "confirm":
                cancelled = _cancelled_calendar_admission(
                    db, row, expected_state_version + 1, proposal_sha256=proposal_sha256,
                    proposal_version=proposal_version,
                )
                if cancelled is not None:
                    # The hash includes the monotonic proposal generation. Its
                    # original confirmation also binds the exact expected version.
                    return cancelled
            if proposal is None:
                raise KeyError(run_id)
            existing_write = db.execute(
                "SELECT * FROM automation_calendar_writes WHERE run_id = ?", (run_id,)
            ).fetchone()
            if decision == "confirm" and existing_write is not None:
                if (
                    int(existing_write["proposal_version"]) == proposal_version
                    and existing_write["proposal_sha256"] == proposal_sha256
                ):
                    if existing_write["status"] == "cancelled":
                        raise RuntimeError(
                            "Cancelled automation confirmation identity does not match"
                        )
                    return _automation_run(row)
                if existing_write["status"] != "cancelled":
                    raise RuntimeError("Automation confirmation conflicts with its durable write")
            if decision == "decline" and row["state"] == "declined":
                return _automation_run(row)
            if (
                row["state"] != "awaiting_confirmation"
                or int(row["state_version"]) != expected_state_version
                or row["current_payload_id"] != proposal["payload_id"]
                or row["current_payload_sha256"] != proposal_sha256
                or proposal["status"] != "accepted"
            ):
                raise RuntimeError("Automation proposal decision lost its expected-state race")

            previous_version = int(row["state_version"])
            next_version = previous_version + 1
            if decision == "decline":
                next_state = "declined"
                failure_code = None
                transaction_id = None
                event_decision = "declined"
                next_payload_id = str(proposal["payload_id"])
                next_payload_sha256 = proposal_sha256
            else:
                start_value = proposal["start"]
                end_value = proposal["end"]
                timezone_value = proposal["timezone"]
                expires_value = proposal["expires_at"]
                if not all(
                    isinstance(value, str) and value
                    for value in (start_value, end_value, timezone_value, expires_value)
                ):
                    raise RuntimeError("Stored automation proposal is incomplete")
                try:
                    start_time = datetime.fromisoformat(str(start_value)).astimezone(UTC)
                    expires_at = datetime.fromisoformat(str(expires_value)).astimezone(UTC)
                except (OverflowError, ValueError) as exc:
                    raise RuntimeError("Stored automation proposal time is invalid") from exc
                now_epoch = (stamp - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds()
                run_live = db.execute(
                    f"SELECT 1 FROM automation_runs AS r WHERE r.run_id = ? "
                    f"AND ({_calendar_run_live_sql('r')})",
                    (run_id, now_epoch),
                ).fetchone()
                if run_live is None or stamp >= expires_at or stamp >= start_time:
                    extraction = db.execute(
                        """SELECT payload_id, result_sha256
                        FROM automation_extraction_payloads
                        WHERE run_id = ? AND status = 'accepted'""",
                        (run_id,),
                    ).fetchone()
                    if extraction is None or extraction["result_sha256"] is None:
                        raise RuntimeError("Accepted automation extraction is unavailable")
                    next_state = "proposing"
                    failure_code = "proposal_expired"
                    transaction_id = None
                    event_decision = None
                    next_payload_id = str(extraction["payload_id"])
                    next_payload_sha256 = str(extraction["result_sha256"])
                else:
                    if not write_authorized:
                        raise PermissionError("Calendar write authorization is required")
                    next_state = "write_authorized"
                    failure_code = None
                    transaction_id = str(uuid.uuid4())
                    event_decision = "confirmed"
                    next_payload_id = str(proposal["payload_id"])
                    next_payload_sha256 = proposal_sha256
                    if existing_write is not None:
                        deleted = db.execute(
                            """DELETE FROM automation_calendar_writes
                            WHERE run_id=? AND status='cancelled'""",
                            (run_id,),
                        )
                        if deleted.rowcount != 1:
                            raise RuntimeError("Cancelled automation admission changed")
                    db.execute(
                        """INSERT INTO automation_calendar_writes(
                            run_id, transaction_id, proposal_version, proposal_sha256,
                            calendar_principal_key, calendar_id, start, end, timezone,
                            status, graph_event_id, failure_code, confirmed_at,
                            submitted_at, completed_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'primary', ?, ?, ?, 'authorized',
                            NULL, NULL, ?, NULL, NULL, ?)""",
                        (
                            run_id,
                            transaction_id,
                            proposal_version,
                            proposal_sha256,
                            str(row["calendar_principal_key"]),
                            str(start_value),
                            str(end_value),
                            str(timezone_value),
                            stamp.isoformat(),
                            stamp.isoformat(),
                        ),
                    )
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?,
                    failure_code = ?, current_payload_id = ?, current_payload_sha256 = ?,
                    review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = 'awaiting_confirmation'
                  AND state_version = ? AND current_payload_id = ?
                  AND current_payload_sha256 = ?""",
                (
                    next_state,
                    next_version,
                    failure_code,
                    next_payload_id,
                    next_payload_sha256,
                    stamp.isoformat(),
                    run_id,
                    previous_version,
                    str(proposal["payload_id"]),
                    proposal_sha256,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation proposal decision lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state="awaiting_confirmation",
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=stamp.isoformat(),
                payload_id=str(proposal["payload_id"]),
                payload_sha256=proposal_sha256,
                decision=event_decision,
                transaction_id=transaction_id,
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation proposal decision was not readable")
        return _automation_run(updated)

    def automation_calendar_write(self, run_id: str) -> AutomationCalendarWrite | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM automation_calendar_writes WHERE run_id = ?", (run_id,)
            ).fetchone()
        return _automation_calendar_write(row) if row is not None else None

    def pending_automation_calendar_writes(
        self,
        limit: int = 25,
        *,
        run_id: str | None = None,
        now: datetime | None = None,
    ) -> list[AutomationCalendarWriteWork]:
        if limit < 1:
            raise ValueError("limit must be positive")
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        now_epoch = (stamp - epoch).total_seconds()
        run_filter = " AND r.run_id = ?" if run_id is not None else ""
        parameters: list[object] = [now_epoch]
        if run_id is not None:
            parameters.append(run_id)
        parameters.append(limit)
        with self.connection() as db:
            rows = db.execute(
                f"""SELECT r.* FROM automation_runs AS r
                JOIN automation_calendar_writes AS w ON w.run_id = r.run_id
                WHERE r.state IN ('write_authorized', 'writing', 'unresolved', 'reconciling')
                  AND (
                      r.state IN ('writing', 'reconciling')
                      OR ({_calendar_run_live_sql('r')})
                  )
                {run_filter}
                ORDER BY r.updated_at, r.run_id LIMIT ?""",
                parameters,
            ).fetchall()
            work: list[AutomationCalendarWriteWork] = []
            for row in rows:
                write_row = db.execute(
                    "SELECT * FROM automation_calendar_writes WHERE run_id = ?",
                    (str(row["run_id"]),),
                ).fetchone()
                proposal_row = db.execute(
                    """SELECT * FROM automation_proposal_payloads
                    WHERE payload_id = ? AND run_id = ?""",
                    (row["current_payload_id"], str(row["run_id"])),
                ).fetchone()
                if write_row is None:
                    raise RuntimeError("Automation write projection is incomplete")
                work.append(
                    AutomationCalendarWriteWork(
                        run=_automation_run(row),
                        proposal=(
                            _automation_proposal_payload(proposal_row)
                            if proposal_row is not None
                            else None
                        ),
                        write=_automation_calendar_write(write_row),
                    )
                )
        return work

    def begin_automation_calendar_write(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        now: datetime | None = None,
    ) -> AutomationRun | AutomationCalendarWriteCancelled:
        if type(expected_state_version) is not int or expected_state_version < 1:
            raise ValueError("Automation write version is invalid")
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)).fetchone()
            write = db.execute(
                "SELECT * FROM automation_calendar_writes WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            cancelled = _cancelled_calendar_admission(db, row, expected_state_version)
            if cancelled is not None:
                return cancelled
            if write is None:
                raise KeyError(run_id)
            if (
                row["state"] != "write_authorized"
                or int(row["state_version"]) != expected_state_version
            ):
                raise AutomationCalendarWriteStateChanged(
                    "Automation write lost its expected-state race"
                )
            if write["status"] != "authorized":
                raise RuntimeError("Automation write admission ledger is inconsistent")
            source_exists = db.execute(
                f"""SELECT 1 FROM automation_runs r
                LEFT JOIN automation_run_source_identities i ON i.run_id=r.run_id
                {_scheduling_source_join_sql("r", "i", "source", "m")}
                WHERE r.run_id=?""",
                (run_id,),
            ).fetchone()
            proposal_exists = db.execute(
                """SELECT 1 FROM automation_proposal_payloads
                WHERE run_id = ? AND payload_id = ? AND proposal_version = ?
                  AND proposal_sha256 = ?""",
                (
                    run_id,
                    row["current_payload_id"],
                    int(write["proposal_version"]),
                    str(write["proposal_sha256"]),
                ),
            ).fetchone()
            next_version = expected_state_version + 1
            if source_exists is None or proposal_exists is None:
                _cancel_automation_source(
                    db, dict(row, transaction_id=write["transaction_id"]),
                    updated_at=stamp, cause="source_unavailable",
                )
                cancelled = _cancelled_calendar_admission(db, row, expected_state_version)
                if cancelled is None:
                    raise RuntimeError("Automation cancellation was not readable")
                return cancelled
            else:
                next_state = "writing"
                failure_code = None
                changed_write = db.execute(
                    """UPDATE automation_calendar_writes SET status = 'writing',
                        submitted_at = ?, failure_code = NULL, updated_at = ?
                    WHERE run_id = ? AND status = 'authorized'""",
                    (stamp, stamp, run_id),
                )
                if changed_write.rowcount != 1:
                    raise RuntimeError("Automation write lost its expected-state race")
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?,
                    failure_code = ?, review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = 'write_authorized' AND state_version = ?""",
                (next_state, next_version, failure_code, stamp, run_id, expected_state_version),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation write lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state="write_authorized",
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=stamp,
                payload_id=(str(row["current_payload_id"]) if proposal_exists else None),
                payload_sha256=(str(row["current_payload_sha256"]) if proposal_exists else None),
                transaction_id=str(write["transaction_id"]),
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation write transition was not readable")
        return _automation_run(updated)

    def transition_automation_calendar_write(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        next_state: str,
        failure_code: str | None = None,
        graph_event_id: str | None = None,
        now: datetime | None = None,
    ) -> AutomationRun:
        allowed = {
            ("writing", "completed"),
            ("writing", "failed"),
            ("writing", "unresolved"),
            ("unresolved", "reconciling"),
            ("reconciling", "completed"),
            ("reconciling", "unresolved"),
        }
        stamp = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)).fetchone()
            write = db.execute(
                "SELECT * FROM automation_calendar_writes WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None or write is None:
                raise KeyError(run_id)
            previous_state = str(row["state"])
            if (previous_state, next_state) not in allowed or int(
                row["state_version"]
            ) != expected_state_version:
                raise RuntimeError("Automation write transition lost its expected-state race")
            if next_state == "completed":
                if (
                    not isinstance(graph_event_id, str)
                    or not graph_event_id
                    or not within_utf8_bytes(graph_event_id, 512)
                ):
                    raise ValueError("Graph event identity is invalid")
                write_status = "completed"
                completed_at = stamp
                stored_failure = None
            else:
                if graph_event_id is not None:
                    raise ValueError("Only completed writes may record a Graph event identity")
                if next_state in {"failed", "unresolved"}:
                    if not isinstance(failure_code, str) or not 1 <= len(failure_code) <= 64:
                        raise ValueError("Automation write failure code is invalid")
                else:
                    failure_code = None
                write_status = next_state
                completed_at = None
                stored_failure = failure_code
            next_version = expected_state_version + 1
            changed_write = db.execute(
                """UPDATE automation_calendar_writes SET status = ?, graph_event_id = ?,
                    failure_code = ?, completed_at = ?, updated_at = ?
                WHERE run_id = ? AND status = ?""",
                (
                    write_status,
                    graph_event_id,
                    stored_failure,
                    completed_at,
                    stamp,
                    run_id,
                    write["status"],
                ),
            )
            if changed_write.rowcount != 1:
                raise RuntimeError("Automation write transition lost its expected-state race")
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?,
                    failure_code = ?, review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = ? AND state_version = ?""",
                (
                    next_state,
                    next_version,
                    stored_failure,
                    stamp,
                    run_id,
                    previous_state,
                    expected_state_version,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation write transition lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state=previous_state,
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=stored_failure,
                created_at=stamp,
                payload_id=(
                    str(row["current_payload_id"])
                    if row["current_payload_id"] is not None
                    else None
                ),
                payload_sha256=(
                    str(row["current_payload_sha256"])
                    if row["current_payload_sha256"] is not None
                    else None
                ),
                transaction_id=str(write["transaction_id"]),
                graph_event_id=graph_event_id,
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation write outcome was not readable")
        return _automation_run(updated)

    def reserve_automation_extraction(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        source_content_sha256: str,
        context_at: str,
        timezone: str,
        body_char_limit: int,
        organizer_address: str,
        now: datetime | None = None,
    ) -> AutomationExtractionPayload:
        if len(source_content_sha256) != 64:
            raise ValueError("source_content_sha256 must be a SHA-256 digest")
        if (
            not context_at
            or not timezone
            or body_char_limit < 1
            or not organizer_address
            or len(organizer_address) > 320
        ):
            raise ValueError("extraction context must be complete")
        stamp = (now or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                raise KeyError(run_id)
            row = db.execute("SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if (
                not db.execute(
                    f"""SELECT 1 FROM automation_runs r WHERE r.run_id=?
                    AND {_scheduling_preparation_available_sql(db, 'r')}""",
                    (run_id,),
                ).fetchone()
                or type(expected_state_version) is not int
                or int(row["state_version"]) != expected_state_version
            ):
                raise RuntimeError("Automation extraction lost its expected-state race")
            repreparing = row["state"] == "source_unavailable"
            previous_source_hash = None if repreparing else row["source_content_sha256"]
            if previous_source_hash is not None and previous_source_hash != source_content_sha256:
                raise AutomationSourceChanged("Automation source content changed after admission")
            payload_rows = db.execute(
                """SELECT * FROM automation_extraction_payloads
                WHERE run_id = ? ORDER BY attempt_no""",
                (run_id,),
            ).fetchall()
            if payload_rows and (
                payload_rows[0]["organizer_address"] is None
                or str(payload_rows[0]["organizer_address"]) != organizer_address
            ):
                raise AutomationSourceChanged(
                    "Automation organizer changed or was not pinned after reservation"
                )
            if payload_rows and str(payload_rows[-1]["status"]) == "reserved":
                reserved = payload_rows[-1]
                if (
                    reserved["source_content_sha256"] != source_content_sha256
                    or reserved["context_at"] != context_at
                    or reserved["timezone"] != timezone
                    or int(reserved["body_char_limit"]) != body_char_limit
                    or reserved["organizer_address"] != organizer_address
                ):
                    raise AutomationSourceChanged(
                        "Automation source or extraction context changed after reservation"
                    )
                return _automation_extraction_payload(reserved)
            if payload_rows and str(payload_rows[-1]["status"]) != "rejected":
                raise RuntimeError("Automation extraction already has a terminal result")
            attempt_no = len(payload_rows) + 1
            if attempt_no not in {1, 2}:
                raise RuntimeError("Automation extraction retry budget is exhausted")
            if not repreparing and row["extraction_context_at"] is not None and (
                row["extraction_context_at"] != context_at
                or row["extraction_timezone"] != timezone
                or int(row["extraction_body_char_limit"]) != body_char_limit
            ):
                raise AutomationSourceChanged(
                    "Automation extraction context changed after admission"
                )
            payload_id = str(uuid.uuid4())
            request_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO automation_extraction_payloads(
                    payload_id, run_id, attempt_no, request_id, status,
                    source_content_sha256, context_at, timezone, body_char_limit,
                    organizer_address, failure_count, next_retry_at, last_error_code,
                    result_sha256, result_json, violations_json, created_at, completed_at
                ) VALUES (
                    ?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?, 0, NULL, NULL,
                    NULL, NULL, NULL, ?, NULL
                )""",
                (
                    payload_id,
                    run_id,
                    attempt_no,
                    request_id,
                    source_content_sha256,
                    context_at,
                    timezone,
                    body_char_limit,
                    organizer_address,
                    stamp,
                ),
            )
            previous_state = str(row["state"])
            next_version = expected_state_version + 1
            changed = db.execute(
                """UPDATE automation_runs SET state = 'extracting', state_version = ?,
                    failure_code = NULL, source_content_sha256 = ?, extraction_context_at = ?,
                    extraction_timezone = ?, extraction_body_char_limit = ?,
                    current_payload_id = ?, current_payload_sha256 = NULL, updated_at = ?
                WHERE run_id = ? AND state = ? AND state_version = ?""",
                (
                    next_version,
                    source_content_sha256,
                    context_at,
                    timezone,
                    body_char_limit,
                    payload_id,
                    stamp,
                    run_id,
                    previous_state,
                    expected_state_version,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation extraction lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state=previous_state,
                next_state="extracting",
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind="extracting",
                failure_code=None,
                created_at=stamp,
                payload_id=payload_id,
            )
            reserved = db.execute(
                "SELECT * FROM automation_extraction_payloads WHERE payload_id = ?",
                (payload_id,),
            ).fetchone()
        if reserved is None:
            raise RuntimeError("Automation extraction reservation was not readable")
        return _automation_extraction_payload(reserved)

    def record_automation_extraction_failure(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        payload_id: str,
        error_code: str,
        retryable: bool,
        retry_after_seconds: int | None = None,
        now: datetime | None = None,
    ) -> AutomationRun:
        if (
            not error_code
            or len(error_code) > 64
            or not error_code[0].islower()
            or not error_code.replace("_", "").isalnum()
            or error_code != error_code.casefold()
        ):
            raise ValueError("automation extraction error code is invalid")
        if retry_after_seconds is not None and not 1 <= retry_after_seconds <= 86_400:
            raise ValueError("retry_after_seconds must be between 1 and 86400")
        if not retryable and retry_after_seconds is not None:
            raise ValueError("permanent extraction failures cannot carry a retry delay")
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                raise KeyError(run_id)
            row = db.execute("SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)).fetchone()
            payload = db.execute(
                "SELECT * FROM automation_extraction_payloads WHERE payload_id = ?",
                (payload_id,),
            ).fetchone()
            if (
                row is None
                or payload is None
                or str(row["state"]) != "extracting"
                or int(row["state_version"]) != expected_state_version
                or row["current_payload_id"] != payload_id
                or payload["run_id"] != run_id
                or payload["status"] != "reserved"
            ):
                raise RuntimeError("Automation extraction failure lost its expected-state race")
            failure_count = int(payload["failure_count"]) + 1
            if retryable:
                delay = (
                    retry_after_seconds
                    if retry_after_seconds is not None
                    else AUTOMATION_RETRY_DELAYS_SECONDS[
                        min(failure_count - 1, len(AUTOMATION_RETRY_DELAYS_SECONDS) - 1)
                    ]
                )
                next_retry_at = (stamp + timedelta(seconds=delay)).isoformat()
                next_state = "extracting"
            else:
                next_retry_at = None
                next_state = "manual_review"
            updated_payload = db.execute(
                """UPDATE automation_extraction_payloads SET
                    failure_count = ?, next_retry_at = ?, last_error_code = ?
                WHERE payload_id = ? AND run_id = ? AND status = 'reserved'""",
                (failure_count, next_retry_at, error_code, payload_id, run_id),
            )
            if updated_payload.rowcount != 1:
                raise RuntimeError("Automation extraction payload was not reserved")
            next_version = expected_state_version + 1
            failure_code = f"model_{error_code}"
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?,
                    failure_code = ?, review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = 'extracting' AND state_version = ?
                  AND current_payload_id = ?""",
                (
                    next_state,
                    next_version,
                    failure_code,
                    stamp.isoformat(),
                    run_id,
                    expected_state_version,
                    payload_id,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation extraction failure lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state="extracting",
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=stamp.isoformat(),
                payload_id=payload_id,
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation extraction failure was not readable")
        return _automation_run(updated)

    @staticmethod
    def _encoded_automation_violations(
        violations: Sequence[dict[str, str]],
    ) -> bytes:
        document = [
            {"code": str(item.get("code", ""))[:64], "path": str(item.get("path", ""))[:256]}
            for item in violations[:32]
        ]
        encoded = json.dumps(document, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if not 2 <= len(encoded) <= 8192:
            raise ValueError("automation extraction violations are not bounded")
        return encoded

    def record_automation_extraction(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        payload_id: str,
        result_sha256: str,
        result_json: bytes,
        violations: Sequence[dict[str, str]],
        accepted_state: str | None = None,
        accepted_code: str | None = None,
        now: datetime | None = None,
    ) -> AutomationRun:
        if (
            len(result_sha256) != 64
            or hashlib.sha256(result_json).hexdigest() != result_sha256
            or not 1 <= len(result_json) <= 32768
        ):
            raise ValueError("automation extraction result is not bounded")
        violations_json = self._encoded_automation_violations(violations)
        accepted = not violations
        if accepted != (accepted_state is not None):
            raise ValueError("accepted extraction state does not match validation outcome")
        if accepted_state not in {None, "proposing", "manual_review", "ambiguous"}:
            raise ValueError("accepted extraction state is not supported")
        stamp = (now or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                raise KeyError(run_id)
            row = db.execute("SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)).fetchone()
            payload = db.execute(
                "SELECT * FROM automation_extraction_payloads WHERE payload_id = ?",
                (payload_id,),
            ).fetchone()
            if row is None or payload is None:
                raise KeyError(run_id)
            if (
                str(row["state"]) != "extracting"
                or int(row["state_version"]) != expected_state_version
                or row["current_payload_id"] != payload_id
                or payload["run_id"] != run_id
                or payload["status"] != "reserved"
            ):
                raise RuntimeError("Automation extraction completion lost its expected-state race")
            attempt_no = int(payload["attempt_no"])
            if accepted:
                next_state = str(accepted_state)
                failure_code = accepted_code
                payload_status = "accepted"
            elif attempt_no == 1:
                next_state = "extracting"
                failure_code = "validation_rejected_once"
                payload_status = "rejected"
            else:
                next_state = "manual_review"
                failure_code = "validation_rejected"
                payload_status = "rejected"
            finalized = db.execute(
                """UPDATE automation_extraction_payloads SET
                    status = ?, result_sha256 = ?, result_json = ?, violations_json = ?,
                    next_retry_at = NULL, completed_at = ?
                WHERE payload_id = ? AND run_id = ? AND status = 'reserved'""",
                (
                    payload_status,
                    result_sha256,
                    sqlite3.Binary(result_json),
                    sqlite3.Binary(violations_json),
                    stamp,
                    payload_id,
                    run_id,
                ),
            )
            if finalized.rowcount != 1:
                raise RuntimeError("Automation extraction payload was not reserved")
            next_version = expected_state_version + 1
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?, failure_code = ?,
                    current_payload_sha256 = ?, review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = 'extracting' AND state_version = ?
                  AND current_payload_id = ?""",
                (
                    next_state,
                    next_version,
                    failure_code,
                    result_sha256,
                    stamp,
                    run_id,
                    expected_state_version,
                    payload_id,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation extraction completion lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state="extracting",
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=stamp,
                payload_id=payload_id,
                payload_sha256=result_sha256,
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation extraction result was not readable")
        return _automation_run(updated)

    def transition_automation_to_review(
        self,
        run_id: str,
        expected_state_version: int,
        *,
        next_state: str,
        failure_code: str,
        now: datetime | None = None,
    ) -> AutomationRun:
        if next_state not in {"manual_review", "source_unavailable"}:
            raise ValueError("automation review transition is not supported")
        stamp = (now or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            previous_state = str(row["state"])
            if (
                previous_state not in {"detected", "extracting", "proposing"}
                or int(row["state_version"]) != expected_state_version
            ):
                raise RuntimeError("Automation review transition lost its expected-state race")
            if next_state == "source_unavailable":
                db.execute(
                    "DELETE FROM automation_extraction_payloads WHERE run_id = ?",
                    (run_id,),
                )
            next_version = expected_state_version + 1
            changed = db.execute(
                """UPDATE automation_runs SET state = ?, state_version = ?, failure_code = ?,
                    review_notified_at = NULL, updated_at = ?
                WHERE run_id = ? AND state = ? AND state_version = ?""",
                (
                    next_state,
                    next_version,
                    failure_code,
                    stamp,
                    run_id,
                    previous_state,
                    expected_state_version,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Automation review transition lost its expected-state race")
            _append_automation_event(
                db,
                run_id=run_id,
                sequence_no=next_version - 1,
                previous_state=previous_state,
                next_state=next_state,
                state_version=next_version,
                automation_id=str(row["automation_id"]),
                automation_version=int(row["automation_version"]),
                extraction_schema_version=int(row["extraction_schema_version"]),
                calendar_principal_key=str(row["calendar_principal_key"]),
                transition_kind=next_state,
                failure_code=failure_code,
                created_at=stamp,
                payload_id=(
                    str(row["current_payload_id"])
                    if row["current_payload_id"] is not None
                    else None
                ),
                payload_sha256=(
                    str(row["current_payload_sha256"])
                    if row["current_payload_sha256"] is not None
                    else None
                ),
            )
            updated = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if updated is None:
            raise RuntimeError("Automation review transition was not readable")
        return _automation_run(updated)

    def automation_run_for_message(self, message_id: str) -> AutomationRun | None:
        with self.connection() as db:
            row = _automation_run_for_message(db, message_id)
        return _automation_run(row) if row is not None else None

    def calendar_write_outcome_for_message(self, message_id: str) -> dict[str, object] | None:
        with self.connection() as db:
            return _calendar_write_outcome_for_message(db, message_id)

    def automation_run(self, run_id: str) -> AutomationRun | None:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM automation_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return _automation_run(row) if row is not None else None

    def automation_events(self, run_id: str) -> list[AutomationEvent]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT * FROM automation_events
                WHERE run_id = ? ORDER BY sequence_no""",
                (run_id,),
            ).fetchall()
        return [_automation_event(row) for row in rows]

    def reserve_analysis_request(
        self,
        message_id: str,
        body_char_limit: int,
        now: datetime | None = None,
    ) -> AnalysisRequest:
        if body_char_limit < 1:
            raise ValueError("body_char_limit must be positive")
        request_id = str(uuid.uuid4())
        context_at = (now or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                raise KeyError(message_id)
            row = db.execute(
                """SELECT status, analysis_request_id, analysis_context_at,
                analysis_body_char_limit FROM messages WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
            if row is None:
                raise KeyError(message_id)
            if row["status"] != "pending":
                raise RuntimeError("Analysis request can only be reserved for a pending message")
            values = (
                row["analysis_request_id"],
                row["analysis_context_at"],
                row["analysis_body_char_limit"],
            )
            if all(value is None for value in values):
                db.execute(
                    """UPDATE messages SET analysis_request_id = ?, analysis_context_at = ?,
                    analysis_body_char_limit = ? WHERE message_id = ? AND status = 'pending'""",
                    (request_id, context_at, body_char_limit, message_id),
                )
                return AnalysisRequest(request_id, context_at, body_char_limit)
            if any(value is None for value in values):
                raise RuntimeError("Pending message has incomplete analysis request state")
            return AnalysisRequest(str(values[0]), str(values[1]), int(values[2]))

    def pending_delivery(
        self, now: datetime | None = None, limit: int = 25
    ) -> list[AnalyzedMessage]:
        stamp = (now or datetime.now(UTC)).isoformat()
        with self.connection() as db:
            eligible = removal.CONTENT.available_sql("m") if removal.has_schema(db) else "1"
            rows = db.execute(
                f"""SELECT message_id, sender, sender_name, subject, received_at, attempts,
                fallback_notified_at, category, priority, summary, action_required,
                suggested_action, deadline_text, deadline_iso, confidence,
                analysis_body_chars, analysis_body_source_chars FROM logical_messages AS m
                WHERE ({eligible}) AND status = 'analyzed'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY received_at LIMIT ?""",
                (stamp, limit),
            ).fetchall()
        return [AnalyzedMessage(**dict(row)) for row in rows]

    def record_failure(self, message_id: str, error: str, attempts: int) -> None:
        delays = (5, 15, 60, 360, 1440)
        delay = delays[min(attempts, len(delays) - 1)]
        retry = datetime.now(UTC) + timedelta(minutes=delay)
        with self.connection() as db:
            db.execute(
                """UPDATE messages SET attempts = attempts + 1, next_retry_at = ?,
                last_error = ? WHERE message_id = ?""",
                (retry.isoformat(), error[:500], message_id),
            )

    def record_analysis_failure(
        self,
        message_id: str,
        error: str,
        attempts: int,
        *,
        retryable: bool,
        error_code: str | None = None,
        retry_after_seconds: int | None = None,
        now: datetime | None = None,
    ) -> None:
        if retry_after_seconds is not None and retry_after_seconds < 1:
            raise ValueError("retry_after_seconds must be positive")
        current = now or datetime.now(UTC)
        if retryable:
            if retry_after_seconds is None:
                delays = (5, 15, 60, 360, 1440)
                next_retry = current + timedelta(minutes=delays[min(attempts, len(delays) - 1)])
            else:
                next_retry = current + timedelta(seconds=retry_after_seconds)
        else:
            next_retry = None
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE messages SET attempts = attempts + 1, next_retry_at = ?,
                last_error = ?, analysis_retryable = ?, analysis_error_code = ?,
                analysis_retry_after_seconds = ?
                WHERE message_id = ? AND status = 'pending'""",
                (
                    next_retry.isoformat() if next_retry else None,
                    error[:500],
                    int(retryable),
                    error_code,
                    retry_after_seconds,
                    message_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Analysis failure target is no longer pending")

    def requeue_analysis(self, message_id: str) -> str:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT status, analysis_retryable
                FROM messages WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
            if row is None:
                raise KeyError(message_id)
            if row["status"] != "pending" or row["analysis_retryable"] != 0:
                raise RuntimeError("Message does not have a permanently paused analysis")
            db.execute(
                """UPDATE messages SET attempts = 0, next_retry_at = NULL,
                analysis_request_id = NULL, analysis_context_at = NULL,
                analysis_body_char_limit = NULL, analysis_retryable = NULL,
                analysis_error_code = NULL, analysis_retry_after_seconds = NULL
                WHERE message_id = ?""",
                (message_id,),
            )
        return "requeued"

    def mark_fallback_notified(self, message_id: str) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                return
            db.execute(
                "UPDATE messages SET fallback_notified_at = ? WHERE message_id = ?",
                (datetime.now(UTC).isoformat(), message_id),
            )

    def mark_skipped(self, message_id: str) -> None:
        with self.connection() as db:
            db.execute(
                """UPDATE messages SET status='skipped', next_retry_at=NULL,
                last_error='message unavailable (skipped)', analysis_request_id=NULL,
                analysis_context_at=NULL, analysis_body_char_limit=NULL,
                analysis_retryable=NULL, analysis_error_code=NULL,
                analysis_retry_after_seconds=NULL WHERE message_id = ?""",
                (message_id,),
            )

    def mark_analyzed(
        self,
        message_id: str,
        result: dict[str, object],
        *,
        mailbox_identity_key: str,
        body_chars: int | None,
        body_source_chars: int | None,
        scheduling_automation_principal_key: str | None = None,
        now: datetime | None = None,
    ) -> None:
        if len(mailbox_identity_key) != 64 or any(
            character not in "0123456789abcdef" for character in mailbox_identity_key
        ):
            raise ValueError("mailbox identity key must be a lower-case SHA-256 digest")
        if scheduling_automation_principal_key is not None and (
            not isinstance(scheduling_automation_principal_key, str)
            or len(scheduling_automation_principal_key) != 64
        ):
            raise ValueError("scheduling automation principal key must be a 64-character string")
        admitted_at = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = admitted_at.isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                raise KeyError(message_id)
            source = db.execute(
                """SELECT status, provider, account_id, provider_message_id, discovered_at,
                    mailbox_identity_key, sender, sender_name, subject
                FROM messages WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
            if source is None:
                raise KeyError(message_id)
            if source["status"] != "pending":
                raise RuntimeError("Analysis can only complete for a pending message")
            current_identity = db.execute(
                """SELECT mailbox_identity_key FROM mail_accounts
                WHERE provider = ? AND account_id = ?""",
                (source["provider"], source["account_id"]),
            ).fetchone()
            if (
                current_identity is None
                or current_identity["mailbox_identity_key"] != mailbox_identity_key
                or source["mailbox_identity_key"] != mailbox_identity_key
            ):
                raise MailboxIdentityChanged("mailbox identity changed")
            revision_row = db.execute(
                "SELECT revision FROM automation_rule_set WHERE id = 1"
            ).fetchone()
            if revision_row is None:
                raise RuntimeError("automation rule-set authority is missing")
            rules_revision = int(revision_row["revision"])
            rules = self._current_match_rules(db)
            attachment_count = db.execute(
                """SELECT COUNT(*) AS count FROM message_attachments
                WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
            if attachment_count is None:
                raise RuntimeError("automation attachment count is unavailable")
            evaluation_error: str | None = None
            matched = []
            if int(attachment_count["count"]) > MAX_AUTOMATION_ATTACHMENTS:
                evaluation_error = "automation_fanout_limit"
            else:
                attachment_rows = db.execute(
                    """SELECT part_id, attachment_id, filename, media_type, byte_size,
                        position, byte_size_known
                    FROM message_attachments WHERE message_id = ?
                    ORDER BY position, part_id""",
                    (message_id,),
                ).fetchall()
                attachments = [
                    AttachmentDescriptor(
                        part_id=str(row["part_id"]),
                        attachment_id=(
                            str(row["attachment_id"]) if row["attachment_id"] is not None else None
                        ),
                        filename=str(row["filename"]),
                        media_type=str(row["media_type"]),
                        byte_size=int(row["byte_size"]),
                        position=int(row["position"]),
                        byte_size_known=bool(row["byte_size_known"]),
                    )
                    for row in attachment_rows
                ]
                try:
                    matched = match_rules(
                        rules,
                        provider=str(source["provider"]),
                        account_id=str(source["account_id"]),
                        mailbox_identity_key=mailbox_identity_key,
                        sender=str(source["sender"]),
                        sender_name=(
                            str(source["sender_name"])
                            if source["sender_name"] is not None
                            else None
                        ),
                        subject=str(source["subject"]),
                        result=result,
                        attachments=attachments,
                    )
                except AutomationFanoutLimit:
                    evaluation_error = "automation_fanout_limit"
            updated = db.execute(
                """UPDATE messages SET status='analyzed', analysis_at=?, attempts=0,
                next_retry_at=NULL, last_error=NULL, analysis_request_id=NULL,
                analysis_context_at=NULL, analysis_body_char_limit=NULL,
                analysis_retryable=NULL, analysis_error_code=NULL,
                analysis_retry_after_seconds=NULL,
                category=?, priority=?, summary=?, action_required=?, suggested_action=?,
                deadline_text=?, deadline_iso=?, confidence=?,
                analysis_body_chars=?, analysis_body_source_chars=?,
                rules_revision_at_analysis=?, rules_evaluation_error=?
                WHERE message_id=? AND status='pending'""",
                (
                    stamp,
                    result["category"],
                    result["priority"],
                    result["summary"],
                    int(bool(result["action_required"])),
                    result.get("suggested_action"),
                    result.get("deadline_text"),
                    result.get("deadline_iso"),
                    result["confidence"],
                    body_chars,
                    body_source_chars,
                    rules_revision,
                    evaluation_error,
                    message_id,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Analysis completion lost its expected-state race")
            if evaluation_error is None:
                event_id = _message_suppression_key(
                    str(source["provider"]),
                    str(source["account_id"]),
                    str(source["provider_message_id"]),
                    mailbox_identity_key,
                )
                for fire in matched:
                    _insert_automation_fire(
                        db,
                        fire_id=str(uuid.uuid4()),
                        request_id=str(uuid.uuid4()),
                        event_id=event_id,
                        rule_id=fire.rule_id,
                        rule_version=fire.rule_version,
                        message_id=message_id,
                        part_id=fire.part_id,
                        provider=str(source["provider"]),
                        account_id=str(source["account_id"]),
                        mailbox_identity_key=mailbox_identity_key,
                        stamp=stamp,
                    )
            if (
                scheduling_automation_principal_key is not None
                and result["category"] == "scheduling"
            ):
                _admit_scheduling_automation(
                    db,
                    provider=str(source["provider"]),
                    account_id=str(source["account_id"]),
                    calendar_principal_key=scheduling_automation_principal_key,
                    provider_message_id=str(source["provider_message_id"]),
                    mailbox_identity_key=mailbox_identity_key,
                    created_at=stamp,
                    expires_at=_automation_expiry(str(source["discovered_at"]), admitted_at),
                )

    def mark_delivery_complete(self, message_id: str, notified: bool) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                return
            db.execute(
                """UPDATE messages SET status='summarized', next_retry_at=NULL,
                last_error=NULL, notified_at=? WHERE message_id=?""",
                (datetime.now(UTC).isoformat() if notified else None, message_id),
            )

    def notification_intents(
        self,
        limit: int = 25,
        *,
        kind: str | None = None,
    ) -> list[NotificationIntent]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            message_eligible = removal.CONTENT.available_sql("m") if removal.has_schema(db) else "1"
            source_eligible = (
                _automation_source_available_sql("r", eligibility=removal.CONTENT)
                if removal.has_schema(db)
                else "1"
            )
            rows = db.execute(
                f"""SELECT subject_type, subject_id, revision, message_id, kind,
                    sender, sender_name, subject, analysis_at, priority, summary,
                    suggested_action, deadline_iso, last_error,
                    analysis_body_chars, analysis_body_source_chars
                FROM (
                SELECT 'message' AS subject_type, message_id AS subject_id,
                COALESCE(analysis_at, 'fallback') AS revision, message_id,
                CASE WHEN status = 'analyzed' THEN 'analysis' ELSE 'fallback' END AS kind,
                sender, sender_name, subject, analysis_at, priority, summary,
                suggested_action, deadline_iso, last_error,
                analysis_body_chars, analysis_body_source_chars, received_at AS sort_at
                FROM logical_messages AS m
                WHERE ({message_eligible}) AND (
                    (status = 'analyzed' AND notified_at IS NULL)
                    OR (status = 'pending' AND last_error IS NOT NULL
                        AND fallback_notified_at IS NULL))
                UNION ALL
                SELECT 'automation_run' AS subject_type, r.run_id AS subject_id,
                    CAST(r.state_version AS TEXT) AS revision, r.run_id AS message_id,
                    'automation_review' AS kind,
                    COALESCE(m.sender, 'Email Watcher') AS sender,
                    m.sender_name,
                    COALESCE(m.subject, 'Scheduling request') AS subject,
                    r.updated_at AS analysis_at, 'normal' AS priority,
                    CASE r.failure_code
                        WHEN 'validation_rejected' THEN
                            'A scheduling mention could not be validated safely.'
                        WHEN 'reschedule_not_supported' THEN
                            'A reschedule request needs manual review.'
                        WHEN 'cancellation_not_supported' THEN
                            'A cancellation request needs manual review.'
                        WHEN 'source_unavailable' THEN
                            'The scheduling source is no longer available for review.'
                        WHEN 'source_changed' THEN
                            'The scheduling source changed before extraction completed.'
                        WHEN 'source_invalid' THEN
                            'The scheduling source could not be processed safely.'
                        ELSE 'A scheduling mention needs manual review.'
                    END AS summary,
                    NULL AS suggested_action, NULL AS deadline_iso,
                    r.failure_code AS last_error, NULL AS analysis_body_chars,
                    NULL AS analysis_body_source_chars, r.updated_at AS sort_at
                FROM automation_runs AS r
                LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
                LEFT JOIN messages AS m
                  ON m.provider = r.provider
                 AND m.account_id = r.account_id
                 AND (
                     (i.mailbox_identity_key IS NOT NULL
                      AND m.mailbox_identity_key = i.mailbox_identity_key
                      AND message_source_key(
                            m.provider, m.account_id, m.provider_message_id,
                            m.mailbox_identity_key
                          ) = r.source_message_key)
                     OR (i.mailbox_identity_key IS NULL
                         AND m.mailbox_identity_key IS NULL
                         AND message_source_key(
                                m.provider, m.account_id, m.provider_message_id
                             ) = r.source_message_key)
                 )
                WHERE r.state IN ('ambiguous', 'manual_review', 'source_unavailable')
                  AND r.review_notified_at IS NULL
                  AND NOT {_RUN_OF_A_CHILD_ROW}
                  AND ({source_eligible})
                ) AS intents
                WHERE (? IS NULL OR kind = ?)
                ORDER BY sort_at LIMIT ?""",
                (kind, kind, limit),
            ).fetchall()
        return [NotificationIntent(**dict(row)) for row in rows]

    def notification_intent_count(self) -> int:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            message_eligible = removal.CONTENT.available_sql("m") if removal.has_schema(db) else "1"
            source_eligible = (
                _automation_source_available_sql("r", eligibility=removal.CONTENT)
                if removal.has_schema(db)
                else "1"
            )
            row = db.execute(
                f"""SELECT
                    (SELECT COUNT(*) FROM logical_messages AS m
                     WHERE ({message_eligible}) AND (
                         (status = 'analyzed' AND notified_at IS NULL)
                         OR (status = 'pending' AND last_error IS NOT NULL
                             AND fallback_notified_at IS NULL)))
                    +
                    (SELECT COUNT(*) FROM automation_runs AS r
                     WHERE r.state IN ('ambiguous', 'manual_review', 'source_unavailable')
                       AND r.review_notified_at IS NULL
                       AND NOT {_RUN_OF_A_CHILD_ROW}
                       AND ({source_eligible})) AS count"""
            ).fetchone()
        return int(row["count"])

    def acknowledge_notification(
        self,
        *,
        message_id: str,
        kind: str,
        analysis_at: str | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        revision: str | None = None,
    ) -> str:
        if kind not in {"analysis", "fallback", "automation_review"}:
            raise ValueError("Notification kind is not supported")
        if subject_type is not None or subject_id is not None or revision is not None:
            if not subject_type or not subject_id or revision is None:
                raise ValueError("Notification subject identity must be complete")
            if message_id != subject_id:
                raise ValueError("Notification compatibility identity does not match its subject")
        if kind == "automation_review":
            if subject_type not in {None, "automation_run"}:
                raise ValueError("Automation notification subject is invalid")
            run_id = subject_id or message_id
            state_version_text = revision or analysis_at
            try:
                state_version = int(state_version_text or "")
            except ValueError as exc:
                raise ValueError("Automation notification revision is invalid") from exc
            stamp = datetime.now(UTC).isoformat()
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                if not _automation_source_available(db, run_id, eligibility=removal.CONTENT):
                    raise KeyError(run_id)
                row = db.execute(
                    """SELECT state, state_version, review_notified_at
                    FROM automation_runs WHERE run_id = ?""",
                    (run_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(run_id)
                if int(row["state_version"]) != state_version or str(row["state"]) not in {
                    "ambiguous",
                    "manual_review",
                    "source_unavailable",
                }:
                    raise RuntimeError("Automation notification intent is no longer current")
                if row["review_notified_at"] is not None:
                    return "already_acknowledged"
                changed = db.execute(
                    """UPDATE automation_runs SET review_notified_at = ?
                    WHERE run_id = ? AND state_version = ? AND review_notified_at IS NULL""",
                    (stamp, run_id, state_version),
                )
                if changed.rowcount != 1:
                    raise RuntimeError("Automation notification acknowledgement lost its race")
            return "acknowledged"
        if kind == "analysis" and not analysis_at:
            raise ValueError("analysis_at is required for an analysis notification")

        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not removal.CONTENT.message_available(db, message_id):
                raise KeyError(message_id)
            row = db.execute(
                """SELECT status, analysis_at, fallback_notified_at, notified_at, last_error
                FROM messages WHERE message_id = ?""",
                (message_id,),
            ).fetchone()
            if row is None:
                raise KeyError(message_id)

            if kind == "fallback":
                if row["fallback_notified_at"] is not None:
                    return "already_acknowledged"
                if row["status"] != "pending" or row["last_error"] is None:
                    raise RuntimeError("Fallback notification intent is no longer current")
                db.execute(
                    "UPDATE messages SET fallback_notified_at = ? WHERE message_id = ?",
                    (stamp, message_id),
                )
                return "acknowledged"

            if row["analysis_at"] != analysis_at:
                raise RuntimeError("Analysis notification intent is no longer current")
            if row["status"] == "summarized" and row["notified_at"] is not None:
                return "already_acknowledged"
            if row["status"] != "analyzed":
                raise RuntimeError("Analysis notification intent is no longer current")
            db.execute(
                """UPDATE messages SET status='summarized', next_retry_at=NULL,
                last_error=NULL, notified_at=? WHERE message_id=?""",
                (stamp, message_id),
            )
            return "acknowledged"

    def recent(self, limit: int) -> list[dict[str, object]]:
        items, _ = self.query_inbox(limit=limit)
        # The legacy recent projection has no thread-entry identity contract.
        # Keep that shape at its owner; only inbox.query exposes the new selector.
        for item in items:
            del item["thread_entry_ref"]
        return items

    def query_inbox(
        self,
        *,
        limit: int,
        cursor: tuple[str, str] | None = None,
        sender: str | None = None,
        sender_query: str | None = None,
        priority: str | None = None,
        category: str | None = None,
        status: str | None = None,
        keyword: str | None = None,
        provider: str | None = None,
        account_id: str | None = None,
    ) -> tuple[list[dict[str, object]], tuple[str, str] | None]:
        clauses: list[str] = []
        parameters: list[object] = []
        if cursor is not None:
            clauses.append("(received_at < ? OR (received_at = ? AND message_id < ?))")
            parameters.extend((cursor[0], cursor[0], cursor[1]))
        predicates, values = _inbox_filter_predicates(
            sender=sender,
            sender_query=sender_query,
            priority=priority,
            category=category,
            status=status,
            keyword=keyword,
            provider=provider,
            account_id=account_id,
        )
        clauses.extend(predicates)
        parameters.extend(values)

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(limit + 1)
        with self.connection() as db:
            rows = db.execute(
                _INBOX_ITEM_SELECT + f"{where} ORDER BY received_at DESC, message_id DESC LIMIT ?",
                parameters,
            ).fetchall()
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            items = self._hydrate_inbox_rows(db, page_rows)
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = (str(last["received_at"]), str(last["message_id"]))
        return items, next_cursor

    def inbox_records_for_thread_page(
        self,
        db: sqlite3.Connection,
        *,
        provider: str,
        account_id: str,
        mailbox_identity_key: str | None,
        thread_key: str,
        message_ids: Sequence[str],
    ) -> dict[str, dict[str, object]]:
        """Project existing Inbox records using the thread reader's snapshot."""
        if not message_ids:
            return {}
        placeholders = ", ".join("?" for _ in message_ids)
        rows = db.execute(
            _INBOX_ITEM_SELECT
            + f"""
            WHERE m.provider = ? AND m.account_id = ? AND m.thread_key = ?
            AND {_effective_message_identity_sql("m")} IS ?
            AND m.message_id IN ({placeholders})""",
            (provider, account_id, thread_key, mailbox_identity_key, *message_ids),
        ).fetchall()
        return {str(item["message_id"]): item for item in self._hydrate_inbox_rows(db, rows)}

    def _hydrate_inbox_rows(
        self, db: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> list[dict[str, object]]:
        items = [dict(row) for row in rows]
        for item in items:
            item["thread_entry_ref"] = {
                "provider": item["provider"],
                "account_id": item["account_id"],
                "mailbox_identity_key": item.pop("thread_entry_identity"),
                "message_id": item["message_id"],
            }
            if item["analysis_retryable"] is not None:
                item["analysis_retryable"] = bool(item["analysis_retryable"])
            body_chars = item.pop("analysis_body_chars")
            body_source_chars = item.pop("analysis_body_source_chars")
            item["body_analyzed_chars"] = body_chars
            item["body_source_chars"] = body_source_chars
            item["body_truncated"] = body_was_truncated(body_chars, body_source_chars)
            admission_kind = item.pop("admission_kind")
            admission_selector_id = item.pop("admission_selector_id")
            admission_display_name = item.pop("admission_display_name")
            admitted_at = item.pop("admitted_at")
            item["admission"] = (
                {
                    "kind": admission_kind,
                    "selector_id": admission_selector_id,
                    "display_name": admission_display_name,
                    "admitted_at": admitted_at,
                }
                if admission_kind is not None
                else None
            )
        if not items:
            return []
        message_ids = [str(item["message_id"]) for item in items]
        placeholders = ",".join("?" for _ in message_ids)
        attachment_rows = db.execute(
            f"""SELECT message_id, part_id, attachment_id, filename, media_type, byte_size,
                byte_size_known
            FROM message_attachments WHERE message_id IN ({placeholders})
            ORDER BY message_id, position""",
            message_ids,
        ).fetchall()
        fire_rows = db.execute(
            f"""SELECT fire_id, rule_id, rule_version, message_id, part_id,
                state, state_version, reason, job_id, prepared_identity_sha256, updated_at
            FROM automation_fires WHERE message_id IN ({placeholders})
            ORDER BY created_at, fire_id""",
            message_ids,
        ).fetchall()
        connect_rows = db.execute(
            f"""SELECT latest.*,
                d.required_manifest_features_json AS dispatch_required_manifest_features_json,
                d.state AS dispatch_state,
                d.next_attempt_at AS dispatch_next_attempt_at,
                d.last_error_code AS dispatch_error_code,
                d.last_error_message AS dispatch_error_message
            FROM (
                SELECT
                job_id, message_id, part_id, protocol_version,
                capability_id, capability_version,
                provider_app_id, provider_app_version, provider_instance_id,
                invocation_fingerprint,
                input_artifact_id, input_media_type, input_byte_size, input_sha256,
                input_display_name, source_app_id,
                request_json, status,
                output_artifact_id, output_media_type, output_byte_size, output_sha256,
                summary_version, summary_text, warnings_json,
                NULL AS result_json, result_metadata_json,
                error_code, error_message, error_retryable, created_at, updated_at
                FROM (
                SELECT
                    job_id, message_id, part_id, protocol_version,
                    capability_id, capability_version,
                    provider_app_id, provider_app_version, provider_instance_id,
                    invocation_fingerprint,
                    input_artifact_id, input_media_type, input_byte_size, input_sha256,
                    input_display_name, source_app_id,
                    request_json, status,
                    output_artifact_id, output_media_type, output_byte_size, output_sha256,
                    summary_version, summary_text, warnings_json, result_metadata_json,
                    error_code, error_message, error_retryable, created_at, updated_at,
                    ROW_NUMBER() OVER (
                    PARTITION BY message_id, part_id, protocol_version,
                        capability_id, capability_version, invocation_fingerprint
                    ORDER BY created_at DESC, rowid DESC
                    ) AS recency
                    FROM connect_attachment_jobs
                    WHERE message_id IN ({placeholders})
                ) AS ranked
                WHERE recency = 1
                   OR EXISTS (
                        SELECT 1 FROM automation_fires AS fire
                        WHERE fire.job_id = ranked.job_id
                   )
            ) AS latest
            LEFT JOIN connect_job_dispatch AS d ON d.job_id = latest.job_id
            ORDER BY latest.created_at DESC""",
            message_ids,
        ).fetchall()
        queue_rows = db.execute(
            """SELECT j.job_id, j.provider_app_id, j.provider_instance_id,
                j.created_at, d.state
            FROM connect_attachment_jobs AS j
            JOIN connect_job_dispatch AS d ON d.job_id = j.job_id
            WHERE j.protocol_version = 2
              AND j.status IN ('requested', 'accepted', 'processing')
              AND d.state IN ('waiting', 'dispatching', 'reconciling', 'provider_owned')
              AND (
                  d.automation_paused_at IS NULL
                  OR d.state IN ('dispatching', 'reconciling', 'provider_owned')
              )
            ORDER BY j.provider_app_id, j.provider_instance_id,
                CASE
                    WHEN d.state = 'dispatching' THEN 0
                    WHEN d.state IN ('reconciling', 'provider_owned') THEN 1
                    ELSE 2 END,
                j.created_at, j.job_id"""
        ).fetchall()
        queue_positions: dict[str, int] = {}
        current_lane: tuple[str, str] | None = None
        lane_position = 0
        for row in queue_rows:
            lane = (str(row["provider_app_id"]), str(row["provider_instance_id"]))
            if lane != current_lane:
                current_lane = lane
                lane_position = 0
            queue_positions[str(row["job_id"])] = lane_position
            lane_position += 1
        proposal_rows = db.execute(
            f"""SELECT p.*, r.state AS run_state, r.state_version, r.provider, r.account_id,
                a.display_name AS account_display_name,
                a.address AS account_address, m.message_id,
                w.status AS write_status, w.graph_event_id
            FROM automation_proposal_payloads AS p
            JOIN automation_runs AS r
              ON r.run_id = p.run_id AND r.current_payload_id = p.payload_id
            LEFT JOIN automation_calendar_writes AS w ON w.run_id = r.run_id
            LEFT JOIN automation_run_source_identities AS i ON i.run_id = r.run_id
            {_scheduling_source_join_sql("r", "i", "source", "m")}
            JOIN mail_accounts AS a
              ON a.provider = r.provider AND a.account_id = r.account_id
            WHERE m.message_id IN ({placeholders})
              AND (
                  (r.state IN (
                      'awaiting_confirmation', 'declined', 'write_authorized', 'writing',
                      'unresolved', 'reconciling', 'completed', 'failed'
                  ) AND p.status = 'accepted')
                  OR (r.state = 'manual_review' AND p.status = 'no_suggestions')
              )""",
            message_ids,
        ).fetchall()
        attachments_by_message: dict[str, list[dict[str, object]]] = {
            message_id: [] for message_id in message_ids
        }
        for row in attachment_rows:
            attachment = dict(row)
            message_id = str(attachment.pop("message_id"))
            attachment.pop("byte_size_known", None)
            attachments_by_message[message_id].append(attachment)
        connect_by_attachment: dict[tuple[str, str], list[dict[str, object]]] = {}
        for row in connect_rows:
            key = (
                str(row["message_id"]),
                str(row["part_id"]),
                str(row["capability_id"]),
                str(row["capability_version"]),
            )
            item: dict[str, object] = {
                "job_id": str(row["job_id"]),
                "capability_id": key[2],
                "capability_version": key[3],
                "status": str(row["status"]),
                "updated_at": str(row["updated_at"]),
            }
            if int(row["protocol_version"]) == 2:
                if row["dispatch_state"] is None:
                    raise RuntimeError("Connect v2 inbox result is missing dispatch state")
                request_json = row["request_json"]
                if not isinstance(request_json, bytes):
                    raise RuntimeError("Connect v2 job is missing its durable request")
                request = _decode_v2_request(request_json)
                item["protocol_version"] = 2
                item["provider"] = {
                    "app_id": str(row["provider_app_id"]),
                    "version": str(row["provider_app_version"]),
                    "instance_id": str(row["provider_instance_id"]),
                }
                item["parameters"] = _canonical_v2_parameters(request.get("parameters"))
                item["required_manifest_features"] = list(
                    connect.validate_manifest_features(
                        json.loads(row["dispatch_required_manifest_features_json"])
                    )
                )
                item["dispatch_state"] = str(row["dispatch_state"])
                item["queue_ahead"] = queue_positions.get(str(row["job_id"]), 0)
                item["next_attempt_at"] = row["dispatch_next_attempt_at"]
                if (
                    row["dispatch_error_code"] is not None
                    and row["dispatch_error_message"] is not None
                ):
                    item["dispatch_error"] = {
                        "code": str(row["dispatch_error_code"]),
                        "message": str(row["dispatch_error_message"]),
                    }
            if row["status"] == "completed":
                completed = ConnectJob(
                    **{name: row[name] for name in ConnectJob.__dataclass_fields__}
                )
                if completed.protocol_version == 1:
                    item["summary"] = {
                        "summary_version": completed.summary_version,
                        "text": completed.summary_text,
                        "warnings": self.completed_connect_warnings(completed),
                    }
                else:
                    metadata_json = row["result_metadata_json"]
                    if not isinstance(metadata_json, bytes):
                        raise RuntimeError(
                            "Completed Connect v2 job is missing its durable result metadata"
                        )
                    item["outputs"] = _decode_generic_result_metadata(metadata_json)
            elif row["status"] == "failed":
                item["error"] = {
                    "code": str(row["error_code"]),
                    "message": str(row["error_message"]),
                    "retryable": bool(row["error_retryable"]),
                }
            connect_by_attachment.setdefault((key[0], key[1]), []).append(item)
        fires_by_attachment: dict[tuple[str, str], list[dict[str, object]]] = {}
        for row in fire_rows:
            key = (str(row["message_id"]), str(row["part_id"]))
            fires_by_attachment.setdefault(key, []).append(
                {
                    "fire_id": str(row["fire_id"]),
                    "rule_id": str(row["rule_id"]),
                    "rule_version": int(row["rule_version"]),
                    "state": str(row["state"]),
                    "state_version": int(row["state_version"]),
                    "reason": str(row["reason"]) if row["reason"] is not None else None,
                    "job_id": str(row["job_id"]) if row["job_id"] is not None else None,
                    "prepared_identity_sha256": (
                        str(row["prepared_identity_sha256"])
                        if row["prepared_identity_sha256"] is not None
                        else None
                    ),
                    "updated_at": str(row["updated_at"]),
                }
            )
        proposal_by_message: dict[str, dict[str, object]] = {}
        proposal_fields = AutomationProposalPayload.__dataclass_fields__
        for row in proposal_rows:
            proposal = AutomationProposalPayload(**{name: row[name] for name in proposal_fields})
            proposal_by_message[str(row["message_id"])] = {
                "run_id": proposal.run_id,
                "state": str(row["run_state"]),
                "state_version": int(row["state_version"]),
                "proposal_version": proposal.proposal_version,
                "proposal_sha256": proposal.proposal_sha256,
                "status": proposal.status,
                "provider": str(row["provider"]),
                "account_id": str(row["account_id"]),
                "account_display_name": str(row["account_display_name"]),
                "account_address": (
                    str(row["account_address"]) if row["account_address"] is not None else None
                ),
                "subject": proposal.subject,
                "attendees": list(proposal.attendees),
                "start": proposal.start,
                "end": proposal.end,
                "timezone": proposal.timezone,
                "suggestion_reason": proposal.suggestion_reason,
                "empty_reason": proposal.empty_reason,
                "observed_at": proposal.observed_at,
                "expires_at": proposal.expires_at,
                "write_status": (
                    str(row["write_status"]) if row["write_status"] is not None else None
                ),
                "graph_event_id": (
                    str(row["graph_event_id"]) if row["graph_event_id"] is not None else None
                ),
            }
        for message_id, attachments in attachments_by_message.items():
            for attachment in attachments:
                capability_results = connect_by_attachment.get(
                    (message_id, str(attachment["part_id"]))
                )
                if capability_results:
                    attachment["capability_results"] = capability_results
                automation_fires = fires_by_attachment.get(
                    (message_id, str(attachment["part_id"]))
                )
                if automation_fires:
                    attachment["automation_fires"] = automation_fires
        for item in items:
            message_id = str(item["message_id"])
            item["attachments"] = attachments_by_message[message_id]
            item["calendar_proposal"] = proposal_by_message.get(message_id)
            item["calendar_write_outcome"] = _calendar_write_outcome_for_message(db, message_id)
        return items

    def _purge_followed(self, retention_days, stamp, expired_units, parameters, polled_scope):
        deleted = reviews = 0

        def members(db, *, scope=None, keys=None):
            sql = f"""SELECT f.provider,f.account_id,f.mailbox_identity_key,
                f.thread_key,m.message_id
                FROM thread_follow f JOIN logical_messages m
                ON f.provider=m.provider AND f.account_id=m.account_id
                AND f.mailbox_identity_key={_effective_message_identity_sql("m")}
                AND f.thread_key=m.thread_key WHERE f.followed=1"""
            values = ()
            if scope is not None:
                sql += " AND f.provider=? AND f.account_id=? AND f.mailbox_identity_key=?"
                values = tuple(scope)
            if keys is not None:
                if len(keys) > SOURCE_CLEANUP_LOCK_BATCH_SIZE:
                    grouped = {}
                    for offset in range(0, len(keys), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
                        chunk = keys[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
                        for key, threads in members(db, scope=scope, keys=chunk).items():
                            grouped.setdefault(key, {}).update(threads)
                    return grouped
                placeholders = ",".join("?" for _ in keys)
                sql += f" AND f.thread_key IN ({placeholders})"
                values = (*values, *keys)
            grouped = {}
            for row in db.execute(sql, values):
                grouped.setdefault(tuple(row[:3]), {}).setdefault(row[3], []).append(row[4])
            return grouped

        with self.connection() as db:
            db.execute("BEGIN")
            grouped = members(db, scope=polled_scope)
            expired = {r[0] for r in db.execute(expired_units, parameters)}
            candidates = {}
            for scope, threads in grouped.items():
                if not reconcile_state.coverage_current(
                    db, scope, now=stamp, retention_days=retention_days
                ):
                    continue
                keys = [key for key, ids in threads.items() if all(m in expired for m in ids)]
                if keys:
                    candidates[scope] = {key: _unit_rows(db, threads[key]) for key in keys}
        for scope, units in candidates.items():
            for keys, rows in self._source_cleanup_groups(units):
                with self._source_cleanup_locks(rows) as acquired, self.connection() as db:
                    if not acquired:
                        continue
                    db.execute("BEGIN IMMEDIATE")
                    if not reconcile_state.coverage_current(
                        db, scope, now=stamp, retention_days=retention_days
                    ):
                        continue
                    threads = members(db, scope=scope, keys=keys).get(scope, {})
                    ids = [m for unit in threads.values() for m in unit]
                    # The same expiry owner now scans only the candidate logical units.
                    current_expired = set()
                    for offset in range(0, len(ids), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
                        chunk = ids[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
                        current_sql, current_params = _logical_messages_past_cutoff_sql(
                            (stamp - timedelta(days=retention_days)).timestamp(),
                            stamp.timestamp(),
                            canonical_ids=chunk,
                        )
                        current_expired.update(
                            r[0] for r in db.execute(current_sql, current_params)
                        )
                    current = [
                        m
                        for unit in threads.values()
                        if all(m in current_expired for m in unit)
                        for m in unit
                    ]
                    current_rows = _unit_rows(db, current)
                    if not current_rows or not set(current_rows) <= set(rows):
                        continue
                    reviews += _mark_automation_sources_unavailable(
                        db, current_rows, updated_at=stamp.isoformat(), cause="source_unavailable"
                    )
                    for offset in range(0, len(current), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
                        chunk = current[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
                        placeholders = ",".join("?" for _ in chunk)
                        db.execute(
                            f"DELETE FROM messages WHERE message_id IN ({placeholders})", chunk
                        )
                    deleted += len(current_rows)
        return PurgeOutcome(deleted, reviews)

    def purge_with_outcome(
        self,
        retention_days: int,
        *,
        now: datetime | None = None,
        after_poll: bool = False,
        polled_scope: tuple[str, str, str] | None = None,
    ) -> PurgeOutcome:
        stamp = (now or datetime.now(UTC)).astimezone(UTC)
        removal.retire(self, retention_days, now=stamp)
        cutoff = stamp - timedelta(days=retention_days)
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        stamp_epoch = (stamp - epoch).total_seconds()
        cutoff_epoch = (cutoff - epoch).total_seconds()
        # A logical message is purged as one unit (contract D-identity), once its
        # received time, its newest copy's, is past the cutoff.
        expired_units, expiry_parameters = _logical_messages_past_cutoff_sql(
            cutoff_epoch, stamp_epoch
        )
        # Age alone is not cleanup authority for a pending logical removal.
        # Both retention paths select through the shared eligibility projection;
        # the completion owner settles its frozen targets and bytes together.
        expired_units = f"""SELECT expired.canonical FROM ({expired_units}) expired
            JOIN logical_messages visible ON visible.message_id=expired.canonical"""
        followed_expired_units = expired_units
        expired_units = f"""SELECT canonical FROM ({expired_units}) WHERE NOT EXISTS (
            SELECT 1 FROM messages m JOIN thread_follow f
                ON f.provider=m.provider AND f.account_id=m.account_id
                AND f.mailbox_identity_key={_effective_message_identity_sql("m")}
                AND f.thread_key=m.thread_key
            WHERE m.message_id=canonical AND f.followed=1)"""
        with self.connection() as db:
            expired_ids = [
                str(row["canonical"])
                for row in db.execute(
                    f"{expired_units} ORDER BY canonical", expiry_parameters
                ).fetchall()
            ]
        followed = (
            self._purge_followed(
                retention_days, stamp, followed_expired_units, expiry_parameters, polled_scope
            )
            if after_poll and polled_scope is not None
            else PurgeOutcome(0, 0)
        )
        deleted = followed.messages
        automation_review_required = followed.automation_review_required
        for offset in range(0, len(expired_ids), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
            initial = expired_ids[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
            with self.connection() as db:
                units = {key: _unit_rows(db, (key,)) for key in initial}
            for chunk, unit_rows in self._source_cleanup_groups(units):
                if not unit_rows:
                    continue
                with self._source_cleanup_locks(unit_rows) as acquired, self.connection() as db:
                    if not acquired:
                        continue
                    db.execute("BEGIN IMMEDIATE")
                    placeholders = ", ".join("?" for _ in chunk)
                    current_expired = [
                        str(row["canonical"])
                        for row in db.execute(
                            f"""SELECT canonical FROM ({expired_units})
                                WHERE canonical IN ({placeholders})""",
                            (*expiry_parameters, *chunk),
                        ).fetchall()
                    ]
                    current_rows = _unit_rows(db, current_expired)
                    automation_review_required += _mark_automation_sources_unavailable(
                        db,
                        current_rows,
                        updated_at=stamp.isoformat(),
                        cause="source_unavailable",
                    )
                    if current_expired:
                        current_placeholders = ", ".join("?" for _ in current_expired)
                        # The delete trigger removes the rows pointing at each canonical.
                        db.execute(
                            f"DELETE FROM messages WHERE message_id IN ({current_placeholders})",
                            tuple(current_expired),
                        )
                        deleted += len(current_rows)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _purge_expired_automation_tombstones(
                db,
                now=stamp.isoformat(),
            )
            db.execute(
                """DELETE FROM suppressed_messages
                    WHERE (
                          julianday(expires_at) IS NULL
                       OR julianday(expires_at) < julianday(?)
                    ) AND NOT EXISTS (
                          SELECT 1 FROM gmail_recovery_state AS recovery
                          WHERE recovery.provider = suppressed_messages.provider
                            AND recovery.account_id = suppressed_messages.account_id
                      )""",
                (stamp.isoformat(),),
            )
        return PurgeOutcome(deleted, automation_review_required)

    def purge(
        self,
        retention_days: int,
        *,
        now: datetime | None = None,
        after_poll: bool = False,
        polled_scope: tuple[str, str, str] | None = None,
    ) -> int:
        return self.purge_with_outcome(
            retention_days, now=now, after_poll=after_poll, polled_scope=polled_scope
        ).messages

    def logical_messages_within_cutoff(
        self, message_ids: Iterable[str], *, cutoff: datetime, now: datetime
    ) -> frozenset[str]:
        """The given stored messages whose logical message is within the cutoff.

        A logical message's received time is its newest copy's (contract D-scope,
        D-identity), so a message kept within it by a newer copy is analyzed,
        delivered, and served to Connect. This is what may be fetched, not what is
        kept: the purge's own decision can keep more.
        """
        ids = tuple(dict.fromkeys(message_ids))
        if not ids:
            return frozenset()
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        expired_sql, parameters = _logical_messages_past_cutoff_sql(
            (cutoff.astimezone(UTC) - epoch).total_seconds(),
            (now.astimezone(UTC) - epoch).total_seconds(),
        )
        retained: set[str] = set()
        with self.connection() as db:
            for offset in range(0, len(ids), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
                chunk = ids[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                retained.update(
                    str(row["message_id"])
                    for row in db.execute(
                        f"""WITH expired(canonical) AS ({expired_sql})
                        SELECT message_id FROM messages
                        WHERE message_id IN ({placeholders})
                          AND COALESCE(logical_of, message_id)
                              NOT IN (SELECT canonical FROM expired)""",
                        (*parameters, *chunk),
                    ).fetchall()
                )
        return frozenset(retained)

    def outbound_status(self, dedupe_key: str) -> str | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT 'sent' AS status FROM outbound_sends WHERE dedupe_key = ?
                UNION ALL
                SELECT status FROM outbound_reservations WHERE dedupe_key = ?
                LIMIT 1""",
                (dedupe_key, dedupe_key),
            ).fetchone()
        return str(row["status"]) if row else None

    def outbound_details(self, dedupe_key: str) -> dict[str, object] | None:
        with self.connection() as db:
            row = db.execute(
                """SELECT dedupe_key, recipient, subject, 'sent' AS status,
                gmail_message_id, NULL AS reserved_at, sent_at AS updated_at,
                NULL AS last_error FROM outbound_sends WHERE dedupe_key = ?
                UNION ALL
                SELECT dedupe_key, recipient, subject, status, NULL AS gmail_message_id,
                reserved_at, updated_at, last_error FROM outbound_reservations
                WHERE dedupe_key = ?
                LIMIT 1""",
                (dedupe_key, dedupe_key),
            ).fetchone()
        return dict(row) if row else None

    def outbound_was_sent(self, dedupe_key: str) -> bool:
        return self.outbound_status(dedupe_key) == "sent"

    def reserve_outbound(self, *, dedupe_key: str, recipient: str, subject: str) -> bool:
        stamp = datetime.now(UTC).isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM outbound_sends WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone():
                return False
            cursor = db.execute(
                """INSERT OR IGNORE INTO outbound_reservations(
                    dedupe_key, recipient, subject, status, reserved_at, updated_at
                ) VALUES (?, ?, ?, 'reserved', ?, ?)""",
                (dedupe_key, recipient, subject, stamp, stamp),
            )
        return cursor.rowcount == 1

    def mark_outbound_ambiguous(self, dedupe_key: str, error: str) -> None:
        with self.connection() as db:
            cursor = db.execute(
                """UPDATE outbound_reservations SET status='ambiguous', updated_at=?,
                last_error=? WHERE dedupe_key=? AND status='reserved'""",
                (datetime.now(UTC).isoformat(), error[:500], dedupe_key),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Outbound reservation is not in the reserved state")

    def reconcile_outbound_sent(self, dedupe_key: str, gmail_message_id: str) -> None:
        message_id = gmail_message_id.strip()
        if not message_id:
            raise RuntimeError("A non-empty Gmail message ID is required")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            completed = db.execute(
                "SELECT gmail_message_id FROM outbound_sends WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if completed:
                if completed["gmail_message_id"] == message_id:
                    return
                raise RuntimeError("Completed outbound send has a different Gmail message ID")
            reservation = db.execute(
                """SELECT recipient, subject FROM outbound_reservations
                WHERE dedupe_key = ?""",
                (dedupe_key,),
            ).fetchone()
            if not reservation:
                raise RuntimeError("Outbound send has no unresolved reservation")
            db.execute(
                """INSERT INTO outbound_sends(
                    dedupe_key, recipient, subject, gmail_message_id, sent_at
                ) VALUES (?, ?, ?, ?, ?)""",
                (
                    dedupe_key,
                    reservation["recipient"],
                    reservation["subject"],
                    message_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            db.execute("DELETE FROM outbound_reservations WHERE dedupe_key = ?", (dedupe_key,))

    def release_outbound(self, dedupe_key: str) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM outbound_sends WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone():
                raise RuntimeError("Cannot release a completed outbound send")
            cursor = db.execute(
                "DELETE FROM outbound_reservations WHERE dedupe_key = ?", (dedupe_key,)
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Outbound send has no unresolved reservation")

    def record_outbound(
        self,
        *,
        dedupe_key: str,
        recipient: str,
        subject: str,
        gmail_message_id: str,
    ) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            reservation = db.execute(
                """SELECT recipient, subject, status FROM outbound_reservations
                WHERE dedupe_key = ?""",
                (dedupe_key,),
            ).fetchone()
            if (
                not reservation
                or reservation["status"] != "reserved"
                or reservation["recipient"] != recipient
                or reservation["subject"] != subject
            ):
                raise RuntimeError("Outbound send has no matching active reservation")
            db.execute(
                """INSERT INTO outbound_sends(
                    dedupe_key, recipient, subject, gmail_message_id, sent_at
                ) VALUES (?, ?, ?, ?, ?)""",
                (
                    dedupe_key,
                    recipient,
                    subject,
                    gmail_message_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            db.execute("DELETE FROM outbound_reservations WHERE dedupe_key = ?", (dedupe_key,))
