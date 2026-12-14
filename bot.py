import argparse
import asyncio
import base64
import getpass
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from importlib.util import find_spec
from dataclasses import replace
from html import escape, unescape
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from chart import render_price_chart
from chrome_bridge import ChromePriceBridge
from sources import (
    EXAMPLE_LINKS, MARKET_NAMES, Marketplaces, Product, ServerPriceSource, SourceError, Wbcon,
    product_from_url, products_in_message, rubles_to_cents, setup_wb_browser,
)
from tracker import (
    CHECK_INTERVAL, DISPLAY_KINDS, FREE_SLOTS, GRAPH_DAYS, MAX_PRODUCTS, MOSCOW, RENEW_WINDOW, TRACKING_DAYS,
    TRACKING_PERIOD, Tracker,
    money, moment, price_kinds, price_label, product_title,
)


LOGGER = logging.getLogger("price-watch")
PAGE_SIZE = 30
DETAILED_LIST_LIMIT = 7
MANUAL_COOLDOWN = 60
MARKET_ICONS = {"ozon": "🔵", "wb": "🟣", "yandex": "🟡", "dns": "🟤"}
DATA_DIR = Path(os.environ.get("PRICE_BOT_DATA", Path(__file__).resolve().parent / "data"))
TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]{20,}")
# Token of the owner's bot, so start.cmd never asks for it. Keep this file out of public repositories.
# TELEGRAM_BOT_TOKEN in the environment still takes precedence.
BUILTIN_TELEGRAM_TOKEN = "5073344649:AAFDakfxXoviYUYfnK88zwiWcJdvJuenem8"
# Typical duration of one price check, in seconds, until the bot has measured its own.
CHECK_ESTIMATES = {"wb": 12, "dns": 12, "ozon": 25, "yandex": 20}
COUNTDOWN_LIMIT = 180
STORES = "Ozon, Wildberries, Яндекс Маркета или DNS"
PRICE_ICONS = {"regular": "💵", "wallet": "💳", "reported": "🏷"}
GOAL_DISCOUNTS = (5, 10, 15, 20)
FEEDBACK_LIMIT = 5  # messages per user per hour
FEEDBACK_LENGTH = 3000
FEEDBACK_PAGE = 5
USERS_PAGE = 15
BACKUP_KEEP = 14
BACKUP_INTERVAL = 24 * 60 * 60
OPERATOR = os.environ.get("PRICE_BOT_OPERATOR", "").strip() or "Администратор этого Telegram-бота"
CONSENT_TEXT = (
    "👋 <b>Добро пожаловать!</b>\n\n"
    "Я слежу за ценами на Ozon, Wildberries, Яндекс Маркете и DNS и пишу, когда они меняются.\n\n"
    "Чтобы я мог работать, мне нужно хранить ваш Telegram ID, имя и @username, ссылки на товары, "
    "их цены и ваши настройки. Данные нужны только для работы бота и не передаются третьим лицам. "
    "Удалить их можно в любой момент командой /deletedata.\n\n"
    "Отметьте согласие, чтобы продолжить."
)
PRIVACY_TEXT = (
    "📄 <b>Политика конфиденциальности</b>\n\n"
    f"<b>Оператор данных</b>\n{escape(OPERATOR)}. Связаться — кнопка «💬 Обратная связь» или /feedback.\n\n"
    "<b>Какие данные обрабатываются</b>\n"
    "• Telegram ID, имя и @username из вашего профиля Telegram\n"
    "• ссылки на товары, целевые цены и настройки уведомлений\n"
    "• история цен по вашим товарам\n"
    "• сообщения, которые вы отправили через обратную связь\n"
    "• время согласия и последнего обращения к боту\n\n"
    "<b>Зачем</b>\n"
    "Проверять цены, присылать уведомления и напоминания о продлении, отвечать на обращения, "
    "считать общую статистику без привязки к конкретным людям.\n\n"
    "<b>Хранение и передача</b>\n"
    "Данные хранятся в базе бота у оператора и третьим лицам не передаются. "
    "Сообщения доставляются через Telegram. Для проверки цены бот открывает страницу товара в магазине, "
    "не передавая магазину ваши данные.\n\n"
    "<b>Срок и удаление</b>\n"
    "Данные хранятся, пока вы пользуетесь ботом. Команда /deletedata сразу удаляет все ваши товары, "
    "историю цен, обращения и сведения о вас. Это и есть отзыв согласия.\n\n"
    "<i>Бот не связан с Ozon, Wildberries, Яндекс Маркетом и DNS.</i>"
)
FEEDBACK_PROMPT = (
    "💬 <b>Обратная связь</b>\n\n"
    "Напишите одним сообщением, что понравилось, что сломалось или какой магазин добавить. "
    "Сообщение получит администратор бота, ответ придёт сюда же."
)
HELP = (
    "❓ <b>Как это работает</b>\n\n"
    "<b>1. Добавьте товар</b>\n"
    f"Пришлите ссылку на карточку {STORES}. Можно несколько ссылок в одном сообщении, "
    "короткие ссылки Ozon тоже подходят.\n\n"
    f"Бесплатно можно следить за {FREE_SLOTS} товарами. Каждый товар отслеживается {TRACKING_DAYS} дней: "
    "за 3 дня до конца бот спросит, продлить ли его.\n\n"
    "<b>2. Бот следит за ценой</b>\n"
    f"Первая проверка сразу, дальше каждые {CHECK_INTERVAL // 3600} часа, пока бот запущен.\n\n"
    "<b>3. Уведомления</b>\n"
    "🔔 Когда цена изменится, пришлю старую и новую. Уведомления выключаются в карточке товара.\n\n"
    "<b>Сигнал «Можно покупать»</b>\n"
    "✅ Появится, когда цена достигнет вашей цели или станет минимум на 10% ниже медианы за 30 дней. "
    "Для сравнения с медианой нужно 6 проверок за сутки и больше.\n\n"
    "<b>Две цены</b>\n"
    "💵 Обычная и 💳 с картой, кошельком или Яндекс Пэй: у каждой своя история. У DNS цена одна. "
    "Целевая цена действует для обеих.\n\n"
    "<b>График</b>\n"
    f"📈 Динамика за {GRAPH_DAYS} дней и отдельно архив старых замеров.\n\n"
    "<i>Цены зависят от региона, по умолчанию Москва.</i>\n\n"
    "📄 Политика конфиденциальности — /privacy · удалить свои данные — /deletedata\n"
    "<i>Бот не связан с Ozon, Wildberries, Яндекс Маркетом и DNS.</i>"
)
ADD_PROMPT = (
    "➕ <b>Добавление товара</b>\n\n"
    "Пришлите ссылку на карточку товара. Можно несколько ссылок в одном сообщении.\n\n"
    "Подходят ссылки:\n"
    "🔵 <code>ozon.ru/product/…</code> или <code>ozon.ru/t/…</code>\n"
    "🟣 <code>wildberries.ru/catalog/…/detail.aspx</code>\n"
    "🟡 <code>market.yandex.ru/card/…</code>\n"
    "🟤 <code>dns-shop.ru/product/…</code>"
)

def now():
    return int(time.time())


def button(label, action):
    return {"text": label, "callback_data": action}


def clock(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    return f"{minutes}:{seconds:02d}"


def link_button(url, label="🛒 Открыть в магазине ↗"):
    return {"text": label, "url": url}


def telegram_length(html):
    plain = unescape(re.sub(r"<[^>]+>", "", html))
    return len(plain.encode("utf-16-le")) // 2


def short_text(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def plural(number, forms):
    if number % 10 == 1 and number % 100 != 11:
        return forms[0]
    return forms[1] if 2 <= number % 10 <= 4 and not 12 <= number % 100 <= 14 else forms[2]


def when(timestamp):
    moment_ = datetime.fromtimestamp(timestamp, MOSCOW)
    today = datetime.fromtimestamp(now(), MOSCOW).date()
    day = {today: "сегодня", today - timedelta(days=1): "вчера", today + timedelta(days=1): "завтра"}.get(
        moment_.date(), moment_.strftime("%d.%m"))
    return f"{day} в {moment_:%H:%M}"


def progress_bar(share, cells=10):
    share = max(0.0, min(1.0, share))
    filled = round(share * cells)
    return f"{'▰' * filled}{'▱' * (cells - filled)} {round(share * 100)}%"


def notification_text(message):
    title, *details = message.splitlines()
    down = any(line.startswith("📉") for line in details)
    up = any(line.startswith("📈") for line in details)
    buy = any(line.startswith("✅") for line in details)
    if down or up:
        heading = "🔔 <b>Цена изменилась</b>" if down and up else "📉 <b>Цена снизилась</b>" if down else "📈 <b>Цена выросла</b>"
    else:
        heading = "✅ <b>Можно покупать</b>" if buy else "🔔 <b>Новости о цене</b>"
    lines = [heading, f"📦 <b>{escape(title)}</b>", ""]
    index = 0
    while index < len(details):
        line = details[index]
        following = details[index + 1] if index + 1 < len(details) else ""
        change = re.fullmatch(r"(.+?) → (.+?) \(([-+][0-9,]+%)\)", following)
        if line.startswith(("📉", "📈")) and change:
            label = line.split(" · ", 1)[-1]
            old, new, percent = change.groups()
            lines.append(f"{line[0]} {escape(label)}: <s>{escape(old)}</s> → <b>{escape(new)}</b> "
                         f"({percent.replace('-', '−')})")
            index += 2
            continue
        if line.startswith("✅") and " · " in following:
            label = line.split(" · ", 1)[-1]
            price, note = following.split(" · ", 1)
            lines.extend([f"✅ <b>Можно покупать</b> · {escape(label)}: <b>{escape(price)}</b>", f"<i>{escape(note)}</i>"])
            index += 2
            continue
        if line.startswith("Проверено"):
            lines.append(f"🕒 {escape(line)}")
        elif line or (lines and lines[-1]):
            lines.append(escape(line))
        index += 1
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def price_extrema_lines(samples, *, year=False):
    lowest = min(samples, key=lambda point: point["cents"])
    highest = max(samples, key=lambda point: point["cents"])
    return [f"⬇️ Мин. <b>{money(lowest['cents'])}</b> · {moment(lowest['stamp'], year=year)}",
            f"⬆️ Макс. <b>{money(highest['cents'])}</b> · {moment(highest['stamp'], year=year)}"]


def product_heading(title, icon="📦"):
    return f"{icon} <b>{escape(title)}</b>"


def photo_caption(lines, title):
    def fits(text):
        plain = unescape(re.sub(r"</?(?:b|i|u|code)>", "", text))
        return len(plain.encode("utf-16-le")) <= 2048

    caption = "\n".join(lines)
    if fits(caption):
        return caption
    short_title = title[:120].rstrip() + "…" if len(title) > 120 else title
    reduced = [product_heading(short_title)]
    for line in lines[1:]:
        if not line or line.startswith(("<i>", "ℹ️ WBCON")):
            continue
        reduced.append(line.split(" · ", 1)[0] if line.startswith("✅") else line)
    caption = "\n".join(reduced)
    return caption if fits(caption) else None


HOME_ROW = [button("🏠 Меню", "home")]


class TelegramError(Exception):
    def __init__(self, message, code=None, retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class Telegram:
    host = "api.telegram.org"

    def __init__(self, token):
        self.path = f"/bot{token}/"
        # Each worker thread keeps its own HTTPS connection open: a fresh connection through a proxy costs about a
        # second, which made frequent edits such as the countdown fall behind.
        self.local = threading.local()

    async def call(self, method, **payload):
        return await asyncio.to_thread(self.request, method, payload)

    def request(self, method, payload):
        photo = payload.get("photo")
        if isinstance(photo, bytes):
            payload = {key: value for key, value in payload.items() if key != "photo"}
            boundary = secrets.token_hex(18)
            parts = []
            for key, value in payload.items():
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode(),
                              text.encode(), b"\r\n"])
            filename, mime = ("product.jpg", "image/jpeg") if photo.startswith(b"\xff\xd8") else ("history.png", "image/png")
            parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{filename}"\r\n'
                          f'Content-Type: {mime}\r\n\r\n'.encode(), photo, f"\r\n--{boundary}--\r\n".encode()])
            data = b"".join(parts)
            content_type = f"multipart/form-data; boundary={boundary}"
        else:
            data, content_type = json.dumps(payload).encode(), "application/json"
        status, body = self.send(method, data, content_type, timeout=38)
        try:
            result = json.loads(body)
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        if status >= 300:
            parameters = result.get("parameters") if isinstance(result.get("parameters"), dict) else {}
            raise TelegramError(result.get("description", f"HTTP {status}"), status, parameters.get("retry_after", 0))
        if result.get("ok") is not True:
            raise TelegramError("Telegram отклонил запрос", result.get("error_code"))
        return result["result"]

    def connect(self, timeout):
        proxy = None if proxy_bypass(self.host) else getproxies().get("https")
        if not proxy:
            return http.client.HTTPSConnection(self.host, timeout=timeout)
        address = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        if address.scheme != "http" or not address.hostname:
            raise TelegramError("Поддерживается только HTTP-прокси для Telegram")
        connection = http.client.HTTPSConnection(address.hostname, address.port or 8080, timeout=timeout)
        headers = {}
        if address.username is not None:
            credentials = f"{unquote(address.username)}:{unquote(address.password or '')}".encode()
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials).decode()
        connection.set_tunnel(self.host, 443, headers=headers)
        return connection

    def drop(self):
        connection = getattr(self.local, "connection", None)
        self.local.connection = None
        if connection is not None:
            connection.close()

    def send(self, method, data, content_type, *, timeout):
        headers = {"Content-Type": content_type, "Content-Length": str(len(data))}
        for attempt in range(2):
            connection = getattr(self.local, "connection", None)
            reused = connection is not None and connection.sock is not None
            try:
                if connection is None:
                    connection = self.local.connection = self.connect(timeout)
                if connection.sock is not None:
                    connection.sock.settimeout(timeout)
                else:
                    connection.timeout = timeout
                connection.request("POST", self.path + method, body=data, headers=headers)
                response = connection.getresponse()
                body = response.read(16 * 1024 * 1024)
                if response.will_close:
                    self.drop()
                return response.status, body
            except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.drop()
                if reused and attempt == 0:
                    continue  # Telegram closed the idle connection: repeat once on a new one.
                raise TelegramError("Telegram недоступен по сети") from None
            except (OSError, http.client.HTTPException):
                self.drop()
                raise TelegramError("Telegram недоступен по сети") from None
        raise TelegramError("Telegram недоступен по сети")


