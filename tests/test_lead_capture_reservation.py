import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_automation_rules import (
    MAILBOX_IDENTITY_KEY,
    exact_sender_admission,
    initialized_store,
)
from test_config import write_config
from test_lead_raw_capture import RAW, SOURCE_ID, _body, _Response
from test_lead_raw_capture import capture as capture

from eom_email_watcher import engine_api
from eom_email_watcher.automation.lead_capture import (
    LeadBodyRule,
    LeadCaptureTarget,
    LeadCaptureUnavailable,
    LeadReservation,
)
from eom_email_watcher.automation.rules import RuleValidationError, parse_rule_definition
from eom_email_watcher.config import add_sender, load_config, remove_sender
from eom_email_watcher.db import Store

SENDER = "forms@example.test"
RECEIVER_PIN = "715ec9dd935c98365a4c65b1c511fe019f147445"
MESSAGE_ID = "local-synthetic-message"


@pytest.fixture(autouse=True)
def isolated_config_state(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "config-state"))


def body_rule(route_digest="a" * 64) -> LeadBodyRule:
    return LeadBodyRule(
        name="Synthetic form notification",
        provider="gmail",
        account_id="gmail-default",
        mailbox_identity_key=MAILBOX_IDENTITY_KEY,
        sender=SENDER,
        route_digest=route_digest,
    )


def test_internal_body_rule_uses_existing_rule_store(tmp_path: Path) -> None:
    store = initialized_store(tmp_path)
    rule = store.put_automation_rule(body_rule())
    assert rule.summary.valid
    assert store.automation_rule(rule.summary.rule_id).definition == body_rule().model_dump()
    with pytest.raises(RuleValidationError):
        parse_rule_definition(body_rule().model_dump())
    with pytest.raises(RuleValidationError):
        store.put_automation_rule(body_rule().model_dump())


def target_for(route_digest):
    return LeadCaptureTarget(
        host_id=uuid4(),
        organization_id=uuid4(),
        namespace_id=uuid4(),
        enrolled_machine_id=uuid4(),
        proof_reference=uuid4(),
        policy_id=uuid4(),
        policy_version=1,
        route_digest=route_digest,
    )


def selected_message(tmp_path, target=None, *, physical_id=SOURCE_ID):
    target = target or target_for("a" * 64)
    store = initialized_store(tmp_path)
    rule = store.put_automation_rule(body_rule(target.route_digest))
    assert store.add_message(
        message_id=MESSAGE_ID,
        provider="gmail",
        account_id="gmail-default",
        provider_message_id=physical_id,
        mailbox_identity_key=MAILBOX_IDENTITY_KEY,
        thread_id=None,
        sender=SENDER,
        sender_name=None,
        subject="Synthetic form",
        received_at=datetime.now(UTC).isoformat(),
        admission=exact_sender_admission(SENDER, None, MAILBOX_IDENTITY_KEY),
    )
    arguments = {
        "message_id": MESSAGE_ID,
        "rule_id": rule.summary.rule_id,
        "rule_version": rule.summary.version,
        "target": target,
    }
    return store, arguments


def queue_body(tmp_path, target=None, *, physical_id=SOURCE_ID):
    store, arguments = selected_message(tmp_path, target, physical_id=physical_id)
    fire_id = store.admit_lead_body(**arguments)
    assert store.admit_lead_body(**arguments) == fire_id
    assert len(store.automation_fire_attempts(fire_id)) == 1
    assert store.automation_fires_in_states(("pending_dispatch",)) == ()
    reopened = Store(store.path)
    reopened.initialize()
    config_path = tmp_path / "lead-config.toml"
    write_config(config_path, include_sender=False)
    add_sender(config_path, SENDER)
    runtime = SimpleNamespace(store=reopened, config=load_config(config_path))
    return runtime, fire_id


