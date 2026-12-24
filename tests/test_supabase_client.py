"""Unit tests for NutriSync's 19-table Supabase client, schema_and_seed.sql, and meal filtering."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.db.supabase_client import (
    MEAL_CALORIE_SHARES,
    create_inference_run,
    create_meal_plan,
    fetch_allergies,
    fetch_exercise_logs,
    fetch_filtered_meals,
    fetch_food_substitutes,
    fetch_foods,
    fetch_inference_runs,
    fetch_meal_plan,
    fetch_medical_conditions,
    fetch_meal_plans_history,
    fetch_rule_evaluations,
    fetch_rules,
    fetch_step_logs,
    fetch_user,
    fetch_user_allergies,
    fetch_user_medical_conditions,
    fetch_user_profile,
    fetch_water_logs,
    fetch_weight_logs,
    get_supabase_client,
    log_exercise,
    log_meal_intake,
    log_rule_evaluations,
    log_steps,
    log_water,
    log_weight,
    get_shared_supabase_client,
    update_meal_plan_item_completion,
    upsert_user_profile,
)

_TABLE_PK_FIELDS: dict[str, str] = {
    "users": "user_id",
    "user_profiles": "profile_id",
    "medical_conditions": "condition_id",
    "allergies": "allergy_id",
    "foods": "food_id",
    "food_substitutes": "substitute_id",
    "meal_plans": "meal_plan_id",
    "meal_plan_items": "meal_item_id",
    "meal_intake_logs": "intake_id",
    "water_logs": "water_log_id",
    "weight_logs": "weight_log_id",
    "step_logs": "step_log_id",
    "exercise_logs": "exercise_log_id",
    "rules": "rule_id",
    "inference_runs": "inference_run_id",
    "rule_evaluations": "evaluation_id",
}


class FakeQuery:
    """In-memory mock of the Supabase PostgREST query builder."""

    def __init__(self, table_name: str, store: list[dict]):
        self._table_name = table_name
        self._store = store
        self._selected = list(store)
        self._filters: list[tuple[str, object]] = []
        self._op = "select"
        self._payload: dict | list[dict] | None = None
        self._on_conflict: str | None = None
        self._order_field: str | None = None
        self._order_desc = False
        self._limit: int | None = None

    def select(self, *_args, **_kwargs) -> FakeQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict | list[dict]) -> FakeQuery:
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload: dict) -> FakeQuery:
        self._op = "update"
        self._payload = payload
        return self

    def delete(self) -> FakeQuery:
        self._op = "delete"
        return self

    def upsert(self, payload: dict, on_conflict: str | None = None) -> FakeQuery:
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def eq(self, field: str, value: object) -> FakeQuery:
        self._filters.append((field, value))
        if field == "is_active" and value is True:
            self._selected = [
                row for row in self._selected if row.get("is_active", True) is True
            ]
        else:
            self._selected = [row for row in self._selected if row.get(field) == value]
        return self

    def _time_filter(self, field, value, compare):
        def as_utc(raw):
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        self._selected = [row for row in self._selected
                          if row.get(field) and compare(as_utc(row[field]), as_utc(value))]
        return self

    def gte(self, field, value):
        from operator import ge
        return self._time_filter(field, value, ge)

    def lt(self, field, value):
        from operator import lt
        return self._time_filter(field, value, lt)

    def contains(self, field: str, values: list[str]) -> FakeQuery:
        target = set(values)
        if field == "diet_tags":
            self._selected = [
                row
                for row in self._selected
                if target.issubset(set(row.get("diet_tags") or row.get("diet_types") or []))
            ]
        else:
            self._selected = [
                row for row in self._selected if target.issubset(set(row.get(field) or []))
            ]
        return self

    def order(self, field: str, desc: bool = False) -> FakeQuery:
        self._order_field = field
        self._order_desc = desc
        return self

    def limit(self, count: int) -> FakeQuery:
        self._limit = count
        return self

    def _next_id(self, pk_field: str) -> int:
        existing = [int(r[pk_field]) for r in self._store if r.get(pk_field) is not None]
        return (max(existing) + 1) if existing else 1

    def execute(self) -> SimpleNamespace:
        pk_field = _TABLE_PK_FIELDS.get(self._table_name)

        if self._op == "insert":
            rows = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted: list[dict] = []
            for row in rows:
                item = dict(row or {})
                if self._table_name == "water_logs":
                    item.setdefault("logged_at", datetime.now(timezone.utc).isoformat())
                if pk_field and item.get(pk_field) is None:
                    item[pk_field] = self._next_id(pk_field)
                self._store.append(item)
                inserted.append(dict(item))
            return SimpleNamespace(data=inserted)

        if self._op == "update":
            updated: list[dict] = []
            for row in self._store:
                if all(row.get(k) == v for k, v in self._filters):
                    row.update(dict(self._payload or {}))
                    updated.append(dict(row))
            return SimpleNamespace(data=updated)

        if self._op == "delete":
            kept: list[dict] = []
            deleted: list[dict] = []
            for row in self._store:
                if all(row.get(k) == v for k, v in self._filters):
                    deleted.append(dict(row))
                else:
                    kept.append(row)
            self._store[:] = kept
            return SimpleNamespace(data=deleted)

        if self._op == "upsert":
            item = dict(self._payload or {})
            conflict_key = self._on_conflict
            match = None
            if conflict_key and item.get(conflict_key) is not None:
                for row in self._store:
                    if row.get(conflict_key) == item[conflict_key]:
                        match = row
                        break
            if match is not None:
                match.update(item)
                return SimpleNamespace(data=[dict(match)])
            if pk_field and item.get(pk_field) is None:
                item[pk_field] = self._next_id(pk_field)
            self._store.append(item)
            return SimpleNamespace(data=[dict(item)])

        rows = list(self._selected)
        if self._order_field:
            rows.sort(
                key=lambda r: (r.get(self._order_field) is None, r.get(self._order_field)),
                reverse=self._order_desc,
            )
        if self._limit is not None:
            rows = rows[: self._limit]
        return SimpleNamespace(data=rows)


class FakeSupabaseClient:
    """Fake Supabase client serving in-memory tables (supports legacy meal list or table dict)."""

    def __init__(self, data: list[dict] | dict[str, list[dict]] | None = None):
        if isinstance(data, dict):
            self._tables: dict[str, list[dict]] = {
                k: [dict(r) for r in v] for k, v in data.items()
            }
        else:
            self._tables = {"foods": [dict(r) for r in (data or [])]}

    def table(self, name: str) -> FakeQuery:
        store = self._tables.setdefault(name, [])
        return FakeQuery(name, store)


def _sample_meals() -> list[dict]:
    """Legacy-shaped rows (compatible with existing engine/app tests) plus new food columns."""
    return [
        {
            "id": "1",
            "name": "Bubur Ayam Kampung",
            "meal_slot": "breakfast",
            "calories": 340,
            "protein_g": 24,
            "carbs_g": 45,
            "fat_g": 7,
            "sodium_mg": 380,
            "diet_types": ["Balanced", "High Protein"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": False,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": False,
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
            "id": "2",
            "name": "Nasi Lemak Bungkus Klasik",
            "meal_slot": "breakfast",
            "calories": 560,
            "protein_g": 18,
            "carbs_g": 64,
            "fat_g": 26,
            "sodium_mg": 780,
            "diet_types": ["Balanced"],
            "allergens_present": ["Nut Allergy", "Seafood Allergy", "Pepper Allergy"],
            "is_high_fibre_complex_carb": False,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": False,
            "is_low_sat_fat": False,
            "is_soft_easy_digest": False,
            "is_legume_tofu_tempeh_poultry_egg": True,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": True,
            "has_seafood_sauce_or_paste": True,
            "has_pepper_or_sambal": True,
        },
        {
            "id": "3",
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
            "id": "4",
            "name": "Avocado & Poached Eggs",
            "meal_slot": "breakfast",
            "calories": 460,
            "protein_g": 21,
            "carbs_g": 8,
            "fat_g": 38,
            "sodium_mg": 320,
            "diet_types": ["Keto", "Vegetarian", "High Protein"],
            "allergens_present": [],
            "is_high_fibre_complex_carb": False,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": True,
            "is_low_sat_fat": False,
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
            "id": "5",
            "name": "Greek Yogurt Parfait",
            "meal_slot": "breakfast",
            "calories": 380,
            "protein_g": 20,
            "carbs_g": 34,
            "fat_g": 18,
            "sodium_mg": 110,
            "diet_types": ["Vegetarian", "Mediterranean", "High Protein"],
            "allergens_present": ["Lactose Intolerance"],
            "is_high_fibre_complex_carb": True,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": True,
            "is_low_sat_fat": False,
            "is_soft_easy_digest": True,
            "is_legume_tofu_tempeh_poultry_egg": False,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": True,
            "has_grain_or_starchy_or_sugar": False,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
        },
        {
            "id": "6",
            "name": "Beef Rendang with White Rice",
            "meal_slot": "lunch",
            "calories": 860,
            "protein_g": 42,
            "carbs_g": 74,
            "fat_g": 42,
            "sodium_mg": 920,
            "diet_types": ["Balanced", "High Protein"],
            "allergens_present": ["Alpha-gal Syndrome", "Pepper Allergy"],
            "is_high_fibre_complex_carb": False,
            "is_high_fibre_low_cal": False,
            "is_potassium_rich": False,
            "is_low_sat_fat": False,
            "is_soft_easy_digest": False,
            "is_legume_tofu_tempeh_poultry_egg": False,
            "has_mammalian_meat_or_byproduct": True,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": True,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": True,
        },
        {
            "id": "7",
            "name": "Ayam Bakar Kunyit with Brown Rice",
            "meal_slot": "lunch",
            "calories": 620,
            "protein_g": 44,
            "carbs_g": 62,
            "fat_g": 20,
            "sodium_mg": 460,
            "diet_types": ["Balanced", "High Protein"],
            "allergens_present": [],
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
            "id": "8",
            "name": "Tempeh & Tofu Red-Rice Bowl",
            "meal_slot": "lunch",
            "calories": 560,
            "protein_g": 28,
            "carbs_g": 62,
            "fat_g": 20,
            "sodium_mg": 390,
            "diet_types": ["Vegan", "Vegetarian", "Balanced", "High Protein"],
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
            "id": "9",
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
    ]


def _new_schema_tables() -> dict[str, list[dict]]:
    """Build in-memory fixtures mirroring the live 19-table Supabase schema."""
    return {
        "users": [
            {
                "user_id": 1,
                "auth_user_id": None,
                "full_name": "Demo Learner",
                "email": "demo_seed@nutrisync.local",
                "password_hash": "hash",
                "is_deleted": False,
            }
        ],
        "user_profiles": [
            {
                "profile_id": 1,
                "user_id": 1,
                "age": 29,
                "gender": "Female",
                "height_cm": 165.0,
                "starting_weight_kg": 68.0,
                "current_weight_kg": 68.0,
                "target_weight_kg": 60.0,
                "activity_level": "Moderately Active",
                "health_goal": "Weight_Loss",
                "diet_type": "Balanced",
            }
        ],
        "medical_conditions": [
            {"condition_id": 1, "condition_name": "Hypertension", "description": "Sodium control"},
            {"condition_id": 2, "condition_name": "Diabetes", "description": "Glycemic control"},
        ],
        "user_medical_conditions": [{"user_id": 1, "condition_id": 1}],
        "allergies": [
            {"allergy_id": 1, "allergy_name": "Nut Allergy", "restriction_type": "Exclude"},
            {"allergy_id": 3, "allergy_name": "Seafood Allergy", "restriction_type": "Exclude"},
        ],
        "user_allergies": [{"user_id": 1, "allergy_id": 1}],
        "foods": [
            {
                "food_id": 1,
                "food_name": "Banana Oat & Chia Bowl",
                "description": "Rolled oats cooked with banana and cinnamon",
                "meal_slot": "Breakfast",
                "food_category": "Porridge",
                "diet_tags": ["Balanced", "Vegan", "Vegetarian"],
                "ingredients": ["Rolled oats", "Banana", "Cinnamon", "Almond milk"],
                "serving_size_g": 250.0,
                "calories_kcal": 410.0,
                "carbohydrates_g": 62.0,
                "protein_g": 12.0,
                "fat_g": 11.0,
                "fibre_g": 8.5,
                "sodium_mg": 80.0,
                "potassium_mg": 540.0,
                "saturated_fat_g": 1.9,
                "halal_status": "Halal-Certified",
                "cooking_method": "Boiled",
                "preparation_minutes": 12,
                "is_soft_easy_digest": True,
                "has_mammalian_meat_or_byproduct": False,
                "has_high_fat_dairy_caution": False,
                "has_grain_or_starchy_or_sugar": True,
                "has_processed_or_fried": False,
                "has_seafood_sauce_or_paste": False,
                "has_pepper_or_sambal": False,
                "is_active": True,
            },
            {
                "food_id": 5,
                "food_name": "Steamed Tempeh & Brown Rice Bento",
                "description": "Steamed tempeh slices with brown rice and greens",
                "meal_slot": "Lunch",
                "food_category": "Plant Bowl",
                "diet_tags": ["Vegan", "Vegetarian", "High Protein", "Balanced"],
                "ingredients": ["Tempeh", "Brown rice", "Bok choy"],
                "serving_size_g": 320.0,
                "calories_kcal": 640.0,
                "carbohydrates_g": 60.0,
                "protein_g": 34.0,
                "fat_g": 24.0,
                "fibre_g": 11.0,
                "sodium_mg": 260.0,
                "potassium_mg": 780.0,
                "saturated_fat_g": 4.0,
                "halal_status": "Halal-Certified",
                "cooking_method": "Steamed",
                "preparation_minutes": 18,
                "is_soft_easy_digest": True,
                "has_mammalian_meat_or_byproduct": False,
                "has_high_fat_dairy_caution": False,
                "has_grain_or_starchy_or_sugar": True,
                "has_processed_or_fried": False,
                "has_seafood_sauce_or_paste": False,
                "has_pepper_or_sambal": False,
                "is_active": True,
            },
            {
                "food_id": 7,
                "food_name": "Herb-Baked Salmon & Brown Rice Plate",
                "description": "Baked salmon fillet served with steamed brown rice",
                "meal_slot": "Lunch",
                "food_category": "Seafood Plate",
                "diet_tags": ["Balanced", "Mediterranean", "High Protein"],
                "ingredients": ["Salmon fillet", "Brown rice", "Broccoli"],
                "serving_size_g": 330.0,
                "calories_kcal": 665.0,
                "carbohydrates_g": 54.0,
                "protein_g": 42.0,
                "fat_g": 26.0,
                "fibre_g": 8.0,
                "sodium_mg": 290.0,
                "potassium_mg": 920.0,
                "saturated_fat_g": 4.5,
                "halal_status": "Halal-Certified",
                "cooking_method": "Baked",
                "preparation_minutes": 22,
                "is_soft_easy_digest": True,
                "has_mammalian_meat_or_byproduct": False,
                "has_high_fat_dairy_caution": False,
                "has_grain_or_starchy_or_sugar": True,
                "has_processed_or_fried": False,
                "has_seafood_sauce_or_paste": False,
                "has_pepper_or_sambal": False,
                "is_active": True,
            },
        ],
        "food_allergens": [
            {"food_id": 1, "allergy_id": 1},
            {"food_id": 7, "allergy_id": 3},
        ],
        "food_substitutes": [
            {
                "substitute_id": 1,
                "original_food_id": 7,
                "alternative_food_id": 5,
                "calorie_difference": -25.0,
                "description": "Plant-based tempeh swap.",
                "dietary_tags": ["Vegan", "Vegetarian", "High Protein"],
            }
        ],
        "meal_plans": [],
        "meal_plan_items": [],
        "meal_intake_logs": [],
        "water_logs": [],
        "weight_logs": [],
        "step_logs": [],
        "exercise_logs": [],
        "rules": [
            {
                "rule_id": 1,
                "rule_code": "R01",
                "layer_number": 1,
                "rule_name": "Adult Access Granted",
                "if_condition": "Age >= 18",
                "then_action": "Access = Granted",
                "description": "Adult access rule.",
                "is_active": True,
            }
        ],
        "inference_runs": [],
        "rule_evaluations": [],
    }


def test_meal_calorie_shares_sum_to_one():
    assert MEAL_CALORIE_SHARES == {"breakfast": 0.25, "lunch": 0.40, "dinner": 0.35}
    assert sum(MEAL_CALORIE_SHARES.values()) == pytest.approx(1.0)


def test_invalid_meal_slot_raises():
    client = FakeSupabaseClient(_sample_meals())
    with pytest.raises(ValueError, match="Invalid meal_slot"):
        fetch_filtered_meals("snack", {}, client=client)


def test_ranking_by_calorie_share_closeness():
    client = FakeSupabaseClient(_sample_meals())
    results = fetch_filtered_meals("breakfast", {"target_calories": 1800}, client=client)
    names = [m["name"] for m in results]
    assert names[0] == "Avocado & Poached Eggs"
    assert results[0]["target_meal_calories"] == 450.0
    assert results[0]["calorie_diff"] == 10.0


def test_hypertension_filters_sodium_and_prioritizes_potassium():
    client = FakeSupabaseClient(_sample_meals())
    results = fetch_filtered_meals(
        "breakfast",
        {"chronic_diseases": ["Hypertension"], "target_calories": 1400},
        client=client,
    )
    names = [m["name"] for m in results]
    assert "Nasi Lemak Bungkus Klasik" not in names
    assert all(m["sodium_mg"] < 500 and not m["has_processed_or_fried"] for m in results)
    assert results[-1]["name"] == "Bubur Ayam Kampung"


def test_heart_disease_excludes_keto():
    client = FakeSupabaseClient(_sample_meals())
    results = fetch_filtered_meals(
        "breakfast",
        {"diet_type": "Keto", "chronic_diseases": ["Heart Disease"]},
        client=client,
    )
    assert results == []


def test_diabetes_excludes_refined_starchy_and_prioritizes_complex_carbs():
    client = FakeSupabaseClient(_sample_meals())
    results = fetch_filtered_meals(
        "breakfast",
        {"chronic_diseases": ["Diabetes"], "target_calories": 1600},
        client=client,
    )
    names = [m["name"] for m in results]
    assert "Bubur Ayam Kampung" not in names
    assert "Nasi Lemak Bungkus Klasik" not in names
    assert names[0] in {"Greek Yogurt Parfait", "Scrambled Tofu & Spinach Quinoa Bowl"}


def test_senior_prefers_soft_easy_digest():
    client = FakeSupabaseClient(_sample_meals())
    results = fetch_filtered_meals(
        "lunch",
        {"age_group": "Senior", "target_calories": 1600},
        client=client,
    )
    assert results[0]["name"] == "Soft Tofu & Pumpkin Porridge"
    assert results[0]["is_soft_easy_digest"] is True


def test_alpha_gal_excludes_mammalian_and_flags_high_fat_dairy():
    client = FakeSupabaseClient(_sample_meals())
    lunch_results = fetch_filtered_meals(
        "lunch", {"allergies": ["Alpha-gal Syndrome"]}, client=client
    )
    assert all(not m["has_mammalian_meat_or_byproduct"] for m in lunch_results)
    assert "Beef Rendang with White Rice" not in [m["name"] for m in lunch_results]

    breakfast_results = fetch_filtered_meals(
        "breakfast", {"allergies": ["Alpha-gal Syndrome"]}, client=client
    )
    parfait = next(m for m in breakfast_results if m["name"] == "Greek Yogurt Parfait")
    assert parfait["cautions"]
    assert breakfast_results[-1]["name"] == "Greek Yogurt Parfait"


def test_new_foods_schema_metadata_and_junction_allergens():
    """Verify fetch_foods and fetch_filtered_meals work with canonical foods + food_allergens."""
    client = FakeSupabaseClient(_new_schema_tables())

    breakfast_foods = fetch_foods(meal_slot="breakfast", client=client)
    assert len(breakfast_foods) == 1
    bowl = breakfast_foods[0]
    assert bowl["food_name"] == "Banana Oat & Chia Bowl"
    assert bowl["halal_status"] == "Halal-Certified"
    assert bowl["description"] == "Rolled oats cooked with banana and cinnamon"
    assert bowl["diet_tags"] == ["Balanced", "Vegan", "Vegetarian"]
    assert "Nut Allergy" in bowl["allergens_present"]

    # Nut Allergy excludes Banana Oat & Chia Bowl
    assert fetch_filtered_meals("breakfast", {"allergies": ["Nut Allergy"]}, client=client) == []

    # Seafood Allergy excludes Salmon and selects Steamed Tempeh Bento
    lunch = fetch_filtered_meals(
        "lunch",
        {"allergies": ["Seafood Allergy"], "target_calories": 1600},
        client=client,
    )
    assert [m["food_name"] for m in lunch] == ["Steamed Tempeh & Brown Rice Bento"]


def test_substitutes_users_profiles_and_reference_queries():
    """Verify food_substitutes, users, profiles, medical_conditions, and allergies helpers."""
    client = FakeSupabaseClient(_new_schema_tables())

    subs = fetch_food_substitutes(original_food_id=7, client=client)
    assert len(subs) == 1
    assert subs[0]["alternative_food_id"] == 5

    assert fetch_user(1, client=client)["full_name"] == "Demo Learner"
    assert fetch_user_profile(1, client=client)["diet_type"] == "Balanced"
    updated = upsert_user_profile(1, {"current_weight_kg": 66.5}, client=client)
    assert updated["current_weight_kg"] == 66.5

    assert [c["condition_name"] for c in fetch_user_medical_conditions(1, client=client)] == [
        "Hypertension"
    ]
    assert [a["allergy_name"] for a in fetch_user_allergies(1, client=client)] == [
        "Nut Allergy"
    ]
    assert len(fetch_medical_conditions(client=client)) == 2
    assert len(fetch_allergies(client=client)) == 2


def test_meal_plans_items_completion_and_intake_logs():
    """Verify create_meal_plan, fetch_meal_plan, item completion, and intake logging."""
    client = FakeSupabaseClient(_new_schema_tables())

    created = create_meal_plan(
        user_id=1,
        plan_data={
            "plan_date": "2026-12-02",
            "daily_calorie_target": 1800,
            "carbohydrate_target_g": 225,
            "protein_target_g": 90,
            "fat_target_g": 60,
            "water_target_ml": 2500,
        },
        items=[
            {"food_id": 1, "meal_type": "Breakfast", "target_calories": 450},
            {"food_id": 5, "meal_type": "Lunch", "target_calories": 720},
        ],
        client=client,
    )
    assert created["meal_plan_id"] == 1
    assert len(created["items"]) == 2

    fetched = fetch_meal_plan(1, plan_date="2026-12-02", client=client)
    assert fetched is not None
    assert len(fetched["items"]) == 2

    item_id = fetched["items"][0]["meal_item_id"]
    completed = update_meal_plan_item_completion(
        item_id, is_completed=True, completed_at="2026-12-02T08:30:00Z", client=client
    )
    assert completed["is_completed"] is True
    assert completed["completed_at"] == "2026-12-02T08:30:00Z"

    intake = log_meal_intake(1, food_id=1, calories_consumed=410.0, client=client)
    assert intake["calories_consumed"] == 410.0


def test_tracking_logs_and_rule_evaluations():
    """Verify water/weight/step/exercise logs, rules, inference_runs, rule_evaluations."""
    client = FakeSupabaseClient(_new_schema_tables())

    log_water(1, 500, logged_at="2026-12-02T09:00:00Z", client=client)
    assert fetch_water_logs(1, client=client, log_date="2026-12-03") == []
    assert fetch_water_logs(1, log_date="2026-12-02", client=client)[0]["volume_ml"] == 500

    log_weight(1, 67.2, log_date="2026-12-02", client=client)
    assert fetch_weight_logs(1, client=client)[0]["weight_kg"] == 67.2

    log_steps(1, 9200, step_goal=8000, log_date="2026-12-02", client=client)
    assert fetch_step_logs(1, client=client)[0]["step_count"] == 9200

    log_exercise(1, "Brisk Walk", 30, calories_burned=150, exercise_date="2026-12-02", client=client)
    assert fetch_exercise_logs(1, client=client)[0]["exercise_name"] == "Brisk Walk"

    rules = fetch_rules(active_only=True, layer_number=1, client=client)
    assert len(rules) == 1 and rules[0]["rule_code"] == "R01"

    run = create_inference_run(
        user_id=1,
        access_granted=True,
        working_memory={"bmi": 25.0, "target_calories": 1678},
        evaluations=[{"rule_id": 1, "is_fired": True, "explanation": "Age >= 18"}],
        client=client,
    )
    assert run["inference_run_id"] == 1
    assert len(run["evaluations"]) == 1
    assert len(fetch_inference_runs(1, client=client)) == 1
    assert len(fetch_rule_evaluations(1, client=client)) == 1

    extra = log_rule_evaluations(
        1, [{"rule_id": 1, "is_fired": True, "explanation": "Extra trace"}], client=client
    )
    assert len(extra) == 1
    assert len(fetch_rule_evaluations(1, client=client)) == 2


def test_get_supabase_client_requires_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_KEY", "")
    with patch("app.db.supabase_client.load_dotenv"):
        with pytest.raises(ValueError, match="SUPABASE_URL and SUPABASE_KEY"):
            get_supabase_client()


def test_get_supabase_client_calls_create_client(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-anon-key")
    with (
        patch("app.db.supabase_client.load_dotenv"),
        patch("app.db.supabase_client.create_client") as mock_create,
    ):
        get_supabase_client()
        mock_create.assert_called_once_with(
            "https://example.supabase.co", "test-anon-key"
        )


def test_schema_and_seed_sql_contains_all_19_tables_and_reset_block():
    """Verify supabase/schema_and_seed.sql defines reset cleanup, all 19 tables, RLS, and seeds."""
    sql_path = Path(__file__).resolve().parents[1] / "supabase" / "schema_and_seed.sql"
    sql = sql_path.read_text(encoding="utf-8")

    assert "DROP TABLE IF EXISTS" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "GRANT USAGE ON SCHEMA public TO anon, authenticated" in sql

    expected_tables = (
        "users",
        "user_profiles",
        "medical_conditions",
        "user_medical_conditions",
        "allergies",
        "user_allergies",
        "foods",
        "food_allergens",
        "food_substitutes",
        "meal_plans",
        "meal_plan_items",
        "meal_intake_logs",
        "water_logs",
        "weight_logs",
        "step_logs",
        "exercise_logs",
        "rules",
        "inference_runs",
        "rule_evaluations",
    )
    for tbl in expected_tables:
        assert f"CREATE TABLE public.{tbl}" in sql
        assert f"DROP TABLE IF EXISTS public.{tbl} CASCADE;" in sql


def test_get_shared_supabase_client_reuses_singleton(monkeypatch):
    import app.db.supabase_client as sc

    monkeypatch.setenv("SUPABASE_URL", "https://shared-test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "shared-test-key")
    sc._SHARED_CLIENTS.clear()
    fake_client = SimpleNamespace(postgrest=object())

    with patch("app.db.supabase_client.create_client", return_value=fake_client) as mock_create:
        c1 = get_shared_supabase_client()
        c2 = get_shared_supabase_client()
        assert c1 is c2
        mock_create.assert_called_once_with(
            "https://shared-test.supabase.co", "shared-test-key"
        )
    sc._SHARED_CLIENTS.clear()


def test_meal_plan_history():
    client = FakeSupabaseClient(_new_schema_tables())
    create_meal_plan(
        user_id=1,
        plan_data={
            "plan_date": "2026-12-06",
            "daily_calorie_target": 1800,
            "carbohydrate_target_g": 225,
            "protein_target_g": 90,
            "fat_target_g": 60,
            "water_target_ml": 2500,
        },
        items=[{"food_id": 1, "meal_type": "Breakfast", "target_calories": 450}],
        client=client,
    )
    history = fetch_meal_plans_history(1, limit=7, client=client)
    assert len(history) == 1
    assert len(history[0]["items"]) == 1


def test_daily_steps_updates_latest_without_deleting_older_records():
    client = FakeSupabaseClient(_new_schema_tables())
    for day, count in [("2026-12-05", 300), ("2026-12-06", 100), ("2026-12-06", 150)]:
        client.table("step_logs").insert({"user_id": 1, "log_date": day, "step_count": count, "step_goal": 8000}).execute()
    client.table("step_logs").insert({"user_id": 2, "log_date": "2026-12-06", "step_count": 555, "step_goal": 8000}).execute()
    result = log_steps(1, 192, log_date="2026-12-06", client=client)
    assert result["step_count"] == 192
    assert [(r["log_date"], r["step_count"]) for r in fetch_step_logs(1, client=client)] == [("2026-12-06", 192), ("2026-12-05", 300)]
    assert len(client.table("step_logs").execute().data) == 4
    assert fetch_step_logs(2, client=client)[0]["step_count"] == 555
