"""Forward-chaining rule engine package for NutriSync."""

from app.engine.facts import (
    ACTIVITY_PROFILES,
    MEAL_SLOT_SHARES,
    MEDICAL_DISCLAIMER,
    NO_SUITABLE_MEAL_MESSAGE,
    FiredRule,
    NutrientTargets,
    UserProfileInput,
    WorkingMemory,
)
from app.engine.rules_engine import run_inference_engine

__all__ = [
    "ACTIVITY_PROFILES",
    "MEAL_SLOT_SHARES",
    "MEDICAL_DISCLAIMER",
    "NO_SUITABLE_MEAL_MESSAGE",
    "FiredRule",
    "NutrientTargets",
    "UserProfileInput",
    "WorkingMemory",
    "run_inference_engine",
]
