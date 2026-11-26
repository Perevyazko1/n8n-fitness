"""
kaspi-pay: недельный бюджет поверх трат Kaspi — регулярные платежи, копилки (резерв), доходы, переводы между
своими счетами, остатки и сверка, «пятая пятница», цель «Подушка».

Таблицы budget_* — не Django-модели, схема в kaspi-pay/sql/2026-11-27_budget.sql. Сырой SQL, как в kaspi.py.
Одни и те же действия (ACTIONS) вызывают Mini App (/api/kaspi/budget/<action>, initData) и n8n для MCP
Claude (/api/kaspi-bot/<action>, X-Cron-Secret).

- Неделя бюджета — Пт–Чт (зарплата по пятницам), week_start = пятница.
- Взнос в копилку платежа на неделю W = (сумма − накоплено) / число пятниц от W до срока — недостача
  догоняется сама. Взнос — план; «Отложено» (reserve_commit) пишет deposit. Накоплено = deposit − payout
  (не уходит в минус: оплата без копилки не превращается в долг копилке).
- Пятая пятница (week_start.day >= 29): доход недели − резерв − min_life_limit_rub → в «Подушку».
- Лимит на жизнь = доход − резерв − накопления. Если ручного лимита (kaspi_budgets) на сегодня нет, а доход
  недели записан — этот лимит показывает виджет лимита (kaspi.budget_status).
- Остаток (budget_balances) — на НАЧАЛО дня. Конец недели Пт–Чт = остаток на начало следующей пятницы.
- Сверка по счёту: ожидаемо = начало + доход + переводы in − out − траты. Траты Kaspi-карты — все строки её
  выписки, КРОМЕ пополнений и снятий (это переводы между своими счетами, они берутся из budget_transfers —
  иначе двойной счёт). Переводы людям из выписки — расход.
- kaspi_expenses только читаем.
"""
import calendar
import json
import math
from datetime import date, timedelta

from django.db import connection, transaction

from . import kaspi
from .kaspi import KaspiError, SPEND_KINDS, today_vn

FRIDAY = 4
CURRENCIES = ("RUB", "VND", "KZT")
PERIODS = ("weekly", "biweekly", "monthly")
SETTINGS = {"weekly_salary_rub", "min_life_limit_rub", "savings_weekly_rub", "reconcile_tolerance_rub"}
INTERNAL_KINDS = ("topup", "withdrawal")     # строки выписки = переводы между своими счетами
MAX_RANGE_DAYS = 93


# ---------- мелочи ----------
def week_start_of(d):
    return d - timedelta(days=(d.weekday() - FRIDAY) % 7)


def is_fifth_friday(ws):
    return ws.day >= 29


def fridays_between(a, b):
    """Число пятниц в [a, b]."""
    if b < a:
        return 0
    first = a + timedelta(days=(FRIDAY - a.weekday()) % 7)
    return 0 if first > b else (b - first).days // 7 + 1


def _due_in_month(y, m, day):
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


def next_monthly(from_date, due_day):
    """Ближайшее due_day >= from_date (31-е в коротком месяце — последний день)."""
    d = _due_in_month(from_date.year, from_date.month, due_day)
    if d >= from_date:
        return d
    y, m = (from_date.year + 1, 1) if from_date.month == 12 else (from_date.year, from_date.month + 1)
    return _due_in_month(y, m, due_day)


def shift_due(rec, due):
    if rec["period"] == "weekly":
        return due + timedelta(days=7)
    if rec["period"] == "biweekly":
        return due + timedelta(days=14)
    y, m = (due.year + 1, 1) if due.month == 12 else (due.year, due.month + 1)
    return _due_in_month(y, m, rec["due_day"])


def _r2(x):
    return None if x is None else round(float(x), 2)


def _date(v, field, default=None):
    if v in (None, ""):
        if default is not None:
            return default
        raise KaspiError(f"{field}: нужна дата YYYY-MM-DD")
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise KaspiError(f"{field}: дата YYYY-MM-DD, получено {v!r}")


def _num(v, field, positive=True):
    try:
        x = round(float(str(v).replace(" ", "").replace(",", ".")), 2)
    except (TypeError, ValueError):
        raise KaspiError(f"{field}: нужно число, получено {v!r}")
    if not math.isfinite(x) or abs(x) >= 1e12 or (positive and x <= 0):
        raise KaspiError(f"{field}: число{' > 0' if positive else ''}, получено {v!r}")
    return x


def _int(v, field):
    try:
        x = int(v)
    except (TypeError, ValueError):
        raise KaspiError(f"{field}: нужен id (целое), получено {v!r}")
    if x <= 0:
        raise KaspiError(f"{field}: нужен id > 0")
    return x


def _key(b):
    k = str(b.get("key") or "").strip()
    if not k or len(k) > 120:
        raise KaspiError("key: обязательная строка до 120 символов (ключ идемпотентности)")
    return k


def _cur(v, field="currency"):
    c = str(v or "").upper()
    if c not in CURRENCIES:
        raise KaspiError(f"{field}: одна из {', '.join(CURRENCIES)}")
    return c


def _week(b, field="week_start"):
    d = _date(b.get(field), field, default=today_vn())
    return week_start_of(d)


def _rows(cur):
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