class Bot:
    def __init__(self, telegram, tracker, sources, *, public=False, admin_chat_id=None, backup_dir=None):
        self.telegram = telegram
        self.tracker = tracker
        self.sources = sources
        self.public = public
        self.admin_chat_id = admin_chat_id
        server_source = getattr(sources, "server_source", None)
        self.source_pause_setting = f"price_source_pause:{server_source.source_id}" if server_source else None
        self.source_paused_until = int(tracker.get_setting(self.source_pause_setting) or 0) if self.source_pause_setting else 0
        owner = tracker.get_setting("owner")
        self.owner = int(owner) if owner else None
        self.pairing = None if self.owner or public else secrets.token_urlsafe(24)
        self.target_products = {}
        self.check_lock = asyncio.Lock()
        self.wake_checks = asyncio.Event()
        self.wake_outbox = asyncio.Event()
        self.manual_jobs = {}
        self.manual_waits = {}
        self.countdowns = {}
        self.check_seconds = {}
        self.backup_dir = backup_dir
        self.feedback_waiting = set()
        self.reply_waiting = {}

    @property
    def admin(self):
        return self.admin_chat_id or self.owner

    def reset_input(self, chat):
        self.target_products.pop(chat, None)
        self.feedback_waiting.discard(chat)
        self.reply_waiting.pop(chat, None)

    def slot_limit(self, chat):
        # The personal bot and its admin are not limited; users of the public bot get FREE_SLOTS plus bought slots.
        if not self.public or chat == self.admin:
            return MAX_PRODUCTS
        return self.tracker.slot_limit(chat)

    def lifetime(self, chat):
        return None if not self.public or chat == self.admin else TRACKING_PERIOD

    @staticmethod
    def paused(item, timestamp=None):
        return item["expires_at"] is not None and item["expires_at"] <= (timestamp or now())

    @staticmethod
    def days_left(item, timestamp=None):
        return max(0, -(-(item["expires_at"] - (timestamp or now())) // 86400))

    async def expiry_notices(self):
        while True:
            try:
                await self.send_expiry_notices()
            except TelegramError as error:
                LOGGER.warning("Не удалось отправить напоминание о продлении (%s)", error.code)
                await asyncio.sleep(max(error.retry_after, 60))
            await asyncio.sleep(600)

    async def send_expiry_notices(self):
        timestamp = now()
        groups = {}
        for item in self.tracker.expiry_due(timestamp):
            groups.setdefault((item["chat_id"], item["notice"]), []).append(item)
        for (chat, notice), items in groups.items():
            names = [f"{number}. {MARKET_ICONS[item['market']]} {escape(short_text(product_title(item), 60))}"
                     for number, item in enumerate(items[:10], start=1)]
            if len(items) > 10:
                names.append(f"… и ещё {len(items) - 10}")
            count = len(items)
            if notice == 1:
                days = self.days_left(items[0], timestamp)
                lines = ["⏳ <b>Скоро закончится отслеживание</b>", "",
                         f"Через {days} {plural(days, ('день', 'дня', 'дней'))} перестану следить за "
                         + ("этим товаром:" if count == 1 else f"{count} {plural(count, ('товаром', 'товарами', 'товарами'))}:"),
                         *names, "", f"Если товар ещё нужен, продлите отслеживание на {TRACKING_DAYS} дней."]
                label, single = f"✅ Продлить на {TRACKING_DAYS} дней", "🔁"
            else:
                lines = ["⏸ <b>Отслеживание на паузе</b>", "",
                         f"Прошло {TRACKING_DAYS} дней, и вы не продлили "
                         + ("этот товар:" if count == 1 else f"{count} {plural(count, ('товар', 'товара', 'товаров'))}:"),
                         *names, "", "Цены больше не проверяются, история сохранена. "
                         "Возобновите отслеживание или удалите товар, чтобы освободить слот."]
                label, single = f"▶️ Возобновить на {TRACKING_DAYS} дней", "▶️"
            if count == 1:
                rows = [[button(label, f"renew:{items[0]['id']}")], [button("📦 К товару", f"item:{items[0]['id']}")]]
            else:
                rows = [[button(f"{label.split(' на ')[0]} все · {count}", "renewall:0")]]
                rows.extend([button(f"{single} {short_text(product_title(item), 30)}", f"renew:{item['id']}")]
                            for item in items[:6])
                rows.append([button("📦 Мои товары", "list:0")])
            try:
                await self.show(chat, "\n".join(lines), rows, formatted=True)
            except TelegramError as error:
                if error.code != 403:
                    raise
                self.tracker.mark_blocked(chat)
            self.tracker.set_expiry_notice([item["id"] for item in items], notice)

    def slots_text(self, chat, count=None):
        count = self.tracker.count(chat_id=chat) if count is None else count
        return f"{count} из {self.slot_limit(chat)}"

    async def slots_screen(self, chat, message_id=None):
        self.tracker.want_slots(chat, now())
        count = self.tracker.count(chat_id=chat)
        limit = self.slot_limit(chat)
        lines = ["💎 <b>Дополнительные слоты</b>", "",
                 f"Сейчас занято: <b>{count} из {limit}</b>",
                 f"Бесплатно доступно {FREE_SLOTS} {plural(FREE_SLOTS, ('товар', 'товара', 'товаров'))}. "
                 "Чтобы следить за большим числом товаров, слоты можно будет докупить.", "",
                 "🚧 <b>Оплата пока в разработке</b> и появится позже. Мы отметили, что вам нужно больше слотов.", "",
                 "Сейчас можно освободить место: удалите ненужный товар в карточке кнопкой 🗑. "
                 "Если слоты нужны срочно, напишите администратору."]
        rows = [[button("💬 Написать администратору", "feedback")],
                [button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]]
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    def needs_consent(self, chat):
        return self.public and chat != self.admin and not self.tracker.has_consent(chat)

    async def consent_screen(self, chat, message_id=None, *, checked=False):
        box = "☑️" if checked else "☐"
        rows = [[button(f"{box} Принимаю политику конфиденциальности", f"consent:{0 if checked else 1}")]]
        if checked:
            rows.append([button("▶️ Продолжить", "consentok")])
        rows.append([button("📄 Прочитать политику", f"privacy:{int(checked)}")])
        await self.show(chat, CONSENT_TEXT, rows, message_id, formatted=True)

    async def consent_action(self, chat, action, argument, sender, message_id):
        """Buttons that work before consent. Returns False for anything else."""
        if action == "consent":
            await self.consent_screen(chat, message_id, checked=argument == "1")
        elif action == "privacy":
            back = f"consent:{argument}" if self.needs_consent(chat) else "home"
            await self.show(chat, PRIVACY_TEXT, [[button("⬅️ Назад", back)]], message_id, formatted=True)
        elif action == "consentok":
            name = " ".join(part for part in (sender.get("first_name"), sender.get("last_name")) if part) or None
            self.tracker.give_consent(chat, now(), username=sender.get("username"), name=name)
            await self.home(chat, message_id)
        else:
            return False
        return True

    def remember_user(self, chat, sender):
        name = " ".join(part for part in (sender.get("first_name"), sender.get("last_name")) if part) or None
        self.tracker.touch_user(chat, now(), username=sender.get("username"), name=name)

    async def show(self, chat, text, rows, message_id=None, *, formatted=False):
        await self.stop_countdown(message_id)
        payload = {"chat_id": chat, "text": text, "reply_markup": {"inline_keyboard": rows},
                   "link_preview_options": {"is_disabled": True}}
        if formatted:
            payload["parse_mode"] = "HTML"
        if message_id:
            try:
                return await self.telegram.call("editMessageText", message_id=message_id, **payload)
            except TelegramError as error:
                if error.code == 400 and "message is not modified" in str(error).lower():
                    return None
                if error.code != 400:
                    raise
        return await self.telegram.call("sendMessage", **payload)

    def estimate(self, market):
        return max(3, round(self.check_seconds.get(market, CHECK_ESTIMATES.get(market, 15))))

    def start_countdown(self, chat, message_id, render, rows, seconds, done, checked=None):
        if not message_id or message_id in self.countdowns:
            return
        stop = asyncio.Event()
        task = asyncio.create_task(self.countdown(chat, message_id, render, rows, seconds, done, stop, checked))
        self.countdowns[message_id] = (stop, task)
        task.add_done_callback(lambda _: self.countdowns.pop(message_id, None))

    async def stop_countdown(self, message_id):
        entry = self.countdowns.get(message_id) if message_id else None
        if entry:
            stop, task = entry
            stop.set()
            # Wait for an edit already on its way, so it cannot overwrite the message that replaces the timer.
            await asyncio.gather(task, return_exceptions=True)

    async def countdown(self, chat, message_id, render, rows, seconds, done, stop, checked=None):
        started = time.monotonic()
        edit = None
        paused_until = 0
        try:
            while not stop.is_set() and not done():
                elapsed = int(time.monotonic() - started)
                if elapsed > seconds + COUNTDOWN_LIMIT:
                    return
                if edit is not None and edit.done():
                    error = edit.exception()
                    edit = None
                    if isinstance(error, TelegramError) and error.code == 429:
                        paused_until = time.monotonic() + min(max(error.retry_after, 1), 30)
                    elif error is not None and not (isinstance(error, TelegramError) and error.code == 400
                                                    and "message is not modified" in str(error).lower()):
                        LOGGER.warning("Таймер ожидания остановлен: Telegram отклонил правку (%s)", error)
                        return
                # A slow edit is not waited for: the next tick shows the current second once it has finished.
                if edit is None and time.monotonic() >= paused_until:
                    left = seconds - elapsed
                    if checked is not None and checked():
                        tail = f"{progress_bar(0.97)}\n📦 Цена получена, собираю карточку… {clock(elapsed)}"
                    elif left > 0:
                        tail = f"{progress_bar(min(elapsed / seconds, 0.95))}\n⏱ Осталось примерно <b>{clock(left)}</b>"
                    else:
                        tail = f"{progress_bar(0.95)}\n⏱ Почти готово… прошло {clock(elapsed)}"
                    edit = asyncio.create_task(self.telegram.call(
                        "editMessageText", chat_id=chat, message_id=message_id, text=render(tail), parse_mode="HTML",
                        reply_markup={"inline_keyboard": rows}, link_preview_options={"is_disabled": True}))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(0.05, 1 - (time.monotonic() - started) % 1))
                except TimeoutError:
                    pass
        finally:
            if edit is not None:
                # Let an edit already sent finish, so it cannot land after the message that replaces the timer.
                await asyncio.gather(edit, return_exceptions=True)

    async def show_photo(self, chat, photo, caption, rows, message_id):
        await self.stop_countdown(message_id)
        keyboard = {"inline_keyboard": rows}
        if message_id:
            media = {"type": "photo", "media": "attach://photo" if isinstance(photo, bytes) else photo,
                     "caption": caption, "parse_mode": "HTML"}
            payload = {"chat_id": chat, "message_id": message_id, "media": media, "reply_markup": keyboard}
            if isinstance(photo, bytes):
                payload["photo"] = photo
            try:
                return await self.telegram.call("editMessageMedia", **payload)
            except TelegramError as error:
                if error.code != 400:
                    raise
                if "message is not modified" in str(error).lower():
                    return None
        return await self.telegram.call("sendPhoto", chat_id=chat, photo=photo, caption=caption,
                                        parse_mode="HTML", reply_markup=keyboard)

    async def product_photo(self, chat, item, caption, rows, message_id):
        if item["photo_file_id"]:
            try:
                await self.show_photo(chat, item["photo_file_id"], caption, rows, message_id)
                return True
            except TelegramError as error:
                if error.code != 400:
                    raise
                self.tracker.cache_product_photo(item["id"], None)
        product = Product(item["market"], item["sku"], item["url"])
        try:
            photo = await asyncio.to_thread(self.sources.get_product_photo, product, item["photo_url"])
            if photo is None:
                return False
            result = await self.show_photo(chat, photo, caption, rows, message_id)
        except SourceError:
            return False
        except TelegramError as error:
            if error.code != 400:
                raise
            return False
        sizes = result.get("photo", []) if isinstance(result, dict) else []
        if sizes and isinstance(sizes[-1].get("file_id"), str):
            self.tracker.cache_product_photo(item["id"], sizes[-1]["file_id"])
        return True

    async def home(self, chat, message_id=None):
        count = self.tracker.count(chat_id=chat)
        lines = ["🛍 <b>Монитор цен</b>", "",
                 f"Слежу за ценами на Ozon, Wildberries, Яндекс Маркете и DNS. Проверяю каждые "
                 f"{CHECK_INTERVAL // 3600} часа и пишу, когда цена меняется.", ""]
        if count:
            lines.append(f"📦 В списке <b>{count}</b> {plural(count, ('товар', 'товара', 'товаров'))}"
                         + (f" · слотов {self.slots_text(chat, count)}" if self.public and chat != self.admin else ""))
        lines.append("🔗 Чтобы добавить товар, пришлите ссылку на него")
        rows = [[button(f"📦 Мои товары · {count}" if count else "📦 Мои товары", "list:0"), button("➕ Добавить", "add")],
                [button("❓ Как это работает", "help"), button("💬 Обратная связь", "feedback")]]
        if chat == self.admin:
            unread = self.tracker.feedback_count(unread=True)
            rows.append([button(f"🛠 Админка · 💬 {unread}" if unread else "🛠 Админка", "admin")])
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    @staticmethod
    def user_label(row):
        name = escape(row["name"] or "Без имени")
        username = f" @{escape(row['username'])}" if row["username"] else ""
        return f"{name}{username} · <code>{row['chat_id']}</code>"

    async def admin_panel(self, chat, message_id=None):
        stats = self.tracker.admin_stats(now())
        markets = " · ".join(f"{MARKET_ICONS[market]} {MARKET_NAMES[market]}: {stats['markets'][market]}"
                             for market in MARKET_ICONS if stats["markets"].get(market))
        lines = [
            "🛠 <b>Админка</b>", "",
            "👥 <b>Пользователи</b>",
            f"Активных: <b>{stats['active']}</b> <i>(следят хотя бы за одним товаром)</i>",
            f"Всего: {stats['total']} · новых за неделю: {stats['new_week']}",
            f"Заходили за 7 дней: {stats['seen_week']} · за 30 дней: {stats['seen_month']}",
        ]
        if stats["blocked"]:
            lines.append(f"🚫 Заблокировали бота: {stats['blocked']}")
        lines.append(f"💎 Хотят больше слотов: {stats['wants_slots']} · с доп. слотами: {stats['with_extra_slots']}")
        lines.extend(["", "📦 <b>Товары</b>",
                      f"Отслеживается: <b>{stats['total_products']}</b> · уникальных: {stats['unique_products']}"])
        if markets:
            lines.append(markets)
        if stats["paused"] or stats["expiring"]:
            lines.append(f"⏸ На паузе (не продлены): {stats['paused']} · ⏳ истекают за 3 дня: {stats['expiring']}")
        lines.append(f"Проверено за сутки: {stats['checked_day']}"
                     + (f" · ⚠️ с ошибкой: {stats['errors']}" if stats["errors"] else ""))
        lines.extend(["", f"💬 <b>Отзывы</b>: {stats['feedback']}"
                      + (f" · 🆕 новых: <b>{stats['feedback_unread']}</b>" if stats["feedback_unread"] else ""),
                      "", f"<i>Слоты вручную: /slots ID количество · бесплатно {FREE_SLOTS}</i>",
                      f"<i>Обновлено {when(now())}</i>"])
        feedback_label = f"💬 Отзывы · {stats['feedback_unread']} 🆕" if stats["feedback_unread"] else "💬 Отзывы"
        rows = [[button(feedback_label, "admfb:0"), button("👥 Пользователи", "admusers:0")],
                [button("🔄 Обновить", "admin"), button("🏠 Меню", "home")]]
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    async def admin_feedback(self, chat, page=0, message_id=None):
        count = self.tracker.feedback_count()
        if not count:
            await self.show(chat, "💬 <b>Отзывы</b>\n\nПока никто ничего не написал.",
                            [[button("⬅️ Админка", "admin")]], message_id, formatted=True)
            return
        last_page = (count - 1) // FEEDBACK_PAGE
        page = max(0, min(page, last_page))
        items = self.tracker.feedback_page(page * FEEDBACK_PAGE, FEEDBACK_PAGE)
        heading = f"💬 <b>Отзывы</b> · {count}" + (f" · стр. {page + 1} из {last_page + 1}" if last_page else "")
        lines = [heading]
        buttons = []
        for item in items:
            mark = "🆕 " if not item["read"] else ""
            lines.extend(["", f"{mark}<b>#{item['id']}</b> · {self.user_label(item)} · {when(item['stamp'])}",
                          escape(short_text(item["text"], 600))])
            if item["reply"]:
                lines.append(f"↩️ <i>Ответ {when(item['replied_at'])}: {escape(short_text(item['reply'], 200))}</i>")
            buttons.append(button(f"↩️ Ответить на #{item['id']}", f"fbreply:{item['id']}"))
        self.tracker.mark_feedback_read([item["id"] for item in items])
        text = "\n".join(lines)
        if telegram_length(text) > 4000:
            text = text[:3900] + "…"
        rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        if last_page:
            navigation = [button("◀️", f"admfb:{page - 1}")] if page else []
            navigation.append(button(f"{page + 1} / {last_page + 1}", f"admfb:{page}"))
            if page < last_page:
                navigation.append(button("▶️", f"admfb:{page + 1}"))
            rows.append(navigation)
        rows.append([button("⬅️ Админка", "admin")])
        await self.show(chat, text, rows, message_id, formatted=True)

    async def admin_users(self, chat, page=0, message_id=None):
        count = self.tracker.users_count()
        last_page = max(0, (count - 1) // USERS_PAGE)
        page = max(0, min(page, last_page))
        heading = f"👥 <b>Пользователи</b> · {count}" + (f" · стр. {page + 1} из {last_page + 1}" if last_page else "")
        lines = [heading, ""]
        for number, row in enumerate(self.tracker.users_page(page * USERS_PAGE, USERS_PAGE), start=page * USERS_PAGE + 1):
            blocked = " · 🚫 заблокировал" if row["blocked"] else ""
            if row["extra_slots"]:
                blocked += f" · 💎 +{row['extra_slots']} слотов"
            elif row["wants_slots_at"]:
                blocked += " · 💎 хочет слоты"
            products = row["products"]
            lines.append(f"<b>{number}.</b> {self.user_label(row)}\n"
                         f"      📦 {products} {plural(products, ('товар', 'товара', 'товаров'))} · "
                         f"был {when(row['last_seen'])}{blocked}")
        if not count:
            lines.append("Пока никого нет.")
        rows = []
        if last_page:
            navigation = [button("◀️", f"admusers:{page - 1}")] if page else []
            navigation.append(button(f"{page + 1} / {last_page + 1}", f"admusers:{page}"))
            if page < last_page:
                navigation.append(button("▶️", f"admusers:{page + 1}"))
            rows.append(navigation)
        rows.append([button("⬅️ Админка", "admin")])
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    async def save_feedback(self, chat, text):
        if not text:
            await self.show(chat, "✍️ Пришлите отзыв текстом.", [[button("↩️ Отмена", "home")]])
            self.feedback_waiting.add(chat)
            return
        if self.tracker.feedback_since(chat, now() - 3600) >= FEEDBACK_LIMIT:
            await self.show(chat, "⏳ Слишком много сообщений за час. Попробуйте позже.", [HOME_ROW])
            return
        text = text[:FEEDBACK_LENGTH]
        feedback_id = self.tracker.add_feedback(chat, text, now())
        await self.show(chat, "✅ <b>Спасибо!</b>\n\nСообщение передано администратору. Ответ придёт в этот чат.",
                        [[button("🏠 Меню", "home")]], formatted=True)
        if self.admin and self.admin != chat:
            item = self.tracker.feedback(feedback_id)
            try:
                await self.show(self.admin, f"💬 <b>Новый отзыв #{feedback_id}</b>\n{self.user_label(item)}\n\n"
                                            f"{escape(text)}",
                                [[button("↩️ Ответить", f"fbreply:{feedback_id}"), button("💬 Все отзывы", "admfb:0")]],
                                formatted=True)
            except TelegramError:
                LOGGER.warning("Не удалось переслать отзыв администратору")

    async def send_reply(self, chat, feedback_id, text):
        item = self.tracker.feedback(feedback_id)
        if item is None:
            await self.admin_feedback(chat)
            return
        if not text:
            self.reply_waiting[chat] = feedback_id
            await self.show(chat, "✍️ Пришлите ответ текстом.", [[button("↩️ Отмена", "admfb:0")]])
            return
        try:
            await self.show(item["chat_id"], f"💬 <b>Ответ на ваше сообщение</b>\n"
                                             f"<i>«{escape(short_text(item['text'], 200))}»</i>\n\n{escape(text)}",
                            [[button("💬 Написать ещё", "feedback"), button("🏠 Меню", "home")]], formatted=True)
        except TelegramError as error:
            if error.code != 403:
                raise
            self.tracker.mark_blocked(item["chat_id"])
            await self.show(chat, "🚫 Пользователь заблокировал бота, ответ не доставлен.",
                            [[button("⬅️ К отзывам", "admfb:0")]])
            return
        self.tracker.reply_feedback(feedback_id, text, now())
        await self.show(chat, f"✅ Ответ на отзыв #{feedback_id} отправлен.",
                        [[button("⬅️ К отзывам", "admfb:0"), button("🛠 Админка", "admin")]])

    async def listing(self, chat, page=0, message_id=None):
        count = self.tracker.count(chat_id=chat)
        if not count:
            await self.show(chat, "📦 <b>Мои товары</b>\n\nСписок пока пуст.\n🔗 Пришлите ссылку на товар, и я начну следить за ценой.",
                            [[button("➕ Добавить товар", "add"), button("🏠 Меню", "home")]],
                            message_id, formatted=True)
            return
        last_page = (count - 1) // PAGE_SIZE
        page = min(page, last_page)
        offset = page * PAGE_SIZE
        items = self.tracker.page(offset, PAGE_SIZE, chat_id=chat)
        brief = len(items) > DETAILED_LIST_LIMIT
        limited = self.public and chat != self.admin
        heading = f"📦 <b>Мои товары</b> · {self.slots_text(chat, count) if limited else count}"
        if last_page:
            heading += f" · стр. {page + 1} из {last_page + 1}"
        entries = []
        for number, item in enumerate(items, start=offset + 1):
            muted = " 🔕" if not item["notifications_enabled"] else ""
            if item["expires_at"] is not None and self.paused(item):
                muted += " ⏸"
            elif item["expires_at"] is not None and item["expires_at"] - now() <= RENEW_WINDOW:
                muted += " ⏳"
            prices = " · ".join(self.price_lines(item, compact=True, brief=True))
            entries.append((number, item, product_title(item), MARKET_ICONS[item["market"]], muted, prices))
        markets = [market for market in MARKET_ICONS if any(entry[1]["market"] == market for entry in entries)]
        legend = [" · ".join(f"{MARKET_ICONS[market]} {MARKET_NAMES[market]}" for market in markets)]
        if any(len(price_kinds(market)) > 1 for market in markets):
            legend.append("💵 обычная цена · 💳 с картой или кошельком")
        if any("🕒" in entry[5] for entry in entries):
            legend.append("🕒 прошлый замер")
        # Long names are shortened further until the list fits into one Telegram message.
        for name_limit in ((32, 24, 16, 10) if brief else (70, 40)):
            lines = [heading, ""]
            for number, item, name, icon, muted, prices in entries:
                url = escape(item["url"], quote=True)
                link = f'<a href="{url}">{escape(short_text(name, name_limit))}</a>'
                if brief:
                    lines.append(f"<b>{number}.</b> {icon} {link}{muted} — {prices}")
                else:
                    lines.extend([f"<b>{number}.</b> {icon} {link}{muted}", f"      {prices}", ""])
            while lines and not lines[-1]:
                lines.pop()
            lines.extend(["", *(f"<i>{line}</i>" for line in legend)])
            if telegram_length("\n".join(lines)) <= 4000:
                break
        buttons = [button(f"{number}. {icon} {short_text(name, 24)}", f"item:{item['id']}")
                   for number, item, name, icon, muted, prices in entries]
        rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        if last_page:
            navigation = [button("◀️", f"list:{page - 1}")] if page else []
            navigation.append(button(f"{page + 1} / {last_page + 1}", f"list:{page}"))
            if page < last_page:
                navigation.append(button("▶️", f"list:{page + 1}"))
            rows.append(navigation)
        if limited and count >= self.slot_limit(chat):
            rows.append([button("💎 Больше слотов", "slots")])
        rows.append([button("➕ Добавить", "add"), button("🏠 Меню", "home")])
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    def price_lines(self, item, *, compact=False, brief=False):
        state = item["state"]
        show_missing = not compact and state in {"ok", "error"}
        has_payment_quote = False
        lines = []
        missing = []
        for icon, kind in zip(("💵", "💳", "🏷"), DISPLAY_KINDS):
            if kind == "reported" and state == "ok" and (item["regular_current"] or item["wallet_current"]):
                continue
            if kind == "wallet" and kind not in price_kinds(item["market"]):
                continue
            label = icon if brief else f"{icon} {price_label(item['market'], kind)}:"
            quote = self.tracker.latest(item["id"], kind)
            if quote is not None and kind != "reported":
                has_payment_quote = True
            recent = quote is not None and (kind != "reported" or now() - quote["stamp"] <= CHECK_INTERVAL)
            if state == "ok" and item[f"{kind}_current"] and recent:
                if kind == "reported":
                    suffix = "" if brief else f" · <i>замер {when(quote['stamp'])}</i>"
                    lines.append(f"{label} <b>{money(quote['cents'])}</b>{suffix}")
                    if not compact:
                        lines.append("ℹ️ WBCON передаёт одну цену без указания способа оплаты.")
                    continue
                lines.append(f"{label} <b>{money(quote['cents'])}</b>")
                key = "signal_note" if kind == "regular" else "wallet_signal_note"
                if item[key] and not compact:
                    lines.append(f"✅ <b>Можно покупать</b> · <i>{escape(item[key])}</i>")
            elif quote:
                suffix = " 🕒" if brief else f" · <i>замер {when(quote['stamp'])}</i>"
                lines.append(f"{label} <b>{money(quote['cents'])}</b>{suffix}")
            elif kind != "reported" and show_missing:
                missing.append(f"{label} нет подтверждённой цены")
        if compact and not lines:
            lines.append({"waiting": "⏳ ждёт первой проверки", "unavailable": "📭 нет в наличии"}
                         .get(state, "⚠️ цена пока недоступна"))
        if state == "error" and item["market"] == "wb" and not has_payment_quote:
            return lines
        return lines + missing

    def current_prices(self, item):
        if item["state"] != "ok":
            return []
        prices = []
        for kind in price_kinds(item["market"]):
            quote = self.tracker.latest(item["id"], kind)
            if item[f"{kind}_current"] and quote is not None:
                prices.append(quote["cents"])
        return prices

    async def product_card(self, chat, item, message_id=None):
        product_id = item["id"]
        state = item["state"]
        market = item["market"]
        title = product_title(item)
        prices = self.price_lines(item)
        code_label = "код" if market == "dns" else "арт."
        lines = [product_heading(title, MARKET_ICONS[market]),
                 f"{MARKET_NAMES[market]} · {code_label} <code>{item['sku']}</code>", ""]
        if state == "unavailable":
            lines.append("📭 <b>Сейчас нет в наличии</b>")
        elif state == "error" and market == "wb":
            lines.append("⚠️ <b>Wildberries не передал свежую цену</b>")
            if prices:
                lines.extend(["", "📌 <b>Последние сохранённые цены</b>"])
        elif state == "error":
            lines.extend(["⚠️ <b>Свежая цена пока недоступна</b>", f"<i>{escape(item['error'] or '')}</i>"])
        elif state == "waiting":
            lines.append("⏳ <b>Ждёт первой проверки</b>")
        elif item["reported_current"] and not (item["regular_current"] or item["wallet_current"]):
            lines.append("💰 <b>Цена по данным WBCON</b>")
        else:
            lines.append("💰 <b>Цена сейчас</b>")
        lines.extend(prices)
        if item["target"]:
            target = item["target"]
            current = self.current_prices(item)
            goal = f"🎯 Цель: <b>{money(target)}</b>"
            if current and min(current) <= target:
                goal += " · ✅ достигнута"
            elif current:
                gap = min(current) - target
                goal += f" · ещё −{money(gap)} ({gap * 100 // min(current)}%)"
            lines.extend(["", goal])
        stats = []
        timestamp = now()
        for kind in DISPLAY_KINDS:
            if kind == "wallet" and kind not in price_kinds(market):
                continue
            history = self.tracker.recent_history(product_id, kind, timestamp)
            if len(history) < 2:
                continue
            low = min(history, key=lambda point: point["cents"])
            high = max(history, key=lambda point: point["cents"])
            day = lambda point: datetime.fromtimestamp(point["stamp"], MOSCOW).strftime("%d.%m")  # noqa: E731
            if low["cents"] == high["cents"]:
                stats.append(f"{PRICE_ICONS[kind]} без изменений · {money(low['cents'])}")
            else:
                stats.append(f"{PRICE_ICONS[kind]} ⬇️ {money(low['cents'])} ({day(low)}) · "
                             f"⬆️ {money(high['cents'])} ({day(high)})")
        if stats:
            lines.extend(["", f"📊 <b>За {GRAPH_DAYS} дней</b>", *stats])
        if item["last_attempt"] is not None:
            last_check = "Попытка обновления" if state == "error" else "Проверено"
            next_check = max(item["next_check"], self.source_paused_until)
            last_text, next_text = when(item["last_attempt"]), when(next_check)
            if last_text.split(" в ")[0] == next_text.split(" в ")[0]:
                next_text = "в " + next_text.split(" в ")[1]
            lines.extend(["", f"🕒 {last_check} {last_text} · следующая {next_text}"])
        if timestamp < self.source_paused_until:
            lines.append(f"⏸ Источник попросил паузу до {when(self.source_paused_until)}")
        renew_row = []
        if item["expires_at"] is not None:
            if self.paused(item, timestamp):
                lines.extend(["", f"⏸ <b>Отслеживание на паузе</b> с {when(item['expires_at'])}. Цены не проверяются."])
                renew_row = [button(f"▶️ Возобновить на {TRACKING_DAYS} дней", f"renew:{product_id}")]
            else:
                days = self.days_left(item, timestamp)
                lines.append(f"⏳ Отслеживается до {when(item['expires_at'])} · осталось {days} "
                             f"{plural(days, ('день', 'дня', 'дней'))}")
                if item["expires_at"] - timestamp <= RENEW_WINDOW:
                    renew_row = [button(f"🔁 Продлить на {TRACKING_DAYS} дней", f"renew:{product_id}")]
        enabled = item["notifications_enabled"]
        toggle = (button("🔔 Уведомления вкл.", f"mute:{product_id}") if enabled
                  else button("🔕 Уведомления выкл.", f"unmute:{product_id}"))
        goal_button = button(f"🎯 Цель · {money(item['target'])}" if item["target"] else "🎯 Задать цель",
                             f"target:{product_id}")
        previous_id, next_id = self.tracker.neighbors(product_id, chat_id=chat)
        position = self.tracker.position(product_id, chat_id=chat)
        page = (position - 1) // PAGE_SIZE
        navigation = [button("◀️", f"item:{previous_id}")] if previous_id is not None else []
        navigation.append(button(f"📦 {position} из {self.tracker.count(chat_id=chat)}", f"list:{page}"))
        if next_id is not None:
            navigation.append(button("▶️", f"item:{next_id}"))
        rows = [*([renew_row] if renew_row else []),
                [button("🔄 Проверить", f"check:{product_id}"), button("📈 График", f"history:{product_id}")],
                [goal_button, toggle],
                [link_button(item["url"])],
                navigation,
                [button("🗑 Удалить", f"remove:{product_id}"), button("🏠 Меню", "home")]]
        caption = photo_caption(lines, title)
        if caption and await self.product_photo(chat, item, caption, rows, message_id):
            return
        await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)

    async def history_card(self, chat, item, message_id=None):
        product_id = item["id"]
        timestamp = now()
        recent = {kind: self.tracker.recent_history(product_id, kind, timestamp) for kind in DISPLAY_KINDS}
        archive = {kind: self.tracker.archived_history(product_id, kind, timestamp) for kind in DISPLAY_KINDS}
        rows = [[button("⬅️ К товару", f"item:{product_id}"), link_button(item["url"], "🛒 В магазин ↗")]]
        if any(recent.values()):
            await self.history_photo(chat, item, recent, rows)
        else:
            await self.show(chat, f"📈 <b>Динамика за {GRAPH_DAYS} дней</b>\n{escape(product_title(item))}\n\n"
                                  "За этот период замеров пока нет. Нажмите «Проверить» в карточке товара.",
                            rows, message_id, formatted=True)
        if any(archive.values()):
            await self.history_photo(chat, item, archive, rows, archived=True)

    async def history_photo(self, chat, item, history, rows, *, archived=False):
        title = product_title(item)
        heading = "🗄 <b>Архив цен</b>" if archived else f"📈 <b>Динамика за {GRAPH_DAYS} дней</b>"
        lines = [heading, escape(title), ""]
        series = {}
        for kind, past in history.items():
            if not past:
                if kind in price_kinds(item["market"]):
                    lines.append(f"{price_label(item['market'], kind)} · нет замеров")
                continue
            by_time = {point["stamp"]: point["cents"] for point in past}
            series[kind] = list(by_time.items())
            icon = {"regular": "🟣", "wallet": "🟢", "reported": "🟠"}[kind]
            last = past[-1]
            lines.extend([f"{icon} {price_label(item['market'], kind)} · <b>{money(last['cents'])}</b>"
                          f" · {moment(last['stamp'], year=archived)}", *price_extrema_lines(past, year=archived), ""])
        png = await asyncio.to_thread(render_price_chart, title, item["market"], series, archived=archived)
        await self.telegram.call("sendPhoto", chat_id=chat, photo=png, caption="\n".join(lines).rstrip(),
                                 parse_mode="HTML", reply_markup={"inline_keyboard": rows})

    async def add_products(self, chat, products, message_id=None, *, unresolved=0):
        lines, rows, added_ids = [], [], []
        extra = 0
        single_card = len(products) == 1 and not unresolved
        limit = self.slot_limit(chat)
        full = False
        for product in products:
            product_id, added = self.tracker.add(product, now(), send_first_card=True, chat_id=chat, limit=limit,
                                                 lifetime=self.lifetime(chat))
            if product_id is None:
                full = True
                break
            item = self.tracker.product(product_id, chat_id=chat)
            if not added and single_card:
                await self.product_card(chat, item, message_id)
                return
            if added:
                added_ids.append(product_id)
            name = product_title(item)
            if len(rows) < DETAILED_LIST_LIMIT:
                icon = MARKET_ICONS[product.market]
                lines.append(f"✅ {icon} <b>{escape(name)}</b>" if added
                             else f"📌 {icon} <b>{escape(name)}</b> · уже в списке")
                rows.append([button(f"{icon} {short_text(name, 40)}", f"item:{product_id}")])
            else:
                extra += 1
        if full and not rows:
            paid = self.public and chat != self.admin
            text = [f"🔒 <b>Все слоты заняты</b> · {self.slots_text(chat)}", ""]
            text.append(f"Бесплатно можно следить за {FREE_SLOTS} товарами. Удалите ненужный товар или докупите слоты: "
                        "оплата появится позже." if paid else f"Достигнут лимит в {MAX_PRODUCTS} товаров.")
            buttons = [[button("💎 Больше слотов", "slots")]] if paid else []
            await self.show(chat, "\n".join(text), [*buttons, [button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]],
                            message_id, formatted=True)
            return
        if extra:
            lines.append(f"📦 Ещё товаров в списке · {extra}")
        if full:
            lines.append(f"🔒 Остальные не добавлены: заняты все слоты ({self.slots_text(chat)}).")
            if self.public and chat != self.admin:
                rows.append([button("💎 Больше слотов", "slots")])
        if unresolved:
            lines.append(f"⚠️ Не удалось открыть короткие ссылки Ozon ({unresolved}). Пришлите полные адреса этих карточек из браузера.")
        if added_ids:
            lines.extend(["", "🔄 Проверяю цены. Карточки новых товаров пришлю после первой проверки."])
        heading = (f"➕ <b>Добавлено товаров: {len(added_ids)}</b>" if added_ids
                   else "📌 <b>Эти товары уже в списке</b>")
        lines[:0] = [heading, ""]
        reply = None
        try:
            if single_card and added_ids:
                market = products[0].market
                heading = (f"✅ <b>Товар добавлен</b> · {MARKET_ICONS[market]} {MARKET_NAMES[market]}\n\n"
                           "🔄 Проверяю цену и собираю карточку…")
                link_rows = [[link_button(products[0].url)]]
                reply = await self.show(chat, heading, link_rows, message_id, formatted=True)
                product_id = added_ids[0]

                def removed():
                    return self.tracker.product(product_id) is None

                def checked():
                    item = self.tracker.product(product_id)
                    return item is not None and item["last_attempt"] is not None

                if isinstance(reply, dict):
                    # The first card replaces this message and stops the timer through show/show_photo.
                    self.start_countdown(chat, reply.get("message_id"), lambda tail: f"{heading}\n\n{tail}",
                                         link_rows, self.estimate(products[0].market), removed, checked)
            else:
                await self.show(chat, "\n".join(lines), [*rows, [button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]],
                                message_id, formatted=True)
        finally:
            if added_ids:
                first_message_id = reply.get("message_id", 0) if isinstance(reply, dict) else 0
                self.tracker.release_first_cards(added_ids, first_message_id)
                self.wake_checks.set()
                self.wake_outbox.set()

    async def handle_message(self, message):
        chat = message.get("chat", {})
        if chat.get("type") != "private" or not ("text" in message or "caption" in message):
            return
        chat_id = chat["id"]
        body = (message.get("text") or message.get("caption", "")).strip()
        head, _, argument = body.partition(" ")
        command = head.split("@", 1)[0]
        if not self.public and self.owner is None:
            if command == "/start" and secrets.compare_digest(argument.encode(), self.pairing.encode()):
                self.tracker.assign_private_owner(chat_id)
                self.owner, self.pairing = chat_id, None
            else:
                if command == "/start":
                    await self.show(chat_id, "Откройте ссылку подключения из окна, где запущен бот.", [])
                return
        if not self.public and chat_id != self.owner:
            return
        if command == "/privacy":
            await self.show(chat_id, PRIVACY_TEXT, [[button("⬅️ Назад", "consent:0" if self.needs_consent(chat_id) else "home")]],
                            formatted=True)
            return
        if self.needs_consent(chat_id):
            # Nothing about the user is stored until they agree.
            await self.consent_screen(chat_id)
            return
        self.remember_user(chat_id, message.get("from", {}))
        if command == "/deletedata":
            self.reset_input(chat_id)
            count = self.tracker.count(chat_id=chat_id)
            await self.show(chat_id, "🗑 <b>Удалить все ваши данные?</b>\n\n"
                                     f"Будут удалены {count} {plural(count, ('товар', 'товара', 'товаров'))} с историей цен, "
                                     "ваши обращения и сведения о вас. Отменить это нельзя. "
                                     "Чтобы снова пользоваться ботом, нужно будет заново дать согласие.",
                            [[button("🗑 Да, удалить всё", "wipe:0"), button("↩️ Отмена", "home")]], formatted=True)
            return
        if command.startswith("/"):
            self.feedback_waiting.discard(chat_id)
            self.reply_waiting.pop(chat_id, None)
        if command in {"/start", "/cancel"}:
            self.target_products.pop(chat_id, None)
            await self.home(chat_id)
            return
        if command == "/feedback":
            self.reset_input(chat_id)
            self.feedback_waiting.add(chat_id)
            await self.show(chat_id, FEEDBACK_PROMPT, [[button("↩️ Отмена", "home")]], formatted=True)
            return
        if command == "/slots" and chat_id == self.admin:
            match = re.fullmatch(r"\s*([0-9]{1,16})\s+([0-9]{1,2})\s*", argument)
            if not match:
                await self.show(chat_id, "Формат: <code>/slots ID количество</code>, например <code>/slots 123456789 10</code>. "
                                         f"Количество — платные слоты сверх {FREE_SLOTS} бесплатных, 0 снимает их.",
                                [[button("🛠 Админка", "admin")]], formatted=True)
                return
            target, slots = int(match[1]), int(match[2])
            if not self.tracker.set_extra_slots(target, slots):
                await self.show(chat_id, "Пользователь с таким ID ещё не заходил в бот.", [[button("🛠 Админка", "admin")]])
                return
            await self.show(chat_id, f"✅ Пользователю <code>{target}</code> доступно {self.tracker.slot_limit(target)} слотов.",
                            [[button("👥 Пользователи", "admusers:0"), button("🛠 Админка", "admin")]], formatted=True)
            return
        if command == "/admin" and chat_id == self.admin:
            self.reset_input(chat_id)
            await self.admin_panel(chat_id)
            return
        if chat_id in self.reply_waiting:
            await self.send_reply(chat_id, self.reply_waiting.pop(chat_id), body)
            return
        if chat_id in self.feedback_waiting:
            self.feedback_waiting.discard(chat_id)
            await self.save_feedback(chat_id, body)
            return
        if command == "/help":
            await self.show(chat_id, HELP, [[button("➕ Добавить товар", "add"), button("🏠 Меню", "home")]],
                            formatted=True)
            return
        if command == "/list":
            self.target_products.pop(chat_id, None)
            await self.listing(chat_id)
            return
        if command == "/add":
            self.target_products.pop(chat_id, None)
            await self.show(chat_id, ADD_PROMPT, [[button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]],
                            formatted=True)
            return
        products, unresolved = await asyncio.to_thread(products_in_message, message)
        if products:
            self.target_products.pop(chat_id, None)
            await self.add_products(chat_id, products, unresolved=unresolved)
            return
        if unresolved:
            await self.show(chat_id, "⚠️ <b>Не удалось открыть короткую ссылку Ozon</b>\n\n"
                                     "Скопируйте полный адрес карточки из браузера и пришлите его.", [HOME_ROW], formatted=True)
            return
        product_id = self.target_products.get(chat_id)
        if product_id is not None:
            cents = rubles_to_cents(body.replace("руб.", "").strip())
            if cents is None:
                await self.show(chat_id, "⚠️ Не понял сумму. Пришлите число в рублях, например <code>4 990</code> "
                                         "или <code>4 990,50</code>.",
                                [[button("↩️ Отмена", f"item:{product_id}")]], formatted=True)
                return
            self.target_products.pop(chat_id, None)
            if self.tracker.product(product_id, chat_id=chat_id) is None:
                await self.listing(chat_id)
                return
            self.tracker.set_target(product_id, cents, now())
            await self.product_card(chat_id, self.tracker.product(product_id, chat_id=chat_id))
        else:
            await self.show(chat_id, f"🤔 <b>Не нашёл ссылку на товар</b>\n\nПришлите ссылку на карточку {STORES}.",
                            [[button("➕ Как добавить", "add"), button("📦 Мои товары", "list:0")]], formatted=True)

    async def handle_callback(self, callback):
        message = callback.get("message", {})
        chat = message.get("chat", {})
        await self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"])
        chat_id = chat.get("id")
        if (chat.get("type") != "private" or chat_id != callback.get("from", {}).get("id")
                or (not self.public and chat_id != self.owner)):
            return
        action, _, argument = callback.get("data", "").partition(":")
        message_id = message.get("message_id")
        sender = callback.get("from", {})
        if await self.consent_action(chat_id, action, argument, sender, message_id):
            return
        if self.needs_consent(chat_id):
            await self.consent_screen(chat_id, message_id)
            return
        if action == "wipe":
            self.reset_input(chat_id)
            for product in self.tracker.page(0, MAX_PRODUCTS, chat_id=chat_id):
                job = self.manual_jobs.pop(product["id"], None)
                if job is not None:
                    job.cancel()
            removed = self.tracker.delete_user_data(chat_id)
            LOGGER.info("Пользователь удалил свои данные · товаров %s", removed)
            await self.show(chat_id, "✅ <b>Ваши данные удалены</b>\n\nТовары, история цен и обращения стёрты. "
                                     "Чтобы снова пользоваться ботом, отправьте /start.", [], message_id, formatted=True)
            return
        self.remember_user(chat_id, sender)
        self.reset_input(chat_id)
        number = int(argument) if argument.isascii() and argument.isdigit() and len(argument) <= 12 else None
        if action in {"admin", "admfb", "admusers", "fbreply"}:
            if chat_id != self.admin:
                await self.home(chat_id, message_id)
            elif action == "admin":
                await self.admin_panel(chat_id, message_id)
            elif action == "admfb":
                await self.admin_feedback(chat_id, number or 0, message_id)
            elif action == "admusers":
                await self.admin_users(chat_id, number or 0, message_id)
            elif number is not None and self.tracker.feedback(number) is not None:
                item = self.tracker.feedback(number)
                self.reply_waiting[chat_id] = number
                self.tracker.mark_feedback_read([number])
                await self.show(chat_id, f"↩️ <b>Ответ на отзыв #{number}</b>\n{self.user_label(item)}\n\n"
                                         f"<i>«{escape(short_text(item['text'], 600))}»</i>\n\n"
                                         "Напишите ответ одним сообщением, я перешлю его пользователю.",
                                [[button("↩️ Отмена", "admfb:0")]], message_id, formatted=True)
            return
        if action == "slots":
            await self.slots_screen(chat_id, message_id)
            return
        if action == "renewall":
            items = self.tracker.renewable(chat_id, now())
            renewed = sum(self.tracker.renew(item["id"], now()) for item in items)
            self.wake_checks.set()
            text = (f"✅ <b>Продлено товаров: {renewed}</b>\n\nСлежу за ценами ещё {TRACKING_DAYS} дней."
                    if renewed else "Нечего продлевать: у всех товаров срок ещё не подошёл.")
            await self.show(chat_id, text, [[button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]],
                            message_id, formatted=True)
            return
        if action == "feedback":
            self.feedback_waiting.add(chat_id)
            await self.show(chat_id, FEEDBACK_PROMPT, [[button("↩️ Отмена", "home")]], message_id, formatted=True)
            return
        if action == "home":
            await self.home(chat_id, message_id)
        elif action == "help":
            await self.show(chat_id, HELP, [[button("➕ Добавить товар", "add"), button("🏠 Меню", "home")],
                                            [button("📄 Конфиденциальность", "privacy:0")]],
                            message_id, formatted=True)
        elif action in {"add", "examples"}:
            await self.show(chat_id, ADD_PROMPT, [[button("📦 Мои товары", "list:0"), button("🏠 Меню", "home")]],
                            message_id, formatted=True)
        elif action == "list" and argument.isascii() and argument.isdigit():
            await self.listing(chat_id, int(argument), message_id)
        elif argument.isascii() and argument.isdigit() and len(argument) <= 12:
            await self.product_action(chat_id, message_id, action, int(argument), message.get("photo"))

    async def product_action(self, chat, message_id, action, product_id, photos=None):
        item = self.tracker.product(product_id, chat_id=chat)
        if item is None:
            await self.listing(chat, message_id=message_id)
        elif action == "item":
            await self.product_card(chat, item, message_id)
        elif action == "history":
            await self.history_card(chat, item, message_id)
        elif action == "renew":
            if self.tracker.renew(product_id, now()):
                self.wake_checks.set()
            await self.product_card(chat, self.tracker.product(product_id, chat_id=chat), message_id)
        elif action in {"mute", "unmute"}:
            self.tracker.set_notifications(product_id, action == "unmute")
            await self.product_card(chat, self.tracker.product(product_id, chat_id=chat), message_id)
        elif action == "target":
            self.target_products[chat] = product_id
            title = product_title(item)
            current = self.current_prices(item)
            lines = ["🎯 <b>Целевая цена</b>", product_heading(title, MARKET_ICONS[item["market"]]), ""]
            if current:
                lines.append(f"Сейчас: {' · '.join(self.price_lines(item, compact=True, brief=True))}")
            if item["target"]:
                lines.append(f"Текущая цель: <b>{money(item['target'])}</b>")
            if current or item["target"]:
                lines.append("")
            lines.append("Пришлите сумму в рублях, например <code>4 990</code>"
                         + (", или выберите скидку от текущей цены." if current else "."))
            if len(price_kinds(item["market"])) > 1:
                lines.append("<i>Цель действует для обеих цен.</i>")
            rows = []
            if current:
                choices = [button(f"−{percent}% · {money(goal)}", f"goal{percent}:{product_id}")
                           for percent in GOAL_DISCOUNTS if (goal := self.goal_price(current, percent))]
                rows.extend(choices[index:index + 2] for index in range(0, len(choices), 2))
            if item["target"]:
                rows.append([button("❌ Убрать цель", f"clear:{product_id}")])
            rows.append([button("↩️ Назад к товару", f"item:{product_id}")])
            caption = photo_caption(lines, title) if photos else None
            if caption:
                await self.show_photo(chat, photos[-1]["file_id"], caption, rows, message_id)
            else:
                await self.show(chat, "\n".join(lines), rows, message_id, formatted=True)
        elif action.startswith("goal") and action[4:] in {str(percent) for percent in GOAL_DISCOUNTS}:
            self.target_products.pop(chat, None)
            goal = self.goal_price(self.current_prices(item), int(action[4:]))
            if goal:
                self.tracker.set_target(product_id, goal, now())
            await self.product_card(chat, self.tracker.product(product_id, chat_id=chat), message_id)
        elif action == "clear":
            self.tracker.set_target(product_id, None, now())
            await self.product_card(chat, self.tracker.product(product_id, chat_id=chat), message_id)
        elif action == "check":
            timestamp = now()
            if (product_id in self.manual_jobs or timestamp < self.source_paused_until
                    or timestamp - (item["last_attempt"] or 0) < MANUAL_COOLDOWN):
                await self.product_card(chat, item, message_id)
                return
            task = asyncio.create_task(self.manual_check(chat, product_id))
            self.manual_jobs[product_id] = task
            heading = (f"🔄 <b>Проверяю цену</b>\n{MARKET_ICONS[item['market']]} "
                       f"{escape(short_text(product_title(item), 90))}\n\n"
                       "<i>Карточку с результатом пришлю отдельным сообщением.</i>")
            back = [[button("⬅️ К товару", f"item:{product_id}")]]
            reply = await self.show(chat, heading, back, message_id, formatted=True)
            wait_id = reply.get("message_id") if isinstance(reply, dict) else None
            if wait_id and product_id in self.manual_jobs:
                self.manual_waits[product_id] = wait_id
                self.start_countdown(chat, wait_id, lambda tail: f"{heading}\n\n{tail}", back,
                                     self.estimate(item["market"]), lambda: product_id not in self.manual_jobs)
        elif action == "remove":
            await self.show(chat, f"🗑 <b>Удалить товар?</b>\n{product_heading(product_title(item), MARKET_ICONS[item['market']])}"
                                  "\n\nИстория цен этого товара тоже удалится.",
                            [[button("🗑 Да, удалить", f"delete:{product_id}"), button("↩️ Отмена", f"item:{product_id}")]],
                            message_id, formatted=True)
        elif action == "delete":
            page = (self.tracker.position(product_id, chat_id=chat) - 1) // PAGE_SIZE
            self.tracker.delete(product_id)
            await self.listing(chat, page, message_id)

    @staticmethod
    def goal_price(current, percent):
        if not current:
            return None
        goal = min(current) * (100 - percent) // 100 // 1000 * 1000  # whole tens of rubles
        return goal if goal > 0 else None

    async def recover_title(self, product):
        try:
            return await asyncio.to_thread(self.sources.get_title, product)
        except SourceError:
            return None
        except Exception:
            LOGGER.exception("Не удалось получить название · %s %s", product.market, product.sku)
            return None

    def record_check_failure(self, watchers, reason, title=None):
        timestamp = now()
        notify_admin = bool(self.admin_chat_id or self.owner)
        for product_id in watchers:
            if self.tracker.record_error(product_id, reason, timestamp, title, notify_admin=notify_admin):
                notify_admin = False

    async def check(self, product_id, *, manual=False):
        async with self.check_lock:
            item = self.tracker.product(product_id)
            timestamp = now()
            if not item or timestamp < self.source_paused_until:
                return
            if manual and timestamp - (item["last_attempt"] or 0) < MANUAL_COOLDOWN:
                return
            if not manual and item["next_check"] > timestamp:
                return
            product = Product(item["market"], item["sku"], item["url"])
            watchers = {product_id: item["title"]}
            if self.public:
                watchers.update((row["id"], row["title"]) for row in self.tracker.due_for_product(product, timestamp))
            started = time.monotonic()
            try:
                quote = await asyncio.to_thread(self.sources.get, product)
                elapsed = time.monotonic() - started
                previous = self.check_seconds.get(product.market)
                self.check_seconds[product.market] = elapsed if previous is None else (previous + elapsed) / 2
            except SourceError as error:
                if self.source_pause_setting and error.retry_after:
                    self.source_paused_until = now() + error.retry_after
                    self.tracker.set_setting(self.source_pause_setting, self.source_paused_until)
                title = await self.recover_title(product) if not all(watchers.values()) else None
                self.record_check_failure(watchers, str(error), title)
                LOGGER.warning("%s %s — %s", product.market, product.sku, error)
            except Exception:
                self.record_check_failure(watchers, "Неожиданный формат ответа источника.")
                LOGGER.exception("Ошибка обработки товара %s %s", product.market, product.sku)
            else:
                if not quote.title and not all(watchers.values()):
                    quote = replace(quote, title=await self.recover_title(product))
                checked_at = now()
                for watcher in watchers:
                    self.tracker.record(watcher, quote, checked_at)
            self.wake_outbox.set()

    async def manual_check(self, chat, product_id):
        started = time.monotonic()
        try:
            await self.check(product_id, manual=True)
            item = self.tracker.product(product_id, chat_id=chat)
            wait_id = self.manual_waits.pop(product_id, None)
            if wait_id:
                await self.stop_countdown(wait_id)
                if item:
                    result = ("✅ <b>Цена проверена</b>" if item["state"] in {"ok", "unavailable"}
                              else "⚠️ <b>Свежую цену получить не удалось</b>")
                    await self.show(chat, f"{result} · {clock(time.monotonic() - started)}\n"
                                          f"{MARKET_ICONS[item['market']]} {escape(short_text(product_title(item), 90))}"
                                          "\n\n👇 Карточка товара ниже",
                                    [[button("⬅️ К товару", f"item:{product_id}")]], wait_id, formatted=True)
            if item:
                await self.product_card(chat, item)
        except TelegramError as error:
            LOGGER.warning("Не удалось отправить результат ручной проверки (%s)", error.code)
        finally:
            self.manual_jobs.pop(product_id, None)
            wait_id = self.manual_waits.pop(product_id, None)
            if wait_id:
                await self.stop_countdown(wait_id)

    async def monitor(self):
        while True:
            timestamp = now()
            self.wake_checks.clear()
            due = None
            if timestamp >= self.source_paused_until:
                due = self.tracker.due(timestamp, owned=True, chat_id=None if self.public else self.owner or 0)
            if due:
                await self.check(due["id"])
                await asyncio.sleep(0.5)
                continue
            try:
                await asyncio.wait_for(self.wake_checks.wait(), timeout=10)
            except TimeoutError:
                pass

    async def deliver(self):
        while True:
            self.wake_outbox.clear()
            timestamp = now()
            chat_id = None if self.public else self.owner or 0
            admin_chat = self.admin_chat_id or self.owner
            event = self.tracker.next_notification(timestamp, chat_id=chat_id, include_admin=bool(admin_chat))
            first_card = self.tracker.next_first_card(timestamp, chat_id=chat_id) if not event else None
            if event or first_card:
                try:
                    if event and event["admin_alert"]:
                        text = "\n".join((
                            "⚠️ <b>Не удалось получить цену</b>",
                            f"<b>{escape(product_title(event))}</b>",
                            f"{MARKET_NAMES[event['market']]} · <code>{event['sku']}</code>",
                            f"🕒 {moment(event['stamp'])}",
                            f"Причина · {escape(event['message'][:600])}",
                        ))
                        await self.show(admin_chat, text, [[link_button(event["url"])]], formatted=True)
                    elif event:
                        await self.show(event["chat_id"], notification_text(event["message"]),
                                        [[button("📦 К товару", f"item:{event['product']}"),
                                          link_button(event["url"], "🛒 В магазин ↗")]],
                                        formatted=True)
                    else:
                        await self.product_card(first_card["chat_id"], first_card, first_card["first_card_message_id"] or None)
                except TelegramError as error:
                    if error.code == 403:
                        if event:
                            if event["admin_alert"]:
                                LOGGER.warning("Telegram отклонил уведомление администратору")
                            else:
                                self.tracker.mark_blocked(event["chat_id"])
                            self.tracker.notification_sent(event["id"])
                        else:
                            self.tracker.mark_blocked(first_card["chat_id"])
                            self.tracker.first_card_sent(first_card["id"])
                    else:
                        LOGGER.warning("Сообщение ожидает повторной отправки (%s)", error.code)
                        retry_at = now() + max(error.retry_after, 30)
                        if event:
                            self.tracker.defer_notification(event["id"], retry_at)
                        else:
                            self.tracker.defer_first_card(first_card["id"], retry_at)
                else:
                    if event:
                        self.tracker.notification_sent(event["id"])
                        if event["admin_alert"]:
                            LOGGER.info("Уведомление администратору отправлено · %s %s", event["market"], event["sku"])
                    else:
                        self.tracker.first_card_sent(first_card["id"])
                continue
            try:
                await asyncio.wait_for(self.wake_outbox.wait(), timeout=10)
            except TimeoutError:
                pass

    async def poll(self):
        stored = self.tracker.get_setting("update_offset")
        offset = int(stored) if stored else 0
        while True:
            try:
                updates = await self.telegram.call("getUpdates", offset=offset, timeout=25,
                                                   allowed_updates=["message", "callback_query"])
            except TelegramError as error:
                if error.code in {401, 404, 409}:
                    raise
                LOGGER.warning("Не удалось получить сообщения Telegram (%s)", error.code)
                await asyncio.sleep(max(error.retry_after, 5))
                continue
            for update in updates:
                try:
                    if "message" in update:
                        await self.handle_message(update["message"])
                    elif "callback_query" in update:
                        await self.handle_callback(update["callback_query"])
                except TelegramError as error:
                    if error.code not in {400, 403}:
                        LOGGER.warning("Telegram отложил обработку кнопки или сообщения (%s)", error.code)
                        await asyncio.sleep(max(error.retry_after, 5))
                        break
                offset = update["update_id"] + 1
                self.tracker.set_setting("update_offset", offset)

    def make_backup(self):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(now(), MOSCOW)
        target = self.backup_dir / f"prices-{stamp:%Y-%m-%d}.sqlite3"
        partial = target.with_suffix(".partial")
        partial.unlink(missing_ok=True)
        self.tracker.backup(partial)
        partial.replace(target)
        for old in sorted(self.backup_dir.glob("prices-*.sqlite3"))[:-BACKUP_KEEP]:
            old.unlink(missing_ok=True)
        self.tracker.set_setting("last_backup", now())
        LOGGER.info("Резервная копия базы сохранена · %s", target.name)

    async def backups(self):
        while True:
            last = int(self.tracker.get_setting("last_backup") or 0)
            if now() - last >= BACKUP_INTERVAL:
                try:
                    self.make_backup()
                except (OSError, sqlite3.Error):
                    LOGGER.exception("Не удалось сохранить резервную копию базы")
                    await asyncio.sleep(3600)
                    continue
            await asyncio.sleep(min(BACKUP_INTERVAL, max(60, last + BACKUP_INTERVAL - now())))

    async def run(self):
        self.tracker.resume_first_cards()
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self.poll())
                group.create_task(self.monitor())
                group.create_task(self.deliver())
                group.create_task(self.expiry_notices())
                if self.backup_dir is not None:
                    group.create_task(self.backups())
        finally:
            manual_jobs = list(self.manual_jobs.values())
            for job in manual_jobs:
                job.cancel()
            await asyncio.gather(*manual_jobs, return_exceptions=True)
            for message_id in list(self.countdowns):
                await self.stop_countdown(message_id)


