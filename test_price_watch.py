import asyncio
import json
import re
import shutil
import sqlite3
import tempfile
import unittest
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from html import unescape
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from datetime import datetime

from bot import Bot, Telegram, TelegramError, now, when
from chrome_bridge import ChromePriceBridge
from sources import (
    EXAMPLE_LINKS, Marketplaces, ProductMarkup, Quote, ServerPriceSource, SourceError, Wbcon, parse_ozon, parse_wb,
    parse_wb_markup, product_from_url, products_in_message, resolve_ozon_short_url, rubles_to_cents, wb_page_quote,
    Product, dns_page_quote,
)
from tracker import CHECK_INTERVAL, GRAPH_WINDOW, MOSCOW, Tracker, moment
from webview_prices import quote_from_page


OZON, WB = (product_from_url(link) for link in EXAMPLE_LINKS)
YANDEX_URL = "https://market.yandex.ru/card/naruchnyye-chasy-casio-ae-1500wh-8b/103505257810?do-waremd5=LLjIG8eBOvO8V0mzsR1Rsw"
YANDEX = product_from_url(YANDEX_URL)
DNS_URL = "https://www.dns-shop.ru/product/00eb38374882ed20/61-smartfon-apple-iphone-15-128-gb-cernyj/"
DNS = product_from_url(DNS_URL)


