"""
JSON-эндпоинты Mini App. Контракты совпадают с прежними n8n-вебхуками
(см. ../n8n-fitness-scan/CLAUDE.md), с двумя уточнениями на реальной БД:
  - delete-food теперь по `id` (а не по номеру строки);
  - food-log/workout-today принимают `date` (backdating без костылей).
Авторизация + CORS — в middleware; здесь уже есть request.tg_user / request.payload.
"""
import hashlib
import json
import shutil
from datetime import date as date_cls, time as time_cls, timedelta
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_exempt

from . import budget, calc, content, kaspi, platega, reels, streak
from .models import (
    BodyParams, ExerciseLibrary, FoodLog, Payment, Product, Profile, Streak, WalkingLog, WaterLog,
    WorkoutBlock, WorkoutCatalog, WorkoutDone, WorkoutLog,
)


def _f(v):
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _i(v):
    try:
        return int(float(v)) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _bool(v):
    """None → «поле не прислали» (не трогаем), иначе строгий bool.
    Фронт шлёт JSON true/false, бот может прислать строку."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "да")


def _hhmm(v):
    """\"18:40\" → datetime.time. Мусор/пусто → None."""
    try:
        h, m = str(v).strip().split(":")[:2]
        h, m = int(h), int(m)
    except (ValueError, TypeError, AttributeError):
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return time_cls(hour=h, minute=m)


# ---------- helpers ----------
def today():
    return timezone.localdate()


def now_hm():
    return timezone.localtime().strftime("%H:%M")


def meal_type_for_hour(h):
    if h < 11:
        return "завтрак"
    if h < 16:
        return "обед"
    if h < 19:
        return "перекус"
    return "ужин"


def parse_date(s):
    try:
        return date_cls.fromisoformat(s) if isinstance(s, str) else None
    except ValueError:
        return None


def ok(data, status=200):
    return JsonResponse(data, status=status)


# ---------- endpoints ----------
def health(request):
    return ok({"ok": True, "service": "fitness-api"})


def _catch_up(request):
    """Догнать неоценённые завершённые дни (серия не зависит от крона). Best-effort:
    серия — не критичный путь, ошибки не должны ломать основной ответ."""
    try:
        streak.catch_up(request.tg_user)
    except Exception:
        pass


def dashboard(request):
    _catch_up(request)
    return ok(calc.compute_dashboard(request.tg_user, today()))


def food_log(request):
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    items = []
    for f in FoodLog.objects.filter(user=user, date=day).order_by("time", "id"):
        items.append({
            "id": f.id, "time": f.time or "", "description": f.description or "",
            "kcal": int(f.kcal or 0), "protein": calc.r1(f.protein),
            "fat": calc.r1(f.fat), "carbs": calc.r1(f.carbs),
            "meal_type": f.meal_type or "",
            "grams": f.grams,  # число → правка пересчётом по граммам; null → только числами
        })
    s = {"kcal": round(sum(i["kcal"] for i in items)),
         "protein": calc.r1(sum(i["protein"] for i in items)),
         "fat": calc.r1(sum(i["fat"] for i in items)),
         "carbs": calc.r1(sum(i["carbs"] for i in items))}
    return ok({"ok": True, "date": day.isoformat(), "items": items, "sum": s})


def delete_food(request):
    user = request.tg_user
    fid = request.payload.get("id")
    deleted, _ = FoodLog.objects.filter(user=user, id=fid).delete()
    if not deleted:
        return ok({"ok": False, "error": "not_found"}, status=404)
    return ok({"ok": True})


def update_food(request):
    """Точечное изменение записи дневника: приём, описание, КБЖУ, граммовка.
    Значения берём как есть (клиент уже пересчитал КБЖУ при смене граммов) —
    обновляем только присланные поля."""
    user = request.tg_user
    p = request.payload
    fid = p.get("id")
    fields = {}
    if p.get("meal_type") is not None:
        fields["meal_type"] = str(p.get("meal_type"))[:32]
    if p.get("description") is not None:
        fields["description"] = str(p.get("description"))
    if p.get("date") is not None:               # перенос записи на другой день
        d = parse_date(p.get("date"))
        if d:
            fields["date"] = d
    if p.get("kcal") is not None:
        fields["kcal"] = round(float(p.get("kcal") or 0))
    for k in ("protein", "fat", "carbs"):
        if p.get(k) is not None:
            fields[k] = float(p.get(k) or 0)
    if "grams" in p:                       # явный null → сбросить граммовку (станет порционной)
        fields["grams"] = _f(p.get("grams"))
    if not fields:
        return ok({"ok": False, "error": "nothing_to_update"}, status=400)
    updated = FoodLog.objects.filter(user=user, id=fid).update(**fields)
    if not updated:
        return ok({"ok": False, "error": "not_found"}, status=404)
    return ok({"ok": True})


def repeat_food(request):
    _catch_up(request)
    user = request.tg_user
    p = request.payload
    day = parse_date(p.get("date")) or today()  # по умолчанию — сегодня
    now = timezone.localtime()
    FoodLog.objects.create(
        user=user, date=day, time=now.strftime("%H:%M"),
        description=p.get("description", "") or "",
        kcal=round(float(p.get("kcal") or 0)),
        protein=float(p.get("protein") or 0),
        fat=float(p.get("fat") or 0),
        carbs=float(p.get("carbs") or 0),
        meal_type=(str(p.get("meal_type"))[:32] if p.get("meal_type") else meal_type_for_hour(now.hour)),
        grams=_f(p.get("grams")),  # если граммовка известна — запись станет весовой (правка пересчётом)
    )
    return ok({"ok": True, "message": "добавлено"})


def workout_today(request):
    day = parse_date(request.payload.get("date")) or today()
    raw_block = request.payload.get("block")
    forced_block = int(raw_block) if raw_block else None
    return ok(calc.compute_workout(request.tg_user, day, forced_block))


def toggle_exercise(request):
    user = request.tg_user
    p = request.payload
    day = parse_date(p.get("date")) or today()
    block = int(p.get("block_num") or 0)
    exercise = (p.get("exercise") or "").strip()
    if not block or not exercise:
        return ok({"ok": False, "error": "missing_fields"}, status=400)
    done = p.get("done") is True or str(p.get("done")).upper() == "TRUE"
    WorkoutDone.objects.update_or_create(
        user=user, date=day, block_num=block, exercise=exercise,
        defaults={"done": done},
    )
    return ok({"ok": True})


