"""Supabase database client and data access layer for NutriSync's 19-table schema."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dotenv import load_dotenv
from supabase import Client, create_client

# Rule 58: Meal calorie distribution (25% breakfast, 40% lunch, 35% dinner)
MEAL_CALORIE_SHARES: dict[str, float] = {
    "breakfast": 0.25,
    "lunch": 0.40,
    "dinner": 0.35,
}
VALID_MEAL_SLOTS = tuple(MEAL_CALORIE_SHARES.keys())

DEFAULT_DAILY_CALORIES = 2000.0
HYPERTENSION_DAILY_SODIUM_LIMIT_MG = 2000.0

_PROTEIN_KEYWORDS = (
    "chicken",
    "turkey",
    "egg",
    "tofu",
    "tempeh",
    "edamame",
    "lentil",
    "chickpea",
    "bean",
    "legume",
    "soy",
)


_SHARED_CLIENT_LOCK = threading.Lock()
_SHARED_CLIENTS: dict[tuple[str, str], Client] = {}
_ENV_LOADED = False

_REF_CACHE_LOCK = threading.Lock()
_REF_CACHE: dict[str, tuple[float, Any]] = {}
_REF_CACHE_TTL_SECONDS = 300.0

_LOGGER = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo

    _KL_TZ = ZoneInfo("Asia/Kuala_Lumpur")
except Exception:  # noqa: BLE001
    _KL_TZ = timezone(timedelta(hours=8))

_MEAL_PLAN_LOCKS_GUARD = threading.Lock()
_MEAL_PLAN_LOCKS: dict[tuple[int, str], threading.Lock] = {}


def _kl_today_iso() -> str:
    """Return the current calendar date (YYYY-MM-DD) in Asia/Kuala_Lumpur (UTC+8)."""
    return datetime.now(_KL_TZ).date().isoformat()


def _resolve_kl_date_iso(value: Any = None) -> str:
    """Resolve an optional date/datetime/string to YYYY-MM-DD, defaulting to MYT today."""
    if value is None or str(value).strip() == "":
        return _kl_today_iso()
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(_KL_TZ).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return date.fromisoformat(str(value).strip()[:10]).isoformat()


def _normalize_plan_date(value: Any) -> str:
    """Extract a normalized YYYY-MM-DD string from a stored plan_date value."""
    return str(value or "").strip()[:10]


def _is_active_plan_status(value: Any) -> bool:
    """Return True when plan_status represents an Active plan (case-insensitive)."""
    return str(value or "").strip().lower() == "active"


def _plan_sort_key(plan: dict[str, Any]) -> tuple[str, int]:
    """Deterministic sort key: newest plan_date, then highest meal_plan_id."""
    try:
        plan_id = int(plan.get("meal_plan_id") or 0)
    except (TypeError, ValueError):
        plan_id = 0
    return (_normalize_plan_date(plan.get("plan_date")), plan_id)


def _get_meal_plan_lock(user_id: int, target_date: str) -> threading.Lock:
    """Return a per-(user_id, plan_date) in-process lock to serialize plan writes."""
    lock_key = (int(user_id), target_date)
    with _MEAL_PLAN_LOCKS_GUARD:
        lock = _MEAL_PLAN_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _MEAL_PLAN_LOCKS[lock_key] = lock
        return lock


def _ensure_env_loaded() -> None:
    global _ENV_LOADED
    if not _ENV_LOADED:
        load_dotenv()
        _ENV_LOADED = True


def get_supabase_client() -> Client:
    """Create and return a Supabase client configured from environment variables."""
    load_dotenv()

    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_KEY") or "").strip()

    if not url or not key:
        raise ValueError(
            "SUPABASE_URL and SUPABASE_KEY must be set in the environment or .env file."
        )

    return create_client(url, key)


def get_shared_supabase_client() -> Client:
    """Return a thread-safe cached Supabase client reusing the HTTP/2 connection pool."""
    if not os.getenv("SUPABASE_URL") or not os.getenv("SUPABASE_KEY"):
        _ensure_env_loaded()

    url = (os.getenv("SUPABASE_URL") or "").strip()
    key = (os.getenv("SUPABASE_KEY") or "").strip()

    if not url or not key:
        raise ValueError(
            "SUPABASE_URL and SUPABASE_KEY must be set in the environment or .env file."
        )

    cache_key = (url, key)
    client = _SHARED_CLIENTS.get(cache_key)
    if client is not None:
        return client

    with _SHARED_CLIENT_LOCK:
        client = _SHARED_CLIENTS.get(cache_key)
        if client is None:
            client = create_client(url, key)
            # Initialize PostgREST session eagerly inside lock so concurrent threads share one pool.
            _ = client.postgrest
            _SHARED_CLIENTS[cache_key] = client
    return client


def _is_live_supabase_client(client: Any) -> bool:
    """Only cache reference catalogs for real Supabase Client instances (not test mocks)."""
    return isinstance(client, Client)


def invalidate_reference_cache(prefix: str | None = None) -> None:
    """Clear cached reference catalog entries (all or matching key prefix)."""
    with _REF_CACHE_LOCK:
        if prefix is None:
            _REF_CACHE.clear()
        else:
            for key in [k for k in _REF_CACHE if k.startswith(prefix)]:
                _REF_CACHE.pop(key, None)


def _ref_cache_get(key: str) -> Any | None:
    with _REF_CACHE_LOCK:
        entry = _REF_CACHE.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            _REF_CACHE.pop(key, None)
            return None
        return value


def _ref_cache_set(key: str, value: Any, ttl: float = _REF_CACHE_TTL_SECONDS) -> Any:
    with _REF_CACHE_LOCK:
        _REF_CACHE[key] = (time.monotonic() + ttl, value)
    return value


def _normalize_str_list(value: Any) -> list[str]:
    """Normalize a string or iterable of strings into a deduplicated list."""
    if not value:
        return []
    if isinstance(value, str):
        items = [value.strip()] if value.strip() else []
    else:
        items = [str(item).strip() for item in value if str(item).strip()]
    return list(dict.fromkeys(items))


def _resolve_target_meal_calories(
    meal_slot: str, constraints: dict[str, Any]
) -> float:
    """Determine the target calories for the requested meal slot (Rule 58)."""
    if constraints.get("target_meal_calories") is not None:
        return float(constraints["target_meal_calories"])

    daily_calories = constraints.get("target_calories")
    if daily_calories is None:
        daily_calories = DEFAULT_DAILY_CALORIES

    return float(daily_calories) * constraints.get("meal_shares", MEAL_CALORIE_SHARES)[meal_slot]


def _fetch_food_allergen_map(supabase: Client) -> dict[int, list[str]]:
    """Load food_id -> list[allergy_name] mapping from food_allergens and allergies."""
    use_cache = _is_live_supabase_client(supabase)
    if use_cache:
        cached = _ref_cache_get("food_allergen_map")
        if cached is not None:
            return cached

    try:
        allergies_rows = fetch_allergies(client=supabase)
        allergy_names = {
            row["allergy_id"]: row["allergy_name"]
            for row in allergies_rows
            if "allergy_id" in row and "allergy_name" in row
        }
        if not allergy_names:
            return {}

        links_resp = supabase.table("food_allergens").select("food_id,allergy_id").execute()
        mapping: dict[int, list[str]] = {}
        for link in links_resp.data or []:
            fid = link.get("food_id")
            aid = link.get("allergy_id")
            name = allergy_names.get(aid)
            if fid is not None and name:
                mapping.setdefault(fid, []).append(name)
        if use_cache:
            _ref_cache_set("food_allergen_map", mapping)
        return mapping
    except Exception:  # noqa: BLE001 - graceful fallback when mocks don't expose junction tables
        return {}


def _infer_allergens_from_food(row: dict[str, Any]) -> list[str]:
    """Infer obvious allergen flags from ingredient/food flags when junction links are absent."""
    inferred: list[str] = []
    ingredients_text = " ".join(str(i).lower() for i in (row.get("ingredients") or []))
    food_name_text = str(row.get("food_name") or row.get("name") or "").lower()
    combined = f"{food_name_text} {ingredients_text}"

    if any(k in combined for k in ("almond", "peanut", "walnut", "cashew", "pecan", "hazelnut")):
        inferred.append("Nut Allergy")
    if any(k in combined for k in ("chia", "flax", "sesame", "tahini", "sunflower seed", "pumpkin seed")):
        if "sesame-free" not in combined:
            inferred.append("Seed Allergy")
    if (
        row.get("has_seafood_sauce_or_paste", False)
        or any(k in combined for k in ("salmon", "fish", "cod", "shrimp", "prawn", "tuna", "mackerel"))
    ):
        inferred.append("Seafood Allergy")
    if row.get("has_pepper_or_sambal", False):
        inferred.append("Pepper Allergy")
    if any(k in combined for k in ("wheat", "sourdough", "barley", "rye", "rolled oats", "couscous", "pita")):
        inferred.append("Gluten Allergy")
    if any(k in combined for k in ("cow milk", "cow's milk", "yogurt", "cream cheese", "halloumi", "butter", "whey")):
        inferred.append("Lactose Intolerance")
    if row.get("has_mammalian_meat_or_byproduct", False) or row.get("has_high_fat_dairy_caution", False):
        inferred.append("Alpha-gal Syndrome")

    return inferred


_PROFILE_NUTRIENTS = ("sodium_mg", "potassium_mg", "fibre_g")
_TRACKED_FIELDS = (*_PROFILE_NUTRIENTS, "saturated_fat_g")


def nutrient_priority_fields(constraints):
    """Use only the user's active nutrition constraints."""
    diseases = set(constraints.get("chronic_diseases") or [])
    if not diseases:
        return []
    fields = []
    if "Hypertension" in diseases:
        fields.extend(("sodium_mg", "potassium_mg"))
    if "Diabetes" in diseases or constraints.get("prefer_fibre"):
        fields.append("fibre_g")
    if "Heart Disease" in diseases:
        fields.append("saturated_fat_g")
    return fields


