-- kaspi-pay: ручную операцию можно выключить, не удаляя (сравнить прогноз с ней и без неё).
-- active = false: строка остаётся в таблице, но на график, в остаток и в просроченные не идёт. Логика — backend/fitness/plan.py.
-- Идемпотентна. Применять ДО деплоя api: plan.py читает колонку. Откат — 2026-12-30_op_active_down.sql.
ALTER TABLE kaspi_plan_ops ADD COLUMN IF NOT EXISTS active boolean NOT NULL DEFAULT true;
