-- kaspi-pay: недельный бюджет — регулярные платежи, резерв (копилки), доходы, переводы между своими
-- счетами, остатки и сверка, цель «Подушка». Логика — backend/fitness/budget.py.
-- Идемпотентна: можно запускать повторно. Откат — 2026-11-27_budget_down.sql (трогает только budget_*).
-- kaspi_expenses / kaspi_* эта миграция не меняет.

CREATE TABLE IF NOT EXISTS budget_settings (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO budget_settings (key, value) VALUES
    ('weekly_salary_rub', 'null'),     -- ориентир: план дохода недели без записи и цель подушки
    ('min_life_limit_rub', '0'),       -- лимит на жизнь в неделю пятой пятницы
    ('savings_weekly_rub', '0'),       -- накопления в обычную неделю
    ('reconcile_tolerance_rub', '100') -- разница меньше — «сходится»
ON CONFLICT (key) DO NOTHING;

-- Счета. Остатки и движения хранятся в валюте счёта.
CREATE TABLE IF NOT EXISTS budget_accounts (
    code       text PRIMARY KEY,
    label      text NOT NULL,
    currency   text NOT NULL CHECK (currency IN ('RUB', 'VND', 'KZT')),
    kaspi_card text,                    -- какая «карта» kaspi_expenses — траты этого счёта
    sort       smallint NOT NULL DEFAULT 0
);
INSERT INTO budget_accounts (code, label, currency, kaspi_card, sort) VALUES
    ('salary_bank', 'Банк зарплаты', 'RUB', NULL, 1),
    ('kaspi_2956', 'Kaspi Андрей', 'KZT', '2956', 2),
    ('kaspi_9246', 'Kaspi Яна', 'KZT', '9246', 3),
    ('cash', 'Наличные', 'VND', 'cash', 4)
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS budget_recurring (
    id         bigserial PRIMARY KEY,
    name       text NOT NULL,
    amount     numeric(14, 2) NOT NULL CHECK (amount > 0),
    currency   text NOT NULL DEFAULT 'RUB' CHECK (currency IN ('RUB', 'VND', 'KZT')),
    period     text NOT NULL CHECK (period IN ('weekly', 'biweekly', 'monthly')),
    due_day    smallint CHECK (due_day BETWEEN 1 AND 31),   -- monthly: число месяца
    next_date  date NOT NULL,                               -- ближайший неоплаченный срок (у monthly — из due_day)
    active     boolean NOT NULL DEFAULT true,
    note       text,
    key        text UNIQUE,                                 -- идемпотентность создания
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (period <> 'monthly' OR due_day IS NOT NULL)
);
INSERT INTO budget_recurring (name, amount, currency, period, due_day, next_date, key) VALUES
    ('Маме', 5000, 'RUB', 'biweekly', NULL, '2026-12-04', 'seed|mama'),
    ('Булату', 21000, 'RUB', 'monthly', 25, '2026-12-25', 'seed|bulat'),
    ('Страховка', 3200, 'RUB', 'monthly', 6, '2026-12-06', 'seed|insurance'),
    ('Школа', 7200, 'RUB', 'monthly', 8, '2026-12-08', 'seed|school'),
    ('Кредит', 7500, 'RUB', 'monthly', 10, '2026-12-10', 'seed|credit')
ON CONFLICT (key) DO NOTHING;

-- Копилка под платёж: накоплено = deposit − payout. Суммы в валюте платежа.
CREATE TABLE IF NOT EXISTS budget_reserve_moves (
    id           bigserial PRIMARY KEY,
    recurring_id bigint NOT NULL REFERENCES budget_recurring (id),
    week_start   date NOT NULL,                       -- пятница недели бюджета
    kind         text NOT NULL CHECK (kind IN ('deposit', 'payout')),
    amount       numeric(14, 2) NOT NULL CHECK (amount >= 0),
    paid_date    date,                                -- payout: когда оплачено
    paid_for     date,                                -- payout: какой срок закрыт (next_date до сдвига)
    key          text NOT NULL UNIQUE,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS budget_reserve_moves_rec ON budget_reserve_moves (recurring_id, week_start);

CREATE TABLE IF NOT EXISTS budget_income (
    id         bigserial PRIMARY KEY,
    date       date NOT NULL,
    account    text NOT NULL REFERENCES budget_accounts (code),
    amount     numeric(16, 2) NOT NULL CHECK (amount > 0),
    currency   text NOT NULL CHECK (currency IN ('RUB', 'VND', 'KZT')),
    note       text,
    key        text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Переводы между СВОИМИ счетами — не трата и не доход. sent — в валюте from, received — в валюте to.
CREATE TABLE IF NOT EXISTS budget_transfers (
    id                bigserial PRIMARY KEY,
    date              date NOT NULL,
    from_account      text NOT NULL REFERENCES budget_accounts (code),
    to_account        text NOT NULL REFERENCES budget_accounts (code),
    sent              numeric(16, 2) NOT NULL CHECK (sent > 0),
    sent_currency     text NOT NULL,
    received          numeric(16, 2) NOT NULL CHECK (received > 0),
    received_currency text NOT NULL,
    note              text,
    key               text NOT NULL UNIQUE,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (from_account <> to_account)
);

-- Остаток на НАЧАЛО дня date. Конец недели Пт–Чт = остаток на начало следующей пятницы.
CREATE TABLE IF NOT EXISTS budget_balances (
    id         bigserial PRIMARY KEY,
    account    text NOT NULL REFERENCES budget_accounts (code),
    date       date NOT NULL,
    amount     numeric(16, 2) NOT NULL,
    currency   text NOT NULL,
    note       text,
    key        text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (account, date)
);

CREATE TABLE IF NOT EXISTS budget_goals (
    code       text PRIMARY KEY,
    name       text NOT NULL,
    target_rub numeric(14, 2)            -- NULL у подушки = одна недельная зарплата
);
INSERT INTO budget_goals (code, name) VALUES ('cushion', 'Подушка') ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS budget_goal_moves (
    id         bigserial PRIMARY KEY,
    goal       text NOT NULL REFERENCES budget_goals (code),
    week_start date NOT NULL,
    amount_rub numeric(14, 2) NOT NULL,
    key        text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- «Закрыть неделю»: снимок итога сверки.
CREATE TABLE IF NOT EXISTS budget_weeks (
    week_start date PRIMARY KEY,
    closed_at  timestamptz NOT NULL DEFAULT now(),
    result     jsonb NOT NULL
);
