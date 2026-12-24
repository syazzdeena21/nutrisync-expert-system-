"""10-layer forward-chaining inference engine implementing NutriSync Rules 1-61."""

from __future__ import annotations

import hashlib
from bisect import bisect_left, bisect_right
from itertools import product

from typing import Any, Callable

from app.db.supabase_client import fetch_rules, fetch_filtered_meals, _meal_rank_key, nutrient_rank
from math import ceil, floor
from .portions import serving, fit_servings, calorie_policy, energy_state, goal_window
from .knowledge import Knowledge, RuleError
from app.engine.facts import (
    LAYER_NAMES,
    MEDICAL_DISCLAIMER,
    NO_SUITABLE_MEAL_MESSAGE,
    NutrientTargets,
    UserProfileInput,
    WorkingMemory,
    extract_rule_number,
)

MealFetcher = Callable[..., list[dict[str, Any]]]


def _format_meal_summary(meal: dict[str, Any]) -> dict[str, Any]:
    """Return Rule 59-compliant meal details with required macro breakdown."""
    return {
        "id": meal.get("id") if meal.get("id") is not None else meal.get("food_id"),
        "name": meal.get("name") or meal.get("food_name"),
        "meal_slot": meal.get("meal_slot"),
        "calories": float(meal.get("calories", meal.get("calories_kcal", 0)) or 0),
        "carbs_g": float(meal.get("carbs_g", meal.get("carbohydrates_g", 0)) or 0),
        "protein_g": float(meal.get("protein_g", 0) or 0),
        "fat_g": float(meal.get("fat_g", 0) or 0),
        "sodium_mg": None if meal.get("nutrients_unverified") else meal.get("sodium_mg"),
        "diet_types": meal.get("diet_types") or meal.get("diet_tags") or [],
        "allergens_present": meal.get("allergens_present", []),
        "ingredients": meal.get("ingredients", []),
        "preparation_notes": meal.get("preparation_notes", ""),
        "substitution_notes": meal.get("substitution_notes", ""),
        "cautions": meal.get("cautions", []),
        "target_meal_calories": meal.get("target_meal_calories"),
        "calorie_diff": meal.get("calorie_diff"),
    }


def _has_fired(wm: WorkingMemory, rule_id: str) -> bool:
    return any(r.rule_id == rule_id for r in wm.fired_rules)


# ---------------------------------------------------------------------------
# Layer 1: Access (Rules 1-2)
# ---------------------------------------------------------------------------


def _apply_layer_1_access(wm: WorkingMemory) -> bool:
    wm.kb.assign(wm, "access", 1, 2)
    return wm.access == "Granted"


def _apply_layer_2_classification(wm: WorkingMemory) -> None:
    wm.kb.assign(wm, "age_group", 3, 5)
    height_m = wm.raw_inputs.height_cm / 100.0
    raw_bmi = wm.raw_inputs.weight_kg / (height_m ** 2)
    wm.bmi = round(raw_bmi, 1)
    wm.log_rule(
        rule_id="Rule 6",
        layer=LAYER_NAMES[2],
        condition=(
            wm.kb.rows[6]["if_condition"]
        ),
        explanation=f"Calculated BMI = {wm.bmi:.1f} kg/m^2.",
    )

    wm.kb.assign(wm, "bmi_category", 7, 10)


def _apply_layer_3_activity(wm: WorkingMemory) -> dict[str, Any]:
    activity = wm.raw_inputs.activity_level
    activity_rule = wm.kb.select(wm, 11, 15)
    spec = wm.kb.activity(activity_rule)
    wm.activity_factor = float(spec["factor"])
    carb_hi = f"{spec['carbs_g_per_kg'][1]}+" if activity == "Athlete" else f"{spec['carbs_g_per_kg'][1]}"
    water_hi = f"{int(spec['water_ml_per_kg'][1])}+" if activity == "Athlete" else f"{int(spec['water_ml_per_kg'][1])}"
    wm.log_rule(
        rule_id=spec["rule_id"],
        layer=LAYER_NAMES[3],
        condition=wm.kb.rows[activity_rule]["if_condition"],
        explanation=(
            f"Activity_Factor = {wm.activity_factor}; "
            f"Protein {spec['protein_g_per_kg'][0]}-{spec['protein_g_per_kg'][1]} g/kg, "
            f"Carbohydrate {spec['carbs_g_per_kg'][0]}-{carb_hi} g/kg, "
            f"Fat {spec['fat_g_per_kg'][0]}-{spec['fat_g_per_kg'][1]} g/kg, "
            f"Water {int(spec['water_ml_per_kg'][0])}-{water_hi} mL/kg."
        ),
    )
    return spec


# ---------------------------------------------------------------------------
# Layer 4: Calorie Calculation & Tiers (Rules 16-24)
# ---------------------------------------------------------------------------


