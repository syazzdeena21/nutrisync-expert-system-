"""Goal ranges on the final target. All portion factors use the DB's 0.001 step."""
from math import ceil, floor

GOAL_PERCENT = {"Weight_Loss": (98, 100), "Weight_Gain": (98, 102), "Maintain": (99, 101)}


def goal_window(target, goal):
    lo, hi = GOAL_PERCENT[goal or "Maintain"]
    return target * lo / 100, target * hi / 100


def calorie_policy(wm):
    goal = wm.effective_goal or "Maintain"
    lo, hi = goal_window(wm.target_calories, goal)
    lo = max(lo, wm.kb.values[28][0])
    if goal == "Weight_Gain":
        lo = max(lo, wm.daily_calories + .01)
    return dict(goal=goal, percentages=GOAL_PERCENT[goal],
                lower=round(lo, 6), upper=round(hi, 6), target=wm.target_calories)


def energy_state(policy, total, complete):
    if not complete:
        return "Incomplete plan"
    if total < policy["lower"] - 1e-7:
        return "Below range"
    if total > policy["upper"] + 1e-7:
        return "Above range"
    return "Within range"


def portion_factor(foods, constraints, fixed=()):
    """Return a shared factor, or None if the selected set violates a mandatory limit.
    Fixed dishes already represent the saved servings and must never be scaled twice.
    """
    policy = constraints["calorie_policy"]
    def amount(food, key):
        alias = {"calories":"calories_kcal", "carbs_g":"carbohydrates_g"}.get(key, key)
        return float(food.get(key, food.get(alias, 0)) or 0)
    def total(rows, key):
        return sum(amount(f, key) for f in rows)

    minimum, maximum = .5, 2.25
    conditions = set(constraints.get("chronic_diseases", []))
    # Daily limits include the other two meals when changing a single dish.
    for key, limit in constraints.get("daily_caps", {}).items():
        remaining = limit - total(fixed, key)
        if remaining < -1e-7:
            return None
        quantity = total(foods, key)
        if quantity > 0:
            maximum = min(maximum, remaining / quantity)
        for food in foods:
            missing = food.get("missing_nutrients", ())
            is_unverified = bool(food.get("nutrients_unverified"))
            if "Hypertension" in conditions:
                if not is_unverified and "sodium_mg" not in missing and food.get("sodium_mg") is not None:
                    share = constraints["meal_shares"][food["meal_slot"].lower()]
                    limit = constraints["daily_sodium_limit_mg"] * share
                    sodium = amount(food, "sodium_mg")
                    if sodium > 0:
                        maximum = min(maximum, (limit - .001) / sodium)
            if "Heart Disease" in conditions:
                if not is_unverified and "saturated_fat_g" not in missing and food.get("saturated_fat_g") is not None:
                    saturated = amount(food, "saturated_fat_g")
                    if saturated > 0:
                        maximum = min(maximum, 5.0 / saturated)

    cap = floor(maximum * 1000 + 1e-8)
    start = ceil(minimum * 1000)
    if cap < start:
        return None
    kcal = total(foods, "calories")
    other = total(fixed, "calories")
    # Never increase a partial plan to compensate for an empty slot.
    if len(foods) + len(fixed) != 3 or kcal <= 0:
        return min(1000, cap) / 1000
    first = max(start, ceil((policy["lower"] - other) * 1000 / kcal - 1e-8))
    last = min(cap, floor((policy["upper"] - other) * 1000 / kcal + 1e-8))
    if first <= 1000 <= last:
        return 1.0
    desired = (policy["target"] - other) * 1000 / kcal
    if first <= last:
        return max(first, min(last, round(desired))) / 1000
    # Preserve the real nearest amount for a visibly flagged, out-of-range plan.
    return max(start, min(cap, round(desired))) / 1000


def serving(food, factor):
    if factor == 1 and not food.get("serving_size_g"):
        return food
    item = dict(food, portion_multiplier=factor)
    for key in ("serving_size_g", "calories_kcal", "calories", "carbohydrates_g",
                "carbs_g", "protein_g", "fat_g", "sodium_mg", "potassium_mg",
                "fibre_g", "saturated_fat_g"):
        if item.get(key) is not None:
            item[key] = round(float(item[key]) * factor, 3)
    grams = item.get("serving_size_g")
    item["portion_label"] = f"Approx. {grams:.0f} g · {factor:g}× serving" if grams else f"{factor:g}× serving"
    return item


def fit_servings(foods, constraints):
    """Try uniform portions first, then redistribute the remaining budget by slot."""
    from itertools import permutations
    policy = constraints["calorie_policy"]
    factor = portion_factor(foods, constraints)

    def measure(scales):
        meals = [serving(f, scale) for f, scale in zip(foods, scales)]
        energy = sum(float(m.get("calories", m.get("calories_kcal", 0))) for m in meals)
        for key, limit in constraints.get("daily_caps", {}).items():
            alias = "carbohydrates_g" if key == "carbs_g" else key
            if sum(float(m.get(key, m.get(alias)) or 0) for m in meals) > limit + 1e-8:
                return None
        return (energy_state(policy, energy, True) != "Within range",
                abs(energy - policy["target"]), sum(abs(s-1) for s in scales)), scales

    if factor is None:
        return None
    best = measure([factor] * len(foods))
    if len(foods) != 3 or (best and not best[0][0]):
        return best
    if not constraints.get("daily_caps") and not constraints.get("chronic_diseases"):
        return best
    # A binding nutrient limit can make uniform scaling suboptimal. Reserve a
    # minimum serving for each dish, then try all six orders of allocation.
    for order in permutations(range(3)):
        scales = [.5] * len(foods)
        for i in order:
            fixed = [serving(f, scales[j]) for j, f in enumerate(foods) if i != j]
            value = portion_factor([foods[i]], constraints, fixed)
            if value is None:
                break
            scales[i] = value
        else:
            fit = measure(scales)
            if fit and (best is None or fit[0] < best[0]):
                best = fit
    return best