def nutrient_rank(food, constraints):
    """Rank known profile-specific values first, then completeness of the three chips."""
    fields = nutrient_priority_fields(constraints)
    if not fields:
        return (0, 0)
    missing = set(food.get("missing_nutrients") or ())
    missing.update(k for k in _TRACKED_FIELDS if food.get(k) is None)
    if food.get("nutrients_unverified"):
        missing.update(_TRACKED_FIELDS)
    return (sum(k in missing for k in fields), sum(k in missing for k in _PROFILE_NUTRIENTS))


def _normalize_food_row(
    row: dict[str, Any], allergen_map: dict[int, list[str]] | None = None
) -> dict[str, Any]:
    """Normalize a ``foods`` row while retaining both canonical and engine-compatible keys."""
    item = dict(row)
    food_id = item.get("food_id", item.get("id"))
    food_name = item.get("food_name", item.get("name", ""))
    slot_raw = str(item.get("meal_slot", "")).strip()
    slot_lower = slot_raw.lower()

    calories = float(item.get("calories_kcal", item.get("calories", 0)) or 0)
    carbs = float(item.get("carbohydrates_g", item.get("carbs_g", 0)) or 0)
    protein = float(item.get("protein_g", 0) or 0)
    fat = float(item.get("fat_g", 0) or 0)
    fibre = float(item.get("fibre_g", 0) or 0)
    sodium = float(item.get("sodium_mg", 0) or 0)
    potassium = float(item.get("potassium_mg", 0) or 0)
    sat_fat = float(item.get("saturated_fat_g", 0) or 0)
    # The imported rows with four simultaneous zeros have no verified values.
    item["nutrients_unverified"] = not any((sodium, potassium, fibre, sat_fat))
    item["missing_nutrients"] = [
        k for k in _TRACKED_FIELDS if item["nutrients_unverified"]
        or item.get(k) in (None, "") or k in (item.get("missing_nutrients") or ())
    ]
    diet_tags = list(item.get("diet_tags") or item.get("diet_types") or [])

    explicit_allergens = list(item.get("allergens_present") or [])
    mapped_allergens = (allergen_map or {}).get(food_id, []) if food_id is not None else []
    if explicit_allergens or mapped_allergens:
        allergens = list(dict.fromkeys([*explicit_allergens, *mapped_allergens]))
    else:
        allergens = _infer_allergens_from_food(item)

    ingredients_text = " ".join(str(i).lower() for i in (item.get("ingredients") or []))
    name_cat_text = f"{str(food_name).lower()} {str(item.get('food_category', '')).lower()}"
    has_legume_poultry_egg = item.get("is_legume_tofu_tempeh_poultry_egg")
    if has_legume_poultry_egg is None:
        has_legume_poultry_egg = any(
            kw in f"{name_cat_text} {ingredients_text}" for kw in _PROTEIN_KEYWORDS
        )

    is_high_fibre_complex = item.get("is_high_fibre_complex_carb")
    if is_high_fibre_complex is None:
        is_high_fibre_complex = fibre >= 6.0

    is_high_fibre_low_cal = item.get("is_high_fibre_low_cal")
    if is_high_fibre_low_cal is None:
        is_high_fibre_low_cal = fibre >= 7.0 and calories <= 650.0

    is_potassium_rich = item.get("is_potassium_rich")
    if is_potassium_rich is None:
        is_potassium_rich = potassium >= 500.0

    is_low_sat_fat = item.get("is_low_sat_fat")
    if is_low_sat_fat is None:
        is_low_sat_fat = sat_fat <= 5.0

    prep_notes = item.get("preparation_notes")
    if not prep_notes and item.get("cooking_method"):
        prep_notes = (
            f"{item.get('cooking_method')} (~{item.get('preparation_minutes', 15)} min)"
        )

    item.update(
        {
            "food_id": food_id,
            "id": food_id,
            "food_name": food_name,
            "name": food_name,
            "description": item.get("description", ""),
            "meal_slot": slot_lower,
            "meal_slot_label": slot_raw or slot_lower.capitalize(),
            "diet_tags": diet_tags,
            "diet_types": diet_tags,
            "halal_status": item.get("halal_status", "Halal-Certified"),
            "calories_kcal": calories,
            "calories": calories,
            "carbohydrates_g": carbs,
            "carbs_g": carbs,
            "protein_g": protein,
            "fat_g": fat,
            "fibre_g": fibre,
            "sodium_mg": sodium,
            "potassium_mg": potassium,
            "saturated_fat_g": sat_fat,
            "allergens_present": allergens,
            "is_high_fibre_complex_carb": bool(is_high_fibre_complex),
            "is_high_fibre_low_cal": bool(is_high_fibre_low_cal),
            "is_potassium_rich": bool(is_potassium_rich),
            "is_low_sat_fat": bool(is_low_sat_fat),
            "is_soft_easy_digest": bool(item.get("is_soft_easy_digest", False)),
            "is_legume_tofu_tempeh_poultry_egg": bool(has_legume_poultry_egg),
            "has_mammalian_meat_or_byproduct": bool(
                item.get("has_mammalian_meat_or_byproduct", False)
            ),
            "has_high_fat_dairy_caution": bool(
                item.get("has_high_fat_dairy_caution", False)
            ),
            "has_grain_or_starchy_or_sugar": bool(
                item.get("has_grain_or_starchy_or_sugar", False)
            ),
            "has_processed_or_fried": bool(item.get("has_processed_or_fried", False)),
            "has_seafood_sauce_or_paste": bool(
                item.get("has_seafood_sauce_or_paste", False)
            ),
            "has_pepper_or_sambal": bool(item.get("has_pepper_or_sambal", False)),
            "substitution_notes": item.get("substitution_notes", ""),
            "preparation_notes": prep_notes or "",
        }
    )
    return item


