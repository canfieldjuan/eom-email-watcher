from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from connect_automate import connect, entitlement
from connect_automate.locking import (
    OperationLockBusy,
    connect_lane_lock_path,
    connect_operation_lock,
    operation_lock,
    operation_lock_supported,
    operation_lock_uses_soft_fallback,
)
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from pydantic import StrictBool, TypeAdapter, ValidationError

from . import deployment, inbox_conversations, private_storage, removal, source_locks, thread_reads
from .automation.lead_capture import LeadCaptureAdapter, LeadCaptureUnavailable
from .automation.rules import (
    RuleDefinition,
    RuleValidationError,
    canonical_rule_definition,
    parse_rule_definition,
    prepare_rule_definition,
)
from .config import (
    MUTABLE_DESKTOP_SETTINGS,
    Config,
    ConfigAdmissionStaleError,
    ConfigAdmissionUnavailableError,
    ConfigAlreadyExistsError,
    ConfigError,
    ConfigInitializationOutcomeUnknownError,
    DuplicateSenderError,
    InvalidConfigInitializationError,
    InvalidSenderError,
    InvalidSettingsUpdateError,
    NtfyDisclosureConflictError,
    NtfyDisclosureOutcomeUnknownError,
    NtfyDisclosureWriteError,
    Sender,
    SenderNotFoundError,
    acknowledge_ntfy_disclosure,
    add_sender,
    admitted_config,
    config_admission_snapshot,
    exact_sender_selector_id,
    initialize_config,
    load_config,
    normalize_validated_address,
    ntfy_disclosure_status,
    printable_display_name,
    remove_sender,
    remove_senders,
    update_settings,
)
from .db import (
    AUTOMATION_FIRE_MAX_ATTEMPTS,
    AUTOMATION_FIRE_PENDING_WINDOW,
    CERTIFICATE_CAPABILITY_ID,
    CONNECT_PROVIDER_ABSENCE_DELAY_SECONDS,
    CONNECT_RETRY_DELAYS_SECONDS,
    MAX_THREAD_KEY_BYTES,
    AutomationFire,
    AutomationRuleDetail,
    AutomationRuleLimitExceeded,
    AutomationRuleNotFound,
    AutomationRuleStale,
    AutomationRuleSummary,
    AutomationRuleSystemProtected,
    CalendarEventMutation,
    CalendarEventProjection,
    CalendarGrant,
    ConnectDispatch,
    ConnectJob,
    ConnectOutput,
    ConnectQueueFull,
    GmailLabelSelector,
    GmailLabelStoreError,
    LocalRemovalHeld,
    MailAccount,
    MailboxIdentityChanged,
    MessageSource,
    NotificationIntent,
    Store,
    VendorAddressConflict,
    _require_mailbox_identity_key,
)
from .deployment import DeploymentError
from .gmail import (
    TOKEN_LOCK_TIMEOUT_SECONDS,
    GmailAuthorizationRejected,
    GmailError,
    GmailGateway,
    GmailLabel,
    GmailLabelCatalogInvalid,
    GmailLabelCatalogUnavailable,
    GmailRecoveryPageInvalid,
    GmailRecoveryPageTokenInvalid,
    gmail_credentials_configured,
)
from .imap import (
    IMAP_CONNECTION_METHOD,
    IMAP_PROVIDER,
    MAX_MESSAGE_BYTES,
    ImapError,
    ImapGateway,
    credentials_from_connection,
    imap_cursor_mailbox_identity,
    imap_mailbox_identity,
    load_credentials,
    write_credentials,
)
from .inbox_conversations import INBOX_CATEGORIES, INBOX_PRIORITIES, INBOX_STATUSES
from .mailbox import (
    DEFAULT_MAIL_ACCOUNT_ID,
    DEFAULT_MAIL_PROVIDER,
    SENT_SCOPE_NOT_POLLED,
    MailboxAccountUnavailable,
    MailboxError,
    MailboxMessageInvalid,
    MailboxMessageUnavailable,
    MailboxSession,
    mailbox_polling_session,
    mailbox_session_identity_key,
)
from .microsoft365 import (
    MICROSOFT365_PROVIDER,
    Microsoft365Error,
    Microsoft365Gateway,
    MicrosoftAuthorizationRejected,
)
from .microsoft_calendar import (
    CALENDAR_AUTHORIZATION_PROFILES,
    CALENDAR_PROPOSAL_PROFILE,
    CALENDAR_READ_PROFILE,
    CALENDAR_WRITE_PROFILE,
    CalendarDeltaRound,
    MicrosoftCalendarAuthorization,
    MicrosoftCalendarConsentPending,
    MicrosoftCalendarProposalAuthorization,
    MicrosoftCalendarReadAuthorization,
    MicrosoftCalendarWriteAuthorization,
    StaleCalendarCursor,
    calendar_delta_round,
    canonical_calendar_window,
    microsoft_cached_mailbox_principal,
    microsoft_mailbox_principal,
)
from .mime import body_was_truncated
from .notifications import PARTIAL_SUMMARY_NOTE
from .runtime import (
    MAIL_PROVIDER_NAMES,
    Runtime,
    load_mailbox_account,
    load_runtime,
    mail_account_connected,
    mail_account_token_file,
    mail_provider_connection_available,
    microsoft_calendar_read_token_file,
    microsoft_calendar_token_file,
    runtime_from_config,
)
from .service import (
    LegacyMailboxIdentityUnverified,
    decide_scheduling_proposal,
    reconcile_mailbox_session_identity,
    run_watcher_check,
)
from .text import within_utf8_bytes

PROTOCOL_VERSION = 1
AUTOMATION_DISPATCH_PHASE_SECONDS = 5.0
MAX_REQUEST_BYTES = 1_000_000
MAX_NATIVE_TEXT_OUTPUT_BYTES = 256 * 1024
MAX_INBOX_CURSOR_BYTES = 1024
MAX_CALENDAR_EVENTS_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_FIELDS = frozenset(
    {"protocol", "operation", "config_path", "payload", "admission_token"}
)
ADMISSION_REQUIRED_OPERATIONS = frozenset(
    {
        "connect.queue.pump",
        "host.operation_lock",
        "notifications.ack",
        "notifications.count_under_host_lock",
        "notifications.pending",
        "notifications.pending_under_host_lock",
        "watcher.check",
    }
)

logger = logging.getLogger(__name__)
SAFE_ATTACHMENT_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,12}\Z")


class ApiError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class DuplicateJsonMember(ValueError):
    """One JSON object repeated a member name at the same depth."""


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for name, member in pairs:
        if name in value:
            raise DuplicateJsonMember(name)
        value[name] = member
    return value


def _payload(request: dict[str, object], allowed: set[str] | None = None) -> dict[str, object]:
    value = request.get("payload", {})
    if not isinstance(value, dict):
        raise ApiError("invalid_request", "payload must be an object")
    unknown = set(value) - (allowed or set())
    if unknown:
        fields = ", ".join(sorted(unknown))
        raise ApiError("invalid_request", f"Unsupported payload fields: {fields}")
    return value


def _config_path(request: dict[str, object]) -> Path:
    value = request.get("config_path")
    if not isinstance(value, str) or not value.strip():
        raise ApiError("invalid_request", "config_path must be a non-empty string")
    return Path(value).expanduser()


def _bounded_limit(payload: dict[str, object], *, default: int, maximum: int = 500) -> int:
    value = payload.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ApiError("invalid_request", f"limit must be an integer between 1 and {maximum}")
    return value


def _optional_inbox_text(payload: dict[str, object], name: str, *, maximum: int) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ApiError(
            "invalid_request",
            f"{name} must be a non-empty string of at most {maximum} characters",
        )
    return value.strip()


def _optional_inbox_choice(
    payload: dict[str, object], name: str, choices: frozenset[str]
) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or value not in choices:
        raise ApiError("invalid_request", f"{name} must be one of: {', '.join(sorted(choices))}")
    return value