class Rates:
    """Курс ЦБ в ₽ за единицу (последний известный, kaspi._fx_rate)."""

    def __init__(self):
        day, kzt, vnd = kaspi._fx_rate()
        self.day = day
        self.k = {"RUB": 1.0, "KZT": float(kzt), "VND": float(vnd) if vnd else None}

    def rub(self, amount, currency):
        if amount is None:
            return None
        k = self.k.get(currency)
        return None if k is None else round(float(amount) * k, 2)

    def conv(self, amount, frm, to):
        if frm == to or amount is None:
            return amount
        r = self.rub(amount, frm)
        return None if r is None or not self.k.get(to) else round(r / self.k[to], 2)


# ---------- настройки и справочники ----------
def _settings():
    with connection.cursor() as cur:
        cur.execute("SELECT key, value FROM budget_settings")
        # Django регистрирует для psycopg2 jsonb-loader «как есть» — значение приходит строкой ('null', '0')
        return {k: json.loads(v) if isinstance(v, str) else v for k, v in cur.fetchall()}


def settings_get(b=None, user_id=None):
    with connection.cursor() as cur:
        cur.execute("SELECT code, label, currency, kaspi_card FROM budget_accounts ORDER BY sort, code")
        accounts = _rows(cur)
        cur.execute("SELECT code, name, target_rub FROM budget_goals ORDER BY code")
        goals = [{**g, "target_rub": _r2(g["target_rub"])} for g in _rows(cur)]
    return {"ok": True, "settings": _settings(), "accounts": accounts, "goals": goals}


