from app.engine import run_inference_engine
from app.db.supabase_client import _is_meal_compatible, _normalize_food_row
from tests.catalog import fixture_rules
from tests.test_app import _login, _test_app

PROFILE = dict(age=21, gender="Female", height_cm=160, weight_kg=58, goal="Weight_Loss",
               activity_level="Moderately Active", diet_type="Balanced")


def recommend(choices, **kwargs):
    def meals(slot, constraints):
        return [dict(id=fid, calories=kcal, name=str(fid), meal_slot=slot,
                     carbs_g=60, protein_g=25, fat_g=17, sodium_mg=100)
                for fid,kcal in choices.get(slot, [])]
    return run_inference_engine(PROFILE, meal_fetcher=meals, catalog_rules=fixture_rules(), **kwargs)


def test_joint_selection_corrects_2000_kcal_plan():
    meals = dict(breakfast=[(409,600),(10,420)], lunch=[(177,800),(7,665)],
                 dinner=[(518,600),(240,450)])
    w = recommend(meals)
    assert w.target_calories == 1536.7
    assert w.meal_plan["totals"]["calories"] == 1535


def test_unavailable_slot_does_not_inflate_other_slots():
    w = recommend(dict(breakfast=[(1,385),(2,600)], dinner=[(3,537),(4,900)]))
    assert w.meal_plan["has_missing_slots"]
    assert w.meal_plan["totals"]["calories"] == 922
    assert w.meal_plan["slots"]["lunch"]["meal"] is None


def test_screenshot_plan_scaled_in_servings_without_inventing_grams():
    w = recommend(dict(breakfast=[(1,600)], lunch=[(2,800)], dinner=[(3,600)]))
    assert w.meal_plan["totals"]["calories"] == 1536
    for slot in w.meal_plan["slots"].values():
        assert slot["meal"]["portion_multiplier"] == .768
        assert slot["meal"]["serving_size_g"] is None


def test_rotation_keeps_the_daily_budget():
    choices = dict(breakfast=[(1,380),(2,380),(3,600)], lunch=[(4,615)], dinner=[(5,540)])
    for old,new in ((1,2),(2,1)):
        plan = recommend(choices, recent_food_ids=[old]).meal_plan
        assert plan["slots"]["breakfast"]["meal"]["id"] == new
        assert plan["totals"]["calories"] == 1535


def test_unverified_zero_group_excluded_from_restricted_plans():
    food = _normalize_food_row(dict(food_id=999, meal_slot="Lunch", calories_kcal=600,
                                    sodium_mg=0, fibre_g=0, potassium_mg=0, saturated_fat_g=0))
    assert food["nutrients_unverified"]
    assert _is_meal_compatible(food, {}, "lunch")
    for condition in ("Hypertension", "Heart Disease", "Diabetes"):
        assert not _is_meal_compatible(food, {"chronic_diseases":[condition]}, "lunch")


def test_current_plan_displays_missing_values_and_gap():
    app,db = _test_app()
    db._tables["user_medical_conditions"] = []
    for row in db._tables["foods"]:
        row.update(sodium_mg=0, fibre_g=0, potassium_mg=0, saturated_fat_g=0)
    c = app.test_client()
    _login(c)
    response = c.get("/meal-plan")
    assert response.status_code == 200
    assert 'id="meal-target-gap"' in response.text
    assert all(label+" N/A" in response.text for label in ("Na","K","Fibre"))


def test_loss_respects_ceiling_gain_and_maintain_allow_either_side():
    for goal, expected, meals in [
        ("Weight_Loss", 1525, [1525, 1537]),
        ("Weight_Gain", 2536, [2536, 2550]),
        ("Maintain", 2037, [2037, 2030]),
    ]:
        profile = dict(PROFILE, goal=goal)
        def fetch(slot, constraints):
            values = [v - 1000 for v in meals] if slot == "lunch" else [500]
            return [dict(id=i, name=slot, calories=v, meal_slot=slot) for i,v in enumerate(values)]
        w = run_inference_engine(profile, catalog_rules=fixture_rules(), meal_fetcher=fetch)
        assert w.daily_calories == 2036.7
        assert w.meal_plan["totals"]["calories"] == expected


def test_explicit_maintenance_and_missing_goal_are_distinct():
    for goal in ("Maintain", None):
        w = run_inference_engine(dict(PROFILE, goal=goal, weight_kg=95),
                                 catalog_rules=fixture_rules(), meal_fetcher=lambda *_: [])
        assert ("Rule 42" in [r.rule_id for r in w.fired_rules]) == (goal is None)
        if goal:
            assert w.target_calories == w.daily_calories
            assert w.effective_goal == "Maintain"


def test_save_maintenance_and_show_baseline():
    app,db = _test_app()
    c = app.test_client()
    _login(c)
    assert 'value="Maintain"' in c.get("/profile").text
    response = c.post("/profile", data=dict(age=21, gender="Female", height_cm=160,
        current_weight_kg=95, target_weight_kg=95, activity_level="Moderately Active",
        health_goal="Maintain", diet_type="Balanced"))
    assert response.status_code == 302
    assert db._tables["user_profiles"][0]["health_goal"] == "Maintain"
    assert 'id="maintenance-gap"' in c.get("/meal-plan").text
    assert "Goal == Maintain" in c.get("/rules").text