def _encode_inbox_cursor(cursor: tuple[str, str] | None) -> str | None:
    if cursor is None:
        return None
    encoded = json.dumps(
        {"message_id": cursor[1], "received_at": cursor[0], "v": 1},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return base64.urlsafe_b64encode(encoded).rstrip(b"=").decode("ascii")


def _decode_inbox_cursor(value: object) -> tuple[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_INBOX_CURSOR_BYTES * 2:
        raise ApiError("invalid_request", "cursor is invalid")
    try:
        padded = value + "=" * (-len(value) % 4)
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        if len(raw) > MAX_INBOX_CURSOR_BYTES:
            raise ValueError
        decoded = json.loads(raw)
    except (
        UnicodeDecodeError,
        UnicodeEncodeError,
        ValueError,
        binascii.Error,
        json.JSONDecodeError,
    ) as exc:
        raise ApiError("invalid_request", "cursor is invalid") from exc
    if not isinstance(decoded, dict) or set(decoded) != {
        "message_id",
        "received_at",
        "v",
    }:
        raise ApiError("invalid_request", "cursor is invalid")
    message_id = decoded["message_id"]
    received_at = decoded["received_at"]
    if (
        type(decoded["v"]) is not int
        or decoded["v"] != 1
        or not isinstance(message_id, str)
        or not 0 < len(message_id) <= 512
        or not isinstance(received_at, str)
        or not 0 < len(received_at) <= 64
    ):
        raise ApiError("invalid_request", "cursor is invalid")
    return received_at, message_id


def _admission_token(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != {
        "version",
        "revision",
        "identity",
    }:
        raise ApiError("invalid_request", "admission_token is invalid")
    revision = value.get("revision")
    identity = value.get("identity")
    if (
        type(value.get("version")) is not int
        or value["version"] != 1
        or not isinstance(revision, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", revision) is None
        or not isinstance(identity, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", identity) is None
    ):
        raise ApiError("invalid_request", "admission_token is invalid")
    return dict(value)


def _admitted_config(request: dict[str, object]) -> Config:
    token = _admission_token(request.get("admission_token"))
    try:
        return admitted_config(_config_path(request), token)
    except ConfigAdmissionStaleError as exc:
        raise ApiError("conflict", "Configuration admission snapshot changed") from exc
    except ConfigAdmissionUnavailableError as exc:
        raise ApiError(
            "configuration_error",
            "Configuration admission snapshot is unavailable",
        ) from exc


def _runtime(request: dict[str, object]) -> Runtime:
    operation = request.get("operation")
    if operation in ADMISSION_REQUIRED_OPERATIONS:
        return runtime_from_config(
            _admitted_config(request),
            config_path_already_safe=True,
        )
    return load_runtime(_config_path(request))


def _runtime_with_operation(request, owner):
    runtime = _runtime(request)
    removal.require_operation_owner(owner, runtime.store.path)
    return Runtime(runtime.config, runtime.store, runtime.model, operation=owner)


def _host_notification_intents(runtime: Runtime, limit: int) -> list[NotificationIntent]:
    if not runtime.config.notifications_enabled:
        return []
    return runtime.store.notification_intents(limit)


def _host_notification_intent_count(runtime: Runtime) -> int:
    if not runtime.config.notifications_enabled:
        return 0
    return runtime.store.notification_intent_count()


def _production_check_lock_path(config: Config) -> Path:
    return source_locks.operation_lock_path(config.database_file)


def _host_operation_lock(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Host operations require native operation locking",
        )
    return {"path": str(lock_path)}


def _require_host_delivery_compatible(runtime: Runtime) -> None:
    if runtime.config.ntfy_topic:
        raise ApiError(
            "unsupported_configuration",
            "Host delivery operations cannot run while ntfy delivery is configured",
        )


def _mail_provider(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ApiError("invalid_request", "provider must be a non-empty string")
    provider = value.strip().casefold()
    if provider not in MAIL_PROVIDER_NAMES:
        raise ApiError("unsupported_provider", "That email provider is not available")
    return provider


def _mail_account_key(payload: dict[str, object]) -> tuple[str, str]:
    provider = _mail_provider(payload.get("provider"))
    account_id = payload.get("account_id")
    if not isinstance(account_id, str) or not account_id.strip() or len(account_id) > 128:
        raise ApiError("invalid_request", "account_id must be a non-empty string")
    return provider, account_id.strip()


def _mail_account_public(runtime: Runtime, account: MailAccount) -> dict[str, object]:
    state = runtime.store.state(provider=account.provider, account_id=account.account_id)
    connected = mail_account_connected(runtime.config, account)
    return {
        "account_id": account.account_id,
        "active": account.active,
        "address": account.address,
        "connected": connected,
        "display_name": account.display_name,
        "last_check": state[1] if state else None,
        "provider": account.provider,
        # Contract D-scope: whether this account's Sent folder is in scope. An
        # account this build cannot poll is not polled, whatever it last recorded.
        "source_lock_notice": runtime.store.source_lock_notice(),
        "sent_poll_failure": (
            runtime.store.sent_poll_failure(account.provider, account.account_id)
            if connected
            else None
        ),
        "sent_scope": (
            runtime.store.sent_scope(account.provider, account.account_id)
            if connected
            else SENT_SCOPE_NOT_POLLED
        ),
    }


def _mail_accounts_public(runtime: Runtime) -> dict[str, object]:
    accounts = runtime.store.mail_accounts()
    return {
        "accounts": [_mail_account_public(runtime, account) for account in accounts],
        "providers": [
            {
                "connection_available": mail_provider_connection_available(
                    runtime.config, provider
                ),
                "connection_method": (
                    IMAP_CONNECTION_METHOD if provider == IMAP_PROVIDER else "browser_oauth"
                ),
                "display_name": display_name,
                "multiple_accounts": True,
                "provider": provider,
            }
            for provider, display_name in sorted(MAIL_PROVIDER_NAMES.items())
        ],
    }


def _install_private_token(source: Path, destination: Path) -> None:
    private_storage.validate_file(source)
    private_storage.prepare_file(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    local_copy: Path | None = None
    try:
        with FileLock(f"{destination}.lock", timeout=TOKEN_LOCK_TIMEOUT_SECONDS):
            # Windows rejects fsync on this read-only source descriptor. Durability is
            # established on the new writable copy before its atomic replacement below.
            content = source.read_bytes()
            local_copy = _write_private_file(
                destination.parent,
                ".readonly-token-",
                ".json",
                content,
                private=True,
            )
            os.replace(local_copy, destination)
            local_copy = None
    except FileLockTimeout as exc:
        raise MailboxAccountUnavailable("The email account token is busy; retry") from exc
    finally:
        if local_copy is not None:
            local_copy.unlink(missing_ok=True)


def _disconnect_mail_account_token(config: Config, account: MailAccount) -> None:
    token_file = mail_account_token_file(config, account)
    if not token_file.is_file():
        return
    try:
        with FileLock(f"{token_file}.lock", timeout=TOKEN_LOCK_TIMEOUT_SECONDS):
            token_file.unlink(missing_ok=True)
    except FileLockTimeout as exc:
        raise MailboxAccountUnavailable("The email account token is busy; retry") from exc


def _authorize_gmail_account(
    runtime: Runtime,
    account: MailAccount | None,
    *,
    reuse_valid_token: bool,
) -> dict[str, object]:
    rejected_accounts: set[tuple[str, str]] = set()
    if account is None:
        legacy = runtime.store.mail_account(DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID)
        if legacy is not None and legacy.address is None:
            legacy_token = mail_account_token_file(runtime.config, legacy)
            if legacy_token.is_file():
                try:
                    legacy_profile = GmailGateway.from_token(
                        runtime.config.gmail_credentials_file, legacy_token
                    ).profile()
                except GmailAuthorizationRejected:
                    rejected_accounts.add((legacy.provider, legacy.account_id))
                else:
                    runtime.store.update_mail_account_identity(
                        legacy.provider,
                        legacy.account_id,
                        display_name=MAIL_PROVIDER_NAMES[legacy.provider],
                        address=legacy_profile.email_address,
                        operation=runtime.operation,
                    )
    token_file = mail_account_token_file(runtime.config, account) if account else None
    if (
        account is not None
        and account.address is None
        and (token_file is None or not token_file.is_file())
        and runtime.store.mail_account_has_history(account.provider, account.account_id)
    ):
        raise ApiError(
            "account_identity_unverified",
            "The existing mailbox identity cannot be verified; connect it as a new account",
        )
    if account is not None and token_file is not None and token_file.is_file():
        try:
            current_gmail = GmailGateway.from_token(
                runtime.config.gmail_credentials_file, token_file
            )
            current_profile = current_gmail.profile()
        except GmailAuthorizationRejected as exc:
            rejected_accounts.add((account.provider, account.account_id))
            if account.address is None and runtime.store.mail_account_has_history(
                account.provider, account.account_id
            ):
                raise ApiError(
                    "account_identity_unverified",
                    "The existing mailbox identity cannot be verified; connect it as a new account",
                ) from exc
        else:
            if account.address is None:
                account = runtime.store.update_mail_account_identity(
                    account.provider,
                    account.account_id,
                    display_name=MAIL_PROVIDER_NAMES[account.provider],
                    address=current_profile.email_address,
                    operation=runtime.operation,
                )
            if reuse_valid_token and current_profile.email_address == account.address:
                return _finish_gmail_authorization(
                    runtime,
                    account,
                    current_profile.history_id,
                    current_gmail.mailbox_identity_key(),
                    credential_replaced=False,
                )

    authorization_parent = (
        token_file.parent if token_file is not None else runtime.config.database_file.parent
    )
    private_storage.ensure_directory(authorization_parent)
    authorization_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(
        prefix=".gmail-authorization-",
        dir=authorization_parent,
    ) as directory:
        staged_token = Path(directory) / "readonly-token.json"
        gmail, _changed = GmailGateway.authorize_with_status(
            runtime.config.gmail_credentials_file,
            staged_token,
            force_reauthorize=True,
        )
        profile = gmail.profile()

        activate_after_connect = False
        if account is None:
            account = runtime.store.mail_account_by_address(
                DEFAULT_MAIL_PROVIDER, profile.email_address
            )
            if account is None:
                legacy = runtime.store.mail_account(DEFAULT_MAIL_PROVIDER, DEFAULT_MAIL_ACCOUNT_ID)
                if (
                    legacy is not None
                    and legacy.address is None
                    and not runtime.store.mail_account_has_history(
                        legacy.provider, legacy.account_id
                    )
                ):
                    account = legacy
                else:
                    account = runtime.store.register_mail_account(
                        DEFAULT_MAIL_PROVIDER,
                        f"gmail-{uuid.uuid4().hex}",
                        display_name=MAIL_PROVIDER_NAMES[DEFAULT_MAIL_PROVIDER],
                        address=profile.email_address,
                        active=False,
                        operation=runtime.operation,
                    )
            active = runtime.store.active_mail_account()
            activate_after_connect = (
                active is None
                or (active.provider, active.account_id) in rejected_accounts
                or not mail_account_connected(runtime.config, active)
            )
        elif account.address is not None and profile.email_address != account.address:
            raise ApiError(
                "account_identity_mismatch",
                "The authorized mailbox does not match the selected email account",
            )

        token_file = mail_account_token_file(runtime.config, account)
        _install_private_token(staged_token, token_file)

    account = runtime.store.update_mail_account_identity(
        account.provider,
        account.account_id,
        display_name=MAIL_PROVIDER_NAMES[account.provider],
        address=profile.email_address,
        operation=runtime.operation,
    )
    if activate_after_connect and not account.active:
        account = runtime.store.activate_mail_account(
            account.provider, account.account_id, operation=runtime.operation,
        )
    return _finish_gmail_authorization(
        runtime,
        account,
        profile.history_id,
        gmail.mailbox_identity_key(),
        credential_replaced=True,
    )


def _finish_gmail_authorization(
    runtime: Runtime,
    account: MailAccount,
    cursor: str,
    mailbox_identity_key: str,
    *,
    credential_replaced: bool,
) -> dict[str, object]:
    if account.mailbox_identity_key != mailbox_identity_key:
        is_replacement = credential_replaced or account.mailbox_identity_key is not None
        account = runtime.store.reconcile_mailbox_identity(
            account.provider,
            account.account_id,
            mailbox_identity_key,
            legacy_status="replacement" if is_replacement else None,
            preserve_cursor=not is_replacement,
            operation=runtime.operation,
        )
    return _finish_mail_authorization(runtime, account, cursor)


def _finish_mail_authorization(
    runtime: Runtime,
    account: MailAccount,
    cursor: str,
) -> dict[str, object]:
    initialize_baseline = (
        runtime.store.state(provider=account.provider, account_id=account.account_id) is None
    )
    if initialize_baseline:
        runtime.store.set_state(
            cursor,
            provider=account.provider,
            account_id=account.account_id,
        )
    return {
        "account": _mail_account_public(runtime, account),
        "baseline_initialized": initialize_baseline,
    }


def _mismatched_calendar_grants_for_replacement_principal(
    runtime: Runtime,
    account: MailAccount,
    staged_mail_token: Path,
) -> tuple[CalendarGrant, ...]:
    ready_grants = tuple(
        grant
        for profile in CALENDAR_AUTHORIZATION_PROFILES
        if (grant := runtime.store.calendar_grant(account.account_id, profile)) is not None
        and grant.state == "ready"
    )
    if not ready_grants:
        return ()
    replacement = microsoft_mailbox_principal(
        runtime.config.microsoft_credentials_file,
        staged_mail_token,
    )
    return tuple(grant for grant in ready_grants if grant.principal_key != replacement.key)


def _authorize_microsoft_account(
    runtime: Runtime,
    account: MailAccount | None,
) -> dict[str, object]:
    connect_request = account is None
    if (
        account is not None
        and account.address is None
        and runtime.store.mail_account_has_history(account.provider, account.account_id)
    ):
        raise ApiError(
            "account_identity_unverified",
            "The existing mailbox identity cannot be verified; connect it as a new account",
        )

    authorization_parent = (
        mail_account_token_file(runtime.config, account).parent
        if account is not None
        else runtime.config.database_file.parent
    )
    private_storage.ensure_directory(authorization_parent, root=runtime.config.database_file.parent)
    authorization_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(
        prefix=".microsoft365-authorization-",
        dir=authorization_parent,
    ) as directory:
        staged_token = Path(directory) / "msal-cache.json"
        microsoft, _changed = Microsoft365Gateway.authorize_with_status(
            runtime.config.microsoft_credentials_file,
            staged_token,
            force_reauthorize=True,
        )
        profile = microsoft.profile()

        if account is None:
            account = runtime.store.mail_account_by_address(
                MICROSOFT365_PROVIDER,
                profile.email_address,
            )
        elif account.address is not None and profile.email_address != account.address:
            raise ApiError(
                "account_identity_mismatch",
                "The authorized mailbox does not match the selected email account",
            )

        mismatched_calendar_grants = (
            _mismatched_calendar_grants_for_replacement_principal(
                runtime,
                account,
                staged_token,
            )
            if account is not None
            else ()
        )

        initialize_baseline = (
            account is None
            or runtime.store.state(
                provider=account.provider,
                account_id=account.account_id,
            )
            is None
        )
        baseline = microsoft.initial_cursor() if initialize_baseline else None

        activate_after_connect = False
        if connect_request:
            active = runtime.store.active_mail_account()
            activate_after_connect = active is None or not mail_account_connected(
                runtime.config, active
            )
        if account is None:
            account = runtime.store.register_mail_account(
                MICROSOFT365_PROVIDER,
                f"microsoft365-{uuid.uuid4().hex}",
                display_name=MAIL_PROVIDER_NAMES[MICROSOFT365_PROVIDER],
                address=profile.email_address,
                active=False,
                operation=runtime.operation,
            )
        token_file = mail_account_token_file(runtime.config, account)
        _install_private_token(staged_token, token_file)
        for grant in mismatched_calendar_grants:
            if not runtime.store.revoke_calendar_grant_if_current(grant):
                raise ApiError(
                    "calendar_state_changed",
                    "The calendar authorization changed during mailbox reconnection; retry",
                )

    account = runtime.store.update_mail_account_identity(
        account.provider,
        account.account_id,
        display_name=MAIL_PROVIDER_NAMES[account.provider],
        address=profile.email_address,
        operation=runtime.operation,
    )
    if activate_after_connect and not account.active:
        account = runtime.store.activate_mail_account(
            account.provider, account.account_id, operation=runtime.operation,
        )
    if initialize_baseline:
        assert baseline is not None
        return _finish_mail_authorization(runtime, account, baseline)
    return {
        "account": _mail_account_public(runtime, account),
        "baseline_initialized": False,
    }


def _connect_imap_account(
    runtime: Runtime,
    account: MailAccount | None,
    connection: object,
) -> dict[str, object]:
    credentials = credentials_from_connection(connection)
    if account is not None and account.address != credentials.email_address:
        raise ApiError(
            "account_identity_mismatch",
            "The mailbox address does not match the selected email account",
        )

    previous_mailbox_identity: str | None = None
    if account is not None:
        current_credentials = mail_account_token_file(runtime.config, account)
        if current_credentials.is_file():
            try:
                previous_mailbox_identity = imap_mailbox_identity(
                    load_credentials(current_credentials)
                )
            except ImapError:
                previous_mailbox_identity = None
        if previous_mailbox_identity is None:
            state = runtime.store.state(provider=account.provider, account_id=account.account_id)
            if state is not None:
                try:
                    previous_mailbox_identity = imap_cursor_mailbox_identity(state[0])
                except ImapError:
                    previous_mailbox_identity = None

    authorization_parent = (
        mail_account_token_file(runtime.config, account).parent
        if account is not None
        else runtime.config.database_file.parent
    )
    private_storage.ensure_directory(authorization_parent, root=runtime.config.database_file.parent)
    authorization_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(
        prefix=".imap-authorization-",
        dir=authorization_parent,
    ) as directory:
        staged_credentials = Path(directory) / "credentials.json"
        write_credentials(staged_credentials, credentials)
        gateway = ImapGateway.from_credentials_file(staged_credentials)

        activate_after_connect = False
        if account is None:
            account = runtime.store.mail_account_by_address(
                IMAP_PROVIDER,
                credentials.email_address,
            )
            active = runtime.store.active_mail_account()
            activate_after_connect = active is None or not mail_account_connected(
                runtime.config, active
            )
            if account is not None:
                current_credentials = mail_account_token_file(runtime.config, account)
                if current_credentials.is_file():
                    try:
                        previous_mailbox_identity = imap_mailbox_identity(
                            load_credentials(current_credentials)
                        )
                    except ImapError:
                        previous_mailbox_identity = None
                if previous_mailbox_identity is None:
                    state = runtime.store.state(
                        provider=account.provider,
                        account_id=account.account_id,
                    )
                    if state is not None:
                        try:
                            previous_mailbox_identity = imap_cursor_mailbox_identity(state[0])
                        except ImapError:
                            previous_mailbox_identity = None
        mailbox_changed = (
            account is not None and previous_mailbox_identity != imap_mailbox_identity(credentials)
        )
        initialize_baseline = (
            account is None
            or mailbox_changed
            or runtime.store.state(
                provider=account.provider,
                account_id=account.account_id,
            )
            is None
        )
        verified_cursor = gateway.initial_cursor()
        baseline = verified_cursor if initialize_baseline else None

        if account is None:
            account = runtime.store.register_mail_account(
                IMAP_PROVIDER,
                f"imap-{uuid.uuid4().hex}",
                display_name=MAIL_PROVIDER_NAMES[IMAP_PROVIDER],
                address=credentials.email_address,
                active=False,
                operation=runtime.operation,
            )
        destination = mail_account_token_file(runtime.config, account)
        _install_private_token(staged_credentials, destination)

    account = runtime.store.update_mail_account_identity(
        account.provider,
        account.account_id,
        display_name=MAIL_PROVIDER_NAMES[account.provider],
        address=credentials.email_address,
        operation=runtime.operation,
    )
    if activate_after_connect and not account.active:
        account = runtime.store.activate_mail_account(
            account.provider, account.account_id, operation=runtime.operation,
        )
    if mailbox_changed:
        assert baseline is not None
        runtime.store.set_state(
            baseline,
            provider=account.provider,
            account_id=account.account_id,
        )
        return {
            "account": _mail_account_public(runtime, account),
            "baseline_initialized": True,
        }
    if initialize_baseline:
        assert baseline is not None
        return _finish_mail_authorization(runtime, account, baseline)
    return {
        "account": _mail_account_public(runtime, account),
        "baseline_initialized": False,
    }


def _with_mail_account_mutation(
    request: dict[str, object],
    operation: Callable[[Runtime], dict[str, object]],
) -> dict[str, object]:
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Email account changes require native operation locking",
        )
    with removal.operation_scope(
        runtime.config.database_file, busy_message="Another mailbox operation is already running",
    ) as owner:
        return operation(_runtime_with_operation(request, owner))


def _gmail_label_account_key(payload: dict[str, object]) -> tuple[str, str]:
    provider = payload.get("provider")
    if provider != DEFAULT_MAIL_PROVIDER:
        if not isinstance(provider, str) or not provider:
            raise ApiError("invalid_request", "provider must equal gmail")
        raise ApiError("unsupported_provider", "Gmail labels require provider gmail")
    account_id = payload.get("account_id")
    if (
        not isinstance(account_id, str)
        or not account_id
        or not within_utf8_bytes(account_id, 128)
    ):
        raise ApiError("invalid_request", "account_id must be a non-empty bounded string")
    return provider, account_id


def _gmail_label_revision(payload: dict[str, object]) -> int:
    revision = payload.get("expected_revision")
    if (
        isinstance(revision, bool)
        or not isinstance(revision, int)
        or revision < 0
        or revision > 2**63 - 1
    ):
        raise ApiError("invalid_request", "expected_revision must be a non-negative integer")
    return revision


def _require_active_gmail_label_account(
    runtime: Runtime,
    payload: dict[str, object],
    *,
    require_connected: bool = True,
) -> MailAccount:
    provider, account_id = _gmail_label_account_key(payload)
    account = runtime.store.mail_account(provider, account_id)
    if account is None:
        raise ApiError("not_found", "The Gmail account was not found")
    active = runtime.store.active_mail_account()
    if active is None or (active.provider, active.account_id) != (provider, account_id):
        raise ApiError("account_not_active", "The Gmail account is not active")
    if require_connected and not mail_account_connected(runtime.config, account):
        raise ApiError("account_unavailable", "The active Gmail account is disconnected")
    return account


def _gmail_label_store_error(error: GmailLabelStoreError) -> ApiError:
    if error.code == "gmail_selector_revision_overflow":
        return ApiError("conflict", "The Gmail label revision cannot advance")
    messages = {
        "conflict": "That Gmail label is already selected",
        "limit_exceeded": "At most 100 Gmail labels can be selected",
        "not_found": "The Gmail label selector was not found",
        "stale_revision": "Gmail label settings changed; refresh and retry",
    }
    return ApiError(error.code, messages.get(error.code, "Gmail label settings could not change"))


def _gmail_label_catalog_error(error: GmailError) -> ApiError:
    if isinstance(error, GmailLabelCatalogInvalid):
        return ApiError(error.code, "Gmail returned an invalid label catalog", retryable=False)
    if isinstance(error, GmailLabelCatalogUnavailable):
        return ApiError(error.code, "Gmail labels are temporarily unavailable", retryable=True)
    if isinstance(error, GmailAuthorizationRejected):
        return ApiError(
            error.code,
            "Gmail authorization was rejected; reconnect the account",
            retryable=False,
        )
    return ApiError("account_unavailable", "The active Gmail account could not be opened")


def _gmail_label_operation(
    request: dict[str, object],
    operation: Callable[[Runtime], dict[str, object]],
) -> dict[str, object]:
    config = load_config(_config_path(request))
    lock_path = _production_check_lock_path(config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Gmail label settings require native operation locking",
        )
    try:
        with removal.operation_scope(
            config.database_file, busy_message="Another mailbox operation is already running",
        ) as owner:
            return operation(_runtime_with_operation(request, owner))
    except OperationLockBusy as exc:
        raise ApiError("mailbox_busy", str(exc), retryable=True) from exc


def _gmail_label_session(
    runtime: Runtime,
    payload: dict[str, object],
) -> tuple[MailAccount, MailboxSession, str]:
    account = _require_active_gmail_label_account(runtime, payload)
    try:
        mailbox = load_mailbox_account(
            runtime.config,
            runtime.store,
            account.provider,
            account.account_id,
        )
        with mailbox_polling_session(mailbox.gateway):
            identity_key = reconcile_mailbox_session_identity(
                runtime.store,
                mailbox,
                dry_run=False,
                operation=runtime.operation,
            )
    except MailboxIdentityChanged as exc:
        raise ApiError("mailbox_identity_changed", "The Gmail mailbox identity changed") from exc
    except GmailAuthorizationRejected as exc:
        raise _gmail_label_catalog_error(exc) from exc
    except MailboxError as exc:
        raise ApiError(
            "account_unavailable",
            "The active Gmail account could not be opened",
        ) from exc
    return account, mailbox, identity_key


def _read_gmail_label_catalog(mailbox: MailboxSession) -> tuple[GmailLabel, ...]:
    gateway = getattr(mailbox, "gateway", None)
    reader = getattr(gateway, "label_catalog", None)
    if not callable(reader):
        raise ApiError("account_unavailable", "The active account is not a Gmail account")
    try:
        with mailbox_polling_session(gateway):
            return reader()
    except GmailError as exc:
        raise _gmail_label_catalog_error(exc) from exc


def _gmail_selector_public(
    selector: GmailLabelSelector,
    *,
    status: str,
    display_name: str,
) -> dict[str, object]:
    return {
        "selector_id": selector.selector_id,
        "label_id": selector.label_id,
        "display_name": display_name,
        "status": status,
        "admission_active": status == "active",
    }


def _gmail_labels_catalog(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})
    _gmail_label_account_key(payload)

    def catalog(runtime: Runtime) -> dict[str, object]:
        validation_scope: tuple[str, str, int] | None = None

        def record_failure(error: ApiError) -> None:
            if validation_scope is None:
                return
            if error.code == "gmail_label_catalog_invalid":
                try:
                    runtime.store.persist_gmail_label_invalid_catalog(*validation_scope)
                except (GmailLabelStoreError, MailboxIdentityChanged):
                    # The failure belongs to an older selector revision or identity.
                    return
            else:
                runtime.store.invalidate_gmail_label_validation(*validation_scope)

        try:
            stored_account = _require_active_gmail_label_account(
                runtime,
                payload,
                require_connected=False,
            )
            if stored_account.mailbox_identity_key is not None:
                stored_set = runtime.store.gmail_label_selector_set(stored_account.account_id)
                if (
                    stored_set is not None
                    and stored_set.current_mailbox_identity_key
                    == stored_account.mailbox_identity_key
                ):
                    validation_scope = (
                        stored_account.account_id,
                        stored_account.mailbox_identity_key,
                        stored_set.revision,
                    )
            account, mailbox, identity_key = _gmail_label_session(runtime, payload)
            selector_set = runtime.store.gmail_label_selector_set(account.account_id)
            if selector_set is None or selector_set.current_mailbox_identity_key != identity_key:
                raise ApiError("mailbox_identity_changed", "The Gmail mailbox identity changed")
            validation_scope = (account.account_id, identity_key, selector_set.revision)
            labels = _read_gmail_label_catalog(mailbox)
        except ApiError as exc:
            record_failure(exc)
            raise
        try:
            validation = runtime.store.persist_gmail_label_validation(
                account.account_id,
                identity_key,
                selector_set.revision,
                tuple(
                    (label.label_id, label.display_name, label.label_type) for label in labels
                ),
            )
        except ValueError as exc:
            invalid = ApiError(
                "gmail_label_catalog_invalid",
                "Gmail returned an invalid label catalog",
                retryable=False,
            )
            record_failure(invalid)
            raise invalid from exc
        except GmailLabelStoreError as exc:
            raise _gmail_label_store_error(exc) from exc
        except MailboxIdentityChanged as exc:
            raise ApiError(
                "mailbox_identity_changed",
                "The Gmail mailbox identity changed",
            ) from exc
        selectors = {item.label_id: item for item in validation.selectors}
        items = [
            {
                "label_id": label.label_id,
                "display_name": label.display_name,
                "selected": label.label_id in selectors,
                "selector_id": (
                    selectors[label.label_id].selector_id if label.label_id in selectors else None
                ),
            }
            for label in labels
            if label.label_type == "user"
        ]
        items.sort(key=lambda item: (str(item["display_name"]), str(item["label_id"])))
        return {
            "provider": DEFAULT_MAIL_PROVIDER,
            "account_id": account.account_id,
            "revision": validation.selector_revision,
            "items": items,
        }

    return _gmail_label_operation(request, catalog)


def _gmail_label_selectors_list(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})
    _gmail_label_account_key(payload)

    def list_selectors(runtime: Runtime) -> dict[str, object]:
        account = _require_active_gmail_label_account(
            runtime,
            payload,
            require_connected=False,
        )
        identity_key = account.mailbox_identity_key
        if identity_key is None:
            raise ApiError(
                "account_unavailable",
                "The active Gmail account has no stored mailbox identity",
            )
        selector_set = runtime.store.gmail_label_selector_set(account.account_id)
        if selector_set is None:
            return {
                "provider": DEFAULT_MAIL_PROVIDER,
                "account_id": account.account_id,
                "revision": 0,
                "catalog_state": "unavailable",
                "items": [],
            }
        selectors = runtime.store.gmail_label_selectors(account.account_id)
        selector_set_is_current = selector_set.current_mailbox_identity_key == identity_key
        validation = (
            runtime.store.gmail_label_validation_snapshot(
                account.account_id,
                identity_key,
                selector_set.revision,
            )
            if selector_set_is_current
            else None
        )
        validated_by_selector = (
            {item.selector_id: item for item in validation.selectors}
            if validation is not None and validation.catalog_state == "current"
            else {}
        )
        catalog_state = validation.catalog_state if validation is not None else "unavailable"
        items: list[dict[str, object]] = []
        for selector in selectors:
            if not selector_set_is_current or selector.mailbox_identity_key != identity_key:
                status = "identity_mismatch"
                display_name = selector.selected_display_name
            elif selector.selector_id not in validated_by_selector:
                status = "validation_unavailable"
                display_name = selector.selected_display_name
            else:
                validated = validated_by_selector[selector.selector_id]
                status = validated.status
                display_name = validated.display_name
            items.append(
                _gmail_selector_public(
                    selector,
                    status=status,
                    display_name=display_name,
                )
            )
        return {
            "provider": DEFAULT_MAIL_PROVIDER,
            "account_id": account.account_id,
            "revision": selector_set.revision,
            "catalog_state": catalog_state,
            "items": items,
        }

    return _gmail_label_operation(request, list_selectors)


def _gmail_label_selector_add(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {"provider", "account_id", "label_id", "expected_revision"},
    )
    _gmail_label_account_key(payload)
    revision = _gmail_label_revision(payload)
    label_id = payload.get("label_id")
    if (
        not isinstance(label_id, str)
        or not label_id
        or not within_utf8_bytes(label_id, 512)
        or any(unicodedata.category(character) == "Cc" for character in label_id)
    ):
        raise ApiError("invalid_request", "label_id is invalid")

    def add_selector(runtime: Runtime) -> dict[str, object]:
        account, mailbox, identity_x = _gmail_label_session(runtime, payload)
        labels = _read_gmail_label_catalog(mailbox)
        selected = next((label for label in labels if label.label_id == label_id), None)
        if selected is None:
            raise ApiError("label_not_found", "That Gmail label no longer exists")
        if selected.label_type != "user":
            raise ApiError("label_not_user", "Only Gmail user labels can be selected")
        try:
            reopened = load_mailbox_account(
                runtime.config,
                runtime.store,
                account.provider,
                account.account_id,
            )
            with mailbox_polling_session(reopened.gateway):
                identity_y = mailbox_session_identity_key(reopened)
        except GmailAuthorizationRejected as exc:
            raise _gmail_label_catalog_error(exc) from exc
        except MailboxError as exc:
            raise ApiError(
                "account_unavailable",
                "The active Gmail account could not be reopened",
            ) from exc
        if identity_y != identity_x:
            raise ApiError("mailbox_identity_changed", "The Gmail mailbox identity changed")
        try:
            new_revision, selector = runtime.store.add_gmail_label_selector(
                account.account_id,
                identity_y,
                selected.label_id,
                selected.display_name,
                revision,
            )
        except GmailLabelStoreError as exc:
            raise _gmail_label_store_error(exc) from exc
        except MailboxIdentityChanged as exc:
            raise ApiError(
                "mailbox_identity_changed",
                "The Gmail mailbox identity changed",
            ) from exc
        except ValueError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
        return {
            "revision": new_revision,
            "item": _gmail_selector_public(
                selector,
                status="active",
                display_name=selected.display_name,
            ),
        }

    return _gmail_label_operation(request, add_selector)


def _gmail_label_selector_remove(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {"provider", "account_id", "selector_id", "expected_revision"},
    )
    _gmail_label_account_key(payload)
    revision = _gmail_label_revision(payload)
    selector_id = payload.get("selector_id")
    try:
        if (
            not isinstance(selector_id, str)
            or str(uuid.UUID(selector_id, version=4)) != selector_id
        ):
            raise ValueError
    except (AttributeError, ValueError) as exc:
        raise ApiError("invalid_request", "selector_id must be a canonical UUIDv4") from exc

    def remove_selector(runtime: Runtime) -> dict[str, object]:
        account = _require_active_gmail_label_account(runtime, payload)
        identity_key = account.mailbox_identity_key
        if identity_key is None:
            raise ApiError("account_unavailable", "The active Gmail identity is unavailable")
        try:
            new_revision = runtime.store.remove_gmail_label_selector(
                account.account_id,
                identity_key,
                selector_id,
                revision,
            )
        except GmailLabelStoreError as exc:
            raise _gmail_label_store_error(exc) from exc
        except MailboxIdentityChanged as exc:
            raise ApiError(
                "mailbox_identity_changed",
                "The Gmail mailbox identity changed",
            ) from exc
        except ValueError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
        return {"revision": new_revision, "removed_selector_id": selector_id}

    return _gmail_label_operation(request, remove_selector)


def _health(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    runtime = _runtime(request)
    config = runtime.config
    production_check_supported = operation_lock_supported(_production_check_lock_path(config))
    active_account = runtime.store.active_mail_account()
    state = (
        runtime.store.state(
            provider=active_account.provider,
            account_id=active_account.account_id,
        )
        if active_account is not None
        else None
    )
    model_ok, model_detail = runtime.model.health()
    mail = _mail_accounts_public(runtime)
    gmail_connected = bool(
        active_account is not None
        and active_account.provider == DEFAULT_MAIL_PROVIDER
        and mail_account_connected(config, active_account)
    )
    gmail_label_watch_configured = False
    if (
        active_account is not None
        and active_account.provider == DEFAULT_MAIL_PROVIDER
        and active_account.mailbox_identity_key is not None
    ):
        selector_set = runtime.store.gmail_label_selector_set(active_account.account_id)
        if (
            selector_set is not None
            and selector_set.current_mailbox_identity_key
            == active_account.mailbox_identity_key
        ):
            selectors = runtime.store.gmail_current_label_selectors(
                active_account.account_id,
                active_account.mailbox_identity_key,
            )
            recovery = runtime.store.gmail_recovery_state(active_account.account_id)
            gmail_label_watch_configured = bool(selectors) or bool(
                recovery is not None
                and recovery.mailbox_identity_key == active_account.mailbox_identity_key
            )
    return {
        "database": {"ok": True, "initialized": state is not None},
        "gmail": {
            "credentials_configured": gmail_credentials_configured(config.gmail_credentials_file),
            "connected": gmail_connected,
            "label_watch_configured": gmail_label_watch_configured,
        },
        "last_check": state[1] if state else None,
        "mail": mail,
        "local_model": {
            "authentication_required": config.model_require_auth,
            "detail": model_detail,
            "endpoint": config.model_base_url,
            "model": config.model_name,
            "ok": model_ok,
            "token_configured": bool(
                config.model_api_token_file and config.model_api_token_file.exists()
            ),
        },
        "notifications": {
            "delivery": "host",
            "enabled": config.notifications_enabled,
            "host_delivery_ready": (config.ntfy_topic is None and production_check_supported),
            "ntfy_configured": config.ntfy_topic is not None,
        },
        "production_check_supported": production_check_supported,
        "watchlist_count": len(config.allowlist),
    }


def _connect_entitlement_response(status) -> dict[str, object]:
    return {**status.public_dict(), "automations_active": _automation_entitlement_active()}


def _connect_entitlement_status(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    return _connect_entitlement_response(entitlement.connect_entitlement_status())


def _connect_entitlement_install(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"source_path"})
    value = payload.get("source_path")
    if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute():
        raise ApiError(
            entitlement.SOURCE_INVALID,
            "the selected Connect entitlement is not a safe, valid license file",
        )
    try:
        status = entitlement.install_connect_entitlement(Path(value))
    except entitlement.EntitlementInstallError as exc:
        raise ApiError(exc.code, str(exc)) from exc
    return _connect_entitlement_response(status)


def _calendar_account(
    runtime: Runtime,
    payload: dict[str, object],
    *,
    require_address: bool = True,
) -> MailAccount:
    provider, account_id = _mail_account_key(payload)
    if provider != MICROSOFT365_PROVIDER:
        raise ApiError("unsupported_provider", "Calendar read requires a Microsoft 365 account")
    account = runtime.store.mail_account(provider, account_id)
    if account is None:
        raise ApiError("not_found", "The Microsoft 365 account was not found")
    if require_address and account.address is None:
        raise ApiError(
            "account_identity_unverified",
            "Reconnect the Microsoft 365 mailbox before authorizing its calendar",
        )
    return account


def _calendar_entitlement_active() -> bool:
    return entitlement.feature_entitlement_decision(entitlement.CONNECT_FEATURE_ID).is_active


def _automation_entitlement_active() -> bool:
    return entitlement.feature_entitlements_active(
        entitlement.CONNECT_FEATURE_ID,
        entitlement.AUTOMATIONS_FEATURE_ID,
    )


def _require_automation_entitlement() -> None:
    if not _automation_entitlement_active():
        raise ApiError(
            "automation_entitlement_required",
            "Automation rules require an active Automations entitlement",
        )


def _require_calendar_entitlement() -> None:
    if not _calendar_entitlement_active():
        raise ApiError(
            "calendar_entitlement_required",
            "Calendar setup requires an active capability-exchange entitlement",
        )


def _calendar_grant_identity(grant: CalendarGrant | None) -> dict[str, str | None]:
    return {
        "principal_key": getattr(grant, "principal_key", None),
        "home_account_id": getattr(grant, "home_account_id", None),
        "tenant_id": getattr(grant, "tenant_id", None),
        "object_id": getattr(grant, "object_id", None),
        "email_address": getattr(grant, "email_address", None),
    }


def _restore_calendar_grant(
    runtime: Runtime,
    account_id: str,
    profile: str,
    previous: CalendarGrant | None,
) -> None:
    runtime.store.set_calendar_grant(
        account_id,
        profile,
        previous.state if previous is not None else "not_requested",
        **_calendar_grant_identity(previous),
    )


def _calendar_authorization_type(
    profile: str,
) -> type[MicrosoftCalendarAuthorization]:
    if profile == CALENDAR_READ_PROFILE:
        return MicrosoftCalendarReadAuthorization
    if profile == CALENDAR_PROPOSAL_PROFILE:
        return MicrosoftCalendarProposalAuthorization
    if profile == CALENDAR_WRITE_PROFILE:
        return MicrosoftCalendarWriteAuthorization
    raise ValueError("calendar authorization profile is invalid")


def _calendar_status_data(
    runtime: Runtime,
    account: MailAccount,
    profile: str,
) -> dict[str, object]:
    entitlement_active = _calendar_entitlement_active()
    grant = runtime.store.calendar_grant(account.account_id, profile)
    token_file = microsoft_calendar_token_file(runtime.config, account, profile)
    token_configured = token_file.is_file()
    state = grant.state if grant is not None else "not_requested"
    principal_matches = False
    if state == "ready" and not token_configured:
        state = "revoked"
    elif entitlement_active and state == "ready" and grant is not None:
        try:
            calendar_authorization = _calendar_authorization_type(profile).from_token(
                runtime.config.microsoft_credentials_file,
                token_file,
            )
        except MicrosoftAuthorizationRejected:
            state = "revoked"
        except Microsoft365Error:
            pass
        else:
            if calendar_authorization.principal.key != grant.principal_key:
                state = "revoked"
            else:
                try:
                    mailbox_principal = microsoft_mailbox_principal(
                        runtime.config.microsoft_credentials_file,
                        mail_account_token_file(runtime.config, account),
                    )
                except Microsoft365Error:
                    pass
                else:
                    principal_matches = mailbox_principal.key == grant.principal_key
                    if not principal_matches:
                        state = "revoked"
    if state == "revoked" and grant is not None:
        runtime.store.revoke_calendar_grant_if_current(grant)
    return {
        "account_id": account.account_id,
        "available": (
            entitlement_active and state == "ready" and token_configured and principal_matches
        ),
        "entitlement_active": entitlement_active,
        "profile": profile,
        "scope": CALENDAR_AUTHORIZATION_PROFILES[profile].scopes[0],
        # Revoking an existing grant must remain possible after entitlement loss.
        # Keep the non-secret consent state visible while `available` stays false.
        "state": state,
    }


def _with_calendar_observation(
    request: dict[str, object],
    operation: Callable[[Runtime], dict[str, object]],
) -> dict[str, object]:
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if operation_lock_uses_soft_fallback(lock_path):
        # Calendar mutations fail closed on this platform, so this read cannot race one.
        return operation(runtime)
    with operation_lock(lock_path, "Another mailbox operation is already running"):
        return operation(_runtime(request))


def _calendar_status(request: dict[str, object], profile: str) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})

    def status(runtime: Runtime) -> dict[str, object]:
        account = _calendar_account(runtime, payload, require_address=False)
        return _calendar_status_data(runtime, account, profile)

    return _with_calendar_observation(request, status)


def _calendar_connect(request: dict[str, object], profile: str) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})

    def connect(runtime: Runtime) -> dict[str, object]:
        _require_calendar_entitlement()
        account = _calendar_account(runtime, payload)
        previous = runtime.store.calendar_grant(account.account_id, profile)
        try:
            mailbox_principal = microsoft_mailbox_principal(
                runtime.config.microsoft_credentials_file,
                mail_account_token_file(runtime.config, account),
            )
        except MicrosoftAuthorizationRejected as exc:
            raise ApiError("mailbox_authorization_required", str(exc)) from exc
        except Microsoft365Error as exc:
            raise ApiError("calendar_error", str(exc)) from exc
        token_file = microsoft_calendar_token_file(runtime.config, account, profile)
        private_storage.prepare_file(token_file, root=runtime.config.database_file.parent)
        token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            authorization_directory = tempfile.TemporaryDirectory(
                prefix=f".calendar-{profile}-authorization-",
                dir=token_file.parent,
            )
        except OSError as exc:
            raise ApiError(
                "calendar_error",
                "Microsoft calendar authorization could not be staged; retry",
            ) from exc
        with authorization_directory as directory:
            staged_token = Path(directory) / f"calendar-{profile}.msal-cache.json"
            runtime.store.set_calendar_grant(
                account.account_id,
                profile,
                "consent_pending",
                **_calendar_grant_identity(previous),
            )
            try:
                calendar, _changed = _calendar_authorization_type(profile).authorize_with_status(
                    runtime.config.microsoft_credentials_file,
                    staged_token,
                )
            except MicrosoftCalendarConsentPending:
                return _calendar_status_data(runtime, account, profile)
            except MicrosoftAuthorizationRejected as exc:
                try:
                    runtime.store.set_calendar_grant(
                        account.account_id,
                        profile,
                        "rejected",
                        **_calendar_grant_identity(previous),
                    )
                except sqlite3.Error as state_exc:
                    try:
                        _restore_calendar_grant(
                            runtime,
                            account.account_id,
                            profile,
                            previous,
                        )
                    except sqlite3.Error as restore_exc:
                        raise ApiError(
                            "calendar_state_error",
                            "Microsoft calendar consent state could not be restored; "
                            "disconnect and retry",
                        ) from restore_exc
                    raise ApiError(
                        "calendar_error",
                        "Microsoft calendar rejection could not be recorded; retry",
                    ) from state_exc
                raise ApiError("calendar_authorization_rejected", str(exc)) from exc
            except Microsoft365Error as exc:
                _restore_calendar_grant(runtime, account.account_id, profile, previous)
                raise ApiError("calendar_error", str(exc)) from exc

            principal = calendar.principal
            if principal.key != mailbox_principal.key:
                _restore_calendar_grant(runtime, account.account_id, profile, previous)
                raise ApiError(
                    "account_identity_mismatch",
                    "The authorized calendar does not match the selected Microsoft principal",
                )
            if (
                previous is not None
                and previous.state == "ready"
                and previous.principal_key not in {None, principal.key}
            ):
                _restore_calendar_grant(runtime, account.account_id, profile, previous)
                raise ApiError(
                    "calendar_principal_mismatch",
                    "The authorized calendar does not match the existing calendar principal",
                )
            if not _calendar_entitlement_active():
                _restore_calendar_grant(runtime, account.account_id, profile, previous)
                raise ApiError(
                    "calendar_entitlement_required",
                    "Calendar setup requires an active capability-exchange entitlement",
                )
            ready_identity = {
                "principal_key": principal.key,
                "home_account_id": principal.home_account_id,
                "tenant_id": principal.tenant_id,
                "object_id": principal.object_id,
                "email_address": principal.email_address,
            }
            try:
                unrecoverable_runs = runtime.store.migrate_calendar_principal_references(
                    account.account_id,
                    principal.migration_keys,
                    principal.key,
                )
                if unrecoverable_runs:
                    try:
                        _restore_calendar_grant(
                            runtime,
                            account.account_id,
                            profile,
                            previous,
                        )
                    except sqlite3.Error as restore_exc:
                        raise ApiError(
                            "calendar_state_error",
                            "Microsoft calendar consent state could not be restored; "
                            "disconnect and retry",
                        ) from restore_exc
                    raise ApiError(
                        "calendar_principal_recovery_required",
                        "Microsoft authorization did not return the identity claims needed "
                        "to recover existing scheduling work; retry calendar setup",
                    )
                runtime.store.set_calendar_grant(
                    account.account_id,
                    profile,
                    "ready",
                    **ready_identity,
                )
            except sqlite3.Error as exc:
                try:
                    _restore_calendar_grant(runtime, account.account_id, profile, previous)
                except sqlite3.Error as restore_exc:
                    raise ApiError(
                        "calendar_state_error",
                        "Microsoft calendar consent state could not be restored; "
                        "disconnect and retry",
                    ) from restore_exc
                raise ApiError(
                    "calendar_error",
                    "Microsoft calendar authorization could not be recorded; retry",
                ) from exc
            try:
                _install_private_token(staged_token, token_file)
            except (MailboxAccountUnavailable, OSError) as exc:
                _restore_calendar_grant(runtime, account.account_id, profile, previous)
                raise ApiError(
                    "calendar_error",
                    "Microsoft calendar authorization could not be saved; retry",
                ) from exc
        return _calendar_status_data(runtime, account, profile)

    return _with_mail_account_mutation(request, connect)


def _calendar_disconnect(request: dict[str, object], profile: str) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})

    def disconnect(runtime: Runtime) -> dict[str, object]:
        account = _calendar_account(runtime, payload, require_address=False)
        token_file = microsoft_calendar_token_file(runtime.config, account, profile)
        try:
            with FileLock(f"{token_file}.lock", timeout=TOKEN_LOCK_TIMEOUT_SECONDS):
                token_file.unlink(missing_ok=True)
        except FileLockTimeout as exc:
            raise ApiError("calendar_busy", "The calendar authorization is busy; retry") from exc
        runtime.store.disconnect_calendar_grant(account.account_id, profile)
        return {
            "account_id": account.account_id,
            "available": False,
            "entitlement_active": _calendar_entitlement_active(),
            "profile": profile,
            "scope": CALENDAR_AUTHORIZATION_PROFILES[profile].scopes[0],
            "state": "not_requested",
        }

    return _with_mail_account_mutation(request, disconnect)


