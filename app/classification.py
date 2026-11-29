"""Classification page: a session's full result as display rows.

Pure functions over the SessionResult rows the scoring engine uses, so the
page always shows what points are currently based on (provisional OpenF1
data included). The template stays dumb.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.api.jolpica import format_lap_time
from app.models.driver import Driver, RoundDriver
from app.models.result import SessionResult
from app.round_display import _status_label_for_unclassified
from app.seats import substitutions as seat_substitutions

Q3_SIZE = 10


@dataclass(frozen=True)
class ClassRow:
    position: int
    driver: Driver | None
    right: str = ""                 # time, gap or lapped note
    status: str | None = None       # DNF / DNS / DSQ, shown as a quiet tag
    fastest_lap: bool = False
    stand_in: bool = False
    bracket: str | None = None      # "Q3" / "Q2" / "Q1" on a bracket's first row
    ends_group: bool = False        # last row of a bracket or of the card


@dataclass
class Classification:
    rows: list[ClassRow] = field(default_factory=list)
    stand_ins: list[str] = field(default_factory=list)   # "TSU for LAW (RB F1 Team)"
    fastest_lap_pending: bool = False


# -- formatting ----------------------------------------------------------------


def quali_cutoffs(field_size: int) -> tuple[int, int]:
    """(last Q3 position, last Q2 position). Q1 and Q2 each drop half the
    cars beyond ten: six each with 22 cars, five each with 20."""
    if field_size <= Q3_SIZE:
        return field_size, field_size
    return Q3_SIZE, Q3_SIZE + (field_size - Q3_SIZE) // 2


def format_race_time(ms: int | None) -> str:
    """Winner's total time: 'H:MM:SS.mmm' (or 'MM:SS.mmm' under an hour)."""
    if ms is None:
        return ""
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{minutes}:{seconds:02d}.{millis:03d}"


def format_gap(ms: int) -> str:
    """'+2.147s' under a minute, '+1:02.455' beyond."""
    if ms < 60_000:
        seconds, millis = divmod(ms, 1000)
        return f"+{seconds}.{millis:03d}s"
    return f"+{format_lap_time(ms)}"


def _laps_down(n: int) -> str:
    return f"+{n} lap" if n == 1 else f"+{n} laps"


# -- builders ------------------------------------------------------------------


def quali_rows(results: list[SessionResult], field_size: int, stand_in_ids: set[int]) -> list[ClassRow]:
    q3_last, q2_last = quali_cutoffs(field_size)
    has_times = any(r.q1_time_ms or r.q2_time_ms or r.q3_time_ms for r in results)

    def bracket(pos: int) -> str:
        return "Q3" if pos <= q3_last else ("Q2" if pos <= q2_last else "Q1")

    rows: list[ClassRow] = []
    ordered = sorted(results, key=lambda r: r.position)
    for i, r in enumerate(ordered):
        b = bracket(r.position)
        t = {"Q3": r.q3_time_ms, "Q2": r.q2_time_ms, "Q1": r.q1_time_ms}[b]
        right = format_lap_time(t) if t else ("no time" if has_times else "")
        nxt = ordered[i + 1] if i + 1 < len(ordered) else None
        rows.append(ClassRow(
            position=r.position,
            driver=r.actual_driver,
            right=right,
            stand_in=r.id in stand_in_ids,
            bracket=b if (i == 0 or bracket(ordered[i - 1].position) != b) else None,
            ends_group=nxt is None or bracket(nxt.position) != b,
        ))
    return rows


def race_rows(results: list[SessionResult], stand_in_ids: set[int]) -> list[ClassRow]:
    ordered = sorted(results, key=lambda r: r.position)
    leader = ordered[0] if ordered and ordered[0].is_classified else None
    leader_ms = leader.race_time_ms if leader else None
    leader_laps = max((r.laps_completed or 0) for r in ordered) if ordered else 0

    rows: list[ClassRow] = []
    for i, r in enumerate(ordered):
        right, status = "", None
        if not r.is_classified:
            status = _status_label_for_unclassified(r.status)
        elif r is leader:
            right = format_race_time(r.race_time_ms)
        elif r.race_time_ms and leader_ms:
            right = format_gap(r.race_time_ms - leader_ms)
        elif r.laps_completed and leader_laps > r.laps_completed:
            right = _laps_down(leader_laps - r.laps_completed)
        elif (r.status or "").startswith("+"):
            right = r.status.lower()          # Jolpica's "+1 Lap"
        rows.append(ClassRow(
            position=r.position,
            driver=r.actual_driver,
            right=right,
            status=status,
            fastest_lap=r.is_fastest_lap,
            stand_in=r.id in stand_in_ids,
            ends_group=i == len(ordered) - 1,
        ))
    return rows


def _code(d: Driver | None) -> str:
    if d is None:
        return "?"
    return d.code or d.driver_ref[:3].upper()


def build(kind: str, results: list[SessionResult], round_drivers: list[RoundDriver]) -> Classification:
    """kind: 'quali', 'race' or 'sprint'."""
    out = Classification()
    if not results:
        return out
    subs = seat_substitutions(round_drivers, results)
    stand_in_ids = {r.id for _, r in subs}
    for seat, r in subs:
        team = f" ({seat.constructor_name})" if seat.constructor_name else ""
        out.stand_ins.append(f"{_code(r.actual_driver)} for {_code(seat.expected_driver)}{team}")

    if kind == "quali":
        field_size = max(len(round_drivers), len(results))
        out.rows = quali_rows(results, field_size, stand_in_ids)
    else:
        out.rows = race_rows(results, stand_in_ids)
        # The OpenF1 fallback leaves fastest lap to Jolpica.
        out.fastest_lap_pending = kind == "race" and not any(r.is_fastest_lap for r in results)
    return out
