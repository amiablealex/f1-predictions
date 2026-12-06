"""Scheduled job functions.

Each job is a plain callable taking (app, client) — APScheduler in the
worker process schedules them at fixed intervals; admin routes in the web
service can call them on demand. Jobs run inside an app context so
SQLAlchemy works.

All jobs are idempotent. Crash mid-job, restart, re-run — same end state.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from flask import Flask, current_app
from sqlalchemy.orm import joinedload

from app.api.exceptions import (
    JolpicaError,
    JolpicaNotFoundError,
    JolpicaTransientError,
)
from app.api.jolpica import JolpicaClient
from app.api.openf1 import OpenF1Client, OpenF1Unavailable, build_openf1_client
from app.extensions import db
from app.models.driver import Driver, RoundDriver
from app.models.prediction import (
    DnfCountPrediction,
    FastestLapPrediction,
    PlacesGainedPrediction,
    PoleTimePrediction,
    QualiHeadToHeadPrediction,
    QualiNthPrediction,
    QualiRandomDriverPrediction,
    SpecialPrediction,
    Top3QualiPrediction,
    Top3SprintPrediction,
    Top10Prediction,
)
from app.models.pitstop import PitStop
from app.models.result import SessionResult
from app.models.special import SpecialOutcome
from app.models.round import (
    Round,
    RoundState,
    ScoringPhase,
    Session,
    SessionStatus,
    SessionType,
)
from app.scoring.engine import UserPredictions, build_phase_scores
from app.scoring.provisional import describe as describe_missing
from app.scoring.provisional import missing_inputs, withheld_for_session
from worker.openf1_fallback import FallbackSkipped, OpenF1Fallback, fallback_due
from worker.ingest import (
    PHASE_KINDS,
    copy_round_drivers_from_previous,
    ingest_pit_stops,
    ingest_qualifying_results,
    ingest_race_results,
    replace_phase_scores,
    session_triggers_phase,
    update_round_state,
    upsert_drivers,
    upsert_round_drivers_from_entries,
    upsert_round_with_sessions,
    upsert_special_outcomes,
)

log = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# =============================================================================
# Job 1: schedule sync
# =============================================================================


def schedule_sync_job(app: Flask, client: JolpicaClient) -> None:
    """Pull season schedule from Jolpica → upsert Round + Session rows.

    Also seeds RoundDriver for newly-created upcoming rounds by copying
    from the most recent round in the same season.
    """
    season = app.config["F1_SEASON"]
    log.info("schedule_sync: fetching season %d", season)
    try:
        api_rounds = client.get_season_schedule(season)
    except JolpicaError as exc:
        log.error("schedule_sync: API error: %s", exc)
        return

    with app.app_context():
        for api_round in api_rounds:
            rd = upsert_round_with_sessions(db.session, api_round)
            # Seed RoundDriver if empty (will be refreshed from results
            # once the first session of the round completes).
            if not rd.round_drivers:
                copied = copy_round_drivers_from_previous(db.session, rd)
                if copied:
                    log.info(
                        "schedule_sync: seeded %d RoundDriver rows for %s/round %d",
                        copied, rd.season, rd.round_number,
                    )
        db.session.commit()
    log.info("schedule_sync: done (%d rounds)", len(api_rounds))


# =============================================================================
# Job 2: master driver list sync
# =============================================================================


def driver_master_sync_job(app: Flask, client: JolpicaClient) -> None:
    """Refresh the master Driver list for the season."""
    season = app.config["F1_SEASON"]
    log.info("driver_master_sync: season %d", season)
    try:
        api_drivers = client.get_season_drivers(season)
    except JolpicaError as exc:
        log.error("driver_master_sync: API error: %s", exc)
        return
    with app.app_context():
        upsert_drivers(db.session, api_drivers)
        db.session.commit()
    log.info("driver_master_sync: %d drivers", len(api_drivers))


# =============================================================================
# Job 3: session state transitions
# =============================================================================


def session_state_transitions_job(app: Flask, client: JolpicaClient) -> None:
    """Walk session statuses forward based on the wall clock.

      upcoming      → in_progress       at scheduled_start
      in_progress   → pending_results   at scheduled_start + duration
    Sessions in `pending_results` are picked up by results_poll_job.
    """
    durations = app.config["SESSION_DURATION_MINUTES"]
    timeout_hours = app.config["RESULTS_PENDING_TIMEOUT_HOURS"]
    now = _utcnow()

    with app.app_context():
        # Only consider sessions of rounds that aren't fully done.
        sessions = (
            db.session.query(Session)
            .join(Round)
            .filter(Round.state != RoundState.COMPLETED)
            .all()
        )
        changed = 0
        for s in sessions:
            sched_start = s.scheduled_start
            if sched_start is None:
                continue
            if s.status == SessionStatus.UPCOMING and now >= sched_start:
                s.status = SessionStatus.IN_PROGRESS
                changed += 1
                log.info("session_state: %s round %d → in_progress",
                         s.session_type.value, s.round_id)
            if s.status == SessionStatus.IN_PROGRESS:
                duration_min = durations.get(s.session_type.value, 120)
                if now >= sched_start + timedelta(minutes=duration_min):
                    if s.session_type == SessionType.SPRINT_QUALI:
                        # Sprint qualifying is deadline-only — Jolpica has
                        # no SQ endpoint, so we don't fetch anything. Just
                        # mark it completed once the session window passes.
                        s.status = SessionStatus.COMPLETED
                        s.results_fetched_at = now
                    else:
                        s.status = SessionStatus.PENDING_RESULTS
                    changed += 1
                    log.info("session_state: %s round %d → %s",
                             s.session_type.value, s.round_id, s.status.value)
            if s.status == SessionStatus.PENDING_RESULTS and s.results_fetched_at is None:
                # If pending too long, log a warning so admin can investigate.
                if now >= sched_start + timedelta(hours=timeout_hours):
                    log.warning(
                        "session_state: %s round %d has been pending >%dh — admin investigate",
                        s.session_type.value, s.round_id, timeout_hours,
                    )
        # Roll up round states
        for round_obj in {s.round for s in sessions}:
            update_round_state(db.session, round_obj)

        # Commit unconditionally: a round roll-up can change even when no
        # session did this tick (e.g. after an admin data fix).
        db.session.commit()


# =============================================================================
# Job 4: results polling
# =============================================================================


def _drivers_by_ref(season_driver_refs: set[str]) -> dict[str, Driver]:
    """Fetch master Driver rows for a set of driver refs."""
    if not season_driver_refs:
        return {}
    rows = db.session.query(Driver).filter(Driver.driver_ref.in_(season_driver_refs)).all()
    return {d.driver_ref: d for d in rows}


def _drivers_for_entries(api_results: list) -> dict[str, Driver]:
    """Master Driver rows for a result set, creating any the master list
    doesn't have yet (a reserve's debut). Without this their result rows
    would be skipped and their seat would score as a DNS."""
    known = _drivers_by_ref({e.driver_ref for e in api_results})
    missing = [
        e.driver for e in api_results
        if e.driver_ref not in known and getattr(e, "driver", None) is not None
    ]
    if missing:
        log.info("results: adding new drivers %s", ", ".join(d.driver_ref for d in missing))
        known.update(upsert_drivers(db.session, missing))
    return known

def _race_results_complete(
    api_results: list,
    session_obj: Session,
) -> tuple[bool, str]:
    """Validate completeness of fetched race-style results before ingest.

    Returns (is_complete, reason). If the session has been pending past
    the configured grace period, accepts whatever's available so we
    don't retry indefinitely when upstream data is permanently
    incomplete.

    Completeness criteria for race / sprint race:
      - At least one row in results
      - grid populated on >=80% of rows (allows a couple of DNS/DNQ
        oddities while still catching the case where the entire grid
        field is missing)
      - At least one row flagged as the fastest-lap setter

    Qualifying is not gated here — its data shape is simpler and the
    late-classification failure mode that motivated this gate doesn't
    apply to quali results.
    """
    grace_hours = current_app.config.get("RESULTS_PENDING_TIMEOUT_HOURS", 6)
    if session_obj.scheduled_start is not None:
        elapsed = _utcnow() - session_obj.scheduled_start
        if elapsed > timedelta(hours=grace_hours):
            return (True, f"past {grace_hours}h grace period; accepting partial data")

    total = len(api_results)
    if total == 0:
        return (False, "no result rows")

    grid_count = sum(1 for r in api_results if r.grid is not None)
    if grid_count < total * 0.8:
        return (False, f"grid populated on only {grid_count}/{total} rows")

    fl_count = sum(1 for r in api_results if r.is_fastest_lap)
    if fl_count == 0:
        return (False, "no row flagged as fastest-lap setter")

    return (True, "ok")

_POLLED_STATUSES = (SessionStatus.PENDING_RESULTS, SessionStatus.PROVISIONAL)


def results_poll_job(
    app: Flask, client: JolpicaClient, openf1: OpenF1Client | None = None,
) -> None:
    """For every session awaiting results or still provisional, fetch and ingest.

    With PROVISIONAL_RESULTS_ENABLED (default), any non-empty result set is
    ingested and scored straight away. If inputs are still missing (grid,
    fastest lap, pit stops, pole time) the session goes PROVISIONAL and is
    re-polled; once the data is complete, or RESULTS_FINALISE_AFTER_HOURS
    passes, it becomes COMPLETED. A provisional session whose data hasn't
    changed since the last poll is left untouched (rolled back).

    With the flag off, the old gate applies: race-style results wait until
    complete, and partial data is accepted after RESULTS_PENDING_TIMEOUT_HOURS.

    OpenF1 fallback (OPENF1_FALLBACK_ENABLED, provisional mode only): see
    worker/openf1_fallback.py. `openf1` is injected by tests; otherwise a
    client is built from config when the fallback is enabled.
    """
    with app.app_context():
        provisional_on = current_app.config.get("PROVISIONAL_RESULTS_ENABLED", True)
        fallback: OpenF1Fallback | None = None
        if provisional_on and openf1 is not None:
            fallback = OpenF1Fallback(openf1)
        elif provisional_on and current_app.config.get("OPENF1_FALLBACK_ENABLED", False):
            fallback = OpenF1Fallback(build_openf1_client(current_app.config))
        session_ids = [
            sid for (sid,) in db.session.query(Session.id)
            .filter(Session.status.in_(_POLLED_STATUSES))
            .order_by(Session.scheduled_start)
            .all()
        ]
        for sid in session_ids:
            # Re-fetch each time: an unchanged poll rolls back, expiring objects.
            s = db.session.get(Session, sid)
            if s is None or s.status not in _POLLED_STATUSES:
                continue
            _poll_session(app, client, s, provisional_on, fallback)


def _poll_session(
    app: Flask, client: JolpicaClient, s: Session, provisional_on: bool,
    fallback: OpenF1Fallback | None = None,
) -> None:
    round_obj = s.round
    prev_status = s.status
    before = _results_signature(s)
    log.info(
        "results_poll: trying %s for %d/%d",
        s.session_type.value, round_obj.season, round_obj.round_number,
    )
    try:
        _fetch_and_ingest_session(client, round_obj, s, gate=not provisional_on, fallback=fallback)
    except JolpicaNotFoundError:
        log.info(
            "results_poll: results not yet available for %s round %d",
            s.session_type.value, round_obj.round_number,
        )
        _finalise_if_overdue(app, s)
        return
    except JolpicaTransientError as exc:
        log.warning("results_poll: transient error, will retry: %s", exc)
        _finalise_if_overdue(app, s)
        return
    except JolpicaError as exc:
        db.session.rollback()
        log.exception("results_poll: hard error on %s round %d: %s",
                      s.session_type.value, round_obj.round_number, exc)
        return

    missing: set[str] = set()
    if provisional_on:
        missing = _apply_completeness(s)

    if (
        prev_status == SessionStatus.PROVISIONAL
        and s.status == SessionStatus.PROVISIONAL
        and _results_signature(s) == before
    ):
        db.session.rollback()
        log.info(
            "results_poll: %s round %d unchanged, still provisional (missing: %s)",
            s.session_type.value, round_obj.round_number, describe_missing(missing),
        )
        return

    # A round that somehow reached results with no lineup gets one built
    # from the entry list. Existing lineups are never rewritten here.
    try:
        _bootstrap_lineup_if_empty(client, round_obj)
    except JolpicaError as exc:
        log.warning("results_poll: lineup bootstrap failed: %s", exc)

    if s.status == SessionStatus.PROVISIONAL:
        log.info(
            "results_poll: %s round %d provisional (missing: %s)",
            s.session_type.value, round_obj.round_number, describe_missing(missing),
        )
    _commit_and_score(app, s)


_RECHECK_TYPES = (SessionType.QUALIFYING, SessionType.SPRINT_RACE, SessionType.RACE)


def results_recheck_job(app: Flask, client: JolpicaClient) -> None:
    """Re-fetch completed sessions from the last RESULTS_RECHECK_DAYS and
    re-score any that Jolpica has changed.

    Completed sessions are otherwise never fetched again, so a post-race
    penalty applied days later was missed (2026 R6, R7, R9). A re-fetch
    that would lose data (fewer rows, or an input that was present going
    missing) is discarded, as is anything Jolpica serves mid-edit.
    """
    with app.app_context():
        days = current_app.config.get("RESULTS_RECHECK_DAYS", 7)
        now = _utcnow()
        session_ids = [
            sid for (sid,) in db.session.query(Session.id)
            .filter(
                Session.status == SessionStatus.COMPLETED,
                Session.session_type.in_(_RECHECK_TYPES),
                Session.scheduled_start >= now - timedelta(days=days),
                Session.scheduled_start <= now,
            )
            .order_by(Session.scheduled_start)
            .all()
        ]
        for sid in session_ids:
            s = db.session.get(Session, sid)
            if s is not None and s.status == SessionStatus.COMPLETED:
                _recheck_session(app, client, s)


def _recheck_session(app: Flask, client: JolpicaClient, s: Session) -> None:
    label = f"{s.session_type.value} round {s.round.round_number}"
    before = _results_signature(s)
    missing_before = missing_inputs(s)
    try:
        _fetch_and_ingest_session(client, s.round, s, gate=False)
    except JolpicaError as exc:
        db.session.rollback()
        log.info("results_recheck: %s not re-checked: %s", label, exc)
        return
    db.session.flush()
    after = _results_signature(s)
    if after == before:
        db.session.rollback()
        return
    lost = missing_inputs(s) - missing_before
    if len(after[0]) < len(before[0]) or lost:
        db.session.rollback()
        log.warning(
            "results_recheck: %s re-fetch discarded, it would lose data (rows %d -> %d, newly missing: %s)",
            label, len(before[0]), len(after[0]), describe_missing(lost) if lost else "none",
        )
        return
    log.warning("results_recheck: %s changed upstream; re-scoring", label)
    s.status = SessionStatus.COMPLETED
    _commit_and_score(app, s)


def _results_signature(s: Session) -> tuple:
    """Everything an ingest can change for a session, read from the DB.

    Compared before and after a re-ingest of a provisional session to skip
    re-scoring when Jolpica hasn't published anything new.
    """
    rows = (
        db.session.query(
            SessionResult.position, SessionResult.car_number, SessionResult.status,
            SessionResult.grid_position, SessionResult.laps_completed,
            SessionResult.race_time_ms, SessionResult.is_fastest_lap,
            SessionResult.best_qualifying_time_ms,
        )
        .filter(SessionResult.session_id == s.id)
        .order_by(SessionResult.position)
        .all()
    )
    stops: list = []
    if s.session_type == SessionType.RACE:
        stops = (
            db.session.query(PitStop.driver_id, PitStop.stop_number, PitStop.lap)
            .filter(PitStop.round_id == s.round_id)
            .order_by(PitStop.driver_id, PitStop.stop_number)
            .all()
        )
    return (
        tuple(tuple(r) for r in rows),
        tuple(tuple(r) for r in stops),
        s.pole_time_ms,
    )


def _is_overdue(s: Session) -> bool:
    hours = current_app.config.get("RESULTS_FINALISE_AFTER_HOURS", 48)
    if s.scheduled_start is None:
        return False
    return _utcnow() >= s.scheduled_start + timedelta(hours=hours)


def _apply_completeness(s: Session) -> set[str]:
    """Set PROVISIONAL or COMPLETED on a freshly-ingested session."""
    missing = missing_inputs(s)
    if not missing:
        s.status = SessionStatus.COMPLETED
    elif _is_overdue(s):
        s.status = SessionStatus.COMPLETED
        log.warning(
            "results_poll: %s round %d finalised with data still missing (%s)",
            s.session_type.value, s.round_id, describe_missing(missing),
        )
    else:
        s.status = SessionStatus.PROVISIONAL
    return missing


def _finalise_if_overdue(app: Flask, s: Session) -> None:
    """After a failed poll: a provisional session past the cut-off is
    finalised with the data it already has."""
    db.session.rollback()
    if s.status != SessionStatus.PROVISIONAL or not _is_overdue(s):
        return
    log.warning(
        "results_poll: %s round %d finalised at cut-off (missing: %s)",
        s.session_type.value, s.round_id, describe_missing(missing_inputs(s)),
    )
    s.status = SessionStatus.COMPLETED
    _commit_and_score(app, s)


def _commit_and_score(app: Flask, s: Session) -> None:
    """Commit, roll up the round state, and re-score the session's phase."""
    db.session.commit()
    update_round_state(db.session, s.round)
    db.session.commit()
    phase = session_triggers_phase(s.session_type)
    if phase is not None:
        phase_scoring_job(app, s.round_id, phase)


