import pytest
from tests.catalog import fixture_rules
from tests.test_app import _test_app
from app.engine.knowledge import RuleError
from app.engine.rules_engine import run_inference_engine, build_rule_evaluations_payload

PROFILE = dict(age=25, weight_kg=70, height_cm=175, gender="Male",
               activity_level="Moderately Active", goal="Weight_Loss", diet_type="Balanced")


def run(rows, **changes):
    return run_inference_engine(dict(PROFILE, **changes), catalog_rules=rows,
                                meal_fetcher=lambda slot, constraints: [])


def test_condition_action_and_identity():
    rows = fixture_rules()
    before = run(rows)
    rows[2]["if_condition"] = "Age >= 18 AND Age <= 25"
    rows[3]["if_condition"] = "Age >= 26 AND Age <= 59"
    rows[24]["then_action"] = "Target_Calories = Daily_Calories - 300"
    after = run(rows[::-1])
    assert before.age_group == "Adult" and after.age_group == "Young Adult"
    assert after.target_calories == pytest.approx(before.target_calories + 200)
    payload = build_rule_evaluations_payload(after, rows)
    assert len({r["rule_id"] for r in payload}) == 61
    assert payload[2]["rule_id"] == 18 and payload[2]["is_fired"]
    assert payload[3]["is_fired"] is False
    assert before.kb.values[25] == (500,)


def test_calculation_chain():
    rows = fixture_rules()
    rows[12]["then_action"] = "Factor = 1.6; Water = 41-46 mL/kg"
    rows[35]["then_action"] = "Split ~45% Carbs / 25% Protein / 30% Fat"
    rows[38]["then_action"] = "Sodium < 1800 mg/day; prioritize potassium"
    rows[57]["then_action"] = "Breakfast 30%, Lunch 40%, Dinner 30%"
    w = run(rows, chronic_diseases=["Hypertension"])
    assert w.daily_calories == round(w.bmr * 1.6, 2)
    assert w.nutrient_targets.water_range_l == (2.87, 3.22)
    assert w.active_constraints["daily_sodium_limit_mg"] == 1800
    assert w.nutrient_targets.carbs_target_g == round(w.target_calories*.45/4, 1)
    assert w.meal_plan["slots"]["breakfast"]["target_calories"] == round(w.target_calories*.3, 2)


def test_disabled_preference():
    rows = fixture_rules()
    rows[55]["is_active"] = False
    w = run(rows, age=65)
    assert not w.active_constraints["prefer_soft"]
    assert all(r.rule_id != "Rule 56" for r in w.fired_rules)


@pytest.mark.parametrize("n,key,value", [
    (58,"then_action","Breakfast 30%, Lunch 40%, Dinner 35%"),
    (25,"then_action","arbitrary code"), (44,"is_active",False),
    (4,"if_condition","Age >= 26 AND Age <= 59"),
    (3,"rule_code","R01"), (3,"rule_id",1), (3,"layer_number",10)])
def test_invalid_catalog(n,key,value):
    rows = fixture_rules()
    rows[n-1][key] = value
    with pytest.raises(RuleError):
        run(rows)


def test_no_fallback():
    with pytest.raises(RuleError):
        run([])


def test_authenticated_routes_and_refresh():
    app, db = _test_app()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = 1
    old = client.post("/api/recommend", json=PROFILE)
    assert old.status_code == 200, old.data
    db._tables["rules"][24]["then_action"] = "Target_Calories = Daily_Calories - 300"
    new = client.post("/api/recommend", json=PROFILE)
    assert new.json["target_calories"] == pytest.approx(old.json["target_calories"] + 200)
    page = client.get("/rules")
    assert page.status_code == 200 and b"Daily_Calories - 300" in page.data
    assert client.get("/meal-plan").status_code == 200
    assert client.get("/dashboard").status_code == 200


def test_optional_extra_condition_and_full_r13():
    rows = fixture_rules()
    rows[12]["then_action"] = rows[11]["then_action"]
    rows[55]["if_condition"] += " AND Age >= 70"
    assert not run(rows, age=65).active_constraints["prefer_soft"]
    assert run(rows, age=70).active_constraints["prefer_soft"]
    assert run(rows).activity_factor == 1.375


def test_persist_uses_exact_catalog():
    from app.routes.main import _persist_plan_and_inference
    app, db = _test_app()
    with app.test_request_context("/"):
        w = run(db._tables["rules"])
        _persist_plan_and_inference(1, w, db, force_regenerate=True)
        saved = db._tables["rule_evaluations"]
        assert len(saved) == 61
        assert {r["rule_id"] for r in saved if r["is_fired"]} == {
            w.kb.rows[int(fr.rule_id.split()[-1])]["rule_id"] for fr in w.fired_rules
        }


def test_61_rules_reachable_across_profiles():
    from tests.test_rules_engine import _full_slot_meals
    from tests.test_supabase_client import FakeSupabaseClient
    from app.engine.facts import VALID_ALLERGIES
    rows = fixture_rules()
    scenarios = [
        dict(age=17),
        dict(age=19, gender="Female", activity_level="Sedentary", weight_kg=40),
        dict(age=65, diet_type="Vegan", activity_level="Lightly Active",
             allergies=["Nut Allergy", "Seed Allergy"], weight_kg=60),
        dict(weight_kg=80, diet_type="Keto", chronic_diseases=["Hypertension","Diabetes"]),
        dict(weight_kg=95, goal=None, activity_level="Athlete", diet_type="Mediterranean"),
        dict(weight_kg=95, goal="Weight_Gain", activity_level="Very Active",
             diet_type="High Protein", allergies=["Alpha-gal Syndrome"]),
        dict(goal=None, diet_type="Vegetarian", allergies=list(VALID_ALLERGIES),
             chronic_diseases=["Heart Disease"]),
        dict(activity_level="Sedentary", age=40, weight_kg=65),
        dict(activity_level="Lightly Active", age=35, weight_kg=65),
        dict(activity_level="Moderately Active", weight_kg=75),
        dict(activity_level="Very Active", weight_kg=80),
    ]
    seen = set()
    for profile in scenarios:
        w = run(rows, **profile)
        seen.update(int(r.rule_id.split()[-1]) for r in w.fired_rules)
    w = run_inference_engine(PROFILE, catalog_rules=rows, client=FakeSupabaseClient(_full_slot_meals()))
    seen.update(int(r.rule_id.split()[-1]) for r in w.fired_rules)
    assert set(range(1,62)) - seen == set()