@contextmanager
def single_instance(path):
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Бот с этой папкой данных уже запущен.") from None
        yield


def windows_token_dialog():
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return None
    try:
        window = tk.Tk()
    except tk.TclError:
        return None

    window.title("Подключение Telegram-бота")
    window.resizable(False, False)
    panel = ttk.Frame(window, padding=18)
    panel.grid(sticky="nsew")
    ttk.Label(panel, text="Токен от BotFather").grid(row=0, column=0, columnspan=2, sticky="w")
    entry = ttk.Entry(panel, width=58, show="●")
    entry.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 8))
    feedback = ttk.Label(panel, text="Скопируйте токен в Telegram и нажмите «Вставить токен».", wraplength=380)
    feedback.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 10))
    result = ""

    def paste(event=None):
        try:
            copied = window.clipboard_get()
        except tk.TclError:
            copied = ""
        tokens = set(TOKEN_PATTERN.findall(copied))
        if len(tokens) == 1:
            entry.delete(0, "end")
            entry.insert(0, tokens.pop())
            feedback.configure(text="Токен вставлен. Нажмите «Запустить».")
        else:
            feedback.configure(text="Скопируйте один токен из сообщения BotFather и попробуйте снова.")
        return "break"

    def confirm(event=None):
        nonlocal result
        token = entry.get().strip()
        if not TOKEN_PATTERN.fullmatch(token):
            feedback.configure(text="Токен не распознан. Скопируйте его из сообщения BotFather.")
            return
        result = token
        window.destroy()

    ttk.Button(panel, text="Вставить токен", command=paste).grid(row=3, column=0, sticky="w")
    ttk.Button(panel, text="Запустить", command=confirm).grid(row=3, column=1, sticky="e")
    entry.bind("<<Paste>>", paste)
    window.bind("<Return>", confirm)
    window.bind("<Escape>", lambda event: window.destroy())
    entry.focus_set()
    window.mainloop()
    return result


