"""Chips: scoring multipliers, playing chips on the form, half-season rules,
the Post-quali window, one-off popups, and season-scoped leaderboards."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.api.jolpica import APIDriver, APIRound, APIScheduledSession
from app.chips import DOUBLE, POST_QUALI, TRIPLE, target_value
from app.models.chip import ChipPlay
from app.models.driver import Driver, RoundDriver
from app.models.league import League, LeagueMembership
from app.models.prediction import (
    PlacesGainedPrediction, PoleTimePrediction, PredictionScore, PredictionType as PT,
    QualiRandomDriverPrediction, SpecialPrediction, Top3QualiPrediction, Top10Prediction,
)
from app.models.round import Round, RoundState, ScoringPhase, Session, SessionType
from app.scoring.engine import UserPredictions, build_phase_scores
from app.utils import points_class
from worker.ingest import upsert_drivers, upsert_round_with_sessions

from tests.test_scoring import make_config, make_result, make_round_drivers


# =============================================================================
# Engine: multipliers
# =============================================================================


def _race_setup():
    rds = make_round_drivers({1: 1, 2: 2, 3: 3, 4: 4})
    race = Session(id=2, round_id=1, session_type=SessionType.RACE, dnf_count=0)
    race.results = [
        make_result(1, 1, actual_driver_id=1, grid_position=1, is_fastest_lap=True),
        make_result(2, 2, actual_driver_id=2, grid_position=2),
        make_result(3, 3, actual_driver_id=3, grid_position=3),
        # Driver 4: started P1-ish, finished last → negative places gained
        make_result(4, 4, actual_driver_id=4, grid_position=1),
    ]
    rd = Round(id=1, season=2027, round_number=1, gp_name="T")
    return rds, race, rd


def _race_scores(preds, chip):
    rds, race, rd = _race_setup()
    return build_phase_scores(
        user_id=1, round_id=1, phase=ScoringPhase.RACE, user_preds=preds,
        sessions_by_type={SessionType.RACE: race}, round_drivers=rds,
        config=make_config(), round_obj=rd, special_outcomes_by_key={}, chip=chip,
    )


def test_double_driver_doubles_every_pick_of_that_driver_including_minus_points():
    preds = UserPredictions(
        top10=[Top10Prediction(position=1, predicted_driver_id=1),
               Top10Prediction(position=2, predicted_driver_id=2)],
        places_gained=PlacesGainedPrediction(predicted_driver_id=4),
    )
    base = {(s.kind, s.position): s.points for s in _race_scores(preds, None)}
    chip = ChipPlay(chip=DOUBLE, driver_id=4)
    rows = {(s.kind, s.position): s for s in _race_scores(preds, chip)}
    pg = rows[(PT.PLACES_GAINED, None)]
    assert base[(PT.PLACES_GAINED, None)] == -3
    assert pg.points == -6 and pg.multiplier == 2
    assert rows[(PT.RACE_TOP10, 1)].points == base[(PT.RACE_TOP10, 1)]
    assert rows[(PT.RACE_TOP10, 1)].multiplier == 1

    chip = ChipPlay(chip=DOUBLE, driver_id=1)
    rows = {(s.kind, s.position): s for s in _race_scores(preds, chip)}
    assert rows[(PT.RACE_TOP10, 1)].points == 20
    assert rows[(PT.RACE_TOP10, 1)].multiplier == 2
    assert rows[(PT.RACE_TOP10, 2)].multiplier == 1


def test_double_driver_covers_driver_specials():
    preds = UserPredictions(specials={
        "last_classified": SpecialPrediction(special_key="last_classified", predicted_driver_id=3),
    })
    rds, race, rd = _race_setup()
    rd.special_a_key = "last_classified"
    from app.models.special import SpecialOutcome
    outcome = SpecialOutcome(special_key="last_classified", actual_driver_id=3)
    rows = build_phase_scores(
        user_id=1, round_id=1, phase=ScoringPhase.RACE, user_preds=preds,
        sessions_by_type={SessionType.RACE: race}, round_drivers=rds, config=make_config(),
        round_obj=rd, special_outcomes_by_key={"last_classified": outcome},
        chip=ChipPlay(chip=DOUBLE, driver_id=3),
    )
    sp = next(r for r in rows if r.kind == PT.SPECIAL)
    assert sp.points == 20 and sp.multiplier == 2


def test_triple_hits_only_its_entry():
    preds = UserPredictions(top10=[Top10Prediction(position=1, predicted_driver_id=1),
                                   Top10Prediction(position=2, predicted_driver_id=2)])
    chip = ChipPlay(chip=TRIPLE, target_kind=PT.RACE_TOP10.value, target_position=2)
    rows = {(s.kind, s.position): s for s in _race_scores(preds, chip)}
    assert rows[(PT.RACE_TOP10, 2)].points == 30 and rows[(PT.RACE_TOP10, 2)].multiplier == 3
    assert rows[(PT.RACE_TOP10, 1)].points == 10 and rows[(PT.RACE_TOP10, 1)].multiplier == 1


def test_triple_on_pole_bullseye_and_random_driver_untouched_by_double():
    rds = make_round_drivers({1: 1, 2: 2})
    quali = Session(id=1, round_id=1, session_type=SessionType.QUALIFYING, pole_time_ms=80_000)
    quali.results = [make_result(1, 1, actual_driver_id=1), make_result(2, 2, actual_driver_id=2)]
    rd = Round(id=1, season=2027, round_number=1, gp_name="T")
    rd.random_quali_driver = rds[0]
    preds = UserPredictions(
        pole_time=PoleTimePrediction(predicted_time_ms=80_005),
        quali_top3=[Top3QualiPrediction(position=1, predicted_driver_id=1)],
        quali_random_driver=QualiRandomDriverPrediction(predicted_position=1),
    )
    kw = dict(user_id=1, round_id=1, phase=ScoringPhase.QUALI, user_preds=preds,
              sessions_by_type={SessionType.QUALIFYING: quali}, round_drivers=rds,
              config=make_config(), round_obj=rd)
    rows = {r.kind: r for r in build_phase_scores(**kw, chip=ChipPlay(chip=TRIPLE, target_kind="pole_time"))}
    assert rows[PT.POLE_TIME].points == 75
    rows = {(r.kind, r.position): r for r in build_phase_scores(**kw, chip=ChipPlay(chip=DOUBLE, driver_id=1))}
    assert rows[(PT.QUALI_TOP3, 1)].multiplier == 2
    assert rows[(PT.QUALI_RANDOM_DRIVER, None)].multiplier == 1   # not a pick of the driver


def test_post_quali_changes_no_scores():
    preds = UserPredictions(top10=[Top10Prediction(position=1, predicted_driver_id=1)])
    rows = _race_scores(preds, ChipPlay(chip=POST_QUALI))
    assert all(r.multiplier == 1 for r in rows)


def test_pill_colour_follows_base_result():
    assert points_class(10, "race_top10", 2) == "pill pill--p5"     # doubled one-off
    assert points_class(20, "race_top10", 2) == "pill pill--p10"
    assert points_class(75, "pole_time", 3) == "pill pill--p25"
    assert points_class(25, "pole_time") == "pill pill--p25"
    assert points_class(-4, "places_gained", 2) == "pill pill--neg"


# =============================================================================
# DB-backed: playing chips, halves, Post-quali, notices
# =============================================================================


@pytest.fixture
def chips_on(app):
    old = app.config["CHIPS_FROM_SEASON"]
    app.config["CHIPS_FROM_SEASON"] = 2026
    yield
    app.config["CHIPS_FROM_SEASON"] = old


def _round(db, number, quali_at, race_at=None, season=2026):
    race_at = race_at or quali_at + timedelta(days=1)
    rd = upsert_round_with_sessions(db.session, APIRound(
        season=season, round_number=number, gp_name=f"GP {number}", country="Italy",
        country_code="IT", circuit_name="C", circuit_ref=f"c{number}", has_sprint=False,
        sessions=[APIScheduledSession("qualifying", quali_at), APIScheduledSession("race", race_at)],
    ))
    db.session.commit()
    return rd


@pytest.fixture
def grid(db):
    return upsert_drivers(db.session, [
        APIDriver("d1", "Lewis", "Hamilton", "HAM", 44, None),
        APIDriver("d2", "Max", "Verstappen", "VER", 1, None),
    ])


def _seat(db, rd, drivers):
    for i, d in enumerate(drivers.values()):
        db.session.add(RoundDriver(round_id=rd.id, car_number=[44, 1][i], expected_driver_id=d.id))
    db.session.commit()


@pytest.fixture
def open_round(db, grid):
    rd = _round(db, 1, datetime.now(timezone.utc) + timedelta(days=5))
    _seat(db, rd, grid)
    return rd


@pytest.fixture
def player(make_user, login, db):
    u = make_user()
    u.seen_notices = ["chips-2026-intro"]
    db.session.commit()
    login()
    return u


def test_play_change_and_cancel_double_driver(client, db, chips_on, open_round, grid, player):
    d2 = grid["d2"].id
    r = client.post("/predictions", data={"top10_1": str(d2), "chip": "double", "chip_driver": str(d2)})
    assert r.status_code == 302
    play = db.session.query(ChipPlay).one()
    assert (play.chip, play.driver_id, play.half) == ("double", d2, 1)

    client.post("/predictions", data={"top10_1": str(d2), "chip": "triple",
                                      "chip_target": target_value("race_top10", 1)})
    play = db.session.query(ChipPlay).one()
    assert (play.chip, play.target_kind, play.target_position) == ("triple", "race_top10", 1)

    client.post("/predictions", data={"top10_1": str(d2), "chip": ""})
    assert db.session.query(ChipPlay).count() == 0


def test_triple_on_empty_entry_rejected(client, db, chips_on, open_round, player):
    r = client.post("/predictions", data={"chip": "triple", "chip_target": target_value("pole_time")})
    assert r.status_code == 200
    assert b"that entry is empty" in r.data
    assert db.session.query(ChipPlay).count() == 0


def test_one_of_each_per_half(client, db, chips_on, open_round, grid, player):
    earlier = _round(db, 2, datetime.now(timezone.utc) - timedelta(days=3))
    db.session.add(ChipPlay(user_id=player.id, round_id=earlier.id, season=2026, half=1, chip="post_quali"))
    db.session.commit()
    r = client.post("/predictions", data={"chip": "post_quali"})
    assert b"already played Post-quali" in r.data
    page = client.get("/predictions").data
    assert b'Post-quali: played R2' in page

    # Second half: available again.
    late = _round(db, 13, datetime.now(timezone.utc) + timedelta(days=40))
    _seat(db, late, grid)
    from app.chips import availability
    assert all(s.available for s in availability(player.id, late))


def test_chips_ignored_before_chip_season(client, db, open_round, grid, player):
    client.post("/predictions", data={"chip": "post_quali"})
    assert db.session.query(ChipPlay).count() == 0
    assert b"data-chip-picker" not in client.get("/predictions").data


@pytest.fixture
def pq_round(db, grid, player):
    now = datetime.now(timezone.utc)
    rd = _round(db, 3, now - timedelta(hours=3), race_at=now + timedelta(hours=20))
    rd.predictions_locked = True
    _seat(db, rd, grid)
    d1, d2 = grid["d1"].id, grid["d2"].id
    db.session.add_all([
        Top3QualiPrediction(user_id=player.id, round_id=rd.id, position=1, predicted_driver_id=d1),
        Top10Prediction(user_id=player.id, round_id=rd.id, position=1, predicted_driver_id=d1),
        ChipPlay(user_id=player.id, round_id=rd.id, season=2026, half=1, chip="post_quali"),
    ])
    db.session.commit()
    return rd


def test_post_quali_window_edits_race_only(client, db, chips_on, grid, pq_round, player):
    page = client.get("/predictions").data
    assert b"Post-quali" in page and b"Save race picks" in page
    d1, d2 = grid["d1"].id, grid["d2"].id
    r = client.post("/predictions/post-quali", data={"top10_1": str(d2), "top10_2": str(d1)})
    assert r.status_code == 302
    top10 = {p.position: p.predicted_driver_id for p in db.session.query(Top10Prediction).filter_by(round_id=pq_round.id)}
    assert top10 == {1: d2, 2: d1}
    quali = db.session.query(Top3QualiPrediction).filter_by(round_id=pq_round.id).one()
    assert quali.predicted_driver_id == d1   # untouched

    from app.chips import detail
    assert detail(db.session.query(ChipPlay).one(), pq_round) == "race picks changed after qualifying"


def test_post_quali_window_closes_an_hour_before_the_race(client, db, chips_on, grid, pq_round):
    race = next(s for s in pq_round.sessions if s.session_type == SessionType.RACE)
    race.scheduled_start = datetime.now(timezone.utc) + timedelta(minutes=30)
    db.session.commit()
    r = client.post("/predictions/post-quali", data={"top10_1": str(grid["d2"].id)})
    assert r.status_code == 302
    top10 = db.session.query(Top10Prediction).filter_by(round_id=pq_round.id).one()
    assert top10.predicted_driver_id == grid["d1"].id


def test_post_quali_needs_the_chip(client, db, chips_on, grid, pq_round):
    db.session.query(ChipPlay).delete()
    db.session.commit()
    client.post("/predictions/post-quali", data={"top10_1": str(grid["d2"].id)})
    assert db.session.query(Top10Prediction).filter_by(round_id=pq_round.id).one().predicted_driver_id == grid["d1"].id


def test_intro_notice_shows_once(client, db, chips_on, open_round, make_user, login):
    u = make_user()
    login()
    assert b"data-notice" in client.get("/predictions").data
    assert client.post("/notices/intro/seen").status_code == 204
    db.session.refresh(u)
    assert "chips-2026-intro" in u.seen_notices
    assert b"data-notice" not in client.get("/predictions").data


def test_reset_notice_after_split_round_completes(client, db, chips_on, grid, player):
    now = datetime.now(timezone.utc)
    split = _round(db, 12, now - timedelta(days=6))
    nxt = _round(db, 13, now + timedelta(days=4))
    _seat(db, nxt, grid)
    split.state = RoundState.IN_PROGRESS
    db.session.commit()
    assert b"Chips are back" not in client.get("/predictions").data
    split.state = RoundState.COMPLETED
    db.session.commit()
    assert b"Chips are back" in client.get("/predictions").data
    r = client.post("/notices/reset/seen", data={"next": "/rules/#chips"})
    assert r.status_code == 302
    assert b"Chips are back" not in client.get("/predictions").data


def test_round_page_shows_chip_and_multiplier(client, db, chips_on, grid, pq_round, player):
    s = PredictionScore(user_id=player.id, round_id=pq_round.id, kind=PT.RACE_TOP10, position=1,
                        points=20, multiplier=2)
    db.session.query(ChipPlay).one().chip = "double"
    db.session.query(ChipPlay).one().driver_id = grid["d1"].id
    db.session.add(s)
    db.session.commit()
    page = client.get(f"/round/2026/{pq_round.round_number}").data
    assert b"Double Driver" in page and b"pred-row--chip" in page and "×2".encode() in page


# =============================================================================
# Leaderboards are scoped to the current season
# =============================================================================


def test_leaderboard_ignores_other_seasons(client, db, grid, player):
    old = _round(db, 24, datetime.now(timezone.utc) - timedelta(days=400), season=2025)
    cur = _round(db, 1, datetime.now(timezone.utc) - timedelta(days=3))
    db.session.add_all([
        PredictionScore(user_id=player.id, round_id=old.id, kind=PT.DNF_COUNT, points=500),
        PredictionScore(user_id=player.id, round_id=cur.id, kind=PT.DNF_COUNT, points=7),
    ])
    league = League(name="L", invite_code="ABCDEFGH", created_by_id=player.id)
    db.session.add(league)
    db.session.flush()
    db.session.add(LeagueMembership(league_id=league.id, user_id=player.id))
    db.session.commit()
    page = client.get(f"/leaderboard/{league.id}").data.decode()
    import re
    assert re.findall(r'leaderboard-row__total">(\d+)<', page) == ["7"]
    assert re.search(r'title="Last round\'s score">R1<', page)