def _apply_layer_4_calories_and_baseline(
    wm: WorkingMemory, activity_spec: dict[str, Any]
) -> None:
    w = wm.raw_inputs.weight_kg
    h = wm.raw_inputs.height_cm
    a = wm.raw_inputs.age

    n = wm.kb.select(wm, 16, 17)
    weight, height, age, bias = wm.kb.values[n]
    wm.bmr = round(weight*w + height*h - age*a + (bias if n == 16 else -bias), 2)
    if wm.bmr <= 0:
        raise RuleError("Invalid BMR result")
    wm.log_rule(f"Rule {n}", LAYER_NAMES[4], wm.kb.rows[n]["if_condition"],
                f"Calculated BMR = {wm.bmr:.2f} kcal/day.")

    assert wm.activity_factor is not None
    wm.daily_calories = round(wm.bmr * wm.activity_factor, 2)
    wm.log_rule(
        rule_id="Rule 18",
        layer=LAYER_NAMES[4],
        condition=wm.kb.rows[18]["if_condition"],
        explanation=f"Calculated Daily_Calories = {wm.daily_calories:.2f} kcal/day.",
    )

    wm.kb.assign(wm, "calorie_level", 19, 23)

    p_range = (
        round(activity_spec["protein_g_per_kg"][0] * w, 1),
        round(activity_spec["protein_g_per_kg"][1] * w, 1),
    )
    c_range = (
        round(activity_spec["carbs_g_per_kg"][0] * w, 1),
        round(activity_spec["carbs_g_per_kg"][1] * w, 1),
    )
    f_range = (
        round(activity_spec["fat_g_per_kg"][0] * w, 1),
        round(activity_spec["fat_g_per_kg"][1] * w, 1),
    )
    w_range = (
        round((activity_spec["water_ml_per_kg"][0] * w) / 1000.0, 2),
        round((activity_spec["water_ml_per_kg"][1] * w) / 1000.0, 2),
    )

    wm.nutrient_targets = NutrientTargets(
        protein_range_g=p_range,
        carbs_range_g=c_range,
        fat_range_g=f_range,
        water_range_l=w_range,
        protein_target_g=round((p_range[0] + p_range[1]) / 2.0, 1),
        carbs_target_g=round((c_range[0] + c_range[1]) / 2.0, 1),
        fat_target_g=round((f_range[0] + f_range[1]) / 2.0, 1),
        water_target_l=round((w_range[0] + w_range[1]) / 2.0, 2),
    )
    wm.log_rule(
        rule_id="Rule 24",
        layer=LAYER_NAMES[4],
        condition=wm.kb.rows[24]["if_condition"],
        explanation=(
            f"Baseline targets: Protein {p_range[0]}-{p_range[1]} g, "
            f"Carbohydrate {c_range[0]}-{c_range[1]} g, "
            f"Fat {f_range[0]}-{f_range[1]} g, "
            f"Water {w_range[0]}-{w_range[1]} L/day."
        ),
    )


# ---------------------------------------------------------------------------
# Layer 5: Goal Rules (Rules 25-32)
# ---------------------------------------------------------------------------


def _apply_layer_5_goals(wm: WorkingMemory) -> None:
    assert wm.daily_calories is not None and wm.nutrient_targets is not None
    goal = wm.raw_inputs.goal
    wm.effective_goal = goal

    n = wm.kb.select(wm, 25, 27)
    delta = {25: -wm.kb.values[25][0], 26: wm.kb.values[26][0], 27: 0}[n]
    wm.target_calories = round(wm.daily_calories + delta, 2)
    condition = ("Goal == Maintain (no calorie adjustment)" if goal == "Maintain"
                 else wm.kb.rows[n]["if_condition"])
    wm.log_rule(f"Rule {n}", LAYER_NAMES[5], condition,
                f"{wm.kb.rows[n]['then_action']} = {wm.target_calories:.2f} kcal.")
    if wm.kb.match(28, wm):
        wm.target_calories = wm.kb.values[28][0]
        wm.log_rule("Rule 28", LAYER_NAMES[5], wm.kb.rows[28]["if_condition"],
                    wm.kb.rows[28]["then_action"])

    if wm.kb.match(29, wm):
        wm.nutrient_targets.protein_target_g = wm.nutrient_targets.protein_range_g[1]
        wm.nutrient_targets.carbs_target_g = wm.nutrient_targets.carbs_range_g[0]
        wm.log_rule(
            "Rule 29",
            LAYER_NAMES[5],
            wm.kb.rows[29]["if_condition"],
            (
                f"Set Protein to upper bound ({wm.nutrient_targets.protein_target_g} g) "
                f"and Carbohydrate to lower bound ({wm.nutrient_targets.carbs_target_g} g)."
            ),
        )
    elif wm.kb.match(30, wm):
        wm.nutrient_targets.protein_target_g = wm.nutrient_targets.protein_range_g[1]
        wm.nutrient_targets.carbs_target_g = wm.nutrient_targets.carbs_range_g[1]
        wm.log_rule(
            "Rule 30",
            LAYER_NAMES[5],
            wm.kb.rows[30]["if_condition"],
            (
                f"Set Protein to upper bound ({wm.nutrient_targets.protein_target_g} g) "
                f"and Carbohydrate to upper bound ({wm.nutrient_targets.carbs_target_g} g)."
            ),
        )

    if wm.kb.match(31, wm):
        wm.add_unique(
            wm.warnings,
            "Your BMI category is Obesity, so a Weight_Gain goal may increase health risks.",
        )
        wm.add_unique(wm.suggestions, "Consider switching your goal to Weight_Loss.")
        wm.log_rule(
            "Rule 31",
            LAYER_NAMES[5],
            wm.kb.rows[31]["if_condition"],
            "Issued warning and suggested Weight_Loss.",
        )

    if wm.kb.match(32, wm):
        wm.add_unique(
            wm.warnings,
            "Your BMI category is Underweight, so a Weight_Loss goal is not advisable.",
        )
        wm.add_unique(wm.suggestions, "Consider switching your goal to Weight_Gain.")
        wm.log_rule(
            "Rule 32",
            LAYER_NAMES[5],
            wm.kb.rows[32]["if_condition"],
            "Issued warning and suggested Weight_Gain.",
        )


