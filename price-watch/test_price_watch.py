import json
import tempfile
import unittest
from unittest import mock

import prices
from app import App

DAY = 86400
NOW = 1_800_000_000


def page(data, extra=""):
    return f'<html><head>{extra}<script type="application/ld+json">{json.dumps(data)}</script></head></html>'


def product(**offer):
    return {"@type": "Product", "name": "Thing", "offers": {"@type": "Offer", "priceCurrency": "USD", **offer}}


class Parsing(unittest.TestCase):
    def price(self, text, url="https://shop.test/p"):
        offer = prices.parse_page(text, url, "USD")
        return offer and offer["price"]

    def test_numbers(self):
        for text, cents in [("$1,299.00", 129900), ("1.299,00", 129900), (19.99, 1999),
                            ("1,299", 129900), ("12,5", 1250), ("0", None), ("n/a", None), (None, None)]:
            self.assertEqual(prices.to_cents(text), cents, text)

    def test_json_ld(self):
        self.assertEqual(self.price(page(product(price="49.99"))), 4999)
        self.assertEqual(self.price(page({"@graph": [{"@type": "WebPage"}, product(price=50)]})), 5000)
        self.assertEqual(self.price(page({"@type": "Product", "offers": {
            "@type": "AggregateOffer", "lowPrice": "10", "highPrice": "20"}})), 1000)

    def test_variant_matching_the_link_wins(self):
        data = {"@type": "ProductGroup", "hasVariant": [
            {**product(price=10), "url": "https://shop.test/p?v=1"},
            {**product(price=30), "url": "https://shop.test/p?v=2"}]}
        self.assertEqual(self.price(page(data), "https://shop.test/p?v=2"), 3000)

    def test_out_of_stock_and_used_are_not_offers(self):
        self.assertIsNone(self.price(page(product(price=5, availability="https://schema.org/OutOfStock"))))
        self.assertIsNone(self.price(page(product(price=5, itemCondition="https://schema.org/UsedCondition"))))

    def test_meta_fallback_and_errors(self):
        self.assertEqual(self.price('<meta property="product:price:amount" content="7.50">'), 750)
        with self.assertRaises(prices.PriceError):
            self.price("<html></html>")
        with self.assertRaises(prices.PriceError):
            self.price(page(product(price=5, priceCurrency="EUR")))

    def test_search_filtering(self):
        def hit(title, price, **more):
            return {"title": title, "extracted_price": price, "source": "S", "link": "https://s.test", **more}
        data = {"shopping_results": [
            hit("Sony WH-1000XM5 Headphones", 300), hit("Sony WH1000XM5 Black", 320),
            hit("Sony WH-1000XM5", 310), hit("Ear pads for Sony WH-1000XM5", 15),
            hit("Sony WH-1000XM4", 200), hit("Sony WH-1000XM5 (Renewed)", 180),
            hit("Sony WH-1000XM5", 170, second_hand_condition="used"),
            hit("Sony WH-1000XM5", 20, installment={"period": 24})]}
        self.assertEqual([o["price"] for o in prices.parse_search(data, "Sony WH-1000XM5")],
                         [30000, 32000, 31000])

    def test_keepa(self):
        def minutes(days_ago):
            return (NOW - days_ago * DAY) // 60 - 21564000
        history = [minutes(500), 100, minutes(400), 9000, minutes(100), 7000, minutes(50), -1, minutes(5), 8000]
        current, points = prices.parse_keepa({"csv": [None, history]}, NOW)
        self.assertEqual(current, 8000)
        self.assertEqual([p for _, p in points], [9000, 7000, 8000])  # the 500-day-old low is out


