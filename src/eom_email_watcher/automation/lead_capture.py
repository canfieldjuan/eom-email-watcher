"""Internal metadata for reserving an exact message before RAW capture."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, Protocol

from pydantic import UUID4, AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from ..config import normalize_validated_address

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

    def capture(self, intent: LeadCaptureIntent, remaining: Callable[[], float]) -> None:
        """Consume one transient RAW capture inside the current dispatch."""
