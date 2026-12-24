NutriSync | Meal intake update
Run ONLY supabase/Meal_Intake_Sync.sql in Supabase SQL Editor before testing.
Existing completed items with a food and timestamp are imported on first run.
The database trigger writes one intake per item. Unmarking removes that intake.
Portion and kcal use the full planned serving. Time shown is the tick time in MYT.
If a profile change replaces a dish, its previous intake stays in the log.

NutriSync | Supabase knowledge base
==================================
1. Extract to a NEW folder and stop the old server on port 5000.
2. Copy the working .env beside run.py. Keep the same Supabase project.
3. Double-click start_server.bat (Windows, Python 3.12 recommended).
   After installing packages the launcher runs check_rules.py, a read-only
   SELECT on rules. Watch for "Rules OK: 61 validated, 61 active."
4. Open http://127.0.0.1:5000 and sign in with a test account.
   Inspect Clinical Logic. To deliberately refresh today's saved plan,
   open Edit Profile and save on that test account. This writes to Supabase.
   Refreshing Clinical Logic alone does not replace an existing saved plan.
   Earlier saved meal plans are not migrated.

Do not run the old SQL files under supabase. The legacy seed is incomplete
and the reset script drops tables. Use only Meal_Intake_Sync.sql for this update.
No .env, virtual environment, personal records or live credentials included.

How the application works
-------------------------
app/routes/main.py reads all rules once per relevant request. Reuse of an
inference result requires the same profile, day and rule content.
app/engine/knowledge.py validates the 61 records against grammar.json.
Rule codes identify handlers. Numeric rule_id values are used for logging.
rules_engine.py executes the ten stages using the validated snapshot.
Clinical Logic shows current inference. A newly saved adult plan writes
61 evaluation rows. The count of fired rules depends on the profile.

Supported edits, preserving the existing sentence format
--------------------------------------------------------
R03-R05 age bands, R07-R10 BMI bands, R19-R23 calorie bands.
Change adjacent boundaries together. Age uses whole years, BMI one decimal.
R11-R15 activity factors and nutrient ranges. R13 in this dump only supplies
factor and water. To move its three original Python macro ranges into the
database, use the following complete then_action in place of the short R13
text if your group approves it. The short form works without edits.

Activity_Factor = 1.55; Protein = 1.2-1.6 g/kg; Carbohydrate = 4.0-6.0 g/kg; Fat = 0.8-1.0 g/kg; Water = 40-45 mL/kg

R16-R17 BMR coefficients, R25-R26 goal adjustments, R28 calorie floor
(change condition and action together), R36 macro split, R39 sodium limit,
R58 meal shares. Splits must use positive whole percentages totalling 100.
R29, R30, R36, R42, R53, R54, R56 support is_active=false or additional
AND comparisons on Age, BMI, Daily_Calories or Target_Calories.
Example in a test copy only: Age_Group == Senior AND Age >= 70
Other rules must stay enabled in this build. Invalid data stops inference.

Limits
------
This is a bounded interpreter. Free-text edits, new rule codes, changes to
layer order, new formula structures or new food restrictions require a
corresponding grammar and Python implementation. The adult access guard,
medical and allergy filters, output events and meal selection algorithms
remain implemented in Python. No database text runs as executable code.
Rule syntax checks do not establish nutritional or clinical correctness.

Verification
------------
Run .venv\\Scripts\\python.exe -m pytest tests/test_rules_engine.py tests/test_dynamic.py -q
The 40 focused tests use local fixtures and a simulated Supabase client.
They cover all 61 rule codes across profiles, R25 changes without code edits,
R58 distribution, active flags, rejection of invalid input, logged IDs,
authenticated pages and selection of soft meals for seniors.
Run the complete suite with .venv\Scripts\python.exe -m pytest -q
93 tests passed locally with simulated Supabase data. See TESTS.txt.
No live database was contacted during development.

Meal planning update
--------------------
After signing in to a test account, open Edit Profile, verify the inputs
and press Save & Update Plan. This regenerates today's active plan. It may
replace today's choices and completion marks for changed foods. Prior dates
are left alone. No import or SQL change is required.

Daily ranges and portions
The app applies these percentages to the final target after database rules.
Weight Loss 98–100%, Weight Gain 98–102%, Maintain 99–101%.
R28 still sets the minimum and gain must stay above maintenance.
These percentages and portion bounds are application settings in
app/engine/portions.py. They do not change the 61 rules.

The planner keeps suitable full servings. Otherwise it tries a shared
multiplier, then individual portions when nutrient limits bind. Multipliers
are 0.500–2.250 in steps of 0.001. Gram estimates appear when available.
Calories and nutrients are proportional estimates. R58 sets the preferred
split. Actual shares can differ. Swaps recalculate the replacement only.
A swap outside the daily range for a complete plan is rejected.
Medical and allergy filters remain mandatory. Optional nutrient coverage
is a tie-breaker for relevant users. A fallback search tries up to 20
choices per slot near the R58 allocation. If no suitable combination is
found, the plan is marked incomplete. This is a bounded search and does
not prove there is no mathematical solution. Missing slots are not filled
by increasing other portions.

When sodium, potassium, fibre and saturated fat are all zero or missing,
the app treats the group as unverified. It shows N/A for these values
and excludes those dishes for hypertension, heart disease and diabetes.
With sparse records this may leave empty slots. This heuristic cannot
validate the source data or replace missing nutritional measurements.

Explicit Maintain is stored as Maintain, supported by the supplied dump.
It uses the baseline action of R27 without triggering the unset-goal default
in R42. The database wording of R27 still says "Goal is not set". Clinical
Logic identifies the explicit Maintain case. R28 still applies. Previously
saved goals are not migrated. Select the intended goal and save the profile.