def finalise_session(app: Flask, s: Session) -> None:
    """Admin: accept a provisional session's data as final."""
    s.status = SessionStatus.COMPLETED
    _commit_and_score(app, s)


def reassess_session(app: Flask, s: Session) -> None:
    """Admin: after a manual data fix, re-check completeness and re-score."""
    if s.status == SessionStatus.PROVISIONAL:
        _apply_completeness(s)
    if s.status in (SessionStatus.PROVISIONAL, SessionStatus.COMPLETED):
        _commit_and_score(app, s)
    else:
        db.session.commit()


def _check_race_results(api_results: list, session_obj: Session, gate: bool) -> None:
    if gate:
        complete, reason = _race_results_complete(api_results, session_obj)
        if not complete:
            raise JolpicaTransientError(
                f"{session_obj.session_type.value} results for round "
                f"{session_obj.round_id} incomplete: {reason}"
            )
    elif not api_results:
        raise JolpicaTransientError("no result rows")


def _fetch_and_ingest_session(
    client: JolpicaClient, round_obj: Round, session_obj: Session, gate: bool = True,
    fallback: OpenF1Fallback | None = None,
) -> None:
    """Dispatch to the right Jolpica endpoint, then write results to the DB.

    `gate=True` holds race-style results back until they look complete
    (the pre-provisional behaviour); `gate=False` ingests any non-empty set.
    `fallback` fills in from OpenF1 what Jolpica doesn't have yet.
    """
    season, round_no = round_obj.season, round_obj.round_number
    if session_obj.session_type == SessionType.QUALIFYING:
        try:
            api_results = client.get_qualifying_results(season, round_no)
        except JolpicaNotFoundError:
            if _openf1_full(fallback, round_obj, session_obj):
                return
            raise
        drivers = _drivers_for_entries(api_results)
        ingest_qualifying_results(db.session, session_obj, api_results, drivers)
        jolpica_pole = next((e.best_time_ms for e in api_results if e.position == 1), None)
        if jolpica_pole is not None:
            session_obj.results_source = "jolpica"
        elif session_obj.results_source == "manual" and session_obj.pole_time_ms is not None:
            pass   # admin-entered pole stands until Jolpica publishes one
        else:
            pole = _openf1_try(
                fallback, session_obj, "pole time",
                lambda: fallback.pole_time_ms(round_obj, session_obj),
            )
            if pole is not None:
                session_obj.pole_time_ms = pole
                session_obj.results_source = "openf1"
            elif session_obj.results_source is None:
                session_obj.results_source = "jolpica"
    elif session_obj.session_type == SessionType.RACE:
        try:
            api_results = client.get_race_results(season, round_no)
        except JolpicaNotFoundError:
            if _openf1_full(fallback, round_obj, session_obj):
                return
            raise
        if not api_results and not gate and _openf1_full(fallback, round_obj, session_obj):
            return
        _check_race_results(api_results, session_obj, gate)
        drivers = _drivers_for_entries(api_results)
        ingest_race_results(db.session, session_obj, api_results, drivers)
        from_openf1 = False

        # Grid: Jolpica often publishes the order hours before the grid.
        if sum(1 for e in api_results if e.grid is not None) < len(api_results) * 0.8:
            grid = _openf1_try(
                fallback, session_obj, "grid",
                lambda: fallback.grid(round_obj, session_obj),
            )
            if grid:
                for row in db.session.query(SessionResult).filter_by(session_id=session_obj.id):
                    if row.grid_position is None and row.car_number in grid:
                        row.grid_position = grid[row.car_number]
                        from_openf1 = True

        # Fetch pit-stops in the same pass — needed for specials.
        try:
            api_stops = client.get_pit_stops(season, round_no)
            stop_refs = {s.driver_ref for s in api_stops}
            stop_drivers = _drivers_by_ref(stop_refs)
            ingest_pit_stops(db.session, round_obj, api_stops, stop_drivers)
        except JolpicaNotFoundError:
            log.info("pit-stops not yet available for round %d", round_no)
            ref_by_number = dict(
                db.session.query(SessionResult.car_number, Driver.driver_ref)
                .join(Driver, Driver.id == SessionResult.actual_driver_id)
                .filter(SessionResult.session_id == session_obj.id)
                .all()
            )
            stops = _openf1_try(
                fallback, session_obj, "pit stops",
                lambda: fallback.pit_stops(round_obj, session_obj, ref_by_number),
            )
            if stops:
                ingest_pit_stops(
                    db.session, round_obj, stops, _drivers_by_ref(set(ref_by_number.values())),
                )
                from_openf1 = True

        session_obj.results_source = "openf1" if from_openf1 else "jolpica"
        _upsert_race_specials(round_obj, session_obj)
    elif session_obj.session_type == SessionType.SPRINT_RACE:
        api_results = client.get_sprint_race_results(season, round_no)
        _check_race_results(api_results, session_obj, gate)
        drivers = _drivers_for_entries(api_results)
        ingest_race_results(db.session, session_obj, api_results, drivers)
    elif session_obj.session_type == SessionType.SPRINT_QUALI:
        # Deadline-only, nothing to fetch. Only lands here via the admin
        # refresh button; complete it again rather than leave it pending.
        session_obj.status = SessionStatus.COMPLETED
        session_obj.results_fetched_at = _utcnow()
    else:
        log.warning("Unexpected session type for results poll: %s", session_obj.session_type)