# ---------------------------------------------------------------------------
# Layer 6: Diet Type (Rules 33-38)
# ---------------------------------------------------------------------------


def _apply_layer_6_diet_type(wm: WorkingMemory) -> None:
    assert wm.target_calories is not None and wm.nutrient_targets is not None
    diet = wm.raw_inputs.diet_type
    if not diet:
        return

    wm.active_constraints["diet_type"] = diet

    if wm.kb.match(33, wm):
        wm.nutrient_targets.carbs_target_g = min(wm.nutrient_targets.carbs_target_g, 50.0)
        wm.nutrient_targets.fat_target_g = wm.nutrient_targets.fat_range_g[1]
        wm.add_unique(wm.exclusions, "grains, sugary foods, and starchy foods")
        wm.log_rule(
            "Rule 33",
            LAYER_NAMES[6],
            wm.kb.rows[33]["if_condition"],
            "Configured low-carbohydrate, high-fat targets (<=50 g carbs); excluded grains, sugary foods, and starchy foods.",
        )
    elif wm.kb.match(34, wm):
        wm.add_unique(wm.exclusions, "meat, seafood, eggs, dairy, and honey")
        wm.log_rule(
            "Rule 34",
            LAYER_NAMES[6],
            wm.kb.rows[34]["if_condition"],
            "Excluded meat, seafood, eggs, dairy, and honey.",
        )
    elif wm.kb.match(35, wm):
        wm.nutrient_targets.protein_target_g = wm.nutrient_targets.protein_range_g[1]
        wm.add_unique(wm.priorities, "lean meat, fish, eggs, and legumes")
        wm.log_rule(
            "Rule 35",
            LAYER_NAMES[6],
            wm.kb.rows[35]["if_condition"],
            (
                f"Set Protein to upper bound ({wm.nutrient_targets.protein_target_g} g); "
                "prioritised lean meat, fish, eggs, and legumes."
            ),
        )
    elif wm.kb.match(36, wm):
        carbs, protein, fat = wm.kb.values[36]
        c_g = round((wm.target_calories * carbs / 100) / 4.0, 1)
        p_g = round((wm.target_calories * protein / 100) / 4.0, 1)
        f_g = round((wm.target_calories * fat / 100) / 9.0, 1)
        wm.nutrient_targets.carbs_target_g = c_g
        wm.nutrient_targets.protein_target_g = p_g
        wm.nutrient_targets.fat_target_g = f_g
        wm.nutrient_targets.macro_split_pct = {"carbs": carbs, "protein": protein, "fat": fat}
        wm.log_rule(
            "Rule 36",
            LAYER_NAMES[6],
            wm.kb.rows[36]["if_condition"],
            wm.kb.rows[36]["then_action"],
        )
    elif wm.kb.match(37, wm):
        wm.add_unique(
            wm.priorities, "fish, vegetables, whole grains, olive oil, and legumes"
        )
        wm.log_rule(
            "Rule 37",
            LAYER_NAMES[6],
            wm.kb.rows[37]["if_condition"],
            "Prioritised fish, vegetables, whole grains, olive oil, and legumes.",
        )
    elif wm.kb.match(38, wm):
        wm.add_unique(wm.exclusions, "meat and seafood (eggs and dairy allowed)")
        wm.log_rule(
            "Rule 38",
            LAYER_NAMES[6],
            wm.kb.rows[38]["if_condition"],
            "Excluded meat and seafood while allowing eggs and dairy.",
        )


# ---------------------------------------------------------------------------
# Layer 7: Chronic Disease (Rules 39-43)
# ---------------------------------------------------------------------------


