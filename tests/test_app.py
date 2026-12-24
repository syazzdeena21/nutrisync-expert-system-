"""Flask route and template integration tests for NutriSync."""

from __future__ import annotations

from werkzeug.security import generate_password_hash
from app import create_app
from app.db.supabase_client import fetch_water_logs

_TEST_PASSWORD = "Example_only#123"
_TEST_HASH = generate_password_hash(_TEST_PASSWORD)


def _login(client):
    response = client.post("/auth/login", data={
        "email": "tester@example.com", "password": _TEST_PASSWORD
    }, follow_redirects=True)
    assert response.status_code == 200 and response.request.path == "/dashboard"
    return response

from tests.test_supabase_client import FakeSupabaseClient, _new_schema_tables


def _test_app():
    """Create a Flask app wired to an in-memory 19-table FakeSupabaseClient."""
    app = create_app()
    from tests.catalog import fixture_rules
    tables = _new_schema_tables()
    tables["rules"] = fixture_rules()
    tables["users"][0].update(email="tester@example.com", password_hash=_TEST_HASH)
    # Ensure a dinner dish is available in the fixture for 3-slot plans
    tables["foods"].append(
        {
            "food_id": 2,
            "food_name": "Lemon Herb Chicken & Roasted Vegetables",
            "description": "Roasted chicken with zucchini and carrots",
            "meal_slot": "Dinner",
            "food_category": "Protein Plate",
            "diet_tags": ["Balanced", "High Protein", "Mediterranean"],
            "ingredients": ["Chicken breast", "Zucchini", "Carrots", "Olive oil"],
            "serving_size_g": 315.0,
            "calories_kcal": 590.0,
            "carbohydrates_g": 34.0,
            "protein_g": 45.0,
            "fat_g": 24.0,
            "fibre_g": 8.0,
            "sodium_mg": 300.0,
            "potassium_mg": 790.0,
            "saturated_fat_g": 3.9,
            "halal_status": "Halal-Certified",
            "cooking_method": "Roasted",
            "preparation_minutes": 22,
            "image_url": "/assets/images/meal_dinner_tofu_1796110072504.jpg",
            "is_soft_easy_digest": False,
            "has_mammalian_meat_or_byproduct": False,
            "has_high_fat_dairy_caution": False,
            "has_grain_or_starchy_or_sugar": False,
            "has_processed_or_fried": False,
            "has_seafood_sauce_or_paste": False,
            "has_pepper_or_sambal": False,
            "is_active": True,
        }
    )
    # The daily rotation may start with either compatible lunch.
    tables["food_substitutes"].append(dict(tables["food_substitutes"][0],
        substitute_id=2, original_food_id=5, alternative_food_id=7))
    fake_client = FakeSupabaseClient(tables)
    app.config["TESTING"] = True
    app.config["SUPABASE_CLIENT"] = fake_client
    return app, fake_client


def _active_items(db):
    plans = db.table("meal_plans").eq("user_id", 1).eq("plan_status", "Active").execute().data
    assert len(plans) == 1
    return db.table("meal_plan_items").eq("meal_plan_id", plans[0]["meal_plan_id"]).execute().data


def test_app_creation():
    app = create_app()
    assert app is not None
    assert app.name == "app"


def test_index_renders_auth_and_onboarding():
    app, _ = _test_app()
    client = app.test_client()
    response = client.get("/")
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "/auth?mode=login" in html and "/auth?mode=signup" in html
    html = client.get("/auth?mode=signup").text
    assert "Quick 3-Step Health Setup" in html
    assert "confirm_password" in html


def test_health_route():
    app, _ = _test_app()
    client = app.test_client()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "healthy"}


def test_signup_underage_triggers_rule2_access_denied():
    app, _ = _test_app()
    client = app.test_client()
    response = client.post(
        "/auth/signup",
        data={
            "full_name": "Young User",
            "email": "young@example.com",
            "password": _TEST_PASSWORD,
            "confirm_password": _TEST_PASSWORD,
            "age": "16",
            "gender": "Female",
            "height_cm": "160",
            "starting_weight_kg": "50",
            "target_weight_kg": "52",
            "activity_level": "Moderately Active",
            "diet_type": "Balanced",
        },
    )
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Access Denied" in html
    assert "Rule 2" in html


