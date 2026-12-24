"""Bounded interpreter for the existing NutriSync rule language.

grammar.json defines supported sentence forms, not default parameter values.
Never interpret a database string as Python or SQL.
"""
import json
import operator
import re
from pathlib import Path

GRAMMAR = json.loads(Path(__file__).with_name("grammar.json").read_text())
OPS = {"<": operator.lt, "<=": operator.le, ">=": operator.ge, ">": operator.gt}
# A disabled safety or mandatory calculation must never silently weaken filtering.
OPTIONAL = {29, 30, 36, 42, 53, 54, 56}


class RuleError(ValueError):
    pass


def parse(template, text, code):
    pattern = r"(\d{1,6}(?:\.\d{1,6})?)".join(
        re.escape(part) for part in template.split("{n}")
    )
    match = re.fullmatch(pattern, " ".join(str(text).split()))
    if not match:
        raise RuleError(f"{code}: unsupported rule syntax")
    return tuple(map(float, match.groups()))


class Knowledge:
    def __init__(self, catalog):
        self.rows = {}
        self.values = {}
        for source in catalog:
            code = source.get("rule_code")
            if code not in GRAMMAR or source.get("rule_id") is None:
                raise RuleError("Invalid rule code or missing ID")
            n = int(code[1:])
            layer, condition, action = GRAMMAR[code]
            row = dict(source)
            if n in self.rows or row.get("layer_number") != layer:
                raise RuleError(f"{code}: duplicate code or wrong layer")
            if not isinstance(row.get("is_active"), bool):
                raise RuleError(f"{code}: expected a boolean is_active")
            if not row["is_active"] and n not in OPTIONAL:
                raise RuleError(f"{code}: required rule disabled")
            for key in ("if_condition", "then_action"):
                row[key] = " ".join(str(row.get(key, "")).split())
            # Optional rules may be narrowed with additional numeric comparisons.
            main = row["if_condition"]
            if n in OPTIONAL and main.startswith(condition + " AND "):
                rest = main[len(condition)+5:].split(" AND ")
                for clause in rest:
                    if not re.fullmatch(r"(Age|BMI|Daily_Calories|Target_Calories) (<=|>=|<|>) [0-9]{1,6}(?:[.][0-9]{1,6})?", clause):
                        raise RuleError(f"{code}: invalid extra condition")
                main = condition
            parse(condition, main, code)
            if n == 13 and row["then_action"].startswith("Activity_Factor = "):
                action = GRAMMAR["R12"][2]
            self.values[n] = parse(action, row["then_action"], code)
            self.rows[n] = row
        if len({r["rule_id"] for r in self.rows.values()}) != len(GRAMMAR):
            raise RuleError("Expected 61 distinct rule codes and IDs")
        for indices, step, start in [((3,4,5), 1, 18), ((7,8,9,10), 0.1, None),
                                     ((19,20,21,22,23), 0, None)]:
            for n in indices:
                limits = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", self.rows[n]["if_condition"])]
                if start is not None and abs(limits[0]-start) > 1e-7:
                    raise RuleError(f"R{n:02d}: gap or overlap between rules")
                if len(limits) > 1 and (limits[-1] < limits[0] or (not step and limits[-1] == limits[0])):
                    raise RuleError(f"R{n:02d}: reversed range")
                if step and any(abs(v/step-round(v/step)) > 1e-7 for v in limits):
                    raise RuleError(f"R{n:02d}: unsupported precision")
                start = limits[-1] + (0 if n == 7 else step)
        for n in (36, 58):
            parts = self.values[n]
            if sum(parts) != 100 or min(parts) <= 0 or any(x != int(x) for x in parts):
                raise RuleError(f"R{n}: expected whole percentages totalling 100")
        for n in (16, 17, 25, 26, 28, 39):
            if min(self.values[n]) <= 0:
                raise RuleError(f"R{n}: expected positive coefficients")
        if float(self.rows[28]["if_condition"].split()[-1]) != self.values[28][0]:
            raise RuleError("R28: inconsistent calorie floor")
        for n in range(11, 16):
            self.activity(n)

    def activity(self, n):
        factor, *bounds = self.values[n]
        # R13 in the original export only specifies factor and water.
        if n == 13 and len(bounds) == 2:
            bounds = [1.2, 1.6, 4.0, 6.0, 0.8, 1.0] + bounds
        pairs = list(zip(bounds[::2], bounds[1::2]))
        if factor <= 0 or len(pairs) != 4 or any(not 0 < a <= b for a,b in pairs):
            raise RuleError(f"R{n}: invalid activity values")
        return dict(rule_id=f"Rule {n}", factor=factor, protein_g_per_kg=pairs[0],
                    carbs_g_per_kg=pairs[1], fat_g_per_kg=pairs[2], water_ml_per_kg=pairs[3])

    def match(self, n, wm):
        row = self.rows[n]
        if not row["is_active"]:
            return False
        p = wm.raw_inputs
        facts = {"Age": p.age, "BMI": wm.bmi, "BMI_Category": wm.bmi_category,
                 "Gender": p.gender, "Activity_Level": p.activity_level,
                 "Daily_Calories": wm.daily_calories, "Target_Calories": wm.target_calories,
                 "Goal": p.goal, "Diet_Type": p.diet_type, "Age_Group": wm.age_group,
                 "Allergy": p.allergies, "Chronic_Disease": p.chronic_diseases}

        def test(expr):
            if expr.startswith("(") and expr.endswith(")"):
                return any(test(x) for x in expr[1:-1].split(" OR "))
            if expr == "Goal is not set":
                # R27 supplies the zero-adjustment baseline. R42 requires a truly unset goal.
                return p.goal is None or (n == 27 and p.goal == "Maintain")
            if expr == "More than one Chronic_Disease selected":
                return len(set(p.chronic_diseases)) > 1
            if " == " in expr:
                key, expected = expr.split(" == ")
                value = facts[key]
                return expected in value if isinstance(value, list) else value == expected
            tokens = expr.split()
            def numeric(token):
                return facts[token] if token in facts else float(token)
            return all(OPS[tokens[i]](numeric(tokens[i-1]), numeric(tokens[i+1]))
                       for i in range(1, len(tokens), 2))

        return all(test(x) for x in row["if_condition"].split(" AND "))

    def select(self, wm, first, last):
        matches = [n for n in range(first, last+1) if self.match(n, wm)]
        if len(matches) != 1:
            raise RuleError(f"R{first:02d}–R{last:02d}: expected one matching rule")
        return matches[0]

    def assign(self, wm, field, first, last):
        n = self.select(wm, first, last)
        row = self.rows[n]
        setattr(wm, field, row["then_action"].split(" = ")[1])
        from .facts import LAYER_NAMES
        wm.log_rule(f"Rule {n}", LAYER_NAMES[row["layer_number"]],
                    row["if_condition"], row["then_action"])
