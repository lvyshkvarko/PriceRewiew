import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
from math import ceil
from pathlib import Path
from threading import Lock
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps


class SourceError(Exception):
    def __init__(self, message, *, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Product:
    market: str
    sku: str
    url: str


@dataclass(frozen=True)
class Quote:
    title: str | None
    cents: int | None
    basis: str
    wallet_cents: int | None = None
    wallet_basis: str | None = None
    reported_cents: int | None = None
    observed_at: int | None = None
    image_url: str | None = None


MARKET_NAMES = {"ozon": "Ozon", "wb": "Wildberries", "yandex": "Яндекс Маркет", "dns": "DNS"}
DNS_HOSTS = {"dns-shop.ru", "www.dns-shop.ru"}
OZON_HOSTS = {"ozon.ru", "www.ozon.ru"}
WBCON_URL = "https://mprice.wbcon.ru"
WBCON_TRIAL_SECONDS = 3 * 24 * 60 * 60
EXAMPLE_LINKS = (
    "https://www.ozon.ru/product/naruchnye-chasy-model-t-800-sv-g-oled-watch-"
    "tselnometallicheskie-s-zelenym-oled-displeem-6012068722/",
    "https://www.wildberries.ru/catalog/263033606/detail.aspx",
)


def product_from_url(value):
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or url.username is not None or url.port is not None:
            return None
        path = unquote(url.path)
    except ValueError:
        return None
    if url.hostname in OZON_HOSTS:
        match = re.fullmatch(r"/product/(?:([a-zA-Z0-9_.-]{1,250})-)?([0-9]{1,15})/?", path)
        if match:
            slug, sku = match.groups()
            segment = f"{slug}-{sku}" if slug else sku
            return Product("ozon", sku, f"https://www.ozon.ru/product/{segment}/")
    if url.hostname in {"wildberries.ru", "www.wildberries.ru"}:
        match = re.fullmatch(r"/catalog/([0-9]{1,15})/detail\.aspx/?", path)
        if match:
            sku = match[1]
            return Product("wb", sku, f"https://www.wildberries.ru/catalog/{sku}/detail.aspx")
    if url.hostname == "market.yandex.ru":
        match = re.fullmatch(r"/card/(?:[A-Za-z0-9_.-]{1,250}/)?([0-9]{1,18})/?", path)
        if match:
            offers = parse_qs(url.query, keep_blank_values=True).get("do-waremd5", [])
            if offers and (len(offers) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", offers[0])):
                return None
            query = f"?do-waremd5={offers[0]}" if offers else ""
            return Product("yandex", match[1], f"https://market.yandex.ru{path.rstrip('/')}{query}")
    if url.hostname in DNS_HOSTS:
        match = re.fullmatch(r"/product/([0-9a-f]{16})/(?:([a-z0-9-]{1,250})/?)?", path)
        if match:
            code, slug = match.groups()
            return Product("dns", code, f"https://www.dns-shop.ru/product/{code}/{slug + '/' if slug else ''}")
    return None


def ozon_short_url(value):
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if (url.scheme in {"http", "https"} and url.netloc.lower() in OZON_HOSTS
            and re.fullmatch(r"/t/[A-Za-z0-9_-]{1,64}/?", url.path)):
        return f"https://{url.netloc.lower()}{url.path}"
    return None


class ManualRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_ozon_short_url(url):
    opener = build_opener(ManualRedirects())
    for _ in range(3):
        url = ozon_short_url(url)
        if not url:
            return None
        request = Request(url, headers={"User-Agent": "PriceWatchBot/1.0"})
        try:
            with opener.open(request, timeout=5):
                return None
        except HTTPError as error:
            with error:
                location = error.headers.get("Location") if error.code in {301, 302, 303, 307, 308} else None
            if not location:
                return None
            try:
                url = urljoin(url, location)
            except ValueError:
                return None
        except (OSError, ValueError):
            return None
        product = product_from_url(url)
        if product and product.market == "ozon":
            return product
    return None


def products_in_message(message):
    body = message.get("text") or message.get("caption", "")
    entities = message.get("entities") or message.get("caption_entities", [])
    links = re.findall(r'https?://[^\s<>\[\]\"\\]+', body, flags=re.IGNORECASE)
    links.extend(entity["url"] for entity in entities if entity.get("type") == "text_link")
    products = {}
    shorts = {}
    for link in links:
        link = link.rstrip(".,;!?)}»")
        product = product_from_url(link)
        if not product and (short := ozon_short_url(link)):
            if short not in shorts:
                shorts[short] = resolve_ozon_short_url(short)
            product = shorts[short]
        if product:
            products[(product.market, product.sku)] = product
    return list(products.values()), sum(product is None for product in shorts.values())


def rubles_to_cents(value):
    if type(value) not in {str, int, float, Decimal}:
        return None
    value = re.sub(r"\s+", "", str(value)).removesuffix("₽").replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", value):
        return None
    try:
        cents = int(Decimal(value) * 100)
    except InvalidOperation:
        return None
    return cents if cents > 0 else None


class SafeRedirects(HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self, allow=True):
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        original, target = urlsplit(req.full_url), urlsplit(newurl)
        if (not self.allow or target.scheme != "https" or target.netloc != original.netloc
                or req.get_header("Authorization") or req.get_header("X-api-key")
                or "__rr" in parse_qs(target.query, keep_blank_values=True)):
            raise SourceError("Сайт перенаправил запрос вместо выдачи цены")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def retry_delay(value):
    if not value:
        return 0
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        return max(0, ceil(date.timestamp() - time())) if date.tzinfo is not None else 0
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def fetch(url, *, timeout=12, data=None, headers=None, binary=False, limit=12 * 1024 * 1024):
    request = Request(url, data=data, headers={
        "User-Agent": "PriceWatchBot/1.0", "Accept-Language": "ru-RU,ru;q=0.9", **(headers or {}),
    })
    try:
        with build_opener(SafeRedirects()).open(request, timeout=timeout) as response:
            body = response.read(limit + 1)
            if len(body) > limit:
                raise SourceError("Сайт прислал слишком большой ответ")
            if binary:
                return body, response.url
            return body.decode(response.headers.get_content_charset() or "utf-8", errors="replace"), response.url
    except HTTPError as error:
        delay = retry_delay(error.headers.get("Retry-After")) if error.code in {429, 503} and error.headers else 0
        raise SourceError(f"Сайт вернул HTTP {error.code}", retry_after=delay) from None
    except (URLError, OSError):
        raise SourceError("Сайт недоступен по сети") from None


def json_object(raw):
    try:
        return json.loads(raw, parse_float=Decimal) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return None


def as_dict(value):
    return value if isinstance(value, dict) else {}


def clean_title(value):
    return " ".join(value.split())[:240] or None if isinstance(value, str) else None


def product_image_url(value, product):
    if not isinstance(value, str) or len(value) > 1200:
        return None
    try:
        url = urlsplit(value)
        if url.scheme != "https" or url.username is not None or url.port is not None:
            return None
    except ValueError:
        return None
    host = url.hostname or ""
    if product.market == "wb":
        return value if (re.fullmatch(r"basket-[0-9]{2,3}\.wbbasket\.ru", host)
                         and re.search(rf"/{product.sku}/images/", url.path)) else None
    if product.market == "yandex":
        return value if host == "avatars.mds.yandex.net" and url.path.startswith("/get-mpic/") else None
    if product.market == "dns":
        return value if host == "c.dns-shop.ru" and url.path.startswith("/thumb/") else None
    return value if host == "ir.ozone.ru" or re.fullmatch(r"cdn[0-9]{1,3}\.ozone\.ru", host) else None


def provider_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return int(parsed.timestamp()) if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


class ServerPriceSource:
    def __init__(self, endpoint, token, region, max_age):
        try:
            url = urlsplit(endpoint)
            if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
                raise ValueError()
            url.port
        except ValueError:
            raise ValueError("PRICE_SOURCE_URL должен быть HTTPS-адресом без логина, параметров и фрагмента") from None
        if not token or not token.isascii() or any(character.isspace() for character in token):
            raise ValueError("Укажите ключ серверного источника в PRICE_SOURCE_TOKEN")
        if not region:
            raise ValueError("Укажите регион витрины в PRICE_SOURCE_REGION")
        self.endpoint = endpoint
        self.token = token
        self.region = region
        self.max_age = max_age
        self.source_id = sha256(f"{endpoint}|{region}".encode()).hexdigest()[:12]

    def quote(self, product):
        body = json.dumps({
            "market": product.market, "sku": product.sku, "product_url": product.url,
            "region": self.region, "currency": "RUB",
        }).encode()
        raw, _ = fetch(self.endpoint, timeout=20, limit=64 * 1024, data=body, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept": "application/json",
        })
        result = as_dict(json_object(raw))
        url = result.get("product_url")
        confirmed = product_from_url(url) if isinstance(url, str) else None
        if (not confirmed or (confirmed.market, confirmed.sku) != (product.market, product.sku)
                or urlsplit(confirmed.url).query != urlsplit(product.url).query
                or result.get("region") != self.region or result.get("currency") != "RUB"):
            raise SourceError("Серверный источник не подтвердил товар, регион или валюту")
        observed = provider_timestamp(result.get("observed_at"))
        timestamp = int(time())
        if observed is None or not timestamp - self.max_age <= observed <= timestamp + 60:
            raise SourceError("Серверный источник не подтвердил время свежего замера")
        available = result.get("available")
        regular, wallet = (result.get(key) for key in ("regular_kopecks", "wallet_kopecks"))
        if any(amount is not None and (type(amount) is not int or not 0 < amount < 10**11)
               for amount in (regular, wallet)):
            raise SourceError("Серверный источник передал некорректную сумму")
        if type(available) is not bool or available != (regular is not None or wallet is not None):
            raise SourceError("Серверный источник не подтвердил наличие и цену")
        return Quote(clean_title(result.get("title")), regular, f"{product.market}:server:{self.source_id}", wallet,
                     observed_at=min(observed, timestamp), image_url=product_image_url(result.get("image_url"), product))


class Wbcon:
    def __init__(self, token=None):
        self.token = token

    def request(self, item=None):
        path = "/v1/items" if self.token else "/api/items"
        headers = {"X-API-Key": self.token} if self.token else {}
        payload = None
        if item:
            headers["Content-Type"] = "application/json"
            payload = json.dumps({"marketplace": "wb", "article": item}).encode()
        try:
            body, _ = fetch(WBCON_URL + path, data=payload, headers=headers)
        except SourceError as error:
            raise SourceError(f"WBCON · {error}") from None
        response = json_object(body)
        if not isinstance(response, dict):
            raise SourceError("WBCON вернул ответ неизвестного формата")
        return response

    def find(self, sku, monitor_id=None):
        items = self.request().get("items", [])
        if not isinstance(items, list):
            raise SourceError("WBCON не вернул список товаров")
        for item in items:
            item = as_dict(item)
            if (item.get("marketplace") == "wb" and str(item.get("article")) == sku
                    and (monitor_id is None or item.get("id") == monitor_id)):
                return item
        return None

    def register(self, sku):
        existing = self.find(sku) if not self.token else None
        if existing is not None:
            created = provider_timestamp(existing.get("created_at"))
            expiry = (created + WBCON_TRIAL_SECONDS) if created is not None else None
            monitor_id = existing.get("id")
        else:
            added = self.request(sku)
            monitor_id = added.get("id") if added.get("ok") is True else None
            expiry = provider_timestamp(added.get("expires_at"))
        if type(monitor_id) is not int or monitor_id <= 0 or (not self.token and expiry is None):
            raise SourceError("WBCON не подтвердил добавление артикула или срок пробного доступа")
        return {"sku": sku, "id": monitor_id, "expires": expiry}

    def quote(self, config, max_age):
        timestamp = int(time())
        expiry = config.get("expires")
        if not self.token and (type(expiry) is not int or expiry <= timestamp):
            raise SourceError("Пробный доступ WBCON для этого товара завершился")
        item = self.find(config["sku"], config["id"])
        if not item:
            raise SourceError("WBCON не вернул этот артикул в списке отслеживания")
        price = rubles_to_cents(item.get("last_price"))
        observed = provider_timestamp(item.get("last_checked_at"))
        if price is None or observed is None or observed > timestamp + 60 or timestamp - observed > max_age:
            raise SourceError("WBCON пока не предоставил свежий замер цены")
        return Quote(clean_title(item.get("title")), None, "wb:wbcon", reported_cents=price, observed_at=observed)


def parse_wb(body, product, destination):
    payload = as_dict(json_object(body))
    products = payload.get("products", as_dict(payload.get("data")).get("products"))
    if not isinstance(products, list):
        raise SourceError("Wildberries изменил формат данных карточки")
    item = next((entry for entry in products if str(as_dict(entry).get("id")) == product.sku), None)
    if not item:
        raise SourceError("Wildberries не вернул карточку для выбранного региона")
    title, basis = clean_title(item.get("name")), f"wb:card:{destination}"
    if type(item.get("totalQuantity")) is int and item["totalQuantity"] == 0:
        return Quote(title, None, basis)
    prices = []
    for size in item.get("sizes") or []:
        size = as_dict(size)
        stocks = size.get("stocks") or []
        price = as_dict(size.get("price")).get("product")
        in_stock = any(type(as_dict(stock).get("qty")) is int and stock["qty"] > 0 for stock in stocks)
        if in_stock and type(price) is int and 0 < price <= 99_999_999_999:
            prices.append(price)
    if not prices:
        raise SourceError("Wildberries не подтвердил цену варианта в наличии")
    return Quote(title, min(prices), basis)


def parse_ozon(states, product):
    candidates = []
    title = None
    for key, raw in as_dict(states).items():
        if key.startswith("webProductHeading"):
            title = clean_title(as_dict(json_object(raw)).get("title")) or title
        if not key.startswith("webPrice"):
            continue
        state = as_dict(json_object(raw))
        link = state.get("link")
        product_id = parse_qs(urlsplit(link).query).get("product_id", [None])[0] if isinstance(link, str) else None
        if product_id == product.sku:
            candidates.append(state)
    if not candidates:
        raise SourceError("Ozon не вернул блок с ценой нужного товара")
    available = [state for state in candidates if state.get("isAvailable") is True]
    regular = confirmed_amount(state.get("price") for state in available)
    card = confirmed_amount(state.get("cardPrice") for state in available)
    if regular is not None or card is not None:
        return Quote(title, regular, "ozon:storefront", card)
    if all(state.get("isAvailable") is False for state in candidates):
        return Quote(title, None, "ozon:storefront")
    raise SourceError("Ozon не подтвердил обычную цену и наличие")


def get_windows_storefront_quote(product):
    worker = Path(__file__).with_name("webview_prices.py")
    env = os.environ.copy()
    for name in ("TELEGRAM_BOT_TOKEN", "PRICE_APIFY_TOKEN", "WBCON_API_KEY"):
        env.pop(name, None)
    try:
        result = subprocess.run([sys.executable, str(worker), product.url], env=env, timeout=50,
                                capture_output=True, encoding="utf-8", errors="replace", check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        data = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise SourceError(f"Встроенный браузер не успел получить цену · {MARKET_NAMES[product.market]}") from None
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise SourceError("Встроенный браузер Windows не запустился") from None
    if "error" in data:
        raise SourceError(data["error"])
    return Quote(**data["quote"])


class ProductMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.states = {}
        self.canonical = None
        self.image_url = None
        self.documents = []
        self.script = None
        self.wb_price_blocks = []
        self.price_block = None
        self.price_tags = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "application/ld+json":
            self.script = []
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href")
        if tag == "meta" and attrs.get("property") == "og:image":
            self.image_url = attrs.get("content")
        key = (attrs.get("id") or "").removeprefix("state-")
        if key.startswith(("webPrice", "webProductHeading")) and attrs.get("data-state"):
            self.states[key] = attrs["data-state"]
        if self.price_block is None and "priceblock" in (attrs.get("class") or "").lower():
            self.price_block = []
        if self.price_block is not None:
            if tag in {"div", "p", "section", "li", "br", "button"}:
                self.price_block.append("\n")
            if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                           "source", "track", "wbr"}:
                self.price_tags.append(tag)

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        if self.price_block is not None and not {"del", "s", "strike", "script", "style"}.intersection(self.price_tags):
            self.price_block.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            self.documents.append(json_object("".join(self.script)))
            self.script = None
        if self.price_block is not None and tag in self.price_tags:
            while self.price_tags.pop() != tag:
                pass
            self.price_block.append("\n" if tag in {"div", "p", "section", "li", "button"} else " ")
            if not self.price_tags:
                self.wb_price_blocks.append("".join(self.price_block))
                self.price_block = None


def schema_products(data):
    if isinstance(data, list):
        for element in data:
            yield from schema_products(element)
    if isinstance(data, dict):
        types = data.get("@type")
        if types == "Product" or isinstance(types, list) and "Product" in types:
            yield data
        if "@graph" in data:
            yield from schema_products(data["@graph"])


WALLET_LABEL = r"с\s+(?:оплатой\s+)?(?:WB\s+)?кошельком"
REGULAR_LABEL = r"без\s+(?:оплаты\s+)?(?:WB\s+)?кошелька"
WB_LABELS = {"regular": REGULAR_LABEL, "wallet": WALLET_LABEL}
PRICE_TEXT = r"[0-9](?:[0-9 ]*[0-9])?(?:[,.][0-9]{1,2})?\s*₽"


def confirmed_amount(values):
    prices = {price for value in values if (price := rubles_to_cents(value)) is not None}
    return prices.pop() if len(prices) == 1 else None


def wb_labelled_prices(blocks):
    collected = {kind: [] for kind in WB_LABELS}
    for block in blocks:
        lines = [" ".join(line.split()) for line in block.splitlines() if line.strip()]
        inline = {kind: [] for kind in WB_LABELS}
        before = {kind: [] for kind in WB_LABELS}
        after = {kind: [] for kind in WB_LABELS}
        for kind, label in WB_LABELS.items():
            for index, line in enumerate(lines):
                match = re.fullmatch(rf"(?:цена )?{label}\s*[:—–-]?\s*({PRICE_TEXT})", line, re.IGNORECASE)
                match = match or re.fullmatch(rf"({PRICE_TEXT})\s+{label}", line, re.IGNORECASE)
                if match:
                    inline[kind].append(match[1])
                elif re.fullmatch(rf"(?:цена )?{label}\s*[:—–-]?", line, re.IGNORECASE):
                    if index and re.fullmatch(PRICE_TEXT, lines[index - 1]):
                        before[kind].append(lines[index - 1])
                    if index + 1 < len(lines) and re.fullmatch(PRICE_TEXT, lines[index + 1]):
                        after[kind].append(lines[index + 1])
        before_count, after_count = sum(map(bool, before.values())), sum(map(bool, after.values()))
        for kind in WB_LABELS:
            if inline[kind]:
                collected[kind].extend(inline[kind])
            elif before_count > after_count:
                collected[kind].extend(before[kind])
            elif after_count > before_count:
                collected[kind].extend(after[kind])
            else:
                collected[kind].extend(before[kind] + after[kind])
    return confirmed_amount(collected["regular"]), confirmed_amount(collected["wallet"])


def parse_wb_markup(markup, product):
    canonical = product_from_url(markup.canonical or "")
    for item in schema_products(markup.documents):
        if str(item.get("sku")) != product.sku and (
            item.get("sku") is not None or not canonical or canonical.sku != product.sku
        ):
            continue
        offers = item.get("offers")
        offers = offers if isinstance(offers, list) else [offers]
        states = []
        for offer in offers:
            offer = as_dict(offer)
            state = str(offer.get("availability", "")).rsplit("/", 1)[-1]
            states.append(state)
        title = clean_title(item.get("name"))
        if states and all(state in {"OutOfStock", "SoldOut", "Discontinued"} for state in states):
            return Quote(title, None, "wb:labelled-storefront")
        regular, wallet = wb_labelled_prices(markup.wb_price_blocks)
        if (regular or wallet) and any(state in {"InStock", "LimitedAvailability"} for state in states):
            return Quote(title, regular, "wb:labelled-storefront", wallet)
    raise SourceError("На витрине Wildberries нет подтверждённой цены")


class Marketplaces:
    def __init__(self, wb_destination="-1257786", apify_token=None, ozon_city="Москва", wb_profile=None,
                 wbcon=None, wbcon_items=(), wbcon_max_age=7200, chrome_bridge=None, server_source=None,
                 dns_profile=None):
        self.wb_destination = wb_destination
        self.apify_token = apify_token
        self.ozon_city = ozon_city
        self.wb_profile = wb_profile
        self.wb_baskets = None
        self.wbcon = wbcon
        self.wbcon_items = {item["sku"]: item for item in wbcon_items}
        self.wbcon_max_age = wbcon_max_age
        self.chrome_bridge = chrome_bridge
        self.server_source = server_source
        self.dns_profile = dns_profile

    def wb_catalog_root(self, product):
        if self.wb_baskets is None:
            body, _ = fetch("https://cdn.wbbasket.ru/api/v3/upstreams", timeout=8)
            routes = as_dict(as_dict(json_object(body)).get("origin")).get("mediabasket_route_map", [])
            self.wb_baskets = [entry for route in routes if as_dict(route).get("method") == "range"
                               for entry in route.get("hosts", []) if isinstance(entry, dict)] or None
        sku = int(product.sku)
        volume, part = sku // 100000, sku // 1000
        for entry in self.wb_baskets or []:
            lower, upper, host = (entry.get(key) for key in ("vol_range_from", "vol_range_to", "host"))
            if not isinstance(lower, int) or not isinstance(upper, int) or not lower <= volume <= upper:
                continue
            if not isinstance(host, str) or not re.fullmatch(r"basket-[0-9]{2,3}\.wbbasket\.ru", host):
                continue
            return f"https://{host}/vol{volume}/part{part}/{sku}"
        return None

    def get_title(self, product):
        if product.market == "wb" and (root := self.wb_catalog_root(product)):
            body, _ = fetch(f"{root}/info/ru/card.json", timeout=8)
            card = as_dict(json_object(body))
            if str(card.get("nm_id")) == product.sku:
                return clean_title(card.get("imt_name"))
        return None

    def get_product_photo(self, product, saved_url=None):
        url = product_image_url(saved_url, product)
        if product.market == "wb" and url is None:
            root = self.wb_catalog_root(product)
            url = f"{root}/images/big/1.webp" if root else None
        if product.market == "ozon" and url is None:
            url = product_image_url(self.get_product_markup(product, timeout=6).image_url, product)
        if url is None:
            return None
        body, _ = fetch(url, timeout=6, binary=True, limit=5 * 1024 * 1024)
        try:
            with Image.open(BytesIO(body), formats=["WEBP", "JPEG", "PNG"]) as photo:
                if photo.width * photo.height > 25_000_000:
                    return None
                image = ImageOps.exif_transpose(photo)
                image.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
                output = BytesIO()
                image.convert("RGB").save(output, format="JPEG", quality=87, optimize=True)
                return output.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise SourceError("Магазин вернул неподдерживаемое изображение товара") from None

    def get(self, product):
        if self.server_source is not None:
            return self.server_source.quote(product)
        if product.market == "dns":
            if self.dns_profile is None:
                raise SourceError("Для проверки DNS нужен Microsoft Edge и Playwright на Windows")
            return dns_browser_quote(product, self.dns_profile)
        if product.market == "yandex":
            if sys.platform != "win32":
                raise SourceError("Для проверки Яндекс Маркета нужен встроенный браузер Windows")
            return get_windows_storefront_quote(product)
        if product.market == "ozon" and sys.platform == "win32" and not self.apify_token:
            try:
                return get_windows_storefront_quote(product)
            except SourceError as browser_error:
                try:
                    return self.get_network_quote(product)
                except SourceError:
                    raise browser_error from None
        if self.chrome_bridge is not None:
            try:
                return self.chrome_bridge.get(product)
            except SourceError as browser_error:
                try:
                    return self.get_alternate(product)
                except SourceError as other_error:
                    raise SourceError(f"{other_error}. {browser_error}") from None
        return self.get_alternate(product)

    def get_alternate(self, product):
        config = self.wbcon_items.get(product.sku) if product.market == "wb" else None
        if config is None:
            return self.get_storefront(product)
        try:
            return self.get_storefront(product)
        except SourceError as storefront_error:
            try:
                return self.wbcon.quote(config, self.wbcon_max_age)
            except SourceError as provider_error:
                raise SourceError(f"{storefront_error}. {provider_error}") from None

    def get_storefront(self, product):
        if product.market == "wb" and self.wb_profile is not None:
            try:
                browser_quote = wb_browser_quote(product, self.wb_profile)
            except SourceError as browser_error:
                try:
                    return self.get_network_quote(product)
                except SourceError as error:
                    raise SourceError(f"{browser_error}. {error}") from None
            if browser_quote.cents is None or browser_quote.wallet_cents is None:
                try:
                    network_quote = self.get_network_quote(product)
                except SourceError:
                    return browser_quote
                if browser_quote.cents is None and network_quote.cents is not None:
                    return replace(network_quote, wallet_cents=browser_quote.wallet_cents,
                                   wallet_basis=browser_quote.wallet_basis or browser_quote.basis)
                if browser_quote.wallet_cents is None and network_quote.wallet_cents is not None:
                    return replace(browser_quote, wallet_cents=network_quote.wallet_cents,
                                   wallet_basis=network_quote.wallet_basis or network_quote.basis)
            return browser_quote
        return self.get_network_quote(product)

    def get_network_quote(self, product):
        if self.apify_token:
            quote = self.get_apify(product)
            return self.with_wb_wallet(product, quote) if product.market == "wb" else quote
        if product.market == "wb":
            query = urlencode({"appType": 1, "curr": "rub", "dest": self.wb_destination,
                               "locale": "ru", "spp": 30, "nm": product.sku})
            try:
                body, _ = fetch(f"https://card.wb.ru/cards/v4/detail?{query}")
                quote = parse_wb(body, product, self.wb_destination)
            except SourceError as error:
                if self.wb_destination != "-1257786":
                    raise
                first_error = error
            else:
                return self.with_wb_wallet(product, quote)
        else:
            query = urlencode({"url": urlsplit(product.url).path})
            try:
                body, _ = fetch(f"https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2?{query}")
                return parse_ozon(as_dict(json_object(body)).get("widgetStates"), product)
            except SourceError as error:
                first_error = error
        try:
            return self.get_markup_quote(product)
        except SourceError as error:
            if str(error) == str(first_error):
                raise error from None
            raise SourceError(f"{first_error}. {error}") from None

    def with_wb_wallet(self, product, quote):
        if quote.cents is not None and quote.wallet_cents is None and self.wb_destination == "-1257786":
            try:
                markup = self.get_markup_quote(product)
            except SourceError:
                pass
            else:
                return replace(quote, wallet_cents=markup.wallet_cents, wallet_basis=markup.basis)
        return quote

    def get_product_markup(self, product, *, timeout=12):
        body, final_url = fetch(product.url, timeout=timeout)
        final_product = product_from_url(final_url)
        if not final_product or (final_product.market, final_product.sku) != (product.market, product.sku):
            raise SourceError("Сайт открыл другую карточку")
        markup = ProductMarkup()
        markup.feed(body)
        return markup

    def get_markup_quote(self, product):
        markup = self.get_product_markup(product)
        if product.market == "wb":
            return parse_wb_markup(markup, product)
        return replace(parse_ozon(markup.states, product), image_url=product_image_url(markup.image_url, product))

    def get_apify(self, product):
        if product.market == "ozon":
            actor = "sleepmodesystems~ozon-scraper"
            payload = {"startUrls": [product.url], "storefront": "ru", "deliveryCity": self.ozon_city, "maxItems": 1}
            basis, id_field, title_field = f"ozon:apify:{self.ozon_city.casefold()}", "sku", "title"
        else:
            actor = "automation-lab~wildberries-scraper"
            payload = {"productIds": [product.sku], "dest": int(self.wb_destination), "maxItems": 1,
                       "includeDetails": False, "includePriceHistory": False, "includeReviews": False}
            basis, id_field, title_field = f"wb:apify:{self.wb_destination}", "nmId", "name"
        url = (f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
               "?timeout=180&maxItems=1&maxTotalChargeUsd=0.03")
        try:
            body, _ = fetch(url, timeout=195, data=json.dumps(payload).encode(), headers={
                "Authorization": f"Bearer {self.apify_token}", "Content-Type": "application/json",
            })
        except SourceError as error:
            raise SourceError(f"Источник Apify недоступен. {error}") from None
        rows = json_object(body)
        if isinstance(rows, list):
            for row in rows:
                row = as_dict(row)
                if str(row.get(id_field)) != product.sku or row.get("currency") != "RUB":
                    continue
                if product.market == "wb" and str(row.get("dest")) != self.wb_destination:
                    continue
                title = clean_title(row.get(title_field))
                images = row.get("images")
                image_url = product_image_url(images[0], product) if isinstance(images, list) and images else None
                if row.get("inStock") is False:
                    return Quote(title, None, basis, image_url=image_url)
                if product.market == "wb":
                    prices = [rubles_to_cents(size.get("price")) for size in map(as_dict, row.get("sizes") or [])
                              if type(size.get("quantity")) is int and size["quantity"] > 0]
                    price = min((price for price in prices if price is not None), default=None)
                    wallet = None
                else:
                    price = rubles_to_cents(row.get("price"))
                    wallet = rubles_to_cents(row.get("cardPrice"))
                if row.get("inStock") is True and (price or wallet):
                    return Quote(title, price, basis, wallet, image_url=image_url)
        raise SourceError("Источник Apify не подтвердил цену и наличие")


def load_playwright():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise SourceError("Для браузерного источника нужен Playwright и Chromium") from None
    return Error, sync_playwright


WB_BROWSER_LOCK = Lock()
# Wildberries answers headless browsers with an endless HTTP 498 anti-bot challenge, so the page is opened in a
# regular window placed off-screen. Microsoft Edge ships with Windows, so no separate Chromium download is needed.
WB_BROWSER_ARGS = ["--window-position=-32000,-32000", "--window-size=1280,900"]
# DNS (Qrator) answers HTTP 403 to a browser that announces automation, so the flags are hidden for every store.
STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]
WB_PAGE_DATA = """() => {
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    const texts = selector => [...document.querySelectorAll(selector)].filter(visible).map(el => el.innerText.trim());
    const buttons = [...document.querySelectorAll('button')].filter(el => visible(el) && !el.disabled);
    return {
        url: location.href,
        regular: texts('[data-testid="product-price-final"], ins[class*="priceBlockFinalPrice"]'),
        wallet: texts('[data-testid="product-price-wallet"], button[class*="priceBlockWalletPrice"]'),
        buy: buttons.some(el => /^(add-to-basket-button|buy-now-button)$/.test(el.dataset.testid || '')
            || /^(Купить(?: сейчас)?|(?:Добавить )?в корзину)$/i.test(el.innerText.trim())),
        soldOut: texts('[class*="soldOut" i], [class*="outOfStock" i], [data-testid*="sold-out" i]').length > 0
            || /(?:^|\\n)\\s*(?:Нет в наличии|Товар закончился|Распродано)\\s*(?:\\n|$)/i.test(
                document.querySelector('[class*="productPage" i], main')?.innerText ?? ''),
        title: document.title,
        name: document.querySelector('meta[property="og:title"]')?.content,
        image: document.querySelector('meta[property="og:image"]')?.content,
    };
}"""


