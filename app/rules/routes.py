"""Rules / how-to-play.

Renders dynamically from the live scoring config so the page is always
consistent with what's actually being scored.
"""
from flask import Blueprint, current_app, render_template

rules_bp = Blueprint("rules", __name__, template_folder="../templates")


@rules_bp.route("/")
def index():
    from app import chips
    cfg = current_app.config["SCORING_DEFAULTS"]
    deadline_offset = current_app.config["DEADLINE_OFFSET_MINUTES"]
    season = current_app.config["F1_SEASON"]
    return render_template(
        "rules/rules.html",
        cfg=cfg,
        deadline_offset_minutes=deadline_offset,
        chips_on=chips.enabled(season),
        chip_split=chips.split_round(),
        chip_last=chips.half_end_round(season, 2),
        title="How to play",
    )

@rules_bp.route("/about")
def about():
    return render_template("static_pages/about.html", title="About")


@rules_bp.route("/privacy")
def privacy():
    return render_template("static_pages/privacy.html", title="Privacy")
