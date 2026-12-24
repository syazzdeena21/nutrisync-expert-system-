-- NutriSync PostgreSQL / Supabase Schema
-- Strictly aligned with Variable_2.docx (Layers 1–10 rules)

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.meals (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL UNIQUE,
    meal_slot TEXT NOT NULL CHECK (meal_slot IN ('breakfast', 'lunch', 'dinner')),

    -- Macronutrients and Sodium (Rules 39, 57, 58, 59)
    calories NUMERIC(7, 2) NOT NULL CHECK (calories >= 0),
    protein_g NUMERIC(6, 2) NOT NULL CHECK (protein_g >= 0),
    carbs_g NUMERIC(6, 2) NOT NULL CHECK (carbs_g >= 0),
    fat_g NUMERIC(6, 2) NOT NULL CHECK (fat_g >= 0),
    sodium_mg NUMERIC(7, 2) NOT NULL CHECK (sodium_mg >= 0),

    -- Diet Types (Rules 33–38)
    diet_types TEXT[] NOT NULL DEFAULT '{}' CHECK (
        diet_types <@ ARRAY[
            'Keto',
            'Vegan',
            'High Protein',
            'Balanced',
            'Mediterranean',
            'Vegetarian'
        ]::TEXT[]
    ),

    -- Allergens Present (Rules 44–50)
    allergens_present TEXT[] NOT NULL DEFAULT '{}' CHECK (
        allergens_present <@ ARRAY[
            'Nut Allergy',
            'Seed Allergy',
            'Seafood Allergy',
            'Pepper Allergy',
            'Gluten Allergy',
            'Lactose Intolerance',
            'Alpha-gal Syndrome'
        ]::TEXT[]
    ),

    -- Positive Trait Flags (Rules 35, 37, 39–42, 53–56)
    is_high_fibre_complex_carb BOOLEAN NOT NULL DEFAULT FALSE,        -- Rule 40 (Diabetes)
    is_high_fibre_low_cal BOOLEAN NOT NULL DEFAULT FALSE,             -- Rule 42 (Obesity)
    is_potassium_rich BOOLEAN NOT NULL DEFAULT FALSE,                 -- Rule 39 (Hypertension)
    is_low_sat_fat BOOLEAN NOT NULL DEFAULT FALSE,                    -- Rule 41 (Heart Disease)
    is_soft_easy_digest BOOLEAN NOT NULL DEFAULT FALSE,               -- Rule 56 (Senior)
    is_legume_tofu_tempeh_poultry_egg BOOLEAN NOT NULL DEFAULT FALSE, -- Rules 35, 37, 53–55

    -- Exclusion & Caution Flags (Rules 33, 34, 38, 39, 40, 41, 46, 47, 50)
    has_mammalian_meat_or_byproduct BOOLEAN NOT NULL DEFAULT FALSE,   -- Rules 34, 38, 50
    has_high_fat_dairy_caution BOOLEAN NOT NULL DEFAULT FALSE,        -- Rule 50 (Alpha-gal caution)
    has_grain_or_starchy_or_sugar BOOLEAN NOT NULL DEFAULT FALSE,     -- Rules 33, 40
    has_processed_or_fried BOOLEAN NOT NULL DEFAULT FALSE,            -- Rules 39, 41
    has_seafood_sauce_or_paste BOOLEAN NOT NULL DEFAULT FALSE,        -- Rule 46 (fish/oyster sauce, belacan, budu)
    has_pepper_or_sambal BOOLEAN NOT NULL DEFAULT FALSE,              -- Rule 47 (bell pepper, chilli, cayenne, paprika, black pepper, sambal)

    -- Guidance, Ingredients, and Preparation Details (Rules 48, 49)
    substitution_notes TEXT NOT NULL DEFAULT '',
    ingredients TEXT[] NOT NULL DEFAULT '{}',
    preparation_notes TEXT NOT NULL DEFAULT '',

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes to optimize slot, diet, and allergen filtering
CREATE INDEX IF NOT EXISTS idx_meals_meal_slot ON public.meals (meal_slot);
CREATE INDEX IF NOT EXISTS idx_meals_diet_types ON public.meals USING GIN (diet_types);
CREATE INDEX IF NOT EXISTS idx_meals_allergens_present ON public.meals USING GIN (allergens_present);

-- Grant read access for NutriSync publishable/anon and authenticated roles
GRANT USAGE ON SCHEMA public TO anon, authenticated;
GRANT SELECT ON TABLE public.meals TO anon, authenticated;

ALTER TABLE public.meals ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow read access to meals" ON public.meals;
CREATE POLICY "Allow read access to meals"
    ON public.meals
    FOR SELECT
    TO anon, authenticated
    USING (true);
