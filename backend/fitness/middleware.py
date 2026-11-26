"""
Единая middleware для /api/:
  1. CORS (фронт на github.io — другой origin; POST text/plain → без preflight,
     но ответу нужен Access-Control-Allow-Origin).
  2. Авторизация по Telegram initData (один раз — вместо 7 копий в n8n).
Кладёт в request: .tg_user (TgUser) и .payload (распарсенное тело).
Health-check (/api/health) пропускается без авторизации.
"""
import json

from django.conf import settings
from django.http import JsonResponse

from .auth import AuthError, ensure_user, verify_init_data
from .models import TgUser

# /api/kaspi/app — HTML-страница Mini App kaspi-pay (данных в ней нет, они идут через summary).
OPEN_PATHS = {"/api/health", "/api/kaspi/app"}


class ApiMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith("/api/"):
            return self.get_response(request)

        # /api/ авторизуется само (Telegram initData / cron-secret), запросы идут
        # кросс-доменно с text/plain без CSRF-токена → стандартный CSRF тут не нужен.
        # Флаг гасит CsrfViewMiddleware именно для /api/ (в админке CSRF работает).
        request._dont_enforce_csrf_checks = True

        # CORS preflight (на случай если клиент пришлёт OPTIONS).
        if request.method == "OPTIONS":
            return self._cors(JsonResponse({"ok": True}))

        if request.path in OPEN_PATHS:
            return self._cors(self.get_response(request))

        try:
            body = json.loads(request.body or b"{}")
        except (ValueError, TypeError):
            return self._cors(JsonResponse({"ok": False, "error": "bad_json"}, status=400))

        # cron-эндпоинты: без initData, авторизация по секрет-токену (дёргает n8n-крон).
        # Серверный вызов — без tg_user; вьюха сама пробегает всех approved-юзеров.
        if request.path.startswith("/api/cron/"):
            secret = request.headers.get("X-Cron-Secret", "")
            if not settings.CRON_SECRET or secret != settings.CRON_SECRET:
                return self._cors(JsonResponse({"ok": False, "error": "cron_auth"}, status=403))
            request.payload = body
            request.tg_user = None
            return self._cors(self.get_response(request))

        # reels-конвейер и разведка канала Рыжа (n8n) — сервер-сервер. Без initData,
        # авторизация тем же секретом X-Cron-Secret. БД юзеров не касается → tg_user не нужен.
        if request.path.startswith(("/api/reels/", "/api/content/")):
            secret = request.headers.get("X-Cron-Secret", "")
            if not settings.CRON_SECRET or secret != settings.CRON_SECRET:
                return self._cors(JsonResponse({"ok": False, "error": "reels_auth"}, status=403))
            request.payload = body
            request.tg_user = None
            return self._cors(self.get_response(request))

        # бот (n8n) — сервер-сервер: правки от LLM-коуча (например, замена плана). Без initData,
        # авторизация секретом X-Cron-Secret; пользователя резолвим из тела по telegram_id.
        if request.path.startswith("/api/bot/"):
            secret = request.headers.get("X-Cron-Secret", "")
            if not settings.CRON_SECRET or secret != settings.CRON_SECRET:
                return self._cors(JsonResponse({"ok": False, "error": "bot_auth"}, status=403))
            tid = body.get("telegram_id")
            user = TgUser.objects.filter(telegram_id=tid).first() if tid else None
            if not user:
                return self._cors(JsonResponse({"ok": False, "error": "no_user"}, status=404))
            request.payload = body
            request.tg_user = user
            return self._cors(self.get_response(request))

        # колбэк платёжного провайдера: сервер-сервер, без initData. Авторизация —
        # общим секретом (TODO: заменить на проверку подписи Platega, см. platega.py).
        if request.path.startswith("/api/payments/"):
            secret = request.headers.get("X-Platega-Secret", "")
            if not settings.PLATEGA_CALLBACK_SECRET or secret != settings.PLATEGA_CALLBACK_SECRET:
                return self._cors(JsonResponse({"ok": False, "error": "pay_auth"}, status=403))
            request.payload = body
            request.tg_user = None
            return self._cors(self.get_response(request))

        # kaspi-pay для MCP Claude: n8n (Kaspi_Statement_Bot) → недельный бюджет. Сервер-сервер, X-Cron-Secret.
        # Префикс /api/kaspi-bot/ НЕ попадает в ветку /api/kaspi/ ниже (там initData).
        if request.path.startswith("/api/kaspi-bot/"):
            secret = request.headers.get("X-Cron-Secret", "")
            if not settings.CRON_SECRET or secret != settings.CRON_SECRET:
                return self._cors(JsonResponse({"ok": False, "error": "kaspi_bot_auth"}, status=403))
            request.payload = body
            request.tg_user = None
            request.kaspi_user = None
            return self._cors(self.get_response(request))

        # kaspi-pay: Mini App другого бота (Kaspi-бот) → initData подписан ЕГО токеном.
        # Пускаем только KASPI_ALLOWED_IDS (траты общие); TgUser не создаём — это не фитнес-юзеры.
        if request.path.startswith("/api/kaspi/"):
            try:
                tg = verify_init_data(body.get("initData", ""), settings.KASPI_BOT_TOKEN)
            except AuthError as e:
                return self._cors(JsonResponse({"ok": False, "error": "auth: " + str(e)}, status=401))
            if str(tg["id"]) not in settings.KASPI_ALLOWED_IDS:
                return self._cors(JsonResponse({"ok": False, "error": "forbidden"}, status=403))
            request.payload = body
            request.tg_user = None
            request.kaspi_user = tg
            return self._cors(self.get_response(request))

        try:
            tg = verify_init_data(body.get("initData", ""), settings.TELEGRAM_BOT_TOKEN)
        except AuthError as e:
            return self._cors(JsonResponse({"ok": False, "error": "auth: " + str(e)}, status=401))

        request.tg_user = ensure_user(tg)
        # гейт регистрации: незарегистрированный (approved=False) — доступа нет
        if not request.tg_user.approved:
            return self._cors(JsonResponse({"ok": False, "error": "not_registered"}, status=403))
        request.payload = body
        return self._cors(self.get_response(request))

    @staticmethod
    def _cors(resp):
        resp["Access-Control-Allow-Origin"] = "*"
        resp["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp["Access-Control-Allow-Headers"] = "Content-Type"
        return resp
