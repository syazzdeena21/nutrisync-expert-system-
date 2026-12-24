"""Primary Flask routes and API endpoints for NutriSync."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import threading
import time
from typing import Any

from flask import (
    Blueprint,
    flash,
    g,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from supabase import Client
from werkzeug.security import check_password_hash, generate_password_hash

from app.db.supabase_client import (
    _build_meal_cautions,
    _is_active_plan_status,
    _kl_today_iso,
    _normalize_plan_date,
    create_inference_run,
    create_meal_plan,
    create_user,
    fetch_filtered_meals,
    fetch_food_substitutes,
    fetch_foods,
    fetch_inference_runs,
    fetch_meal_plan,
    fetch_meal_plans_history,
    fetch_rules,
    fetch_step_logs,
    fetch_user,
    fetch_user_allergies,
    fetch_user_by_email,
    fetch_user_medical_conditions,
    fetch_user_profile,
    fetch_water_logs,
    get_shared_supabase_client,
    log_steps,
    log_water,
    log_weight,
    reset_user_water_logs,
    sync_user_allergies,
    sync_user_medical_conditions,
    update_meal_plan_item_completion,
    update_meal_plan_item_food,
    upsert_user_profile,
)
from app.engine.facts import (
    ACTIVITY_PROFILES,
    MEDICAL_DISCLAIMER,
    NO_SUITABLE_MEAL_MESSAGE,
    VALID_ALLERGIES,
    VALID_CHRONIC_DISEASES,
    VALID_DIET_TYPES,
    VALID_GENDERS,
    UserProfileInput,
)
from app.engine.rules_engine import (
    build_rule_evaluations_and_catalog,
    build_rule_evaluations_payload,
    run_inference_engine,
)

from app.engine.knowledge import RuleError
from app.engine.portions import portion_factor, serving, energy_state
from app.db.supabase_client import nutrient_rank

main_bp = Blueprint("main", __name__)


@main_bp.app_template_filter("meal_time_myt")
def meal_time_myt(value):
    """Show the same local completion time after reload as after a click."""
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M MYT")
    except ValueError:
        return ""



@main_bp.errorhandler(RuleError)
def _invalid_rules(error):
    current_app.logger.error("Invalid NutriSync catalog: %s", error)
    return f"Unable to generate a plan. Check the rules table. {error}", 503


def _catalog(client):
    """Keep one consistent rule snapshot per HTTP request."""
    if not hasattr(g, "nutrisync_rules"):
        try:
            g.nutrisync_rules = fetch_rules(active_only=False, client=client)
        except Exception as exc:
            raise RuleError("Could not read rules from Supabase.") from exc
    return g.nutrisync_rules


def _same_rules(result, catalog):
    previous = {r["rule_code"]: r for r in result.kb.rows.values()}
    return len(catalog) == len(previous) and previous == {
        row.get("rule_code"): row for row in catalog
    }


_PLACEHOLDER_IMAGE_URL = "/static/images/meal_placeholder.svg"

_REPRESENTATIVE_FOOD_IMAGES: dict[str, str] = {
    "avocado": "/static/images/meal_breakfast_avocado_1796110070142.jpg",
    "quinoa": "/static/images/meal_lunch_quinoa_1796110070666.jpg",
    "tofu": "/static/images/meal_dinner_tofu_1796110072504.jpg",
}

_IO_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="nutrisync-db")

_INFERENCE_CACHE_LOCK = threading.Lock()
_INFERENCE_CACHE: dict[int, tuple[tuple[Any, ...], float, Any]] = {}
_INFERENCE_CACHE_TTL_SECONDS = 600.0

_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_CACHE: dict[tuple[int, str, str], tuple[float, dict[str, Any], int]] = {}
_IDEMPOTENCY_INFLIGHT: dict[tuple[int, str, str], threading.Event] = {}
_IDEMPOTENCY_TTL_SECONDS = 60.0


def _is_valid_active_plan(plan: dict[str, Any] | None, target_date: str) -> bool:
    """Return True when plan is Active, matches target_date, and has at least one item."""
    if not plan:
        return False
    if _normalize_plan_date(plan.get("plan_date")) != target_date:
        return False
    if not _is_active_plan_status(plan.get("plan_status")):
        return False
    items = plan.get("items")
    return isinstance(items, (list, tuple)) and len(items) > 0


def _find_active_plan_in_history(
    history_rows: list[dict[str, Any]] | None,
    target_date: str,
) -> dict[str, Any] | None:
    """Find the newest valid Active meal plan matching target_date from history rows."""
    matches = [
        plan
        for plan in (history_rows or [])
        if _is_valid_active_plan(plan, target_date)
    ]
    if not matches:
        return None
    matches.sort(key=lambda p: int(p.get("meal_plan_id") or 0), reverse=True)
    return matches[0]


def _get_db_client():
    """Return an injected test client if configured, otherwise shared Supabase client."""
    return current_app.config.get("SUPABASE_CLIENT") or get_shared_supabase_client()


def _is_live_client(db_client: Any) -> bool:
    """Return True only when running against the real live Supabase Client (not test mocks)."""
    return (
        isinstance(db_client, Client)
        and current_app.config.get("MEAL_FETCHER") is None
        and current_app.config.get("SUPABASE_CLIENT") is None
    )


def _wants_json() -> bool:
    """Return True when the caller prefers a JSON response (Fetch API / AJAX)."""
    return (
        request.is_json
        or request.headers.get("X-Requested-With") == "fetch"
        or request.accept_mimetypes.best == "application/json"
    )


def _get_request_payload() -> dict[str, Any]:
    """Read request parameters from JSON body if present, otherwise form data."""
    if request.is_json:
        return request.get_json(silent=True) or {}
    return request.form


def _get_idempotency_key(payload: Any = None) -> str:
    """Extract optional client idempotency key from header or payload."""
    key = request.headers.get("X-Idempotency-Key") or ""
    if not key and payload is not None:
        key = str(payload.get("idempotency_key") or "")
    return key.strip()


def _run_idempotent(
    user_id: int,
    action: str,
    key: str,
    fn,
) -> tuple[dict[str, Any], int]:
    """Deduplicate identical mutating requests by (user_id, action, idempotency_key)."""
    if not key:
        return fn()

    cache_key = (user_id, action, key)
    now = time.monotonic()
    wait_event: threading.Event | None = None
    own_event: threading.Event | None = None

    with _IDEMPOTENCY_LOCK:
        # Prune expired entries opportunistically
        expired = [k for k, (exp, _, _) in _IDEMPOTENCY_CACHE.items() if now >= exp]
        for k in expired:
            _IDEMPOTENCY_CACHE.pop(k, None)

        cached = _IDEMPOTENCY_CACHE.get(cache_key)
        if cached is not None:
            _, body, status = cached
            return dict(body), status

        wait_event = _IDEMPOTENCY_INFLIGHT.get(cache_key)
        if wait_event is None:
            own_event = threading.Event()
            _IDEMPOTENCY_INFLIGHT[cache_key] = own_event

    if wait_event is not None:
        wait_event.wait(timeout=10.0)
        with _IDEMPOTENCY_LOCK:
            cached = _IDEMPOTENCY_CACHE.get(cache_key)
            if cached is not None:
                _, body, status = cached
                return dict(body), status

    try:
        body, status = fn()
        if status < 500:
            with _IDEMPOTENCY_LOCK:
                _IDEMPOTENCY_CACHE[cache_key] = (
                    time.monotonic() + _IDEMPOTENCY_TTL_SECONDS,
                    dict(body),
                    status,
                )
        return body, status
    finally:
        if own_event is not None:
            with _IDEMPOTENCY_LOCK:
                _IDEMPOTENCY_INFLIGHT.pop(cache_key, None)
            own_event.set()


def _profile_signature(
    profile: dict[str, Any],
    conditions: list[str],
    allergies: list[str],
    plan_date: str | None = None,
) -> tuple[Any, ...]:
    """Build a deterministic cache signature for clinical inputs and Malaysia calendar day."""
    return (
        int(profile["age"]),
        str(profile["gender"]),
        round(float(profile["current_weight_kg"]), 2),
        round(float(profile["height_cm"]), 2),
        str(profile["activity_level"]),
        str(profile.get("health_goal") or ""),
        str(profile.get("diet_type") or ""),
        tuple(sorted(conditions)),
        tuple(sorted(allergies)),
        _normalize_plan_date(plan_date) or _kl_today_iso(),
    )


def _invalidate_user_inference_cache(user_id: int) -> None:
    """Clear cached expert system inference for a user when profile/weight/medical data changes."""
    with _INFERENCE_CACHE_LOCK:
        _INFERENCE_CACHE.pop(user_id, None)


def _run_engine_cached(
    user_id: int,
    profile: dict[str, Any],
    conditions: list[str],
    allergies: list[str],
    db_client: Any,
    *,
    plan_date: str | None = None,
):
    """Return cached WorkingMemory if clinical inputs and Malaysia date are unchanged."""
    catalog = _catalog(db_client)
    use_cache = _is_live_client(db_client)
    effective_date = _normalize_plan_date(plan_date) or _kl_today_iso()
    sig = _profile_signature(profile, conditions, allergies, plan_date=effective_date)

    if use_cache:
        now = time.monotonic()
        with _INFERENCE_CACHE_LOCK:
            entry = _INFERENCE_CACHE.get(user_id)
            if entry is not None:
                cached_sig, expires_at, cached_result = entry
                if cached_sig == sig and now < expires_at and _same_rules(cached_result, catalog):
                    return cached_result

    profile_input = UserProfileInput(
        age=int(profile["age"]),
        gender=str(profile["gender"]),
        weight_kg=float(profile["current_weight_kg"]),
        height_cm=float(profile["height_cm"]),
        activity_level=str(profile["activity_level"]),
        goal=profile.get("health_goal") or None,
        diet_type=profile.get("diet_type") or None,
        chronic_diseases=conditions,
        allergies=allergies,
    )
    result = _run_engine(profile_input, db_client)

    if use_cache:
        with _INFERENCE_CACHE_LOCK:
            _INFERENCE_CACHE[user_id] = (
                sig,
                time.monotonic() + _INFERENCE_CACHE_TTL_SECONDS,
                result,
            )
    return result


def _resolve_image_url(
    image_url: str | None,
    slot: str,
    food_name: str | None = None,
) -> tuple[str, bool]:
    """Return (image_url, is_illustrative)."""
    del slot
    if image_url:
        cleaned = str(image_url).strip()
        lowered = cleaned.lower()
        if cleaned and not lowered.startswith(("javascript:", "data:", "vbscript:")):
            if cleaned.startswith("/static/"):
                return cleaned, False
            if cleaned.startswith("static/images/"):
                return f"/{cleaned}", False
            if "/assets/images/" in cleaned:
                filename = Path(cleaned).name
                if filename:
                    return f"/static/images/{filename}", False
            if cleaned.startswith(("https://", "http://")):
                return cleaned, False

    normalized_name = (food_name or "").strip().lower()
    if normalized_name:
        for keyword, asset_path in _REPRESENTATIVE_FOOD_IMAGES.items():
            if re.search(rf"\b{re.escape(keyword)}\b", normalized_name):
                return asset_path, True

    return _PLACEHOLDER_IMAGE_URL, True


def _run_engine(profile_input: UserProfileInput, db_client: Any):
    """Execute the 10-layer forward-chaining engine using configured meal fetcher."""
    custom_fetcher = current_app.config.get("MEAL_FETCHER")
    if custom_fetcher is not None:
        return run_inference_engine(profile_input, meal_fetcher=custom_fetcher, catalog_rules=_catalog(db_client))
    return run_inference_engine(
        profile_input, meal_fetcher=fetch_filtered_meals, client=db_client, catalog_rules=_catalog(db_client)
    )


def _active_user_id(db_client: Any) -> int | None:
    """Resolve the currently authenticated user ID from Flask session."""
    uid = session.get("user_id")
    if uid is not None:
        return int(uid)
    return None


def _persist_plan_and_inference(
    user_id: int,
    result: Any,
    db_client: Any,
    *,
    plan_date: str | None = None,
    force_regenerate: bool = False,
) -> dict[str, Any]:
    """Persist generated meal plan, items, inference run, and rule evaluations."""
    if plan_date is not None and str(plan_date).strip():
        target_plan_date = date.fromisoformat(_normalize_plan_date(plan_date)).isoformat()
    else:
        target_plan_date = _kl_today_iso()

    # Preserve existing valid Active plans unless an intentional change forces regeneration.
    # When replacing on the same date, carry over is_completed and UTC completed_at only
    # when the slot keeps the exact same food_id; previous days are never modified.
    completed_by_slot: dict[str, tuple[int, str | None, float]] = {}
    existing_today = fetch_meal_plan(
        user_id, plan_date=target_plan_date, client=db_client
    )
    if not force_regenerate and _is_valid_active_plan(existing_today, target_plan_date):
        return existing_today

    if existing_today is not None:
        existing_date = _normalize_plan_date(existing_today.get("plan_date"))
        if existing_date == target_plan_date and _is_active_plan_status(
            existing_today.get("plan_status")
        ):
            for item in existing_today.get("items") or []:
                if item.get("is_completed") and item.get("food_id") is not None:
                    slot_k = str(item.get("meal_type") or "").strip().lower()
                    try:
                        completed_by_slot[slot_k] = (
                            int(item["food_id"]),
                            item.get("completed_at"),
                            float(item.get("portion_multiplier") or 1),
                        )
                    except (TypeError, ValueError):
                        continue

    targets = result.nutrient_targets
    plan_data = {
        "plan_date": target_plan_date,
        "daily_calorie_target": float(result.target_calories or 2000.0),
        "carbohydrate_target_g": float(targets.carbs_target_g if targets else 220.0),
        "protein_target_g": float(targets.protein_target_g if targets else 100.0),
        "fat_target_g": float(targets.fat_target_g if targets else 65.0),
        "water_target_ml": int(round((targets.water_target_l if targets else 2.5) * 1000)),
        "plan_status": "Active",
    }

    items_payload: list[dict[str, Any]] = []
    slots = (result.meal_plan or {}).get("slots") or {}
    for slot_key in ("breakfast", "lunch", "dinner"):
        slot_data = slots.get(slot_key) or {}
        meal = slot_data.get("meal")
        raw_food_id = meal.get("id") if meal else None
        keep_completed = False
        preserved_completed_at: str | None = None
        if raw_food_id is not None and slot_key in completed_by_slot:
            prev_food_id, prev_completed_at, prev_factor = completed_by_slot[slot_key]
            try:
                if int(raw_food_id) == prev_food_id and prev_factor == meal.get("portion_multiplier", 1):
                    keep_completed = True
                    preserved_completed_at = prev_completed_at
            except (TypeError, ValueError):
                keep_completed = False
                preserved_completed_at = None
        items_payload.append(
            {
                "food_id": raw_food_id,
                "meal_type": slot_key.capitalize(),
                "target_calories": float(slot_data.get("target_calories") or 0),
                "portion_multiplier": (meal or {}).get("portion_multiplier", 1.0),
                "is_completed": keep_completed,
                "completed_at": preserved_completed_at if keep_completed else None,
                "fallback_message": (
                    slot_data.get("message") or NO_SUITABLE_MEAL_MESSAGE
                    if not meal
                    else None
                ),
            }
        )

    created_plan = create_meal_plan(
        user_id=user_id, plan_data=plan_data, items=items_payload, client=db_client
    )

    catalog_rules = list(result.kb.rows.values())
    evaluations_payload = build_rule_evaluations_payload(result, catalog_rules)

    create_inference_run(
        user_id=user_id,
        access_granted=(result.access == "Granted"),
        working_memory=result.to_dict(),
        meal_plan_id=created_plan.get("meal_plan_id"),
        evaluations=evaluations_payload,
        client=db_client,
    )
    return created_plan


def _build_plan_slots_and_totals(
    active_plan: dict[str, Any] | None,
    result: Any,
    db_client: Any,
    *,
    include_substitutes: bool = False,
    all_foods: list[dict[str, Any]] | None = None,
    all_substitutes: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, float], int]:
    """Enrich active meal_plan_items with food details, images, and validated substitutes."""
    if all_foods is None:
        all_foods = fetch_foods(active_only=False, client=db_client)
    food_by_id: dict[int, dict[str, Any]] = {}
    for f in all_foods or []:
        raw_fid = f.get("food_id")
        if raw_fid is None:
            continue
        try:
            food_by_id[int(raw_fid)] = f
        except (TypeError, ValueError):
            continue

    if all_substitutes is None:
        all_substitutes = (
            fetch_food_substitutes(client=db_client) if include_substitutes else []
        )

    subs_by_original: dict[int, list[dict[str, Any]]] = {}
    if include_substitutes:
        for sub in all_substitutes or []:
            orig_id = sub.get("original_food_id")
            if orig_id is None:
                continue
            try:
                orig_id_int = int(orig_id)
            except (TypeError, ValueError):
                continue
            subs_by_original.setdefault(orig_id_int, []).append(sub)

    can_validate_subs = bool(
        include_substitutes and result is not None and result.access == "Granted"
    )
    active_constraints = dict(result.active_constraints) if result is not None else {}
    compatible_ids_by_slot: dict[str, set[int]] = {}

    plan_slots: list[dict[str, Any]] = []
    planned_totals = {"calories": 0.0, "carbs_g": 0.0, "protein_g": 0.0, "fat_g": 0.0}
    completed_count = 0

    for item in (active_plan or {}).get("items") or []:
        slot_name = str(item.get("meal_type") or "Breakfast").strip()
        slot_key = slot_name.lower()

        raw_item_food_id = item.get("food_id")
        food_id_int: int | None = None
        if raw_item_food_id is not None:
            try:
                food_id_int = int(raw_item_food_id)
            except (TypeError, ValueError):
                food_id_int = None

        food = food_by_id.get(food_id_int) if food_id_int is not None else None
        subs: list[dict[str, Any]] = []
        cautions: list[str] = []
        if food and food_id_int is not None:
            if include_substitutes and can_validate_subs:
                raw_subs = subs_by_original.get(food_id_int, ())
                if raw_subs:
                    if slot_key not in compatible_ids_by_slot:
                        custom_fetcher = current_app.config.get("MEAL_FETCHER")
                        if custom_fetcher is not None:
                            slot_candidates = (
                                custom_fetcher(slot_key, active_constraints) or []
                            )
                        else:
                            slot_candidates = (
                                fetch_filtered_meals(
                                    slot_key, active_constraints, client=db_client
                                )
                                or []
                            )
                        valid_ids: set[int] = set()
                        for cand in slot_candidates:
                            if "is_active" in cand and not bool(cand.get("is_active")):
                                continue
                            raw_cid = cand.get("food_id")
                            if raw_cid is None:
                                raw_cid = cand.get("id")
                            if raw_cid is None:
                                continue
                            try:
                                valid_ids.add(int(raw_cid))
                            except (TypeError, ValueError):
                                continue
                        compatible_ids_by_slot[slot_key] = valid_ids

                    compatible_ids = compatible_ids_by_slot[slot_key]
                    seen_alt_ids: set[int] = set()
                    for sub in raw_subs:
                        raw_alt_id = sub.get("alternative_food_id")
                        if raw_alt_id is None:
                            continue
                        try:
                            alt_id_int = int(raw_alt_id)
                        except (TypeError, ValueError):
                            continue
                        if alt_id_int == food_id_int or alt_id_int in seen_alt_ids:
                            continue
                        alt_food = food_by_id.get(alt_id_int)
                        if alt_food is None:
                            continue
                        if "is_active" in alt_food and not bool(
                            alt_food.get("is_active")
                        ):
                            continue
                        if alt_id_int not in compatible_ids:
                            continue
                        seen_alt_ids.add(alt_id_int)
                        subs.append(
                            {
                                **sub,
                                "original_food_name": food["food_name"],
                                "alternative_food": alt_food,
                                "alternative_name": alt_food["food_name"],
                            }
                        )

            food = serving(food, float(item.get("portion_multiplier") or 1))
            if subs:
                choices = _replacement_options(food_by_id.values(), active_plan,
                    int(item["meal_item_id"]), result, seen_alt_ids)
                subs = [sub for sub in subs if int(sub["alternative_food_id"]) in choices]
                subs.sort(key=lambda sub: choices[int(sub["alternative_food_id"])][0])
                for sub in subs:
                    factor = choices[int(sub["alternative_food_id"])][1]
                    alt = serving(sub["alternative_food"], factor)
                    sub["alternative_food"] = alt
                    sub["calorie_difference"] = round(alt["calories_kcal"] - food["calories_kcal"], 1)
            planned_totals["calories"] += float(food.get("calories_kcal") or 0.0)
            planned_totals["carbs_g"] += float(food.get("carbohydrates_g") or 0.0)
            planned_totals["protein_g"] += float(food.get("protein_g") or 0.0)
            planned_totals["fat_g"] += float(food.get("fat_g") or 0.0)
            cautions = _build_meal_cautions(food, active_constraints)
            resolved_url, is_illustrative_image = _resolve_image_url(
                food.get("image_url"),
                slot_key,
                food.get("food_name"),
            )
            food = {
                **food,
                "resolved_image_url": resolved_url,
                "is_illustrative_image": is_illustrative_image,
            }

        if item.get("is_completed"):
            completed_count += 1

        engine_slot = (
            ((result.meal_plan or {}).get("slots") or {}) if result is not None else {}
        ).get(slot_key, {})
        if not cautions:
            cautions = (engine_slot.get("meal") or {}).get("cautions", [])

        plan_slots.append(
            {
                **item,
                "slot_key": slot_key,
                "share_pct": engine_slot.get(
                    "share_pct",
                    None,
                ),
                "food": food,
                "substitutes": subs,
                "cautions": cautions,
            }
        )

    slot_order = {"breakfast": 0, "lunch": 1, "dinner": 2}
    plan_slots.sort(key=lambda s: slot_order.get(s["slot_key"], 9))
    rounded_totals = {k: round(v, 1) for k, v in planned_totals.items()}
    if active_constraints.get("calorie_policy"):
        rounded_totals["range_status"] = energy_state(active_constraints["calorie_policy"],
            planned_totals["calories"], sum(bool(s["food"]) for s in plan_slots) == 3)
    return plan_slots, rounded_totals, completed_count



def _weight_week(user_id, db_client, requested_end, today_iso):
    """Seven MYT calendar dates. Use the latest check-in ID on each date."""
    today = date.fromisoformat(today_iso)
    try:
        end = min(date.fromisoformat(requested_end or today_iso), today)
        if end.year < 1900:
            end = today
    except ValueError:
        end = today
    dates = [end - timedelta(days=n) for n in range(6, -1, -1)]
    keys = [day.isoformat() for day in dates]

    def query():
        return db_client.table("weight_logs").select(
            "weight_log_id,log_date,weight_kg"
        ).eq("user_id", user_id)

    base = query()
    if hasattr(base, "in_"):
        rows = base.in_("log_date", keys).order("weight_log_id", desc=True).execute().data or []
    else:
        rows = []
        for key in keys:
            rows.extend(query().eq("log_date", key).order(
                "weight_log_id", desc=True
            ).limit(1).execute().data or [])
    latest = {}
    for row in sorted(rows, key=lambda r: int(r.get("weight_log_id") or 0), reverse=True):
        if row.get("weight_kg") is not None:
            latest.setdefault(str(row["log_date"])[:10], float(row["weight_kg"]))
    days = [dict(date=d.isoformat(), label=d.strftime("%a"), number=d.day,
                 kg=latest.get(d.isoformat())) for d in dates]
    values = [day["kg"] for day in days if day["kg"] is not None]
    first = dates[0]
    left = first.strftime("%d %b %Y" if first.year != end.year else
                          "%d %b" if first.month != end.month else "%d")
    return dict(days=days, readings=values, label=left+" – "+end.strftime("%d %b %Y"),
                prev=(end-timedelta(days=7)).isoformat() if first > date(1900,1,1) else None,
                next=min(end+timedelta(days=7), today).isoformat() if end < today else None)


def _load_workspace(
    user_id: int,
    db_client: Any,
    *,
    include_plan: bool = True,
    include_substitutes: bool = False,
    include_water: bool = False,
    include_calendar_logs: bool = False,
    weight_end: str | None = None,
    include_rules_audit: bool = False,
) -> dict[str, Any]:
    """Load required Supabase user data concurrently, using cached catalogs & inference."""
    today_iso = _kl_today_iso()

    tasks: dict[str, Any] = {
        "user": lambda: fetch_user(user_id, client=db_client),
        "profile": lambda: fetch_user_profile(user_id, client=db_client),
        "conditions": lambda: fetch_user_medical_conditions(user_id, client=db_client),
        "allergies": lambda: fetch_user_allergies(user_id, client=db_client),
    }
    if include_plan:
        tasks["active_plan"] = lambda: fetch_meal_plan(
            user_id, plan_date=today_iso, client=db_client
        )
        tasks["foods"] = lambda: fetch_foods(active_only=False, client=db_client)
    if include_substitutes:
        tasks["substitutes"] = lambda: fetch_food_substitutes(client=db_client)
    if include_water:
        tasks["water_logs"] = lambda: fetch_water_logs(
            user_id, limit=50, client=db_client, log_date=today_iso
        )
    if include_calendar_logs:
        tasks["weight_week"] = lambda: _weight_week(user_id, db_client, weight_end, today_iso)
        tasks["step_logs"] = lambda: fetch_step_logs(
            user_id, limit=30, client=db_client
        )
        tasks["history"] = lambda: fetch_meal_plans_history(
            user_id, limit=30, client=db_client
        )
    if include_rules_audit:
        tasks["inference_runs"] = lambda: fetch_inference_runs(
            user_id, limit=1, client=db_client
        )

    if _is_live_client(db_client):
        futures = {key: _IO_EXECUTOR.submit(fn) for key, fn in tasks.items()}
        results = {key: fut.result() for key, fut in futures.items()}
    else:
        results = {key: fn() for key, fn in tasks.items()}

    user = results["user"] or {
        "user_id": user_id,
        "full_name": "NutriSync Member",
        "email": "member@nutrisync.local",
    }
    has_real_profile = results["profile"] is not None
    profile = results["profile"] or {
        "user_id": user_id,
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
    conditions = [c["condition_name"] for c in (results["conditions"] or [])]
    allergies = [a["allergy_name"] for a in (results["allergies"] or [])]

    result = _run_engine_cached(
        user_id, profile, conditions, allergies, db_client, plan_date=today_iso
    )

    active_plan = results.get("active_plan")
    if not _is_valid_active_plan(active_plan, today_iso):
        active_plan = None

    def _ensure_history_loaded() -> list[dict[str, Any]]:
        if results.get("history") is None:
            results["history"] = (
                fetch_meal_plans_history(user_id, limit=14, client=db_client) or []
            )
        return results["history"]

    def _needs_regeneration(plan: dict[str, Any] | None) -> bool:
        if result.access != "Granted":
            return False
        if not has_real_profile:
            return False
        return not _is_valid_active_plan(plan, today_iso)

    def _generate_today_plan() -> tuple[dict[str, Any], Any]:
        history_rows = _ensure_history_loaded()
        sorted_history = sorted(
            history_rows or [],
            key=lambda p: (
                _normalize_plan_date(p.get("plan_date")),
                int(p.get("meal_plan_id") or 0),
            ),
            reverse=True,
        )
        recent_food_ids: list[int] = []
        seen_food_ids: set[int] = set()
        for hist_plan in sorted_history:
            hist_date = _normalize_plan_date(hist_plan.get("plan_date"))
            if not hist_date or hist_date >= today_iso:
                continue
            for item in hist_plan.get("items") or []:
                fid = item.get("food_id")
                if fid is None:
                    continue
                try:
                    fid_int = int(fid)
                except (TypeError, ValueError):
                    continue
                if fid_int not in seen_food_ids:
                    seen_food_ids.add(fid_int)
                    recent_food_ids.append(fid_int)

        profile_input = UserProfileInput(
            age=int(profile["age"]),
            gender=str(profile["gender"]),
            weight_kg=float(profile["current_weight_kg"]),
            height_cm=float(profile["height_cm"]),
            activity_level=str(profile["activity_level"]),
            goal=profile.get("health_goal") or None,
            diet_type=profile.get("diet_type") or None,
            chronic_diseases=conditions,
            allergies=allergies,
        )
        custom_fetcher = current_app.config.get("MEAL_FETCHER")
        if custom_fetcher is not None:
            fresh_result = run_inference_engine(
                profile_input,
                catalog_rules=_catalog(db_client),
                meal_fetcher=custom_fetcher,
                plan_date=today_iso,
                recent_food_ids=recent_food_ids,
                rotation_seed=f"{user_id}:{today_iso}",
            )
        else:
            fresh_result = run_inference_engine(
                profile_input,
                catalog_rules=_catalog(db_client),
                meal_fetcher=fetch_filtered_meals,
                client=db_client,
                plan_date=today_iso,
                recent_food_ids=recent_food_ids,
                rotation_seed=f"{user_id}:{today_iso}",
            )
        created = _persist_plan_and_inference(
            user_id,
            fresh_result,
            db_client,
            plan_date=today_iso,
            force_regenerate=False,
        )
        if _is_live_client(db_client) and (created or {}).get("meal_plan_id") is not None:
            sig = _profile_signature(
                profile, conditions, allergies, plan_date=today_iso
            )
            with _INFERENCE_CACHE_LOCK:
                _INFERENCE_CACHE[user_id] = (
                    sig,
                    time.monotonic() + _INFERENCE_CACHE_TTL_SECONDS,
                    fresh_result,
                )
        return created, fresh_result

    if include_plan and _needs_regeneration(active_plan):
        if _is_live_client(db_client):
            with _IDEMPOTENCY_LOCK:
                plan_locks = current_app.extensions.setdefault(
                    "nutrisync_plan_gen_locks", {}
                )
                user_lock = plan_locks.get(user_id)
                if user_lock is None:
                    user_lock = threading.Lock()
                    plan_locks[user_id] = user_lock

            with user_lock:
                latest_today = fetch_meal_plan(
                    user_id, plan_date=today_iso, client=db_client
                )
                if not _is_valid_active_plan(latest_today, today_iso):
                    latest_today = _find_active_plan_in_history(
                        _ensure_history_loaded(), today_iso
                    )
                if _needs_regeneration(latest_today):
                    active_plan, result = _generate_today_plan()
                else:
                    active_plan = latest_today
        else:
            existing_from_history = _find_active_plan_in_history(
                _ensure_history_loaded(), today_iso
            )
            if existing_from_history is not None:
                active_plan = existing_from_history
            else:
                active_plan, result = _generate_today_plan()

    if include_plan:
        plan_slots, planned_totals, completed_count = _build_plan_slots_and_totals(
            active_plan,
            result,
            db_client,
            include_substitutes=include_substitutes,
            all_foods=results.get("foods"),
            all_substitutes=results.get("substitutes"),
        )
    else:
        plan_slots = []
        planned_totals = {"calories": 0.0, "carbs_g": 0.0, "protein_g": 0.0, "fat_g": 0.0}
        completed_count = 0

    water_logs = results.get("water_logs") or []
    water_ml = sum(int(w.get("volume_ml", 0)) for w in water_logs)
    water_target_ml = int(
        round((result.nutrient_targets.water_target_l if result.nutrient_targets else 2.5) * 1000)
        if result.nutrient_targets
        else ((active_plan or {}).get("water_target_ml") or 2500)
    )
    hydration_pct = min(100, round((water_ml / max(1, water_target_ml)) * 100))

    step_logs = results.get("step_logs") or []

    name_parts = [p for p in str(user.get("full_name", "NS")).split() if p]
    initials = "".join(p[0].upper() for p in name_parts[:2]) or "NS"

    ctx: dict[str, Any] = {
        "user": user,
        "initials": initials,
        "profile": profile,
        "conditions": conditions,
        "allergies": allergies,
        "result": result,
        "active_plan": active_plan,
        "plan_slots": plan_slots,
        "planned_totals": planned_totals,
        "completed_count": completed_count,
        "water_ml": water_ml,
        "water_target_ml": water_target_ml,
        "hydration_pct": hydration_pct,
        "weight_week": results.get("weight_week"),
        "step_logs": list(reversed(step_logs)),
        "today_iso": today_iso,
        "disclaimer": MEDICAL_DISCLAIMER,
    }
    if include_calendar_logs:
        ctx["history"] = results.get("history") or []
    if include_rules_audit:
        ctx["catalog_rules_raw"] = _catalog(db_client)
        ctx["inference_runs_raw"] = results.get("inference_runs") or []
    return ctx


# ----------------------------------------------------------------------------
# Authentication & 3-Step Onboarding Routes
# ----------------------------------------------------------------------------


@main_bp.get("/")
def index():
    """Redirect authenticated users to Dashboard, or render Landing Page."""
    if session.get("user_id") is not None:
        return redirect(url_for("main.dashboard"))
    return render_template(
        "landing.html",
        disclaimer=MEDICAL_DISCLAIMER,
    )


@main_bp.get("/auth")
def auth():
    """Render sign-in and 3-step onboarding screen."""
    if session.get("user_id") is not None:
        return redirect(url_for("main.dashboard"))
    return render_template(
        "auth.html",
        mode=request.args.get("mode", "login"),
        selected_diet=request.args.get("diet", "Balanced"),
        genders=VALID_GENDERS,
        activity_levels=tuple(ACTIVITY_PROFILES.keys()),
        diet_types=VALID_DIET_TYPES,
        chronic_diseases=VALID_CHRONIC_DISEASES,
        allergies=VALID_ALLERGIES,
        disclaimer=MEDICAL_DISCLAIMER,
    )

_EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._%+-]{0,62}[A-Za-z0-9])?@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)

def _validate_email_address(raw_email: str | None) -> tuple[bool, str, str]:
    """Validate email format, rejecting empty strings, spaces, and invalid syntax."""
    if raw_email is None or raw_email == "":
        return False, "", "Email address is required."
    if any(ch.isspace() for ch in raw_email):
        return False, "", "Email address must not contain spaces."
    normalized = raw_email.lower()
    if ".." in normalized or not _EMAIL_REGEX.match(normalized):
        return (
            False,
            "",
            "Please enter a valid email address (e.g. user@gmail.com or user@uitm.edu.my).",
        )
    return True, normalized, ""


def _validate_strong_password(
    password: str | None,
    *,
    email: str = "",
    full_name: str = "",
) -> tuple[bool, list[str]]:
    """Enforce practical 8-character password rules during registration and password reset."""
    errors: list[str] = []
    if not password:
        return False, ["Password is required."]
    if any(ch.isspace() for ch in password):
        errors.append("Password must not contain spaces.")
    if len(password) < 8:
        errors.append("Password must be at least 8 characters long.")
    if not re.search(r"[A-Z]", password):
        errors.append("Password must include at least one uppercase letter.")
    if not re.search(r"[a-z]", password):
        errors.append("Password must include at least one lowercase letter.")
    if not re.search(r"[0-9]", password):
        errors.append("Password must include at least one number.")
    if not re.search(r"[^A-Za-z0-9\s]", password):
        errors.append("Password must include at least one special character.")

    return len(errors) == 0, errors


def _auth_template_context(**extra: Any) -> dict[str, Any]:
    """Return shared template context for auth.html."""
    ctx: dict[str, Any] = {
        "mode": "login",
        "selected_diet": "Balanced",
        "genders": VALID_GENDERS,
        "activity_levels": tuple(ACTIVITY_PROFILES.keys()),
        "diet_types": VALID_DIET_TYPES,
        "chronic_diseases": VALID_CHRONIC_DISEASES,
        "allergies": VALID_ALLERGIES,
        "disclaimer": MEDICAL_DISCLAIMER,
    }
    ctx.update(extra)
    return ctx


def _set_user_password_hash(user_id: int, password_hash: str, db_client: Any) -> None:
    """Update public.users.password_hash without modifying or deleting user data."""
    try:
        from app.db.supabase_client import update_user_password_hash

        update_user_password_hash(user_id, password_hash, client=db_client)
        return
    except ImportError:
        pass
    db_client.table("users").update({"password_hash": password_hash}).eq(
        "user_id", user_id
    ).execute()


@main_bp.post("/auth/check-email")
def auth_check_email():
    """JSON endpoint to check email syntax and Supabase availability during signup."""
    payload = _get_request_payload()
    raw_email = payload.get("email")
    ok, normalized, err_msg = _validate_email_address(
        str(raw_email) if raw_email is not None else ""
    )
    if not ok:
        return jsonify({"ok": True, "available": False, "message": err_msg}), 200

    db_client = _get_db_client()
    existing = fetch_user_by_email(normalized, client=db_client)
    if existing is not None:
        return (
            jsonify(
                {
                    "ok": True,
                    "available": False,
                    "message": "This email is already registered. Please sign in instead.",
                }
            ),
            200,
        )
    return jsonify({"ok": True, "available": True, "message": ""}), 200


@main_bp.post("/auth/login")
def auth_login():
    """Sign in using verified Werkzeug password hash against ``public.users``."""
    raw_email = request.form.get("email")
    password = request.form.get("password") or ""

    email_ok, email, email_err = _validate_email_address(raw_email)
    if not email_ok or not password:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    login_email=(raw_email or "").strip(),
                    login_error=email_err or "Please enter your password.",
                ),
            ),
            400,
        )

    db_client = _get_db_client()
    user = fetch_user_by_email(email, client=db_client)
    if user is None:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    login_email=email,
                    login_error="Invalid email or password. Please check your credentials and try again.",
                ),
            ),
            401,
        )

    stored_hash = str(user.get("password_hash") or "")
    # Legacy accounts created before Werkzeug hashing must set a new strong password
    if not stored_hash or stored_hash.startswith("proto:"):
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    login_email=email,
                    reset_email=email,
                    show_reset=True,
                    login_error=(
                        "Your account requires a security password update. "
                        "Please set a new strong password below to preserve all your saved data."
                    ),
                ),
            ),
            401,
        )

    if not check_password_hash(stored_hash, password):
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    login_email=email,
                    login_error="Invalid email or password. Please check your credentials and try again.",
                ),
            ),
            401,
        )

    session["user_id"] = int(user["user_id"])
    return redirect(url_for("main.dashboard"))


@main_bp.post("/auth/reset-password")
def auth_reset_password():
    """Non-destructively upgrade/reset an existing account's password hash."""
    raw_email = request.form.get("email")
    new_password = request.form.get("new_password") or ""
    confirm_password = request.form.get("confirm_password") or ""

    email_ok, email, email_err = _validate_email_address(raw_email)
    if not email_ok:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    show_reset=True,
                    reset_email=(raw_email or "").strip(),
                    reset_error=email_err,
                ),
            ),
            400,
        )

    db_client = _get_db_client()
    user = fetch_user_by_email(email, client=db_client)
    if user is None:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    show_reset=True,
                    reset_email=email,
                    reset_error="No account was found for that email address.",
                ),
            ),
            404,
        )

    pw_ok, pw_errors = _validate_strong_password(
        new_password,
        email=email,
        full_name=str(user.get("full_name") or ""),
    )
    if not pw_ok:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    show_reset=True,
                    reset_email=email,
                    reset_error=pw_errors[0],
                ),
            ),
            400,
        )

    if new_password != confirm_password:
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="login",
                    show_reset=True,
                    reset_email=email,
                    reset_error="New password and confirm password do not match.",
                ),
            ),
            400,
        )

    hashed = generate_password_hash(new_password)
    _set_user_password_hash(int(user["user_id"]), hashed, db_client)
    session["user_id"] = int(user["user_id"])
    return redirect(url_for("main.dashboard"))


