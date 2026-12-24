"""Structured facts, constants, rule definitions, and working-memory models for NutriSync."""

from __future__ import annotations
import re
from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar

MEDICAL_DISCLAIMER = (
    "NutriSync does not provide medical diagnoses. Nutritional recommendations are for "
    "informational purposes only; please consult a qualified healthcare professional or "
    "registered dietitian before making major dietary changes."
)

NO_SUITABLE_MEAL_MESSAGE = "No suitable meal found, please consult a dietitian"

MEAL_SLOT_SHARES: dict[str, float] = {
    "breakfast": 0.25,
    "lunch": 0.40,
    "dinner": 0.35,
}

LAYER_NAMES: dict[int, str] = {
    1: "Layer 1: Access",
    2: "Layer 2: Classification",
    3: "Layer 3: Activity Level",
    4: "Layer 4: Calorie Calculation & Tiers",
    5: "Layer 5: Goal Rules",
    6: "Layer 6: Diet Type",
    7: "Layer 7: Chronic Disease",
    8: "Layer 8: Allergy",
    9: "Layer 9: Conflict and Combination Rules",
    10: "Layer 10: Output & Safety",
}


def extract_rule_number(rule_ref: Any) -> int | None:
    """Extract numeric rule index (1–61) from strings like 'Rule 12' or 'R12'."""
    if rule_ref is None:
        return None
    match = re.search(r"\d+", str(rule_ref))
    if not match:
        return None
    num = int(match.group(0))
    return num if 1 <= num <= 61 else None

ACTIVITY_PROFILES = dict.fromkeys(("Sedentary", "Lightly Active", "Moderately Active", "Very Active", "Athlete"))

VALID_GENDERS = ("Male", "Female")
VALID_DIET_TYPES = (
    "Keto",
    "Vegan",
    "High Protein",
    "Balanced",
    "Mediterranean",
    "Vegetarian",
)
VALID_CHRONIC_DISEASES = ("Hypertension", "Diabetes", "Obesity", "Heart Disease")
VALID_ALLERGIES = (
    "Nut Allergy",
    "Seed Allergy",
    "Seafood Allergy",
    "Pepper Allergy",
    "Gluten Allergy",
    "Lactose Intolerance",
    "Alpha-gal Syndrome",
)


def normalize_goal(goal: str | None) -> str | None:
    """Normalize goal input strings into canonical Goal values or None."""
    if not goal:
        return None
    cleaned = goal.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned in {"weight_loss", "lose_weight"}:
        return "Weight_Loss"
    if cleaned in {"weight_gain", "gain_weight"}:
        return "Weight_Gain"
    if cleaned in {"maintain", "maintain_weight", "maintenance"}:
        return "Maintain"
    if cleaned in {"none", "no_goal"}:
        return None
    raise ValueError(
        f"Invalid goal {goal!r}. Expected 'Weight_Loss', 'Weight_Gain', 'Maintain', or None."
    )


def normalize_allergy_name(allergy: str) -> str:
    """Normalize allergy labels (including common spelling variants)."""
    cleaned = allergy.strip()
    if cleaned.lower() == "pepper alergy":
        return "Pepper Allergy"
    return cleaned