def _is_meal_compatible(
    meal: dict[str, Any], constraints: dict[str, Any], meal_slot: str
) -> bool:
    """Check whether a normalized food satisfies all hard dietary, allergy, and disease rules."""
    if meal.get("is_active") is False:
        return False
    if str(meal.get("meal_slot", "")).lower() != meal_slot:
        return False

    diet_type = (constraints.get("diet_type") or "").strip()
    chronic_diseases = set(_normalize_str_list(constraints.get("chronic_diseases")))
    allergies = set(_normalize_str_list(constraints.get("allergies")))
    meal_diets = set(meal.get("diet_tags") or meal.get("diet_types") or [])
    meal_allergens = set(meal.get("allergens_present") or [])

    # Rule 41: Heart Disease excludes Keto
    if "Heart Disease" in chronic_diseases and diet_type == "Keto":
        return False

    # Layer 6: Diet Type filtering (Rules 33–38)
    if diet_type:
        if diet_type not in meal_diets:
            return False
        if diet_type == "Keto" and meal.get("has_grain_or_starchy_or_sugar", False):
            return False
        if diet_type == "Vegan":
            if (
                meal.get("has_mammalian_meat_or_byproduct", False)
                or meal.get("has_seafood_sauce_or_paste", False)
                or "Seafood Allergy" in meal_allergens
                or "Lactose Intolerance" in meal_allergens
            ):
                return False
        if diet_type == "Vegetarian":
            if (
                meal.get("has_mammalian_meat_or_byproduct", False)
                or meal.get("has_seafood_sauce_or_paste", False)
                or "Seafood Allergy" in meal_allergens
            ):
                return False

    # Layer 8: Allergy exclusions (Rules 44–50)
    if allergies & meal_allergens:
        return False
    if "Seafood Allergy" in allergies and meal.get("has_seafood_sauce_or_paste", False):
        return False
    if "Pepper Allergy" in allergies and meal.get("has_pepper_or_sambal", False):
        return False
    if "Alpha-gal Syndrome" in allergies and meal.get(
        "has_mammalian_meat_or_byproduct", False
    ):
        return False

    # Rule 55: High Protein + Alpha-gal Syndrome -> poultry, eggs, and plant protein only
    if constraints.get("require_poultry_egg_plant_only", False):
        if (
            meal.get("has_mammalian_meat_or_byproduct", False)
            or meal.get("has_seafood_sauce_or_paste", False)
            or "Seafood Allergy" in meal_allergens
            or not meal.get("is_legume_tofu_tempeh_poultry_egg", False)
        ):
            return False

     # Allow unverified dishes as a fallback with a caution banner;
    # still enforce nutrient limits whenever verified values exist.
    missing = meal.get("missing_nutrients", ())
    is_unverified = bool(meal.get("nutrients_unverified"))

    # Layer 7: Chronic Disease restrictions (Rules 39–43)
    share = constraints.get("meal_shares", MEAL_CALORIE_SHARES)[meal_slot]

    if "Hypertension" in chronic_diseases:
        if meal.get("has_processed_or_fried", False):
            return False
        if not is_unverified and "sodium_mg" not in missing and meal.get("sodium_mg") is not None:
            daily_sodium_limit = float(
                constraints.get("daily_sodium_limit_mg", HYPERTENSION_DAILY_SODIUM_LIMIT_MG)
            )
            meal_sodium_limit = float(
                constraints.get("max_meal_sodium_mg", daily_sodium_limit * share)
            )
            if float(meal.get("sodium_mg", 0)) >= meal_sodium_limit:
                return False

    if "Diabetes" in chronic_diseases:
        if (
            not is_unverified
            and meal.get("has_grain_or_starchy_or_sugar", False)
            and not meal.get("is_high_fibre_complex_carb", False)
        ):
            return False

    if "Heart Disease" in chronic_diseases:
        if meal.get("has_processed_or_fried", False):
            return False
        if (
            not is_unverified
            and "saturated_fat_g" not in missing
            and meal.get("saturated_fat_g") is not None
            and not meal.get("is_low_sat_fat", False)
        ):
            return False

    calories = float(meal.get("calories", 0))
    protein_g = float(meal.get("protein_g", 0))
    carbs_g = float(meal.get("carbs_g", 0))
    fat_g = float(meal.get("fat_g", 0))

    if (
        constraints.get("max_meal_calories") is not None
        and calories > float(constraints["max_meal_calories"])
    ):
        return False
    if (
        constraints.get("min_meal_calories") is not None
        and calories < float(constraints["min_meal_calories"])
    ):
        return False
    if (
        constraints.get("max_meal_carbs_g") is not None
        and carbs_g > float(constraints["max_meal_carbs_g"])
    ):
        return False
    if (
        constraints.get("max_meal_fat_g") is not None
        and fat_g > float(constraints["max_meal_fat_g"])
    ):
        return False
    if (
        constraints.get("min_meal_protein_g") is not None
        and protein_g < float(constraints["min_meal_protein_g"])
    ):
        return False

    return True


def _build_meal_cautions(
    meal: dict[str, Any], constraints: dict[str, Any]
) -> list[str]:
    """Build caution messages for a compatible meal (e.g. Rule 50 high-fat dairy)."""
    cautions: list[str] = []
    allergies = set(_normalize_str_list(constraints.get("allergies")))
    if "Alpha-gal Syndrome" in allergies and meal.get(
        "has_high_fat_dairy_caution", False
    ):
        cautions.append(
            "Caution: Contains high-fat dairy, which may trigger symptoms in Alpha-gal Syndrome."
        )
    required = nutrient_priority_fields(constraints)
    missing = [k for k in required if k in meal.get("missing_nutrients", [])]
    if missing:
        labels = {"sodium_mg":"sodium", "potassium_mg":"potassium",
                  "fibre_g":"fibre", "saturated_fat_g":"saturated fat"}
        cautions.append("No recorded value for " + ", ".join(labels[k] for k in missing) + "-please double-check with a healthcare professional.")
    return cautions


