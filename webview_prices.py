import json
import re
import sys
from dataclasses import asdict, replace
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit

from sources import (
    MARKET_NAMES, Quote, SourceError, as_dict, clean_title, confirmed_amount, parse_ozon,
    product_from_url, product_image_url, rubles_to_cents,
)


OZON_PAGE_DATA = """(() => {
    const url = location.href;
    if (!['ozon.ru', 'www.ozon.ru'].includes(location.hostname)) return {url};
    const states = {};
    for (const node of document.querySelectorAll('[id^="state-webPrice-"][data-state]')) {
        try {
            const {link, price, cardPrice, isAvailable} = JSON.parse(node.getAttribute('data-state'));
            states[node.id.slice(6)] = {link, price, cardPrice, isAvailable};
        } catch (error) {
            if (!(error instanceof SyntaxError)) throw error;
        }
    }
    return {
        url, states,
        title: document.querySelector('h1')?.textContent,
        image: document.querySelector('meta[property="og:image"]')?.content,
    };
})()"""


YANDEX_PAGE_DATA = """(() => {
    const url = location.href;
    if (location.hostname !== 'market.yandex.ru') return {url};
    const snippet = document.querySelector('[data-auto="main"] [data-zone-name="productSnippet"][data-zone-data]');
    const offer = snippet?.querySelector('[data-offer-id]');
    const price = offer?.querySelector('[data-apiary-widget-name="@card/PriceOffer"] [data-auto="snippet-price-current"]');
    const priceText = price?.closest('[data-zone-name="price"]')?.innerText ?? '';
    const buy = [...(snippet?.querySelectorAll('button') ?? [])].some(button => !button.disabled &&
        button.getClientRects().length && /^(Купить сейчас|В\\s+корзину)$/i.test(button.innerText.trim()));
    const data = JSON.parse(snippet?.getAttribute('data-zone-data') ?? '{}');
    const brand = Number.isSafeInteger(data.vendorId) && [...document.querySelectorAll('a[href*="vendorId="]')]
        .find(link => link.textContent.trim() && new URL(link.href).searchParams.get('vendorId') === String(data.vendorId));
    return {
        url, buy, offer: offer?.getAttribute('data-offer-id'), current: price?.innerText,
        payLabel: /(?:^|\\s)Пэй(?:\\s|$)/i.test(priceText),
        card: data.oskuId ?? data.articleNumber, ware: data.wareId,
        stock: data.stockItemCount, base: data.price, prices: data.additionalPrices, model: data.shopSku,
        title: document.querySelector('h1')?.textContent,
        brand: brand?.textContent,
        image: document.querySelector('meta[property="og:image"]')?.content,
    };
})()"""


def yandex_quote(data, product):
    offer = data.get("offer")
    selected = parse_qs(urlsplit(product.url).query).get("do-waremd5", [None])[0]
    if (str(data.get("card")) != product.sku or not offer or data.get("ware") != offer
            or (selected and offer != selected)):
        raise SourceError("Яндекс Маркет открыл другое предложение")

    title = clean_title(data.get("title"))
    model, brand = clean_title(data.get("model")), clean_title(data.get("brand"))
    if title and brand and brand.casefold() not in title.casefold():
        title = f"{brand} · {title}"
    if (title and model and re.fullmatch(r"[A-Za-z0-9_.-]{2,36}", model)
            and model.casefold() in urlsplit(product.url).path.casefold() and model.casefold() not in title.casefold()):
        title = f"{title} · {model}"
    image = product_image_url(data.get("image"), product)
    basis = "yandex:storefront"
    stock = data.get("stock")
    if type(stock) is int and stock == 0 and not data.get("buy"):
        return Quote(clean_title(title), None, basis, image_url=image)
    if not data.get("buy") and not (type(stock) is int and stock > 0):
        raise SourceError("Яндекс Маркет не подтвердил наличие предложения")

    current = data.get("current") or ""
    visible = rubles_to_cents(current) if isinstance(current, str) and "₽" in current else None
    if visible is None:
        raise SourceError("Яндекс Маркет не показал текущую цену предложения")
    prices = data.get("prices")
    entries = [as_dict(entry) for entry in prices] if isinstance(prices, list) else []
    regular = confirmed_amount(entry.get("priceValue") for entry in entries if entry.get("priceType") == "withDiscount")
    wallet = confirmed_amount(entry.get("priceValue") for entry in entries if entry.get("priceType") == "yaBank")
    if data.get("payLabel") is True:
        if wallet is not None and wallet != visible:
            raise SourceError("Данные о цене с Яндекс Пэй расходятся с ценой на витрине")
        wallet = visible
    else:
        if visible != (regular or rubles_to_cents(data.get("base"))):
            raise SourceError("Яндекс Маркет не подтвердил тип текущей цены")
        regular = visible
    return Quote(clean_title(title), regular, basis, wallet, image_url=image)


def quote_from_page(data, product):
    opened = product_from_url(data.get("url") or "")
    if not opened or (opened.market, opened.sku) != (product.market, product.sku):
        raise SourceError(f"Открылась другая карточка · {MARKET_NAMES[product.market]}")
    if product.market == "yandex":
        return yandex_quote(data, product)
    quote = parse_ozon(data.get("states"), product)
    return replace(quote, title=clean_title(data.get("title")),
                   image_url=product_image_url(data.get("image"), product))


def read_quote(window, product, result, script_error):
    deadline = monotonic() + 35
    script = YANDEX_PAGE_DATA if product.market == "yandex" else OZON_PAGE_DATA
    result["error"] = f"Не удалось подтвердить цену во встроенном браузере · {MARKET_NAMES[product.market]}"
    try:
        if not window.events.loaded.wait(22):
            return
        while monotonic() < deadline:
            try:
                data = window.evaluate_js(script)
                if isinstance(data, dict):
                    quote = quote_from_page(data, product)
                    result["quote"] = asdict(quote)
                    result.pop("error")
                    return
            except (SourceError, script_error):
                pass
            sleep(0.5)
    finally:
        window.destroy()


def main():
    product = product_from_url(sys.argv[1]) if len(sys.argv) == 2 else None
    if not product or product.market not in {"ozon", "yandex"}:
        raise SystemExit(2)
    try:
        import webview
        from webview.errors import JavascriptException, WebViewException
    except ImportError:
        print(json.dumps({"error": "Для встроенного браузера нужна библиотека pywebview. Запустите start.cmd."}))
        return

    result = {}
    try:
        webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = False
        webview.settings['ALLOW_FILE_URLS'] = False
        window = webview.create_window(f"Проверка цен · {MARKET_NAMES[product.market]}",
                                      product.url, hidden=True, focus=False)
        webview.start(read_quote, args=(window, product, result, JavascriptException), gui="edgechromium", private_mode=True)
    except WebViewException:
        result = {"error": "Встроенный браузер Microsoft Edge WebView2 недоступен"}
    print(json.dumps(result or {"error": "Встроенный браузер завершился без замера"}))


if __name__ == "__main__":
    main()
