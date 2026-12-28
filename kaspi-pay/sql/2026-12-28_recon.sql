-- kaspi-pay: сверка — сколько денег реально лежит по источникам против остатка календаря на сегодня.
-- Логика — backend/fitness/plan.py (recon_*). Идемпотентна. Откат — 2026-12-28_recon_down.sql.
-- Другие таблицы не меняет: сверка только записывает разницу, остаток календаря сама не правит.
CREATE TABLE IF NOT EXISTS kaspi_recon (
    id           bigserial PRIMARY KEY,
    date         date NOT NULL,                 -- день сверки по Вьетнаму
    items        jsonb NOT NULL,                -- [{source, currency: RUB|KZT|VND, amount, rate, rub}]
    total_rub    numeric(14, 2) NOT NULL,       -- сумма источников в ₽ по курсу ЦБ на момент сверки
    expected_rub numeric(14, 2),                -- «Остаток сегодня» календаря на момент сверки; NULL — остатка не было
    diff_rub     numeric(14, 2),                -- total_rub − expected_rub
    key          text NOT NULL UNIQUE,          -- идемпотентность сохранения
    created_by   bigint,
    created_at   timestamptz NOT NULL DEFAULT now()
);