@main_bp.post("/auth/signup")
def auth_signup():
    """3-step onboarding registration wired to Supabase + 10-layer engine."""
    db_client = _get_db_client()
    full_name = (request.form.get("full_name") or "").strip()
    raw_email = request.form.get("email")
    password = request.form.get("password") or ""
    confirm_password = request.form.get("confirm_password") or ""

    form_snapshot = {
        "full_name": full_name,
        "email": (raw_email or "").strip(),
        "age": request.form.get("age") or 29,
        "gender": request.form.get("gender") or "Female",
        "height_cm": request.form.get("height_cm") or 165,
        "starting_weight_kg": request.form.get("starting_weight_kg") or 68,
        "target_weight_kg": request.form.get("target_weight_kg") or 60,
        "activity_level": request.form.get("activity_level") or "Moderately Active",
        "health_goal": request.form.get("health_goal") or "",
        "diet_type": request.form.get("diet_type") or "Balanced",
        "chronic_diseases": request.form.getlist("chronic_diseases"),
        "allergies": request.form.getlist("allergies"),
    }

    def _signup_error(message: str, status_code: int = 400):
        return (
            render_template(
                "auth.html",
                **_auth_template_context(
                    mode="signup",
                    signup_error=message,
                    form_data=form_snapshot,
                ),
            ),
            status_code,
        )

    if not full_name:
        return _signup_error("Please enter your full name.")

    email_ok, email, email_err = _validate_email_address(raw_email)
    if not email_ok:
        return _signup_error(email_err)

    pw_ok, pw_errors = _validate_strong_password(
        password, email=email, full_name=full_name
    )
    if not pw_ok:
        return _signup_error(pw_errors[0])

    if password != confirm_password:
        return _signup_error("Passwords do not match. Please re-enter both password fields.")

    existing = fetch_user_by_email(email, client=db_client)
    if existing is not None:
        return _signup_error(
            "An account with this email already exists. Please sign in instead.",
            status_code=409,
        )

    try:
        age = int(request.form.get("age") or 0)
        weight_kg = float(request.form.get("starting_weight_kg") or 0)
        target_weight_kg = float(request.form.get("target_weight_kg") or weight_kg)
        height_cm = float(request.form.get("height_cm") or 0)
        gender = request.form.get("gender") or "Female"
        activity_level = request.form.get("activity_level") or "Moderately Active"
        goal = request.form.get("health_goal") or None
        diet_type = request.form.get("diet_type") or "Balanced"
        diseases = request.form.getlist("chronic_diseases")
        allergies = request.form.getlist("allergies")

        profile_input = UserProfileInput(
            age=age,
            gender=gender,
            weight_kg=weight_kg,
            height_cm=height_cm,
            activity_level=activity_level,
            goal=goal,
            diet_type=diet_type,
            chronic_diseases=[d for d in diseases if d != "None"],
            allergies=[a for a in allergies if a != "None"],
        )
    except (TypeError, ValueError) as exc:
        return _signup_error(str(exc))

    result = _run_engine(profile_input, db_client)
    if result.access == "Denied":
        return (
            render_template(
                "access_denied.html",
                result=result,
                disclaimer=result.disclaimer,
            ),
            200,
        )

    password_hash = generate_password_hash(password)
    user = create_user(full_name, email, password_hash, client=db_client)
    user_id = int(user["user_id"])

    upsert_user_profile(
        user_id,
        {
            "age": profile_input.age,
            "gender": profile_input.gender,
            "height_cm": profile_input.height_cm,
            "starting_weight_kg": profile_input.weight_kg,
            "current_weight_kg": profile_input.weight_kg,
            "target_weight_kg": target_weight_kg,
            "activity_level": profile_input.activity_level,
            "health_goal": result.effective_goal,
            "diet_type": profile_input.diet_type,
        },
        client=db_client,
    )
    sync_user_medical_conditions(user_id, profile_input.chronic_diseases, client=db_client)
    sync_user_allergies(user_id, profile_input.allergies, client=db_client)
    _invalidate_user_inference_cache(user_id)
    log_weight(user_id, profile_input.weight_kg, client=db_client)
    _persist_plan_and_inference(user_id, result, db_client)

    session["user_id"] = user_id
    return redirect(url_for("main.dashboard"))


