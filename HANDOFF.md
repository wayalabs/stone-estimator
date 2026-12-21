# HANDOFF: build Stone Estimator to production by Tue Dec 1, 2026

**Stack: Python 3.12+ / FastAPI** (a Next.js app was considered and dropped on Nov 17, 2026; don't add one). This file is self-contained. A coding agent (Cursor, Copilot, Grok or another bot) should be able to execute it without asking questions. Where a business value is not known yet, this file says exactly what to do instead (make it config and fail closed). Background and product context: [docs/production-plan.md](docs/production-plan.md). Coordination: [STATUS.md](STATUS.md).

**Two products, one shared engine** (Edward, Nov 18, 2026). The shared core is tenants, price books, deposit terms, tax treatment, PDF render, approval, and API keys. The stone estimator is the first product and should ship first (launch target Mon Dec 28, 2026). A general contractor estimator is phase 2 after that launch; it reuses the same engine and adds trade modules (tile, demo, framing, plumbing, electrical) and job phases. Keep stone-only logic in `src/stone_estimator/stone/` so the second product can be added without a rewrite. Material sourcing (good/better/best from merged supplier catalogs) is in the code. Drawings and layout input are deferred; final estimates use a measured takeoff and the price book.

**Where the build stands (Nov 19, 2026).** FastAPI on `main` is what Vercel deploys. The shop UI is live at https://stone-estimator.vercel.app (`/` and `/estimate`). The form takes pieces in inches (length × depth, backsplash height) and fills the installed price from the tenant price book's sell band. Add-on prices from that book are shown. Supplier catalogs are not in the repo and not on Vercel. `python -m stone_estimator.stone.import_db_catalogs` loads private YAML into Postgres (`supplier_catalogs`, forced row-level security). The check route reads those rows when the tenant has any, and falls back to `STONE_ESTIMATOR_DATA_DIR` otherwise. Production Postgres is Neon, migrated to the latest revision with 9 `t001` supplier catalogs imported (checked read-only Dec 1, 2026), so what remains is confirming the Vercel env points at the app-role URL. Tenant branding and the price book move to Neon tables with `python -m stone_estimator.import_tenant_config` (Dec 2 update in STATUS.md; deploy order is in docs/production-plan.md). Paste-intake is still a stub. Stripe links are not built. The first tenant's larger-job cutoff is strictly over 70 sq ft.

## 0. Ground rules for every agent

1. Never push to `main`. Never force-push. Work on your own branch `feat/<module>` (for example `feat/pricing`). Merging into `main` is Edward's call only.
2. Before writing code, claim your workstream in [STATUS.md](STATUS.md) (one commit on your branch that edits only your row) and open or comment on a GitHub issue named `WS<n>: <workstream>`.
3. Only edit files your workstream owns (section 6). If you need a change in a file you don't own, open an issue tagged with the owning workstream and code against the current contract meanwhile. Don't block on other agents.
4. No secrets in the repo. `.env.example` holds names only.
5. No customer branding, names, colors, emails or quote-number prefixes in code or tests (`tests/test_brand_free_core.py` enforces it). Tenant price data lives only in `data/tenants/<id>/` (this repo is private; move that folder out before the repo is ever made public). Raw margins live only in price-book data, never in docs. Real tenants' branding and **supplier cost catalogs** live outside the repo (`STONE_ESTIMATOR_DATA_DIR`, e.g. `tenants/<id>/suppliers/`). Never commit parsed supplier prices. Client-specific rules are tenant or job overrides (section 4.6). Keep this repo independent of other internal repos.
6. Every PR-ready branch passes `ruff check .`, `ruff format --check .` and `pytest`.
7. Money is integer cents everywhere. Rates are `decimal.Decimal`. Round half up to the cent: `(Decimal(x)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)` on cent values.

## 1. Goal

A standalone, multi-tenant SaaS that turns a stone countertop job into an approved, branded one-page quote PDF. This is the first product on a shared estimating engine. A general contractor product is planned as phase 2 after the stone launch (see the note at the top of this file).

- **Materials at launch:** quartz, granite, quartzite, marble, and Chevron (`MaterialCategory.CHEVRON`; category semantics and price band are open, see section 5).
- **Materials:** natural stone and quartz only. New estimates reject Corian and solid surface with a clear validation message. Historical stored quotes remain readable from their snapshots. Implemented in `pipeline/materials.py`.
- **Flow:** intake -> pricing -> review -> render (branded PDF), with human approval before render.
- **Next stone feature:** material sourcing. Import supplier price books into a private per-tenant catalog and produce three ballpark budget options (good / better / best) through the existing cost-plus mode. Preliminary estimates (default when there is no drawing or measured takeoff) lead with those options and accept a rough size. Final estimates use the measured takeoff and the price book; budget options are optional. Deposit and card-fee rules are the same in both stages. Stone-only. See WS7.
- **Later, not now:** drawings and layout input; slab layout and yield; the general contractor product.

## 2. Stack

Matches the scaffold on branch `scaffold/fastapi`.

| Item | Pinned version (pyproject.toml) |
|---|---|
| Python | >= 3.12 (CI runs 3.12 and 3.13) |
| fastapi | 0.163.1 |
| uvicorn[standard] | 0.54.0 |
| pydantic | 2.14.3 |
| pydantic-settings | 2.16.3 |
| dev: pytest | 9.2.0 |
| dev: httpx | 0.28.1 |
| dev: ruff | 0.17.5 |
| pyyaml | 6.0.3 |
| reportlab | 5.1.0 |
| sqlalchemy | 2.1.9 |
| alembic | 1.20.1 |
| dev: pypdf | 7.1.0 |
| extra `postgres`: psycopg[binary] | 3.3.9 |

New dependencies are pinned to an exact version in `pyproject.toml` by the workstream that needs them.

Setup:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest
uvicorn stone_estimator.main:app --reload
```

## 3. Architecture

```text
POST /v1/estimate/check -> price + review only (no save): line items, deposit schedule,
                           tax treatment, card option, warnings
                           [implemented. No key: sell-rate totals only, no internal_breakdown,
                           rate limited. A key for the same tenant adds cost-plus and the build-up]
POST /v1/intake  ->  pipeline/intake.py   parse_intake()       -> draft QuoteRequest (user confirms)
POST /v1/quotes  ->  X-API-Key; same body as /v1/estimate/check; prices and saves a draft
                     pipeline/materials.py resolve_material()  -> reject Corian / solid surface
                     pipeline/pricing.py   price_quote()       -> Quote (line items, tax, schedule)
                     pipeline/terms.py     select_terms(), payment_schedule()
                     pipeline/review.py    review_quote()      -> ReviewFlag list
                     snapshot stores the price-list id and the confirmed inputs  [implemented]
GET  /v1/quotes and GET /v1/quotes/{id}    tenant-scoped reads of that snapshot   [implemented]
POST /v1/quotes/{id}/approve               human approval (required); high-severity flags block it
GET  /v1/quotes/{id}/pdf -> pipeline/render.py render_quote_pdf(quote, brand) -> bytes
                           approved quotes only; ?draft=true watermarks a draft  [implemented]
```

| Stage | Module (real scaffold path) | Status |
|---|---|---|
| Models and contracts | `src/stone_estimator/pipeline/models.py` | Done (extend only by adding optional fields) |
| Material rules | `src/stone_estimator/pipeline/materials.py` | Done, tested |
| Deposit terms | `src/stone_estimator/pipeline/terms.py` | Done, tested |
| Intake | `src/stone_estimator/pipeline/intake.py` | Stub |
| Price book | `src/stone_estimator/pipeline/pricebook.py`, `data/tenants/<id>/pricebook.yaml` | Done, tested |
| Pricing | `src/stone_estimator/pipeline/pricing.py` | Prototype done; 8 past quotes reproduced to the cent |
| Tax | `src/stone_estimator/pipeline/tax.py`, `data/tax/rates.yaml` | Ohio treatment from the Nov 17, 2026 research notes. No reviewer flag on every quote |
| Review | `src/stone_estimator/pipeline/review.py` | Basic flags |
| Render | `src/stone_estimator/pipeline/render.py` (ReportLab) | Prototype done |
| Persistence | `src/stone_estimator/db/`, `migrations/` | Prototype done. SQLite for dev and unit tests; Postgres row-level security on tenant-scoped tables |
| App and config | `src/stone_estimator/main.py`, `api/estimate.py`, `api/quotes.py`, `keys.py`, `config.py` | `GET /health` (public). `POST /v1/estimate/check` reads supplier catalogs from Postgres when that tenant has rows, otherwise from the data directory, and does not require an API key. Quote routes require `X-API-Key` |
| Stone product (sourcing) | `src/stone_estimator/stone/` | Supplier catalog schema, PDF/text importers, merged-pool tiers, ballpark three-option budgets, preliminary/final stage. `POST /v1/estimate/check` returns `budget_options` when catalogs are in Postgres or the data directory. `import_db_catalogs` loads private YAML into `supplier_catalogs`. Supplier unit costs are omitted from the response. Shop pages are in `src/stone_estimator/web/` |
| Shop UI | `src/stone_estimator/web/` | `/` and `/estimate`. Inch pieces, book sell rate, add-on prices. No supplier costs in HTML or JS |

### Database

SQLite stays the default for local development and the unit tests (`STONE_ESTIMATOR_DATABASE_URL`, default `sqlite:///./stone_estimator.db`). Postgres (`postgresql+psycopg`, extra `postgres`) is the production database. Alembic upgrades both. On Postgres, Alembic uses `STONE_ESTIMATOR_MIGRATION_DATABASE_URL` when that is set (the table owner, which can create roles and policies) and otherwise `STONE_ESTIMATOR_DATABASE_URL`.

Tenant isolation has two layers:

1. `TenantRepository` adds `tenant_id` to every query.
2. Postgres row-level security on every tenant-scoped table (`customers`, `quotes`, `api_keys`, `supplier_catalogs`, `tenant_pricebooks`, `tenant_brand_files`). Policies are `tenant_id = current_setting('app.tenant_id', true)`, with `ENABLE` and `FORCE ROW LEVEL SECURITY`, granted to the non-owner login role `stone_estimator_app` (`NOSUPERUSER`, `NOBYPASSRLS`). The `tenants` registry has no `tenant_id` column. Its policy matches `id` to the same setting. The app role can select a tenant and insert its own row.

The running app must not connect as a superuser or as the table owner. `get_db` (header `X-Tenant-Id`) and `open_tenant_session()` bind the session before it queries. Each transaction runs `SELECT set_config('app.tenant_id', :tenant_id, true)`, which is `SET LOCAL`: the setting ends with the transaction, so a pooled connection cannot carry a tenant into the next request. With the setting unset, policies match nothing and writes fail. A Postgres session that was not bound raises before it queries. `GET /health` does not open a session. `POST /v1/estimate/check` opens one only to read `supplier_catalogs` for the request's tenant. If that read fails or the table has no rows, it uses the YAML catalogs and still returns an estimate. Quote routes are the ones that require a working database.

Tenant config: `tenant_config.py` loads the price book (`load_tenant_pricebook`) and brand kit (`tenant_brand`, which writes the stored files to a temp folder and yields the `BrandProfile` and that path). Database rows win. With no rows, hosted mode (Vercel or `STONE_ESTIMATOR_ENVIRONMENT=production`, `Settings.database_config_required`) raises; otherwise the files under `STONE_ESTIMATOR_DATA_DIR` are read. A database error is raised when hosted or when a session was passed in, and logged with a file fallback otherwise. `import_tenant_config` is the only writer. Fonts register in ReportLab under a content-hash key because that registry is process-wide. The anonymous check response is built with `exclude={"internal_breakdown"}`, so the key is absent.

API keys live in `api_keys`, which is tenant-scoped and has the same forced row-level security policy. A key is `sek.<tenant_id>.<secret>`. The tenant id is in the key so the request can bind `app.tenant_id` before the lookup. The table stores `sha256` of the full key (the secret is 256 bits of randomness, so a password hash is not used) plus a short prefix for operators. The plaintext is printed once, on stdout, by `python -m stone_estimator.keys create --tenant <id> --name <label>`, and only after the insert commits. `revoke --tenant <id> --key-id <id>` sets `revoked_at`. Quote routes depend on `require_api_key` (`X-API-Key`). A missing, malformed, unknown, or revoked key is `401`, and the handler does not say which. Another tenant's quote is `404`. `/health` stays public.

Set the app role password outside the repo, as the table owner, with `ALTER ROLE`. Do not store that password in the repository. `STONE_ESTIMATOR_APP_DB_ROLE` overrides the role name (default `stone_estimator_app`); use the same value for `alembic upgrade` and the running app. `docker-compose.yml` starts Postgres on `127.0.0.1` with trust authentication for local runs. Do not publish that port beyond the machine. CI uses the same trust authentication for its Postgres service and publishes the port only on `127.0.0.1`, so the workflow stores no database password. Integration tests read `STONE_ESTIMATOR_TEST_DATABASE_URL` (a superuser URL), create a temporary database, and skip when that URL is unset or Postgres is unreachable. They prove a raw SQL session, not the repository, cannot read, write, or link another tenant's rows.

Branding: applied only inside `render_quote_pdf` from the tenant's `BrandProfile`. Nothing else reads branding. Fonts and the logo are files under `tenants/<id>/brand/`. `heading_font_file`, `body_font_file`, and `body_bold_font_file` are exact filenames in that folder. If a file field is empty, the renderer matches `heading_font` / `body_font` and skips `*VariableFont*` files. `<b>` uses the bold file. A missing or unloadable font falls back to Helvetica and Helvetica-Bold, never an oblique face. The page matches the approved quote: full-width `primary_color` header with an accent rule, wordmark (`wordmark`, or the company name in capitals) and `wordmark_sub`, tagline, and one contact line (phone · email · website, site shown without its scheme or a trailing slash). Then the title and quote number, three columns (prepared for, material, prepared by), project scope from the pieces, a pricing table with a total bar, a payment box (standard, card, cash or Zelle), and terms. `terms` is a list of `{title, body}` and may use `{card_fee_pct}`, `{card_fee}`, `{card_total}`, `{deposit}`, `{deposit_pct}`, and similar placeholders. The quote's payment schedule is always appended as a bullet titled "Deposit & payment." The project name and address sit under Prepared for. A long header tagline shrinks to one line, down to 9pt, before it wraps. The footer band repeats on later pages: `closing_text` when set, otherwise `legal_name dba company_name`. Small labels on white use the accent only when contrast is at least 4.5:1. No shop name, color, or font is hardcoded. The example page is `docs/example-quote.png`.

Model use: only `parse_intake` may call an AI model, and only for free text. Scrub emails, phone numbers and street addresses before the call; require strict JSON validated into `QuoteRequest`; on any failure raise `IntakeError` (no defaults). The returned request is a draft until the user confirms it.

## 4. Business rules

### 4.1 Deposit and payment schedule (implemented in `pipeline/terms.py`)

- These terms apply to every quote (Edward, Nov 18, 2026):
  - Lump sum (100% on completion of installation) for jobs of **10 sq ft or less** (`terms.small_job_max_sq_ft: 10`).
  - 50/50 (`Deposit` 50%, `Balance due after installation` 50%) for a **repeat customer**.
  - 60/40 (`Deposit to schedule fabrication` 60%, balance 40%) for a **new contractor** or a **larger job**.
- New vs repeat is `QuoteRequest.customer_relationship` (`new` / `repeat`). `customer_type` (`homeowner` / `contractor` / `business`) is the contractor flag and is also used for tax. If relationship is omitted, terms stay 50/50 (after the lump-sum rule) so past quotes do not change, and `customer_relationship_unset` is raised.
- First tenant larger-job cutoff (Edward, Nov 19, 2026): rounded sq ft **strictly greater than 70**. Exactly 70 is not large; 71 is. `large_job_min_sq_ft` is that exclusive number. `large_job_min_cents` stays inclusive (`>=`) when a tenant sets a dollar cutoff.
- Precedence, first match wins: lump sum at 10 sq ft or under (beats everything); a new contractor is 60/40 even when the job is not large; a larger job is 60/40 even for a repeat customer; otherwise 50/50.
- When both large-job fields are still null, and that cutoff could change 50/50 vs 60/40, the engine raises `large_job_cutoff_unset`. New contractors and lump-sum jobs skip that flag. The first tenant's cutoff is set, so its quotes do not carry the flag.
- `select_terms_for_job(sq_ft, total_cents, ..., customer_relationship=, is_contractor=)` picks the template; `select_terms(total_cents, ...)` remains for dollar-only thresholds. A job can force a template with `terms_override`.
- `payment_schedule(total_cents, template)`: each installment except the last is `total * pct / 100` rounded half up; the last (balance) absorbs the remainder so the schedule sums exactly to the total.
- ORC 4722: Ohio residential contracts over $25,000 may take at most a 10% deposit (or up to 75% of special-order items). The engine raises `deposit_cap_orc_4722` (high) when a schedule exceeds it.

### 4.2 Payment method and card fee

- Cash or Zelle is preferred and is quoted at the base total. No cash discount.
- A card fee applies only when the customer pays through a Stripe payment link with a credit or debit card.
- Rate: tenant setting `payment.card_fee_bps` (basis points). If `null`, the quote shows no card line. If set, `card_total_cents = total_cents + round_half_up(total_cents * bps / 10000)`. Never hardcode a rate. Card fee is not taxed and is not part of `total_cents`. Visa caps credit-card surcharges at 3% and debit cards can't be surcharged: rates above 300 bps raise `card_fee_above_visa_cap`. First tenant (Urban Stone): 300 bps (3%), set Nov 18, 2026.
- Before enabling a fee for a tenant, the tenant owner confirms card-surcharge rules apply to them (README note, not code).

### 4.3 Sales tax (implemented in `pipeline/tax.py`)

- Treatment comes first, then the rate. `decide_treatment(request, state)`:
  - Ohio, `sale_type=installed` (design + raw materials + fabrication + installation as one service): **construction contract** (ORC 5739.01(B)(5), OAC 5703-9-14). Contractor pays tax on materials; **no tax line**. Commercial jobs add `possible_business_fixture` (medium).
  - Ohio, installed with `business_fixture=true`: **business fixture**, taxable.
  - Ohio, `material_only` / `fabrication_only` to a homeowner: **retail sale**, taxable.
  - Ohio, material- or fabrication-only to a contractor or business: **needs review** (exemption certificates; dual-role election under OAC 5703-9-14(F)); no tax line, `tax_needs_review` (high).
  - Any other state: **needs review**, no tax line, `tax_state_not_researched` (medium).
  - `tax_treatment_override` forces a treatment and raises `tax_treatment_override` (high).
- Taxable sales use `data/tax/rates.yaml` (basis points, combined state + county). Ohio needs `project_county`; a missing or unknown county raises `TaxConfigError` (fail closed).
- ORC 1345.22: Ohio residential quotes add a `three_day_cancel_notice` reminder.

### 4.4 Materials

- `MaterialCategory`: quartz, granite, quartzite, marble, chevron, other.
- Material rule: `resolve_material()` runs before pricing and rejects Corian and solid surface. Historical snapshots still load.
- Sealing line only for natural stone (granite, quartzite, marble). Never for quartz. Chevron: no sealing until its category is defined (review flag `chevron_category_unknown`, severity `medium`).

### 4.5 Pricing (implemented in `pipeline/pricing.py`)

- Inputs: confirmed `QuoteRequest` + tenant `PriceBook` + `TaxTable`. `price_quote(request, book, tax_table)`; pure, no I/O.
- Price list: the list in effect on `quote_date` (dated lists let past quotes reproduce with the add-on prices of their day).
- Sq ft: sum each piece's exact `length_in * depth_in / 144` (including a backsplash piece), then round the total once, half up (`.5` and above rounds up; not banker's rounding). `sq_ft_override` replaces that total when set. Deposit thresholds use the rounded total.
- Rate mode: `rate_cents_per_sq_ft` chosen by the estimator; outside the material band -> `rate_outside_band`; no band on file -> `price_band_missing`.
- Cost-plus mode: slab cost (with supplier tax) + markup + per-sq-ft labor + minimum-profit floor, all from `cost_plus` in the price book. The build-up goes to `Quote.internal_breakdown` (never rendered); the customer sees one countertop line.
- Material with no price-book entry (e.g. Chevron today) or unknown add-on -> `PricingConfigError`.
- Order: material/labor -> add-ons and custom items -> tenant overrides (section 4.6) -> subtotal -> tax -> total -> payment schedule -> card option.
- Regression: `tests/test_golden_quotes.py` recomputes past quotes to the cent (tolerance 0); a quote that can't be reproduced is `xfail` with the reason.

