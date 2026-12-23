"""
kaspi-pay: платёжный календарь — факт до сегодня, план после, линия остатка.

Таблицы kaspi_plan_* — не Django-модели, схема в kaspi-pay/sql/2026-12-23_calendar.sql. Сырой SQL, как в kaspi.py.
Действия (ACTIONS) вызывает Mini App: /api/kaspi/plan/<action> (initData Kaspi-бота).

- Всё в ₽. «Сегодня» — по Вьетнаму (kaspi.today_vn).
- Факт: траты kaspi_expenses (purchase + fx_diff, ВКЛЮЧАЯ «вне лимита» и наличные — это реальные деньги)
  и подтверждённые ручные операции. Подтверждённая ручная операция считается всегда, даже если тот же платёж
  есть в выписке: за дублями следит пользователь (его решение 23.12.2026).
- План: неподтверждённые операции с датой >= сегодня + расход «Жизнь» = дневной лимит (life_plan).
- Просрочено: не подтверждено и дата < сегодня. На график и в остаток не идёт, ждёт в таблице: подтвердить
  на дату или перенести вперёд.
- Остаток: kaspi_plan_anchor = деньги на НАЧАЛО дня anchor.date; дальше + приход − расход по дням.
  До даты якоря остатка нет (None).
- Неделя — Пт–Чт, как у лимита.
"""
import calendar as _cal
import math
import uuid
from datetime import date, timedelta

from django.db import connection

from . import kaspi
from .kaspi import CATEGORIES, KaspiError, SPEND_KINDS, today_vn

FRIDAY = 4
LIFE = "Жизнь"
MAX_SPAN_DAYS = 1100          # от якоря до конца показанного месяца
MAX_PARTS = 24


# ---------- мелочи ----------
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


def _int(v, field="id"):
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


def _text(v, field, limit, required=False):
    s = " ".join(str(v or "").split())
    if required and not s:
        raise KaspiError(f"{field}: обязательное поле")
    if len(s) > limit:
        raise KaspiError(f"{field}: не длиннее {limit} символов")
    return s


def _dir(v):
    if v not in ("in", "out"):
        raise KaspiError("direction: in (приход) или out (расход)")
    return v


def week_start_of(d):
    return d - timedelta(days=(d.weekday() - FRIDAY) % 7)


def _rows(cur):
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------- операции ----------
_OP_COLS = "id, direction, title, amount_rub, date, article, comment, confirmed, split_group"


def _state(confirmed, d, today):
    return "fact" if confirmed else ("overdue" if d < today else "plan")


def _op_out(r, today):
    return {"id": r["id"], "direction": r["direction"], "title": r["title"], "rub": float(r["amount_rub"]),
            "date": r["date"].isoformat(), "article": r["article"], "comment": r["comment"],
            "confirmed": r["confirmed"], "state": _state(r["confirmed"], r["date"], today),
            "split": bool(r["split_group"])}


def _get(op_id):
    with connection.cursor() as cur:
        cur.execute(f"SELECT {_OP_COLS} FROM kaspi_plan_ops WHERE id = %s FOR UPDATE", [op_id])
        rows = _rows(cur)
    if not rows:
        raise KaspiError(f"id: операции {op_id} нет")
    return rows[0]


def _fields(b, current=None):
    """Поля операции из запроса; при правке (current) — только присланные."""
    out = {}
    if current is None or "direction" in b:
        out["direction"] = _dir(b.get("direction"))
    if current is None or "title" in b:
        out["title"] = _text(b.get("title"), "title", 120, required=True)
    if current is None or "amount" in b:
        out["amount_rub"] = _num(b.get("amount"), "amount")
    if current is None or "date" in b:
        out["date"] = _date(b.get("date"), "date")
    if current is None or "article" in b:
        out["article"] = _text(b.get("article"), "article", 60)
    if current is None or "comment" in b:
        out["comment"] = _text(b.get("comment"), "comment", 300) or None
    return out


