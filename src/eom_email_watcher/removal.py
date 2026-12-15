"""D-removal's durable request, bound target, and eligibility owner."""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from connect_automate.locking import OperationLockBusy, connect_operation_lock

KEY = re.compile(r"rm1\.([1-9][0-9]{0,11})\.([0-9a-f]{32})\.([0-9a-f]{64})\Z")
SIGNING_KEY = "removal_request_signing_v1"


class RemovalRequestInvalid(ValueError):
    pass


@dataclass(frozen=True)
class Outcome:
    request_id: str
    intent_ids: tuple[str, ...]
    kind: str
    requested: int
    completed: int

    @property
    def pending(self):
        return self.requested - self.completed

    def data(self):
        return {
            "request_id": self.request_id,
            "intent_ids": list(self.intent_ids),
            "outcome": "deferred" if self.pending else "completed",
            "requested": self.requested,
            "completed": self.completed,
            "pending": self.pending,
            "message": "Deletion pending until the local upgrade completes"
            if self.pending
            else None,
        }


def request_hash(kind, parameters):
    if (
        not isinstance(kind, str)
        or kind not in {"delete", "clear", "unfollow"}
        or not isinstance(parameters, dict)
    ):
        raise RemovalRequestInvalid("Invalid local removal request")
    try:
        payload = json.dumps(
            {"kind": kind, "parameters": parameters},
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError) as exc:
        raise RemovalRequestInvalid("Invalid local removal parameters") from exc
    return hashlib.sha256(payload).hexdigest()


def _signature(db, unsigned, kind, parameters_sha256):
    row = db.execute("SELECT value FROM maintenance_state WHERE key=?", (SIGNING_KEY,)).fetchone()
    if row is None or not re.fullmatch(r"[0-9a-f]{64}", row[0]):
        raise RemovalRequestInvalid("Local removal key authority is unavailable")
    message = f"{unsigned}:{kind}:{parameters_sha256}".encode()
    return hmac.new(bytes.fromhex(row[0]), message, hashlib.sha256).hexdigest()


def issue_key(store, kind, parameters, *, retention_days, now=None):
    with store.connection() as db:
        return _issue_key(db, kind, parameters, retention_days=retention_days, now=now)


def _issue_key(db, kind, parameters, *, retention_days, now=None):
    if type(retention_days) is not int or retention_days < 1:
        raise RemovalRequestInvalid("Invalid removal retention interval")
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        expires = int((stamp + timedelta(days=retention_days)).timestamp())
    except OverflowError as exc:
        raise RemovalRequestInvalid("Invalid removal retention interval") from exc
    unsigned = f"rm1.{expires}.{secrets.token_hex(16)}"
    fingerprint = request_hash(kind, parameters)
    signature = _signature(db, unsigned, kind, fingerprint)
    return f"{unsigned}.{signature}"


def _parse_key(db, key, kind, fingerprint):
    if not isinstance(key, str) or (match := KEY.fullmatch(key)) is None:
        raise RemovalRequestInvalid("Malformed local removal request key")
    unsigned = key.rsplit(".", 1)[0]
    if not hmac.compare_digest(match[3], _signature(db, unsigned, kind, fingerprint)):
        raise RemovalRequestInvalid("Local removal request key does not match its parameters")
    return int(match[1])


def validate_key(db, key, kind, fingerprint, *, now):
    if _parse_key(db, key, kind, fingerprint) <= now.timestamp():
        raise RemovalRequestInvalid("Local removal request key has expired; start a new request")


def outcome(db, key, *, kind=None, fingerprint=None):
    request = db.execute(
        "SELECT kind,parameters_sha256 FROM message_removal_requests WHERE request_id=?",
        (key,),
    ).fetchone()
    if request is None:
        return None
    if (kind is not None and request[0] != kind) or (
        fingerprint is not None and not hmac.compare_digest(request[1], fingerprint)
    ):
        raise RemovalRequestInvalid(
            "Removal request key was already used with different parameters"
        )
    children = db.execute(
        "SELECT intent_id,requested_count,completed_count FROM message_removal_intents "
        "WHERE request_id=? ORDER BY intent_id",
        (key,),
    ).fetchall()
    return Outcome(
        key,
        tuple(r[0] for r in children),
        request[0],
        sum(r[1] for r in children),
        sum(r[2] for r in children),
    )