def wb_page_quote(data, product):
    opened = product_from_url(str(data.get("url") or ""))
    if not opened or (opened.market, opened.sku) != (product.market, product.sku):
        raise SourceError("Браузер открыл другую карточку Wildberries")
    # Until the storefront renders the card, the page keeps the generic Wildberries title.
    page_title = str(data.get("title") or "")
    title = None
    if re.search(rf"\s{product.sku}\s+купить\s", page_title):
        title = clean_title(data.get("name")) or clean_title(re.split(rf"\s+{product.sku}\s+купить\s", page_title)[0])
    image = product_image_url(str(data.get("image") or "").split("?")[0], product)
    regular, wallet = (confirmed_amount(data.get(kind) or []) for kind in ("regular", "wallet"))
    if data.get("buy") is True and (regular is not None or wallet is not None):
        return Quote(title, regular, "wb:browser", wallet, image_url=image)
    if data.get("buy") is not True and data.get("soldOut") is True:
        return Quote(title, None, "wb:browser", image_url=image)
    return None


def launch_wb_context(session, profile, error_type, *, visible=False):
    options = {"headless": False, "locale": "ru-RU", "ignore_default_args": ["--enable-automation"],
               "args": STEALTH_ARGS + ([] if visible else WB_BROWSER_ARGS)}
    try:
        return session.chromium.launch_persistent_context(str(profile), channel="msedge", **options)
    except error_type:
        return session.chromium.launch_persistent_context(str(profile), **options)