def read_token(path, *, replace_token=False):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if token:
        if replace_token:
            raise RuntimeError("Замените токен в переменной TELEGRAM_BOT_TOKEN и запустите бот снова.")
        return token, False
    if BUILTIN_TELEGRAM_TOKEN and not replace_token:
        return BUILTIN_TELEGRAM_TOKEN, False
    if path.exists() and not replace_token:
        return path.read_text(encoding="utf-8").strip(), False
    if not sys.stdin.isatty():
        raise RuntimeError("Задайте TELEGRAM_BOT_TOKEN или выполните первый запуск в терминале.")
    token = windows_token_dialog() if os.name == "nt" else None
    if token is None:
        hint = " В Windows Terminal можно вставить токен через Ctrl+Shift+V." if os.name == "nt" else ""
        print(f"Скопируйте токен от @BotFather и вставьте его в строку ниже.{hint} При вводе токен скрыт.", flush=True)
        token = getpass.getpass("Токен Telegram: ").strip()
    if not token:
        raise RuntimeError("Ввод токена отменён. Запустите start.cmd снова, когда токен будет готов.")
    return token, True


def save_local_value(path, value):
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apify_token(path):
    token = os.environ.get("PRICE_APIFY_TOKEN", "").strip()
    return token or (path.read_text(encoding="utf-8").strip() if path.exists() else None)