def _upsert_race_specials(round_obj: Round, session_obj: Session) -> None:
    """Special outcomes from the freshly-ingested race + stops. Queried
    rather than read from relationship collections, which can still hold
    rows deleted by an ingest's replace."""
    upsert_special_outcomes(
        db.session, round_obj,
        race_results=(
            db.session.query(SessionResult)
            .filter_by(session_id=session_obj.id)
            .order_by(SessionResult.position)
            .all()
        ),
        pit_stops=db.session.query(PitStop).filter_by(round_id=round_obj.id).all(),
    )


def _openf1_due(s: Session) -> bool:
    return fallback_due(
        s,
        current_app.config["SESSION_DURATION_MINUTES"],
        current_app.config.get("OPENF1_FALLBACK_DELAY_MINUTES", 30),
        _utcnow(),
    )


def _openf1_try(fallback: OpenF1Fallback | None, s: Session, what: str, fn):
    """Run an OpenF1 lookup if the fallback is on and the session is old
    enough for OpenF1's free tier. Any failure means "not this poll"."""
    if fallback is None or not _openf1_due(s):
        return None
    try:
        return fn()
    except (OpenF1Unavailable, FallbackSkipped) as exc:
        log.info("openf1: %s round %d %s not available: %s",
                 s.session_type.value, s.round_id, what, exc)
        return None