class PriceSourcesTest(unittest.TestCase):
    def test_server_source_preserves_retry_after_from_rate_limit_and_unavailable_responses(self):
        endpoint = "https://prices.example.org/quote"
        source = ServerPriceSource(endpoint, "test-key", "Москва", CHECK_INTERVAL)
        cases = (
            (429, "900", 900),
            (503, "Sun, 13 Dec 2026 09:15:00 GMT", 900),
            (503, "Sun, 13 Dec 2026 08:59:59 GMT", 0),
            (503, "позже", 0),
            (403, "900", 0),
        )
        with patch("sources.time", return_value=1797152400), patch("sources.build_opener") as opener:
            for code, raw, expected in cases:
                with self.subTest(code=code, header=raw), self.assertRaises(SourceError) as error:
                    headers = Message()
                    headers["Retry-After"] = raw
                    opener.return_value.open.side_effect = HTTPError(endpoint, code, "error", headers, BytesIO())
                    source.quote(WB)
                self.assertEqual(error.exception.retry_after, expected)

    def test_server_source_checks_offer_date_and_payment_fields(self):
        url = "https://prices.example.org/lookup"
        source = ServerPriceSource(url, "test-key", "Москва", CHECK_INTERVAL)
        row = {
            "product_url": YANDEX.url, "region": "Москва", "currency": "RUB", "available": True,
            "observed_at": "2026-12-13T12:00:00+03:00", "regular_kopecks": 353200, "wallet_kopecks": 342600,
        }
        timestamp = 1797152400
        with patch("sources.time", return_value=timestamp), patch("sources.fetch") as fetch:
            fetch.return_value = json.dumps(row), url
            quote = source.quote(YANDEX)
            self.assertEqual((quote.cents, quote.wallet_cents, quote.observed_at), (353200, 342600, timestamp))
            self.assertEqual(json.loads(fetch.call_args.kwargs["data"]), {
                "product_url": YANDEX.url, "market": "yandex", "sku": YANDEX.sku,
                "region": "Москва", "currency": "RUB",
            })
            for invalid in (
                {"product_url": YANDEX.url.split("?")[0]},
                {"observed_at": "2026-12-13T08:00:00+03:00"},
                {"wallet_kopecks": True},
                {"available": False},
                {"region": "Казань"},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(SourceError):
                    fetch.return_value = json.dumps(row | invalid), url
                    source.quote(YANDEX)
            fetch.return_value = json.dumps(row | {"wallet_kopecks": None}), url
            self.assertIsNone(source.quote(YANDEX).wallet_cents)

    def test_links_are_deduplicated_and_tracking_parameters_removed(self):
        message = {"text": f"Опции\n{OZON.url}?__rr=1&utm_source=x\n{WB.url}?targetUrl=SN.",
                   "entities": [{"type": "text_link", "url": OZON.url}]}
        self.assertEqual(products_in_message(message), ([OZON, WB], 0))
        self.assertIsNone(product_from_url("https://www.ozon.ru.attacker.invalid/product/6012068722/"))
        self.assertIsNone(product_from_url("https://other.invalid@www.ozon.ru/product/6012068722/"))
        self.assertIsNone(rubles_to_cents("1.500.000"))
        self.assertEqual(rubles_to_cents("4 990,05 ₽"), 499005)

    def test_dns_links_keep_the_product_code_and_drop_parameters(self):
        self.assertEqual(DNS, Product("dns", "00eb38374882ed20", DNS_URL))
        self.assertEqual(product_from_url(f"https://dns-shop.ru/product/00eb38374882ed20/?utm_source=x"),
                         Product("dns", "00eb38374882ed20", "https://www.dns-shop.ru/product/00eb38374882ed20/"))
        self.assertIsNone(product_from_url("https://www.dns-shop.ru/product/analog/00eb38374882ed20/x/"))
        self.assertIsNone(product_from_url("https://www.dns-shop.ru.attacker.invalid/product/00eb38374882ed20/x/"))

    def test_dns_price_comes_from_the_card_and_out_of_stock_has_no_price(self):
        page = {"url": DNS_URL + "?p=1", "name": "Смартфон Apple iPhone 15", "availability": ["InStock"],
                "listed": [62999], "currency": ["RUB"], "current": ["62\xa0999\xa0₽"], "buy": True,
                "image": "https://c.dns-shop.ru/thumb/st1/fit/300/300/a/b.jpg"}
        self.assertEqual(dns_page_quote(page, DNS), Quote("Смартфон Apple iPhone 15", 6299900, "dns:browser",
                                                         image_url="https://c.dns-shop.ru/thumb/st1/fit/300/300/a/b.jpg"))
        self.assertEqual(dns_page_quote({**page, "current": ["59 999 ₽"]}, DNS).cents, 5999900)
        self.assertEqual(dns_page_quote({**page, "current": []}, DNS).cents, 6299900)
        self.assertIsNone(dns_page_quote({**page, "availability": []}, DNS))
        self.assertIsNone(dns_page_quote({**page, "image": "https://other.invalid/x.jpg"}, DNS).image_url)
        self.assertEqual(dns_page_quote({**page, "availability": ["OutOfStock"]}, DNS).cents, None)
        with self.assertRaises(SourceError):
            dns_page_quote({**page, "currency": ["USD"]}, DNS)
        with self.assertRaises(SourceError):
            dns_page_quote({**page, "url": "https://www.dns-shop.ru/product/1111111111111111/x/"}, DNS)

    def test_short_ozon_link_stops_on_the_product_redirect(self):
        short = "https://ozon.ru/t/MCdWGSp"
        redirect = Message()
        redirect["Location"] = f"{OZON.url}?utm_source=share"
        with patch("sources.build_opener") as opener:
            request = opener.return_value.open
            request.side_effect = HTTPError(short, 301, "Moved", redirect, BytesIO())
            self.assertEqual(resolve_ozon_short_url(short), OZON)
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0].full_url, short)
        redirect.replace_header("Location", "https://www.ozon.ru.example.invalid/t/MCdWGSp")
        with patch("sources.build_opener") as opener:
            request = opener.return_value.open
            request.side_effect = HTTPError(short, 301, "Moved", redirect, BytesIO())
            self.assertIsNone(resolve_ozon_short_url(short))
            request.assert_called_once()

    def test_ozon_discount_fields_and_other_product_are_ignored(self):
        key = "webPrice-1-default-1"
        state = {"isAvailable": True, "price": "2 816 ₽", "cardPrice": "2 432 ₽", "originalPrice": "9 000 ₽",
                 "link": "/modal/price?product_id=6012068722"}
        data = {key: json.dumps(state), "webProductHeading-1": {"title": "Часы OLED"}}
        self.assertEqual(parse_ozon(data, OZON), Quote("Часы OLED", 281600, "ozon:storefront", 243200))
        with self.assertRaises(SourceError):
            parse_ozon(data, product_from_url("https://www.ozon.ru/product/1/"))
        state["price"] = ""
        self.assertEqual(parse_ozon({key: state}, OZON), Quote(None, None, "ozon:storefront", 243200))
        state["isAvailable"] = False
        self.assertIsNone(parse_ozon({key: state}, OZON).cents)

    def test_windows_ozon_uses_the_public_storefront_without_the_extension(self):
        data = {"url": f"{OZON.url}?__rr=1", "title": "Часы OLED",
                "image": "https://cdn1.ozone.ru/s3/multimedia-img/product.jpg",
                "states": {"webPrice-1": {"isAvailable": True, "price": "7 922 ₽", "cardPrice": "7 130 ₽",
                                          "link": f"/modal/pdpListOfBanks?product_id={OZON.sku}"}}}
        quote = quote_from_page(data, OZON)
        self.assertEqual((quote.title, quote.cents, quote.wallet_cents, quote.image_url),
                         ("Часы OLED", 792200, 713000, data["image"]))
        with self.assertRaises(SourceError):
            quote_from_page({**data, "url": "https://www.ozon.ru/product/1/"}, OZON)
        source = Marketplaces(chrome_bridge=object())
        with patch("sources.sys.platform", "win32"), patch("sources.get_windows_storefront_quote", return_value=quote) as browser:
            self.assertEqual(source.get(OZON), quote)
            browser.assert_called_once_with(OZON)
        with (patch("sources.sys.platform", "win32"), patch("sources.get_windows_storefront_quote", side_effect=SourceError("Ozon")),
              patch.object(source, "get_network_quote", return_value=quote) as direct):
            self.assertEqual(source.get(OZON), quote)
            direct.assert_called_once_with(OZON)

    def test_yandex_market_prices_match_the_selected_offer_and_exclude_the_old_price(self):
        product = product_from_url(f"{YANDEX_URL}&nid=51960073&ogV=419&bnplSelectedPlan=6")
        self.assertEqual(product, YANDEX)
        self.assertEqual(product.url, YANDEX_URL)
        offer = YANDEX_URL.split("do-waremd5=")[1]
        data = {"url": YANDEX_URL, "card": 103505257810, "offer": offer, "ware": offer, "stock": 1,
                "current": "2 811 ₽", "payLabel": True, "base": 10826, "title": "Наручные часы Collection",
                "brand": "CASIO", "model": "AE-1500WH-8B", "image": "https://avatars.mds.yandex.net/get-mpic/1/product/orig",
                "prices": [{"priceType": "yaBank", "priceValue": 2811}, {"priceType": "withDiscount", "priceValue": 2991}]}
        quote = quote_from_page(data, product)
        self.assertEqual((quote.cents, quote.wallet_cents), (299100, 281100))
        self.assertEqual(quote.title, "CASIO · Наручные часы Collection · AE-1500WH-8B")
        self.assertEqual(quote.image_url, data["image"])
        self.assertIsNone(quote_from_page({**data, "prices": []}, product).cents)
        with self.assertRaises(SourceError):
            quote_from_page({**data, "offer": "another-seller", "ware": "another-seller"}, product)

    def test_wb_picks_in_stock_price_in_kopecks(self):
        item = {"id": 263033606, "name": "Кресло", "totalQuantity": 5, "sizes": [
            {"price": {"product": 50}, "stocks": [{"qty": 0}]},
            {"price": {"product": 100005, "basic": 312000}, "stocks": [{"qty": 2}]},
            {"price": {"product": 150000}, "stocks": [{"qty": 3}]},
        ]}
        self.assertEqual(parse_wb({"products": [item]}, WB, "-1"), Quote("Кресло", 100005, "wb:card:-1"))
        with self.assertRaises(SourceError):
            parse_wb({"products": []}, WB, "-1")
        item["totalQuantity"] = 0
        self.assertIsNone(parse_wb({"data": {"products": [item]}}, WB, "-1").cents)

    def test_wb_markup_requires_identified_payment_prices(self):
        markup = ProductMarkup()
        markup.feed(f'<link rel="canonical" href="{WB.url}">'
                    '<script type="application/ld+json">'
                    '{"@graph":[{"@type":"Product","sku":"1","offers":{"price":1}},'
                    '{"@type":"Product","name":"Кресло","sku":"263033606","offers":'
                    '{"availability":"https://schema.org/InStock","priceCurrency":"RUB","price":10281}}]}'
                    '</script>')
        with self.assertRaises(SourceError):
            parse_wb_markup(markup, WB)
        markup.feed('<div class="priceBlock_A">'
                    '<div>10 002 ₽</div><div>С WB Кошельком</div>'
                    '<div>10 281 ₽</div><div>Без WB Кошелька</div>'
                    '<div><del>51 000 ₽</del></div></div>')
        self.assertEqual(parse_wb_markup(markup, WB), Quote("Кресло", 1028100, "wb:labelled-storefront", 1000200))
        with self.assertRaises(SourceError):
            parse_wb_markup(markup, product_from_url("https://www.wildberries.ru/catalog/2/detail.aspx"))

    def test_wb_browser_reads_prices_marked_by_test_ids(self):
        page = {"url": WB.url, "regular": ["10\xa0103\xa0₽"], "wallet": ["9 799 ₽", "9\xa0799\xa0₽"], "buy": True,
                "soldOut": False, "name": "Компьютерное кресло, Imba",
                "title": "Компьютерное кресло Imba 263033606 купить за 10 103 ₽ в интернет‑магазине Wildberries",
                "image": "https://basket-17.wbbasket.ru/vol2630/part263033/263033606/images/big/1.webp?picsUpdate=28"}
        self.assertEqual(wb_page_quote(page, WB), Quote(
            "Компьютерное кресло, Imba", 1010300, "wb:browser", 979900,
            image_url="https://basket-17.wbbasket.ru/vol2630/part263033/263033606/images/big/1.webp"))
        generic = {**page, "title": "Интернет‑магазин Wildberries", "name": "Интернет‑магазин Wildberries"}
        self.assertIsNone(wb_page_quote(generic, WB).title)
        self.assertIsNone(wb_page_quote({**page, "regular": [], "wallet": []}, WB))
        self.assertIsNone(wb_page_quote({**page, "regular": ["10 103 ₽", "9 000 ₽"], "wallet": []}, WB))
        self.assertIsNone(wb_page_quote({**page, "buy": False}, WB))
        self.assertEqual(wb_page_quote({**page, "buy": False, "soldOut": True, "regular": [], "wallet": []}, WB).cents,
                         None)
        with self.assertRaises(SourceError):
            wb_page_quote({**page, "url": "https://www.wildberries.ru/catalog/2/detail.aspx"}, WB)

    def test_optional_provider_preserves_price_basis_and_limits_requested_items(self):
        source = Marketplaces(apify_token="fake-test-token")
        responses = [
            json.dumps([{"sku": OZON.sku, "title": "Часы", "price": 1900, "cardPrice": 1700,
                         "inStock": True, "currency": "RUB"}]),
            json.dumps([{"nmId": int(WB.sku), "name": "Кресло", "price": 1, "inStock": True,
                         "currency": "RUB", "dest": -1257786,
                         "sizes": [{"price": 111, "quantity": 0}, {"price": 10000, "quantity": 1}]}]),
        ]
        with patch("sources.fetch", side_effect=[(response, "") for response in responses]) as fetch:
            self.assertEqual(source.get_apify(OZON), Quote("Часы", 190000, "ozon:apify:москва", 170000))
            self.assertEqual(source.get_apify(WB), Quote("Кресло", 1000000, "wb:apify:-1257786"))
        for call in fetch.call_args_list:
            self.assertEqual(json.loads(call.kwargs["data"])["maxItems"], 1)
            self.assertIn("maxTotalChargeUsd=", call.args[0])

    def test_wb_title_is_loaded_from_public_catalog_without_a_price(self):
        routes = {"origin": {"mediabasket_route_map": [{"method": "range", "hosts": [
            {"vol_range_from": 2500, "vol_range_to": 2750, "host": "basket-15.wbbasket.ru"},
        ]}]}}
        card = {"nm_id": int(WB.sku), "imt_name": "Компьютерное кресло"}
        with patch("sources.fetch", side_effect=[(json.dumps(routes), ""), (json.dumps(card), "")]) as fetch:
            self.assertEqual(Marketplaces().get_title(WB), "Компьютерное кресло")
            self.assertIn(f"/vol2630/part263033/{WB.sku}/info/ru/card.json", fetch.call_args.args[0])

    def test_wildberries_tries_another_source_when_chrome_is_disconnected(self):
        bridge = Mock()
        bridge.get.side_effect = SourceError("Chrome отключён")
        source = Marketplaces(chrome_bridge=bridge)
        quote = Quote("Кресло", 1028100, "wb:storefront")
        with patch.object(source, "get_storefront", return_value=quote) as storefront:
            self.assertEqual(source.get(WB), quote)
            storefront.assert_called_once_with(WB)

    def test_wbcon_requires_a_fresh_matching_dated_snapshot(self):
        config = {"sku": "1066328854", "id": 7, "expires": 1797300000}
        row = {"id": 7, "article": "1066328854", "marketplace": "wb", "title": "Адаптер",
               "last_price": 847, "last_checked_at": "2026-12-12T13:46:12+00:00"}
        provider = Wbcon()
        with patch.object(provider, "request", return_value={"items": [row]}), patch("sources.time") as clock:
            clock.return_value = 1797084000
            quote = provider.quote(config, CHECK_INTERVAL)
            self.assertEqual((quote.cents, quote.wallet_cents, quote.reported_cents), (None, None, 84700))
            self.assertEqual(quote.observed_at, 1797083172)
            with self.assertRaisesRegex(SourceError, "не вернул этот артикул"):
                provider.quote({**config, "id": 8}, CHECK_INTERVAL)
            clock.return_value = 1797091000
            with self.assertRaisesRegex(SourceError, "свежий замер"):
                provider.quote(config, CHECK_INTERVAL)
            clock.return_value = config["expires"]
            with self.assertRaisesRegex(SourceError, "завершился"):
                provider.quote(config, CHECK_INTERVAL)


class TrackingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "prices.sqlite3"
        self.tracker = Tracker(self.path)
        self.start = 1797000000
        self.product_id, _ = self.tracker.add(WB, self.start)

    def tearDown(self):
        self.tracker.close()
        self.directory.cleanup()

    def test_schedule_outage_and_price_notifications_survive_restart(self):
        tracker, product_id = self.tracker, self.product_id
        tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1"), self.start)
        self.assertIsNone(tracker.due(self.start + CHECK_INTERVAL - 1))
        self.assertEqual(tracker.due(self.start + CHECK_INTERVAL)["id"], product_id)
        tracker.record_error(product_id, "HTTP 403", self.start + CHECK_INTERVAL)
        self.assertEqual(tracker.latest(product_id)["cents"], 1000000)
        self.assertIsNone(tracker.next_notification())
        tracker.set_target(product_id, 980000, self.start + CHECK_INTERVAL)
        tracker.record(product_id, Quote("Кресло", 950000, "wb:card:-1"), self.start + 2 * CHECK_INTERVAL)
        tracker.close()
        self.tracker = tracker = Tracker(self.path)
        notification = tracker.next_notification()
        self.assertIn("Цена снизилась", notification["message"])
        self.assertIn("Можно покупать", notification["message"])
        tracker.notification_sent(notification["id"])
        tracker.record(product_id, Quote("Кресло", 950000, "wb:card:-1"), self.start + 3 * CHECK_INTERVAL)
        self.assertIsNone(tracker.next_notification())
        tracker.record(product_id, Quote("Кресло", 990000, "wb:card:-1"), self.start + 4 * CHECK_INTERVAL)
        self.assertIn("Цена выросла", tracker.next_notification()["message"])

    def test_buy_signal_uses_median_only_after_enough_history(self):
        tracker, product_id = self.tracker, self.product_id
        for period in range(6):
            tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1"), self.start + period * CHECK_INTERVAL)
        tracker.record(product_id, Quote("Кресло", 900000, "wb:card:-1"), self.start + 6 * CHECK_INTERVAL)
        self.assertNotIn("Можно покупать", tracker.next_notification()["message"])
        tracker.notification_sent(tracker.next_notification()["id"])
        tracker.record(product_id, Quote("Кресло", 900000, "wb:card:-1"), self.start + 12 * CHECK_INTERVAL)
        self.assertIn("на 10% ниже медианы", tracker.next_notification()["message"])
        tracker.notification_sent(tracker.next_notification()["id"])
        tracker.record(product_id, Quote("Кресло", 500000, "wb:storefront"), self.start + 13 * CHECK_INTERVAL)
        self.assertIsNone(tracker.next_notification())
        self.assertIsNone(tracker.product(product_id)["signal"])

    def test_wallet_change_and_signal_are_independent_and_missing_price_is_stale(self):
        tracker, product_id = self.tracker, self.product_id
        tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1", 980000, "wb:browser"), self.start)
        self.assertIsNone(tracker.next_notification())
        tracker.set_target(product_id, 950000, self.start)
        tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1", 930000, "wb:browser"),
                       self.start + CHECK_INTERVAL)
        event = tracker.next_notification()
        self.assertIn("Цена снизилась · С WB Кошельком", event["message"])
        self.assertIn("Можно покупать · С WB Кошельком", event["message"])
        self.assertNotIn("Без WB Кошелька", event["message"])
        tracker.notification_sent(event["id"])
        tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1"), self.start + 2 * CHECK_INTERVAL)
        self.assertEqual(tracker.latest(product_id, "wallet")["cents"], 930000)
        self.assertFalse(tracker.product(product_id)["wallet_current"])
        self.assertIsNone(tracker.next_notification())
        tracker.record(product_id, Quote("Кресло", 1000000, "wb:card:-1", 930000, "wb:browser"),
                       self.start + 3 * CHECK_INTERVAL)
        self.assertIsNone(tracker.next_notification())
        regular = tracker.history(product_id, "wb:card:-1", self.start)
        wallet = tracker.history(product_id, "wb:browser", self.start, kind="wallet")
        self.assertEqual([row["cents"] for row in regular], [1000000] * 4)
        self.assertEqual([row["cents"] for row in wallet], [980000, 930000, 930000])

    def test_mute_suppresses_queued_and_new_alerts_for_one_product(self):
        tracker, product_id = self.tracker, self.product_id
        other, _ = tracker.add(OZON, self.start)
        for watched in (product_id, other):
            tracker.record(watched, Quote("Товар", 10000, "store"), self.start)
            tracker.record(watched, Quote("Товар", 9000, "store"), self.start + CHECK_INTERVAL)
        tracker.set_notifications(product_id, False)
        event = tracker.next_notification()
        self.assertEqual(event["product"], other)
        tracker.notification_sent(event["id"])
        tracker.record(product_id, Quote("Товар", 8000, "store"), self.start + 2 * CHECK_INTERVAL)
        self.assertEqual(tracker.latest(product_id)["cents"], 8000)
        self.assertIsNone(tracker.next_notification())
        tracker.set_notifications(product_id, True)
        tracker.record(product_id, Quote("Товар", 7500, "store"), self.start + 3 * CHECK_INTERVAL)
        self.assertEqual(tracker.next_notification()["product"], product_id)

    def test_wbcon_same_snapshot_is_kept_once_and_real_change_is_notified(self):
        tracker, product_id = self.tracker, self.product_id
        tracker.set_target(product_id, 100000, self.start)
        snapshot = Quote("Кресло", None, "wb:wbcon", reported_cents=84700, observed_at=self.start)
        tracker.record(product_id, snapshot, self.start + 600)
        tracker.record(product_id, snapshot, self.start + 900)
        self.assertEqual(len(tracker.history(product_id, "wb:wbcon", self.start, kind="reported")), 1)
        self.assertIsNone(tracker.latest(product_id))
        self.assertIsNone(tracker.next_notification())
        self.assertTrue(tracker.product(product_id)["reported_current"])
        changed = Quote("Кресло", None, "wb:wbcon", reported_cents=82500, observed_at=self.start + 950)
        tracker.record(product_id, changed, self.start + 1000)
        alert = tracker.next_notification()["message"]
        self.assertIn("Цена снизилась · Цена WBCON", alert)
        self.assertNotIn("Можно покупать", alert)

    def test_previous_database_is_migrated_without_relabelling_an_ambiguous_price(self):
        path = Path(self.directory.name) / "legacy.sqlite3"
        with sqlite3.connect(path) as legacy:
            legacy.executescript("""
                CREATE TABLE products (
                    id INTEGER PRIMARY KEY, market TEXT, sku TEXT, url TEXT, title TEXT, target INTEGER, state TEXT,
                    error TEXT, basis TEXT, signal TEXT, signal_note TEXT, last_attempt INTEGER, next_check INTEGER
                );
                CREATE TABLE samples (id INTEGER PRIMARY KEY, product INTEGER, stamp INTEGER, cents INTEGER, basis TEXT);
                INSERT INTO products (id, market, sku, state, basis, last_attempt, next_check) VALUES
                    (1, 'ozon', '1', 'ok', 'ozon:storefront', 1000, 8200),
                    (2, 'wb', '2', 'ok', 'wb:storefront', 1000, 8200);
                INSERT INTO samples VALUES (1, 1, 1000, 10000, 'ozon:storefront'), (2, 2, 1000, 9800, 'wb:storefront');
            """)
        legacy.close()
        tracker = Tracker(path)
        try:
            self.assertEqual(tracker.latest(1)["cents"], 10000)
            self.assertTrue(tracker.product(1)["regular_current"])
            self.assertIsNone(tracker.latest(1, "wallet"))
            self.assertIsNone(tracker.latest(2))
            self.assertEqual(tracker.latest(2, "unclassified")["cents"], 9800)
            self.assertEqual(tracker.product(2)["state"], "waiting")
        finally:
            tracker.close()


