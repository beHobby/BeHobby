"""What's new in BeSync, newest first, for the home page. Add a line here with each change users notice.

Each item: (date, title, text, url name or "" , url args)."""

from datetime import date

NEWS = [
    (date(2026, 12, 6), "Orders: newest first",
     "On the Orders page every section (waiting for payment, on hold, to pick, to pack, packed) now lists the newest "
     "order first.", "sales:orders", ()),
    (date(2026, 12, 6), "Lot history: who, and filters",
     "The History tab on a lot now shows who made every change by hand (price, cost, quantities, location, comment, "
     "min price, pictures…) and \"automatic\" for orders, imports and repricing. Filter it by type and by dates.",
     "inventory:list", ()),
    (date(2026, 12, 6), "Forgot a field? Your typing stays",
     "When something is missing (like the reason for a cost change), BeSync now keeps what you typed and shows the "
     "warning in red right under the field, instead of at the top of the page. Saved and done messages are now "
     "green.", "", ()),
    (date(2026, 12, 6), "Your own pictures on a lot",
     "A lot page has a Pictures tab: add as many of your own photos as you like (drop them, choose files or use the "
     "phone camera). The catalogue picture stays the main one; choose Use as main on one of yours to replace it on "
     "the stock list, the lot page and the Counter Desk, and on the marketplaces you tick: "
     "behobby.com automatically; BrickLink and BrickOwl by hand (their APIs take no pictures), with a download at "
     "BrickLink's size.", "inventory:list", ()),
    (date(2026, 12, 6), "Picture zoom on the Counter Desk",
     "Hover a picture on the Counter Desk tiles or in the Add item window to see it big. On a phone or tablet, "
     "tap the picture in the Add item window.", "sales:counter", ()),
    (date(2026, 12, 6), "Counter Desk: parts first",
     "On the Counter Desk the tiles now go Parts, Minifigs, Instructions, Sets, Gear, Books: "
     "the most used first.", "sales:counter", ()),
    (date(2026, 12, 6), "Counter Desk filters apply at once",
     "Picking a type, condition, colour, category or sort on the Counter Desk now filters the tiles straight away, "
     "no Search click needed.", "sales:counter", ()),
    (date(2026, 12, 6), "Part 3001 instead of P 3001",
     "Items now show their type in words, like Bricqer: Part 3001, Set 10365-1, Minifig sw0001a, Gear, Book, "
     "Instruction, Original box. On the stock list, lot pages, purchases, part-outs, the Counter Desk and photo "
     "search. Searching for P3001 still works.", "inventory:list", ()),
    (date(2026, 12, 6), "Counter Desk: add from inventory",
     "The Counter Desk shows your stock as picture tiles (like Bricqer's Storefront): filter by type, condition, "
     "colour and category, sort, search or scan. Tap a tile to choose the quantity (− / +), change the price and "
     "add a comment before it goes in the basket.", "sales:counter", ()),
    (date(2026, 12, 5), "Photo search on the Counter Desk",
     "The Counter Desk has the same 📷 Photo search as the stock list (Brickognize): show a piece, minifig or set "
     "to the camera (or your phone) and pick the match to find it in your stock and add it to the basket.",
     "sales:counter", ()),
    (date(2026, 12, 5), "Counter Desk",
     "A till to sell over the counter or at a fair: search your stock or scan a set's barcode, change quantity "
     "or price per line, see the total and your profit, pick how the customer pays and press Create order. "
     "Nothing is reserved while you ring up; Create order checks the stock, takes it and updates your "
     "marketplaces. Its price follows the Counter Desk % in Marketplace pricing.", "sales:counter", ()),
    (date(2026, 12, 5), "Zoom on pictures",
     "Hold the mouse over a small picture (purchase lines, stock list, orders) to see it big next to it, and the picture on a lot page. On a "
     "phone or tablet, tap the picture; tap again to close.", "inventory:purchases", ()),
    (date(2026, 12, 5), "Choose what a part-out includes",
     "Counterpart items, alternate items and extra pieces each have a choice again: list them apart (not ticked) "
     "or leave them out. Extra pieces can also be added straight to the parts' quantities, with no Extra items "
     "section. Set your default in Settings › Inventory › Part-outs; the Part out page can change it each time.",
     "inventory:part_out", ()),
    (date(2026, 12, 5), "See the background prices come in",
     "On a part-out, the background BrickLink price fetch shows a bar with how many new lots have a price "
     "(e.g. 45 / 89). It updates by itself and fills the prices in on the lines, no reload needed.",
     "inventory:purchases", ()),
    (date(2026, 12, 5), "Counterparts, extras and alternates apart",
     "A part-out now lists counterpart items, extra pieces (the spares LEGO adds) and alternate items in their own "
     "sections under the parts, not ticked: tick the ones you keep (Tick all per section). Parting out a minifig or "
     "sub-set on a line does the same. They no longer need choosing on the Part out page.", "inventory:part_out", ()),
    (date(2026, 12, 5), "Type lines by hand",
     "On a purchase, every receipt that is not in stock yet has an Add a line row at the bottom: type, item number, "
     "colour, condition, quantity, paid, price and location. Add a receipt also has Type a line, to start a "
     "receipt by hand (handy after Start empty).", "inventory:purchases", ()),
    (date(2026, 12, 5), "Tick lines off while putting away",
     "On a purchase, every waiting line has Put away: press it once the pieces are in their bin (Undo if not). "
     "It only ticks the line off: nothing goes in stock or on sale until you press Put receipt in stock, which "
     "warns when lines are not ticked yet. Lines put away can be hidden or shown, and the colour filter shows "
     "only the colours you are sorting (several at once).", "inventory:purchases", ()),
    (date(2026, 12, 5), "One BrickLink market",
     "The BrickLink market is now one shop setting, in Settings › Price formula: smart prices, part-outs and the "
     "lot page all use it. The market list on a lot's Pricing details only shows another market for a look; "
     "it no longer changes anything. My preferences no longer has its own price guide market.", "inventory:pricing", ()),
    (date(2026, 12, 5), "Choose the columns of a purchase",
     "On a purchase, Columns (next to Receipt 1) opens the same Customize the view as the stock list: tick and "
     "drag the columns of the lines. Extra ones: In stock, Lot price, Smart price, 6m avg, STR, Line value, "
     "On cost, Profit, Comment and Note. Saved for you, separately from the stock list.", "inventory:purchases", ()),
    (date(2026, 12, 5), "BrickLink prices come in faster",
     "Fetching BrickLink prices for parted-out parts now asks BrickLink for several parts at the same time "
     "instead of one by one, so the Part out page and Fetch BrickLink prices finish several times faster. "
     "It uses the same number of BrickLink calls.", "inventory:part_out", ()),
    (date(2026, 12, 5), "See how far it got",
     "Part out, Fetch BrickLink prices, reading an invoice and bringing in an order now show a please-wait window "
     "with a moving bar and, where BeSync can count, how far it is (e.g. 9 / 20 inventories).", "inventory:part_out", ()),
    (date(2026, 12, 5), "A calmer look everywhere",
     "Orders, purchases, lots, settings, status and the home page now share the calm look of the stock list: thin "
     "borders, soft tabs, quiet pop-ups and fewer yellow blocks, so the main action stands out.", "", ()),
    (date(2026, 12, 5), "Calmer stock filters, several item types at once",
     "Inventory › Stock has one quiet search bar. The other filters sit behind Filters, and the ones you use show as "
     "chips you can take off with ×. Item types combine: click Gear and Books to see both.", "inventory:list", ()),
    (date(2026, 12, 5), "Part-out prices fetched for you",
     "After a part-out, or after parting out a minifig on a purchase, BeSync now fetches the missing BrickLink "
     "prices in the background (about 100 parts every 5 minutes). Parting out a minifig or sub-set asks you to "
     "confirm first. Turn the background fetch off in Settings › Inventory › Part-outs.", "sales:settings", ()),
    (date(2026, 12, 5), "Part-out defaults in Settings",
     "Settings › Inventory › Part-outs: choose once how new parts get their price, the fallback, rounding and "
     "whether new lots start in the stockroom. The Part out page starts from these. The parts' condition now follows "
     "the sets you tick (new sets give new parts). Choose to keep minifigs whole, take them apart, or take "
     "everything apart; or later, part out one minifig with Part out on its line, like in BrickStore. "
     "Split a line in two (you choose how many go on the new line) to part out only some, or to put some "
     "pieces in another bin.",
     "sales:settings", ()),
    (date(2026, 12, 4), "Purchases show the lot's bin",
     "On a purchase, the Location field of parts you already have now shows that lot's bin (e.g. A12) instead of "
     "\"keep\": leave it empty and the pieces go there, or type another bin to move the lot. Hover a line to see what you have in stock. On a part-out the paid and "
     "cost columns are left out until the parts are in stock (the cost comes from the sets).", "inventory:purchases", ()),
    (date(2026, 12, 4), "Part-out options and smart prices",
     "Part out: choose what to split (sub-sets and minifigs whole or parted), add counterparts, alternate items, "
     "the original instructions and box, and how new parts get a selling price: your smart price, BrickLink sales "
     "or for-sale averages (by lot or by quantity), or your own. No price in your market? BeSync steps up "
     "(e.g. Belgium → EU → Europe → worldwide), then tries your fallback, else leaves it for you. "
     "\"Fetch BrickLink prices\" on the part-out fetches what is missing. Round to 2 or 3 decimals, keep new lots "
     "in the stockroom, and give them a description. The list shows the sets marked to part out; switch to "
     "\"All sets\" to pick sets for sale too.", "inventory:part_out", ()),
    (date(2026, 12, 4), "Two stockrooms",
     "Sets kept to part out now show as \"Part-out stock\" (purple) in the stock list, apart from the stockroom of "
     "lots not published yet. Filter on either one; part-out stock shows \"not for sale\" instead of a price.",
     "inventory:list", ()),
    (date(2026, 12, 4), "Part out sets, from one purchase or many",
     "Inventory › Part out: tick sets from any purchase (in stock or still waiting), for example 2 from Amazon.de, "
     "3 from Amazon.nl and 3 from Bol.com, choose the condition, minifigs whole or parted and spare pieces, and "
     "BeSync brings in every part from the BrickLink inventory. What each set cost is spread over the parts. Mark "
     "sets bought to part out on a purchase, or move sets for sale to the part-out stock on their lot page: they "
     "wait there, never for sale.", "inventory:part_out", ()),
    (date(2026, 12, 4), "Calmer purchase pages",
     "Add stock first asks how the purchase comes in (order you bought, invoice or summary, file, pasted rows, or "
     "empty) and only shows what that needs. A purchase now has three tabs: Receipts, Details and Costs, with the key "
     "numbers on one line and one \"Add a receipt\" button for every way in.", "inventory:add", ()),
    (date(2026, 12, 4), "What AI reading costs",
     "Every invoice or order summary BeSync reads with Claude is now logged with its tokens and its cost. the new "
     "Settings › Billing page shows the reads and the cost per month, in US dollars and in euros, and every read "
     "with its purchase. BeSync's own fees will be shown there too.", "sales:billing", ()),
    (date(2026, 12, 4), "Supplier invoices read for you",
     "Upload a supplier invoice, order confirmation or order summary (PDF, photo or screenshot) in Add stock or on a purchase. BeSync reads the "
     "supplier, invoice no., date, currency, lines (set number, EAN), prices excl. VAT and shipping, and shows "
     "every line to check before it becomes a receipt.", "inventory:add", ()),
    (date(2026, 12, 4), "Purchases from orders you bought",
     "Bought on BrickLink? Type the order number in Add stock (or on a purchase) and BeSync brings in the seller, "
     "date, currency, items with the price you paid, and the shipping and charges as extra costs. Brick Owl works "
     "the same way where Brick Owl allows it.", "inventory:add", ()),
    (date(2026, 12, 4), "Purchases from Excel, CSV or pasted rows",
     "Besides BrickStore files, a receipt can now come from BeSync's Excel template, any Excel or CSV sheet, or rows "
     "pasted from a sheet or an e-mail. Columns are recognised by their header. Rows BeSync can't match (an unknown "
     "item number or colour name) are shown in orange to fix or skip, and your fix is remembered next time.",
     "inventory:add", ()),
    (date(2026, 12, 4), "Fair cost per piece on purchases",
     "Add shipping, payment fees, customs or travel as extra costs on a purchase, over the whole purchase or one "
     "receipt: each piece carries its fair part. Buy in USD, GBP or another currency at the ECB rate of the purchase "
     "date (or your own rate). Choose per purchase how costs are spread: selling price, market value, equally or by "
     "weight. When a change moves the cost of pieces already in stock, BeSync first shows old and new cost per lot "
     "and the effect on profit, and asks why.", "inventory:purchases", ()),
    (date(2026, 12, 4), "Purchases that arrive in parts",
     "Start a purchase with or without a BrickStore file, and add receipts as deliveries come in. Each receipt goes "
     "in stock on its own. The details (seller's order no., invoice no., notes, invoice total) can change at any "
     "time; a new total after stock spreads the costs again and is logged. Lots waiting in the stockroom get a "
     "Publish button per receipt.", "inventory:purchases", ()),
    (date(2026, 12, 4), "Order details kept after a BrickLink purge",
     "BrickLink removes an order's details about 6 months after the sale. BeSync keeps everything it already has "
     "(items, costs, address, payments, messages) and only marks the order as Purged.", "sales:archive", ()),
    (date(2026, 12, 4), "Archive per status, and purged BrickLink orders",
     "Orders › Archive now has Shipped / completed, Cancelled and Purged. Purged BrickLink orders (sales whose details "
     "BrickLink removed) are no longer counted as cancelled, and old orders never closed on the marketplace are "
     "completed.", "sales:archive", ()),
    (date(2026, 12, 4), "Marketplace order numbers everywhere",
     "Home, pick lists, packing lists, labels and messages now show the order number from BrickLink, "
     "Brick Owl or your shop, the one your buyer knows. Our own number stays on the order page.", "sales:orders", ()),
    (date(2026, 12, 4), "Past orders in the archive",
     "BeSync now brings in your orders from before BeSync (also filed BrickLink orders), oldest first, a few "
     "hundred per night. They never touch stock and show under Orders › Archive.", "sales:archive", ()),
    (date(2026, 12, 4), "Order archive",
     "Orders › Archive lists the orders that left the order lists: archived by hand, shipped or cancelled, "
     "with search and a marketplace filter. An archived order can be taken out of the archive again.",
     "sales:archive", ()),
    (date(2026, 12, 4), "Buyer feedback on the order",
     "Customer details now show since when someone is your customer and their BrickLink feedback "
     "(praise / neutral / complaint), with a warning for new buyers (fewer than 5) and for complaints.",
     "sales:orders", ()),
    (date(2026, 12, 4), "Same look on every page",
     "The condition pictogram (green N, outlined U) from Inventory is now used in orders, the Picker, pick and "
     "packing lists, audits and checks. Amounts always show the currency and incl./excl. VAT. On an order, Qty "
     "left sits in a pill like P / Q, the batch totals are on top of each batch, and Statistics shows the "
     "picking time.", "sales:orders", ()),
    (date(2026, 12, 4), "Every country in Settings › VAT",
     "All countries are now listed, with 0% VAT outside the EU, so you can set the name on labels before the first "
     "order from there. The EU and countries you sold to come first; \"Show all countries\" opens the rest.",
     "sales:settings", ()),
    (date(2026, 12, 3), "VAT per country and the OSS limit",
     "Settings › VAT: every EU country with its VAT rate, margin scheme and the name printed on labels; "
     "\"Update tax rates\" for OSS or not in one click; and how close your EU sales abroad are to the €10,000 "
     "One-Stop Shop limit this year (Status warns from 80%).", "sales:settings", ()),
    (date(2026, 12, 3), "Low-stock rules by sell-through",
     "Settings › Inventory: set low-stock quantities by BrickLink sell-through rate (parts and minifigs/sets "
     "separately), so you don't have to fill in every lot. A lot's own \"Low stock at\" still wins.",
     "sales:settings", ()),
    (date(2026, 12, 3), "More inventory settings",
     "Settings › Inventory: a quantity safety margin from a quantity you choose, fix marketplace differences "
     "automatically, how a purchase total is spread, a price floor (with a filter for lots under it), low-stock "
     "alerts and archiving long sold-out lots.", "sales:settings", ()),
    (date(2026, 12, 3), "Inventory settings",
     "Settings › Inventory: one or several bins per lot, uppercase bins, the old bin for items that come back, "
     "lock the price of lots with a comment, new lots on sale or in the stockroom, and new lots priced by the "
     "price formula.", "sales:settings", ()),
    (date(2026, 12, 3), "Inventory backups and restore",
     "Inventory › Backups: save your whole inventory with a note (\"Before repricing\") and restore it later. "
     "Restore lets you pick what to put back (prices, lot details, locations, quantities) and shows every "
     "change first. Applying the price formula makes a backup first.", "inventory:backups", ()),
    (date(2026, 12, 3), "Export your inventory",
     "Inventory › Export: the lots matching your filters as Excel, CSV, BrickLink XML or BrickStore (.bsx).",
     "inventory:list", ()),
    (date(2026, 12, 3), "Photo search: pick a camera, use your phone, auto-recognize",
     "Photo search now lets you switch between cameras (remembered), use your phone as the camera (scan the "
     "QR code or type the short code; the matches show on the computer and the phone), and Auto-recognize: "
     "the photo is taken by itself once an item lies still under the camera.", "inventory:list", ()),
    (date(2026, 12, 3), "Filter and sort on the smart price",
     "Inventory › Smart price filter: lots where the price formula suggests a higher or lower price (at least "
     "x% away), the same price, or none, and by the market's sell-through rate. The Smart price, 6m avg and STR "
     "columns now sort too.", "inventory:list", ()),
    (date(2026, 12, 3), "Choose your inventory columns",
     "Inventory › Columns: tick the columns you want (smart price, 6-month average, sell-through, last sold, "
     "sold quantity, sale %, bulk, comments, profit…) and drag them into your order. Click any header to sort, "
     "click again to reverse.", "inventory:list", ()),
    (date(2026, 12, 3), "More inventory filters and photo search",
     "Inventory: filter by colour, category, quantity (and bulk), price (on sale, price lock), purchase and "
     "notes, each list showing how many lots match. Photo search sends a photo to Brickognize and shows what "
     "you have of each match.", "inventory:list", ()),
    (date(2026, 12, 3), "BeSync tab badge, every Status page refreshes",
     "The BeSync tab shows a badge when BeSync is down, has an incident or maintenance, or runs failed in the "
     "last 24 hours. Every Status page now says when it was checked and refreshes every minute.",
     "sales:status_besync", ()),
    (date(2026, 12, 3), "Why did a background job fail?",
     "Status › BeSync › click a job: each failed run in plain words (marketplace too slow, error on their side, "
     "login refused, stopped by an update…), what to do, and whether the marketplace's website was down then.",
     "sales:status_besync", ()),
    (date(2026, 12, 3), "BeSync's own status",
     "Status › BeSync: is BeSync up (checked from outside by HetrixTools), did its background work run, any "
     "incident or planned maintenance, and which version runs. Open incidents also show on the home page.",
     "sales:status_besync", ()),
    (date(2026, 12, 3), "Trends",
     "Status › Trends: your stock and sales (value, units, lots, orders, revenue, average per day), and per "
     "marketplace the home page answer time, the API calls and the nightly check differences, by month, quarter "
     "or year, compared with the period before. Stock and sales are kept every night, with no end date.", "sales:status_trends", ()),
    (date(2026, 12, 3), "A year of website history",
     "BeSync now keeps a year of website checks. The history page shows them per month, quarter or year, with "
     "the uptime and outages of the chosen period.", "sales:status", ()),
    (date(2026, 12, 3), "Website history and info balloons",
     "Click a marketplace's website bar for 30 days of history: a bar per day, each check of a day, and the outages. "
     "The ⓘ balloons on the Status page explain what each badge, bar and number means.", "sales:status", ()),
    (date(2026, 12, 3), "Your logo on the home page",
     "Settings › My shop: upload your shop's logo and name; they show in the middle of the home page.", "sales:settings", ()),
    (date(2026, 12, 3), "Price formula moved to Settings",
     "Settings now has three tabs: My preferences, Marketplace pricing and Price formula.", "inventory:pricing", ()),
    (date(2026, 12, 3), "Home page",
     "One place for every menu, today's numbers, the marketplace status and this news.", "", ()),
    (date(2026, 12, 3), "Open orders in the marketplace check",
     "Lots where a marketplace still counts an open order get their own group, and the lot page lists the orders "
     "that reserve units.", "sales:status", ()),
    (date(2026, 12, 3), "Marketplace check explained, with CSV",
     "See the differences per marketplace with what each means and what to do, and download them for Excel, "
     "one marketplace or all.", "sales:status", ()),
    (date(2026, 12, 3), "Ignored alerts come back when they change",
     "An ignored alert shows again when the count, the error or the outage changes.", "sales:status", ()),
    (date(2026, 12, 3), "Website checks",
     "BeSync checks the home page of each marketplace every 5 minutes: up, slow or down.", "sales:status", ()),
    (date(2026, 12, 3), "Status page",
     "Marketplace health, last and next syncs, background jobs and the problems to tackle.", "sales:status", ()),
    (date(2026, 12, 2), "Smart price, explained",
     "The lot page shows how the smart price is built, also for lots with a locked price.", "inventory:pricing", ()),
    (date(2026, 12, 2), "Set themes from Brickset",
     "Sets get their Brickset theme and subtheme, and BrickLink categories their parents.", "inventory:list", ()),
]


def latest(n: int = 6):
    from django.urls import reverse

    return [{"date": d, "title": t, "text": x, "url": reverse(u, args=a) if u else ""} for d, t, x, u, a in NEWS[:n]]