@main_bp.route("/auth/logout", methods=["GET", "POST"])
def auth_logout():
    """Sign out and return to the Auth screen."""
    session.pop("user_id", None)
    return redirect(url_for("main.index"))


# ----------------------------------------------------------------------------
# Main Application Views (Dashboard, Calendar, Meal Plan, Rules, Edit Profile)
# ----------------------------------------------------------------------------

@main_bp.before_request
def require_login():
    public_routes = {
        "main.index",
        "main.auth",
        "main.auth_login",
        "main.auth_signup",
        "main.auth_check_email",
        "main.auth_reset_password",
        "main.health",
    }

    if request.endpoint in public_routes:
        return None

    if session.get("user_id") is None:
        if _wants_json():
            return jsonify({
                "ok": False,
                "error": "Please sign in first."
            }), 401

        return redirect(url_for("main.auth"))


def _require_user_id() -> int:
    return int(session["user_id"])

@main_bp.get("/dashboard")
def dashboard():
    """Clinical Nutrition Dashboard."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    ctx = _load_workspace(
        user_id,
        db_client,
        include_plan=True,
        include_substitutes=False,
        include_water=True,
        include_calendar_logs=False,
    )
    return render_template("dashboard.html", active_page="dashboard", **ctx)

@main_bp.get("/calendar")
def calendar():
    """Meal History, Completion Toggles, Weight Trajectory & Step Calendar."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    ctx = _load_workspace(
        user_id,
        db_client,
        include_plan=True,
        include_substitutes=False,
        include_water=False,
        include_calendar_logs=True,
        weight_end=request.args.get("weight_end") or request.args.get("date"),
    )

    history = ctx.pop("history", [])
    today_iso = ctx.pop("today_iso", None) or _kl_today_iso()
    today_obj = date.fromisoformat(today_iso)

    raw_selected = (request.args.get("date") or "").strip()
    try:
        selected_date_obj = date.fromisoformat(raw_selected) if raw_selected else today_obj
    except ValueError:
        selected_date_obj = today_obj
    selected_date = selected_date_obj.isoformat()

    # Deduplicate meal plan history by normalized plan_date (prefer Active, highest meal_plan_id)
    plans_by_date: dict[str, dict[str, Any]] = {}
    for plan in history:
        p_date = _normalize_plan_date(plan.get("plan_date"))
        if not p_date:
            continue
        existing = plans_by_date.get(p_date)
        if existing is None:
            plans_by_date[p_date] = plan
        else:
            existing_active = _is_active_plan_status(existing.get("plan_status"))
            current_active = _is_active_plan_status(plan.get("plan_status"))
            if (current_active and not existing_active) or (
                current_active == existing_active
                and int(plan.get("meal_plan_id") or 0)
                > int(existing.get("meal_plan_id") or 0)
            ):
                plans_by_date[p_date] = plan

    active_plan = ctx.get("active_plan")
    active_plan_date = _normalize_plan_date((active_plan or {}).get("plan_date"))

    # For today (Asia/Kuala_Lumpur), keep the exact plan loaded/generated by _load_workspace()
    # so Dashboard, Meal Plan, and Progress & Activity always stay in sync.
    # For historical dates, query that exact date and fall back to deduplicated history
    # so archived plans and completion states are preserved.
    if selected_date == today_iso:
        if not _is_valid_active_plan(active_plan, today_iso):
            selected_plan = fetch_meal_plan(
                user_id, plan_date=today_iso, client=db_client
            )
            if not _is_valid_active_plan(selected_plan, today_iso):
                selected_plan = _find_active_plan_in_history(history, today_iso)
            slots, totals, completed = _build_plan_slots_and_totals(
                selected_plan, ctx["result"], db_client
            )
            ctx.update(
                active_plan=selected_plan,
                plan_slots=slots,
                planned_totals=totals,
                completed_count=completed,
            )
    elif selected_date != active_plan_date:
        selected_plan = fetch_meal_plan(
            user_id, plan_date=selected_date, client=db_client
        )
        if (
            selected_plan is not None
            and _normalize_plan_date(selected_plan.get("plan_date")) != selected_date
        ):
            selected_plan = None
        if selected_plan is None:
            selected_plan = plans_by_date.get(selected_date)
        slots, totals, completed = _build_plan_slots_and_totals(
            selected_plan, ctx["result"], db_client
        )
        ctx.update(
            active_plan=selected_plan,
            plan_slots=slots,
            planned_totals=totals,
            completed_count=completed,
        )

    resolved_plan_date = _normalize_plan_date((ctx.get("active_plan") or {}).get("plan_date"))
    if ctx.get("active_plan") and resolved_plan_date == selected_date:
        plans_by_date[selected_date] = ctx["active_plan"]

    steps_by_date = {str(s["log_date"]): s for s in ctx["step_logs"] if s.get("log_date")}

    # Build 7 consecutive days ending on selected_date
    week_start = selected_date_obj - timedelta(days=6)
    calendar_days: list[dict[str, Any]] = []
    for offset in range(7):
        day_obj = week_start + timedelta(days=offset)
        day_iso = day_obj.isoformat()

        day_plan = plans_by_date.get(day_iso)
        has_plan = day_plan is not None
        if day_iso == selected_date and ctx.get("plan_slots"):
            total_items = len(ctx["plan_slots"])
            done_items = int(ctx.get("completed_count", 0))
            has_plan = total_items > 0
        elif day_plan is not None:
            items = day_plan.get("items") or []
            total_items = len(items)
            done_items = sum(1 for it in items if it.get("is_completed"))
        else:
            total_items = 0
            done_items = 0

        adherence_pct = round((done_items / total_items) * 100) if total_items > 0 else 0

        step_row = steps_by_date.get(day_iso)
        has_steps = step_row is not None
        step_count = int(step_row.get("step_count") or 0) if has_steps else 0
        step_goal = int(step_row.get("step_goal") or 8000) if has_steps else 8000

        calendar_days.append(
            {
                "date": day_iso,
                "weekday_short": day_obj.strftime("%a"),
                "weekday_initial": day_obj.strftime("%a")[0],
                "day_num": day_obj.day,
                "has_plan": has_plan,
                "total_items": total_items,
                "done_items": done_items,
                "adherence_pct": adherence_pct,
                "has_steps": has_steps,
                "step_count": step_count,
                "step_goal": step_goal,
            }
        )

    selected_step_row = steps_by_date.get(selected_date)
    latest_steps = {
        "step_count": int(selected_step_row.get("step_count") or 0) if selected_step_row else 0,
        "step_goal": int(selected_step_row.get("step_goal") or 8000) if selected_step_row else 8000,
        "has_record": selected_step_row is not None,
    }

    if week_start.month == selected_date_obj.month:
        week_range_label = f"{week_start.day} – {selected_date_obj.day} {selected_date_obj.strftime('%b')}"
    else:
        week_range_label = f"{week_start.day} {week_start.strftime('%b')} – {selected_date_obj.day} {selected_date_obj.strftime('%b')}"

    prev_week_date = (selected_date_obj - timedelta(days=7)).isoformat()
    next_week_candidate = selected_date_obj + timedelta(days=7)
    can_next_week = selected_date_obj < today_obj
    next_week_date = min(next_week_candidate, today_obj).isoformat()
    selected_date_label = f"{selected_date_obj.day} {selected_date_obj.strftime('%b %Y')}"

    return render_template(
        "calendar.html",
        active_page="calendar",
        history=list(plans_by_date.values()),
        calendar_days=calendar_days,
        selected_date=selected_date,
        selected_date_label=selected_date_label,
        week_range_label=week_range_label,
        prev_week_date=prev_week_date,
        next_week_date=next_week_date,
        can_next_week=can_next_week,
        today_iso=today_iso,
        steps_by_date=steps_by_date,
        latest_steps=latest_steps,
        **ctx,
    )


