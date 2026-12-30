"""
kaspi-pay: платёжный календарь — факт до сегодня, план после, линия остатка.

Таблицы kaspi_plan_* — не Django-модели, схема в kaspi-pay/sql/2026-12-23_calendar.sql. Сырой SQL, как в kaspi.py.
Действия (ACTIONS) вызывает Mini App: /api/kaspi/plan/<action> (initData Kaspi-бота).

- Всё в ₽. «Сегодня» — по Вьетнаму (kaspi.today_vn).
- Факт: траты kaspi_expenses (purchase + fx_diff, ВКЛЮЧАЯ «вне лимита» и наличные — это реальные деньги)
  и подтверждённые ручные операции. Подтверждённая ручная операция считается всегда, даже если тот же платёж
  есть в выписке: за дублями следит пользователь (его решение 23.12.2026).
- План: только неподтверждённые ручные операции с датой >= сегодня. Автопрогноза трат «на жизнь» из лимита нет
  (был, убран 23.12.2026: пользователь планирует еду и прочее своими плановыми операциями).
- Просрочено: не подтверждено и дата < сегодня. На график и в остаток не идёт, ждёт в таблице: подтвердить
  на дату или перенести вперёд.
- Выключено (active = false, схема в kaspi-pay/sql/2026-12-30_op_active.sql): ручная операция лежит в таблице, но на график,
  в остаток и в просроченные не идёт — чтобы сравнить прогноз с ней и без неё, не удаляя.
- Остаток: kaspi_plan_anchor = деньги на НАЧАЛО дня anchor.date; дальше + приход − расход по дням.
  До даты якоря остатка нет (None).
- Неделя — Пт–Чт, как у лимита.
- Сверка (kaspi_recon, схема в kaspi-pay/sql/2026-12-28_recon.sql): пользователь вписывает, сколько денег реально
  лежит по источникам (название — свободный текст, валюта ₽/₸/₫), мы переводим в ₽ по курсу ЦБ и пишем разницу
  с «Остатком сегодня». Только запись в историю: начальный остаток и операции сверка не трогает.
"""
import calendar as _cal
import json
import math
import uuid
from datetime import date, timedelta

from django.db import connection

from . import kaspi
from .kaspi import CATEGORIES, KaspiError, SPEND_KINDS, today_vn

FRIDAY = 4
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
_OP_COLS = "id, direction, title, amount_rub, date, article, comment, confirmed, split_group, active"


def _state(confirmed, d, today):
    return "fact" if confirmed else ("overdue" if d < today else "plan")


def _op_out(r, today):
    return {"id": r["id"], "direction": r["direction"], "title": r["title"], "rub": float(r["amount_rub"]),
            "date": r["date"].isoformat(), "article": r["article"], "comment": r["comment"],
            "confirmed": r["confirmed"], "active": r["active"],
            "state": _state(r["confirmed"], r["date"], today) if r["active"] else "off",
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
    if "active" in b:
        if not isinstance(b["active"], bool):
            raise KaspiError("active: true или false")
        out["active"] = b["active"]
    return out


def op_add(b, user_id=None):
    """{direction, title, amount, date, article?, comment?, confirmed?, key}. confirmed — сразу факт (дата <= сегодня)."""
    key, f, today = _key(b), _fields(b), today_vn()
    confirmed = b.get("confirmed") is True
    if confirmed and f["date"] > today:
        raise KaspiError("date: подтверждённая операция не может быть в будущем")
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO kaspi_plan_ops (direction, title, amount_rub, date, article, comment,
                                                   confirmed, confirmed_at, key, created_by, active)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, %s, %s, %s)
                       ON CONFLICT (key) DO NOTHING RETURNING id""",
                    [f["direction"], f["title"], f["amount_rub"], f["date"], f["article"], f["comment"],
                     confirmed, confirmed, key, user_id, f.get("active", True)])
        row = cur.fetchone()
        if row:
            return {"ok": True, "id": row[0], "result": "created"}
        cur.execute("SELECT id FROM kaspi_plan_ops WHERE key = %s", [key])
        return {"ok": True, "id": cur.fetchone()[0], "result": "duplicate"}


def op_update(b, user_id=None):
    """{id, ...поля}. Перенос — это правка date: подтверждённую нельзя в будущее. active: false — выключить."""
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
                                                       split_group, key, created_by, active)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                        [op["direction"], op["title"], a, d, op["article"], op["comment"], group,
                         f"split|{uuid.uuid4().hex}", user_id, op["active"]])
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
                         WHERE NOT confirmed AND active AND date < %s ORDER BY date, id""", [today])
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
        if st == "overdue" or not r["active"]:
            continue
        segs.setdefault(r["date"], []).append({"dir": r["direction"], "rub": float(r["amount_rub"]), "state": st,
                                               "source": "manual", "id": r["id"], "title": r["title"],
                                               "article": r["article"]})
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

    # остаток «сейчас»: на конец сегодня, но без сегодняшнего плана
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
    }


