-- Откат 2026-12-23_calendar.sql: удаляет только таблицы календаря. Остальные kaspi_* не трогает.
-- ВНИМАНИЕ: внесённые операции и начальный остаток пропадут — перед откатом сделай pg_dump -t 'kaspi_plan_*'.
DROP TABLE IF EXISTS kaspi_plan_ops;
DROP TABLE IF EXISTS kaspi_plan_anchor;
