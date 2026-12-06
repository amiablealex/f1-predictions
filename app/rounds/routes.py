"""Round-view blueprint.

Read-only views of rounds:
  - /results                              season list (yours)
  - /results/u/<username>                 season list (a friend's, locked rounds only)
  - /round/current                        redirect to current round detail
  - /round/<season>/<round>               round detail (yours)
  - /round/<season>/<round>/u/<username>  round detail (a friend's, locked only)
  - /round/<season>/<round>/classification  full session results (anyone)

Friend variants enforce two preconditions: the viewer and friend share at
least one league, and the round (or rounds) must be locked. Friend lists
are pre-filtered to locked-only so navigation can't reveal an unsubmitted
prediction.
"""
from __future__ import annotations

from dataclasses import dataclass

from flask import Blueprint, abort, current_app, redirect, render_template, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.prediction import PredictionScore
from app.models.round import Round, RoundState, SessionStatus, SessionType
from app.models.user import User
from app.utils import (
    get_current_round,
    get_neighbour_rounds,
    get_round_by_number,
    load_round_state,
    round_status_summary,
    user_leagues,
)

rounds_bp = Blueprint("rounds", __name__, template_folder="../templates")


# =============================================================================
# Helpers
# =============================================================================


@dataclass
class RoundListEntry:
    round: Round
    status_label: str
    status_class: str
    points: int | None  # None means "not yet scored" (don't show 0)
    chip: str | None = None   # css key ('double'|'triple'|'pq') if a chip was played


def _build_list_rows(season: int, user_id: int) -> list[RoundListEntry]:
    """Build the rows for the season list.

    Only locked rounds appear — an unlocked round has nothing meaningful
    to show (no scores, predictions still editable). Ordered newest first
    so the most relevant round is at the top.
    """
    rounds = (
        db.session.query(Round)
        .options(selectinload(Round.sessions))
        .filter(Round.season == season,
                Round.predictions_locked.is_(True))
        .order_by(Round.round_number.desc())
        .all()
    )
    if not rounds:
        return []

    round_ids = [r.id for r in rounds]
    sums = dict(
        db.session.query(PredictionScore.round_id, func.sum(PredictionScore.points))
        .filter(PredictionScore.user_id == user_id,
                PredictionScore.round_id.in_(round_ids))
        .group_by(PredictionScore.round_id)
        .all()
    )

    from app import chips
    plays = chips.plays_for_rounds(round_ids, [user_id])

    out: list[RoundListEntry] = []
    for r in rounds:
        label, css = round_status_summary(r)
        if r.state in (RoundState.IN_PROGRESS, RoundState.COMPLETED):
            points = int(sums.get(r.id, 0) or 0)
        else:
            points = None
        out.append(RoundListEntry(
            round=r,
            status_label=label,
            status_class=css,
            points=points,
            chip=chips.CSS[plays[(user_id, r.id)].chip] if (user_id, r.id) in plays else None,
        ))
    return out


_RESULTS_INCOMING = {
    SessionStatus.IN_PROGRESS,
    SessionStatus.PENDING_RESULTS,
    SessionStatus.PROVISIONAL,
}


def _results_incoming(state) -> bool:
    """A session is live or its results are still arriving — the round page
    reloads itself while this holds."""
    return any(s.status in _RESULTS_INCOMING for s in state.sessions.values())


def _users_share_a_league(a_id: int, b_id: int) -> bool:
    from app.models.league import LeagueMembership
    a_leagues = {m.league_id for m in db.session.query(LeagueMembership)
                 .filter_by(user_id=a_id).all()}
    if not a_leagues:
        return False
    return db.session.query(LeagueMembership).filter(
        LeagueMembership.user_id == b_id,
        LeagueMembership.league_id.in_(a_leagues),
    ).first() is not None


# =============================================================================
# Season list
# =============================================================================


@dataclass
class ChartBar:
    round: Round
    points: int | None      # None: not scored yet, or sat out
    height: float           # % of chart height
    kind: str               # 'scored' | 'missed' | 'future'
    chip: str | None = None # css key of the chip played that round


