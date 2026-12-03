"""What's new in BeSync, newest first, for the home page. Add a line here with each change users notice.
Wrap the title and text in gettext_lazy(...) so they can be translated.

Each item: (date, title, text, url name or "" , url args)."""

from datetime import date
from django.utils.translation import gettext_lazy

NEWS = [
    (date(2026, 12, 4), gettext_lazy("Choose your language"),
     gettext_lazy("Settings › My preferences: pick the language of your BeSync screens. English for now; French, "
                  "Dutch, German and Spanish are coming."), "sales:settings", ()),
    (date(2026, 12, 3), gettext_lazy("Low-stock rules by sell-through"),
     gettext_lazy("Settings › Inventory: set low-stock quantities by BrickLink sell-through rate (parts and minifigs/sets "
     "separately), so you don't have to fill in every lot. A lot's own \"Low stock at\" still wins."),
     "sales:settings", ()),
    (date(2026, 12, 3), gettext_lazy("More inventory settings"),
     gettext_lazy("Settings › Inventory: a quantity safety margin from a quantity you choose, fix marketplace differences "
     "automatically, how a purchase total is spread, a price floor (with a filter for lots under it), low-stock "
     "alerts and archiving long sold-out lots."), "sales:settings", ()),
    (date(2026, 12, 3), gettext_lazy("Inventory settings"),
     gettext_lazy("Settings › Inventory: one or several bins per lot, uppercase bins, the old bin for items that come back, "
     "lock the price of lots with a comment, new lots on sale or in the stockroom, and new lots priced by the "
     "price formula."), "sales:settings", ()),
    (date(2026, 12, 3), gettext_lazy("Inventory backups and restore"),
     gettext_lazy("Inventory › Backups: save your whole inventory with a note (\"Before repricing\") and restore it later. "
     "Restore lets you pick what to put back (prices, lot details, locations, quantities) and shows every "
     "change first. Applying the price formula makes a backup first."), "inventory:backups", ()),
    (date(2026, 12, 3), gettext_lazy("Export your inventory"),
     gettext_lazy("Inventory › Export: the lots matching your filters as Excel, CSV, BrickLink XML or BrickStore (.bsx)."),
     "inventory:list", ()),
    (date(2026, 12, 3), gettext_lazy("Photo search: pick a camera, use your phone, auto-recognize"),
     gettext_lazy("Photo search now lets you switch between cameras (remembered), use your phone as the camera (scan the "
     "QR code or type the short code; the matches show on the computer and the phone), and Auto-recognize: "
     "the photo is taken by itself once an item lies still under the camera."), "inventory:list", ()),
    (date(2026, 12, 3), gettext_lazy("Filter and sort on the smart price"),
     gettext_lazy("Inventory › Smart price filter: lots where the price formula suggests a higher or lower price (at least "
     "x% away), the same price, or none, and by the market's sell-through rate. The Smart price, 6m avg and STR "
     "columns now sort too."), "inventory:list", ()),
    (date(2026, 12, 3), gettext_lazy("Choose your inventory columns"),
     gettext_lazy("Inventory › Columns: tick the columns you want (smart price, 6-month average, sell-through, last sold, "
     "sold quantity, sale %, bulk, comments, profit…) and drag them into your order. Click any header to sort, "
     "click again to reverse."), "inventory:list", ()),
    (date(2026, 12, 3), gettext_lazy("More inventory filters and photo search"),
     gettext_lazy("Inventory: filter by colour, category, quantity (and bulk), price (on sale, price lock), purchase and "
     "notes, each list showing how many lots match. Photo search sends a photo to Brickognize and shows what "
     "you have of each match."), "inventory:list", ()),
    (date(2026, 12, 3), gettext_lazy("BeSync tab badge, every Status page refreshes"),
     gettext_lazy("The BeSync tab shows a badge when BeSync is down, has an incident or maintenance, or runs failed in the "
     "last 24 hours. Every Status page now says when it was checked and refreshes every minute."),
     "sales:status_besync", ()),
    (date(2026, 12, 3), gettext_lazy("Why did a background job fail?"),
     gettext_lazy("Status › BeSync › click a job: each failed run in plain words (marketplace too slow, error on their side, "
     "login refused, stopped by an update…), what to do, and whether the marketplace's website was down then."),
     "sales:status_besync", ()),
    (date(2026, 12, 3), gettext_lazy("BeSync's own status"),
     gettext_lazy("Status › BeSync: is BeSync up (checked from outside by HetrixTools), did its background work run, any "
     "incident or planned maintenance, and which version runs. Open incidents also show on the home page."),
     "sales:status_besync", ()),
    (date(2026, 12, 3), gettext_lazy("Trends"),
     gettext_lazy("Status › Trends: your stock and sales (value, units, lots, orders, revenue, average per day), and per "
     "marketplace the home page answer time, the API calls and the nightly check differences, by month, quarter "
     "or year, compared with the period before. Stock and sales are kept every night, with no end date."), "sales:status_trends", ()),
    (date(2026, 12, 3), gettext_lazy("A year of website history"),
     gettext_lazy("BeSync now keeps a year of website checks. The history page shows them per month, quarter or year, with "
     "the uptime and outages of the chosen period."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Website history and info balloons"),
     gettext_lazy("Click a marketplace's website bar for 30 days of history: a bar per day, each check of a day, and the outages. "
     "The ⓘ balloons on the Status page explain what each badge, bar and number means."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Your logo on the home page"),
     gettext_lazy("Settings › My shop: upload your shop's logo and name; they show in the middle of the home page."), "sales:settings", ()),
    (date(2026, 12, 3), gettext_lazy("Price formula moved to Settings"),
     gettext_lazy("Settings now has three tabs: My preferences, Marketplace pricing and Price formula."), "inventory:pricing", ()),
    (date(2026, 12, 3), gettext_lazy("Home page"),
     gettext_lazy("One place for every menu, today's numbers, the marketplace status and this news."), "", ()),
    (date(2026, 12, 3), gettext_lazy("Open orders in the marketplace check"),
     gettext_lazy("Lots where a marketplace still counts an open order get their own group, and the lot page lists the orders "
     "that reserve units."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Marketplace check explained, with CSV"),
     gettext_lazy("See the differences per marketplace with what each means and what to do, and download them for Excel, "
     "one marketplace or all."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Ignored alerts come back when they change"),
     gettext_lazy("An ignored alert shows again when the count, the error or the outage changes."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Website checks"),
     gettext_lazy("BeSync checks the home page of each marketplace every 5 minutes: up, slow or down."), "sales:status", ()),
    (date(2026, 12, 3), gettext_lazy("Status page"),
     gettext_lazy("Marketplace health, last and next syncs, background jobs and the problems to tackle."), "sales:status", ()),
    (date(2026, 12, 2), gettext_lazy("Smart price, explained"),
     gettext_lazy("The lot page shows how the smart price is built, also for lots with a locked price."), "inventory:pricing", ()),
    (date(2026, 12, 2), gettext_lazy("Set themes from Brickset"),
     gettext_lazy("Sets get their Brickset theme and subtheme, and BrickLink categories their parents."), "inventory:list", ()),
]


def latest(n: int = 6):
    from django.urls import reverse

    return [{"date": d, "title": t, "text": x, "url": reverse(u, args=a) if u else ""} for d, t, x, u, a in NEWS[:n]]