def _apply_layer_7_chronic_disease(wm: WorkingMemory) -> None:
    assert wm.daily_calories is not None and wm.nutrient_targets is not None
    diseases = wm.raw_inputs.chronic_diseases
    wm.active_constraints["chronic_diseases"] = list(diseases)

    if wm.kb.match(39, wm):
        existing_sodium = wm.nutrient_targets.sodium_limit_mg
        wm.nutrient_targets.sodium_limit_mg = (
            min(existing_sodium, wm.kb.values[39][0]) if existing_sodium is not None else wm.kb.values[39][0]
        )
        wm.add_unique(wm.exclusions, "salty and processed foods")
        wm.add_unique(wm.priorities, "potassium-rich foods")
        wm.log_rule(
            "Rule 39",
            LAYER_NAMES[7],
            wm.kb.rows[39]["if_condition"],
            wm.kb.rows[39]["then_action"],
        )

    if wm.kb.match(40, wm):
        lower_carbs = wm.nutrient_targets.carbs_range_g[0]
        wm.nutrient_targets.carbs_cap_g = (
            min(wm.nutrient_targets.carbs_cap_g, lower_carbs)
            if wm.nutrient_targets.carbs_cap_g is not None
            else lower_carbs
        )
        # Keep the most restrictive target (e.g. Keto 50 g stays <= lower_carbs)
        wm.nutrient_targets.carbs_target_g = min(
            wm.nutrient_targets.carbs_target_g, wm.nutrient_targets.carbs_cap_g
        )
        wm.add_unique(wm.priorities, "high-fibre complex carbohydrates")
        wm.add_unique(wm.exclusions, "sugary drinks and sweets")
        wm.log_rule(
            "Rule 40",
            LAYER_NAMES[7],
            wm.kb.rows[40]["if_condition"],
            (
                f"Capped Carbohydrate at activity lower bound ({wm.nutrient_targets.carbs_cap_g} g); "
                f"effective carb target = {wm.nutrient_targets.carbs_target_g} g. "
                "Prioritised high-fibre complex carbohydrates and excluded sugary drinks and sweets."
            ),
        )

    if wm.kb.match(41, wm):
        lower_fat = wm.nutrient_targets.fat_range_g[0]
        wm.nutrient_targets.fat_cap_g = (
            min(wm.nutrient_targets.fat_cap_g, lower_fat)
            if wm.nutrient_targets.fat_cap_g is not None
            else lower_fat
        )
        wm.nutrient_targets.fat_target_g = min(
            wm.nutrient_targets.fat_target_g, wm.nutrient_targets.fat_cap_g
        )
        wm.add_unique(wm.exclusions, "Keto diet, fried foods, and high saturated fat foods")
        if wm.raw_inputs.diet_type == "Keto":
            wm.add_unique(
                wm.warnings,
                "Keto diet is excluded for Heart Disease due to elevated saturated fat risk.",
            )
            wm.add_unique(wm.suggestions, "Switch from Keto to Balanced or Mediterranean diet.")
        wm.log_rule(
            "Rule 41",
            LAYER_NAMES[7],
            wm.kb.rows[41]["if_condition"],
            (
                f"Excluded Keto, capped Fat at lower bound ({wm.nutrient_targets.fat_cap_g} g), "
                "limited saturated fat, and excluded fried foods."
            ),
        )

    has_obesity = "Obesity" in diseases or wm.bmi_category == "Obesity"
    if wm.kb.match(42, wm):
        wm.effective_goal = "Weight_Loss"
        proposed_target = round(wm.daily_calories - wm.kb.values[25][0], 2)
        wm.target_calories = proposed_target
        if wm.kb.match(28, wm):
            wm.target_calories = wm.kb.values[28][0]
            if not _has_fired(wm, "Rule 28"):
                wm.log_rule(
                    "Rule 28",
                    LAYER_NAMES[5],
                    wm.kb.rows[28]["if_condition"],
                    wm.kb.rows[28]["then_action"],
                )
        else:
            wm.target_calories = proposed_target

        wm.nutrient_targets.protein_target_g = wm.nutrient_targets.protein_range_g[1]
        lower_carbs = wm.nutrient_targets.carbs_range_g[0]
        if wm.nutrient_targets.carbs_cap_g is not None:
            wm.nutrient_targets.carbs_target_g = min(
                wm.nutrient_targets.carbs_target_g, wm.nutrient_targets.carbs_cap_g, lower_carbs
            )
        else:
            wm.nutrient_targets.carbs_target_g = min(
                wm.nutrient_targets.carbs_target_g, lower_carbs
            )
        wm.nutrient_targets.macro_split_pct = None
        wm.add_unique(wm.priorities, "high-fibre, low-calorie foods")
        wm.log_rule(
            "Rule 42",
            LAYER_NAMES[7],
            wm.kb.rows[42]["if_condition"],
            (
                f"Automatically set Goal = Weight_Loss (Target_Calories = {wm.target_calories:.2f} kcal, "
                f"Protein = {wm.nutrient_targets.protein_target_g} g, "
                f"Carbs <= {wm.nutrient_targets.carbs_target_g} g) "
                "and prioritised high-fibre, low-calorie foods."
            ),
        )
    elif has_obesity and wm.kb.rows[42]["is_active"]:
        wm.add_unique(wm.priorities, "high-fibre, low-calorie foods")

    if wm.kb.match(43, wm):
        applied_limits: list[str] = []
        if wm.nutrient_targets.sodium_limit_mg is not None:
            wm.nutrient_targets.sodium_limit_mg = min(wm.nutrient_targets.sodium_limit_mg, wm.kb.values[39][0])
            applied_limits.append(f"sodium < {wm.nutrient_targets.sodium_limit_mg:.0f} mg/day")
        if wm.nutrient_targets.carbs_cap_g is not None:
            wm.nutrient_targets.carbs_target_g = min(
                wm.nutrient_targets.carbs_target_g, wm.nutrient_targets.carbs_cap_g
            )
            applied_limits.append(f"carbs <= {wm.nutrient_targets.carbs_cap_g:.1f} g/day")
        if wm.nutrient_targets.fat_cap_g is not None:
            wm.nutrient_targets.fat_target_g = min(
                wm.nutrient_targets.fat_target_g, wm.nutrient_targets.fat_cap_g
            )
            applied_limits.append(f"fat <= {wm.nutrient_targets.fat_cap_g:.1f} g/day")
        wm.log_rule(
            "Rule 43",
            LAYER_NAMES[7],
            wm.kb.rows[43]["if_condition"],
            "Applied all restrictions together using the most restrictive limits: "
            + (", ".join(applied_limits) if applied_limits else "combined disease filters")
            + ".",
        )


# ---------------------------------------------------------------------------
# Layer 8: Allergy (Rules 44-50)
# ---------------------------------------------------------------------------


