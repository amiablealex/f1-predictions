"""OpenF1 fallback: fills in when Jolpica is late, keeps the session
provisional, and gives way to Jolpica when it lands.

Qualifying uses real OpenF1 responses (2026 Brazil and Las Vegas,
tests/fixtures/openf1). The race responses are synthetic, shaped on the
OpenF1 docs (lapped gap as a "+N LAP" string, dnf/dns flags).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api.exceptions import JolpicaNotFoundError
from app.api.jolpica import (
    APIDriver,
    APIPitStop,
    APIQualifyingEntry,
    APIRaceEntry,
    APIRound,
    APIScheduledSession,
)
from app.api.openf1 import OpenF1Client, OpenF1Unavailable
from app.extensions import db as _db
from app.models.driver import RoundDriver
from app.models.pitstop import PitStop
from app.models.prediction import (
    PlacesGainedPrediction,
    PoleTimePrediction,
    PredictionScore,
    PredictionType,
    Top3QualiPrediction,
    Top10Prediction,
)
from app.models.result import SessionResult
from app.models.round import Session, SessionStatus, SessionType
from app.scoring.provisional import FASTEST_LAP, OFFICIAL, missing_inputs
from worker import jobs
from worker.ingest import upsert_drivers, upsert_round_with_sessions
from worker.jobs import results_poll_job

FIX = Path(__file__).parent / "fixtures" / "openf1"
VEGAS_QUALI = datetime(2026, 11, 21, 4, 0, tzinfo=timezone.utc)
VEGAS_RACE = datetime(2026, 11, 22, 4, 0, tzinfo=timezone.utc)
VEGAS_NUMBERS = [12, 3, 63, 1, 6, 41, 81, 30, 10, 43, 16, 44, 27, 55, 5, 23, 51, 11, 14, 18, 77, 87]


def _load(name):
    return json.loads((FIX / name).read_text())


def _race_result():
    """Synthetic Vegas race: 22 cars, two lapped, one DNF, one DNS."""
    rows = []
    for i, n in enumerate(VEGAS_NUMBERS[:19], start=1):
        rows.append({"position": i, "driver_number": n, "number_of_laps": 50,
                     "dnf": False, "dns": False, "dsq": False,
                     "duration": 5000.0 + i,
                     "gap_to_leader": 0 if i == 1 else float(i)})
    rows.append({"position": 20, "driver_number": 18, "number_of_laps": 49, "dnf": False,
                 "dns": False, "dsq": False, "duration": None, "gap_to_leader": "+1 LAP"})
    rows.append({"position": 21, "driver_number": 77, "number_of_laps": 12, "dnf": True,
                 "dns": False, "dsq": False, "duration": None, "gap_to_leader": None})
    rows.append({"position": None, "driver_number": 87, "number_of_laps": 0, "dnf": False,
                 "dns": True, "dsq": False, "duration": None, "gap_to_leader": None})
    return rows


class FakeOpenF1(OpenF1Client):
    """Real client parsing, canned responses."""

    def __init__(self, race_result=None, grid=None, pits=None, drivers=None, fail=False):
        super().__init__(min_request_interval_seconds=0)
        self.race_result = race_result
        self.grid_rows = grid or []
        self.pits = pits or []
        self.driver_rows = drivers or []
        self.fail = fail
        self.calls: list[str] = []

    def _get(self, path, **params):
        self.calls.append(path)
        if self.fail:
            raise OpenF1Unavailable("401 from " + path)
        if path == "sessions":
            if params.get("session_name") == "Qualifying" and "year" in params:
                return _load("sessions_quali_2026.json")
            if params.get("session_name") == "Race":
                return [{"session_key": 11417, "meeting_key": 1300, "session_name": "Race",
                         "date_start": "2026-11-22T04:00:00+00:00", "is_cancelled": False}]
            if params.get("session_name") == "Qualifying" and params.get("meeting_key") == 1300:
                return [{"session_key": 11416, "meeting_key": 1300, "session_name": "Qualifying",
                         "date_start": "2026-11-21T04:00:00+00:00"}]
            return []
        key = params.get("session_key")
        if path == "session_result":
            return {
                11416: _load("session_result_vegas_quali.json"),
                11408: _load("session_result_brazil_quali.json"),
                11417: self.race_result or [],
            }.get(key, [])
        if path == "starting_grid":
            # Grid hangs off the qualifying key here, exercising the retry.
            return self.grid_rows if key == 11416 else []
        if path == "pit":
            return self.pits if key == 11417 else []
        if path == "drivers":
            return self.driver_rows
        return []


class Jolpica:
    def __init__(self, quali=None, race=None, stops=None):
        self.quali, self.race, self.stops = quali, race, stops

    def get_qualifying_results(self, season, rnd):
        if not self.quali:
            raise JolpicaNotFoundError("none")
        return self.quali

    def get_race_results(self, season, rnd):
        if not self.race:
            raise JolpicaNotFoundError("none")
        return self.race

    def get_pit_stops(self, season, rnd):
        if self.stops is None:
            raise JolpicaNotFoundError("none")
        return self.stops

    def get_round_entries(self, season, rnd, prefer_session="race"):
        raise JolpicaNotFoundError("none")


@pytest.fixture
def clock(monkeypatch):
    state = {"now": VEGAS_QUALI + timedelta(hours=3)}
    monkeypatch.setattr(jobs, "_utcnow", lambda: state["now"])
    return state


def _setup(db, user, numbers=VEGAS_NUMBERS):
    api_round = APIRound(
        season=2026, round_number=21, gp_name="Las Vegas GP", country="USA",
        country_code="US", circuit_name="Las Vegas", circuit_ref="vegas", has_sprint=False,
        sessions=[APIScheduledSession("qualifying", VEGAS_QUALI),
                  APIScheduledSession("race", VEGAS_RACE)],
    )
    rd = upsert_round_with_sessions(db.session, api_round)
    rd.predictions_locked = True
    drivers = upsert_drivers(db.session, [
        APIDriver(f"d{n}", "G", f"F{n}", f"C{n:02d}", n, "X") for n in numbers
    ])
    for n in numbers:
        db.session.add(RoundDriver(round_id=rd.id, car_number=n, constructor_name=f"Team{n % 11}",
                                   expected_driver_id=drivers[f"d{n}"].id))
    db.session.add(Top3QualiPrediction(user_id=user.id, round_id=rd.id, position=1,
                                       predicted_driver_id=drivers["d12"].id))
    db.session.add(PoleTimePrediction(user_id=user.id, round_id=rd.id, predicted_time_ms=93_900))
    db.session.add(Top10Prediction(user_id=user.id, round_id=rd.id, position=1,
                                   predicted_driver_id=drivers["d12"].id))
    db.session.add(PlacesGainedPrediction(user_id=user.id, round_id=rd.id,
                                          predicted_driver_id=drivers["d12"].id))
    for s in rd.sessions:
        s.status = (SessionStatus.PENDING_RESULTS if s.session_type == SessionType.QUALIFYING
                    else SessionStatus.UPCOMING)
    db.session.commit()
    return rd.id


def _session(rid, stype):
    _db.session.expire_all()
    return _db.session.query(Session).filter_by(round_id=rid, session_type=stype).one()


def _rows(sid):
    return {r.car_number: r for r in _db.session.query(SessionResult).filter_by(session_id=sid)}


def _scores(rid, uid):
    _db.session.expire_all()
    return {(r.kind, r.position): r.points
            for r in _db.session.query(PredictionScore).filter_by(round_id=rid, user_id=uid)}


def _jolpica_quali(with_times):
    return [APIQualifyingEntry(i, n, f"d{n}", (93_893 + i) if with_times else None, f"Team{n % 11}")
            for i, n in enumerate(VEGAS_NUMBERS, start=1)]


# -- qualifying ----------------------------------------------------------------


def test_quali_taken_from_openf1_when_jolpica_has_nothing(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1())

    q = _session(rid, SessionType.QUALIFYING)
    assert q.status == SessionStatus.PROVISIONAL
    assert q.results_source == "openf1"
    assert q.pole_time_ms == 93_893
    assert missing_inputs(q) == {OFFICIAL}
    rows = _rows(q.id)
    assert len(rows) == 22
    assert rows[12].position == 1
    assert rows[87].position == 22          # OpenF1 gave no position
    # Segment times from `duration`; car 81 was quicker in Q2 than Q3
    assert (rows[81].q2_time_ms, rows[81].q3_time_ms) == (94_763, 94_899)
    assert (rows[16].q1_time_ms, rows[16].q2_time_ms, rows[16].q3_time_ms) == (95_040, 95_197, None)
    scores = _scores(rid, user.id)
    assert scores[(PredictionType.QUALI_TOP3, 1)] > 0
    assert (PredictionType.POLE_TIME, None) in scores   # nothing withheld


def test_jolpica_overwrites_openf1_quali(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1())
    results_poll_job(app, Jolpica(quali=_jolpica_quali(with_times=True)), openf1=FakeOpenF1())

    q = _session(rid, SessionType.QUALIFYING)
    assert q.status == SessionStatus.COMPLETED
    assert q.results_source == "jolpica"
    assert q.pole_time_ms == 93_894


def test_jolpica_without_times_takes_openf1_pole_and_stays_provisional(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(quali=_jolpica_quali(with_times=False)), openf1=FakeOpenF1())

    q = _session(rid, SessionType.QUALIFYING)
    assert q.pole_time_ms == 93_893
    assert q.results_source == "openf1"
    assert q.status == SessionStatus.PROVISIONAL


def test_not_asked_before_openf1_opens(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    clock["now"] = VEGAS_QUALI + timedelta(minutes=80)   # ended 10 min ago
    fake = FakeOpenF1()
    results_poll_job(app, Jolpica(), openf1=fake)
    assert fake.calls == []
    assert _session(rid, SessionType.QUALIFYING).status == SessionStatus.PENDING_RESULTS


def test_openf1_unavailable_leaves_session_pending(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1(fail=True))
    assert _session(rid, SessionType.QUALIFYING).status == SessionStatus.PENDING_RESULTS


def test_unknown_car_number_skips_fallback(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user, numbers=VEGAS_NUMBERS[:-1])   # car 87 not in lineup or driver list
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1())
    q = _session(rid, SessionType.QUALIFYING)
    assert q.status == SessionStatus.PENDING_RESULTS
    assert not _rows(q.id)


def test_stand_in_matched_by_acronym_and_team_mate(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user, numbers=VEGAS_NUMBERS[:-1])
    upsert_drivers(db.session, [APIDriver("standin", "S", "Standin", "STA", None, "X")])
    db.session.commit()
    drivers = [{"driver_number": 87, "name_acronym": "STA", "team_name": "Haas"},
               {"driver_number": 12, "name_acronym": "C12", "team_name": "Haas"}]
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1(drivers=drivers))
    q = _session(rid, SessionType.QUALIFYING)
    row = _rows(q.id)[87]
    assert row.actual_driver.driver_ref == "standin"
    assert row.constructor_name == "Team1"   # car 12's seat team


def test_admin_pole_does_not_unmark_openf1_quali(app, db, client, make_user, login, clock):
    admin = make_user(is_admin=True)
    login()
    rid = _setup(db, admin)
    results_poll_job(app, Jolpica(), openf1=FakeOpenF1())
    client.post(f"/admin/round/{rid}/pole-time", data={"pole_time": "1:33.893"})
    q = _session(rid, SessionType.QUALIFYING)
    assert q.results_source == "openf1"
    assert q.status == SessionStatus.PROVISIONAL


# -- race ----------------------------------------------------------------------


def _race_pending(rid, clock):
    race = _session(rid, SessionType.RACE)
    race.status = SessionStatus.PENDING_RESULTS
    _db.session.commit()
    clock["now"] = VEGAS_RACE + timedelta(hours=3)


def _grid():
    return [{"position": i, "driver_number": n} for i, n in enumerate(reversed(VEGAS_NUMBERS), 1)]


def _pits():
    return [{"driver_number": n, "lap_number": lap, "lane_duration": 21.5}
            for n in VEGAS_NUMBERS[:21] for lap in (15, 32)]


def test_race_taken_from_openf1(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True)), openf1=FakeOpenF1())
    _race_pending(rid, clock)
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True)),
                     openf1=FakeOpenF1(race_result=_race_result(), grid=_grid(), pits=_pits()))

    race = _session(rid, SessionType.RACE)
    assert race.status == SessionStatus.PROVISIONAL
    assert race.results_source == "openf1"
    assert missing_inputs(race) == {FASTEST_LAP, OFFICIAL}
    rows = _rows(race.id)
    assert rows[12].status == "Finished" and rows[12].grid_position == 22
    assert rows[18].status == "Lapped"
    assert rows[77].status == "Retired"
    assert rows[87].status == "Did not start" and rows[87].position == 22
    assert race.dnf_count == 2
    assert _db.session.query(PitStop).filter_by(round_id=rid).count() == 42
    scores = _scores(rid, user.id)
    assert scores[(PredictionType.RACE_TOP10, 1)] == 10
    assert scores[(PredictionType.PLACES_GAINED, None)] > 0
    assert (PredictionType.FASTEST_LAP, None) not in scores


def test_jolpica_race_without_grid_gets_openf1_grid(app, db, make_user, clock):
    user = make_user()
    rid = _setup(db, user)
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True)), openf1=FakeOpenF1())
    _race_pending(rid, clock)
    jolpica_race = [
        APIRaceEntry(i, n, f"d{n}", f"Team{n % 11}", "Finished", True, i == 2,
                     grid=None, laps_completed=50, race_time_ms=5_000_000 + i)
        for i, n in enumerate(VEGAS_NUMBERS, start=1)
    ]
    stops = [APIPitStop(f"d{n}", 20, 1, 22_000) for n in VEGAS_NUMBERS]
    fake = FakeOpenF1(grid=_grid())
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True), race=jolpica_race, stops=stops),
                     openf1=fake)

    race = _session(rid, SessionType.RACE)
    assert race.results_source == "openf1"
    assert race.status == SessionStatus.PROVISIONAL
    assert missing_inputs(race) == {OFFICIAL}
    assert _rows(race.id)[12].grid_position == 22
    assert _scores(rid, user.id)[(PredictionType.PLACES_GAINED, None)] > 0

    # Unchanged next poll: no re-score.
    scored = race.scored_at
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True), race=jolpica_race, stops=stops),
                     openf1=fake)
    assert _session(rid, SessionType.RACE).scored_at == scored

    # Jolpica publishes the grid: final, from Jolpica.
    with_grid = [APIRaceEntry(e.position, e.car_number, e.driver_ref, e.constructor_name,
                              e.status, True, e.is_fastest_lap, grid=23 - e.position,
                              laps_completed=50, race_time_ms=e.race_time_ms)
                 for e in jolpica_race]
    results_poll_job(app, Jolpica(quali=_jolpica_quali(True), race=with_grid, stops=stops),
                     openf1=fake)
    race = _session(rid, SessionType.RACE)
    assert race.status == SessionStatus.COMPLETED
    assert race.results_source == "jolpica"


def test_openf1_check_cli(app, db, make_user, monkeypatch):
    import app.api.openf1 as openf1_mod
    user = make_user()
    _setup(db, user)
    monkeypatch.setattr(openf1_mod, "build_openf1_client",
                        lambda config: FakeOpenF1(race_result=_race_result(), grid=_grid(), pits=_pits()))
    result = app.test_cli_runner().invoke(args=["openf1-check", "21", "--season", "2026"])
    assert result.exit_code == 0, result.output
    assert "Qualifying: 22 rows, pole 1:33.893" in result.output
    assert "Race: 22 rows, grid on 22, 42 pit stops" in result.output
    assert _session(_db.session.query(Session).first().round_id, SessionType.QUALIFYING).status \
        == SessionStatus.PENDING_RESULTS
