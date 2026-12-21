# Inchquote

Estimating and quoting for stone and countertop contractors. A job goes in (customer, material, pieces and square footage, edges, cutouts, backsplash, removal) and a priced, branded quote PDF comes out, approved by a person before it is sent.

This is the first product on a shared estimating engine. A general contractor estimator is phase 2 after the stone launch; stone-only logic lives in `src/stone_estimator/stone/` so that product can be added without a rewrite. Drawings and layout input are deferred. The next stone feature is material sourcing: good, better, and best ballpark budget totals from merged supplier price books.

- Multi-tenant: each company has its own price book, terms and branding.
- Pricing and review are deterministic code. An AI model is used only to turn free-text intake into a draft that the user confirms.
- Branding is applied only at render time, from the tenant's `BrandProfile`.

Built with **Python 3.12+ and FastAPI** (a Next.js app was considered and dropped). The app on `main` is what Vercel serves.

Status (Nov 19, 2026): the pricing engine, tax treatment, deposit terms, quote PDF, tenant-scoped database, API keys, and quote save/approve/PDF routes are implemented and tested. The shop-facing pages are live at [https://stone-estimator.vercel.app](https://stone-estimator.vercel.app) (`/` and `/estimate`). The estimate form takes every dimension in inches, converts to square feet, and fills the installed price from the tenant price book. Supplier good/better/best totals appear only when that tenant's catalogs are available: from Postgres if they have been imported, otherwise from `STONE_ESTIMATOR_DATA_DIR`. Production Postgres is Neon, migrated to the latest revision with the first tenant's supplier catalogs imported (checked Dec 1, 2026); the private supplier YAML is not on Vercel. `POST /v1/estimate/check` prices without saving. Without an API key it is the public customer estimate: rate pricing and totals only, no internal cost build-up, rate limited per client address. Paste-intake (`parse_intake`) is still a stub.

Sales-tax treatment is in [docs/production-plan.md#sales-tax](docs/production-plan.md#sales-tax). Rates come from `data/tax/rates.yaml`.

- Build instructions for coding agents: [HANDOFF.md](HANDOFF.md)
- Coordination board: [STATUS.md](STATUS.md)
- Product and production plan: [docs/production-plan.md](docs/production-plan.md)

## Requirements

- Python 3.12 or newer

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env   # optional; holds no secrets
```

## Run

```bash
alembic upgrade head            # creates the local SQLite database (STONE_ESTIMATOR_DATABASE_URL)
uvicorn stone_estimator.main:app --reload
```

Then open http://127.0.0.1:8000/ for the shop pages, or http://127.0.0.1:8000/docs for the API.

## Web app

| Page | What it does |
|---|---|
| `GET /` | Signed-out Inchquote welcome carousel. Signed-in shops are sent to `/estimate`. |
| `GET` and `POST /estimate` | Stepped inch intake. Loads the price book's sell rate and add-on prices. Prices the job on submit. |
| `GET /login` | Shop sign-in. |
| `GET` and `POST /signup` | Self-serve shop signup. Creates a tenant, starter price book, and login. |
| `GET /billing` | Shop Pro ($29/month) and Single-Quote Pass ($4.99). Checkout and the customer portal post from this page. |
| `GET` and `POST /forgot-password` | Request a password-reset email. The response does not say whether the account exists. |
| `GET` and `POST /reset-password` | Choose a new password from a one-time emailed link. |
| `GET /quotes` | Saved quotes for the signed-in shop. View, finalize, or download a PDF. |

Pieces are length × depth in inches. A backsplash is a height in inches; its length is the pieces added together. Exact areas are added, then the total is rounded to the nearest whole square foot (`.5` and above rounds up, `.49` and below rounds down). Deposit rules use that rounded total. The installed price starts at the low end of the material's book band. When supplier lists are on file, choose Good, Better, or Best and that option's sell rate is applied. With no lists, those choices are not shown. Cash or Zelle is the base total. The card fee comes from that price book (the first tenant's book is 3%). Supplier costs and margins are not rendered.

The form opens on `STONE_ESTIMATOR_DEFAULT_TENANT` (default `example`, the demo book in this repo). In local development, `GET /estimate?tenant_id=` still selects another book. In production `/estimate` requires a signed-in shop session, the same way `/quotes` does, and that shop stays locked to its session tenant. A signed-out production visitor is sent to `/login?next=/estimate` and never sees a price book. The demo tenant `example` is refused in production. The tenant id is not shown on the estimator. `t001` is the first tenant's price book, also in the repo. It is not selected until that setting is changed. `example` uses test rates, including a 2.5% card fee. Do not send a customer a total from the example book.

## Import supplier catalogs

Supplier cost lists stay out of git. Put them in `STONE_ESTIMATOR_DATA_DIR/tenants/<id>/suppliers/*.yaml` (the existing PDF importer writes that shape). Then load them into Postgres. The command prints counts only.

```bash
pip install -e '.[postgres]'
# Owner URL: can create the app role and policies. Not the Vercel runtime URL.
export STONE_ESTIMATOR_MIGRATION_DATABASE_URL='postgresql+psycopg://OWNER:PASSWORD@HOST:5432/DB'
# App URL: the non-owner role. This is what Vercel should use.
export STONE_ESTIMATOR_DATABASE_URL='postgresql+psycopg://stone_estimator_app:PASSWORD@HOST:5432/DB'
alembic upgrade head
python -m stone_estimator.stone.import_db_catalogs \
  --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR"
python -m stone_estimator.keys create --tenant t001 --name "shop laptop"
```

The estimator reads `supplier_catalogs` for that tenant when the table has rows, and falls back to the YAML directory when it does not. A missing or empty database does not fail the estimate. The step-by-step for production is in [docs/production-plan.md](docs/production-plan.md#catalog-import-runbook).

Tenant price book and branding live in Postgres in production (`tenant_pricebooks` and `tenant_brand_files`, forced row-level security, same pattern as `supplier_catalogs`). The private folder stays on the owner's computer, outside this checkout. One command validates it and loads it:

```bash
# Check the folder first. No database needed.
python -m stone_estimator.import_tenant_config --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR" --dry-run

# Load it. STONE_ESTIMATOR_DATABASE_URL is the app-role URL; run `alembic upgrade head`
# with the owner URL first.
python -m stone_estimator.import_tenant_config --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR"
```

Flags: `--tenant` (required), `--data-dir` (required, the private data folder), `--only all|pricebook|branding` (default `all`), `--dry-run`. It reads `<data-dir>/tenants/<tenant>/pricebook.yaml` (cost-plus block included), `branding.yaml`, and `brand/` (png, jpg, svg, ttf, otf; 2 MiB per file, 12 MiB total). It checks everything before it writes, writes in one transaction, and prints counts and file names only. A logo or font that the profile names and `brand/` lacks is an error. So is a `logo_path` or `*_font_file` that is absolute or uses `..`: name each file relative to `brand/` (for example `logo.png`), because only files inside `brand/` are stored. It never changes `confirmed_by_owner` and never fills a missing price. Re-running is safe and reports `unchanged`.

On Vercel (or with `STONE_ESTIMATOR_ENVIRONMENT=production`) the app reads this config from the database only. A tenant with no rows is an error, not a read of the bundled files, and a database error is not swallowed. Locally the files under `STONE_ESTIMATOR_DATA_DIR` are still used when the database has no rows for the tenant. In hosted mode the `/estimate` book menu lists only `STONE_ESTIMATOR_DEFAULT_TENANT`.

`data/tenants/t001/pricebook.yaml` in this repo no longer has the cost-plus block. The golden cost-plus tests skip unless `STONE_ESTIMATOR_PRIVATE_DATA_DIR` points at a private data folder that has it.

Endpoints:

- `GET /health` (public)
- `POST /v1/estimate/check`: validates and prices an estimate request without saving it. Without an API key it prices at a sell rate only (cost-plus, `slab_unit_cost_cents`, and `supplier_tax_bps` return 403), returns totals only, and is rate limited per client address (429 with `Retry-After`). With a valid `X-API-Key` for the same tenant it also allows cost-plus and returns `internal_breakdown`; a key for another tenant is 403 and a wrong key is 401. Send `stage` (`preliminary` or `final`; default is preliminary when no drawing or measured takeoff is attached). A preliminary estimate accepts pieces in inches, or a rough size (`approx_sq_ft`, or `approx_linear_ft` plus `approx_depth_in`). It leads with three ballpark budget options when supplier catalogs are in the database or the data directory. A final estimate uses a measured takeoff (pieces or `sq_ft_override`) and the price book; budget options are optional. Deposit and card-fee rules are the same in both stages: send `customer_relationship` (`new` or `repeat`) plus `customer_type` (`homeowner`, `contractor`, or `business`) so terms can be picked automatically (lump sum at 10 sq ft or less, 50/50 for a repeat customer, 60/40 for a new contractor or a larger job). The card fee is the tenant's `payment.card_fee_bps` and applies only as a displayed card total; cash or Zelle is the base total. Each budget option cites the supplier color name, list, and page. Supplier unit costs are never returned.
- `POST /v1/quotes`: same JSON body as the check endpoint. Prices it again and stores a draft. The row keeps the price-list id and the inputs, so a later PDF is the saved quote, not a new price.
- `GET /v1/quotes` and `GET /v1/quotes/{id}`: the tenant's quotes. `?job_type=` narrows the list to one trade.
- `job_type` (on the request and every quote record): `countertops` (default), `bathroom`, `flooring`, `general_remodel`, or `house_modification`. It tracks and filters work; pricing still uses the tenant's price book.
- `POST /v1/quotes/{id}/approve`: human approval. A high-severity review flag refuses it.
- `GET /v1/quotes/{id}/pdf`: an approved quote. `?draft=true` returns a watermarked draft instead.

Quote routes accept a signed shop session cookie or `X-API-Key`. Create a shop user or a key (the tenant row must already exist). The key is printed once and is not stored:

```bash
python -m stone_estimator.users create --tenant example --email owner@example.com
python -m stone_estimator.users list --tenant example
python -m stone_estimator.users disable --tenant example --email owner@example.com
```

`create` prompts for the password unless `--password` is set. Shops can also create an account at `/signup`. Set `STONE_ESTIMATOR_SESSION_SECRET` in production and on Vercel, then run `alembic upgrade head` so the `shop_users`, `password_reset_tokens`, `tenant_billing`, and `stripe_webhook_events` tables exist. The billing revision is `d8f2a6c91e40`. Password reset also needs `STONE_ESTIMATOR_RESEND_API_KEY` and `STONE_ESTIMATOR_EMAIL_FROM`. Set `STONE_ESTIMATOR_PUBLIC_BASE_URL` to the public origin used in reset links and Stripe return URLs.

Stripe billing reads only environment variables: `STONE_ESTIMATOR_STRIPE_SECRET_KEY`, `STONE_ESTIMATOR_STRIPE_WEBHOOK_SECRET`, `STONE_ESTIMATOR_STRIPE_PRO_PRICE_ID`, and `STONE_ESTIMATOR_STRIPE_PASS_PRICE_ID`. Empty values leave local development and tests working and show “Billing not configured yet” on `/billing`. Point the Stripe webhook at `POST /webhooks/stripe`. Existing tenant `t001` is stored as `grandfathered` so current shop accounts stay unlocked.

```bash
python -m stone_estimator.keys create --tenant example --name "estimator laptop"
python -m stone_estimator.keys revoke --tenant example --key-id 1
```

A key looks like `sek.<tenant_id>.<secret>`. Send it as `X-API-Key`. A missing, wrong, or revoked key is `401`. Another tenant's quote is `404`.

`STONE_ESTIMATOR_API_KEY` is an optional bootstrap key. When it is set, a matching `X-API-Key` is accepted and only its hash is stored. Leave it empty to disable that path. Do not commit a value.

Example (fake `example` tenant):

```bash
curl -s localhost:8000/v1/estimate/check -H 'content-type: application/json' -d '{
  "tenant_id": "example", "customer": {"name": "Test"}, "project_name": "Demo",
  "project_address": "1 Example St", "project_state": "OH", "material_category": "quartz",
  "material_name": "Example White", "thickness": "3cm", "sq_ft_override": 40,
  "rate_cents_per_sq_ft": 5500, "customer_type": "homeowner",
  "customer_relationship": "repeat", "quartz_disclosure_acknowledged": true,
  "addons": {"kitchen_sink_cutout": 1}}'
```

## Test and lint

```bash
pytest
ruff check .
ruff format --check .
```

## Project layout

```text
.
├── .github/workflows/ci.yml        # ruff + pytest on Python 3.12 and 3.13
├── alembic.ini, migrations/        # database migrations
├── data/
│   ├── branding/kit-placeholder.yaml   # branding-kit slots (kit not located yet)
│   ├── tax/rates.yaml                  # state/county sales-tax rates
│   └── tenants/<id>/                   # pricebook.yaml (+ branding.yaml for the fake tenant)
├── HANDOFF.md, STATUS.md, docs/production-plan.md
├── pyproject.toml                  # pinned dependencies, ruff and pytest config
├── src/stone_estimator/
│   ├── main.py, config.py
│   ├── api/estimate.py             # POST /v1/estimate/check
│   ├── api/quotes.py               # save, list, get, approve, PDF
│   ├── keys.py                     # hashed tenant API keys; python -m stone_estimator.keys
│   ├── db/                         # SQLAlchemy models, session, tenant-scoped repository
│   ├── web/                        # /, /estimate, templates, CSS, JS
│   ├── pipeline/                   # models, materials, terms, pricebook, pricing, tax,
│   │                               # review, render, intake (stub)
│   └── stone/                      # catalogs, tiers, YAML import, Postgres import
└── tests/                          # unit, golden past quotes, tax, render, db, api, guards
```

Branding is applied only when a PDF is rendered, from the tenant's branding config. Real tenants' branding and **supplier cost catalogs** live outside this repo: point `STONE_ESTIMATOR_DATA_DIR` at a directory with `tenants/<id>/branding.yaml` and `tenants/<id>/suppliers/`. Parsed supplier prices are never committed. Tests use synthetic fixtures only.

## Configuration

Settings are read from environment variables prefixed with `STONE_ESTIMATOR_` (or a local `.env` file):

| Variable | Default | Notes |
|---|---|---|
| `STONE_ESTIMATOR_ENVIRONMENT` | `development` | `development`, `test` or `production` |
| `STONE_ESTIMATOR_LOG_LEVEL` | `INFO` | |
| `STONE_ESTIMATOR_DATA_DIR` | `data` | Tax rates, per-tenant price books / branding, and (outside the repo) supplier catalogs. A relative path is resolved from the working directory, then from the checkout |
| `STONE_ESTIMATOR_DEFAULT_TENANT` | `example` | Price book the estimate form opens on. Set `t001` for the first tenant |
| `STONE_ESTIMATOR_DATABASE_URL` | `sqlite:///./stone_estimator.db` | Use `postgresql+psycopg://...` as the non-owner app role in production (`pip install -e '.[postgres]'`). SQLite does not persist on Vercel |
| `STONE_ESTIMATOR_MIGRATION_DATABASE_URL` | empty | Owner URL for `alembic upgrade`. Empty uses `DATABASE_URL` |
| `STONE_ESTIMATOR_APP_DB_ROLE` | `stone_estimator_app` | Postgres role the migration grants. Must match the role in `DATABASE_URL` |
| `STONE_ESTIMATOR_PUBLIC_ESTIMATE_RATE_LIMIT` | `30` | Anonymous estimates per client address per minute, per server process. `0` turns the limit off. Add an edge rate-limit rule on serverless hosts too |
| `STONE_ESTIMATOR_CLIENT_IP_HEADER` | empty | Header with the real client address behind a trusted proxy (Vercel: `X-Forwarded-For`). Empty uses the socket address. If set and a request lacks it, the request fails with 400 |
| `STONE_ESTIMATOR_API_KEY` | empty | Optional bootstrap key. Sent by the client as `X-API-Key`. The app stores only the hash |
| `STONE_ESTIMATOR_SESSION_SECRET` | empty | HMAC secret for the shop session cookie. Required in production and on Vercel |
| `STONE_ESTIMATOR_LOGIN_RATE_LIMIT` | `10` | Shop sign-in attempts per client address per minute, per server process. `0` turns the limit off |
| `STONE_ESTIMATOR_RESEND_API_KEY` | empty | Resend API key for password-reset mail. Required in production. Do not commit a value |
| `STONE_ESTIMATOR_EMAIL_FROM` | empty | From address for password-reset mail, for example `Stone Estimator <no-reply@wayalabs.com>` |
| `STONE_ESTIMATOR_PUBLIC_BASE_URL` | empty | Public origin used in reset links and Stripe return URLs. Empty falls back to the validated request origin |
| `STONE_ESTIMATOR_STRIPE_SECRET_KEY` | empty | Stripe secret key. Do not commit a value |
| `STONE_ESTIMATOR_STRIPE_WEBHOOK_SECRET` | empty | Stripe webhook signing secret. Do not commit a value |
| `STONE_ESTIMATOR_STRIPE_PRO_PRICE_ID` | empty | Stripe Price id for Shop Pro at $29/month |
| `STONE_ESTIMATOR_STRIPE_PASS_PRICE_ID` | empty | Stripe Price id for the $4.99 Single-Quote Pass |