def complete_workout(request):
    """Фиксирует тренировку за день → строка в workout_log (upsert по user+date).
    Блок берём из payload (выбранный на странице), иначе — ожидаемый для сегодня.
    Работает и задним числом. kcal_burned считается ТОЛЬКО по ВЫПОЛНЕННЫМ
    (отмеченным) упражнениям — done_workout_stats (позже заменит Apple Watch)."""
    _catch_up(request)
    user = request.tg_user
    p = request.payload
    day = parse_date(p.get("date")) or today()
    raw = p.get("block")
    block = int(raw) if raw else None
    if not block:
        exp = calc.expected_today(user, day)
        if exp["type"] != "workout":
            return ok({"ok": False, "error": "no_block"}, status=400)
        block = exp["number"]

    label = next((b["label"] for b in calc.active_blocks_list(user)
                  if b["block_num"] == block), f"№{block}")
    kcal_auto, duration = calc.done_workout_stats(user, day, block)
    # ручной приоритет: если юзер задал расход — берём его
    override = _i(p.get("kcal_burned"))
    kcal = override if override is not None else kcal_auto
    defaults = {"day_plan": label, "kcal_burned": kcal,
                "duration_min": duration, "source": "app"}
    # Загруженность зала. Кладём в defaults ТОЛЬКО если ключ реально пришёл —
    # иначе повторное «Завершить» (или вызов из бота) затёрло бы отметку в None.
    crowd = _bool(p.get("crowd"))
    if crowd is not None:
        defaults["crowd"] = crowd
    # Время окончания — локальное клиентское; для задним числом фронт его не шлёт,
    # и подставлять «сейчас» нельзя (испортит статистику по часам).
    logged_time = _hhmm(p.get("time"))
    if logged_time is None and day == today():
        logged_time = timezone.localtime().time().replace(second=0, microsecond=0)
    if logged_time is not None:
        defaults["logged_time"] = logged_time
    obj, created = WorkoutLog.objects.update_or_create(
        user=user, date=day, defaults=defaults,
    )
    return ok({"ok": True, "created": created, "kcal_burned": kcal,
               "budget": calc.budget_breakdown(user, day)})


def uncomplete_workout(request):
    """Отменить подтверждение тренировки за день → удалить строку workout_log.
    Расход тренировки уходит из бюджета (лимит уменьшается). Галочки упражнений
    (workout_done) НЕ трогаем — можно перевыполнить и подтвердить заново."""
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    deleted, _ = WorkoutLog.objects.filter(user=user, date=day).delete()
    return ok({"ok": True, "deleted": bool(deleted)})


# ---------- загруженность зала ----------
WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
CROWD_WINDOW_DAYS = 180   # глубже смотреть смысла нет: зал и расписание меняются
CROWD_MIN_SAMPLES = 3     # меньше 3 отметок в слоте — это ещё не закономерность


def workout_crowd(request):
    """Переставить тумблер «много людей» у уже зафиксированной тренировки,
    не пересчитывая заново ккал (отдельно от complete-workout)."""
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    crowd = _bool(request.payload.get("crowd"))
    updated = WorkoutLog.objects.filter(user=user, date=day).update(crowd=crowd)
    if not updated:
        return ok({"ok": False, "error": "not_logged"}, status=400)
    return ok({"ok": True, "crowd": crowd})


def _gym_crowd_data(user, ref_day=None):
    """Агрегация отметок загруженности по (день недели × 2-часовой слот).

    Чистая функция (без request) — её удобно дёрнуть из manage.py shell.
    Данных мало (~3 тренировки в неделю), поэтому считаем в Python, а не в SQL.
    """
    ref_day = ref_day or today()
    since = ref_day - timedelta(days=CROWD_WINDOW_DAYS)
    rows = list(
        WorkoutLog.objects
        .filter(user=user, date__gte=since, crowd__isnull=False, logged_time__isnull=False)
        .order_by("-date")
    )

    buckets = {}
    for r in rows:
        key = (r.date.weekday(), r.logged_time.hour - r.logged_time.hour % 2)
        b = buckets.setdefault(key, {"n": 0, "crowded": 0})
        b["n"] += 1
        b["crowded"] += 1 if r.crowd else 0

    cells = []
    for (wd, slot), b in sorted(buckets.items()):
        pct = round(100 * b["crowded"] / b["n"])
        cells.append({"wd": wd, "slot": slot, "n": b["n"], "crowded": b["crowded"], "pct": pct})

    insights = []
    for c in sorted(cells, key=lambda c: (-c["n"], c["wd"], c["slot"])):
        if c["n"] < CROWD_MIN_SAMPLES:
            continue
        if c["pct"] >= 70:
            verdict, cnt = "обычно много народу", c["crowded"]
        elif c["pct"] <= 30:
            verdict, cnt = "обычно свободно", c["n"] - c["crowded"]
        else:
            continue
        insights.append({
            "wd": c["wd"], "slot": c["slot"], "pct": c["pct"], "n": c["n"],
            "text": "%s %02d:00–%02d:00 — %s (%d из %d)" % (
                WEEKDAYS_RU[c["wd"]], c["slot"], c["slot"] + 2, verdict, cnt, c["n"]),
        })

    recent = [{
        "date": r.date.isoformat(),
        "wd": WEEKDAYS_RU[r.date.weekday()],
        "time": r.logged_time.strftime("%H:%M"),
        "crowd": r.crowd,
        "label": r.day_plan,
    } for r in rows[:10]]

    return {
        "ok": True,
        "total": len(rows),
        "min_samples": CROWD_MIN_SAMPLES,
        "cells": cells,
        "insights": insights[:3],
        "recent": recent,
    }


def gym_crowd(request):
    return ok(_gym_crowd_data(request.tg_user))


# ---------- cron (серверные, токен-авторизация в middleware) ----------
def cron_meal_reminders(request):
    """Напоминания о еде: window=afternoon|evening|undereat. Возвращает сообщения для рассылки.
    undereat (на 22:00) — кто за день съел < 50% плана ккал (день не пойдёт в серию)."""
    p = request.payload
    window = p.get("window") or "afternoon"
    day = parse_date(p.get("date")) or today()
    if window == "undereat":
        msgs = streak.undereating_warnings(day)
    else:
        msgs = streak.meal_reminders(window, day)
    return ok({"ok": True, "window": window, "messages": msgs})


def cron_morning(request):
    """Утренний план на день по ВСЕМ approved-юзерам (крон 08:00). Возвращает
    [{chat_id, text}] — n8n только разворачивает список и шлёт в Telegram.
    Раньше текст собирал JS-нод в n8n, читавший таблицы без WHERE user_id."""
    day = parse_date(request.payload.get("date")) or today()
    msgs = streak.morning_messages(day)
    return ok({"ok": True, "date": day.isoformat(), "messages": msgs})


