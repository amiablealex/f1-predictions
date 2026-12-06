"""Model package.

All ORM model classes are defined under this package. Importing the package
ensures all models are registered with SQLAlchemy's metadata, which is what
Flask-Migrate needs to autogenerate migrations.
"""
from app.models.chip import ChipPlay
from app.models.driver import Driver, RoundDriver
from app.models.late_entry import LateEntryGrant
from app.models.league import League, LeagueMembership
from app.models.pitstop import PitStop
from app.models.contribution import ContributionDefinition, ContributionPrediction
from app.models.prediction import (
    DnfCountPrediction,
    FastestLapPrediction,
    PlacesGainedPrediction,
    PoleTimePrediction,
    PredictionScore,
    QualiHeadToHeadPrediction,
    QualiNthPrediction,
    QualiRandomDriverPrediction,
    SpecialPrediction,
    Top3QualiPrediction,
    Top3SprintPrediction,
    Top10Prediction,
)
from app.models.result import SessionResult
from app.models.round import Round, RoundScoringConfig, Session
from app.models.special import SpecialOutcome
from app.models.user import User, PasswordResetToken

__all__ = [
    "ChipPlay",
    "Driver",
    "RoundDriver",
    "LateEntryGrant",
    "League",
    "LeagueMembership",
    "PitStop",
    "ContributionDefinition",
    "ContributionPrediction",
    "Round",
    "RoundScoringConfig",
    "Session",
    "SessionResult",
    "SpecialOutcome",
    "User",
    "PasswordResetToken",
    "Top10Prediction",
    "Top3QualiPrediction",
    "Top3SprintPrediction",
    "PoleTimePrediction",
    "FastestLapPrediction",
    "DnfCountPrediction",
    "PlacesGainedPrediction",
    "QualiHeadToHeadPrediction",
    "QualiNthPrediction",
    "QualiRandomDriverPrediction",
    "SpecialPrediction",
    "PredictionScore",
]
