-- Откат 2026-12-30_op_active.sql. Сначала откатить api: plan.py читает колонку. Выключенные операции снова пойдут в прогноз.
ALTER TABLE kaspi_plan_ops DROP COLUMN IF EXISTS active;
