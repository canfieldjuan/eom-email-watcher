"""Offline EW proof adapter. Only the isolated queue runner supplies it."""

import os
import time
from datetime import datetime, timedelta
from functools import cached_property
from hashlib import sha256
from http.client import HTTPException
from uuid import UUID, uuid4

import httpx
import v1e_wire as wire
from connect_automate import connect
from connect_automate.automate.store import InvalidEffect, _canonical_payload
from connect_automate.lead_intake import custody_protocol as cp
from cryptography.exceptions import InvalidSignature
from pydantic import TypeAdapter
from test_lead_signed_delivery import delivery_request, prepare_request, signed_source
from v1e_channel import WINDOW_NS
from v1e_receiver import encode, identity

from eom_email_watcher.automation.lead_capture import (
    LeadCaptureUnavailable,
    LeadDeliveryReceipt,
    LeadObservation,
    LeadReservation,
    LeadUploadReference,
)

_RECOVERY = TypeAdapter(wire.Recovery | cp.UnresolvedResult)


class DeliveryConflict(LeadCaptureUnavailable):
    """The receiver retained another winner. Preserve the pending upload."""


class UnresolvedDelivery(LeadCaptureUnavailable):
    """A verified, non-conflict unresolved result for this request."""


class UnverifiedReply(LeadCaptureUnavailable):
    """The attempted operation has no usable reply."""


class MetadataUnavailable(LeadCaptureUnavailable):
    """The local request is unusable. The SQLite reference remains."""


def require(ok):
    if not ok:
        raise LeadCaptureUnavailable("unbound lead response")


def select(items, route, port):
    require(len(items) == 1)
    cap = items[0]
    manifest = wire.manifest(cp.RouteReference.model_validate(route))
    require(cap == wire.capability(manifest, port, cap.token))
    return cap


def observation(update, req, lookup):
    if lookup and update.status == "processing":
        return None
    require(update.status == "completed")
    return admit(update.result, req)


def missing(error, lookup):
    return lookup and error.code == "JOB_NOT_FOUND"


def admit(result, req):
    """Connect has already verified provider, job, input metadata and output digest."""
    require(len(result.outputs) == 1)
    artifact = result.outputs[0]
    require(artifact.media_type == cp.RESULT_MEDIA_TYPE)
    raw = artifact.payload
    _canonical_payload(result.store_dict(), label="result")
    if req.operation == "resume":
        answer = cp._parse(raw, _RECOVERY, cp.MAX_RESULT_BYTES)
    elif req.operation in ("status", "upload"):
        answer = cp.parse_untrusted_status_result_v1_2(raw)
    else:
        answer = cp.parse_untrusted_result(raw)
    require(encode(answer) == raw)
    if isinstance(answer, wire.Recovery):
        require(answer.request == req)
        return answer
    require(answer.handoff_id == req.handoff_id)
    if answer.status == "unresolved":
        if answer.code == "conflict":
            raise DeliveryConflict("lead conflict")
        raise UnresolvedDelivery("unresolved delivery")
    require(answer.scope == req.scope)
    require(answer.capture == (None if req.operation == "prepare" else req.payload.capture))
    if answer.workflow is not None:
        require(not answer.workflow.actions)
    return answer


def completion(answer, upload_id, receipt):
    require(answer.upload_job_id == str(upload_id))
    outcome = answer.outcome
    if outcome.status == "incomplete":
        require(outcome.handoff_id == answer.request.handoff_id)
        return None
    require(outcome.source_receipt == receipt)
    require(outcome.lead.organization_id == answer.request.scope.organization_id)
    return LeadDeliveryReceipt(
        job_id=upload_id,
        organization_id=UUID(outcome.lead.organization_id),
        event_id=UUID(receipt.event_id),
        payload_digest=receipt.payload_digest,
        lead_id=UUID(outcome.lead.lead_id),
    )


def control(intent, route, operation, generation, capture=None, operations=None):
    data = prepare_request(intent, route).model_dump()
    if operations is None:
        job_id, control_id = uuid4(), uuid4()
    else:
        job_id = getattr(operations, operation + "_job")
        control_id = getattr(operations, operation + "_control")
    data.update(
        operation=operation,
        job_id=str(job_id),
        control_id=str(control_id),
        expected_fence_generation=generation,
        payload={"capture": capture},
    )
    return cp.parse_untrusted_request(cp._canonical(data))


