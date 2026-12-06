"""Late-entry grants: who may edit a round's predictions after its deadline.

`can_edit` is the single check the predictions routes and round page use:
the round is open for everyone, or this user holds an unexpired grant.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.lineups import is_open
from app.models.late_entry import LateEntryGrant
from app.models.round import Round


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def active_grant(round_id: int, user_id: int) -> LateEntryGrant | None:
    return (
        db.session.query(LateEntryGrant)
        .filter(
            LateEntryGrant.round_id == round_id,
            LateEntryGrant.user_id == user_id,
            LateEntryGrant.expires_at > _utcnow(),
        )
        .one_or_none()
    )


def granted_round(season: int, user_id: int) -> Round | None:
    """The round this user currently holds a live grant for, if any."""
    return (
        db.session.query(Round)
        .join(LateEntryGrant, LateEntryGrant.round_id == Round.id)
        .filter(
            Round.season == season,
            LateEntryGrant.user_id == user_id,
            LateEntryGrant.expires_at > _utcnow(),
        )
        .order_by(Round.round_number.desc())
        .first()
    )


def can_edit(rd: Round, user_id: int) -> bool:
    return is_open(rd) or active_grant(rd.id, user_id) is not None


def edit_until(rd: Round, user_id: int) -> datetime | None:
    """When this user's editing closes: the deadline, or their grant's expiry."""
    if is_open(rd):
        return rd.predictions_deadline
    g = active_grant(rd.id, user_id)
    return g.expires_at if g else rd.predictions_deadline


def round_grants(round_id: int) -> list[LateEntryGrant]:
    """Unexpired grants on a round, for the admin page."""
    return (
        db.session.query(LateEntryGrant)
        .filter(
            LateEntryGrant.round_id == round_id,
            LateEntryGrant.expires_at > _utcnow(),
        )
        .order_by(LateEntryGrant.expires_at.asc())
        .all()
    )


def grant(round_id: int, user_id: int, minutes: int) -> LateEntryGrant:
    """Create or extend a grant. Caller commits."""
    expires = _utcnow() + timedelta(minutes=minutes)
    g = (
        db.session.query(LateEntryGrant)
        .filter_by(round_id=round_id, user_id=user_id)
        .one_or_none()
    )
    if g is None:
        g = LateEntryGrant(round_id=round_id, user_id=user_id, expires_at=expires)
        db.session.add(g)
    else:
        g.expires_at = expires
    return g


def revoke(round_id: int, user_id: int) -> None:
    """Caller commits."""
    db.session.query(LateEntryGrant).filter_by(round_id=round_id, user_id=user_id).delete()
