"""Audited retirement markers: original inventory history is never deleted."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.extensions import db
from app.models import utcnow


class InventoryTransition(db.Model):
    __tablename__ = "inventory_transitions"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    source_sha256: Mapped[str] = mapped_column(db.String(64), unique=True)
    manifest_sha256: Mapped[str] = mapped_column(db.String(64))
    protected_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    previous_state: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)


class ArchivedInventoryOperation(db.Model):
    __tablename__ = "inventory_archived_operations"
    operation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_operations.id", ondelete="RESTRICT"), primary_key=True
    )
    transition_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_transitions.id", ondelete="RESTRICT"), index=True
    )


class RetiredCatalogEntry(db.Model):
    __tablename__ = "inventory_retired_catalog"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('ingredient','supplier','category','presentation','menu_item')",
            name="valid_kind",
        ),
    )
    kind: Mapped[str] = mapped_column(db.String(20), primary_key=True)
    object_id: Mapped[int] = mapped_column(primary_key=True)
    transition_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("inventory_transitions.id", ondelete="RESTRICT"), index=True
    )