class RecordingAdapter:
    def __init__(self, runtime, fire_id, capture):
        self.runtime = runtime
        self.fire_id = fire_id
        self.read, self.requests, self.streams = capture
        self.prepared = []
        self.observed = []
        self.captured = []

    def prepare(self, intent, remaining):
        assert remaining() > 0
        assert self.runtime.store.lead_capture_intent(self.fire_id) == (intent, False)
        self.prepared.append(intent)
        return LeadReservation(intent, 1, intent.created_at + timedelta(minutes=1))

    def observe(self, reservation, remaining):
        assert remaining() > 0
        self.observed.append(reservation)
        return reservation

    def status(self, recovery, remaining):
        assert recovery.upload is None
        raise LeadCaptureUnavailable("reservation-only fixture")

    def capture(self, intent, remaining):
        assert self.runtime.store.lead_capture_intent(self.fire_id) == (intent, True)
        with self.runtime.store.connection() as db:
            row = db.execute(
                """SELECT fence_generation, reservation_expires_at, capture_started_at
                FROM lead_capture_intents WHERE fire_id=?""",
                (self.fire_id,),
            ).fetchone()
            assert row["fence_generation"] == 1
            assert datetime.fromisoformat(row["capture_started_at"]) < datetime.fromisoformat(
                row["reservation_expires_at"]
            )
            assert db.execute("SELECT COUNT(*) FROM message_attachments").fetchone()[0] == 0
        captured = self.read(_Response(_body()), remaining_timeout=remaining)
        self.captured.append(captured.raw)


def test_dispatch_records_reservation_before_one_raw_read(tmp_path, capture):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    engine_api._dispatch_automation_fires(runtime, limit=1)
    assert adapter.requests == []
    assert runtime.store.automation_fire(fire_id).state == "pending_dispatch"
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    runtime.store = Store(runtime.store.path)
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert adapter.captured == [RAW]
    assert len(adapter.requests) == len(adapter.streams) == len(adapter.prepared) == 1
    assert RAW not in runtime.store.path.read_bytes()


@pytest.mark.parametrize(
    "change",
    [
        "denied",
        "uncertain",
        "intent",
        "invalid-fence",
        "naive-expiry",
        "expired",
        "fence",
        "until",
        "mailbox",
        "rule",
        "prepare-id",
    ],
)
def test_authority_changes_during_prepare_prevent_raw_read(tmp_path, capture, change):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    prepare = adapter.prepare
    observe = adapter.observe

    def changed_prepare(intent, remaining):
        result = prepare(intent, remaining)
        if change in {"denied", "uncertain"}:
            raise LeadCaptureUnavailable(change)
        if change == "intent":
            return replace(result, intent=intent.model_copy(update={"handoff_id": uuid4()}))
        if change == "invalid-fence":
            return replace(result, fence_generation=0)
        if change == "naive-expiry":
            return replace(result, expires_at=result.expires_at.replace(tzinfo=None))
        if change == "expired":
            return replace(result, expires_at=datetime.now(UTC) - timedelta(seconds=1))
        if change == "prepare-id":
            fire = runtime.store.automation_fire(fire_id)
            with runtime.store.connection() as db:
                db.execute(
                    """INSERT INTO automation_fire_attempts
                    (fire_id, attempt_no, dispatch_request_id, created_at) VALUES (?, 2, ?, ?)""",
                    (fire_id, str(uuid4()), datetime.now(UTC).isoformat()),
                )
                db.execute(
                    "UPDATE automation_fires SET current_attempt_no=2 WHERE fire_id=?",
                    (fire.fire_id,),
                )
        return result

    def changed_observe(reservation, remaining):
        result = observe(reservation, remaining)
        if change == "fence":
            return replace(result, fence_generation=2)
        if change == "until":
            return replace(result, expires_at=result.expires_at + timedelta(minutes=1))
        if change == "mailbox":
            runtime.store.reconcile_mailbox_identity(
                "gmail", "gmail-default", "b" * 64, legacy_status="replacement"
            )
        if change == "rule":
            intent = reservation.intent
            runtime.store.set_automation_rule_enabled(
                str(intent.rule_id), intent.rule_version, False
            )
        return result

    adapter.prepare = changed_prepare
    adapter.observe = changed_observe
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert len(adapter.prepared) == 1
    assert adapter.requests == adapter.streams == adapter.captured == []
    assert runtime.store.lead_capture_intent(fire_id)[1] is False
    if change in {"denied", "uncertain", "intent", "invalid-fence", "naive-expiry", "expired"}:
        assert adapter.observed == []


def test_uncertain_prepare_reopens_and_retries_exact_request(tmp_path, capture):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    prepare = adapter.prepare

    def lose_first_ack(intent, remaining):
        result = prepare(intent, remaining)
        if len(adapter.prepared) == 1:
            raise LeadCaptureUnavailable("synthetic loss of prepare acknowledgement")
        return result

    adapter.prepare = lose_first_ack
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert adapter.captured == []
    runtime.store = Store(runtime.store.path)
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert adapter.prepared[0] == adapter.prepared[1]
    assert adapter.captured == [RAW]


