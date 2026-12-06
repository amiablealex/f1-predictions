"""Predictions blueprint.

Shows the editable form for the active round and handles submission.
Once the round is locked, redirects the user to the round-view page.
"""
from __future__ import annotations

import logging
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf import FlaskForm

from app.api.jolpica import parse_lap_time
from app.extensions import db, csrf
from app.late_entry import can_edit
from app.lineups import is_open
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
from app.specials import SPECIALS_BY_KEY
from app.models.round import Round, WeekendType
from app.utils import (
    get_active_round,
    get_current_round,
    get_round_by_number,
    round_driver_choices,
    round_team_choices,
)
from app.models.contribution import ContributionDefinition, ContributionPrediction
from app.scoring.contributions import (
    BOOL, CUSTOM_CHOICE, DECIMAL, DRIVER_PICK, INTEGER, LAP_TIME, TEAM_PICK,
)

predictions_bp = Blueprint("predictions", __name__, template_folder="../templates")

log = logging.getLogger(__name__)


def _resolve_active_round() -> Round | None:
    """A live late-entry grant takes priority over the next open round."""
    from flask import current_app
    from app.late_entry import granted_round

    season = current_app.config["F1_SEASON"]
    return granted_round(season, current_user.id) or get_current_round(season)


def _displayed_active_round(rd: Round) -> Round | None:
    """Locked-but-not-completed round, for the cross-banner on the form.
    Suppressed when it's the round being edited (late entry)."""
    from flask import current_app
    active = get_active_round(current_app.config["F1_SEASON"])
    return None if active is not None and active.id == rd.id else active


def _edit_window(rd: Round) -> dict:
    """Template context for the form's lock line."""
    from app.late_entry import edit_until
    return {
        "edit_until": edit_until(rd, current_user.id),
        "late_entry": not is_open(rd),
    }


def _round_contributions(round_id: int) -> list[ContributionDefinition]:
    return (
        db.session.query(ContributionDefinition)
        .filter_by(round_id=round_id)
        .order_by(ContributionDefinition.created_at.asc())
        .all()
    )


def _form_context(rd: Round, existing: dict, form, *, pq_mode: bool = False) -> dict:
    """Template context shared by the normal form, its error re-render and
    the Post-quali form."""
    from app import chips
    choices = round_driver_choices(rd)
    active_specials = [
        SPECIALS_BY_KEY[k] for k in (rd.special_a_key, rd.special_b_key)
        if k and k in SPECIALS_BY_KEY
    ]
    ctx = dict(
        round_obj=rd,
        sessions_by_type={s.session_type: s for s in rd.sessions},
        choices=choices,
        choice_labels={c.driver_id: c.label for c in choices},
        team_choices=round_team_choices(rd),
        existing=existing,
        is_sprint=(rd.weekend_type == WeekendType.SPRINT),
        random_driver=rd.random_quali_driver,  # may be None if worker hasn't picked yet
        qh2h_choices=[
            c for c in choices
            if rd.qh2h_driver_a and rd.qh2h_driver_b
            and c.driver_id in (
                rd.qh2h_driver_a.expected_driver_id,
                rd.qh2h_driver_b.expected_driver_id,
            )
        ],
        qh2h_a=rd.qh2h_driver_a,
        qh2h_b=rd.qh2h_driver_b,
        quali_nth_position=rd.quali_nth_position,
        active_specials=active_specials,
        contributions=[] if pq_mode else _round_contributions(rd.id),
        form=form,
        title="Predictions",
        active_round=None if pq_mode else _displayed_active_round(rd),
        pq_mode=pq_mode,
        chips_on=chips.enabled(rd.season),
        notice=None,
        **_edit_window(rd),
    )
    if pq_mode:
        ctx["pq_closes"] = chips.post_quali_closes_at(rd)
        return ctx
    if ctx["chips_on"]:
        play = chips.play_for(current_user.id, rd.id)
        slots = chips.availability(current_user.id, rd)
        if "chip" in existing:          # re-render after a validation error
            selected = existing.get("chip") or None
            driver = existing.get("chip_driver")
            target = existing.get("chip_target")
        else:
            selected = play.chip if play else None
            driver = play.driver_id if play and play.chip == chips.DOUBLE else None
            target = (chips.target_value(play.target_kind, play.target_position, play.target_special_key)
                      if play and play.chip == chips.TRIPLE else None)
        ctx.update(
            chip_slots=slots,
            chips_until=chips.half_end_round(rd.season, chips.half_for(rd.round_number)),
            chip_selected=selected,
            chip_driver=driver,
            chip_target=target,
            triple_options=chips.triple_options(rd, active_specials),
            pq_closes=chips.post_quali_closes_at(rd),
            notice=chips.notice_for(current_user, rd),
            chip_split=chips.split_round(),
            chip_last=chips.half_end_round(rd.season, 2),
        )
    return ctx