def op_add(b, user_id=None):
    """{direction, title, amount, date, article?, comment?, confirmed?, key}. confirmed — сразу факт (дата <= сегодня)."""
    key, f, today = _key(b), _fields(b), today_vn()
    confirmed = b.get("confirmed") is True
    if confirmed and f["date"] > today:
        raise KaspiError("date: подтверждённая операция не может быть в будущем")
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO kaspi_plan_ops (direction, title, amount_rub, date, article, comment,
                                                   confirmed, confirmed_at, key, created_by)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, %s, %s)
                       ON CONFLICT (key) DO NOTHING RETURNING id""",
                    [f["direction"], f["title"], f["amount_rub"], f["date"], f["article"], f["comment"],
                     confirmed, confirmed, key, user_id])
        row = cur.fetchone()
        if row:
            return {"ok": True, "id": row[0], "result": "created"}
        cur.execute("SELECT id FROM kaspi_plan_ops WHERE key = %s", [key])
        return {"ok": True, "id": cur.fetchone()[0], "result": "duplicate"}


def op_update(b, user_id=None):
    """{id, ...поля}. Перенос — это правка date: подтверждённую нельзя в будущее."""
    op = _get(_int(b.get("id")))
    f = _fields(b, current=op)
    if not f:
        raise KaspiError("нет полей для правки")
    if op["confirmed"] and f.get("date", op["date"]) > today_vn():
        raise KaspiError("date: подтверждённая операция не может быть в будущем — сначала сними подтверждение")
    sets = ", ".join(f"{k} = %s" for k in f)
    with connection.cursor() as cur:
        cur.execute(f"UPDATE kaspi_plan_ops SET {sets} WHERE id = %s", [*f.values(), op["id"]])
    return {"ok": True, "id": op["id"]}


def op_delete(b, user_id=None):
    op = _get(_int(b.get("id")))
    with connection.cursor() as cur:
        cur.execute("DELETE FROM kaspi_plan_ops WHERE id = %s", [op["id"]])
    return {"ok": True, "id": op["id"]}


def op_confirm(b, user_id=None):
    """{id, date?} — операция становится фактом на дату (по умолчанию её дата, но не позже сегодня)."""
    op, today = _get(_int(b.get("id"))), today_vn()
    d = _date(b.get("date"), "date", default=min(op["date"], today))
    if d > today:
        raise KaspiError("date: подтвердить можно сегодняшним днём или раньше")
    with connection.cursor() as cur:
        cur.execute("UPDATE kaspi_plan_ops SET confirmed = true, confirmed_at = now(), date = %s WHERE id = %s",
                    [d, op["id"]])
    return {"ok": True, "id": op["id"], "date": d.isoformat()}


def op_unconfirm(b, user_id=None):
    op = _get(_int(b.get("id")))
    with connection.cursor() as cur:
        cur.execute("UPDATE kaspi_plan_ops SET confirmed = false, confirmed_at = NULL WHERE id = %s", [op["id"]])
    return {"ok": True, "id": op["id"]}


def op_split(b, user_id=None):
    """{id, parts: [{amount, date}]} — 2…24 части, сумма частей = сумме операции. Первая часть — сама операция."""
    op = _get(_int(b.get("id")))
    if op["confirmed"]:
        raise KaspiError("разбить можно только неподтверждённую операцию")
    parts = b.get("parts")
    if not isinstance(parts, list) or not (2 <= len(parts) <= MAX_PARTS):
        raise KaspiError(f"parts: от 2 до {MAX_PARTS} частей")
    ps = [(_num(p.get("amount") if isinstance(p, dict) else None, f"parts[{i}].amount"),
           _date(p.get("date") if isinstance(p, dict) else None, f"parts[{i}].date")) for i, p in enumerate(parts)]
    total = round(sum(a for a, _ in ps), 2)
    if abs(total - float(op["amount_rub"])) > 0.005:
        raise KaspiError(f"parts: сумма частей {total} не равна сумме операции {float(op['amount_rub'])}")
    group = op["split_group"] or uuid.uuid4()
    ids = [op["id"]]
    with connection.cursor() as cur:
        cur.execute("UPDATE kaspi_plan_ops SET amount_rub = %s, date = %s, split_group = %s WHERE id = %s",
                    [ps[0][0], ps[0][1], group, op["id"]])
        for a, d in ps[1:]:
            cur.execute("""INSERT INTO kaspi_plan_ops (direction, title, amount_rub, date, article, comment,
                                                       split_group, key, created_by)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                        [op["direction"], op["title"], a, d, op["article"], op["comment"], group,
                         f"split|{uuid.uuid4().hex}", user_id])
            ids.append(cur.fetchone()[0])
    return {"ok": True, "ids": ids}


