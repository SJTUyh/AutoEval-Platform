"""Planning jobs, frozen planning artifacts and preflight coordination."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from autoeval.infrastructure.models import Base, Record


class PlanningArtifact(Record, Base):
    __tablename__ = "planning_artifact"
    kind: Mapped[str] = mapped_column(String(24))
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(String(256))
    payload: Mapped[dict] = mapped_column(JSONB)


class PlanningJob(Record, Base):
    __tablename__ = "planning_job"
    kind: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(24), default="pending")
    payload: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict | None] = mapped_column(JSONB)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Worker uses a session advisory lock; running jobs may be resumed after worker death.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class PreflightWorkerHeartbeat(Base):
    __tablename__ = "preflight_worker_heartbeat"
    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PreflightSlot(Base):
    """A queued dataset or its durable reservation for an owned SSH container."""

    __tablename__ = "preflight_slot"
    owner_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("planning_job.id", ondelete="RESTRICT"))
    task_id: Mapped[str] = mapped_column(String(256))
    host_fingerprint: Mapped[str] = mapped_column(String(64))
    cache_key: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    occupied: Mapped[bool] = mapped_column(default=False)
    __table_args__ = (
        Index("ix_preflight_slot_host", "host_fingerprint", "occupied"),
        Index("ix_preflight_slot_job", "job_id"),
        Index(
            "uq_preflight_slot_active_check",
            "cache_key",
            unique=True,
            postgresql_where=text("occupied"),
        ),
    )