class Sender:
    def __init__(self, store, fire, route, discover, channel, read_form, signer, key_id, clock):
        self.store, self.fire, self.route = store, fire, route
        self.discover, self.channel = discover, channel
        self.read_form, self.signer, self.key_id, self.clock = read_form, signer, key_id, clock
        self.calls = []
        self.conflict = False

    @cached_property
    def client(self):
        return self.discover()

    def metadata(self, req):
        return self.store.path.parent / (req.job_id + ".job")

    def freeze(self, job, req):
        # Only the exact request metadata is durable. Never save the signed source.
        path = self.metadata(req)
        frozen = identity(job, req).encode() + b"\n" + job.request_json
        try:
            with path.open("xb") as stream:
                stream.write(frozen)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            require(path.read_bytes() == frozen)

        # Also sync the entry on retry after an interrupted directory flush.
        # Windows has no POSIX directory fsync. Recovery tolerates a lost entry.
        if os.name == "posix":
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def restore(self, req):
        try:
            frozen = self.metadata(req).read_bytes()
        except OSError:
            raise MetadataUnavailable("upload metadata unavailable") from None
        stamp, _, metadata = frozen.partition(b"\n")
        # Discovery errors must still stop recovery. Only local restore failures
        # make the original GET unavailable for this pump.
        capability = self.client.capability
        try:
            job = connect.restore_persisted_capability_job(capability, metadata)
        except connect.ConnectError:
            raise MetadataUnavailable("invalid upload metadata") from None
        if stamp != identity(job, req).encode():
            raise MetadataUnavailable("unbound upload metadata")
        return job

    def exchange(self, req, remaining, *, get=False, upload=None):
        # Charge discovery and the fresh signed exchange to the same pump budget.
        self.channel.discovery_deadline = time.time_ns() + min(WINDOW_NS, int(remaining() * 1e9))
        try:
            if get:
                job = self.restore(req)
            elif upload is not None:
                job, body = upload
            else:
                job, body = wire.prepare(self.client.capability, req)
                self.freeze(job, req)
            self.channel.fingerprint = identity(job, req)
            self.calls.append("get" if get else req.operation)
            deadline = time.time_ns() + int(remaining() * 1e9)
            self.channel.discovery_deadline = min(deadline, self.channel.discovery_deadline)
            try:
                update = self.client.get(job) if get else self.client.submit(job, body)
            except connect.ConnectError as exc:
                if missing(exc, get):
                    return "missing"
                raise
            except (InvalidSignature, HTTPException, ValueError, httpx.TransportError):
                raise UnverifiedReply("unverified transport") from None
            answer = observation(update, req, get)
            remaining()
            return answer
        except DeliveryConflict:
            self.conflict = True
            raise
        except (connect.ConnectError, InvalidEffect, cp.CustodyInputError, OSError):
            raise LeadCaptureUnavailable("unverified lead job") from None

    @staticmethod
    def ready(intent, answer):
        require(answer.capture_phase == "prepared")
        return LeadReservation(
            intent, answer.fence_generation, datetime.fromisoformat(answer.reservation_expires_at)
        )

    def prepare(self, intent, remaining):
        return self.ready(intent, self.exchange(prepare_request(intent, self.route), remaining))

    def observe(self, reservation, remaining):
        request = control(reservation.intent, self.route, "status", reservation.fence_generation)
        answer = self.exchange(request, remaining)
        self.reservation = self.ready(reservation.intent, answer)
        return self.reservation

    def capture(self, intent, remaining):
        form = self.read_form(intent, remaining)
        now = self.clock()
        snapshot = uuid4()
        deadline = now + timedelta(minutes=2)
        raw, digest = signed_source(intent, form, self.signer, self.key_id, snapshot, now, deadline)
        ref = LeadUploadReference(
            handoff_id=intent.handoff_id,
            job_id=uuid4(),
            control_id=uuid4(),
            fence_generation=self.reservation.fence_generation,
            snapshot_id=snapshot,
            captured_at=now,
            recovery_deadline=deadline,
            artifact_size=len(raw),
            envelope_sha256=sha256(raw).hexdigest(),
            payload_digest=digest,
        )
        request = delivery_request(intent, ref, "upload")
        job, body = wire.prepare(self.client.capability, request, raw)
        try:
            self.freeze(job, request)
        except OSError:
            raise LeadCaptureUnavailable("upload metadata not durable") from None
        self.store.record_lead_upload(self.fire.fire_id, ref)
        answer = self.exchange(request, remaining, upload=(job, body))
        recovery = self.store.lead_recovery(self.fire)
        return self.resume(recovery, self.project(answer), remaining)

    def project(self, answer):
        self.receipt = answer.source_receipt
        return LeadObservation(
            handoff_id=UUID(answer.handoff_id),
            fence_generation=answer.fence_generation,
            observed_at=datetime.fromisoformat(answer.observed_at),
            phase=answer.capture_phase,
        )

    def status(self, recovery, remaining):
        reservation = recovery.reservation
        capture = None
        if recovery.upload is not None:
            upload = delivery_request(reservation.intent, recovery.upload, "upload")
            try:
                previous = self.exchange(upload, remaining, get=True)
            except (UnresolvedDelivery, MetadataUnavailable):
                # Neither proves whether binding committed. Probe exactly as for
                # an unfinished mapping. Never infer loss from the lookup alone.
                previous = None
            if previous != "missing":
                capture = upload.payload.capture.model_dump()
            if previous is None:
                # Mapped but unfinished. A bind may not have committed yet.
                probe = control(
                    reservation.intent, self.route, "status", reservation.fence_generation, capture
                )
                try:
                    return self.project(self.exchange(probe, remaining))
                except DeliveryConflict:
                    self.conflict = False
                    capture = None
        req = control(
            reservation.intent, self.route, "status", reservation.fence_generation, capture
        )
        return self.project(self.exchange(req, remaining))

    def settle(self, recovery, status, remaining):
        intent = recovery.reservation.intent
        capture = None
        if status.phase == "upload_possible":
            capture = delivery_request(
                intent, recovery.upload, "upload"
            ).payload.capture.model_dump()
        request = control(
            intent, self.route, "settle", status.fence_generation, capture, recovery.operations
        )
        try:
            self.exchange(request, remaining)
        except (UnresolvedDelivery, UnverifiedReply):
            # A settlement may have committed before the reply became unusable.
            # Reconcile always requires a new authenticated status, even on success.
            return

    def resume(self, recovery, status, remaining):
        require(status.phase == "custodied")
        require(
            status.fence_generation
            in (recovery.reservation.fence_generation, recovery.reservation.fence_generation + 1)
        )
        intent = recovery.reservation.intent
        capture = delivery_request(intent, recovery.upload, "upload").payload.capture.model_dump()
        request = control(
            intent, self.route, "resume", status.fence_generation, capture, recovery.operations
        )
        answer = self.exchange(request, remaining)
        return completion(answer, recovery.upload.job_id, self.receipt)
