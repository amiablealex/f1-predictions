"""Late-entry grants: one player edits a locked round; everyone else stays locked."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.api.jolpica import APIDriver, APIRound, APIScheduledSession
from app.late_entry import grant
from app.models.driver import Driver, RoundDriver
from app.models.late_entry import LateEntryGrant
from app.models.prediction import Top10Prediction
from worker.ingest import upsert_drivers, upsert_round_with_sessions


def _api_round(round_number: int, days: int) -> APIRound:
    base = datetime.now(timezone.utc) + timedelta(days=days)
    return APIRound(
        season=2026, round_number=round_number,
        gp_name=f"Test GP {round_number}", country="Italy", country_code="IT",
        circuit_name="Test Circuit", circuit_ref="test_circuit",
        has_sprint=False,
        sessions=[
            APIScheduledSession("qualifying", base - timedelta(hours=24)),
            APIScheduledSession("race", base),
        ],
    )


def _seat(db, rd, drivers):
    db.session.add_all([
        RoundDriver(round_id=rd.id, car_number=44, expected_driver_id=drivers["d1"].id),
        RoundDriver(round_id=rd.id, car_number=1, expected_driver_id=drivers["d2"].id),
    ])


@pytest.fixture
def locked_round(app, db):
    """Round 1: deadline passed and locked (quali done, race to come)."""
    rd = upsert_round_with_sessions(db.session, _api_round(1, days=0))
    drivers = upsert_drivers(db.session, [
        APIDriver("d1", "Lewis", "Hamilton", "HAM", 44, "British"),
        APIDriver("d2", "Max", "Verstappen", "VER", 1, "Dutch"),
    ])
    _seat(db, rd, drivers)
    rd.predictions_deadline = datetime.now(timezone.utc) - timedelta(hours=20)
    rd.predictions_locked = True
    db.session.commit()
    return rd


@pytest.fixture
def players(make_user):
    late = make_user(email="late@example.com", username="late")
    other = make_user(email="other@example.com", username="other")
    admin = make_user(email="admin@example.com", username="admin", is_admin=True)
    return late, other, admin


def _grant(db, rd, user, minutes=30):
    grant(rd.id, user.id, minutes)
    db.session.commit()


def _post_top10(client, db):
    drivers = {d.driver_ref: d for d in db.session.query(Driver).all()}
    return client.post("/predictions", data={
        "top10_1": str(drivers["d1"].id),
        "top10_2": str(drivers["d2"].id),
    }, follow_redirects=False)


def test_locked_round_without_grant_redirects(client, login, db, locked_round, players):
    login("late@example.com")
    r = client.get("/predictions", follow_redirects=False)
    assert r.status_code == 302
    assert "/round/2026/1" in r.headers["Location"]
    page = client.get("/round/2026/1")
    assert b"Edit predictions" not in page.data


def test_grant_opens_form_and_edit_button_for_that_user_only(client, login, db, locked_round, players):
    late, other, _ = players
    _grant(db, locked_round, late)

    login("late@example.com")
    r = client.get("/predictions")
    assert r.status_code == 200
    assert b"Late entry" in r.data
    assert b"Edit predictions" in client.get("/round/2026/1").data
    client.post("/auth/logout")

    login("other@example.com")
    assert client.get("/predictions", follow_redirects=False).status_code == 302
    assert b"Edit predictions" not in client.get("/round/2026/1").data
    assert _post_top10(client, db).status_code == 302
    assert db.session.query(Top10Prediction).filter_by(user_id=other.id).count() == 0


def test_grant_save_persists_and_rescores(client, login, db, locked_round, players, monkeypatch):
    late, _, _ = players
    _grant(db, locked_round, late)
    calls = []
    monkeypatch.setattr("worker.jobs.rescore_round", lambda app, rd: calls.append(rd.id) or [])

    login("late@example.com")
    r = _post_top10(client, db)
    assert r.status_code == 302
    assert "/predictions" in r.headers["Location"]
    assert db.session.query(Top10Prediction).filter_by(user_id=late.id).count() == 2
    assert calls == [locked_round.id]
    # Round stays locked for everyone else.
    db.session.refresh(locked_round)
    assert locked_round.predictions_locked is True


def test_expired_grant_is_ignored(client, login, db, locked_round, players):
    late, _, _ = players
    db.session.add(LateEntryGrant(
        round_id=locked_round.id, user_id=late.id,
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    ))
    db.session.commit()
    login("late@example.com")
    assert client.get("/predictions", follow_redirects=False).status_code == 302


def test_grant_takes_priority_over_next_open_round(client, login, db, locked_round, players):
    late, _, _ = players
    nxt = upsert_round_with_sessions(db.session, _api_round(2, days=14))
    drivers = {d.driver_ref: d for d in db.session.query(Driver).all()}
    _seat(db, nxt, drivers)
    db.session.commit()
    _grant(db, locked_round, late)

    login("late@example.com")
    r = client.get("/predictions")
    assert b"Test GP 1" in r.data
    client.post("/auth/logout")

    login("other@example.com")
    assert b"Test GP 2" in client.get("/predictions").data


def test_admin_grant_and_revoke(client, login, db, locked_round, players):
    late, _, _ = players
    login("admin@example.com")
    page = client.get(f"/admin/round/{locked_round.id}")
    assert b"Late entry" in page.data
    assert b"Unlock" not in page.data

    r = client.post(f"/admin/round/{locked_round.id}/late-entry",
                    data={"user_id": str(late.id), "minutes": "30"})
    assert r.status_code == 302
    g = db.session.query(LateEntryGrant).filter_by(user_id=late.id).one()
    assert g.expires_at > datetime.now(timezone.utc) + timedelta(minutes=29)

    # Re-granting extends rather than duplicating.
    client.post(f"/admin/round/{locked_round.id}/late-entry",
                data={"user_id": str(late.id), "minutes": "60"})
    assert db.session.query(LateEntryGrant).count() == 1

    client.post(f"/admin/round/{locked_round.id}/late-entry/{late.id}/revoke")
    assert db.session.query(LateEntryGrant).count() == 0


def test_admin_grant_rejects_bad_minutes(client, login, db, locked_round, players):
    late, _, _ = players
    login("admin@example.com")
    for bad in ("", "abc", "0", "5000"):
        client.post(f"/admin/round/{locked_round.id}/late-entry",
                    data={"user_id": str(late.id), "minutes": bad})
    assert db.session.query(LateEntryGrant).count() == 0


def test_lock_toggle_route_removed(client, login, db, locked_round, players):
    login("admin@example.com")
    r = client.post(f"/admin/round/{locked_round.id}/lock-toggle")
    assert r.status_code == 404


def test_late_entrant_can_play_a_chip(app, client, login, db, locked_round, players, monkeypatch):
    from app.models.chip import ChipPlay
    late, _, _ = players
    monkeypatch.setitem(app.config, "CHIPS_FROM_SEASON", 2026)
    monkeypatch.setattr("worker.jobs.rescore_round", lambda app, rd: [])
    _grant(db, locked_round, late)

    login("late@example.com")
    page = client.get("/predictions")
    assert b"Late entry" in page.data and b"Double Driver" in page.data
    d1 = db.session.query(Driver).filter_by(driver_ref="d1").one().id
    r = client.post("/predictions", data={
        "top10_1": str(d1), "chip": "double", "chip_driver": str(d1),
    })
    assert r.status_code == 302
    play = db.session.query(ChipPlay).filter_by(user_id=late.id).one()
    assert play.chip == "double"