def _openf1_full(fallback: OpenF1Fallback | None, round_obj: Round, s: Session) -> bool:
    """Jolpica has nothing: take the whole session from OpenF1. Never
    replaces results Jolpica has already supplied."""
    if fallback is None:
        return False
    has_rows = db.session.query(SessionResult.id).filter_by(session_id=s.id).first() is not None
    if has_rows and s.results_source != "openf1":
        return False
    if s.session_type == SessionType.QUALIFYING:
        got = _openf1_try(fallback, s, "qualifying", lambda: fallback.qualifying(round_obj, s))
        if got is None:
            return False
        entries, drivers = got
        ingest_qualifying_results(db.session, s, entries, drivers)
    elif s.session_type == SessionType.RACE:
        got = _openf1_try(fallback, s, "race", lambda: fallback.race(round_obj, s))
        if got is None:
            return False
        entries, stops, drivers = got
        ingest_race_results(db.session, s, entries, drivers)
        ingest_pit_stops(db.session, round_obj, stops, drivers)
        _upsert_race_specials(round_obj, s)
    else:
        return False
    s.results_source = "openf1"
    log.info("results_poll: %s round %d taken from OpenF1 (nothing from Jolpica yet)",
             s.session_type.value, round_obj.round_number)
    return True


def _bootstrap_lineup_if_empty(client: JolpicaClient, round_obj: Round) -> None:
    """Build RoundDriver from the entry list for a round with no lineup.

    Lineups that exist are the lineup as offered on the form and are
    never rewritten from results: stand-ins are resolved to seats at
    scoring time (app/seats.py), and announced changes go through the
    admin lineup editor.
    """
    if round_obj.round_drivers:
        return
    try:
        entries = client.get_round_entries(
            round_obj.season, round_obj.round_number, prefer_session="qualifying"
        )
    except JolpicaNotFoundError:
        return
    upsert_round_drivers_from_entries(db.session, round_obj, entries)


