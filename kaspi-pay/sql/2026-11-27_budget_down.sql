-- Откат 2026-11-27_budget.sql: удаляет только таблицы budget_*. kaspi_* не трогает.
-- ВНИМАНИЕ: введённые платежи, остатки, доходы и переводы пропадут — перед откатом сделай pg_dump -t 'budget_*'.
DROP TABLE IF EXISTS budget_weeks;
DROP TABLE IF EXISTS budget_goal_moves;
DROP TABLE IF EXISTS budget_goals;
DROP TABLE IF EXISTS budget_balances;
DROP TABLE IF EXISTS budget_transfers;
DROP TABLE IF EXISTS budget_income;
DROP TABLE IF EXISTS budget_reserve_moves;
DROP TABLE IF EXISTS budget_recurring;
DROP TABLE IF EXISTS budget_accounts;
DROP TABLE IF EXISTS budget_settings;