def _calendar_read_status(request: dict[str, object]) -> dict[str, object]:
    return _calendar_status(request, CALENDAR_READ_PROFILE)


def _calendar_read_connect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_connect(request, CALENDAR_READ_PROFILE)


def _calendar_read_disconnect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_disconnect(request, CALENDAR_READ_PROFILE)


def _calendar_proposal_status(request: dict[str, object]) -> dict[str, object]:
    return _calendar_status(request, CALENDAR_PROPOSAL_PROFILE)


def _calendar_proposal_connect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_connect(request, CALENDAR_PROPOSAL_PROFILE)


def _calendar_proposal_disconnect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_disconnect(request, CALENDAR_PROPOSAL_PROFILE)


def _calendar_write_status(request: dict[str, object]) -> dict[str, object]:
    return _calendar_status(request, CALENDAR_WRITE_PROFILE)


def _calendar_write_connect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_connect(request, CALENDAR_WRITE_PROFILE)


def _calendar_write_disconnect(request: dict[str, object]) -> dict[str, object]:
    return _calendar_disconnect(request, CALENDAR_WRITE_PROFILE)


def _calendar_window_payload(payload: dict[str, object]) -> tuple[str, str]:
    try:
        return canonical_calendar_window(
            payload.get("window_start"),
            payload.get("window_end"),
        )
    except ValueError as exc:
        raise ApiError("invalid_request", str(exc)) from exc


def _ready_calendar_read(
    runtime: Runtime,
    account: MailAccount,
) -> tuple[MicrosoftCalendarReadAuthorization, CalendarGrant]:
    _require_calendar_entitlement()
    grant = runtime.store.calendar_grant(account.account_id, CALENDAR_READ_PROFILE)
    if grant is None or grant.state != "ready":
        raise ApiError(
            "calendar_authorization_required",
            "Authorize calendar read access before using the calendar",
        )
    try:
        authorization = MicrosoftCalendarReadAuthorization.from_token(
            runtime.config.microsoft_credentials_file,
            microsoft_calendar_read_token_file(runtime.config, account),
        )
    except MicrosoftAuthorizationRejected as exc:
        runtime.store.revoke_calendar_grant_if_current(grant)
        raise ApiError("calendar_authorization_revoked", str(exc)) from exc
    except Microsoft365Error as exc:
        raise ApiError("calendar_error", str(exc)) from exc
    try:
        mailbox_principal = microsoft_mailbox_principal(
            runtime.config.microsoft_credentials_file,
            mail_account_token_file(runtime.config, account),
        )
    except MicrosoftAuthorizationRejected as exc:
        raise ApiError("mailbox_authorization_required", str(exc)) from exc
    except Microsoft365Error as exc:
        raise ApiError("calendar_error", str(exc)) from exc
    if (
        authorization.principal.key != grant.principal_key
        or mailbox_principal.key != grant.principal_key
    ):
        runtime.store.revoke_calendar_grant_if_current(grant)
        raise ApiError(
            "calendar_principal_mismatch",
            "The calendar grant does not match the selected Microsoft principal",
        )
    return authorization, grant


def _ready_local_calendar_read(runtime: Runtime, account: MailAccount) -> CalendarGrant:
    """Validate an offline projection read without refreshing either token cache."""
    _require_calendar_entitlement()
    grant = runtime.store.calendar_grant(account.account_id, CALENDAR_READ_PROFILE)
    if grant is None or grant.state != "ready":
        raise ApiError(
            "calendar_authorization_required",
            "Authorize calendar read access before using the calendar",
        )
    if not microsoft_calendar_read_token_file(runtime.config, account).is_file():
        raise ApiError(
            "calendar_authorization_required",
            "Authorize calendar read access before using the calendar",
        )
    if not mail_account_token_file(runtime.config, account).is_file():
        raise ApiError(
            "mailbox_authorization_required",
            "Reconnect the Microsoft 365 mailbox before reading its calendar",
        )
    try:
        mailbox_principal = microsoft_cached_mailbox_principal(
            mail_account_token_file(runtime.config, account)
        )
    except MicrosoftAuthorizationRejected as exc:
        raise ApiError("mailbox_authorization_required", str(exc)) from exc
    except Microsoft365Error as exc:
        raise ApiError("calendar_error", str(exc)) from exc
    if mailbox_principal.key != grant.principal_key:
        raise ApiError(
            "calendar_principal_mismatch",
            "The calendar grant does not match the selected Microsoft principal",
        )
    return grant


def _calendar_mutations(delta: CalendarDeltaRound) -> tuple[CalendarEventMutation, ...]:
    return tuple(
        CalendarEventMutation(
            event_id=change.event_id,
            event=(
                None
                if change.event is None
                else CalendarEventProjection(
                    event_id=change.event.event_id,
                    subject=change.event.subject,
                    start_date_time=change.event.start_date_time,
                    start_time_zone=change.event.start_time_zone,
                    end_date_time=change.event.end_date_time,
                    end_time_zone=change.event.end_time_zone,
                    is_all_day=change.event.is_all_day,
                    location=change.event.location,
                )
            ),
        )
        for change in delta.changes
    )


def _calendar_read_sync(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id", "window_start", "window_end"})
    window_start, window_end = _calendar_window_payload(payload)

    def sync(runtime: Runtime) -> dict[str, object]:
        account = _calendar_account(runtime, payload)
        authorization, grant = _ready_calendar_read(runtime, account)
        completed = runtime.store.calendar_window(account.account_id)
        same_projection = (
            completed is not None
            and completed.principal_key == grant.principal_key
            and completed.window_start == window_start
            and completed.window_end == window_end
        )
        cursor = completed.cursor if same_projection else None
        recovered = False
        try:
            delta = calendar_delta_round(
                authorization,
                window_start,
                window_end,
                cursor=cursor,
            )
        except StaleCalendarCursor:
            recovered = True
            try:
                delta = calendar_delta_round(
                    authorization,
                    window_start,
                    window_end,
                )
            except MicrosoftAuthorizationRejected as exc:
                runtime.store.revoke_calendar_grant_if_current(grant)
                raise ApiError("calendar_authorization_revoked", str(exc)) from exc
            except Microsoft365Error as exc:
                raise ApiError("calendar_error", str(exc)) from exc
        except MicrosoftAuthorizationRejected as exc:
            runtime.store.revoke_calendar_grant_if_current(grant)
            raise ApiError("calendar_authorization_revoked", str(exc)) from exc
        except Microsoft365Error as exc:
            raise ApiError("calendar_error", str(exc)) from exc
        try:
            runtime.store.commit_calendar_round(
                account_id=account.account_id,
                principal_key=grant.principal_key or "",
                window_start=window_start,
                window_end=window_end,
                cursor=delta.cursor,
                changes=_calendar_mutations(delta),
                replace=not same_projection or recovered,
            )
        except (sqlite3.Error, ValueError) as exc:
            raise ApiError(
                "calendar_state_error",
                "The completed calendar round could not be saved; retry",
            ) from exc
        return {
            "account_id": account.account_id,
            "change_count": len(delta.changes),
            "event_count": len(runtime.store.calendar_events(account.account_id)),
            "recovered_stale_cursor": recovered,
            "window_end": window_end,
            "window_start": window_start,
        }

    return _with_mail_account_mutation(request, sync)


def _calendar_event_data(event: CalendarEventProjection) -> dict[str, object]:
    return {
        "end": {"date_time": event.end_date_time, "time_zone": event.end_time_zone},
        "event_id": event.event_id,
        "is_all_day": event.is_all_day,
        "location": event.location,
        "start": {"date_time": event.start_date_time, "time_zone": event.start_time_zone},
        "subject": event.subject,
    }


def _calendar_read_events(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id", "window_start", "window_end"})
    window_start, window_end = _calendar_window_payload(payload)
    runtime = _runtime(request)
    account = _calendar_account(runtime, payload)
    grant = _ready_local_calendar_read(runtime, account)
    completed, events = runtime.store.calendar_projection(account.account_id)
    if (
        completed is None
        or completed.principal_key != grant.principal_key
        or completed.window_start != window_start
        or completed.window_end != window_end
    ):
        raise ApiError(
            "calendar_sync_required",
            "Synchronize this calendar window before reading its events",
        )
    data: dict[str, object] = {
        "account_id": account.account_id,
        "events": [_calendar_event_data(event) for event in events],
        "window_end": window_end,
        "window_start": window_start,
    }
    encoded = json.dumps(
        {
            "data": data,
            "ok": True,
            "operation": "calendar.read.events",
            "protocol": PROTOCOL_VERSION,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(encoded) + 1 > MAX_CALENDAR_EVENTS_RESPONSE_BYTES:
        raise ApiError(
            "calendar_result_too_large",
            "The calendar projection exceeds the engine response limit",
        )
    return data


def _mail_accounts(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    return _mail_accounts_public(_runtime(request))


def _mail_account_connect(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "connection"})
    provider = _mail_provider(payload.get("provider"))
    connection = payload.get("connection")
    if provider != IMAP_PROVIDER and "connection" in payload:
        raise ApiError("invalid_request", "Browser authorization does not accept connection data")

    def connect(runtime: Runtime) -> dict[str, object]:
        if provider == DEFAULT_MAIL_PROVIDER:
            return _authorize_gmail_account(runtime, None, reuse_valid_token=False)
        if provider == MICROSOFT365_PROVIDER:
            return _authorize_microsoft_account(runtime, None)
        if provider == IMAP_PROVIDER:
            return _connect_imap_account(runtime, None, connection)
        raise ApiError("unsupported_provider", "That email provider is not available")

    return _with_mail_account_mutation(request, connect)


def _mail_account_reconnect(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id", "connection"})
    provider, account_id = _mail_account_key(payload)
    connection = payload.get("connection")
    if provider != IMAP_PROVIDER and "connection" in payload:
        raise ApiError("invalid_request", "Browser authorization does not accept connection data")

    def reconnect(runtime: Runtime) -> dict[str, object]:
        account = runtime.store.mail_account(provider, account_id)
        if account is None:
            raise ApiError("not_found", "The email account was not found")
        if provider == DEFAULT_MAIL_PROVIDER:
            return _authorize_gmail_account(runtime, account, reuse_valid_token=False)
        if provider == MICROSOFT365_PROVIDER:
            return _authorize_microsoft_account(runtime, account)
        if provider == IMAP_PROVIDER:
            return _connect_imap_account(runtime, account, connection)
        raise ApiError("unsupported_provider", "That email provider is not available")

    return _with_mail_account_mutation(request, reconnect)


def _mail_account_disconnect(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})
    provider, account_id = _mail_account_key(payload)

    def disconnect(runtime: Runtime) -> dict[str, object]:
        account = runtime.store.mail_account(provider, account_id)
        if account is None:
            raise ApiError("not_found", "The email account was not found")
        _disconnect_mail_account_token(runtime.config, account)
        return {"account": _mail_account_public(runtime, account)}

    return _with_mail_account_mutation(request, disconnect)


def _mail_account_activate(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"provider", "account_id"})
    provider, account_id = _mail_account_key(payload)

    def activate(runtime: Runtime) -> dict[str, object]:
        account = runtime.store.mail_account(provider, account_id)
        if account is None:
            raise ApiError("not_found", "The email account was not found")
        if not mail_account_connected(runtime.config, account):
            raise ApiError("account_unavailable", "Connect the email account before using it")
        return {
            "account": _mail_account_public(
                runtime, runtime.store.activate_mail_account(
                    provider, account_id, operation=runtime.operation,
                ),
            )
        }

    return _with_mail_account_mutation(request, activate)


def _gmail_authorize(request: dict[str, object]) -> dict[str, object]:
    """Compatibility operation for existing CLI/desktop protocol clients."""
    _payload(request)

    def authorize(runtime: Runtime) -> dict[str, object]:
        account = runtime.store.active_mail_account()
        if account is None:
            raise ApiError("not_found", "The Gmail account was not found")
        if account.provider != DEFAULT_MAIL_PROVIDER:
            raise ApiError("unsupported_provider", "The active email account is not Gmail")
        result = _authorize_gmail_account(runtime, account, reuse_valid_token=True)
        return {
            "baseline_initialized": result["baseline_initialized"],
            "connected": True,
        }

    return _with_mail_account_mutation(request, authorize)


def _check(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"dry_run"})
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ApiError("invalid_request", "dry_run must be a boolean")

    def run(active_runtime: Runtime) -> dict[str, object]:
        _require_host_delivery_compatible(active_runtime)
        try:
            result = run_watcher_check(
                active_runtime.config,
                active_runtime.store,
                active_runtime.model,
                dry_run=dry_run,
                deliver_notifications=False,
                operation=active_runtime.operation,
            )
        except MailboxIdentityChanged as exc:
            raise ApiError("mailbox_identity_changed", str(exc)) from exc
        except LegacyMailboxIdentityUnverified as exc:
            raise ApiError(
                "legacy_mailbox_identity_unverified",
                str(exc),
                retryable=True,
            ) from exc
        if not dry_run:
            pump_connect_runtime(active_runtime, 25)
        return {
            **result,
            "pending_notifications": _host_notification_intent_count(active_runtime),
        }

    config = _admitted_config(request)
    lock_path = _production_check_lock_path(config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Production watcher checks require native operation locking",
        )
    try:
        with removal.operation_scope(
            config.database_file, busy_message="Another production check is already running",
        ) as owner:
            return run(_runtime_with_operation(request, owner))
    except OperationLockBusy as exc:
        raise ApiError("mailbox_busy", str(exc), retryable=True) from exc


def _automation_rule_id(value: object) -> str:
    if not isinstance(value, str):
        raise ApiError("invalid_request", "rule_id must be a lower-case UUIDv4")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ApiError("invalid_request", "rule_id must be a lower-case UUIDv4") from exc
    if parsed.version != 4 or str(parsed) != value:
        raise ApiError("invalid_request", "rule_id must be a lower-case UUIDv4")
    return value


def _automation_fire_decide(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {"fire_id", "expected_version", "prepared_identity_sha256", "decision"},
    )
    try:
        fire_id = connect.validate_job_id(payload.get("fire_id"))
    except connect.ConnectError as exc:
        raise ApiError("invalid_request", "fire_id must be a UUIDv4 string") from exc
    expected_version = _automation_expected_version(payload.get("expected_version"))
    prepared_identity_sha256 = payload.get("prepared_identity_sha256")
    if (
        not isinstance(prepared_identity_sha256, str)
        or len(prepared_identity_sha256) != 64
        or any(character not in "0123456789abcdef" for character in prepared_identity_sha256)
    ):
        raise ApiError(
            "invalid_request",
            "prepared_identity_sha256 must be a lowercase SHA-256 value",
        )
    decision = payload.get("decision")
    if decision not in {"confirmed", "declined"}:
        raise ApiError("invalid_request", "decision must be confirmed or declined")
    runtime = _runtime(request)
    try:
        fire = runtime.store.decide_automation_fire(
            fire_id=fire_id,
            expected_version=expected_version,
            prepared_identity_sha256=prepared_identity_sha256,
            confirmed=decision == "confirmed",
        )
    except KeyError as exc:
        raise ApiError("not_found", "Automation fire was not found") from exc
    except RuntimeError as exc:
        raise ApiError("stale_automation_fire", str(exc)) from exc
    return {
        "fire_id": fire.fire_id,
        "state": fire.state,
        "state_version": fire.state_version,
    }


def _automation_expected_version(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ApiError(
            "invalid_request",
            "expected_version must be an integer between 1 and 9223372036854775807",
        )
    return value


def _automation_rule_summary_data(summary: AutomationRuleSummary) -> dict[str, object]:
    return {
        "rule_id": summary.rule_id,
        "version": summary.version,
        "enabled": summary.enabled,
        "system": summary.system,
        "valid": summary.valid,
        "name": summary.name,
        "invalid_reason": summary.invalid_reason,
        "created_at": summary.created_at,
        "updated_at": summary.updated_at,
    }


def _automation_rule_detail_data(detail: AutomationRuleDetail) -> dict[str, object]:
    return {
        "summary": _automation_rule_summary_data(detail.summary),
        "definition": detail.definition,
        "selection": detail.selection,
    }


def _with_automation_rule_mutation(
    request: dict[str, object],
    operation: Callable[[Runtime], dict[str, object]],
) -> dict[str, object]:
    config = load_config(_config_path(request))
    lock_path = _production_check_lock_path(config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Automation rule changes require native operation locking",
        )
    try:
        with removal.operation_scope(
            config.database_file, busy_message="Another mailbox operation is already running",
        ) as owner:
            return operation(_runtime_with_operation(request, owner))
    except OperationLockBusy as exc:
        raise ApiError("mailbox_busy", str(exc), retryable=True) from exc


def _automation_rule_scope_identity(
    runtime: Runtime,
    definition: RuleDefinition,
) -> str | None:
    scope = definition.scope
    if scope.account_id is None:
        return None
    assert scope.provider is not None
    account = runtime.store.mail_account(scope.provider, scope.account_id)
    if account is None:
        raise RuleValidationError("account-scoped rule names an unknown mailbox")
    try:
        mailbox = load_mailbox_account(
            runtime.config,
            runtime.store,
            scope.provider,
            scope.account_id,
        )
        with mailbox_polling_session(mailbox.gateway):
            identity_key = reconcile_mailbox_session_identity(
                runtime.store,
                mailbox,
                dry_run=False,
                operation=runtime.operation,
            )
    except MailboxError as exc:
        raise ApiError(
            "mailbox_identity_unavailable",
            "Mailbox identity could not be verified; retry",
            retryable=True,
        ) from exc
    return identity_key


def _automation_rules_list(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    revision, rules = _runtime(request).store.automation_rules_snapshot()
    return {
        "revision": revision,
        "rules": [_automation_rule_summary_data(rule) for rule in rules],
    }


def _automation_rules_get(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"rule_id"})
    rule_id = _automation_rule_id(payload.get("rule_id"))
    try:
        rule = _runtime(request).store.automation_rule(rule_id)
    except AutomationRuleNotFound as exc:
        raise ApiError("not_found", "Automation rule was not found") from exc
    return {"rule": _automation_rule_detail_data(rule)}


def _automation_rules_prepare(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"definition"})
    try:
        definition = prepare_rule_definition(payload.get("definition"))
        return {"definition": json.loads(canonical_rule_definition(definition))}
    except RuleValidationError as exc:
        raise ApiError("invalid_rule", exc.reason) from exc


def _automation_rules_put_watched(request: dict[str, object]) -> dict[str, object]:
    return _automation_rules_put(request, require_watched_sender=True)


def _automation_rules_put(
    request: dict[str, object], *, require_watched_sender: bool = False
) -> dict[str, object]:
    payload = _payload(request, {"rule_id", "expected_version", "definition"})
    fields = set(payload)
    create = fields == {"definition"}
    if not create and fields != {"rule_id", "expected_version", "definition"}:
        raise ApiError("invalid_request", "automation.rules.put payload shape is invalid")
    rule_id = None if create else _automation_rule_id(payload["rule_id"])
    expected_version = None if create else _automation_expected_version(payload["expected_version"])
    try:
        definition = parse_rule_definition(payload["definition"])
        canonical_rule_definition(definition)
    except RuleValidationError as exc:
        raise ApiError("invalid_rule", exc.reason) from exc
    _require_automation_entitlement()

    def put(runtime: Runtime) -> dict[str, object]:
        try:
            if require_watched_sender:
                senders = [item for item in definition.conditions if item.field == "sender"]
                if (
                    len(senders) != 1
                    or senders[0].op != "equals"
                    or senders[0].value not in runtime.config.allowlist
                ):
                    raise RuleValidationError(
                        "Select one currently watched exact sender; "
                        "refresh saved rules before saving"
                    )
            if rule_id is None:
                runtime.store.require_automation_rule_create_capacity()
            else:
                assert expected_version is not None
                current = runtime.store.automation_rule(rule_id)
                if current.summary.version != expected_version:
                    raise AutomationRuleStale("automation rule version is stale")
                if current.summary.system:
                    raise AutomationRuleSystemProtected("system automation rule is protected")
            scope_identity = _automation_rule_scope_identity(runtime, definition)
            action = definition.action
            selection, _ = _discover_selected_generic_capability(
                action.provider.model_dump(),
                action.capability.model_dump(),
                dict(action.parameters),
            )
            rule = runtime.store.put_automation_rule(
                payload["definition"],
                rule_id=rule_id,
                expected_version=expected_version,
                expected_account_identity=scope_identity,
                selection=selection,
            )
        except (MailboxIdentityChanged, RuleValidationError, ValueError) as exc:
            raise ApiError("invalid_rule", str(exc)) from exc
        except AutomationRuleNotFound as exc:
            raise ApiError("not_found", "Automation rule was not found") from exc
        except AutomationRuleStale as exc:
            raise ApiError("stale_rule", str(exc)) from exc
        except AutomationRuleLimitExceeded as exc:
            raise ApiError("rule_limit", str(exc)) from exc
        except AutomationRuleSystemProtected as exc:
            raise ApiError("system_rule_protected", str(exc)) from exc
        return {"rule": _automation_rule_detail_data(rule)}

    return _with_automation_rule_mutation(request, put)


def _automation_rules_delete(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"rule_id", "expected_version"})
    if set(payload) != {"rule_id", "expected_version"}:
        raise ApiError("invalid_request", "automation.rules.delete payload shape is invalid")
    rule_id = _automation_rule_id(payload["rule_id"])
    expected_version = _automation_expected_version(payload["expected_version"])

    def delete(runtime: Runtime) -> dict[str, object]:
        try:
            version = runtime.store.delete_automation_rule(rule_id, expected_version)
        except AutomationRuleNotFound as exc:
            raise ApiError("not_found", "Automation rule was not found") from exc
        except AutomationRuleStale as exc:
            raise ApiError("stale_rule", str(exc)) from exc
        except AutomationRuleSystemProtected as exc:
            raise ApiError("system_rule_protected", str(exc)) from exc
        return {"rule_id": rule_id, "version": version, "deleted": True}

    return _with_automation_rule_mutation(request, delete)


def _automation_rules_set_enabled(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"rule_id", "expected_version", "enabled"})
    if set(payload) != {"rule_id", "expected_version", "enabled"}:
        raise ApiError("invalid_request", "automation.rules.set_enabled payload shape is invalid")
    rule_id = _automation_rule_id(payload["rule_id"])
    expected_version = _automation_expected_version(payload["expected_version"])
    enabled = payload["enabled"]
    if type(enabled) is not bool:
        raise ApiError("invalid_request", "enabled must be a boolean")
    if enabled:
        _require_automation_entitlement()

    def set_enabled(runtime: Runtime) -> dict[str, object]:
        try:
            rule = runtime.store.set_automation_rule_enabled(
                rule_id,
                expected_version,
                enabled,
            )
        except AutomationRuleNotFound as exc:
            raise ApiError("not_found", "Automation rule was not found") from exc
        except AutomationRuleStale as exc:
            raise ApiError("stale_rule", str(exc)) from exc
        except AutomationRuleSystemProtected as exc:
            raise ApiError("system_rule_protected", str(exc)) from exc
        except RuleValidationError as exc:
            raise ApiError("invalid_rule", str(exc)) from exc
        return {"rule": _automation_rule_detail_data(rule)}

    return _with_automation_rule_mutation(request, set_enabled)


def _hide_locked_automation_previews(rows: list[dict[str, object]]) -> None:
    if _automation_entitlement_active():
        return
    for row in rows:
        proposal = row.get("calendar_proposal")
        if not isinstance(proposal, dict) or proposal.get("state") not in {
            "write_authorized",
            "writing",
            "unresolved",
            "reconciling",
            "completed",
            "failed",
        }:
            row["calendar_proposal"] = None


def _recent(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"limit"})
    limit = _bounded_limit(payload, default=20)
    rows = _runtime(request).store.recent(limit)
    _hide_locked_automation_previews(rows)
    return {"items": rows}