def _apply_layer_8_allergies(wm: WorkingMemory) -> None:
    allergies = wm.raw_inputs.allergies
    wm.active_constraints["allergies"] = list(allergies)

    if wm.kb.match(44, wm):
        wm.add_unique(wm.exclusions, "all tree nuts, peanuts, nut oils, and nut butters")
        wm.log_rule(
            "Rule 44",
            LAYER_NAMES[8],
            wm.kb.rows[44]["if_condition"],
            "Excluded all tree nuts, peanuts, nut oils, and nut butters.",
        )

    if wm.kb.match(45, wm):
        wm.add_unique(
            wm.exclusions,
            "sesame, sunflower, pumpkin, chia, flax seeds, tahini, and sesame oil",
        )
        wm.log_rule(
            "Rule 45",
            LAYER_NAMES[8],
            wm.kb.rows[45]["if_condition"],
            "Excluded sesame, sunflower, pumpkin, chia, and flax seeds, tahini, and sesame oil.",
        )

    if wm.kb.match(46, wm):
        wm.add_unique(
            wm.exclusions,
            "fish, shellfish, crustaceans, marine omega-3 supplements, and seafood sauces "
            "(fish sauce, oyster sauce, belacan, budu)",
        )
        wm.log_rule(
            "Rule 46",
            LAYER_NAMES[8],
            wm.kb.rows[46]["if_condition"],
            "Excluded fish, shellfish, crustaceans, marine omega-3 supplements, and seafood sauces/pastes.",
        )

    if wm.kb.match(47, wm):
        wm.add_unique(
            wm.exclusions,
            "bell peppers, chilli, cayenne, paprika, black pepper, sambal, and chilli paste",
        )
        wm.log_rule(
            "Rule 47",
            LAYER_NAMES[8],
            wm.kb.rows[47]["if_condition"],
            "Excluded bell peppers, chilli, cayenne, paprika, black pepper, sambal, and chilli paste.",
        )

    if wm.kb.match(48, wm):
        wm.add_unique(wm.exclusions, "wheat, barley, rye, and standard oats")
        wm.add_unique(wm.substitutions, "Use rice, quinoa, or certified gluten-free grains.")
        wm.log_rule(
            "Rule 48",
            LAYER_NAMES[8],
            wm.kb.rows[48]["if_condition"],
            "Excluded wheat, barley, rye, and standard oats; substituted rice, quinoa, or gluten-free grains.",
        )

    if wm.kb.match(49, wm):
        wm.add_unique(wm.exclusions, "cow milk, soft cheeses, cream, and whey concentrate")
        wm.add_unique(
            wm.substitutions, "Use lactose-free dairy, soy, or plant-based milk alternatives."
        )
        wm.log_rule(
            "Rule 49",
            LAYER_NAMES[8],
            wm.kb.rows[49]["if_condition"],
            "Excluded cow milk, soft cheeses, cream, and whey concentrate; substituted lactose-free dairy, soy, or plant alternatives.",
        )

    if wm.kb.match(50, wm):
        wm.add_unique(
            wm.exclusions,
            "mammalian meat (beef, pork, lamb, venison) and mammalian byproducts (gelatin, lard)",
        )
        wm.add_unique(
            wm.cautions,
            "Alpha-gal Syndrome: high-fat dairy is flagged as a caution — consult your clinician regarding individual tolerance.",
        )
        wm.log_rule(
            "Rule 50",
            LAYER_NAMES[8],
            wm.kb.rows[50]["if_condition"],
            "Excluded mammalian meat and byproducts (gelatin, lard); allowed poultry, fish (if no Seafood Allergy), and plant proteins; flagged high-fat dairy as a caution.",
        )


# ---------------------------------------------------------------------------
# Layer 9: Conflict & Combination Rules (Rules 51-56)
# ---------------------------------------------------------------------------


def _apply_layer_9_conflicts_and_combinations(wm: WorkingMemory) -> None:
    assert wm.nutrient_targets is not None
    diseases = set(wm.raw_inputs.chronic_diseases)
    allergies = set(wm.raw_inputs.allergies)
    diet = wm.raw_inputs.diet_type

    if wm.kb.match(51, wm):
        wm.add_unique(
            wm.warnings,
            "Diabetes with a Keto diet requires close medical supervision — please consult a doctor before following this plan.",
        )
        wm.log_rule(
            "Rule 51",
            LAYER_NAMES[9],
            wm.kb.rows[51]["if_condition"],
            "Warned user to consult a doctor due to Diabetes + Keto interaction.",
        )

    if wm.kb.match(52, wm):
        wm.add_unique(
            wm.warnings,
            "Hypertension with a Keto diet may elevate cardiovascular and electrolyte risks.",
        )
        wm.add_unique(
            wm.suggestions,
            "Consider a Balanced or Mediterranean diet instead of Keto for Hypertension.",
        )
        wm.log_rule(
            "Rule 52",
            LAYER_NAMES[9],
            wm.kb.rows[52]["if_condition"],
            "Issued warning and suggested Balanced or Mediterranean diet.",
        )

    if wm.kb.match(53, wm):
        wm.add_unique(wm.priorities, "legumes, tofu, and tempeh as main protein sources")
        wm.log_rule(
            "Rule 53",
            LAYER_NAMES[9],
            wm.kb.rows[53]["if_condition"],
            "Set main protein sources to legumes, tofu, and tempeh.",
        )

    if wm.kb.match(54, wm):
        wm.add_unique(wm.priorities, "eggs, soy, and lactose-free dairy as protein sources")
        wm.log_rule(
            "Rule 54",
            LAYER_NAMES[9],
            wm.kb.rows[54]["if_condition"],
            "Set protein sources to eggs, soy, and lactose-free dairy.",
        )

    if wm.kb.match(55, wm):
        wm.active_constraints["require_poultry_egg_plant_only"] = True
        wm.add_unique(wm.priorities, "poultry, eggs, and plant protein only")
        wm.log_rule(
            "Rule 55",
            LAYER_NAMES[9],
            wm.kb.rows[55]["if_condition"],
            "Restricted proteins to poultry, eggs, and plant protein only.",
        )

    if wm.kb.match(56, wm):
        wm.nutrient_targets.protein_target_g = wm.nutrient_targets.protein_range_g[1]
        wm.add_unique(wm.priorities, "soft, easy-to-digest meals")
        wm.log_rule(
            "Rule 56",
            LAYER_NAMES[9],
            wm.kb.rows[56]["if_condition"],
            (
                f"Set Protein to upper bound ({wm.nutrient_targets.protein_target_g} g) "
                "and prioritised soft, easy-to-digest meals."
            ),
        )