def anchor_set(b, user_id=None):
    """{amount, date?} — начальный остаток на начало дня date (по умолчанию сегодня). Может быть отрицательным."""
    amount = _num(b.get("amount"), "amount", positive=False)
    d = _date(b.get("date"), "date", default=today_vn())
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO kaspi_plan_anchor (id, date, amount_rub) VALUES (1, %s, %s)
                       ON CONFLICT (id) DO UPDATE SET date = EXCLUDED.date, amount_rub = EXCLUDED.amount_rub,
                                                      updated_at = now()""", [d, amount])
    return {"ok": True, "anchor": {"date": d.isoformat(), "rub": amount}}


# ---------- «Жизнь»: дневной лимит как плановый расход ----------
def life_plan(today, budget=None):
    """→ функция day → ₽ планового расхода «Жизнь» (для day >= today). Лимита нет — всегда 0.

    Идущий лимит: сегодня — остаток плана дня (как «сегодня можно» в виджете), дальше до конца периода —
    «в день дальше»; после конца периода и для прошедшего/будущего лимита — лимит / дней периода.
    """
    budget = budget or kaspi.budget_status(today)
    a = budget["active"]
    if not a:
        return lambda d: 0.0
    start, end = date.fromisoformat(a["start"]), date.fromisoformat(a["end"])
    limit, n = a["limit_rub"], len(a["days"])
    flat = round(max(0.0, limit / n), 2)
    by_day = {date.fromisoformat(x["date"]): x["rub"] for x in a["days"]}
    if not (start <= today <= end):
        spent_today = budget["today_spent_rub"]
        return lambda d: round(max(0.0, flat - spent_today), 2) if d == today else flat
    before = sum(v for d, v in by_day.items() if d < today)
    left_days = (end - today).days + 1
    plan_today = max(0.0, (limit - before) / left_days)
    today_rest = round(max(0.0, plan_today - by_day.get(today, 0.0)), 2)
    future = round(max(0.0, (limit - a["spent_rub"]) / (left_days - 1)), 2) if left_days > 1 else 0.0

    def f(d):
        if d == today:
            return today_rest
        return future if d <= end else flat
    return f


# ---------- календарь ----------
def _month(v):
    try:
        y, m = (int(x) for x in str(v).split("-"))
        return date(y, m, 1)
    except (TypeError, ValueError):
        raise KaspiError(f"month: YYYY-MM, получено {v!r}")


def calendar(b, user_id=None):
    """{month?: 'YYYY-MM'} → дни месяца (сегменты факта и плана, остаток), недели Пт–Чт, ручные операции, просроченные."""
    today = today_vn()
    first = _month(b["month"]) if b.get("month") else today.replace(day=1)
    last = first.replace(day=_cal.monthrange(first.year, first.month)[1])
    ext_from, ext_to = week_start_of(first), week_start_of(last) + timedelta(days=6)

    with connection.cursor() as cur:
        cur.execute("SELECT date, amount_rub FROM kaspi_plan_anchor WHERE id = 1")
        arow = cur.fetchone()
    anchor = {"date": arow[0], "rub": float(arow[1])} if arow else None
    calc_from = min(ext_from, anchor["date"]) if anchor else ext_from
    if (ext_to - calc_from).days > MAX_SPAN_DAYS:
        raise KaspiError("month: слишком далеко от даты начального остатка — обнови начальный остаток")

    with connection.cursor() as cur:
        cur.execute(f"""SELECT e.op_date, COALESCE(e.category, r.category, 'other'), sum(e.amount_rub)
                          {kaspi._FROM}
                         WHERE e.kind = ANY(%s) AND e.op_date BETWEEN %s AND %s AND e.op_date <= %s
                         GROUP BY 1, 2""", [SPEND_KINDS, calc_from, ext_to, today])
        kaspi_rows = cur.fetchall()
        cur.execute(f"""SELECT {_OP_COLS} FROM kaspi_plan_ops
                         WHERE date BETWEEN %s AND %s ORDER BY date, id""", [calc_from, ext_to])
        ops = _rows(cur)
        cur.execute(f"""SELECT {_OP_COLS} FROM kaspi_plan_ops
                         WHERE NOT confirmed AND date < %s ORDER BY date, id""", [today])
        overdue = _rows(cur)
        cur.execute("SELECT article FROM kaspi_plan_ops WHERE article <> '' GROUP BY 1 ORDER BY max(id) DESC LIMIT 40")
        articles = [r[0] for r in cur.fetchall()]

    segs = {}                                   # date → [сегмент]
    for d, cat, rub in kaspi_rows:
        cat = cat if cat in CATEGORIES else "other"
        v = kaspi._spend(rub) or 0.0            # возврат больше трат дня → приход
        if abs(v) < 0.005:
            continue
        segs.setdefault(d, []).append({"dir": "out" if v > 0 else "in", "rub": round(abs(v), 2), "state": "fact",
                                       "source": "kaspi", "category": cat, "article": CATEGORIES[cat]})
    for r in ops:
        st = _state(r["confirmed"], r["date"], today)
        if st == "overdue":
            continue
        segs.setdefault(r["date"], []).append({"dir": r["direction"], "rub": float(r["amount_rub"]), "state": st,
                                               "source": "manual", "id": r["id"], "title": r["title"],
                                               "article": r["article"]})
    budget = kaspi.budget_status(today)
    life = life_plan(today, budget)
    d = max(today, calc_from)
    while d <= ext_to:
        v = life(d)
        if v > 0:
            segs.setdefault(d, []).append({"dir": "out", "rub": v, "state": "plan", "source": "life", "article": LIFE})
        d += timedelta(days=1)

    days, bal, d = {}, None, calc_from
    while d <= ext_to:
        if anchor and d == anchor["date"]:
            bal = anchor["rub"]
        ss = segs.get(d, [])
        inc = round(sum(s["rub"] for s in ss if s["dir"] == "in"), 2)
        out = round(sum(s["rub"] for s in ss if s["dir"] == "out"), 2)
        start = bal
        if bal is not None:
            bal = round(bal + inc - out, 2)
        days[d] = {"date": d.isoformat(), "in_rub": inc, "out_rub": out, "balance_start": start, "balance_end": bal,
                   "segs": ss}
        d += timedelta(days=1)

    weeks, ws = [], ext_from
    while ws <= ext_to:
        wd = [days[ws + timedelta(days=i)] for i in range(7)]
        weeks.append({"start": ws.isoformat(), "end": (ws + timedelta(days=6)).isoformat(),
                      "balance_start": wd[0]["balance_start"], "balance_end": wd[-1]["balance_end"],
                      "in_rub": round(sum(x["in_rub"] for x in wd), 2),
                      "out_rub": round(sum(x["out_rub"] for x in wd), 2)})
        ws += timedelta(days=7)

    # остаток «сейчас»: на конец сегодня, но без ещё не потраченной «Жизни» и сегодняшнего плана
    now = None
    if anchor and calc_from <= today <= ext_to and days[today]["balance_start"] is not None:
        t = days[today]
        now = round(t["balance_start"] + sum((1 if s["dir"] == "in" else -1) * s["rub"]
                                             for s in t["segs"] if s["state"] == "fact"), 2)
    return {
        "ok": True, "today": today.isoformat(), "month": first.strftime("%Y-%m"),
        "from": first.isoformat(), "to": last.isoformat(),
        "anchor": {"date": anchor["date"].isoformat(), "rub": anchor["rub"]} if anchor else None,
        "balance_now": now,
        "days": [days[first + timedelta(days=i)] for i in range((last - first).days + 1)],
        "weeks": weeks,
        "ops": [_op_out(r, today) for r in ops if r["date"] >= ext_from],
        "overdue": [_op_out(r, today) for r in overdue],
        "articles": articles,
        "category_labels": CATEGORIES,
        "has_limit": bool(budget["active"]),
    }


def facts(b, user_id=None):
    """{from, to} → траты из выписки и наличные построчно (для таблицы без фильтра «Ручные»). Только чтение."""
    today = today_vn()
    frm, to = _date(b.get("from"), "from"), _date(b.get("to"), "to")
    if to < frm or (to - frm).days > 92:
        raise KaspiError("from/to: интервал до 92 дней")
    with connection.cursor() as cur:
        cur.execute(f"""SELECT e.id, e.op_date, e.card, e.merchant, NULLIF(r.name_ru, ''), e.amount_rub,
                               COALESCE(e.category, r.category, 'other')
                          {kaspi._FROM}
                         WHERE e.kind = 'purchase' AND e.op_date BETWEEN %s AND %s AND e.op_date <= %s
                         ORDER BY e.op_date, e.stmt_pos NULLS LAST, e.id""", [frm, to, today])
        rows = cur.fetchall()
    items = []
    for eid, d, card, merchant, name_ru, rub, cat in rows:
        v = kaspi._spend(rub) or 0.0
        cat = cat if cat in CATEGORIES else "other"
        items.append({"id": eid, "date": d.isoformat(), "title": name_ru or merchant, "rub": round(abs(v), 2),
                      "direction": "out" if v >= 0 else "in", "category": cat, "article": CATEGORIES[cat],
                      "cash": card == kaspi.CASH})
    return {"ok": True, "items": items}


ACTIONS = {
    "calendar": calendar, "facts": facts,
    "op_add": op_add, "op_update": op_update, "op_delete": op_delete,
    "op_confirm": op_confirm, "op_unconfirm": op_unconfirm, "op_split": op_split,
    "anchor_set": anchor_set,
}


def run(action, payload, user_id=None):
    fn = ACTIONS.get(action)
    if not fn:
        raise KaspiError(f"unknown action {action!r}: {', '.join(ACTIONS)}")
    return fn(payload or {}, user_id=user_id)