def setup_wb_browser(profile):
    error_type, playwright = load_playwright()
    try:
        with playwright() as session:
            context = launch_wb_context(session, profile, error_type, visible=True)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(EXAMPLE_LINKS[1], wait_until="domcontentloaded", timeout=25000)
                input("В открывшемся браузере войдите в Wildberries и выберите свой ПВЗ. Затем нажмите Enter здесь.\n")
            finally:
                context.close()
    except error_type:
        raise SourceError("Не удалось открыть отдельный профиль браузера для Wildberries") from None


def wb_browser_quote(product, profile, *, timeout=40):
    error_type, playwright = load_playwright()
    with WB_BROWSER_LOCK:
        try:
            with playwright() as session:
                context = launch_wb_context(session, profile, error_type)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(product.url, wait_until="domcontentloaded", timeout=30000)
                    deadline = monotonic() + timeout
                    partial = None
                    while monotonic() < deadline:
                        try:
                            quote = wb_page_quote(page.evaluate(WB_PAGE_DATA), product)
                        except error_type:
                            quote = None  # The anti-bot challenge reloads the page while it runs.
                        except SourceError:
                            if "/catalog/" in page.url:
                                raise
                            quote = None
                        # The card renders the regular price, the wallet price and the title separately: give
                        # the rest a few seconds to appear before accepting an incomplete reading.
                        prices = (quote.cents, quote.wallet_cents) if quote is not None else ()
                        if any(price is not None for price in prices) and (
                                quote.title is None or None in prices):
                            partial = (partial[0] if partial else monotonic() + 6, quote)
                            quote = quote if monotonic() > partial[0] else None
                        if quote is not None:
                            return quote
                        page.wait_for_timeout(700)
                    if partial:
                        return partial[1]
                    raise SourceError("Браузер не дождался цены на карточке Wildberries")
                finally:
                    context.close()
        except error_type:
            raise SourceError("Браузер не смог прочитать цену Wildberries") from None