def cron_workout_ping(request):
    """Вечерний пинг (крон 23:00): у кого сегодня был трен-день по циклу, но нет
    подтверждения. Возвращает [{chat_id, text}] — n8n только шлёт в Telegram."""
    day = parse_date(request.payload.get("date")) or today()
    msgs = streak.workout_pings(day)
    return ok({"ok": True, "date": day.isoformat(), "messages": msgs})


def cron_weekly(request):
    """Итоги недели (крон вс 21:00) по всем approved-юзерам: [{chat_id, text}]."""
    day = parse_date(request.payload.get("date")) or today()
    msgs = streak.weekly_reports(day)
    return ok({"ok": True, "date": day.isoformat(), "messages": msgs})


def cron_evaluate_day(request):
    """Оценка дня по всем юзерам: двигает серии, возвращает сообщения (вехи/заморозки/сбросы).
    По умолчанию (без явной даты в теле) оцениваем ВЧЕРАШНИЙ, уже полностью завершённый день:
    оценивать «сегодня» в 23:40 нельзя — поздно залогированная еда или подтверждённая после
    запуска крона тренировка давали ложный промах и замораживали серию. Явная дата (бэкфилл)
    уважается как есть."""
    day = parse_date(request.payload.get("date")) or (today() - timedelta(days=1))
    msgs = streak.evaluate_all(day)
    return ok({"ok": True, "date": day.isoformat(), "messages": msgs})


def cron_refresh_exercises(request):
    """Синхронизация справочника упражнений из публичного JSON (фронт-репо на Pages).
    Апсерт по `key`, удаление отсутствующих в источнике. Дёргает n8n-крон раз в месяц
    (и можно вручную для первого импорта). Авторизация — X-Cron-Secret в middleware."""
    url = settings.EXERCISES_SOURCE_URL
    try:
        req = Request(url, headers={"User-Agent": "fitness-bot", "Accept": "application/json"})
        with urlopen(req, timeout=20) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return ok({"ok": False, "error": "fetch_failed", "detail": str(e)}, status=502)

    items = payload.get("exercises") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        return ok({"ok": False, "error": "empty_source"}, status=502)

    seen = set()
    created = updated = 0
    for it in items:
        key = (it.get("key") or "").strip()
        name = (it.get("name") or "").strip()
        if not key or not name:
            continue
        seen.add(key)
        fields = {
            "name": name,
            "section": (it.get("section") or "").strip(),
            "muscle_group": (it.get("muscle_group") or "").strip(),
            "equipment": (it.get("equipment") or "").strip(),
            "sets": str(it.get("sets") or "").strip(),
            "reps": str(it.get("reps") or "").strip(),
            "met": _f(it.get("met")),
            "default_min": _i(it.get("default_min")),
            "cue": (it.get("cue") or "").strip(),
        }
        _, was_created = ExerciseLibrary.objects.update_or_create(key=key, defaults=fields)
        created += int(was_created)
        updated += int(not was_created)
    deleted, _ = ExerciseLibrary.objects.exclude(key__in=seen).delete()
    return ok({"ok": True, "imported": created, "updated": updated,
               "deleted": deleted, "total": len(seen)})


def reels_assemble(request):
    """Сборщик Reels: таймлайн (ai/clip/image) → один вертикальный MP4. Сервер-сервер,
    дёргает n8n по X-Cron-Secret (авторизация в middleware, ветка /api/reels/).
    Отдаёт готовый MP4 бинарём — n8n forward'ит его в Telegram. БД не трогает.
    Контракт входа — см. fitness/reels.py.

    NB: рендер синхронный и может быть дольше gunicorn --timeout (60с) на длинных/
    многосегментных роликах. Для теста (короткие ролики) ок; при удлинении — вынести
    в фоновую задачу или поднять timeout только для этого маршрута."""
    workdir = None
    try:
        final, workdir = reels.assemble(request.payload)
        with open(final, "rb") as f:
            data = f.read()
    except reels.AssembleError as e:
        return ok({"ok": False, "error": "assemble_failed", "detail": str(e)}, status=502)
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
    resp = HttpResponse(data, content_type="video/mp4")
    resp["Content-Disposition"] = 'attachment; filename="reel.mp4"'
    return resp


def content_scout(request):
    """Разведка для канала Рыжа: ленты каналов-доноров → снапшоты → посты-выбросы.
    Сервер-сервер, дёргает n8n (Ryzh_Scout) по X-Cron-Secret (ветка /api/content/ в
    middleware). Логика и формат ответа — fitness/content.py."""
    return ok(content.scout())


# ---------- kaspi-pay (Mini App Kaspi-бота) ----------
@xframe_options_exempt          # web.telegram.org открывает Mini App во фрейме
def kaspi_app(request):
    """Страница Mini App: вкладки Сегодня / Неделя / Месяц. Данные тянет из kaspi/summary."""
    return render(request, "kaspi/app.html")


def kaspi_summary(request):
    """Траты за период + фильтры (card, category) + состояние лимита. Авторизация — middleware."""
    p = request.payload
    try:
        return ok(kaspi.summary(p.get("period", "day"), start=p.get("from"), end=p.get("to"),
                                card=p.get("card") or None, category=p.get("category") or None,
                                only_excluded=p.get("only_excluded") is True))
    except kaspi.KaspiError as e:
        return ok({"ok": False, "error": str(e)}, status=400)


def kaspi_budget_set(request):
    """Новый лимит на период: {start, end, limit_rub}. Общий на всех пользователей бота."""
    p = request.payload
    try:
        bid = kaspi.budget_set(p.get("start"), p.get("end"), p.get("limit_rub"),
                               user_id=(request.kaspi_user or {}).get("id"))
    except kaspi.KaspiError as e:
        return ok({"ok": False, "error": str(e)}, status=400)
    return ok({"ok": True, "id": bid, "budget": kaspi.budget_status()})


def kaspi_expense_update(request):
    """Правка траты: {id, category?, excluded?, apply_to_merchant?}."""
    p = request.payload
    kw = {k: p[k] for k in ("category", "excluded") if k in p}
    try:
        res = kaspi.expense_update(int(p.get("id") or 0), apply_to_merchant=bool(p.get("apply_to_merchant")), **kw)
    except (kaspi.KaspiError, ValueError) as e:
        return ok({"ok": False, "error": str(e)}, status=400)
    return ok({"ok": True, **res})