@main_bp.get("/meal-plan")
def meal_plan():
    """Personalized Meal Plan & Food Substitute Swaps."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    ctx = _load_workspace(
        user_id,
        db_client,
        include_plan=True,
        include_substitutes=True,
        include_water=False,
        include_calendar_logs=False,
    )
    return render_template("meal_plan.html", active_page="meal-plan", **ctx)


@main_bp.get("/rules")
def rules():
    """61-Rule Explanation Engine (Layers 1–10 Audit)."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    ctx = _load_workspace(
        user_id,
        db_client,
        include_plan=False,
        include_substitutes=False,
        include_water=False,
        include_calendar_logs=False,
        include_rules_audit=True,
    )

    catalog_rules = ctx.pop("catalog_rules_raw", [])
    runs = ctx.pop("inference_runs_raw", [])
    latest_run = runs[0] if runs else None
    enriched_rules = build_rule_evaluations_and_catalog(ctx["result"], catalog_rules)

    return render_template(
        "rules.html",
        active_page="rules",
        catalog_rules=enriched_rules,
        latest_run=latest_run,
        fired_total=sum(1 for r in enriched_rules if r["is_fired"]),
        **ctx,
    )


@main_bp.route("/profile", methods=["GET", "POST"])
def profile():
    """Edit Clinical Profile and recalculate 10-layer engine + Supabase plan."""
    db_client = _get_db_client()
    user_id = _require_user_id()

    if request.method == "POST":
        try:
            age = int(request.form.get("age") or 0)
            weight_kg = float(request.form.get("current_weight_kg") or 0)
            target_weight_kg = float(request.form.get("target_weight_kg") or weight_kg)
            height_cm = float(request.form.get("height_cm") or 0)
            gender = request.form.get("gender") or "Female"
            activity_level = request.form.get("activity_level") or "Moderately Active"
            goal = request.form.get("health_goal") or None
            diet_type = request.form.get("diet_type") or "Balanced"
            diseases = request.form.getlist("chronic_diseases")
            allergies = request.form.getlist("allergies")

            profile_input = UserProfileInput(
                age=age,
                gender=gender,
                weight_kg=weight_kg,
                height_cm=height_cm,
                activity_level=activity_level,
                goal=goal,
                diet_type=diet_type,
                chronic_diseases=[d for d in diseases if d != "None"],
                allergies=[a for a in allergies if a != "None"],
            )
        except (TypeError, ValueError) as exc:
            ctx = _load_workspace(
                user_id,
                db_client,
                include_plan=False,
                include_substitutes=False,
                include_water=False,
                include_calendar_logs=False,
            )
            return (
                render_template(
                    "edit_profile.html",
                    active_page="profile",
                    error_message=str(exc),
                    genders=VALID_GENDERS,
                    activity_levels=tuple(ACTIVITY_PROFILES.keys()),
                    diet_types=VALID_DIET_TYPES,
                    disease_options=VALID_CHRONIC_DISEASES,
                    allergy_options=VALID_ALLERGIES,
                    **ctx,
                ),
                400,
            )

        result = _run_engine(profile_input, db_client)
        if result.access == "Denied":
            return (
                render_template(
                    "access_denied.html",
                    result=result,
                    disclaimer=result.disclaimer,
                ),
                200,
            )

        previous = fetch_user_profile(user_id, client=db_client) or {}
        previous_weight = previous.get("current_weight_kg")
        weight_changed = previous_weight is None or float(previous_weight) != profile_input.weight_kg
        edit_date = _kl_today_iso()
        upsert_user_profile(
            user_id,
            {
                "age": profile_input.age,
                "gender": profile_input.gender,
                "height_cm": profile_input.height_cm,
                # Keep the original signup weight on profile edits.
                "current_weight_kg": profile_input.weight_kg,
                "target_weight_kg": target_weight_kg,
                "activity_level": profile_input.activity_level,
                "health_goal": result.effective_goal,
                "diet_type": profile_input.diet_type,
            },
            client=db_client,
        )
        if weight_changed:
            # Same daily snapshot as Progress & Activity; keep the signup baseline.
            log_weight(user_id, profile_input.weight_kg, log_date=edit_date, client=db_client)
        sync_user_medical_conditions(user_id, profile_input.chronic_diseases, client=db_client)
        sync_user_allergies(user_id, profile_input.allergies, client=db_client)
        _invalidate_user_inference_cache(user_id)
        _persist_plan_and_inference(
            user_id, result, db_client, force_regenerate=True
        )
        return redirect(url_for("main.dashboard"))

    ctx = _load_workspace(
        user_id,
        db_client,
        include_plan=False,
        include_substitutes=False,
        include_water=False,
        include_calendar_logs=False,
    )
    return render_template(
        "edit_profile.html",
        active_page="profile",
        genders=VALID_GENDERS,
        activity_levels=tuple(ACTIVITY_PROFILES.keys()),
        diet_types=VALID_DIET_TYPES,
        disease_options=VALID_CHRONIC_DISEASES,
        allergy_options=VALID_ALLERGIES,
        **ctx,
    )


