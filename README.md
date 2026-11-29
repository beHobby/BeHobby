# BeHobby

Own inventory and marketplace system for BeHobby, replacing Bricqer. It keeps one stock of
LEGO sets, minifigs and parts, pushes it to BrickLink, BrickOwl and WooCommerce (behobby.com),
imports their orders, and tracks the real cost of every unit (FIFO by purchase batch).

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