def settings_set(b, user_id=None):
    """{weekly_salary_rub?, min_life_limit_rub?, savings_weekly_rub?, reconcile_tolerance_rub?,
    accounts?: {code: currency}, cushion_target_rub?} — null сбрасывает."""
    changed = []
    with connection.cursor() as cur:
        for k in SETTINGS:
            if k in b:
                v = None if b[k] is None else _num(b[k], k, positive=False)
                if v is not None and v < 0:
                    raise KaspiError(f"{k}: не меньше 0")
                cur.execute("""INSERT INTO budget_settings (key, value, updated_at) VALUES (%s, %s::jsonb, now())
                               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
                            [k, "null" if v is None else str(v)])
                changed.append(k)
        for code, c in (b.get("accounts") or {}).items():
            cur.execute("UPDATE budget_accounts SET currency = %s WHERE code = %s", [_cur(c, f"accounts.{code}"), code])
            if not cur.rowcount:
                raise KaspiError(f"accounts: нет счёта {code}")
            changed.append(f"accounts.{code}")
        if "cushion_target_rub" in b:
            v = None if b["cushion_target_rub"] is None else _num(b["cushion_target_rub"], "cushion_target_rub")
            cur.execute("UPDATE budget_goals SET target_rub = %s WHERE code = 'cushion'", [v])
            changed.append("cushion_target_rub")
    if not changed:
        raise KaspiError("nothing to update: " + ", ".join(sorted(SETTINGS | {"accounts", "cushion_target_rub"})))
    return {**settings_get(), "changed": changed}


def _accounts():
    with connection.cursor() as cur:
        cur.execute("SELECT code, label, currency, kaspi_card FROM budget_accounts ORDER BY sort, code")
        return _rows(cur)


def _account(code, field="account"):
    for a in _accounts():
        if a["code"] == code:
            return a
    raise KaspiError(f"{field}: один из {', '.join(a['code'] for a in _accounts())}, получено {code!r}")


# ---------- регулярные платежи ----------
def _recs(only_active=True, rec_id=None):
    where, params = [], []
    if only_active:
        where.append("active")
    if rec_id:
        where.append("id = %s")
        params.append(rec_id)
    with connection.cursor() as cur:
        cur.execute(f"""SELECT id, name, amount, currency, period, due_day, next_date, active, note, created_at
                          FROM budget_recurring {'WHERE ' + ' AND '.join(where) if where else ''}
                         ORDER BY next_date, id""", params)
        recs = _rows(cur)
    for r in recs:
        r["amount"] = float(r["amount"])
    return recs


def _moves(rec_ids):
    if not rec_ids:
        return {}
    with connection.cursor() as cur:
        cur.execute("""SELECT id, recurring_id, week_start, kind, amount, paid_date, paid_for
                         FROM budget_reserve_moves WHERE recurring_id = ANY(%s)
                        ORDER BY week_start, (kind = 'payout'), id""", [list(rec_ids)])
        out = {}
        for m in _rows(cur):
            m["amount"] = float(m["amount"])
            out.setdefault(m["recurring_id"], []).append(m)
    return out


def _accumulated(moves, upto_week=None, include_payouts_of_week=False):
    """Накоплено по движениям: deposit − payout, не ниже 0. upto_week — только недели < upto_week
    (выплаты самой недели — по флагу: они закрывают срок этой недели)."""
    acc = 0.0
    for m in moves:
        if upto_week is not None:
            if m["week_start"] > upto_week:
                continue
            if m["week_start"] == upto_week and not (include_payouts_of_week and m["kind"] == "payout"):
                continue
        acc = acc + m["amount"] if m["kind"] == "deposit" else max(0.0, acc - m["amount"])
    return round(acc, 2)


def _plan(rec, moves, ws, cur_ws):
    """План взноса на неделю ws: {deposit, committed, acc_before, due}. Для будущих недель — симуляция
    от текущей: взносы по плану (или уже отложенные), на сроке — платёж и сдвиг срока."""
    committed = {m["week_start"]: m["amount"] for m in moves if m["kind"] == "deposit"}

    def one(w, acc, due):
        if acc >= rec["amount"]:
            return 0.0
        n = max(1, fridays_between(w, due)) if due >= w else 1
        return float(math.ceil((rec["amount"] - acc) / n))

    if ws <= cur_ws:
        acc = _accumulated(moves, ws, include_payouts_of_week=True)
        return {"deposit": one(ws, acc, rec["next_date"]), "committed": committed.get(ws),
                "acc_before": acc, "due": rec["next_date"]}
    acc = _accumulated(moves, cur_ws, include_payouts_of_week=True)
    due, w = rec["next_date"], cur_ws
    while w < ws:
        acc += committed.get(w, one(w, acc, due))
        while due <= w + timedelta(days=6):        # срок на этой неделе — считаем оплаченным
            acc = max(0.0, acc - rec["amount"])
            due = shift_due(rec, due)
        w += timedelta(days=7)
    return {"deposit": one(ws, acc, due), "committed": committed.get(ws), "acc_before": round(acc, 2), "due": due}


def _rec_out(r, moves, rates):
    acc = _accumulated(moves)
    return {"id": r["id"], "name": r["name"], "amount": r["amount"], "currency": r["currency"],
            "amount_rub": rates.rub(r["amount"], r["currency"]), "period": r["period"], "due_day": r["due_day"],
            "next_date": r["next_date"].isoformat(), "active": r["active"], "note": r["note"],
            "accumulated": acc, "accumulated_rub": rates.rub(acc, r["currency"]),
            "progress": round(min(1.0, acc / r["amount"]), 3) if r["amount"] else None,
            "weekly_estimate_rub": rates.rub(r["amount"] * {"weekly": 1, "biweekly": 0.5, "monthly": 12 / 52}[r["period"]],
                                             r["currency"])}


def recurring_list(b, user_id=None):
    recs = _recs(only_active=not b.get("all"))
    moves, rates = _moves([r["id"] for r in recs]), Rates()
    items = [_rec_out(r, moves.get(r["id"], []), rates) for r in recs]
    return {"ok": True, "items": items,
            "weekly_estimate_rub": round(sum(i["weekly_estimate_rub"] or 0 for i in items if i["active"]), 2)}


def _rec_fields(b, current=None):
    """Проверка полей платежа (для add — всех, для update — переданных поверх current)."""
    c = dict(current or {})
    if "name" in b or not current:
        c["name"] = " ".join(str(b.get("name") or "").split())[:80]
        if not c["name"]:
            raise KaspiError("name: обязательное название")
    if "amount" in b or not current:
        c["amount"] = _num(b.get("amount"), "amount")
    if "currency" in b or not current:
        c["currency"] = _cur(b.get("currency") or "RUB")
    if "period" in b or not current:
        c["period"] = str(b.get("period") or "")
        if c["period"] not in PERIODS:
            raise KaspiError("period: weekly | biweekly | monthly")
    if "due_day" in b:
        c["due_day"] = None if b["due_day"] in (None, "") else int(b["due_day"])
        if c["due_day"] is not None and not 1 <= c["due_day"] <= 31:
            raise KaspiError("due_day: 1..31")
    if "note" in b:
        c["note"] = (str(b["note"]).strip()[:200] or None) if b["note"] is not None else None
    if "active" in b:
        if not isinstance(b["active"], bool):
            raise KaspiError("active: true/false")
        c["active"] = b["active"]
    if c["period"] == "monthly":
        if not c.get("due_day"):
            raise KaspiError("due_day: обязателен для monthly (число месяца)")
        if "next_date" in b and b["next_date"]:
            c["next_date"] = _date(b["next_date"], "next_date")
        elif not current or "due_day" in b or current.get("period") != "monthly":
            c["next_date"] = next_monthly(today_vn(), c["due_day"])
    else:
        c["due_day"] = None
        if "next_date" in b or not current or current.get("period") == "monthly":
            c["next_date"] = _date(b.get("next_date"), "next_date (обязателен для weekly/biweekly)")
    return c


def recurring_add(b, user_id=None):
    key = _key(b)
    c = _rec_fields(b)
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO budget_recurring (name, amount, currency, period, due_day, next_date, note, key)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (key) DO NOTHING RETURNING id""",
                    [c["name"], c["amount"], c["currency"], c["period"], c.get("due_day"), c["next_date"],
                     c.get("note"), key])
        row = cur.fetchone()
        dup = row is None
        if dup:
            cur.execute("SELECT id FROM budget_recurring WHERE key = %s", [key])
            row = cur.fetchone()
    rec = _recs(only_active=False, rec_id=row[0])[0]
    return {"ok": True, "duplicate": dup, "item": _rec_out(rec, _moves([rec["id"]]).get(rec["id"], []), Rates())}


