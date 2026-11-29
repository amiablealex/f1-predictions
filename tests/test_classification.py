"""Classification page: bracket/gap formatting, the route, and the
segment-time backfill command."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.api.jolpica import APIDriver, APIQualifyingEntry, APIRound, APIScheduledSession
from app.classification import (
    format_gap,
    format_race_time,
    quali_cutoffs,
    quali_rows,
    race_rows,
)
from app.models.driver import RoundDriver
from app.models.league import League, LeagueMembership
from app.models.result import SessionResult
from app.models.round import SessionStatus, SessionType
from worker.ingest import upsert_drivers, upsert_round_with_sessions


# -- formatting ----------------------------------------------------------------


def test_quali_cutoffs_scale_with_field():
    assert quali_cutoffs(22) == (10, 16)
    assert quali_cutoffs(20) == (10, 15)
    assert quali_cutoffs(8) == (8, 8)


def test_gap_and_race_time_formats():
    assert format_gap(2_147) == "+2.147s"
    assert format_gap(62_455) == "+1:02.455"
    assert format_race_time(4_925_318) == "1:22:05.318"
    assert format_race_time(1_841_902) == "30:41.902"
    assert format_race_time(None) == ""


def _q(pos, q1=None, q2=None, q3=None):
    return SimpleNamespace(id=pos, position=pos, actual_driver=None,
                           q1_time_ms=q1, q2_time_ms=q2, q3_time_ms=q3)


def test_quali_rows_use_the_brackets_time():
    results = [_q(p, q1=90_000 + p, q2=89_000 + p, q3=88_000 + p) for p in range(1, 11)]
    results += [_q(p, q1=90_000 + p, q2=89_000 + p) for p in range(11, 17)]
    results += [_q(p, q1=90_000 + p) for p in range(17, 22)] + [_q(22)]
    # P7 was quicker in Q2 than Q3: the Q3 time is the one that counts.
    results[6] = _q(7, q1=90_007, q2=87_000, q3=88_007)

    rows = quali_rows(results, 22, stand_in_ids=set())
    assert [r.bracket for r in rows if r.bracket] == ["Q3", "Q2", "Q1"]
    assert rows[0].bracket == "Q3" and rows[10].bracket == "Q2" and rows[16].bracket == "Q1"
    assert [r.position for r in rows if r.ends_group] == [10, 16, 22]
    assert rows[6].right == "1:28.007"
    assert rows[12].right == "1:29.013"         # Q2 time
    assert rows[21].right == "no time"


def test_quali_rows_without_backfilled_times_show_no_column():
    rows = quali_rows([_q(1), _q(2)], 22, stand_in_ids=set())
    assert all(r.right == "" for r in rows)


def _r(pos, ms=None, laps=50, classified=True, status="Finished", fl=False):
    return SimpleNamespace(id=pos, position=pos, actual_driver=None, race_time_ms=ms,
                           laps_completed=laps, is_classified=classified, status=status,
                           is_fastest_lap=fl)


def test_race_rows_gaps_laps_and_statuses():
    results = [
        _r(1, 4_925_318),
        _r(2, 4_927_465, fl=True),
        _r(3, None, laps=49, status="Lapped"),          # OpenF1 wording
        _r(4, None, laps=None, status="+2 Laps"),       # Jolpica, laps unknown
        _r(5, None, laps=30, classified=False, status="Retired"),
        _r(6, None, laps=0, classified=False, status="Did not start"),
    ]
    rows = race_rows(results, stand_in_ids={2})
    assert [r.right for r in rows[:4]] == ["1:22:05.318", "+2.147s", "+1 lap", "+2 laps"]
    assert rows[1].fastest_lap and rows[1].stand_in
    assert (rows[4].status, rows[5].status) == ("DNF", "DNS")
    assert rows[-1].ends_group


# -- route ---------------------------------------------------------------------


def _round(db, sprint=False):
    base = datetime.now(timezone.utc) - timedelta(days=1)
    sessions = [APIScheduledSession("qualifying", base - timedelta(hours=24)),
                APIScheduledSession("race", base)]
    if sprint:
        sessions += [APIScheduledSession("sprint_quali", base - timedelta(hours=48)),
                     APIScheduledSession("sprint", base - timedelta(hours=30))]
    rd = upsert_round_with_sessions(db.session, APIRound(
        season=2026, round_number=1, gp_name="Test GP", country="Italy", country_code="IT",
        circuit_name="Test Circuit", circuit_ref="test_circuit", has_sprint=sprint,
        sessions=sessions,
    ))
    drivers = upsert_drivers(db.session, [
        APIDriver("d1", "Lewis", "Hamilton", "HAM", 44, "British"),
        APIDriver("d2", "Max", "Verstappen", "VER", 1, "Dutch"),
        APIDriver("d3", "Yuki", "Tsunoda", "TSU", 22, "Japanese"),
    ])
    db.session.add_all([
        RoundDriver(round_id=rd.id, car_number=44, constructor_name="Ferrari",
                    expected_driver_id=drivers["d1"].id),
        RoundDriver(round_id=rd.id, car_number=1, constructor_name="Red Bull",
                    expected_driver_id=drivers["d2"].id),
    ])
    rd.predictions_locked = True
    by_type = {s.session_type: s for s in rd.sessions}
    q = by_type[SessionType.QUALIFYING]
    q.status = SessionStatus.COMPLETED
    db.session.add_all([
        SessionResult(session=q, position=1, car_number=1, actual_driver_id=drivers["d2"].id,
                      constructor_name="Red Bull", status="Finished", q3_time_ms=93_893),
        SessionResult(session=q, position=2, car_number=44, actual_driver_id=drivers["d1"].id,
                      constructor_name="Ferrari", status="Finished", q3_time_ms=94_151),
    ])
    db.session.commit()
    return rd, by_type, drivers


def test_classification_defaults_to_latest_session_with_results(client, make_user, login, db):
    make_user()
    login()
    rd, _, _ = _round(db)
    resp = client.get("/round/2026/1/classification")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "VER · Verstappen" in body and "1:33.893" in body
    assert ">Q3<" in body
    assert "Sprint" not in body                      # no sprint tab on a normal weekend
    assert 'href="/round/2026/1"' in body            # back to own round


def test_race_tab_marks_stand_in_and_pending_fastest_lap(client, make_user, login, db):
    make_user()
    login()
    rd, by_type, drivers = _round(db)
    race = by_type[SessionType.RACE]
    race.status = SessionStatus.PROVISIONAL
    db.session.add_all([
        SessionResult(session=race, position=1, car_number=1, actual_driver_id=drivers["d3"].id,
                      constructor_name="Red Bull", status="Finished", race_time_ms=5_000_000,
                      laps_completed=50),
        SessionResult(session=race, position=2, car_number=44, actual_driver_id=drivers["d1"].id,
                      constructor_name="Ferrari", status="Retired", is_classified=False,
                      laps_completed=12),
    ])
    db.session.commit()
    body = client.get("/round/2026/1/classification?s=race").data.decode()
    assert "Provisional result" in body
    assert "TSU · Tsunoda" in body and "DNF" in body
    assert "Stand-ins this session: TSU for VER (Red Bull)" in body
    assert "Fastest lap appears with the official result" in body


def test_sprint_tab_on_sprint_weekend(client, make_user, login, db):
    make_user()
    login()
    _round(db, sprint=True)
    body = client.get("/round/2026/1/classification?s=sprint").data.decode()
    assert "Sprint Race" in body and "No result yet" in body


def test_back_link_returns_to_friends_round(client, make_user, login, db):
    me = make_user(email="me@example.com", username="me")
    friend = make_user(email="friend@example.com", username="friend")
    make_user(email="stranger@example.com", username="stranger")
    _round(db)
    league = League(name="L", invite_code="ABC123", created_by_id=me.id)
    db.session.add(league)
    db.session.flush()
    db.session.add_all([LeagueMembership(league_id=league.id, user_id=me.id),
                        LeagueMembership(league_id=league.id, user_id=friend.id)])
    db.session.commit()
    login(email="me@example.com")
    body = client.get("/round/2026/1/classification?u=friend").data.decode()
    assert 'href="/round/2026/1/u/friend"' in body and "friend&#39;s picks" in body
    # Not a league-mate: falls back to your own round.
    body = client.get("/round/2026/1/classification?u=stranger").data.decode()
    assert 'href="/round/2026/1"' in body and "Your picks" in body


def test_round_page_titles_link_to_classification(client, make_user, login, db):
    make_user()
    login()
    _round(db)
    body = client.get("/round/2026/1").data.decode()
    assert "/round/2026/1/classification?s=quali" in body
    assert "/round/2026/1/classification?s=race" in body


# -- backfill ------------------------------------------------------------------


class _Jolpica:
    def get_qualifying_results(self, season, round_number):
        return [
            APIQualifyingEntry(1, 1, "d2", 93_893, "Red Bull", q1_ms=94_684, q2_ms=95_086, q3_ms=93_893),
            APIQualifyingEntry(2, 44, "d1", 94_151, "Ferrari", q1_ms=95_264, q2_ms=94_394, q3_ms=94_151),
        ]


@pytest.mark.parametrize("dry_run", [True, False])
def test_backfill_quali_times(app, db, monkeypatch, dry_run):
    import app.cli as cli
    rd, by_type, _ = _round(db)
    for r in by_type[SessionType.QUALIFYING].results:
        r.q1_time_ms = r.q2_time_ms = r.q3_time_ms = None
    db.session.commit()
    monkeypatch.setattr(cli, "build_default_client", lambda config: _Jolpica())

    args = ["backfill-quali-times", "--season", "2026"] + (["--dry-run"] if dry_run else [])
    result = app.test_cli_runner().invoke(args=args)
    assert result.exit_code == 0, result.output
    assert "2 of 2 row(s) updated" in result.output

    db.session.expire_all()
    rows = {r.car_number: r for r in db.session.query(SessionResult)
            .filter_by(session_id=by_type[SessionType.QUALIFYING].id)}
    if dry_run:
        assert rows[1].q1_time_ms is None
    else:
        assert (rows[1].q1_time_ms, rows[1].q2_time_ms, rows[1].q3_time_ms) == (94_684, 95_086, 93_893)
        assert rows[44].position == 2                # nothing else touched