def facts(b, user_id=None):
    """{from, to} → траты из выписки и наличные построчно (для таблицы без фильтра «Ручные»). Только чтение."""
    today = today_vn()
    frm, to = _date(b.get("from"), "from"), _date(b.get("to"), "to")
    if to < frm or (to - frm).days > 92:
        raise KaspiError("from/to: интервал до 92 дней")
    with connection.cursor() as cur:
        cur.execute(f"""SELECT e.id, e.op_date, e.card, e.merchant, NULLIF(r.name_ru, ''), e.amount_rub,
                               COALESCE(e.category, r.category, 'other'), NULLIF(c.label, ''), c.color
                          {kaspi._FROM}
                          LEFT JOIN kaspi_cards c ON c.card = e.card
                         WHERE e.kind = 'purchase' AND e.op_date BETWEEN %s AND %s AND e.op_date <= %s
                         ORDER BY e.op_date, e.stmt_pos NULLS LAST, e.id""", [frm, to, today])
        rows = cur.fetchall()
    items = []
    for eid, d, card, merchant, name_ru, rub, cat, who, who_color in rows:
        v = kaspi._spend(rub) or 0.0
        cat = cat if cat in CATEGORIES else "other"
        items.append({"id": eid, "date": d.isoformat(), "title": name_ru or merchant, "rub": round(abs(v), 2),
                      "direction": "out" if v >= 0 else "in", "category": cat, "article": CATEGORIES[cat],
                      "cash": card == kaspi.CASH,
                      # чья трата — владелец карты (kaspi_cards.label); у наличных владельца нет
                      "who": None if card == kaspi.CASH else who, "who_color": who_color})
    return {"ok": True, "items": items}


# ---------- сверка ----------
RECON_CUR = ("RUB", "KZT", "VND")
MAX_RECON_ITEMS = 30
RECON_HISTORY = 30


def _fx():
    day, kzt, vnd = kaspi._fx_rate()
    return {"day": day.isoformat(), "kzt_rub": float(kzt), "vnd_rub": float(vnd) if vnd else None}


def _f(v):
    return float(v) if v is not None else None


def recon_get(b, user_id=None):
    """→ остаток календаря на сегодня, курс ЦБ и последние сверки (свежие сверху). Только чтение."""
    try:
        fx = _fx()
    except KaspiError:                           # курса нет совсем — рубли сверить всё равно можно
        fx = None
    with connection.cursor() as cur:
        cur.execute("""SELECT id, date, items, total_rub, expected_rub, diff_rub, created_at
                         FROM kaspi_recon ORDER BY created_at DESC, id DESC LIMIT %s""", [RECON_HISTORY])
        rows = cur.fetchall()
    history = [{"id": i, "date": d.isoformat(), "at": at.isoformat(),
                "items": json.loads(items) if isinstance(items, str) else items,     # jsonb из Django-курсора — строка
                "total_rub": float(total), "expected_rub": _f(exp), "diff_rub": _f(diff)}
               for i, d, items, total, exp, diff, at in rows]
    return {"ok": True, "today": today_vn().isoformat(), "expected_rub": calendar({})["balance_now"],
            "fx": fx, "history": history}


def _recon_items(raw, old_rates=None):
    """Строки сверки → [{source, currency, amount, rate, rub}]. old_rates — курсы прошлой версии сверки
    ({'KZT': .., 'VND': ..}): при правке старой сверки валюту считаем по ним, а не по сегодняшнему курсу."""
    if not isinstance(raw, list) or not (1 <= len(raw) <= MAX_RECON_ITEMS):
        raise KaspiError(f"items: от 1 до {MAX_RECON_ITEMS} источников")
    fx, items = None, []
    for i, it in enumerate(raw):
        if not isinstance(it, dict):
            raise KaspiError(f"items[{i}]: нужен объект {{source, currency, amount}}")
        source = _text(it.get("source"), f"items[{i}].source", 60, required=True)
        cur_code = str(it.get("currency") or "").upper()
        if cur_code not in RECON_CUR:
            raise KaspiError(f"items[{i}].currency: {', '.join(RECON_CUR)}")
        amount = _num(it.get("amount"), f"items[{i}].amount", positive=False)
        rate = 1.0
        if cur_code != "RUB":
            rate = (old_rates or {}).get(cur_code)
            if not rate:
                fx = fx or _fx()
                rate = fx["kzt_rub" if cur_code == "KZT" else "vnd_rub"]
            if not rate:
                raise KaspiError(f"items[{i}].currency: нет курса ЦБ для {cur_code}")
        items.append({"source": source, "currency": cur_code, "amount": amount, "rate": rate,
                      "rub": round(amount * rate, 2)})
    return items