def load_wbcon_items(path):
    if not path.exists():
        return []
    items = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(items, list) or any(not isinstance(item, dict) or type(item.get("id")) is not int
                                          or not isinstance(item.get("sku"), str) for item in items)):
        raise ValueError("Неверный формат настроек источника WBCON")
    return items


def prepare_chrome_extension(key_path):
    source = Path(__file__).resolve().parent / "chrome-extension"
    target = DATA_DIR / "chrome-price-source"
    key = key_path.read_text(encoding="utf-8").strip() if key_path.exists() else secrets.token_urlsafe(32)
    target.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "background.js", "popup.html", "popup.js"):
        shutil.copyfile(source / name, target / name)
    save_local_value(target / "config.js", f"const priceWatchKey = {json.dumps(key)};")
    save_local_value(key_path, key)
    return target


COMMANDS = [
    {"command": "start", "description": "Главное меню"},
    {"command": "list", "description": "Мои товары"},
    {"command": "add", "description": "Добавить товар"},
    {"command": "feedback", "description": "Написать администратору"},
    {"command": "help", "description": "Как это работает"},
    {"command": "privacy", "description": "Политика конфиденциальности"},
    {"command": "deletedata", "description": "Удалить мои данные"},
]


def backup_database(target):
    source = DATA_DIR / "prices.sqlite3"
    if not source.is_file():
        raise RuntimeError(f"База не найдена: {source}")
    target = Path(target)
    if target.is_dir() or not target.suffix:
        target.mkdir(parents=True, exist_ok=True)
        target = target / f"prices-{datetime.fromtimestamp(now(), MOSCOW):%Y-%m-%d-%H%M}.sqlite3"
    reader = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    writer = sqlite3.connect(target)
    try:
        reader.backup(writer)
    finally:
        writer.close()
        reader.close()
    return target