def status(store, key, *, kind=None, parameters=None, now=None):
    """Read one frozen receipt snapshot; never select targets or resume removal."""
    fingerprint = request_hash(kind, parameters) if kind is not None else None
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    with store.connection() as db:
        db.execute("BEGIN")
        result = outcome(db, key, kind=kind, fingerprint=fingerprint)
        if result is not None:
            return result
        if kind is None:
            raise RemovalRequestInvalid("Local removal request has not been accepted")
        validate_key(db, key, kind, fingerprint, now=stamp)
        return None


def retire(store, retention_days, *, now):
    """Retire complete request groups through ordinary retention maintenance."""
    cutoff = now - timedelta(days=retention_days)
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if not has_schema(db):
            return
        requests = db.execute("SELECT * FROM message_removal_requests").fetchall()
        for request in requests:
            expiry = _parse_key(
                db, request["request_id"], request["kind"], request["parameters_sha256"]
            )
            if expiry > now.timestamp():
                continue
            children = db.execute(
                "SELECT state,settled_at FROM message_removal_intents WHERE request_id=?",
                (request["request_id"],),
            ).fetchall()
            if datetime.fromisoformat(request["accepted_at"]) > cutoff or any(
                child["state"] != "completed"
                or datetime.fromisoformat(child["settled_at"]) > cutoff
                for child in children
            ):
                continue
            db.execute(
                "DELETE FROM message_removal_intents WHERE request_id=?", (request["request_id"],)
            )
            db.execute(
                "DELETE FROM message_removal_requests WHERE request_id=?", (request["request_id"],)
            )


def ensure_schema(db):
    for statement in (
        """CREATE TABLE IF NOT EXISTS message_removal_requests (
            request_id TEXT PRIMARY KEY CHECK(length(request_id) BETWEEN 1 AND 256),
            kind TEXT NOT NULL CHECK(kind IN ('delete','clear','unfollow')),
            parameters_sha256 TEXT NOT NULL CHECK(length(parameters_sha256)=64),
            accepted_at TEXT NOT NULL CHECK(accepted_at<>''),
            UNIQUE(request_id,kind))""",
        """CREATE TABLE IF NOT EXISTS message_removal_intents (
            intent_id TEXT PRIMARY KEY CHECK(length(intent_id)=36),
            request_id TEXT NOT NULL, kind TEXT NOT NULL,
            provider TEXT NOT NULL CHECK(provider<>''),
            account_id TEXT NOT NULL CHECK(account_id<>''),
            mailbox_identity_key TEXT CHECK(
                mailbox_identity_key IS NULL OR mailbox_identity_key<>''),
            accepted_at TEXT NOT NULL CHECK(accepted_at<>''),
            state TEXT NOT NULL CHECK(state IN ('pending','completed')),
            requested_count INTEGER NOT NULL CHECK(requested_count>0),
            completed_count INTEGER NOT NULL CHECK(completed_count>=0),
            settled_at TEXT,
            CHECK(completed_count<=requested_count),
            CHECK((state='completed')=(completed_count=requested_count)),
            CHECK((state='completed')=(settled_at IS NOT NULL)),
            UNIQUE(intent_id,provider,account_id),
            FOREIGN KEY(request_id,kind) REFERENCES message_removal_requests(request_id,kind))""",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_removal_intent_binding
            ON message_removal_intents(request_id,provider,account_id,mailbox_identity_key)
            WHERE mailbox_identity_key IS NOT NULL""",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_removal_intent_legacy_binding
            ON message_removal_intents(request_id,provider,account_id)
            WHERE mailbox_identity_key IS NULL""",
        """CREATE TABLE IF NOT EXISTS message_removal_targets (
            intent_id TEXT NOT NULL, logical_target_id TEXT NOT NULL,
            message_id TEXT NOT NULL CHECK(message_id<>''),
            provider TEXT NOT NULL, account_id TEXT NOT NULL,
            stored_identity_key TEXT,
            provider_message_id TEXT NOT NULL CHECK(provider_message_id<>''),
            source_identities_json TEXT NOT NULL CHECK(
                json_valid(source_identities_json) AND json_type(source_identities_json)='array'),
            state TEXT NOT NULL CHECK(state IN ('pending','completed')),
            settled_at TEXT,
            CHECK((state='completed')=(settled_at IS NOT NULL)),
            PRIMARY KEY(intent_id,message_id),
            FOREIGN KEY(intent_id,provider,account_id)
                REFERENCES message_removal_intents(intent_id,provider,account_id)
                ON DELETE CASCADE)""",
        """CREATE INDEX IF NOT EXISTS idx_removal_pending_source
            ON message_removal_targets(state,message_id,provider,account_id,
                stored_identity_key,provider_message_id)""",
        """CREATE INDEX IF NOT EXISTS idx_removal_logical_target
            ON message_removal_targets(intent_id,logical_target_id,state)""",
        """CREATE INDEX IF NOT EXISTS idx_removal_pending_intents
            ON message_removal_intents(state,accepted_at,intent_id)""",
    ):
        db.execute(statement)
    db.execute(
        "INSERT OR IGNORE INTO maintenance_state(key,value,updated_at) VALUES(?,?,?)",
        (SIGNING_KEY, secrets.token_hex(32), datetime.now(UTC).isoformat()),
    )


