-- 008: daily energy from Garmin's dailysummaries (calories.burnedActive / burnedResting).
-- Nullable: older days and days Garmin has no summary for stay NULL.

ALTER TABLE wellness_day ADD COLUMN active_kcal INTEGER;
ALTER TABLE wellness_day ADD COLUMN resting_kcal INTEGER;