def _season_chart(season: int, user_id: int) -> dict | None:
    """One column per round of the calendar; bars fill in as rounds are
    scored, unplayed rounds show as dots. None until anything is scored."""
    rounds = (
        db.session.query(Round)
        .filter(Round.season == season)
        .order_by(Round.round_number.asc())
        .all()
    )
    scored_ids = {r.id for r in rounds if r.state in (RoundState.IN_PROGRESS, RoundState.COMPLETED)}
    if not scored_ids:
        return None

    mine = {
        rid: int(pts) for rid, pts in db.session.query(
            PredictionScore.round_id, func.coalesce(func.sum(PredictionScore.points), 0),
        )
        .filter(PredictionScore.user_id == user_id, PredictionScore.round_id.in_(scored_ids))
        .group_by(PredictionScore.round_id)
        .all()
    }
    scale = max(25, -(-max(mine.values(), default=0) // 25) * 25)   # next multiple of 25

    from app import chips
    plays = chips.plays_for_rounds([*scored_ids], [user_id])   # `list` is a view here

    bars = []
    for r in rounds:
        pts = mine.get(r.id)
        kind = "future" if r.id not in scored_ids else ("missed" if pts is None else "scored")
        play = plays.get((user_id, r.id))
        bars.append(ChartBar(round=r, points=pts, height=round(100 * (pts or 0) / scale, 1), kind=kind,
                             chip=chips.CSS[play.chip] if play else None))

    total = sum(mine.values())
    return {
        "bars": bars,
        "scale": scale,
        "total": total,
        # Same basis as the leaderboard's pprp: rounds with any score row.
        "per_round": round(total / len(mine), 1) if mine else None,
        "label_rounds": {1, len(rounds)} | {n for n in range(5, len(rounds), 5)},
    }


@rounds_bp.route("/results")
@login_required
def list():
    season = current_app.config["F1_SEASON"]
    rows = _build_list_rows(season, current_user.id)
    return render_template(
        "rounds/list.html",
        chart=_season_chart(season, current_user.id),
        rows=rows,
        season=season,
        is_self=True,
        viewed_user=current_user,
        title="Results",
    )


@rounds_bp.route("/results/u/<username>")
@login_required
def list_friend(username: str):
    friend = db.session.query(User).filter_by(username=username).one_or_none()
    if friend is None:
        abort(404)
    if friend.id == current_user.id:
        return redirect(url_for("rounds.list"))
    if not _users_share_a_league(current_user.id, friend.id):
        abort(403)

    season = current_app.config["F1_SEASON"]
    rows = _build_list_rows(season, friend.id)
    return render_template(
        "rounds/list.html",
        chart=_season_chart(season, friend.id),
        rows=rows,
        season=season,
        is_self=False,
        viewed_user=friend,
        title=f"{friend.username} · results",
    )


# =============================================================================
# Round detail
# =============================================================================


@rounds_bp.route("/round/current")
@login_required
def current():
    rd = get_current_round(current_app.config["F1_SEASON"])
    if rd is None:
        return render_template("rounds/empty.html", title="Round")
    return redirect(url_for("rounds.view", season=rd.season, round_number=rd.round_number))


@rounds_bp.route("/round/<int:season>/<int:round_number>")
@login_required
def view(season: int, round_number: int):
    from app.late_entry import can_edit

    rd = get_round_by_number(season, round_number)
    if rd is None:
        abort(404)
    state = load_round_state(rd.id, current_user.id)
    prev_rd, next_rd = get_neighbour_rounds(rd, locked_only=True)
    return render_template(
        "rounds/round.html",
        state=state,
        prev_round=prev_rd,
        next_round=next_rd,
        is_self=True,
        can_edit=can_edit(rd, current_user.id),
        viewed_user=current_user,
        leagues=user_leagues(current_user.id),
        friend_username=None,
        auto_refresh=_results_incoming(state),
        title=rd.display_label,
    )


_TAB_SESSIONS = {
    "sprint": SessionType.SPRINT_RACE,
    "quali": SessionType.QUALIFYING,
    "race": SessionType.RACE,
}


@rounds_bp.route("/round/<int:season>/<int:round_number>/classification")
@login_required
def classification(season: int, round_number: int):
    """Full result of one session, as the scoring engine currently sees it.

    Not user-specific. `s` picks the tab (sprint/quali/race; defaults to the
    latest session with results). `u` is the friend whose round the viewer
    came from, so the back link returns there.
    """
    from flask import request
    from app import classification as cls
    from app.models.result import SessionResult
    from app.models.round import Session

    rd = get_round_by_number(season, round_number)
    if rd is None:
        abort(404)
    sessions = {
        s.session_type: s for s in db.session.query(Session)
        .options(selectinload(Session.results).joinedload(SessionResult.actual_driver))
        .filter(Session.round_id == rd.id)
        .all()
    }
    tabs = (["sprint"] if rd.has_sprint else []) + ["quali", "race"]
    tab = request.args.get("s")
    if tab not in tabs:
        with_results = [t for t in tabs
                        if sessions.get(_TAB_SESSIONS[t]) and sessions[_TAB_SESSIONS[t]].results]
        tab = with_results[-1] if with_results else "quali"
    session = sessions.get(_TAB_SESSIONS[tab])

    friend = None
    u = request.args.get("u")
    if u and u != current_user.username and rd.predictions_locked:
        f = db.session.query(User).filter_by(username=u).one_or_none()
        if f is not None and _users_share_a_league(current_user.id, f.id):
            friend = f
    if friend:
        back_url = url_for("rounds.view_friend", season=season, round_number=round_number,
                           username=friend.username)
        back_label = f"{friend.username}'s picks"
    else:
        back_url = url_for("rounds.view", season=season, round_number=round_number)
        back_label = "Your picks"

    results = [*session.results] if session else []
    prev_rd, next_rd = get_neighbour_rounds(rd, locked_only=True)
    return render_template(
        "rounds/classification.html",
        rd=rd,
        tabs=tabs,
        tab=tab,
        session=session,
        view=cls.build(tab, results, [*rd.round_drivers]),
        back_url=back_url,
        back_label=back_label,
        friend_username=friend.username if friend else None,
        prev_round=prev_rd,
        next_round=next_rd,
        auto_refresh=session is not None and session.status in _RESULTS_INCOMING,
        title=f"{rd.display_label} · classification",
    )


@rounds_bp.route("/round/<int:season>/<int:round_number>/u/<username>")
@login_required
def view_friend(season: int, round_number: int, username: str):
    rd = get_round_by_number(season, round_number)
    if rd is None:
        abort(404)
    if not rd.predictions_locked:
        abort(403)
    friend = db.session.query(User).filter_by(username=username).one_or_none()
    if friend is None:
        abort(404)
    if friend.id == current_user.id:
        return redirect(url_for("rounds.view", season=season, round_number=round_number))
    if not _users_share_a_league(current_user.id, friend.id):
        abort(403)

    state = load_round_state(rd.id, friend.id)
    prev_rd, next_rd = get_neighbour_rounds(rd, locked_only=True)
    return render_template(
        "rounds/round.html",
        state=state,
        prev_round=prev_rd,
        next_round=next_rd,
        is_self=False,
        can_edit=False,
        viewed_user=friend,
        leagues=user_leagues(current_user.id),
        friend_username=friend.username,
        auto_refresh=_results_incoming(state),
        title=f"{friend.username} · {rd.display_label}",
    )