# =============================================================================
# Job 5: phase scoring
# =============================================================================


def phase_scoring_job(app: Flask, round_id: int, phase: ScoringPhase) -> None:
    """Run the scoring engine for a (round, phase) and write score rows.

    Called from within results_poll_job. Also exposed for admin re-runs.
    Caller is responsible for being in an app context — but if we're
    not, we set one up.
    """
    if not _has_app_context():
        with app.app_context():
            _phase_scoring_inner(round_id, phase)
    else:
        _phase_scoring_inner(round_id, phase)


_PHASE_SESSION_TYPE = {
    ScoringPhase.SPRINT: SessionType.SPRINT_RACE,
    ScoringPhase.QUALI: SessionType.QUALIFYING,
    ScoringPhase.RACE: SessionType.RACE,
}


def rescore_round(app: Flask, round_obj: Round) -> list[str]:
    """Re-run scoring for every phase with a scored (provisional or
    completed) session. Idempotent — replaces existing rows. Returns the
    phases re-scored. Used by the admin Re-score button and late-entry saves."""
    triggered: list[str] = []
    for s in round_obj.sessions:
        if s.status not in (SessionStatus.COMPLETED, SessionStatus.PROVISIONAL):
            continue
        phase = session_triggers_phase(s.session_type)
        if phase is None:
            continue
        phase_scoring_job(app, round_obj.id, phase)
        triggered.append(phase.value)
    return triggered


