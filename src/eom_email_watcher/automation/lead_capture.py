"""Internal metadata for reserving an exact message before RAW capture."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from connect_automate import connect
from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from ..config import normalize_validated_address

_UPLOAD_TYPE = "application/json"
_UPLOAD_NAME = "signed-form.json"
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Reference = Annotated[str, Field(min_length=1, max_length=512)]
_Revision = Annotated[int, Field(ge=1, le=2147483647)]


class _Metadata(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always", strict=True
    )


class LeadBodyRule(_Metadata):
    """Trusted in-process rule. Public rule parsing only accepts attachment rules."""

    name: Annotated[str, Field(min_length=1, max_length=80)]
    source_kind: Literal["message_body"] = "message_body"
    provider: Literal["gmail"]
    account_id: _Reference
    mailbox_identity_key: _Digest
    sender: _Reference
    route_digest: _Digest

    @field_validator("sender")
    @classmethod
    def _exact_sender(cls, value: str) -> str:
        if normalize_validated_address(value) != value:
            raise ValueError("lead selector requires a normalized sender")
        return value


class LeadCaptureTarget(_Metadata):
    host_id: UUID4
    organization_id: UUID4
    namespace_id: UUID4
    enrolled_machine_id: UUID4
    proof_reference: UUID4
    policy_id: UUID4
    policy_version: _Revision
    route_digest: _Digest


class LeadCaptureIntent(_Metadata):
    target: LeadCaptureTarget
    handoff_id: UUID4
    control_id: UUID4
    job_id: UUID4
    receiver_event_id: UUID4
    watcher_event_id: _Digest
    rule_id: UUID4
    rule_version: _Revision
    physical_message_id: _Reference
    rule: LeadBodyRule
    created_at: AwareDatetime


class LeadUploadReference(_Metadata):
    """Only the identity needed to recover the signed, transient upload."""

    handoff_id: UUID4
    job_id: UUID4
    control_id: UUID4
    fence_generation: _Revision
    snapshot_id: UUID4
    captured_at: AwareDatetime
    recovery_deadline: AwareDatetime
    artifact_size: Annotated[int, Field(ge=1, le=2 * 1024 * 1024)]
    envelope_sha256: _Digest
    payload_digest: _Digest

    @classmethod
    def prepare(
        cls,
        capability: connect.DiscoveredCapability,
        reservation: LeadReservation,
        signed_source: bytes,
        *,
        snapshot_id: UUID,
        captured_at: datetime,
        recovery_deadline: datetime,
        payload_digest: str,
    ) -> tuple[LeadUploadReference, connect.PreparedCapabilityJob]:
        job = connect.prepare_capability_job(
            capability,
            signed_source,
            _UPLOAD_TYPE,
            _UPLOAD_NAME,
            artifact_id=str(snapshot_id),
        )
        reference = cls(
            handoff_id=reservation.intent.handoff_id,
            job_id=UUID(job.job_id),
            control_id=uuid4(),
            fence_generation=reservation.fence_generation,
            snapshot_id=snapshot_id,
            captured_at=captured_at,
            recovery_deadline=recovery_deadline,
            artifact_size=job.artifact.byte_size,
            envelope_sha256=job.artifact.sha256,
            payload_digest=payload_digest,
        )
        return reference, job

    def restore(self, capability: connect.DiscoveredCapability) -> connect.PreparedCapabilityJob:
        return connect.restore_capability_job(
            capability,
            job_id=str(self.job_id),
            artifact_id=str(self.snapshot_id),
            media_type=_UPLOAD_TYPE,
            byte_size=self.artifact_size,
            sha256=self.envelope_sha256,
            filename=_UPLOAD_NAME,
        )


class LeadDeliveryReceipt(_Metadata):
    """Receiver completion scoped to one queued upload."""

    job_id: UUID4
    organization_id: UUID4
    event_id: UUID4
    payload_digest: _Digest
    lead_id: UUID4


@dataclass(frozen=True)
class LeadReservation:
    intent: LeadCaptureIntent
    fence_generation: int
    expires_at: datetime


class LeadCaptureUnavailable(RuntimeError):
    """A current reservation or source cannot be established."""


class LeadCaptureAdapter(Protocol):
    def prepare(self, intent: LeadCaptureIntent, remaining: Callable[[], float]) -> LeadReservation:
        """Reserve the intent or raise LeadCaptureUnavailable, including on uncertainty."""

    def observe(
        self, reservation: LeadReservation, remaining: Callable[[], float]
    ) -> LeadReservation:
        """Return the current open reservation or raise LeadCaptureUnavailable."""

    def capture(
        self, intent: LeadCaptureIntent, remaining: Callable[[], float]
    ) -> LeadDeliveryReceipt | None:
        """Consume one RAW capture, freezing its reference before any upload."""

    def recover(
        self, intent: LeadCaptureIntent, upload: LeadUploadReference, remaining: Callable[[], float]
    ) -> LeadDeliveryReceipt | None:
        """Reconcile by reference and return the acknowledged lead, if available."""