def has_schema(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_removal_targets'"
        ).fetchone()
        is not None
    )


@dataclass(frozen=True)
class _Eligibility:
    """Explicit operation policy sharing one frozen-target implementation."""

    _include_unfollow: bool

    def available_sql(self, alias):
        """The one frozen-target predicate, for stored rows and candidate sources.

        Aliases are static SQL names supplied by owners, never request input. Stable
        stored identity and frozen source membership survive canonical promotion;
        neither gives an old request authority over a reused id in another binding.
        A legacy source can lack a stored identity and location; its intent keeps
        the effective binding for later provider starts, even after the row is gone.
        """
        kinds = "1" if self._include_unfollow else "i.kind IN ('delete','clear')"
        return f"""NOT EXISTS (
            SELECT 1 FROM message_removal_targets t
            JOIN message_removal_intents i ON i.intent_id=t.intent_id
            WHERE t.state='pending' AND i.state='pending' AND {kinds}
            AND t.provider={alias}.provider AND t.account_id={alias}.account_id
            AND (
                (t.message_id={alias}.message_id
                 AND t.stored_identity_key IS {alias}.mailbox_identity_key
                 AND t.provider_message_id={alias}.provider_message_id)
                OR (t.provider_message_id={alias}.provider_message_id
                    AND i.mailbox_identity_key IS {alias}.mailbox_identity_key)
                OR EXISTS (SELECT 1 FROM json_each(t.source_identities_json) s
                    WHERE json_extract(s.value,'$.provider')={alias}.provider
                    AND json_extract(s.value,'$.account_id')={alias}.account_id
                    AND json_extract(s.value,'$.mailbox_identity_key')
                        IS {alias}.mailbox_identity_key
                    AND json_extract(s.value,'$.provider_message_id')={alias}.provider_message_id)
            ))"""

    def retained_available_sql(self, alias, *, message_id_field="message_id"):
        """Apply target eligibility to a live or frozen, retained source binding."""
        bound_id = f"{alias}.{message_id_field}"
        live = f"""live.message_id={bound_id} AND live.provider={alias}.provider
            AND live.account_id={alias}.account_id
            AND live.mailbox_identity_key IS {alias}.mailbox_identity_key"""
        return f"""NOT EXISTS (
            SELECT 1 FROM (
                SELECT live.message_id,live.provider,live.account_id,
                    live.mailbox_identity_key,live.provider_message_id
                FROM messages live WHERE {live}
                UNION ALL
                SELECT frozen.message_id,frozen.provider,frozen.account_id,
                    frozen.stored_identity_key AS mailbox_identity_key,frozen.provider_message_id
                FROM message_removal_targets frozen
                JOIN message_removal_intents intent ON intent.intent_id=frozen.intent_id
                WHERE frozen.message_id={bound_id} AND frozen.provider={alias}.provider
                    AND frozen.account_id={alias}.account_id
                    AND intent.mailbox_identity_key IS {alias}.mailbox_identity_key
                    AND NOT EXISTS (SELECT 1 FROM messages live WHERE {live})
            ) candidate WHERE NOT ({self.available_sql("candidate")})
        )"""

    def source_available(
        self,
        db,
        *,
        provider,
        account_id,
        mailbox_identity_key,
        provider_message_id,
        message_id=None,
    ):
        if not has_schema(db):
            return True
        return bool(
            db.execute(
                f"""SELECT {self.available_sql("source")} FROM (
                SELECT ? AS message_id, ? AS provider, ? AS account_id,
                    ? AS mailbox_identity_key, ? AS provider_message_id) source""",
                (message_id, provider, account_id, mailbox_identity_key, provider_message_id),
            ).fetchone()[0]
        )

    def message_available(
        self,
        db,
        message_id,
        *,
        require_source=True,
        retained_bindings=(),
    ):
        schema = has_schema(db)
        # A retained receipt belongs to its frozen source, not to an unrelated live
        # row that happens to reuse the same local id. Check every retained binding
        # before considering the live row as evidence for this operation.
        if schema:
            for binding in retained_bindings:
                available = db.execute(
                    f"""SELECT ({self.retained_available_sql("retained")})
                        FROM (SELECT ? AS message_id,? AS provider,? AS account_id,
                            ? AS mailbox_identity_key) retained""",
                    (
                        message_id,
                        binding["provider"],
                        binding["account_id"],
                        binding["mailbox_identity_key"],
                    ),
                ).fetchone()[0]
                if not available:
                    return False
        eligible = self.available_sql("m") if schema else "1"
        row = db.execute(
            f"""SELECT ({eligible}),provider,account_id,mailbox_identity_key
                FROM messages m WHERE m.message_id=?""",
            (message_id,),
        ).fetchone()
        if row is not None and (
            not retained_bindings
            or any(
                (row[1], row[2], row[3])
                == (binding["provider"], binding["account_id"], binding["mailbox_identity_key"])
                for binding in retained_bindings
            )
        ):
            return bool(row[0])
        # Existing source-less terminal receipts remain valid only when no pending
        # target in their retained bindings withheld eligibility above.
        return not require_source