def test_password_login_dashboard_and_water_logging():
    app, fake_db = _test_app()
    client = app.test_client()

    resp = _login(client)
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Daily Water Intake" in html
    assert "Calorie &amp; Macronutrient Breakdown" in html
    assert "NutriSync does not provide medical diagnoses" in html

    # Add +500ml water
    water_resp = client.post("/water/add", data={"volume_ml": "500"}, follow_redirects=True)
    assert water_resp.status_code == 200
    assert len(fake_db.table("water_logs").execute().data) == 1
    assert fetch_water_logs(1, client=fake_db)[0]["volume_ml"] == 500


def test_calendar_weight_steps_and_meal_completion_toggle():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    cal_resp = client.get("/calendar")
    assert cal_resp.status_code == 200
    assert "Weight Journey" in cal_resp.get_data(as_text=True)

    # Log weight & +1000 steps
    client.post("/weight/log", data={"weight_kg": "67.4"})
    client.post("/steps/log", json={"step_count": 5000})
    client.post("/steps/add", json={"steps_to_add": 1000, "current_steps": 0})
    assert fake_db.table("weight_logs").execute().data[-1]["weight_kg"] == 67.4
    assert fake_db.table("step_logs").execute().data[-1]["step_count"] == 6000

    # Use the current plan after weight recalculation.
    items = _active_items(fake_db)
    first_id = next(i["meal_item_id"] for i in items if i["meal_type"] == "Dinner" and i["food_id"])
    client.post(f"/meal-items/{first_id}/toggle", data={"is_completed": "false"})
    updated = fake_db.table("meal_plan_items").eq("meal_item_id", first_id).execute().data[0]
    assert updated["is_completed"] is True
    assert updated["completed_at"] is not None


def test_meal_plan_swap_and_rules_explanation():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    meal_resp = client.get("/meal-plan")
    meal_html = meal_resp.get_data(as_text=True)
    assert meal_resp.status_code == 200
    assert "/static/images/" in meal_html
    for pct in (25, 40, 35):
        assert f'class="energy-split-pct">{pct}%' in meal_html

    # Swap lunch using the matching substitute for today.
    items = _active_items(fake_db)
    lunch_item = next(i for i in items if i["meal_type"] == "Lunch")
    alternative = {7: 5, 5: 7}[lunch_item["food_id"]]
    client.post(f"/meal-items/{lunch_item['meal_item_id']}/swap", data={"alternative_food_id": str(alternative)})
    updated_lunch = (
        fake_db.table("meal_plan_items")
        .eq("meal_item_id", lunch_item["meal_item_id"])
        .execute()
        .data[0]
    )
    assert updated_lunch["food_id"] == alternative

    rules_resp = client.get("/rules")
    rules_html = rules_resp.get_data(as_text=True)
    assert rules_resp.status_code == 200
    assert "10-Layer Safety &amp; Personalization Engine" in rules_html
    assert "Applied to You" in rules_html


def test_edit_profile_updates_supabase_and_recalculates():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    get_resp = client.get("/profile")
    assert get_resp.status_code == 200
    assert "Health &amp; Dietary Profile" in get_resp.get_data(as_text=True)

    post_resp = client.post(
        "/profile",
        data={
            "age": "65",
            "gender": "Female",
            "current_weight_kg": "62",
            "target_weight_kg": "58",
            "height_cm": "160",
            "activity_level": "Lightly Active",
            "health_goal": "Weight_Loss",
            "diet_type": "Balanced",
            "chronic_diseases": ["Hypertension"],
            "allergies": ["Nut Allergy"],
        },
        follow_redirects=True,
    )
    assert post_resp.status_code == 200
    prof = fake_db.table("user_profiles").eq("user_id", 1).execute().data[0]
    assert prof["age"] == 65
    assert prof["current_weight_kg"] == 62.0