def _query_inbox_conversations(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, set(inbox_conversations.Query.model_fields))
    try:
        query = inbox_conversations.Query.model_validate(payload)
    except ValidationError as error:
        raise ApiError("invalid_request", "Invalid Inbox conversation query") from error
    store = Store(load_config(_config_path(request)).database_file)
    try:
        return inbox_conversations.query(store, query)
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error


def _query_inbox(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {
            "category",
            "account_id",
            "cursor",
            "keyword",
            "limit",
            "priority",
            "provider",
            "sender",
            "sender_query",
            "status",
        },
    )
    limit = _bounded_limit(payload, default=25, maximum=100)
    cursor = _decode_inbox_cursor(payload.get("cursor"))
    sender = payload.get("sender")
    if sender is not None:
        if not isinstance(sender, str) or not sender.strip():
            raise ApiError("invalid_request", "sender must be a non-empty string")
        try:
            sender = normalize_validated_address(sender)
        except ValueError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
    sender_query = _optional_inbox_text(payload, "sender_query", maximum=320)
    keyword = _optional_inbox_text(payload, "keyword", maximum=200)
    provider = _optional_inbox_text(payload, "provider", maximum=64)
    account_id = _optional_inbox_text(payload, "account_id", maximum=128)
    priority = _optional_inbox_choice(payload, "priority", INBOX_PRIORITIES)
    category = _optional_inbox_choice(payload, "category", INBOX_CATEGORIES)
    status = _optional_inbox_choice(payload, "status", INBOX_STATUSES)
    rows, next_cursor = _runtime(request).store.query_inbox(
        limit=limit,
        cursor=cursor,
        sender=sender,
        sender_query=sender_query,
        priority=priority,
        category=category,
        status=status,
        keyword=keyword,
        provider=provider,
        account_id=account_id,
    )
    _hide_locked_automation_previews(rows)
    return {"items": rows, "next_cursor": _encode_inbox_cursor(next_cursor)}


def _calendar_automation_decide(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {
            "decision",
            "message_id",
            "proposal_sha256",
            "proposal_version",
            "run_id",
            "state_version",
        },
    )
    text_fields: dict[str, str] = {}
    for name, maximum in (
        ("message_id", 512),
        ("run_id", 36),
        ("proposal_sha256", 64),
        ("decision", 7),
    ):
        value = payload.get(name)
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise ApiError("invalid_request", f"{name} is invalid")
        text_fields[name] = value
    if text_fields["decision"] not in {"confirm", "decline"}:
        raise ApiError("invalid_request", "decision must be confirm or decline")
    try:
        if str(uuid.UUID(text_fields["run_id"])) != text_fields["run_id"]:
            raise ValueError
        if (
            len(bytes.fromhex(text_fields["proposal_sha256"])) != 32
            or text_fields["proposal_sha256"] != text_fields["proposal_sha256"].casefold()
        ):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ApiError("invalid_request", "proposal identity is invalid") from exc
    state_version = payload.get("state_version")
    proposal_version = payload.get("proposal_version")
    if (
        not isinstance(state_version, int)
        or isinstance(state_version, bool)
        or state_version < 1
        or state_version > 2**63 - 1
        or not isinstance(proposal_version, int)
        or isinstance(proposal_version, bool)
        or proposal_version < 1
        or proposal_version > 2**63 - 1
    ):
        raise ApiError("invalid_request", "proposal version is invalid")
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Calendar decisions require native operation locking",
        )
    with operation_lock(lock_path, "Another watcher operation is already running"):
        runtime = _runtime(request)
        bound = runtime.store.automation_run_for_message(text_fields["message_id"])
        if bound is None or bound.run_id != text_fields["run_id"]:
            raise ApiError("not_found", "Calendar proposal was not found")
        try:
            outcome = decide_scheduling_proposal(
                runtime.config,
                runtime.store,
                run_id=text_fields["run_id"],
                expected_state_version=state_version,
                proposal_version=proposal_version,
                proposal_sha256=text_fields["proposal_sha256"],
                decision=text_fields["decision"],
            )
        except KeyError as exc:
            raise ApiError("not_found", "Calendar proposal was not found") from exc
        except PermissionError as exc:
            raise ApiError("calendar_write_unavailable", str(exc)) from exc
        except ValueError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
        except RuntimeError as exc:
            raise ApiError("stale_proposal", str(exc)) from exc
        if outcome.run.state == "proposing":
            raise ApiError(
                "proposal_expired",
                "The calendar proposal expired and is being refreshed",
            )
        return {
            "run_id": outcome.run.run_id,
            "state": outcome.run.state,
            "state_version": outcome.run.state_version,
            "failure_code": outcome.run.failure_code,
            "graph_event_id": (outcome.write.graph_event_id if outcome.write is not None else None),
            "calendar_write_outcome": outcome.calendar_write_outcome,
        }


def _removal_parameters(payload: dict[str, object], kind: object) -> dict[str, str]:
    if not isinstance(kind, str) or kind not in {"delete", "clear"}:
        raise ApiError("invalid_request", "kind must be delete or clear")
    if kind == "delete":
        message_id = payload.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 512:
            raise ApiError(
                "invalid_request",
                "message_id must be a non-empty string of at most 512 characters",
            )
        return {"message_id": message_id}
    if "message_id" in payload:
        raise ApiError("invalid_request", "message_id is only supported for delete")
    return {}


def _removal_request_key(payload: dict[str, object], *, required: bool = False) -> str | None:
    value = payload.get("request_id")
    if not required and "request_id" not in payload:
        return None
    if not isinstance(value, str):
        raise ApiError("invalid_request", "request_id must be a string")
    return value


def _inbox_removal_prepare(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"kind", "message_id"})
    kind = payload.get("kind")
    parameters = _removal_parameters(payload, kind)
    runtime = _runtime(request)
    try:
        key = removal.issue_key(
            runtime.store, kind, parameters, retention_days=runtime.config.retention_days,
        )
    except removal.RemovalRequestInvalid as exc:
        raise ApiError("invalid_request", str(exc)) from exc
    return {"request_id": key}


def _inbox_removal_status(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"request_id", "kind", "message_id"})
    key = _removal_request_key(payload, required=True)
    kind = payload.get("kind") if "kind" in payload else None
    if "kind" in payload:
        parameters = _removal_parameters(payload, kind)
    else:
        if "message_id" in payload:
            raise ApiError("invalid_request", "kind is required with message_id")
        parameters = None
    runtime = _runtime(request)
    try:
        result = removal.status(runtime.store, key, kind=kind, parameters=parameters)
    except removal.RemovalRequestInvalid as exc:
        raise ApiError("invalid_request", str(exc)) from exc
    if result is None:
        raise ApiError("not_found", "Removal request was not found")
    return result.data()


def _inbox_delete(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id", "request_id"})
    parameters = _removal_parameters(payload, "delete")
    message_id = parameters["message_id"]
    key = _removal_request_key(payload)
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Local inbox changes require native operation locking",
        )
    with removal.acceptance_scope(runtime.store) as acceptance:
        try:
            result = runtime.store.request_removal(
                "delete", parameters, request_id=key,
                retention_days=runtime.config.retention_days, acceptance=acceptance,
            )
        except KeyError as exc:
            raise ApiError("not_found", "Message was not found") from exc
        except removal.RemovalRequestInvalid as exc:
            raise ApiError("invalid_request", str(exc)) from exc
    return {**result.data(), "deleted": bool(result.completed), "message_id": message_id}


def _inbox_clear(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"request_id"})
    key = _removal_request_key(payload)
    runtime = _runtime(request)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Local inbox changes require native operation locking",
        )
    with removal.acceptance_scope(runtime.store) as acceptance:
        try:
            result = runtime.store.request_removal(
                "clear", {}, request_id=key,
                retention_days=runtime.config.retention_days, acceptance=acceptance,
            )
        except removal.RemovalRequestInvalid as exc:
            raise ApiError("invalid_request", str(exc)) from exc
    return {**result.data(), "deleted": result.completed}