CONTENT = _Eligibility(True)
RECORD = _Eligibility(False)


def freeze(db, key, kind, message_ids, *, accepted_at):
    """Capture existing logical units; caller owns acceptance's write transaction."""
    from dataclasses import asdict

    from .db import _effective_message_identity_sql, _logical_unit

    groups = {}
    for message_id in message_ids:
        row = db.execute(
            f"""SELECT m.*, {_effective_message_identity_sql("m")} AS effective_identity
                FROM messages m WHERE m.message_id=?""",
            (message_id,),
        ).fetchone()
        if row is None:
            continue
        canonical = row["logical_of"] or row["message_id"]
        binding = (row["provider"], row["account_id"], row["effective_identity"])
        groups.setdefault(binding, {})[canonical] = _logical_unit(db, message_id)
    for binding, units in groups.items():
        intent_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO message_removal_intents VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (intent_id, key, kind, *binding, accepted_at, "pending", len(units), 0, None),
        )
        for canonical, unit in units.items():
            sources = json.dumps([asdict(source) for source in unit.sources])
            for message_id in unit.rows:
                row = db.execute(
                    "SELECT * FROM messages WHERE message_id=?", (message_id,)
                ).fetchone()
                db.execute(
                    "INSERT INTO message_removal_targets VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        intent_id,
                        canonical,
                        message_id,
                        row["provider"],
                        row["account_id"],
                        row["mailbox_identity_key"],
                        row["provider_message_id"],
                        sources,
                        "pending",
                        None,
                    ),
                )