DNS_PAGE_DATA = """() => {
    const products = [];
    const collect = data => {
        if (Array.isArray(data)) return data.forEach(collect);
        if (!data || typeof data !== 'object') return;
        const types = [].concat(data['@type'] || []);
        if (types.includes('Product')) products.push(data);
        if (data['@graph']) collect(data['@graph']);
    };
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
        try { collect(JSON.parse(script.textContent)); } catch (error) { /* unrelated or broken block */ }
    }
    const product = products.find(item => item.offers) || {};
    const offers = [].concat(product.offers || []);
    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    // The crossed-out previous price is a child element: keep only the block's own text.
    const current = [...document.querySelectorAll('.product-buy__price')].filter(visible).map(el =>
        [...el.childNodes].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join('').trim());
    return {
        url: location.href,
        canonical: document.querySelector('link[rel="canonical"]')?.href || product.offers?.url,
        name: product.name || document.querySelector('h1')?.innerText,
        code: product.sku,
        availability: offers.map(offer => String(offer.availability || '').split('/').pop()),
        listed: offers.map(offer => offer.price),
        currency: offers.map(offer => offer.priceCurrency),
        current,
        buy: [...document.querySelectorAll('button')].some(el => visible(el) && !el.disabled
            && /^(Купить|В корзину)$/i.test(el.innerText.trim())),
        image: [].concat(product.image || [])[0] || document.querySelector('meta[property="og:image"]')?.content,
    };
}"""