def _open_post_quali_round() -> Round | None:
    from flask import current_app
    from app import chips
    season = current_app.config["F1_SEASON"]
    if not chips.enabled(season):
        return None
    return chips.open_post_quali_round(current_user.id, season)


@predictions_bp.route("/predictions", methods=["GET"])
@login_required
def edit():
    """Show the prediction form for the current round (or the round view
    if it's already locked). While the user's Post-quali window is open,
    show that round's Race + Extras form instead (?next=1 skips it)."""
    if not request.args.get("next"):
        pq_round = _open_post_quali_round()
        if pq_round is not None:
            return render_template(
                "predictions/edit.html",
                **_form_context(pq_round, _load_draft(pq_round.id, current_user.id), FlaskForm(), pq_mode=True),
            )

    rd = _resolve_active_round()
    if rd is None:
        return render_template("predictions/no_round.html", title="Predictions")

    if not can_edit(rd, current_user.id):
        return redirect(url_for("rounds.view", season=rd.season, round_number=rd.round_number))

    if not round_driver_choices(rd):
        return render_template(
            "predictions/no_drivers.html",
            round_obj=rd, title="Predictions",
        )

    existing = _load_draft(rd.id, current_user.id)
    form = FlaskForm()  # CSRF only
    return render_template("predictions/edit.html", **_form_context(rd, existing, form))


@predictions_bp.route("/predictions", methods=["POST"])
@login_required
def submit():
    """Validate and save predictions. Re-renders the form on validation
    error; redirects to the round view on success."""
    form = FlaskForm()
    if not form.validate_on_submit():
        flash("Form expired. Please try again.", "error")
        return redirect(url_for("predictions.edit"))

    rd = _resolve_active_round()
    if rd is None:
        flash("There's no active round to submit for.", "error")
        return redirect(url_for("rounds.current"))
    if not can_edit(rd, current_user.id):
        flash("Predictions are locked for this round.", "error")
        return redirect(url_for("rounds.view", season=rd.season, round_number=rd.round_number))

    choices = round_driver_choices(rd)
    valid_driver_ids = {c.driver_id for c in choices}
    is_sprint = (rd.weekend_type == WeekendType.SPRINT)

    errors: list[str] = []
    payload = _parse_form(request.form, valid_driver_ids, is_sprint, errors, contributions=_round_contributions(rd.id))
    chip = _parse_chip(request.form, rd, payload, valid_driver_ids, errors)

    if errors:
        for e in errors:
            flash(e, "error")
        return render_template("predictions/edit.html", **_form_context(rd, request.form.to_dict(), form))

    _save_predictions(rd.id, current_user.id, payload, is_sprint)
    if chip is not None:
        _save_chip(rd, current_user.id, chip)
    db.session.commit()
    if not is_open(rd):
        # Late entry: score anything that already has results.
        from flask import current_app
        from worker.jobs import rescore_round
        rescore_round(current_app._get_current_object(), rd)
    flash("Predictions saved.", "success")
    return redirect(url_for("predictions.edit"))