# ---------------------------------------------------------------------------
# Layer 10: Output & Safety (Rules 57-61)
# ---------------------------------------------------------------------------


def _call_meal_fetcher(
    meal_fetcher: MealFetcher,
    slot: str,
    constraints: dict[str, Any],
    client: Any | None,
) -> list[dict[str, Any]]:
    if client is not None:
        return meal_fetcher(slot, constraints, client=client)
    return meal_fetcher(slot, constraints)


def _candidate_food_id(candidate: dict[str, Any]) -> int | None:
    fid_raw = candidate.get("food_id") if candidate.get("food_id") is not None else candidate.get("id")
    try:
        return int(fid_raw)
    except (TypeError, ValueError):
        return None


def _select_daily_plan(pools, shares, wm, recent_food_ids, seed):
    """Optimize across filtered slots. Missing slots retain their own energy budget."""
    slots = [slot for slot in shares if pools[slot]]
    if not slots:
        return {}
    # Use hundredths of kcal so floating-point arithmetic cannot break ties.
    target = round(wm.target_calories * sum(shares[k] for k in slots) * 100)
    scaled = sum(shares[k] for k in slots)
    nutrients = wm.nutrient_targets
    carbs = nutrients.carbs_target_g * scaled
    protein = nutrients.protein_target_g * scaled
    fat = nutrients.fat_target_g * scaled
    history = {}
    recent = recent_food_ids or []
    for i, fid in enumerate(recent):
        rank = recent[fid] if isinstance(recent, dict) else (0 if isinstance(recent, set) else i)
        history.setdefault(int(fid), int(rank))

    def features(slot, idx, food):
        meal = _format_meal_summary(food)
        fid = _candidate_food_id(food)
        kcal = round(meal["calories"] * 100)
        slot_target = wm.target_calories * shares[slot]
        priority = _meal_rank_key(food, wm.active_constraints, slot_target)[0]
        rank = history.get(fid)
        token = f"{seed}:{slot}:{meal['id'] or idx}"
        tie = int.from_bytes(hashlib.sha256(token.encode()).digest()[:8], "big")
        return (kcal, idx, meal["carbs_g"], meal["protein_g"], meal["fat_g"],
                abs(kcal/100 - slot_target), priority, int(rank is not None),
                -(rank or 0), tie, nutrient_rank(food, wm.active_constraints))

    groups = [sorted(features(k,i,f) for i,f in enumerate(pools[k])) for k in slots]
    # Binary search the final slot for each prefix. Keep the closest daily total
    # on each side without materializing the full Cartesian product.
    last = groups[-1]
    energies = [m[0] for m in last]
    below, above = None, None
    for prefix in product(*groups[:-1]):
        subtotal = sum(m[0] for m in prefix)
        j = bisect_right(energies, target - subtotal)
        if j:
            below = max(below or 0, subtotal + energies[j-1])
        if j < len(last):
            value = subtotal + energies[j]
            above = value if above is None else min(above, value)

    # Check the nearest total on both sides before considering the fallback.
    policy = wm.active_constraints["calorie_policy"]
    low = ceil(policy["lower"] * scaled * 100 - 1e-7)
    high = floor(policy["upper"] * scaled * 100 + 1e-7)
    totals = [v for v in (below, above) if v is not None]
    # bisect_right includes exact matches in "below".
    if not any(low <= v <= high for v in totals):
        low = high = min(totals, key=lambda v: abs(target-v))
    elif wm.effective_goal != "Weight_Loss":
        # For gain and maintenance, prioritize the closest energy total within the band.
        delta = min(abs(target-v) for v in totals if low <= v <= high)
        low, high = max(low, target-delta), min(high, target+delta)
    best = None
    for prefix in product(*groups[:-1]):
        subtotal = sum(m[0] for m in prefix)
        start = bisect_left(energies, low - subtotal)
        stop = bisect_right(energies, high - subtotal)
        for i in range(start, stop):
            combo = (*prefix, last[i])
            difference = abs(subtotal + last[i][0] - target)/100
            macro_error = (4*abs(sum(m[2] for m in combo)-carbs)
                           + 4*abs(sum(m[3] for m in combo)-protein)
                           + 9*abs(sum(m[4] for m in combo)-fat))
            score = (difference*3 + macro_error + .8*sum(m[5] for m in combo)
                     + 30*sum(m[6] for m in combo))
            # Prefer fresh meals among nutritionally similar combinations.
            key = (round((score + 100*sum(m[7] for m in combo))/25), sum(m[7] for m in combo), sum(m[8] for m in combo),
                   sum(m[9] for m in combo), score)
            # Only medical profiles use the extra ranking. Do not change normal rotation.
            if wm.active_constraints.get("chronic_diseases"):
                key = (difference, sum(m[10][0] for m in combo),
                       sum(m[10][1] for m in combo), key)
            if best is None or key < best:
                best = key
                selected = {s: m[1] for s,m in zip(slots,combo)}
    return selected