class Rule(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = App(folder.name + "/t.db")
        self.store = self.app.store

    def add(self, **fields):
        return self.store.add({"name": "Thing", "links": ["https://a.test"], "known_low": None,
                               "min_price": None, "exclude": "", **fields}, NOW)

    def see(self, item_id, price, days, source="a"):
        now = NOW + days * DAY
        if price:
            self.store.record(item_id, source, [
                {"price": price, "store": source, "url": "", "title": ""}], now=now)
        self.store.finish_check(item_id, [], False, now)
        return self.store.status(self.store.item(item_id), now)

    def test_exactly_ten_percent_with_known_low(self):
        item = self.add(known_low=10000)
        self.assertEqual(self.see(item, 11001, 0)["state"], "high")
        self.assertEqual(self.see(item, 11000, 1)["state"], "sale")

    def test_full_year_from_amazon(self):
        item = self.add()
        self.store.record(item, "amazon", [], [(NOW - 300 * DAY, 5000)], NOW)
        self.assertEqual(self.see(item, 5400, 0)["state"], "sale")
        self.assertEqual(self.see(item, 5600, 1)["state"], "high")

    def test_new_item_needs_a_real_drop(self):
        item = self.add()
        self.assertEqual(self.see(item, 10000, 0)["state"], "learning")
        self.assertEqual(self.see(item, 9500, 5)["state"], "learning")
        self.assertEqual(self.see(item, 9000, 6)["state"], "sale")

    def test_low_expires_after_365_days(self):
        item = self.add()
        self.see(item, 5000, 0)
        self.assertEqual(self.see(item, 8000, 365)["low"]["price"], 5000)
        status = self.see(item, 8000, 366)
        self.assertEqual((status["low"]["price"], status["state"]), (8000, "sale"))

    def test_brief_store_outage_keeps_price(self):
        item = self.add()
        self.see(item, 8000, 0)
        self.assertEqual(self.see(item, 10000, 1, "b")["offers"][0]["price"], 8000)
        self.assertEqual(self.see(item, None, 3.5)["offers"][0]["price"], 10000)

    def test_alert_repeats(self):
        item = self.add(known_low=10000)

        def should(price, days):
            status = self.see(item, price, days)
            row = self.store.item(item)
            alert = self.store.should_alert(row, status, NOW + days * DAY)
            if alert:
                self.store.mark_alerted(item, price, NOW + days * DAY)
            self.store.set_on_sale(item, status["state"] == "sale")
            return alert
        self.assertTrue(should(10800, 0))
        self.assertFalse(should(10700, 1))   # same sale
        self.assertTrue(should(10000, 2))    # much cheaper
        self.assertFalse(should(15000, 3))   # over
        self.assertFalse(should(10500, 4))   # flapping
        self.assertFalse(should(15000, 20))
        self.assertTrue(should(10500, 21))   # new sale

    def test_failed_notification_is_retried(self):
        item = self.store.add({"name": "Thing", "links": ["https://a.test"], "known_low": 10000,
                               "min_price": None, "exclude": ""})
        offer = {"price": 10000, "store": "a", "url": "https://a.test", "title": ""}
        self.store.save_settings({"ntfy_topic": "t"})
        with mock.patch("prices.from_page", return_value=offer), mock.patch("app.post_json") as post:
            post.side_effect = OSError("down")
            self.app.check(item)
            self.assertIsNone(self.store.item(item)["alerted"])
            post.side_effect = None
            self.app.check(item)
            self.app.check(item)
            self.assertEqual(post.call_count, 2)

    def test_editing_drops_history_of_removed_links(self):
        link = "https://www.amazon.com/dp/B000000000"
        item = self.add(links=[link])
        self.store.record(item, link, [], [(NOW, 5000)], NOW)
        self.store.record(item, "amazon", [], [(NOW, 4000)], NOW)
        self.store.edit(item, {"name": "Thing", "links": ["https://b.test"], "known_low": None,
                               "min_price": None, "exclude": ""}, NOW)
        self.assertIsNone(self.store.status(self.store.item(item), NOW)["low"])


if __name__ == "__main__":
    unittest.main()