@dataclass(frozen=True)
class LeadPurge:
    host_id: UUID
    organization_id: UUID
    namespace_id: UUID
    provider: str
    account_id: str
    mailbox_identity_key: str
    message_id: str
    cutoff: datetime


def lead_purges(store, request_id: str) -> frozenset[LeadPurge]:
    """Project frozen sources onto their capture destinations, even after local deletion.

    The accepted instant belongs to the request. Never advance it on retry or
    narrow a physical purge to one fire. Local completion says nothing about
    the receiver's progress.
    """
    from .automation.lead_capture import LeadCaptureIntent

    with store.connection() as db:
        rows = db.execute(
            """WITH units AS (
                SELECT DISTINCT i.accepted_at, t.source_identities_json
                FROM message_removal_intents i
                JOIN message_removal_targets t ON t.intent_id = i.intent_id
                WHERE i.request_id = ?
            ), frozen AS (
                SELECT DISTINCT u.accepted_at,
                    json_extract(s.value, '$.provider') AS provider,
                    json_extract(s.value, '$.account_id') AS account_id,
                    json_extract(s.value, '$.mailbox_identity_key') AS mailbox,
                    json_extract(s.value, '$.provider_message_id') AS physical_id
                FROM units u, json_each(u.source_identities_json) s
            )
            SELECT f.accepted_at, l.intent_json
            FROM lead_capture_intents l JOIN frozen f
              ON f.provider = json_extract(CAST(l.intent_json AS TEXT), '$.rule.provider')
             AND f.account_id = json_extract(CAST(l.intent_json AS TEXT), '$.rule.account_id')
             AND f.mailbox
                 = json_extract(CAST(l.intent_json AS TEXT), '$.rule.mailbox_identity_key')
             AND f.physical_id = json_extract(CAST(l.intent_json AS TEXT), '$.physical_message_id')
            WHERE l.capture_started_at IS NOT NULL""",
            (request_id,),
        )
        targets = set()
        for accepted_at, encoded in rows:
            intent = LeadCaptureIntent.model_validate_json(encoded)
            targets.add(
                LeadPurge(
                    host_id=intent.target.host_id,
                    organization_id=intent.target.organization_id,
                    namespace_id=intent.target.namespace_id,
                    provider=intent.rule.provider,
                    account_id=intent.rule.account_id,
                    mailbox_identity_key=intent.rule.mailbox_identity_key,
                    message_id=intent.physical_message_id,
                    cutoff=datetime.fromisoformat(accepted_at),
                )
            )
    return frozenset(targets)


def _accept_in_transaction(db, key, kind, parameters, message_ids, *, now, authority):
    """One receipt/freeze/invalidation owner; never opens a transaction or lock."""
    from . import thread_migration
    from .db import _mark_automation_sources_unavailable

    if type(authority) is _RuntimeTransaction:
        authority.require(db)
    else:
        thread_migration.require_migration_owner(authority, db)
    fingerprint = request_hash(kind, parameters)
    previous = outcome(db, key, kind=kind, fingerprint=fingerprint)
    if previous is not None:
        return previous, False
    validate_key(db, key, kind, fingerprint, now=now)
    if kind == "delete":
        message_ids = [parameters["message_id"]]
        if not RECORD.message_available(db, message_ids[0]):
            raise KeyError(message_ids[0])
    elif kind == "clear":
        message_ids = [r[0] for r in db.execute("SELECT message_id FROM logical_messages")]
    elif kind != "unfollow" or message_ids is None:
        raise RemovalRequestInvalid("Unfollow acceptance belongs to the derived owner")
    stamp = now.astimezone(UTC).isoformat()
    db.execute(
        "INSERT INTO message_removal_requests VALUES(?,?,?,?)", (key, kind, fingerprint, stamp)
    )
    freeze(db, key, kind, message_ids, accepted_at=stamp)
    selected = [
        r[0] for r in db.execute(
            "SELECT t.message_id FROM message_removal_targets t JOIN message_removal_intents i "
            "ON i.intent_id=t.intent_id WHERE i.request_id=?", (key,),
        )
    ]
    _mark_automation_sources_unavailable(
        db, selected, updated_at=stamp,
        cause="thread_unfollowed" if kind == "unfollow" else "source_unavailable",
    )
    return outcome(db, key, kind=kind, fingerprint=fingerprint), True


