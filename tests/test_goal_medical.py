from tests.test_plan_selection import PROFILE
from tests.catalog import fixture_rules
from tests.test_app import _test_app, _login, _active_items
from app.engine import run_inference_engine
from app.db.supabase_client import _normalize_food_row, _is_meal_compatible


def plan(conditions, lunch=((7,665,920),)):
    def meals(slot, constraints):
        choices = {"breakfast":[(1,410,540)], "lunch":lunch, "dinner":[(8,575,860)]}
        return [_normalize_food_row(dict(food_id=fid,meal_slot=slot,serving_size_g=300,
                    calories_kcal=kcal, potassium_mg=k, sodium_mg=100, fibre_g=8,
                    protein_g=20, fat_g=15, carbohydrates_g=60)) for fid,kcal,k in choices[slot]]
    return run_inference_engine(dict(PROFILE,chronic_diseases=conditions),catalog_rules=fixture_rules(),meal_fetcher=meals)


def test_normal_plans_scale_to_loss_range():
    w = plan([])
    assert w.meal_plan["totals"]["calories"] == 1536.2
    assert all(s["meal"]["portion_multiplier"] == .931 for s in w.meal_plan["slots"].values())


def test_medical_servings_scale_all_nutrients():
    w = plan(["Hypertension"])
    assert w.meal_plan["totals"]["calories"] == 1536.2
    for slot in w.meal_plan["slots"].values():
        assert slot["meal"]["serving_size_g"] == 279.3
        assert slot["meal"]["protein_g"] == 18.62
        assert slot["meal"]["sodium_mg"] == 93.1


def test_calorie_fit_before_optional_potassium():
    w = plan(["Hypertension"],[(7,665,920),(9,550,None)])
    lunch = w.meal_plan["slots"]["lunch"]["meal"]
    assert lunch["id"] == 9 and lunch["potassium_mg"] is None


def test_potassium_breaks_calorie_tie():
    w = plan(["Hypertension"],[(7,550,920),(9,550,None)])
    assert w.meal_plan["slots"]["lunch"]["meal"]["id"] == 7


def test_unavailable_sodium_cannot_pass_limit():
    f = _normalize_food_row(dict(meal_slot="Lunch",potassium_mg=400,sodium_mg=None))
    assert not _is_meal_compatible(f, {"chronic_diseases":["Hypertension"]},"lunch")


def test_persist_adjusted_meals():
    app, db = _test_app()
    db._tables["user_allergies"] = []
    for f in db._tables["foods"]:
        f["calories_kcal"] = 600
    c = app.test_client()
    _login(c)
    c.post("/profile", data=dict(age=21,gender="Female",height_cm=160,
        current_weight_kg=58,target_weight_kg=53,health_goal="Weight_Loss",
        chronic_diseases=["Hypertension"],activity_level="Moderately Active",diet_type="Balanced"))
    assert [i["portion_multiplier"] for i in _active_items(db)] == [.853]*3
    for url in ("/meal-plan","/dashboard","/calendar"):
        page = c.get(url)
        assert page.status_code == 200 and "0.853× serving" in page.text
    assert 'id="macro-calories-val">1535<' in c.get("/meal-plan").text
