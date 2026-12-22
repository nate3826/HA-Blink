"""Saved items, price history, and the on-sale rule."""
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from prices import amazon_site

YEAR = 365 * 86400
OFFER_TTL = 3 * 86400       # a store that stops responding keeps its last price this long
REALERT_AFTER = 7 * 86400   # a sale that ends and restarts sooner is the same sale

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, links TEXT NOT NULL DEFAULT '[]',
  known_low INTEGER, min_price INTEGER, exclude TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, known_low_at REAL,
  checked REAL NOT NULL DEFAULT 0, searched REAL NOT NULL DEFAULT 0,
  errors TEXT NOT NULL DEFAULT '[]',
  was_on_sale INTEGER NOT NULL DEFAULT 0, alerted REAL, alerted_price INTEGER);
CREATE TABLE IF NOT EXISTS offers (
  item INTEGER NOT NULL REFERENCES items ON DELETE CASCADE, source TEXT NOT NULL,
  price INTEGER NOT NULL, store TEXT, url TEXT, title TEXT, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS history (
  item INTEGER NOT NULL REFERENCES items ON DELETE CASCADE, source TEXT NOT NULL,
  day TEXT NOT NULL, price INTEGER NOT NULL, PRIMARY KEY (item, source, day));
-- Highest "best price anywhere" seen each day, to tell a real drop from a steady price.
CREATE TABLE IF NOT EXISTS peaks (
  item INTEGER NOT NULL REFERENCES items ON DELETE CASCADE,
  day TEXT NOT NULL, price INTEGER NOT NULL, PRIMARY KEY (item, day));
"""


def day(when):
    return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%d")


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    # settings
    def settings(self):
        with self.db() as db:
            return {row["key"]: row["value"] for row in db.execute("SELECT * FROM settings")}

    def save_settings(self, values):
        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO settings VALUES (?, ?)", values.items())

    # items
    def items(self):
        with self.db() as db:
            return [self._item(row) for row in db.execute("SELECT * FROM items ORDER BY id DESC")]

    def item(self, item_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return row and self._item(row)

    @staticmethod
    def _item(row):
        return {**dict(row), "links": json.loads(row["links"]), "errors": json.loads(row["errors"])}

    def add(self, fields, now=None):
        now = now or time.time()
        with self.db() as db:
            return db.execute(
                "INSERT INTO items (name, links, known_low, min_price, exclude, created, known_low_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fields["name"], json.dumps(fields["links"]), fields["known_low"],
                 fields["min_price"], fields["exclude"], now, now)).lastrowid

    def edit(self, item_id, fields, now=None):
        now = now or time.time()
        old = self.item(item_id)
        stale = [link for link in old["links"] if link not in fields["links"]]
        if any(map(amazon_site, stale)):
            stale.append("amazon")
        if any(old[key] != fields[key] for key in ("name", "min_price", "exclude")):
            stale.append("search")  # those prices were matched under the old rules
        with self.db() as db:
            db.execute("UPDATE items SET name = ?, links = ?, known_low = ?, min_price = ?,"
                       " exclude = ?, searched = 0 WHERE id = ?",
                       (fields["name"], json.dumps(fields["links"]), fields["known_low"],
                        fields["min_price"], fields["exclude"], item_id))
            if old["known_low"] != fields["known_low"]:
                db.execute("UPDATE items SET known_low_at = ? WHERE id = ?", (now, item_id))
            for source in stale:
                db.execute("DELETE FROM offers WHERE item = ? AND source = ?", (item_id, source))
                db.execute("DELETE FROM history WHERE item = ? AND source = ?", (item_id, source))
            if stale:
                db.execute("DELETE FROM peaks WHERE item = ?", (item_id,))

    def delete(self, item_id):
        with self.db() as db:
            db.execute("DELETE FROM items WHERE id = ?", (item_id,))

    # prices
    def record(self, item_id, source, offers, points=(), now=None):
        """Replace a source's current offers and add them to the history."""
        now = now or time.time()
        points = [*points, *((now, offer["price"]) for offer in offers)]
        with self.db() as db:
            db.execute("DELETE FROM offers WHERE item = ? AND source = ?", (item_id, source))
            db.executemany("INSERT INTO offers VALUES (?, ?, ?, ?, ?, ?, ?)", [
                (item_id, source, o["price"], o["store"], o["url"], o["title"], now)
                for o in offers])
            db.executemany(
                "INSERT INTO history VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE"
                " SET price = min(price, excluded.price)",
                [(item_id, source, day(when), price) for when, price in points])

    def finish_check(self, item_id, errors, searched, now=None):
        now = now or time.time()
        with self.db() as db:
            db.execute("UPDATE items SET checked = ?, errors = ?,"
                       " searched = CASE WHEN ? THEN ? ELSE searched END WHERE id = ?",
                       (now, json.dumps(errors), searched, now, item_id))
            best = db.execute("SELECT min(price) FROM offers WHERE item = ? AND seen > ?",
                              (item_id, now - OFFER_TTL)).fetchone()[0]
            if best:
                db.execute("INSERT INTO peaks VALUES (?, ?, ?) ON CONFLICT DO UPDATE"
                           " SET price = max(price, excluded.price)", (item_id, day(now), best))
            for table in ("history", "peaks"):
                db.execute(f"DELETE FROM {table} WHERE item = ? AND day < ?",
                           (item_id, day(now - YEAR)))

    def status(self, item, now=None):
        """Work out where the current best price sits against the 365-day low."""
        now = now or time.time()
        since = day(now - YEAR)
        with self.db() as db:
            offers = [dict(row) for row in db.execute(
                "SELECT price, store, url, title FROM offers WHERE item = ? AND seen > ?"
                " ORDER BY price", (item["id"], now - OFFER_TTL))]
            low = db.execute("SELECT price, day FROM history WHERE item = ? AND day >= ?"
                             " ORDER BY price, day DESC LIMIT 1", (item["id"], since)).fetchone()
            sources = [row[0] for row in db.execute(
                "SELECT DISTINCT source FROM history WHERE item = ?", (item["id"],))]
            peak = db.execute("SELECT max(price) FROM peaks WHERE item = ? AND day >= ?",
                              (item["id"], since)).fetchone()[0]
        low = dict(low) if low else None
        known = item["known_low"] if item["known_low"] and now - item["known_low_at"] < YEAR else None
        if known and (not low or known < low["price"]):
            low = {"price": known, "day": None}
        # Do we really know the yearly low, or only what we've seen since it was added?
        full_year = bool(known) or "amazon" in sources or now - item["created"] >= YEAR

        state = "waiting"
        if offers:
            price = offers[0]["price"]
            near_low = price * 10 <= low["price"] * 11
            dropped = bool(peak) and price * 10 <= peak * 9
            state = "high" if not near_low else \
                "sale" if full_year or dropped else "learning"
        return {"state": state, "offers": offers, "low": low, "full_year": full_year,
                "threshold": low and low["price"] * 11 // 10}

    # alerts
    def should_alert(self, item, status, now=None):
        now = now or time.time()
        if status["state"] != "sale":
            return False
        if not item["alerted"]:
            return True
        price = status["offers"][0]["price"]
        if price * 100 <= item["alerted_price"] * 95:  # noticeably cheaper than last time
            return True
        return not item["was_on_sale"] and now - item["alerted"] > REALERT_AFTER

    def set_on_sale(self, item_id, on_sale):
        with self.db() as db:
            db.execute("UPDATE items SET was_on_sale = ? WHERE id = ?", (on_sale, item_id))

    def mark_alerted(self, item_id, price, now=None):
        with self.db() as db:
            db.execute("UPDATE items SET alerted = ?, alerted_price = ? WHERE id = ?",
                       (now or time.time(), price, item_id))