class _OperationOwner:
    def __init__(self):
        raise TypeError("Runtime operation authority is minted by its acquiring scope")

    def require(self, path):
        if (
            getattr(self, "_identity", None) is not self
            or not getattr(self, "live", False)
            or self.execution != (os.getpid(), threading.get_ident())
            or self.path != Path(path).resolve()
        ):
            raise RuntimeError("A live runtime operation owner is required")

    @contextmanager
    def acceptance(self):
        from . import source_locks

        self.require(self.path)
        if source_locks.source_context_active():
            raise OperationLockBusy("Source-lock protocol is being selected")
        if self._segment is not None:
            raise RuntimeError("Runtime operation already has an acceptance segment")
        with ExitStack() as guard:
            guard.enter_context(source_locks.protocol_guard(
                source_locks.selection_path(self.database_path),
                "Source-lock protocol is being selected",
                timeout_seconds=source_locks.SOURCE_LOCK_WAIT_SECONDS,
            ))
            capability = object.__new__(_RuntimeAcceptance)
            capability._identity = capability
            capability.operation = self
            capability.path = self.path
            capability.execution = self.execution
            capability.live = True
            capability._transaction = None
            capability._guard = guard
            self._segment = capability
            try:
                yield capability
            finally:
                capability.live = False
                self._segment = None


class _RuntimeAcceptance:
    def __init__(self):
        raise TypeError("Runtime acceptance authority is minted by its acquiring scope")

    def require(self, path):
        if (
            getattr(self, "_identity", None) is not self
            or not getattr(self, "live", False)
            or self.execution != (os.getpid(), threading.get_ident())
            or self.path != Path(path).resolve()
        ):
            raise RuntimeError("A live runtime acceptance capability is required")
        self.operation.require(self.path)

    @contextmanager
    def transaction(self, store):
        self.require(store.path)
        if self._transaction is not None:
            raise RuntimeError("Runtime acceptance already has an open transaction")
        transaction = None
        try:
            with store.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                transaction = object.__new__(_RuntimeTransaction)
                transaction._identity = transaction
                transaction.scope = self
                transaction.db = db
                transaction.live = True
                self._transaction = transaction
                db._removal_transaction = transaction
                yield db
        finally:
            if transaction is not None:
                transaction._invalidate()
            self._transaction = None

    def finish_acceptance(self):
        self.require(self.path)
        if self._transaction is not None:
            raise RuntimeError("Cannot finish runtime acceptance inside its transaction")
        self.live = False
        self._guard.close()


class _RuntimeTransaction:
    def __init__(self):
        raise TypeError("Runtime transaction authority belongs to its acquiring scope")

    def _invalidate(self):
        self.live = False

    def require(self, db):
        if getattr(self, "_identity", None) is not self:
            raise RuntimeError("Removal acceptance requires its guarded write transaction")
        self.scope.require(self.scope.path)
        if (
            not self.live or self.db is not db or self.scope._transaction is not self
            or getattr(db, "_removal_transaction", None) is not self or not db.in_transaction
        ):
            raise RuntimeError("Removal acceptance requires its guarded write transaction")
        main = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        if Path(main).resolve() != self.scope.path:
            raise RuntimeError("Runtime acceptance belongs to another database")


def require_operation_owner(operation, path):
    if type(operation) is not _OperationOwner:
        raise RuntimeError("A live runtime operation owner is required")
    operation.require(path)


def require_runtime_acceptance(capability, path):
    if type(capability) is not _RuntimeAcceptance:
        raise RuntimeError("A live runtime acceptance capability is required")
    capability.require(path)


