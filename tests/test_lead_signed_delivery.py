"""Offline Email Watcher to Automate proof with transient signed form bytes."""

import base64
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from sqlite3 import IntegrityError
from sqlite3 import connect as sqlite_connect
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from test_automation_rules import exact_sender_admission
from test_lead_capture_reservation import (
    MAILBOX_IDENTITY_KEY,
    RECEIVER_PIN,
    queue_body,
    target_for,
)
from test_lead_form import BODY, FIXTURE, FixtureResolver, wire_message
from test_lead_form import signing as signing
from test_lead_raw_capture import _body, _Response
from test_lead_raw_capture import capture as capture

from eom_email_watcher import engine_api, removal
from eom_email_watcher.automation.lead_capture import (
    LeadCaptureUnavailable,
    LeadDeliveryReceipt,
    LeadObservation,
    LeadReservation,
    LeadUploadReference,
)
from eom_email_watcher.automation.lead_form import verify_lead_form
from eom_email_watcher.config import exact_sender_selector_id
from eom_email_watcher.db import Store

MEDIA_TYPE = "application/json"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def instant(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parts(intent):
    target = intent.target
    scope = {
        "host_id": str(target.host_id),
        "organization_id": str(target.organization_id),
        "namespace_id": str(target.namespace_id),
        "event_id": str(intent.receiver_event_id),
        "route_digest": target.route_digest,
    }
    source = {
        "namespace_id": scope["namespace_id"],
        "provider": intent.rule.provider,
        "account_id": intent.rule.account_id,
        "mailbox_identity_key": intent.rule.mailbox_identity_key,
        "message_id": intent.physical_message_id,
    }
    return scope, source


def prepare_request(intent, route):
    from connect_automate.lead_intake.custody_protocol import PrepareRequest

    scope, source = parts(intent)
    return PrepareRequest.model_validate(
        {
            "schema_version": "1.0",
            "operation": "prepare",
            "handoff_id": str(intent.handoff_id),
            "job_id": str(intent.job_id),
            "control_id": str(intent.control_id),
            "scope": scope,
            "enrolled_machine_id": str(intent.target.enrolled_machine_id),
            "proof_reference": str(intent.target.proof_reference),
            "expected_fence_generation": None,
            "payload": {
                "source": source,
                "watcher_event_id": intent.watcher_event_id,
                "rule_id": str(intent.rule_id),
                "rule_version": intent.rule_version,
                "policy_id": str(intent.target.policy_id),
                "policy_version": intent.target.policy_version,
                "route": route,
            },
        }
    )


def signed_source(intent, form, signer, key_id, snapshot_id, captured_at, deadline):
    from connect_automate.lead_intake.auth import source_signing_bytes
    from connect_automate.lead_intake.source import (
        UntrustedSource,
        canonical_source,
        payload_digest,
    )

    scope, source = parts(intent)
    authorization = {
        "host_id": scope["host_id"],
        "key_id": str(key_id),
        "signature": base64.urlsafe_b64encode(bytes(64)).decode().rstrip("="),
    }
    value = {
        "authorization": authorization,
        "payload": {
            "schema": "lead.source.admission",
            "schema_version": "2.0",
            "organization_id": scope["organization_id"],
            "event_id": scope["event_id"],
            "watcher_event_id": intent.watcher_event_id,
            "occurred_at": instant(captured_at),
            "source": source,
            "trigger": {
                "rule_id": str(intent.rule_id),
                "rule_version": intent.rule_version,
                "admission_kind": "exact_sender",
                "selector_id": exact_sender_selector_id(intent.rule.sender),
                "input_kind": "message_body",
                "part_id": "body",
            },
            "snapshot": {
                "snapshot_id": str(snapshot_id),
                "representation": "exact-mime-part",
                "template_id": "synthetic-form-v1",
                "captured_at": instant(captured_at),
                "part": {
                    "part_id": form.part_id,
                    "media_type": "text/plain",
                    "charset": "utf-8",
                    "content_base64": base64.b64encode(form.body).decode("ascii"),
                    "sha256": form.body_sha256,
                    "source_owner_evidence": {
                        "raw_message_sha256": form.raw_sha256,
                        "signing_domain": form.signing_domain,
                        "signing_selector": form.signing_selector,
                    },
                },
                "attachments": {"count": 0, "processing": "not_processed"},
            },
            "retention": {
                "policy_id": str(intent.target.policy_id),
                "policy_version": intent.target.policy_version,
                "recovery_deadline": instant(deadline),
            },
        },
    }
    preimage = source_signing_bytes(UntrustedSource.model_validate(value))
    signature = signer.sign(preimage)
    authorization["signature"] = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    signed = UntrustedSource.model_validate(value)
    return canonical_source(signed), payload_digest(signed)


def delivery_request(intent, reference, operation):
    from connect_automate.lead_intake.custody_protocol import (
        ResumeRequest,
        UploadRequest,
        canonical_request,
        parse_untrusted_request,
    )

    scope, _ = parts(intent)
    model = UploadRequest if operation == "upload" else ResumeRequest
    request = model.model_validate(
        {
            "schema_version": "1.0",
            "operation": operation,
            "handoff_id": str(intent.handoff_id),
            "job_id": str(reference.job_id),
            "control_id": str(reference.control_id),
            "scope": scope,
            "enrolled_machine_id": str(intent.target.enrolled_machine_id),
            "proof_reference": str(intent.target.proof_reference),
            "expected_fence_generation": reference.fence_generation,
            "payload": {
                "capture": {
                    "snapshot_id": str(reference.snapshot_id),
                    "captured_at": instant(reference.captured_at),
                    "recovery_deadline": instant(reference.recovery_deadline),
                    "artifact_size": reference.artifact_size,
                    "envelope_sha256": reference.envelope_sha256,
                    "payload_digest": reference.payload_digest,
                },
            },
        }
    )
    return parse_untrusted_request(canonical_request(request))


@pytest.fixture
def receiver(tmp_path, monkeypatch):
    if os.environ.get("EW_V1D_RECEIVER_PROOF") != "1":
        pytest.skip("requires the pinned V1c receiver checkout in PYTHONPATH")

    import connect_automate

    root = Path(connect_automate.__file__).resolve().parents[2]
    pin = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert pin == RECEIVER_PIN
    monkeypatch.syspath_prepend(str(root / "tests"))

    from connect_automate import connect
    from connect_automate.automate import AdapterRegistry, PackRuntime
    from connect_automate.automate.store import WorkflowStore
    from connect_automate.lead_intake.auth import SourceTrustSnapshot
    from connect_automate.lead_intake.custody_handoff import _CustodyHandoff
    from connect_automate.lead_intake.custody_store import SourceCustodyStore
    from connect_automate.lead_intake.form_record import _LeadStore
    from connect_automate.lead_intake.source import MAX_SOURCE_BYTES
    from connect_automate.lead_intake.source_store import SourceStore
    from test_automate_runtime import NOW as PACK_NOW
    from test_automate_runtime import (
        PACK_ID,
        SUBJECT,
        _envelope,
        _grant_bytes,
        _licensed_host,
        _pack_keys,
    )
    from test_lead_receipt_vocabulary import workflow

    route = {
        "provider_app_id": "connect-automate",
        "provider_instance_id": str(uuid4()),
        "provider_app_version": "0.1.0",
        "capability_id": "lead.source.custody",
        "capability_version": "1.0",
        "pack_id": PACK_ID,
        "pack_version": 1,
        "binding": "inbox",
    }
    capability = connect.DiscoveredCapability(
        protocol_version=2,
        base_url="http://127.0.0.1:1/",
        token="fixture-only",
        app_id=route["provider_app_id"],
        app_name="Synthetic receiver",
        app_version=route["provider_app_version"],
        instance_id=route["provider_instance_id"],
        capability_id=route["capability_id"],
        capability_version=route["capability_version"],
        action_label="Receive synthetic lead",
        action_description="In-process proof",
        accepts=(connect.AcceptedArtifactType(MEDIA_TYPE, MAX_SOURCE_BYTES),),
        produces=(MEDIA_TYPE,),
        parameters=(),
        external_effects=False,
        confirmation_required=False,
    )
    target = target_for(hashlib.sha256(canonical(route)).hexdigest())
    sender = tmp_path / "sender"
    sender.mkdir(mode=0o700)
    monkeypatch.setenv("STATE_DIRECTORY", str(sender / "config-state"))
    runtime, fire_id = queue_body(sender, target)
    private = tmp_path / "receiver"
    private.mkdir(mode=0o700)
    if os.name == "nt":
        from connect_automate.connect_windows import _protect_windows_directory

        _protect_windows_directory(private)

    signer = Ed25519PrivateKey.generate()
    key_id = uuid4()
    publisher = Ed25519PrivateKey.generate()
    grant = Ed25519PrivateKey.generate()
    pack_bytes = _envelope(
        publisher,
        canonical(
            {"format_version": 2, "pack_id": PACK_ID, "pack_version": 1, "workflow": workflow()}
        ),
    )
    grant_bytes = _grant_bytes(grant)
    host = _licensed_host(private)
    scope_fields = {
        "host_id": str(target.host_id),
        "organization_id": str(target.organization_id),
    }
    namespace = str(target.namespace_id)
    owner_id = str(uuid4())
    now = datetime.now(UTC)

    def current_time():
        return datetime.now(UTC)

    def open_receiver(*, initialize=False, clock=current_time):
        source = SourceStore(private / "custody.sqlite3", private_root=private, **scope_fields)
        leads = _LeadStore(
            private / "leads.sqlite3", private_root=private, owner_id=owner_id, **scope_fields
        )
        store = WorkflowStore(private / "workflow.sqlite3")
        if initialize:
            source.initialize(
                SourceTrustSnapshot.model_validate(
                    {
                        **scope_fields,
                        "version": "1.0",
                        "generation": 1,
                        "key_grants": [
                            {
                                "key_id": str(key_id),
                                "namespace_id": namespace,
                                "public_key": signer.public_key().public_bytes_raw(),
                                "status": "active",
                                "valid_from": instant(now - timedelta(minutes=1)),
                                "valid_until": instant(now + timedelta(minutes=5)),
                                "mailboxes": [["gmail", "gmail-default", MAILBOX_IDENTITY_KEY]],
                                "retention_policies": [
                                    [str(target.policy_id), target.policy_version]
                                ],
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
            leads.initialize()
            store.initialize()

        pack = PackRuntime.load(
            pack_bytes,
            grant_bytes=grant_bytes,
            store=store,
            host=host,
            registry=AdapterRegistry.with_defaults(),
            publisher_keys=_pack_keys(publisher),
            grant_keys=_pack_keys(grant),
            subject=SUBJECT,
            now=PACK_NOW,
            event_bindings={
                "inbox": {
                    "source_kind": "lead.source.received",
                    "source_id": namespace,
                    "scope": canonical({**scope_fields, "namespace_id": namespace}).decode(),
                },
            },
        )
        custody = SourceCustodyStore(
            source,
            expected_incarnation=source.read_incarnation(),
            max_handoffs=2,
            max_mutation_records=8,
            max_reservation_seconds=120,
            clock=clock,
        )
        handoff = _CustodyHandoff(
            runtime=pack,
            custody=custody,
            route=route,
            enrolled_machine_id=str(target.enrolled_machine_id),
            clock=clock,
            leads=leads,
        )
        return handoff, store, leads

    return runtime, fire_id, sender, capability, signer, key_id, open_receiver


def completed_job(job, payload):
    stamp = instant(datetime.now(UTC))
    return httpx.Response(
        200,
        json={
            "protocol_version": 2,
            "job_id": job.job_id,
            "capability": {"id": job.capability_id, "version": job.capability_version},
            "provider": {"app_id": job.provider_app_id, "instance_id": job.provider_instance_id},
            "status": "completed",
            "created_at": stamp,
            "updated_at": stamp,
            "input_artifacts": [job.artifact.public_dict()],
            "result": {
                "outputs": [
                    {
                        "artifact_id": str(uuid4()),
                        "media_type": MEDIA_TYPE,
                        "display_name": "receipt.json",
                        "byte_size": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "payload_base64": base64.b64encode(payload).decode("ascii"),
                    }
                ]
            },
        },
    )


def completion(reference: LeadUploadReference, result):
    receipt = result.source_receipt
    assert result.lead.organization_id == receipt.organization_id
    return LeadDeliveryReceipt(
        job_id=reference.job_id,
        organization_id=UUID(receipt.organization_id),
        event_id=UUID(receipt.event_id),
        payload_digest=receipt.payload_digest,
        lead_id=UUID(result.lead.lead_id),
    )


@pytest.mark.integration
@pytest.mark.parametrize(
    "scenario",
    [
        "ack",
        "lost-ack",
        "lost-ack-then-unavailable",
        "before-reference",
        "before-post",
        "bound",
        "settle-lost-ack",
        "settle-retry",
        "post-fence-unknown",
        "upload-wins",
        "remove-before-bind",
        "remove-bound",
        "remove-custody",
        "remove-workflow",
        "remove-lead",
        "remove-both-events",
        "remove-earlier-event",
        "remove-then-new-event",
        "pair-duplicate",
        "pair-independent",
        "pair-original-first",
        "pair-changed-first",
    ],
)
def test_signed_delivery_reopens_to_same_lead(receiver, capture, signing, scenario):
    from connect_automate import connect
    from connect_automate.lead_intake.custody_protocol import (
        SettleRequest,
        StatusRequest,
        canonical_request,
        canonical_status_result_v1_2,
        parse_untrusted_status_result_v1_2,
    )
    from connect_automate.lead_intake.source_store import SourceAuthenticationError

    paired = scenario.startswith("pair-")
    removing = scenario.startswith("remove-")
    two_events = scenario in ("remove-both-events", "remove-earlier-event", "remove-then-new-event")
    lost_ack = scenario != "ack" and not two_events
    interrupted = not removing and scenario not in ("ack", "lost-ack", "lost-ack-then-unavailable")
    phases = []
    settlements = []
    posts = []
    controls = []
    # Only the simulated in-flight receiver can finish a delayed POST.
    in_flight = []
    lookups = []

    runtime, fire_id, sender, capability, signer, key_id, open_receiver = receiver
    read, requests, streams = capture
    sign, public = signing
    signed_wire = sign(wire_message())
    first_handoff, _, _ = open_receiver(initialize=True)
    observed_jobs = []
    receiver_results = []
    recovery_results = []
    prepares = []

    class Adapter:
        def __init__(self, handoff, *, reopened=False, capture_time=None, body=BODY):
            self.body = body
            self.capture_time = capture_time
            self.handoff = handoff
            self.reopened = reopened

        def prepare(self, intent, remaining):
            assert not self.reopened
            remaining()
            self.prepared = prepare_request(intent, self.handoff.route)
            expires = instant(intent.created_at + timedelta(minutes=1))
            facts = self.handoff.custody.register_intent(
                self.prepared, reservation_expires_at=expires
            )
            prepares.append(facts.handoff_id)
            self.reservation = LeadReservation(
                intent, facts.fence_generation, datetime.fromisoformat(expires)
            )
            return self.reservation

        def observe(self, reservation, remaining):
            remaining()
            data = self.prepared.model_dump() | {
                "operation": "status",
                "payload": {"capture": None},
                "expected_fence_generation": reservation.fence_generation,
            }
            facts = self.handoff.custody.observe_status(request=StatusRequest.model_validate(data))
            assert facts is not None and not facts.custody.closed
            assert facts.custody.capture is None
            assert facts.custody.fence_generation == reservation.fence_generation
            return reservation

        def capture(self, intent, remaining):
            assert not self.reopened
            assert runtime.store.lead_capture_intent(fire_id) == (intent, True)
            wire = (
                signed_wire
                if self.body == BODY
                else sign(wire_message(encoded=base64.b64encode(self.body)))
            )
            message = read(
                _Response(_body(wire, id=intent.physical_message_id)),
                message_id=intent.physical_message_id,
                remaining_timeout=remaining,
            )
            form = verify_lead_form(
                message,
                message_id=intent.physical_message_id,
                expected_sender=intent.rule.sender,
                signing_domain=FIXTURE["signing_domain"],
                signing_selector=FIXTURE["signing_selector"],
                resolve_txt=FixtureResolver(public),
                remaining_timeout=remaining,
            )
            assert form.body == self.body
            snapshot_id = uuid4()
            captured = self.capture_time or datetime.now(UTC).replace(microsecond=0)
            deadline = captured + timedelta(minutes=2)
            raw, digest = signed_source(
                intent, form, signer, key_id, snapshot_id, captured, deadline
            )
            reference, job = LeadUploadReference.prepare(
                capability,
                self.reservation,
                raw,
                snapshot_id=snapshot_id,
                captured_at=captured,
                recovery_deadline=deadline,
                payload_digest=digest,
            )
            if scenario == "before-reference":
                raise LeadCaptureUnavailable("stopped before reference write")
            runtime.store.record_lead_upload(fire_id, reference)
            assert Store(runtime.store.path).lead_delivery(fire_id) == (reference, None)
            observed_jobs.append(job.request_json)
            request = delivery_request(intent, reference, "upload")
            if scenario == "before-post":
                raise LeadCaptureUnavailable("stopped before upload")

            def receive(post):
                assert post.method == "POST" and post.url.path == "/v2/jobs"
                header = ("Content-Type: " + post.headers["content-type"] + "\r\n\r\n").encode()
                parts = BytesParser(policy=policy.default).parsebytes(header + post.content)
                metadata, artifact = parts.iter_parts()
                received = connect.restore_persisted_capability_job(
                    capability, metadata.get_payload(decode=True)
                )
                assert received == job
                content = artifact.get_payload(decode=True)
                assert hashlib.sha256(content).hexdigest() == reference.envelope_sha256
                posts.append(job.job_id)
                if scenario == "remove-before-bind":
                    in_flight.append((request, content))
                    raise httpx.ReadTimeout("stopped before binding")
                self.handoff.custody.bind_upload(request)
                if scenario == "remove-custody":
                    self.handoff._prepare(request, content)
                    raise httpx.ReadTimeout("stopped after custody")
                if paired or scenario == "remove-workflow":
                    self.handoff.runtime._submit_custody_source(
                        custody=self.handoff, request=request, raw_source_bytes=content
                    )
                    raise httpx.ReadTimeout("stopped after workflow")
                if interrupted or scenario == "remove-bound":
                    in_flight.append((request, content))
                    raise httpx.ReadTimeout("stopped after upload binding")
                result = self.handoff.submit(request=request, raw_source_bytes=content)
                assert result.status == "completed"
                receiver_results.append(result)
                if lost_ack:
                    raise httpx.ReadTimeout("synthetic lost reply after lead commit")
                return self.job_status(received, request)

            remaining()
            with httpx.Client(transport=httpx.MockTransport(receive)) as transport:
                try:
                    update = connect.ConnectV2Client(capability, client=transport).submit(job, raw)
                except connect.ConnectError as exc:
                    assert lost_ack and exc.retryable and exc.code == "PROVIDER_UNAVAILABLE"
                    raise LeadCaptureUnavailable("upload outcome unknown") from None
            recovery = runtime.store.lead_recovery(runtime.store.automation_fire(fire_id))
            observed = self.project(update.result.outputs[0].payload, request)
            return self.resume(recovery, observed, remaining)

        def job_status(self, job, request):
            status = StatusRequest.model_validate(
                request.model_dump()
                | {"operation": "status", "job_id": str(uuid4()), "control_id": str(uuid4())}
            )
            result = self.handoff.status_v1_2(request=status)
            return completed_job(job, canonical_status_result_v1_2(result))

        def project(self, raw, request):
            status = parse_untrusted_status_result_v1_2(raw)
            if status.status != "resolved":
                raise LeadCaptureUnavailable("status unresolved")
            assert status.scope == request.scope and status.capture == request.payload.capture
            assert status.handoff_id == request.handoff_id
            self.receipt = status.source_receipt
            phases.append(status.capture_phase)
            return LeadObservation(
                handoff_id=UUID(status.handoff_id),
                fence_generation=status.fence_generation,
                observed_at=datetime.fromisoformat(status.observed_at),
                phase=status.capture_phase,
            )

        def status(self, recovery, remaining):
            assert self.reopened
            remaining()
            controls.append(recovery.operations)
            if scenario == "post-fence-unknown" and len(controls) == 3:
                raise LeadCaptureUnavailable("post-fence lookup unavailable")
            intent = recovery.reservation.intent
            reference = recovery.upload
            if reference is not None:
                job = reference.restore(capability)
                observed_jobs.append(job.request_json)
                request = delivery_request(intent, reference, "upload")

                def observe_job(get):
                    assert get.method == "GET" and get.url.path == f"/v2/jobs/{job.job_id}"
                    lookups.append(job.job_id)
                    if scenario == "lost-ack-then-unavailable" and len(lookups) == 1:
                        raise httpx.ReadTimeout("synthetic status unavailable")
                    # The fixture transport resolves the original upload by job ID.
                    with closing(sqlite_connect(self.handoff.custody._store.path)) as db:
                        row = db.execute(
                            "SELECT request FROM source_handoff_operations WHERE job_id = ?",
                            (job.job_id,),
                        ).fetchone()
                    if row is None:
                        return httpx.Response(
                            404,
                            json={
                                "protocol_version": 2,
                                "error": {
                                    "code": "JOB_NOT_FOUND",
                                    "message": "unknown job",
                                    "retryable": False,
                                },
                            },
                        )
                    assert row[0].encode() == canonical_request(request)
                    return self.job_status(job, request)

                with httpx.Client(transport=httpx.MockTransport(observe_job)) as transport:
                    try:
                        update = connect.ConnectV2Client(capability, client=transport).get(job)
                    except connect.ConnectError as exc:
                        if exc.code != "JOB_NOT_FOUND":
                            assert exc.retryable and exc.code == "PROVIDER_UNAVAILABLE"
                            raise LeadCaptureUnavailable("status unavailable") from None
                    else:
                        return self.project(update.result.outputs[0].payload, request)
            # No upload mapping is not evidence of loss. Query the original reservation.
            remaining()
            request = StatusRequest.model_validate(
                prepare_request(intent, self.handoff.route).model_dump()
                | {
                    "operation": "status",
                    "payload": {"capture": None},
                    "job_id": str(uuid4()),
                    "control_id": str(uuid4()),
                    "expected_fence_generation": recovery.reservation.fence_generation,
                }
            )
            status = self.handoff.status_v1_2(request=request)
            return self.project(canonical_status_result_v1_2(status), request)

        def settle(self, recovery, status, remaining):
            remaining()
            intent = recovery.reservation.intent
            capture = None
            if status.phase == "upload_possible":
                capture = delivery_request(intent, recovery.upload, "upload").payload.capture
            request = SettleRequest.model_validate(
                prepare_request(intent, self.handoff.route).model_dump()
                | {
                    "operation": "settle",
                    "payload": {"capture": capture},
                    "expected_fence_generation": status.fence_generation,
                    "job_id": str(recovery.operations.settle_job),
                    "control_id": str(recovery.operations.settle_control),
                }
            )
            settlements.append(canonical_request(request))
            if scenario == "settle-retry" and len(settlements) == 1:
                raise LeadCaptureUnavailable("stopped before fence commit")
            if scenario == "upload-wins":
                upload, content = in_flight.pop()
                receiver_results.append(
                    first_handoff.submit(request=upload, raw_source_bytes=content)
                )
            self.handoff.custody.close_admission(request)
            if scenario == "settle-lost-ack":
                raise LeadCaptureUnavailable("lost fence acknowledgement")

        def resume(self, recovery, status, remaining):
            remaining()
            assert status.phase == "custodied"
            ref = recovery.upload
            request = delivery_request(recovery.reservation.intent, ref, "resume")
            request = type(request).model_validate(
                request.model_dump()
                | {
                    "job_id": str(recovery.operations.resume_job),
                    "control_id": str(recovery.operations.resume_control),
                    "expected_fence_generation": status.fence_generation,
                }
            )
            result = self.handoff.recover(request=request)
            if result.status == "incomplete":
                assert result.reason == "source_unavailable"
                recovery_results.append(result)
                return None
            assert result.status == "completed" and result.source_receipt == self.receipt
            recovery_results.append(result)
            return completion(ref, result)

    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=Adapter(first_handoff))
    if paired:
        # Stop both deliveries at workflow commit. The retries must recover by
        # reference through the queue, without another RAW read or upload.
        first = runtime, fire_id
        intent, _ = runtime.store.lead_capture_intent(fire_id)
        other = sender / "second"
        other.mkdir()
        physical = intent.physical_message_id
        if scenario == "pair-independent":
            physical = "independent-provider-message"
        body = (
            BODY + b" changed"
            if scenario in ("pair-original-first", "pair-changed-first")
            else BODY
        )
        runtime, fire_id = queue_body(other, intent.target, physical_id=physical)
        engine_api._dispatch_automation_fires(
            runtime, limit=1, lead_capture=Adapter(first_handoff, body=body)
        )
        assert [row["id"] for row in requests] == [intent.physical_message_id, physical]
        verify_paired_recovery(
            scenario, (first, (runtime, fire_id)), body, open_receiver, Adapter, posts, lookups
        )
        assert len(requests) == len(streams) == len(prepares) == len(posts) == 2
        assert_private_sender(sender, signed_wire)
        return

    if removing:
        fire = runtime.store.automation_fire(fire_id)
        intent, started = runtime.store.lead_capture_intent(fire_id)
        ref, lead_id = runtime.store.lead_delivery(fire_id)
        assert started
        cutoff = ref.captured_at
        store = runtime.store
        if two_events:
            assert lead_id == receiver_results[0].lead.lead_id
            # A second independent EW event for the same physical source.
            later = scenario != "remove-both-events"
            applied = scenario == "remove-then-new-event"
            if later:
                key = remove_message(store, fire.message_id, cutoff)
                if applied:
                    purge_and_replay(store, key, first_handoff, cutoff)
            other = sender / "second"
            other.mkdir()
            runtime, fire_id = queue_body(other, intent.target)
            second = cutoff + timedelta(seconds=int(later))
            owner, _, _ = open_receiver(clock=lambda: max(datetime.now(UTC), second))
            engine_api._dispatch_automation_fires(
                runtime, limit=1, lead_capture=Adapter(owner, capture_time=second)
            )
            other_intent, _ = runtime.store.lead_capture_intent(fire_id)
            assert other_intent.receiver_event_id != intent.receiver_event_id
            assert parts(other_intent)[1] == parts(intent)[1]
            assert runtime.store.lead_delivery(fire_id)[1] == lead_id
            assert len(receiver_results) == len(requests) == len(posts) == 2
            assert receiver_results[0].source_receipt != receiver_results[1].source_receipt
            assert receiver_results[0].lead == receiver_results[1].lead
            if not later:
                key = remove_message(store, fire.message_id, cutoff)
            assert custody_rows(owner) == [
                (instant(cutoff), "purged" if applied else "retained"),
                (instant(second), "retained"),
            ]
            purge_and_replay(store, key, owner, cutoff, applied=applied)
            expected = [
                (instant(cutoff), "purged"),
                (instant(second), "retained" if later else "purged"),
            ]
            assert custody_rows(owner) == expected
            assert_private_sender(sender, signed_wire)
            print(f"V1d removal {scenario} events=2 retained={int(later)} leads=1")
            return

        assert lead_id is None
        original = store.lead_recovery(fire)
        assert original.upload == ref
        disabled = store.set_automation_rule_enabled(
            str(intent.rule_id), intent.rule_version, False
        )
        assert not disabled.summary.enabled
        if scenario == "remove-workflow":
            cutoff += timedelta(microseconds=123456)
        key = remove_message(store, fire.message_id, cutoff)
        runtime.store = Store(store.path)
        assert runtime.store.lead_recovery(fire) == original
        owner, _, _ = open_receiver()
        custodied = scenario in ("remove-custody", "remove-workflow", "remove-lead")
        assert custody_rows(owner) == (
            [(instant(ref.captured_at), "retained")] if custodied else []
        )
        purge_and_replay(runtime.store, key, owner, cutoff)
        if scenario in ("remove-before-bind", "remove-bound"):
            ((upload, content),) = in_flight
            with pytest.raises(SourceAuthenticationError):
                if scenario == "remove-before-bind":
                    owner.custody.bind_upload(upload)
                else:
                    owner.submit(request=upload, raw_source_bytes=content)

        owner, workflow, leads = open_receiver()
        engine_api._dispatch_automation_fires(
            runtime, limit=1, lead_capture=Adapter(owner, reopened=True)
        )
        state = runtime.store.automation_fire(fire_id).state
        assert lookups == [str(ref.job_id)]
        assert len(requests) == len(posts) == len(prepares) == 1
        if scenario == "remove-lead":
            assert recovery_results == receiver_results
            assert state == "completed"
            lead_id = receiver_results[0].lead.lead_id
            assert leads.read(lead_id).reference == receiver_results[0].lead
        elif scenario in ("remove-custody", "remove-workflow"):
            (result,) = recovery_results
            assert result.status == "incomplete" and result.reason == "source_unavailable"
            assert state == "pending_dispatch"
        elif scenario == "remove-bound":
            assert phases == ["fenced_empty"] and state == "source_unavailable"
        else:
            assert phases == ["prepared"] and state == "pending_dispatch"
        assert runtime.store.lead_delivery(fire_id) == (ref, lead_id)
        assert custody_rows(owner) == ([(instant(ref.captured_at), "purged")] if custodied else [])
        with workflow.read_connection() as db:
            assert db.execute("SELECT count(*) FROM workflow_event_receipts").fetchone()[0] == int(
                scenario in ("remove-workflow", "remove-lead")
            )
            assert db.execute("SELECT count(*) FROM workflow_actions").fetchone()[0] == 0
        with closing(sqlite_connect(leads.path)) as db:
            assert db.execute("SELECT lead_id FROM leads").fetchall() == (
                [(lead_id,)] if lead_id else []
            )
        assert_private_sender(sender, signed_wire)
        print(f"V1d removal {scenario} state={state} leads={int(lead_id is not None)}")
        return

    if interrupted:
        assert not receiver_results
        intent, started = runtime.store.lead_capture_intent(fire_id)
        assert started
        expiry = datetime.fromisoformat(instant(intent.created_at + timedelta(minutes=1)))
        before = expiry - timedelta(microseconds=1)

        def restart(at):
            runtime.store = Store(runtime.store.path)
            owner, workflow, leads = open_receiver(clock=lambda: at)
            engine_api._dispatch_automation_fires(
                runtime, limit=1, lead_capture=Adapter(owner, reopened=True)
            )
            return owner, workflow, leads

        restart(before)
        assert runtime.store.automation_fire(fire_id).state == "pending_dispatch"
        assert settlements == []
        unbound = scenario in ("before-reference", "before-post")
        assert phases == ["prepared" if unbound else "upload_possible"]
        owner, workflow, leads = restart(expiry)
        assert phases[1] == ("expired_unfenced" if unbound else "upload_possible")
        if scenario in ("settle-retry", "settle-lost-ack", "post-fence-unknown"):
            assert runtime.store.automation_fire(fire_id).state == "pending_dispatch"
            owner, workflow, leads = restart(expiry)
        assert len(settlements) == (2 if scenario == "settle-retry" else 1)
        assert len(set(settlements)) == 1
        assert len(set(controls)) == 1
        assert len(set(controls[0].model_dump().values())) == 4
        assert len(prepares) == len(requests) == len(streams) == 1
        assert len(posts) == int(not unbound)
        assert len(runtime.store.automation_fire_attempts(fire_id)) == 1
        if scenario == "before-reference":
            assert lookups == [] and runtime.store.lead_delivery(fire_id) is None
        else:
            original_ref, _ = runtime.store.lead_delivery(fire_id)
            assert lookups == [str(original_ref.job_id)] * len(phases)
            assert observed_jobs == [observed_jobs[0]] * (1 + len(lookups))
        fire = runtime.store.automation_fire(fire_id)
        if scenario == "upload-wins":
            assert phases[-1] == "custodied"
            assert fire.state == "completed"
            assert recovery_results == receiver_results
            assert runtime.store.lead_delivery(fire_id)[1] == receiver_results[0].lead.lead_id
        else:
            assert phases[-1] == "fenced_empty"
            assert (fire.state, fire.reason) == ("source_unavailable", "capture_lost")
            assert not recovery_results
            if in_flight:
                upload, content = in_flight.pop()
                with pytest.raises(SourceAuthenticationError):
                    first_handoff.submit(request=upload, raw_source_bytes=content)
        with closing(sqlite_connect(leads.path)) as db:
            assert db.execute("SELECT count(*) FROM leads").fetchone()[0] == int(
                scenario == "upload-wins"
            )
        with workflow.read_connection() as db:
            assert db.execute("SELECT count(*) FROM workflow_actions").fetchone()[0] == 0
        assert_private_sender(sender, signed_wire)
        previous = list(phases)
        restart(expiry)
        assert phases == previous
        print(
            f"V1d interrupted {scenario} {phases} outcome={fire.reason} "
            f"captures=1 posts={len(posts)}"
        )
        return

    (original,) = receiver_results
    first_ref, acked = runtime.store.lead_delivery(fire_id)
    assert acked == (None if lost_ack else original.lead.lead_id)
    assert len(prepares) == len(requests) == len(streams) == 1
    runtime.store = Store(runtime.store.path)
    reopened, workflow, leads = open_receiver()

    with workflow.read_connection() as db:
        assert db.execute("SELECT count(*) FROM workflow_event_receipts").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM workflow_actions").fetchone()[0] == 0
    intent, _ = runtime.store.lead_capture_intent(fire_id)
    request = delivery_request(intent, first_ref, "resume")
    assert (
        reopened.custody.observe(
            handoff_id=prepares[0],
            scope=request.scope,
            enrolled_machine_id=reopened.enrolled_machine_id,
            capture=request.payload.capture,
        ).receipt
        is not None
    )
    record = leads.read(original.lead.lead_id)
    assert record.reference == original.lead and record.source_receipt == original.source_receipt
    assert_stored_form(record, BODY)

    if scenario == "lost-ack-then-unavailable":
        engine_api._dispatch_automation_fires(
            runtime, limit=1, lead_capture=Adapter(reopened, reopened=True)
        )
        assert runtime.store.lead_delivery(fire_id) == (first_ref, None)
        assert runtime.store.automation_fire(fire_id).state == "pending_dispatch"
        assert recovery_results == []

    for _ in range(2):
        engine_api._dispatch_automation_fires(
            runtime, limit=1, lead_capture=Adapter(reopened, reopened=True)
        )

    assert recovery_results == [original]
    expected_gets = int(lost_ack) + int(scenario == "lost-ack-then-unavailable")
    assert lookups == [str(first_ref.job_id)] * expected_gets
    assert observed_jobs == [observed_jobs[0]] * (1 + expected_gets)
    assert runtime.store.automation_fire(fire_id).state == "completed"
    assert len(runtime.store.automation_fire_attempts(fire_id)) == 1
    assert len(prepares) == len(requests) == len(streams) == len(receiver_results) == 1
    assert runtime.store.lead_delivery(fire_id) == (first_ref, original.lead.lead_id)
    assert (
        runtime.store.automation_fires_in_states(("pending_dispatch",), include_lead_body=True)
        == ()
    )
    with workflow.read_connection() as db:
        assert db.execute("SELECT count(*) FROM workflow_event_receipts").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM workflow_records").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM workflow_actions").fetchone()[0] == 0
    with closing(sqlite_connect(leads.path)) as db:
        assert db.execute("SELECT lead_id FROM leads").fetchall() == [(original.lead.lead_id,)]
    assert_private_sender(sender, signed_wire)
    print(f"V1d signed delivery ack_lost={lost_ack} captures=1 uploads=1 leads=1 same_lead=true")


def assert_private_sender(sender, signed_wire):
    for path in sender.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert b"lead@example.test" not in data
            assert BODY not in data
            assert base64.b64encode(BODY) not in data
            assert signed_wire not in data


@pytest.fixture
def queued_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "config-state"))
    runtime, fire_id = queue_body(tmp_path)
    store = runtime.store
    fire = store.automation_fire(fire_id)
    intent, _ = store.lead_capture_intent(fire_id)
    now = datetime.now(UTC)
    reservation = LeadReservation(intent, 1, now + timedelta(minutes=1))
    reference = LeadUploadReference(
        handoff_id=intent.handoff_id,
        job_id=uuid4(),
        control_id=uuid4(),
        fence_generation=1,
        snapshot_id=uuid4(),
        captured_at=now,
        recovery_deadline=now + timedelta(minutes=2),
        artifact_size=1,
        envelope_sha256="a" * 64,
        payload_digest="b" * 64,
    )
    receipt = LeadDeliveryReceipt(
        job_id=reference.job_id,
        organization_id=intent.target.organization_id,
        event_id=intent.receiver_event_id,
        payload_digest=reference.payload_digest,
        lead_id=uuid4(),
    )

    def start():
        store.begin_lead_capture(fire, reservation, current_time=lambda: datetime.now(UTC))

    return runtime, fire, start, reference, receipt


def test_upload_requires_original_claim_and_frozen_reference(queued_upload):
    runtime, fire, start, ref, receipt = queued_upload
    store = runtime.store
    key = fire.fire_id
    with pytest.raises(LeadCaptureUnavailable, match="committed capture"):
        store.record_lead_upload(key, ref)
    start()
    for field, value in [("fence_generation", 2), ("handoff_id", uuid4())]:
        with pytest.raises(LeadCaptureUnavailable, match="committed capture"):
            store.record_lead_upload(key, ref.model_copy(update={field: value}))
    with pytest.raises(LeadCaptureUnavailable, match="no committed upload"):
        store.complete_lead_delivery(key, receipt)
    assert store.lead_delivery(key) is None
    assert store.automation_fires_in_states(("pending_dispatch",)) == ()
    assert store.automation_fires_in_states(("pending_dispatch",), include_lead_body=True) == (
        fire,
    )
    store.record_lead_upload(key, ref)
    Store(store.path).record_lead_upload(key, ref)
    with pytest.raises(LeadCaptureUnavailable, match="committed capture"):
        store.record_lead_upload(key, ref.model_copy(update={"job_id": uuid4()}))
    assert store.lead_delivery(key) == (ref, None)
    assert store.automation_fires_in_states(("pending_dispatch",)) == ()
    assert store.automation_fires_in_states(("pending_dispatch",), include_lead_body=True) == (
        fire,
    )


def test_upload_metadata_only(queued_upload):
    runtime, fire, start, ref, receipt = queued_upload
    start()
    for size in [0, -1, False, "", 2097153]:
        with pytest.raises(ValidationError):
            runtime.store.record_lead_upload(
                fire.fire_id, ref.model_copy(update={"artifact_size": size})
            )
    for size in [1, 2097152]:
        assert LeadUploadReference.model_validate(ref.model_dump() | {"artifact_size": size})
    for model in (ref, receipt):
        fields = model.model_dump()
        for patch in [{"body": BODY}, {"job_id": UUID(int=0)}, {"payload_digest": "bad"}]:
            with pytest.raises(ValidationError):
                type(model).model_validate(fields | patch)
        del fields["job_id"]
        with pytest.raises(ValidationError):
            type(model).model_validate(fields)
    assert runtime.store.lead_delivery(fire.fire_id) is None
    runtime.store.record_lead_upload(fire.fire_id, ref)
    with pytest.raises(ValidationError):
        runtime.store.complete_lead_delivery(
            fire.fire_id, receipt.model_copy(update={"lead_id": UUID(int=0)})
        )
    assert runtime.store.lead_delivery(fire.fire_id) == (ref, None)


def test_storage_refuses_malformed_metadata(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    start()
    encoded = ref.model_dump_json().encode()
    with runtime.store.connection() as db:
        for blob, lead in [
            (encoded.decode(), None),
            (b"0", None),
            (b'"' + b"x" * 1023 + b'"', None),
            (b"xx", None),
            (encoded, "x"),
        ]:
            with pytest.raises(IntegrityError, match="CHECK constraint"):
                db.execute(
                    "INSERT INTO lead_delivery_uploads VALUES (?, ?, ?)",
                    (fire.fire_id, blob, lead),
                )
        with pytest.raises(IntegrityError, match="FOREIGN KEY"):
            db.execute(
                "INSERT INTO lead_delivery_uploads VALUES (?, ?, NULL)", (str(uuid4()), encoded)
            )
    assert runtime.store.lead_delivery(fire.fire_id) is None


@pytest.mark.parametrize("field", ["job_id", "organization_id", "event_id", "payload_digest"])
def test_unrelated_receipt_leaves_upload_pending(queued_upload, field):
    runtime, fire, start, ref, receipt = queued_upload
    start()
    runtime.store.record_lead_upload(fire.fire_id, ref)
    value = "c" * 64 if field == "payload_digest" else uuid4()
    with pytest.raises(LeadCaptureUnavailable, match="does not match"):
        runtime.store.complete_lead_delivery(
            fire.fire_id, receipt.model_copy(update={field: value})
        )
    assert runtime.store.lead_delivery(fire.fire_id) == (ref, None)
    assert runtime.store.automation_fire(fire.fire_id) == fire


def test_completion_cannot_overwrite_intervening_transition(queued_upload):
    runtime, fire, start, ref, receipt = queued_upload
    start()
    store = runtime.store
    store.record_lead_upload(fire.fire_id, ref)
    changed = store.transition_automation_fire(
        fire_id=fire.fire_id,
        expected_state="pending_dispatch",
        expected_version=fire.state_version,
        next_state="manual_review",
    )
    with pytest.raises(LeadCaptureUnavailable, match="no longer pending"):
        Store(store.path).complete_lead_delivery(fire.fire_id, receipt)
    assert changed.source_kind == "message_body"
    assert store.automation_fire(fire.fire_id) == changed
    assert store.lead_delivery(fire.fire_id) == (ref, None)


def test_competing_completions_preserve_first_lead(queued_upload, monkeypatch):
    runtime, fire, start, ref, receipt = queued_upload
    start()
    store = runtime.store
    key = fire.fire_id
    store.record_lead_upload(key, ref)
    monkeypatch.setattr(
        engine_api,
        "config_admission_snapshot",
        lambda *_: pytest.fail("recovery must not start a new sender selection"),
    )

    def unknown(*_):
        raise LeadCaptureUnavailable("status unknown")

    unavailable = SimpleNamespace(status=unknown)
    engine_api._dispatch_reserved_lead(runtime, fire, unavailable, 0)
    assert store.lead_delivery(key) == (ref, None)
    assert store.automation_fire(key) == fire

    def finish(candidate):
        try:
            Store(store.path).complete_lead_delivery(key, candidate)
        except LeadCaptureUnavailable as exc:
            assert "conflicts" in str(exc)
            return None
        return candidate

    contenders = [receipt, receipt.model_copy(update={"lead_id": uuid4()})]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(finish, contenders))
    (winner,) = [result for result in results if result is not None]
    store.complete_lead_delivery(key, winner)
    no_retry = SimpleNamespace(status=lambda *_: pytest.fail("unexpected recovery"))
    engine_api._dispatch_reserved_lead(runtime, fire, no_retry, 0)
    assert store.lead_delivery(key) == (ref, str(winner.lead_id))
    completed = store.automation_fire(key)
    assert completed.state == "completed" and completed.state_version == fire.state_version + 1


def test_interrupted_capture_reenters_recovery_only(queued_upload):
    runtime, fire, start, _, _ = queued_upload
    start()
    runtime.store = Store(runtime.store.path)
    assert runtime.store.automation_fires_in_states(("pending_dispatch",)) == ()
    assert runtime.store.automation_fires_in_states(
        ("pending_dispatch",), include_lead_body=True
    ) == (fire,)
    observed = []

    def status(recovery, remaining):
        observed.append(recovery)
        raise LeadCaptureUnavailable("no status yet")

    engine_api._dispatch_automation_fires(
        runtime, limit=1, lead_capture=SimpleNamespace(status=status)
    )
    assert len(observed) == 1
    assert observed[0].upload is None
    assert runtime.store.automation_fire(fire.fire_id).state == "pending_dispatch"


def test_recovery_snapshot_excludes_late_writes_and_stale_dispatch(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    store = runtime.store
    assert store.lead_recovery(fire) is None
    start()
    assert store.lead_recovery(replace(fire, state_version=fire.state_version + 1)) is None
    recovery = store.lead_recovery(fire)
    assert recovery.upload is None
    with pytest.raises(LeadCaptureUnavailable, match="committed capture"):
        Store(store.path).record_lead_upload(fire.fire_id, ref)
    assert Store(store.path).lead_recovery(fire) == recovery
    changed = store.transition_automation_fire(
        fire_id=fire.fire_id,
        expected_state=fire.state,
        expected_version=fire.state_version,
        next_state="manual_review",
    )
    assert store.lead_recovery(changed) is None
    assert store.lead_recovery(fire) is None


def test_active_capture_excludes_recovery(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    store = runtime.store
    with store.source_locks((fire.message_id,)):
        start()
        refused = SimpleNamespace(status=lambda *_: pytest.fail("capture is still active"))
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(engine_api._dispatch_reserved_lead, runtime, fire, refused, 0).result()
        store.record_lead_upload(fire.fire_id, ref)
    assert store.lead_recovery(fire).upload == ref


def observation(ref, phase, generation, at):
    return LeadObservation(
        handoff_id=ref.handoff_id,
        fence_generation=generation,
        observed_at=at,
        phase=phase,
    )


@pytest.mark.parametrize(
    ("phase", "generation", "has_upload"),
    [
        ("fenced_empty", 1, False),
        ("fenced_empty", 3, True),
        ("prepared", 2, False),
        ("prepared", 1, True),
        ("custodied", 2, False),
        ("custodied", 3, True),
        ("expired_unfenced", 2, False),
        ("upload_possible", 2, True),
    ],
)
def test_inconsistent_observation_stays_pending(queued_upload, phase, generation, has_upload):
    runtime, fire, start, ref, _ = queued_upload
    start()
    if has_upload:
        runtime.store.record_lead_upload(fire.fire_id, ref)
    result = observation(ref, phase, generation, ref.recovery_deadline)
    # An unexpected settle or resume has no implementation and fails the test.
    adapter = SimpleNamespace(status=lambda *_: result)
    engine_api._dispatch_reserved_lead(runtime, fire, adapter, 0)
    assert runtime.store.automation_fire(fire.fire_id) == fire


def test_unknown_upload_cannot_be_adopted(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    start()
    recovery = runtime.store.lead_recovery(fire)
    status = observation(ref, "upload_possible", 1, ref.recovery_deadline)
    with pytest.raises(LeadCaptureUnavailable, match="unrecognized upload"):
        recovery.reconcile(SimpleNamespace(status=lambda *_: status), lambda: 1)


@pytest.mark.parametrize("wrong_read", [0, 1])
def test_wrong_handoff_never_confirms_loss(queued_upload, wrong_read):
    runtime, fire, start, ref, _ = queued_upload
    start()
    recovery = runtime.store.lead_recovery(fire)
    readings = [
        observation(ref, "expired_unfenced", 1, ref.recovery_deadline),
        observation(ref, "fenced_empty", 2, ref.recovery_deadline),
    ]
    readings[wrong_read] = readings[wrong_read].model_copy(update={"handoff_id": uuid4()})
    calls = []
    adapter = SimpleNamespace(
        status=lambda *_: readings.pop(0), settle=lambda *_: calls.append("settle")
    )
    with pytest.raises(LeadCaptureUnavailable, match="unexpected lead handoff"):
        recovery.reconcile(adapter, lambda: 1)
    assert len(calls) == wrong_read
    assert runtime.store.automation_fire(fire.fire_id) == fire


def test_bound_upload_uses_earlier_recovery_deadline(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    start()
    deadline = ref.captured_at + timedelta(seconds=20)
    ref = ref.model_copy(update={"recovery_deadline": deadline})
    runtime.store.record_lead_upload(fire.fire_id, ref)
    recovery = runtime.store.lead_recovery(fire)
    assert deadline < recovery.reservation.expires_at
    readings = [
        observation(ref, "upload_possible", 1, deadline - timedelta(microseconds=1)),
        observation(ref, "upload_possible", 1, deadline),
        observation(ref, "fenced_empty", 2, deadline),
    ]
    calls = []
    adapter = SimpleNamespace(
        status=lambda *_: readings.pop(0), settle=lambda *_: calls.append("settle")
    )
    assert recovery.reconcile(adapter, lambda: 1) is None
    assert calls == []
    assert recovery.reconcile(adapter, lambda: 1) == "capture_lost"
    assert calls == ["settle"]
    assert readings == []


def test_recovery_ids_remain_bound_to_the_original_fire(queued_upload):
    runtime, fire, start, ref, _ = queued_upload
    start()
    store = runtime.store
    store.record_lead_upload(fire.fire_id, ref)
    recovery = store.lead_recovery(fire)
    assert recovery.upload == ref
    identifiers = set(recovery.operations.model_dump().values())
    intent = recovery.reservation.intent
    assert len(identifiers) == 4
    assert identifiers.isdisjoint({intent.job_id, intent.control_id, ref.job_id, ref.control_id})
    other = Store(store.path)
    assert other.lead_recovery(fire) == recovery
    assert other.lead_recovery(replace(fire, fire_id=str(uuid4()))) is None
    with other.connection() as db, pytest.raises(IntegrityError, match="FOREIGN KEY"):
        db.execute(
            "INSERT INTO lead_recovery_operations VALUES (?, ?)",
            (str(uuid4()), recovery.operations.model_dump_json().encode()),
        )


def remove_message(store, message_id, cutoff):
    with removal.acceptance_scope(store) as acceptance:
        result = store.request_removal(
            "delete", {"message_id": message_id}, acceptance=acceptance, now=cutoff
        )
    assert result.completed == result.requested == 1
    return result.request_id


def test_removal_reopens_frozen_physical_target(queued_upload):
    runtime, fire, start, reference, _ = queued_upload
    store = runtime.store
    start()
    intent, _ = store.lead_capture_intent(fire.fire_id)
    assert fire.message_id != intent.physical_message_id
    cutoff = reference.captured_at + timedelta(seconds=7, microseconds=451)
    assert store.add_message(
        message_id="unrelated",
        provider=intent.rule.provider,
        account_id=intent.rule.account_id,
        provider_message_id="other",
        mailbox_identity_key=intent.rule.mailbox_identity_key,
        thread_id=None,
        sender=intent.rule.sender,
        sender_name=None,
        subject="Other",
        received_at=reference.captured_at.isoformat(),
        admission=exact_sender_admission(
            intent.rule.sender, None, intent.rule.mailbox_identity_key
        ),
    )
    other_key = remove_message(store, "unrelated", reference.captured_at)
    key = remove_message(store, fire.message_id, cutoff)
    reopened = Store(store.path)
    assert not removal.lead_purges(reopened, other_key)
    with reopened.connection() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    (target,) = removal.lead_purges(reopened, key)
    assert target.cutoff == cutoff
    assert target.host_id == intent.target.host_id
    assert target.organization_id == intent.target.organization_id
    assert target.namespace_id == intent.target.namespace_id
    assert target.provider == intent.rule.provider
    assert target.account_id == intent.rule.account_id
    assert target.mailbox_identity_key == intent.rule.mailbox_identity_key
    assert target.message_id == intent.physical_message_id
    assert removal.lead_purges(reopened, "unrelated") == frozenset()


def custody_rows(owner):
    with closing(sqlite_connect(owner.custody._store.path)) as db:
        rows = db.execute(
            "SELECT captured_at, state FROM source_custody ORDER BY captured_at"
        ).fetchall()
        assert db.execute("SELECT count(*) FROM source_content").fetchone()[0] == sum(
            state == "retained" for _, state in rows
        )
        return rows


def purge_and_replay(store, key, owner, cutoff, *, applied=False):
    from connect_automate.lead_intake.content import SourceContent
    from connect_automate.lead_intake.source import SourceIdentity

    source = owner.custody._store
    for expected in (not applied, False):
        (target,) = removal.lead_purges(Store(store.path), key)
        assert target.cutoff == cutoff
        assert str(target.host_id) == source.host_id
        assert str(target.organization_id) == source.organization_id
        identity = SourceIdentity(
            namespace_id=str(target.namespace_id),
            provider=target.provider,
            account_id=target.account_id,
            mailbox_identity_key=target.mailbox_identity_key,
            message_id=target.message_id,
        )
        content = SourceContent(source, clock=owner.clock)
        assert content.purge_message(identity, cutoff=target.cutoff) is expected
        with closing(sqlite_connect(source.path)) as db:
            ((horizon,),) = db.execute("SELECT cutoff FROM source_purge_horizons")
            assert datetime.fromisoformat(horizon) == cutoff


@pytest.mark.parametrize("changed", ["none", "provider", "account", "mailbox", "physical"])
def test_removal_matches_only_the_frozen_alias(queued_upload, changed):
    runtime, fire, start, ref, _ = queued_upload
    store = runtime.store
    start()
    intent, _ = store.lead_capture_intent(fire.fire_id)
    # Model canonical promotion. Only the retained location names the old copy.
    with store.connection() as db:
        db.execute(
            """UPDATE messages SET provider=?, account_id=?, provider_message_id='promoted'
               WHERE message_id=?""",
            (
                "imap" if changed == "provider" else intent.rule.provider,
                "other" if changed == "account" else intent.rule.account_id,
                fire.message_id,
            ),
        )
        updated = db.execute(
            """UPDATE message_locations SET provider=?, account_id=?, mailbox_identity_key=?,
               provider_message_id=? WHERE message_id=?""",
            (
                "imap" if changed == "provider" else intent.rule.provider,
                "other" if changed == "account" else intent.rule.account_id,
                "b" * 64 if changed == "mailbox" else intent.rule.mailbox_identity_key,
                "another-copy" if changed == "physical" else intent.physical_message_id,
                fire.message_id,
            ),
        )
        assert updated.rowcount == 1
    key = remove_message(store, fire.message_id, ref.captured_at)
    targets = removal.lead_purges(store, key)
    if changed == "none":
        (target,) = targets
        assert target.message_id == intent.physical_message_id
    else:
        assert not targets


def test_rollback_disables_unstarted_capture(queued_upload):
    runtime, fire, _, ref, _ = queued_upload
    store = runtime.store
    intent, started = store.lead_capture_intent(fire.fire_id)
    assert not started
    store.set_automation_rule_enabled(str(intent.rule_id), intent.rule_version, False)
    with pytest.raises(LeadCaptureUnavailable):
        store.require_lead_capture_source(fire, intent)
    key = remove_message(store, fire.message_id, ref.captured_at)
    assert not removal.lead_purges(store, key)
    assert store.lead_capture_intent(fire.fire_id) == (intent, False)


def assert_stored_form(record, body):
    assert record.review_state == "NEEDS_REVIEW"
    assert record.fields.model_dump() == {
        "name": "Zoë Example",
        "email": "lead@example.test",
        "message": body.split(b"Message: ", 1)[1].decode(),
    }
    assert record.binding.part_sha256 == hashlib.sha256(body).hexdigest()


def verify_paired_recovery(
    scenario, deliveries, second_body, open_receiver, adapter, posts, lookups
):
    from connect_automate.lead_intake.form_record import LeadRecordConflict

    owners = [open_receiver()[0] for _ in deliveries]
    refs = []
    events = set()
    sources = []
    for runtime, key in deliveries:
        runtime.store = Store(runtime.store.path)
        intent, started = runtime.store.lead_capture_intent(key)
        ref, lead_id = runtime.store.lead_delivery(key)
        assert started and lead_id is None
        assert runtime.store.automation_fire(key).state == "pending_dispatch"
        sources.append(parts(intent)[1])
        events.add(str(intent.receiver_event_id))
        refs.append(ref)
    assert (sources[0] == sources[1]) is (scenario != "pair-independent")
    assert len(events) == len(set(posts)) == 2
    assert [str(ref.job_id) for ref in refs] == posts
    assert refs[0].payload_digest != refs[1].payload_digest
    with closing(sqlite_connect(owners[0].leads.path)) as db:
        assert db.execute("SELECT count(*) FROM leads").fetchone() == (0,)

    def retry(index):
        runtime, key = deliveries[index]
        engine_api._dispatch_automation_fires(
            runtime, limit=1, lead_capture=adapter(owners[index], reopened=True)
        )
        ref, lead_id = runtime.store.lead_delivery(key)
        assert ref == refs[index]
        assert runtime.store.automation_fire(key).state == "completed"
        return lead_id

    if scenario == "pair-duplicate":
        # Reach both independent lead writers before either can commit.
        together = Barrier(2, timeout=10)

        def synchronize(commit):
            def enter(*, authorize):
                together.wait()
                return commit(authorize=authorize)

            return enter

        for owner in owners:
            owner.leads.commit = synchronize(owner.leads.commit)
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(retry, (0, 1))
        assert first == second
        expected = {first: (BODY, sources[0])}
    elif scenario == "pair-independent":
        first, second = retry(0), retry(1)
        assert first != second
        expected = {first: (BODY, sources[0]), second: (BODY, sources[1])}
    else:
        winner, loser = (1, 0) if scenario == "pair-changed-first" else (0, 1)
        lead_id = retry(winner)
        original = owners[winner].leads.read(lead_id)
        with pytest.raises(LeadRecordConflict):
            retry(loser)
        runtime, key = deliveries[loser]
        assert runtime.store.lead_delivery(key) == (refs[loser], None)
        assert runtime.store.automation_fire(key).state == "pending_dispatch"
        assert owners[loser].leads.read(lead_id) == original
        expected = {lead_id: ((BODY, second_body)[winner], sources[winner])}

    assert sorted(lookups) == sorted(posts)
    _, workflow, leads = open_receiver()
    with workflow.read_connection() as db:
        assert db.execute("SELECT count(*) FROM workflow_event_receipts").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM workflow_actions").fetchone()[0] == 0
    with closing(sqlite_connect(leads.path)) as db:
        assert {row[0] for row in db.execute("SELECT lead_id FROM leads")} == set(expected)
    for lead_id, (body, source) in expected.items():
        record = leads.read(lead_id)
        assert record.source.model_dump() == source
        assert_stored_form(record, body)
    print(f"V1d {scenario} events=2 uploads=2 leads={len(expected)} actions=0")
