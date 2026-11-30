"""Chips: Double Driver, Triple, Post-quali.

Rules (see docs in claude/chips-2027-plan.md):
  - Enabled from Config.CHIPS_FROM_SEASON.
  - One of each chip per half-season; the first half ends after
    Config.CHIPS_SPLIT_ROUND. Unused chips are lost at the split.
  - One chip per round, played or cancelled before the round's deadline.
  - Multipliers apply to the signed score (minus points too).
  - Double Driver: every entry where the user picked that driver.
  - Triple: one entry, identified as (kind, position, special_key).
  - Post-quali: Race top 10 + Extras stay editable for that user until
    POST_QUALI_CLOSE_MINUTES before the race.
  - Wildcards and the random-driver question are never affected.

Everything here is pure or read-only; writes happen in the routes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from flask import current_app

from app.extensions import db
from app.models.chip import ChipPlay
from app.models.prediction import PredictionType as PT
from app.models.round import Round, RoundState, SessionType

DOUBLE = "double"
TRIPLE = "triple"
POST_QUALI = "post_quali"
CHIPS = (DOUBLE, TRIPLE, POST_QUALI)

NAMES = {DOUBLE: "Double Driver", TRIPLE: "Triple", POST_QUALI: "Post-quali"}
LETTERS = {DOUBLE: "D", TRIPLE: "T", POST_QUALI: "Q"}
CSS = {DOUBLE: "double", TRIPLE: "triple", POST_QUALI: "pq"}
MULTIPLIERS = {DOUBLE: 2, TRIPLE: 3}

POST_QUALI_CLOSE_MINUTES = 60

# Entry kinds a Double Driver can touch (the user picked a driver).
_DRIVER_PICK_KINDS = {
    PT.RACE_TOP10, PT.QUALI_TOP3, PT.SPRINT_TOP3, PT.FASTEST_LAP,
    PT.PLACES_GAINED, PT.QUALI_HEAD_TO_HEAD, PT.QUALI_NTH, PT.SPECIAL,
}
# Entry kinds a Triple can target.
TRIPLE_KINDS = {
    PT.RACE_TOP10, PT.QUALI_TOP3, PT.SPRINT_TOP3, PT.POLE_TIME, PT.FASTEST_LAP,
    PT.DNF_COUNT, PT.PLACES_GAINED, PT.QUALI_RANDOM_DRIVER, PT.QUALI_HEAD_TO_HEAD,
    PT.QUALI_NTH, PT.SPECIAL,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# =============================================================================
# Season / half
# =============================================================================


def enabled(season: int) -> bool:
    return season >= current_app.config["CHIPS_FROM_SEASON"]


def split_round() -> int:
    return current_app.config["CHIPS_SPLIT_ROUND"]


def half_for(round_number: int) -> int:
    return 1 if round_number <= split_round() else 2


def half_end_round(season: int, half: int) -> int:
    """Last round number of the half (for 'until R12' / 'until R24')."""
    if half == 1:
        return split_round()
    last = db.session.query(db.func.max(Round.round_number)).filter(Round.season == season).scalar()
    return int(last or split_round() * 2)


# =============================================================================
# Lookups
# =============================================================================


def play_for(user_id: int, round_id: int) -> ChipPlay | None:
    return db.session.query(ChipPlay).filter_by(user_id=user_id, round_id=round_id).one_or_none()


def plays_for_round(round_id: int) -> dict[int, ChipPlay]:
    """{user_id: ChipPlay} for one round."""
    return {p.user_id: p for p in db.session.query(ChipPlay).filter_by(round_id=round_id)}


def plays_for_rounds(round_ids: list[int], user_ids: list[int] | None = None) -> dict[tuple[int, int], ChipPlay]:
    """{(user_id, round_id): ChipPlay} for many rounds."""
    if not round_ids:
        return {}
    q = db.session.query(ChipPlay).filter(ChipPlay.round_id.in_(round_ids))
    if user_ids is not None:
        q = q.filter(ChipPlay.user_id.in_(user_ids))
    return {(p.user_id, p.round_id): p for p in q}


@dataclass
class ChipSlot:
    chip: str
    name: str
    letter: str
    css: str
    used_round: int | None      # round number where it was played this half (not this round)

    @property
    def available(self) -> bool:
        return self.used_round is None


def availability(user_id: int, rd: Round) -> list[ChipSlot]:
    """Each chip's state for this user in the round's half. A chip played on
    this same round counts as available (it can be changed or cancelled)."""
    half = half_for(rd.round_number)
    used = {
        p.chip: p.round.round_number
        for p in db.session.query(ChipPlay)
        .filter(ChipPlay.user_id == user_id, ChipPlay.season == rd.season,
                ChipPlay.half == half, ChipPlay.round_id != rd.id)
    }
    return [ChipSlot(c, NAMES[c], LETTERS[c], CSS[c], used.get(c)) for c in CHIPS]


# =============================================================================
# Scoring
# =============================================================================


def _picked_driver(row, preds) -> int | None:
    """The master driver the user picked for a score row, if any."""
    kind = row.kind
    if kind == PT.RACE_TOP10:
        p = next((x for x in preds.top10 if x.position == row.position), None)
    elif kind == PT.QUALI_TOP3:
        p = next((x for x in preds.quali_top3 if x.position == row.position), None)
    elif kind == PT.SPRINT_TOP3:
        p = next((x for x in preds.sprint_top3 if x.position == row.position), None)
    elif kind == PT.FASTEST_LAP:
        p = preds.fastest_lap
    elif kind == PT.PLACES_GAINED:
        p = preds.places_gained
    elif kind == PT.QUALI_HEAD_TO_HEAD:
        p = preds.qh2h
    elif kind == PT.QUALI_NTH:
        p = preds.qnth
    elif kind == PT.SPECIAL:
        p = preds.specials.get(row.special_key)
    else:
        return None
    return getattr(p, "predicted_driver_id", None) if p is not None else None


def multiplier_for(row, play: ChipPlay | None, preds) -> int:
    if play is None:
        return 1
    if play.chip == DOUBLE:
        if row.kind in _DRIVER_PICK_KINDS and play.driver_id is not None:
            if _picked_driver(row, preds) == play.driver_id:
                return MULTIPLIERS[DOUBLE]
        return 1
    if play.chip == TRIPLE:
        if (row.kind.value == play.target_kind
                and row.position == play.target_position
                and (row.special_key or None) == (play.target_special_key or None)):
            return MULTIPLIERS[TRIPLE]
        return 1
    return 1


def apply_multipliers(rows: list, play: ChipPlay | None, preds) -> list:
    """Set `multiplier` on every row and scale `points` in place."""
    for row in rows:
        m = multiplier_for(row, play, preds)
        row.multiplier = m
        if m != 1:
            row.points = row.points * m
    return rows


# =============================================================================
# Triple targets (form encoding)
# =============================================================================


def target_value(kind: str, position: int | None = None, special_key: str | None = None) -> str:
    return f"{kind}|{position or ''}|{special_key or ''}"


def parse_target(value: str | None) -> tuple[str, int | None, str | None] | None:
    if not value or value.count("|") != 2:
        return None
    kind, pos, key = value.split("|")
    if kind not in {k.value for k in TRIPLE_KINDS}:
        return None
    try:
        position = int(pos) if pos else None
    except ValueError:
        return None
    return kind, position, (key or None)


def triple_options(rd: Round, specials: list) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """Grouped (group label, [(value, label, form field name)]) for the
    Triple entry select. `specials` = active SpecialDefs for the round."""
    groups = []
    if rd.has_sprint:
        groups.append(("Sprint", [
            (target_value(PT.SPRINT_TOP3.value, p), f"Sprint P{p}", f"sprint_top3_{p}") for p in (1, 2, 3)
        ]))
    quali = [(target_value(PT.POLE_TIME.value), "Pole time", "pole_time")]
    quali += [(target_value(PT.QUALI_TOP3.value, p), f"Quali P{p}", f"quali_top3_{p}") for p in (1, 2, 3)]
    if rd.random_quali_driver is not None:
        code = rd.random_quali_driver.expected_driver.code or "Random driver"
        quali.append((target_value(PT.QUALI_RANDOM_DRIVER.value), f"Where {code} qualifies", "quali_random_driver"))
    if rd.qh2h_driver_a is not None and rd.qh2h_driver_b is not None:
        quali.append((target_value(PT.QUALI_HEAD_TO_HEAD.value), "Head-to-head", "qh2h"))
    if rd.quali_nth_position:
        quali.append((target_value(PT.QUALI_NTH.value), f"Who qualifies P{rd.quali_nth_position}", "qnth"))
    groups.append(("Qualifying", quali))
    groups.append(("Race", [
        (target_value(PT.RACE_TOP10.value, p), f"Race P{p}", f"top10_{p}") for p in range(1, 11)
    ]))
    extras = [
        (target_value(PT.FASTEST_LAP.value), "Fastest lap", "fastest_lap"),
        (target_value(PT.PLACES_GAINED.value), "Places gained", "places_gained"),
        (target_value(PT.DNF_COUNT.value), "Number of DNFs", "dnf_count"),
    ]
    extras += [(target_value(PT.SPECIAL.value, None, sp.key), sp.label, f"special_{sp.key}") for sp in specials]
    groups.append(("Extras", extras))
    return groups


def target_label(play: ChipPlay, rd: Round) -> str:
    from app.specials import SPECIALS_BY_KEY
    kind, pos, key = play.target_kind, play.target_position, play.target_special_key
    if kind == PT.SPECIAL.value and key in SPECIALS_BY_KEY:
        return SPECIALS_BY_KEY[key].label
    labels = {
        PT.POLE_TIME.value: "Pole time",
        PT.FASTEST_LAP.value: "Fastest lap",
        PT.PLACES_GAINED.value: "Places gained",
        PT.DNF_COUNT.value: "Number of DNFs",
        PT.QUALI_HEAD_TO_HEAD.value: "Head-to-head",
        PT.QUALI_RANDOM_DRIVER.value: "Random driver",
        PT.QUALI_NTH.value: f"Who qualifies P{rd.quali_nth_position}",
        PT.RACE_TOP10.value: f"Race P{pos}",
        PT.QUALI_TOP3.value: f"Quali P{pos}",
        PT.SPRINT_TOP3.value: f"Sprint P{pos}",
    }
    return labels.get(kind, "One entry")


def payload_has_entry(payload: dict, kind: str, position: int | None, key: str | None) -> bool:
    """Is the Triple target filled in the parsed form payload?"""
    if kind == PT.RACE_TOP10.value:
        return position in payload["top10"]
    if kind == PT.QUALI_TOP3.value:
        return position in payload["quali_top3"]
    if kind == PT.SPRINT_TOP3.value:
        return position in payload["sprint_top3"]
    if kind == PT.SPECIAL.value:
        vals = payload["specials"].get(key) or {}
        return any(v is not None for v in vals.values())
    field = {
        PT.POLE_TIME.value: "pole_time_ms", PT.FASTEST_LAP.value: "fastest_lap",
        PT.PLACES_GAINED.value: "places_gained", PT.DNF_COUNT.value: "dnf_count",
        PT.QUALI_RANDOM_DRIVER.value: "quali_random_driver",
        PT.QUALI_HEAD_TO_HEAD.value: "qh2h", PT.QUALI_NTH.value: "qnth",
    }.get(kind)
    return field is not None and payload.get(field) is not None


# =============================================================================
# Post-quali window
# =============================================================================


def post_quali_closes_at(rd: Round) -> datetime | None:
    race = next((s for s in rd.sessions if s.session_type == SessionType.RACE), None)
    if race is None:
        return None
    return race.scheduled_start - timedelta(minutes=POST_QUALI_CLOSE_MINUTES)


def post_quali_open(play: ChipPlay | None, rd: Round, now: datetime | None = None) -> bool:
    """The user's Post-quali window on this round is open now: deadline
    passed, race − 60 min not yet reached."""
    if play is None or play.chip != POST_QUALI:
        return False
    now = now or _utcnow()
    closes = post_quali_closes_at(rd)
    if closes is None or now >= closes:
        return False
    return rd.predictions_deadline is not None and rd.predictions_deadline <= now


def open_post_quali_round(user_id: int, season: int, now: datetime | None = None) -> Round | None:
    """The round whose Post-quali window is open for this user, if any."""
    now = now or _utcnow()
    plays = (
        db.session.query(ChipPlay)
        .join(Round, Round.id == ChipPlay.round_id)
        .filter(ChipPlay.user_id == user_id, ChipPlay.chip == POST_QUALI,
                Round.season == season, Round.predictions_deadline <= now)
        .all()
    )
    for p in plays:
        if post_quali_open(p, p.round, now):
            return p.round
    return None


def race_picks_changed_after_deadline(user_id: int, rd: Round) -> bool:
    """Any Race/Extras prediction saved after the deadline (submitted_at is
    the last edit, so this is exact for 'changed after qualifying')."""
    from app.models.prediction import (
        DnfCountPrediction, FastestLapPrediction, PlacesGainedPrediction,
        SpecialPrediction, Top10Prediction,
    )
    if rd.predictions_deadline is None:
        return False
    for model in (Top10Prediction, FastestLapPrediction, DnfCountPrediction,
                  PlacesGainedPrediction, SpecialPrediction):
        if db.session.query(model.id).filter(
            model.user_id == user_id, model.round_id == rd.id,
            model.submitted_at > rd.predictions_deadline,
        ).first() is not None:
            return True
    return False


def detail(play: ChipPlay, rd: Round) -> str:
    """Text after the chip name on the round header line."""
    if play.chip == DOUBLE:
        d = play.driver
        if d is None:
            return ""
        return f"{d.code or d.driver_ref[:3].upper()} · {d.family_name}"
    if play.chip == TRIPLE:
        return target_label(play, rd)
    if race_picks_changed_after_deadline(play.user_id, rd):
        return "race picks changed after qualifying"
    if post_quali_open(play, rd):
        return "race picks open until 1 hour before the race"
    return "not used"


# =============================================================================
# Notices (popups)
# =============================================================================


def intro_key(season: int) -> str:
    return f"chips-{season}-intro"


def reset_key(season: int) -> str:
    return f"chips-{season}-reset"


def notice_for(user, rd: Round | None) -> str | None:
    """'intro' | 'reset' | None for the predictions form.

    Intro: chips enabled this season and not seen. Reset: the current round
    is in the second half and the split round has final results. A user who
    hasn't seen the intro gets the intro only (both are marked on dismiss).
    """
    if rd is None or not enabled(rd.season):
        return None
    seen = set(user.seen_notices or [])
    if intro_key(rd.season) not in seen:
        return "intro"
    if rd.round_number > split_round() and reset_key(rd.season) not in seen:
        split = db.session.query(Round).filter_by(season=rd.season, round_number=split_round()).one_or_none()
        if split is not None and split.state == RoundState.COMPLETED:
            return "reset"
    return None


def notice_keys(kind: str, season: int) -> list[str]:
    """Keys to mark seen when a notice is dismissed."""
    if kind == "intro":
        return [intro_key(season)] + ([reset_key(season)] if _past_split(season) else [])
    if kind == "reset":
        return [reset_key(season)]
    return []


def _past_split(season: int) -> bool:
    split = db.session.query(Round).filter_by(season=season, round_number=split_round()).one_or_none()
    return split is not None and split.state == RoundState.COMPLETED