@contextmanager
def operation_scope(
    database_path, *, busy_message="Another watcher operation is already running",
):
    """One native operation acquisition; acceptance segments are explicit."""
    from . import source_locks

    if source_locks.source_context_active():
        raise OperationLockBusy("Source-lock protocol is being selected")
    database_path = Path(database_path).absolute()
    with connect_operation_lock(
        source_locks.operation_lock_path(database_path),
        busy_message,
    ):
        owner = object.__new__(_OperationOwner)
        owner._identity = owner
        owner.path = database_path.resolve()
        owner.database_path = database_path
        owner.execution = (os.getpid(), threading.get_ident())
        owner.live = True
        owner._segment = None
        try:
            yield owner
        finally:
            owner.live = False


@contextmanager
def acceptance_scope(store):
    """The public single-acceptance entry uses the same operation owner."""
    with operation_scope(store.path) as operation, operation.acceptance() as acceptance:
        yield acceptance


def accept(store, key, kind, parameters, *, now, acceptance):
    """Use the entry's explicit native authority, then existing completion."""
    require_runtime_acceptance(acceptance, store.path)
    fingerprint = request_hash(kind, parameters)
    with acceptance.transaction(store) as db:
        result, created = _accept_in_transaction(
            db, key, kind, parameters, None, now=now, authority=db._removal_transaction,
        )
    # Invalidate acceptance before releasing its guard. The operation lock stays
    # with the acquiring scope while unchanged source completion takes its locks.
    acceptance.finish_acceptance()
    if not created:
        return result
    resume(store, now=now)
    with store.connection() as db:
        return outcome(db, key, kind=kind, fingerprint=fingerprint)


def convert_saved_unfollow(db, migration_owner, *, now):
    """Represent retained pre-36 unfollowed bodies in the upgrade snapshot."""
    from . import thread_migration
    from .db import _followed_message_sql

    thread_migration.require_migration_owner(migration_owner, db)
    candidates = [r[0] for r in db.execute(
        f"""SELECT m.message_id FROM messages m
        WHERE NOT EXISTS (SELECT 1 FROM thread_follow f
            WHERE {_followed_message_sql("m")}) AND (
            EXISTS(SELECT 1 FROM message_bodies b WHERE b.message_id=m.message_id)
            OR EXISTS(SELECT 1 FROM message_body_unavailable b WHERE b.message_id=m.message_id))
        ORDER BY m.message_id"""
    )]
    accept_unfollow_units(db, candidates, now=now, authority=migration_owner)


def accept_unfollow_units(db, candidates, *, now, authority):
    """One retained-content selection and issuer for derived/migration unfollow."""
    from .config import MAX_RETENTION_DAYS
    from .db import _followed_message_sql, _logical_unit

    selected = {}
    for message_id in candidates:
        unit = _logical_unit(db, message_id)
        if unit is None or unit.rows in selected:
            continue
        row = db.execute(
            "SELECT COALESCE(logical_of,message_id) FROM messages WHERE message_id=?",
            (message_id,),
        ).fetchone()
        canonical = row[0]
        if db.execute(
            f"""SELECT 1 FROM messages m JOIN thread_follow f
            ON {_followed_message_sql("m")} WHERE m.message_id=?""",
            (canonical,),
        ).fetchone():
            continue
        if any(not CONTENT.message_available(db, row_id) for row_id in unit.rows):
            continue
        if not db.execute(
            "SELECT 1 FROM message_bodies WHERE message_id IN (SELECT value FROM json_each(?)) "
            "UNION ALL SELECT 1 FROM message_body_unavailable "
            "WHERE message_id IN (SELECT value FROM json_each(?)) LIMIT 1",
            (json.dumps(unit.rows), json.dumps(unit.rows)),
        ).fetchone():
            continue
        selected[unit.rows] = message_id
    if not selected:
        return None
    if authority is None:
        raise RuntimeError("Fresh unfollow requires its guarded write transaction")
    parameters = {"message_ids": sorted(selected.values())}
    key = _issue_key(db, "unfollow", parameters, retention_days=MAX_RETENTION_DAYS, now=now)
    _accept_in_transaction(
        db, key, "unfollow", parameters, selected.values(), now=now, authority=authority,
    )
    return key