def test_queue_claim_is_single_start_across_connections(tmp_path):
    runtime, fire_id = queue_body(tmp_path)
    store = runtime.store
    fire = store.automation_fire(fire_id)
    intent, _ = store.lead_capture_intent(fire_id)
    reservation = LeadReservation(intent, 1, datetime.now(UTC) + timedelta(minutes=1))

    def start():
        try:
            Store(store.path).begin_lead_capture(
                fire, reservation, current_time=lambda: datetime.now(UTC)
            )
        except LeadCaptureUnavailable:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: start(), range(2))) == [False, True]


def test_expiry_while_claiming_keeps_capture_unstarted(tmp_path):
    runtime, fire_id = queue_body(tmp_path)
    fire = runtime.store.automation_fire(fire_id)
    intent, _ = runtime.store.lead_capture_intent(fire_id)
    expiry = datetime.now(UTC)
    reservation = LeadReservation(intent, 1, expiry)
    with pytest.raises(LeadCaptureUnavailable, match="reservation expired"):
        runtime.store.begin_lead_capture(fire, reservation, current_time=lambda: expiry)
    assert runtime.store.lead_capture_intent(fire_id) == (intent, False)


def test_removed_message_keeps_prepare_reference_and_cannot_recapture(tmp_path, capture):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    intent, _ = runtime.store.lead_capture_intent(fire_id)
    with runtime.store.connection() as db:
        db.execute("DELETE FROM messages WHERE message_id=?", (MESSAGE_ID,))
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert adapter.prepared == adapter.requests == []
    assert runtime.store.lead_capture_intent(fire_id) == (intent, False)
    assert runtime.store.automation_fire_attempts(fire_id)[0].dispatch_request_id == str(
        intent.job_id
    )


@pytest.mark.parametrize("phase", ["before", "prepare", "observe", "claim"])
def test_removed_sender_cannot_start_capture(tmp_path, capture, phase):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    if phase == "before":
        remove_sender(runtime.config.path, SENDER)
    elif phase == "claim":
        original_claim = runtime.store.begin_lead_capture

        def revoke_before_claim(*args, **kwargs):
            remove_sender(runtime.config.path, SENDER)
            return original_claim(*args, **kwargs)

        runtime.store.begin_lead_capture = revoke_before_claim
    else:
        original = getattr(adapter, phase)

        def revoke_after_call(*args):
            result = original(*args)
            remove_sender(runtime.config.path, SENDER)
            return result

        setattr(adapter, phase, revoke_after_call)
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert SENDER not in load_config(runtime.config.path).allowlist
    assert len(adapter.prepared) == int(phase != "before")
    assert adapter.requests == adapter.streams == []
    assert runtime.store.lead_capture_intent(fire_id)[1] is False


def test_unavailable_config_after_observe_refuses_capture(tmp_path, capture):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    original = adapter.observe

    def move_config(reservation, remaining):
        result = original(reservation, remaining)
        path = runtime.config.path
        path.rename(path.with_suffix(".unavailable"))
        return result

    adapter.observe = move_config
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert len(adapter.observed) == 1
    assert adapter.requests == adapter.streams == []
    assert runtime.store.lead_capture_intent(fire_id)[1] is False


def test_unrelated_watchlist_edit_preserves_selected_capture(tmp_path, capture):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    other_sender = "other@example.test"
    add_sender(runtime.config.path, other_sender)
    original = adapter.observe

    def remove_other_sender(reservation, remaining):
        result = original(reservation, remaining)
        remove_sender(runtime.config.path, other_sender)
        return result

    adapter.observe = remove_other_sender
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert adapter.captured == [RAW]


def test_dispatch_budget_expired_during_prepare_does_not_observe_or_capture(
    tmp_path, capture, monkeypatch
):
    runtime, fire_id = queue_body(tmp_path)
    adapter = RecordingAdapter(runtime, fire_id, capture)
    prepare = adapter.prepare
    monotonic_time = 1.0
    monkeypatch.setattr(engine_api, "time", SimpleNamespace(monotonic=lambda: monotonic_time))

    def exhaust_budget(intent, remaining):
        nonlocal monotonic_time
        result = prepare(intent, remaining)
        monotonic_time += 2 * engine_api.AUTOMATION_DISPATCH_PHASE_SECONDS
        return result

    adapter.prepare = exhaust_budget
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert len(adapter.prepared) == 1
    assert adapter.observed == adapter.requests == []
    assert runtime.store.lead_capture_intent(fire_id)[1] is False