def kaspi_cash_add(request):
    """Трата наличными: {date, amount, currency: RUB|VND, merchant?, category?, excluded?} → ₽ по курсу ЦБ."""
    p = request.payload
    try:
        res = kaspi.cash_add(p.get("date"), p.get("amount"), p.get("currency"), merchant=p.get("merchant") or "",
                             category=p.get("category") or "other", excluded=p.get("excluded") is True,
                             user_id=(request.kaspi_user or {}).get("id"))
    except kaspi.KaspiError as e:
        return ok({"ok": False, "error": str(e)}, status=400)
    return ok({"ok": True, **res})


def kaspi_cash_delete(request):
    """Удалить ручную трату наличными: {id}. Строки выписки не удаляются."""
    try:
        kaspi.cash_delete(int(request.payload.get("id") or 0))
    except (kaspi.KaspiError, ValueError) as e:
        return ok({"ok": False, "error": str(e)}, status=400)
    return ok({"ok": True})

def _budget_call(request, action, user_id):
    try:
        with transaction.atomic():
            return ok(budget.run(action, request.payload, user_id=user_id))
    except kaspi.KaspiError as e:
        return ok({"ok": False, "error": str(e)}, status=400)


def kaspi_budget(request, action):
    """Недельный бюджет из Mini App: /api/kaspi/budget/<action> (initData Kaspi-бота). Действия — budget.ACTIONS."""
    return _budget_call(request, action, (request.kaspi_user or {}).get("id"))


def kaspi_bot(request, action):
    """Те же действия для n8n (MCP Claude): /api/kaspi-bot/<action>, авторизация X-Cron-Secret (middleware)."""
    return _budget_call(request, action, None)


def exercises(request):
    """Справочник упражнений для приложения/будущего коуча. Опц. фильтр ?section / по группе."""
    qs = ExerciseLibrary.objects.all().order_by("section", "muscle_group", "name")
    section = (request.payload.get("section") or "").strip()
    if section:
        qs = qs.filter(section=section)
    items = [{
        "key": e.key, "name": e.name, "section": e.section, "muscle_group": e.muscle_group,
        "equipment": e.equipment, "sets": e.sets, "reps": e.reps,
        "met": e.met, "default_min": e.default_min, "cue": e.cue,
    } for e in qs]
    return ok({"ok": True, "items": items, "count": len(items)})


# ---------- платежи / подписка (Platega) — заготовка ----------
# Статусы Platega: PENDING / CONFIRMED / CANCELED / CHARGEBACKED. Успех = CONFIRMED
# (синонимы оставлены на случай других провайдеров/методов). TODO: CHARGEBACKED →
# отзывать подписку, когда подключим возвраты.
_PAY_SUCCESS = {"CONFIRMED", "SUCCESS", "PAID", "COMPLETED"}


def _sub_plans():
    """Тарифы подписки — единый источник истины (для paywall во фронте И для
    начисления дней в колбэке). Цена в валюте провайдера (RUB), срок в днях."""
    return {
        "month": {"title": "Месяц", "price": settings.SUBSCRIPTION_PRICE_RUB,
                  "days": settings.SUBSCRIPTION_DAYS},
        "year":  {"title": "Год", "price": settings.SUBSCRIPTION_YEAR_PRICE_RUB,
                  "days": settings.SUBSCRIPTION_YEAR_DAYS},
    }


def _resolve_plan(name):
    """Нормализовать план из запроса/записи к известному тарифу (фолбэк — месяц)."""
    plans = _sub_plans()
    return plans.get(str(name or "month"), plans["month"])


def _payments_live():
    """Кнопку подписки можно жать: ключи Platega заданы И рубильник в .env включён."""
    return bool(settings.SUBSCRIPTION_ENABLED and platega.configured())


def subscription_status(request):
    """Состояние подписки для фронта (paywall). `enabled` — можно ли инициировать
    оплату (ключи заданы И SUBSCRIPTION_ENABLED); если нет — фронт держит «Скоро».
    `plans` — тарифы (цена/дни): фронт рисует цены отсюда, чтобы UI не расходился
    со списанием."""
    u = request.tg_user
    until = u.subscription_until
    return ok({
        "ok": True,
        "active": u.subscription_active,
        "until": until.isoformat() if until else None,
        "configured": platega.configured(),
        "enabled": _payments_live(),
        "price": settings.SUBSCRIPTION_PRICE_RUB,
        "currency": "RUB",
        "days": settings.SUBSCRIPTION_DAYS,
        "method": settings.SUBSCRIPTION_PAYMENT_METHOD,   # дефолтный способ (2=СБП)
        "plans": _sub_plans(),
    })


def subscription_create(request):
    """Создать платёж за подписку → вернуть ссылку на оплату Platega.
    Пока платежи не настроены / выключены — отдаём payments_disabled (фронт «Скоро»)."""
    u = request.tg_user
    if not _payments_live():
        return ok({"ok": False, "error": "payments_disabled"}, status=503)

    plan = str(request.payload.get("plan") or "month")[:32]
    if plan not in _sub_plans():
        plan = "month"
    tariff = _resolve_plan(plan)
    method = platega.resolve_method(request.payload.get("method"))  # по умолчанию СБП(2)
    amount = tariff["price"]                                         # цена ПО ПЛАНУ
    internal = f"sub:{u.telegram_id}:{plan}"
    pay = Payment.objects.create(user=u, amount=amount, currency="RUB", method=method,
                                 status="PENDING", plan=plan, payload=internal)
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    try:
        res = platega.create_transaction(
            amount=amount, currency="RUB", payment_method=method,
            description=f"Подписка Рыж ({tariff['title']})",
            return_url=f"{base}/?paid=1", failed_url=f"{base}/?paid=0",
            payload=internal, user_id=u.telegram_id, user_name=u.first_name or "",
        )
    except platega.PlategaError as e:
        pay.status = "ERROR"
        pay.save(update_fields=["status", "updated_at"])
        return ok({"ok": False, "error": "provider", "detail": str(e)}, status=502)

    pay.transaction_id = str(res.get("transactionId") or "")
    pay.status = str(res.get("status") or "PENDING")
    pay.pay_url = platega.pay_link(res)   # метод-эндпоинт: redirect; методless: url
    pay.save(update_fields=["transaction_id", "status", "pay_url", "updated_at"])
    return ok({"ok": True, "url": pay.pay_url, "transactionId": pay.transaction_id,
               "status": pay.status, "method": method, "expiresIn": res.get("expiresIn")})