@dataclass
class UserProfileInput:
    """Validated raw user profile inputs to the NutriSync expert system."""

    age: int
    gender: str
    weight_kg: float
    height_cm: float
    activity_level: str
    goal: str | None = None
    diet_type: str | None = None
    chronic_diseases: list[str] = field(default_factory=list)
    allergies: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.age = int(self.age)
        if self.age < 0:
            raise ValueError("age must be a non-negative integer.")
        self.weight_kg = float(self.weight_kg)
        self.height_cm = float(self.height_cm)

        gender_norm = self.gender.strip().capitalize()
        if gender_norm not in VALID_GENDERS:
            raise ValueError(f"Invalid gender {self.gender!r}. Must be Male or Female.")
        self.gender = gender_norm

        if self.weight_kg <= 0 or self.height_cm <= 0:
            raise ValueError("weight_kg and height_cm must be positive numbers.")

        activity_norm = self.activity_level.strip()
        if activity_norm not in ACTIVITY_PROFILES:
            raise ValueError(
                f"Invalid activity_level {self.activity_level!r}. "
                f"Must be one of {tuple(ACTIVITY_PROFILES.keys())}."
            )
        self.activity_level = activity_norm

        self.goal = normalize_goal(self.goal)

        if self.diet_type is not None:
            diet_norm = self.diet_type.strip()
            self.diet_type = diet_norm if diet_norm else None
            if self.diet_type is not None and self.diet_type not in VALID_DIET_TYPES:
                raise ValueError(
                    f"Invalid diet_type {self.diet_type!r}. "
                    f"Must be one of {VALID_DIET_TYPES}."
                )

        diseases = [d.strip() for d in (self.chronic_diseases or []) if str(d).strip()]
        self.chronic_diseases = list(dict.fromkeys(diseases))
        for disease in self.chronic_diseases:
            if disease not in VALID_CHRONIC_DISEASES:
                raise ValueError(
                    f"Invalid chronic disease {disease!r}. "
                    f"Must be one of {VALID_CHRONIC_DISEASES}."
                )

        allergies = [
            normalize_allergy_name(a) for a in (self.allergies or []) if str(a).strip()
        ]
        self.allergies = list(dict.fromkeys(allergies))
        for allergy in self.allergies:
            if allergy not in VALID_ALLERGIES:
                raise ValueError(
                    f"Invalid allergy {allergy!r}. Must be one of {VALID_ALLERGIES}."
                )


@dataclass
class FiredRule:
    """Single rule execution record for the explanation facility."""

    rule_id: str
    layer: str
    condition: str
    explanation: str


@dataclass
class NutrientTargets:
    """Derived daily macronutrient and hydration targets."""

    protein_range_g: tuple[float, float]
    carbs_range_g: tuple[float, float]
    fat_range_g: tuple[float, float]
    water_range_l: tuple[float, float]
    protein_target_g: float
    carbs_target_g: float
    fat_target_g: float
    water_target_l: float
    carbs_cap_g: float | None = None
    fat_cap_g: float | None = None
    sodium_limit_mg: float | None = None
    macro_split_pct: dict[str, int] | None = None


@dataclass
class WorkingMemory:
    """Complete working-memory state produced by the forward-chaining engine."""

    # Runtime-only catalog, excluded from asdict and the public API.
    kb: ClassVar[Any]
    raw_inputs: UserProfileInput
    access: str = "Pending"
    age_group: str | None = None
    bmi: float | None = None
    bmi_category: str | None = None
    activity_factor: float | None = None
    bmr: float | None = None
    daily_calories: float | None = None
    calorie_level: str | None = None
    effective_goal: str | None = None
    target_calories: float | None = None
    nutrient_targets: NutrientTargets | None = None
    active_constraints: dict[str, Any] = field(default_factory=dict)
    meal_plan: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    cautions: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    substitutions: list[str] = field(default_factory=list)
    priorities: list[str] = field(default_factory=list)
    disclaimer: str = MEDICAL_DISCLAIMER
    fired_rules: list[FiredRule] = field(default_factory=list)

    def log_rule(
        self, rule_id: str, layer: str, condition: str, explanation: str
    ) -> None:
        """Append a fired rule trace entry in exact firing order."""
        self.fired_rules.append(
            FiredRule(
                rule_id=rule_id,
                layer=layer,
                condition=condition,
                explanation=explanation,
            )
        )

    def add_unique(self, bucket: list[str], message: str) -> None:
        """Append a message to a list only if not already present."""
        if message and message not in bucket:
            bucket.append(message)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the working memory into JSON-compatible dictionaries."""
        return asdict(self)