def test_api_recommend_json_endpoint():
    app, _ = _test_app()
    client = app.test_client()
    assert client.post("/api/recommend",json={}).status_code == 401
    _login(client)
    response = client.post(
        "/api/recommend",
        json={
            "age": 30,
            "gender": "Male",
            "weight_kg": 70,
            "height_cm": 175,
            "activity_level": "Moderately Active",
            "diet_type": "Balanced",
        },
    )
    data = response.get_json()
    assert response.status_code == 200
    assert data["access"] == "Granted"
    assert data["age_group"] == "Adult"
    assert len(data["fired_rules"]) >= 8


def test_async_water_json_and_idempotency_prevents_duplicates():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    headers = {
        "Accept": "application/json",
        "X-Requested-With": "fetch",
        "X-Idempotency-Key": "water-req-001",
    }
    resp1 = client.post("/water/add", json={"volume_ml": 250}, headers=headers)
    resp2 = client.post("/water/add", json={"volume_ml": 250}, headers=headers)

    assert resp1.status_code == 200
    assert resp1.get_json()["ok"] is True
    assert resp1.get_json()["volume_ml"] == 250
    assert resp2.status_code == 200
    # Same idempotency key must NOT create a duplicate water_logs row
    assert len(fake_db.table("water_logs").execute().data) == 1

    # Different idempotency key logs a second record
    resp3 = client.post(
        "/water/add",
        json={"volume_ml": 500},
        headers={**headers, "X-Idempotency-Key": "water-req-002"},
    )
    assert resp3.status_code == 200
    assert len(fake_db.table("water_logs").execute().data) == 2

    # Invalid volume returns 400 JSON
    bad = client.post("/water/add", json={"volume_ml": -50}, headers=headers)
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False

    # Reset via JSON
    reset_resp = client.post(
        "/water/reset",
        json={},
        headers={**headers, "X-Idempotency-Key": "water-reset-001"},
    )
    assert reset_resp.status_code == 200
    assert reset_resp.get_json() == {"ok": True, "water_ml": 0}
    assert fake_db.table("water_logs").execute().data == []


def test_async_water_db_failure_returns_500_for_rollback():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    def _fail_table(name):
        if name == "water_logs":
            raise RuntimeError("Simulated Supabase outage")
        return fake_db._tables.setdefault(name, [])

    orig_table = fake_db.table
    fake_db.table = lambda name: (_fail_table(name) if name == "water_logs" else orig_table(name))

    resp = client.post(
        "/water/add",
        json={"volume_ml": 250},
        headers={
            "Accept": "application/json",
            "X-Requested-With": "fetch",
            "X-Idempotency-Key": "water-fail-001",
        },
    )
    assert resp.status_code == 500
    assert resp.get_json()["ok"] is False


def test_async_calendar_and_meal_plan_json_endpoints():
    app, fake_db = _test_app()
    client = app.test_client()
    dash_resp = _login(client)
    assert dash_resp.status_code == 200
    assert client.get("/calendar").status_code == 200
    assert client.get("/meal-plan").status_code == 200
    assert client.get("/rules").status_code == 200
    assert client.get("/profile").status_code == 200

    headers = {"Accept": "application/json", "X-Requested-With": "fetch"}

    # Weight log JSON + idempotency
    w1 = client.post(
        "/weight/log",
        json={"weight_kg": 66.8},
        headers={**headers, "X-Idempotency-Key": "w-001"},
    )
    w2 = client.post(
        "/weight/log",
        json={"weight_kg": 66.8},
        headers={**headers, "X-Idempotency-Key": "w-001"},
    )
    assert w1.status_code == 200 and w1.get_json()["weight_kg"] == 66.8
    assert w2.status_code == 200
    assert len(fake_db.table("weight_logs").execute().data) == 1

    # Add a delta to the saved step count
    s1 = client.post(
        "/steps/add",
        json={"steps_to_add": 6000, "log_date": "2026-12-06"},
        headers={**headers, "X-Idempotency-Key": "s-001"},
    )
    assert s1.status_code == 200
    assert s1.get_json()["step_count"] == 6000

    # Meal toggle JSON with target_completed
    items = _active_items(fake_db)
    first_id = next(i["meal_item_id"] for i in items if i["meal_type"] == "Dinner" and i["food_id"])
    t1 = client.post(
        f"/meal-items/{first_id}/toggle",
        json={"target_completed": True},
        headers={**headers, "X-Idempotency-Key": "t-001"},
    )
    assert t1.status_code == 200
    assert t1.get_json()["is_completed"] is True

    # Meal swap JSON returns updated slot and planned_totals
    lunch_item = next(i for i in items if i["meal_type"] == "Lunch")
    alternative = {7: 5, 5: 7}[lunch_item["food_id"]]
    sw = client.post(
        f"/meal-items/{lunch_item['meal_item_id']}/swap",
        json={"alternative_food_id": alternative},
        headers={**headers, "X-Idempotency-Key": "sw-001"},
    )
    assert sw.status_code == 200
    sw_data = sw.get_json()
    assert sw_data["ok"] is True
    assert sw_data["slot"]["food"]["food_id"] == alternative
    assert "planned_totals" in sw_data

    # Meal cycle JSON
    cy = client.post(
        f"/meal-items/{lunch_item['meal_item_id']}/cycle",
        json={"slot_key": "lunch", "current_food_id": alternative},
        headers={**headers, "X-Idempotency-Key": "cy-001"},
    )
    assert cy.status_code == 200
    assert cy.get_json()["ok"] is True

