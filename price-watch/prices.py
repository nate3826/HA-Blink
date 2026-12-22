"""Where prices come from: store pages, Google Shopping (SerpApi) and Amazon (Keepa).

Prices are integer cents everywhere.
"""
import gzip
import json
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

SERPAPI_URL = "https://serpapi.com/search.json"
KEEPA_URL = "https://api.keepa.com/product"
MAX_BYTES = 8_000_000

# Amazon site -> (Keepa domain id, currency)
AMAZON = {
    "amazon.com": (1, "USD"), "amazon.co.uk": (2, "GBP"), "amazon.de": (3, "EUR"),
    "amazon.fr": (4, "EUR"), "amazon.ca": (6, "CAD"), "amazon.it": (8, "EUR"),
    "amazon.es": (9, "EUR"), "amazon.in": (10, "INR"), "amazon.com.mx": (11, "MXN"),
    "amazon.com.br": (12, "BRL"),
}
COUNTRY = {"USD": "us", "GBP": "uk", "EUR": "de", "CAD": "ca", "AUD": "au",
           "INR": "in", "MXN": "mx", "BRL": "br"}
NOT_NEW = {"used", "refurbished", "renewed", "preowned", "refurb"}


class PriceError(Exception):
    """A problem worth showing to the user."""


def fetch(url, timeout=25):
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; PriceWatch/1.0)",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en",
        "Accept-Encoding": "gzip",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES)
            if response.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return body.decode(response.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as err:
        if err.code in (403, 429, 503):
            raise PriceError(f"blocked the request (HTTP {err.code})") from None
        raise PriceError(f"returned HTTP {err.code}") from None
    except (OSError, EOFError, ValueError, LookupError) as err:
        raise PriceError(f"could not be read ({getattr(err, 'reason', err)})") from None


def fetch_json(url):
    try:
        data = json.loads(fetch(url))
    except ValueError:
        raise PriceError("sent an unreadable reply") from None
    if not isinstance(data, dict):
        raise PriceError("sent an unexpected reply")
    return data


def to_cents(value):
    """'$1,299.00', '1.299,00' or 1299 -> 129900. None if it isn't a positive price."""
    if value is None or isinstance(value, bool):
        return None
    text = re.sub(r"[^\d.,]", "", str(value)).strip(".,")
    if "," in text and "." in text:
        thousands = "," if text.rfind(".") > text.rfind(",") else "."
        text = text.replace(thousands, "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+|\d{1,3}(\.\d{3}){2,}", text):
        text = text.replace(",", "").replace(".", "")
    else:
        text = text.replace(",", ".")
    try:
        cents = int((Decimal(text) * 100).to_integral_value())
    except InvalidOperation:
        return None
    return cents if cents > 0 else None


def host_of(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")


def amazon_site(url):
    host = host_of(url)
    return next((site for site in AMAZON if host == site or host.endswith("." + site)), None)


# ---------------------------------------------------------------- store pages

class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks, self.meta, self._in_ld = [], {}, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "ld+json" in (attrs.get("type") or "").lower():
            self._in_ld = True
            self.blocks.append("")
        elif tag == "meta":
            key = attrs.get("property") or attrs.get("itemprop") or attrs.get("name")
            if key and attrs.get("content"):
                self.meta.setdefault(key.lower(), attrs["content"])

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_ld = False

    def handle_data(self, data):
        if self._in_ld:
            self.blocks[-1] += data


def _is_type(node, *names):
    kinds = node.get("@type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    return any(str(kind).rsplit("/", 1)[-1] in names for kind in kinds)


def _products(node):
    """Outermost products only, skipping 'related items' lists."""
    if isinstance(node, list):
        for child in node:
            yield from _products(child)
    elif isinstance(node, dict):
        if _is_type(node, "Product", "ProductGroup"):
            yield node
        else:
            for key in ("@graph", "mainEntity"):
                yield from _products(node.get(key))


def _offers(node, url=None):
    """Flatten a product into (price, currency, availability, condition, url)."""
    if isinstance(node, list):
        for child in node:
            yield from _offers(child, url)
        return
    if not isinstance(node, dict):
        return
    url = node.get("url") or url
    if _is_type(node, "Product", "ProductGroup"):
        yield from _offers(node.get("offers"), url)
        yield from _offers(node.get("hasVariant"), url)
        return
    nested = list(_offers(node.get("offers"), url))
    if nested:
        yield from nested
        return
    spec = node.get("priceSpecification")
    spec = spec[0] if isinstance(spec, list) and spec else spec
    spec = spec if isinstance(spec, dict) else {}
    price = to_cents(node.get("price") or node.get("lowPrice") or spec.get("price"))
    if price:
        yield (price, node.get("priceCurrency") or spec.get("priceCurrency"),
               str(node.get("availability") or ""), str(node.get("itemCondition") or ""), url)


def _check_currency(found, wanted):
    if found and str(found).upper() != wanted:
        raise PriceError(f"lists prices in {found}, not {wanted}")


def parse_page(page_text, url, currency):
    """Return an offer dict, or None when the page says it's out of stock."""
    page = _Page()
    page.feed(page_text)
    title, offers = page.meta.get("og:title", ""), []
    for block in page.blocks:
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        for product in _products(data):
            found = list(_offers(product))
            if found:  # the first product with a price is the page's own
                title, offers = str(product.get("name") or title), found
                break
        if offers:
            break

    meta_price = next((to_cents(page.meta[key]) for key in
                       ("product:price:amount", "og:price:amount", "price")
                       if key in page.meta), None)
    if offers:
        # Several variants: prefer the one this exact link points to.
        def same(link):
            return link and urllib.parse.urldefrag(urllib.parse.urljoin(url, str(link)))[0] \
                == urllib.parse.urldefrag(url)[0]
        exact = [offer for offer in offers if same(offer[4])]
        if exact:
            offers = exact
        elif meta_price in [offer[0] for offer in offers]:
            offers = [offer for offer in offers if offer[0] == meta_price]
        offers = [offer for offer in offers
                  if not re.search("used|refurbished|damaged", offer[3], re.I)
                  and not re.search("outofstock|soldout|discontinued", offer[2], re.I)]
        if not offers:
            return None
        price, found_currency = min(offers, key=lambda offer: offer[0])[:2]
    elif meta_price:
        if re.search("out ?of ?stock|oos",
                     page.meta.get("product:availability", ""), re.I):
            return None
        price = meta_price
        found_currency = page.meta.get("product:price:currency") \
            or page.meta.get("og:price:currency") or page.meta.get("pricecurrency")
    else:
        raise PriceError("has no price this app can read")
    _check_currency(found_currency, currency)
    return {"price": price, "store": host_of(url), "url": url, "title": title}


def from_page(url, currency):
    return parse_page(fetch(url), url, currency)


# ------------------------------------------------------------ Google Shopping

def _squash(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def title_matches(name, title, exclude=""):
    """Every word of the item name must be in the title, and no excluded word."""
    tokens = {_squash(token) for token in re.split(r"[\s,/()|:]+", title)}
    tokens |= set(re.findall(r"[a-z0-9]+", title.lower()))
    whole = _squash(title)

    def has(word):
        return word in tokens or (len(word) >= 5 and word in whole)

    wanted = [word for word in map(_squash, name.split()) if word]
    banned = {_squash(word) for word in exclude.replace(",", " ").split()} - {""}
    banned |= NOT_NEW - set(wanted)
    return all(map(has, wanted)) and not any(word in tokens for word in banned)


def parse_search(data, name, min_price=None, exclude=""):
    offers = []
    for result in data.get("shopping_results") or []:
        price = to_cents(result.get("extracted_price"))
        # Installment listings show a monthly amount, not the price.
        if (not price or result.get("installment") or result.get("second_hand_condition")
                or not title_matches(name, result.get("title") or "", exclude)):
            continue
        offers.append({"price": price, "store": result.get("source") or "Unknown store",
                       "url": result.get("link") or result.get("product_link") or "",
                       "title": result.get("title") or ""})
    if min_price:
        return [offer for offer in offers if offer["price"] >= min_price]
    if len(offers) >= 3:
        # Cases and spare parts often match the name; they're far below the typical price.
        typical = statistics.median(offer["price"] for offer in offers)
        offers = [offer for offer in offers if offer["price"] >= typical / 2]
    return offers


def from_search(name, key, currency, min_price=None, exclude=""):
    data = fetch_json(SERPAPI_URL + "?" + urllib.parse.urlencode({
        "engine": "google_shopping", "q": name, "hl": "en",
        "gl": COUNTRY.get(currency, "us"), "api_key": key}))
    error = str(data.get("error") or "")
    if error and "any results" not in error:
        raise PriceError(f"said: {error[:150]}")
    return parse_search(data, name, min_price, exclude)


# ------------------------------------------------------------- Amazon (Keepa)

def parse_keepa(product, now=None):
    """Return (current price or None, [(unix time, price)]) for the past 365 days.

    The first point is the price already in force when the window opened.
    """
    csv = product.get("csv") or []
    # 1 = lowest new price from any seller (includes Amazon), 0 = Amazon itself.
    series = next((csv[i] for i in (1, 0) if len(csv) > i and csv[i]), [])
    start = (now or time.time()) - 365 * 86400
    points, before, current = [], None, None
    for minutes, price in zip(series[::2], series[1::2]):
        when = (minutes + 21564000) * 60
        current = price if price > 0 else None  # -1 means no offer
        if when <= start:
            before = current
        elif current:
            points.append((when, current))
    if before:
        points.insert(0, (start, before))
    return current, points


def from_keepa(url, key, currency):
    domain, site_currency = AMAZON[amazon_site(url)]
    _check_currency(site_currency, currency)
    match = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?![A-Z0-9])", url, re.I)
    if not match:
        raise PriceError("link has no product code; use one containing /dp/")
    data = fetch_json(KEEPA_URL + "?" + urllib.parse.urlencode(
        {"key": key, "domain": domain, "asin": match[1].upper()}))
    if data.get("error"):
        error = data["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise PriceError(f"(Keepa) said: {str(message)[:150]}")
    if not data.get("products"):
        raise PriceError("product was not found on Keepa")
    product = data["products"][0]
    current, points = parse_keepa(product)
    offer = current and {"price": current, "store": "Amazon", "url": url,
                         "title": product.get("title") or ""}
    return offer, points