# ----------------------------------------------------------------------------
# Interactive Supabase Action Endpoints (Water, Weight, Steps, Meals, Swaps)
# ----------------------------------------------------------------------------


def _get_user_active_constraints(user_id: int, db_client: Any) -> dict[str, Any]:
    catalog = _catalog(db_client)
    if _is_live_client(db_client):
        with _INFERENCE_CACHE_LOCK:
            entry = _INFERENCE_CACHE.get(user_id)
            if entry is not None:
                _, expires_at, cached_result = entry
                if time.monotonic() < expires_at and _same_rules(cached_result, catalog):
                    return dict(cached_result.active_constraints)

    profile = fetch_user_profile(user_id, client=db_client) or {
        "user_id": user_id,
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
    conditions = [
        c["condition_name"]
        for c in fetch_user_medical_conditions(user_id, client=db_client)
    ]
    allergies = [
        a["allergy_name"] for a in fetch_user_allergies(user_id, client=db_client)
    ]
    result = _run_engine_cached(user_id, profile, conditions, allergies, db_client)
    return dict(result.active_constraints)


def _build_meal_update_json(
    user_id: int,
    meal_item_id: int,
    db_client: Any,
    *,
    changed: bool = True,
    message: str | None = None,
    plan_date: str | None = None,
    preloaded_result: Any = None,
) -> dict[str, Any]:
    """Build lightweight JSON payload after a meal swap or cycle."""
    effective_date = _normalize_plan_date(plan_date) or _kl_today_iso()
    active_plan = fetch_meal_plan(
        user_id, plan_date=effective_date, client=db_client
    )
    if not _is_valid_active_plan(active_plan, effective_date):
        return {
            "ok": False,
            "meal_item_id": meal_item_id,
            "plan_date": effective_date,
            "error": "Today's active meal plan could not be found. Please refresh the page.",
        }

    if preloaded_result is not None:
        result = preloaded_result
    else:
        profile = fetch_user_profile(user_id, client=db_client)
        if profile is None:
            return {
                "ok": False,
                "meal_item_id": meal_item_id,
                "plan_date": effective_date,
                "error": "Unable to load your profile. Please refresh or update your profile.",
            }
        conditions = [
            c["condition_name"]
            for c in (fetch_user_medical_conditions(user_id, client=db_client) or [])
        ]
        allergies = [
            a["allergy_name"]
            for a in (fetch_user_allergies(user_id, client=db_client) or [])
        ]
        result = _run_engine_cached(
            user_id, profile, conditions, allergies, db_client, plan_date=effective_date
        )

    plan_slots, planned_totals, completed_count = _build_plan_slots_and_totals(
        active_plan, result, db_client, include_substitutes=True
    )
    updated_slot: dict[str, Any] | None = None
    for slot in plan_slots:
        raw_sid = slot.get("meal_item_id")
        if raw_sid is None:
            continue
        try:
            if int(raw_sid) == int(meal_item_id):
                updated_slot = slot
                break
        except (TypeError, ValueError):
            continue

    if updated_slot is None:
        return {
            "ok": False,
            "meal_item_id": meal_item_id,
            "meal_plan_id": active_plan.get("meal_plan_id"),
            "plan_date": effective_date,
            "error": "Meal item not found in today's active meal plan. Please refresh the page.",
        }

    total_items = len(plan_slots)
    adherence_pct = (
        round((completed_count / total_items) * 100) if total_items > 0 else 0
    )
    body: dict[str, Any] = {
        "ok": True,
        "changed": changed,
        "meal_item_id": meal_item_id,
        "meal_plan_id": active_plan.get("meal_plan_id"),
        "plan_date": effective_date,
        "food_id": updated_slot.get("food_id"),
        "is_completed": bool(updated_slot.get("is_completed", False)),
        "completed_at": updated_slot.get("completed_at"),
        "slot": updated_slot,
        "planned_totals": planned_totals,
        "completed_count": completed_count,
        "done_items": completed_count,
        "total_items": total_items,
        "adherence_pct": adherence_pct,
        "target_calories": float(result.target_calories or 2000.0),
        "nutrient_targets": (
            {
                "carbs_target_g": result.nutrient_targets.carbs_target_g,
                "protein_target_g": result.nutrient_targets.protein_target_g,
                "fat_target_g": result.nutrient_targets.fat_target_g,
            }
            if result.nutrient_targets
            else None
        ),
    }
    if message:
        body["message"] = message
    return body


@main_bp.post("/water/add")
def water_add():
    """Log +250ml or +500ml water intake into ``water_logs``."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    try:
        volume_ml = int(payload.get("volume_ml") or 250)
    except (TypeError, ValueError):
        if wants_json:
            return jsonify({"ok": False, "error": "Invalid water volume."}), 400
        return redirect(url_for("main.dashboard"))

    if volume_ml <= 0 or volume_ml > 5000:
        if wants_json:
            return jsonify({"ok": False, "error": "Water volume must be between 1 and 5,000 mL."}), 400
        return redirect(url_for("main.dashboard"))

    def _op():
        try:
            row = log_water(user_id, volume_ml, client=db_client)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Unable to save water intake to database."}, 500
        return {"ok": True, "volume_ml": volume_ml, "water_log": row}, 200

    body, status = _run_idempotent(user_id, "water_add", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    return redirect(url_for("main.dashboard"))


@main_bp.post("/water/reset")
def water_reset():
    """Reset today's water logs for the current user."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    try:
        from zoneinfo import ZoneInfo

        kl_tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:  # noqa: BLE001
        kl_tz = timezone(timedelta(hours=8))
    today_iso = datetime.now(kl_tz).date().isoformat()

    def _op():
        try:
            reset_user_water_logs(user_id, client=db_client, log_date=today_iso)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Unable to reset water logs in database."}, 500
        return {"ok": True, "water_ml": 0}, 200

    body, status = _run_idempotent(user_id, "water_reset", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    return redirect(url_for("main.dashboard"))


@main_bp.post("/weight/log")
def weight_log():
    """Log body weight into ``weight_logs`` and update ``user_profiles``."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    try:
        weight_kg = float(payload.get("weight_kg") or 0)
    except (TypeError, ValueError):
        weight_kg = 0.0

    if not (30.0 <= weight_kg <= 300.0):
        if wants_json:
            return jsonify({"ok": False, "error": "Weight must be between 30.0 and 300.0 kg."}), 400
        return redirect(url_for("main.calendar"))

    def _op():
        try:
            existing = fetch_user_profile(user_id, client=db_client) or {}
            previous_weight = existing.get("current_weight_kg")
            entry = log_weight(user_id, weight_kg, client=db_client)
            if previous_weight is not None and float(previous_weight) == weight_kg:
                # A check-in for the same weight must not replace today's meals.
                return {"ok": True, "weight_kg": weight_kg, "log_entry": entry}, 200
            updated_profile = None
            try:
                updated_profile = upsert_user_profile(
                    user_id, {"current_weight_kg": weight_kg}, client=db_client
                )
            except ValueError as exc:
                if not wants_json:
                    flash(str(exc), "warning")
            _invalidate_user_inference_cache(user_id)

            if updated_profile:
                conditions = [
                    c["condition_name"]
                    for c in fetch_user_medical_conditions(user_id, client=db_client)
                ]
                allergies = [
                    a["allergy_name"]
                    for a in fetch_user_allergies(user_id, client=db_client)
                ]
                refreshed_result = _run_engine_cached(
                    user_id, updated_profile, conditions, allergies, db_client
                )
                if refreshed_result.access == "Granted":
                    _persist_plan_and_inference(
                        user_id,
                        refreshed_result,
                        db_client,
                        force_regenerate=True,
                    )
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "Unable to save weight log to database."}, 500
        return {"ok": True, "weight_kg": weight_kg, "log_entry": entry}, 200

    body, status = _run_idempotent(user_id, "weight_log", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    return redirect(url_for("main.calendar"))

@main_bp.post("/steps/log")
def steps_log():
    """Edit/set the daily step total for a single Asia/Kuala_Lumpur date in ``step_logs``."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    try:
        from zoneinfo import ZoneInfo

        kl_tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:  # noqa: BLE001
        kl_tz = timezone(timedelta(hours=8))
    today_iso = datetime.now(kl_tz).date().isoformat()

    raw_date = str(payload.get("log_date") or "").strip()
    if raw_date:
        try:
            log_date = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            if wants_json:
                return (
                    jsonify({"ok": False, "error": "Invalid date format. Use YYYY-MM-DD."}),
                    400,
                )
            return redirect(url_for("main.calendar"))
    else:
        log_date = today_iso

    raw_steps = payload.get("step_count")
    try:
        if raw_steps is None or isinstance(raw_steps, bool):
            raise ValueError("Missing step count")
        if isinstance(raw_steps, float):
            if not raw_steps.is_integer():
                raise ValueError("Non-integer step count")
            step_count = int(raw_steps)
        else:
            raw_str = str(raw_steps).strip()
            if not raw_str:
                raise ValueError("Empty step count")
            step_count = int(raw_str)
        if step_count < 0:
            raise ValueError("Negative step count")
    except (TypeError, ValueError):
        if wants_json:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "Please enter a non-negative whole number of steps.",
                    }
                ),
                400,
            )
        return redirect(url_for("main.calendar", date=log_date))

    def _op():
        with _IDEMPOTENCY_LOCK:
            step_locks = current_app.extensions.setdefault("nutrisync_step_locks", {})
            lock_key = (user_id, log_date)
            step_lock = step_locks.get(lock_key)
            if step_lock is None:
                step_lock = threading.Lock()
                step_locks[lock_key] = step_lock

        try:
            with step_lock:
                existing_rows = (
                    db_client.table("step_logs")
                    .select("step_log_id,step_goal")
                    .eq("user_id", user_id)
                    .eq("log_date", log_date)
                    .order("step_log_id", desc=True)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                step_goal = 8000
                if existing_rows and existing_rows[0].get("step_goal") is not None:
                    try:
                        parsed_goal = int(existing_rows[0]["step_goal"])
                        if parsed_goal > 0:
                            step_goal = parsed_goal
                    except (TypeError, ValueError):
                        step_goal = 8000

                entry = log_steps(
                    user_id,
                    step_count,
                    step_goal=step_goal,
                    log_date=log_date,
                    client=db_client,
                )
        except Exception as exc:  # noqa: BLE001
            current_app.logger.error(
                "Step save failed: %s (code=%s, message=%s)",
                type(exc).__name__,
                getattr(exc, "code", "n/a"),
                getattr(
                    exc,
                    "message",
                    str(exc)
                    if type(exc) is RuntimeError
                    else "Check database configuration or connectivity",
                ),
            )
            return {"ok": False, "error": "Unable to save step count to database."}, 500

        saved_steps = (
            int(entry["step_count"])
            if entry and entry.get("step_count") is not None
            else step_count
        )
        saved_goal = (
            int(entry["step_goal"])
            if entry and entry.get("step_goal") is not None and int(entry["step_goal"]) > 0
            else step_goal
        )
        step_pct = min(100, round((saved_steps / saved_goal) * 100))
        return {
            "ok": True,
            "step_count": saved_steps,
            "step_goal": saved_goal,
            "step_pct": step_pct,
            "log_date": log_date,
            "log_entry": entry,
        }, 200

    body, status = _run_idempotent(user_id, "steps_log", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    return redirect(url_for("main.calendar", date=log_date))


@main_bp.post("/steps/add")
def steps_add():
    """Add steps to the latest saved database total for a single Asia/Kuala_Lumpur date."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    try:
        from zoneinfo import ZoneInfo

        kl_tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:  # noqa: BLE001
        kl_tz = timezone(timedelta(hours=8))
    today_iso = datetime.now(kl_tz).date().isoformat()

    raw_date = str(payload.get("log_date") or "").strip()
    if raw_date:
        try:
            log_date = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            if wants_json:
                return (
                    jsonify({"ok": False, "error": "Invalid date format. Use YYYY-MM-DD."}),
                    400,
                )
            return redirect(url_for("main.calendar"))
    else:
        log_date = today_iso

    # Always ignore client-sent current_steps/target_steps so calculations rely
    # exclusively on the saved Supabase step_logs row.
    if "steps_to_add" not in payload or payload.get("steps_to_add") is None:
        steps_to_add = 1000
    else:
        raw_delta = payload.get("steps_to_add")
        try:
            if isinstance(raw_delta, bool):
                raise ValueError("Boolean step increment")
            if isinstance(raw_delta, float):
                if not raw_delta.is_integer():
                    raise ValueError("Non-integer step increment")
                steps_to_add = int(raw_delta)
            else:
                delta_str = str(raw_delta).strip()
                if not delta_str:
                    raise ValueError("Empty step increment")
                steps_to_add = int(delta_str)
            if steps_to_add <= 0:
                raise ValueError("Non-positive step increment")
        except (TypeError, ValueError):
            if wants_json:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": "Please enter a positive whole number of steps to add.",
                        }
                    ),
                    400,
                )
            return redirect(url_for("main.calendar", date=log_date))

    def _op():
        with _IDEMPOTENCY_LOCK:
            step_locks = current_app.extensions.setdefault("nutrisync_step_locks", {})
            lock_key = (user_id, log_date)
            step_lock = step_locks.get(lock_key)
            if step_lock is None:
                step_lock = threading.Lock()
                step_locks[lock_key] = step_lock

        try:
            with step_lock:
                existing_rows = (
                    db_client.table("step_logs")
                    .select("step_log_id,step_count,step_goal")
                    .eq("user_id", user_id)
                    .eq("log_date", log_date)
                    .order("step_log_id", desc=True)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                previous_steps = 0
                step_goal = 8000
                if existing_rows:
                    raw_saved = existing_rows[0].get("step_count")
                    if raw_saved is not None:
                        previous_steps = max(0, int(raw_saved))
                    if existing_rows[0].get("step_goal") is not None:
                        try:
                            parsed_goal = int(existing_rows[0]["step_goal"])
                            if parsed_goal > 0:
                                step_goal = parsed_goal
                        except (TypeError, ValueError):
                            step_goal = 8000

                new_steps = previous_steps + steps_to_add
                entry = log_steps(
                    user_id,
                    new_steps,
                    step_goal=step_goal,
                    log_date=log_date,
                    client=db_client,
                )
        except Exception as exc:  # noqa: BLE001
            current_app.logger.error(
                "Step add failed: %s (code=%s, message=%s)",
                type(exc).__name__,
                getattr(exc, "code", "n/a"),
                getattr(
                    exc,
                    "message",
                    str(exc)
                    if type(exc) is RuntimeError
                    else "Check database configuration or connectivity",
                ),
            )
            return {"ok": False, "error": "Unable to save steps to database."}, 500

        saved_steps = (
            int(entry["step_count"])
            if entry and entry.get("step_count") is not None
            else new_steps
        )
        saved_goal = (
            int(entry["step_goal"])
            if entry and entry.get("step_goal") is not None and int(entry["step_goal"]) > 0
            else step_goal
        )
        step_pct = min(100, round((saved_steps / saved_goal) * 100))
        return {
            "ok": True,
            "previous_steps": previous_steps,
            "added_steps": steps_to_add,
            "step_count": saved_steps,
            "step_goal": saved_goal,
            "step_pct": step_pct,
            "log_date": log_date,
            "log_entry": entry,
        }, 200

    body, status = _run_idempotent(user_id, "steps_add", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    return redirect(url_for("main.calendar", date=log_date))


@main_bp.post("/meal-items/<int:meal_item_id>/toggle")
def toggle_meal_item(meal_item_id: int):
    """Verify ownership and toggle ``meal_plan_items.is_completed`` and ``completed_at``."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()
    return_to = str(payload.get("return_to") or "").strip().lower()

    if meal_item_id <= 0:
        if wants_json:
            return jsonify({"ok": False, "error": "Invalid meal item ID."}), 400
        flash("Invalid meal item ID.", "warning")
        return redirect(
            url_for("main.dashboard") if return_to == "dashboard" else url_for("main.calendar")
        )

    explicit_target: bool | None = None
    if "target_completed" in payload and payload.get("target_completed") is not None:
        raw_target = payload.get("target_completed")
        if isinstance(raw_target, bool):
            explicit_target = raw_target
        else:
            norm_target = str(raw_target).strip().lower()
            if norm_target in ("true", "1", "yes"):
                explicit_target = True
            elif norm_target in ("false", "0", "no"):
                explicit_target = False
            else:
                if wants_json:
                    return (
                        jsonify({"ok": False, "error": "Invalid meal completion value."}),
                        400,
                    )
                flash("Invalid meal completion value.", "warning")
                return redirect(
                    url_for("main.dashboard")
                    if return_to == "dashboard"
                    else url_for("main.calendar")
                )

    today_iso = _kl_today_iso()

    def _op():
        with _IDEMPOTENCY_LOCK:
            toggle_locks = current_app.extensions.setdefault(
                "nutrisync_meal_toggle_locks", {}
            )
            lock_key = (user_id, meal_item_id)
            item_lock = toggle_locks.get(lock_key)
            if item_lock is None:
                item_lock = threading.Lock()
                toggle_locks[lock_key] = item_lock

        try:
            with item_lock:
                # 1. Fetch authoritative meal_plan_items row from Supabase.
                item_rows = (
                    db_client.table("meal_plan_items")
                    .select(
                        "meal_item_id,meal_plan_id,food_id,meal_type,is_completed,completed_at"
                    )
                    .eq("meal_item_id", meal_item_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not item_rows:
                    return {"ok": False, "error": "Meal item not found."}, 404

                item_row = item_rows[0]
                meal_plan_id = item_row.get("meal_plan_id")
                if meal_plan_id is None:
                    return {"ok": False, "error": "Meal plan record not found."}, 404

                # 2. Verify parent meal_plans ownership before any update.
                plan_rows = (
                    db_client.table("meal_plans")
                    .select("meal_plan_id,user_id,plan_date,plan_status")
                    .eq("meal_plan_id", meal_plan_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not plan_rows:
                    return {"ok": False, "error": "Meal plan not found."}, 404

                plan_row = plan_rows[0]
                owner_id = plan_row.get("user_id")
                try:
                    is_owner = owner_id is not None and int(owner_id) == user_id
                except (TypeError, ValueError):
                    is_owner = False
                if not is_owner:
                    return {
                        "ok": False,
                        "error": "You are not authorized to modify this meal item.",
                    }, 403

                # 3. Guard against toggling a superseded plan for today; historical plans
                # remain editable for accurate past completion tracking.
                plan_date_iso = _normalize_plan_date(plan_row.get("plan_date"))
                plan_status = str(plan_row.get("plan_status") or "").strip().lower()
                if plan_date_iso == today_iso and plan_status == "superseded":
                    current_today_plan = fetch_meal_plan(
                        user_id, plan_date=today_iso, client=db_client
                    )
                    if (
                        current_today_plan is not None
                        and current_today_plan.get("meal_plan_id") is not None
                        and str(current_today_plan["meal_plan_id"]) != str(meal_plan_id)
                    ):
                        return {
                            "ok": False,
                            "error": "Today's meal plan has been updated. Please refresh to sync.",
                            "active_meal_plan_id": current_today_plan["meal_plan_id"],
                        }, 409

                # 4. Derive state from DB when target_completed is omitted, and preserve
                # the original completed_at timestamp if already completed.
                current_completed = bool(item_row.get("is_completed", False))
                next_state = (
                    explicit_target
                    if explicit_target is not None
                    else (not current_completed)
                )
                if next_state and item_row.get("food_id") is None:
                    return {"ok": False, "error": "An empty meal cannot be marked complete."}, 409
                existing_completed_at = item_row.get("completed_at")

                if next_state:
                    target_completed_at = (
                        existing_completed_at
                        if (current_completed and existing_completed_at)
                        else datetime.now(timezone.utc).isoformat()
                    )
                else:
                    target_completed_at = None

                needs_write = (current_completed != next_state) or (
                    next_state and not existing_completed_at
                )
                if needs_write:
                    updated = update_meal_plan_item_completion(
                        meal_item_id,
                        is_completed=next_state,
                        completed_at=target_completed_at,
                        client=db_client,
                    )
                    if not updated:
                        return {
                            "ok": False,
                            "error": "Unable to confirm meal completion update in database.",
                        }, 500
                else:
                    updated = item_row

                saved_is_completed = bool(updated.get("is_completed", next_state))
                saved_completed_at = updated.get("completed_at")

                # 5. Compute updated completion totals directly from meal_plan_items.
                sibling_rows = (
                    db_client.table("meal_plan_items")
                    .select("meal_item_id,is_completed")
                    .eq("meal_plan_id", meal_plan_id)
                    .execute()
                    .data
                    or []
                )
                if sibling_rows:
                    total_items = len(sibling_rows)
                    done_items = sum(1 for row in sibling_rows if row.get("is_completed"))
                else:
                    total_items = 1
                    done_items = 1 if saved_is_completed else 0
                adherence_pct = (
                    round((done_items / total_items) * 100) if total_items > 0 else 0
                )
        except Exception as exc:  # noqa: BLE001
            current_app.logger.error(
                "Meal toggle failed: %s (code=%s, message=%s)",
                type(exc).__name__,
                getattr(exc, "code", "n/a"),
                getattr(exc, "message", "Check database configuration or connectivity"),
            )
            return {
                "ok": False,
                "error": "Unable to update meal completion status.",
            }, 500

        return {
            "ok": True,
            "meal_item_id": meal_item_id,
            "meal_plan_id": meal_plan_id,
            "plan_date": plan_date_iso,
            "is_completed": saved_is_completed,
            "completed_at": saved_completed_at,
            "done_items": done_items,
            "total_items": total_items,
            "adherence_pct": adherence_pct,
        }, 200

    body, status = _run_idempotent(user_id, f"meal_toggle:{meal_item_id}", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    if status >= 400 and body.get("error"):
        flash(str(body["error"]), "warning")
    if return_to == "dashboard":
        return redirect(url_for("main.dashboard"))
    if body.get("plan_date"):
        return redirect(url_for("main.calendar", date=body["plan_date"]))
    return redirect(url_for("main.calendar"))


def _replacement_options(catalog, plan, item_id, result, candidates):
    """Estimate only the replacement portion. Leave all other servings untouched."""
    lookup = {int(f["food_id"]): f for f in catalog}
    others = [it for it in plan.get("items", []) if int(it["meal_item_id"]) != item_id
              and it.get("food_id")]
    if any(int(it["food_id"]) not in lookup for it in others):
        return {}
    fixed = [serving(lookup[int(it["food_id"])], float(it.get("portion_multiplier") or 1))
             for it in others]
    policy = result.active_constraints["calorie_policy"]
    options = {}
    for fid in candidates:
        if fid not in lookup:
            continue
        food = lookup[fid]
        factor = portion_factor([food], result.active_constraints, fixed)
        if factor is None:
            continue
        total = sum(f["calories_kcal"] for f in fixed) + serving(food, factor)["calories_kcal"]
        if len(fixed) == 2 and energy_state(policy, total, True) != "Within range":
            continue
        key = (round(abs(total-policy["target"]), 3), nutrient_rank(food, result.active_constraints))
        options[fid] = (key, factor)
    return options


@main_bp.post("/meal-items/<int:meal_item_id>/swap")
def swap_meal_item(meal_item_id: int):
    """Validate and apply a compatible ``food_substitutes`` swap to today's active plan."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    if meal_item_id <= 0:
        if wants_json:
            return jsonify({"ok": False, "error": "Invalid meal item ID."}), 400
        flash("Invalid meal item ID.", "warning")
        return redirect(url_for("main.meal_plan"))

    raw_alt = payload.get("alternative_food_id")
    try:
        if raw_alt is None or isinstance(raw_alt, bool):
            raise ValueError("Missing alternative food ID")
        if isinstance(raw_alt, float):
            if not raw_alt.is_integer():
                raise ValueError("Non-integer alternative food ID")
            alt_food_id = int(raw_alt)
        else:
            alt_food_id = int(str(raw_alt).strip())
    except (TypeError, ValueError):
        alt_food_id = 0

    if alt_food_id <= 0:
        if wants_json:
            return (
                jsonify({"ok": False, "error": "Please select a valid substitute food."}),
                400,
            )
        flash("Please select a valid substitute food.", "warning")
        return redirect(url_for("main.meal_plan"))

    today_iso = _kl_today_iso()

    def _op():
        with _IDEMPOTENCY_LOCK:
            item_locks = current_app.extensions.setdefault(
                "nutrisync_meal_toggle_locks", {}
            )
            lock_key = (user_id, meal_item_id)
            item_lock = item_locks.get(lock_key)
            if item_lock is None:
                item_lock = threading.Lock()
                item_locks[lock_key] = item_lock

        try:
            with item_lock:
                # 1. Load authoritative meal_plan_items row from database.
                item_rows = (
                    db_client.table("meal_plan_items")
                    .select(
                        "meal_item_id,meal_plan_id,food_id,meal_type,is_completed,completed_at"
                    )
                    .eq("meal_item_id", meal_item_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not item_rows:
                    return {"ok": False, "error": "Meal item not found."}, 404

                item_row = item_rows[0]
                meal_plan_id = item_row.get("meal_plan_id")
                if meal_plan_id is None:
                    return {"ok": False, "error": "Meal plan record not found."}, 404

                # 2. Verify ownership and that the parent plan is today's active plan.
                plan_rows = (
                    db_client.table("meal_plans")
                    .select("meal_plan_id,user_id,plan_date,plan_status")
                    .eq("meal_plan_id", meal_plan_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not plan_rows:
                    return {"ok": False, "error": "Meal plan not found."}, 404

                plan_row = plan_rows[0]
                owner_id = plan_row.get("user_id")
                try:
                    is_owner = owner_id is not None and int(owner_id) == user_id
                except (TypeError, ValueError):
                    is_owner = False
                if not is_owner:
                    return {
                        "ok": False,
                        "error": "You are not authorized to modify this meal item.",
                    }, 403

                plan_date_iso = _normalize_plan_date(plan_row.get("plan_date"))
                if plan_date_iso != today_iso:
                    return {
                        "ok": False,
                        "error": "Only today's active meal plan can be modified. Historical meal plans are preserved.",
                    }, 409

                if not _is_active_plan_status(plan_row.get("plan_status")):
                    return {
                        "ok": False,
                        "error": "Today's meal plan has been updated. Please refresh to sync.",
                    }, 409

                current_today_plan = fetch_meal_plan(
                    user_id, plan_date=today_iso, client=db_client
                )
                item_in_active_plan = False
                if _is_valid_active_plan(current_today_plan, today_iso) and str(
                    current_today_plan.get("meal_plan_id")
                ) == str(meal_plan_id):
                    for plan_it in current_today_plan.get("items") or []:
                        raw_pid = plan_it.get("meal_item_id")
                        if raw_pid is None:
                            continue
                        try:
                            if int(raw_pid) == meal_item_id:
                                item_in_active_plan = True
                                break
                        except (TypeError, ValueError):
                            continue

                if not item_in_active_plan:
                    return {
                        "ok": False,
                        "error": "Today's meal plan has been updated. Please refresh to sync.",
                        "active_meal_plan_id": (
                            current_today_plan.get("meal_plan_id")
                            if current_today_plan
                            else None
                        ),
                    }, 409

                # 3. Read meal slot and current food_id strictly from database.
                db_slot_key = str(item_row.get("meal_type") or "").strip().lower()
                if db_slot_key not in ("breakfast", "lunch", "dinner"):
                    return {
                        "ok": False,
                        "error": "Unable to determine a valid meal slot for this item.",
                    }, 400

                if item_row.get("is_completed"):
                    return {
                        "ok": False, "changed": False,
                        "error": "This meal is completed. Unmark it before changing the dish.",
                    }, 409

                raw_current_food_id = item_row.get("food_id")
                current_food_id: int | None = None
                if raw_current_food_id is not None:
                    try:
                        current_food_id = int(raw_current_food_id)
                    except (TypeError, ValueError):
                        current_food_id = None

                # 4. Load real user restrictions (no hardcoded fallback profile).
                profile = fetch_user_profile(user_id, client=db_client)
                if profile is None:
                    return {
                        "ok": False,
                        "error": "Unable to load your profile. Please update your profile before changing meals.",
                    }, 409

                conditions = [
                    c["condition_name"]
                    for c in (
                        fetch_user_medical_conditions(user_id, client=db_client) or []
                    )
                ]
                allergies = [
                    a["allergy_name"]
                    for a in (fetch_user_allergies(user_id, client=db_client) or [])
                ]
                result = _run_engine_cached(
                    user_id,
                    profile,
                    conditions,
                    allergies,
                    db_client,
                    plan_date=today_iso,
                )
                if result.access != "Granted":
                    return {
                        "ok": False,
                        "error": "Meal changes are unavailable under your active safety restrictions.",
                    }, 403

                # 5. If food_id is unchanged, preserve is_completed and completed_at.
                if current_food_id is not None and alt_food_id == current_food_id:
                    same_msg = (
                        "This meal is already selected. Completion status was preserved."
                    )
                    if wants_json:
                        updated_body = _build_meal_update_json(
                            user_id,
                            meal_item_id,
                            db_client,
                            changed=False,
                            message=same_msg,
                            plan_date=today_iso,
                            preloaded_result=result,
                        )
                        return updated_body, (200 if updated_body.get("ok") else 500)
                    return {"ok": True, "changed": False, "message": same_msg}, 200

                if current_food_id is None:
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "No compatible substitute is available for this empty slot. Your meal plan was kept unchanged.",
                    }, 409

                # 6. Validate substitute mapping, active status, and clinical compatibility.
                sub_rows = fetch_food_substitutes(client=db_client) or []
                mapped_alt_ids: set[int] = set()
                for sub in sub_rows:
                    raw_orig = sub.get("original_food_id")
                    raw_sub_alt = sub.get("alternative_food_id")
                    if raw_orig is None or raw_sub_alt is None:
                        continue
                    try:
                        if int(raw_orig) == current_food_id:
                            mapped_alt_ids.add(int(raw_sub_alt))
                    except (TypeError, ValueError):
                        continue

                if alt_food_id not in mapped_alt_ids:
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "Selected food is not a valid substitute for the current dish. Your current meal was kept unchanged.",
                    }, 400

                all_foods = fetch_foods(active_only=False, client=db_client) or []
                alt_food: dict[str, Any] | None = None
                for f in all_foods:
                    raw_fid = f.get("food_id")
                    if raw_fid is None:
                        continue
                    try:
                        if int(raw_fid) == alt_food_id:
                            alt_food = f
                            break
                    except (TypeError, ValueError):
                        continue

                if alt_food is None or (
                    "is_active" in alt_food and not bool(alt_food.get("is_active"))
                ):
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "Selected substitute is inactive or unavailable. Your current meal was kept unchanged.",
                    }, 409

                active_constraints = dict(result.active_constraints)
                custom_fetcher = current_app.config.get("MEAL_FETCHER")
                if custom_fetcher is not None:
                    candidates = custom_fetcher(db_slot_key, active_constraints) or []
                else:
                    candidates = (
                        fetch_filtered_meals(
                            db_slot_key, active_constraints, client=db_client
                        )
                        or []
                    )

                compatible_ids: set[int] = set()
                for cand in candidates:
                    if "is_active" in cand and not bool(cand.get("is_active")):
                        continue
                    raw_cid = cand.get("food_id")
                    if raw_cid is None:
                        raw_cid = cand.get("id")
                    if raw_cid is None:
                        continue
                    try:
                        compatible_ids.add(int(raw_cid))
                    except (TypeError, ValueError):
                        continue

                if alt_food_id not in compatible_ids:
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "Selected substitute does not meet your current dietary, allergy, or medical restrictions. Your current meal was kept unchanged.",
                    }, 409

                options = _replacement_options(all_foods, current_today_plan, meal_item_id,
                                               result, [alt_food_id])
                if alt_food_id not in options:
                    return {"ok": False, "changed": False,
                            "error": "This portion cannot meet your daily range and restrictions."}, 409
                # 7. Atomically update food_id and reset completion in a single operation.
                update_resp = (
                    db_client.table("meal_plan_items")
                    .update(
                        {
                            "food_id": alt_food_id,
                            "portion_multiplier": options[alt_food_id][1],
                            "is_completed": False,
                            "completed_at": None,
                        }
                    )
                    .eq("meal_item_id", meal_item_id)
                    .eq("meal_plan_id", meal_plan_id)
                    .eq("is_completed", False)
                    .eq("food_id", current_food_id)
                    .execute()
                )
                if not (update_resp.data or []):
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "Unable to confirm meal swap because the meal item changed. Please refresh and try again.",
                    }, 409

                if wants_json:
                    try:
                        updated_body = _build_meal_update_json(
                            user_id,
                            meal_item_id,
                            db_client,
                            changed=True,
                            plan_date=today_iso,
                            preloaded_result=result,
                        )
                    except Exception as exc:  # noqa: BLE001
                        current_app.logger.error(
                            "Meal swap response refresh failed: %s",
                            type(exc).__name__,
                        )
                        return {
                            "ok": True,
                            "changed": True,
                            "meal_item_id": meal_item_id,
                            "meal_plan_id": meal_plan_id,
                            "plan_date": today_iso,
                            "food_id": alt_food_id,
                            "portion_multiplier": options[alt_food_id][1],
                            "is_completed": False,
                            "completed_at": None,
                            "refresh_required": True,
                            "message": "Meal swapped. Please refresh to view recalculated totals.",
                        }, 200
                    return updated_body, (200 if updated_body.get("ok") else 500)
        except Exception as exc:  # noqa: BLE001
            current_app.logger.error(
                "Meal swap failed: %s (code=%s, message=%s)",
                type(exc).__name__,
                getattr(exc, "code", "n/a"),
                getattr(exc, "message", "Check database configuration or connectivity"),
            )
            return {"ok": False, "error": "Unable to swap meal item."}, 500
        return {"ok": True, "changed": True}, 200

    body, status = _run_idempotent(user_id, f"meal_swap:{meal_item_id}", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    if status >= 400 and body.get("error"):
        flash(str(body["error"]), "warning")
    elif body.get("changed") is False and body.get("message"):
        flash(str(body["message"]), "info")
    return redirect(url_for("main.meal_plan"))


@main_bp.post("/meal-items/<int:meal_item_id>/cycle")
def cycle_meal_item(meal_item_id: int):
    """Cycle to the next compatible active food for this slot on today's active plan."""
    db_client = _get_db_client()
    user_id = _require_user_id()
    payload = _get_request_payload()
    idem_key = _get_idempotency_key(payload)
    wants_json = _wants_json()

    if meal_item_id <= 0:
        if wants_json:
            return jsonify({"ok": False, "error": "Invalid meal item ID."}), 400
        flash("Invalid meal item ID.", "warning")
        return redirect(url_for("main.meal_plan"))

    today_iso = _kl_today_iso()

    def _op():
        with _IDEMPOTENCY_LOCK:
            item_locks = current_app.extensions.setdefault(
                "nutrisync_meal_toggle_locks", {}
            )
            lock_key = (user_id, meal_item_id)
            item_lock = item_locks.get(lock_key)
            if item_lock is None:
                item_lock = threading.Lock()
                item_locks[lock_key] = item_lock

        try:
            with item_lock:
                # 1. Load authoritative meal_plan_items row from database.
                item_rows = (
                    db_client.table("meal_plan_items")
                    .select(
                        "meal_item_id,meal_plan_id,food_id,meal_type,is_completed,completed_at"
                    )
                    .eq("meal_item_id", meal_item_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not item_rows:
                    return {"ok": False, "error": "Meal item not found."}, 404

                item_row = item_rows[0]
                meal_plan_id = item_row.get("meal_plan_id")
                if meal_plan_id is None:
                    return {"ok": False, "error": "Meal plan record not found."}, 404

                # 2. Verify ownership and that the parent plan is today's active plan.
                plan_rows = (
                    db_client.table("meal_plans")
                    .select("meal_plan_id,user_id,plan_date,plan_status")
                    .eq("meal_plan_id", meal_plan_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if not plan_rows:
                    return {"ok": False, "error": "Meal plan not found."}, 404

                plan_row = plan_rows[0]
                owner_id = plan_row.get("user_id")
                try:
                    is_owner = owner_id is not None and int(owner_id) == user_id
                except (TypeError, ValueError):
                    is_owner = False
                if not is_owner:
                    return {
                        "ok": False,
                        "error": "You are not authorized to modify this meal item.",
                    }, 403

                plan_date_iso = _normalize_plan_date(plan_row.get("plan_date"))
                if plan_date_iso != today_iso:
                    return {
                        "ok": False,
                        "error": "Only today's active meal plan can be modified. Historical meal plans are preserved.",
                    }, 409

                if not _is_active_plan_status(plan_row.get("plan_status")):
                    return {
                        "ok": False,
                        "error": "Today's meal plan has been updated. Please refresh to sync.",
                    }, 409

                current_today_plan = fetch_meal_plan(
                    user_id, plan_date=today_iso, client=db_client
                )
                item_in_active_plan = False
                if _is_valid_active_plan(current_today_plan, today_iso) and str(
                    current_today_plan.get("meal_plan_id")
                ) == str(meal_plan_id):
                    for plan_it in current_today_plan.get("items") or []:
                        raw_pid = plan_it.get("meal_item_id")
                        if raw_pid is None:
                            continue
                        try:
                            if int(raw_pid) == meal_item_id:
                                item_in_active_plan = True
                                break
                        except (TypeError, ValueError):
                            continue

                if not item_in_active_plan:
                    return {
                        "ok": False,
                        "error": "Today's meal plan has been updated. Please refresh to sync.",
                        "active_meal_plan_id": (
                            current_today_plan.get("meal_plan_id")
                            if current_today_plan
                            else None
                        ),
                    }, 409

                # 3. Determine meal slot and current food_id strictly from database.
                db_slot_key = str(item_row.get("meal_type") or "").strip().lower()
                if db_slot_key not in ("breakfast", "lunch", "dinner"):
                    return {
                        "ok": False,
                        "error": "Unable to determine a valid meal slot for this item.",
                    }, 400

                if item_row.get("is_completed"):
                    return {
                        "ok": False, "changed": False,
                        "error": "This meal is completed. Unmark it before changing the dish.",
                    }, 409

                raw_current_food_id = item_row.get("food_id")
                current_food_id: int | None = None
                if raw_current_food_id is not None:
                    try:
                        current_food_id = int(raw_current_food_id)
                    except (TypeError, ValueError):
                        current_food_id = None

                # 4. Load real user restrictions (no hardcoded fallback profile).
                profile = fetch_user_profile(user_id, client=db_client)
                if profile is None:
                    return {
                        "ok": False,
                        "error": "Unable to load your profile. Please update your profile before changing meals.",
                    }, 409

                conditions = [
                    c["condition_name"]
                    for c in (
                        fetch_user_medical_conditions(user_id, client=db_client) or []
                    )
                ]
                allergies = [
                    a["allergy_name"]
                    for a in (fetch_user_allergies(user_id, client=db_client) or [])
                ]
                result = _run_engine_cached(
                    user_id,
                    profile,
                    conditions,
                    allergies,
                    db_client,
                    plan_date=today_iso,
                )
                if result.access != "Granted":
                    return {
                        "ok": False,
                        "error": "Meal changes are unavailable under your active safety restrictions.",
                    }, 403

                # 5. Fetch compatible active candidates using the existing filter.
                active_constraints = dict(result.active_constraints)
                custom_fetcher = current_app.config.get("MEAL_FETCHER")
                if custom_fetcher is not None:
                    candidates = custom_fetcher(db_slot_key, active_constraints) or []
                else:
                    candidates = (
                        fetch_filtered_meals(
                            db_slot_key, active_constraints, client=db_client
                        )
                        or []
                    )

                compatible_ids: list[int] = []
                seen_ids: set[int] = set()
                for cand in candidates:
                    if "is_active" in cand and not bool(cand.get("is_active")):
                        continue
                    raw_cid = cand.get("food_id")
                    if raw_cid is None:
                        raw_cid = cand.get("id")
                    if raw_cid is None:
                        continue
                    try:
                        cid = int(raw_cid)
                    except (TypeError, ValueError):
                        continue
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        compatible_ids.append(cid)

                if not compatible_ids:
                    none_msg = (
                        "No compatible alternative exists for this meal slot under your "
                        "current restrictions. Your current meal was kept unchanged."
                    )
                    return {
                        "ok": False,
                        "changed": False,
                        "meal_item_id": meal_item_id,
                        "error": none_msg,
                        "message": none_msg,
                    }, 409

                # Compare replacement dishes against what is actually saved in the other slots.
                catalog = fetch_foods(active_only=False, client=db_client)
                alternatives = [fid for fid in compatible_ids if fid != current_food_id]
                options = _replacement_options(catalog, current_today_plan, meal_item_id,
                                               result, alternatives)
                best = min((v[0] for v in options.values()), default=None)
                compatible_ids = [fid for fid in compatible_ids if fid == current_food_id
                                  or (fid in options and options[fid][0] == best)]
                if not compatible_ids:
                    return {"ok": False, "changed": False,
                            "error": "No replacement fits your daily range and restrictions."}, 409

                # 6. Pick next compatible food; preserve completion if unchanged.
                if current_food_id is not None and current_food_id in compatible_ids:
                    if len(compatible_ids) == 1:
                        only_msg = (
                            "No other compatible alternative exists for this meal slot. "
                            "Your current meal and completion status were kept unchanged."
                        )
                        if wants_json:
                            updated_body = _build_meal_update_json(
                                user_id,
                                meal_item_id,
                                db_client,
                                changed=False,
                                message=only_msg,
                                plan_date=today_iso,
                                preloaded_result=result,
                            )
                            return updated_body, (
                                200 if updated_body.get("ok") else 500
                            )
                        return {"ok": True, "changed": False, "message": only_msg}, 200
                    next_id = compatible_ids[
                        (compatible_ids.index(current_food_id) + 1)
                        % len(compatible_ids)
                    ]
                else:
                    next_id = compatible_ids[0]

                # 7. Atomically update food_id and reset completion in a single operation.
                update_query = (
                    db_client.table("meal_plan_items")
                    .update(
                        {
                            "food_id": next_id,
                            "portion_multiplier": options.get(next_id, (None, 1.0))[1],
                            "is_completed": False,
                            "completed_at": None,
                        }
                    )
                    .eq("meal_item_id", meal_item_id)
                    .eq("meal_plan_id", meal_plan_id)
                    .eq("is_completed", False)
                )
                if current_food_id is not None:
                    update_query = update_query.eq("food_id", current_food_id)
                update_resp = update_query.execute()
                if not (update_resp.data or []):
                    return {
                        "ok": False,
                        "changed": False,
                        "error": "Unable to confirm dish change because the meal item changed. Please refresh and try again.",
                    }, 409

                if wants_json:
                    try:
                        updated_body = _build_meal_update_json(
                            user_id,
                            meal_item_id,
                            db_client,
                            changed=True,
                            plan_date=today_iso,
                            preloaded_result=result,
                        )
                    except Exception as exc:  # noqa: BLE001
                        current_app.logger.error(
                            "Meal cycle response refresh failed: %s",
                            type(exc).__name__,
                        )
                        return {
                            "ok": True,
                            "changed": True,
                            "meal_item_id": meal_item_id,
                            "meal_plan_id": meal_plan_id,
                            "plan_date": today_iso,
                            "food_id": next_id,
                            "is_completed": False,
                            "completed_at": None,
                            "refresh_required": True,
                            "message": "Dish updated. Please refresh to view recalculated totals.",
                        }, 200
                    return updated_body, (200 if updated_body.get("ok") else 500)
        except Exception as exc:  # noqa: BLE001
            current_app.logger.error(
                "Meal cycle failed: %s (code=%s, message=%s)",
                type(exc).__name__,
                getattr(exc, "code", "n/a"),
                getattr(exc, "message", "Check database configuration or connectivity"),
            )
            return {"ok": False, "error": "Unable to cycle dish."}, 500
        return {"ok": True, "changed": True}, 200

    body, status = _run_idempotent(user_id, f"meal_cycle:{meal_item_id}", idem_key, _op)
    if wants_json:
        return jsonify(body), status
    if status >= 400 and body.get("error"):
        flash(str(body["error"]), "warning")
    elif body.get("changed") is False and body.get("message"):
        flash(str(body["message"]), "info")
    return redirect(url_for("main.meal_plan"))


# ----------------------------------------------------------------------------
# JSON API & Health Endpoints
# ----------------------------------------------------------------------------


@main_bp.post("/api/recommend")
def api_recommend():
    """JSON endpoint returning full WorkingMemory output for programmatic testing."""
    payload = request.get_json(silent=True) or {}
    try:
        profile = UserProfileInput(
            age=payload.get("age"),
            gender=payload.get("gender", ""),
            weight_kg=payload.get("weight_kg"),
            height_cm=payload.get("height_cm"),
            activity_level=payload.get("activity_level", ""),
            goal=payload.get("goal") or None,
            diet_type=payload.get("diet_type") or None,
            chronic_diseases=payload.get("chronic_diseases") or [],
            allergies=payload.get("allergies") or [],
        )
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400

    db_client = _get_db_client()
    try:
        result = _run_engine(profile, db_client)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Unable to query meal database: {exc}"}), 503

    return jsonify(result.to_dict()), 200


@main_bp.get("/health")
def health():
    """Return service health status."""
    return jsonify({"status": "healthy"}), 200


@main_bp.route("/assessment", methods=["GET"])
def assessment():
    return render_template(
        "index.html",
        form_data={},
        genders=VALID_GENDERS,
        activity_levels=list(ACTIVITY_PROFILES.keys()),
        diet_types=VALID_DIET_TYPES,
        chronic_diseases=VALID_CHRONIC_DISEASES,
        allergies=VALID_ALLERGIES,
    )


@main_bp.route("/recommend", methods=["POST"])
def recommend():
    form_data = {
        "age": request.form.get("age", ""),
        "gender": request.form.get("gender", "Male"),
        "weight_kg": request.form.get("weight_kg", ""),
        "height_cm": request.form.get("height_cm", ""),
        "activity_level": request.form.get("activity_level", "Moderately Active"),
        "goal": request.form.get("goal") or None,
        "diet_type": request.form.get("diet_type") or None,
        "chronic_diseases": request.form.getlist("chronic_diseases"),
        "allergies": request.form.getlist("allergies"),
    }
    try:
        profile_input = UserProfileInput(**form_data)
        result = _run_engine(profile_input, _get_db_client())
        if result.access == "Denied":
            return render_template("access_denied.html", result=result, disclaimer=result.disclaimer), 403
        return render_template("results.html", result=result)
    except Exception as exc:
        return render_template(
            "index.html",
            error_message=str(exc),
            form_data=form_data,
            genders=VALID_GENDERS,
            activity_levels=list(ACTIVITY_PROFILES.keys()),
            diet_types=VALID_DIET_TYPES,
            chronic_diseases=VALID_CHRONIC_DISEASES,
            allergies=VALID_ALLERGIES,
        ), 400