def test_body_admission_refuses_other_receiver_route(tmp_path):
    store, arguments = selected_message(tmp_path)
    arguments["target"] = arguments["target"].model_copy(update={"route_digest": "b" * 64})
    with pytest.raises(LeadCaptureUnavailable, match="route changed"):
        store.admit_lead_body(**arguments)
    assert store.automation_fires_for_message(MESSAGE_ID) == []


@pytest.mark.parametrize(
    "field",
    [
        "organization_id", "host_id", "namespace_id", "enrolled_machine_id", "proof_reference",
        "policy_id", "policy_version", "physical_message_id",
    ],
)
def test_readmission_refuses_changed_prepare_identity(tmp_path, field):
    store, arguments = selected_message(tmp_path)
    fire_id = store.admit_lead_body(**arguments)
    fire = store.automation_fire(fire_id)
    intent = store.lead_capture_intent(fire_id)
    attempts = store.automation_fire_attempts(fire_id)
    assert store.admit_lead_body(**arguments) == fire_id
    if field == "physical_message_id":
        with store.connection() as db:
            db.execute(
                "UPDATE messages SET provider_message_id=? WHERE message_id=?",
                ("replacement-synthetic-source", MESSAGE_ID),
            )
    else:
        changed = arguments["target"].model_copy(
            update={field: 2 if field == "policy_version" else uuid4()}
        )
        assert changed.route_digest == arguments["target"].route_digest
        arguments["target"] = changed
    with pytest.raises(LeadCaptureUnavailable, match="prepare identity changed"):
        store.admit_lead_body(**arguments)
    assert store.automation_fires_for_message(MESSAGE_ID) == [fire]
    assert store.lead_capture_intent(fire_id) == intent
    assert store.automation_fire_attempts(fire_id) == attempts