def _meal_rank_key(
    meal: dict[str, Any], constraints: dict[str, Any], target_meal_calories: float
) -> tuple[int, float, float, str]:
    """Compute sort key prioritizing active rule preferences and calorie closeness."""
    diet_type = (constraints.get("diet_type") or "").strip()
    chronic_diseases = set(_normalize_str_list(constraints.get("chronic_diseases")))
    allergies = set(_normalize_str_list(constraints.get("allergies")))
    age_group = (constraints.get("age_group") or "").strip()
    bmi_category = (constraints.get("bmi_category") or "").strip()

    priority_misses = 0

    if "Hypertension" in chronic_diseases and not meal.get("is_potassium_rich", False):
        priority_misses += 1

    if "Diabetes" in chronic_diseases and not meal.get(
        "is_high_fibre_complex_carb", False
    ):
        priority_misses += 1

    if constraints.get("prefer_fibre", "Obesity" in chronic_diseases or bmi_category == "Obesity") and not meal.get("is_high_fibre_low_cal", False):
        priority_misses += 1

    if constraints.get("prefer_soft", age_group == "Senior") and not meal.get("is_soft_easy_digest", False):
        priority_misses += 1

    needs_legume_poultry_egg = (
        diet_type in {"High Protein", "Mediterranean"}
        or (diet_type == "Vegan" and bool(allergies & {"Nut Allergy", "Seed Allergy"}))
        or (diet_type == "Vegetarian" and "Lactose Intolerance" in allergies)
        or (diet_type == "High Protein" and "Alpha-gal Syndrome" in allergies)
    )
    if constraints.get("prefer_legumes", needs_legume_poultry_egg) and not meal.get(
        "is_legume_tofu_tempeh_poultry_egg", False
    ):
        priority_misses += 1

    if "Alpha-gal Syndrome" in allergies and meal.get(
        "has_high_fat_dairy_caution", False
    ):
        priority_misses += 1

    calorie_diff = abs(float(meal.get("calories", 0)) - target_meal_calories)
    sodium_mg = float(meal.get("sodium_mg", 0))
    name = str(meal.get("name", ""))

    return (priority_misses, calorie_diff, sodium_mg, name)


# ----------------------------------------------------------------------------
# Foods & Substitutes Queries
# ----------------------------------------------------------------------------


def _get_all_normalized_foods(supabase: Client) -> list[dict[str, Any]]:
    """Return all normalized foods, cached across requests for live Supabase clients."""
    use_cache = _is_live_supabase_client(supabase)
    if use_cache:
        cached = _ref_cache_get("foods_all")
        if cached is not None:
            return cached

    rows = list(supabase.table("foods").select("*").execute().data or [])
    allergen_map = _fetch_food_allergen_map(supabase)
    normalized = [_normalize_food_row(row, allergen_map) for row in rows]
    if use_cache:
        _ref_cache_set("foods_all", normalized)
    return normalized


def fetch_foods(
    meal_slot: str | None = None,
    active_only: bool = True,
    client: Client | None = None,
) -> list[dict[str, Any]]:
    """Fetch foods from ``public.foods`` with allergens and normalized fields."""
    supabase = client if client is not None else get_shared_supabase_client()
    normalized_slot: str | None = None
    if meal_slot is not None:
        normalized_slot = meal_slot.strip().lower()
        if normalized_slot not in VALID_MEAL_SLOTS:
            raise ValueError(
                f"Invalid meal_slot {meal_slot!r}. Must be one of {VALID_MEAL_SLOTS}."
            )

    if _is_live_supabase_client(supabase):
        foods = _get_all_normalized_foods(supabase)
        return [
            dict(f)
            for f in foods
            if (not active_only or f.get("is_active") is not False)
            and (normalized_slot is None or f.get("meal_slot") == normalized_slot)
        ]

    query = supabase.table("foods").select("*")
    if active_only:
        query = query.eq("is_active", True)
    if normalized_slot is not None:
        query = query.eq("meal_slot", normalized_slot.capitalize())

    rows = list(query.execute().data or [])
    allergen_map = _fetch_food_allergen_map(supabase)
    return [_normalize_food_row(row, allergen_map) for row in rows]


def fetch_filtered_meals(
    meal_slot: str,
    active_constraints: dict[str, Any] | None = None,
    client: Client | None = None,
) -> list[dict[str, Any]]:
    """Query Supabase ``foods`` matching slot and constraints, ranked by calorie share."""
    normalized_slot = (meal_slot or "").strip().lower()
    if normalized_slot not in VALID_MEAL_SLOTS:
        raise ValueError(
            f"Invalid meal_slot {meal_slot!r}. Must be one of {VALID_MEAL_SLOTS}."
        )

    constraints = active_constraints or {}
    diet_type = (constraints.get("diet_type") or "").strip()
    chronic_diseases = set(_normalize_str_list(constraints.get("chronic_diseases")))

    # Rule 41: Short-circuit if Heart Disease + Keto is requested
    if "Heart Disease" in chronic_diseases and diet_type == "Keto":
        return []

    supabase = client if client is not None else get_shared_supabase_client()
    if _is_live_supabase_client(supabase):
        normalized_rows = _get_all_normalized_foods(supabase)
    else:
        query = supabase.table("foods").select("*").eq("is_active", True)
        if diet_type:
            query = query.contains("diet_tags", [diet_type])

        response = query.execute()
        rows: list[dict[str, Any]] = list(response.data or [])
        allergen_map = _fetch_food_allergen_map(supabase)
        normalized_rows = [_normalize_food_row(row, allergen_map) for row in rows]

    compatible = [
        meal
        for meal in normalized_rows
        if _is_meal_compatible(meal, constraints, normalized_slot)
    ]

    target_meal_calories = _resolve_target_meal_calories(normalized_slot, constraints)
    compatible.sort(
        key=lambda meal: _meal_rank_key(meal, constraints, target_meal_calories)
    )

    enriched: list[dict[str, Any]] = []
    for meal in compatible:
        item = dict(meal)
        item["target_meal_calories"] = round(target_meal_calories, 2)
        item["calorie_diff"] = round(
            abs(float(item.get("calories", 0)) - target_meal_calories), 2
        )
        item["cautions"] = _build_meal_cautions(item, constraints)
        enriched.append(item)

    return enriched


def fetch_food_substitutes(
    original_food_id: int | None = None,
    client: Client | None = None,
) -> list[dict[str, Any]]:
    """Fetch food substitute recommendations from ``public.food_substitutes``."""
    supabase = client if client is not None else get_shared_supabase_client()
    if _is_live_supabase_client(supabase):
        cached = _ref_cache_get("food_substitutes")
        if cached is None:
            cached = list(supabase.table("food_substitutes").select("*").execute().data or [])
            _ref_cache_set("food_substitutes", cached)
        if original_food_id is not None:
            return [dict(s) for s in cached if s.get("original_food_id") == original_food_id]
        return [dict(s) for s in cached]

    query = supabase.table("food_substitutes").select("*")
    if original_food_id is not None:
        query = query.eq("original_food_id", original_food_id)
    return list(query.execute().data or [])


# ----------------------------------------------------------------------------
# Users, Profiles, Medical Conditions & Allergies
# ----------------------------------------------------------------------------


def fetch_user(user_id: int, client: Client | None = None) -> dict[str, Any] | None:
    """Fetch a non-deleted user record by ``user_id``."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("users")
        .select("*")
        .eq("user_id", user_id)
        .eq("is_deleted", False)
        .limit(1)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


def fetch_user_by_email(
    email: str, client: Client | None = None
) -> dict[str, Any] | None:
    """Fetch a non-deleted user record by email address."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("users")
        .select("*")
        .eq("email", email.strip().lower())
        .eq("is_deleted", False)
        .limit(1)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None

def update_user_password_hash(
    user_id: int, password_hash: str, client: Client | None = None
) -> dict[str, Any] | None:
    """Update ``public.users.password_hash`` without altering any other user data."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("users")
        .update({"password_hash": password_hash})
        .eq("user_id", user_id)
        .eq("is_deleted", False)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None

def create_user(
    full_name: str,
    email: str,
    password_hash: str,
    client: Client | None = None,
) -> dict[str, Any]:
    """Create a new user row in ``public.users``."""
    supabase = client if client is not None else get_shared_supabase_client()
    payload = {
        "full_name": full_name.strip(),
        "email": email.strip().lower(),
        "password_hash": password_hash,
        "is_deleted": False,
    }
    rows = supabase.table("users").insert(payload).execute().data or []
    return rows[0] if rows else payload


def fetch_user_profile(
    user_id: int, client: Client | None = None
) -> dict[str, Any] | None:
    """Fetch a user's profile from ``public.user_profiles``."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("user_profiles")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