def test_dashboard_renders_async_optimistic_hooks():
    app, _ = _test_app()
    client = app.test_client()
    resp = _login(client)
    html = resp.get_data(as_text=True)

    assert "data-water-widget" in html
    assert "data-async-water-add" in html
    assert "data-async-water-reset" in html
    assert 'id="water-fill"' in html
    assert 'id="async-error-toast"' in html


def test_calendar_steps_input_accepts_any_non_negative_whole_number():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)

    cal_html = client.get("/calendar").get_data(as_text=True)
    assert 'id="daily-steps-input"' in cal_html
    assert 'step="1"' in cal_html
    assert 'step="100"' not in cal_html

    headers = {"Accept": "application/json", "X-Requested-With": "fetch"}

    # Non-multiple of 100 such as 190 and 0 must be saved exactly
    r190 = client.post(
        "/steps/log",
        json={"step_count": 190, "log_date": "2026-12-06"},
        headers={**headers, "X-Idempotency-Key": "step-exact-190"},
    )
    assert r190.status_code == 200
    assert r190.get_json()["step_count"] == 190
    assert fake_db.table("step_logs").execute().data[-1]["step_count"] == 190

    r0 = client.post(
        "/steps/log",
        json={"step_count": 0, "log_date": "2026-12-06"},
        headers={**headers, "X-Idempotency-Key": "step-exact-0"},
    )
    assert r0.status_code == 200
    assert r0.get_json()["step_count"] == 0
    assert fake_db.table("step_logs").execute().data[-1]["step_count"] == 0

    # Negative or decimal step counts are rejected with 400
    r_neg = client.post(
        "/steps/log",
        json={"step_count": -10, "log_date": "2026-12-06"},
        headers={**headers, "X-Idempotency-Key": "step-neg"},
    )
    assert r_neg.status_code == 400
    assert r_neg.get_json()["ok"] is False

    r_dec = client.post(
        "/steps/log",
        json={"step_count": 190.5, "log_date": "2026-12-06"},
        headers={**headers, "X-Idempotency-Key": "step-dec"},
    )
    assert r_dec.status_code == 400
    assert r_dec.get_json()["ok"] is False


def test_steps_save_updates_same_day_and_persists_on_reload():
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)
    headers = {"Accept": "application/json", "X-Requested-With": "fetch"}
    day = "2026-12-06"
    for count in (100, 192):
        result = client.post("/steps/log", json={"step_count": count, "log_date": day}, headers=headers)
        assert result.status_code == 200
        assert result.get_json()["step_count"] == count
    rows = fake_db.table("step_logs").eq("log_date", day).execute().data
    assert len(rows) == 1 and rows[0]["step_count"] == 192
    assert 'data-step-count="192"' in client.get("/calendar?date=" + day).get_data(as_text=True)
    result = client.post("/steps/add", json={"steps_to_add": 1000, "log_date": day}, headers=headers)
    assert result.status_code == 200
    rows = fake_db.table("step_logs").eq("log_date", day).execute().data
    assert len(rows) == 1 and rows[0]["step_count"] == 1192
    assert 'data-step-count="1192"' in client.get("/calendar?date=" + day).get_data(as_text=True)
    assert 'data-step-count="0"' in client.get("/calendar?date=2026-12-07").get_data(as_text=True)


