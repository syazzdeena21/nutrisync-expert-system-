-- Run once on the existing database. No reset or seed required.
BEGIN;
SET LOCAL lock_timeout = '8s';
LOCK TABLE public.meal_plan_items IN SHARE ROW EXCLUSIVE MODE;
ALTER TABLE public.meal_intake_logs
  ADD COLUMN IF NOT EXISTS meal_plan_item_id bigint REFERENCES public.meal_plan_items(meal_item_id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS portion_g numeric(10,2);
CREATE UNIQUE INDEX IF NOT EXISTS nutrisync_one_intake_per_item
  ON public.meal_intake_logs(meal_plan_item_id) WHERE meal_plan_item_id IS NOT NULL;

-- Keep the UI flag and the intake in the same transaction.
CREATE OR REPLACE FUNCTION public.nutrisync_sync_intake()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
  owner_id bigint;
  day_key date;
  grams numeric;
  kcal numeric;
BEGIN
  IF NOT NEW.is_completed AND TG_OP = 'INSERT' THEN RETURN NEW; END IF;
  SELECT user_id, plan_date INTO STRICT owner_id, day_key
    FROM public.meal_plans WHERE meal_plan_id = NEW.meal_plan_id;
  IF NOT NEW.is_completed THEN
    IF OLD.is_completed THEN
      DELETE FROM public.meal_intake_logs
        WHERE meal_plan_item_id = NEW.meal_item_id AND user_id = owner_id;
      IF NOT FOUND THEN RAISE EXCEPTION 'Cannot undo intake for item %', NEW.meal_item_id; END IF;
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.food_id IS NULL OR NEW.completed_at IS NULL THEN
    RAISE EXCEPTION 'Completion requires a food and timestamp';
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.is_completed THEN
    IF OLD.completed_at IS DISTINCT FROM NEW.completed_at OR
       OLD.food_id IS DISTINCT FROM NEW.food_id OR
       OLD.portion_multiplier IS DISTINCT FROM NEW.portion_multiplier THEN
      RAISE EXCEPTION 'Undo completion before changing this serving';
    END IF;
    RETURN NEW;
  END IF;
  -- Regeneration may copy the same completed serving into a new plan.
  -- Move its link, keeping the original nutrient snapshot and timestamp.
  IF TG_OP = 'INSERT' THEN
    UPDATE public.meal_intake_logs l SET meal_plan_item_id = NEW.meal_item_id
    FROM public.meal_plan_items i JOIN public.meal_plans p USING (meal_plan_id)
    WHERE l.meal_plan_item_id = i.meal_item_id AND i.meal_item_id <> NEW.meal_item_id
      AND p.user_id = owner_id AND p.plan_date = day_key AND l.user_id = owner_id
      AND i.meal_type = NEW.meal_type AND l.food_id = NEW.food_id
      AND i.portion_multiplier = NEW.portion_multiplier AND l.consumed_at = NEW.completed_at;
    IF FOUND THEN RETURN NEW; END IF;
  END IF;
  SELECT round(f.serving_size_g * NEW.portion_multiplier,2),
         round(f.calories_kcal * NEW.portion_multiplier,2)
    INTO STRICT grams, kcal FROM public.foods f WHERE f.food_id = NEW.food_id;
  IF grams IS NULL OR kcal IS NULL THEN RAISE EXCEPTION 'Missing serving data'; END IF;
  INSERT INTO public.meal_intake_logs
    (user_id,food_id,meal_plan_item_id,consumed_at,portion_g,calories_consumed)
    VALUES (owner_id,NEW.food_id,NEW.meal_item_id,NEW.completed_at,grams,kcal);
  RETURN NEW;
END $$;
CREATE TEMP TABLE intake_install_state ON COMMIT DROP AS
SELECT 1 WHERE NOT EXISTS (
 SELECT 1 FROM pg_trigger WHERE tgrelid='public.meal_plan_items'::regclass
 AND tgname='nutrisync_intake_sync'
);
DROP TRIGGER IF EXISTS nutrisync_intake_sync ON public.meal_plan_items;
CREATE TRIGGER nutrisync_intake_sync
AFTER INSERT OR UPDATE OF is_completed,completed_at,food_id,portion_multiplier ON public.meal_plan_items
FOR EACH ROW EXECUTE FUNCTION public.nutrisync_sync_intake();

-- Recover old ticks using original times. Collapse copies from regeneration.
-- Run historical recovery only once so later undo actions stay undone.
WITH ranked AS (
  SELECT DISTINCT ON (p.user_id,p.plan_date,i.meal_type,i.food_id,i.completed_at,i.portion_multiplier)
    p.user_id,i.food_id,i.meal_item_id,i.completed_at,i.portion_multiplier
  FROM public.meal_plan_items i JOIN public.meal_plans p USING(meal_plan_id)
  CROSS JOIN intake_install_state
  WHERE i.is_completed AND i.completed_at IS NOT NULL AND i.food_id IS NOT NULL
  ORDER BY p.user_id,p.plan_date,i.meal_type,i.food_id,i.completed_at,i.portion_multiplier,
           (p.plan_status='Active') DESC, p.meal_plan_id DESC,i.meal_item_id DESC
)
INSERT INTO public.meal_intake_logs
 (user_id,food_id,meal_plan_item_id,consumed_at,portion_g,calories_consumed)
SELECT r.user_id,r.food_id,r.meal_item_id,r.completed_at,
       round(f.serving_size_g*r.portion_multiplier,2),round(f.calories_kcal*r.portion_multiplier,2)
FROM ranked r JOIN public.foods f USING(food_id)
WHERE NOT EXISTS (SELECT 1 FROM public.meal_intake_logs l WHERE l.meal_plan_item_id=r.meal_item_id);
COMMIT;
SELECT l.intake_id,l.user_id,l.food_id,l.meal_plan_item_id,i.meal_type,
       l.consumed_at AT TIME ZONE 'Asia/Kuala_Lumpur' AS consumed_myt,
       l.portion_g,l.calories_consumed
FROM public.meal_intake_logs l LEFT JOIN public.meal_plan_items i ON i.meal_item_id=l.meal_plan_item_id
ORDER BY l.consumed_at DESC LIMIT 20;