class FakeTelegram:
    def __init__(self):
        self.calls = []

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        return True


class ChromeBridgeTest(unittest.TestCase):
    def test_local_bridge_authenticates_polls_and_matches_the_product(self):
        bridge = ChromePriceBridge("test-key", port=0)
        connections = []
        bridge.start(lambda: connections.append(True))
        self.addCleanup(bridge.close)
        base = f"http://127.0.0.1:{bridge.port}"

        def request(path, *, data=None, key="test-key", origin=None):
            headers = {"Authorization": f"Bearer {key}"}
            if origin:
                headers["Origin"] = origin
            payload = json.dumps(data).encode() if data is not None else None
            with urlopen(Request(base + path, data=payload, headers=headers), timeout=2) as response:
                return json.load(response)

        with self.assertRaises(HTTPError) as auth:
            request("/jobs", key="wrong-key")
        self.assertEqual(auth.exception.code, 403)
        with self.assertRaises(HTTPError) as origin:
            request("/jobs", origin="https://www.wildberries.ru")
        self.assertEqual(origin.exception.code, 403)
        self.assertEqual(request("/connection"), {"available": True})
        self.assertEqual(connections, [])
        with self.assertRaises(SourceError):
            bridge.get(WB, timeout=0)
        self.assertEqual(request("/jobs"), {"jobs": []})
        self.assertEqual(connections, [True])
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(bridge.get, WB, timeout=3)
            jobs = []
            for _ in range(10):
                jobs = request("/jobs")["jobs"]
                if jobs:
                    break
            self.assertEqual(jobs[0]["sku"], WB.sku)
            request(f"/jobs/{jobs[0]['id']}", data={"url": WB.url, "title": "Кресло", "regular": "847 ₽",
                                                 "wallet": "821 ₽", "available": True})
            self.assertEqual(result.result(timeout=3), Quote("Кресло", 84700, "wb:local-chrome", 82100))


class FakeMarketplaces:
    def __init__(self):
        self.wb_prices = deque([(1100000, 1090000), (990000, 960000)])

    def get(self, product):
        if product.market == "wb":
            regular, wallet = self.wb_prices.popleft()
            return Quote("Кресло Imba", regular, "wb:card:-1257786", wallet, "wb:labelled-storefront")
        raise SourceError("Сайт вернул HTTP 403")

    def get_title(self, product):
        return "Подтверждённое название" if product.market == "wb" else None

    def get_product_photo(self, product, saved_url=None):
        return None


class BotFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_server_pause_survives_restart_and_blocks_checks_of_other_products(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        telegram = FakeTelegram()
        sources = FakeMarketplaces()
        sources.server_source = ServerPriceSource("https://prices.example.org/quote", "test-key", "Москва", CHECK_INTERVAL)
        bot = Bot(telegram, tracker, sources, public=True, admin_chat_id=41)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        stamp = now()
        first, _ = tracker.add(WB, stamp, title="Кресло", chat_id=17)
        second, _ = tracker.add(OZON, stamp, title="Часы", chat_id=29)
        replies = [SourceError("Сайт вернул HTTP 503", retry_after=900), Quote("Часы", 249900, "ozon:server")]
        with patch.object(sources, "get", side_effect=replies) as get:
            with patch("bot.now", return_value=stamp), self.assertLogs("price-watch", level="WARNING"):
                await bot.check(first)
            restarted = Bot(telegram, tracker, sources, public=True, admin_chat_id=41)
            with patch("bot.now", return_value=stamp + 899):
                await restarted.check(second)
                await restarted.product_action(29, None, "check", second)
                get.assert_called_once_with(WB)
                self.assertIn(f"Источник попросил паузу до {when(stamp + 900)}", telegram.calls[-1][1]["text"])
            with patch("bot.now", return_value=stamp + 900):
                await restarted.check(second)
            self.assertEqual(get.call_count, 2)
        self.assertEqual(tracker.latest(second)["cents"], 249900)
        self.assertEqual(tracker.product(first)["next_check"], stamp + CHECK_INTERVAL)

    async def test_failed_shared_price_check_queues_one_alert_for_the_admin(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        telegram = FakeTelegram()
        sources = FakeMarketplaces()
        bot = Bot(telegram, tracker, sources, public=True, admin_chat_id=41)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        stamp = now()
        first, _ = tracker.add(WB, stamp, title="Кресло", chat_id=17)
        second, _ = tracker.add(WB, stamp, title="Кресло", chat_id=29)
        for product_id in (first, second):
            tracker.set_notifications(product_id, False)

        with patch.object(sources, "get", side_effect=SourceError("Сайт вернул HTTP 403")) as check:
            with self.assertLogs("price-watch", level="WARNING"):
                await bot.check(first)
            check.assert_called_once_with(WB)
        self.assertEqual(tracker.product(first)["state"], "error")
        self.assertEqual(tracker.product(second)["state"], "error")
        self.assertIsNone(tracker.next_notification())
        queued = tracker.next_notification(include_admin=True)
        self.assertTrue(queued["admin_alert"])
        tracker.set_notifications(first, False)
        self.assertEqual(tracker.next_notification(include_admin=True)["id"], queued["id"])

        sent = asyncio.Event()

        async def send(method, **payload):
            await telegram.call(method, **payload)
            sent.set()

        bot.telegram = Mock(call=send)
        delivery = asyncio.create_task(bot.deliver())
        self.addAsyncCleanup(self.cancel, delivery)
        await asyncio.wait_for(sent.wait(), timeout=2)
        self.assertIsNone(tracker.next_notification(include_admin=True))
        self.assertEqual(len(telegram.calls), 1)
        method, body = telegram.calls[0]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(body["chat_id"], 41)
        self.assertIn("Не удалось получить цену", body["text"])
        self.assertIn(f"Wildberries · <code>{WB.sku}</code>", body["text"])
        self.assertIn("HTTP 403", body["text"])
        self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["url"], WB.url)

    async def test_public_accounts_share_the_price_request_and_keep_their_settings_private(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        api = FakeTelegram()
        sources = FakeMarketplaces()
        bot = Bot(api, tracker, sources, public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        stamp = now()

        async def message(chat_id, body):
            await bot.handle_message({"chat": {"id": chat_id, "type": "private"}, "text": body})

        async def press(chat_id, data):
            await bot.handle_callback({"id": "test", "from": {"id": chat_id}, "data": data,
                                       "message": {"chat": {"id": chat_id, "type": "private"}, "message_id": 7}})

        for chat_id in (17, 29):
            await message(chat_id, "/start")
            await message(chat_id, WB.url)
        first, = tracker.page(0, 1, chat_id=17)
        second, = tracker.page(0, 1, chat_id=29)
        self.assertNotEqual(first["id"], second["id"])
        await press(29, f"delete:{first['id']}")
        self.assertIsNotNone(tracker.product(first["id"]))
        self.assertNotIn(f"item:{first['id']}", str(api.calls[-1]))
        await press(17, f"target:{first['id']}")
        await press(29, f"target:{second['id']}")
        await message(17, "10000")
        await message(29, "9000")
        self.assertEqual(tracker.product(first["id"])["target"], 1000000)
        self.assertEqual(tracker.product(second["id"])["target"], 900000)
        with patch.object(sources, "get", wraps=sources.get) as fetch:
            await bot.check(first["id"])
            fetch.assert_called_once_with(WB)
        for item in (first, second):
            self.assertEqual(tracker.latest(item["id"], "wallet")["cents"], 1090000)
        await press(29, f"mute:{second['id']}")
        with patch("bot.now", return_value=stamp + CHECK_INTERVAL + 5):
            await bot.check(first["id"])
            alert = tracker.next_notification()
            self.assertIn("Можно покупать", alert["message"])
            self.assertEqual(alert["chat_id"], 17)
            self.assertFalse(tracker.product(second["id"])["notifications_enabled"])

    async def test_public_delivery_continues_when_a_chat_has_blocked_the_bot(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        timestamp = now()
        for owner in (17, 29):
            item, _ = tracker.add(WB, timestamp, chat_id=owner)
            tracker.record(item, Quote("Кресло", 100000, "wb:server"), timestamp - 1)
            tracker.record(item, Quote("Кресло", 95000, "wb:server"), timestamp)
        delivered = asyncio.Event()

        async def send(method, **payload):
            if payload["chat_id"] == 17:
                raise TelegramError("blocked", 403)
            self.assertEqual(payload["chat_id"], 29)
            self.assertIn("Цена снизилась", payload["text"])
            delivered.set()

        bot = Bot(Mock(call=send), tracker, FakeMarketplaces(), public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        worker = asyncio.create_task(bot.deliver())
        self.addAsyncCleanup(self.cancel, worker)
        await asyncio.wait_for(delivered.wait(), timeout=2)
        self.assertIsNone(tracker.next_notification())

    async def test_first_check_replaces_the_acknowledgement_even_when_price_is_unavailable(self):
        class FirstCardTelegram(FakeTelegram):
            def __init__(self):
                super().__init__()
                self.card_received = asyncio.Event()

            async def call(self, method, **payload):
                await super().call(method, **payload)
                if method == "editMessageMedia":
                    self.card_received.set()
                return {"message_id": 42}

        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FirstCardTelegram()
        sources = FakeMarketplaces()
        bot = Bot(api, tracker, sources)
        await bot.handle_message({"chat": {"id": 17, "type": "private"}, "text": WB.url})
        item, = tracker.page(0, 1)
        self.assertEqual(item["first_card_message_id"], 42)
        self.assertIsNone(tracker.next_first_card())

        detail = "Сайт вернул HTTP 403. Сайт вернул HTTP 498. Откройте Chrome с расширением «Цены для Telegram»"
        with (patch.object(sources, "get", side_effect=SourceError(detail)),
              patch.object(sources, "get_product_photo", return_value=b"\xff\xd8-test-jpeg")):
            with self.assertLogs("price-watch", level="WARNING"):
                await bot.check(item["id"])
            delivery = asyncio.create_task(bot.deliver())
            self.addAsyncCleanup(self.cancel, delivery)
            await asyncio.wait_for(api.card_received.wait(), timeout=2)

        timer = [payload for method, payload in api.calls if method == "editMessageText"]
        self.assertTrue(timer and all(payload["message_id"] == 42 for payload in timer))
        self.assertIn("⏱ Осталось примерно <b>0:12</b>", timer[0]["text"])
        self.assertEqual(timer[0]["parse_mode"], "HTML")
        calls = [(method, payload) for method, payload in api.calls if method != "editMessageText"]
        self.assertEqual([method for method, _ in calls], ["sendMessage", "sendMessage", "editMessageMedia"])
        self.assertEqual(api.calls[-1][0], "editMessageMedia")
        self.assertEqual(calls[1][1]["chat_id"], 17)
        self.assertIn("Не удалось получить цену", calls[1][1]["text"])
        result = api.calls[-1][1]
        self.assertEqual(result["message_id"], 42)
        self.assertIn("Подтверждённое название", result["media"]["caption"])
        self.assertIn("Wildberries не передал свежую цену", result["media"]["caption"])
        self.assertIn("Попытка обновления", result["media"]["caption"])
        self.assertNotIn("Последние сохранённые цены", result["media"]["caption"])
        self.assertIn("· следующая ", result["media"]["caption"])
        self.assertNotIn("HTTP", result["media"]["caption"])
        self.assertNotIn("расширением", result["media"]["caption"])
        self.assertEqual(tracker.product(item["id"])["error"], detail)
        self.assertIsNone(tracker.next_first_card())

    async def test_failed_wb_refresh_distinguishes_saved_price_and_attempt_from_live_prices(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        stamp = now()
        product_id, _ = tracker.add(WB, stamp - CHECK_INTERVAL, chat_id=17)
        tracker.record(product_id, Quote("Кресло", 1028100, "wb:local-chrome"), stamp - CHECK_INTERVAL)
        tracker.record_error(product_id, "HTTP 403", stamp)

        await bot.product_card(17, tracker.product(product_id))
        text = api.calls[-1][1]["text"]
        self.assertIn("Последние сохранённые цены", text)
        self.assertIn(f"10\u00a0281 ₽</b> · <i>замер {when(stamp - CHECK_INTERVAL)}</i>", text)
        self.assertIn("С WB Кошельком: нет подтверждённой цены", text)
        self.assertIn(f"Попытка обновления {when(stamp)}", text)
        self.assertNotIn("Цена сейчас", text)
        self.assertNotIn("Проверено", text)

    async def test_first_card_survives_interruption_before_acknowledgement(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        item, _ = tracker.add(WB, now(), send_first_card=True)
        tracker.record(item, Quote("Кресло", 1000000, "wb:card", 990000), now())
        self.assertIsNone(tracker.next_first_card())
        tracker.resume_first_cards()
        self.assertEqual(tracker.next_first_card()["id"], item)
        self.assertEqual(tracker.next_first_card()["first_card_message_id"], 0)

    async def test_product_numbers_continue_after_the_thirtieth_button(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        stamp = now()
        for sku in range(1, 36):
            product = product_from_url(f"https://www.wildberries.ru/catalog/{sku}/detail.aspx")
            item, _ = tracker.add(product, stamp, title="🟣" * 120, chat_id=17)
            tracker.record(item, Quote(None, 99999999999, "wb:storefront", 99999999998, reported_cents=99999999997), stamp)
            tracker.record_error(item, "Витрина временно недоступна", stamp)
        await bot.listing(17)
        first = api.calls[-1][1]
        first_rows = first["reply_markup"]["inline_keyboard"]
        self.assertIn("стр. 1 из 2", first["text"])
        plain_text = unescape(re.sub(r"</?(?:a(?: [^>]+)?|b|i)>", "", first["text"]))
        self.assertLessEqual(len(plain_text.encode("utf-16-le")) // 2, 4096)
        self.assertEqual(first["text"].count('<a href="https://www.wildberries.ru/catalog/'), 30)
        self.assertNotIn("<u>", first["text"])
        item_buttons = [entry for row in first_rows for entry in row if entry["callback_data"].startswith("item:")]
        self.assertEqual(len(item_buttons), 30)
        self.assertTrue(all(len(row) <= 2 for row in first_rows[:15]))
        self.assertEqual(item_buttons[29]["text"].split(".", 1)[0], "30")
        self.assertEqual([entry["callback_data"] for entry in first_rows[15]], ["list:0", "list:1"])
        self.assertEqual(first_rows[15][0]["text"], "1 / 2")
        await bot.listing(17, 1)
        second = api.calls[-1][1]
        self.assertIn("стр. 2 из 2", second["text"])
        self.assertTrue(second["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("31. 🟣 "))
        self.assertEqual([entry["callback_data"] for entry in second["reply_markup"]["inline_keyboard"][-2]],
                         ["list:0", "list:1"])
        await bot.product_card(17, tracker.product(5))
        rows = api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        navigation = next(row for row in rows if any(entry["text"].startswith("📦 ") for entry in row))
        self.assertEqual([entry["callback_data"] for entry in navigation], ["item:6", "list:1", "item:4"])
        self.assertEqual(navigation[1]["text"], "📦 31 из 35")

    async def test_price_graph_sends_recent_and_archived_measurements_as_separate_photos(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        stamp = now()
        item, _ = tracker.add(OZON, stamp)
        old = stamp - 2 * GRAPH_WINDOW
        tracker.record(item, Quote("Часы", 111100, "ozon:storefront"), old)
        tracker.record(item, Quote("Часы", 222200, "ozon:storefront"), stamp - GRAPH_WINDOW)
        tracker.record(item, Quote("Часы", 333300, "ozon:storefront"), stamp)
        with patch("bot.now", return_value=stamp):
            await bot.history_card(17, tracker.product(item))
        self.assertEqual([method for method, _ in api.calls], ["sendPhoto", "sendPhoto"])
        current, archive = [payload["caption"] for _, payload in api.calls]
        self.assertIn("Динамика за 90 дней", current)
        self.assertIn("2\u00a0222 ₽", current)
        self.assertNotIn("1\u00a0111 ₽", current)
        self.assertIn("Архив цен", archive)
        self.assertIn("1\u00a0111 ₽", archive)
        self.assertIn(moment(old, year=True), archive)

    async def test_yandex_product_link_adds_a_yellow_button_and_separate_price_labels(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        await bot.handle_message({"chat": {"id": 17, "type": "private"}, "text": YANDEX_URL})
        item, = tracker.page(0, 1)
        self.assertEqual(item["sku"], YANDEX.sku)
        tracker.record(item["id"], Quote("Casio AE-1500WH-8B", 299100, "yandex:storefront", 281100), now())
        await bot.listing(17)
        payload = api.calls[-1][1]
        self.assertIn("💵 <b>2\u00a0991 ₽</b> · 💳 <b>2\u00a0811 ₽</b>", payload["text"])
        self.assertIn("💳 с картой или кошельком", payload["text"])
        self.assertIn(f'<a href="{YANDEX_URL}">Casio AE-1500WH-8B</a>', payload["text"])
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "1. 🟡 Casio AE-1500WH-8B")

    async def test_dns_product_shows_one_price_without_a_payment_line(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        await bot.handle_message({"chat": {"id": 17, "type": "private"}, "text": f"Смотри {DNS_URL}?utm=1"})
        item, = tracker.page(0, 1)
        self.assertEqual((item["market"], item["sku"], item["url"]), ("dns", DNS.sku, DNS_URL))
        start = now()
        tracker.record(item["id"], Quote("iPhone 15", 6499900, "dns:browser"), start)
        tracker.record(item["id"], Quote("iPhone 15", 6299900, "dns:browser"), start + CHECK_INTERVAL)
        event = tracker.next_notification()
        self.assertIn("Цена снизилась · Цена DNS", event["message"])
        self.assertIn("64\xa0999 ₽ → 62\xa0999 ₽", event["message"])
        await bot.product_card(17, tracker.product(item["id"]))
        text = api.calls[-1][1]["text"]
        self.assertIn("💵 Цена DNS: <b>62\xa0999 ₽</b>", text)
        self.assertNotIn("нет подтверждённой цены", text)
        self.assertIn("🟤 <b>iPhone 15</b>\nDNS · код <code>00eb38374882ed20</code>", text)

    async def test_manual_check_counts_down_and_reports_the_duration(self):
        class SlowMarketplaces(FakeMarketplaces):
            def get(self, product):
                import time as clock_module
                clock_module.sleep(1.3)
                return Quote("Кресло Imba", 1100000, "wb:card:-1257786", 1090000, "wb:labelled-storefront")

        class EditingTelegram(FakeTelegram):
            async def call(self, method, **payload):
                await super().call(method, **payload)
                return {"message_id": 77}

        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = EditingTelegram()
        bot = Bot(api, tracker, SlowMarketplaces())
        product_id, _ = tracker.add(WB, now() - 3600, title="Кресло", chat_id=17)
        await bot.handle_callback({"id": "1", "from": {"id": 17}, "data": f"check:{product_id}",
                                   "message": {"message_id": 77, "chat": {"id": 17, "type": "private"}}})
        task = bot.manual_jobs.get(product_id)
        self.assertIsNotNone(task)
        await asyncio.wait_for(task, timeout=5)
        texts = [payload.get("text", "") for method, payload in api.calls if method == "editMessageText"]
        self.assertTrue(any("⏱ Осталось примерно <b>0:1" in text and "▰" in text + "▱" for text in texts))
        self.assertTrue(any(text.startswith("✅ <b>Цена проверена</b> · 0:0") for text in texts))
        self.assertFalse(bot.countdowns)
        self.assertGreater(bot.estimate("wb"), 0)
        self.assertLess(bot.estimate("wb"), 12)

    async def test_photo_caption_with_short_ozon_links_adds_the_resolved_product(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        message = {"chat": {"id": 17, "type": "private"}, "photo": [{"file_id": "photo"}],
                   "caption": "https://ozon.ru/t/MCdWGSp https://ozon.ru/t/MCdWGSp https://ozon.ru/t/9iBbZJU"}
        with patch("sources.resolve_ozon_short_url", return_value=OZON) as resolve:
            await bot.handle_message(message)
            self.assertEqual(resolve.call_count, 2)
        self.assertEqual(tracker.count(), 1)
        self.assertEqual(tracker.page(0, 1)[0]["url"], OZON.url)
        self.assertTrue(bot.wake_checks.is_set())
        self.assertIn("Товар добавлен", api.calls[-1][1]["text"])
        with patch("sources.resolve_ozon_short_url", return_value=None):
            await bot.handle_message(message)
        self.assertEqual(tracker.count(), 1)
        self.assertIn("Не удалось открыть короткую ссылку Ozon", api.calls[-1][1]["text"])

    def test_graph_transport_uses_a_telegram_multipart_photo(self):
        png = b"\x89PNG\r\n\x1a\n"
        telegram = Telegram("test")
        with patch.object(telegram, "send", return_value=(200, b'{"ok": true, "result": true}')) as send:
            self.assertTrue(telegram.request("sendPhoto", {"photo": png, "chat_id": 17, "caption": "График"}))
            method, data, content_type = send.call_args.args
            self.assertEqual(method, "sendPhoto")
            self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
            self.assertIn(b'name="photo"; filename="history.png"', data)
            self.assertIn(png, data)
            self.assertIn("График".encode(), data)
        with patch.object(telegram, "send", return_value=(429, b'{"ok": false, "description": "Too Many Requests",'
                                                               b' "parameters": {"retry_after": 7}}')):
            with self.assertRaises(TelegramError) as limited:
                telegram.request("editMessageText", {"chat_id": 17})
        self.assertEqual((limited.exception.code, limited.exception.retry_after), (429, 7))

    async def test_product_title_and_statistics_share_the_uploaded_photo_message(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        sources = FakeMarketplaces()
        with patch.object(sources, "get_product_photo", return_value=b"\xff\xd8-test-jpeg") as get_photo:
            api = FakeTelegram()
            with patch.object(api, "call", wraps=api.call, return_value={"photo": [{"file_id": "telegram-file"}]}) as call:
                tracker.set_setting("owner", 17)
                bot = Bot(api, tracker, sources)
                product_id, _ = tracker.add(WB, now())
                tracker.record(product_id, Quote("Кресло & стол", 100000, "wb:local-chrome", 95000), now())
                await bot.product_card(17, tracker.product(product_id), 42)
                payload = call.await_args.kwargs
                self.assertEqual(call.await_args.args[0], "editMessageMedia")
                self.assertEqual(payload["message_id"], 42)
                self.assertEqual(payload["media"]["media"], "attach://photo")
                self.assertEqual(payload["photo"], b"\xff\xd8-test-jpeg")
                self.assertIn("🟣 <b>Кресло &amp; стол</b>", payload["media"]["caption"])
                self.assertIn("💵 Без WB Кошелька: <b>1\u00a0000 ₽</b>", payload["media"]["caption"])
                self.assertIn("Цена сейчас", payload["media"]["caption"])
                self.assertEqual(tracker.product(product_id)["photo_file_id"], "telegram-file")
                await bot.product_card(17, tracker.product(product_id))
                self.assertEqual(call.await_args.args[0], "sendPhoto")
                self.assertEqual(call.await_args.kwargs["photo"], "telegram-file")
                message = {"chat": {"id": 17, "type": "private"}, "message_id": 42, "photo": [{"file_id": "telegram-file"}]}
                for action, expected in (("target", "Пришлите сумму в рублях"), ("item", "Цена сейчас")):
                    await bot.handle_callback({"id": "test", "from": {"id": 17}, "data": f"{action}:{product_id}",
                                               "message": message})
                    edited = call.await_args.kwargs
                    self.assertEqual(call.await_args.args[0], "editMessageMedia")
                    self.assertEqual(edited["message_id"], 42)
                    self.assertEqual(edited["media"]["media"], "telegram-file")
                    self.assertIn("<b>Кресло &amp; стол</b>", edited["media"]["caption"])
                    self.assertIn(expected, edited["media"]["caption"])
                self.assertIsNone(tracker.product(product_id)["target"])
                get_photo.assert_called_once()

    async def test_pair_buttons_check_history_and_delivery(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces())
        chat = {"id": 17, "type": "private"}

        async def press(action):
            await bot.handle_callback({"id": "test", "from": {"id": chat["id"]}, "data": action,
                                       "message": {"chat": chat, "message_id": 1}})

        await bot.handle_message({"chat": chat, "text": "/start wrong-code"})
        self.assertIsNone(bot.owner)
        await bot.handle_message({"chat": chat, "text": f"/start {bot.pairing}"})
        self.assertEqual(bot.owner, 17)
        self.assertNotIn("Добавить ваши 2 товара", str(api.calls[-1]))
        await press("examples")
        self.assertEqual(tracker.count(), 0)
        links = {"chat": chat, "text": f"{OZON.url}\n{WB.url}"}
        await bot.handle_message(links)
        await bot.handle_message(links)
        self.assertEqual(tracker.count(), 2)
        wb, ozon = tracker.page(0, 2)
        with self.assertLogs("price-watch", level="WARNING"):
            await bot.check(ozon["id"])
        self.assertEqual(tracker.product(ozon["id"])["state"], "error")
        await bot.check(wb["id"])
        first_stamp = tracker.latest(wb["id"])["stamp"]
        await press(f"target:{wb['id']}")
        await bot.handle_message({"chat": chat, "text": "10 000"})
        second_stamp = now() + CHECK_INTERVAL + 1
        with patch("bot.now", return_value=second_stamp):
            await bot.check(wb["id"])
            await press(f"history:{wb['id']}")
        method, photo = api.calls[-1]
        self.assertEqual(method, "sendPhoto")
        self.assertTrue(photo["photo"].startswith(b"\x89PNG\r\n\x1a\n"))
        history = photo["caption"]
        self.assertIn("Динамика за 90 дней", history)
        self.assertIn("Без WB Кошелька", history)
        self.assertIn("С WB Кошельком", history)
        self.assertIn(f"Мин. <b>9\u00a0900 ₽</b> · {moment(second_stamp)}", history)
        self.assertIn(f"Макс. <b>11\u00a0000 ₽</b> · {moment(first_stamp)}", history)
        with patch("bot.now", return_value=second_stamp):
            await press(f"item:{wb['id']}")
        card = api.calls[-1][1]["text"]
        self.assertIn("💵 Без WB Кошелька: <b>9\u00a0900 ₽</b>", card)
        self.assertIn("💳 С WB Кошельком: <b>9\u00a0600 ₽</b>", card)
        self.assertIn("За 90 дней", card)
        day = lambda stamp: datetime.fromtimestamp(stamp, MOSCOW).strftime("%d.%m")  # noqa: E731
        self.assertIn(f"💳 ⬇️ 9\u00a0600 ₽ ({day(second_stamp)}) · ⬆️ 10\u00a0900 ₽ ({day(first_stamp)})", card)
        self.assertIn("🎯 Цель: <b>10\u00a0000 ₽</b> · ✅ достигнута", card)
        delivery = asyncio.create_task(bot.deliver())
        self.addAsyncCleanup(self.cancel, delivery)
        for _ in range(10):
            if tracker.next_notification() is None:
                break
            await asyncio.sleep(0)
        notifications = [payload["text"] for method, payload in api.calls if method == "sendMessage"]
        self.assertTrue(any("Цена снизилась" in text and "Можно покупать" in text for text in notifications))
        self.assertIsNone(tracker.next_notification())
        await press(f"mute:{wb['id']}")
        self.assertFalse(tracker.product(wb["id"])["notifications_enabled"])
        await press("list:0")
        payload = api.calls[-1][1]
        listing = payload["text"]
        self.assertIn("<i>🔵 Ozon · 🟣 Wildberries</i>", listing)
        self.assertIn(f'<a href="{WB.url}">Кресло Imba</a> 🔕', listing)
        self.assertNotIn("<u>", listing)
        self.assertIn("9\u00a0900 ₽", listing)
        buttons = {entry["callback_data"]: entry["text"] for row in payload["reply_markup"]["inline_keyboard"] for entry in row}
        self.assertEqual(buttons[f"item:{wb['id']}"], "1. 🟣 Кресло Imba")
        self.assertEqual(buttons[f"item:{ozon['id']}"], f"2. 🔵 Товар {OZON.sku}")

    async def test_feedback_reaches_the_admin_and_the_reply_reaches_the_user(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces(), public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        user = {"id": 29, "type": "private"}
        sender = {"id": 29, "first_name": "Анна", "username": "anna"}

        async def press(chat, action):
            await bot.handle_callback({"id": "1", "from": {"id": chat["id"], **({"first_name": "Анна"} if chat is user else {})},
                                       "data": action, "message": {"chat": chat, "message_id": 5}})

        await bot.handle_message({"chat": user, "from": sender, "text": "/start"})
        home_rows = api.calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertIn("feedback", [entry["callback_data"] for row in home_rows for entry in row])
        self.assertNotIn("admin", [entry["callback_data"] for row in home_rows for entry in row])
        await press(user, "feedback")
        self.assertIn("Обратная связь", api.calls[-1][1]["text"])
        await bot.handle_message({"chat": user, "from": sender, "text": "Добавьте <b>М.Видео</b> https://www.ozon.ru/t/x"})
        self.assertEqual(tracker.count(chat_id=29), 0)
        self.assertEqual(tracker.feedback_count(unread=True), 1)
        method, alert = api.calls[-1]
        self.assertEqual(alert["chat_id"], 17)
        self.assertIn("Новый отзыв #1", alert["text"])
        self.assertIn("Анна @anna", alert["text"])
        self.assertIn("&lt;b&gt;М.Видео&lt;/b&gt;", alert["text"])
        self.assertEqual(alert["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "fbreply:1")
        self.assertIn("Спасибо", api.calls[-2][1]["text"])

        # Only the admin can open the panel; others get the main menu.
        await press(user, "admin")
        self.assertIn("Монитор цен", api.calls[-1][1]["text"])
        await bot.handle_message({"chat": user, "from": sender, "text": "/admin"})
        self.assertNotIn("Админка", api.calls[-1][1]["text"])

        tracker.add(WB, now(), chat_id=29)
        tracker.add(OZON, now(), chat_id=29)
        tracker.add(WB, now(), chat_id=17)
        admin = {"id": 17, "type": "private"}
        await bot.handle_message({"chat": admin, "from": {"id": 17, "first_name": "Лев"}, "text": "/admin"})
        panel = api.calls[-1][1]["text"]
        self.assertIn("Активных: <b>2</b>", panel)
        self.assertIn("Всего: 2", panel)
        self.assertIn("Отслеживается: <b>3</b> · уникальных: 2", panel)
        self.assertIn("🆕 новых: <b>1</b>", panel)
        await press(admin, "admfb:0")
        self.assertIn("Добавьте", api.calls[-1][1]["text"])
        self.assertEqual(tracker.feedback_count(unread=True), 0)
        await press(admin, "admusers:0")
        self.assertIn("Анна @anna", api.calls[-1][1]["text"])
        self.assertIn("📦 2 товара", api.calls[-1][1]["text"])
        await press(admin, "fbreply:1")
        await bot.handle_message({"chat": admin, "from": {"id": 17}, "text": "Уже в планах!"})
        delivered = [payload for method, payload in api.calls if payload.get("chat_id") == 29][-1]
        self.assertIn("Ответ на ваше сообщение", delivered["text"])
        self.assertIn("Уже в планах!", delivered["text"])
        self.assertEqual(tracker.feedback(1)["reply"], "Уже в планах!")
        self.assertIn("отправлен", api.calls[-1][1]["text"])

    async def test_feedback_is_limited_and_a_blocked_user_is_counted(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces(), public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        user = {"id": 29, "type": "private"}
        for number in range(7):
            await bot.handle_message({"chat": user, "from": {"id": 29}, "text": "/feedback"})
            await bot.handle_message({"chat": user, "from": {"id": 29}, "text": f"отзыв {number}"})
        self.assertEqual(tracker.feedback_count(), 5)
        self.assertIn("Слишком много", api.calls[-1][1]["text"])
        tracker.mark_blocked(29)
        self.assertEqual(tracker.admin_stats(now())["blocked"], 1)

    async def test_public_users_get_fifteen_free_slots_and_the_admin_can_add_more(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces(), public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        user = {"id": 29, "type": "private"}

        async def send(chat, text):
            await bot.handle_message({"chat": chat, "from": {"id": chat["id"]}, "text": text})

        links = " ".join(f"https://www.wildberries.ru/catalog/{sku}/detail.aspx" for sku in range(100, 116))
        await send(user, links)
        self.assertEqual(tracker.count(chat_id=29), 15)
        self.assertIn("Остальные не добавлены", api.calls[-1][1]["text"])
        await send(user, "https://www.wildberries.ru/catalog/200/detail.aspx")
        self.assertEqual(tracker.count(chat_id=29), 15)
        full = api.calls[-1][1]
        self.assertIn("Все слоты заняты</b> · 15 из 15", full["text"])
        self.assertEqual(full["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "slots")
        await bot.handle_callback({"id": "1", "from": {"id": 29}, "data": "slots", "message": {"chat": user, "message_id": 3}})
        self.assertIn("Оплата пока в разработке", api.calls[-1][1]["text"])
        await bot.listing(29)
        self.assertIn("Мои товары</b> · 15 из 15", api.calls[-1][1]["text"])
        admin = {"id": 17, "type": "private"}
        await send(user, "/slots 29 5")
        self.assertEqual(tracker.slot_limit(29), 15)
        await send(admin, "/admin")
        self.assertIn("Хотят больше слотов: 1", api.calls[-1][1]["text"])
        await send(admin, "/slots 29 5")
        self.assertIn("доступно 20 слотов", api.calls[-1][1]["text"])
        await send(user, "https://www.wildberries.ru/catalog/200/detail.aspx")
        self.assertEqual(tracker.count(chat_id=29), 16)
        # The admin is not limited.
        await send(admin, links)
        self.assertEqual(tracker.count(chat_id=17), 16)

    async def test_tracking_lasts_thirty_days_and_asks_the_user_to_renew(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces(), public=True)
        for consenting in (17, 29):
            tracker.give_consent(consenting, now())
        user = {"id": 29, "type": "private"}
        start = now()
        day = 24 * 3600
        with patch("bot.now", return_value=start):
            await bot.handle_message({"chat": user, "from": {"id": 29}, "text": f"{WB.url} {OZON.url}"})
            await bot.handle_message({"chat": {"id": 17, "type": "private"}, "from": {"id": 17}, "text": WB.url})
        product = tracker.page(0, 5, chat_id=29)[0]
        self.assertEqual(product["expires_at"], start + 30 * day)
        self.assertIsNone(tracker.page(0, 5, chat_id=17)[0]["expires_at"])  # the admin is not limited

        async def at(moment_):
            api.calls.clear()
            with patch("bot.now", return_value=moment_):
                await bot.send_expiry_notices()
            return [payload for method, payload in api.calls if method == "sendMessage"]

        self.assertEqual(await at(start + 26 * day), [])
        reminders = await at(start + 27 * day + 60)
        self.assertEqual(len(reminders), 1)  # one message for both products
        self.assertIn("Скоро закончится отслеживание", reminders[0]["text"])
        self.assertIn("Через 3 дня", reminders[0]["text"])
        self.assertEqual(reminders[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "renewall:0")
        self.assertEqual(await at(start + 28 * day), [])  # the reminder is sent once
        with patch("bot.now", return_value=start + 28 * day):
            await bot.handle_callback({"id": "1", "from": {"id": 29}, "data": f"renew:{product['id']}",
                                       "message": {"chat": user, "message_id": 4}})
        self.assertEqual(tracker.product(product["id"])["expires_at"], start + 60 * day)
        self.assertIn("Отслеживается до", api.calls[-1][1]["text"])
        self.assertFalse(tracker.renew(product["id"], start + 28 * day))  # days cannot pile up
        paused = await at(start + 30 * day)
        self.assertEqual(len(paused), 1)
        self.assertIn("Отслеживание на паузе", paused[0]["text"])
        self.assertEqual(paused[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"renew:{product['id'] - 1}")
        other = tracker.product(product["id"] - 1)
        due_ids = {row["id"] for row in tracker.due_for_product(Product(other["market"], other["sku"], other["url"]), start + 31 * day)}
        self.assertNotIn(other["id"], due_ids)  # a paused product is not checked
        with patch("bot.now", return_value=start + 31 * day):
            await bot.product_card(29, other)
            self.assertIn("Отслеживание на паузе", api.calls[-1][1]["text"])
            await bot.handle_callback({"id": "1", "from": {"id": 29}, "data": "renewall:0",
                                       "message": {"chat": user, "message_id": 4}})
        self.assertIn("Продлено товаров: 1", api.calls[-1][1]["text"])
        self.assertEqual(tracker.product(other["id"])["expires_at"], start + 61 * day)
        self.assertIn(other["id"], {row["id"] for row in tracker.due_for_product(Product(other["market"], other["sku"], other["url"]), start + 31 * day)})

    async def test_new_users_must_tick_consent_and_can_delete_their_data(self):
        tracker = Tracker(":memory:")
        self.addCleanup(tracker.close)
        tracker.set_setting("owner", 17)
        api = FakeTelegram()
        bot = Bot(api, tracker, FakeMarketplaces(), public=True)
        user = {"id": 29, "type": "private"}
        sender = {"id": 29, "first_name": "Анна", "username": "anna"}

        async def press(action):
            await bot.handle_callback({"id": "1", "from": sender, "data": action, "message": {"chat": user, "message_id": 8}})

        def keyboard():
            return [entry["callback_data"] for row in api.calls[-1][1]["reply_markup"]["inline_keyboard"] for entry in row]

        await bot.handle_message({"chat": user, "from": sender, "text": WB.url})
        self.assertIn("Добро пожаловать", api.calls[-1][1]["text"])
        self.assertEqual(tracker.count(chat_id=29), 0)
        self.assertIsNone(tracker.user(29))  # nothing is stored before consent
        self.assertEqual(keyboard(), ["consent:1", "privacy:0"])
        self.assertTrue(api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("☐"))
        await press("list:0")
        self.assertIn("Добро пожаловать", api.calls[-1][1]["text"])
        await press("consent:1")
        self.assertTrue(api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("☑️"))
        self.assertIn("consentok", keyboard())
        await press("privacy:1")
        self.assertIn("Политика конфиденциальности", api.calls[-1][1]["text"])
        self.assertEqual(keyboard(), ["consent:1"])
        await press("consentok")
        self.assertIn("Монитор цен", api.calls[-1][1]["text"])
        self.assertTrue(tracker.has_consent(29))
        self.assertEqual(tracker.user(29)["name"], "Анна")
        await bot.handle_message({"chat": user, "from": sender, "text": WB.url})
        self.assertEqual(tracker.count(chat_id=29), 1)
        await bot.handle_message({"chat": user, "from": sender, "text": "/feedback"})
        await bot.handle_message({"chat": user, "from": sender, "text": "Спасибо"})
        await bot.handle_message({"chat": user, "from": sender, "text": "/deletedata"})
        self.assertIn("Будут удалены 1 товар", api.calls[-1][1]["text"])
        await press("wipe:0")
        self.assertIn("Ваши данные удалены", api.calls[-1][1]["text"])
        self.assertEqual((tracker.count(chat_id=29), tracker.feedback_count()), (0, 0))
        self.assertIsNone(tracker.user(29))
        await bot.handle_message({"chat": user, "from": sender, "text": "/start"})
        self.assertIn("Добро пожаловать", api.calls[-1][1]["text"])
        # The admin is never asked.
        await bot.handle_message({"chat": {"id": 17, "type": "private"}, "from": {"id": 17}, "text": "/start"})
        self.assertIn("Монитор цен", api.calls[-1][1]["text"])

    async def test_daily_backup_copies_the_database_and_keeps_two_weeks(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        tracker = Tracker(folder / "prices.sqlite3")
        self.addCleanup(tracker.close)
        tracker.add(WB, now(), chat_id=17)
        backups = folder / "backups"
        backups.mkdir()
        for day in range(1, 20):
            (backups / f"prices-2020-01-{day:02d}.sqlite3").write_bytes(b"")
        bot = Bot(FakeTelegram(), tracker, FakeMarketplaces(), backup_dir=backups)
        bot.make_backup()
        copies = sorted(backups.glob("prices-*.sqlite3"))
        self.assertEqual(len(copies), 14)
        restored = Tracker(copies[-1])
        self.addCleanup(restored.close)
        self.assertEqual(restored.count(chat_id=17), 1)

    @staticmethod
    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