def payments_platega_callback(request):
    """Колбэк Platega о статусе платежа (сервер-сервер, без initData — авторизация
    общим секретом в middleware). Обновляет Payment; при успехе продлевает подписку
    и включает доступ к боту. Идемпотентно (повторный CONFIRMED не продлевает дважды)."""
    p = request.payload or {}
    tx = str(p.get("transactionId") or p.get("id") or "").strip()
    status = str(p.get("status") or "").upper()
    if not tx:
        return ok({"ok": False, "error": "no_tx"}, status=400)
    pay = Payment.objects.filter(transaction_id=tx).first()
    if not pay:
        return ok({"ok": False, "error": "unknown_tx"}, status=404)

    was_success = pay.status.upper() in _PAY_SUCCESS
    if status:
        pay.status = status
        pay.save(update_fields=["status", "updated_at"])

    if status in _PAY_SUCCESS and not was_success:
        u = pay.user
        now = timezone.now()
        days = _resolve_plan(pay.plan)["days"]   # срок ПО ПЛАНУ (месяц/год)
        start = u.subscription_until if (u.subscription_until and u.subscription_until > now) else now
        u.subscription_until = start + timedelta(days=days)
        u.has_bot_access = True   # синхронизируем со старым флагом доступа к боту
        u.save(update_fields=["subscription_until", "has_bot_access"])
    return ok({"ok": True})


def profile(request):
    """Профиль для настроек: редактируемые параметры тела + посчитанные КБЖУ (read-only).
    `complete` — заполнены ли обязательные поля и посчитан target_kcal (для онбординга)."""
    p = getattr(request.tg_user, "profile", None)
    if not p:
        return ok({"ok": True, "exists": False, "complete": False})
    complete = all([
        p.height_cm, p.weight_kg, p.age, p.sex,
        p.activity_level, p.goal, p.target_kcal,
    ])
    return ok({
        "ok": True, "exists": True, "complete": bool(complete),
        "height_cm": p.height_cm, "weight_kg": p.weight_kg, "age": p.age,
        "sex": p.sex or "m", "activity_level": p.activity_level or "moderate",
        "goal": p.goal or "maintain", "training_days_interval": p.training_days_interval,
        "body_fat_pct": calc.latest_body_fat(p),
        "bmr": p.bmr, "daily_baseline_kcal": p.daily_baseline_kcal,
        "target_kcal": p.target_kcal, "target_protein_g": p.target_protein_g,
        "target_fat_g": p.target_fat_g, "target_carbs_g": p.target_carbs_g,
        "notifications_enabled": p.notifications_enabled, "theme": p.theme or "light",
        "nutrition_enabled": p.nutrition_enabled, "workout_enabled": p.workout_enabled,
        "include_activity_kcal": p.include_activity_kcal,
        "calorie_formula": p.calorie_formula or "mifflin",
    })


def profile_save(request):
    """Сохранить параметры тела. КБЖУ обычно через пересчёт, но можно задать вручную
    (режим «Считать автоматически» выкл) — тогда передаются target_*. % жира пишем
    отдельным замером в BodyParams (для будущего графика динамики)."""
    p = request.payload
    prof, _ = Profile.objects.get_or_create(user=request.tg_user)
    prof.height_cm = _f(p.get("height_cm"))
    prof.weight_kg = _f(p.get("weight_kg"))
    prof.age = _i(p.get("age"))
    if p.get("sex"):
        prof.sex = str(p.get("sex")).strip()
    if p.get("activity_level"):
        prof.activity_level = str(p.get("activity_level")).strip()
    if p.get("goal"):
        prof.goal = str(p.get("goal")).strip()
    if p.get("training_days_interval") is not None:
        prof.training_days_interval = _i(p.get("training_days_interval"))
    # ручные цели КБЖУ (если переданы)
    if p.get("target_kcal") not in (None, ""):
        prof.target_kcal = _i(p.get("target_kcal"))
        prof.target_protein_g = _f(p.get("target_protein_g"))
        prof.target_fat_g = _f(p.get("target_fat_g"))
        prof.target_carbs_g = _f(p.get("target_carbs_g"))
    prof.save()
    # % жира → замер на сегодня
    bf = _f(p.get("body_fat_pct"))
    if bf is not None:
        bp = BodyParams.objects.filter(user=request.tg_user, date=today()).order_by("-id").first()
        if bp:
            bp.body_fat_pct = bf
            bp.weight = prof.weight_kg
            bp.save()
        else:
            BodyParams.objects.create(user=request.tg_user, date=today(),
                                      body_fat_pct=bf, weight=prof.weight_kg)
    return ok({"ok": True})


def _reset_streak_neutral(user, kind):
    """Обнулить серию/ось лисёнка домена в нейтраль (при отключении отслеживания).
    Ось лисёнка → 50 (нейтраль), серия → 0/active. Идемпотентно.

    `history_from = сегодня` обрезает историю для пересчёта (streak.replay_state): иначе
    после повторного включения домена старые дни воскресли бы и вернули прежнее состояние.
    `longest` не трогаем — это рекорд за всё время."""
    s, _ = Streak.objects.get_or_create(user=user, kind=kind)
    s.level_score = 50
    s.current = 0
    s.misses_in_row = 0
    s.status = "active"
    s.last_ok_date = None
    s.last_eval_date = None
    s.history_from = today()
    s.save()


def prefs_save(request):
    """Лёгкое сохранение преференсов Mini App (тема, уведомления, отслеживание доменов,
    учёт активности в лимите, формула калорий). НЕ трогает параметры тела/КБЖУ — отдельно
    от profile-save, чтобы тоггл не затирал профиль. При ОТКЛЮЧЕНИИ домена его серия и ось
    лисёнка сбрасываются в нейтраль (см. _reset_streak_neutral)."""
    p = request.payload
    prof, _ = Profile.objects.get_or_create(user=request.tg_user)
    if p.get("notifications_enabled") is not None:
        prof.notifications_enabled = bool(p.get("notifications_enabled"))
    if p.get("theme") in ("light", "dark"):
        prof.theme = p.get("theme")
    if p.get("nutrition_enabled") is not None:
        prof.nutrition_enabled = bool(p.get("nutrition_enabled"))
        if not prof.nutrition_enabled:
            _reset_streak_neutral(request.tg_user, "nutrition")
    if p.get("workout_enabled") is not None:
        prof.workout_enabled = bool(p.get("workout_enabled"))
        if not prof.workout_enabled:
            _reset_streak_neutral(request.tg_user, "workout")
    if p.get("include_activity_kcal") is not None:
        prof.include_activity_kcal = bool(p.get("include_activity_kcal"))
    if p.get("calorie_formula") in ("mifflin", "harris"):
        prof.calorie_formula = p.get("calorie_formula")
    prof.save()
    return ok({"ok": True, "notifications_enabled": prof.notifications_enabled,
               "theme": prof.theme, "nutrition_enabled": prof.nutrition_enabled,
               "workout_enabled": prof.workout_enabled,
               "include_activity_kcal": prof.include_activity_kcal,
               "calorie_formula": prof.calorie_formula})