def _analysis_requeue(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id"})
    message_id = payload.get("message_id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    try:
        status = _runtime(request).store.requeue_analysis(message_id)
    except KeyError as exc:
        raise ApiError("not_found", "Message was not found") from exc
    except RuntimeError as exc:
        raise ApiError("conflict", str(exc)) from exc
    return {"status": status}


def _attachment_destination(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ApiError("invalid_request", "destination_dir must be a non-empty string")
    destination = Path(value)
    if not destination.is_absolute():
        raise ApiError("invalid_request", "destination_dir must be an absolute path")
    try:
        resolved = destination.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ApiError("invalid_request", "destination_dir must be an existing directory") from exc
    if not resolved.is_dir():
        raise ApiError("invalid_request", "destination_dir must be an existing directory")
    return resolved


def _write_private_file(
    destination: Path, prefix: str, suffix: str, content: bytes, *, private: bool = False
) -> Path:
    if private:
        private_storage.ensure_directory(destination)
    descriptor, raw_path = tempfile.mkstemp(
        prefix=prefix,
        suffix=suffix,
        dir=destination,
    )
    path = Path(raw_path)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if private:
                private_storage.validate_file(path)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(0o600)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _write_attachment(destination: Path, filename: str, content: bytes) -> Path:
    suffix = Path(filename).suffix
    if SAFE_ATTACHMENT_SUFFIX.fullmatch(suffix) is None:
        suffix = ""
    return _write_private_file(
        destination,
        "email-watcher-attachment-",
        suffix.casefold(),
        content,
    )


def _write_capability_output(destination: Path, content: bytes) -> Path:
    return _write_private_file(destination, "email-watcher-output-", ".bin", content)


def _configured_message_source(runtime: Runtime, message_id: str) -> MessageSource:
    try:
        source = runtime.store.message_source(message_id)
    except KeyError as exc:
        raise ApiError("not_found", "Message was not found") from exc
    account = runtime.store.mail_account(source.provider, source.account_id)
    if account is None or not mail_account_connected(runtime.config, account):
        raise ApiError(
            "account_unavailable",
            "The message's mailbox account is not available in this application version.",
        )
    if (
        source.mailbox_identity_key is None
        or account.mailbox_identity_key != source.mailbox_identity_key
    ):
        raise ApiError(
            "connect_source_unavailable",
            "The message's mailbox identity no longer matches the connected account.",
        )
    return source


def _attachment_contract_size(provider: str, byte_size: int) -> int:
    """Return a safe pre-fetch size; IMAP BODYSTRUCTURE size is not decoded length."""
    return 1 if provider == IMAP_PROVIDER else byte_size


def _attachment_is_locally_fetchable(provider: str, byte_size: int) -> bool:
    return provider != IMAP_PROVIDER or byte_size <= MAX_MESSAGE_BYTES


def _attachment_download_matches(provider: str, byte_size: int, content: bytes) -> bool:
    return provider == IMAP_PROVIDER or len(content) == byte_size


def _retained_connect_message_source(runtime: Runtime, message_id: str) -> MessageSource:
    source = _configured_message_source(runtime, message_id)
    observed_at = datetime.now(UTC)
    # Connect fetches only a message within the cutoff, judged by its newest copy
    # (contract D-scope, D-identity).
    if message_id not in runtime.store.logical_messages_within_cutoff(
        (message_id,),
        cutoff=observed_at - timedelta(days=runtime.config.retention_days),
        now=observed_at,
    ):
        raise ApiError(
            "connect_source_unavailable",
            "The source attachment is outside the configured retention window.",
        )
    return source


def _verified_mailbox_attachment_bytes(
    runtime: Runtime,
    source: MessageSource,
    part_id: str,
    attachment_id: str | None,
    remaining_timeout: Callable[[], float] | None = None,
    *,
    source_provider_message_id: str | None = None,
) -> bytes:
    if not runtime.store.source_start(source.message_id, eligibility=removal.CONTENT):
        raise ApiError(
            "connect_source_unavailable",
            "The source attachment is no longer available for handoff.",
        )
    mailbox = load_mailbox_account(
        runtime.config,
        runtime.store,
        source.provider,
        source.account_id,
        remaining_timeout,
    )
    if (mailbox.provider, mailbox.account_id) != (source.provider, source.account_id):
        raise RuntimeError("Mailbox identity changed while opening the provider")
    gateway = mailbox.gateway
    with mailbox_polling_session(gateway):
        try:
            live_identity = gateway.mailbox_identity_key()
        except MailboxError as exc:
            raise ApiError(
                "connect_source_unavailable",
                "The message's live mailbox identity is unavailable.",
            ) from exc
        if source.mailbox_identity_key is None or live_identity != source.mailbox_identity_key:
            raise ApiError(
                "connect_source_unavailable",
                "The message's mailbox identity changed while opening the provider.",
            )
        if remaining_timeout is not None:
            gateway.set_operation_timeout(remaining_timeout())
        # The attachment id belongs to the copy whose content listed it (contract
        # D-identity), so the bytes are read from that copy.
        return gateway.attachment_bytes(
            source_provider_message_id or source.provider_message_id,
            part_id,
            attachment_id,
        )


def _attachment_export(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id", "part_id", "destination_dir"})
    message_id = payload.get("message_id")
    part_id = payload.get("part_id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    if not isinstance(part_id, str):
        raise ApiError("invalid_request", "part_id must be a string")
    destination = _attachment_destination(payload.get("destination_dir"))
    runtime = _runtime(request)
    try:
        attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    source = _configured_message_source(runtime, message_id)
    content = _verified_mailbox_attachment_bytes(
        runtime,
        source,
        part_id,
        attachment.attachment_id,
        source_provider_message_id=attachment.source_provider_message_id,
    )
    if not _attachment_download_matches(source.provider, attachment.byte_size, content):
        raise MailboxError("Mailbox attachment size did not match stored metadata")
    try:
        path = _write_attachment(destination, attachment.filename, content)
    except OSError as exc:
        logger.warning("Attachment export failed: %s", exc)
        raise ApiError("export_failed", "Attachment could not be prepared") from exc
    return {
        "byte_size": len(content),
        "filename": attachment.filename,
        "media_type": attachment.media_type,
        "path": str(path),
    }


def _connect_catalog(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    return connect.discover_capabilities(
        required_manifest_features=("fixed-parameters-v1",),
    ).public_result()


def _connect_capabilities(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    return connect.discover_summary_capability().public_result()


def _connect_attachment_ids(payload: dict[str, object]) -> tuple[str, str]:
    message_id = payload.get("message_id")
    part_id = payload.get("part_id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    if not isinstance(part_id, str):
        raise ApiError("invalid_request", "part_id must be a string")
    return message_id, part_id


def _connect_attachment_capabilities(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id", "part_id"})
    message_id, part_id = _connect_attachment_ids(payload)
    runtime = _runtime(request)
    try:
        attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    source = _configured_message_source(runtime, message_id)
    catalog = connect.discover_capabilities(
        required_manifest_features=("fixed-parameters-v1",),
    )
    items = (
        catalog.compatible(
            attachment.media_type,
            _attachment_contract_size(source.provider, attachment.byte_size),
        )
        if _attachment_is_locally_fetchable(source.provider, attachment.byte_size)
        else ()
    )
    return {
        "items": [capability.public_dict() for capability in items],
        "diagnostic": (
            {"code": catalog.diagnostic_code} if catalog.diagnostic_code is not None else None
        ),
    }


def _selection_object(
    payload: dict[str, object], field: str, required_fields: set[str]
) -> dict[str, object]:
    value = payload.get(field)
    if not isinstance(value, dict) or set(value) != required_fields:
        names = ", ".join(sorted(required_fields))
        raise ApiError(
            "invalid_request",
            f"{field} must be an object containing exactly: {names}",
        )
    if any(not isinstance(value[name], str) or not value[name].strip() for name in required_fields):
        raise ApiError("invalid_request", f"{field} identity fields must be non-empty strings")
    return value


def _generic_invocation_selection(
    payload: dict[str, object],
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, object],
    bool,
]:
    provider = _selection_object(
        payload,
        "provider",
        {"app_id", "version", "instance_id"},
    )
    capability_ref = _selection_object(payload, "capability", {"id", "version"})
    parameters = payload.get("parameters", {})
    if not isinstance(parameters, dict) or any(not isinstance(name, str) for name in parameters):
        raise ApiError("invalid_request", "parameters must be an object with string keys")
    confirmed = payload.get("confirmed", False)
    if not isinstance(confirmed, bool):
        raise ApiError("invalid_request", "confirmed must be a boolean")

    return (
        {name: str(provider[name]) for name in ("app_id", "version", "instance_id")},
        {name: str(capability_ref[name]) for name in ("id", "version")},
        parameters,
        confirmed,
    )


def _discover_selected_generic_capability(
    provider: dict[str, str],
    capability_ref: dict[str, str],
    parameters: dict[str, object],
    *,
    remaining_timeout: Callable[[], float] | None = None,
) -> tuple[connect.DiscoveredCapability, dict[str, str | int | bool]]:

    instance_id = str(provider["instance_id"])

    catalog = connect.discover_capabilities(
        provider_instance_id=instance_id,
        remaining_timeout=remaining_timeout,
        required_manifest_features=("fixed-parameters-v1",),
    )

    def matching_provider(item: connect.DiscoveredCapability) -> bool:
        return (
            item.app_id == provider["app_id"]
            and item.app_version == provider["version"]
            and item.instance_id == instance_id
        )

    provider_items = tuple(item for item in catalog.items if matching_provider(item))
    if not provider_items:
        # Only the reachable selected instance can prove its app identity changed.
        # Another instance of the same app may coexist while this one restarts.
        identity_changed = catalog.diagnostic_code is None and any(
            item.instance_id == instance_id and not matching_provider(item)
            for item in catalog.items
        )
        raise ApiError(
            "provider_unavailable",
            "The selected local capability provider is unavailable.",
            retryable=not identity_changed,
        )
    matches = tuple(
        item
        for item in provider_items
        if item.capability_id == capability_ref["id"]
        and item.capability_version == capability_ref["version"]
    )
    if len(matches) != 1:
        raise ApiError(
            "capability_unavailable",
            "The selected local capability is unavailable.",
        )
    selected = matches[0]
    return selected, connect.validate_capability_parameters(selected, parameters)


def _connect_result(job: ConnectJob) -> dict[str, object]:
    if (
        job.status != "completed"
        or job.summary_version is None
        or job.summary_text is None
        or job.warnings_json is None
    ):
        raise RuntimeError("Completed Connect job is missing its durable result")
    warnings = Store.completed_connect_warnings(job)
    return {
        "job_id": job.job_id,
        "capability_id": job.capability_id,
        "capability_version": job.capability_version,
        "status": job.status,
        "summary": {
            "summary_version": job.summary_version,
            "text": job.summary_text,
            "warnings": warnings,
        },
    }


def _tracked_job(job: ConnectJob, filename: str) -> connect.PreparedSummaryJob:
    return connect.restore_summary_job(
        job_id=job.job_id,
        artifact_id=job.input_artifact_id,
        media_type=job.input_media_type,
        byte_size=job.input_byte_size,
        sha256=job.input_sha256,
        filename=filename,
    )


def _generic_connect_result(
    runtime: Runtime, job: ConnectJob, *, required_manifest_features: tuple[str, ...] | None = None
) -> dict[str, object]:
    if (
        job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.status != "completed"
        or job.provider_app_id is None
        or job.provider_app_version is None
        or job.provider_instance_id is None
        or job.input_display_name is None
        or job.source_app_id is None
    ):
        raise RuntimeError("Completed Connect v2 job is missing its durable provenance")
    outputs = Store.completed_connect_outputs(job)
    if required_manifest_features is None:
        dispatch = runtime.store.connect_dispatch(job.job_id)
        if dispatch is None:
            raise RuntimeError("Connect result is missing its frozen feature identity")
        required_manifest_features = dispatch.required_manifest_features
    return {
        "required_manifest_features": list(required_manifest_features),
        "protocol_version": job.protocol_version,
        "job_id": job.job_id,
        "status": job.status,
        "provider": {
            "app_id": job.provider_app_id,
            "version": job.provider_app_version,
            "instance_id": job.provider_instance_id,
        },
        "capability": {
            "id": job.capability_id,
            "version": job.capability_version,
        },
        "input": {
            "artifact_id": job.input_artifact_id,
            "media_type": job.input_media_type,
            "display_name": job.input_display_name,
            "byte_size": job.input_byte_size,
            "sha256": job.input_sha256,
            "source_app_id": job.source_app_id,
        },
        "outputs": [output.metadata() for output in outputs],
    }


def _generic_connect_active_result(runtime: Runtime, job: ConnectJob) -> dict[str, object]:
    if (
        job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.status not in {"requested", "accepted", "processing"}
        or job.provider_app_id is None
        or job.provider_app_version is None
        or job.provider_instance_id is None
    ):
        raise RuntimeError("Active Connect v2 job is missing its durable provenance")
    dispatch = runtime.store.connect_dispatch(job.job_id)
    if dispatch is None or dispatch.state == "terminal":
        current = runtime.store.connect_job(job.job_id)
        if current is not None and current.status == "completed":
            return _generic_connect_result(runtime, current)
        if current is not None and current.status == "failed":
            raise _stored_connect_failure(current)
        raise RuntimeError("Active Connect v2 job is missing its dispatch state")
    return {
        "required_manifest_features": list(dispatch.required_manifest_features),
        "protocol_version": job.protocol_version,
        "job_id": job.job_id,
        "status": job.status,
        "provider": {
            "app_id": job.provider_app_id,
            "version": job.provider_app_version,
            "instance_id": job.provider_instance_id,
        },
        "capability": {
            "id": job.capability_id,
            "version": job.capability_version,
        },
        "outputs": [],
        "dispatch_state": dispatch.state,
        "queue_ahead": runtime.store.connect_queue_ahead(job.job_id),
        "next_attempt_at": dispatch.next_attempt_at,
        "dispatch_error": (
            {
                "code": dispatch.last_error_code,
                "message": dispatch.last_error_message,
            }
            if dispatch.last_error_code is not None and dispatch.last_error_message is not None
            else None
        ),
    }


def _selected_connect_output(
    payload: dict[str, object], runtime: Runtime
) -> tuple[ConnectJob, ConnectOutput]:
    message_id, part_id = _connect_attachment_ids(payload)
    job_id = payload.get("job_id")
    artifact_id = payload.get("artifact_id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ApiError("invalid_request", "job_id must be a non-empty string")
    if not isinstance(artifact_id, str) or not artifact_id.strip():
        raise ApiError("invalid_request", "artifact_id must be a non-empty string")
    job = runtime.store.connect_job(job_id, source_start=True)
    if (
        job is None
        or job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.message_id != message_id
        or job.part_id != part_id
    ):
        raise ApiError("not_found", "Capability output was not found")
    if job.status != "completed":
        raise ApiError("conflict", "Capability output is not complete")
    try:
        outputs = runtime.store.completed_connect_outputs(job)
    except RuntimeError as exc:
        logger.warning("Stored capability output failed validation: %s", exc)
        raise ApiError("output_invalid", "Stored capability output is invalid") from exc
    output = next((item for item in outputs if item.artifact_id == artifact_id), None)
    if output is None:
        raise ApiError("not_found", "Capability output was not found")
    return job, output


def _connect_output_present(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id", "part_id", "job_id", "artifact_id"})
    job, output = _selected_connect_output(payload, _runtime(request))
    if output.media_type == connect.OUTPUT_MEDIA_TYPE:
        summary = connect.decode_document_summary_output(
            connect.CapabilityOutput(
                artifact_id=output.artifact_id,
                media_type=output.media_type,
                display_name=output.display_name,
                byte_size=output.byte_size,
                sha256=output.sha256,
                payload=output.payload,
            ),
            connect.ArtifactIdentity(
                artifact_id=job.input_artifact_id,
                media_type=job.input_media_type,
                byte_size=job.input_byte_size,
                sha256=job.input_sha256,
            ),
        )
        presentation: dict[str, object] = {
            "kind": "document_summary",
            "summary": {
                "summary_version": summary.summary_version,
                "text": summary.text,
                "warnings": [dict(warning) for warning in summary.warnings],
            },
        }
    elif output.media_type == "text/plain" and output.byte_size <= MAX_NATIVE_TEXT_OUTPUT_BYTES:
        try:
            text = output.payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApiError("output_invalid", "Text capability output is not valid UTF-8") from exc
        presentation = {"kind": "text", "text": text}
    else:
        presentation = {"kind": "opaque"}
    return {
        "job_id": job.job_id,
        "output": output.metadata(),
        "presentation": presentation,
    }


def _connect_output_export(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {"message_id", "part_id", "job_id", "artifact_id", "destination_dir"},
    )
    job, output = _selected_connect_output(payload, _runtime(request))
    destination = _attachment_destination(payload.get("destination_dir"))
    try:
        path = _write_capability_output(destination, output.payload)
    except OSError as exc:
        logger.warning("Capability output export failed: %s", exc)
        raise ApiError("export_failed", "Capability output could not be prepared") from exc
    return {
        "job_id": job.job_id,
        "output": output.metadata(),
        "path": str(path),
    }


def _tracked_generic_job(
    job: ConnectJob,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
) -> connect.PreparedCapabilityJob:
    if (
        job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.capability_id != capability.capability_id
        or job.capability_version != capability.capability_version
        or job.provider_app_id != capability.app_id
        or job.provider_app_version != capability.app_version
        or job.provider_instance_id != capability.instance_id
        or job.source_app_id != connect.SOURCE_APP_ID
        or job.request_json is None
    ):
        raise RuntimeError("Connect v2 job is missing its durable provider request")
    if isinstance(capability, connect.RegisteredCapability):
        tracked = connect.restore_registered_capability_job(capability, job.request_json)
    else:
        tracked = connect.restore_persisted_capability_job(capability, job.request_json)
    if (
        tracked.job_id != job.job_id
        or tracked.artifact.artifact_id != job.input_artifact_id
        or tracked.artifact.media_type != job.input_media_type
        or tracked.artifact.byte_size != job.input_byte_size
        or tracked.artifact.sha256 != job.input_sha256
        or tracked.display_name != job.input_display_name
    ):
        raise RuntimeError("Connect v2 job request does not match its durable record")
    return tracked


def _apply_connect_update(
    store: Store, update: connect.JobUpdate | connect.CapabilityJobUpdate
) -> ConnectJob:
    allowed = {
        "requested": {"accepted", "processing", "completed", "failed"},
        "accepted": {"processing", "completed", "failed"},
        "processing": {"completed", "failed"},
    }
    active_rank = {"requested": 0, "accepted": 1, "processing": 2}
    for _attempt in range(4):
        current = store.connect_job(update.job_id)
        if current is None:
            raise RuntimeError("Connect job disappeared before its status could persist")
        if current.status == update.status:
            if (
                current.status == "completed"
                and current.capability_id == "certificate.extract"
                and isinstance(update, connect.CapabilityJobUpdate)
                and update.result is not None
            ):
                return store.reconcile_certificate_completed_replay(
                    job_id=update.job_id,
                    provider_app_id=update.provider_app_id,
                    provider_instance_id=update.provider_instance_id,
                    result=update.result.store_dict(),
                )
            return current
        if update.status in active_rank and (
            current.status in {"completed", "failed"}
            or active_rank.get(current.status, -1) > active_rank[update.status]
        ):
            return current
        if update.status not in allowed.get(current.status, set()):
            raise connect.ConnectError(
                "JOB_STATE_INVALID",
                "The local capability provider returned an invalid job transition.",
            )
        try:
            return store.transition_connect_job(
                job_id=update.job_id,
                expected_state=current.status,
                next_state=update.status,
                provider_app_id=update.provider_app_id,
                provider_instance_id=update.provider_instance_id,
                result=update.result.store_dict() if update.result else None,
                error=(
                    {
                        "code": update.error.code,
                        "message": str(update.error),
                        "retryable": update.error.retryable,
                    }
                    if update.error
                    else None
                ),
            )
        except RuntimeError:
            continue
    raise RuntimeError("Connect job status could not be persisted after concurrent updates")


def _mark_connect_failed(
    store: Store,
    job_id: str,
    provider: (
        connect.ProviderCapability
        | connect.DiscoveredCapability
        | connect.RegisteredCapability
    ),
    error: connect.ConnectError,
) -> None:
    for _attempt in range(4):
        current = store.connect_job(job_id)
        if current is None or current.status not in {
            "requested",
            "accepted",
            "processing",
        }:
            return
        try:
            store.transition_connect_job(
                job_id=job_id,
                expected_state=current.status,
                next_state="failed",
                provider_app_id=provider.app_id,
                provider_instance_id=provider.instance_id,
                error={
                    "code": error.code,
                    "message": str(error),
                    "retryable": error.retryable,
                },
            )
            return
        except RuntimeError:
            continue
    raise RuntimeError("Connect failure could not be persisted after concurrent updates")


def _persist_connect_failure(
    store: Store,
    job_id: str,
    provider: connect.ProviderCapability
    | connect.DiscoveredCapability
    | connect.RegisteredCapability,
    failure: connect.ConnectError,
    *,
    context: str = "Connect failure",
) -> None:
    """One persistence boundary; deployment refusal retains its original identity."""
    try:
        _mark_connect_failed(store, job_id, provider, failure)
    except DeploymentError:
        raise
    except Exception:
        logger.exception("%s could not be persisted", context)
        raise RuntimeError(f"{context} could not be persisted safely") from failure


def _run_connect_job(
    runtime: Runtime,
    provider: connect.ProviderCapability,
    job: connect.PreparedSummaryJob,
    content: bytes | None,
) -> dict[str, object]:
    if content is not None:
        current = runtime.store.connect_job(job.job_id)
        if current is None or not runtime.store.source_start(
            current.message_id, eligibility=removal.CONTENT
        ):
            raise ApiError(
                "connect_source_unavailable",
                "The source attachment is no longer available for handoff.",
            )
    client = connect.ConnectClient(provider)
    try:
        initial = client.submit(job, content) if content is not None else client.get(job)
        persisted = _apply_connect_update(runtime.store, initial)
        if persisted.status == "completed":
            return _connect_result(persisted)
        if persisted.status == "failed":
            raise _stored_connect_failure(persisted)
        final = client.wait_for_terminal(
            job,
            initial,
            lambda update: _apply_connect_update(runtime.store, update),
        )
        if final.status == "failed":
            if final.error is None:
                raise RuntimeError("Failed Connect job omitted its error")
            raise final.error
        if final.status != "completed" or final.result is None:
            raise RuntimeError("Connect job completed without a summary")
        if persisted.status != "completed":
            persisted = runtime.store.connect_job(job.job_id) or persisted
        return _connect_result(persisted)
    except connect.ConnectError as exc:
        if not exc.retryable and exc.code != "JOB_NOT_FOUND":
            _persist_connect_failure(runtime.store, job.job_id, provider, exc)
        raise


def _query_connect_job(
    runtime: Runtime,
    provider: connect.ProviderCapability,
    job: connect.PreparedSummaryJob,
) -> dict[str, object] | None:
    try:
        return _run_connect_job(runtime, provider, job, None)
    except connect.ConnectError as exc:
        current = runtime.store.connect_job(job.job_id)
        if (
            exc.code == "JOB_NOT_FOUND"
            and current is not None
            and current.status in {"requested", "accepted", "processing"}
        ):
            return None
        raise


def _generic_submission_proves_refusal(error: connect.ConnectError) -> bool:
    # A malformed response is not authoritative non-acceptance, even if its
    # decoder classifies the error as nonretryable. Keep GET reconciliation.
    return not error.retryable and error.code not in {"JOB_NOT_FOUND", "RESPONSE_INVALID"}


def _run_generic_connect_job(
    runtime: Runtime,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    job: connect.PreparedCapabilityJob,
    content: bytes | None,
    *,
    wait_for_terminal: bool = True,
) -> dict[str, object]:
    dispatch = runtime.store.connect_dispatch(job.job_id)
    features = (
        dispatch.required_manifest_features
        if dispatch is not None
        else capability.acknowledged_manifest_features
    )
    client = connect.ConnectV2Client(capability)
    try:
        initial = client.submit(job, content) if content is not None else client.get(job)
    except connect.ConnectError as exc:
        if content is not None and _generic_submission_proves_refusal(exc):
            _persist_connect_failure(runtime.store, job.job_id, capability, exc)
        raise
    persisted = _apply_connect_update(runtime.store, initial)
    return _finish_generic_connect_job(
        runtime,
        client,
        job,
        initial,
        persisted,
        wait_for_terminal=wait_for_terminal,
        required_manifest_features=features,
    )


def _finish_generic_connect_job(
    runtime: Runtime,
    client: connect.ConnectV2Client,
    job: connect.PreparedCapabilityJob,
    initial: connect.CapabilityJobUpdate,
    persisted: ConnectJob,
    *,
    wait_for_terminal: bool = True,
    required_manifest_features: tuple[str, ...],
) -> dict[str, object]:
    if persisted.status == "completed":
        return _generic_connect_result(
            runtime, persisted, required_manifest_features=required_manifest_features
        )
    if persisted.status == "failed":
        raise _stored_connect_failure(persisted)
    if not wait_for_terminal:
        raise connect.ConnectError(
            "JOB_TIMEOUT",
            "The local capability job remains active after this queue pump pass.",
            retryable=True,
        )

    def persist_update(update: connect.CapabilityJobUpdate) -> ConnectJob:
        nonlocal persisted
        persisted = _apply_connect_update(runtime.store, update)
        return persisted

    final = client.wait_for_terminal(
        job,
        initial,
        persist_update,
    )
    if final.status == "failed":
        if final.error is None:
            raise RuntimeError("Failed Connect v2 job omitted its error")
        raise final.error
    if final.status != "completed" or final.result is None:
        raise RuntimeError("Connect v2 job completed without a result")
    if persisted.status != "completed":
        persisted = runtime.store.connect_job(job.job_id) or persisted
    return _generic_connect_result(
        runtime, persisted, required_manifest_features=required_manifest_features
    )


def _connect_retry_delay(failure_count: int) -> int:
    if failure_count < 0:
        raise ValueError("Connect retry failure count cannot be negative")
    return CONNECT_RETRY_DELAYS_SECONDS[min(failure_count, len(CONNECT_RETRY_DELAYS_SECONDS) - 1)]


def _defer_generic_connect_error(
    runtime: Runtime,
    job_id: str,
    error: connect.ConnectError,
    *,
    submitted: bool,
) -> None:
    dispatch = runtime.store.connect_dispatch(job_id)
    current = runtime.store.connect_job(job_id)
    if (
        dispatch is None
        or current is None
        or current.status
        not in {
            "requested",
            "accepted",
            "processing",
        }
    ):
        return
    if (
        submitted
        and current.status == "requested"
        and dispatch.state == "dispatching"
        and error.code == "PROVIDER_BUSY"
        and error.retryable
    ):
        runtime.store.defer_connect_job(
            job_id=job_id,
            expected_dispatch_state=dispatch.state,
            next_dispatch_state="waiting",
            error_code=error.code,
            error_message=str(error),
            delay_seconds=_connect_retry_delay(max(dispatch.attempt_count - 1, 0)),
        )
        return
    next_state = "provider_owned" if current.status in {"accepted", "processing"} else "reconciling"
    runtime.store.defer_connect_job(
        job_id=job_id,
        expected_dispatch_state=dispatch.state,
        next_dispatch_state=next_state,
        error_code=error.code,
        error_message=str(error),
        delay_seconds=_connect_retry_delay(dispatch.reconciliation_failure_count),
    )


def _persist_connect_entitlement_failure(
    runtime: Runtime,
    job_id: str,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    failure: connect.ConnectError,
) -> None:
    _persist_connect_failure(
        runtime.store, job_id, capability, failure, context="Connect entitlement failure"
    )


def _defer_inactive_automation_job(
    runtime: Runtime,
    job_id: str,
    *,
    expected_dispatch_state: str,
    next_dispatch_state: str,
) -> None:
    runtime.store.defer_connect_job(
        job_id=job_id,
        expected_dispatch_state=expected_dispatch_state,
        next_dispatch_state=next_dispatch_state,
        error_code="entitlement_inactive",
        error_message="Automation entitlements are inactive.",
        delay_seconds=30,
        pause_automation_deadline=True,
        pause_linked_automation_fires=True,
    )


def _require_submission_authority_for_job(
    runtime: Runtime,
    job_id: str,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    *,
    expected_dispatch_state: str,
    inactive_dispatch_state: str,
) -> bool:
    if not _automation_submission_authority_active(
        runtime,
        job_id,
        expected_dispatch_state=expected_dispatch_state,
        inactive_dispatch_state=inactive_dispatch_state,
    ):
        return False
    try:
        connect.require_connect_entitlement()
    except connect.ConnectError as exc:
        if runtime.store.connect_job_requires_automation_entitlement(job_id):
            current = runtime.store.connect_dispatch(job_id)
            if current is None:
                raise RuntimeError("Connect submission lost its dispatch state") from exc
            _defer_inactive_automation_job(
                runtime,
                job_id,
                expected_dispatch_state=current.state,
                next_dispatch_state=inactive_dispatch_state,
            )
            return False
        _persist_connect_entitlement_failure(runtime, job_id, capability, exc)
        raise
    return True


def _automation_submission_authority_active(
    runtime: Runtime,
    job_id: str,
    *,
    expected_dispatch_state: str,
    inactive_dispatch_state: str,
) -> bool:
    automation_origin = runtime.store.connect_job_requires_automation_entitlement(job_id)
    automation_active = _automation_entitlement_active()
    if automation_active:
        for fire in runtime.store.automation_fires_linked_to_job(job_id):
            if fire.state == "entitlement_paused":
                runtime.store.resume_automation_fire_job(
                    fire_id=fire.fire_id,
                    expected_version=fire.state_version,
                )
    elif automation_origin:
        _defer_inactive_automation_job(
            runtime,
            job_id,
            expected_dispatch_state=expected_dispatch_state,
            next_dispatch_state=inactive_dispatch_state,
        )
        return False
    else:
        runtime.store.pause_interactive_job_automation_fires(job_id)
    return True


def _query_generic_connect_job(
    runtime: Runtime,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    job: connect.PreparedCapabilityJob,
    *,
    wait_for_terminal: bool = True,
) -> dict[str, object] | None:
    try:
        return _run_generic_connect_job(
            runtime,
            capability,
            job,
            None,
            wait_for_terminal=wait_for_terminal,
        )
    except connect.ConnectError as exc:
        current = runtime.store.connect_job(job.job_id)
        dispatch = runtime.store.connect_dispatch(job.job_id)
        if (
            exc.code == "JOB_NOT_FOUND"
            and current is not None
            and current.status == "requested"
            and dispatch is not None
            and dispatch.highest_provider_state == "requested"
        ):
            return None
        raise


def _stored_connect_failure(job: ConnectJob) -> ApiError:
    return ApiError(
        (job.error_code or "connect_job_failed").casefold(),
        job.error_message or "The local capability job failed.",
    )


def _require_generic_connect_lane_lock(
    runtime: Runtime,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
) -> Path:
    lock_path = connect_lane_lock_path(
        runtime.store.path,
        protocol_version=connect.GENERIC_PROTOCOL_VERSION,
        provider_app_id=capability.app_id,
        provider_instance_id=capability.instance_id,
    )
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "connect_queue_unavailable",
            "Connect provider dispatch requires native operation locking.",
        )
    return lock_path


def _fail_generic_connect_source(
    runtime: Runtime,
    job_id: str,
    capability: connect.DiscoveredCapability,
) -> None:
    _mark_connect_failed(
        runtime.store,
        job_id,
        capability,
        connect.ConnectError(
            "CONNECT_SOURCE_UNAVAILABLE",
            "The source attachment is no longer available for handoff.",
        ),
    )


def _fail_generic_connect_record(
    runtime: Runtime,
    job: ConnectJob,
    *,
    code: str,
    message: str,
) -> None:
    if job.provider_app_id is None or job.provider_instance_id is None:
        raise RuntimeError("Connect v2 job is missing provider provenance")
    runtime.store.transition_connect_job(
        job_id=job.job_id,
        expected_state=job.status,
        next_state="failed",
        provider_app_id=job.provider_app_id,
        provider_instance_id=job.provider_instance_id,
        error={"code": code, "message": message, "retryable": False},
    )


def _submit_generic_connect_job(
    runtime: Runtime,
    capability: connect.DiscoveredCapability,
    tracked: connect.PreparedCapabilityJob,
    message_id: str,
    content: Callable[[], bytes],
    *,
    inactive_dispatch_state: str,
    wait_for_terminal: bool = True,
) -> dict[str, object]:
    busy_message = "The Connect source attachment is being changed"
    try:
        with runtime.store.source_locks((message_id,), busy_message=busy_message):
            dispatch = runtime.store.connect_dispatch(tracked.job_id)
            if dispatch is None:
                raise RuntimeError("Connect source handoff is missing dispatch state")
            if not dispatch.source_available:
                _fail_generic_connect_source(runtime, tracked.job_id, capability)
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment is no longer available for handoff.",
                )
            try:
                payload = content()
            except ApiError as exc:
                if exc.code not in {"not_found", "connect_source_unavailable"}:
                    raise
                _fail_generic_connect_source(runtime, tracked.job_id, capability)
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment is no longer available for handoff.",
                ) from exc
            except (MailboxMessageInvalid, MailboxMessageUnavailable) as exc:
                _fail_generic_connect_source(runtime, tracked.job_id, capability)
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment is no longer available for handoff.",
                ) from exc
            except (MailboxAccountUnavailable, MailboxError) as exc:
                refreshed = runtime.store.connect_dispatch(tracked.job_id)
                if refreshed is None:
                    raise RuntimeError("Connect source retry is missing dispatch state") from exc
                runtime.store.defer_connect_job(
                    job_id=tracked.job_id,
                    expected_dispatch_state=refreshed.state,
                    next_dispatch_state="waiting",
                    error_code="CONNECT_SOURCE_TEMPORARILY_UNAVAILABLE",
                    error_message="The source attachment could not be fetched.",
                    delay_seconds=_connect_retry_delay(max(refreshed.attempt_count - 1, 0)),
                )
                raise ApiError(
                    "connect_source_temporarily_unavailable",
                    "The source attachment could not be fetched; it remains queued.",
                ) from exc
            if (
                len(payload) != tracked.artifact.byte_size
                or hashlib.sha256(payload).hexdigest() != tracked.artifact.sha256
            ):
                _fail_generic_connect_source(runtime, tracked.job_id, capability)
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment changed before handoff.",
                )
            if not _require_submission_authority_for_job(
                runtime,
                tracked.job_id,
                capability,
                expected_dispatch_state="dispatching",
                inactive_dispatch_state=inactive_dispatch_state,
            ):
                current = runtime.store.connect_job(tracked.job_id)
                if current is None:
                    raise RuntimeError("Connect v2 job disappeared after entitlement deferral")
                return _generic_connect_active_result(runtime, current)
            client = connect.ConnectV2Client(capability)
            try:
                initial = client.submit(tracked, payload)
            except connect.ConnectError as exc:
                if _generic_submission_proves_refusal(exc):
                    _persist_connect_failure(runtime.store, tracked.job_id, capability, exc)
                else:
                    _defer_generic_connect_error(
                        runtime,
                        tracked.job_id,
                        exc,
                        submitted=True,
                    )
                raise
            persisted = _apply_connect_update(runtime.store, initial)
    except RuntimeError as exc:
        if str(exc) != busy_message:
            raise
        dispatch = runtime.store.connect_dispatch(tracked.job_id)
        if dispatch is None:
            raise RuntimeError("Connect source retry is missing dispatch state") from exc
        runtime.store.defer_connect_job(
            job_id=tracked.job_id,
            expected_dispatch_state=dispatch.state,
            next_dispatch_state="waiting",
            error_code="CONNECT_SOURCE_LOCKED",
            error_message="The source attachment is being changed.",
            delay_seconds=2,
        )
        raise ApiError(
            "connect_job_in_progress",
            "The source attachment is being changed; the job remains queued.",
        ) from exc
    try:
        return _finish_generic_connect_job(
            runtime,
            client,
            tracked,
            initial,
            persisted,
            wait_for_terminal=wait_for_terminal,
            required_manifest_features=dispatch.required_manifest_features,
        )
    except connect.ConnectError as exc:
        _defer_generic_connect_error(
            runtime,
            tracked.job_id,
            exc,
            submitted=False,
        )
        raise


def _require_persisted_capability_authority(
    runtime: Runtime,
    job: ConnectJob,
    dispatch: ConnectDispatch,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
) -> None:
    if not dispatch.capability_authority_known:
        _fail_generic_connect_record(
            runtime,
            job,
            code="capability_authority_unknown",
            message="The admitted provider capability authority is unknown.",
        )
        raise ApiError(
            "capability_authority_unknown",
            "The admitted provider capability authority is unknown.",
        )
    if (
        dispatch.capability_external_effects == capability.external_effects
        and dispatch.capability_confirmation_required
        == capability.confirmation_required
        and dispatch.capability_produces == tuple(sorted(set(capability.produces)))
    ):
        return
    _fail_generic_connect_record(
        runtime,
        job,
        code="capability_authority_changed",
        message="The provider capability authority changed after admission.",
    )
    raise ApiError(
        "capability_authority_changed",
        "The provider capability authority changed after admission.",
    )


def _run_claimed_generic_connect_job(
    runtime: Runtime,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    claimed_job: ConnectJob,
    dispatch: ConnectDispatch,
    content: Callable[[], bytes],
    *,
    reconcile_first: bool = False,
    wait_for_terminal: bool = True,
) -> dict[str, object]:
    tracked = _tracked_generic_job(claimed_job, capability)
    _require_persisted_capability_authority(
        runtime,
        claimed_job,
        dispatch,
        capability,
    )
    if dispatch.state == "dispatching" and not reconcile_first:
        if not isinstance(capability, connect.DiscoveredCapability):
            raise RuntimeError("Connect v2 submission is missing its admitted manifest")
        if not _require_submission_authority_for_job(
            runtime,
            tracked.job_id,
            capability,
            expected_dispatch_state=dispatch.state,
            inactive_dispatch_state="waiting",
        ):
            return _generic_connect_active_result(runtime, claimed_job)
        return _submit_generic_connect_job(
            runtime,
            capability,
            tracked,
            claimed_job.message_id,
            content,
            inactive_dispatch_state="waiting",
            wait_for_terminal=wait_for_terminal,
        )

    try:
        reconciled = _query_generic_connect_job(
            runtime,
            capability,
            tracked,
            wait_for_terminal=wait_for_terminal,
        )
    except connect.ConnectError as exc:
        _defer_generic_connect_error(
            runtime,
            tracked.job_id,
            exc,
            submitted=False,
        )
        raise
    if reconciled is not None:
        return reconciled
    refreshed = runtime.store.connect_job(claimed_job.job_id)
    if refreshed is None:
        raise RuntimeError("Connect v2 job disappeared during reconciliation")
    if refreshed.status == "completed":
        return _generic_connect_result(runtime, refreshed)
    if refreshed.status == "failed":
        raise _stored_connect_failure(refreshed)
    current_dispatch = runtime.store.connect_dispatch(refreshed.job_id)
    if current_dispatch is None:
        raise RuntimeError("Connect reconciliation lost its dispatch state")
    if isinstance(capability, connect.RegisteredCapability):
        if not _require_submission_authority_for_job(
            runtime,
            tracked.job_id,
            capability,
            expected_dispatch_state=current_dispatch.state,
            inactive_dispatch_state="reconciling",
        ):
            current = runtime.store.connect_job(tracked.job_id)
            if current is None:
                raise RuntimeError("Connect v2 job disappeared after entitlement deferral")
            return _generic_connect_active_result(runtime, current)
        discovered, diagnostic = _discover_persisted_generic_capability(
            refreshed,
            current_dispatch,
            require_entitlement=True,
        )
        if discovered is None:
            runtime.store.defer_connect_job(
                job_id=refreshed.job_id,
                expected_dispatch_state=current_dispatch.state,
                next_dispatch_state="reconciling",
                error_code=diagnostic or "provider_unavailable",
                error_message="The durable Connect provider is unavailable for resubmission.",
                delay_seconds=CONNECT_PROVIDER_ABSENCE_DELAY_SECONDS,
            )
            current = runtime.store.connect_job(refreshed.job_id)
            if current is None:
                raise RuntimeError("Connect v2 job disappeared after provider deferral")
            return _generic_connect_active_result(runtime, current)
        capability = discovered
    _require_persisted_capability_authority(
        runtime,
        refreshed,
        current_dispatch,
        capability,
    )
    tracked = _tracked_generic_job(refreshed, capability)
    if not capability.accepts_artifact(tracked.artifact.media_type, tracked.artifact.byte_size):
        raise ApiError(
            "unsupported_attachment",
            "The attachment is no longer accepted by the selected capability.",
        )
    try:
        runtime.store.reset_connect_job_for_resubmission(
            job_id=tracked.job_id,
            expected_state=refreshed.status,
            provider_app_id=capability.app_id,
            provider_instance_id=capability.instance_id,
        )
        reclaimed = runtime.store.claim_connect_lane_head(
            provider_app_id=capability.app_id,
            provider_instance_id=capability.instance_id,
            expected_job_id=tracked.job_id,
        )
        if reclaimed is None or reclaimed[1].state != "dispatching":
            raise RuntimeError("Connect job could not reclaim its provider lane")
    except KeyError as exc:
        raise ApiError(
            "connect_source_unavailable",
            "The source attachment is no longer available for handoff.",
        ) from exc
    except RuntimeError as exc:
        concurrent = runtime.store.connect_job(tracked.job_id)
        if concurrent is not None and concurrent.status == "completed":
            return _generic_connect_result(runtime, concurrent)
        if concurrent is not None and concurrent.status == "failed":
            raise _stored_connect_failure(concurrent) from exc
        raise ApiError(
            "connect_job_in_progress",
            "The local capability job changed while it was being reconciled.",
        ) from exc
    reclaimed_dispatch = reclaimed[1]
    if not _require_submission_authority_for_job(
        runtime,
        tracked.job_id,
        capability,
        expected_dispatch_state=reclaimed_dispatch.state,
        inactive_dispatch_state="reconciling",
    ):
        current = runtime.store.connect_job(tracked.job_id)
        if current is None:
            raise RuntimeError("Connect v2 job disappeared after entitlement deferral")
        return _generic_connect_active_result(runtime, current)
    return _submit_generic_connect_job(
        runtime,
        capability,
        tracked,
        refreshed.message_id,
        content,
        inactive_dispatch_state="reconciling",
        wait_for_terminal=wait_for_terminal,
    )


def _resume_generic_connect_job(
    runtime: Runtime,
    capability: connect.DiscoveredCapability | connect.RegisteredCapability,
    active: ConnectJob,
    content: Callable[[], bytes],
    *,
    reconcile_first: bool = False,
) -> dict[str, object]:
    lock_path = _require_generic_connect_lane_lock(runtime, capability)
    busy_message = "Another Connect provider operation is already running"
    try:
        with connect_operation_lock(lock_path, busy_message):
            claimed = runtime.store.claim_connect_lane_head(
                provider_app_id=capability.app_id,
                provider_instance_id=capability.instance_id,
                expected_job_id=active.job_id,
            )
            if claimed is None:
                current = runtime.store.connect_job(active.job_id)
                if current is not None and current.status == "completed":
                    return _generic_connect_result(runtime, current)
                if current is not None and current.status == "failed":
                    raise _stored_connect_failure(current)
                if current is not None:
                    return _generic_connect_active_result(runtime, current)
                raise RuntimeError("Connect v2 job disappeared while waiting in its lane")
            claimed_job, dispatch = claimed
            try:
                return _run_claimed_generic_connect_job(
                    runtime,
                    capability,
                    claimed_job,
                    dispatch,
                    content,
                    reconcile_first=reconcile_first,
                )
            except (ApiError, connect.ConnectError):
                current = runtime.store.connect_job(active.job_id)
                if current is not None and current.status in {
                    "requested",
                    "accepted",
                    "processing",
                }:
                    return _generic_connect_active_result(runtime, current)
                raise
    except RuntimeError as exc:
        if str(exc) == busy_message:
            current = runtime.store.connect_job(active.job_id)
            if current is not None and current.status in {
                "requested",
                "accepted",
                "processing",
            }:
                return _generic_connect_active_result(runtime, current)
            raise ApiError(
                "connect_job_in_progress",
                "Another capability job is using the selected provider.",
            ) from exc
        raise


def _discover_persisted_generic_capability(
    job: ConnectJob,
    dispatch: ConnectDispatch,
    *,
    require_entitlement: bool,
) -> tuple[
    connect.DiscoveredCapability | connect.RegisteredCapability | None,
    str | None,
]:
    if (
        job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.provider_app_id is None
        or job.provider_app_version is None
        or job.provider_instance_id is None
    ):
        raise RuntimeError("Connect v2 job is missing provider provenance")
    if not require_entitlement:
        return connect.registered_capability_for_reconciliation(
            app_id=job.provider_app_id,
            app_version=job.provider_app_version,
            instance_id=job.provider_instance_id,
            capability_id=job.capability_id,
            capability_version=job.capability_version,
            produces=dispatch.capability_produces,
            external_effects=dispatch.capability_external_effects,
            confirmation_required=dispatch.capability_confirmation_required,
        )
    catalog = connect.discover_capabilities(
        provider_instance_id=job.provider_instance_id,
        required_manifest_features=dispatch.required_manifest_features,
    )
    matches = tuple(
        item
        for item in catalog.items
        if item.app_id == job.provider_app_id
        and item.app_version == job.provider_app_version
        and item.instance_id == job.provider_instance_id
        and item.capability_id == job.capability_id
        and item.capability_version == job.capability_version
        and set(dispatch.required_manifest_features).issubset(item.acknowledged_manifest_features)
    )
    if len(matches) == 1:
        return matches[0], None
    return None, catalog.diagnostic_code or "capability_unavailable"


def _connect_queue_item(runtime: Runtime, job_id: str, outcome: str) -> dict[str, object]:
    job = runtime.store.connect_job(job_id)
    dispatch = runtime.store.connect_dispatch(job_id)
    return {
        "job_id": job_id,
        "job_status": job.status if job is not None else "removed",
        "dispatch_state": dispatch.state if dispatch is not None else "removed",
        "outcome": outcome,
    }


def _next_connect_queue_wakeup(
    runtime: Runtime,
    items: list[dict[str, object]],
    observed_at: datetime,
) -> datetime | None:
    attempted = {str(item["job_id"]): str(item["outcome"]) for item in items}
    wakeups = []
    for job_id, wakeup in runtime.store.connect_queue_wakeups(now=observed_at):
        outcome = attempted.get(job_id)
        if wakeup <= observed_at and outcome is not None:
            retry_seconds = 2 if outcome == "lock_contended" else 30
            wakeup = observed_at + timedelta(seconds=retry_seconds)
        wakeups.append(wakeup)
    pending_fires = runtime.store.automation_fires_in_states(
        ("pending_dispatch",), limit=1
    )
    if pending_fires:
        updated_at = datetime.fromisoformat(pending_fires[0].updated_at)
        if updated_at.tzinfo is None:
            raise RuntimeError("Automation fire update time is missing its timezone")
        wakeups.append(
            max(
                observed_at,
                updated_at.astimezone(UTC)
                + timedelta(seconds=CONNECT_PROVIDER_ABSENCE_DELAY_SECONDS),
            )
        )
    if _automation_entitlement_active() and runtime.store.automation_fires_in_states(
        ("entitlement_paused",), limit=1
    ):
        wakeups.append(observed_at)
    if runtime.store.automation_fire_settlement_due():
        wakeups.append(observed_at)
    return min(wakeups) if wakeups else None


def _pump_generic_connect_lane(runtime: Runtime, head: ConnectJob) -> dict[str, object]:
    if head.provider_app_id is None or head.provider_instance_id is None:
        raise RuntimeError("Connect v2 job is missing provider provenance")
    lock_path = connect_lane_lock_path(
        runtime.store.path,
        protocol_version=connect.GENERIC_PROTOCOL_VERSION,
        provider_app_id=head.provider_app_id,
        provider_instance_id=head.provider_instance_id,
    )
    if not operation_lock_supported(lock_path):
        return _connect_queue_item(runtime, head.job_id, "lock_unavailable")
    busy_message = "Another Connect provider operation is already running"
    try:
        with connect_operation_lock(lock_path, busy_message):
            linked_fires = runtime.store.automation_fires_linked_to_job(head.job_id)
            automation_authority_required = (
                runtime.store.connect_job_requires_automation_entitlement(head.job_id)
            )
            automation_authorized = _automation_entitlement_active()
            if linked_fires and not automation_authorized and not automation_authority_required:
                runtime.store.pause_interactive_job_automation_fires(head.job_id)
            elif automation_authorized:
                for fire in linked_fires:
                    if fire.state == "entitlement_paused":
                        runtime.store.resume_automation_fire_job(
                            fire_id=fire.fire_id,
                            expected_version=fire.state_version,
                        )
            claimed = runtime.store.claim_connect_lane_head(
                provider_app_id=head.provider_app_id,
                provider_instance_id=head.provider_instance_id,
                expected_job_id=head.job_id,
            )
            if claimed is None:
                return _connect_queue_item(runtime, head.job_id, "not_due")
            claimed_job, dispatch = claimed
            proven_new_submission = dispatch.state == "dispatching"
            if proven_new_submission:
                if not _automation_submission_authority_active(
                    runtime,
                    claimed_job.job_id,
                    expected_dispatch_state=dispatch.state,
                    inactive_dispatch_state="waiting",
                ):
                    return _connect_queue_item(runtime, head.job_id, "entitlement_paused")
                try:
                    connect.require_connect_entitlement()
                except connect.ConnectError as exc:
                    if runtime.store.connect_job_requires_automation_entitlement(
                        claimed_job.job_id
                    ):
                        _defer_inactive_automation_job(
                            runtime,
                            claimed_job.job_id,
                            expected_dispatch_state=dispatch.state,
                            next_dispatch_state="waiting",
                        )
                        return _connect_queue_item(
                            runtime, head.job_id, "entitlement_paused"
                        )
                    _fail_generic_connect_record(
                        runtime,
                        claimed_job,
                        code=exc.code,
                        message=str(exc),
                    )
                    return _connect_queue_item(runtime, head.job_id, "failed")
            capability, diagnostic = _discover_persisted_generic_capability(
                claimed_job,
                dispatch,
                require_entitlement=proven_new_submission,
            )
            if capability is None:
                next_state = (
                    "waiting"
                    if proven_new_submission
                    else (
                        "provider_owned"
                        if claimed_job.status in {"accepted", "processing"}
                        else "reconciling"
                    )
                )
                runtime.store.defer_connect_job(
                    job_id=claimed_job.job_id,
                    expected_dispatch_state=dispatch.state,
                    next_dispatch_state=next_state,
                    error_code=(diagnostic or "provider_unavailable"),
                    error_message="The durable Connect provider is unavailable.",
                    delay_seconds=CONNECT_PROVIDER_ABSENCE_DELAY_SECONDS,
                )
                return _connect_queue_item(runtime, head.job_id, "deferred")

            def content() -> bytes:
                try:
                    attachment = runtime.store.attachment(
                        claimed_job.message_id,
                        claimed_job.part_id,
                    )
                except KeyError as exc:
                    raise ApiError("not_found", "Attachment was not found") from exc
                source = _retained_connect_message_source(
                    runtime,
                    claimed_job.message_id,
                )
                return _verified_mailbox_attachment_bytes(
                    runtime,
                    source,
                    claimed_job.part_id,
                    attachment.attachment_id,
                    source_provider_message_id=attachment.source_provider_message_id,
                )

            try:
                _run_claimed_generic_connect_job(
                    runtime,
                    capability,
                    claimed_job,
                    dispatch,
                    content,
                    wait_for_terminal=False,
                )
            except (ApiError, connect.ConnectError):
                return _connect_queue_item(runtime, head.job_id, "deferred_or_failed")
            current_linked_fires = runtime.store.automation_fires_linked_to_job(head.job_id)
            if any(fire.state == "entitlement_paused" for fire in current_linked_fires):
                current = runtime.store.connect_job(head.job_id)
                outcome = (
                    "completed"
                    if current is not None and current.status in {"completed", "failed"}
                    else "entitlement_paused"
                )
                return _connect_queue_item(runtime, head.job_id, outcome)
            return _connect_queue_item(runtime, head.job_id, "completed")
    except RuntimeError as exc:
        if str(exc) == busy_message:
            return _connect_queue_item(runtime, head.job_id, "lock_contended")
        raise


def pump_connect_runtime(runtime: Runtime, raw_limit: int) -> dict[str, object]:
    _dispatch_automation_fires(runtime, limit=raw_limit)
    expired = runtime.store.expire_waiting_connect_jobs()
    items = [_connect_queue_item(runtime, job_id, "expired") for job_id in expired[:raw_limit]]
    attempted: set[str] = set()
    while len(items) < raw_limit:
        heads = runtime.store.due_connect_lane_heads(limit=raw_limit - len(items))
        pending = [head for head in heads if head.job_id not in attempted]
        if not pending:
            break
        for head in pending:
            attempted.add(head.job_id)
            items.append(_pump_generic_connect_lane(runtime, head))
            if len(items) == raw_limit:
                break
    _settle_submitted_automation_fires(runtime, limit=raw_limit)
    observed_at = datetime.now(UTC)
    next_wakeup = _next_connect_queue_wakeup(runtime, items, observed_at)
    return {
        "items": items,
        "next_wake_unix_ms": (
            int(next_wakeup.timestamp() * 1000) if next_wakeup is not None else None
        ),
    }


def _connect_queue_pump(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"limit"})
    raw_limit = payload.get("limit", 25)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 25:
        raise ApiError("invalid_request", "limit must be an integer between 1 and 25")
    return pump_connect_runtime(_runtime(request), raw_limit)


def _tracked_invocation_job(
    job: ConnectJob,
    capability: connect.DiscoveredCapability,
    *,
    message_id: str,
    part_id: str,
    parameters: dict[str, str | int | bool],
) -> connect.PreparedCapabilityJob:
    if job.message_id != message_id or job.part_id != part_id:
        raise ApiError(
            "request_id_conflict",
            "The capability request identity belongs to another attachment.",
        )
    try:
        tracked = _tracked_generic_job(job, capability)
    except (RuntimeError, connect.ConnectError) as exc:
        raise ApiError(
            "request_id_conflict",
            "The capability request identity belongs to another invocation.",
        ) from exc
    if dict(tracked.parameters) != parameters:
        raise ApiError(
            "request_id_conflict",
            "The capability request identity belongs to different parameters.",
        )
    return tracked


def _reject_disallowed_effectful_join(
    runtime: Runtime,
    job: ConnectJob,
    *,
    request_id: str,
    capability: connect.DiscoveredCapability,
    join_effectful: bool,
) -> None:
    dispatch = runtime.store.connect_dispatch(job.job_id)
    if dispatch is None:
        raise RuntimeError("Connect v2 job is missing its durable dispatch authority")
    _require_persisted_capability_authority(runtime, job, dispatch, capability)
    if dispatch.required_manifest_features != capability.acknowledged_manifest_features:
        raise ApiError(
            "request_id_conflict", "The invocation belongs to different feature requirements."
        )
    if job.job_id == request_id:
        return
    if not join_effectful and (
        dispatch.capability_external_effects
        or dispatch.capability_confirmation_required
    ):
        raise ApiError(
            "effectful_job_active",
            "An effectful invocation is already active for this attachment.",
        )


def _validate_existing_invocation_identity(
    runtime: Runtime,
    job: ConnectJob,
    *,
    message_id: str,
    part_id: str,
    provider: dict[str, str],
    capability: dict[str, str],
    parameters: dict[str, object],
) -> None:
    if (
        job.protocol_version != connect.GENERIC_PROTOCOL_VERSION
        or job.message_id != message_id
        or job.part_id != part_id
        or job.provider_app_id != provider["app_id"]
        or job.provider_app_version != provider["version"]
        or job.provider_instance_id != provider["instance_id"]
        or job.capability_id != capability["id"]
        or job.capability_version != capability["version"]
    ):
        raise ApiError(
            "request_id_conflict",
            "The capability request identity belongs to another invocation.",
        )
    try:
        requested_parameters = Store.canonical_connect_parameters(parameters)
    except ValueError as exc:
        raise ApiError("invalid_request", "parameters contain unsupported values") from exc
    dispatch = runtime.store.connect_dispatch(job.job_id)
    if dispatch is None:
        raise RuntimeError("Connect job is missing frozen dispatch metadata")
    if dispatch.selection is not None:
        try:
            requested_parameters = connect.validate_capability_parameters(
                dispatch.selection, requested_parameters
            )
        except connect.ConnectError as exc:
            raise ApiError(
                "request_id_conflict", "The frozen invocation parameters differ."
            ) from exc
    if runtime.store.connect_job_parameters(job) != requested_parameters:
        raise ApiError(
            "request_id_conflict",
            "The capability request identity belongs to different parameters.",
        )


def _generic_attachment_content(
    runtime: Runtime,
    message_id: str,
    part_id: str,
    *,
    operation_deadline: float | None = None,
) -> bytes:
    try:
        current_attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    current_source = _retained_connect_message_source(runtime, message_id)
    if not _attachment_is_locally_fetchable(current_source.provider, current_attachment.byte_size):
        raise ApiError(
            "connect_source_unavailable",
            "The source attachment exceeds the local mailbox fetch limit.",
        )
    remaining_timeout = (
        (lambda: _remaining_automation_dispatch_seconds(operation_deadline))
        if operation_deadline is not None
        else None
    )
    return _verified_mailbox_attachment_bytes(
        runtime,
        current_source,
        part_id,
        current_attachment.attachment_id,
        remaining_timeout,
        source_provider_message_id=current_attachment.source_provider_message_id,
    )


def _prepare_or_create_generic_connect_job(
    runtime: Runtime,
    *,
    request_id: str,
    message_id: str,
    part_id: str,
    capability: connect.DiscoveredCapability,
    parameters: dict[str, str | int | bool],
    confirmed: bool,
    create_job: bool = True,
    artifact_id: str | None = None,
    join_completed: bool = False,
    join_effectful: bool = True,
    interactive_authorized: bool = False,
    candidate_check: Callable[[connect.PreparedCapabilityJob], None] | None = None,
    operation_deadline: float | None = None,
) -> tuple[
    connect.PreparedCapabilityJob,
    ConnectJob | None,
    bool,
    Callable[[], bytes],
]:
    try:
        attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    source = _retained_connect_message_source(runtime, message_id)
    if not _attachment_is_locally_fetchable(source.provider, attachment.byte_size):
        raise ApiError(
            "unsupported_attachment",
            "The attachment exceeds the local mailbox fetch limit.",
        )
    if not capability.accepts_artifact(
        attachment.media_type,
        _attachment_contract_size(source.provider, attachment.byte_size),
    ):
        raise ApiError(
            "unsupported_attachment",
            "The attachment is not accepted by the selected capability.",
        )
    if (capability.external_effects or capability.confirmation_required) and not confirmed:
        raise ApiError(
            "confirmation_required",
            "The selected capability requires explicit confirmation.",
        )
    _require_generic_connect_lane_lock(runtime, capability)

    def attachment_content() -> bytes:
        return _generic_attachment_content(
            runtime,
            message_id,
            part_id,
            operation_deadline=operation_deadline,
        )

    with runtime.store.source_locks((message_id,)):
        locked_source = _retained_connect_message_source(runtime, message_id)
        try:
            locked_attachment = runtime.store.attachment(message_id, part_id)
        except KeyError as exc:
            raise ApiError("connect_source_unavailable", "Attachment was not found") from exc
        if not _attachment_is_locally_fetchable(
            locked_source.provider, locked_attachment.byte_size
        ) or not capability.accepts_artifact(
            locked_attachment.media_type,
            _attachment_contract_size(
                locked_source.provider,
                locked_attachment.byte_size,
            ),
        ):
            raise ApiError(
                "connect_source_unavailable",
                "The source attachment changed before it could be queued.",
            )
        content = attachment_content()
        if not _attachment_download_matches(
            locked_source.provider,
            locked_attachment.byte_size,
            content,
        ) or not capability.accepts_artifact(locked_attachment.media_type, len(content)):
            raise ApiError(
                "connect_source_unavailable",
                "The source attachment changed before it could be queued.",
            )
        candidate = connect.prepare_capability_job(
            capability,
            content,
            locked_attachment.media_type,
            locked_attachment.filename,
            parameters=parameters,
            confirmed=confirmed,
            job_id=request_id,
            artifact_id=artifact_id,
        )
        if candidate_check is not None:
            candidate_check(candidate)
        if not create_job:
            return candidate, None, False, attachment_content
        lookup = {
            "message_id": message_id,
            "part_id": part_id,
            "capability_id": capability.capability_id,
            "capability_version": capability.capability_version,
            "protocol_version": connect.GENERIC_PROTOCOL_VERSION,
            "provider_app_id": capability.app_id,
            "provider_app_version": capability.app_version,
            "provider_instance_id": capability.instance_id,
            "request_json": candidate.request_json,
            "required_manifest_features": capability.acknowledged_manifest_features,
        }
        joined = runtime.store.active_connect_job(**lookup)
        if (
            joined is None
            and join_completed
            and not (capability.external_effects or capability.confirmation_required)
        ):
            joined = runtime.store.completed_connect_job(**lookup)
        if joined is not None:
            _tracked_invocation_job(
                joined,
                capability,
                message_id=message_id,
                part_id=part_id,
                parameters=parameters,
            )
            _reject_disallowed_effectful_join(
                runtime,
                joined,
                request_id=request_id,
                capability=capability,
                join_effectful=join_effectful,
            )
            if interactive_authorized:
                joined = runtime.store.authorize_connect_job_interactively(joined.job_id)
            return candidate, joined, True, attachment_content
        try:
            created = runtime.store.create_connect_job(
                job_id=candidate.job_id,
                message_id=message_id,
                part_id=part_id,
                protocol_version=connect.GENERIC_PROTOCOL_VERSION,
                capability_id=capability.capability_id,
                capability_version=capability.capability_version,
                provider_app_id=capability.app_id,
                provider_app_version=capability.app_version,
                provider_instance_id=capability.instance_id,
                input_artifact_id=candidate.artifact.artifact_id,
                input_media_type=candidate.artifact.media_type,
                input_byte_size=candidate.artifact.byte_size,
                input_sha256=candidate.artifact.sha256,
                input_display_name=candidate.display_name,
                source_app_id=connect.SOURCE_APP_ID,
                request_json=candidate.request_json,
                required_manifest_features=capability.acknowledged_manifest_features,
                selection=capability,
                capability_produces=capability.produces,
                capability_external_effects=capability.external_effects,
                capability_confirmation_required=capability.confirmation_required,
            )
        except KeyError as exc:
            raise ApiError(
                "connect_source_unavailable",
                "The source attachment is no longer available for handoff.",
            ) from exc
        except ConnectQueueFull as exc:
            raise ApiError(
                "connect_queue_full",
                "The selected provider already has the maximum number of queued jobs.",
            ) from exc
        except sqlite3.IntegrityError:
            exact = runtime.store.connect_job(request_id)
            if exact is None:
                raise
            _tracked_invocation_job(
                exact,
                capability,
                message_id=message_id,
                part_id=part_id,
                parameters=parameters,
            )
            _reject_disallowed_effectful_join(
                runtime,
                exact,
                request_id=request_id,
                capability=capability,
                join_effectful=join_effectful,
            )
            if interactive_authorized:
                exact = runtime.store.authorize_connect_job_interactively(exact.job_id)
            return candidate, exact, True, attachment_content
        collision = created.job_id != candidate.job_id
        if collision:
            _tracked_invocation_job(
                created,
                capability,
                message_id=message_id,
                part_id=part_id,
                parameters=parameters,
            )
            _reject_disallowed_effectful_join(
                runtime,
                created,
                request_id=request_id,
                capability=capability,
                join_effectful=join_effectful,
            )
        if interactive_authorized:
            created = runtime.store.authorize_connect_job_interactively(created.job_id)
        return candidate, created, collision, attachment_content


def _automation_prepared_identity(
    fire_id: str,
    definition: RuleDefinition,
    capability: connect.DiscoveredCapability,
    candidate: connect.PreparedCapabilityJob,
) -> dict[str, object]:
    return {
        "fire_id": fire_id,
        "provider": {
            "app_id": capability.app_id,
            "version": capability.app_version,
            "instance_id": capability.instance_id,
        },
        "capability": {
            "id": capability.capability_id,
            "version": capability.capability_version,
        },
        "parameters": dict(candidate.parameters),
        "input": {
            "artifact_id": candidate.artifact.artifact_id,
            "media_type": candidate.artifact.media_type,
            "byte_size": candidate.artifact.byte_size,
            "sha256": candidate.artifact.sha256,
            "display_name": candidate.display_name,
        },
        "effects": {
            "external": capability.external_effects,
            "confirmation_required": capability.confirmation_required,
            "confirm_each": definition.confirm_each,
        },
        "request_sha256": hashlib.sha256(candidate.request_json).hexdigest(),
    }


def _automation_identity_sha256(identity: dict[str, object]) -> str:
    encoded = json.dumps(
        identity,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _automation_artifact_id(dispatch_request_id: str) -> str:
    digest = bytearray(
        hashlib.sha256(b"automation-artifact-v1\0" + dispatch_request_id.encode("ascii")).digest()[
            :16
        ]
    )
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def _settle_submitted_automation_fires(runtime: Runtime, *, limit: int) -> None:
    for fire in runtime.store.automation_fires_in_states(
        ("submitted", "entitlement_paused"), limit=limit
    ):
        current_fire = runtime.store.automation_fire(fire.fire_id)
        if current_fire is None or current_fire.state not in {
            "submitted",
            "entitlement_paused",
        }:
            continue
        fire = current_fire
        if fire.job_id is None:
            if fire.state == "entitlement_paused":
                runtime.store.touch_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                )
                continue
            raise RuntimeError("Submitted automation fire is missing its Connect job")
        job = runtime.store.connect_job(fire.job_id)
        if job is None:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="source_unavailable",
                reason="job_removed",
            )
            continue
        retry_kind = runtime.store.automation_fire_retry_kind(fire.fire_id)
        if retry_kind is not None and fire.current_attempt_no >= AUTOMATION_FIRE_MAX_ATTEMPTS:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="manual_review",
                reason="second_" + retry_kind,
            )
            continue
        if (
            not runtime.store.connect_job_requires_automation_entitlement(fire.job_id)
            and not _automation_entitlement_active()
        ):
            if fire.state == "submitted":
                runtime.store.transition_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                    next_state="entitlement_paused",
                    reason="entitlement_inactive",
                )
            else:
                runtime.store.touch_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                )
            continue
        if job.status == "completed":
            if job.capability_id == CERTIFICATE_CAPABILITY_ID:
                runtime.store.reconcile_certificate_completed_join(job_id=job.job_id)
                continue
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="completed",
                reason="connect_completed",
            )
            continue
        if job.status != "failed":
            runtime.store.touch_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
            )
            continue
        if retry_kind is not None:
            if fire.state == "submitted" and not _automation_entitlement_active():
                runtime.store.transition_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                    next_state="entitlement_paused",
                    reason="entitlement_inactive",
                )
                continue
            if fire.state == "entitlement_paused":
                runtime.store.touch_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                )
                continue
            runtime.store.retry_automation_fire_after_failure(
                fire_id=fire.fire_id,
                expected_version=fire.state_version,
            )
            continue
        runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="failed",
            reason=(job.error_code or "connect_failed")[:128],
        )