def test_steps_database_failure_is_logged_and_returns_error(caplog):
    from unittest.mock import patch
    app, fake_db = _test_app()
    client = app.test_client()
    _login(client)
    with patch("app.routes.main.log_steps", side_effect=RuntimeError("simulated failure")):
        response = client.post("/steps/log", json={"step_count": 192, "log_date": "2026-12-06"})
    assert response.status_code == 500
    assert response.get_json()["ok"] is False
    assert "Step save failed" in caplog.text
    assert fake_db.table("step_logs").execute().data == []


def test_newui_features_and_async_step_hooks():
    app, _ = _test_app()
    client = app.test_client()
    _login(client)
    dashboard = client.get('/dashboard').get_data(as_text=True)
    assert 'comfort-mode-btn' in dashboard
    calendar = client.get('/calendar').get_data(as_text=True)
    assert 'data-async-steps-log' in calendar
    assert 'data-async-steps-add' in calendar
    assert 'weight-logs-container' in calendar
    rules = client.get('/rules').get_data(as_text=True)
    assert 'rule-search-input' in rules
    assert app.config['SESSION_COOKIE_NAME'] == 'nutrisync_newui_session'


def test_standalone_assessment_routes():
    app, _ = _test_app()
    client = app.test_client()
    assert client.get('/assessment').status_code == 302
    _login(client)
    assert client.get('/assessment').status_code == 200
    response = client.post('/recommend', data={
        'age': '30', 'gender': 'Male', 'weight_kg': '70', 'height_cm': '170',
        'activity_level': 'Moderately Active', 'diet_type': 'Balanced',
    })
    assert response.status_code == 200
    assert 'Your Personalized Nutrition Report' in response.get_data(as_text=True)


def test_empty_meal_cannot_be_completed():
    app, db = _test_app()
    client = app.test_client()
    _login(client)
    empty = next(i for i in _active_items(db) if i["food_id"] is None)
    url = f"/meal-items/{empty['meal_item_id']}/toggle"
    for path in ("/dashboard", "/calendar", "/meal-plan"):
        assert url not in client.get(path).text
    response = client.post(url, json={"target_completed": True})
    assert response.status_code == 409 and not response.json["ok"]
    assert not empty["is_completed"] and empty["completed_at"] is None


def test_superseded_plan_cannot_be_completed():
    app, db = _test_app()
    client = app.test_client()
    _login(client)
    old = next(i for i in _active_items(db) if i["meal_type"] == "Dinner")
    assert client.post("/weight/log", json={"weight_kg": 66.8}).status_code == 200
    response = client.post(f"/meal-items/{old['meal_item_id']}/toggle", json={"target_completed": True})
    assert response.status_code == 409 and not response.json["ok"]
    assert not old["is_completed"]


def test_completion_survives_new_login(monkeypatch):
    from app.routes import main
    from datetime import datetime, timezone
    class Clock(datetime):
        hour_myt = 14
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 24, cls.hour_myt - 8, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(main, 'datetime', Clock)
    monkeypatch.setattr(main, '_kl_today_iso', lambda: "2026-12-24")
    app, db = _test_app()
    client = app.test_client()
    _login(client)
    item = next(i for i in _active_items(db) if i['food_id'])
    url = f"/meal-items/{item['meal_item_id']}/toggle"
    assert client.post(url, json={'target_completed': True}).get_json()['is_completed']
    Clock.hour_myt = 20
    other = app.test_client()
    for page in (_login(other), other.get('/meal-plan'), other.get('/calendar?date=2026-12-24')):
        assert b"2026-12-24 14:00 MYT" in page.data
    assert other.post(url, json={'target_completed': True}).get_json()['completed_at'].startswith('2026-12-24T06:00')
    assert not other.post(url, json={'target_completed': False}).get_json()['is_completed']