def profile_recalc(request):
    """Пересчитать КБЖУ из текущих параметров тела (Mifflin) и сохранить."""
    prof = getattr(request.tg_user, "profile", None)
    if not prof:
        return ok({"ok": False, "error": "no_profile"}, status=400)
    upd = calc.recalc_targets(prof)
    for k, v in upd.items():
        setattr(prof, k, v)
    prof.save()
    return ok({"ok": True, **upd})


# обхваты тела (см) — поля BodyParams, общие для progress/log_body
BODY_MEASURES = ("waist", "chest", "hips", "biceps", "thigh")


def progress(request):
    """Экран «Прогресс»: недельный дефицит + динамика веса/% жира/обхватов из BodyParams."""
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    profile = getattr(user, "profile", None)
    goal = ((profile.goal if profile else None) or "maintain").lower()
    since = day - timedelta(days=120)
    rows = list(BodyParams.objects
                .filter(user=user, date__gte=since, date__lte=day)
                .order_by("date", "id"))

    def series(attr):
        return [{"date": r.date.isoformat(), "value": getattr(r, attr)}
                for r in rows if getattr(r, attr) is not None]

    measurements = {k: series(k) for k in BODY_MEASURES}
    return ok({
        "ok": True, "goal": goal,
        "weekly": calc.weekly_deficit(user, day),
        "weight": series("weight"), "body_fat": series("body_fat_pct"),
        "measurements": measurements,
        "current_weight": (profile.weight_kg if profile else None),
    })


def log_body(request):
    """Быстрый замер из приложения: вес и/или % жира за сегодня (upsert BodyParams).
    Только замер для графика — план калорий меняется в Настройках (там auto/manual)."""
    user = request.tg_user
    p = request.payload
    weight = _f(p.get("weight"))
    bf = _f(p.get("body_fat_pct"))
    meas = {k: _f(p.get(k)) for k in BODY_MEASURES}
    if weight is None and bf is None and all(v is None for v in meas.values()):
        return ok({"ok": False, "error": "empty"})
    day = today()
    bp = BodyParams.objects.filter(user=user, date=day).order_by("-id").first() \
        or BodyParams(user=user, date=day)
    if weight is not None:
        bp.weight = weight
    if bf is not None:
        bp.body_fat_pct = bf
    for k, v in meas.items():
        if v is not None:
            setattr(bp, k, v)
    bp.save()
    return ok({"ok": True})


def products(request):
    """Справочник продуктов (что бот «знает»). Просмотр."""
    items = []
    for p in Product.objects.all().order_by("name"):
        items.append({
            "id": p.id, "name": p.name, "aliases": p.aliases or "",
            "kcal_per_100g": p.kcal_per_100g, "protein_per_100g": p.protein_per_100g,
            "fat_per_100g": p.fat_per_100g, "carbs_per_100g": p.carbs_per_100g,
            "default_serving_g": p.default_serving_g, "barcode": p.barcode or "",
        })
    return ok({"ok": True, "items": items})


def save_product(request):
    """Сохранить/обновить продукт в справочнике (upsert по имени через синтетический barcode)."""
    p = request.payload
    name = (p.get("name") or "").strip()
    if not name:
        return ok({"ok": False, "error": "no_name"}, status=400)
    barcode = (p.get("barcode") or "").strip()
    if not barcode:
        barcode = ("man-" + hashlib.md5(name.lower().encode()).hexdigest())[:32]
    Product.objects.update_or_create(
        barcode=barcode,
        defaults={
            "name": name,
            "aliases": p.get("aliases", "") or "",
            "kcal_per_100g": _f(p.get("kcal_per_100g")),
            "protein_per_100g": _f(p.get("protein_per_100g")),
            "fat_per_100g": _f(p.get("fat_per_100g")),
            "carbs_per_100g": _f(p.get("carbs_per_100g")),
            "default_serving_g": _i(p.get("default_serving_g")),
            "notes": p.get("notes", "") or "из приложения",
        },
    )
    return ok({"ok": True, "message": "добавлено в продукты"})


# ---------- поиск продуктов в Open Food Facts (прокси) ----------
# Фронт раньше ходил в OFF напрямую, но из браузера это бьётся о CORS и частые
# 503 у cgi/search.pl. Делаем серверный прокси: ходим в OFF отсюда (CORS не нужен,
# можно слать User-Agent → меньше троттлинга) и отдаём фронту готовый JSON в той же
# форме, что и /products (name + *_per_100g + default_serving_g).
_OFF_UA = "RyzhFitness/1.0 (Telegram Mini App; +https://n8n-fitness.ru)"