class _AutomationDispatchBudgetExhausted(RuntimeError):
    pass


def _remaining_automation_dispatch_seconds(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _AutomationDispatchBudgetExhausted
    return remaining


def _dispatch_automation_fire(
    runtime: Runtime,
    fire_id: str,
    *,
    operation_deadline: float | None = None,
) -> None:
    fire = runtime.store.automation_fire(fire_id)
    if fire is None or fire.state not in {"pending_dispatch", "entitlement_paused"}:
        return
    if fire.source_kind == "message_body":
        return
    authorized = _automation_entitlement_active()
    definition = runtime.store.automation_fire_definition(fire)
    action = definition.action
    provider_ref = {
        "app_id": action.provider.app_id,
        "version": action.provider.version,
        "instance_id": action.provider.instance_id,
    }
    capability_ref = {
        "id": action.capability.id,
        "version": action.capability.version,
    }
    requested_parameters: dict[str, object] = dict(action.parameters)
    selection = runtime.store.automation_rule_selection(fire.rule_id, fire.rule_version)
    if selection is not None:
        requested_parameters = connect.validate_capability_parameters(
            selection, requested_parameters
        )
    attempt_rows = runtime.store.automation_fire_attempts(fire.fire_id)
    attempts = [
        attempt for attempt in attempt_rows if attempt.attempt_no == fire.current_attempt_no
    ]
    if len(attempts) != 1:
        raise RuntimeError("Automation fire has no unique current attempt")
    attempt = attempts[0]
    exact = runtime.store.connect_job(attempt.dispatch_request_id)
    if exact is not None and fire.job_id is None:
        _validate_existing_invocation_identity(
            runtime,
            exact,
            message_id=fire.message_id,
            part_id=fire.part_id,
            provider=provider_ref,
            capability=capability_ref,
            parameters=requested_parameters,
        )
        exact_dispatch = runtime.store.connect_dispatch(exact.job_id)
        if exact_dispatch is None:
            raise RuntimeError("Recovered automation attempt is missing dispatch authority")
        if not exact_dispatch.capability_authority_known:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="manual_review",
                reason="capability_authority_unknown",
            )
            return
        if (
            definition.confirm_each
            or exact_dispatch.capability_external_effects
            or exact_dispatch.capability_confirmation_required
        ) and not runtime.store.automation_confirmation_matches(fire):
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="manual_review",
                reason="confirmation_receipt_missing",
            )
            return
        recovered = runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="submitted",
            reason="job_recovered",
            job_id=exact.job_id,
        )
        if not authorized:
            runtime.store.transition_automation_fire(
                fire_id=recovered.fire_id,
                expected_state=recovered.state,
                expected_version=recovered.state_version,
                next_state="entitlement_paused",
                reason="entitlement_inactive",
            )
        return
    if fire.state == "entitlement_paused":
        if not authorized:
            return
        if fire.job_id is not None:
            runtime.store.resume_automation_fire_job(
                fire_id=fire.fire_id,
                expected_version=fire.state_version,
            )
            return
        fire = runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="pending_dispatch",
            reason=None,
        )
    elif not authorized:
        runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="entitlement_paused",
            reason="entitlement_inactive",
        )
        return
    if runtime.store.automation_pending_seconds(fire) >= int(
        AUTOMATION_FIRE_PENDING_WINDOW.total_seconds()
    ):
        runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="manual_review",
            reason="dispatch_stalled",
        )
        return
    try:
        connect.require_connect_entitlement()
        if not _automation_entitlement_active():
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="entitlement_paused",
                reason="entitlement_inactive",
            )
            return
        discovery_remaining_timeout = None
        if operation_deadline is not None:
            def current_discovery_timeout() -> float:
                remaining = _remaining_automation_dispatch_seconds(operation_deadline)
                assert remaining is not None
                return remaining

            discovery_remaining_timeout = current_discovery_timeout
        capability, parameters = _discover_selected_generic_capability(
            provider_ref,
            capability_ref,
            requested_parameters,
            remaining_timeout=discovery_remaining_timeout,
        )
        if (selection is None and any(item.has_fixed_value for item in capability.parameters)) or (
            selection is not None
            and not set(selection.acknowledged_manifest_features).issubset(
                capability.acknowledged_manifest_features
            )
        ):
            raise ApiError("rule_selection_changed", "Re-confirm the rule's capability selection.")
        if selection is not None:
            if parameters != requested_parameters:
                raise ApiError("rule_selection_changed", "Re-confirm the rule's fixed parameters.")
            capability = replace(
                capability, acknowledged_manifest_features=selection.acknowledged_manifest_features
            )
        confirmation_needed = (
            definition.confirm_each
            or capability.external_effects
            or capability.confirmation_required
        )
        candidate_check = None
        confirmed = False
        if confirmation_needed and not fire.confirmed:
            candidate, _job, _collision, _content = _prepare_or_create_generic_connect_job(
                runtime,
                request_id=attempt.dispatch_request_id,
                message_id=fire.message_id,
                part_id=fire.part_id,
                capability=capability,
                parameters=parameters,
                confirmed=True,
                create_job=False,
                artifact_id=_automation_artifact_id(attempt.dispatch_request_id),
                operation_deadline=operation_deadline,
            )
            prepared_identity = _automation_prepared_identity(
                fire.fire_id, definition, capability, candidate
            )
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="awaiting_confirmation",
                reason="confirmation_required",
                prepared_identity=prepared_identity,
            )
            return
        if fire.confirmed:
            if not runtime.store.automation_confirmation_matches(fire):
                runtime.store.transition_automation_fire(
                    fire_id=fire.fire_id,
                    expected_state=fire.state,
                    expected_version=fire.state_version,
                    next_state="manual_review",
                    reason="confirmation_receipt_missing",
                )
                return
            expected_identity = fire.prepared_identity_sha256

            def check_candidate(candidate: connect.PreparedCapabilityJob) -> None:
                identity = _automation_prepared_identity(
                    fire.fire_id, definition, capability, candidate
                )
                if _automation_identity_sha256(identity) != expected_identity:
                    raise ApiError(
                        "automation_confirmation_stale",
                        "The prepared automation invocation changed after confirmation.",
                    )

            candidate_check = check_candidate
            confirmed = True
        identity_check = candidate_check

        def check_admission_authority(candidate: connect.PreparedCapabilityJob) -> None:
            if identity_check is not None:
                identity_check(candidate)
            connect.require_connect_entitlement()
            if not _automation_entitlement_active():
                raise connect.ConnectError(
                    "ENTITLEMENT_REQUIRED",
                    "Automation provider submission requires active entitlements.",
                )

        _candidate, created, _collision, _content = _prepare_or_create_generic_connect_job(
            runtime,
            request_id=attempt.dispatch_request_id,
            message_id=fire.message_id,
            part_id=fire.part_id,
            capability=capability,
            parameters=parameters,
            confirmed=confirmed,
            artifact_id=_automation_artifact_id(attempt.dispatch_request_id),
            join_completed=True,
            join_effectful=False,
            candidate_check=check_admission_authority,
            operation_deadline=operation_deadline,
        )
        if created is None:
            raise RuntimeError("Automation admission did not create or join a Connect job")
        runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="submitted",
            reason="connect_admitted",
            job_id=created.job_id,
        )
    except ApiError as exc:
        if exc.code in {"not_found", "connect_source_unavailable"}:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="source_unavailable",
                reason="source_unavailable",
            )
        elif exc.code in {
            "capability_unavailable",
            "unsupported_attachment",
            "automation_confirmation_stale",
            "effectful_job_active",
            "capability_authority_changed",
            "capability_authority_unknown",
            "rule_selection_changed",
            "invalid_request",
        }:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="manual_review",
                reason=exc.code[:128],
            )
    except connect.ConnectError as exc:
        if exc.code in {"CONNECT_ENTITLEMENT_REQUIRED", "ENTITLEMENT_REQUIRED"}:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="entitlement_paused",
                reason="entitlement_inactive",
            )
        elif not exc.retryable:
            runtime.store.transition_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
                next_state="manual_review",
                reason=exc.code.lower()[:128],
            )
    except (MailboxMessageInvalid, MailboxMessageUnavailable):
        runtime.store.transition_automation_fire(
            fire_id=fire.fire_id,
            expected_state=fire.state,
            expected_version=fire.state_version,
            next_state="source_unavailable",
            reason="source_unavailable",
        )
    except (MailboxAccountUnavailable, MailboxError, OperationLockBusy):
        return


