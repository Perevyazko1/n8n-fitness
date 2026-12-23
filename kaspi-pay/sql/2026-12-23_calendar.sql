-- kaspi-pay: платёжный календарь — ручные плановые/фактические операции и начальный остаток.
-- Логика — backend/fitness/plan.py. Идемпотентна: можно запускать повторно.
-- Откат — 2026-12-23_calendar_down.sql. kaspi_expenses / kaspi_budgets эта миграция не меняет.
-- Заменяет недельный бюджет: таблицы budget_* убирает 2026-11-27_budget_down.sql (отдельно, после дампа).

-- Ручная операция в ₽. confirmed = false: план (дата >= сегодня) или просрочено (дата < сегодня, на график
-- и в остаток не идёт). confirmed = true: факт на дату date (она не позже дня подтверждения).
CREATE TABLE IF NOT EXISTS kaspi_plan_ops (
    id           bigserial PRIMARY KEY,
    direction    text NOT NULL CHECK (direction IN ('in', 'out')),
    title        text NOT NULL,
    amount_rub   numeric(14, 2) NOT NULL CHECK (amount_rub > 0),
    date         date NOT NULL,
    article      text NOT NULL DEFAULT '',      -- статья, свободный текст («Зарплата», «Жильё»)
    comment      text,
    confirmed    boolean NOT NULL DEFAULT false,
    confirmed_at timestamptz,
    split_group  uuid,                          -- части одной разбитой операции
    key          text NOT NULL UNIQUE,          -- идемпотентность создания
    created_by   bigint,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS kaspi_plan_ops_date ON kaspi_plan_ops (date);

-- Начальный остаток: сколько денег всего в ₽ на НАЧАЛО дня date. Одна строка.
CREATE TABLE IF NOT EXISTS kaspi_plan_anchor (
    id         smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    date       date NOT NULL,
    amount_rub numeric(14, 2) NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