def _apply_layer_10_output_and_safety(
    wm: WorkingMemory,
    meal_fetcher: MealFetcher,
    client: Any | None = None,
    *,
    plan_date: str | None = None,
    recent_food_ids: list[int] | set[int] | dict[int, int] | None = None,
    rotation_seed: str | None = None,
) -> None:
    assert wm.target_calories is not None and wm.nutrient_targets is not None

    shares = dict(zip(("breakfast", "lunch", "dinner"), (v/100 for v in wm.kb.values[58])))
    wm.active_constraints["meal_shares"] = shares
    wm.active_constraints["prefer_legumes"] = any(
        _has_fired(wm, f"Rule {n}") for n in (35, 37, 53, 54, 55)
    )
    wm.active_constraints["prefer_soft"] = _has_fired(wm, "Rule 56")
    wm.active_constraints["age_group"] = wm.age_group
    wm.active_constraints["bmi_category"] = wm.bmi_category
    wm.active_constraints["prefer_fibre"] = "high-fibre, low-calorie foods" in wm.priorities
    wm.active_constraints["target_calories"] = wm.target_calories
    policy = calorie_policy(wm)
    wm.active_constraints["calorie_policy"] = policy
    wm.active_constraints["daily_caps"] = {
        k: v for k, v in (("carbs_g", wm.nutrient_targets.carbs_cap_g),
                          ("fat_g", wm.nutrient_targets.fat_cap_g)) if v is not None
    }
    wm.active_constraints["daily_sodium_limit_mg"] = (
        wm.nutrient_targets.sodium_limit_mg
        if wm.nutrient_targets.sodium_limit_mg is not None
        else wm.kb.values[39][0]
    )

    if plan_date is not None:
        wm.active_constraints["plan_date"] = plan_date
    if recent_food_ids is not None:
        wm.active_constraints["recent_food_ids"] = recent_food_ids
    if rotation_seed is not None:
        wm.active_constraints["rotation_seed"] = rotation_seed

    wm.log_rule(
        "Rule 57",
        LAYER_NAMES[10],
        wm.kb.rows[57]["if_condition"],
        "Generating personalized meal plan for breakfast, lunch, and dinner.",
    )
    wm.log_rule(
        "Rule 58",
        LAYER_NAMES[10],
        wm.kb.rows[58]["if_condition"],
        wm.kb.rows[58]["then_action"],
    )

    slots_output: dict[str, Any] = {}
    totals = {"calories": 0.0, "carbs_g": 0.0, "protein_g": 0.0, "fat_g": 0.0, "sodium_mg": 0.0}
    has_missing_slot = False
    any_meal_recommended = False
    pools = {}
    for slot in shares:
        foods = _call_meal_fetcher(meal_fetcher, slot, wm.active_constraints, client) or []
        if wm.active_constraints["prefer_soft"]:
            foods = [f for f in foods if f.get("is_soft_easy_digest")] or foods
        pools[slot] = foods
    selected = _select_daily_plan(pools, shares, wm, recent_food_ids,
                                  rotation_seed or plan_date or "default")

    def evaluate(indices):
        foods = [pools[k][idx] for k, idx in indices.items()]
        fit = fit_servings(foods, wm.active_constraints)
        if fit is None:
            return None
        (outside, gap, change), scales = fit
        missing = sum(nutrient_rank(f, wm.active_constraints)[0] for f in foods)
        return (outside, max(scales, default=1)-min(scales, default=1) if not outside else 0, gap, missing, change), dict(zip(indices, scales))

    best_fit = evaluate(selected)
    if best_fit is None or (len(selected) == 3 and (best_fit[0][0] or best_fit[0][1])):
        # Try different combinations if the nearest unscaled set cannot fit.
        slots = list(selected)
        choices = [sorted(range(len(pools[k])), key=lambda i:
                   abs(_format_meal_summary(pools[k][i])["calories"] -
                       shares[k]*wm.target_calories))[:20] for k in slots]
        for indices in product(*choices):
            candidate = dict(zip(slots, indices))
            fit = evaluate(candidate)
            if fit is not None and (best_fit is None or fit[0] < best_fit[0]):
                selected, best_fit = candidate, fit
    missing_message = NO_SUITABLE_MEAL_MESSAGE
    if best_fit is None or (len(selected) == 3 and best_fit[0][0]):
        missing_message = "No plan found within the calorie range and current restrictions."
        pools = {slot: [] for slot in shares}
        best_fit = None
    factors = best_fit[1] if best_fit else {}
    low, high = policy["percentages"]
    wm.fired_rules[-1].explanation += f" Daily planning range {low}–{high}% of target."
    if any(v != 1 for v in factors.values()):
        labels = ", ".join(f"{slot} {value:g}×" for slot, value in factors.items())
        wm.fired_rules[-1].explanation += f" Estimated servings: {labels}."

    for slot, share in shares.items():
        slot_target_kcal = round(wm.target_calories * share, 2)
        candidates = pools[slot]

        if not candidates:
            has_missing_slot = True
            slots_output[slot] = {
                "status": "no_suitable_meal",
                "target_calories": slot_target_kcal,
                "share_pct": int(round(share * 100)),
                "meal": None,
                "alternatives": [],
                "message": missing_message,
            }
            continue

        chosen_idx = selected[slot]
        chosen_raw = candidates[chosen_idx]
        any_meal_recommended = True
        factor = factors[slot]
        adjusted = serving(chosen_raw, factor)
        top_meal = _format_meal_summary(adjusted)
        if wm.active_constraints.get("chronic_diseases"):
            for field in ("sodium_mg", "potassium_mg", "fibre_g", "saturated_fat_g"):
                top_meal[field] = (None if adjusted.get("nutrients_unverified")
                                   or field in adjusted.get("missing_nutrients", ())
                                   else adjusted.get(field))
        if adjusted.get("portion_label"):
            top_meal.update(portion_multiplier=factor, portion_label=adjusted["portion_label"],
                            serving_size_g=adjusted.get("serving_size_g"),
                            calorie_diff=round(abs(top_meal["calories"] - slot_target_kcal), 2))
        alt_meals = [
            _format_meal_summary(m)
            for idx, m in enumerate(candidates)
            if idx != chosen_idx
        ][:3]
        slots_output[slot] = {
            "status": "ok",
            "target_calories": slot_target_kcal,
            "share_pct": int(round(share * 100)),
            "meal": top_meal,
            "alternatives": alt_meals,
            "message": None,
        }
        totals["calories"] += top_meal["calories"]
        totals["carbs_g"] += top_meal["carbs_g"]
        totals["protein_g"] += top_meal["protein_g"]
        totals["fat_g"] += top_meal["fat_g"]
        if top_meal["sodium_mg"] is None:
            totals["sodium_mg"] = None
        elif totals["sodium_mg"] is not None:
            totals["sodium_mg"] += float(top_meal["sodium_mg"])

    wm.meal_plan = {
        "calorie_policy": policy,
        "range_status": energy_state(policy, totals["calories"], not has_missing_slot),
        "plan_date": plan_date,
        "slots": slots_output,
        "totals": {k: round(v, 1) if v is not None else None for k, v in totals.items()},
        "has_missing_slots": has_missing_slot,
        "fallback_message": missing_message if has_missing_slot else None,
    }

    if any_meal_recommended:
        wm.log_rule(
            "Rule 59",
            LAYER_NAMES[10],
            wm.kb.rows[59]["if_condition"],
            "Included calories, carbohydrates, protein, and fat for every recommended meal.",
        )

    if has_missing_slot:
        wm.log_rule(
            "Rule 60",
            LAYER_NAMES[10],
            wm.kb.rows[60]["if_condition"],
            missing_message,
        )

    wm.disclaimer = MEDICAL_DISCLAIMER
    wm.log_rule(
        "Rule 61",
        LAYER_NAMES[10],
        wm.kb.rows[61]["if_condition"],
        "Attached medical disclaimer: NutriSync does not provide medical diagnoses.",
    )