def _off_get(url, timeout=8):
    req = Request(url, headers={"User-Agent": _OFF_UA, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _off_norm(name, brands, code, n, serving):
    """OFF-запись → продукт фронта (на 100г). None, если нельзя залогировать."""
    n = n or {}
    kcal = _f(n.get("energy-kcal_100g"))
    name = name.strip() if isinstance(name, str) else ""
    if kcal is None or not name:
        return None
    if isinstance(brands, list):
        brand = (brands[0] if brands else "") or ""
    else:
        brand = str(brands or "").split(",")[0]
    return {
        "name": name,
        "brand": str(brand).strip(),
        "barcode": code or "",
        "kcal_per_100g": calc.r1(kcal),
        "protein_per_100g": calc.r1(_f(n.get("proteins_100g"))),
        "fat_per_100g": calc.r1(_f(n.get("fat_100g"))),
        "carbs_per_100g": calc.r1(_f(n.get("carbohydrates_100g"))),
        "default_serving_g": _i(serving) or 100,
    }


def product_search(request):
    q = (request.payload.get("q") or "").strip()
    if len(q) < 2:
        return ok({"ok": True, "items": []})
    fields = "code,product_name,brands,nutriments,serving_quantity"
    items = []

    # 1) быстрый индекс Search-a-licious (server-side — без проблемы CORS).
    try:
        data = _off_get(
            "https://search.openfoodfacts.org/search?q=" + quote(q)
            + "&page_size=24&fields=" + fields
        )
        for h in (data.get("hits") or []):
            it = _off_norm(h.get("product_name"), h.get("brands"), h.get("code"),
                           h.get("nutriments"), h.get("serving_quantity"))
            if it:
                items.append(it)
    except Exception:
        items = []

    # 2) фолбэк на классический cgi-поиск, если индекс молчит/пуст.
    if not items:
        try:
            data = _off_get(
                "https://world.openfoodfacts.org/cgi/search.pl?search_terms=" + quote(q)
                + "&search_simple=1&action=process&json=1&page_size=24&fields=" + fields,
                timeout=12,
            )
            for p in (data.get("products") or []):
                it = _off_norm(p.get("product_name"), p.get("brands"), p.get("code"),
                               p.get("nutriments"), p.get("serving_quantity"))
                if it:
                    items.append(it)
        except Exception:
            pass

    return ok({"ok": True, "items": items[:24]})


def exercise_save(request):
    """Создать/обновить упражнение в плане (WorkoutCatalog). id → апдейт, иначе создание."""
    user = request.tg_user
    p = request.payload
    name = (p.get("exercise") or "").strip()
    block = _i(p.get("block_num"))
    if not name or not block:
        return ok({"ok": False, "error": "missing"}, status=400)
    group = (p.get("group") or "").strip()
    # MET и длительность: если юзер не задал — прикидываем по категории (иначе расход 0)
    met = _f(p.get("met"))
    dmin = _i(p.get("default_min"))
    if met is None or dmin is None:
        est_met, est_min = calc.estimate_met(group, name)
        met = est_met if met is None else met
        dmin = est_min if dmin is None else dmin
    fields = {
        "block_num": block,
        "group": group,
        "exercise": name,
        "sets": str(p.get("sets") or "").strip(),
        "reps": str(p.get("reps") or "").strip(),
        "weight": str(p.get("weight") or "").strip(),
        "note": (p.get("note") or "").strip(),
        "met": met,
        "default_min": dmin,
    }
    # ручной расход за упражнение: ключ передан → пишем (число или null=сброс к авто);
    # ключа нет → поле не трогаем (обратная совместимость со старым фронтом).
    if "kcal" in p:
        fields["kcal_override"] = _i(p.get("kcal"))
    ex_id = _i(p.get("id"))
    if ex_id:
        WorkoutCatalog.objects.filter(user=user, id=ex_id).update(**fields)
    else:
        WorkoutCatalog.objects.create(user=user, **fields)
    return ok({"ok": True})


def exercise_delete(request):
    user = request.tg_user
    eid = _i(request.payload.get("id"))
    deleted, _ = WorkoutCatalog.objects.filter(user=user, id=eid).delete()
    return ok({"ok": bool(deleted)})


def block_save(request):
    """Создать/переименовать блок плана (WorkoutBlock, upsert по user+block_num).
    Без block_num — создаётся следующий по номеру. active — вкл/выкл блока."""
    user = request.tg_user
    p = request.payload
    bn = _i(p.get("block_num"))
    if not bn:
        existing = list(WorkoutBlock.objects.filter(user=user).values_list("block_num", flat=True))
        bn = (max(existing) + 1) if existing else 1
    defaults = {"label": (p.get("label") or f"№{bn}").strip()}
    if p.get("active") is not None:
        defaults["active"] = bool(p.get("active"))
    WorkoutBlock.objects.update_or_create(user=user, block_num=bn, defaults=defaults)
    return ok({"ok": True, "block_num": bn})


def block_delete(request):
    """Удалить блок и все его упражнения."""
    user = request.tg_user
    bn = _i(request.payload.get("block_num"))
    if not bn:
        return ok({"ok": False, "error": "no_block"}, status=400)
    WorkoutCatalog.objects.filter(user=user, block_num=bn).delete()
    WorkoutBlock.objects.filter(user=user, block_num=bn).delete()
    return ok({"ok": True})


@transaction.atomic
def plan_apply(request):
    """Замена плана тренировок ЦЕЛИКОМ (коуч-бот, по подтверждению пользователя).
    Server-server через /api/bot/* (секрет + telegram_id в middleware). Транзакционно:
    сносим блоки+упражнения юзера и пересоздаём из присланного плана. Историю
    (workout_log/workout_done) НЕ трогаем. MET/мин дозаполняем calc.estimate_met."""
    user = request.tg_user
    plan = request.payload.get("plan") or {}
    blocks = plan.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return ok({"ok": False, "error": "empty_plan"}, status=400)

    WorkoutCatalog.objects.filter(user=user).delete()
    WorkoutBlock.objects.filter(user=user).delete()

    nb = ne = 0
    for i, b in enumerate(blocks, start=1):
        bn = _i(b.get("block_num")) or i
        label = (str(b.get("label") or "").strip() or f"№{bn}")[:64]
        WorkoutBlock.objects.update_or_create(
            user=user, block_num=bn, defaults={"label": label, "active": True})
        nb += 1
        for ex in (b.get("exercises") or []):
            name = (ex.get("exercise") or ex.get("name") or "").strip()
            if not name:
                continue
            group = (ex.get("group") or ex.get("section") or "").strip()
            met = _f(ex.get("met"))
            dmin = _i(ex.get("default_min"))
            if met is None or dmin is None:
                est_met, est_min = calc.estimate_met(group, name)
                met = met if met is not None else est_met
                dmin = dmin if dmin is not None else est_min
            WorkoutCatalog.objects.create(
                user=user, block_num=bn, group=group[:64], exercise=name[:200],
                sets=str(ex.get("sets") or "").strip()[:16],
                reps=str(ex.get("reps") or "").strip()[:16],
                weight=str(ex.get("weight") or "").strip()[:32],
                note=str(ex.get("note") or "").strip()[:200],
                met=met, default_min=dmin,
            )
            ne += 1
    return ok({"ok": True, "blocks": nb, "exercises": ne,
               "summary": f"План обновлён: {nb} блок(ов), {ne} упражнений."})


def log_walking(request):
    """Дневная ходьба из приложения: км + темп → нет-MET расход. Upsert по (user, date).
    Общий потолок дневной цели (1.4×) в compute_dashboard не даёт лимиту раздуться."""
    _catch_up(request)
    user = request.tg_user
    p = request.payload
    day = parse_date(p.get("date")) or today()
    km = _f(p.get("km")) or 0
    pace = (p.get("pace") or "brisk").strip()
    if km <= 0:
        # км=0 → отмена ходьбы за день
        WalkingLog.objects.filter(user=user, date=day, source="app").delete()
        return ok({"ok": True, "kcal_burned": 0, "km": 0})
    profile = getattr(user, "profile", None)
    weight = (profile.weight_kg if profile else None) or 76
    kcal = calc.walk_kcal(weight, km, pace)
    speed = calc.WALK_PACE.get(pace, calc.WALK_PACE["brisk"])[0]
    minutes = round(km / speed * 60) if speed else None
    WalkingLog.objects.update_or_create(
        user=user, date=day, source="app",
        defaults={"activity": "ходьба", "distance_km": km, "speed_kmh": speed,
                  "duration_min": minutes, "kcal_burned": kcal,
                  "time": timezone.localtime().strftime("%H:%M")},
    )
    return ok({"ok": True, "kcal_burned": kcal, "km": km,
               "budget": calc.budget_breakdown(user, day)})


def walking(request):
    """Ходьба за день для UI: запись приложения + общий итог дня."""
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    row = WalkingLog.objects.filter(user=user, date=day, source="app").order_by("-id").first()
    # «Всего ходьбы» — без спорта (source=app_sport); спорт показываем на своём экране.
    total = sum((w.kcal_burned or 0)
                for w in WalkingLog.objects.filter(user=user, date=day).exclude(source="app_sport"))
    return ok({
        "ok": True, "date": day.isoformat(),
        "km": (row.distance_km if row else 0) or 0,
        "pace": calc.pace_from_speed(row.speed_kmh) if row else "brisk",
        "kcal_burned": (row.kcal_burned if row else 0) or 0,
        "day_total_kcal": round(total),
        "budget": calc.budget_breakdown(user, day),
    })


def log_sport(request):
    """Активность вне зала (футбол/баскет/танцы…): вид + минуты → нет-MET расход.
    Пишем в walking_log с source=app_sport — отдельно от апсерта ходьбы (source=app),
    можно несколько записей за день. Ккал считаем сами, либо берём ручной override."""
    _catch_up(request)
    user = request.tg_user
    p = request.payload
    day = parse_date(p.get("date")) or today()
    activity = (p.get("activity") or "").strip()
    minutes = _i(p.get("minutes")) or 0
    info = calc.SPORT_MET_MAP.get(activity)
    label = info[0] if info else (activity or "Активность")
    profile = getattr(user, "profile", None)
    weight = (profile.weight_kg if profile else None) or 76
    manual = _i(p.get("kcal")) if p.get("kcal") not in (None, "") else None
    kcal = manual if manual is not None else calc.sport_kcal(weight, activity, minutes)
    if (kcal or 0) <= 0:
        return ok({"ok": False, "error": "no_kcal"})
    WalkingLog.objects.create(
        user=user, date=day, source="app_sport",
        activity=label, duration_min=(minutes or None), kcal_burned=kcal,
        time=timezone.localtime().strftime("%H:%M"),
    )
    return ok({"ok": True, "kcal_burned": kcal,
               "budget": calc.budget_breakdown(user, day)})


def sport(request):
    """Активность вне зала за день + справочник видов (с MET) и вес — для UI-превью."""
    user = request.tg_user
    day = parse_date(request.payload.get("date")) or today()
    profile = getattr(user, "profile", None)
    weight = (profile.weight_kg if profile else None) or 76
    rows = WalkingLog.objects.filter(user=user, date=day, source="app_sport").order_by("id")
    items = [{"id": r.id, "activity": r.activity, "minutes": r.duration_min or 0,
              "kcal": r.kcal_burned or 0} for r in rows]
    total = sum((r.kcal_burned or 0) for r in rows)
    return ok({
        "ok": True, "date": day.isoformat(), "weight_kg": weight,
        "activities": [{"key": k, "label": lbl, "met": met} for k, lbl, met in calc.SPORT_MET],
        "items": items, "sum_kcal": round(total),
        "budget": calc.budget_breakdown(user, day),
    })


def sport_delete(request):
    """Удалить запись активности вне зала по id (только свои, source=app_sport)."""
    user = request.tg_user
    rid = _i(request.payload.get("id"))
    WalkingLog.objects.filter(user=user, id=rid, source="app_sport").delete()
    day = parse_date(request.payload.get("date")) or today()
    return ok({"ok": True, "budget": calc.budget_breakdown(user, day)})


def log_water(request):
    """Счётчик воды за сегодня: прибавить/убавить delta мл (upsert по дню, клампим ≥0)."""
    user = request.tg_user
    delta = _i(request.payload.get("delta")) or 0
    day = today()
    row, _ = WaterLog.objects.get_or_create(user=user, date=day, defaults={"ml": 0})
    row.ml = max(0, (row.ml or 0) + delta)
    row.save()
    profile = getattr(user, "profile", None)
    return ok({"ok": True, "ml": row.ml, "target_ml": calc.water_target(profile)})


def scan_barcode(request):
    """Логирование по штрихкоду из сканера: action=log_food | add_product."""
    user = request.tg_user
    p = request.payload
    action = p.get("action")
    if action == "log_food":
        now = timezone.localtime()
        FoodLog.objects.create(
            user=user, date=today(), time=now.strftime("%H:%M"),
            description=p.get("description", "") or "",
            kcal=round(float(p.get("kcal") or 0)),
            protein=float(p.get("protein") or 0),
            fat=float(p.get("fat") or 0),
            carbs=float(p.get("carbs") or 0),
            meal_type=meal_type_for_hour(now.hour),
            grams=_f(p.get("grams")),  # граммовка из сканера — запись весовая, правится пересчётом
        )
        return ok({"ok": True, "message": "записал"})
    if action == "add_product":
        with transaction.atomic():
            Product.objects.update_or_create(
                barcode=str(p.get("barcode") or "").strip(),
                defaults={
                    "name": p.get("name", "") or "",
                    "aliases": p.get("aliases", "") or "",
                    "kcal_per_100g": p.get("kcal_per_100g"),
                    "protein_per_100g": p.get("protein_per_100g"),
                    "fat_per_100g": p.get("fat_per_100g"),
                    "carbs_per_100g": p.get("carbs_per_100g"),
                    "default_serving_g": p.get("default_serving_g"),
                    "notes": p.get("notes", "") or "",
                },
            )
        return ok({"ok": True, "message": "продукт сохранён"})
    return ok({"ok": False, "error": "unknown_action"}, status=400)