@predictions_bp.route("/predictions/post-quali", methods=["POST"])
@login_required
def submit_post_quali():
    """Save Race + Extras during the user's Post-quali window. Never touches
    sprint, qualifying or wildcard rows."""
    from app import chips
    form = FlaskForm()
    if not form.validate_on_submit():
        flash("Form expired. Please try again.", "error")
        return redirect(url_for("predictions.edit"))

    rd = _open_post_quali_round()
    if rd is None:
        flash("Race picks are locked for this round.", "error")
        return redirect(url_for("predictions.edit"))

    valid_driver_ids = {c.driver_id for c in round_driver_choices(rd)}
    errors: list[str] = []
    payload = _parse_form(request.form, valid_driver_ids, False, errors)
    if errors:
        for e in errors:
            flash(e, "error")
        existing = {**_load_draft(rd.id, current_user.id), **request.form.to_dict()}
        return render_template("predictions/edit.html", **_form_context(rd, existing, form, pq_mode=True))

    _save_predictions(rd.id, current_user.id, payload, rd.has_sprint, sections=RACE_SECTIONS)
    db.session.commit()
    flash("Race picks saved.", "success")
    return redirect(url_for("predictions.edit"))


@predictions_bp.route("/notices/<kind>/seen", methods=["POST"])
@login_required
def notice_seen(kind: str):
    """Mark a one-off popup as seen. Returns 204, or redirects to `next`
    (a local path) for the 'How chips work' link."""
    from flask import current_app
    from app import chips
    form = FlaskForm()
    if not form.validate_on_submit():
        abort(400)
    keys = chips.notice_keys(kind, current_app.config["F1_SEASON"])
    if not keys:
        abort(404)
    seen = list(current_user.seen_notices or [])
    for k in keys:
        if k not in seen:
            seen.append(k)
    current_user.seen_notices = seen
    db.session.commit()
    nxt = request.form.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return ("", 204)


# =============================================================================
# Form parsing
# =============================================================================