def _has_app_context() -> bool:
    from flask import has_app_context
    return has_app_context()


def _phase_scoring_inner(round_id: int, phase: ScoringPhase) -> None:
    round_obj = (
        db.session.query(Round)
        .options(
            joinedload(Round.sessions).joinedload(Session.results),
            joinedload(Round.round_drivers),
            joinedload(Round.scoring_config),
            joinedload(Round.random_quali_driver),
            joinedload(Round.qh2h_driver_a),
            joinedload(Round.qh2h_driver_b),
            joinedload(Round.special_outcomes),
        )
        .filter(Round.id == round_id)
        .one_or_none()
    )
    if round_obj is None:
        log.error("phase_scoring: round %d not found", round_id)
        return
    config = round_obj.scoring_config
    if config is None:
        log.error("phase_scoring: round %d has no scoring config", round_id)
        return

    # SPRINT phase scores sprint race results only. Sprint quali is
    # deadline-only and never scored, so its status doesn't gate this.
    sessions_by_type = {s.session_type: s for s in round_obj.sessions}
    if phase == ScoringPhase.SPRINT:
        sr = sessions_by_type.get(SessionType.SPRINT_RACE)
        if sr is None:
            log.warning("phase_scoring: SPRINT phase on a non-sprint round; skipping")
            return
        if sr.status not in (SessionStatus.COMPLETED, SessionStatus.PROVISIONAL):
            log.info("phase_scoring: SPRINT phase waiting for sprint race to complete")
            return

    # Find every user who has any prediction for this round.
    user_ids = _user_ids_with_predictions(round_id)
    if not user_ids:
        log.info("phase_scoring: round %d has no predictions to score", round_id)
        return

    log.info("phase_scoring: round %d phase %s for %d users",
             round_id, phase.value, len(user_ids))

    special_outcomes_by_key = {o.special_key: o for o in round_obj.special_outcomes}

    # Picks whose inputs are still missing from a provisional session get
    # no score row (shown as unscored, not 0).
    phase_session = sessions_by_type.get(_PHASE_SESSION_TYPE[phase])
    withheld = withheld_for_session(phase_session)

    from app.chips import plays_for_round
    chip_plays = plays_for_round(round_id)

    all_score_rows = []
    for user_id in user_ids:
        user_preds = _load_user_predictions(user_id, round_id)
        rows = build_phase_scores(
            user_id=user_id,
            round_id=round_id,
            phase=phase,
            user_preds=user_preds,
            sessions_by_type=sessions_by_type,
            round_drivers=list(round_obj.round_drivers),
            config=config,
            round_obj=round_obj,
            special_outcomes_by_key=special_outcomes_by_key,
            withheld=withheld,
            chip=chip_plays.get(user_id),
        )
        all_score_rows.extend(rows)

    replace_phase_scores(db.session, round_id, phase, all_score_rows)

    # Mark the relevant session(s) as scored
    now = _utcnow()
    if phase == ScoringPhase.SPRINT:
        for st in (SessionType.SPRINT_QUALI, SessionType.SPRINT_RACE):
            s = sessions_by_type.get(st)
            if s is not None:
                s.scored_at = now
    elif phase == ScoringPhase.QUALI:
        s = sessions_by_type.get(SessionType.QUALIFYING)
        if s is not None:
            s.scored_at = now
    elif phase == ScoringPhase.RACE:
        s = sessions_by_type.get(SessionType.RACE)
        if s is not None:
            s.scored_at = now

    db.session.commit()