def resume(store, *, now=None):
    """One physical completion owner; caller holds the existing operation lock."""
    from .db import (
        SOURCE_CLEANUP_LOCK_BATCH_SIZE,
        _message_suppression_key,
        _purge_expired_automation_tombstones,
        _suppression_expiry,
    )

    now = (now or datetime.now(UTC)).astimezone(UTC)
    stamp = now.isoformat()
    with store.connection() as db:
        units = {}
        for intent_id, logical_id, message_id in db.execute(
            "SELECT intent_id,logical_target_id,message_id FROM message_removal_targets "
            "WHERE state='pending' ORDER BY intent_id,logical_target_id,message_id",
        ):
            units.setdefault((intent_id, logical_id), []).append(message_id)
    keys = list(units)
    for offset in range(0, len(keys), SOURCE_CLEANUP_LOCK_BATCH_SIZE):
        initial = keys[offset : offset + SOURCE_CLEANUP_LOCK_BATCH_SIZE]
        for chunk, ids in store._source_cleanup_groups({key: units[key] for key in initial}):
            try:
                with store._source_cleanup_locks(ids) as acquired, store.connection() as db:
                    if not acquired:
                        continue
                    db.execute("BEGIN IMMEDIATE")
                    for intent_id, logical_id in chunk:
                        intent = db.execute(
                            "SELECT * FROM message_removal_intents WHERE intent_id=?", (intent_id,)
                        ).fetchone()
                        targets = db.execute(
                            "SELECT * FROM message_removal_targets "
                            "WHERE intent_id=? AND logical_target_id=? "
                            "AND state='pending'",
                            (intent_id, logical_id),
                        ).fetchall()
                        if not targets:
                            continue
                        if intent["kind"] != "unfollow":
                            for frozen in dict.fromkeys(
                                t["source_identities_json"] for t in targets
                            ):
                                for source in json.loads(frozen):
                                    db.execute(
                                        "INSERT INTO suppressed_messages VALUES(?,?,?,?) "
                                        "ON CONFLICT(provider,account_id,message_key) "
                                        "DO UPDATE SET expires_at=excluded.expires_at",
                                        (
                                            source["provider"],
                                            source["account_id"],
                                            _message_suppression_key(
                                                source["provider"],
                                                source["account_id"],
                                                source["provider_message_id"],
                                                source["mailbox_identity_key"],
                                            ),
                                            _suppression_expiry(source["received_at"], now),
                                        ),
                                    )
                        for target in targets:
                            row = db.execute(
                                "SELECT * FROM messages WHERE message_id=? "
                                "AND provider=? AND account_id=? "
                                "AND mailbox_identity_key IS ? AND provider_message_id=?",
                                (
                                    target["message_id"],
                                    target["provider"],
                                    target["account_id"],
                                    target["stored_identity_key"],
                                    target["provider_message_id"],
                                ),
                            ).fetchone()
                            if row is None:
                                continue
                            if intent["kind"] == "unfollow":
                                for table in ("message_bodies", "message_body_unavailable"):
                                    db.execute(
                                        f"DELETE FROM {table} WHERE message_id=?",
                                        (row["message_id"],),
                                    )
                            else:
                                db.execute(
                                    "DELETE FROM messages WHERE message_id=?", (row["message_id"],),
                                )
                        if intent["kind"] != "unfollow":
                            _purge_expired_automation_tombstones(db, now=stamp)
                        db.execute(
                            "UPDATE message_removal_targets SET state='completed',settled_at=? "
                            "WHERE intent_id=? AND logical_target_id=? AND state='pending'",
                            (stamp, intent_id, logical_id),
                        )
                        completed = db.execute(
                            "SELECT COUNT(DISTINCT logical_target_id) FROM message_removal_targets "
                            "WHERE intent_id=? AND state='completed'",
                            (intent_id,),
                        ).fetchone()[0]
                        settled = completed == intent["requested_count"]
                        db.execute(
                            "UPDATE message_removal_intents "
                            "SET completed_count=?,state=?,settled_at=? "
                            "WHERE intent_id=?",
                            (
                                completed,
                                "completed" if settled else "pending",
                                stamp if settled else None,
                                intent_id,
                            ),
                        )
            except OperationLockBusy:
                # A still-active source owns its bytes; keep its receipt/barrier.
                continue