def recurring_update(b, user_id=None):
    rid = _int(b.get("id"), "id")
    recs = _recs(only_active=False, rec_id=rid)
    if not recs:
        raise KaspiError(f"id: платёж {rid} не найден")
    if not set(b) & {"name", "amount", "currency", "period", "due_day", "next_date", "note", "active"}:
        raise KaspiError("nothing to update: name, amount, currency, period, due_day, next_date, note, active")
    c = _rec_fields(b, recs[0])
    with connection.cursor() as cur:
        cur.execute("""UPDATE budget_recurring SET name = %s, amount = %s, currency = %s, period = %s, due_day = %s,
                              next_date = %s, note = %s, active = %s WHERE id = %s""",
                    [c["name"], c["amount"], c["currency"], c["period"], c.get("due_day"), c["next_date"],
                     c.get("note"), c["active"], rid])
    rec = _recs(only_active=False, rec_id=rid)[0]
    return {"ok": True, "item": _rec_out(rec, _moves([rid]).get(rid, []), Rates())}


def recurring_delete(b, user_id=None):
    """Без движений копилки — удаляется; с движениями — выключается (история копилки остаётся)."""
    rid = _int(b.get("id"), "id")
    with connection.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM budget_reserve_moves WHERE recurring_id = %s)", [rid])
        has_moves = cur.fetchone()[0]
        if has_moves:
            cur.execute("UPDATE budget_recurring SET active = false WHERE id = %s", [rid])
        else:
            cur.execute("DELETE FROM budget_recurring WHERE id = %s", [rid])
        if not cur.rowcount:
            raise KaspiError(f"id: платёж {rid} не найден")
    return {"ok": True, "id": rid, "result": "deactivated" if has_moves else "deleted"}


@transaction.atomic
def payment_done(b, user_id=None):
    """{recurring_id, date?, amount?, key}: payout из копилки и сдвиг срока. Повтор key — без второго сдвига."""
    key = _key(b)
    rid = _int(b.get("recurring_id"), "recurring_id")
    with connection.cursor() as cur:
        cur.execute("SELECT id, kind, amount, paid_for FROM budget_reserve_moves WHERE key = %s", [key])
        prev = cur.fetchone()
        if prev:
            return {"ok": True, "duplicate": True, "move_id": prev[0], "paid_for": prev[3] and prev[3].isoformat()}
        cur.execute("""SELECT id, name, amount, currency, period, due_day, next_date, active
                         FROM budget_recurring WHERE id = %s FOR UPDATE""", [rid])
        row = cur.fetchone()
        if not row:
            raise KaspiError(f"recurring_id: платёж {rid} не найден")
        rec = dict(zip(["id", "name", "amount", "currency", "period", "due_day", "next_date", "active"], row))
        paid = _date(b.get("date"), "date", default=today_vn())
        amount = _num(b["amount"], "amount") if b.get("amount") not in (None, "") else float(rec["amount"])
        due = rec["next_date"]
        new_due = shift_due(rec, due)
        cur.execute("""INSERT INTO budget_reserve_moves (recurring_id, week_start, kind, amount, paid_date, paid_for, key)
                       VALUES (%s, %s, 'payout', %s, %s, %s, %s) RETURNING id""",
                    [rid, week_start_of(paid), amount, paid, due, key])
        mid = cur.fetchone()[0]
        cur.execute("UPDATE budget_recurring SET next_date = %s WHERE id = %s", [new_due, rid])
    return {"ok": True, "duplicate": False, "move_id": mid, "name": rec["name"], "amount": amount,
            "currency": rec["currency"], "paid_for": due.isoformat(), "next_date": new_due.isoformat()}


# ---------- резерв и накопления ----------
def _week_plan(ws, rates, st=None):
    """Взносы недели, доход, накопления, лимит на жизнь — общее для week_summary, reserve_commit и виджета."""
    st = st if st is not None else _settings()
    we = ws + timedelta(days=6)
    cur_ws = week_start_of(today_vn())
    recs = _recs()
    moves = _moves([r["id"] for r in recs])
    reserve = []
    for r in recs:
        mv = moves.get(r["id"], [])
        p = _plan(r, mv, ws, cur_ws)
        amount_week = p["committed"] if p["committed"] is not None else p["deposit"]
        reserve.append({"recurring_id": r["id"], "name": r["name"], "currency": r["currency"], "amount": r["amount"],
                        "due": p["due"].isoformat(), "deposit": p["deposit"], "committed": p["committed"],
                        "week_amount": amount_week, "week_amount_rub": rates.rub(amount_week, r["currency"]),
                        "accumulated_before": p["acc_before"], "accumulated_now": _accumulated(mv),
                        "progress": round(min(1.0, _accumulated(mv) / r["amount"]), 3)})
    reserve_rub = round(sum(x["week_amount_rub"] or 0 for x in reserve), 2)

    with connection.cursor() as cur:
        cur.execute("""SELECT id, date, account, amount, currency, note FROM budget_income
                        WHERE date BETWEEN %s AND %s ORDER BY date, id""", [ws, we])
        income_rows = _rows(cur)
        cur.execute("SELECT COALESCE(sum(amount_rub), 0) FROM budget_goal_moves WHERE goal = 'cushion' AND week_start = %s",
                    [ws])
        savings_committed = float(cur.fetchone()[0])
        cur.execute("SELECT EXISTS (SELECT 1 FROM budget_goal_moves WHERE goal = 'cushion' AND week_start = %s)", [ws])
        has_goal_move = cur.fetchone()[0]
    income_rub = round(sum(rates.rub(i["amount"], i["currency"]) or 0 for i in income_rows), 2)
    income_planned = not income_rows
    if income_planned:
        income_rub = float(st.get("weekly_salary_rub") or 0)

    fifth = is_fifth_friday(ws)
    free = max(0.0, income_rub - reserve_rub)
    if fifth:
        life = min(float(st.get("min_life_limit_rub") or 0), free)
        savings = round(free - life, 2)
    else:
        savings = round(min(float(st.get("savings_weekly_rub") or 0), free), 2)
        life = round(free - savings, 2)
    return {"week_start": ws, "week_end": we, "fifth_friday": fifth, "reserve": reserve, "reserve_rub": reserve_rub,
            "reserve_committed": all(x["committed"] is not None or not x["deposit"] for x in reserve),
            "income": [{**i, "date": i["date"].isoformat(), "amount": float(i["amount"]),
                        "rub": rates.rub(i["amount"], i["currency"])} for i in income_rows],
            "income_rub": income_rub, "income_planned": income_planned,
            "savings_rub": savings, "savings_committed_rub": savings_committed if has_goal_move else None,
            "life_limit_rub": round(life, 2)}


