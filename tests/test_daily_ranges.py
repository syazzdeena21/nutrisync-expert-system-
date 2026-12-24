from types import SimpleNamespace
import pytest
from app.engine.portions import goal_window, energy_state, portion_factor, fit_servings, serving
from app.routes.main import _replacement_options
from tests.test_plan_selection import recommend


@pytest.mark.parametrize("goal,lo,hi", [
    ("Weight_Loss", 1960, 2000), ("Weight_Gain", 1960, 2040), ("Maintain", 1980, 2020)])
def test_inclusive_windows(goal, lo, hi):
    assert goal_window(2000, goal) == (lo, hi)
    policy = dict(target=2000, lower=lo, upper=hi)
    for value in [lo, hi]:
        assert energy_state(policy, value, True) == "Within range"
    assert energy_state(policy, lo-.01, True) == "Below range"
    assert energy_state(policy, hi+.01, True) == "Above range"


def test_upscale_all_servings():
    dishes = [dict(calories_kcal=500, serving_size_g=250, protein_g=10)]*3
    c = dict(calorie_policy=dict(lower=1764, upper=1836, target=1800))
    factor = portion_factor(dishes, c)
    assert factor == 1.2
    food = serving(dishes[0], factor)
    assert (food['calories_kcal'], food['serving_size_g'], food['protein_g']) == (600,300,12)


def test_sodium_blocks_uniform_increase():
    dishes = [dict(meal_slot=k, sodium_mg=n, calories_kcal=500)
              for k,n in zip(['breakfast','lunch','dinner'], [490,200,200])]
    c = dict(calorie_policy=dict(lower=1764, upper=1836, target=1800),
             chronic_diseases=['Hypertension'], daily_sodium_limit_mg=2000,
             meal_shares=dict(breakfast=.25,lunch=.4,dinner=.35))
    score, factors = fit_servings(dishes, c)
    assert not score[0]
    assert 490*factors[0] < 500
    assert 1764 <= sum(factors)*500 <= 1836


def test_fixed_servings_and_cap_on_swap():
    items = [dict(meal_item_id=i,food_id=i,portion_multiplier=.8) for i in (1,2,3)]
    catalog = [dict(food_id=i,calories_kcal=500,carbohydrates_g=50) for i in range(1,5)]
    c = dict(calorie_policy=dict(lower=1485,upper=1515,target=1500),
             daily_caps=dict(carbs_g=150))
    result = SimpleNamespace(active_constraints=c)
    assert _replacement_options(catalog, dict(items=items), 3, result, [4])[4][1] == 1.4
    assert all(it['portion_multiplier'] == .8 for it in items)
    c['daily_caps']['carbs_g'] = 140
    assert not _replacement_options(catalog, dict(items=items), 3, result, [4])


def test_no_false_recommendation_if_all_foods_too_large():
    w = recommend({k:[(i,1200)] for i,k in enumerate(['breakfast','lunch','dinner'])})
    assert w.meal_plan['range_status'] == 'Incomplete plan'
    assert all(slot['meal'] is None for slot in w.meal_plan['slots'].values())
    assert 'calorie range' in w.meal_plan['fallback_message']