@pytest.mark.integration
@pytest.mark.parametrize("outcome", ["allowed", "quota", "closed", "expired", "lost-ack"])
def test_real_pinned_receiver_reserves_or_refuses_before_raw(tmp_path, capture, outcome):
    if os.environ.get("EW_V1D_RECEIVER_PROOF") != "1":
        pytest.skip("requires the exact V1c receiver checkout in PYTHONPATH")

    import connect_automate
    from connect_automate.lead_intake.auth import SourceTrustSnapshot
    from connect_automate.lead_intake.custody_protocol import (
        PrepareRequest,
        SettleRequest,
        StatusRequest,
        canonical_request,
        parse_untrusted_request,
    )
    from connect_automate.lead_intake.custody_store import SourceCustodyStore
    from connect_automate.lead_intake.source_store import SourceStore, SourceStoreConflict
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    receiver_root = Path(connect_automate.__file__).resolve().parents[2]
    pin = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=receiver_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert pin == RECEIVER_PIN
    print(f"V1c receiver source {pin}")
    route = {
        "provider_app_id": "connect-automate",
        "provider_instance_id": str(uuid4()),
        "provider_app_version": "0.1.0",
        "capability_id": "lead.source.custody",
        "capability_version": "1.0",
        "pack_id": str(uuid4()),
        "pack_version": 1,
        "binding": "inbox",
    }
    route_digest = hashlib.sha256(
        json.dumps(route, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    target = target_for(route_digest)
    runtime, fire_id = queue_body(tmp_path, target)
    root = tmp_path / "receiver"
    root.mkdir(mode=0o700)
    if os.name == "nt":
        from connect_automate.connect_windows import _protect_windows_directory

        _protect_windows_directory(root)
    source = SourceStore(
        root / "custody.sqlite3",
        private_root=root,
        host_id=str(target.host_id),
        organization_id=str(target.organization_id),
    )

    def instant(time):
        return time.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    now = datetime.now(UTC)
    public_key = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    source.initialize(
        SourceTrustSnapshot.model_validate(
            {
                "version": "1.0",
                "host_id": str(target.host_id),
                "organization_id": str(target.organization_id),
                "generation": 1,
                "key_grants": [
                    {
                        "key_id": str(uuid4()),
                        "namespace_id": str(target.namespace_id),
                        "public_key": public_key,
                        "status": "active",
                        "valid_from": instant(now - timedelta(minutes=1)),
                        "valid_until": instant(now + timedelta(minutes=5)),
                        "mailboxes": [["gmail", "gmail-default", MAILBOX_IDENTITY_KEY]],
                        "retention_policies": [[str(target.policy_id), target.policy_version]],
                    }
                ],
                "retention_policies": [
                    {
                        "policy_id": str(target.policy_id),
                        "policy_version": target.policy_version,
                        "max_recovery_seconds": 3600,
                    }
                ],
            }
        )
    )
    receiver_time = now
    custody = SourceCustodyStore(
        source,
        expected_incarnation=source.read_incarnation(),
        max_handoffs=1 if outcome == "quota" else 2,
        max_mutation_records=6,
        max_reservation_seconds=120,
        clock=lambda: receiver_time,
    )

    class LocalReceiver(RecordingAdapter):
        def request_for(self, intent):
            assert intent.target == target
            return PrepareRequest.model_validate(
                {
                    "schema_version": "1.0",
                    "operation": "prepare",
                    "handoff_id": str(intent.handoff_id),
                    "control_id": str(intent.control_id),
                    "job_id": str(intent.job_id),
                    "scope": {
                        "host_id": str(target.host_id),
                        "organization_id": str(target.organization_id),
                        "namespace_id": str(target.namespace_id),
                        "event_id": str(intent.receiver_event_id),
                        "route_digest": route_digest,
                    },
                    "enrolled_machine_id": str(target.enrolled_machine_id),
                    "proof_reference": str(target.proof_reference),
                    "expected_fence_generation": None,
                    "payload": {
                        "source": {
                            "namespace_id": str(target.namespace_id),
                            "provider": intent.rule.provider,
                            "account_id": intent.rule.account_id,
                            "mailbox_identity_key": intent.rule.mailbox_identity_key,
                            "message_id": intent.physical_message_id,
                        },
                        "watcher_event_id": intent.watcher_event_id,
                        "rule_id": str(intent.rule_id),
                        "rule_version": intent.rule_version,
                        "policy_id": str(target.policy_id),
                        "policy_version": target.policy_version,
                        "route": route,
                    },
                }
            )

        def prepare(self, intent, remaining):
            nonlocal receiver_time
            limit = instant(super().prepare(intent, remaining).expires_at)
            request = parse_untrusted_request(canonical_request(self.request_for(intent)))
            try:
                facts = custody.register_intent(request, reservation_expires_at=limit)
            except SourceStoreConflict:
                raise LeadCaptureUnavailable("receiver prepare quota refused") from None
            assert facts.handoff_id == request.handoff_id
            assert facts.scope == request.scope
            if outcome == "lost-ack" and len(self.prepared) == 1:
                raise LeadCaptureUnavailable("receiver committed, acknowledgement was lost")
            if outcome == "closed":
                custody.close_admission(self.operation_for(request, SettleRequest, "settle", 1))
            if outcome == "expired":
                receiver_time = datetime.fromisoformat(limit)
            return LeadReservation(intent, facts.fence_generation, datetime.fromisoformat(limit))

        def operation_for(self, prepared, model, operation, fence_generation):
            value = prepared.model_dump(
                exclude={"operation", "payload", "expected_fence_generation"}
            )
            return model.model_validate(
                {
                    **value,
                    "operation": operation,
                    "control_id": str(uuid4()),
                    "job_id": str(uuid4()),
                    "expected_fence_generation": fence_generation,
                    "payload": {"capture": None},
                }
            )

        def observe(self, reservation, remaining):
            remaining()
            prepared = self.request_for(reservation.intent)
            status = self.operation_for(
                prepared, StatusRequest, "status", reservation.fence_generation
            )
            facts = custody.observe_status(request=status)
            if (
                facts is None
                or facts.namespace_retired
                or facts.custody.closed
                or facts.custody.capture is not None
                or datetime.fromisoformat(facts.observed_at)
                >= datetime.fromisoformat(facts.reservation_expires_at)
            ):
                raise LeadCaptureUnavailable("receiver has no current open reservation")
            return LeadReservation(
                reservation.intent,
                facts.custody.fence_generation,
                datetime.fromisoformat(facts.reservation_expires_at),
            )

    adapter = LocalReceiver(runtime, fire_id, capture)
    intent, _ = runtime.store.lead_capture_intent(fire_id)
    other = intent.model_copy(
        update={
            "handoff_id": uuid4(),
            "control_id": uuid4(),
            "job_id": uuid4(),
            "receiver_event_id": uuid4(),
            "physical_message_id": "other-synthetic-source",
        }
    )
    custody.register_intent(
        adapter.request_for(other), reservation_expires_at=instant(now + timedelta(minutes=1))
    )
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert len(adapter.prepared) == 1
    if outcome == "lost-ack":
        assert adapter.requests == []
        runtime.store = Store(runtime.store.path)
        engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
        assert adapter.prepared == [intent, intent]
    allowed = outcome in {"allowed", "lost-ack"}
    assert adapter.captured == ([RAW] if allowed else [])
    assert len(adapter.requests) == len(adapter.streams) == int(allowed)