def auto_limit(ws):
    """Лимит на жизнь недели для виджета — только если доход недели записан (не план)."""
    p = _week_plan(ws, Rates())
    return None if p["income_planned"] else p["life_limit_rub"]


@transaction.atomic
def reserve_commit(b, user_id=None):
    """«Отложено»: deposit по каждому платежу с планом > 0 и накопления недели в подушку. Повтор безопасен."""
    ws = _week(b)
    rates = Rates()
    p = _week_plan(ws, rates)
    added = []
    with connection.cursor() as cur:
        for x in p["reserve"]:
            if x["committed"] is None and x["deposit"] > 0:
                cur.execute("""INSERT INTO budget_reserve_moves (recurring_id, week_start, kind, amount, key)
                               VALUES (%s, %s, 'deposit', %s, %s) ON CONFLICT (key) DO NOTHING RETURNING id""",
                            [x["recurring_id"], ws, x["deposit"], f"res|{ws}|{x['recurring_id']}"])
                if cur.fetchone():
                    added.append({"recurring_id": x["recurring_id"], "name": x["name"], "amount": x["deposit"],
                                  "currency": x["currency"]})
        savings = None
        if p["savings_rub"] > 0 and p["savings_committed_rub"] is None:
            cur.execute("""INSERT INTO budget_goal_moves (goal, week_start, amount_rub, key)
                           VALUES ('cushion', %s, %s, %s) ON CONFLICT (key) DO NOTHING RETURNING id""",
                        [ws, p["savings_rub"], f"goal|cushion|{ws}"])
            if cur.fetchone():
                savings = p["savings_rub"]
    return {"ok": True, "week_start": ws.isoformat(), "deposits": added, "savings_rub": savings,
            "income_planned": p["income_planned"]}


def reserve_undo(b, user_id=None):
    """Отменить «Отложено» недели: удаляет её deposit'ы и накопления (выплаты не трогает)."""
    ws = _week(b)
    with connection.cursor() as cur:
        cur.execute("DELETE FROM budget_reserve_moves WHERE week_start = %s AND kind = 'deposit'", [ws])
        n = cur.rowcount
        cur.execute("DELETE FROM budget_goal_moves WHERE week_start = %s AND key = %s", [ws, f"goal|cushion|{ws}"])
        g = cur.rowcount
    return {"ok": True, "week_start": ws.isoformat(), "deposits_removed": n, "savings_removed": bool(g)}


def _cushion(st, rates):
    with connection.cursor() as cur:
        cur.execute("SELECT target_rub FROM budget_goals WHERE code = 'cushion'")
        row = cur.fetchone()
        cur.execute("SELECT COALESCE(sum(amount_rub), 0) FROM budget_goal_moves WHERE goal = 'cushion'")
        saved = float(cur.fetchone()[0])
        target = float(row[0]) if row and row[0] is not None else None
        source = "goal"
        if target is None and st.get("weekly_salary_rub"):
            target, source = float(st["weekly_salary_rub"]), "weekly_salary_rub"
        if target is None:          # последняя зарплата
            cur.execute("SELECT amount, currency FROM budget_income ORDER BY date DESC, id DESC LIMIT 1")
            last = cur.fetchone()
            if last:
                target, source = rates.rub(last[0], last[1]), "last_income"
    return {"name": "Подушка", "target_rub": _r2(target), "target_source": source if target else None,
            "saved_rub": round(saved, 2), "progress": round(min(1.0, saved / target), 3) if target else None}


# ---------- доходы, переводы, остатки ----------
def _insert_keyed(table, cols, vals, key):
    with connection.cursor() as cur:
        cur.execute(f"""INSERT INTO {table} ({', '.join(cols)}, key) VALUES ({', '.join(['%s'] * (len(cols) + 1))})
                        ON CONFLICT (key) DO NOTHING RETURNING id""", [*vals, key])
        row = cur.fetchone()
        if row:
            return row[0], False
        cur.execute(f"SELECT id FROM {table} WHERE key = %s", [key])
        return cur.fetchone()[0], True


def income_add(b, user_id=None):
    key = _key(b)
    acc = _account(b.get("account") or "salary_bank")
    cur_ = _cur(b.get("currency") or acc["currency"])
    d = _date(b.get("date"), "date", default=today_vn())
    amount = _num(b.get("amount"), "amount")
    note = (str(b.get("note") or "").strip()[:200]) or None
    iid, dup = _insert_keyed("budget_income", ["date", "account", "amount", "currency", "note"],
                             [d, acc["code"], amount, cur_, note], key)
    return {"ok": True, "id": iid, "duplicate": dup, "week_start": week_start_of(d).isoformat()}