REQUIRED_PROFILE_FIELDS = (
    "age",
    "gender",
    "height_cm",
    "starting_weight_kg",
    "current_weight_kg",
    "activity_level",
    "diet_type",
)


def upsert_user_profile(
    user_id: int, profile_data: dict[str, Any], client: Client | None = None
) -> dict[str, Any]:
    """Insert or update a user's profile in ``public.user_profiles``."""
    supabase = client if client is not None else get_shared_supabase_client()
    clean_data = {k: v for k, v in profile_data.items() if v is not None}
    updated_at = datetime.now(timezone.utc).isoformat()

    existing_rows = (
        supabase.table("user_profiles")
        .select("*")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
        .data
        or []
    )

    if existing_rows:
        update_payload = {**clean_data, "updated_at": updated_at}
        rows = (
            supabase.table("user_profiles")
            .update(update_payload)
            .eq("user_id", user_id)
            .execute()
            .data
            or []
        )
        return rows[0] if rows else {**existing_rows[0], **update_payload}

    missing = [field for field in REQUIRED_PROFILE_FIELDS if field not in clean_data]
    if missing:
        raise ValueError(
            f"Missing required profile fields for user_id={user_id}: {', '.join(missing)}"
        )

    insert_payload = {
        **clean_data,
        "user_id": user_id,
        "updated_at": updated_at,
    }
    rows = (
        supabase.table("user_profiles")
        .upsert(insert_payload, on_conflict="user_id")
        .execute()
        .data
        or []
    )
    return rows[0] if rows else insert_payload


def fetch_medical_conditions(client: Client | None = None) -> list[dict[str, Any]]:
    """Fetch all reference medical conditions."""
    supabase = client if client is not None else get_shared_supabase_client()
    if _is_live_supabase_client(supabase):
        cached = _ref_cache_get("medical_conditions")
        if cached is not None:
            return [dict(c) for c in cached]
        rows = list(supabase.table("medical_conditions").select("*").execute().data or [])
        _ref_cache_set("medical_conditions", rows)
        return [dict(c) for c in rows]
    return list(supabase.table("medical_conditions").select("*").execute().data or [])


def fetch_allergies(client: Client | None = None) -> list[dict[str, Any]]:
    """Fetch all reference allergies and restriction types."""
    supabase = client if client is not None else get_shared_supabase_client()
    if _is_live_supabase_client(supabase):
        cached = _ref_cache_get("allergies")
        if cached is not None:
            return [dict(a) for a in cached]
        rows = list(supabase.table("allergies").select("*").execute().data or [])
        _ref_cache_set("allergies", rows)
        return [dict(a) for a in rows]
    return list(supabase.table("allergies").select("*").execute().data or [])