def _int_or_none(s: str | None) -> int | None:
    if s is None:
        return None
    s = s.strip()
    if s == "":
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _parse_form(form, valid_driver_ids, is_sprint, errors, contributions=None) -> dict:
    """Pull all prediction values out of a posted form. Records errors
    (in-place) for display rather than raising."""
    payload: dict = {
        "top10": {},
        "quali_top3": {},
        "sprint_top3": {},
        "pole_time_ms": None,
        "fastest_lap": None,
        "dnf_count": None,
        "places_gained": None,
        "quali_random_driver": None,
        "qh2h": None,
        "qnth": None,
        "specials": {},   # {special_key: {"driver": int|None, "int": int|None, "bool": bool|None, "team": str|None}}
        "contributions": {},
    }

    # ---- race top 10 ----
    seen_top10: set[int] = set()
    for pos in range(1, 11):
        raw = form.get(f"top10_{pos}", "").strip()
        if raw == "":
            continue
        d_id = _int_or_none(raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append(f"Race position {pos}: invalid driver.")
            continue
        if d_id in seen_top10:
            errors.append(f"Race position {pos}: each driver can only appear once.")
            continue
        seen_top10.add(d_id)
        payload["top10"][pos] = d_id

    # ---- quali top 3 ----
    seen_q: set[int] = set()
    for pos in range(1, 4):
        raw = form.get(f"quali_top3_{pos}", "").strip()
        if raw == "":
            continue
        d_id = _int_or_none(raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append(f"Quali position {pos}: invalid driver.")
            continue
        if d_id in seen_q:
            errors.append(f"Quali position {pos}: each driver can only appear once.")
            continue
        seen_q.add(d_id)
        payload["quali_top3"][pos] = d_id

    # ---- pole time (M:SS.mmm) ----
    pole_raw = form.get("pole_time", "").strip()
    if pole_raw:
        ms = parse_lap_time(pole_raw)
        if ms is None:
            errors.append("Pole time must be in the format 'M:SS.mmm' (e.g. 1:23.456).")
        else:
            payload["pole_time_ms"] = ms

    # ---- random-driver quali position ----
    rqd_raw = form.get("quali_random_driver", "").strip()
    if rqd_raw:
        n = _int_or_none(rqd_raw)
        if n is None or n < 1 or n > 30:
            errors.append("Random driver position must be between 1 and 30.")
        else:
            payload["quali_random_driver"] = n

    # ---- quali head-to-head ----
    qh2h_raw = form.get("qh2h", "").strip()
    if qh2h_raw:
        d_id = _int_or_none(qh2h_raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append("Head-to-head: invalid driver.")
        else:
            payload["qh2h"] = d_id

    # ---- quali Nth ----
    qnth_raw = form.get("qnth", "").strip()
    if qnth_raw:
        d_id = _int_or_none(qnth_raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append("Who will qualify Nth: invalid driver.")
        else:
            payload["qnth"] = d_id

    # ---- specials (zero, one, or two entries) ----
    # Form fields:
    #   special_<key>_driver  → int driver_id
    #   special_<key>_int     → int
    #   special_<key>_bool    → "yes"/"no"
    #   special_<key>_team    → team name string
    for field_name in form.keys():
        if not field_name.startswith("special_"):
            continue
        # Strip the leading "special_" and the trailing "_<suffix>".
        for suffix in ("_driver", "_int", "_bool", "_team"):
            if field_name.endswith(suffix):
                key = field_name[len("special_"):-len(suffix)]
                payload["specials"].setdefault(
                    key, {"driver": None, "int": None, "bool": None, "team": None},
                )
                raw = form.get(field_name, "").strip()
                if raw == "":
                    break
                if suffix == "_driver":
                    d_id = _int_or_none(raw)
                    if d_id is None or d_id not in valid_driver_ids:
                        errors.append(f"Special '{key}': invalid driver.")
                    else:
                        payload["specials"][key]["driver"] = d_id
                elif suffix == "_int":
                    n = _int_or_none(raw)
                    if n is None or n < 0 or n > 200:
                        errors.append(f"Special '{key}': value must be 0–200.")
                    else:
                        payload["specials"][key]["int"] = n
                elif suffix == "_bool":
                    if raw.lower() in ("yes", "true", "1"):
                        payload["specials"][key]["bool"] = True
                    elif raw.lower() in ("no", "false", "0"):
                        payload["specials"][key]["bool"] = False
                    else:
                        errors.append(f"Special '{key}': must be yes or no.")
                elif suffix == "_team":
                    payload["specials"][key]["team"] = raw
                break

    # ---- sprint-only fields ----
    if is_sprint:
        seen_sp: set[int] = set()
        for pos in range(1, 4):
            raw = form.get(f"sprint_top3_{pos}", "").strip()
            if raw == "":
                continue
            d_id = _int_or_none(raw)
            if d_id is None or d_id not in valid_driver_ids:
                errors.append(f"Sprint race position {pos}: invalid driver.")
                continue
            if d_id in seen_sp:
                errors.append(f"Sprint race position {pos}: each driver can only appear once.")
                continue
            seen_sp.add(d_id)
            payload["sprint_top3"][pos] = d_id

    # ---- fastest lap ----
    fl_raw = form.get("fastest_lap", "").strip()
    if fl_raw:
        d_id = _int_or_none(fl_raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append("Fastest lap: invalid driver.")
        else:
            payload["fastest_lap"] = d_id

    # ---- places gained ----
    pg_raw = form.get("places_gained", "").strip()
    if pg_raw:
        d_id = _int_or_none(pg_raw)
        if d_id is None or d_id not in valid_driver_ids:
            errors.append("Places gained: invalid driver.")
        else:
            payload["places_gained"] = d_id

    # ---- DNF count ----
    dnf_raw = form.get("dnf_count", "").strip()
    if dnf_raw:
        n = _int_or_none(dnf_raw)
        if n is None or n < 0 or n > 20:
            errors.append("DNF count must be between 0 and 20.")
        else:
            payload["dnf_count"] = n

    # ---- wildcards (contributions) ----
    for cdef in (contributions or []):
        field = f"wildcard_{cdef.id}"
        raw = (form.get(field) or "").strip()
        if raw == "":
            continue
        it = cdef.input_type
        entry = {"driver": None, "team": None, "int": None,
                 "decimal": None, "lap_ms": None, "bool": None, "choice": None}
        if it == DRIVER_PICK:
            d_id = _int_or_none(raw)
            allowed = set(cdef.allowed_driver_ids or valid_driver_ids)
            if d_id is None or d_id not in valid_driver_ids or d_id not in allowed:
                errors.append(f"Wildcard '{cdef.question_text}': invalid driver.")
            else:
                entry["driver"] = d_id
        elif it == TEAM_PICK:
            allowed = set(cdef.allowed_team_names or [])
            # empty allowed = unrestricted; validate against round teams in submit
            if allowed and raw not in allowed:
                errors.append(f"Wildcard '{cdef.question_text}': invalid team.")
            else:
                entry["team"] = raw
        elif it == CUSTOM_CHOICE:
            if raw not in set(cdef.custom_options or []):
                errors.append(f"Wildcard '{cdef.question_text}': choose a listed option.")
            else:
                entry["choice"] = raw
        elif it == BOOL:
            if raw.lower() in ("yes", "true", "1"):
                entry["bool"] = True
            elif raw.lower() in ("no", "false", "0"):
                entry["bool"] = False
            else:
                errors.append(f"Wildcard '{cdef.question_text}': must be yes or no.")
        elif it == INTEGER:
            n = _int_or_none(raw)
            if n is None:
                errors.append(f"Wildcard '{cdef.question_text}': must be a whole number.")
            else:
                entry["int"] = n
        elif it == DECIMAL:
            from decimal import Decimal, InvalidOperation
            try:
                entry["decimal"] = Decimal(raw)
            except (InvalidOperation, ValueError):
                errors.append(f"Wildcard '{cdef.question_text}': must be a number.")
        elif it == LAP_TIME:
            ms = parse_lap_time(raw)
            if ms is None:
                errors.append(f"Wildcard '{cdef.question_text}': must be a lap time (M:SS.mmm).")
            else:
                entry["lap_ms"] = ms
        # Only keep if something parsed.
        if any(v is not None for v in entry.values()):
            payload["contributions"][cdef.id] = entry

    return payload


# =============================================================================
# Chips
# =============================================================================


def _parse_chip(form, rd: Round, payload: dict, valid_driver_ids: set[int], errors: list[str]) -> dict | None:
    """Parse the chip fields. Returns None when chips are off for the season
    (leave any play alone), else {"chip": None} to clear or the play's values."""
    from app import chips
    if not chips.enabled(rd.season) or "chip" not in form:
        return None
    chip = (form.get("chip") or "").strip()
    if chip == "":
        return {"chip": None}
    if chip not in chips.CHIPS:
        errors.append("Unknown chip.")
        return None
    slot = next(sl for sl in chips.availability(current_user.id, rd) if sl.chip == chip)
    if not slot.available:
        errors.append(f"You've already played {slot.name} this half (R{slot.used_round}).")
        return None
    out = {"chip": chip, "driver_id": None, "target": (None, None, None)}
    if chip == chips.DOUBLE:
        d_id = _int_or_none(form.get("chip_driver"))
        if d_id is None or d_id not in valid_driver_ids:
            errors.append("Double Driver: pick a driver.")
            return None
        out["driver_id"] = d_id
    elif chip == chips.TRIPLE:
        raw = (form.get("chip_target") or "").strip()
        active = [SPECIALS_BY_KEY[k] for k in (rd.special_a_key, rd.special_b_key) if k and k in SPECIALS_BY_KEY]
        allowed = {v for _, opts in chips.triple_options(rd, active) for v, _l, _f in opts}
        target = chips.parse_target(raw) if raw in allowed else None
        if target is None:
            errors.append("Triple: pick an entry to triple.")
            return None
        if not chips.payload_has_entry(payload, *target):
            errors.append("Triple: that entry is empty. Fill it in or pick another.")
            return None
        out["target"] = target
    return out


def _save_chip(rd: Round, user_id: int, chip: dict) -> None:
    from app import chips
    from app.models.chip import ChipPlay
    db.session.query(ChipPlay).filter_by(user_id=user_id, round_id=rd.id).delete()
    db.session.flush()
    if chip["chip"] is None:
        return
    kind, pos, key = chip["target"]
    db.session.add(ChipPlay(
        user_id=user_id, round_id=rd.id, season=rd.season,
        half=chips.half_for(rd.round_number), chip=chip["chip"],
        driver_id=chip["driver_id"],
        target_kind=kind, target_position=pos, target_special_key=key,
    ))


# =============================================================================
# Save
# =============================================================================

ALL_SECTIONS = frozenset({"sprint", "quali", "race", "wildcards"})
# Race top 10 + Extras (fastest lap, DNFs, places gained, specials): what the
# Post-quali chip keeps open.
RACE_SECTIONS = frozenset({"race"})


def _load_draft(round_id: int, user_id: int) -> dict:
    """Pull current predictions into a flat dict keyed by form field name,
    so the template can pre-fill fields."""
    out: dict = {}

    for p in db.session.query(Top10Prediction).filter_by(user_id=user_id, round_id=round_id):
        out[f"top10_{p.position}"] = p.predicted_driver_id
    for p in db.session.query(Top3QualiPrediction).filter_by(user_id=user_id, round_id=round_id):
        out[f"quali_top3_{p.position}"] = p.predicted_driver_id
    for p in db.session.query(Top3SprintPrediction).filter_by(user_id=user_id, round_id=round_id):
        out[f"sprint_top3_{p.position}"] = p.predicted_driver_id

    pt = db.session.query(PoleTimePrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if pt is not None:
        from app.api.jolpica import format_lap_time
        out["pole_time"] = format_lap_time(pt.predicted_time_ms)

    fl = db.session.query(FastestLapPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if fl is not None:
        out["fastest_lap"] = fl.predicted_driver_id

    dn = db.session.query(DnfCountPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if dn is not None:
        out["dnf_count"] = dn.predicted_count

    pg = db.session.query(PlacesGainedPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if pg is not None:
        out["places_gained"] = pg.predicted_driver_id

    rqd = db.session.query(QualiRandomDriverPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if rqd is not None:
        out["quali_random_driver"] = rqd.predicted_position

    h2h = db.session.query(QualiHeadToHeadPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if h2h is not None:
        out["qh2h"] = h2h.predicted_driver_id

    qnth = db.session.query(QualiNthPrediction).filter_by(user_id=user_id, round_id=round_id).first()
    if qnth is not None:
        out["qnth"] = qnth.predicted_driver_id

    for sp in db.session.query(SpecialPrediction).filter_by(user_id=user_id, round_id=round_id):
        if sp.predicted_driver_id is not None:
            out[f"special_{sp.special_key}_driver"] = sp.predicted_driver_id
        if sp.predicted_int is not None:
            out[f"special_{sp.special_key}_int"] = sp.predicted_int
        if sp.predicted_bool is not None:
            out[f"special_{sp.special_key}_bool"] = "yes" if sp.predicted_bool else "no"
        if sp.predicted_team_name is not None:
            out[f"special_{sp.special_key}_team"] = sp.predicted_team_name

    for cp in (
        db.session.query(ContributionPrediction)
        .join(ContributionDefinition, ContributionDefinition.id == ContributionPrediction.contribution_id)
        .filter(ContributionDefinition.round_id == round_id,
                ContributionPrediction.user_id == user_id)
        .all()
    ):
        field = f"wildcard_{cp.contribution_id}"
        if cp.predicted_driver_id is not None:
            out[field] = cp.predicted_driver_id
        elif cp.predicted_team_name is not None:
            out[field] = cp.predicted_team_name
        elif cp.predicted_choice is not None:
            out[field] = cp.predicted_choice
        elif cp.predicted_bool is not None:
            out[field] = "yes" if cp.predicted_bool else "no"
        elif cp.predicted_int is not None:
            out[field] = cp.predicted_int
        elif cp.predicted_decimal is not None:
            out[field] = format(cp.predicted_decimal.normalize(), "f")
        elif cp.predicted_lap_time_ms is not None:
            from app.api.jolpica import format_lap_time
            out[field] = format_lap_time(cp.predicted_lap_time_ms)

    return out


def _save_predictions(
    round_id: int, user_id: int, payload: dict, is_sprint: bool,
    sections: frozenset[str] = ALL_SECTIONS,
) -> None:
    """Replace prediction rows for this user/round with the new payload.

    `sections` limits which groups are replaced: the Post-quali form passes
    RACE_SECTIONS so already-scored sprint/quali rows are never touched.
    """
    def wipe(model):
        db.session.query(model).filter_by(user_id=user_id, round_id=round_id).delete()

    # Wholesale-replace each section so removing a slot wipes its row.
    if "race" in sections:
        for model in (Top10Prediction, FastestLapPrediction, DnfCountPrediction,
                      PlacesGainedPrediction, SpecialPrediction):
            wipe(model)
    if "quali" in sections:
        for model in (Top3QualiPrediction, PoleTimePrediction, QualiRandomDriverPrediction,
                      QualiHeadToHeadPrediction, QualiNthPrediction):
            wipe(model)
    if "sprint" in sections:
        wipe(Top3SprintPrediction)
    if "wildcards" in sections:
        db.session.query(ContributionPrediction).filter(
            ContributionPrediction.user_id == user_id,
            ContributionPrediction.contribution_id.in_(
                db.session.query(ContributionDefinition.id).filter_by(round_id=round_id)
            ),
        ).delete(synchronize_session=False)
    db.session.flush()

    if "race" in sections:
        _add_race_rows(round_id, user_id, payload)
    if "quali" in sections:
        _add_quali_rows(round_id, user_id, payload)
    if "sprint" in sections and is_sprint:
        for pos, d_id in payload["sprint_top3"].items():
            db.session.add(Top3SprintPrediction(
                user_id=user_id, round_id=round_id, position=pos, predicted_driver_id=d_id,
            ))
    if "wildcards" in sections:
        _add_wildcard_rows(user_id, payload)


def _add_quali_rows(round_id: int, user_id: int, payload: dict) -> None:
    for pos, d_id in payload["quali_top3"].items():
        db.session.add(Top3QualiPrediction(
            user_id=user_id, round_id=round_id, position=pos, predicted_driver_id=d_id,
        ))
    if payload["pole_time_ms"] is not None:
        db.session.add(PoleTimePrediction(
            user_id=user_id, round_id=round_id, predicted_time_ms=payload["pole_time_ms"],
        ))
    if payload["quali_random_driver"] is not None:
        db.session.add(QualiRandomDriverPrediction(
            user_id=user_id, round_id=round_id, predicted_position=payload["quali_random_driver"],
        ))
    if payload["qh2h"] is not None:
        db.session.add(QualiHeadToHeadPrediction(
            user_id=user_id, round_id=round_id, predicted_driver_id=payload["qh2h"],
        ))
    if payload["qnth"] is not None:
        db.session.add(QualiNthPrediction(
            user_id=user_id, round_id=round_id, predicted_driver_id=payload["qnth"],
        ))


def _add_race_rows(round_id: int, user_id: int, payload: dict) -> None:
    for pos, d_id in payload["top10"].items():
        db.session.add(Top10Prediction(
            user_id=user_id, round_id=round_id, position=pos, predicted_driver_id=d_id,
        ))
    if payload["fastest_lap"] is not None:
        db.session.add(FastestLapPrediction(
            user_id=user_id, round_id=round_id, predicted_driver_id=payload["fastest_lap"],
        ))
    if payload["dnf_count"] is not None:
        db.session.add(DnfCountPrediction(
            user_id=user_id, round_id=round_id, predicted_count=payload["dnf_count"],
        ))
    if payload["places_gained"] is not None:
        db.session.add(PlacesGainedPrediction(
            user_id=user_id, round_id=round_id, predicted_driver_id=payload["places_gained"],
        ))
    for key, values in payload["specials"].items():
        if all(v is None for v in values.values()):
            continue
        db.session.add(SpecialPrediction(
            user_id=user_id, round_id=round_id, special_key=key,
            predicted_driver_id=values["driver"],
            predicted_int=values["int"],
            predicted_bool=values["bool"],
            predicted_team_name=values["team"],
        ))


def _add_wildcard_rows(user_id: int, payload: dict) -> None:
    for cdef_id, vals in payload["contributions"].items():
        db.session.add(ContributionPrediction(
            contribution_id=cdef_id,
            user_id=user_id,
            predicted_driver_id=vals["driver"],
            predicted_team_name=vals["team"],
            predicted_int=vals["int"],
            predicted_decimal=vals["decimal"],
            predicted_lap_time_ms=vals["lap_ms"],
            predicted_bool=vals["bool"],
            predicted_choice=vals["choice"],
        ))