def recon_save(b, user_id=None):
    """{items: [{source, currency: RUB|KZT|VND, amount}], key} — сумма источников в ₽ против «Остатка сегодня».
    amount может быть нулём или минусом (долг по кредитке). Разницу считаем здесь, не на фронте."""
    key, items = _key(b), _recon_items(b.get("items"))
    total = round(sum(x["rub"] for x in items), 2)
    expected = calendar({})["balance_now"]
    diff = round(total - expected, 2) if expected is not None else None
    with connection.cursor() as cur:
        cur.execute("""INSERT INTO kaspi_recon (date, items, total_rub, expected_rub, diff_rub, key, created_by)
                       VALUES (%s, %s::jsonb, %s, %s, %s, %s, %s)
                       ON CONFLICT (key) DO NOTHING RETURNING id""",
                    [today_vn(), json.dumps(items, ensure_ascii=False), total, expected, diff, key, user_id])
        row = cur.fetchone()
        if row:
            return {"ok": True, "id": row[0], "result": "created", "total_rub": total, "expected_rub": expected,
                    "diff_rub": diff}
        cur.execute("SELECT id FROM kaspi_recon WHERE key = %s", [key])
        return {"ok": True, "id": cur.fetchone()[0], "result": "duplicate"}


def recon_update(b, user_id=None):
    """{id, items} — правка сохранённой сверки. Сегодняшняя: свежий курс и свежий «Остаток сегодня».
    Прошлых дней: остаток календаря и курсы остаются как были в день сверки, меняются только источники и суммы."""
    rid, today = _int(b.get("id")), today_vn()
    with connection.cursor() as cur:
        cur.execute("SELECT date, items, expected_rub FROM kaspi_recon WHERE id = %s FOR UPDATE", [rid])
        row = cur.fetchone()
        if not row:
            raise KaspiError(f"id: сверки {rid} нет")
        d, old, expected = row[0], row[1], _f(row[2])
        old_rates = None
        if d == today:
            expected = calendar({})["balance_now"]
        else:
            old = json.loads(old) if isinstance(old, str) else old
            old_rates = {x["currency"]: x["rate"] for x in old if x.get("currency") != "RUB" and x.get("rate")}
        items = _recon_items(b.get("items"), old_rates)
        total = round(sum(x["rub"] for x in items), 2)
        diff = round(total - expected, 2) if expected is not None else None
        cur.execute("UPDATE kaspi_recon SET items = %s::jsonb, total_rub = %s, expected_rub = %s, diff_rub = %s WHERE id = %s",
                    [json.dumps(items, ensure_ascii=False), total, expected, diff, rid])
    return {"ok": True, "id": rid, "total_rub": total, "expected_rub": expected, "diff_rub": diff}


def recon_delete(b, user_id=None):
    rid = _int(b.get("id"))
    with connection.cursor() as cur:
        cur.execute("DELETE FROM kaspi_recon WHERE id = %s RETURNING id", [rid])
        if not cur.fetchone():
            raise KaspiError(f"id: сверки {rid} нет")
    return {"ok": True, "id": rid}


ACTIONS = {
    "calendar": calendar, "facts": facts,
    "recon_get": recon_get, "recon_save": recon_save, "recon_update": recon_update, "recon_delete": recon_delete,
    "op_add": op_add, "op_update": op_update, "op_delete": op_delete,
    "op_confirm": op_confirm, "op_unconfirm": op_unconfirm, "op_split": op_split,
    "anchor_set": anchor_set,
}


def run(action, payload, user_id=None):
    fn = ACTIONS.get(action)
    if not fn:
        raise KaspiError(f"unknown action {action!r}: {', '.join(ACTIONS)}")
    return fn(payload or {}, user_id=user_id)