def income_delete(b, user_id=None):
    return _delete("budget_income", b)


def transfer_add(b, user_id=None):
    """{date?, from, to, sent, received?, key}. sent — в валюте from, received — в валюте to
    (у одинаковых валют по умолчанию = sent)."""
    key = _key(b)
    fa, ta = _account(b.get("from"), "from"), _account(b.get("to"), "to")
    if fa["code"] == ta["code"]:
        raise KaspiError("from и to совпадают")
    sent = _num(b.get("sent"), "sent")
    if b.get("received") in (None, ""):
        if fa["currency"] != ta["currency"]:
            raise KaspiError(f"received: обязателен — валюты разные ({fa['currency']} → {ta['currency']})")
        received = sent
    else:
        received = _num(b.get("received"), "received")
    d = _date(b.get("date"), "date", default=today_vn())
    note = (str(b.get("note") or "").strip()[:200]) or None
    tid, dup = _insert_keyed("budget_transfers",
                             ["date", "from_account", "to_account", "sent", "sent_currency", "received",
                              "received_currency", "note"],
                             [d, fa["code"], ta["code"], sent, fa["currency"], received, ta["currency"], note], key)
    rates = Rates()
    loss = None
    s_rub, r_rub = rates.rub(sent, fa["currency"]), rates.rub(received, ta["currency"])
    if s_rub is not None and r_rub is not None:
        loss = round(s_rub - r_rub, 2)
    return {"ok": True, "id": tid, "duplicate": dup, "loss_rub": loss}


def transfer_delete(b, user_id=None):
    return _delete("budget_transfers", b)


def balance_set(b, user_id=None):
    """{account, amount, currency?, date?, key}: остаток на НАЧАЛО дня date (по умолчанию сегодня).
    Повтор того же счёта и даты — перезапись суммы."""
    key = _key(b)
    acc = _account(b.get("account"))
    c = _cur(b.get("currency") or acc["currency"])
    if c != acc["currency"]:
        raise KaspiError(f"currency: остаток {acc['code']} хранится в {acc['currency']}")
    d = _date(b.get("date"), "date", default=today_vn())
    amount = _num(b.get("amount"), "amount", positive=False)
    note = (str(b.get("note") or "").strip()[:200]) or None
    with connection.cursor() as cur:
        cur.execute("SELECT id, account, date, amount FROM budget_balances WHERE key = %s", [key])
        prev = cur.fetchone()
        if prev:
            return {"ok": True, "duplicate": True, "id": prev[0], "account": prev[1], "date": prev[2].isoformat(),
                    "amount": float(prev[3])}
        cur.execute("""INSERT INTO budget_balances (account, date, amount, currency, note, key)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (account, date) DO UPDATE SET amount = EXCLUDED.amount, note = EXCLUDED.note,
                              key = EXCLUDED.key, created_at = now()
                       RETURNING id, (xmax = 0)""", [acc["code"], d, amount, c, note, key])
        bid, inserted = cur.fetchone()
    return {"ok": True, "duplicate": False, "id": bid, "replaced": not inserted, "account": acc["code"],
            "date": d.isoformat(), "amount": amount, "currency": c}


def balance_delete(b, user_id=None):
    return _delete("budget_balances", b)


def _delete(table, b):
    i = _int(b.get("id"), "id")
    with connection.cursor() as cur:
        cur.execute(f"DELETE FROM {table} WHERE id = %s", [i])
        if not cur.rowcount:
            raise KaspiError(f"id: запись {i} не найдена")
    return {"ok": True, "deleted": i}


# ---------- сверка ----------
def _spent_by_account(acc, frm, to, rates):
    """Траты счёта из kaspi_expenses за [frm, to] в валюте счёта (положительные = ушло)."""
    if not acc["kaspi_card"]:
        return 0.0, 0
    with connection.cursor() as cur:
        cur.execute("""SELECT amount_kzt, amount_rub, orig_amount, orig_currency FROM kaspi_expenses
                        WHERE card = %s AND op_date BETWEEN %s AND %s AND NOT (kind = ANY(%s))""",
                    [acc["kaspi_card"], frm, to, list(INTERNAL_KINDS)])
        rows = cur.fetchall()
    total = 0.0
    for kzt, rub, orig, orig_cur in rows:
        if acc["currency"] == "KZT":
            v = float(kzt)
        elif orig is not None and orig_cur == acc["currency"]:
            v = float(orig)
        elif acc["currency"] == "RUB" and rub is not None:
            v = float(rub)
        else:
            v = rates.conv(float(rub) if rub is not None else rates.rub(kzt, "KZT"), "RUB", acc["currency"]) or 0.0
        total -= v
    return round(total, 2), len(rows)


def reconcile(b, user_id=None):
    """{from, to} (или week_start): остатки на начало from и на начало to+1, движения внутри."""
    if b.get("from") or b.get("to"):
        frm, to = _date(b.get("from"), "from"), _date(b.get("to"), "to")
    else:
        frm = _week(b)
        to = frm + timedelta(days=6)
    if to < frm or (to - frm).days > MAX_RANGE_DAYS:
        raise KaspiError(f"from/to: from ≤ to, не длиннее {MAX_RANGE_DAYS} дней")
    return _reconcile(frm, to, Rates())