def _dispatch_reserved_lead(
    runtime: Runtime,
    fire: AutomationFire,
    adapter: LeadCaptureAdapter,
    deadline: float,
) -> None:
    queued = runtime.store.lead_capture_intent(fire.fire_id)
    if queued is None:
        return
    intent, started = queued

    def remaining() -> float:
        value = _remaining_automation_dispatch_seconds(deadline)
        assert value is not None
        return value

    def require_selected_sender() -> None:
        selection = config_admission_snapshot(runtime.config.path).config
        if intent.rule.sender not in selection.allowlist:
            raise LeadCaptureUnavailable("lead sender is no longer selected")

    try:
        if started:
            # An active capture holds this same lock through submission. Only
            # reconcile after it exits, then re-read the fire under the lock.
            with runtime.store.source_locks(
                (fire.message_id,), busy_message="Lead source is changing"
            ):
                recovery = runtime.store.lead_recovery(fire)
                if recovery is None:
                    return
                outcome = recovery.reconcile(adapter, remaining)
                if outcome == "capture_lost":
                    runtime.store.transition_automation_fire(
                        fire_id=fire.fire_id,
                        expected_state="pending_dispatch",
                        expected_version=fire.state_version,
                        next_state="source_unavailable",
                        reason="capture_lost",
                    )
                elif outcome is not None:
                    runtime.store.complete_lead_delivery(fire.fire_id, outcome)
            return

        require_selected_sender()
        runtime.store.require_lead_capture_source(fire, intent)
        reservation = adapter.prepare(intent, remaining)
        if (
            reservation.intent != intent
            or type(reservation.fence_generation) is not int
            or not 1 <= reservation.fence_generation <= 2147483647
            or reservation.expires_at.utcoffset() is None
        ):
            raise LeadCaptureUnavailable("lead prepare response does not bind the current intent")

        def remaining_reserved() -> float:
            until_expiry = (reservation.expires_at - datetime.now(UTC)).total_seconds()
            if until_expiry <= 0:
                raise LeadCaptureUnavailable("lead capture reservation expired")
            return min(remaining(), until_expiry)

        def capture_start_time() -> datetime:
            # The claim calls this after it acquires the queue write transaction.
            require_selected_sender()
            remaining_reserved()
            return datetime.now(UTC)

        with runtime.store.source_locks((fire.message_id,), busy_message="Lead source is changing"):
            remaining_reserved()
            if adapter.observe(reservation, remaining_reserved) != reservation:
                raise LeadCaptureUnavailable("lead capture reservation or fence changed")
            runtime.store.begin_lead_capture(
                fire, reservation, current_time=capture_start_time
            )
            remaining_reserved()
            receipt = adapter.capture(intent, remaining_reserved)
            if receipt is not None:
                runtime.store.complete_lead_delivery(fire.fire_id, receipt)
    except (ConfigAdmissionUnavailableError, LeadCaptureUnavailable, OperationLockBusy):
        return


def _dispatch_automation_fires(
    runtime: Runtime, *, limit: int, lead_capture: LeadCaptureAdapter | None = None
) -> None:
    deadline = time.monotonic() + AUTOMATION_DISPATCH_PHASE_SECONDS
    fires = runtime.store.automation_fires_in_states(
        ("pending_dispatch", "entitlement_paused"),
        limit=limit,
        include_lead_body=lead_capture is not None,
    )
    for fire in fires:
        if time.monotonic() >= deadline:
            break
        budget_exhausted = False
        try:
            if lead_capture is not None and fire.source_kind == "message_body":
                _dispatch_reserved_lead(runtime, fire, lead_capture, deadline)
            else:
                _dispatch_automation_fire(
                    runtime,
                    fire.fire_id,
                    operation_deadline=deadline,
                )
        except _AutomationDispatchBudgetExhausted:
            budget_exhausted = True
        except RuntimeError as exc:
            if "expected-state race" not in str(exc):
                raise
        current = runtime.store.automation_fire(fire.fire_id)
        if (
            current is not None
            and current.state == fire.state
            and current.state_version == fire.state_version
        ):
            runtime.store.touch_automation_fire(
                fire_id=fire.fire_id,
                expected_state=fire.state,
                expected_version=fire.state_version,
            )
        if budget_exhausted:
            break


def _connect_attachment_invoke(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {
            "request_id",
            "message_id",
            "part_id",
            "provider",
            "capability",
            "parameters",
            "confirmed",
        },
    )
    request_id = connect.validate_job_id(payload.get("request_id"))
    message_id, part_id = _connect_attachment_ids(payload)
    runtime = _runtime(request)
    try:
        attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    source = _retained_connect_message_source(runtime, message_id)
    provider_ref, capability_ref, requested_parameters, confirmed = _generic_invocation_selection(
        payload
    )
    existing = runtime.store.connect_job(request_id)
    if existing is not None:
        _validate_existing_invocation_identity(
            runtime,
            existing,
            message_id=message_id,
            part_id=part_id,
            provider=provider_ref,
            capability=capability_ref,
            parameters=requested_parameters,
        )
        if existing.status == "completed":
            return _generic_connect_result(runtime, existing)
        if existing.status == "failed":
            raise _stored_connect_failure(existing)

    if existing is None and not _attachment_is_locally_fetchable(
        source.provider, attachment.byte_size
    ):
        raise ApiError(
            "unsupported_attachment",
            "The attachment exceeds the local mailbox fetch limit.",
        )

    connect.require_connect_entitlement()

    if existing is not None:
        dispatch = runtime.store.connect_dispatch(existing.job_id)
        if dispatch is None:
            raise RuntimeError("Connect job is missing frozen dispatch metadata")
        capability, diagnostic = _discover_persisted_generic_capability(
            existing,
            dispatch,
            require_entitlement=False,
        )
        if capability is None:
            return _generic_connect_active_result(runtime, existing)
        existing = runtime.store.authorize_connect_job_interactively(existing.job_id)
        return _resume_generic_connect_job(
            runtime,
            capability,
            existing,
            lambda: _generic_attachment_content(runtime, message_id, part_id),
            reconcile_first=True,
        )

    capability, parameters = _discover_selected_generic_capability(
        provider_ref,
        capability_ref,
        requested_parameters,
    )

    candidate, created, collision, attachment_content = _prepare_or_create_generic_connect_job(
        runtime,
        request_id=request_id,
        message_id=message_id,
        part_id=part_id,
        capability=capability,
        parameters=parameters,
        confirmed=confirmed,
        interactive_authorized=True,
    )
    assert created is not None
    if created.status == "completed":
        return _generic_connect_result(runtime, created)
    if created.status == "failed":
        raise _stored_connect_failure(created)
    if collision or created.job_id != candidate.job_id:
        _tracked_invocation_job(
            created,
            capability,
            message_id=message_id,
            part_id=part_id,
            parameters=parameters,
        )
        return _resume_generic_connect_job(
            runtime,
            capability,
            created,
            attachment_content,
            reconcile_first=True,
        )
    return _resume_generic_connect_job(
        runtime,
        capability,
        created,
        attachment_content,
    )


def _connect_attachment_summarize(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_id", "part_id"})
    message_id = payload.get("message_id")
    part_id = payload.get("part_id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    if not isinstance(part_id, str):
        raise ApiError("invalid_request", "part_id must be a string")

    runtime = _runtime(request)
    try:
        attachment = runtime.store.attachment(message_id, part_id)
    except KeyError as exc:
        raise ApiError("not_found", "Attachment was not found") from exc
    source = _configured_message_source(runtime, message_id)
    if not connect.capability_matches_attachment(
        attachment.media_type,
        _attachment_contract_size(source.provider, attachment.byte_size),
    ):
        raise ApiError("unsupported_attachment", "This attachment is not a supported PDF")

    completed = runtime.store.completed_connect_job(
        message_id=message_id,
        part_id=part_id,
        capability_id=connect.CAPABILITY_ID,
        capability_version=connect.CAPABILITY_VERSION,
    )
    if completed is not None:
        return _connect_result(completed)

    if not _attachment_is_locally_fetchable(source.provider, attachment.byte_size):
        raise ApiError("unsupported_attachment", "This attachment is not a supported PDF")

    connect.require_connect_entitlement()

    active = runtime.store.active_connect_job(
        message_id=message_id,
        part_id=part_id,
        capability_id=connect.CAPABILITY_ID,
        capability_version=connect.CAPABILITY_VERSION,
    )
    discovery = (
        connect.discover_summary_capability(provider_instance_id=active.provider_instance_id)
        if active is not None
        else connect.discover_summary_capability()
    )
    provider = discovery.provider
    if provider is None:
        if active is not None:
            raise ApiError(
                "provider_unavailable",
                "The provider for the active local capability job is unavailable.",
            )
        code = discovery.diagnostic_code or "provider_unavailable"
        message = (
            "More than one compatible local capability provider is available."
            if code == "ambiguous_provider"
            else "No compatible local document summary capability is available."
        )
        raise ApiError(code, message)
    resubmit_expected_state: str | None = None
    if active is not None:
        if (
            active.provider_app_id != provider.app_id
            or active.provider_instance_id != provider.instance_id
        ):
            raise ApiError(
                "provider_unavailable",
                "The provider for the active local capability job is unavailable.",
            )
        tracked = _tracked_job(active, attachment.filename)
        reconciled = _query_connect_job(runtime, provider, tracked)
        if reconciled is not None:
            return reconciled
        refreshed = runtime.store.connect_job(active.job_id)
        if refreshed is None:
            raise RuntimeError("Connect job disappeared during reconciliation")
        if refreshed.status == "completed":
            return _connect_result(refreshed)
        if refreshed.status == "failed":
            raise ApiError(
                (refreshed.error_code or "connect_job_failed").lower(),
                refreshed.error_message or "The local capability job failed.",
            )
        if (
            refreshed.provider_app_id != provider.app_id
            or refreshed.provider_instance_id != provider.instance_id
        ):
            raise ApiError(
                "provider_unavailable",
                "The provider for the active local capability job is unavailable.",
            )
        resubmit_expected_state = refreshed.status
        job = _tracked_job(refreshed, attachment.filename)
    else:
        job = None

    with runtime.store.source_locks((message_id,)):
        if not runtime.store.source_start(message_id, eligibility=removal.CONTENT):
            raise ApiError(
                "connect_source_unavailable",
                "The source attachment is no longer available for handoff.",
            )
        if source.provider != IMAP_PROVIDER and attachment.byte_size > provider.max_input_bytes:
            raise ApiError("input_too_large", "The PDF exceeds the provider's input limit")
        content = _verified_mailbox_attachment_bytes(
            runtime,
            source,
            part_id,
            attachment.attachment_id,
            source_provider_message_id=attachment.source_provider_message_id,
        )
        if not _attachment_download_matches(source.provider, attachment.byte_size, content):
            raise MailboxError("Mailbox attachment size did not match stored metadata")
        if len(content) > provider.max_input_bytes:
            raise ApiError("input_too_large", "The PDF exceeds the provider's input limit")
        if job is None:
            job = connect.prepare_summary_job(content, attachment.filename)
            try:
                runtime.store.create_connect_job(
                    job_id=job.job_id,
                    message_id=message_id,
                    part_id=part_id,
                    capability_id=connect.CAPABILITY_ID,
                    capability_version=connect.CAPABILITY_VERSION,
                    provider_app_id=provider.app_id,
                    provider_instance_id=provider.instance_id,
                    input_artifact_id=job.artifact.artifact_id,
                    input_media_type=job.artifact.media_type,
                    input_byte_size=job.artifact.byte_size,
                    input_sha256=job.artifact.sha256,
                )
            except KeyError as exc:
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment is no longer available for handoff.",
                ) from exc
            except sqlite3.IntegrityError as exc:
                concurrent = runtime.store.active_connect_job(
                    message_id=message_id,
                    part_id=part_id,
                    capability_id=connect.CAPABILITY_ID,
                    capability_version=connect.CAPABILITY_VERSION,
                )
                if concurrent is not None:
                    raise ApiError(
                        "connect_job_in_progress",
                        "A summary job is already in progress for this attachment.",
                    ) from exc
                raise
        elif resubmit_expected_state is not None:
            try:
                runtime.store.reset_connect_job_for_resubmission(
                    job_id=job.job_id,
                    expected_state=resubmit_expected_state,
                    provider_app_id=provider.app_id,
                    provider_instance_id=provider.instance_id,
                )
            except KeyError as exc:
                raise ApiError(
                    "connect_source_unavailable",
                    "The source attachment is no longer available for handoff.",
                ) from exc
            except RuntimeError as exc:
                concurrent = runtime.store.connect_job(job.job_id)
                if concurrent is not None and concurrent.status == "completed":
                    return _connect_result(concurrent)
                raise ApiError(
                    "connect_job_in_progress",
                    "The local capability job changed while it was being reconciled.",
                ) from exc
        return _run_connect_job(runtime, provider, job, content)


def _watchlist(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    config = load_config(_config_path(request))
    return {
        "items": [
            _sender_data(sender, admission_active=sender.email in config.allowlist)
            for sender in sorted(config.senders, key=lambda item: item.email)
        ]
    }


def _sender_data(sender: Sender, *, admission_active: bool) -> dict[str, str | bool | None]:
    return {
        "email": sender.email,
        "name": sender.name,
        "admission_active": admission_active,
    }


def _with_watchlist_mutation(
    request: dict[str, object],
    operation: Callable[[Runtime], dict[str, object]],
) -> dict[str, object]:
    config = load_config(_config_path(request))
    lock_path = _production_check_lock_path(config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Watchlist changes require native operation locking",
        )
    try:
        with removal.operation_scope(
            config.database_file, busy_message="Another mailbox operation is already running",
        ) as owner:
            return operation(_runtime_with_operation(request, owner))
    except OperationLockBusy as exc:
        raise ApiError("mailbox_busy", str(exc), retryable=True) from exc


def _watchlist_add(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"email", "name"})
    email = payload.get("email")
    name = payload.get("name")
    if not isinstance(email, str) or not email.strip():
        raise ApiError("invalid_request", "email must be a non-empty string")
    if name is not None and not isinstance(name, str):
        raise ApiError("invalid_request", "name must be a string or null")
    def add(runtime: Runtime) -> dict[str, object]:
        try:
            sender = add_sender(_config_path(request), email, name)
        except ConfigAdmissionStaleError as exc:
            raise ApiError("conflict", "Configuration changed during update") from exc
        except InvalidSenderError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
        except DuplicateSenderError as exc:
            raise ApiError("conflict", str(exc)) from exc
        return {"item": _sender_data(sender, admission_active=True)}

    return _with_watchlist_mutation(request, add)


def _watchlist_remove(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"email"})
    email = payload.get("email")
    if not isinstance(email, str) or not email.strip():
        raise ApiError("invalid_request", "email must be a non-empty string")

    def remove(runtime: Runtime) -> dict[str, object]:
        config = load_config(_config_path(request))
        try:
            address = normalize_validated_address(email)
        except ValueError:
            address = None  # remove_sender reports the invalid address below
        owner = runtime.store.vendor_for_address(address) if address else None
        if owner is not None:
            raise ApiError(
                "conflict",
                f"{email.strip()} belongs to vendor {owner['display_name']}; "
                "remove it from the vendor first",
            )
        try:
            sender = remove_sender(_config_path(request), email)
        except ConfigAdmissionStaleError as exc:
            raise ApiError("conflict", "Configuration changed during update") from exc
        except InvalidSenderError as exc:
            raise ApiError("invalid_request", str(exc)) from exc
        except SenderNotFoundError as exc:
            raise ApiError("not_found", str(exc)) from exc
        return {
            "item": _sender_data(
                sender,
                admission_active=sender.email in config.allowlist,
            )
        }

    return _with_watchlist_mutation(request, remove)


MAX_VENDOR_NAME_BYTES = 200


def _vendor_name(payload: dict[str, object]) -> str:
    value = payload.get("display_name")
    if not isinstance(value, str) or not value.strip():
        raise ApiError("invalid_request", "display_name must be a non-empty string")
    name = value.strip()
    if not within_utf8_bytes(name, MAX_VENDOR_NAME_BYTES):
        raise ApiError("invalid_request", "display_name must be at most 200 UTF-8 bytes")
    if not printable_display_name(name):
        raise ApiError(
            "invalid_request", "display_name must not contain line breaks or invisible characters"
        )
    return name


def _vendor_id(payload: dict[str, object]) -> str:
    value = payload.get("vendor_id")
    try:
        parsed = uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.version != 4 or str(parsed) != value:
        raise ApiError("invalid_request", "vendor_id must be a canonical UUIDv4 string")
    return value


def _vendor_address(payload: dict[str, object]) -> str:
    value = payload.get("address")
    if not isinstance(value, str) or not value.strip():
        raise ApiError("invalid_request", "address must be a non-empty string")
    try:
        exact_sender_selector_id(value)
        return normalize_validated_address(value)
    except ValueError as exc:
        raise ApiError("invalid_request", str(exc)) from exc


def _optional_flag(payload: dict[str, object], key: str) -> bool:
    value = payload.get(key, False)
    if not isinstance(value, bool):
        raise ApiError("invalid_request", f"{key} must be true or false")
    return value


def _vendor_or_not_found(store: Store, vendor_id: str) -> dict[str, object]:
    try:
        return store.vendor(vendor_id)
    except KeyError as exc:
        raise ApiError("not_found", "Vendor was not found") from exc


def _vendor_data(store: Store, config: Config, vendor_id: str) -> dict[str, object]:
    return _vendor_item(_vendor_or_not_found(store, vendor_id), config)


def _vendor_item(vendor: dict[str, object], config: Config) -> dict[str, object]:
    addresses = vendor["addresses"]
    assert isinstance(addresses, list)
    return {
        "vendor_id": vendor["vendor_id"],
        "display_name": vendor["display_name"],
        "addresses": [
            {"address": address, "watched": address in config.allowlist}
            for address in addresses
        ],
    }


def _thread_ref(value: object) -> thread_reads.ThreadRef:
    if not isinstance(value, dict) or set(value) != {
        "provider", "account_id", "mailbox_identity_key", "thread_key",
    }:
        raise ApiError("invalid_request", "thread_ref requires exactly the complete scope")
    try:
        provider, account_id = _mail_account_key(value)
        identity = value["mailbox_identity_key"]
        if identity is not None:
            identity = _require_mailbox_identity_key(identity)
        key = value["thread_key"]
        if not isinstance(key, str) or not key or len(key.encode("utf-8")) > MAX_THREAD_KEY_BYTES:
            raise ValueError("thread_key must be nonempty text of at most 512 UTF-8 bytes")
    except (ValueError, ApiError) as error:
        raise ApiError("invalid_request", str(error)) from error
    return thread_reads.ThreadRef(provider, account_id, identity, key)


def _inbox_message_ref(value: object) -> thread_reads.InboxMessageRef:
    if not isinstance(value, dict) or set(value) != {
        "provider", "account_id", "mailbox_identity_key", "message_id",
    }:
        raise ApiError("invalid_request", "message_ref requires exactly the complete scope")
    try:
        provider, account_id = _mail_account_key(value)
        identity = value["mailbox_identity_key"]
        if identity is not None:
            identity = _require_mailbox_identity_key(identity)
    except (ValueError, ApiError) as error:
        raise ApiError("invalid_request", str(error)) from error
    message = value["message_id"]
    if not isinstance(message, str) or not message:
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    return thread_reads.InboxMessageRef(provider, account_id, identity, message)


def _threads_resolve(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"message_ref", "vendor_id", "limit", "cursor"})
    ref = _inbox_message_ref(payload.get("message_ref"))
    vendor = _vendor_id(payload) if "vendor_id" in payload else None
    if vendor is not None and {"limit", "cursor"} & payload.keys():
        raise ApiError("invalid_request", "Explicit vendor choice does not accept paging fields")
    limit = _bounded_limit(payload, default=25, maximum=100)
    store = Store(load_config(_config_path(request)).database_file)
    try:
        return thread_reads.resolve_inbox(
            store, ref, vendor_id=vendor, limit=limit, cursor=payload.get("cursor"),
        )
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error


def _thread_read_selector(payload: dict[str, object]) -> tuple[
    str | thread_reads.InboxThreadSelector,
    thread_reads.ThreadRef,
    thread_reads.InboxMessageRef | None,
]:
    if "inbox_thread" in payload:
        value = payload["inbox_thread"]
        if {"vendor_id", "thread_ref", "inbox_message"} & payload.keys():
            raise ApiError("invalid_request", "Thread selectors cannot be mixed")
        if not isinstance(value, dict) or set(value) != {"thread_ref", "message_ref"}:
            raise ApiError(
                "invalid_request", "inbox_thread requires a thread and message reference",
            )
        return (
            thread_reads.InboxThreadSelector(_inbox_message_ref(value["message_ref"])),
            _thread_ref(value["thread_ref"]),
            None,
        )
    return (
        _vendor_id(payload),
        _thread_ref(payload.get("thread_ref")),
        _inbox_message_ref(payload["inbox_message"]) if "inbox_message" in payload else None,
    )


def _threads_messages(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {
        "vendor_id", "thread_ref", "inbox_message", "inbox_thread", "limit", "cursor",
        "include_inbox_actions",
    })
    vendor, ref, origin = _thread_read_selector(payload)
    limit = _bounded_limit(payload, default=25, maximum=100)
    include_inbox_actions = False
    if "include_inbox_actions" in payload:
        try:
            include_inbox_actions = TypeAdapter(StrictBool).validate_python(
                payload["include_inbox_actions"]
            )
        except ValidationError as error:
            raise ApiError(
                "invalid_request", "include_inbox_actions must be true or false"
            ) from error
    store = Store(load_config(_config_path(request)).database_file)
    try:
        page = thread_reads.list_messages(
            store, vendor, ref, inbox_message=origin, limit=limit, cursor=payload.get("cursor"),
            include_inbox_actions=include_inbox_actions,
        )
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error
    if include_inbox_actions:
        records = [record for item in page["items"] if (record := item["inbox_action"]) is not None]
        if records:
            _hide_locked_automation_previews(records)
    return page


def _threads_body(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {
        "vendor_id", "thread_ref", "inbox_message", "inbox_thread", "message_id",
    })
    vendor, ref, origin = _thread_read_selector(payload)
    message = payload.get("message_id")
    if not isinstance(message, str) or not message.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    store = Store(load_config(_config_path(request)).database_file)
    try:
        return thread_reads.read_body(store, vendor, ref, message, inbox_message=origin)
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error