def fetch_user_medical_conditions(
    user_id: int, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch medical conditions linked to a user."""
    supabase = client if client is not None else get_shared_supabase_client()
    links = (
        supabase.table("user_medical_conditions")
        .select("condition_id")
        .eq("user_id", user_id)
        .execute()
        .data
        or []
    )
    condition_ids = {row["condition_id"] for row in links if "condition_id" in row}
    if not condition_ids:
        return []
    return [
        cond
        for cond in fetch_medical_conditions(client=supabase)
        if cond.get("condition_id") in condition_ids
    ]


def fetch_user_allergies(
    user_id: int, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch allergies linked to a user."""
    supabase = client if client is not None else get_shared_supabase_client()
    links = (
        supabase.table("user_allergies")
        .select("allergy_id")
        .eq("user_id", user_id)
        .execute()
        .data
        or []
    )
    allergy_ids = {row["allergy_id"] for row in links if "allergy_id" in row}
    if not allergy_ids:
        return []
    return [
        allergy
        for allergy in fetch_allergies(client=supabase)
        if allergy.get("allergy_id") in allergy_ids
    ]


def sync_user_medical_conditions(
    user_id: int, condition_names: list[str], client: Client | None = None
) -> list[dict[str, Any]]:
    """Replace a user's ``user_medical_conditions`` links."""
    supabase = client if client is not None else get_shared_supabase_client()
    supabase.table("user_medical_conditions").delete().eq("user_id", user_id).execute()
    cleaned = [c for c in condition_names if c and c != "None"]
    if not cleaned:
        return []
    ref_map = {
        c["condition_name"]: c["condition_id"]
        for c in fetch_medical_conditions(client=supabase)
    }
    payloads = [
        {"user_id": user_id, "condition_id": ref_map[name]}
        for name in cleaned
        if name in ref_map
    ]
    if not payloads:
        return []
    return list(
        supabase.table("user_medical_conditions").insert(payloads).execute().data or []
    )


def sync_user_allergies(
    user_id: int, allergy_names: list[str], client: Client | None = None
) -> list[dict[str, Any]]:
    """Replace a user's ``user_allergies`` links."""
    supabase = client if client is not None else get_shared_supabase_client()
    supabase.table("user_allergies").delete().eq("user_id", user_id).execute()
    cleaned = [a for a in allergy_names if a and a != "None"]
    if not cleaned:
        return []
    ref_map = {
        a["allergy_name"]: a["allergy_id"] for a in fetch_allergies(client=supabase)
    }
    payloads = [
        {"user_id": user_id, "allergy_id": ref_map[name]}
        for name in cleaned
        if name in ref_map
    ]
    if not payloads:
        return []
    return list(supabase.table("user_allergies").insert(payloads).execute().data or [])


# ----------------------------------------------------------------------------
# Meal Plans, Items & Intake Logs
# ----------------------------------------------------------------------------


def create_meal_plan(
    user_id: int,
    plan_data: dict[str, Any],
    items: list[dict[str, Any]] | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Create a ``meal_plans`` header row and optional ``meal_plan_items`` rows."""
    supabase = client if client is not None else get_shared_supabase_client()
    target_date = _resolve_kl_date_iso(plan_data.get("plan_date"))
    raw_status = plan_data.get("plan_status")
    if raw_status is None or str(raw_status).strip() == "":
        plan_status = "Active"
    elif _is_active_plan_status(raw_status):
        plan_status = "Active"
    else:
        plan_status = str(raw_status).strip()
    is_active = _is_active_plan_status(plan_status)

    # Validate header and item payloads before modifying any existing plan row.
    plan_payload = {
        "user_id": user_id,
        "plan_date": target_date,
        "daily_calorie_target": float(plan_data["daily_calorie_target"]),
        "carbohydrate_target_g": float(plan_data["carbohydrate_target_g"]),
        "protein_target_g": float(plan_data["protein_target_g"]),
        "fat_target_g": float(plan_data["fat_target_g"]),
        "water_target_ml": int(plan_data["water_target_ml"]),
        "plan_status": plan_status,
    }
    prepared_items = [
        {
            "food_id": item.get("food_id"),
            "meal_type": str(item["meal_type"]).capitalize(),
            "target_calories": float(item["target_calories"]),
            "portion_multiplier": float(item.get("portion_multiplier", 1.0)),
            "is_completed": bool(item.get("is_completed", False)),
            "completed_at": item.get("completed_at"),
            "fallback_message": item.get("fallback_message"),
        }
        for item in (items or [])
    ]

    with _get_meal_plan_lock(user_id, target_date):
        # Insert the replacement plan and its items before superseding prior Active
        # plans so a failed insert cannot leave the user without an Active plan.
        plan_rows = supabase.table("meal_plans").insert(plan_payload).execute().data or []
        if not plan_rows or plan_rows[0].get("meal_plan_id") is None:
            raise RuntimeError(
                "Meal plan insert returned no meal_plan_id; existing Active plan left unchanged."
            )
        created_plan = dict(plan_rows[0])
        new_plan_id = created_plan["meal_plan_id"]

        created_items: list[dict[str, Any]] = []
        if prepared_items:
            item_payloads = [
                {"meal_plan_id": new_plan_id, **item} for item in prepared_items
            ]
            try:
                created_items = list(
                    supabase.table("meal_plan_items").insert(item_payloads).execute().data
                    or []
                )
                if not created_items:
                    raise RuntimeError(
                        "Meal plan items insert returned no rows; aborting plan replacement."
                    )
            except Exception:
                # Preserve history (no DELETE): retire the incomplete new header
                # so the prior Active plan remains intact.
                try:
                    (
                        supabase.table("meal_plans")
                        .update({"plan_status": "Superseded"})
                        .eq("meal_plan_id", new_plan_id)
                        .eq("user_id", user_id)
                        .eq("plan_date", target_date)
                        .execute()
                    )
                except Exception as cleanup_exc:  # noqa: BLE001
                    _LOGGER.warning(
                        "Failed to mark incomplete meal_plan_id=%s as Superseded: %s",
                        new_plan_id,
                        type(cleanup_exc).__name__,
                    )
                raise

        if is_active:
            def _supersede_prior_active() -> None:
                same_day_rows = list(
                    supabase.table("meal_plans")
                    .select("meal_plan_id,plan_date,plan_status")
                    .eq("user_id", user_id)
                    .eq("plan_date", target_date)
                    .execute()
                    .data
                    or []
                )
                prior_ids = [
                    row["meal_plan_id"]
                    for row in same_day_rows
                    if row.get("meal_plan_id") is not None
                    and str(row["meal_plan_id"]) != str(new_plan_id)
                    and _normalize_plan_date(row.get("plan_date")) == target_date
                    and _is_active_plan_status(row.get("plan_status"))
                ]
                if not prior_ids:
                    return
                update_query = (
                    supabase.table("meal_plans")
                    .update({"plan_status": "Superseded"})
                    .eq("user_id", user_id)
                    .eq("plan_date", target_date)
                )
                if hasattr(update_query, "in_"):
                    update_query.in_("meal_plan_id", prior_ids).execute()
                else:
                    for old_id in prior_ids:
                        (
                            supabase.table("meal_plans")
                            .update({"plan_status": "Superseded"})
                            .eq("meal_plan_id", old_id)
                            .eq("user_id", user_id)
                            .eq("plan_date", target_date)
                            .execute()
                        )

            # Retry once on transient error; keep the committed valid new plan rather
            # than raising an error that could trigger callers to insert another duplicate.
            last_exc: Exception | None = None
            for _ in range(2):
                try:
                    _supersede_prior_active()
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if last_exc is not None:
                _LOGGER.warning(
                    "New meal_plan_id=%s saved for user_id=%s date=%s, "
                    "but superseding prior Active plan(s) failed: %s",
                    new_plan_id,
                    user_id,
                    target_date,
                    type(last_exc).__name__,
                )

    created_plan["items"] = created_items
    return created_plan


def fetch_meal_plan(
    user_id: int,
    plan_date: str | None = None,
    client: Client | None = None,
) -> dict[str, Any] | None:
    """Fetch a user's Active meal plan for ``plan_date`` (default: MYT today) with items."""
    supabase = client if client is not None else get_shared_supabase_client()
    target_date = _resolve_kl_date_iso(plan_date)

    rows = list(
        supabase.table("meal_plans")
        .select("*")
        .eq("user_id", user_id)
        .eq("plan_date", target_date)
        .eq("plan_status", "Active")
        .order("meal_plan_id", desc=True)
        .limit(10)
        .execute()
        .data
        or []
    )
    active_rows = [
        r
        for r in rows
        if _normalize_plan_date(r.get("plan_date")) == target_date
        and _is_active_plan_status(r.get("plan_status"))
    ]

    if not active_rows:
        # Case-insensitive fallback if a legacy/manual row uses another casing for "Active".
        # Never returns Superseded or other non-Active rows.
        fallback_rows = list(
            supabase.table("meal_plans")
            .select("*")
            .eq("user_id", user_id)
            .eq("plan_date", target_date)
            .order("meal_plan_id", desc=True)
            .limit(100)
            .execute()
            .data
            or []
        )
        active_rows = [
            r
            for r in fallback_rows
            if _normalize_plan_date(r.get("plan_date")) == target_date
            and _is_active_plan_status(r.get("plan_status"))
        ]

    if not active_rows:
        return None

    active_rows.sort(key=_plan_sort_key, reverse=True)
    plan = dict(active_rows[0])
    plan_id = plan.get("meal_plan_id")
    if plan_id is not None:
        items = (
            supabase.table("meal_plan_items")
            .select("*")
            .eq("meal_plan_id", plan_id)
            .execute()
            .data
            or []
        )
        plan["items"] = list(items)
    else:
        plan["items"] = []
    return plan


def update_meal_plan_item_completion(
    meal_item_id: int,
    is_completed: bool = True,
    completed_at: str | None = None,
    client: Client | None = None,
) -> dict[str, Any] | None:
    """Toggle ``is_completed`` and ``completed_at`` on a ``meal_plan_items`` row."""
    supabase = client if client is not None else get_shared_supabase_client()
    resolved_completed_at = (
        completed_at
        if completed_at is not None
        else (datetime.now(timezone.utc).isoformat() if is_completed else None)
    )
    rows = (
        supabase.table("meal_plan_items")
        .update({"is_completed": is_completed, "completed_at": resolved_completed_at})
        .eq("meal_item_id", meal_item_id)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


def update_meal_plan_item_food(
    meal_item_id: int,
    food_id: int,
    client: Client | None = None,
) -> dict[str, Any] | None:
    """Swap the assigned ``food_id`` on a ``meal_plan_items`` row."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("meal_plan_items")
        .update({"food_id": food_id, "fallback_message": None})
        .eq("meal_item_id", meal_item_id)
        .execute()
        .data
        or []
    )
    return rows[0] if rows else None


def fetch_meal_plans_history(
    user_id: int, limit: int = 7, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch recent unique-by-date ``meal_plans`` with their ``meal_plan_items``."""
    supabase = client if client is not None else get_shared_supabase_client()
    effective_limit = max(0, int(limit))
    if effective_limit == 0:
        return []

    # Fetch Active plans directly so repeated Superseded rows on busy days cannot push
    # Active dates out of the window, plus recent all-status rows to keep historical
    # dates that only have Superseded records.
    active_plans = list(
        supabase.table("meal_plans")
        .select("*")
        .eq("user_id", user_id)
        .eq("plan_status", "Active")
        .order("plan_date", desc=True)
        .order("meal_plan_id", desc=True)
        .limit(max(effective_limit * 3, 60))
        .execute()
        .data
        or []
    )
    raw_plans = list(
        supabase.table("meal_plans")
        .select("*")
        .eq("user_id", user_id)
        .order("plan_date", desc=True)
        .order("meal_plan_id", desc=True)
        .limit(max(effective_limit * 10, 100))
        .execute()
        .data
        or []
    )
    combined_plans = [*active_plans, *raw_plans]
    if not combined_plans:
        return []

    deduped_by_date: dict[str, dict[str, Any]] = {}
    for plan in combined_plans:
        p_date = _normalize_plan_date(plan.get("plan_date"))
        if not p_date:
            continue
        existing = deduped_by_date.get(p_date)
        if existing is None:
            deduped_by_date[p_date] = dict(plan)
            continue
        existing_active = _is_active_plan_status(existing.get("plan_status"))
        current_active = _is_active_plan_status(plan.get("plan_status"))
        if (current_active and not existing_active) or (
            current_active == existing_active
            and _plan_sort_key(plan) > _plan_sort_key(existing)
        ):
            deduped_by_date[p_date] = dict(plan)

    plans = sorted(
        deduped_by_date.values(),
        key=_plan_sort_key,
        reverse=True,
    )[:effective_limit]

    plan_ids = [p["meal_plan_id"] for p in plans if p.get("meal_plan_id") is not None]
    items_by_plan: dict[Any, list[dict[str, Any]]] = {}
    if plan_ids:
        items_query = supabase.table("meal_plan_items").select("*")
        if hasattr(items_query, "in_"):
            all_items = list(items_query.in_("meal_plan_id", plan_ids).execute().data or [])
            for item in all_items:
                items_by_plan.setdefault(item.get("meal_plan_id"), []).append(item)
        else:
            for pid in plan_ids:
                items_by_plan[pid] = list(
                    supabase.table("meal_plan_items")
                    .select("*")
                    .eq("meal_plan_id", pid)
                    .execute()
                    .data
                    or []
                )

    for plan in plans:
        pid = plan.get("meal_plan_id")
        plan["items"] = items_by_plan.get(pid, []) if pid is not None else []
    return plans


def log_meal_intake(
    user_id: int,
    food_id: int | None,
    calories_consumed: float,
    consumed_at: str | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Insert a consumed meal entry into ``public.meal_intake_logs``."""
    supabase = client if client is not None else get_shared_supabase_client()
    payload: dict[str, Any] = {
        "user_id": user_id,
        "food_id": food_id,
        "calories_consumed": float(calories_consumed),
    }
    if consumed_at:
        payload["consumed_at"] = consumed_at
    rows = supabase.table("meal_intake_logs").insert(payload).execute().data or []
    return rows[0] if rows else payload


# ----------------------------------------------------------------------------
# Water, Weight, Step & Exercise Logs
# ----------------------------------------------------------------------------


def log_water(
    user_id: int,
    volume_ml: int,
    logged_at: str | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Record water intake in ``public.water_logs``."""
    supabase = client if client is not None else get_shared_supabase_client()
    payload: dict[str, Any] = {"user_id": user_id, "volume_ml": int(volume_ml)}
    if logged_at:
        payload["logged_at"] = logged_at
    rows = supabase.table("water_logs").insert(payload).execute().data or []
    return rows[0] if rows else payload


def fetch_water_logs(
    user_id: int,
    limit: int = 50,
    client: Client | None = None,
    *,
    log_date: str | date | None = None,
) -> list[dict[str, Any]]:
    """Fetch water intake logs for a single Asia/Kuala_Lumpur date (default: today)."""
    import re
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    try:
        kl_tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:  # noqa: BLE001
        kl_tz = timezone(timedelta(hours=8))

    if log_date is None or str(log_date).strip() == "":
        target_date_obj = datetime.now(kl_tz).date()
    elif isinstance(log_date, datetime):
        target_date_obj = (
            log_date.astimezone(kl_tz).date() if log_date.tzinfo else log_date.date()
        )
    elif isinstance(log_date, date):
        target_date_obj = log_date
    else:
        target_date_obj = date.fromisoformat(str(log_date).strip()[:10])

    start_kl = datetime(
        target_date_obj.year,
        target_date_obj.month,
        target_date_obj.day,
        0,
        0,
        0,
        tzinfo=kl_tz,
    )
    end_kl = start_kl + timedelta(days=1)
    start_utc = start_kl.astimezone(timezone.utc).isoformat()
    end_utc = end_kl.astimezone(timezone.utc).isoformat()

    def _to_kl_date(value: Any) -> date | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            return dt.astimezone(kl_tz).date()
        if isinstance(value, date):
            return value
        raw = str(value).strip()
        if not raw:
            return None
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
        norm = raw.replace(" ", "T")
        if norm.endswith(("Z", "z")):
            norm = f"{norm[:-1]}+00:00"
        elif len(norm) >= 3 and norm[-3] in ("+", "-") and norm[-2:].isdigit():
            norm = f"{norm}:00"
        if "." in norm:
            norm = re.sub(
                r"\.(\d+)(?=[+-]\d{2}:\d{2}|$)",
                lambda m: "." + m.group(1)[:6].ljust(6, "0"),
                norm,
            )
        try:
            dt = datetime.fromisoformat(norm)
        except ValueError:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(kl_tz).date()

    supabase = client if client is not None else get_shared_supabase_client()
    query = supabase.table("water_logs").select("*").eq("user_id", user_id)
    has_range_filters = hasattr(query, "gte") and hasattr(query, "lt")
    if has_range_filters:
        query = query.gte("logged_at", start_utc).lt("logged_at", end_utc)
    query = query.order("logged_at", desc=True)
    if has_range_filters:
        query = query.limit(limit)

    rows = list(query.execute().data or [])
    filtered = [row for row in rows if _to_kl_date(row.get("logged_at")) == target_date_obj]
    return filtered[:limit]


def reset_user_water_logs(
    user_id: int,
    client: Client | None = None,
    *,
    log_date: str | date | None = None,
) -> None:
    """Delete water logs for a user on a single Asia/Kuala_Lumpur date (default: today)."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    try:
        kl_tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:  # noqa: BLE001
        kl_tz = timezone(timedelta(hours=8))

    if log_date is None or str(log_date).strip() == "":
        target_date_obj = datetime.now(kl_tz).date()
    elif isinstance(log_date, datetime):
        target_date_obj = (
            log_date.astimezone(kl_tz).date() if log_date.tzinfo else log_date.date()
        )
    elif isinstance(log_date, date):
        target_date_obj = log_date
    else:
        target_date_obj = date.fromisoformat(str(log_date).strip()[:10])

    start_kl = datetime(
        target_date_obj.year,
        target_date_obj.month,
        target_date_obj.day,
        0,
        0,
        0,
        tzinfo=kl_tz,
    )
    end_kl = start_kl + timedelta(days=1)
    start_utc = start_kl.astimezone(timezone.utc).isoformat()
    end_utc = end_kl.astimezone(timezone.utc).isoformat()

    supabase = client if client is not None else get_shared_supabase_client()
    delete_query = supabase.table("water_logs").delete().eq("user_id", user_id)
    if not (hasattr(delete_query, "gte") and hasattr(delete_query, "lt")):
        raise RuntimeError(
            "Water log client must support .gte() and .lt() to safely delete only one day's logs."
        )
    delete_query.gte("logged_at", start_utc).lt("logged_at", end_utc).execute()


def log_weight(
    user_id: int,
    weight_kg: float,
    log_date: str | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Record a daily body-weight snapshot in ``public.weight_logs`` (upsert by date)."""
    supabase = client if client is not None else get_shared_supabase_client()
    target_date = _resolve_kl_date_iso(log_date)
    payload = {
        "user_id": user_id,
        "weight_kg": float(weight_kg),
        "log_date": target_date,
    }
    existing = (
        supabase.table("weight_logs")
        .select("weight_log_id")
        .eq("user_id", user_id)
        .eq("log_date", target_date)
        .order("weight_log_id", desc=True)
        .limit(1)
        .execute()
        .data
        or []
    )
    if existing and existing[0].get("weight_log_id") is not None:
        rows = (
            supabase.table("weight_logs")
            .update({"weight_kg": payload["weight_kg"]})
            .eq("weight_log_id", existing[0]["weight_log_id"])
            .eq("user_id", user_id)
            .execute()
            .data
            or []
        )
    else:
        rows = supabase.table("weight_logs").insert(payload).execute().data or []
    return rows[0] if rows else payload


def fetch_weight_logs(
    user_id: int, limit: int = 50, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch deduplicated daily weight logs for a user ordered newest first."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = list(
        supabase.table("weight_logs")
        .select("*")
        .eq("user_id", user_id)
        .order("log_date", desc=True)
        .order("weight_log_id", desc=True)
        .limit(max(limit * 3, 60))
        .execute()
        .data
        or []
    )
    latest_by_date: dict[str, dict[str, Any]] = {}
    for row in sorted(
        rows,
        key=lambda r: (str(r.get("log_date") or ""), int(r.get("weight_log_id") or 0)),
        reverse=True,
    ):
        d = str(row.get("log_date") or "")
        if d:
            latest_by_date.setdefault(d, row)
    return list(latest_by_date.values())[:limit]


def log_steps(
    user_id: int,
    step_count: int,
    step_goal: int = 8000,
    log_date: str | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Save the daily total, updating the latest row for that user and date."""
    supabase = client if client is not None else get_shared_supabase_client()
    payload = {
        "user_id": user_id,
        "step_count": int(step_count),
        "step_goal": int(step_goal),
        "log_date": log_date or date.today().isoformat(),
    }
    # Daily totals are snapshots, not additive events. Update an existing row
    # rather than inserting a second snapshot for the same day.
    existing = (
        supabase.table("step_logs").select("step_log_id")
        .eq("user_id", user_id).eq("log_date", payload["log_date"])
        .order("step_log_id", desc=True).limit(1).execute().data or []
    )
    if existing:
        rows = (
            supabase.table("step_logs")
            .update({"step_count": payload["step_count"], "step_goal": payload["step_goal"]})
            .eq("step_log_id", existing[0]["step_log_id"])
            .eq("user_id", user_id).eq("log_date", payload["log_date"])
            .execute().data or []
        )
    else:
        rows = supabase.table("step_logs").insert(payload).execute().data or []
    if not rows:
        raise RuntimeError("Step save returned no row; check database permissions and response.")
    return rows[0]


def fetch_step_logs(
    user_id: int, limit: int = 50, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch latest daily snapshots, ignoring older duplicates without deleting them."""
    supabase = client if client is not None else get_shared_supabase_client()
    rows = (
        supabase.table("step_logs")
        .select("*")
        .eq("user_id", user_id)
        .order("log_date", desc=True)
        .order("step_log_id", desc=True)
        .limit(limit)
        .execute().data or []
    )
    latest = {}
    for row in sorted(rows, key=lambda r: (r["log_date"], r["step_log_id"]), reverse=True):
        latest.setdefault(row["log_date"], row)
    return list(latest.values())


def log_exercise(
    user_id: int,
    exercise_name: str,
    duration_minutes: int,
    calories_burned: float = 0.0,
    exercise_type: str = "Cardio",
    intensity: str = "Moderate",
    exercise_date: str | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Record an exercise session in ``public.exercise_logs``."""
    supabase = client if client is not None else get_shared_supabase_client()
    payload = {
        "user_id": user_id,
        "exercise_name": exercise_name,
        "exercise_type": exercise_type,
        "duration_minutes": int(duration_minutes),
        "calories_burned": float(calories_burned),
        "intensity": intensity,
        "exercise_date": exercise_date or date.today().isoformat(),
    }
    rows = supabase.table("exercise_logs").insert(payload).execute().data or []
    return rows[0] if rows else payload


def fetch_exercise_logs(
    user_id: int, limit: int = 50, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch exercise logs for a user ordered newest first."""
    supabase = client if client is not None else get_shared_supabase_client()
    return list(
        supabase.table("exercise_logs")
        .select("*")
        .eq("user_id", user_id)
        .order("exercise_date", desc=True)
        .limit(limit)
        .execute()
        .data
        or []
    )


# ----------------------------------------------------------------------------
# Rules, Inference Runs & Rule Evaluations
# ----------------------------------------------------------------------------


def fetch_rules(
    active_only: bool = True,
    layer_number: int | None = None,
    client: Client | None = None,
) -> list[dict[str, Any]]:
    """Fetch rules catalog rows from ``public.rules``."""
    supabase = client if client is not None else get_shared_supabase_client()
    query = supabase.table("rules").select("*")
    if active_only:
        query = query.eq("is_active", True)
    if layer_number is not None:
        query = query.eq("layer_number", layer_number)
    return list(query.order("layer_number").execute().data or [])


def create_inference_run(
    user_id: int,
    access_granted: bool,
    working_memory: dict[str, Any],
    meal_plan_id: int | None = None,
    evaluations: list[dict[str, Any]] | None = None,
    client: Client | None = None,
) -> dict[str, Any]:
    """Persist an ``inference_runs`` record and optional ``rule_evaluations`` trace."""
    supabase = client if client is not None else get_shared_supabase_client()
    run_payload = {
        "user_id": user_id,
        "meal_plan_id": meal_plan_id,
        "access_granted": bool(access_granted),
        "working_memory": working_memory,
    }
    run_rows = supabase.table("inference_runs").insert(run_payload).execute().data or []
    created_run = dict(run_rows[0]) if run_rows else dict(run_payload)

    created_evals: list[dict[str, Any]] = []
    if evaluations and created_run.get("inference_run_id") is not None:
        created_evals = log_rule_evaluations(
            created_run["inference_run_id"], evaluations, client=supabase
        )

    created_run["evaluations"] = created_evals
    return created_run


def fetch_inference_runs(
    user_id: int, limit: int = 20, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch recent ``inference_runs`` for a user."""
    supabase = client if client is not None else get_shared_supabase_client()
    return list(
        supabase.table("inference_runs")
        .select("*")
        .eq("user_id", user_id)
        .order("evaluated_at", desc=True)
        .limit(limit)
        .execute()
        .data
        or []
    )


def log_rule_evaluations(
    inference_run_id: int,
    evaluations: list[dict[str, Any]],
    client: Client | None = None,
) -> list[dict[str, Any]]:
    """Insert rule evaluation rows into ``public.rule_evaluations``."""
    supabase = client if client is not None else get_shared_supabase_client()
    payloads = [
        {
            "inference_run_id": inference_run_id,
            "rule_id": int(ev["rule_id"]),
            "is_fired": bool(ev.get("is_fired", True)),
            "explanation": str(ev.get("explanation", "")),
        }
        for ev in evaluations
    ]
    if not payloads:
        return []
    return list(supabase.table("rule_evaluations").insert(payloads).execute().data or [])


def fetch_rule_evaluations(
    inference_run_id: int, client: Client | None = None
) -> list[dict[str, Any]]:
    """Fetch ``rule_evaluations`` for a given ``inference_run_id``."""
    supabase = client if client is not None else get_shared_supabase_client()
    return list(
        supabase.table("rule_evaluations")
        .select("*")
        .eq("inference_run_id", inference_run_id)
        .execute()
        .data
        or []
    )