def _reconcile(frm, to, rates, st=None):
    st = st if st is not None else _settings()
    tol = float(st.get("reconcile_tolerance_rub") or 100)
    end_day = to + timedelta(days=1)
    accounts, out = _accounts(), []
    with connection.cursor() as cur:
        cur.execute("SELECT id, account, date, amount FROM budget_balances WHERE date IN (%s, %s)", [frm, end_day])
        bal = {(a, d): (i, float(x)) for i, a, d, x in cur.fetchall()}
        cur.execute("SELECT account, amount, currency FROM budget_income WHERE date BETWEEN %s AND %s", [frm, to])
        income = cur.fetchall()
        cur.execute("""SELECT id, date, from_account, to_account, sent, sent_currency, received, received_currency, note
                         FROM budget_transfers WHERE date BETWEEN %s AND %s ORDER BY date, id""", [frm, to])
        transfers = _rows(cur)
        cur.execute("SELECT card, max(op_date) FROM kaspi_expenses WHERE card IS NOT NULL GROUP BY card")
        last_op = {c: d for c, d in cur.fetchall()}
    for a in accounts:
        c = a["currency"]
        start, end = bal.get((a["code"], frm)), bal.get((a["code"], end_day))
        inc = sum(rates.conv(float(x), xc, c) or 0 for acc, x, xc in income if acc == a["code"])
        tin = sum(float(t["received"]) for t in transfers if t["to_account"] == a["code"])
        tout = sum(float(t["sent"]) for t in transfers if t["from_account"] == a["code"])
        spent, n = _spent_by_account(a, frm, to, rates)
        row = {"account": a["code"], "label": a["label"], "currency": c,
               "start": start and start[1], "start_id": start and start[0],
               "end": end and end[1], "end_id": end and end[0],
               "income": round(inc, 2), "transfers_in": round(tin, 2), "transfers_out": round(tout, 2),
               "spent": spent, "spent_rows": n}
        if a["kaspi_card"] and a["kaspi_card"] != "cash":
            lo = last_op.get(a["kaspi_card"])
            row["statement_until"] = lo and lo.isoformat()
            row["statement_incomplete"] = not lo or lo < to
        if start is not None:
            row["expected"] = round(start[1] + inc + tin - tout - spent, 2)
            row["expected_rub"] = rates.rub(row["expected"], c)
        if start is not None and end is not None:
            row["diff"] = round(end[1] - row["expected"], 2)
            row["diff_rub"] = rates.rub(row["diff"], c)
            row["status"] = "ok" if row["diff_rub"] is not None and abs(row["diff_rub"]) <= tol else "mismatch"
        else:
            row["status"] = "incomplete"
            row["missing"] = [x for x, v in (("start " + frm.isoformat(), start), ("end " + end_day.isoformat(), end))
                              if v is None]
        for k in ("start", "end"):
            row[k + "_rub"] = rates.rub(row[k], c) if row[k] is not None else None
        out.append(row)

    def tot(k):
        vals = [r.get(k) for r in out]
        return None if any(v is None for v in vals) else round(sum(vals), 2)

    loss = [rates.rub(t["sent"], t["sent_currency"]) - rates.rub(t["received"], t["received_currency"])
            for t in transfers if rates.rub(t["sent"], t["sent_currency"]) is not None
            and rates.rub(t["received"], t["received_currency"]) is not None]
    statuses = {r["status"] for r in out}
    total_diff = tot("diff_rub")
    return {"ok": True, "from": frm.isoformat(), "to": to.isoformat(),
            "balance_dates": {"start": frm.isoformat(), "end": end_day.isoformat()},
            "accounts": out,
            "total": {"start_rub": tot("start_rub"), "expected_rub": tot("expected_rub"), "end_rub": tot("end_rub"),
                      "diff_rub": total_diff},
            "status": "incomplete" if "incomplete" in statuses else ("mismatch" if "mismatch" in statuses else "ok"),
            "tolerance_rub": tol,
            "transfers": [{**t, "date": t["date"].isoformat(), "sent": float(t["sent"]),
                           "received": float(t["received"])} for t in transfers],
            "transfer_loss_rub": round(sum(loss), 2),
            "rate_day": rates.day.isoformat() if rates.day else None}