def _threads_copies(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {
        "vendor_id", "thread_ref", "inbox_message", "inbox_thread",
        "message_id", "copy_ref", "limit", "cursor",
    })
    vendor, ref, origin = _thread_read_selector(payload)
    message = payload.get("message_id")
    if not isinstance(message, str) or not message.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    copy = payload.get("copy_ref")
    if copy is not None and (not isinstance(copy, str) or not copy.strip()):
        raise ApiError("invalid_request", "copy_ref must be a non-empty string")
    limit = _bounded_limit(payload, default=25, maximum=100)
    store = Store(load_config(_config_path(request)).database_file)
    try:
        return thread_reads.list_copies(
            store, vendor, ref, message, inbox_message=origin, copy_ref=copy,
            limit=limit, cursor=payload.get("cursor"),
        )
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error


def _threads_list(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"vendor_id", "provider", "account_id", "limit", "cursor"})
    vendor_id = _vendor_id(payload)
    provider, account_id = None, None
    if payload.get("provider") is not None or payload.get("account_id") is not None:
        try:
            provider, account_id = _mail_account_key(payload)
        except ApiError as error:
            raise ApiError("invalid_request", str(error)) from error
    limit = _bounded_limit(payload, default=25, maximum=100)
    # The ordinary runtime initializes storage and constructs a model. Neither
    # belongs to M3's read class; use only the validated config's retained path.
    store = Store(load_config(_config_path(request)).database_file)
    try:
        return thread_reads.list_threads(
            store, vendor_id, provider=provider, account_id=account_id,
            limit=limit, cursor=payload.get("cursor"),
        )
    except thread_reads.ThreadReadError as error:
        raise ApiError(error.code, str(error)) from error


def _vendors_list(request: dict[str, object]) -> dict[str, object]:
    """Read class (contract D-ops): never gated."""
    _payload(request, set())
    runtime = _runtime(request)
    config = load_config(_config_path(request))
    return {"items": [_vendor_item(vendor, config) for vendor in runtime.store.list_vendors()]}


def _vendors_create(request: dict[str, object]) -> dict[str, object]:
    """Gated class (contract D-ops)."""
    name = _vendor_name(_payload(request, {"display_name"}))
    connect.require_connect_entitlement()

    def create(runtime: Runtime) -> dict[str, object]:
        store = runtime.store
        vendor_id = store.create_vendor(name, operation=runtime.operation)
        return {"item": _vendor_data(store, load_config(_config_path(request)), vendor_id)}

    return _with_watchlist_mutation(request, create)


def _vendors_rename(request: dict[str, object]) -> dict[str, object]:
    """Gated class (contract D-ops)."""
    payload = _payload(request, {"vendor_id", "display_name"})
    vendor_id, name = _vendor_id(payload), _vendor_name(payload)
    connect.require_connect_entitlement()

    def rename(runtime: Runtime) -> dict[str, object]:
        store = runtime.store
        try:
            store.rename_vendor(vendor_id, name, operation=runtime.operation)
        except KeyError as exc:
            raise ApiError("not_found", "Vendor was not found") from exc
        return {"item": _vendor_data(store, load_config(_config_path(request)), vendor_id)}

    return _with_watchlist_mutation(request, rename)


def _vendors_addresses_add(request: dict[str, object]) -> dict[str, object]:
    """Gated class; also links the address into the watchlist (contract D-ops)."""
    payload = _payload(request, {"vendor_id", "address"})
    vendor_id, address = _vendor_id(payload), _vendor_address(payload)
    connect.require_connect_entitlement()

    def add(runtime: Runtime) -> dict[str, object]:
        store = runtime.store
        # Plan step 19: the vendor's existence, then the address conflicts.
        vendor = _vendor_or_not_found(store, vendor_id)
        if address in _mailbox_addresses(store):
            raise ApiError("conflict", f"{address} is this mailbox's own address")
        owner = store.vendor_for_address(address)
        if owner is not None and owner["vendor_id"] != vendor_id:
            raise ApiError(
                "conflict", f"{address} already belongs to vendor {owner['display_name']}"
            )
        if address not in load_config(_config_path(request)).allowlist:
            try:
                add_sender(_config_path(request), address, str(vendor["display_name"]))
            except ConfigAdmissionStaleError as exc:
                raise ApiError("conflict", "Configuration changed during update") from exc
            except DuplicateSenderError:
                pass
        try:
            store.add_vendor_address(vendor_id, address, operation=runtime.operation)
        except VendorAddressConflict as exc:
            raise ApiError("conflict", str(exc)) from exc
        except KeyError as exc:
            raise ApiError("not_found", "Vendor was not found") from exc
        return {"item": _vendor_data(store, load_config(_config_path(request)), vendor_id)}

    return _with_watchlist_mutation(request, add)


def _mailbox_addresses(store: Store) -> set[str]:
    """The mailbox's verified identities (contract D-vendor).

    Session addresses need no separate read: reconcile_mailbox_session_identity
    refuses a session whose authenticated address differs from the stored one.
    """
    addresses = set()
    for account in store.mail_accounts():
        try:
            if account.address:
                addresses.add(normalize_validated_address(account.address))
        except ValueError:
            continue
    return addresses


def _unwatch_all(request: dict[str, object], addresses: list[str]) -> None:
    """Stop watching addresses in one config write, before the database (contract D-ops)."""
    try:
        remove_senders(_config_path(request), addresses)
    except ConfigAdmissionStaleError as exc:
        raise ApiError("conflict", "Configuration changed during update") from exc


def _vendors_addresses_remove(request: dict[str, object]) -> dict[str, object]:
    """Removal class: never gated (contract D-ops)."""
    payload = _payload(request, {"vendor_id", "address", "unwatch"})
    vendor_id, address = _vendor_id(payload), _vendor_address(payload)
    unwatch = _optional_flag(payload, "unwatch")

    def remove(runtime: Runtime) -> dict[str, object]:
        store = runtime.store
        if address not in _vendor_or_not_found(store, vendor_id)["addresses"]:
            raise ApiError("not_found", f"{address} is not an address of this vendor")
        if unwatch:
            _unwatch_all(request, [address])
        try:
            outcome = store.remove_vendor_address(vendor_id, address, operation=runtime.operation)
        except KeyError as exc:
            raise ApiError("not_found", "Vendor was not found") from exc
        result = {"item": _vendor_data(store, load_config(_config_path(request)), vendor_id)}
        if outcome.notice:
            result["notice"] = outcome.notice
        return result

    return _with_watchlist_mutation(request, remove)


def _vendors_delete(request: dict[str, object]) -> dict[str, object]:
    """Removal class: never gated (contract D-ops)."""
    payload = _payload(request, {"vendor_id", "unwatch_addresses"})
    vendor_id = _vendor_id(payload)
    unwatch = _optional_flag(payload, "unwatch_addresses")

    def delete(runtime: Runtime) -> dict[str, object]:
        store = runtime.store
        listed = _vendor_or_not_found(store, vendor_id)["addresses"]
        assert isinstance(listed, list)
        if unwatch:
            _unwatch_all(request, listed)
        try:
            outcome = store.delete_vendor(vendor_id, operation=runtime.operation)
        except KeyError as exc:
            raise ApiError("not_found", "Vendor was not found") from exc
        result = {"deleted": True, "vendor_id": vendor_id, "addresses": list(outcome.addresses)}
        if outcome.notice:
            result["notice"] = outcome.notice
        return result

    return _with_watchlist_mutation(request, delete)


def _settings_data(config: Config) -> dict[str, object]:
    return {
        "body_char_limit": config.body_char_limit,
        "local_model": {
            "authentication_required": config.model_require_auth,
            "editable": config.model_backend == "loopback",
            "endpoint": config.model_base_url,
            "model": config.model_name,
            "timeout_seconds": config.model_timeout_seconds,
            "token_configured": bool(
                config.model_api_token_file and config.model_api_token_file.exists()
            ),
        },
        "notifications_enabled": config.notifications_enabled,
        "poll_interval_minutes": config.poll_interval_minutes,
        "polling_supported": (
            config.ntfy_topic is None
            and operation_lock_supported(_production_check_lock_path(config))
        ),
        "retention_days": config.retention_days,
        "timezone": config.timezone,
    }


def _config_initialize(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {
            "desktop_initialization_receipt",
            "model_base_url",
            "model_name",
            "timezone",
        },
    )
    values: dict[str, str] = {}
    for field in ("model_base_url", "model_name", "timezone"):
        value = payload.get(field)
        if not isinstance(value, str):
            raise ApiError("invalid_request", f"{field} must be a string")
        values[field] = value
    initialization_receipt = payload.get("desktop_initialization_receipt")
    if initialization_receipt is not None and (
        not isinstance(initialization_receipt, str)
        or re.fullmatch(r"[0-9a-f]{32}", initialization_receipt) is None
    ):
        raise ApiError(
            "invalid_request",
            "desktop_initialization_receipt must be 32 lowercase hexadecimal characters",
        )
    try:
        config = initialize_config(
            _config_path(request),
            desktop_initialization_receipt=initialization_receipt,
            **values,
        )
    except InvalidConfigInitializationError as exc:
        raise ApiError("invalid_request", str(exc)) from exc
    except ConfigInitializationOutcomeUnknownError as exc:
        raise ApiError("outcome_unknown", "Initialization outcome is unknown") from exc
    except ConfigAlreadyExistsError as exc:
        raise ApiError("conflict", str(exc)) from exc
    return {
        "created": True,
        "desktop_initialization_receipt": config.desktop_initialization_receipt,
        "settings": _settings_data(config),
    }


def _config_admission_snapshot(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    try:
        snapshot = config_admission_snapshot(_config_path(request))
    except ConfigAdmissionUnavailableError as exc:
        raise ApiError(
            "configuration_error",
            "Configuration admission snapshot is unavailable",
        ) from exc
    response = {
        "settings": _settings_data(snapshot.config),
        "token": snapshot.token,
    }
    if snapshot.config.desktop_initialization_receipt is not None:
        response["desktop_initialization_receipt"] = (
            snapshot.config.desktop_initialization_receipt
        )
    return response


def _config_admission_compare(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"token"})
    token = _admission_token(payload.get("token"))
    try:
        admitted_config(_config_path(request), token)
    except ConfigAdmissionStaleError as exc:
        raise ApiError("conflict", "Configuration admission snapshot changed") from exc
    except ConfigAdmissionUnavailableError as exc:
        raise ApiError(
            "configuration_error",
            "Configuration admission snapshot is unavailable",
        ) from exc
    return {"current": True}


def _config_ntfy_disclosure_status(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    status = ntfy_disclosure_status(_config_path(request))
    result: dict[str, object] = {"state": status.state}
    if status.expected_revision is not None:
        result["expected_revision"] = status.expected_revision
    return result


def _config_ntfy_disclosure_acknowledge(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"expected_revision"})
    expected_revision = payload.get("expected_revision")
    if not isinstance(expected_revision, str) or re.fullmatch(
        r"sha256:[0-9a-f]{64}", expected_revision
    ) is None:
        raise ApiError("invalid_request", "expected_revision must be a SHA-256 revision")
    try:
        acknowledge_ntfy_disclosure(_config_path(request), expected_revision)
    except NtfyDisclosureConflictError as exc:
        raise ApiError("conflict", "Configuration disclosure state changed") from exc
    except NtfyDisclosureOutcomeUnknownError as exc:
        raise ApiError(
            "outcome_unknown", "Disclosure acknowledgement outcome is unknown"
        ) from exc
    except NtfyDisclosureWriteError as exc:
        raise ApiError(
            "configuration_error", "Disclosure acknowledgement was not written"
        ) from exc
    return {"acknowledged": True}


def _settings(request: dict[str, object]) -> dict[str, object]:
    _payload(request)
    return _settings_data(load_config(_config_path(request)))


def _settings_update(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        set(MUTABLE_DESKTOP_SETTINGS),
    )
    try:
        if "retention_days" not in payload:
            config = update_settings(_config_path(request), payload)
        else:
            runtime = _runtime(request)
            lock_path = _production_check_lock_path(runtime.config)
            if not operation_lock_supported(lock_path):
                raise ApiError(
                    "unsupported_platform",
                    "Retention changes require native operation locking",
                )
            with operation_lock(lock_path, "Another watcher operation is already running"):
                config = update_settings(_config_path(request), payload)
                runtime.store.purge(config.retention_days)
    except InvalidSettingsUpdateError as exc:
        raise ApiError("invalid_request", str(exc)) from exc
    except ConfigAdmissionStaleError as exc:
        raise ApiError("conflict", "Configuration changed during update") from exc
    return _settings_data(config)


def _notification_payload(
    intent: NotificationIntent, sender_names: dict[str, str | None]
) -> dict[str, object]:
    label = sender_names.get(intent.sender) or intent.sender_name or intent.sender
    title = f"{label}: {intent.subject}"
    if intent.kind == "analysis":
        lines = [intent.summary]
        if intent.suggested_action:
            lines.append(f"Next: {intent.suggested_action}")
        if intent.deadline_iso:
            lines.append(f"Deadline: {intent.deadline_iso}")
        if body_was_truncated(intent.analysis_body_chars, intent.analysis_body_source_chars):
            lines.append(PARTIAL_SUMMARY_NOTE)
        body = "\n".join(line for line in lines if line)
        priority = intent.priority or "normal"
    elif intent.kind == "automation_review":
        body = intent.summary or "A scheduling mention needs manual review."
        priority = "normal"
    else:
        body = "A watched email arrived. Local summary unavailable; it will be retried."
        priority = "normal"
    return {
        "analysis_at": intent.analysis_at,
        "body": body,
        "kind": intent.kind,
        "message_id": intent.message_id,
        "priority": priority,
        "revision": intent.revision,
        "subject_id": intent.subject_id,
        "subject_type": intent.subject_type,
        "title": title,
    }


def _notifications_pending(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(request, {"limit"})
    limit = _bounded_limit(payload, default=25)
    runtime = _runtime(request)
    _require_host_delivery_compatible(runtime)
    lock_path = _production_check_lock_path(runtime.config)
    if not operation_lock_supported(lock_path):
        raise ApiError(
            "unsupported_platform",
            "Host notification delivery requires native operation locking",
        )
    with operation_lock(lock_path, "Another watcher operation is already running"):
        runtime = _runtime(request)
        items = _pending_notification_payloads(runtime, limit)
    return {"items": items}


def _pending_notification_payloads(runtime: Runtime, limit: int) -> list[dict[str, object]]:
    config = runtime.config
    _require_host_delivery_compatible(runtime)
    runtime.store.purge(config.retention_days)
    intents = _host_notification_intents(runtime, limit)
    sender_names = {sender.email: sender.name for sender in config.senders}
    return [_notification_payload(intent, sender_names) for intent in intents]


def _notifications_pending_under_host_lock(
    request: dict[str, object],
) -> dict[str, object]:
    payload = _payload(request, {"limit"})
    limit = _bounded_limit(payload, default=25)
    return {"items": _pending_notification_payloads(_runtime(request), limit)}


def _notifications_count_under_host_lock(
    request: dict[str, object],
) -> dict[str, object]:
    _payload(request)
    runtime = _runtime(request)
    _require_host_delivery_compatible(runtime)
    runtime.store.purge(runtime.config.retention_days)
    return {"count": _host_notification_intent_count(runtime)}


def _notifications_ack(request: dict[str, object]) -> dict[str, object]:
    payload = _payload(
        request,
        {
            "message_id",
            "kind",
            "analysis_at",
            "subject_type",
            "subject_id",
            "revision",
        },
    )
    message_id = payload.get("message_id")
    kind = payload.get("kind")
    analysis_at = payload.get("analysis_at")
    subject_type = payload.get("subject_type")
    subject_id = payload.get("subject_id")
    revision = payload.get("revision")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ApiError("invalid_request", "message_id must be a non-empty string")
    if kind not in {"analysis", "fallback", "automation_review"}:
        raise ApiError(
            "invalid_request",
            "kind must be analysis, fallback, or automation_review",
        )
    if analysis_at is not None and not isinstance(analysis_at, str):
        raise ApiError("invalid_request", "analysis_at must be a string or null")
    for field_name, value in (
        ("subject_type", subject_type),
        ("subject_id", subject_id),
        ("revision", revision),
    ):
        if value is not None and (not isinstance(value, str) or not value):
            raise ApiError("invalid_request", f"{field_name} must be a non-empty string or null")
    runtime = _runtime(request)
    _require_host_delivery_compatible(runtime)
    try:
        status = runtime.store.acknowledge_notification(
            message_id=message_id,
            kind=kind,
            analysis_at=analysis_at,
            subject_type=subject_type,
            subject_id=subject_id,
            revision=revision,
        )
    except KeyError as exc:
        raise ApiError("not_found", "Notification message was not found") from exc
    except ValueError as exc:
        raise ApiError("invalid_request", str(exc)) from exc
    except RuntimeError as exc:
        raise ApiError("stale_notification", str(exc)) from exc
    return {"status": status}


def _certificate_expiry_ledger_list(
    request: dict[str, object],
) -> dict[str, object]:
    payload = _payload(request, {"today", "limit"})
    today = payload.get("today")
    if not isinstance(today, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", today) is None:
        raise ApiError("invalid_request", "today must be a valid YYYY-MM-DD date")
    try:
        date.fromisoformat(today)
    except ValueError as exc:
        raise ApiError("invalid_request", "today must be a valid YYYY-MM-DD date") from exc
    limit = _bounded_limit(payload, default=100)
    runtime = _runtime(request)
    return {
        "items": runtime.store.list_certificate_expiry_ledger(
            today=today,
            limit=limit,
        )
    }


OPERATIONS: dict[str, Callable[[dict[str, object]], dict[str, object]]] = {
    "analysis.requeue": _analysis_requeue,
    "automation.fire.decide": _automation_fire_decide,
    "automation.rules.delete": _automation_rules_delete,
    "automation.rules.get": _automation_rules_get,
    "automation.rules.list": _automation_rules_list,
    "automation.rules.prepare": _automation_rules_prepare,
    "automation.rules.put": _automation_rules_put,
    "automation.rules.put_watched": _automation_rules_put_watched,
    "automation.rules.set_enabled": _automation_rules_set_enabled,
    "attachment.export": _attachment_export,
    "calendar.read.connect": _calendar_read_connect,
    "calendar.read.disconnect": _calendar_read_disconnect,
    "calendar.read.events": _calendar_read_events,
    "calendar.read.status": _calendar_read_status,
    "calendar.read.sync": _calendar_read_sync,
    "calendar.proposal.connect": _calendar_proposal_connect,
    "calendar.proposal.disconnect": _calendar_proposal_disconnect,
    "calendar.proposal.status": _calendar_proposal_status,
    "calendar.write.connect": _calendar_write_connect,
    "calendar.write.disconnect": _calendar_write_disconnect,
    "calendar.write.status": _calendar_write_status,
    "calendar.automation.decide": _calendar_automation_decide,
    "certificate.expiry_ledger.list": _certificate_expiry_ledger_list,
    "config.admission.compare": _config_admission_compare,
    "config.admission.snapshot": _config_admission_snapshot,
    "config.initialize": _config_initialize,
    "config.ntfy_disclosure.acknowledge": _config_ntfy_disclosure_acknowledge,
    "config.ntfy_disclosure.status": _config_ntfy_disclosure_status,
    "connect.attachment.capabilities": _connect_attachment_capabilities,
    "connect.attachment.invoke": _connect_attachment_invoke,
    "connect.attachment.summarize": _connect_attachment_summarize,
    "connect.capabilities": _connect_capabilities,
    "connect.catalog": _connect_catalog,
    "connect.entitlement.install": _connect_entitlement_install,
    "connect.entitlement.status": _connect_entitlement_status,
    "connect.output.export": _connect_output_export,
    "connect.output.present": _connect_output_present,
    "connect.queue.pump": _connect_queue_pump,
    "gmail.authorize": _gmail_authorize,
    "gmail.label_selectors.add": _gmail_label_selector_add,
    "gmail.label_selectors.list": _gmail_label_selectors_list,
    "gmail.label_selectors.remove": _gmail_label_selector_remove,
    "gmail.labels.catalog": _gmail_labels_catalog,
    "health.get": _health,
    "host.operation_lock": _host_operation_lock,
    "inbox.clear": _inbox_clear,
    "inbox.delete": _inbox_delete,
    "inbox.removal.prepare": _inbox_removal_prepare,
    "inbox.removal.status": _inbox_removal_status,
    "inbox.query": _query_inbox,
    "inbox.conversations.query": _query_inbox_conversations,
    "inbox.recent": _recent,
    "mail.accounts.activate": _mail_account_activate,
    "mail.accounts.connect": _mail_account_connect,
    "mail.accounts.disconnect": _mail_account_disconnect,
    "mail.accounts.list": _mail_accounts,
    "mail.accounts.reconnect": _mail_account_reconnect,
    "notifications.ack": _notifications_ack,
    "notifications.count_under_host_lock": _notifications_count_under_host_lock,
    "notifications.pending": _notifications_pending,
    "notifications.pending_under_host_lock": _notifications_pending_under_host_lock,
    "settings.get": _settings,
    "settings.update": _settings_update,
    "watcher.check": _check,
    "watchlist.add": _watchlist_add,
    "watchlist.list": _watchlist,
    "watchlist.remove": _watchlist_remove,
    "threads.list": _threads_list,
    "threads.resolve": _threads_resolve,
    "threads.copies": _threads_copies,
    "threads.body": _threads_body,
    "threads.messages": _threads_messages,
    "vendors.list": _vendors_list,
    "vendors.create": _vendors_create,
    "vendors.rename": _vendors_rename,
    "vendors.addresses.add": _vendors_addresses_add,
    "vendors.addresses.remove": _vendors_addresses_remove,
    "vendors.delete": _vendors_delete,
}


def dispatch(request: object) -> dict[str, object]:
    if not isinstance(request, dict):
        raise ApiError("invalid_request", "request must be an object")
    unknown = set(request) - REQUEST_FIELDS
    if unknown:
        fields = ", ".join(sorted(str(field) for field in unknown))
        raise ApiError("invalid_request", f"Unsupported request fields: {fields}")
    protocol = request.get("protocol")
    if isinstance(protocol, bool) or protocol != PROTOCOL_VERSION:
        raise ApiError("unsupported_protocol", f"protocol must be {PROTOCOL_VERSION}")
    operation = request.get("operation")
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ApiError("unsupported_operation", "operation is not supported")
    deployment.verify_database_admission()
    return OPERATIONS[operation](request)


def _response(request: object) -> dict[str, object]:
    requested_operation = request.get("operation") if isinstance(request, dict) else None
    operation = requested_operation if isinstance(requested_operation, str) else None
    try:
        data = dispatch(request)
        return {
            "data": data,
            "ok": True,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except ApiError as exc:
        error: dict[str, object] = {"code": exc.code, "message": str(exc)}
        if exc.retryable is not None:
            error["retryable"] = exc.retryable
        return {
            "error": error,
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except LocalRemovalHeld as exc:
        return {
            "error": {"code": "inbox_removal_held", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except ConfigError as exc:
        return {
            "error": {"code": "configuration_error", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except MailboxAccountUnavailable as exc:
        return {
            "error": {"code": "account_unavailable", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except GmailAuthorizationRejected:
        logger.warning("Gmail authorization was rejected")
        return {
            "error": {
                "code": GmailAuthorizationRejected.code,
                "message": "Gmail authorization was rejected; reconnect the account",
                "retryable": False,
            },
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except (
        GmailLabelCatalogInvalid,
        GmailLabelCatalogUnavailable,
        GmailRecoveryPageInvalid,
        GmailRecoveryPageTokenInvalid,
    ) as exc:
        messages = {
            "gmail_label_catalog_invalid": "Gmail returned an invalid label catalog",
            "gmail_label_catalog_unavailable": "Gmail labels are temporarily unavailable",
            "gmail_recovery_page_invalid": "Gmail returned an invalid recovery page",
            "gmail_recovery_page_token_invalid": (
                "Gmail rejected the saved recovery page token"
            ),
        }
        logger.warning("Gmail operation failed with stable code %s", exc.code)
        return {
            "error": {
                "code": exc.code,
                "message": messages[exc.code],
                "retryable": not isinstance(exc, GmailLabelCatalogInvalid),
            },
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except GmailError as exc:
        logger.warning("Gmail operation failed: %s", exc)
        return {
            "error": {
                "code": "gmail_error",
                "message": "Gmail operation failed; see stderr for details",
            },
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except ImapError as exc:
        logger.warning("IMAP operation failed (%s): %s", exc.code, exc)
        return {
            "error": {"code": exc.code, "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except MailboxError as exc:
        logger.warning("Mailbox operation failed: %s", exc)
        return {
            "error": {
                "code": "mailbox_error",
                "message": "Email provider operation failed; see stderr for details",
            },
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except connect.ConnectError as exc:
        logger.warning("Connect operation failed (%s): %s", exc.code, exc)
        return {
            "error": {"code": exc.code.casefold(), "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except GmailLabelStoreError as exc:
        recovery_messages = {
            "gmail_recovery_snapshot_too_large": (
                "Gmail recovery settings are too large to snapshot safely"
            ),
            "gmail_recovery_counter_overflow": (
                "Gmail recovery stopped at its storage integrity boundary"
            ),
        }
        if exc.code in recovery_messages:
            logger.warning("Gmail recovery failed with stable code %s", exc.code)
            return {
                "error": {
                    "code": exc.code,
                    "message": recovery_messages[exc.code],
                    "retryable": False,
                },
                "ok": False,
                "operation": operation,
                "protocol": PROTOCOL_VERSION,
            }
        return {
            "error": {"code": "runtime_error", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except DeploymentError as exc:
        return {
            "error": {"code": "deployment_refused", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except source_locks.SourceProtocolUnavailable as exc:
        return {
            "error": {"code": "connect_queue_unavailable", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except (RuntimeError, private_storage.PrivateStorageError) as exc:
        return {
            "error": {"code": "runtime_error", "message": str(exc)},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }
    except Exception:
        logger.exception("Unhandled engine API error")
        return {
            "error": {"code": "internal_error", "message": "Internal engine error"},
            "ok": False,
            "operation": operation,
            "protocol": PROTOCOL_VERSION,
        }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    os.umask(0o077)
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        request: object = None
        response = {
            "error": {"code": "request_too_large", "message": "Request is too large"},
            "ok": False,
            "operation": None,
            "protocol": PROTOCOL_VERSION,
        }
    else:
        try:
            request = json.loads(raw, object_pairs_hook=_unique_json_object)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
            request = None
            response = {
                "error": {
                    "code": "invalid_json",
                    "message": "Request must be valid JSON",
                },
                "ok": False,
                "operation": None,
                "protocol": PROTOCOL_VERSION,
            }
        else:
            response = _response(request)
    encoded = json.dumps(
        response,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()
    raise SystemExit(0 if response["ok"] else 2)


if __name__ == "__main__":
    main()
