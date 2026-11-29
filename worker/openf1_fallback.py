"""Turn OpenF1 responses into the same API entries Jolpica produces, so
the normal ingest functions can write them.

Used two ways by worker.jobs:
  - full fallback: Jolpica has nothing for a session, so the whole result
    comes from OpenF1 (qualifying, or race + pit stops + grid);
  - gap fill: Jolpica has results but no pole time / grid / pit stops,
    and OpenF1 supplies just that piece.

Either way the session is marked `results_source = "openf1"` and stays
provisional until Jolpica supplies the data itself.

OpenF1 identifies cars by race number. Numbers map to drivers through the
round's lineup (RoundDriver); a stand-in not in the lineup is matched by
OpenF1's three-letter acronym against Driver.code, and given the team of
a team-mate who is in the lineup. Anything unresolvable skips the
fallback for this poll (`FallbackSkipped`) rather than ingesting a
partial grid.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func

from app.api.jolpica import APIPitStop, APIQualifyingEntry, APIRaceEntry, is_status_classified
from app.api.openf1 import OpenF1Client, OpenF1Session
from app.extensions import db
from app.models.driver import Driver
from app.models.round import Round, Session, SessionType

log = logging.getLogger(__name__)

_OPENF1_NAMES = {
    SessionType.QUALIFYING: "Qualifying",
    SessionType.RACE: "Race",
}


class FallbackSkipped(Exception):
    """OpenF1 can't supply a usable result for this poll."""


def _ms(seconds) -> int | None:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    return round(seconds * 1000)


def _best_ms(duration) -> int | None:
    """Qualifying `duration` is [Q1, Q2, Q3] with nulls for sessions not run."""
    if isinstance(duration, list):
        times = [t for t in (_ms(d) for d in duration) if t is not None]
        return min(times) if times else None
    return _ms(duration)


def _segment_ms(duration) -> tuple[int | None, int | None, int | None]:
    """(Q1, Q2, Q3) from a qualifying `duration` list."""
    times = [_ms(d) for d in duration] if isinstance(duration, list) else []
    times = (times + [None, None, None])[:3]
    return times[0], times[1], times[2]


def _number(row: dict) -> int | None:
    try:
        return int(row["driver_number"])
    except (KeyError, TypeError, ValueError):
        return None


def _with_positions(rows: list[dict]) -> list[tuple[int, dict]]:
    """Rows in finishing order with a position each. Rows OpenF1 leaves
    unpositioned (no time set) go to the back in the order given."""
    placed = sorted((r for r in rows if r.get("position")), key=lambda r: int(r["position"]))
    unplaced = [r for r in rows if not r.get("position")]
    out = [(int(r["position"]), r) for r in placed]
    if len({p for p, _ in out}) != len(out):
        raise FallbackSkipped("repeated position in OpenF1 result")
    nxt = max((p for p, _ in out), default=0)
    for r in unplaced:
        nxt += 1
        out.append((nxt, r))
    return out