# ---------------------------------------------------------------------------
# Rule Audit Helpers (All 61 Rules: Fired + Not Triggered)
# ---------------------------------------------------------------------------


def build_rule_evaluations_and_catalog(wm, catalog_rules=None):
    """Use the same validated snapshot as the executed inference."""
    fired = {extract_rule_number(r.rule_id): r for r in wm.fired_rules}
    result = []
    for n, row in sorted(wm.kb.rows.items()):
        fr = fired.get(n)
        if n == 27 and fr and wm.raw_inputs.goal == "Maintain":
            row = dict(row, if_condition=fr.condition)
        status = "Fired" if fr else ("Not Triggered" if row["is_active"] else "Disabled")
        reason = f"{status}: {row['if_condition']}"
        if wm.access == "Denied" and n > 2:
            reason = "Skipped because access was denied."
        result.append(dict(row, rule_number=n, is_fired=bool(fr), status=status,
                           audit_explanation=fr.explanation if fr else reason))
    return result


def build_rule_evaluations_payload(
    wm: WorkingMemory,
    catalog_rules: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build complete 61-row rule_evaluations payload (both fired and non-fired)."""
    enriched = build_rule_evaluations_and_catalog(wm, catalog_rules)
    payload: list[dict[str, Any]] = []
    for row in enriched:
        if row.get("rule_id") is not None:
            payload.append(
                {
                    "rule_id": row["rule_id"],
                    "is_fired": bool(row["is_fired"]),
                    "explanation": row["audit_explanation"],
                }
            )
    return payload


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def run_inference_engine(
    profile: UserProfileInput | dict[str, Any],
    meal_fetcher: MealFetcher = fetch_filtered_meals,
    client: Any | None = None,
    *,
    catalog_rules: list[dict[str, Any]] | None = None,
    plan_date: str | None = None,
    recent_food_ids: list[int] | set[int] | dict[int, int] | None = None,
    rotation_seed: str | None = None,
) -> WorkingMemory:
    """Execute NutriSync's 10-layer forward-chaining engine deterministically."""
    user_input = (
        profile
        if isinstance(profile, UserProfileInput)
        else UserProfileInput(**profile)
    )
    wm = WorkingMemory(raw_inputs=user_input)
    if catalog_rules is None:
        catalog_rules = fetch_rules(active_only=False, client=client)
    wm.kb = Knowledge(catalog_rules)

    if not _apply_layer_1_access(wm):
        return wm

    _apply_layer_2_classification(wm)
    activity_spec = _apply_layer_3_activity(wm)
    _apply_layer_4_calories_and_baseline(wm, activity_spec)
    _apply_layer_5_goals(wm)
    _apply_layer_6_diet_type(wm)
    _apply_layer_7_chronic_disease(wm)
    _apply_layer_8_allergies(wm)
    _apply_layer_9_conflicts_and_combinations(wm)
    _apply_layer_10_output_and_safety(
        wm,
        meal_fetcher=meal_fetcher,
        client=client,
        plan_date=plan_date,
        recent_food_ids=recent_food_ids,
        rotation_seed=rotation_seed,
    )
    return wm