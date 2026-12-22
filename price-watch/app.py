"""Price Watch: web page, scheduler and notifications. Standard library only."""
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import prices
from store import Store

log = logging.getLogger("price-watch")
HERE = Path(__file__).parent
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")  # set when run by Home Assistant
HA_API = "http://supervisor/core/api"
INGRESS_IP = "172.30.32.2"

CHECK_EVERY = 6 * 3600
SEARCH_EVERY = 24 * 3600  # searches use up a monthly quota
SECRETS = ("serpapi_key", "keepa_key")
DEFAULTS = {"currency": "USD", "ntfy_server": "https://ntfy.sh", "ntfy_topic": "",
            "ha_service": "", "serpapi_key": "", "keepa_key": ""}


class BadInput(Exception):
    pass


def post_json(url, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=20) as response:
        response.read()


class App:
    def __init__(self, path):
        self.store = Store(path)
        self.lock = threading.Lock()  # one check or edit at a time

    def settings(self):
        return {**DEFAULTS, **self.store.settings()}

    # ------------------------------------------------------------ checking
    def check(self, item_id, force=False):
        with self.lock:
            item = self.store.item(item_id)
            if not item:
                return
            settings, errors, searched = self.settings(), [], False
            for link in item["links"]:
                try:
                    if prices.amazon_site(link):
                        if not settings["keepa_key"]:
                            raise prices.PriceError("needs a Keepa key (see Settings)")
                        offer, points = prices.from_keepa(
                            link, settings["keepa_key"], settings["currency"])
                        # History is shared by all Amazon links and marks a known full year.
                        self.store.record(item_id, link, [offer] if offer else [])
                        self.store.record(item_id, "amazon", [], points)
                    else:
                        offer = prices.from_page(link, settings["currency"])
                        self.store.record(item_id, link, [offer] if offer else [])
                except prices.PriceError as err:
                    errors.append(f"{prices.host_of(link)} {err}")
                except Exception:
                    log.exception("Unexpected problem reading %s", link)
                    errors.append(f"{prices.host_of(link)} could not be understood")
            search_due = force or time.time() - item["searched"] >= SEARCH_EVERY
            if settings["serpapi_key"] and search_due:
                try:
                    self.store.record(item_id, "search", prices.from_search(
                        item["name"], settings["serpapi_key"], settings["currency"],
                        item["min_price"], item["exclude"]))
                    searched = True
                except prices.PriceError as err:
                    errors.append(f"Store search {err}")
                except Exception:
                    log.exception("Unexpected problem searching for %s", item["name"])
                    errors.append("Store search reply could not be understood")
            self.store.finish_check(item_id, errors, searched)
            self.alert(item_id)

    def alert(self, item_id):
        item = self.store.item(item_id)
        status = self.store.status(item)
        if self.store.should_alert(item, status):
            try:
                sent = self.notify(*self.message(item, status),
                                   url=status["offers"][0]["url"])
            except Exception as err:
                log.warning("Notification failed, will retry next check: %s", err)
                return
            if not sent:
                return
            self.store.mark_alerted(item_id, status["offers"][0]["price"])
        self.store.set_on_sale(item_id, status["state"] == "sale")

    def message(self, item, status):
        best, low = status["offers"][0], status["low"]
        currency = self.settings()["currency"]

        def money(cents):
            return f"{cents / 100:,.2f} {currency}"
        if best["price"] <= low["price"]:
            where = "its lowest price"
        else:
            where = f"{(best['price'] / low['price'] - 1) * 100:.0f}% above its low of {money(low['price'])}"
        period = "in the past 365 days" if status["full_year"] \
            else f"since you added it on {time.strftime('%Y-%m-%d', time.gmtime(item['created']))}"
        return (f"On sale: {item['name']}",
                f"{money(best['price'])} at {best['store']}, {where} {period}.")

    def notify(self, title, text, url=""):
        """Send to every configured channel. True if at least one was sent."""
        settings, sent, failure = self.settings(), False, None
        if settings["ntfy_topic"]:
            body = {"topic": settings["ntfy_topic"], "title": title, "message": text}
            if url:
                body["click"] = url
            try:
                post_json(settings["ntfy_server"], body)
                sent = True
            except OSError as err:
                failure = f"ntfy: {err}"
        if SUPERVISOR_TOKEN and settings["ha_service"]:
            body = {"title": title, "message": text}
            if url:
                body["data"] = {"url": url, "clickAction": url}  # iOS, Android
            try:
                post_json(f"{HA_API}/services/notify/{settings['ha_service']}", body,
                          SUPERVISOR_TOKEN)
                sent = True
            except OSError as err:
                failure = f"Home Assistant: {err}"
        if failure:
            log.warning("%s", failure)
            if not sent:
                raise RuntimeError(failure)
        return sent

    def run_scheduler(self):
        while True:
            try:
                for item in self.store.items():
                    if time.time() - item["checked"] >= CHECK_EVERY:
                        self.check(item["id"])
            except Exception:
                log.exception("Scheduled check failed")
            time.sleep(60)

    # --------------------------------------------------------- web requests
    def overview(self):
        settings = self.settings()
        keys = ("id", "name", "links", "known_low", "min_price", "exclude", "checked", "errors")
        items = []
        for item in self.store.items():
            status = self.store.status(item)
            status["offers"] = status["offers"][:5]
            items.append({**{key: item[key] for key in keys}, **status})
        public = {key: value for key, value in settings.items() if key not in SECRETS}
        public.update({f"has_{key}": bool(settings[key]) for key in SECRETS})
        public["in_home_assistant"] = bool(SUPERVISOR_TOKEN)
        return {"items": items, "settings": public}

    def item_fields(self, body):
        name = str(body.get("name") or "").strip()[:200]
        if not name:
            raise BadInput("Give the item a name.")
        links = []
        for link in body.get("links") or []:
            link = str(link).strip()
            if not link:
                continue
            try:
                valid = re.match(r"https?://", link, re.I) and prices.host_of(link)
            except ValueError:
                valid = False
            if not valid or re.search(r"\s", link):
                raise BadInput(f"Not a web link: {link[:80]}")
            if link not in links:
                links.append(link)
        if not links and not self.settings()["serpapi_key"]:
            raise BadInput("Add at least one store link, or add a SerpApi key in Settings"
                           " to search stores by name.")
        fields = {"name": name, "links": links[:20], "exclude": str(body.get("exclude") or "")[:300]}
        for key in ("known_low", "min_price"):
            fields[key] = prices.to_cents(body.get(key))
            if fields[key] is None and str(body.get(key) or "").strip():
                raise BadInput(f"Not a price: {str(body[key])[:40]}")
        return fields

    def save_settings(self, body):
        values = {key: str(body[key]).strip() for key in DEFAULTS if key in body}
        for key in SECRETS:  # blank means "keep the saved key"
            if not values.get(key):
                values.pop(key, None)
            if body.get(f"clear_{key}"):
                values[key] = ""
        if "currency" in values:
            values["currency"] = values["currency"].upper()
            if not re.fullmatch("[A-Z]{3}", values["currency"]):
                raise BadInput("Currency must be a 3-letter code such as USD.")
            if values["currency"] != self.settings()["currency"] and self.store.items():
                raise BadInput("Remove your items before changing currency; "
                               "their price history is in the old one.")
        if values.get("ntfy_topic") and not re.fullmatch(r"[\w-]{1,64}", values["ntfy_topic"], re.A):
            raise BadInput("The ntfy topic can only use letters, numbers, - and _.")
        if values.get("ha_service"):
            values["ha_service"] = values["ha_service"].removeprefix("notify.")
            if not re.fullmatch(r"\w+", values["ha_service"], re.A):
                raise BadInput("The notify action should look like notify.mobile_app_my_phone.")
        if "ntfy_server" in values:
            values["ntfy_server"] = values["ntfy_server"] or DEFAULTS["ntfy_server"]
            if not re.match("https?://", values["ntfy_server"]):
                raise BadInput("The ntfy server must start with https://")
        self.store.save_settings(values)

    def handle(self, method, path, body):
        if (method, path) == ("GET", "/api/overview"):
            return self.overview()
        if (method, path) == ("PUT", "/api/settings"):
            self.save_settings(body)
            return {}
        if (method, path) == ("POST", "/api/test"):
            try:
                sent = self.notify("Price Watch", "Notifications are working.")
            except RuntimeError as err:
                raise BadInput(f"Could not send. {err}") from None
            if not sent:
                raise BadInput("Set up a notification method and save first.")
            return {}
        if (method, path) == ("POST", "/api/items"):
            item_id = self.store.add(self.item_fields(body))
            self.check(item_id, force=True)
            return {"id": item_id}
        match = re.fullmatch(r"/api/items/(\d{1,15})(/check)?", path)
        if match and self.store.item(int(match[1])):
            item_id = int(match[1])
            if method == "POST" and match[2]:
                self.check(item_id, force=True)
                return {}
            if method == "PUT" and not match[2]:
                fields = self.item_fields(body)
                with self.lock:
                    if self.store.item(item_id):
                        self.store.edit(item_id, fields)
                self.check(item_id, force=True)
                return {}
            if method == "DELETE" and not match[2]:
                with self.lock:
                    self.store.delete(item_id)
                return {}
        return None


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def respond(self):
            # Under Home Assistant, only its signed-in proxy may connect.
            if SUPERVISOR_TOKEN and self.client_address[0] != INGRESS_IP:
                return self.reply(403, {"error": "Open this from Home Assistant."})
            path = urllib.parse.urlsplit(self.path).path
            path = "/" + path.lstrip("/")
            if self.command == "GET" and path == "/":
                page = (HERE / "static" / "index.html").read_bytes()
                return self.reply(200, page, "text/html; charset=utf-8")
            body = {}
            if self.command != "GET":
                # Requiring JSON stops other websites from posting here through the browser.
                if self.headers.get_content_type() != "application/json":
                    return self.reply(415, {"error": "Expected JSON."})
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 <= length <= 100_000:
                        return self.reply(413, {"error": "Too much data."})
                    body = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    return self.reply(400, {"error": "Expected JSON."})
            try:
                result = app.handle(self.command, path, body)
            except BadInput as err:
                return self.reply(400, {"error": str(err)})
            except Exception:
                log.exception("Request failed")
                return self.reply(500, {"error": "Something went wrong; see the log."})
            if result is None:
                return self.reply(404, {"error": "Not found."})
            return self.reply(200, result)

        do_GET = do_POST = do_PUT = do_DELETE = respond

        def log_message(self, *args):
            pass

    return Handler


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data = Path(os.environ.get("DATA_DIR", HERE / "data"))
    data.mkdir(parents=True, exist_ok=True)
    app = App(data / "prices.db")
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8099"))
    server = ThreadingHTTPServer((host, port), make_handler(app))
    threading.Thread(target=app.run_scheduler, daemon=True).start()
    log.info("Price Watch is running at http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