def _user_ids_with_predictions(round_id: int) -> list[int]:
    """Return all user IDs that have at least one prediction of any type
    for this round."""
    user_id_sets: list[set[int]] = []
    for model in (
        Top10Prediction, Top3QualiPrediction, Top3SprintPrediction,
        PoleTimePrediction, FastestLapPrediction,
        DnfCountPrediction,
        PlacesGainedPrediction, QualiRandomDriverPrediction,
        QualiHeadToHeadPrediction, QualiNthPrediction,
        SpecialPrediction,
    ):
        rows = db.session.query(model.user_id).filter(model.round_id == round_id).distinct().all()
        user_id_sets.append({r[0] for r in rows})
    if not user_id_sets:
        return []
    return sorted(set().union(*user_id_sets))


def _load_user_predictions(user_id: int, round_id: int) -> UserPredictions:
    """Materialise all of a user's predictions for a round into a UserPredictions."""
    specials_rows = db.session.query(SpecialPrediction).filter_by(
        user_id=user_id, round_id=round_id,
    ).all()
    return UserPredictions(
        top10=db.session.query(Top10Prediction).filter_by(user_id=user_id, round_id=round_id).all(),
        quali_top3=db.session.query(Top3QualiPrediction).filter_by(user_id=user_id, round_id=round_id).all(),
        sprint_top3=db.session.query(Top3SprintPrediction).filter_by(user_id=user_id, round_id=round_id).all(),
        pole_time=db.session.query(PoleTimePrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        fastest_lap=db.session.query(FastestLapPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        dnf_count=db.session.query(DnfCountPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        places_gained=db.session.query(PlacesGainedPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        quali_random_driver=db.session.query(QualiRandomDriverPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        qh2h=db.session.query(QualiHeadToHeadPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        qnth=db.session.query(QualiNthPrediction).filter_by(user_id=user_id, round_id=round_id).one_or_none(),
        specials={p.special_key: p for p in specials_rows},
    )


# =============================================================================
# Job 6: deadline lock
# =============================================================================


def deadline_lock_job(app: Flask, client: JolpicaClient | None = None) -> None:
    """Set Round.predictions_locked = True for any round whose deadline
    has passed but isn't yet locked."""
    now = _utcnow()
    with app.app_context():
        rounds = (
            db.session.query(Round)
            .filter(
                Round.predictions_locked.is_(False),
                Round.predictions_deadline.is_not(None),
                Round.predictions_deadline <= now,
            )
            .all()
        )
        for r in rounds:
            r.predictions_locked = True
            log.info("deadline_lock: round %d/%d locked", r.season, r.round_number)
        if rounds:
            db.session.commit()


# =============================================================================
# Convenience: full pipeline (used by admin "refresh now" trigger)
# =============================================================================


def run_full_pipeline(app: Flask, client: JolpicaClient) -> None:
    """Run schedule sync → driver sync → state transitions → results poll → lock.

    Equivalent to admin pressing "refresh everything now". Useful for
    catching up after the worker was down.
    """
    schedule_sync_job(app, client)
    driver_master_sync_job(app, client)
    session_state_transitions_job(app, client)
    results_poll_job(app, client)
    deadline_lock_job(app, client)
