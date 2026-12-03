# BeSync

BeSync (working name) is BeHobby's own inventory and marketplace system, replacing Bricqer. It keeps one stock of
LEGO sets, minifigs and parts, pushes it to BrickLink, BrickOwl and WooCommerce (behobby.com),
imports their orders, and tracks the real cost of every unit (FIFO by purchase batch).
Every call to a platform identifies itself with the User-Agent `BeSync/<version>`
(apps/core/version.py), as Brick Owl asks of API tools.

The design is in the step 1 schema document; this repository builds it step by step.

## What is here so far

- Django project with PostgreSQL.
- Core models: catalogue (`apps.catalog`), purchases (`apps.purchasing`), stock lots, batches and
  the stock ledger (`apps.inventory`), channels and push-only sync (`apps.channels`), customers
  and orders (`apps.sales`), countries, exchange rates, jobs and audit log (`apps.core`).
- FIFO stock consumption, cancellation back into the same batches, and moves that keep cost
  (`apps/inventory/services.py`).
- Invoice allocation by price or weight (`apps/purchasing/allocation.py`).
- Import of Bricqer's unconsolidated inventory export (`apps/bricqer`).
- Connections to BrickLink, BrickOwl and WooCommerce (`apps/channels/adapters`), with every call
  logged, a daily call budget, and platform-down handling.
- Shadow mode: compare each platform's listings with our stock and link lots, push nothing
  (`apps/channels/shadow.py`); push-only outbox (`apps/channels/outbox.py`).
- Order import from every channel, idempotent, in the order's own currency with the ECB rate
  (`apps/sales/order_import.py`, `apps/core/fx.py`).

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then edit; settings read environment variables
createdb behobby        # PostgreSQL user/password as in .env
python manage.py migrate
python -m pytest
```

## Import the Bricqer export

Export the unconsolidated inventory CSV from Bricqer, then:

```bash
python manage.py import_bricqer_export path/to/export.csv --correction-purchases 204,216
```

The command prints lots, batches, units in stock and stock value at price and at cost, so the
result can be compared with Bricqer. It is idempotent: running it again skips rows already
imported. Business data (exports, price sheets) must never be committed; `.gitignore` blocks
CSV, XLSX and BSX files outside test fixtures.

Imported lots start with `managed_by = bricqer`, so nothing is pushed to any channel until a
lot is switched to the new system after shadow mode.

## Channels

Credentials live in environment variables (see `.env.example`), never in the database.

```bash
python manage.py setup_channels            # BrickLink, BrickOwl, behobby.com, all in shadow mode
python manage.py fetch_fx_rates --last-90-days
python manage.py shadow_compare BrickLink  # read listings, compare with our stock, link lots
python manage.py import_orders             # all channels; one platform down never stops the others
python manage.py process_outbox            # shadow mode: logs what would be pushed, sends nothing
```

A channel only pushes after its mode is switched to `live`, and only lots with
`managed_by = own`. Stock is only taken for orders on live channels; in shadow mode Bricqer
keeps handling stock and orders are recorded for comparison.

## Languages

Every screen text is marked for translation (Django i18n). Users pick their screen language in
Settings › My preferences; until then the browser's language is used, if BeSync has it.

- New screens: write the text in English, then run `python manage.py mark_translations` and check the diff.
  A test fails while any screen text is unmarked. In Python, wrap messages in `gettext(...)`, choices
  and news in `gettext_lazy(...)`.
- A new language: `python manage.py makemessages -l fr`, translate `locale/fr/LC_MESSAGES/django.po`
  (DeepL draft, then a native speaker), `python manage.py compilemessages`, then add it to `LANGUAGES`
  in `config/settings.py`. A test fails while an offered language has untranslated texts.
  Needs GNU gettext on the machine (`apt install gettext`).

## Server

On a fresh Ubuntu 24.04 VPS, with the domain's A record pointing to it, run as root:

```bash
curl -fsSL https://raw.githubusercontent.com/beHobby/BeHobby/main/deploy/install.sh | bash -s -- app.behobby.com you@example.com
```

It installs PostgreSQL, nginx with a Let's Encrypt certificate, the app (gunicorn, systemd),
scheduled jobs (orders every 10 minutes, outbox every 5, ECB rates daily), a daily database
backup and a firewall. Secrets and API keys live in `/etc/behobby/behobby.env`, generated on
first run and never overwritten. Run the same command again to update.