def week_close(b, user_id=None):
    """Зафиксировать итог сверки недели (повторный вызов — перезапись)."""
    ws = _week(b)
    rates = Rates()
    rec = _reconcile(ws, ws + timedelta(days=6), rates)
    plan = _week_plan(ws, rates)
    spent = _week_spent(ws)
    result = {"reconcile": {k: rec[k] for k in ("accounts", "total", "status", "transfer_loss_rub")},
              "life_limit_rub": plan["life_limit_rub"], "spent_rub": spent["in_limit_rub"],
              "reserve_rub": plan["reserve_rub"], "savings_rub": plan["savings_rub"], "income_rub": plan["income_rub"]}
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO budget_weeks (week_start, result, closed_at) VALUES (%s, %s::jsonb, now())
                       ON CONFLICT (week_start) DO UPDATE SET result = EXCLUDED.result, closed_at = now()""",
                    [ws, json.dumps(result, default=str)])
    return {"ok": True, "week_start": ws.isoformat(), "status": rec["status"], "total": rec["total"]}


def _week_spent(ws):
    we = ws + timedelta(days=6)
    with connection.cursor() as cur:
        cur.execute(f"""SELECT COALESCE(sum(e.amount_rub) FILTER (WHERE NOT COALESCE(e.exclude_budget, r.exclude_budget, false)), 0),
                               COALESCE(sum(e.amount_rub) FILTER (WHERE COALESCE(e.exclude_budget, r.exclude_budget, false)), 0)
                          {kaspi._FROM}
                         WHERE e.kind = ANY(%s) AND e.op_date BETWEEN %s AND %s""", [SPEND_KINDS, ws, we])
        inl, exc = cur.fetchone()
    return {"in_limit_rub": round(-float(inl), 2), "excluded_rub": round(-float(exc), 2)}


# ---------- неделя целиком ----------
def week_summary(b, user_id=None):
    ws = _week(b)
    we = ws + timedelta(days=6)
    rates, st = Rates(), _settings()
    plan = _week_plan(ws, rates, st)
    spent = _week_spent(ws)
    with connection.cursor() as cur:
        cur.execute("""SELECT id, limit_rub FROM kaspi_budgets WHERE start_date <= %s AND end_date >= %s
                        ORDER BY start_date DESC, id DESC LIMIT 1""", [ws, ws])
        manual = cur.fetchone()
        cur.execute("""SELECT m.id, m.recurring_id, r.name, m.amount, r.currency, m.paid_date, m.paid_for
                         FROM budget_reserve_moves m JOIN budget_recurring r ON r.id = m.recurring_id
                        WHERE m.kind = 'payout' AND m.week_start = %s ORDER BY m.paid_date, m.id""", [ws])
        paid = _rows(cur)
        cur.execute("SELECT closed_at, result->'reconcile'->>'status' FROM budget_weeks WHERE week_start = %s", [ws])
        closed = cur.fetchone()
    payments = [{"recurring_id": x["recurring_id"], "name": x["name"], "amount": x["amount"], "currency": x["currency"],
                 "amount_rub": rates.rub(x["amount"], x["currency"]), "due": x["due"],
                 "overdue": date.fromisoformat(x["due"]) < ws, "accumulated": x["accumulated_now"],
                 "covered": x["accumulated_now"] >= x["amount"]}
                for x in plan["reserve"] if date.fromisoformat(x["due"]) <= we and ws <= week_start_of(today_vn())]
    # для будущих недель «срок» из симуляции
    if ws > week_start_of(today_vn()):
        payments = [{"recurring_id": x["recurring_id"], "name": x["name"], "amount": x["amount"],
                     "currency": x["currency"], "amount_rub": rates.rub(x["amount"], x["currency"]), "due": x["due"],
                     "overdue": False, "accumulated": None, "covered": None}
                    for x in plan["reserve"] if ws <= date.fromisoformat(x["due"]) <= we]
    limit = float(manual[1]) if manual else plan["life_limit_rub"]
    return {
        "ok": True, "week_start": ws.isoformat(), "week_end": we.isoformat(),
        "is_current": ws == week_start_of(today_vn()),
        "fifth_friday": plan["fifth_friday"],
        "fifth_friday_note": "Пятая пятница — зарплата идёт в накопления" if plan["fifth_friday"] else None,
        "income_rub": plan["income_rub"], "income_planned": plan["income_planned"], "income": plan["income"],
        "payments_due": payments,
        "payments_paid": [{**p, "amount": float(p["amount"]), "paid_date": p["paid_date"].isoformat(),
                           "paid_for": p["paid_for"] and p["paid_for"].isoformat()} for p in paid],
        "reserve": [{**x, "due": x["due"]} for x in plan["reserve"]],
        "reserve_rub": plan["reserve_rub"], "reserve_committed": plan["reserve_committed"],
        "savings_rub": plan["savings_rub"], "savings_committed_rub": plan["savings_committed_rub"],
        "life_limit_rub": plan["life_limit_rub"],
        "manual_limit_rub": float(manual[1]) if manual else None,
        "limit_rub": limit, "limit_source": "manual" if manual else ("auto" if not plan["income_planned"] else "plan"),
        "spent_rub": spent["in_limit_rub"], "spent_excluded_rub": spent["excluded_rub"],
        "limit_left_rub": round(limit - spent["in_limit_rub"], 2),
        "cushion": _cushion(st, rates),
        "reconcile": _reconcile(ws, we, rates, st),
        "closed": {"at": closed[0].isoformat(), "status": closed[1]} if closed else None,
        "settings": st, "rate_day": rates.day.isoformat() if rates.day else None,
    }


ACTIONS = {
    "settings_get": settings_get, "settings_set": settings_set,
    "recurring_list": recurring_list, "recurring_add": recurring_add, "recurring_update": recurring_update,
    "recurring_delete": recurring_delete, "payment_done": payment_done,
    "reserve_commit": reserve_commit, "reserve_undo": reserve_undo,
    "balance_set": balance_set, "balance_delete": balance_delete,
    "income_add": income_add, "income_delete": income_delete,
    "transfer_add": transfer_add, "transfer_delete": transfer_delete,
    "week_summary": week_summary, "reconcile": reconcile, "week_close": week_close,
}


def run(action, payload, user_id=None):
    fn = ACTIONS.get(action)
    if not fn:
        raise KaspiError(f"unknown action {action!r}: {', '.join(ACTIONS)}")
    return fn(payload or {}, user_id=user_id)