def dns_page_quote(data, product):
    opened = product_from_url(str(data.get("url") or ""))
    if not opened or (opened.market, opened.sku) != (product.market, product.sku):
        raise SourceError("Браузер открыл другую карточку DNS")
    states = data.get("availability") or []
    if not states:
        return None  # The structured data appears after the anti-bot check.
    title = clean_title(data.get("name"))
    image = product_image_url(data.get("image"), product)
    if all(state in {"OutOfStock", "SoldOut", "Discontinued"} for state in states):
        return Quote(title, None, "dns:browser", image_url=image)
    if any(currency not in {"RUB", None} for currency in data.get("currency") or []):
        raise SourceError("DNS показал цену не в рублях")
    current = confirmed_amount(data.get("current") or [])
    listed = confirmed_amount(data.get("listed") or [])
    price = current if current is not None else listed
    if price is None or not any(state in {"InStock", "LimitedAvailability", "PreOrder", "BackOrder"} for state in states):
        return None
    return Quote(title, price, "dns:browser", image_url=image)


def dns_browser_quote(product, profile, *, timeout=40):
    error_type, playwright = load_playwright()
    with WB_BROWSER_LOCK:
        try:
            with playwright() as session:
                context = launch_wb_context(session, profile, error_type)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(product.url, wait_until="domcontentloaded", timeout=30000)
                    deadline = monotonic() + timeout
                    while monotonic() < deadline:
                        try:
                            data = page.evaluate(DNS_PAGE_DATA)
                        except error_type:
                            data = None  # The anti-bot check reloads the page while it runs.
                        if data and "/product/" in str(data.get("url")):
                            quote = dns_page_quote(data, product)
                            if quote is not None:
                                return quote
                        page.wait_for_timeout(700)
                    raise SourceError("Браузер не дождался цены на карточке DNS")
                finally:
                    context.close()
        except error_type:
            raise SourceError("Браузер не смог прочитать цену DNS") from None