class OpenF1Fallback:
    """One per poll: caches the session lookups it makes."""

    def __init__(self, client: OpenF1Client) -> None:
        self.client = client
        self._sessions: dict[tuple, OpenF1Session | None] = {}

    # -- lookups ---------------------------------------------------------------

    def _session(self, round_obj: Round, s: Session) -> OpenF1Session:
        name = _OPENF1_NAMES.get(s.session_type)
        if name is None:
            raise FallbackSkipped(f"no OpenF1 fallback for {s.session_type.value}")
        key = (round_obj.season, name, s.scheduled_start)
        if key not in self._sessions:
            self._sessions[key] = self.client.find_session(round_obj.season, name, s.scheduled_start)
        found = self._sessions[key]
        if found is None:
            raise FallbackSkipped(f"no OpenF1 {name} session near {s.scheduled_start:%Y-%m-%d %H:%M}")
        return found

    def _resolve(
        self, round_obj: Round, session_key: int, numbers: list[int],
    ) -> dict[int, tuple[Driver, str | None]]:
        seats = {rd.car_number: rd for rd in round_obj.round_drivers}
        out: dict[int, tuple[Driver, str | None]] = {}
        unresolved: list[int] = []
        for n in numbers:
            rd = seats.get(n)
            if rd is not None:
                out[n] = (rd.expected_driver, rd.constructor_name)
            else:
                unresolved.append(n)
        if not unresolved:
            return out

        info = {
            n: d for d in self.client.drivers(session_key)
            if (n := _number(d)) is not None
        }
        team_constructor: dict[str, str] = {}
        for n, (_, constructor) in out.items():
            team = (info.get(n) or {}).get("team_name")
            if team and constructor:
                team_constructor.setdefault(team, constructor)
        for n in unresolved:
            d = info.get(n) or {}
            code = (d.get("name_acronym") or "").strip().upper()
            matches = (
                db.session.query(Driver).filter(func.upper(Driver.code) == code).all()
                if code else []
            )
            if len(matches) != 1:
                matches = db.session.query(Driver).filter(Driver.permanent_number == n).all()
            if len(matches) != 1:
                raise FallbackSkipped(f"car {n} ({code or '?'}) doesn't match a known driver")
            out[n] = (matches[0], team_constructor.get(d.get("team_name")))
        return out

    # -- qualifying ------------------------------------------------------------

    def qualifying(
        self, round_obj: Round, s: Session,
    ) -> tuple[list[APIQualifyingEntry], dict[str, Driver]]:
        os_ = self._session(round_obj, s)
        rows = self.client.session_result(os_.session_key)
        if not rows:
            raise FallbackSkipped("OpenF1 has no qualifying result yet")
        ordered = _with_positions(rows)
        resolved = self._resolve(round_obj, os_.session_key, [_number(r) for _, r in ordered])
        entries = []
        for pos, r in ordered:
            n = _number(r)
            driver, constructor = resolved[n]
            q1, q2, q3 = _segment_ms(r.get("duration"))
            entries.append(APIQualifyingEntry(
                position=pos, car_number=n, driver_ref=driver.driver_ref,
                best_time_ms=_best_ms(r.get("duration")), constructor_name=constructor,
                q1_ms=q1, q2_ms=q2, q3_ms=q3,
            ))
        return entries, {d.driver_ref: d for d, _ in resolved.values()}

    def pole_time_ms(self, round_obj: Round, s: Session) -> int | None:
        os_ = self._session(round_obj, s)
        for r in self.client.session_result(os_.session_key):
            if r.get("position") == 1:
                return _best_ms(r.get("duration"))
        return None

    # -- race ------------------------------------------------------------------

    def grid(self, round_obj: Round, s: Session) -> dict[int, int]:
        """car number → grid slot. OpenF1 doesn't say which session_key the
        grid hangs off, so try the race, then the meeting's qualifying."""
        os_ = self._session(round_obj, s)
        rows = self.client.starting_grid(os_.session_key)
        if not rows:
            quali = self.client.meeting_session(os_.meeting_key, "Qualifying")
            if quali is not None:
                rows = self.client.starting_grid(quali.session_key)
        out: dict[int, int] = {}
        for r in rows:
            n = _number(r)
            try:
                pos = int(r["position"])
            except (KeyError, TypeError, ValueError):
                continue
            if n is not None:
                out[n] = pos
        return out

    def pit_stops(
        self, round_obj: Round, s: Session, ref_by_number: dict[int, str],
    ) -> list[APIPitStop]:
        os_ = self._session(round_obj, s)
        rows = sorted(
            (r for r in self.client.pit(os_.session_key)
             if _number(r) in ref_by_number and r.get("lap_number") is not None),
            key=lambda r: (_number(r), int(r["lap_number"])),
        )
        counter: dict[int, int] = defaultdict(int)
        stops = []
        for r in rows:
            n = _number(r)
            counter[n] += 1
            stops.append(APIPitStop(
                driver_ref=ref_by_number[n], lap=int(r["lap_number"]), stop_number=counter[n],
                duration_ms=_ms(r.get("lane_duration") or r.get("pit_duration")),
            ))
        return stops

    def race(
        self, round_obj: Round, s: Session,
    ) -> tuple[list[APIRaceEntry], list[APIPitStop], dict[str, Driver]]:
        os_ = self._session(round_obj, s)
        rows = self.client.session_result(os_.session_key)
        if not rows:
            raise FallbackSkipped("OpenF1 has no race result yet")
        ordered = _with_positions(rows)
        numbers = [_number(r) for _, r in ordered]
        resolved = self._resolve(round_obj, os_.session_key, numbers)
        grid = self.grid(round_obj, s)
        leader_laps = max((r.get("number_of_laps") or 0) for _, r in ordered)

        entries = []
        for pos, r in ordered:
            n = _number(r)
            driver, constructor = resolved[n]
            laps = r.get("number_of_laps")
            if r.get("dsq"):
                status = "Disqualified"
            elif r.get("dns"):
                status = "Did not start"
            elif r.get("dnf"):
                status = "Retired"
            elif laps is not None and laps < leader_laps:
                status = "Lapped"
            else:
                status = "Finished"
            entries.append(APIRaceEntry(
                position=pos, car_number=n, driver_ref=driver.driver_ref,
                constructor_name=constructor, status=status,
                is_classified=is_status_classified(status),
                is_fastest_lap=False,   # not taken from OpenF1; withheld until Jolpica
                grid=grid.get(n), laps_completed=laps,
                race_time_ms=_ms(r.get("duration")),
            ))
        ref_by_number = {n: resolved[n][0].driver_ref for n in numbers}
        stops = self.pit_stops(round_obj, s, ref_by_number)
        return entries, stops, {d.driver_ref: d for d, _ in resolved.values()}


def fallback_due(s: Session, durations: dict[str, int], delay_minutes: int, now: datetime) -> bool:
    """OpenF1's free tier opens ~30 min after a session ends."""
    end = s.scheduled_end or (
        s.scheduled_start + timedelta(minutes=durations.get(s.session_type.value, 120))
    )
    return now >= end + timedelta(minutes=delay_minutes)
