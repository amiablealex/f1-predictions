"""Chip plays.

One row per chip a user plays on a round. A user may hold one of each chip
per half-season (Config.CHIPS_SPLIT_ROUND) and play at most one chip per
round; both rules are enforced by unique constraints.

`chip` is a plain string with a CHECK constraint rather than a Postgres
enum, to avoid the enum-case mismatch; valid values live in app/chips.py.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, SmallInteger, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.extensions import db


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ChipPlay(db.Model):
    __tablename__ = "chip_plays"
    __table_args__ = (
        UniqueConstraint("user_id", "season", "half", "chip", name="uq_chip_user_season_half_chip"),
        UniqueConstraint("user_id", "round_id", name="uq_chip_user_round"),
        CheckConstraint("chip IN ('double', 'triple', 'post_quali')", name="ck_chip_plays_chip"),
        CheckConstraint("half IN (1, 2)", name="ck_chip_plays_half"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    round_id: Mapped[int] = mapped_column(ForeignKey("rounds.id", ondelete="CASCADE"), nullable=False, index=True)
    season: Mapped[int] = mapped_column(Integer, nullable=False)
    half: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    chip: Mapped[str] = mapped_column(String(16), nullable=False)

    # Double Driver: the master Driver picked (matched against predicted_driver_id).
    driver_id: Mapped[int | None] = mapped_column(ForeignKey("drivers.id", ondelete="RESTRICT"))
    # Triple: the entry, in PredictionScore terms.
    target_kind: Mapped[str | None] = mapped_column(String(20))
    target_position: Mapped[int | None] = mapped_column(Integer)
    target_special_key: Mapped[str | None] = mapped_column(String(40))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    user = relationship("User")
    round = relationship("Round")
    driver = relationship("Driver")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ChipPlay user={self.user_id} round={self.round_id} {self.chip}>"