def restore_database(source):
    source = Path(source)
    reader = sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro", uri=True)
    try:
        if reader.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Файл копии повреждён.")
        if not reader.execute("SELECT 1 FROM sqlite_master WHERE name = 'products'").fetchone():
            raise RuntimeError("Это не база бота: нет таблицы товаров.")
        database = DATA_DIR / "prices.sqlite3"
        saved = None
        if database.is_file():
            saved = backup_database(DATA_DIR / "backups" / "before-restore")
        writer = sqlite3.connect(database)
        try:
            reader.backup(writer)
        finally:
            writer.close()
    finally:
        reader.close()
    return saved


async def start(sources, *, replace_token=False, public=False, admin_chat_id=None):
    token_path = DATA_DIR / "telegram.token"
    token, remember = read_token(token_path, replace_token=replace_token)
    if not TOKEN_PATTERN.fullmatch(token):
        raise RuntimeError("Проверьте формат токена от @BotFather.")
    telegram = Telegram(token)
    try:
        me = await telegram.call("getMe")
    except TelegramError as error:
        if error.code in {401, 404}:
            raise RuntimeError("Telegram отклонил токен. Получите новый у @BotFather и запустите start.cmd --replace-token.") from None
        raise RuntimeError("Не удалось подключиться к Telegram Bot API.") from None
    tracker = Tracker(DATA_DIR / "prices.sqlite3")
    try:
        existing_bot = tracker.get_setting("bot_id")
        if existing_bot and existing_bot != str(me["id"]):
            raise RuntimeError("Эта папка данных привязана к другому боту. Для нового задайте отдельную PRICE_BOT_DATA.")
        if remember:
            save_local_value(token_path, token)
        tracker.set_setting("bot_id", me["id"])
        try:
            await telegram.call("setMyCommands", commands=COMMANDS)
        except TelegramError:
            LOGGER.warning("Не удалось обновить меню команд Telegram")
        bot = Bot(telegram, tracker, sources, public=public, admin_chat_id=admin_chat_id,
                  backup_dir=DATA_DIR / "backups" / "daily")
        if bot.admin:
            try:
                await telegram.call("setMyCommands", commands=[*COMMANDS, {"command": "admin", "description": "Админка"}],
                                    scope={"type": "chat", "chat_id": bot.admin})
            except TelegramError:
                LOGGER.warning("Не удалось добавить команду админки")
        bridge = None if public else sources.chrome_bridge
        if bridge is not None:
            loop = asyncio.get_running_loop()

            def browser_connected():
                tracker.schedule_browser_check(now(), include_ozon=sys.platform != "win32" or bool(sources.apify_token))
                bot.wake_checks.set()
                LOGGER.info("Расширение Chrome подключилось")

            try:
                bridge.start(lambda: loop.call_soon_threadsafe(browser_connected))
            except OSError:
                bridge = None
                LOGGER.warning("Не удалось открыть локальный канал для расширения Chrome")
        print(f"Бот @{me['username']} запущен. Интервал проверки — {CHECK_INTERVAL // 3600} часа.", flush=True)
        if bot.pairing:
            print(f"Откройте ссылку подключения и нажмите Start:\nhttps://t.me/{me['username']}?start={bot.pairing}", flush=True)
        try:
            await bot.run()
        except* TelegramError as errors:
            if any(error.code == 409 for error in errors.exceptions):
                print("Telegram сообщает о другом экземпляре бота или активном webhook.", file=sys.stderr)
            else:
                print("Telegram прервал подключение. Проверьте токен и перезапустите бота.", file=sys.stderr)
            raise SystemExit(1)
        finally:
            if bridge is not None:
                bridge.close()
    finally:
        tracker.close()


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Монитор цен Ozon, Wildberries, Яндекс Маркета и DNS для Telegram")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--probe", nargs="*", metavar="URL", help="Проверить цены без запуска Telegram")
    modes.add_argument("--setup-prices", action="store_true", help="Настроить дополнительный источник цен Apify")
    modes.add_argument("--setup-wb-browser", action="store_true", help="Подключить отдельный браузер для цен Wildberries")
    modes.add_argument("--setup-wbcon", metavar="АРТИКУЛ", help="Подключить мониторинг WBCON для товара Wildberries")
    modes.add_argument("--prepare-chrome", action="store_true", help="Подготовить локальное расширение Chrome")
    modes.add_argument("--replace-token", action="store_true", help="Ввести новый токен Telegram и запустить бот")
    modes.add_argument("--backup", metavar="ПУТЬ", help="Сохранить копию базы в файл или папку (можно на ходу)")
    modes.add_argument("--restore", metavar="ФАЙЛ", help="Восстановить базу из копии (бот должен быть остановлен)")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if arguments.backup:
        try:
            print(f"Копия базы сохранена: {backup_database(arguments.backup)}", flush=True)
        except (OSError, sqlite3.Error, RuntimeError) as error:
            print(f"Не удалось сохранить копию: {error}", file=sys.stderr)
            return 1
        return 0
    if arguments.restore:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            with single_instance(DATA_DIR / "runtime.lock"):
                saved = restore_database(arguments.restore)
        except (OSError, sqlite3.Error, RuntimeError) as error:
            print(f"Не удалось восстановить базу: {error}", file=sys.stderr)
            return 1
        print("База восстановлена." + (f" Прежняя база сохранена в {saved}" if saved else ""), flush=True)
        return 0
    public_setting = os.environ.get("PRICE_BOT_PUBLIC", "0")
    if public_setting not in {"0", "1"}:
        parser.error("PRICE_BOT_PUBLIC должен быть равен 0 или 1")
    public = public_setting == "1"
    admin_chat = os.environ.get("PRICE_BOT_ADMIN_CHAT_ID", "").strip()
    if admin_chat and not re.fullmatch(r"[1-9][0-9]{0,15}", admin_chat):
        parser.error("PRICE_BOT_ADMIN_CHAT_ID должен быть числовым ID личного чата")
    wb_destination = os.environ.get("WB_DESTINATION", "-1257786")
    if not re.fullmatch(r"-?[0-9]{1,12}", wb_destination):
        parser.error("WB_DESTINATION должен быть числовым кодом региона Wildberries")
    price_token_path = DATA_DIR / "apify.token"
    wbcon_path = DATA_DIR / "wbcon.json"
    wbcon = Wbcon(os.environ.get("WBCON_API_KEY", "").strip() or None)
    try:
        wbcon_items = load_wbcon_items(wbcon_path)
    except (OSError, ValueError):
        print("Не удалось прочитать локальные настройки WBCON.", file=sys.stderr)
        return 1
    if arguments.setup_wbcon:
        value = arguments.setup_wbcon.strip()
        url = f"https://www.wildberries.ru/catalog/{value}/detail.aspx" if re.fullmatch(r"[0-9]{1,15}", value) else value
        product = product_from_url(url)
        if not product or product.market != "wb":
            parser.error("Укажите числовой артикул или прямую ссылку Wildberries.")
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            with single_instance(DATA_DIR / "runtime.lock"):
                config = wbcon.register(product.sku)
                items = [item for item in wbcon_items if item["sku"] != product.sku]
                save_local_value(wbcon_path, json.dumps([*items, config], ensure_ascii=False))
                database = DATA_DIR / "prices.sqlite3"
                if database.is_file():
                    tracker = Tracker(database)
                    try:
                        tracker.schedule_product(product.market, product.sku)
                    finally:
                        tracker.close()
        except (SourceError, RuntimeError, OSError) as error:
            print(str(error), file=sys.stderr)
            return 1
        expiry = f" · пробный доступ до {moment(config['expires'])}" if config["expires"] is not None else ""
        print(f"WBCON подключён для артикула {product.sku}{expiry}.", flush=True)
        return 0
    if arguments.setup_prices:
        if not sys.stdin.isatty():
            parser.error("Для настройки источника запустите команду в терминале.")
        print("Apify — дополнительный источник. Запросы могут расходовать ваш баланс. Ввод токена скрыт.", flush=True)
        token = getpass.getpass("Токен Apify: ").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,}", token):
            parser.error("Проверьте формат токена Apify.")
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            with single_instance(DATA_DIR / "runtime.lock"):
                descriptor = os.open(price_token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(token + "\n")
        except (RuntimeError, OSError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print("Источник Apify подключится при следующем запуске.", flush=True)
        return 0
    browser_marker = DATA_DIR / "wb-browser.enabled"
    browser_profile = DATA_DIR / "wb-browser-profile"
    bridge_key = DATA_DIR / "chrome-bridge.key"
    if arguments.prepare_chrome:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            with single_instance(DATA_DIR / "runtime.lock"):
                path = prepare_chrome_extension(bridge_key)
        except (OSError, RuntimeError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print(f"Папка расширения Chrome готова. Откройте chrome://extensions и выберите эту папку: \n{path}", flush=True)
        return 0
    if arguments.setup_wb_browser:
        if not sys.stdin.isatty():
            parser.error("Для настройки браузера запустите команду в терминале.")
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            with single_instance(DATA_DIR / "runtime.lock"):
                setup_wb_browser(browser_profile)
                browser_marker.touch()
        except (SourceError, RuntimeError, OSError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print("Профиль Wildberries подключится при следующем запуске.", flush=True)
        return 0
    server_url = os.environ.get("PRICE_SOURCE_URL", "").strip()
    server_token = os.environ.get("PRICE_SOURCE_TOKEN", "").strip()
    server_source = None
    if server_url or server_token:
        try:
            server_source = ServerPriceSource(server_url, server_token,
                                              os.environ.get("PRICE_SOURCE_REGION", "Москва").strip(), CHECK_INTERVAL)
        except ValueError as error:
            parser.error(str(error))
    if public and server_source is None and not (sys.platform == "win32" and find_spec("playwright")):
        parser.error("Для PRICE_BOT_PUBLIC=1 нужен серверный источник цен (PRICE_SOURCE_URL и PRICE_SOURCE_TOKEN) "
                     "или Windows с Microsoft Edge и Playwright.")
    bridge = None
    if bridge_key.is_file() and server_source is None:
        if arguments.probe is not None:
            print("Для проверки из Chrome откройте карточку товара в Telegram и нажмите «Проверить».")
            return 0
        key = bridge_key.read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{40,80}", key):
            print("Ключ расширения Chrome повреждён. Проверьте локальные данные подключения.", file=sys.stderr)
            return 1
        bridge = ChromePriceBridge(key)
    # Wildberries and DNS reject direct requests (HTTP 403/498/401), so on Windows they are read in Edge by default.
    edge_ready = sys.platform == "win32" and find_spec("playwright") is not None
    wb_browser_ready = browser_marker.is_file() or edge_ready
    sources = Marketplaces(wb_destination, apify_token(price_token_path), os.environ.get("OZON_CITY", "Москва"),
                           browser_profile if wb_browser_ready else None, wbcon, wbcon_items, CHECK_INTERVAL,
                           chrome_bridge=bridge, server_source=server_source,
                           dns_profile=DATA_DIR / "dns-browser-profile" if edge_ready else None)
    if arguments.probe is not None:
        failed = False
        for url in arguments.probe or EXAMPLE_LINKS:
            product = product_from_url(url)
            if not product:
                print("Нужна прямая ссылка на карточку Ozon, Wildberries, Яндекс Маркета или DNS", file=sys.stderr)
                failed = True
                continue
            try:
                quote = sources.get(product)
            except SourceError as error:
                print(f"{MARKET_NAMES[product.market]} · {product.sku} — {error}")
                failed = True
            else:
                print(f"{MARKET_NAMES[product.market]} · {quote.title or product.sku}")
                prices = (quote.cents, quote.wallet_cents, quote.reported_cents)
                if not any(price is not None for price in prices):
                    print("Недоступен для заказа")
                else:
                    for kind, price in zip(DISPLAY_KINDS, prices):
                        if kind == "reported" and price is None or kind == "wallet" and kind not in price_kinds(
                                product.market):
                            continue
                        amount = money(price) if price is not None else "цена не подтверждена"
                        print(f"{price_label(product.market, kind)} · {amount}")
        return int(failed)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        with single_instance(DATA_DIR / "runtime.lock"):
            asyncio.run(start(sources, replace_token=arguments.replace_token, public=public,
                              admin_chat_id=int(admin_chat) if admin_chat else None))
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
