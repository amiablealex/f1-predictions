"""LateEntryGrant — lets one player edit one locked round until a set time.

Granted from the admin round page. The round itself stays locked for
everyone else; the grant only widens the edit check for its user.
Expiry is just a timestamp check, so stale rows are harmless.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.extensions import db


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LateEntryGrant(db.Model):
    __tablename__ = "late_entry_grants"
    __table_args__ = (
        UniqueConstraint("round_id", "user_id", name="uq_late_entry_round_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    round_id: Mapped[int] = mapped_column(
        ForeignKey("rounds.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False,
    )

    round = relationship("Round")
    user = relationship("User")
