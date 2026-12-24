"""Comprehensive pytest suite for NutriSync's 10-layer forward-chaining engine.

Validates all critical paths, boundary conditions, conflict rules, and safety
fallbacks from Variable_2.docx for ISP543 Phase 4 testing.
"""

from __future__ import annotations

import pytest

from app.db.supabase_client import fetch_filtered_meals
from app.engine import (
    MEDICAL_DISCLAIMER,
    NO_SUITABLE_MEAL_MESSAGE,
    UserProfileInput,
    run_inference_engine as execute_engine,
)
from tests.test_supabase_client import FakeSupabaseClient


from tests.catalog import fixture_rules


def run_inference_engine(*args, **kwargs):
    return execute_engine(*args, catalog_rules=fixture_rules(), **kwargs)


def _full_slot_meals() -> list[dict]:
    """Return realistic meals across breakfast, lunch, and dinner for engine tests."""
    return [
        {
            "id": "b1",
            "name": "Scrambled Tofu & Spinach Quinoa Bowl",
            "meal_slot": "breakfast",
            "calories": 360,
            "protein_g": 22,
            "carbs_g": 34,
            "fat_g": 14,
            "sodium_mg": 290,
            "diet_types": ["Vegan", "Vegetarian", "High Protein", "Balanced", "Mediterranean"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": True,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": True,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "b2",
            "name": "Soft Poached Chicken & Mushroom Omelette",
            "meal_slot": "breakfast",
            "calories": 350,
            "protein_g": 34,
            "carbs_g": 7,
            "fat_g": 20,
            "sodium_mg": 340,
            "diet_types": ["Keto", "High Protein"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": False,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": True,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": False,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "l1",
            "name": "Tempeh & Tofu Red-Rice Power Bowl",
            "meal_slot": "lunch",
            "calories": 560,
            "protein_g": 28,
            "carbs_g": 62,
            "fat_g": 20,
            "sodium_mg": 390,
            "diet_types": ["Vegan", "Vegetarian", "Balanced", "High Protein", "Mediterranean"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": True,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": False,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "l2",
            "name": "Soft Tofu & Pumpkin Porridge",
            "meal_slot": "lunch",
            "calories": 450,
            "protein_g": 20,
            "carbs_g": 64,
            "fat_g": 12,
            "sodium_mg": 350,
            "diet_types": ["Vegan", "Vegetarian", "Balanced"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": True,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": True,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "l3",
            "name": "Mediterranean Grilled Salmon Salad",
            "meal_slot": "lunch",
            "calories": 680,
            "protein_g": 42,
            "carbs_g": 48,
            "fat_g": 34,
            "sodium_mg": 460,
            "diet_types": ["Mediterranean", "High Protein", "Balanced"],
            "allergens_present": ["Seafood Allergy"],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": False,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "d1",
            "name": "Sup Sayur & Tempeh with Quinoa",
            "meal_slot": "dinner",
            "calories": 490,
            "protein_g": 24,
            "carbs_g": 58,
            "fat_g": 16,
            "sodium_mg": 380,
            "diet_types": ["Vegan", "Vegetarian", "Balanced", "Mediterranean", "High Protein"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": True,
            "is_potassium_rich": True,
            "is_low_sat_fat": True,
            "is_soft_easy_digest": True,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
    ]


# ---------------------------------------------------------------------------
# 1. Underage Access Denial (Layer 1: Rules 1–2)
# ---------------------------------------------------------------------------


def test_underage_access_denial_triggers_rule2_and_stops_inference():
    """Age = 17 triggers Rule 2, denies access, and halts Layers 2–10."""
    result = run_inference_engine(
        {
            "age": 17,
            "gender": "Female",
            "weight_kg": 55,
            "height_cm": 162,
            "activity_level": "Moderately Active",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.access == "Denied"
    assert result.age_group is None
    assert result.bmi is None
    assert result.bmi_category is None
    assert result.bmr is None
    assert result.daily_calories is None
    assert result.target_calories is None
    assert result.nutrient_targets is None
    assert result.meal_plan == {}
    assert [r.rule_id for r in result.fired_rules] == ["Rule 2"]
    assert "not provide medical diagnoses" in result.disclaimer.lower()


# ---------------------------------------------------------------------------
# 2. BMI & Age Group Boundaries (Layer 2: Rules 3–10)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "expected_group", "expected_rule"),
    [
        (18, "Young Adult", "Rule 3"),
        (24, "Young Adult", "Rule 3"),
        (25, "Adult", "Rule 4"),
        (59, "Adult", "Rule 4"),
        (60, "Senior", "Rule 5"),
    ],
)
def test_age_group_boundaries(age, expected_group, expected_rule):
    """Verify exact Age_Group boundaries: 18-24, 25-59, >=60."""
    result = run_inference_engine(
        {
            "age": age,
            "gender": "Male",
            "weight_kg": 70,
            "height_cm": 175,
            "activity_level": "Sedentary",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.access == "Granted"
    assert result.age_group == expected_group
    assert expected_rule in [r.rule_id for r in result.fired_rules]


@pytest.mark.parametrize(
    ("weight_kg", "height_cm", "expected_bmi", "expected_category", "expected_rule"),
    [
        (53.2, 170.0, 18.4, "Underweight", "Rule 7"),
        (53.5, 170.0, 18.5, "Normal", "Rule 8"),
        (66.2, 170.0, 22.9, "Normal", "Rule 8"),
        (66.5, 170.0, 23.0, "Overweight", "Rule 9"),
        (79.2, 170.0, 27.4, "Overweight", "Rule 9"),
        (79.5, 170.0, 27.5, "Obesity", "Rule 10"),
    ],
)
def test_bmi_exact_boundaries(
    weight_kg, height_cm, expected_bmi, expected_category, expected_rule
):
    """Verify exact BMI_Category boundaries (<18.5, 18.5-22.9, 23.0-27.4, >=27.5)."""
    result = run_inference_engine(
        {
            "age": 30,
            "gender": "Male",
            "weight_kg": weight_kg,
            "height_cm": height_cm,
            "activity_level": "Sedentary",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.bmi == pytest.approx(expected_bmi)
    assert result.bmi_category == expected_category
    assert expected_rule in [r.rule_id for r in result.fired_rules]


# ---------------------------------------------------------------------------
# 3. Activity Level, BMR & Calorie Tiers (Layers 3–4: Rules 11–24)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("activity_level", "expected_factor", "expected_rule"),
    [
        ("Sedentary", 1.2, "Rule 11"),
        ("Lightly Active", 1.375, "Rule 12"),
        ("Moderately Active", 1.55, "Rule 13"),
        ("Very Active", 1.725, "Rule 14"),
        ("Athlete", 1.9, "Rule 15"),
    ],
)
def test_activity_levels_bmr_and_baseline_macros(
    activity_level, expected_factor, expected_rule
):
    """Verify Layer 3 activity factors and Layer 4 Mifflin-St Jeor BMR & Rule 24 ranges."""
    result = run_inference_engine(
        {
            "age": 30,
            "gender": "Male",
            "weight_kg": 70,
            "height_cm": 175,
            "activity_level": activity_level,
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.bmr == pytest.approx(1648.75)
    assert result.activity_factor == expected_factor
    assert result.daily_calories == pytest.approx(round(1648.75 * expected_factor, 2))
    rule_ids = [r.rule_id for r in result.fired_rules]
    assert {expected_rule, "Rule 16", "Rule 18", "Rule 24"} <= set(rule_ids)


def test_balanced_diet_macro_split():
    """Rule 36: Balanced diet splits Target_Calories 50% carbs / 20% protein / 30% fat."""
    result = run_inference_engine(
        {
            "age": 30,
            "gender": "Male",
            "weight_kg": 70,
            "height_cm": 175,
            "activity_level": "Moderately Active",
            "diet_type": "Balanced",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.nutrient_targets is not None
    assert result.nutrient_targets.macro_split_pct == {
        "carbs": 50,
        "protein": 20,
        "fat": 30,
    }
    assert result.nutrient_targets.carbs_target_g == pytest.approx(
        round((result.target_calories * 0.50) / 4.0, 1)
    )
    assert result.nutrient_targets.protein_target_g == pytest.approx(
        round((result.target_calories * 0.20) / 4.0, 1)
    )
    assert result.nutrient_targets.fat_target_g == pytest.approx(
        round((result.target_calories * 0.30) / 9.0, 1)
    )


# ---------------------------------------------------------------------------
# 4. Multi-Condition Conflict (Hypertension + Diabetes + Keto, plus Heart Disease)
# ---------------------------------------------------------------------------


def test_multi_condition_conflict_hypertension_diabetes_keto():
    """Hypertension + Diabetes + Keto fires Rules 39, 40, 43, 51, 52 with strict limits & warnings."""
    result = run_inference_engine(
        {
            "age": 48,
            "gender": "Male",
            "weight_kg": 76,
            "height_cm": 175,
            "activity_level": "Lightly Active",
            "diet_type": "Keto",
            "chronic_diseases": ["Hypertension", "Diabetes"],
        },
        meal_fetcher=lambda slot, c: [],
    )
    rule_ids = [r.rule_id for r in result.fired_rules]
    for expected_rule in ("Rule 33", "Rule 39", "Rule 40", "Rule 43", "Rule 51", "Rule 52"):
        assert expected_rule in rule_ids

    assert result.nutrient_targets is not None
    # Lightly Active lower bound carbs = 3.0 * 76 = 228.0 g; Hypertension sodium < 2000 mg
    assert result.nutrient_targets.sodium_limit_mg == 2000.0
    assert result.nutrient_targets.carbs_cap_g == 228.0
    assert result.nutrient_targets.carbs_target_g <= 228.0

    # Doctor consultation warning (Rule 51) + Balanced/Mediterranean suggestion (Rule 52)
    assert any("consult a doctor" in w.lower() for w in result.warnings)
    assert any(
        "balanced" in s.lower() and "mediterranean" in s.lower()
        for s in result.suggestions
    )
    assert "not provide medical diagnoses" in result.disclaimer.lower()


def test_multi_condition_with_heart_disease_fires_rule41_and_43():
    """Hypertension + Diabetes + Heart Disease + Keto fires Rules 39, 40, 41, 43, 51, 52."""
    client = FakeSupabaseClient(_full_slot_meals())
    result = run_inference_engine(
        {
            "age": 52,
            "gender": "Male",
            "weight_kg": 80,
            "height_cm": 174,
            "activity_level": "Sedentary",
            "diet_type": "Keto",
            "chronic_diseases": ["Hypertension", "Diabetes", "Heart Disease"],
        },
        meal_fetcher=fetch_filtered_meals,
        client=client,
    )
    rule_ids = [r.rule_id for r in result.fired_rules]
    for expected_rule in (
        "Rule 39",
        "Rule 40",
        "Rule 41",
        "Rule 43",
        "Rule 51",
        "Rule 52",
        "Rule 60",
        "Rule 61",
    ):
        assert expected_rule in rule_ids

    assert result.nutrient_targets is not None
    # Sedentary lower bounds: carbs 2.0 * 80 = 160 g, fat 0.6 * 80 = 48 g
    assert result.nutrient_targets.sodium_limit_mg == 2000.0
    assert result.nutrient_targets.carbs_cap_g == 160.0
    assert result.nutrient_targets.fat_cap_g == 48.0
    assert any("heart disease" in w.lower() and "keto" in w.lower() for w in result.warnings)
    # Heart Disease excludes Keto, so meal slots fall back to Rule 60
    assert result.meal_plan["has_missing_slots"] is True
    assert result.meal_plan["fallback_message"] == NO_SUITABLE_MEAL_MESSAGE


# ---------------------------------------------------------------------------
# 5. Senior + Combined Allergies & Diet (Rules 5, 34, 44, 45, 53, 56)
# ---------------------------------------------------------------------------


def test_senior_vegan_nut_and_seed_allergy_combination():
    """Age = 65, Vegan, Nut Allergy, Seed Allergy triggers Rules 5, 34, 44, 45, 53, 56."""
    client = FakeSupabaseClient(_full_slot_meals())
    result = run_inference_engine(
        {
            "age": 65,
            "gender": "Female",
            "weight_kg": 60,
            "height_cm": 160,
            "activity_level": "Lightly Active",
            "diet_type": "Vegan",
            "allergies": ["Nut Allergy", "Seed Allergy"],
        },
        meal_fetcher=fetch_filtered_meals,
        client=client,
    )
    assert result.age_group == "Senior"
    rule_ids = [r.rule_id for r in result.fired_rules]
    for expected_rule in ("Rule 5", "Rule 34", "Rule 44", "Rule 45", "Rule 53", "Rule 56"):
        assert expected_rule in rule_ids

    # Rule 56: Senior uses upper bound of Protein (1.4 * 60 = 84.0 g)
    assert result.nutrient_targets is not None
    assert result.nutrient_targets.protein_target_g == 84.0

    assert any("legumes, tofu, and tempeh" in p.lower() for p in result.priorities)
    assert any("soft, easy-to-digest" in p.lower() for p in result.priorities)
    # Lunch should select the soft easy-to-digest vegan meal over the non-soft one
    assert result.meal_plan["slots"]["lunch"]["meal"]["name"] == "Soft Tofu & Pumpkin Porridge"


# ---------------------------------------------------------------------------
# 6. Goal vs. BMI Mismatch & Calorie Floor (Rules 28, 31, 32, 42)
# ---------------------------------------------------------------------------


def test_goal_vs_bmi_mismatch_and_1200_kcal_floor():
    """Verify Rule 31 (Obesity+Weight_Gain), Rule 32 (Underweight+Weight_Loss), and Rule 28 (1200 kcal floor)."""
    # Rule 31: BMI >= 27.5 + Weight_Gain
    obese_gain = run_inference_engine(
        {
            "age": 35,
            "gender": "Male",
            "weight_kg": 95,
            "height_cm": 170,
            "activity_level": "Sedentary",
            "goal": "Weight_Gain",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert obese_gain.bmi >= 27.5
    assert obese_gain.bmi_category == "Obesity"
    assert "Rule 31" in [r.rule_id for r in obese_gain.fired_rules]
    assert any("Obesity" in w for w in obese_gain.warnings)
    assert any("Weight_Loss" in s for s in obese_gain.suggestions)

    # Rule 32 + Rule 28: BMI < 18.5 + Weight_Loss + low BMR enforces 1200 kcal floor
    underweight_low_bmr = run_inference_engine(
        {
            "age": 65,
            "gender": "Female",
            "weight_kg": 42,
            "height_cm": 156,
            "activity_level": "Sedentary",
            "goal": "Weight_Loss",
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert underweight_low_bmr.bmi < 18.5
    assert underweight_low_bmr.bmi_category == "Underweight"
    # Female BMR = 420 + 975 - 325 - 161 = 909; * 1.2 = 1090.8; - 500 = 590.8 -> floor 1200
    assert underweight_low_bmr.daily_calories == pytest.approx(1090.8)
    assert underweight_low_bmr.target_calories == 1200.0
    rule_ids = [r.rule_id for r in underweight_low_bmr.fired_rules]
    assert {"Rule 19", "Rule 25", "Rule 28", "Rule 29", "Rule 32"} <= set(rule_ids)
    assert any("Underweight" in w for w in underweight_low_bmr.warnings)
    assert any("Weight_Gain" in s for s in underweight_low_bmr.suggestions)


def test_obesity_without_goal_triggers_rule42_auto_weight_loss():
    """Rule 42: Obesity with unset goal sets Weight_Loss and deducts 500 kcal."""
    result = run_inference_engine(
        {
            "age": 40,
            "gender": "Male",
            "weight_kg": 96,
            "height_cm": 172,
            "activity_level": "Moderately Active",
            "chronic_diseases": ["Obesity"],
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert result.effective_goal == "Weight_Loss"
    assert result.target_calories == pytest.approx(result.daily_calories - 500.0)
    assert "Rule 42" in [r.rule_id for r in result.fired_rules]


# ---------------------------------------------------------------------------
# 7. Additional Combination & Allergy Rules (Rules 46–50, 54–55)
# ---------------------------------------------------------------------------


def test_allergy_substitutions_cautions_and_rule54_55():
    """Verify Rules 46–50, 54, and 55."""
    res_veg_lactose = run_inference_engine(
        {
            "age": 29,
            "gender": "Female",
            "weight_kg": 58,
            "height_cm": 165,
            "activity_level": "Moderately Active",
            "diet_type": "Vegetarian",
            "allergies": ["Lactose Intolerance", "Gluten Allergy"],
        },
        meal_fetcher=lambda slot, c: [],
    )
    assert {"Rule 38", "Rule 48", "Rule 49", "Rule 54"} <= {
        r.rule_id for r in res_veg_lactose.fired_rules
    }
    assert len(res_veg_lactose.substitutions) == 2

    client = FakeSupabaseClient(_full_slot_meals())
    res_hp_alphagal = run_inference_engine(
        {
            "age": 32,
            "gender": "Male",
            "weight_kg": 75,
            "height_cm": 178,
            "activity_level": "Very Active",
            "diet_type": "High Protein",
            "allergies": ["Alpha-gal Syndrome", "Seafood Allergy", "Pepper Alergy"],
        },
        meal_fetcher=fetch_filtered_meals,
        client=client,
    )
    assert {"Rule 35", "Rule 46", "Rule 47", "Rule 50", "Rule 55"} <= {
        r.rule_id for r in res_hp_alphagal.fired_rules
    }
    assert res_hp_alphagal.active_constraints["require_poultry_egg_plant_only"] is True
    assert any("alpha-gal" in c.lower() for c in res_hp_alphagal.cautions)
    assert (
        res_hp_alphagal.meal_plan["slots"]["lunch"]["meal"]["name"]
        == "Tempeh & Tofu Red-Rice Power Bowl"
    )


# ---------------------------------------------------------------------------
# 8. Empty Meal Fallback & Non-Diagnosis Disclaimer (Layer 10: Rules 57–61)
# ---------------------------------------------------------------------------


def test_partial_empty_meal_slot_fallback_and_disclaimer():
    """Mock an empty lunch query to verify Rule 60 fallback and Rule 61 disclaimer."""
    meals_without_lunch = [m for m in _full_slot_meals() if m["meal_slot"] != "lunch"]
    client = FakeSupabaseClient(meals_without_lunch)

    result = run_inference_engine(
        {
            "age": 30,
            "gender": "Male",
            "weight_kg": 70,
            "height_cm": 175,
            "activity_level": "Moderately Active",
            "diet_type": "Balanced",
        },
        meal_fetcher=fetch_filtered_meals,
        client=client,
    )

    slots = result.meal_plan["slots"]
    assert slots["breakfast"]["status"] == "ok"
    assert slots["breakfast"]["share_pct"] == 25
    assert slots["dinner"]["status"] == "ok"
    assert slots["dinner"]["share_pct"] == 35

    assert slots["lunch"]["status"] == "no_suitable_meal"
    assert slots["lunch"]["meal"] is None
    assert slots["lunch"]["message"] == NO_SUITABLE_MEAL_MESSAGE
    assert result.meal_plan["has_missing_slots"] is True
    assert result.meal_plan["fallback_message"] == NO_SUITABLE_MEAL_MESSAGE

    assert result.disclaimer == MEDICAL_DISCLAIMER
    assert "does not provide medical diagnoses" in result.disclaimer.lower()

    rule_ids = [r.rule_id for r in result.fired_rules]
    assert {"Rule 57", "Rule 58", "Rule 59", "Rule 60", "Rule 61"} <= set(rule_ids)