### 4.6 Client-specific overrides (not core)

- Free sink promotion (kitchen of at least 50 sq ft, 18-gauge sink only) is a client-specific override for the first tenant, not core. It is a `free_item` override in `data/tenants/t001/pricebook.yaml`, applied by the generic override step. Nothing sink-specific in core code.
- Corian and solid surface are not estimated. New requests that name them are rejected.
- Generic per-tenant promotions are a 2027 feature; for launch, the override step only needs `free_item` and `amount_off`.

## 5. Open items (do not invent values)

| Item | What to do now |
|---|---|
| Pricing data | Imported Nov 17, 2026 into `data/tenants/t001/pricebook.yaml` from Stone Bot's price lists (`/workspace/urbanstone/pricing/final/Urban-Stone-Contractor-Price-List-2026.pdf`, `/workspace/urbanstone/pricing/urban-stone-contractor-price-list.pdf`, `/workspace/urbanstone/quotes/template/README.md`, `quote-log.md`). `confirmed_by_owner: false` until Edward confirms. |
| Chevron | Category and price unknown. No price-book entry, so pricing a Chevron job raises `PricingConfigError`. |
| Marble band | No marble-specific band on the price list. Estimates use the quartzite sell band on the same list so Marble prefills and prices without a missing-band warning. |
| Large-job threshold (60/40) | First tenant: strictly over 70 sq ft (set Nov 19, 2026). Other tenants with both fields null still flag `large_job_cutoff_unset` when it could change the split. |
| Card fee rate | Urban Stone: 300 bps (3%), set Nov 18, 2026. Max 3%, credit cards only. |
| New vs repeat customer | Done. `QuoteRequest.customer_relationship` is `new` or `repeat`; `customer_type` is the contractor flag. Deposit logic uses both. |
| Supplier sourcing | Keep YAML in `STONE_ESTIMATOR_DATA_DIR` (never the repo). For production, import that YAML with `python -m stone_estimator.stone.import_db_catalogs --tenant <id> --data-dir "$STONE_ESTIMATOR_DATA_DIR"` after `alembic upgrade head`. The estimator uses Postgres when that tenant has rows and the data directory otherwise. Confirm the unit printed (or not printed) on each list before treating a figure as per sq ft or per slab. Merge every active list for the material and thickness. Keep every supplier's entry with its own price (same stone, different price stays two entries, linked by a normalized `match_key`; printed names are never rewritten). Budget options cite the exact color name, list, and page, plus an `also_available_from` list. Mark `unit_confidence` as `printed` or `inferred`. Leave slab size null when it is not printed; only per-slab items with no size are flagged `needs_size_from_rep`. Mont porcelain is excluded. Daltile duplicates keep the highest price. Run `python -m stone_estimator.stone.verify_catalogs` against the source PDFs (report names and match rates only, never costs). |
| Tax treatment | Ohio rules from the Nov 17, 2026 notes stay in `pipeline/tax.py`. Quotes are not flagged for a tax reviewer. |
| Ohio county rates | `data/tax/rates.yaml` has five counties (Q4 2026). Decide coverage and a quarterly update owner. |
| Tear-out, edge upgrades, backsplash prices | Not on any list; add price-book entries when known. |
| Branding kit | Not located. Slots in `data/branding/kit-placeholder.yaml`; keep it separate from tenant branding. |
| Postgres RLS | Done. Forced row-level security on tenant-scoped tables for the non-owner app role, bound per transaction with `app.tenant_id`. See [Database](#database). |
| Hosting | The app is on Vercel (https://stone-estimator.vercel.app, from `main`). Do not change Vercel project settings from an agent. Production Postgres is Neon (database `stone_estimator`, roles `stone_estimator_owner` and `stone_estimator_app`, migrated to head as of Dec 1, 2026). Use the session/direct port (5432), not a transaction pooler, so `SET LOCAL app.tenant_id` stays on the connection. `STONE_ESTIMATOR_DATABASE_URL` is the app role. `STONE_ESTIMATOR_MIGRATION_DATABASE_URL` is the owner URL used only for Alembic. SQLite on Vercel does not persist. A container image is still optional. |

## 6. Parallel workstreams

Each workstream owns its paths, works on its branch, and codes against the contracts in `pipeline/models.py`, `pipeline/terms.py` and `pipeline/materials.py`. If a contract must change, add an optional field (backward compatible) and note it in STATUS.md.

| WS | Workstream | Branch | Owns | Contract it provides |
|---|---|---|---|---|
| WS1 | Intake API | `feat/intake` | `pipeline/intake.py`, `src/stone_estimator/api/intake.py`, `src/stone_estimator/privacy.py`, `tests/test_intake*.py`, `tests/test_privacy.py` | `parse_intake(tenant_id, raw) -> QuoteRequest`; `POST /v1/intake`; `IntakeError` |
| WS2 | Pricing and review | `feat/pricing` | `pipeline/pricing.py`, `pipeline/review.py`, `pipeline/pricebook.py`, `pipeline/overrides.py`, `tests/test_pricing*.py`, `tests/test_review.py`, `tests/test_tax.py` | `PriceBook` model; `price_quote(request, pricebook, tenant) -> Quote`; `review_quote(quote, pricebook) -> list[ReviewFlag]`; `PricingConfigError`, `TaxConfigError` |
| WS3 | PDF render | `feat/render` | `pipeline/render.py`, `src/stone_estimator/templates/`, `tests/test_render.py` | `render_quote_pdf(quote, brand) -> bytes`; refuses unapproved quotes (`RenderError`) |
| WS4 | Platform: tenants, persistence, auth, API wiring | `feat/platform` | `config.py`, `main.py`, `src/stone_estimator/tenants.py`, `src/stone_estimator/db/`, `src/stone_estimator/api/quotes.py`, `src/stone_estimator/keys.py`, `Dockerfile`, `tests/test_api*.py` | `TenantConfig` (brand, terms thresholds, card_fee_rate, tax_rates, default_state, overrides); API-key auth per tenant (`X-API-Key`); quote storage with frozen snapshot; `POST /v1/quotes`, `GET /v1/quotes`, `GET /v1/quotes/{id}`, `POST /v1/quotes/{id}/approve`, `GET /v1/quotes/{id}/pdf`. Quote save/approve/PDF and API keys are on `feat/quote-lifecycle`. Dockerfile is still open |
| WS5 | Tests and CI | `feat/ci` | `.github/workflows/ci.yml`, `tests/conftest.py`, `tests/fixtures/`, `tests/test_golden.py` | Shared fixtures (fake tenant, fake price book with test values), golden-quote harness that reads a private fixture path from an env var and skips when absent |
| WS7 | Supplier sourcing | `feat/supplier-sourcing` | `src/stone_estimator/stone/`, `tests/test_supplier_sourcing.py`, `tests/test_verify_catalogs.py`, `tests/fixtures/suppliers/`, `src/stone_estimator/api/estimate.py` | `SupplierCatalog` schema with printed name/price/size/page and `unit_confidence`; supplier adapters; merged pool (`merge_catalog_items`) that does not collapse cross-supplier prices; `assign_tiers` on each entry's own price; `price_budget_options(...)` ballpark options; `stage` preliminary/final on `POST /v1/estimate/check`; `python -m stone_estimator.stone.verify_catalogs`. Tests use synthetic fixtures only. Parsed supplier costs are never in the repo |

Until WS4 lands, other workstreams build `TenantConfig` and `PriceBook` instances directly in tests.

## 7. Tests

Already passing (prototype, Nov 17, 2026): `test_pricing.py`, `test_golden_quotes.py` (8 past quotes to the cent, 3 xfail with reasons), `test_tax.py`, `test_render.py`, `test_db.py` (tenant isolation, Alembic upgrade/downgrade), `test_api.py` (check endpoint), `test_brand_free_core.py`, plus:

- `tests/test_terms.py`: 50/50 even split; odd-cent total (1001 -> 501 + 500); lump sum; 60/40 (1,000,000 -> 600,000 + 400,000; 12,345 -> 7,407 + 4,938; 1 -> 1 + 0); every template sums exactly to the total for a range of totals; negative total rejected; template percents must total 100; `select_terms` default and both thresholds (inclusive boundaries).
- `tests/test_materials.py`: Corian and solid surface are rejected; natural stone and quartz unchanged; `chevron` is a valid category.
- `tests/test_health.py`, `tests/test_pipeline_contracts.py`.

- `tests/test_supplier_sourcing.py` (WS7): parser on a synthetic fixture, tier assignment, staleness flag, merged catalogs that keep each supplier's price, three ballpark budget options through cost-plus, preliminary vs final stage. Does not change past-quote results.
- `tests/test_verify_catalogs.py` (WS7): re-extract a synthetic multi-page list and check printed name, price, and size; report mismatches by name only.

Required before Dec 1 (each owning workstream):

- WS2: sq ft round-up per piece; range and cost-plus modes with fake price books; unknown add-on and missing Chevron price raise `PricingConfigError`; tax: configured rate adds a line, Ohio without a rate raises `TaxConfigError`, other state without a rate adds a review flag; card total math and `None` rate; sealing never on quartz; override step applies `free_item` only when conditions match, using a fake override.
- WS1: privacy scrub removes emails, phones and street addresses; invalid model JSON raises `IntakeError` (use a fake model); a draft is never priced without confirmation.
- WS3: renders a one-page PDF (check page count) with a fake `BrandProfile`; refuses an unapproved quote; contains no hardcoded brand strings.
- WS4: tenant isolation (tenant A's key can't read tenant B's quotes); approval required before PDF; snapshot unchanged after a price-book edit.
- WS5: CI runs ruff and pytest on 3.12 and 3.13; golden harness reproduces at least 5 real quotes to the cent when the private fixture is present.

## 8. Definition of done: production by Tue Dec 1, 2026 (end of day ET)

- [ ] All five workstreams merged by Edward into `main`; CI green on `main`.
- [ ] `POST /v1/intake`, `POST /v1/quotes`, `POST /v1/quotes/{id}/approve`, `GET /v1/quotes/{id}/pdf` and `GET /health` work end to end against a running instance.
- [ ] The first tenant's price book imported from the sources in section 5 and confirmed by Edward; at least 5 past quotes reproduced to the cent by the golden harness.
- [ ] Deposit, card-fee and tax rules behave as in section 4, with all rates from config and none in code.
- [ ] Corian and solid surface are rejected; Chevron is accepted, and either priced from the price book or blocked with a clear error.
- [ ] Quotes can't be rendered without approval; every approval is logged.
- [ ] Tenant isolation tested; API keys per tenant; no secrets in the repo.
- [ ] Container image builds and runs; deployment target chosen by Edward; backups on for the database.
- [ ] No customer branding or prices in code (`git grep` check in CI for the first tenant's name and domain).
- [ ] STATUS.md shows every workstream `done`.

If the price book isn't confirmed by Nov 27, report it in STATUS.md and keep building against fake price books; Dec 1 then covers everything except the golden check, which moves to the dogfood phase.
