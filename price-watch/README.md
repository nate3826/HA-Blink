# Price Watch

Add an item and get a phone notification when it's on sale. "On sale" means the
best price found is **within 10% of the lowest price in the past 365 days**.

## Run it

It has to stay running to check prices, so use a machine that's always on.

**Home Assistant (OS or Supervised):** in the add-on (app) store, open ⋮ →
Repositories, add `https://github.com/nate3826/ha-blink`, install **Price Watch**
and start it. The files must be on the repository's default branch.
In Price Watch's Settings, enter your phone's notify action, such as
`notify.mobile_app_my_phone`.

**Anywhere with Python 3.10+:** run `python3 app.py` and open
<http://127.0.0.1:8099>. For notifications, install the free
[ntfy](https://ntfy.sh) app, subscribe to a hard-to-guess topic, and enter it in
Settings. The page has no login, so don't expose it to the internet. To reach it
from other devices at home, start it with `HOST=0.0.0.0`.

## Where prices come from

| Source | Needs | Covers | Price history |
| --- | --- | --- | --- |
| Store links | Nothing | Stores that publish a readable price; some large ones block apps | From the day you add it |
| Search by name | [SerpApi](https://serpapi.com) key | Many stores, through Google Shopping | From the day you add it |
| Amazon links | [Keepa API](https://keepa.com/#!api) key (paid) | Amazon | Full 365 days |

Links are checked every 6 hours. Name searches run once a day per item, about 30
searches a month each, plus one each time you add, edit or press **Check now**.
Shipping and tax aren't counted.

## How alerts work

* If the yearly low is known (from Keepa, a low you typed in, or a year of
  tracking), the 10% rule is applied exactly.
* Otherwise the price must also have dropped at least 10% since you added the
  item. Without this, every new item would look on sale, because its first price
  is also its lowest. Type in the yearly low under **More options** to skip this;
  price history sites such as camelcamelcamel show it for Amazon.
* You get one alert per sale, and another if the price falls 5% or more further.
* Search results must contain every word of the item's name. Used items and
  results under half the typical price are ignored. Setting **Ignore search
  results below** replaces the half-price cutoff.

## Tests

`python3 -m unittest`
